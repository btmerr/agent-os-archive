"""Changed native candidate verification and scripted independent review."""

import copy
import json
import time
from pathlib import Path
from unittest.mock import patch

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.service import MissionService
from agentos import policy
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.blobs import BlobStore
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from agentos.mission import mission_digest
from tests.factories import ScriptedOracleTransport
from tests.support_scorer import FakeGradeScorer


def exercise_candidate(service, root, payload):
    for off_track, restart in ((False, False), (True, False), (False, True), (False, "owner"), (False, "failed")):
        _exercise_candidate(service, root, payload, off_track=off_track, restart=restart)


def _exercise_candidate(service, root, payload, *, off_track, restart):
    graph = service.graph
    label = "native-changed-candidate" + ("-off-track" if off_track else f"-{restart}-restart" if isinstance(restart, str) else "-restart" if restart else "")
    run_id = "run-" + label
    body = copy.deepcopy(payload)
    body["engine"] = "claude"
    body["limits"]["max_fix_runs"] = 0
    body["limits"]["max_diff_lines"] = 5
    body["repository"]["slug"] = None
    body["delivery"]["requires_human"] = False
    transport = ScriptedOracleTransport([{
        "on_track": not off_track, "concerns": ["fixture concern"] if off_track else [],
        "notes": "Scripted checkpoint observation.",
    }, {
        "criterion_analysis": "The candidate preserves the tested offline admin behavior.",
        "findings": [], "notes": "The only change is a comment.",
        "reviewed_criteria": [{"criterion": criterion, "citation": "verification command exited 0"}
                              for criterion in body["success_criteria"]],
    }])
    persistence = PostgresServicePersistence(graph, host=service.registry.host, notification_channels=[], blobs=BlobStore(root / "bodies"))
    public = MissionService(graph, state_root=root / "candidate-state", engines={}, oracle_transports={"stub": transport},
        persistence=persistence)
    public.review_scorer = FakeGradeScorer()
    # Pin the existing guarded lane in the fixture's approval evidence. The
    # Decision carries the Mission digest so the canonical approval lookup
    # (_delivery_approval) resolves it as the run's authority; since a109e9d5
    # the manifest publication refuses a run whose approval it cannot find.
    decision = graph.put_node("Decision", {"kind": "approve", "mission_digest": mission_digest(body)},
                              {"creator": "fixture"})
    answer = graph.put_node("Answer", {"choice": "approve", "workflow_mode": "guarded",
        "digest": mission_digest(body), "base_commit": body["repository"]["base_commit"]}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id=label, goal=body["goal"], key=label,
                    mission_payload=body, decision_id=decision.id)
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                   expected_version=0), key=f"approve:{label}")
    manager = public._worktree_manager(body["repository"]["root"])
    allocation = manager.allocate(run_id=run_id, base_commit=body["repository"]["base_commit"], branch_name=f"agentos/{label}")
    paths = RunPaths((public.state_root / "runs" / run_id).resolve())
    paths.run_dir.mkdir(parents=True)
    paths.outcome.write_text(json.dumps({"status": "succeeded", "provider_exit_code": 0, "provider_group_dead": True}))
    paths.stdout.write_text("The approved change is implemented and ready for verification.")
    paths.stderr.write_text("")
    try:
        with (Path(allocation.worktree_path) / "app.py").open("a") as stream:
            stream.write("\n# Offline admin help remains available.\n")
        public._register_local_run(mission_id=label, run_id=run_id, handle=ProcessHandle(run_id, 4242, paths),
            run_payload={"engine": "claude", "supervisor_pid": 4242, "run_dir": str(paths.run_dir),
                         "allocation": allocation.to_dict()}, codex_execution={}, cursor=public._cursor(label))
        run = graph.require(run_id)
        original_get_bool = policy.get_bool
        def checkpoint_enabled(key, *args, **kwargs):
            return True if key == "checkpoint.mid_run_reviews" else original_get_bool(key, *args, **kwargs)
        with patch.object(policy, "get_bool", new=checkpoint_enabled):
            public._checkpoint_review(label, run, allocation, manager, body)
            assert public._mission_row(label)["state"] == "RUNNING"
            assert len(transport.calls) == 1
            # The recorded threshold suppresses another identical checkpoint.
            public._checkpoint_review(label, run, allocation, manager, body)
            assert len(transport.calls) == 1
            if off_track:
                assert "checkpoint off-track" in public._mission_row(label)["blocked_reason"]
                decisions = [node for _, node in graph.neighbors(label, edge_type="decides", direction="in")
                             if node.type == "Decision" and "cancel_run" in node.payload.get("options", [])]
                assert len(decisions) == 1
        if restart:
            from agentos.candidate_pipeline import CandidatePipeline
            from agentos.storage import startup_reconcile
            from tools.postgres_core_proof import rejected
            from tools.postgres_startup_checks import IDENTITY
            with patch.object(CandidatePipeline, "_run_impacted_verification", side_effect=RuntimeError("fixture pipeline interruption")):
                rejected(RuntimeError, lambda: public.poll(mission_id=label))
            assert public._mission_row(label)["state"] == "VERIFYING"
            assert graph.produced_events(run_id, kind="manifest.observed")
            with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                if restart == "unpark":
                    public._observe(label, "FAILED", trigger="verification_failed", cursor=public._cursor(label),
                                    run_id=run_id, blocked="parked after fix exhaustion; fixture interruption")
                    card = public.retry_pipeline(label)["decision_id"]
                    public.answer_decision(decision_id=card, choice="unpark", approver="fixture-owner", channel="browser")
                    assert len(graph.neighbors(card, edge_type="answers", direction="in")) == 1
                elif restart == "owner":
                    findings = public.observe_orphaned_pipelines()
                    card = next(item["decision_id"] for item in findings if item["mission"] == label)
                    public.answer_decision(decision_id=card, choice="resume", approver="fixture-owner", channel="browser")
                else:
                    if restart == "failed":
                        public._observe(label, "FAILED", trigger="verification_failed", cursor=public._cursor(label),
                                        run_id=run_id, blocked="verification infrastructure failure: fixture interruption")
                    public.worker_started_at = time.time()
                    public.previous_worker_heartbeat = {"at": public.worker_started_at - 10,
                        "worker_started_at": public.worker_started_at - 1, "verifying_reviewing": [label]}
                    findings = public.recover_restart_failures() if restart == "failed" else public.reconcile()
                    assert any(item.get("action") == "retry_pipeline" and item["mission"] == label for item in findings), findings
            assert len(graph.produced_events(run_id, kind="recovery.pipeline_resumed")) == 1
            result = public.show(mission_id=label)
        else:
            result = public.poll(mission_id=label)
        assert result["state"] == "WAITING", (label, result["state"], result["blocked_reason"])
        assert "branch is ready locally" in result["blocked_reason"]
        assert result["evidence"]["passed"]
        reviews = [node for _, node in graph.neighbors(run_id, edge_type="reviewed_by")
                   if node.type == "Review" and not node.payload.get("checkpoint")]
        assert len(reviews) == 1 and reviews[0].payload["approve"]
        assert len(transport.calls) == 2
        assert reviews[0].payload["reviewer_engine"] == "stub"
        persistence.artifact_recorder.close()
        captures = graph.produced_events(run_id, kind="artifact.captured")
        assert {node.payload["artifact_kind"] for node in captures} == {"review.analysis", "review.checkpoint"}
        assert len(captures) == 2
        assert persistence.artifact_recorder.counters()["dropped"] == 0
        assert set(transport.prompts) == {persistence.artifact_recorder.load(node.payload["digest"]) for node in captures}
        assert not [node for _, node in graph.neighbors(run_id, edge_type="receipt_of", direction="in")
                    if node.payload.get("effect") == "pull_request"]
        before = graph.mutation_token()
        assert public.poll(mission_id=label)["state"] == "WAITING"
        assert graph.mutation_token() == before
    finally:
        persistence.artifact_recorder.close()
        assert public.notifier.close() == []
        if Path(allocation.worktree_path).exists():
            manager.cleanup(allocation, force=True)
