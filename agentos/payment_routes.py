"""Read-only payment routes, distinct from API-equivalent usage pricing.

Routes follow docs/COST_MODEL.md, not rate-card engine defaults. A price
describes token value, not subscription headroom or a cap on the next run.
"""

from __future__ import annotations

import math

from .errors import ServiceError
from .mission import mission_engine_mix, mission_routing_view
from .routing_ledger import load_rate_card, project_run_cost
from .usage import _ENGINE_PROVIDER


_ENGINE_ROUTES = {
    "codex": "provider_allowance",
    "claude": "provider_allowance",
    "kimi": "provider_allowance",
    "grok": "api_charges",
    "muse": "api_charges",
    "opencode": "unknown",
}


# Routes that may charge per use, or whose cost is unknown. Moving work onto
# one of these needs the owner's consent; a provider allowance does not.
_CONSENT_REASONS = {
    "api_charges": "billed per use through API charges",
    "agentos_charges": "billed per use through Agent OS charges",
    "unknown": "payment route unknown, so its cost is unknown",
}


def engine_route(engine: str | None) -> dict:
    """Classify the host's payment path without inferring its account state."""
    return {"kind": _ENGINE_ROUTES.get(engine, "unknown")}


def limit_recovery(engine: str, capability: dict | None, remediation: str | None) -> dict:
    """Describe recovery for the blocked engine without changing routing."""
    capability = capability or {}
    cooldown_until = (capability.get("quota") or {}).get("cooldown_until")
    actions = []
    if capability.get("state") == "cooldown" and cooldown_until is not None:
        actions.append({"kind": "wait", "cooldown_until": cooldown_until})
    if remediation:
        actions.append({"kind": "reconnect", "label": remediation})
    return {
        "engine": engine, "provider": _ENGINE_PROVIDER.get(engine),
        "route": engine_route(engine), "actions": actions,
    }


def route_needs_consent(engine: str | None) -> bool:
    """Whether moving work onto ``engine`` needs the owner's consent."""
    return engine_route(engine)["kind"] in _CONSENT_REASONS


def split_by_consent(engines) -> tuple[list[str], list[dict]]:
    """Ready engines, in order, split into allowed ids and withheld entries.

    A withheld entry names the engine, its route kind, and why it is left out.
    """
    allowed, withheld = [], []
    for engine in engines:
        kind = engine_route(engine)["kind"]
        if kind in _CONSENT_REASONS:
            withheld.append({"engine": engine, "route": kind,
                             "reason": _CONSENT_REASONS[kind]})
        else:
            allowed.append(engine)
    return allowed, withheld


# The one reroute answer that may move work onto a route needing consent. An
# ordinary or automatic ``reroute`` never can, and a configured policy limit
# alone grants nothing: the owner names engine, route and spending limit.
PAID_SWITCH_CHOICE = "reroute_paid"
PAID_SWITCH_POLICY = "routing.paid_route_switch_limit_usd"
_CONSENT_FIELDS = frozenset({"engine", "route", "limit_usd"})
_CONSENT_BINDINGS = frozenset({"decision_id", "reroute_episode"})


