"""Focused dependency declaration validation and resolution regressions."""

from dataclasses import replace
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import approval_binding, brain_autopilot, brain_delegation
from agentos import brain_trust, delegations, gate_reissue, policy
from agentos.goal_contract import parse_goal_contract
# tools/postgres_delegation_proof.py patches this module's
# settle_planning_job name, and test_brain_trust patches make_service, so
# the names stay although no test here builds a SQLite graph.
from agentos.idea_queue import IdeaQueue
from agentos.service import MissionService, ServiceError

try:
    from factories import (
        NativeGraphCase, make_service, settle_planning_job)
except ImportError:
    from tests.factories import (
        NativeGraphCase, make_service, settle_planning_job)
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class NativeRows:
    """Mission rows, planning jobs, and states on the native fixture database."""

    def refuse_sqlite(self):
        # Per test, not per module: modules that import these builders may
        # still build a SQLite graph in other classes.
        self.addCleanup(refuse_sqlite_graph())

    def mission_row(self, mission_id, state, *, run_id=None):
        from agentos.storage.workflow import creation_body, record_creation
        goal = self.graph.require(mission_id).payload.get("goal") or "fixture mission"
        with self.database.transaction(self.scope) as conn:
            record_creation(conn, self.scope, self.project, creation_body(
                self.project, mission_id, goal, {"conversation_id": None, "decision_id": None}))
        self.set_mission_state(mission_id, state, run_id=run_id)

    def set_mission_state(self, mission_id, state, *, run_id=None):
        self.admin.execute(
            "UPDATE agentos.missions SET state=%s,run_id=coalesce(%s,run_id) "
            "WHERE workspace_id=%s AND id=%s", (state, run_id, self.scope.workspace, mission_id))

    def blobs(self):
        from agentos.storage.blobs import BlobStore
        return BlobStore(self.root / "blobs")

    def planning_job(self, job_id, mission_id, *, status="done", idea_id=None,
                     kind="plan_queued_idea"):
        from agentos.storage.jobs import JobStore
        jobs = JobStore(self.database, self.blobs())
        jobs.accept(self.scope, self.project, job_id=job_id, kind=kind,
                    request={"idea_id": idea_id} if idea_id else {})
        if status == "queued":
            return
        claim = jobs.claim(self.scope, self.project, job_id, expected_version=0)
        if status == "running":
            return
        if status == "error":
            jobs.finish(self.scope, self.project, job_id, claim["token"], error_code="fixture.failed")
        else:
            jobs.finish(self.scope, self.project, job_id, claim["token"],
                        result={"mission_id": mission_id})

    def write_position(self):
        """The workspace's graph and journal heads; any write moves them."""
        return tuple(tuple(row) for table in ("graph_heads", "journal_heads")
                     for row in self.admin.execute(
                         f"SELECT * FROM agentos.{table} WHERE workspace_id=%s",
                         (self.scope.workspace,)).fetchall())


class CorrectiveReplyEffectTest(unittest.TestCase):
    def deliver(self, mode, message, provenance):
        conversation = SimpleNamespace(id='conversation-head', payload={'engine': 'codex'})
        graph = SimpleNamespace(head_of=mock.Mock(return_value=conversation))
        jobs = SimpleNamespace(submit=mock.Mock(return_value='reply-job'))
        service = SimpleNamespace(reply=mock.Mock(return_value={'status': 'replied'}))
        brain = SimpleNamespace(graph=graph, jobs=None if mode == 'no_jobs' else jobs,
                                service=service, actor='operator-brain')
        target = {'conversation_id': 'conversation', 'message': message}
        controls = {'expected_conversation_id': 'conversation-head'} if mode == 'job' else {}
        target.update(controls)
        original = dict(target)
        result = brain_autopilot.reply_effect(brain, target, provenance)
        self.assertEqual(target, original)
        if mode == 'job':
            self.assertEqual(result, {'job_id': 'reply-job', 'status': 'queued'})
            service.reply.assert_not_called()
            submitted = jobs.submit.call_args.kwargs
            request = submitted['request']
            self.assertEqual(request['conversation_id'], conversation.id)
            self.assertEqual(request['expected_conversation_id'], controls['expected_conversation_id'])
            self.assertEqual(submitted['meta']['message'], request['message'])
        else:
            self.assertEqual(result, {'status': 'replied'})
            jobs.submit.assert_not_called()
            request = service.reply.call_args.kwargs
            self.assertEqual(request['conversation_id'], target['conversation_id'])
        self.assertEqual(request['actor'], brain.actor)
        return request['message']

    def test_draft_ready_corrective_reply_carries_gate_instruction_once(self):
        provenance = {'action_class': brain_trust.CLASS_CORRECTIVE_REPLY,
                      'goal_delegation': {'mission_state': 'DRAFT_READY', 'mission_id': 'build'}}
        instruction = gate_reissue.NO_NEW_CRITERIA
        for mode in ('no_jobs', 'inline', 'job'):
            for message in ('Correct the failing check.', f'Correct the failing check.\n\n{instruction}'):
                with self.subTest(mode=mode, message=message):
                    delivered = self.deliver(mode, message, provenance)
                    self.assertEqual(delivered, f'Correct the failing check.\n\n{instruction}')
                    self.assertEqual(delivered.count(instruction), 1)

    def test_ordinary_reply_text_is_unchanged(self):
        for mode in ('no_jobs', 'inline', 'job'):
            for binding in (None, {'mission_state': 'DRAFT_READY'}):
                with self.subTest(mode=mode, binding=binding):
                    message = '  Keep this ordinary reply exactly.\n'
                    self.assertEqual(self.deliver(mode, message, {
                        'action_class': brain_trust.CLASS_UNKNOWN, 'goal_delegation': binding}), message)

    def test_other_corrective_reply_text_is_unchanged(self):
        for mode in ('no_jobs', 'inline', 'job'):
            for binding in (None, {'mission_state': 'SPEC_READY'}, {'mission_state': 'FAILED'}):
                with self.subTest(mode=mode, binding=binding):
                    message = '  Correct this spec exactly.\n'
                    self.assertEqual(self.deliver(mode, message, {
                        'action_class': brain_trust.CLASS_CORRECTIVE_REPLY,
                        'goal_delegation': binding}), message)


class DependencyDeclarationTest(NativeRows, NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.refuse_sqlite()
        self.service = MissionService.__new__(MissionService)
        self.service.graph = self.graph
        self.service.idea_queue = IdeaQueue(
            self.graph, mission_row=self.service._maybe_mission_row)

    def _idea(self, text):
        return self.graph.put_node(
            "Idea", {"text": text, "status": "queued"},
            {"creator": "test"})

    def test_queue_rejects_singular_dependency_heading_and_names_line(self):
        text = "Ship follow-up\n\n## Dependency\nWP 3.1"

        with self.assertRaises(ServiceError) as raised:
            self.service.queue_idea(text, "/repo", "test")

        self.assertEqual(raised.exception.code, "idea.dependencies_invalid")
        self.assertEqual(raised.exception.detail["lines"], [
            {"line_number": 3, "line": "## Dependency"},
        ])
        self.assertEqual(self.graph.nodes_of_type("Idea"), [])

    def test_queue_rejects_every_bulleted_or_prose_laden_entry_line(self):
        text = (
            "Ship follow-up\n\n## Dependencies\n"
            "- WP 3.1\nWP 3.2 must land first")

        with self.assertRaises(ServiceError) as raised:
            self.service.queue_idea(text, "/repo", "test")

        self.assertEqual(raised.exception.detail["lines"], [
            {"line_number": 4, "line": "- WP 3.1"},
            {"line_number": 5, "line": "WP 3.2 must land first"},
        ])

    def test_legacy_malformed_entry_is_typed_and_preserves_original(self):
        idea = self._idea(
            "Ship follow-up\n\n## Dependencies\n- WP 3.1")

        findings = brain_delegation.unmet_dependencies(self.graph, idea)

        self.assertEqual(findings, [{
            "type": "unparseable_entry",
            "entry": "- WP 3.1",
            "line": "- WP 3.1",
            "line_number": 4,
            "reason": (
                "entry is not an exact live Idea or Mission ID or a WP label"),
        }])

    def test_malformed_legacy_entry_cannot_fall_back_to_declaring_idea(self):
        idea = self._idea(
            "WP 8.4 follow-up\n\n## Dependencies\nWP 8.4 follow-up")

        findings = brain_delegation.unmet_dependencies(self.graph, idea)

        self.assertEqual(findings[0]["type"], "unparseable_entry")
        self.assertNotIn("node_id", findings[0])

    def test_exact_live_idea_and_mission_ids_keep_resolving(self):
        predecessor = self._idea("Shared base")
        mission = self.graph.put_node(
            "Mission", {"goal": "Shared mission", "state": "SPEC_READY"},
            {"creator": "test"})
        dependent = self._idea(
            "Ship follow-up\n\n## Dependencies\n"
            f"{predecessor.id}, `{mission.id}`")

        findings = brain_delegation.unmet_dependencies(self.graph, dependent)

        self.assertEqual(
            [(item["node_id"], item["node_type"]) for item in findings],
            [(predecessor.id, "Idea"), (mission.id, "Mission")])

    def test_unique_wp_label_uses_constrained_fallback(self):
        predecessor = self._idea("WP 3.1 — build the shared base")
        dependent = self._idea(
            "WP 9.2 — ship follow-up\n\n## Dependencies\nWP 3.1")

        findings = brain_delegation.unmet_dependencies(self.graph, dependent)

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["node_id"], predecessor.id)
        self.assertEqual(findings[0]["entry"], "WP 3.1")


class RetiredDependencyLandingTest(NativeRows, NativeGraphCase):
    """2026-11-02: queue grooming dropped E19, E26, E27 and E23 because their
    retired dependencies cited delivery (or a re-queue) only in free text."""

    E20_REASON = ("Delivered by mission 01M5ZNGN7VMTFGATAAWBW16RTK (PR 1300, "
                  "merged 2026-10-27T22:25Z): the proof-of-value path is live.")
    E15_REASON = ("Shipped: containers/core and agentos/core_supervisor.py run "
                  "the core on Fly since 2026-10-10.")
    E22_REASON = ("Re-queued as a fresh idea {successor} after its planning "
                  "attempts ran out on correction loops fixed in 3f1eaa1f.")

    def setUp(self):
        super().setUp()
        self.refuse_sqlite()
        self.make_service()

    def _idea(self, text):
        return self.graph.put_node(
            "Idea", {"text": text, "status": "queued"}, {"creator": "test"})

    def _retire(self, idea, reason, **extra):
        retired = self.graph.put_node("Idea", {
            **idea.payload, "status": "retired", "retirement_reason": reason,
            **extra}, {"creator": "test"})
        self.graph.put_edge(retired.id, idea.id, "supersedes")
        return retired

    def _dependent(self, dependency):
        return self._idea(f"Follow-up\n\n## Dependencies\n{dependency.id}")

    def _merge_mission_for(self, idea):
        mission = self.graph.put_node(
            "Mission", {"goal": "build", "work_binding": {"work_id": idea.id}},
            {"creator": "test"})
        self.mission_row(mission.id, "MERGED", run_id=mission.id)

    def test_operator_delivery_reasons_count_as_landed(self):
        reasons = (
            self.E20_REASON, self.E15_REASON,
            "Already delivered on main.", "delivered by the setup rework",
            "Work reached MERGED on 2026-10-30.",
            "Recorded in merge memory for mission 01M5ZNGN7VMTFGATAAWBW16RTK.",
            "Closed: PR #1300 covers it.", "Closed: done in PR1300.",
            "See https://github.com/btmerr/agent-os-v1/pull/1300 for the change.",
            "Landed in 3f1eaa1f on main.", f"Landed as {'ab12' * 10}.",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                dependency = self._idea("Base work")
                self._retire(dependency, reason)
                dependent = self._dependent(dependency)
                self.assertEqual(
                    brain_delegation.unmet_dependencies(self.graph, dependent), [])
                self.assertEqual(
                    brain_delegation.dead_dependencies(self.graph, dependent), [])

    def test_reasons_without_delivery_evidence_stay_dead(self):
        reasons = (
            "Parked by owner", "obsolete", "owner dropped it",
            "Not delivered; PR #1300 was closed unmerged.",
            "PR 1300 was never merged.", "Parked until 20261201.",
            "Superseded by a different design.",
            "Re-queued as a fresh idea after its planning attempts ran out "
            "on correction loops fixed in 3f1eaa1f.",
            "Deliverable dropped by owner.",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                dependency = self._idea("Base work")
                retired = self._retire(dependency, reason)
                dependent = self._dependent(dependency)
                dead = brain_delegation.dead_dependencies(self.graph, dependent)
                self.assertEqual(len(dead), 1)
                self.assertEqual(dead[0]["retired_id"], retired.id)
                self.assertEqual(dead[0]["retired_reason"], reason)
                self.assertIn("retired without landing evidence", dead[0]["reason"])

    def test_retired_reason_in_finding_is_cut_to_200_characters(self):
        dependency = self._idea("Base work")
        self._retire(dependency, "obsolete " + "x" * 300)
        dead = brain_delegation.dead_dependencies(
            self.graph, self._dependent(dependency))
        self.assertEqual(dead[0]["retired_reason"], ("obsolete " + "x" * 300)[:200])

    def test_structured_evidence_and_merged_family_count_as_landed(self):
        by_evidence = self._idea("Evidence base")
        self._retire(by_evidence, "obsolete", retirement_evidence=["path a.py"])
        by_mission = self._idea("Mission base")
        self._retire(by_mission, "obsolete")
        self._merge_mission_for(by_mission)
        for dependency in (by_evidence, by_mission):
            dependent = self._dependent(dependency)
            self.assertEqual(
                brain_delegation.unmet_dependencies(self.graph, dependent), [])

    def test_a_partly_delivered_dependency_waits_until_every_requirement_ships(self):
        requirements = [{"id": "R1", "text": "lists"}, {"id": "R2", "text": "shows"}]
        dependency = self._idea("Base work")
        self._merge_mission_for(dependency)
        partly = self.graph.put_node("Idea", {
            **dependency.payload, "requirements": requirements,
            "delivered_requirements": ["R1"], "open_requirements": ["R2"]},
            {"creator": "agentos"})
        self.graph.put_edge(partly.id, dependency.id, "supersedes")
        dependent = self._dependent(dependency)
        self.assertEqual([item["node_id"] for item in brain_delegation.unmet_dependencies(
            self.graph, dependent)], [dependency.id])
        self._retire(partly, "mission reached MERGED: all requirements delivered")
        self.assertEqual(brain_delegation.unmet_dependencies(self.graph, dependent), [])

    def test_requeued_dependency_waits_for_a_live_successor(self):
        """E23: E22 was re-queued as a fresh Idea with no supersedes edge."""
        successor = self._idea("Install, readiness and first verified result")
        dependency = self._idea("E22 original")
        self._retire(dependency, self.E22_REASON.format(successor=successor.id))
        dependent = self._dependent(dependency)

        unmet = brain_delegation.unmet_dependencies(self.graph, dependent)

        self.assertEqual([item["node_id"] for item in unmet], [dependency.id])
        self.assertIn("re-queued", unmet[0]["reason"])
        self.assertEqual(
            brain_delegation.dead_dependencies(self.graph, dependent), [])

    def test_requeued_dependency_is_met_when_the_successor_lands(self):
        merged = self._idea("Successor merged")
        self._merge_mission_for(merged)
        delivered = self._idea("Successor delivered")
        self._retire(delivered, self.E15_REASON)
        for successor in (merged, delivered):
            dependency = self._idea("E22 original")
            self._retire(dependency, self.E22_REASON.format(successor=successor.id))
            dependent = self._dependent(dependency)
            self.assertEqual(
                brain_delegation.unmet_dependencies(self.graph, dependent), [])

    def test_requeued_dependency_is_dead_only_when_the_successor_is_dead(self):
        successor = self._idea("Successor")
        self._retire(successor, "Parked by owner")
        dependency = self._idea("E22 original")
        reason = f"Superseded by {successor.id}; owner parked the line."
        retired = self._retire(dependency, reason)

        dead = brain_delegation.dead_dependencies(
            self.graph, self._dependent(dependency))

        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0]["retired_id"], retired.id)
        self.assertEqual(dead[0]["retired_reason"], reason)

    def test_successor_chain_with_a_cycle_ends_dead(self):
        first, second = self._idea("First"), self._idea("Second")
        self._retire(first, f"Superseded by {second.id}")
        self._retire(second, f"Superseded by {first.id}")
        self.assertEqual(len(brain_delegation.dead_dependencies(
            self.graph, self._dependent(first))), 1)

    def test_dead_dependency_groom_reason_is_never_landing_or_requeue(self):
        live = self._idea("Live")
        dependency = self._idea("Groomed")
        self._retire(dependency, (
            f"{brain_delegation._DEPENDENCY_DEAD_PREFIX}: 01M3SYPPJBYHXYKZWWK8P87GQG; "
            "01M3SYPPJBYHXYKZWWK8P87GQG was retired with reason \"Superseded "
            f"by {live.id}; fixed in 3f1eaa1f, PR 1300\"; re-queue the "
            "dependency or drop the Dependencies entry"))
        self.assertEqual(len(brain_delegation.dead_dependencies(
            self.graph, self._dependent(dependency))), 1)


