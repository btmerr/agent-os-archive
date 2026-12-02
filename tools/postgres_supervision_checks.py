"""Real local fixture supervisors on native storage, with no model providers."""

import copy
from pathlib import Path
import sys
import time
from unittest.mock import patch

from agentos.runner.process import launch
from agentos.runner.worktrees import WorktreeManager
from agentos.service import MissionService
from agentos.storage.database import Scope, StorageError
from agentos.storage.dispatch_worker import DispatchWorker
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from tools.postgres_rehearsal import bound_approval
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected


def exercise_supervision(admin, database, scope, reader, host, root, payload):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "real fixture supervisors")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    # Checkout bindings identify projects, so this fixture owns a separate
    # checkout path, backed only by the existing disposable repository.
    from tests.support import git
    repository = root / "supervised-repository"
    git(root, "clone", "--no-hardlinks", payload["repository"]["root"], str(repository))
    repository = repository.resolve()
    catalog.bind_checkout(scope.workspace, host, str(repository), project)
    graph = ProjectGraph(database, scope, project)
    def service_for(target):
        return MissionService(target, state_root=root / "supervised-state", engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(target, host=host, notification_channels=[]))
    service = service_for(graph)
    reading = service_for(ProjectGraph(database, Scope(scope.workspace, reader), project))
    workflow = WorkflowStore(database)
    manager = WorktreeManager(repository_root=repository, allocation_root=root / "supervised-worktrees")
    script = (
        "from pathlib import Path\nimport sys,time\n"
        "Path(sys.argv[1]).touch()\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
        "print('AGENTOS-NO-CHANGES: fixture base satisfies the request')\n"
    )
    for mode in ("success", "cancel", "fenced"):
        label = f"supervised-{mode}"
        body = copy.deepcopy(payload)
        body["repository"]["root"] = str(repository)
        body["engine"], body["verification_commands"] = "claude", [["/usr/bin/true"]]
        workflow.create(scope, project, mission_id=label, goal=body["goal"], key=label, mission_payload=body,
                        decision_id=bound_approval(graph, body))
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")
        ready, release = root / f"{label}.ready", root / f"{label}.release"
        handles, allocations = [], []
        def start(bound, reservation):
            run_id = reservation["run_id"]
            allocation = manager.allocate(run_id=run_id, base_commit=body["repository"]["base_commit"], branch_name=f"agentos/{label}")
            allocations.append(allocation)
            run_dir = (service.state_root / "runs" / run_id).resolve()
            run_payload = {"engine": "claude", "run_dir": str(run_dir), "allocation": allocation.to_dict()}
            handle = launch(run_node_id=run_id, run_dir=run_dir,
                argv=[sys.executable, "-B", "-c", script, str(ready), str(release)], cwd=Path(allocation.worktree_path),
                prompt="disposable fixture", environment={"PATH": "/usr/bin:/bin"}, timeout_seconds=30,
                poll_interval_seconds=0.01, stdin_mode="devnull",
                attachment={"mission_id": label, "reservation_id": str(reservation["reservation_id"]),
                            "run_node_id": run_id, "run_payload": run_payload})
            handles.append(handle)
            bound_service = service_for(bound)
            try:
                bound_service._register_local_run(mission_id=label, run_id=run_id, handle=handle,
                    run_payload={**run_payload, "supervisor_pid": handle.supervisor_pid}, codex_execution={},
                    cursor=bound_service._cursor(label))
            finally:
                assert bound_service.notifier.close() == []
        try:
            result = DispatchWorker(graph, host=host, launch=start).run(
                label, expected_workflow_version=1, engine_cap=10, repository_cap=10)
            handle = handles[0]
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists() and handle.outcome() is None
            assert result["run_id"] == handle.run_node_id and result["claim"]["status"] == "released"
            # Poll the live supervisor through its recorded attachment and
            # real idle sample, without manufacturing a process observation.
            assert service.reconcile()[-1]["state"] == "RUNNING"
            with patch.object(reading.executor, "cancel", side_effect=AssertionError("reader must not stop fixture")) as cancel:
                rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.cancel(label))
                cancel.assert_not_called()
            assert handle.outcome() is None
            if mode == "success":
                release.touch()
                assert handle.wait(timeout_seconds=10)["status"] == "succeeded"
                assert service.reconcile()[-1]["state"] == "ALREADY_SATISFIED"
            elif mode == "cancel":
                assert service.cancel(label)["state"] == "CANCELLED"
                assert handle.wait(timeout_seconds=10)["status"] == "cancelled"
            else:
                fence_project(database, scope, project, reason="disposable restore fence")
                with patch.object(service.executor, "cancel", side_effect=AssertionError("fenced worker must not stop fixture")) as cancel:
                    rejected(StorageError, lambda: service.cancel(label))
                    cancel.assert_not_called()
                assert handle.outcome() is None
                fresh = service_for(graph)
                try:
                    rejected(StorageError, lambda: fresh.cancel(label))
                finally:
                    assert fresh.notifier.close() == []
        finally:
            # Only fixture-owned handles are waited here. Releasing their
            # private marker stops even a failed assertion's child cleanly.
            release.touch()
            for handle in handles:
                handle.wait(timeout_seconds=35)
            for allocation in allocations:
                if Path(allocation.worktree_path).exists():
                    manager.cleanup(allocation, force=True)
    assert service.notifier.close() == reading.notifier.close() == []
