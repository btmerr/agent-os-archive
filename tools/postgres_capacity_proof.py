#!/usr/bin/env python3
"""Capacity recovery and local fixture supervisors on disposable state; no providers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.blobs import BlobStore
from agentos.storage.capacity import CapacityStore
from agentos.storage.capacity import occupants
from agentos.storage.placement import host_binding
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.storage import recovery
from agentos.workflow import WorkflowCommand, ObservedEvent
from agentos.storage.process_registry import PostgresProcessRegistry
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.service import MissionService
from agentos.storage.service import PostgresServicePersistence
from tools.postgres_core_proof import rejected
from tools.postgres_cancellation_checks import exercise_cancellation
from tools.postgres_capacity_recovery_checks import exercise_capacity_recovery
from tools.postgres_dispatch_worker_checks import exercise_dispatch_worker
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def denied(code, callback):
    try:
        callback()
    except StorageError as exc:
        assert str(exc) == code, str(exc)
    else:
        raise AssertionError(f"expected {code}")


def reservation(store, label, *, paths=None):
    graph = store.graph
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id=label, goal=label, key=label,
                    mission_payload={"goal": label, "engine": "fixture", "writable_paths": paths or ["app.py"],
                                     "repository": {"root": f"/fixture/{graph.project}"}})
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="APPROVED",
                   trigger="approve", expected_version=0), key=f"approve:{label}")
    row, created = store.reservations.reserve(label, 1, owner="fixture")
    assert created
    return row["reservation_id"]


def exercise_placement_binding(catalog, database, scope, project, host):
    """A Run binds to one registered host and that host's checkout for the project."""
    root = f"/fixture/{project}"
    twin = catalog.host(scope.workspace, "twin")
    catalog.host(scope.workspace, "twin")
    with database.transaction(scope) as conn:
        bound = host_binding(conn, scope, project, host=host, root=root)
        assert bound["host_id"] == str(host) and bound["checkout_root"] == root
        assert host_binding(conn, scope, project, host=bound["host"], root=root) == bound
        denied("storage.placement_host_unavailable", lambda: host_binding(conn, scope, project, host="absent", root=root))
        denied("storage.placement_host_ambiguous", lambda: host_binding(conn, scope, project, host="twin", root=root))
        denied("storage.placement_checkout_unbound", lambda: host_binding(conn, scope, project, host=twin, root=root))
        denied("storage.placement_checkout_unbound", lambda: host_binding(conn, scope, project, host=host, root="/elsewhere"))
        rejected(ValueError, lambda: host_binding(conn, scope, project, host="", root=root))


