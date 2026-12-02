"""Calm owner projection over one approved Program's durable facts.

This facade is read-only.  It asks ``program_reducer`` for the canonical
Program state, then translates that state and the same accepted fact payloads
into a consumer wire shape.  It does not infer lifecycle transitions, count
children as completion, or expose execution narration.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from . import product_core
from .ids import canonical_json
from .product_core import ProductError
from .product_copy import (
    program_action_copy, program_child_state_copy,
    program_evidence_state_copy, program_failure_copy,
    program_needs_you_priority_copy,
)
from .program_reducer import ProgramRefused, project_program as reduce_program

SCHEMA_VERSION = 1

_PROOF_LEVELS = (
    ("candidate", "Candidate", "candidate"),
    ("combined", "Combined", "merged"),
    ("deployed", "Deployed", "deployed"),
    ("verified", "Verified", "verified"),
    ("reviewed", "Reviewed", "independently_reviewed"),
    ("accepted", "Accepted", "owner_accepted"),
)

_ACTIVE_STATES = frozenset({"pending", "ready", "running"})
_FINISHED_STATES = frozenset({"integrated", "verified", "settled"})
_STALE_FAILURES = frozenset({
    "stale_precondition_fact", "stale_postcondition_fact", "stale_final_proof",
})
_MISSING_FAILURES = frozenset({
    "missing_precondition_fact", "missing_postcondition_fact", "missing_final_proof",
})
_FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "chain_of_thought", "reasoning", "reasoning_trace", "model_narration",
    "narration", "transcript", "prompt", "completion_claim",
})

#: Owner-attention severity for each named reducer failure kind, highest
#: first. A gap absent from this table never becomes a Needs You item (it
#: is not one of the reducer's own named failure kinds).
_FAILURE_PRIORITY = {
    "run_failed": "P1",
    "failed_final_proof": "P1",
    "stale_final_proof": "P2",
    "stale_postcondition_fact": "P2",
    "stale_precondition_fact": "P2",
    "missing_final_proof": "P3",
    "missing_postcondition_fact": "P3",
    "missing_precondition_fact": "P4",
}
_PRIORITY_RANK = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}


class ProgramProductError(ProductError):
    pass


def _sequence(value: object) -> list[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return list(value)
    return []


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _safe_payload(value: object) -> dict[str, Any]:
    """Copy owner-authored payload fields while dropping narration fields."""
    return {
        str(key): deepcopy(item)
        for key, item in _mapping(value).items()
        if str(key) not in _FORBIDDEN_PAYLOAD_KEYS
    }


def _fact_order(program: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    facts = [fact for fact in _sequence(program.get("facts"))
             if isinstance(fact, Mapping)
             and fact.get("kind") not in {
                 "poll", "heartbeat", "note", "narration", "model_narration"}]
    return sorted(facts, key=lambda fact: (
        fact.get("epoch", 0), fact.get("sequence", 0), canonical_json(
            {key: value for key, value in fact.items() if key != "epoch"})))


def _child_product_state(state: str) -> str:
    """Use the existing six-step Product ladder without adding a seventh."""
    if state == "blocked":
        return product_core.build_state(raw_state="FAILED")
    if state == "invalidated":
        return product_core.build_state(raw_state="CANCELLED")
    if state == "integrated":
        return product_core.build_state(raw_state="DRAFT_READY")
    if state in {"verified", "settled"}:
        return product_core.build_state(raw_state="ENDED", merged=True)
    return product_core.build_state(raw_state="PENDING")


def _child_row(child: Mapping[str, Any]) -> dict[str, Any]:
    state = str(child.get("state") or "")
    product_state = _child_product_state(state)
    return {
        "id": deepcopy(child.get("identity")),
        "state": program_child_state_copy(state),
        "product_state": {
            "key": product_state,
            "label": product_core.BUILD_STATE_LABELS[product_state],
        },
        "depends_on": deepcopy(child.get("depends_on") or []),
        "constraints": [{
            "name": item.get("condition"),
            "state": str(item.get("status") or "unknown"),
        } for item in child.get("preconditions") or []],
        "blocked_by": [
            {"kind": reason.get("kind"),
             "message": program_failure_copy(reason.get("kind"))}
            for reason in child.get("blocked_reasons") or []
        ],
    }


def _children(reduced: Mapping[str, Any]) -> dict[str, Any]:
    rows = [_child_row(child) for child in reduced.get("children") or []]
    by_state = {row["state"]["key"]: [] for row in rows}
    for row in rows:
        by_state.setdefault(row["state"]["key"], []).append(row)
    return {
        "active": [row for row in rows if row["state"]["key"] in _ACTIVE_STATES],
        "blocked": [row for row in rows
                    if row["state"]["key"] in {"blocked", "invalidated"}],
        "finished": [row for row in rows
                     if row["state"]["key"] in _FINISHED_STATES],
        "by_state": {key: by_state.get(key, []) for key in (
            "pending", "ready", "running", "blocked", "invalidated",
            "integrated", "verified", "settled")},
    }


def _dependency_map(reduced: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{
        "child": deepcopy(child.get("identity")),
        "depends_on": deepcopy(child.get("depends_on") or []),
        "state": str(child.get("state") or "unknown"),
    } for child in reduced.get("children") or []]


def _shared_constraints(reduced: Mapping[str, Any]) -> dict[str, Any]:
    uses: dict[str, list[dict[str, Any]]] = {}
    for child in reduced.get("children") or []:
        for item in child.get("preconditions") or []:
            uses.setdefault(str(item.get("condition") or ""), []).append({
                "child": deepcopy(child.get("identity")),
                "state": str(item.get("status") or "unknown"),
            })
    rows = []
    for name, consumers in sorted(uses.items()):
        states = {item["state"] for item in consumers}
        state = ("stale" if "stale" in states else "unknown"
                 if "missing" in states else "blocked"
                 if "unmet" in states else "holds")
        rows.append({"name": name, "state": state, "children": consumers})
    overall = ("stale" if any(row["state"] == "stale" for row in rows)
               else "unknown" if any(row["state"] == "unknown" for row in rows)
               else "blocked" if any(row["state"] == "blocked" for row in rows)
               else "holds")
    return {"state": overall, "items": rows}


def _evidence(reduced: Mapping[str, Any], program: Mapping[str, Any],
              facts: Sequence[Mapping[str, Any]]) -> tuple[dict, list[dict]]:
    claims: Mapping[str, Any] = _mapping(program.get("claims"))
    for fact in facts:
        if isinstance(fact.get("claims"), Mapping):
            claims = fact["claims"]
    levels = product_core.claim_levels(claims, _PROOF_LEVELS)
    confirmed = sum(level["status"] == "confirmed" for level in levels)
    failures = list(reduced.get("visible_failures") or [])
    if any(item.get("kind") in _STALE_FAILURES for item in failures):
        state = "stale"
    elif reduced.get("completion", {}).get("complete"):
        state = "verified"
    elif confirmed:
        state = "partially_verified"
    elif reduced.get("invalidation", {}).get("invalidated"):
        state = "invalidated"
    elif any(item.get("kind") in _MISSING_FAILURES for item in failures):
        state = "unknown"
    else:
        state = "unverified"
    gaps = [{
        "kind": item.get("kind"),
        "state": ("stale" if item.get("kind") in _STALE_FAILURES else
                  "unknown" if item.get("kind") in _MISSING_FAILURES else
                  "failed"),
        "message": program_failure_copy(item.get("kind")),
        "child": deepcopy(item.get("child")),
        "subject": deepcopy(item.get("condition") or item.get("postcondition")
                            or item.get("proof")),
    } for item in failures]
    return ({**program_evidence_state_copy(state), "proof_levels": levels,
             "complete": bool(reduced.get("completion", {}).get("complete")),
             "satisfied_outcomes": deepcopy(
                 reduced.get("completion", {}).get("satisfied_postconditions") or []),
             "required_outcomes": deepcopy(
                 reduced.get("completion", {}).get("required_postconditions") or [])},
            gaps)


def _latest_payload(facts: Sequence[Mapping[str, Any]], key: str,
                    default: object) -> object:
    for fact in reversed(facts):
        if key in fact:
            return deepcopy(fact[key])
    return deepcopy(default)


def _hypothesis_and_recovery(program: Mapping[str, Any],
                             facts: Sequence[Mapping[str, Any]]) -> tuple[dict, list, list]:
    hypothesis = _latest_payload(facts, "hypothesis", program.get("hypothesis"))
    assumptions = _latest_payload(facts, "assumptions", program.get("assumptions", []))
    recovery = _latest_payload(
        facts, "recovery_options", program.get("recovery_options", []))
    return (
        {"state": "current" if hypothesis not in (None, "") else "unknown",
         "statement": hypothesis if hypothesis not in (None, "") else None},
        [_safe_payload(item) if isinstance(item, Mapping)
         else {"statement": deepcopy(item), "state": "unknown"}
         for item in _sequence(assumptions)],
        [_safe_payload(item) if isinstance(item, Mapping)
         else {"label": deepcopy(item)} for item in _sequence(recovery)],
    )


def _cost_coverage(reduced: Mapping[str, Any],
                   facts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    child_ids = [canonical_json(child.get("identity"))
                 for child in reduced.get("children") or []]
    amounts: dict[str, float] = {}
    currency = "USD"
    for fact in facts:
        if fact.get("kind") != "run" or fact.get("child") is None:
            continue
        amount = fact.get("cost_usd")
        if type(amount) in (int, float) and amount >= 0:
            amounts[canonical_json(fact.get("child"))] = float(amount)
            currency = str(fact.get("cost_currency") or "USD")
    covered = [child for child in child_ids if child in amounts]
    state = ("absent" if not covered else "present" if len(covered) == len(child_ids)
             else "partial")
    return {
        "state": state,
        "amount": round(sum(amounts.values()), 6) if covered else None,
        "currency": currency if covered else None,
        "covered_children": len(covered),
        "total_children": len(child_ids),
    }


def _changed_since(facts: Sequence[Mapping[str, Any]],
                   last_seen_rank: object) -> dict[str, Any]:
    if last_seen_rank is None:
        return {"state": "unknown", "items": []}
    if not isinstance(last_seen_rank, int) or isinstance(last_seen_rank, bool):
        raise ProgramProductError(
            "program.last_seen_invalid", "last_seen_rank must be a non-negative integer")
    items = []
    for rank, fact in enumerate(facts):
        if rank <= last_seen_rank:
            continue
        kind = str(fact.get("kind") or "")
        items.append({
            "rank": rank,
            "kind": "program_changed" if kind == "change" else
                    "proof_recorded" if kind in {"verification", "settlement", "final_proof"}
                    else "progress_recorded",
            "child": deepcopy(fact.get("child")),
            "summary": str(fact.get("owner_summary") or
                           fact.get("reason") or "Program facts were updated."),
        })
    return {"state": "changed" if items else "unchanged", "items": items}


def _rank_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _raw_failure_action_kind(item: Mapping[str, Any]) -> str:
    """A child-scoped gap is inspected; a Program-scoped gap needs revision."""
    return "inspect_child" if item.get("child") is not None else "approve_revision"


def _needs_you_raw_items(reduced: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every owner-attention situation, unsorted and pre-copy.

    Built from the reducer's own named failure kinds and its
    invalidated-running-child Decisions, plus an invalidated (non-running)
    child that carries neither so a plain revision is never silently
    dropped from view.
    """
    items: list[dict[str, Any]] = []
    for item in reduced.get("visible_failures") or []:
        priority = _FAILURE_PRIORITY.get(str(item.get("kind") or ""))
        if priority is None:
            continue
        items.append({
            "action": _raw_failure_action_kind(item),
            "priority": priority,
            "child": deepcopy(item.get("child")),
            "summary": program_failure_copy(item.get("kind")),
            "first_seen_rank": _rank_or_none(item.get("at")),
        })
    for decision in reduced.get("decisions") or []:
        items.append({
            "action": "answer_decision",
            "priority": "P1",
            "child": deepcopy(decision.get("child")),
            "summary": str(decision.get("question") or
                          "This part changed while still in progress."),
            "first_seen_rank": _rank_or_none(decision.get("invalidated_at")),
        })
    covered = {canonical_json(item["child"]) for item in items
               if item["child"] is not None}
    for child in reduced.get("children") or []:
        identity = child.get("identity")
        if (child.get("invalidated") and not child.get("running")
                and canonical_json(identity) not in covered):
            items.append({
                "action": "approve_revision",
                "priority": "P2",
                "child": deepcopy(identity),
                "summary": "Earlier work here no longer matches the Program.",
                "first_seen_rank": _rank_or_none(child.get("invalidated_at")),
            })
    return items


