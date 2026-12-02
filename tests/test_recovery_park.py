"""Hermetic contract for the parked-mission unpark door: retrying a parked
mission records one owner Decision instead of a flat refusal, and only a
positive answer clears the park and retries once. No engines, oracles, or
real subprocess supervisors — must not import agentos.runner.process."""
import unittest
from unittest.mock import patch

from agentos.service import ServiceError
from tests.factories import NativeGraphCase

PARKED_REASON = "parked after fix exhaustion; behavioral blocker unresolved"


class RecoveryParkTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def _parked_mission(self, *, state="RECOVERY_REQUIRED", goal="parked build"):
        mission = self.mission(f"parked-{self._testMethodName}", goal=goal)
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     (state, "supervisor_lost", PARKED_REASON))
        return mission.id

    def _open_unpark_decisions(self, mission_id):
        return [
            node for node in self.graph.nodes_of_type("Decision", limit=1000)
            if node.payload.get("kind") == "recovery_unpark"
            and node.payload.get("mission_id") == mission_id
            and not self.graph.neighbors(
                node.id, edge_type="answers", direction="in")
        ]

    def test_parked_retry_pipeline_opens_one_decision_and_runs_nothing(self):
        mission_id = self._parked_mission()
        with patch.object(self.service, "_verify_and_review") as verify:
            result = self.service.retry_pipeline(mission_id)
        verify.assert_not_called()
        self.assertEqual(result["outcome"], "decision_requested")
        self.assertEqual(result["requested_action"], "retry_pipeline")
        decisions = self._open_unpark_decisions(mission_id)
        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual(decision.id, result["decision_id"])
        self.assertEqual(decision.payload["mission_id"], mission_id)
        self.assertEqual(decision.payload["action"], "retry_pipeline")
        self.assertEqual(decision.payload["options"], ["unpark", "keep_parked"])
        self.assertEqual(decision.payload["option_labels"], {
            "unpark": "Unpark and retry", "keep_parked": "Keep parked",
        })
        # the park itself is untouched by merely opening the door
        row = self.service._mission_row(mission_id)
        self.assertEqual(row["blocked_reason"], PARKED_REASON)
        # the gate returns before verification is ever reached: recomputation
        # happens only in the resumed attempt, never on the parked gate path
        selection_events = [
            node for node in self.graph.nodes_of_type("Event", limit=1000)
            if node.payload.get("kind") in (
                "verification.test_impact_selected",
                "verification.test_impact_blocked")
        ]
        self.assertEqual(selection_events, [])

    def test_second_retry_while_open_returns_the_same_decision(self):
        mission_id = self._parked_mission()
        with patch.object(self.service, "_verify_and_review"):
            first = self.service.retry_pipeline(mission_id)
            second = self.service.retry_pipeline(mission_id)
        self.assertEqual(first["decision_id"], second["decision_id"])
        self.assertEqual(first["outcome"], "decision_requested")
        self.assertEqual(second["outcome"], "decision_already_recorded")
        self.assertEqual(len(self._open_unpark_decisions(mission_id)), 1)

    def test_negative_answer_keeps_park_and_later_retry_opens_fresh_decision(self):
        mission_id = self._parked_mission()
        with patch.object(self.service, "_verify_and_review"):
            first_gate = self.service.retry_pipeline(mission_id)
            declined = self.service.answer_decision(
                decision_id=first_gate["decision_id"], choice="keep_parked",
                approver="brian")
            self.assertEqual(declined["blocked_reason"], PARKED_REASON)
            row = self.service._mission_row(mission_id)
            self.assertEqual(row["blocked_reason"], PARKED_REASON)
            second_gate = self.service.retry_pipeline(mission_id)
        self.assertNotEqual(first_gate["decision_id"], second_gate["decision_id"])
        self.assertEqual(len(self._open_unpark_decisions(mission_id)), 1)
        # the closed episode cannot be answered again
        with self.assertRaises(ServiceError) as raised:
            self.service.answer_decision(
                decision_id=first_gate["decision_id"], choice="unpark",
                approver="brian")
        self.assertEqual(raised.exception.code, "decision.already_answered")

    def test_non_retry_action_on_parked_mission_still_refuses(self):
        mission_id = self._parked_mission()
        with self.assertRaises(ServiceError) as raised:
            self.service.retry_delivery(mission_id)
        self.assertEqual(raised.exception.code, "recovery.action_ineligible")
        self.assertEqual(len(self._open_unpark_decisions(mission_id)), 0)


if __name__ == "__main__":
    unittest.main()


class PipelineRecoveryAbandonTest(NativeGraphCase):
    """The third owner door for an interrupted pipeline: abandon records an
    honest verification failure through the existing legal transition.

    Before this door existed, a phantom-VERIFYING mission (dead pipeline,
    nothing left to record) was trapped: cancel is service-refused
    mid-pipeline and resume just re-ran the doomed stage — three
    reproducible wedges on 01KZPDDHYD, 2026-08-11."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def _interrupted_verifying_mission(self):
        mission = self.mission("interrupted", goal="interrupted build")
        run = self.graph.put_node(
            "Run", {"engine": "stub"},
            {"creator": "test", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), run_id=run.id)
        row = self.service._mission_row(mission.id)
        decision, created = self.service.delivery._pipeline_recovery_decision(
            row, observed_at=0)
        return mission.id, run.id, decision, created

    def test_decision_offers_the_abandon_option(self):
        _, _, decision, created = self._interrupted_verifying_mission()
        self.assertTrue(created)
        self.assertEqual(
            decision.payload["options"], ["resume", "defer", "abandon"])
        self.assertIn("abandon", decision.payload["option_effects"])

    def test_abandon_records_honest_failure_and_releases_the_mission(self):
        mission_id, run_id, decision, _ = (
            self._interrupted_verifying_mission())

        result = self.service.answer_decision(
            decision_id=decision.id, choice="abandon", approver="brian")

        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], "FAILED")
        self.assertIsNone(row["blocked_reason"])
        self.assertEqual(result["state"], "FAILED")
        kinds = [
            event.payload.get("kind")
            for _, event in self.graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if event.type == "Event"
        ]
        self.assertIn("pipeline.recovery_abandoned", kinds)

    def test_abandon_never_runs_any_pipeline_stage(self):
        _, _, decision, _ = self._interrupted_verifying_mission()
        with patch.object(self.service, "_verify_and_review") as verify, \
                patch.object(self.service, "retry_pipeline") as retry:
            self.service.answer_decision(
                decision_id=decision.id, choice="abandon", approver="brian")
        verify.assert_not_called()
        retry.assert_not_called()
