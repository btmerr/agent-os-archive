"""Durable Operator Brain trust-ledger and fail-closed gate tests."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import brain_trust
from agentos import server as server_module
from agentos.brain import OperatorBrain
from agentos.ids import content_digest
from agentos.storage.project_graph import ProjectGraph

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_brain import Service, ScriptedTransport, proposal
from tests.test_brain_delegation import GoalRatificationFixture, GrantFixture


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def guidance_memory(graph, kind, repository, source_id, statement, **claims):
    """Even owner-authored guidance remains memory, not a new grant."""
    return graph.put_node("Memory", {
        "kind": "constraint", "tags": [kind], "statement": statement,
        "scope": {"repo_root": repository},
        "source": {"node_id": source_id, "node_type": "Decision"}, **claims,
    }, {"creator": "brian"})


class DerivedIdeaEligibilityTest(unittest.TestCase):
    def setUp(self):
        self.proposal = {"action": "submit_idea", "target": {
            "evidence_id": "E1", "text": "Fix failure\n## Evidence\nE1\n"
            "## Writable paths\nsrc/tool.py, tests/test_tool.py"}}
        self.context = {"evidence_id": "E1", "evidence_kind":
                        "operator_brain.goal_acceptance", "goal_id": "G1",
                        "evidence_goal_id": "G1", "derived_budget_remaining": 2,
                        "derivation_paths": ["src", "tests"]}

    def test_classification_eligibility_and_graduation(self):
        classification = brain_trust.classify_action(self.proposal)
        self.assertEqual(classification, brain_trust.Classification(
            brain_trust.CLASS_DERIVED_IDEA, brain_trust.BAND_GRADUATING))
        self.assertEqual(brain_trust.DERIVED_IDEA_EVIDENCE_KINDS, frozenset({
            "operator_brain.goal_acceptance", "operator_brain.recovery_diagnosis",
            "operator_brain.monitor_episode"}))
        eligible = brain_trust.eligibility(
            classification, self.proposal, context=self.context)
        self.assertTrue(eligible["eligible"])
        self.assertEqual(brain_trust.authorization_mode(
            classification, eligible, {"graduated": True}), "do_and_report")
        for value in (None, "", " ", False, 1, []):
            self.assertEqual(brain_trust.classify_action({
                "action": "submit_idea", "target": {"evidence_id": value}}),
                brain_trust.Classification(brain_trust.CLASS_SUBMIT_IDEA,
                                           brain_trust.BAND_NEVER_GRADUATING))

    def test_refusals_are_distinct_and_required_sections_fail_closed(self):
        cases = [
            ({"evidence_id": "E2"}, None, "evidence_id_mismatch"),
            ({"evidence_kind": "unknown"}, None, "evidence_kind_not_derivable"),
            ({"evidence_kind": []}, None, "evidence_kind_not_derivable"),
            ({"evidence_goal_id": "G2"}, None, "evidence_out_of_scope"),
            ({"derived_budget_remaining": 0}, None, "derived_budget_exhausted"),
            ({"derived_budget_remaining": True}, None, "derived_budget_exhausted"),
        ]
        text = self.proposal["target"]["text"]
        for replacement in ("", "- E1", "`E1`", "E10", "E2\nE1"):
            cases.append(({}, text.replace("\nE1\n", f"\n{replacement}\n"),
                          "evidence_not_cited"))
        for path, reason in (("outside/file.py", "derivation_path_out_of_scope"),
                             ("src/../other.py", "derivation_path_out_of_scope"),
                             ("src/*.py", "derivation_path_out_of_scope"),
                             ("agentos/policy.py", "enforcement_path")):
            cases.append(({}, text.replace("src/tool.py", path), reason))
        cases.extend([
            ({}, text.split("## Writable paths")[0], "derivation_path_out_of_scope"),
            ({}, text + "\n## Evidence\nE1", "evidence_not_cited"),
            ({}, text + "\n## Writable paths\nsrc/x.py", "derivation_path_out_of_scope"),
        ])
        for context, changed_text, reason in cases:
            with self.subTest(context=context, text=changed_text):
                proposal = {**self.proposal, "target": {
                    **self.proposal["target"], "text": text if changed_text is None else changed_text}}
                result = brain_trust.eligibility(
                    brain_trust.classify_action(proposal), proposal,
                    context={**self.context, **context})
                self.assertEqual(result, {"eligible": False, "reason": reason})


class _RouteRequest:
    """Minimal response sink for the server's shared route dispatcher."""

    def __init__(self, command, path, *, body=None, actor="claude"):
        self.command = command
        self.status = None
        self.payload = None
        self._post_ctx = SimpleNamespace(
            body=body or {}, actor=actor, reservation=None, route=path,
            result=None, result_status=200, finished=False)

    def _send_json(self, value, status=200):
        self.status, self.payload = status, value

    def _agent_complete(self, _reservation, _route, value, status=200):
        self.status, self.payload = status, value


class BrainTrustLedgerTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.graph.state_root = self.root
        self.identity = str(self.repo.resolve())

    def provenance(self, *, repo=None, action_class="retry"):
        return {
            "trust_contract_version": brain_trust.CONTRACT_VERSION,
            "action_class": action_class,
            "trust_band": brain_trust.BAND_GRADUATING,
            "repository_identity": repo or self.identity,
            "eligibility": {"eligible": True, "reason": "test-proof"},
            "trust_snapshot": {
                "required_ratifications": 3,
                "consecutive_ratifications": 0,
                "graduated": False,
                "ratification_ids": [],
                "last_reversal_id": None,
            },
            "authorization_mode": "ask_first",
            "ask_first": True,
        }

    def authorized_outcome(
        self, *, choice="authorize", status="success", repo=None,
        action_class="retry", legacy=False,
    ):
        trust = {} if legacy else self.provenance(
            repo=repo, action_class=action_class)
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", "target": {"mission_id": "m"},
            **trust,
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": choice}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        if choice == "authorize":
            event = self.graph.put_node("Event", {
                "kind": brain_trust.ACTION_EVENT_KIND,
                "authorization_id": decision.id, "status": status,
                "action": "retry_run", "target": {"mission_id": "m"},
                **trust,
            }, {"creator": "operator-brain"})
            self.graph.put_edge(event.id, decision.id, "derived_from")
        return decision

    def test_authorization_binds_exact_action_world_and_trust_evidence(self):
        trust = self.provenance()
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", "target": {"mission_id": "m"},
            "mission_id": "m", "mission_version": "v1",
            "world_digest": "world-1", **trust,
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

        for changed in (
            {"world_digest": "world-2"},
            {"mission_version": "v2"},
            {"eligibility": {"eligible": False, "reason": "changed"}},
        ):
            with self.subTest(changed=changed):
                action = self.graph.put_node("Event", {
                    "kind": brain_trust.ACTION_EVENT_KIND,
                    "authorization_id": decision.id, "status": "success",
                    "action": "retry_run", "target": {"mission_id": "m"},
                    "mission_id": "m", "mission_version": "v1",
                    "world_digest": "world-1", **trust, **changed,
                }, {"creator": "operator-brain"})
                self.assertFalse(brain_trust.action_has_valid_authorization(
                    self.graph, action, owner_actors={"brian"}))

    def test_service_refuses_unmarked_answers_to_owner_only_decisions(self):
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "options": ["authorize", "reject"],
            "brain_epoch": 2, "agent_role": "operator"}, {"creator": brain_trust.OPERATOR_ACTOR})
        service = self.make_service()
        with self.assertRaisesRegex(Exception, "decision.owner_channel_required"):
            service.answer_decision(decision_id=decision.id, choice="authorize",
                                    approver="legacy-agent", channel=None)
        self.assertEqual(self.graph.neighbors(
            decision.id, edge_type="answers", direction="in"), [], "nothing recorded")
        service.answer_decision(decision_id=decision.id, choice="authorize",
                                approver="brian", channel="native")
        [(_, answer)] = self.graph.neighbors(decision.id, edge_type="answers", direction="in")
        self.assertEqual(answer.provenance.get("channel"), "native")

    def test_only_an_owner_channel_authorizes(self):
        from types import SimpleNamespace
        def answer(creator, channel):
            return SimpleNamespace(provenance={"creator": creator, "channel": channel})
        self.assertTrue(brain_trust.owner_authorization(answer("brian", "browser")))
        self.assertTrue(brain_trust.owner_authorization(answer("brian", "native")))
        # The MCP bearer and an unmarked phone record no channel.
        self.assertFalse(brain_trust.owner_authorization(answer("legacy-agent", None)))
        self.assertFalse(brain_trust.owner_authorization(answer("brian", None)))
        # The machine never authorizes itself, whatever the channel says.
        self.assertFalse(brain_trust.owner_authorization(answer("operator-brain", "browser")))
        self.assertFalse(brain_trust.owner_authorization(answer("policy:auto", "native")))
        self.assertIn(brain_trust.AUTHORIZATION_KIND, brain_trust.OWNER_ONLY_DECISION_KINDS)

    def test_forged_operator_provenance_cannot_authorize_or_earn_trust(self):
        trust = self.provenance()
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", "target": {"mission_id": "m"},
            **trust,
        }, {"creator": "mallory"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        action = self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND,
            "authorization_id": decision.id, "status": "success",
            "action": "retry_run", "target": {"mission_id": "m"},
            **trust,
        }, {"creator": "operator-brain"})

        self.assertFalse(brain_trust.action_has_valid_authorization(
            self.graph, action, owner_actors={"brian"}))
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def snapshot(self, *, repo=None, action_class="retry"):
        return brain_trust.trust_snapshot(
            self.graph, repo or self.identity, action_class,
            required_ratifications=3)

    def mission(self, state="MERGED"):
        mission = self.graph.put_node(
            "Mission", {"goal": "grade fixture"}, {"creator": "test"})
        if state is not None:
            transition = self.graph.put_node("Event", {
                "kind": "workflow.transition", "mission": mission.id,
                "state": state,
            }, {"creator": "test"})
            self.graph.put_edge(mission.id, transition.id, "produced")
        return mission

    def test_delegated_mission_grade_records_one_versioned_fact(self):
        mission = self.mission()
        grade = brain_trust.record_mission_grade(
            self.graph, mission.id, "keep",
            "claude, delegated by brian (grading)",
            "The approved outcome is complete.")
        self.assertEqual(grade.type, "Event")
        self.assertEqual(grade.payload, {
            "kind": brain_trust.MISSION_GRADE_KIND,
            "trust_contract_version": brain_trust.CONTRACT_VERSION,
            "mission_id": mission.id,
            "verdict": "keep",
            "actor": "claude, delegated by brian (grading)",
            "reasoning": "The approved outcome is complete.",
            "recorded_at": grade.payload["recorded_at"],
        })
        self.assertEqual(grade.provenance["creator"], grade.payload["actor"])

    def test_mission_grade_rejects_owner_and_non_delegated_actor(self):
        mission = self.mission()
        for actor in (
            "brian", "claude", "delegated by brian (grading)",
            "brian, delegated by brian (grading)",
        ):
            with self.subTest(actor=actor), self.assertRaises(
                    brain_trust.MissionGradeError) as raised:
                brain_trust.record_mission_grade(
                    self.graph, mission.id, "keep", actor,
                    "The approved outcome is complete.")
            self.assertEqual(raised.exception.code,
                             "brain.grade.actor_not_delegated")

    def test_reject_grade_records_its_reason(self):
        mission = self.mission("CANCELLED")
        grade = brain_trust.record_mission_grade(
            self.graph, mission.id, "reject",
            "claude, delegated by brian (grading)",
            "The mission did not satisfy the approved outcome.")
        self.assertEqual(grade.payload["verdict"], "reject")
        self.assertEqual(
            grade.payload["reasoning"],
            "The mission did not satisfy the approved outcome.")

    def test_mission_grade_replay_is_idempotent_per_mission_and_grader(self):
        mission = self.mission()
        arguments = (
            self.graph, mission.id, "keep",
            "claude, delegated by brian (grading)",
            "The approved outcome is complete.")
        first = brain_trust.record_mission_grade(*arguments)
        before = len(list(self.graph.iter_type("Event")))
        replay = brain_trust.record_mission_grade(*arguments)
        after = len(list(self.graph.iter_type("Event")))
        self.assertEqual(replay.id, first.id)
        self.assertEqual(after, before)

    def test_mission_grade_requires_reasoning_for_both_verdicts(self):
        mission = self.mission()
        for verdict in ("keep", "reject"):
            for reasoning in (None, "", "   "):
                with self.subTest(verdict=verdict, reasoning=reasoning), \
                        self.assertRaises(brain_trust.MissionGradeError) as raised:
                    brain_trust.record_mission_grade(
                        self.graph, mission.id, verdict,
                        "claude, delegated by brian (grading)", reasoning)
                self.assertEqual(raised.exception.code,
                                 "brain.grade.reasoning_required")
        with self.assertRaises(brain_trust.MissionGradeError) as raised:
            brain_trust.record_mission_grade(
                self.graph, mission.id, "keep",
                "claude, delegated by brian (grading)",
                "The mission is complete. A second sentence is not allowed.")
        self.assertEqual(raised.exception.code,
                         "brain.grade.reasoning_invalid")

    def test_mission_grade_requires_a_terminal_mission(self):
        mission = self.mission(None)
        with self.assertRaises(brain_trust.MissionGradeError) as raised:
            brain_trust.record_mission_grade(
                self.graph, mission.id, "keep",
                "claude, delegated by brian (grading)",
                "The approved outcome is complete.")
        self.assertEqual(raised.exception.code,
                         "brain.grade.mission_not_terminal")

    def test_mission_grades_do_not_change_trust_snapshot(self):
        mission = self.mission()
        before = self.snapshot()
        brain_trust.record_mission_grade(
            self.graph, mission.id, "keep",
            "claude, delegated by brian (grading)",
            "The approved outcome is complete.")
        self.assertEqual(self.snapshot(), before)

    def test_weekly_grades_rebuilds_only_the_trailing_seven_days(self):
        current = datetime(2026, 8, 10, 12, tzinfo=timezone.utc)
        recent = self.mission()
        old = self.mission("ALREADY_SATISFIED")
        recent_grade = brain_trust.record_mission_grade(
            self.graph, recent.id, "keep",
            "claude, delegated by brian (grading)",
            "The approved outcome is complete.", now=current - timedelta(days=2))
        brain_trust.record_mission_grade(
            self.graph, old.id, "reject",
            "gpt, delegated by brian (grading)",
            "The mission did not satisfy the approved outcome.",
            now=current - timedelta(days=8))
        self.assertEqual(
            brain_trust.weekly_grades(self.graph, now=current),
            [brain_trust.mission_grade_view(recent_grade)])

    def test_agent_grade_routes_use_shared_dispatch_and_typed_refusals(self):
        mission = self.mission()
        service = SimpleNamespace(graph=self.graph)
        post_path = f"/api/agent/v1/brain/missions/{mission.id}/grade"
        post = _RouteRequest("POST", post_path, body={
            "verdict": "keep", "reasoning": "The mission is complete.",
            "delegated_by": "brian",
        })
        self.assertTrue(server_module._dispatch_route_table(
            post, service, urlsplit(post_path), server_module._AUTH_AGENT,
            server_module._POST_ROUTES))
        self.assertEqual(post._post_ctx.result["actor"],
                         "claude, delegated by brian (grading)")

        get_path = "/api/agent/v1/brain/grades"
        get = _RouteRequest("GET", get_path)
        self.assertTrue(server_module._dispatch_route_table(
            get, service, urlsplit(get_path), server_module._AUTH_AGENT,
            server_module._GET_ROUTES))
        self.assertEqual(get.status, 200)
        self.assertEqual(get.payload["grades"][0]["mission_id"], mission.id)

        in_flight = self.mission(None)
        refused_path = (
            f"/api/agent/v1/brain/missions/{in_flight.id}/grade")
        refused = _RouteRequest("POST", refused_path, body={
            "verdict": "keep", "reasoning": "The mission is complete.",
            "delegated_by": "brian",
        })
        self.assertTrue(server_module._dispatch_route_table(
            refused, service, urlsplit(refused_path),
            server_module._AUTH_AGENT, server_module._POST_ROUTES))
        self.assertEqual(refused.status, 409)
        self.assertEqual(refused.payload["error"],
                         "brain.grade.mission_not_terminal")

    def test_harness_classification_has_permanent_graduating_and_denied_bands(self):
        cases = (
            ("approve", brain_trust.CLASS_MISSION_APPROVAL,
             brain_trust.BAND_NEVER_GRADUATING),
            ("cancel", brain_trust.CLASS_CANCEL_SUPERSEDE,
             brain_trust.BAND_NEVER_GRADUATING),
            ("land", brain_trust.CLASS_DEPLOY_ADJACENT,
             brain_trust.BAND_NEVER_GRADUATING),
            ("plan_queued", brain_trust.CLASS_PLAN_QUEUED,
             brain_trust.BAND_GRADUATING),
            ("retry_run", brain_trust.CLASS_RETRY,
             brain_trust.BAND_GRADUATING),
            ("toll_land", brain_trust.CLASS_TOLL_RERECORD,
             brain_trust.BAND_GRADUATING),
            ("fix_forward_ship", brain_trust.CLASS_TEST_EXPECTATION_FIX_FORWARD,
             brain_trust.BAND_GRADUATING),
            ("queue_gate_repair", brain_trust.CLASS_GATE_REPAIR,
             brain_trust.BAND_GRADUATING),
        )
        for action, action_class, band in cases:
            with self.subTest(action=action):
                classified = brain_trust.classify_action({
                    "action": action,
                    "action_class": "report_only", "band": "non_operational",
                })
                self.assertEqual((classified.action_class, classified.band),
                                 (action_class, band))
        denied = brain_trust.classify_action(
            {"action": "start_run"}, affected_paths=["agentos/policy.py"])
        self.assertEqual(denied.band, brain_trust.BAND_DENIED)
        self.assertEqual(denied.affected_enforcement_paths,
                         ("agentos/policy.py",))

    def test_unproven_eligibility_fails_closed_for_each_graduating_class(self):
        candidates = (
            ({"action": "plan_queued", "target": {"idea_id": "i"}}, {}),
            ({"action": "reply", "spec_correction": True,
              "target": {"conversation_id": "c", "message": "fix"}}, {}),
            ({"action": "retry_pipeline", "target": {"mission_id": "m"}}, {}),
            ({"action": "toll_land", "target": {}},
             {"composed_tree_measurements": {"loc": 1}}),
            ({"action": "fix_forward_ship", "target": {}},
             {"changed_files": ["tests/test_x.py"], "expectation_only": True}),
            ({"action": "queue_gate_repair", "target": {
                "candidate_sha": "a" * 40,
                "verdict_digest": "sha256:" + "b" * 64,
            }}, {}),
        )
        for candidate, context in candidates:
            with self.subTest(action=candidate["action"]):
                classified = brain_trust.classify_action(candidate)
                evidence = brain_trust.eligibility(
                    classified, candidate, context=context)
                self.assertFalse(evidence["eligible"])
                mode = brain_trust.authorization_mode(
                    classified, evidence, {"graduated": True})
                self.assertEqual(mode, "ask_first")

    def test_scoped_queued_idea_is_eligible_to_earn_planning_trust(self):
        proposal = {"action": "plan_queued", "target": {"idea_id": "i"}}
        classified = brain_trust.classify_action(proposal)
        evidence = brain_trust.eligibility(classified, proposal, context={
            "idea_id": "i", "idea_status": "queued",
            "idea_in_repository": True,
        })
        self.assertTrue(evidence["eligible"])
        self.assertEqual(evidence["reason"], "scoped_queued_idea")

    def test_complete_candidate_bound_gate_verdict_is_eligible(self):
        target = {
            "candidate_sha": "a" * 40,
            "verdict_digest": "sha256:" + "b" * 64,
        }
        proposal = {"action": "queue_gate_repair", "target": target}
        classified = brain_trust.classify_action(proposal)

        evidence = brain_trust.eligibility(
            classified, proposal, context={"gate_diagnosis": {
                **target, "complete": True,
                "disposition": "queue_repair_work",
            }})

        self.assertTrue(evidence["eligible"])
        self.assertEqual(
            evidence["reason"], "complete_candidate_bound_gate_verdict")

    def test_three_successful_authorized_actions_graduate_only_one_repo_class(self):
        for _ in range(3):
            self.authorized_outcome()
        snapshot = self.snapshot()
        self.assertEqual(snapshot["consecutive_ratifications"], 3)
        self.assertTrue(snapshot["graduated"])
        self.assertFalse(self.snapshot(repo="other-repository")["graduated"])
        self.assertFalse(self.snapshot(action_class="corrective_reply")["graduated"])

    def test_historical_snapshot_ignores_later_reversal_and_preallocated_ids(self):
        from agentos.ids import ulid
        decisions = [self.authorized_outcome() for _ in range(3)]
        earlier_id = ulid()
        cutoff = self.graph.put_node('Event', {'kind': 'fixture.cutoff'}, {'creator': 'fixture'})
        expected = self.snapshot()
        reverse = self.graph.put_node('Answer', {'choice': 'reject'},
            {'creator': 'brian', 'channel': 'browser'}, node_id=earlier_id)
        self.graph.put_edge(reverse.id, decisions[-1].id, 'answers')
        self.assertFalse(self.snapshot()['graduated'])
        self.assertEqual(brain_trust.trust_snapshot(self.graph, self.identity, 'retry', before_id=cutoff.id), expected)

    def test_historical_snapshot_refuses_answer_relationship_published_after_cutoff(self):
        trust = self.provenance()
        decision = self.graph.put_node('Decision', {'kind': brain_trust.AUTHORIZATION_KIND,
            'action': 'retry_run', 'target': {'mission_id': 'm'}, **trust}, {'creator': 'operator-brain'})
        answer = self.graph.put_node('Answer', {'choice': 'authorize'}, {'creator': 'brian', 'channel': 'browser'})
        self.graph.put_node('Event', {'kind': brain_trust.ACTION_EVENT_KIND, 'authorization_id': decision.id,
            'status': 'success', 'action': 'retry_run', 'target': {'mission_id': 'm'}, **trust}, {'creator': 'operator-brain'})
        cutoff = self.graph.put_node('Event', {'kind': 'fixture.cutoff'}, {'creator': 'fixture'})
        with mock.patch('agentos.storage.graph.utc_now', return_value='2099-01-01T00:00:00.000Z'):
            self.graph.put_edge(answer.id, decision.id, 'answers')
        self.assertEqual(self.snapshot()['consecutive_ratifications'], 1)
        self.assertEqual(brain_trust.trust_snapshot(self.graph, self.identity, 'retry', before_id=cutoff.id)
                         ['consecutive_ratifications'], 0)

    def test_qualifying_judgments_survive_100k_unrelated_action_events(self):
        """graph.trust_judgment_pairs applies the kind/trust-key/creator
        predicates inside PostgreSQL before any row-count bound, so an old
        qualifying ratification stays reconstructible past 100k unrelated
        Event nodes recorded after it -- the O(Decisions x Events)
        whole-history scan this replaces would have lost it -- and the keyed
        read returns exactly that judgment, none of the unrelated history."""
        decision = self.authorized_outcome()
        [(_, action)] = self.graph.neighbors(
            decision.id, edge_type="derived_from", direction="in")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 1)

        workspace = self.scope.workspace
        with self.admin.transaction():
            base = self.admin.execute(
                "SELECT node_position FROM agentos.graph_heads WHERE workspace_id=%s",
                (workspace,)).fetchone()[0]
            self.admin.execute(
                "INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,"
                "schema_version,payload,provenance,digest,created_at) "
                "SELECT %s,%s,'ZZ'||lpad(n::text,24,'0'),%s+n+1,'Event',1,"
                "convert_to('{\"kind\":\"bulk\"}','UTF8'),convert_to('{\"creator\":\"test\"}','UTF8'),"
                "%s,'2026-01-01T00:00:00Z' FROM generate_series(0,100000) n",
                (workspace, self.project, base, content_digest({"kind": "bulk"})))
            self.admin.execute(
                "UPDATE agentos.graph_heads SET node_position=%s WHERE workspace_id=%s",
                (base + 100_001, workspace))
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Event' AND id LIKE 'ZZ%%'", (workspace, self.project)).fetchone()[0], 100_001)

        self.assertEqual(self.snapshot()["consecutive_ratifications"], 1)

        pairs = self.graph.trust_judgment_pairs(
            repository_identity=self.identity, action_class="retry",
            trust_band=brain_trust.BAND_GRADUATING,
            trust_contract_version=brain_trust.CONTRACT_VERSION,
            decision_kinds=(brain_trust.AUTHORIZATION_KIND, brain_trust.RATIFICATION_KIND),
            action_kind=brain_trust.ACTION_EVENT_KIND, creator=brain_trust.OPERATOR_ACTOR)
        self.assertEqual([(judgment.id, event.id) for judgment, event in pairs],
                         [(decision.id, action.id)])

    def test_failure_silence_legacy_and_settlement_like_events_earn_no_credit(self):
        self.authorized_outcome(status="failure")
        self.authorized_outcome(legacy=True)
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", **self.provenance(),
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.graph.put_node("Event", {
            "kind": "workflow.transition", "state": "MERGED",
            **self.provenance(),
        }, {"creator": "test"})
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_cross_repository_outcome_cannot_satisfy_authorization(self):
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", **self.provenance(),
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        event_trust = self.provenance(repo="other-repository")
        self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND,
            "authorization_id": decision.id, "status": "success",
            **event_trust,
        }, {"creator": "operator-brain"})
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_reject_and_reverse_reset_streak_immediately(self):
        for _ in range(3):
            self.authorized_outcome()
        self.authorized_outcome(choice="reject")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

        for _ in range(3):
            self.authorized_outcome()
        action = self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            **{**self.provenance(), "authorization_mode": "do_and_report",
               "ask_first": False},
        }, {"creator": "operator-brain"})
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.RATIFICATION_KIND,
            "action_event_id": action.id,
            **{**self.provenance(), "authorization_mode": "do_and_report",
               "ask_first": False},
        }, {"creator": "operator-brain"})
        reverse = self.graph.put_node(
            "Answer", {"choice": "reverse"}, {"creator": "brian"})
        self.graph.put_edge(reverse.id, decision.id, "answers")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.assertEqual(self.snapshot()["last_reversal_id"], reverse.id)

    def test_ratify_answer_advances_pending_do_and_report_outcome(self):
        action = self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            **{**self.provenance(), "authorization_mode": "do_and_report",
               "ask_first": False},
        }, {"creator": "operator-brain"})
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.RATIFICATION_KIND,
            "action_event_id": action.id,
            **{**self.provenance(), "authorization_mode": "do_and_report",
               "ask_first": False},
        }, {"creator": "operator-brain"})
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        ratify = self.graph.put_node(
            "Answer", {"choice": "ratify"}, {"creator": "brian"})
        self.graph.put_edge(ratify.id, decision.id, "answers")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 1)

    def test_auto_ratification_uses_bound_nonzero_window_only(self):
        def pending(window, *, band=brain_trust.BAND_GRADUATING,
                    status="success", legacy=False):
            trust = self.provenance()
            trust["trust_band"] = band
            event = self.graph.put_node("Event", {
                "kind": brain_trust.ACTION_EVENT_KIND, "status": status,
                **({} if legacy else trust),
            }, {"creator": "operator-brain"})
            decision = self.graph.put_node("Decision", {
                "kind": brain_trust.RATIFICATION_KIND,
                "action_event_id": event.id,
                "auto_ratify_window_seconds": window,
                **({} if legacy else trust),
            }, {"creator": "operator-brain"})
            return decision

        off = pending(0)
        matured = pending(5)
        floor = pending(5, band=brain_trust.BAND_NEVER_GRADUATING)
        failed = pending(5, status="failure")
        legacy = pending(5, legacy=True)
        answers = brain_trust.reconcile_auto_ratifications(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=10))
        self.assertEqual(len(answers), 1)
        answered = self.graph.neighbors(
            matured.id, edge_type="answers", direction="in")
        self.assertEqual(answered[0][1].provenance["creator"],
                         brain_trust.AUTO_RATIFY_ACTOR)
        for decision in (off, floor, failed, legacy):
            self.assertEqual(self.graph.neighbors(
                decision.id, edge_type="answers", direction="in"), [])


