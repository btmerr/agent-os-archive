"""Read-only director effort and owner-recovery metrics for accepted outcomes."""

from __future__ import annotations

import statistics
from typing import Mapping, Sequence

from . import owner_effort
from .bundles import MissionBundle, approval_decision
from .graph import Graph
from .projections import MissionSettlementProjection
from .usage import parse_timestamp

# Director effort — read-side summary over accepted outcomes only.
# Every signal is truthfully derived from existing graph data; any requested
# signal that has no real recording yet is reported as explicit
# not_yet_instrumented nulls rather than estimated from timestamps.
_DIRECTOR_EFFORT_MIN_SAMPLE = 5
_DIRECTOR_NOT_YET_KEYS = (
    "interruptions",
    "false_interruptions",
    "steering_turns",
    "plan_revisions",
    "recovery_interventions",
    "notification_actions",
    "evidence_inspection_events",
)
_DIRECTOR_NOT_YET_REASONS = {
    "interruptions": "not_yet_instrumented: no interrupt Event kind emitted",
    "false_interruptions": "not_yet_instrumented: no false-interrupt Event kind emitted",
    "steering_turns": "not_yet_instrumented: no steering-turn Event kind emitted",
    "plan_revisions": "not_yet_instrumented: no plan-revision Event kind emitted",
    "recovery_interventions": "not_yet_instrumented: historical recovery coverage is unknown because no instrumentation-start marker was recorded",
    "notification_actions": "not_yet_instrumented: no notification-open/action Event kind emitted",
    "evidence_inspection_events": "not_yet_instrumented: no evidence-inspection Event kind emitted",
}

_DIRECTOR_INTERNAL_ACTORS = frozenset({
    "agentos", "agentos-policy", "operator-brain", "brain-assistant",
    "brain_canary", "brain_eval", "oracle",
})
_DIRECTOR_RECOVERY_HISTORY_REASON = (
    "No durable instrumentation-start marker proves complete historical "
    "coverage; only coherently recorded recovery answers are counted."
)

def _earliest_intent_timestamp(graph: Graph, bundle: MissionBundle):
    """Earliest intent provenance timestamp, reusing intent_trace resolvers."""
    timestamps = []
    try:
        from .intent_trace import resolve_origin_idea as _resolve_idea
        from .intent_trace import resolve_planning_conversation as _resolve_conv

        idea = _resolve_idea(graph, bundle.mission)
        if idea is not None:
            parsed = parse_timestamp(idea.created_at)
            if parsed is not None:
                timestamps.append(parsed)
        conv = _resolve_conv(graph, bundle.mission)
        if conv is not None:
            parsed = parse_timestamp(conv.created_at)
            if parsed is not None:
                timestamps.append(parsed)
    except Exception:
        pass
    # Also consider directly linked nodes on the bundle (covers test scaffolds)
    for node in (bundle.idea, bundle.conversation):
        if node is not None:
            parsed = parse_timestamp(node.created_at)
            if parsed is not None:
                timestamps.append(parsed)
    if not timestamps:
        return None
    return min(timestamps)


def _spec_ready_timestamp(graph: Graph, bundle: MissionBundle):
    """Mission's SPEC_READY transition time, if recorded."""
    earliest = None
    for _, node in graph.neighbors(bundle.mission.id, edge_type="produced", direction="out"):
        if node.type != "Event":
            continue
        payload = node.payload
        if payload.get("kind") != "workflow.transition":
            continue
        if payload.get("state") != "SPEC_READY":
            continue
        # Prefer durable ``at`` field, fall back to node creation time.
        raw = payload.get("at") or payload.get("created_at") or node.created_at
        parsed = parse_timestamp(str(raw)) if raw is not None else None
        if parsed is None:
            continue
        if earliest is None or parsed < earliest:
            earliest = parsed
    return earliest


def _evidence_completeness(receipt: Mapping) -> tuple[int, int, float | None]:
    claims = receipt.get("claims") if isinstance(receipt, Mapping) else None
    if not isinstance(claims, Mapping):
        return 0, 0, None
    confirmed = 0
    not_recorded = 0
    for value in claims.values():
        if not isinstance(value, Mapping):
            continue
        status = value.get("status")
        if status == "confirmed":
            confirmed += 1
        elif status == "not_recorded":
            not_recorded += 1
    total = confirmed + not_recorded
    frac = round(confirmed / total, 3) if total else None
    return confirmed, not_recorded, frac


