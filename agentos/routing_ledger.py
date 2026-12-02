"""Deterministic mission classes and the advisory routing outcome ledger.

Classification version 2 deliberately consumes structured Mission fields,
never goal/outcome/why prose.  The read-side ledger is rebuilt from graph
artifacts on every request; it is neither routing policy nor mutable state.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
import statistics
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Sequence

from .bundles import (
    MissionBundle, RunBundle, all_receipts_by_run, approval_decision,
    collect_mission_bundle, is_binding_review, verification_evidence,
)
from .engine_health import ENGINE_IDS
from .graph import GraphError
from .workflow_profiles import WORKFLOW_MODES, guarded as guarded_mode

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph

CLASSIFIER_VERSION = 2
#: Research lives under corpus/research/ since 2026-09-11. The legacy
#: docs/research/ prefix stays accepted because classification_of() re-infers
#: immutable historical Mission payloads whose writable_paths still name it;
#: dropping it would migrate their recorded outcomes into unrelated cells.
RESEARCH_PATH_PREFIXES = ("corpus/research/", "docs/research/")
MISSION_CLASSES = (
    "service-core", "enforcement-core", "product-surface",
    "analytics-read-side", "hardest-design", "research", "docs-sweep",
    "ui-proofed", "adapter", "graph-module", "test-infra", "bounded-fix",
)

# Highest precedence first.  This order is public and versioned: changing it
# or a predicate is a classifier-version change.
PRECEDENCE = (
    "ui-proofed", "hardest-design", "research", "docs-sweep", "adapter",
    "graph-module", "test-infra", "bounded-fix", "enforcement-core",
    "product-surface", "analytics-read-side", "service-core",
)

ENFORCEMENT_CORE_PATHS = frozenset({
    "agentos/admission.py",
    "agentos/bundles.py",
    "agentos/deploy.py",
    "agentos/invariants.py",
    "agentos/manifest.py",
    "agentos/mission.py",
    "agentos/overseer.py",
    "agentos/policy.py",
    "agentos/principals.py",
    "agentos/repositories.py",
    "agentos/routing.py",
    "agentos/routing_ledger.py",
    "agentos/routing_policy.json",
    "agentos/server.py",
    "agentos/service.py",
    "agentos/transitions.py",
    "agentos/verification_preflight.py",
    "agentos/workflow.py",
})
ANALYTICS_READ_SIDE_PATHS = frozenset({
    "agentos/architecture_half_life.py",
    "agentos/cooccurrence.py",
    "agentos/delegation_frontier.py",
    "agentos/graph_projection.py",
    "agentos/plan_lift.py",
    "agentos/report_graph.py",
    "agentos/scoreboard.py",
})

ROUTING_POLICY_PATH = Path(__file__).with_name("routing_policy.json")
RATE_CARD_PATH = Path(__file__).with_name("rate_card.json")
EXECUTION_EFFORTS = ("low", "medium", "high")
UNSUPPORTED_EFFORT_ENGINES = frozenset(ENGINE_IDS) - {"codex", "claude"}
LEDGER_MERGED_THRESHOLD = 5
VERIFIED_CHEAP_SAVINGS_SLICE = 0.25
VERIFIED_CHEAP_SCORE_THRESHOLD = 0.7
VERIFIED_CHEAP_MIN_SCORES = LEDGER_MERGED_THRESHOLD
#: The engines the proportional allocation rotates among. The name is
#: historical: muse is metered (contributor tier) but joins the rotation by
#: owner ruling 2026-10-12, at its engine.slots weight.
SUBSCRIPTION_POOL = ("claude", "codex", "grok", "muse", "kimi")
#: Owner vendor order (2026-10-07): Anthropic, OpenAI, xAI, Meta, Moonshot.
#: Orders equal-weight allocation candidates; the class fallbacks in
#: routing_policy.json follow the same order.
VENDOR_PREFERENCE = ("claude", "codex", "grok", "muse", "kimi")
#: Requested-model defaults for new selections only.  Approval never fills an
#: omission, and recorded runs keep the provider identity they reported.
CLAUDE_DEFAULT_CODING_MODEL = "claude-opus-5-5"
CODEX_DEFAULT_MODEL = "gpt-6.1-sol"
GROK_DEFAULT_MODEL = "grok-4.7"


class RoutingPolicyError(ValueError):
    pass


class RateCardError(ValueError):
    pass


def resolve_execution_model(engine: str, model: object, *, owner: bool = False,
                            allow_default: bool = True) -> str | None:
    """Validate requested configuration, never provider identity or availability.

    Claude coding uses explicit, versioned Opus/Fable CLI IDs. The Opus,
    Codex, and Grok defaults fill new selections only; approval must not fill
    omissions, and an explicit pin (including an older one) is returned
    unchanged. A missing Codex model stays missing when defaulting is off.
    """
    if owner:
        if (not isinstance(model, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", model)):
            raise RoutingPolicyError("routing.owner_model_invalid")
        if engine not in {"codex", "claude"}:
            raise RoutingPolicyError("routing.owner_model_requires_explicit_codex_or_claude")
        if engine == "codex" and "claude" in model.lower():
            raise RoutingPolicyError("routing.owner_model_incompatible")
    if engine == "claude":
        if model is None and allow_default:
            model = CLAUDE_DEFAULT_CODING_MODEL
        if (not isinstance(model, str) or not re.fullmatch(
                r"claude-(?:opus|fable)-[1-9][0-9]*(?:[.-][0-9]+)*", model)):
            raise RoutingPolicyError("routing.claude_coding_model_required:explicit Opus or Fable model ID")
    elif engine == "codex" and model is None and allow_default:
        model = CODEX_DEFAULT_MODEL
    elif engine == "grok" and model is None and allow_default:
        model = GROK_DEFAULT_MODEL
    return model


def routing_qualification_rejection(row: Mapping) -> str | None:
    """Return the common reason a routing-ledger cell cannot qualify."""
    counts = row.get("sample_counts") or {}
    merged = counts.get("merged")
    if (not isinstance(merged, int) or isinstance(merged, bool)
            or merged < LEDGER_MERGED_THRESHOLD):
        return "below-merged-threshold"
    rate = row.get("merged_rate")
    if not _finite_number(rate) or not 0 <= float(rate) <= 1:
        return "merged-rate-unusable"
    if not (row.get("cost_evidence") or {}).get("usage_measured"):
        return "usage-unmeasured"
    return None


def load_rate_card(path: Path | None = None) -> dict:
    source = path or RATE_CARD_PATH
    try:
        card = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RateCardError(f"rate_card.unreadable:{exc}") from exc
    validate_rate_card(card)
    return card


def validate_rate_card(card: object) -> None:
    if not isinstance(card, dict) or card.get("schema_version") != 1:
        raise RateCardError("rate_card.schema_version")
    blend = card.get("aggregate_token_blend")
    if (not isinstance(blend, dict) or blend.get("input") != 1 or
            blend.get("output") != 3):
        raise RateCardError("rate_card.aggregate_token_blend")
    versions = card.get("versions")
    if not isinstance(versions, list) or not versions:
        raise RateCardError("rate_card.versions")
    seen = set()
    previous = None
    for entry in versions:
        if not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
            raise RateCardError("rate_card.version")
        effective = _date_key(entry.get("effective_from"))
        if effective is None or (previous is not None and effective <= previous):
            raise RateCardError("rate_card.effective_from")
        previous = effective
        if entry["version"] in seen:
            raise RateCardError("rate_card.duplicate_version")
        seen.add(entry["version"])
        defaults, models = entry.get("engine_defaults"), entry.get("models")
        unpriced_models = entry.get("unpriced_models", {})
        if (not isinstance(defaults, dict) or not isinstance(models, dict)
                or not isinstance(unpriced_models, dict)):
            raise RateCardError("rate_card.mappings")
        if set(models) & set(unpriced_models):
            raise RateCardError("rate_card.model_price_conflict")
        for model, price in models.items():
            if not isinstance(model, str) or not model or not isinstance(price, dict):
                raise RateCardError("rate_card.model_price")
            if not isinstance(price.get("source"), str) or not price["source"]:
                raise RateCardError("rate_card.source")
            for field in ("input_per_million_usd", "output_per_million_usd"):
                if not _finite_number(price.get(field)) or float(price[field]) <= 0:
                    raise RateCardError(f"rate_card.{field}")
            basis = price.get("pricing_basis")
            if basis not in ("published", "estimated"):
                raise RateCardError("rate_card.pricing_basis")
            if basis == "estimated":
                if (not isinstance(price.get("source_url"), str)
                        or not price["source_url"]):
                    raise RateCardError("rate_card.estimate_source_url")
                if (not isinstance(price.get("estimate_basis"), str)
                        or not price["estimate_basis"]):
                    raise RateCardError("rate_card.estimate_basis")
                if _date_key(price.get("checked_at")) is None:
                    raise RateCardError("rate_card.estimate_checked_at")
        for engine, model in defaults.items():
            if not isinstance(engine, str) or not isinstance(model, str):
                raise RateCardError("rate_card.default_model")
            unpriced = unpriced_models.get(model)
            if model not in models and not isinstance(unpriced, dict):
                raise RateCardError("rate_card.default_model")
            if unpriced is not None:
                if (not isinstance(unpriced.get("reason"), str)
                        or not unpriced["reason"]
                        or not isinstance(unpriced.get("source"), str)
                        or not unpriced["source"]):
                    raise RateCardError("rate_card.unpriced_model")


def _date_key(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def usage_recorded_at(payload: Mapping, created_at: str) -> str:
    """Return the canonical usage time, falling back to graph creation time."""
    payload_time = payload.get("at", payload.get("timestamp"))
    return payload_time if _date_key(payload_time) is not None else created_at


def project_run_cost(payload: Mapping, *, engine: str, recorded_at: str,
                     rate_card: Mapping | None = None,
                     force_imputed: bool = False) -> dict:
    """Project immutable usage evidence into comparable API-equivalent cost.

    The recorded ``effective_model`` (the model a run actually launched
    with) is selected before the engine default; the default applies only
    when no recorded model is present. A recorded model unknown to the rate
    card stays unpriced rather than silently falling back to the default.
    A recorded id without a provider prefix prices from the single card key
    whose part after the first ``/`` equals it; none or several stay unpriced.
    The reported ``model`` is always the recorded id.

    ``force_imputed`` skips the reported-cost shortcut and always projects
    from token evidence instead, so a candidate that does have real reported
    cost can still be compared against imputed-only candidates on one shared
    basis. It never changes ``reported_cost_usd`` bookkeeping.
    """
    card = dict(rate_card) if rate_card is not None else load_rate_card()
    validate_rate_card(card)
    when = _date_key(recorded_at)
    applicable = [entry for entry in card["versions"]
                  if when is not None and _date_key(entry["effective_from"]) <= when]
    version = applicable[-1] if applicable else None
    effective_model = payload.get("effective_model")
    if isinstance(effective_model, str) and effective_model:
        model, selection_basis = effective_model, "recorded_effective_model"
    else:
        model = version["engine_defaults"].get(engine) if version else None
        selection_basis = "engine_default"
    price = version["models"].get(model) if version and model else None
    if price is None and version and model and "/" not in model:
        # Adapters record the provider's bare id (``claude-opus-5-5``); price it
        # from the one ``provider/<id>`` key it names, never from a guess.
        matches = [key for key in version["models"]
                   if key.partition("/")[2] == model]
        if len(matches) == 1:
            price = version["models"][matches[0]]
    reported = payload.get("cost_usd")
    base = {"cost_usd": None, "reported_cost_usd": (float(reported)
            if _finite_number(reported) else None), "imputed_cost_usd": None,
            "basis": None, "rate_card_version": version.get("version") if version else None,
            "model": model, "model_selection_basis": selection_basis,
            "price_basis": price.get("pricing_basis") if price else None,
            "blend_ratio": None}
    if not force_imputed and _finite_number(reported) and float(reported) > 0:
        return {**base, "cost_usd": float(reported), "basis": "reported"}
    if not price:
        return base
    input_tokens, output_tokens = payload.get("input_tokens"), payload.get("output_tokens")
    if (_nonnegative_int(input_tokens) and _nonnegative_int(output_tokens)
            and input_tokens + output_tokens > 0):
        value = (input_tokens * price["input_per_million_usd"] +
                 output_tokens * price["output_per_million_usd"]) / 1_000_000
        return {**base, "cost_usd": value, "imputed_cost_usd": value,
                "basis": "imputed_split"}
    tokens = payload.get("tokens")
    if not _positive_int(tokens):
        return base
    blend = card["aggregate_token_blend"]
    denominator = blend["input"] + blend["output"]
    blended_rate = ((blend["input"] * price["input_per_million_usd"] +
                     blend["output"] * price["output_per_million_usd"]) / denominator)
    value = tokens * blended_rate / 1_000_000
    return {**base, "cost_usd": value, "imputed_cost_usd": value,
            "basis": "imputed_blended", "blend_ratio": "1:3",
            "blended_rate_per_million_usd": blended_rate}


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _run_token_count(payload: Mapping) -> int | None:
    """Usable token evidence for one run, mirroring ``project_run_cost``'s
    own imputation eligibility so "has token evidence" means "could be
    imputed given a price"."""
    input_tokens, output_tokens = payload.get("input_tokens"), payload.get("output_tokens")
    if (_nonnegative_int(input_tokens) and _nonnegative_int(output_tokens)
            and input_tokens + output_tokens > 0):
        return input_tokens + output_tokens
    tokens = payload.get("tokens")
    return tokens if _positive_int(tokens) else None


