"""Compatibility-safe public projection helpers.

Graph nodes remain the source of truth; these small values are navigation
handles for clients and deliberately retain the legacy identifier fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import statistics
from typing import Mapping, Sequence

from .graph import Graph
from .transitions import (
    ACTIVE_STATES,
    FINAL_STATES,
    STUCK_STATES,
    TransitionError,
    check_transition,
)

# Bounded window for historical stage-duration samples. Display-only; never a
# deadline. The scan is capped so stage_progress stays a direct N-bound read.
STAGE_HISTORY_MISSION_LIMIT = 50
STAGE_PROGRESS_MIN_SAMPLE = 5

# Missions that contribute completed stage durations to the historical bucket.
# DRAFT_READY is included because delivery is a real completed pipeline stage
# even though it is not a FINAL_STATES terminal.
TERMINAL_STAGE_HISTORY_STATES: frozenset[str] = frozenset(
    FINAL_STATES | STUCK_STATES | {"DRAFT_READY"}
)

_WORKFLOW_TRANSITION_KIND = "workflow.transition"
#: What the failed-Build recovery scan matches in a produced Event: an
#: infrastructure trigger, an infrastructure kind marker, or an incomplete run.
RECOVERY_INFRA_TRIGGERS = ("verify_infra_fail", "review_infra_fail", "launch_failed", "supervisor_lost")
RECOVERY_INFRA_KIND_MARKERS = ("infrastructure", "supervisor_lost", "runner_lost")
RECOVERY_INCOMPLETE_KIND = "run.incomplete"


def mission_recovery_events(graph, mission_id: str) -> list:
    """``(edge, node)`` pairs from the Mission's produced edges for the recovery scan.

    The native store returns only Events the scan can match, so a Mission's
    queue, capacity and grade history stays in the database (#1241). The
    scan still applies its own checks to every pair it receives.
    """
    from .storage.summary_reads import recovery_events
    return recovery_events(graph, mission_id)


def canonical_mission_rows(
    graph: Graph, *, mission_id: str | None = None,
    states: tuple[str, ...] | None = None,
    repository_root: str | None = None,
    bound: tuple[str, str] | None = None,
    limit: int | None = None,
    tolerate_missing: bool = False,
) -> list[dict]:
    """Read operational mission rows through the reducer's state authority.

    ``mission_workflow`` owns state/version when its row exists. A mission not
    yet adopted by the reducer keeps ``missions.state`` at workflow version
    zero. State filtering follows that authority choice; ordering and cursors
    deliberately remain on the operational row timestamps. Epoch-2 roots
    always carry the reducer tables, so this is the one query shape.
    """
    if hasattr(graph, 'database') and mission_id is None and bound is None and limit is None:
        from .storage.mission_rows import PostgresMissionRows
        return PostgresMissionRows(graph.database, graph.scope, graph.project).all_current(
            states=states, repository_root=repository_root)
    return graph.mission_rows(mission_id=mission_id, states=states,
                              repository_root=repository_root, bound=bound,
                              limit=limit, tolerate_missing=tolerate_missing)


@dataclass(frozen=True)
class MissionSettlement:
    """Displayed settlement facts without changing canonical lifecycle truth."""

    displayed_state: str | None
    merged: bool
    superseded_by: str | None


def supersession_reference(node):
    """Validate one recorded transition before using its display reference."""
    terminal_state = node.payload.get('state')
    if (node.type != 'Event' or node.payload.get('kind') != 'workflow.transition'
            or terminal_state not in FINAL_STATES):
        return None
    prior_state, trigger = node.payload.get('prior_state'), node.payload.get('trigger')
    if not isinstance(prior_state, str) or not isinstance(trigger, str):
        return None
    try:
        check_transition(prior_state, terminal_state, trigger)
    except TransitionError:
        return None
    detail = node.payload.get('detail')
    reference = detail.get('superseded_by') if isinstance(detail, dict) else None
    normalized = str(reference or '').strip()
    return (str(node.payload.get('at') or node.created_at), node.id, normalized) if normalized else None


class MissionSettlementProjection:
    """Exact read projection of externally settled Missions.

    Merged-ness is canonical MERGED state alone. Referenced cancellation is
    mission-local and follows asserted graph edges.
    """

    def __init__(self, graph: Graph) -> None:
        self.graph = graph

    def superseded_by(self, mission_id: str) -> str | None:
        found: list[tuple[str, str, str]] = []
        for node in mission_transition_events(self.graph, mission_id):
            reference = supersession_reference(node)
            if reference is not None:
                found.append(reference)
        return max(found)[2] if found else None

    def settlement(
        self, mission_id: str, state: str | None, run_id: str | None,
    ) -> MissionSettlement:
        merged = state == "MERGED"
        superseded_by = self.superseded_by(mission_id)
        return MissionSettlement(
            displayed_state=displayed_mission_state(
                state, merged=merged, superseded_by=superseded_by,
            ),
            merged=merged,
            superseded_by=superseded_by,
        )


def displayed_mission_state(
    state: str | None, *, merged: bool = False,
    superseded_by: str | None = None,
) -> str | None:
    """Derive the operator label without changing lifecycle truth.

    Canonical MERGED is strongest.  A referenced close-out is next; its
    canonical state remains CANCELLED.  Everything else is displayed as the
    reducer recorded it.

    ALREADY_SATISFIED shares the MERGED display bucket for now: it is a
    distinct non-failure terminal canonically (see transitions.py), but it
    has no display phrase of its own yet — that is a follow-up
    ui-surface-parity mission, deliberately out of scope here.
    """
    if state in ("MERGED", "ALREADY_SATISFIED") or merged:
        return "MERGED"
    if state == "CANCELLED" and superseded_by:
        return "SUPERSEDED"
    return state


def certificate_complete(certificate: Mapping | None, *, legacy: bool) -> bool:
    """One completion reducer for lifecycle and aggregate projections.

    Historical missions without an authored certificate vocabulary keep their
    recorded lifecycle projection.  Once criteria are present, no caller may
    turn a non-complete certificate green independently.
    """
    if not isinstance(certificate, Mapping) or not certificate.get("applicable"):
        return legacy
    return certificate.get("complete") is True


def node_ref(node_id: str | None, node_type: str, label: str | None) -> dict | None:
    if not node_id:
        return None
    return {"id": str(node_id), "type": node_type,
            "label": str(label or node_id)}


def wait_age_seconds(entered_at: str | None, *, now: datetime | None = None) -> int:
    if not entered_at:
        return 0
    try:
        stamp = datetime.fromisoformat(str(entered_at).replace("Z", "+00:00"))
        current = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0, int((current - stamp).total_seconds()))
    except (TypeError, ValueError):
        return 0


def _parse_iso_timestamp(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _mission_engine(payload: Mapping[str, object] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    return str(payload.get("engine") or "").strip()


def _mission_risk_tier(payload: Mapping[str, object] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    routing = payload.get("routing")
    if not isinstance(routing, Mapping):
        return ""
    return str(routing.get("risk_tier") or "").strip()


def mission_transition_events(graph, mission_id: str) -> list:
    """The Mission's produced ``workflow.transition`` Events, any order.

    Reads that kind only. A Mission also produces Events, Receipts and
    Evidence that grow with its history; reading every produced neighbor
    made each board and status row cost O(history) (#1241).
    """
    produced_events = getattr(graph, "produced_events", None)
    if callable(produced_events):
        return list(produced_events(mission_id, kind=_WORKFLOW_TRANSITION_KIND))
    return [node for _, node in graph.neighbors(mission_id, edge_type="produced", direction="out")
            if node.type == "Event" and node.payload.get("kind") == _WORKFLOW_TRANSITION_KIND]


def _workflow_transition_events(graph: Graph, mission_id: str) -> list:
    """Mission-produced workflow.transition Events, oldest first.

    Matches the produced-edge walk in ``bundles.collect_mission_bundle`` and
    filters to the workflow-reducer trail used for stage timing.
    """
    return sorted(
        mission_transition_events(graph, mission_id),
        key=lambda node: (
            str(node.payload.get("at") or node.created_at or ""),
            str(node.payload.get("version") or ""),
            node.id,
        ),
    )


def mission_stage_durations(
    graph: Graph, mission_id: str,
) -> list[tuple[str, float]]:
    """Completed stage durations for one mission from consecutive transitions.

    Duration of stage S is the seconds between the transition Event that
    entered S and the next transition Event's ``at`` timestamp. The final
    (still-open or terminal-entry) stage has no successor and is omitted.
    """
    events = _workflow_transition_events(graph, mission_id)
    durations: list[tuple[str, float]] = []
    for index in range(len(events) - 1):
        stage = str(events[index].payload.get("state") or "").strip()
        if not stage:
            continue
        start = _parse_iso_timestamp(
            events[index].payload.get("at") or events[index].created_at)
        end = _parse_iso_timestamp(
            events[index + 1].payload.get("at") or events[index + 1].created_at)
        if start is None or end is None:
            continue
        seconds = (end - start).total_seconds()
        if seconds < 0:
            continue
        durations.append((stage, float(seconds)))
    return durations


def stage_duration_percentiles(
    samples: Sequence[float],
) -> dict[str, int | float | None]:
    """p50/p90 for one bucket, carrying sample_size for thin-sample detection.

    p50 uses ``statistics.median`` (same precedent as scoreboard approval
    latency). p90 is the inclusive linear-interpolated 90th percentile.
    """
    values = [float(sample) for sample in samples]
    size = len(values)
    if size == 0:
        return {"sample_size": 0, "p50_seconds": None, "p90_seconds": None}
    p50 = float(statistics.median(values))
    if size == 1:
        p90 = values[0]
    else:
        ordered = sorted(values)
        rank = 0.9 * (size - 1)
        low = int(math.floor(rank))
        high = int(math.ceil(rank))
        if low == high:
            p90 = ordered[low]
        else:
            weight = rank - low
            p90 = ordered[low] * (1.0 - weight) + ordered[high] * weight
    return {
        "sample_size": size,
        "p50_seconds": round(p50, 1),
        "p90_seconds": round(float(p90), 1),
    }


def collect_stage_duration_buckets(
    graph: Graph,
    *,
    repository_root: str,
    limit: int = STAGE_HISTORY_MISSION_LIMIT,
) -> dict[tuple[str, str, str], list[float]]:
    """Bucket completed stage durations for the last N terminal missions.

    Keys are ``(stage, engine, risk_tier)``. The scan is hard-capped at
    ``limit`` terminal missions in ``repository_root`` — never a full-graph
    walk. Terminal here means currently in FINAL_STATES, STUCK_STATES, or
    DRAFT_READY.
    """
    root = str(repository_root or "").strip()
    if not root:
        return {}
    window = max(0, int(limit))
    if window == 0:
        return {}
    rows = canonical_mission_rows(
        graph,
        states=tuple(sorted(TERMINAL_STAGE_HISTORY_STATES)),
        repository_root=root,
        limit=window,
    )
    buckets: dict[tuple[str, str, str], list[float]] = {}
    for row in rows:
        mission_id = str(row.get("mission_id") or "")
        if not mission_id:
            continue
        node = graph.get(mission_id)
        payload = node.payload if node is not None else {}
        engine = _mission_engine(payload)
        risk_tier = _mission_risk_tier(payload)
        for stage, seconds in mission_stage_durations(graph, mission_id):
            key = (stage, engine, risk_tier)
            buckets.setdefault(key, []).append(seconds)
    return buckets


def stage_bucket_historical(
    buckets: Mapping[tuple[str, str, str], Sequence[float]],
    *,
    stage: str,
    engine: str,
    risk_tier: str,
) -> dict[str, int | float | None] | None:
    """Percentiles for one (stage, engine, risk_tier) bucket, or None if empty."""
    samples = list(buckets.get((stage, engine, risk_tier), ()))
    if not samples:
        return None
    return stage_duration_percentiles(samples)


def current_stage_elapsed_seconds(
    graph: Graph,
    mission_id: str,
    *,
    state: str | None,
    now: datetime | None = None,
) -> int | None:
    """Seconds spent in the current active pipeline stage, or None.

    Only ACTIVE_STATES missions report elapsed time. Display-only: elapsed
    time never changes a verdict or acts as a deadline.
    """
    current = str(state or "").strip().upper()
    if current not in ACTIVE_STATES:
        return None
    events = _workflow_transition_events(graph, mission_id)
    entered_at = None
    for node in reversed(events):
        if str(node.payload.get("state") or "").strip().upper() == current:
            entered_at = node.payload.get("at") or node.created_at
            break
    if entered_at is None:
        return None
    return wait_age_seconds(str(entered_at), now=now)


def project_stage_progress(
    graph: Graph | None,
    *,
    mission_id: str,
    state: str | None,
    engine: str | None = None,
    risk_tier: str | None = None,
    repository_root: str | None = None,
    now: datetime | None = None,
    history_limit: int = STAGE_HISTORY_MISSION_LIMIT,
) -> dict | None:
    """Build the display-only stage_progress payload, or None when gated off.

    Returns None when the mission is not in ACTIVE_STATES, history has fewer
    than five samples for the (stage, engine, risk_tier) bucket, the graph is
    absent, or current-stage entry time cannot be determined.
    """
    if graph is None:
        return None
    current = str(state or "").strip().upper()
    if current not in ACTIVE_STATES:
        return None
    mission = str(mission_id or "").strip()
    if not mission:
        return None
    elapsed = current_stage_elapsed_seconds(
        graph, mission, state=current, now=now)
    if elapsed is None:
        return None
    node = graph.get(mission)
    payload = node.payload if node is not None else {}
    resolved_engine = (
        str(engine).strip() if engine not in (None, "")
        else _mission_engine(payload)
    )
    resolved_tier = (
        str(risk_tier).strip() if risk_tier not in (None, "")
        else _mission_risk_tier(payload)
    )
    root = str(repository_root or "").strip()
    if not root and isinstance(payload, Mapping):
        repository = payload.get("repository")
        if isinstance(repository, Mapping):
            root = str(repository.get("root") or "").strip()
    if not root:
        return None
    buckets = collect_stage_duration_buckets(
        graph, repository_root=root, limit=history_limit)
    historical = stage_bucket_historical(
        buckets, stage=current, engine=resolved_engine, risk_tier=resolved_tier)
    if (historical is None
            or int(historical.get("sample_size") or 0)
            < STAGE_PROGRESS_MIN_SAMPLE):
        return None
    return {
        "stage": current,
        "elapsed_seconds": int(elapsed),
        "historical": {
            "sample_size": int(historical["sample_size"] or 0),
            "p50_seconds": historical["p50_seconds"],
            "p90_seconds": historical["p90_seconds"],
        },
    }
