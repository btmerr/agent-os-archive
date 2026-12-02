"""Recovery eligibility and delivery-time validation must consult the same
receipt-validity check, so a receipt the delivery validator would reject is
never offered as retry_delivery, and a receipt_invalid recovery state's own
prescribed action (retry_pipeline) is always legal. Hermetic: constructs
MissionService against a real graph fixture directly, mocking only the
worktree/registry seams — no engines, oracles, or real subprocess
supervisors. Must not import agentos.runner.process (see test_recovery_park,
which stays supervisor-spawning and preflight-banned from verification)."""
import tempfile
import itertools
import threading
import os
import re
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import policy as policy_mod
from agentos.mission import mission_digest
from agentos.recompose_recovery import ManualComposition
from agentos.recovery_policy import RecoveryEligibility
from agentos.service import MissionService, ServiceError, recovery_eligibility
from agentos.storage import failed_pipeline, run_retry
from agentos.storage.database import StorageError
from tests.factories import NativeGraphCase

HEAD = "b" * 40
STALE_HEAD = "c" * 40
BASE = "a" * 40
PR_URL = "https://github.com/t/t/pull/9"
CANDIDATE_CHANGED_REASON = (
    "changed artifacts differ from the reviewed candidate ("
    "verification.receipt_invalid); a new verification and review cycle "
    "is required")


class ObservedRemote:
    """Read-only PR observation double for the stuck-settlement sweep."""

    def __init__(self, live):
        self.live = dict(live)
        self.calls = 0

    def observe_pull_request(self, record):
        self.calls += 1
        return dict(self.live)


#: Legal workflow steps that bring a new Build to each state. The last step
#: records the state's blocked reason.
_TO_VERIFYING = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"))
_TO_REVIEWING = _TO_VERIFYING + (("REVIEWING", "review_begin"),)
_TO_DRAFT_READY = _TO_REVIEWING + (("DRAFT_READY", "delivered"),)
STEPS = {
    "VERIFYING": _TO_VERIFYING,
    "REVIEWING": _TO_REVIEWING,
    "RECOVERY_REQUIRED": _TO_VERIFYING + (("RECOVERY_REQUIRED", "inspection_failed"),),
    "FAILED": _TO_VERIFYING + (("FAILED", "verification_failed"),),
    "DRAFT_READY": _TO_DRAFT_READY,
    "RECOMPOSE_BLOCKED": _TO_DRAFT_READY + (("RECOMPOSE_BLOCKED", "verification_failed"),),
}


class NativeBuildFixture(NativeGraphCase):
    """Builds on the native store, brought to each state only through legal
    workflow transitions recorded by the workflow store."""

    _ids = itertools.count(1)

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()

    def _mission(self, *, limits=None):
        payload = {"repository": {"root": str(self.root), "slug": None},
                   "verification_commands": [["true"]]}
        if limits is not None:
            payload["limits"] = limits
        return self.mission(f"build-{next(self._ids)}", goal="test build", payload=payload)

    def _run(self, mission_id):
        allocation = {
            "run_id": "run-1", "repository_root": str(self.root),
            "base_commit": BASE, "branch_name": "agentos/run-1",
            "worktree_path": str(self.worktree), "created_at": "now",
            "status": "allocated",
        }
        run = self.graph.put_node(
            "Run", {"allocation": allocation,
                    "run_dir": str(self.root / "run_dir")},
            {"creator": "test", "mission": mission_id})
        self.graph.put_edge(mission_id, run.id, "executed_as")
        return run

    def _transition(self, mission_id, state, trigger, *, run_id=None, blocked=None):
        """One legal workflow step, as a command or an observation as its trigger requires."""
        from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind
        version = self.workflow.get(self.graph.scope, self.graph.project, mission_id)["version"]
        request = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
        self.workflow.apply(self.graph.scope, self.graph.project, request(
            mission_id=mission_id, to_state=state, trigger=trigger, expected_version=version,
            run_id=run_id, blocked=blocked), key=f"{mission_id}:{version}")

    def _row(self, mission_id, run_id, *, state, blocked_reason=""):
        """Bring a new Build to ``state`` on ``run_id``; the last step records ``blocked_reason``."""
        steps = STEPS[state]
        for index, (to_state, trigger) in enumerate(steps):
            last = index == len(steps) - 1
            self._transition(mission_id, to_state, trigger, run_id=run_id,
                             blocked=(blocked_reason or None) if last else None)
        return self.service._mission_row(mission_id)


