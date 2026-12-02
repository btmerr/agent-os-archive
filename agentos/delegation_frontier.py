"""Read-side Delegation Frontier advisory analysis.

Compares historical missions across plausible routing strategies by
accepted-outcome value per owner minute and per dollar. Purely advisory:
never writes the graph and never changes resolve_routing or execution.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Mapping, Sequence

from .bundles import (
    MissionBundle, all_receipts_by_run, collect_mission_bundle,
    is_binding_review,
)
from .graph import Graph, GraphError
from .outcome import outcome_receipt
from .routing_ledger import (
    LEDGER_MERGED_THRESHOLD, classification_of, load_routing_policy,
    project_run_cost, resolve_routing, usage_recorded_at,
)

# Stable route taxonomy. Order is the comparison presentation order.
ROUTE_OWNER_DIRECT = "owner-direct"
ROUTE_DETERMINISTIC_TOOL = "deterministic-tool"
ROUTE_CHEAPER_EXECUTOR = "cheaper-executor"
ROUTE_FRONTIER_PLANNER = "frontier-planner"
ROUTE_INDEPENDENT_REVIEWER = "independent-reviewer"
ROUTE_DECOMPOSITION = "decomposition"
ROUTE_DEFER_DECLINE = "defer-decline"

ROUTE_TAXONOMY = (
    ROUTE_OWNER_DIRECT,
    ROUTE_DETERMINISTIC_TOOL,
    ROUTE_CHEAPER_EXECUTOR,
    ROUTE_FRONTIER_PLANNER,
    ROUTE_INDEPENDENT_REVIEWER,
    ROUTE_DECOMPOSITION,
    ROUTE_DEFER_DECLINE,
)

KIND_OBSERVED = "observed"
KIND_COUNTERFACTUAL = "counterfactual"

# Uncertainty for counterfactual estimates. Observed routes use "observed".
UNCERTAINTY_OBSERVED = "observed"
UNCERTAINTY_LOW = "low"
UNCERTAINTY_MEDIUM = "medium"
UNCERTAINTY_HIGH = "high"
UNCERTAINTY_UNKNOWN = "unknown"

# Engines treated as cheaper executors vs frontier planners for inference.
_CHEAPER_ENGINES = frozenset({
    "kimi", "grok", "muse", "hermes", "deepseek", "opencode",
})
_FRONTIER_ENGINES = frozenset({"claude", "codex"})

_REVERSIBILITY_EASY = "easy"
_REVERSIBILITY_MODERATE = "moderate"
_REVERSIBILITY_HARD = "hard"

# Owner-attention default when Decision→Answer timestamps are missing.
_DEFAULT_ATTENTION_MINUTES = 0.0


def compare_delegation_routes(
    graph: Graph,
    mission_rows: Sequence[Mapping],
    *,
    ledger_rows: Sequence[Mapping] | None = None,
    policy: Mapping | None = None,
    eligible_engines: Sequence[str] | None = None,
) -> dict:
    """Build the advisory Delegation Frontier report from a graph.

    Returns per-mission route comparisons (one observed + counterfactuals),
    aggregate accepted-outcome ratios gated by the ledger sample threshold,
    and owner-directive divergences from class/engine ledger recommendations.
    """
    receipts = all_receipts_by_run(graph)
    cases: list[dict] = []
    for row in sorted(mission_rows, key=lambda item: str(item.get("mission_id") or "")):
        mission_id = str(row.get("mission_id") or "")
        if not mission_id:
            continue
        try:
            bundle = collect_mission_bundle(
                graph, mission_id, receipts_by_run=receipts)
        except GraphError:
            continue
        cases.append(_case_from_bundle(
            graph, bundle, state=str(row.get("state") or "")))
    return analyze_cases(
        cases,
        ledger_rows=list(ledger_rows or ()),
        policy=policy,
        eligible_engines=eligible_engines,
    )


def analyze_cases(
    cases: Sequence[Mapping],
    *,
    ledger_rows: Sequence[Mapping] | None = None,
    policy: Mapping | None = None,
    eligible_engines: Sequence[str] | None = None,
) -> dict:
    """Analyze pre-structured mission cases (fixtures or projected).

    Does not open or mutate a graph. Suitable for unit tests backed by
    tests/fixtures/delegation_frontier_cases.json.
    """
    policy_doc = dict(policy) if policy is not None else load_routing_policy()
    ledger = list(ledger_rows or ())
    eligible = sorted({str(e) for e in (eligible_engines or ()) if str(e)})
    if not eligible:
        eligible = sorted({
            str(row.get("engine") or "")
            for row in ledger if row.get("engine")
        } | {
            str(case.get("engine") or "")
            for case in cases if case.get("engine")
        })
        eligible = [e for e in eligible if e and e != "unknown"]

    missions: list[dict] = []
    divergences: list[dict] = []
    for case in cases:
        entry = _analyze_one_case(
            case, ledger_rows=ledger, policy=policy_doc,
            eligible_engines=eligible)
        missions.append(entry)
        if entry.get("owner_directive_divergence"):
            divergences.append(entry["owner_directive_divergence"])

    ratios = _accepted_outcome_ratios(missions)
    return {
        "advisory_only": True,
        "route_taxonomy": list(ROUTE_TAXONOMY),
        "sample_threshold_merged": LEDGER_MERGED_THRESHOLD,
        "accepted_outcome_ratios": ratios,
        "missions": missions,
        "owner_directive_divergences": divergences,
        "mission_count": len(missions),
    }


def analyze_fixture_document(document: Mapping) -> dict:
    """Analyze a fixture JSON document without a live graph."""
    return analyze_cases(
        document.get("missions") or (),
        ledger_rows=document.get("ledger_rows") or (),
        policy=document.get("policy"),
        eligible_engines=document.get("eligible_engines"),
    )


def owner_attention_minutes_from_timestamps(
    pairs: Sequence[tuple[str | None, str | None]],
) -> dict:
    """Sum Decision→Answer wall intervals in minutes.

    Each pair is (decision_created_at, answer_created_at). Incomplete pairs
    are skipped; the result surfaces how many pairs contributed.
    """
    total = 0.0
    counted = 0
    skipped = 0
    for decision_at, answer_at in pairs:
        start = _parse_ts(decision_at)
        end = _parse_ts(answer_at)
        if start is None or end is None:
            skipped += 1
            continue
        delta = (end - start).total_seconds() / 60.0
        if delta < 0:
            skipped += 1
            continue
        total += delta
        counted += 1
    return {
        "owner_attention_minutes": round(total, 4),
        "decision_answer_pairs": counted,
        "skipped_pairs": skipped,
        "complete": skipped == 0,
    }


def owner_attention_minutes(bundle: MissionBundle) -> dict:
    """Owner attention from Decision/Answer node timestamps on a bundle."""
    pairs: list[tuple[str | None, str | None]] = []
    for decision, answers in bundle.decisions:
        if not answers:
            pairs.append((decision.created_at, None))
            continue
        for answer in answers:
            pairs.append((decision.created_at, answer.created_at))
    if not pairs:
        return {
            "owner_attention_minutes": _DEFAULT_ATTENTION_MINUTES,
            "decision_answer_pairs": 0,
            "skipped_pairs": 0,
            "complete": True,
        }
    return owner_attention_minutes_from_timestamps(pairs)


def mission_cost_evidence(bundle: MissionBundle) -> dict:
    """Project per-run costs via routing_ledger.project_run_cost."""
    engine = str(bundle.mission.payload.get("engine") or "unknown")
    total = 0.0
    details: list[dict] = []
    unpriced = 0
    for run in bundle.runs:
        usage = run.usage_event
        if usage is None:
            unpriced += 1
            continue
        run_engine = str(
            usage.payload.get("engine")
            or run.run.payload.get("engine")
            or engine
        )
        projection = project_run_cost(
            usage.payload,
            engine=run_engine,
            recorded_at=usage_recorded_at(usage.payload, usage.created_at),
        )
        if projection.get("cost_usd") is not None:
            total += float(projection["cost_usd"])
            details.append(projection)
        else:
            unpriced += 1
    complete = len(bundle.runs) > 0 and unpriced == 0
    bases = sorted({d.get("basis") for d in details if d.get("basis")})
    basis = bases[0] if len(bases) == 1 else ("mixed" if bases else None)
    if len(bundle.runs) == 0:
        complete = True
        basis = "no-runs"
        total_out: float | None = 0.0
    else:
        total_out = round(total, 6) if complete else None
    return {
        "cost_usd": total_out if complete else (round(total, 6) if details else None),
        "cost_evidence": {
            "complete": complete,
            "basis": basis,
            "priced_runs": len(details),
            "unpriced_count": unpriced,
            "run_count": len(bundle.runs),
        },
    }


def infer_observed_route(
    *,
    engine: str | None,
    state: str,
    has_runs: bool,
    outcome_overall: str | None,
    has_binding_review: bool,
    engine_mix: Mapping | None = None,
    routing_rationale: Mapping | None = None,
    explicit_hint: str | None = None,
) -> str:
    """Infer the route actually taken from settlement and routing evidence."""
    if explicit_hint in ROUTE_TAXONOMY:
        return explicit_hint
    overall = str(outcome_overall or "").lower()
    state_u = str(state or "").upper()
    mix = engine_mix if isinstance(engine_mix, Mapping) else {}
    rationale = routing_rationale if isinstance(routing_rationale, Mapping) else {}

    if overall in {"stopped", "failed"} and not has_runs:
        choice = str(
            (rationale.get("owner_choice") if rationale else None) or ""
        ).lower()
        if choice in {"discard", "decline", "defer"}:
            return ROUTE_DEFER_DECLINE
        if state_u in {"CANCELLED", "FAILED"}:
            return ROUTE_DEFER_DECLINE
        return ROUTE_OWNER_DIRECT

    if not has_runs and state_u in {"CANCELLED"}:
        return ROUTE_DEFER_DECLINE

    if not has_runs:
        return ROUTE_OWNER_DIRECT

    if str(mix.get("decomposition") or "").lower() in {"true", "1", "yes"}:
        return ROUTE_DECOMPOSITION
    if rationale.get("route") in ROUTE_TAXONOMY:
        return str(rationale["route"])

    engine_id = str(engine or mix.get("execution") or "").strip().casefold()
    planning = str(mix.get("planning") or "").strip().casefold()

    # Independent reviewer is a first-class route only when review was the
    # dominant recorded strategy (explicit review mode without execution work
    # would be rare; use explicit engine_mix flag when present).
    if str(mix.get("primary_route") or "") == ROUTE_INDEPENDENT_REVIEWER:
        return ROUTE_INDEPENDENT_REVIEWER
    if str(mix.get("primary_route") or "") == ROUTE_DETERMINISTIC_TOOL:
        return ROUTE_DETERMINISTIC_TOOL
    if str(mix.get("primary_route") or "") == ROUTE_DECOMPOSITION:
        return ROUTE_DECOMPOSITION

    if planning in _FRONTIER_ENGINES and engine_id in _CHEAPER_ENGINES:
        # Cheap execution after frontier planning still counts as the
        # executor route actually taken for the unit of work.
        return ROUTE_CHEAPER_EXECUTOR
    if engine_id in _FRONTIER_ENGINES:
        return ROUTE_FRONTIER_PLANNER
    if engine_id in _CHEAPER_ENGINES:
        return ROUTE_CHEAPER_EXECUTOR
    if has_binding_review and not engine_id:
        return ROUTE_INDEPENDENT_REVIEWER
    if engine_id:
        return ROUTE_CHEAPER_EXECUTOR
    return ROUTE_OWNER_DIRECT


def format_report_text(report: Mapping) -> str:
    """Render a human-readable advisory comparison."""
    lines = [
        "Delegation Frontier (advisory only)",
        f"missions: {report.get('mission_count', 0)}",
        f"sample threshold (merged): {report.get('sample_threshold_merged')}",
    ]
    ratios = report.get("accepted_outcome_ratios") or {}
    lines.append(
        "accepted-outcome ratios: "
        f"per_owner_minute={ratios.get('per_owner_minute')!r} "
        f"per_dollar={ratios.get('per_dollar')!r} "
        f"qualified={ratios.get('qualified')}"
    )
    divergences = report.get("owner_directive_divergences") or ()
    lines.append(f"owner-directive divergences: {len(divergences)}")
    for div in divergences:
        lines.append(
            f"  - {div.get('mission_id')}: owner={div.get('owner_engine')} "
            f"ledger={div.get('ledger_recommended_engine')} "
            f"delta={div.get('outcome_delta')}"
        )
    for mission in report.get("missions") or ():
        lines.append("")
        lines.append(
            f"mission {mission.get('mission_id')} "
            f"[{mission.get('state')}] class={mission.get('mission_class')} "
            f"observed={mission.get('observed_route')}"
        )
        cost_ev = mission.get("cost_evidence") or {}
        lines.append(
            f"  cost complete={cost_ev.get('complete')} "
            f"basis={cost_ev.get('basis')!r} "
            f"usd={mission.get('cost_usd')!r} "
            f"owner_min={mission.get('owner_attention_minutes')!r}"
        )
        for route in mission.get("routes") or ():
            lines.append(
                f"  - {route.get('kind')}: {route.get('route')} "
                f"uncertainty={route.get('uncertainty_tier')} "
                f"cost_complete={((route.get('cost_evidence') or {}).get('complete'))} "
                f"value/min={route.get('accepted_outcome_value_per_owner_minute')!r} "
                f"value/$={route.get('accepted_outcome_value_per_dollar')!r}"
            )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _case_from_bundle(graph: Graph, bundle: MissionBundle, *, state: str) -> dict:
    payload = bundle.mission.payload
    classification = classification_of(payload)
    cost = mission_cost_evidence(bundle)
    attention = owner_attention_minutes(bundle)
    receipt = outcome_receipt(graph, bundle, mission_state=state or None)
    has_binding = any(
        is_binding_review(review.payload)
        for run in bundle.runs for review in run.reviews
    )
    latency = _latency_minutes(bundle, state=state)
    accepted = (
        receipt.get("overall") == "merged"
        or (receipt.get("claims") or {}).get("owner_accepted", {}).get("status")
        == "confirmed"
    )
    mix = payload.get("engine_mix") if isinstance(payload.get("engine_mix"), Mapping) else {}
    rationale = (
        payload.get("routing_rationale")
        if isinstance(payload.get("routing_rationale"), Mapping) else {}
    )
    reversibility = _reversibility_for(
        state=state, overall=str(receipt.get("overall") or ""), has_runs=bool(bundle.runs))
    return {
        "mission_id": bundle.mission.id,
        "state": state,
        "mission_class": classification["class"],
        "engine": str(payload.get("engine") or "unknown"),
        "engine_mix": dict(mix),
        "routing_rationale": dict(rationale),
        "has_runs": bool(bundle.runs),
        "has_binding_review": has_binding,
        "outcome_overall": receipt.get("overall"),
        "accepted_outcome": bool(accepted),
        "owner_attention_minutes": attention["owner_attention_minutes"],
        "owner_attention": attention,
        "cost_usd": cost["cost_usd"],
        "cost_evidence": cost["cost_evidence"],
        "latency_minutes": latency,
        "reversibility": reversibility,
        "eligible_engines": None,
        "planning_engine": str(mix.get("planning") or "claude"),
    }


def _analyze_one_case(
    case: Mapping,
    *,
    ledger_rows: Sequence[Mapping],
    policy: Mapping,
    eligible_engines: Sequence[str],
) -> dict:
    mission_id = str(case.get("mission_id") or "")
    state = str(case.get("state") or "")
    mission_class = str(case.get("mission_class") or "bounded-fix")
    engine = str(case.get("engine") or "unknown")
    mix = case.get("engine_mix") if isinstance(case.get("engine_mix"), Mapping) else {}
    rationale = (
        case.get("routing_rationale")
        if isinstance(case.get("routing_rationale"), Mapping) else {}
    )
    has_runs = bool(case.get("has_runs", True))
    has_binding = bool(case.get("has_binding_review", False))
    overall = case.get("outcome_overall")
    if overall is None and state == "MERGED":
        overall = "merged"
    cost_evidence = _normalize_cost_evidence(case)
    cost_usd = case.get("cost_usd")
    if cost_usd is None and cost_evidence.get("complete") and has_runs is False:
        cost_usd = 0.0
    attention_minutes = float(case.get("owner_attention_minutes") or 0.0)
    latency = case.get("latency_minutes")
    latency_f = float(latency) if _finite(latency) else None
    reversibility = str(case.get("reversibility") or _REVERSIBILITY_MODERATE)
    accepted = bool(case.get("accepted_outcome", state == "MERGED"))
    accepted_value = 1.0 if accepted else 0.0

    observed_route = infer_observed_route(
        engine=engine,
        state=state,
        has_runs=has_runs,
        outcome_overall=str(overall or ""),
        has_binding_review=has_binding,
        engine_mix=mix,
        routing_rationale=rationale,
        explicit_hint=case.get("observed_route") or case.get("observed_route_hint"),
    )

    observed_entry = _route_entry(
        route=observed_route,
        kind=KIND_OBSERVED,
        uncertainty_tier=UNCERTAINTY_OBSERVED,
        cost_usd=cost_usd if _finite(cost_usd) else None,
        cost_evidence=cost_evidence,
        owner_attention_minutes=attention_minutes,
        latency_minutes=latency_f,
        reversibility=reversibility,
        accepted_value=accepted_value,
        source="graph-evidence",
    )

    eligible = list(case.get("eligible_engines") or eligible_engines)
    planning_engine = str(case.get("planning_engine") or mix.get("planning") or "claude")
    counterfactuals = _counterfactual_routes(
        observed_route=observed_route,
        mission_class=mission_class,
        engine=engine,
        ledger_rows=ledger_rows,
        policy=policy,
        eligible_engines=eligible,
        planning_engine=planning_engine,
        accepted_value=accepted_value,
        observed_attention=attention_minutes,
        observed_latency=latency_f,
        observed_cost=cost_usd if _finite(cost_usd) else None,
        observed_cost_evidence=cost_evidence,
    )
    # Guarantee at least two alternatives when taxonomy allows.
    if len(counterfactuals) < 2:
        for route in ROUTE_TAXONOMY:
            if route == observed_route:
                continue
            if any(cf["route"] == route for cf in counterfactuals):
                continue
            counterfactuals.append(_route_entry(
                route=route,
                kind=KIND_COUNTERFACTUAL,
                uncertainty_tier=UNCERTAINTY_HIGH,
                cost_usd=None,
                cost_evidence={"complete": False, "basis": None},
                owner_attention_minutes=None,
                latency_minutes=None,
                reversibility=_REVERSIBILITY_MODERATE,
                accepted_value=None,
                source="taxonomy-placeholder",
            ))
            if len(counterfactuals) >= 2:
                break

    routes = [observed_entry, *counterfactuals]
    divergence = _owner_directive_divergence(
        case=case,
        mission_id=mission_id,
        mission_class=mission_class,
        engine=engine,
        rationale=rationale,
        mix=mix,
        ledger_rows=ledger_rows,
        policy=policy,
        eligible_engines=eligible,
        planning_engine=planning_engine,
        accepted=accepted,
        cost_usd=cost_usd if _finite(cost_usd) else None,
        cost_evidence=cost_evidence,
        state=state,
        overall=str(overall or ""),
    )

    return {
        "mission_id": mission_id,
        "state": state,
        "mission_class": mission_class,
        "engine": engine,
        "observed_route": observed_route,
        "accepted_outcome": accepted,
        "accepted_outcome_value": accepted_value,
        "owner_attention_minutes": attention_minutes,
        "cost_usd": cost_usd if _finite(cost_usd) else None,
        "cost_evidence": cost_evidence,
        "latency_minutes": latency_f,
        "reversibility": reversibility,
        "routes": routes,
        "owner_directive_divergence": divergence,
    }


def _normalize_cost_evidence(case: Mapping) -> dict:
    raw = case.get("cost_evidence")
    if isinstance(raw, Mapping):
        complete = bool(raw.get("complete"))
        basis = raw.get("basis")
        return {
            "complete": complete,
            "basis": basis,
            "priced_runs": raw.get("priced_runs"),
            "unpriced_count": raw.get("unpriced_count", 0 if complete else 1),
            "run_count": raw.get("run_count"),
        }
    # Flat fixture fields.
    complete = case.get("cost_complete")
    if complete is None:
        complete = case.get("cost_usd") is not None
    return {
        "complete": bool(complete),
        "basis": case.get("cost_basis"),
        "priced_runs": case.get("priced_runs"),
        "unpriced_count": 0 if complete else int(case.get("unpriced_count") or 1),
        "run_count": case.get("run_count"),
    }


def _route_entry(
    *,
    route: str,
    kind: str,
    uncertainty_tier: str,
    cost_usd: float | None,
    cost_evidence: Mapping,
    owner_attention_minutes: float | None,
    latency_minutes: float | None,
    reversibility: str,
    accepted_value: float | None,
    source: str,
) -> dict:
    if kind == KIND_COUNTERFACTUAL and not uncertainty_tier:
        raise ValueError("counterfactual routes require an uncertainty tier")
    per_min = None
    per_dollar = None
    if accepted_value is not None and _finite(owner_attention_minutes):
        minutes = float(owner_attention_minutes)
        if minutes > 0:
            per_min = round(float(accepted_value) / minutes, 6)
    if (
        accepted_value is not None
        and _finite(cost_usd)
        and float(cost_usd) > 0
        and cost_evidence.get("complete") is True
    ):
        per_dollar = round(float(accepted_value) / float(cost_usd), 6)
    return {
        "route": route,
        "kind": kind,
        "uncertainty_tier": uncertainty_tier,
        "cost_usd": cost_usd,
        "cost_evidence": {
            "complete": bool(cost_evidence.get("complete")),
            "basis": cost_evidence.get("basis"),
            "unpriced_count": cost_evidence.get("unpriced_count"),
            "priced_runs": cost_evidence.get("priced_runs"),
            "run_count": cost_evidence.get("run_count"),
        },
        "owner_attention_minutes": owner_attention_minutes,
        "latency_minutes": latency_minutes,
        "reversibility": reversibility,
        "accepted_outcome_value": accepted_value,
        "accepted_outcome_value_per_owner_minute": per_min,
        "accepted_outcome_value_per_dollar": per_dollar,
        "source": source,
    }


def _counterfactual_routes(
    *,
    observed_route: str,
    mission_class: str,
    engine: str,
    ledger_rows: Sequence[Mapping],
    policy: Mapping,
    eligible_engines: Sequence[str],
    planning_engine: str,
    accepted_value: float,
    observed_attention: float,
    observed_latency: float | None,
    observed_cost: float | None,
    observed_cost_evidence: Mapping,
) -> list[dict]:
    """Build uncertainty-labeled alternatives for routes not actually taken."""
    alternatives: list[dict] = []
    for route in ROUTE_TAXONOMY:
        if route == observed_route:
            continue
        estimate = _estimate_route(
            route=route,
            mission_class=mission_class,
            engine=engine,
            ledger_rows=ledger_rows,
            policy=policy,
            eligible_engines=eligible_engines,
            planning_engine=planning_engine,
            accepted_value=accepted_value,
            observed_attention=observed_attention,
            observed_latency=observed_latency,
            observed_cost=observed_cost,
            observed_cost_evidence=observed_cost_evidence,
        )
        alternatives.append(estimate)
    return alternatives


def _estimate_route(
    *,
    route: str,
    mission_class: str,
    engine: str,
    ledger_rows: Sequence[Mapping],
    policy: Mapping,
    eligible_engines: Sequence[str],
    planning_engine: str,
    accepted_value: float,
    observed_attention: float,
    observed_latency: float | None,
    observed_cost: float | None,
    observed_cost_evidence: Mapping,
) -> dict:
    """Counterfactual estimate for one route, never labeled as fact."""
    if route == ROUTE_OWNER_DIRECT:
        # Owner does the work: model cost ~0, attention rises, fully reversible
        # until committed.
        attention = max(observed_attention * 3.0, 30.0)
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=UNCERTAINTY_HIGH,
            cost_usd=0.0,
            cost_evidence={"complete": True, "basis": "owner-direct-zero-model-cost"},
            owner_attention_minutes=round(attention, 4),
            latency_minutes=_scale_latency(observed_latency, 2.0),
            reversibility=_REVERSIBILITY_EASY,
            accepted_value=None,  # unknown without owner outcome history
            source="counterfactual-heuristic",
        )
    if route == ROUTE_DETERMINISTIC_TOOL:
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=UNCERTAINTY_HIGH,
            cost_usd=0.0,
            cost_evidence={"complete": False, "basis": "tool-cost-unmetered"},
            owner_attention_minutes=round(max(observed_attention * 0.25, 2.0), 4),
            latency_minutes=_scale_latency(observed_latency, 0.2),
            reversibility=_REVERSIBILITY_EASY,
            accepted_value=None,
            source="counterfactual-heuristic",
        )
    if route == ROUTE_DEFER_DECLINE:
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=UNCERTAINTY_MEDIUM,
            cost_usd=0.0,
            cost_evidence={"complete": True, "basis": "deferred-zero-spend"},
            owner_attention_minutes=round(max(observed_attention * 0.1, 1.0), 4),
            latency_minutes=0.0,
            reversibility=_REVERSIBILITY_EASY,
            accepted_value=0.0,
            source="counterfactual-heuristic",
        )
    if route == ROUTE_DECOMPOSITION:
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=UNCERTAINTY_HIGH,
            cost_usd=(round(float(observed_cost) * 1.4, 6)
                      if _finite(observed_cost) else None),
            cost_evidence={
                "complete": False,
                "basis": "decomposition-scaled-observed",
            },
            owner_attention_minutes=round(max(observed_attention * 1.5, 5.0), 4),
            latency_minutes=_scale_latency(observed_latency, 1.8),
            reversibility=_REVERSIBILITY_MODERATE,
            accepted_value=None,
            source="counterfactual-heuristic",
        )
    if route == ROUTE_INDEPENDENT_REVIEWER:
        review_premium = 0.5
        cost = (round(float(observed_cost) + review_premium, 6)
                if _finite(observed_cost) else None)
        complete = bool(observed_cost_evidence.get("complete")) and _finite(observed_cost)
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=UNCERTAINTY_MEDIUM if complete else UNCERTAINTY_HIGH,
            cost_usd=cost,
            cost_evidence={
                "complete": complete,
                "basis": "observed-plus-review-premium" if complete else None,
            },
            owner_attention_minutes=round(max(observed_attention * 0.8, 3.0), 4),
            latency_minutes=_scale_latency(observed_latency, 1.2),
            reversibility=_REVERSIBILITY_MODERATE,
            accepted_value=None,
            source="counterfactual-heuristic",
        )

    # Engine-shaped routes: cheaper-executor / frontier-planner via ledger.
    preferred = _preferred_engines_for_route(route)
    row, uncertainty = _best_ledger_row(
        ledger_rows, mission_class=mission_class, preferred_engines=preferred,
        eligible_engines=eligible_engines)
    if row is None:
        # Fall back to resolve_routing without owner directive for a policy hint.
        try:
            resolution = resolve_routing(
                mission_class=mission_class,
                policy=policy,
                eligible_engines=eligible_engines or list(preferred) or [planning_engine],
                planning_engine=planning_engine,
                owner_engine=None,
                ledger_rows=ledger_rows,
            )
        except Exception:  # noqa: BLE001 — advisory path never fails closed
            resolution = None
        cost = None
        complete = False
        basis = None
        eng = resolution["engine"] if resolution else None
        uncertainty = UNCERTAINTY_HIGH
        if resolution and resolution.get("winning_rule") == "qualified-ledger":
            winner = (resolution.get("evidence") or {}).get("ledger_winner") or {}
            cost = winner.get("cost_per_merged_pr_usd")
            complete = _finite(cost)
            basis = winner.get("cost_basis")
            uncertainty = UNCERTAINTY_LOW if complete else UNCERTAINTY_MEDIUM
        return _route_entry(
            route=route, kind=KIND_COUNTERFACTUAL,
            uncertainty_tier=uncertainty,
            cost_usd=float(cost) if _finite(cost) else None,
            cost_evidence={"complete": complete, "basis": basis,
                           "engine": eng},
            owner_attention_minutes=round(max(observed_attention * 0.9, 4.0), 4),
            latency_minutes=_scale_latency(observed_latency, 1.0),
            reversibility=_REVERSIBILITY_HARD,
            accepted_value=None,
            source="counterfactual-policy-or-ledger",
        )

    cost = row.get("cost_per_merged_pr_usd")
    complete = (row.get("cost_evidence") or {}).get("complete") is True and _finite(cost)
    merged_rate = row.get("merged_rate")
    # Counterfactual accepted value uses the historical merged rate only when
    # the cell meets the sample threshold; otherwise leave unknown.
    cf_value = float(merged_rate) if complete and _finite(merged_rate) else None
    return _route_entry(
        route=route, kind=KIND_COUNTERFACTUAL,
        uncertainty_tier=uncertainty,
        cost_usd=float(cost) if complete else None,
        cost_evidence={
            "complete": complete,
            "basis": (row.get("cost_evidence") or {}).get("basis"),
            "engine": row.get("engine"),
            "sample_merged": (row.get("sample_counts") or {}).get("merged"),
        },
        owner_attention_minutes=round(max(observed_attention * 0.9, 4.0), 4),
        latency_minutes=_scale_latency(observed_latency, 1.0),
        reversibility=_REVERSIBILITY_HARD,
        accepted_value=cf_value,
        source="counterfactual-qualified-ledger",
    )


def _preferred_engines_for_route(route: str) -> tuple[str, ...]:
    if route == ROUTE_CHEAPER_EXECUTOR:
        return ("kimi", "grok", "muse", "hermes", "opencode")
    if route == ROUTE_FRONTIER_PLANNER:
        return ("claude", "codex")
    return ()


def _best_ledger_row(
    ledger_rows: Sequence[Mapping],
    *,
    mission_class: str,
    preferred_engines: Sequence[str],
    eligible_engines: Sequence[str],
) -> tuple[dict | None, str]:
    """Pick the best qualified ledger cell for a route estimate.

    Applies the same merged-sample threshold as resolve_routing's
    qualified-ledger path. Returns (row, uncertainty_tier).
    """
    eligible = set(eligible_engines) if eligible_engines else None
    candidates: list[tuple[float, float, float, dict]] = []
    near: list[dict] = []
    for row in ledger_rows:
        if row.get("mission_class") != mission_class:
            continue
        engine = str(row.get("engine") or "")
        if preferred_engines and engine not in preferred_engines:
            continue
        if eligible is not None and engine not in eligible:
            continue
        counts = row.get("sample_counts") or {}
        merged = counts.get("merged")
        rate = row.get("merged_rate")
        cost = row.get("cost_per_merged_pr_usd")
        complete = (row.get("cost_evidence") or {}).get("complete") is True
        if not isinstance(merged, int) or isinstance(merged, bool):
            continue
        if merged < LEDGER_MERGED_THRESHOLD:
            near.append(dict(row))
            continue
        if not complete or not _finite(rate) or not _finite(cost) or float(cost) <= 0:
            near.append(dict(row))
            continue
        efficiency = float(rate) / float(cost)
        candidates.append((efficiency, float(rate), -float(cost), dict(row)))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][3], UNCERTAINTY_LOW
    if near:
        return near[0], UNCERTAINTY_HIGH
    return None, UNCERTAINTY_UNKNOWN


def _owner_directive_divergence(
    *,
    case: Mapping,
    mission_id: str,
    mission_class: str,
    engine: str,
    rationale: Mapping,
    mix: Mapping,
    ledger_rows: Sequence[Mapping],
    policy: Mapping,
    eligible_engines: Sequence[str],
    planning_engine: str,
    accepted: bool,
    cost_usd: float | None,
    cost_evidence: Mapping,
    state: str,
    overall: str,
) -> dict | None:
    """Detect owner-directive route vs class/engine ledger recommendation."""
    winning_rule = str(rationale.get("winning_rule") or "")
    controlling = ""
    authority = rationale.get("executor_authority")
    if isinstance(authority, Mapping):
        controlling = str(authority.get("controlling") or "")
    execution_mode = str(mix.get("execution_mode") or "")
    is_owner = (
        winning_rule == "owner-directive"
        or controlling == "owner-directive"
        or execution_mode == "explicit"
        or bool(case.get("owner_directive"))
    )
    if not is_owner:
        return None

    try:
        ledger_resolution = resolve_routing(
            mission_class=mission_class,
            policy=policy,
            eligible_engines=eligible_engines or [engine, planning_engine],
            planning_engine=planning_engine,
            owner_engine=None,
            ledger_rows=ledger_rows,
        )
    except Exception as exc:  # noqa: BLE001 — report inability, do not crash
        return {
            "mission_id": mission_id,
            "owner_engine": engine,
            "ledger_recommended_engine": None,
            "ledger_winning_rule": None,
            "diverged": None,
            "error": str(exc),
            "outcome_delta": None,
        }

    recommended = str(ledger_resolution.get("engine") or "")
    diverged = recommended != engine
    if not diverged:
        return {
            "mission_id": mission_id,
            "owner_engine": engine,
            "ledger_recommended_engine": recommended,
            "ledger_winning_rule": ledger_resolution.get("winning_rule"),
            "diverged": False,
            "outcome_delta": {
                "observed_outcome": overall or state,
                "accepted": accepted,
                "note": "owner-directive matched ledger recommendation",
            },
        }

    ledger_cost = None
    ledger_basis = None
    winner = (ledger_resolution.get("evidence") or {}).get("ledger_winner")
    if isinstance(winner, Mapping):
        ledger_cost = winner.get("cost_per_merged_pr_usd")
        ledger_basis = winner.get("cost_basis")
    if ledger_cost is None:
        for row in ledger_rows:
            if (row.get("mission_class") == mission_class
                    and row.get("engine") == recommended):
                if (row.get("cost_evidence") or {}).get("complete"):
                    ledger_cost = row.get("cost_per_merged_pr_usd")
                    ledger_basis = (row.get("cost_evidence") or {}).get("basis")
                break

    cost_delta = None
    if _finite(cost_usd) and _finite(ledger_cost):
        cost_delta = round(float(cost_usd) - float(ledger_cost), 6)

    return {
        "mission_id": mission_id,
        "owner_engine": engine,
        "ledger_recommended_engine": recommended,
        "ledger_winning_rule": ledger_resolution.get("winning_rule"),
        "diverged": True,
        "outcome_delta": {
            "observed_outcome": overall or state,
            "accepted": accepted,
            "observed_cost_usd": cost_usd,
            "observed_cost_complete": bool(cost_evidence.get("complete")),
            "ledger_cost_per_merged_pr_usd": (
                float(ledger_cost) if _finite(ledger_cost) else None),
            "ledger_cost_basis": ledger_basis,
            "cost_delta_usd": cost_delta,
            "interpretation": (
                "owner directed engine "
                f"{engine!r}; class/engine ledger alone would have chosen "
                f"{recommended!r}"
            ),
        },
    }


def _accepted_outcome_ratios(missions: Sequence[Mapping]) -> dict:
    """Aggregate value/owner-minute and value/dollar from observed settlements.

    Ratios are emitted only when the accepted (merged) sample meets the same
    threshold discipline as routing_ledger's qualified-ledger path, and only
    over cost-complete observations for the per-dollar figure.
    """
    accepted = [m for m in missions if m.get("accepted_outcome")]
    accepted_n = len(accepted)
    attention_total = 0.0
    attention_n = 0
    cost_total = 0.0
    cost_n = 0
    for mission in accepted:
        minutes = mission.get("owner_attention_minutes")
        if _finite(minutes) and float(minutes) > 0:
            attention_total += float(minutes)
            attention_n += 1
        cost_ev = mission.get("cost_evidence") or {}
        cost = mission.get("cost_usd")
        if cost_ev.get("complete") is True and _finite(cost) and float(cost) > 0:
            cost_total += float(cost)
            cost_n += 1

    qualified = accepted_n >= LEDGER_MERGED_THRESHOLD
    per_min = None
    per_dollar = None
    if qualified and attention_total > 0:
        per_min = round(accepted_n / attention_total, 6)
    if qualified and cost_total > 0 and cost_n == accepted_n:
        per_dollar = round(accepted_n / cost_total, 6)

    return {
        "qualified": qualified,
        "sample_threshold_merged": LEDGER_MERGED_THRESHOLD,
        "accepted_count": accepted_n,
        "attention_minutes_total": round(attention_total, 4) if attention_n else 0.0,
        "cost_complete_accepted_count": cost_n,
        "cost_usd_total": round(cost_total, 6) if cost_n else None,
        "per_owner_minute": per_min,
        "per_dollar": per_dollar,
        "basis": (
            "observed-settlement"
            if qualified else "below-merged-threshold"
        ),
    }


def _latency_minutes(bundle: MissionBundle, *, state: str) -> float | None:
    start = _parse_ts(bundle.mission.created_at)
    if start is None:
        return None
    end_ts = None
    for run in reversed(bundle.runs):
        for event in reversed(run.events):
            if event.payload.get("kind") in {
                "run.finished", "run.completed", "run.failed",
            }:
                end_ts = _parse_ts(event.created_at)
                if end_ts is not None:
                    break
        if end_ts is not None:
            break
        end_ts = _parse_ts(run.run.created_at)
    if end_ts is None and state in {
        "MERGED", "FAILED", "CANCELLED", "ALREADY_SATISFIED",
    }:
        # Terminal without run-finish events: use last receipt if any.
        if bundle.receipts:
            end_ts = _parse_ts(bundle.receipts[-1].created_at)
    if end_ts is None:
        return None
    delta = (end_ts - start).total_seconds() / 60.0
    return round(delta, 4) if delta >= 0 else None


def _reversibility_for(*, state: str, overall: str, has_runs: bool) -> str:
    if overall == "merged" or state == "MERGED":
        return _REVERSIBILITY_HARD
    if not has_runs or overall in {"stopped", "failed"} or state in {
        "CANCELLED", "FAILED",
    }:
        return _REVERSIBILITY_EASY
    return _REVERSIBILITY_MODERATE


def _scale_latency(value: float | None, factor: float) -> float | None:
    if not _finite(value):
        return None
    return round(max(float(value) * factor, 0.0), 4)


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _finite(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))
