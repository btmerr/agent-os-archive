"""Advisory mission-difficulty and plan-lift estimator.

Read-only: decomposes settled graph history per mission class into a
baseline success/instability picture, size/horizon sensitivity, cost per
merged mission, attention (Decisions raised), and marginal-lift deltas
across the engine / planning_effort / reviewer_tier dimensions Missions
already record.

This is an advisory report, not a routing input: nothing here feeds
``resolve_routing`` or any selection mechanic. Cells below
``LEDGER_MERGED_THRESHOLD`` observed missions are marked
insufficient-sample rather than given a numeric lift, and every returned
block carries its uncertainty (sample_n, confidence tier, provider /
rate-card version-change flags, missing-usage-evidence flag).

Outcome semantics reuse the scoreboard: ``scoreboard.compute`` is run
once so its ``routing_ledger`` rows (built by
``routing_ledger.build_routing_ledger``) stay the canonical per
(class, engine) settled-outcome view embedded in the engine lift cells.
"""

from __future__ import annotations

import statistics
from typing import Mapping, Sequence

from .bundles import (
    MissionBundle, all_receipts_by_run, collect_mission_bundle,
)
from .graph import Graph, GraphError
from .ids import utc_now
from .projections import canonical_mission_rows
from .routing_ledger import (
    LEDGER_MERGED_THRESHOLD, MISSION_CLASSES, classification_of,
    project_run_cost, usage_recorded_at,
)
from .scoreboard import compute as scoreboard_compute

ESTIMATOR_VERSION = 1
LIFT_DIMENSIONS = ("engine", "planning_effort", "reviewer_tier")

# Terminal buckets that say something about the work itself. Active,
# cancelled (superseded), and unclassifiable missions are observed but
# never counted as successes or failures.
_SETTLED_STATES = frozenset({"MERGED", "FAILED", "RECOVERY_REQUIRED"})

_WALL_TIME_BUCKETS = (
    ("<15m", 0.0, 900.0),
    ("15-60m", 900.0, 3600.0),
    ("1-4h", 3600.0, 14400.0),
    (">4h", 14400.0, None),
)
_DIFF_LINE_BUCKETS = (
    ("<=300", 0, 300),
    ("301-1200", 301, 1200),
    (">1200", 1201, None),
)
_MEDIUM_CONFIDENCE_SAMPLE = 20


def _confidence(sample_n: int) -> str:
    if sample_n <= 0:
        return "none"
    if sample_n < LEDGER_MERGED_THRESHOLD:
        return "low"
    if sample_n < _MEDIUM_CONFIDENCE_SAMPLE:
        return "medium"
    return "high"


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def _wall_time_bucket(seconds: float | None) -> str:
    if seconds is None:
        return "unobserved"
    for label, low, high in _WALL_TIME_BUCKETS:
        if seconds >= low and (high is None or seconds < high):
            return label
    return "unobserved"


def _diff_lines_bucket(lines: int | None) -> str:
    if lines is None:
        return "unrecorded"
    for label, low, high in _DIFF_LINE_BUCKETS:
        if lines >= low and (high is None or lines <= high):
            return label
    return "unrecorded"


def _routing_dimension(payload: Mapping, key: str) -> str:
    """Read one routing dimension; legacy missions surface as unrecorded."""
    routing = payload.get("routing")
    if isinstance(routing, Mapping):
        selected = routing.get("selected")
        if isinstance(selected, Mapping):
            value = selected.get(key)
            if isinstance(value, str) and value:
                return value
    value = payload.get(key)
    if isinstance(value, str) and value:
        return value
    return "unrecorded"


def _size_of(payload: Mapping) -> str:
    routing = payload.get("routing")
    if isinstance(routing, Mapping):
        size = routing.get("size")
        if isinstance(size, str) and size:
            return size
    size = payload.get("size_judgment")
    return size if isinstance(size, str) and size else "unrecorded"