def load_routing_policy(path: Path | None = None) -> dict:
    """Load and strictly validate the checked-in M2 routing policy."""
    source = path or ROUTING_POLICY_PATH
    try:
        policy = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RoutingPolicyError(f"routing_policy.unreadable:{exc}") from exc
    validate_routing_policy(policy)
    return policy


def validate_routing_policy(policy: object) -> None:
    if not isinstance(policy, dict) or not isinstance(policy.get("version"), int):
        raise RoutingPolicyError("routing_policy.version")
    classes = policy.get("classes")
    if not isinstance(classes, dict):
        raise RoutingPolicyError("routing_policy.classes")
    missing = sorted(set(MISSION_CLASSES) - set(classes))
    if missing:
        raise RoutingPolicyError(f"routing_policy.missing_classes:{','.join(missing)}")
    extra = sorted(set(classes) - set(MISSION_CLASSES))
    if extra:
        raise RoutingPolicyError(f"routing_policy.extra_classes:{','.join(extra)}")
    for name, entry in classes.items():
        _validate_policy_entry(name, entry)
    from .routing import CapabilityTierError, validate_capability_tiers
    try:
        validate_capability_tiers(policy.get("capability_tiers"))
    except CapabilityTierError as exc:
        raise RoutingPolicyError(str(exc)) from exc


def _validate_policy_entry(name: str, entry: object) -> None:
    if not isinstance(entry, dict):
        raise RoutingPolicyError(f"routing_policy.class:{name}")
    engine = entry.get("engine")
    if not isinstance(engine, str) or not engine:
        raise RoutingPolicyError(f"routing_policy.engine:{name}")
    model = entry.get("model")
    if model is not None and (not isinstance(model, str) or not model):
        raise RoutingPolicyError(f"routing_policy.model:{name}")
    if entry.get("effort") not in EXECUTION_EFFORTS:
        raise RoutingPolicyError(f"routing_policy.effort:{name}")
    fallback = entry.get("fallback")
    if fallback is not None:
        if not isinstance(fallback, dict) or set(fallback) != {"engine", "model"}:
            raise RoutingPolicyError(f"routing_policy.fallback:{name}")
        if not isinstance(fallback.get("engine"), str) or not fallback["engine"]:
            raise RoutingPolicyError(f"routing_policy.fallback_engine:{name}")
        if fallback.get("model") is not None and not isinstance(fallback["model"], str):
            raise RoutingPolicyError(f"routing_policy.fallback_model:{name}")
class EngineChoices(set):
    """The engines planning may route to, and why each other configured one may not."""

    def __init__(self, names, rejections):
        super().__init__(names)
        self.rejections = dict(rejections)


