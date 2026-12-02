"""One read-only explanation of a Build: what happened, what waits, what it cost.

Every step comes from an existing record: the Mission, its workflow
transitions, Runs and their usage Events, verification Evidence, binding
Reviews, PullRequests, gate and merge Receipts, re-drive markers, and the
native delivery-attempt journal. Build state, the blocker, the recovery hint
and the open decision come from the Build detail projection; this module
never derives them. A value that no record holds is "not_recorded", never
zero or success.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from .build_product import FINISHED, STOPPED, BuildProduct
from .build_reconciliation import reconcile_build
from .bundles import collect_mission_bundle, is_binding_review, verification_evidence
from .delivery_cards import GATE_BLOCKED_PREFIX
from .usage import mission_usage, normalize_usage_observation, parse_timestamp
from .verification_diagnosis import diagnose

REDRIVE_KIND = "delivery.automatic_redrive"
ATTEMPT_PHASES = {
    "reserved": "Merge attempt reserved. The merge call was not yet made.",
    "issued": "Merge call issued. Its outcome is not yet observed.",
    "merged": "Merge attempt recorded the merge.",
    "aborted": "Merge attempt stopped before the merge call.",
    "closed": "Merge attempt ended because the pull request closed.",
}


def _fact(value: object) -> dict[str, Any]:
    if value in (None, ""):
        return {"status": "not_recorded"}
    return {"status": "recorded", "value": value}


def _at(value: object) -> str | None:
    parsed = parse_timestamp(value)
    # One fixed-width UTC form, so string order is time order.
    return parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if parsed else None


def _step(kind: str, at: object, label: str, **facts: Any) -> dict[str, Any]:
    return {"kind": kind, "at": _at(at), "label": label, **facts}


def _bucket(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum only reported values; a group with no reported value stays unknown."""
    observed = [normalize_usage_observation(record) for record in records]
    tokens = [item.tokens for item in observed if item.tokens is not None]
    costs = [item.cost_usd for item in observed if item.cost_usd is not None]
    return {
        "records": len(observed),
        "tokens": _fact(sum(tokens) if tokens else None),
        "cost_usd": _fact(round(sum(costs), 6) if costs else None),
        "unknown_token_records": len(observed) - len(tokens),
        "unknown_cost_records": len(observed) - len(costs),
    }


def _run_step(bundle) -> tuple[dict[str, Any], dict[str, Any] | None]:
    run, usage = bundle.run.payload, bundle.usage_event
    observed = usage.payload if usage is not None else {}
    events = {event.payload.get("kind"): event.payload for event in bundle.events}
    started = (events.get("run.started") or {}).get("at") or bundle.run.created_at
    finished = events.get("run.finished") or {}
    duration = observed.get("wall_time_seconds")
    if duration is None and finished.get("at") and parse_timestamp(started):
        end = parse_timestamp(finished.get("at"))
        duration = round((end - parse_timestamp(started)).total_seconds()) if end else None
    engine = observed.get("engine") or run.get("engine")
    usage_record = ({**observed, "engine": engine} if usage is not None
                    else {"engine": engine, "tokens": None, "cost_usd": None})
    reported = normalize_usage_observation(usage_record)
    step = _step(
        "run", started, "Build work ran",
        run_id=bundle.run.id, engine=_fact(engine),
        model=_fact(observed.get("effective_model") or run.get("effective_model")),
        host=_fact(observed.get("execution_host") or run.get("execution_host")),
        outcome=_fact(finished.get("status")), duration_seconds=_fact(duration),
        tokens=_fact(reported.tokens), cost_usd=_fact(reported.cost_usd))
    return step, usage_record


