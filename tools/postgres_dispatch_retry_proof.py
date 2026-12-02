"""Disposable PostgreSQL dispatch failure recovery; no providers or live state."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.service import MissionService
from agentos.runner.worktrees import WorktreeManager
from agentos.storage import dispatch_failure, recovery, run_retry
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.mission_blockers import set_blocked
from agentos.storage.pipeline_restart import prior_claims
from agentos.storage.service import PostgresServicePersistence
from tests.test_service_loop import StubEngine, ledgered
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli, restored_native_fixture
from tools.postgres_failed_recovery_proof import window
from tools.postgres_unpark_proof import answer, PARK
from tools.postgres_run_retry_proof import approved


def reservation(service, mission):
    with service.graph.transaction() as tx:
        return tx.conn.execute("SELECT r.*,c.status AS claim_status FROM launch_reservations r JOIN capacity_claims c "
            "ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
            "WHERE r.workspace_id=%s AND r.project_id=%s AND r.mission_id=%s ORDER BY r.workflow_version DESC LIMIT 1",
            (tx.scope.workspace, tx.project, mission)).fetchone()


def failed(service, payload, label):
    mission = approved(service, payload, label)
    with patch.object(WorktreeManager, "allocate", side_effect=RuntimeError("fixture allocation failure")), \
            patch.object(service.executor, "launch", side_effect=AssertionError("executor must not start")) as executor:
        try:
            view = service.start_run(mission_id=mission)
        except RuntimeError:
            pass
        else:
            with service.graph.transaction() as tx:
                occupants = tx.conn.execute("SELECT mission_id,status FROM capacity_claims WHERE workspace_id=%s",
                    (tx.scope.workspace,)).fetchall()
                missions = tx.conn.execute("SELECT id,state,run_id FROM missions WHERE workspace_id=%s",
                    (tx.scope.workspace,)).fetchall()
            raise AssertionError((label, view.get("blocked_reason"), occupants, missions))
        executor.assert_not_called()
    row = service._mission_row(mission)
    assert row["state"] == "RECOVERY_REQUIRED" and row["run_id"] is None, row
    saved = reservation(service, mission)
    assert saved["status"] == "aborted" and saved["claim_status"] == "released", saved
    return row, saved


def unrelated_write(service, queued, payload):
    stale, _ = failed(service, payload, "dispatch-stale")
    original = run_retry.observe
    def changed(target, expected):
        result = original(target, expected)
        service.graph.put_node("Event", {"kind": "fixture new evidence"}, {"creator": "fixture"})
        return result
    with patch.object(run_retry, "observe", new=changed):
        view = queued.retry_run(stale["mission_id"])
    assert view["state"] == "APPROVED", view["state"]
    assert len(service.graph.produced_events(stale["mission_id"], kind="recovery.rerun")) == 1
    with service.graph.transaction() as tx:
        claims = prior_claims(tx, None, mission_id=stale["mission_id"])
        assert len(claims) == 1
        evidence = claims[0].payload
        assert evidence["evidence_check"] == "reobserved" and evidence["reobservations"] >= 1
        assert evidence["observed_position"] != evidence["committed_position"]
    queued.cancel(stale["mission_id"])


def own_evidence_changed(service, queued, payload):
    row, _ = failed(service, payload, "dispatch-own-evidence")
    original = run_retry.observe
    def changed(target, expected):
        observation = original(target, expected)
        set_blocked(service.graph, row["mission_id"], PARK, expected_version=row["workflow_version"])
        return observation
    with patch.object(run_retry, "observe", new=changed):
        rejected(StorageError, lambda: queued.retry_run(row["mission_id"]))
    with service.graph.transaction() as tx:
        assert not prior_claims(tx, None, mission_id=row["mission_id"])


def checks(service, queued, reading, alternate, payload):
    import psycopg
    row, old = failed(service, payload, "dispatch-retry")
    before = service.graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.retry_run(row["mission_id"]))
    rejected(StorageError, lambda: alternate.retry_run(row["mission_id"]))
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture retry rollback")):
        rejected(RuntimeError, lambda: queued.retry_run(row["mission_id"]))
    assert service.graph.mutation_token() == before
    # Roll back receipt, reservation, capacity and workflow together while the
    # trusted callback still holds its dispatch right, then record the failure.
    original_settlement = dispatch_failure.not_started
    def rolled_back(store, guarded, saved, **kwargs):
        before = store.graph.mutation_token()
        with patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture abort rollback")):
            rejected(RuntimeError, lambda: original_settlement(store, guarded, saved, **kwargs))
        assert store.graph.mutation_token() == before
        change = store._change
        def expired(conn, identity, status, **options):
            conn.execute("UPDATE capacity_claims SET lease_until=clock_timestamp()-interval '1 second' "
                "WHERE workspace_id=%s AND reservation_id=%s", (store.graph.scope.workspace, identity))
            return change(conn, identity, status, **options)
        with patch.object(store, "_change", new=expired):
            rejected(StorageError, lambda: original_settlement(store, guarded, saved, **kwargs))
        assert store.graph.mutation_token() == before
        return original_settlement(store, guarded, saved, **kwargs)
    with patch.object(dispatch_failure, "not_started", new=rolled_back), \
            patch.object(MissionService, "_executor_prompt_with_ref", side_effect=RuntimeError("fixture prompt failure")):
        rejected(RuntimeError, lambda: service.retry_run(row["mission_id"]))
    old = reservation(service, row["mission_id"])
    assert old["status"] == "aborted" and old["claim_status"] == "released"
    retained = service._worktree_manager(payload["repository"]["root"]).allocation_root / old["run_id"]
    assert retained.is_dir()
    def race():
        try:
            return service.retry_run(row["mission_id"])
        except StorageError:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: race(), range(2)))
    assert sum(result is not None for result in results) == 1, results
    current = service._mission_row(row["mission_id"])
    assert current["state"] == "RUNNING" and current["run_id"] != old["run_id"], current
    assert retained.is_dir()
    handle = service.registry.get(current["run_id"])
    assert handle.wait(timeout_seconds=15)["status"] == "provider_failed"
    service.registry.mark(current["run_id"], "finished")
    service._observe(row["mission_id"], "FAILED", trigger="provider_failed", cursor=service._cursor(row["mission_id"]),
        run_id=current["run_id"], blocked="run.provider_failed")
    with service.graph.transaction() as tx:
        claims = prior_claims(tx, None, mission_id=row["mission_id"])
        assert len(claims) == 2 and all(claim.payload["retained_worktree"] is False for claim in claims)
    forged = approved(service, payload, "dispatch-forged")
    service._observe(forged, "RECOVERY_REQUIRED", trigger="launch_failed", cursor=service._cursor(forged),
        blocked="launch failed: invented")
    rejected(StorageError, lambda: queued.retry_run(forged))
    unrelated_write(service, queued, payload)
    own_evidence_changed(service, queued, payload)
    unknown, _ = failed(service, payload, "dispatch-unknown-retry")
    with patch.object(MissionService, "start_run", side_effect=RuntimeError("fixture callback interruption")) as start:
        rejected(RuntimeError, lambda: queued.retry_run(unknown["mission_id"]))
        service._observe(unknown["mission_id"], "RECOVERY_REQUIRED", trigger="launch_failed",
            cursor=service._cursor(unknown["mission_id"]), blocked="launch failed: unknown callback")
        rejected(StorageError, lambda: queued.retry_run(unknown["mission_id"]))
        assert start.call_count == 1
    detached, identity = failed(service, payload, "dispatch-detached")
    service.graph.put_node("Run", {"engine": "stub"}, {"mission": detached["mission_id"], "creator": "fixture"},
        node_id=identity["run_id"])
    service.graph.put_edge(detached["mission_id"], identity["run_id"], "executed_as")
    rejected(StorageError, lambda: service._native_reconcile.__self__.capacity_store.reservations.resolve(
        identity["reservation_id"], identity["run_id"]))
    rejected(StorageError, lambda: queued.retry_run(detached["mission_id"]))
    with service.graph.transaction() as tx:
        for index in range(1001):
            tx.put_node("Receipt", {"effect": "restart_recovery", "mission": "unrelated", "run": None,
                "index": index}, {"creator": "fixture"})
    unresolved, _ = failed(service, payload, "dispatch-unresolved-claim")
    service.graph.put_node("Receipt", {"effect": "restart_recovery", "mission": unresolved["mission_id"],
        "run": None}, {"creator": "fixture"})
    rejected(StorageError, lambda: queued.retry_run(unresolved["mission_id"]))
    invalid, _ = failed(service, payload, "dispatch-approval-changed")
    extra = service.graph.put_node("Answer", {"choice": "reject"}, {"creator": "fixture"})
    service.graph.put_edge(extra.id, invalid["decision_id"], "answers")
    rejected(StorageError, lambda: queued.retry_run(invalid["mission_id"]))
    parked, _ = failed(service, payload, "dispatch-parked")
    set_blocked(service.graph, parked["mission_id"], PARK, expected_version=parked["workflow_version"])
    card = queued.retry_run(parked["mission_id"])["decision_id"]
    assert answer(queued, card, "unpark")["state"] == "APPROVED"
    queued.cancel(parked["mission_id"])
    automatic, _ = failed(service, payload, "dispatch-automatic")
    window(queued)
    result = run_retry.retry(queued, automatic["mission_id"], restart_row=automatic)
    assert result["action"] == "retry_run" and result["state"] == "APPROVED"
    queued.cancel(automatic["mission_id"])
    with patch("agentos.storage.workflow.utc_now", return_value="2000-01-01T00:00:00.000Z"):
        old, _ = failed(service, payload, "dispatch-old-failure")
    set_blocked(service.graph, old["mission_id"], "launch failed: refreshed advisory", expected_version=old["workflow_version"])
    window(queued)
    rejected(StorageError, lambda: run_retry.retry(queued, old["mission_id"], restart_row=queued._mission_row(old["mission_id"])))
    return failed(service, payload, "dispatch-restored")[0]


def ambiguous(service, payload):
    mission = approved(service, payload, "dispatch-executor-entered")
    with patch.object(service.executor, "launch", side_effect=RuntimeError("fixture unknown executor result")) as launch:
        rejected(RuntimeError, lambda: service.start_run(mission_id=mission))
        assert launch.call_count == 1
    saved = reservation(service, mission)
    assert saved["status"] == "reserved" and saved["claim_status"] == "reconciliation_required", saved
    rejected(StorageError, lambda: service.retry_run(mission))


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-dispatch-retry-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "dispatch retry")
        catalog = IdentityAdmin(admin)
        host, other = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "other")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (queued, reading), \
                    mission_services(database, scope, reader, project, other, root) as (alternate, _):
                payload = exercise_approval(queued, reading, root, admin=admin)
                for initial in queued.graph.mission_rows(states=("APPROVED",), limit=100):
                    queued.cancel(mission_id=initial["mission_id"])
                catalog.bind_checkout(scope.workspace, other, payload["repository"]["root"], project)
                service = MissionService(queued.graph, state_root=root, engines={"stub": StubEngine(ledgered("exit 7"))},
                    oracle_transports={}, persistence=PostgresServicePersistence(queued.graph, host=host, notification_channels=[]))
                try:
                    row = checks(service, queued, reading, alternate, payload)
                    ambiguous(service, payload)
                    with restored_native_fixture(binaries, admin, scope.workspace, root, BlobStore(root / "bodies"), []) as (restored, _):
                        restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                        try:
                            recovery.fence_project(restored_db, scope, project, reason="fixture restore")
                            with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _):
                                rejected(StorageError, lambda: fresh.retry_run(row["mission_id"]))
                        finally:
                            restored_db.close()
                    recovery.fence_project(database, scope, project, reason="fixture old worker")
                    rejected(StorageError, lambda: queued.retry_run(row["mission_id"]))
                finally:
                    service.notifier.close()
            return {"pre_executor_failure_retries_with_fresh_run": True, "one_retry_winner": True,
                "repeated_failure_settled_and_allocated_worktree_retained": True,
                "retry_rollback_and_changed_evidence_refused": True, "uncertain_execution_retains_capacity": True,
                "reader_host_restore_and_detached_run_refused": True,
                "expired_claim_settlement_rolled_back": True, "owner_unpark_and_restart_retry": True,
                "unrelated_history_does_not_hide_unknown_claim": True,
                "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
