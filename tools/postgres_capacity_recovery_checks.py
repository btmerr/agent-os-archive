"""Recorded-outcome reconciliation using fake handles, never live processes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.storage import launch_recovery
from agentos.storage.capacity import CapacityStore, occupants
from agentos.storage.database import Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.process_registry import PostgresProcessRegistry
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand
from tools.postgres_core_proof import rejected


def approved(fx, label, engine="fixture"):
    fx.workflow.create(fx.scope, fx.project, mission_id=label, goal=label, key=label,
        mission_payload={"goal": label, "engine": engine, "writable_paths": [f"{label}.py"],
                         "repository": {"root": f"/fixture/{fx.project}"}})
    fx.workflow.apply(fx.scope, fx.project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                      expected_version=0), key=f"approve:{label}")
    return fx.store.reservations.reserve(label, 1, owner="fixture")[0]


def held(fx, label, engine="fixture"):
    reservation = approved(fx, label, engine)
    identity = reservation["reservation_id"]
    claim = fx.store.claim(identity, engine_cap=100, repository_cap=100)
    token = UUID(claim["token"])
    fx.store.begin(identity, token)
    guarded = fx.store.dispatch_graph(identity, token)
    return identity, reservation["run_id"], guarded, token


def cancel(fx, label, version=2):
    fx.workflow.apply(fx.scope, fx.project, WorkflowCommand(mission_id=label, to_state="CANCELLED", trigger="cancel",
                      expected_version=version), key=f"cancel:{label}")


def recorded(fx, label, status=None, *, engine="fixture", cancelled=True):
    identity, run_id, guarded, token = held(fx, label, engine)
    guarded.put_node("Run", {"supervisor_pid": 4242, "run_dir": "/fixture/no-process"},
                     {"creator": "fixture", "mission": label}, node_id=run_id)
    guarded.put_edge(label, run_id, "executed_as")
    fx.workflow.apply(fx.scope, fx.project, ObservedEvent(mission_id=label, to_state="RUNNING", trigger="launch",
                      run_id=run_id, expected_version=1), key=f"run:{label}")
    fx.registry.record(ProcessHandle(run_id, 4242, RunPaths(Path("/fixture/no-process"))))
    if status:
        fx.registry.mark(run_id, status)
    if cancelled:
        cancel(fx, label)
    return identity, run_id, token


def settled(fx, expected, store=None):
    """One ordinary writer settlement pass; never a direct release."""
    found = launch_recovery.settle_stopped(SimpleNamespace(capacity_store=store or fx.store))
    assert [(item["mission"], item["action"]) for item in found] == expected, found
    return found


def occupying(fx):
    with fx.database.transaction(fx.scope) as conn:
        return {row["mission_id"] for row in occupants(conn, fx.scope)}


def settle_released(fx, terminal, reconcile):
    """Release once by settlement; for ``finished`` it races a direct reconciliation."""
    def race():
        try:
            return reconcile()
        except StorageError as exc:
            assert str(exc) == "storage.capacity_reconciliation_changed", str(exc)
            return None

    def settle():
        found = launch_recovery.settle_stopped(SimpleNamespace(capacity_store=fx.store))
        assert all(item["action"] == "capacity_reconciled" or item["reason"] == "storage.capacity_reconciliation_changed"
                   for item in found), found
        return next((item for item in found if item["action"] == "capacity_reconciled"), None)
    if terminal == "stopped":  # Cancel-then-mark settles through the ordinary writer pass.
        results = [settle(), None]
    else:  # A settlement pass racing a direct reconciliation still records one Receipt.
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda work: work(), (settle, race)))
    released = [result for result in results if result]
    assert len(released) == 1, results
    return released[0]


def exercise_mark_first(fx):
    """Mark-then-cancel: a finished process alone cannot settle a Mission still recorded RUNNING."""
    from tools.postgres_capacity_proof import denied
    _, run_id, _ = recorded(fx, "settle-mark-first", "finished", engine="settle-engine", cancelled=False)
    settled(fx, [])
    cancel(fx, "settle-mark-first")
    following = approved(fx, "settle-next", "settle-engine")["reservation_id"]
    denied("storage.capacity_engine_full", lambda: fx.store.claim(following, engine_cap=1, repository_cap=100))
    receipt = fx.graph.require(settled(fx, [("settle-mark-first", "capacity_reconciled")])[0]["receipt_id"])
    assert receipt.payload["effect"] == "capacity_reconciled" and receipt.payload["run"] == run_id
    assert [node.id for _, node in fx.graph.neighbors(run_id, edge_type="receipt_of", direction="in")] == [receipt.id]
    settled(fx, [])
    restarted = SimpleNamespace(capacity_store=CapacityStore(fx.graph, host=fx.host),
                                registry=PostgresProcessRegistry(fx.database, fx.scope, fx.project, host=fx.host))
    assert launch_recovery.settle_stopped(restarted) == []
    assert len(fx.graph.neighbors(run_id, edge_type="receipt_of", direction="in")) == 1
    assert "settle-mark-first" not in occupying(fx)
    assert fx.store.claim(following, engine_cap=1, repository_cap=100)["status"] == "reserved"


def exercise_held_claims(fx):
    """Any recorded process holds: running, lost, orphaned and expired-with-process stay.

    A launch that never recorded a Run or a process row is abandoned, not uncertain: the
    sweep releases it whether its Mission was cancelled (recover-missing) or is still
    APPROVED after an interrupted dispatch (settle-approved), so the Mission dispatches
    again instead of queueing behind its own slot (2026-10-23 f7c2b291; 2026-10-27).
    """
    for status in ("running", "lost", "orphaned"):
        recorded(fx, f"settle-{status}", None if status == "running" else status)
    expired, _, token = recorded(fx, "settle-expired", cancelled=False)
    fx.store.renew(expired, token, lease_seconds=1)
    time.sleep(1.1)
    fx.store.expire()
    cancel(fx, "settle-expired")
    hold, _, _, token = held(fx, "settle-approved")
    fx.store.interrupt_dispatch(hold, token, code="fixture.interrupted")
    released = settled(fx, [("recover-missing", "capacity_no_run_released"), ("settle-approved", "capacity_no_run_released")])
    assert {item["reason"] for item in released} == {"no_run_recorded"}
    assert fx.graph.mission_rows(mission_id="settle-approved")[0]["state"] == "APPROVED"
    settled(fx, [])
    holding = {"settle-running", "settle-lost", "settle-orphaned", "settle-expired"}
    assert holding <= occupying(fx), occupying(fx)
    assert not {"recover-missing", "settle-approved"} & occupying(fx), occupying(fx)
    return holding


def exercise_fenced_holds(fx, fresh, holding):
    from tools.postgres_capacity_proof import denied
    denied("storage.capacity_worker_fenced", lambda: launch_recovery.settle_stopped(SimpleNamespace(capacity_store=fx.store)))
    settled(fx, [], fresh)
    assert holding <= occupying(fx)


def exercise_capacity_recovery(admin, database, scope, reader, host):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "capacity recovery fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    graph = ProjectGraph(database, scope, project)
    store = CapacityStore(graph, host=host)
    registry = PostgresProcessRegistry(database, scope, project, host=host)
    workflow = WorkflowStore(database)
    fx = SimpleNamespace(database=database, scope=scope, project=project, host=host, graph=graph, store=store,
                         registry=registry, workflow=workflow)

    for terminal in ("stopped", "finished"):
        label = f"recover-{terminal}"
        identity, run_id, guarded, _ = held(fx, label)
        run = guarded.put_node("Run", {"supervisor_pid": 4242, "run_dir": "/fixture/no-process"},
            {"creator": "fixture", "mission": label}, node_id=run_id)
        workflow.apply(scope, project, ObservedEvent(mission_id=label, to_state="RUNNING", trigger="launch",
                       run_id=run_id, expected_version=1), key=f"run:{label}")
        registry.record(ProcessHandle(run_id, 4242, RunPaths(Path("/fixture/no-process"))))
        cancel(fx, label)
        def reconcile():
            return store.reconcile_stopped(identity, expected_version=2)
        rejected(StorageError, reconcile)  # Still recorded running.
        settled(fx, [])
        for ambiguous in ("lost", "orphaned"):
            registry.mark(run_id, ambiguous)
            rejected(StorageError, reconcile)
            settled(fx, [])
        registry.mark(run_id, terminal)
        rejected(StorageError, reconcile)  # Exact asserted Mission -> Run edge is absent.
        settled(fx, [(label, "reconciliation_required")])
        graph.put_edge(label, run_id, "executed_as")
        reading = CapacityStore(ProjectGraph(database, Scope(scope.workspace, reader), project), host=host)
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.reconcile_stopped(identity, expected_version=2))
        rejected((psycopg.errors.InsufficientPrivilege, StorageError), lambda: settled(fx, [], reading))
        catalog.membership(scope.workspace, project, reader, "writer")
        rejected(StorageError, lambda: reading.reconcile_stopped(identity, expected_version=2))
        catalog.membership(scope.workspace, project, reader, "reader")
        alternate = CapacityStore(graph, host=catalog.host(scope.workspace, f"wrong-host-{terminal}"))
        rejected(StorageError, lambda: alternate.reconcile_stopped(identity, expected_version=2))
        settled(fx, [], alternate)
        rejected(StorageError, lambda: store.reconcile_stopped(identity, expected_version=1))
        before = graph.mutation_token()
        with patch("agentos.storage.capacity.record", side_effect=RuntimeError("fixture journal unavailable")):
            rejected(RuntimeError, reconcile)
        assert graph.mutation_token() == before
        with database.transaction(scope) as conn:
            assert conn.execute("SELECT status FROM launch_reservations WHERE reservation_id=%s", (identity,)).fetchone()["status"] == "reserved"
            assert label in {row["mission_id"] for row in occupants(conn, scope)}
        receipt = graph.require(settle_released(fx, terminal, reconcile)["receipt_id"])
        assert receipt.payload["observed_status"] == terminal and receipt.payload["run"] == run.id
        assert len(graph.neighbors(run.id, edge_type="receipt_of", direction="in")) == 1
        rejected(StorageError, lambda: guarded.put_node("Event", {}, {"creator": "stale dispatcher"}))
        with database.transaction(scope) as conn:
            assert label not in {row["mission_id"] for row in occupants(conn, scope)}
            assert conn.execute("SELECT status FROM launch_reservations WHERE reservation_id=%s", (identity,)).fetchone()["status"] == "resolved"
        settled(fx, [])
    exercise_mark_first(fx)
    # No Run was ever recorded: cancellation cannot establish the external outcome.
    identity, _, _, _ = held(fx, "recover-missing")
    cancel(fx, "recover-missing", 1)
    rejected(StorageError, lambda: store.reconcile_stopped(identity, expected_version=2))
    # Process completion alone cannot clear a Mission still recorded RUNNING.
    running, run_id, guarded, token = held(fx, "recover-running")
    guarded.put_node("Run", {"supervisor_pid": 4242, "run_dir": "/fixture/no-process"},
                    {"creator": "fixture", "mission": "recover-running"}, node_id=run_id)
    guarded.put_edge("recover-running", run_id, "executed_as")
    workflow.apply(scope, project, ObservedEvent(mission_id="recover-running", to_state="RUNNING", trigger="launch",
                   run_id=run_id, expected_version=1), key="recover-running-launch")
    registry.record(ProcessHandle(run_id, 4242, RunPaths(Path("/fixture/no-process"))))
    registry.mark(run_id, "finished")
    store.renew(running, token, lease_seconds=1)
    time.sleep(1.1)
    store.expire()
    rejected(StorageError, lambda: store.reconcile_stopped(running, expected_version=3))
    workflow.apply(scope, project, ObservedEvent(mission_id="recover-running", to_state="VERIFYING", trigger="verify_begin",
                   expected_version=2), key="recover-running-verifying")
    assert store.reconcile_stopped(running, expected_version=3)["status"] == "released"
    with database.transaction(scope) as conn:
        active = [row for row in occupants(conn, scope) if row["mission_id"] == "recover-running"]
        assert len(active) == 1 and active[0]["host_id"] is None
    holding = exercise_held_claims(fx)
    fence_project(database, scope, project, reason="fixture restored epoch")
    rejected(StorageError, lambda: store.reconcile_stopped(identity, expected_version=2))
    fresh = CapacityStore(graph, host=host)
    rejected(StorageError, lambda: fresh.reconcile_stopped(identity, expected_version=2))
    exercise_fenced_holds(fx, fresh, holding)