def _review_step(node) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = node.payload
    usage = [dict(item) for item in payload.get("usage_observations") or []
             if isinstance(item, Mapping)]
    total = _bucket(usage)
    verdict = payload.get("approve")
    return _step(
        "review", node.created_at,
        "Review approved the change" if verdict is True
        else "Review blocked the change" if verdict is False else "Review recorded",
        verdict=_fact("approved" if verdict is True else "blocked" if verdict is False else None),
        reviewer=_fact(payload.get("reviewer_engine")),
        blockers=len(payload.get("blockers") or []),
        tokens=total["tokens"] if usage else _fact(None),
        cost_usd=total["cost_usd"] if usage else _fact(None)), usage


def _verification_step(evidence) -> dict[str, Any]:
    """Checks passed or failed; a failure also carries its diagnosis."""
    passed, observations = evidence.payload.get("passed"), evidence.payload.get("observations")
    return _step(
        "verification", evidence.created_at,
        "Checks passed" if passed is True
        else "Checks failed" if passed is False else "Checks recorded",
        passed=_fact(passed), commands=len(observations or []),
        **({"diagnosis": diagnose(observations)} if passed is False else {}))


def _gate_modules(payload: Mapping[str, Any]) -> list[str]:
    return [str(name) for name in (
        payload.get("failed_modules") or payload.get("wedged_modules") or [])]


def _delivery_steps(bundle, attempts) -> list[dict[str, Any]]:
    steps = []
    for run in bundle.runs:
        steps += [_step("pull_request", pr.created_at, "Pull request opened",
                        url=_fact(pr.payload.get("url")))
                  for pr in run.pull_requests]
        steps += [_step("redrive", event.payload.get("at") or event.created_at,
                        "Agent OS re-drove the interrupted automatic merge once")
                  for event in run.events if event.payload.get("kind") == REDRIVE_KIND]
    for receipt in bundle.receipts:
        payload = receipt.payload
        effect = payload.get("effect")
        if effect == "prospective_merge_gate":
            green = payload.get("disposition") == "green"
            steps.append(_step(
                "gate", receipt.created_at,
                "Pre-landing gate passed" if green else "Pre-landing gate did not pass",
                disposition=_fact(payload.get("disposition")),
                failed_modules=_gate_modules(payload)))
        elif effect == "merge":
            steps.append(_step("merged", receipt.created_at, "Change merged",
                               commit=_fact(payload.get("sha"))))
        elif effect == "pull_request_closed":
            steps.append(_step("closed", receipt.created_at,
                               "Pull request closed without merging"))
    prior = None
    for fact in attempts:
        key = (fact.get("attempt_id"), fact.get("phase"))
        if key == prior:
            continue  # a lease renewal is not a new phase
        prior = key
        steps.append(_step(
            "merge_attempt", fact.get("recorded_at"),
            ATTEMPT_PHASES.get(fact.get("phase"), "Merge attempt recorded"),
            phase=_fact(fact.get("phase")),
            **({"abandoned": _fact(fact["abandoned"])} if fact.get("abandoned") else {})))
    return steps


def _merge_attempts(graph, mission_id: str) -> list[dict[str, Any]]:
    """Native delivery-attempt phase changes, read under the caller's scope."""
    database = getattr(graph, "database", None)
    if database is None:
        return []
    from .storage.database import require_project
    from .storage.delivery_attempts import history
    with database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return history(SimpleNamespace(conn=conn, scope=graph.scope,
                                       project=graph.project), mission_id)


