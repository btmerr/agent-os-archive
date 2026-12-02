"""Pure inline fixtures; no provider calls, subprocesses or durable state."""

import copy
import unittest

from agentos.maintenance_ci import classify_test_failures, rank_ci_opportunities


def run(name, runner=120, wall=60):
    return {"run_id": name, "workflow_id": "ci", "source_ref": "log/" + name,
            "runner_seconds": runner, "wall_seconds": wall}


def opportunity(name, ids, runner=0.5, wall=0.25):
    return {"opportunity_id": name, "run_ids": ids, "evidence_refs": ["proposal/" + name],
            "runner_savings_fraction": runner, "wall_savings_fraction": wall}


def observation(name, outcome, *, tree="abc", environment="env1", kind="assertion"):
    return {"run_id": name, "source_tree": tree, "environment": environment,
            "test_id": "tests.test_example.Test.test_a", "outcome": outcome,
            "failure_kind": kind, "source_ref": "log/" + name}


class MaintenanceCITests(unittest.TestCase):
    def test_rank_separates_resource_and_wall_time_and_allocates_once(self):
        report = rank_ci_opportunities([run("a"), run("b")], [
            opportunity("small", ["a"], runner=0.25),
            opportunity("large", ["a", "b"]),
        ], window_days=2)
        self.assertEqual(report["baseline"]["executions_per_day"], 1)
        self.assertEqual(report["baseline"]["runner_minutes_per_day"], 2)
        self.assertEqual(report["baseline"]["wall_minutes_per_day"], 1)
        large, small = report["opportunities"]
        self.assertEqual(large["opportunity_id"], "large")
        self.assertEqual(small["excluded_overlap_run_ids"], ["a"])
        self.assertEqual(small["runner_minutes_saved_per_day"], 0)
        self.assertEqual(report["estimated_runner_minutes_saved_per_day"], 1)
        self.assertEqual(report["estimated_wall_minutes_saved_per_day"], .25)

    def test_missing_duration_is_visible_not_extrapolated(self):
        report = rank_ci_opportunities([run("a"), run("b", None, None)], [
            opportunity("one", ["a", "b"])], window_days=1)
        base = report["opportunities"][0]["baseline"]
        self.assertEqual(base["runner_coverage"], .5)
        self.assertIsNone(base["runner_minutes_per_day"])
        self.assertEqual(base["observed_runner_minutes_per_day"], 2)
        candidate = report["opportunities"][0]
        self.assertEqual(candidate["ranking_status"], "unranked_missing_runner_timing")
        self.assertIsNone(candidate["runner_minutes_saved_per_day"])
        self.assertEqual(candidate["observed_runner_savings_lower_bound_minutes_per_day"], 1)
        self.assertIsNone(report["estimated_runner_minutes_saved_per_day"])
        self.assertEqual(report["opportunities"][0]["confidence"], "requires_validation")

    def test_all_unknown_is_unranked_not_zero_savings(self):
        report = rank_ci_opportunities([run("a", None, None)], [opportunity("unknown", ["a"])], window_days=1)
        baseline, candidate = report["baseline"], report["opportunities"][0]
        for metric in ("runner", "wall"):
            self.assertEqual(baseline[metric + "_coverage"], 0)
            self.assertIsNone(baseline[metric + "_minutes_per_day"])
            self.assertIsNone(baseline["observed_" + metric + "_minutes_per_day"])
            self.assertIsNone(candidate[metric + "_minutes_saved_per_day"])
            self.assertIsNone(candidate["observed_" + metric + "_savings_lower_bound_minutes_per_day"])
            self.assertIsNone(report["estimated_" + metric + "_minutes_saved_per_day"])
        self.assertEqual(candidate["ranking_status"], "unranked_missing_runner_timing")

    def test_runner_and_wall_missingness_are_independent(self):
        report = rank_ci_opportunities([run("a", None, 60), run("b", 120, None)], [
            opportunity("unknown", ["a"]), opportunity("known", ["b"])], window_days=1)
        known, unknown = report["opportunities"]
        self.assertEqual(known["opportunity_id"], "known")
        self.assertEqual(known["ranking_status"], "ranked")
        self.assertEqual(known["runner_minutes_saved_per_day"], 1)
        self.assertIsNone(known["wall_minutes_saved_per_day"])
        self.assertIsNone(unknown["runner_minutes_saved_per_day"])
        self.assertEqual(unknown["wall_minutes_saved_per_day"], .25)

    def test_ci_deterministic_and_nonmutating(self):
        runs, proposals = [run("b"), run("a")], [opportunity("b", ["b"]), opportunity("a", ["a"])]
        before = copy.deepcopy((runs, proposals))
        first = rank_ci_opportunities(runs, proposals, window_days=1)
        second = rank_ci_opportunities(list(reversed(runs)), list(reversed(proposals)), window_days=1)
        self.assertEqual(first, second)
        self.assertEqual((runs, proposals), before)

    def test_invalid_economics_rejected(self):
        for value in (True, "12", -1, float("nan"), float("inf"), 10 ** 1000):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                rank_ci_opportunities([run("a", value)], [], window_days=1)
        for days in (0, -1, True, "2"):
            with self.subTest(days=days), self.assertRaises(ValueError):
                rank_ci_opportunities([], [], window_days=days)
        for proposal in (opportunity("x", ["missing"]), opportunity("x", ["a", "a"]),
                         opportunity("x", ["a"], runner=1.1)):
            with self.assertRaises(ValueError):
                rank_ci_opportunities([run("a")], [proposal], window_days=1)
        with self.assertRaises(ValueError):
            rank_ci_opportunities([run("a"), run("a")], [], window_days=1)
        with self.assertRaises(ValueError):
            rank_ci_opportunities([run("a", 1e308), run("b", 1e308)], [], window_days=1)
        with self.assertRaises(ValueError):
            rank_ci_opportunities([run("a")], [], window_days=5e-324)

    def test_only_equivalent_mixed_assertion_outcomes_are_flaky_candidates(self):
        records = [observation("a", "pass"), observation("b", "fail"),
                   observation("c", "fail", tree="other"),
                   observation("d", "pass", environment="other")]
        groups = classify_test_failures(records)["groups"]
        self.assertEqual([row["classification"] for row in groups],
                         ["flaky_candidate", "no_failure", "consistent_test_failure"])
        proposal = groups[0]["repair_proposal"]
        self.assertEqual(proposal["frozen_scope"]["source_tree"], "abc")
        self.assertEqual(proposal["source_refs"], ["log/a", "log/b"])
        self.assertTrue(proposal["requires_root_cause_evidence"])

    def test_infrastructure_and_unknown_causes_never_become_flaky(self):
        for kinds, expected in [(["infrastructure"], "infrastructure_failure"),
                                (["assertion", "infrastructure"], "unknown"),
                                (["unknown"], "unknown"), (["code_defect"], "unknown")]:
            records = [observation("pass", "pass")]
            records += [observation(str(i), "fail", kind=kind) for i, kind in enumerate(kinds)]
            self.assertEqual(classify_test_failures(records)["groups"][0]["classification"], expected)
        row = classify_test_failures([observation("a", "fail", kind="code_defect")])["groups"][0]
        self.assertEqual(row["classification"], "code_defect_candidate")

    def test_failure_observations_keep_evidence_and_reject_duplicates(self):
        records = [observation("a", "fail"), observation("b", "pass")]
        self.assertEqual(classify_test_failures(records), classify_test_failures(list(reversed(records))))
        with self.assertRaises(ValueError):
            classify_test_failures([records[0], records[0]])
        for key in ("source_ref", "source_tree", "environment", "test_id"):
            record = dict(records[0], **{key: ""})
            with self.subTest(key=key), self.assertRaises(ValueError):
                classify_test_failures([record])


if __name__ == "__main__":
    unittest.main()