class GrantFixture:
    """Goal, grant, and effect builders shared by the delegation suites
    (exact scope here, repository scope in test_brain_autopilot). The
    native case it is mixed into owns the graph: NativeGrantFixture here."""

    ACTOR = "operator-brain"
    IDENTITY = "github.com/btmerr/example"

    def setUp(self):
        # Builders only. test_brain_trust patches this name.
        super().setUp()

    def _idea(self, text="Ship the tool", **payload):
        return self.graph.put_node(
            "Idea", {"text": text, "status": "queued", **payload},
            {"creator": "test"})

    def _mission(self, **payload):
        return self.graph.put_node(
            "Mission", {"goal": "build", "state": "RECOVERY_REQUIRED",
                        "writable_paths": ["src/tool.py"], **payload},
            {"creator": "test"})

    def _goal(self, statement="Complete the named work"):
        return self.graph.put_node("Memory", {
            "statement": statement, "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
            "scope": {"repo_root": "/repo"},
        }, {"creator": self.ACTOR})

    def _grant(self, goal, *, idea_ids=(), mission_ids=(), answered=True,
               scope_kind=brain_delegation.SCOPE_EXACT, protected_paths=False,
               decision_mode=brain_delegation.SUPERVISED):
        decision, _ = brain_delegation.create_decision(
            self.graph, goal=goal, idea_ids=list(idea_ids),
            mission_ids=list(mission_ids), scope_kind=scope_kind,
            repo_root="/repo", repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR, protected_paths=protected_paths,
            decision_mode=decision_mode)
        if answered:
            self._authorize(decision)
        return decision

    def _authorize(self, decision, *, creator="brian", choice="authorize",
                   channel="browser"):
        answer = self.graph.put_node(
            "Answer", {"choice": choice, "approver": creator},
            {"creator": creator, **({"channel": channel} if channel else {})})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return answer

    def _plan_event(self, goal, idea, result):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": 2,
            "agent_role": "operator", "action": "plan_queued",
            "status": "success", "standing_intent_id": goal.id,
            "target": {"idea_id": idea.id, "engine": "codex"},
            "result": result,
        }, {"creator": self.ACTOR})

    def _diagnosis(self, mission, *, action="retry_pipeline", budget=1,
                   creator=None):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "mission_id": mission.id, "failure_class": "receipt_invalid",
            "disposition": action, "summary": "retry once",
            "evidence": {}, "blockers": [], "remediation_weight": None,
            "proposed_action": {"action": action,
                                "target": {"mission_id": mission.id}},
            "budget_limit": budget, "digest": "sha256:diag",
        }, {"creator": creator or self.ACTOR})

    def _plan_kwargs(self, idea, **overrides):
        return {
            "idea_id": idea.id, "engine": "codex", "idea_in_repository": True,
            "repository_identity": self.IDENTITY, "brain_epoch": 2,
            "actor": self.ACTOR, **overrides}

    def _retry_kwargs(self, mission, diagnosis, **overrides):
        return {
            "action": "retry_pipeline", "mission_id": mission.id,
            "mission_version": "sha256:v1", "world_digest": "sha256:w1",
            "mission_state": "RECOVERY_REQUIRED",
            "diagnosis_id": diagnosis.id, "diagnosis_digest": "sha256:diag",
            "attempts_consumed": 0, "repository_identity": self.IDENTITY,
            "brain_epoch": 2, "actor": self.ACTOR, **overrides}

    def _delegated_plan_event(self, goal, idea, binding, **override):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "status": "success", "authorization_mode": "goal_delegated",
            "ask_first": False, "action_class": "plan_queued",
            "repository_identity": self.IDENTITY,
            "standing_intent_id": goal.id,
            "target": {"idea_id": idea.id, "engine": "codex"},
            "result": {"job_id": "job-a", "status": "queued"},
            "goal_delegation": dict(binding), **override,
        }, {"creator": self.ACTOR})


class NativeGrantFixture(NativeRows, GrantFixture, NativeGraphCase):
    """GrantFixture's builders on the native graph."""

    def setUp(self):
        NativeGraphCase.setUp(self)
        self.refuse_sqlite()
        # Settled planning results are read through the job blobs.
        self.graph.blobs = self.blobs()

    def tearDown(self):
        NativeGraphCase.tearDown(self)

    def _settle_job(self, job_id, mission_id, *, status="done", idea=None, kind="plan_queued_idea"):
        self.planning_job(job_id, mission_id, status=status, kind=kind,
                          idea_id=idea.id if idea is not None else None)


class SystemReplyClaimTest(NativeRows, NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.refuse_sqlite()
        self.service = self.make_service()

    def request(self, kind, **fields):
        mission = self.graph.put_node("Mission", {"goal": "Build"}, {"creator": "test"})
        self.mission_row(mission.id, "DRAFT_READY")
        conversation = self.graph.put_node("Conversation", {}, {"creator": "test"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        source = mission
        if kind in gate_reissue.METHODS:
            source = self.graph.put_node("Run", {}, {"creator": "test"})
            self.graph.put_edge(mission.id, source.id, "executed_as")
        marker = self.graph.put_node("Event", {
            "kind": kind, "mission_id": mission.id, "job_id": "system-reply",
            "conversation_id": conversation.id, **fields,
        }, {"creator": "agentos"})
        self.graph.put_edge(source.id, marker.id, "produced")
        return mission, marker

    def claim(self, mission, job, action="reply"):
        def read_job(graph, job_id):
            self.assertIs(graph, self.graph)
            self.assertTrue(self.graph.database.transaction_active,
                            "lookup must run inside the claim transaction")
            self.assertEqual(job_id, "system-reply")
            return job
        with mock.patch.object(gate_reissue, "_reply_job_state", side_effect=read_job) as read:
            result = self.service.claim_operator_brain_action(
                mission_id=mission.id,
                mission_version=self.service.operator_mission_version(mission.id),
                world_digest="sha256:world", action=action, actor="operator-brain")
        self.assertEqual(read.call_count, int(action == "reply"))
        claims = [event for event in self.graph.nodes_of_type("Event")
                  if event.payload.get("kind") == "operator_brain.effect_claimed"
                  and event.payload.get("mission_id") == mission.id]
        self.assertEqual(len(claims), int(result["status"] == "claimed"))
        return result

    def assert_blocked(self, result, marker):
        self.assertEqual(result["status"], "duplicate")
        self.assertIs(result["effect"], False)
        self.assertEqual(result["claim_id"], marker.id)
        self.assertEqual(result["inspection"]["args"]["node_id"], marker.id)

    def test_all_system_reply_kinds_block_queued_and_running_jobs(self):
        for kind in (*gate_reissue.METHODS, gate_reissue.REFRESH_REQUESTED):
            for status in ("queued", "running"):
                with self.subTest(kind=kind, status=status):
                    mission, marker = self.request(kind)
                    self.assert_blocked(self.claim(mission, {"kind": "reply", "status": status}), marker)

    def test_done_reply_with_successor_blocks_before_link_backfill(self):
        successor = self.graph.put_node("Mission", {"goal": "Successor"}, {"creator": "test"})
        for kind in (*gate_reissue.METHODS, gate_reissue.REFRESH_REQUESTED):
            with self.subTest(kind=kind):
                mission, marker = self.request(kind, follow_up_of="original-request")
                result = self.claim(mission, {"kind": "reply", "status": "done",
                                              "result": {"mission_id": successor.id}})
                self.assert_blocked(result, marker)

    def test_missing_failed_and_done_without_successor_jobs_allow_reply(self):
        for kind in (*gate_reissue.METHODS, gate_reissue.REFRESH_REQUESTED):
            for outcome in (None, "error", "message", "same_mission", "other_kind"):
                with self.subTest(kind=kind, outcome=outcome):
                    mission, _ = self.request(kind)
                    job = None if outcome is None else {
                        "kind": "plan" if outcome == "other_kind" else "reply",
                        "status": "error" if outcome == "error" else "done",
                        "result": {"mission_id": mission.id} if outcome == "same_mission" else {"message": "no spec"},
                    }
                    result = self.claim(mission, job)
                    self.assertEqual(result["status"], "claimed")
                    self.assertIs(result["effect"], True)

    def test_running_system_reply_does_not_fence_retry_pipeline(self):
        mission, _ = self.request(gate_reissue.CORRECTIVE_REQUESTED)
        result = self.claim(mission, {"kind": "reply", "status": "running"}, action="retry_pipeline")
        self.assertEqual(result["status"], "claimed")

    def test_a_marker_for_another_build_does_not_fence_reply(self):
        mission, _ = self.request(gate_reissue.REQUESTED, mission_id="another-build")
        with mock.patch.object(gate_reissue, "_reply_job_state") as read:
            result = self.service.claim_operator_brain_action(
                mission_id=mission.id, mission_version=self.service.operator_mission_version(mission.id),
                world_digest="sha256:world", action="reply", actor="operator-brain")
        self.assertEqual(result["status"], "claimed")
        read.assert_not_called()


class SettledLandTest(unittest.TestCase):
    """2026-11-06: an autonomous land came back no-effect, and its claim
    fenced the corrective reply that was the only way forward."""

    def test_a_settled_land_does_not_fence_a_corrective_reply(self):
        claim = SimpleNamespace(payload={"action": "land"})
        service = SimpleNamespace(graph=None)
        evidence = {"outcome_event_id": "e"}
        with mock.patch.object(brain_delegation, "settled_land_evidence", return_value=evidence):
            for delegation, allowed in (({"action_class": "corrective_reply", "conversation_id": "c"}, True),
                                        ({"action_class": "planning_answer", "conversation_id": "c"}, False),
                                        (None, False)):
                with self.subTest(delegation=delegation):
                    self.assertEqual(bool(brain_delegation.settled_land_allows(
                        service, None, claim, "reply", delegation)), allowed)
        with mock.patch.object(brain_delegation, "settled_land_evidence", return_value=None):
            self.assertFalse(brain_delegation.settled_land_allows(
                service, None, claim, "reply", {"action_class": "corrective_reply", "conversation_id": "c"}))


class CorrectiveReplyGrantTest(NativeGrantFixture):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.idea = self._idea()
        self.goal = self._goal()
        self.grant = self._grant(self.goal, idea_ids=[self.idea.id])
        self.conversation = self.graph.put_node("Conversation", {"engine": "codex"}, {"creator": "oracle"})
        self.graph.put_edge(self.conversation.id, self.idea.id, "derived_from")
        self.mission = self._mission(repository={"root": "/repo"})
        self.graph.put_edge(self.conversation.id, self.mission.id, "proposes")
        self._plan_event(self.goal, self.idea, {"mission_id": self.mission.id})
        self.run = self.graph.put_node("Run", {}, {"creator": "agentos"})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.review = self.graph.put_node("Review", {"approve": False, "blockers": ["criterion:1"]},
                                          {"creator": "overseer"})
        self.graph.put_edge(self.run.id, self.review.id, "reviewed_by")
        candidate = self.graph.put_node("Evidence", {"head_commit": "a" * 40}, {"creator": "agentos"})
        self.graph.put_edge(self.run.id, candidate.id, "produced")
        self.mission_row(self.mission.id, "FAILED", run_id=self.run.id)
        self.graph.put_node("Event", {"kind": "workflow.transition", "mission": self.mission.id,
            "state": "FAILED", "trigger": "overseer_blocked"}, {"creator": "agentos"})
        self.target = {"conversation_id": self.conversation.id, "message": "Fix the finding from the candidate."}
        self.kwargs = {**self.target, "mission_id": self.mission.id, "repository_identity": self.IDENTITY,
                       "brain_epoch": 2, "actor": self.ACTOR}

    def active(self):
        return brain_delegation.active_corrective_reply(self.graph, **self.kwargs)

    def effect(self, binding, **overrides):
        return self.graph.put_node("Event", {"kind": "operator_brain.action", "action": "reply",
            "action_class": "corrective_reply", "status": "success", "authorization_mode": "goal_delegated",
            "repository_identity": self.IDENTITY, "standing_intent_id": self.goal.id,
            "mission_id": self.mission.id, "target": self.target, "goal_delegation": binding,
            **overrides}, {"creator": self.ACTOR})

    def test_goal_card_binds_one_corrective_reply_and_audits_after_state_moves(self):
        self.assertIn("corrective_reply", self.grant.payload["action_classes"])
        binding = brain_delegation.delegated_provenance(self.graph, service=self.service,
            classification=brain_trust.classify_action({"action": "reply", "spec_correction": True}),
            proposal={"action": "reply", "spec_correction": True, "target": self.target,
                      "mission_id": self.mission.id}, context={}, eligible={"eligible": False}, mode="ask_first",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertEqual(binding["review_id"], self.review.id)
        self.assertEqual(binding["candidate_head"], "a" * 40)
        event = self.effect(binding)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        self.assertIsNone(self.active())
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, self.effect(binding)))
        self.set_mission_state(self.mission.id, "REVISED")
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))

    def test_grant_recorded_without_corrective_class_is_not_widened(self):
        payload = dict(self.grant.payload)
        payload["action_classes"] = [value for value in payload["action_classes"] if value != "corrective_reply"]
        payload.pop(approval_binding.BINDING_FIELD)
        legacy = self.graph.put_node("Decision", payload, {"creator": self.ACTOR})
        self.graph.put_edge(legacy.id, self.goal.id, "decides")
        answer = self._authorize(legacy)
        binding = {**self.active(), "decision_id": legacy.id, "answer_id": answer.id}
        with self.assertRaises(brain_delegation.DelegationError):
            brain_delegation.require_corrective_reply(self.graph, delegation=binding,
                **{key: value for key, value in self.kwargs.items() if key != "mission_id"})
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, self.effect(binding)))
        self.assertNotIn("corrective_reply", self.graph.require(legacy.id).payload["action_classes"])

    def test_message_and_review_changes_refuse_the_old_binding(self):
        binding = self.active()
        for changed in ({"message": "Do different work"}, {"conversation_id": self.idea.id}):
            with self.subTest(changed=changed), self.assertRaises(brain_delegation.DelegationError):
                brain_delegation.require_corrective_reply(self.graph, delegation=binding,
                    **{**{key: value for key, value in self.kwargs.items() if key != "mission_id"}, **changed})
        approved = self.graph.put_node("Review", {"approve": True}, {"creator": "overseer"})
        self.graph.put_edge(self.run.id, approved.id, "reviewed_by")
        self.assertIsNone(self.active())

    def test_nonfailed_and_out_of_scope_builds_get_no_binding(self):
        self.set_mission_state(self.mission.id, "REVIEWING")
        self.assertIsNone(self.active())
        other = self._mission()
        self.kwargs["mission_id"] = other.id
        self.assertIsNone(self.active())


    def test_waiting_spec_takes_bounded_corrections_without_a_label(self):
        # Owner direction 2026-11-03: the Brain corrects its goal's waiting
        # specs without an owner card; an unlabeled reply counts.
        self.set_mission_state(self.mission.id, "SPEC_READY")
        proposal = {"action": "reply", "target": self.target, "mission_id": self.mission.id}
        classification = brain_trust.classify_action(proposal)
        self.assertEqual(classification.action_class, brain_trust.CLASS_CORRECTIVE_REPLY)
        binding = brain_delegation.delegated_provenance(self.graph, service=self.service,
            classification=classification, proposal=proposal, context={}, eligible={"eligible": False},
            mode="ask_first", repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertEqual(binding["mission_state"], "SPEC_READY")
        self.assertNotIn("review_id", binding)
        first = self.effect(binding)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, first))
        for _ in range(brain_delegation.SPEC_READY_CORRECTIONS - 1):
            self.assertIsNotNone(self.active())
            self.effect(self.active())
        self.assertIsNone(self.active())
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, first))

    def test_a_build_whose_launch_failed_takes_a_correction(self):
        # 2026-11-04: the trial's Follow-up 1 was RECOVERY_REQUIRED (launch bug)
        # when the Brain found a real plan error.
        self.set_mission_state(self.mission.id, "RECOVERY_REQUIRED")
        binding = self.active()
        self.assertEqual(binding["mission_state"], "RECOVERY_REQUIRED")
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.effect(binding)))

    def test_unlabeled_reply_classes(self):
        classify = brain_trust.classify_action
        self.assertEqual(classify({"action": "reply"}).action_class, brain_trust.CLASS_CORRECTIVE_REPLY)
        self.assertEqual(classify({"action": "reply", "planning_answer": True}).action_class,
                         brain_trust.CLASS_PLANNING_ANSWER)
        self.assertEqual(classify({"action": "reply", "target": {"amendments": {}}}).action_class,
                         "planning_amendment")
        self.set_mission_state(self.mission.id, "SPEC_READY")
        self.kwargs["mission_id"] = self._mission().id
        self.assertIsNone(self.active())


