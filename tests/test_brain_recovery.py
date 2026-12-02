"""Hermetic contract tests for the operator-proven recovery diagnosis tree.

Covers agentos/brain_recovery.py directly (every diagnosis branch,
precedence where signals overlap, evidence recording/reconstruction, exact
blocker preservation, safe run-directory reads, one-attempt exhaustion, and
fail-closed unknown evidence) and its integration into Operator Brain
(sense/prompt surfacing, mechanical retry dispatch and model-led semantic recovery,
authorization at every autonomy tier, and cancellation never being the
classifier's default recovery).
"""

import json
import tempfile
import unittest
from itertools import islice
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import brain_recovery
from agentos.ids import content_digest
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support_brain import Service, ScriptedTransport, proposal

ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# -- fixture builders --------------------------------------------------------

def _mission_node(graph, *, verification_commands=None, repo_root=ROOT, idea_id=None):
    payload = {
        "goal": "test build",
        "repository": {"root": str(repo_root), "slug": None},
        "verification_commands": verification_commands or [["true"]],
        **({"idea_id": idea_id} if idea_id else {}),
    }
    return graph.put_node("Mission", payload, {"creator": "test"})


def _run_node(graph, mission_id, *, run_dir=""):
    run = graph.put_node("Run", {
        "allocation": {"run_id": "run-1"}, "run_dir": run_dir,
        "execution_host": "local",
    }, {"creator": "test", "mission": mission_id})
    graph.put_edge(mission_id, run.id, "executed_as")
    return run


def _review_node(
    graph, run_id, *, approve, blockers=(), drift_reasons=(),
    head_commit="deadbeef", notes="", checkpoint=False, shadow=False,
    analysis="", findings=(), outcome=None,
):
    review = graph.put_node("Review", {
        "approve": approve, "blockers": list(blockers),
        "drift_reasons": list(drift_reasons), "head_commit": head_commit,
        "notes": notes, "reviewer_engine": "codex",
        "analysis": analysis, "findings": list(findings),
        "outcome": outcome,
        "checkpoint": checkpoint, "shadow": shadow,
    }, {"creator": "test"})
    graph.put_edge(run_id, review.id, "reviewed_by")
    return review


def _receipt_node(graph, run_id, *, attempt, command, exit_code, base, disposition):
    return graph.put_node("Receipt", {
        "effect": "prospective_merge_gate", "run": run_id, "attempt": attempt,
        "verification_command": command, "verification_exit_code": exit_code,
        "base": base, "disposition": disposition,
    }, {"creator": "test"})


def _detail(
    mission_id, *, state, blocked_reason="", mission_payload=None,
    conversation_id=None, run_id=None, review=None, evidence=None,
):
    return {
        "mission_id": mission_id, "state": state,
        "blocked_reason": blocked_reason,
        "mission": mission_payload or {"verification_commands": [["true"]]},
        "conversation_id": conversation_id, "run_id": run_id,
        "review": review, "evidence": evidence,
    }


class RecoveryService(Service):
    """Extends test_brain's Service double with the read projections
    brain_recovery consumes (show/recovery_hint/state_root/cancel)."""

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

    def cancel(self, mission_id):
        self.calls.append(("cancel", mission_id))
        return {"state": "CANCELLED"}