def _finite_positive(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def paid_switch_limit(value) -> float:
    """A policy limit usable for a paid switch; anything else is zero, which refuses."""
    return float(value) if _finite_positive(value) else 0.0


def reroute_offer(allowed, withheld, *, paid: bool) -> tuple[str | None, dict | None]:
    """The engine to offer, with its paid terms when only a consent route is ready.

    An engine on a provider allowance always wins; a paid or unknown-cost one
    is offered, never selected, and only when ``paid`` permits asking.
    """
    if allowed or not paid or not withheld:
        return (allowed[0] if allowed else None), None
    return withheld[0]["engine"], dict(withheld[0])


def paid_offer_card(offered: str, blocked_engine: str, terms: dict, limit: float,
                    keep_waiting_effect: str) -> dict:
    """The Decision fields that turn a re-route offer into a consent request."""
    return {
        "paid_switch": {**terms, "policy_limit_usd": limit},
        "title": f"Re-route this Build to {offered} at a cost?",
        "question": (f"Keep waiting for {blocked_engine}, or consent to re-route the "
                     f"unchanged work to {offered}, which is {terms['reason']}?"),
        "options": [PAID_SWITCH_CHOICE, "keep_waiting"],
        "option_labels": {PAID_SWITCH_CHOICE: f"Consent to re-route to {offered}",
                          "keep_waiting": "Keep waiting"},
        "option_effects": {
            PAID_SWITCH_CHOICE: (
                f"With consent naming {offered}, the {terms['route']} route and a "
                f"spending limit up to ${limit:.2f}, creates a fresh approved successor; "
                "repository, base, scope, limits, checks, and role stay unchanged."),
            "keep_waiting": keep_waiting_effect,
        },
    }


def _consent_names(consent, *, engine, route, episode, decision_id) -> None:
    if not isinstance(consent, dict) or not _CONSENT_FIELDS <= set(consent):
        raise ServiceError("engine_reroute.consent_required")
    if not set(consent) <= _CONSENT_FIELDS | _CONSENT_BINDINGS:
        raise ServiceError("engine_reroute.consent_invalid")
    named = {"decision_id": decision_id, "reroute_episode": episode, **consent}
    if (named["engine"], named["route"], named["reroute_episode"], named["decision_id"]) != (
            engine, route, episode, decision_id):
        raise ServiceError("engine_reroute.consent_mismatch", {"engine": engine, "route": route})


def paid_switch_consent(consent, *, engine: str, route: str, policy_limit,
                        episode: str, decision_id: str) -> dict:
    """The owner's consent bound to one offer, refused with a ServiceError.

    The limit must be finite, positive and no greater than the current policy
    limit; a zero policy limit refuses every paid switch.
    """
    if not _finite_positive(policy_limit):
        raise ServiceError("engine_reroute.paid_switch_disabled")
    if route not in _CONSENT_REASONS:
        raise ServiceError("engine_reroute.consent_unsupported", route)
    _consent_names(consent, engine=engine, route=route, episode=episode, decision_id=decision_id)
    limit = consent["limit_usd"]
    if not _finite_positive(limit):
        raise ServiceError("engine_reroute.consent_limit_invalid")
    if limit > policy_limit:
        raise ServiceError("engine_reroute.consent_limit_exceeds_policy",
                           {"consented": limit, "policy": policy_limit})
    return {"decision_id": decision_id, "reroute_episode": episode,
            "engine": engine, "route": route, "limit_usd": float(limit)}


def _without_consent(terms, choice: str, consent) -> None:
    if terms and choice == "reroute":
        raise ServiceError("engine_reroute.consent_required", choice)
    if choice not in ("reroute", "keep_waiting"):
        raise ServiceError("engine_reroute.choice_invalid", choice)
    if consent is not None:
        raise ServiceError("engine_reroute.consent_unexpected", choice)


def reroute_answer_consent(decision_id: str, offer: dict, choice: str, approver: str,
                           consent, *, episode: str, policy_limit) -> dict | None:
    """The consent a re-route Answer records, refused before anything is written.

    Keep waiting and an ordinary re-route carry none, and neither may answer
    a paid offer. Only the owner's explicit consent choice can, never Agent OS.
    """
    terms = offer.get("paid_switch")
    if choice != PAID_SWITCH_CHOICE or not terms:
        _without_consent(terms, choice, consent)
        return None
    if approver == "agentos":
        raise ServiceError("engine_reroute.consent_owner_required")
    engine = str(offer.get("offered_engine") or "")
    route = engine_route(engine)["kind"]
    if route != terms.get("route"):
        raise ServiceError("engine_reroute.paid_switch_route_changed",
                           {"offered": terms.get("route"), "current": route})
    return paid_switch_consent(consent, engine=engine, route=route, policy_limit=policy_limit,
                               episode=episode, decision_id=decision_id)


def admit_paid_switch(consent: dict, policy_limit) -> None:
    """Recheck recorded consent against the route and policy now in force."""
    route = engine_route(consent["engine"])["kind"]
    if route != consent["route"]:
        raise ServiceError("engine_reroute.paid_switch_route_changed",
                           {"consented": consent["route"], "current": route})
    if paid_switch_limit(policy_limit) < consent["limit_usd"]:
        raise ServiceError("engine_reroute.paid_switch_limit_reduced",
                           {"consented": consent["limit_usd"], "policy": paid_switch_limit(policy_limit)})


def _amount(value, status: str, basis: str) -> dict:
    return {"amount_usd": value, "status": status, "basis": basis}


def _slot(engine, model, card) -> dict:
    # An absent pin must not acquire the rate card's engine default. Use a
    # fixed token unit so this remains a price estimate, never a run forecast.
    price = None
    if model:
        projection = project_run_cost(
            {"effective_model": model, "tokens": 1_000_000}, engine=engine,
            recorded_at=card["versions"][-1]["effective_from"],
            rate_card=card, force_imputed=True)
        price = projection["cost_usd"]
    return {
        "engine": engine, "provider": _ENGINE_PROVIDER.get(engine),
        "model": model, "route": engine_route(engine),
        "rate_card": _amount(price, "estimate" if price is not None else "unknown",
                             "api_equivalent_per_million_tokens"),
    }


def _observed_cost(usage) -> dict:
    usage = usage or {}
    cost = usage.get("observed_cost_usd")
    known = (usage.get("complete") is True
             and isinstance(cost, (int, float)) and not isinstance(cost, bool)
             and math.isfinite(cost) and cost >= 0)
    return _amount(cost if known else None, "monitor" if known else "unknown",
                   "mission_usage")


def card_payment_view(payload: dict, cost_so_far: dict | None = None) -> dict | None:
    """The view for one approval card, or None when it cannot be computed.

    A rate-card read or cost projection that fails must not take the whole
    Decisions list down with it (review of PR 1304, 2026-10-28).
    """
    try:
        return mission_payment_view(payload, cost_so_far)
    except Exception:
        return None


def mission_payment_view(payload: dict, cost_so_far: dict | None = None, *,
                         rate_card: dict | None = None) -> dict:
    """Project recorded slots and usage without changing Mission authority.

    Planning/review pins are not recorded by the current Mission schema.
    Legacy unrecorded engines and automatic reviewer order stay unknown.
    Injecting a rate card makes the projection entirely input-driven.
    """
    mix = mission_engine_mix(payload)
    routing = mission_routing_view(payload)
    card = rate_card if rate_card is not None else load_rate_card()
    slots = {
        name: _slot(mix[name], (payload.get("model") or routing.get("model"))
                    if name == "execution" else None, card)
        for name in ("planning", "execution", "review")
    }
    execution_route = slots["execution"]["route"]
    return {
        "schema": "payment-routes.v1",
        "slots": slots,
        "auxiliary": [name for name, slot in slots.items()
                      if slot["route"] != execution_route],
        "agentos_charges": {
            "kind": "agentos_charges", **_amount(0, "hard_cap", "self_hosted")},
        "infrastructure": {
            "kind": "infrastructure", **_amount(None, "unknown", "host_costs")},
        "cost_so_far": _observed_cost(cost_so_far),
    }