def resolve_routing(*, mission_class: str, policy: Mapping,
                    eligible_engines: Sequence[str], planning_engine: str,
                    owner_engine: str | None = None,
                    owner_model: str | None = None,
                    ledger_rows: Sequence[Mapping] = (),
                    score_rows: Sequence[Mapping] = (),
                    selection_key: object | None = None,
                    engine_slots: Mapping[str, int] | None = None,
                    explicit_reviewer: str | None = None,
                    risk_tier: str | None = None,
                    predecessor_context: Mapping | None = None,
                    rejected_engines: Mapping[str, str] | None = None) -> dict:
    """Resolve M3 execution deterministically; all inputs are digest evidence.

    ``rejected_engines`` names configured engines planning left out (no
    healthy host, cooldown, ...) with the reason; each lands in
    ``evidence.rejections`` so the decision says why it did not pick them.

    An internal composition step for ``agentos.routing.compose_routing_decision``
    / ``build_routing_decision`` (the authoritative Mission routing writer),
    not an independent Mission-payload writer itself.

    Ledger-qualified candidates within a mission class are ranked on one
    shared economics basis, picked class-wide by ``_ledger_ranking_basis``:
    reported cost when every qualified candidate has complete reported
    evidence, otherwise imputed cost when every qualified candidate can be
    fully imputed, otherwise tokens per merged PR. A candidate with no token
    evidence at all is rejected as ``usage-unmeasured`` rather than qualifying
    on an incomparable basis.

    Subscription-pool engines are selected by a score-proportional,
    slot-weighted allocation before the metered qualified-ledger cascade.
    ``routing.exploration_interval`` remains a policy-surface compatibility
    key but is intentionally no longer read by routing.
    """
    validate_routing_policy(policy)
    if owner_model is not None:
        owner_model = resolve_execution_model(owner_engine, owner_model, owner=True)
    eligible = sorted({str(value) for value in eligible_engines if str(value)})
    if explicit_reviewer:
        eligible = [engine for engine in eligible if engine != explicit_reviewer]
    entry = policy["classes"][mission_class]
    evidence = {"policy_version": policy["version"], "eligible_engines": eligible,
                "ledger_threshold_merged": LEDGER_MERGED_THRESHOLD,
                "rejections": [{"engine": engine, "reason": reason}
                               for engine, reason in sorted((rejected_engines or {}).items())
                               if engine not in eligible]}
    if owner_engine is not None:
        if owner_engine not in eligible:
            raise RoutingPolicyError(
                f"routing.owner_engine:{owner_engine}:engine-ineligible")
        evidence["owner_engine_eligible"] = True
        model = _model_for(entry, owner_engine)
        if owner_model is not None:
            model = owner_model
            evidence["owner_model"] = model
        return _resolved(owner_engine, model, entry["effort"],
                         "owner-directive", evidence, ledger_rows)

    # Escalation wraps the complete ordinary cascade instead of competing
    # with any one rule inside it.  That makes "one step closer" relative to
    # the route this exact request would otherwise receive (ledger,
    # exploration, class policy, or fallback), while the recursive call has
    # no predecessor signal and therefore cannot escalate again.
    predecessor = dict(predecessor_context or {})
    predecessor_mission_id = predecessor.get("mission_id")
    if (predecessor.get("failure") == "mission"
            and isinstance(predecessor_mission_id, str)
            and predecessor_mission_id
            and not predecessor.get("escalation_in_chain")):
        normal = resolve_routing(
            mission_class=mission_class, policy=policy,
            eligible_engines=eligible, planning_engine=planning_engine,
            ledger_rows=ledger_rows, score_rows=score_rows,
            selection_key=selection_key, engine_slots=engine_slots,
            explicit_reviewer=explicit_reviewer, risk_tier=risk_tier,
            rejected_engines=rejected_engines,
        )
        escalated = _one_step_escalation(
            normal, policy=policy, eligible_engines=eligible,
            predecessor_mission_id=predecessor_mission_id,
            policy_effort=entry["effort"],
        )
        if escalated is not None:
            return escalated

    allocation = _subscription_allocation(
        mission_class=mission_class, entry=entry, eligible=eligible,
        score_rows=score_rows, selection_key=selection_key,
        engine_slots=engine_slots)
    if allocation is not None:
        evidence["allocation"] = allocation
        winner = allocation["selected_engine"]
        return _resolved(winner, _model_for(entry, winner), entry["effort"],
                         "proportional-allocation", evidence, ledger_rows)

    # Pool engines never fall through to imputed-dollar selection. The
    # identityless branch preserves class-policy behavior for legacy advisory
    # callers that have no routed-record key, but never cost-ranks the pool.
    metered_eligible = [engine for engine in eligible
                        if engine not in SUBSCRIPTION_POOL]
    fallback_eligible = (eligible if selection_key is None
                         else metered_eligible)

    qualified = []
    for row in ledger_rows:
        if row.get("mission_class") != mission_class:
            continue
        engine = str(row.get("engine") or "")
        if engine not in metered_eligible:
            reason = "engine-ineligible"
        else:
            reason = routing_qualification_rejection(row)
        if reason:
            evidence["rejections"].append({"engine": engine, "reason": reason})
            continue
        merged = row["sample_counts"]["merged"]
        rate = row["merged_rate"]
        qualified.append((engine, float(rate), int(merged), row))
    if qualified:
        basis, price_field = _ledger_ranking_basis(qualified)
        ranked = []
        for engine, rate, merged, row in qualified:
            price = row.get(price_field)
            if not (_finite_number(price) and float(price) > 0):
                evidence["rejections"].append({"engine": engine, "reason": "usage-unmeasured"})
                continue
            price = float(price)
            ranked.append((engine, rate, price, rate / price, merged, row))
        if ranked:
            ranked.sort(key=lambda value: (-value[3], -value[1], value[2], value[0]))
            winner = ranked[0]
            evidence["ranking_basis"] = basis
            if risk_tier == "low":
                verified = _verified_cheap_candidate(
                    ranked, entry=entry, policy=policy, evidence=evidence)
                if verified is not None:
                    return _resolved(
                        verified["engine"], _model_for(entry, verified["engine"]),
                        entry["effort"], "verified-cheap", evidence, ledger_rows)
            evidence["ledger_winner"] = {
                "engine": winner[0], "merged": winner[4], "merged_rate": winner[1],
                "merged_rate_per_dollar": winner[3],
                "cost_per_merged_pr_usd": winner[2] if basis != "tokens_per_merged_pr" else None,
                "cost_basis": basis,
            }
            return _resolved(winner[0], _model_for(entry, winner[0]), entry["effort"],
                             "qualified-ledger", evidence, ledger_rows)

    desired = planning_engine if entry["engine"] == "inherit" else entry["engine"]
    evidence["policy_candidate"] = {"configured": entry["engine"], "resolved": desired}
    if desired in fallback_eligible:
        return _resolved(desired, entry.get("model"), entry["effort"],
                         "mission-class-policy", evidence, ledger_rows)
    evidence["rejections"].append({"engine": desired, "reason": "engine-ineligible"})
    fallback = entry.get("fallback")
    if fallback and fallback["engine"] in fallback_eligible:
        evidence["fallback"] = {"kind": "class-fallback", **fallback}
        return _resolved(fallback["engine"], fallback.get("model"), entry["effort"],
                         "deterministic-fallback", evidence, ledger_rows)
    if not fallback_eligible:
        raise RoutingPolicyError("routing.no_eligible_execution_engine")
    chosen = fallback_eligible[0]
    evidence["fallback"] = {"kind": "eligible-lexical", "engine": chosen, "model": None}
    return _resolved(chosen, _model_for(entry, chosen), entry["effort"],
                     "deterministic-fallback", evidence, ledger_rows)


def _one_step_escalation(
    normal: Mapping, *, policy: Mapping, eligible_engines: Sequence[str],
    predecessor_mission_id: object, policy_effort: str,
) -> dict | None:
    """Move an ordinary resolution to the exact next capability tier.

    Candidates come only from the current policy's validated tier map and
    eligible execution engines.  Prefer a next-tier model on the already
    selected engine, then use engine/model lexical order.  A frontier route,
    or a request with no eligible candidate in the exact next tier, stays on
    its ordinary route rather than skipping a tier.
    """
    tiers = policy["capability_tiers"]
    order = list(tiers["order"])
    engines = tiers["engines"]

    selected_engine = str(normal["engine"])
    selected_model = normal.get("model")
    selected_entry = engines[selected_engine]
    selected_tier = selected_entry["models"].get(
        selected_model, selected_entry["default"])
    selected_rank = order.index(selected_tier)
    if selected_rank >= len(order) - 1:
        return None
    target_tier = order[selected_rank + 1]

    candidates: list[tuple[str, str | None]] = []
    for engine in sorted(set(eligible_engines)):
        entry = engines.get(engine)
        if entry is None:
            continue
        if entry["default"] == target_tier:
            candidates.append((engine, None))
        candidates.extend(
            (engine, model) for model, tier in sorted(entry["models"].items())
            if tier == target_tier
        )
    if not candidates:
        return None
    engine, model = min(
        candidates,
        key=lambda candidate: (
            candidate[0] != selected_engine,
            candidate[0], candidate[1] or "",
        ),
    )
    # None means this engine's unnamed tier, not a request for its execution
    # default. The Codex and Claude default models are frontier, so they
    # must not fill an agentic step. Named models, including gpt-6-astra at frontier, pass
    # through unchanged.
    requested = model
    model = resolve_execution_model(engine, requested)
    if requested is None and model is not None:
        filled = engines[engine]["models"].get(model, engines[engine]["default"])
        if filled != target_tier:
            model = None
    evidence = dict(normal.get("evidence") or {})
    evidence.pop("requested_model", None)
    if engine == "claude":
        evidence["requested_model"] = model
    evidence.update({
        "winning_rule": "escalation",
        "predecessor_mission_id": str(predecessor_mission_id),
        "escalation": {
            "predecessor_mission_id": str(predecessor_mission_id),
            "steps": 1,
            "normal_winning_rule": normal["winning_rule"],
            "from": {"engine": selected_engine, "model": selected_model,
                     "tier": selected_tier, "rank": selected_rank},
            "to": {"engine": engine, "model": model,
                   "tier": target_tier, "rank": selected_rank + 1},
        },
    })
    return {
        "engine": engine,
        "model": model,
        "execution_effort": _default_execution_effort(engine, policy_effort, evidence),
        "winning_rule": "escalation",
        "evidence": evidence,
    }