class RecoveryEligibilityTest(NativeBuildFixture):
    def setUp(self):
        super().setUp()
        self._seams()

    def _seams(self):
        self.service = self.make_service()
        # Lightweight seams: a real run supervisor is out of scope here — only
        # the git-intactness and receipt-validity signals under test matter.
        self.service._cleanup_cancelled_worktree = mock.Mock()
        self.service._cleanup_merged_worktree = mock.Mock()
        # The run outcome is a double; the worker fence and host stay the real
        # registry's, which every native write checks.
        real = self.service.registry
        self.service.registry = mock.Mock(epoch=real.epoch, host=real.host)
        handle = mock.Mock()
        handle.outcome.return_value = {"status": "succeeded"}
        self.service.registry.get.return_value = handle
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.service._recovery_worktree_observer = mock.Mock(
            return_value=SimpleNamespace(
                is_dirty=mock.Mock(return_value=False),
                observe_head=mock.Mock(return_value=HEAD),
            ))
        self.service._approved_review_head = mock.Mock(return_value=HEAD)
        self.service._observe_candidate_stats = mock.Mock(
            return_value={"files": ["changed.txt"]})
        # The retained candidate is assumed intact (committed, with a
        # passing manifest binding at its head), as retry_pipeline requires.
        # test_unbound_candidate_is_not_offered_retry_pipeline runs the real
        # check against a candidate that has no binding.
        self.service._pipeline_candidate_matches = mock.Mock(return_value=True)

    def _review(self, run_id):
        review = self.graph.put_node(
            "Review", {"approve": True, "head_commit": HEAD},
            {"creator": "test"})
        self.graph.put_edge(run_id, review.id, "reviewed_by")
        return review

    def _blocked_review(self, run_id, **payload):
        review = self.graph.put_node(
            "Review", {"approve": False, "head_commit": HEAD, **payload},
            {"creator": "test"})
        self.graph.put_edge(run_id, review.id, "reviewed_by")
        return review

    def _fixture(self, *, blocked_reason="", limits=None):
        mission = self._mission(limits=limits)
        run = self._run(mission.id)
        self._review(run.id)
        row = self._row(
            mission.id, run.id, state="RECOVERY_REQUIRED",
            blocked_reason=blocked_reason)
        return mission, run, row

    def test_retry_refusal_answers_as_each_retry_would(self):
        """The Brain asks this before it asks the owner (2026-11-05: three
        owner-authorized retries failed on execution)."""
        actions = ("retry_run", "retry_pipeline", "retry_delivery")
        mission, run, _ = self._fixture()
        eligibility = self.service._recovery_eligibility(mission.id)
        for action in actions:
            with self.subTest(state="RECOVERY_REQUIRED", action=action):
                refusal = self.service.retry_refusal(mission.id, action)
                self.assertEqual(refusal is None, getattr(eligibility, action) == "eligible")
                if refusal is not None:
                    self.assertEqual(refusal["recovery_hint"]["recommended_action"],
                                     eligibility.recommended_action)
        self.assertTrue(any(self.service.retry_refusal(mission.id, action) for action in actions))
        # Each state is reached by a legal transition, in an order the workflow allows.
        allowed = (("WAITING", "delivery_blocked", ("retry_delivery",)),
                   ("VERIFYING", "retry_pipeline", ("retry_pipeline",)),
                   ("REVIEWING", "review_begin", ("retry_pipeline",)),
                   ("DRAFT_READY", "delivered", ()))
        for state, trigger, open_actions in allowed:
            self._transition(mission.id, state, trigger, blocked="Pre-landing gate failed: tests.test_x")
            for action in actions:
                with self.subTest(state=state, action=action):
                    refusal = self.service.retry_refusal(mission.id, action)
                    self.assertEqual(refusal is None, action in open_actions)
                    if refusal is not None:
                        self.assertEqual((refusal["state"], refusal["requested_action"]),
                                         (state, action))
        self.assertEqual(self.service._mission_row(mission.id)["state"], "DRAFT_READY")
        with self.assertRaises(ServiceError) as raised:
            self.service.retry_delivery(mission.id)
        self.assertEqual(raised.exception.code, "retry.state_invalid")

    def test_a_retry_run_the_launch_would_refuse_is_not_recommended(self):
        """2026-11-11: the hint recommended retry_run for two Builds whose
        approvals had expired; every retry answered approval.expired."""
        from agentos import approval_binding
        mission, _, row = self._fixture()
        retry = RecoveryEligibility("retry_run", "run was lost", retry_run="eligible")
        expired = approval_binding.ApprovalBindingError(approval_binding.CODE_EXPIRED, {"expires_at": "then"})
        with mock.patch.object(MissionService, "_recovery_eligibility", return_value=retry), \
                mock.patch.object(approval_binding, "require_launch", side_effect=expired) as launch:
            hint = self.service.recovery_hint(mission.id)
            self.assertIsNone(hint["recommended_action"])
            self.assertEqual(hint["recovery_code"], "approval.expired")
            self.assertIn("fresh exact digest/base approval", hint["reason"])
            refusal = self.service.retry_refusal(mission.id, "retry_run")
            self.assertEqual((refusal["requested_action"], refusal["recovery_hint"]), ("retry_run", hint))
            for unbound in (None, approval_binding.ApprovalBindingError(approval_binding.CODE_DIGEST)):
                launch.side_effect = unbound
                self.assertEqual(self.service.recovery_hint(mission.id)["recommended_action"], "retry_run")
                self.assertIsNone(self.service.retry_refusal(mission.id, "retry_run"))
        resume = RecoveryEligibility("retry_pipeline", "candidate kept", retry_pipeline="eligible")
        with mock.patch.object(MissionService, "_recovery_eligibility", return_value=resume), \
                mock.patch.object(approval_binding, "require_launch", side_effect=expired) as launch:
            self.assertEqual(self.service.recovery_hint(mission.id)["recommended_action"], "retry_pipeline")
            self.assertIsNone(self.service.retry_refusal(mission.id, "retry_pipeline"))
            launch.assert_not_called()

    def test_unbound_candidate_is_not_offered_retry_pipeline(self):
        """2026-11-08: the card offered a resume that retry_pipeline refused
        (Builds 01M6WRVYAW, 01M6WQ0RY8). A clean candidate with no recorded
        manifest binding fails the real candidate check, so the hint and
        retry_refusal both turn away from retry_pipeline."""
        del self.service._pipeline_candidate_matches
        mission = self._mission()
        run = self._run(mission.id)
        row = self._row(mission.id, run.id, state="FAILED", blocked_reason="verification failed")
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        self.assertFalse(self.service._pipeline_candidate_matches(row))
        hint = self.service.recovery_hint(mission.id)
        self.assertEqual(hint["recommended_action"], "replan")
        self.assertEqual(hint["recovery_code"], "storage.pipeline_restart_candidate_changed")
        self.assertIn(run.id, hint["reason"])
        refusal = self.service.retry_refusal(mission.id, "retry_pipeline")
        self.assertEqual((refusal["requested_action"], refusal["recovery_hint"]), ("retry_pipeline", hint))
        self.assertIsNotNone(self.service.retry_refusal(mission.id, "retry_run"))
        # The retry's own rejection is unchanged.
        with self.assertRaises(StorageError) as raised:
            failed_pipeline.claim(self.service, row, (None, eligibility), automatic=False)
        self.assertEqual(str(raised.exception), "storage.pipeline_restart_candidate_changed")
        # An exhausted Build keeps its fresh-lineage retry_run door instead.
        self._transition(mission.id, "FAILED", "provider_failed", blocked="auto-fix exhausted after 2 attempts")
        self.assertEqual(self.service.recovery_hint(mission.id)["recommended_action"], "retry_run")
        self.assertIsNone(self.service.retry_refusal(mission.id, "retry_run"))

    def test_retry_refusal_keeps_the_exhausted_retry_run_door(self):
        mission, _, _ = self._fixture(blocked_reason="auto-fix exhausted after 2 attempts")
        eligibility = self.service._recovery_eligibility(mission.id)
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        self.assertNotEqual(eligibility.retry_run, "eligible")
        self.assertIsNone(self.service.retry_refusal(mission.id, "retry_run"))

    def test_review_blocked_candidate_recommends_replan_not_retry_pipeline(self):
        """A substantive binding-review block on a surviving candidate must
        route to a corrective replan: retry_pipeline re-reviews the identical
        candidate and can only re-block (2026-08-23 five-round loop)."""
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False),
            (False, False, True))
        self.assertEqual(eligibility.recommended_action, "replan")
        self.assertEqual(eligibility.retry_pipeline, "ineligible")
        self.assertIn("identical candidate", eligibility.reason)

    def test_review_infrastructure_failure_recommends_retry_pipeline(self):
        """A scorer or reviewer-transport failure is not a finding about the
        candidate: re-running the pipeline re-reviews it (2026-09-10,
        mission 01M24TE973 was told to replan with no reviewer finding)."""
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False),
            (False, False, False, True))
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        self.assertIn("Review infrastructure failed", eligibility.reason)
        self.assertIn("identical retained candidate", eligibility.reason)

    def test_legacy_redacted_confirmation_can_retry_but_new_or_substantive_blocks_cannot(self):
        from copy import deepcopy
        from agentos.overseer import infrastructure_shaped_review
        legacy = dict(outcome="reviewer_blocked", blockers=["criterion_unverified.1"],
            prompt_ref={"template": {"id": "review.analysis", "version": 5},
                "criteria_confirmation": {"template": {
                    "id": "review.criteria_confirmation", "version": 2}, "positions": [1]}},
            evidence={"mechanical_proof": {"admission_enabled": False, "criteria": [
                {"criterion": "Do not change authorization behavior.", "reviewer_confirmed": False}]}})
        mission = self._mission()
        run = self._run(mission.id)
        self._blocked_review(run.id, **legacy)
        row = self._row(mission.id, run.id, state="FAILED")
        self.assertTrue(infrastructure_shaped_review(legacy))
        self.assertEqual(self.service._recovery_eligibility(mission.id, row=row).retry_pipeline, "eligible")
        for variant in ("current", "substantive", "uncorrupted", "uncertain", "malformed"):
            changed = deepcopy(legacy)
            if variant == "current": changed["prompt_ref"]["template"]["version"] = 6
            elif variant == "substantive": changed["blockers"].append("score_threshold.output_correctness")
            elif variant == "uncorrupted": changed["evidence"]["mechanical_proof"]["criteria"][0]["criterion"] = "Writes the output."
            elif variant == "uncertain": changed["prompt_ref"]["criteria_confirmation"]["positions"] = [True]
            else: changed["evidence"] = ["untrusted"]
            with self.subTest(variant=variant):
                self.assertFalse(infrastructure_shaped_review(changed))

    def test_substantive_block_outranks_an_infrastructure_failure(self):
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False),
            (False, False, True, True))
        self.assertEqual(eligibility.recommended_action, "replan")
        self.assertEqual(eligibility.retry_pipeline, "ineligible")

    def test_observed_scorer_failure_review_is_infrastructure_shaped(self):
        from agentos.overseer import infrastructure_shaped_review
        mission = self._mission()
        run = self._run(mission.id)
        scorer_failed = self._blocked_review(
            run.id, outcome="transport_unavailable",
            blockers=["scorer.scorer.request_failed"],
            notes="review scoring infrastructure failed after 1 of 3 scorer "
                  "calls; delivery stays blocked")
        self.assertTrue(infrastructure_shaped_review(scorer_failed.payload))
        row = self._row(mission.id, run.id, state="FAILED",
                        blocked_reason="overseer blocked: scorer.scorer.request_failed")
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        hint = self.service.recovery_hint(mission.id, row=row)
        self.assertEqual(hint["recommended_action"], "retry_pipeline")
        self.assertIn("Review infrastructure failed", hint["reason"])
        # A later substantive verdict on the same run is a finding: replan.
        substantive = self._blocked_review(
            run.id, outcome="reviewer_blocked",
            blockers=["criterion_unverified.1"], notes="unverified success criteria: 1")
        self.assertFalse(infrastructure_shaped_review(substantive.payload))
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.recommended_action, "replan")
        self.assertEqual(eligibility.retry_pipeline, "ineligible")

    def test_unreviewed_succeeded_candidate_still_recommends_retry_pipeline(self):
        """Two-value review tuples (no blocked fact) keep the historical
        retry_pipeline recommendation — infrastructure-shaped failures with a
        surviving candidate resume verification and review."""
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False),
            (False, False))
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_pipeline, "eligible")

    def test_review_blocked_with_auto_fix_exhausted_keeps_retry_pipeline(self):
        """Auto-fix machinery edits the candidate, so the retained candidate
        may already differ from the blocked one; resuming the pipeline is
        still the right door."""
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, True),
            (False, False, True))
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_pipeline, "eligible")

    def test_receipt_invalid_state_accepts_retry_pipeline(self):
        mission, run, row = self._fixture(
            blocked_reason=CANDIDATE_CHANGED_REASON)
        self.service._verification_receipts_valid = mock.Mock(
            return_value=False)
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")

    def test_hint_recommends_retry_delivery_only_when_shared_check_passes(self):
        mission, run, row = self._fixture()

        self.service._verification_receipts_valid = mock.Mock(
            return_value=False)
        blocked = self.service._recovery_eligibility(mission.id, row=row)
        self.assertNotEqual(blocked.recommended_action, "retry_delivery")
        self.assertEqual(blocked.retry_delivery, "ineligible")
        # The state's own prescription (resume verification/review) remains
        # a legal action even though delivery is refused.
        self.assertEqual(blocked.recommended_action, "retry_pipeline")
        self.assertEqual(blocked.retry_pipeline, "eligible")

        self.service._verification_receipts_valid = mock.Mock(
            return_value=True)
        allowed = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(allowed.recommended_action, "retry_delivery")
        self.assertEqual(allowed.retry_delivery, "eligible")

    def test_shared_check_is_consulted_for_the_exact_reviewed_head(self):
        mission, run, row = self._fixture()
        validator = mock.Mock(return_value=True)
        self.service._verification_receipts_valid = validator
        self.service._recovery_eligibility(mission.id, row=row)
        validator.assert_called_once()
        called_run, called_allocation, called_payload, called_head = (
            validator.call_args.args)
        self.assertEqual(called_run.id, run.id)
        self.assertEqual(called_allocation.worktree_path, str(self.worktree))
        self.assertEqual(called_payload.get("goal"), "test build")
        self.assertEqual(called_head, HEAD)

    def test_divergent_validators_regression_resolves_to_retry_pipeline_not_a_loop(self):
        """2026-08-04 shape: the worktree is git-intact (clean, unchanged
        head) but the durable verification receipt no longer validates.
        Before both authorities consulted one check, this combination made
        the eligibility hint recommend retry_delivery against a candidate
        the delivery validator would immediately reject again — a loop.
        Now it must resolve to retry_pipeline instead."""
        mission, run, row = self._fixture(
            blocked_reason=CANDIDATE_CHANGED_REASON)
        self.service._verification_receipts_valid = mock.Mock(
            return_value=False)
        hint = self.service.recovery_hint(mission.id)
        self.assertEqual(hint["recommended_action"], "retry_pipeline")

    def _approved_amendment_decision(
            self, mission, run, *, head_commit, stats,
            original_digest=None, base_commit=None):
        """An approved ceiling_amendment Decision bound to `run`, shaped
        exactly like `_request_ceiling_amendment`'s payload. Tests only need
        the identity fields (mission_id/run_id/original_digest/base_commit)
        and the bound candidate (head_commit/stats) to exercise the
        staleness split; the tamper-check fields are irrelevant here since
        drift and identity-mismatch never reach that check."""
        payload = {
            "kind": "ceiling_amendment", "title": "Approve size",
            "why_now": "test", "options": ["approve_amendment", "reject_amendment"],
            "default": "wait", "consequence_if_ignored": "wait",
            "stats": stats, "changed_files": list(stats.get("files", [])),
            "rationale": "test",
            "original_limits": dict(mission.payload.get("limits") or {}),
            "proposed_limits": dict(mission.payload.get("limits") or {}),
            "original_digest": (
                original_digest if original_digest is not None
                else mission_digest(dict(mission.payload))),
            "effective_digest": "stub-effective-digest",
            "effective_mission": dict(mission.payload),
            "base_commit": base_commit if base_commit is not None else BASE,
            "head_commit": head_commit,
            "mission_id": mission.id, "run_id": run.id,
        }
        decision = self.graph.put_node("Decision", payload, {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve_amendment", "approver": "brian"},
            {"creator": "brian"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return decision

    def test_repair_drift_under_ceiling_still_recommends_retry_pipeline(self):
        """An approved amendment bound to a candidate a repair replaced is
        stale, but if the repaired candidate, re-measured, is back within
        ceiling, retry_pipeline is the true legal action — same as an
        amendment that was never stale."""
        mission, run, row = self._fixture(
            limits={"max_files": 20, "max_diff_lines": 100})
        self._approved_amendment_decision(
            mission, run, head_commit=STALE_HEAD,
            stats={"files": ["old.txt"], "lines_added": 500, "lines_removed": 0})
        self.service._observe_candidate_stats = mock.Mock(
            return_value={"files": ["changed.txt"], "lines_added": 5,
                          "lines_removed": 0})
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual("retry_pipeline", eligibility.recommended_action)
        self.assertEqual("eligible", eligibility.retry_pipeline)

    def test_historical_executor_framing_failure_preserves_candidate(self):
        """Old protocol-only failures resume the successful retained
        candidate under harness-owned framing instead of deleting it."""
        mission = self._mission()
        run = self._run(mission.id)
        row = self._row(
            mission.id, run.id, state="FAILED",
            blocked_reason="run.executor_incomplete: changed candidate "
                            "omitted the required terminal "
                            "AGENTOS-COMPLETE claim")
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_run, "ineligible")
        self.assertEqual(eligibility.retry_pipeline, "eligible")

    def test_unchanged_failed_verification_requires_repair_before_retry(self):
        mission = self._mission()
        run = self._run(mission.id)
        row = self._row(mission.id, run.id, state='FAILED', blocked_reason='command_failed')
        evidence = self.graph.put_node('Evidence', {'passed': False, 'head_commit': HEAD,
            'observations': [{'argv': ['python3', '-m', 'unittest'], 'exit_code': 1,
                              'stderr_tail': 'AssertionError: expected result missing'}]}, {'creator': 'test'})
        self.graph.put_edge(run.id, evidence.id, 'produced')
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.retry_pipeline, 'ineligible')
        self.assertEqual(eligibility.rejection_code, 'retry.verification_unchanged')
        # The native retry verifies the Run's supervisor first, then its claim
        # applies this eligibility; the claim refuses before any write.
        with self.assertRaises(ServiceError):
            failed_pipeline.claim(self.service, row, (None, eligibility), automatic=False)
        self.assertEqual(self.service._mission_row(mission.id)['state'], 'FAILED')
        self.service._recovery_worktree_observer.return_value.observe_head.return_value = STALE_HEAD
        repaired = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(repaired.retry_pipeline, 'eligible')

        self.service._recovery_worktree_observer.return_value.observe_head.return_value = HEAD
        resource = self.graph.put_node('Evidence', {'passed': False, 'head_commit': HEAD,
            'observations': [{'argv': ['python3', '-m', 'unittest'], 'exit_code': 1,
                              'stderr_tail': "AssertionError: 'at capacity' not found in 'queued: disk below floor (7.0 GiB free < 10 GiB)'"}]},
            {'creator': 'test'})
        self.graph.put_edge(run.id, resource.id, 'produced')
        recovered = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(recovered.retry_pipeline, 'eligible')
        self.assertEqual(recovered.retry_run, 'ineligible')
        self.assertIn('environment_resource', recovered.reason)

    def test_latest_successful_verification_does_not_reuse_an_old_failure(self):
        mission = self._mission()
        run = self._run(mission.id)
        row = self._row(mission.id, run.id, state='FAILED', blocked_reason='review infrastructure')
        for passed in (False, True):
            evidence = self.graph.put_node('Evidence', {'passed': passed, 'head_commit': HEAD,
                'observations': [{'argv': ['python3', '-m', 'unittest'], 'exit_code': 0 if passed else 1}]},
                {'creator': 'test'})
            self.graph.put_edge(run.id, evidence.id, 'produced')
        self.assertEqual(self.service._recovery_eligibility(mission.id, row=row).retry_pipeline, 'eligible')

    def test_interrupted_executor_recommends_new_run(self):
        eligibility = recovery_eligibility(
            ("FAILED", True, False),
            (True, "succeeded", True, False, True, False,
             None, None, True, False, True),
            (False, False),
        )
        self.assertEqual(eligibility.recommended_action, "retry_run")
        self.assertEqual(eligibility.retry_run, "eligible")
        self.assertEqual(eligibility.retry_pipeline, "ineligible")

    def test_recompose_blocked_pure_policy_rows(self):
        mission = ("RECOMPOSE_BLOCKED", False, False)
        review = (True, True)
        cases = {
            "clean_at_reviewed_head": (
                (True, "succeeded", True, False, True, False,
                 HEAD, HEAD, False),
                "retry_pipeline",
                "one new prospective composition check",
            ),
            "changed_head": (
                (True, "succeeded", True, False, True, False,
                 HEAD, STALE_HEAD, False),
                "cancel",
                "superseding mission",
            ),
            "dirty": (
                (True, "succeeded", True, False, True, False,
                 HEAD, None, True),
                "cancel",
                "dirty",
            ),
            "no_run": (
                (False, None, False, False, True, False,
                 None, None, None),
                "cancel",
                "no recorded run",
            ),
            "run_not_succeeded": (
                (True, "failed", True, False, True, False,
                 HEAD, HEAD, False),
                "cancel",
                "not recorded as succeeded",
            ),
        }
        for name, (run, action, reason) in cases.items():
            with self.subTest(name=name):
                eligibility = recovery_eligibility(mission, run, review)
                self.assertEqual(eligibility.recommended_action, action)
                self.assertIn(reason, eligibility.reason)
                self.assertNotIn(
                    "No recovery action is required", eligibility.reason)

    def _delivered_pr(self, run_id, *, url=PR_URL):
        pr = self.graph.put_node(
            "PullRequest", {
                "number": 9, "url": url, "repository": "t/t",
                "head_branch": "agentos/run-1", "head_commit": HEAD,
                "is_draft": True,
            }, {"creator": "test"})
        self.graph.put_edge(run_id, pr.id, "delivered_as")
        return pr

    def _mismatch_decisions(self):
        return [node for node in self.graph.nodes_of_type("Decision", limit=100)
                if node.payload.get("kind") == "merged_head_mismatch"]

    def test_failed_mission_with_merged_pr_gets_one_supersede_door(self):
        """A FAILED mission whose recorded PR merged externally gets exactly
        one merged_head_mismatch supersede door from the recurring sweep —
        raised once, and NOT withdrawn by the same sweep's FAILED tidy-up.
        Answering settles the superseded close-out."""
        mission = self._mission()
        run = self._run(mission.id)
        self._review(run.id)
        self._delivered_pr(run.id)
        self._row(mission.id, run.id, state="FAILED",
                  blocked_reason="verification failed")
        remote = ObservedRemote({"state": "MERGED", "head_commit": HEAD,
                                 "merge_commit": "e" * 40})
        self.service.remote_factory = lambda root: remote

        # autonomy.ceremony_auto_answers (default on) would settle this door
        # on the second sweep; pin it off so this test keeps proving the
        # raise-once mechanics and the manual operator answer path. The
        # policy-on sweep is covered by CeremonyAutoAnswerTest in
        # tests/test_auto_merge.py.
        real_get_bool = policy_mod.get_bool

        def ceremony_off(key):
            if key == "autonomy.ceremony_auto_answers":
                return False
            return real_get_bool(key)

        with mock.patch("agentos.service.policy_mod.get_bool",
                        side_effect=ceremony_off):
            first = self.service.reconcile_supersession_cleanup()
            second = self.service.reconcile_supersession_cleanup()

        requested = [
            outcome for outcome in first
            if outcome.get("reason") == "merged_head_mismatch_decision_requested"
        ]
        self.assertEqual(len(requested), 1)
        self.assertFalse(any(
            str(outcome.get("reason", "")).startswith("merged_head_mismatch")
            for outcome in second))
        decisions = self._mismatch_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].payload["parked_state"], "FAILED")
        self.assertEqual(decisions[0].payload["pr_url"], PR_URL)
        # Still open after both sweeps: no withdrawal, no second card.
        self.assertEqual(
            self.graph.neighbors(
                decisions[0].id, edge_type="answers", direction="in"), [])
        self.assertEqual(
            self.service._mission_row(mission.id)["state"], "FAILED")

        settled = self.service.answer_decision(
            decision_id=decisions[0].id, choice="supersede", approver="brian")

        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["displayed_state"], "SUPERSEDED")
        self.assertEqual(settled["superseded_by"], PR_URL)
        self.assertIsNone(self.service._receipt_for(run.id, "merge"))
        answers = self.graph.neighbors(
            decisions[0].id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "supersede")
        self.assertEqual(answers[0][1].payload["superseded_by"], PR_URL)

    def test_failed_mission_without_pr_is_untouched_by_the_sweep(self):
        """No recorded PR means no settlement door and no GitHub read: the
        candidate-preserving retry recommendation and cancel door survive the
        sweep unchanged."""
        mission = self._mission()
        run = self._run(mission.id)
        self._row(mission.id, run.id, state="FAILED",
                  blocked_reason="run.executor_incomplete: changed candidate "
                                 "omitted the required terminal "
                                 "AGENTOS-COMPLETE claim")
        remote = ObservedRemote({"state": "MERGED", "head_commit": HEAD})
        self.service.remote_factory = lambda root: remote

        self.service.reconcile_supersession_cleanup()

        self.assertEqual(remote.calls, 0)
        self.assertEqual(self._mismatch_decisions(), [])
        row = self.service._mission_row(mission.id)
        self.assertEqual(row["state"], "FAILED")
        eligibility = self.service._recovery_eligibility(mission.id, row=row)
        self.assertEqual(eligibility.recommended_action, "retry_pipeline")
        self.assertEqual(eligibility.retry_pipeline, "eligible")
        shown = self.service.cancel(mission.id, reason="operator close-out")
        self.assertEqual(shown["state"], "CANCELLED")

    def test_failed_mission_with_open_pr_raises_no_door(self):
        mission = self._mission()
        run = self._run(mission.id)
        self._review(run.id)
        self._delivered_pr(run.id)
        self._row(mission.id, run.id, state="FAILED",
                  blocked_reason="verification failed")
        remote = ObservedRemote({"state": "OPEN", "head_commit": HEAD})
        self.service.remote_factory = lambda root: remote

        self.service.reconcile_supersession_cleanup()

        # One sweep pass visits an open Mission once, even when it is both
        # changed and in the full-sweep slice, so the PR is read exactly once.
        self.assertEqual(remote.calls, 1)
        self.assertEqual(self._mismatch_decisions(), [])
        self.assertEqual(
            self.service._mission_row(mission.id)["state"], "FAILED")

    def test_recompose_hint_preserves_dirty_short_circuit(self):
        mission, run, _ = self._fixture()
        self._transition(mission.id, "DRAFT_READY", "delivered")
        self._transition(mission.id, "RECOMPOSE_BLOCKED", "verification_failed", blocked="composition stayed red")
        manager = self.service._recovery_worktree_observer.return_value
        manager.is_dirty.return_value = True
        manager.observe_head.reset_mock()

        hint = self.service.recovery_hint(mission.id)

        self.assertEqual(hint["recommended_action"], "cancel")
        self.assertIn("dirty", hint["reason"])
        self.assertIn("superseding mission", hint["reason"])
        manager.observe_head.assert_not_called()

    def _recompose_fixture(self):
        mission = self._mission()
        run = self._run(mission.id)
        review = self._review(run.id)
        self._row(mission.id, run.id, state="RECOMPOSE_BLOCKED",
                  blocked_reason="composition stayed red")
        self._delivered_pr(run.id)
        self.service._verification_receipts_valid = mock.Mock(return_value=True)
        self.service._run_effects = mock.Mock()
        self.service._verify_and_review = mock.Mock()
        return mission, run, review

    def _composition_remote(self):
        remote = mock.Mock()
        # The brokered merge binds its grant to the remote's checkout (PR #1362).
        remote.repository_root = self.worktree
        remote.resolve_merge_inputs.return_value = {"base": BASE, "candidate": HEAD}
        remote.prospective_merge_gate.return_value = {
            "base": BASE, "candidate": HEAD, "disposition": "verification_failed"}
        self.service.remote_factory = mock.Mock(return_value=remote)
        self.service.merge_grants.automatic = mock.Mock(return_value=None)
        self.service._mission_prospective_gate_kwargs = mock.Mock(return_value={})
        self.service._recorded_lane = mock.Mock(return_value={"workflow_mode": "guarded"})
        self.service._closed_pull_request_short_circuit = mock.Mock(return_value=None)
        return remote

    def test_native_attempt_retains_delivery_authority_and_stops_after_red_gate(self):
        from agentos.storage.delivery_execution import GateBlocked
        service = mock.Mock()
        attempt = ManualComposition(service)
        self.assertIs(attempt.merge_grants, service.merge_grants)
        self.assertIsNone(attempt._prior_blocked_composition("run", "pr", {}))
        evidence = {"disposition": "verification_failed", "candidate": HEAD}
        with self.assertRaises(GateBlocked) as raised:
            attempt._record_prospective_merge_gate("run", "pr", evidence)
        self.assertEqual(raised.exception.result["blocker"], "composition_gate")
        service._record_prospective_merge_gate.assert_called_once_with("run", "pr", evidence)
        green = {"disposition": "green"}
        self.assertIs(attempt._record_prospective_merge_gate("run", "pr", green),
                      service._record_prospective_merge_gate.return_value)

    def test_native_retry_creates_fresh_card_and_uses_existing_fenced_executor(self):
        from contextlib import nullcontext
        from agentos.storage import delivery_execution, delivery_merge
        mission, run, _ = self._recompose_fixture()
        pr = next(node for _, node in self.graph.neighbors(
            run.id, edge_type="delivered_as", direction="out") if node.type == "PullRequest")
        # Exercise native request orchestration without a PostgreSQL service.
        # Its graph binding and lease/provider executor remain the authority.
        tx = SimpleNamespace(put_node=self.graph.put_node, put_edge=self.graph.put_edge)
        native = SimpleNamespace(
            graph=SimpleNamespace(transaction=lambda: nullcontext(tx)),
            _receipt_for=mock.Mock(return_value=None),
            _recorded_lane=mock.Mock(return_value={"workflow_mode": "guarded"}),
            _record_prospective_merge_gate=mock.Mock(),
        )
        remote = mock.Mock()
        remote.resolve_merge_inputs.return_value = {"base": BASE, "candidate": HEAD}
        remote.prospective_merge_gate.return_value = {"disposition": "verification_failed"}
        cards = []
        def resume(attempt, card, mission_id, **kwargs):
            cards.append(card.id)
            self.assertEqual(mission_id, mission.id)
            self.assertEqual(kwargs, {"approver": "owner", "wait": True})
            delivery = SimpleNamespace(mission=mission, run=run, pr=pr,
                                       record=SimpleNamespace(url=PR_URL, head_commit=HEAD))
            with self.assertRaises(delivery_execution.GateBlocked):
                delivery_merge.compose(attempt, delivery, remote, "owner")
            return True
        with mock.patch("agentos.storage.delivery_settlement.binding", return_value=(mission, run, pr)), \
             mock.patch("agentos.storage.delivery_recovery_cards.episode", return_value=(None, None, None, {"kind": "delivery_recovery"})), \
             mock.patch.object(delivery_execution, "resume", side_effect=resume):
            for _ in range(2):
                result = MissionService._retry_native_composition(native, {"run_id": run.id}, "owner")
                self.assertFalse(result["merged"])
        self.assertEqual(len(set(cards)), 2)
        self.assertEqual(remote.prospective_merge_gate.call_count, 2)

    def test_native_ceremony_resume_waits_for_the_merge_lock_and_owner_resume_does_not(self):
        # 2026-11-02: the ceremony's resume took the merge lock without waiting
        # and answered nothing while other merges held it.
        from agentos.storage import delivery_execution
        lock = mock.Mock()
        lock.acquire.return_value = False
        service = SimpleNamespace(
            CEREMONY_AUTO_ANSWER_ACTOR=MissionService.CEREMONY_AUTO_ANSWER_ACTOR,
            _canonical_repository_identity=mock.Mock(return_value="github.com/t/t"),
            _repo_merge_lock=mock.Mock(return_value=lock))
        delivery = SimpleNamespace(
            run=SimpleNamespace(id="run"), pr=SimpleNamespace(payload={}), retry_gate_id=None,
            mission=SimpleNamespace(payload={"repository": {"slug": "t/t"}}),
            allocation=SimpleNamespace(worktree_path="/tmp/worktree"))
        decision = SimpleNamespace(payload={"delivery_mode": "merge"})
        with mock.patch.object(delivery_execution, "prepare", return_value=delivery), \
                mock.patch("agentos.approval_binding.revalidate"), \
                mock.patch("agentos.approval_binding.binding_of"), \
                mock.patch("agentos.delivery_cards.recovery_action_digest"):
            for approver in (MissionService.CEREMONY_AUTO_ANSWER_ACTOR, "owner"):
                self.assertFalse(delivery_execution.resume(service, decision, "mission", approver=approver))
        self.assertEqual([call.kwargs["blocking"] for call in lock.acquire.call_args_list], [True, False])


