import json
import unittest

from agentos.factory_analytics import (
    declared_writable_exposure,
    notification_efficacy,
    recovery_burden,
    observed_gate_interventions,
    reasoning_token_efficiency,
    throughput_and_concurrency,
)
from agentos.failure_cause import VERIFICATION_FAILURE_CAUSES


def row(node_id, payload, created_at="2026-08-24T00:00:00Z", **fields):
    return {
        "id": node_id,
        "payload_json": json.dumps(payload),
        "created_at": created_at,
        **fields,
    }


def mart_row(payload, created_at="2026-08-24T00:00:00Z", **fields):
    return {
        "payload_json": json.dumps(payload),
        "created_at": created_at,
        **fields,
    }


class ThroughputAndConcurrencyTest(unittest.TestCase):
    def test_utc_grid_intervals_censoring_and_recoverable_states(self):
        def slot_claim(node_id, repository_occupancy, slot_occupancy):
            return row(node_id, {
                "kind": "admission.slot_claim",
                "requested_engine": "codex",
                "repository_cap": 5,
                "repository_occupancy": repository_occupancy,
                "engine_caps": {"codex": 2},
                "engine_occupancy": {"codex": slot_occupancy},
                "host_caps": {"local": 2},
                "host_occupancy": {"local": slot_occupancy},
                "chosen_placement": {"host": "local"},
            })

        rows = [
            row("e1", {"kind": "workflow.transition", "mission_id": "m1",
                       "state": "RUNNING", "at": "2026-08-23T23:30:00-07:00"}),
            row("e2", {"kind": "workflow.transition", "mission_id": "m1",
                       "state": "VERIFYING", "at": "2026-08-24T07:00:00Z"}),
            row("e3", {"kind": "workflow.transition", "mission_id": "m1",
                       "state": "RECOVERY_REQUIRED", "at": "2026-08-24T08:00:00Z"}),
            row("e4", {"kind": "workflow.transition", "mission_id": "m2",
                       "state": "RUNNING", "at": "2026-08-24T07:15:00Z"}),
            row("e5", {"kind": "workflow.transition", "mission_id": "m3",
                       "state": "MERGED", "at": "2026-08-23T23:30:00-07:00"}),
        ]
        report = throughput_and_concurrency(
            rows,
            [
                row("r1", {"effect": "merge", "mission": "m3"},
                    "2026-08-24T06:30:00Z", effect="merge",
                    mission_id="m3"),
                row("r2", {"effect": "merge", "mission": "m3"},
                    "2026-08-24T06:31:00Z", effect="merge",
                    mission_id="m3"),
            ],
            [
                row("a1", {
                    "kind": "admission.assessment",
                    "blocker_code": "engine_capacity",
                }),
                slot_claim("a2", 2, 1),
                slot_claim("a3", 0, 0),
            ],
            observed_until="2026-08-24T09:00:00Z")
        self.assertEqual(report["timezone"], "UTC")
        merge = report["merge_events"][0]
        self.assertEqual((merge["utc_weekday_name"], merge["utc_hour"]),
                         ("Monday", 6))
        self.assertEqual(len(report["pipeline_intervals"]), 3)
        censored = [item for item in report["pipeline_intervals"]
                    if item["right_censored"]]
        self.assertEqual(len(censored), 1)
        self.assertIsNone(censored[0]["ended_at"])
        self.assertEqual(censored[0]["observed_until"], "2026-08-24T09:00:00Z")
        self.assertEqual(report["concurrency"]["observed_peak"], 2)
        self.assertEqual(report["merge_count"], 1)
        self.assertEqual(
            report["merge_source"], "distinct_missions_with_merge_receipts")
        self.assertIsNone(report["concurrency"]["capacity"])
        self.assertIsNone(report["concurrency"]["utilization_vs_capacity"])
        capacity = report["admission_capacity"]
        self.assertEqual(capacity["assessment_count"], 1)
        self.assertEqual(capacity["slot_claim_count"], 2)
        self.assertEqual(capacity["assessment_blockers"], {
            "engine_capacity": 1,
        })
        self.assertEqual(
            capacity["dimensions"]["engine"]
            ["median_utilization_after_claim"], 0.75)
        self.assertEqual(
            capacity["dimensions"]["engine"]
            ["at_capacity_after_claim_rate"], 0.5)
        self.assertIn("no honest single", report["concurrency"]
                      ["missing_fact_reason"])
        self.assertIn("RECOVERY_REQUIRED",
                      report["state_policy"]["recoverable_but_not_active"])