def _subscription_allocation(
    *, mission_class: str, entry: Mapping, eligible: Sequence[str],
    score_rows: Sequence[Mapping], selection_key: object,
    engine_slots: Mapping[str, int] | None,
) -> dict | None:
    """Build and select from the deterministic subscription share table."""
    from .engine_score import macro_class_of

    if engine_slots is None:
        from . import policy as policy_mod
        engine_slots = policy_mod.parse_engine_slots(
            policy_mod.get_string("engine.slots"))
    slots = dict(engine_slots)
    if selection_key is None:
        return None
    macro_class = macro_class_of(mission_class)
    # Owner ruling 2026-10-15: every pool engine codes every class, guarded
    # core included. The strongest models plan and run the Brain; the
    # execution engines work from those specs.
    candidates = sorted(
        (engine for engine in SUBSCRIPTION_POOL
         if engine in eligible and _positive_int(slots.get(engine))),
        key=VENDOR_PREFERENCE.index)
    if not candidates:
        return None

    rows = [row for row in score_rows
            if row.get("macro_class") == macro_class]
    by_engine = {str(row.get("engine") or ""): row for row in rows}
    evidenced = [float(row["score"]) for row in rows
                 if row.get("status") != "no_evidence"
                 and _finite_number(row.get("score"))
                 and float(row["score"]) >= 0]
    pool_means = [float(row["pool_mean"]) for row in rows
                  if _finite_number(row.get("pool_mean"))
                  and float(row["pool_mean"]) >= 0]
    has_score_evidence = bool(evidenced)
    pool_mean = (pool_means[0] if pool_means else
                 math.fsum(evidenced) / len(evidenced)
                 if evidenced else 1.0)

    weighted = []
    for engine in candidates:
        row = by_engine.get(engine)
        if not has_score_evidence:
            score, prior_source = 1.0, "equal-no-evidence-prior"
        elif (row is not None and row.get("status") != "no_evidence"
              and _finite_number(row.get("score"))
              and float(row["score"]) >= 0):
            score, prior_source = float(row["score"]), "route-1-score"
        else:
            candidate_prior = row.get("pool_mean") if row is not None else None
            score = (float(candidate_prior)
                     if _finite_number(candidate_prior)
                     and float(candidate_prior) >= 0 else pool_mean)
            prior_source = "macro-class-pool-mean"
        slot_weight = int(slots[engine])
        weighted.append({
            "engine": engine,
            "macro_class_score": score,
            "prior_source": prior_source,
            "slot_weight": slot_weight,
            "_weight": score * slot_weight,
        })
    total = math.fsum(item["_weight"] for item in weighted)
    if total <= 0:
        for item in weighted:
            item["macro_class_score"] = 1.0
            item["prior_source"] = "equal-no-evidence-prior"
            item["_weight"] = float(item["slot_weight"])
        total = math.fsum(item["_weight"] for item in weighted)
    # Heavier candidates first; equal weights fall back to the owner's
    # vendor order so the table layout is deterministic and readable.
    weighted.sort(key=lambda item: (-item["_weight"],
                                    VENDOR_PREFERENCE.index(item["engine"])))

    digest = hashlib.sha256(str(selection_key).encode("utf-8")).hexdigest()
    point = int(digest, 16) / float(1 << 256)
    cumulative = 0.0
    selected = weighted[-1]["engine"]
    table = []
    for index, item in enumerate(weighted):
        start = cumulative
        share = item["_weight"] / total
        cumulative = 1.0 if index == len(weighted) - 1 else cumulative + share
        if start <= point < cumulative:
            selected = item["engine"]
        table.append({
            "engine": item["engine"],
            "macro_class_score": item["macro_class_score"],
            "prior_source": item["prior_source"],
            "slot_weight": item["slot_weight"],
            "normalized_share": share,
            "cumulative_interval": {"start": start, "end": cumulative},
        })
    return {
        "macro_class": macro_class,
        "candidates": table,
        "selection_key_digest": digest,
        "selected_engine": selected,
    }


def _ledger_ranking_basis(qualified: Sequence[tuple]) -> tuple[str, str]:
    """Pick the one economics basis every qualified candidate ranks on.

    Reported cost wins only when every candidate's cost is fully reported
    (no imputation anywhere in it); imputed cost wins only when every
    candidate can be fully imputed (priced from tokens alone, ignoring
    whatever reported evidence it may also have); otherwise every candidate
    falls back to tokens per merged PR, which is always usable once a
    candidate has cleared the usage-measured qualification.
    """
    def usable(value: object) -> bool:
        return _finite_number(value) and float(value) > 0

    if all(usable(row.get("cost_per_merged_pr_usd")) and
           (row.get("cost_evidence") or {}).get("complete") and
           (row.get("cost_evidence") or {}).get("basis") == "reported"
           for _engine, _rate, _merged, row in qualified):
        return "reported", "cost_per_merged_pr_usd"
    if all(usable(row.get("cost_per_merged_pr_usd_imputed")) and
           (row.get("cost_evidence") or {}).get("imputed_complete")
           for _engine, _rate, _merged, row in qualified):
        return "imputed", "cost_per_merged_pr_usd_imputed"
    return "tokens_per_merged_pr", "tokens_per_merged_pr"


def _verified_cheap_candidate(
    ranked: Sequence[tuple], *, entry: Mapping, policy: Mapping, evidence: dict,
) -> dict | None:
    """Return the cheapest score-qualified generator below the ordinary price.

    ``ranked`` uses the same class-wide price field and qualification filter as
    the ordinary ledger rule. The verifier is advisory economics evidence: it
    neither changes nor adds to the binding overseer review.
    """
    from .review_lenses import vendor_of
    from .routing import (CapabilityTierError, reviewer_meets_capability_floor,
                          validate_capability_tiers)

    ordinary = ranked[0]
    ordinary_engine, ordinary_price = ordinary[0], ordinary[2]
    tiers = validate_capability_tiers(policy["capability_tiers"])
    for cheap in sorted(ranked, key=lambda value: (value[2], value[0])):
        engine, price, row = cheap[0], cheap[2], cheap[5]
        savings = ordinary_price - price
        if savings <= 0:
            continue
        samples = row.get("verifier_score_samples")
        samples = samples if _nonnegative_int(samples) else 0
        mean = row.get("verifier_score_mean")
        mean = float(mean) if _finite_number(mean) and 0 <= float(mean) <= 1 else None
        if (samples >= VERIFIED_CHEAP_MIN_SCORES and mean is not None
                and mean < VERIFIED_CHEAP_SCORE_THRESHOLD):
            evidence["rejections"].append({
                "engine": engine, "reason": "scores-below-threshold"})
            continue

        generator_model = _model_for(entry, engine)
        verifiers = []
        for candidate in ranked:
            verifier, verifier_price = candidate[0], candidate[2]
            if verifier == engine or vendor_of(verifier) == vendor_of(engine):
                continue
            try:
                meets_floor = reviewer_meets_capability_floor(
                    verifier, _model_for(entry, verifier),
                    engine, generator_model, tiers=tiers)
            except CapabilityTierError:
                meets_floor = False
            if meets_floor:
                verifiers.append((verifier_price, verifier))
        if not verifiers:
            continue
        verifier_price, verifier = min(verifiers)
        slice_budget = VERIFIED_CHEAP_SAVINGS_SLICE * savings
        evidence["verified_cheap"] = {
            "ordinary_engine": ordinary_engine,
            "ordinary_price": ordinary_price,
            "cheapest_engine": engine,
            "cheapest_price": price,
            "savings": savings,
            "slice_fraction": VERIFIED_CHEAP_SAVINGS_SLICE,
            "slice_budget": slice_budget,
            "verifier": verifier,
            "verifier_price": verifier_price,
            "verifier_score_mean": mean,
            "verifier_score_samples": samples,
            "score_threshold": VERIFIED_CHEAP_SCORE_THRESHOLD,
        }
        return {"engine": engine}
    return None