class SummaryRowTest(NativeGraphCase):
    """One Build's summary row on the native store."""

    def test_one_summary_row_matches_its_listing_row(self):
        service = self.make_service()
        run = self.graph.put_node(
            "Run", {"allocation": {
                "run_id": "run-1", "repository_root": str(self.root),
                "base_commit": BASE, "branch_name": "agentos/run-1",
                "worktree_path": str(self.root / "worktree"), "created_at": "now",
                "status": "allocated"}, "run_dir": str(self.root / "run_dir")},
            {"creator": "test"})
        mission = self.mission("summary-row", goal="test build", payload={
            "repository": {"root": str(self.root), "slug": None},
            "verification_commands": [["true"]]})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        review = self.graph.put_node(
            "Review", {"approve": True, "head_commit": HEAD}, {"creator": "test"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        self.advance(mission.id, ("APPROVED", "approve"),
                     ("RECOVERY_REQUIRED", "launch_failed"), run_id=run.id)
        listed = next(row for row in service.list_missions(include_recovery_hint=False)
                      if row["mission_id"] == mission.id)
        self.assertEqual(service.mission_summary_row(mission.id), listed)
        self.assertIsNone(service.mission_summary_row("missing"))


class CeremonyBackgroundResumeTest(NativeGraphCase):
    """A delivery_recovery auto-answer runs its resume off the driver thread:
    the sweep returns at once, one resume per delivery episode, and a failed
    resume frees its episode for the next sweep."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.service._ceremony_condition_holds = mock.Mock(return_value=True)
        self.release = threading.Event()
        self.calls = []
        self.threads = []
        self.decision = self.graph.put_node("Decision", {
            "kind": "delivery_recovery", "options": ["resume", "defer"],
            "run_id": "run-1", "delivery_episode": f"run-1:{HEAD}"},
            {"creator": "agentos"})
        policy = mock.patch("agentos.service.policy_mod.get_bool", return_value=True)
        policy.start()
        self.addCleanup(policy.stop)

    def tearDown(self):
        self.release.set()
        self._join()

    def _join(self):
        for thread in self.threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

    def _record_start(self, work):
        """Default daemon-thread start, recording the thread so tests can join it."""
        recorded = self.threads

        class RecordingThread(threading.Thread):
            def start(self):
                recorded.append(self)
                super().start()

        with mock.patch("agentos.service.threading.Thread", RecordingThread):
            MissionService.ceremony_resume_start(work)

    def _blocked_answer(self, **kwargs):
        self.calls.append(kwargs)
        if not self.release.wait(timeout=10):
            raise AssertionError("resume was never released")
        return {"state": "MERGED"}

    def _sweep(self, answer):
        self.service.ceremony_resume_start = self._record_start
        with mock.patch.object(self.service, "answer_decision", side_effect=answer):
            self.service._run_ceremony_auto_answers()

    def test_sweep_returns_while_resume_is_blocked(self):
        self._sweep(self._blocked_answer)
        self.assertEqual(len(self.threads), 1)
        self.assertTrue(self.threads[0].daemon)
        self.assertTrue(self.threads[0].is_alive())
        self.assertFalse(self.release.is_set())
        self.release.set()
        self._join()
        self.assertEqual(self.calls, [{
            "decision_id": self.decision.id, "choice": "resume",
            "approver": "agentos-policy"}])

    def test_duplicate_sweep_starts_no_second_resume_for_the_episode(self):
        self._sweep(self._blocked_answer)
        self._sweep(self._blocked_answer)
        self.assertEqual(len(self.threads), 1)
        self.release.set()
        self._join()
        self.assertEqual(len(self.calls), 1)

    def test_failed_resume_leaves_card_open_and_frees_its_episode(self):
        def failing(**kwargs):
            self.calls.append(kwargs)
            raise ServiceError("delivery.refused", "fixture refusal")

        self._sweep(failing)
        self._join()
        self.assertEqual(self.graph.neighbors(
            self.decision.id, edge_type="answers", direction="in"), [])
        self._sweep(failing)
        self._join()
        self.assertEqual(len(self.threads), 2)
        self.assertEqual(len(self.calls), 2)


class CeremonyPipelineRecoveryTest(NativeBuildFixture):
    """A core restart during VERIFYING or REVIEWING leaves a pipeline_recovery
    card. The ceremony answers it resume, as agentos-policy, only for the
    Mission's newest card on its current episode, run and stage, once the
    run succeeded and its worktree survives; one background resume per run."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.service.registry = mock.Mock()
        self.outcome = {"status": "succeeded"}
        self.service.registry.get.return_value.outcome.side_effect = lambda: self.outcome
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.mission = self._mission()
        self.run = self._run(self.mission.id)
        self.row = self._row(self.mission.id, self.run.id, state="REVIEWING")
        self.enabled = True
        policy = mock.patch(
            "agentos.service.policy_mod.get_bool", side_effect=lambda key: self.enabled)
        policy.start()
        self.addCleanup(policy.stop)
        self.started = []
        self.service.ceremony_resume_start = self.started.append
        self.answer = mock.Mock(return_value={"state": "REVIEWING"})
        answer = mock.patch.object(self.service, "answer_decision", self.answer)
        answer.start()
        self.addCleanup(answer.stop)

    def _card(self, *, stage="REVIEWING", observed_at=1):
        decision = self.graph.put_node("Decision", {
            "kind": "pipeline_recovery", "options": ["resume", "defer", "abandon"],
            "pipeline_episode": self.service._pipeline_recovery_episode(self.row),
            "pipeline_stage": stage, "run_id": self.run.id,
            "observed_at": observed_at}, {"creator": "agentos"})
        self.graph.put_edge(decision.id, self.mission.id, "decides")
        return decision

    def _sweep(self):
        """One sweep, then run every resume it started."""
        self.service._run_ceremony_auto_answers()
        while self.started:
            self.started.pop(0)()

    def test_succeeded_run_with_worktree_resumes_once_through_the_start_seam(self):
        decision = self._card()
        self.service._run_ceremony_auto_answers()
        self.assertEqual((len(self.started), self.answer.call_count), (1, 0))
        self.started.pop()()
        self.assertEqual(self.answer.call_args_list, [mock.call(
            decision_id=decision.id, choice="resume", approver="agentos-policy")])

    def test_run_outcome_other_than_succeeded_leaves_the_card_open(self):
        self._card()
        for outcome in ({"status": "failed"}, {"status": "cancelled"}, None):
            self.outcome = outcome
            self._sweep()
        self.service.registry.get.return_value = None
        self._sweep()
        self.answer.assert_not_called()

    def test_missing_worktree_leaves_the_card_open(self):
        self._card()
        self.worktree.rmdir()
        self._sweep()
        self.answer.assert_not_called()

    def test_mission_state_other_than_card_stage_leaves_the_card_open(self):
        self._card(stage="VERIFYING")
        self._sweep()
        self.answer.assert_not_called()

    def test_newer_pipeline_card_leaves_the_older_open(self):
        # The older card alone would resume; the newer one's stage is stale.
        older = self._card(observed_at=1)
        newer = self._card(stage="VERIFYING", observed_at=2)
        self._sweep()
        self.assertLess(older.id, newer.id)
        self.answer.assert_not_called()

    def test_second_sweep_starts_no_second_resume_while_one_is_in_flight(self):
        self._card()
        self.service._run_ceremony_auto_answers()
        self.service._run_ceremony_auto_answers()
        self.assertEqual(len(self.started), 1)
        self.started.pop()()
        self.assertEqual(self.answer.call_count, 1)

    def test_policy_off_answers_no_pipeline_card(self):
        self._card()
        self.enabled = False
        self._sweep()
        self.assertEqual((self.started, self.answer.call_count), ([], 0))


class OwnerResumeQueueTest(NativeGraphCase):
    """An owner resume that loses the merge lock queues the one background
    resume of its delivery episode, waiting for the lock, instead of
    returning the unchanged Build with nothing recorded."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.started = []
        self.service.ceremony_resume_start = self.started.append
        self.service.show = mock.Mock(side_effect=lambda mission_id: {"id": mission_id})
        self.service._record_decision_memory = mock.Mock()
        self.decision = self.graph.put_node("Decision", {
            "kind": "delivery_recovery", "options": ["resume", "defer"],
            "run_id": "run-1", "delivery_episode": f"run-1:{HEAD}"},
            {"creator": "agentos"})
        self.lock_busy = True
        self.queued_failure = None
        self.calls = []
        from agentos.storage import delivery_execution
        target = mock.patch.object(delivery_execution, "resume", side_effect=self._resume)
        target.start()
        self.addCleanup(target.stop)

    def tearDown(self):
        # Unstarted work still holds its episode key; running it frees the key.
        while self.started:
            self.started.pop(0)()

    def _resume(self, service, decision, mission_id, **kwargs):
        self.calls.append(kwargs)
        if self.lock_busy and not kwargs.get("wait"):
            if kwargs.get("on_busy") is not None:
                kwargs["on_busy"]()
            return False
        if kwargs.get("wait") and self.queued_failure is not None:
            raise self.queued_failure
        return True

    def _answer(self):
        return self.service._answer_delivery_recovery(
            decision=self.decision, mission_id="mission-1", choice="resume", approver="owner")

    def _events(self, kind):
        return [node.payload for node in self.graph.iter_type("Event")
                if node.payload.get("kind") == kind]

    def test_held_lock_queues_one_waiting_resume_as_the_owner(self):
        view = self._answer()
        self.assertEqual(view, {"id": "mission-1",
                                "delivery_status": "queued: another merge is running"})
        self.assertEqual(len(self.started), 1)
        queued = self._events("delivery.resume_queued")
        self.assertEqual(len(queued), 1)
        self.assertEqual((queued[0]["decision_id"], queued[0]["delivery_episode"], queued[0]["actor"]),
                         (self.decision.id, f"run-1:{HEAD}", "owner"))
        self.service._record_decision_memory.assert_not_called()
        self.started.pop()()
        self.assertEqual(self.calls[-1], {"approver": "owner", "wait": True})
        self.service._record_decision_memory.assert_called_once_with(self.decision, "resume", "owner")

    def test_repeat_tap_while_queued_starts_and_records_nothing(self):
        self._answer()
        view = self._answer()
        self.assertEqual(view["delivery_status"], "queued: another merge is running")
        self.assertEqual(len(self.started), 1)
        self.assertEqual(len(self._events("delivery.resume_queued")), 1)

    def test_repeat_tap_while_a_ceremony_resume_is_in_flight_starts_nothing(self):
        self.service._ceremony_condition_holds = mock.Mock(return_value=True)
        with mock.patch("agentos.service.policy_mod.get_bool", return_value=True), \
                mock.patch.object(self.service, "answer_decision"):
            self.service._run_ceremony_auto_answers()
        self.assertEqual(len(self.started), 1)
        view = self._answer()
        self.assertEqual(view["delivery_status"], "queued: another merge is running")
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self._events("delivery.resume_queued"), [])

    def test_free_lock_answers_inline(self):
        self.lock_busy = False
        view = self._answer()
        self.assertNotIn("delivery_status", view)
        self.assertEqual(self.started, [])
        self.assertEqual(self._events("delivery.resume_queued"), [])
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("wait", self.calls[0])
        self.service._record_decision_memory.assert_called_once_with(self.decision, "resume", "owner")

    def test_failed_queued_resume_records_and_frees_its_episode(self):
        self._answer()
        self.queued_failure = StorageError("storage.delivery_binding_changed")
        self.started.pop()()
        self.queued_failure = None
        failed = self._events("delivery.resume_queue_failed")
        self.assertEqual([(event["reason"], event["actor"]) for event in failed],
                         [("storage.delivery_binding_changed", "owner")])
        self.assertEqual(self.graph.neighbors(
            self.decision.id, edge_type="answers", direction="in"), [])
        self._answer()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(len(self._events("delivery.resume_queued")), 2)

    def test_free_lock_while_the_episode_resume_is_in_flight_queues_nothing(self):
        from agentos import service as service_mod
        key = f"run-1:{HEAD}"
        with service_mod._CEREMONY_RESUME_LOCK:
            service_mod._CEREMONY_RESUMES_IN_FLIGHT.add(key)

        def release():
            with service_mod._CEREMONY_RESUME_LOCK:
                service_mod._CEREMONY_RESUMES_IN_FLIGHT.discard(key)
        self.addCleanup(release)
        self.lock_busy = False
        view = self._answer()
        self.assertEqual(view, {"id": "mission-1",
                                "delivery_status": "queued: another merge is running"})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.started, [])
        self.assertEqual(self._events("delivery.resume_queued"), [])
        self.service._record_decision_memory.assert_not_called()


class ResumeOnBusyTest(unittest.TestCase):
    """delivery_execution.resume reports merge-lock contention through on_busy."""

    def test_resume_calls_on_busy_once_only_on_contention(self):
        from agentos.storage import delivery_execution
        lock = mock.Mock()
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        service = SimpleNamespace(
            state_root=Path(state.name),
            CEREMONY_AUTO_ANSWER_ACTOR=MissionService.CEREMONY_AUTO_ANSWER_ACTOR,
            _canonical_repository_identity=mock.Mock(return_value="github.com/t/t"),
            _repo_merge_lock=mock.Mock(return_value=lock),
            remote_factory=mock.Mock(side_effect=RuntimeError("past the lock")),
            delivery=mock.Mock(**{"_defer_github.return_value": None}))
        delivery = SimpleNamespace(
            run=SimpleNamespace(id="run"), pr=SimpleNamespace(payload={}), retry_gate_id=None,
            mission=SimpleNamespace(payload={"repository": {"slug": "t/t"}}),
            allocation=SimpleNamespace(worktree_path="/tmp/worktree"))
        decision = SimpleNamespace(payload={"delivery_mode": "merge"})
        on_busy = mock.Mock()
        with mock.patch.object(delivery_execution, "prepare", return_value=delivery), \
                mock.patch("agentos.approval_binding.revalidate"), \
                mock.patch("agentos.approval_binding.binding_of"), \
                mock.patch("agentos.delivery_cards.recovery_action_digest"):
            lock.acquire.return_value = False
            self.assertFalse(delivery_execution.resume(
                service, decision, "mission", approver="owner", on_busy=on_busy))
            on_busy.assert_called_once_with()
            lock.acquire.return_value = True
            with self.assertRaises(RuntimeError):
                delivery_execution.resume(
                    service, decision, "mission", approver="owner", on_busy=on_busy)
        on_busy.assert_called_once_with()
        lock.release.assert_called_once_with()


ELIGIBLE =RecoveryEligibility("retry_run", "fixture observation", retry_run="eligible", retry_pipeline="eligible")
PARKED = RecoveryEligibility(None, "Parked: an owner answer is required.")
SUPERSEDED = RecoveryEligibility("cancel", "Superseded by successor mission m-2.")
RETRY_ROW = {"mission_id": "m-1", "run_id": None, "state": "FAILED", "workflow_version": 3,
             "blocked_reason": "launch failed: fixture"}


class RecordingTx:
    """Commit-transaction double recording what a retry claim would write."""

    def __init__(self):
        self.nodes, self.edges, self.commands = [], [], []

    def put_node(self, node_type, payload, provenance):
        node = SimpleNamespace(id=f"node-{len(self.nodes)}", type=node_type, payload=payload)
        self.nodes.append(node)
        return node

    def put_edge(self, *edge):
        self.edges.append(edge)

    def apply_workflow(self, command):
        self.commands.append(command)
        return SimpleNamespace(version=command.expected_version + 1)

    def produced_events(self, run_id, *, kind):
        return []

    def receipts(self):
        return [node.payload for node in self.nodes if node.type == "Receipt"]


class RetryEvidenceSettlementTest(NativeBuildFixture):
    """The commit-time evidence check tolerates an unrelated journal write but
    refuses a changed eligibility or a position that never settles."""

    def setUp(self):
        super().setUp()
        RecoveryEligibilityTest._seams(self)
    ENTRIES = {"reapprove": lambda service, row, observed: run_retry.reapprove(service, row, observed),
               "claim": lambda service, row, observed: failed_pipeline.claim(service, row, observed, automatic=False)}

    def _commit(self, entry, positions, reobserved):
        tx = RecordingTx()
        bound = (SimpleNamespace(id="m-1"), None, SimpleNamespace(id="answer-1"))
        with mock.patch.object(self.service.graph, "transaction", return_value=nullcontext(tx)), \
                mock.patch("agentos.storage.run_retry.binding", return_value=bound), \
                mock.patch("agentos.storage.failed_pipeline.binding", return_value=bound), \
                mock.patch("agentos.storage.run_retry.source_position", side_effect=positions), \
                mock.patch.object(self.service, "_recovery_eligibility", return_value=reobserved) as observe, \
                mock.patch.object(self.service, "_pipeline_candidate_matches", return_value=True):
            try:
                self.ENTRIES[entry](self.service, dict(RETRY_ROW), (5, ELIGIBLE))
            except StorageError as exc:
                return tx, observe, str(exc)
        return tx, observe, None

    def test_unrelated_write_reobserves_and_commits(self):
        for entry in self.ENTRIES:
            with self.subTest(entry=entry):
                tx, observe, error = self._commit(entry, [6, 6, 6], ELIGIBLE)
                self.assertIsNone(error)
                self.assertEqual(len(tx.commands), 1)
                self.assertEqual(tx.commands[0].detail["recovery_receipt_id"], tx.nodes[0].id)
                observe.assert_called_once_with("m-1", row=RETRY_ROW)
                [receipt] = tx.receipts()
                self.assertEqual(receipt["schema"], "agentos.restart-recovery.v1")
                self.assertEqual(receipt["evidence_check"], "reobserved")
                self.assertGreaterEqual(receipt["reobservations"], 1)
                self.assertEqual((receipt["observed_position"], receipt["committed_position"]), (5, 6))

    def test_unchanged_position_records_without_reobserving(self):
        for entry in self.ENTRIES:
            with self.subTest(entry=entry):
                tx, observe, error = self._commit(entry, [5], PARKED)
                self.assertIsNone(error)
                observe.assert_not_called()
                [receipt] = tx.receipts()
                self.assertEqual({key: receipt[key] for key in ("evidence_check", "reobservations",
                                  "observed_position", "committed_position")},
                                 {"evidence_check": "position_unchanged", "reobservations": 0,
                                  "observed_position": 5, "committed_position": 5})
                self.assertEqual(len(tx.commands), 1)

    def test_own_park_or_supersession_change_refuses_without_receipt(self):
        for entry in self.ENTRIES:
            for changed in (PARKED, SUPERSEDED):
                with self.subTest(entry=entry, changed=changed.reason):
                    tx, _, error = self._commit(entry, [6, 6, 6], changed)
                    self.assertEqual(error, "storage.run_retry_evidence_changed")
                    self.assertEqual((tx.receipts(), tx.commands), ([], []))

    def test_position_that_never_settles_refuses_after_three_reobservations(self):
        for entry in self.ENTRIES:
            with self.subTest(entry=entry):
                tx, observe, error = self._commit(entry, itertools.count(6), ELIGIBLE)
                self.assertEqual(error, "storage.run_retry_evidence_changed")
                self.assertEqual(observe.call_count, 3)
                self.assertEqual((tx.receipts(), tx.commands), ([], []))

    def test_settle_evidence_rereads_the_row_observe_judged_for_an_unpark(self):
        positions = iter([6, 7, 7])
        with mock.patch("agentos.storage.run_retry.source_position", side_effect=lambda tx: next(positions)), \
                mock.patch.object(self.service, "_recovery_eligibility", return_value=ELIGIBLE) as observe:
            evidence = run_retry.settle_evidence(None, self.service, dict(RETRY_ROW), (5, ELIGIBLE),
                                                 unpark=("decision", "answer"))
        self.assertEqual(evidence, {"evidence_check": "reobserved", "reobservations": 1,
                                    "observed_position": 5, "committed_position": 7})
        observe.assert_called_once_with("m-1", row=run_retry.eligibility_row(RETRY_ROW, True))
        self.assertEqual(observe.call_args.kwargs["row"]["blocked_reason"],
                         "launch failed: confirmed before executor entry")


if __name__ == "__main__":
    unittest.main()


class NativeResumeBranchTest(unittest.TestCase):
    """The native retry_pipeline only re-adopts a collected candidate when
    retry_run is eligible; otherwise it claims the pipeline reentry it was
    asked for (browser-proof Build 01M65KS0AQ was refused, 2026-10-30)."""

    def test_pipeline_claim_when_only_retry_pipeline_is_eligible(self):
        from agentos.storage import failed_pipeline
        pipeline_only = SimpleNamespace(retry_run="ineligible", retry_pipeline="eligible")
        with mock.patch.object(failed_pipeline, "resume_collected") as collected, \
                mock.patch.object(failed_pipeline, "claim", side_effect=RuntimeError("claimed")) as claim:
            with self.assertRaisesRegex(RuntimeError, "claimed"):
                failed_pipeline.resume(mock.Mock(), {"mission_id": "m"}, (1, pipeline_only), automatic=False)
        collected.assert_not_called()
        claim.assert_called_once()

    def test_collected_candidate_first_when_retry_run_is_eligible(self):
        from agentos.storage import failed_pipeline
        both = SimpleNamespace(retry_run="eligible", retry_pipeline="eligible")
        with mock.patch.object(failed_pipeline, "resume_collected",
                               return_value={"state": "RUNNING"}) as collected, \
                mock.patch.object(failed_pipeline, "claim") as claim:
            view = failed_pipeline.resume(mock.Mock(), {"mission_id": "m"}, (1, both), automatic=False)
        self.assertEqual(view, {"state": "RUNNING"})
        collected.assert_called_once()
        claim.assert_not_called()


PIPELINE_ONLY = RecoveryEligibility("retry_pipeline", "fixture observation", retry_run="ineligible",
                                    retry_pipeline="eligible")


class HandoffStore:
    """One project's graph and mission row in memory, standing in for the
    transaction, read snapshot and receipt queries a retry-pipeline hand-off
    uses (no database, no socket)."""

    def __init__(self, state):
        self.row = {"state": state, "version": 3, "run_id": "run-1",
                    "blocked_reason": "verification infrastructure failed"}
        self.nodes, self.edges, self.commands = {}, [], []
        self.conn = None
        self.put_node("Mission", {}, {}, node_id="m-1")
        self.put_node("Run", {}, {}, node_id="run-1")

    def put_node(self, node_type, payload, provenance, *, node_id=None):
        node = SimpleNamespace(id=node_id or f"node-{len(self.nodes)}", type=node_type,
                               payload=dict(payload), digest=f"digest-{len(self.nodes)}")
        self.nodes[node.id] = node
        return node

    def put_edge(self, src, dst, relation):
        self.edges.append((src, dst, relation))

    def require(self, node_id):
        return self.nodes[node_id]

    def transaction(self):
        return nullcontext(self)

    def produced_events(self, run_id, *, kind):
        return []

    def apply_workflow(self, command):
        if command.expected_version != self.row["version"]:
            raise StorageError("storage.workflow_version_conflict")
        self.commands.append(command)
        self.row.update(state=command.to_state, version=self.row["version"] + 1, blocked_reason=None)
        return SimpleNamespace(version=self.row["version"], mission_id=command.mission_id)

    def canonical(self, mission_id):
        return {"mission_id": mission_id, "state": self.row["state"], "workflow_version": self.row["version"],
                "run_id": self.row["run_id"], "blocked_reason": self.row["blocked_reason"], "decision_id": "d-1"}

    def current(self, tx, mission_id):
        return dict(self.row)

    def mission_row(self, tx, mission_id, run_id):
        return {**self.row, "source_position": 1}

    def related(self, tx, identity, relation, direction="out"):
        if direction == "out":
            return [self.nodes[dst] for src, dst, kind in self.edges if src == identity and kind == relation]
        return [self.nodes[src] for src, dst, kind in self.edges if dst == identity and kind == relation]

    def prior_claims(self, tx, run_id, *, mission_id=None):
        return [node for node in self.nodes.values() if node.type == "Receipt"
                and node.payload.get("effect") == "restart_recovery" and node.payload.get("run") == run_id]

    def receipts(self, effect):
        return [node for node in self.nodes.values()
                if node.type == "Receipt" and node.payload.get("effect") == effect]


class RecordedReviewStallTest(unittest.TestCase):
    """Socket-free journal predicates; the native sweep proof lives in
    test_pipeline_write_recovery on a disposable PostgreSQL project."""

    def setUp(self):
        self.start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.store = HandoffStore("REVIEWING")
        self.mission = self.store.require("m-1")
        self.mission.payload["limits"] = {"timeout_seconds": 5400}
        self.service = SimpleNamespace(
            graph=SimpleNamespace(neighbors=lambda identity, *, edge_type, direction: [
                (None, node) for node in self.store.related(None, identity, edge_type, direction)]),
            _entered_state_at=lambda *args: self.start,
            _unanswered_command_wait=MissionService._unanswered_command_wait)
        self.service._verification_events = lambda run_id: MissionService._verification_events(self.service, run_id)
        self.service._verification_idle_from = lambda *args: MissionService._verification_idle_from(self.service, *args)
        self.supervisor = self.enterContext(mock.patch(
            "agentos.storage.pipeline_choice_service._supervisor_live", return_value=False))
        self.claim = self.enterContext(mock.patch("agentos.storage.pipeline_restart.claimed_at", return_value=None))
        command = {"operation_id": "op", "command_id": "test"}
        for second, kind in enumerate(("intent", "dispatch", "result"), 10):
            self.record("Event", {"kind": "verification.command." + kind, **command}, second)
        self.candidate = self.record("Evidence", {
            "passed": True, "head_commit": HEAD, "manifest_digest": "m" * 64}, 20)
        self.record("Event", {"kind": "verification.review_started"}, 30)
        self.review = self.record("Review", {
            "approve": True, "head_commit": HEAD, "manifest_digest": "m" * 64}, 100, relation="reviewed_by")

    def record(self, node_type, payload, second, *, source="run-1", relation="produced"):
        node = self.store.put_node(node_type, payload, {})
        node.created_at = (self.start + timedelta(seconds=second)).isoformat()
        self.store.put_edge(source, node.id, relation)
        return node

    def stalled(self, second=1001):
        from agentos.storage.pipeline_restart import stalled
        return stalled(self.service, self.mission, self.store.canonical(self.mission.id),
                       self.start.timestamp() + second)

    def test_recorded_completion_caps_the_long_mission_timeout(self):
        for timeout in (60, 5400):
            self.mission.payload["limits"]["timeout_seconds"] = timeout
            for node_type in ("Evidence", "Event"):
                with self.subTest(timeout=timeout, binding=node_type):
                    self.candidate.type = node_type
                    self.candidate.payload["kind"] = "manifest.observed"
                    for second in (999, 1000):
                        self.assertIsNone(self.stalled(second))
                    self.assertEqual(self.stalled(), (901, 0, 900))

    def test_latest_progress_resume_or_review_restarts_the_quiet_clock(self):
        for kind in ("verification.security_scanned", "recovery.pipeline_resumed", "review"):
            with self.subTest(kind=kind):
                node_type, relation = ("Review", "reviewed_by") if kind == "review" else ("Event", "produced")
                node = self.record(node_type, {**self.review.payload, "kind": kind}, 500, relation=relation)
                self.assertIsNone(self.stalled())
                self.assertIsNone(self.stalled(1400))
                self.assertEqual(self.stalled(1401), (901, 0, 900))
                self.store.edges = [edge for edge in self.store.edges if edge[1] != node.id]

    def test_live_writer_or_recent_claim_protects_the_reviewed_build(self):
        from agentos.storage.pipeline_restart import advancing
        self.supervisor.return_value = True
        self.assertIsNone(self.stalled())
        self.supervisor.return_value = False
        with advancing("run-1"):
            self.assertIsNone(self.stalled())
        for age in (899, 900):
            self.claim.return_value = self.start.timestamp() + 1001 - age
            self.assertIsNone(self.stalled())
        self.claim.return_value -= 1
        self.assertEqual(self.stalled(), (901, 0, 900))

    def test_an_unanswered_waiter_retains_its_protection(self):
        command = {"operation_id": "op", "command_id": "pending"}
        intent = self.record("Event", {"kind": "verification.command.intent", **command,
                            "data": {"expected_duration_seconds": 1800}}, 200)
        self.record("Event", {"kind": "verification.command.dispatch", **command}, 201)
        self.assertIsNone(self.stalled(1200))
        self.assertIsNone(self.stalled(2301))
        self.assertEqual(self.stalled(2302), (2101, 1800, 2100))
        intent.payload["data"] = {}  # An unknown deadline also fails closed.
        self.assertIsNone(self.stalled(10000))

    def test_only_a_binding_review_of_the_current_run_and_candidate_shortens_the_wait(self):
        for changes in ({"head_commit": STALE_HEAD}, {"manifest_digest": "other"},
                        {"shadow": True}, {"checkpoint": True}):
            with self.subTest(changes=changes), mock.patch.dict(self.review.payload, changes):
                self.assertIsNone(self.stalled())
        candidate = self.record("Evidence", {"head_commit": STALE_HEAD, "manifest_digest": "new"}, 200)
        self.assertIsNone(self.stalled())
        self.store.edges.remove(("run-1", candidate.id, "produced"))
        self.store.edges.remove(("run-1", self.review.id, "reviewed_by"))
        self.store.put_edge("another-run", self.review.id, "reviewed_by")
        self.assertIsNone(self.stalled())


class PipelineHandoffTest(unittest.TestCase):
    """Both retry-pipeline routes commit the claim and the VERIFYING
    transition, then return; the worker's Driver runs the resumed pipeline on
    its own thread within driver.pipeline_concurrency and records the claim's
    result. A taken hand-off whose result never commits is never restarted."""

    def setUp(self):
        from agentos.storage.project_graph import ProjectGraph
        self.store = HandoffStore("FAILED")
        self.service = mock.Mock()
        self.service.graph = mock.Mock(spec=ProjectGraph)
        self.service.graph.transaction.side_effect = self.store.transaction
        self.service.registry = SimpleNamespace(host="host-1", epoch=7)
        self.service.state_root = Path(os.environ.get("AGENTOS_STATE_ROOT") or tempfile.gettempdir())
        self.service.startup_canaries_ready = True
        self.service._native_reconcile = SimpleNamespace(__self__=mock.Mock())
        self.service._mission_row.side_effect = self.store.canonical
        self.service._pipeline_candidate_matches.return_value = True
        self.service.show.side_effect = lambda mission_id: {
            "mission_id": mission_id, "state": self.store.row["state"], "run_id": self.store.row["run_id"]}
        self.service.retry_pipeline.side_effect = self._stages
        self.stage_threads = []
        self.release_pending = [False]
        self.locks = []
        self.observed = mock.Mock(return_value=(5, PIPELINE_ONLY))
        self.seams = self._seams()

    def _stages(self, mission_id, *, _expected_row=None):
        self.stage_threads.append(threading.current_thread())
        self.store.row.update(state="DRAFT_READY", version=self.store.row["version"] + 1)
        return {"mission_id": mission_id, "state": "DRAFT_READY"}

    def _seams(self):
        from contextlib import ExitStack, contextmanager
        store = self.store

        @contextmanager
        def lock(config, *, shared=False, **_):
            self.locks.append(shared)
            yield

        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, replacement in (
                ("agentos.deploy.deployment_transaction", lock),
                ("agentos.deploy.await_core_release", lambda *a, **k: not self.release_pending[0]),
                ("agentos.storage.run_retry.bound_service", lambda service, *a, **k: service),
                ("agentos.storage.run_retry.close_bound_service", lambda bound: None),
                ("agentos.storage.run_retry.epoch_graph", lambda service, **k: service.graph),
                ("agentos.storage.run_retry.observe", self.observed),
                ("agentos.storage.failed_pipeline.bound_service", lambda service, *a, **k: service),
                ("agentos.storage.failed_pipeline.close_bound_service", lambda bound: None),
                ("agentos.storage.failed_pipeline.epoch_graph", lambda service, **k: store),
                ("agentos.storage.failed_pipeline.binding", lambda tx, service, row: (
                    store.nodes["m-1"], store.nodes["run-1"], SimpleNamespace(id="answer-1"))),
                ("agentos.storage.failed_pipeline.settle_evidence", lambda *a, **k: {
                    "evidence_check": "position_unchanged", "reobservations": 0}),
                ("agentos.storage.failed_pipeline.ensure_not_deferred", lambda tx, row: None),
                ("agentos.storage.failed_pipeline.reading", lambda service: nullcontext(store)),
                ("agentos.storage.failed_pipeline.current", store.current),
                ("agentos.storage.failed_pipeline.prior_claims", store.prior_claims),
                ("agentos.storage.failed_pipeline.related", store.related),
                ("agentos.storage.pipeline_restart.prior_claims", store.prior_claims),
                ("agentos.storage.pipeline_restart.related", store.related),
                ("agentos.storage.pipeline_restart.require_epoch", lambda conn, service: None),
                ("agentos.storage.pipeline_restart.mission_row", store.mission_row)):
            stack.enter_context(mock.patch(target, replacement))
        return stack

    def _agent_route(self):
        from agentos import server
        ctx = SimpleNamespace(body={}, actor="owner", principal=None)
        match = re.fullmatch(r"/missions/([^/]+)/(retry-pipeline)", "/missions/m-1/retry-pipeline")
        with mock.patch.object(server, "_wake_brain"):
            server._post_agent_mission_command(SimpleNamespace(_post_ctx=ctx), self.service, None, match)
        return ctx.result

    def _browser_route(self):
        from agentos import server
        browser = SimpleNamespace(path="/api/v1/missions/m-1/retry-pipeline", _send_json=mock.Mock())
        with mock.patch.object(server, "_wake_brain"):
            server._post_browser_mission_retry_pipeline(browser, self.service, None, None)
        return browser._send_json.call_args.args[0]

    def _tick(self, driver, views=None, *, limit=1):
        with mock.patch("agentos.policy.get_int", return_value=limit):
            left = driver._advance_concurrently(views or [{"mission_id": "m-1", "state": "VERIFYING"}])
        for thread in list(driver._advancing.values()):
            thread.join(timeout=10)
        return left

    def _handed_off(self):
        view = self._agent_route()
        self.assertEqual((self.store.row["state"], view["claim_id"]), ("VERIFYING", self.store.receipts(
            "restart_recovery")[0].id))
        return view

    def test_both_routes_record_the_claim_and_return_without_running_stages(self):
        from agentos.storage import failed_pipeline
        for name, route in (("agent", self._agent_route), ("browser", self._browser_route)):
            for state in ("FAILED", "RECOVERY_REQUIRED"):
                with self.subTest(route=name, state=state):
                    self.store.__init__(state)
                    self.service.retry_pipeline.reset_mock()
                    self.locks.clear()
                    view = route()
                    [claim] = self.store.receipts("restart_recovery")
                    [handoff] = self.store.receipts(failed_pipeline.HANDOFF)
                    self.assertEqual((claim.payload["action"], claim.payload["automatic"]), ("retry_pipeline", False))
                    [command] = self.store.commands
                    self.assertEqual((command.to_state, command.trigger, command.detail["prior_state"]),
                                     ("VERIFYING", "retry_pipeline", state))
                    self.assertEqual(command.detail["recovery_receipt_id"], claim.id)
                    self.assertIn((handoff.id, claim.id, "receipt_of"), self.store.edges)
                    self.assertEqual(handoff.payload["workflow_version"], self.store.row["version"])
                    self.assertEqual(view, {"mission_id": "m-1", "state": "VERIFYING", "run_id": "run-1",
                                            "claim_id": claim.id})
                    # No verification or review ran in the request; the claim
                    # still took the shared deploy lock, as before.
                    self.service.retry_pipeline.assert_not_called()
                    self.service._verify_and_review.assert_not_called()
                    self.assertEqual(self.locks, [True])
                    self.assertEqual(self.store.receipts(failed_pipeline.TAKEN), [])

    def test_other_states_and_native_less_graphs_keep_service_retry_pipeline(self):
        from agentos.storage import failed_pipeline
        self.store.row["state"] = "VERIFYING"
        self.service.retry_pipeline.side_effect = None
        self.service.retry_pipeline.return_value = {"state": "VERIFYING"}
        self.assertEqual(failed_pipeline.route(self.service, "m-1"), {"state": "VERIFYING"})
        self.store.row["state"] = "FAILED"
        self.service.graph = self.graph_stub = mock.Mock()
        self.assertEqual(failed_pipeline.route(self.service, "m-1"), {"state": "VERIFYING"})
        self.assertEqual(self.service.retry_pipeline.call_count, 2)
        self.assertIsNone(failed_pipeline.pending_handoff(self.service, "m-1"))
        self.assertEqual(self.store.commands, [])

    def test_driver_runs_the_handoff_on_its_own_thread_once_and_records_the_result(self):
        from agentos import server
        from agentos.storage import failed_pipeline, pipeline_restart
        self._handed_off()
        claim_version = self.store.row["version"]
        driver = server.Driver(self.service, interval=60)
        left = self._tick(driver)
        self.assertEqual(left, [{"mission_id": "m-1", "state": "VERIFYING"}])
        self.service.retry_pipeline.assert_called_once_with("m-1", _expected_row={
            "mission_id": "m-1", "state": "VERIFYING", "workflow_version": claim_version, "run_id": "run-1"})
        [thread] = self.stage_threads
        self.assertIsNot(thread, threading.current_thread())
        self.assertTrue(thread.name.startswith("advance-"))
        [claim] = self.store.receipts("restart_recovery")
        [taken] = self.store.receipts(failed_pipeline.TAKEN)
        [result] = self.store.receipts("restart_recovery_result")
        self.assertEqual((result.payload["claim_id"], result.payload["state"]), (claim.id, "DRAFT_READY"))
        self.assertIn((result.id, claim.id, "receipt_of"), self.store.edges)
        self.assertEqual(taken.payload["claim_id"], claim.id)
        pipeline_restart.require_settled(self.store, "run-1")
        # The row left VERIFYING: a later tick has nothing to start.
        self.store.row["state"] = "VERIFYING"
        self._tick(driver)
        self.assertEqual(self.service.retry_pipeline.call_count, 1)

    def test_pending_core_release_leaves_the_handoff_untaken_until_a_later_tick(self):
        from agentos import server
        from agentos.storage import failed_pipeline
        self._handed_off()
        driver = server.Driver(self.service, interval=60)
        self.release_pending[0] = True
        with mock.patch.object(server.traceback, "print_exc") as printed:
            self._tick(driver)
        printed.assert_not_called()
        self.service.retry_pipeline.assert_not_called()
        self.assertEqual(self.store.receipts(failed_pipeline.TAKEN), [])
        self.assertIsNotNone(failed_pipeline.pending_handoff(self.service, "m-1"))
        self.release_pending[0] = False
        self._tick(driver)
        self.service.retry_pipeline.assert_called_once()
        self.assertEqual(len(self.store.receipts("restart_recovery_result")), 1)
        self.assertEqual(self.locks, [True, True, True])

    def test_taken_handoff_without_a_result_is_never_restarted_and_retry_still_refuses(self):
        from agentos import server
        from agentos.storage import failed_pipeline, pipeline_restart
        self._handed_off()
        handoff = failed_pipeline.pending_handoff(self.service, "m-1")
        self.service.retry_pipeline.side_effect = RuntimeError("worker lost mid-verification")
        driver = server.Driver(self.service, interval=60)
        with mock.patch.object(server.traceback, "print_exc"):
            self._tick(driver)
            self._tick(driver)
        self.service.retry_pipeline.assert_called_once()
        self.service.recover_failed_advance.assert_not_called()
        self.assertEqual(len(self.store.receipts(failed_pipeline.TAKEN)), 1)
        self.assertEqual(self.store.receipts("restart_recovery_result"), [])
        self.assertIsNone(failed_pipeline.pending_handoff(self.service, "m-1"))
        # A second taker is refused by the existing marker and writes none.
        self.assertIsNone(failed_pipeline.take_handoff(self.service, handoff))
        self.assertEqual(len(self.store.receipts(failed_pipeline.TAKEN)), 1)
        with self.assertRaises(StorageError) as raised:
            pipeline_restart.require_settled(self.store, "run-1")
        self.assertEqual(str(raised.exception), "storage.pipeline_restart_outcome_unknown")
        # A later retry-pipeline on the run binds through require_settled
        # (run_retry.binding) and still refuses as unknown.
        self.store.row.update(state="FAILED", blocked_reason="verification infrastructure failed")
        self.observed.side_effect = lambda service, row, **_: pipeline_restart.require_settled(
            self.store, row["run_id"], mission_id=row["mission_id"])
        with self.assertRaises(StorageError) as raised:
            self._agent_route()
        self.assertEqual(str(raised.exception), "storage.pipeline_restart_outcome_unknown")
        self.assertEqual(len(self.store.receipts("restart_recovery")), 1)

    def _stall_parked(self, *, age=4000):
        """A handed-off retry the stall sweep parked before any worker took it."""
        import datetime
        from agentos.storage import pipeline_restart
        self._handed_off()
        [claim] = self.store.receipts("restart_recovery")
        claim.created_at = "2026-11-10T11:20:00Z"
        self.store.row.update(state="RECOVERY_REQUIRED", version=self.store.row["version"] + 1,
                              blocked_reason=pipeline_restart.STALLED + " for 9336 seconds")
        self.now = datetime.datetime(2026, 11, 10, 11, 20, tzinfo=datetime.timezone.utc).timestamp() + age
        return claim

    def _settle(self, *, live=False):
        from agentos.storage import pipeline_restart
        with mock.patch("agentos.storage.pipeline_restart.parked_row", self.store.current), \
                mock.patch("agentos.storage.pipeline_choice_service._supervisor_live", return_value=live):
            return pipeline_restart.settle_stalled(self.service, "m-1", "run-1", quiet_seconds=3900, now=self.now)

    def test_stall_sweep_settles_the_claim_of_a_dead_attempt_and_retry_binds_again(self):
        from agentos.storage import pipeline_restart
        claim = self._stall_parked()
        self.assertEqual(pipeline_restart.claimed_at(self.service, "run-1"), self.now - 4000)
        self.assertEqual(self._settle(), [claim.id])
        [result] = self.store.receipts("restart_recovery_result")
        self.assertEqual(result.payload, {
            "effect": "restart_recovery_result", "claim_id": claim.id, "mission": "m-1", "run": "run-1",
            "state": "RECOVERY_REQUIRED", "workflow_version": self.store.row["version"], "epoch": 7,
            "settled_by": "stalled_verification"})
        self.assertIn((result.id, claim.id, "receipt_of"), self.store.edges)
        pipeline_restart.require_settled(self.store, "run-1")
        self.assertIsNone(pipeline_restart.claimed_at(self.service, "run-1"))
        # A second pass writes nothing more, and the Build can be retried again.
        self.assertEqual(self._settle(), [])
        self.assertEqual(len(self.store.receipts("restart_recovery_result")), 1)
        self._agent_route()
        self.assertEqual(self.store.row["state"], "VERIFYING")
        self.assertEqual(len(self.store.receipts("restart_recovery")), 2)

    def test_stall_sweep_settles_the_claim_of_a_build_parked_for_another_reason(self):
        # 2026-11-10: a retried Build lost its check Machine, parked on that, and refused every later retry.
        from agentos.storage import pipeline_restart
        claim = self._stall_parked()
        self.store.row.update(blocked_reason="verification.check_cell_unavailable: check_cell.machine_lost")
        self.assertEqual(self._settle(), [claim.id])
        pipeline_restart.require_settled(self.store, "run-1")

    def test_stall_sweep_leaves_a_claim_unknown_without_proof_the_attempt_is_dead(self):
        from agentos.storage import pipeline_restart
        graph = self.service.graph
        for name, change in (
                ("live supervisor", lambda claim: None),
                ("claim inside the quiet period", lambda claim: setattr(self, "now", self.now - 200)),
                ("claim with no readable time", lambda claim: setattr(claim, "created_at", "soon")),
                ("another host", lambda claim: claim.payload.update(host="host-2")),
                ("another epoch", lambda claim: claim.payload.update(epoch=6)),
                ("another mission", lambda claim: claim.payload.update(mission="m-2")),
                ("version not advanced", lambda claim: claim.payload.update(
                    workflow_version=self.store.row["version"])),
                ("version unreadable", lambda claim: claim.payload.update(workflow_version="4")),
                ("not parked", lambda claim: self.store.row.update(state="VERIFYING", blocked_reason=None)),
                ("failed, not parked", lambda claim: self.store.row.update(state="FAILED")),
                ("another run", lambda claim: self.store.row.update(run_id="run-2"))):
            with self.subTest(name):
                self.store.__init__("FAILED")
                self.service.graph = graph
                change(self._stall_parked())
                self.assertEqual(self._settle(live=name == "live supervisor"), [])
                self.assertEqual(self.store.receipts("restart_recovery_result"), [])
                with self.assertRaises(StorageError) as raised:
                    pipeline_restart.require_settled(self.store, "run-1")
                self.assertEqual(str(raised.exception), "storage.pipeline_restart_outcome_unknown")

    def test_a_fenced_worker_settles_nothing(self):
        self._stall_parked()
        with mock.patch("agentos.storage.pipeline_restart.require_epoch",
                        side_effect=StorageError("storage.startup_worker_fenced")):
            with self.assertRaises(StorageError):
                self._settle()
        self.assertEqual(self.store.receipts("restart_recovery_result"), [])

    def test_raising_advance_poll_keeps_main_recovery_handling(self):
        from agentos import server
        driver = server.Driver(self.service, interval=60)
        for error in (RuntimeError("advance failed"), ServiceError("advance.failed")):
            with self.subTest(error=type(error).__name__):
                self.service.recover_failed_advance.reset_mock()
                self.service.poll.side_effect = error
                thread = driver._start_advance("m-1")
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.service.recover_failed_advance.assert_called_once_with("m-1", "run-1", error)

    def test_a_timed_out_recovery_write_is_retried(self):
        # 2026-11-14: the recovery write hit a statement timeout and the Build
        # sat VERIFYING for 95 minutes until the stall sweep found it.
        from agentos import server
        from agentos.storage import pipeline_choice_service as retry_module
        driver = server.Driver(self.service, interval=60)
        canceled = type("QueryCanceled", (Exception,), {"sqlstate": "57014"})
        error = RuntimeError("advance failed")
        self.service.poll.side_effect = error
        for outcomes, calls in (([canceled("timeout"), None], 2), ([RuntimeError("other")], 1)):
            with self.subTest(calls=calls):
                self.service.recover_failed_advance.reset_mock()
                self.service.recover_failed_advance.side_effect = outcomes
                with mock.patch.object(retry_module, "_sleep") as slept:
                    thread = driver._start_advance("m-1")
                    thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(self.service.recover_failed_advance.call_count, calls)
                self.assertEqual(slept.call_count, calls - 1)
        self.service.recover_failed_advance.side_effect = None

    def test_a_failed_advance_and_a_failed_recovery_are_spooled_as_incidents(self):
        # 2026-11-14: three Driver advances failed on statement timeouts and
        # were only printed; each failure now leaves a database-free incident.
        from agentos import incidents, server
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.service.state_root = Path(root.name)
        driver = server.Driver(self.service, interval=60)
        self.service.poll.side_effect = RuntimeError("advance failed")
        self.service.recover_failed_advance.side_effect = [None, ValueError("recovery failed")]
        for _ in range(2):
            thread = driver._start_advance("m-1")
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        rows = {row["component"]: row for row in incidents.ledger(self.service.state_root)}
        self.assertEqual(set(rows), {"driver_advance", "driver_advance_recovery"})
        self.assertEqual((rows["driver_advance"]["cause"], rows["driver_advance"]["count"]), ("RuntimeError", 2))
        self.assertEqual((rows["driver_advance_recovery"]["cause"], rows["driver_advance_recovery"]["count"]),
                         ("ValueError", 1))
        self.assertEqual(rows["driver_advance_recovery"]["last_mission_id"], "m-1")
        self.service.recover_failed_advance.side_effect = None

    def test_handoffs_and_concurrent_advances_stay_within_pipeline_concurrency(self):
        from agentos import server
        from agentos.storage import failed_pipeline
        release, active, peak, guard = threading.Event(), [0], [0], threading.Lock()
        pending = {"m-1", "m-2"}
        started = []

        def occupy(name):
            with guard:
                started.append(name)
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            release.wait(10)
            with guard:
                active[0] -= 1

        def run_handoff(service, mission_id):
            occupy(mission_id)
            pending.discard(mission_id)

        self.service.poll.side_effect = lambda *, mission_id: occupy(mission_id)
        views = [{"mission_id": "m-1", "state": "VERIFYING"}, {"mission_id": "m-2", "state": "VERIFYING"},
                 {"mission_id": "m-3", "state": "RUNNING"}]
        with mock.patch.object(failed_pipeline, "pending_handoff",
                               side_effect=lambda service, mission_id: mission_id in pending or None), \
                mock.patch.object(failed_pipeline, "run_handoff", side_effect=run_handoff):
            for limit in (1, 2):
                with self.subTest(limit=limit):
                    pending.update({"m-1", "m-2"})
                    release.clear()
                    started.clear()
                    peak[0] = 0
                    driver = server.Driver(self.service, interval=60)
                    with mock.patch("agentos.policy.get_int", return_value=limit):
                        if limit == 2:
                            # A concurrent advance already holds one slot.
                            driver._advance_concurrently([views[2]])
                        for _ in range(3):
                            left = driver._advance_concurrently(views)
                            # At the default cap, the inline loop must also
                            # leave RUNNING polls until the hand-off ends.
                            self.assertNotIn(views[2], left)
                        live = dict(driver._advancing)
                        self.assertEqual(len(live), limit)
                        self.assertLessEqual(len(set(started)), limit)
                        self.assertEqual(len(started), len(set(started)))
                        release.set()
                        for thread in live.values():
                            thread.join(timeout=10)
                        driver._advance_concurrently(views)
                        for thread in list(driver._advancing.values()):
                            thread.join(timeout=10)
                    self.assertLessEqual(peak[0], limit)
                    self.assertEqual(sorted(name for name in started if name != "m-3"), ["m-1", "m-2"])