class GoalBoundGrantTest(NativeGrantFixture):
    def _bind(self, goal, node, *, repo_root="/repo", creator=None):
        return self.graph.put_node("Event", {
            "kind": brain_delegation.GOAL_TARGET_KIND, "goal_id": goal.id,
            "target_id": node.id, "agent_role": "operator", "brain_epoch": 2,
            "repo_root": repo_root,
        }, {"creator": creator or self.ACTOR})

    def _grant(self, goal, **kwargs):
        return super()._grant(goal, **{
            "scope_kind": brain_delegation.SCOPE_GOAL_BOUND, **kwargs})

    def _submit_kwargs(self, **overrides):
        return {"text": "Build the tool", "engine": "codex",
                "repository_identity": self.IDENTITY, "brain_epoch": 2,
                "actor": self.ACTOR, **overrides}

    def _submit(self, **overrides):
        return brain_delegation.active_submit_idea_grant(
            self.graph, **self._submit_kwargs(**overrides))

    def _approval(self, mission):
        return brain_delegation.active_mission_approval(
            self.graph, mission_id=mission.id, mission_version="v", world_digest="w",
            mission_digest="d", base_commit="base", repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR)

    def test_scope_classes_and_non_exact_ids(self):
        goal = self._goal()
        decision = self._grant(goal)
        self.assertEqual(decision.payload["scope_kind"], "goal_bound")
        self.assertEqual(decision.payload["action_classes"],
                         list(brain_delegation.ACTION_CLASSES))
        self.assertEqual(decision.payload["action_classes"][-1], "submit_idea")
        self.assertEqual(decision.payload["title"], "Delegate this Goal to Operator Brain?")
        self.assertEqual(self._grant(goal, answered=False).id, decision.id)
        exact = self._grant(self._goal(), idea_ids=[self._idea().id],
                            scope_kind=brain_delegation.SCOPE_EXACT)
        self.assertEqual(exact.payload["action_classes"],
                         list(brain_delegation.NAMED_ACTION_CLASSES))
        self.assertEqual(len(exact.payload["action_classes"]), 7)
        for ids in ({"idea_ids": [self._idea().id]},
                    {"mission_ids": [self._mission().id]}):
            with self.assertRaises(brain_delegation.DelegationError) as caught:
                self._grant(goal, **ids)
            self.assertEqual(caught.exception.code, "brain.delegation.contract_invalid")

    def test_submit_binding_and_provenance_bypass_eligibility(self):
        decision = self._grant(self._goal())
        binding = self._submit()
        self.assertEqual(binding["decision_id"], decision.id)
        self.assertEqual(binding["action_class"], "submit_idea")
        self.assertEqual(brain_delegation.require_submit_idea(
            self.graph, delegation=binding, **self._submit_kwargs()), binding)
        proposal = {"action": "submit_idea", "target": {
            "text": "Build the tool", "engine": "codex"}}
        self.assertEqual(brain_delegation.delegated_provenance(
            self.graph, service=None, classification=brain_trust.classify_action(proposal),
            proposal=proposal, context={}, eligible={"eligible": False}, mode="ask_first",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR), binding)
        for overrides, code in (({"text": "Edit agentos/policy.py"}, "enforcement_path"),
                                ({"text": "  "}, "text_required"),
                                ({"engine": "  "}, "engine_required"),
                                ({"text": "Changed"}, "binding_stale")):
            with self.subTest(overrides=overrides):
                with self.assertRaises(brain_delegation.DelegationError) as caught:
                    brain_delegation.require_submit_idea(
                        self.graph, delegation=binding, **self._submit_kwargs(**overrides))
                self.assertEqual(caught.exception.code, "brain.delegation." + code)
                if code != "binding_stale":
                    self.assertIsNone(self._submit(**overrides))

    def test_unanswered_rejected_and_non_owner_cards_refuse(self):
        decision = self._grant(self._goal(), answered=False)
        self.assertIsNone(self._submit())
        self._authorize(decision, creator=self.ACTOR)
        self.assertIsNone(self._submit())
        rejected = self._grant(self._goal(), answered=False)
        self._authorize(rejected, choice="reject")
        self.assertIsNone(self._submit())

    def test_exact_and_id_naming_or_tagged_goals_refuse_submission(self):
        idea = self._idea()
        exact = self._grant(self._goal(), idea_ids=[idea.id],
                            scope_kind=brain_delegation.SCOPE_EXACT)
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_submit_idea(
                self.graph, delegation={"decision_id": exact.id}, **self._submit_kwargs())
        self.assertEqual(caught.exception.code, "brain.delegation.contract_invalid")
        self.assertIsNone(self._submit())
        self._grant(self._goal("Deliver " + idea.id))
        self.assertIsNone(self._submit())
        goal = self._goal()
        tagged = self.graph.put_node("Memory", {
            **goal.payload, "tags": [*goal.payload["tags"],
                                      "brain-scope:repository_owner_queued"]},
            {"creator": self.ACTOR})
        self._grant(tagged)
        self.assertIsNone(self._submit())

    def test_bound_ideas_and_their_missions_are_covered(self):
        goal = self._goal()
        self._grant(goal)
        idea, unbound = self._idea(), self._idea("Unbound")
        self._bind(goal, idea)
        for node, covered in ((idea, True), (unbound, False)):
            self.assertEqual(brain_delegation.active_plan_grant(
                self.graph, **self._plan_kwargs(node)) is not None, covered)
            mission = self._mission(idea_id=node.id)
            self._plan_event(goal, node, {"mission_id": mission.id})
            self.assertEqual(self._approval(mission) is not None, covered)
            diagnosis = self._diagnosis(mission)
            for action in ("retry_pipeline", "retry_run"):
                if action == "retry_run":
                    diagnosis = self._diagnosis(mission, action=action)
                kwargs = self._retry_kwargs(mission, diagnosis, action=action)
                self.assertEqual(brain_delegation.active_retry_grant(
                    self.graph, **kwargs) is not None, covered)
                self.assertIsNone(brain_delegation.active_retry_grant(
                    self.graph, **{**kwargs, "attempts_consumed": 1}))
        direct = self._mission()
        self._bind(goal, direct)
        self.assertIsNotNone(brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(direct, self._diagnosis(direct))))

    def test_foreign_bindings_do_not_count_for_ideas_or_missions(self):
        goal, other = self._goal(), self._goal("Other work")
        self._grant(goal)
        for binding_goal, kwargs in ((goal, {"repo_root": "/other"}),
                                     (goal, {"creator": "mallory"}), (other, {})):
            idea = self._idea()
            mission = self._mission(idea_id=idea.id)
            self._bind(binding_goal, idea, **kwargs)
            self._bind(binding_goal, mission, **kwargs)
            self._plan_event(goal, idea, {"mission_id": mission.id})
            self.assertIsNone(brain_delegation.active_plan_grant(
                self.graph, **self._plan_kwargs(idea)))
            self.assertIsNone(self._approval(mission))
            self.assertIsNone(brain_delegation.active_retry_grant(
                self.graph, **self._retry_kwargs(mission, self._diagnosis(mission))))

    def test_planning_answers_and_family_bindings_require_prior_events(self):
        goal, idea = self._goal(), self._idea()
        self._grant(goal)
        head = self._idea(status="planning")
        self.graph.put_edge(head.id, idea.id, "supersedes")
        conversation = self.graph.put_node("Conversation", {
            "work_binding": {"revision_id": head.id},
            "planning_interview": {"question_batch": "Which format?"},
        }, {"creator": "oracle"})
        kwargs = dict(conversation_id=conversation.id, message="Use JSON.",
                      repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertIsNone(brain_delegation.active_planning_answer(self.graph, **kwargs))
        self._bind(goal, idea)
        binding = brain_delegation.active_planning_answer(self.graph, **kwargs)
        self.assertIsNotNone(binding)
        effect = self._delegated_plan_event(goal, head, binding, action="reply",
            action_class="planning_answer", target={
                "conversation_id": conversation.id, "message": "Use JSON."})
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, effect))
        late = self._idea("Bound too late")
        early_effect = self._delegated_plan_event(goal, late, {
            **binding, "action_class": "plan_queued", "idea_id": late.id,
            "idea_digest": late.digest, "engine": "codex"})
        self._bind(goal, late)
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, early_effect))

    def test_audit_submission_accepts_recorded_effect_and_refuses_tampering(self):
        goal = self._goal()
        self._grant(goal)
        binding = self._submit()
        idea = self.graph.put_node("Idea", {"text": "Build the tool"},
                                   {"creator": self.ACTOR})
        def effect(**overrides):
            return self._delegated_plan_event(goal, idea, binding,
                **{"action": "submit_idea", "action_class": "submit_idea",
                   "target": {"text": "Build the tool", "engine": "codex"},
                   "result": {"idea_id": idea.id}, **overrides})
        audit = brain_delegation.audit_delegated_effect
        self.assertTrue(audit(self.graph, effect()))
        self.assertTrue(audit(self.graph, effect(result={"id": idea.id})))
        for overrides in (
                {"target": {"text": "Changed", "engine": "codex"}},
                {"target": {"text": "Build the tool", "engine": "claude"}},
                {"goal_delegation": {**binding, "decision_id": "missing"}},
                {"result": {"idea_id": "missing"}},
                {"result": {"idea_id": self._idea("Build the tool").id}},
                {"standing_intent_id": self._goal("Other").id}):
            with self.subTest(overrides=overrides):
                self.assertFalse(audit(self.graph, effect(**overrides)))

    def test_submission_audit_uses_exact_returned_conversation_not_its_family(self):
        goal = self._goal()
        self._grant(goal)
        binding = self._submit()
        idea = self.graph.put_node('Idea', {'text': 'Build the tool'}, {'creator': self.ACTOR})
        foreign = self.graph.put_node('Idea', {'text': 'Different work'}, {'creator': self.ACTOR})
        conversations = {}
        for label, origins in (('exact', [idea]), ('foreign', [foreign]), ('ambiguous', [idea, foreign])):
            node = self.graph.put_node('Conversation', {'turns': []}, {'creator': 'oracle'})
            for origin in origins:
                self.graph.put_edge(node.id, origin.id, 'derived_from')
            conversations[label] = node.id
        successor = self.graph.put_node('Conversation', {'turns': []}, {'creator': 'oracle'})
        self.graph.put_edge(successor.id, conversations['exact'], 'supersedes')
        self.graph.put_edge(successor.id, idea.id, 'derived_from')
        event = self._delegated_plan_event(goal, idea, binding, action='submit_idea', action_class='submit_idea',
            target={'text': 'Build the tool', 'engine': 'codex'}, result={'conversation_id': conversations['exact']})
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        late = self.graph.put_node('Conversation', {'turns': []}, {'creator': 'oracle'})
        self.graph.put_edge(late.id, idea.id, 'derived_from')
        for identity in ('missing', conversations['foreign'], conversations['ambiguous'], successor.id, late.id):
            changed = replace(event, payload={**event.payload, 'result': {'conversation_id': identity}})
            self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, changed), identity)
        for value in (123, False, ['malformed']):
            changed = replace(event, payload={**event.payload,
                'result': {'idea_id': value, 'conversation_id': conversations['exact']}})
            self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, changed), value)

    def test_mission_bound_by_a_submission_is_approved_without_plan_lineage(self):
        goal = self._goal()
        decision = self._grant(goal)
        idea = self.graph.put_node(
            "Idea", {"text": "Build the tool", "status": "planning"},
            {"creator": self.ACTOR})
        mission = self._mission(idea_id=idea.id, state="SPEC_READY")
        self.assertIsNone(self._approval(mission))
        self._bind(goal, mission)
        binding = self._approval(mission)
        self.assertIsNotNone(binding)
        self.assertEqual(binding["decision_id"], decision.id)
        self.assertEqual(binding["idea_id"], idea.id)
        self.assertEqual(brain_delegation.require_mission_approval(
            self.graph, delegation=binding, mission_id=mission.id,
            mission_version="v", world_digest="w", mission_digest="d",
            base_commit="base", repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR), binding)
        twin = self._mission(idea_id=idea.id, state="SPEC_READY")
        self.assertIsNone(self._approval(twin))
        exact_goal = self._goal()
        self._grant(exact_goal, idea_ids=[idea.id],
                    scope_kind=brain_delegation.SCOPE_EXACT)
        self._bind(exact_goal, twin)
        self.assertIsNone(self._approval(twin))

    def test_pending_grant_card_is_found_only_while_unanswered(self):
        goal = self._goal()
        card = self._grant(goal, answered=False)
        kwargs = dict(
            goal_id=goal.id, repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR)
        found = brain_delegation.pending_grant_card(
            self.graph, action_class="submit_idea", **kwargs)
        self.assertEqual(found.id, card.id)
        self.assertEqual(brain_delegation.pending_grant_card(
            self.graph, action_class="mission_approval", **kwargs).id, card.id)
        self.assertIsNone(brain_delegation.pending_grant_card(
            self.graph, action_class="cancel_supersede", **kwargs))
        other = self._goal("Other work")
        self.assertIsNone(brain_delegation.pending_grant_card(
            self.graph, action_class="submit_idea",
            **{**kwargs, "goal_id": other.id}))
        exact_goal = self._goal()
        self._grant(exact_goal, idea_ids=[self._idea().id], answered=False,
                    scope_kind=brain_delegation.SCOPE_EXACT)
        self.assertIsNone(brain_delegation.pending_grant_card(
            self.graph, action_class="submit_idea",
            **{**kwargs, "goal_id": exact_goal.id}))
        self._authorize(card, choice="reject")
        self.assertIsNone(brain_delegation.pending_grant_card(
            self.graph, action_class="submit_idea", **kwargs))


