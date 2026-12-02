"""Native stale-card reconciliation and read-adapter checks."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.queue_groom import suggestion_key
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from tools.postgres_core_proof import rejected


def exercise_reconciliation(admin, service, reader, other, blobs):
    import psycopg

    graph = service.graph
    def idea():
        return graph.put_node("Idea", {"text": "reconcile fixture", "status": "queued", "repository_root": "/fixture"}, {"creator": "fixture"})
    def card(node, *, target=None, node_id=None):
        evidence = [{"kind": "path", "path": "fixture.py"}]
        with graph.transaction() as tx:
            result = tx.put_node("Decision", {"kind": "queue_groom_retirement", "idea_id": node.id,
                "suggestion_key": suggestion_key(node.id, evidence), "authority_sha": "a" * 40,
                "options": ["retire", "keep"], "evidence": evidence}, {"creator": "fixture"}, node_id=node_id)
            tx.put_edge(result.id, (target or node).id, "decides")
            return result
    def answered(node):
        return [answer for _, answer in graph.neighbors(node.id, edge_type="answers", direction="in")]
    duplicate = idea()
    duplicates = [card(duplicate), card(duplicate)]
    keep, withdraw = sorted(duplicates, key=lambda node: node.id, reverse=True)
    old = idea()
    old_card = card(old)
    current = graph.put_node("Idea", dict(old.payload), {"creator": "fixture"})
    graph.put_edge(current.id, old.id, "supersedes")
    assert service.idea_queue.resolve_lifecycle(old.id) == (current, {old.id, current.id})
    malformed_target = idea()
    valid_card = card(malformed_target)
    malformed_card = card(malformed_target, target=idea(), node_id="zz-groom-malformed-retained")

    batch_ideas = [idea(), idea()]
    candidates = [{"idea_id": node.id, "evidence": [], "outcome_fingerprint": suggestion_key(node.id, [])} for node in batch_ideas]
    with graph.transaction() as tx:
        batch = tx.put_node("Decision", {"kind": "queue_groom_retirement_batch", "candidates": candidates,
                            "repo_root": "/fixture", "options": ["keep_all", "retire_all"]}, {"creator": "fixture"})
        for node in batch_ideas:
            tx.put_edge(batch.id, node.id, "decides")
    jobs = JobStore(graph.database, blobs)
    jobs.accept(graph.scope, graph.project, job_id="groom-reconcile-busy", kind="plan", request={"idea_id": batch_ideas[1].id})
    assert service.idea_queue.active_planning_job_for({batch_ideas[1].id}) == {"job_id": "groom-reconcile-busy", "status": "queued"}
    assert service.idea_queue.active_planning_job_for({current.id}) is None
    rejected(StorageError, lambda: reader.idea_queue.resolve_lifecycle(current.id))
    catalog = IdentityAdmin(admin)
    catalog.membership(graph.scope.workspace, other.project, reader.graph.scope.principal, "reader")
    assert reader.idea_queue.resolve_lifecycle(old.id)[0] == current
    rejected(psycopg.errors.InsufficientPrivilege, reader._withdraw_stale_retirement_cards)
    catalog.remove_membership(graph.scope.workspace, other.project, reader.graph.scope.principal)

    original_edge = GraphStore.put_edge
    def fail_withdrawal(tx, src, dst, kind, **options):
        result = original_edge(tx, src, dst, kind, **options)
        if kind == "answers":
            raise RuntimeError("fixture withdrawal write interrupted")
        return result
    with patch.object(GraphStore, "put_edge", new=fail_withdrawal):
        rejected(RuntimeError, service._withdraw_stale_retirement_cards)
    assert all(not answered(node) for node in (withdraw, old_card, batch))
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: service._withdraw_stale_retirement_cards(), range(2)))
    ids = [row["decision_id"] for rows in outcomes for row in rows]
    assert len(ids) == len(set(ids)) and {withdraw.id, old_card.id, batch.id}.issubset(ids)
    assert all(len(answered(node)) == 1 and answered(node)[0].payload["choice"] == "withdrawn" for node in (withdraw, old_card, batch))
    assert all(not answered(node) for node in (keep, valid_card, malformed_card))
    assert all(graph.require(node.id).payload["status"] == "queued" for node in batch_ideas)
    assert service._withdraw_stale_retirement_cards() == []
    summary = {"suggested": []}
    evidence = [{"kind": "path", "path": "fixture.py"}]
    assert service._raise_retirement_suggestion({"idea_id": current.id, "authority_sha": "a" * 40,
        "evidence": evidence, "suggestion_key": suggestion_key(current.id, evidence)}, summary)
