"""Historical vocabulary plus conservative verification-failure classification.

The read side interpolates payload['failure_cause'] strings from historical
fix.exhausted artifacts, so those constants must stay importable and
exactly equal to the strings already written to the append-only graph.
Contained verification adds five more values classified from recorded
command observations.
"""

from __future__ import annotations

import unittest

import agentos.failure_cause as failure_cause
from agentos.failure_cause import (
    CAUSE_CANDIDATE_DEFECT,
    CAUSE_COMMAND_FAILED,
    CAUSE_CONTAINMENT_UNAVAILABLE,
    CAUSE_ENVIRONMENT,
    CAUSE_ENVIRONMENT_MISSING_TOOL,
    CAUSE_ENVIRONMENT_RESOURCE,
    CAUSE_INFRASTRUCTURE,
    CAUSE_MISSING_TEST_MODULE,
    CAUSE_SPEC_DEFECT,
    CAUSE_UNKNOWN,
    CAUSES,
    ENVIRONMENT_RECOVERY_CAUSES,
    VERIFICATION_FAILURE_CAUSES,
    Cause,
    classify_verification_failure,
)


def observation(**fields):
    payload = {
        "argv": ["python3", "-m", "unittest"],
        "exit_code": 1,
        "timed_out": False,
        "stdout_tail": "",
        "stderr_tail": "",
        "containment": {
            "available": True, "applied": True, "provider": "seatbelt",
        },
    }
    payload.update(fields)
    return payload


COMMAND_FAILED_FIXTURE = observation(
    stderr_tail="FAILED (failures=1)\nAssertionError: red",
)
CONTAINMENT_UNAVAILABLE_FIXTURE = observation(
    exit_code=126,
    stderr_tail="verification containment unavailable; refusing to run",
    containment={"available": False, "applied": False, "provider": "none"},
)
SANDBOX_APPLY_FIXTURE = observation(
    exit_code=71,
    stderr_tail="sandbox-exec: sandbox_apply: Operation not permitted",
    containment={"available": True, "applied": False, "provider": "seatbelt"},
)
MISSING_TOOL_FIXTURE = observation(
    exit_code=127,
    stderr_tail="cannot resolve or attest python3: [Errno 2] No such file",
)
RESOURCE_FIXTURE = observation(
    exit_code=124,
    timed_out=True,
    stderr_tail="killed after timeout",
)
MISSING_TEST_MODULE_FIXTURE = observation(
    argv=["python3", "-m", "unittest", "tests.test_absent"],
    stderr_tail=(
        "ImportError: Failed to import test module: test_absent\n"
        "ModuleNotFoundError: No module named 'tests.test_absent'\n"
        "FAILED (errors=1)"),
)
AMBIGUOUS_FIXTURE = observation(
    exit_code=71,
    timed_out=True,
    stderr_tail="sandbox_apply: Operation not permitted",
    containment={"available": False, "applied": False},
)


class VocabularyTest(unittest.TestCase):
    def test_constants_match_the_stored_strings(self):
        self.assertEqual(CAUSE_ENVIRONMENT, "environment")
        self.assertEqual(CAUSE_CANDIDATE_DEFECT, "candidate_defect")
        self.assertEqual(CAUSE_SPEC_DEFECT, "spec_defect")
        self.assertEqual(CAUSE_INFRASTRUCTURE, "infrastructure")
        self.assertEqual(CAUSE_UNKNOWN, "unknown")
        self.assertEqual(CAUSE_COMMAND_FAILED, "command_failed")
        self.assertEqual(CAUSE_CONTAINMENT_UNAVAILABLE, "containment_unavailable")
        self.assertEqual(CAUSE_ENVIRONMENT_MISSING_TOOL, "environment_missing_tool")
        self.assertEqual(CAUSE_ENVIRONMENT_RESOURCE, "environment_resource")
        self.assertEqual(CAUSE_MISSING_TEST_MODULE, "missing_test_module")

    def test_causes_covers_exactly_the_vocabulary(self):
        self.assertEqual(
            CAUSES,
            frozenset({
                "environment", "candidate_defect", "spec_defect",
                "infrastructure", "unknown", "command_failed",
                "containment_unavailable", "environment_missing_tool",
                "environment_resource", "missing_test_module",
            }),
        )
        self.assertEqual(
            VERIFICATION_FAILURE_CAUSES,
            frozenset({
                "command_failed", "containment_unavailable",
                "environment_missing_tool", "environment_resource",
                "missing_test_module",
            }),
        )
        self.assertTrue(
            VERIFICATION_FAILURE_CAUSES <= CAUSES)
        self.assertEqual(
            ENVIRONMENT_RECOVERY_CAUSES,
            VERIFICATION_FAILURE_CAUSES - {"command_failed", "missing_test_module"},
        )

    def test_cause_literal_matches_the_constants(self):
        from typing import get_args

        self.assertEqual(
            frozenset(get_args(Cause)),
            CAUSES,
        )


