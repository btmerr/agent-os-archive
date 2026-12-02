"""Advisory retirement dossiers; source references never grant deletion authority."""

from datetime import datetime, timezone
from pathlib import PurePosixPath
import re

from .ids import content_digest

SCHEMA = "agentos.maintenance-retirement.v1"
PROTECTED_PURPOSES = frozenset({"kill_switch", "rollback", "authorization", "recovery", "historical_compatibility"})
PURPOSES = PROTECTED_PURPOSES | {"ordinary", "unknown"}


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        raise ValueError("retirement.invalid_" + field)
    return value


def _strings(value, field):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("retirement.invalid_" + field)
    return sorted(set(value))


def _time(value):
    stamp = datetime.fromisoformat(_text(value, "time").replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("retirement.timezone_required")
    return stamp.astimezone(timezone.utc)


def _paths(value):
    paths = _strings(value, "paths")
    if not paths or any(PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
                        or ".git" in PurePosixPath(path).parts or "\\" in path for path in paths):
        raise ValueError("retirement.invalid_paths")
    return paths


def _runtime_reasons(runtime, as_of, minimum_days, source_commit, maximum_age_days):
    if not isinstance(runtime, dict):
        return ["runtime_evidence_missing"]
    calls = runtime.get("observed_calls")
    if calls is not None and (type(calls) is not int or calls < 0):
        raise ValueError("retirement.invalid_observed_calls")
    reasons = []
    if runtime.get("coverage_complete") is not True:
        reasons.append("runtime_coverage_incomplete")
    if calls != 0:
        reasons.append("runtime_calls_present_or_unknown")
    start, end = runtime.get("window_start"), runtime.get("window_end")
    if start is None or end is None:
        reasons.append("runtime_window_missing")
    else:
        first, last = _time(start), _time(end)
        if first >= last or last > as_of:
            raise ValueError("retirement.invalid_runtime_window")
        if (last - first).total_seconds() < minimum_days * 86400:
            reasons.append("runtime_window_too_short")
        if (as_of - last).total_seconds() > maximum_age_days * 86400:
            reasons.append("runtime_evidence_stale")
    for field in ("environments", "deployed_commits", "evidence_refs"):
        if not _strings(runtime.get(field, []), field):
            reasons.append("runtime_" + field + "_missing")
    commits = _strings(runtime.get("deployed_commits", []), "deployed_commits")
    if any(not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) for commit in commits):
        raise ValueError("retirement.invalid_deployed_commit")
    if source_commit not in commits:
        reasons.append("runtime_source_binding_missing")
    if "production" not in runtime.get("environments", []):
        reasons.append("production_coverage_missing")
    return reasons


def _candidate(candidate, as_of, minimum_days, maximum_age_days):
    if not isinstance(candidate, dict):
        raise ValueError("retirement.candidate_required")
    ident = _text(candidate.get("candidate_id"), "candidate_id")
    paths = _paths(candidate.get("paths"))
    commit = candidate.get("source_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise ValueError("retirement.invalid_source_commit")
    purpose = candidate.get("purpose", "unknown")
    if purpose not in PURPOSES:
        raise ValueError("retirement.invalid_purpose")
    reasons = []
    if purpose in PROTECTED_PURPOSES:
        reasons.append("protected_operational_purpose")
    if purpose == "unknown":
        reasons.append("purpose_unknown")
    owner = candidate.get("owner")
    if owner is not None:
        _text(owner, "owner")
    if not owner:
        reasons.append("owner_missing")
    refs = _strings(candidate.get("evidence_refs", []), "evidence_refs")
    if not refs:
        reasons.append("evidence_missing")
    scan = candidate.get("reference_scan", {})
    if not isinstance(scan, dict):
        raise ValueError("retirement.invalid_reference_scan")
    if scan.get("complete") is not True or scan.get("indirect_names_checked") is not True:
        reasons.append("reference_scan_incomplete")
    remaining = _strings(scan.get("remaining_references", []), "remaining_references")
    if remaining:
        reasons.append("references_remain")
    if not scan.get("evidence_ref"):
        reasons.append("reference_scan_evidence_missing")
    else:
        _text(scan["evidence_ref"], "reference_scan_evidence_ref")
        refs.append(scan["evidence_ref"])
    historical = _strings(candidate.get("historical_dependencies", []), "historical_dependencies")
    if historical:
        reasons.append("historical_consumers_remain")
    condition = candidate.get("retirement_condition", {})
    if not isinstance(condition, dict):
        raise ValueError("retirement.invalid_retirement_condition")
    if condition.get("satisfied") is not True or not condition.get("evidence_ref"):
        reasons.append("retirement_condition_unproven")
    if condition.get("evidence_ref") is not None:
        _text(condition["evidence_ref"], "retirement_condition_evidence_ref")
        refs.append(condition["evidence_ref"])
    runtime = candidate.get("runtime")
    reasons.extend(_runtime_reasons(runtime, as_of, minimum_days, commit, maximum_age_days))
    if isinstance(runtime, dict):
        refs.extend(runtime.get("evidence_refs", []))
    return {"candidate_id": ident, "paths": paths, "owner": owner, "source_commit": commit,
            "purpose": purpose, "evidence_refs": sorted(set(refs)), "reasons": sorted(reasons),
            "status": "blocked" if reasons else "candidate_for_review",
            "evidence_status": "source_referenced_not_independently_verified",
            "authorizes_deletion": False, "candidate_digest": content_digest(candidate)}


def retirement_report(candidates, *, as_of, minimum_observation_days=14, maximum_evidence_age_days=1):
    """Check scoped dossiers, preserving missing coverage and operational safeguards.

    A candidate passing this screening still needs the existing approval, proof,
    review and release path. In particular a quiet telemetry window is not a
    proof of non-use, and this function cannot remove a graph epoch reader.
    """
    if type(minimum_observation_days) is not int or minimum_observation_days < 1:
        raise ValueError("retirement.invalid_minimum_days")
    if type(maximum_evidence_age_days) is not int or maximum_evidence_age_days < 1:
        raise ValueError("retirement.invalid_maximum_age_days")
    if not isinstance(candidates, list) or len(candidates) > 1000:
        raise ValueError("retirement.invalid_candidates")
    rows = [_candidate(row, _time(as_of), minimum_observation_days, maximum_evidence_age_days) for row in candidates]
    if len({row["candidate_id"] for row in rows}) != len(rows):
        raise ValueError("retirement.duplicate_candidate")
    return {"schema": SCHEMA, "authority": "advisory", "as_of": as_of,
            "minimum_observation_days": minimum_observation_days,
            "maximum_evidence_age_days": maximum_evidence_age_days,
            "candidates": sorted(rows, key=lambda row: row["candidate_id"])}
