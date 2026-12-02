"""Investigate security findings and close them only after a verified fix (roadmap C13, first slice).

E03 finds and blocks; this module carries a finding from discovery to
closure. Each finding fingerprint has an append-only history in the state
root (``security-triage.jsonl``): every status change keeps who made it, the
evidence, and the exact candidate it names. The statuses are distinct:
unknown, confirmed, disputed, accepted_risk (time-bound) and fixed.

Only ``retest`` can mark a finding fixed, and only when a scan of the whole
repaired candidate (every tracked file at that head, not just its diff) no
longer contains the finding's evidence; opening or merging a remediation
pull request changes nothing here. Once a release carrying the finding is
recorded as deployed, a clean candidate is not enough: the retest must name
the deployed head, which has to descend from the repaired head and no longer
hold the evidence. A dependency finding's evidence is its pinned version:
its retest reads the pins at the repaired head instead of scanning for
secrets. A finding seen again after it was fixed
is reopened. A finding past its remediation deadline and not fixed is
overdue; an accepted risk past its expiry is open again.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

LEDGER = "security-triage.jsonl"
STATUSES = ("unknown", "confirmed", "disputed", "accepted_risk", "fixed", "reopened")
TRIAGE_STATUSES = ("confirmed", "disputed", "accepted_risk")


def _ledger(state_dir) -> Path:
    return Path(state_dir) / LEDGER


def history(state_dir) -> dict[str, list[dict]]:
    rows: dict[str, list[dict]] = {}
    try:
        lines = _ledger(state_dir).read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        rows.setdefault(row["fingerprint"], []).append(row)
    return rows


def _append(state_dir, row: dict) -> dict:
    with open(_ledger(state_dir), "a") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def record_finding(state_dir, finding: dict, *, now=None) -> dict | None:
    """Enter a scanned finding as unknown, or reopen it if it was fixed; None when already open."""
    now = time.time() if now is None else now
    past = history(state_dir).get(finding["fingerprint"], [])
    last = past[-1]["status"] if past else None
    if last is not None and last != "fixed":
        return None
    status = "reopened" if last == "fixed" else "unknown"
    return _append(state_dir, {"fingerprint": finding["fingerprint"], "status": status, "at": now,
                               "actor": "agentos", "scanner": finding.get("scanner", "secrets"),
                               "rule": finding["rule"], "path": finding["path"],
                               "severity": finding["severity"], "candidate": finding["revision"],
                               "evidence_sha256": finding["evidence"]["sha256"]})


def triage(state_dir, fingerprint, status, *, actor, evidence, owner=None, due=None,
           expires=None, now=None) -> dict:
    """An owner's evidence-backed judgement; never closes a finding."""
    now = time.time() if now is None else now
    past = history(state_dir).get(fingerprint)
    if not past:
        raise ValueError("security.finding_unknown")
    if status not in TRIAGE_STATUSES:
        raise ValueError("security.triage_status_invalid")
    if not str(evidence or "").strip():
        raise ValueError("security.triage_evidence_required")
    if status == "accepted_risk" and not (isinstance(expires, (int, float)) and expires > now):
        raise ValueError("security.accepted_risk_needs_expiry")
    base = {key: past[-1].get(key) for key in ("scanner", "rule", "path", "severity", "candidate",
                                               "evidence_sha256")}
    return _append(state_dir, {**base, "fingerprint": fingerprint, "status": status, "at": now,
                               "actor": actor, "evidence": str(evidence).strip(), "owner": owner,
                               "due": due, "expires": expires})


def _tree_evidence(root, head) -> set[str]:
    """SHA-256 of every credential-shaped value in every tracked file at ``head``."""
    from .security_findings import SECRET_RULES
    import hashlib
    listing = subprocess.run(["git", "-C", str(root), "ls-tree", "-r", "--name-only", head],
                             capture_output=True, text=True, check=True, timeout=60).stdout.splitlines()
    found = set()
    for path in listing:
        blob = subprocess.run(["git", "-C", str(root), "show", f"{head}:{path}"],
                              capture_output=True, check=False, timeout=60)
        blob.check_returncode()
        text = blob.stdout.decode("utf-8", errors="ignore")
        for _, pattern, _ in SECRET_RULES:
            found.update(hashlib.sha256(match.group(0).encode()).hexdigest() for match in pattern.finditer(text))
    return found


