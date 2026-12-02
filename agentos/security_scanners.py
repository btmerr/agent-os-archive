"""External security scanners for one candidate's changed files (roadmap E03).

Four areas run beside the built-in secret patterns: dependencies (osv-scanner,
then pip-audit on requirements files with ``--no-deps --disable-pip``),
static analysis (bandit with ``--ignore-nosec``, then semgrep with the owner's
rules), licenses (scancode against the owner's deny list) and infrastructure
(checkov, then hadolint on Dockerfiles). An area runs only when the candidate
changes one of its inputs; otherwise it is reported unaffected.

Each area scans a scratch copy of only its own changed files at the exact head,
so a policy, rules or suppression file the candidate adds is never read: rules
and the deny list come from the Agent OS state root, and in-code suppressions
are disabled or counted as findings. Static and infrastructure findings are
kept only on lines the candidate adds. A missing tool, failed run, timeout,
unreadable output or missing owner policy leaves the area uncovered.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from typing import Callable

SEMGREP_RULES = "security-semgrep.yml"
LICENSE_DENY_LIST = "security-license-deny.json"
DEFAULT_TIMEOUT = 600
#: A finding whose scanner gives no severity is reported, never blocking.
UNKNOWN_SEVERITY = "medium"
SEVERITIES = {"critical": "critical", "high": "high", "error": "high", "medium": "medium",
              "moderate": "medium", "warning": "medium", "low": "low", "info": "low",
              "style": "low", "note": "low"}
MANIFESTS = frozenset({
    "pyproject.toml", "setup.cfg", "Pipfile", "Pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock",
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock", "composer.json",
    "composer.lock", "pom.xml", "build.gradle", "build.gradle.kts", "gradle.lockfile", "mix.lock",
    "pubspec.lock", "packages.lock.json"})
REQUIREMENTS = re.compile(r"(?:^|/)requirements[^/]*\.(?:txt|in)$|(?:^|/)requirements/[^/]+\.txt$")
#: Areas whose findings count only on lines the candidate adds.
LINE_SCOPED = frozenset({"static_analysis", "infrastructure"})


class Uncovered(Exception):
    """Why one scanner could not cover its files."""


def is_requirements(path):
    return bool(REQUIREMENTS.search(path))


def is_dependency(path):
    return PurePosixPath(path).name in MANIFESTS or is_requirements(path)


def is_python(path):
    return path.endswith(".py")


def is_dockerfile(path):
    name = PurePosixPath(path).name.lower()
    return name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile")


def is_infrastructure(path):
    return (is_dockerfile(path) or path.endswith(".tf")
            or bool(re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path)))


AREA_INPUTS = {
    "dependencies": (is_dependency, "dependency manifest or lockfile"),
    "static_analysis": (is_python, "Python file"),
    "licenses": (lambda path: True, "file"),
    "infrastructure": (is_infrastructure, "Dockerfile, Terraform or workflow file"),
}


def severity(value):
    return SEVERITIES.get(str(value or "").strip().lower(), UNKNOWN_SEVERITY)


def worst(levels):
    order = ("critical", "high", "medium", "low")
    return min(levels, key=order.index, default=UNKNOWN_SEVERITY)


def cvss_severity(score):
    try:
        value = float(score)
    except (TypeError, ValueError):
        return None
    return ("critical" if value >= 9 else "high" if value >= 7 else "medium" if value >= 4
            else "low" if value > 0 else None)


def _row(rule, level, path, start, end=None, *, value=None, aliases=()):
    start = int(start or 0)
    return {"rule": str(rule), "severity": level, "path": path, "line": start,
            "end": int(end or start), "value": value, "aliases": set(aliases) | {str(rule)}}


def _report(data, key, kind):
    """``data[key]`` when it has the expected report structure; anything else is unreadable."""
    if not isinstance(data, dict) or not isinstance(data.get(key), kind):
        raise Uncovered(f"returned unreadable output without its expected {key!r} report")
    return data[key]


def parse_osv(data, hint, policy):
    rows = []
    for result in _report(data, "results", list):
        path = (result.get("source") or {}).get("path") or hint
        for package in result.get("packages") or []:
            info = package["package"]
            vulns = {vuln["id"]: vuln for vuln in package.get("vulnerabilities") or []}
            groups = package.get("groups") or [{"ids": [key]} for key in vulns]
            for group in groups:
                ids = sorted(group["ids"])
                level = cvss_severity(group.get("max_severity")) or worst(
                    severity(((vulns.get(key) or {}).get("database_specific") or {}).get("severity"))
                    for key in ids)
                aliases = {alias for key in ids for alias in (vulns.get(key) or {}).get("aliases") or ()}
                rows.append(_row(ids[0], level, path, 0, value=f"{info['name'].lower()}@{info.get('version')}",
                                 aliases=aliases | set(ids)))
    return rows


def parse_pip_audit(data, hint, policy):
    dependencies = data.get("dependencies") if isinstance(data, dict) else data
    return [_row(vuln["id"], "high", hint, 0, value=f"{dep['name'].lower()}@{dep.get('version')}",
                 aliases=vuln.get("aliases") or ())
            for dep in dependencies for vuln in dep.get("vulns") or []]


def parse_bandit(data, hint, policy):
    if data.get("errors"):
        raise Uncovered(f"could not parse {len(data['errors'])} file(s)")
    rows = []
    for result in data["results"]:
        span = result.get("line_range") or [result["line_number"]]
        rows.append(_row(result["test_id"], severity(result.get("issue_severity")),
                         result["filename"], min(span), max(span)))
    return rows


def parse_semgrep(data, hint, policy):
    errors = [error for error in data.get("errors") or [] if error.get("level") == "error"]
    if errors:
        raise Uncovered(f"reported {len(errors)} error(s)")
    return [_row(result["check_id"], severity(result["extra"].get("severity")), result["path"],
                 result["start"]["line"], result["end"]["line"]) for result in data["results"]]


def _license_keys(entry):
    """(expression, line) pairs for one scancode file entry, newest output format first."""
    for detection in entry.get("license_detections") or []:
        matches = detection.get("matches") or [{}]
        for key in ("license_expression_spdx", "license_expression"):
            if detection.get(key):
                yield detection[key], matches[0].get("start_line")
    for legacy in entry.get("licenses") or []:
        for key in ("spdx_license_key", "key"):
            if legacy.get(key):
                yield legacy[key], legacy.get("start_line")


def parse_scancode(data, hint, policy):
    files = _report(data, "files", list)
    errors = [error for header in data.get("headers") or [] for error in header.get("errors") or []]
    errors += [error for entry in files for error in entry.get("scan_errors") or []]
    if errors:
        raise Uncovered(f"reported {len(errors)} scan or file error(s)")
    rows, seen = [], set()
    for entry in files:
        if entry.get("type", "file") != "file":
            continue
        for expression, line in _license_keys(entry):
            for key in re.findall(r"[A-Za-z0-9.+_:-]+", expression):
                level = policy.get(key.lower())
                if level and (entry["path"], key.lower()) not in seen:
                    seen.add((entry["path"], key.lower()))
                    rows.append(_row(f"license:{key.lower()}", level, entry["path"], line, value=key.lower()))
    return rows


def _checkov_results(report):
    """One report's results; failed checks need details and parsing errors are unreadable."""
    if isinstance(report, dict) and isinstance(report.get("results"), dict):
        results, summary = report["results"], report.get("summary") or {}
    elif isinstance(report, dict) and {"passed", "failed", "parsing_errors", "resource_count"} <= set(report):
        results, summary = {}, report
    else:
        raise Uncovered("returned unreadable output without its expected report structure")
    if results.get("parsing_errors") or summary.get("parsing_errors"):
        raise Uncovered("reported files it could not parse")
    if summary.get("failed") and not results.get("failed_checks"):
        raise Uncovered("reported failed checks without their details")
    return results


