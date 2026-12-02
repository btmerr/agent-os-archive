import json
import unittest

try:
    from factories import transition_event_row as transition
except ImportError:  # service verification imports as tests.<module>
    from tests.factories import transition_event_row as transition

from agentos.advisory_analytics import (
    SPEC_SHAPE_REFERENCE,
    approval_risk_cohorts,
    engine_signal_drift,
    respin_cause_analytics,
    retry_economics,
    spec_shape_evidence,
    spec_shape_outcomes,
    stage_eta,
)


def mission(mid, state, *, mission_class="bounded-fix", engine="codex",
            paths=None, goal="Fix the bounded defect", epoch=1):
    payload = {
        "goal": goal,
        "mission_class": mission_class,
        "writable_paths": paths if paths is not None else ["agentos/a.py"],
        "engine": engine,
    }
    return {
        "epoch": epoch, "mission_id": mid, "final_state": state,
        "mission_class": mission_class, "execution_engine": engine,
        "goal": goal, "payload_json": json.dumps(payload),
    }


def approval(mid, *, hits=0, epoch=1):
    return {
        "epoch": epoch, "decision_id": f"d-{mid}", "mission_id": mid,
        "decision_kind": "approval", "choice": "approve",
        "answered_at": "2026-08-20T01:00:00Z",
        "payload_json": json.dumps({
            "evidence_pack": {"prior_art": [{} for _ in range(hits)]}
        }),
    }


class ApprovalRiskCohortsTest(unittest.TestCase):
    def test_terminal_labels_are_not_features_and_low_samples_stay_null(self):
        states = [
            "MERGED", "ALREADY_SATISFIED", "MERGED", "CANCELLED", "MERGED",
            "FAILED", "RECOVERY_REQUIRED", "RUNNING",
        ]
        missions = [mission(f"m{i}", state) for i, state in enumerate(states)]
        decisions = [approval(f"m{i}") for i in range(len(states))]
        report = approval_risk_cohorts(missions, decisions, [], [])
        self.assertTrue(report["advisory_only"])
        self.assertFalse(report["individual_predictions"])
        self.assertFalse(report["may_gate"])
        self.assertNotIn("final_state", report["feature_names"])
        cohort = next(item for item in report["cohorts"]
                      if item["feature"] == "mission_class")
        self.assertEqual(cohort["known_terminal_count"], 5)
        self.assertEqual(cohort["success_rate"], 0.8)
        self.assertIsNotNone(cohort["success_rate_interval"])
        self.assertEqual(cohort["unsettled_by_state"]["FAILED"], 1)
        self.assertEqual(cohort["active_or_other_count"], 1)
        serialized = json.dumps(report)
        self.assertNotIn("individual_score", serialized)

    def test_four_known_outcomes_do_not_produce_rate(self):
        states = ["MERGED", "MERGED", "CANCELLED", "MERGED"]
        report = approval_risk_cohorts(
            [mission(f"m{i}", state) for i, state in enumerate(states)],
            [approval(f"m{i}") for i in range(4)], [], [])
        cohort = next(item for item in report["cohorts"]
                      if item["feature"] == "execution_engine")
        self.assertIsNone(cohort["success_rate"])
        self.assertIsNone(cohort["success_rate_interval"])
        self.assertFalse(cohort["estimate_available"])

    def test_post_approval_run_and_review_facts_cannot_change_features(self):
        missions = [mission(f"m{i}", "MERGED", engine="codex") for i in range(5)]
        decisions = [approval(f"m{i}", hits=2) for i in range(5)]
        runs = [{
            "epoch": 1, "run_id": f"r{i}", "mission_id": f"m{i}",
            "created_at": "2026-08-20T02:00:00Z", "engine": "claude",
            "payload_json": "{}",
        } for i in range(5)]
        reviews = [{
            "epoch": 1, "review_id": f"v{i}", "mission_id": f"m{i}",
            "approve": 0, "payload_json": json.dumps({"approve": False}),
        } for i in range(5)]
        report = approval_risk_cohorts(missions, decisions, runs, reviews)
        engines = {item["value"] for item in report["cohorts"]
                   if item["feature"] == "execution_engine"}
        self.assertEqual(engines, {"codex"})
        self.assertEqual(report["excluded_evidence"]["post_approval_run_rows"], 5)
        self.assertEqual(report["excluded_evidence"]["review_rows"], 5)


