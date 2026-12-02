"""Native recovery card races and denial cases in disposable settlement fixtures."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.storage import mission_blockers
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import offer, answer
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def recovery_cases(service, reader, other, partial, draft):
    import psycopg

    graph = service.graph
    def fixture(label):
        run, pr, record, _ = draft(label)
        review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        return run, pr, record

    live = {"state": "OPEN", "mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "head_commit": "b" * 40}
    for mode in ("merge", "recover"):
        label = "recovery-public-" + mode
        run, pr, record = fixture(label)
        observed = {**live, "merge_state_status": "BEHIND" if mode == "recover" else "CLEAN"}
        with (patch.object(service, "remote_factory") as remote,
              patch.object(service.merge_grants, "automatic", return_value=SimpleNamespace()) as grant):
            remote.return_value.observe_pull_request.return_value = observed
            result = service.observe_draft_ready(label)
            assert result["reason"] == "delivery_recovery_requested", result
            assert [call[0] for call in remote.return_value.method_calls] == ["observe_pull_request"]
        card = graph.require(result["decision_id"])
        assert card.payload["delivery_mode"] == mode
        before = graph.mutation_token()
        rejected(StorageError, lambda: service.answer_decision(decision_id=card.id, choice="resume", approver="fixture"))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._answer_delivery_recovery(
            decision=card, mission_id=label, choice="defer", approver="fixture"))
        rejected(StorageError, lambda: answer(partial, card, label, choice="defer", approver="fixture"))
        rejected(StorageError, lambda: offer(partial, label, run.id, record, mode=mode, live=observed))
        assert graph.mutation_token() == before
        append = mission_blockers.append
        def interrupted(*args, **kwargs):
            append(*args, **kwargs)
            raise RuntimeError("fixture interrupted after blocker journal")
        with patch.object(mission_blockers, "append", new=interrupted):
            rejected(RuntimeError, lambda: service.answer_decision(decision_id=card.id, choice="defer", approver="fixture"))
        assert graph.mutation_token() == before
        assert not graph.neighbors(card.id, edge_type="answers", direction="in")
        def defer(_):
            try:
                return service.answer_decision(decision_id=card.id, choice="defer", approver="fixture")
            except (StorageError, ServiceError) as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(defer, range(2)))
        assert sum(isinstance(item, dict) for item in results) == 1, results
        assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
        assert service._mission_row(label)["state"] == "DRAFT_READY"
        assert "no merge or recovery runs automatically" in service._mission_row(label)["blocked_reason"]
        with ThreadPoolExecutor(max_workers=2) as workers:
            offered = list(workers.map(lambda _: offer(graph, label, run.id, record, mode=mode, live=observed), range(2)))
        assert sum(created for _, created in offered) == (1 if mode == "recover" else 0)
        if mode == "merge":
            assert all(node.id == card.id for node, _ in offered)
        else:
            current = offered[0][0]
            assert current.id != card.id and all(node.id == current.id for node, _ in offered)
            # Preserved old resume consumption cannot become a fresh retry card.
            consumed = graph.put_node("Answer", {"choice": "resume", "approver": "fixture"}, {"creator": "fixture"})
            graph.put_edge(consumed.id, current.id, "answers")
            assert offer(graph, label, run.id, record, mode=mode, live=observed) == (current, False)

    label = "recovery-create-rollback"
    run, pr, record = fixture(label)
    before = graph.mutation_token()
    original = GraphStore.put_edge
    def interrupted_card(tx, src, dst, kind, **kwargs):
        edge = original(tx, src, dst, kind, **kwargs)
        if kind == "produced":
            raise RuntimeError("fixture interrupted after card event")
        return edge
    with patch.object(GraphStore, "put_edge", new=interrupted_card):
        rejected(RuntimeError, lambda: offer(graph, label, run.id, record, mode="merge", live=live))
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=2) as workers:
        offers = list(workers.map(lambda _: offer(graph, label, run.id, record, mode="merge", live=live), range(2)))
    assert sum(created for _, created in offers) == 1
    card = offers[0][0]
    newer = graph.put_node("Review", {"approve": True, "head_commit": "e" * 40}, {"creator": "fixture"})
    graph.put_edge(run.id, newer.id, "reviewed_by")
    before = graph.mutation_token()
    rejected(StorageError, lambda: service.answer_decision(decision_id=card.id, choice="defer", approver="fixture"))
    rejected(StorageError, lambda: offer(graph, label, run.id, record, mode="merge", live=live))
    assert graph.mutation_token() == before

    label = "recovery-foreign-review"
    run, pr, record = fixture(label)
    foreign = other.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(run.id, foreign.id, "reviewed_by")
    before = graph.mutation_token()
    rejected(StorageError, lambda: offer(graph, label, run.id, record, mode="merge", live=live))
    assert graph.mutation_token() == before