def _guarded_rate(numerator: int, denominator: int) -> float | None:
    if not denominator or denominator < _DIRECTOR_EFFORT_MIN_SAMPLE:
        return None
    return round(numerator / denominator, 3)


def _guarded_median(samples: Sequence[float]) -> float | None:
    if len(samples) < _DIRECTOR_EFFORT_MIN_SAMPLE:
        return None
    return round(statistics.median(samples), 1)


def _guarded_mean(samples: Sequence[float]) -> float | None:
    if len(samples) < _DIRECTOR_EFFORT_MIN_SAMPLE:
        return None
    return round(statistics.fmean(samples), 1)


def _guarded_max(samples: Sequence[float]) -> float | None:
    if len(samples) < _DIRECTOR_EFFORT_MIN_SAMPLE:
        return None
    return round(max(samples), 1)


def _not_yet_instrumented() -> dict:
    return {
        key: {"value": None, "reason": _DIRECTOR_NOT_YET_REASONS[key]}
        for key in _DIRECTOR_NOT_YET_KEYS
    }


def _internal_director_actor(actor: str) -> bool:
    value = actor.strip().casefold()
    return (
        not value
        or value in _DIRECTOR_INTERNAL_ACTORS
        or value.startswith("policy:")
    )


def _accumulate_owner_pipeline_recovery(
    graph: Graph, bundle: MissionBundle, acc: dict,
) -> None:
    """Count coherent explicit owner resumes once per recovery Decision.

    ``pipeline.recovery_answered`` is the accepted-action boundary. Plain or
    automatic ``retry_pipeline`` calls emit only ``recovery.pipeline_resumed``
    and therefore cannot enter this projection. Historical actor strings are
    not re-authenticated here; agreement across the Answer and Event plus the
    exact graph bindings is the strongest fact the append-only record carries.
    """
    events_by_run = {
        run_bundle.run.id: [
            event for event in run_bundle.events
            if event.payload.get("kind") == "pipeline.recovery_answered"
        ]
        for run_bundle in bundle.runs
    }
    for decision, answers in bundle.decisions:
        if (decision.payload.get("kind") != "pipeline_recovery"
                or decision.provenance.get("creator") != "agentos"):
            continue
        targets = [
            node.id for _, node in graph.neighbors(
                decision.id, edge_type="decides", direction="out")
            if node.type == "Mission"
        ]
        if targets != [bundle.mission.id] or len(answers) != 1:
            continue
        run_id = decision.payload.get("run_id")
        episode = decision.payload.get("pipeline_episode")
        stage = decision.payload.get("pipeline_stage")
        if (not isinstance(run_id, str) or run_id not in events_by_run
                or not isinstance(episode, str) or not episode
                or not isinstance(stage, str)
                or stage not in {"VERIFYING", "REVIEWING"}
                or not episode.startswith(f"{run_id}:{stage}:")
                or "resume" not in (decision.payload.get("options") or [])):
            continue
        answer = answers[0]
        actor = answer.payload.get("approver")
        answer_targets = [
            node.id for _, node in graph.neighbors(
                answer.id, edge_type="answers", direction="out")
            if node.type == "Decision"
        ]
        if (answer.payload.get("choice") != "resume"
                or not isinstance(actor, str)
                or _internal_director_actor(actor)
                or answer.provenance.get("creator") != actor
                or answer.payload.get("pipeline_episode") != episode
                or answer_targets != [decision.id]):
            continue
        coherent = any(
            event.payload.get("decision_id") == decision.id
            and event.payload.get("choice") == "resume"
            and event.payload.get("actor") == actor
            and event.provenance.get("creator") == "agentos"
            and [
                node.id for _, node in graph.neighbors(
                    event.id, edge_type="produced", direction="in")
                if node.type == "Run"
            ] == [run_id]
            for event in events_by_run[run_id]
        )
        if coherent:
            acc["_recovery_interventions"].setdefault(decision.id, {
                "mission_id": bundle.mission.id,
                "run_id": run_id,
                "actor": actor,
            })


