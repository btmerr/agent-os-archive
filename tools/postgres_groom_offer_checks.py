"""Create, deduplicate and answer native grooming suggestions without providers."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.queue_groom import suggestion_key
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.jobs import JobStore
from tools.postgres_core_proof import rejected


def exercise_offers(service, reader, blobs):
    import psycopg

    graph = service.graph
    def idea():
        return graph.put_node("Idea", {"text": "fixture offer", "status": "queued", "repository_root": "/fixture"}, {"creator": "fixture"})
    def finding(node, path="fixture.py"):
        evidence = [{"kind": "path", "path": path}]
        return {"idea_id": node.id, "authority_sha": "a" * 40, "evidence": evidence,
                "suggestion_key": suggestion_key(node.id, evidence)}
    notifications = []
    def notified(decision):
        # A separate transaction must see the committed Decision and edge.
        assert graph.require(decision.id) == decision
        assert graph.neighbors(decision.id, edge_type="decides", direction="out")
        notifications.append(decision.id)
    def suggest(value, target=service):
        summary = {"suggested": []}
        created = target._raise_retirement_suggestion(value, summary)
        assert created == bool(summary["suggested"])
        return summary["suggested"][0] if created else None
    with patch.object(service.notifier, "notify", side_effect=notified):
        node = idea()
        observed = finding(node)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: suggest(observed), range(2)))
        assert sum(result is not None for result in results) == 1 and len(notifications) == 1
        created = next(result for result in results if result)
        decision_id = created["decision_id"]
        assert suggest(finding(node, "new.py")) is None  # an open card owns this lifecycle
        service.answer_decision(decision_id=decision_id, choice="keep", approver="fixture")
        assert suggest(observed) is None
        assert suggest(observed | {"authority_sha": "b" * 40}) is None
        replacement = suggest(finding(node, "new.py"))
        assert replacement and len(notifications) == 2
        retired = service.answer_decision(decision_id=replacement["decision_id"], choice="retire", approver="fixture")
        assert retired["retired"]["payload"]["status"] == "retired"
        assert suggest(finding(node, "newer.py")) is None

        failed = idea()
        prior_notifications = len(notifications)
        original_edge = GraphStore.put_edge
        def fail_edge(tx, *args, **kwargs):
            original_edge(tx, *args, **kwargs)
            raise RuntimeError("fixture offer edge failed")
        with patch.object(GraphStore, "put_edge", new=fail_edge):
            rejected(RuntimeError, lambda: suggest(finding(failed)))
        assert graph.neighbors(failed.id, edge_type="decides", direction="in") == []
        assert len(notifications) == prior_notifications
        assert suggest(finding(failed))
        busy = idea()
        JobStore(graph.database, blobs).accept(graph.scope, graph.project, job_id="groom-offer-busy",
                                              kind="plan", request={"idea_id": busy.id})
        assert suggest(finding(busy)) is None
        stale = idea()
        head = graph.put_node("Idea", dict(stale.payload), {"creator": "fixture"})
        graph.put_edge(head.id, stale.id, "supersedes")
        assert suggest(finding(stale)) is None
        fresh = finding(idea())
        rejected(psycopg.errors.InsufficientPrivilege, lambda: suggest(fresh, reader))
        rejected(StorageError, lambda: suggest(fresh | {"suggestion_key": "wrong"}))
        rejected(StorageError, lambda: suggest(fresh | {"authority_sha": "wrong"}))
        assert graph.neighbors(fresh["idea_id"], edge_type="decides", direction="in") == []
