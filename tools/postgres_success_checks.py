"""Native successful-outcome verification in disposable local Git worktrees."""

import copy
import json
from pathlib import Path
from unittest.mock import patch

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.worktrees import WorktreeManager
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from tools.postgres_rehearsal import bound_approval


def exercise_success(service, root, payload):
    graph = service.graph
    workflow = WorkflowStore(graph.database)
    manager = WorktreeManager(repository_root=payload["repository"]["root"], allocation_root=root / "success-worktrees")
    for label, commands, expected in (
        ("native-satisfied", [["/usr/bin/true"]], "ALREADY_SATISFIED"),
        ("native-unverified", [], "FAILED"),
        ("native-verification-failed", [["/usr/bin/false"]], "FAILED"),
    ):
        body = copy.deepcopy(payload)
        body["engine"], body["verification_commands"] = "claude", commands
        workflow.create(graph.scope, graph.project, mission_id=label, goal=body["goal"], key=label, mission_payload=body,
                        decision_id=bound_approval(graph, body))
        workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")
        run_id = f"run-{label}"
        allocation = manager.allocate(run_id=run_id, base_commit=body["repository"]["base_commit"], branch_name=f"agentos/{label}")
        paths = RunPaths(root / "success-outcomes" / run_id)
        paths.run_dir.mkdir(parents=True)
        paths.outcome.write_text(json.dumps({"status": "succeeded", "provider_exit_code": 0}))
        (paths.run_dir / "stdout").write_text("AGENTOS-NO-CHANGES: the base already satisfies the request")
        (paths.run_dir / "stderr").write_text("")
        try:
            service._register_local_run(mission_id=label, run_id=run_id, handle=ProcessHandle(run_id, 4242, paths),
                run_payload={"engine": "claude", "supervisor_pid": 4242, "run_dir": str(paths.run_dir),
                             "allocation": allocation.to_dict()}, codex_execution={}, cursor=service._cursor(label))
            with patch.object(service.executor, "supervisor_alive", side_effect=AssertionError("must not probe fixture PID")):
                result = service.poll(mission_id=label)
            assert result["state"] == expected, (label, result["state"], result["blocked_reason"])
            evidence = [node for _, node in graph.neighbors(run_id, edge_type="produced") if node.type == "Evidence"]
            assert len([node for node in evidence if node.payload.get("schema") == "executor-decision-ledger.v1"]) == 1
            verified = [node for node in evidence if node.payload.get("passed") is True]
            assert bool(verified) == (expected == "ALREADY_SATISFIED")
            assert graph.produced_events(run_id, kind="run.usage")
            with graph.database.transaction(graph.scope) as conn:
                pending = conn.execute("SELECT effect,state FROM effects WHERE project_id=%s AND mission_id=%s "
                                       "AND source_position=(SELECT source_position FROM missions WHERE project_id=%s AND id=%s) "
                                       "AND state<>'delivered'", (graph.project, label, graph.project, label)).fetchall()
                assert not pending, pending
            before = graph.mutation_token()
            assert service.poll(mission_id=label)["state"] == expected
            assert graph.mutation_token() == before
        finally:
            if Path(allocation.worktree_path).exists():
                manager.cleanup(allocation, force=True)
