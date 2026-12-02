"""Shared Product-projection core.

One Build-state ladder, one repository serializer, one limit parser, one
error base class, and the shared claim/proof-level helpers consumed by
``work_product``, ``build_product``, and ``library_product``. Dependency-light
by design: stdlib plus ``agentos.transitions`` only. This module must never
import the three product modules, and must never import ``agentos.service`` -
the product modules keep their own service imports.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import transitions as workflow


# --- Errors -----------------------------------------------------------------

class ProductError(ValueError):
    """One error shape for every product-projection facade.

    Each module defines its own subclass (``WorkProductError`` etc.) so
    callers outside this dedupe - HTTP routes, native-proof tooling, pinned
    characterization tests - keep catching a module-specific exception type,
    but the code/detail behavior lives here exactly once.
    """

    def __init__(self, code: str, detail: object) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


# --- Limit parsing ------------------------------------------------------

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


def parse_limit(
    value: object, *, error: type[ProductError], code: str,
    default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT,
) -> int:
    """The one bounded-limit parser shared by every list endpoint."""
    from . import policy
    if maximum == MAX_LIMIT:
        maximum = policy.get_int('limits.product_page_max')
    if default == DEFAULT_LIMIT:
        default = policy.get_int('limits.product_page_default')
    default = min(default, maximum)
    if value in (None, ""):
        return default
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise error(code, f"limit must be 1..{maximum}") from None
    if not 1 <= limit <= maximum:
        raise error(code, f"limit must be 1..{maximum}")
    return limit


# --- Repository serializer ------------------------------------------------

REPOSITORY_ROOT_LIMIT = 1000
REPOSITORY_SLUG_LIMIT = 240


def _bounded_text(value: object, limit: int) -> str:
    text = str(value or "").strip()
    return text[:limit] if text else ""


def repository(root: object = "", slug: object = "") -> dict[str, str | None]:
    """The one repository shape: bounded root/slug, slug derived from root
    when absent, missing fields reported as ``None`` rather than ``""``."""
    root_text = _bounded_text(root, REPOSITORY_ROOT_LIMIT)
    slug_text = _bounded_text(slug, REPOSITORY_SLUG_LIMIT)
    if not slug_text and root_text:
        slug_text = Path(root_text.rstrip("/")).name
    return {"root": root_text or None, "slug": slug_text or None}


# --- Build-state ladder ------------------------------------------------

BUILDING = "building"
NEEDS_YOU = "needs_you"
READY_TO_REVIEW = "ready_to_review"
FINISHED = "finished"
COULD_NOT_FINISH = "couldnt_finish"
STOPPED = "stopped"

PRODUCT_STATES = (
    BUILDING, NEEDS_YOU, READY_TO_REVIEW, FINISHED, COULD_NOT_FINISH, STOPPED,
)

BUILD_STATE_LABELS = {
    BUILDING: "Building",
    NEEDS_YOU: "Needs you",
    READY_TO_REVIEW: "Ready to review",
    FINISHED: "Finished",
    COULD_NOT_FINISH: "Couldn’t finish",
    STOPPED: "Stopped",
}


class ProductDataHealthWarning(RuntimeWarning):
    """An impossible or incomplete legacy product-projection fact set."""


def resolve_open_decisions(
    decisions: Iterable[Mapping[str, Any]], *,
    is_superseded: Callable[[str], bool] | None = None,
) -> dict[str, Mapping[str, Any]]:
    """Index resolved live open Decisions by Mission.

    Callers provide the live open set from the service and the graph-specific
    supersession predicate. Answered and stale Decisions are absent from the
    live set; graph-superseded Decisions are removed here before any product
    surface can interpret them as owner attention.
    """
    by_mission: dict[str, Mapping[str, Any]] = {}
    for decision in decisions:
        if not isinstance(decision, Mapping):
            continue
        decision_id = str(decision.get("decision_id") or "")
        mission_id = str(decision.get("mission_id") or "")
        if (not decision_id or not mission_id
                or is_superseded is not None
                and is_superseded(decision_id)):
            continue
        by_mission.setdefault(mission_id, decision)
    return by_mission


def build_state(
    *, raw_state: object, displayed_state: object = None,
    merged: object = False,
    open_decision: Mapping[str, Any] | None = None,
) -> str:
    """The one Build-state ladder: six canonical states, priority-ordered.

    ``open_decision`` is a resolved live service fact, never a raw lifecycle
    inference. A legacy SPEC_READY row without its expected approval Decision
    remains visible as Building and emits a data-health report instead of
    manufacturing owner attention.
    """
    raw = str(raw_state or "").upper()
    displayed = str(
        displayed_state if displayed_state not in (None, "") else raw_state
        or "").upper()
    if "MERGED" in (raw, displayed) or merged is True:
        return FINISHED
    if ("SUPERSEDED" in (raw, displayed)
            or workflow.CANCELLED in (raw, displayed)):
        return STOPPED
    if open_decision is not None:
        return NEEDS_YOU
    if raw == workflow.SPEC_READY:
        warnings.warn(
            "product projection data health: SPEC_READY has no live open "
            "approval Decision",
            ProductDataHealthWarning,
            stacklevel=2,
        )
    if raw == workflow.DRAFT_READY:
        return READY_TO_REVIEW
    if raw in (workflow.FAILED, workflow.RECOVERY_REQUIRED):
        return COULD_NOT_FINISH
    return BUILDING


# --- Proof / claim projection -------------------------------------------

_CLAIM_STATUSES = frozenset(
    {"confirmed", "failed", "not_recorded", "not_applicable"})


def claim_status(claims: Mapping[str, Any] | None, name: str) -> str:
    """Read one named claim's status, never leaking an unrecognized value."""
    claim = claims.get(name) if isinstance(claims, Mapping) else None
    status = claim.get("status") if isinstance(claim, Mapping) else None
    return str(status) if status in _CLAIM_STATUSES else "not_recorded"


def claim_levels(
    claims: Mapping[str, Any] | None,
    levels: Iterable[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    """Project ``(key, label, claim_name)`` triples into proof-level rows."""
    return [
        {"key": key, "label": label, "status": claim_status(claims, claim_name)}
        for key, label, claim_name in levels
    ]