def parse_checkov(data, hint, policy):
    rows = []
    for report in data if isinstance(data, list) else [data]:
        results = _checkov_results(report)
        # A skip comment is a suppression the candidate wrote; it never hides a finding.
        for check in (results.get("failed_checks") or []) + (results.get("skipped_checks") or []):
            span = check.get("file_line_range") or [0, 0]
            rows.append(_row(check["check_id"], severity(check.get("severity")),
                             check.get("repo_file_path") or check["file_path"], span[0], span[-1]))
    return rows


def parse_hadolint(data, hint, policy):
    return [_row(result["code"], severity(result.get("level")), result["file"], result["line"])
            for result in data]


@dataclass(frozen=True)
class Adapter:
    tool: str
    wants: Callable[[str], bool]
    argv: Callable[[list[str], object], list[str]]
    parse: Callable[[object, str | None, object], list[dict]]
    ok_codes: tuple = (0,)
    per_file: bool = False
    policy: str | None = None
    load_policy: Callable[[Path], object] = lambda path: path


def load_deny_list(path):
    """The owner's denied license keys: a list (all high) or an object of key to severity."""
    data = json.loads(path.read_text())
    deny = data.get("deny") if isinstance(data, dict) else None
    if isinstance(deny, list):
        return {str(key).lower(): "high" for key in deny}
    if isinstance(deny, dict):
        return {str(key).lower(): severity(level) for key, level in deny.items()}
    raise ValueError("deny must be a list or an object")