class NotificationEfficacyTest(unittest.TestCase):
    def test_provider_outcomes_and_answer_timing_are_distinct(self):
        decisions = [
            row(f"d{i}", {}, decision_id=f"d{i}",
                decision_kind="approval") for i in range(1, 6)
        ]
        receipts = [
            row("r1", {"effect": "decision_push_scheduled", "decision": "d1"}),
            row("r2", {"effect": "decision_push_suppressed", "decision": "d2"}),
            row("r3", {"effect": "notification_attempt", "decision": "d1"}),
            row("r4", {"effect": "notification", "decision": "d1",
                       "channel": "apns", "tier": "NEEDS-YOU", "ok": True,
                       "attempted_at": 1787533200.0},
                "2026-08-24T01:00:02Z"),
            row("r5", {"effect": "notification", "decision": "d3", "ok": None}),
            row("r6", {"effect": "notification", "decision": "d4", "ok": False}),
            row("r7", {"effect": "notification_attempt", "decision": "d5"}),
            row("r8", {"effect": "notification", "decision": "missing", "ok": True}),
            row("r9", {"effect": "notification_digest_attempt", "count": 4}),
            row("r10", {"effect": "notification_digest", "count": 4,
                         "ok": True}),
        ]
        answers = [row("a1", {"decision_id": "d1"},
                       "2026-08-24T01:30:00Z")]
        report = notification_efficacy(receipts, decisions, answers)
        lifecycle = report["lifecycle"]
        self.assertEqual(lifecycle["scheduled"]["decision_count"], 1)
        self.assertEqual(lifecycle["suppressed"]["decision_count"], 1)
        self.assertEqual(lifecycle["delivery_confirmed"]["decision_count"], 1)
        self.assertEqual(lifecycle["failed"]["decision_count"], 1)
        self.assertEqual(lifecycle["ambiguous"]["decision_count"], 2)
        self.assertEqual(lifecycle["attempted"]["receipt_count"], 2)
        self.assertEqual(report["unresolved_decision_reference_count"], 1)
        self.assertEqual(report["unlinked_outcome_receipt_count"], 1)
        self.assertEqual(report["routine_digest"]["attempt_receipts"], 1)
        self.assertEqual(report["routine_digest"]["confirmed_receipts"], 1)
        cohort = next(item for item in report["by_decision_kind_tier_channel"]
                      if item["channel"] == "apns")
        self.assertEqual(cohort["decision_kind"], "approval")
        self.assertEqual(cohort["delivery_confirmed"], 1)
        timing = report["answer_after_confirmed_delivery"]
        self.assertEqual(timing["within_1h"]["rate"], 1.0)
        self.assertIsNotNone(timing["within_1h"]["interval"])
        self.assertNotIn("caus", timing["interpretation"].lower())


class ReasoningTokenEfficiencyTest(unittest.TestCase):
    def test_coverage_success_states_and_missing_diff_fact(self):
        missions = [
            mart_row({}, mission_id="m1", final_state="MERGED"),
            mart_row({}, mission_id="m2", final_state="ALREADY_SATISFIED"),
            mart_row({}, mission_id="m3", final_state="FAILED"),
        ]
        runs = [
            mart_row({}, run_id="u1", mission_id="m1",
                     engine="codex", model="gpt-x"),
            mart_row({}, run_id="u2", mission_id="m2",
                     engine="codex", model="gpt-x"),
            mart_row({}, run_id="u3", mission_id="m3",
                     engine="codex", model="gpt-x"),
        ]
        usage = [
            row("e1", {"kind": "run.usage", "reasoning_output_tokens": 100},
                run_id="u1", final_diff_lines=20),
            row("e2", {"kind": "run.usage", "reasoning_output_tokens": 0},
                run_id="u2"),
            row("e3", {"kind": "run.usage", "reasoning_output_tokens": None},
                run_id="u3"),
        ]
        report = reasoning_token_efficiency(usage, runs, missions)
        self.assertEqual(report["coverage"]["reasoning_token_record_fraction"],
                         0.666667)
        cohort = report["cohorts"][0]
        self.assertEqual(cohort["successful_final_mission_count"], 2)
        self.assertEqual(cohort["reasoning_tokens_per_successful_final_mission"], 50)
        self.assertEqual(cohort["reasoning_tokens_per_changed_diff_line"], 5.0)
        self.assertEqual(cohort["diff_line_observed_run_count"], 1)
        self.assertIsNone(cohort["changed_diff_line_missing_fact_reason"])

    def test_zero_diff_is_observed_but_never_a_ratio_denominator(self):
        report = reasoning_token_efficiency(
            [row("e1", {"kind": "run.usage", "reasoning_output_tokens": 12},
                 run_id="u1", final_diff_lines=0)],
            [mart_row({}, run_id="u1", mission_id="m1",
                      engine="codex", model="gpt-x")],
            [mart_row({}, mission_id="m1", final_state="ALREADY_SATISFIED")],
        )
        cohort = report["cohorts"][0]
        self.assertEqual(cohort["diff_line_observed_run_count"], 1)
        self.assertIsNone(cohort["reasoning_tokens_per_changed_diff_line"])
        self.assertEqual(
            cohort["changed_diff_line_missing_fact_reason"],
            "changed_diff_line_denominator_zero",
        )


