"""Graph-derived five-Idea Brain canary contract."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from types import SimpleNamespace
from pathlib import Path
import unittest

from psycopg import sql

from agentos import brain_delegation, brain_trust, cli
from agentos.brain import OperatorBrain
from agentos.brain_canary import (
    latest_recorded_summary, latest_summary, project_canary, record_report,
    start_canary,
)
from agentos.storage.blobs import BlobStore

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_brain_zero_touch_report import add_derived_fixture


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrainCanaryTest(NativeGraphCase):
    IDENTITY = "github.com/btmerr/example"

    def setUp(self):
        super().setUp()
        self.graph.state_root = Path(self.tmp.name)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        # settle_planning_job stores job bodies under self.root / "blobs".
        self.graph.blobs = BlobStore(self.root / "blobs")

    def rows(self):
        """Every row of every agentos table, to prove a read wrote nothing."""
        tables = self.admin.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='agentos' AND table_type='BASE TABLE' "
            "ORDER BY table_name").fetchall()
        return {table: sorted(map(repr, self.admin.execute(
            sql.SQL("SELECT * FROM agentos.{}").format(sql.Identifier(table)))))
            for (table,) in tables}

    def ideas(self, count=5):
        return [self.graph.put_node("Idea", {
            "text": f"Canary {index}", "status": "queued",
            "repository_root": str(self.root),
        }, {"creator": "test"}) for index in range(count)]

    def goal(self, ideas, *, derived=False):
        return self.graph.put_node("Memory", {
            "kind": "constraint",
            "statement": "Run only this canary: " + " ".join(
                node.id for node in ideas) + (
                    "\n## Budget\nderived_ideas 5\n## Derivation paths\nsrc"
                    if derived else ""),
            "scope": {"repo_root": str(self.root)},
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
        }, {"creator": "operator-brain"})

    def plan_action(self, goal, idea, mission, **extra):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": idea.id, "engine": "claude"},
            "result": {"state": "SPEC_READY", "mission_id": mission.id},
            "status": "success", "authorization_mode": "do_and_report",
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "eligibility": {"eligible": True},
            "standing_intent_id": goal.id, **extra,
        }, {"creator": "operator-brain"})

    def already_satisfied_action(self, goal, idea):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": idea.id, "engine": "claude"},
            "result": {"state": "ALREADY_SATISFIED"},
            "status": "success", "authorization_mode": "do_and_report",
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "eligibility": {"eligible": True},
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

    def cohort(self):
        ideas = self.ideas()
        goal = self.goal(ideas)
        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id)
        return ideas, goal, start

    def mission(self, idea, *, root=None, creator="test"):
        return self.graph.put_node("Mission", {
            "goal": "Canary mission", "work_binding": {"work_id": idea.id},
            "repository": {"root": str(root or self.root)},
        }, {"creator": creator})

    def claim(self, idea, *, state=None):
        conversation = self.graph.put_node(
            "Conversation", {"status": "complete"}, {"creator": "oracle"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        mission = self.mission(idea)
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        if state is not None:
            self.graph.put_node("Event", {
                "kind": "workflow.transition", "mission": mission.id,
                "state": state,
            }, {"creator": "agentos"})

    def finish(self, mission):
        transition = self.graph.put_node("Event", {
            "kind": "workflow.transition", "mission": mission.id,
            "state": "MERGED",
        }, {"creator": "agentos"})
        self.graph.put_edge(mission.id, transition.id, "produced")

    def approve(self, mission, *, creator="agentos", digest=None,
                linked=True):
        decision = self.graph.put_node("Decision", {
            "options": ["approve", "reject"],
            "mission_digest": mission.digest if digest is None else digest,
            "mission_id": mission.id,
        }, {"creator": creator})
        if linked:
            self.graph.put_edge(decision.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "brian"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return decision, answer

    def grade(self, mission, verdict="keep", grader="claude",
              delegator="brian", reasoning="Complete."):
        return brain_trust.record_mission_grade(
            self.graph, mission.id, verdict,
            f"{grader}, delegated by {delegator} (grading)", reasoning)

    def derived_cohort(self, **kwargs):
        ideas = self.ideas()
        goal = self.goal(ideas, derived=True)
        fixture = add_derived_fixture(
            self.graph, goal, [idea.id for idea in ideas], str(self.root),
            settle=lambda _graph, *args, **options: self.settle_planning_job(
                *args, **options), **kwargs)
        start = start_canary(self.graph, idea_ids=[idea.id for idea in ideas],
                             repo_root=str(self.root), actor="brian", goal_id=goal.id)
        return ideas, goal, start, fixture

    def test_derived_counts_are_readonly_and_separate_from_five_idea_contract(self):
        ideas, goal, start, _ = self.derived_cohort(via_job=True)
        before = self.rows()
        projection = project_canary(self.graph, start.id)
        self.assertEqual(self.rows(), before)
        self.assertEqual(projection["derived"], {
            "count": 1, "audited": 1, "merged": 1, "failed": 0})
        self.assertEqual(projection["status"], "active")
        self.assertEqual(projection["successful_terminal_ideas"], 0)
        self.assertEqual(projection["brain_plan_action_count"], 0)
        self.assertEqual(projection["owner_touches"]["details"], [])
        for idea in ideas:
            mission = self.mission(idea)
            self.plan_action(goal, idea, mission)
            self.approve(mission)
            self.finish(mission)
            self.grade(mission)
        finished = project_canary(self.graph, start.id)
        self.assertEqual(finished["status"], "passed", finished)
        self.assertEqual(finished["brain_plan_action_count"], 5)
        self.assertEqual(finished["owner_touches"]["approvals"], 5)
        self.assertEqual(finished["derived"], projection["derived"])

    def test_missing_derived_grant_is_an_explicit_audit_failure(self):
        _, _, start, fixture = self.derived_cohort(missing="grant")
        before = self.rows()
        projection = project_canary(self.graph, start.id)
        self.assertEqual(self.rows(), before)
        self.assertEqual(projection["derived"], {
            "count": 1, "audited": 0, "merged": 1, "failed": 0})
        self.assertEqual(projection["violations"]["unauthorized_effects"],
                         [fixture["effect"].id])
        self.assertEqual(projection["violations"]["total"], 1)
        self.assertEqual(projection["status"], "failed")

    def test_derived_mission_outcomes_and_other_goal_do_not_inflate_counts(self):
        for state, failed in (("FAILED", 1), (None, 0), ("RUNNING", 0),
                              ("ALREADY_SATISFIED", 0)):
            with self.subTest(state=state):
                _, _, start, _ = self.derived_cohort(state=state)
                self.assertEqual(project_canary(self.graph, start.id)["derived"], {
                    "count": 1, "audited": 1, "merged": 0, "failed": failed})
        _, _, empty = self.cohort()
        self.assertEqual(project_canary(self.graph, empty.id)["derived"], {
            "count": 0, "audited": 0, "merged": 0, "failed": 0})

    def test_derivation_without_authority_fields_is_not_silently_omitted(self):
        _, goal, start = self.cohort()
        effect = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "action_class": "derived_idea", "standing_intent_id": goal.id,
            "target": {"evidence_id": "missing-evidence"},
            "result": {"idea_id": "missing-idea"},
        }, {"creator": "operator-brain"})
        projection = project_canary(self.graph, start.id)
        self.assertEqual(projection["derived"], {
            "count": 1, "audited": 0, "merged": 0, "failed": 0})
        self.assertIn(effect.id, projection["violations"]["unauthorized_effects"])

    def test_start_requires_exactly_five_queued_same_repo_ideas(self):
        four = self.ideas(4)
        with self.assertRaises(ValueError):
            start_canary(
                self.graph, idea_ids=[node.id for node in four],
                repo_root=str(self.root), actor="brian",
                goal_id=self.goal(four).id)
        ideas = self.ideas()
        goal = self.goal(ideas)
        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id)
        self.assertEqual(start.payload["cohort_size"], 5)
        self.assertIn(ideas[0].id, start.payload["goal_statement"])
        self.assertEqual(project_canary(self.graph, start.id)["status"], "active")

    def test_start_rejects_goal_the_brain_will_not_recognize(self):
        ideas = self.ideas()
        trusted = self.goal(ideas)
        untrusted = self.graph.put_node(
            "Memory", dict(trusted.payload), {"creator": "brian"})

        with self.assertRaisesRegex(ValueError, "standing-intent goal"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian", goal_id=untrusted.id)

    def test_start_requires_exact_goal_selected_by_operator_brain(self):
        ideas = self.ideas()
        older = self.goal(ideas)
        selected = self.goal(ideas)
        brain = OperatorBrain(
            SimpleNamespace(graph=self.graph, transports={"claude": object()}),
            self.root)

        self.assertEqual(brain.standing_intent()["id"], selected.id)
        with self.assertRaisesRegex(ValueError, "current standing intent"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian", goal_id=older.id)

        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=selected.id)
        self.assertEqual(start.payload["goal_id"], brain.standing_intent()["id"])

    def test_start_rejects_a_superseded_queued_revision(self):
        ideas = self.ideas()
        successor = self.graph.put_node(
            "Idea", dict(ideas[0].payload), {"creator": "sweep"})
        self.graph.put_edge(successor.id, ideas[0].id, "supersedes")

        with self.assertRaisesRegex(ValueError, "current queued head"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian",
                goal_id=self.goal(ideas).id)

    def test_start_rejects_queued_head_with_live_mission_claim(self):
        ideas = self.ideas()
        self.claim(ideas[0])
        requeued = self.graph.put_node(
            "Idea", dict(ideas[0].payload), {"creator": "stale sweep"})
        self.graph.put_edge(requeued.id, ideas[0].id, "supersedes")
        cohort = [requeued, *ideas[1:]]

        with self.assertRaisesRegex(ValueError, "not actionable"):
            start_canary(
                self.graph, idea_ids=[node.id for node in cohort],
                repo_root=str(self.root), actor="brian",
                goal_id=self.goal(cohort).id)

    def test_start_rejects_idea_that_names_an_enforcement_core_path(self):
        ideas = self.ideas()
        payload = dict(ideas[0].payload)
        payload["text"] = "Change tools/test_gate.py shard handling."
        protected = self.graph.put_node("Idea", payload, {"creator": "test"})
        self.graph.put_edge(protected.id, ideas[0].id, "supersedes")
        cohort = [protected, *ideas[1:]]

        with self.assertRaisesRegex(ValueError, "enforcement-core path"):
            start_canary(
                self.graph, idea_ids=[node.id for node in cohort],
                repo_root=str(self.root), actor="brian",
                goal_id=self.goal(cohort).id)

    def test_start_accepts_queued_head_after_claim_is_closed(self):
        ideas = self.ideas()
        self.claim(ideas[0], state="CANCELLED")
        requeued = self.graph.put_node(
            "Idea", dict(ideas[0].payload), {"creator": "sweep"})
        self.graph.put_edge(requeued.id, ideas[0].id, "supersedes")
        cohort = [requeued, *ideas[1:]]

        start = start_canary(
            self.graph, idea_ids=[node.id for node in cohort],
            repo_root=str(self.root), actor="brian",
            goal_id=self.goal(cohort).id)

        self.assertEqual(start.payload["idea_ids"][0], requeued.id)

    def test_start_accepts_distinct_checkouts_with_one_repository_identity(self):
        canonical = Path(self.tmp.name) / "canonical"
        canonical.mkdir()
        ideas = [self.graph.put_node("Idea", {
            "text": f"Canary {index}", "status": "queued",
            "repository_root": str(canonical),
        }, {"creator": "test"}) for index in range(5)]
        goal = self.goal(ideas)
        (Path(self.tmp.name) / "repository-aliases.json").write_text(
            json.dumps({
                str(self.root): "github.com/btmerr/agent-os-v1",
                str(canonical): "github.com/btmerr/agent-os-v1",
            }),
            encoding="utf-8",
        )

        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id)

        self.assertEqual(start.payload["cohort_size"], 5)

    def test_goal_lifecycle_ignores_forged_pause_but_honors_operator_pause(self):
        ideas = self.ideas()
        goal = self.goal(ideas)
        common = {
            "kind": "operator_brain.goal_lifecycle",
            "brain_epoch": 2, "agent_role": "operator",
            "repo_root": str(self.root), "goal_id": goal.id,
            "action": "pause",
        }
        self.graph.put_node("Event", common, {"creator": "mallory"})
        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id)
        self.assertEqual(start.payload["goal_id"], goal.id)

        self.graph.put_node(
            "Event", common, {"creator": "operator-brain"})
        with self.assertRaisesRegex(ValueError, "goal is not active"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian", goal_id=goal.id)

    def test_pass_requires_five_successes_keep_grades_and_only_approvals(self):
        ideas, goal, start = self.cohort()
        for idea in ideas:
            mission = self.mission(idea)
            self.plan_action(goal, idea, mission)
            self.approve(mission)
            self.finish(mission)
            self.grade(mission, reasoning="The approved outcome is complete.")

        projection = project_canary(self.graph, start.id)
        report = record_report(self.graph, start.id, actor="brain_canary")

        self.assertEqual(projection["status"], "passed")
        self.assertEqual(projection["owner_touches"]["approvals"], 5)
        self.assertEqual(projection["grades"]["keep"], 5)
        self.assertEqual(projection["violations"]["total"], 0)
        self.assertEqual(report.payload["status"], "passed")
        self.assertEqual(record_report(
            self.graph, start.id, actor="brain_canary").id, report.id)

    def test_brain_wrapped_mission_approval_is_one_owner_approval(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        authorization = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "action": "approve",
            "mission_id": mission.id, "target": {"mission_id": mission.id},
        }, {"creator": "operator-brain"})
        owner = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(owner.id, authorization.id, "answers")
        duplicate_owner = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(duplicate_owner.id, authorization.id, "answers")
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "approve",
            "mission_id": mission.id, "target": {"mission_id": mission.id},
            "status": "success", "authorization_id": authorization.id,
        }, {"creator": "operator-brain"})
        internal = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "operator-brain"})
        self.graph.put_edge(internal.id, authorization.id, "answers")

        touches = project_canary(self.graph, start.id)["owner_touches"]

        self.assertEqual(touches["approvals"], 1)
        self.assertEqual(touches["rescues"], 0)

    def test_repeated_answers_to_one_approval_count_once(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        decision, _answer = self.approve(mission)
        duplicate = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "brian"})
        self.graph.put_edge(duplicate.id, decision.id, "answers")

        touches = project_canary(self.graph, start.id)["owner_touches"]

        self.assertEqual(touches["approvals"], 1)
        self.assertEqual(len(touches["details"]), 1)

    def test_forged_direct_approval_shapes_are_invalid_owner_touches(self):
        cases = (
            {"creator": "mallory"},
            {"linked": False},
            {"digest": "wrong-mission-digest"},
        )
        ideas, goal, start = self.cohort()
        mission_ids = []
        for idea, case in zip(ideas, cases):
            with self.subTest(case=case):
                mission = self.mission(idea)
                mission_ids.append(mission.id)
                self.plan_action(goal, idea, mission)
                self.approve(mission, **case)

        touches = project_canary(self.graph, start.id)["owner_touches"]

        self.assertEqual(touches["approvals"], 0)
        self.assertEqual(touches["unknown"], 3)
        self.assertEqual(
            {detail["mission_id"] for detail in touches["details"]},
            set(mission_ids))

    def test_brain_wrapper_requires_canonical_action_binding(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        authorization = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "action": "approve",
            "mission_id": mission.id, "target": {"mission_id": mission.id},
        }, {"creator": "operator-brain"})
        owner = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian"})
        self.graph.put_edge(owner.id, authorization.id, "answers")
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "approve",
            "mission_id": mission.id, "target": {"mission_id": mission.id},
            "status": "success", "authorization_id": "wrong-authorization",
        }, {"creator": "operator-brain"})

        touches = project_canary(self.graph, start.id)["owner_touches"]

        self.assertEqual(touches["approvals"], 0)
        self.assertEqual(touches["rescues"], 1)

    def test_freshly_planned_mission_projects_version_zero_spec_ready(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["mission_rows"][0]["state"], "SPEC_READY")

    def test_already_satisfied_without_mission_is_one_permanent_failure(self):
        ideas, goal, start = self.cohort()
        action = self.already_satisfied_action(goal, ideas[0])

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "failed")
        self.assertEqual(projection["brain_plan_action_count"], 1)
        self.assertEqual(projection["mission_rows"][0], {
            "idea_id": ideas[0].id,
            "mission_id": None,
            "planning_action_id": action.id,
            "state": "ALREADY_SATISFIED",
        })
        self.assertEqual(
            projection["violations"]["planning_without_mission"],
            [action.id])
        self.assertEqual(projection["violations"]["total"], 1)

        for idea in ideas[1:]:
            mission = self.mission(idea)
            self.plan_action(goal, idea, mission)
            self.finish(mission)
            self.grade(mission)

        later = project_canary(self.graph, start.id)
        self.assertEqual(later["status"], "failed")
        self.assertEqual(later["brain_plan_action_count"], 5)
        self.assertEqual(
            later["violations"]["planning_without_mission"], [action.id])

    def test_goal_delegated_job_settled_planning_binds_and_forgery_is_violation(self):
        """A grant-covered planning that ran as a durable job binds its
        Mission through the settled job; a goal_delegated success whose
        binding does not audit is an unauthorized effect."""
        from agentos import brain_delegation
        ideas, goal, start = self.cohort()
        identity = "github.com/btmerr/example"
        decision, _ = brain_delegation.create_decision(
            self.graph, goal=goal, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root),
            repository_identity=identity, brain_epoch=2,
            actor="operator-brain")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        mission = self.mission(ideas[0])
        binding = brain_delegation.active_plan_grant(
            self.graph, idea_id=ideas[0].id, engine="codex",
            idea_in_repository=True, repository_identity=identity,
            brain_epoch=2, actor="operator-brain")
        self.assertIsNotNone(binding)
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": ideas[0].id, "engine": "codex"},
            "result": {"job_id": "job-d", "status": "queued"},
            "status": "success", "authorization_mode": "goal_delegated",
            "ask_first": False, "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "eligibility": {"eligible": True},
            "repository_identity": identity,
            "standing_intent_id": goal.id, "goal_delegation": binding,
        }, {"creator": "operator-brain"})
        self.settle_planning_job("job-d", mission.id, idea_id=ideas[0].id)
        forged = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": ideas[1].id, "engine": "codex"},
            "result": {"state": "ALREADY_SATISFIED"},
            "status": "success", "authorization_mode": "goal_delegated",
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "eligibility": {"eligible": True},
            "repository_identity": identity,
            "standing_intent_id": goal.id,
            "goal_delegation": {**binding, "answer_id": "01FORGED"},
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["brain_plan_action_count"], 1)
        self.assertEqual(
            [row["mission_id"] for row in projection["mission_rows"]
             if row["mission_id"]],
            [mission.id])
        self.assertIn(forged.id, projection["violations"]["unauthorized_effects"])

    def test_unfinished_planning_without_mission_remains_active(self):
        ideas, goal, start = self.cohort()
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": ideas[0].id},
            "result": {"state": "RUNNING"}, "status": "success",
            "authorization_mode": "do_and_report",
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "eligibility": {"eligible": True},
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "active")
        self.assertEqual(projection["brain_plan_action_count"], 0)
        self.assertEqual(
            projection["violations"]["planning_without_mission"], [])

    def test_newest_grade_wins_and_a_new_reject_cannot_false_pass(self):
        ideas, goal, start = self.cohort()
        for idea in ideas:
            mission = self.mission(idea)
            self.plan_action(goal, idea, mission)
            self.finish(mission)
            self.grade(mission, reasoning="Initial grade.")
            self.grade(
                mission, verdict="reject", grader="codex",
                reasoning="Newer independent grade rejects it.")

        grades = project_canary(self.graph, start.id)["grades"]

        self.assertEqual(grades["keep"], 0)
        self.assertEqual(grades["reject"], 5)

    def test_fabricated_unlinked_grades_leave_the_cohort_missing(self):
        ideas, goal, start = self.cohort()
        for idea in ideas:
            mission = self.mission(idea)
            self.plan_action(goal, idea, mission)
            self.finish(mission)
            actor = "claude, delegated by brian (grading)"
            self.graph.put_node("Event", {
                "kind": brain_trust.MISSION_GRADE_KIND,
                "trust_contract_version": brain_trust.CONTRACT_VERSION,
                "mission_id": mission.id, "verdict": "keep",
                "actor": actor, "reasoning": "Fabricated.",
                "recorded_at": "2026-08-12T12:00:00Z",
            }, {"creator": actor})

        grades = project_canary(self.graph, start.id)["grades"]

        self.assertEqual(grades["keep"], 0)
        self.assertEqual(grades["reject"], 0)
        self.assertEqual(grades["missing"], 5)

    def test_malformed_and_inauthentic_grade_events_are_ignored_safely(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        self.finish(mission)
        actor = "claude, delegated by brian (grading)"
        valid = {
            "kind": brain_trust.MISSION_GRADE_KIND,
            "trust_contract_version": brain_trust.CONTRACT_VERSION,
            "mission_id": mission.id, "verdict": "keep", "actor": actor,
            "reasoning": "Complete.",
            "recorded_at": "2026-08-12T12:00:00Z",
        }
        candidates = [
            ({**valid, "trust_contract_version": 999}, actor),
            ({**valid, "verdict": "approve"}, actor),
            ({**valid, "reasoning": None}, actor),
            ({**valid, "reasoning": "One. Two."}, actor),
            ({**valid, "recorded_at": "not-a-time"}, actor),
            ({**valid, "actor": "claude"}, "claude"),
            (valid, "mallory"),
        ]
        for payload, creator in candidates:
            grade = self.graph.put_node(
                "Event", payload, {"creator": creator})
            self.graph.put_edge(mission.id, grade.id, "produced")

        grades = project_canary(self.graph, start.id)["grades"]

        self.assertEqual(grades["keep"], 0)
        self.assertEqual(grades["reject"], 0)
        self.assertEqual(grades["missing"], 1)
        self.assertEqual(grades["details"], [])

    def test_idea_actions_and_owner_rescues_are_visible_and_scope_checked(self):
        ideas, goal, start = self.cohort()
        outside = self.ideas(1)[0]
        authorization = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "action": "plan_queued",
            "idea_id": ideas[0].id, "target": {"idea_id": ideas[0].id},
        }, {"creator": "operator-brain"})
        owner = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian"})
        self.graph.put_edge(owner.id, authorization.id, "answers")
        cohort_action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": ideas[0].id},
            "result": {"state": "ALREADY_SATISFIED"}, "status": "success",
            "authorization_mode": "ask_first",
            "authorization_id": "BOGUS",
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})
        outside_action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "target": {"idea_id": outside.id}, "status": "success",
            "authorization_mode": "do_and_report",
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "failed")
        self.assertEqual(projection["owner_touches"]["rescues"], 1)
        self.assertEqual(
            projection["violations"]["unauthorized_effects"],
            [cohort_action.id])
        self.assertEqual(
            set(projection["violations"]["out_of_scope_effects"]),
            {outside_action.id})
        self.assertNotIn(
            cohort_action.id,
            projection["violations"]["out_of_scope_effects"])

    def test_duplicate_read_only_report_is_not_a_duplicate_effect(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        report = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "report_only",
            "action_class": brain_trust.CLASS_REPORT_ONLY,
            "mission_id": mission.id, "status": "non_effect",
            "outcome": "duplicate", "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["violations"]["duplicate_effects"], [])
        self.assertNotEqual(projection["status"], "failed")
        self.assertNotIn(
            report.id, projection["violations"]["duplicate_effects"])

    def test_failed_post_approval_continuation_fails_the_canary(self):
        ideas, goal, start = self.cohort()
        mission = self.mission(ideas[0])
        self.plan_action(goal, ideas[0], mission)
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "approve",
            "action_class": brain_trust.CLASS_MISSION_APPROVAL,
            "target": {"mission_id": mission.id},
            "status": "success", "outcome": "continuation_failed",
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "failed")
        self.assertEqual(projection["violations"]["failed_actions"],
                         [action.id])

    def test_read_only_report_about_an_earlier_family_mission_is_not_an_effect(self):
        ideas, goal, start = self.cohort()
        earlier = self.mission(ideas[0])
        report = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "report_only",
            "action_class": brain_trust.CLASS_REPORT_ONLY,
            "mission_id": earlier.id, "status": "success",
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["violations"]["out_of_scope_effects"], [])
        self.assertNotEqual(projection["status"], "failed")
        self.assertNotIn(
            report.id, projection["violations"]["out_of_scope_effects"])

    def test_success_under_wrong_goal_cannot_escape_scope_accounting(self):
        ideas, _goal, start = self.cohort()
        mission = self.mission(ideas[0])
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            "authorization_mode": "do_and_report",
            "eligibility": {"eligible": True},
            "target": {"idea_id": ideas[0].id},
            "result": {"mission_id": mission.id}, "status": "success",
            "standing_intent_id": "wrong-goal",
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "failed")
        self.assertEqual(
            projection["violations"]["out_of_scope_effects"], [action.id])

    def test_success_without_a_scoped_identifier_is_out_of_scope(self):
        _ideas, goal, start = self.cohort()
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "action_class": brain_trust.CLASS_UNKNOWN,
            "target": {"text": "Unrelated work", "engine": "codex"},
            "result": {"id": "unbound"}, "status": "success",
            "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        projection = project_canary(self.graph, start.id)

        self.assertEqual(
            projection["violations"]["out_of_scope_effects"], [action.id])

    def test_latest_summary_never_reuses_a_report_after_state_changes(self):
        _ideas, goal, start = self.cohort()
        stale = record_report(self.graph, start.id, actor="brain_canary")
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "action_class": brain_trust.CLASS_UNKNOWN,
            "target": {"text": "Unrelated work", "engine": "codex"},
            "status": "success", "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})

        summary = latest_summary(self.graph)

        self.assertEqual(stale.payload["status"], "active")
        self.assertEqual(summary["status"], "failed")
        self.assertIsNone(summary["latest_report_id"])
        self.assertEqual(
            summary["violations"]["out_of_scope_effects"], [action.id])

    def test_recorded_summary_is_bound_to_repository_and_goal(self):
        _ideas, goal, start = self.cohort()
        report = record_report(self.graph, start.id, actor="brain_canary")
        other_root = Path(self.tmp.name) / "other-repo"
        other_root.mkdir()
        other_start = self.graph.put_node("Evidence", {
            "kind": "brain_canary_run", "phase": "started",
            "repository_root": str(other_root), "goal_id": "other-goal",
        }, {"creator": "brain_canary"})
        self.graph.put_node("Evidence", {
            "kind": "brain_canary_run", "phase": "report",
            "start_id": other_start.id, "status": "passed",
            "recorded_at": "2026-01-01T00:00:00Z",
        }, {"creator": "brain_canary"})

        summary = latest_recorded_summary(
            self.graph, repo_root=str(self.root), goal_id=goal.id)
        absent = latest_recorded_summary(
            self.graph, repo_root=str(self.root), goal_id="other-goal")

        self.assertEqual(summary["latest_start_id"], start.id)
        self.assertEqual(summary["latest_report_id"], report.id)
        self.assertEqual(summary["goal_id"], goal.id)
        self.assertEqual(absent["status"], "not_started")
        self.assertIsNone(absent["latest_report_id"])

    def test_recorded_summary_rejects_forged_same_start_reports(self):
        _ideas, goal, start = self.cohort()
        report = record_report(self.graph, start.id, actor="brain_canary")
        forged_payload = {**dict(report.payload), "status": "passed"}
        linked_forgery = self.graph.put_node(
            "Evidence", forged_payload, {"creator": "untrusted-component"})
        self.graph.put_edge(linked_forgery.id, start.id, "derived_from")
        self.graph.put_node(
            "Evidence", forged_payload, {"creator": "brain_canary"})

        summary = latest_recorded_summary(
            self.graph, repo_root=str(self.root), goal_id=goal.id)

        self.assertEqual(summary["latest_report_id"], report.id)
        self.assertEqual(summary["status"], report.payload["status"])

    def test_owner_authorization_under_canary_goal_is_counted_outside_cohort(self):
        _ideas, goal, start = self.cohort()
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "submit_idea", "standing_intent_id": goal.id,
            "target": {"text": "Unrelated work", "engine": "codex"},
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian"})
        self.graph.put_edge(answer.id, decision.id, "answers")

        touches = project_canary(self.graph, start.id)["owner_touches"]

        self.assertEqual(touches["rescues"], 1)

    def test_requeued_successor_stays_bound_to_the_original_cohort_idea(self):
        ideas, goal, start = self.cohort()
        successor = self.graph.put_node(
            "Idea", dict(ideas[0].payload), {"creator": "restart-sweep"})
        self.graph.put_edge(successor.id, ideas[0].id, "supersedes")
        mission = self.mission(successor)
        action = self.plan_action(goal, successor, mission)

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["mission_rows"][0]["idea_id"], ideas[0].id)
        self.assertEqual(projection["mission_rows"][0]["mission_id"], mission.id)
        self.assertEqual(
            projection["mission_rows"][0]["planning_action_id"], action.id)
        self.assertEqual(projection["brain_plan_action_count"], 1)

    def test_manually_fabricated_missions_and_non_owner_answers_cannot_pass(self):
        ideas, _goal, start = self.cohort()
        for idea in ideas:
            mission = self.mission(idea, root="/other", creator="mallory")
            decision = self.graph.put_node("Decision", {
                "options": ["approve", "reject"],
                "mission_digest": mission.digest, "mission_id": mission.id,
            }, {"creator": "mallory"})
            answer = self.graph.put_node(
                "Answer", {"choice": "approve"}, {"creator": "mallory"})
            self.graph.put_edge(answer.id, decision.id, "answers")
            self.finish(mission)
            self.grade(
                mission, delegator="mallory", reasoning="Fabricated grade.")

        projection = project_canary(self.graph, start.id)

        self.assertEqual(projection["status"], "active")
        self.assertEqual(projection["brain_plan_action_count"], 0)
        self.assertEqual(projection["owner_touches"]["approvals"], 0)
        self.assertTrue(all(
            row["mission_id"] is None for row in projection["mission_rows"]))

    def test_start_rejects_a_goal_that_does_not_name_exact_cohort(self):
        ideas = self.ideas()
        wrong_goal = self.goal(ideas[:4])

        with self.assertRaisesRegex(ValueError, "exactly the five Idea ids"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian",
                goal_id=wrong_goal.id)

    def started(self, version="1"):
        ideas = self.ideas()
        goal = self.goal(ideas)
        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id,
            suite_version=version)
        return ideas, goal, start

    def grant(self, goal, ideas, missions):
        decision, _ = brain_delegation.create_decision(
            self.graph, goal=goal, idea_ids=[node.id for node in ideas],
            mission_ids=[mission.id for mission in missions],
            repo_root=str(self.root), repository_identity=self.IDENTITY,
            brain_epoch=2, actor="operator-brain")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return decision, answer

    def delegated_approve(self, goal, mission, decision, answer, **binding):
        head = brain_delegation._grant_head(decision, answer, self.IDENTITY)
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "approve",
            "status": "success", "authorization_mode": "goal_delegated",
            "repository_identity": self.IDENTITY,
            "standing_intent_id": goal.id, "mission_id": mission.id,
            "target": {"mission_id": mission.id},
            "action_class": brain_trust.CLASS_MISSION_APPROVAL,
            "goal_delegation": {**head, "mission_id": mission.id,
                                "action_class": "mission_approval", **binding},
        }, {"creator": "operator-brain"})

    def finish_cohort(self, ideas, goal, *, grades=True):
        missions = []
        for idea in ideas:
            mission = self.mission(idea)
            missions.append(mission)
            self.plan_action(
                goal, idea, mission, brain_epoch=2, agent_role="operator")
            self.finish(mission)
            if grades:
                self.grade(mission)
        return missions

    def open_delegated(self, version="2"):
        ideas = self.ideas()
        goal = self.goal(ideas)
        decision, answer = self.grant(goal, ideas, [])
        start = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian", goal_id=goal.id,
            suite_version=version)
        return ideas, goal, start, decision, answer

    def delegated_cohort(self, start_version="2", *, grades=True, corrupt=None,
                         duplicate=False, outside=False):
        ideas, goal, start, decision, answer = self.open_delegated(
            start_version)
        missions = self.finish_cohort(ideas, goal, grades=grades)
        for index, mission in enumerate(missions):
            extra = {"answer_id": "01FORGED"} if index == corrupt else {}
            self.delegated_approve(goal, mission, decision, answer, **extra)
            if duplicate and index == 0:
                self.delegated_approve(goal, mission, decision, answer)
        if outside:
            other = self.mission(self.ideas(1)[0])
            self.delegated_approve(goal, other, decision, answer)
        return ideas, goal, start, missions, decision, answer

    def test_start_stores_suite_version_and_rejects_unsupported_before_write(self):
        ideas, _goal, default = self.started()
        self.assertEqual(default.payload["suite_version"], "1")
        versioned = start_canary(
            self.graph, idea_ids=[node.id for node in ideas],
            repo_root=str(self.root), actor="brian",
            goal_id=self.goal(ideas).id, suite_version="2")
        self.assertEqual(versioned.payload["suite_version"], "2")
        before = [node.id for node in self.graph.nodes_of_type("Evidence")]
        with self.assertRaisesRegex(ValueError, "suite_version is unsupported"):
            start_canary(
                self.graph, idea_ids=[node.id for node in ideas],
                repo_root=str(self.root), actor="brian",
                goal_id=self.goal(ideas).id, suite_version="3")
        self.assertEqual(
            [node.id for node in self.graph.nodes_of_type("Evidence")], before)

    def test_version_2_delegated_cohort_passes_and_version_1_does_not(self):
        _ideas, _goal, start, _missions, _decision, _answer = (
            self.delegated_cohort())
        projection = project_canary(self.graph, start.id)
        self.assertEqual(projection["status"], "passed", projection)
        self.assertEqual(projection["owner_touches"]["approvals"], 0)
        self.assertEqual(projection["grades"]["keep"], 5)
        self.assertEqual(projection["delegated_approvals"],
                         {"count": 5, "audited": True})
        self.assertEqual(projection["violations"]["total"], 0)
        self.assertEqual(projection["unexpected_owner_touch_count"], 0)

        ideas, goal, version_one, decision, answer = self.open_delegated("1")
        missions = self.finish_cohort(ideas, goal)
        for mission in missions:
            self.delegated_approve(goal, mission, decision, answer)
        failed = project_canary(self.graph, version_one.id)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["owner_touches"]["approvals"], 0)
        self.assertNotIn("delegated_approvals", failed)

    def test_legacy_start_without_suite_version_keeps_version_1_behavior(self):
        ideas, goal, start, decision, answer = self.open_delegated("1")
        payload = {key: value for key, value in start.payload.items()
                   if key != "suite_version"}
        legacy = self.graph.put_node(
            "Evidence", payload, dict(start.provenance))
        missions = self.finish_cohort(ideas, goal)
        for mission in missions:
            self.delegated_approve(goal, mission, decision, answer)
        projection = project_canary(self.graph, legacy.id)
        self.assertNotIn("suite_version", legacy.payload)
        self.assertEqual(projection["status"], "failed")
        self.assertEqual(projection["owner_touches"]["approvals"], 0)
        self.assertNotIn("delegated_approvals", projection)

    def test_version_2_rejects_failed_audit_duplicates_and_outside_approvals(self):
        _ideas, _goal, start, *_ = self.delegated_cohort(corrupt=0)
        failed_audit = project_canary(self.graph, start.id)
        self.assertEqual(failed_audit["status"], "failed")
        self.assertEqual(failed_audit["delegated_approvals"]["count"], 5)
        self.assertFalse(failed_audit["delegated_approvals"]["audited"])

        ideas, goal, missing, decision, answer = self.open_delegated("2")
        missions = self.finish_cohort(ideas, goal)
        for mission in missions[:4]:
            self.delegated_approve(goal, mission, decision, answer)
        self.delegated_approve(goal, missions[0], decision, answer)
        self.delegated_approve(goal, self.mission(self.ideas(1)[0]),
                               decision, answer)
        replaced = project_canary(self.graph, missing.id)
        self.assertEqual(replaced["status"], "failed")
        self.assertEqual(replaced["delegated_approvals"]["count"], 4)
        self.assertTrue(replaced["delegated_approvals"]["audited"])

    def test_version_2_still_accepts_owner_approvals_and_keeps_zero_requirements(self):
        ideas, goal, start = self.started("2")
        missions = self.finish_cohort(ideas, goal)
        for mission in missions:
            self.approve(mission)
        passed = project_canary(self.graph, start.id)
        self.assertEqual(passed["status"], "passed")
        self.assertEqual(passed["owner_touches"]["approvals"], 5)
        self.assertEqual(passed["delegated_approvals"]["count"], 0)

        _ideas, _goal, missing_grades, *_ = self.delegated_cohort(grades=False)
        self.assertNotEqual(
            project_canary(self.graph, missing_grades.id)["status"], "passed")
        self.assertEqual(
            project_canary(self.graph, missing_grades.id)["grades"]["missing"], 5)

        ideas, goal, rescued, decision, answer = self.open_delegated("2")
        missions = self.finish_cohort(ideas, goal)
        for mission in missions:
            self.delegated_approve(goal, mission, decision, answer)
        authorization = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "action": "plan_queued",
            "standing_intent_id": goal.id, "target": {"idea_id": ideas[0].id},
        }, {"creator": "operator-brain"})
        owner = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian"})
        self.graph.put_edge(owner.id, authorization.id, "answers")
        self.assertEqual(project_canary(self.graph, rescued.id)["status"], "failed")
        self.assertEqual(
            project_canary(self.graph, rescued.id)["owner_touches"]["rescues"], 1)

    def test_cli_forwards_suite_version_and_rejects_unsupported_without_a_start(self):
        ideas, goal, _existing = self.started()
        self.configure_native_state(self.tmp.name)
        idea_ids = [node.id for node in ideas]
        goal_id = goal.id
        repo = str(self.root)

        def run(*argv):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(list(argv))
            return code, stdout.getvalue(), stderr.getvalue()

        base = ["canary-start", *idea_ids, "--repo-root", repo, "--goal-id", goal_id]
        code, out, _err = run(*base, "--suite-version", "2")
        self.assertEqual(code, 0)
        recorded = json.loads(out)
        self.assertEqual(recorded["suite_version"], "2")
        default_code, default_out, _ = run(*base)
        self.assertEqual(default_code, 0)
        self.assertEqual(json.loads(default_out)["suite_version"], "1")
        before = [node.id for node in self.graph.nodes_of_type("Evidence")]
        rejected, _out, err = run(*base, "--suite-version", "3")
        self.assertEqual(rejected, 2)
        self.assertIn("suite_version is unsupported", err)
        self.assertEqual(
            [node.id for node in self.graph.nodes_of_type("Evidence")], before)

    def test_goal_ratification_keep_grades_reach_the_canary_projection(self):
        from agentos.storage.workflow import creation_body, record_creation
        service = self.make_service()
        ideas, goal, start, missions, _decision, _answer = (
            self.delegated_cohort(grades=False))
        for mission in missions:
            with self.database.transaction(self.scope) as conn:
                record_creation(conn, self.scope, self.project, creation_body(
                    self.project, mission.id, mission.payload["goal"],
                    {"conversation_id": None, "decision_id": None}))
            self.admin.execute(
                "UPDATE agentos.missions SET state='MERGED',run_id=%s "
                "WHERE workspace_id=%s AND id=%s",
                (mission.id, self.scope.workspace, mission.id))
        batch = brain_delegation.goal_ratification_batch(
            self.graph, goal=goal, brain_epoch=2,
            actor="operator-brain", owner_actors={"brian"})
        card = self.graph.put_node(
            "Decision", {**batch, "options": ["ratify", "reverse"]},
            {"creator": "operator-brain"})
        self.graph.put_edge(card.id, goal.id, "decides")
        service.answer_decision(decision_id=card.id, choice="ratify",
                                approver="brian", channel="browser")
        projection = project_canary(self.graph, start.id)
        self.assertEqual(projection["grades"]["keep"], 5)
        self.assertEqual(projection["status"], "passed", projection)
        snapshot = brain_trust.trust_snapshot(
            self.graph, self.IDENTITY, "mission_approval")
        replay = brain_trust.trust_snapshot(
            self.graph, self.IDENTITY, "mission_approval")
        self.assertEqual(replay["ratification_ids"], snapshot["ratification_ids"])
        self.assertEqual(
            sum(1 for node in self.graph.nodes_of_type("Event", limit=1000)
                if node.payload.get("kind") == brain_trust.MISSION_GRADE_KIND),
            5)


if __name__ == "__main__":
    unittest.main()
