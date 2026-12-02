"""Honest, read-only factory analytics over already-flattened graph rows.

The functions in this module accept mappings and return JSON-safe mappings.
They do not read or write the graph, filesystem, or network.  ``payload_json``
may be either a decoded mapping or a JSON object string.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import statistics
from typing import Iterable, Mapping

from .failure_cause import VERIFICATION_FAILURE_CAUSES
from .usage import parse_timestamp


ACTIVE_PIPELINE_STATES = frozenset({"RUNNING", "VERIFYING", "REVIEWING"})
RECOVERABLE_PIPELINE_STATES = frozenset({
    "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
})
SUCCESSFUL_FINAL_STATES = frozenset({"MERGED", "ALREADY_SATISFIED"})
MISSING_DIFF_LINE_REASON = "actual_changed_line_count_not_recorded_for_usage_event"
UNKNOWN_CAPACITY_REASON = "concurrency_capacity_not_present_in_transition_rows"
GLOBAL_CAPACITY_REASON = (
    "capacity is enforced per repository, engine, and host; no honest single "
    "global denominator exists"
)
NO_COMBINED_INTERVENTION_REASON = (
    "one mission may appear in several gate stages; category counts are not additive"
)

_OUTCOME_EFFECTS = frozenset({
    "notification", "notification_digest", "approval_batch",
})
_ATTEMPT_EFFECTS = frozenset({
    "notification_attempt", "notification_digest_attempt",
    "approval_batch_attempt",
})
_BLOCKED_REVIEW_OUTCOMES = frozenset({
    "blocked", "reviewer_blocked", "rejected", "changes_requested",
    "off_track", "failed",
})
_BROAD_PATHS = frozenset({".", "./", "/", "*", "**", "**/*"})
_RECOVERY_TRIGGERS = frozenset({
    "retry_run", "retry_pipeline", "amendment_approved",
})


def throughput_and_concurrency(
    transition_rows: Iterable[Mapping],
    merge_receipt_rows: Iterable[Mapping] | None = None,
    admission_evidence_rows: Iterable[Mapping] | None = None,
    *,
    observed_until: object | None = None,
) -> dict:
    """Summarize UTC merges and observed active-pipeline intervals.

    An active transition remains active until the next transition for the same
    Mission.  A final active transition is right-censored.  ``observed_until``
    may bound its observed duration but never turns it into a completed interval.
    """
    parsed_until = parse_timestamp(observed_until)
    transitions: dict[str, list[tuple[datetime, str, str]]] = defaultdict(list)
    invalid_rows = 0
    for row in transition_rows:
        payload = _payload(row)
        if payload.get("kind") not in (None, "workflow.transition"):
            continue
        mission_id = _mission_id(row, payload)
        state = _text(
            payload.get("state") or payload.get("to_state") or payload.get("to")
            or row.get("state") or row.get("to_state")
        )
        at = _row_timestamp(row, payload)
        if not mission_id or not state or at is None:
            invalid_rows += 1
            continue
        transitions[mission_id].append((at, state.upper(), _row_id(row)))

    use_merge_receipts = merge_receipt_rows is not None
    merge_by_mission: dict[str, datetime] = {}
    for row in merge_receipt_rows or ():
        payload = _payload(row)
        if _text(row.get("effect") or payload.get("effect")) != "merge":
            continue
        mission_id = _mission_id(row, payload)
        at = _row_timestamp(row, payload)
        if not mission_id or at is None:
            continue
        prior = merge_by_mission.get(mission_id)
        merge_by_mission[mission_id] = min(prior, at) if prior else at

    intervals: list[dict] = []
    for mission_id, events in sorted(transitions.items()):
        events.sort(key=lambda item: (item[0], item[2]))
        for index, (started, state, event_id) in enumerate(events):
            if state == "MERGED" and not use_merge_receipts:
                merge_by_mission.setdefault(mission_id, started)
            if state not in ACTIVE_PIPELINE_STATES:
                continue
            next_at = events[index + 1][0] if index + 1 < len(events) else None
            right_censored = next_at is None
            observed_end = next_at
            if right_censored and parsed_until is not None and parsed_until >= started:
                observed_end = parsed_until
            seconds = (
                max(0.0, (observed_end - started).total_seconds())
                if observed_end is not None else None
            )
            intervals.append({
                "mission_id": mission_id,
                "state": state,
                "transition_event_id": event_id or None,
                "started_at": _iso(started),
                "ended_at": _iso(next_at) if next_at is not None else None,
                "observed_until": (
                    _iso(observed_end) if right_censored and observed_end else None
                ),
                "observed_seconds": seconds,
                "right_censored": right_censored,
            })

    merge_events = [
        {
            "mission_id": mission_id,
            "at": _iso(at),
            "utc_weekday": at.weekday(),
            "utc_weekday_name": at.strftime("%A"),
            "utc_hour": at.hour,
        }
        for mission_id, at in sorted(
            merge_by_mission.items(), key=lambda item: (item[1], item[0]))
    ]
    grid_counts = Counter(
        (event["utc_weekday"], event["utc_hour"]) for event in merge_events
    )
    grid = [
        {
            "utc_weekday": weekday,
            "utc_weekday_name": (
                "Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                "Saturday", "Sunday",
            )[weekday],
            "utc_hour": hour,
            "merge_count": grid_counts[(weekday, hour)],
        }
        for weekday in range(7) for hour in range(24)
    ]
    segments = _concurrency_segments(intervals)
    peak = max((item["active_pipeline_count"] for item in segments), default=0)
    admission_capacity = _admission_capacity_utilization(
        admission_evidence_rows or ())
    return {
        "timezone": "UTC",
        "merge_count": len(merge_events),
        "merge_source": (
            "distinct_missions_with_merge_receipts"
            if use_merge_receipts else "workflow_merge_transitions"
        ),
        "merge_events": merge_events,
        "merge_weekday_hour": grid,
        "pipeline_intervals": intervals,
        "right_censored_interval_count": sum(
            item["right_censored"] for item in intervals
        ),
        "concurrency": {
            "segments": segments,
            "observed_peak": peak,
            "capacity": None,
            "utilization_vs_capacity": None,
            "missing_fact_reason": (
                GLOBAL_CAPACITY_REASON if admission_capacity["slot_claim_count"]
                else UNKNOWN_CAPACITY_REASON
            ),
        },
        "admission_capacity": admission_capacity,
        "state_policy": {
            "active": sorted(ACTIVE_PIPELINE_STATES),
            "recoverable_but_not_active": sorted(RECOVERABLE_PIPELINE_STATES),
        },
        "invalid_transition_rows": invalid_rows,
    }


def _admission_capacity_utilization(rows: Iterable[Mapping]) -> dict:
    """Summarize capacity actually observed at admission decisions.

    Occupancy in a slot-claim Evidence is the value immediately before the
    admitted claim. Adding one reconstructs utilization after that claim.
    Each dimension keeps its own denominator; they are never collapsed into
    a false global capacity number.
    """
    assessment_count = 0
    slot_claim_count = 0
    blockers: Counter[str] = Counter()
    samples: dict[str, list[float]] = defaultdict(list)
    invalid: Counter[str] = Counter()
    at_capacity: Counter[str] = Counter()

    def add(dimension: str, occupancy: object, capacity: object) -> None:
        observed = _nonnegative_int(occupancy)
        cap = _nonnegative_int(capacity)
        if observed is None or cap is None or cap <= 0:
            invalid[dimension] += 1
            return
        after_claim = observed + 1
        samples[dimension].append(after_claim / cap)
        at_capacity[dimension] += after_claim >= cap

    for row in rows:
        payload = _payload(row)
        kind = _text(payload.get("kind") or row.get("kind"))
        if kind == "admission.assessment":
            assessment_count += 1
            blocker = _text(payload.get("blocker_code")) or "unknown"
            blockers[blocker] += 1
            continue
        if kind != "admission.slot_claim":
            continue
        slot_claim_count += 1
        add("repository", payload.get("repository_occupancy"),
            payload.get("repository_cap"))
        engine = _text(payload.get("requested_engine"))
        engine_caps = payload.get("engine_caps")
        engine_occupancy = payload.get("engine_occupancy")
        add(
            "engine",
            engine_occupancy.get(engine) if isinstance(engine_occupancy, Mapping) else None,
            engine_caps.get(engine) if isinstance(engine_caps, Mapping) else None,
        )
        placement = payload.get("chosen_placement")
        host = _text(placement.get("host")) if isinstance(placement, Mapping) else ""
        host_caps = payload.get("host_caps")
        host_occupancy = payload.get("host_occupancy")
        add(
            "host",
            host_occupancy.get(host) if isinstance(host_occupancy, Mapping) else None,
            host_caps.get(host) if isinstance(host_caps, Mapping) else None,
        )

    dimensions = {}
    for dimension in ("repository", "engine", "host"):
        values = sorted(samples[dimension])
        dimensions[dimension] = {
            "sample_count": len(values),
            "invalid_sample_count": invalid[dimension],
            "median_utilization_after_claim": (
                round(statistics.median(values), 6) if values else None),
            "p90_utilization_after_claim": (
                round(values[max(0, math.ceil(len(values) * 0.9) - 1)], 6)
                if values else None),
            "max_utilization_after_claim": (
                round(values[-1], 6) if values else None),
            "at_capacity_after_claim_count": at_capacity[dimension],
            "at_capacity_after_claim_rate": _fraction(
                at_capacity[dimension], len(values)),
        }
    return {
        "assessment_count": assessment_count,
        "slot_claim_count": slot_claim_count,
        "blocked_assessment_count": sum(
            count for blocker, count in blockers.items()
            if blocker not in {"none", "unknown"}),
        "assessment_blockers": dict(sorted(blockers.items())),
        "dimensions": dimensions,
        "definition": (
            "occupancy plus the admitted claim divided by the recorded cap; "
            "repository, engine, and host denominators remain separate"
        ),
    }


def notification_efficacy(
    receipt_rows: Iterable[Mapping],
    decision_rows: Iterable[Mapping],
    answer_rows: Iterable[Mapping] = (),
) -> dict:
    """Report notification lifecycle evidence and later Answer association."""
    decisions = {
        _row_id(row): row for row in decision_rows if _row_id(row)
    }
    receipts = list(receipt_rows)
    dimensions: dict[str, dict[str, str]] = {}
    for decision_id, row in decisions.items():
        payload = _payload(row)
        dimensions[decision_id] = {
            "decision_kind": _text(
                row.get("decision_kind") or payload.get("kind")
            ) or "unknown",
            "tier": _text(row.get("tier") or payload.get("tier")) or "unknown",
            "channel": _text(
                row.get("channel") or payload.get("channel")
            ) or "unknown",
        }
    for row in receipts:
        payload = _payload(row)
        decision_ids = _receipt_decision_ids(row, payload) & decisions.keys()
        for decision_id in decision_ids:
            for name in ("tier", "channel"):
                observed = _text(row.get(name) or payload.get(name))
                if observed:
                    dimensions[decision_id][name] = observed
    answer_times: dict[str, datetime] = {}
    for row in answer_rows:
        payload = _payload(row)
        decision_id = _decision_id(row, payload)
        at = _row_timestamp(row, payload)
        if decision_id and at is not None:
            prior = answer_times.get(decision_id)
            answer_times[decision_id] = min(prior, at) if prior else at
    for decision_id, row in decisions.items():
        payload = _payload(row)
        at = parse_timestamp(
            row.get("answered_at") or payload.get("answered_at")
            or row.get("answer_created_at")
        )
        if at is not None:
            prior = answer_times.get(decision_id)
            answer_times[decision_id] = min(prior, at) if prior else at

    stage_receipts: dict[str, int] = Counter()
    stage_decisions: dict[str, set[str]] = defaultdict(set)
    attempted: set[str] = set()
    confirmed_at: dict[str, datetime] = {}
    ambiguous: set[str] = set()
    failed: set[str] = set()
    routine_digest: Counter = Counter()
    unlinked_attempt_receipts = 0
    unlinked_outcome_receipts = 0
    unresolved_decision_references = 0
    cohort_stages: dict[tuple[str, str, str], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )

    for row in receipts:
        payload = _payload(row)
        effect = _text(payload.get("effect") or row.get("effect"))
        referenced_ids = _receipt_decision_ids(row, payload)
        unresolved_decision_references += len(referenced_ids - decisions.keys())
        decision_ids = referenced_ids & decisions.keys()
        at = _row_timestamp(row, payload)
        if effect == "notification_digest_attempt":
            routine_digest["attempt_receipts"] += 1
            continue
        if effect == "notification_digest":
            routine_digest["outcome_receipts"] += 1
            outcome = payload.get("ok")
            routine_digest[
                "confirmed_receipts" if outcome is True
                else "failed_receipts" if outcome is False
                else "ambiguous_receipts"
            ] += 1
            continue
        if effect == "decision_push_scheduled":
            _record_notification_stage(
                "scheduled", decision_ids, stage_receipts, stage_decisions
            )
            _record_cohort_stage(
                "scheduled", decision_ids, dimensions, cohort_stages)
            continue
        if effect == "decision_push_suppressed":
            _record_notification_stage(
                "suppressed", decision_ids, stage_receipts, stage_decisions
            )
            _record_cohort_stage(
                "suppressed", decision_ids, dimensions, cohort_stages)
            continue
        if effect in _ATTEMPT_EFFECTS:
            if not decision_ids:
                unlinked_attempt_receipts += 1
                continue
            _record_notification_stage(
                "attempted", decision_ids, stage_receipts, stage_decisions
            )
            attempted.update(decision_ids)
            _record_cohort_stage(
                "attempted", decision_ids, dimensions, cohort_stages)
            continue
        if effect not in _OUTCOME_EFFECTS:
            continue
        if not decision_ids:
            unlinked_outcome_receipts += 1
            continue
        attempted.update(decision_ids)
        # An outcome proves the Decision reached the attempted stage, but it
        # is an outcome Receipt, not a second attempt Receipt.
        stage_decisions["attempted"].update(decision_ids)
        _record_cohort_stage(
            "attempted", decision_ids, dimensions, cohort_stages)
        outcome = payload.get("ok")
        if outcome is True:
            stage = "delivery_confirmed"
            if at is not None:
                for decision_id in decision_ids:
                    prior = confirmed_at.get(decision_id)
                    confirmed_at[decision_id] = min(prior, at) if prior else at
        elif outcome is False:
            stage = "failed"
            failed.update(decision_ids)
        else:
            stage = "ambiguous"
            ambiguous.update(decision_ids)
        _record_notification_stage(stage, decision_ids, stage_receipts, stage_decisions)
        _record_cohort_stage(stage, decision_ids, dimensions, cohort_stages)

    unresolved_attempts = attempted - set(confirmed_at) - failed - ambiguous
    if unresolved_attempts:
        stage_decisions["ambiguous"].update(unresolved_attempts)
        _record_cohort_stage(
            "ambiguous", unresolved_attempts, dimensions, cohort_stages)
    ambiguous.update(unresolved_attempts)

    within_1h = 0
    within_24h = 0
    observed_answer_count = 0
    for decision_id, delivered_at in confirmed_at.items():
        answered_at = answer_times.get(decision_id)
        if answered_at is None:
            continue
        lag = (answered_at - delivered_at).total_seconds()
        if lag < 0:
            continue
        observed_answer_count += 1
        within_1h += lag <= 60 * 60
        within_24h += lag <= 24 * 60 * 60

    denominator = len(confirmed_at)
    return {
        "lifecycle": {
            name: {
                "receipt_count": stage_receipts[name],
                "decision_count": len(stage_decisions[name]),
            }
            for name in (
                "scheduled", "suppressed", "attempted", "delivery_confirmed",
                "ambiguous", "failed",
            )
        },
        "unlinked_outcome_receipt_count": unlinked_outcome_receipts,
        "unlinked_attempt_receipt_count": unlinked_attempt_receipts,
        "routine_digest": {
            key: routine_digest[key] for key in (
                "attempt_receipts", "outcome_receipts", "confirmed_receipts",
                "ambiguous_receipts", "failed_receipts",
            )
        },
        "unresolved_decision_reference_count": unresolved_decision_references,
        "by_decision_kind_tier_channel": [
            {
                "decision_kind": key[0],
                "tier": key[1],
                "channel": key[2],
                **{
                    stage: len(stages.get(stage, set()))
                    for stage in (
                        "scheduled", "suppressed", "attempted",
                        "delivery_confirmed", "ambiguous", "failed",
                    )
                },
            }
            for key, stages in sorted(cohort_stages.items())
        ],
        "answer_after_confirmed_delivery": {
            "confirmed_delivery_decision_count": denominator,
            "decisions_with_later_answer": observed_answer_count,
            "within_1h": _rate_summary(within_1h, denominator),
            "within_24h": _rate_summary(within_24h, denominator),
            "interpretation": "observed timing association only",
        },
    }


def reasoning_token_efficiency(
    usage_rows: Iterable[Mapping],
    run_rows: Iterable[Mapping],
    mission_rows: Iterable[Mapping],
) -> dict:
    """Summarize observed reasoning tokens by engine and model."""
    runs: dict[str, tuple[str | None, Mapping, Mapping]] = {}
    for row in run_rows:
        payload = _payload(row)
        run_id = _row_id(row)
        if run_id:
            runs[run_id] = (_mission_id(row, payload), row, payload)
    successful = {
        _row_id(row) for row in mission_rows
        if _row_id(row) and _mission_state(row, _payload(row)) in SUCCESSFUL_FINAL_STATES
    }

    cohort_records: dict[
        tuple[str, str], list[tuple[int | None, str | None, int | None]]
    ] = (
        defaultdict(list)
    )
    usage_count = 0
    observed_count = 0
    diff_line_observed_count = 0
    unlinked_count = 0
    for row in usage_rows:
        payload = _payload(row)
        if payload.get("kind") not in (None, "run.usage"):
            continue
        usage_count += 1
        run_id = _text(row.get("run_id") or payload.get("run_id") or row.get("run"))
        run = runs.get(run_id)
        if run is None:
            unlinked_count += 1
            mission_id = None
            run_row: Mapping = {}
            run_payload: Mapping = {}
        else:
            mission_id, run_row, run_payload = run
        engine = _text(
            payload.get("engine") or row.get("engine")
            or run_payload.get("engine") or run_row.get("engine")
        ) or "unknown"
        model = _text(
            payload.get("model") or row.get("model")
            or run_payload.get("model") or run_row.get("model")
        ) or "unknown"
        reasoning = _nonnegative_int(payload.get("reasoning_output_tokens"))
        diff_lines = _nonnegative_int(
            row.get("final_diff_lines")
            if row.get("final_diff_lines") is not None
            else payload.get("final_diff_lines")
        )
        observed_count += reasoning is not None
        diff_line_observed_count += diff_lines is not None
        cohort_records[(engine, model)].append(
            (reasoning, mission_id, diff_lines))

    cohorts = []
    for (engine, model), records in sorted(cohort_records.items()):
        observed = [value for value, _, _ in records if value is not None]
        successful_missions = {
            mission_id for value, mission_id, _ in records
            if value is not None and mission_id in successful
        }
        successful_tokens = sum(
            value for value, mission_id, _ in records
            if value is not None and mission_id in successful
        )
        diff_observed = [
            (value, diff_lines)
            for value, mission_id, diff_lines in records
            if value is not None and mission_id in successful
            and diff_lines is not None
        ]
        diff_eligible = [
            (value, diff_lines) for value, diff_lines in diff_observed
            if diff_lines > 0
        ]
        eligible_tokens = sum(value for value, _ in diff_eligible)
        eligible_lines = sum(diff_lines for _, diff_lines in diff_eligible)
        denominator = len(successful_missions)
        cohorts.append({
            "engine": engine,
            "model": model,
            "usage_record_count": len(records),
            "reasoning_token_record_count": len(observed),
            "reasoning_token_coverage": _fraction(len(observed), len(records)),
            "observed_reasoning_tokens": sum(observed),
            "successful_final_mission_count": denominator,
            "reasoning_tokens_on_successful_final_missions": successful_tokens,
            "reasoning_tokens_per_successful_final_mission": (
                successful_tokens / denominator if denominator else None
            ),
            "diff_line_observed_run_count": len(diff_observed),
            "observed_changed_diff_lines": eligible_lines,
            "reasoning_tokens_per_changed_diff_line": (
                eligible_tokens / eligible_lines if eligible_lines else None
            ),
            "changed_diff_line_missing_fact_reason": (
                None if eligible_lines
                else "changed_diff_line_denominator_zero"
                if diff_observed else MISSING_DIFF_LINE_REASON
            ),
        })
    return {
        "coverage": {
            "usage_record_count": usage_count,
            "reasoning_token_record_count": observed_count,
            "reasoning_token_record_fraction": _fraction(observed_count, usage_count),
            "final_diff_line_record_count": diff_line_observed_count,
            "final_diff_line_record_fraction": _fraction(
                diff_line_observed_count, usage_count),
            "unlinked_usage_record_count": unlinked_count,
        },
        "successful_final_states": sorted(SUCCESSFUL_FINAL_STATES),
        "cohorts": cohorts,
        "per_diff_line": {
            "instrumentation": "manifest.observed candidate_stats.diff_lines",
            "historical_missing_fact_reason": MISSING_DIFF_LINE_REASON,
        },
    }


def cache_hit_share(usage_rows: Iterable[Mapping]) -> dict:
    """Prompt-cache read share by engine and model over run.usage events.

    share = cached_input_tokens / input_tokens where both are observed
    non-negative ints (cache reads count within input on every provider
    that reports both). Rows missing either side are typed as unknown
    rather than diluted into the ratio.
    """
    cohorts: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"cached": 0, "input": 0, "observed_rows": 0})
    usage_count = 0
    unknown_count = 0
    for row in usage_rows:
        payload = _payload(row)
        if payload.get("kind") not in (None, "run.usage"):
            continue
        usage_count += 1
        cached = _nonnegative_int(payload.get("cached_input_tokens"))
        input_tokens = _nonnegative_int(payload.get("input_tokens"))
        if cached is None or input_tokens is None or input_tokens == 0:
            unknown_count += 1
            continue
        engine = _text(payload.get("engine") or row.get("engine")) or "unknown"
        model = _text(payload.get("model") or row.get("model")) or "unknown"
        cohort = cohorts[(engine, model)]
        cohort["cached"] += cached
        cohort["input"] += input_tokens
        cohort["observed_rows"] += 1
    return {
        "schema": "agentos.cache-hit-share.v1",
        "usage_rows": usage_count,
        "unknown_rows": unknown_count,
        "cohorts": [
            {
                "engine": engine, "model": model,
                "observed_rows": stats["observed_rows"],
                "cached_input_tokens": stats["cached"],
                "input_tokens": stats["input"],
                "cache_read_share": round(stats["cached"] / stats["input"], 4),
            }
            for (engine, model), stats in sorted(cohorts.items())
        ],
    }


def declared_writable_exposure(
    mission_rows: Iterable[Mapping], review_rows: Iterable[Mapping],
) -> dict:
    """Describe declared writable breadth and observed review blocks."""
    missions = _latest_rows(mission_rows)
    reviews_by_mission: dict[str, list[Mapping]] = defaultdict(list)
    for row in review_rows:
        payload = _payload(row)
        if payload.get("shadow") is True or payload.get("checkpoint") is True:
            continue
        mission_id = _mission_id(row, payload)
        if mission_id:
            reviews_by_mission[mission_id].append(payload)

    overall_states: Counter[str] = Counter()
    band_rows: dict[str, list[tuple[str, bool | None]]] = defaultdict(list)
    for mission_id, row in missions.items():
        payload = _payload(row)
        state = _mission_state(row, payload) or "UNKNOWN"
        overall_states[state] += 1
        band = _declared_exposure_band(payload.get("writable_paths"))
        reviews = reviews_by_mission.get(mission_id, [])
        blocked = any(_review_blocked(review) for review in reviews) if reviews else None
        band_rows[band].append((state, blocked))

    by_band = []
    for band in ("bounded", "multi_area", "repository_wide", "none_declared", "unknown"):
        records = band_rows.get(band, [])
        reviewed = [blocked for _, blocked in records if blocked is not None]
        blocked_count = sum(blocked is True for blocked in reviewed)
        by_band.append({
            "declared_exposure": band,
            "mission_count": len(records),
            "current_state_distribution": dict(sorted(Counter(
                state for state, _ in records
            ).items())),
            "reviewed_mission_count": len(reviewed),
            "review_block": _rate_summary(blocked_count, len(reviewed)),
        })
    return {
        "measure": "declared_writable_path_exposure",
        "mission_count": len(missions),
        "current_state_distribution": dict(sorted(overall_states.items())),
        "by_declared_exposure": by_band,
        "limitation": (
            "declared exposure is not actual changed-module risk; Reviews are observational"
        ),
    }


def observed_gate_interventions(
    answer_rows: Iterable[Mapping],
    review_rows: Iterable[Mapping],
    receipt_rows: Iterable[Mapping],
) -> dict:
    """Count observed intervention evidence by stage without summing stages."""
    preflight_answers = 0
    preflight_findings = 0
    for row in answer_rows:
        findings = _payload(row).get("preflight_findings")
        if not isinstance(findings, list):
            continue
        blocking = [item for item in findings if _finding_blocks(item)]
        if blocking:
            preflight_answers += 1
            preflight_findings += len(blocking)

    review_count = 0
    review_blocks = 0
    checkpoint_count = 0
    checkpoint_blocks = 0
    for row in review_rows:
        payload = _payload(row)
        if payload.get("checkpoint") is True:
            checkpoint_count += 1
            checkpoint_blocks += _review_blocked(payload)
        elif payload.get("shadow") is not True:
            review_count += 1
            review_blocks += _review_blocked(payload)

    prospective_non_green = 0
    prospective_observed = 0
    for row in receipt_rows:
        payload = _payload(row)
        if payload.get("effect") != "prospective_merge_gate":
            continue
        prospective_observed += 1
        if _text(payload.get("disposition")).lower() not in ("", "green"):
            prospective_non_green += 1

    return {
        "measure": "observed_gate_interventions",
        "categories": {
            "approval_preflight": {
                "answer_count_with_blocking_findings": preflight_answers,
                "blocking_finding_count": preflight_findings,
            },
            "independent_review": {
                "observed_review_count": review_count,
                "blocked_review_count": review_blocks,
            },
            "checkpoint_review": {
                "observed_review_count": checkpoint_count,
                "blocked_review_count": checkpoint_blocks,
            },
            "prospective_merge_gate": {
                "observed_receipt_count": prospective_observed,
                "non_green_receipt_count": prospective_non_green,
            },
        },
        "combined_total": None,
        "combined_total_missing_fact_reason": NO_COMBINED_INTERVENTION_REASON,
        "interpretation": "observed interventions, not defect counts or return on investment",
    }


def recovery_burden(
    event_rows: Iterable[Mapping],
    mission_rows: Iterable[Mapping],
    run_rows: Iterable[Mapping],
    review_rows: Iterable[Mapping],
) -> dict:
    """Rank explicit recovery work without hiding cancelled outcomes.

    The event input defines the observation window. Mission, Run, and Review
    rows may cover the full mart so each observed command retains its outcome,
    execution-cost coverage, and binding-review history. Run cost is mission
    cost, not incremental recovery cost: pipeline review/provider cost is not
    recorded as a Run usage fact.
    """
    missions: dict[tuple[int, str], tuple[Mapping, Mapping]] = {}
    for row in mission_rows:
        payload = _payload(row)
        mission_id = _mission_id(row, payload)
        if mission_id:
            missions[(_epoch(row), mission_id)] = (row, payload)

    recoveries: dict[tuple[int, str], list[tuple[datetime, str, str]]] = (
        defaultdict(list)
    )
    pipeline_interruptions: dict[tuple[int, str], list[datetime]] = defaultdict(list)
    transitions_by_mission: dict[
        tuple[int, str], list[tuple[datetime, str, str, str]]
    ] = defaultdict(list)
    terminal_at: dict[tuple[int, str], datetime] = {}
    invalid_recovery_rows = 0
    verification_cause_counts: Counter[str] = Counter()
    for row in event_rows:
        payload = _payload(row)
        recorded_cause = _text(
            row.get("blocked") or row.get("blocked_reason")
            or payload.get("blocked") or payload.get("blocked_reason")
            or payload.get("failure_cause") or row.get("failure_cause")
        )
        if recorded_cause in VERIFICATION_FAILURE_CAUSES:
            verification_cause_counts[recorded_cause] += 1
        mission_id = _mission_id(row, payload)
        at = _row_timestamp(row, payload)
        event_kind = _text(row.get("event_kind") or payload.get("kind"))
        if (event_kind == "pipeline.recovery_requested"
                and mission_id and at is not None):
            pipeline_interruptions[(_epoch(row), mission_id)].append(at)
            continue
        if event_kind != "workflow.transition":
            continue
        trigger = _text(row.get("trigger") or payload.get("trigger"))
        state = _text(row.get("state") or payload.get("state")).upper()
        key = (_epoch(row), mission_id)
        if mission_id and at is not None:
            transitions_by_mission[key].append(
                (at, state, trigger, _row_id(row)))
        if mission_id and at is not None and state in {
            "MERGED", "ALREADY_SATISFIED", "CANCELLED",
        }:
            prior = terminal_at.get(key)
            terminal_at[key] = max(prior, at) if prior else at
        if trigger not in _RECOVERY_TRIGGERS:
            continue
        if not mission_id or at is None:
            invalid_recovery_rows += 1
            continue
        recoveries[key].append((at, trigger, _row_id(row)))

    runs_by_mission: dict[tuple[int, str], list[Mapping]] = defaultdict(list)
    for row in run_rows:
        payload = _payload(row)
        mission_id = _mission_id(row, payload)
        if mission_id and not bool(
            row.get("prepared_candidate", payload.get("prepared_candidate", False))
        ):
            runs_by_mission[(_epoch(row), mission_id)].append(row)

    reviews_by_mission: dict[tuple[int, str], list[Mapping]] = defaultdict(list)
    for row in review_rows:
        payload = _payload(row)
        if payload.get("checkpoint") is True or payload.get("shadow") is True:
            continue
        mission_id = _mission_id(row, payload)
        if mission_id:
            reviews_by_mission[(_epoch(row), mission_id)].append(row)

    rows = []
    for key, commands in recoveries.items():
        commands.sort(key=lambda item: (item[0], item[2]))
        mission_row, mission_payload = missions.get(key, ({}, {}))
        trigger_counts = Counter(trigger for _, trigger, _ in commands)
        mission_transitions = sorted(
            transitions_by_mission.get(key, []),
            key=lambda item: (item[0], item[3]),
        )
        preceding_failure_triggers: Counter = Counter()
        for command_at, _, _ in commands:
            preceding = [
                transition for transition in mission_transitions
                if transition[0] < command_at
                and transition[1] in RECOVERABLE_PIPELINE_STATES
            ]
            if preceding:
                preceding_failure_triggers[
                    preceding[-1][2] or "unknown"
                ] += 1
        mission_runs = runs_by_mission.get(key, [])
        known_costs = [
            float(row["cost_usd"]) for row in mission_runs
            if row.get("cost_usd") is not None
        ]
        unknown_cost_runs = sum(
            row.get("cost_usd") is None for row in mission_runs
        )
        known_wall = [
            float(row["wall_time_seconds"]) for row in mission_runs
            if row.get("wall_time_seconds") is not None
        ]
        mission_reviews = reviews_by_mission.get(key, [])
        blocked_reviews = [
            row for row in mission_reviews if _review_blocked(_payload(row))
        ]
        blocked_heads = {
            _text(row.get("head_commit") or _payload(row).get("head_commit"))
            for row in blocked_reviews
            if _text(row.get("head_commit") or _payload(row).get("head_commit"))
        }
        interruption_times = sorted(pipeline_interruptions.get(key, []))
        interrupted_resume_count = 0
        previous_pipeline_at: datetime | None = None
        for command_at, trigger, _ in commands:
            if trigger != "retry_pipeline":
                continue
            if any(
                (previous_pipeline_at is None or previous_pipeline_at < marker)
                and marker <= command_at
                for marker in interruption_times
            ):
                interrupted_resume_count += 1
            previous_pipeline_at = command_at
        effective_pipeline_attempts = max(
            0, trigger_counts["retry_pipeline"] - interrupted_resume_count)
        effective_attempt_count = max(
            0, len(commands) - interrupted_resume_count)
        if effective_pipeline_attempts > 1 and len(blocked_heads) <= 1:
            loop_shape = "repeated_same_candidate_pipeline"
        elif effective_pipeline_attempts > 1:
            loop_shape = "changing_candidate_review_loop"
        elif trigger_counts["retry_run"] > 1:
            loop_shape = "repeated_execution"
        elif interrupted_resume_count and effective_attempt_count <= 1:
            loop_shape = "interrupted_pipeline_resume"
        else:
            loop_shape = "single_recovery"
        first_at = commands[0][0]
        last_at = commands[-1][0]
        settled_at = terminal_at.get(key)
        rows.append({
            "epoch": key[0],
            "mission_id": key[1],
            "goal": _text(
                mission_row.get("goal") or mission_payload.get("goal")
            ) or None,
            "engine": _text(
                mission_row.get("execution_engine")
                or mission_payload.get("execution_engine")
            ) or "unknown",
            "final_state": _text(
                mission_row.get("final_state") or mission_row.get("state")
                or mission_payload.get("state")
            ).upper() or "UNKNOWN",
            "command_count": len(commands),
            "effective_attempt_count": effective_attempt_count,
            "interrupted_resume_count": interrupted_resume_count,
            "trigger_counts": dict(sorted(trigger_counts.items())),
            "preceding_failure_triggers": dict(
                sorted(preceding_failure_triggers.items())),
            "first_command_at": _iso(first_at),
            "last_command_at": _iso(last_at),
            "recovery_span_seconds": round(
                max(0.0, (last_at - first_at).total_seconds()), 3),
            "terminal_at": _iso(settled_at) if settled_at is not None else None,
            "first_recovery_to_terminal_seconds": (
                round(max(0.0, (settled_at - first_at).total_seconds()), 3)
                if settled_at is not None and settled_at >= first_at else None
            ),
            "loop_shape": loop_shape,
            "binding_review_count": len(mission_reviews),
            "blocked_binding_review_count": len(blocked_reviews),
            "distinct_blocked_head_count": len(blocked_heads),
            "run_count": len(mission_runs),
            "mission_observed_run_cost_usd": round(sum(known_costs), 6),
            "mission_unknown_cost_run_count": unknown_cost_runs,
            "mission_observed_run_wall_seconds": round(sum(known_wall), 3),
        })

    rows.sort(key=lambda row: (-row["command_count"], row["mission_id"]))
    command_count = sum(row["command_count"] for row in rows)
    top_one = rows[0]["command_count"] if rows else 0
    top_three = sum(row["command_count"] for row in rows[:3])
    terminal_counts = Counter(row["final_state"] for row in rows)
    trigger_totals = Counter()
    preceding_failure_totals = Counter()
    for row in rows:
        trigger_totals.update(row["trigger_counts"])
        preceding_failure_totals.update(row["preceding_failure_triggers"])
    return {
        "measure": "recovery_burden",
        "definition": (
            "explicit retry_run, retry_pipeline, and amendment_approved "
            "workflow commands observed in the report window"
        ),
        "summary": {
            "command_count": command_count,
            "mission_count": len(rows),
            "repeat_command_mission_count": sum(
                row["command_count"] > 1 for row in rows),
            "repeat_attempt_mission_count": sum(
                row["effective_attempt_count"] > 1 for row in rows),
            "interrupted_resume_command_count": sum(
                row["interrupted_resume_count"] for row in rows),
            "commands_by_trigger": dict(sorted(trigger_totals.items())),
            "commands_by_preceding_failure_trigger": dict(
                sorted(preceding_failure_totals.items())),
            "missions_by_final_state": dict(sorted(terminal_counts.items())),
            "top_mission_command_share": (
                round(top_one / command_count, 6) if command_count else None),
            "top_three_mission_command_share": (
                round(top_three / command_count, 6) if command_count else None),
            "changing_candidate_review_loop_count": sum(
                row["loop_shape"] == "changing_candidate_review_loop"
                for row in rows),
            "repeated_same_candidate_pipeline_count": sum(
                row["loop_shape"] == "repeated_same_candidate_pipeline"
                for row in rows),
            "verification_failure_causes": {
                cause: verification_cause_counts[cause]
                for cause in sorted(VERIFICATION_FAILURE_CAUSES)
            },
        },
        "rows": rows,
        "invalid_recovery_rows": invalid_recovery_rows,
        "cost_limitation": (
            "Run usage covers the Mission execution, not incremental review "
            "or recovery-command cost; unknown costs remain explicit"
        ),
    }


def binding_review_rounds(review_rows: Iterable[Mapping]) -> dict:
    """Count observed binding-review repair rounds per Mission.

    A binding Review records the round it reviewed together with the
    cumulative finding frontier it validated.  Rows without a recorded round
    are counted separately rather than assumed to be round 1: reviews written
    before rounds were recorded are simply unknown.  Read-only over already
    flattened rows — no graph, no network, no mutation.
    """
    missions: dict[str, dict] = {}
    unknown_round_reviews = 0
    for row in review_rows:
        payload = _payload(row)
        if payload.get("checkpoint") is True or payload.get("shadow") is True:
            continue
        mission_id = _mission_id(row, payload)
        frontier = payload.get("finding_frontier")
        frontier = frontier if isinstance(frontier, Mapping) else {}
        round_number = _nonnegative_int(
            payload.get("review_round") or frontier.get("round"))
        if not mission_id or not round_number:
            unknown_round_reviews += 1
            continue
        record = missions.setdefault(mission_id, {
            "mission_id": mission_id, "recorded_round_count": 0,
            "max_round": 0, "blocked_round_count": 0,
            "current_blocker_count": 0, "cumulative_finding_count": 0,
        })
        record["recorded_round_count"] += 1
        record["blocked_round_count"] += _review_blocked(payload)
        if round_number >= record["max_round"]:
            blockers = frontier.get("current_blocker_identities")
            findings = frontier.get("findings")
            record["max_round"] = round_number
            record["current_blocker_count"] = (
                len(blockers) if isinstance(blockers, list) else 0)
            record["cumulative_finding_count"] = (
                len(findings) if isinstance(findings, list) else 0)

    by_mission = [missions[key] for key in sorted(missions)]
    rounds = sorted(record["max_round"] for record in by_mission)
    repaired = [count for count in rounds if count > 1]
    return {
        "measure": "binding_review_rounds",
        "mission_count": len(by_mission),
        "by_mission": by_mission,
        "summary": {
            "recorded_review_count": sum(
                record["recorded_round_count"] for record in by_mission),
            "unknown_round_review_count": unknown_round_reviews,
            "single_round_mission_count": len(rounds) - len(repaired),
            "repair_round_mission_count": len(repaired),
            "max_observed_round": max(rounds) if rounds else None,
            "mean_observed_rounds": (
                round(sum(rounds) / len(rounds), 6) if rounds else None),
            "median_observed_rounds": _median(rounds),
            "current_blocker_count": sum(
                record["current_blocker_count"] for record in by_mission),
        },
        "limitation": (
            "rounds are observed review records, not defect counts; a review "
            "written before rounds were recorded has no round at all"
        ),
    }


def _median(values: list[int]) -> float | None:
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2:
        return float(values[middle])
    return round((values[middle - 1] + values[middle]) / 2, 6)


def _payload(row: Mapping) -> Mapping:
    raw = row.get("payload_json", row.get("payload", {}))
    if isinstance(raw, Mapping):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, Mapping) else {}


def _row_id(row: Mapping) -> str:
    return _text(
        row.get("id") or row.get("node_id") or row.get("event_id")
        or row.get("receipt_id") or row.get("decision_id")
        or row.get("review_id") or row.get("run_id")
        or row.get("mission_id") or row.get("memory_id")
        or row.get("answer_id")
    )


def _epoch(row: Mapping) -> int:
    value = row.get("epoch", 0)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _mission_id(row: Mapping, payload: Mapping) -> str:
    return _text(
        row.get("mission_id") or payload.get("mission_id")
        or payload.get("mission") or row.get("mission")
    )


def _decision_id(row: Mapping, payload: Mapping) -> str:
    return _text(
        row.get("decision_id") or payload.get("decision_id")
        or payload.get("decision") or row.get("decision")
    )


def _row_timestamp(row: Mapping, payload: Mapping) -> datetime | None:
    for value in (
        payload.get("at"), payload.get("timestamp"),
        payload.get("attempted_at"), payload.get("scheduled_at"),
        payload.get("fire_at"), row.get("created_at"),
        payload.get("created_at"), row.get("at"),
    ):
        parsed = _timestamp(value)
        if parsed is not None:
            return parsed
    return None


def _timestamp(value: object) -> datetime | None:
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return parse_timestamp(value)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _fraction(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _wilson_interval(successes: int, total: int) -> dict | None:
    if total <= 0:
        return None
    z = 1.959963984540054
    proportion = successes / total
    denominator = 1 + z * z / total
    centre = proportion + z * z / (2 * total)
    spread = z * math.sqrt(
        proportion * (1 - proportion) / total + z * z / (4 * total * total)
    )
    return {
        "low": round((centre - spread) / denominator, 6),
        "high": round((centre + spread) / denominator, 6),
        "confidence": 0.95,
        "method": "Wilson score",
    }


def _rate_summary(successes: int, total: int) -> dict:
    return {
        "count": successes,
        "sample_count": total,
        "rate": _fraction(successes, total),
        "interval": _wilson_interval(successes, total),
    }


def _concurrency_segments(intervals: list[dict]) -> list[dict]:
    changes: dict[datetime, int] = Counter()
    censored_bounds: set[datetime] = set()
    for interval in intervals:
        start = parse_timestamp(interval["started_at"])
        end = parse_timestamp(interval["ended_at"] or interval["observed_until"])
        if start is None or end is None or end < start:
            continue
        changes[start] += 1
        changes[end] -= 1
        if interval["right_censored"]:
            censored_bounds.add(end)
    points = sorted(changes)
    count = 0
    segments = []
    for index, point in enumerate(points[:-1]):
        count += changes[point]
        next_point = points[index + 1]
        if next_point <= point:
            continue
        segments.append({
            "started_at": _iso(point),
            "ended_at": _iso(next_point),
            "active_pipeline_count": count,
            "includes_right_censored_observation": next_point in censored_bounds,
        })
    return segments


def _receipt_decision_ids(row: Mapping, payload: Mapping) -> set[str]:
    ids = set()
    direct = _decision_id(row, payload)
    if direct:
        ids.add(direct)
    members = payload.get("members")
    if isinstance(members, list):
        for member in members:
            if isinstance(member, Mapping):
                decision_id = _text(member.get("decision") or member.get("decision_id"))
                if decision_id:
                    ids.add(decision_id)
    return ids


def _record_notification_stage(
    stage: str,
    decision_ids: set[str],
    receipt_counts: dict[str, int],
    decision_sets: dict[str, set[str]],
) -> None:
    if not decision_ids:
        return
    receipt_counts[stage] += 1
    decision_sets[stage].update(decision_ids)


def _record_cohort_stage(
    stage: str,
    decision_ids: set[str],
    dimensions: Mapping[str, Mapping[str, str]],
    cohorts: dict[tuple[str, str, str], dict[str, set[str]]],
) -> None:
    for decision_id in decision_ids:
        dimension = dimensions[decision_id]
        key = (
            dimension["decision_kind"], dimension["tier"],
            dimension["channel"],
        )
        cohorts[key][stage].add(decision_id)


def _mission_state(row: Mapping, payload: Mapping) -> str:
    return _text(
        row.get("final_state") or row.get("state") or payload.get("state")
    ).upper()


def _latest_rows(rows: Iterable[Mapping]) -> dict[str, Mapping]:
    latest: dict[str, tuple[datetime | None, str, Mapping]] = {}
    for row in rows:
        payload = _payload(row)
        item_id = _row_id(row)
        if not item_id:
            continue
        at = _row_timestamp(row, payload)
        prior = latest.get(item_id)
        if prior is None or ((at or datetime.min.replace(tzinfo=timezone.utc)), item_id) > (
            (prior[0] or datetime.min.replace(tzinfo=timezone.utc)), prior[1]
        ):
            latest[item_id] = (at, item_id, row)
    return {item_id: item[2] for item_id, item in latest.items()}


def _declared_exposure_band(paths: object) -> str:
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        return "unknown"
    normalized = [path.strip() for path in paths if path.strip()]
    if not normalized:
        return "none_declared"
    if any(path in _BROAD_PATHS for path in normalized):
        return "repository_wide"
    roots = {path.lstrip("./").split("/", 1)[0] for path in normalized}
    if len(normalized) > 3 or len(roots) > 1:
        return "multi_area"
    return "bounded"


def _review_blocked(payload: Mapping) -> bool:
    outcome = _text(
        payload.get("derived_outcome") or payload.get("outcome")
        or payload.get("verdict")
    ).lower()
    if outcome in _BLOCKED_REVIEW_OUTCOMES:
        return True
    return payload.get("on_track") is False or payload.get("approve") is False


def _finding_blocks(item: object) -> bool:
    if not isinstance(item, Mapping):
        return False
    if item.get("blocking") is True:
        return True
    return _text(item.get("severity")).lower() in {"block", "blocking", "error"}