def _accumulate_director_effort(
    graph: Graph,
    bundle: MissionBundle,
    row: Mapping,
    settlements: MissionSettlementProjection,
    self_slug: str | None,
    acc: dict,
    *, repo_slug: str,
) -> None:
    """Classify accepted outcomes and accumulate director signals."""
    # Lazy import to keep compute's import surface minimal and avoid cycles.
    try:
        from .outcome import outcome_receipt as _outcome_receipt
    except Exception:
        return
    try:
        settlement = settlements.settlement(
            bundle.mission.id,
            str(row.get("state") or ""),
            str(row.get("run_id") or "") or None,
        )
    except Exception:
        return
    try:
        receipt = _outcome_receipt(
            graph, bundle,
            mission_state=str(row.get("state") or "") or None,
            settlement_projection=settlements,
        )
    except Exception:
        return
    claims = receipt.get("claims") if isinstance(receipt, Mapping) else None
    owner_status = None
    if isinstance(claims, Mapping):
        owner = claims.get("owner_accepted")
        if isinstance(owner, Mapping):
            owner_status = owner.get("status")
    is_owner_confirmed = owner_status == "confirmed"
    if not is_owner_confirmed:
        return
    # Supersession tracking — accepted but later superseded still informs the
    # reversal/supersession rate, even though it no longer counts as a current
    # accepted outcome for other per-outcome medians.
    is_superseded = bool(settlement.superseded_by)
    acc["_total_accepted_including_superseded"] += 1
    if is_superseded:
        acc["_superseded_accepted"] += 1
        return
    # Non-superseded accepted outcome — contributes to all per-outcome signals.
    acc["_accepted"].append(bundle.mission.id)
    acc.setdefault("_owner_effort", []).append(
        owner_effort.read(graph, bundle.mission.id))
    _accumulate_owner_pipeline_recovery(graph, bundle, acc)
    # Decisions per outcome — reusing the same decision neighbourhood as
    # _accumulate_latency (approval_decision's pairing is consumed separately).
    acc["_decision_counts"].append(len(bundle.decisions))
    pair = approval_decision(bundle)
    if pair is not None and pair[1] is not None:
        asked = parse_timestamp(pair[0].created_at)
        answered = parse_timestamp(pair[1].created_at)
        if asked is not None and answered is not None:
            seconds = (answered - asked).total_seconds()
            if seconds >= 0:
                acc["_latency_samples"].append(seconds)
    earliest = _earliest_intent_timestamp(graph, bundle)
    spec_ready = _spec_ready_timestamp(graph, bundle)
    if earliest is not None and spec_ready is not None:
        delta = (spec_ready - earliest).total_seconds()
        if delta >= 0:
            acc["_intent_plan_samples"].append(delta)
    slug = repo_slug
    if slug == "unknown" or self_slug is None:
        acc["_repo_unknown"] += 1
    elif slug == self_slug:
        acc["_repo_self"] += 1
    else:
        acc["_repo_foreign"] += 1
    confirmed, not_recorded, frac = _evidence_completeness(receipt)
    acc["_evidence_confirmed"] += confirmed
    acc["_evidence_not_recorded"] += not_recorded
    if frac is not None:
        acc["_evidence_fractions"].append(frac)


def _owner_effort_summary(acc: dict, accepted: int) -> dict:
    """Recorded minutes and coverage; absent recordings remain unknown."""
    recorded = [item for item in acc.get("_owner_effort", []) if item["entries"]]
    count = len(recorded)
    total = sum(item["total_minutes"] for item in recorded) if count else None
    by_category = {}
    for category in owner_effort.CATEGORIES:
        minutes = [item["minutes_by_category"][category] for item in recorded
                   if item["minutes_by_category"][category] is not None]
        by_category[category] = sum(minutes) if minutes else None
    status = "unknown" if not count else "complete" if count == accepted else "partial"
    return {
        "accepted_outcomes": accepted,
        "recorded_outcomes": count,
        "unrecorded_outcomes": accepted - count,
        "status": status,
        "total_minutes": total,
        "minutes_by_category": by_category,
        "minutes_per_recorded_outcome": total / count if count else None,
        "minutes_per_accepted_outcome": total / accepted if status == "complete" else None,
    }


