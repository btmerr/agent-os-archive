"""Read-only CI economics and failure diagnosis over exported observations.

Each run is one complete CI execution (not overlapping job rows). Callers
select the observation window and provide its length in days. Wall time is
elapsed critical-path time; runner time is total resource consumption.
Opportunities are hypothetical fractional reductions, never measured gains.
All records require stable source references. Nothing here executes repairs.
"""

from __future__ import annotations

import math
from collections import defaultdict


def _text(record, key):
    if not isinstance(record, dict):
        raise ValueError("maintenance.invalid_record")
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"maintenance.invalid_{key}")
    return value


def _number(value, key, *, nullable=False, maximum=None):
    if nullable and value is None:
        return None
    if type(value) not in (int, float) or value < 0:
        raise ValueError(f"maintenance.invalid_{key}")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"maintenance.invalid_{key}")
    if maximum is not None and value > maximum:
        raise ValueError(f"maintenance.invalid_{key}")
    return float(value)


def _refs(record, key):
    values = record.get(key)
    if not isinstance(values, list) or not values:
        raise ValueError(f"maintenance.invalid_{key}")
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError(f"maintenance.invalid_{key}")
    if len(set(values)) != len(values):
        raise ValueError(f"maintenance.duplicate_{key}")
    return sorted(values)


def _total(values):
    try:
        value = math.fsum(values)
    except OverflowError as exc:
        raise ValueError("maintenance.numeric_overflow") from exc
    if not math.isfinite(value):
        raise ValueError("maintenance.numeric_overflow")
    return value


def rank_ci_opportunities(runs, opportunities, *, window_days):
    """Rank reductions; allocate overlapping runs once, conservatively.

    Run fields: run_id, workflow_id, source_ref, runner_seconds and
    wall_seconds (optional/null means unobserved). Opportunity fields:
    opportunity_id, run_ids, evidence_refs, runner_savings_fraction and
    wall_savings_fraction. Fractions are in [0, 1]. Greedy allocation orders
    by complete standalone estimated runner minutes saved, then id. Missing
    runner timings leave a proposal explicitly unranked, after ranked rows.
    A run allocated to one proposal cannot contribute to another proposal's
    aggregate. Partial timings appear only as observed lower bounds.
    """
    days = _number(window_days, "window_days")
    if days == 0:
        raise ValueError("maintenance.invalid_window_days")
    indexed = {}
    for run in runs:
        run_id = _text(run, "run_id")
        if run_id in indexed:
            raise ValueError("maintenance.duplicate_run_id")
        indexed[run_id] = {
            "workflow_id": _text(run, "workflow_id"),
            "source_ref": _text(run, "source_ref"),
            "runner_seconds": _number(run.get("runner_seconds"), "runner_seconds", nullable=True),
            "wall_seconds": _number(run.get("wall_seconds"), "wall_seconds", nullable=True),
        }
    candidates, seen = [], set()
    for proposal in opportunities:
        candidate_id = _text(proposal, "opportunity_id")
        if candidate_id in seen:
            raise ValueError("maintenance.duplicate_opportunity_id")
        seen.add(candidate_id)
        ids = _refs(proposal, "run_ids")
        if not set(ids) <= indexed.keys():
            raise ValueError("maintenance.unknown_run_id")
        runner = _number(proposal.get("runner_savings_fraction"), "runner_savings_fraction", maximum=1)
        wall = _number(proposal.get("wall_savings_fraction"), "wall_savings_fraction", maximum=1)
        baseline = _timings(indexed, ids, days)
        candidates.append({
            "opportunity_id": candidate_id, "run_ids": ids,
            "evidence_refs": _refs(proposal, "evidence_refs"),
            "baseline": baseline, "runner_savings_fraction": runner,
            "wall_savings_fraction": wall,
            "standalone_runner_minutes_saved_per_day": _scale(baseline["runner_minutes_per_day"], runner),
            "ranking_status": "ranked" if baseline["runner_minutes_per_day"] is not None else "unranked_missing_runner_timing",
        })
    candidates.sort(key=lambda item: (item["standalone_runner_minutes_saved_per_day"] is None,
                                     -(item["standalone_runner_minutes_saved_per_day"] or 0), item["opportunity_id"]))
    allocated = set()
    for proposal in candidates:
        ids = [run_id for run_id in proposal["run_ids"] if run_id not in allocated]
        proposal["excluded_overlap_run_ids"] = sorted(set(proposal["run_ids"]) & allocated)
        allocated.update(ids)
        proposal["allocated_run_ids"] = ids
        totals = _timings(indexed, ids, days)
        proposal["allocated_timing"] = totals
        for metric in ("runner", "wall"):
            fraction = proposal[metric + "_savings_fraction"]
            proposal[metric + "_minutes_saved_per_day"] = _scale(totals[metric + "_minutes_per_day"], fraction)
            proposal["observed_" + metric + "_savings_lower_bound_minutes_per_day"] = _scale(totals["observed_" + metric + "_minutes_per_day"], fraction)
        proposal["estimate_basis"] = "user_supplied_fraction_of_observed_time"
        proposal["confidence"] = "requires_validation"
        proposal["source_refs"] = sorted({indexed[key]["source_ref"] for key in proposal["run_ids"]})
        proposal["validation_plan"] = [
            "Compare equivalent workloads before and after the change.",
            "Preserve required coverage and failure rejection behavior.",
            "Measure runner consumption separately from critical-path duration.",
        ]
    return {
        "schema": "agentos.maintenance-ci.v1", "window_days": days,
        "baseline": _timings(indexed, sorted(indexed), days),
        "opportunities": candidates,
        "estimated_runner_minutes_saved_per_day": _complete_total(row["runner_minutes_saved_per_day"] for row in candidates),
        "estimated_wall_minutes_saved_per_day": _complete_total(row["wall_minutes_saved_per_day"] for row in candidates),
        "allocation": "greedy_exclusive_run", "automatic_execution": False,
    }


