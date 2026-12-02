"""Read-only per-mission bundle traversal.

Shared spine for graph projections that need one mission's full artifact
neighborhood (scoreboard, evidence pack). Walks asserted edges only and
never writes — bundles are a view, not a cache.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping

from .choices_auditor import CHOICES_AUDIT_SCHEMA
from .graph import Node
from .intent_trace import resolve_origin_idea, resolve_planning_conversation
from .projections import (
    MissionSettlement, MissionSettlementProjection, canonical_mission_rows,
)
from .usage import run_usage_head

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


@dataclass(frozen=True)
class RunBundle:
    run: Node
    events: list[Node]
    usage_event: Node | None
    evidence: list[Node]
    decision_ledger: Node | None
    choices_audit: Node | None
    reviews: list[Node]
    pull_requests: list[Node]


@dataclass(frozen=True)
class MissionBundle:
    mission: Node
    idea: Node | None
    conversation: Node | None
    decisions: list[tuple[Node, list[Node]]]
    runs: list[RunBundle]
    receipts: list[Node]
    # Appended with a default to preserve positional construction compatibility.
    events: list[Node] = field(default_factory=list)


def is_shadow_review(payload: Mapping) -> bool:
    """A non-binding shadow verdict, recorded for precision scoring only."""
    return payload.get("shadow") is True


def is_binding_review(payload: Mapping) -> bool:
    """The one selector every binding-review lookup goes through.

    A Review binds delivery only when it is the end-of-run gate verdict:
    mid-run checkpoints judge in-progress work, and shadow verdicts (from
    the now-retired shadow-review machinery, but still present on
    already-recorded Review nodes) are observational. Both are Review
    artifacts on the same run, so anything that reads "the review" must ask
    here rather than take the last one.
    """
    return not payload.get("checkpoint") and payload.get("shadow") is not True


EXECUTOR_DECISION_LEDGER_SCHEMA = "executor-decision-ledger.v1"


def executor_decision_ledger(evidence: list[Node]) -> Node | None:
    """Select the Run's recorded executor decision ledger, if one exists.

    Historical Runs legitimately have none. New writers are idempotent and
    produce exactly one, while the deterministic newest-node rule keeps this
    read side total even if an externally assembled historical graph contains
    duplicates.
    """
    return max(
        (
            node for node in evidence
            if node.payload.get("schema") == EXECUTOR_DECISION_LEDGER_SCHEMA
        ),
        key=lambda node: (node.created_at, node.id),
        default=None,
    )


def choices_audit(evidence: list[Node]) -> Node | None:
    """Select the newest recorded choices audit, if this Run has one."""
    return max(
        (
            node for node in evidence
            if node.payload.get("schema") == CHOICES_AUDIT_SCHEMA
        ),
        key=lambda node: (node.created_at, node.id),
        default=None,
    )


def verification_evidence(evidence: list[Node]) -> list[Node]:
    """Evidence carrying verification facts, excluding advisory roles."""
    advisory_schemas = {
        EXECUTOR_DECISION_LEDGER_SCHEMA, CHOICES_AUDIT_SCHEMA,
    }
    return [
        node for node in evidence
        if node.payload.get("schema") not in advisory_schemas
    ]


def all_receipts_by_run(graph: ProjectGraph, *, run_ids=None) -> dict[str, list[Node]]:
    """Every Receipt grouped by its payload["run"], for shared scans across
    missions. Deliberately unbounded — a capped scan would silently drop
    merge receipts and misreport outcomes."""
    grouped: dict[str, list[Node]] = {}
    receipts = (list(graph.iter_type("Receipt",  newest_first=False))
                if run_ids is None else graph.receipts_for_runs(run_ids))
    for receipt in receipts:
        run_id = receipt.payload.get("run")
        if isinstance(run_id, str):
            grouped.setdefault(run_id, []).append(receipt)
    return grouped


def collect_mission_bundle(
    graph: ProjectGraph, mission_id: str, *,
    receipts_by_run: Mapping[str, list[Node]] | None = None,
) -> MissionBundle:
    """Assemble one mission's artifact neighborhood from asserted edges."""
    mission = graph.require(mission_id)

    conversation, idea = _proposing_conversation_and_idea(graph, mission)

    decisions: list[tuple[Node, list[Node]]] = []
    for _, decision in graph.neighbors(
        mission.id, edge_type="decides", direction="in",
    ):
        if decision.type != "Decision":
            continue
        answers = sorted(
            (node for _, node in graph.neighbors(
                decision.id, edge_type="answers", direction="in")
             if node.type == "Answer"),
            key=lambda node: node.id,
        )
        decisions.append((decision, answers))
    decisions.sort(key=lambda pair: pair[0].id)

    runs = sorted(
        (node for _, node in graph.neighbors(
            mission.id, edge_type="executed_as", direction="out")
         if node.type == "Run"),
        key=lambda node: node.id,  # ULID order = chronological
    )
    run_bundles = [_run_bundle(graph, run) for run in runs]
    events = sorted(
        (node for _, node in graph.neighbors(
            mission.id, edge_type="produced", direction="out")
         if node.type == "Event"),
        key=lambda node: node.id,
    )

    if receipts_by_run is None:
        receipts_by_run = all_receipts_by_run(graph, run_ids=[run.id for run in runs])
    receipts: list[Node] = []
    for bundle in run_bundles:
        receipts.extend(receipts_by_run.get(bundle.run.id, ()))
    receipt_index = {node.id: node for node in receipts}
    for _, node in graph.neighbors(
        mission.id, edge_type="receipt_of", direction="in",
    ):
        if (node.type == "Receipt"
                and node.payload.get("effect") in {"workflow_effect_failure", "workflow_effect_reconciliation"}):
            receipt_index[node.id] = node
    receipts = sorted(receipt_index.values(), key=lambda node: node.id)

    return MissionBundle(
        mission=mission, idea=idea, conversation=conversation,
        decisions=decisions, runs=run_bundles, events=events,
        receipts=receipts,
    )