class StageEtaTest(unittest.TestCase):
    def test_raw_samples_use_mart_names_and_minimum_sample(self):
        rows = [
            {"mission_class": "bounded-fix", "stage": "verification",
             "duration_seconds": value}
            for value in [1, 2, 3, 4, 10]
        ] + [
            {"mission_class": "adapter", "stage": "review",
             "duration_seconds": value}
            for value in [1, 2, 3, 4]
        ]
        report = stage_eta(rows)
        estimates = {(row["mission_class"], row["stage"]): row
                     for row in report["estimates"]}
        valid = estimates[("bounded-fix", "verification")]
        self.assertEqual(valid["sample_count"], 5)
        self.assertEqual(valid["p50_seconds"], 3.0)
        self.assertEqual(valid["p90_seconds"], 10.0)
        low = estimates[("adapter", "review")]
        self.assertIsNone(low["p50_seconds"])
        self.assertIsNone(low["p90_seconds"])

    def test_valid_summary_rows_pass_through(self):
        report = stage_eta([{
            "mission_class": "graph-module", "stage": "engine_compute",
            "sample_count": 7, "p50_seconds": 20, "p90_seconds": 70,
        }])
        estimate = report["estimates"][0]
        self.assertTrue(estimate["estimate_available"])
        self.assertEqual(estimate["p90_seconds"], 70.0)


class EngineSignalDriftTest(unittest.TestCase):
    def test_explicit_equal_windows_and_valid_canary_attempts(self):
        rows = []
        for window, passed_values in (
            ("previous", [True, True, False, True]),
            ("current", [True, False, False, True]),
        ):
            rows.extend({
                "window": window, "window_seconds": 3600,
                "event_kind": "engine.canary", "engine": "codex",
                "payload_json": json.dumps({"passed": passed}),
            } for passed in passed_values)
        report = engine_signal_drift(rows)
        comparison = report["comparisons"][0]
        self.assertTrue(comparison["equal_windows"])
        self.assertEqual(comparison["previous"]["signal_rate"], 0.25)
        self.assertEqual(comparison["current"]["signal_rate"], 0.5)
        self.assertEqual(comparison["rate_delta"], 0.25)
        self.assertNotIn("alert", comparison)
        self.assertNotIn("verdict", comparison)

    def test_quota_signal_without_attempt_denominator_stays_null(self):
        rows = [{
            "window": window, "window_seconds": 3600,
            "signal_kind": "quota", "engine": "grok",
            "payload_json": json.dumps({"kind": "engine.quota"}),
        } for window in ("current", "previous")]
        comparison = engine_signal_drift(rows)["comparisons"][0]
        self.assertIsNone(comparison["current"]["signal_rate"])
        self.assertIsNone(comparison["previous"]["signal_rate"])
        self.assertIsNone(comparison["rate_delta"])
        self.assertFalse(comparison["comparison_available"])

    def test_unequal_or_unlabeled_windows_are_not_compared(self):
        rows = [
            {"window": "current", "window_seconds": 3600,
             "signal_kind": "quota", "engine": "grok",
             "attempt_count": 10, "signal_count": 2},
            {"window": "previous", "window_seconds": 7200,
             "signal_kind": "quota", "engine": "grok",
             "attempt_count": 10, "signal_count": 1},
            {"window_seconds": 3600, "signal_kind": "quota", "engine": "grok",
             "attempt_count": 10, "signal_count": 1},
        ]
        report = engine_signal_drift(rows)
        comparison = report["comparisons"][0]
        self.assertFalse(comparison["equal_windows"])
        self.assertIsNone(comparison["rate_delta"])
        self.assertEqual(report["ignored_row_count"], 1)


class RespinCauseAnalyticsTest(unittest.TestCase):
    @staticmethod
    def _respin(mid, seq, cause=None, *, at="2026-08-20T01:00:00Z"):
        row = transition(mid, seq, "CANCELLED", "cancel", prior="DRAFT_READY")
        row["created_at"] = at
        payload = json.loads(row["payload_json"])
        payload["detail"] = {"superseded_by": f"successor-{mid}"}
        if cause is not None:
            payload["detail"]["respin_cause"] = cause
        row["payload_json"] = json.dumps(payload)
        return row

    def test_causes_rank_within_utc_week_and_untagged_stays_separate(self):
        rows = [
            self._respin("m1", 1, "base_moved"),
            self._respin("m2", 2, "base_moved"),
            self._respin("m3", 3, "owner_pivot"),
            self._respin("m4", 4),
            self._respin("m5", 5, "policy_block",
                         at="2026-08-27T01:00:00-07:00"),
            transition("ordinary", 6, "CANCELLED", "cancel",
                       prior="SPEC_READY"),
        ]
        report = respin_cause_analytics(rows)
        self.assertTrue(report["advisory_only"])
        self.assertFalse(report["may_gate"])
        self.assertEqual(report["untagged_supersession_count"], 1)
        self.assertEqual(report["weeks"], [
            {"utc_week": "2026-W34", "causes": [
                {"rank": 1, "tag": "base_moved", "count": 2},
                {"rank": 2, "tag": "owner_pivot", "count": 1},
            ]},
            {"utc_week": "2026-W35", "causes": [
                {"rank": 1, "tag": "policy_block", "count": 1},
            ]},
        ])