def _timings(indexed, ids, days):
    result = {"runs": len(ids), "executions_per_day": _number(len(ids) / days, "executions_per_day")}
    for metric in ("runner", "wall"):
        values = [indexed[key][metric + "_seconds"] for key in ids]
        known = [value for value in values if value is not None]
        subtotal = _number(_total(known) / 60 / days, metric + "_minutes_per_day") if known or not ids else None
        result["observed_" + metric + "_minutes_per_day"] = subtotal
        result[metric + "_minutes_per_day"] = subtotal if len(known) == len(ids) else None
        result[metric + "_observed_runs"] = len(known)
        result[metric + "_coverage"] = len(known) / len(ids) if ids else None
    return result


def _scale(value, fraction):
    return value * fraction if value is not None else None


def _complete_total(values):
    values = list(values)
    return _total(values) if all(value is not None for value in values) else None


def classify_test_failures(records):
    """Group only comparable source-tree/environment/test observations.

    Records require run_id, source_tree, environment (a stable environment
    fingerprint), test_id, source_ref and outcome pass/fail. Failure records
    additionally require failure_kind assertion/infrastructure/code_defect/
    unknown. Caller-supplied causes remain hypotheses; mixed assertion
    outcomes identify candidates, not confirmed flaky tests.
    """
    groups, seen = defaultdict(list), set()
    for record in records:
        key = tuple(_text(record, field) for field in ("source_tree", "environment", "test_id"))
        run_id, source_ref = _text(record, "run_id"), _text(record, "source_ref")
        identity = (*key, run_id)
        if identity in seen:
            raise ValueError("maintenance.duplicate_test_observation")
        seen.add(identity)
        outcome = record.get("outcome")
        if outcome not in ("pass", "fail"):
            raise ValueError("maintenance.invalid_outcome")
        kind = record.get("failure_kind")
        if outcome == "fail" and kind not in ("assertion", "infrastructure", "code_defect", "unknown"):
            raise ValueError("maintenance.invalid_failure_kind")
        groups[key].append({"run_id": run_id, "source_ref": source_ref, "outcome": outcome,
                            "failure_kind": kind if outcome == "fail" else None})
    results = []
    for key, observations in sorted(groups.items()):
        observations.sort(key=lambda item: item["run_id"])
        failures = [item for item in observations if item["outcome"] == "fail"]
        kinds = {item["failure_kind"] for item in failures}
        passed = len(observations) - len(failures)
        classification = _failure_class(kinds, passed)
        repair = _repair_plan(classification)
        if repair:
            repair["frozen_scope"] = {"source_tree": key[0], "environment": key[1], "test_id": key[2]}
            repair["source_refs"] = sorted({item["source_ref"] for item in observations})
        results.append({
            "source_tree": key[0], "environment": key[1], "test_id": key[2],
            "classification": classification, "passes": passed, "failures": len(failures),
            "evidence": observations, "repair_proposal": repair,
        })
    return {"schema": "agentos.maintenance-flakes.v1", "groups": results,
            "automatic_execution": False}


def _failure_class(kinds, passed):
    if not kinds:
        return "no_failure"
    if kinds == {"infrastructure"}:
        return "infrastructure_failure"
    if kinds == {"code_defect"} and not passed:
        return "code_defect_candidate"
    if kinds == {"assertion"} and passed:
        return "flaky_candidate"
    if kinds == {"assertion"}:
        return "consistent_test_failure"
    return "unknown"


def _repair_plan(classification):
    targets = {
        "flaky_candidate": "Inspect shared state, ordering, random seeds and clock dependencies; repair one demonstrated cause.",
        "infrastructure_failure": "Inspect runner health and resource evidence; repair the demonstrated infrastructure cause.",
        "code_defect_candidate": "Reproduce the reported defect and repair one demonstrated code path.",
        "consistent_test_failure": "Reproduce the failure before deciding whether the code or test is defective.",
        "unknown": "Collect missing cause evidence before proposing a code change.",
    }
    if classification == "no_failure":
        return None
    return {
        "goal": targets[classification], "maximum_causes": 1,
        "validation_plan": [
            "Retain original assertions and demonstrate the pre-fix failure.",
            "Run the focused test under the same source and environment conditions after repair.",
            "Check affected acceptance behavior; do not suppress failures or add blind retries.",
        ],
        "requires_root_cause_evidence": True,
    }
