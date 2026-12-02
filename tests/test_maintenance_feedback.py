"""Review lessons require independent incidents and remain unevaluated proposals."""

from copy import deepcopy
import unittest

from agentos.maintenance_feedback import feedback_candidates


def review(ident="r1", family="task1", **changes):
    return {"review_id": ident, "task_family": family, "source_ref": "review:" + ident,
        "instruction_id": "proof-guidance", "instruction_digest": "sha256:original",
        "correction": "Use the required platform to verify native behavior.",
        "proposal_kind": "instruction", "adjudication": "confirmed", **changes}


class FeedbackTest(unittest.TestCase):
    def test_retries_are_not_independent_incidents(self):
        report = feedback_candidates([review(), review("r2")])
        row = report["candidates"][0]
        self.assertEqual(row["independent_incident_count"], 1)
        self.assertEqual(row["status"], "insufficient_evidence")

    def test_confirmed_cross_task_corrections_require_evaluation_not_promotion(self):
        rows = [review(), review("r2", "task2")]
        before = deepcopy(rows)
        row = feedback_candidates(rows)["candidates"][0]
        self.assertEqual(row["status"], "evaluation_candidate")
        self.assertFalse(row["promoted"])
        self.assertFalse(row["grants_authority"])
        self.assertIn("retain_protected_acceptance", row["required_validation"])
        self.assertEqual(rows, before)

    def test_rejected_and_unconfirmed_judgments_cannot_become_rules(self):
        records = [review(), review("r2", "task2"), review("r3", "task3", adjudication="rejected")]
        self.assertEqual(feedback_candidates(records)["candidates"][0]["status"], "disputed")
        unknown = [review(), review("r2", "task2", adjudication="unknown")]
        self.assertEqual(feedback_candidates(unknown)["candidates"][0]["status"], "insufficient_evidence")

    def test_instruction_versions_are_not_combined(self):
        records = [review(), review("r2", "task2", instruction_digest="sha256:changed")]
        rows = feedback_candidates(records)["candidates"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["status"] == "insufficient_evidence" for row in rows))

    def test_one_source_cannot_be_relabelled_as_independent_incidents(self):
        rows = [review(source_ref="review:same"), review("r2", "task2", source_ref="review:same")]
        with self.assertRaisesRegex(ValueError, "source_reused_across_task_families"):
            feedback_candidates(rows)

    def test_skill_candidates_use_the_same_review_boundary(self):
        records = [review(proposal_kind="skill"), review("r2", "task2", proposal_kind="skill")]
        self.assertEqual(feedback_candidates(records)["candidates"][0]["proposal_kind"], "skill")

    def test_duplicate_reviews_bad_shapes_and_unbounded_thresholds_are_rejected(self):
        for records in [[review(), review()], [review(adjudication="approved")], [review(source_ref="")]]:
            with self.assertRaises(ValueError):
                feedback_candidates(records)
        with self.assertRaises(ValueError):
            feedback_candidates([], minimum_incidents=True)