ADAPTERS = {
    "dependencies": (
        Adapter("osv-scanner", is_dependency,
                lambda files, policy: ["--format", "json", *(arg for f in files for arg in ("--lockfile", f))],
                parse_osv, ok_codes=(0, 1)),
        Adapter("pip-audit", is_requirements,
                lambda files, policy: ["--requirement", files[0], "--no-deps", "--disable-pip",
                                       "--format", "json", "--progress-spinner", "off"],
                parse_pip_audit, ok_codes=(0, 1), per_file=True),
    ),
    "static_analysis": (
        Adapter("bandit", is_python,
                lambda files, policy: ["--format", "json", "--quiet", "--ignore-nosec", "--exit-zero", *files],
                parse_bandit),
        Adapter("semgrep", is_python,
                lambda files, policy: ["scan", "--config", str(policy), "--json", "--metrics=off",
                                       "--disable-version-check", "--disable-nosem", "--quiet", *files],
                parse_semgrep, policy=SEMGREP_RULES),
    ),
    "licenses": (
        Adapter("scancode", lambda path: True,
                lambda files, policy: ["--license", "--strip-root", "--quiet", "--json", "-", "."],
                parse_scancode, policy=LICENSE_DENY_LIST, load_policy=load_deny_list),
    ),
    "infrastructure": (
        Adapter("checkov", is_infrastructure,
                lambda files, policy: ["--output", "json", "--quiet", "--compact", "--soft-fail",
                                       "--skip-download", *(arg for f in files for arg in ("--file", f))],
                parse_checkov),
        Adapter("hadolint", is_dockerfile,
                lambda files, policy: ["--format", "json", "--no-fail", "--disable-ignore-pragma", *files],
                parse_hadolint),
    ),
}
TOOLS = {area: tuple(adapter.tool for adapter in adapters) for area, adapters in ADAPTERS.items()}


def default_run(argv, *, cwd, timeout):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, check=False)


def changed_files(root, base, head):
    """Paths the candidate adds or modifies at ``head``; deletions and submodules are not files."""
    listing = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
         "--ignore-submodules", "--diff-filter=d", base, head],
        capture_output=True, text=True, timeout=120, check=True).stdout
    return [path for path in listing.split("\0") if path]


def _materialize(root, head, paths, scratch):
    for path in paths:
        blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{head}:{path}"],
                              capture_output=True, timeout=120, check=True).stdout
        target = scratch / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)


def _policy(adapter, state_dir):
    if adapter.policy is None:
        return None
    path = Path(state_dir) / adapter.policy
    if not path.is_file():
        raise Uncovered(f"the owner policy {adapter.policy} is missing from the state folder")
    try:
        return adapter.load_policy(path)
    except (OSError, ValueError, AttributeError) as exc:
        raise Uncovered(f"the owner policy {adapter.policy} is unreadable ({type(exc).__name__})") from exc


