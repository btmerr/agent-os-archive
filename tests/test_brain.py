"""Hermetic contract tests for the callable Operator Brain."""

import json
import threading
import time
from pathlib import Path
import unittest
from unittest import mock

from agentos.brain import (
    ACTION_SCHEMA, BATCH_SCHEMA, BRAIN_EPOCH, RESPONSE_HEAD_MAX_CHARS, BrainError,
    OperatorBrain, thread_view)
from agentos import brain as brain_mod
from agentos import brain_delegation, brain_recovery, brain_trust, spec_gate
from agentos.idea_queue import IdeaQueue
from agentos.ids import content_digest, ulid
from agentos.oracle.transport import OracleError, OracleTurn
from agentos.policy import REGISTRY, get_enum
from agentos.runner.adapter import PreparedRun
from agentos.scoreboard import compute
from agentos.service import MissionService
from tests.support_scorer import FakeGradeScorer
# Keep helper imports available to existing suites without re-exporting the
# relocated concrete TestCase classes (which unittest would collect twice).
from tests.support_brain import (
    Notifier, ScriptedTransport, SequencedFailureTransport, Service, proposal)

try:
    from factories import ScriptedOracleTransport
    from support import copy_repository_fixture, git
except ImportError:
    from tests.factories import ScriptedOracleTransport
    from tests.support import copy_repository_fixture, git
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from agentos.storage.blobs import BlobStore


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def other_project(case):
    """The case's second, empty project: a fresh graph beside ``case.graph``."""
    from agentos.storage.project_graph import ProjectGraph
    graph = ProjectGraph(case.database, case.scope, case.private, blobs=BlobStore(case.root / "blobs"))
    graph.state_root = case.root.resolve()
    return graph


# Workflow paths that bring a fresh SPEC_READY mission to each board state.
_TO_STATE = {"SPEC_READY": ()}
_TO_STATE["APPROVED"] = (("APPROVED", "approve"),)
_TO_STATE["RUNNING"] = _TO_STATE["APPROVED"] + (("RUNNING", "launch"),)
_TO_STATE["VERIFYING"] = _TO_STATE["RUNNING"] + (("VERIFYING", "verify_begin"),)
_TO_STATE["REVIEWING"] = _TO_STATE["VERIFYING"] + (("REVIEWING", "review_begin"),)
_TO_STATE["DRAFT_READY"] = _TO_STATE["REVIEWING"] + (("DRAFT_READY", "delivered"),)
_TO_STATE["FAILED"] = _TO_STATE["RUNNING"] + (("FAILED", "provider_failed"),)
_TO_STATE["RECOVERY_REQUIRED"] = _TO_STATE["REVIEWING"] + (
    ("RECOVERY_REQUIRED", "overseer_blocked", "overseer blocked: fixture review"),)
_TO_STATE["RECOMPOSE_BLOCKED"] = _TO_STATE["DRAFT_READY"] + (
    ("RECOMPOSE_BLOCKED", "verification_failed"),)


class BlockingTransport(ScriptedTransport):
    """Hold one provider turn so authority can move while it is in flight."""

    def __init__(self, *responses):
        super().__init__(*responses)
        self.started = threading.Event()
        self.release = threading.Event()

    def run_turn(self, **kwargs):
        on_launch = kwargs.pop("on_launch", None)
        if callable(on_launch):
            on_launch()
        self.started.set()
        self.release.wait(timeout=5.0)
        return super().run_turn(**kwargs)


class SpawnBlockingTransport(ScriptedTransport):
    """Expose the admitted-before-spawn boundary independently of return."""

    def __init__(self, *responses):
        super().__init__(*responses)
        self.launch_entered = threading.Event()
        self.allow_spawn = threading.Event()
        self.spawned = threading.Event()
        self.release = threading.Event()

    def run_turn(self, **kwargs):
        on_launch = kwargs.pop("on_launch", None)
        self.launch_entered.set()
        self.allow_spawn.wait(timeout=5.0)
        self.spawned.set()
        if callable(on_launch):
            on_launch()
        self.release.wait(timeout=5.0)
        return super().run_turn(**kwargs)


class StubEngine:
    engine_id = "stub"

    def resolve_executable(self):
        return Path("/bin/sh")

    def build_argv(self, **kwargs):
        return ["/bin/sh", "-c", (
            "mkdir -p src && echo hello > src/out.txt && git add -A && "
            "git -c user.name=t -c user.email=t@t commit -qm brain-test")]

    def environment(self):
        return {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}

    def prepare_run(self, context):
        environment = {**self.environment(), "PYTHONDONTWRITEBYTECODE": "1"}
        return PreparedRun(tuple(self.build_argv()), environment)


