"""Security findings that block the exact candidate (roadmap E03).

A candidate's added lines are scanned for credential shapes, and the files it
changes go through the dependency, static-analysis, license and
infrastructure scanners in ``security_scanners``. Each finding is normalized
(scanner, rule, severity, path, line, revision, evidence fingerprint, owner,
disposition) and an open critical or high finding blocks that exact candidate
head. The owner may record a time-bound exception for one finding
fingerprint; the exceptions file lives in the Agent OS state root, outside
any candidate's writable scope, and an expired exception no longer applies.
An area the candidate does not touch is listed as unaffected; one that could
not be scanned is not covered, and a verdict with missing coverage is never
"clean".

The evidence never stores a matched secret: only its SHA-256 and the rule.
``sbom`` writes a CycloneDX 1.5 bill of materials from a project's pinned
Python and npm dependencies; ``scan_dependencies`` judges the same pins at
one candidate head against known advisories (agentos.security_dependencies)
under the same exceptions and verdict, where a dependency proven not
reachable is reported without blocking.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from . import security_scanners

SCHEMA = "agentos.security-findings.v1"
EXCEPTIONS_FILE = "security-exceptions.json"
BLOCKING = frozenset({"critical", "high"})
#: Findings kept in one recorded verdict; blocking ones come first.
MAX_RECORDED = 100
#: High-confidence credential shapes; a committed one is a leaked secret.
SECRET_RULES = (
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"), "critical"),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "critical"),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "critical"),
    ("github-fine-grained-token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b"), "critical"),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "critical"),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), "critical"),
    ("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}\b"), "high"),
    ("assigned-secret", re.compile(
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"), "medium"),
)
#: Documented example and test values are reported, never blocking.
EXAMPLE_VALUE = re.compile(r"(?i)example|fake|dummy|placeholder|redacted|test|xxxx")
#: External scanners per area, in the order they run.
EXTERNAL_SCANNERS = security_scanners.TOOLS


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          timeout=120, check=True).stdout


def added_lines(root, base, head):
    """(path, line number, text) for every line the candidate adds."""
    path, number = None, 0
    for raw in _git(root, "diff", "--no-color", "--unified=0", "--no-ext-diff", base, head).splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            number = int(match.group(1)) if match else 0
        elif raw.startswith("+") and path is not None:
            yield path, number, raw[1:]
            number += 1


def fingerprint(rule, path, value):
    return hashlib.sha256(f"{rule}\0{path}\0{value}".encode()).hexdigest()[:24]


def normalized(scanner, rule, severity, path, line, value, revision, *, key=None, owner="repository owner"):
    """One finding in the common format; the evidence keeps only a hash of ``value``."""
    return {"scanner": scanner, "rule": rule, "severity": severity, "path": path, "line": line,
            "revision": revision,
            "evidence": {"sha256": hashlib.sha256(value.encode()).hexdigest(), "length": len(value)},
            "fingerprint": fingerprint(key or rule, path, value), "owner": owner, "disposition": "open"}


def scan_secrets(lines, revision, owner="repository owner"):
    findings = []
    for path, line, text in lines:
        for rule, pattern, severity in SECRET_RULES:
            for match in pattern.finditer(text):
                value = match.group(0)
                findings.append(normalized(
                    "secrets", rule, "low" if EXAMPLE_VALUE.search(value) else severity,
                    path, line, value, revision, owner=owner))
    return findings


def external_findings(rows, revision):
    """Scanner rows as findings; the fingerprint names the scanner so tools never collide."""
    return [normalized(row["scanner"], row["rule"], row["severity"], row["path"], row["line"],
                       row["value"], revision, key=f"{row['scanner']}/{row['rule']}") for row in rows]


def load_exceptions(state_dir):
    try:
        data = json.loads((Path(state_dir) / EXCEPTIONS_FILE).read_text())
    except (OSError, ValueError):
        return []
    return [row for row in data.get("exceptions", []) if isinstance(row, dict)]


def apply_exceptions(findings, exceptions, now=None):
    """Mark findings an unexpired owner exception covers; expired ones stay open."""
    now = time.time() if now is None else now
    live = {row["fingerprint"]: row for row in exceptions
            if isinstance(row.get("expires_at"), (int, float)) and row["expires_at"] > now}
    for finding in findings:
        exception = live.get(finding["fingerprint"])
        if exception is not None:
            finding["disposition"] = "excepted"
            finding["exception"] = {key: exception.get(key) for key in ("reason", "approver", "expires_at")}
    return findings


def coverage(which=shutil.which, reason="this check runs only the built-in secret patterns"):
    """Coverage when only the secret patterns run: every external area is uncovered."""
    rows = {"secrets": {"covered": True, "tool": "agentos built-in patterns"}}
    for name, tools in EXTERNAL_SCANNERS.items():
        rows[name] = {"covered": False, "tool": ", ".join(tool for tool in tools if which(tool)) or None,
                      "reason": reason}
    return rows


def verdict(findings, scanners):
    """Open critical or high findings block, except a dependency proven not reachable."""
    open_blocking = [f for f in findings if f["disposition"] == "open" and f["severity"] in BLOCKING
                     and (f.get("reachability") or {}).get("status") != "not_reachable"]
    unaffected = sorted(name for name, row in scanners.items() if row.get("unaffected"))
    uncovered = sorted(name for name, row in scanners.items()
                       if not row["covered"] and not row.get("unaffected"))
    status = ("blocked" if open_blocking else "coverage_incomplete" if uncovered
              else "findings" if findings else "clean")
    return {"schema": SCHEMA, "status": status, "blocked": bool(open_blocking),
            "blocking": [f["fingerprint"] for f in open_blocking], "uncovered": uncovered,
            "unaffected": unaffected, "finding_count": len(findings), "findings": (open_blocking + [
                f for f in findings if f not in open_blocking])[:MAX_RECORDED], "coverage": scanners}


def scan_candidate(root, base, head, *, state_dir=None, now=None, which=shutil.which, run=None,
                   timeout=security_scanners.DEFAULT_TIMEOUT):
    """The verdict for one exact candidate head against its base.

    ``which`` and ``run`` locate and run the external scanners; tests replay
    recorded scanner output through them.
    """
    if state_dir is None:
        from . import paths
        state_dir = paths.state_root()
    try:
        lines = list(added_lines(root, base, head))
        changed = security_scanners.changed_files(root, base, head)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = f"the diff could not be read ({type(exc).__name__})"
        scanners = coverage(which, reason)
        scanners["secrets"] = {"covered": False, "tool": "agentos built-in patterns", "reason": reason}
        return verdict([], scanners)
    added = {}
    for path, number, _ in lines:
        added.setdefault(path, set()).add(number)
    rows, external = security_scanners.scan(root, head, changed, added, state_dir=state_dir, which=which,
                                            run=run, timeout=timeout)
    scanners = {"secrets": {"covered": True, "tool": "agentos built-in patterns"}, **external}
    findings = apply_exceptions(scan_secrets(lines, head) + external_findings(rows, head),
                                load_exceptions(state_dir), now)
    _enter_findings(state_dir, findings, now)
    return verdict(findings, scanners)


def scan_dependencies(root, head, advisories=None, *, state_dir=None, now=None, which=shutil.which):
    """The verdict for the pinned dependencies of one exact candidate head (roadmap C13).

    ``advisories`` is an OSV advisory file; without one the dependency
    coverage is reported uncovered, so the verdict is never clean.
    """
    from . import security_dependencies, security_triage
    if state_dir is None:
        from . import paths
        state_dir = paths.state_root()
    candidate, found, scanned = security_dependencies.assess(root, head, advisories, which=which)
    findings = apply_exceptions(found, load_exceptions(state_dir), now)
    _enter_findings(state_dir, findings, now)
    history = security_triage.history(state_dir)
    for finding in findings:
        past = history.get(finding["fingerprint"], [])
        if finding["disposition"] == "open" and past and past[-1]["status"] == "disputed":
            finding["disposition"] = "disputed"
            finding["dispute"] = {key: past[-1].get(key) for key in ("actor", "evidence", "at")}
    return {**verdict(findings, {"dependencies": scanned}), "candidate": candidate}


def _enter_findings(state_dir, findings, now):
    """Open each real finding in the triage ledger (roadmap C13); never fails a scan."""
    from .security_triage import record_finding
    for finding in findings:
        if finding["severity"] != "low":
            try:
                record_finding(state_dir, finding, now=now)
            except OSError:
                return


def failure_text(result):
    blocking = [f for f in result["findings"] if f["fingerprint"] in result["blocking"]]
    lines = [f"{f['severity']} {f['scanner']} {f['rule']} at {f['path']}:{f['line']} "
             f"(fingerprint {f['fingerprint']})" for f in blocking]
    remedies = (["Remove the secret and rotate it"] if any(f["scanner"] == "secrets" for f in blocking) else []) + (
        ["fix, upgrade or remove what the scanner reports"] if any(f["scanner"] != "secrets" for f in blocking) else [])
    return ("Security findings block this candidate: " + "; ".join(lines) + ". " + ", ".join(remedies)
            + ", or ask the owner for a time-bound exception "
              "(agentos security except <fingerprint> --reason ... --days N).")


def record_exception(state_dir, finding_fingerprint, *, reason, approver, days, now=None):
    """Append one owner exception; history is kept, the newest entry for a fingerprint wins."""
    if not re.fullmatch(r"[0-9a-f]{24}", finding_fingerprint) or not reason.strip():
        raise ValueError("security.exception_invalid")
    if not 0 < days <= 90:
        raise ValueError("security.exception_window_invalid")
    now = time.time() if now is None else now
    path = Path(state_dir) / EXCEPTIONS_FILE
    rows = load_exceptions(state_dir)
    row = {"fingerprint": finding_fingerprint, "reason": reason.strip(), "approver": approver,
           "recorded_at": now, "expires_at": now + days * 86400}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"exceptions": [*rows, row]}, indent=1) + "\n")
    os.replace(temporary, path)
    return row


def _line(text, start):
    return text.count("\n", 0, start) + 1


def pinned_python(text):
    """(ecosystem, name, version, line) for each exact ``==`` pin in pyproject or requirements text."""
    return [("pypi", match[1].lower(), match[2], _line(text, match.start(1))) for match in re.finditer(
        r"['\"]?([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([A-Za-z0-9_.\-+]+)", text)]


def pinned_npm(text):
    """(ecosystem, name, version, line) for each exact version in package.json text."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    rows = []
    for section in ("dependencies", "devDependencies"):
        for name, version in ((data.get(section) if isinstance(data, dict) else None) or {}).items():
            if re.fullmatch(r"\d+\.\d+\.\d+[\w.+-]*", str(version)):
                key = re.search(re.escape(json.dumps(name)) + r"\s*:", text)
                rows.append(("npm", name, str(version), _line(text, key.start()) if key else 1))
    return rows