def _run_adapter(adapter, targets, scratch, *, state_dir, which, run, timeout):
    executable = which(adapter.tool)
    if not executable:
        raise Uncovered(f"{adapter.tool} is not installed")
    policy = _policy(adapter, state_dir)
    rows = []
    for files in ([[target] for target in targets] if adapter.per_file else [targets]):
        argv = [executable, *adapter.argv(files, policy)]
        try:
            result = run(argv, cwd=str(scratch), timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise Uncovered(f"{adapter.tool} timed out after {timeout}s") from exc
        except OSError as exc:
            raise Uncovered(f"{adapter.tool} could not start ({type(exc).__name__})") from exc
        if result.returncode not in adapter.ok_codes:
            raise Uncovered(f"{adapter.tool} failed with exit status {result.returncode}")
        try:
            rows += adapter.parse(json.loads(result.stdout), files[0] if adapter.per_file else None, policy)
        except Uncovered as exc:
            raise Uncovered(f"{adapter.tool} {exc}") from exc
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            raise Uncovered(f"{adapter.tool} returned unreadable output ({type(exc).__name__})") from exc
    return rows


def _relative(path, scratch):
    text = str(path or "")
    try:
        text = Path(text).resolve().relative_to(scratch.resolve()).as_posix() if Path(text).is_absolute() else text
    except ValueError:
        pass
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _line_text(scratch, path, line):
    try:
        lines = (scratch / path).read_text(errors="ignore").splitlines()
    except OSError:
        return ""
    return lines[line - 1].strip() if 0 < line <= len(lines) else ""


def _keep(area, row, added, seen):
    """Drop findings outside the added lines and repeats of an advisory already reported."""
    if area in LINE_SCOPED and not added.get(row["path"], set()) & set(range(row["line"], row["end"] + 1)):
        return False
    keys = {(row["path"], row["value"], alias) for alias in row["aliases"]}
    if keys & seen:
        return False
    seen.update(keys)
    return True


def scan_area(root, head, area, paths, added, *, state_dir, which, run, timeout):
    """Normalized rows and the coverage row for one area's changed files."""
    tools = [adapter.tool for adapter in ADAPTERS[area] if any(adapter.wants(path) for path in paths)]
    rows, reasons, seen = [], [], set()
    with tempfile.TemporaryDirectory(prefix=f"agentos-{area}-") as name:
        scratch = Path(name)
        try:
            _materialize(root, head, paths, scratch)
        except (OSError, subprocess.SubprocessError) as exc:
            return [], {"covered": False, "tool": ", ".join(tools),
                        "reason": f"the changed files could not be read ({type(exc).__name__})"}
        for adapter in ADAPTERS[area]:
            targets = [path for path in paths if adapter.wants(path)]
            if not targets:
                continue
            try:
                found = _run_adapter(adapter, targets, scratch, state_dir=state_dir, which=which,
                                     run=run, timeout=timeout)
            except Uncovered as exc:
                reasons.append(str(exc))
                continue
            for row in found:
                row["path"] = _relative(row["path"], scratch)
                if row["value"] is None:
                    row["value"] = _line_text(scratch, row["path"], row["line"])
                if _keep(area, row, added, seen):
                    rows.append({"scanner": adapter.tool, **{key: row[key] for key in (
                        "rule", "severity", "path", "line", "value")}})
    if reasons:
        return rows, {"covered": False, "tool": ", ".join(tools), "reason": "; ".join(reasons)}
    return rows, {"covered": True, "tool": ", ".join(tools), "files": len(paths)}


def scan(root, head, changed, added, *, state_dir, which=shutil.which, run=None, timeout=DEFAULT_TIMEOUT):
    """Rows from every affected area and a coverage row per area, unaffected ones included."""
    rows, coverage = [], {}
    for area, (wanted, kind) in AREA_INPUTS.items():
        paths = [path for path in changed if wanted(path)]
        if not paths:
            coverage[area] = {"covered": False, "unaffected": True, "tool": None,
                              "reason": f"the candidate changes no {kind}"}
            continue
        found, coverage[area] = scan_area(root, head, area, paths, added, state_dir=state_dir, which=which,
                                          run=run or default_run, timeout=timeout)
        rows += found
    return rows, coverage