class DeclaredWritableExposureTest(unittest.TestCase):
    def test_current_state_distribution_and_review_samples(self):
        missions = [
            mart_row({"writable_paths": ["agentos/a.py"]},
                     mission_id="m1", final_state="MERGED"),
            mart_row({"writable_paths": ["agentos/", "tests/"]},
                     mission_id="m2", final_state="FAILED"),
            mart_row({"writable_paths": ["."]}, mission_id="m3",
                     final_state="RUNNING"),
            mart_row({}, mission_id="m4", final_state="RECOVERY_REQUIRED"),
        ]
        reviews = [
            row("v1", {"mission_id": "m1", "derived_outcome": "approved"}),
            row("v2", {"mission_id": "m2", "derived_outcome": "reviewer_blocked"}),
            row("v3", {"mission_id": "m3", "derived_outcome": "approved"}),
            row("v4", {"mission_id": "m3", "derived_outcome": "reviewer_blocked",
                       "shadow": True}),
        ]
        report = declared_writable_exposure(missions, reviews)
        self.assertEqual(report["current_state_distribution"]["RUNNING"], 1)
        bands = {item["declared_exposure"]: item
                 for item in report["by_declared_exposure"]}
        self.assertEqual(bands["bounded"]["review_block"]["rate"], 0.0)
        self.assertEqual(bands["multi_area"]["review_block"]["rate"], 1.0)
        self.assertIsNone(bands["unknown"]["review_block"]["rate"])
        self.assertIsNotNone(bands["multi_area"]["review_block"]["interval"])
        self.assertIn("declared exposure", report["limitation"])
        self.assertIn("not actual changed-module risk", report["limitation"])


class ObservedGateInterventionsTest(unittest.TestCase):
    def test_categories_are_not_added_or_called_roi(self):
        answers = [row("a1", {"preflight_findings": [
            {"code": "x", "severity": "blocking"},
            {"code": "warn", "severity": "warning"},
        ]})]
        reviews = [
            row("v1", {"derived_outcome": "reviewer_blocked"}),
            row("v2", {"checkpoint": True, "on_track": False}),
            row("v3", {"shadow": True, "derived_outcome": "reviewer_blocked"}),
        ]
        receipts = [
            row("r1", {"effect": "prospective_merge_gate", "disposition": "green"}),
            row("r2", {"effect": "prospective_merge_gate",
                       "disposition": "verification_failed"}),
        ]
        report = observed_gate_interventions(answers, reviews, receipts)
        self.assertEqual(
            report["categories"]["approval_preflight"]
            ["answer_count_with_blocking_findings"], 1)
        self.assertEqual(
            report["categories"]["independent_review"]["blocked_review_count"], 1)
        self.assertEqual(
            report["categories"]["checkpoint_review"]["blocked_review_count"], 1)
        self.assertEqual(
            report["categories"]["prospective_merge_gate"]
            ["non_green_receipt_count"], 1)
        self.assertIsNone(report["combined_total"])
        self.assertIn("not additive", report["combined_total_missing_fact_reason"])
        self.assertIn("not defect counts", report["interpretation"])
        self.assertNotIn("roi", report["interpretation"].lower())