def _read(path):
    try:
        return path.read_text()
    except OSError:
        return ""


def sbom(root, *, revision=None):
    """A CycloneDX 1.5 bill of materials for the pinned dependencies of one checkout."""
    texts = [_read(path) for path in [Path(root) / "pyproject.toml", *sorted(Path(root).glob("requirements*.txt"))]]
    pins = [pin for text in texts for pin in pinned_python(text)] + pinned_npm(_read(Path(root) / "package.json"))
    components = []
    for ecosystem, name, version in dict.fromkeys(pin[:3] for pin in pins):
        components.append({"type": "library", "name": name, "version": version,
                           "purl": f"pkg:{ecosystem}/{name}@{version}"})
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "metadata": {"component": {"type": "application", "name": Path(root).resolve().name,
                                       **({"version": revision} if revision else {})},
                         "tools": [{"name": "agentos.security_findings"}]},
            "components": components}


def add_cli(sub):
    security = sub.add_parser("security", help="scan a candidate or its dependencies, record an exception, or write an SBOM")
    actions = security.add_subparsers(dest="security_action", required=True)
    scan = actions.add_parser("scan", help="security findings for one candidate head")
    for name in ("--repo", "--base", "--head"):
        scan.add_argument(name, required=True)
    pinned = actions.add_parser("dependencies", help="known advisories against one candidate head's pins")
    pinned.add_argument("--repo", required=True)
    pinned.add_argument("--head", required=True)
    pinned.add_argument("--advisories", help="OSV advisory JSON: a list of records or osv-scanner output")
    excepted = actions.add_parser("except", help="record a time-bound owner exception")
    excepted.add_argument("fingerprint")
    excepted.add_argument("--reason", required=True)
    excepted.add_argument("--days", type=int, required=True)
    triaged = actions.add_parser("triage", help="record an evidence-backed judgement on a finding")
    triaged.add_argument("fingerprint")
    triaged.add_argument("status", choices=("confirmed", "disputed", "accepted_risk"))
    triaged.add_argument("--evidence", required=True)
    triaged.add_argument("--owner")
    triaged.add_argument("--due-days", type=float, help="remediation deadline from now")
    triaged.add_argument("--accept-days", type=float, help="accepted-risk expiry from now")
    retested = actions.add_parser("retest", help="mark fixed only if the repaired candidate is clean")
    retested.add_argument("fingerprint")
    retested.add_argument("--repo", required=True)
    retested.add_argument("--head", required=True)
    retested.add_argument("--deployed", help="the deployed head; required once a release is recorded")
    shipped = actions.add_parser("deployed", help="record that a release carrying the finding is deployed")
    shipped.add_argument("fingerprint")
    shipped.add_argument("--release", required=True)
    actions.add_parser("findings", help="every finding's status, overdue and reopened")
    bom = actions.add_parser("sbom", help="CycloneDX bill of materials for a checkout")
    bom.add_argument("--repo", required=True)
    bom.add_argument("--revision")