def exercise(admin, database, scope, reader, project, private, host, blobs):
    import psycopg

    catalog = IdentityAdmin(admin)
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    first, second = [reservation(store, label) for label in ("first", "second")]
    def claim(identity, **options):
        return store.claim(identity, engine_cap=options.pop("engine_cap", 1), repository_cap=options.pop("repository_cap", 10), **options)
    denied("storage.capacity_checkout_unbound", lambda: claim(first))
    denied("storage.capacity_checkout_unbound", lambda: store.preview("first", engine_cap=1, repository_cap=10))
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    exercise_placement_binding(catalog, database, scope, project, host)
    reader_store = CapacityStore(ProjectGraph(database, Scope(scope.workspace, reader), project), host=host)
    before = graph.mutation_token()
    preview = store.preview("first", engine_cap=1, repository_cap=10)
    assert preview["blocker"] is None and preview["repository_occupancy"] == preview["host_occupancy"] == 0
    denied("storage.capacity_visibility_incomplete", lambda: reader_store.preview("first", engine_cap=1, repository_cap=10))
    assert graph.mutation_token() == before
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader_store.claim(first, engine_cap=1, repository_cap=10))
    catalog.membership(scope.workspace, project, reader, "writer")
    denied("storage.capacity_visibility_incomplete", lambda: reader_store.claim(first, engine_cap=1, repository_cap=10))
    catalog.membership(scope.workspace, project, reader, "reader")
    before = graph.mutation_token()
    with patch("agentos.storage.capacity.record", side_effect=RuntimeError("fixture journal unavailable")):
        rejected(RuntimeError, lambda: claim(first))
    assert graph.mutation_token() == before
    def compete(identity):
        try:
            return claim(identity)
        except StorageError as exc:
            assert str(exc) == "storage.capacity_engine_full"
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(compete, (first, second)))
    winners = [row for row in results if row]
    assert len(winners) == 1
    won = winners[0]
    identity, token = won["reservation_id"], UUID(won["token"])
    candidate = "second" if identity == first else "first"
    before = graph.mutation_token()
    preview = store.preview(candidate, engine_cap=1, repository_cap=10)
    assert preview["blocker"] == "storage.capacity_engine_full"
    assert preview["repository_occupancy"] == preview["host_occupancy"] == preview["engine_occupancy"] == 1
    assert graph.mutation_token() == before
    denied("storage.capacity_claim_already_recorded", lambda: claim(identity))
    denied("storage.capacity_claim_not_live", lambda: store.begin(identity, uuid4()))
    catalog.membership(scope.workspace, project, reader, "writer")
    denied("storage.capacity_claim_not_live", lambda: reader_store.begin(identity, token))
    catalog.membership(scope.workspace, project, reader, "reader")
    store.release_unused(identity, token)
    denied("storage.capacity_claim_not_live", lambda: store.begin(identity, token))
    unused = next(value for value in (first, second) if value != identity)
    renewed = claim(unused, lease_seconds=1)
    token = UUID(renewed["token"])
    store.renew(unused, token, lease_seconds=3)
    time.sleep(1.1)
    def begin():
        try:
            return store.begin(unused, token)
        except StorageError as exc:
            assert str(exc) == "storage.capacity_dispatch_already_started"
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert len([row for row in workers.map(lambda _: begin(), range(2)) if row]) == 1
    denied("storage.capacity_external_outcome_unreconciled", lambda: store.release_unused(unused, token))
    store.renew(unused, token, lease_seconds=1)
    time.sleep(1.1)
    denied("storage.capacity_claim_not_live", lambda: store.renew(unused, token))
    denied("storage.capacity_claim_not_live", lambda: store.begin(unused, token))
    assert store.expire() == 1 and store.expire() == 0
    denied("storage.capacity_claim_already_recorded", lambda: claim(unused))
    denied("storage.capacity_claim_not_live", lambda: store.release_unused(unused, token))
    third = reservation(store, "third")
    denied("storage.capacity_engine_full", lambda: claim(third))
    denied("storage.capacity_repository_full", lambda: claim(third, engine_cap=20, repository_cap=1))
    protected = reservation(store, "protected", paths=["agentos/service.py", "tools/slopcheck_baselines.json"])
    protected_claim = claim(protected, engine_cap=20)
    overlapping = reservation(store, "overlapping", paths=["agentos/service.py"])
    assert store.preview("overlapping", engine_cap=20, repository_cap=10)["blocker"] == "storage.capacity_path_held"
    denied("storage.capacity_path_held", lambda: claim(overlapping, engine_cap=20))
    independent = reservation(store, 'independent-baseline',
        paths=['agentos/scoreboard.py', 'tools/slopcheck_baselines.json'])
    assert store.preview('independent-baseline', engine_cap=20, repository_cap=10)['blocker'] is None
    independent_claim = claim(independent, engine_cap=20)
    store.release_unused(independent, UUID(independent_claim['token']))
    # The host-wide engine slot includes another project, not just the caller's graph.
    private_graph = ProjectGraph(database, scope, private)
    private_store = CapacityStore(private_graph, host=host)
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{private}", private)
    private_reservation = reservation(private_store, "private")
    denied("storage.capacity_engine_full", lambda: private_store.claim(private_reservation, engine_cap=1, repository_cap=10))
    assert private_store.preview("private", engine_cap=1, repository_cap=10)["blocker"] == "storage.capacity_engine_full"
    # A recorded RUNNING mission with no host registry cannot disappear from capacity.
    reservation(private_store, "unknown-running")
    run = private_graph.put_node("Run", {}, {"creator": "fixture", "mission": "unknown-running"})
    workflow = WorkflowStore(database)
    workflow.apply(scope, private, ObservedEvent(mission_id="unknown-running", to_state="RUNNING", trigger="launch",
                   run_id=run.id, expected_version=1), key="unknown-run")
    denied("storage.capacity_active_run_unreconciled", lambda: claim(third, engine_cap=20))
    workflow.apply(scope, private, ObservedEvent(mission_id="unknown-running", to_state="FAILED", trigger="provider_failed",
                   expected_version=2), key="unknown-failed")
    private_store.claim(private_reservation, engine_cap=20, repository_cap=10)
    alternate = CapacityStore(graph, host=catalog.host(scope.workspace, "other-host"))
    denied("storage.capacity_reservation_changed", lambda: alternate.claim(third, engine_cap=20, repository_cap=10))
    workflow.apply(scope, project, ObservedEvent(mission_id="third", to_state="APPROVED", trigger="admission",
                   expected_version=1), key="third-changed")
    denied("storage.capacity_reservation_changed", lambda: claim(third, engine_cap=20))
    # 2026-10-14 GBD9QF: that superseded, never-claimed reservation refused every
    # later launch with launch_reconciliation_required. It is now settled instead.
    successor, created = store.reservations.reserve("third", 2, owner="fixture")
    assert created and successor["reservation_id"] != third and successor["workflow_version"] == 2
    with database.transaction(scope) as conn:
        assert conn.execute("SELECT status FROM launch_reservations WHERE reservation_id=%s",
                            (third,)).fetchone()["status"] == "aborted"
    assert store.reservations.reserve("third", 2, owner="fixture") == (successor, False)
    # A superseded reservation that ever held a claim keeps refusing: occupancy needs reconciliation.
    held = reservation(store, "claimed-then-superseded")
    store.release_unused(held, UUID(claim(held, engine_cap=20)["token"]))
    workflow.apply(scope, project, ObservedEvent(mission_id="claimed-then-superseded", to_state="APPROVED",
                   trigger="admission", expected_version=1), key="claimed-then-superseded-changed")
    denied("storage.launch_reconciliation_required",
           lambda: store.reservations.reserve("claimed-then-superseded", 2, owner="fixture"))
    with database.transaction(Scope(scope.workspace, reader)) as conn:
        assert conn.execute("SELECT count(*) AS n FROM capacity_claims WHERE project_id=%s", (private,)).fetchone()["n"] == 0
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM capacity_claims"))
    with admin.transaction():
        admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        admin.execute("UPDATE agentos.capacity_claims SET engine_cap=99 WHERE reservation_id=%s", (protected,))
        assert not recovery.verify(admin, scope.workspace, blobs)["healthy"]
        raise psycopg.Rollback()
    return protected, UUID(protected_claim["token"])


