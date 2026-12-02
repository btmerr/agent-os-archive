"""Aggregate-only advisory analytics over mart-shaped row mappings."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
import math
import re
import statistics
from typing import Iterable, Mapping

from .usage import parse_timestamp


MIN_COHORT_SAMPLE = 5
SUCCESS_STATES = frozenset({"MERGED", "ALREADY_SATISFIED"})
KNOWN_NON_SUCCESS_STATES = frozenset({"CANCELLED"})
UNSETTLED_STATES = frozenset({
    "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
})
_BROAD_PATHS = frozenset({".", "./", "/", "*", "**", "**/*"})
_SPEC_TEXT_FIELDS = (
    "goal", "success_criteria", "included_scope", "excluded_scope", "risks",
)
_WINDOWS = ("current", "previous")


def approval_risk_cohorts(
    mission_rows: Iterable[Mapping],
    decision_rows: Iterable[Mapping],
    run_rows: Iterable[Mapping],
    review_rows: Iterable[Mapping],
    failure_mission_keys: frozenset | set | None = None,
) -> dict:
    """Build one-way observational cohorts from approval-knowable facts.

    ``final_state`` supplies the later label only.  It is never included in a
    feature key.  Post-approval Run and Review rows are not cohort features.
    ``failure_mission_keys`` (mission keys that ever entered a failure state,
    from failure_episodes) adds the first-pass label: success with no
    failure episode along the way.
    """
    missions = {_key(row, "mission_id"): row for row in mission_rows
                if _key(row, "mission_id")[1]}
    approvals = _approval_decisions(decision_rows)
    runs = _rows_by_mission(run_rows)
    review_count = sum(1 for _ in review_rows)

    records: list[dict] = []
    excluded_run_rows = 0
    missing_approval = 0
    for key, mission in sorted(missions.items()):
        approval = approvals.get(key)
        if approval is None:
            missing_approval += 1
            continue
        approved_at = parse_timestamp(approval.get("answered_at"))
        mission_payload = _payload(mission)
        approval_payload = _payload(approval)
        engine = _text(
            mission.get("execution_engine")
            or _nested(mission_payload, "engine_mix", "execution")
            or mission_payload.get("engine")
        )
        if not engine:
            engine, ignored = _preapproval_run_engine(
                runs.get(key, []), approved_at)
            excluded_run_rows += ignored
        else:
            excluded_run_rows += len(runs.get(key, []))
        writable = mission_payload.get("writable_paths")
        path_count = _path_count(writable)
        spec_chars = _spec_size_chars(mission, mission_payload)
        prior_art_hits = _prior_art_hit_count(
            approval_payload, mission_payload, mission)
        state = _text(mission.get("final_state") or mission_payload.get("state")).upper()
        records.append({
            "key": key,
            "features": {
                "mission_class": _text(
                    mission.get("mission_class") or mission_payload.get("mission_class")
                ) or "unknown",
                "declared_exposure": _exposure_band(writable),
                "declared_writable_path_count": (
                    str(path_count) if path_count is not None else "unknown"
                ),
                "execution_engine": engine or "unknown",
                "spec_size": _spec_size_band(spec_chars),
                "planning_prior_art_hits": _prior_art_band(prior_art_hits),
                "success_criteria_count": _criteria_band(
                    mission, mission_payload),
                "names_focused_tests": _names_focused_tests(
                    mission, mission_payload),
                "declares_excluded_scope": _declares_excluded_scope(
                    mission, mission_payload),
            },
            "state": state or "UNKNOWN",
            "first_pass": (
                state in SUCCESS_STATES
                and failure_mission_keys is not None
                and key not in failure_mission_keys
            ),
        })

    cohort_members: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in records:
        for feature, value in record["features"].items():
            cohort_members[(feature, value)].append(record)
    first_pass_available = failure_mission_keys is not None
    cohorts = [
        _cohort_row(feature, value, members,
                    first_pass_available=first_pass_available)
        for (feature, value), members in sorted(cohort_members.items())
    ]

    states = Counter(record["state"] for record in records)
    known_count = sum(states[state] for state in SUCCESS_STATES | KNOWN_NON_SUCCESS_STATES)
    return {
        "advisory_only": True,
        "individual_predictions": False,
        "may_gate": False,
        "minimum_known_terminal_sample": MIN_COHORT_SAMPLE,
        "approved_mission_count": len(records),
        "known_terminal_outcome_count": known_count,
        "outcomes": {
            "success": sum(states[state] for state in SUCCESS_STATES),
            "cancelled": states["CANCELLED"],
            "unsettled_by_state": {
                state: states[state] for state in sorted(UNSETTLED_STATES)
                if states[state]
            },
            "active_or_other_by_state": {
                state: count for state, count in sorted(states.items())
                if state not in SUCCESS_STATES
                and state not in KNOWN_NON_SUCCESS_STATES
                and state not in UNSETTLED_STATES
            },
        },
        "cohorts": cohorts,
        "feature_names": [
            "mission_class", "declared_exposure",
            "declared_writable_path_count", "execution_engine", "spec_size",
            "planning_prior_art_hits", "success_criteria_count",
            "names_focused_tests", "declares_excluded_scope",
        ],
        "first_pass_labeled": first_pass_available,
        "excluded_evidence": {
            "missions_without_recorded_approval": missing_approval,
            "post_approval_run_rows": excluded_run_rows,
            "review_rows": review_count,
            "reason": "Run and Review results after approval are not cohort features",
        },
        "interpretation": "observational approval-time cohorts; association only",
    }


def stage_eta(stage_duration_rows: Iterable[Mapping]) -> dict:
    """Return class/stage p50 and p90 only for samples of at least five."""
    raw: dict[tuple[str, str], list[float]] = defaultdict(list)
    summaries: dict[tuple[str, str], list[Mapping]] = defaultdict(list)
    invalid_rows = 0
    for row in stage_duration_rows:
        mission_class = _text(row.get("mission_class")) or "unknown"
        stage = _text(row.get("stage") or row.get("stage_name"))
        if not stage:
            invalid_rows += 1
            continue
        value = _finite_nonnegative(
            row.get("duration_seconds", row.get("sample_seconds"))
        )
        if value is not None:
            raw[(mission_class, stage)].append(value)
            continue
        if _nonnegative_int(row.get("sample_count")) is not None:
            summaries[(mission_class, stage)].append(row)
        else:
            invalid_rows += 1

    keys = sorted(set(raw) | set(summaries))
    estimates = []
    for key in keys:
        mission_class, stage = key
        values = raw.get(key, [])
        if values:
            sample_count = len(values)
            p50 = _percentile(values, 0.5) if sample_count >= MIN_COHORT_SAMPLE else None
            p90 = _percentile(values, 0.9) if sample_count >= MIN_COHORT_SAMPLE else None
            source = "samples"
            valid = sample_count >= MIN_COHORT_SAMPLE
        else:
            summary = _combine_stage_summaries(summaries[key])
            sample_count = summary["sample_count"]
            valid = (
                sample_count >= MIN_COHORT_SAMPLE
                and summary["p50_seconds"] is not None
                and summary["p90_seconds"] is not None
                and summary["p50_seconds"] <= summary["p90_seconds"]
            )
            p50 = summary["p50_seconds"] if valid else None
            p90 = summary["p90_seconds"] if valid else None
            source = "summary"
        estimates.append({
            "mission_class": mission_class,
            "stage": stage,
            "sample_count": sample_count,
            "p50_seconds": p50,
            "p90_seconds": p90,
            "estimate_available": valid,
            "source": source,
            "missing_reason": (
                None if valid else "fewer_than_5_samples_or_missing_percentiles"
            ),
        })
    return {
        "advisory_only": True,
        "minimum_sample": MIN_COHORT_SAMPLE,
        "estimates": estimates,
        "invalid_row_count": invalid_rows,
    }


def engine_signal_drift(event_rows: Iterable[Mapping]) -> dict:
    """Compare canary/quota signal rates across explicit equal windows.

    A canary row with a Boolean ``passed`` value is one attempt; a failed
    canary is one adverse signal.  Other rows must supply valid nonnegative
    ``attempt_count`` and ``signal_count`` values.  Window duration must be
    explicit and equal before a rate delta is reported.
    """
    buckets: dict[tuple[str, str], dict[str, dict]] = defaultdict(
        lambda: {
            window: {"attempts": 0, "signals": 0, "valid": False,
                     "invalid_rows": 0, "durations": set()}
            for window in _WINDOWS
        }
    )
    ignored_rows = 0
    for row in event_rows:
        payload = _payload(row)
        window = _text(row.get("window") or payload.get("window")).lower()
        signal_kind = _normalize_signal_kind(
            row.get("signal_kind") or payload.get("signal_kind")
            or row.get("event_kind") or payload.get("kind")
        )
        engine = _text(row.get("engine") or payload.get("engine")) or "unknown"
        if window not in _WINDOWS or signal_kind is None:
            ignored_rows += 1
            continue
        bucket = buckets[(engine, signal_kind)][window]
        duration = _window_seconds(row, payload)
        if duration is not None:
            bucket["durations"].add(duration)
        attempt_count, signal_count = _signal_counts(row, payload, signal_kind)
        if attempt_count is None or signal_count is None:
            bucket["invalid_rows"] += 1
            continue
        bucket["attempts"] += attempt_count
        bucket["signals"] += signal_count
        bucket["valid"] = True

    comparisons = []
    for (engine, signal_kind), windows in sorted(buckets.items()):
        durations = {
            window: _single_duration(data["durations"])
            for window, data in windows.items()
        }
        equal_windows = (
            durations["current"] is not None
            and durations["current"] == durations["previous"]
        )
        summaries = {
            window: _signal_window_summary(data)
            for window, data in windows.items()
        }
        current_rate = summaries["current"]["signal_rate"]
        previous_rate = summaries["previous"]["signal_rate"]
        comparable = (
            equal_windows and current_rate is not None and previous_rate is not None
        )
        comparisons.append({
            "engine": engine,
            "signal_kind": signal_kind,
            "window_seconds": durations["current"] if equal_windows else None,
            "equal_windows": equal_windows,
            "current": summaries["current"],
            "previous": summaries["previous"],
            "rate_delta": (
                round(current_rate - previous_rate, 6) if comparable else None
            ),
            "comparison_available": comparable,
            "missing_reason": (
                None if comparable
                else "equal_windows_and_valid_attempt_denominators_required"
            ),
        })
    return {
        "advisory_only": True,
        "comparisons": comparisons,
        "ignored_row_count": ignored_rows,
        "interpretation": "descriptive signal-rate change only",
    }


def respin_cause_analytics(event_rows: Iterable[Mapping]) -> dict:
    """Rank recorded mission-respin causes within each UTC ISO week.

    Historical supersession transitions have no ``respin_cause``. They stay
    visible as one separate count and are never inferred into a category.
    """
    weekly: dict[str, Counter] = defaultdict(Counter)
    untagged = 0
    ignored_rows = 0
    for row in event_rows:
        payload = _payload(row)
        if (_text(row.get("event_kind") or payload.get("kind"))
                != "workflow.transition"):
            ignored_rows += 1
            continue
        state = _text(row.get("state") or payload.get("state")).upper()
        detail = payload.get("detail")
        if state != "CANCELLED" or not isinstance(detail, Mapping):
            continue
        if not _text(detail.get("superseded_by")):
            continue
        cause = _text(detail.get("respin_cause"))
        if not cause:
            untagged += 1
            continue
        at = parse_timestamp(row.get("created_at") or payload.get("at"))
        if at is None:
            ignored_rows += 1
            continue
        weekly[at.strftime("%G-W%V")][cause] += 1

    weeks = []
    for utc_week, counts in sorted(weekly.items()):
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        weeks.append({
            "utc_week": utc_week,
            "causes": [
                {"rank": rank, "tag": tag, "count": count}
                for rank, (tag, count) in enumerate(ranked, 1)
            ],
        })
    return {
        "advisory_only": True,
        "may_gate": False,
        "weeks": weeks,
        "untagged_supersession_count": untagged,
        "ignored_row_count": ignored_rows,
        "interpretation": "descriptive recorded respin causes only",
    }


FAILURE_ENTRY_STATES = frozenset({
    "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
})
RECOVERED_STATES = frozenset({"MERGED", "DRAFT_READY", "ALREADY_SATISFIED"})


def retry_economics(event_rows: Iterable[Mapping]) -> dict:
    """Per-(failure class, next action) recovery outcomes from transitions.

    An episode starts when a mission enters FAILED / RECOVERY_REQUIRED /
    RECOMPOSE_BLOCKED; its class is the entering transition's trigger and
    state. The episode's action is the first operator command after entry
    ("auto" when the pipeline settled it without one), and it settles as
    recovered (a delivery state arrives), failed_again (a fresh failure
    entry, or any failure state after a command), or cancelled — or stays
    open. Advisory only: association, never a gate.
    """
    episodes = failure_episodes(event_rows)
    cells: dict[tuple[str, str], dict] = defaultdict(lambda: {
        "n": 0, "recovered": 0, "failed_again": 0, "cancelled": 0,
        "open": 0, "minutes": []})
    for episode in episodes:
        cell = cells[(episode["failure"], episode["action"])]
        cell["n"] += 1
        cell[episode["outcome"]] += 1
        if episode["minutes"] is not None and episode["outcome"] != "open":
            cell["minutes"].append(episode["minutes"])
    rows_out = []
    for (failure, action), cell in sorted(
            cells.items(), key=lambda item: (-item[1]["n"], item[0])):
        settled = cell["n"] - cell["open"]
        rows_out.append({
            "failure": failure,
            "action": action,
            "n": cell["n"],
            "recovered": cell["recovered"],
            "failed_again": cell["failed_again"],
            "cancelled": cell["cancelled"],
            "open": cell["open"],
            "recovery_rate": (
                round(cell["recovered"] / settled, 4)
                if settled >= MIN_COHORT_SAMPLE else None),
            "median_minutes_to_settle": (
                round(statistics.median(cell["minutes"]), 1)
                if cell["minutes"] else None),
        })
    return {
        "advisory_only": True,
        "may_gate": False,
        "minimum_settled_sample": MIN_COHORT_SAMPLE,
        "episode_count": len(episodes),
        "cells": rows_out,
        "interpretation": (
            "per failure-entry episode: the first operator command after "
            "entry (auto = settled without one) and how the episode "
            "settled; association only"),
    }


def failure_episodes(event_rows: Iterable[Mapping]) -> list[dict]:
    """Per-mission failure-entry episodes from workflow.transition rows.

    Shared by retry_economics (aggregation) and the failure index
    (retrieval): one definition of what an episode is, how it settles,
    and which blocked text describes it.
    """
    transitions = _rows_by_mission(
        row for row in event_rows
        if _text(row.get("event_kind")) == "workflow.transition")
    episodes: list[dict] = []
    for (epoch, mission_id), rows in sorted(transitions.items()):
        ordered = sorted(rows, key=lambda row: (
            _text(row.get("created_at")), _text(row.get("event_id"))))
        parsed = []
        for row in ordered:
            payload = _payload(row)
            parsed.append({
                "state": (_text(row.get("state"))
                          or _text(payload.get("state"))).upper(),
                "prior": _text(payload.get("prior_state")).upper(),
                "trigger": (_text(row.get("trigger"))
                            or _text(payload.get("trigger"))),
                "input_kind": _text(payload.get("input_kind")),
                "blocked": _text(payload.get("blocked")),
                "at": parse_timestamp(
                    row.get("created_at") or payload.get("at")),
                "at_text": _text(row.get("created_at")),
            })
        for index, row in enumerate(parsed):
            if (row["state"] not in FAILURE_ENTRY_STATES
                    or row["prior"] in FAILURE_ENTRY_STATES):
                continue
            episode = _settle_episode(parsed, index)
            episode["mission_id"] = mission_id
            episode["epoch"] = epoch
            episodes.append(episode)
    return episodes


def _settle_episode(parsed: list[dict], failure_index: int) -> dict:
    """The episode's action is the first OPERATOR COMMAND after entry —
    automatic shuffles between failure states are never credited. "auto"
    means the pipeline settled the episode without a command; "none" means
    nothing has moved it yet. Once a command was taken, arriving in any
    failure state — including an in-place FAILED -> FAILED re-failure —
    settles the episode as failed_again."""
    failure = parsed[failure_index]
    action = None
    outcome, settled_at = "open", None
    for row in parsed[failure_index + 1:]:
        if action is None and row["input_kind"] == "command":
            action = f"{row['trigger'] or 'unknown'} (command)"
        if row["state"] in RECOVERED_STATES:
            outcome, settled_at = "recovered", row["at"]
            break
        if row["state"] == "CANCELLED":
            outcome, settled_at = "cancelled", row["at"]
            break
        fresh_entry = (row["state"] in FAILURE_ENTRY_STATES
                       and row["prior"] not in FAILURE_ENTRY_STATES)
        refailed_after_action = (
            action is not None and row["state"] in FAILURE_ENTRY_STATES)
        if fresh_entry or refailed_after_action:
            outcome, settled_at = "failed_again", row["at"]
            break
    if action is None:
        action = "none" if outcome == "open" else "auto"
    minutes = None
    if failure["at"] is not None and settled_at is not None:
        minutes = max(0.0, (settled_at - failure["at"]).total_seconds() / 60)
    return {
        "failure": f"{failure['trigger'] or 'unknown'}->{failure['state']}",
        "action": action,
        "outcome": outcome,
        "minutes": minutes,
        "blocked": failure["blocked"],
        "at": failure["at_text"],
    }


def _approval_decisions(rows: Iterable[Mapping]) -> dict[tuple[int, str], Mapping]:
    approved: dict[tuple[int, str], tuple[datetime, Mapping]] = {}
    for row in rows:
        key = _key(row, "mission_id")
        if not key[1] or _text(row.get("decision_kind") or "approval") != "approval":
            continue
        if _text(row.get("choice")) != "approve":
            continue
        at = parse_timestamp(row.get("answered_at"))
        if at is None:
            continue
        prior = approved.get(key)
        if prior is None or at < prior[0]:
            approved[key] = (at, row)
    return {key: value[1] for key, value in approved.items()}


def _rows_by_mission(rows: Iterable[Mapping]) -> dict[tuple[int, str], list[Mapping]]:
    grouped: dict[tuple[int, str], list[Mapping]] = defaultdict(list)
    for row in rows:
        key = _key(row, "mission_id")
        if key[1]:
            grouped[key].append(row)
    return grouped


def _key(row: Mapping, id_field: str) -> tuple[int, str]:
    epoch = row.get("epoch")
    normalized_epoch = epoch if isinstance(epoch, int) and not isinstance(epoch, bool) else 0
    return normalized_epoch, _text(row.get(id_field))


def _payload(row: Mapping) -> Mapping:
    raw = row.get("payload_json", row.get("payload", {}))
    if isinstance(raw, Mapping):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _nested(value: Mapping, *path: str) -> object:
    current: object = value
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _preapproval_run_engine(
    rows: list[Mapping], approved_at: datetime | None,
) -> tuple[str, int]:
    if approved_at is None:
        return "", len(rows)
    eligible = []
    ignored = 0
    for row in rows:
        created = parse_timestamp(row.get("created_at"))
        engine = _text(row.get("engine") or _payload(row).get("engine"))
        if created is not None and created <= approved_at and engine:
            eligible.append((created, engine))
        else:
            ignored += 1
    eligible.sort()
    return (eligible[0][1] if eligible else ""), ignored


def _path_count(paths: object) -> int | None:
    if not isinstance(paths, list) or any(not isinstance(item, str) for item in paths):
        return None
    return len([item for item in paths if item.strip()])


def _work_path_count(paths: object) -> int | None:
    """Writable paths that carry the work, without the harness files
    planning closure adds to every spec."""
    from .static_facts import GATE_MANIFEST, GATE_REGISTRY, PROOF_MANIFEST, SLOPCHECK_BASELINES
    if _path_count(paths) is None:
        return None
    harness = {SLOPCHECK_BASELINES, GATE_REGISTRY, GATE_MANIFEST, PROOF_MANIFEST}
    return len([item for item in (path.strip() for path in paths) if item and item not in harness
                and not item.startswith("docs/design/ios-proof/")])


def _exposure_band(paths: object) -> str:
    count = _path_count(paths)
    if count is None:
        return "unknown"
    normalized = [item.strip() for item in paths if item.strip()]
    if not normalized:
        return "none_declared"
    if any(item in _BROAD_PATHS for item in normalized):
        return "repository_wide"
    roots = {item.lstrip("./").split("/", 1)[0] for item in normalized}
    return "multi_area" if count > 3 or len(roots) > 1 else "bounded"


def _spec_size_chars(row: Mapping, payload: Mapping) -> int | None:
    parts: list[str] = []
    for field in _SPEC_TEXT_FIELDS:
        value = row.get(field) if field in row else payload.get(field)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str))
    return sum(len(part) for part in parts) if parts else None


def _spec_size_band(chars: int | None) -> str:
    if chars is None:
        return "unknown"
    if chars < 500:
        return "under_500_chars"
    if chars < 2_000:
        return "500_to_1999_chars"
    return "2000_plus_chars"


#: Reference success rates by spec shape, measured 2026-08-29 over the 960
#: known-terminal missions in the factory report's approval-time cohorts.
#: The live factory report stays the current source; this constant is the
#: operator-facing summary the spec gate can cite without a mart build.
SPEC_SHAPE_REFERENCE = {
    "measured": ("2026-08-28 factory report (mart, all epochs), "
                 "960 known-terminal missions"),
    "success_criteria_count": {"1_2": 0.889, "3_5": 0.587, "6_plus": 0.300},
    "spec_size": {"500_to_1999_chars": 0.644, "2000_plus_chars": 0.339},
    "writable_paths": "one path 0.702; decays steeply beyond ~5 paths",
}


def spec_shape_observation(payload: Mapping) -> dict:
    """Advisory shape bands for one mission spec, with the measured
    reference rates. Association only — harder work gets bigger specs;
    this never gates. The live flag counts only what the planner wrote:
    lines readiness binds itself (spec_gate.harness_clause) never count, as
    harness files never count as work paths."""
    planned = _planner_written(payload)
    criteria_band = _criteria_band(planned, planned)
    size_band = _spec_size_band(_spec_size_chars(planned, planned))
    paths = payload.get("writable_paths")
    path_count = _path_count(paths)
    work_paths = _work_path_count(paths)
    # The prompt's envelope is at most 6 writable files; harness files the
    # planner adds itself (baselines, gate manifest) never count (2026-10-30).
    low = (criteria_band == "6_plus"
           or size_band == "2000_plus_chars"
           or (work_paths is not None and work_paths >= 7))
    return {
        "success_criteria_count": criteria_band,
        "spec_size": size_band,
        "declared_writable_path_count": path_count,
        "low_success_shape": low,
        "reference": SPEC_SHAPE_REFERENCE,
    }


def _planner_written(payload: Mapping) -> dict:
    """The spec without the criteria and scope lines readiness added."""
    from .spec_gate import harness_clause
    return {**payload, **{
        field: [item for item in payload[field] if not harness_clause(item)]
        for field in ("success_criteria", "included_scope")
        if isinstance(payload.get(field), list)}}


SETTLED_STATES = SUCCESS_STATES | KNOWN_NON_SUCCESS_STATES
_SPEC_SHAPE_DIMENSIONS = ("success_criteria_count", "spec_size")
_SPEC_SHAPE_INSUFFICIENT = "fewer_than_5_settled_outcomes"
_SPEC_SHAPE_HISTORY_FIELDS = (
    "settled_count", "merged_count", "merge_rate",
    "additional_non_prepared_runs_mean",
    "observed_run_wall_time_p50_seconds",
    "wall_time_sample_count", "estimate_available", "missing_reason",
)


def spec_shape_outcomes(
    mission_rows: Iterable[Mapping], run_rows: Iterable[Mapping],
) -> dict:
    """Settled outcome measures per spec-shape band, from the same
    mart-shaped row contract the approval-risk report reads.

    A mission is settled when its final state is a success (MERGED /
    ALREADY_SATISFIED) or CANCELLED. Per (dimension, band) this measures
    the merge rate, the additional non-prepared runs beyond the first,
    and the observed run wall time. Advisory only; a band below the
    minimum settled sample reports an explicit insufficient-history state.
    """
    runs = _rows_by_mission(run_rows)
    members: dict[tuple[str, str], list[dict]] = defaultdict(list)
    settled_missions = 0
    unsettled_missions = 0
    for row in mission_rows:
        key = _key(row, "mission_id")
        if not key[1]:
            continue
        payload = _payload(row)
        state = _text(
            row.get("final_state") or payload.get("state")).upper()
        if state not in SETTLED_STATES:
            unsettled_missions += 1
            continue
        settled_missions += 1
        member = _shape_member(state, runs.get(key, []))
        bands = {
            "success_criteria_count": _criteria_band(row, payload),
            "spec_size": _spec_size_band(_spec_size_chars(row, payload)),
        }
        for dimension, band in bands.items():
            members[(dimension, band)].append(member)
    return {
        "advisory_only": True,
        "may_gate": False,
        "minimum_settled_sample": MIN_COHORT_SAMPLE,
        "settled_mission_count": settled_missions,
        "unsettled_mission_count": unsettled_missions,
        "dimensions": list(_SPEC_SHAPE_DIMENSIONS),
        "bands": [
            _shape_band_row(dimension, band, rows)
            for (dimension, band), rows in sorted(members.items())
        ],
        "interpretation": (
            "observational settled outcomes by spec shape; association only"),
    }


def spec_shape_evidence(payload: Mapping, outcomes: Mapping) -> dict:
    """One pending mission's shape bands joined to the measured settled
    history for those bands — the additive approval-card field.

    When no measured cohort exists, the band carries an explicit
    insufficient-history state instead of a numeric rate. Advisory only;
    never an approval gate, so it changes no approval options.
    """
    observation = spec_shape_observation(payload)
    by_band = {
        (row.get("dimension"), row.get("band")): row
        for row in outcomes.get("bands") or []
        if isinstance(row, Mapping)
    }

    def dimension_evidence(name: str) -> dict:
        band = observation[name]
        row = by_band.get((name, band)) or _shape_band_row(name, band, [])
        return {
            "band": band,
            "history": {field: row.get(field)
                        for field in _SPEC_SHAPE_HISTORY_FIELDS},
        }

    return {
        "advisory_only": True,
        "may_gate": False,
        "low_success_shape": observation["low_success_shape"],
        "minimum_settled_sample": (
            outcomes.get("minimum_settled_sample") or MIN_COHORT_SAMPLE
        ),
        "success_criteria_count": dimension_evidence(
            "success_criteria_count"),
        "spec_size": dimension_evidence("spec_size"),
    }


def _prepared_run(row: Mapping) -> bool:
    value = row.get("prepared_candidate")
    if value is None:
        value = _payload(row).get("prepared_candidate")
    return bool(value)


def _shape_member(state: str, run_rows: list[Mapping]) -> dict:
    """One settled mission's label and observed run economics."""
    non_prepared = [row for row in run_rows if not _prepared_run(row)]
    wall_values = [
        value for value in (
            _finite_nonnegative(
                row.get("wall_time_seconds",
                        _payload(row).get("wall_time_seconds")))
            for row in non_prepared
        ) if value is not None
    ]
    return {
        "merged": state in SUCCESS_STATES,
        "additional_runs": max(0, len(non_prepared) - 1),
        "wall_seconds": sum(wall_values) if wall_values else None,
    }