def cli(args, out=None):
    import sys
    out = out or sys.stdout
    if args.security_action in ("scan", "dependencies"):
        result = (scan_candidate(args.repo, args.base, args.head) if args.security_action == "scan"
                  else scan_dependencies(args.repo, args.head, args.advisories))
        print(json.dumps(result, indent=2), file=out)
        return 1 if result["blocked"] else 0
    if args.security_action in ("triage", "retest", "findings", "deployed"):
        return _triage_cli(args, out)
    if args.security_action == "except":
        from . import paths
        row = record_exception(paths.state_root(), args.fingerprint, reason=args.reason,
                               approver=os.environ.get("USER") or "owner", days=args.days)
        print(json.dumps(row, indent=2), file=out)
        return 0
    print(json.dumps(sbom(args.repo, revision=args.revision), indent=2), file=out)
    return 0


def _triage_cli(args, out):
    from . import paths, security_triage as triage
    state_dir, now = paths.state_root(), time.time()
    if args.security_action == "findings":
        print(json.dumps(triage.report(state_dir, now=now), indent=2), file=out)
        return 0
    if args.security_action == "retest":
        result = triage.retest(state_dir, args.fingerprint, root=args.repo, head=args.head,
                               deployed=getattr(args, "deployed", None), actor=triage.actor())
        print(json.dumps(result, indent=2), file=out)
        return 0 if result.get("status") == "fixed" else 1
    if args.security_action == "deployed":
        row = triage.record_deployment(state_dir, args.fingerprint, args.release, actor=triage.actor(), now=now)
        print(json.dumps(row, indent=2), file=out)
        return 0
    row = triage.triage(state_dir, args.fingerprint, args.status, actor=triage.actor(), evidence=args.evidence,
                        owner=args.owner, due=now + args.due_days * 86400 if args.due_days else None,
                        expires=now + args.accept_days * 86400 if args.accept_days else None, now=now)
    print(json.dumps(row, indent=2), file=out)
    return 0
