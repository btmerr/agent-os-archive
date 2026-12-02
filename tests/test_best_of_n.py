"""Hermetic characterization of agentos.best_of_n: cohort sizing, candidate
identity/inspection, GradeScorer-backed selection, cleanup planning, and
outcome attribution. No graph, git, or network access -- every collaborator
(the scorer) is a plain fake."""

import math
import unittest
from unittest import mock
from types import SimpleNamespace

from agentos import best_of_n
from agentos.service import MissionService


class _SequencedScorer:
    """A fake GradeScorer returning one `expected_score` per call, in
    order; raises `RuntimeError` once the sequence is exhausted."""

    def __init__(self, scores):
        self._scores = list(scores)
        self.prompts: list[str] = []

    def score(self, prompt):
        self.prompts.append(prompt)
        if not self._scores:
            raise RuntimeError("scorer.exhausted")
        return SimpleNamespace(expected_score=self._scores.pop(0))


class _FailingScorer:
    def __init__(self, fail_after=0):
        self.fail_after = fail_after
        self.calls = 0

    def score(self, prompt):
        self.calls += 1
        if self.calls > self.fail_after:
            raise RuntimeError("scorer.unavailable")
        return SimpleNamespace(expected_score=0.5)


class CohortTargetTest(unittest.TestCase):
    def test_every_effort_defaults_to_one_without_mutating_the_payload(self):
        for effort in ("low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                payload = {"execution_effort": effort}
                self.assertEqual(1, best_of_n.cohort_target(payload))
                self.assertEqual({"execution_effort": effort}, payload)
        self.assertEqual(1, best_of_n.cohort_target({}))

    def test_only_literal_true_opts_into_three_candidates(self):
        for flag in (True, False, None, 1, "true", "false"):
            with self.subTest(flag=flag):
                payload = {"execution_effort": "high", "best_of_n": flag}
                self.assertEqual(3 if flag is True else 1,
                                 best_of_n.cohort_target(payload))
        self.assertEqual(3, best_of_n.cohort_target(
            {"execution_effort": "low", "best_of_n": True}))

    def test_launch_ownership_requires_opt_in_and_keeps_safety_checks(self):
        identity = mock.Mock(return_value={"pid": 42})
        for flag, remote, scorer in ((None, False, True), (False, False, True),
                                     (True, True, True), (True, False, False),
                                     (True, False, True)):
            with self.subTest(flag=flag, remote=remote, scorer=scorer):
                identity.reset_mock()
                owner = best_of_n.cohort_owner_for_launch(
                    {"execution_effort": "high", "best_of_n": flag},
                    remote_selected=remote, scorer_available=scorer,
                    pid=42, identity_observer=identity)
                if flag is True and not remote and scorer:
                    self.assertEqual({"pid": 42, "process_identity": {"pid": 42}}, owner)
                    identity.assert_called_once_with(42)
                else:
                    self.assertIsNone(owner)
                    identity.assert_not_called()


class BoundedLaunchCountTest(unittest.TestCase):
    def test_ordinary_target_always_launches_one(self):
        self.assertEqual(1, best_of_n.bounded_launch_count(1, capacity=0))
        self.assertEqual(1, best_of_n.bounded_launch_count(1, capacity=10))

    def test_capacity_caps_the_target(self):
        self.assertEqual(3, best_of_n.bounded_launch_count(5, capacity=2))

    def test_ample_capacity_reaches_the_target(self):
        self.assertEqual(5, best_of_n.bounded_launch_count(5, capacity=10))

    def test_zero_capacity_still_launches_the_primary_candidate(self):
        self.assertEqual(1, best_of_n.bounded_launch_count(3, capacity=0))


class CandidateIdentityTest(unittest.TestCase):
    def test_fields_are_derived_and_distinct_per_ordinal(self):
        first = best_of_n.candidate_identity("run123", 1)
        second = best_of_n.candidate_identity("run123", 2)
        self.assertNotEqual(first.candidate_id, second.candidate_id)
        self.assertNotEqual(first.branch_name, second.branch_name)
        self.assertNotEqual(first.run_dir_name, second.run_dir_name)
        self.assertIn("run123", first.candidate_id)
        self.assertTrue(first.branch_name.startswith("agentos/"))

    def test_deterministic_for_the_same_inputs(self):
        self.assertEqual(
            best_of_n.candidate_identity("run123", 2),
            best_of_n.candidate_identity("run123", 2))

    def test_rejects_non_positive_ordinal(self):
        with self.assertRaises(ValueError):
            best_of_n.candidate_identity("run123", 0)


class InspectCandidateTest(unittest.TestCase):
    def test_valid_candidate(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="succeeded", base_commit="abc",
            observed_base_ancestor=True, writable_paths=["src/"],
            changed_paths=["src/a.py"])
        self.assertTrue(inspection.valid)
        self.assertEqual((), inspection.reasons)

    def test_executor_failure_is_invalid(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="failed", base_commit="abc",
            observed_base_ancestor=True, writable_paths=["src/"],
            changed_paths=[])
        self.assertFalse(inspection.valid)
        self.assertIn("executor_outcome:failed", inspection.reasons)

    def test_unconfirmed_base_identity_is_invalid(self):
        for ancestor in (False, None):
            inspection = best_of_n.inspect_candidate(
                1, executor_outcome="succeeded", base_commit="abc",
                observed_base_ancestor=ancestor, writable_paths=["src/"],
                changed_paths=["src/a.py"])
            self.assertFalse(inspection.valid)
            self.assertIn("base_identity_unconfirmed", inspection.reasons)

    def test_changed_path_outside_writable_scope_is_invalid(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="succeeded", base_commit="abc",
            observed_base_ancestor=True, writable_paths=["src/"],
            changed_paths=["src/a.py", "secrets/keys.txt"])
        self.assertFalse(inspection.valid)
        self.assertIn("authority_bounds_violation", inspection.reasons)

    def test_unobserved_changed_paths_is_invalid(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="succeeded", base_commit="abc",
            observed_base_ancestor=True, writable_paths=["src/"],
            changed_paths=None)
        self.assertFalse(inspection.valid)
        self.assertIn("authority_bounds_unobserved", inspection.reasons)

    def test_empty_writable_paths_permits_no_changes(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="succeeded", base_commit="abc",
            observed_base_ancestor=True, writable_paths=[], changed_paths=[])
        self.assertTrue(inspection.valid)

    def test_empty_writable_paths_rejects_any_change(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="succeeded", base_commit="abc",
            observed_base_ancestor=True, writable_paths=[],
            changed_paths=["a.py"])
        self.assertFalse(inspection.valid)
        self.assertIn("authority_bounds_violation", inspection.reasons)

    def test_multiple_reasons_all_recorded(self):
        inspection = best_of_n.inspect_candidate(
            1, executor_outcome="failed", base_commit="abc",
            observed_base_ancestor=False, writable_paths=["src/"],
            changed_paths=None)
        self.assertFalse(inspection.valid)
        self.assertEqual(3, len(inspection.reasons))


class CriterionPromptTest(unittest.TestCase):
    def test_context_and_evidence_precede_the_criterion(self):
        prompt = best_of_n.build_criterion_prompt(
            mission_context="MISSION-CONTEXT", candidate_evidence="EVIDENCE",
            criterion="tests pass")
        self.assertLess(prompt.index("MISSION-CONTEXT"), prompt.index("EVIDENCE"))
        self.assertLess(prompt.index("EVIDENCE"), prompt.index("tests pass"))

    def test_same_context_and_evidence_share_a_prefix_across_criteria(self):
        one = best_of_n.build_criterion_prompt(
            mission_context="MISSION-CONTEXT", candidate_evidence="EVIDENCE-A",
            criterion="tests pass")
        two = best_of_n.build_criterion_prompt(
            mission_context="MISSION-CONTEXT", candidate_evidence="EVIDENCE-A",
            criterion="docs updated")
        common_prefix_length = min(
            one.index("EVIDENCE-A") + len("EVIDENCE-A"),
            two.index("EVIDENCE-A") + len("EVIDENCE-A"))
        self.assertEqual(
            one[:common_prefix_length], two[:common_prefix_length])
        self.assertNotEqual(one, two)


class ScoreCandidateTest(unittest.TestCase):
    def test_calls_scorer_once_per_criterion_in_order(self):
        scorer = _SequencedScorer([0.2, 0.8])
        scores = best_of_n.score_candidate(
            scorer,
            prompt_builder=lambda criterion: f"prompt-for-{criterion}",
            success_criteria=["alpha", "beta"])
        self.assertEqual({"alpha": 0.2, "beta": 0.8}, scores)
        self.assertEqual(["prompt-for-alpha", "prompt-for-beta"], scorer.prompts)


class MeanCriterionScoreTest(unittest.TestCase):
    def test_mean_of_finite_scores(self):
        self.assertAlmostEqual(
            0.5, best_of_n.mean_criterion_score({"a": 0.0, "b": 1.0}))

    def test_empty_scores_is_none(self):
        self.assertIsNone(best_of_n.mean_criterion_score({}))

    def test_non_finite_mean_is_none(self):
        self.assertIsNone(
            best_of_n.mean_criterion_score({"a": math.nan, "b": 1.0}))
        self.assertIsNone(
            best_of_n.mean_criterion_score({"a": math.inf, "b": 1.0}))


class SelectWinnerTest(unittest.TestCase):
    def test_single_valid_candidate_never_calls_the_scorer(self):
        scorer = _FailingScorer(fail_after=0)
        result = best_of_n.select_winner(
            [3], scorer=scorer, success_criteria=["a"],
            prompt_builder_for=lambda ordinal: (lambda criterion: "prompt"))
        self.assertEqual(3, result.selected_ordinal)
        self.assertFalse(result.scorer_degraded)
        self.assertEqual(0, scorer.calls)

    def test_highest_mean_score_wins(self):
        scores_by_ordinal = {1: [0.1, 0.2], 2: [0.9, 0.9]}

        def prompt_builder_for(ordinal):
            return lambda criterion: f"ordinal={ordinal} criterion={criterion}"

        class _ByOrdinalScorer:
            def score(self, prompt):
                ordinal = int(prompt.split("ordinal=")[1].split(" ")[0])
                return SimpleNamespace(
                    expected_score=scores_by_ordinal[ordinal].pop(0))

        result = best_of_n.select_winner(
            [1, 2], scorer=_ByOrdinalScorer(), success_criteria=["a", "b"],
            prompt_builder_for=prompt_builder_for)
        self.assertEqual(2, result.selected_ordinal)
        self.assertFalse(result.scorer_degraded)
        self.assertEqual(2, len(result.scored))

    def test_tie_breaks_to_the_lowest_ordinal(self):
        class _TiedScorer:
            def score(self, prompt):
                return SimpleNamespace(expected_score=0.5)

        result = best_of_n.select_winner(
            [3, 1, 2], scorer=_TiedScorer(), success_criteria=["a"],
            prompt_builder_for=lambda ordinal: (lambda criterion: "prompt"))
        self.assertEqual(1, result.selected_ordinal)

    def test_scorer_failure_falls_back_to_first_ordinal_and_is_degraded(self):
        result = best_of_n.select_winner(
            [5, 2], scorer=_FailingScorer(fail_after=0),
            success_criteria=["a"],
            prompt_builder_for=lambda ordinal: (lambda criterion: "prompt"))
        self.assertEqual(2, result.selected_ordinal)
        self.assertTrue(result.scorer_degraded)
        self.assertEqual(
            best_of_n.SCORER_FAILED_DEGRADATION, result.degradation)

    def test_all_non_finite_means_falls_back_to_first_ordinal(self):
        class _NanScorer:
            def score(self, prompt):
                return SimpleNamespace(expected_score=math.nan)

        result = best_of_n.select_winner(
            [4, 2], scorer=_NanScorer(), success_criteria=["a"],
            prompt_builder_for=lambda ordinal: (lambda criterion: "prompt"))
        self.assertEqual(2, result.selected_ordinal)
        self.assertTrue(result.scorer_degraded)

    def test_zero_valid_candidates(self):
        result = best_of_n.select_winner(
            [], scorer=_FailingScorer(), success_criteria=["a"],
            prompt_builder_for=lambda ordinal: (lambda criterion: "prompt"))
        self.assertIsNone(result.selected_ordinal)
        self.assertTrue(result.zero_valid)


class CleanupPlanTest(unittest.TestCase):
    def test_excludes_only_the_selected_ordinal(self):
        self.assertEqual((1, 3), best_of_n.cleanup_plan([1, 2, 3], 2))

    def test_none_selected_cleans_up_everything(self):
        self.assertEqual((1, 2, 3), best_of_n.cleanup_plan([1, 2, 3], None))


class OutcomeAttributionTest(unittest.TestCase):
    def test_discarded_candidate_is_unknown_with_a_reason(self):
        attribution = best_of_n.outcome_attribution(
            selected=False, observed_success=True)
        self.assertEqual("unknown", attribution["pass_at_1"])
        self.assertEqual("unknown", attribution["oracle_success"])
        self.assertEqual(best_of_n.UNKNOWN_OUTCOME_REASON, attribution["reason"])

    def test_selected_candidate_reports_observed_success(self):
        attribution = best_of_n.outcome_attribution(
            selected=True, observed_success=True)
        self.assertEqual("succeeded", attribution["pass_at_1"])
        self.assertEqual("succeeded", attribution["oracle_success"])
        self.assertNotIn("reason", attribution)

    def test_selected_candidate_reports_observed_failure(self):
        attribution = best_of_n.outcome_attribution(
            selected=True, observed_success=False)
        self.assertEqual("failed", attribution["pass_at_1"])

    def test_selected_candidate_not_yet_observed_is_unknown(self):
        attribution = best_of_n.outcome_attribution(
            selected=True, observed_success=None)
        self.assertEqual("unknown", attribution["pass_at_1"])
        self.assertIn("reason", attribution)


class CohortInterruptedTest(unittest.TestCase):
    def test_genuine_terminal_outcomes_are_not_interrupted(self):
        self.assertFalse(best_of_n.cohort_interrupted(
            {1: "succeeded", 2: "failed", 3: "succeeded"}))

    def test_any_none_outcome_is_interrupted_for_n_greater_than_1(self):
        self.assertTrue(best_of_n.cohort_interrupted(
            {1: "succeeded", 2: None, 3: "succeeded"}))

    def test_single_candidate_interruption(self):
        self.assertTrue(best_of_n.cohort_interrupted({1: None}))

    def test_empty_outcomes_is_not_interrupted(self):
        self.assertFalse(best_of_n.cohort_interrupted({}))


class CancellationTargetsTest(unittest.TestCase):
    def test_kills_the_only_launched_candidate(self):
        self.assertEqual((1,), best_of_n.cancellation_targets([1]))

    def test_kills_every_launched_candidate_for_n_greater_than_1(self):
        self.assertEqual((1, 2, 3), best_of_n.cancellation_targets([1, 2, 3]))

    def test_no_launched_candidates_kills_nothing(self):
        self.assertEqual((), best_of_n.cancellation_targets([]))


class CohortInterruptedExceptionTest(unittest.TestCase):
    def test_carries_the_interrupted_ordinal(self):
        exc = best_of_n.CohortInterrupted(2)
        self.assertEqual(2, exc.ordinal)
        self.assertIn("2", str(exc))


class CohortOwnerTest(unittest.TestCase):
    def test_owner_record_requires_matching_observed_pid(self):
        owner = best_of_n.cohort_owner_process(
            42, lambda pid: {"pid": pid, "started_at": "1"})
        self.assertEqual(owner["pid"], 42)
        self.assertTrue(best_of_n.cohort_owner_alive(
            {"owner_process": owner}, lambda pid, identity: pid == 42))
        self.assertFalse(best_of_n.cohort_owner_alive(
            {"owner_process": owner}, lambda pid, identity: False))
        self.assertIsNone(best_of_n.cohort_owner_process(
            42, lambda pid: {"pid": 41}))

    def test_reconcile_never_cleans_a_live_owner_cohort(self):
        launched = SimpleNamespace(payload={
            "kind": "best_of_n.cohort_launched",
            "mission_id": "mission-1",
            "run_id": "run-1",
            "owner_process": {
                "pid": 42,
                "process_identity": {"pid": 42, "started_at": "1"},
            },
            "candidates": [{
                "ordinal": 1,
                "repository_root": "/must/not/be/inspected",
                "run_dir_name": "run-1-c1",
                "branch_name": "agentos/run-1-c1",
            }],
        })

        class FakeGraph:
            def events_matching(self, *, kind, limit):
                return [launched] if kind == "best_of_n.cohort_launched" else []

            def put_node(self, *args, **kwargs):
                raise AssertionError("live owner cohort must not be resolved")

        service = object.__new__(MissionService)
        service.graph = FakeGraph()
        with mock.patch(
            "agentos.service.identity_still_matches", return_value=True,
        ):
            findings = service._reconcile_orphaned_cohorts()
        self.assertEqual(findings, [{
            "run": "run-1", "mission": "mission-1",
            "action": "best_of_n_cohort_owner_alive",
        }])


class BuildCohortEvidenceTest(unittest.TestCase):
    def _candidates(self):
        return [
            {"ordinal": 1, "candidate_id": "run-c1",
             "branch_name": "agentos/run-c1", "run_dir_name": "run-c1"},
            {"ordinal": 2, "candidate_id": "run-c2",
             "branch_name": "agentos/run-c2", "run_dir_name": "run-c2"},
        ]

    def test_records_every_required_field(self):
        selection = best_of_n.SelectionResult(
            selected_ordinal=1,
            scored=(best_of_n.ScoredCandidate(1, {"a": 1.0}, 1.0),
                    best_of_n.ScoredCandidate(2, {"a": 0.5}, 0.5)),
            scorer_degraded=False, degradation=None, zero_valid=False)
        evidence = best_of_n.build_cohort_evidence(
            target=3, candidates=self._candidates(),
            completed_ordinals=[1, 2], degradations=["candidate_2_slow"],
            selection=selection,
            cleanup_results={2: {"cleaned": True}},
            observed_success=True,
        )
        self.assertEqual(3, evidence["target"])
        self.assertEqual(2, evidence["launched"])
        self.assertEqual(2, evidence["completed"])
        self.assertEqual(self._candidates(), evidence["candidates"])
        self.assertIn("candidate_2_slow", evidence["degradations"])
        self.assertEqual(1.0, evidence["criterion_scores"]["1"]["a"])
        self.assertEqual(1, evidence["selected_ordinal"])
        self.assertFalse(evidence["scorer_degraded"])
        self.assertEqual({"cleaned": True}, evidence["cleanup_results"]["2"])
        self.assertEqual(
            "succeeded", evidence["outcome_attribution"]["1"]["pass_at_1"])
        self.assertEqual(
            "unknown", evidence["outcome_attribution"]["2"]["pass_at_1"])

    def test_never_carries_any_credential_shaped_key(self):
        selection = best_of_n.SelectionResult(1, (), False, None, False)
        evidence = best_of_n.build_cohort_evidence(
            target=1, candidates=self._candidates()[:1],
            completed_ordinals=[1], degradations=[], selection=selection,
            cleanup_results={}, observed_success=True,
        )
        blob = repr(evidence).lower()
        for forbidden in ("credential", "password", "secret", "token", "api_key"):
            self.assertNotIn(forbidden, blob)

    def test_selection_degradation_is_folded_into_degradations(self):
        selection = best_of_n.SelectionResult(
            1, (), True, best_of_n.SCORER_FAILED_DEGRADATION, False)
        evidence = best_of_n.build_cohort_evidence(
            target=3, candidates=self._candidates(), completed_ordinals=[1, 2],
            degradations=[], selection=selection, cleanup_results={},
            observed_success=None,
        )
        self.assertIn(
            best_of_n.SCORER_FAILED_DEGRADATION, evidence["degradations"])
        self.assertTrue(evidence["scorer_degraded"])


if __name__ == "__main__":
    unittest.main()