def _evidence_at(root, head, scanner, *, required_sha=None) -> set[str]:
    """The evidence hashes a finding of this scanner would match at ``head``."""
    if scanner == "dependencies":
        from .security_dependencies import pin_evidence
        return pin_evidence(root, head)
    if scanner == "authz":
        from .security_authz import failing_probe_hashes
        return failing_probe_hashes(root, head, required_sha=required_sha)
    return _tree_evidence(root, head)


def record_deployment(state_dir, fingerprint, release, *, actor, now=None) -> dict:
    """Note that a release carrying this finding is deployed; its status is unchanged."""
    now = time.time() if now is None else now
    past = history(state_dir).get(fingerprint)
    if not past:
        raise ValueError("security.finding_unknown")
    base = {key: past[-1].get(key) for key in ("status", "scanner", "rule", "path", "severity", "candidate",
                                               "evidence_sha256", "expires")}
    return _append(state_dir, {**base, "fingerprint": fingerprint, "at": now, "actor": actor,
                               "deployed": str(release)})


def _latest(past, key):
    """The newest non-empty value of ``key`` in a finding's history."""
    return next((row.get(key) for row in reversed(past) if row.get(key)), None)


def _deployment_gap(root, head, deployed, release, sha, scanner) -> str | None:
    """Why the deployment is not yet verified clean, or None when it is."""
    from .release_evidence import is_ancestor
    if deployed is None:
        return f"deployed release {release} is unverified; retest with the deployed head" if release else None
    if not is_ancestor(root, head, deployed):
        return f"deployed head {deployed} does not descend from the repaired head {head}"
    if sha in _evidence_at(root, deployed, scanner, required_sha=sha):
        return f"the finding's evidence is still in deployed head {deployed}"
    return None


def retest(state_dir, fingerprint, *, root, head, deployed=None, actor="agentos", now=None) -> dict:
    """Mark fixed only when the repaired candidate, and any deployment of it, no longer holds the evidence."""
    now = time.time() if now is None else now
    past = history(state_dir).get(fingerprint)
    if not past:
        raise ValueError("security.finding_unknown")
    sha, release = past[-1].get("evidence_sha256"), _latest(past, "deployed")
    scanner = _latest(past, "scanner") or "secrets"
    try:
        gap = ("the finding's evidence is still in this candidate"
               if sha in _evidence_at(root, head, scanner, required_sha=sha)
               else _deployment_gap(root, head, deployed, release, sha, scanner))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if scanner != "authz":
            raise
        gap = f"authorization fixture retest could not be verified ({type(exc).__name__})"
    if gap:
        return {"fingerprint": fingerprint, "status": past[-1]["status"], "fixed": False,
                "candidate": head, "deployed": deployed, "detail": gap}
    row = {**{key: past[-1].get(key) for key in ("scanner", "rule", "path", "severity", "evidence_sha256")},
           "fingerprint": fingerprint, "status": "fixed", "at": now, "actor": actor,
           "candidate": head, "evidence": f"retest of {head}: evidence absent"}
    if deployed is not None:
        row["deployment"] = {"release": release, "head": deployed}
    return _append(state_dir, row)


def report(state_dir, *, now=None) -> list[dict]:
    """Every finding's current status, with overdue and expired accepted risk called out."""
    now = time.time() if now is None else now
    rows = []
    for fingerprint, past in sorted(history(state_dir).items()):
        current = past[-1]
        status = current["status"]
        due = _latest(past, "due")
        if status == "accepted_risk" and (current.get("expires") or 0) <= now:
            status = "open_again"
        rows.append({"fingerprint": fingerprint, "status": status, "scanner": _latest(past, "scanner") or "secrets",
                     "rule": current.get("rule"),
                     "path": current.get("path"), "severity": current.get("severity"),
                     "owner": _latest(past, "owner"),
                     "due": due, "overdue": bool(due and due < now and status != "fixed"),
                     "reopened": any(row["status"] == "reopened" for row in past),
                     "deployed": _latest(past, "deployed"),
                     "history": len(past)})
    return rows


def actor() -> str:
    return os.environ.get("USER") or "owner"
