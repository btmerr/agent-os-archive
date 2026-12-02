"""The scoreboard's ``autonomy`` block: one page the owner reads once a week.

Each row is reported for the last 24 hours and the last 7 days, read from
the same mission bundles the scoreboard already collected and bounded by the
planner's ``ROUTING_HISTORY_MISSIONS`` cap. Nothing here is a verdict
surface: an empty window says so, and the dollar figure is an estimate.

An owner touch follows ``tools/brain_zero_touch_report.py`` exactly: after
the mission's approval, any Answer by a non-internal actor on a card that
decides the mission (a grant-driven Answer is recorded by an internal actor
and is never a touch), any ``workflow.transition`` driven by a non-internal
actor (retry, cancel, manual merge), and any planning reply by a
non-internal actor. The internal-actor rule is imported from that tool, not
restated here.

The separate ``owner_interventions`` summary classifies observed records for
all selected mission states, including initial approvals and planning replies.
It does not change the post-approval touch definition above.
"""

from __future__ import annotations

import json
import math
import statistics
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .usage import parse_timestamp

#: Window label -> length in days. Both rows are always reported.
WINDOWS = (("24h", 1), ("7d", 7))

NIGHTLY_GATE_EVENT_KIND = "deploy.nightly_full_gate"
RECOVERY_EVENT_KIND = "delivery.recovery_requested"
TRANSITION_KIND = "workflow.transition"
APPROVAL_TRIGGERS = frozenset({"approve", "admission"})

#: Fly Machine prices, read from https://docs.fly.io/about/pricing on
#: 2026-10-12 (the calculator's ``iad`` rates; every Agent OS Machine runs
#: in ``lax``, which Fly lists at a different price, so the figure is an
#: estimate). RAM is charged only beyond the preset's included amount.
FLY_PRICE_TABLE = {
    "read_from": "https://docs.fly.io/about/pricing",
    "read_on": "2026-10-12",
    "region_priced": "iad",
    "usd_per_vcpu_second": {"shared": 0.0000008465, "performance": 0.000012732},
    "usd_per_additional_gb_second": 0.000002316,
    "included_ram_mb_per_vcpu": {"shared": 256, "performance": 2048},
}

#: Machine sizes in use when hosts.json or the Fly configs cannot be read.
#: ``core`` and ``exec`` mirror fly.core.toml / fly.exec.toml, ``gate_shard``
#: the guest in agentos/runner/fly_gate.py, ``check_cell`` CELL_GUEST in
#: agentos/runner/fly_verify.py.
DEFAULT_MACHINE_SIZES = {
    "core": {"cpu_kind": "performance", "cpus": 4, "memory_mb": 12288},
    "exec": {"cpu_kind": "performance", "cpus": 4, "memory_mb": 8192},
    "gate_shard": {"cpu_kind": "performance", "cpus": 2, "memory_mb": 4096},
    "check_cell": {"cpu_kind": "performance", "cpus": 4, "memory_mb": 8192},
}

