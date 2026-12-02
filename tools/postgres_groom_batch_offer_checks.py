"""Native batch-offer lifecycle and duplicate-suppression checks."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.queue_groom import suggestion_key
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.jobs import JobStore
from tools.postgres_core_proof import rejected


def exercise_batch_offers(service, reader, blobs):
    import psycopg

    graph = service.graph
    def idea():
        return graph.put_node("Idea", {"text": "batch fixture", "status": "queued", "repository_root": "/fixture"}, {"creator": "fixture"})
    def finding(node):
        evidence = [{"kind": "path", "path": "fixture.py"}]
        return {"idea_id": node.id, "title": "batch fixture", "age": node.created_at, "evidence": evidence,
                "match_type": "path", "proposed_retirement": "retire", "authority_sha": "a" * 40,
                "repository_root": "/fixture", "outcome_fingerprint": suggestion_key(node.id, evidence)}
    def suggest(values, target=service):
        summary = {"suggested": []}
        created = target._raise_retirement_batch('[true,"fixture"]', values, summary)
        assert created == bool(summary["suggested"])
        return summary["suggested"][0] if created else None
    notifications = []
    def notified(decision):
        assert graph.require(decision.id) == decision
        targets = {node.id for _, node in graph.neighbors(decision.id, edge_type="decides", direction="out")}
        assert targets == {item["idea_id"] for item in decision.payload["candidates"]}
        notifications.append(decision.id)

    with patch.object(service.notifier, "notify", side_effect=notified):
        first, second, third = [finding(idea()) for _ in range(3)]
        rejected(psycopg.errors.InsufficientPrivilege, lambda: suggest([first, second], reader))
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: suggest([first, second]), range(2)))
        assert sum(result is not None for result in results) == 1 and len(notifications) == 1
        created = next(result for result in results if result)
        assert suggest([first, third]) is None  # overlapping open batch
        service.answer_decision(decision_id=created["decision_id"], choice="keep_all", approver="fixture")
        assert suggest([first, second]) is None and suggest([first, third]) is None

        withdrawn = [finding(idea()), finding(idea())]
        old = suggest(withdrawn)
        with graph.transaction() as tx:
            answer = tx.put_node("Answer", {"choice": "withdrawn"}, {"creator": "fixture"})
            tx.put_edge(answer.id, old["decision_id"], "answers")
        assert suggest(withdrawn) is None  # exact historical batch remains deduplicated
        replacement = suggest([withdrawn[0], finding(idea())])
        assert replacement
        result = service.answer_decision(decision_id=replacement["decision_id"], choice="retire_all", approver="fixture")
        assert all(item["result"] == "retired" for item in result["candidate_results"])

        failed = [finding(idea()), finding(idea())]
        original_edge, count = GraphStore.put_edge, 0
        def fail_second_edge(tx, src, dst, kind, **options):
            nonlocal count
            edge = original_edge(tx, src, dst, kind, **options)
            if kind == "decides":
                count += 1
                if count == 2:
                    raise RuntimeError("fixture second batch edge failed")
            return edge
        before = len(notifications)
        with patch.object(GraphStore, "put_edge", new=fail_second_edge):
            rejected(RuntimeError, lambda: suggest(failed))
        assert count == 2 and len(notifications) == before
        assert all(not graph.neighbors(item["idea_id"], edge_type="decides", direction="in") for item in failed)
        assert suggest(failed)
        busy = [finding(idea()), finding(idea())]
        JobStore(graph.database, blobs).accept(graph.scope, graph.project, job_id="groom-batch-offer-busy",
                                              kind="plan", request={"idea_id": busy[1]["idea_id"]})
        assert suggest(busy) is None
        fresh = [finding(idea()), finding(idea())]
        rejected(StorageError, lambda: suggest([fresh[0], fresh[0]]))
        # Malformed retained evidence must not hide invalid input as a dedupe.
        graph.put_node("Decision", {"kind": "queue_groom_retirement_batch", "batch_key": "malformed-retained",
                                   "candidates": [{"outcome_fingerprint": "wrong"}]}, {"creator": "fixture"})
        rejected(StorageError, lambda: suggest([fresh[0], fresh[1] | {"outcome_fingerprint": "wrong"}]))
        assert suggest([fresh[0], fresh[1] | {"repository_root": "/different"}]) is None
        assert all(not graph.neighbors(item["idea_id"], edge_type="decides", direction="in") for item in fresh)
