"""Public native grooming batch checks, reused by the retirement proof."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.queue_groom import suggestion_key
from agentos.storage.graph import GraphStore
from agentos.storage.jobs import JobStore
from tools.postgres_core_proof import rejected


def exercise_batches(service, reader, blobs):
    import psycopg

    graph = service.graph
    def fixture(*, changed=None):
        with graph.transaction() as tx:
            ideas = [tx.put_node("Idea", {"text": "fixture", "status": "queued", "repository_root": "/fixture"},
                                 {"creator": "fixture"}) for _ in range(2)]
            evidence = [{"kind": "path", "path": "fixture.py"}]
            candidates = [{"idea_id": idea.id, "evidence": evidence, "authority_sha": "a" * 40,
                           "outcome_fingerprint": suggestion_key(idea.id, evidence)} for idea in ideas]
            payload = {"kind": "queue_groom_retirement_batch", "repo_root": "/fixture", "batch_key": "fixture",
                       "options": ["retire_all", "keep_all"], "candidates": candidates}
            if changed:
                changed(payload)
            decision = tx.put_node("Decision", payload, {"creator": "fixture"})
            for idea in ideas:
                tx.put_edge(decision.id, idea.id, "decides")
        return decision, ideas
    def answer(decision, choice="retire_all", target=service):
        return target.answer_decision(decision_id=decision.id, choice=choice, approver="fixture")
    def unchanged(decision, ideas):
        assert graph.neighbors(decision.id, edge_type="answers", direction="in") == []
        assert all(not graph.neighbors(node.id, edge_type="supersedes", direction="in") for node in ideas)

    decision, ideas = fixture()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: answer(decision, target=reader))
    result = answer(decision)
    assert {item["idea_id"] for item in result["candidate_results"]} == {node.id for node in ideas}
    assert all(item["result"] == "retired" and graph.require(item["retired_idea_id"]).payload["status"] == "retired"
               for item in result["candidate_results"])
    assert graph.require(result["answer_id"]).payload["candidate_results"] == result["candidate_results"]
    rejected(ServiceError, lambda: answer(decision))
    kept, ideas = fixture()
    assert all(item["result"] == "kept" for item in answer(kept, "keep_all")["candidate_results"])
    assert all(not graph.neighbors(node.id, edge_type="supersedes", direction="in") for node in ideas)

    failed, ideas = fixture()
    original_put = GraphStore.put_node
    count = 0
    def fail_second(tx, kind, payload, *args, **kwargs):
        nonlocal count
        node = original_put(tx, kind, payload, *args, **kwargs)
        if kind == "Idea" and payload.get("status") == "retired":
            count += 1
            if count == 2:
                raise RuntimeError("fixture second candidate failed")
        return node
    with patch.object(GraphStore, "put_node", new=fail_second):
        rejected(RuntimeError, lambda: answer(failed))
    assert count == 2
    unchanged(failed, ideas)
    assert len(answer(failed)["candidate_results"]) == 2

    stale, ideas = fixture()
    replacement = graph.put_node("Idea", dict(ideas[1].payload), {"creator": "fixture"})
    graph.put_edge(replacement.id, ideas[1].id, "supersedes")
    for choice in ("keep_all", "retire_all"):
        rejected(ServiceError, lambda: answer(stale, choice))
    assert not graph.neighbors(ideas[0].id, edge_type="supersedes", direction="in")
    assert not graph.neighbors(stale.id, edge_type="answers", direction="in")
    busy, ideas = fixture()
    JobStore(graph.database, blobs).accept(graph.scope, graph.project, job_id="batch-retirement-busy",
                                          kind="plan", request={"idea_id": ideas[1].id})
    rejected(ServiceError, lambda: answer(busy))
    unchanged(busy, ideas)
    for change in (
        lambda payload: payload["candidates"][1].update(outcome_fingerprint="wrong"),
        lambda payload: payload["candidates"].append(payload["candidates"][0]),
        lambda payload: payload.update(repo_root="/different-fixture"),
    ):
        invalid, ideas = fixture(changed=change)
        rejected(ServiceError, lambda: answer(invalid))
        unchanged(invalid, ideas)
    race, ideas = fixture()
    def compete(_):
        try:
            answer(race)
            return True
        except ServiceError as exc:
            assert exc.code == "decision.already_answered"
            return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(compete, range(2))) == 1
    assert len(graph.neighbors(race.id, edge_type="answers", direction="in")) == 1
    assert all(len(graph.neighbors(node.id, edge_type="supersedes", direction="in")) == 1 for node in ideas)
