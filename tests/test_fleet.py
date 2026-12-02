import json
import time
import unittest

from agentos.engine_health import record_canary_event
from agentos.runner.remote import hosts_registry_identity, load_hosts
from agentos.server import cockpit_fleet_projection
from tests.factories import NativeGraphCase


class FleetProjectionTest(NativeGraphCase):
    def test_running_missions_use_canonical_engine_and_slots(self):
        service = self.make_service(engines={"codex": object(), "claude": object()},
                                    engine_slots={"codex": 2, "claude": 3})
        for engine in ("codex", "claude"):
            mission = self.mission(f"mission-{engine}", goal=f"run {engine}",
                                   payload={"engine": engine, "repository": {}})
            self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        fleet = cockpit_fleet_projection(service)
        self.assertEqual({m["engine"] for m in fleet["running_missions"]},
                         {"codex", "claude"})
        self.assertEqual(fleet["used_slots"], 2)
        self.assertEqual(fleet["available_slots"], 0)
        self.assertEqual(
            {row["health"] for row in fleet["engines"]},
            {"unobserved"})
        for engine in ("codex", "claude"):
            record_canary_event(self.graph, {
                "engine": engine, "passed": True,
                "latency_ms": 1, "observed_at": time.time(),
            })
        fleet = cockpit_fleet_projection(service)
        self.assertGreater(fleet["available_slots"], 0)
        self.assertEqual(fleet["stages"], ["RUN", "VERIFY", "REVIEW", "DELIVER"])


class FleetHostExecutionEvidenceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        state_root = self.root / "state"
        state_root.mkdir()
        (state_root / "hosts.json").write_text(json.dumps({"hosts": [{
            "name": "studio", "destination": "runner@studio",
            "repository_path": "/srv/agent-os", "engines": ["codex", "claude"],
            "os": "darwin", "architecture": "arm64", "version": "15.6",
            "capabilities": ["git"],
        }]}))
        self.service = self.make_service(engines={"codex": object(), "claude": object()})
        self.identity = hosts_registry_identity(load_hosts(state_root))

    def rows(self):
        hosts = cockpit_fleet_projection(self.service)["doctor"]["hosts"]
        self.assertTrue(hosts["configured"])
        return {row["engine"]: row for row in hosts["hosts"][0]["engines"]}

    def test_execution_ready_requires_a_passed_canary_for_the_exact_pair(self):
        rows = self.rows()
        for row in rows.values():
            self.assertEqual(row["status"], "not_probed")
            self.assertIs(row["execution_ready"], False)
            self.assertIsNone(row["executable_ready"])
        for key in (("studio", "codex", "old-registry"), ("other", "codex", self.identity),
                    ("studio", "grok", self.identity)):
            with self.subTest(key=key):
                self.service._remote_canary_bindings.clear()
                self.service._remote_canary_bindings[key] = "digest"
                self.assertFalse(any(r["execution_ready"] for r in self.rows().values()))
        self.service._remote_canary_bindings.clear()
        self.service._remote_canary_bindings[("studio", "codex", self.identity)] = "digest"
        rows = self.rows()
        self.assertEqual(rows["codex"]["status"], "execution_ready")
        self.assertIs(rows["codex"]["execution_ready"], True)
        self.assertEqual(rows["codex"]["execution"]["profile_binding"], "digest")
        self.assertEqual(rows["claude"]["status"], "not_probed")
        self.assertIs(rows["claude"]["execution_ready"], False)

    def test_memory_parking_fails_only_its_pair_with_a_redacted_reason(self):
        for engine in ("codex", "claude"):
            self.service._remote_canary_bindings[("studio", engine, self.identity)] = "digest"
        self.service._remote_parking[("studio", "codex")] = (
            "secret sensitive-value " + "x" * 400)
        rows = self.rows()
        self.assertEqual(rows["codex"]["status"], "execution_failed")
        self.assertIs(rows["codex"]["execution_ready"], False)
        self.assertEqual(rows["codex"]["execution"], {
            "state": "failed", "reason": ("secret <redacted> " + "x" * 400)[:300],
            "profile_binding": None})
        self.assertEqual(rows["claude"]["status"], "execution_ready")
        self.assertIs(rows["claude"]["execution_ready"], True)
        self.assertNotIn("sensitive-value", json.dumps(rows))

    def test_durable_park_under_current_registry_fails_only_its_pair(self):
        for engine in ("codex", "claude"):
            self.service._remote_canary_bindings[("studio", engine, self.identity)] = "digest"
        reason = "secret sensitive-value " + "durable failure " * 100
        self.assertTrue(self.service._durable_park_canary_failure(
            ("studio", "codex"), reason, self.identity, force=True))
        rows = self.rows()
        self.assertEqual(rows["codex"]["status"], "execution_failed")
        self.assertIs(rows["codex"]["execution_ready"], False)
        self.assertEqual(rows["codex"]["execution"], {
            "state": "parked", "reason": ("secret <redacted> " + "durable failure " * 100)[:300],
            "profile_binding": None})
        self.assertEqual(rows["claude"]["status"], "execution_ready")
        self.assertNotIn("sensitive-value", json.dumps(cockpit_fleet_projection(self.service)))
