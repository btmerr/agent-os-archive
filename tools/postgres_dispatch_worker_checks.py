"""Native dispatch lifecycle with recorded fake handles and no live executors."""

from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.service import MissionService
from agentos.storage.database import StorageError
from agentos.storage.dispatch_worker import DispatchWorker
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected


def exercise_dispatch_worker(admin, database, scope, host, root):
    from psycopg.errors import SerializationFailure
    from agentos.storage import database as database_module

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "dispatch worker fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    graph = ProjectGraph(database, scope, project)
    workflow = WorkflowStore(database)
    calls, saved = [], []

    def approve(label):
        workflow.create(scope, project, mission_id=label, goal=label, key=label,
            mission_payload={"goal": label, "engine": "fixture", "writable_paths": [f"{label}.py"],
                             "repository": {"root": f"/fixture/{project}"}})
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")

    def register(bound, reservation):
        service = MissionService(bound, state_root=root / "dispatch-worker", engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(bound, host=host, notification_channels=[]))
        paths = RunPaths(root / "never-started" / reservation["run_id"])
        handle = ProcessHandle(reservation["run_id"], 4242, paths)
        service._register_local_run(mission_id=reservation["mission_id"], run_id=reservation["run_id"], handle=handle,
            run_payload={"engine": "fixture", "supervisor_pid": 4242, "run_dir": str(paths.run_dir)},
            codex_execution={}, cursor=service._cursor(reservation["mission_id"]))
        assert service.notifier.close() == [] and not paths.run_dir.exists()

    def launch(bound, reservation):
        calls.append(reservation["mission_id"])
        saved.append(bound)
        time.sleep(3.2)
        register(bound, reservation)

    worker = DispatchWorker(graph, host=host, launch=launch, lease_seconds=3)
    def run(label):
        return worker.run(label, expected_workflow_version=1, engine_cap=100, repository_cap=100)
    approve("worker-once")
    def compete():
        try:
            return run("worker-once")
        except StorageError as exc:
            assert str(exc) in {"storage.capacity_claim_already_recorded", "storage.launch_workflow_changed"}, str(exc)
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: compete(), range(2)))
    assert calls == ["worker-once"] and len([result for result in results if result]) == 1
    result = next(result for result in results if result)
    assert result["claim"]["status"] == "released" and result["claim"]["version"] >= 5
    assert workflow.get(scope, project, "worker-once")["run_id"] == result["run_id"]
    rejected(StorageError, lambda: saved[0].put_node("Event", {}, {"creator": "late callback"}))
    rejected(StorageError, lambda: run("worker-once"))
    assert calls == ["worker-once"]

    approve("worker-snapshot-race")
    def snapshot_race(bound, reservation):
        thread = threading.get_ident()
        entries, bodies = [], []
        original_require = database_module.require_project
        def conflict_once(*args, **kwargs):
            if threading.get_ident() == thread:
                entries.append(1)
                if len(entries) == 1:
                    raise SerializationFailure("fixture snapshot setup race")
            return original_require(*args, **kwargs)
        with patch.object(database_module, "require_project", side_effect=conflict_once):
            with bound.database.transaction(bound.scope, snapshot=True):
                bodies.append(1)
        assert len(entries) == 2 and len(bodies) == 1
        def failing_body():
            with bound.transaction() as transaction:
                bodies.append(1)
                transaction.put_node("Event", {}, {"creator": "fixture"}, node_id="snapshot-body-rollback")
                raise SerializationFailure("fixture failure after caller entered")
        rejected(SerializationFailure, failing_body)
        assert len(bodies) == 2 and graph.get("snapshot-body-rollback") is None
        register(bound, reservation)
    worker.launch = snapshot_race
    assert run("worker-snapshot-race")["claim"]["status"] == "released"

    def claim(label):
        with database.transaction(scope) as conn:
            return conn.execute("SELECT * FROM capacity_claims WHERE project_id=%s AND mission_id=%s", (project, label)).fetchone()

    for registered in (False, True):
        label = f"worker-response-lost-{registered}"
        approve(label)
        def fail(bound, reservation):
            saved.append(bound)
            if registered:
                register(bound, reservation)
            raise RuntimeError("fixture provider response may be lost")
        worker.launch = fail
        rejected(RuntimeError, lambda: run(label))
        held = claim(label)
        assert held["status"] == "reconciliation_required" and held["token"] is None
        evidence = graph.produced_events(label, kind="launch.dispatch_interrupted")
        assert len(evidence) == 1 and evidence[0].payload["code"] == "RuntimeError"
        rejected(StorageError, lambda: saved[-1].put_node("Event", {}, {"creator": "late failed callback"}))
        rejected(StorageError, lambda: run(label))

    approve("worker-renewal-failed")
    worker.launch = lambda *_: (_ for _ in ()).throw(AssertionError("must not invoke callback"))
    with patch.object(worker.store, "renew", side_effect=StorageError("fixture renew failure")):
        rejected(StorageError, lambda: run("worker-renewal-failed"))
    assert claim("worker-renewal-failed")["status"] == "reconciliation_required"

    approve("worker-heartbeat-failed")
    original_renew = worker.store.renew
    renewals = []
    def lose_renewal(*args, **kwargs):
        renewals.append(1)
        if len(renewals) > 1:
            raise StorageError("fixture.heartbeat_lost")
        return original_renew(*args, **kwargs)
    def late_result(bound, reservation):
        saved.append(bound)
        time.sleep(1.3)
        register(bound, reservation)
    worker.launch = late_result
    with patch.object(worker.store, "renew", side_effect=lose_renewal):
        rejected(StorageError, lambda: run("worker-heartbeat-failed"))
    assert len(renewals) > 1 and claim("worker-heartbeat-failed")["status"] == "reconciliation_required"
    rejected(StorageError, lambda: saved[-1].put_node("Event", {}, {"creator": "late heartbeat callback"}))
    assert graph.produced_events("worker-heartbeat-failed", kind="launch.dispatch_interrupted")[0].payload["code"] == "fixture.heartbeat_lost"

    approve("worker-no-run")
    worker.launch = lambda *_: None
    rejected(StorageError, lambda: run("worker-no-run"))
    assert claim("worker-no-run")["status"] == "reconciliation_required"

    approve("worker-cancelled")
    def cancelled(bound, reservation):
        workflow.apply(scope, project, WorkflowCommand(mission_id="worker-cancelled", to_state="CANCELLED", trigger="cancel",
                       expected_version=1), key="cancel-worker")
        rejected(StorageError, lambda: bound.put_node("Event", {}, {"creator": "cancelled callback"}))
    worker.launch = cancelled
    rejected(StorageError, lambda: run("worker-cancelled"))
    assert claim("worker-cancelled")["status"] == "reconciliation_required"
    assert not any(thread.name.startswith("dispatch-lease-") for thread in threading.enumerate())