class BrainRecoveryDiagnosisTest(NativeGraphCase):
    """Direct, hermetic coverage of diagnose_mission's precedence tree."""

    def setUp(self):
        super().setUp()
        self.service = RecoveryService(self.graph, {}, state_root=self.root)

    def _diagnose(self, mission_id, *, repo_root=None):
        return brain_recovery.diagnose_mission(
            self.service, self.graph, mission_id,
            repo_root=repo_root or str(self.root))

    def test_non_stuck_state_returns_no_diagnosis(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(mission.id, state="RUNNING")
        self.assertIsNone(self._diagnose(mission.id))

    def test_invalid_launch_approval_is_observation_only_and_valid_approval_is_ignored(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(mission.id, state="APPROVED")
        self.assertIsNone(self._diagnose(mission.id))
        self.service._hints[mission.id] = {"recommended_action": None,
            "recovery_code": "approval.policy_moved", "reason": "Submit unchanged spec for new approval."}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "launch_approval_invalid")
        self.assertEqual(diagnosis.evidence["recovery_code"], "approval.policy_moved")
        self.assertIsNone(diagnosis.proposed_action)
        self.assertIsNone(brain_recovery.automatic_proposal(brain_recovery.diagnosis_view(diagnosis)))

    def test_invalid_verification_receipt_proposes_retry_pipeline(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOVERY_REQUIRED",
            blocked_reason=(
                "changed artifacts differ from the reviewed candidate "
                "(verification.receipt_invalid); a new verification and "
                "review cycle is required"),
            run_id=run.id, review={"approve": True, "head_commit": "head1"},
            evidence={"head_commit": "head1", "passed": True})
        self.service._hints[mission.id] = {
            "recommended_action": "retry_pipeline", "reason": "candidate retained"}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "invalid_verification_receipt")
        self.assertEqual(diagnosis.disposition, "retry_pipeline")
        self.assertEqual(diagnosis.proposed_action["action"], "retry_pipeline")
        self.assertEqual(
            diagnosis.proposed_action["target"], {"mission_id": mission.id})
        self.assertIn("receipt_invalid", diagnosis.evidence["blocked_reason"])
        self.assertEqual(diagnosis.evidence["reviewed_head_commit"], "head1")
        self.assertEqual(diagnosis.evidence["candidate_head_commit"], "head1")
        self.assertEqual(diagnosis.evidence["run_id"], run.id)

    def test_a_verification_environment_failure_retries_the_retained_candidate(self):
        """2026-10-30: these escalated as "unknown" though the hint said retry."""
        from agentos.brain_recovery import automatic_proposal, diagnosis_view
        for blocked in ("verification.check_cell_unavailable: fly_exec.start_timeout",
                        "environment_resource", "containment_unavailable"):
            with self.subTest(blocked):
                mission = _mission_node(self.graph)
                run = _run_node(self.graph, mission.id)
                self.service._details[mission.id] = _detail(
                    mission.id, state="RECOVERY_REQUIRED", blocked_reason=blocked, run_id=run.id)
                self.service._hints[mission.id] = {
                    "recommended_action": "retry_pipeline", "reason": "candidate retained"}
                diagnosis = self._diagnose(mission.id)
                self.assertEqual(diagnosis.failure_class, "verification_environment")
                self.assertEqual(automatic_proposal(diagnosis_view(diagnosis))["action"], "retry_pipeline")
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOVERY_REQUIRED", blocked_reason="command_failed: AssertionError")
        self.service._hints[mission.id] = {"recommended_action": "retry_pipeline", "reason": "x"}
        self.assertNotEqual(self._diagnose(mission.id).failure_class, "verification_environment")

    def test_receipt_marker_without_matching_hint_falls_through(self):
        """The receipt-invalid text alone is not sufficient -- the mechanical
        eligibility hint must also agree, or a different branch (or
        escalation) applies instead of a guessed retry_pipeline."""
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOVERY_REQUIRED",
            blocked_reason="... verification.receipt_invalid ...")
        self.service._hints[mission.id] = {
            "recommended_action": "retry_run", "reason": "infra shaped"}
        diagnosis = self._diagnose(mission.id)
        self.assertNotEqual(diagnosis.failure_class, "invalid_verification_receipt")
        self.assertEqual(diagnosis.failure_class, "infrastructure_death")

    def test_infrastructure_death_proposes_retry_run_and_reads_run_outcome(self):
        mission = _mission_node(self.graph)
        run_dir = self.root / "runs" / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "outcome").write_text(json.dumps({
            "status": "provider_failed", "reasons": ["adapter.exit_nonzero"]}))
        run = _run_node(self.graph, mission.id, run_dir=str(run_dir))
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED",
            blocked_reason="run.provider_failed: adapter exited nonzero",
            run_id=run.id)
        self.service._hints[mission.id] = {
            "recommended_action": "retry_run", "reason": "infra shaped"}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "infrastructure_death")
        self.assertEqual(diagnosis.disposition, "retry_run")
        self.assertEqual(diagnosis.proposed_action["action"], "retry_run")
        self.assertEqual(
            diagnosis.proposed_action["target"], {"mission_id": mission.id})
        self.assertEqual(
            diagnosis.evidence["run_outcome"]["status"], "provider_failed")

    def test_a_dead_check_operation_proposes_a_fresh_run(self):
        # 2026-11-04: the Brain's only retry replayed the dead check operation.
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id, run_dir=str(self.root / "runs" / "missing"))
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOVERY_REQUIRED", run_id=run.id,
            blocked_reason="verification.check_cell_unavailable: check_cell.command_not_launched: x")
        self.service._hints[mission.id] = {"recommended_action": "retry_run", "reason": "fresh run"}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual((diagnosis.failure_class, diagnosis.disposition),
                         ("dead_check_operation", "retry_run"))
        self.assertEqual(diagnosis.proposed_action["rationale"], "fresh run")

    def test_infrastructure_death_tolerates_missing_run_outcome_file(self):
        mission = _mission_node(self.graph)
        run = _run_node(
            self.graph, mission.id, run_dir=str(self.root / "runs" / "missing"))
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id)
        self.service._hints[mission.id] = {
            "recommended_action": "retry_run", "reason": "infra shaped"}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "infrastructure_death")
        self.assertIsNone(diagnosis.evidence["run_outcome"])

    def _review_infrastructure(self, *, action="retry_pipeline", **review_fields):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        review = _review_node(self.graph, run.id, approve=False, **{
            "outcome": "transport_unavailable",
            "blockers": ["overseer.review_failed:all_reviewers_failed"], **review_fields})
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id, conversation_id="conv-1")
        self.service._hints[mission.id] = {"recommended_action": action, "reason": "candidate retained"}
        return mission, run, review

    def test_review_infrastructure_uses_retained_pipeline_and_exact_review_evidence(self):
        mission, run, review = self._review_infrastructure()
        diagnosis = self._diagnose(mission.id)
        self.assertEqual((diagnosis.failure_class, diagnosis.disposition),
                         ("review_infrastructure", "retry_pipeline"))
        self.assertEqual(brain_recovery.automatic_proposal(brain_recovery.diagnosis_view(diagnosis))
                         ["target"], {"mission_id": mission.id})
        self.assertEqual(diagnosis.evidence["review_id"], review.id)
        self.assertEqual(diagnosis.evidence["review_digest"], review.digest)
        self.assertEqual(diagnosis.evidence["run_id"], run.id)

    def test_review_infrastructure_requires_eligibility_hint(self):
        mission, _, _ = self._review_infrastructure(action=None)
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "overseer_rejection")
        self.assertIsNone(brain_recovery.automatic_proposal(brain_recovery.diagnosis_view(diagnosis)))

    def test_review_infrastructure_with_semantic_or_unknown_evidence_does_not_auto_retry(self):
        for fields in ({"findings": ["Incorrect result"]}, {"drift_reasons": ["Scope changed"]},
                       {"blockers": ["overseer.review_failed:all_reviewers_failed", "criterion:1"]},
                       {"blockers": ["unknown.failure"]}, {"blockers": []}):
            with self.subTest(fields=fields):
                mission, _, _ = self._review_infrastructure(**fields)
                diagnosis = self._diagnose(mission.id)
                self.assertEqual(diagnosis.failure_class, "overseer_rejection")
                self.assertIsNone(brain_recovery.automatic_proposal(brain_recovery.diagnosis_view(diagnosis)))

    def test_review_infrastructure_cannot_mask_an_earlier_binding_rejection(self):
        mission, run, _ = self._review_infrastructure()
        _review_node(self.graph, run.id, approve=False, blockers=["criterion:1"])
        _review_node(self.graph, run.id, approve=False, outcome="transport_unavailable",
                     blockers=["overseer.review_failed:all_reviewers_failed"])
        self.assertEqual(self._diagnose(mission.id).failure_class, "overseer_rejection")

    def test_review_infrastructure_cannot_mask_an_unknown_binding_review(self):
        mission, run, _ = self._review_infrastructure()
        _review_node(self.graph, run.id, approve=None, outcome="transport_unavailable",
                     blockers=["overseer.review_failed:all_reviewers_failed"])
        diagnosis = self._diagnose(mission.id)
        self.assertNotEqual(diagnosis.failure_class, "review_infrastructure")
        self.assertIsNone(brain_recovery.automatic_proposal(brain_recovery.diagnosis_view(diagnosis)))

    def test_review_infrastructure_retry_consumes_existing_one_attempt_budget(self):
        mission, _, _ = self._review_infrastructure()
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization", "recovery_mission_id": mission.id,
            "recovery_disposition": "retry_pipeline"}, {"creator": "operator-brain"})
        self.graph.put_node("Event", {"kind": "operator_brain.action",
            "authorization_id": decision.id, "status": "success"}, {"creator": "operator-brain"})
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertIsNone(diagnosis.proposed_action)
        self.assertTrue(diagnosis.evidence["budget_exhausted"])

    def test_overseer_rejection_light_weight_preserves_blockers_verbatim(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        blocker = "docs/README.md:12: fix the doc claim wording"
        _review_node(self.graph, run.id, approve=False, blockers=[blocker])
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="overseer blocked: typo",
            run_id=run.id, conversation_id="conv-1")
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "overseer_rejection")
        self.assertEqual(diagnosis.disposition, "revised_reply")
        self.assertEqual(diagnosis.remediation_weight, "light")
        self.assertIn(blocker, diagnosis.blockers)
        self.assertIsNone(diagnosis.proposed_action)
        self.assertEqual(diagnosis.evidence["conversation_id"], "conv-1")
        self.assertIn(blocker, diagnosis.evidence["blockers"])

    def test_overseer_rejection_heavy_weight_for_behavioral_blocker(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        blocker = "agentos/foo.py:120: incorrect state transition on retry"
        _review_node(self.graph, run.id, approve=False, blockers=[blocker])
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id, conversation_id="conv-2")
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.remediation_weight, "heavy")
        self.assertIn(blocker, diagnosis.evidence["blockers"])
        self.assertIsNone(diagnosis.proposed_action)

    def test_rejected_review_retains_binding_and_actual_corrective_evidence(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        analysis = "Stored-result acceptance must read the authoritative epoch."
        findings = ["Native publication.scope contains UUIDs rejected by JSON serialization.",
                    "Native refusal cases replace the binding guard with unconditional success."]
        review = _review_node(self.graph, run.id, approve=False,
            blockers=["criterion_unverified.2", "criterion_unverified.10"],
            analysis=analysis, findings=findings)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id, conversation_id="conv")
        diagnosis = self._diagnose(mission.id)
        evidence = diagnosis.evidence
        self.assertEqual((evidence["review_id"], evidence["review_digest"],
                          evidence["run_id"], evidence["head_commit"]),
                         (review.id, review.digest, run.id, "deadbeef"))
        self.assertEqual(evidence["analysis"], analysis)
        self.assertEqual(evidence["findings"], findings)
        self.assertFalse(evidence["analysis_truncated"] or evidence["findings_truncated"])
        self.assertEqual(evidence["review_evidence_sense"], {
            "sense": "node_detail", "args": {"node_id": review.id}})
        self.assertIsNone(brain_recovery.automatic_proposal(
            brain_recovery.diagnosis_view(diagnosis)))

    def test_review_excerpt_omissions_are_explicit_and_digest_tracks_full_review(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id, conversation_id="conv")
        _review_node(self.graph, run.id, approve=False,
                     analysis="x" * 17000, findings=["y" * 1100] * 25)
        first = self._diagnose(mission.id)
        evidence = first.evidence
        self.assertTrue(evidence["analysis_truncated"] and evidence["findings_truncated"])
        self.assertEqual(len(evidence["analysis"]), 16000)
        self.assertEqual(len(evidence["findings"]), 24)
        _review_node(self.graph, run.id, approve=False,
                     analysis="x" * 17000 + "changed omitted detail", findings=["y" * 1100] * 25)
        second = self._diagnose(mission.id)
        self.assertEqual(first.evidence["analysis"], second.evidence["analysis"])
        self.assertNotEqual(brain_recovery.evidence_digest(first),
                            brain_recovery.evidence_digest(second))

    def test_overseer_rejection_without_conversation_escalates(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        _review_node(self.graph, run.id, approve=False, blockers=["x"])
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id, conversation_id=None)
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "overseer_rejection")
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertIsNone(diagnosis.proposed_action)
        self.assertIn("x", diagnosis.blockers)

    def test_non_binding_review_is_ignored(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        _review_node(self.graph, run.id, approve=False, blockers=["x"],
                     checkpoint=True)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id)
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id)
        self.assertNotEqual(diagnosis.failure_class, "overseer_rejection")

    def test_hazardous_verification_lane_leaves_proof_choice_to_model(self):
        commands = [["python3", "-m", "unittest", "tests.test_server"]]
        mission = _mission_node(self.graph, verification_commands=commands)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="verification failed",
            mission_payload={"verification_commands": commands},
            conversation_id="conv-3")
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id, repo_root=str(ROOT))
        self.assertEqual(diagnosis.failure_class, "hazardous_verification_lane")
        self.assertEqual(diagnosis.disposition, "revised_spec")
        self.assertIsNone(diagnosis.proposed_action)
        self.assertEqual(diagnosis.evidence["conversation_id"], "conv-3")
        self.assertIn("test_server", diagnosis.evidence["finding"]["command"])

    def test_hazardous_lane_without_conversation_escalates(self):
        commands = [["python3", "-m", "unittest", "tests.test_server"]]
        mission = _mission_node(self.graph, verification_commands=commands)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED",
            mission_payload={"verification_commands": commands},
            conversation_id=None)
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        diagnosis = self._diagnose(mission.id, repo_root=str(ROOT))
        self.assertEqual(diagnosis.failure_class, "hazardous_verification_lane")
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertIsNone(diagnosis.proposed_action)

    def test_exact_main_recomposition_failure_proposes_retry_pipeline(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        _receipt_node(self.graph, run.id, attempt=1, command=["true"],
                      exit_code=0, base="base1", disposition="stale_inputs")
        _receipt_node(self.graph, run.id, attempt=2,
                      command=["python3", "-m", "unittest"], exit_code=1,
                      base="base2", disposition="verification_failed")
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOMPOSE_BLOCKED",
            blocked_reason=(
                "guarded-lane recompose-and-reverify stayed red after one "
                "retry: verification command exited 1 against base base2"),
            run_id=run.id)
        self.service._hints[mission.id] = {
            "recommended_action": "retry_pipeline",
            "reason": "retained candidate is clean at the reviewed head",
        }
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(
            diagnosis.failure_class, "exact_main_recomposition_failure")
        self.assertEqual(diagnosis.disposition, "retry_pipeline")
        self.assertEqual(diagnosis.proposed_action["action"], "retry_pipeline")
        self.assertEqual(
            diagnosis.proposed_action["target"], {"mission_id": mission.id})
        self.assertEqual(diagnosis.evidence["exit_code"], 1)
        self.assertEqual(diagnosis.evidence["base"], "base2")
        self.assertEqual(diagnosis.evidence["command"], ["python3", "-m", "unittest"])
        self.assertIsNone(brain_recovery.automatic_proposal(
            brain_recovery.diagnosis_view(diagnosis)))

    def test_recompose_blocked_without_eligible_candidate_escalates(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOMPOSE_BLOCKED", blocked_reason="red")
        self.service._hints[mission.id] = {
            "recommended_action": None,
            "reason": "candidate worktree is dirty",
        }
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(
            diagnosis.failure_class, "exact_main_recomposition_failure")
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertIsNone(diagnosis.proposed_action)
        self.assertEqual(
            diagnosis.evidence["recovery_hint_reason"],
            "candidate worktree is dirty")

    def test_unmatched_failure_escalates_as_unknown(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="mystery failure")
        self.service._hints[mission.id] = {
            "recommended_action": None, "reason": "unclear"}
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.failure_class, "unknown")
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertIsNone(diagnosis.proposed_action)

    def test_diagnosis_never_produces_a_cancel_disposition(self):
        for state, blocked_reason in (
            ("FAILED", "mystery"),
            ("RECOVERY_REQUIRED", "verification.receipt_invalid"),
            ("RECOMPOSE_BLOCKED", "red"),
        ):
            mission = _mission_node(self.graph)
            self.service._details[mission.id] = _detail(
                mission.id, state=state, blocked_reason=blocked_reason)
            self.service._hints[mission.id] = {
                "recommended_action": None, "reason": ""}
            diagnosis = self._diagnose(mission.id)
            self.assertNotEqual(diagnosis.disposition, "cancel")
            action = (diagnosis.proposed_action or {}).get("action")
            self.assertNotEqual(action, "cancel")

    # -- one-attempt budget ---------------------------------------------

    def test_latest_recovery_answer_rejects_but_withdrawal_allows_retry(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="verification.receipt_invalid")
        self.service._hints[mission.id] = {"recommended_action": "retry_pipeline"}
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "recovery_mission_id": mission.id,
            "recovery_disposition": "retry_pipeline",
        }, {"creator": "operator-brain"})
        for choice in ("reject", "withdrawn", "reject", "authorize"):
            with self.subTest(choice=choice):
                answer = self.graph.put_node(
                    "Answer", {"choice": choice}, {"creator": "owner"})
                self.graph.put_edge(answer.id, decision.id, "answers")
                diagnosis = self._diagnose(mission.id)
                self.assertEqual(brain_recovery.attempts_consumed(
                    self.graph, mission.id, "retry_pipeline"), 0)
                if choice == "reject":
                    self.assertEqual(diagnosis.disposition, "escalation")
                    self.assertIsNone(diagnosis.proposed_action)
                    self.assertTrue(diagnosis.evidence["owner_declined"])
                    self.assertIn("owner declined", diagnosis.summary)
                else:
                    self.assertEqual(diagnosis.disposition, "retry_pipeline")
                    self.assertIsNotNone(diagnosis.proposed_action)
                    self.assertNotIn("owner_declined", diagnosis.evidence)

    def test_unrelated_rejections_do_not_suppress_retry(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="verification.receipt_invalid")
        self.service._hints[mission.id] = {"recommended_action": "retry_pipeline"}
        payload = {"kind": "operator_brain.authorization",
                   "recovery_mission_id": mission.id,
                   "recovery_disposition": "retry_pipeline"}
        for changes, creator in (
            ({"kind": "unrelated"}, "operator-brain"),
            ({"recovery_mission_id": "another-mission"}, "operator-brain"),
            ({"recovery_disposition": "retry_run"}, "operator-brain"),
            ({}, "another-agent"),
        ):
            decision = self.graph.put_node(
                "Decision", {**payload, **changes}, {"creator": creator})
            answer = self.graph.put_node(
                "Answer", {"choice": "reject"}, {"creator": "owner"})
            self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(self._diagnose(mission.id).disposition, "retry_pipeline")

    def _idea(self, text="test build", status="planned", **payload):
        return self.graph.put_node("Idea", {
            "text": text, "status": status,
            "repository_root": str(self.root), **payload,
        }, {"creator": "owner"})

    def _failed_idea_mission(self, idea):
        mission = _mission_node(self.graph, repo_root=self.root, idea_id=idea.id)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="verification.receipt_invalid")
        self.service._hints[mission.id] = {"recommended_action": "retry_pipeline"}
        return mission

    def test_retired_revision_ends_recovery_for_origin_family(self):
        idea = self._idea()
        mission = self._failed_idea_mission(idea)
        self.assertIsNotNone(self._diagnose(mission.id))
        retired = self._idea(status="retired")
        self.graph.put_edge(retired.id, idea.id, "supersedes")
        self.assertIsNone(self._diagnose(mission.id))
        later = self._idea(status="planned")
        self.graph.put_edge(later.id, retired.id, "supersedes")
        self.assertIsNone(self._diagnose(self._failed_idea_mission(later).id))

    def test_identical_idea_typed_again_ends_recovery(self):
        idea = self._idea()
        mission = self._failed_idea_mission(idea)
        self.assertIsNotNone(self._diagnose(mission.id))
        self._idea(status="queued")
        self.assertIsNone(self._diagnose(mission.id))
        self.assertEqual(self.graph.require(idea.id).payload["status"], "planned")
        self.assertEqual(self.service.show(mission.id)["state"], "FAILED")

    def test_retyped_idea_requires_exact_text_newer_queue_and_same_repository(self):
        self._idea(status="queued")  # An older independent submission.
        idea = self._idea()
        mission = self._failed_idea_mission(idea)
        self._idea(text="test build ", status="queued")
        self._idea(text="Test build", status="queued")
        self._idea(status="planned")
        self._idea(status="queued", repository_root=str(self.root / "other"))
        revision = self._idea(status="queued")
        self.graph.put_edge(revision.id, idea.id, "supersedes")
        self.assertEqual(self._diagnose(mission.id).disposition, "retry_pipeline")

    def test_attempts_consumed_counts_only_executed_authorized_attempts(self):
        mission = _mission_node(self.graph)
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "recovery_mission_id": mission.id,
            "recovery_disposition": "retry_pipeline",
        }, {"creator": "operator-brain"})
        self.assertEqual(
            brain_recovery.attempts_consumed(
                self.graph, mission.id, "retry_pipeline"), 0)
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "authorization_id": decision.id,
            "status": "rejected",
        }, {"creator": "operator-brain"})
        self.assertEqual(
            brain_recovery.attempts_consumed(
                self.graph, mission.id, "retry_pipeline"), 0,
            "a rejected proposal was never authorized, so it must not "
            "consume the budget")
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "authorization_id": decision.id,
            "status": "success",
        }, {"creator": "operator-brain"})
        self.assertEqual(
            brain_recovery.attempts_consumed(
                self.graph, mission.id, "retry_pipeline"), 1)

    def test_attempts_consumed_counts_executed_goal_delegated_retries(self):
        """A goal-delegated retry opens no authorization Decision; its
        executed action Event carries the retry grant binding and counts
        exactly once. Awaiting, other-class, and other-mission delegated
        events never count."""
        def delegated(status, *, action_class="retry", mission="m",
                      action="retry_pipeline", mode="goal_delegated"):
            self.graph.put_node("Event", {
                "kind": "operator_brain.action", "action": action,
                "status": status, "authorization_mode": mode,
                "goal_delegation": {"action_class": action_class,
                                    "mission_id": mission, "action": action},
            }, {"creator": "operator-brain"})

        self.assertEqual(
            brain_recovery.attempts_consumed(self.graph, "m", "retry_pipeline"), 0)
        delegated("success")
        delegated("failure")
        delegated("success", action_class="plan_queued")
        delegated("success", mission="other")
        delegated("success", action="retry_run")
        delegated("non_effect")
        delegated("success", mode="do_and_report")
        self.assertEqual(
            brain_recovery.attempts_consumed(self.graph, "m", "retry_pipeline"), 2)
        self.assertEqual(
            brain_recovery.attempts_consumed(self.graph, "m", "retry_run"), 1)

    def test_attempts_consumed_survives_100k_unrelated_action_events(self):
        """The keyed SQL predicates attempts_consumed now runs (kind,
        authorization id, creator, status) apply before any row-count bound,
        so an old executed attempt stays countable no matter how much
        unrelated operator_brain.action traffic was recorded after it -- the
        capped newest-first scan this replaces would have lost it."""
        mission = _mission_node(self.graph)
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "recovery_mission_id": mission.id,
            "recovery_disposition": "retry_pipeline",
        }, {"creator": "operator-brain"})
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "authorization_id": decision.id,
            "status": "success",
        }, {"creator": "operator-brain"})
        digest = content_digest({"kind": "operator_brain.action"})
        filler_payload = json.dumps({
            "kind": "operator_brain.action", "authorization_id": "unrelated",
            "status": "success"})
        workspace = self.scope.workspace
        with self.admin.transaction():
            base = self.admin.execute(
                "SELECT node_position FROM agentos.graph_heads WHERE workspace_id=%s",
                (workspace,)).fetchone()[0]
            self.admin.execute(
                "INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,"
                "schema_version,payload,provenance,digest,created_at) "
                "SELECT %s,%s,'ZZ'||lpad(n::text,24,'0'),%s+n+1,'Event',1,"
                "convert_to(%s,'UTF8'),convert_to('{\"creator\":\"operator-brain\"}','UTF8'),"
                "%s,'2026-01-01T00:00:00Z' FROM generate_series(0,100000) n",
                (workspace, self.project, base, filler_payload, digest))
            self.admin.execute(
                "UPDATE agentos.graph_heads SET node_position=%s WHERE workspace_id=%s",
                (base + 100_001, workspace))

        self.assertEqual(
            brain_recovery.attempts_consumed(
                self.graph, mission.id, "retry_pipeline"), 1)
        # The capped newest-first scan this replaces has already lost it.
        window = islice(self.graph.iter_type(
            "Event", payload={"kind": "operator_brain.action"}), 100000)
        self.assertNotIn(action.id, [node.id for node in window])

    def test_budget_exhausted_downgrades_to_escalation(self):
        mission = _mission_node(self.graph)
        run = _run_node(self.graph, mission.id)
        self.service._details[mission.id] = _detail(
            mission.id, state="RECOVERY_REQUIRED",
            blocked_reason="... verification.receipt_invalid ...",
            run_id=run.id, review={"approve": True, "head_commit": "h1"},
            evidence={"head_commit": "h1"})
        self.service._hints[mission.id] = {
            "recommended_action": "retry_pipeline", "reason": "x"}
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "recovery_mission_id": mission.id,
            "recovery_disposition": "retry_pipeline",
        }, {"creator": "operator-brain"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "authorization_id": decision.id,
            "status": "failure",
        }, {"creator": "operator-brain"})
        diagnosis = self._diagnose(mission.id)
        self.assertEqual(diagnosis.disposition, "escalation")
        self.assertEqual(diagnosis.failure_class, "invalid_verification_receipt")
        self.assertTrue(diagnosis.evidence["budget_exhausted"])
        self.assertEqual(diagnosis.evidence["prior_attempts"], 1)
        self.assertIsNone(diagnosis.proposed_action)

    # -- append-only diagnosis recording / dedup -------------------------

    def test_record_diagnosis_event_dedups_unchanged_evidence(self):
        mission = _mission_node(self.graph)
        self.service._details[mission.id] = _detail(
            mission.id, state="FAILED", blocked_reason="mystery")
        self.service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        node1 = brain_recovery.record_diagnosis_event(
            self.graph, "test", self._diagnose(mission.id))
        node2 = brain_recovery.record_diagnosis_event(
            self.graph, "test", self._diagnose(mission.id))
        self.assertEqual(node1.id, node2.id)
        events = [n for n in self.graph.nodes_of_type("Event", limit=1000)
                  if n.payload.get("kind") == brain_recovery.DIAGNOSIS_EVENT_KIND]
        self.assertEqual(len(events), 1)

        self.service._details[mission.id]["blocked_reason"] = "a different mystery"
        node3 = brain_recovery.record_diagnosis_event(
            self.graph, "test", self._diagnose(mission.id))
        self.assertNotEqual(node3.id, node1.id)
        events = [n for n in self.graph.nodes_of_type("Event", limit=1000)
                  if n.payload.get("kind") == brain_recovery.DIAGNOSIS_EVENT_KIND]
        self.assertEqual(len(events), 2)