def exercise_transfer(admin, database, scope, host):
    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "transfer fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    identity = reservation(store, "transfer")
    launch, _ = store.reservations.reserve("transfer", 1, owner="fixture")
    claim = store.claim(identity, engine_cap=20, repository_cap=10)
    token = UUID(claim["token"])
    denied("storage.capacity_dispatch_not_started", lambda: store.transfer_to_run(identity, token))
    denied("storage.capacity_dispatch_not_started", lambda: store.dispatch_graph(identity, token))
    store.begin(identity, token)
    guarded = store.dispatch_graph(identity, token)
    denied("storage.capacity_run_unavailable", lambda: store.transfer_to_run(identity, token))
    run_dir = "/fixture/no-process-started"
    run = guarded.put_node("Run", {"supervisor_pid": 4242, "run_dir": run_dir},
                         {"creator": "fixture", "mission": "transfer"}, node_id=launch["run_id"])
    workflow = WorkflowStore(guarded.database)
    workflow.apply(scope, project, ObservedEvent(mission_id="transfer", to_state="RUNNING", trigger="launch",
                   run_id=run.id, expected_version=1), key="transfer-running")
    denied("storage.capacity_run_unavailable", lambda: store.transfer_to_run(identity, token))
    registry = PostgresProcessRegistry(guarded.database, scope, project, host=host)
    registry.record(ProcessHandle(run.id, 4242, RunPaths(Path(run_dir))))
    denied("storage.launch_run_unavailable", lambda: store.transfer_to_run(identity, token))
    guarded.put_edge("transfer", run.id, "executed_as")
    before = graph.mutation_token()
    with patch("agentos.storage.capacity.record", side_effect=RuntimeError("fixture transfer journal failure")):
        rejected(RuntimeError, lambda: store.transfer_to_run(identity, token))
    assert graph.mutation_token() == before
    transferred = store.transfer_to_run(identity, token)
    assert transferred["status"] == "released"
    denied("storage.capacity_claim_not_live", lambda: store.begin(identity, token))
    denied("storage.capacity_claim_not_live", lambda: guarded.put_node("Event", {"kind": "fixture.stale"}, {"creator": "fixture"}))
    denied("storage.capacity_claim_not_live", lambda: registry.mark(run.id, "finished"))
    with database.transaction(scope) as conn:
        active = [row for row in occupants(conn, scope) if row["mission_id"] == "transfer"]
        assert len(active) == 1 and active[0]["host_id"] == host
        assert conn.execute("SELECT status FROM launch_reservations WHERE reservation_id=%s", (identity,)).fetchone()["status"] == "resolved"
    contender = reservation(store, "transfer-contender")
    denied("storage.capacity_repository_full", lambda: store.claim(contender, engine_cap=20, repository_cap=1))
    # Normal Run lifecycle takes over after the dispatch transaction is settled.
    registry = PostgresProcessRegistry(database, scope, project, host=host)
    workflow = WorkflowStore(database)
    registry.mark(run.id, "finished")
    workflow.apply(scope, project, ObservedEvent(mission_id="transfer", to_state="VERIFYING", trigger="verify_begin",
                   expected_version=2), key="transfer-verifying")
    with database.transaction(scope) as conn:
        active = [row for row in occupants(conn, scope) if row["mission_id"] == "transfer"]
        assert len(active) == 1 and active[0]["host_id"] is None
    denied("storage.capacity_repository_full", lambda: store.claim(contender, engine_cap=20, repository_cap=1))
    workflow.apply(scope, project, WorkflowCommand(mission_id="transfer", to_state="CANCELLED", trigger="cancel",
                   expected_version=3), key="transfer-cancelled")
    with database.transaction(scope) as conn:
        assert not any(row["mission_id"] == "transfer" for row in occupants(conn, scope))
    store.claim(contender, engine_cap=20, repository_cap=1)
    expiring = reservation(store, "expiring-dispatch")
    claimed = store.claim(expiring, engine_cap=20, repository_cap=10, lease_seconds=3)
    expired_token = UUID(claimed["token"])
    store.begin(expiring, expired_token)
    guarded = store.dispatch_graph(expiring, expired_token)
    store.renew(expiring, expired_token, lease_seconds=1)
    before = graph.mutation_token()
    def late_write():
        with guarded.transaction() as tx:
            tx.put_node("Event", {"kind": "fixture.late"}, {"creator": "fixture"})
            time.sleep(1.1)
    denied("storage.capacity_claim_not_live", late_write)
    assert graph.mutation_token() == before
    assert store.expire() == 1