def _finite_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _model_for(entry: Mapping, engine: str) -> str | None:
    configured = entry.get("engine")
    if configured == engine or configured == "inherit":
        return entry.get("model")
    fallback = entry.get("fallback")
    return fallback.get("model") if isinstance(fallback, Mapping) and fallback.get("engine") == engine else None


def _resolved(engine: str, model: str | None, effort: str, rule: str,
              evidence: dict, ledger_rows: Sequence[Mapping]) -> dict:
    model = resolve_execution_model(engine, model)
    if engine == "claude":
        evidence["requested_model"] = model
    evidence["ledger_candidates_seen"] = len(ledger_rows)
    return {"engine": engine, "model": model,
            "execution_effort": _default_execution_effort(engine, effort, evidence),
            "winning_rule": rule, "evidence": evidence}


def _default_execution_effort(engine: str, effort: str, evidence: dict) -> str | None:
    evidence.pop("execution_effort_default", None)
    if engine in UNSUPPORTED_EFFORT_ENGINES:
        evidence["execution_effort_default"] = {
            "engine": engine, "policy_effort": effort, "reason": "adapter_unsupported"}
        return None
    return effort


def valid_unsupported_effort_default(payload: Mapping) -> bool:
    """Null effort requires the matching new routing record, never a legacy omission."""
    from .routing import RoutingDecisionError, validate_routing_decision
    decision = payload.get("routing_decision")
    if not isinstance(decision, dict) or payload.get("execution_effort") is not None:
        return False
    try:
        validate_routing_decision(decision)
    except RoutingDecisionError:
        return False
    engine = payload.get("engine")
    if not isinstance(engine, str):
        return False
    selected, recommended = decision.get("selected"), decision.get("recommended")
    evidence, rationale = decision.get("evidence"), payload.get("routing_rationale")
    reasons = decision.get("reasons")
    if not all(isinstance(item, dict) for item in (selected, recommended, evidence, rationale, reasons)):
        return False
    marker = {"engine": engine, "policy_effort": recommended.get("execution_effort"),
              "reason": "adapter_unsupported"}
    return (engine in UNSUPPORTED_EFFORT_ENGINES
            and selected.get("executor") == engine and selected.get("execution_effort") is None
            and recommended.get("execution_effort") in EXECUTION_EFFORTS
            and reasons.get("execution_effort") == "mission-class-policy"
            and evidence.get("execution_effort_default") == marker
            and rationale.get("evidence") == evidence)


def rerouted_execution_effort(original: Mapping, successor: dict) -> None:
    """Recompute only a proven implicit default on an already-copied successor."""
    if not valid_unsupported_effort_default(original):
        return
    decision, rationale = successor["routing_decision"], successor["routing_rationale"]
    effort = _default_execution_effort(
        successor["engine"], original["routing_decision"]["recommended"]["execution_effort"],
        decision["evidence"])
    successor["execution_effort"] = rationale["execution_effort"] = effort
    rationale["evidence"] = dict(decision["evidence"])
    decision["selected"]["execution_effort"] = effort
    decision["reasons"]["execution_effort"] = "mission-class-policy" if effort is None else "unchanged"


def _paths(payload: Mapping) -> tuple[str, ...]:
    values = payload.get("writable_paths") or ()
    normalized = (str(value).strip().replace("\\", "/")
                  for value in values if str(value).strip())
    return tuple(sorted({path[2:] if path.startswith("./") else path
                         for path in normalized}))


def _commands(payload: Mapping) -> tuple[str, ...]:
    return tuple(" ".join(str(part).lower() for part in command)
                 for command in payload.get("verification_commands") or ()
                 if isinstance(command, (list, tuple)))


def _is_product_surface_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (path.startswith(("agentos/web/", "apps/ios/", "apps/macos/")) or
            path.startswith("agentos/product_") or
            (path.startswith("agentos/") and name.endswith("_product.py")))


def _is_analytics_read_side_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (path in ANALYTICS_READ_SIDE_PATHS or
            (path.startswith("agentos/") and name.endswith("_analytics.py")))


def classify_mission(payload: Mapping) -> dict:
    """Return the single v2 class and auditable structured-field evidence."""
    paths = _paths(payload)
    commands = _commands(payload)
    limits = raw if isinstance((raw := payload.get("limits")), Mapping) else {}
    max_files = limits.get("max_files")
    max_diff = limits.get("max_diff_lines")
    ui_evidence = payload.get("ui_proof") or payload.get("ui_proof_evidence")
    ui_paths = any(path.startswith(("agentos/web/", "apps/ios/", "apps/macos/"))
                   for path in paths)
    proof_command = any(any(word in command for word in
                            ("screenshot", "playwright", "xcodebuild", "simctl"))
                        for command in commands)
    docs = tuple(path for path in paths if path.startswith("docs/") or
                 path.lower().endswith((".md", ".rst", ".txt")))
    bounded = (isinstance(max_files, int) and max_files <= 3 and
               isinstance(max_diff, int) and max_diff <= 300)

    evidence: dict[str, object]
    if (ui_evidence and ui_paths) or (ui_paths and proof_command):
        selected = "ui-proofed"
        evidence = {"ui_paths": list(path for path in paths if path.startswith(
            ("agentos/web/", "apps/ios/", "apps/macos/"))),
                    "explicit_ui_proof": bool(ui_evidence),
                    "proof_verification": proof_command}
    elif paths and all(path.startswith("docs/design/") for path in paths):
        selected = "hardest-design"
        evidence = {"design_paths": list(paths)}
    elif paths and all(path.startswith(RESEARCH_PATH_PREFIXES) for path in paths):
        selected = "research"
        evidence = {"research_paths": list(paths)}
    elif paths and len(docs) == len(paths) and (len(docs) > 1 or
                                                isinstance(max_files, int) and max_files > 1):
        selected = "docs-sweep"
        evidence = {"documentation_paths": list(docs), "documentation_breadth": len(docs)}
    elif any(path.startswith(("agentos/runner/", "agentos/adapters/",
                              "agentos/oracle/transport")) for path in paths):
        selected = "adapter"
        evidence = {"adapter_paths": [p for p in paths if p.startswith(
            ("agentos/runner/", "agentos/adapters/", "agentos/oracle/transport"))]}
    elif any(path == "agentos/graph.py" or path.startswith("agentos/graph/")
             for path in paths):
        selected = "graph-module"
        evidence = {"graph_paths": [p for p in paths if p == "agentos/graph.py" or
                                     p.startswith("agentos/graph/")]}
    elif any(path.startswith(("tests/", "tools/", ".github/", "test"))
             for path in paths) and not any(path.startswith("agentos/") for path in paths):
        selected = "test-infra"
        evidence = {"test_infrastructure_paths": [p for p in paths if p.startswith(
            ("tests/", "tools/", ".github/", "test"))]}
    elif bounded:
        selected = "bounded-fix"
        evidence = {"normalized_paths": list(paths), "max_files": max_files,
                    "max_diff_lines": max_diff}
    elif paths and all(path in ENFORCEMENT_CORE_PATHS for path in paths):
        selected = "enforcement-core"
        evidence = {"enforcement_paths": list(paths), "max_files": max_files,
                    "max_diff_lines": max_diff}
    elif paths and all(_is_product_surface_path(path) for path in paths):
        selected = "product-surface"
        evidence = {"product_paths": list(paths), "max_files": max_files,
                    "max_diff_lines": max_diff}
    elif paths and all(_is_analytics_read_side_path(path) for path in paths):
        selected = "analytics-read-side"
        evidence = {"analytics_paths": list(paths), "max_files": max_files,
                    "max_diff_lines": max_diff}
    else:
        selected = "service-core"
        evidence = {"service_paths": list(paths), "max_files": max_files,
                    "max_diff_lines": max_diff}
    return {"class": selected, "classifier_version": CLASSIFIER_VERSION,
            "evidence": evidence}


def classification_of(payload: Mapping) -> dict:
    """Read persisted classification or infer it without mutating legacy data."""
    persisted = payload.get("mission_class")
    persisted_version = payload.get("mission_class_version")
    if persisted in MISSION_CLASSES and persisted_version == CLASSIFIER_VERSION:
        return {"class": persisted,
                "classifier_version": persisted_version,
                "source": "planning-time"}
    inferred = classify_mission(payload)
    source = "reclassified-history" if persisted is not None else "inferred-legacy"
    return {"class": inferred["class"], "classifier_version": inferred["classifier_version"],
            "source": source}