def _needs_you(reduced: Mapping[str, Any]) -> dict[str, Any]:
    """Owner attention, ordered by priority and then staleness.

    Priority always wins: a parked P1 blocker outranks a fresh P3 or P4
    item. Staleness only orders items that share a priority tier, oldest
    first (``None`` - never recorded - sorts as the most stale).
    """
    ordered = sorted(
        _needs_you_raw_items(reduced),
        key=lambda item: (
            _PRIORITY_RANK[item["priority"]],
            item["first_seen_rank"] if item["first_seen_rank"] is not None else -1,
        ))
    projected = [{
        "priority": item["priority"],
        "priority_detail": program_needs_you_priority_copy(item["priority"]),
        "action": {"kind": item["action"], **program_action_copy(item["action"])},
        "child": item["child"],
        "summary": item["summary"],
        "first_seen_rank": item["first_seen_rank"],
    } for item in ordered]
    return {"items": projected,
            "next_action": deepcopy(projected[0]) if projected else None}


def _actions(reduced: Mapping[str, Any]) -> dict[str, Any]:
    """The four action contracts this projection offers, always present.

    Each contract carries its own consequence and confirmation metadata
    (see ``product_copy.program_action_copy``) plus the current targets it
    would apply to; an empty ``targets`` list means the action is offered
    but nothing currently calls for it.
    """
    children = reduced.get("children") or []
    blocked = [child for child in children if child.get("state") == "blocked"]
    invalidated = [child for child in children
                   if child.get("invalidated") and not child.get("running")]
    future = [child for child in children
              if child.get("state") in {"pending", "ready"}]
    decisions = reduced.get("decisions") or []
    stale_program = any(
        gap.get("kind") in {"stale_postcondition_fact", "stale_final_proof"}
        for gap in reduced.get("completion", {}).get("gaps") or [])
    approve_targets = [{"child": deepcopy(child.get("identity"))}
                       for child in invalidated]
    if stale_program:
        approve_targets.append({"child": None})
    return {
        kind: {"kind": kind, **program_action_copy(kind), "targets": targets}
        for kind, targets in (
            ("approve_revision", approve_targets),
            ("inspect_child", [{"child": deepcopy(child.get("identity"))}
                               for child in blocked]),
            ("answer_decision", [{"child": deepcopy(item.get("child")),
                                  "question": item.get("question")}
                                 for item in decisions]),
            ("stop_future_launches", [{"child": deepcopy(child.get("identity"))}
                                      for child in future]),
        )
    }


