"""Native terminal observations from disposable files, never live PIDs."""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
from unittest.mock import patch

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.service import MissionService
from agentos.storage.database import Scope
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from tools.postgres_rehearsal import bound_approval
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected


def exercise_run_observations(admin, database, scope, reader, host, root, payload):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "terminal observations fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    graph = ProjectGraph(database, scope, project)
    def service_for(target):
        return MissionService(target, state_root=root / "terminal-observations", engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(target, host=host, notification_channels=[]))
    service = service_for(graph)
    reading = service_for(ProjectGraph(database, Scope(scope.workspace, reader), project))
    workflow = WorkflowStore(database)
    failed = {"status": "provider_failed", "provider_exit_code": 1,
              "started_at": "2026-09-09T12:00:00Z", "observed_at": "2026-09-09T12:00:03Z"}

    def running(label, outcome=failed):
        body = copy.deepcopy(payload)
        body["engine"] = "claude"
        workflow.create(scope, project, mission_id=label, goal=body["goal"], key=label, mission_payload=body,
                        decision_id=bound_approval(graph, body))
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")
        paths = RunPaths(root / "observed-outcomes" / label)
        paths.run_dir.mkdir(parents=True)
        paths.outcome.write_text(json.dumps(outcome))
        (paths.run_dir / "stderr").write_text("rate limit exceeded; retry after 60 seconds")
        (paths.run_dir / "stdout").write_text("")
        run_id = f"run:{label}"
        allocation = {"run_id": run_id, "repository_root": body["repository"]["root"],
                      "base_commit": body["repository"]["base_commit"], "branch_name": f"fixture/{label}",
                      "worktree_path": str(root / "absent-worktrees" / label), "created_at": failed["started_at"]}
        return service._register_local_run(mission_id=label, run_id=run_id, handle=ProcessHandle(run_id, 4242, paths),
            run_payload={"engine": "claude", "supervisor_pid": 4242, "run_dir": str(paths.run_dir), "allocation": allocation},
            codex_execution={}, cursor=service._cursor(label))

    run = running("terminal-once")
    before = graph.mutation_token()
    with patch.object(reading.executor, "cancel", side_effect=AssertionError("reader must never signal a PID")) as cancel:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.cancel("terminal-once"))
        cancel.assert_not_called()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._record_terminal_engine_quota(run, failed))
    assert reading._record_run_usage(run) is None
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: service._record_terminal_engine_quota(run, failed), range(4)))
    assert sum(result is not None for result in results) == 1
    with ThreadPoolExecutor(max_workers=4) as workers:
        usage = list(workers.map(lambda _: service._record_run_usage(run), range(4)))
    assert len({event.id for event in usage}) == 1
    assert usage[0].payload["wall_time_seconds"] == 3 and usage[0].payload["cost_usd"] is None
    assert not graph.produced_events(run.id, kind="run.usage.degraded")

    rollback = running("terminal-rollback")
    original_edge = GraphStore.put_edge
    def fail_edge(transaction, src, dst, kind, **options):
        if src == rollback.id:
            raise RuntimeError("fixture edge write failure")
        return original_edge(transaction, src, dst, kind, **options)
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", new=fail_edge):
        rejected(RuntimeError, lambda: service._record_terminal_engine_quota(rollback, failed))
        assert service._record_run_usage(rollback) is None
        rejected(RuntimeError, lambda: service._event(rollback.id, "run.finished", failed))
    assert graph.mutation_token() == before
    assert not graph.produced_events(rollback.id, kind="engine.quota")
    assert service._record_terminal_engine_quota(rollback, failed) is not None
    assert service._record_run_usage(rollback) is not None

    # The actual public poll consumes a fixture outcome. A PID is never probed
    # or signalled, and no executor, verifier, model, or provider can start.
    with patch.object(service.executor, "supervisor_alive", side_effect=AssertionError("must not probe fixture PID")):
        result = service.poll(mission_id="terminal-once")
    assert result["state"] == "FAILED"
    assert len(graph.produced_events(run.id, kind="run.finished")) == 1
    assert len(graph.produced_events(run.id, kind="engine.quota")) == 1
    assert len(graph.produced_events(run.id, kind="run.usage")) == 1
    assert all(row["run_node_id"] != run.id for row in service.registry.active())
    with database.transaction(scope) as conn:
        pending = conn.execute("SELECT effect,state FROM effects WHERE project_id=%s AND mission_id=%s "
                               "AND source_position=(SELECT source_position FROM missions WHERE project_id=%s AND id=%s) "
                               "AND state<>'delivered'", (project, "terminal-once", project, "terminal-once")).fetchall()
        assert not pending, pending
    before = graph.mutation_token()
    assert service.poll(mission_id="terminal-once")["state"] == "FAILED"
    assert graph.mutation_token() == before

    # A stale poll can retain real terminal evidence but cannot overwrite a
    # cancellation observed after it read the Mission version.
    stale_run = running("terminal-stale")
    stale = service._mission_row("terminal-stale")
    workflow.apply(scope, project, WorkflowCommand(mission_id="terminal-stale", to_state="CANCELLED", trigger="cancel",
                   expected_version=stale["workflow_version"]), key="cancel-terminal-stale")
    with patch.object(service, "_mission_row", side_effect=lambda identity: stale if identity == "terminal-stale" else service._maybe_mission_row(identity)):
        service.poll(mission_id="terminal-stale")
    assert service._mission_row("terminal-stale")["state"] == "CANCELLED"
    assert len(graph.produced_events(stale_run.id, kind="run.finished")) == 1
    assert service.notifier.close() == reading.notifier.close() == []
