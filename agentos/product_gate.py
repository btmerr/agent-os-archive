"""Proportional product-planning gate.

A Mission/Idea payload may carry a `product_gate` block declaring how it
earns the right to advance: mechanically FAST_LANE (a known defect or
previously accepted parity work — each evidenced by an existing Decision or
Evidence graph node, never a free-text claim) or GATED, meaning the change is
consequential and needs a complete Product Decision Frame plus a linked
owner-authority Decision answered 'approve' before it may proceed.

`evaluate` is pure given its inputs (the payload and the graph's current
state): it never mutates the graph and always returns the same `GateResult`
for the same payload against the same graph contents. A payload with no
`product_gate` block at all is out of scope for this module — callers decide
whether the axis applies; once a payload engages it, evaluation is
fail-closed: missing or unrecognized shapes classify GATED and blocked.

Callers (agentos/oracle/planner.py, agentos/brain.py) reuse this one
function so the Oracle path and the operator-brain path enforce an
identical rule.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

from typing import Mapping, Sequence

FAST_LANE = "FAST_LANE"
GATED = "GATED"

KNOWN_DEFECT = "known_defect"
ACCEPTED_PARITY = "accepted_parity"
CONSEQUENTIAL = "consequential"
UNCLASSIFIABLE = "unclassifiable"

#: The four labels a Product Decision Frame's evidence entries must carry.
EVIDENCE_LABELS = frozenset({"Observed", "Reported", "Inferred", "Unknown"})


class GateResult:
    """One classification outcome: a lane, the mechanical reason, and any
    frame-completeness problems (empty when the frame is complete or was
    never required)."""

    __slots__ = ("lane", "reason", "problems")

    def __init__(self, lane: str, reason: str, problems: Sequence[str] = ()):
        self.lane = lane
        self.reason = reason
        self.problems = tuple(problems)

    @property
    def blocked(self) -> bool:
        """GATED with unresolved problems is the one blocking outcome;
        FAST_LANE and frame-complete GATED both proceed."""
        return self.lane == GATED and bool(self.problems)

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, GateResult)
                and (self.lane, self.reason, self.problems)
                == (other.lane, other.reason, other.problems))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"GateResult({self.lane!r}, {self.reason!r}, {self.problems!r})"


def _node(graph, node_id: object):
    if graph is None or not isinstance(node_id, str) or not node_id:
        return None
    try:
        return graph.get(node_id)
    except Exception:
        return None


def _approved_decision(graph, decision_id: object) -> bool:
    """A Decision node offering 'approve', answered 'approve'. Reuses the
    existing Decision/Answer node types and `answers` edge exactly — no new
    graph shape. Withdrawn/absent answers never count."""
    decision = _node(graph, decision_id)
    if decision is None or decision.type != "Decision":
        return False
    if "approve" not in (decision.payload.get("options") or []):
        return False
    return any(
        answer.type == "Answer" and answer.payload.get("choice") == "approve"
        for _, answer in graph.neighbors(
            decision.id, edge_type="answers", direction="in")
    )


def _defect_evidenced(graph, evidence_id: object) -> bool:
    """A pre-existing failing Evidence node: the mechanical known-defect
    signal (reuses the existing Evidence node type)."""
    evidence = _node(graph, evidence_id)
    return (evidence is not None and evidence.type == "Evidence"
            and evidence.payload.get("passed") is False)


def _valid_evidence_entries(entries: object) -> bool:
    if not isinstance(entries, list) or not entries:
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            return False
        if entry.get("label") not in EVIDENCE_LABELS:
            return False
        if not str(entry.get("statement") or "").strip():
            return False
    return True


def _valid_statement_entries(entries: object, *, allow_empty: bool) -> bool:
    if not isinstance(entries, list):
        return False
    if not entries:
        return allow_empty
    return all(
        isinstance(entry, Mapping) and str(entry.get("statement") or "").strip()
        for entry in entries
    )


def validate_frame(frame: object) -> list[str]:
    """Structural completeness of a Product Decision Frame.

    An empty return means the frame is complete: at least one settled-by-
    owner fact, an (possibly empty) list of open decisions, and at least one
    evidence entry, each carrying a valid Observed/Reported/Inferred/Unknown
    label. Owner-authority approval is checked separately by the caller,
    since it is not part of the frame's own shape.
    """
    if not isinstance(frame, Mapping):
        return ["invalid:frame"]
    problems: list[str] = []
    if not _valid_statement_entries(frame.get("settled_by_owner"), allow_empty=False):
        problems.append("invalid:settled_by_owner")
    if not _valid_statement_entries(frame.get("open_decisions"), allow_empty=True):
        problems.append("invalid:open_decisions")
    if not _valid_evidence_entries(frame.get("evidence")):
        problems.append("invalid:evidence")
    return problems


def evaluate(payload: object, *, graph=None) -> GateResult:
    """Classify a payload's `product_gate` block and, for a gated one,
    validate its attached frame plus owner-authority approval.

    Fails closed: any input that is not a mapping, or carries no (or an
    unrecognized) `product_gate` block, classifies GATED/unclassifiable and
    blocked. This is the module's own defensive contract; whether a caller
    invokes it at all for a given payload is a separate wiring decision.
    """
    if not isinstance(payload, Mapping):
        return GateResult(GATED, UNCLASSIFIABLE, ["invalid:payload"])
    gate = payload.get("product_gate")
    if not isinstance(gate, Mapping):
        return GateResult(GATED, UNCLASSIFIABLE, ["invalid:product_gate"])
    fast_lane = gate.get("fast_lane")
    if isinstance(fast_lane, Mapping):
        kind = fast_lane.get("kind")
        if kind == KNOWN_DEFECT and _defect_evidenced(
                graph, fast_lane.get("evidence_id")):
            return GateResult(FAST_LANE, KNOWN_DEFECT)
        if kind == ACCEPTED_PARITY and _approved_decision(
                graph, fast_lane.get("precedent_decision_id")):
            return GateResult(FAST_LANE, ACCEPTED_PARITY)
    frame = gate.get("frame")
    problems = validate_frame(frame)
    owner_authority_id = (
        frame.get("owner_authority_decision_id")
        if isinstance(frame, Mapping) else None)
    if not _approved_decision(graph, owner_authority_id):
        problems.append("missing:owner_authority")
    return GateResult(GATED, CONSEQUENTIAL, problems)


def project_gate_outcomes(graph) -> dict:
    """Read-side summary of recorded gate outcomes across Mission and Idea
    nodes that engaged the axis (carry a `product_gate` block).

    Read-only: reuses `evaluate` against the graph's current state and never
    writes anything. Nodes that never engaged the gate are not counted —
    this never invents a value for something unobserved.
    """
    fast_lane_by_reason = {KNOWN_DEFECT: 0, ACCEPTED_PARITY: 0}
    gated_passed = gated_blocked = 0
    missing_evidence_labels = missing_owner_authority = 0
    examined = 0
    from .storage.node_reads import select
    for node_type in ("Mission", "Idea"):
        for node in iter_select(graph, node_type):
            payload = node.payload
            if not isinstance(payload, Mapping) or "product_gate" not in payload:
                continue
            examined += 1
            result = evaluate(payload, graph=graph)
            if result.lane == FAST_LANE:
                fast_lane_by_reason[result.reason] = (
                    fast_lane_by_reason.get(result.reason, 0) + 1)
            elif result.blocked:
                gated_blocked += 1
                if "invalid:evidence" in result.problems:
                    missing_evidence_labels += 1
                if "missing:owner_authority" in result.problems:
                    missing_owner_authority += 1
            else:
                gated_passed += 1
    return {
        "examined": examined,
        "fast_laned": sum(fast_lane_by_reason.values()),
        "fast_lane_by_reason": fast_lane_by_reason,
        "gated": gated_passed + gated_blocked,
        "gated_passed": gated_passed,
        "gated_blocked": gated_blocked,
        "missing_evidence_labels": missing_evidence_labels,
        "missing_owner_authority": missing_owner_authority,
    }


__all__ = [
    "FAST_LANE", "GATED", "KNOWN_DEFECT", "ACCEPTED_PARITY", "CONSEQUENTIAL",
    "UNCLASSIFIABLE", "EVIDENCE_LABELS", "GateResult", "validate_frame",
    "evaluate", "project_gate_outcomes",
]