def _shape_band_row(dimension: str, band: str, members: list[dict]) -> dict:
    settled = len(members)
    merged = sum(1 for member in members if member["merged"])
    enough = settled >= MIN_COHORT_SAMPLE
    walls = [member["wall_seconds"] for member in members
             if member["wall_seconds"] is not None]
    return {
        "dimension": dimension,
        "band": band,
        "settled_count": settled,
        "merged_count": merged,
        "cancelled_count": settled - merged,
        "merge_rate": round(merged / settled, 4) if enough else None,
        "additional_non_prepared_runs_mean": (
            round(sum(member["additional_runs"]
                      for member in members) / settled, 2)
            if enough else None),
        "observed_run_wall_time_p50_seconds": (
            _percentile(walls, 0.5) if enough and walls else None),
        "wall_time_sample_count": len(walls),
        "estimate_available": enough,
        "missing_reason": None if enough else _SPEC_SHAPE_INSUFFICIENT,
    }


_TEST_MODULE_HINT = re.compile(
    r"\btests?\.[a-z0-9_.]+|\btest_[a-z0-9_]+\.py\b|"
    r"\bpython3? -m (?:unittest|pytest)\b")


def _spec_field(row: Mapping, payload: Mapping, field: str) -> object:
    return row.get(field) if field in row else payload.get(field)