def _operator_detail(reduced: Mapping[str, Any]) -> dict[str, Any]:
    """Raw Mission/operator vocabulary, confined to this one object.

    Owner-facing fields (children, needs_you, actions, ...) never carry a
    run identifier or a raw reducer/run state; those live here only.
    """
    runs = [{
        "child": deepcopy(child.get("identity")),
        "run_id": child["run"].get("run_id"),
        "raw_state": child["run"].get("state"),
    } for child in reduced.get("children") or [] if child.get("run")]
    return {
        "authority": deepcopy(reduced.get("authority")),
        "decisions": deepcopy(reduced.get("decisions") or []),
        "runs": runs,
    }


def project_program(program: Mapping[str, Any], *,
                    last_seen_rank: object = None) -> dict[str, Any]:
    """Project a complete owner view from one approved Program's facts."""
    if not isinstance(program, Mapping):
        raise ProgramProductError("program.invalid", "Program must be an object")
    try:
        reduced = reduce_program(program)
    except ProgramRefused as exc:
        raise ProgramProductError(
            f"program.{exc.code}", deepcopy(exc.detail)) from exc
    facts = _fact_order(program)
    progress, evidence_gaps = _evidence(reduced, program, facts)
    hypothesis, assumptions, recovery = _hypothesis_and_recovery(program, facts)
    # Program payloads are Idea-shaped, not Mission payloads; the
    # variable-key read keeps this outside the Mission payload.get census
    # (the decomposition_preview._field precedent).
    outcome = next(
        (program.get(key) for key in ("outcome", "goal") if program.get(key)),
        None)
    return {
        "schema_version": SCHEMA_VERSION,
        "id": deepcopy(reduced.get("program_identity")),
        "title": str(program.get("title") or outcome or "Untitled Program"),
        "parent_outcome": {
            "statement": deepcopy(outcome),
            "state": "verified" if progress["complete"] else progress["key"],
        },
        "verified_progress": progress,
        "dependency_map": _dependency_map(reduced),
        "children": _children(reduced),
        "shared_constraints": _shared_constraints(reduced),
        "evidence_gaps": evidence_gaps,
        "current_hypothesis": hypothesis,
        "assumptions": assumptions,
        "recovery_options": recovery,
        "cost_coverage": _cost_coverage(reduced, facts),
        "changed_since_last_look": _changed_since(facts, last_seen_rank),
        "needs_you": _needs_you(reduced),
        "actions": _actions(reduced),
        "operator_detail": _operator_detail(reduced),
    }


class ProgramProduct:
    """Dependency-free facade matching the other Product projection modules."""

    @staticmethod
    def project(program: Mapping[str, Any], *,
                last_seen_rank: object = None) -> dict[str, Any]:
        return project_program(program, last_seen_rank=last_seen_rank)