class ExactScopeGrantTest(NativeGrantFixture):
    """Delegation contract 2: one owner grant covers planning, approval, and
    budgeted retry for the exact Ideas and Missions a Goal names, and every
    uncertain fact refuses."""

    # -- job-settled mission resolution ---------------------------------
    def test_plan_action_mission_id_prefers_a_direct_result(self):
        goal, idea = self._goal(), self._idea()
        event = self._plan_event(goal, idea, {"mission_id": "M1"})
        self.assertEqual(
            brain_delegation.plan_action_mission_id(self.graph, event), "M1")

    def test_plan_action_mission_id_resolves_a_settled_job_only(self):
        goal, idea = self._goal(), self._idea()
        event = self._plan_event(goal, idea, {"job_id": "job-1",
                                              "status": "queued"})
        # No job at all: fail closed.
        self.assertIsNone(
            brain_delegation.plan_action_mission_id(self.graph, event))
        self._settle_job("job-1", "M1", status="running", idea=idea)
        self.assertIsNone(
            brain_delegation.plan_action_mission_id(self.graph, event))
        # Native job rows are settled only through the job store: a second
        # plan event names a job that finished.
        done = self._plan_event(goal, idea, {"job_id": "job-1-done", "status": "queued"})
        self._settle_job("job-1-done", "M1", idea=idea)
        self.assertEqual(
            brain_delegation.plan_action_mission_id(self.graph, done), "M1")
        self.assertIsNone(
            brain_delegation.plan_action_mission_id(self.graph, event))

    def test_planned_under_goal_binds_the_job_settled_mission(self):
        goal, idea = self._goal(), self._idea()
        mission = self._mission()
        self._plan_event(goal, idea, {"job_id": "job-2", "status": "queued"})
        self.assertFalse(brain_delegation._planned_under_goal(
            self.graph, mission_id=mission.id, goal_id=goal.id,
            allowed_ideas={idea.id}, actor=self.ACTOR, brain_epoch=2))
        self._settle_job("job-2", mission.id, idea=idea)
        self.assertTrue(brain_delegation._planned_under_goal(
            self.graph, mission_id=mission.id, goal_id=goal.id,
            allowed_ideas={idea.id}, actor=self.ACTOR, brain_epoch=2))

    def test_recovered_idea_keeps_goal_planning_provenance(self):
        goal, original = self._goal(), self._idea()
        self._grant(goal, idea_ids=[original.id])
        self._plan_event(goal, original, {"job_id": "failed-job"})
        self._settle_job("failed-job", "", status="error", idea=original)
        recovered = self._idea()
        self.graph.put_edge(recovered.id, original.id, "supersedes")
        mission = self._mission(idea_id=recovered.id)
        self._plan_event(goal, recovered, {"job_id": "recovered-job"})
        kwargs = dict(mission_id=mission.id, mission_version="v", world_digest="w",
                      mission_digest=mission.digest, base_commit="base",
                      repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph, **kwargs))
        self._settle_job("recovered-job", mission.id, idea=recovered)
        self.assertIsNotNone(brain_delegation.active_mission_approval(self.graph, **kwargs))
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": goal.id,
            "brain_epoch": 2, "agent_role": "operator", "action": "pause",
        }, {"creator": self.ACTOR})
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph, **kwargs))

    def test_goal_planning_rejects_unlinked_or_changed_recovery_idea(self):
        for linked, text in ((False, "Ship the tool"), (True, "Rewrite authorization")):
            with self.subTest(linked=linked, text=text):
                goal, original = self._goal(), self._idea()
                recovered = self._idea(text)
                if linked:
                    self.graph.put_edge(recovered.id, original.id, "supersedes")
                mission = self._mission(idea_id=recovered.id)
                self._plan_event(goal, recovered, {"mission_id": mission.id})
                self.assertFalse(brain_delegation._planned_under_goal(
                    self.graph, mission_id=mission.id, goal_id=goal.id,
                    allowed_ideas={original.id}, actor=self.ACTOR, brain_epoch=2))

    def test_unrelated_plans_cost_no_family_walk(self):
        # 2026-11-06: one family walk per goal plan (173 of them) held the
        # commit-order lock 23-46 s on every Brain claim.
        goal, original = self._goal(), self._idea()
        recovered = self._idea()
        self.graph.put_edge(recovered.id, original.id, "supersedes")
        mission = self._mission(idea_id=recovered.id)
        # Plans are read newest first: the matching plan is the last one read.
        self._plan_event(goal, recovered, {"mission_id": mission.id})
        for _ in range(20):
            other = self._idea()
            self._plan_event(goal, other, {"mission_id": self._mission(idea_id=other.id).id})
        with mock.patch.object(brain_delegation, "_idea_family_ids",
                               wraps=brain_delegation._idea_family_ids) as walk:
            self.assertTrue(brain_delegation._planned_under_goal(
                self.graph, mission_id=mission.id, goal_id=goal.id,
                allowed_ideas={original.id}, actor=self.ACTOR, brain_epoch=2))
        self.assertLessEqual(walk.call_count, 2, "one walk for the grant, one for the matching plan")

    # -- contract -----------------------------------------------------------
    def test_existing_planning_grant_precedes_graduated_model_authority(self):
        idea = self._idea(repository_root='/repo')
        self._grant(self._goal('Complete ' + idea.id), idea_ids=[idea.id])
        proposal = {'action': 'plan_queued', 'target': {'idea_id': idea.id, 'engine': 'codex'}}
        arguments = dict(service=None, classification=brain_trust.classify_action(proposal),
            proposal=proposal, context={'idea_in_repository': True}, eligible={'eligible': True},
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        binding = brain_delegation.delegated_provenance(self.graph, mode='do_and_report', **arguments)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['action_class'], 'plan_queued')

    def test_create_decision_records_contract_two_and_exact_scope(self):
        goal, idea, mission = self._goal(), self._idea(), self._mission()
        decision = self._grant(goal, idea_ids=[idea.id],
                               mission_ids=[mission.id])
        self.assertEqual(decision.payload["delegation_contract_version"], 2)
        self.assertEqual(decision.payload["idea_ids"], [idea.id])
        self.assertEqual(decision.payload["mission_ids"], [mission.id])
        self.assertEqual(decision.payload["action_classes"],
                         ["mission_approval", "plan_queued", "retry",
                          "planning_answer", "derived_idea", "planning_retry", "corrective_reply"])

    def test_create_decision_refuses_an_empty_scope(self):
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            self._grant(self._goal())
        self.assertEqual(caught.exception.code,
                         "brain.delegation.exact_ideas_required")

    def test_contract_one_decision_is_inert(self):
        goal, idea = self._goal(), self._idea()
        decision = self._grant(goal, idea_ids=[idea.id])
        legacy = self.graph.put_node("Decision", {
            **{k: v for k, v in decision.payload.items()},
            "delegation_contract_version": 1,
            "action_classes": ["mission_approval"],
        }, {"creator": self.ACTOR})
        self.graph.put_edge(legacy.id, goal.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian"})
        self.graph.put_edge(answer.id, legacy.id, "answers")
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_plan_queued(
                self.graph, delegation={"decision_id": legacy.id},
                **self._plan_kwargs(idea))
        self.assertEqual(caught.exception.code,
                         "brain.delegation.contract_invalid")

    # -- planning grant -----------------------------------------------------
    def test_plan_grant_binds_the_named_queued_idea(self):
        goal, idea = self._goal(), self._idea()
        decision = self._grant(goal, idea_ids=[idea.id])
        binding = brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(idea))
        self.assertIsNotNone(binding)
        self.assertEqual(binding["decision_id"], decision.id)
        self.assertEqual(binding["action_class"], "plan_queued")
        self.assertEqual(binding["idea_digest"], idea.digest)
        self.assertEqual(binding["delegated_by"], "brian")
        self.assertEqual(
            brain_delegation.require_plan_queued(
                self.graph, delegation=binding, **self._plan_kwargs(idea)),
            binding)

    def test_plan_grant_refuses_an_idea_outside_the_exact_list(self):
        goal, listed, other = self._goal(), self._idea(), self._idea("Other")
        self._grant(goal, idea_ids=[listed.id])
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(other)))

    def test_plan_grant_refuses_unanswered_superseded_or_revised_ideas(self):
        goal, idea = self._goal(), self._idea()
        self._grant(goal, idea_ids=[idea.id], answered=False)
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(idea)))
        answer_goal, answer_idea = self._goal(), self._idea()
        self._grant(answer_goal, idea_ids=[answer_idea.id])
        binding = brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(answer_idea))
        self.assertIsNotNone(binding)
        stale = {**binding, "engine": "claude"}
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_plan_queued(
                self.graph, delegation=stale, **self._plan_kwargs(answer_idea))
        self.assertEqual(caught.exception.code,
                         "brain.delegation.binding_stale")
        revision = self._idea("Revised text")
        self.graph.put_edge(revision.id, answer_idea.id, "supersedes")
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_plan_queued(
                self.graph, delegation=binding,
                **self._plan_kwargs(answer_idea))
        self.assertEqual(caught.exception.code,
                         "brain.delegation.idea_superseded")

    def test_plan_grant_refuses_a_revision_whose_text_changed(self):
        goal, idea = self._goal(), self._idea("Ship the tool")
        self._grant(goal, idea_ids=[idea.id])
        copied = self._idea("Ship the tool")
        self.graph.put_edge(copied.id, idea.id, "supersedes")
        self.assertIsNotNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(copied)))
        edited = self._idea("Ship the tool, and also rewrite the auth layer")
        self.graph.put_edge(edited.id, copied.id, "supersedes")
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(edited)))
        binding = brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(copied))
        self.assertIsNone(binding)  # copied is now superseded too
        with self.assertRaises(brain_delegation.DelegationError) as c:
            brain_delegation.require_plan_queued(
                self.graph, delegation={"decision_id": self._grant(
                    self._goal("g2"), idea_ids=[edited.id]).id},
                **self._plan_kwargs(edited))
        self.assertNotEqual(c.exception.code, "brain.delegation.idea_text_changed")

    def test_settled_job_resolution_pins_kind_and_idea(self):
        goal, idea = self._goal(), self._idea()
        # Native job rows are immutable here, so each variant is its own
        # settled job: another Idea's request, then another job kind.
        cases = (("job-other-idea", self._idea("Someone else"), "plan_queued_idea", None),
                 ("job-k", idea, "plan_queued_idea", "M9"),
                 ("job-other-kind", idea, "new_idea", None))
        for job_id, requested, kind, expected in cases:
            with self.subTest(job_id=job_id):
                event = self._plan_event(goal, idea, {"job_id": job_id, "status": "queued"})
                self._settle_job(job_id, "M9", idea=requested, kind=kind)
                self.assertEqual(
                    brain_delegation.plan_action_mission_id(self.graph, event), expected)

    def test_plan_grant_refuses_unmet_dependency_and_foreign_repository(self):
        goal = self._goal()
        predecessor = self._idea("Base")
        dependent = self._idea(
            f"Follow-up\n\n## Dependencies\n{predecessor.id}")
        self._grant(goal, idea_ids=[predecessor.id, dependent.id])
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(dependent)))
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(
                predecessor, idea_in_repository=False)))

    def test_plan_grant_refuses_non_queued_ideas_and_replaced_goals(self):
        goal = self._goal()
        planned = self._idea("Already planned", status="planned")
        queued = self._idea("Queued")
        self._grant(goal, idea_ids=[planned.id, queued.id])
        binding = brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(queued))
        self.assertIsNotNone(binding)
        for code, kwargs in (
                ("idea_not_queued", self._plan_kwargs(planned)),
                ("idea_missing", self._plan_kwargs(queued, idea_id="01NOPE")),
                ("engine_required", self._plan_kwargs(queued, engine="")),
                ("idea_outside_repository",
                 self._plan_kwargs(queued, idea_in_repository=False))):
            with self.subTest(code=code):
                with self.assertRaises(brain_delegation.DelegationError) as c:
                    brain_delegation.require_plan_queued(
                        self.graph, delegation=binding, **kwargs)
                self.assertEqual(c.exception.code, f"brain.delegation.{code}")
        with self.assertRaises(brain_delegation.DelegationError) as c:
            brain_delegation.require_plan_queued(
                self.graph, delegation="not-a-binding",
                **self._plan_kwargs(queued))
        self.assertEqual(c.exception.code, "brain.delegation.binding_required")
        replacement = self._goal("Replaced goal")
        self.graph.put_edge(replacement.id, goal.id, "supersedes")
        with self.assertRaises(brain_delegation.DelegationError) as c:
            brain_delegation.require_plan_queued(
                self.graph, delegation=binding, **self._plan_kwargs(queued))
        self.assertEqual(c.exception.code, "brain.delegation.goal_inactive")

    def test_grant_refuses_rejected_doubled_internal_or_mismatched_answers(self):
        goal, idea = self._goal(), self._idea()
        decision = self._grant(goal, idea_ids=[idea.id], answered=False)

        def answer(choice="authorize", approver="brian", creator="brian"):
            node = self.graph.put_node(
                "Answer", {"choice": choice, "approver": approver},
                {"creator": creator})
            self.graph.put_edge(node.id, decision.id, "answers")
            return node

        def refused():
            with self.assertRaises(brain_delegation.DelegationError) as c:
                brain_delegation.require_plan_queued(
                    self.graph, delegation={"decision_id": decision.id},
                    **self._plan_kwargs(idea))
            return c.exception.code

        self.assertEqual(refused(), "brain.delegation.not_authorized")
        answer(creator="operator-brain", approver="operator-brain")
        self.assertEqual(refused(), "brain.delegation.not_authorized")
        # A second answer of any kind disqualifies the Decision outright.
        answer()
        self.assertEqual(refused(), "brain.delegation.not_authorized")
        fresh = self._grant(self._goal("Fresh"), idea_ids=[idea.id],
                            answered=False)
        mismatch = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "someone-else"},
            {"creator": "brian"})
        self.graph.put_edge(mismatch.id, fresh.id, "answers")
        with self.assertRaises(brain_delegation.DelegationError) as c:
            brain_delegation.require_plan_queued(
                self.graph, delegation={"decision_id": fresh.id},
                **self._plan_kwargs(idea))
        self.assertEqual(c.exception.code, "brain.delegation.not_authorized")

    def test_plan_grant_refuses_enforcement_paths_and_inactive_goals(self):
        goal = self._goal()
        guarded = self._idea("Touch policy",
                             writable_paths=["agentos/policy.py"])
        plain = self._idea("Plain")
        self._grant(goal, idea_ids=[guarded.id, plain.id])
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(guarded)))
        self.assertIsNotNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(plain)))
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": goal.id,
            "brain_epoch": 2, "agent_role": "operator", "action": "pause",
        }, {"creator": self.ACTOR})
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(plain)))

    # -- retry grant --------------------------------------------------------
    def test_retry_grant_covers_a_named_mission_within_budget(self):
        goal, mission = self._goal(), self._mission()
        decision = self._grant(goal, mission_ids=[mission.id])
        diagnosis = self._diagnosis(mission)
        binding = brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, diagnosis))
        self.assertIsNotNone(binding)
        self.assertEqual(binding["decision_id"], decision.id)
        self.assertEqual(binding["action_class"], "retry")
        self.assertEqual(binding["budget_limit"], 1)
        self.assertEqual(
            brain_delegation.require_retry(
                self.graph, delegation=binding,
                **self._retry_kwargs(mission, diagnosis)),
            binding)

    def test_retry_grant_covers_a_goal_produced_mission_only_when_planned(self):
        goal, idea = self._goal(), self._idea()
        mission = self._mission(idea_id=idea.id)
        self._grant(goal, idea_ids=[idea.id])
        diagnosis = self._diagnosis(mission)
        self.assertIsNone(brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, diagnosis)))
        self._plan_event(goal, idea, {"job_id": "job-3", "status": "queued"})
        self._settle_job("job-3", mission.id, idea=idea)
        self.assertIsNotNone(brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, diagnosis)))

    def test_retry_grant_refuses_budget_state_and_diagnosis_mismatches(self):
        goal, mission = self._goal(), self._mission()
        self._grant(goal, mission_ids=[mission.id])
        diagnosis = self._diagnosis(mission)
        binding = brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, diagnosis))
        cases = {
            "retry_budget_exhausted": {"attempts_consumed": 1},
            "retry_state_invalid": {"mission_state": "RECOMPOSE_BLOCKED"},
            "action_unsupported": {"action": "land"},
            "retry_diagnosis_invalid": {"diagnosis_digest": "sha256:other"},
            "binding_required": {"world_digest": ""},
            "mission_missing": {"mission_id": "01NOPE"},
        }
        for code, override in cases.items():
            with self.subTest(code=code):
                self.assertIsNone(brain_delegation.active_retry_grant(
                    self.graph,
                    **self._retry_kwargs(mission, diagnosis, **override)))
                with self.assertRaises(brain_delegation.DelegationError) as c:
                    brain_delegation.require_retry(
                        self.graph, delegation=binding,
                        **self._retry_kwargs(mission, diagnosis, **override))
                self.assertEqual(c.exception.code, f"brain.delegation.{code}")
        roomy = self._diagnosis(mission, budget=2)
        with self.assertRaises(brain_delegation.DelegationError) as c:
            brain_delegation.require_retry(
                self.graph, delegation=binding,
                **self._retry_kwargs(mission, roomy, attempts_consumed=1))
        self.assertEqual(c.exception.code, "brain.delegation.binding_stale")
        wrong_action = self._diagnosis(mission, action="retry_run")
        self.assertIsNone(brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, wrong_action)))
        forged = self._diagnosis(mission, creator="brian")
        self.assertIsNone(brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, forged)))

    def test_retry_grant_refuses_uncovered_missions_and_enforcement_paths(self):
        goal, named, stranger = self._goal(), self._mission(), self._mission()
        guarded = self._mission(writable_paths=["agentos/policy.py"])
        self._grant(goal, mission_ids=[named.id, guarded.id])
        for mission in (stranger, guarded):
            with self.subTest(mission=mission.id):
                diagnosis = self._diagnosis(mission)
                self.assertIsNone(brain_delegation.active_retry_grant(
                    self.graph, **self._retry_kwargs(mission, diagnosis)))
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_retry(
                self.graph, delegation={"decision_id": "missing"},
                **self._retry_kwargs(named, self._diagnosis(named)))
        self.assertEqual(caught.exception.code,
                         "brain.delegation.decision_untrusted")