def _criteria_band(row: Mapping, payload: Mapping) -> str:
    value = _spec_field(row, payload, "success_criteria")
    if isinstance(value, list):
        count = sum(1 for item in value if _text(item))
    elif isinstance(value, str):
        count = sum(1 for line in value.splitlines() if line.strip())
    else:
        return "unknown"
    if count == 0:
        return "none"
    if count <= 2:
        return "1_2"
    if count <= 5:
        return "3_5"
    return "6_plus"


def _names_focused_tests(row: Mapping, payload: Mapping) -> str:
    parts: list[str] = []
    for field in _SPEC_TEXT_FIELDS:
        value = _spec_field(row, payload, field)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str))
    if not parts:
        return "unknown"
    return "yes" if _TEST_MODULE_HINT.search(" ".join(parts)) else "no"


def _declares_excluded_scope(row: Mapping, payload: Mapping) -> str:
    value = _spec_field(row, payload, "excluded_scope")
    if isinstance(value, list):
        return "yes" if any(_text(item) for item in value) else "no"
    if isinstance(value, str):
        return "yes" if value.strip() else "no"
    return "no"


def _prior_art_hit_count(
    approval: Mapping, mission: Mapping, mission_row: Mapping,
) -> int | None:
    candidates = (
        _nested(approval, "evidence_pack", "prior_art"),
        approval.get("prior_art"),
        mission.get("planning_prior_art"),
        mission.get("prior_art"),
        mission_row.get("planning_prior_art"),
        mission_row.get("prior_art"),
    )
    for value in candidates:
        if isinstance(value, list):
            return len(value)
    for value in (
        mission.get("planning_prior_art_hit_count"), mission.get("prior_art_hit_count"),
        mission_row.get("planning_prior_art_hit_count"),
        mission_row.get("prior_art_hit_count"),
    ):
        parsed = _nonnegative_int(value)
        if parsed is not None:
            return parsed
    return None