class SpecShapeCohortsTest(unittest.TestCase):
    def _mission_with_spec(self, mid, state, *, goal, **spec):
        row = mission(mid, state, goal=goal)
        payload = json.loads(row["payload_json"])
        payload.update(spec)
        row["payload_json"] = json.dumps(payload)
        return row

    def test_spec_shape_features_band_correctly(self):
        rows = [self._mission_with_spec(
            "m0", "MERGED",
            goal="Fix the defect; run python3 -m unittest tests.test_graph",
            success_criteria=["a passes", "b passes", "c passes"],
            excluded_scope=["docs/"])]
        report = approval_risk_cohorts(rows, [approval("m0")], [], [])
        values = {(row["feature"], row["value"])
                  for row in report["cohorts"]}
        self.assertIn(("success_criteria_count", "3_5"), values)
        self.assertIn(("names_focused_tests", "yes"), values)
        self.assertIn(("declares_excluded_scope", "yes"), values)

    def test_first_pass_label_needs_failure_keys_and_counts(self):
        rows = [mission(f"m{i}", "MERGED") for i in range(5)]
        decisions = [approval(f"m{i}") for i in range(5)]
        unlabeled = approval_risk_cohorts(rows, decisions, [], [])
        self.assertFalse(unlabeled["first_pass_labeled"])
        self.assertIsNone(unlabeled["cohorts"][0]["first_pass_rate"])

        labeled = approval_risk_cohorts(
            rows, decisions, [], [],
            failure_mission_keys=frozenset({(1, "m0"), (1, "m1")}))
        self.assertTrue(labeled["first_pass_labeled"])
        cohort = next(item for item in labeled["cohorts"]
                      if item["feature"] == "mission_class")
        self.assertEqual(cohort["first_pass_count"], 3)
        self.assertEqual(cohort["first_pass_rate"], 0.6)


def shaped_mission(mid, state, *, criteria=None, goal_chars=None):
    """A settled mission row with a controlled spec shape."""
    payload = {"goal": "g" * goal_chars if goal_chars else "Fix the defect"}
    if criteria is not None:
        payload["success_criteria"] = [f"criterion {i}" for i in range(criteria)]
    return {
        "epoch": 1, "mission_id": mid, "final_state": state,
        "payload_json": json.dumps(payload),
    }


def run_row(mid, rid, *, prepared=False, wall=None):
    return {
        "epoch": 1, "mission_id": mid, "run_id": rid,
        "prepared_candidate": prepared, "wall_time_seconds": wall,
    }


def calibrated_shape_fixture():
    """Graph-history rows whose merge rates land within one percentage
    point of the calibrated SPEC_SHAPE_REFERENCE for both dimensions."""
    missions, runs = [], []

    def cohort(prefix, merged, cancelled, **spec):
        for index in range(merged + cancelled):
            state = "MERGED" if index < merged else "CANCELLED"
            missions.append(
                shaped_mission(f"{prefix}{index}", state, **spec))

    cohort("c12-", 8, 1, criteria=2)      # 8/9  = 0.8889 ~ 0.889
    cohort("c35-", 10, 7, criteria=4)     # 10/17 = 0.5882 ~ 0.587
    cohort("c6p-", 3, 7, criteria=6)      # 3/10 = 0.3    = 0.300
    cohort("mid-", 9, 5, goal_chars=800)  # 9/14 = 0.6429 ~ 0.644
    cohort("big-", 2, 4, goal_chars=2400)  # 2/6 = 0.3333 ~ 0.339
    for index in range(10):
        mid = f"c6p-{index}"
        runs.append(run_row(mid, f"{mid}-prep", prepared=True))
        runs.append(run_row(mid, f"{mid}-r1", wall=600))
        runs.append(run_row(mid, f"{mid}-r2", wall=300))
    return missions, runs


