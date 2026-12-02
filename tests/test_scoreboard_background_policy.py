"""The scoreboard background walk obeys ``scoreboard.background_refresh``."""

import unittest
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from agentos.storage import scoreboard_report
from agentos.storage.scoreboard_report import ScoreboardObservations


def _graph():
    return SimpleNamespace(scope=SimpleNamespace(workspace=uuid4()), project=uuid4())


class BackgroundRefreshPolicyTest(unittest.TestCase):
    def test_disabled_policy_starts_no_walk(self):
        observations = ScoreboardObservations()
        with mock.patch.object(scoreboard_report, "background_refresh_enabled", return_value=False), \
                mock.patch.object(scoreboard_report, "compute_native", side_effect=AssertionError("walked")):
            observations.warm(_graph())
        self.assertIsNone(observations.thread)

    def test_enabled_policy_publishes_a_report(self):
        observations = ScoreboardObservations()
        with mock.patch.object(scoreboard_report, "background_refresh_enabled", return_value=True), \
                mock.patch.object(scoreboard_report, "compute_native", return_value={"missions": 0}):
            graph = _graph()
            observations.warm(graph)
            self.assertIsNotNone(observations.thread)
            observations.thread.join(5)
        entry = observations.entries[(graph.scope.workspace, graph.project)]
        self.assertEqual(entry["report"], {"missions": 0})

    def test_policy_key_reads_through_the_store(self):
        with mock.patch("agentos.policy.get_bool", return_value=False) as get_bool:
            self.assertFalse(scoreboard_report.background_refresh_enabled())
        get_bool.assert_called_once_with("scoreboard.background_refresh")
        with mock.patch("agentos.policy.get_bool", side_effect=RuntimeError("no store")):
            self.assertTrue(scoreboard_report.background_refresh_enabled())



class IntegrityBackgroundPolicyTest(unittest.TestCase):
    def test_disabled_policy_schedules_no_observation(self):
        from agentos.storage import integrity_background
        observations = integrity_background.Observations()
        with mock.patch.object(integrity_background, "background_refresh_enabled", return_value=False):
            observations.schedule(SimpleNamespace(graph=SimpleNamespace(scope=SimpleNamespace(workspace=uuid4()))))
        self.assertIsNone(observations.thread)

    def test_policy_key_reads_through_the_store(self):
        from agentos.storage import integrity_background
        with mock.patch("agentos.policy.get_bool", return_value=False) as get_bool:
            self.assertFalse(integrity_background.background_refresh_enabled())
        get_bool.assert_called_once_with("storage.integrity_background_refresh")


if __name__ == "__main__":
    unittest.main()
