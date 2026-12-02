"""Disposable native delivery observations and receipt-bound close-out."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import count
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.runner.deliver import PullRequestRecord, PullRequestObservation, PullRequestOutcome
from agentos.errors import ServiceError
from agentos.storage import delivery_polling
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_delivery_decision_cases import mismatch_cases
from tools.postgres_delivery_recovery_cases import recovery_cases
from tools.postgres_delivery_attempt_cases import attempt_cases, head_upgrade
from tools.postgres_delivery_gate_cases import gate_cases
from tools.postgres_delivery_execution_cases import execution_cases
from tools.postgres_delivery_redrive_cases import redrive_cases
from tools.postgres_delivery_recompose_cases import recompose_cases
from tools.postgres_delivery_merge_cases import merge_cases
from tools.postgres_delivery_conflict_cases import conflict_cases
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def exercise(service, reader, other, partial, writer, root):
    import psycopg

    graph = service.graph
    store = WorkflowStore(graph.database)
    numbers = count(1)
    def draft(label, *, failed=False, repository=None, extra_payload=None):
        payload = {"goal": label, **(extra_payload or {}), **({"repository": repository} if repository is not None else {})}
        store.create(graph.scope, graph.project, mission_id=label, goal=label, key=label, mission_payload=payload)
        allocation = {"run_id": label + ":run", "repository_root": str(root), "base_commit": "a" * 40,
            "branch_name": "fixture/" + label, "worktree_path": str(root / "absent" / label), "created_at": "2026-09-09T00:00:00Z"}
        run = graph.put_node("Run", {"allocation": allocation, "run_dir": str(root / label)},
                             {"creator": "fixture", "mission": label}, node_id=label + ":run")
        graph.put_edge(label, run.id, "executed_as")
        number = next(numbers)
        record = PullRequestRecord(number=number, url=f"https://github.com/fixture/repo/pull/{number}", repository="fixture/repo",
            base_branch="main", head_branch="fixture/" + label, head_commit="b" * 40, is_draft=True)
        pr = graph.put_node("PullRequest", {key: getattr(record, key) for key in
            ("number", "url", "repository", "head_branch", "head_commit")}, {"creator": "fixture"})
        graph.put_edge(run.id, pr.id, "delivered_as")
        states = [("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                  ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")]
        if failed:
            states[-1] = ("FAILED", "overseer_blocked")
        for version, (state, trigger) in enumerate(states):
            request = WorkflowCommand if version == 0 else ObservedEvent
            store.apply(graph.scope, graph.project, request(mission_id=label, to_state=state, trigger=trigger,
                expected_version=version, run_id=run.id), key=f"{label}:{version}")
        decision = graph.put_node("Decision", {"kind": "delivery_recovery", "options": ["resume", "defer"]}, {"creator": "fixture"})
        graph.put_edge(decision.id, label, "decides")
        return run, pr, record, decision
    def receipt(run, pr, *, closed=False, link=True, **extra):
        payload = {"effect": "pull_request_closed" if closed else "merge", "run": run.id, "url": pr.payload["url"]}
        payload.update({"merged": False, "pull_request_state": "CLOSED", "head_commit": pr.payload["head_commit"]}
                       if closed else {"sha": "c" * 40})
        proof = graph.put_node("Receipt", {**payload, **extra}, {"creator": "fixture"})
        if link:
            graph.put_edge(proof.id, pr.id, "receipt_of")
        return proof

    mismatch_cases(service, reader, other, partial, draft, store)
    from tools.postgres_fast_delivery_checks import checks as fast_checks
    fast_checks(service, other, draft, root)
    recovery_cases(service, reader, other, partial, draft)
    execution_cases(service, reader, draft, root)
    merge_cases(service, draft, root)
    conflict_cases(service, draft, root)
    gate_cases(service, reader, other, partial, draft)
    recompose_cases(service, reader, other, partial, draft, store)

    run, pr, record, _ = draft("settlement-poll")
    live_open = {"state": "OPEN", "head_commit": record.head_commit, "mergeable": "MERGEABLE", "merge_state_status": "CLEAN"}
    with (patch.object(service, "remote_factory") as remote,
          patch.object(delivery_polling, "database_epoch", return_value=int(time.time()))):
        remote.return_value.observe_pull_request.return_value = live_open
        first = service.observe_draft_ready("settlement-poll")
        assert first["observed"] and first["reason"] == "review_ineligible", first
        assert service.observe_draft_ready("settlement-poll")["reason"] == "observation_paced"
        assert remote.return_value.observe_pull_request.call_count == 1
        quota = {"remaining": 0, "limit": 5000}
        reset = int(time.time()) + 3600
        error = ServiceError("github.graphql_quota_exhausted", {"reset_epoch": reset, "quota": quota})
        deferred = service.delivery._defer_github("settlement-poll", run, error, stage="observation")
        assert deferred["not_before"] == reset and service._mission_row("settlement-poll")["state"] == "DRAFT_READY"
        assert service.observe_draft_ready("settlement-poll")["reason"] == "github_quota_deferred"
        assert remote.return_value.observe_pull_request.call_count == 1
        error = ServiceError("github.graphql_quota_exhausted", {"reset_epoch": 0, "quota": quota})
        service.delivery._defer_github("settlement-poll", run, error, stage="observation")
        assert service.observe_draft_ready("settlement-poll")["observed"]
        assert remote.return_value.observe_pull_request.call_count == 2
        assert service.observe_draft_ready("settlement-poll")["reason"] == "observation_paced"
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._record_delivery_poll(run.id, record, 0, None))
    rejected(StorageError, lambda: reader._delivery_poll_state(run.id, record))
    rejected(ValueError, lambda: service._record_delivery_poll(run.id, record, 0, "not-a-commit"))
    rejected(StorageError, lambda: delivery_polling.defer(graph, "different-mission", run.id,
        stage="observation", reset_epoch=0, quota={}, delegated_by=None))
    assert graph.mutation_token() == before
    append = delivery_polling.append
    def interrupted(*args, **kwargs):
        append(*args, **kwargs)
        raise RuntimeError("fixture cooldown journal interrupted")
    with patch.object(delivery_polling, "append", new=interrupted):
        rejected(RuntimeError, lambda: delivery_polling.defer(graph, "settlement-poll", run.id,
            stage="observation", reset_epoch=42, quota={}, delegated_by=None))
    assert graph.mutation_token() == before

    run, pr, record, _ = draft("settlement-public-merged")
    live_merged = {"state": "MERGED", "head_commit": record.head_commit, "merge_commit": "c" * 40}
    barrier = Barrier(2)
    def simultaneous_observation(_):
        barrier.wait(timeout=10)
        return live_merged
    with patch.object(service, "remote_factory") as remote:
        remote.return_value.observe_pull_request.side_effect = simultaneous_observation
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: service.observe_draft_ready("settlement-public-merged"), range(2)))
        assert all(result.get("merged") for result in results), results
    assert service._mission_row("settlement-public-merged")["state"] == "MERGED"
    with patch.object(service, "remote_factory") as remote:
        assert service.merge_delivered("settlement-public-merged", delegated_by="fixture") == {
            "merged": True, "reason": "already_merged"}
        remote.assert_not_called()
    receipts = [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
                if node.payload.get("effect") == "merge"]
    assert len(receipts) == 1 and len(graph.produced_events(run.id, kind="delivery.merge_observed")) == 1
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._record_observed_merge(run, pr, record, "e" * 40))
    assert graph.mutation_token() == before

    run, pr, record, _ = draft("settlement-public-closed")
    with (patch.object(service, "remote_factory") as remote,
          patch.object(service, "_repository_authority", return_value=f"fixture:{root}")):
        remote.return_value.observe_pull_request.return_value = {"state": "CLOSED", "head_commit": record.head_commit}
        result = service.observe_draft_ready("settlement-public-closed")
        assert result["reason"] == "observed_closed" and result["finalized"], result
        assert remote.return_value.observe_pull_request.call_count == 2
    assert service._mission_row("settlement-public-closed")["state"] == "CANCELLED"
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._record_closed_observation(run, pr, record, head_commit="d" * 40))
    rejected(StorageError, lambda: service._record_closed_observation(run, pr, record, number=record.number + 1))
    assert graph.mutation_token() == before
    run, pr, record, _ = draft("settlement-public-reopened")
    with (patch.object(service, "remote_factory") as remote,
          patch.object(service, "_repository_authority", return_value=f"fixture:{root}")):
        remote.return_value.observe_pull_request.side_effect = [
            {"state": "CLOSED", "head_commit": record.head_commit}, {"state": "OPEN", "head_commit": record.head_commit}]
        assert service.observe_draft_ready("settlement-public-reopened")["reason"] == "pull_request_state_changed"
    assert service._mission_row("settlement-public-reopened")["state"] == "DRAFT_READY"
    assert service._receipt_for(run.id, "pull_request_closed") is None

    run, pr, record, _ = draft("settlement-closed-before-merge")
    observed = PullRequestObservation(repository=record.repository, number=record.number, reviewed_head=record.head_commit,
        outcome=PullRequestOutcome.CLOSED_UNMERGED, state="CLOSED", head_commit=record.head_commit,
        closed_at="2026-09-09T00:00:00Z", merged_at=None, mergeable=None, merge_state_status=None, merge_commit=None)
    remote = SimpleNamespace(observe_pull_request_completion=lambda _: observed)
    result = service._closed_pull_request_short_circuit("settlement-closed-before-merge", run, pr, record, remote,
        delegated_by="fixture", stage="operator_merge")
    assert result["finalized"] and result["reason"] == "observed_closed" and not result["merged"]
    assert service._receipt_for(run.id, "pull_request_closed").payload["closed_at"] == observed.closed_at

    run, pr, record, _ = draft("settlement-completion-rollback")
    original_edge = GraphStore.put_edge
    def interrupt_completion(tx, src, dst, kind, **options):
        result = original_edge(tx, src, dst, kind, **options)
        if kind == "produced":
            raise RuntimeError("fixture completion event interrupted")
        return result
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", new=interrupt_completion):
        rejected(RuntimeError, lambda: service._record_observed_merge(run, pr, record, "c" * 40))
    assert graph.mutation_token() == before and service._receipt_for(run.id, "merge") is None
    rejected(StorageError, lambda: service._record_observed_merge(run, pr, record, "incomplete"))
    assert graph.mutation_token() == before

    run, pr, record, decision = draft("settlement-merge")
    live = {"state": "MERGED", "head_commit": record.head_commit, "merge_commit": "c" * 40}
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader.delivery._record_pull_request_observation(run.id, record, live))
    rejected(StorageError, lambda: service.delivery._record_pull_request_observation(run.id, replace(record, head_commit="d" * 40), live))
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: service.delivery._record_pull_request_observation(run.id, record, live), range(2)))
    observations = graph.produced_events(run.id, kind="delivery.pull_request_observed")
    assert len(observations) == 1 and observations[0].payload["readiness"] == "settled"
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture observation edge failed")):
        rejected(RuntimeError, lambda: service.delivery._record_pull_request_observation(run.id, record, {**live, "state": "OPEN"}))
    assert graph.mutation_token() == before
    detached = receipt(run, pr, link=False)
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._finalize_merged("settlement-merge", receipt=detached))
    assert graph.mutation_token() == before
    proof = receipt(run, pr)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._finalize_merged("settlement-merge", receipt=proof))
    original = GraphStore.put_edge
    def fail_withdraw(tx, src, dst, kind, **options):
        result = original(tx, src, dst, kind, **options)
        if kind == "answers":
            raise RuntimeError("fixture interrupted after withdrawal")
        return result
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", new=fail_withdraw):
        rejected(RuntimeError, lambda: service._finalize_merged("settlement-merge", receipt=proof))
    assert graph.mutation_token() == before and service._mission_row("settlement-merge")["state"] == "DRAFT_READY"
    assert not graph.neighbors(decision.id, edge_type="answers", direction="in")
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: service._finalize_merged("settlement-merge", receipt=proof), range(2)))
    assert sorted(results) == [False, True]
    assert service._mission_row("settlement-merge")["state"] == "MERGED"
    assert len(graph.neighbors(decision.id, edge_type="answers", direction="in")) == 1
    assert not service._finalize_merged("settlement-merge")
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        effects = conn.execute("SELECT effect,state FROM effects WHERE workspace_id=%s AND mission_id=%s "
            "AND source_position=(SELECT source_position FROM missions WHERE workspace_id=%s AND id=%s)",
            (graph.scope.workspace, "settlement-merge", graph.scope.workspace, "settlement-merge")).fetchall()
        assert effects == [{"effect": "merge_memory", "state": "delivered"}], effects
    with graph.transaction() as tx:
        for _ in range(201):
            tx.put_node("Receipt", {"effect": "fixture unrelated receipt"}, {"creator": "fixture"})
    assert service._receipt_for(run.id, "merge").id == proof.id

    run, pr, _, decision = draft("settlement-closed")
    wrong = receipt(run, pr, closed=True, head_commit="e" * 40)
    rejected(StorageError, lambda: service._finalize_closed_pull_request("settlement-closed", receipt=wrong))
    proof = receipt(run, pr, closed=True)
    assert service._finalize_closed_pull_request("settlement-closed", receipt=proof)
    assert service._mission_row("settlement-closed")["state"] == "CANCELLED"
    assert len(graph.neighbors(decision.id, edge_type="answers", direction="in")) == 1

    run, pr, _, _ = draft("settlement-merge-wins")
    closed = receipt(run, pr, closed=True)
    merged = receipt(run, pr)
    assert not service._finalize_closed_pull_request("settlement-merge-wins", receipt=closed)
    assert service._finalize_merged("settlement-merge-wins", receipt=merged)
    run, pr, _, _ = draft("settlement-cancelled")
    proof = receipt(run, pr)
    row = service._mission_row("settlement-cancelled")
    store.apply(graph.scope, graph.project, WorkflowCommand(mission_id="settlement-cancelled", to_state="CANCELLED",
        trigger="cancel", expected_version=row["workflow_version"]), key="settlement-cancel")
    assert not service._finalize_merged("settlement-cancelled", receipt=proof)
    assert service._mission_row("settlement-cancelled")["state"] == "CANCELLED"
    run, pr, _, _ = draft("settlement-invalid-proof")
    invalid = receipt(run, pr, sha="incomplete")
    rejected(StorageError, lambda: service._finalize_merged("settlement-invalid-proof", receipt=invalid))
    invalid = receipt(run, pr, url="https://example.invalid/another/pull/1")
    rejected(StorageError, lambda: service._finalize_merged("settlement-invalid-proof", receipt=invalid))
    proof = receipt(run, pr)
    extra_pr = graph.put_node("PullRequest", dict(pr.payload), {"creator": "fixture"})
    graph.put_edge(proof.id, extra_pr.id, "receipt_of")
    rejected(StorageError, lambda: service._finalize_merged("settlement-invalid-proof", receipt=proof))
    run, pr, record, _ = draft("settlement-foreign-binding")
    proof = receipt(run, pr)
    foreign = other.put_node("PullRequest", dict(pr.payload), {"creator": "fixture"})
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(run.id, foreign.id, "delivered_as")
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._finalize_merged("settlement-foreign-binding", receipt=proof))
    rejected(StorageError, lambda: service.delivery._record_pull_request_observation(run.id, record, live))
    assert graph.mutation_token() == before

    redrive_cases(service, draft, root)
    attempt_cases(service, reader, partial, writer, draft, store)
    def reader_write():
        with reader.graph.database.transaction(reader.graph.scope) as conn:
            conn.execute("UPDATE delivery_attempt_heads SET phase=phase WHERE mission_id='attempt-restored-pending'")
    rejected(psycopg.errors.InsufficientPrivilege, reader_write)


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-delivery-settlement-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "native delivery settlement",
                                                        provider="github", provider_repository_id="123")
        identities = IdentityAdmin(admin)
        rejected(psycopg.errors.UniqueViolation, lambda: identities.project(scope.workspace, "duplicate provider",
                 provider="github", provider_repository_id="123"))
        host = identities.host(scope.workspace, "fixture")
        identities.bind_checkout(scope.workspace, host, str(root), project)
        person = identities.person(scope.workspace, "limited writer")
        limited = identities.principal(scope.workspace, person, provider="fixture", subject="limited writer")
        identities.membership(scope.workspace, project, limited, "owner")
        writer = identities.principal(scope.workspace, person, provider="fixture", subject="full writer")
        for target in (project, private):
            identities.membership(scope.workspace, target, writer, "writer")
        private_reader = identities.principal(scope.workspace, person, provider="fixture", subject="private-only reader")
        identities.membership(scope.workspace, private, private_reader, "reader")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            from agentos.storage.delivery_repository import catalog_fields
            with ProjectGraph(database, scope, private).transaction() as tx:
                rejected(StorageError, lambda: catalog_fields(tx, None))
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                from tools.postgres_access_broker_checks import checks as broker_checks
                broker_checks(service.graph, ProjectGraph(database, scope, private))
                exercise(service, reading, ProjectGraph(database, scope, private),
                         ProjectGraph(database, Scope(scope.workspace, limited), project),
                         ProjectGraph(database, Scope(scope.workspace, writer), project), root)
            with database.transaction(Scope(scope.workspace, private_reader), snapshot=True) as conn:
                assert conn.execute("SELECT count(*) AS n FROM delivery_attempt_heads").fetchone()["n"] == 0
        finally:
            database.close()
        blobs = BlobStore(root / "bodies")
        head_upgrade(admin, scope.workspace, blobs)
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
            from agentos.storage import delivery_attempts
            recovered = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
            try:
                recovered_graph = ProjectGraph(recovered, scope, project)
                with recovered_graph.transaction() as tx:
                    assert delivery_attempts.latest(tx, "attempt-restored-pending")["payload"]["phase"] == "issued"
                rejected(StorageError, lambda: delivery_attempts.reconcile_unissued(recovered_graph, "attempt-restored-pending"))
                rejected(StorageError, lambda: WorkflowStore(recovered).apply(scope, project, WorkflowCommand(
                    mission_id="attempt-restored-pending", to_state="CANCELLED", trigger="cancel", expected_version=5), key="restored-cancel"))
            finally:
                recovered.close()
        return {"native_delivery_observation_deduplicated": True, "exact_receipt_bound_merge_and_closure": True,
                "native_changed_head_owner_answer_and_closeout_atomic": True,
                "native_recovery_cards_and_owner_deferral_atomic": True,
                "native_gate_receipts_and_blockage_cards_atomic_and_exact_pr_scoped": True,
                "native_recompose_parking_and_attention_atomic_with_exact_red_evidence": True,
                "native_delivery_intents_fence_uncertain_outcomes_without_retry": True,
                "delivery_issuance_requires_matching_stable_provider_repository_id": True,
                "lagging_pr_status_cannot_clear_uncertain_main_push": True,
                "long_expired_lease_closed_poll_settles_only_with_main_at_gate_base": True,
                "quiet_open_poll_reads_main_under_nonblocking_lock_and_aborts_once": True,
                "owner_native_grant_delivery_records_one_call_and_never_replays_uncertainty": True,
                "restart_interrupted_automatic_merge_redriven_once_through_the_attempt_fence": True,
                "owner_native_ordinary_merge_has_one_guarded_retry_and_no_mutation_replay": True,
                "repository_reservation_serialized_and_atomic_head_backfill_preserves_pending_calls": True,
                "public_native_open_pr_polling_paces_and_honors_cooldowns": True,
                "public_native_merge_and_confirmed_closure_settle_without_provider_mutation": True,
                "competing_merge_observers_record_one_receipt_and_event": True,
                "reopened_pr_refused_and_partial_completion_fully_rolled_back": True,
                "expired_cooldown_allows_one_new_observation_then_paces": True,
                "workflow_effect_intents_and_withdrawals_commit_together": True,
                "concurrency_rollback_reader_and_stale_binding_denials": True,
                "merge_evidence_wins_and_cancellation_never_rewinds": True,
                "cold_restore": True, "production_connected": False, "providers_invoked": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
