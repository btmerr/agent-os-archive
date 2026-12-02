"""Fly execution readiness keeps registry and provider evidence distinct."""

import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import server


class ReadinessFlyEnginesTest(unittest.TestCase):
    def _service(self):
        adapter = SimpleNamespace(remote_only=True)
        return SimpleNamespace(engines={"claude": adapter}, startup_canaries_ready=True,
                               graph=object(), state_root="/tmp/state")

    def test_fly_hosted_engine_without_a_local_canary_is_healthy(self):
        service = self._service()
        with mock.patch("agentos.engine_health.readiness_canary_table", return_value={}), \
                mock.patch("agentos.engine_health.configured_canary_engines", return_value=["claude"]), \
                mock.patch("agentos.runner.fly_exec.remote_only_states",
                           return_value={"claude": ("available", "fly_host_available")}):
            report = server._canary_dependency(service)
        self.assertEqual(report["healthy_execution_engines"], 1)
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["engines"][0]["state"], "healthy")
        self.assertEqual(report["engines"][0]["readiness_source"], "fly_host_registry")
        self.assertIsNone(report["engines"][0]["observed_at"])
        self.assertFalse(report["engines"][0]["canary_observation"]["passed"])

    def test_parked_fly_host_stays_unhealthy(self):
        service = self._service()
        with mock.patch("agentos.engine_health.readiness_canary_table", return_value={}), \
                mock.patch("agentos.engine_health.configured_canary_engines", return_value=["claude"]), \
                mock.patch("agentos.runner.fly_exec.remote_only_states",
                           return_value={"claude": ("unhealthy", "fly_host_parked")}):
            report = server._canary_dependency(service)
        self.assertEqual(report["healthy_execution_engines"], 0)
        self.assertEqual(report["engines"][0]["failure_kind"], "fly_host_unavailable")


if __name__ == "__main__":
    unittest.main()
