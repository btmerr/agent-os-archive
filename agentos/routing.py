"""Code-owned advisory routing policy for planned Missions."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Mapping, Sequence


SIZES = ("docs-only", "small-code", "large-code")
RISK_TIERS = ("low", "high")
PROTECTED_ENFORCEMENT_PATHS = (
    "agentos/service.py", "agentos/transitions.py", "agentos/overseer.py",
    "agentos/manifest.py",
)

# ARCH-1 P2: bounded planning auto-retry. A failed planning attempt qualifies
# for one automatic retry only when its typed code names a transport fault —
# never a real proposal's content/validation problems, which repeating the
# same call would not change.
INFRA_SHAPED_ORACLE_CODES = frozenset((
    "oracle.turn_failed",            # transport/process failure: non-zero
                                      # exit, including timeout- and
                                      # 5xx-class exits from the CLI child
    "oracle.turn_reported_failure",  # transport relayed a turn.failed/error
                                      # event mid-protocol
    "oracle.final_message_missing",  # the stream ended before a final
                                      # message arrived — stream truncation
))
EMPTY_PROPOSAL_ORACLE_CODE = "oracle.empty_proposal"

_EFFORT_STEPS = ("low", "medium", "high")


def escalate_oracle_effort(effort: str, *, steps: int = 1) -> str:
    """Step a reasoning-effort label up by ``steps``, ceiling at "high".

    Pure and total: an unrecognized label (or a non-positive step count)
    passes through unchanged rather than raising, so a future effort
    vocabulary — or a call site with nothing to escalate — can never fail
    here.
    """
    if effort not in _EFFORT_STEPS or steps <= 0:
        return effort
    index = _EFFORT_STEPS.index(effort) + steps
    return _EFFORT_STEPS[min(index, len(_EFFORT_STEPS) - 1)]


def auto_retry_decision(error_code: str, *, empty_proposal_retried: bool) -> dict | None:
    """Whether a failed planning attempt qualifies for one automatic retry.

    Returns ``None`` when the code never auto-retries (any content error,
    including ``oracle.proposal_incomplete``, and a second consecutive
    ``oracle.empty_proposal`` for the same job). Otherwise returns the retry
    reason and whether the reattempt should escalate reasoning effort. The
    caller (``agentos/oracle/jobs.py``) still owns the owner's per-job
    ``planning.auto_retry_attempts`` bound and same-engine invariant — this
    function only classifies the error code.
    """
    if error_code in INFRA_SHAPED_ORACLE_CODES:
        return {"reason": "infra_shaped", "escalate": False}
    if error_code == EMPTY_PROPOSAL_ORACLE_CODE and not empty_proposal_retried:
        return {"reason": "empty_proposal", "escalate": True}
    return None

# Keep this compact table mechanically comparable with docs/COST_MODEL.md.
ROUTING_POLICY = {
    ("low", "docs-only"): {
        "planning_effort": "low", "executor": "opencode", "reviewer_tier": "light",
    },
    ("low", "small-code"): {
        "planning_effort": "medium", "executor": "codex", "reviewer_tier": "standard",
    },
    ("low", "large-code"): {
        "planning_effort": "medium", "executor": "claude", "reviewer_tier": "standard",
    },
    ("high", "docs-only"): {
        "planning_effort": "medium", "executor": "codex", "reviewer_tier": "standard",
    },
    ("high", "small-code"): {
        "planning_effort": "high", "executor": "claude", "reviewer_tier": "strict",
    },
    ("high", "large-code"): {
        "planning_effort": "high", "executor": "claude", "reviewer_tier": "strict",
    },
}

_ORACLE_EFFORT_CLASSIFIER = "oracle-precall-v1"
_DOCUMENT_EXTENSIONS = (".md", ".rst", ".txt", ".adoc")
_PATH_RE = re.compile(
    r"(?<![\w.-])(?:\./)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+"
    r"(?:\.md|\.rst|\.txt|\.adoc|\.py|\.js|\.jsx|\.ts|\.tsx|\.json|"
    r"\.toml|\.yaml|\.yml|\.sh|\.go|\.rs|\.java|\.kt|\.swift|\.html|"
    r"\.css|\.sql)(?::\d+)?(?![\w.-])",
    re.IGNORECASE,
)
_BROAD_SCOPE_RE = re.compile(
    r"\b(?:repository[- ]wide|repo[- ]wide|all (?:the )?(?:docs?|documentation|"
    r"files?)|across (?:the )?(?:repository|codebase|components?|layers?|"
    r"surfaces?)|broad|comprehensive|rewrite|redesign)\b",
    re.IGNORECASE,
)
_DOC_WITH_CODE_RE = re.compile(
    r"\b(?:docs?|documentation|copy)\b.*\b(?:and|plus|with)\b.*"
    r"\b(?:code|implementation|runtime|logic|tests?)\b|"
    r"\b(?:code|implementation|runtime|logic|tests?)\b.*\b(?:and|plus|with)\b.*"
    r"\b(?:docs?|documentation|copy)\b",
    re.IGNORECASE | re.DOTALL,
)
_FOCUSED_RE = re.compile(
    r"\b(?:focused|locali[sz]ed|small|single[- ]file|one[- ]file|narrow|"
    r"contained)\b",
    re.IGNORECASE,
)
_LOW_RISK_RE = re.compile(r"\b(?:low[- ]risk|tame)\b", re.IGNORECASE)


def _protected_path(path: str) -> bool:
    normalized = path.rstrip("/")
    return bool(normalized) and any(
        normalized == "." or protected == normalized or
        protected.startswith(normalized + "/")
        for protected in PROTECTED_ENFORCEMENT_PATHS
    )


def _owner_path_evidence(owner_text: str, digest: dict) -> tuple[list[str], list[str], bool]:
    """Resolve path-shaped owner evidence against the bounded digest tree."""
    tree = [str(path).lstrip("./") for path in digest.get("tree") or []]
    tree_set = set(tree)
    by_name: dict[str, list[str]] = {}
    for path in tree:
        by_name.setdefault(path.rsplit("/", 1)[-1], []).append(path)

    candidates = [match.group(0).split(":", 1)[0].lstrip("./")
                  for match in _PATH_RE.finditer(owner_text)]
    readme_path = str((digest.get("readme") or {}).get("path") or "")
    if readme_path and re.search(r"\breadme\b", owner_text, re.IGNORECASE):
        candidates.append(readme_path)
    # Directory scopes are deliberately broad, but still resolve them so the
    # audit can distinguish a broad request from a misspelled/unseen path.
    for quoted in re.findall(r"[`'\"]([^`'\"]+/)[`'\"]", owner_text):
        candidates.append(quoted.lstrip("./"))

    resolved: list[str] = []
    unresolved: list[str] = []
    directory_scope = False
    for candidate in dict.fromkeys(candidates):
        if candidate.endswith("/"):
            prefix = candidate.rstrip("/") + "/"
            if any(path.startswith(prefix) for path in tree):
                resolved.append(candidate)
                directory_scope = True
            else:
                unresolved.append(candidate)
            continue
        if candidate in tree_set:
            resolved.append(candidate)
            continue
        matches = by_name.get(candidate, []) if "/" not in candidate else []
        if len(matches) == 1:
            resolved.append(matches[0])
        else:
            unresolved.append(candidate)
    return resolved, unresolved, directory_scope


def classify_oracle_effort(owner_text: str, repository_digest: dict) -> dict:
    """Choose Oracle effort from pre-call facts, conservatively and purely.

    Only owner-authored text and the digest already made for the planning call
    are inspected. No repository I/O or model turn can occur in this function.
    """
    digest = repository_digest if isinstance(repository_digest, dict) else {}
    resolved, unresolved, directory_scope = _owner_path_evidence(owner_text, digest)

    def decision(effort: str, reason: str, *, risk=None, size=None) -> dict:
        return {
            "effort": effort,
            "evidence": {
                "classifier": _ORACLE_EFFORT_CLASSIFIER,
                "policy_cell": f"{risk}/{size}" if risk and size else None,
                "resolved_paths": resolved,
                "unresolved_paths": unresolved,
                "reason": reason,
            },
        }

    if not digest.get("tree"):
        return decision("high", "repository digest has no resolvable tree")
    if unresolved:
        return decision("high", "owner path evidence is unresolved")
    if not resolved:
        return decision("high", "owner supplied no resolvable path scope")
    if directory_scope or _BROAD_SCOPE_RE.search(owner_text) or len(resolved) > 3:
        return decision("high", "scope is broad or directory-wide")
    if any(_protected_path(path) for path in resolved):
        return decision("high", "scope includes a protected path")

    docs = [path for path in resolved if path.lower().endswith(_DOCUMENT_EXTENSIONS)]
    non_docs = [path for path in resolved if path not in docs]
    if docs and (non_docs or _DOC_WITH_CODE_RE.search(owner_text)):
        return decision("high", "owner evidence mixes documentation and code scope")
    if docs and len(docs) == len(resolved):
        return decision(
            "low", "resolved scope is unambiguously documentation-only",
            risk="low", size="docs-only",
        )

    tests_only = all(path.split("/", 1)[0] in ("test", "tests", "spec")
                     for path in resolved)
    if tests_only and len(resolved) <= 2:
        return decision(
            "medium", "resolved scope is localized test code",
            risk="low", size="small-code",
        )
    if (len(resolved) <= 2 and _FOCUSED_RE.search(owner_text)
            and _LOW_RISK_RE.search(owner_text)):
        return decision(
            "medium", "owner positively bounded unprotected code scope",
            risk="low", size="small-code",
        )
    return decision("high", "risk or size lacks positive policy-cell evidence")


def evidence_risk_tier(repository: dict, writable_paths: list[str]) -> str:
    """The existing evidence-pack heuristic, shared without changing it."""
    home = repository.get("slug") == "btmerr/agent-os-v1"
    if home and any(_protected_path(path) for path in writable_paths):
        return "high"
    tame = all(
        path.rstrip("/").split("/")[0] in ("docs", "tests")
        for path in writable_paths
    ) if writable_paths else False
    return "low" if (home or tame) else "high"


def recommendation(risk_tier: str, size: str) -> dict[str, str]:
    try:
        return dict(ROUTING_POLICY[(risk_tier, size)])
    except KeyError as exc:
        raise ValueError(f"unsupported routing combination: {risk_tier}/{size}") from exc


def routing_snapshot(
    *, repository: dict, writable_paths: list[str], size: str,
    executor: str | None, planning_effort: str | None,
    reviewer_tier: str | None,
) -> dict:
    """M2 risk/size recommendation snapshot.

    A pure input to ``compose_routing_decision``/``build_routing_decision``,
    which is now the single authoritative Mission routing writer; this
    function and ``resolve_routing`` (agentos/routing_ledger.py) are internal
    composition steps, not independent Mission-payload writers.
    """
    risk = evidence_risk_tier(repository, writable_paths)
    recommended = recommendation(risk, size)
    explicit = {
        "executor": executor,
        "planning_effort": planning_effort,
        "reviewer_tier": reviewer_tier,
    }
    selected = {
        key: explicit[key] if explicit[key] is not None else recommended[key]
        for key in recommended
    }
    return {
        "risk_tier": risk,
        "size": size,
        "recommended": recommended,
        "selected": selected,
        "overrides": {key: explicit[key] is not None for key in recommended},
    }


# Reviewer-capability floor (routing_policy.json v3): an ordered, coarse
# capability taxonomy plus the guard that a candidate reviewer's tier must
# meet or exceed the executor's. Doctrine-derived, deliberately not a
# benchmarked ranking. Computed here, self-contained; wiring this guard into
# live Mission validation is a separate follow-on.
_ROUTING_POLICY_PATH = Path(__file__).with_name("routing_policy.json")


class CapabilityTierError(ValueError):
    """The capability_tiers block is missing, unreadable, or malformed."""


def validate_capability_tiers(block: object) -> dict:
    """Validate the raw capability_tiers block; return its normalized form.

    The unified routing-policy loader (``validate_routing_policy``) calls
    this on the same document so a malformed classes block OR a malformed
    capability_tiers block fails in one pass.
    """
    return _validate_capability_tiers(block)


def _validate_capability_tiers(block: object) -> dict:
    """Validate the raw capability_tiers block; return its normalized form."""
    if not isinstance(block, dict):
        raise CapabilityTierError("capability_tiers.missing")
    order = block.get("order")
    if (not isinstance(order, list) or not order
            or any(not isinstance(tier, str) or not tier for tier in order)
            or len(set(order)) != len(order)):
        raise CapabilityTierError("capability_tiers.order")
    known = set(order)
    engines = block.get("engines")
    if not isinstance(engines, dict) or not engines:
        raise CapabilityTierError("capability_tiers.engines")
    for engine, entry in engines.items():
        if not isinstance(engine, str) or not engine or not isinstance(entry, dict):
            raise CapabilityTierError(f"capability_tiers.engine:{engine}")
        if entry.get("default") not in known:
            raise CapabilityTierError(f"capability_tiers.default:{engine}")
        models = entry.get("models", {})
        if not isinstance(models, dict):
            raise CapabilityTierError(f"capability_tiers.models:{engine}")
        for model, tier in models.items():
            if not isinstance(model, str) or not model or tier not in known:
                raise CapabilityTierError(
                    f"capability_tiers.model:{engine}:{model}")
    return {
        "order": tuple(order),
        "rank": {tier: index for index, tier in enumerate(order)},
        "engines": {
            engine: {
                "default": entry["default"],
                "models": dict(entry.get("models") or {}),
            }
            for engine, entry in engines.items()
        },
    }


def load_capability_tiers(path: Path | None = None) -> dict:
    """Load and validate capability_tiers from routing_policy.json.

    ``validate_routing_policy`` now also validates this block, so a
    malformed capability_tiers document fails the unified loader.
    This function remains the dedicated capability-tiers reader and
    still raises CapabilityTierError with a stable, machine-greppable
    code.
    """
    source = Path(path) if path is not None else _ROUTING_POLICY_PATH
    try:
        policy = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CapabilityTierError(f"capability_tiers.unreadable:{exc}") from exc
    block = policy.get("capability_tiers") if isinstance(policy, dict) else None
    return _validate_capability_tiers(block)


def capability_tier(
    engine: str, model: str | None = None, *, tiers: dict | None = None,
) -> str:
    """The capability-tier label for an (engine, model) pair.

    An absent or unmapped model falls back to its engine's default tier; an
    unconfigured engine fails closed with CapabilityTierError.
    """
    tiers = tiers if tiers is not None else load_capability_tiers()
    entry = tiers["engines"].get(engine)
    if entry is None:
        raise CapabilityTierError(f"capability_tiers.unknown_engine:{engine}")
    if model and model in entry["models"]:
        return entry["models"][model]
    return entry["default"]


def reviewer_meets_capability_floor(
    reviewer_engine: str, reviewer_model: str | None,
    executor_engine: str, executor_model: str | None,
    *, tiers: dict | None = None,
) -> bool:
    """Whether a candidate reviewer meets the capability floor for an executor.

    True when the reviewer's capability tier is equal to or strictly above the
    executor's; False when the reviewer is strictly below.
    """
    tiers = tiers if tiers is not None else load_capability_tiers()
    rank = tiers["rank"]
    reviewer = rank[capability_tier(reviewer_engine, reviewer_model, tiers=tiers)]
    executor = rank[capability_tier(executor_engine, executor_model, tiers=tiers)]
    return reviewer >= executor


ROUTING_DECISION_SCHEMA_VERSION = 2
ROUTING_DECISION_REASONS = (
    "owner-directive",
    "proportional-allocation",
    "verified-cheap",
    "qualified-ledger",
    "exploration",
    "mission-class-policy",
    "deterministic-fallback",
    "unchanged",
)
# v2 (PR642 WP 5.9): added reviewer_tier so the decision is the complete
# authoritative selection — schema_version therefore gates a real shape
# change, not a cosmetic bump; a stale v1 record is rejected outright.
_DECISION_FIELDS = ("executor", "planning_effort", "execution_effort",
                    "reviewer_tier")


class RoutingDecisionError(ValueError):
    """A routing-decision record is missing fields or untruthful."""


def _decision_reason(
    selected, recommended, *, winning_rule: str, owner_field: bool,
) -> str:
    """Truthful reason for one field relative to its recommendation."""
    if owner_field:
        return "owner-directive"
    if selected == recommended:
        return "unchanged"
    return winning_rule


def compose_routing_decision(
    *, snapshot: Mapping, resolution: Mapping, mission_class: str,
    policy: Mapping, owner_execution_effort: str | None = None,
) -> dict:
    """Compose one validated routing decision from an already-resolved
    M2 snapshot (``routing_snapshot``) and M3 resolution (``resolve_routing``).

    This is the single point that turns those two pure results into the
    authoritative, schema-versioned Mission routing record: callers that
    already computed a snapshot and resolution (Planner canonicalization)
    call this directly, exactly once, instead of re-deriving a second,
    independently-reasoned rationale.

    ``owner_execution_effort`` is a trusted owner setting (see
    ``Planner._canonical_mission``): when present it replaces the class-policy
    execution effort and is recorded truthfully as an ``owner-directive``
    reason. Callers must only pass a value with authenticated owner
    provenance; the Oracle's own output can never create one.
    """
    class_effort = policy["classes"][mission_class]["effort"]
    from .routing_ledger import EXECUTION_EFFORTS
    if (owner_execution_effort is not None
            and (owner_execution_effort not in EXECUTION_EFFORTS
                 or resolution["execution_effort"] is None)):
        raise RoutingDecisionError("routing_decision.owner_execution_effort")
    recommended = {
        "executor": snapshot["recommended"]["executor"],
        "planning_effort": snapshot["recommended"]["planning_effort"],
        "reviewer_tier": snapshot["recommended"]["reviewer_tier"],
        "execution_effort": class_effort,
    }
    selected = {
        "executor": resolution["engine"],
        "planning_effort": snapshot["selected"]["planning_effort"],
        "reviewer_tier": snapshot["selected"]["reviewer_tier"],
        "execution_effort": resolution["execution_effort"],
    }
    winning_rule = resolution["winning_rule"]
    overrides = snapshot["overrides"]
    reasons = {
        field: _decision_reason(
            selected[field], recommended[field], winning_rule=winning_rule,
            owner_field=bool(overrides[field]))
        for field in ("executor", "planning_effort", "reviewer_tier")
    }
    reasons["execution_effort"] = _decision_reason(
        selected["execution_effort"], recommended["execution_effort"],
        winning_rule=("mission-class-policy" if selected["execution_effort"] is None
                      else winning_rule), owner_field=False)
    if owner_execution_effort is not None:
        # An authenticated owner directive outranks the class-policy effort;
        # the reason names the authority instead of pretending the policy
        # cell produced the value.
        selected["execution_effort"] = owner_execution_effort
        reasons["execution_effort"] = "owner-directive"
    record = {
        "schema_version": ROUTING_DECISION_SCHEMA_VERSION,
        "risk_tier": snapshot["risk_tier"],
        "size": snapshot["size"],
        "mission_class": mission_class,
        "recommended": recommended,
        "selected": selected,
        "reasons": reasons,
        "winning_rule": winning_rule,
        "model": resolution["model"],
        "evidence": resolution["evidence"],
    }
    validate_routing_decision(record)
    return record


def build_routing_decision(
    *,
    repository: dict,
    writable_paths: list[str],
    size: str,
    mission_class: str,
    executor: str | None = None,
    planning_effort: str | None = None,
    reviewer_tier: str | None = None,
    owner_engine: str | None = None,
    policy: Mapping | None = None,
    eligible_engines: Sequence[str] = (),
    planning_engine: str | None = None,
    ledger_rows: Sequence[Mapping] = (),
    score_rows: Sequence[Mapping] = (),
    selection_key: object | None = None,
    engine_slots: Mapping[str, int] | None = None,
    explicit_reviewer: str | None = None,
    owner_execution_effort: str | None = None,
) -> dict:
    """From-scratch convenience wrapper around ``compose_routing_decision``:
    computes the M2 snapshot and M3 resolution from raw inputs, then composes
    and validates the one authoritative routing decision.

    """
    from .routing_ledger import load_routing_policy, resolve_routing

    policy_doc = dict(policy) if policy is not None else load_routing_policy()
    snapshot = routing_snapshot(
        repository=repository, writable_paths=writable_paths, size=size,
        executor=executor, planning_effort=planning_effort,
        reviewer_tier=reviewer_tier,
    )
    planning = (planning_engine if planning_engine is not None
                else str(snapshot["selected"]["executor"]))
    resolution = resolve_routing(
        mission_class=mission_class, policy=policy_doc,
        eligible_engines=eligible_engines, planning_engine=planning,
        owner_engine=owner_engine, ledger_rows=ledger_rows,
        score_rows=score_rows, selection_key=selection_key,
        engine_slots=engine_slots, explicit_reviewer=explicit_reviewer,
        risk_tier=snapshot["risk_tier"],
    )
    return compose_routing_decision(
        snapshot=snapshot, resolution=resolution, mission_class=mission_class,
        policy=policy_doc, owner_execution_effort=owner_execution_effort)


def validate_routing_decision(record: object) -> None:
    """Reject a malformed or untruthful routing-decision record."""
    if not isinstance(record, dict):
        raise RoutingDecisionError("routing_decision.type")
    if record.get("schema_version") != ROUTING_DECISION_SCHEMA_VERSION:
        raise RoutingDecisionError("routing_decision.schema_version")
    if record.get("risk_tier") not in RISK_TIERS:
        raise RoutingDecisionError("routing_decision.risk_tier")
    if record.get("size") not in SIZES:
        raise RoutingDecisionError("routing_decision.size")
    from .routing_ledger import MISSION_CLASSES
    if record.get("mission_class") not in MISSION_CLASSES:
        raise RoutingDecisionError("routing_decision.mission_class")
    recommended = record.get("recommended")
    selected = record.get("selected")
    reasons = record.get("reasons")
    if not all(isinstance(block, dict)
               for block in (recommended, selected, reasons)):
        raise RoutingDecisionError("routing_decision.fields")
    for field in _DECISION_FIELDS:
        if (field not in recommended or field not in selected
                or field not in reasons):
            raise RoutingDecisionError(f"routing_decision.missing:{field}")
        reason = reasons[field]
        if reason not in ROUTING_DECISION_REASONS:
            raise RoutingDecisionError(f"routing_decision.reason:{field}")
        if reason == "unchanged" and selected[field] != recommended[field]:
            raise RoutingDecisionError(f"routing_decision.untruthful:{field}")
