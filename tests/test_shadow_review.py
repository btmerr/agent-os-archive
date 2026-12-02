"""Historical scoring for the retired shadow reviewer.

The shadow reviewer's live audition/creation machinery is retired: no code
path ever produces a new shadow-flagged Review or shadow-reviewer promotion
Decision again (see tests/test_shadow_retired.py for that negative proof).
This module keeps scoring already-recorded shadow=true Review nodes exactly
as before, against the terminal (most recently retired) entry in
routing_policy.json's review.retired_shadow_candidates list — the central
claim under test is that a shadow verdict decided NOTHING binding, and that
scoring history still works after the machinery that produced it is gone.
"""

import unittest

from agentos.routing_ledger import build_routing_ledger, load_routing_policy
from agentos.scoreboard import compute, shadow_review_summary
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

# The terminal retired candidate is the historical audition this module
# scores against. The live `review.shadow_candidate` policy key that used to
# declare it is retired along with the machinery that populated it — history
# is read from `review.retired_shadow_candidates` instead.
_RETIRED_CANDIDATES = (load_routing_policy().get("review") or {}).get(
    "retired_shadow_candidates", [])
_TERMINAL_CANDIDATE = _RETIRED_CANDIDATES[-1] if _RETIRED_CANDIDATES else {}
SHADOW_MODEL = _TERMINAL_CANDIDATE.get("model")
# The engine is no longer policy-declared (retired); it is just a fixture
# label for already-recorded Review payloads in these tests.
SHADOW_ENGINE = "codex"
RETIRED_SHADOW_MODEL = "opencode/gemini-3.5-flash"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ShadowAggregationTest(NativeGraphCase):
    """Read-side: precision scoring, and the statistics it must not disturb."""

    def setUp(self):
        super().setUp()
        # The native scoreboard exports a snapshot under the graph's state root.
        self.graph.state_root = self.root
        self.planned = {}

    @property
    def rows(self):
        return self.graph.mission_rows(limit=100)

    # -- graph construction ------------------------------------------------
    def _mission(self, *, engine="claude", state="DRAFT_READY"):
        index = len(self.planned)
        mission = self.mission(
            f"mission-{index}", goal=f"goal {index}",
            payload={"engine": engine, "writable_paths": ["docs/x.md"],
                     "limits": {"max_files": 1, "max_diff_lines": 10},
                     "repository": {"slug": "btmerr/agent-os-v1"}})
        self.planned[mission.id] = state
        return mission

    def _run(self, mission):
        """The mission's run, then the mission's walk to its planned state on that run."""
        run = self.graph.put_node(
            "Run", {"engine": mission.payload["engine"]}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        steps = [("APPROVED", "approve"), ("RUNNING", "launch")]
        if self.planned[mission.id] == "FAILED":
            steps.append(("FAILED", "provider_failed"))
        else:
            steps += [("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                      ("DRAFT_READY", "delivered")]
        self.advance(mission.id, *steps, run_id=run.id)
        return run

    def _binding_review(self, run, *, approve=True, reviewer="claude"):
        review = self.graph.put_node(
            "Review",
            {"approve": approve, "blockers": [] if approve else ["broken"],
             "notes": "", "drift_reasons": [], "reviewer_engine": reviewer,
             "fallback_from": None, "head_commit": "h"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return review

    def _shadow_review(self, run, mission, *, approve, binding_approve=True,
                       binding_review_id="r", reviewer_model=SHADOW_MODEL):
        review = self.graph.put_node(
            "Review",
            {"shadow": True, "binding": False, "approve": approve,
             "blockers": [] if approve else ["shadow blocker"], "notes": "",
             "drift_reasons": [], "reviewer_engine": SHADOW_ENGINE,
             "reviewer_model": reviewer_model, "head_commit": "h",
             "binding_review_id": binding_review_id,
             "binding_approve": binding_approve},
            {"creator": "overseer", "mission": mission.id})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return review

    def _merge(self, run):
        pr = self.graph.put_node(
            "PullRequest", {"number": 1, "url": "u", "repository": "o/r",
                            "head_commit": "h", "head_branch": "b",
                            "is_draft": True},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": "h"},
            {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def _ledger(self):
        from agentos.projections import MissionSettlementProjection
        from agentos.scoreboard import _classify_failure, _review_is_infrastructure
        from agentos.scoreboard import _state_bucket
        rows_by_id = {str(row["mission_id"]): row for row in self.rows}
        settlements = MissionSettlementProjection(self.graph)

        def state_bucket(state, bundle):
            row = rows_by_id.get(bundle.mission.id, {})
            settlement = settlements.settlement(
                bundle.mission.id, state, str(row.get("run_id") or "") or None)
            return _state_bucket(state, settlement)

        return build_routing_ledger(
            self.graph, self.rows, state_bucket=state_bucket,
            classify_failure=_classify_failure,
            review_is_infrastructure=_review_is_infrastructure)

    # -- the statistics a shadow verdict must not disturb ------------------
    def test_appended_shadow_block_changes_no_binding_statistic(self):
        mission = self._mission()
        run = self._run(mission)
        binding = self._binding_review(run, approve=True)
        self._merge(run)

        before = compute(self.graph, self.rows)
        ledger_before = self._ledger()

        self._shadow_review(run, mission, approve=False, binding_approve=True,
                            binding_review_id=binding.id)

        after = compute(self.graph, self.rows)
        ledger_after = self._ledger()

        for key in ("totals", "engines", "reviewers", "repos"):
            self.assertEqual(after[key], before[key], f"{key} moved")
        self.assertEqual(after["routing_ledger"], before["routing_ledger"])
        self.assertEqual(ledger_after, ledger_before)
        # explicitly: the reviewer rows never learn the shadow model's name
        self.assertNotIn(SHADOW_ENGINE, after["reviewers"])
        self.assertEqual(after["engines"]["claude"]["review"]["received"], 1)
        self.assertEqual(after["engines"]["claude"]["review"]["blocked"], 0)
        substantive = [row["sample_counts"] for row in
                       ledger_after["rows"] if row["sample_counts"]["missions"]]
        self.assertTrue(substantive)
        for counts in substantive:
            self.assertEqual(counts["substantive_reviews"], 1)
            self.assertEqual(counts["substantive_blocks"], 0)

    def test_shadow_block_never_classifies_a_terminal_failure(self):
        mission = self._mission(state="FAILED")
        run = self._run(mission)
        self._binding_review(run, approve=True)
        before = compute(self.graph, self.rows)
        self._shadow_review(run, mission, approve=False, binding_approve=True)
        after = compute(self.graph, self.rows)
        self.assertEqual(after["totals"]["mission_failures"],
                         before["totals"]["mission_failures"])
        self.assertEqual(after["totals"]["mission_failures"], 0)
        self.assertEqual(after["totals"]["infra_failures"], 0)

    # -- the precision block ----------------------------------------------
    def test_empty_shadow_block_reports_null_rates_not_zero(self):
        block = compute(self.graph, [])["shadow_review"]
        self.assertIs(block["binding"], False)
        # No historical Review names the candidate yet: no engine to infer.
        self.assertIsNone(block["reviewer_engine"])
        self.assertEqual(block["reviewer_model"], SHADOW_MODEL)
        self.assertEqual(block["missions"], 0)
        self.assertEqual(block["verdicts"], 0)
        self.assertEqual(block["paired_comparisons"], 0)
        self.assertIsNone(block["agreement_rate"])
        self.assertIsNone(block["disagreement_rate"])
        # The audition itself is retired: no threshold is ever due again.
        self.assertEqual(block["promotion_after_missions"], 0)
        self.assertEqual(block["missions_remaining"], 0)
        self.assertIs(block["promotion_due"], False)
        # The retired list grows with owner decisions; assert both the first
        # retiree and the terminal (structurally retired) candidate appear.
        retired_models = [r["model"] for r in block["retired_shadow_candidates"]]
        self.assertIn(RETIRED_SHADOW_MODEL, retired_models)
        self.assertIn(SHADOW_MODEL, retired_models)

    def test_reviews_naming_an_earlier_retired_candidate_are_not_scored(self):
        retired_cases = [(True, True), (False, True), (True, False)]
        for shadow_approve, binding_approve in retired_cases:
            mission = self._mission()
            run = self._run(mission)
            binding = self._binding_review(run, approve=binding_approve)
            self._shadow_review(
                run, mission, approve=shadow_approve,
                binding_approve=binding_approve,
                binding_review_id=binding.id,
                reviewer_model=RETIRED_SHADOW_MODEL,
            )

        block = shadow_review_summary(self.graph)
        expected_empty = {
            "missions": 0, "verdicts": 0, "paired_comparisons": 0,
            "agreements": 0, "agreement_rate": None,
            "disagreements": 0, "disagreement_rate": None,
            "shadow_blocked_binding_approved": 0,
            "shadow_approved_binding_blocked": 0,
            "missions_remaining": 0,
            "promotion_due": False,
        }
        for key, value in expected_empty.items():
            self.assertEqual(block[key], value, key)

        active_mission = self._mission()
        active_run = self._run(active_mission)
        active_binding = self._binding_review(active_run, approve=True)
        self._shadow_review(active_run, active_mission, approve=False,
                            binding_approve=True,
                            binding_review_id=active_binding.id)
        block = shadow_review_summary(self.graph)
        self.assertEqual(block["missions"], 1)
        self.assertEqual(block["verdicts"], 1)
        self.assertEqual(block["paired_comparisons"], 1)
        self.assertEqual(block["agreements"], 0)
        self.assertEqual(block["agreement_rate"], 0.0)
        self.assertEqual(block["disagreements"], 1)
        self.assertEqual(block["disagreement_rate"], 1.0)
        self.assertEqual(block["shadow_blocked_binding_approved"], 1)
        self.assertEqual(block["shadow_approved_binding_blocked"], 0)
        self.assertEqual(block["missions_remaining"], 0)
        self.assertIs(block["promotion_due"], False)

    def test_shadow_block_counts_agreements_and_both_disagreements(self):
        cases = [
            (True, True),    # agree: both approved
            (False, False),  # agree: both blocked
            (False, True),   # shadow blocked what the gate approved
            (True, False),   # shadow approved what the gate blocked
        ]
        for shadow_approve, binding_approve in cases:
            mission = self._mission()
            run = self._run(mission)
            binding = self._binding_review(run, approve=binding_approve)
            self._shadow_review(run, mission, approve=shadow_approve,
                                binding_approve=binding_approve,
                                binding_review_id=binding.id)
        block = shadow_review_summary(self.graph)
        self.assertEqual(block["missions"], 4)
        self.assertEqual(block["verdicts"], 4)
        self.assertEqual(block["paired_comparisons"], 4)
        self.assertEqual(block["agreements"], 2)
        self.assertEqual(block["agreement_rate"], 0.5)
        self.assertEqual(block["disagreements"], 2)
        self.assertEqual(block["disagreement_rate"], 0.5)
        self.assertEqual(block["shadow_blocked_binding_approved"], 1)
        self.assertEqual(block["shadow_approved_binding_blocked"], 1)
        self.assertEqual(block["missions_remaining"], 0)
        self.assertIs(block["promotion_due"], False)

    def test_unpaired_shadow_verdict_counts_but_never_scores(self):
        mission = self._mission()
        run = self._run(mission)
        review = self.graph.put_node(
            "Review",
            {"shadow": True, "approve": True, "blockers": [], "notes": "",
             "reviewer_engine": SHADOW_ENGINE, "reviewer_model": SHADOW_MODEL},
            {"creator": "overseer", "mission": mission.id})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        block = shadow_review_summary(self.graph)
        self.assertEqual(block["verdicts"], 1)
        self.assertEqual(block["missions"], 1)
        self.assertEqual(block["paired_comparisons"], 0)
        self.assertIsNone(block["agreement_rate"])

    def test_multiple_verdicts_on_one_mission_count_one_mission(self):
        mission = self._mission()
        run = self._run(mission)
        binding = self._binding_review(run)
        for _ in range(3):
            self._shadow_review(run, mission, approve=True,
                                binding_review_id=binding.id)
        block = shadow_review_summary(self.graph)
        self.assertEqual(block["missions"], 1)
        self.assertEqual(block["verdicts"], 3)
        self.assertEqual(block["missions_remaining"], 0)


if __name__ == "__main__":
    unittest.main()