def project_mission_settlement(
    graph: ProjectGraph, bundle: MissionBundle, *,
    mission_state: str | None = None,
    mission_snapshot: tuple[str | None, str | None] | None = None,
    projection: MissionSettlementProjection | None = None,
) -> tuple[str | None, str | None, MissionSettlement]:
    """Use the list/detail settlement authority for other read products.

    ``mission_state`` preserves callers that already read the canonical row.
    Direct bundle consumers fall back to that row, or to the newest recorded
    run when no operational row exists (as in archived/test-only graphs).
    """
    if mission_snapshot is not None:
        canonical_state, run_id = mission_snapshot
    else:
        rows = canonical_mission_rows(
            graph, mission_id=bundle.mission.id, tolerate_missing=True,
        )
        row = rows[0] if rows else None
        canonical_state = (
            mission_state if mission_state is not None
            else row.get("state") if row else None
        )
        run_id = (
            row.get("run_id") if row else
            bundle.runs[-1].run.id if bundle.runs else None
        )
    return (
        canonical_state,
        run_id,
        (projection or MissionSettlementProjection(graph)).settlement(
            bundle.mission.id, canonical_state, run_id,
        ),
    )


def approval_decision(bundle: MissionBundle) -> tuple[Node, Node | None] | None:
    """The digest-bound approval gate and its approving Answer, if any.
    Withdrawn answers never count as approval."""
    for decision, answers in bundle.decisions:
        options = decision.payload.get("options") or []
        if "approve" not in options or "mission_digest" not in decision.payload:
            continue
        approving = next(
            (a for a in answers if a.payload.get("choice") == "approve"), None,
        )
        return decision, approving
    return None


def merged(state: str | None) -> bool:
    """Canonical MERGED is the one merged shape; no receipt fallback."""
    return state == "MERGED"


def _run_bundle(graph: ProjectGraph, run: Node) -> RunBundle:
    events: list[Node] = []
    evidence: list[Node] = []
    for _, node in graph.neighbors(run.id, edge_type="produced", direction="out"):
        if node.type == "Event":
            events.append(node)
        elif node.type == "Evidence":
            evidence.append(node)
    events.sort(key=lambda node: node.id)
    evidence.sort(key=lambda node: node.id)
    decision_ledger = executor_decision_ledger(evidence)
    audit = choices_audit(evidence)
    reviews = sorted(
        (node for _, node in graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out")
         if node.type == "Review"),
        key=lambda node: node.id,
    )
    pull_requests = sorted(
        (node for _, node in graph.neighbors(
            run.id, edge_type="delivered_as", direction="out")
         if node.type == "PullRequest"),
        key=lambda node: node.id,
    )
    return RunBundle(
        run=run, events=events, usage_event=run_usage_head(graph, run),
        evidence=evidence, decision_ledger=decision_ledger,
        choices_audit=audit,
        reviews=reviews, pull_requests=pull_requests,
    )


def _proposing_conversation_and_idea(
    graph: ProjectGraph, mission: Node,
) -> tuple[Node | None, Node | None]:
    """The mission's planning conversation and origin idea, both resolved
    through the canonical intent_trace resolvers (one implementation)."""
    return (
        resolve_planning_conversation(graph, mission),
        resolve_origin_idea(graph, mission),
    )