def planning_rationale(payload: Mapping, *, graph: ProjectGraph | None = None) -> dict:
    classification = classify_mission(payload)
    engine = str(payload.get("engine") or "unknown")
    sample = 0
    if graph is not None:
        for mission in graph.iter_type("Mission"):
            if (str(mission.payload.get("engine") or "unknown") == engine and
                    classification_of(mission.payload)["class"] == classification["class"]):
                sample += 1
    mix = payload.get("engine_mix") if isinstance(payload.get("engine_mix"), Mapping) else {}
    mode = str(mix.get("execution_mode") or "auto")
    return {
        "classifier_version": CLASSIFIER_VERSION,
        "class_evidence": classification["evidence"],
        "ledger_sample": {"class": classification["class"], "engine": engine,
                          "mission_count": sample,
                          "status": "observed" if sample else "sample-gap"},
        "executor_authority": {"selected": engine, "mode": mode,
                               "controlling": "owner-directive" if mode == "explicit"
                               else "existing-risk-size-policy"},
        "advisory_only": True,
    }


def build_routing_ledger(
    graph: ProjectGraph, mission_rows: Sequence[Mapping], *,
    state_bucket: Callable[[str, MissionBundle], str],
    classify_failure: Callable[[Mapping, MissionBundle, str], str | None],
    review_is_infrastructure: Callable[[Mapping], bool],
) -> dict:
    """Build deterministic class/engine rows using scoreboard outcome semantics."""
    receipts = all_receipts_by_run(graph)
    observed: list[tuple[Mapping, str, str, str, dict]] = []
    engines: set[str] = set()
    for row in sorted(mission_rows, key=lambda item: str(item.get("mission_id") or "")):
        try:
            bundle = collect_mission_bundle(graph, str(row.get("mission_id")), receipts_by_run=receipts)
        except GraphError:
            continue
        engine = str(bundle.mission.payload.get("engine") or "unknown")
        engines.add(engine)
        bucket = state_bucket(str(row.get("state") or ""), bundle)
        observed.append((row, bundle.mission.id, engine, bucket,
                         classification_of(bundle.mission.payload)))

    rows = []
    for mission_class in MISSION_CLASSES:
        for engine in sorted(engines):
            items = ((row, collect_mission_bundle(graph, identity, receipts_by_run=receipts), engine, bucket, classification)
                     for row, identity, selected, bucket, classification in observed
                     if selected == engine and classification["class"] == mission_class)
            rows.append(_ledger_row(mission_class, engine, items, classify_failure,
                                    review_is_infrastructure))
    failure_accounting = [
        {"mission_id": identity,
         "failure": classify_failure(row, collect_mission_bundle(graph, identity, receipts_by_run=receipts), bucket)}
        for row, identity, _engine, bucket, _classification in observed
    ]
    rows_by_cell = {(row["mission_class"], row["engine"]): row for row in rows}
    return {"classifier_version": CLASSIFIER_VERSION,
            "class_order": list(MISSION_CLASSES), "rows": rows,
            "score_vs_outcome": _score_vs_outcome_rows(
                ((row, collect_mission_bundle(graph, identity, receipts_by_run=receipts), engine, bucket, classification)
                 for row, identity, engine, bucket, classification in observed), rows_by_cell=rows_by_cell,
                classify_failure=classify_failure,
                review_is_infrastructure=review_is_infrastructure),
            # Per-mission projection of the scoreboard's existing failure
            # accounting.  Successor routing consumes this exact evidence;
            # it does not reclassify graph artifacts independently.
            "failure_accounting": failure_accounting,
            # Advisory measurement only. These within-mission observations
            # do not enter _ledger_row or resolve_routing and make no causal
            # claim about session resumption.
            "corrective_session_pairs": _corrective_session_pairs(
                (row, collect_mission_bundle(graph, identity, receipts_by_run=receipts), engine, bucket, classification)
                for row, identity, engine, bucket, classification in observed if engine == 'codex'),
            "oracle_gap": build_oracle_gap(graph, mission_rows,
                receipts_by_run=receipts)}


_CORRECTIVE_MEASUREMENTS = (
    "tokens", "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_output_tokens", "compactions", "wall_time_seconds",
    "corrective_turns", "resume_failures", "correctness",
)


def _corrective_session_pairs(observed: Iterable[tuple]) -> list[dict]:
    pairs: list[dict] = []
    for _row, bundle, engine, _bucket, _classification in observed:
        if engine != "codex":
            continue
        modes: dict[str, list[dict]] = {"fresh": [], "resumed": []}
        for run in bundle.runs:
            payload = run.run.payload
            if not (payload.get("fix_of") or payload.get("continuation_of")):
                continue
            usage = run.usage_event.payload if run.usage_event else {}
            mode = str(usage.get("execution_mode")
                       or payload.get("execution_mode") or "")
            if mode not in modes:
                continue
            measurement = {field: usage.get(field)
                           for field in _CORRECTIVE_MEASUREMENTS}
            measurement["run_id"] = run.run.id
            measurement["fallback_reason"] = usage.get(
                "resume_fallback_reason", payload.get("resume_fallback_reason"))
            modes[mode].append(measurement)
        if not modes["fresh"] and not modes["resumed"]:
            continue
        fresh = modes["fresh"][-1] if modes["fresh"] else None
        resumed = modes["resumed"][-1] if modes["resumed"] else None
        deltas = {}
        for field in (
            "tokens", "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "compactions", "wall_time_seconds",
            "corrective_turns", "resume_failures",
        ):
            left = fresh.get(field) if fresh else None
            right = resumed.get(field) if resumed else None
            deltas[field] = (right - left if _finite_number(left)
                             and _finite_number(right) else None)
        pairs.append({
            "mission_id": bundle.mission.id,
            "fresh": fresh, "resumed": resumed,
            "fresh_observations": modes["fresh"],
            "resumed_observations": modes["resumed"],
            "resumed_minus_fresh": deltas,
            "advisory_only": True, "causal_claim": False,
        })
    return pairs