class SpecShapeOutcomesTest(unittest.TestCase):
    def band(self, report, dimension, band):
        return next(row for row in report["bands"]
                    if row["dimension"] == dimension and row["band"] == band)

    def test_fixture_reproduces_calibrated_merge_rates_within_one_point(self):
        missions, runs = calibrated_shape_fixture()
        report = spec_shape_outcomes(missions, runs)
        self.assertTrue(report["advisory_only"])
        self.assertFalse(report["may_gate"])
        expected_settled = {
            ("success_criteria_count", "1_2"): 9,
            ("success_criteria_count", "3_5"): 17,
            ("success_criteria_count", "6_plus"): 10,
            ("spec_size", "500_to_1999_chars"): 14,
            ("spec_size", "2000_plus_chars"): 6,
        }
        for dimension, reference in (
            ("success_criteria_count",
             SPEC_SHAPE_REFERENCE["success_criteria_count"]),
            ("spec_size", SPEC_SHAPE_REFERENCE["spec_size"]),
        ):
            for band, rate in reference.items():
                row = self.band(report, dimension, band)
                self.assertTrue(row["estimate_available"], (dimension, band))
                self.assertEqual(
                    row["settled_count"],
                    expected_settled[(dimension, band)])
                self.assertLessEqual(
                    abs(row["merge_rate"] - rate), 0.01, (dimension, band))
                self.assertIn("additional_non_prepared_runs_mean", row)
                self.assertIn("observed_run_wall_time_p50_seconds", row)

    def test_run_economics_count_only_extra_non_prepared_runs(self):
        missions, runs = calibrated_shape_fixture()
        report = spec_shape_outcomes(missions, runs)
        low = self.band(report, "success_criteria_count", "6_plus")
        # One prepared run is excluded; the second real run is "additional".
        self.assertEqual(low["additional_non_prepared_runs_mean"], 1.0)
        self.assertEqual(low["observed_run_wall_time_p50_seconds"], 900.0)
        self.assertEqual(low["wall_time_sample_count"], 10)
        quiet = self.band(report, "success_criteria_count", "1_2")
        self.assertEqual(quiet["additional_non_prepared_runs_mean"], 0.0)
        self.assertIsNone(quiet["observed_run_wall_time_p50_seconds"])

    def test_unsettled_missions_never_enter_a_cohort(self):
        missions = [shaped_mission(f"m{i}", state, criteria=6)
                    for i, state in enumerate(
                        ["RUNNING", "FAILED", "RECOVERY_REQUIRED"])]
        report = spec_shape_outcomes(missions, [])
        self.assertEqual(report["settled_mission_count"], 0)
        self.assertEqual(report["unsettled_mission_count"], 3)
        self.assertEqual(report["bands"], [])

    def test_below_minimum_settled_sample_reports_insufficient_history(self):
        missions = [shaped_mission(f"m{i}", "MERGED", criteria=6)
                    for i in range(4)]
        report = spec_shape_outcomes(missions, [])
        row = self.band(report, "success_criteria_count", "6_plus")
        self.assertFalse(row["estimate_available"])
        self.assertIsNone(row["merge_rate"])
        self.assertEqual(row["missing_reason"],
                         "fewer_than_5_settled_outcomes")


class SpecShapeWorkPathsTest(unittest.TestCase):
    """2026-10-30: the warning sat at 8 paths while the envelope says 6, and
    counted harness files the planner adds to every spec."""

    def shape(self, paths):
        from agentos.advisory_analytics import spec_shape_observation
        return spec_shape_observation({"goal": "g", "success_criteria": ["c"], "writable_paths": paths})

    def test_seven_work_files_are_low_and_harness_files_never_count(self):
        work = [f"agentos/m{i}.py" for i in range(7)]
        self.assertTrue(self.shape(work)["low_success_shape"])
        self.assertFalse(self.shape(work[:6])["low_success_shape"])
        harness = work[:5] + ["tools/slopcheck_baselines.json", "tests/gate_manifest.json"]
        observed = self.shape(harness)
        self.assertFalse(observed["low_success_shape"])
        self.assertEqual(observed["declared_writable_path_count"], 7)