class RetiredClassifierTest(unittest.TestCase):
    def test_retired_names_are_gone(self):
        for name in (
            "classify_failure_cause",
            "classify",
            "FailureCause",
            "Confidence",
            "Disposition",
        ):
            self.assertFalse(
                hasattr(failure_cause, name),
                f"retired classifier name {name} must not be exported",
            )
        for name in (
            "_DISPOSITIONS",
            "_ENVIRONMENT_FAMILIES",
            "_INFRASTRUCTURE_FAMILIES",
            "_SHARED_DEFECT_FAMILIES",
            "_TRACEBACK_FILE",
        ):
            self.assertFalse(
                hasattr(failure_cause, name),
                f"retired classifier implementation {name} must be deleted",
            )


class ClassifyVerificationFailureTest(unittest.TestCase):
    def test_recorded_infrastructure_always_has_a_recovery_cause(self):
        cases = (
            (CONTAINMENT_UNAVAILABLE_FIXTURE, CAUSE_CONTAINMENT_UNAVAILABLE),
            (SANDBOX_APPLY_FIXTURE, CAUSE_CONTAINMENT_UNAVAILABLE),
            (MISSING_TOOL_FIXTURE, CAUSE_ENVIRONMENT_MISSING_TOOL),
            (RESOURCE_FIXTURE, CAUSE_ENVIRONMENT_RESOURCE),
            (AMBIGUOUS_FIXTURE, CAUSE_CONTAINMENT_UNAVAILABLE),
            (observation(), CAUSE_CONTAINMENT_UNAVAILABLE),
            (observation(exit_code=0), CAUSE_CONTAINMENT_UNAVAILABLE),
            ({}, CAUSE_CONTAINMENT_UNAVAILABLE),
        )
        for recorded, expected in cases:
            with self.subTest(recorded=recorded):
                cause = classify_verification_failure([{
                    **recorded, "outcome": "infrastructure", "child_exit_status": None,
                }])
                self.assertEqual(cause, expected)
                self.assertIn(cause, ENVIRONMENT_RECOVERY_CAUSES)

    def test_recorded_child_failure_cannot_claim_containment_refusal(self):
        for status in (1, 71, 126, 127):
            for message in (
                "verification containment unavailable",
                "verification profile compilation failed",
                "sandbox-exec: sandbox_apply: Operation not permitted",
            ):
                with self.subTest(status=status, message=message):
                    recorded = observation(
                        outcome="fail", child_exit_status=status,
                        exit_code=status, stdout_tail=message, stderr_tail=message,
                    )
                    expected = (CAUSE_ENVIRONMENT_MISSING_TOOL if status == 127
                                else CAUSE_COMMAND_FAILED)
                    self.assertEqual(classify_verification_failure([recorded]), expected)

    def test_recorded_failure_with_zero_exit_is_not_filtered_out(self):
        self.assertEqual(classify_verification_failure([
            observation(outcome="fail", child_exit_status=0, exit_code=0,
                        stderr_tail="verification containment unavailable"),
            {**RESOURCE_FIXTURE, "outcome": "pass", "child_exit_status": 0},
        ]), CAUSE_COMMAND_FAILED)

    def test_legacy_containment_text_still_classifies_as_before(self):
        for recorded in (CONTAINMENT_UNAVAILABLE_FIXTURE, SANDBOX_APPLY_FIXTURE):
            self.assertNotIn("outcome", recorded)
            self.assertEqual(classify_verification_failure([recorded]),
                             CAUSE_CONTAINMENT_UNAVAILABLE)

    def test_fixtures_map_to_the_four_typed_causes(self):
        cases = (
            (COMMAND_FAILED_FIXTURE, CAUSE_COMMAND_FAILED),
            (CONTAINMENT_UNAVAILABLE_FIXTURE, CAUSE_CONTAINMENT_UNAVAILABLE),
            (SANDBOX_APPLY_FIXTURE, CAUSE_CONTAINMENT_UNAVAILABLE),
            (MISSING_TOOL_FIXTURE, CAUSE_ENVIRONMENT_MISSING_TOOL),
            (RESOURCE_FIXTURE, CAUSE_ENVIRONMENT_RESOURCE),
            (MISSING_TEST_MODULE_FIXTURE, CAUSE_MISSING_TEST_MODULE),
            (observation(
                argv=["python3", "-m", "unittest", "tests/test_absent.py"],
                stderr_tail=("ImportError: Failed to import test module: tests/test_absent\n"
                             "ModuleNotFoundError: No module named 'tests/test_absent'")),
             CAUSE_MISSING_TEST_MODULE),
            (observation(stderr_tail="ERROR: file or directory not found: tests/test_absent.py"),
             CAUSE_MISSING_TEST_MODULE),
            (observation(stderr_tail="AssertionError: 'at capacity' not found in 'queued: disk below floor (7.0 GiB free < 10 GiB)'"),
             CAUSE_ENVIRONMENT_RESOURCE),
        )
        for recorded, expected in cases:
            self.assertEqual(
                classify_verification_failure([recorded]),
                expected,
                msg=expected,
            )

    def test_receipt_facts_classify_without_top_level_duplicates(self):
        recorded = {
            "argv": ["python3", "-m", "unittest"],
            "receipt": {
                "binding": {
                    "containment": {"available": False, "applied": False},
                },
                "result": {
                    "exit_code": 126,
                    "timed_out": False,
                    "receipt_error": "verification containment unavailable",
                },
            },
        }
        self.assertEqual(
            classify_verification_failure([recorded]),
            CAUSE_CONTAINMENT_UNAVAILABLE,
        )

    def test_passing_observations_do_not_override_a_failed_peer(self):
        passed = observation(exit_code=0, stderr_tail="")
        self.assertEqual(
            classify_verification_failure([passed, RESOURCE_FIXTURE]),
            CAUSE_ENVIRONMENT_RESOURCE,
        )

    def test_unknown_or_ambiguous_evidence_is_command_failed(self):
        fallbacks = (
            # A test module that exists but imports an absent dependency.
            [observation(stderr_tail=(
                "ImportError: Failed to import test module: test_present\n"
                "ModuleNotFoundError: No module named 'requests'"))],
            [MISSING_TEST_MODULE_FIXTURE, COMMAND_FAILED_FIXTURE],
            None,
            [],
            [observation()],
            [AMBIGUOUS_FIXTURE],
            [observation(stderr_tail="disk below floor")],
            [COMMAND_FAILED_FIXTURE, observation(stderr_tail="queued: disk below floor (7.0 GiB free < 10 GiB)")],
            [CONTAINMENT_UNAVAILABLE_FIXTURE, RESOURCE_FIXTURE],
            [{"argv": ["true"]}],
            "not-observations",
        )
        for recorded in fallbacks:
            self.assertEqual(
                classify_verification_failure(recorded),
                CAUSE_COMMAND_FAILED,
            )