def _now(view: Mapping[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    recovery = view.get("recovery") or {}
    reason, hint = recovery.get("reason"), recovery.get("hint")
    decision = view.get("current_action")
    failed = []
    if str(reason or "").startswith(GATE_BLOCKED_PREFIX):
        gates = [step for step in steps if step["kind"] == "gate"]
        failed = (gates[-1]["failed_modules"] if gates and gates[-1]["failed_modules"]
                  else [part.strip() for part in reason.split(":", 1)[-1].split(",")])
    if decision and not (failed and hint):
        waiting = f"Your decision: {decision.get('title') or 'Review decision'}"
        action = {"kind": "decision", "decision_id": decision.get("decision_id"),
                  "label": decision.get("title"), "detail": decision.get("question")}
    elif recovery.get("action"):
        waiting = reason or view.get("state_detail")
        action = {"kind": "recovery_action", "action": recovery["action"], "detail": hint}
    elif hint:
        waiting = reason or view.get("state_detail")
        action = {"kind": "owner_step", "detail": hint,
                  **({"decision_id": decision.get("decision_id")} if decision else {})}
    elif view.get("state") in (FINISHED, STOPPED):
        waiting = None
        action = {"kind": "none", "detail": "No action is needed."}
    else:
        waiting = reason or view.get("state_detail")
        action = {"kind": "not_recorded"}
    effects = [step for step in steps if step["kind"] != "blocked"]
    checks = [step for step in steps if step["kind"] == "verification"]
    diagnosis = checks[-1].get("diagnosis") if checks else None
    return {"last_effect": effects[-1] if effects else None, "waiting_on": waiting,
            "failed_modules": failed, "next_action": action,
            "verification": ({key: diagnosis[key] for key in ("category", "summary", "next_step")}
                             if diagnosis else None)}


def project_explanation(view, bundle, attempts=(), planning_usage=()) -> dict[str, Any]:
    """Join one Build's records into an ordered, evidence-only account."""
    mission = bundle.mission
    steps = [_step("created", mission.created_at, "Build created")]
    for event in bundle.events:
        payload = event.payload
        if (payload.get("kind") == "workflow.transition" and payload.get("state") == "APPROVED"
                and payload.get("trigger") in ("approve", "admission")):
            steps.append(_step("approved", payload.get("at") or event.created_at,
                               "Build approved", approver=_fact(payload.get("actor"))))
            break
    phases = {"planning": [dict(item) for item in planning_usage],
              "execution": [], "review": []}
    for run in bundle.runs:
        step, usage = _run_step(run)
        steps.append(step)
        phases["execution"].append(usage)
        evidence = max(verification_evidence(run.evidence),
                       key=lambda node: (node.created_at, node.id), default=None)
        if evidence is not None:
            steps.append(_verification_step(evidence))
        for review in run.reviews:
            if is_binding_review(review.payload):
                step, usage = _review_step(review)
                steps.append(step)
                phases["review"] += usage
    steps += _delivery_steps(bundle, attempts)
    reason = (view.get("recovery") or {}).get("reason")
    if reason:
        steps.append(_step("blocked", view.get("updated_at"), "Build blocked",
                           reason=_fact(reason)))
    steps.sort(key=lambda step: step["at"] or "~")  # an undated step sorts last
    engines: dict[str, list] = {}
    for record in (item for group in phases.values() for item in group):
        engines.setdefault(str(record.get("engine") or "not recorded"), []).append(record)
    total = _bucket([item for group in phases.values() for item in group])
    return {
        "build_id": view.get("id"), "state": view.get("state"),
        "activity_label": view.get("activity_label") or view.get("state"),
        "timeline": steps, "now": _now(view, steps),
        "cost": {"phases": [{"phase": name, **_bucket(records)}
                            for name, records in phases.items()],
                 "engines": [{"engine": name, **_bucket(records)}
                             for name, records in sorted(engines.items())],
                 "total": total,
                 "complete": total["records"] > 0 and not total["unknown_cost_records"]},
    }


def explain_build(service, mission_id: str) -> dict[str, Any]:
    """The explanation for one Build the caller's scoped service can read."""
    view = BuildProduct(service).get(mission_id)
    bundle = collect_mission_bundle(service.graph, mission_id)
    planning = [source for source in mission_usage(service.graph, bundle.mission)["sources"]
                if source.get("source") == "oracle"]
    explanation = project_explanation(
        view, bundle, _merge_attempts(service.graph, mission_id), planning)
    explanation["reconciliation"] = reconcile_build(service.graph, mission_id)
    return explanation