class SpecShapeHarnessClauseTest(unittest.TestCase):
    """2026-11-04: the criteria and scope lines readiness binds itself pushed
    every focused spec into the low-success band."""

    def shape(self, criteria, scope=(), goal="g"):
        from agentos.advisory_analytics import spec_shape_observation
        return spec_shape_observation({"goal": goal, "success_criteria": list(criteria),
                                       "included_scope": list(scope),
                                       "writable_paths": ["agentos/a.py"]})

    def harness(self):
        from agentos import spec_gate
        return [f"{spec_gate.RATCHET_CLAUSE}.",
                spec_gate.HOST_PROOF_CLAUSE + "python3 -m unittest tests.test_memory",
                f"`python3 -m agentos.rule_registry --help` {spec_gate.CLI_SMOKE_CLAUSE}"]

    def test_readiness_clauses_never_count_as_criteria(self):
        planner = [f"criterion {i}" for i in range(4)]
        observed = self.shape(planner + self.harness())
        self.assertEqual(observed["success_criteria_count"], "3_5")
        self.assertFalse(observed["low_success_shape"])
        observed = self.shape([f"criterion {i}" for i in range(6)] + self.harness())
        self.assertEqual(observed["success_criteria_count"], "6_plus")
        self.assertTrue(observed["low_success_shape"])

    def test_readiness_clauses_never_count_toward_size(self):
        padding = [self.harness()[1] + " " + "x" * 300 for _ in range(3)]
        observed = self.shape(["criterion"], scope=padding, goal="g" * 1500)
        self.assertEqual(observed["spec_size"], "500_to_1999_chars")
        self.assertEqual(self.shape(["criterion"], scope=["y" * 600], goal="g" * 1500)["spec_size"],
                         "2000_plus_chars", "the planner's own text still counts")

    def test_only_readiness_wording_is_recognized(self):
        from agentos import spec_gate
        for clause in (*self.harness(), spec_gate.DIGEST_ADVANCE_CLAUSE,
                       spec_gate.NATIVE_RECAPTURE_CLAUSE,
                       spec_gate.LANE_REGISTRATION_CLAUSE + "test_a.",
                       spec_gate.ENTRY_POINT_CLAUSE + "`tools/x.py`) once on synthetic input."):
            self.assertTrue(spec_gate.harness_clause(clause), clause)
        for text in ("A test shows busy() omits queued jobs.", "", None,
                     "Existing tests in tests.test_structure_ratchet_lane are unchanged."):
            self.assertFalse(spec_gate.harness_clause(text), text)

class SpecShapeEvidenceTest(unittest.TestCase):
    LOW_PAYLOAD = {
        "goal": "x" * 2400,
        "success_criteria": [f"criterion {i}" for i in range(6)],
        "writable_paths": ["agentos/a.py"],
    }

    def test_low_band_evidence_carries_the_measured_merge_rate(self):
        missions, runs = calibrated_shape_fixture()
        evidence = spec_shape_evidence(
            self.LOW_PAYLOAD, spec_shape_outcomes(missions, runs))
        self.assertTrue(evidence["advisory_only"])
        self.assertFalse(evidence["may_gate"])
        self.assertTrue(evidence["low_success_shape"])
        criteria = evidence["success_criteria_count"]
        self.assertEqual(criteria["band"], "6_plus")
        self.assertTrue(criteria["history"]["estimate_available"])
        self.assertLessEqual(
            abs(criteria["history"]["merge_rate"]
                - SPEC_SHAPE_REFERENCE["success_criteria_count"]["6_plus"]),
            0.01)
        size = evidence["spec_size"]
        self.assertEqual(size["band"], "2000_plus_chars")
        self.assertLessEqual(
            abs(size["history"]["merge_rate"]
                - SPEC_SHAPE_REFERENCE["spec_size"]["2000_plus_chars"]),
            0.01)

    def test_empty_history_is_an_explicit_insufficient_state(self):
        evidence = spec_shape_evidence(
            self.LOW_PAYLOAD, spec_shape_outcomes([], []))
        for dimension in ("success_criteria_count", "spec_size"):
            history = evidence[dimension]["history"]
            self.assertFalse(history["estimate_available"])
            self.assertIsNone(history["merge_rate"])
            self.assertEqual(history["settled_count"], 0)
            self.assertEqual(history["missing_reason"],
                             "fewer_than_5_settled_outcomes")


