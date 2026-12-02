"""Recheck deterministic grooming retirements against live native authority."""

from agentos.queue_groom import _first_line_key
from agentos.idea_requirements import remaining
from .ideas import lifecycle, component, active_job, planning_conversation, retire_current, repository_root


def _linked(tx, identity, edge_type, kind, direction="out"):
    return [node for _, node in tx.neighbors(identity, edge_type=edge_type, direction=direction, limit=1000)
            if node.type == kind]


def _merged(tx, pull_request):
    return (pull_request.payload.get("state") == "MERGED" or pull_request.payload.get("merged") is True
            or any(receipt.payload.get("effect") == "merge"
                   for receipt in _linked(tx, pull_request.id, "receipt_of", "Receipt", "in")))


def _delivered(tx, conversation):
    """Whether a planning Conversation's revisions proposed a Mission whose Run merged."""
    revisions, pending = set(), [conversation.id]
    while pending:
        identity = pending.pop()
        if identity not in revisions:
            revisions.add(identity)
            pending.extend(node.id for direction in ("in", "out")
                           for node in _linked(tx, identity, "supersedes", "Conversation", direction))
    return any(_merged(tx, pull_request) for revision in sorted(revisions)
               for mission in _linked(tx, revision, "proposes", "Mission")
               for run in _linked(tx, mission.id, "executed_as", "Run")
               for pull_request in _linked(tx, run.id, "delivered_as", "PullRequest"))


def _live_planning(tx, ids):
    """A planning Conversation into the family that has not ended in a merged delivery."""
    return any(not _delivered(tx, conversation) for identity in sorted(ids)
               for conversation in _linked(tx, identity, "derived_from", "Conversation", "in"))


def _actionable(tx, idea_id):
    head, ids = lifecycle(tx, idea_id)
    # Open requirements: retire_current refuses them (idea.requirements_open).
    # Without this check a merged piece of a multi-part Idea took the write
    # lock and rolled back on every sweep (106 times, up to 28 s, 2026-11-14).
    return not (head.id != idea_id or head.payload.get("status") != "queued"
                or remaining(head.payload) or active_job(tx, ids) or _live_planning(tx, ids))


def retire_if_actionable(graph, idea_id, reason):
    # Read first: most calls find nothing to retire, and a write transaction
    # holds the workspace journal lock that every other write waits on
    # (2026-11-14: 178 holds, 722 s in 80 minutes, up to 13 s each; a
    # planning job crashed waiting behind them). The write recheck below
    # stays the authority.
    database = getattr(graph, "database", None)
    if database is not None:
        from .database import require_project
        from .graph import GraphStore
        with database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            if not _actionable(GraphStore(conn, graph.scope, graph.project, project_only=True), idea_id):
                return False
    with graph.transaction() as tx:
        if not _actionable(tx, idea_id):
            return False
        # _live_planning applied the Conversation rule: a delivered family's history is no claim.
        retire_current(tx, idea_id, reason, actor="agentos", expected_head=idea_id, reject_conversation=False)
        return True


def retire_fork(graph, idea_id, kept_id, reason, *, same_repository):
    with graph.transaction() as tx:
        nodes, older = component(tx, idea_id)
        if idea_id == kept_id or kept_id not in nodes or idea_id in older or kept_id in older:
            return False
        node, kept = nodes[idea_id], nodes[kept_id]
        if node.payload.get("status") != "queued" or kept.payload.get("status") != "queued":
            return False
        if remaining(node.payload):
            return False
        roots = [repository_root(item) for item in nodes.values()]
        if any(not root for root in roots) or any(not same_repository(roots[0], root) for root in roots[1:]):
            return False
        line = _first_line_key(node.payload.get("text"))
        group = [item for identity, item in nodes.items() if identity not in older and item.payload.get("status") == "queued"
                 and _first_line_key(item.payload.get("text")) == line]
        if not line or not group or max(group, key=lambda item: (item.created_at, item.id)).id != kept_id:
            return False
        if active_job(tx, set(nodes)) or planning_conversation(tx, {idea_id, kept_id}):
            return False
        retired = tx.put_node("Idea", {**dict(node.payload), "status": "retired", "retirement_reason": reason}, {"creator": "agentos"})
        tx.put_edge(retired.id, idea_id, "supersedes")
        return True