def _ledger_row(mission_class: str, engine: str, items: Iterable[tuple],
                classify_failure: Callable,
                review_is_infrastructure: Callable[[Mapping], bool]) -> dict:
    mission_count = merged_count = quality_failures = infra_failures = 0
    attempts: list[int] = []
    merged_cost = 0.0
    unknown_merged_cost_records = 0
    merged_imputed_cost = 0.0
    unknown_merged_imputed_cost_records = 0
    merged_tokens_total = 0
    merged_with_token_evidence = 0
    run_evidence: list[dict] = []
    reviews = blocks = 0
    verifier_scores: list[float] = []
    verifier_score_payloads = verifier_score_verdict_fallbacks = 0
    planning_time = inferred = reclassified = auto_routed = 0
    for row, bundle, _engine, bucket, classification in items:
        mission_count += 1
        planning_time += classification["source"] == "planning-time"
        inferred += classification["source"] == "inferred-legacy"
        reclassified += classification["source"] == "reclassified-history"
        # Structured-field check, same style as elsewhere in this module: no
        # owner-directive means the mission's routing decision was automatic
        # (agentos/mission.py's ENGINE_MIX_MODES "explicit" is the only
        # owner-directed value; a legacy record with no engine_mix at all
        # reads as automatic too, with no special-cased compatibility branch).
        execution_mode = (bundle.mission.payload.get("engine_mix") or {}).get(
            "execution_mode")
        auto_routed += execution_mode != "explicit"
        failure = classify_failure(row, bundle, bucket)
        if bucket == "merged":
            merged_count += 1
            attempts.append(len(bundle.runs))
            for run in bundle.runs:
                usage = run.usage_event
                recorded_at = (usage_recorded_at(usage.payload, usage.created_at)
                              if usage else None)
                projection = (project_run_cost(usage.payload, engine=engine,
                              recorded_at=recorded_at) if usage else None)
                run_evidence.append({"run_id": run.run.id, **(projection or {})})
                if projection and projection["cost_usd"] is not None:
                    merged_cost += projection["cost_usd"]
                else:
                    unknown_merged_cost_records += 1
                imputed_projection = (project_run_cost(usage.payload, engine=engine,
                                      recorded_at=recorded_at, force_imputed=True)
                                      if usage else None)
                if imputed_projection and imputed_projection["cost_usd"] is not None:
                    merged_imputed_cost += imputed_projection["cost_usd"]
                else:
                    unknown_merged_imputed_cost_records += 1
                token_count = _run_token_count(usage.payload) if usage else None
                if token_count is not None:
                    merged_tokens_total += token_count
                    merged_with_token_evidence += 1
        elif failure == "mission":
            quality_failures += 1
        elif failure == "infra":
            infra_failures += 1
        for run in bundle.runs:
            for review in run.reviews:
                payload = review.payload
                # Substantive means binding: mid-run checkpoints and
                # non-binding shadow verdicts decided nothing here.
                if not is_binding_review(payload):
                    continue
                if review_is_infrastructure(payload):
                    continue
                reviews += 1
                blocks += not bool(payload.get("approve"))
                reviewer = str(payload.get("reviewer_engine") or "")
                if not reviewer or reviewer == engine:
                    continue
                score, score_basis = _verifier_score(payload)
                verifier_scores.append(score)
                verifier_score_payloads += score_basis == "payload"
                verifier_score_verdict_fallbacks += score_basis == "verdict"
    quality = merged_count + quality_failures
    terminal = quality + infra_failures
    complete_cost = merged_count > 0 and unknown_merged_cost_records == 0
    imputed_complete = merged_count > 0 and unknown_merged_imputed_cost_records == 0
    usage_measured = merged_with_token_evidence > 0
    priced = [item for item in run_evidence if item.get("cost_usd") is not None]
    bases = sorted({item["basis"] for item in priced})
    basis = bases[0] if len(bases) == 1 else ("mixed" if bases else None)
    versions = sorted({item["rate_card_version"] for item in priced
                       if item.get("rate_card_version")})
    blends = sorted({item["blend_ratio"] for item in priced
                     if item.get("blend_ratio")})
    price_bases = sorted({item["price_basis"] for item in priced
                          if item.get("price_basis")})
    reported_cost = sum(item.get("reported_cost_usd") or 0 for item in run_evidence)
    imputed_cost = sum(item.get("imputed_cost_usd") or 0 for item in run_evidence)
    return {
        "mission_class": mission_class, "engine": engine,
        "sample_counts": {"missions": mission_count, "planning_time": planning_time,
                          "inferred_legacy": inferred,
                          "reclassified_history": reclassified,
                          "quality_resolved": quality,
                          "merged": merged_count, "infrastructure_failures": infra_failures,
                          "substantive_reviews": reviews, "substantive_blocks": blocks,
                          "verifier_scores": len(verifier_scores),
                          "verifier_score_payloads": verifier_score_payloads,
                          "verifier_score_verdict_fallbacks":
                              verifier_score_verdict_fallbacks,
                          "auto_routed": auto_routed},
        "merged_rate": _rate(merged_count, quality),
        "verifier_score_mean": (round(math.fsum(verifier_scores) /
                                       len(verifier_scores), 3)
                                if verifier_scores else None),
        "verifier_score_samples": len(verifier_scores),
        "median_attempts_to_merge": (float(statistics.median(attempts)) if attempts else None),
        "cost_per_merged_pr_usd": (merged_cost / merged_count
                                    if complete_cost else None),
        "cost_per_merged_pr_usd_imputed": (merged_imputed_cost / merged_count
                                           if imputed_complete else None),
        "tokens_per_merged_pr": (merged_tokens_total / merged_count
                                 if usage_measured and merged_count else None),
        "cost_evidence": {"complete": complete_cost, "basis": basis,
                          "cost_basis": basis,
                          "imputed_complete": imputed_complete,
                          "usage_measured": usage_measured,
                          "observed_cost_usd": round(reported_cost, 4),
                          "reported_cost_usd": round(reported_cost, 4),
                          "imputed_cost_usd": round(imputed_cost, 4),
                          "unpriced_count": unknown_merged_cost_records,
                          "unknown_merged_cost_records": unknown_merged_cost_records,
                          "rate_card_versions": versions,
                          "rate_card_version": versions[0] if len(versions) == 1 else None,
                          "blend_ratios": blends,
                          "blend_ratio": blends[0] if len(blends) == 1 else None,
                          "price_bases": price_bases,
                          "price_basis": (price_bases[0] if len(price_bases) == 1
                                         else ("mixed" if price_bases else None)),
                          "runs": run_evidence},
        "infrastructure_failure_rate": _rate(infra_failures, terminal),
        "substantive_reviewer_block_rate": _rate(blocks, reviews),
    }


def _verifier_score(payload: Mapping) -> tuple[float, str]:
    """Project a binding Review to its finite [0, 1] verifier score."""
    score = payload.get("score")
    if not (_finite_number(score) and 0 <= float(score) <= 1):
        scoring = payload.get("scoring")
        score = (scoring.get("ensemble_mean")
                 if isinstance(scoring, Mapping) else None)
    if _finite_number(score) and 0 <= float(score) <= 1:
        return float(score), "payload"
    return (1.0 if bool(payload.get("approve")) else 0.0), "verdict"


def _score_vs_outcome_rows(
    observed: Iterable[tuple], *, rows_by_cell: Mapping[tuple, Mapping],
    classify_failure: Callable,
    review_is_infrastructure: Callable[[Mapping], bool],
) -> list[dict]:
    """Aggregate binding verifier scores against resolved generator outcomes."""
    groups: dict[tuple[str, str, str], list[tuple[float, str]]] = {}
    for row, bundle, generator, bucket, classification in observed:
        failure = classify_failure(row, bundle, bucket)
        if bucket == "merged":
            outcome = "merged"
        elif failure == "mission":
            outcome = "quality-failure"
        else:
            continue
        for run in bundle.runs:
            for review in run.reviews:
                payload = review.payload
                if (not is_binding_review(payload)
                        or review_is_infrastructure(payload)):
                    continue
                verifier = str(payload.get("reviewer_engine") or "")
                if not verifier or verifier == generator:
                    continue
                score, _basis = _verifier_score(payload)
                key = (classification["class"], generator, verifier)
                groups.setdefault(key, []).append((score, outcome))

    result = []
    for (mission_class, generator, verifier), pairs in sorted(groups.items()):
        merged = sum(outcome == "merged" for _score, outcome in pairs)
        failures = sum(outcome == "quality-failure" for _score, outcome in pairs)
        high = [outcome for score, outcome in pairs
                if score >= VERIFIED_CHEAP_SCORE_THRESHOLD]
        low = [outcome for score, outcome in pairs
               if score < VERIFIED_CHEAP_SCORE_THRESHOLD]
        generator_row = rows_by_cell[(mission_class, generator)]
        result.append({
            "mission_class": mission_class,
            "generator_engine": generator,
            "verifier_engine": verifier,
            "sample_counts": {"paired": len(pairs), "merged": merged,
                              "quality_failures": failures},
            "mean_score": round(
                math.fsum(score for score, _outcome in pairs) / len(pairs), 3),
            "score_threshold": VERIFIED_CHEAP_SCORE_THRESHOLD,
            "merged_rate_at_or_above_threshold": _rate(
                sum(outcome == "merged" for outcome in high), len(high)),
            "merged_rate_below_threshold": _rate(
                sum(outcome == "merged" for outcome in low), len(low)),
            "cost_per_merged_pr_usd": generator_row["cost_per_merged_pr_usd"],
            "cost_evidence": generator_row["cost_evidence"],
        })
    return result


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


# -- Oracle-gap telemetry: first-try vs. selected vs. any-candidate ---------
#
# "Oracle" here means the best of the mission's own recorded candidates, not
# an external judge: any-candidate success is whether *some* non-prepared Run
# already cleared the exact-head bar. Exact-head guarded and fast assurance
# are the only candidate-success authorities; nothing here infers success
# from executor exit, PR delivery, merge, or base drift.

LANES = WORKFLOW_MODES


def _resolved_lane(bundle: MissionBundle) -> str | None:
    """The mission's lane, read only from its recorded approval Answer.

    A mission with no approving Answer, or one whose Answer predates
    ``workflow_mode`` (legacy) or carries an unrecognized value (malformed),
    has no resolvable lane and stays out of every oracle-gap denominator.
    """
    decision = approval_decision(bundle)
    if decision is None:
        return None
    _decision, answer = decision
    if answer is None:
        return None
    mode = answer.payload.get("workflow_mode")
    return mode if mode in LANES else None


def _candidate_runs(bundle: MissionBundle) -> list[RunBundle]:
    """Chronological non-prepared Runs: the mission's real candidate attempts.

    ``bundle.runs`` is already ULID (chronological) order; a Run adopted from
    a remote executor (``prepared_candidate``) never independently attempted
    the mission, so it is not a candidate.
    """
    return [run for run in bundle.runs if not run.run.payload.get("prepared_candidate")]