class SymbolFanoutReplanTest(unittest.TestCase):
    """A Build blocked by a changed-symbol test-impact cap needs a narrower plan."""

    def eligible(self):
        from agentos.service import RecoveryEligibility
        return RecoveryEligibility('retry_pipeline', 'retained candidate',
                                   retry_pipeline='eligible')

    def blocked(self, code, detail):
        from agentos.test_impact import TestImpactError
        error = TestImpactError(
            code, detail, "split the mission into smaller callable seams and retry")
        return f"{CAUSE_COMMAND_FAILED}: {error.blocking_reason()}"

    def test_changed_symbol_fanout_recommends_a_replan(self):
        from agentos.failure_cause import fresh_run_for_dead_check
        for blocked in (
                self.blocked("test_impact.reference_fanout",
                             "2 registered modules statically match changed symbols; "
                             "inspection cap is 1; widest changed symbols: "
                             "Loop.run in agentos/server.py: 2 modules"),
                self.blocked("test_impact.symbol_fanout",
                             "candidate changes 300 callable symbols; cap is 256")):
            with self.subTest(blocked=blocked):
                narrowed = fresh_run_for_dead_check(self.eligible(), blocked)
                self.assertEqual((narrowed.recommended_action, narrowed.retry_pipeline),
                                 ('replan', 'ineligible'))
                self.assertEqual(narrowed.rejection_code, 'retry.test_impact_fanout')
                self.assertIn('narrow the change', narrowed.reason)

    def test_other_blocks_keep_their_eligibility(self):
        from agentos.failure_cause import fresh_run_for_dead_check
        eligible = self.eligible()
        for blocked in (
                self.blocked("test_impact.inspection_failed", "invalid syntax (x.py, line 1)"),
                'command_failed: AssertionError', None):
            with self.subTest(blocked=blocked):
                self.assertIs(fresh_run_for_dead_check(eligible, blocked), eligible)
        from agentos.service import RecoveryEligibility
        parked = RecoveryEligibility(None, 'parked')
        fanout = self.blocked("test_impact.symbol_fanout",
                              "candidate changes 300 callable symbols; cap is 256")
        self.assertIs(fresh_run_for_dead_check(parked, fanout), parked)

    def test_failed_host_proof_recommends_a_replan_but_allows_a_retry(self):
        from agentos.failure_cause import fresh_run_for_dead_check
        blocked = ("host_proof_failed: python3 -m unittest tests.test_test_impact -v; "
                   "python3 -m unittest tests.test_parallel")
        narrowed = fresh_run_for_dead_check(self.eligible(), blocked)
        self.assertEqual((narrowed.recommended_action, narrowed.retry_pipeline),
                         ('replan', 'eligible'))
        self.assertIn('corrective re-plan', narrowed.reason)
        for other in ('host_proof_pending: x', 'command_failed: host_proof_failed: x'):
            with self.subTest(blocked=other):
                self.assertEqual(fresh_run_for_dead_check(self.eligible(), other).recommended_action,
                                 'retry_pipeline')
        from agentos.service import RecoveryEligibility
        parked = RecoveryEligibility(None, 'parked')
        self.assertIs(fresh_run_for_dead_check(parked, blocked), parked)


if __name__ == "__main__":
    unittest.main()
