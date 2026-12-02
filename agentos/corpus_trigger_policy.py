"""Deterministic corpus-retrieval trigger policy.

Pure, doctrine-bound decision layer for Agent OS's JIT corpus.
Takes a caller-supplied classification of the work at hand and returns
whether the corpus should be consulted, with a recorded reason.

The planner integration that actually performs retrieval is deliberately
out of scope — this module only decides *whether* to query and defines
the shape of the record a future integration will populate *after* a query.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Doctrine categories — the exact nine named in the mission idea.
# ---------------------------------------------------------------------------

CATEGORY_KNOWN_DEFECT = "known_defect"
CATEGORY_ACCEPTED_PARITY = "accepted_parity"
CATEGORY_ROUTINE_IMPLEMENTATION = "routine_implementation"
CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY = "sufficient_repository_authority"
CATEGORY_UNCERTAIN_PRODUCT = "uncertain_product"
CATEGORY_DESIGN = "design"
CATEGORY_RESEARCH = "research"
CATEGORY_SECURITY = "security"
CATEGORY_UNFAMILIAR_TECHNICAL = "unfamiliar_technical"

# Categories that unconditionally skip corpus retrieval (doctrine cannot
# materially change the decision).
_SKIP_CATEGORIES: frozenset[str] = frozenset(
    {
        CATEGORY_KNOWN_DEFECT,
        CATEGORY_ACCEPTED_PARITY,
        CATEGORY_ROUTINE_IMPLEMENTATION,
        CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    }
)

# Categories that trigger when doctrine could materially change the decision.
_TRIGGER_CATEGORIES: frozenset[str] = frozenset(
    {
        CATEGORY_UNCERTAIN_PRODUCT,
        CATEGORY_DESIGN,
        CATEGORY_RESEARCH,
        CATEGORY_SECURITY,
        CATEGORY_UNFAMILIAR_TECHNICAL,
    }
)

ALL_CATEGORIES: frozenset[str] = _SKIP_CATEGORIES | _TRIGGER_CATEGORIES

# Normalisation aliases: human-readable variants map to canonical keys.
_ALIASES: dict[str, str] = {
    "known defect": CATEGORY_KNOWN_DEFECT,
    "known-defect": CATEGORY_KNOWN_DEFECT,
    "known_defect": CATEGORY_KNOWN_DEFECT,
    "accepted parity": CATEGORY_ACCEPTED_PARITY,
    "accepted-parity": CATEGORY_ACCEPTED_PARITY,
    "accepted_parity": CATEGORY_ACCEPTED_PARITY,
    "accepted parity work": CATEGORY_ACCEPTED_PARITY,
    "accepted-parity work": CATEGORY_ACCEPTED_PARITY,
    "routine implementation": CATEGORY_ROUTINE_IMPLEMENTATION,
    "routine-implementation": CATEGORY_ROUTINE_IMPLEMENTATION,
    "routine_implementation": CATEGORY_ROUTINE_IMPLEMENTATION,
    "routine": CATEGORY_ROUTINE_IMPLEMENTATION,
    "sufficient repository authority": CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    "sufficient-repository-authority": CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    "sufficient_repository_authority": CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    "sufficient authority": CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    "repository authority": CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY,
    "uncertain product": CATEGORY_UNCERTAIN_PRODUCT,
    "uncertain-product": CATEGORY_UNCERTAIN_PRODUCT,
    "uncertain_product": CATEGORY_UNCERTAIN_PRODUCT,
    "uncertain product work": CATEGORY_UNCERTAIN_PRODUCT,
    "design": CATEGORY_DESIGN,
    "research": CATEGORY_RESEARCH,
    "security": CATEGORY_SECURITY,
    "security work": CATEGORY_SECURITY,
    "unfamiliar technical": CATEGORY_UNFAMILIAR_TECHNICAL,
    "unfamiliar-technical": CATEGORY_UNFAMILIAR_TECHNICAL,
    "unfamiliar_technical": CATEGORY_UNFAMILIAR_TECHNICAL,
    "unfamiliar technical work": CATEGORY_UNFAMILIAR_TECHNICAL,
    "unfamiliar-technical work": CATEGORY_UNFAMILIAR_TECHNICAL,
}


def _normalize_category(raw: Any) -> str:
    if not isinstance(raw, str):
        raise TypeError(f"category must be str, got {type(raw).__name__}")
    cleaned = raw.strip().lower()
    # collapse interior whitespace
    cleaned = " ".join(cleaned.split())
    canonical: str | None = None
    if cleaned in _ALIASES:
        canonical = _ALIASES[cleaned]
    else:
        # try underscore-normalised form
        underscored = cleaned.replace("-", "_").replace(" ", "_")
        # collapse duplicate underscores
        while "__" in underscored:
            underscored = underscored.replace("__", "_")
        if underscored in ALL_CATEGORIES:
            canonical = underscored
        elif cleaned in ALL_CATEGORIES:
            canonical = cleaned
    if canonical is None:
        raise ValueError(f"unknown doctrine category: {raw!r}")
    if canonical != cleaned:
        # Non-canonical alias resolved: warn so callers migrate to the
        # canonical spelling before alias support is removed by a
        # successor package. The canonical form itself never warns.
        warnings.warn(
            f"doctrine category alias {raw!r} is deprecated; use "
            f"{canonical!r} instead. Alias resolution will be removed by "
            "a successor package.",
            DeprecationWarning,
            stacklevel=2,
        )
    return canonical


# ---------------------------------------------------------------------------
# Decision type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """Result of the trigger policy: whether to query the corpus and why."""

    should_trigger: bool
    reason: str
    category: str
    # Back-compat alias so callers can use either name.
    @property
    def trigger(self) -> bool:  # pragma: no cover - trivial alias
        return self.should_trigger

    @property
    def should_skip(self) -> bool:
        return not self.should_trigger

    @property
    def skip(self) -> bool:
        return not self.should_trigger


# Alias for callers that expect TriggerDecision
TriggerDecision = Decision


def decide(category: str, doctrine_could_change_decision: bool) -> Decision:
    """Pure, deterministic trigger decision.

    Parameters
    ----------
    category:
        Doctrine category of the work at hand. Accepts any canonical or
        human-readable alias (e.g. ``"known defect"``, ``"known_defect"``,
        ``"known-defect"``). Resolving a non-canonical alias emits a
        ``DeprecationWarning`` naming the canonical replacement.
    doctrine_could_change_decision:
        Whether existing doctrine could materially change the decision.
        When ``False``, even trigger-eligible categories skip. Must be a
        ``bool``.

    Returns
    -------
    Decision
        ``should_trigger`` / ``trigger`` with a non-empty ``reason`` and the
        normalised ``category``.
    """
    if not isinstance(doctrine_could_change_decision, bool):
        raise TypeError(
            "doctrine_could_change_decision must be bool, got "
            f"{type(doctrine_could_change_decision).__name__}"
        )
    material = doctrine_could_change_decision

    normalized = _normalize_category(category)

    if normalized in _SKIP_CATEGORIES:
        reason = (
            f"{normalized}: skip — doctrine cannot materially change the decision "
            f"(known defect / accepted parity / routine implementation / "
            f"sufficient repository authority always skips)"
        )
        return Decision(should_trigger=False, reason=reason, category=normalized)

    if normalized in _TRIGGER_CATEGORIES:
        if material:
            reason = (
                f"{normalized}: trigger — doctrine could materially change the "
                f"decision, corpus must be consulted"
            )
            return Decision(should_trigger=True, reason=reason, category=normalized)
        reason = (
            f"{normalized}: skip — doctrine could not materially change the "
            f"decision (materiality gate closed)"
        )
        return Decision(should_trigger=False, reason=reason, category=normalized)

    # Defensive: unknown category (should have raised above). Fail closed.
    reason = f"{normalized}: skip — unknown category, fail closed"
    return Decision(should_trigger=False, reason=reason, category=normalized)


# ---------------------------------------------------------------------------
# Retrieval record — populated AFTER a retrieval, if any.
# ---------------------------------------------------------------------------


@dataclass
class RetrievalRecord:
    """Evidence of what retrieval did (or did not do) after the decision.

    Fields mirror the future planner integration's provenance record:

    * ``trigger_reason`` — why ``decide`` triggered (the Decision.reason).
    * ``category`` — normalised doctrine category at decision time.
    * ``query`` — lexical query sent to the corpus, or ``None`` if not queried.
    * ``cited_chunks`` — chunk paths cited after retrieval, or ``None`` if not
      queried; ``[]`` means queried but zero hits. Always distinguish the two.
    * ``confidence`` — retrieval confidence score, or ``None`` if not queried.
    * ``staleness`` — staleness indicator (e.g. age or staleness label), or
      ``None`` if not queried / unknown.
    * ``plan_changed`` — whether the evidence changed the plan, or ``None`` if
      not yet determined / not queried.

    Neither ``None`` (not queried) nor ``[]`` (zero hits) may be collapsed
    into a claim that the corpus has no relevant knowledge. No method on this
    type infers that claim.
    """

    trigger_reason: str | None = None
    category: str | None = None
    query: str | None = None
    cited_chunks: list[str] | None = None
    confidence: float | None = None
    staleness: Any | None = None
    plan_changed: bool | None = None

    # Back-compat alias: some callers may use cited_chunk_paths.
    @property
    def cited_chunk_paths(self) -> list[str] | None:
        return self.cited_chunks

    @cited_chunk_paths.setter
    def cited_chunk_paths(self, value: list[str] | None) -> None:
        self.cited_chunks = value

    def __post_init__(self) -> None:
        # Normalise category if provided.
        if self.category is not None:
            try:
                self.category = _normalize_category(self.category)
            except (ValueError, TypeError):
                # Keep raw for debugging; validation is not the record's job.
                pass
        # Construction rule: 'not queried' vs 'queried, zero hits' must be
        # distinguishable and never conflated.
        if self.query is None:
            if self.cited_chunks is not None:
                raise ValueError("cited_chunks must be None when query is None (not queried)")
            if self.confidence is not None:
                raise ValueError("confidence must be None when not queried")
            # staleness and plan_changed may remain None; they are not
            # retrieval results per se.
        else:
            if self.cited_chunks is None:
                raise ValueError("cited_chunks must be a list (possibly empty) when query is set")
            if not isinstance(self.cited_chunks, list):
                raise ValueError("cited_chunks must be a list when query is set")

    @property
    def is_queried(self) -> bool:
        return self.query is not None

    @property
    def is_not_queried(self) -> bool:
        return self.query is None

    @property
    def has_hits(self) -> bool:
        return self.cited_chunks is not None and len(self.cited_chunks) > 0

    @property
    def has_zero_hits(self) -> bool:
        return self.cited_chunks is not None and len(self.cited_chunks) == 0

    @classmethod
    def not_queried(
        cls,
        *,
        trigger_reason: str | None = None,
        category: str | None = None,
    ) -> "RetrievalRecord":
        """Factory for the 'not yet queried' state."""
        return cls(
            trigger_reason=trigger_reason,
            category=category,
            query=None,
            cited_chunks=None,
            confidence=None,
            staleness=None,
            plan_changed=None,
        )

    @classmethod
    def queried(
        cls,
        query: str,
        cited_chunks: list[str],
        *,
        trigger_reason: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
        staleness: Any | None = None,
        plan_changed: bool | None = None,
    ) -> "RetrievalRecord":
        """Factory for the 'queried' state (hits may be empty)."""
        return cls(
            trigger_reason=trigger_reason,
            category=category,
            query=query,
            cited_chunks=list(cited_chunks),
            confidence=confidence,
            staleness=staleness,
            plan_changed=plan_changed,
        )


# Back-compat alias
CorpusRetrievalRecord = RetrievalRecord

__all__ = [
    "CATEGORY_KNOWN_DEFECT",
    "CATEGORY_ACCEPTED_PARITY",
    "CATEGORY_ROUTINE_IMPLEMENTATION",
    "CATEGORY_SUFFICIENT_REPOSITORY_AUTHORITY",
    "CATEGORY_UNCERTAIN_PRODUCT",
    "CATEGORY_DESIGN",
    "CATEGORY_RESEARCH",
    "CATEGORY_SECURITY",
    "CATEGORY_UNFAMILIAR_TECHNICAL",
    "ALL_CATEGORIES",
    "Decision",
    "TriggerDecision",
    "RetrievalRecord",
    "CorpusRetrievalRecord",
    "decide",
]