def _selected_run(candidates: Sequence[RunBundle], run_id: object) -> RunBundle | None:
    """The canonical operational run, if it resolves to exactly one candidate.

    A run_id that names no candidate (missing, or pointing at a prepared or
    otherwise non-candidate Run) is selection ambiguity: the selected metric
    stays unknown for this mission rather than guessing.
    """
    if not isinstance(run_id, str) or not run_id:
        return None
    matches = [run for run in candidates if run.run.id == run_id]
    return matches[0] if len(matches) == 1 else None


def _exact_head_outcome(
    evidence_fact: tuple[str, bool] | None,
    authority_facts: Mapping[str, bool],
) -> bool | None:
    """Return true/false only when the required artifact shapes are known."""
    if evidence_fact is None:
        return None
    head, passed = evidence_fact
    if not passed:
        return False
    return authority_facts.get(head, False) if authority_facts else None


def _guarded_outcome(run: RunBundle) -> bool | None:
    evidence_fact = None
    for evidence in reversed(verification_evidence(run.evidence)):
        payload, skipped = evidence.payload, evidence.payload.get("skipped")
        head, passed = payload.get("head_commit"), payload.get("passed")
        if (not (isinstance(skipped, Mapping)
                 and skipped.get("verification") is True)
                and isinstance(head, str) and head and isinstance(passed, bool)):
            evidence_fact = (head, passed)
            break
    reviews = {
        str(review.payload["head_commit"]): bool(review.payload["approve"])
        for review in run.reviews
        if is_binding_review(review.payload)
        and isinstance(review.payload.get("head_commit"), str)
        and review.payload.get("head_commit")
        and isinstance(review.payload.get("approve"), bool)
    }
    return _exact_head_outcome(evidence_fact, reviews)


def _fast_outcome(run: RunBundle) -> bool | None:
    evidence_fact = None
    for evidence in reversed(verification_evidence(run.evidence)):
        payload, skipped = evidence.payload, evidence.payload.get("skipped")
        head, passed = payload.get("head_commit"), payload.get("passed")
        if (isinstance(skipped, Mapping)
                and skipped.get("verification") is True
                and skipped.get("review") is True
                and isinstance(head, str) and head and isinstance(passed, bool)):
            evidence_fact = (head, passed)
            break
    events = {
        str(event.payload["head_commit"]): True
        for event in run.events
        if event.payload.get("kind") == "workflow.fast_path"
        and isinstance(event.payload.get("head_commit"), str)
        and event.payload.get("head_commit")
    }
    return _exact_head_outcome(evidence_fact, events)


def _lane_outcome(run: RunBundle, lane: str) -> bool | None:
    return _guarded_outcome(run) if guarded_mode(lane) else _fast_outcome(run)


def _mission_oracle_gap(row: Mapping, bundle: MissionBundle) -> dict:
    """One mission's lane, candidate outcomes, and selection resolution.

    ``lane`` is ``None`` when unresolvable (the mission contributes to no
    denominator). ``first_try``/``any_candidate`` are ``None`` when the
    mission has no non-prepared candidate Run. ``selected_resolved`` is False
    when the recorded run_id does not resolve to exactly one candidate.
    """
    lane = _resolved_lane(bundle)
    if lane is None:
        return {"lane": None, "first_try": None, "any_candidate": None,
                "selected": None, "has_candidates": False,
                "selected_resolved": False}
    candidates = _candidate_runs(bundle)
    if not candidates:
        return {"lane": lane, "first_try": None, "any_candidate": None,
                "selected": None, "has_candidates": False,
                "selected_resolved": False}
    outcomes = [_lane_outcome(run, lane) for run in candidates]
    first_try = outcomes[0]
    any_candidate = (True if True in outcomes else
                     False if all(value is False for value in outcomes) else None)
    selected_run = _selected_run(candidates, row.get("run_id"))
    selected = _lane_outcome(selected_run, lane) if selected_run is not None else None
    return {"lane": lane, "first_try": first_try, "any_candidate": any_candidate,
            "selected": selected, "has_candidates": True,
            "selected_resolved": selected_run is not None}


def _oracle_gap_row(mission_class: str, engine: str, items: Iterable[tuple]) -> dict:
    total = 0
    known_lane = unknown_lane = 0
    known_candidates = first_known = any_known = 0
    first_try_success = any_success = 0
    selected_resolved = selected_known = selected_success = 0
    selected_ambiguous = selected_evidence_unknown = 0
    common_complete = common_selected_success = common_any_success = 0
    for row, bundle, _engine, _classification in items:
        total += 1
        outcome = _mission_oracle_gap(row, bundle)
        if outcome["lane"] is None:
            unknown_lane += 1
            continue
        known_lane += 1
        if not outcome["has_candidates"]:
            continue
        known_candidates += 1
        if outcome["selected_resolved"]:
            selected_resolved += 1
        else:
            selected_ambiguous += 1
        if outcome["first_try"] is not None:
            first_known += 1
            first_try_success += bool(outcome["first_try"])
        if outcome["any_candidate"] is not None:
            any_known += 1
            any_success += bool(outcome["any_candidate"])
        if outcome["selected"] is not None:
            selected_known += 1
            selected_success += bool(outcome["selected"])
        elif outcome["selected_resolved"]:
            selected_evidence_unknown += 1
        if outcome["selected"] is not None and outcome["any_candidate"] is not None:
            common_complete += 1
            common_selected_success += bool(outcome["selected"])
            common_any_success += bool(outcome["any_candidate"])
    if common_complete:
        any_rate_common = common_any_success / common_complete
        selected_rate_common = common_selected_success / common_complete
        selection_gap = round(any_rate_common - selected_rate_common, 3)
        generation_gap = round(1 - any_rate_common, 3)
    else:
        selection_gap = None
        generation_gap = None
    return {
        "mission_class": mission_class, "engine": engine,
        "sample_counts": {
            "missions": total,
            "known_lane": known_lane, "unknown_lane": unknown_lane,
            "known_candidates": known_candidates,
            "no_candidates": known_lane - known_candidates,
            "selected_resolved": selected_resolved,
            "selected_known": selected_known,
            "selected_ambiguous": selected_ambiguous,
            "selected_evidence_unknown": selected_evidence_unknown,
            "common_complete_cohort": common_complete,
        },
        "first_try": {"success": first_try_success, "known": first_known,
                      "unknown": total - first_known,
                      "rate": _rate(first_try_success, first_known)},
        "selected_candidate": {"success": selected_success, "known": selected_known,
                               "unknown": total - selected_known,
                               "rate": _rate(selected_success, selected_known)},
        "any_candidate": {"success": any_success, "known": any_known,
                          "unknown": total - any_known,
                          "rate": _rate(any_success, any_known)},
        "selection_gap": selection_gap,
        "generation_gap": generation_gap,
    }


def build_oracle_gap(
    graph: ProjectGraph, mission_rows: Sequence[Mapping], *,
    receipts_by_run: Mapping[str, list] | None = None,
) -> dict:
    """Pure, read-only first-try/selected/any-candidate assurance telemetry.

    Rebuilt from graph artifacts on every request, exactly like
    ``build_routing_ledger``: never mutable state, never a graph write.
    Gaps compare only the common complete cohort — missions where the lane,
    the candidate list, and the selected candidate are all resolvable — so a
    widening denominator can never manufacture a gap.
    """
    receipts = receipts_by_run if receipts_by_run is not None else all_receipts_by_run(graph)
    observed: list[tuple[Mapping, str, str, dict]] = []
    engines: set[str] = set()
    unreadable_missions = unknown_engine_missions = 0
    for row in sorted(mission_rows, key=lambda item: str(item.get("mission_id") or "")):
        try:
            bundle = collect_mission_bundle(graph, str(row.get("mission_id")), receipts_by_run=receipts)
        except GraphError:
            unreadable_missions += 1
            continue
        engine = str(bundle.mission.payload.get("engine") or "")
        if engine not in ENGINE_IDS:
            unknown_engine_missions += 1
            continue
        engines.add(engine)
        observed.append((row, bundle.mission.id, engine, classification_of(bundle.mission.payload)))

    rows = []
    for mission_class in MISSION_CLASSES:
        for engine in sorted(engines):
            items = ((row, collect_mission_bundle(graph, identity, receipts_by_run=receipts), engine, classification)
                     for row, identity, selected, classification in observed
                     if selected == engine and classification["class"] == mission_class)
            rows.append(_oracle_gap_row(mission_class, engine, items))
    return {"status": "ok", "classifier_version": CLASSIFIER_VERSION,
            "class_order": list(MISSION_CLASSES), "rows": rows,
            "unreadable_missions": unreadable_missions,
            "unknown_engine_missions": unknown_engine_missions}