def _observe_mission(row: Mapping, bundle: MissionBundle) -> dict:
    """One mission's settled facts, tolerance-first on legacy payloads."""
    payload = bundle.mission.payload
    state = str(row.get("state") or "")
    cost_total = 0.0
    cost_complete = True
    missing_usage = False
    wall_time = 0.0
    wall_time_seen = False
    rate_card_versions: set[str] = set()
    engine = str(payload.get("engine") or "unknown")
    for run in bundle.runs:
        usage = run.usage_event
        if usage is None:
            missing_usage = True
            cost_complete = False
            continue
        recorded_at = usage_recorded_at(usage.payload, usage.created_at)
        projection = project_run_cost(
            usage.payload, engine=engine, recorded_at=recorded_at)
        version = projection.get("rate_card_version")
        if version:
            rate_card_versions.add(str(version))
        if projection.get("cost_usd") is None:
            missing_usage = True
            cost_complete = False
        else:
            cost_total += float(projection["cost_usd"])
        seconds = usage.payload.get("wall_time_seconds")
        if (isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
                and seconds >= 0):
            wall_time += float(seconds)
            wall_time_seen = True
    limits = payload.get("limits")
    max_diff = limits.get("max_diff_lines") if isinstance(limits, Mapping) else None
    if (not isinstance(max_diff, int) or isinstance(max_diff, bool)
            or max_diff < 0):
        max_diff = None
    model = payload.get("model")
    return {
        "mission_id": bundle.mission.id,
        "mission_class": classification_of(payload)["class"],
        "engine": engine,
        "model": str(model) if isinstance(model, str) and model else None,
        "planning_effort": _routing_dimension(payload, "planning_effort"),
        "reviewer_tier": _routing_dimension(payload, "reviewer_tier"),
        "size": _size_of(payload),
        "state": state,
        "settled": state in _SETTLED_STATES,
        "merged": state == "MERGED",
        "attempts": len(bundle.runs),
        "decisions": len(bundle.decisions),
        "wall_time_seconds": wall_time if wall_time_seen else None,
        "max_diff_lines": max_diff,
        "cost_usd": cost_total,
        "cost_complete": cost_complete,
        "rate_card_versions": rate_card_versions,
        "missing_usage": missing_usage,
    }


def _uncertainty(observations: Sequence[Mapping]) -> dict:
    """The uncertainty block every reported figure carries."""
    models = {item["model"] for item in observations if item.get("model")}
    versions: set[str] = set()
    for item in observations:
        versions.update(item.get("rate_card_versions") or ())
    return {
        "sample_n": len(observations),
        "confidence": _confidence(len(observations)),
        "provider_version_changed": len(models) > 1,
        "rate_card_version_changed": len(versions) > 1,
        "missing_usage_evidence": any(
            item.get("missing_usage") for item in observations),
    }


def _outcome_figures(observations: Sequence[Mapping]) -> dict:
    """Success/merged figures over the settled subset of observations."""
    settled = [item for item in observations if item["settled"]]
    merged = [item for item in settled if item["merged"]]
    return {
        "sample_n": len(observations),
        "settled_n": len(settled),
        "merged_n": len(merged),
        "success_rate": _rate(len(merged), len(settled)),
        "uncertainty": _uncertainty(observations),
    }


def _instability(observations: Sequence[Mapping]) -> dict:
    attempted = [item["attempts"] for item in observations if item["attempts"]]
    merged_attempts = [item["attempts"] for item in observations
                       if item["merged"] and item["attempts"]]
    reruns = sum(1 for count in attempted if count > 1)
    return {
        "attempts_mean": (round(statistics.fmean(attempted), 3)
                          if attempted else None),
        "attempts_median": (float(statistics.median(attempted))
                            if attempted else None),
        "attempts_max": max(attempted) if attempted else None,
        "median_attempts_to_merge": (float(statistics.median(merged_attempts))
                                     if merged_attempts else None),
        "rerun_rate": _rate(reruns, len(attempted)),
        "sample_n": len(attempted),
        "uncertainty": _uncertainty(
            [item for item in observations if item["attempts"]]),
    }


def _bucketed(observations: Sequence[Mapping], key) -> dict:
    labels = []
    for item in observations:
        label = key(item)
        if label not in labels:
            labels.append(label)
    buckets = {}
    for label in sorted(labels):
        subset = [item for item in observations if key(item) == label]
        buckets[label] = _outcome_figures(subset)
    return buckets


def _sensitivity(observations: Sequence[Mapping]) -> dict:
    by_size = _bucketed(observations, lambda item: item["size"])
    by_wall = _bucketed(
        observations, lambda item: _wall_time_bucket(item["wall_time_seconds"]))
    by_diff = _bucketed(
        observations, lambda item: _diff_lines_bucket(item["max_diff_lines"]))
    return {
        "by_size_judgment": by_size,
        "by_horizon": {
            "wall_time_seconds": by_wall,
            # The diff-line horizon is the approved envelope
            # (limits.max_diff_lines); observed per-mission diff lines are
            # not recorded on the graph, so this axis is envelope truth.
            "diff_lines_envelope": by_diff,
        },
        "sample_n": len(observations),
        "uncertainty": _uncertainty(observations),
    }