def director_effort_summary(acc: dict, self_slug: str | None) -> dict:
    """Finalize the director-effort read projection.

    Rates and medians report null — never 0 — when their sample is empty or
    below ``_DIRECTOR_EFFORT_MIN_SAMPLE``, mirroring ``_rate``'s
    null-on-empty-denominator convention.
    """
    total_non = len(acc.get("_accepted") or [])
    total_inc = int(acc.get("_total_accepted_including_superseded") or 0)
    superseded = int(acc.get("_superseded_accepted") or 0)
    decision_counts: list[int] = list(acc.get("_decision_counts") or [])
    latency_samples: list[float] = list(acc.get("_latency_samples") or [])
    intent_samples: list[float] = list(acc.get("_intent_plan_samples") or [])
    evidence_fractions: list[float] = list(acc.get("_evidence_fractions") or [])
    confirmed = int(acc.get("_evidence_confirmed") or 0)
    not_recorded = int(acc.get("_evidence_not_recorded") or 0)
    repo_self = int(acc.get("_repo_self") or 0)
    repo_foreign = int(acc.get("_repo_foreign") or 0)
    repo_unknown = int(acc.get("_repo_unknown") or 0)
    recovery_interventions = list(
        (acc.get("_recovery_interventions") or {}).values())
    recovery_by_actor: dict[str, int] = {}
    for intervention in recovery_interventions:
        actor = str(intervention["actor"])
        recovery_by_actor[actor] = recovery_by_actor.get(actor, 0) + 1

    decisions_total = sum(decision_counts) if decision_counts else 0

    # Evidence completeness pooled fraction — guarded on the accepted-outcome
    # sample size, not the raw claim count, so a single mission never yields a
    # misleadingly precise fraction even when its claim denominator is large.
    if total_non >= _DIRECTOR_EFFORT_MIN_SAMPLE and (confirmed + not_recorded):
        evidence_fraction = round(confirmed / (confirmed + not_recorded), 3)
    else:
        evidence_fraction = None

    # Per-mission evidence fraction median (guarded).
    evidence_median = _guarded_median(evidence_fractions)

    return {
        "minimum_sample": _DIRECTOR_EFFORT_MIN_SAMPLE,
        "accepted_outcomes": total_non,
        "owner_effort": _owner_effort_summary(acc, total_non),
        "total_accepted_including_superseded": total_inc,
        "superseded": superseded,
        "supersession_rate": _guarded_rate(superseded, total_inc),
        "reversal_rate": _guarded_rate(superseded, total_inc),
        "decisions": {
            "total": decisions_total,
            "per_outcome_mean": _guarded_mean(decision_counts),
            "per_outcome_median": _guarded_median(decision_counts),
            "per_outcome_p50": _guarded_median(decision_counts),
            "count": total_non,
        },
        "approval_latency_seconds": {
            "count": len(latency_samples),
            "mean": _guarded_mean(latency_samples),
            "p50": _guarded_median(latency_samples),
            "median": _guarded_median(latency_samples),
            "max": _guarded_max(latency_samples),
        },
        "intent_to_plan_seconds": {
            "count": len(intent_samples),
            "mean": _guarded_mean(intent_samples),
            "p50": _guarded_median(intent_samples),
            "median": _guarded_median(intent_samples),
            "max": _guarded_max(intent_samples),
        },
        "repository": {
            "self": repo_self,
            "foreign": repo_foreign,
            "unknown": repo_unknown,
            "total": total_non,
            "self_rate": _guarded_rate(repo_self, total_non),
            "foreign_rate": _guarded_rate(repo_foreign, total_non),
            "self_slug": self_slug,
        },
        "evidence_completeness": {
            "confirmed": confirmed,
            "not_recorded": not_recorded,
            "total_considered": confirmed + not_recorded,
            "fraction": evidence_fraction,
            "per_outcome_median_fraction": evidence_median,
        },
        "recovery_interventions": {
            "observed_count": len(recovery_interventions),
            "mission_count": len({
                str(item["mission_id"]) for item in recovery_interventions
            }),
            "by_actor": {
                actor: recovery_by_actor[actor]
                for actor in sorted(recovery_by_actor)
            },
            "history": {
                "status": "unknown",
                "complete": False,
                "reason": _DIRECTOR_RECOVERY_HISTORY_REASON,
            },
        },
        "not_yet_instrumented": _not_yet_instrumented(),
        "insufficient_sample": total_non < _DIRECTOR_EFFORT_MIN_SAMPLE,
    }