#: The exec minutes ledger (agentos/runner/fly_exec.py) keeps this many days.
LEDGER_HORIZON_DAYS = 2
LEDGER_FILENAME = "fly-exec-minutes.json"
LEDGER_SCHEMA = "agentos.fly-exec-minutes.v1"

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _zero_touch_tool():
    tools_dir = str(_REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import brain_zero_touch_report
    return brain_zero_touch_report


def _when(node) -> datetime | None:
    """A node's time: its payload ``at`` (ISO or epoch seconds) or created_at."""
    at = node.payload.get("at")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        try:
            return datetime.fromtimestamp(at, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return parse_timestamp(at) or parse_timestamp(node.created_at)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _stats(values: list[float]) -> dict:
    return {"count": len(values),
            "median_seconds": round(statistics.median(values), 1) if values else None,
            "p90_seconds": round(_percentile(values, 0.9), 1) if values else None}


# -- missions ----------------------------------------------------------------

def _transition_times(bundle):
    """``(started_at, approval_marker_id)`` from the mission's transitions."""
    started, marker = None, None
    for event in bundle.events:
        payload = event.payload
        if payload.get("kind") != TRANSITION_KIND:
            continue
        if payload.get("state") == "APPROVED" and payload.get("trigger") in APPROVAL_TRIGGERS and marker is None:
            marker = event.id
        if payload.get("state") == "RUNNING" and started is None:
            started = _when(event)
            marker = marker or event.id
    if started is None and bundle.runs:
        started = parse_timestamp(bundle.runs[0].run.created_at)
    return started, marker


def _touches_after(graph, bundle, marker: str) -> int:
    tool = _zero_touch_tool()

    def actor_touch(creator: object) -> bool:
        actor = str(creator or "")
        return bool(actor) and not tool.internal_actor(actor)

    count = 0
    for _decision, answers in bundle.decisions:
        count += sum(1 for answer in answers if answer.id > marker
                     and answer.payload.get("choice") != "withdrawn"
                     and actor_touch(answer.provenance.get("creator")))
    for event in bundle.events:
        payload = event.payload
        if (payload.get("kind") == TRANSITION_KIND and event.id > marker
                and actor_touch(payload.get("actor"))):
            count += 1
    # The bundle's conversation is the current head of the planning thread;
    # a reply is any revision in that thread recorded after the approval.
    frontier, seen = [bundle.conversation] if bundle.conversation is not None else [], set()
    while frontier:
        current = frontier.pop()
        if current.id in seen or current.type != "Conversation":
            continue
        seen.add(current.id)
        if current.id > marker and actor_touch(current.provenance.get("creator")):
            count += 1
        for direction in ("in", "out"):
            frontier.extend(node for _, node in graph.neighbors(
                current.id, edge_type="supersedes", direction=direction))
    return count


def _origin_time(bundle) -> datetime | None:
    for node in (bundle.idea, bundle.conversation, bundle.mission):
        if node is not None:
            parsed = parse_timestamp(node.created_at)
            if parsed is not None:
                return parsed
    return None


INTERVENTION_CAUSES = ("approval", "recovery", "steering", "false_block", "other")
_RECOVERY_KINDS = frozenset({
    "pipeline_recovery", "delivery_recovery", "recovery_unpark", "engine_reroute",
    "github_quota_recovery", "merged_head_mismatch", "wedged_idle",
    "fix_exhausted_disposition", "block_remedy",
})
_RECOVERY_ACTIONS = frozenset({
    "retry", "retry_run", "retry_pipeline", "retry_delivery", "resume", "unpark",
})
_STEERING_ACTIONS = frozenset({"reply", "revise", "cancel", "discard", "abandon"})


def _owner_actor(actor) -> bool:
    return bool(actor) and not _zero_touch_tool().internal_actor(str(actor))


def _intervention_cause(payload, decision=None, *, reply=False) -> str:
    """Classify structured facts only; free text and refusals prove no cause.

    No false-block writer is assumed: only an explicit boolean judgment or
    the exact structured judgment value is credited on the read side.
    """
    detail = payload.get("detail")
    facts = [payload, decision or {}, detail if isinstance(detail, dict) else {}]
    if any(fact.get("false_block") is True or fact.get("judgment") == "false_block"
           for fact in facts):
        return "false_block"
    kind = (decision or {}).get("kind")
    action = payload.get("trigger") or (decision or {}).get("action") or payload.get("action")
    if kind in _RECOVERY_KINDS or action in _RECOVERY_ACTIONS:
        return "recovery"
    if (action in {"approve", "gate_spec", "amendment_approved", "amendment_rejected"}
            or (payload.get("choice") == "approve"
                and "approve" in ((decision or {}).get("options") or []))
            or kind == "envelope_amendment"):
        return "approval"
    if reply or action in _STEERING_ACTIONS or payload.get("choice") in _STEERING_ACTIONS:
        return "steering"
    return "other"


def _planning_interventions(graph, conversation):
    """Yield replies once, including owner turns in oracle-authored revisions."""
    frontier, seen = [conversation] if conversation is not None else [], set()
    while frontier:
        current = frontier.pop()
        if current.id in seen or current.type != "Conversation":
            continue
        seen.add(current.id)
        parents = [node for _, node in graph.neighbors(
            current.id, edge_type="supersedes", direction="out")
            if node.type == "Conversation"]
        frontier.extend(parents)
        frontier.extend(node for _, node in graph.neighbors(
            current.id, edge_type="supersedes", direction="in")
            if node.type == "Conversation")
        turns = current.payload.get("turns")
        if isinstance(turns, list):
            # Transcripts are cumulative. Only the suffix added by this
            # revision represents new actions; a root prompt is not a reply.
            prefixes = [parent.payload.get("turns", []) for parent in parents]
            inherited = max((len(old) for old in prefixes
                             if isinstance(old, list) and turns[:len(old)] == old),
                            default=len(turns))
            for index, turn in enumerate(turns[inherited:], start=inherited):
                if isinstance(turn, dict) and _owner_actor(turn.get("role")):
                    yield f"{current.id}:turn:{index}", turn
        elif parents and _owner_actor(current.provenance.get("creator")):
            yield current.id, current.payload


def _transition_answer(payload, answers, decisions, bundle):
    """Resolve only recorded links, never guess from timestamps or retries."""
    detail = payload.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    for facts in (payload, detail):
        answer_id = facts.get("answer_id") or facts.get("answer")
        if isinstance(answer_id, str) and answer_id in answers:
            return answer_id
    decision_id = (detail.get("decision_id") or detail.get("decision")
                   or payload.get("decision_id") or payload.get("decision"))
    choice = detail.get("choice") or payload.get("choice")
    linked = [answer for answer in decisions.get(str(decision_id), [])
              if answer.provenance.get("creator") == payload.get("actor")
              and (choice is None or answer.payload.get("choice") == choice)]
    if not decision_id and payload.get("trigger") == "approve":
        # The approval writer records both facts against the same Mission,
        # with the Answer bound to its digest, but no direct Answer ID link.
        linked = [answer for decision, candidates in bundle.decisions
                  if decision.payload.get("mission_digest") == bundle.mission.digest
                  for answer in candidates
                  if answer.payload.get("choice") == "approve"
                  and answer.provenance.get("creator") == payload.get("actor")]
    return linked[0].id if len(linked) == 1 else None


def owner_interventions_summary(graph, bundles: Iterable) -> dict:
    """Observed owner actions across selected missions, before and after approval.

    IDs deduplicate shared decisions/conversations across missions. A transition
    naming an Answer (directly or via its Decision) describes that same action.
    Missing historical records cannot be reconstructed from mission state.
    """
    records, answers, decisions = {}, {}, {}
    bundles = list(bundles)
    for bundle in bundles:
        for decision, linked in bundle.decisions:
            decisions[decision.id] = linked
            for answer in linked:
                answers[answer.id] = answer
                if (answer.payload.get("choice") != "withdrawn"
                        and _owner_actor(answer.provenance.get("creator"))):
                    records[answer.id] = _intervention_cause(answer.payload, decision.payload)
    for bundle in bundles:
        for event in bundle.events:
            payload = event.payload
            if payload.get("kind") != TRANSITION_KIND or not _owner_actor(payload.get("actor")):
                continue
            answer_id = _transition_answer(payload, answers, decisions, bundle)
            if answer_id is not None:
                # Invalid/withdrawn/internal Answers cannot reappear as touches.
                cause = _intervention_cause(payload)
                if answer_id in records and (cause == "false_block" or records[answer_id] == "other"):
                    records[answer_id] = cause
                continue
            records[event.id] = _intervention_cause(payload)
        for record_id, payload in _planning_interventions(graph, bundle.conversation):
            records[record_id] = _intervention_cause(payload, reply=True)
    counts = dict.fromkeys(INTERVENTION_CAUSES, 0)
    for cause in records.values():
        counts[cause] += 1
    return {"counts": counts, "total": sum(counts.values()), "coverage": {
        "basis": "observed_records", "missions_considered": len(bundles),
        "complete_historical_coverage": False,
        "sources": ["owner_answers", "owner_workflow_transitions", "planning_replies"],
    }}


def _release_time(bundle) -> datetime | None:
    times = [parse_timestamp(node.created_at) for node in bundle.receipts
             if node.payload.get("effect") == "deploy"
             and node.provenance.get("creator") == "agentos"]
    times = [value for value in times if value is not None]
    return min(times) if times else None


def _mission_facts(graph, bundles: Iterable[tuple[str, object]], merge_times: Mapping[str, datetime | None]) -> list[dict]:
    facts = []
    for mission_id, bundle in bundles:
        started, marker = _transition_times(bundle)
        merged = merge_times.get(mission_id)
        origin = _origin_time(bundle)
        released = _release_time(bundle)
        facts.append({
            "started": started, "merged": merged,
            "touches": _touches_after(graph, bundle, marker) if merged and marker else None,
            "to_merge": (merged - origin).total_seconds() if merged and origin else None,
            "to_live": (released - origin).total_seconds() if released and origin else None,
        })
    return facts


def _mission_window(facts: list[dict], start: datetime, end: datetime) -> dict:
    def inside(value):
        return value is not None and start <= value <= end
    started = sum(1 for fact in facts if inside(fact["started"]))
    merged = [fact for fact in facts if inside(fact["merged"])]
    zero = sum(1 for fact in merged if fact["touches"] == 0)
    to_merge = [fact["to_merge"] for fact in merged if fact["to_merge"] is not None and fact["to_merge"] >= 0]
    to_live = [fact["to_live"] for fact in merged if fact["to_live"] is not None and fact["to_live"] >= 0]
    return {
        "missions_started": started, "missions_merged": len(merged),
        "missions_merged_zero_touch": zero,
        "idea_to_merge": _stats(to_merge),
        "idea_to_live": _stats(to_live) if to_live else {"count": 0, "median_seconds": None,
                                                          "p90_seconds": None, "status": "n/a"},
    }


# -- events ------------------------------------------------------------------

def _nightly_gate(events, start: datetime, end: datetime) -> dict:
    green = red = 0
    for event in events:
        at = _when(event)
        if at is None or not (start <= at <= end):
            continue
        if event.payload.get("passed") is True:
            green += 1
        else:
            red += 1
    return {"runs": green + red, "green": green, "red": red}


def _latest_nightly(events) -> dict | None:
    timed = [(when, node) for node in events if (when := _when(node)) is not None]
    if not timed:
        return None
    at, latest = max(timed, key=lambda pair: pair[0])
    payload = latest.payload
    return {"commit": payload.get("commit"), "passed": payload.get("passed") is True,
            "outcome": payload.get("outcome"), "verdict_path": payload.get("verdict_path"),
            "at": at.isoformat() if at else None}


def _rearms(events, start: datetime, end: datetime) -> int:
    count = 0
    for event in events:
        payload = event.payload
        if payload.get("automatic_action") is not True or not isinstance(payload.get("rearm"), dict):
            continue
        at = _when(event)
        if at is not None and start <= at <= end:
            count += 1
    return count


# -- Fly Machine minutes -----------------------------------------------------

def usd_per_minute(size: Mapping) -> float | None:
    kind = str(size.get("cpu_kind") or "")
    rates = FLY_PRICE_TABLE["usd_per_vcpu_second"]
    try:
        cpus, memory_mb = int(size.get("cpus")), int(size.get("memory_mb"))
    except (TypeError, ValueError):
        return None
    if kind not in rates or cpus <= 0:
        return None
    included = FLY_PRICE_TABLE["included_ram_mb_per_vcpu"][kind] * cpus
    extra_gb = max(0, memory_mb - included) / 1024
    per_second = cpus * rates[kind] + extra_gb * FLY_PRICE_TABLE["usd_per_additional_gb_second"]
    return round(per_second * 60, 6)


def machine_sizes(state_root: Path | None) -> tuple[dict, dict]:
    """``(sizes by role, exec app -> size)`` from the configs in reach."""
    sizes = {role: dict(size) for role, size in DEFAULT_MACHINE_SIZES.items()}
    apps: dict[str, dict] = {}
    try:
        core = tomllib.loads((_REPO_ROOT / "fly.core.toml").read_text(encoding="utf-8"))
        vm = (core.get("vm") or [{}])[0]
        tokens = str(vm["size"]).split("-")  # "performance-4x", "shared-cpu-4x"
        sizes["core"] = {"cpu_kind": tokens[0], "cpus": int(tokens[-1].rstrip("x")),
                         "memory_mb": int(str(vm["memory"]).lower().removesuffix("gb")) * 1024}
    except (OSError, KeyError, ValueError, IndexError, TypeError, tomllib.TOMLDecodeError):
        pass
    if state_root is not None:
        try:
            raw = json.loads((Path(state_root) / "hosts.json").read_text(encoding="utf-8"))
            entries = raw.get("hosts") if isinstance(raw, dict) else raw
            for entry in entries or ():
                fly = entry.get("fly") if isinstance(entry, dict) else None
                size = fly.get("size") if isinstance(fly, dict) else None
                if isinstance(fly, dict) and isinstance(fly.get("app"), str) and isinstance(size, dict):
                    apps[fly["app"]] = {"cpu_kind": str(size.get("cpu_kind")),
                                        "cpus": int(size.get("cpus")), "memory_mb": int(size.get("memory_mb"))}
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return sizes, apps


def _ledger_intervals(state_root: Path | None) -> list[dict] | None:
    if state_root is None:
        return None
    path = Path(state_root) / LEDGER_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = payload.get("intervals") if isinstance(payload, dict) and payload.get("schema") == LEDGER_SCHEMA else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def _exec_minutes(intervals: list[dict], start: float, end: float) -> dict[str, float]:
    minutes: dict[str, float] = {}
    for row in intervals:
        try:
            opened, closed = float(row["start"]), float(end if row.get("end") is None else row["end"])
        except (KeyError, TypeError, ValueError):
            continue
        overlap = min(closed, end) - max(opened, start)
        if overlap > 0:
            app = str(row.get("app") or "unknown")
            minutes[app] = minutes.get(app, 0.0) + overlap / 60
    return minutes


def _fly_window(intervals, sizes, apps, start: datetime, end: datetime, days: int) -> dict:
    exec_size = sizes["exec"]
    by_app = _exec_minutes(intervals or [], start.timestamp(), end.timestamp())
    exec_minutes = sum(by_app.values())
    exec_usd = sum(minutes * (usd_per_minute(apps.get(app) or exec_size) or 0.0)
                   for app, minutes in by_app.items())
    core_minutes = (end - start).total_seconds() / 60
    core_usd = core_minutes * (usd_per_minute(sizes["core"]) or 0.0)
    return {
        "exec_machine_minutes": round(exec_minutes, 1) if intervals is not None else None,
        "exec_by_app": {app: round(minutes, 1) for app, minutes in sorted(by_app.items())},
        "exec_ledger_coverage": ("unavailable" if intervals is None
                                 else "partial" if days > LEDGER_HORIZON_DAYS else "complete"),
        "core_machine_minutes": round(core_minutes, 1),
        "estimated_usd": round(exec_usd + core_usd, 2) if intervals is not None else round(core_usd, 2),
        "estimated_usd_exec": round(exec_usd, 2) if intervals is not None else None,
        "estimated_usd_core": round(core_usd, 2),
    }


# -- entry point -------------------------------------------------------------

def report_state_root(graph) -> Path | None:
    """The state root whose files (hosts.json, the Fly minutes ledger) the
    report may read: recorded on a native snapshot, else the graph's own."""
    recorded = getattr(graph, "_native_state_root", None)
    if recorded:
        return Path(recorded)
    db_path = getattr(graph, "db_path", None)
    return Path(db_path).parent if db_path else None


def autonomy_summary(graph, bundles: Mapping[str, object], merge_times: Mapping[str, datetime | None],
                     *, generated_at: str, state_root: Path | str | None = None,
                     bundle_reader: Callable | None = None) -> dict:
    """Rows for the last 24 h and 7 days over the capped recent missions.

    ``state_root`` defaults to :func:`report_state_root` of ``graph``.
    A ``bundle_reader`` loads complete bundles from a mapping of creation dates.
    """
    from .oracle.planner import ROUTING_HISTORY_MISSIONS
    now = parse_timestamp(generated_at) or datetime.now(timezone.utc)
    state_root = report_state_root(graph) if state_root is None else state_root
    created = lambda identity: str(bundles[identity].mission.created_at if bundle_reader is None else bundles[identity])
    recent = sorted(bundles, key=created, reverse=True)[:ROUTING_HISTORY_MISSIONS]
    read_bundle = bundles.__getitem__ if bundle_reader is None else bundle_reader
    facts = _mission_facts(graph, ((identity, read_bundle(identity)) for identity in recent), merge_times)
    nightly = [node for node in graph.iter_type("Event") if node.payload.get("kind") == NIGHTLY_GATE_EVENT_KIND]
    recovery = [node for node in graph.iter_type("Event") if node.payload.get("kind") == RECOVERY_EVENT_KIND]
    root = Path(state_root) if state_root else None
    intervals = _ledger_intervals(root)
    sizes, apps = machine_sizes(root)
    windows = {}
    for label, days in WINDOWS:
        start = now - timedelta(days=days)
        windows[label] = {
            "days": days, "start": start.isoformat(), "end": now.isoformat(),
            **_mission_window(facts, start, now),
            "nightly_full_gate": _nightly_gate(nightly, start, now),
            "automatic_merge_rearms": _rearms(recovery, start, now),
            "fly": _fly_window(intervals, sizes, apps, start, now, days),
        }
    return {
        "missions_considered": len(recent), "mission_cap": ROUTING_HISTORY_MISSIONS,
        "touch_rule": "tools/brain_zero_touch_report.py: owner Answers, transitions and replies after approval",
        "windows": windows,
        "nightly_full_gate_latest": _latest_nightly(nightly),
        "fly_pricing": {
            **FLY_PRICE_TABLE, "estimate": True,
            "machine_sizes": {role: {**size, "usd_per_minute": usd_per_minute(size)}
                              for role, size in sizes.items()},
            "exec_apps": {app: {**size, "usd_per_minute": usd_per_minute(size)}
                          for app, size in sorted(apps.items())},
            "ledger_horizon_days": LEDGER_HORIZON_DAYS,
            "unmetered_roles": ["gate_shard", "check_cell"],
        },
    }
