"""Cancellation races on disposable native state; no processes or providers."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import UUID

from agentos.service import MissionService
from agentos.storage.capacity import CapacityStore, occupants
from agentos.storage.database import Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected


def exercise_cancellation(admin, database, scope, reader, host, root):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "cancellation fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    workflow = WorkflowStore(database)
    service = MissionService(graph, state_root=root / "cancel", engines={}, oracle_transports={},
        persistence=PostgresServicePersistence(graph, host=host, notification_channels=[]))

    def claim(label):
        workflow.create(scope, project, mission_id=label, goal=label, key=label,
            mission_payload={"goal": label, "engine": "fixture", "writable_paths": [f"{label}.py"],
                             "repository": {"root": f"/fixture/{project}"}})
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED",
                       trigger="approve", expected_version=0), key=f"approve:{label}")
        row, _ = store.reservations.reserve(label, 1, owner="fixture")
        identity = row["reservation_id"]
        held = store.claim(identity, engine_cap=100, repository_cap=100)
        return identity, UUID(held["token"])

    def cancel(label, caller=scope):
        return workflow.apply(caller, project, WorkflowCommand(mission_id=label, to_state="CANCELLED",
                              trigger="cancel", expected_version=1), key=f"cancel:{label}")

    def status(identity):
        with database.transaction(scope) as conn:
            return conn.execute("SELECT status,token,lease_until FROM capacity_claims WHERE reservation_id=%s",
                                (identity,)).fetchone()

    identity, token = claim("cancel-unused")
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: cancel("cancel-unused", Scope(scope.workspace, reader)))
    with patch("agentos.storage.capacity_history.record", side_effect=RuntimeError("fixture journal failure")):
        rejected(RuntimeError, lambda: cancel("cancel-unused"))
    assert graph.mutation_token() == before
    assert status(identity)["status"] == "reserved"
    assert workflow.get(scope, project, "cancel-unused")["state"] == "APPROVED"
    # Public cancellation exercises normal effects and show, without a Run to stop.
    result = service.cancel("cancel-unused")
    assert result["state"] == "CANCELLED"
    assert status(identity) == {"status": "released", "token": None, "lease_until": None}
    rejected(StorageError, lambda: store.begin(identity, token))

    identity, token = claim("cancel-dispatched")
    store.begin(identity, token)
    guarded = store.dispatch_graph(identity, token)
    cancel("cancel-dispatched")
    assert status(identity) == {"status": "reconciliation_required", "token": None, "lease_until": None}
    before = graph.mutation_token()
    rejected(StorageError, lambda: guarded.put_node("Event", {}, {"creator": "stale dispatcher"}))
    rejected(StorageError, lambda: store.renew(identity, token))
    rejected(StorageError, lambda: store.release_unused(identity, token))
    assert graph.mutation_token() == before
    # A repeated command returns its recorded result without advancing history.
    cancel("cancel-dispatched")
    assert graph.mutation_token() == before

    for index in range(4):
        label = f"cancel-race-{index}"
        identity, token = claim(label)
        def begin():
            try:
                store.begin(identity, token)
                return True
            except StorageError as exc:
                assert str(exc) == "storage.capacity_claim_not_live", str(exc)
                return False
        with ThreadPoolExecutor(max_workers=2) as workers:
            dispatched = workers.submit(begin)
            cancelled = workers.submit(cancel, label)
            assert cancelled.result()["state"] == "CANCELLED"
            expected = "reconciliation_required" if dispatched.result() else "released"
        assert status(identity) == {"status": expected, "token": None, "lease_until": None}
        rejected(StorageError, lambda: store.begin(identity, token))
    with database.transaction(scope) as conn:
        active = {row["mission_id"] for row in occupants(conn, scope)}
        assert "cancel-dispatched" in active and "cancel-unused" not in active
        pending = conn.execute("SELECT e.effect,e.state FROM effects e JOIN missions m "
                               "ON m.workspace_id=e.workspace_id AND m.id=e.mission_id "
                               "AND m.source_position=e.source_position WHERE e.project_id=%s "
                               "AND e.state<>'delivered' AND e.mission_id='cancel-unused'", (project,)).fetchall()
        assert not pending, pending
    assert service.notifier.close() == []
    assert not list((root / "cancel").rglob("*.db"))