class AuditDelegatedEffectTest(ExactScopeGrantTest):
    """A recorded goal_delegated success audits only when its stored grant
    binding rebuilds from graph facts; every forgery fails the audit."""

    def test_valid_delegated_plan_audits_and_forgeries_do_not(self):
        goal, idea = self._goal(), self._idea()
        decision = self._grant(goal, idea_ids=[idea.id])
        binding = brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(idea))
        audit = brain_delegation.audit_delegated_effect
        self.assertTrue(audit(self.graph, self._delegated_plan_event(
            goal, idea, binding)))
        other = self._idea("Other")
        forgeries = {
            "wrong_idea": dict(target={"idea_id": other.id, "engine": "codex"}),
            "wrong_engine": dict(target={"idea_id": idea.id, "engine": "claude"}),
            "wrong_goal": dict(standing_intent_id="01OTHERGOAL"),
            "wrong_repo": dict(repository_identity="github.com/x/y"),
            "class_mismatch": dict(action="retry_pipeline"),
            "mode_not_delegated": dict(authorization_mode="do_and_report"),
            "no_binding": dict(goal_delegation=None),
            "tampered_answer": dict(goal_delegation={
                **binding, "answer_id": "01FORGED"}),
            "tampered_decision": dict(goal_delegation={
                **binding, "decision_id": "01FORGED"}),
        }
        for name, override in forgeries.items():
            with self.subTest(name=name):
                self.assertFalse(audit(self.graph, self._delegated_plan_event(
                    goal, idea, binding, **override)))
        forged_creator = self.graph.put_node(
            "Event", dict(self._delegated_plan_event(
                goal, idea, binding).payload), {"creator": "mallory"})
        self.assertFalse(audit(self.graph, forged_creator))
        # A decision answered AFTER the effect never covers it.
        late_goal, late_idea = self._goal("Late"), self._idea("Late idea")
        late_decision = self._grant(late_goal, idea_ids=[late_idea.id],
                                    answered=False)
        pre_binding = {
            **brain_delegation._grant_head(late_decision, None, self.IDENTITY),
            "idea_id": late_idea.id, "idea_digest": late_idea.digest,
            "engine": "codex", "action_class": "plan_queued"}
        event = self._delegated_plan_event(late_goal, late_idea, pre_binding)
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian"})
        self.graph.put_edge(answer.id, late_decision.id, "answers")
        self.assertFalse(audit(self.graph, event))

    def _mission_effect(self, goal, mission, binding, action="retry_pipeline",
                        **override):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": action,
            "status": "success", "authorization_mode": "goal_delegated",
            "repository_identity": self.IDENTITY, "standing_intent_id": goal.id,
            "mission_id": mission.id, "target": {"mission_id": mission.id},
            "goal_delegation": dict(binding), **override,
        }, {"creator": self.ACTOR})

    def _granted_retry(self, goal=None):
        goal, mission = goal or self._goal(), self._mission()
        self._grant(goal, mission_ids=[mission.id])
        diagnosis = self._diagnosis(mission)
        binding = brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(mission, diagnosis))
        return goal, mission, diagnosis, binding

    def test_retry_audit_replays_scope_diagnosis_and_owner(self):
        audit = brain_delegation.audit_delegated_effect
        goal, mission, diagnosis, binding = self._granted_retry()
        self.assertTrue(audit(self.graph, self._mission_effect(
            goal, mission, binding)))
        self.assertTrue(audit(self.graph, self._mission_effect(
            goal, mission, binding), owner_actors={"brian"}))
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, mission, binding), owner_actors={"someone-else"}))
        # A mission the grant never covered, asserted consistently in the
        # payload AND the binding, still fails: scope is rebuilt from the
        # Decision, not read from the binding.
        stranger = self._mission()
        forged = {**binding, "mission_id": stranger.id,
                  "diagnosis_id": self._diagnosis(stranger).id}
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, stranger, forged)))
        guarded = self._mission(writable_paths=["agentos/policy.py"])
        self._grant(self._goal("g2"), mission_ids=[guarded.id])
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, guarded, {**binding, "mission_id": guarded.id})))
        # The cited diagnosis must be the Brain's, for this mission and
        # disposition, recorded before the effect.
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, mission, {**binding, "diagnosis_id": "01NOPE"})))
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, mission, {**binding, "action": "retry_run"},
            action="retry_run")))
        early = self._mission_effect(goal, mission, {
            **binding, "diagnosis_id": "01M1ZZZZZZZZZZZZZZZZZZZZZZ"})
        self.assertFalse(audit(self.graph, early))

    def test_approval_audit_requires_goal_lineage(self):
        audit = brain_delegation.audit_delegated_effect
        goal, idea = self._goal(), self._idea()
        mission = self._mission(idea_id=idea.id)
        decision = self._grant(goal, idea_ids=[idea.id])
        answer = next(node for _, node in self.graph.neighbors(
            decision.id, edge_type="answers", direction="in"))
        binding = {
            **brain_delegation._grant_head(decision, answer, self.IDENTITY),
            "idea_id": idea.id, "mission_id": mission.id,
            "mission_version": "sha256:v", "world_digest": "sha256:w",
            "mission_digest": "sha256:m", "base_commit": "base",
            "action_class": "mission_approval"}
        unplanned = self._mission_effect(goal, mission, binding, action="approve")
        self.assertFalse(audit(self.graph, unplanned))
        self._plan_event(goal, idea, {"mission_id": mission.id})
        self.assertTrue(audit(self.graph, self._mission_effect(
            goal, mission, binding, action="approve")))
        # A successor from a REVISED reply after a review block inherits
        # the covered mission's place; an unrelated mission does not.
        successor = self._mission(idea_id=idea.id)
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.assertTrue(audit(self.graph, self._mission_effect(
            goal, successor, {**binding, "mission_id": successor.id},
            action="approve")))
        approval = {key: binding[key] for key in ('mission_version', 'world_digest',
            'mission_digest', 'base_commit', 'repository_identity')}
        self.assertIsNotNone(brain_delegation.active_mission_approval(self.graph,
            mission_id=successor.id, brain_epoch=2, actor=self.ACTOR, **approval))
        stranger = self._mission(idea_id=idea.id)
        self.assertFalse(audit(self.graph, self._mission_effect(
            goal, stranger, {**binding, "mission_id": stranger.id},
            action="approve")))
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph,
            mission_id=stranger.id, brain_epoch=2, actor=self.ACTOR, **approval))
        self._grant(goal, idea_ids=[idea.id], mission_ids=[stranger.id])
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph,
            mission_id=stranger.id, brain_epoch=2, actor=self.ACTOR, **approval))
        unplanned_successor = self._mission(idea_id=idea.id)
        self.graph.put_edge(unplanned_successor.id, stranger.id, "supersedes")
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph,
            mission_id=unplanned_successor.id, brain_epoch=2, actor=self.ACTOR, **approval))

    def test_audit_refuses_effects_after_goal_completion_or_replacement(self):
        audit = brain_delegation.audit_delegated_effect
        goal, mission, _, binding = self._granted_retry()
        before = self._mission_effect(goal, mission, binding)
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": goal.id,
            "brain_epoch": 2, "agent_role": "operator", "action": "complete",
        }, {"creator": self.ACTOR})
        after = self._mission_effect(goal, mission, binding)
        self.assertTrue(audit(self.graph, before))
        self.assertFalse(audit(self.graph, after))
        other_goal, other_mission, _, other_binding = self._granted_retry(
            self._goal("g3"))
        kept = self._mission_effect(other_goal, other_mission, other_binding)
        self.graph.put_edge(self._goal("g4").id, other_goal.id, "supersedes")
        replaced = self._mission_effect(other_goal, other_mission, other_binding)
        self.assertTrue(audit(self.graph, kept))
        self.assertFalse(audit(self.graph, replaced))