class RetryEconomicsTest(unittest.TestCase):
    def test_episode_settles_as_recovered_with_action_and_minutes(self):
        rows = [
            transition("m1", 1, "RUNNING", "launch", prior="APPROVED"),
            transition("m1", 2, "FAILED", "verification_failed",
                       prior="VERIFYING", input_kind="observation"),
            transition("m1", 3, "VERIFYING", "retry_pipeline",
                       prior="FAILED"),
            transition("m1", 4, "DRAFT_READY", "delivered",
                       prior="REVIEWING", input_kind="observation"),
        ]
        report = retry_economics(rows)
        self.assertEqual(report["episode_count"], 1)
        cell = report["cells"][0]
        self.assertEqual(cell["failure"], "verification_failed->FAILED")
        self.assertEqual(cell["action"], "retry_pipeline (command)")
        self.assertEqual(cell["recovered"], 1)
        self.assertEqual(cell["median_minutes_to_settle"], 2.0)
        self.assertIsNone(cell["recovery_rate"])  # below minimum sample

    def test_refailure_counts_against_the_action_and_opens_new_episode(self):
        rows = [
            transition("m1", 1, "FAILED", "provider_failed",
                       prior="RUNNING", input_kind="observation"),
            transition("m1", 2, "APPROVED", "retry_run", prior="FAILED"),
            transition("m1", 3, "RUNNING", "launch", prior="APPROVED"),
            transition("m1", 4, "FAILED", "provider_failed",
                       prior="RUNNING", input_kind="observation"),
        ]
        report = retry_economics(rows)
        self.assertEqual(report["episode_count"], 2)
        by_action = {cell["action"]: cell for cell in report["cells"]}
        self.assertEqual(
            by_action["retry_run (command)"]["failed_again"], 1)
        self.assertEqual(by_action["none"]["open"], 1)

    def test_movement_between_failure_states_is_one_episode(self):
        rows = [
            transition("m1", 1, "FAILED", "verification_failed",
                       prior="VERIFYING", input_kind="observation"),
            transition("m1", 2, "RECOVERY_REQUIRED", "fix_exhausted",
                       prior="FAILED", input_kind="observation"),
            transition("m1", 3, "CANCELLED", "cancel",
                       prior="RECOVERY_REQUIRED"),
        ]
        report = retry_economics(rows)
        self.assertEqual(report["episode_count"], 1)
        self.assertEqual(report["cells"][0]["cancelled"], 1)

    def test_action_credits_the_operator_command_not_the_auto_shuffle(self):
        rows = [
            transition("m1", 1, "FAILED", "verification_failed",
                       prior="VERIFYING", input_kind="observation"),
            transition("m1", 2, "RECOVERY_REQUIRED", "fix_exhausted",
                       prior="FAILED", input_kind="observation"),
            transition("m1", 3, "APPROVED", "retry_run",
                       prior="RECOVERY_REQUIRED"),
            transition("m1", 4, "MERGED", "merge_finalized",
                       prior="DRAFT_READY", input_kind="observation"),
        ]
        cell = retry_economics(rows)["cells"][0]
        self.assertEqual(cell["action"], "retry_run (command)")
        self.assertEqual(cell["recovered"], 1)

    def test_in_place_refailure_after_a_command_is_failed_again(self):
        rows = [
            transition("m1", 1, "FAILED", "provider_failed",
                       prior="RUNNING", input_kind="observation"),
            transition("m1", 2, "APPROVED", "retry_run", prior="FAILED"),
            transition("m1", 3, "FAILED", "provider_failed",
                       prior="FAILED", input_kind="observation"),
        ]
        cell = retry_economics(rows)["cells"][0]
        self.assertEqual(cell["action"], "retry_run (command)")
        self.assertEqual(cell["failed_again"], 1)

    def test_pipeline_settling_without_a_command_is_auto(self):
        rows = [
            transition("m1", 1, "FAILED", "verification_failed",
                       prior="VERIFYING", input_kind="observation"),
            transition("m1", 2, "DRAFT_READY", "delivered",
                       prior="REVIEWING", input_kind="observation"),
        ]
        cell = retry_economics(rows)["cells"][0]
        self.assertEqual(cell["action"], "auto")
        self.assertEqual(cell["recovered"], 1)

    def test_rate_appears_only_at_minimum_settled_sample(self):
        rows = []
        for index in range(5):
            mid = f"m{index}"
            rows.append(transition(mid, 1, "FAILED", "verification_failed",
                                   prior="VERIFYING",
                                   input_kind="observation"))
            rows.append(transition(mid, 2, "VERIFYING", "retry_pipeline",
                                   prior="FAILED"))
            rows.append(transition(mid, 3, "MERGED", "merge_finalized",
                                   prior="DRAFT_READY",
                                   input_kind="observation"))
        report = retry_economics(rows)
        self.assertEqual(report["cells"][0]["recovery_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