def _cost(observations: Sequence[Mapping]) -> dict:
    merged = [item for item in observations if item["merged"]]
    costed = [item for item in merged if item["cost_complete"]]
    versions: set[str] = set()
    for item in merged:
        versions.update(item["rate_card_versions"])
    per_merged = (round(statistics.fmean(item["cost_usd"] for item in costed), 4)
                  if costed else None)
    return {
        "cost_per_merged_usd": per_merged,
        "merged_n": len(merged),
        "merged_costed_n": len(costed),
        "merged_uncosted_n": len(merged) - len(costed),
        "rate_card_versions": sorted(versions),
        "sample_n": len(observations),
        "uncertainty": _uncertainty(observations),
    }


def _attention(observations: Sequence[Mapping]) -> dict:
    counts = [item["decisions"] for item in observations]
    return {
        "decisions_mean": (round(statistics.fmean(counts), 3)
                           if counts else None),
        "decisions_total": sum(counts),
        "decisions_max": max(counts) if counts else None,
        "sample_n": len(observations),
        "uncertainty": _uncertainty(observations),
    }


def _lift_cells(
    observations: Sequence[Mapping], dimension: str,
    baseline_rate: float | None,
) -> dict:
    values = sorted({str(item[dimension]) for item in observations})
    cells = {}
    for value in values:
        subset = [item for item in observations
                  if str(item[dimension]) == value]
        figures = _outcome_figures(subset)
        sufficient = len(subset) >= LEDGER_MERGED_THRESHOLD
        rate = figures["success_rate"]
        delta = (round(rate - baseline_rate, 3)
                 if sufficient and rate is not None and baseline_rate is not None
                 else None)
        cells[value] = {
            **figures,
            "insufficient_sample": not sufficient,
            "lift_delta_vs_baseline": delta,
        }
    return cells


def estimate_plan_lift(
    graph: Graph, mission_rows: Sequence[Mapping] | None = None, *,
    scoreboard_report: Mapping | None = None,
) -> dict:
    """Decompose settled history per mission class. Pure read."""
    rows = (list(mission_rows) if mission_rows is not None
            else canonical_mission_rows(graph))
    report = (dict(scoreboard_report) if scoreboard_report is not None
              else scoreboard_compute(graph, rows))
    ledger_rows = (report.get("routing_ledger") or {}).get("rows") or []
    ledger_by_cell = {
        (row.get("mission_class"), row.get("engine")): row
        for row in ledger_rows
    }

    receipts = all_receipts_by_run(graph)
    observations: list[dict] = []
    for row in sorted(rows, key=lambda item: str(item.get("mission_id") or "")):
        mission_id = row.get("mission_id")
        if not mission_id:
            continue
        try:
            bundle = collect_mission_bundle(
                graph, str(mission_id), receipts_by_run=receipts)
        except GraphError:
            continue  # operational row without a graph node — nothing to score
        observations.append(_observe_mission(row, bundle))

    classes = {}
    for mission_class in MISSION_CLASSES:
        subset = [item for item in observations
                  if item["mission_class"] == mission_class]
        baseline = _outcome_figures(subset)
        lift = {}
        for dimension in LIFT_DIMENSIONS:
            lift[dimension] = _lift_cells(
                subset, dimension, baseline["success_rate"])
        # Embed the scoreboard's canonical per-(class, engine) ledger row so
        # the engine cells carry the authoritative cost-evidence view.
        for engine, cell in lift["engine"].items():
            ledger_row = ledger_by_cell.get((mission_class, engine))
            cell["ledger"] = ({
                "merged_rate": ledger_row.get("merged_rate"),
                "cost_per_merged_pr_usd": ledger_row.get(
                    "cost_per_merged_pr_usd"),
                "cost_evidence": ledger_row.get("cost_evidence"),
            } if ledger_row else None)
        classes[mission_class] = {
            "mission_class": mission_class,
            "baseline": baseline,
            "instability": _instability(subset),
            "sensitivity": _sensitivity(subset),
            "cost": _cost(subset),
            "attention": _attention(subset),
            "lift": {
                "threshold": LEDGER_MERGED_THRESHOLD,
                "dimensions": lift,
            },
        }

    return {
        "estimator_version": ESTIMATOR_VERSION,
        "generated_at": utc_now(),
        "advisory_only": True,
        "causal_claim": False,
        "lift_threshold": LEDGER_MERGED_THRESHOLD,
        "class_order": list(MISSION_CLASSES),
        "missions_observed": len(observations),
        "classes": classes,
    }