class LiveNarrowingTest(NativeGrantFixture):
    """A revoked Autopilot goal or a narrowed setting refuses the next
    delegated effect under a binding issued before the change; a replay
    still judges only the recorded card."""

    def setUp(self):
        super().setUp()
        self.settings = {"brain.decision_mode": brain_delegation.AUTONOMOUS,
                         "brain.always_ask": []}
        for name in ("get_enum", "get_globs"):
            real = getattr(policy, name)
            patcher = mock.patch.object(policy, name, side_effect=lambda key, real=real: (
                self.settings[key] if key in self.settings else real(key)))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _refusal(self, check, **kwargs):
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            check(self.graph, **kwargs)
        return caught.exception.code, caught.exception.detail

    def _approval_kwargs(self, mission):
        return {"mission_id": mission.id, "mission_version": "sha256:v",
                "world_digest": "sha256:w", "mission_digest": mission.digest,
                "base_commit": "base", "repository_identity": self.IDENTITY,
                "brain_epoch": 2, "actor": self.ACTOR}

    def _issued(self, **grant):
        goal, idea = self._goal(), self._idea()
        mission = self._mission(idea_id=idea.id, state="SPEC_READY")
        self._plan_event(goal, idea, {"mission_id": mission.id})
        planned = self._idea("Ship the next tool")
        self._grant(goal, idea_ids=[idea.id, planned.id], **grant)
        plan = brain_delegation.active_plan_grant(self.graph, **self._plan_kwargs(planned))
        approval = brain_delegation.active_mission_approval(
            self.graph, **self._approval_kwargs(mission))
        self.assertIsNotNone(plan)
        self.assertIsNotNone(approval)
        return goal, planned, plan, mission, approval

    def test_the_delegations_revoke_pause_refuses_the_next_effect(self):
        goal, planned, plan, mission, approval = self._issued()
        revoke = delegations._goal_revoke("active")
        self.assertEqual(revoke["body"], {"message": "/pause", "agent_role": "operator"})
        # What the Operator Brain records for that message.
        self.graph.put_node("Event", {
            "repo_root": "/repo", "goal_id": goal.id, "action": "pause", "detail": None,
            "report": "Goal pause.", "kind": delegations.GOAL_LIFECYCLE_KIND,
            "brain_epoch": 2, "agent_role": "operator"}, {"creator": self.ACTOR})
        for check, kwargs in (
                (brain_delegation.require_plan_queued,
                 dict(delegation=plan, **self._plan_kwargs(planned))),
                (brain_delegation.require_mission_approval,
                 dict(delegation=approval, **self._approval_kwargs(mission)))):
            with self.subTest(check=check.__name__):
                self.assertEqual(self._refusal(check, **kwargs),
                                 ("brain.delegation.goal_inactive", goal.id))

    def test_the_manual_mode_refuses_a_supervised_binding(self):
        _, planned, plan, mission, approval = self._issued()
        self.settings[brain_delegation.DECISION_MODE_KEY] = brain_delegation.MANUAL
        self.assertEqual(
            self._refusal(brain_delegation.require_plan_queued,
                          delegation=plan, **self._plan_kwargs(planned)),
            ("brain.delegation.mode_narrowed", brain_delegation.MANUAL))
        self.assertEqual(
            self._refusal(brain_delegation.require_mission_approval,
                          delegation=approval, **self._approval_kwargs(mission)),
            ("brain.delegation.mode_narrowed", brain_delegation.MANUAL))
        self.settings[brain_delegation.DECISION_MODE_KEY] = brain_delegation.SUPERVISED
        self.assertEqual(brain_delegation.require_plan_queued(
            self.graph, delegation=plan, **self._plan_kwargs(planned)), plan)

    def test_the_supervised_mode_refuses_only_the_autonomous_classes(self):
        self.make_service()
        tags =["operator-brain", "standing-intent", "brain-epoch-2", brain_autopilot.SCOPE_TAG]
        goal = self.graph.put_node("Memory", {
            "statement": brain_autopilot.AUTOPILOT_STATEMENT, "kind": "constraint",
            "tags": tags, "scope": {"repo_root": "/repo"}}, {"creator": self.ACTOR})
        built, queued = (self.graph.put_node("Idea", {
            "text": text, "status": "queued", "repository_root": "/repo"}, {"creator": "brian"})
            for text in ("Ship the tool", "Ship the next tool"))
        mission = self._mission(idea_id=built.id, state="DRAFT_READY")
        self._plan_event(goal, built, {"mission_id": mission.id})
        self.mission_row(mission.id, "DRAFT_READY")
        self.graph.put_node("Event", {"kind": "workflow.transition", "mission": mission.id,
                                      "state": "DRAFT_READY"}, {"creator": "agentos"})
        self._grant(goal, scope_kind=brain_delegation.SCOPE_REPOSITORY,
                    decision_mode=brain_delegation.AUTONOMOUS)
        deploy_kwargs = dict(action="land", mission_id=mission.id,
                             repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        land = brain_delegation.active_deploy(self.graph, **deploy_kwargs)
        plan = brain_delegation.active_plan_grant(self.graph, **self._plan_kwargs(queued))
        self.assertIsNotNone(land)
        self.assertIsNotNone(plan)
        self.settings[brain_delegation.DECISION_MODE_KEY] = brain_delegation.SUPERVISED
        self.assertEqual(
            self._refusal(brain_delegation.require_deploy, delegation=land, **deploy_kwargs),
            ("brain.delegation.mode_narrowed", brain_delegation.SUPERVISED))
        self.assertEqual(brain_delegation.require_plan_queued(
            self.graph, delegation=plan, **self._plan_kwargs(queued)), plan)

    def test_an_always_ask_category_refuses_and_a_replay_judges_the_card(self):
        goal, planned, plan, mission, approval = self._issued()
        effect = self._delegated_plan_event(goal, planned, plan)
        self.settings[brain_delegation.ALWAYS_ASK_KEY] = ["planning"]
        self.assertEqual(
            self._refusal(brain_delegation.require_plan_queued,
                          delegation=plan, **self._plan_kwargs(planned)),
            ("brain.delegation.always_ask", "planning"))
        self.assertEqual(brain_delegation.require_mission_approval(
            self.graph, delegation=approval, **self._approval_kwargs(mission)), approval)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, effect))
        self.settings[brain_delegation.DECISION_MODE_KEY] = brain_delegation.MANUAL
        decision, *_ = brain_delegation._require_grant(
            self.graph, plan, action_class=brain_trust.CLASS_PLAN_QUEUED,
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR,
            before_id=effect.id)
        self.assertEqual(decision.id, plan["decision_id"])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, effect))


