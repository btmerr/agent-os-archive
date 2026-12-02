"""Compare model and effort economics without changing routing.

One record represents a complete task, including all attempts and all cost
components. Attribute review/repair/verification costs to the author setting,
even when another model performed those phases. Compare only within an
explicit task_class. These are observational summaries, not causal rankings.
"""

from __future__ import annotations

from collections import defaultdict

from .maintenance_ci import _number, _text, _total

PHASES = frozenset({"planning", "author", "review", "repair", "verification",
                    "integration", "delivery", "infrastructure"})


def compare_model_effort(records, *, minimum_tasks=10):
    """Return complete task economics grouped by task_class/model/effort.

    Required task fields: task_id, task_class, model, effort, accepted (bool),
    outcome_ref, source_ref, intervention_count, costs_complete, components. Required cost
    fields: component_id, phase, cost_kind observed/estimated/unknown,
    cost_usd (null for unknown). Optional tokens/duration_seconds can be
    null. Currency is USD only. Missing components require an explicit
    unknown component, never an empty list. Every phase must be represented
    (explicit zero cost is allowed). costs_complete must be a boolean;
    false prevents a complete cost comparison. outcome_ref points to verified
    acceptance/rejection evidence, not an agent's completion message.
    """
    if type(minimum_tasks) is not int or minimum_tasks < 1:
        raise ValueError("maintenance.invalid_minimum_tasks")
    groups, seen, cost_ids = defaultdict(list), set(), set()
    for record in records:
        task_id = _text(record, "task_id")
        if task_id in seen:
            raise ValueError("maintenance.duplicate_task_id")
        seen.add(task_id)
        key = tuple(_text(record, field) for field in ("task_class", "model", "effort"))
        if type(record.get("accepted")) is not bool:
            raise ValueError("maintenance.invalid_accepted")
        if type(record.get("costs_complete")) is not bool:
            raise ValueError("maintenance.invalid_costs_complete")
        touches = record.get("intervention_count")
        if type(touches) is not int or touches < 0:
            raise ValueError("maintenance.invalid_intervention_count")
        components = _components(record.get("components"))
        component_ids = {item["component_id"] for item in components}
        if component_ids & cost_ids:
            raise ValueError("maintenance.duplicate_component_id")
        cost_ids.update(component_ids)
        groups[key].append({
            "task_id": task_id, "accepted": record["accepted"],
            "outcome_ref": _text(record, "outcome_ref"),
            "source_ref": _text(record, "source_ref"),
            "intervention_count": touches,
            "costs_complete": record["costs_complete"],
            "components": components,
        })
    return {"schema": "agentos.maintenance-models.v1",
            "minimum_tasks": minimum_tasks,
            "groups": [_summarize(key, tasks, minimum_tasks) for key, tasks in sorted(groups.items())],
            "automatic_routing": False, "comparison": "observational_within_task_class"}


def _components(values):
    if not isinstance(values, list) or not values:
        raise ValueError("maintenance.invalid_components")
    result, seen = [], set()
    for component in values:
        component_id = _text(component, "component_id")
        if component_id in seen:
            raise ValueError("maintenance.duplicate_component_id")
        seen.add(component_id)
        phase, kind = component.get("phase"), component.get("cost_kind")
        if not isinstance(phase, str) or phase not in PHASES or kind not in ("observed", "estimated", "unknown"):
            raise ValueError("maintenance.invalid_cost_component")
        cost = _number(component.get("cost_usd"), "cost_usd", nullable=kind == "unknown")
        if kind == "unknown" and cost is not None:
            raise ValueError("maintenance.unknown_cost_has_value")
        result.append({
            "component_id": component_id, "phase": phase, "cost_kind": kind,
            "cost_usd": cost,
            "tokens": _number(component.get("tokens"), "tokens", nullable=True),
            "duration_seconds": _number(component.get("duration_seconds"), "duration_seconds", nullable=True),
        })
    if {item["phase"] for item in result} != PHASES:
        raise ValueError("maintenance.missing_cost_phase")
    return sorted(result, key=lambda item: item["component_id"])


def _summarize(key, tasks, minimum_tasks):
    tasks.sort(key=lambda item: item["task_id"])
    components = [component for task in tasks for component in task["components"]]
    accepted = sum(task["accepted"] for task in tasks)
    observed = _total(item["cost_usd"] for item in components if item["cost_kind"] == "observed")
    estimated = _total(item["cost_usd"] for item in components if item["cost_kind"] == "estimated")
    known_cost = _total([observed, estimated])
    unknown = sum(item["cost_kind"] == "unknown" for item in components)
    complete = all(task["costs_complete"] for task in tasks)
    observed_tasks = sum(task["costs_complete"] and all(item["cost_kind"] == "observed" for item in task["components"]) for task in tasks)
    return {
        "task_class": key[0], "model": key[1], "effort": key[2],
        "tasks": len(tasks), "accepted": accepted, "rejected": len(tasks) - accepted,
        "acceptance_rate": accepted / len(tasks),
        "intervention_count": sum(task["intervention_count"] for task in tasks),
        "observed_cost_usd": observed, "estimated_cost_usd": estimated,
        "unknown_cost_components": unknown,
        "fully_observed_tasks": observed_tasks,
        "costs_complete": complete,
        "observed_cost_coverage": observed_tasks / len(tasks),
        "observed_cost_per_accepted_usd": observed / accepted if accepted and observed_tasks == len(tasks) else None,
        "known_cost_per_accepted_usd": known_cost / accepted if accepted and not unknown and complete else None,
        "known_cost_includes_estimates": any(item["cost_kind"] == "estimated" for item in components),
        "thin_sample": len(tasks) < minimum_tasks,
        "routing_recommendation": None,
        "phase_costs": {phase: _phase_costs(components, phase) for phase in sorted(PHASES)},
        "usage": {metric: _usage(components, metric) for metric in ("tokens", "duration_seconds")},
        "evidence": tasks,
    }


def _phase_costs(components, phase):
    selected = [item for item in components if item["phase"] == phase]
    return {
        "observed_cost_usd": _total(item["cost_usd"] for item in selected if item["cost_kind"] == "observed"),
        "estimated_cost_usd": _total(item["cost_usd"] for item in selected if item["cost_kind"] == "estimated"),
        "unknown_components": sum(item["cost_kind"] == "unknown" for item in selected),
    }


def _usage(components, metric):
    values = [item[metric] for item in components if item[metric] is not None]
    return {"known_total": _total(values), "observed_components": len(values),
            "coverage": len(values) / len(components)}
