"""Disposable exact gate lookup, atomic blockage, and unchanged card-policy cases."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from agentos import policy
from agentos.graph import GraphError
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def gate_cases(service, reader, other, partial, draft):
    import psycopg

    graph = service.graph
    label = "gate-exact-pr"
    run, pr, record, _ = draft(label)
    inputs = {"base": "a" * 40, "candidate": record.head_commit}
    before = graph.mutation_token()
    with patch.object(service, "remote_factory") as remote, patch.object(service, "_repo_merge_lock") as mutex:
        rejected(StorageError, lambda: service.merge_delivered(label, delegated_by="fixture"))
        rejected(StorageError, lambda: service._merge_delivered_locked(label, service._mission_row(label), delegated_by="fixture"))
        remote.assert_not_called()
        mutex.assert_not_called()
    assert graph.mutation_token() == before
    evidence = {"effect": "prospective_merge_gate", "run": run.id, "url": record.url,
                "disposition": "verification_failed", **inputs}
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._record_prospective_merge_gate(run, pr, evidence))
    from agentos.storage import delivery_gates
    rejected(GraphError, lambda: delivery_gates.record(other, run.id, pr, evidence))
    rejected(StorageError, lambda: delivery_gates.record(partial, run.id, pr, evidence))
    rejected(StorageError, lambda: service._record_prospective_merge_gate(run, pr, {**evidence, "run": "wrong"}))
    rejected(StorageError, lambda: service._record_prospective_merge_gate(run, pr, {**evidence, "url": record.url + "0"}))
    edge = GraphStore.put_edge
    def interrupted(tx, src, dst, kind, **options):
        edge(tx, src, dst, kind, **options)
        if kind == "receipt_of":
            raise RuntimeError("fixture gate edge interrupted")
    with patch.object(GraphStore, "put_edge", new=interrupted):
        rejected(RuntimeError, lambda: service._record_prospective_merge_gate(run, pr, evidence))
    assert graph.mutation_token() == before
    proof = service._record_prospective_merge_gate(run, pr, evidence)
    with graph.transaction() as tx:
        for _ in range(501):
            tx.put_node("Receipt", {"effect": "unrelated"}, {"creator": "fixture"})
    assert service._prior_blocked_composition(run, pr, inputs).id == proof.id
    assert service._prior_blocked_composition(run, pr, {**inputs, "base": "e" * 40}) is None
    service._record_prospective_merge_gate(run, pr, {**evidence, "disposition": "green"})
    assert service._prior_blocked_composition(run, pr, inputs).id == proof.id
    rejected(StorageError, lambda: service._prior_blocked_composition(run, replace(pr, digest="wrong"), inputs))
    foreign_run, foreign_pr, _, _ = draft("gate-other-pr")
    graph.put_edge(proof.id, foreign_pr.id, "receipt_of")
    rejected(StorageError, lambda: service._prior_blocked_composition(run, pr, inputs))
    # This intentionally malformed fixture remains only historical evidence;
    # neither PR is admitted for execution or silently repaired.

    run, pr, record, _ = draft("gate-blockage")
    result = {"merged": False, "reason": "verification_failed", "blocker": "composition_gate",
              "evidence": {"command": "python3 -m unittest", "reviewed_head": record.head_commit,
                           "new_base": "a" * 40, "fingerprint": {"mergeable": "CONFLICTING"}, "output": "failed test"}}
    def blocked():
        return service._record_merge_blockage("gate-blockage", run, pr, record, result, "fixture")
    def cards():
        return [node for _, node in graph.neighbors("gate-blockage", edge_type="decides", direction="in")
                if node.payload.get("kind") == "auto_merge_blocked"]
    def receipts():
        return [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")]
    before = graph.mutation_token()
    def interrupt_card(tx, src, dst, kind, **options):
        edge(tx, src, dst, kind, **options)
        if kind == "decides":
            raise RuntimeError("fixture card interrupted after gate receipt")
    with patch.object(GraphStore, "put_edge", new=interrupt_card), patch.object(service.notifier, "notify") as notify:
        rejected(RuntimeError, blocked)
        notify.assert_not_called()
    assert graph.mutation_token() == before and not receipts() and not cards()
    with patch.object(policy, "get_bool", return_value=False), patch.object(service.notifier, "notify") as notify:
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert list(workers.map(lambda _: blocked(), range(2))) == [result, result]
        assert notify.call_count == 1
    assert len(receipts()) == len(cards()) == 1
    card = cards()[0]
    assert card.payload["kind"] == "auto_merge_blocked" and card.payload["pr_url"] == record.url
    assert card.payload["diagnostic"] == "failed test" and card.payload["gate_command"] == "python3 -m unittest"
    answer = graph.put_node("Answer", {"choice": "acknowledge", "approver": "fixture"}, {"creator": "fixture"})
    graph.put_edge(answer.id, card.id, "answers")
    with graph.transaction() as tx:
        for _ in range(2001):
            tx.put_node("Decision", {"title": "Unrelated activity"}, {"creator": "fixture"})
    with patch.object(policy, "get_bool", return_value=False):
        assert not service._should_raise_merge_blockage(record.url)
        before = graph.mutation_token()
        assert blocked() == result and graph.mutation_token() == before
    with patch.object(policy, "get_bool", return_value=True), patch.object(service.notifier, "notify") as notify:
        assert service._should_raise_merge_blockage(record.url)
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(lambda _: blocked(), range(2)))
        assert notify.call_count == 1 and len(cards()) == 2 and len(receipts()) == 1
        assert not service._should_raise_merge_blockage(record.url)
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._record_merge_blockage("wrong-mission", run, pr, record, result, "fixture"))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._record_merge_blockage(
        "gate-blockage", run, pr, record, result, "fixture"))
    assert graph.mutation_token() == before
    # A material fingerprint change records evidence once, without another
    # card while the existing card is open. Returning to an older fingerprint
    # is another observation, not a permanent all-history deduplication.
    result["evidence"]["fingerprint"] = {"mergeable": "UNKNOWN"}
    with patch.object(policy, "get_bool", return_value=True):
        blocked()
        blocked()
        assert len(receipts()) == 2 and len(cards()) == 2
        result["evidence"]["fingerprint"] = {"mergeable": "CONFLICTING"}
        blocked()
        assert len(receipts()) == 3 and len(cards()) == 2