def exercise_execution_host(admin, database, scope, host):
    """A claim occupies the placed execution host; the dispatcher's reservation still owns it."""
    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "execution host fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    remote = catalog.host(scope.workspace, "execution-host")
    placement = {"host_id": str(remote), "host": "execution-host", "checkout_root": f"/remote/{project}"}
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    placed = reservation(store, "placed", paths=["placed.py"])
    launch, _ = store.reservations.reserve("placed", 1, owner="fixture")
    local_only = reservation(store, "local-only", paths=["local.py"])
    rejected(ValueError, lambda: store.claim(placed, engine_cap=1, repository_cap=10, placement={"host_id": "nope"}))
    rejected(ValueError, lambda: store.preview("placed", engine_cap=1, repository_cap=10, placement={}))
    denied("storage.capacity_checkout_unbound", lambda: store.claim(placed, engine_cap=1, repository_cap=10, placement=placement))
    denied("storage.capacity_checkout_unbound", lambda: store.preview("placed", engine_cap=1, repository_cap=10, placement=placement))
    catalog.bind_checkout(scope.workspace, remote, f"/remote/{project}", project)
    preview = store.preview("placed", engine_cap=1, repository_cap=10, placement=placement)
    assert preview["blocker"] is None and preview["host_id"] == str(remote) and preview["host_occupancy"] == 0
    before = store.preview("local-only", engine_cap=20, repository_cap=10)
    claim = store.claim(placed, engine_cap=1, repository_cap=10, placement=placement)
    assert claim["host_id"] == str(remote)
    token = UUID(claim["token"])
    # The placed share is full while the dispatcher's own share is untouched.
    assert store.preview("local-only", engine_cap=1, repository_cap=10, placement=placement)["blocker"] == "storage.capacity_engine_full"
    local = store.preview("local-only", engine_cap=20, repository_cap=10)
    assert local["blocker"] is None and local["host_occupancy"] == before["host_occupancy"]
    assert local["engine_occupancy"] == before["engine_occupancy"] + 1
    # Ownership follows the dispatcher's reservation, never the execution host.
    foreign = CapacityStore(graph, host=remote)
    denied("storage.capacity_claim_not_live", lambda: foreign.begin(placed, token))
    denied("storage.capacity_claim_not_live", lambda: foreign.renew(placed, token))
    store.begin(placed, token)
    denied("storage.capacity_claim_not_owned", lambda: foreign.interrupt_dispatch(placed, token, code="foreign"))
    guarded = store.dispatch_graph(placed, token)
    run_dir = "/remote/no-process-started"
    run = guarded.put_node("Run", {"supervisor_pid": 4242, "run_dir": run_dir},
                           {"creator": "fixture", "mission": "placed"}, node_id=launch["run_id"])
    guarded.put_edge("placed", run.id, "executed_as")
    WorkflowStore(guarded.database).apply(scope, project, ObservedEvent(mission_id="placed", to_state="RUNNING",
        trigger="launch", run_id=run.id, expected_version=1), key="placed-running")
    # Only a supervisor recorded on the execution host completes the transfer.
    denied("storage.capacity_run_unavailable", lambda: store.transfer_to_run(placed, token))
    PostgresProcessRegistry(guarded.database, scope, project, host=remote).record(
        ProcessHandle(run.id, 4242, RunPaths(Path(run_dir))))
    assert store.transfer_to_run(placed, token)["status"] == "released"
    with database.transaction(scope) as conn:
        active = [row for row in occupants(conn, scope) if row["mission_id"] == "placed"]
        assert len(active) == 1 and active[0]["host_id"] == remote
        assert conn.execute("SELECT status FROM launch_reservations WHERE reservation_id=%s", (placed,)).fetchone()["status"] == "resolved"
    denied("storage.capacity_engine_full", lambda: store.claim(local_only, engine_cap=1, repository_cap=10, placement=placement))
    assert store.claim(local_only, engine_cap=20, repository_cap=10)["host_id"] == str(host)