class DerivedIdeaGrantTest(NativeGrantFixture):
    def setUp(self):
        super().setUp()
        self.goal = self._goal("Repair failures\n## Budget\nderived_ideas 2\n"
                               "## Derivation paths\nsrc, tests/test_tool.py")
        self.contract = parse_goal_contract(self.goal.payload["statement"])
        self.seed = self._idea()
        self.mission = self._mission(idea_id=self.seed.id)
        self.decision = self._grant(self.goal, idea_ids=[self.seed.id],
                                    mission_ids=[self.mission.id])
        self.evidence = self._evidence()

    def _evidence(self, **overrides):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.goal_acceptance", "signal": "failed",
            "standing_intent_id": self.goal.id, **overrides}, {"creator": self.ACTOR})

    def _derived_kwargs(self, **overrides):
        return {"evidence_id": self.evidence.id,
                "text": f"Repair failure\n## Evidence\n{self.evidence.id}\n"
                "## Writable paths\nsrc/tool.py",
                "contract": self.contract, "repository_identity": self.IDENTITY,
                "brain_epoch": 2, "actor": self.ACTOR, **overrides}

    def _binding(self, **overrides):
        return brain_delegation.active_derived_idea_grant(
            self.graph, **self._derived_kwargs(**overrides))

    def _effect(self, binding, **overrides):
        kwargs = self._derived_kwargs()
        idea = self.graph.put_node("Idea", {
            "text": kwargs["text"], "status": "queued", "repository_root": "/repo"},
            {"creator": self.ACTOR})
        event = self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "action": "submit_idea",
            "status": "success", "authorization_mode": "goal_delegated",
            "action_class": "derived_idea", "repository_identity": self.IDENTITY,
            "standing_intent_id": self.goal.id, "brain_epoch": 2, "agent_role": "operator",
            "target": {"evidence_id": kwargs["evidence_id"], "text": kwargs["text"]},
            "result": {"idea_id": idea.id}, "goal_delegation": binding, **overrides,
        }, {"creator": self.ACTOR})
        return event, idea

    def _refused(self, code, *, delegation=None, **overrides):
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_derived_idea(
                self.graph, delegation=delegation or {"decision_id": self.decision.id},
                **self._derived_kwargs(**overrides))
        self.assertEqual(caught.exception.code, "brain.delegation." + code)

    def test_binding_active_grant_and_provenance_round_trip(self):
        binding = self._binding()
        self.assertIsNotNone(binding)
        self.assertEqual(binding["evidence_digest"], self.evidence.digest)
        self.assertEqual((binding["budget_limit"], binding["derived_consumed"]), (2, 0))
        self.assertEqual(brain_delegation.DerivedIdeaGrantBinding(**binding).as_dict(), binding)
        self.assertEqual(brain_delegation.require_derived_idea(
            self.graph, delegation=binding, **self._derived_kwargs()), binding)
        target = {key: self._derived_kwargs()[key] for key in ("evidence_id", "text")}
        proposal = {"action": "submit_idea", "target": target}
        self.assertEqual(brain_delegation.delegated_provenance(
            self.graph, service=None, classification=brain_trust.classify_action(proposal),
            proposal=proposal, context={"goal_id": self.goal.id}, eligible={"eligible": True},
            mode="ask_first", repository_identity=self.IDENTITY, brain_epoch=2,
            actor=self.ACTOR), binding)
        self.assertIn("derived Ideas", self.decision.payload["question"])
        self.assertIn("budget of 2", self.decision.payload["question"])

    def test_evidence_paths_contract_and_authority_refusals(self):
        self._refused("evidence_out_of_scope", evidence_id="missing")
        for overrides, code in (
                ({"standing_intent_id": "foreign"}, "evidence_out_of_scope"),
                ({"kind": "unknown"}, "evidence_kind_not_derivable"),
                ({"signal": "passed"}, "evidence_kind_not_derivable"),
                ({"signal": "unavailable"}, "evidence_kind_not_derivable")):
            self._refused(code, evidence_id=self._evidence(**overrides).id)
        text = self._derived_kwargs()["text"]
        for changed, code in ((text.replace(self.evidence.id, "wrong"), "evidence_not_cited"),
                              (text.replace("src/tool.py", "other/x.py"), "derivation_path_out_of_scope"),
                              (text.replace("src/tool.py", "agentos/policy.py"), "enforcement_path")):
            self._refused(code, text=changed)
        for overrides in ({"repository_identity": "foreign"}, {"brain_epoch": 1},
                          {"contract": replace(self.contract, derived_idea_budget=20)}):
            self._refused("contract_invalid", **overrides)
        self._refused("decision_untrusted", actor="mallory")
        binding = self._binding()
        self._refused("binding_stale", delegation={**binding, "text_digest": "altered"})

    def test_recovery_evidence_requires_a_covered_mission_edge(self):
        diagnosis = self._diagnosis(self.mission)
        text = self._derived_kwargs()["text"].replace(self.evidence.id, diagnosis.id)
        self._refused("evidence_out_of_scope", evidence_id=diagnosis.id, text=text)
        self.graph.put_edge(diagnosis.id, self.mission.id, "derived_from")
        self.assertIsNotNone(self._binding(evidence_id=diagnosis.id, text=text))
        foreign = self._diagnosis(self._mission())
        self.graph.put_edge(foreign.id, foreign.payload["mission_id"], "derived_from")
        self._refused("evidence_out_of_scope", evidence_id=foreign.id)

    def test_monitor_evidence_cannot_use_a_model_event(self):
        # A model-written episode under a Goal that selected no monitor.
        self.evidence = self._evidence(kind="operator_brain.monitor_episode", condition="front_door")
        self._refused("monitor_not_selected")
        self.assertIsNone(self._binding())

    def test_historical_grant_keeps_only_its_explicit_authority(self):
        # A card from before bindings existed carries none.
        historical = self.graph.put_node("Decision", {
            **{key: value for key, value in self.decision.payload.items()
               if key != approval_binding.BINDING_FIELD},
            "action_classes": ["mission_approval", "plan_queued", "retry", "planning_answer"]},
            {"creator": self.ACTOR})
        self.graph.put_edge(historical.id, self.goal.id, "decides")
        self._authorize(historical)
        original = dict(historical.payload)
        self._refused("contract_invalid", delegation={"decision_id": historical.id})
        plan = brain_delegation.active_plan_grant(self.graph, **self._plan_kwargs(self.seed))
        self.assertEqual(plan["decision_id"], historical.id)
        self._plan_event(self.goal, self.seed, {"mission_id": self.mission.id})
        approval = brain_delegation.active_mission_approval(
            self.graph, mission_id=self.mission.id, mission_version="v", world_digest="w",
            mission_digest="d", base_commit="base", repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR)
        self.assertEqual(approval["decision_id"], historical.id)
        retry = brain_delegation.active_retry_grant(
            self.graph, **self._retry_kwargs(self.mission, self._diagnosis(self.mission)))
        self.assertEqual(retry["decision_id"], historical.id)
        self._grant(self.goal, idea_ids=[self.seed.id], mission_ids=[self.mission.id])
        self.assertEqual(self.graph.get(historical.id).payload, original)
        missing = self.graph.put_node("Decision", {
            key: value for key, value in original.items() if key != "action_classes"},
            {"creator": self.ACTOR})
        self._refused("contract_invalid", delegation={"decision_id": missing.id})

    def test_budget_spans_grants_and_replay_ignores_later_closure(self):
        first, _ = self._effect(self._binding())
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, first))
        self._grant(self.goal, mission_ids=[self.mission.id])
        self.evidence = self._evidence(signal="failed", observation="new grant")
        second_binding = self._binding()
        self.assertEqual(second_binding["derived_consumed"], 1)
        second, _ = self._effect(second_binding)
        self._refused("derived_budget_exhausted")
        third, _ = self._effect({**second_binding, "derived_consumed": 2})
        self._refused("derived_history_unaccounted")
        self.assertIsNone(self._binding())
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": self.goal.id,
            "brain_epoch": 2, "agent_role": "operator", "action": "complete"},
            {"creator": self.ACTOR})
        for event, valid in ((first, True), (second, True), (third, False)):
            self.assertEqual(brain_delegation.audit_delegated_effect(self.graph, event), valid)

    def test_unrelated_floor_change_keeps_historical_order_and_consumed_budget(self):
        self.goal = self._goal(self.goal.payload['statement'] + '\nmaintenance')
        self.contract = parse_goal_contract(self.goal.payload['statement'])
        self.decision = self._grant(self.goal, idea_ids=[self.seed.id])
        self.evidence = self._evidence()
        first, _ = self._effect(self._binding())
        self.evidence = self._evidence(observation='second failure')
        second_binding = self._binding()
        second, _ = self._effect(second_binding)
        with mock.patch.object(brain_trust, 'FLOOR_MODULES',
                               (*brain_trust.FLOOR_MODULES, 'maintenance/guard.py')):
            contract = parse_goal_contract(self.goal.payload['statement'])
            self.assertTrue(contract.findings)
            audited = brain_delegation._audited_derivations(self.graph, self.goal.id,
                brain_epoch=2, actor=self.ACTOR)
            self.assertEqual([event.id for event in audited], [first.id, second.id])
            self.assertEqual(second_binding['derived_consumed'], 1)
            self.assertEqual(brain_delegation.derived_idea_board(self.graph, goal=self.goal,
                brain_epoch=2, actor=self.ACTOR)['derived_budget'], {'limit': 2, 'consumed': 2, 'remaining': 0})
            for key, value in (('derived_consumed', 0), ('budget_limit', 20), ('text_digest', 'changed')):
                forged = replace(second, payload={**second.payload, 'goal_delegation': {
                    **second_binding, key: value}})
                self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, forged), key)
            self._refused('derived_budget_exhausted', contract=contract)
            # Current validation errors other than a removed protected prefix
            # still invalidate history; this is not a general parser bypass.
            malformed = parse_goal_contract(self.goal.payload['statement'] + '\n../escape')
            with mock.patch.object(brain_delegation, 'parse_goal_contract', return_value=malformed):
                self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, first))

    def test_audit_rejects_tampering_missing_evidence_and_temporal_failures(self):
        binding = self._binding()
        event, _ = self._effect(binding)
        audit = brain_delegation.audit_delegated_effect
        for field in ("evidence_digest", "text_digest", "evidence_id", "goal_digest"):
            forged = replace(event, payload={**event.payload, "goal_delegation": {
                **binding, field: "missing-or-altered"}})
            self.assertFalse(audit(self.graph, forged), field)
        self.assertFalse(audit(self.graph, replace(event, id=binding["answer_id"])))
        self.assertFalse(audit(self.graph, event, owner_actors={"mallory"}))
        absent = replace(event, payload={**event.payload, "target": {
            **event.payload["target"], "evidence_id": "missing"}})
        self.assertFalse(audit(self.graph, absent))
        later = self._grant(self.goal, mission_ids=[self.mission.id])
        self._refused("contract_invalid", delegation={"decision_id": later.id})
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": self.goal.id,
            "brain_epoch": 2, "agent_role": "operator", "action": "pause"},
            {"creator": self.ACTOR})
        after, _ = self._effect(binding)
        self.assertFalse(audit(self.graph, after))
        self.assertTrue(audit(self.graph, event))

    def test_ordinary_owner_authorization_does_not_poison_derived_accounting(self):
        target = {'text': 'An ordinary owner-authorized request', 'engine': 'codex'}
        facts = {'action': 'submit_idea', 'action_class': brain_trust.CLASS_SUBMIT_IDEA,
            'standing_intent_id': self.goal.id, 'target': target, 'authorization_mode': 'ask_first',
            'ask_first': True, 'repository_identity': self.IDENTITY,
            'trust_contract_version': brain_trust.CONTRACT_VERSION, 'trust_band': brain_trust.BAND_NEVER_GRADUATING}
        decision = self.graph.put_node('Decision', {'kind': brain_trust.AUTHORIZATION_KIND, **facts},
                                       {'creator': self.ACTOR})
        self._authorize(decision)
        ordinary = self.graph.put_node('Event', {'kind': brain_trust.ACTION_EVENT_KIND, **facts,
            'status': 'success', 'authorization_id': decision.id}, {'creator': self.ACTOR})
        self.assertEqual(brain_delegation._derived_consumed(self.graph, self.goal.id,
            brain_epoch=2, actor=self.ACTOR), 0)
        self.assertIsNotNone(self._binding())
        tampered = replace(ordinary, payload={**ordinary.payload, 'target': {'text': 'Changed', 'engine': 'codex'}})
        self.assertFalse(brain_delegation._audited_ordinary_submission(self.graph, tampered,
            brain_epoch=2, actor=self.ACTOR))

    def test_removing_derived_evidence_or_markers_cannot_hide_unaccounted_history(self):
        binding = self._binding()
        event, _ = self._effect(binding)
        for overrides in ({'target': {'text': event.payload['target']['text'], 'engine': 'codex'}},
                          {'action_class': 'submit_idea', 'target': {'text': 'Ordinary?', 'engine': 'codex'}}):
            forged = replace(event, payload={**event.payload, **overrides})
            self.assertFalse(brain_delegation._audited_ordinary_submission(self.graph, forged,
                brain_epoch=2, actor=self.ACTOR))
        self.graph.put_node('Event', {**event.payload, 'action_class': 'submit_idea',
            'target': {'text': 'Ordinary?', 'engine': 'codex'}}, {'creator': self.ACTOR})
        self._refused('derived_history_unaccounted')

    def test_planning_requires_audited_same_goal_creation_and_unchanged_text(self):
        binding = self._binding()
        bad_event, unaudited = self._effect({**binding, "text_digest": "forged"})
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, bad_event))
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(unaudited)))
        event, idea = self._effect(binding)
        plan = brain_delegation.active_plan_grant(self.graph, **self._plan_kwargs(idea))
        self.assertIsNotNone(plan)
        planned = self._delegated_plan_event(self.goal, idea, plan)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, planned))
        other = self._grant(self._goal("Foreign"), idea_ids=[self.seed.id])
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_plan_queued(self.graph,
                delegation={"decision_id": other.id}, **self._plan_kwargs(idea))
        self.assertEqual(caught.exception.code, "brain.delegation.idea_out_of_scope")
        copy = self._idea(idea.payload["text"])
        self.graph.put_edge(copy.id, idea.id, "supersedes")
        self.assertIsNotNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(copy)))
        changed = self._idea(idea.payload["text"] + "\nExpand the work")
        self.graph.put_edge(changed.id, copy.id, "supersedes")
        self.assertIsNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(changed)))
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))


    def _projection(self):
        return brain_delegation.derived_idea_board(
            self.graph, goal=self.goal, brain_epoch=2, actor=self.ACTOR)

    def test_context_uses_validated_graph_and_contract_facts(self):
        kwargs = self._derived_kwargs()
        kwargs.pop("repository_identity")
        context = brain_delegation.derived_idea_context(self.graph, goal=self.goal, **kwargs)
        self.assertEqual(context, {
            "evidence_id": self.evidence.id, "evidence_kind": "operator_brain.goal_acceptance",
            "evidence_goal_id": self.goal.id, "goal_id": self.goal.id,
            "derived_budget_remaining": 2, "derivation_paths": self.contract.derivation_paths,
        })
        for overrides in (
                {"evidence_id": "missing"},
                {"evidence_id": self._evidence(signal="passed").id},
                {"evidence_id": self._evidence(standing_intent_id="foreign").id},
                {"contract": replace(self.contract, derived_idea_budget=20)},
                {"actor": "impostor"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(brain_delegation.derived_idea_context(
                    self.graph, goal=self.goal, **{**kwargs, **overrides}), {})

    def test_projection_is_read_only_bounded_deterministic_and_filters_evidence(self):
        eligible = [self.evidence, *(self._evidence(summary=f"Failure {i}") for i in range(12))]
        self._evidence(signal="passed")
        self._evidence(standing_intent_id="foreign")
        self._evidence(kind="unknown")
        before = self.graph.mutation_token()
        board = self._projection()
        self.assertEqual(board, self._projection())
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual([entry["id"] for entry in board["derivable_evidence"]],
                         sorted(node.id for node in eligible)[:10])
        for entry in board["derivable_evidence"]:
            self.assertEqual(set(entry), {"id", "kind", "mission_id", "summary"})
        self.assertEqual(board["derived_budget"], {"limit": 2, "consumed": 0, "remaining": 2})

    def test_projection_counts_only_audited_effects_and_omits_cited_evidence(self):
        binding = self._binding()
        forged, _ = self._effect({**binding, "text_digest": "forged"})
        self._effect(binding, action="plan_queued")
        self._idea("Unrelated Idea")
        self.assertEqual(self._projection()["derived_budget"]["consumed"], 0)
        self.assertEqual(self._projection()["derivable_evidence"], [])
        event, _ = self._effect(binding)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        self.assertEqual(self._projection(), {
            "derivable_evidence": [], "derived_budget": {"limit": 2, "consumed": 1, "remaining": 0,
                "unaccounted_actions": [forged.id]}})
        kwargs = self._derived_kwargs()
        kwargs.pop("repository_identity")
        context = brain_delegation.derived_idea_context(self.graph, goal=self.goal, **kwargs)
        self.assertEqual(context, {})
        self._refused('derived_history_unaccounted')

    def test_queued_citation_prevents_repeat_without_consuming_unaudited_budget(self):
        self.graph.put_node("Idea", {
            "text": self._derived_kwargs()["text"], "status": "queued",
            "tags": ["brain-derived", self.goal.id],
        }, {"creator": self.ACTOR})
        self.assertEqual(self._projection(), {
            "derivable_evidence": [], "derived_budget": {"limit": 2, "consumed": 0, "remaining": 2}})


class GoalRatificationFixture(NativeGrantFixture):
    """Disposable graph facts shared by batch and ledger regression cases."""

    _evidence = DerivedIdeaGrantTest._evidence
    _derived_kwargs = DerivedIdeaGrantTest._derived_kwargs
    _binding = DerivedIdeaGrantTest._binding
    _effect = DerivedIdeaGrantTest._effect
    _mission_effect = AuditDelegatedEffectTest._mission_effect

    def setUp(self):
        super().setUp()
        self.make_service()
        self.goal = self._goal("Finish repairs\n## Budget\nderived_ideas 2\n"
                               "## Derivation paths\nsrc")
        self.contract = parse_goal_contract(self.goal.payload["statement"])
        self.mission = self._mission(repository={"root": "/repo"})
        self.grant = self._grant(self.goal, mission_ids=[self.mission.id])
        self.evidence = self._evidence()
        self.derived, self.derived_idea = self._effect(self._binding())
        self.derived_mission = self._mission(
            idea_id=self.derived_idea.id, repository={"root": "/repo"})
        owner_answer = brain_delegation._owner_answer(
            self.graph, self.grant, actor=self.ACTOR)
        head = brain_delegation._grant_head(self.grant, owner_answer, self.IDENTITY)
        self.approval = self._mission_effect(
            self.goal, self.mission, {**head, "mission_id": self.mission.id,
                                     "action_class": "mission_approval"}, action="approve")
        for mission in (self.mission, self.derived_mission):
            self.settle(mission)

    def settle(self, mission, state="MERGED"):
        self.mission_row(mission.id, state, run_id=mission.id)
        self.graph.put_node("Receipt", {
            "effect": "merge", "run": mission.id, "sha": "a" * 40},
            {"creator": "agentos"})

    def set_state(self, mission, state):
        self.set_mission_state(mission.id, state)

    def acceptance(self, mission, signal="passed", **overrides):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.goal_acceptance", "mission_id": mission.id,
            "standing_intent_id": self.goal.id, "goal_digest": self.goal.digest,
            "merge_commit": "a" * 40, "signal": signal, "repo_root": "/repo",
            "brain_epoch": 2, "agent_role": "operator", **overrides},
            {"creator": self.ACTOR})

    def batch(self):
        return brain_delegation.goal_ratification_batch(
            self.graph, goal=self.goal, brain_epoch=2,
            actor=self.ACTOR, owner_actors={"brian"})

    def card(self, **overrides):
        decision = self.graph.put_node("Decision", {**self.batch(), **overrides},
                                       {"creator": self.ACTOR})
        self.graph.put_edge(decision.id, self.goal.id, "decides")
        return decision

    def answer_card(self, decision, choice="ratify", **overrides):
        answer = self.graph.put_node("Answer", {
            "choice": choice, "approver": "brian", "decision": decision.id, **overrides},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return answer


class GoalRatificationBatchTest(GoalRatificationFixture):
    def test_dependency_delivered_reads_workflow_state_not_payload(self):
        # 2026-09-10: step 1/8 merged, yet step 2/8 stayed "blocked by the
        # dependency record" because the rule read payload["state"], which
        # Mission nodes never carry; the reducer projection owns state.
        goal = self._goal()
        predecessor = self._idea("Base")
        dependent = self._idea(
            f"Follow-up\n\n## Dependencies\n{predecessor.id}")
        mission = self._mission(work_binding={"work_id": predecessor.id})
        self.mission_row(mission.id, "RUNNING", run_id=mission.id)
        self.assertEqual(
            [u["node_id"] for u in brain_delegation.unmet_dependencies(
                self.graph, dependent)], [predecessor.id])
        self.set_state(mission, "MERGED")
        self.assertEqual(
            brain_delegation.unmet_dependencies(self.graph, dependent), [])
        self._grant(goal, idea_ids=[predecessor.id, dependent.id])
        self.assertIsNotNone(brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(dependent)))
        # A Mission-ID dependency follows the same authority.
        by_mission = self._idea(f"By mission\n\n## Dependencies\n{mission.id}")
        self.assertEqual(
            brain_delegation.unmet_dependencies(self.graph, by_mission), [])

    def test_batch_is_read_only_and_keeps_approval_and_derived_outcomes(self):
        self.acceptance(self.mission)
        self.acceptance(self.derived_mission, "failed")
        before = self.write_position()
        batch = self.batch()
        self.assertEqual(self.write_position(), before)
        self.assertEqual(batch["action_classes"], ["derived_idea", "mission_approval"])
        self.assertEqual({e["action_event_id"] for e in batch["effects"]},
                         {self.approval.id, self.derived.id})
        self.assertTrue(all(e["audit"] is True for e in batch["effects"]))
        self.assertTrue(all(e["terminal_state"] == "MERGED" for e in batch["effects"]))
        self.assertEqual([e["mission_id"] for e in batch["effects"]],
                         [self.derived_mission.id, self.mission.id])
        question = brain_delegation.goal_ratification_question(batch)
        for fragment in ("2 delegated effects", "derived_idea, mission_approval",
                         "2 merged", "1 passed acceptance", "audit passed",
                         "terminal MERGED", "acceptance failed", "once per eligible class per Goal"):
            self.assertIn(fragment, question)

    def test_acceptance_is_latest_exact_mission_commit_goal_and_repository(self):
        self.assertTrue(all(e["acceptance_signal"] == "not_recorded"
                            for e in self.batch()["effects"]))
        self.acceptance(self.mission)
        self.acceptance(self.mission, "failed")
        for overrides in ({"merge_commit": "b" * 40}, {"mission_id": "other"},
                          {"standing_intent_id": "other"}, {"goal_digest": "other"},
                          {"repo_root": "/other"}, {"brain_epoch": 1}):
            self.acceptance(self.mission, **overrides)
        self.assertEqual([e["acceptance_signal"] for e in self.batch()["effects"]],
                         ["not_recorded", "failed"])

    def test_filters_foreign_effects_retains_failed_audits_and_missing_outcomes(self):
        for overrides in ({"standing_intent_id": self._goal("other").id},
                          {"repository_identity": "other"}, {"status": "failed"}):
            self.graph.put_node("Event", {**self.approval.payload, **overrides},
                                {"creator": self.ACTOR})
        forged = self.graph.put_node("Event", {
            **self.approval.payload, "goal_delegation": {}}, {"creator": self.ACTOR})
        self.admin.execute("DELETE FROM agentos.missions WHERE workspace_id=%s AND id=%s",
                           (self.scope.workspace, self.derived_mission.id))
        effects = self.batch()["effects"]
        self.assertEqual(len(effects), 3)
        self.assertFalse(next(e for e in effects if e["action_event_id"] == forged.id)["audit"])
        self.assertIsNone(effects[0]["terminal_state"])
        question = brain_delegation.goal_ratification_question(self.batch())
        self.assertIn("audit failed", question)
        self.assertIn("terminal missing", question)

    def test_foreign_mission_and_missing_merge_receipt_never_pass_acceptance(self):
        foreign = self._mission(idea_id=self.derived_idea.id, repository={"root": "/other"})
        self.settle(foreign)
        self.acceptance(foreign)
        self.assertIsNone(self.batch()["effects"][0]["mission_id"])
        # Graph nodes are append-only: point the Build at a run with no
        # merge Receipt instead of deleting the Receipt.
        self.set_mission_state(self.mission.id, "MERGED", run_id="run-without-receipt")
        self.acceptance(self.mission)
        self.assertEqual(self.batch()["effects"][1]["acceptance_signal"], "not_recorded")

    def test_completion_opens_one_card_after_event_even_after_answer(self):
        from agentos.brain import BrainError, OperatorBrain
        from tests.test_brain import Service, ScriptedTransport
        service = Service(self.graph, {"claude": ScriptedTransport()})
        brain = OperatorBrain(service, "/repo")
        with mock.patch.object(service.notifier, "notify") as notify:
            completed = brain.conversational_intent("/complete Delivered")
            decision = notify.call_args.args[0]
            self.assertLess(completed["event_id"], decision.id)
            self.assertEqual(decision.payload["kind"], brain_trust.GOAL_RATIFICATION_KIND)
            self.assertEqual(decision.payload["options"], ["ratify", "reverse"])
            self.assertTrue(all(e["audit"] for e in decision.payload["effects"]))
            self.answer_card(decision)
            with self.assertRaises(BrainError):
                brain.conversational_intent("/complete Delivered")
            brain_delegation.open_goal_ratification(brain, self.goal.id, brain_epoch=2)
            self.assertEqual(notify.call_count, 1)

    def test_completion_without_delegated_effects_opens_no_card(self):
        from agentos.brain import OperatorBrain
        from tests.test_brain import Service, ScriptedTransport
        service = Service(self.graph, {"claude": ScriptedTransport()})
        brain = OperatorBrain(service, "/repo")
        self._goal("A new Goal without effects")
        with mock.patch.object(service.notifier, "notify") as notify:
            brain.conversational_intent("/complete Nothing delegated")
            notify.assert_not_called()


