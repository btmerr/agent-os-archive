"""Customer controls traced to retained evidence for a period (roadmap E29, first slice).

An auditor supplies the controls as JSON, each naming one rule from the
library below. ``evaluate`` reads the evidence pack of every Build in the
period (and, for the security rules, the findings ledger and exceptions) and
reports, per control, the Builds whose evidence satisfies it with the exact
node ids, and the omissions with their reason. A rule this release does not
know reads as unsupported, never as met. The result exports as a signed
package that verifies offline (``agentos audit verify``). Mapping controls
to evidence does not establish regulatory certification.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re

SCHEMA = "agentos.control-evidence.v1"
DELIVERED = {"DRAFT_READY", "MERGED"}
MAX_BUILDS = 500


def _answer(pack):
    approval = pack.get("approval")
    if not isinstance(approval, dict):
        return {}, {}
    return tuple(value if isinstance(value, dict) else {}
                 for value in (approval.get("decision"), approval.get("answer")))


def approved_before_run(pack):
    """Recorded approval binds this digest and is no later than every Run."""
    runs = pack.get("runs")
    if not isinstance(runs, list):
        return False, "run evidence is missing or invalid"
    if not runs:
        return None
    decision, answer = _answer(pack)
    payload = answer.get("payload")
    if not isinstance(payload, dict) or payload.get("choice") != "approve":
        return False, "ran without a recorded approval answer"
    mission = pack.get("mission")
    digest = mission.get("digest") if isinstance(mission, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return False, "mission digest is missing or invalid"
    decision_payload = decision.get("payload")
    if not isinstance(decision_payload, dict) or decision_payload.get("mission_digest") != digest:
        return False, "approval Decision does not bind the mission digest"
    if payload.get("digest") != digest:
        return False, "approval Answer does not bind the mission digest"
    if any(not isinstance(node.get("id"), str) or not node["id"] for node in (decision, answer)):
        return False, "approval node identity is missing or invalid"
    try:
        moments = [datetime.fromisoformat(node["created_at"].replace("Z", "+00:00"))
                   for node in (decision, answer, *runs)]
    except (KeyError, TypeError, ValueError, AttributeError):
        return False, "approval or run chronology is missing or invalid"
    if any(moment.tzinfo is None for moment in moments):
        return False, "approval or run chronology lacks a timezone"
    asked, answered, *started = moments
    if asked > answered:
        return False, "approval Answer predates its Decision"
    # Graph timestamps have millisecond precision; equal stamps are valid.
    if any(answered > moment for moment in started):
        return False, "a Run predates its approval Answer"
    return True, [decision.get("id"), answer.get("id")]


def independently_reviewed(pack):
    """Every delivered Build has a review by an engine other than its executor."""
    if (pack.get("mission") or {}).get("state") not in DELIVERED:
        return None
    for run in pack.get("runs") or []:
        engine = (run.get("payload") or {}).get("engine")
        for review in run.get("reviews") or []:
            reviewer = (review.get("payload") or {}).get("reviewer_engine")
            if reviewer and reviewer != engine:
                return True, [run.get("id"), review.get("id")]
    return False, "delivered without a review by a different engine"


def verification_recorded(pack):
    """Every delivered Build has recorded verification evidence."""
    if (pack.get("mission") or {}).get("state") not in DELIVERED:
        return None
    for run in pack.get("runs") or []:
        if run.get("evidence"):
            return True, [run.get("id"), *[node.get("id") for node in run["evidence"][:3]]]
    return False, "delivered without verification evidence"


BUILD_RULES = {"approved_before_run": approved_before_run, "independently_reviewed": independently_reviewed,
               "verification_recorded": verification_recorded}


def _security_rules(state_dir, now):
    from .security_findings import load_exceptions
    from .security_triage import report
    findings, exceptions = report(state_dir, now=now), load_exceptions(state_dir)
    open_blocking = [row["fingerprint"] for row in findings
                     if row["severity"] in ("critical", "high") and row["status"] in ("unknown", "confirmed",
                                                                                         "reopened", "open_again")]
    long_exceptions = [row["fingerprint"] for row in exceptions
                       if (row.get("expires_at") or 0) - (row.get("recorded_at") or 0) > 90 * 86400]
    return {"no_open_blocking_findings": (not open_blocking, open_blocking,
                [{"finding": row["fingerprint"], "status": row["status"], "severity": row["severity"]}
                 for row in findings]),
            "exceptions_time_bound": (not long_exceptions, long_exceptions,
                [{"exception": row["fingerprint"], "recorded_at": row.get("recorded_at"),
                  "expires_at": row.get("expires_at")} for row in exceptions])}


def _in_period(created_at, start, end) -> bool:
    try:
        moment = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return start <= moment < end


def evaluate(controls, packs, *, start, end, state_dir=None, now=None,
             repository_root=None, truncated=False) -> dict:
    """``packs`` are evidence packs; only those created inside [start, end) count."""
    in_period = [pack for pack in packs if _in_period((pack.get("mission") or {}).get("created_at"), start, end)]
    truncated = truncated or len(in_period) > MAX_BUILDS
    in_period = in_period[:MAX_BUILDS]
    security = _security_rules(state_dir, now) if state_dir is not None else {}
    results = []
    for control in controls:
        rule = control.get("rule")
        row = {"id": control.get("id"), "title": control.get("title"), "rule": rule}
        if rule in BUILD_RULES:
            evidence, omissions = [], []
            for pack in in_period:
                outcome = BUILD_RULES[rule](pack)
                if outcome is None:
                    continue
                ok, detail = outcome
                mission_id = (pack.get("mission") or {}).get("id")
                (evidence if ok else omissions).append(
                    {"mission_id": mission_id, **({"nodes": detail} if ok else {"reason": detail})})
            row.update(status="met" if not omissions else "omissions", evidence=evidence, omissions=omissions)
        elif rule in security:
            ok, offenders, citations = security[rule]
            row.update(status="met" if ok else "omissions", evidence=citations if ok else [],
                       omissions=[{"finding": item} for item in offenders])
        else:
            row.update(status="unsupported", evidence=[], omissions=[],
                       detail=f"no rule named {rule!r}; supported: {sorted([*BUILD_RULES, *security])}")
        results.append(row)
    period = {"from": start.isoformat(), "to": end.isoformat()}
    scope = {"period": period, "repository_root": repository_root,
             "builds": [{"mission_id": pack["mission"]["id"], "pack_digest": pack.get("pack_digest")}
                        for pack in in_period], "truncated": truncated}
    return {"schema": SCHEMA, "period": period, "scope": scope,
            "builds_in_period": len(in_period), "controls": results,
            "met": sum(row["status"] == "met" for row in results),
            "not_met": [row["id"] for row in results if row["status"] != "met"]
                       + (["scope.truncated"] if truncated else [])}


def load_controls(path) -> list[dict]:
    data = json.loads(Path(path).read_text())
    controls = data.get("controls") if isinstance(data, dict) else data
    if not isinstance(controls, list) or not all(isinstance(c, dict) and c.get("id") for c in controls):
        raise ValueError("controls.invalid: expected a list of objects with an id and a rule")
    return controls


def packs_for_period(graph, start, end, *, repository_root=None, limit=MAX_BUILDS) -> tuple[list[dict], bool]:
    """Return bounded packs and whether another Build matched the repository/period."""
    from .evidence import evidence_pack
    from .projections import canonical_mission_rows
    packs = []
    if not 0 < limit <= MAX_BUILDS:
        raise ValueError("controls.invalid_limit")
    for row in canonical_mission_rows(graph, repository_root=repository_root, tolerate_missing=True):
        node = graph.get(str(row["mission_id"]))
        if node is not None and _in_period(node.created_at, start, end):
            if len(packs) >= limit:
                return packs, True
            packs.append(evidence_pack(graph, node.id, mission_state=str(row["state"])))
    return packs, False


def verify_scope(result) -> dict:
    """Check the exported inventory and control citations without a graph or ledger."""
    errors = []
    try:
        scope = result["scope"]
        if scope["period"] != result["period"]:
            errors.append("scope period disagrees with result")
        period = scope["period"]
        start, end = (datetime.fromisoformat(period[key].replace("Z", "+00:00")) for key in ("from", "to"))
        if start >= end or not isinstance(scope["repository_root"], str) or not scope["repository_root"]:
            errors.append("scope requires a repository root and a nonempty period")
        if scope["truncated"] is not False:
            errors.append("scope is truncated or its truncation status is unknown")
        builds = scope["builds"]
        if not isinstance(builds, list):
            raise ValueError("invalid Build list")
        mission_ids = [row["mission_id"] for row in builds]
        if not all(isinstance(item, str) and item for item in mission_ids) or len(set(mission_ids)) != len(builds):
            errors.append("scope Build ids are invalid or duplicated")
        if not all(re.fullmatch(r"sha256:[0-9a-f]{64}", row["pack_digest"]) for row in builds):
            errors.append("scope Build pack digest is invalid")
        if type(result["builds_in_period"]) is not int or result["builds_in_period"] != len(builds):
            errors.append("scope Build count disagrees with builds_in_period")
        if len(builds) > MAX_BUILDS:
            errors.append("scope exceeds the Build bound")
        cited = {item["mission_id"] for row in result["controls"]
                 for item in [*row["evidence"], *row["omissions"]]
                 if isinstance(item, dict) and "mission_id" in item}
        missing = cited - set(mission_ids)
        if missing:
            errors.append(f"cited Builds missing from scope: {sorted(missing)}")
    except (KeyError, TypeError, ValueError, AttributeError):
        errors.append("scope missing or malformed")
    return {"ok": not errors, "errors": errors}


def search(result, term) -> list[dict]:
    """Every control whose id, evidence or omissions contain the literal term."""
    if not term:
        return []
    return [row for row in result["controls"]
            if term in str(row["id"]) or term in json.dumps([row["evidence"], row["omissions"]], ensure_ascii=False)]


def export(result, out_dir, *, state_dir) -> dict:
    """Write the evaluation as a signed package (verify with agentos audit verify)."""
    from .audit_package import _canonical, _write_package, signing_key
    import time
    extra = {"mission_id": None, "signer": "auditor", "created_at": time.time(), "required_records": [],
             "present_records": [], "approver": None, "redacted": False,
             "controls": {"period": result["period"], "not_met": result["not_met"]}}
    return _write_package(out_dir, {"control-evidence.json": _canonical(result)}, extra, signing_key(state_dir))
