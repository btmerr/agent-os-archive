"""Focused static contracts for the server-authorized recovery projection."""
import unittest
from unittest import mock
from types import SimpleNamespace

from agentos import corrective_replan
from agentos.mission import MissionError
from agentos.recovery_policy import resumable_hint
from agentos.service import (
    MissionService, RecoveryEligibility, ServiceError, recovery_eligibility,
)


def _plain_graph():
    """A Mock graph whose produced neighbors stand in for the native recovery scan."""
    return mock.Mock()


def _produced_neighbors(graph, mission_id):
    """The Mission's produced pairs; the native read returns a subset of these."""
    return list(graph.neighbors(mission_id, edge_type="produced", direction="out"))


class RecoveryHintContractTest(unittest.TestCase):
    def setUp(self):
        # agentos.projections.mission_recovery_events reads the native store.
        self.enterContext(mock.patch("agentos.service.mission_recovery_events",
                                     side_effect=_produced_neighbors))

    def test_cancelled_is_final_and_has_exact_projection_shape(self):
        service = object.__new__(MissionService)
        service._mission_row = mock.Mock(return_value={"state": "CANCELLED"})
        hint = service.recovery_hint("mission")
        self.assertEqual(set(hint), {"recommended_action", "reason"})
        self.assertIsNone(hint["recommended_action"])
        self.assertIn("superseding mission", hint["reason"])

    def test_non_recovery_state_has_no_action(self):
        service = object.__new__(MissionService)
        service._mission_row = mock.Mock(return_value={"state": "RUNNING"})
        self.assertIsNone(service.recovery_hint("mission")["recommended_action"])

    def test_dispatch_uses_shared_eligibility(self):
        with self.assertRaises(ServiceError) as raised:
            MissionService._require_recovery_eligibility(
                RecoveryEligibility("retry_pipeline", "candidate intact",
                                    retry_pipeline="eligible"),
                "retry_run")
        self.assertEqual(raised.exception.code, "recovery.action_ineligible")

    def test_pure_policy_auto_fix_exhausted_retained_candidate(self):
        result = recovery_eligibility(
            ("RECOVERY_REQUIRED", True, False),
            (True, "succeeded", True, True),
            (False, False),
        )
        self.assertEqual(result.recommended_action, "retry_pipeline")
        self.assertEqual(result.retry_pipeline, "eligible")
        self.assertIn("exhausted", result.reason)

    def test_pure_policy_failed_reviewed_candidate(self):
        result = recovery_eligibility(
            ("FAILED", True, False), (True, "succeeded", True, False),
            (True, True))
        self.assertEqual(result.recommended_action, "retry_delivery")
        self.assertEqual(result.retry_delivery, "eligible")

    def test_current_main_disposition_matrix(self):
        base = (("RECOVERY_REQUIRED", True, False),
                (True, "failed", False, True, True, False),
                (False, False))
        light = recovery_eligibility(*base, ("continue", False, None))
        self.assertEqual(light.recommended_action, "continue")
        self.assertIn("light blocker", light.reason)
        heavy = recovery_eligibility(*base, ("replan", False, None))
        self.assertEqual(heavy.recommended_action, "replan")
        parked = recovery_eligibility(*base, ("continue", True, None))
        self.assertIsNone(parked.recommended_action)
        successor = recovery_eligibility(*base, (None, False, "M-successor"))
        self.assertEqual(successor.recommended_action, "close_out")
        self.assertIn("M-successor", successor.reason)
        replanning = recovery_eligibility(
            *base, ("replan_requested", False, None))
        self.assertIsNone(replanning.recommended_action)
        self.assertIn("create and validate", replanning.reason)

    def test_pure_policy_historical_protocol_failure_preserves_candidate(self):
        """A legacy framing-only failure resumes its retained candidate."""
        result = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False, True, False,
             None, None, None, True),
            (False, False),
        )
        self.assertEqual(result.recommended_action, "retry_pipeline")
        self.assertEqual(result.retry_run, "ineligible")
        self.assertEqual(result.retry_pipeline, "eligible")

    def test_infrastructure_retry_is_free_and_behavioral_failure_is_unsafe(self):
        mission = ("FAILED", True, False)
        infra = recovery_eligibility(
            mission, (True, "failed", False, False, True, True),
            (False, False))
        self.assertEqual(infra.recommended_action, "retry_run")
        self.assertIn("does not consume", infra.reason)
        behavioral = recovery_eligibility(
            mission, (True, "failed", False, False, True, False),
            (False, False))
        self.assertIsNone(behavioral.recommended_action)

    def test_cartesian_policy_has_one_admission_for_every_hint(self):
        states = (
            "DRAFT", "PLANNING", "SPEC_READY", "APPROVED", "RUNNING",
            "VERIFYING", "REVIEWING", "WAITING", "FAILED",
            "RECOVERY_REQUIRED", "DRAFT_READY", "CANCELLED",
        )
        outcomes = (None, "empty", "failed", "lost", "succeeded")
        review_states = (
            (False, False), (True, False), (True, True),
        )
        for state in states:
            for outcome in outcomes:
                for review in review_states:
                    with self.subTest(state=state, outcome=outcome, review=review):
                        candidate = outcome == "succeeded"
                        result = recovery_eligibility(
                            (state, True, state == "CANCELLED"),
                            (True, outcome, candidate, True), review)
                        admissions = {
                            action for action in (
                                "retry_run", "retry_pipeline", "retry_delivery")
                            if getattr(result, action) == "eligible"
                        }
                        expected = ({result.recommended_action}
                                    if result.recommended_action else set())
                        self.assertEqual(admissions, expected)
                        self.assertTrue(result.reason)

    def test_complete_recovery_hint_matrix(self):
        allocation = {"run_id": "run", "repository_root": "/repo",
                      "base_commit": "a" * 40, "branch_name": "agentos/run",
                      "worktree_path": "/worktree", "created_at": "now",
                      "status": "allocated"}
        approval = SimpleNamespace(payload={"choice": "approve", "digest": "d",
                                             "base_commit": "a" * 40})
        review = SimpleNamespace(type="Review", payload={"approve": True})
        run = SimpleNamespace(id="run", payload={"allocation": allocation})
        mission = SimpleNamespace(payload={})
        cases = (
            ("cancelled", "CANCELLED", True, True, "lost", False, False, None),
            ("running", "RUNNING", True, True, "lost", False, False, None),
            ("no run", "FAILED", False, True, "lost", False, False, None),
            ("missing run", "FAILED", True, False, "lost", False, False, None),
            ("reviewed candidate", "RECOVERY_REQUIRED", True, True, "succeeded", True, True,
             "retry_delivery"),
            ("successful candidate", "FAILED", True, True, "succeeded", False, True,
             "retry_pipeline"),
            ("unsuccessful run", "FAILED", True, True, "failed", False, False, None),
            ("lost run", "RECOVERY_REQUIRED", True, True, "lost", False, False, None),
            ("known ineligible", "FAILED", True, True, "failed", False, False, None),
        )
        for name, state, has_run, run_exists, outcome, reviewed, candidate, expected in cases:
            with self.subTest(name=name):
                service = object.__new__(MissionService)
                service._mission_row = mock.Mock(return_value={
                    "state": state, "run_id": "run" if has_run else None,
                    "decision_id": "decision", "blocked_reason": ""})
                service.graph = _plain_graph()
                service.graph.get.return_value = run if run_exists else None
                service.graph.require.return_value = mission
                service.graph.neighbors.side_effect = lambda node_id, **_kwargs: (
                    [(None, review)] if node_id == "run" and reviewed else
                    ([(None, approval)] if node_id == "decision" and name != "known ineligible" else []))
                service.registry = mock.Mock()
                handle = mock.Mock(); handle.outcome.return_value = {"status": outcome}
                service.registry.get.return_value = handle
                observer = mock.Mock()
                observer.is_dirty.return_value = False
                observer.observe_head.return_value = "head"
                service._recovery_worktree_observer = mock.Mock(return_value=observer)
                service._approved_review_head = mock.Mock(return_value="head")
                service._observe_candidate_stats = mock.Mock(
                    return_value={"files": ["change"] if candidate else []})
                # A successful candidate here is assumed intact (committed and
                # bound); test_unresumable_candidate_is_not_offered_retry_pipeline
                # covers one that is not.
                service._pipeline_candidate_matches = mock.Mock(return_value=True)
                with mock.patch("agentos.service.Path.is_dir", return_value=True), \
                     mock.patch("agentos.service.check_approval"):
                    hint = service.recovery_hint("mission")
                self.assertEqual(hint["recommended_action"], expected)
                self.assertEqual(set(hint), {"recommended_action", "reason"})

    def test_provider_failure_retry_requires_valid_approval(self):
        allocation = {"run_id": "run", "repository_root": "/repo",
                      "base_commit": "a" * 40, "branch_name": "agentos/run",
                      "worktree_path": "/worktree", "created_at": "now",
                      "status": "allocated"}
        approval = SimpleNamespace(payload={"choice": "approve", "digest": "d",
                                             "base_commit": "a" * 40})
        run = SimpleNamespace(id="run", payload={"allocation": allocation})
        mission = SimpleNamespace(payload={})

        def hint(*, outcome, blocked_reason="", approval_valid=True):
            service = object.__new__(MissionService)
            service._mission_row = mock.Mock(return_value={
                "state": "FAILED", "run_id": "run", "decision_id": "decision",
                "blocked_reason": blocked_reason,
            })
            service.graph = _plain_graph()
            service.graph.get.return_value = run
            service.graph.require.return_value = mission
            service.graph.neighbors.side_effect = lambda node_id, **kwargs: (
                [(None, approval)]
                if node_id == "decision" and kwargs.get("edge_type") == "answers"
                else []
            )
            service.registry = mock.Mock()
            handle = mock.Mock()
            handle.outcome.return_value = {"status": outcome}
            service.registry.get.return_value = handle
            approval_check = (
                None if approval_valid else MissionError("approval.digest_mismatch")
            )
            with mock.patch("agentos.service.Path.is_dir", return_value=True), \
                 mock.patch("agentos.service.check_approval",
                            side_effect=approval_check):
                return service.recovery_hint("mission")

        provider_failure = hint(outcome="provider_failed")
        self.assertEqual(provider_failure["recommended_action"], "retry_run")
        self.assertIn("infrastructure-shaped", provider_failure["reason"])

        blocked_marker = hint(
            outcome="failed", blocked_reason="run.provider_failed: engine refused")
        self.assertEqual(blocked_marker["recommended_action"], "retry_run")

        invalid_approval = hint(
            outcome="provider_failed", approval_valid=False)
        self.assertIsNone(invalid_approval["recommended_action"])

    def test_projection_never_constructs_mutating_worktree_manager(self):
        allocation = SimpleNamespace(repository_root="/repo", worktree_path="/worktree")
        with mock.patch("agentos.service.WorktreeManager.__init__",
                        side_effect=AssertionError("constructor mutates")):
            observer = MissionService._recovery_worktree_observer(allocation)
        self.assertEqual(observer.repository_root.as_posix(), "/repo")

    def test_retry_run_delegates_to_the_native_retry(self):
        service = object.__new__(MissionService)
        with mock.patch("agentos.storage.run_retry.retry",
                        return_value={"state": "RUNNING"}) as retry:
            self.assertEqual(service.retry_run("mission"), {"state": "RUNNING"})
        retry.assert_called_once_with(service, "mission")

    @staticmethod
    def _succeeded_candidate_service(
        *, blocked_reason, events=(), delivered_commit=None, matches=True,
    ):
        """A FAILED mission with an unreviewed, succeeded, available
        candidate -- the shape that otherwise recommends retry_pipeline
        (see test_unreviewed_succeeded_candidate_still_recommends_
        retry_pipeline in tests/test_recovery_eligibility.py) -- so each
        stop-recovery override under test is proven against a candidate
        that would have gotten a recommendation without it. ``matches`` is
        the answer of the candidate check retry_pipeline enforces; by
        default the candidate is assumed intact (committed and bound)."""
        allocation = {"run_id": "run", "repository_root": "/repo",
                      "base_commit": "a" * 40, "branch_name": "agentos/run",
                      "worktree_path": "/worktree", "created_at": "now",
                      "status": "allocated"}
        run = SimpleNamespace(id="run", payload={"allocation": allocation})
        mission = SimpleNamespace(payload={})
        service = object.__new__(MissionService)
        service._mission_row = mock.Mock(return_value={
            "state": "FAILED", "run_id": "run", "decision_id": "decision",
            "blocked_reason": blocked_reason})
        service.graph = _plain_graph()
        service.graph.get.return_value = run
        service.graph.require.return_value = mission

        def neighbors(node_id, **kwargs):
            if kwargs.get("edge_type") == "produced" and node_id in ("run", "mission"):
                return list(events)
            return []

        service.graph.neighbors.side_effect = neighbors
        service.registry = mock.Mock()
        handle = mock.Mock()
        handle.outcome.return_value = {"status": "succeeded"}
        service.registry.get.return_value = handle
        observer = mock.Mock()
        observer.is_dirty.return_value = False
        observer.observe_head.return_value = "d" * 40
        service._recovery_worktree_observer = mock.Mock(return_value=observer)
        service._observe_candidate_stats = mock.Mock(
            return_value={"files": ["changed.txt"]})
        service._recovery_delivered_commit = mock.Mock(
            return_value=delivered_commit)
        service._pipeline_candidate_matches = mock.Mock(return_value=matches)
        return service

    @classmethod
    def _succeeded_candidate_hint(cls, **facts):
        service = cls._succeeded_candidate_service(**facts)
        with mock.patch("agentos.service.Path.is_dir", return_value=True):
            return service, service.recovery_hint("mission")

    def test_unresumable_candidate_is_not_offered_retry_pipeline(self):
        """2026-11-08: Builds 01M6WRVYAW and 01M6WQ0RY8 were offered a
        resume that retry_pipeline refused with
        storage.pipeline_restart_candidate_changed. The hint and the
        refusal now apply the same candidate check."""
        for blocked_reason, action in (
                ("verification failed", "replan"),
                ("auto-fix exhausted after 2 attempts", "retry_run")):
            with self.subTest(action=action):
                service = self._succeeded_candidate_service(
                    blocked_reason=blocked_reason, matches=False)
                with mock.patch("agentos.service.Path.is_dir", return_value=True), \
                        mock.patch("agentos.brain_recovery._lapsed_approval", return_value=None):
                    hint = service.recovery_hint("mission")
                    refusal = service.retry_refusal("mission", "retry_pipeline")
                    run_refusal = service.retry_refusal("mission", "retry_run")
                self.assertEqual(hint["recommended_action"], action)
                self.assertEqual(hint["recovery_code"],
                                 "storage.pipeline_restart_candidate_changed")
                self.assertIn("run run", hint["reason"])
                self.assertEqual(refusal["requested_action"], "retry_pipeline")
                self.assertEqual(refusal["recovery_hint"], hint)
                # The advice and the refusal agree: retry_run is offered
                # exactly when retry_refusal admits it.
                self.assertEqual(run_refusal is None, action == "retry_run")

    def test_matching_candidate_keeps_retry_pipeline(self):
        service = self._succeeded_candidate_service(blocked_reason="verification failed")
        with mock.patch("agentos.service.Path.is_dir", return_value=True):
            hint = service.recovery_hint("mission")
            self.assertIsNone(service.retry_refusal("mission", "retry_pipeline"))
        self.assertEqual(hint["recommended_action"], "retry_pipeline")
        self.assertNotIn("recovery_code", hint)
        self.assertEqual(service._pipeline_candidate_matches.call_count, 2)

    def test_other_hints_never_run_the_candidate_check(self):
        """The check regenerates a manifest, and the Builds list asks for
        every failed Build's hint: only a retry_pipeline hint pays for it."""
        landed = "f" * 40
        for facts in ({"blocked_reason": "verification failed", "delivered_commit": landed},
                      {"blocked_reason": "run.executor_interrupted: background task killed"}):
            with self.subTest(**facts):
                service = self._succeeded_candidate_service(**facts)
                service._pipeline_candidate_matches.side_effect = AssertionError(
                    "candidate check ran for a hint that is not retry_pipeline")
                with mock.patch("agentos.service.Path.is_dir", return_value=True), \
                        mock.patch("agentos.brain_recovery._lapsed_approval", return_value=None):
                    hint = service.recovery_hint("mission")
                self.assertNotEqual(hint["recommended_action"], "retry_pipeline")
        recompose = {"recommended_action": "retry_pipeline", "reason": "recompose"}
        self.assertIs(resumable_hint(recompose, {"state": "RECOMPOSE_BLOCKED"}, None, None), recompose)

    def test_explicit_incomplete_admission_stops_recovery(self):
        """`run.incomplete` recorded with reason executor_reported_incomplete
        (the executor's own `Incomplete:` self-report) must never be
        retried automatically -- that negative admission stops delivery."""
        event = SimpleNamespace(type="Event", payload={
            "kind": "run.incomplete", "reason": "executor_reported_incomplete",
            "detail": "the CLI test still fails on macOS"})
        _service, hint = self._succeeded_candidate_hint(
            blocked_reason="run.executor_incomplete: the CLI test still "
                            "fails on macOS",
            events=[(None, event)])
        self.assertIsNone(hint["recommended_action"])
        self.assertIn("unfinished work", hint["reason"])

    def test_negated_incomplete_event_preserves_candidate_recovery(self):
        event = SimpleNamespace(type='Event', payload={'kind': 'run.incomplete',
            'reason': 'executor_reported_incomplete',
            'detail': 'none for executor scope. Browser observation is a later harness stage.'})
        _service, hint = self._succeeded_candidate_hint(
            blocked_reason='run.executor_incomplete: none for executor scope.', events=[(None, event)])
        self.assertEqual(hint['recommended_action'], 'retry_pipeline')

    def test_historical_framing_failure_without_explicit_event_retries_pipeline(self):
        """The same blocked_reason prefix with no recorded run.incomplete
        event is a pre-harness-owned-completion framing rejection, not an
        executor self-report; its surviving candidate is still resumable."""
        _service, hint = self._succeeded_candidate_hint(
            blocked_reason="run.executor_incomplete: changed candidate "
                            "omitted the required terminal AGENTOS-COMPLETE "
                            "claim",
            events=[])
        self.assertEqual(hint["recommended_action"], "retry_pipeline")

    def test_delivered_candidate_stops_recovery_and_names_the_commit(self):
        """An exact patch-id match on origin/main means the outcome already
        landed; recommending retry_pipeline again would be redundant."""
        landed = "f" * 40
        _service, hint = self._succeeded_candidate_hint(
            blocked_reason="verification failed", delivered_commit=landed)
        self.assertIsNone(hint["recommended_action"])
        self.assertIn(landed, hint["reason"])
        self.assertIn("audit", hint["reason"])

    def test_no_exact_patch_match_leaves_recommendation_unchanged(self):
        """A writable-path or file overlap alone is never read as proof the
        outcome landed; without an exact `git patch-id` match, the ordinary
        recommendation for a surviving successful candidate stands."""
        _service, hint = self._succeeded_candidate_hint(
            blocked_reason="verification failed", delivered_commit=None)
        self.assertEqual(hint["recommended_action"], "retry_pipeline")

    def test_unavailable_git_is_inconclusive_not_an_error(self):
        """origin/main unreachable or the Git binary missing must never
        raise out of the read-only delivered-patch probe, and the mission's
        existing recovery recommendation must stand unchanged."""
        service = object.__new__(MissionService)
        service._recovery_git = mock.Mock(
            side_effect=OSError("git executable missing"))
        self.assertIsNone(
            service._recovery_delivered_commit("/repo", "a" * 40, "b" * 40))

        service._recovery_git = mock.Mock(return_value=SimpleNamespace(
            returncode=128, stdout="", stderr="fatal: not a git repository"))
        self.assertIsNone(service._recovery_origin_main_patch_ids("/repo"))
        self.assertIsNone(
            service._recovery_delivered_commit("/repo", "a" * 40, "b" * 40))

        # End to end: the same failure surfaces through recovery_hint as a
        # no-op for the delivered-match check, not a raised exception, and
        # the ordinary recommendation for the surviving candidate stands.
        allocation = {"run_id": "run", "repository_root": "/repo",
                      "base_commit": "a" * 40, "branch_name": "agentos/run",
                      "worktree_path": "/worktree", "created_at": "now",
                      "status": "allocated"}
        run = SimpleNamespace(id="run", payload={"allocation": allocation})
        mission = SimpleNamespace(payload={})
        service.graph = _plain_graph()
        service.graph.get.return_value = run
        service.graph.require.return_value = mission
        service.graph.neighbors.return_value = []
        service._mission_row = mock.Mock(return_value={
            "state": "FAILED", "run_id": "run", "decision_id": "decision",
            "blocked_reason": "verification failed"})
        service.registry = mock.Mock()
        handle = mock.Mock()
        handle.outcome.return_value = {"status": "succeeded"}
        service.registry.get.return_value = handle
        observer = mock.Mock()
        observer.is_dirty.return_value = False
        observer.observe_head.return_value = "d" * 40
        service._recovery_worktree_observer = mock.Mock(return_value=observer)
        service._observe_candidate_stats = mock.Mock(
            return_value={"files": ["changed.txt"]})
        # The candidate is assumed intact (committed and bound), so the
        # ordinary resume recommendation is what the probe must leave alone.
        service._pipeline_candidate_matches = mock.Mock(return_value=True)
        with mock.patch("agentos.service.Path.is_dir", return_value=True):
            hint = service.recovery_hint("mission")
        self.assertEqual(hint["recommended_action"], "retry_pipeline")

    def test_pure_policy_explicit_incomplete_admission_has_no_action(self):
        result = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False, True, False, None, None, None,
             True, False, True),
            (False, False),
        )
        self.assertIsNone(result.recommended_action)
        self.assertEqual(result.retry_pipeline, "ineligible")
        self.assertEqual(result.retry_run, "ineligible")

    def test_pure_policy_delivered_candidate_has_no_action(self):
        commit = "c" * 40
        result = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False, True, False, None, None, None,
             False, False, False, commit),
            (False, False),
        )
        self.assertIsNone(result.recommended_action)
        self.assertEqual(result.retry_pipeline, "ineligible")
        self.assertIn(commit, result.reason)