def _prior_art_band(count: int | None) -> str:
    if count is None:
        return "unknown"
    if count == 0:
        return "0"
    if count == 1:
        return "1"
    return "2_plus"


def _outcome_counts(members: list[dict]) -> dict:
    states = Counter(member["state"] for member in members)
    success = sum(states[state] for state in SUCCESS_STATES)
    cancelled = states["CANCELLED"]
    return {
        "mission_count": len(members),
        "success_count": success,
        "cancelled_count": cancelled,
        "known_terminal_count": success + cancelled,
        "unsettled_by_state": {
            state: states[state] for state in sorted(UNSETTLED_STATES)
            if states[state]
        },
        "active_or_other_count": sum(
            count for state, count in states.items()
            if state not in SUCCESS_STATES
            and state not in KNOWN_NON_SUCCESS_STATES
            and state not in UNSETTLED_STATES
        ),
    }


def _cohort_row(feature: str, value: str, members: list[dict], *,
                first_pass_available: bool = False) -> dict:
    counts = _outcome_counts(members)
    known = counts["known_terminal_count"]
    enough = known >= MIN_COHORT_SAMPLE
    first_pass = sum(1 for member in members if member.get("first_pass"))
    return {
        "feature": feature,
        "value": value,
        **counts,
        "success_rate": (
            round(counts["success_count"] / known, 6) if enough else None
        ),
        "success_rate_interval": (
            _wilson(counts["success_count"], known) if enough else None
        ),
        "first_pass_count": first_pass if first_pass_available else None,
        "first_pass_rate": (
            round(first_pass / known, 6)
            if first_pass_available and enough else None
        ),
        "estimate_available": enough,
        "missing_reason": None if enough else "fewer_than_5_known_terminal_outcomes",
    }