def mission_proposal():
    return {
        "kind": "proposal", "text": "Ready to implement the greeting.",
        "mission": {
            "goal": "add greeting", "outcome": "src/out.txt contains hello",
            "why": "prove the operator loop", "included_scope": ["add file"],
            "excluded_scope": ["unrelated changes"], "writable_paths": ["src"],
            "verification_commands": [["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
            "network": False, "engine": "stub",
            "limits": {"timeout_seconds": 120, "max_files": 4,
                       "max_diff_lines": 100},
            "delivery": {"title": "Add greeting"},
            "success_criteria": ["grep finds hello"], "risks": [],
            "size_judgment": "small", "executor": "stub",
            "planning_effort": "low", "reviewer_tier": "standard",
        },
    }


class RecoveryCapableService(Service):
    """Extends Service with the read projections
    brain_recovery.diagnose_mission consumes (show/recovery_hint/state_root)."""

    def __init__(self, graph, transports, *, state_root):
        super().__init__(graph, transports)
        self.state_root = state_root
        self._details = {}
        self._hints = {}

    def show(self, mission_id):
        if mission_id in self._details:
            return self._details[mission_id]
        return super().show(mission_id)

    def recovery_hint(self, mission_id):
        return self._hints.get(
            mission_id, {"recommended_action": None, "reason": "no hint"})


def authorize_delegation(graph, brain):
    """Owner opens and authorizes the Goal's one delegation Decision."""
    command = brain.conversational_intent("/delegate-approvals")
    decision = graph.require(command["decision_id"])
    answer = graph.put_node(
        "Answer", {"choice": "authorize", "approver": "brian"},
        {"creator": "brian", "channel": "browser"})
    graph.put_edge(answer.id, decision.id, "answers")
    return command, decision


def record_planning(graph, *, goal_id, repo, idea_id, result):
    """A successful Operator planning action recorded under one Goal."""
    return graph.put_node("Event", {
        "kind": "operator_brain.action", "brain_epoch": BRAIN_EPOCH,
        "agent_role": "operator", "repo_root": str(repo.resolve()),
        "action": "plan_queued", "status": "success",
        "standing_intent_id": goal_id,
        "target": {"idea_id": idea_id, "engine": "codex"},
        "result": result,
    }, {"creator": "operator-brain"})


def settle_progress(brain):
    """Drive the same immediate continuations as BrainDriver."""
    result = brain.run_progress_turn()
    while result.get("_continue"):
        result = brain.run_progress_turn()
    return result


class BrainTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Real-service tests dispatch missions; the disk floor is a host
        # property that must not hold them on a low-disk gate shard (the Fly
        # gate machine had 7.3 GiB free on 2026-09-16).
        self.enterContext(mock.patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        self.repo = self.root.resolve() / "repo"; self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def brain(self, *responses, **kwargs):
        transport = ScriptedTransport(*responses)
        service = Service(self.graph, {"claude": transport, "other": transport})
        return OperatorBrain(service, self.repo, **kwargs), service, transport

    @staticmethod
    def gate_failure(module, test_id):
        return {
            "module": module,
            "test": test_id,
            "evidence": f"FAIL: {test_id.rsplit('.', 1)[-1]} ({test_id})",
        }

    def set_failed_ios_gate(self, service):
        candidate = "a" * 40
        verdict_digest = "sha256:" + "b" * 64
        test_id = "tests.test_ios_theme.NativeProofFreshnessTest.test_current"
        service.deploy = {
            "status": "candidate_failed", "deployed_commit": "c" * 40}
        service.canonical_gate = {
            "status": "failed", "commit": candidate,
            "verdict": {
                "digest": verdict_digest, "complete": True,
                "failed_modules": ["test_ios_theme"],
                "failing_tests": [test_id], "wedged_modules": [],
                "failures": [self.gate_failure("test_ios_theme", test_id)],
            },
        }
        return candidate, verdict_digest

    def mission(self, goal="test", **payload):
        return self.graph.put_node("Mission", {
            "goal": goal,
            "repository": {"root": str(self.repo.resolve())},
            **payload,
        }, {"creator": "test"})

    def idea(self, text, status="queued", **payload):
        return self.graph.put_node("Idea", {
            "text": text, "status": status,
            "repository_root": str(self.repo.resolve()), **payload,
        }, {"creator": "test"})

    def planning_rejection_case(self, response_count=2):
        idea = self.idea("Add a safe command")
        rejection = [{"id": "hermetic_verification",
                      "status": "blocked", "severity": "blocking",
                      "remedy": "use a focused hermetic test"}]
        action = proposal("plan_queued", {
            "idea_id": idea.id, "engine": "claude"})
        return idea, rejection, self.brain(
            *(action for _ in range(response_count)))

    @staticmethod
    def assign(brain, *nodes, statement="Test the assigned work safely"):
        suffix = " ".join(node.id for node in nodes)
        return brain.nudge(f"{statement} {suffix}".strip())

    def test_intent_supersedes_and_state_digest_reaches_prompt(self):
        brain, service, transport = self.brain(proposal())
        first = brain.nudge("Ship the thing")
        second = brain.nudge("Ship it safely")
        brain.step()
        self.assertEqual(len(self.graph.nodes_of_type("Memory")), 2)
        self.assertEqual(self.graph.neighbors(second["id"], edge_type="supersedes",
                                              direction="out")[0][1].id, first["id"])
        prompt = transport.calls[0]["prompt"]
        self.assertIn("state_digest", prompt); self.assertIn("action_vocabulary", prompt)
        self.assertIn("Ship it safely", prompt)

    def test_standing_intent_projects_its_fail_closed_target_scope(self):
        idea = self.idea("Scoped repair")
        outside = self.idea("Outside repair")
        brain, _, _ = self.brain(proposal())
        brain.nudge(f"Handle only {idea.id}")

        scope = brain.standing_intent()["scope"]

        self.assertTrue(scope["bounded"])
        self.assertEqual(scope["target_count"], 1)
        self.assertEqual(scope["targets"][0]["id"], idea.id)
        self.assertNotIn(outside.id, {row["id"] for row in scope["targets"]})

    def test_exact_target_goal_ignores_pollution_and_projects_current_idea_head(self):
        assigned = self.idea("Scoped repair")
        outside = self.idea("Unrelated gate repair")
        brain, _, _ = self.brain()
        goal = brain.nudge(f"Handle only {assigned.id}")
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_target_added",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()), "goal_id": goal["id"],
            "target_id": outside.id,
            "reason": "created_by_queue_gate_repair",
        }, {"creator": brain.operator_actor})
        conversation = self.graph.put_node("Conversation", {
            "repository_root": str(self.repo.resolve()),
            "work_binding": {"revision_id": assigned.id},
        }, {"creator": "test"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_target_added",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()), "goal_id": goal["id"],
            "target_id": conversation.id,
            "reason": "created_by_plan_queued",
        }, {"creator": brain.operator_actor})
        retired = self.idea(
            "Scoped repair", status="retired", retirement_reason="Delivered")
        self.graph.put_edge(retired.id, assigned.id, "supersedes")

        scope = brain.standing_intent()["scope"]

        self.assertEqual(scope["target_count"], 1)
        self.assertEqual(scope["targets"][0]["id"], retired.id)
        self.assertEqual(scope["targets"][0]["status"], "retired")
        self.assertNotIn(outside.id, {row["id"] for row in scope["targets"]})
        self.assertNotIn(conversation.id, {
            row["id"] for row in scope["targets"]})
        self.assertTrue(brain._node_in_goal_scope(
            conversation.id, brain._active_intent_node()))

    def test_invalid_named_targets_keep_the_cohort_closed(self):
        foreign = self.graph.put_node("Idea", {
            "text": "Foreign work", "status": "queued",
            "repository_root": str(self.repo.parent / "foreign"),
        }, {"creator": "test"})
        wrong_type = self.graph.put_node("Event", {
            "kind": "test", "repo_root": str(self.repo.resolve()),
        }, {"creator": "test"})
        brain, service, _ = self.brain()
        candidate, verdict_digest = self.set_failed_ios_gate(service)
        gate_repair = proposal("queue_gate_repair", {
            "candidate_sha": candidate, "verdict_digest": verdict_digest}, True)
        new_work = proposal("submit_idea", {
            "text": "Unrelated work", "engine": "claude"})

        for label, node_id in (
                ("missing", "01ARZ3NDEKTSV4RRFFQ69G5FAV"),
                ("foreign", foreign.id), ("wrong_type", wrong_type.id)):
            with self.subTest(label=label):
                brain.nudge(f"Work only on {node_id}")
                state, _ = brain.sense()
                self.assertEqual(
                    brain.standing_intent()["scope"]["target_count"], 0)
                self.assertIsNone(state["gate_diagnosis"])
                for action in (gate_repair, new_work):
                    with self.assertRaises(BrainError) as caught:
                        brain._validate_semantics(action)
                    self.assertEqual(
                        caught.exception.code, "brain.target_outside_goal")

    def test_idea_bound_decision_is_scoped_to_its_exact_goal_family(self):
        assigned = self.idea("Assigned work")
        outside = self.idea("Other work")
        brain, _, _ = self.brain()
        brain.nudge(f"Work only on {assigned.id}")
        inside_decision = self.graph.put_node("Decision", {
            "idea_id": assigned.id, "target": {"idea_id": assigned.id},
            "options": ["retire", "keep"],
        }, {"creator": "test"})
        self.graph.put_edge(inside_decision.id, assigned.id, "decides")
        outside_decision = self.graph.put_node("Decision", {
            "idea_id": outside.id, "target": {"idea_id": outside.id},
            "options": ["retire", "keep"],
        }, {"creator": "test"})
        self.graph.put_edge(outside_decision.id, outside.id, "decides")

        intent = brain._active_intent_node()
        self.assertTrue(brain._node_in_goal_scope(inside_decision.id, intent))
        self.assertFalse(brain._node_in_goal_scope(outside_decision.id, intent))

    def test_dashboard_decisions_are_marked_by_the_active_goal(self):
        assigned = self.idea("Assigned work")
        pilot = self.idea("Earlier pilot")
        brain, service, _ = self.brain()
        brain.nudge(f"Work only on {assigned.id}")
        intent = brain._active_intent_node()
        old_card = self.graph.put_node("Decision", {
            "standing_intent_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV"},
            {"creator": "test"})
        goal_card = self.graph.put_node("Decision", {
            "standing_intent_id": intent.id}, {"creator": "test"})
        rows = [
            {"decision_id": "inside", "idea_id": assigned.id},
            {"decision_id": "outside", "idea_id": pilot.id},
            {"decision_id": "unlinked"},
            {"decision_id": old_card.id, "idea_id": assigned.id},
            {"decision_id": goal_card.id},
        ]
        with mock.patch.object(
                service, "repository_open_decisions", return_value=rows,
                create=True):
            marked = {row["decision_id"]: row["current_goal"]
                      for row in brain.open_decisions()}

        self.assertEqual(marked, {
            "inside": True, "outside": False, "unlinked": True,
            old_card.id: False, goal_card.id: True})

    def test_cross_repository_successors_never_join_the_goal_family(self):
        assigned = self.idea("Scoped repair")
        foreign = self.graph.put_node("Idea", {
            "text": "Foreign successor", "status": "queued",
            "repository_root": str(self.repo.parent / "foreign"),
        }, {"creator": "test"})
        self.graph.put_edge(foreign.id, assigned.id, "supersedes")
        brain, _, _ = self.brain()
        brain.nudge(f"Work only on {assigned.id}")

        self.assertEqual(
            brain.standing_intent()["scope"]["targets"][0]["id"], assigned.id)
        self.assertFalse(brain._node_in_goal_scope(
            foreign.id, brain._active_intent_node()))
        with self.assertRaises(BrainError) as caught:
            brain._validate_semantics(proposal("plan_queued", {
                "idea_id": foreign.id, "engine": "claude"}))
        self.assertEqual(caught.exception.code, "brain.target_outside_goal")

        local = self.idea("Local successor")
        self.graph.put_edge(local.id, assigned.id, "supersedes")
        self.assertEqual(
            brain.standing_intent()["scope"]["targets"][0]["id"], local.id)
        self.assertFalse(brain._node_in_goal_scope(
            foreign.id, brain._active_intent_node()))

    def test_chat_is_default_without_intent_and_is_handled_once(self):
        brain, service, transport = self.brain(
            proposal("report_only", {"message": "Hello. No standing intent is set."}),
            role="assistant")
        accepted = brain.conversational_intent("hi")
        self.assertEqual(accepted["classification"], "conversation")
        self.assertIsNone(accepted["standing_intent"])
        self.assertEqual(self.graph.nodes_of_type("Memory"), [])

        result = brain.step()
        self.assertEqual(result["status"], "reported")
        self.assertIn('"owner_message":"hi"', transport.calls[0]["prompt"])
        reconstructed = OperatorBrain(service, self.repo, role="assistant")
        self.assertEqual(reconstructed.step()["status"], "idle")
        self.assertEqual(len(transport.calls), 1)

    def test_follow_up_waits_durably_for_current_mission_then_runs_fifo(self):
        brain, service, transport = self.brain(
            proposal("report_only", {"message": "Current Build observed."}),
            proposal("report_only", {"message": "Follow-up applied."}))
        mission = self.mission("Current Build")
        self.assign(brain, mission)
        service.missions = [{"mission_id": mission.id, "state": "RUNNING"}]
        accepted = brain.conversational_intent(
            "Check the result on compact layouts.", mode="follow_up")
        self.assertEqual(accepted["classification"], "follow_up")
        self.assertEqual(accepted["queue_state"], "queued")
        self.assertEqual(brain.queued_follow_up_count(), 1)
        self.assertEqual(brain.step()["status"], "reported")
        self.assertEqual(brain.queued_follow_up_count(), 1)

        reconstructed = OperatorBrain(service, self.repo)
        self.assertEqual(reconstructed.queued_follow_up_count(), 1)
        service.missions = [{"mission_id": mission.id, "state": "MERGED"}]
        result = reconstructed.step()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(reconstructed.queued_follow_up_count(), 0)
        self.assertIn('"message_mode":"follow_up"', transport.calls[1]["prompt"])
        self.assertIn(
            '"owner_message":"Check the result on compact layouts."',
            transport.calls[1]["prompt"],
        )

    def test_already_satisfied_is_not_an_active_build(self):
        brain, service, _ = self.brain()
        service.missions = [{
            "mission_id": "M1", "state": "ALREADY_SATISFIED",
        }]
        self.assertFalse(brain.has_active_mission())

    def test_queued_instruction_counts_match_history_reply_filters(self):
        from agentos.storage.brain_thread_reads import related_nodes

        brain, _, _ = self.brain()
        goal = self.graph.require(brain.nudge("Keep the instruction queue scoped")["id"])
        scope = {"repo_root": brain.repo_root, "standing_intent_id": goal.id}
        for mode in ("follow_up", "steer"):
            for status in ("handled", "unhandled", "deferred", "foreign"):
                instruction = brain._event(
                    "operator_brain.owner_" + mode, {**scope, "message": status})
                if status == "unhandled":
                    continue
                reply = {**scope, "action": "report_only", "status": "success"}
                if status == "deferred":
                    reply["status"] = "deferred"
                if status == "foreign":
                    reply["repo_root"] = str(self.repo / "other-repository")
                brain._event("operator_brain.chat_reply", reply, instruction.id)
            # Neither instruction selection nor incoming replies may cross a Goal.
            brain._event("operator_brain.owner_" + mode,
                         {**scope, "standing_intent_id": "other-goal"})
            brain._event("operator_brain.chat_reply",
                         {**scope, "standing_intent_id": "other-goal"}, instruction.id)

        events = list(self.graph.iter_events_with_kind_prefix(
            kind_prefix="operator_brain.", payload_equals={
                "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
                "standing_intent_id": goal.id}, creator=brain.actor))
        handled = brain._handled_conversation_ids(events)
        expected = {mode: sum(
            node.payload.get("kind") == "operator_brain.owner_" + mode
            and brain._same_repository(node.payload.get("repo_root"))
            and node.id not in handled for node in events)
            for mode in ("follow_up", "steer")}
        self.assertEqual(expected, {"follow_up": 3, "steer": 3})
        with mock.patch.object(brain, "_active_intent_node", return_value=goal), \
             mock.patch("agentos.storage.brain_thread_reads.related_nodes",
                        wraps=related_nodes) as lookup:
            self.assertEqual(brain.queued_instruction_counts(), expected)
            self.assertEqual(brain.queued_follow_up_count(), 3)
            self.assertEqual(brain.queued_steer_count(), 3)
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(lookup.call_args.kwargs, {"direction": "in"})

    def test_active_builds_are_scoped_and_consumer_safe(self):
        brain, service, _ = self.brain(role="assistant")
        mine = self.mission("Repair the Brain status surface")
        settled = self.mission("Already shipped")
        service.missions = [{
            "mission_id": mine.id, "state": "RUNNING",
            "goal": "Repair the Brain status surface",
            "updated_at": "2026-08-09T16:00:00Z",
            "mission": {"repository": {"root": str(self.repo)}},
        }, {
            "mission_id": "foreign", "state": "VERIFYING",
            "goal": "Unrelated Build",
            "repository": {"root": "/elsewhere"},
        }, {
            "mission_id": settled.id, "state": "MERGED",
            "goal": "Already shipped",
            "repository": {"root": str(self.repo)},
        }, {
            "mission_id": "failed", "state": "FAILED",
            "goal": "Stopped Build",
            "repository": {"root": str(self.repo)},
        }, {
            "mission_id": "approved", "state": "APPROVED",
            "goal": "Build waiting for admission",
            "repository": {"root": str(self.repo)},
        }]

        self.assertEqual(brain.active_builds(), [{
            "id": mine.id, "title": "Repair the Brain status surface",
            "state": "RUNNING", "updated_at": "2026-08-09T16:00:00Z",
        }])
        self.assertEqual(service.list_mission_options[-1], {
            "states": ("REVIEWING", "RUNNING", "VERIFYING", "WAITING"),
            "include_recovery_hint": False,
        })

    def test_trust_context_requests_hint_free_mission_rows(self):
        brain, service, _ = self.brain()

        brain._trust_context(proposal(mission_id="01MISSION"))
        self.assertEqual(service.list_mission_options[-1], {"mission_id": "01MISSION"})
        # A service without the single-row read keeps the hint-free listing.
        service.mission_summary_row = None
        brain._trust_context(proposal(mission_id="01MISSION"))
        self.assertEqual(service.list_mission_options[-1], {
            "states": None,
            "include_recovery_hint": False,
        })

    def test_trust_context_lists_no_missions_for_a_plan_target(self):
        """Listing every mission per plan candidate cost ~90 s each on the hosted core (2026-10-13)."""
        brain, service, _ = self.brain()
        before = len(service.list_mission_options)

        context, _paths = brain._trust_context(proposal(
            "plan_queued", {"idea_id": "01IDEA", "engine": "claude"}))

        self.assertEqual(len(service.list_mission_options), before)
        self.assertNotIn("mission_state", context)

    def test_follow_up_shorthand_and_invalid_explicit_mode(self):
        brain, _, _ = self.brain()
        brain.nudge("Inspect the current Agent OS state")
        accepted = brain.conversational_intent("/follow-up Recheck on iPad")
        self.assertEqual(accepted["classification"], "follow_up")
        self.assertEqual(accepted["queue_state"], "ready")
        steered = brain.conversational_intent("/steer Try the simpler approach")
        self.assertEqual(steered["classification"], "steer")
        self.assertEqual(steered["queue_state"], "ready")
        with self.assertRaises(BrainError) as raised:
            brain.conversational_intent("hello", mode="later")
        self.assertEqual(raised.exception.code, "brain.message_mode_invalid")

    def test_operator_follow_up_requires_one_active_assignment(self):
        brain, _, _ = self.brain()
        with self.assertRaises(BrainError) as missing:
            brain.conversational_intent(
                "Recheck on iPad", mode="follow_up")
        self.assertEqual(missing.exception.code, "brain.active_goal_required")
        brain.nudge("Inspect the current Agent OS state")
        brain.conversational_intent("/pause")
        with self.assertRaises(BrainError) as paused:
            brain.conversational_intent(
                "Recheck on iPad", mode="follow_up")
        self.assertEqual(paused.exception.code, "brain.active_goal_required")

    def test_steer_waits_for_safe_boundary_and_forces_a_decision(self):
        mission = self.mission()
        idea = self.idea("Use the smaller implementation")
        approved_digest = mission.digest
        brain, service, transport = self.brain(
            proposal("report_only", {"message": "Current Build observed."}),
            proposal("plan_queued", {
                "idea_id": idea.id, "engine": "claude"}, False))
        self.assign(brain, mission, idea)
        service.missions = [{"mission_id": mission.id, "state": "RUNNING"}]
        accepted = brain.conversational_intent(
            "Use the smaller implementation.", mode="steer")
        self.assertEqual(accepted["queue_state"], "queued")
        self.assertEqual(brain.queued_steer_count(), 1)
        self.assertEqual(brain.step()["status"], "reported")
        self.assertEqual(brain.queued_steer_count(), 1)

        service.missions = [{"mission_id": mission.id, "state": "MERGED"}]
        with mock.patch(
                "agentos.brain.policy_mod.get_enum", return_value="light_auto"):
            waiting = OperatorBrain(service, self.repo).step()
        self.assertEqual(waiting["status"], "awaiting_human")
        self.assertEqual(service.calls, [])
        self.assertEqual(OperatorBrain(service, self.repo).queued_steer_count(), 0)
        decision_event = next(
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.decision"
            and node.payload.get("message_mode") == "steer")
        self.assertTrue(decision_event.payload["ask_first"])
        self.assertIn('"message_mode":"steer"', transport.calls[1]["prompt"])
        self.assertIn("cannot mutate any approved mission",
                      transport.calls[1]["prompt"])
        self.assertEqual(self.graph.require(mission.id).digest, approved_digest)

    def test_steer_preserves_branch_origin_and_activates_at_safe_boundary(self):
        brain, service, transport = self.brain(
            proposal("report_only", {"message": "I will use the new branch."}))
        mission = self.mission("Current Build")
        self.assign(brain, mission)
        goal_id = brain.standing_intent()["id"]
        origin = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_chat",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "standing_intent_id": goal_id,
            "repo_root": str(self.repo.resolve()),
            "message": "Keep the first approach small.",
        }, {"creator": "operator-brain"})
        handled = self.graph.put_node("Event", {
            "kind": "operator_brain.chat_reply",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "standing_intent_id": goal_id,
            "repo_root": str(self.repo.resolve()),
            "report": "The first approach is recorded.",
        }, {"creator": "operator-brain"})
        self.graph.put_edge(handled.id, origin.id, "derived_from")
        service.missions = [{"mission_id": mission.id, "state": "RUNNING"}]

        accepted = brain.conversational_intent(
            "Use the simpler navigation model.", mode="steer",
            parent_turn_id=origin.id)

        self.assertEqual(accepted["branch_id"], accepted["turn_id"])
        self.assertEqual(accepted["branch_origin_id"], origin.id)
        self.assertIsNone(brain.active_branch())
        queued = next(row for row in thread_view(self.graph, self.repo)
                      if row["id"] == accepted["turn_id"])
        self.assertEqual(queued["state_label"], "Queued")
        self.assertEqual(queued["branch_origin_summary"],
                         "Keep the first approach small.")

        service.missions = [{"mission_id": mission.id, "state": "MERGED"}]
        self.assertEqual(OperatorBrain(service, self.repo).step()["status"],
                         "reported")
        branch = OperatorBrain(service, self.repo).active_branch()
        self.assertEqual(branch["branch_id"], accepted["turn_id"])
        self.assertEqual(branch["origin_id"], origin.id)
        self.assertTrue(branch["proposal_digest"].startswith("sha256:"))
        self.assertEqual(len(branch["proposal_digest"]), 71)
        self.assertTrue(branch["state_digest"])
        current = next(row for row in thread_view(self.graph, self.repo)
                       if row["id"] == accepted["turn_id"])
        self.assertEqual(current["state_label"], "Current approach")
        self.assertEqual(current["proposal_digest"],
                         branch["proposal_digest"])
        self.assertIn('"branch":{"id":"' + accepted["turn_id"],
                      transport.calls[0]["prompt"])
        activations = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.branch_activated"
        ]
        self.assertEqual(len(activations), 1)

    def test_branch_origin_is_scoped_and_only_valid_for_steer(self):
        brain, _, _ = self.brain()
        brain.nudge("Inspect the current Agent OS state")
        foreign = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_chat", "repo_root": "/other",
            "message": "Foreign context",
        }, {"creator": "test"})
        with self.assertRaises(BrainError) as wrong_mode:
            brain.conversational_intent(
                "hello", mode="message", parent_turn_id=foreign.id)
        self.assertEqual(wrong_mode.exception.code,
                         "brain.branch_origin_requires_steer")
        with self.assertRaises(BrainError) as foreign_origin:
            brain.conversational_intent(
                "Use this instead", mode="steer",
                parent_turn_id=foreign.id)
        self.assertEqual(foreign_origin.exception.code,
                         "brain.branch_origin_invalid")

    def test_closed_intent_grammar_replaces_append_only(self):
        brain, _, _ = self.brain()
        first = brain.conversational_intent("/intent Ship safely")
        self.assertEqual(first["classification"], "intent_replacement")
        self.assertIsNone(first["previous_standing_intent"])
        for prefix, statement in (
                ("SET STANDING INTENT: ", "Observe the queue"),
                ("replace standing intent: ", "Report delivery status")):
            replaced = brain.conversational_intent(prefix + statement)
            self.assertEqual(replaced["standing_intent"]["statement"], statement)
            self.assertIsNotNone(replaced["previous_standing_intent"])
        memories = self.graph.nodes_of_type("Memory")
        self.assertEqual(len(memories), 3)
        self.assertEqual(len(self.graph.neighbors(
            replaced["standing_intent"]["id"], edge_type="supersedes",
            direction="out")), 1)
        acknowledgements = [n for n in self.graph.nodes_of_type("Event")
                            if n.payload.get("kind") ==
                            "operator_brain.intent_replacement"]
        self.assertIn("Previous:", acknowledgements[-1].payload["report"])
        self.assertIn("New:", acknowledgements[-1].payload["report"])
        self.assertTrue(any("Previous: none" in node.payload["report"]
                            for node in acknowledgements))

    def test_goal_contract_is_projected_and_invalid_replacement_preserves_goal(self):
        brain, _, _ = self.brain()
        statement = "Ship safely\n## Budget\nderived_ideas 2\n## Derivation paths\nsrc/widget.py"
        brain.conversational_intent("/goal " + statement)
        before = brain.standing_intent()
        self.assertEqual(before["scope"]["contract"]["derived_idea_budget"], 2)
        memories = len(self.graph.nodes_of_type("Memory"))
        for replace in (brain.nudge, lambda value: brain.conversational_intent("/goal " + value)):
            with self.assertRaises(BrainError) as raised:
                replace("Bad goal\n## Budget\nderived_ideas 21")
            self.assertEqual(raised.exception.code, "brain.goal_contract_invalid")
            self.assertEqual(brain.standing_intent(), before)
            self.assertEqual(len(self.graph.nodes_of_type("Memory")), memories)

    def test_goal_thread_lifecycle_is_durable_and_resumable(self):
        brain, _, _ = self.brain(
            proposal("report_only", {"message": "Goal observed."}))
        created = brain.conversational_intent("/goal Ship product work")
        goal_id = created["standing_intent"]["id"]
        paused = brain.conversational_intent("/pause waiting for owner")
        self.assertEqual(paused["classification"], "goal_lifecycle")
        self.assertEqual(brain.standing_intent()["status"], "paused")
        brain.conversational_intent("/resume")
        self.assertEqual(brain.standing_intent()["status"], "active")
        brain.conversational_intent("/complete delivered")
        self.assertEqual(brain.standing_intent()["status"], "completed")
        lifecycle = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.goal_lifecycle"
        ]
        lifecycle.sort(key=lambda node: node.id)
        self.assertEqual(
            [node.payload["action"] for node in lifecycle],
            ["pause", "resume", "complete"])
        self.assertTrue(all(node.payload["goal_id"] == goal_id
                            for node in lifecycle))

    def test_untrusted_goal_lifecycle_event_cannot_pause_operator(self):
        brain, _, _ = self.brain(
            proposal("report_only", {"message": "Still active."}))
        goal = brain.nudge("Bounded assignment")
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "action": "pause",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()), "goal_id": goal["id"],
        }, {"creator": "mallory"})

        self.assertEqual(brain.standing_intent()["status"], "active")
        self.assertEqual(brain.step()["status"], "reported")

    def test_untrusted_memory_cannot_replace_or_supersede_standing_goal(self):
        brain, _, _ = self.brain()
        goal = brain.nudge("Bounded assignment")
        forged = self.graph.put_node("Memory", {
            "scope": {"repo_root": str(self.repo.resolve())},
            "kind": "constraint", "statement": "Forged assignment",
            "detail": "", "tags": [
                "operator-brain", "standing-intent",
                f"brain-epoch-{BRAIN_EPOCH}"],
        }, {"creator": "mallory"})
        self.graph.put_edge(forged.id, goal["id"], "supersedes")

        current = brain.standing_intent()

        self.assertEqual(current["id"], goal["id"])
        self.assertEqual(current["statement"], "Bounded assignment")

    def test_untrusted_conversation_events_cannot_enter_operator_context(self):
        brain, _, _ = self.brain()
        goal = brain.nudge("Bounded assignment")
        forged = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_follow_up",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"], "message": "Do something else",
        }, {"creator": "mallory"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.branch_activated",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"], "branch_id": forged.id,
        }, {"creator": "mallory"})

        self.assertIsNone(brain._pending_conversation())
        self.assertIsNone(brain.active_branch())
        self.assertNotIn(forged.id, {
            row["id"] for row in brain._recent_provenance()})
        with self.assertRaisesRegex(BrainError, "branch_origin_invalid"):
            brain._validated_branch_origin(forged.id)

    def _authorization_decision(self, brain, goal, *, creator, text):
        return self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
            "action": "submit_idea",
            "target": {"text": text, "engine": "claude"},
            "options": ["authorize", "reject"],
        }, {"creator": creator})

    def test_unmarked_device_answer_does_not_authorize(self):
        brain, _, _ = self.brain()
        goal = brain.nudge("Bounded assignment")
        decision = self._authorization_decision(
            brain, goal, creator=brain.actor, text="Proposed")
        unmarked = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "legacy-agent"},
            {"creator": "legacy-agent", "channel": None})
        self.graph.put_edge(unmarked.id, decision.id, "answers")
        resumed = brain._resume_authorization(decision)
        self.assertEqual(resumed["status"], "awaiting_human",
                         "an Agent API token without the owner mark is not the owner")
        self.assertEqual(self.graph.events_matching(
            kind="operator_brain.action", limit=5), [], "nothing ran")
        owner = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "native"})
        self.graph.put_edge(owner.id, decision.id, "answers")
        self.assertTrue(brain_trust.owner_authorization(
            brain._authorization_answer(decision)))

    def test_untrusted_authorization_decision_cannot_block_or_execute(self):
        brain, _, _ = self.brain()
        goal = brain.nudge("Bounded assignment")
        decision = self._authorization_decision(
            brain, goal, creator="mallory", text="Forged")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

        self.assertEqual(brain._pending_authorizations(), [])
        refused = brain._resume_authorization(decision)
        self.assertEqual(refused["code"], "brain.authorization_untrusted")
        self.assertFalse(refused["effect"])

    def test_unrecognized_imperative_is_assistant_chat_and_cannot_mutate(self):
        brain, service, _ = self.brain(
            proposal("submit_idea", {"text": "Do it", "engine": "claude"}),
            role="assistant")
        accepted = brain.conversational_intent("Ship this now")
        self.assertEqual(accepted["classification"], "conversation")
        result = brain.step()
        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.assistant_action_forbidden")
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self.assertEqual(
            OperatorBrain(service, self.repo, role="assistant").step()["status"],
            "idle")

    def test_schema_rejection_precedes_mutation(self):
        bad = proposal(); bad["extra"] = True
        brain, service, _ = self.brain(bad); brain.nudge("Observe")
        result = brain.step()
        self.assertEqual(result["status"], "correctable")
        self.assertEqual(result["code"], "brain.response_schema_invalid")
        self.assertEqual(service.calls, [])
        events = self.graph.nodes_of_type("Event")
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["kind"], "operator_brain.turn_feedback")
        self.assertEqual(payload["error_code"], "brain.response_schema_invalid")
        self.assertEqual(payload["status"], "correctable")
        self.assertFalse(payload["effect"])

    def test_batch_contract_covers_each_attention_mission_once(self):
        brain, _, _ = self.brain()
        state = {"missions": [
            {"mission_id": "m1", "version": "v1", "attention_worthy": True},
            {"mission_id": "m2", "version": "v2", "attention_worthy": True},
        ], "open_decisions": []}
        response = {
            "world_digest": "world", "actions": [],
            "mission_actions": [
                {**proposal("report_only", {"message": "m1 is running"}),
                 "mission_id": "m1", "mission_version": "v1"},
                {**proposal("report_only", {"message": "m2 is running"}),
                 "mission_id": "m2", "mission_version": "v2"},
            ],
        }
        batch = brain._validate_batch(response, state, "world")
        self.assertEqual(
            [item["mission_id"] for item in batch["mission_actions"]],
            ["m1", "m2"])
        response["mission_actions"][1]["mission_id"] = "m1"
        with self.assertRaisesRegex(BrainError, "mission_target_duplicate"):
            brain._validate_batch(response, state, "world")

    def test_board_digest_tracks_each_operational_fact_without_clock_noise(self):
        brain, service, _ = self.brain()
        mission = self.mission("Scoped recovery")
        idea = self.graph.put_node("Idea", {
            "text": "Scoped Work", "status": "queued",
            "repository_root": str(self.repo.resolve()),
        }, {"creator": "test"})
        decision = self.graph.put_node("Decision", {
            "title": "Choose", "options": ["go"],
            "mission_id": mission.id,
        }, {"creator": "test"})
        self.assign(brain, mission, idea)
        facts = service.operator_board(repo_root=self.repo)
        service.operator_board = mock.Mock(side_effect=lambda **_kwargs: facts)
        first = brain.sense()[1]
        self.assertEqual(brain.sense()[1], first)
        for key, value in (
            ("missions", [{"mission_id": mission.id, "state": "FAILED",
                           "version": "v", "attention_worthy": True}]),
            ("planning_jobs", [{"job_id": "j", "status": "running",
                                "association": {"id": idea.id}}]),
            ("open_decisions", [{"decision_id": decision.id,
                                  "options": ["go"]}]),
            ("deploy", {"status": "candidate_failed"}),
            ("canonical_gate", {"status": "failed"}),
        ):
            before = brain.sense()[1]
            facts[key] = value
            self.assertNotEqual(brain.sense()[1], before, key)
        before = brain.sense()[1]
        facts["missions"] = [{"mission_id": "outside", "state": "FAILED",
                              "version": "v2", "attention_worthy": True}]
        self.assertNotEqual(brain.sense()[1], before)
        filtered = brain.sense()[1]
        facts["missions"] = [{"mission_id": "another-outside",
                              "state": "RUNNING", "version": "v3",
                              "attention_worthy": True}]
        self.assertEqual(brain.sense()[1], filtered)

    def test_sense_reuses_board_facts_through_scope_assignment_and_final_observation(self):
        from agentos.storage.read_batch import remember
        from agentos import brain_landing
        brain, _, _ = self.brain()
        brain.nudge('Watch this assignment')
        load = mock.Mock(return_value={'missions': set(), 'planned_missions': set(),
                                       'conversations': set()})
        def scope(_intent):
            return remember(self.graph, 'sense-scope', load)
        def assignments(_intent):
            scope(_intent)
            return []
        def observed(_brain, projection):
            scope(None)
            return projection, 'digest'
        with mock.patch.object(brain, '_goal_scope', side_effect=scope), \
             mock.patch.object(brain, '_assignment_targets', side_effect=assignments), \
             mock.patch.object(brain_landing, 'observed_world', side_effect=observed):
            brain.sense()
            load.assert_called_once()
            brain.sense()
            self.assertEqual(load.call_count, 2, 'facts must expire after each sense')

    def test_progress_digest_ignores_clocks_but_tracks_authority(self):
        brain, _, _ = self.brain()
        brain.nudge("Watch this assignment")
        state = {
            "missions": [{
                "mission_id": "m1", "state": "RUNNING", "version": "v1",
                "updated_at": "2026-08-16T01:00:00Z",
            }],
            "open_decisions": [], "planning_jobs": [],
            "assignment_targets": [], "recent_history": [],
        }
        first = brain.progress_digest(state)
        state["missions"][0]["updated_at"] = "2026-08-16T02:00:00Z"
        self.assertEqual(brain.progress_digest(state), first)
        state["missions"][0]["version"] = "v2"
        self.assertNotEqual(brain.progress_digest(state), first)

    def test_complete_gate_red_queues_one_repair_after_authorization(self):
        brain, service, transport = self.brain()
        brain.nudge("Keep the exact-main deployment healthy")
        candidate, verdict_digest = self.set_failed_ios_gate(service)

        proposed = brain.step()

        self.assertEqual(proposed["status"], "awaiting_human")
        self.assertEqual(transport.calls, [])
        decision = self.graph.require(proposed["decision_id"])
        self.assertEqual(decision.payload["action"], "queue_gate_repair")
        self.assertEqual(decision.payload["target"], {
            "candidate_sha": candidate, "verdict_digest": verdict_digest})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

        completed = brain.step()

        self.assertEqual(completed["status"], "acted")
        ideas = [
            node for node in self.graph.nodes_of_type("Idea", limit=100)
            if "brain-gate-repair" in (node.payload.get("tags") or [])]
        self.assertEqual(len(ideas), 1)
        self.assertEqual(ideas[0].provenance["import_digest"], verdict_digest)
        self.assertIn("NativeProofFreshnessTest.test_current",
                      ideas[0].payload["text"])
        restarted = OperatorBrain(service, self.repo)
        state, digest = restarted.sense()
        self.assertEqual(
            restarted._dispatch_gate_diagnosis(
                state.get("gate_diagnosis"), digest,
                restarted._active_intent_node()), [])

    def test_exact_target_goal_cannot_absorb_global_gate_repair(self):
        assigned = self.idea("Exact work")
        brain, service, _ = self.brain()
        goal = brain.nudge(f"Work only on {assigned.id}")
        candidate, verdict_digest = self.set_failed_ios_gate(service)
        target = {
            "candidate_sha": candidate, "verdict_digest": verdict_digest}
        new_work = {"text": "Unrelated work", "engine": "claude"}

        state, _ = brain.sense()
        self.assertIsNone(state["gate_diagnosis"])
        for action, payload in (
                ("queue_gate_repair", target), ("submit_idea", new_work)):
            with self.assertRaises(BrainError) as caught:
                brain._validate_semantics(proposal(action, payload, True))
            self.assertEqual(caught.exception.code, "brain.target_outside_goal")

        for action, payload in (
                ("queue_gate_repair", target), ("submit_idea", new_work)):
            decision = self.graph.put_node("Decision", {
                "kind": "operator_brain.authorization",
                "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
                "repo_root": str(self.repo.resolve()),
                "standing_intent_id": goal["id"], "action": action,
                "target": payload, "rationale": "Previously authorized.",
                "options": ["authorize", "reject"],
            }, {"creator": brain.actor})
            answer = self.graph.put_node(
                "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
            self.graph.put_edge(answer.id, decision.id, "answers")
            resumed = brain._resume_authorization(decision)
            self.assertEqual(resumed["status"], "failure")
            self.assertIn("brain.target_outside_goal", resumed["error"])
        self.assertEqual(service.calls, [])

    def test_gate_repair_authorization_fails_closed_when_candidate_moves(self):
        brain, service, _ = self.brain()
        brain.nudge("Keep the exact-main deployment healthy")
        service.canonical_gate = {
            "status": "failed", "commit": "a" * 40,
            "verdict": {
                "digest": "sha256:" + "b" * 64, "complete": True,
                "failed_modules": ["test_alpha"],
                "failing_tests": ["tests.test_alpha.Case.test_one"],
                "wedged_modules": [],
                "failures": [self.gate_failure(
                    "test_alpha", "tests.test_alpha.Case.test_one")],
            },
        }
        proposed = brain.step()
        decision = self.graph.require(proposed["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        service.canonical_gate = {
            "status": "failed", "commit": "c" * 40,
            "verdict": {
                "digest": "sha256:" + "d" * 64, "complete": False,
                "failures": [],
            },
        }

        result = brain.step()

        self.assertEqual(result["status"], "failure")
        self.assertIn("brain.gate_repair_stale", result["error"])
        self.assertEqual(self.graph.nodes_of_type("Idea", limit=100), [])

    def workflow_mission(self, state, **payload):
        """A workflow-store Mission brought to ``state`` by legal transitions."""
        mission = NativeGraphCase.mission(self, ulid(), goal=payload.pop("goal"), payload=payload)
        self.advance(mission.id, *_TO_STATE[state])
        return mission

    def native_service(self, **overrides):
        service = self.make_service(**overrides)
        service.state_root.mkdir(parents=True, exist_ok=True)
        return service, service.state_root

    def test_real_service_board_projects_all_supported_active_states(self):
        service, state_root = self.native_service(
            oracle_transports={"claude": ScriptedTransport()}, engines={})
        statuses = (
            "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
            "DRAFT_READY", "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
        )
        mission_ids = []
        for status in statuses:
            mission = self.workflow_mission(
                status, goal=f"mission {status}", engine="codex",
                repository={"root": str(self.repo.resolve()), "base_commit": "a" * 40})
            mission_ids.append(mission.id)
        decision = self.graph.put_node("Decision", {
            "title": "Choose", "question": "Continue?", "options": ["continue"],
        }, {"creator": "test"})
        self.graph.put_edge(decision.id, mission_ids[0], "decides")
        idea = self.graph.put_node("Idea", {
            "text": "queued", "status": "queued",
            "repository_root": str(self.repo.resolve()),
        }, {"creator": "test"})
        idea_decision = self.graph.put_node("Decision", {
            "kind": "queue_groom_retirement", "idea_id": idea.id,
            "repo_root": str(self.repo.resolve()),
            "target": {"idea_id": idea.id}, "title": "Retire?",
            "question": "Retire delivered work?", "options": ["retire", "keep"],
        }, {"creator": "test"})
        self.graph.put_edge(idea_decision.id, idea.id, "decides")
        (state_root / "continuous-deploy.json").write_text(json.dumps({
            "deployed_commit": "b" * 40, "proved_at": 1.0}))
        gate_dir = state_root / "verification-evidence" / "deploy"
        gate_dir.mkdir(parents=True)
        (gate_dir / f"{'b' * 40}.json").write_text(json.dumps({
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": "b" * 40},
            "result": {"passed": True, "exit_code": 0}}))
        board = service.operator_board(repo_root=str(self.repo), planning_jobs=[{
            "job_id": "job", "kind": "planning", "status": "running",
            "association": {"type": "idea", "id": idea.id},
        }])
        self.assertEqual(
            {row["state"] for row in board["missions"]}, set(statuses))
        self.assertEqual(len(board["missions"]), len(statuses))
        self.assertEqual(
            {row["decision_id"] for row in board["open_decisions"]},
            {decision.id, idea_decision.id})
        projected_idea = next(
            row for row in board["open_decisions"]
            if row["decision_id"] == idea_decision.id)
        self.assertEqual(projected_idea["idea_id"], idea.id)
        self.assertEqual(board["planning_jobs"][0]["job_id"], "job")
        self.assertEqual(board["queued_idea_depth"], 1)
        conversation = self.graph.put_node("Conversation", {
            "status": "planned", "repository_root": str(self.repo.resolve()),
        }, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission_ids[0], "proposes")
        self.assertEqual(service.queued_ideas(), [])
        self.assertEqual(
            service.operator_board(repo_root=str(self.repo))["queued_idea_depth"],
            0)
        detail = service.show(mission_ids[0])
        self.assertEqual(
            [check["id"] for check in detail["spec_readiness"]["checks"]],
            ["planning_consistency", "canonical_preflight", "base_freshness", "hermetic_verification",
             "empirical_envelope", "goal_bound", "slopcheck_baseline", "ios_proof_pins",
             "test_lane_registration", "storage_native_evidence", "criteria_test_coverage", "cli_smoke_coverage",
             "scout_readonly", "prose_style",
             "spec_shape"])
        self.assertEqual(
            next(check["evidence"] for check in detail["spec_readiness"]["checks"]
                 if check["id"] == "canonical_preflight"),
            detail["preflight"])
        self.assertEqual(board["deploy"]["status"], "attested")
        self.assertEqual(board["canonical_gate"]["status"], "passed")
        binding = next(row for row in board["missions"] if row["mission_id"] == mission_ids[0])
        first = service.claim_operator_brain_action(
            mission_id=binding["mission_id"],
            mission_version=binding["version"], world_digest="world",
            action="report_only", actor="test")
        duplicate = service.claim_operator_brain_action(
            mission_id=binding["mission_id"],
            mission_version=binding["version"], world_digest="world",
            action="report_only", actor="test")
        self.assertEqual((first["status"], duplicate["status"]),
                         ("claimed", "duplicate"))
        self.advance(binding["mission_id"], *_TO_STATE["APPROVED"])
        advanced = service.operator_board(repo_root=str(self.repo))["missions"]
        advanced = next(row for row in advanced
                        if row["mission_id"] == binding["mission_id"])
        self.assertNotEqual(advanced["version"], binding["version"])
        self.assertEqual(service.claim_operator_brain_action(
            mission_id=advanced["mission_id"],
            mission_version=advanced["version"], world_digest="world-2",
            action="start_run", actor="test")["status"], "claimed")

    def test_a_refused_retry_or_cancel_does_not_fence_the_next_claim(self):
        """2026-11-04/05: refused cancels and retries fenced six Builds for up
        to 20 hours; the Brain reported "claim outstanding" every pass."""
        service, _ = self.native_service(oracle_transports={}, engines={})
        mission = self.workflow_mission(
            "DRAFT_READY", goal="stuck", engine="codex",
            repository={"root": str(self.repo.resolve()), "base_commit": "a" * 40})
        version = service.operator_mission_version(mission.id)

        def claim(action):
            return service.claim_operator_brain_action(
                mission_id=mission.id, mission_version=version, world_digest="w",
                action=action, actor="operator-brain")

        def failed(action, creator="operator-brain"):
            self.graph.put_node("Event", {
                "kind": "operator_brain.action", "action": action, "status": "failure",
                "mission_id": mission.id, "mission_version": version}, {"creator": creator})

        cancel = claim("cancel")
        self.assertEqual(cancel["status"], "claimed")
        self.assertEqual(claim("retry_delivery")["status"], "duplicate")
        failed("cancel", creator="someone-else")
        self.assertEqual(claim("retry_delivery")["status"], "duplicate")
        failed("cancel")
        retry = claim("retry_delivery")
        self.assertEqual(retry["status"], "claimed")
        # A claim with no recorded failure still fences, and so does a failed
        # action whose effect is not the Build's own transition.
        self.assertEqual(claim("cancel")["status"], "duplicate")
        failed("retry_delivery")
        self.assertEqual(claim("approve")["status"], "claimed")
        failed("approve")
        self.assertEqual(claim("cancel")["status"], "duplicate")

    def test_real_service_board_projects_complete_candidate_bound_gate_red(self):
        service, state_root = self.native_service(
            oracle_transports={"claude": ScriptedTransport()}, engines={})
        gate_dir = state_root / "verification-evidence" / "deploy"
        gate_dir.mkdir(parents=True)
        candidate = "a" * 40
        (state_root / "continuous-deploy.json").write_text(json.dumps({
            "deployed_commit": "b" * 40,
            "failed_candidate": {
                "commit": candidate, "detail": "candidate gate exited 1",
                "failed_at": 1.0,
            },
        }))
        verdict = {
            "schema": "agentos.gate-verdict.v1", "passed": False,
            "failed_modules": ["test_ios_theme"],
            "wedged_modules": [],
            "failing_tests": [
                "tests.test_ios_theme.NativeProofFreshnessTest.test_current"],
            "failures": [self.gate_failure(
                "test_ios_theme",
                "tests.test_ios_theme.NativeProofFreshnessTest.test_current")],
            "shard_status": [],
        }
        (gate_dir / f"{candidate}.verdict.json").write_text(
            json.dumps(verdict))

        gate = service.operator_board(repo_root=str(self.repo))["canonical_gate"]

        self.assertEqual(gate["status"], "failed")
        self.assertEqual(gate["commit"], candidate)
        self.assertTrue(gate["verdict"]["complete"])
        self.assertEqual(gate["verdict"]["failures"], verdict["failures"])
        self.assertRegex(gate["verdict"]["digest"], r"^sha256:[0-9a-f]{64}$")

    def test_real_service_board_unifies_checkout_paths_by_origin(self):
        clone = Path(self.tmp.name) / "other-clone"
        clone.mkdir()
        for root in (self.repo, clone):
            git(root, "init", "-b", "main")
            git(root, "remote", "add", "origin",
                "git@github.com:BTMERR/agent-os-v1.git")
        service, _ = self.native_service(
            oracle_transports={"claude": ScriptedTransport()}, engines={})
        mission = self.workflow_mission(
            "RUNNING", goal="same repository from another clone", engine="codex",
            repository={"root": str(clone.resolve()), "base_commit": "a" * 40})
        self.graph.put_node("Idea", {
            "text": "queued from the other clone", "status": "queued",
            "repository_root": str(clone.resolve()),
        }, {"creator": "test"})

        board = service.operator_board(repo_root=str(self.repo))

        self.assertEqual(board["repository_identity"],
                         "github.com/btmerr/agent-os-v1")
        self.assertEqual(
            set(board["repository_roots"]),
            {str(self.repo.resolve()), str(clone.resolve())})
        self.assertEqual(
            [row["mission_id"] for row in board["missions"]], [mission.id])
        self.assertEqual(board["queued_idea_depth"], 1)
        brain = OperatorBrain(service, self.repo)
        self.assertFalse(brain.has_active_mission())
        brain.nudge(f"Operate only Build {mission.id}")
        self.assertTrue(brain.has_active_mission())

    def test_stale_conversation_target_resenses_once_without_effect(self):
        mission = self.mission("already settled")
        brain, service, transport = self.brain(
            proposal("start_run", {"mission_id": mission.id}))
        self.assign(brain, mission)
        first = service.operator_board(repo_root=self.repo)
        first["missions"] = []
        second = {**first, "recent_history": [{
            "mission_id": mission.id, "state": "MERGED",
            "displayed_state": "MERGED",
        }]}
        service.operator_board = mock.Mock(side_effect=[first, second])
        accepted = brain.conversational_intent(
            "Start that Build", mode="follow_up")

        result = brain.step()

        self.assertEqual(result["status"], "stale")
        self.assertFalse(result["effect"])
        self.assertEqual(result["conversation_id"], accepted["turn_id"])
        self.assertEqual(service.operator_board.call_count, 2)
        self.assertEqual(service.calls, [])
        stale = next(
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.action_stale")
        self.assertFalse(stale.payload["effect"])
        self.assertEqual(stale.payload["current_mission"]["state"], "MERGED")
        self.assertNotEqual(
            stale.payload["proposed_state_digest"],
            stale.payload["current_state_digest"])
        entry = next(
            row for row in thread_view(self.graph, self.repo)
            if row["id"] == stale.id)
        self.assertEqual(entry["state_label"], "No action taken")
        self.assertIsNone(OperatorBrain(
            service, self.repo)._pending_conversation())
        self.assertEqual(len(transport.calls), 1)

    def test_batched_authorized_failures_do_not_suppress_other_missions(self):
        missions = [
            self.mission(goal)
            for goal in ("one", "two")]

        class BoardTransport:
            engine_id = "board"
            model = "board-model"

            def run_turn(inner, **kwargs):
                context = json.loads(kwargs["prompt"].splitlines()[-1])
                response = {
                    "world_digest": context["state_digest"], "actions": [],
                    "mission_actions": [{
                        **proposal("retry_pipeline", {
                            "mission_id": row["mission_id"]}),
                        "mission_id": row["mission_id"],
                        "mission_version": row["version"],
                    } for row in context["state"]["missions"]],
                }
                return OracleTurn("board", "board-thread",
                                  json.dumps(response), 1, "")

        transport = BoardTransport()
        service = Service(self.graph, {"claude": transport})
        service.missions = [{
            "mission_id": mission.id, "state": "FAILED",
            "workflow_version": 1} for mission in missions]
        attempted = []

        def retry(mission_id):
            attempted.append(mission_id)
            if mission_id == missions[0].id:
                raise RuntimeError("first refused")
            return {"state": "VERIFYING"}

        service.retry_pipeline = retry
        brain = OperatorBrain(service, self.repo)
        self.assign(brain, *missions, statement="Recover the board safely")
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human")
        self.assertEqual(len(waiting["results"]), 2)
        for decision in self.graph.nodes_of_type("Decision"):
            answer = self.graph.put_node(
                "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
            self.graph.put_edge(answer.id, decision.id, "answers")
        result = brain.step()
        self.assertEqual(result["status"], "failure")
        self.assertEqual(set(attempted), {mission.id for mission in missions})
        self.assertEqual(
            {item["status"] for item in result["results"]},
            {"failure", "acted"})

    def test_concurrent_turns_claim_one_effect_per_mission_version(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "recover"}, {"creator": "test"})
        brain, service, _ = self.brain()
        goal = self.assign(brain, mission)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
        }, goal["id"])
        service.missions = [{"mission_id": mission.id, "state": "FAILED",
                             "workflow_version": 7}]
        row = service.operator_board(repo_root=self.repo)["missions"][0]
        proposal_value = {
            **proposal("retry_pipeline", {"mission_id": mission.id}),
            "mission_id": mission.id, "mission_version": row["version"],
            "world_digest": "world",
        }
        barrier = threading.Barrier(3)
        outcomes = []

        def run():
            barrier.wait()
            outcomes.append(brain._execute(proposal_value, source=source.id))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(
            sorted(item["status"] for item in outcomes), ["acted", "duplicate"])
        self.assertEqual(
            [call for call in service.calls if call[0] == "retry_pipeline"],
            [("retry_pipeline", mission.id)])

    def test_read_only_reports_leave_operational_claim_available_without_correction_loop(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "watch"}, {"creator": "test"})
        brain, service, _ = self.brain()
        service.missions = [{
            "mission_id": mission.id, "state": "RUNNING",
            "workflow_version": 1,
        }]
        goal = self.assign(brain, mission)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
        }, goal["id"])
        row = service.operator_board(repo_root=self.repo)["missions"][0]
        report = {
            **proposal("report_only", {"message": "Still running."}),
            "mission_id": mission.id, "mission_version": row["version"],
            "world_digest": "world",
        }

        first = brain._execute(report, source=source.id)
        duplicate = brain._execute(report, source=source.id)

        self.assertEqual(first["status"], "reported")
        self.assertEqual(duplicate["status"], "reported")
        self.assertEqual(service._claims, {})
        self.assertEqual([
            event for event in self.graph.nodes_of_type("Event")
            if event.payload.get("kind") == "operator_brain.turn_feedback"
        ], [])

    def test_new_mission_verbs_use_existing_authority_preserving_seams(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "ship"}, {"creator": "test"})
        brain, service, _ = self.brain()
        goal = self.assign(brain, mission)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
        }, goal["id"])
        cases = (
            ("gate_spec", "SPEC_READY", "gate_spec"),
            ("retry_pipeline", "FAILED", "retry_pipeline"),
            ("land", "DRAFT_READY", "land"),
            ("cancel", "SPEC_READY", "cancel"),
        )
        for version, (action, state, expected_call) in enumerate(cases, 1):
            service.missions = [{
                "mission_id": mission.id, "state": state,
                "workflow_version": version}]
            row = service.operator_board(repo_root=self.repo)["missions"][0]
            outcome = brain._execute({
                **proposal(action, {"mission_id": mission.id}),
                "mission_id": mission.id, "mission_version": row["version"],
                "world_digest": f"world-{version}",
            }, source=source.id, authorization_id=f"authorization-{version}")
            self.assertEqual(outcome["status"], "acted")
            self.assertEqual(service.calls[-1][0], expected_call)

    def test_transport_model_selection_and_unavailable_fails_closed(self):
        brain, service, transport = self.brain(proposal(), transport="other", model="m1")
        brain.nudge("Observe"); brain.step()
        self.assertEqual(transport.calls[0]["model"], "m1")
        with self.assertRaisesRegex(BrainError, "brain.transport_unavailable"):
            OperatorBrain(service, self.repo, transport="missing")

    def test_brain_output_schemas_are_openai_strict(self):
        def check(value, path="$"):
            if isinstance(value, list):
                for index, item in enumerate(value):
                    check(item, f"{path}[{index}]")
                return
            if not isinstance(value, dict):
                return
            kinds = value.get("type")
            if kinds == "object" or (
                    isinstance(kinds, list) and "object" in kinds):
                self.assertIs(
                    value.get("additionalProperties"), False, path)
                properties = value.get("properties")
                self.assertIsInstance(properties, dict, path)
                self.assertEqual(
                    set(value.get("required") or ()), set(properties), path)
            for key, item in value.items():
                check(item, f"{path}.{key}")

        check(ACTION_SCHEMA, "ACTION_SCHEMA")
        check(BATCH_SCHEMA, "BATCH_SCHEMA")

    def test_strict_nullable_sentinels_preserve_existing_action_shape(self):
        normalized = OperatorBrain._validate({
            "action": "submit_idea",
            "target": {
                "text": "Record the defect",
                "engine": "codex",
                "product_gate": None,
            },
            "rationale": "This is the next safe action.",
            "ask_first": False,
            "message": None,
        })
        self.assertEqual(normalized, {
            "action": "submit_idea",
            "target": {"text": "Record the defect", "engine": "codex"},
            "rationale": "This is the next safe action.",
            "ask_first": False,
        })

    def test_cancel_target_carries_optional_supersession(self):
        for schema in (ACTION_SCHEMA, brain_mod.CONVERSATION_SCHEMA):
            self.assertIn({"mission_id", "superseded_by", "reason"}, [
                set(option["properties"])
                for option in schema["properties"]["target"]["anyOf"]])
        reason = {"tag": "spec_defect", "note": "Wrong scope."}
        cases = (
            ({"mission_id": "M1"}, {"mission_id": "M1"}),
            ({"mission_id": "M1", "superseded_by": None, "reason": None},
             {"mission_id": "M1"}),
            ({"mission_id": "M1", "superseded_by": "M2", "reason": reason},
             {"mission_id": "M1", "superseded_by": "M2", "reason": reason}),
            ({"mission_id": "M1", "superseded_by": "M2",
              "reason": {"tag": "base_moved", "note": None}},
             {"mission_id": "M1", "superseded_by": "M2",
              "reason": {"tag": "base_moved"}}),
        )
        for target, expected in cases:
            with self.subTest(target=target):
                self.assertEqual(OperatorBrain._validate(
                    proposal("cancel", target))["target"], expected)
        with self.assertRaisesRegex(BrainError, "brain.target_invalid"):
            OperatorBrain._validate(proposal(
                "cancel", {"mission_id": "M1", "force": True}))

    def _draft_ready_cancel(self, target_extra=None):
        mission = self.mission("Delivered Build")
        brain, service, _ = self.brain(proposal(
            "cancel", {"mission_id": mission.id, **(target_extra or {})}, True))
        self.assign(brain, mission)
        service.missions = [{"mission_id": mission.id, "state": "DRAFT_READY"}]
        return brain, service, mission

    def _authorization_cards(self):
        return [node for node in self.graph.nodes_of_type("Decision")
                if node.payload.get("kind") == "operator_brain.authorization"]

    def test_draft_ready_cancel_without_supersession_is_refused_on_both_paths(self):
        brain, service, _ = self._draft_ready_cancel()
        result = brain.step()
        self.assertEqual((result["status"], result["error_code"]),
                         ("correctable", "brain.target_invalid"), result)
        state, digest = brain.sense()
        row = state["missions"][0]
        with self.assertRaisesRegex(BrainError, "superseded_by") as batch:
            brain._validate_batch({"world_digest": digest, "actions": [],
                "mission_actions": [{**proposal("cancel", {"mission_id": row["mission_id"]}),
                                     "mission_id": row["mission_id"],
                                     "mission_version": row["version"]}]}, state, digest)
        self.assertEqual(batch.exception.code, "brain.target_invalid")

        conversation, service, _ = self._draft_ready_cancel()
        turn = conversation.conversational_intent(
            "Cancel the delivered Build.", mode="follow_up")["turn_id"]
        with self.assertRaisesRegex(BrainError, "superseded_by") as chat:
            conversation._answer_conversation(self.graph.require(turn))
        self.assertEqual(chat.exception.code, "brain.target_invalid")
        self.assertEqual(self._authorization_cards(), [])
        self.assertEqual(service.calls, [])

    def test_authorized_superseded_cancel_carries_reference_and_cause(self):
        supersession = {"superseded_by": "M2",
                        "reason": {"tag": "spec_defect", "note": "Wrong scope."}}
        brain, service, mission = self._draft_ready_cancel(supersession)
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human", waiting)
        card = self.graph.require(waiting["decision_id"])
        self.assertEqual(card.payload["target"],
                         {"mission_id": mission.id, **supersession})
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, card.id, "answers")

        result = brain.step()

        self.assertEqual(result["status"], "acted", result)
        self.assertEqual(service.calls, [("cancel", mission.id, supersession)])

    def test_spec_ready_cancel_keeps_the_bare_service_call(self):
        mission = self.mission()
        brain, service, _ = self.brain()
        goal = self.assign(brain, mission)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"]}, goal["id"])
        service.missions = [{"mission_id": mission.id, "state": "SPEC_READY"}]
        row = service.operator_board(repo_root=self.repo)["missions"][0]
        outcome = brain._execute({
            **proposal("cancel", {"mission_id": mission.id}),
            "mission_id": mission.id, "mission_version": row["version"],
            "world_digest": "world"}, source=source.id, authorization_id="authorization")
        self.assertEqual(outcome["status"], "acted", outcome)
        self.assertEqual(service.calls, [("cancel", mission.id)])

    def _bare_cancel(self, target_extra=None):
        mission = self.mission()
        brain, service, _ = self.brain()
        goal = self.assign(brain, mission)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"]}, goal["id"])
        service.missions = [{"mission_id": mission.id,
                             "state": "RECOVERY_REQUIRED"}]
        row = service.operator_board(repo_root=self.repo)["missions"][0]
        outcome = brain._execute({
            **proposal("cancel", {"mission_id": mission.id,
                                  **(target_extra or {})}),
            "mission_id": mission.id, "mission_version": row["version"],
            "world_digest": "world"}, source=source.id,
            authorization_id="authorization")
        return outcome, service, mission

    def test_bare_cancel_sends_note_or_tag_as_text_reason(self):
        cases = (
            ({"tag": "other", "note": "  goal already merged "},
             "goal already merged"),
            ({"tag": "other"}, "other"),
            ({"tag": "other", "note": "   "}, "other"),
        )
        for reason, text in cases:
            with self.subTest(reason=reason):
                outcome, service, mission = self._bare_cancel({"reason": reason})
                self.assertEqual(outcome["status"], "acted", outcome)
                self.assertEqual(service.calls,
                                 [("cancel", mission.id, {"reason": text})])

    def test_bare_cancel_without_reason_surfaces_reason_required(self):
        from agentos.errors import ServiceError
        calls = []

        def refuse(service, mission_id, **kwargs):
            calls.append((mission_id, kwargs))
            raise ServiceError("cancel.reason_required")
        with mock.patch.object(type(self.brain()[1]), "cancel", refuse):
            outcome, _, mission = self._bare_cancel()
        self.assertEqual(calls, [(mission.id, {})])
        self.assertEqual(outcome["status"], "failure", outcome)
        self.assertEqual(outcome["error"], "cancel.reason_required")

    def test_trust_override_rejection_and_exactly_once_authorization(self):
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("approve", {"mission_id": mission.id}, False))
        self.assign(brain, mission, statement="Approve safe work")
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human")
        self.assertTrue(service.notifier.nodes)
        decision = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node("Answer", {"choice": "reject"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(brain.step()["status"], "rejected")
        self.assertEqual(service.calls, [])

    def _bulk_fill(self, graph, node_type, payload, ids):
        """Insert unrelated filler nodes into this test's project in one
        statement, after every real node, and move the graph head past them."""
        ids = list(ids)
        workspace = graph.scope.workspace
        with self.admin.transaction():
            base = self.admin.execute(
                "SELECT node_position FROM agentos.graph_heads WHERE workspace_id=%s",
                (workspace,)).fetchone()[0]
            self.admin.execute(
                "INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,"
                "schema_version,payload,provenance,digest,created_at) "
                "SELECT %s,%s,filler.id,%s+filler.n,%s,1,convert_to(%s,'UTF8'),"
                "convert_to(%s,'UTF8'),%s,'2026-01-01T00:00:00Z' "
                "FROM unnest(%s::text[]) WITH ORDINALITY AS filler(id,n)",
                (workspace, graph.project, base, node_type, json.dumps(payload),
                 json.dumps({"creator": "operator-brain"}), content_digest(payload), ids))
            self.admin.execute(
                "UPDATE agentos.graph_heads SET node_position=%s WHERE workspace_id=%s",
                (base + len(ids), workspace))

    def test_pending_and_resume_authorization_survive_100k_unrelated_action_events(self):
        """graph.authorization_status resolves execution status by predicate
        (kind, authorization id, creator) before any row-count bound, so an
        authorized-and-executed Decision stays reported correctly -- never
        resurrected as pending, never re-executed on resume -- even past
        100k unrelated operator_brain.action Events recorded after it. The
        capped events_matching scan this replaces would have lost it."""
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("approve", {"mission_id": mission.id}, False))
        self.assign(brain, mission, statement="Approve safe work")
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human")
        decision = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        executed = brain.step()
        self.assertEqual(executed["action"], "approve")
        self.assertEqual(len(service.calls), 1)

        self._bulk_fill(
            self.graph, "Event",
            {"kind": "operator_brain.action", "authorization_id": "unrelated",
             "status": "success"},
            (f"ZZ{index:024d}" for index in range(100_001)))

        self.assertEqual(brain._pending_authorizations(), [])
        resumed = brain._resume_authorization(decision)
        self.assertEqual(resumed["status"], "idle")
        self.assertEqual(len(service.calls), 1, "resume must not re-execute")

    def test_withdraw_goal_authorizations_survives_100k_unrelated_decisions(self):
        """_decisions_bound_to_goal applies the kind/standing_intent_id/
        creator predicates before any row-count bound, so a goal's pending
        authorization stays withdrawable even past 100k unrelated Decision
        nodes bound to other goals -- the capped nodes_of_type scan this
        replaces would have lost it."""
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("approve", {"mission_id": mission.id}, False))
        intent = self.assign(brain, mission, statement="Approve safe work")
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human")
        decision = self.graph.require(waiting["decision_id"])

        self._bulk_fill(
            self.graph, "Decision",
            {"kind": "operator_brain.authorization",
             "standing_intent_id": "unrelated-goal"},
            (f"ZZ{index:024d}" for index in range(100_001)))

        withdrawn = brain._withdraw_goal_authorizations(
            intent["id"], reason="goal_completed")
        self.assertEqual(withdrawn, 1)
        answers = [n for _, n in self.graph.neighbors(
            decision.id, edge_type="answers", direction="in")]
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0].payload.get("choice"), "withdrawn")

    def test_retry_always_requires_owner_even_in_light_auto(self):
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("retry_run", {"mission_id": mission.id}, False))
        intent = self.assign(brain, mission, statement="Recover infrastructure")
        with mock.patch("agentos.brain.policy_mod.get_enum", return_value="light_auto"):
            result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(service.calls, [])
        decisions = [n for n in self.graph.nodes_of_type("Event")
                     if n.payload.get("kind") == "operator_brain.decision"]
        self.assertEqual(decisions[0].payload["standing_intent_id"], intent["id"])
        self.assertEqual(decisions[0].payload["transport"], "claude")
        self.assertEqual(decisions[0].payload["action_class"], "retry")
        self.assertEqual(decisions[0].payload["trust_band"], "graduating")
        self.assertEqual(decisions[0].payload["authorization_mode"], "ask_first")
        self.assertTrue(decisions[0].payload["ask_first"])
        self.assertEqual(len(service.notifier.nodes), 1)

    def test_retry_the_service_would_refuse_is_corrected_not_asked(self):
        """2026-11-05: the owner authorized two retry_delivery asks for
        DRAFT_READY Builds, and both failed when they ran. The Brain asks the
        service first and corrects the turn instead of raising a card."""
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("retry_delivery", {"mission_id": mission.id}, True))
        self.assign(brain, mission, statement="Recover delivery")
        refusal = {"mission_id": mission.id, "state": "DRAFT_READY",
                   "requested_action": "retry_delivery",
                   "recovery_hint": {"recommended_action": "replan", "reason": "gate red"}}
        service.retry_refusal = mock.Mock(return_value=refusal)
        result = brain.step()
        self.assertEqual(result["status"], "correctable", result)
        service.retry_refusal.assert_called_once_with(mission.id, "retry_delivery")
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        feedback = [node for node in self.graph.nodes_of_type("Event")
                    if node.payload.get("kind") == "operator_brain.turn_feedback"]
        self.assertEqual(feedback[0].payload["error_code"], "brain.retry_ineligible")
        self.assertIn("replan", str(feedback[0].payload["error_detail"]))

    def test_trust_reads_only_the_named_build(self):
        """2026-11-06: listing every Build for each proposal cost ~75 s, so a
        ten-Build pass took twelve minutes."""
        mission = self.mission()
        brain, service, _ = self.brain(proposal())
        service.missions = [{"mission_id": mission.id, "state": "FAILED", "conversation_id": "c"},
                            {"mission_id": "other", "state": "SPEC_READY"}]
        service.list_mission_options.clear()
        context, _ = brain._trust_context(proposal("retry_run", {"mission_id": mission.id}))
        self.assertEqual((context["mission_state"], context["conversation_id"]), ("FAILED", "c"))
        self.assertEqual(service.list_mission_options, [{"mission_id": mission.id}])

    def test_a_superseding_cancel_needs_a_tag_the_service_accepts(self):
        """2026-11-05/06: the Brain's own tags failed every superseding cancel
        with cancel.respin_cause_invalid."""
        from agentos.brain import BATCH_SCHEMA, _require_cancel_reason
        from agentos.service import RESPIN_CAUSE_TAGS
        self.assertIn(json.dumps(sorted(RESPIN_CAUSE_TAGS)), json.dumps(BATCH_SCHEMA))
        for tag, note in (("superseded_by_merged", None), ("other", None), (None, None)):
            with self.subTest(tag=tag), self.assertRaises(BrainError) as raised:
                _require_cancel_reason({"mission_id": "m", "superseded_by": "n",
                                        "reason": {"tag": tag, "note": note} if tag else None})
            self.assertEqual(raised.exception.code, "brain.cancel_reason_invalid")
        _require_cancel_reason({"mission_id": "m", "superseded_by": "n",
                                "reason": {"tag": "spec_defect", "note": None}})
        _require_cancel_reason({"mission_id": "m", "superseded_by": "n",
                                "reason": {"tag": "other", "note": "Replaced by a merged Build."}})
        _require_cancel_reason({"mission_id": "m", "reason": {"tag": "anything", "note": None}})

    def test_a_bad_cancel_tag_is_corrected_not_dispatched(self):
        mission, successor = self.mission(), self.mission("successor")
        brain, service, _ = self.brain(proposal("cancel", {
            "mission_id": mission.id, "superseded_by": successor.id,
            "reason": {"tag": "superseded", "note": "Replaced."}}, False))
        self.assign(brain, mission, statement="Close replaced work")
        result = brain.step()
        self.assertEqual(result["status"], "correctable", result)
        self.assertEqual(service.calls, [])
        feedback = [node for node in self.graph.nodes_of_type("Event")
                    if node.payload.get("kind") == "operator_brain.turn_feedback"]
        self.assertEqual(feedback[0].payload["error_code"], "brain.cancel_reason_invalid")

    def test_legacy_autonomy_tier_cannot_authorize_actions(self):
        brain, _, _ = self.brain(proposal())
        cases = (
            proposal("reply", {"conversation_id": "c", "message": "hello"}),
            proposal("approve", {"mission_id": "m"}),
            proposal("retry_run", {"mission_id": "m"}),
            proposal("plan_queued", {"idea_id": "i", "engine": "e"}),
            proposal("start_run", {"mission_id": "m"}),
            proposal("land", {"mission_id": "m"}),
        )
        for candidate in cases:
            with self.subTest(action=candidate["action"]):
                verdicts = {
                    brain._authorization_required(candidate, tier)
                    for tier in ("ask_all", "light_auto", "standard_auto")}
                self.assertEqual(verdicts, {True})

    def test_every_recovery_decision_requires_owner(self):
        brain, _, _ = self.brain(proposal())
        def disposition(severity="light", enforcement=False):
            return self.graph.put_node("Decision", {
                "kind": "fix_exhausted_disposition", "severity": severity,
                "enforcement_path": enforcement, "options": ["continue", "stop"],
            }, {"creator": "test"})
        for severity, enforcement in (
                ("light", False), ("high", False), ("light", True)):
            decision = disposition(severity, enforcement)
            candidate = proposal("answer_decision", {
                "decision_id": decision.id, "choice": "continue"})
            self.assertTrue(brain._authorization_required(
                candidate, "light_auto"))

    def test_default_escalation_card_and_decision_provenance(self):
        mission = self.mission()
        brain, service, _ = self.brain(
            proposal("retry_run", {"mission_id": mission.id}))
        self.assign(brain, mission, statement="Recover")
        with mock.patch("agentos.brain.policy_mod.get_enum", return_value="ask_all"):
            result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(len(service.notifier.nodes), 1)
        event = next(n for n in self.graph.nodes_of_type("Event")
                     if n.payload.get("kind") == "operator_brain.decision")
        self.assertEqual(event.payload["authorization_mode"], "ask_first")
        self.assertEqual(event.payload["trust_snapshot"]["consecutive_ratifications"], 0)
        self.assertTrue(event.payload["ask_first"])

    def test_policy_registry_and_scoreboard_autonomy_accounting(self):
        entry = REGISTRY["brain.autonomy"]
        self.assertEqual((entry.type, entry.default), ("enum", "ask_all"))
        self.assertEqual(entry.bounds,
                         frozenset({"ask_all", "light_auto", "standard_auto"}))
        self.assertNotIn("brain.ask_first_all", REGISTRY)
        self.assertEqual(REGISTRY["brain.trust.required_ratifications"].default, 3)
        self.assertEqual(REGISTRY["brain.trust.auto_ratify_window_seconds"].default, 0)
        for payload in (
            {"action": "retry_run", "ask_first": False,
             "autonomy_tier": "light_auto"},
            {"action": "approve", "ask_first": True,
             "autonomy_tier": "standard_auto"},
            {"action": "start_run", "ask_first": True},
            {"action": "report_only", "ask_first": False},
        ):
            self.graph.put_node("Event", {"kind": "operator_brain.decision", **payload},
                                {"creator": "test"})
        totals = compute(self.graph, [])["brain_autonomy"]
        self.assertEqual((totals["autonomous"], totals["escalated"]), (1, 2))
        self.assertEqual(totals["by_tier"]["legacy"]["escalated"], 1)
        self.assertEqual(totals["by_tier"]["light_auto"]["autonomous"], 1)

    def test_progress_runner_stops_on_report_without_continuation(self):
        brain, _, _ = self.brain(proposal())
        brain.nudge("Report status")
        result = brain.run_progress_turn()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(result["turns"], 1)
        self.assertNotIn("_continue", result)
        self.assertEqual(result["progress"]["reason"], "semantic_wait")

    def test_progress_runner_stops_cleanly_for_owner_authorization(self):
        brain, _, _ = self.brain(proposal(
            "submit_idea", {"text": "New Work", "engine": "claude"}))
        brain.nudge("Create this Work")

        result = brain.run_progress_turn()

        self.assertEqual(result["status"], "awaiting_human")
        self.assertNotIn("_continue", result)
        self.assertEqual(result["progress"]["reason"], "awaiting_human")

    def test_progress_runner_continues_only_after_authoritative_change(self):
        board = {
            "missions": [
                {"mission_id": "old-failure", "state": "FAILED"},
                {"mission_id": "first", "state": "SPEC_READY"},
                {"mission_id": "second", "state": "APPROVED"},
            ],
            "recent_history": [
                {"mission_id": "old-merge", "state": "MERGED"},
            ],
        }
        acted = []

        def sense():
            states = ",".join(row["state"] for row in board["missions"])
            return board, states

        def step():
            mission_id = ("first", "second")[len(acted)]
            acted.append(mission_id)
            row = next(row for row in board["missions"]
                       if row["mission_id"] == mission_id)
            row["state"] = "APPROVED" if mission_id == "first" else "DRAFT_READY"
            return {"status": "acted", "mission_id": mission_id}

        brain = object.__new__(OperatorBrain)
        brain.role = "operator"
        brain.sense = mock.Mock(side_effect=sense)
        brain.step = mock.Mock(side_effect=step)
        brain.progress_digest = mock.Mock(
            side_effect=lambda state: ",".join(
                row["state"] for row in state["missions"]))
        brain._record_continuation = mock.Mock()
        brain._active_intent_node = mock.Mock(return_value=None)

        first = brain.run_progress_turn(observed_progress="FAILED,SPEC_READY,APPROVED")
        second = brain.run_progress_turn(
            observed_progress=first["progress"]["after"])

        self.assertEqual(acted, ["first", "second"])
        self.assertTrue(first["_continue"])
        self.assertTrue(second["_continue"])
        self.assertEqual(brain.step.call_count, 2)

    def test_intent_node_on_a_selector_stub_reads_without_a_memo(self):
        # brain_canary admission builds a stub with no repo_root or service;
        # the deploy gate's CLI proof failed on it after the read sweep (2026-10-08).
        brain = object.__new__(OperatorBrain)
        brain.graph, brain.operator_actor = mock.Mock(), "operator-brain"
        brain.repo_root = brain.service = None
        with mock.patch.object(OperatorBrain, "_read_intent_node", return_value="goal") as read:
            self.assertEqual(brain._intent_node(), "goal")
        read.assert_called_once_with()

    def test_progress_runner_yields_after_one_terminal_change(self):
        board = {
            "missions": [{"mission_id": "acted", "state": "RUNNING"}],
            "recent_history": [],
        }

        def step():
            board["missions"][0]["state"] = "FAILED"
            return {"status": "acted", "mission_id": "acted"}

        brain = object.__new__(OperatorBrain)
        brain.role = "operator"
        brain.sense = mock.Mock(side_effect=lambda: (
            board, board["missions"][0]["state"]))
        brain.step = mock.Mock(side_effect=step)
        brain.progress_digest = mock.Mock(
            side_effect=lambda state: state["missions"][0]["state"])
        brain._record_continuation = mock.Mock()
        brain._active_intent_node = mock.Mock(return_value=None)

        result = brain.run_progress_turn(observed_progress="RUNNING")

        self.assertEqual(result["status"], "acted")
        self.assertEqual(result["turns"], 1)
        self.assertTrue(result["_continue"])
        self.assertEqual(brain.step.call_count, 1)

    def test_progress_runner_continues_after_withdrawing_new_stale_card(self):
        brain, service, _ = self.brain(proposal())
        mission = self.mission()
        goal = brain.nudge(f"Ship only Build {mission.id}")
        service.missions = [{
            "mission_id": mission.id, "state": "DRAFT_READY",
            "workflow_version": 1,
        }]
        version = service.operator_mission_version(mission.id)
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
            "action": "land", "target": {"mission_id": mission.id},
            "mission_id": mission.id, "mission_version": version,
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        service.missions[0].update(state="MERGED", workflow_version=2)
        results = iter((
            {"status": "awaiting_human", "decision_id": decision.id},
            {"status": "idle", "report": "No remaining work."},
        ))
        brain.step = mock.Mock(side_effect=lambda: next(results))

        first = brain.run_progress_turn()
        result = brain.run_progress_turn()

        answer = brain._authorization_answer(decision)
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertEqual(answer.payload["reason"], "mission_version_stale")
        self.assertTrue(first["_continue"])
        self.assertEqual(result["status"], "idle")
        self.assertEqual(brain.step.call_count, 2)

    def test_escalation_makes_no_card_for_a_build_that_moved(self):
        brain, service, _ = self.brain(proposal())
        mission = self.mission()
        goal = brain.nudge(f"Ship only Build {mission.id}")
        service.missions = [{
            "mission_id": mission.id, "state": "SPEC_READY",
            "workflow_version": 1,
        }]
        sensed = service.operator_mission_version(mission.id)
        decision_event = brain._event("operator_brain.decision", {
            "repo_root": brain.repo_root, "standing_intent_id": goal["id"],
            "action": "approve", "target": {"mission_id": mission.id},
        })
        # Approved by the owner while the turn was still deciding.
        service.missions[0].update(state="APPROVED", workflow_version=2)

        result = brain._escalate({
            "action": "approve", "target": {"mission_id": mission.id},
            "rationale": "ready", "ask_first": True,
            "mission_id": mission.id, "mission_version": sensed,
        }, decision_event)

        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["code"], "brain.mission_target_stale")
        self.assertEqual([node for node in self.graph.nodes_of_type("Decision")
                          if node.payload.get("kind") == "operator_brain.authorization"], [])
        note = self.graph.require(result["event_id"])
        self.assertEqual(note.payload["kind"], "operator_brain.action_stale")
        self.assertEqual(note.payload["proposed_mission_version"], sensed)
        self.assertEqual(note.payload["current_mission_version"],
                         service.operator_mission_version(mission.id))

    @mock.patch.dict("os.environ", {
        "AGENTOS_VERIFICATION_CONTAINED": "1",
        "AGENTOS_VERIFICATION_PROFILE": "supervisor-tree-v1",
    })
    @mock.patch("agentos.spec_gate.evaluate", return_value={
        "status": "ready", "ready": True, "checks": [],
        "blocking_count": 0, "selected_correction": None,
        "corrective_reply": None,
        "approval_authority": "MissionService.approve canonical preflight",
        "advance_after_approval": False,
    })
    @mock.patch("agentos.brain.policy_mod.get_enum", side_effect=lambda key:
                "standard_auto" if key == "brain.autonomy" else get_enum(key))
    def test_real_service_intent_to_delivery_and_reconstructed_replay(
            self, _tier, _readiness):
        """The central Phase 1a claim holds without a server or live model."""
        repo = Path(self.tmp.name) / "lifecycle-repo"
        copy_repository_fixture(repo)
        planner = ScriptedTransport(mission_proposal(), engine_id="planner")
        reviewer = ScriptedTransport(
            {"criterion_analysis": "the greeting matches the mission",
             "findings": [], "notes": "mission satisfied",
             "reviewed_criteria": [{"criterion": "grep finds hello",
                                   "citation": "verification: grep hello exited 0"}]},
            engine_id="reviewer")
        brain_transport = ScriptedTransport(
            proposal("submit_idea", {"text": "Add a greeting", "engine": "planner"}),
            proposal("approve", {"mission_id": "replaced-below"}),
            proposal("start_run", {"mission_id": "replaced-below"}),
            proposal("report_only", {"message": "Delivery-ready branch is available."}),
            engine_id="brain")
        service, state_root = self.native_service(
            oracle_transports={"claude": brain_transport, "planner": planner,
                               "reviewer": reviewer},
            engines={"stub": StubEngine()})
        # Native run admission needs this host's checkout bound to the project.
        self.identities.bind_checkout(
            self.scope.workspace, service._native_reconcile.__self__.registry.host,
            str(repo.resolve()), self.project)
        service.review_scorer = FakeGradeScorer()
        brain = OperatorBrain(service, repo)
        intent = brain.nudge("Deliver a verified greeting change")

        # Idea submission is protected at every tier.
        waiting = brain.step()
        submit_authorization = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, submit_authorization.id, "answers")
        submitted = OperatorBrain(service, repo).step()
        mission_id = submitted["result"]["mission_id"]
        self.assertEqual(service.show(mission_id)["state"], "SPEC_READY")
        self.assertEqual(len(planner.calls), 1, "the existing Planner must be invoked")

        # Identifiers come from observed service state; the scripted model is
        # adjusted only to emulate that observation on its following turn.
        brain_transport.responses[0]["target"]["mission_id"] = mission_id
        waiting = brain.step()
        self.assertEqual(waiting["status"], "awaiting_human")
        authorization = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, authorization.id, "answers")

        # Reconstructing the callable brain must resume the durable pending
        # authorization, execute it once, and leave no replay opportunity.
        reconstructed = OperatorBrain(service, repo)
        self.assertEqual(reconstructed.step()["action"], "approve")
        self.assertEqual(service.show(mission_id)["state"], "APPROVED")
        approval_actions = lambda: [
            node for node in self.graph.nodes_of_type("Event", limit=1000)
            if node.payload.get("kind") == "operator_brain.action"
            and node.payload.get("authorization_id") == authorization.id]
        self.assertEqual(len(approval_actions()), 1)

        replayed = OperatorBrain(service, repo)
        brain_transport.responses[0]["target"]["mission_id"] = mission_id
        start_waiting = replayed.step()
        self.assertEqual(start_waiting["status"], "awaiting_human")
        start_decision = self.graph.require(start_waiting["decision_id"])
        start_answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(start_answer.id, start_decision.id, "answers")
        self.assertEqual(OperatorBrain(service, repo).step()["action"], "start_run")
        self.assertEqual(len(approval_actions()), 1)

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            final = service.poll(mission_id=mission_id)
            if final["state"] in {
                    "WAITING", "DRAFT_READY", "FAILED", "RECOVERY_REQUIRED"}:
                break
            time.sleep(.01)
        if final["state"] in {"FAILED", "RECOVERY_REQUIRED"}:
            # Nested Seatbelt can fail with sandbox_apply: Operation not permitted
            # even though the candidate worktree is correct. Treat as skip,
            # mirroring test_containment_parity's outer-sandbox guard.
            try:
                evidence = final.get("evidence") or {}
                observations = evidence.get("observations") or []
                if any("sandbox_apply" in str(obs) for obs in observations):
                    self.skipTest("outer sandbox forbids nested Seatbelt")
                if "sandbox_apply" in str(final.get("blocked_reason") or ""):
                    self.skipTest("outer sandbox forbids nested Seatbelt")
                if final.get("blocked_reason") == "containment_unavailable":
                    self.skipTest("test host has no nested containment provider")
            except unittest.SkipTest:
                raise
            except Exception:
                pass
        outcomes = [
            json.loads(path.read_text())
            for path in sorted(
                (state_root / "runs").glob("*/outcome"))
        ]
        self.assertIn(final["state"], {"WAITING", "DRAFT_READY"},
                      (final.get("blocked_reason"), outcomes))
        self.assertTrue(final["evidence"]["passed"])
        self.assertTrue(final["review"]["approve"])
        report = replayed.step()
        self.assertEqual(report["status"], "reported")

        self.assertEqual(self.graph.require(intent["id"]).type, "Memory")
        self.assertTrue(self.graph.nodes_of_type("Mission"))
        self.assertTrue(self.graph.nodes_of_type("Run"))
        self.assertEqual(len(self.graph.neighbors(
            authorization.id, edge_type="answers", direction="in")), 1)
        kinds = {node.payload.get("kind") for node in
                 self.graph.nodes_of_type("Event", limit=1000)}
        self.assertIn("operator_brain.decision", kinds)
        self.assertIn("operator_brain.action", kinds)

    def test_product_gate_feedback_corrects_missing_owner_authority(self):
        """The host gives a pre-effect gate error back to the same model
        episode, which can remove the optional gate and proceed once."""
        blocked = proposal("submit_idea", {
            "text": "Add a risky feature", "engine": "claude",
            "product_gate": {"frame": {
                "settled_by_owner": [{"statement": "Ship this feature."}],
                "open_decisions": [],
                "evidence": [{"label": "Observed",
                              "statement": "The request is explicit."}],
                "owner_authority_decision_id": "01MISSING",
            }},
        })
        corrected = proposal("submit_idea", {
            "text": "Add a risky feature", "engine": "claude"})
        brain, service, transport = self.brain(blocked, corrected)
        brain.nudge("Ship the thing")

        result = settle_progress(brain)

        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(service.calls, [])
        self.assertEqual(len(self.graph.nodes_of_type("Decision")), 1)
        feedback = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.turn_feedback"]
        self.assertEqual(len(feedback), 1)
        self.assertEqual(
            feedback[0].payload["error_code"],
            "brain.product_gate_blocked")
        self.assertIn("missing:owner_authority",
                      feedback[0].payload["error_detail"])
        correction_context = json.loads(
            transport.calls[1]["prompt"].splitlines()[-1])
        self.assertEqual(transport.calls[1]["thread_id"], "brain-thread")
        self.assertEqual(
            correction_context["turn_feedback"]["error_code"],
            "brain.product_gate_blocked")
        self.assertIn("No action effect occurred",
                      correction_context["turn_feedback"]["instruction"])

    def proposal_feedback(self):
        return next(node.payload for node in self.graph.nodes_of_type("Event")
                    if node.payload.get("kind") == "operator_brain.turn_feedback")

    def test_refused_batch_names_its_proposal_and_leaves_the_others_unjudged(self):
        valid = proposal("report_only", {"message": "Still on track."})
        brain, service, transport = self.brain()
        brain.nudge("Ship the thing")
        outside = self.idea("Unrelated work")
        out_of_goal = proposal("plan_queued", {"idea_id": outside.id, "engine": "claude"})
        transport.responses.extend([{
            "world_digest": brain.sense()[1], "mission_actions": [],
            "actions": [valid, out_of_goal]}, valid])

        first = brain.run_progress_turn()

        self.assertEqual(first["error_code"], "brain.target_outside_goal")
        self.assertIn("actions[1] (plan_queued)", first["report"])
        feedback = self.proposal_feedback()
        self.assertEqual(feedback["error_detail"], outside.id)
        self.assertEqual(feedback["refused_proposal"], {
            "list": "actions", "index": 1, "action": "plan_queued",
            "target": json.dumps(out_of_goal["target"], sort_keys=True)})
        self.assertIn(
            "No proposal in the batch was executed and the other proposals "
            "were not judged, so they can be proposed again.", feedback["report"])
        self.assertEqual(settle_progress(brain)["status"], "reported")
        self.assertEqual(service.calls, [])
        retry = json.loads(transport.calls[1]["prompt"].splitlines()[-1])["turn_feedback"]
        self.assertEqual(retry["refused_proposal"]["index"], 1)
        self.assertEqual(retry["refused_proposal"]["action"], "plan_queued")
        self.assertIn(outside.id, retry["refused_proposal"]["target"])
        self.assertIn("were not judged", retry["batch_note"])

    def test_batch_level_refusal_names_no_refused_proposal(self):
        brain, _, transport = self.brain({
            "world_digest": "sha256:stale", "mission_actions": [],
            "actions": [proposal()]}, proposal())
        brain.nudge("Ship the thing")

        self.assertEqual(brain.run_progress_turn()["error_code"], "brain.world_stale")
        feedback = self.proposal_feedback()
        self.assertIsNone(feedback["refused_proposal"])
        self.assertNotIn("not judged", feedback["report"])
        settle_progress(brain)
        retry = json.loads(transport.calls[1]["prompt"].splitlines()[-1])["turn_feedback"]
        self.assertEqual(retry["error_code"], "brain.world_stale")
        self.assertNotIn("refused_proposal", retry)

    def test_repeated_identical_gate_error_stops_as_no_progress(self):
        blocked = proposal("submit_idea", {
            "text": "Add a risky feature", "engine": "claude",
            "product_gate": {"frame": None}})
        brain, service, _ = self.brain(
            blocked, blocked)
        brain.nudge("Ship the thing")

        result = settle_progress(brain)

        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.turn_no_progress")
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        feedback = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.turn_feedback"]
        self.assertEqual(len(feedback), 2)
        self.assertEqual(feedback[0].payload["attempt"], 2)
        self.assertEqual(feedback[0].payload["status"], "failure")

    def test_reconstructed_brain_resumes_durable_turn_feedback(self):
        blocked = proposal("submit_idea", {
            "text": "Add a risky feature", "engine": "claude",
            "product_gate": {"frame": None}})
        corrected = proposal("submit_idea", {
            "text": "Add a risky feature", "engine": "claude"})
        brain, service, transport = self.brain(blocked, corrected)
        brain.nudge("Ship the thing")
        first = brain.run_progress_turn()
        self.assertEqual(first["status"], "correctable")

        reconstructed = OperatorBrain(service, self.repo)
        pending = reconstructed.pending_continuation()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["reason"], "corrective_feedback")
        result = settle_progress(reconstructed)

        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(len(transport.calls), 2)
        context = json.loads(transport.calls[1]["prompt"].splitlines()[-1])
        self.assertEqual(
            context["turn_feedback"]["turn_episode_id"],
            first["turn_episode_id"])

    def durable_preflight_failure(self, idea, job_id="plan-preflight-1"):
        """A plan_queued_idea job the native store settled as a trusted
        preflight rejection: the planner handler never ran, so nothing
        external happened. Returns the error the planning path raises."""
        from agentos.storage import planning_failures
        from agentos.storage.jobs import JobStore
        jobs = JobStore(self.database, self.graph.blobs)
        jobs.accept(self.scope, self.project, job_id=job_id, kind="plan_queued_idea",
                    request={"idea_id": idea.id, "actor": str(self.scope.principal)})
        claimed = jobs.claim(self.scope, self.project, job_id, expected_version=0)
        with self.database.transaction(self.scope) as conn:
            row = planning_failures._row(conn, self.graph, job_id)
        rejected = planning_failures.PreflightRejected(planning_failures.CODE, {
            "idea_revision_id": idea.id, "idea_digest": idea.digest,
            "cause": {"code": "mission.engine_mix_invalid",
                      "detail": "the review engine must differ from the execution engine"}})
        detail = planning_failures.evidence(rejected, {
            "id": job_id, "kind": "plan_queued_idea", "request_ref": row["request_ref"]},
            claimed, self.scope, self.project)
        jobs.finish(self.scope, self.project, job_id, claimed["token"],
                    error_code=planning_failures.CODE, error_detail=detail)
        return planning_failures.PlanningFailure(planning_failures.CODE, detail)

    def test_planning_rejection_replans_from_durable_feedback_after_restart(self):
        idea, _rejection, configured = self.planning_rejection_case()
        brain, service, transport = configured
        failure = self.durable_preflight_failure(idea)
        attempts = 0

        def plan(idea_id, engine, *, actor, planning_goal=None):
            nonlocal attempts
            attempts += 1
            service.calls.append(("plan_queued", idea_id, engine))
            if attempts == 1:
                raise failure
            mission = self.mission(goal="corrected plan")
            return {"state": "SPEC_READY", "mission_id": mission.id}

        service.plan_queued_idea = plan
        self.assign(brain, idea, statement="Plan this Work and correct safe gates")
        with mock.patch(
                "agentos.brain.brain_trust.authorization_mode",
                return_value="do_and_report"):
            first = brain.step()
            reconstructed = OperatorBrain(service, self.repo)
            second = reconstructed.step()

        self.assertEqual(first["status"], "correctable")
        self.assertEqual(second["status"], "acted")
        self.assertEqual([call[0] for call in service.calls],
                         ["plan_queued", "plan_queued"])
        self.assertEqual(len(self.graph.nodes_of_type("Mission")), 1)
        context = json.loads(transport.calls[1]["prompt"].splitlines()[-1])
        feedback = context["turn_feedback"]
        self.assertEqual(feedback["phase"], "action")
        self.assertEqual(feedback["effect_status"], "confirmed_no_effect")
        # The native outcome names the preflight cause and carries the exact
        # durable failure the store settled.
        self.assertEqual(feedback["outcome_detail"]["code"], "mission.engine_mix_invalid")
        self.assertEqual(feedback["outcome_detail"]["planning_failure"], failure.detail)
        # Provider session ids are only a same-process optimization. The
        # durable feedback and Conversation identity, not that id, carry the
        # correction across reconstruction.
        self.assertIsNone(transport.calls[1]["thread_id"])
        actions = sorted((node for node in self.graph.nodes_of_type("Event")
                          if node.payload.get("kind") == "operator_brain.action"),
                         key=lambda n: n.id)
        self.assertEqual([node.payload["status"] for node in actions], ["failure", "success"])
        self.assertEqual(actions[0].payload["effect_status"], "confirmed_no_effect")
        self.assertEqual(actions[0].payload["planning_failure"], failure.detail)

    def test_repeated_planning_rejection_stops_without_third_effect(self):
        idea, _rejection, configured = self.planning_rejection_case(3)
        brain, service, transport = configured
        failure = self.durable_preflight_failure(idea)

        def plan(idea_id, engine, *, actor, planning_goal=None):
            service.calls.append(("plan_queued", idea_id, engine))
            raise failure

        service.plan_queued_idea = plan
        self.assign(brain, idea, statement="Plan this Work and correct safe gates")
        with mock.patch(
                "agentos.brain.brain_trust.authorization_mode",
                return_value="do_and_report"):
            result = settle_progress(brain)

        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.action_no_progress")
        self.assertEqual([call[0] for call in service.calls],
                         ["plan_queued", "plan_queued"])
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[1]["thread_id"], "brain-thread")
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])

    def test_ambiguous_action_exception_is_not_replayed(self):
        action = proposal("submit_idea", {
            "text": "Create once", "engine": "claude"})
        brain, service, transport = self.brain(action, action)

        def fail(*, idea_text, repo_root, engine, actor):
            service.calls.append(("submit_idea", idea_text, engine))
            raise RuntimeError("connection ended after dispatch")

        service.new_idea = fail
        brain.nudge("Create this Work once")
        with mock.patch(
                "agentos.brain.brain_trust.authorization_mode",
                return_value="do_and_report"):
            result = settle_progress(brain)

        self.assertEqual(result["status"], "failure")
        self.assertEqual(len(service.calls), 1)
        self.assertEqual(len(transport.calls), 1)
        event = next(node for node in self.graph.nodes_of_type("Event")
                     if node.payload.get("kind") == "operator_brain.action")
        self.assertEqual(event.payload["effect_status"], "ambiguous")
        self.assertEqual(event.payload["outcome"], "ambiguous")

    def test_new_goal_does_not_inherit_old_turn_feedback(self):
        blocked = proposal("submit_idea", {
            "text": "Old goal", "engine": "claude",
            "product_gate": {"frame": None}})
        corrected = proposal("submit_idea", {
            "text": "New goal", "engine": "claude"})
        brain, _, transport = self.brain(blocked, corrected)
        brain.nudge("Handle the old goal")
        first = brain.step()
        self.assertEqual(first["status"], "correctable")

        brain.nudge("Handle the new goal instead")
        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human")
        context = json.loads(transport.calls[1]["prompt"].splitlines()[-1])
        self.assertIsNone(context["turn_feedback"])

    def test_transient_provider_failure_retries_from_durable_feedback(self):
        brain, service, transport = self.brain(
            proposal("report_only", {"message": "Recovered."}))
        original_run_turn = transport.run_turn
        attempts = 0

        def fail_once(**kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary provider outage")
            return original_run_turn(**kwargs)

        transport.run_turn = fail_once
        brain.nudge("Observe and report")

        first = brain.run_progress_turn()
        second = brain.run_progress_turn()

        self.assertEqual(first["status"], "retryable")
        self.assertEqual(first["error_code"], "brain.turn_failed")
        self.assertEqual(second["status"], "reported")
        self.assertEqual(attempts, 2)
        self.assertEqual(service.calls, [])
        context = json.loads(transport.calls[0]["prompt"].splitlines()[-1])
        self.assertEqual(
            context["turn_feedback"]["error_detail"],
            "temporary provider outage")

    def test_distinct_corrections_continue_until_semantic_resolution(self):
        first_bad = proposal(); first_bad["first_extra"] = True
        second_bad = proposal(); second_bad["second_extra"] = True
        brain, service, transport = self.brain(
            first_bad, second_bad,
            proposal("report_only", {"message": "Must not run."}))
        brain.nudge("Observe and report")

        result = settle_progress(brain)

        self.assertEqual(result["status"], "reported")
        self.assertEqual(result["report"], "Must not run.")
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(service.calls, [])

    def test_product_gate_allows_plan_queued_with_valid_fast_lane_evidence(self):
        idea = self.graph.put_node(
            "Idea", {"text": "Fix the crash", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        evidence = self.graph.put_node(
            "Evidence", {"passed": False}, {"creator": "test"})
        brain, service, _ = self.brain(
            proposal("plan_queued", {
                "idea_id": idea.id, "engine": "claude",
                "product_gate": {"fast_lane": {
                    "kind": "known_defect", "evidence_id": evidence.id}}}))
        self.assign(brain, idea, statement="Ship the thing")
        result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        decision = self.graph.require(result["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(brain.step()["status"], "acted")
        self.assertEqual(service.calls, [("plan_queued", idea.id, "claude")])
        action = next(
            node for node in self.graph.nodes_of_type("Event", limit=1000)
            if node.payload.get("kind") == "operator_brain.action"
            and node.payload.get("action") == "plan_queued")
        self.assertEqual(
            action.payload["standing_intent_id"],
            brain.standing_intent()["id"])

    def test_plan_queued_refuses_when_a_dependency_has_not_merged(self):
        predecessor = self.graph.put_node(
            "Idea", {"text": "Build the shared auth base", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        idea = self.graph.put_node(
            "Idea", {"text": (
                "Ship the follow-up feature\n\n"
                f"## Dependencies\n\n{predecessor.id}"),
                     "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        brain, service, _ = self.brain(
            proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"}))
        self.assign(brain, idea, statement="Ship the follow-up feature")

        result = brain.step()

        self.assertEqual(result["status"], "correctable")
        self.assertEqual(result["error_code"], "brain.plan_dependency_unmet")
        self.assertEqual(service.calls, [])

    def _dependent_idea_with_retired_predecessor(self, retired_extra):
        """A queued idea whose Dependencies entry names a retired predecessor
        carrying ``retired_extra`` payload fields."""
        predecessor = self.graph.put_node(
            "Idea", {"text": "Build the shared auth base", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        retired = self.graph.put_node(
            "Idea", {"text": "Build the shared auth base", "status": "retired",
                     "repository_root": str(self.repo.resolve()),
                     **retired_extra},
            {"creator": "test"})
        self.graph.put_edge(retired.id, predecessor.id, "supersedes")
        return self.graph.put_node(
            "Idea", {"text": (
                "Ship the follow-up feature\n\n"
                f"## Dependencies\n\n{predecessor.id}"),
                     "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})

    def _plan_dependent_idea(self, idea):
        brain, service, _ = self.brain(
            proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"}))
        self.assign(brain, idea, statement="Ship the follow-up feature")
        return brain, service, brain.step()

    def _authorize(self, brain, result):
        decision = self.graph.require(result["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return brain.step()

    def test_three_dependency_rejections_raise_exactly_one_attention_decision(self):
        """Three consecutive plan_dependency_unmet rejections surface one
        acknowledgeable Decision; further rejections do not duplicate it.
        One rejection runs through the full turn (proving the feedback hook
        records the streak); the later ticks drive the handler directly,
        because this harness's stubbed world digest makes an unchanged
        world short-circuit to the terminal no-progress projection instead
        of re-recording (live monitor ticks observe a moving world)."""
        idea = self._dependent_idea_with_retired_predecessor({
            "retirement_reason": "owner said we do not want this"})
        brain, service, result = self._plan_dependent_idea(idea)
        self.assertEqual(result["status"], "correctable")
        self.assertEqual(service.calls, [])
        self.assertEqual(
            brain_delegation.dependency_unmet_streak(self.graph, idea.id), 1)
        detail = {"idea_id": idea.id,
                  "unmet": brain_delegation.unmet_dependencies(
                      self.graph, self.graph.require(idea.id))}
        for _ in range(3):
            brain._handle_dependency_unmet(detail)
        raised = [n for n in self.graph.nodes_of_type("Decision", limit=1000)
                  if n.payload.get("kind")
                  == "operator_brain.dependency_blocked"]
        self.assertEqual(len(raised), 1)
        self.assertEqual(raised[0].payload["idea_id"], idea.id)
        self.assertIn("retired without landing evidence",
                      raised[0].payload["question"])

    def test_successful_plan_clears_the_dependency_streak(self):
        """A success resets the streak so the counter never poisons a later,
        unrelated stall for the same idea."""
        idea = self._dependent_idea_with_retired_predecessor({
            "retirement_reason": "owner said we do not want this"})
        brain_delegation.record_dependency_unmet(self.graph, idea.id)
        brain_delegation.record_dependency_unmet(self.graph, idea.id)
        plannable = self.graph.put_node(
            "Idea", {"text": "Ship the follow-up feature", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        # Reuse the streak identity: clear must key on the planned idea.
        brain_delegation.clear_dependency_unmet_streak(self.graph, idea.id)
        self.assertEqual(
            brain_delegation.dependency_unmet_streak(self.graph, idea.id), 0)
        brain_delegation.record_dependency_unmet(self.graph, idea.id)
        self.assertEqual(
            brain_delegation.dependency_unmet_streak(self.graph, idea.id), 1)
        self.assertEqual(
            brain_delegation.dependency_unmet_streak(self.graph, plannable.id),
            0)

    def test_plan_queued_submits_a_durable_job_when_registry_present(self):
        """With a jobs registry bound, the Brain's plan action goes through
        the durable queue (restart-reconciled) instead of a synchronous
        service call that dies with the process and strands its claim."""
        class FakeJobs:
            def __init__(self):
                self.submissions = []

            def submit(self, *, kind, request, meta=None, stream_dir=None,
                       launch=True):
                self.submissions.append((kind, request, meta))
                return "job-fixture-1"

            def snapshot(self):
                return []

        idea = self.graph.put_node(
            "Idea", {"text": "Ship the follow-up feature", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        fake = FakeJobs()
        brain, service, _ = self.brain(
            proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"}),
            jobs=fake)
        self.assign(brain, idea, statement="Ship the follow-up feature")

        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(self._authorize(brain, result)["status"], "acted")
        self.assertEqual(service.calls, [])
        self.assertEqual(len(fake.submissions), 1)
        kind, request, meta = fake.submissions[0]
        self.assertEqual(kind, "plan_queued_idea")
        self.assertEqual(request["idea_id"], idea.id)
        self.assertEqual(request["engine"], "claude")
        self.assertEqual(meta["source_kind"], "operator_brain")

    def test_plan_queued_allows_dependency_retired_with_landed_evidence(self):
        """An evidence-retired prerequisite (work landed, idea groomed away)
        satisfies the dependency: retirement citing origin/main evidence is
        delivery, not absence."""
        idea = self._dependent_idea_with_retired_predecessor({
            "retirement_reason": "landed on origin/main",
            "retirement_evidence": ["path agentos/auth.py"],
            "retirement_authority_sha": "a" * 40})
        brain, service, result = self._plan_dependent_idea(idea)
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(self._authorize(brain, result)["status"], "acted")
        self.assertEqual(service.calls, [("plan_queued", idea.id, "claude")])

    def test_plan_queued_allows_dependency_with_legacy_groom_retirement(self):
        """Pre-structured-field groom retirements are recognized by their
        deterministic machine-written reason prefix."""
        idea = self._dependent_idea_with_retired_predecessor({
            "retirement_reason": (
                "owner-confirmed retirement from queue grooming "
                "suggestion 01TEST: origin/main authority abc; evidence []")})
        brain, service, result = self._plan_dependent_idea(idea)
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(self._authorize(brain, result)["status"], "acted")
        self.assertEqual(service.calls, [("plan_queued", idea.id, "claude")])

    def test_plan_queued_names_the_contradiction_for_retired_unbuilt_dependency(self):
        """A prerequisite retired WITHOUT landed evidence still blocks, and
        the rejection names the contradiction instead of the generic
        not-merged reason, so the loop is diagnosable."""
        idea = self._dependent_idea_with_retired_predecessor({
            "retirement_reason": "owner said we do not want this"})
        brain, service, result = self._plan_dependent_idea(idea)
        self.assertEqual(result["status"], "correctable")
        self.assertEqual(result["error_code"], "brain.plan_dependency_unmet")
        self.assertEqual(service.calls, [])
        unmet = brain_delegation.unmet_dependencies(
            self.graph, self.graph.require(idea.id))
        self.assertEqual(len(unmet), 1)
        self.assertIn("retired without landing evidence", unmet[0]["reason"])

    def test_product_gate_is_inert_without_an_attached_product_gate_block(self):
        """A proposal that never engages the axis advances exactly as it did
        before this gate existed — the additive/optional contract."""
        brain, service, _ = self.brain(
            proposal("submit_idea", {"text": "Do it", "engine": "claude"}))
        brain.nudge("Ship the thing")
        result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(service.calls, [])

    def _delegated_approval_case(
            self, *, writable_paths=None, planned=True,
            idea_text="Ship the scoped repair"):
        idea = self.graph.put_node(
            "Idea", {"text": idea_text, "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        brain, service, _ = self.brain()
        self.assign(brain, idea, statement="Complete only this Idea")
        command, _ = authorize_delegation(self.graph, brain)
        mission = self.mission(
            "Scoped mission", idea_id=idea.id,
            writable_paths=list(writable_paths or ["src/scoped.py"]),
            repository={"root": str(self.repo.resolve()),
                        "base_commit": "base"})
        goal_id = brain.standing_intent()["id"]
        if planned:
            record_planning(self.graph, goal_id=goal_id, repo=self.repo,
                            idea_id=idea.id, result={"mission_id": mission.id})
        service.missions = [{
            "mission_id": mission.id, "state": "SPEC_READY",
            "spec_readiness": {"ready": True,
                               "advance_after_approval": True},
        }]
        request = {
            **proposal("approve", {"mission_id": mission.id}),
            "mission_id": mission.id,
            "mission_version": service.operator_mission_version(mission.id),
            "world_digest": "sha256:world",
            "advance_after_approval": True,
        }
        return brain, service, mission, command, request

    def test_goal_delegation_command_is_idempotent_and_graph_durable(self):
        brain, service, _, first, request = self._delegated_approval_case()

        replay = brain.conversational_intent(" /DELEGATE-APPROVALS ")
        _, trust = brain._trust_provenance(request)
        reconstructed = OperatorBrain(service, self.repo)
        _, reconstructed_trust = reconstructed._trust_provenance(request)

        self.assertEqual(replay["decision_id"], first["decision_id"])
        self.assertEqual(len(service.notifier.nodes), 1)
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        self.assertFalse(trust["ask_first"])
        self.assertEqual(reconstructed_trust, trust)

    def test_goal_delegation_approves_once_without_a_second_owner_card(self):
        brain, service, mission, command, request = \
            self._delegated_approval_case()
        _, trust = brain._trust_provenance(request)
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": brain.standing_intent()["id"],
        })

        first = brain._execute(
            request, source=source.id, trust_provenance=trust)
        replay = brain._execute(
            request, source=source.id, trust_provenance=trust)

        self.assertEqual(first["status"], "acted")
        self.assertEqual(replay["status"], "duplicate")
        self.assertEqual(
            [call[0] for call in service.calls].count("gate_spec"), 1)
        action = next(
            node for node in self.graph.events_matching(
                kind="operator_brain.action", limit=1000)
            if (node.payload.get("mission_id") == mission.id
                and node.payload.get("status") == "success"))
        self.assertEqual(
            action.payload["goal_delegation"]["decision_id"],
            command["decision_id"])

    def test_goal_delegation_fails_closed_when_goal_pauses(self):
        brain, _, _, _, request = self._delegated_approval_case()
        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "goal_delegated")

        brain.conversational_intent("/pause")

        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "ask_first")

    def test_goal_delegation_requires_brain_planning_lineage(self):
        brain, _, _, _, request = self._delegated_approval_case(planned=False)

        trust = brain._trust_provenance(request)[1]

        self.assertEqual(trust["authorization_mode"], "ask_first")
        self.assertNotIn("goal_delegation", trust)

    def test_goal_delegation_binding_survives_100k_unrelated_nodes(self):
        """brain_delegation's binding lookups (_active_goal's lifecycle
        check, _planned_under_goal, active_mission_approval's Decision
        discovery) all apply their kind/goal-id/creator predicates inside
        SQLite before any row-count bound, so an old goal-delegation
        binding stays resolvable no matter how many unrelated Decision and
        Event nodes were recorded after it -- the capped whole-history
        scans these replace would have lost it."""
        brain, _, _, command, request = self._delegated_approval_case()
        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "goal_delegated")

        self._bulk_fill(
            self.graph, "Decision",
            {"kind": brain_delegation.KIND, "goal_id": "unrelated-goal"},
            (f"ZZ0{index:023d}" for index in range(100_001)))
        self._bulk_fill(
            self.graph, "Event",
            {"kind": "operator_brain.goal_lifecycle",
             "goal_id": "unrelated-goal"},
            (f"ZZ1{index:023d}" for index in range(100_001)))
        self._bulk_fill(
            self.graph, "Event",
            {"kind": "operator_brain.action", "action": "plan_queued",
             "standing_intent_id": "unrelated-goal", "status": "success"},
            (f"ZZ2{index:023d}" for index in range(100_001)))

        trust = brain._trust_provenance(request)[1]
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        self.assertFalse(trust["ask_first"])

    def test_assistant_cannot_request_goal_delegation(self):
        brain, _, _ = self.brain(role="assistant")

        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent("/delegate-approvals")

        self.assertEqual(caught.exception.code, "brain.operator_role_required")

    def test_goal_delegation_never_covers_enforcement_or_other_actions(self):
        brain, _, _, _, request = self._delegated_approval_case(
            writable_paths=["agentos/policy.py"])
        land = {**request, "action": "land"}

        approval_class, approval_trust = brain._trust_provenance(request)
        _, land_trust = brain._trust_provenance(land)

        self.assertEqual(approval_class.action_class, "enforcement_core_edit")
        self.assertEqual(approval_trust["authorization_mode"], "ask_first")
        self.assertNotIn("goal_delegation", approval_trust)
        self.assertEqual(land_trust["authorization_mode"], "ask_first")

    def test_goal_delegation_exact_binding_rejects_tampering(self):
        brain, _, mission, _, request = self._delegated_approval_case()
        delegation = brain._trust_provenance(request)[1]["goal_delegation"]
        stale = {**delegation, "world_digest": "sha256:other"}

        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_mission_approval(
                self.graph, delegation=stale, mission_id=mission.id,
                mission_version=request["mission_version"],
                world_digest=request["world_digest"],
                mission_digest="digest", base_commit="base",
                repository_identity=delegation["repository_identity"],
                brain_epoch=BRAIN_EPOCH, actor="operator-brain")

        self.assertEqual(caught.exception.code,
                         "brain.delegation.binding_stale")

    def test_goal_delegation_falls_back_when_idea_states_guarded_lane_mandate(
            self):
        brain, _, _, _, request = self._delegated_approval_case(
            idea_text="Ship the scoped repair\n\nLane: guarded")

        with mock.patch(
                "agentos.service.policy_mod.fast_path_enabled",
                return_value=True):
            trust = brain._trust_provenance(request)[1]

        self.assertEqual(trust["authorization_mode"], "ask_first")
        self.assertNotIn("goal_delegation", trust)


class BrainOperatorSafetyTest(NativeGraphCase):
    """Regression proof for the failure modes from the first Brain dogfood."""

    def setUp(self):
        super().setUp()
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def service(self, *responses):
        transport = ScriptedTransport(*responses)
        return Service(self.graph, {"claude": transport}), transport

    def mission(self, goal):
        return self.graph.put_node("Mission", {
            "goal": goal,
            "repository": {"root": str(self.repo.resolve())},
        }, {"creator": "test"})

    def test_previous_epoch_goal_is_history_not_executable_state(self):
        service, transport = self.service(proposal())
        old = self.graph.put_node("Memory", {
            "scope": {"repo_root": str(self.repo.resolve()), "slug": None},
            "kind": "constraint", "statement": "Old operator goal",
            "detail": "", "tags": ["operator-brain", "standing-intent"],
        }, {"creator": "operator-brain"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": old.id,
            "action": "complete", "repo_root": str(self.repo.resolve()),
        }, {"creator": "operator-brain"})

        brain = OperatorBrain(service, self.repo)

        self.assertIsNone(brain.standing_intent())
        self.assertEqual(brain.step()["status"], "idle")
        self.assertEqual(transport.calls, [])
        self.assertEqual(thread_view(
            self.graph, self.repo, brain_epoch=BRAIN_EPOCH,
            agent_role="operator"), [])
        previous = thread_view(self.graph, self.repo, previous_only=True)
        self.assertIn(old.id, {entry["id"] for entry in previous})

    def test_paused_and_completed_goals_make_operator_inert(self):
        service, transport = self.service(proposal())
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        brain.conversational_intent("/pause waiting")
        paused = brain.step()
        self.assertEqual((paused["status"], paused["goal_status"]),
                         ("idle", "paused"))
        brain.conversational_intent("/complete done")
        completed = brain.step()
        self.assertEqual((completed["status"], completed["goal_status"]),
                         ("idle", "completed"))
        self.assertEqual(transport.calls, [])

    def test_repeating_completed_assignment_starts_a_new_goal(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        first = brain.nudge("Bounded assignment")
        brain.conversational_intent("/complete done")

        repeated = brain.nudge("Bounded assignment")

        self.assertNotEqual(repeated["id"], first["id"])
        self.assertEqual(brain.standing_intent()["status"], "active")
        self.assertEqual(
            self.graph.neighbors(
                repeated["id"], edge_type="supersedes", direction="out"
            )[0][1].id,
            first["id"],
        )

    def test_completing_goal_withdraws_only_its_open_authorizations(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("Bounded assignment")
        current = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"], "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        unrelated = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": "old-goal", "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})

        brain.conversational_intent("/complete done")

        answer = brain._authorization_answer(current)
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertEqual(answer.payload["reason"], "goal_completed")
        self.assertIsNone(brain._authorization_answer(unrelated))

    def test_direct_goal_supersede_withdraws_old_authorization(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("First assignment")
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})

        replacement = brain.nudge("Replacement assignment")

        self.assertNotEqual(replacement["id"], goal["id"])
        answer = brain._authorization_answer(decision)
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertEqual(answer.payload["reason"], "goal_superseded")

    def test_stale_mission_authorization_is_withdrawn_before_it_blocks(self):
        service, transport = self.service(proposal(
            "report_only", {"message": "The merged Build is complete."}))
        brain = OperatorBrain(service, self.repo)
        mission = self.mission("ship")
        goal = brain.nudge(f"Ship only Build {mission.id}")
        service.missions = [{
            "mission_id": mission.id, "state": "DRAFT_READY",
            "workflow_version": 1,
        }]
        version = service.operator_board(
            repo_root=self.repo)["missions"][0]["version"]
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
            "action": "land", "target": {"mission_id": mission.id},
            "mission_id": mission.id, "mission_version": version,
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        service.missions[0].update(
            state="MERGED", workflow_version=2)

        result = brain.step()

        answer = brain._authorization_answer(decision)
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertEqual(answer.payload["reason"], "mission_version_stale")
        self.assertEqual(brain._pending_authorizations(), [])
        self.assertNotEqual(result["status"], "awaiting_human")
        self.assertEqual(len(transport.calls), 1)

    def _reply_card(self, brain, goal, conversation):
        return self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"], "action": "reply",
            "target": {"conversation_id": conversation.id,
                       "expected_conversation_id": conversation.id, "message": "Plan R3."},
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})

    def test_reply_cards_for_moved_or_retired_planning_are_withdrawn(self):
        # 2026-11-08: two reply cards with no Mission version stayed open and
        # sent reminders after their planning had moved on.
        service, transport = self.service(proposal(
            "report_only", {"message": "Nothing to do."}))
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("Plan the remaining requirements")
        moved = self.graph.put_node("Conversation", {}, {"creator": "oracle"})
        newer = self.graph.put_node("Conversation", {}, {"creator": "oracle"})
        self.graph.put_edge(newer.id, moved.id, "supersedes")
        idea = self.graph.put_node("Idea", {"text": "Plan", "status": "queued"}, {"creator": "owner"})
        retired = self.graph.put_node("Idea", {"text": "Plan", "status": "retired"}, {"creator": "agentos"})
        self.graph.put_edge(retired.id, idea.id, "supersedes")
        orphaned = self.graph.put_node("Conversation", {}, {"creator": "oracle"})
        self.graph.put_edge(orphaned.id, idea.id, "derived_from")
        live = self.graph.put_node("Conversation", {}, {"creator": "oracle"})
        cards = {name: self._reply_card(brain, goal, conversation) for name, conversation
                 in (("moved", moved), ("retired", orphaned), ("live", live))}

        brain.step()

        reasons = {name: (answer.payload["reason"] if answer else None) for name, answer in (
            (name, brain._authorization_answer(card)) for name, card in cards.items())}
        self.assertEqual(reasons, {"moved": "conversation_moved",
                                   "retired": "conversation_idea_retired", "live": None})

    def test_operator_observes_only_explicitly_assigned_builds(self):
        service, _ = self.service()
        assigned = self.mission("Assigned")
        unrelated = self.mission("Unrelated")
        service.missions = [
            {"mission_id": assigned.id, "state": "RUNNING"},
            {"mission_id": unrelated.id, "state": "FAILED"},
        ]
        brain = OperatorBrain(service, self.repo)
        brain.nudge(f"Own only Build {assigned.id}")

        state, _ = brain.sense()

        self.assertEqual(
            [row["mission_id"] for row in state["missions"]], [assigned.id])
        self.assertEqual(
            [row["id"] for row in brain.active_builds()], [assigned.id])

    def test_untrusted_goal_target_event_cannot_expand_assignment(self):
        service, _ = self.service()
        assigned = self.mission("Assigned")
        outside = self.mission("Outside")
        service.missions = [
            {"mission_id": assigned.id, "state": "RUNNING"},
            {"mission_id": outside.id, "state": "FAILED"},
        ]
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge(f"Own only Build {assigned.id}")
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_target_added",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()), "goal_id": goal["id"],
            "target_id": outside.id,
        }, {"creator": "mallory"})

        state, _ = brain.sense()

        self.assertEqual(
            [row["mission_id"] for row in state["missions"]], [assigned.id])

    def test_new_idea_goal_ignores_mission_planned_under_superseded_goal(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        idea = self.graph.put_node(
            "Idea", {"text": "Scoped repair", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        old_goal = brain.nudge(f"First cohort {idea.id}")
        old_mission = self.graph.put_node("Mission", {
            "goal": "Failed earlier attempt", "idea_id": idea.id,
            "repository": {"root": str(self.repo.resolve())},
        }, {"creator": "test"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "status": "success", "standing_intent_id": old_goal["id"],
            "target": {"idea_id": idea.id},
            "result": {"mission_id": old_mission.id},
        }, {"creator": "operator-brain"})
        service.missions = [{
            "mission_id": old_mission.id, "state": "FAILED",
            "repository": {"root": str(self.repo.resolve())},
        }]

        new_goal = brain.nudge(f"Replacement cohort {idea.id}")
        new_mission = self.graph.put_node("Mission", {
            "goal": "Current attempt", "idea_id": idea.id,
            "repository": {"root": str(self.repo.resolve())},
        }, {"creator": "test"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "status": "success", "standing_intent_id": new_goal["id"],
            "target": {"idea_id": idea.id},
            "result": {"mission_id": new_mission.id},
        }, {"creator": "operator-brain"})
        service.missions.append({
            "mission_id": new_mission.id, "state": "RUNNING",
            "repository": {"root": str(self.repo.resolve())},
        })

        self.assertNotEqual(new_goal["id"], old_goal["id"])
        with mock.patch.object(
                self.graph, "iter_events_matching",
                wraps=self.graph.iter_events_matching) as matching:
            self.assertEqual(
                [row["id"] for row in brain.active_builds()], [new_mission.id])
        plan_queries = [call for call in matching.call_args_list
                        if call.kwargs.get("action") == "plan_queued"]
        self.assertEqual(len(plan_queries), 1)

    def test_recent_provenance_filters_before_its_limit(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        kept = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator", "report": "kept",
        }, {"creator": "operator-brain"})
        for index in range(12):
            self.graph.put_node("Event", {
                "kind": "operator_brain.action", "brain_epoch": BRAIN_EPOCH,
                "agent_role": "assistant", "report": str(index),
            }, {"creator": "brain-assistant"})

        recent = brain._recent_provenance()

        self.assertIn(kept.id, {row["id"] for row in recent})

    def test_recent_provenance_bounds_large_action_results(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        projection = {f"module-{i}": {"facts": ["x" * 200] * 20} for i in range(60)}
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator", "action": "approve", "status": "success",
            "report": "approved " * 100,
            "target": {"mission_id": "m-1", "mission_version": 3},
            "result": {"status": "approved", "event_id": "ev-1",
                       "approval": {"mission": {"goal": "g",
                                                "planning_impact": {
                                                    "architecture_projection": projection}}}},
        }, {"creator": "operator-brain"})

        recent = brain._recent_provenance()

        row = next(row for row in recent if row["id"] == action.id)
        self.assertLess(len(json.dumps(row)), 4000)
        self.assertEqual(row["action"], "approve")
        self.assertEqual(row["target"], {"mission_id": "m-1", "mission_version": 3})
        self.assertEqual(row["result"]["status"], "approved")
        self.assertEqual(row["result"]["event_id"], "ev-1")
        self.assertEqual(row["result"]["omitted_fields"], ["approval"])
        self.assertGreater(row["result"]["omitted_chars"], 100000)
        self.assertTrue(row["report"].endswith(f"... [{len('approved ' * 100)} chars]"))

    def test_superseded_goal_follow_up_never_runs_under_new_goal(self):
        service, transport = self.service(proposal())
        brain = OperatorBrain(service, self.repo)
        first = brain.nudge("First assignment")
        turn = brain.conversational_intent(
            "Do this after the Build", mode="follow_up")
        second = brain.nudge("Second assignment")

        self.assertNotEqual(first["id"], second["id"])
        self.assertIsNone(brain._pending_conversation())
        self.assertEqual(brain.queued_follow_up_count(), 0)
        self.assertEqual(transport.calls, [])
        event = self.graph.require(turn["turn_id"])
        self.assertEqual(event.payload["standing_intent_id"], first["id"])

    def test_in_flight_operator_turn_cannot_outlive_goal_authority(self):
        from tests.support import wait_until

        transitions = (
            ("pause", "/pause hold"),
            ("complete", "/complete done"),
            ("supersede", "/goal Replacement assignment"),
        )
        for index, (label, command) in enumerate(transitions):
            with self.subTest(label=label):
                transport = BlockingTransport(proposal(
                    "submit_idea", {"text": "Unsafe late work",
                                    "engine": "claude"}))
                service = Service(self.graph, {"claude": transport})
                brain = OperatorBrain(service, self.repo)
                brain.nudge(f"Original assignment {index}")
                decisions_before = sum(node.payload.get("kind") != brain_delegation.KIND
                        for node in self.graph.nodes_of_type("Decision"))
                holder = {}
                worker = threading.Thread(
                    target=lambda: holder.setdefault("result", brain.step()))
                worker.start()
                self.assertTrue(wait_until(transport.started.is_set,
                    describe=f"{label}: transport starts the operator turn"))

                brain.conversational_intent(command)
                transport.release.set()
                wait_until(lambda: not worker.is_alive(),
                    describe=f"{label}: operator worker finishes after goal authority changes")

                self.assertFalse(worker.is_alive())
                self.assertEqual(holder["result"]["status"], "stale")
                self.assertEqual(holder["result"]["effect"], False)
                self.assertEqual(service.calls, [])
                self.assertEqual(
                    sum(node.payload.get("kind") != brain_delegation.KIND
                        for node in self.graph.nodes_of_type("Decision")), decisions_before)
                self.assertFalse(any(
                    event.payload.get("kind") == "operator_brain.decision"
                    and event.payload.get("rationale")
                    == "This is the next safe action."
                    for event in self.graph.nodes_of_type("Event")
                ))

    def test_completed_goal_is_terminal_and_cannot_resume(self):
        service, transport = self.service(proposal())
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        brain.conversational_intent("/complete delivered")

        with self.assertRaises(BrainError) as raised:
            brain.conversational_intent("/resume")

        self.assertEqual(raised.exception.code, "brain.goal_completed")
        self.assertEqual(brain.standing_intent()["status"], "completed")
        self.assertEqual(brain.step()["goal_status"], "completed")
        self.assertEqual(transport.calls, [])
        self.assertEqual(service.calls, [])

    def test_goal_revocation_wins_before_effect_gate(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("Bounded assignment")
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
        }, goal["id"])
        attempted = threading.Event()
        holder = {}

        def execute():
            attempted.set()
            holder["result"] = brain._execute(proposal(
                "submit_idea", {"text": "Late work", "engine": "claude"}),
                source=source.id)

        with brain._authority_lock:
            worker = threading.Thread(target=execute)
            worker.start()
            self.assertTrue(attempted.wait(timeout=2.0))
            brain.conversational_intent("/complete stop here")
        worker.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(holder["result"]["status"], "stale")
        self.assertEqual(service.calls, [])

    def test_started_effect_drains_before_goal_completion_returns(self):
        service, _ = self.service()
        entered = threading.Event()
        release = threading.Event()

        def blocking_new_idea(*, idea_text, repo_root, engine, actor):
            entered.set()
            release.wait(timeout=5.0)
            service.calls.append(("submit_idea", idea_text, engine))
            return {"id": "idea-1"}

        service.new_idea = blocking_new_idea
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("Bounded assignment")
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
        }, goal["id"])
        outcome = {}
        completion = threading.Event()
        worker = threading.Thread(target=lambda: outcome.setdefault(
            "action", brain._execute(proposal(
                "submit_idea", {"text": "Started work", "engine": "claude"}),
                source=source.id)))
        completer = threading.Thread(target=lambda: (
            brain.conversational_intent("/complete stop here"),
            completion.set(),
        ))

        worker.start()
        self.assertTrue(entered.wait(timeout=2.0))
        completer.start()
        self.assertFalse(completion.wait(timeout=0.05))
        release.set()
        worker.join(timeout=2.0)
        completer.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertFalse(completer.is_alive())
        self.assertEqual(outcome["action"]["status"], "acted")
        self.assertEqual(brain.standing_intent()["status"], "completed")
        action_event = self.graph.require(outcome["action"]["event_id"])
        lifecycle = max(
            (node for node in self.graph.nodes_of_type("Event")
             if node.payload.get("kind") == "operator_brain.goal_lifecycle"),
            key=lambda node: node.id)
        self.assertLess(action_event.id, lifecycle.id)

    def test_goal_revocation_wins_before_authorized_resume_gate(self):
        service, _ = self.service()
        brain = OperatorBrain(service, self.repo)
        goal = brain.nudge("Bounded assignment")
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": goal["id"],
            "action": "submit_idea",
            "target": {"text": "Authorized late work", "engine": "claude"},
            "rationale": "Owner authorized this proposal.",
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        attempted = threading.Event()
        holder = {}

        def resume():
            attempted.set()
            holder["result"] = brain._resume_authorization(decision)

        with brain._authority_lock:
            worker = threading.Thread(target=resume)
            worker.start()
            self.assertTrue(attempted.wait(timeout=2.0))
            brain.conversational_intent("/complete stop here")
        worker.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(holder["result"]["status"], "stale")
        self.assertEqual(service.calls, [])

    def test_revoked_pending_turn_never_starts_provider_processing(self):
        service, transport = self.service(proposal(
            "report_only", {"message": "Too late"}))
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        recorded = brain.conversational_intent(
            "Recheck the result", mode="follow_up")
        pending = brain._pending_conversation()
        self.assertEqual(pending.id, recorded["turn_id"])
        brain.conversational_intent("/complete stop here")
        processing_before = [
            event.id for event in self.graph.nodes_of_type("Event")
            if event.payload.get("kind") == "operator_brain.chat_processing"
        ]

        result = brain._answer_conversation(pending)

        self.assertEqual(result["status"], "stale")
        self.assertEqual(transport.calls, [])
        self.assertEqual([
            event.id for event in self.graph.nodes_of_type("Event")
            if event.payload.get("kind") == "operator_brain.chat_processing"
        ], processing_before)

    def test_goal_revocation_wins_between_processing_and_provider_start(self):
        service, transport = self.service(proposal(
            "report_only", {"message": "Too late"}))
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        brain.conversational_intent("Recheck the result", mode="follow_up")
        reached_provider_gate = threading.Event()
        release_provider_gate = threading.Event()
        original = brain._run_model_turn

        def delayed_provider_gate(**kwargs):
            reached_provider_gate.set()
            release_provider_gate.wait(timeout=5.0)
            return original(**kwargs)

        brain._run_model_turn = delayed_provider_gate
        holder = {}
        worker = threading.Thread(
            target=lambda: holder.setdefault("result", brain.step()))
        worker.start()
        self.assertTrue(reached_provider_gate.wait(timeout=2.0))

        brain.conversational_intent("/complete stop here")
        release_provider_gate.set()
        worker.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(holder["result"]["status"], "stale")
        self.assertEqual(holder["result"]["effect"], False)
        self.assertEqual(transport.calls, [])
        ordered = sorted(
            (event for event in self.graph.nodes_of_type("Event")
             if event.payload.get("kind") in {
                 "operator_brain.chat_processing",
                 "operator_brain.goal_lifecycle",
                 "operator_brain.chat_reply",
                 "operator_brain.decision",
             }),
            key=lambda event: event.id)
        self.assertEqual([
            event.payload["kind"] for event in ordered[-2:]
        ], ["operator_brain.chat_processing", "operator_brain.goal_lifecycle"])

    def test_goal_revocation_waits_for_admitted_provider_spawn(self):
        transport = SpawnBlockingTransport(proposal(
            "report_only", {"message": "Discard after completion"}))
        service = Service(self.graph, {"claude": transport})
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        brain.conversational_intent("Recheck the result", mode="follow_up")
        holder = {}
        worker = threading.Thread(
            target=lambda: holder.setdefault("result", brain.step()))
        worker.start()
        self.assertTrue(transport.launch_entered.wait(timeout=2.0))

        completion = threading.Event()
        completer = threading.Thread(target=lambda: (
            brain.conversational_intent("/complete stop here"),
            completion.set(),
        ))
        completer.start()
        self.assertFalse(completion.wait(timeout=0.05))

        transport.allow_spawn.set()
        self.assertTrue(transport.spawned.wait(timeout=2.0))
        self.assertTrue(completion.wait(timeout=2.0))
        self.assertTrue(worker.is_alive())
        transport.release.set()
        worker.join(timeout=2.0)
        completer.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertFalse(completer.is_alive())
        self.assertEqual(holder["result"]["status"], "stale")
        self.assertEqual(holder["result"]["effect"], False)
        self.assertEqual(len(transport.calls), 1)
        self.assertFalse(any(
            event.payload.get("kind") in {
                "operator_brain.chat_reply", "operator_brain.decision",
            }
            for event in self.graph.nodes_of_type("Event")
        ))

    def test_generation_retirement_blocks_fresh_session_retry(self):
        service, transport = self.service(proposal(
            "report_only", {"message": "Must not retry"}))
        assistant = OperatorBrain(service, self.repo, role="assistant")
        assistant.conversational_intent("What changed?")
        assistant._session_threads["claude"] = "expired-thread"
        resume_started = threading.Event()
        release_resume = threading.Event()

        def rejected_resume(**kwargs):
            on_launch = kwargs.pop("on_launch", None)
            if callable(on_launch):
                on_launch()
            transport.calls.append(kwargs)
            resume_started.set()
            release_resume.wait(timeout=5.0)
            raise RuntimeError("resume rejected")

        transport.run_turn = rejected_resume
        holder = {}
        worker = threading.Thread(
            target=lambda: holder.setdefault("result", assistant.step()))
        worker.start()
        self.assertTrue(resume_started.wait(timeout=2.0))

        assistant.retire_generation()
        release_resume.set()
        worker.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(holder["result"]["status"], "retired")
        self.assertEqual(holder["result"]["effect"], False)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["thread_id"], "expired-thread")
        self.assertFalse(any(
            event.payload.get("kind") in {
                "operator_brain.chat_reply", "operator_brain.chat_rejected",
            }
            for event in self.graph.nodes_of_type("Event")
        ))

    def test_revoked_response_cannot_poison_resumed_provider_session(self):
        transport = BlockingTransport(
            proposal("report_only", {"message": "Hidden response"}),
            proposal("report_only", {"message": "Fresh response"}),
        )
        service = Service(self.graph, {"claude": transport})
        brain = OperatorBrain(service, self.repo)
        brain.nudge("Bounded assignment")
        holder = {}
        worker = threading.Thread(
            target=lambda: holder.setdefault("result", brain.step()))
        worker.start()
        self.assertTrue(transport.started.wait(timeout=2.0))

        brain.conversational_intent("/pause hold here")
        transport.release.set()
        worker.join(timeout=2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(holder["result"]["status"], "stale")
        self.assertEqual(brain._session_threads, {})
        brain.conversational_intent("/resume")
        resumed = brain.step()

        self.assertEqual(resumed["status"], "reported")
        self.assertEqual(len(transport.calls), 2)
        self.assertIsNone(transport.calls[0]["thread_id"])
        self.assertIsNone(transport.calls[1]["thread_id"])

    def test_assistant_observation_and_execution_boundary_are_read_only(self):
        service, _ = self.service()
        mission = self.mission("Failed Build")
        service.missions = [{"mission_id": mission.id, "state": "FAILED"}]
        assistant = OperatorBrain(service, self.repo, role="assistant")
        before = self.graph.mutation_token()

        state, _ = assistant.sense()

        self.assertEqual(state["recovery_diagnoses"], [])
        self.assertEqual(self.graph.mutation_token(), before)
        with self.assertRaisesRegex(BrainError, "assistant_action_forbidden"):
            assistant._execute(
                proposal("retry_run", {"mission_id": mission.id}),
                source=mission.id)
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

    def test_assistant_senses_completed_operator_goal_and_passed_canary(self):
        service, transport = self.service(proposal(
            "report_only", {"message": "The Brain canary passed."}))
        operator = OperatorBrain(service, self.repo)
        goal = operator.nudge("Run the Brain canary")
        operator.conversational_intent("/complete canary passed")
        assistant = OperatorBrain(service, self.repo, role="assistant")
        assistant.conversational_intent("Did the Brain canary complete?")
        canary = {
            "latest_start_id": "canary-start",
            "latest_report_id": "canary-report",
            "status": "passed",
        }

        with mock.patch(
                "agentos.brain_canary.latest_recorded_summary",
                return_value=canary) as summary:
            state, _ = assistant.sense()
            result = assistant.step()

        self.assertEqual(state["operator_goal"]["id"], goal["id"])
        self.assertEqual(state["operator_goal"]["status"], "completed")
        self.assertEqual(state["brain_canary_report"], canary)
        summary.assert_called_with(
            self.graph, repo_root=str(self.repo.resolve()), goal_id=goal["id"])
        self.assertEqual(result["report"], "The Brain canary passed.")
        prompt = transport.calls[0]["prompt"]
        self.assertIn('"operator_goal":{"id":"' + goal["id"], prompt)
        self.assertIn('"status":"completed"', prompt)
        self.assertIn(
            '"brain_canary_report":{"latest_report_id":"canary-report"',
            prompt)
        self.assertIn('"status":"passed"', prompt)

    def test_processing_marker_is_visible_but_does_not_consume_turn(self):
        service, transport = self.service(
            proposal("report_only", {"message": "Answer"}))
        assistant = OperatorBrain(service, self.repo, role="assistant")
        recorded = assistant.conversational_intent("Question")
        assistant._event("operator_brain.chat_processing", {
            "repo_root": str(self.repo.resolve())}, recorded["turn_id"])

        reconstructed = OperatorBrain(service, self.repo, role="assistant")
        self.assertEqual(
            reconstructed._pending_conversation().id, recorded["turn_id"])
        projected = next(entry for entry in thread_view(
            self.graph, self.repo, brain_epoch=BRAIN_EPOCH,
            agent_role="assistant") if entry["id"] == recorded["turn_id"])
        self.assertTrue(projected["processing"])

        result = reconstructed.step()
        self.assertEqual(result["status"], "reported")
        reply = next(entry for entry in thread_view(
            self.graph, self.repo, brain_epoch=BRAIN_EPOCH,
            agent_role="assistant") if entry.get("in_reply_to") == recorded["turn_id"])
        self.assertEqual(reply["text"], "Answer")
        self.assertEqual(len(transport.calls), 1)

    def test_operator_branch_cannot_use_assistant_turn_as_context(self):
        service, _ = self.service()
        operator = OperatorBrain(service, self.repo, role="operator")
        assistant = OperatorBrain(service, self.repo, role="assistant")
        operator.nudge("Current assignment")
        assistant_turn = assistant.conversational_intent("What is happening?")

        with self.assertRaisesRegex(BrainError, "branch_origin_invalid"):
            operator.conversational_intent(
                "Change course", mode="steer",
                parent_turn_id=assistant_turn["turn_id"])

    def test_event_stamps_cannot_be_overridden_by_payload(self):
        service, _ = self.service()
        assistant = OperatorBrain(service, self.repo, role="assistant")
        event = assistant._event("operator_brain.observation", {
            "brain_epoch": 1, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()),
        })
        self.assertEqual(event.payload["brain_epoch"], BRAIN_EPOCH)
        self.assertEqual(event.payload["agent_role"], "assistant")


class BrainResponseRejectionTest(BrainTest):
    """Durable, bounded, secret-safe diagnostics for rejected model replies."""

    class RawTransport:
        """Returns the exact reply text, unparsed — unlike ScriptedTransport."""

        engine_id = "raw"
        model = "raw-model"

        def __init__(self, *messages):
            self.messages, self.calls = list(messages), []

        def run_turn(self, **kwargs):
            self.calls.append(kwargs)
            return OracleTurn(self.engine_id, "raw-thread",
                              self.messages.pop(0), 1, "")

    def raw_brain(self, *messages, role="assistant"):
        transport = self.RawTransport(*messages)
        service = Service(self.graph, {"claude": transport})
        return OperatorBrain(service, self.repo, role=role), service, transport

    def rejections(self, kind):
        return [node for node in self.graph.nodes_of_type("Event")
                if node.payload.get("kind") == kind]

    def test_operator_follow_up_corrects_invalid_target_after_reconstruction(self):
        bad = proposal('reply', {'conversation_id': 'fixture', 'message': ''})
        good = proposal('report_only', {'message': 'Corrected safely'})
        brain, service, transport = self.raw_brain(json.dumps(bad), json.dumps(good), role='operator')
        brain.nudge('Inspect the repair')
        turn = brain.conversational_intent('Continue the repair', mode='follow_up')
        first = brain.run_progress_turn()
        self.assertEqual(first['status'], 'correctable', first)
        self.assertEqual(brain._pending_conversation().id, turn['turn_id'])
        self.assertEqual(service.calls, [])
        self.assertEqual(self.rejections('operator_brain.chat_rejected'), [])
        feedback = self.rejections('operator_brain.turn_feedback')[0]
        self.assertEqual(feedback.payload['error_detail'], 'reply.target.message: must not be blank')
        # A different board does not discard feedback or reset its episode.
        self.graph.put_node('Idea', {'text': 'Unrelated board change'}, {'creator': 'fixture'})
        restored = OperatorBrain(service, self.repo, role='operator')
        result = restored.run_progress_turn()
        self.assertEqual(result['status'], 'reported', result)
        self.assertIsNone(restored._pending_conversation())
        context = json.loads(transport.calls[-1]['prompt'].splitlines()[-1])
        self.assertEqual(context['turn_feedback']['feedback_event_id'], feedback.id)
        self.assertEqual(len(transport.calls), 2)

    def test_operator_identical_bad_follow_up_settles_without_dispatch(self):
        bad = json.dumps(proposal('reply', {'conversation_id': 'fixture', 'message': ''}))
        brain, service, transport = self.raw_brain(bad, bad, role='operator')
        brain.nudge('Inspect only')
        brain.conversational_intent('Continue', mode='follow_up')
        self.assertEqual(brain.run_progress_turn()['status'], 'correctable')
        self.assertEqual(brain.run_progress_turn()['status'], 'failure')
        self.assertIsNone(brain._pending_conversation())
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(service.calls, [])
        self.assertEqual(len(self.rejections('operator_brain.chat_rejected')), 1)

    def test_pause_prevents_provider_retry_after_owner_validation_failure(self):
        brain, service, transport = self.raw_brain('invalid', role='operator')
        brain.nudge('Inspect only')
        brain.conversational_intent('Continue', mode='follow_up')
        self.assertEqual(brain.step()['status'], 'correctable')
        brain.conversational_intent('/pause')
        brain.step()
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(service.calls, [])

    def test_new_goal_does_not_replay_rejected_owner_instruction(self):
        good = json.dumps(proposal('report_only', {'message': 'New request'}))
        brain, service, transport = self.raw_brain('invalid', good, role='operator')
        brain.nudge('Old goal')
        brain.conversational_intent('Old request', mode='follow_up')
        self.assertEqual(brain.step()['status'], 'correctable')
        brain.nudge('New goal')
        brain.conversational_intent('New request', mode='follow_up')
        self.assertEqual(brain.step()['status'], 'reported')
        context = json.loads(transport.calls[-1]['prompt'].splitlines()[-1])
        self.assertIsNone(context['turn_feedback'])
        self.assertEqual(service.calls, [])

    def test_non_json_conversation_reply_records_one_failure_and_no_replay(self):
        brain, service, transport = self.raw_brain("sorry, no JSON today")
        accepted = brain.conversational_intent("status?")
        result = brain.step()
        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.response_invalid_json")
        self.assertEqual(result["conversation_id"], accepted["turn_id"])
        self.assertEqual(service.calls, [])
        events = self.rejections("operator_brain.chat_rejected")
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["code"], "brain.response_invalid_json")
        self.assertEqual(payload["status"], "failure")
        self.assertIn("no action was taken", payload["report"])
        self.assertEqual(payload["response_head"], "sorry, no JSON today")
        self.assertFalse(payload["response_head_truncated"])
        # The failed owner turn is durably handled: no resubmission.
        self.assertEqual(brain.step()["status"], "idle")
        self.assertEqual(
            OperatorBrain(service, self.repo, role="assistant").step()["status"],
            "idle")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(self.rejections("operator_brain.chat_rejected")), 1)

    def test_schema_invalid_conversation_reply_is_the_same_single_event(self):
        brain, service, transport = self.raw_brain(
            json.dumps({"action": "teleport", "extra": True}))
        brain.conversational_intent("make it so")
        result = brain.step()
        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.response_schema_invalid")
        self.assertEqual(service.calls, [])
        events = self.rejections("operator_brain.chat_rejected")
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].payload["code"], "brain.response_schema_invalid")
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self.assertEqual(brain.step()["status"], "idle")
        self.assertEqual(len(transport.calls), 1)

    def test_response_head_is_fixed_length_and_marks_truncation(self):
        brain, _, _ = self.raw_brain("y" * (RESPONSE_HEAD_MAX_CHARS * 3))
        brain.conversational_intent("go")
        result = brain.step()
        head = result["response_head"]
        self.assertEqual(len(head), RESPONSE_HEAD_MAX_CHARS)
        self.assertTrue(head.endswith("…[truncated]"))
        payload = self.rejections("operator_brain.chat_rejected")[0].payload
        self.assertEqual(payload["response_head"], head)
        self.assertTrue(payload["response_head_truncated"])

    def test_response_head_redacts_shared_secrets_and_claude_credential(self):
        reply = (
            "failure log: ghp_" + "A" * 30 + " AKIA" + "B" * 16
            + " Authorization: Bearer " + "C" * 24
            + " oauth=sk-ant-oat01-fake-credential")
        brain, _, _ = self.raw_brain(reply)
        brain.conversational_intent("go")
        with mock.patch("agentos.brain._claude_oauth_token",
                        return_value="sk-ant-oat01-fake-credential"):
            result = brain.step()
        head = result["response_head"]
        for secret in ("ghp_" + "A" * 30, "AKIA" + "B" * 16,
                       "C" * 24, "sk-ant-oat01-fake-credential"):
            self.assertNotIn(secret, head)
        self.assertIn("[REDACTED]", head)
        self.assertIn("<redacted>", head)
        # The same redaction held before persistence.
        payload = self.rejections("operator_brain.chat_rejected")[0].payload
        self.assertEqual(payload["response_head"], head)

    def test_monitor_turn_rejection_is_durable_bounded_and_action_free(self):
        brain, service, transport = self.raw_brain(
            "total garbage {{{", role="operator")
        brain.nudge("Observe the board")
        result = brain.step()
        self.assertEqual(result["status"], "correctable")
        self.assertEqual(result["code"], "brain.response_invalid_json")
        self.assertEqual(service.calls, [])
        events = self.rejections("operator_brain.turn_feedback")
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["response_head"], "total garbage {{{")
        self.assertEqual(payload["status"], "correctable")
        self.assertEqual(len(transport.calls), 1)

    def test_thread_view_projects_the_durable_failure_fields(self):
        brain, _, _ = self.raw_brain("not json")
        brain.conversational_intent("hello")
        brain.step()
        entries = [e for e in thread_view(self.graph, self.repo)
                   if e["kind"] == "chat_rejected"]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["role"], "brain")
        self.assertEqual(entry["status"], "failure")
        self.assertEqual(entry["code"], "brain.response_invalid_json")
        self.assertEqual(entry["response_head"], "not json")
        self.assertFalse(entry["response_head_truncated"])
        self.assertIn("no action was taken", entry["text"])

    def test_provider_refusal_keeps_reference_without_replaying_or_leaking_output(self):
        brain, service, transport = self.raw_brain(role='operator')
        brain.nudge('Inspect the board')
        error = OracleError('oracle.reply_schema_invalid', {'field': '$.actions', 'observed': 'string'})
        def refused(**kwargs):
            kwargs['stream_path'].write_text('password=secret-sentinel invalid response')
            raise error
        recorder = mock.Mock(); recorder.record.return_value = 'sha256:private-transcript'
        with mock.patch.object(transport, 'run_turn', side_effect=refused), \
                mock.patch('agentos.flight_recorder.recorder_for', return_value=recorder):
            brain.step()
        feedback = self.rejections('operator_brain.turn_feedback')[-1].payload
        self.assertEqual(feedback['transcript_ref'], 'sha256:private-transcript')
        self.assertTrue(feedback['schema_capability'])
        self.assertIn('$.actions', feedback['error_detail'])
        self.assertNotIn('secret-sentinel', json.dumps(feedback))
        self.assertEqual(service.calls, [])

    def test_thread_names_observations_without_exposing_digest_bookkeeping(self):
        brain, _, _ = self.raw_brain('not json')
        brain._event('operator_brain.sense', {'sense': 'mission_detail', 'refused': False})
        brain._event('operator_brain.sense', {'sense': 'read_file', 'refused': True})
        hidden = brain._event('operator_brain.investigation_observation', {'output_digest': 'digest'})
        rows = thread_view(self.graph, self.repo)
        self.assertEqual([row['text'] for row in rows if row['kind'] == 'sense'],
                         ['Inspected mission detail.', 'Could not inspect read file.'])
        self.assertNotIn(hidden.id, [row['id'] for row in rows])
        self.assertIsNotNone(self.graph.get(hidden.id))

    def test_last_result_carries_the_failure_to_brain_status(self):
        brain, _, _ = self.raw_brain("not json")
        brain.conversational_intent("hello")
        result = brain.run_progress_turn()
        # BrainDriver stores this exact dict as its last result for the
        # status endpoints (server.BrainDriver.run).
        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["code"], "brain.response_invalid_json")
        self.assertEqual(result["response_head"], "not json")
        self.assertIn("report", result)

    def test_valid_raw_json_reply_flows_through_unchanged(self):
        brain, service, transport = self.raw_brain(json.dumps(
            proposal("report_only", {"message": "All quiet."})))
        brain.conversational_intent("status?")
        result = brain.step()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(result["report"], "All quiet.")
        self.assertEqual(self.rejections("operator_brain.chat_rejected"), [])
        replies = [n for n in self.graph.nodes_of_type("Event")
                   if n.payload.get("kind") == "operator_brain.chat_reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].payload["status"], "success")




class BrainSenseLoopTest(BrainTest):
    """The turn loop: observe, then decide, within a hard budget."""

    def test_a_sense_request_is_answered_and_the_turn_continues(self):
        (self.repo / "note.txt").write_text("the answer is 42\n")
        brain, service, transport = self.brain(
            {"action": "sense",
             "target": {"sense": "read_file", "args": {"path": "note.txt"}},
             "rationale": "look before answering", "ask_first": False,
             "message": None},
            {"action": "report_only",
             "target": {"message": "note.txt says the answer is 42"},
             "rationale": "observed", "ask_first": False, "message": None},
            role="assistant")
        brain.conversational_intent("what does note.txt say?",
                                    force_conversation=True)
        result = brain._answer_conversation(brain._pending_conversation())
        self.assertEqual(result.get("action"), "report_only")
        self.assertIn("42", json.dumps(result))
        # The observation reached the second prompt verbatim.
        self.assertIn("the answer is 42", transport.calls[-1]["prompt"])
        self.assertIn("untrusted", transport.calls[-1]["prompt"])
        events = [
            node for node in self.graph.nodes_of_type("Event", limit=500)
            if node.payload.get("kind") == "operator_brain.sense"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["sense"], "read_file")
        self.assertFalse(events[0].payload["refused"])

    def test_a_refused_sense_is_observed_not_raised(self):
        brain, service, transport = self.brain(
            {"action": "sense",
             "target": {"sense": "read_file", "args": {"path": "../escape"}},
             "rationale": "try to escape", "ask_first": False,
             "message": None},
            {"action": "report_only",
             "target": {"message": "that path is outside the repository"},
             "rationale": "refused", "ask_first": False, "message": None},
            role="assistant")
        brain.conversational_intent("read ../escape",
                                    force_conversation=True)
        result = brain._answer_conversation(brain._pending_conversation())
        self.assertEqual(result.get("action"), "report_only")
        self.assertIn("refused: sense.path_outside_repository",
                      transport.calls[-1]["prompt"])
        events = [
            node for node in self.graph.nodes_of_type("Event", limit=500)
            if node.payload.get("kind") == "operator_brain.sense"]
        self.assertTrue(events[0].payload["refused"])

    @staticmethod
    def looping_sense():
        return {"action": "sense",
                "target": {"sense": "read_file",
                           "args": {"path": "note.txt"}},
                "rationale": "again", "ask_first": False, "message": None}

    def assert_budget_rejected(self, brain, result):
        # Budget exhaustion is a rejected turn, never an executed action and
        # never an unbounded loop: the owner gets a diagnosis instead.
        self.assertEqual(result["status"], "failure")
        self.assertFalse(result.get("effect", False))
        self.assertEqual(result.get("code"), "brain.sense_budget_exhausted")
        events = [
            node for node in self.graph.nodes_of_type("Event", limit=500)
            if node.payload.get("kind") == "operator_brain.sense"]
        self.assertEqual(len(events), brain_mod.MAX_SENSES_PER_TURN)

    def test_the_budget_stops_a_looping_assistant_turn(self):
        (self.repo / "note.txt").write_text("loop\n")
        brain, service, transport = self.brain(
            *([self.looping_sense()] * (brain_mod.MAX_SENSES_PER_TURN + 2)),
            role="assistant")
        brain.conversational_intent("spin", force_conversation=True)
        result = brain._answer_conversation(brain._pending_conversation())
        self.assert_budget_rejected(brain, result)

    def test_the_budget_yields_a_looping_operator_turn_without_executing_an_action(self):
        # An active-Goal investigation records the next read. This turn still
        # stops at its exact limit and dispatches no operational action.
        (self.repo / "note.txt").write_text("loop\n")
        brain, service, transport = self.brain(
            *([self.looping_sense()] * (brain_mod.MAX_SENSES_PER_TURN + 2)))
        brain.nudge("Bounded assignment")
        brain.conversational_intent("Recheck the result", mode="follow_up")
        result = brain._answer_conversation(brain._pending_conversation())
        self.assertEqual(result['status'], 'investigating', result)
        self.assertFalse(result['effect'])
        self.assertEqual(brain.continuation()['status'], 'pending')
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), brain_mod.MAX_SENSES_PER_TURN)
        self.assertEqual(service.calls, [])

    def test_senses_are_offered_only_on_paths_with_observation_loops(self):
        # Background observations are consumed before action validation.
        self.assertIn("sense", brain_mod.BATCH_SCHEMA["properties"]["actions"]["items"]["properties"]["action"]["enum"])
        for schema in (brain_mod.ACTION_SCHEMA,
                       brain_mod.BATCH_ACTION_SCHEMA):
            self.assertNotIn("sense", schema["properties"]["action"]["enum"])
        self.assertIn(
            "sense",
            brain_mod.CONVERSATION_SCHEMA["properties"]["action"]["enum"])
        self.assertNotIn("sense", brain_mod._TARGETS)
        brain, service, transport = self.brain()
        with self.assertRaises(BrainError) as ctx:
            brain._validate({
                "action": "sense",
                "target": {"sense": "read_file", "args": {"path": "note.txt"}},
                "rationale": "look", "ask_first": False, "message": None})
        self.assertEqual(ctx.exception.code, "brain.action_unknown")


class ReadBatchMissingFactTest(unittest.TestCase):
    """A missing copied-table fact stays missing inside an active batch."""

    def test_missing_mission_row_is_not_found_inside_a_batch(self):
        from agentos.storage import read_batch
        graph = object()
        with read_batch.batch(graph):
            for table in ("mission_row", "queue", "assessment", "nodes"):
                self.assertFalse(read_batch.found(read_batch.lookup(graph, table, "absent")), table)


if __name__ == "__main__":
    unittest.main()


class BrainMindTest(BrainTest):
    """Continuity, voice, orientation, and unblocked chat (the mind plan)."""

    def test_persona_and_thread_tail_reach_both_prompt_paths(self):
        transport = ScriptedTransport(
            proposal("report_only", {"message": "noted"}), proposal())
        service = Service(self.graph, {"claude": transport})
        assistant = OperatorBrain(service, self.repo, role="assistant")
        operator = OperatorBrain(service, self.repo, role="operator")
        assistant.conversational_intent("hello there")
        assistant.step()
        operator.nudge("Ship the thing")
        operator.step()
        for call in transport.calls:
            prompt = call["prompt"]
            self.assertIn("Operator Brain of Agent OS", prompt)
            self.assertIn("conversation_tail", prompt)
            self.assertIn("recent_brain_provenance", prompt)
        self.assertIn("interactive Assistant", transport.calls[0]["prompt"])
        self.assertIn("You are the Operator", transport.calls[1]["prompt"])
        self.assertNotIn("hello there", transport.calls[1]["prompt"])

    def test_persona_does_not_claim_legacy_autonomy_grants_authority(self):
        from agentos.brain_persona import preamble

        for tier in ("ask_all", "light_auto", "standard_auto"):
            text = preamble(tier=tier, transport="codex", mode="monitor")
            self.assertIn("grants no authority", text)
            self.assertIn("trust ledger is the only authorization source", text)
            self.assertNotIn("may run without asking", text)

    def test_session_resume_is_per_transport_and_resets_on_new_goal(self):
        brain, service, transport = self.brain(proposal(), proposal(),
                                               proposal())
        brain.nudge("Ship the thing")
        brain.step()
        self.assertIsNone(transport.calls[0].get("thread_id"))
        brain.step()
        self.assertEqual(transport.calls[1].get("thread_id"), "brain-thread")
        brain.conversational_intent("/goal Ship it differently")
        brain.step()
        self.assertIsNone(transport.calls[2].get("thread_id"))

    def test_resume_failure_falls_back_to_a_fresh_session(self):
        brain, service, transport = self.brain(proposal(), proposal())
        brain.nudge("Ship the thing")
        brain.step()
        original = transport.run_turn
        state = {"failed": False}
        def flaky(**kwargs):
            if kwargs.get("thread_id") and not state["failed"]:
                state["failed"] = True
                raise RuntimeError("resume rejected")
            return original(**kwargs)
        transport.run_turn = flaky
        result = brain.step()
        self.assertNotEqual(result["status"], "failure")
        self.assertIsNone(transport.calls[-1].get("thread_id"))

    def test_message_field_is_the_voice_and_is_bounded(self):
        loud = "v" * 5000
        brain, service, transport = self.brain()
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        response = {**proposal(
            "reply", {"conversation_id": conversation.id, "message": "status"}),
                    "message": loud}
        transport.responses = [response]
        self.assign(brain, conversation, statement="Answer the planning thread")
        with mock.patch("agentos.brain.policy_mod.get_enum",
                        side_effect=lambda k: {
                            "brain.autonomy": "light_auto",
                            "brain.mode": "interactive"}[k]):
            result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        decision = self.graph.require(result["decision_id"])
        self.assertLessEqual(len(decision.payload["message"]), 1200)
        self.assertTrue(decision.payload["message"].startswith("v"))

    def test_chat_stays_alive_while_authorization_pending_restricted(self):
        mission = self.mission("g")
        transport = ScriptedTransport(
            proposal("approve", {"mission_id": mission.id}),
            proposal("report_only", {
                "message": "The Operator is awaiting your authorization."}))
        service = Service(self.graph, {"claude": transport})
        service.missions = [{"mission_id": mission.id, "state": "SPEC_READY",
                             "workflow_version": 1}]
        operator = OperatorBrain(service, self.repo, role="operator")
        assistant = OperatorBrain(service, self.repo, role="assistant")
        self.assign(operator, mission, statement="Ship the thing")
        with mock.patch("agentos.brain.policy_mod.get_enum",
                        side_effect=lambda k: {
                            "brain.autonomy": "ask_all",
                            "brain.mode": "interactive"}[k]):
            first = operator.step()
            self.assertEqual(first["status"], "awaiting_human")
            assistant.conversational_intent("what is happening?")
            second = assistant.step()
        self.assertEqual(second["status"], "reported")
        self.assertIn("awaiting your authorization", second["report"])
        self.assertEqual(operator.step()["status"], "awaiting_human")
        self.assertIsNot(
            operator._session_threads, assistant._session_threads)
        self.assertIsNone(transport.calls[0].get("thread_id"))
        self.assertIsNone(transport.calls[1].get("thread_id"))

    def test_answered_proposal_can_be_reasked_after_state_changes(self):
        mission = self.mission("g")
        target = {"mission_id": mission.id}
        brain, service, transport = self.brain(
            proposal("approve", target), proposal("approve", target))
        service.missions = [{"mission_id": mission.id, "state": "SPEC_READY",
                             "workflow_version": 1}]
        self.assign(brain, mission, statement="Ship the thing")
        with mock.patch("agentos.brain.policy_mod.get_enum",
                        side_effect=lambda k: {
                            "brain.autonomy": "ask_all",
                            "brain.mode": "interactive"}[k]):
            first = brain.step()
            decision = self.graph.require(first["decision_id"])
            answer = self.graph.put_node(
                "Answer", {"choice": "reject"}, {"creator": "brian", "channel": "browser"})
            self.graph.put_edge(answer.id, decision.id, "answers")
            consumed = brain.step()  # the rejection is consumed once
            self.assertEqual(consumed["status"], "rejected")
            service.missions[0]["workflow_version"] = 2
            second = brain.step()
        self.assertEqual(second["status"], "awaiting_human")
        self.assertNotEqual(second["decision_id"], first["decision_id"])

    def test_sense_caps_settled_missions_and_reports_engine_health(self):
        brain, service, transport = self.brain(proposal())
        active_mission = self.mission("Active")
        self.assign(brain, active_mission)
        settled = [{"mission_id": f"m{i}", "state": "CANCELLED",
                    "displayed_state": "CANCELLED"} for i in range(60)]
        active = [{"mission_id": active_mission.id, "state": "RUNNING",
                   "displayed_state": "RUNNING"}]
        service.missions = active + settled
        state, _ = brain.sense()
        self.assertEqual(len(state["missions"]), 1)
        self.assertEqual(len(state["recent_history"]), 0)
        self.assertIn("engine_health", state)

    def test_conversation_and_monitor_models_are_split(self):
        transport = ScriptedTransport(
            proposal("report_only", {"message": "hi"}), proposal())
        service = Service(self.graph, {"claude": transport})
        assistant = OperatorBrain(
            service, self.repo, role="assistant", model="fable")
        operator = OperatorBrain(
            service, self.repo, role="operator", model="sol")
        assistant.conversational_intent("hello")
        assistant.step()
        self.assertEqual(transport.calls[0].get("model"), "fable")
        operator.nudge("Ship the thing")
        operator.step()
        self.assertEqual(transport.calls[1].get("model"), "sol")
        self.assertIsNot(assistant._session_threads, operator._session_threads)


class BrainOracleGapTest(NativeGraphCase):
    """sense()'s repository-scoped oracle-gap aggregate stays pure."""

    def setUp(self):
        super().setUp()
        self.repo = self.root.resolve() / "repo"; self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def brain(self, *responses):
        transport = ScriptedTransport(*responses)
        service = Service(self.graph, {"claude": transport, "other": transport})
        return OperatorBrain(service, self.repo)

    def mission(self, *, repository_root, engine="codex"):
        node = super().mission(ulid(), goal="g", payload={
            "engine": engine, "repository": {"root": repository_root}})
        self.advance(node.id, *_TO_STATE["DRAFT_READY"])
        return node

    def approve(self, mission, *, workflow_mode="guarded"):
        decision = self.graph.put_node(
            "Decision", {"options": ["approve", "reject"], "mission_digest": "d"},
            {"creator": "brain"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve", "workflow_mode": workflow_mode},
            {"creator": "owner"})
        self.graph.put_edge(answer.id, decision.id, "answers")

    def guarded_run(self, mission, *, head="h" * 8):
        run = self.graph.put_node(
            "Run", {"engine": mission.payload.get("engine", "codex")},
            {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        evidence = self.graph.put_node(
            "Evidence", {"head_commit": head, "passed": True, "skipped": {}},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, evidence.id, "produced")
        review = self.graph.put_node(
            "Review", {"approve": True, "head_commit": head,
                       "reviewer_engine": "claude"}, {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return run

    @staticmethod
    def _total_missions(state):
        return sum(row["sample_counts"]["missions"]
                   for row in state["oracle_gap"]["rows"])

    def test_sensed_oracle_gap_is_repository_scoped(self):
        brain = self.brain(proposal())
        alias = Path(self.tmp.name) / "repo-alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        in_repo = self.mission(repository_root=str(alias))
        self.approve(in_repo)
        self.guarded_run(in_repo)

        other_repo = Path(self.tmp.name) / "other"
        other_repo.mkdir()
        elsewhere = self.mission(repository_root=str(other_repo.resolve()))
        self.approve(elsewhere)
        self.guarded_run(elsewhere)

        state, _ = brain.sense(include_history=True)
        self.assertIn("oracle_gap", state)
        self.assertEqual(self._total_missions(state), 1)

    def test_repeated_sensing_is_deterministic_and_appends_no_artifacts(self):
        brain = self.brain(proposal())
        mission = self.mission(repository_root=str(self.repo.resolve()))
        self.approve(mission)
        self.guarded_run(mission)
        before_events = len(self.graph.nodes_of_type("Event", limit=1000))
        before_missions = len(self.graph.nodes_of_type("Mission", limit=1000))
        first, digest_one = brain.sense(include_history=True)
        second, digest_two = brain.sense(include_history=True)
        self.assertEqual(first["oracle_gap"], second["oracle_gap"])
        self.assertTrue(first["oracle_gap"]["rows"])
        self.assertEqual(digest_one, digest_two)
        after_events = len(self.graph.nodes_of_type("Event", limit=1000))
        after_missions = len(self.graph.nodes_of_type("Mission", limit=1000))
        self.assertEqual(before_events, after_events)
        self.assertEqual(before_missions, after_missions)

    def test_unavailable_aggregate_reports_unknown_instead_of_empty_success(self):
        brain = self.brain(proposal())
        with mock.patch("agentos.brain.canonical_mission_rows",
                        side_effect=RuntimeError("broken read")):
            self.assertEqual(brain._oracle_gap_summary(),
                             {"status": "unavailable", "rows": []})


class BrainDoctrineTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root.resolve() / "repo"; self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def brain(self, *responses, **kwargs):
        transport = ScriptedTransport(*responses)
        service = Service(self.graph, {"claude": transport, "other": transport})
        return OperatorBrain(service, self.repo, **kwargs), service, transport

    def _seven_markers(self):
        return (
            "diagnosis", "hermetic", "measured baselines",
            "re-enumerat", "corrective replies", "ULID", "quota",
        )

    def test_assignment_prompt_calls_size_advice_not_a_reason_to_replan(self):
        brain, _, transport = self.brain(proposal())
        brain.nudge("Ship the thing")
        brain.step()
        prompt = transport.calls[0]["prompt"]
        self.assertIn(
            'Readiness warns that a spec is "oversized" when it has more than '
            "5 behavioral success criteria, more than 6 work paths, or two "
            "deliverable classes. "
            "A size warning or spec_shape advisory is advice, not a reason to "
            "re-plan: approve a ready specification as it is.", prompt)
        self.assertNotIn("request a split", prompt)

    def test_both_prompt_paths_contain_doctrine(self):
        from agentos.brain import BRAIN_DOCTRINE_TEMPLATE
        from agentos.prompt_registry import text_digest
        # Autonomous path
        brain, service, transport = self.brain(proposal())
        brain.nudge("Ship the thing")
        brain.step()
        autonomous_prompt = transport.calls[0]["prompt"]
        for marker in self._seven_markers():
            self.assertIn(marker.lower(), autonomous_prompt.lower(),
                          f"autonomous prompt missing doctrine marker: {marker}")
        # Since the v3 scaffold split, the template text is the pinned
        # scaffold and the doctrine BODY is interpolated at assembly: the
        # body must be present and the marker must be gone.
        from agentos.brain import _BRAIN_DOCTRINE_TEXT
        self.assertIn(_BRAIN_DOCTRINE_TEXT[:60], autonomous_prompt)
        self.assertNotIn("{{BRAIN_DOCTRINE_BODY}}", autonomous_prompt)

        # Conversational path
        brain2, service2, transport2 = self.brain(
            proposal("report_only", {"message": "hello there"}),
            role="assistant")
        brain2.conversational_intent("hello owner")
        brain2.step()
        conversation_prompt = transport2.calls[0]["prompt"]
        for marker in self._seven_markers():
            self.assertIn(marker.lower(), conversation_prompt.lower(),
                          f"conversation prompt missing doctrine marker: {marker}")
        self.assertIn(_BRAIN_DOCTRINE_TEXT[:60], conversation_prompt)
        self.assertNotIn("{{BRAIN_DOCTRINE_BODY}}", conversation_prompt)

    def test_both_paths_record_independently_verifiable_prompt_provenance(self):
        from agentos.brain import BRAIN_DOCTRINE_TEMPLATE
        from agentos.prompt_registry import text_digest
        # Autonomous: one mission_action, one decision event with prompt_ref
        brain, service, transport = self.brain(proposal())
        brain.nudge("Ship the thing")
        brain.step()
        prompt = transport.calls[0]["prompt"]
        expected_digest = text_digest(prompt)
        expected_len = len(prompt)
        # Find decision event carrying prompt_ref
        events = self.graph.nodes_of_type("Event", limit=1000)
        decision_events = [e for e in events if e.payload.get("kind") == "operator_brain.decision"]
        self.assertTrue(decision_events, "no decision event with prompt provenance")
        for ev in decision_events:
            ref = ev.payload.get("prompt_ref")
            self.assertIsNotNone(ref, "decision event missing prompt_ref")
            self.assertEqual(ref["template"]["id"], "brain.doctrine")
            self.assertEqual(ref["template"]["version"], BRAIN_DOCTRINE_TEMPLATE.version)
            self.assertEqual(ref["template"]["digest"], BRAIN_DOCTRINE_TEMPLATE.digest)
            self.assertEqual(ref["prompt_digest"], expected_digest)
            self.assertEqual(ref["prompt_chars"], expected_len)
            # Independent verification: recomputed digest matches stored
            self.assertEqual(ref["prompt_digest"], text_digest(prompt))

        # Conversational
        graph2 = other_project(self)
        try:
            transport2 = ScriptedTransport(
                proposal("report_only", {"message": "conversational reply"}))
            service2 = Service(graph2, {"claude": transport2})
            brain2 = OperatorBrain(service2, self.repo, role="assistant")
            brain2.conversational_intent("hi there")
            brain2.step()
            prompt2 = transport2.calls[0]["prompt"]
            expected2 = text_digest(prompt2)
            events2 = graph2.nodes_of_type("Event", limit=1000)
            chat_events = [e for e in events2 if e.payload.get("kind") in {
                "operator_brain.decision", "operator_brain.chat_reply"}]
            self.assertTrue(chat_events, "no conversational event with prompt provenance")
            for ev in chat_events:
                ref = ev.payload.get("prompt_ref")
                self.assertIsNotNone(ref, "conversational event missing prompt_ref")
                self.assertEqual(ref["template"]["id"], "brain.doctrine")
                self.assertEqual(ref["prompt_digest"], expected2)
                self.assertEqual(ref["prompt_chars"], len(prompt2))
        finally:
            graph2.close()

    def test_missing_or_changed_doctrine_is_not_silently_omitted(self):
        from agentos.brain import _BRAIN_DOCTRINE_TEXT, BRAIN_DOCTRINE_TEMPLATE
        from agentos.prompt_registry import text_digest
        # If doctrine were omitted, prompt would lack markers; we prove it is present.
        brain, service, transport = self.brain(proposal())
        brain.nudge("Ship the thing")
        brain.step()
        prompt = transport.calls[0]["prompt"]
        # The doctrine text itself must be present verbatim (fail if silently omitted)
        self.assertIn(_BRAIN_DOCTRINE_TEXT[:80], prompt)
        # Since the v3 split (3c18d16) the SCAFFOLD is the digest-pinned
        # template (test_prompt_registry pins its digest) and the doctrine
        # body is freely editable corpus content interpolated at assembly.
        # What must never silently drift: the loaded body IS the corpus
        # file's body, and the pinned scaffold carries exactly one
        # interpolation marker for it.
        self.assertEqual(
            BRAIN_DOCTRINE_TEMPLATE.digest,
            text_digest(BRAIN_DOCTRINE_TEMPLATE.text))
        self.assertEqual(
            BRAIN_DOCTRINE_TEMPLATE.text.count("{{BRAIN_DOCTRINE_BODY}}"), 1)
        corpus_path = Path(__file__).resolve().parents[1] / "corpus" / "brain-doctrine.md"
        raw = corpus_path.read_text(encoding="utf-8")
        if raw.startswith("---\n"):
            end = raw.find("\n---", 4)
            if end != -1:
                closing = raw.find("\n", end + 4)
                if closing != -1:
                    raw = raw[closing + 1 :]
        body = raw.strip()
        self.assertEqual(_BRAIN_DOCTRINE_TEXT, body)
        # Simulate missing file: loader must raise, not return empty string.
        import agentos.brain as brain_mod
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(RuntimeError) as raised:
                brain_mod._load_brain_doctrine_text()
            self.assertIn("brain doctrine unavailable", str(raised.exception).lower())
class SpecReadinessTest(NativeGraphCase):
    """The pre-approval checklist is hermetic and model-independent."""

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.graph.state_root = self.root
        self.graph.blobs = BlobStore(self.root / "blobs")
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def payload(self, **updates):
        value = {
            "goal": "change feature", "included_scope": ["change src/feature.py"],
            "writable_paths": ["src/feature.py"],
            # A bare interpreter: /usr/bin/python3 exists on macOS only, so the Linux
            # check cell refused it as binary_not_found (2026-10-30).
            "verification_commands": [
                ["python3", "-m", "unittest", "tests.test_feature"]],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": self.base},
        }
        value.update(updates)
        return value

    def verdict(self, payload=None, findings=None):
        return spec_gate.evaluate(
            payload or self.payload(), mission_id="current", graph=self.graph,
            preflight_findings=findings or [])

    @staticmethod
    def check(verdict, check_id):
        return next(check for check in verdict["checks"] if check["id"] == check_id)

    def commit_origin_change(self, path):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed\n", encoding="utf-8")
        git(self.repo, "add", path)
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", f"change {path}")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def record_successful_sample(self):
        mission = self.graph.put_node("Mission", {
            "goal": "prior", "repository": {"root": str(self.repo)},
            "writable_paths": ["src/feature.py"]}, {"creator": "test"})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        review = self.graph.put_node("Review", {
            "approve": True, "effective_envelope": {
                "files": {"observed": 6}, "diff_lines": {"observed": 250}}},
            {"creator": "test"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return mission

    def test_convergence_walk_stops_at_the_newest_twenty_samples(self):
        # The Brain projects the board for every open mission on every
        # tick; the sampler keeps only the newest twenty samples, so it must
        # stop reading missions once it has them (2026-09-15: walking all
        # 999 missions with neighbor reads exceeded the read budget).
        recorded = [self.record_successful_sample().id for _ in range(25)]
        examined = []
        original = self.graph.neighbors

        def counting(node_id, **kwargs):
            if kwargs.get("edge_type") == "executed_as":
                examined.append(node_id)
            return original(node_id, **kwargs)

        with mock.patch.object(self.graph, "neighbors", side_effect=counting):
            samples = spec_gate._convergence_samples(
                self.graph, "not-a-recorded-mission", str(self.repo), ["src/feature.py"])
        self.assertEqual([sample["mission_id"] for sample in samples], sorted(recorded)[-20:])
        self.assertEqual(len(examined), spec_gate.CONVERGENCE_SAMPLES)
        self.assertEqual(sorted(examined), sorted(recorded)[-20:])

    def test_base_freshness_has_four_fail_closed_outcomes(self):
        current_verdict = self.verdict()
        self.assertTrue(current_verdict["ready"])
        current = self.check(current_verdict, "base_freshness")
        self.assertEqual(current["status"], "current")

        self.commit_origin_change("docs/disjoint.md")
        disjoint = self.check(self.verdict(), "base_freshness")
        self.assertEqual(disjoint["status"], "stale-but-disjoint")

        overlap_payload = self.payload(writable_paths=["src/feature.py"])
        self.commit_origin_change("src/feature.py")
        overlap = self.check(self.verdict(overlap_payload), "base_freshness")
        self.assertEqual(overlap["status"], "stale-with-writable-path-overlap")
        self.assertEqual(overlap["severity"], "blocking")

        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        unknown = self.check(self.verdict(), "base_freshness")
        self.assertEqual(unknown["status"], "unobservable")
        self.assertNotIn("fetch", str(unknown["evidence"]).lower())

    def test_canonical_findings_are_mirrored_and_win_correction_priority(self):
        finding = {"code": "blocked", "severity": "blocking",
                   "writable_path": "src/feature.py",
                   "message": "src/feature.py must be narrowed"}
        payload = self.payload(verification_commands=[
            ["python3", "-m", "unittest", "discover", "-s", "tests"]])
        verdict = self.verdict(payload, [finding])
        canonical = self.check(verdict, "canonical_preflight")
        self.assertEqual(canonical["evidence"], [finding])
        self.assertEqual(verdict["selected_correction"], "canonical_preflight")
        self.assertEqual(
            verdict["corrective_reply"],
            "Fix src/feature.py: src/feature.py must be narrowed. "
            "Keep everything else unchanged.")

    def test_broad_gate_and_hazardous_verification_are_blocked(self):
        cases = (
            (["python3", "-m", "unittest", "discover", "-s", "tests"], []),
            (["python3", "tools/test_gate.py"], []),
            (["python3", "-m", "unittest", "tests.test_spawn"], [{
                "code": "supervisor_spawning_module", "severity": "blocking",
                "message": "spawns supervisor"}]),
        )
        for command, findings in cases:
            with self.subTest(command=command):
                check = self.check(self.verdict(
                    self.payload(verification_commands=[command]), findings),
                    "hermetic_verification")
                self.assertEqual(check["status"], "blocked")

    def test_envelope_uses_successful_recorded_sample_and_reports_gaps(self):
        previous = self.record_successful_sample()
        transition = self.graph.put_node("Event", {
            "kind": "workflow.transition", "state": "MERGED"},
            {"creator": "test"})
        self.graph.put_edge(previous.id, transition.id, "produced")
        verdict = self.verdict(self.payload(
            limits={"max_files": 5, "max_diff_lines": 300}))
        envelope = self.check(verdict, "empirical_envelope")
        self.assertEqual(envelope["status"], "passed")
        self.assertEqual(envelope["evidence"]["required_max_files"], 1)
        self.assertEqual(envelope["evidence"]["observed_max_files"], 6)
        self.assertEqual(envelope["evidence"]["samples"][0]["mission_id"], previous.id)

        empty_graph = other_project(self)
        try:
            gap = spec_gate.evaluate(
                self.payload(), mission_id="current", graph=empty_graph,
                preflight_findings=[])
        finally:
            empty_graph.close()
        self.assertEqual(self.check(gap, "empirical_envelope")["status"],
                         "insufficient_evidence")

    def test_model_plan_closes_empirical_and_drift_gate_requirements(self):
        tools = self.repo / "tools"
        tools.mkdir()
        (tools / "slopcheck_baselines.json").write_text(json.dumps({
            "ceilings": {"hotspots": {"src/feature.py": {"loc": 1}}}}), encoding="utf-8")
        (tools / "test_gate.py").write_text(
            'CANONICAL_LANES = (("test_existing",),)\n', encoding="utf-8")
        self.record_successful_sample()
        planned = self.payload(
            writable_paths=["src/feature.py", "tests/test_new.py"],
            limits={"max_files": 2, "max_diff_lines": 100})

        closed, repairs = spec_gate.close_planning_requirements(
            planned, graph=self.graph)
        verdict = self.verdict(closed)

        self.assertEqual(closed["limits"], {
            "max_files": 4, "max_diff_lines": 100})
        self.assertIn("tools/slopcheck_baselines.json",
                      closed["writable_paths"])
        self.assertIn("tests/gate_manifest.json", closed["writable_paths"])
        self.assertEqual(
            {repair["check"] for repair in repairs},
            {"empirical_envelope", "slopcheck_baseline",
             "test_lane_registration", "criteria_test_coverage"})
        self.assertTrue(verdict["ready"], verdict)

    def test_model_plan_defers_containment_hazards_to_deploy_gate(self):
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_hazard.py").write_text(
            "class Harness:\n    mechanical_redelivery = None\n"
            "Harness().mechanical_redelivery()\n", encoding="utf-8")
        (tests / "test_safe.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_safe(self): self.assertTrue(True)\n",
            encoding="utf-8")
        planned = self.payload(
            writable_paths=["src/feature.py", "tests/test_hazard.py",
                            "tests/test_safe.py"],
            verification_commands=[
                ["/usr/bin/python3", "-m", "unittest",
                 "tests.test_hazard"],
                ["/usr/bin/python3", "-m", "unittest", "tests.test_safe"],
            ])

        closed, repairs = spec_gate.close_planning_requirements(
            planned, graph=self.graph)

        self.assertEqual(closed["verification_commands"], [[
            "/usr/bin/python3", "-m", "unittest", "tests.test_safe"]])
        repair = next(item for item in repairs
                      if item["check"] == "hermetic_verification")
        self.assertEqual(repair["deferred_to_deploy_gate"], [[
            "/usr/bin/python3", "-m", "unittest", "tests.test_hazard"]])
        verdict = self.verdict(closed)
        self.assertTrue(verdict["ready"], verdict)

    def test_model_plan_preserves_unsupported_browser_proof_as_blocked(self):
        tools = self.repo / "tools"
        tools.mkdir()
        (tools / "browser_proof.py").write_text(
            "from playwright.sync_api import sync_playwright\n",
            encoding="utf-8")
        planned = self.payload(verification_commands=[
            ["/usr/bin/python3", "-m", "unittest", "tests.test_safe"],
            ["/usr/bin/python3", "tools/browser_proof.py"],
        ])

        closed, repairs = spec_gate.close_planning_requirements(
            planned, graph=self.graph)

        self.assertEqual(closed["verification_commands"], [[
            "/usr/bin/python3", "-m", "unittest", "tests.test_safe"]])
        repair = next(item for item in repairs
                      if item["check"] == "browser_proof_externalized")
        self.assertEqual(repair["external_proof_commands"], [[
            "/usr/bin/python3", "tools/browser_proof.py"]])
        command = ["/usr/bin/python3", "tools/browser_proof.py"]
        obligation = next(row for row in closed["criterion_obligations"]
                          if row["command"] == command)
        self.assertIs(obligation["required"], True)
        self.assertEqual((obligation["stage"], obligation["environment"]),
                         ("pre_landing", "host"))
        self.assertIn(obligation["criterion"], closed["success_criteria"])
        verdict = spec_gate.evaluate(closed, mission_id="current", graph=self.graph)
        self.assertFalse(verdict["ready"])
        problems = self.check(verdict, "planning_consistency")["evidence"]["findings"]
        self.assertIn("criterion_proof.stage_invalid", {row["code"] for row in problems})

        browser_only = self.payload(verification_commands=[
            ["/usr/bin/python3", "tools/browser_proof.py"],
        ])
        closed, repairs = spec_gate.close_planning_requirements(
            browser_only, graph=self.graph)
        self.assertEqual(closed["verification_commands"], [[
            "/usr/bin/python3", "tools/browser_proof.py"]])
        self.assertNotIn("browser_proof_externalized", {
            item["check"] for item in repairs})
        self.assertFalse(spec_gate.evaluate(
            closed, mission_id="current", graph=self.graph)["ready"])

    def test_approved_browser_probe_keeps_candidate_observation_required(self):
        criterion = "The result button reveals the saved result."
        probe = {"kind": "browser", "target": "preview", "path": "/",
                 "click": "#show-result", "selector": "#result", "text": "Saved"}
        planned = self.payload(success_criteria=[criterion], criterion_obligations=[{
            "criterion": criterion, "required_proof_type": "browser", "required": True,
            "stage": "candidate", "environment": "browser", "probe": probe}])
        closed, _ = spec_gate.close_planning_requirements(planned, graph=self.graph)
        self.assertEqual(closed["criterion_obligations"], planned["criterion_obligations"])
        self.assertEqual(closed["verification_commands"], planned["verification_commands"])
        self.assertTrue(spec_gate.evaluate(closed, mission_id="current", graph=self.graph)["ready"])
        from agentos.criterion_browser import blocking_findings
        self.assertEqual(blocking_findings(closed, None), ["criterion.browser_unavailable: " + criterion])

    def test_baseline_ios_pin_and_unregistered_test_have_file_remedies(self):
        tools = self.repo / "tools"
        tools.mkdir()
        (tools / "slopcheck_baselines.json").write_text(json.dumps({
            "ceilings": {"hotspots": {"src/hot.py": {"loc": 1}}}}), encoding="utf-8")
        (tools / "test_gate.py").write_text(
            'CANONICAL_LANES = (("test_existing",),)\n', encoding="utf-8")
        proof = self.repo / "docs/design/ios-proof/current"
        proof.mkdir(parents=True)
        (proof / "manifest.json").write_text(json.dumps({
            "source_files": ["src/ui.swift"], "captures": []}), encoding="utf-8")

        baseline = self.verdict(self.payload(writable_paths=["src/hot.py"]))
        self.assertIn("tools/slopcheck_baselines.json",
                      baseline["corrective_reply"])

        ios = self.verdict(self.payload(writable_paths=[
            "src/ui.swift", "docs/design/ios-proof/current/manifest.json"]))
        self.assertEqual(self.check(ios, "ios_proof_pins")["status"],
                         "digest_advance_missing")
        self.assertIn("manifest.json", self.check(ios, "ios_proof_pins")["remedy"])

        lane = self.verdict(self.payload(writable_paths=["tests/test_new.py"]))
        self.assertEqual(self.check(lane, "test_lane_registration")["status"],
                         "blocked")
        self.assertIn("tests/gate_manifest.json", self.check(
            lane, "test_lane_registration")["remedy"])

    def test_brain_asks_before_precise_reply_and_authorized_advance_once(self):
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        mission = self.graph.put_node("Mission", {
            "goal": "ship", "repository": {"root": str(self.repo.resolve())}},
            {"creator": "test", "conversation": conversation.id})
        correction = ("Fix tools/test_gate.py: register test_new exactly once. "
                      "Keep everything else unchanged.")
        brain, service, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {"ready": False, "corrective_reply": correction})
        waiting = brain.step()
        decision = self.graph.require(waiting["decision_id"])
        self.assertEqual(decision.payload["action"], "reply")
        self.assertEqual(service.calls, [])
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(brain.step()["action"], "reply")
        self.assertEqual(service.calls, [
            ("reply", conversation.id, correction, "operator-brain")])
        brain._resume_authorization(decision)
        self.assertEqual(len(service.calls), 1)

        clean_graph = other_project(self)
        self.graph.close()
        self.graph = clean_graph
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        mission = self.graph.put_node("Mission", {
            "goal": "ship", "repository": {"root": str(self.repo.resolve())}},
            {"creator": "test", "conversation": conversation.id})
        brain, service, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {"ready": True, "advance_after_approval": True})
        waiting = brain.step()
        self.assertEqual(service.calls, [])
        decision = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(brain.step()["action"], "approve")
        self.assertEqual([call[0] for call in service.calls],
                         ["gate_spec", "start_run"])
        brain._resume_authorization(decision)
        self.assertEqual(len(service.calls), 2)

    def test_approve_card_reads_as_the_plan_approval(self):
        conversation, mission = self._spec_ready_pair()
        brain, service, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {'ready': True, 'advance_after_approval': True})
        decision = self.graph.require(brain.step()['decision_id'])
        self.assertEqual(decision.payload['title'],
                         'Approve this plan and let Operator Brain start the build?')
        self.assertIn(f'approves Build {mission.id}', decision.payload['question'])
        self.assertIn('no second approve step', decision.payload['question'])
        self.assertEqual(decision.payload['option_labels'],
                         {'authorize': 'Approve and start', 'reject': 'Not now'})
        self.assertEqual(decision.payload['option_effects']['authorize'],
                         'Approves the plan exactly as scoped and starts the build.')
        self.assertEqual(decision.payload['options'], ['authorize', 'reject'])
        self._authorize(decision)
        self.assertEqual(brain.step()['action'], 'approve')
        self.assertEqual([call[0] for call in service.calls], ['gate_spec', 'start_run'])
        self.assertEqual(service.calls[0][4], 'operator-brain')

        from agentos.mission_queries import _summarize

        answer = self.graph.put_node('Answer', {
            'choice': 'approve', 'approver': 'operator-brain',
            'digest': 'd', 'base_commit': 'b'}, {'creator': 'operator-brain'})
        self.assertEqual(_summarize(answer),
                         "answered: approve · Operator Brain carrying out the owner's authorization")
        delegated = self.graph.put_node('Answer', {
            'choice': 'approve', 'approver': 'operator-brain',
            'goal_delegation': {'goal_id': 'g'}}, {'creator': 'operator-brain'})
        self.assertIn('delegation grant', _summarize(delegated))
        owner = self.graph.put_node('Answer', {
            'choice': 'approve', 'approver': 'brian'}, {'creator': 'brian'})
        self.assertEqual(_summarize(owner), 'answered: approve')

    def test_approve_card_without_advance_and_other_actions_keep_copy(self):
        conversation, mission = self._spec_ready_pair()
        brain, _, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {'ready': True, 'advance_after_approval': False})
        decision = self.graph.require(brain.step()['decision_id'])
        self.assertEqual(decision.payload['title'],
                         'Approve this plan through Operator Brain?')
        self.assertEqual(decision.payload['option_labels']['authorize'], 'Approve plan')
        self.assertNotIn('start the build', decision.payload['question'])

        conversation, mission = self._spec_ready_pair()
        brain, _, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {'ready': False,
             'corrective_reply': 'Fix tools/test_gate.py: register test_new exactly once.'})
        decision = self.graph.require(brain.step()['decision_id'])
        self.assertEqual(decision.payload['title'], 'Allow Operator Brain to reply?')
        self.assertNotIn('option_labels', decision.payload)

    def test_approval_that_already_advanced_does_not_start_again(self):
        for state in ("RUNNING", "VERIFYING", "REVIEWING", "MERGED"):
            with self.subTest(state=state):
                conversation, mission = self._spec_ready_pair()
                brain, service, _ = self._brain_for_readiness(
                    mission.id, conversation.id,
                    {"ready": True, "advance_after_approval": True})
                approval = {"state": state, "mission_id": mission.id,
                            "run_id": "existing-run"}
                service.approve = mock.Mock(return_value=approval)
                service.start_run = mock.Mock(
                    side_effect=AssertionError("duplicate start"))
                waiting = brain.step()
                self._authorize(self.graph.require(waiting["decision_id"]))
                result = brain.step()
                event = self.graph.require(result["event_id"])
                self.assertEqual(event.payload["status"], "success")
                self.assertNotEqual(event.payload.get("outcome"), "continuation_failed")
                self.assertEqual(event.payload["result"], approval)
                service.start_run.assert_not_called()

    def test_approval_success_is_preserved_when_automatic_start_fails(self):
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        mission = self.graph.put_node("Mission", {
            "goal": "ship", "repository": {"root": str(self.repo.resolve())}},
            {"creator": "test", "conversation": conversation.id})
        brain, service, _ = self._brain_for_readiness(
            mission.id, conversation.id,
            {"ready": True, "advance_after_approval": True})
        service.start_run = mock.Mock(side_effect=RuntimeError("runner offline"))
        waiting = brain.step()
        decision = self.graph.require(waiting["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

        result = brain.step()

        self.assertEqual(result["status"], "acted")
        event = self.graph.require(result["event_id"])
        self.assertEqual(event.payload["status"], "success")
        self.assertEqual(event.payload["outcome"], "continuation_failed")
        self.assertEqual(event.payload["result"]["approval"]["state"], "APPROVED")
        self.assertEqual(event.payload["result"]["start"]["error"],
                         "runner offline")
        thread = thread_view(
            self.graph, self.repo, brain_epoch=BRAIN_EPOCH,
            agent_role="operator")
        authorization = next(
            row for row in thread if row.get("kind") == "authorization")
        self.assertEqual(authorization["receipt"]["status"], "partial")

    def _brain_for_readiness(self, mission_id, conversation_id, readiness,
                             response=None):
        transport = ScriptedTransport(response or proposal(
            "approve", {"mission_id": mission_id}))
        service = Service(self.graph, {"claude": transport})
        service.missions = [{
            "mission_id": mission_id, "state": "SPEC_READY",
            "workflow_version": 1, "conversation_id": conversation_id,
            "spec_readiness": readiness,
        }]
        brain = OperatorBrain(service, self.repo)
        brain.nudge(f"Advance sound specification {mission_id}")
        return brain, service, transport

    def _spec_ready_pair(self):
        """A planning Conversation and the SPEC_READY Mission it proposes."""
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        mission = self.graph.put_node("Mission", {
            "goal": "ship", "repository": {"root": str(self.repo.resolve())}},
            {"creator": "test", "conversation": conversation.id})
        return conversation, mission

    def _authorize(self, decision):
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

    def _low_success_verdict(self):
        """A real gate verdict: ready, with the advisory spec_shape check
        reporting the measured low-success shape band: 2000+ characters,
        since 6+ behavioral criteria now block as oversized."""
        return self.verdict(self.payload(included_scope=[
            "change src/feature.py " + "so the feature keeps its documented behavior " * 50]))

    def _shape_reaction(self, model):
        """Drive the Brain's single reaction to a ready-but-low-success
        specification, authorizing the proposal when one is held."""
        conversation, mission = self._spec_ready_pair()
        brain, service, _ = self._brain_for_readiness(
            mission.id, conversation.id, self._low_success_verdict(),
            response=model(conversation, mission))
        result = brain.step()
        if result.get("decision_id"):
            self._authorize(self.graph.require(result["decision_id"]))
            result = brain.step()
        return result, service, conversation, mission

    def test_low_success_shape_advisory_never_blocks_readiness(self):
        verdict = self._low_success_verdict()
        check = self.check(verdict, "spec_shape")

        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(check["severity"], "warning")
        self.assertTrue(check["evidence"]["low_success_shape"])
        self.assertNotEqual(verdict["selected_correction"], "spec_shape")

    def test_low_success_shape_relays_the_split_request_to_the_planner(self):
        split = ("Split this specification into two missions, or answer in "
                 "one line why it must stay one mission.")

        result, service, conversation, _ = self._shape_reaction(
            lambda talk, mission: proposal(
                "reply", {"conversation_id": talk.id, "message": split},
                bind_mission=mission.id))

        self.assertEqual(result["action"], "reply")
        self.assertEqual(service.calls, [
            ("reply", conversation.id, split, "operator-brain")])

    def test_low_success_shape_approval_records_the_one_line_reason(self):
        reason = "One mission: the four files must land or fail together."

        result, service, _, mission = self._shape_reaction(
            lambda _talk, build: proposal(
                "approve", {"mission_id": build.id}, message=reason))

        self.assertEqual(result["action"], "approve")
        event = self.graph.require(result["event_id"])
        self.assertEqual(event.payload["spec_shape_rationale"], reason)
        self.assertEqual(event.payload["mission_id"], mission.id)
        self.assertEqual([call[0] for call in service.calls],
                         ["gate_spec", "start_run"])

    def test_low_success_shape_rejects_a_bare_approve_correctably(self):
        for action in ("approve", "gate_spec"):
            with self.subTest(action=action):
                result, service, _, _ = self._shape_reaction(
                    lambda _talk, build: proposal(action, {"mission_id": build.id}))
                self.assertEqual(result["status"], "correctable")
                self.assertEqual(result["error_code"], "brain.spec_shape_reaction_required")
                self.assertEqual(service.calls, [])

    def test_explicit_gate_request_still_carries_the_mechanical_correction(self):
        conversation, mission = self._spec_ready_pair()
        correction = 'Refresh the stale base without changing the accepted scope.'
        brain, service, _ = self._brain_for_readiness(mission.id, conversation.id,
            {'ready':False, 'corrective_reply':correction},
            response=proposal('gate_spec', {'mission_id':mission.id}))
        result = brain.step()
        self.assertEqual(result['status'], 'awaiting_human', result)
        card = self.graph.require(result['decision_id'])
        self.assertEqual(card.payload['action'], 'reply')
        self.assertEqual(card.payload['target'], {'conversation_id':conversation.id, 'message':correction})
        self.assertEqual(service.calls, [])

    def test_model_deferral_is_preserved_for_ready_low_shape_and_not_ready_specs(self):
        for readiness in (self._low_success_verdict(), {'ready':True},
                          {'ready':False, 'corrective_reply':'Canned replan must not replace a deliberate wait.'}):
            with self.subTest(readiness=readiness):
                conversation, mission = self._spec_ready_pair()
                report = 'Hold this specification until the overlapping core work finishes.'
                chosen = proposal('report_only', {'message':report}, bind_mission=mission.id)
                brain, service, _ = self._brain_for_readiness(mission.id, conversation.id,
                    readiness, response=chosen)
                result = brain.step()
                self.assertEqual(result['status'], 'reported', result)
                self.assertEqual(result['action'], 'report_only')
                self.assertEqual(result['report'], report)
                self.assertEqual(service.calls, [])
                self.assertEqual(service._claims, {})

    def test_deliberate_reply_is_preserved_for_ready_and_not_ready_specs(self):
        for readiness in ({'ready':True}, self._low_success_verdict(),
                          {'ready':False, 'corrective_reply':'A generic correction.'}):
            with self.subTest(readiness=readiness):
                conversation, mission = self._spec_ready_pair()
                message = 'Preserve scope and sequence this revision after the core repair.'
                brain, service, _ = self._brain_for_readiness(mission.id, conversation.id, readiness,
                    response=proposal('reply', {'conversation_id':conversation.id, 'message':message},
                                      bind_mission=mission.id))
                waiting = brain.step()
                self.assertEqual(waiting['status'], 'awaiting_human', waiting)
                decision = self.graph.require(waiting['decision_id'])
                self.assertEqual(decision.payload['action'], 'reply')
                self.assertEqual(decision.payload['target']['message'], message)
                self._authorize(decision)
                self.assertEqual(brain.step()['action'], 'reply')
                self.assertEqual(service.calls, [('reply', conversation.id, message, 'operator-brain')])


class BrainDiagnosisCommandPhaseTest(NativeGraphCase):
    """sense() must be pure; step()'s authority-checked command phase is
    the only place gate/recovery diagnosis Events are materialized."""

    def setUp(self):
        super().setUp()
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")
        self.state_root = self.root.resolve() / "state"
        self.state_root.mkdir()

    def brain(self, *responses):
        transport = ScriptedTransport(*responses)
        service = Service(self.graph, {"claude": transport})
        return OperatorBrain(service, self.repo), service

    def recovery_brain(self, *responses):
        transport = ScriptedTransport(*responses)
        service = RecoveryCapableService(
            self.graph, {"claude": transport}, state_root=self.state_root)
        return OperatorBrain(service, self.repo), service

    def stuck_mission(self, service, *, state="RECOVERY_REQUIRED", idea_id=None):
        mission = self.graph.put_node("Mission", {
            "goal": "test build",
            "repository": {"root": str(self.repo.resolve()), "slug": None},
            "verification_commands": [["true"]],
            **({"idea_id": idea_id} if idea_id else {}),
        }, {"creator": "test"})
        run = self.graph.put_node("Run", {
            "allocation": {"run_id": "run-1"}, "run_dir": "",
            "execution_host": "local",
        }, {"creator": "test", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        review = self.graph.put_node("Review", {
            "approve": True, "blockers": [], "drift_reasons": [],
            "head_commit": "h1", "notes": "", "reviewer_engine": "codex",
            "checkpoint": False, "shadow": False,
        }, {"creator": "test"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        service.missions.append({
            "mission_id": mission.id, "state": state, "workflow_version": 1})
        service._details[mission.id] = {
            "mission_id": mission.id, "state": state,
            "blocked_reason": "... verification.receipt_invalid ...",
            "mission": {"verification_commands": [["true"]]},
            "conversation_id": None, "run_id": run.id,
            "review": {"approve": True, "head_commit": "h1"},
            "evidence": {"head_commit": "h1"},
        }
        service._hints[mission.id] = {
            "recommended_action": "retry_pipeline", "reason": "x"}
        return mission, run

    def events_of_kind(self, kind):
        return [n for n in self.graph.nodes_of_type("Event", limit=1000)
                if n.payload.get("kind") == kind]

    def authorization_decisions(self):
        return [n for n in self.graph.nodes_of_type("Decision", limit=1000)
                if n.payload.get("kind") == "operator_brain.authorization"]

    @staticmethod
    def failed_gate():
        return {
            "status": "failed", "commit": "a" * 40,
            "verdict": {
                "digest": "sha256:" + "b" * 64, "complete": True,
                "failed_modules": ["test_alpha"],
                "failing_tests": ["tests.test_alpha.Case.test_one"],
                "wedged_modules": [],
                "failures": [{
                    "module": "test_alpha",
                    "test": "tests.test_alpha.Case.test_one",
                    "evidence": "FAIL: test_one (tests.test_alpha.Case.test_one)",
                }],
            },
        }

    def test_repeated_sensing_writes_nothing_and_carries_no_event_ids(self):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        service.deploy = {
            "status": "candidate_failed", "deployed_commit": "c" * 40}
        service.canonical_gate = self.failed_gate()

        before = self.graph.mutation_token()
        state1, digest1 = brain.sense()
        state2, digest2 = brain.sense()

        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(digest1, digest2)
        self.assertEqual(len(state1["recovery_diagnoses"]), 1)
        self.assertEqual(state1["recovery_diagnoses"][0]["mission_id"],
                          mission.id)
        self.assertNotIn("event_id", state1["recovery_diagnoses"][0])
        self.assertIn("digest", state1["recovery_diagnoses"][0])
        self.assertIsNone(state1["gate_diagnosis"])
        self.assertEqual(self.events_of_kind("operator_brain.recovery_diagnosis"), [])
        self.assertEqual(self.events_of_kind("operator_brain.gate_diagnosis"), [])

    def test_changed_evidence_changes_digest_without_ever_writing(self):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")

        before = self.graph.mutation_token()
        first_state, first_digest = brain.sense()
        service._details[mission.id]["blocked_reason"] = (
            "... a different verification.receipt_invalid story ...")
        second_state, second_digest = brain.sense()

        self.assertEqual(self.graph.mutation_token(), before)
        self.assertNotEqual(first_digest, second_digest)
        self.assertNotEqual(
            first_state["recovery_diagnoses"][0]["digest"],
            second_state["recovery_diagnoses"][0]["digest"])
        for state in (first_state, second_state):
            self.assertNotIn("event_id", state["recovery_diagnoses"][0])

    def test_authority_lost_between_sense_and_materialize_writes_nothing(self):
        """The command phase re-checks authority itself; it does not just
        trust the check already made at the top of step()."""
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        before = self.graph.mutation_token()
        refusal = {
            "status": "stale", "effect": False,
            "code": "brain.goal_authority_moved",
            "report": "The Operator assignment moved; nothing was changed.",
        }

        with mock.patch.object(
                OperatorBrain, "_authority_refusal", return_value=refusal):
            result = brain.step()

        self.assertEqual(result, refusal)
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self.graph.nodes_of_type("Decision", limit=100), [])

    def test_stopped_generation_records_nothing(self):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        brain.retire_generation()
        before = self.graph.mutation_token()

        result = brain.step()

        self.assertEqual(result["status"], "retired")
        self.assertEqual(self.graph.mutation_token(), before)

    def test_one_step_materializes_one_recovery_diagnosis_before_authorization(
        self,
    ):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")

        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human")
        diag_events = self.events_of_kind("operator_brain.recovery_diagnosis")
        self.assertEqual(len(diag_events), 1)
        decisions = self.authorization_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertLess(diag_events[0].id, decisions[0].id)

        again = brain.step()
        self.assertEqual(again["status"], "awaiting_human")
        self.assertEqual(again["decision_id"], result["decision_id"])
        self.assertEqual(
            [n.id for n in
             self.events_of_kind("operator_brain.recovery_diagnosis")],
            [diag_events[0].id])

    def test_rejected_recovery_stays_declined_across_changed_state_digest(self):
        brain, service = self.recovery_brain(proposal(), proposal())
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        opened = brain.step()
        self.assertEqual(opened["status"], "awaiting_human")
        answer = self.graph.put_node(
            "Answer", {"choice": "reject"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, opened["decision_id"], "answers")
        self.assertEqual(brain.step()["status"], "rejected")

        brain.step()
        _, before = brain.sense()
        service.missions[0]["workflow_version"] += 1
        _, after = brain.sense()
        self.assertNotEqual(before, after)
        brain.step()

        self.assertEqual([card.id for card in self.authorization_decisions()],
                         [opened["decision_id"]])
        declined = [event for event in self.events_of_kind(
            "operator_brain.recovery_diagnosis")
            if event.payload["evidence"].get("owner_declined")]
        self.assertEqual(len(declined), 1)
        self.assertEqual(declined[0].payload["mission_id"], mission.id)
        self.assertEqual(declined[0].payload["disposition"], "escalation")
        self.assertIsNone(declined[0].payload["proposed_action"])
        self.assertEqual(service.calls, [])

    def test_identical_idea_typed_again_runs_model_instead_of_old_recovery(self):
        idea = BrainTest.idea(self, "test build", status="planned")
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service, state="FAILED", idea_id=idea.id)
        queued = BrainTest.idea(self, "test build")
        brain.nudge(f"Watch {mission.id} and plan the queued idea {queued.id}")
        state, digest = brain.sense()
        transport = service.transports["claude"]
        transport.responses.append({
            "world_digest": digest,
            "mission_actions": [{
                **proposal(), "mission_id": mission.id,
                "mission_version": state["missions"][0]["version"],
            }],
            "actions": [proposal(
                "plan_queued", {"idea_id": queued.id, "engine": "claude"}, ask_first=True)],
        })

        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human", result)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.responses, [])
        cards = self.authorization_decisions()
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].payload["action"], "plan_queued")
        self.assertEqual(cards[0].payload["target"]["idea_id"], queued.id)
        self.assertNotEqual(cards[0].payload.get("recovery_mission_id"), mission.id)
        self.assertEqual(self.events_of_kind("operator_brain.recovery_diagnosis"), [])
        self.assertEqual(brain.sense()[0]["recovery_diagnoses"], [])

    def test_one_step_materializes_one_gate_diagnosis_before_authorization(self):
        brain, service = self.brain()
        brain.nudge("Keep the exact-main deployment healthy")
        service.deploy = {
            "status": "candidate_failed", "deployed_commit": "c" * 40}
        service.canonical_gate = self.failed_gate()

        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human")
        diag_events = self.events_of_kind("operator_brain.gate_diagnosis")
        self.assertEqual(len(diag_events), 1)
        decisions = self.authorization_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertLess(diag_events[0].id, decisions[0].id)

        again = brain.step()
        self.assertEqual(again["decision_id"], result["decision_id"])
        self.assertEqual(
            [n.id for n in self.events_of_kind("operator_brain.gate_diagnosis")],
            [diag_events[0].id])

    def test_reconstructed_brain_reuses_the_same_diagnosis_event(self):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human")
        diag_events = self.events_of_kind("operator_brain.recovery_diagnosis")
        self.assertEqual(len(diag_events), 1)

        restarted = OperatorBrain(service, self.repo)
        second = restarted.step()

        self.assertEqual(second["status"], "awaiting_human")
        self.assertEqual(second["decision_id"], first["decision_id"])
        self.assertEqual(
            [n.id for n in
             self.events_of_kind("operator_brain.recovery_diagnosis")],
            [diag_events[0].id])

    def test_recovery_trust_binds_to_materialized_diagnosis_not_latest_recorded(
        self,
    ):
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")

        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human")
        real_events = self.events_of_kind("operator_brain.recovery_diagnosis")
        self.assertEqual(len(real_events), 1)
        real_event = real_events[0]

        # A bogus, more-recently-recorded diagnosis for the same mission with
        # a conflicting disposition. Trust evaluation that merely searched
        # for "the latest recorded diagnosis" would bind to this one instead
        # of the diagnosis materialized for this exact command.
        bogus = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "mission_id": mission.id, "disposition": "escalation",
            "failure_class": "unknown", "summary": "a later, unrelated diagnosis",
            "evidence": {}, "blockers": [], "remediation_weight": None,
            "proposed_action": None, "budget_limit": 1,
            "digest": "sha256:" + "0" * 64,
        }, {"creator": brain.actor})
        self.assertGreater(bogus.id, real_event.id)

        second = brain.step()

        self.assertEqual(second["status"], "awaiting_human")
        decision_events = self.events_of_kind("operator_brain.decision")
        self.assertEqual(len(decision_events), 2)
        latest_decision_event = max(decision_events, key=lambda n: n.id)
        self.assertEqual(
            latest_decision_event.payload["eligibility"]["diagnosis_id"],
            real_event.id)
        self.assertNotEqual(
            latest_decision_event.payload["eligibility"]["diagnosis_id"],
            bogus.id)

    def test_quiet_polling_sense_stays_read_only_when_progress_unchanged(self):
        """Mirrors what a live driver does on every quiet poll tick: sense()
        only, never step(), while authoritative progress has not moved."""
        brain, service = self.recovery_brain()
        mission, _ = self.stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")

        before_state, _ = brain.sense()
        before_progress = brain.progress_digest(before_state)
        before_token = self.graph.mutation_token()
        for _ in range(3):
            state, _ = brain.sense()
            self.assertEqual(brain.progress_digest(state), before_progress)
        self.assertEqual(self.graph.mutation_token(), before_token)


class BrainExactScopeGrantTest(BrainTest):
    """Delegation contract 2 through the Brain: planning and budgeted retry
    on the owner's exact scope run without a card and without a ratification
    card; everything outside the scope still asks."""

    def _grant(self, brain, *nodes, statement="Complete only this work"):
        self.assign(brain, *nodes, statement=statement)
        return authorize_delegation(self.graph, brain)[1]

    def _decisions(self, kind):
        return [n for n in self.graph.nodes_of_type("Decision", limit=1000)
                if n.payload.get("kind") == kind]

    def _actions(self, action):
        return [n for n in self.graph.events_matching(
                    kind="operator_brain.action", limit=1000)
                if n.payload.get("action") == action]

    def test_delegate_approvals_accepts_a_named_mission_target(self):
        mission = self.mission("Shepherd me")
        brain, _, _ = self.brain()
        decision = self._grant(brain, mission, statement="Shepherd only")
        self.assertEqual(decision.payload["mission_ids"], [mission.id])
        self.assertEqual(decision.payload["idea_ids"], [])
        self.assertEqual(decision.payload["delegation_contract_version"], 2)

    def test_named_mission_grant_never_approves_without_planning_lineage(self):
        mission = self.mission("Shepherd me", writable_paths=["src/x.py"])
        brain, service, _ = self.brain()
        self._grant(brain, mission, statement="Shepherd only")
        service.missions = [{
            "mission_id": mission.id, "state": "SPEC_READY",
            "spec_readiness": {"ready": True, "advance_after_approval": True}}]
        request = {
            **proposal("approve", {"mission_id": mission.id}),
            "mission_id": mission.id,
            "mission_version": service.operator_mission_version(mission.id),
            "world_digest": "sha256:world", "advance_after_approval": True}

        trust = brain._trust_provenance(request)[1]

        self.assertEqual(trust["authorization_mode"], "ask_first")
        self.assertNotIn("goal_delegation", trust)

    def test_delegated_success_opens_no_ratification_card(self):
        brain, _, _ = self.brain()
        event = brain._event("operator_brain.action", {
            "repo_root": str(self.repo.resolve()), "action": "plan_queued",
            "status": "success", "target": {"idea_id": "i"},
            "trust_band": brain_trust.BAND_GRADUATING,
            "authorization_mode": "goal_delegated", "ask_first": False,
            "eligibility": {"eligible": True},
            "goal_delegation": {"decision_id": "d", "action_class": "plan_queued"},
        })
        brain._open_ratification_decision(event)
        self.assertEqual(self._decisions(brain_trust.RATIFICATION_KIND), [])

    def test_delegated_plan_queued_acts_without_card_or_ratification(self):
        idea = self.idea("Ship the scoped tool")
        brain, service, _ = self.brain(
            proposal("plan_queued", {"idea_id": idea.id, "engine": "codex"}))
        decision = self._grant(brain, idea)

        result = brain.step()

        self.assertEqual(result["status"], "acted")
        self.assertEqual(service.calls, [("plan_queued", idea.id, "codex")])
        self.assertEqual(self._decisions("operator_brain.authorization"), [])
        self.assertEqual(
            self._decisions(brain_trust.RATIFICATION_KIND), [])
        action = self._actions("plan_queued")[-1]
        self.assertEqual(action.payload["status"], "success")
        self.assertEqual(action.payload["authorization_mode"], "goal_delegated")
        self.assertFalse(action.payload["ask_first"])
        self.assertEqual(action.payload["goal_delegation"]["decision_id"],
                         decision.id)
        self.assertEqual(action.payload["goal_delegation"]["action_class"],
                         "plan_queued")
        self.assertNotIn("ratification_status", action.payload)
        self.assertEqual(
            brain_trust.trust_snapshot(
                self.graph, brain._repository_identity(), "plan_queued"
            )["consecutive_ratifications"], 0)

    def test_grant_authorized_after_a_card_opened_withdraws_it_and_acts(self):
        """The live 2026-09-03 sequence: goal set, the Brain proposes planning
        before the owner authorizes the delegation, the card opens; once the
        grant is authorized the stale card is withdrawn by the harness (not
        answered by a human) and the Brain plans under the grant."""
        # A second planning response is queued for the model, and must
        # never be consumed: the harness carries out the withdrawn card's
        # own proposal and spends no model turn on that tick.
        brain, service, transport, idea, card = self._parked_on_a_card(
            proposal("plan_queued", {"idea_id": None, "engine": "codex"}))
        self.assertEqual(brain.step()["decision_id"], card.id)

        decision = authorize_delegation(self.graph, brain)[1]
        result = brain.step()

        self.assertEqual(result["status"], "acted", result)
        self.assertEqual(service.calls, [("plan_queued", idea.id, "codex")])
        # The re-dispatch tick reports the harness outcome and spends no
        # model turn, so the model cannot plan the same Idea a second time.
        self.assertEqual(len(transport.calls), 1)
        answers = [n for _, n in self.graph.neighbors(
            card.id, edge_type="answers", direction="in")]
        self.assertEqual(
            [(a.payload["choice"], a.payload["reason"],
              a.provenance["creator"]) for a in answers],
            [("withdrawn", "grant_covers_action", "agentos")])
        action = self._actions("plan_queued")[-1]
        self.assertEqual(action.payload["authorization_mode"], "goal_delegated")
        self.assertEqual(action.payload["goal_delegation"]["decision_id"],
                         decision.id)
        self.assertEqual(action.payload["standing_intent_id"],
                         brain.standing_intent()["id"])
        self.assertEqual(self._decisions("operator_brain.authorization"),
                         [card])

    def _assert_grant_leaves_card_pending(self, brain, service, card):
        authorize_delegation(self.graph, brain)
        again = brain.step()
        self.assertEqual(again.get("decision_id"), card.id)
        self.assertEqual(self.graph.neighbors(
            card.id, edge_type="answers", direction="in"), [])
        self.assertEqual(service.calls, [])

    def _parked_on_a_card(self, *later_responses):
        """Goal set, the model proposes planning once, the ask-first card
        opens before any grant exists."""
        idea = self.idea("Ship the scoped tool")
        plan = proposal("plan_queued", {"idea_id": idea.id, "engine": "codex"})
        brain, service, transport = self.brain(plan, *later_responses)
        self.assign(brain, idea, statement="Complete only this Idea")
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human")
        card = self.graph.require(first["decision_id"])
        self.assertEqual(service.calls, [])
        return brain, service, transport, idea, card

    def test_card_for_an_idea_no_longer_queued_stays_pending(self):
        brain, service, _, idea, card = self._parked_on_a_card(proposal())
        revision = self.idea("Ship the scoped tool, revised")
        self.graph.put_edge(revision.id, idea.id, "supersedes")
        self._assert_grant_leaves_card_pending(brain, service, card)

    def test_owner_answered_cards_are_never_overwritten_by_the_grant(self):
        plan = proposal("plan_queued", {"idea_id": None, "engine": "codex"})
        for choice in ("authorize", "reject"):
            with self.subTest(choice=choice):
                idea = self.idea("Ship the scoped tool")
                brain, service, _ = self.brain(
                    {**plan, "target": {"idea_id": idea.id, "engine": "codex"}})
                self.assign(brain, idea, statement="Complete only this Idea")
                card = self.graph.require(brain.step()["decision_id"])
                owner = self.graph.put_node(
                    "Answer", {"choice": choice, "approver": "brian"},
                    {"creator": "brian", "channel": "browser"})
                self.graph.put_edge(owner.id, card.id, "answers")
                authorize_delegation(self.graph, brain)
                result = brain.step()
                answers = [n.payload["choice"] for _, n in self.graph.neighbors(
                    card.id, edge_type="answers", direction="in")]
                self.assertEqual(answers, [choice])
                if choice == "authorize":
                    self.assertEqual(result["status"], "acted")
                    self.assertEqual(service.calls,
                                     [("plan_queued", idea.id, "codex")])
                    self.assertEqual(
                        self._actions("plan_queued")[-1].payload[
                            "authorization_id"], card.id)
                else:
                    self.assertEqual(result["status"], "rejected")
                    self.assertEqual(service.calls, [])

    def test_uncovered_cards_stay_pending_after_the_grant(self):
        """A retry the grant cannot cover (no Brain recovery diagnosis
        backs it) keeps its ask-first card after the grant is authorized."""
        mission = self.mission("Ship it", writable_paths=["src/x.py"])
        brain, service, _ = self.brain(
            proposal("retry_pipeline", {"mission_id": mission.id}))
        idea = self.idea("Ship the scoped tool")
        self.assign(brain, idea, mission, statement="Complete only this work")
        service.missions = [{"mission_id": mission.id, "state": "FAILED"}]
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human", first)
        card = self.graph.require(first["decision_id"])
        self._assert_grant_leaves_card_pending(brain, service, card)

    def test_delegated_plan_queued_asks_again_when_the_goal_pauses(self):
        idea = self.idea("Ship the scoped tool")
        brain, service, _ = self.brain(
            proposal("plan_queued", {"idea_id": idea.id, "engine": "codex"}))
        self._grant(brain, idea)
        brain.conversational_intent("/pause")
        brain.conversational_intent("/resume")
        request = proposal("plan_queued", {"idea_id": idea.id, "engine": "codex"})
        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "goal_delegated")
        brain.conversational_intent("/pause")
        trust = brain._trust_provenance(request)[1]
        self.assertEqual(trust["authorization_mode"], "ask_first")
        self.assertNotIn("goal_delegation", trust)
        self.assertEqual(service.calls, [])

    def test_delegated_plan_queued_refuses_at_effect_time_when_idea_moves(self):
        idea = self.idea("Ship the scoped tool")
        brain, service, _ = self.brain()
        self._grant(brain, idea)
        request = proposal("plan_queued", {"idea_id": idea.id, "engine": "codex"})
        _, trust = brain._trust_provenance(request)
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        revision = self.idea("Ship the scoped tool, revised")
        self.graph.put_edge(revision.id, idea.id, "supersedes")
        source = brain._event("operator_brain.decision", {
            "repo_root": str(self.repo.resolve()),
            "standing_intent_id": brain.standing_intent()["id"],
        })

        result = brain._execute(request, source=source.id, trust_provenance=trust)

        self.assertEqual(result["status"], "failure")
        self.assertIn("idea_superseded", result.get("error", "")
                      + str(result.get("report", "")))
        self.assertEqual(service.calls, [])

    def test_goal_scope_and_delegated_approval_bind_a_job_settled_mission(self):
        brain, service, mission, command, request = \
            self._delegated_approval_case(planned=False)
        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "ask_first")
        goal_id = brain.standing_intent()["id"]
        idea = self.graph.get(
            self.graph.require(command["decision_id"]).payload["idea_ids"][0])
        record_planning(self.graph, goal_id=goal_id, repo=self.repo,
                        idea_id=idea.id,
                        result={"job_id": "job-9", "status": "queued"})
        self.assertEqual(
            brain._trust_provenance(request)[1]["authorization_mode"],
            "ask_first")
        self.settle_planning_job("job-9", mission.id, idea_id=idea.id)

        scope = brain._goal_scope(brain._active_intent_node())
        trust = brain._trust_provenance(request)[1]

        self.assertIn(mission.id, scope["planned_missions"])
        self.assertTrue(brain._mission_in_scope(
            mission.id, brain._active_intent_node()))
        # A successor from a REVISED reply after a review block is the same
        # work under the same grant: in scope without its own plan action.
        successor = self.graph.put_node(
            "Mission", {**dict(mission.payload), "state": "SPEC_READY"},
            {"creator": "agentos"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.assertTrue(brain._mission_in_scope(
            successor.id, brain._active_intent_node()))
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        self.assertEqual(trust["goal_delegation"]["action_class"],
                         "mission_approval")


class BrainDelegatedRetryTest(BrainDiagnosisCommandPhaseTest):
    """A goal-delegated retry executes once inside the diagnosis budget with
    no authorization card, consumes the budget, and then escalates."""

    def _grant(self, brain, mission):
        brain.nudge(f"watch only {mission.id}")
        return authorize_delegation(self.graph, brain)[1]

    def test_delegated_retry_runs_once_then_escalates_on_budget(self):
        brain, service = self.recovery_brain(proposal(), proposal())
        mission, _ = self.stuck_mission(service)
        decision = self._grant(brain, mission)

        first = brain.step()

        retries = [call for call in service.calls
                   if call[0] == "retry_pipeline"]
        self.assertEqual(retries, [("retry_pipeline", mission.id)])
        self.assertEqual(self.authorization_decisions(), [])
        actions = [n for n in self.events_of_kind("operator_brain.action")
                   if n.payload.get("action") == "retry_pipeline"]
        self.assertEqual(len(actions), 1)
        payload = actions[0].payload
        self.assertEqual(payload["status"], "success", first)
        self.assertEqual(payload["authorization_mode"], "goal_delegated")
        self.assertEqual(payload["goal_delegation"]["decision_id"],
                         decision.id)
        self.assertEqual(payload["goal_delegation"]["action_class"], "retry")
        self.assertEqual(payload["goal_delegation"]["attempts_consumed"], 0)
        diag = self.events_of_kind("operator_brain.recovery_diagnosis")[0]
        self.assertEqual(payload["goal_delegation"]["diagnosis_id"], diag.id)
        self.assertEqual(
            brain_recovery.attempts_consumed(
                self.graph, mission.id, "retry_pipeline"), 1)
        self.assertEqual(
            [n for n in self.graph.nodes_of_type("Decision", limit=1000)
             if n.payload.get("kind") == brain_trust.RATIFICATION_KIND], [])

        brain.step()

        self.assertEqual(
            [call for call in service.calls if call[0] == "retry_pipeline"],
            retries)
        self.assertEqual(self.authorization_decisions(), [])
        state, _ = brain.sense()
        self.assertEqual(state["recovery_diagnoses"][0]["disposition"],
                         "escalation")


class BrainDerivedIdeaProgressTest(NativeGraphCase):
    idea = BrainTest.idea

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        self.repo = self.root.resolve() / "repo"; self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def prepare(self, *, budget=1, derived_grant=True, evidence_fields=None):
        self.transport = ScriptedOracleTransport([])
        self.service = Service(self.graph, {"claude": self.transport})
        queue = IdeaQueue(self.graph, mission_row=lambda _: None)
        self.service.queue_idea = mock.Mock(wraps=queue.queue)
        self.service.new_idea = mock.Mock(side_effect=AssertionError("must only queue"))
        self.brain = OperatorBrain(self.service, self.repo)
        seed = self.idea("Owner's existing work")
        self.brain.nudge(f"Repair failures for {seed.id}\n## Budget\n"
                         f"derived_ideas {budget}\n## Derivation paths\nsrc")
        self.goal = self.brain._active_intent_node()
        command = self.brain.conversational_intent("/delegate-approvals")
        grant = self.graph.require(command["decision_id"])
        if not derived_grant:
            grant = self.graph.put_node("Decision", {
                **grant.payload, "action_classes": [brain_trust.CLASS_PLAN_QUEUED],
            }, dict(grant.provenance))
            self.graph.put_edge(grant.id, self.goal.id, "decides")
        answer = self.graph.put_node("Answer", {"choice": "authorize", "approver": "brian"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, grant.id, "answers")
        self.evidence = self.graph.put_node("Event", {
            "kind": "operator_brain.goal_acceptance", "signal": "failed",
            "standing_intent_id": self.goal.id, "summary": "Acceptance still fails",
            **(evidence_fields or {}),
        }, {"creator": self.brain.actor})
        self.target = {"text": f"Repair failure\n## Evidence\n{self.evidence.id}\n"
                       "## Writable paths\nsrc/tool.py",
                       "evidence_id": self.evidence.id, "engine": "claude"}

    def progress(self):
        self.transport.turns.append({
            "world_digest": self.brain.sense()[1], "mission_actions": [],
            "actions": [proposal("submit_idea", dict(self.target))],
        })
        return self.brain.run_progress_turn()

    def cards(self):
        return [node for node in self.graph.nodes_of_type("Decision", limit=1000)
                if node.payload.get("kind") == "operator_brain.authorization"]

    def test_progress_queues_audited_goal_bound_idea_without_planning_and_deduplicates(self):
        self.prepare()
        self.target["text"] = "\n" + self.target["text"] + "\n"
        result = self.progress()
        self.assertEqual(result["status"], "acted", result)
        idea = self.graph.require(result["result"]["idea_id"])
        self.assertEqual(idea.payload["status"], "queued")
        self.assertEqual(idea.payload["tags"], ["brain-derived", self.goal.id])
        self.assertEqual(brain_trust._idea_section(idea.payload["text"], "## Evidence"),
                         [self.evidence.id])
        action = self.graph.require(result["event_id"])
        self.assertEqual(action.payload["authorization_mode"], "goal_delegated")
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, action))
        self.assertEqual(result["result"]["id"], idea.id)
        bindings = self.graph.events_matching(kind="operator_brain.goal_target_added")
        self.assertTrue(any(node.payload.get("reason") == "created_by_submit_idea"
                            and node.payload.get("target_id") == idea.id for node in bindings))
        plan = brain_delegation.active_plan_grant(
            self.graph, idea_id=idea.id, engine="claude", idea_in_repository=True,
            repository_identity=self.brain._repository_identity(),
            brain_epoch=BRAIN_EPOCH, actor=self.brain.actor)
        self.assertIsNotNone(plan)
        self.assertEqual(self.cards(), [])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.graph.nodes_of_type("Conversation"), [])
        self.service.new_idea.assert_not_called()
        state, _ = self.brain.sense()
        self.assertEqual(state["derivable_evidence"], [])
        self.assertEqual(state["derived_budget"], {"limit": 1, "consumed": 1, "remaining": 0})
        self.assertEqual(self.progress()["status"], "duplicate")
        self.target["text"] = self.target["text"].replace("Repair failure", "Alternate repair")
        self.assertEqual(self.progress()["status"], "duplicate")
        self.service.queue_idea.assert_called_once()
        self.assertEqual(self.cards(), [])

    def test_zero_budget_asks_once_and_repeated_progress_writes_nothing(self):
        self.prepare(budget=0)
        result = self.progress()
        self.assertEqual(result["status"], "awaiting_human", result)
        events = self.graph.events_matching(kind="operator_brain.derived_budget_exhausted")
        self.assertEqual(len(events), 1)
        self.assertEqual(len(self.cards()), 1)
        question = self.cards()[0].payload["question"]
        for phrase in (self.evidence.id, "limit 0", "remaining 0", "stay idle"):
            self.assertIn(phrase, question)
        self.assertEqual(self.cards()[0].payload["authorization_mode"], "ask_first")
        before = self.graph.mutation_token()
        self.assertEqual(self.progress()["status"], "awaiting_human")
        self.assertEqual(self.graph.mutation_token(), before)
        self.service.queue_idea.assert_not_called()
        self.assertEqual(self.transport.calls, [])

    def test_spent_budget_stops_on_new_failure_without_repeating_attention(self):
        self.prepare()
        self.assertEqual(self.progress()["status"], "acted")
        new_evidence = self.graph.put_node("Event", {
            **self.evidence.payload, "summary": "Another acceptance failure",
        }, {"creator": self.brain.actor})
        result = self.brain.run_progress_turn()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertIn(new_evidence.id, self.cards()[0].payload["question"])
        self.assertIn("consumed 1", self.cards()[0].payload["question"])
        before = self.graph.mutation_token()
        self.brain.run_progress_turn()
        self.assertEqual(self.graph.mutation_token(), before)
        self.service.queue_idea.assert_called_once()

    def assert_asks_without_queue(self):
        result = self.progress()
        self.assertEqual(result["status"], "awaiting_human", result)
        self.assertEqual(len(self.cards()), 1)
        self.service.queue_idea.assert_not_called()
        self.service.new_idea.assert_not_called()

    def test_other_goal_evidence_asks(self):
        self.prepare(evidence_fields={"standing_intent_id": "another-goal"})
        self.assert_asks_without_queue()

    def test_passed_acceptance_asks(self):
        self.prepare(evidence_fields={"signal": "passed"})
        self.assert_asks_without_queue()

    def test_missing_evidence_asks(self):
        self.prepare()
        self.target["evidence_id"] = "missing"
        self.assert_asks_without_queue()

    def test_grant_without_derived_class_asks(self):
        self.prepare(derived_grant=False)
        fresh = next(
            node for node in self.graph.nodes_of_type("Decision", limit=1000)
            if node.payload.get("kind") == "operator_brain.goal_delegation"
            and brain_trust.CLASS_DERIVED_IDEA in (
                node.payload.get("action_classes") or [])
            and not self.graph.neighbors(
                node.id, edge_type="answers", direction="in"))
        result = self.progress()
        self.assertEqual(result["status"], "awaiting_human", result)
        self.assertEqual(result["decision_id"], fresh.id)
        self.assertEqual(self.cards(), [])
        self.service.queue_idea.assert_not_called()
        answer = self.graph.put_node(
            "Answer", {"choice": "reject", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, fresh.id, "answers")
        self.assert_asks_without_queue()

    def test_missing_evidence_section_asks(self):
        self.prepare()
        self.target["text"] = self.target["text"].replace("## Evidence", "## Context")
        self.assert_asks_without_queue()

    def test_wrong_citation_asks(self):
        self.prepare()
        self.target["text"] = self.target["text"].replace(self.evidence.id, "wrong")
        self.assert_asks_without_queue()

    def test_evidence_is_optional_but_only_evidence_allows_named_scope_expansion(self):
        self.prepare()
        for value in (None, "absent"):
            target = dict(self.target)
            if value is None:
                target["evidence_id"] = None
            else:
                del target["evidence_id"]
            action = self.brain._validate(proposal("submit_idea", target))
            with self.assertRaises(BrainError) as caught:
                self.brain._validate_semantics(action)
            self.assertEqual(caught.exception.code, "brain.target_outside_goal")
        with self.assertRaises(BrainError):
            self.brain._validate(proposal("submit_idea", {**self.target, "evidence_id": 7}))


class IdeaDecisionTest(NativeGraphCase):
    """A plan step the pass leaves to the model is a pending decision there."""

    def setUp(self):
        super().setUp()
        self.repo = self.root.resolve() / "repo"; self.repo.mkdir()
        self.graph.state_root = self.root.resolve()
        self.graph.blobs = BlobStore(self.root / "blobs")

    def left_to_model(self, *responses):
        from agentos import brain_progress
        transport = ScriptedTransport(*responses)
        service = Service(self.graph, {"claude": transport, "other": transport})
        brain = OperatorBrain(service, self.repo)
        idea = self.graph.put_node("Idea", {
            "text": "Ledger-band work", "status": "queued",
            "repository_root": str(self.repo.resolve())}, {"creator": "test"})
        brain.nudge(f"Test the assigned work safely {idea.id}")
        goal = brain._active_intent_node()
        run = brain_progress._Pass(brain, goal, {}, "world")
        run.skip(brain_progress.STEP_PLAN, f"plan:{idea.id}", "ledger_authority_unsupported")
        return brain, transport, idea

    def skip_payload(self):
        from agentos import brain_progress
        return next(node.payload for node in self.graph.nodes_of_type("Event", limit=500)
                    if node.payload.get("kind") == brain_progress.SKIP_KIND)

    def test_sensed_state_lists_the_idea_and_the_skip_is_a_decision(self):
        brain, _, idea = self.left_to_model()
        state, _ = brain.sense()
        self.assertEqual([row["idea_id"] for row in state["idea_decisions"]], [idea.id])
        payload = self.skip_payload()
        self.assertIs(payload["pending_model_decision"], True)
        self.assertIn("pending decision", payload["report"])
        self.assertIn("model turn", payload["report"])
        self.assertNotIn("refus", payload["report"].lower())

    def test_other_skips_and_held_ideas_are_not_listed(self):
        from agentos import brain_progress
        brain, _, idea = self.left_to_model()
        goal = brain._active_intent_node()
        targets = [{"id": idea.id, "type": "Idea", "status": "queued"}]
        held = [{"idea_id": idea.id, "released": False}]
        self.assertEqual(brain_progress.idea_decisions(brain, goal, targets, held), [])
        brain_progress._Pass(brain, goal, {}, "world").skip(
            brain_progress.STEP_PLAN, f"plan:{idea.id}", "capacity_full")
        self.assertEqual(brain_progress.idea_decisions(brain, goal, targets), [])
        self.assertEqual(brain.sense()[0]["idea_decisions"], [])

    def test_prompt_calls_each_entry_a_pending_decision(self):
        brain, transport, idea = self.left_to_model(proposal("report_only"))
        brain.step()
        prompt = transport.calls[0]["prompt"]
        self.assertIn("Each state.idea_decisions entry is a pending decision", prompt)
        self.assertIn("not a settled refusal", prompt)
        self.assertIn("answer it with plan_queued, hold, or a report_only naming the Idea", prompt)
        self.assertIn(idea.id, prompt)

    def test_a_batch_that_ignores_the_idea_is_correctable_feedback(self):
        brain, _, idea = self.left_to_model(proposal("report_only", {"message": "All quiet."}))
        result = brain.step()
        self.assertEqual(result["status"], "correctable")
        self.assertEqual(result["code"], "brain.idea_decision_missing")
        self.assertNotEqual(result.get("report"), "No board action was needed.")
        feedback = next(node.payload for node in self.graph.nodes_of_type("Event", limit=500)
                        if node.payload.get("kind") == "operator_brain.turn_feedback")
        self.assertEqual(feedback["error_code"], "brain.idea_decision_missing")
        self.assertIn(idea.id, json.dumps(feedback["error_detail"]))

    def test_plan_hold_or_a_naming_report_answers_the_idea(self):
        brain, _, idea = self.left_to_model()
        state, digest = brain.sense()
        named = {"world_digest": digest, "mission_actions": [], "actions": [
            proposal("report_only", {"message": f"{idea.id} waits for the owner."})]}
        self.assertEqual(len(brain._validate_batch(named, state, digest)["actions"]), 1)
        for answer in (
                proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"}),
                proposal("hold", {"idea_id": idea.id, "until_mission_id": "m1",
                                  "reason": "after m1"})):
            with self.subTest(action=answer["action"]):
                batch = brain._validate_batch({**named, "actions": [answer]}, state, digest)
                self.assertEqual(batch["actions"][0]["action"], answer["action"])
        with self.assertRaises(BrainError) as caught:
            brain._validate_batch({**named, "actions": [proposal("report_only")]}, state, digest)
        self.assertEqual((caught.exception.code, caught.exception.detail),
                         ("brain.idea_decision_missing", [idea.id]))

    def test_status_brief_names_a_model_decision_not_a_block(self):
        from agentos import brain_progress
        state = {"assignment_targets": [{"id": "i1", "type": "Idea", "status": "queued"}]}
        summary = {"status": "idle", "actions": [], "skipped": [{
            "step": brain_progress.STEP_PLAN, "target_key": "plan:i1",
            "reason": "ledger_authority_unsupported"}]}
        brief = brain_progress.status_brief(state, summary, digest=None, at="now")
        self.assertEqual(brief["next_action"], {"code": "model_decision", "target": "i1"})
        self.assertIn("A model decision is needed on i1", brief["report"])
        self.assertNotIn("Blocked:", brief["report"])
