"""Disposable changed-head owner decision cases, using settlement fixtures."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.workflow import ObservedEvent
from tools.postgres_core_proof import rejected


def mismatch_cases(service, reader, other, partial, draft, store):
    import psycopg

    graph = service.graph
    def offer(label, run, record, **kwargs):
        return service.delivery._merged_head_mismatch_decision(label, run, record,
            reviewed_head=record.head_commit, observed_head="d" * 40, **kwargs)

    label = "mismatch-public"
    run, pr, record, prior = draft(label)
    def notified(card):
        # This read uses a separate connection: it must see the complete commit.
        assert graph.neighbors(card.id, edge_type="decides")[0][1].id == label
        assert len(graph.produced_events(run.id, kind="delivery.merged_head_mismatch_requested")) == 1
    with (patch.object(service, "remote_factory") as remote,
          patch.object(service.delivery.notifier, "notify", side_effect=notified) as notify):
        remote.return_value.observe_pull_request.return_value = {
            "state": "MERGED", "head_commit": "d" * 40, "merge_commit": "c" * 40}
        result = service.observe_draft_ready(label)
        assert result["reason"] == "merged_head_mismatch_decision_requested", result
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert all(not created for _, created in workers.map(lambda _: offer(label, run, record), range(2)))
        assert notify.call_count == 1
    card = graph.require(result["decision_id"])
    assert service._receipt_for(run.id, "merge") is None
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._complete_merged_head_mismatch(card, label))
    rejected(ServiceError, lambda: service.answer_decision(decision_id=card.id, choice="resume"))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._answer_merged_head_mismatch(
        decision=card, mission_id=label, choice="supersede", approver="fixture"))
    rejected(StorageError, lambda: service._answer_merged_head_mismatch(
        decision=replace(card, digest="wrong"), mission_id=label, choice="supersede", approver="fixture"))
    from agentos.storage.delivery_decisions import offer_mismatch, resolve_mismatch
    rejected(StorageError, lambda: offer_mismatch(partial, label, run.id, record,
        reviewed_head=record.head_commit, observed_head="d" * 40))
    rejected(StorageError, lambda: resolve_mismatch(partial, card, label,
        normalized_url=record.url, choice="supersede", approver="fixture"))
    rejected(StorageError, lambda: resolve_mismatch(graph, card, label,
        normalized_url="https://github.com/another/repo/pull/1", choice="supersede", approver="fixture"))
    assert graph.mutation_token() == before
    original = GraphStore.put_edge
    def interrupted(tx, src, dst, kind, **kwargs):
        edge = original(tx, src, dst, kind, **kwargs)
        if kind == "answers" and dst == prior.id:
            raise RuntimeError("fixture interrupted after state and withdrawal")
        return edge
    with patch.object(GraphStore, "put_edge", new=interrupted):
        rejected(RuntimeError, lambda: service.answer_decision(decision_id=card.id, choice="supersede", approver="fixture"))
    assert graph.mutation_token() == before
    assert service._mission_row(label)["state"] == "DRAFT_READY"
    assert not graph.neighbors(card.id, edge_type="answers", direction="in")
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: service.answer_decision(
            decision_id=card.id, choice="supersede", approver="fixture"), range(2)))
    assert all(result["state"] == "CANCELLED" for result in results), results
    assert service._superseded_by(label) == record.url
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
    service._set_blocked(label, "Later advisory text must not erase the recorded supersession.")
    before = graph.mutation_token()
    assert service.answer_decision(decision_id=card.id, choice="supersede")["state"] == "CANCELLED"
    assert graph.mutation_token() == before

    # An imported Answer from the old two-write path can finish once after restart.
    label = "mismatch-crash-gap"
    run, pr, record, _ = draft(label)
    card, _ = offer(label, run, record)
    answer = graph.put_node("Answer", {"choice": "supersede", "approver": "fixture",
                                      "superseded_by": record.url}, {"creator": "fixture"})
    graph.put_edge(answer.id, card.id, "answers")
    assert service._complete_merged_head_mismatch(card, label)["state"] == "CANCELLED"
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1

    label = "mismatch-wrong-attempt"
    run, pr, record, _ = draft(label)
    card, _ = offer(label, run, record)
    unrelated_run, _, _, _ = draft("mismatch-another-attempt")
    before = graph.mutation_token()
    rejected(StorageError, lambda: offer(label, unrelated_run, record))
    rejected(StorageError, lambda: resolve_mismatch(graph, card, "mismatch-another-attempt",
        normalized_url=record.url, choice="supersede", approver="fixture"))
    assert graph.mutation_token() == before
    graph.put_edge(answer.id, card.id, "answers")
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._complete_merged_head_mismatch(card, label))
    assert graph.mutation_token() == before

    for state in ("FAILED", "RECOMPOSE_BLOCKED"):
        label = "mismatch-parked-" + state
        run, pr, record, _ = draft(label, failed=state == "FAILED")
        if state == "RECOMPOSE_BLOCKED":
            row = service._mission_row(label)
            store.apply(graph.scope, graph.project, ObservedEvent(mission_id=label, to_state=state,
                trigger="verification_failed", expected_version=row["workflow_version"], run_id=run.id), key=label + ":parked")
        card, _ = offer(label, run, record, parked_state=state)
        result = service.answer_decision(decision_id=card.id, choice="supersede", approver="fixture")
        assert result["state"] == "CANCELLED" and service._superseded_by(label) == record.url
        assert service._mission_row(label)["blocked_reason"] == f"merged pull request head changed: {record.url}"

    label = "mismatch-concurrent-create"
    run, pr, record, _ = draft(label)
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture card edge interrupted")):
        rejected(RuntimeError, lambda: offer(label, run, record))
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=2) as workers:
        cards = list(workers.map(lambda _: offer(label, run, record), range(2)))
    assert sorted(created for _, created in cards) == [False, True]
    card = cards[0][0]
    foreign = other.put_node("Mission", {"goal": "foreign"}, {"creator": "fixture"})
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(card.id, foreign.id, "decides")
    before = graph.mutation_token()
    rejected(StorageError, lambda: offer(label, run, record))
    rejected(StorageError, lambda: service._answer_merged_head_mismatch(
        decision=card, mission_id=label, choice="supersede", approver="fixture"))
    assert graph.mutation_token() == before

    # A withdrawal (the inbox sweep's tidy-up) never settles the changed head:
    # the observation reports the card as recorded and the settling answer
    # still closes the mission out, exactly once.
    label = "mismatch-withdrawn"
    run, pr, record, _ = draft(label)
    card, created = offer(label, run, record)
    assert created
    service._withdraw_open_decisions(label, reason="fixture: withdrawn before the fix")
    assert [node.payload["choice"] for _, node in graph.neighbors(card.id, edge_type="answers", direction="in")] == ["withdrawn"]
    with patch.object(service, "remote_factory") as remote:
        remote.return_value.observe_pull_request.return_value = {
            "state": "MERGED", "head_commit": "d" * 40, "merge_commit": "c" * 40}
        result = service.observe_draft_ready(label)
    assert result["reason"] == "merged_head_mismatch_decision_already_recorded", result
    assert service._mission_row(label)["state"] == "DRAFT_READY"
    result = service.answer_decision(decision_id=card.id, choice="supersede", approver="fixture")
    assert result["state"] == "CANCELLED" and service._superseded_by(label) == record.url
    choices = sorted(node.payload["choice"] for _, node in graph.neighbors(card.id, edge_type="answers", direction="in"))
    assert choices == ["supersede", "withdrawn"], choices
    # A repeated answer replays the settled close-out and appends nothing.
    assert service.answer_decision(decision_id=card.id, choice="supersede", approver="fixture")["state"] == "CANCELLED"
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 2