def _wilson(successes: int, total: int) -> dict | None:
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
        "method": "Wilson",
    }


def _finite_nonnegative(value: object) -> float | None:
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0):
        return float(value)
    return None


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return round(ordered[index], 3)


def _combine_stage_summaries(rows: list[Mapping]) -> dict:
    if len(rows) != 1:
        return {"sample_count": 0, "p50_seconds": None, "p90_seconds": None}
    row = rows[0]
    count = _nonnegative_int(row.get("sample_count")) or 0
    return {
        "sample_count": count,
        "p50_seconds": _finite_nonnegative(row.get("p50_seconds")),
        "p90_seconds": _finite_nonnegative(row.get("p90_seconds")),
    }


def _normalize_signal_kind(value: object) -> str | None:
    normalized = _text(value).lower()
    if normalized in {"canary", "engine.canary"}:
        return "canary"
    if normalized in {"quota", "engine.quota", "engine.quota_observation"}:
        return "quota"
    return None


def _signal_counts(
    row: Mapping, payload: Mapping, signal_kind: str,
) -> tuple[int | None, int | None]:
    attempts = _nonnegative_int(
        row.get("attempt_count", payload.get("attempt_count"))
    )
    signals = _nonnegative_int(
        row.get("signal_count", payload.get("signal_count"))
    )
    if attempts is not None or signals is not None:
        if attempts is None or signals is None or signals > attempts:
            return None, None
        return attempts, signals
    if signal_kind == "canary":
        passed = row.get("passed", payload.get("passed"))
        if isinstance(passed, bool):
            return 1, int(not passed)
    if signal_kind == "quota":
        attempted = row.get("attempted", payload.get("attempted"))
        limited = row.get("quota_limited", payload.get("quota_limited"))
        if attempted is True and isinstance(limited, bool):
            return 1, int(limited)
    return None, None


def _window_seconds(row: Mapping, payload: Mapping) -> float | None:
    direct = _finite_nonnegative(
        row.get("window_seconds", payload.get("window_seconds"))
    )
    if direct is not None and direct > 0:
        return direct
    start = parse_timestamp(row.get("window_start") or payload.get("window_start"))
    end = parse_timestamp(row.get("window_end") or payload.get("window_end"))
    if start is None or end is None or end <= start:
        return None
    return (end - start).total_seconds()


def _single_duration(values: set[float]) -> float | None:
    return next(iter(values)) if len(values) == 1 else None


def _signal_window_summary(data: Mapping) -> dict:
    attempts = data["attempts"] if data["valid"] else None
    signals = data["signals"] if data["valid"] else None
    return {
        "attempt_count": attempts,
        "signal_count": signals,
        "signal_rate": (
            round(signals / attempts, 6)
            if attempts is not None and attempts > 0 else None
        ),
        "invalid_row_count": data["invalid_rows"],
    }