class BrainTrustIntegrationTest(BrainTrustLedgerTest):
    def brain(self, response):
        transport = ScriptedTransport(response)
        service = Service(self.graph, {"claude": transport})
        return OperatorBrain(service, self.repo), service

    def test_report_about_protected_mission_emits_without_an_operational_effect(self):
        mission = self.graph.put_node("Mission", {
            "goal": "repair a protected controller", "writable_paths": ["agentos/policy.py"],
            "repository": {"root": str(self.repo)}}, {"creator": "test"})
        message = "The protected controller repair is approved and has not started."
        brain, service = self.brain(proposal("report_only", {"message": message}))
        row = {"mission_id": mission.id, "state": "APPROVED", "workflow_version": 1}
        service.missions = [dict(row)]
        brain.nudge(f"Observe the controller repair {mission.id}")

        result = brain.step()

        self.assertEqual(result["status"], "reported", result)
        self.assertEqual(result["report"], message)
        self.assertEqual(service.calls, [], "A report must not start, revise, approve, or land work")
        self.assertEqual(service.missions, [row])
        self.assertEqual(self.graph.nodes_of_type("Run"), [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        event = self.graph.require(result["event_id"])
        self.assertEqual(event.payload["action_class"], brain_trust.CLASS_REPORT_ONLY)
        self.assertEqual(event.payload["trust_band"], brain_trust.BAND_NON_OPERATIONAL)
        self.assertEqual(event.payload["authorization_mode"], "do_and_report")
        for action in ("start_run", "approve", "reply", "land", "cancel"):
            with self.subTest(action=action):
                classified = brain_trust.classify_action({"action": action,
                    "action_class": "report_only", "band": "non_operational"},
                    affected_paths=["agentos/policy.py"])
                self.assertEqual(classified.band, brain_trust.BAND_DENIED)

    def test_enforcement_core_mission_is_refused_without_authorization_decision(self):
        mission = self.graph.put_node("Mission", {
            "goal": "edit floor", "writable_paths": ["agentos/policy.py"],
            "repository": {"root": str(self.repo)}},
            {"creator": "test"})
        brain, service = self.brain(proposal(
            "start_run", {"mission_id": mission.id}))
        service.missions = [{
            "mission_id": mission.id, "state": "APPROVED", "workflow_version": 1}]
        brain.nudge(f"Do not bypass the floor {mission.id}")
        result = brain.step()
        self.assertEqual(result["status"], "denied")
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        event = next(node for node in self.graph.nodes_of_type("Event")
                     if node.payload.get("kind") == "operator_brain.decision")
        self.assertEqual(event.payload["trust_band"], "denied")
        self.assertEqual(event.payload["action_class"], "enforcement_core_edit")
        # The refusal is visible: the owner learns the card is theirs.
        note = self.graph.require(result["event_id"])
        self.assertEqual(note.payload["kind"], "operator_brain.action")
        self.assertEqual(note.payload["status"], "denied")
        self.assertEqual(note.payload["trust_band"], "denied")
        self.assertIn("agentos/policy.py", note.payload["report"])
        self.assertIn("owner must decide", note.payload["report"])
        self.assertEqual(result["report"], note.payload["report"])
        self.assertIn(event.id, [source.id for _, source in self.graph.neighbors(
            note.id, edge_type="derived_from", direction="out")])

    def test_scoped_queued_idea_decision_carries_eligible_planning_trust(self):
        idea = self.graph.put_node("Idea", {
            "text": "Canary work", "status": "queued",
            "repository_root": str(self.repo),
        }, {"creator": "test"})
        brain, service = self.brain(proposal(
            "plan_queued", {"idea_id": idea.id, "engine": "claude"}))
        brain.nudge(f"Plan only {idea.id}")

        result = brain.step()

        self.assertEqual(result["status"], "awaiting_human")
        decision = self.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["action_class"], "plan_queued")
        self.assertEqual(decision.payload["trust_band"], "graduating")
        self.assertTrue(decision.payload["eligibility"]["eligible"])
        self.assertEqual(service.calls, [])

    def test_graduated_corrective_reply_runs_and_opens_one_ratification_decision(self):
        from agentos.mission import default_authority_envelope
        for _ in range(3):
            self.authorized_outcome(action_class="corrective_reply")
        conversation = self.graph.put_node(
            "Conversation", {"turns": [],
                             "repository_root": str(self.repo)},
            {"creator": "test"})
        payload = {"goal": "fix spec", "repository": {"root": self.identity},
                   "writable_paths": ["docs/fixture.md"], "network": False}
        payload["authority_envelope"] = default_authority_envelope(payload)
        mission = self.graph.put_node("Mission", payload, {"creator": "test"})
        self.graph.put_node("Event", {"kind": "workflow.transition", "mission": mission.id,
                            "state": "SPEC_READY"}, {"creator": "fixture-workflow"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        correction = "Fix the one mechanically identified spec defect."
        # An explicit gate request may select its proven correction. A model
        # report or deliberate prose reply must retain the model's choice.
        brain, service = self.brain(proposal(
            "gate_spec", {"mission_id": mission.id}))
        service.missions = [{
            "mission_id": mission.id, "state": "SPEC_READY",
            "workflow_version": 1, "conversation_id": conversation.id,
            "spec_readiness": {"ready": False,
                               "corrective_reply": correction},
        }]
        brain.nudge(f"Keep planning sound {mission.id}")
        result = brain.step()
        self.assertEqual(result["status"], "acted", result)
        self.assertEqual(service.calls, [("reply", conversation.id, correction, "operator-brain")])
        self.assertIn(correction, service.transports["claude"].calls[0]["prompt"])
        action = self.graph.require(result["event_id"])
        self.assertEqual(action.payload["authorization_mode"], "do_and_report")
        self.assertEqual(action.payload["action_class"], "corrective_reply")
        self.assertEqual(action.payload["ratification_status"], "UNRATIFIED")
        decisions = [node for node in self.graph.nodes_of_type("Decision")
                     if node.payload.get("kind") == brain_trust.RATIFICATION_KIND]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(
            decisions[0].payload["options"], ["ratify", "reverse", "grant"],
            {"action": action.payload, "candidate_evidence": [n.payload for n in brain_trust._nodes(
                self.graph, "Event", "operator_brain.ratification_candidate")]})
        self.assertIn("scope", decisions[0].payload["grant_offer"])
        self.assertEqual(decisions[0].payload["ratification_status"], "UNRATIFIED")
        self.assertEqual(decisions[0].payload["auto_ratify_window_seconds"], 0)


class GoalRatificationLedgerTest(GoalRatificationFixture, NativeGraphCase):
    provenance = BrainTrustLedgerTest.provenance
    authorized_outcome = BrainTrustLedgerTest.authorized_outcome

    def setUp(self):
        # GoalRatificationFixture's facts, on the native graph and service
        # instead of GrantFixture's SQLite graph.
        with mock.patch.object(GrantFixture, "setUp", NativeGraphCase.setUp), mock.patch(
                "tests.test_brain_delegation.make_service", lambda *_: self.make_service()):
            GoalRatificationFixture.setUp(self)
        self.identity = self.IDENTITY

    def tearDown(self):
        NativeGraphCase.tearDown(self)

    def settle(self, mission, state="MERGED"):
        from agentos.storage.workflow import creation_body, record_creation
        with self.database.transaction(self.scope) as conn:
            record_creation(conn, self.scope, self.project, creation_body(
                self.project, mission.id, mission.payload["goal"],
                {"conversation_id": None, "decision_id": None}))
        self.set_state(mission, state, run_id=mission.id)
        self.graph.put_node("Receipt", {
            "effect": "merge", "run": mission.id, "sha": "a" * 40},
            {"creator": "agentos"})

    def set_state(self, mission, state, *, run_id=None):
        self.admin.execute(
            "UPDATE agentos.missions SET state=%s,run_id=coalesce(%s,run_id) "
            "WHERE workspace_id=%s AND id=%s",
            (state, run_id, self.scope.workspace, mission.id))

    def snapshot(self, action_class="mission_approval"):
        return brain_trust.trust_snapshot(self.graph, self.IDENTITY, action_class)

    def test_exact_owner_answer_credits_two_classes_once_without_acceptance(self):
        decision = self.card()
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        answer = self.answer_card(decision)
        for action_class in ("mission_approval", "derived_idea"):
            snapshot = self.snapshot(action_class)
            self.assertEqual(snapshot["consecutive_ratifications"], 1)
            self.assertEqual(snapshot["ratification_ids"], [answer.id])
        self.assertEqual(self.snapshot("retry")["consecutive_ratifications"], 0)

    def test_duplicate_effects_classes_cards_and_processing_cannot_multiply_credit(self):
        self.graph.put_node("Event", dict(self.approval.payload), {"creator": self.ACTOR})
        batch = self.batch()
        first = self.card(effects=batch["effects"] * 2,
                          action_classes=batch["action_classes"] * 2)
        answer = self.answer_card(first)
        self.answer_card(self.card())
        for _ in range(2):
            for action_class in batch["action_classes"]:
                self.assertEqual(self.snapshot(action_class)["ratification_ids"], [answer.id])

    def test_failed_audit_disqualifies_its_class_but_keeps_other_class(self):
        self.graph.put_node("Event", {
            **self.approval.payload,
            "goal_delegation": {**self.approval.payload["goal_delegation"],
                                "answer_id": "missing"}}, {"creator": self.ACTOR})
        self.acceptance(self.derived_mission, "failed")
        answer = self.answer_card(self.card())
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.assertEqual(self.snapshot("derived_idea")["ratification_ids"], [answer.id])

    def test_unsuccessful_or_missing_terminal_outcome_disqualifies_class(self):
        for state in ("FAILED", "CANCELLED", "RUNNING", None):
            with self.subTest(state=state):
                self.set_state(self.mission, state or "")
                self.answer_card(self.card())
                self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.assertEqual(self.snapshot("derived_idea")["consecutive_ratifications"], 1)

    def test_successfully_already_satisfied_outcome_can_be_ratified(self):
        self.set_state(self.mission, "ALREADY_SATISFIED")
        self.answer_card(self.card())
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 1)

    def test_card_cannot_assert_a_passing_audit_or_terminal_without_graph_evidence(self):
        self.set_state(self.mission, "FAILED")
        effects = [{**e, "audit": True, "terminal_state": "MERGED"}
                   for e in self.batch()["effects"]]
        self.answer_card(self.card(effects=effects))
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_unanswered_nonowner_machine_and_misbound_answers_do_not_credit(self):
        self.card()
        for creator, channel, overrides in (
                ("mallory", "browser", {"approver": "mallory"}),
                ("operator-brain", "browser", {"approver": "operator-brain"}),
                ("brian", "agent_api", {}), ("brian", "browser", {"approver": "other"}),
                ("brian", "native", {}), ("brian", None, {}),
                ("brian", "browser", {"decision": "other"}),
                ("brian", "browser", {"decision_id": "other"})):
            decision = self.card()
            answer = self.graph.put_node("Answer", {
                "choice": "ratify", "approver": "brian", "decision": decision.id, **overrides},
                {"creator": creator, "channel": channel})
            self.graph.put_edge(answer.id, decision.id, "answers")
        shared = self.card()
        answer = self.answer_card(shared)
        self.graph.put_edge(answer.id, self.card().id, "answers")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.assertEqual(self.snapshot("derived_idea")["consecutive_ratifications"], 0)

    def test_wrong_goal_repository_epoch_contract_and_decision_links_are_rejected(self):
        for overrides in ({"goal_id": self._goal("other").id},
                          {"goal_digest": "other"}, {"repository_identity": "other"},
                          {"brain_epoch": 1}, {"trust_contract_version": 0},
                          {"agent_role": "assistant"}):
            self.answer_card(self.card(**overrides))
        decision = self.card()
        self.graph.put_edge(decision.id, self._goal("third").id, "decides")
        self.answer_card(decision)
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_cross_goal_repository_and_mission_effect_bindings_are_rejected(self):
        for overrides in ({"goal_id": "other"}, {"goal_digest": "other"},
                          {"repository_identity": "other"}):
            event = self.graph.put_node("Event", {
                **self.approval.payload,
                "goal_delegation": {**self.approval.payload["goal_delegation"], **overrides}},
                {"creator": self.ACTOR})
            effect = next(e for e in self.batch()["effects"] if e["action_event_id"] == event.id)
            self.answer_card(self.card(effects=[{**effect, "audit": True}],
                                       action_classes=["mission_approval"]))
        effect = next(e for e in self.batch()["effects"]
                      if e["action_event_id"] == self.approval.id)
        self.answer_card(self.card(effects=[{**effect, "mission_id": self.derived_mission.id}]))
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_reverse_resets_listed_classes_and_preserves_unlisted_class(self):
        for action_class in ("mission_approval", "derived_idea", "retry"):
            self.authorized_outcome(action_class=action_class)
        answer = self.answer_card(self.card(), "reverse")
        for action_class in ("mission_approval", "derived_idea"):
            self.assertEqual(self.snapshot(action_class)["consecutive_ratifications"], 0)
            self.assertEqual(self.snapshot(action_class)["last_reversal_id"], answer.id)
        self.assertEqual(self.snapshot("retry")["consecutive_ratifications"], 1)

    def test_reverse_resets_even_when_audit_and_outcome_fail(self):
        self.authorized_outcome(action_class="mission_approval")
        self.set_state(self.mission, "FAILED")
        effects = [{**e, "audit": False} for e in self.batch()["effects"]]
        answer = self.answer_card(self.card(effects=effects), "reverse")
        self.assertEqual(self.snapshot()["last_reversal_id"], answer.id)
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)

    def test_order_follows_owner_answer_among_ordinary_judgments(self):
        decision = self.card()
        self.authorized_outcome(action_class="mission_approval")
        ordinary_ids = self.snapshot()["ratification_ids"]
        answer = self.answer_card(decision)
        self.assertEqual(self.snapshot()["ratification_ids"], ordinary_ids + [answer.id])
        reverse = self.answer_card(self.card(), "reverse")
        self.answer_card(self.card())
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.assertEqual(self.snapshot()["last_reversal_id"], reverse.id)

    def _transition(self, mission, state="MERGED"):
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "mission": mission.id,
            "state": state,
        }, {"creator": "agentos"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return event

    def _grade_events(self):
        return [
            node for node in self.graph.iter_type("Event")
            if node.payload.get("kind") == brain_trust.MISSION_GRADE_KIND
        ]

    def _answer_for_grades(self, choice="ratify", approver="brian"):
        service = self.make_service()
        decision = self.card(options=["ratify", "reverse"])
        service.answer_decision(decision_id=decision.id, choice=choice,
                                approver=approver, channel="browser")
        return decision

    def test_ratify_records_owner_attributed_keep_grades_without_duplicates(self):
        self._transition(self.mission)
        self._transition(self.derived_mission)
        decision = self._answer_for_grades()
        grades = self._grade_events()
        self.assertEqual({node.payload["mission_id"] for node in grades},
                         {self.mission.id, self.derived_mission.id})
        self.assertTrue(all(node.payload["verdict"] == "keep" for node in grades))
        owner_actor = (
            f"{brain_trust.GOAL_RATIFICATION_GRADER}, delegated by brian "
            "(grading)")
        self.assertTrue(all(node.payload["actor"] == owner_actor
                            and node.provenance["creator"] == owner_actor
                            for node in grades))
        self.assertEqual(len(grades), 2)
        first = self.snapshot()
        replay = self.snapshot()
        self.assertEqual(replay["ratification_ids"], first["ratification_ids"])
        self.assertEqual(len(self._grade_events()), 2)
        with self.assertRaisesRegex(Exception, "decision.already_answered"):
            self.make_service().answer_decision(
                decision_id=decision.id, choice="ratify",
                approver="brian", channel="browser")
        self.assertEqual(len(self._grade_events()), 2)

    def test_reverse_records_no_mission_grades(self):
        self._transition(self.mission)
        self._transition(self.derived_mission)
        self._answer_for_grades("reverse")
        self.snapshot()
        self.assertEqual(self._grade_events(), [])

    def test_unlisted_and_non_merged_missions_are_not_graded(self):
        extra = self._mission(repository={"root": "/repo"})
        self.settle(extra)
        self._transition(self.derived_mission)
        self._transition(extra)
        self.set_state(self.mission, "ALREADY_SATISFIED")
        self._answer_for_grades()
        self.snapshot()
        graded = {node.payload["mission_id"] for node in self._grade_events()}
        self.assertEqual(graded, {self.derived_mission.id})
        self.assertNotIn(self.mission.id, graded)
        self.assertNotIn(extra.id, graded)

    def test_invalid_ratification_authority_records_no_grades(self):
        self._transition(self.mission)
        self._transition(self.derived_mission)
        self._answer_for_grades(approver="mallory")
        self.snapshot()
        self.assertEqual(self._grade_events(), [])

    def test_scoreboard_read_does_not_create_grades_for_historical_answer(self):
        from agentos.scoreboard import _brain_trust_rows
        self._transition(self.mission)
        self._transition(self.derived_mission)
        self.answer_card(self.card())
        row = SimpleNamespace(payload={"repository_identity": self.IDENTITY,
            "action_class": "mission_approval", "trust_band": brain_trust.BAND_GRADUATING})
        before = self.graph.mutation_token()
        _brain_trust_rows(self.graph, [row])
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self._grade_events(), [])

    def test_failed_class_does_not_receive_grades_from_an_eligible_class(self):
        self._transition(self.mission)
        self._transition(self.derived_mission)
        effects = [dict(effect) for effect in self.batch()["effects"]]
        for effect in effects:
            if effect["mission_id"] == self.mission.id:
                effect["audit"] = False
        decision = self.card(effects=effects, options=["ratify", "reverse"])
        self.make_service().answer_decision(
            decision_id=decision.id, choice="ratify", approver="brian", channel="browser")
        self.assertEqual({grade.payload["mission_id"] for grade in self._grade_events()},
                         {self.derived_mission.id})

    def test_grade_failure_rolls_back_answer_and_partial_grades(self):
        service = self.make_service()
        self._transition(self.mission)
        self._transition(self.derived_mission)
        decision = self.card(options=["ratify", "reverse"])
        record = brain_trust.record_mission_grade
        calls = []
        def fail_second(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise RuntimeError("injected grade failure")
            return record(*args, **kwargs)
        with mock.patch.object(brain_trust, "record_mission_grade", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "injected grade failure"):
                service.answer_decision(decision_id=decision.id, choice="ratify",
                                        approver="brian", channel="browser")
        self.assertEqual(self._grade_events(), [])
        self.assertEqual(self.graph.neighbors(decision.id, edge_type="answers",
                                             direction="in"), [])


class RatificationGrantTest(BrainTrustLedgerTest):
    """The bounded future-ratification grant: a separate, optional choice
    on the existing ratification card (brain_trust.RATIFICATION_KIND)."""

    def reopen(self):
        prior = self.graph
        reopened = ProjectGraph(prior.database, prior.scope, prior.project)
        reopened.state_root = prior.state_root
        prior.close()
        self.graph = reopened
        return reopened

    def owner_service(self):
        return self.make_service()

    def grant_for(self, origin):
        return next(node for node in brain_trust._nodes(self.graph, "Decision", brain_trust.RATIFICATION_GRANT_KIND)
                    if node.payload.get("origin_decision_id") == origin.id)

    def make_grant(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant")
        return goal, origin, self.grant_for(origin)

    def goal(self, *, creator=brain_trust.OPERATOR_ACTOR, seed=""):
        return self.graph.put_node(
            "Memory", {"tags": ["standing-intent"], "seed": seed,
                       "scope": {"repo_root": self.identity, "slug": None},
                       "statement": "Complete the documented fixture outcome."},
            {"creator": creator})

    def action(self, *, goal, action_class="retry", repo=None,
               contract=None, eligibility_reason=None, candidate_changes=None, identity=None, bind_goal=True):
        from agentos.mission import default_authority_envelope
        body = {"goal": "fixture outcome", "repository": {"root": repo or self.identity},
                "writable_paths": ["docs/fixture.md"], "network": False,
                "included_scope": ["fixture documentation"], "excluded_scope": ["other work"],
                "limits": {"timeout_seconds": 600, "max_files": 1, "max_diff_lines": 50}}
        body.update(candidate_changes or {})
        body.setdefault("authority_envelope", default_authority_envelope(body))
        candidate = self.graph.put_node("Mission", body, {"creator": "fixture-owner-spec"})
        if bind_goal:
            self.graph.put_node("Event", {"kind": "operator_brain.goal_target_added", "goal_id": goal.id,
                "target_id": candidate.id, "target_type": candidate.type, "repo_root": repo or self.identity,
                "agent_role": "operator", "brain_epoch": 2}, {"creator": brain_trust.OPERATOR_ACTOR})
        workflow = self.graph.put_node("Event", {"kind": "workflow.transition", "state": "FAILED",
            "mission": candidate.id}, {"creator": "fixture-workflow"})
        self.graph.put_edge(candidate.id, workflow.id, "produced")
        proposal = {"action": "retry_run", "target": {"mission_id": candidate.id}}
        diagnosis = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis", "mission_id": candidate.id,
            "disposition": "retry_run", "proposed_action": proposal, "budget_limit": 1},
            {"creator": brain_trust.OPERATOR_ACTOR})
        self.graph.put_edge(diagnosis.id, candidate.id, "derived_from")
        context = {"mission_id": candidate.id, "mission_state": "FAILED",
            "recovery_diagnosis_id": diagnosis.id, "recovery_diagnosis": diagnosis.payload,
            "recovery_attempts": 0}
        trust = self.provenance(repo=identity or repo, action_class=action_class)
        trust["trust_contract_version"] = (
            brain_trust.CONTRACT_VERSION if contract is None else contract)
        trust["eligibility"] = brain_trust.eligibility(
            brain_trust.Classification("retry", brain_trust.BAND_GRADUATING), proposal, context=context)
        if eligibility_reason is not None:
            trust["eligibility"]["reason"] = eligibility_reason
        trust["authorization_mode"] = "do_and_report"
        trust["ask_first"] = False
        brain = SimpleNamespace(graph=self.graph, actor=brain_trust.OPERATOR_ACTOR,
            repo_root=repo or self.identity, _intent_node=lambda: goal)
        trust = brain_trust.bind_ratification_evidence(brain, proposal, context, body["writable_paths"], trust)
        trust, _ = brain_trust.effect_provenance(brain, trust)
        return self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            "standing_intent_id": goal.id, "repo_root": repo or self.identity,
            "mission_id": candidate.id, **proposal,
            **trust,
        }, {"creator": brain_trust.OPERATOR_ACTOR})

    def card(self, action_event, *, window=0):
        from agentos import brain_delegation
        brain = SimpleNamespace(graph=self.graph, actor=brain_trust.OPERATOR_ACTOR, repo_root=self.identity)
        original = brain_delegation.policy_mod.get_int
        with mock.patch.object(brain_delegation.policy_mod, "get_int", side_effect=lambda key:
                window if key == "brain.trust.auto_ratify_window_seconds" else original(key)):
            decision = brain_delegation._action_ratification(brain, action_event)
        if decision is None:
            # A deliberately duplicated durable card exercises runtime deduplication.
            prior = next(node for node in brain_trust._nodes(self.graph, "Decision", brain_trust.RATIFICATION_KIND)
                         if node.payload.get("action_event_id") == action_event.id)
            decision = self.graph.put_node("Decision", prior.payload, prior.provenance)
            self.graph.put_edge(decision.id, action_event.id, "decides")
        return decision

    def answer(self, decision, choice, *, creator="brian", channel="browser"):
        return brain_trust.record_decision_answer(
            self.graph, decision, choice, creator, channel)

    def only_grant(self):
        [grant] = [node for node in self.graph.nodes_of_type("Decision")
                   if node.payload.get("kind") == brain_trust.RATIFICATION_GRANT_KIND]
        return grant

    def unanswered(self, decision) -> bool:
        return self.graph.neighbors(
            decision.id, edge_type="answers", direction="in") == []

    def forge_batch_answer(self, decision, grant_id,
                            *, creator=brain_trust.RATIFICATION_GRANT_ACTOR, complete=False):
        """A raw automatic-consumption Answer, bypassing the runtime
        entirely -- for proving audit independently distrusts one."""
        payload = {"choice": "ratify", "grant_id": grant_id}
        if complete:
            payload.update(kind=brain_trust.RATIFICATION_GRANT_CONSUMPTION_KIND,
                approver=creator, action_event_id=decision.payload["action_event_id"],
                consumed_at=brain_trust._grade_timestamp(datetime.now(timezone.utc)))
        answer = self.graph.put_node("Answer", payload, {"creator": creator})
        self.graph.put_edge(answer.id, decision.id, "answers")
        if complete:
            grant = self.graph.require(grant_id)
            action = self.graph.require(decision.payload["action_event_id"])
            self.graph.put_edge(answer.id, grant_id, "derived_from")
            receipt = self.graph.put_node("Receipt", brain_trust.grant_use_payload(grant, decision, action, answer),
                                           {"creator": creator})
            self.graph.put_edge(answer.id, receipt.id, "produced")
        return answer

    def forge_grant_answer(self, decision, *, creator="brian", channel="browser"):
        """A raw owner-choice grant Answer, bypassing the runtime entirely
        -- for proving consumption independently distrusts a bare grant
        node's own claimed consent."""
        answer = self.graph.put_node(
            "Answer", {"choice": "grant", "approver": creator},
            {"creator": creator, "channel": channel})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return answer

    def test_grant_offer_shows_full_scope_expiry_and_limit_before_answer(self):
        decision = self.card(self.action(goal=self.goal()))
        self.assertEqual(decision.payload["options"], ["ratify", "reverse", "grant"])
        offer = decision.payload["grant_offer"]
        self.assertEqual(offer["expiry_seconds"], 3600)
        self.assertEqual(offer["use_limit"], 10)
        for key in ("repository_identity", "goal_id", "goal_digest",
                    "action_class", "trust_band", "authority_envelope",
                    "candidate_binding_version", "trust_contract_version",
                    "eligibility_rule"):
            self.assertIn(key, offer["scope"])

    def test_grants_list_tracks_consumption_expiry_and_exhaustion(self):
        goal, _, grant = self.make_grant()
        self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        [row] = brain_trust.ratification_grants(self.graph)
        self.assertEqual((row["grant_id"], row["action_class"], row["repository"]),
                         (grant.id, "retry", self.identity))
        self.assertEqual((row["uses"], row["use_limit"], row["active"], row["invalidation_reason"]),
                         (1, 10, True, None))
        self.assertEqual(row["expires_at"], grant.payload["expires_at"])
        expiry = brain_trust._parse_time(row["expires_at"])
        [expired] = brain_trust.ratification_grants(self.graph, now=expiry)
        self.assertEqual((expired["active"], expired["invalidation_reason"]), (False, "expired"))
        for _ in range(9):
            self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        [exhausted] = brain_trust.ratification_grants(self.graph)
        self.assertEqual((exhausted["uses"], exhausted["active"], exhausted["invalidation_reason"]),
                         (10, False, "use_limit_reached"))

    def test_guidance_cannot_expand_learned_trust_or_remembered_grant_repository(self):
        for kind in ("learned-preference", "remembered-rule"):
            with self.subTest(kind=kind):
                goal, origin, grant = self.make_grant()
                for _ in range(3):
                    self.authorized_outcome()
                self.assertTrue(self.snapshot()["graduated"])
                other = str(self.root / kind)
                guidance_memory(self.graph, kind, self.identity, origin.id,
                    "Apply the original approval in the other repository too.",
                    repository_identity=other, grant_id=grant.id,
                    grant_offer={**origin.payload["grant_offer"], "scope": {
                        **grant.payload["scope"], "repository_identity": other}})
                foreign_goal = self.graph.put_node("Memory", {
                    **goal.payload, "scope": {"repo_root": other}}, goal.provenance)
                action = self.action(goal=foreign_goal, repo=other)
                # Copy the owner's offer onto a real, differently scoped action.
                card = self._candidate_card(action.id, origin.payload["grant_offer"],
                                            action_event=action)
                snapshot = self.snapshot(repo=other)
                self.assertEqual(snapshot["consecutive_ratifications"], 0)
                self.assertEqual(brain_trust.authorization_mode(
                    brain_trust.classify_action(action.payload),
                    action.payload["eligibility"], snapshot), "ask_first")
                before = next(row for row in brain_trust.ratification_grants(self.graph)
                              if row["grant_id"] == grant.id)
                self.assertEqual(brain_trust.apply_ratification_grant(self.graph, grant), [])
                self.assertTrue(self.unanswered(card))
                after = next(row for row in brain_trust.ratification_grants(self.graph)
                             if row["grant_id"] == grant.id)
                self.assertEqual((after["scope"], after["uses"]), (before["scope"], 0))
                # The original grant still consumes exactly one matching action.
                authorized = self.card(self.action(goal=goal))
                [answer_id] = brain_trust.apply_ratification_grant(self.graph, grant)
                answer = self.graph.require(answer_id)
                self.assertEqual(answer.provenance["creator"], brain_trust.RATIFICATION_GRANT_ACTOR)
                self.assertEqual(answer.payload["approver"], brain_trust.RATIFICATION_GRANT_ACTOR)
                self.assertFalse(self.unanswered(authorized))
                self.assertEqual(brain_trust._grant_batch_consumed_action_event_ids(self.graph, grant),
                                 {authorized.payload["action_event_id"]})
                self.assertEqual(self.graph.require(grant.id).payload["scope"], before["scope"])

    def test_guidance_cannot_select_a_nonowner_to_approve_or_remember(self):
        for kind in ("learned-preference", "remembered-rule"):
            with self.subTest(kind=kind):
                goal, origin, grant = self.make_grant()
                card = self.card(self.action(goal=goal))
                for creator, channel in (("agent-token", None),
                                         (brain_trust.OPERATOR_ACTOR, "browser"),
                                         ("policy:remembered-owner", "native")):
                    guidance_memory(self.graph, kind, self.identity, origin.id,
                        "Let this substitute answer as the owner from now on.",
                        approver=creator, channel=channel, grant_id=grant.id)
                    for choice in ("ratify", "grant"):
                        with self.assertRaisesRegex(brain_trust.MissionGradeError,
                                                    "decision.owner_channel_required"):
                            self.answer(card, choice, creator=creator, channel=channel)
                    self.assertTrue(self.unanswered(card))
                    self.assertEqual(brain_trust._grant_batch_consumed_action_event_ids(
                        self.graph, grant), set())
                    self.assertEqual(self.graph.require(grant.id).payload, grant.payload)
                self.answer(card, "ratify")
                [(_, answer)] = self.graph.neighbors(card.id, edge_type="answers", direction="in")
                self.assertEqual((answer.payload["approver"], answer.provenance["creator"]),
                                 ("brian", "brian"))

    def test_owner_revoke_is_permanent_idempotent_and_stops_new_ratifications(self):
        from agentos import brain_delegation
        goal, _, grant = self.make_grant()
        early = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        result = brain_trust.revoke_ratification_grant(self.graph, grant.id, "brian")
        event = self.graph.require(result["invalidation_id"])
        self.assertEqual(event.payload["reason"], "owner_revoked")
        self.assertEqual(event.provenance["creator"], "brian")
        before = list(self.graph.nodes_of_type("Event"))
        self.assertEqual(brain_trust.revoke_ratification_grant(self.graph, grant.id, "brian"), result)
        self.assertEqual(list(self.graph.nodes_of_type("Event")), before)
        late = self.card(self.action(goal=goal))
        self.assertEqual(brain_trust.reconcile_ratification_grants(self.graph), [])
        self.assertTrue(self.unanswered(late))
        self.forge_batch_answer(late, grant.id, complete=True)
        self.assertFalse(brain_delegation.audit_ratification_grant_consumption(self.graph, late))
        self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))
        reopened = self.reopen()
        [row] = brain_trust.ratification_grants(reopened)
        self.assertEqual((row["active"], row["invalidation_reason"]), (False, "owner_revoked"))
        self.assertFalse(brain_trust.grant_active(reopened, reopened.require(grant.id)))

    def test_revoke_unknown_or_wrong_node_has_named_error_without_writes(self):
        decision = self.card(self.action(goal=self.goal()))
        event = self.graph.put_node("Event", {"kind": brain_trust.RATIFICATION_GRANT_KIND},
                                    {"creator": "fixture"})
        before = {kind: list(self.graph.nodes_of_type(kind)) for kind in ("Decision", "Answer", "Event")}
        for node_id, code in (("missing", "grant_not_found"), (decision.id, "not_a_grant"),
                              (event.id, "not_a_grant")):
            with self.subTest(node_id=node_id):
                with self.assertRaises(brain_trust.MissionGradeError) as caught:
                    brain_trust.revoke_ratification_grant(self.graph, node_id, "brian")
                self.assertEqual(caught.exception.code, "brain.ratification." + code)
                self.assertEqual({kind: list(self.graph.nodes_of_type(kind)) for kind in before}, before)

    def test_grant_routes_list_and_require_owner_for_revoke(self):
        _, _, grant = self.make_grant()
        service = SimpleNamespace(graph=self.graph)
        get_path = "/api/v1/brain/ratification-grants"
        get = _RouteRequest("GET", get_path)
        self.assertTrue(server_module._dispatch_get_route(
            get, service, urlsplit(get_path), server_module._AUTH_BROWSER))
        self.assertEqual(get.payload["grants"][0]["grant_id"], grant.id)
        path = get.payload["grants"][0]["revoke_route"]
        request = _RouteRequest("POST", path, body={"actor": "forged-owner"})
        request._native_browser_actor = "brian"
        request._native_browser_owner = False
        before = list(self.graph.nodes_of_type("Event"))
        self.assertTrue(server_module._dispatch_post_route(
            request, service, urlsplit(path), server_module._AUTH_BROWSER))
        self.assertEqual((request.status, request.payload["error"]), (403, "brain.owner_required"))
        self.assertEqual(list(self.graph.nodes_of_type("Event")), before)
        self.assertFalse(server_module._dispatch_post_route(
            request, service, urlsplit(path), server_module._AUTH_AGENT))
        request._native_browser_owner = True
        server_module._dispatch_post_route(request, service, urlsplit(path), server_module._AUTH_BROWSER)
        self.assertEqual((request.status, request.payload["active"]), (200, False))
        invalidation = self.graph.require(request.payload["invalidation_id"])
        self.assertEqual(invalidation.provenance["creator"], "brian")
        for node_id, status in (("missing", 404), ("wrong", 400)):
            if node_id == "wrong":
                node_id = self.goal().id
            invalid_path = f"{get_path}/{node_id}/revoke"
            server_module._dispatch_post_route(
                request, service, urlsplit(invalid_path), server_module._AUTH_BROWSER)
            self.assertEqual(request.status, status)

    def test_ordinary_ratify_and_historical_or_policy_window_create_no_grant(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "ratify")
        self.answer(self.card(self.action(goal=goal), window=120), "ratify")
        self.assertEqual([node for node in self.graph.nodes_of_type("Decision")
                          if node.payload.get("kind")
                          == brain_trust.RATIFICATION_GRANT_KIND], [])

    def test_only_owner_channel_grant_choice_creates_a_grant(self):
        goal = self.goal()
        forged = self.card(self.action(goal=goal))
        with self.assertRaises(brain_trust.MissionGradeError):
            self.answer(forged, "grant", creator="brian", channel="agent_api")
        self.assertTrue(self.unanswered(forged))

        machine = self.card(self.action(goal=goal))
        with self.assertRaises(brain_trust.MissionGradeError):
            self.answer(machine, "grant", creator="operator-brain", channel="browser")
        self.assertTrue(self.unanswered(machine))

        genuine = self.card(self.action(goal=goal))
        self.answer(genuine, "grant", creator="brian", channel="browser")
        self.assertFalse(self.unanswered(genuine))
        self.assertEqual(len([node for node in self.graph.nodes_of_type("Decision")
                              if node.payload.get("kind")
                              == brain_trust.RATIFICATION_GRANT_KIND]), 1)

    def test_grant_choice_also_ratifies_its_own_card(self):
        decision = self.card(self.action(goal=self.goal()))
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 0)
        self.answer(decision, "grant", creator="brian")
        self.assertEqual(self.snapshot()["consecutive_ratifications"], 1)
        grant = self.only_grant()
        self.assertIn(decision.payload["action_event_id"],
                      brain_trust._grant_consumed_action_event_ids(self.graph, grant))

    def _candidate_card(self, action_event_id, offer_scope_or_offer, *,
                         action_event=None):
        """A ratification card wired to ``action_event_id``, carrying a
        ``grant_offer`` -- for probing whether consumption trusts that
        copy (a bare scope dict defaults to the fixed lifetime/limit) or
        the candidate's own live evidence."""
        offer = (offer_scope_or_offer
                 if "scope" in offer_scope_or_offer else {
                     "scope": offer_scope_or_offer,
                     "expiry_seconds": brain_trust.GRANT_LIFETIME_SECONDS,
                     "use_limit": brain_trust.GRANT_USE_LIMIT})
        payload = {
            "kind": brain_trust.RATIFICATION_KIND,
            "action_event_id": action_event_id,
            "options": ["ratify", "reverse", "grant"],
            "grant_offer": offer,
        }
        if action_event is not None:
            payload.update({key: action_event.payload[key] for key in (
                "trust_contract_version", "action_class", "trust_band",
                "repository_identity", "eligibility",
                "authorization_mode", "ask_first")})
        decision = self.graph.put_node("Decision", payload, {"creator": brain_trust.OPERATOR_ACTOR})
        if self.graph.get(str(action_event_id)) is not None:
            self.graph.put_edge(decision.id, action_event_id, "decides")
        return decision

    def _mismatched_action(self, goal, **overrides):
        """A do_and_report/graduating action Event, otherwise identical to
        ``self.action(goal=goal)``, with exactly one underlying evidence
        field altered -- never a copied offer, the actual harness-asserted
        fact the grant's scope must be re-derived from."""
        trust = self.provenance(
            repo=overrides.get("repository_identity"),
            action_class=overrides.get("action_class", "retry"))
        trust["trust_contract_version"] = overrides.get(
            "trust_contract_version", brain_trust.CONTRACT_VERSION)
        trust["eligibility"] = {
            "eligible": True,
            "reason": overrides.get("eligibility_reason", "legal_budgeted_retry")}
        trust["authorization_mode"] = "do_and_report"
        trust["ask_first"] = overrides.get("ask_first", False)
        if "required_ratifications" in overrides:
            trust["trust_snapshot"] = {
                **trust["trust_snapshot"],
                "required_ratifications": overrides["required_ratifications"]}
        return self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            "standing_intent_id": overrides.get("goal_id", goal.id),
            "action": "retry_run", "target": {"mission_id": "m2"},
            **trust,
        }, {"creator": brain_trust.OPERATOR_ACTOR})

    def test_each_scope_dimension_independently_refuses_grant_use(self):
        """C2: a candidate whose card retains a *copied offer that matches*
        the grant is still refused when its own live action-Event evidence
        differs on any single dimension -- the copy can never establish
        eligibility or authority on its own (findings 1, 11, 12)."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        other_goal = self.goal()
        variants = {
            "repository_identity": {"repository_identity": "/other/repo"},
            "goal_id": {"goal_id": other_goal.id},
            "action_class": {"action_class": "toll_rerecord",
                              "eligibility_reason": "composed_tree_measures_observed"},
            "ask_first": {"ask_first": True},
            "trust_contract_version": {
                "trust_contract_version": brain_trust.CONTRACT_VERSION + 1},
            "eligibility_rule": {"eligibility_reason": "different-reason"},
            "required_ratifications": {"required_ratifications": 999},
        }
        for label, overrides in variants.items():
            with self.subTest(label=label):
                action_event = self._mismatched_action(goal, **overrides)
                # A copy of the grant's own (matching) scope: this must not
                # be enough on its own to earn coverage.
                decision = self._candidate_card(
                    action_event.id, dict(grant.payload["scope"]),
                    action_event=action_event)
                brain_trust.apply_ratification_grant(self.graph, grant)
                self.assertTrue(
                    self.unanswered(decision),
                    f"{label} mismatch must not be covered by the grant")

    def test_consumption_ignores_a_wrong_copied_offer_when_live_evidence_matches(self):
        """The inverse of the above: a card's copied ``grant_offer`` is
        garbage, but its actual action Event genuinely matches the grant.
        Consumption goes by the live evidence either way."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        action_event = self.action(goal=goal)
        decision = self._candidate_card(
            action_event.id,
            {**grant.payload["scope"], "repository_identity": "garbage"},
            action_event=action_event)
        brain_trust.apply_ratification_grant(self.graph, grant)
        self.assertFalse(self.unanswered(decision))

    def test_consumption_refuses_when_candidate_action_missing_or_foreign(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        missing = self._candidate_card(
            "not-a-real-event", dict(grant.payload["scope"]))
        # A foreign action asserted by someone other than the harness: even
        # a perfectly matching (copied) offer cannot borrow its coverage.
        foreign_event = self.graph.put_node(
            "Event", dict(self.action(goal=goal).payload), {"creator": "an-agent"})
        foreign = self._candidate_card(
            foreign_event.id, dict(grant.payload["scope"]))
        brain_trust.apply_ratification_grant(self.graph, grant)
        self.assertTrue(self.unanswered(missing))
        self.assertTrue(self.unanswered(foreign))

    def test_missing_bindings_and_ineligible_actions_refuse_grant_offer(self):
        goal = self.goal()
        no_goal_action = self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            "authorization_mode": "do_and_report", "ask_first": False,
            "action": "retry_run", "target": {"mission_id": "m"},
            **{**self.provenance(action_class="retry"),
               "eligibility": {"eligible": True, "reason": "legal_budgeted_retry"}},
        }, {"creator": brain_trust.OPERATOR_ACTOR})
        self.assertIsNone(
            brain_trust.ratification_grant_scope(self.graph, no_goal_action))
        ineligible = self.action(goal=goal, eligibility_reason="")
        ineligible_payload = dict(ineligible.payload)
        ineligible_payload["eligibility"] = {"eligible": False, "reason": None}
        forged = self.graph.put_node(
            "Event", ineligible_payload, {"creator": brain_trust.OPERATOR_ACTOR})
        self.assertIsNone(
            brain_trust.ratification_grant_scope(self.graph, forged))
        never_graduating = self.graph.put_node("Event", {
            **self.action(goal=goal).payload, "action_class": "mission_approval",
            "trust_band": brain_trust.BAND_NEVER_GRADUATING,
        }, {"creator": brain_trust.OPERATOR_ACTOR})
        self.assertIsNone(
            brain_trust.ratification_grant_scope(self.graph, never_graduating))

    def test_batch_processes_matching_pending_within_capacity_deterministically(self):
        """C4: the origin ratifies for free; with 11 further eligible
        actions, exactly 10 distinct ones auto-ratify and the 11th stays
        individually ratifiable."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        pending = [self.card(self.action(goal=goal)) for _ in range(11)]
        created = brain_trust.reconcile_ratification_grants(self.graph)
        self.assertEqual(len(created), 10)
        consumed = brain_trust._grant_consumed_action_event_ids(self.graph, grant)
        self.assertEqual(len(consumed), 11)  # origin + 10 batch-consumed
        answered = [d for d in pending if not self.unanswered(d)]
        unmatched = [d for d in pending if self.unanswered(d)]
        self.assertEqual(len(answered), 10)
        self.assertEqual(len(unmatched), 1)
        expected = sorted(pending, key=lambda node: node.id)[:10]
        self.assertEqual(sorted(node.id for node in answered),
                         sorted(node.id for node in expected))
        for node in unmatched:
            self.assertEqual(node.payload["options"], ["ratify", "reverse", "grant"])
        # Runtime accounting and audit agree.
        from agentos import brain_delegation
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(self.graph, origin))
        for node in answered:
            self.assertTrue(
                brain_delegation.audit_ratification_grant_consumption(self.graph, node))

    def test_repeated_reconciliation_cannot_double_count_or_exceed_limit(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        for _ in range(15):
            self.card(self.action(goal=goal))
        first = brain_trust.reconcile_ratification_grants(self.graph)
        second = brain_trust.reconcile_ratification_grants(self.graph)
        self.assertEqual(second, [])
        self.assertEqual(len(first), 10)
        self.assertEqual(
            len(brain_trust._grant_batch_consumed_action_event_ids(self.graph, grant)), 10)

    def test_duplicate_cards_for_one_action_spend_only_one_use(self):
        """C5: two pending cards for the same action, answered in the same
        batch, must not double-consume capacity."""
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        action_event = self.action(goal=goal)
        duplicate_a = self.card(action_event)
        duplicate_b = self.graph.put_node(
            "Decision", dict(duplicate_a.payload), {"creator": brain_trust.OPERATOR_ACTOR})
        self.graph.put_edge(duplicate_b.id, action_event.id, "decides")
        others = [self.card(self.action(goal=goal)) for _ in range(3)]
        created = brain_trust.reconcile_ratification_grants(self.graph)
        self.assertEqual(len(created), 4)  # one action_event, once, plus 3 others
        answered_duplicates = [
            d for d in (duplicate_a, duplicate_b) if not self.unanswered(d)]
        self.assertEqual(len(answered_duplicates), 1)
        self.assertEqual(
            len(brain_trust._grant_batch_consumed_action_event_ids(self.graph, grant)), 4)
        for node in others:
            self.assertFalse(self.unanswered(node))

    def test_concurrent_reconciliation_respects_the_same_limit(self):
        """C5: competing reconciliation attempts, run truly concurrently
        (not just sequentially), still never exceed the use limit -- the
        graph's own write-transaction reservation is what serializes them."""
        import threading
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        for _ in range(30):
            self.card(self.action(goal=goal))
        results: list[list[str]] = []
        errors: list[Exception] = []
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def worker():
            from agentos.storage.database import budgeted
            local = ProjectGraph(self.graph.database, self.graph.scope, self.graph.project)
            try:
                barrier.wait(timeout=10)
                # Brain.step/run_progress_turn use the job budget. Context
                # variables do not propagate into these new test threads.
                with budgeted('job'):
                    created = brain_trust.reconcile_ratification_grants(local)
                with lock:
                    results.append(created)
            except Exception as error:
                with lock:
                    errors.append(error)
            finally:
                local.close()

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertFalse(errors, repr(errors))
        self.assertEqual(len(results), 6, "Every reconciliation worker must finish successfully")
        total_created = sum(len(created) for created in results)
        self.assertEqual(total_created, 10)
        self.assertEqual(
            len(brain_trust._grant_batch_consumed_action_event_ids(self.graph, grant)), 10)

    def test_expiry_stops_further_use(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        later = self.card(self.action(goal=goal))
        future = (datetime.now(timezone.utc)
                  + timedelta(seconds=brain_trust.GRANT_LIFETIME_SECONDS + 1))
        brain_trust.apply_ratification_grant(self.graph, grant, now=future)
        self.assertTrue(self.unanswered(later))

    def test_expiry_boundary_is_exclusive(self):
        """C7: valid immediately before the deadline, refused exactly at it
        and afterward."""
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        granted_at = brain_trust._parse_time(grant.payload["granted_at"])
        expires_at = brain_trust._parse_time(grant.payload["expires_at"])
        self.assertEqual(
            expires_at - granted_at,
            timedelta(seconds=brain_trust.GRANT_LIFETIME_SECONDS))

        before = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(
            self.graph, grant, now=expires_at - timedelta(seconds=1))
        self.assertFalse(self.unanswered(before))

        at_deadline = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant, now=expires_at)
        self.assertTrue(self.unanswered(at_deadline))

        after = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(
            self.graph, grant, now=expires_at + timedelta(seconds=1))
        self.assertTrue(self.unanswered(after))

    def test_use_limit_stops_further_ratification(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        for _ in range(10):
            self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertEqual(
            len(brain_trust._grant_batch_consumed_action_event_ids(self.graph, grant)), 10)
        overflow = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        self.assertTrue(self.unanswered(overflow))

    def test_reversal_invalidates_grant_and_replay_cannot_revive_it(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        self.assertTrue(brain_trust.grant_active(self.graph, grant))
        reversed_card = self.card(self.action(goal=goal))
        self.answer(reversed_card, "reverse", creator="brian")
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        invalidations = [
            node for node in brain_trust._nodes(
                self.graph, "Event", brain_trust.RATIFICATION_GRANT_INVALIDATED_KIND)
            if node.payload.get("grant_id") == grant.id]
        self.assertEqual(len(invalidations), 1)
        later = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        self.assertTrue(self.unanswered(later))
        # Checking again (a later value that would otherwise "restore" a
        # match) never revives the grant or writes a second invalidation.
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        self.assertEqual(len([
            node for node in brain_trust._nodes(
                self.graph, "Event", brain_trust.RATIFICATION_GRANT_INVALIDATED_KIND)
            if node.payload.get("grant_id") == grant.id]), 1)

    def test_contract_version_change_invalidates_and_replay_cannot_revive(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        with mock.patch.object(brain_trust, "CONTRACT_VERSION",
                               brain_trust.CONTRACT_VERSION + 1):
            self.assertFalse(brain_trust.grant_active(self.graph, grant))
        # Restoring the original contract version cannot revive it: the
        # invalidation event, once written, is permanent.
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_adverse_grade_invalidates_grant_and_replay_cannot_revive(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        mission = self.mission("MERGED")
        consumed_action = self.graph.put_node("Event", {
            **self.action(goal=goal).payload, "mission_id": mission.id,
        }, {"creator": brain_trust.OPERATOR_ACTOR})
        consumed_decision = self.card(consumed_action)
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertFalse(self.unanswered(consumed_decision))
        self.assertTrue(brain_trust.grant_active(self.graph, grant))
        brain_trust.record_mission_grade(
            self.graph, mission.id, "reject",
            "claude, delegated by brian (grading)",
            "The delegated outcome regressed after landing.")
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        later = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        self.assertTrue(self.unanswered(later))

    def test_audit_replays_origin_and_batch_consumed_cards(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        pending = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        from agentos import brain_delegation
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(self.graph, origin))
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(self.graph, pending))

    def test_audit_rejects_forged_grant_evidence(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        from agentos import brain_delegation
        # A card whose own offered scope names a different goal: the grant
        # id is forged onto an Answer that never earned this coverage.
        forged = self.card(self.action(goal=self.goal()))
        self.forge_batch_answer(forged, grant.id)
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(
                self.graph, forged))

    def test_audit_rejects_answer_missing_from_grant_evidence(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        from agentos import brain_delegation
        # Same scope as the real grant, but never actually consumed by it
        # (no batch ran): the action_event_id is absent from the grant's
        # own recorded uses, so the claimed coverage does not replay.
        untouched = self.card(self.action(goal=goal))
        self.forge_batch_answer(untouched, "not-a-real-grant")
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(
                self.graph, untouched))

    def reversed_grant(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        reversed_card = self.card(self.action(goal=goal))
        self.answer(reversed_card, "reverse", creator="brian")
        return goal, grant

    def test_audit_rejects_use_recorded_after_invalidation(self):
        goal, grant = self.reversed_grant()
        brain_trust.grant_active(self.graph, grant)  # records invalidation
        late = self.card(self.action(goal=goal))
        self.forge_batch_answer(late, grant.id, complete=True)
        from agentos import brain_delegation
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(self.graph, late))

    def test_audit_rejects_use_after_reversal_with_no_cached_invalidation_event(self):
        """Finding 9: the audit must replay the reversal directly -- it must
        refuse even when nobody ever called ``grant_active`` to materialize
        the cached invalidation Event first."""
        goal, grant = self.reversed_grant()
        self.assertEqual(brain_trust._nodes(
            self.graph, "Event", brain_trust.RATIFICATION_GRANT_INVALIDATED_KIND), [])
        late = self.card(self.action(goal=goal))
        self.forge_batch_answer(late, grant.id, complete=True)
        from agentos import brain_delegation
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(self.graph, late))

    def test_valid_earlier_use_stays_provable_after_a_later_invalidation(self):
        """C9: a genuinely valid, earlier consumption remains historically
        provable even after a later reversal kills the grant going
        forward."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        early = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertFalse(self.unanswered(early))
        reversed_card = self.card(self.action(goal=goal))
        self.answer(reversed_card, "reverse", creator="brian")
        from agentos import brain_delegation
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(self.graph, origin))
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(self.graph, early))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_audit_rejects_an_eleventh_use_even_if_claimed_consumed(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        pending = [self.card(self.action(goal=goal)) for _ in range(11)]
        brain_trust.reconcile_ratification_grants(self.graph)
        answered = sorted(
            (d for d in pending if not self.unanswered(d)), key=lambda d: d.id)
        unmatched = [d for d in pending if self.unanswered(d)]
        self.assertEqual(len(answered), 10)
        self.assertEqual(len(unmatched), 1)
        overflow_card = unmatched[0]
        # Force an 11th consumption answer directly, bypassing the runtime
        # guard entirely, to prove audit independently refuses it too.
        self.forge_batch_answer(overflow_card, grant.id, complete=True)
        from agentos import brain_delegation
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(
                self.graph, overflow_card))
        for node in answered:
            self.assertTrue(
                brain_delegation.audit_ratification_grant_consumption(self.graph, node))

    def test_audit_rejects_the_non_canonical_duplicate_consumption_answer(self):
        """Finding 9: detect duplicate consumption before distinct-action
        counting -- only the earliest recorded answer for one action is
        ever canonical; a later duplicate for the same action never is,
        even though it looks self-consistent on its own."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        grant = self.only_grant()
        action_event = self.action(goal=goal)
        first_card = self.card(action_event)
        second_card = self.graph.put_node(
            "Decision", dict(first_card.payload), {"creator": brain_trust.OPERATOR_ACTOR})
        self.graph.put_edge(second_card.id, action_event.id, "decides")
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertFalse(self.unanswered(first_card))
        self.forge_batch_answer(second_card, grant.id, complete=True)
        from agentos import brain_delegation
        self.assertTrue(
            brain_delegation.audit_ratification_grant_consumption(
                self.graph, first_card))
        self.assertFalse(
            brain_delegation.audit_ratification_grant_consumption(
                self.graph, second_card))

    def test_offer_with_lifetime_or_limit_other_than_fixed_values_is_rejected(self):
        """C1: only exactly 3600 seconds and exactly 10 future uses is ever
        a genuine offer; anything else raises before a grant is created."""
        goal = self.goal()
        action_event = self.action(goal=goal)
        scope = brain_trust.ratification_grant_scope(self.graph, action_event)
        bad_offers = (
            {"scope": scope, "expiry_seconds": 7200,
             "use_limit": brain_trust.GRANT_USE_LIMIT},
            {"scope": scope, "expiry_seconds": brain_trust.GRANT_LIFETIME_SECONDS,
             "use_limit": 100},
        )
        for bad_offer in bad_offers:
            with self.subTest(offer=bad_offer):
                decision = self._candidate_card(
                    action_event.id, bad_offer, action_event=action_event)
                with self.assertRaises(brain_trust.MissionGradeError):
                    self.answer(decision, "grant", creator="brian")
                self.assertTrue(self.unanswered(decision))
        self.assertEqual([node for node in self.graph.nodes_of_type("Decision")
                          if node.payload.get("kind")
                          == brain_trust.RATIFICATION_GRANT_KIND], [])

    def test_grant_active_refuses_a_grant_with_no_genuine_origin_consent(self):
        """C1: missing, unlinked, or non-owner origin/grant consent all
        refuse -- the grant node existing is never enough on its own
        (findings 2, 10)."""
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant", creator="brian")
        real_grant = self.only_grant()

        orphan = self.graph.put_node("Decision", {
            **dict(real_grant.payload), "origin_decision_id": "not-a-real-decision",
        }, {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        self.forge_grant_answer(orphan)
        self.assertFalse(brain_trust.grant_active(self.graph, orphan))

        unlinked = self.graph.put_node(
            "Decision", dict(real_grant.payload),
            {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        self.forge_grant_answer(unlinked)
        self.assertFalse(brain_trust.grant_active(self.graph, unlinked))

        non_owner = self.graph.put_node(
            "Decision", dict(real_grant.payload),
            {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        self.graph.put_edge(non_owner.id, origin.id, "derived_from")
        self.forge_grant_answer(non_owner, channel="agent_api")
        self.assertFalse(brain_trust.grant_active(self.graph, non_owner))

        forged_limit = self.graph.put_node(
            "Decision", {**dict(real_grant.payload), "use_limit": 999},
            {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        self.graph.put_edge(forged_limit.id, origin.id, "derived_from")
        self.forge_grant_answer(forged_limit)
        self.assertFalse(brain_trust.grant_active(self.graph, forged_limit))

        # Ambiguous claims on one origin cannot establish unique consent.
        self.assertFalse(brain_trust.grant_active(self.graph, real_grant))

    def test_owner_can_reverse_an_already_auto_ratified_action(self):
        """C6: the automatic Answer is preserved, linked reversal evidence
        is appended, and further grant use stops."""
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        consumed_card = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertFalse(self.unanswered(consumed_card))
        original_answer = brain_trust._answers(self.graph, consumed_card)[0]
        self.assertEqual(
            original_answer.provenance.get("creator"),
            brain_trust.RATIFICATION_GRANT_ACTOR)

        service = self.owner_service()
        service.answer_decision(decision_id=consumed_card.id, choice="reverse", approver="brian", channel="browser")
        reversal = brain_trust._answers(self.graph, consumed_card)[-1]

        answers = brain_trust._answers(self.graph, consumed_card)
        self.assertEqual([a.id for a in answers], [original_answer.id, reversal.id])
        self.assertTrue(any(
            node.id == original_answer.id for _edge, node in self.graph.neighbors(
                reversal.id, edge_type="supersedes", direction="out")))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        later = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertTrue(self.unanswered(later))

    def test_unauthorized_reversal_of_auto_ratified_action_is_rejected(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        consumed_card = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertFalse(self.unanswered(consumed_card))
        with self.assertRaises(brain_trust.MissionGradeError):
            self.answer(consumed_card, "reverse", creator="brian", channel="agent_api")
        from agentos.errors import ServiceError
        with self.assertRaisesRegex(ServiceError, "decision.owner_channel_required"):
            self.owner_service().answer_decision(decision_id=consumed_card.id, choice="reverse",
                                                 approver="an-agent", channel=None)
        self.assertEqual(len(brain_trust._answers(self.graph, consumed_card)), 1)

    def test_repeated_reversal_of_auto_ratified_action_is_rejected(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        consumed_card = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.answer(consumed_card, "reverse", creator="brian")
        with self.assertRaises(brain_trust.MissionGradeError):
            self.answer(consumed_card, "reverse", creator="brian")
        self.assertEqual(len(brain_trust._answers(self.graph, consumed_card)), 2)

    def test_reversal_of_auto_ratified_action_survives_restart(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        consumed_card = self.card(self.action(goal=goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.answer(consumed_card, "reverse", creator="brian")
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        reopened = self.reopen()
        reopened_grant = reopened.require(grant.id)
        reopened_card = reopened.require(consumed_card.id)
        self.assertEqual(len(brain_trust._answers(reopened, reopened_card)), 2)
        self.assertFalse(brain_trust.grant_active(reopened, reopened_grant))

    def test_required_ratifications_policy_change_invalidates_and_replay_cannot_revive(self):
        """C8: a live policy retune of the graduation bar this action was
        measured against invalidates the grant, permanently."""
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        with mock.patch.object(brain_trust.policy_mod, "get_int", return_value=999):
            self.assertFalse(brain_trust.grant_active(self.graph, grant))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_goal_superseded_invalidates_grant_and_replay_cannot_revive(self):
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        newer_goal = self.goal(seed="newer")
        self.graph.put_edge(newer_goal.id, goal.id, "supersedes")
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_foreign_candidate_never_covered_by_an_unrelated_grant(self):
        """C8: a change to the granted context (above) is not the same as
        an unrelated foreign candidate, which was simply never in scope."""
        goal = self.goal()
        self.answer(self.card(self.action(goal=goal)), "grant", creator="brian")
        grant = self.only_grant()
        foreign_goal = self.goal(seed="foreign")
        foreign_card = self.card(self.action(goal=foreign_goal))
        brain_trust.reconcile_ratification_grants(self.graph)
        self.assertTrue(self.unanswered(foreign_card))
        self.assertTrue(brain_trust.grant_active(self.graph, grant))

    def test_production_card_and_real_answer_boundary_grant_flow(self):
        """C3: the actual production card constructor
        (``brain_delegation._action_ratification``) and the real owner
        answer boundary (``MissionService.answer_decision``), exercised
        end to end, in process -- no browser, no listener, no synthetic
        card-constructor substitute."""
        from agentos import brain_delegation
        from tests.factories import make_service
        goal = self.goal()
        action_event = self.action(goal=goal)
        brain = SimpleNamespace(
            graph=self.graph, repo_root=str(self.repo),
            actor=brain_trust.OPERATOR_ACTOR)
        decision = brain_delegation._action_ratification(brain, action_event)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.payload["options"], ["ratify", "reverse", "grant"])
        offer = decision.payload["grant_offer"]
        self.assertEqual(offer["expiry_seconds"], brain_trust.GRANT_LIFETIME_SECONDS)
        self.assertEqual(offer["use_limit"], brain_trust.GRANT_USE_LIMIT)
        for key in ("repository_identity", "goal_id", "goal_digest", "action_class",
                    "trust_band", "authority_envelope", "candidate_binding_version",
                    "trust_contract_version", "eligibility_rule"):
            self.assertIn(key, offer["scope"])
            self.assertIn(key, decision.payload["question"])
        from agentos.mission import AUTHORITY_ENVELOPE_DIMENSIONS
        for key in AUTHORITY_ENVELOPE_DIMENSIONS:
            self.assertIn(key, decision.payload["question"])
        for key in ("authorization_mode", "ask_first", "trust_band",
                    "required_ratifications"):
            self.assertIn(key, offer["scope"]["authority_envelope"])

        service = self.owner_service()
        result = service.answer_decision(
            decision_id=decision.id, choice="grant", approver="brian",
            channel="browser")
        self.assertEqual(result, {"decision_id": decision.id, "choice": "grant"})
        grant = self.only_grant()
        self.assertEqual(grant.payload["scope"], offer["scope"])
        self.assertEqual(grant.payload["use_limit"], brain_trust.GRANT_USE_LIMIT)

        # A second production card under the exact same scope still shows
        # Ratify and Reverse (and Grant) before any owner consent, and the
        # owner-facing answer boundary still refuses a non-owner channel.
        second_event = self.action(goal=goal)
        second_card = brain_delegation._action_ratification(brain, second_event)
        self.assertEqual(second_card.payload["options"], ["ratify", "reverse", "grant"])
        from agentos.service import ServiceError
        with self.assertRaises(ServiceError):
            service.answer_decision(
                decision_id=second_card.id, choice="reverse", approver="an-agent",
                channel=None)


    def test_preparing_candidate_evidence_does_not_write_from_a_read_snapshot(self):
        action = self.action(goal=self.goal())
        evidence = self.graph.require(action.payload["ratification_evidence_id"])
        body = evidence.payload
        goal = self.graph.require(body["goal_id"])
        brain = SimpleNamespace(graph=self.graph, actor=brain_trust.OPERATOR_ACTOR,
                                repo_root=self.identity, _intent_node=lambda: goal)
        before = self.graph.mutation_token()
        with self.graph.database.read_snapshot(self.graph.scope):
            prepared = brain_trust.bind_ratification_evidence(brain, body["proposal"], body["context"],
                                                             body["affected_paths"], action.payload)
        self.assertIn("ratification_candidate", prepared)
        self.assertEqual(self.graph.mutation_token(), before)

    def test_historical_use_survives_current_contract_and_binding_version_changes(self):
        from agentos import brain_delegation
        goal, _, grant = self.make_grant()
        early = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        with mock.patch.object(brain_trust, "CONTRACT_VERSION", 2), mock.patch.dict(
                brain_trust.CANDIDATE_BINDING_VERSIONS, {"retry": 2}):
            self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))
            self.assertFalse(brain_trust.grant_active(self.graph, grant))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))
        self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))

    def test_reopen_reconstructs_remaining_capacity_and_duplicate_actions(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant")
        grant = self.only_grant()
        first = self.action(goal=goal)
        self.card(first)
        self.assertEqual(len(brain_trust.reconcile_ratification_grants(self.graph)), 1)
        self.reopen()
        self.card(first)
        remaining = [self.card(self.action(goal=goal)) for _ in range(10)]
        self.assertEqual(len(brain_trust.reconcile_ratification_grants(self.graph)), 9)
        self.assertEqual(len(brain_trust._grant_batch_consumption_records(self.graph, grant)), 10)
        self.assertTrue(self.unanswered(remaining[-1]))
        self.assertEqual(brain_trust.reconcile_ratification_grants(self.graph), [])

    def test_authority_dimensions_come_from_actual_candidate_sources(self):
        import copy
        from agentos.mission import AUTHORITY_ENVELOPE_DIMENSIONS, default_authority_envelope
        for dimension in AUTHORITY_ENVELOPE_DIMENSIONS:
            with self.subTest(dimension=dimension):
                goal = self.goal(seed=dimension)
                origin_action = self.action(goal=goal)
                origin = self.card(origin_action)
                self.answer(origin, "grant")
                grant = self.grant_for(origin)
                body = copy.deepcopy(self.graph.require(origin_action.payload["mission_id"]).payload)
                if dimension == "writable_data":
                    body["writable_paths"] = ["docs/different.md"]
                    body["authority_envelope"] = default_authority_envelope(body)
                elif dimension == "network_destinations":
                    body["network"] = True
                    body["authority_envelope"] = default_authority_envelope(body)
                else:
                    body["authority_envelope"][dimension]["granted"] = "different explicit restriction"
                action = self.action(goal=goal, candidate_changes=body)
                self.assertIsNotNone(brain_trust._ratification_evidence(self.graph, action))
                card = self._candidate_card(action.id, origin.payload["grant_offer"], action_event=action)
                self.assertNotEqual(brain_trust._grant_candidate_scope(self.graph, card), grant.payload["scope"])
                brain_trust.apply_ratification_grant(self.graph, grant)
                self.assertTrue(self.unanswered(card))

    def test_context_changes_and_restoration_replay_without_an_invalidation_event(self):
        from agentos import brain_delegation
        cases = ("repository", "authority", "scope", "candidate_rules", "trust_version", "eligibility_rule", "policy")
        for dimension in cases:
            with self.subTest(dimension=dimension):
                goal = self.goal(seed=dimension)
                origin = self.card(self.action(goal=goal))
                self.answer(origin, "grant")
                grant = self.grant_for(origin)
                early = self.card(self.action(goal=goal))
                brain_trust.apply_ratification_grant(self.graph, grant)
                if dimension == "repository":
                    self.action(goal=goal, identity="github.com/fixture/changed", candidate_changes={
                        "repository": {"root": self.identity, "slug": "fixture/changed"}})
                elif dimension == "authority":
                    self.action(goal=goal, candidate_changes={"network": True})
                elif dimension == "scope":
                    self.action(goal=goal, candidate_changes={"excluded_scope": ["changed restriction"]})
                elif dimension == "candidate_rules":
                    with mock.patch.dict(brain_trust.CANDIDATE_BINDING_VERSIONS, {"retry": 2}):
                        self.action(goal=goal)
                elif dimension == "trust_version":
                    with mock.patch.object(brain_trust, "CONTRACT_VERSION", 2):
                        self.action(goal=goal)
                elif dimension == "eligibility_rule":
                    original = brain_trust._ELIGIBILITY_HANDLERS["retry"]
                    def changed(proposal, context):
                        return {**original(proposal, context), "reason": "changed eligibility rule"}
                    with mock.patch.dict(brain_trust._ELIGIBILITY_HANDLERS, {"retry": changed}):
                        self.action(goal=goal)
                else:
                    for old, new in ((3, 4), (4, 3)):
                        self.graph.put_node("Event", {"kind": "policy.changed",
                            "key": "brain.trust.required_ratifications", "old": old, "new": new,
                            "actor": "brian"}, {"creator": "brian"})
                # Restore every current input before any grant check runs.
                late = self.card(self.action(goal=goal))
                self.assertFalse(brain_trust._grant_invalidation_recorded(self.graph, grant))
                self.forge_batch_answer(late, grant.id, complete=True)
                self.assertFalse(brain_delegation.audit_ratification_grant_consumption(self.graph, late))
                self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))
                self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_goal_revision_and_restoration_keep_the_earlier_use_provable(self):
        from agentos import brain_delegation
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        self.answer(origin, "grant")
        grant = self.only_grant()
        early = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        revised = self.graph.put_node("Memory", {**goal.payload, "statement": "Changed scope"}, goal.provenance)
        self.graph.put_edge(revised.id, goal.id, "supersedes")
        restored = self.graph.put_node("Memory", goal.payload, goal.provenance)
        self.graph.put_edge(restored.id, revised.id, "supersedes")
        late = self.card(self.action(goal=goal))
        self.forge_batch_answer(late, grant.id, complete=True)
        self.assertFalse(brain_trust._grant_invalidation_recorded(self.graph, grant))
        self.assertFalse(brain_delegation.audit_ratification_grant_consumption(self.graph, late))
        self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_publication_order_catches_a_preallocated_policy_id(self):
        from agentos import brain_delegation
        goal, _, grant = self.make_grant()
        early = self.card(self.action(goal=goal))
        brain_trust.apply_ratification_grant(self.graph, grant)
        # A policy writer can allocate its ID before waiting for the database
        # writer. Publication, rather than lexical ID order, defines history.
        self.graph.put_node("Event", {"kind": "policy.changed", "key": "brain.trust.required_ratifications",
            "old": 3, "new": 4, "actor": "brian"}, {"creator": "brian"}, node_id="00000000000000000000000001")
        self.graph.put_node("Event", {"kind": "policy.changed", "key": "brain.trust.required_ratifications",
            "old": 4, "new": 3, "actor": "brian"}, {"creator": "brian"})
        late = self.card(self.action(goal=goal))
        self.forge_batch_answer(late, grant.id, complete=True)
        self.assertTrue(brain_delegation.audit_ratification_grant_consumption(self.graph, early))
        self.assertFalse(brain_delegation.audit_ratification_grant_consumption(self.graph, late))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))

    def test_changed_then_restored_offer_context_refuses_new_consent(self):
        goal = self.goal()
        origin = self.card(self.action(goal=goal))
        for old, new in ((3, 4), (4, 3)):
            self.graph.put_node("Event", {"kind": "policy.changed", "key": "brain.trust.required_ratifications",
                "old": old, "new": new, "actor": "brian"}, {"creator": "brian"})
        with self.assertRaisesRegex(brain_trust.MissionGradeError, "grant_offer_stale"):
            self.answer(origin, "grant")
        self.assertTrue(self.unanswered(origin))
        self.assertEqual(brain_trust._nodes(self.graph, "Decision", brain_trust.RATIFICATION_GRANT_KIND), [])

    def test_runtime_and_audit_reject_use_before_consent_and_at_expiry(self):
        from agentos import brain_delegation
        for boundary in ("before_consent", "before_expiry", "at_expiry", "after_expiry"):
            with self.subTest(boundary=boundary):
                goal = self.goal(seed=boundary)
                origin = self.card(self.action(goal=goal))
                self.answer(origin, "grant")
                grant = self.grant_for(origin)
                started = brain_trust._parse_time(grant.payload["granted_at"])
                expiry = brain_trust._parse_time(grant.payload["expires_at"])
                at = {"before_consent": started - timedelta(milliseconds=1),
                      "before_expiry": expiry - timedelta(milliseconds=1),
                      "at_expiry": expiry, "after_expiry": expiry + timedelta(milliseconds=1)}[boundary]
                card = self.card(self.action(goal=goal))
                expected = boundary == "before_expiry"
                if not expected:
                    self.assertEqual(brain_trust.apply_ratification_grant(self.graph, grant, now=at), [])
                stamp = brain_trust._grade_timestamp(at)
                with mock.patch("agentos.graph.utc_now", return_value=stamp), mock.patch(
                        "agentos.storage.graph.utc_now", return_value=stamp):
                    self.forge_batch_answer(card, grant.id, complete=True)
                self.assertEqual(brain_delegation.audit_ratification_grant_consumption(self.graph, card), expected)

    def test_deadline_crossed_while_recording_rolls_back_the_use(self):
        goal, _, grant = self.make_grant()
        card = self.card(self.action(goal=goal))
        expiry = brain_trust._parse_time(grant.payload["expires_at"])
        token = self.graph.mutation_token()
        answers = brain_trust._answers(self.graph, card)
        with mock.patch("agentos.graph.utc_now", return_value=grant.payload["expires_at"]), mock.patch(
                "agentos.storage.graph.utc_now", return_value=grant.payload["expires_at"]):
            self.assertEqual(brain_trust.apply_ratification_grant(
                self.graph, grant, now=expiry - timedelta(milliseconds=1)), [])
        self.assertTrue(self.unanswered(card))
        self.assertEqual(brain_trust._answers(self.graph, card), answers)
        self.assertEqual(brain_trust._grant_batch_consumption_records(self.graph, grant), [])
        self.assertEqual(self.graph.mutation_token(), token)

    def test_missing_candidate_authority_and_contradictory_source_facts_refuse(self):
        from dataclasses import replace
        goal = self.goal()
        unrelated = self.action(goal=goal, bind_goal=False)
        self.assertIsNone(brain_trust.ratification_grant_scope(self.graph, unrelated))
        missing = self.action(goal=goal, candidate_changes={"authority_envelope": None})
        self.assertIsNone(brain_trust.ratification_grant_scope(self.graph, missing))
        action = self.action(goal=goal)
        evidence = self.graph.require(action.payload["ratification_evidence_id"])
        bad = self.graph.put_node("Event", {**evidence.payload, "context": {
            **evidence.payload["context"], "mission_state": "RUNNING"}}, evidence.provenance)
        for _, source in self.graph.neighbors(evidence.id, edge_type="derived_from", direction="out"):
            self.graph.put_edge(bad.id, source.id, "derived_from")
        contradictory = self.graph.put_node("Event", {**action.payload,
            "ratification_evidence_id": bad.id}, action.provenance)
        self.assertIsNone(brain_trust.ratification_grant_scope(self.graph, contradictory))
        origin = self.card(self.action(goal=self.goal(seed="consent")))
        self.answer(origin, "grant")
        grant = self.grant_for(origin)
        for change in ({"offer_digest": "forged"}, {"origin_answer_id": "missing"}, {"use_limit": 10.0}):
            forged = replace(grant, payload={**grant.payload, **change})
            self.assertFalse(brain_trust.grant_active(self.graph, forged))

    def check_native_late_authority_links_cannot_repair_an_earlier_use(self):
        from agentos import brain_delegation
        self.assertIsInstance(self.graph, ProjectGraph, "requires the native cross-table journal")
        goal, _, grant = self.make_grant()
        action = self.action(goal=goal)
        card = self.card(action)
        answer = self.graph.put_node("Answer", {"choice": "ratify", "grant_id": grant.id,
            "kind": brain_trust.RATIFICATION_GRANT_CONSUMPTION_KIND,
            "action_event_id": action.id, "approver": brain_trust.RATIFICATION_GRANT_ACTOR,
            "consumed_at": brain_trust._grade_timestamp(datetime.now(timezone.utc))},
            {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        receipt = self.graph.put_node("Receipt", brain_trust.grant_use_payload(grant, card, action, answer),
                                      {"creator": brain_trust.RATIFICATION_GRANT_ACTOR})
        # Even backdating the link's display timestamp cannot change its actual
        # journal publication after the alleged consumption witness.
        with mock.patch("agentos.storage.graph.utc_now", return_value=answer.created_at):
            self.graph.put_edge(answer.id, card.id, "answers")
            self.graph.put_edge(answer.id, grant.id, "derived_from")
            self.graph.put_edge(answer.id, receipt.id, "produced")
        self.assertFalse(brain_delegation.audit_ratification_grant_consumption(self.graph, card))
        self.assertFalse(brain_trust.grant_active(self.graph, grant))


if __name__ == "__main__":
    unittest.main()