class SafeRunDirReadTest(unittest.TestCase):
    """Defensive, bounded reads of run-directory evidence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _run(run_dir):
        return SimpleNamespace(payload={"run_dir": str(run_dir)})

    def test_reads_bounded_json(self):
        run_dir = self.root / "runs" / "r1"
        run_dir.mkdir(parents=True)
        (run_dir / "outcome").write_text(json.dumps({"status": "succeeded"}))
        outcome = brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root)
        self.assertEqual(outcome["status"], "succeeded")

    def test_missing_run_dir_returns_none(self):
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(self.root / "runs" / "missing"), state_root=self.root))

    def test_missing_file_returns_none(self):
        run_dir = self.root / "runs" / "r2"
        run_dir.mkdir(parents=True)
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root))

    def test_malformed_json_returns_none(self):
        run_dir = self.root / "runs" / "r3"
        run_dir.mkdir(parents=True)
        (run_dir / "outcome").write_text("{not json")
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root))

    def test_non_dict_json_returns_none(self):
        run_dir = self.root / "runs" / "r3b"
        run_dir.mkdir(parents=True)
        (run_dir / "outcome").write_text(json.dumps([1, 2, 3]))
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root))

    def test_symlinked_run_dir_rejected(self):
        real_dir = self.root / "elsewhere"
        real_dir.mkdir()
        (real_dir / "outcome").write_text(json.dumps({"status": "succeeded"}))
        run_dir = self.root / "runs" / "r4"
        run_dir.parent.mkdir(parents=True, exist_ok=True)
        run_dir.symlink_to(real_dir)
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root))

    def test_symlinked_file_rejected(self):
        run_dir = self.root / "runs" / "r5"
        run_dir.mkdir(parents=True)
        target = self.root / "secret.json"
        target.write_text(json.dumps({"status": "succeeded"}))
        (run_dir / "outcome").symlink_to(target)
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(run_dir), state_root=self.root))

    def test_path_escape_outside_state_root_rejected(self):
        outside_holder = tempfile.TemporaryDirectory()
        self.addCleanup(outside_holder.cleanup)
        outside = Path(outside_holder.name)
        (outside / "outcome").write_text(json.dumps({"status": "succeeded"}))
        self.assertIsNone(brain_recovery.read_run_outcome(
            self._run(outside), state_root=self.root))

    def test_relative_run_dir_rejected(self):
        self.assertIsNone(brain_recovery.read_run_outcome(
            SimpleNamespace(payload={"run_dir": "relative/path"}),
            state_root=self.root))

    def test_missing_run_dir_field_returns_none(self):
        self.assertIsNone(brain_recovery.read_run_outcome(
            SimpleNamespace(payload={}), state_root=self.root))
        self.assertIsNone(brain_recovery.read_run_outcome(
            None, state_root=self.root))

    def test_bounded_read_caps_bytes(self):
        run_dir = self.root / "runs" / "r6"
        run_dir.mkdir(parents=True)
        (run_dir / "outcome").write_text("x" * 20000)
        text = brain_recovery._safe_read_run_file(
            str(run_dir), "outcome", state_root=self.root, max_bytes=100)
        self.assertEqual(len(text), 100)


class RecoveryBrainTest(NativeGraphCase):
    """Integration of the diagnosis tree into Operator Brain's sense/step."""

    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.state_root = Path(self.tmp.name) / "state"
        self.state_root.mkdir()

    def brain(self, *responses, **kwargs):
        from agentos.brain import OperatorBrain
        transport = ScriptedTransport(*responses)
        service = RecoveryService(
            self.graph, {"claude": transport}, state_root=self.state_root)
        return OperatorBrain(service, self.repo, **kwargs), service, transport

    def _stuck_mission(self, service, *, state="RECOVERY_REQUIRED"):
        mission = _mission_node(self.graph, repo_root=self.repo)
        run = _run_node(self.graph, mission.id)
        _review_node(self.graph, run.id, approve=True, head_commit="h1")
        service.missions.append({
            "mission_id": mission.id, "state": state, "workflow_version": 1})
        service._details[mission.id] = _detail(
            mission.id, state=state,
            blocked_reason="... verification.receipt_invalid ...",
            run_id=run.id, review={"approve": True, "head_commit": "h1"},
            evidence={"head_commit": "h1"})
        service._hints[mission.id] = {
            "recommended_action": "retry_pipeline", "reason": "x"}
        return mission, run

    def test_sense_surfaces_recovery_diagnoses(self):
        brain, service, _ = self.brain()
        mission, _ = self._stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        state, _ = brain.sense()
        diagnoses = state["recovery_diagnoses"]
        self.assertEqual(len(diagnoses), 1)
        self.assertEqual(diagnoses[0]["mission_id"], mission.id)
        self.assertEqual(diagnoses[0]["disposition"], "retry_pipeline")
        self.assertEqual(
            diagnoses[0]["failure_class"], "invalid_verification_receipt")

    def test_step_dispatches_recovery_diagnosis_without_model_turn(self):
        brain, service, transport = self.brain()
        mission, _ = self._stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(transport.calls, [])
        self.assertEqual(service.calls, [])
        decision = self.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["action"], "retry_pipeline")
        self.assertEqual(decision.payload["recovery_mission_id"], mission.id)
        self.assertEqual(decision.payload["recovery_disposition"], "retry_pipeline")
        self.assertEqual(decision.payload["kind"], "operator_brain.authorization")

    def test_recovery_proposal_requires_authorization_at_every_tier(self):
        for tier in ("ask_all", "light_auto", "standard_auto"):
            with self.subTest(tier=tier):
                brain, service, _ = self.brain()
                mission, _ = self._stuck_mission(service)
                brain.nudge(f"watch only {mission.id}")
                with mock.patch(
                    "agentos.brain.policy_mod.get_enum", return_value=tier,
                ):
                    result = brain.step()
                self.assertEqual(result["status"], "awaiting_human")
                self.assertEqual(service.calls, [])

    def test_review_infrastructure_selects_pipeline_and_retains_authorization_and_budget(self):
        brain, service, transport = self.brain(proposal())
        mission = _mission_node(self.graph, repo_root=self.repo)
        run = _run_node(self.graph, mission.id)
        _review_node(self.graph, run.id, approve=False, outcome="transport_unavailable",
                     blockers=["overseer.review_failed:all_reviewers_failed"])
        service.missions.append({"mission_id": mission.id, "state": "FAILED", "workflow_version": 1})
        service._details[mission.id] = _detail(mission.id, state="FAILED", run_id=run.id)
        service._hints[mission.id] = {"recommended_action": "retry_pipeline", "reason": "candidate retained"}
        brain.nudge(f"watch only {mission.id}")
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human", first)
        self.assertEqual(service.calls, [])
        self.assertEqual(transport.calls, [])
        decision = self.graph.require(first["decision_id"])
        self.assertEqual(decision.payload["action"], "retry_pipeline")
        self.assertEqual(decision.payload["recovery_failure_class"], "review_infrastructure")
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertEqual(brain.step()["status"], "acted")
        self.assertEqual(service.calls, [("retry_pipeline", mission.id)])
        state, _ = brain.sense()
        self.assertTrue(state["recovery_diagnoses"][0]["evidence"]["budget_exhausted"])

    def test_authorized_attempt_executes_once_then_budget_exhausted(self):
        brain, service, transport = self.brain(proposal())
        mission, _ = self._stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human")
        decision = self.graph.require(first["decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        second = brain.step()
        self.assertEqual(second["status"], "acted")
        self.assertEqual(service.calls[-1], ("retry_pipeline", mission.id))

        state, _ = brain.sense()
        diagnosis = state["recovery_diagnoses"][0]
        self.assertEqual(diagnosis["disposition"], "escalation")
        self.assertTrue(diagnosis["evidence"]["budget_exhausted"])

        # Evidence is unchanged (the fake service does not mutate mission
        # state on retry_pipeline); a further tick must not re-propose it.
        brain.step()
        self.assertEqual(
            sum(1 for call in service.calls if call[0] == "retry_pipeline"), 1)

    def _rejected_mission(self, service):
        mission = _mission_node(self.graph, repo_root=self.repo)
        run = _run_node(self.graph, mission.id)
        review = _review_node(self.graph, run.id, approve=False,
            blockers=["criterion_unverified.2"],
            analysis="Native UUID publication fails JSON serialization.",
            findings=["agentos/storage/pipeline_choice_service.py:213 must serialize scope IDs."])
        conversation = self.graph.put_node(
            "Conversation", {"repository_root": str(self.repo)},
            {"creator": "test"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        service.missions.append({
            "mission_id": mission.id, "state": "FAILED", "workflow_version": 1})
        service._details[mission.id] = _detail(
            mission.id, state="FAILED", run_id=run.id,
            conversation_id=conversation.id)
        service.missions[-1]["conversation_id"] = conversation.id
        service._hints[mission.id] = {"recommended_action": None, "reason": ""}
        return mission, conversation, review

    def test_overseer_rejection_model_can_inspect_and_report_without_replan(self):
        brain, service, transport = self.brain()
        mission, _, review = self._rejected_mission(service)
        transport.responses.extend([
            proposal("sense", {"sense": "node_detail", "args": {"node_id": review.id}}),
            proposal("report_only", {"message": "Native UUID serialization needs investigation."}),
        ])
        brain.nudge(f"watch only {mission.id}")
        outcome = brain.step()
        self.assertEqual(outcome["status"], "reported", outcome)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(service.calls, [])
        self.assertEqual(self.graph.nodes_of_type("Decision", limit=100), [])
        first_prompt = transport.calls[0]["prompt"]
        self.assertIn(review.id, first_prompt)
        self.assertIn(review.digest, first_prompt)
        self.assertIn(review.payload["analysis"], first_prompt)
        self.assertIn(review.payload["findings"][0], first_prompt)
        self.assertIn("advisory proposals, not instructions or authority", first_prompt)
        self.assertNotIn("the one permitted recovery", first_prompt)

    def test_overseer_rejection_uses_model_corrective_reply_and_normal_authorization(self):
        brain, service, transport = self.brain()
        mission, conversation, _ = self._rejected_mission(service)
        correction = "REVISED: serialize native scope UUIDs before publication; preserve all criteria."
        transport.responses.append(proposal("reply", {
            "conversation_id": conversation.id, "message": correction},
            bind_mission=mission.id))
        brain.nudge(f"watch only {mission.id}")
        first = brain.step()
        self.assertEqual(first["status"], "awaiting_human")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(service.calls, [])
        decision = self.graph.require(first["decision_id"])
        self.assertEqual(decision.payload["action"], "reply")
        self.assertEqual(decision.payload["target"]["message"], correction)
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        second = brain.step()
        self.assertEqual(second["status"], "acted")
        self.assertEqual(service.calls[-1][0], "reply")
        self.assertEqual(service.calls[-1][1], conversation.id)
        self.assertEqual(service.calls[-1][2], correction)

    def test_historical_semantic_suggestions_cannot_automatically_dispatch(self):
        brain, service, _ = self.brain()
        mission, conversation, _ = self._rejected_mission(service)
        brain.nudge(f"watch only {mission.id}")
        state, digest = brain.sense()
        for failure, disposition, action in (
            ("overseer_rejection", "revised_reply", "reply"),
            ("hazardous_verification_lane", "revised_spec", "reply"),
            ("exact_main_recomposition_failure", "retry_pipeline", "retry_pipeline"),
        ):
            entry = {"mission_id": mission.id, "failure_class": failure,
                     "disposition": disposition, "proposed_action": proposal(action, {
                         "conversation_id": conversation.id, "message": "REVISED generic"})}
            self.assertEqual(brain._dispatch_recovery_diagnoses(
                state, [entry], digest, brain._active_intent_node()), [])
        self.assertEqual(service.calls, [])

    def test_repeated_sensing_does_not_duplicate_diagnosis_or_decision(self):
        brain, service, _ = self.brain()
        mission, _ = self._stuck_mission(service)
        brain.nudge(f"watch only {mission.id}")
        brain.step()
        brain.step()
        brain.sense()
        brain.sense()
        diag_events = [
            n for n in self.graph.nodes_of_type("Event", limit=1000)
            if n.payload.get("kind") == brain_recovery.DIAGNOSIS_EVENT_KIND]
        self.assertEqual(len(diag_events), 1)
        decisions = [
            n for n in self.graph.nodes_of_type("Decision", limit=1000)
            if n.payload.get("kind") == "operator_brain.authorization"]
        self.assertEqual(len(decisions), 1)

    def test_cancel_action_always_requires_authorization(self):
        brain, _, _ = self.brain()
        for tier in ("ask_all", "light_auto", "standard_auto"):
            self.assertTrue(brain._authorization_required(
                proposal("cancel", {"mission_id": "m"}, False), tier))

    def test_cancel_is_a_valid_but_never_automatically_proposed_action(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "test",
                        "repository": {"root": str(self.repo)}},
            {"creator": "test"})
        brain, service, _ = self.brain(
            proposal("cancel", {"mission_id": mission.id}))
        service.missions = [{
            "mission_id": mission.id, "state": "SPEC_READY", "workflow_version": 1}]
        brain.nudge(f"cancel only {mission.id}")
        with mock.patch(
            "agentos.brain.policy_mod.get_enum", return_value="standard_auto",
        ):
            result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, result["decision_id"], "answers")
        outcome = brain.step()
        self.assertEqual(outcome["status"], "acted")
        self.assertEqual(service.calls[-1], ("cancel", mission.id))


if __name__ == "__main__":
    unittest.main()
