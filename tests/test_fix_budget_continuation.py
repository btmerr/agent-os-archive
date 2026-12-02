"""Failed efforts stop once; legacy budgets cannot start corrective work."""

import unittest
from types import SimpleNamespace
from unittest import mock

from agentos.service import MissionService


class NoAutomaticContinuationTest(unittest.TestCase):
    def _record_failure(self, *, cause="verification_failed"):
        service = SimpleNamespace(_observe=mock.Mock())
        with mock.patch(
            "agentos.service.policy_mod.get_int",
            side_effect=AssertionError("legacy fix policy was consulted"),
        ), mock.patch(
            "agentos.service.policy_mod.get_bool",
            side_effect=AssertionError("legacy continuation policy was consulted"),
        ):
            MissionService._fail_or_fix(
                service,
                "mission",
                SimpleNamespace(id="run"),
                SimpleNamespace(worktree_path="/tmp/worktree"),
                {"limits": {"max_fix_runs": 999}},
                cause=cause,
                blocked="observed failure",
                failure_evidence="provider output",
            )
        return service

    def test_verification_failure_stops_after_one_effort(self):
        service = self._record_failure()
        service._observe.assert_called_once_with(
            "mission",
            "FAILED",
            trigger="verification_failed",
            cursor=None,
            blocked="observed failure",
        )

    def test_reviewer_block_stops_after_one_effort(self):
        service = self._record_failure(cause="overseer_blocked")
        service._observe.assert_called_once_with(
            "mission",
            "FAILED",
            trigger="overseer_blocked",
            cursor=None,
            blocked="observed failure",
        )

    def test_automatic_engine_launchers_are_removed(self):
        for name in (
            "_automatic_fix_limit",
            "_start_fix_run",
            "_start_continuation_run",
            "_fix_prompt",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(MissionService, name))


if __name__ == "__main__":
    unittest.main()