class RecoveryBurdenTest(unittest.TestCase):
    def test_ranks_all_outcomes_and_distinguishes_loop_shapes(self):
        events = [
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "verification_failed", "state": "FAILED"},
                     "2026-08-24T00:59:00Z", epoch=2, event_id="e0",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="verification_failed", state="FAILED"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "retry_pipeline", "state": "VERIFYING"},
                     "2026-08-24T01:00:00Z", epoch=2, event_id="e1",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="retry_pipeline", state="VERIFYING"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "verification_failed", "state": "FAILED"},
                     "2026-08-24T01:04:00Z", epoch=2, event_id="e1b",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="verification_failed", state="FAILED"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "retry_pipeline", "state": "VERIFYING"},
                     "2026-08-24T01:05:00Z", epoch=2, event_id="e2",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="retry_pipeline", state="VERIFYING"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "cancel", "state": "CANCELLED"},
                     "2026-08-24T01:10:00Z", epoch=2, event_id="e3",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="cancel", state="CANCELLED"),
            mart_row({"kind": "workflow.transition", "mission_id": "m2",
                      "trigger": "provider_failed", "state": "FAILED"},
                     "2026-08-24T01:59:00Z", epoch=2, event_id="e3b",
                     event_kind="workflow.transition", mission_id="m2",
                     trigger="provider_failed", state="FAILED"),
            mart_row({"kind": "workflow.transition", "mission_id": "m2",
                      "trigger": "retry_run", "state": "APPROVED"},
                     "2026-08-24T02:00:00Z", epoch=2, event_id="e4",
                     event_kind="workflow.transition", mission_id="m2",
                     trigger="retry_run", state="APPROVED"),
            mart_row({"kind": "workflow.transition", "mission_id": "m2",
                      "trigger": "merge_finalized", "state": "MERGED"},
                     "2026-08-24T02:30:00Z", epoch=2, event_id="e5",
                     event_kind="workflow.transition", mission_id="m2",
                     trigger="merge_finalized", state="MERGED"),
        ]
        missions = [
            mart_row({"goal": "Cancelled loop"}, epoch=2, mission_id="m1",
                     goal="Cancelled loop", final_state="CANCELLED",
                     execution_engine="claude"),
            mart_row({"goal": "Recovered"}, epoch=2, mission_id="m2",
                     goal="Recovered", final_state="MERGED",
                     execution_engine="codex"),
        ]
        runs = [
            mart_row({}, epoch=2, run_id="r1", mission_id="m1",
                     prepared_candidate=0, cost_usd=3.0,
                     wall_time_seconds=90.0),
            mart_row({}, epoch=2, run_id="r2", mission_id="m2",
                     prepared_candidate=0, cost_usd=None,
                     wall_time_seconds=120.0),
        ]
        reviews = [
            mart_row({"outcome": "reviewer_blocked", "head_commit": "h1"},
                     epoch=2, review_id="v1", mission_id="m1", approve=0,
                     head_commit="h1"),
            mart_row({"outcome": "reviewer_blocked", "head_commit": "h2"},
                     epoch=2, review_id="v2", mission_id="m1", approve=0,
                     head_commit="h2"),
        ]

        report = recovery_burden(events, missions, runs, reviews)

        self.assertEqual(report["summary"]["command_count"], 3)
        self.assertEqual(report["summary"]["mission_count"], 2)
        self.assertEqual(report["summary"]["missions_by_final_state"], {
            "CANCELLED": 1, "MERGED": 1,
        })
        self.assertEqual(report["rows"][0]["mission_id"], "m1")
        self.assertEqual(report["rows"][0]["loop_shape"],
                         "changing_candidate_review_loop")
        self.assertEqual(report["rows"][0]["distinct_blocked_head_count"], 2)
        self.assertEqual(report["rows"][0]["preceding_failure_triggers"], {
            "verification_failed": 2,
        })
        self.assertEqual(report["rows"][0]["terminal_at"],
                         "2026-08-24T01:10:00Z")
        self.assertEqual(
            report["rows"][0]["first_recovery_to_terminal_seconds"], 600.0)
        self.assertEqual(report["rows"][1]["mission_unknown_cost_run_count"], 1)
        self.assertIn("not incremental", report["cost_limitation"])

    def test_interrupted_resume_is_not_counted_as_a_new_attempt(self):
        events = [
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "retry_pipeline", "state": "VERIFYING"},
                     "2026-08-24T01:00:00Z", epoch=2, event_id="e1",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="retry_pipeline", state="VERIFYING"),
            mart_row({"kind": "pipeline.recovery_requested",
                      "mission_id": "m1"},
                     "2026-08-24T01:04:00Z", epoch=2, event_id="e2",
                     event_kind="pipeline.recovery_requested", mission_id="m1"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "retry_pipeline", "state": "VERIFYING"},
                     "2026-08-24T01:05:00Z", epoch=2, event_id="e3",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="retry_pipeline", state="VERIFYING"),
        ]
        report = recovery_burden(
            events,
            [mart_row({}, epoch=2, mission_id="m1", final_state="FAILED")],
            [],
            [],
        )

        item = report["rows"][0]
        self.assertEqual(item["command_count"], 2)
        self.assertEqual(item["interrupted_resume_count"], 1)
        self.assertEqual(item["effective_attempt_count"], 1)
        self.assertEqual(item["loop_shape"], "interrupted_pipeline_resume")
        self.assertEqual(report["summary"]["repeat_command_mission_count"], 1)
        self.assertEqual(report["summary"]["repeat_attempt_mission_count"], 0)

    def test_verification_failure_causes_are_counted(self):
        events = [
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "verification_failed", "state": "FAILED",
                      "blocked": "command_failed"},
                     "2026-08-24T00:59:00Z", epoch=2, event_id="e0",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="verification_failed", state="FAILED",
                     blocked="command_failed"),
            mart_row({"kind": "workflow.transition", "mission_id": "m1",
                      "trigger": "retry_pipeline", "state": "VERIFYING"},
                     "2026-08-24T01:00:00Z", epoch=2, event_id="e1",
                     event_kind="workflow.transition", mission_id="m1",
                     trigger="retry_pipeline", state="VERIFYING"),
            mart_row({"kind": "workflow.transition", "mission_id": "m2",
                      "trigger": "inspection_failed",
                      "state": "RECOVERY_REQUIRED",
                      "blocked": "containment_unavailable"},
                     "2026-08-24T01:10:00Z", epoch=2, event_id="e2",
                     event_kind="workflow.transition", mission_id="m2",
                     trigger="inspection_failed", state="RECOVERY_REQUIRED",
                     blocked="containment_unavailable"),
            mart_row({"kind": "workflow.transition", "mission_id": "m3",
                      "trigger": "inspection_failed",
                      "state": "RECOVERY_REQUIRED",
                      "blocked": "environment_missing_tool"},
                     "2026-08-24T01:20:00Z", epoch=2, event_id="e3",
                     event_kind="workflow.transition", mission_id="m3",
                     trigger="inspection_failed", state="RECOVERY_REQUIRED",
                     blocked="environment_missing_tool"),
            mart_row({"kind": "workflow.transition", "mission_id": "m4",
                      "trigger": "inspection_failed",
                      "state": "RECOVERY_REQUIRED"},
                     "2026-08-24T01:30:00Z", epoch=2, event_id="e4",
                     event_kind="workflow.transition", mission_id="m4",
                     trigger="inspection_failed", state="RECOVERY_REQUIRED",
                     failure_cause="environment_resource"),
        ]
        report = recovery_burden(
            events,
            [mart_row({}, epoch=2, mission_id="m1", final_state="FAILED")],
            [],
            [],
        )
        self.assertEqual(
            report["summary"]["verification_failure_causes"],
            {
                "command_failed": 1,
                "containment_unavailable": 1,
                "environment_missing_tool": 1,
                "environment_resource": 1,
                "missing_test_module": 0,
            },
        )
        self.assertEqual(
            set(report["summary"]["verification_failure_causes"]),
            VERIFICATION_FAILURE_CAUSES,
        )




class CacheHitShareTest(unittest.TestCase):
    def test_share_by_engine_and_unknown_rows_stay_typed(self):
        from agentos.factory_analytics import cache_hit_share
        rows = [
            {"payload_json": json.dumps({
                "kind": "run.usage", "engine": "codex", "model": "gpt-5.6-sol",
                "cached_input_tokens": 800, "input_tokens": 1000})},
            {"payload_json": json.dumps({
                "kind": "run.usage", "engine": "codex", "model": "gpt-5.6-sol",
                "cached_input_tokens": 200, "input_tokens": 1000})},
            {"payload_json": json.dumps({
                "kind": "run.usage", "engine": "kimi", "model": "k3",
                "cached_input_tokens": None, "input_tokens": 500})},
        ]
        report = cache_hit_share(rows)
        self.assertEqual(report["usage_rows"], 3)
        self.assertEqual(report["unknown_rows"], 1)
        (cohort,) = report["cohorts"]
        self.assertEqual(cohort["engine"], "codex")
        self.assertEqual(cohort["observed_rows"], 2)
        self.assertEqual(cohort["cache_read_share"], 0.5)


if __name__ == "__main__":
    unittest.main()
