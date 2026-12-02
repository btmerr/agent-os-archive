"""Tests for Brain turn-failure classification and health tracking.

Pure classification and native Event-recording logic; no provider CLI. See
agentos/brain_transport_health.py.
"""

import unittest

from agentos.brain_transport_health import (
    TRANSPORT_FAILURE_THRESHOLD,
    TRANSPORT_FAILOVER_EVENT_KIND,
    TRANSPORT_TURN_EVENT_KIND,
    classify_brain_turn_failure,
    latest_transport_turn_outcome,
    record_transport_turn_outcome,
    transport_failure_streak,
)
from tests.native_case import NativeCase


class _FakeError:
    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail


class ClassifyBrainTurnFailureTest(unittest.TestCase):
    def test_quota_exhausted_parses_family_and_reset_time(self):
        error = _FakeError("oracle.turn_failed", {
            "exit": 1, "stderr": "Error: quota exceeded. Resets in 30 minutes.",
        })
        result = classify_brain_turn_failure(error, "codex", now=1_000_000.0)
        self.assertEqual(result["class"], "quota")
        self.assertEqual(result["error_class"], "quota_exhausted")
        self.assertEqual(result["reset_at"], 1_000_000.0 + 1800)

    def test_rate_limit_family_without_explicit_reset(self):
        error = _FakeError("oracle.turn_failed", {
            "exit": 1, "stderr": "429 Too Many Requests",
        })
        result = classify_brain_turn_failure(error, "claude", now=100.0)
        self.assertEqual(result["class"], "quota")
        self.assertEqual(result["error_class"], "http_429")
        self.assertIsNotNone(result["reset_at"])

    def test_auth_signature_on_stderr(self):
        error = _FakeError("oracle.turn_failed", {
            "exit": 1, "stderr": "Error: Unauthorized. Please login again.",
        })
        result = classify_brain_turn_failure(error, "grok", now=100.0)
        self.assertEqual(result["class"], "auth")
        self.assertEqual(result["error_class"], "auth")
        self.assertIsNone(result["reset_at"])

    def test_generic_exit_failure_is_transport(self):
        error = _FakeError("oracle.turn_failed", {
            "exit": 1, "stderr": "connection reset by peer",
        })
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "transport")
        self.assertEqual(result["error_class"], "oracle.turn_failed")

    def test_oracle_turn_reported_failure_is_reasoning(self):
        error = _FakeError("oracle.turn_reported_failure", [{"error": "bad"}])
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "reasoning")

    def test_oracle_final_message_missing_is_reasoning(self):
        error = _FakeError("oracle.final_message_missing")
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "reasoning")

    def test_reply_not_json_is_reasoning(self):
        error = _FakeError("oracle.reply_not_json", "not json")
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "reasoning")

    def test_schema_rejection_code_is_reasoning(self):
        error = _FakeError("brain.response_schema_invalid")
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "reasoning")

    def test_repeated_fingerprint_no_progress_code_is_reasoning(self):
        error = _FakeError("brain.turn_no_progress")
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertEqual(result["class"], "reasoning")

    def test_raw_exception_without_code_falls_back_to_transport(self):
        error = ConnectionError("connection refused")
        result = classify_brain_turn_failure(error, "codex", now=100.0)
        self.assertIn(result["class"], {"transport", "auth", "quota"})


class TransportHealthEventTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.repo_root = "/repo/one"

    def test_streak_increments_on_failure_and_resets_on_pass(self):
        for _ in range(TRANSPORT_FAILURE_THRESHOLD):
            _, public = record_transport_turn_outcome(
                self.graph, "codex", repo_root=self.repo_root,
                passed=False, error_class="quota_exhausted")
        self.assertEqual(public["consecutive_failures"], TRANSPORT_FAILURE_THRESHOLD)
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root=self.repo_root),
            TRANSPORT_FAILURE_THRESHOLD)

        _, public = record_transport_turn_outcome(
            self.graph, "codex", repo_root=self.repo_root, passed=True)
        self.assertEqual(public["consecutive_failures"], 0)
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root=self.repo_root), 0)

    def test_streaks_are_independent_per_transport(self):
        record_transport_turn_outcome(
            self.graph, "codex", repo_root=self.repo_root, passed=False)
        record_transport_turn_outcome(
            self.graph, "codex", repo_root=self.repo_root, passed=False)
        record_transport_turn_outcome(
            self.graph, "claude", repo_root=self.repo_root, passed=False)
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root=self.repo_root), 2)
        self.assertEqual(
            transport_failure_streak(self.graph, "claude", repo_root=self.repo_root), 1)

    def test_streaks_are_independent_per_repo_root(self):
        record_transport_turn_outcome(
            self.graph, "codex", repo_root="/repo/one", passed=False)
        record_transport_turn_outcome(
            self.graph, "codex", repo_root="/repo/one", passed=False)
        record_transport_turn_outcome(
            self.graph, "codex", repo_root="/repo/two", passed=False)
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root="/repo/one"), 2)
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root="/repo/two"), 1)

    def test_no_recorded_outcome_streak_is_zero(self):
        self.assertEqual(
            transport_failure_streak(self.graph, "codex", repo_root=self.repo_root), 0)
        self.assertIsNone(
            latest_transport_turn_outcome(
                self.graph, "codex", repo_root=self.repo_root))

    def test_recorded_event_kind_and_reset_at(self):
        event, public = record_transport_turn_outcome(
            self.graph, "codex", repo_root=self.repo_root, passed=False,
            error_class="quota_exhausted", reset_at=12345.0,
            code="oracle.turn_failed", observed_at=100.0)
        self.assertEqual(event.payload["kind"], TRANSPORT_TURN_EVENT_KIND)
        self.assertEqual(public["reset_at"], 12345.0)
        self.assertEqual(public["error_class"], "quota_exhausted")
        self.assertEqual(public["code"], "oracle.turn_failed")
        self.assertEqual(public["observed_at"], 100.0)


class TransportFailoverEventKindTest(unittest.TestCase):
    def test_failover_event_kind_is_distinct_from_turn_outcome_kind(self):
        self.assertNotEqual(TRANSPORT_FAILOVER_EVENT_KIND, TRANSPORT_TURN_EVENT_KIND)


if __name__ == "__main__":
    unittest.main()