class CorrectiveReplanPolicyTest(unittest.TestCase):
    def test_teach_contract_match_renders_every_remedy_and_standing_scope(self):
        contracts = {item.gate_id: item
                     for item in corrective_replan.load_contracts()}
        for gate_id in (
                "canonical_lane_registration", "structure_ratchet"):
            contract = contracts[gate_id]
            matched = corrective_replan.match_failure(
                f"verification output: {contract.failure_signature}fixture")
            self.assertEqual(matched, contract)
            self.assertIn(gate_id, matched.message)
            self.assertIn("Everything else stands.", matched.message)
            for remedy in contract.remedy:
                self.assertIn(remedy, matched.message)

    def test_unmatched_ambiguous_and_protected_scopes_are_ineligible(self):
        self.assertIsNone(corrective_replan.match_failure("ordinary failure"))
        contracts = corrective_replan.load_contracts()
        ambiguous = "\n".join(
            item.failure_signature for item in contracts[:2])
        self.assertIsNone(corrective_replan.match_failure(ambiguous))
        protected = MissionService.PROTECTED_ADMISSION_PREFIXES
        for paths in (
                [], ["agentos/service.py"], ["agentos"],
                ["agentos/service.py/internal"]):
            with self.subTest(paths=paths):
                self.assertTrue(corrective_replan.covers_protected_path(
                    paths, protected))
        self.assertFalse(corrective_replan.covers_protected_path(
            ["tests/test_new_feature.py"], protected))

    @staticmethod
    def _service(*, paths, turns=()):
        service = object.__new__(MissionService)
        mission = SimpleNamespace(payload={
            "writable_paths": list(paths),
            "engine_mix": {"execution": "codex"},
        })
        conversation = SimpleNamespace(
            id="conversation-head", payload={"turns": list(turns)})
        service.graph = _plain_graph()
        service.graph.require.return_value = mission
        service.graph.head_of.return_value = conversation
        service._mission_row = mock.Mock(return_value={
            "conversation_id": "conversation-root"})
        service.transports = {"stub": mock.sentinel.transport}
        service._planning_execution_engines = mock.Mock(
            return_value={"codex"})
        service._absorb_planner_view = mock.Mock()
        return service

    def test_service_routes_policy_turn_through_planner_and_absorption(self):
        service = self._service(paths=["tests/gate_manifest.json"])
        planner = mock.Mock()
        planner.reply.return_value = {
            "state": "SPEC_READY", "conversation_id": "new-conversation",
            "mission_id": "successor", "decision_id": "decision",
        }
        failure = "add discovered modules to the canonical lane map: test_x"
        with mock.patch(
                "agentos.corrective_replan.Planner", return_value=planner):
            view = corrective_replan.attempt(service, "failed", failure)
        self.assertEqual(view["mission_id"], "successor")
        reply = planner.reply.call_args.kwargs
        self.assertEqual(reply["actor"], "agentos-policy")
        self.assertIn("canonical_lane_registration", reply["user_message"])
        self.assertIn("Everything else stands.", reply["user_message"])
        service._absorb_planner_view.assert_called_once_with(
            view,
            supersession_cause=(
                "automatic corrective replan for TEACH-1 gate "
                "canonical_lane_registration"),
        )

    def test_repeated_signature_and_protected_mission_keep_fallback(self):
        contract = corrective_replan.match_failure(
            "structure ratchet: agentos/service.py loc")
        repeated = self._service(paths=["agentos/feature.py"], turns=[{
            "role": "agentos-policy", "text": contract.message,
        }])
        protected = self._service(paths=["agentos/service.py"])
        with mock.patch("agentos.corrective_replan.Planner") as planner:
            self.assertIsNone(corrective_replan.attempt(
                repeated,
                "successor", "structure ratchet: same measure"))
            self.assertIsNone(corrective_replan.attempt(
                protected,
                "failed", "structure ratchet: protected"))
        planner.assert_not_called()

    def test_verification_failure_passes_recorded_evidence_to_policy(self):
        service = object.__new__(MissionService)
        service._observe = mock.Mock()
        with mock.patch("agentos.corrective_replan.attempt") as attempt:
            service._fail_or_fix(
                "mission", mock.sentinel.run, mock.sentinel.allocation, {},
                cause="verification_failed", blocked="verification failed",
                failure_evidence="structure ratchet: agentos/x.py loc",
                cursor=mock.sentinel.cursor,
            )
        attempt.assert_called_once_with(
            service, "mission",
            "verification failed\nstructure ratchet: agentos/x.py loc")


if __name__ == "__main__":
    unittest.main()
