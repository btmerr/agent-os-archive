"""Progress health from files (Progress R11).

Fixtures write the watchdog status, the deployment attestation, the worker
heartbeat and the end-to-end check state in the shapes production writes them,
into a disposable state root, and read them back with an injected clock.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import progress_health
from agentos.progress_health import read_health

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
DEPLOYED = "3f807ced1b2a4c5d6e7f8091a2b3c4d5e6f70812"
RED = "9c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9d"
CLEAR = {"serve_readiness": None, "front_door": None, "worker_heartbeat": None, "low_disk": None}


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def watchdog(self, findings=None, *, at=NOW - 60, context=None, **extra):
        status = {"schema": "agentos.infra-watchdog-status.v1", "at": at,
                  "findings": dict(CLEAR) if findings is None else findings,
                  "context": {"gate_running": False, "origin_main_tip": DEPLOYED[:9]}
                  if context is None else context, **extra}
        if at is ...:
            del status["at"]
        self.write("infra-watchdog/status.json", status)

    def deploy(self, **fields):
        self.write("continuous-deploy.json", {
            "schema": "agentos.continuous-deploy.v1", "deployed_commit": DEPLOYED,
            "checkout": "/srv/deploy-checkout", "proved_at": NOW - 7200, **fields})

    def heartbeat(self, **fields):
        self.write("worker-heartbeat.json", {
            "schema": "agentos.worker-heartbeat.v1", "pid": 4242, "at": NOW - 12,
            "worker_started_at": NOW - 9000, "canaries_ready": True,
            "verifying_reviewing": ["01JBUILDVERIFYING", "01JBUILDREVIEWING"],
            "driver_last_tick_at": NOW - 3, "active_build_count": 2, **fields})

    def e2e(self, *records):
        self.write("e2e-check.json", {"last_started": NOW - 900, "run": None, "recent": list(records)})

    def everything(self):
        self.watchdog()
        self.deploy(failed_candidate={"commit": RED, "detail": "tests.test_corpus failed",
                                      "failed_at": NOW - 600, "failed_modules": ["test_corpus"]})
        self.heartbeat()
        self.e2e(result("passed", NOW - 7300, "merged"), result("skipped", NOW - 5000, "a core release is pending"),
                 result("failed", NOW - 3700, "no merge within 90 min (stuck in planning)"),
                 result("passed", NOW - 100, "merged"))

    def health(self, now=NOW):
        return read_health(self.root, clock=lambda: now)


def result(outcome, finished_at, reason):
    return {"started_at": finished_at - 1500, "finished_at": finished_at, "outcome": outcome,
            "reason": reason, "stage": "merged", "idea_id": "01JIDEA", "mission_id": "01JBUILD",
            "minutes": 25.0}


class VerdictTest(Case):
    def test_fresh_clear_findings_are_healthy(self):
        self.watchdog()
        health = self.health()
        self.assertEqual(health["verdict"], "healthy")
        self.assertEqual(health["findings"], [])
        self.assertEqual(health["reason"], "Every watchdog check is clear.")
        self.assertTrue(health["watchdog"]["fresh"])

    def test_fresh_serving_or_front_door_failures_are_down(self):
        for key in ("serve_readiness", "serve_hung", "front_door"):
            with self.subTest(key=key):
                self.watchdog({**CLEAR, key: "readiness returned HTTP 503", "low_disk": "4 GB free"})
                health = self.health()
                self.assertEqual(health["verdict"], "down")
                self.assertEqual(health["findings"][0]["key"], key)
                self.assertEqual(health["findings"][0]["severity"], "down")
                self.assertTrue(health["reason"].endswith(": readiness returned HTTP 503"), health["reason"])

    def test_other_fresh_findings_are_degraded(self):
        self.watchdog({**CLEAR, "low_disk": "4 GB free on /data", "brand_new_check": "something new"})
        health = self.health()
        self.assertEqual(health["verdict"], "degraded")
        self.assertEqual({item["severity"] for item in health["findings"]}, {"degraded"})
        self.assertEqual(health["reason"], "Brand new check: something new")

    def test_missing_status_is_unknown(self):
        health = self.health()
        self.assertEqual(health["verdict"], "unknown")
        self.assertEqual(health["watchdog"]["problem"], "missing")
        self.assertEqual(health["reason"], "The watchdog has not written a status yet.")

    def test_malformed_status_is_unknown(self):
        cases = {
            "not json": "{not json",
            "a list": "[]",
            "another schema": json.dumps({"schema": "agentos.other.v1", "at": NOW, "findings": {}}),
            "findings not an object": json.dumps({"schema": "agentos.infra-watchdog-status.v1",
                                                  "at": NOW, "findings": ["low_disk"]}),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.write("infra-watchdog/status.json", text)
                health = self.health()
                self.assertEqual(health["verdict"], "unknown")
                self.assertEqual(health["watchdog"]["problem"], "malformed")
                self.assertEqual(health["findings"], [])

    def test_undated_status_is_unknown_and_keeps_its_findings(self):
        for at in (..., None, "2026-11-15T10:00:00Z", True):
            with self.subTest(at=at):
                self.watchdog({**CLEAR, "low_disk": "4 GB free"}, at=at)
                health = self.health()
                self.assertEqual(health["verdict"], "unknown")
                self.assertEqual(health["watchdog"]["problem"], "undated")
                self.assertIsNone(health["watchdog"]["age_seconds"])
                self.assertEqual([item["key"] for item in health["findings"]], ["low_disk"])
                self.assertIn("watchdog.age_seconds", health["unknown"])

    def test_status_older_than_300_seconds_is_unknown_never_healthy(self):
        self.watchdog(at=NOW - 301)
        health = self.health()
        self.assertEqual(health["verdict"], "unknown")
        self.assertEqual(health["watchdog"]["problem"], "stale")
        self.assertFalse(health["watchdog"]["fresh"])
        self.assertEqual(health["watchdog"]["age_seconds"], 301)
        self.assertEqual(health["reason"], "The watchdog's last status is 301 seconds old, older than 300 seconds.")

    def test_300_second_boundary(self):
        self.watchdog(at=NOW - 300)
        self.assertEqual(self.health()["verdict"], "healthy")
        self.assertEqual(self.health(NOW + 0.001)["verdict"], "unknown")
        self.watchdog({**CLEAR, "front_door": "asset /app.js returned 404"}, at=NOW - 300)
        self.assertEqual(self.health()["verdict"], "down")
        self.assertEqual(self.health(NOW + 0.001)["verdict"], "unknown")

    def test_status_dated_in_the_future_is_unknown(self):
        self.watchdog(at=NOW + 5)
        self.assertEqual(self.health()["verdict"], "healthy")
        self.watchdog(at=NOW + 60)
        health = self.health()
        self.assertEqual((health["verdict"], health["watchdog"]["problem"]), ("unknown", "future"))


class FindingTest(Case):
    def test_every_open_finding_has_a_readable_label_and_its_message(self):
        self.watchdog({
            "serve_readiness": None, "low_disk": "4 GB free on /data", "worker_heartbeat": "",
            "main_red_parked": "main is red at 9c1d2e3f: test_corpus", "silent_park": False,
            "verification_overrun.01JBUILDSLOW": "verifying for 95 min",
            "incident.ab12cd": "driver_advance failed 3 times",
            "log_signal.db_timeout_rate": "12 PostgreSQL timeouts in 5 min",
            "brand_new_check": "a check this module has never heard of",
            "structured_check": {"count": 3, "oldest": "01JA"},
        })
        findings = {item["key"]: item for item in self.health()["findings"]}
        self.assertEqual(set(findings), {
            "low_disk", "main_red_parked", "verification_overrun.01JBUILDSLOW", "incident.ab12cd",
            "log_signal.db_timeout_rate", "brand_new_check", "structured_check"})
        self.assertEqual(findings["low_disk"]["label"], "Disk space")
        self.assertEqual(findings["low_disk"]["message"], "4 GB free on /data")
        self.assertEqual(findings["main_red_parked"]["label"], "Release candidate")
        self.assertEqual(findings["verification_overrun.01JBUILDSLOW"]["label"],
                         "Build verification time (01JBUILDSLOW)")
        self.assertEqual(findings["log_signal.db_timeout_rate"]["label"], "Core log signal (db_timeout_rate)")
        self.assertEqual(findings["brand_new_check"]["label"], "Brand new check")
        self.assertEqual(findings["brand_new_check"]["message"], "a check this module has never heard of")
        self.assertEqual(findings["structured_check"]["label"], "Structured check")
        self.assertEqual(json.loads(findings["structured_check"]["message"]), {"count": 3, "oldest": "01JA"})


class FactsTest(Case):
    def test_health_carries_every_status_detail(self):
        self.everything()
        health = self.health()
        self.assertEqual(health["schema"], "agentos.progress-health.v1")
        self.assertEqual(health["observed_at"], NOW)
        self.assertEqual(health["watchdog"]["age_seconds"], 60)
        self.assertEqual(health["deploy"]["deployed_commit"], DEPLOYED)
        self.assertEqual(health["deploy"]["deployed_age_seconds"], 7200)
        self.assertEqual(health["deploy"]["failed_candidate"], {
            "commit": RED, "detail": "tests.test_corpus failed", "failed_at": NOW - 600,
            "age_seconds": 600, "failed_modules": ["test_corpus"]})
        self.assertEqual(health["deploy"]["main_tip"], DEPLOYED[:9])
        self.assertTrue(health["deploy"]["main_tip_deployed"])
        self.assertEqual(health["deploy"]["gate"], "idle")
        self.assertEqual(health["worker"]["pid"], 4242)
        self.assertEqual(health["worker"]["heartbeat_age_seconds"], 12)
        self.assertEqual(health["worker"]["verifying_reviewing"], ["01JBUILDVERIFYING", "01JBUILDREVIEWING"])
        self.assertEqual(health["worker"]["driver_tick_age_seconds"], 3)
        self.assertEqual(health["worker"]["active_build_count"], 2)
        self.assertEqual(health["end_to_end"]["latest"],
                         {"outcome": "passed", "at": NOW - 100, "reason": "merged", "minutes": 25.0})
        self.assertEqual([(item["outcome"], item["reason"]) for item in health["end_to_end"]["recent"]],
                         [("passed", "merged"), ("failed", "no merge within 90 min (stuck in planning)")])
        self.assertEqual(health["unknown"], [])

    def test_gate_running_and_an_undeployed_tip(self):
        self.everything()
        self.watchdog(context={"gate_running": True, "origin_main_tip": "a1b2c3d4e"})
        deploy = self.health()["deploy"]
        self.assertEqual((deploy["gate"], deploy["main_tip"], deploy["main_tip_deployed"]),
                         ("running", "a1b2c3d4e", False))

    def test_absent_facts_are_explicit_unknowns(self):
        health = self.health()
        self.assertEqual(health["verdict"], "unknown")
        self.assertEqual(health["unknown"], sorted([
            "watchdog.age_seconds", "deploy.deployed_commit", "deploy.deployed_age_seconds",
            "deploy.failed_candidate", "deploy.main_tip", "deploy.gate", "worker.pid",
            "worker.heartbeat_age_seconds", "worker.verifying_reviewing", "end_to_end.latest",
            "end_to_end.latest.at", "end_to_end.latest.reason"]))
        for section, keys in (("deploy", ("deployed_commit", "deployed_age_seconds", "failed_candidate",
                                           "main_tip", "gate")),
                              ("worker", ("pid", "heartbeat_age_seconds", "verifying_reviewing")),
                              ("end_to_end", ("latest",))):
            for key in keys:
                self.assertIn(key, health[section])
                self.assertIsNone(health[section][key], f"{section}.{key}")

    def test_an_empty_main_tip_and_an_undated_failure_stay_unknown(self):
        self.everything()
        self.watchdog(context={"gate_running": False, "origin_main_tip": ""})
        self.deploy(failed_candidate={"commit": RED, "detail": "gate failed"})
        health = self.health()
        self.assertIsNone(health["deploy"]["main_tip"])
        self.assertIsNone(health["deploy"]["failed_candidate"]["age_seconds"])
        self.assertEqual(health["unknown"], ["deploy.failed_candidate.age_seconds", "deploy.main_tip"])

    def test_no_failed_candidate_is_known_none(self):
        self.everything()
        self.deploy()
        health = self.health()
        self.assertIsNone(health["deploy"]["failed_candidate"])
        self.assertNotIn("deploy.failed_candidate", health["unknown"])

    def test_end_to_end_falls_back_to_the_watchdog_summary_without_a_time(self):
        self.everything()
        (self.root / "e2e-check.json").unlink()
        self.watchdog(context={"gate_running": False, "origin_main_tip": DEPLOYED[:9], "e2e_check": {
            "status": "idle", "passed_in_a_row": 0,
            "recent": [{"outcome": "passed", "minutes": 20.0, "reason": "merged"},
                       {"outcome": "failed", "minutes": 90.0, "reason": "planning failed: timeout"}]}})
        end_to_end = self.health()["end_to_end"]
        self.assertEqual(end_to_end["source"], "watchdog")
        self.assertEqual(end_to_end["latest"],
                         {"outcome": "failed", "at": None, "reason": "planning failed: timeout", "minutes": 90.0})
        self.assertIn("end_to_end.latest.at", self.health()["unknown"])

    def test_value_is_json_compatible(self):
        self.everything()
        self.watchdog({**CLEAR, "structured_check": {"nested": [1, 2]}})
        health = self.health()
        self.assertEqual(json.loads(json.dumps(health, allow_nan=False)), health)


class IsolationTest(Case):
    def test_missing_or_malformed_deployment_keeps_the_other_facts(self):
        for text in (None, "{broken", "[1, 2]"):
            with self.subTest(text=text):
                self.everything()
                path = self.root / "continuous-deploy.json"
                if text is None:
                    path.unlink()
                else:
                    path.write_text(text)
                health = self.health()
                self.assertFalse(health["deploy"]["available"])
                self.assertEqual(health["deploy"]["problem"], "missing" if text is None else "malformed")
                self.assertIsNone(health["deploy"]["deployed_commit"])
                self.assertIn("deploy.failed_candidate", health["unknown"])
                self.assertEqual(health["verdict"], "healthy")
                self.assertEqual(health["deploy"]["main_tip"], DEPLOYED[:9])
                self.assertEqual(health["worker"]["pid"], 4242)
                self.assertEqual(health["end_to_end"]["latest"]["reason"], "merged")

    def test_missing_or_malformed_heartbeat_keeps_the_other_facts(self):
        wrong_schema = json.dumps({"schema": "agentos.other.v1", "pid": 4242, "at": NOW})
        for text in (None, "{broken", wrong_schema):
            with self.subTest(text=text):
                self.everything()
                path = self.root / "worker-heartbeat.json"
                if text is None:
                    path.unlink()
                else:
                    path.write_text(text)
                health = self.health()
                self.assertFalse(health["worker"]["available"])
                self.assertIsNone(health["worker"]["pid"])
                self.assertIsNone(health["worker"]["verifying_reviewing"])
                self.assertIn("worker.heartbeat_age_seconds", health["unknown"])
                self.assertEqual(health["verdict"], "healthy")
                self.assertEqual(health["deploy"]["deployed_age_seconds"], 7200)
                self.assertEqual(health["deploy"]["failed_candidate"]["commit"], RED)

    def test_ages_use_the_injected_clock(self):
        self.everything()
        with mock.patch.object(progress_health.time, "time", side_effect=AssertionError("wall clock read")):
            later = self.health(NOW + 1000)
        self.assertEqual(later["observed_at"], NOW + 1000)
        self.assertEqual(later["watchdog"]["age_seconds"], 1060)
        self.assertEqual(later["deploy"]["deployed_age_seconds"], 8200)
        self.assertEqual(later["deploy"]["failed_candidate"]["age_seconds"], 1600)
        self.assertEqual(later["worker"]["heartbeat_age_seconds"], 1012)
        self.assertEqual(later["verdict"], "unknown")

    def test_reads_files_only(self):
        self.everything()
        refuse = AssertionError("health must read files only")
        with mock.patch("socket.socket", side_effect=refuse), \
                mock.patch("socket.create_connection", side_effect=refuse), \
                mock.patch("sqlite3.connect", side_effect=refuse), \
                mock.patch("subprocess.Popen", side_effect=refuse), \
                mock.patch("urllib.request.urlopen", side_effect=refuse):
            health = self.health()
        self.assertEqual(health["verdict"], "healthy")
        imported = set()
        for node in ast.walk(ast.parse((ROOT / "agentos" / "progress_health.py").read_text())):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add("." * node.level + (node.module or ""))
        self.assertEqual(imported, {"__future__", "json", "math", "pathlib", "time"})


if __name__ == "__main__":
    unittest.main()