def exercise_registration(admin, database, scope, host, root):
    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "service registration")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    identity = reservation(store, "registered-run")
    launch, _ = store.reservations.reserve("registered-run", 1, owner="fixture")
    claim = store.claim(identity, engine_cap=20, repository_cap=10)
    token = UUID(claim["token"])
    store.begin(identity, token)
    guarded = store.dispatch_graph(identity, token)
    service = MissionService(guarded, state_root=root / "service", engines={}, oracle_transports={},
        persistence=PostgresServicePersistence(guarded, host=host, notification_channels=[]))
    paths = RunPaths(root / "recorded-run-not-started")
    handle = ProcessHandle(launch["run_id"], 4242, paths)
    cursor = service._cursor("registered-run")
    run = service._register_local_run(mission_id="registered-run", run_id=launch["run_id"], handle=handle,
        run_payload={"engine": "fixture", "supervisor_pid": 4242, "run_dir": str(paths.run_dir)},
        codex_execution={}, cursor=cursor)
    assert cursor.state == "RUNNING" and cursor.version == 2
    assert service.registry.get(run.id) == handle
    assert store.transfer_to_run(identity, token)["status"] == "released"
    assert WorkflowStore(database).get(scope, project, "registered-run")["run_id"] == run.id
    denied("storage.capacity_claim_not_live", lambda: service._register_local_run(
        mission_id="registered-run", run_id="stale-run", handle=handle, run_payload={}, codex_execution={}, cursor=cursor))
    assert graph.get("stale-run") is None
    assert service.notifier.close() == []
    assert not paths.run_dir.exists()


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-capacity-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / "bodies")
        scope, reader, project, private = scoped_identity(admin, "capacity")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            identity, token = exercise(admin, database, scope, reader, project, private, host, blobs)
            exercise_transfer(admin, database, scope, host)
            exercise_execution_host(admin, database, scope, host)
            exercise_registration(admin, database, scope, host, root)
            exercise_cancellation(admin, database, scope, reader, host, root)
            exercise_capacity_recovery(admin, database, scope, reader, host)
            exercise_dispatch_worker(admin, database, scope, host, root)
            assert recovery.verify(admin, scope.workspace, blobs)["healthy"]
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
            database = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
            try:
                graph = ProjectGraph(database, scope, project)
                stale = CapacityStore(graph, host=host)
                fenced = recovery.fence_project(database, scope, project, reason="restored capacity fixture")
                assert fenced["capacity_claims"] == 1
                denied("storage.capacity_worker_fenced", lambda: stale.begin(identity, token))
                fresh = CapacityStore(graph, host=host)
                denied("storage.capacity_claim_not_live", lambda: fresh.begin(identity, token))
                denied("storage.capacity_reservation_changed", lambda: fresh.claim(identity, engine_cap=20, repository_cap=10))
                assert recovery.verify(restored, scope.workspace, restored_blobs)["healthy"]
            finally:
                database.close()
    from tools.postgres_launch_checks import prove as launch_proof
    launched = launch_proof(binaries)
    return {"public_launch": launched, "concurrent_capacity_and_dispatch_rights_commit_once": True,
            "capacity_preview_is_read_only_and_matches_atomic_claim_rules": True,
            "cancellation_atomically_releases_unused_and_fences_consumed_claims": True,
            "cancellation_dispatch_race_and_journal_failure_preserve_authority": True,
            "recorded_stopped_run_reconciles_claim_receipt_and_launch_atomically": True,
            "lost_orphaned_foreign_and_restored_outcomes_remain_held": True,
            "unrecorded_cancelled_or_approved_launches_release_on_the_sweep": True,
            "shared_baseline_allows_independent_work_but_same_protected_path_stays_blocked": True,
            "dispatch_worker_renews_once_and_transfers_exact_registered_run": True,
            "dispatch_callback_failure_cancellation_and_missing_run_retain_uncertainty": True,
            "project_repository_and_cross_project_host_capacity_enforced": True,
            "protected_paths_and_unmapped_checkouts_refused": True,
            "partial_visibility_reader_wrong_owner_and_wrong_token_refused": True,
            "renewal_uses_database_time_and_expiry_keeps_capacity_held": True,
            "failed_journal_rolls_back_and_row_drift_is_detected": True,
            "cold_restore_preserves_claims_and_fences_dispatch": True,
            "claim_transfers_atomically_to_exact_running_mission_and_host": True,
            "placed_claim_occupies_execution_host_and_dispatcher_keeps_ownership": True,
            "run_binds_one_registered_host_and_bound_checkout": True,
            "verification_keeps_repository_occupancy_and_releases_engine_slot": True,
            "expired_dispatch_transaction_rolls_back_graph_and_stale_registry_writes_refuse": True,
            "actual_service_registers_recorded_handle_and_rejects_stale_dispatcher": True,
            "production_connected": False, "providers_invoked": False, "service_claim_adoption_complete": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
