"""The Operator's engine health counts Fly-hosted engines through their host registry."""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import brain as brain_module
from agentos.brain import OperatorBrain as Brain


def _summary(canaries, capabilities):
    fake = SimpleNamespace(graph=object(), service=SimpleNamespace(engine_capabilities=lambda: capabilities))
    with mock.patch("agentos.engine_health.cached_canary_table", return_value=canaries):
        return Brain._engine_health_summary(fake)


class EngineHealthSummaryTest(unittest.TestCase):
    def test_fly_hosted_engine_is_healthy_without_a_local_canary(self):
        capabilities = {"claude": {"state": "available", "reason_code": "fly_host_available",
                                   "source": "fly_host_registry"}}
        self.assertEqual(_summary({}, capabilities), {"claude": True})

    def test_parked_fly_host_is_unhealthy(self):
        capabilities = {"kimi": {"state": "unhealthy", "reason_code": "fly_host_parked",
                                 "source": "fly_host_registry"}}
        self.assertEqual(_summary({"kimi": {"passed": True, "observed_at": time.time()}}, capabilities),
                         {"kimi": False})

    def test_local_canary_still_decides_local_engines(self):
        fresh = {"passed": True, "observed_at": time.time(), "expires_at": time.time() + 600}
        with mock.patch.object(brain_module, "__name__", brain_module.__name__):
            summary = _summary({"codex": fresh}, {"codex": {"state": "available", "source": "engine.canary"}})
        self.assertIn("codex", summary)

    def test_capability_failure_falls_back_to_canaries(self):
        fake = SimpleNamespace(graph=object(), service=SimpleNamespace(
            engine_capabilities=mock.Mock(side_effect=RuntimeError("down"))))
        with mock.patch("agentos.engine_health.cached_canary_table", return_value={}):
            self.assertEqual(Brain._engine_health_summary(fake), {})


if __name__ == "__main__":
    unittest.main()
