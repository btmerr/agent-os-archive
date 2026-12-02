"""Disposable native launch adoption using fake attachments; no process or provider."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import Mock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.runner.process import ProcessHandle, RunPaths, SupervisorAttachment
from agentos.storage import launch_recovery, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.launch_reservations import comparison
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_capacity_proof import reservation
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli
from tools.postgres_startup_checks import exercise_startup, exercise_startup_epoch, restored_startup


def prepared(service, label, *, begin=True, interrupt=True):
    persistence = service._native_launch_reconcile.__self__
    store = persistence.capacity_store
    identity = reservation(store, label, paths=[f"{label}.py"])
    claim = store.claim(identity, engine_cap=100, repository_cap=100, lease_seconds=60 if interrupt else 1)
    token = UUID(claim["token"])
    with store._access() as conn:
        row = conn.execute("SELECT * FROM launch_reservations WHERE reservation_id=%s", (identity,)).fetchone()
    run_id = row["run_id"]
    directory = (service.state_root / "runs" / run_id).resolve()
    attachment = SupervisorAttachment(label, identity, run_id, ProcessHandle(run_id, 4242, RunPaths(directory)),
        {"engine": "fixture", "supervisor_pid": 4242, "run_dir": str(directory), "allocation": {"fixture": True}})
    guarded = None
    if begin:
        store.begin(identity, token)
        guarded = store.dispatch_graph(identity, token)
        if interrupt:
            store.interrupt_dispatch(identity, token, code="fixture dispatcher interrupted")
    return row, attachment, guarded


def row_for(service, identity):
    store = service._native_launch_reconcile.__self__.capacity_store
    with store._access() as conn:
        return launch_recovery.candidates(store, conn, identity)[0]


def released_aborted(service, admin, identities):
    """A no-run release settles its unlaunched reservation in the journaled launch history."""
    store = service._native_launch_reconcile.__self__.capacity_store
    with store._access() as conn:
        statuses = {row["reservation_id"]: row["status"] for row in conn.execute(
            "SELECT reservation_id,status FROM launch_reservations WHERE reservation_id = ANY(%s)", (list(identities),))}
    assert statuses == {identity: "aborted" for identity in identities}, statuses
    with admin.transaction():
        assert comparison(admin, service.graph.scope.workspace)["equal"]


def adoption_cases(service, reading, admin):
    import psycopg
    graph = service.graph
    persistence = service._native_launch_reconcile.__self__
    row, attachment, guarded = prepared(service, "adopt-approved")
    observed = row_for(service, row["reservation_id"])
    service.executor = Mock()
    service.executor.matching_supervisors.return_value = [attachment]
    with patch.object(service, "startup_canaries_ready", False):
        rejected(ServiceError, service._reconcile_launch_reservations)
    service.executor.matching_supervisors.assert_not_called()
    reading.executor = Mock()
    rejected(psycopg.errors.InsufficientPrivilege, reading._reconcile_launch_reservations)
    reading.executor.matching_supervisors.assert_not_called()
    catalog = IdentityAdmin(admin)
    catalog.membership(graph.scope.workspace, graph.project, reading.graph.scope.principal, "writer")
    assert reading._reconcile_launch_reservations() == []
    reading.executor.matching_supervisors.assert_not_called()
    catalog.membership(graph.scope.workspace, graph.project, reading.graph.scope.principal, "reader")
    for changed in (replace(attachment, mission_id="wrong"), replace(attachment, reservation_id="wrong"),
                    replace(attachment, run_payload={**attachment.run_payload, "engine": "wrong"}),
                    replace(attachment, handle=replace(attachment.handle, supervisor_pid=9999)),
                    replace(attachment, run_payload={**attachment.run_payload, "execution_host": "remote"})):
        rejected(StorageError, lambda: launch_recovery.adopt(service, persistence, observed, changed))
    before = graph.mutation_token()
    with patch("agentos.storage.process_registry.record", side_effect=RuntimeError("fixture process journal failure")):
        rejected(RuntimeError, lambda: launch_recovery.adopt(service, persistence, observed, attachment))
    assert graph.mutation_token() == before and graph.get(attachment.run_node_id) is None
    service.executor.matching_supervisors.return_value = [attachment]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: service._reconcile_launch_reservations(), range(3)))
    delivered = [item for rows in results for item in rows if item["action"] == "launch_supervisor_adopted"]
    assert len(delivered) == 1
    assert graph.mission_rows(mission_id="adopt-approved")[0]["state"] == "RUNNING"
    assert service.registry.get(attachment.run_node_id) == attachment.handle
    assert service._reconcile_launch_reservations() == []
    rejected(StorageError, lambda: guarded.put_node("Event", {}, {"creator": "old dispatcher"}))
    service.executor.launch.assert_not_called()
    service.executor.cancel.assert_not_called()
    # 2026-11-03 (Build 01M6HQKY4W): a dispatch cut after its supervisor started left the
    # Mission APPROVED while a queue note raised its version; the live supervisor is adopted.
    row, bumped, _ = prepared(service, "adopt-bumped")
    service._observe("adopt-bumped", "APPROVED", trigger="admission",
                     blocked="queued: concurrent dispatch won, waiting for its result")
    assert graph.mission_rows(mission_id="adopt-bumped")[0]["workflow_version"] > row["workflow_version"]
    service.executor.matching_supervisors.return_value = [bumped]
    adopted = [item["mission"] for item in service._reconcile_launch_reservations()
               if item["action"] == "launch_supervisor_adopted"]
    assert adopted == ["adopt-bumped"], adopted
    assert graph.mission_rows(mission_id="adopt-bumped")[0]["state"] == "RUNNING"
    assert service._reconcile_launch_reservations() == []
    # An interrupted launch whose supervisor is not found exactly (none, or more than one match)
    # is never adopted. Since 2026-10-23 (f7c2b291) the sweep then releases the claim of the still
    # APPROVED Mission, which dispatches again instead of queueing behind its own slot.
    for label, matches in (("adopt-missing", []), ("adopt-ambiguous", [attachment, attachment])):
        row, _, _ = prepared(service, label)
        service.executor.matching_supervisors.return_value = matches
        findings = service._reconcile_launch_reservations()
        assert [item["action"] for item in findings] == ["reconciliation_required", "capacity_no_run_released"], findings
        assert findings[0]["reason"] == "exact live supervisor unavailable"
        assert (findings[1]["reservation_id"], findings[1]["reason"]) == (row["reservation_id"], "no_run_recorded")
        assert graph.mission_rows(mission_id=label)[0]["state"] == "APPROVED"
        assert graph.get(row["run_id"]) is None
        released_aborted(service, admin, [row["reservation_id"]])
        assert service._reconcile_launch_reservations() == []
    service.executor.launch.assert_not_called()


def running_and_expiry(service, admin):
    graph = service.graph
    persistence = service._native_launch_reconcile.__self__
    store = persistence.capacity_store
    row, attachment, _ = prepared(service, "already-running")
    run = graph.put_node("Run", attachment.run_payload, {"creator": "agentos", "mission": attachment.mission_id}, node_id=attachment.run_node_id)
    graph.put_edge(attachment.mission_id, run.id, "executed_as")
    WorkflowStore(graph.database).apply(graph.scope, graph.project, ObservedEvent(mission_id=attachment.mission_id,
        to_state="RUNNING", trigger="launch", expected_version=1, run_id=run.id), key="already-running:launch")
    service.executor.matching_supervisors.return_value = [attachment]
    assert service._reconcile_launch_reservations()[0]["action"] == "launch_supervisor_adopted"
    assert graph.mission_rows(mission_id=attachment.mission_id)[0]["workflow_version"] == 2
    live, attached, _ = prepared(service, "live-owner", interrupt=False)
    unused, _, _ = prepared(service, "never-dispatched", begin=False, interrupt=False)
    stranded, _, _ = prepared(service, "dispatched-no-run", interrupt=False)
    service.executor.matching_supervisors.reset_mock()
    assert service._reconcile_launch_reservations() == []
    service.executor.matching_supervisors.assert_not_called()
    time.sleep(1.1)
    # Nothing calls expire() for the sweep: an expired lease is settled by reconcile itself.
    # The owner's supervisor is adopted; the never-begun and the dispatched-but-unrecorded
    # launches (a restart between claim and Run record) release their slots and stay APPROVED.
    service.executor.matching_supervisors.return_value = [attached]
    findings = service._reconcile_launch_reservations()
    assert findings[0]["run"] == attached.run_node_id and findings[0]["action"] == "launch_supervisor_adopted"
    released = {item["reservation_id"]: item for item in findings if item["action"] == "capacity_no_run_released"}
    assert set(released) == {unused["reservation_id"], stranded["reservation_id"]}
    assert {item["reason"] for item in released.values()} == {"no_run_recorded"}
    assert graph.mission_rows(mission_id="dispatched-no-run")[0]["state"] == "APPROVED"
    assert graph.get(stranded["run_id"]) is None
    with store._access() as conn:
        statuses = {row["reservation_id"]: row["status"] for row in conn.execute(
            "SELECT reservation_id,status FROM capacity_claims WHERE reservation_id = ANY(%s)",
            ([live["reservation_id"], unused["reservation_id"], stranded["reservation_id"]],))}
    assert statuses == {identity: "released" for identity in statuses} and len(statuses) == 3
    released_aborted(service, admin, [unused["reservation_id"], stranded["reservation_id"]])
    assert service._reconcile_launch_reservations() == []
    # A changed workflow cannot be recovered from an earlier snapshot.
    changed, attachment, _ = prepared(service, "cancelled-launch")
    observed = row_for(service, changed["reservation_id"])
    WorkflowStore(graph.database).apply(graph.scope, graph.project, WorkflowCommand(mission_id=attachment.mission_id,
        to_state="CANCELLED", trigger="cancel", expected_version=1), key="cancelled-launch:cancel")
    rejected(StorageError, lambda: launch_recovery.adopt(service, persistence, observed, attachment))
    assert graph.get(attachment.run_node_id) is None
    findings = service._reconcile_launch_reservations()
    assert len(findings) == 1
    assert findings[0]["reservation_id"] == changed["reservation_id"]
    assert findings[0]["reason"] == "no_run_recorded"
    with store._access() as conn:
        claim = conn.execute("SELECT status FROM capacity_claims WHERE reservation_id=%s",
                             (changed["reservation_id"],)).fetchone()
    assert claim["status"] == "released"
    released_aborted(service, admin, [changed["reservation_id"]])


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-launch-recovery-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "launch recovery")
        catalog = IdentityAdmin(admin)
        host, other_host = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "second")
        catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                adoption_cases(service, reading, admin)
                running_and_expiry(service, admin)
                with mission_services(database, scope, reader, project, other_host, root) as (alternate, _):
                    alternate.executor = Mock()
                    assert alternate._reconcile_launch_reservations() == []
                    alternate.executor.matching_supervisors.assert_not_called()
                    exercise_startup(service, reading, alternate=alternate)
                blobs = BlobStore(root / "bodies")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        recovery.fence_project(restored_db, scope, project, reason="fixture old workers stopped")
                        with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _):
                            fresh.executor = Mock()
                            assert fresh._reconcile_launch_reservations() == []
                            fresh.executor.matching_supervisors.assert_not_called()
                            restored_startup(fresh)
                    finally:
                        restored_db.close()
                exercise_startup_epoch(service)
                service.executor.matching_supervisors.reset_mock()
                rejected(StorageError, service._reconcile_launch_reservations)
                service.executor.matching_supervisors.assert_not_called()
            return {"approved_and_running_adoption_atomic": True, "duplicate_adoption_and_old_writes_fenced": True,
                    "barrier_reader_host_and_recovery_denial": True, "attachment_mismatch_and_workflow_change_denied": True,
                    "live_owner_and_never_dispatched_claims_not_adopted": True,
                    "missing_or_ambiguous_supervisor_claims_released_for_redispatch": True,
                    "expired_unrecorded_dispatch_released_by_reconcile": True,
                    "no_run_release_aborts_reservation_with_equal_launch_history": True,
                    "cold_restore_requires_fencing": True, "startup_reader_host_identity_and_mid_poll_epoch_denials": True,
                    "real_process_or_provider_calls": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