class DelegatedRetryServiceBoundaryTest(NativeRows, NativeGraphCase):
    """The retry grant is re-validated by the real MissionService at claim
    time against LIVE mission state and LIVE consumed attempts, and a retry
    binding can never approve."""

    ACTOR = "operator-brain"

    def setUp(self):
        super().setUp()
        self.refuse_sqlite()
        self.service = self.make_service()
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        self.mission = self.graph.put_node("Mission", {
            "goal": "build", "writable_paths": ["src/x.py"],
            "repository": {"root": str(self.repo), "base_commit": "base"},
        }, {"creator": "test"})
        self.mission_row(self.mission.id, "RECOVERY_REQUIRED")
        self.identity = self.service._canonical_repository_identity(
            self.mission.payload["repository"])
        goal = self.graph.put_node("Memory", {
            "statement": f"Shepherd {self.mission.id}", "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
            "scope": {"repo_root": str(self.repo)},
        }, {"creator": self.ACTOR})
        decision, _ = brain_delegation.create_decision(
            self.graph, goal=goal, idea_ids=[], mission_ids=[self.mission.id],
            repo_root=str(self.repo), repository_identity=self.identity,
            brain_epoch=2, actor=self.ACTOR)
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.diagnosis = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "mission_id": self.mission.id, "failure_class": "receipt_invalid",
            "disposition": "retry_pipeline", "summary": "retry once",
            "evidence": {}, "blockers": [], "remediation_weight": None,
            "proposed_action": {"action": "retry_pipeline",
                                "target": {"mission_id": self.mission.id}},
            "budget_limit": 1, "digest": "sha256:diag",
        }, {"creator": self.ACTOR})
        self.version = self.service.operator_mission_version(self.mission.id)
        self.binding = brain_delegation.active_retry_grant(
            self.graph, action="retry_pipeline", mission_id=self.mission.id,
            mission_version=self.version, world_digest="sha256:w",
            mission_state="RECOVERY_REQUIRED", diagnosis_id=self.diagnosis.id,
            diagnosis_digest="sha256:diag", attempts_consumed=0,
            repository_identity=self.identity, brain_epoch=2, actor=self.ACTOR)
        self.assertIsNotNone(self.binding)

    def claim(self, *, actor=None, **override):
        return self.service.claim_operator_brain_action(
            mission_id=self.mission.id, mission_version=self.version,
            world_digest="sha256:w", action="retry_pipeline",
            actor=actor or self.ACTOR,
            goal_delegation={**self.binding, **override})

    def test_claim_admits_once_inside_budget_and_records_the_grant(self):
        claimed = self.claim()
        self.assertEqual(claimed["status"], "claimed")
        claim = self.graph.require(claimed["claim_id"])
        self.assertEqual(claim.payload["goal_delegation"]["action_class"],
                         "retry")
        self.assertEqual(self.claim()["status"], "duplicate")

    def test_claim_refuses_when_the_budget_moved_live(self):
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_pipeline",
            "status": "success", "authorization_mode": "goal_delegated",
            "goal_delegation": {"action_class": "retry",
                                "mission_id": self.mission.id,
                                "action": "retry_pipeline"},
        }, {"creator": self.ACTOR})
        with self.assertRaises(ServiceError) as caught:
            self.claim()
        self.assertEqual(caught.exception.code,
                         "brain.delegation.retry_budget_exhausted")

    def test_claim_refuses_when_the_state_moved_live(self):
        self.set_mission_state(self.mission.id, "RUNNING")
        self.version = self.service.operator_mission_version(self.mission.id)
        with self.assertRaises(ServiceError) as caught:
            self.claim()
        self.assertEqual(caught.exception.code,
                         "brain.delegation.retry_state_invalid")

    def test_claim_refuses_tampered_binding_and_non_operator_actor(self):
        with self.assertRaises(ServiceError) as caught:
            self.claim(attempts_consumed=-1)
        self.assertEqual(caught.exception.code, "brain.delegation.binding_stale")
        with self.assertRaises(ServiceError) as caught:
            self.claim(actor="brian")
        self.assertEqual(caught.exception.code,
                         "brain.delegation.operator_required")
        with self.assertRaises(ServiceError) as caught:
            self.claim(action_class="plan_queued")
        self.assertEqual(caught.exception.code,
                         "brain.delegation.contract_invalid")

    def test_claim_admits_only_the_bound_action(self):
        with self.assertRaises(ServiceError) as caught:
            self.service.claim_operator_brain_action(
                mission_id=self.mission.id, mission_version=self.version,
                world_digest="sha256:w", action="retry_run",
                actor=self.ACTOR, goal_delegation=dict(self.binding))
        self.assertEqual(caught.exception.code,
                         "brain.delegation.contract_invalid")
        self.assertEqual(caught.exception.detail,
                         {"claimed": "retry_run", "bound": "retry_pipeline"})

    def test_retry_binding_can_never_approve(self):
        from agentos.mission import mission_digest
        ready = self.graph.put_node("Mission", {
            "goal": "ready", "writable_paths": ["src/y.py"],
            "repository": {"root": str(self.repo), "base_commit": "base"},
        }, {"creator": "test"})
        self.mission_row(ready.id, "SPEC_READY")
        # MissionService.approve first validates the composed obligation
        # contract; the delegation class guard lives in the shared mixin
        # approval it then delegates to, which is the boundary under test.
        with self.assertRaises(ServiceError) as caught:
            brain_delegation.ServiceMixin.approve(
                self.service, mission_id=ready.id,
                digest=mission_digest(dict(ready.payload)),
                base_commit="base", approver=self.ACTOR,
                goal_delegation=self.binding)
        self.assertEqual(caught.exception.code,
                         "brain.delegation.contract_invalid")


if __name__ == "__main__":
    unittest.main()


class MergedOriginCacheTest(GoalRatificationFixture):
    def test_merged_origins_are_resolved_once_per_merged_set(self):
        # 2026-10-13: resolving every merged Mission's origin per dependency
        # made the progress pass take about a minute per target.
        predecessor = self._idea("Base")
        dependents = [self._idea(f"Follow-up {n}\n\n## Dependencies\n{predecessor.id}")
                      for n in range(3)]
        mission = self._mission(work_binding={"work_id": predecessor.id})
        self.mission_row(mission.id, "RUNNING", run_id=mission.id)
        self.set_state(mission, "MERGED")
        self.assertEqual(brain_delegation.unmet_dependencies(self.graph, dependents[0]), [])
        with mock.patch.object(brain_delegation, "resolve_origin_idea",
                               wraps=brain_delegation.resolve_origin_idea) as resolved:
            for dependent in dependents[1:]:
                self.assertEqual(brain_delegation.unmet_dependencies(self.graph, dependent), [])
        self.assertEqual(resolved.call_count, 0, "one origin walk serves every dependency check")
        later = self._mission(work_binding={"work_id": dependents[0].id})
        self.mission_row(later.id, "RUNNING", run_id=later.id)
        self.set_state(later, "MERGED")
        self.assertIn(dependents[0].id, brain_delegation._merged_origin_ideas(self.graph),
                      "a new merge refreshes the cached origins")

    def test_a_new_merge_resolves_only_the_new_mission(self):
        # 2026-11-10: every merge re-resolved every merged Mission's origin
        # in each process, which loaded the core database.
        first, second = self._idea("First"), self._idea("Second")
        mission = self._mission(work_binding={"work_id": first.id})
        self.mission_row(mission.id, "RUNNING", run_id=mission.id)
        self.set_state(mission, "MERGED")
        self.assertIn(first.id, brain_delegation._merged_origin_ideas(self.graph))
        later = self._mission(work_binding={"work_id": second.id})
        self.mission_row(later.id, "RUNNING", run_id=later.id)
        self.set_state(later, "MERGED")
        with mock.patch.object(brain_delegation, "resolve_origin_idea",
                               wraps=brain_delegation.resolve_origin_idea) as resolved:
            origins = brain_delegation._merged_origin_ideas(self.graph)
        self.assertEqual({first.id, second.id} & origins, {first.id, second.id})
        self.assertEqual([call.args[1].id for call in resolved.call_args_list], [later.id])
