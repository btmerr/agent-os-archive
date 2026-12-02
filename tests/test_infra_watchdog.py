"""Hermetic proofs for the independent infrastructure watchdog.

Every test injects its observations; nothing here touches the live state
root, the network, or the process table.
"""

import importlib.util
import builtins
import contextlib
from datetime import datetime, timezone
import io
import json
import re
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.factories import NativeGraphCase

_PATH =pathlib.Path(__file__).resolve().parent.parent / "tools" / "infra_watchdog.py"
_SPEC = importlib.util.spec_from_file_location("infra_watchdog", _PATH)
wd = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wd)
# Most ticks here run on a clock weeks ahead (NOW = 1.8e9), so the real temp
# sweep deleted every aos-/agentos- folder on the machine, including other
# test processes' live PostgreSQL data (2026-11-17). Ticks get no real temp
# root; the stale-temp tests pass their own roots.
wd.stale_temp_roots = lambda: []

_INSTALLER_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "tools" / "install-infra-watchdog.py")
_INSTALLER_SPEC = importlib.util.spec_from_file_location(
    "install_infra_watchdog", _INSTALLER_PATH)
installer = importlib.util.module_from_spec(_INSTALLER_SPEC)
_INSTALLER_SPEC.loader.exec_module(installer)


def front_door_fixture(now, *, broken=True, **deployment):
    """The real product check's pages and an identified, fresh Serve response."""
    identity = {"commit": "a" * 40, "tree": "b" * 40, "image_digest": "sha256:" + "c" * 64,
                "machine_id": "machine-1", "instance_id": "instance-1", **deployment}
    readiness = {"status": "ready", "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                 "deployment": identity}
    return {"/api/v1/readiness": (200, "application/json", json.dumps(readiness).encode()),
            "/": (200, "text/html", b'<script src="/app.js"></script>'),
            "/work": (200, "text/html", b'<p>work</p>'),
            "/app.js": (404 if broken else 200, "text/javascript", b"missing" if broken else b"app()")}


class RealTempUntouchedTest(unittest.TestCase):
    def test_future_clock_never_reaches_the_machines_temp_folders(self):
        live = tempfile.mkdtemp(prefix="aos-watchdog-guard-")
        self.addCleanup(os.rmdir, live)
        self.assertEqual(wd.observe_stale_temp(1_800_000_000.0, roots=[], inspector=lambda: set()), [])


class LaunchAgentTest(unittest.TestCase):
    def test_agent_sets_owner_only_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = pathlib.Path(tmp)
            tools = checkout / "tools"
            tools.mkdir()
            (tools / "infra_watchdog.py").touch()

            agent = installer.launch_agent(checkout)

        self.assertEqual(agent["Umask"], 0o077)

    def test_install_completes_after_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            checkout = root / "checkout"
            tools = checkout / "tools"
            tools.mkdir(parents=True)
            script = tools / "infra_watchdog.py"
            script.touch()
            agents = root / "LaunchAgents"
            completed = mock.Mock(returncode=0, stderr="")
            with mock.patch.object(installer, "STATE_ROOT", root / "state"), \
                    mock.patch.object(
                        installer, "_launch_agents_dir",
                        return_value=agents), \
                    mock.patch.object(installer, "_bootout"), \
                    mock.patch.object(installer, "retire_tripwire"), \
                    mock.patch.object(
                        installer.subprocess, "run",
                        return_value=completed), \
                    mock.patch("builtins.print") as emit:
                installer.install(checkout)
            self.assertTrue((agents / f"{installer.LABEL}.plist").exists())
            emit.assert_called_once()
            self.assertIn(str(script), emit.call_args.args[0])


class EtimeParseTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(wd.parse_etime("03:12"), 192)
        self.assertEqual(wd.parse_etime("01:02:03"), 3723)
        self.assertEqual(wd.parse_etime("3-18:59:02"),
                         3 * 86400 + 18 * 3600 + 59 * 60 + 2)
        self.assertIsNone(wd.parse_etime("garbage"))


class HeartbeatTest(unittest.TestCase):
    def test_fresh_is_quiet_stale_pages(self):
        self.assertIsNone(wd.evaluate_heartbeat({"at": 1000.0}, 1200.0))
        finding = wd.evaluate_heartbeat({"at": 1000.0, "pid": 7}, 1400.0)
        self.assertIn("stale 400s", finding)


class RedParkTest(unittest.TestCase):
    def test_young_red_is_quiet(self):
        state = {"deployed_commit": "aaa",
                 "failed_candidate": {"commit": "bbb", "failed_at": 900.0,
                                      "detail": "gate exited 1"}}
        self.assertIsNone(wd.evaluate_red_park(state, 900.0 + 60))

    def test_old_red_pages_with_commit_and_detail(self):
        state = {"deployed_commit": "aaa",
                 "failed_candidate": {"commit": "bbb123456789",
                                      "failed_at": 0.0,
                                      "detail": "gate exited 1"}}
        finding = wd.evaluate_red_park(state, wd.RED_PARK_MAX_AGE + 1)
        self.assertIn("bbb123456", finding)
        self.assertIn("gate exited 1", finding)

    def test_recovered_red_is_quiet(self):
        state = {"deployed_commit": "bbb",
                 "failed_candidate": {"commit": "bbb", "failed_at": 0.0}}
        self.assertIsNone(wd.evaluate_red_park(state, 10 ** 9))

    def test_a_green_gate_after_the_red_supersedes_it(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = {"deployed_commit": "a" * 40,
                 "failed_candidate": {"commit": "b" * 40, "failed_at": 100.0}}
        self.assertFalse(wd.superseded_red(root, state))
        receipts = root / "verification-evidence" / "deploy"
        receipts.mkdir(parents=True)

        def receipt(commit, passed, at, suffix=".json"):
            path = receipts / (commit + suffix)
            path.write_text(json.dumps({"result": {"passed": passed}}))
            os.utime(path, (at, at))
        receipt("b" * 40, False, 150.0)  # the red's own receipt
        receipt("c" * 40, True, 50.0)  # green, but older than the red
        receipt("d" * 40, True, 200.0, ".verdict.json")  # not a gate receipt
        self.assertFalse(wd.superseded_red(root, state))
        receipt("e" * 40, True, 200.0)
        self.assertTrue(wd.superseded_red(root, state))
        self.assertFalse(wd.superseded_red(root, {"failed_candidate": {"commit": "b" * 40}}))


class GateRunningProbeTest(unittest.TestCase):
    def test_the_probe_counts_release_gates_and_image_builds_as_a_gate(self):
        with mock.patch.object(wd.subprocess, "run", return_value=mock.Mock(stdout="")) as run:
            self.assertFalse(wd._gate_running())
        pattern = re.compile(run.call_args.args[0][2])
        for command in ("/usr/local/bin/python3 -B tools/release_gate.py --gate-module test_x",
                        "python3 -B tools/test_gate.py --shard 3",
                        "flyctl deploy --app agentos-core --config fly.core.toml --build-only --push"):
            self.assertTrue(pattern.search(command), command)
        for command in ("python3 tools/infra_watchdog.py", "flyctl machine list --app agentos-core"):
            self.assertFalse(pattern.search(command), command)


class SilentParkTest(unittest.TestCase):
    def test_undeployed_unred_idle_tip_pages(self):
        finding = wd.evaluate_silent_park(
            "abc123456", "def123456789", "ghi123456789", gate_running=False)
        self.assertIn("silent park", finding)

    def test_running_gate_or_known_tip_is_quiet(self):
        self.assertIsNone(wd.evaluate_silent_park(
            "abc123456", "def", "ghi", gate_running=True))
        self.assertIsNone(wd.evaluate_silent_park(
            "abc123456", "abc123456789", "ghi", gate_running=False))
        self.assertIsNone(wd.evaluate_silent_park(
            "abc123456", "def", "abc123456789", gate_running=False))
        self.assertIsNone(wd.evaluate_silent_park(
            "", "def", "ghi", gate_running=False))
        self.assertIsNone(wd.evaluate_silent_park(
            "abc123456", "def", "ghi", gate_running=False, held="release window"))

    def test_a_release_in_progress_holds_the_tip(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(wd.silent_park_hold(root, {}, 1000.0))
            self.assertIn("release window", wd.silent_park_hold(root, {"fly_core": {"proved_at": 400.0}}, 1000.0))
            self.assertIsNone(wd.silent_park_hold(root, {"fly_core": {"proved_at": 1000.0 - 3600}}, 1000.0))
            pathlib.Path(root, "policy.json").write_text(
                json.dumps({"deploy.core_auto_release_min_interval_seconds": 0}))
            self.assertIn("activated", wd.silent_park_hold(root, {"fly_core": {"proved_at": 1000.0 - 5}}, 1000.0),
                          "the activation window holds even with no release window")
            pathlib.Path(root, "fly-core-pending-release.json").write_text("{}")
            self.assertIn("pending", wd.silent_park_hold(root, {"fly_core": {"proved_at": 1000.0 - 3600}}, 1000.0))

    def test_a_release_waiting_for_running_work_holds_the_tip(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIn("running work", wd.silent_park_hold(root, {"idle_hold": {"commit": "c", "since": 900.0}}, 1000.0))
            self.assertIsNone(wd.silent_park_hold(
                root, {"idle_hold": {"commit": "c", "since": 1000.0 - wd.IDLE_HOLD_MAX_SECONDS - 601}}, 1000.0),
                "a hold past its cap is a park again")

    def test_a_release_waiting_for_the_worker_image_holds_the_tip(self):
        from agentos import worker_release
        self.assertEqual(wd.WORKER_HOLD_MAX_SECONDS, worker_release.HOLD_MAX_SECONDS)
        with tempfile.TemporaryDirectory() as root:
            hold = {"commit": "c", "reason": "worker_hosts_busy"}
            self.assertIn("worker image", wd.silent_park_hold(root, {"worker_hold": {**hold, "since": 900.0}}, 1000.0))
            self.assertIsNone(wd.silent_park_hold(
                root, {"worker_hold": {**hold, "since": 1000.0 - wd.WORKER_HOLD_MAX_SECONDS - 601}}, 1000.0),
                "a hold past its cap is a park again")

    def test_a_release_running_the_protected_check_holds_the_tip(self):
        from agentos import core_release
        self.assertEqual(wd.ASSURANCE_HOLD_MAX_SECONDS, core_release.ASSURANCE_HOLD_MAX_SECONDS)
        with tempfile.TemporaryDirectory() as root:
            hold = {"commit": "c", "since": 900.0}
            self.assertIn("protected assurance", wd.silent_park_hold(root, {"assurance_hold": hold}, 1000.0))
            self.assertIsNone(wd.silent_park_hold(
                root, {"assurance_hold": {**hold, "since": 1000.0 - wd.ASSURANCE_HOLD_MAX_SECONDS - 601}}, 1000.0),
                "a hold past its cap is a park again")

    def test_release_window_holds_the_tip_on_purpose(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(wd.release_window_hold(root, {}, 1000.0))
            self.assertIsNone(wd.release_window_hold(root, {"fly_core": {"proved_at": "soon"}}, 1000.0))
            self.assertIn("release window", wd.release_window_hold(root, {"fly_core": {"proved_at": 400.0}}, 1000.0))
            self.assertIsNone(wd.release_window_hold(root, {"fly_core": {"proved_at": 1000.0 - 1800}}, 1000.0))
            pathlib.Path(root, "policy.json").write_text(
                json.dumps({"deploy.core_auto_release_min_interval_seconds": 0}))
            self.assertIsNone(wd.release_window_hold(root, {"fly_core": {"proved_at": 999.0}}, 1000.0))


class WedgeTest(unittest.TestCase):
    FLAT = "gate watchdog: shard 9 cpu_time_delta=0.00s output_delta_bytes=0"
    BUSY = "gate watchdog: shard 9 cpu_time_delta=3.41s output_delta_bytes=291"

    def test_sustained_flatness_pages(self):
        lines = [self.BUSY] + [self.FLAT] * wd.WEDGE_FLAT_REPORTS
        self.assertIn("shard 9", wd.evaluate_wedge(lines))

    def test_short_git_heavy_quiet_stretch_does_not_page(self):
        # Proven-live 2026-08-10: healthy shards go flat 2-4 reports while
        # git children churn; only sustained flatness is a wedge.
        lines = [self.FLAT] * (wd.WEDGE_FLAT_REPORTS - 1)
        self.assertIsNone(wd.evaluate_wedge(lines))
        self.assertIsNone(wd.evaluate_wedge(
            [self.FLAT] * (wd.WEDGE_FLAT_REPORTS - 1) + [self.BUSY]))

    def test_trickle_cpu_still_pages(self):
        trickle = ("gate watchdog: shard 4 cpu_time_delta=0.21s "
                   "output_delta_bytes=0")
        self.assertIn("shard 4", wd.evaluate_wedge(
            [trickle] * wd.WEDGE_FLAT_REPORTS))


class OrphanTest(unittest.TestCase):
    def test_old_launchd_test_process_pages(self):
        rows = [(671, 1, wd.ORPHAN_MAX_AGE + 60,
                 "Python -m unittest tests.test_service_loop -v")]
        finding = wd.evaluate_orphans(rows, 0)
        self.assertIn("671", finding)

    def test_young_or_parented_or_unrelated_is_quiet(self):
        rows = [
            (1, 1, wd.ORPHAN_MAX_AGE + 60, "launchd"),
            (2, 500, wd.ORPHAN_MAX_AGE + 60, "Python -m unittest tests.x"),
            (3, 1, 60, "Python -m unittest tests.x"),
            (4, 1, None, "Python -m unittest tests.x"),
        ]
        self.assertIsNone(wd.evaluate_orphans(rows, 0))


class OrphanedWorkerTest(unittest.TestCase):
    def test_reparented_worker_older_than_threshold_pages(self):
        rows = [(818, 1, wd.ORPHANED_WORKER_MIN_AGE + 5,
                 "/usr/bin/python3 -B -m agentos worker")]
        finding = wd.evaluate_orphaned_workers(rows)
        self.assertIn("818", finding)
        self.assertIn("orphaned agentos worker", finding)

    def test_live_non_1_parent_is_quiet(self):
        rows = [(818, 500, wd.ORPHANED_WORKER_MIN_AGE + 5,
                 "/usr/bin/python3 -B -m agentos worker")]
        self.assertIsNone(wd.evaluate_orphaned_workers(rows))

    def test_young_reparented_worker_is_quiet(self):
        # Within the grace window the worker's own parent-loss shutdown
        # (agentos/worker.py) may still be mid-exit -- not yet a page.
        rows = [(818, 1, wd.ORPHANED_WORKER_MIN_AGE - 1,
                 "/usr/bin/python3 -B -m agentos worker")]
        self.assertIsNone(wd.evaluate_orphaned_workers(rows))

    def test_unrelated_reparented_process_is_quiet(self):
        rows = [
            (1, 1, wd.ORPHANED_WORKER_MIN_AGE + 60, "launchd"),
            (2, 1, wd.ORPHANED_WORKER_MIN_AGE + 60,
             "Python -m unittest tests.x"),
            (3, 1, None, "/usr/bin/python3 -B -m agentos worker"),
        ]
        self.assertIsNone(wd.evaluate_orphaned_workers(rows))

    def test_multiple_orphans_are_all_named(self):
        rows = [
            (818, 1, wd.ORPHANED_WORKER_MIN_AGE + 5,
             "/usr/bin/python3 -B -m agentos worker"),
            (819, 1, wd.ORPHANED_WORKER_MIN_AGE + 9,
             "/usr/bin/python3 -B -m agentos worker"),
        ]
        finding = wd.evaluate_orphaned_workers(rows)
        self.assertIn("818", finding)
        self.assertIn("819", finding)


class FlakyModulesTest(unittest.TestCase):
    def test_three_rescues_in_window_page(self):
        now = 1_000_000.0
        history = [
            {"at": now - 3600 * i, "candidate": f"c{i}",
             "rescued_modules": ["test_alpha"]}
            for i in range(3)
        ]
        finding = wd.evaluate_flaky_modules(history, now)
        self.assertIn("test_alpha", finding)

    def test_two_rescues_or_stale_window_stay_quiet(self):
        now = 1_000_000.0
        self.assertIsNone(wd.evaluate_flaky_modules(
            [{"at": now, "rescued_modules": ["test_alpha"]}] * 2, now))
        stale = [{"at": now - wd.RESCUE_WINDOW_SECONDS - 1,
                  "rescued_modules": ["test_alpha"]}] * 5
        self.assertIsNone(wd.evaluate_flaky_modules(stale, now))
        self.assertIsNone(wd.evaluate_flaky_modules([], now))
        self.assertIsNone(wd.evaluate_flaky_modules({"not": "a list"}, now))


class DiskTest(unittest.TestCase):
    def test_floor_relative_threshold_and_message(self):
        gib = 1024 ** 3
        with mock.patch("agentos.storage.runtime_health.disk_floor_bytes", return_value=10 * gib):
            for free in (9 * gib, 10 * gib, 11 * gib, 12 * gib - 1):
                with self.subTest(free=free):
                    finding = wd.evaluate_disk(free)
                    self.assertIn(f"{free / gib:.1f} GiB free", finding)
                    self.assertIn("execution floor 10.0 GiB", finding)
                    self.assertIn("below the floor Builds stop dispatching and releases defer", finding)
            for free in (12 * gib, 12 * gib + 1, 13 * gib):
                with self.subTest(free=free):
                    self.assertIsNone(wd.evaluate_disk(free))

    def assert_fallback_threshold(self):
        self.assertIn("low on disk", wd.evaluate_disk(wd.LOW_DISK_BYTES - 1))
        self.assertIsNone(wd.evaluate_disk(wd.LOW_DISK_BYTES))
        self.assertIsNone(wd.evaluate_disk(wd.LOW_DISK_BYTES + 1))

    def test_zero_floor_uses_fixed_threshold(self):
        with mock.patch.dict(os.environ, AGENTOS_DISK_FLOOR_BYTES="0"):
            self.assert_fallback_threshold()

    def test_floor_read_failure_uses_fixed_threshold(self):
        with mock.patch("agentos.storage.runtime_health.disk_floor_bytes", side_effect=RuntimeError("unreadable")):
            self.assert_fallback_threshold()


class FactoryReportTest(unittest.TestCase):
    """The daily factory report behind /pulse pages when it stops refreshing."""

    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 11, 7, 20, 0, tzinfo=timezone.utc).timestamp()

    def report(self, hours_old):
        from agentos.pulse import _REPORT_SECTIONS, FACTORY_REPORT_SCHEMA
        generated = datetime.fromtimestamp(self.now - hours_old * 3600, timezone.utc)
        stamp = generated.isoformat().replace("+00:00", "Z")
        (self.root / "analytics").mkdir(exist_ok=True)
        (self.root / "analytics" / f"factory-{stamp[:10]}.json").write_text(json.dumps(
            {"schema": FACTORY_REPORT_SCHEMA, "generated_at": stamp,
             **{section: {} for section in _REPORT_SECTIONS}}))

    def walking(self, started_ago):
        (self.root / "reports").mkdir(exist_ok=True)
        (self.root / "reports" / "factory-workspace.status.json").write_text(json.dumps(
            {"state": "running", "started": self.now - started_ago}))

    def finding(self):
        return wd.factory_report_finding(wd.observe_factory_report(str(self.root), self.now))

    def test_a_fresh_report_is_quiet(self):
        self.report(hours_old=20)
        self.assertIsNone(self.finding())

    def test_a_report_past_36_hours_pages_with_its_age_and_runbook(self):
        self.report(hours_old=40)
        finding = self.finding()
        self.assertIn("factory report is 40 h old", finding)
        self.assertIn("docs/runbooks/stale-factory-report.md", finding)

    def test_a_missing_report_pages_and_a_running_refresh_holds_any_page(self):
        self.assertIn("factory report unavailable (no_report)", self.finding())
        # A refresh in progress proves nothing yet: neither page nor clear.
        self.walking(started_ago=600)
        self.assertIs(self.finding(), wd.HOLD)
        # Past the walk's time limit the supervisor stopped it.
        self.walking(started_ago=2 * 3600)
        self.assertIn("no_report", self.finding())

    def test_a_stale_report_with_a_running_refresh_holds_and_a_fresh_one_clears(self):
        self.report(hours_old=40)
        self.walking(started_ago=600)
        self.assertIs(self.finding(), wd.HOLD)
        self.report(hours_old=0)
        self.assertIsNone(self.finding())

    def test_an_unobservable_report_holds_any_page(self):
        self.assertIs(wd.factory_report_finding(None), wd.HOLD)

    def test_it_pages_at_default_priority(self):
        pager = mock.Mock()
        wd.page_findings(pager, {"factory_report": "factory report is 40 h old"})
        pager.page.assert_called_once_with(
            "factory_report", "factory report is 40 h old", priority="default")


class AssetExtractionTest(unittest.TestCase):
    def test_extracts_local_script_and_css_only(self):
        page = ('<html><head><link rel="stylesheet" href="/app.css">'
                '<script src="/shared.js?v=3"></script>'
                '<script src="https://cdn.example/x.js"></script>'
                '</head><body></body></html>')
        self.assertEqual(wd.extract_assets(page), ["/app.css", "/shared.js"])


class ReadinessLatencyTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("AGENTOS_STATE_ROOT"))))
        (self.root / "infra-watchdog").mkdir()
        self.payload = {"latency_slo": "failed", "build": {"exact": True},
                        "critical_dependencies": dict(zip(
                            ("db", "schema", "worker", "cache", "heartbeat"),
                            ("ready", "complete", "healthy", "degraded", "fresh")))}
        self.http_error = False
        self.error = None
        self.response = (503, "application/json", json.dumps(self.payload).encode())
        for name, value in {
            "_observation_snapshot": (None, None), "Pager": mock.Mock(deliveries={}),
            "_agent_token": None, "_gate_running": False, "_origin_main_tip": None,
            "_process_rows": [], "_port_owner": None, "observe_deploy_lag": {},
            "observe_stale_temp": [], "observe_stale_leftovers": [],
            "observe_e2e_check": ({}, None),
        }.items():
            self.enterContext(mock.patch.object(wd, name, return_value=value))
        self.enterContext(mock.patch("agentos.live_proof.check_state", return_value={}))
        self.enterContext(mock.patch("agentos.storage.runtime.selected_config", return_value=None))
        self.enterContext(mock.patch.object(wd, "_http_fetch", side_effect=self.fetch))
        self.enterContext(mock.patch("builtins.print"))

    def fetch(self, path):
        if path != "/api/v1/readiness":
            return 200, "text/html", b"<p>ok</p>"
        if self.error:
            raise self.error
        if self.http_error:
            raise wd.urllib.error.HTTPError(
                path, 503, "Service Unavailable", {}, io.BytesIO(self.response[2]))
        return self.response

    def tick(self, now):
        return wd.run_tick(str(self.root), now=now)["serve_readiness"]

    def test_slow_tuple_and_http_error_are_quiet_for_two_ticks(self):
        for http_error in (False, True):
            with self.subTest(http_error=http_error):
                self.http_error = http_error
                observed = wd.observe_front_door(self.fetch, 5000)
                self.assertTrue(observed["slow"])
                self.assertEqual(observed["probe"], "answered")
                self.assertIsNone(self.tick(5000))
                self.assertIsNone(self.tick(5060))
                self.assertFalse((self.root / "infra-watchdog/pending-serve_readiness").exists())

    def test_slow_pages_at_fifteen_minutes(self):
        for now in range(5000, 5900, 60):
            self.assertIsNone(self.tick(now))
        self.assertIsNone(self.tick(5899))
        finding = self.tick(5900)
        self.assertIn("serve is answering", finding)
        self.assertIn("over its 100 ms latency budget", finding)

    def test_other_failures_keep_two_tick_confirmation_and_text(self):
        bad_payloads = [
            {**self.payload, "critical_dependencies": {"db": status}}
            for status in ("failed", "not_configured", "starting")]
        bad_payloads += [{**self.payload, "build": {"exact": exact}} for exact in (False, 1)]
        bad_payloads += [{**self.payload, "latency_slo": "met"},
                         {**self.payload, "critical_dependencies": None},
                         {"latency_slo": "failed"}, [], None]
        bodies = [json.dumps(payload).encode() for payload in bad_payloads] + [b"not JSON"]
        for index, body in enumerate(bodies + [None]):
            with self.subTest(body=body):
                self.root = self.root / str(index)
                (self.root / "infra-watchdog").mkdir(parents=True)
                self.response = (503, "application/json", body)
                self.error = OSError("fixture offline") if body is None else None
                observed = wd.observe_front_door(self.fetch, 5000)
                self.assertFalse(observed["slow"])
                expected = "serve unreachable: fixture offline" if body is None else "serve not ready: HTTP 503"
                self.assertEqual(observed["readiness_finding"], expected)
                self.assertIsNone(self.tick(5000))
                self.assertEqual(self.tick(5060), expected)

    def test_http_error_non_json_keeps_existing_text(self):
        self.http_error = True
        self.response = (503, "text/html", b"unavailable")
        observed = wd.observe_front_door(self.fetch, 5000)
        self.assertFalse(observed["slow"])
        self.assertIsNone(self.tick(5000))
        self.assertEqual(self.tick(5060), "serve not ready: HTTP Error 503: Service Unavailable")

    def test_recovery_and_non_slow_readings_reset_the_slow_window(self):
        slow_response = self.response
        for response in ((200, "application/json", b"{}"),
                         (503, "text/html", b"unavailable")):
            with self.subTest(response=response):
                self.response = slow_response
                self.assertIsNone(self.tick(5000))
                self.response = response
                self.assertIsNone(self.tick(5840))
                self.assertFalse((self.root / "infra-watchdog/episode-serve_readiness-slow.json").exists())
                self.response = slow_response
                for now in range(5900, 6800, 60):
                    self.assertIsNone(self.tick(now))
                self.assertIn("100 ms latency budget", self.tick(6800))
                self.response = (200, "application/json", b"{}")
                self.assertIsNone(self.tick(6860))

    def test_slow_reading_clears_pending_failure_confirmation(self):
        slow_response = self.response
        self.response = (503, "text/html", b"unavailable")
        self.assertIsNone(self.tick(5000))
        self.response = slow_response
        self.assertIsNone(self.tick(5060))
        self.response = (503, "text/html", b"unavailable")
        self.assertIsNone(self.tick(5120))
        self.assertEqual(self.tick(5180), "serve not ready: HTTP 503")

    def test_expected_restart_suppresses_a_mature_slow_streak(self):
        self.assertIsNone(self.tick(5000))
        pending = self.root / "fly-core-pending-release.json"
        pending.write_text("{}")
        self.assertIsNone(self.tick(5900))
        pending.unlink()
        self.assertIn("100 ms latency budget", self.tick(5960))


class FrontDoorTest(unittest.TestCase):
    def test_typed_reading_runs_the_original_check_on_one_identified_instance(self):
        from agentos import system_health
        self.assertEqual(wd.FRONT_DOOR_DEFINITION, system_health.FRONT_DOOR_DEFINITION)
        self.assertEqual(wd.PRODUCT_READING_SCHEMA, system_health.PRODUCT_READING_SCHEMA)
        self.assertEqual(wd.PRODUCT_READING_MAX_AGE, system_health.PRODUCT_READING_MAX_AGE)
        self.assertEqual(wd.BASE_URL, system_health.FRONT_DOOR_BASE_URL)
        for broken in (True, False):
            pages, calls = front_door_fixture(5000, broken=broken), []
            def fetch(path):
                calls.append(path)
                return pages[path]
            observed = wd.observe_front_door(fetch, 5000)
            reading = observed['reading']
            self.assertEqual(reading['status'], 'failed' if broken else 'healthy')
            self.assertEqual(reading['finding'], wd.check_front_door(lambda path: pages[path]))
            self.assertEqual(calls[0], '/api/v1/readiness')
            self.assertEqual(calls[-1], '/api/v1/readiness')
            self.assertIn('/app.js', calls)
            self.assertEqual(reading['target']['commit'], 'a' * 40)
            self.assertEqual(reading['target']['base_url'], wd.BASE_URL)
            self.assertTrue(system_health._valid_product_reading(reading, 5001))

    def test_missing_changed_stale_or_unready_identity_never_establishes_recovery(self):
        base = front_door_fixture(5000, broken=False)
        for changed in ({'commit': 'd' * 40}, {'tree': 'e' * 40}, {'image_digest': 'sha256:' + 'f' * 64},
                        {'machine_id': 'machine-2'}, {'instance_id': 'instance-2'}):
            after = front_door_fixture(5000, broken=False, **changed)['/api/v1/readiness']
            calls = []
            def fetch(path):
                calls.append(path)
                return after if path == '/api/v1/readiness' and len(calls) > 1 else base[path]
            with self.subTest(changed=changed):
                reading = wd.observe_front_door(fetch, 5000)['reading']
                self.assertEqual((reading['status'], reading['target'], reading['reason']),
                                 ('unavailable', None, 'deployment_changed'))
        for response in ((200, 'application/json', b'{}'),
                         front_door_fixture(4700)['/api/v1/readiness'],
                         (503, 'application/json', b'{}')):
            def fetch(path):
                return response if path == '/api/v1/readiness' else base[path]
            with self.subTest(response=response):
                reading = wd.observe_front_door(fetch, 5000)['reading']
                self.assertEqual((reading['status'], reading['target']), ('unavailable', None))
        failed = front_door_fixture(5000)
        failed['/api/v1/readiness'] = (200, 'application/json', b'{}')
        observed = wd.observe_front_door(lambda path: failed[path], 5000)
        self.assertIn('/app.js', observed['finding'], 'missing identity must not silence the actual page')
        self.assertEqual(observed['reading']['status'], 'unavailable')
        calls = []
        def unavailable_after(path):
            calls.append(path)
            return (503, 'application/json', b'{}') if path == '/api/v1/readiness' and len(calls) > 1 else base[path]
        self.assertEqual(wd.observe_front_door(unavailable_after, 5000)['reading']['status'], 'unavailable')

    def test_missing_asset_is_named(self):
        pages = {
            "/": (200, "text/html",
                  b'<script src="/shared.js"></script>'),
            "/work": (200, "text/html", b"<p>ok</p>"),
            "/shared.js": (404, "application/json", b"{}"),
        }
        finding = wd.check_front_door(lambda p: pages[p])
        self.assertIn("/shared.js", finding)

    def test_wrong_mime_is_named(self):
        pages = {
            "/": (200, "text/html", b'<script src="/app.js"></script>'),
            "/work": (200, "text/html", b"<p>ok</p>"),
            "/app.js": (200, "application/json", b"{}"),
        }
        self.assertIn("/app.js", wd.check_front_door(lambda p: pages[p]))

    def test_healthy_closure_is_quiet(self):
        pages = {
            "/": (200, "text/html", b'<script src="/app.js"></script>'),
            "/work": (200, "text/html", b'<link href="/a.css" rel="x">'),
            "/app.js": (200, "text/javascript", b"x"),
            "/a.css": (200, "text/css", b"y"),
        }
        self.assertIsNone(wd.check_front_door(lambda p: pages[p]))


class PagerDedupeTest(unittest.TestCase):
    def test_failed_send_retries_after_restart_even_for_once_pages(self):
        for once in (False, True):
            with self.subTest(once=once), tempfile.TemporaryDirectory() as tmp:
                response = mock.MagicMock()
                response.__enter__.return_value.status = 204
                with mock.patch.object(wd.urllib.request, "urlopen",
                                       side_effect=[OSError("offline"), response]) as post:
                    pager = wd.Pager(tmp, "token", now_fn=lambda: 1000)
                    self.assertFalse(pager.page("cond", "msg", once=once))
                    pending = pathlib.Path(pager._stamp("cond")).read_text().split()
                    self.assertEqual(pending[:2], ["0", "0"])
                    resumed = wd.Pager(tmp, "token", now_fn=lambda: 1060)
                    self.assertTrue(resumed.page("cond", "msg", once=once))
                    self.assertFalse(resumed.page("cond", "msg", once=once))
                    self.assertEqual(post.call_count, 2)
                    episodes = [json.loads(call.args[0].data)["episode"] for call in post.call_args_list]
                    self.assertEqual(episodes, [pending[2], pending[2]])

    def test_missing_token_or_unaccepted_http_is_not_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(wd.urllib.request, "urlopen") as post:
                self.assertFalse(wd.Pager(tmp, "").page("cond", "msg"))
                post.assert_not_called()
            response = mock.MagicMock()
            response.__enter__.return_value.status = 503
            with mock.patch.object(wd.urllib.request, "urlopen", return_value=response):
                self.assertFalse(wd.Pager(tmp, "token").page("cond", "msg"))

    def test_failed_clear_remains_retryable_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            recover = mock.Mock(side_effect=[False, True])
            pager = wd.Pager(tmp, "token", send=lambda *args: True, recover=recover)
            self.assertTrue(pager.page("cond", "msg"))
            self.assertFalse(pager.clear("cond"))
            self.assertTrue(pathlib.Path(pager._stamp("cond")).exists())
            resumed = wd.Pager(tmp, "token", recover=recover)
            self.assertTrue(resumed.clear("cond"))
            self.assertFalse(pathlib.Path(pager._stamp("cond")).exists())
            self.assertEqual(recover.call_count, 2)

    def test_uncertain_delivery_is_cleared_when_condition_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(wd.urllib.request, "urlopen", side_effect=OSError("response lost")):
                self.assertFalse(wd.Pager(tmp, "token").page("cond", "msg"))
            recover = mock.Mock(return_value=True)
            self.assertTrue(wd.Pager(tmp, "token", recover=recover).clear("cond"))
            recover.assert_called_once_with("cond")

    def test_retrip_after_uncertain_clear_is_not_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "token", send=lambda *args: True,
                             recover=lambda *args: False, now_fn=lambda: 1000)
            self.assertTrue(pager.page("cond", "msg", once=True))
            self.assertFalse(pager.clear("cond"))
            self.assertTrue(pager.page("cond", "msg", once=True))

    def test_empty_stamp_does_not_suppress_a_once_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "token", send=lambda *args: True)
            pathlib.Path(pager._stamp("cond")).touch()
            self.assertTrue(pager.page("cond", "msg", once=True))

    def test_serve_failure_pages_outside_and_only_an_accepted_push_is_delivery(self):
        from contextlib import contextmanager
        opened = []

        @contextmanager
        def outside():
            opened.append(True)
            yield "service"

        results = [{"card": "D1", "push": "pending", "detail": "zero devices"},
                   {"card": "D1", "push": "accepted"}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(wd.urllib.request, "urlopen", side_effect=OSError("serve down")), \
                mock.patch("agentos.system_health.deliver_condition", side_effect=results) as deliver:
            pager = wd.Pager(tmp, "token", now_fn=lambda: 1000, outside=outside)
            self.assertFalse(pager.page("serve_readiness", "unreachable"))
            self.assertEqual(pager.deliveries["serve_readiness"]["push"], "pending")
            episode = pathlib.Path(pager._stamp("serve_readiness")).read_text().split()[2]
            resumed = wd.Pager(tmp, "token", now_fn=lambda: 1060, outside=outside)
            self.assertTrue(resumed.page("serve_readiness", "unreachable"))
            self.assertFalse(resumed.page("serve_readiness", "unreachable"))
        self.assertEqual(len(opened), 2)
        self.assertEqual([call.kwargs["episode"] for call in deliver.call_args_list], [episode, episode])
        self.assertEqual(deliver.call_args.kwargs["message"], "[serve_readiness] unreachable")

    def test_unavailable_outside_graph_keeps_page_and_clear_pending(self):
        def outside():
            raise RuntimeError("PostgreSQL down")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(wd.urllib.request, "urlopen", side_effect=OSError("serve down")):
            pager = wd.Pager(tmp, "token", now_fn=lambda: 1000, outside=outside)
            self.assertFalse(pager.page("cond", "msg"))
            self.assertEqual(pager.deliveries["cond"]["push"], "unavailable")
            self.assertFalse(pager.clear("cond"))
            self.assertEqual(pathlib.Path(pager._stamp("cond")).read_text(), "0 0")

    def test_pages_once_then_dedupes_then_repages_after_window(self):
        sent = []
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: clock[0],
                             send=lambda c, m, p: sent.append((c, m)) or True,
                             recover=lambda c: True)
            self.assertTrue(pager.page("cond", "msg"))
            self.assertFalse(pager.page("cond", "msg"))
            clock[0] += wd.PAGE_DEDUPE_SECONDS + 1
            self.assertTrue(pager.page("cond", "msg"))
            self.assertEqual(len(sent), 2)

    def test_clear_resets_dedupe(self):
        sent = []
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: 5.0,
                             send=lambda c, m, p: sent.append(c) or True,
                             recover=lambda c: True)
            pager.page("cond", "msg")
            pager.clear("cond")
            pager.page("cond", "msg")
            self.assertEqual(sent, ["cond", "cond"])

    def test_every_page_names_the_recovery_action_or_says_none_is_safe(self):
        body = wd.Pager.attention_body("serve_hung", "owner pid 4 killed")
        self.assertIsNone(body["recovery_action"])
        self.assertIn("already killed the hung serve owner", body["no_action_reason"])
        self.assertEqual(body["message"], "[serve_hung] owner pid 4 killed")
        overrun = wd.Pager.attention_body(wd.VERIFICATION_OVERRUN + "m1", "past budget", "urgent")
        self.assertIn("a person decides", overrun["no_action_reason"])
        self.assertTrue(overrun["title"].endswith("(urgent)"))
        unknown = wd.Pager.attention_body("brand_new", "x")
        self.assertEqual(unknown["no_action_reason"], "no safe automatic action is known for this condition")
        for condition in wd.CONDITION_RECOVERY:
            self.assertEqual(wd.recovery_for(condition)[0], None, condition)


def _transition_at(timestamp):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _lock_row(path, pid, mode="WRITE", waiter=False):
    """One /proc/locks row for the file at ``path``."""
    stat = os.stat(path)
    device = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
    return f"1: {'-> ' if waiter else ''}FLOCK  ADVISORY  {mode} {pid} {device} 0 EOF"


def _release_locks(root):
    names = ("continuous-deploy.lock", "candidate-gate.lock")
    for name in names:
        pathlib.Path(root, name).touch()
    return [os.path.join(root, name) for name in names]


SERVE = "/usr/bin/python3 -B -P -m agentos.core_supervisor --child serve"
DEPLOY_CHILD = "/usr/bin/python3 -B -P -m agentos.core_supervisor --child deploy"


class ReleaseLockHolderTest(unittest.TestCase):
    def test_shared_and_exclusive_holders_are_named_and_waiters_are_not(self):
        with tempfile.TemporaryDirectory() as root:
            deploy_lock, gate_lock = _release_locks(root)
            other = pathlib.Path(root, "other.lock")
            other.touch()
            table = "\n".join([_lock_row(deploy_lock, 812, "READ"), _lock_row(gate_lock, 77),
                               _lock_row(deploy_lock, 900, waiter=True), _lock_row(str(other), 5)])
            commands = {812: SERVE, 77: "python3 tools/test_gate.py --shard 2"}
            holders = wd.release_lock_holders(root, lambda: table, lambda pid: commands[pid])
        self.assertEqual(holders, [
            {"lock": "candidate-gate.lock", "pid": 77, "role": "a merge gate", "mode": "exclusive"},
            {"lock": "continuous-deploy.lock", "pid": 812, "role": "serve", "mode": "shared"}])
        self.assertEqual(wd.describe_holder(holders[1]),
                         "serve (pid 812) holding continuous-deploy.lock shared")

    def test_no_proc_no_lock_files_or_an_unreadable_command_line_fail_quiet(self):
        def no_proc():
            raise FileNotFoundError("/proc/locks")

        def gone(pid):
            raise ProcessLookupError(pid)
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(wd.release_lock_holders(root, lambda: "garbage", gone), [])
            deploy_lock, _ = _release_locks(root)
            self.assertEqual(wd.release_lock_holders(root, no_proc, gone), [])
            table = _lock_row(deploy_lock, 9)
            self.assertEqual(wd.release_lock_holders(root, lambda: table, gone)[0]["role"],
                             "an unknown process")
        self.assertEqual(wd.holder_role(DEPLOY_CHILD), "the core release")
        self.assertEqual(wd.holder_role("python3 tools/release_gate.py"), "the release gate")


class SilentParkLockHoldTest(unittest.TestCase):
    HOLDER = [{"lock": "continuous-deploy.lock", "pid": 812, "role": "serve", "mode": "shared"}]

    def test_a_lock_holder_explains_the_wait_for_two_hours_only(self):
        with tempfile.TemporaryDirectory() as state_dir:
            self.assertIsNone(wd.lock_hold_explanation(state_dir, [], 1000.0))
            self.assertIn("serve (pid 812) holding continuous-deploy.lock shared",
                          wd.lock_hold_explanation(state_dir, self.HOLDER, 1000.0))
            self.assertIsNotNone(wd.lock_hold_explanation(
                state_dir, self.HOLDER, 1000.0 + wd.LOCK_HOLD_EXPLAINS_SECONDS))
            self.assertIsNone(wd.lock_hold_explanation(
                state_dir, self.HOLDER, 1001.0 + wd.LOCK_HOLD_EXPLAINS_SECONDS),
                "the same holder past its deadline explains nothing")
            other = [{**self.HOLDER[0], "pid": 813}]
            self.assertIsNotNone(wd.lock_hold_explanation(
                state_dir, other, 1002.0 + wd.LOCK_HOLD_EXPLAINS_SECONDS), "a new holder restarts the clock")
            self.assertIsNone(wd.lock_hold_explanation(state_dir, [], 1003.0 + wd.LOCK_HOLD_EXPLAINS_SECONDS))
            self.assertFalse(os.path.exists(f"{state_dir}/holder-release_locks.json"))


class ReleaseBlockedTest(unittest.TestCase):
    NOW = 1_800_000_000.0
    SERVE_HOLDER = {"lock": "continuous-deploy.lock", "pid": 812, "role": "serve", "mode": "shared"}
    RELEASE = {"lock": "continuous-deploy.lock", "pid": 40, "role": "the core release", "mode": "exclusive"}

    def test_the_blocker_is_a_foreign_lock_holder_then_the_idle_hold_work(self):
        busy = lambda root: ["01BUILDB", "01BUILDA"]
        hold = {"idle_hold": {"commit": "c" * 40, "since": self.NOW - 600}}
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(wd.release_blocker(root, {}, [self.RELEASE], self.NOW, busy),
                              "the release holding its own lock is the release at work")
            self.assertEqual(wd.release_blocker(root, hold, [self.RELEASE, self.SERVE_HOLDER], self.NOW, busy),
                             ("lock:continuous-deploy.lock:812",
                              "serve (pid 812) holding continuous-deploy.lock shared"))
            self.assertEqual(wd.release_blocker(root, hold, [], self.NOW, busy),
                             ("work:01BUILDA,01BUILDB", "running work: 01BUILDA, 01BUILDB"))

            def unreadable(root):
                raise RuntimeError("database down")
            self.assertIn("unreadable (RuntimeError)", wd.release_blocker(root, hold, [], self.NOW, unreadable)[1])
            for waiting in ({**hold, "assurance_hold": {"since": self.NOW - 60}},
                            {**hold, "fly_core": {"proved_at": self.NOW - 60}}):
                self.assertIsNone(wd.release_blocker(root, waiting, [self.SERVE_HOLDER], self.NOW, busy),
                                  "a release window, activation or protected check is not a blocker")

    def test_one_holder_pages_after_fifteen_minutes_and_a_change_or_release_clears(self):
        blocker = ("lock:continuous-deploy.lock:812", "serve (pid 812) holding continuous-deploy.lock shared")
        other = ("lock:candidate-gate.lock:77", "a merge gate (pid 77) holding candidate-gate.lock exclusive")
        with tempfile.TemporaryDirectory() as state_dir:
            def evaluate(now, blocker=blocker, deployed="d" * 40):
                return wd.evaluate_release_blocked(state_dir, "abc123456", deployed, None, blocker, now)
            self.assertIsNone(evaluate(self.NOW))
            self.assertIsNone(evaluate(self.NOW + 15 * 60 - 1))
            finding = evaluate(self.NOW + 15 * 60)
            self.assertEqual(finding, "the core release has waited 15 min on serve (pid 812) holding "
                                      "continuous-deploy.lock shared; origin/main abc123456 is not deployed "
                                      "(the core runs dddddddddddd)")
            self.assertIsNone(evaluate(self.NOW + 1000, other), "a new holder restarts the clock")
            self.assertIsNotNone(evaluate(self.NOW + 1000 + 15 * 60, other))
            self.assertIsNone(evaluate(self.NOW + 3000, deployed="abc123456" + "0" * 31),
                              "the release went live")
            self.assertIsNone(evaluate(self.NOW + 3000 + 15 * 60),
                              "the release going live ended the episode")
            self.assertIsNone(wd.evaluate_release_blocked(
                state_dir, "abc123456", "d" * 40, "abc123456" + "0" * 31, blocker, self.NOW + 9999),
                "a red tip is main_red_parked's to report")

    def test_running_build_work_waits_an_hour_but_a_lock_holder_only_fifteen_minutes(self):
        work = ("work:01BUILDA", "running work: 01BUILDA")
        lock = ("lock:candidate-gate.lock:77", "a merge gate (pid 77) holding candidate-gate.lock exclusive")
        with tempfile.TemporaryDirectory() as state_dir:
            def evaluate(now, blocker):
                return wd.evaluate_release_blocked(state_dir, "abc123456", "d" * 40, None, blocker, now)
            self.assertIsNone(evaluate(self.NOW, work))
            self.assertIsNone(evaluate(self.NOW + 15 * 60, work), "a normal Build runs 20 to 40 minutes")
            self.assertIsNone(evaluate(self.NOW + 60 * 60 - 1, work))
            self.assertIn("waited 60 min on running work: 01BUILDA", evaluate(self.NOW + 60 * 60, work))
            self.assertIsNone(evaluate(self.NOW + 4000, lock))
            self.assertIn("waited 15 min on a merge gate", evaluate(self.NOW + 4000 + 15 * 60, lock))

    def test_both_limits_are_policy_keys_the_tick_reads(self):
        from agentos import limit_policy
        self.assertEqual(
            {row[0]: row[2] for row in limit_policy.entries(lambda *row: row)
             if row[0].startswith("detectors.release_blocked_")},
            {"detectors.release_blocked_lock_seconds": 15 * 60, "detectors.release_blocked_work_seconds": 3600})
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(wd.release_blocked_limits(root), {"lock": 900, "work": 3600})
            pathlib.Path(root, "policy.json").write_text(json.dumps({
                "detectors.release_blocked_lock_seconds": 600, "detectors.release_blocked_work_seconds": 1200}))
            limits = wd.release_blocked_limits(root)
            self.assertEqual(limits, {"lock": 600, "work": 1200})
            work = ("work:01BUILDA", "running work: 01BUILDA")
            self.assertIsNone(wd.evaluate_release_blocked(root, "abc", "d", None, work, self.NOW, limits))
            self.assertIn("waited 20 min", wd.evaluate_release_blocked(
                root, "abc", "d", None, work, self.NOW + 1200, limits))

    def test_release_blocked_pages_once_and_names_why_nothing_is_automatic(self):
        pager = mock.Mock()
        wd.page_findings(pager, {"release_blocked": "waited"})
        pager.page.assert_called_once_with("release_blocked", "waited", once=True)
        self.assertIn("a person decides", wd.recovery_for("release_blocked")[1])


class IncidentFindingTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def row(self, **fields):
        return {"fingerprint": "0123456789abcdef", "component": "driver_advance", "cause": "QueryCanceled",
                "count": 7, "count_24h": 3, "first_at": self.NOW - 9000, "last_at": self.NOW - 120,
                "last_detail": "advance of 01M failed", "last_mission_id": "01MISSION", **fields}

    def test_silent_failure_classes_page_one_finding_per_fingerprint(self):
        rows = [self.row(), self.row(fingerprint="feedface", component="db_timeout"),
                self.row(fingerprint="NOT-HEX"), self.row(fingerprint="aaaa", component="heap_ceiling",
                                                          last_mission_id=None, last_detail="")]
        with tempfile.TemporaryDirectory() as state_dir:
            findings = wd.evaluate_incidents(state_dir, rows)
        self.assertEqual(sorted(findings), ["incident.0123456789abcdef", "incident.aaaa"])
        message = findings["incident.0123456789abcdef"]
        for part in ("driver_advance failed: QueryCanceled", "3 times in 24 h (7 in all)", "01MISSION",
                     "last detail: advance of 01M failed"):
            self.assertIn(part, message)
        self.assertIn("mission none recorded", findings["incident.aaaa"])
        self.assertIn("a person reads the incident", wd.recovery_for("incident.aaaa")[1])

    def test_a_quiet_fingerprint_clears_and_an_unreadable_spool_holds(self):
        with tempfile.TemporaryDirectory() as state_dir:
            pathlib.Path(state_dir, "paged-incident.0123456789abcdef").write_text("1 1 e")
            self.assertEqual(wd.evaluate_incidents(state_dir, []), {"incident.0123456789abcdef": None})
            self.assertEqual(wd.evaluate_incidents(state_dir, None), {})

    def test_the_spool_reader_is_lazy_and_missing_reads_as_no_incidents(self):
        calls = []

        def read(state_root, *, window_seconds, now):
            calls.append((state_root, window_seconds, now))
            return [self.row()]

        def broken(state_root, **kwargs):
            raise OSError("spool unreadable")
        self.assertEqual(wd.observe_incidents("/state", self.NOW, read), [self.row()])
        self.assertEqual(calls, [("/state", 3600, self.NOW)])
        self.assertIsNone(wd.observe_incidents("/state", self.NOW, broken))
        with mock.patch.dict("sys.modules", {"agentos.incidents": None}):
            self.assertEqual(wd.observe_incidents("/state", self.NOW), [])
        fake = mock.Mock(open_incidents=read)
        with mock.patch.dict("sys.modules", {"agentos.incidents": fake}):
            self.assertEqual(wd.observe_incidents("/state", self.NOW), [self.row()])


class RuntimeTickReleaseHoldTest(unittest.TestCase):
    """The tick wiring: lock holders, the idle hold and the spool reach the pager."""

    NOW = 1_800_000_000.0
    TIP = "abc123456"

    def tick(self, tmp, now, deploy_state, *, table="", busy=(), incidents=None):
        pager = mock.Mock(deliveries={})
        pages, clears = [], []
        pager.page.side_effect = lambda c, m, **k: pages.append((c, m, k)) or True
        pager.clear.side_effect = lambda c: clears.append(c)
        pathlib.Path(tmp, "continuous-deploy.json").write_text(json.dumps(deploy_state))
        runway = {"active_mission_count": 0, "eligible_idea_count": 0, "healthy_engine_count": 0}
        incidents_module = mock.Mock(open_incidents=lambda root, **k: incidents or [])
        with mock.patch.object(wd, "Pager", return_value=pager), \
                mock.patch.object(wd, "_agent_token", return_value="topic"), \
                mock.patch.object(wd, "_http_fetch", side_effect=lambda path: (200, "text/html", b"<p>ok</p>")), \
                mock.patch.object(wd, "_gate_running", return_value=False), \
                mock.patch.object(wd, "_origin_main_tip", return_value=self.TIP), \
                mock.patch.object(wd, "_process_rows", return_value=[]), \
                mock.patch.object(wd, "observe_runway", return_value=runway), \
                mock.patch.object(wd, "_lock_table_text", create=True, return_value=table), \
                mock.patch.object(wd, "_proc_cmdline", create=True, return_value=SERVE), \
                mock.patch.object(wd, "_busy_work", create=True, return_value=list(busy)), \
                mock.patch.dict("sys.modules", {"agentos.incidents": incidents_module}), \
                mock.patch.object(wd.shutil, "disk_usage", return_value=mock.Mock(free=float("inf"))), \
                mock.patch("builtins.print"):
            findings = wd.run_tick(tmp, now=now)
        return findings, {c for c, _, _ in pages}, clears

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        os.makedirs(f"{self.root}/logs")
        os.makedirs(f"{self.root}/infra-watchdog")
        self.deploy_lock, _ = _release_locks(self.root)

    def test_a_shared_lock_holder_explains_the_silent_park_until_its_deadline(self):
        state = {"deployed_commit": "d" * 40}
        table = _lock_row(self.deploy_lock, 812, "READ")
        for offset in (0, 300):
            findings, paged, _ = self.tick(self.root, self.NOW + offset, state, table=table)
            self.assertIsNone(findings["silent_park"])
            self.assertNotIn("silent_park", paged, "a resumed pipeline holding the lock shared is not a park")
        late = self.NOW + 2 * 3600
        self.tick(self.root, late + 60, state, table=table)
        findings, paged, _ = self.tick(self.root, late + 400, state, table=table)
        self.assertIn("silent park", findings["silent_park"])
        self.assertIn("silent_park", paged, "the same holder past two hours explains nothing")

    def test_a_held_release_pages_once_naming_the_holder_and_clears_when_it_changes(self):
        state = {"deployed_commit": "d" * 40, "idle_hold": {"commit": "c" * 40, "since": self.NOW - 60}}
        findings, paged, _ = self.tick(self.root, self.NOW, state, busy=["01STUCKBUILD"])
        self.assertIsNone(findings["release_blocked"])
        findings, paged, _ = self.tick(self.root, self.NOW + 15 * 60 + 30, state, busy=["01STUCKBUILD"])
        self.assertIsNone(findings["release_blocked"], "running Build work waits an hour")
        later = self.NOW + 60 * 60 + 30
        findings, paged, _ = self.tick(self.root, later, state, busy=["01STUCKBUILD"])
        self.assertIn("waited 60 min on running work: 01STUCKBUILD", findings["release_blocked"])
        self.assertIn("release_blocked", paged)
        table = _lock_row(self.deploy_lock, 812, "READ")
        findings, paged, clears = self.tick(self.root, later + 60, state, table=table, busy=["01STUCKBUILD"])
        self.assertIsNone(findings["release_blocked"], "a new holder restarts the clock")
        self.assertIn("release_blocked", clears)
        findings, _, _ = self.tick(self.root, later + 60 + 15 * 60, state, table=table)
        self.assertIn("serve (pid 812) holding continuous-deploy.lock shared", findings["release_blocked"])
        status = json.loads(pathlib.Path(self.root, "infra-watchdog", "status.json").read_text())
        self.assertEqual(status["context"]["release_lock_holders"][0]["pid"], 812)

    def test_the_tick_reads_the_lock_holder_limit_from_the_policy(self):
        pathlib.Path(self.root, "policy.json").write_text(json.dumps({"detectors.release_blocked_lock_seconds": 600}))
        state = {"deployed_commit": "d" * 40}
        table = _lock_row(self.deploy_lock, 812, "READ")
        self.assertIsNone(self.tick(self.root, self.NOW, state, table=table)[0]["release_blocked"])
        findings, paged, _ = self.tick(self.root, self.NOW + 600, state, table=table)
        self.assertIn("waited 10 min on serve (pid 812)", findings["release_blocked"])
        self.assertIn("release_blocked", paged)

    def test_an_open_incident_pages_through_the_tick(self):
        row = {"fingerprint": "0123456789abcdef", "component": "remedy_apply", "cause": "QueryCanceled",
               "count": 2, "count_24h": 2, "last_at": self.NOW - 60, "last_mission_id": "01M"}
        findings, paged, _ = self.tick(self.root, self.NOW, {"deployed_commit": self.TIP}, incidents=[row])
        self.assertIn("remedy_apply failed: QueryCanceled", findings["incident.0123456789abcdef"])
        self.assertIn("incident.0123456789abcdef", paged)


class VerificationOverrunTest(unittest.TestCase):
    """A verification past its budget pages once per mission; nothing is killed."""

    NOW = 1_800_000_000.0

    def snapshot(self, path, missions):
        """The report-snapshot tables the overrun reader uses."""
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS missions(mission_id TEXT PRIMARY KEY, state TEXT, blocked_reason TEXT);"
            "CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, type TEXT, payload TEXT);"
            "CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT, type TEXT, kind TEXT);"
            "DELETE FROM missions; DELETE FROM nodes; DELETE FROM edges;")
        for mission_id, state, started_ago in missions:
            conn.execute("INSERT INTO missions VALUES (?, ?, NULL)", (mission_id, state))
            conn.execute("INSERT INTO nodes VALUES (?, 'Mission', ?)", (
                mission_id, json.dumps({"limits": {"timeout_seconds": 5400}})))
            conn.execute("INSERT INTO nodes VALUES (?, 'Event', ?)", (
                "event-" + mission_id, json.dumps({
                    "kind": "workflow.transition", "mission": mission_id, "state": "VERIFYING",
                    "at": _transition_at(self.NOW - started_ago)})))
            conn.execute("INSERT INTO edges VALUES (?, ?, 'produced', 'asserted')",
                         (mission_id, "event-" + mission_id))
        conn.commit()
        conn.close()

    def tick(self, tmp, graph, sent, cleared, now=None, fetch=None):
        from contextlib import ExitStack, contextmanager
        now = self.NOW if now is None else now

        @contextmanager
        def snapshot(_root):
            yield graph

        real_pager = wd.Pager
        with ExitStack() as stack:
            stack.enter_context(mock.patch("agentos.report_graph.current_graph_snapshot", snapshot))
            stack.enter_context(mock.patch("agentos.live_proof.check_state", return_value={}))
            stack.enter_context(mock.patch.object(wd, "Pager", lambda state_dir, token, **_: real_pager(
                state_dir, token, now_fn=lambda: now,
                send=lambda c, m, p: sent.append((c, m)) or True,
                recover=lambda c: cleared.append(c) or True)))
            for name, value in {"_agent_token": None, "_gate_running": False,
                                "_origin_main_tip": None, "_process_rows": [],
                                "observe_deploy_lag": {}, "observe_stale_temp": [],
                                "observe_stale_leftovers": [], "_port_owner": None}.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            stack.enter_context(mock.patch.object(wd, "_http_fetch", side_effect=fetch or OSError("offline")))
            stack.enter_context(mock.patch.object(wd.os, "kill", side_effect=AssertionError("nothing is killed")))
            stack.enter_context(mock.patch.object(wd.os, "killpg", side_effect=AssertionError("nothing is killed")))
            stack.enter_context(mock.patch("builtins.print"))
            return wd.run_tick(tmp, now=now)

    def test_reused_export_measures_elapsed_time_when_it_was_taken(self):
        # The hosted export is held for up to thirty minutes. A Build that was
        # inside its budget when the export was taken has merged since; the
        # frozen VERIFYING row must not turn into an overrun as the clock runs.
        wd._release_observation_snapshot()
        self.addCleanup(wd._release_observation_snapshot)
        sent, cleared = [], []
        with tempfile.TemporaryDirectory() as tmp:
            hosted = os.path.join(tmp, "reports", wd.OBSERVATION_DIRECTORY_MARK + "abc")
            os.makedirs(hosted)
            graph = os.path.join(hosted, "graph.sqlite3")
            self.snapshot(graph, [("m-merged", "VERIFYING", 4_800)])
            first = self.tick(tmp, graph, sent, cleared)
            later = self.tick(tmp, graph, sent, cleared, now=self.NOW + 1_200)
        self.assertNotIn("verification_overrun.m-merged", first)
        self.assertNotIn("verification_overrun.m-merged", later)
        self.assertFalse([c for c, _ in sent if c.startswith("verification_overrun.")])

    def test_overrun_pages_once_per_mission_and_clears_on_recovery(self):
        sent, cleared = [], []
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.snapshot(graph, [("m-over", "VERIFYING", 9_600), ("m-ok", "REVIEWING", 60)])
            first = self.tick(tmp, graph, sent, cleared)
            self.assertIn("m-over has been verifying for 160 min",
                          first["verification_overrun.m-over"])
            self.assertIn("nothing was killed and the core release still waits for the "
                          "Build until the stall sweep moves it to RECOVERY_REQUIRED or "
                          "the 6-hour idle-hold cap passes",
                          first["verification_overrun.m-over"])
            self.assertNotIn("no longer waits", first["verification_overrun.m-over"])
            self.assertNotIn("verification_overrun.m-ok", first)
            self.tick(tmp, graph, sent, cleared)
            self.snapshot(graph, [("m-over", "VERIFYING", 9_600), ("m-later", "VERIFYING", 6_000)])
            self.tick(tmp, graph, sent, cleared)
            overrun_pages = [c for c, _ in sent if c.startswith("verification_overrun.")]
            self.assertEqual(overrun_pages, ["verification_overrun.m-over",
                                             "verification_overrun.m-later"])
            self.assertFalse([c for c in cleared if c.startswith("verification_overrun.")])
            self.snapshot(graph, [])
            self.tick(tmp, graph, sent, cleared)
            self.assertEqual(sorted(c for c in cleared if c.startswith("verification_overrun.")),
                             ["verification_overrun.m-later", "verification_overrun.m-over"])

    def test_unreadable_snapshot_neither_pages_nor_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(f"{tmp}/state")
            with open(f"{tmp}/state/paged-verification_overrun.m-over", "w") as fh:
                fh.write("1 1")
            self.assertIsNone(wd.observe_verification_overrun(f"{tmp}/missing.sqlite3", self.NOW))
            self.assertEqual(wd.evaluate_verification_overrun(f"{tmp}/state", None), {})
            self.assertEqual(wd.evaluate_verification_overrun(f"{tmp}/state", {}),
                             {"verification_overrun.m-over": None})


class StalledBuildTest(unittest.TestCase):
    """Core Build timing remains visible and only evidenced personal action pages."""

    NOW = VerificationOverrunTest.NOW
    CAPACITY = "queued: engine codex at capacity (2)"

    def snapshot(self, path, builds, cards=()):
        """Report-snapshot tables: (id, state, minutes in state, blocked reason, transition recorded)."""
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS missions(mission_id TEXT PRIMARY KEY, state TEXT, run_id TEXT,"
            " updated_at TEXT, decision_id TEXT, blocked_reason TEXT);"
            "CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, type TEXT, payload TEXT);"
            "CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT, type TEXT, kind TEXT);"
            "DELETE FROM missions; DELETE FROM nodes; DELETE FROM edges;")
        for mission_id, state, minutes, reason, recorded in builds:
            entered = _transition_at(self.NOW - minutes * 60)
            conn.execute("INSERT INTO missions VALUES (?, ?, NULL, ?, NULL, ?)", (
                mission_id, state, _transition_at(self.NOW) if recorded else entered, reason))
            conn.execute("INSERT INTO nodes VALUES (?, 'Mission', ?)", (
                mission_id, json.dumps({"project_id": "proj-" + mission_id, "goal": "g"})))
            if recorded:
                for event, at in (("early-", self.NOW - 600 * 60), ("event-", self.NOW - minutes * 60)):
                    conn.execute("INSERT INTO nodes VALUES (?, 'Event', ?)", (event + mission_id, json.dumps({
                        "kind": "workflow.transition", "mission": mission_id, "state": state,
                        "at": _transition_at(at)})))
                    conn.execute("INSERT INTO edges VALUES (?, ?, 'produced', 'asserted')",
                                 (mission_id, event + mission_id))
        for mission_id, answered in cards:
            conn.execute("INSERT INTO nodes VALUES (?, 'Decision', ?)",
                         ("card-" + mission_id, json.dumps({"options": ["approve", "reject"]})))
            conn.execute("INSERT INTO edges VALUES (?, ?, 'decides', 'asserted')",
                         ("card-" + mission_id, mission_id))
            if answered:
                conn.execute("INSERT INTO nodes VALUES (?, 'Answer', '{}')", ("answer-" + mission_id,))
                conn.execute("INSERT INTO edges VALUES (?, ?, 'answers', 'asserted')",
                             ("answer-" + mission_id, "card-" + mission_id))
        conn.commit()
        conn.close()

    def stalled_ids(self, tmp, builds, cards=()):
        graph = f"{tmp}/snapshot.sqlite3"
        self.snapshot(graph, builds, cards)
        return [build["mission_id"] for build in wd.observe_stalled_builds(graph, self.NOW)]

    def test_limits_are_the_approved_constants(self):
        self.assertEqual(wd.STALLED_BUILD_LIMITS, {
            "APPROVED": 75 * 60, "RUNNING": 75 * 60, "VERIFYING": 75 * 60, "REVIEWING": 25 * 60})
        self.assertEqual(wd.OWNER_WAIT_SECONDS, 10 * 60)

    def test_a_build_waiting_on_its_owner_card_pages_as_owner_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.snapshot(graph, [("m-wait", "REVIEWING", 41, None, True)], cards=[("m-wait", False)])
            conn = sqlite3.connect(graph)
            conn.execute("ALTER TABLE nodes ADD COLUMN created_at TEXT")
            conn.execute("UPDATE nodes SET created_at=? WHERE type='Decision'", (_transition_at(self.NOW - 601),))
            conn.commit()
            conn.close()
            waiting = wd.observe_owner_waits(graph, self.NOW)
            self.assertEqual([card["decision_id"] for card in waiting], ["card-m-wait"])
            self.assertIn("card-m-wait", wd.evaluate_owner_wait(waiting))
            self.assertEqual([build["mission_id"] for build in wd.observe_stalled_builds(graph, self.NOW)], ["m-wait"])
        self.assertIsNone(wd.evaluate_owner_wait([]))
        self.assertIsNone(wd.observe_owner_waits(None, self.NOW))

    def test_elapsed_stalls_are_readable_without_authorizing_a_push(self):
        sent, cleared = [], []
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.snapshot(graph, [("m-run", "RUNNING", 120, None, True)])
            findings = VerificationOverrunTest.tick(self, tmp, graph, sent, cleared)
            self.assertIn("m-run", findings["stalled_build"])
            self.assertFalse([c for c, _ in sent if c == "stalled_build" or c.startswith("core_action.")])

    def test_unreadable_snapshot_neither_pages_nor_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(wd.observe_stalled_builds(f"{tmp}/missing.sqlite3", self.NOW))
            self.assertIsNone(wd.observe_stalled_builds(None, self.NOW))
        self.assertIsNone(wd.evaluate_stalled_build([]))


class FailedPlanningJobTest(unittest.TestCase):
    """A planning job left in error pages one unscoped card; nothing is acted on."""

    NOW = VerificationOverrunTest.NOW
    BLOCKED = "oracle.spec_readiness_blocked"

    def job(self, job_id, *, kind="reply", status="error", code=BLOCKED, detail="", attempt=2,
            ago=600, association=("conversation", "c-1"), **extra):
        """One /api/v1/jobs row as the jobs list renders it. Attempt 2 by default:
        a readiness refusal is retried once, so only its second refusal pages."""
        return {"job_id": job_id, "kind": kind, "status": status, "attempt": attempt,
                "accepted_at": self.NOW - ago - 60, "finished_at": self.NOW - ago, "dismissed_at": None,
                "association": {"type": association[0], "id": association[1]} if association else None,
                "error": {"code": code, "detail": detail} if status == "error" else None, **extra}

    def failed_ids(self, rows):
        return [job["job_id"] for job in wd.observe_failed_planning_jobs(rows, self.NOW)]

    def test_unretried_error_names_job_kind_association_and_code(self):
        message = wd.evaluate_failed_planning_job(wd.observe_failed_planning_jobs([
            self.job("job-1", association=("idea", "idea-7")),
            self.job("job-2", kind="plan_queued_idea", code="worker_outcome_unknown",
                     detail="engine exited 2", association=None),
        ], self.NOW))
        self.assertEqual(message, "2 planning job(s) failed and will not be retried automatically; "
                                  "nothing was retried, cancelled or dismissed: "
                                  f"job-1 reply for idea idea-7 ({self.BLOCKED}); "
                                  "job-2 plan_queued_idea for no association (worker_outcome_unknown)")

    def test_a_later_success_for_the_association_clears_the_job(self):
        failed = self.job("job-1", ago=600)
        self.assertEqual(self.failed_ids([failed, self.job("job-0", status="done", ago=900)]), ["job-1"])
        self.assertEqual(self.failed_ids([failed, self.job(
            "job-other", status="done", ago=60, association=("conversation", "c-2"))]), ["job-1"])
        self.assertEqual(self.failed_ids([failed, self.job("job-2", status="done", ago=60)]), [])
        self.assertIsNone(wd.evaluate_failed_planning_job(
            wd.observe_failed_planning_jobs([failed, self.job("job-2", status="done", ago=60)], self.NOW)))

    def test_a_retried_failure_answered_by_a_success_after_its_first_acceptance_clears(self):
        # aa74d4a0 (2026-11-02): accepted 20:28, answered by a resend done 20:51,
        # retried and refused again at 00:18; its finish moved past the success.
        retried = self.job("job-1", ago=60, accepted_at=self.NOW - 7200)
        self.assertEqual(self.failed_ids([retried, self.job("job-2", status="done", ago=3600)]), [])
        self.assertEqual(self.failed_ids([retried, self.job("job-0", status="done", ago=9000)]), ["job-1"])

    def test_jobs_the_transient_retry_sweep_would_still_retry_do_not_page(self):
        self.assertEqual(self.failed_ids([
            self.job("transport", code="oracle.transport_unavailable", attempt=2),
            self.job("fenced", code="worker_outcome_unknown", detail="", attempt=1),
            self.job("nested", code="planning.failed", detail={"code": "fly_exec.api_failed"}, attempt=1),
            self.job("shape", code="oracle.turn_shape_invalid", attempt=1),
            self.job("owner", code="oracle.transport_unavailable", attempt=5, retry_reason="owner retry"),
            self.job("refused-once", code=self.BLOCKED, attempt=1),
        ]), [])

    def test_jobs_past_their_retry_ceiling_or_not_transient_page(self):
        self.assertEqual(self.failed_ids([
            self.job("shape", kind="new_idea", code="oracle.turn_shape_invalid", attempt=2),
            self.job("transport", kind="planning", code="oracle.transport_unavailable", attempt=3),
            self.job("fenced", code="worker_outcome_unknown", detail="", attempt=3),
            self.job("caused", code="worker_outcome_unknown", detail="engine exited 2", attempt=1),
            self.job("blocked", code=self.BLOCKED, attempt=2),
            self.job("blocked-old", code=self.BLOCKED, attempt=1, ago=7 * 3600),
        ]), ["shape", "transport", "fenced", "caused", "blocked", "blocked-old"])

    def test_old_dismissed_unfinished_and_other_kinds_do_not_page(self):
        window = wd.FAILED_PLANNING_WINDOW_SECONDS
        self.assertEqual(window, 24 * 3600)
        self.assertEqual(self.failed_ids([
            self.job("old", ago=window + 1),
            self.job("dismissed", dismissed_at=self.NOW - 30),
            self.job("unfinished", finished_at=None),
            self.job("other-kind", kind="canonical_refresh"),
            self.job("running", status="running"),
            self.job("done", status="done", association=("idea", "idea-1")),
            self.job("recent", ago=window - 60),
        ]), ["recent"])

    def test_an_unreadable_jobs_list_is_no_observation(self):
        self.assertIsNone(wd.observe_failed_planning_jobs(None, self.NOW))
        self.assertIsNone(wd.evaluate_failed_planning_job([]))
        for answer in (OSError("offline"), (200, "text/html", b"<p>ok</p>"),
                       (200, "application/json", b'{"jobs": []}')):
            with self.subTest(answer=answer), mock.patch.object(
                    wd, "_http_fetch", side_effect=answer if isinstance(answer, Exception) else [answer]):
                self.assertIsNone(wd._planning_jobs())
        self.assertIsNone(wd._planning_job_ids(None))
        self.assertEqual(wd._planning_job_ids([self.job("job-1"), {"id": "job-2"}, {}]), {"job-1", "job-2"})

    def test_one_card_pages_once_clears_on_success_and_holds_while_unreadable(self):
        sent, cleared, fetched = [], [], []
        rows = [self.job("job-1", association=("idea", "idea-7")),
                self.job("job-2", kind="new_idea", code="oracle.turn_shape_invalid", attempt=2,
                         association=("conversation", "c-2"))]

        def fetch(path):
            fetched.append(path)
            if path == "/api/v1/jobs" and rows is not None:
                return 200, "application/json", json.dumps(rows).encode()
            raise OSError("offline")

        def tick():
            fetched.clear()
            findings = VerificationOverrunTest.tick(self, tmp, graph, sent, cleared, fetch=fetch)
            self.assertLessEqual(fetched.count("/api/v1/jobs"), 1)
            self.assertEqual([path for path in fetched if re.search("retry|cancel|dismiss|reconcile", path)], [])
            return findings

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "agentos.planning_retry_transient.retry_transient",
                side_effect=AssertionError("nothing is retried")):
            graph = f"{tmp}/snapshot.sqlite3"
            StalledBuildTest.snapshot(self, graph, [])
            first = tick()
            self.assertIn(f"job-1 reply for idea idea-7 ({self.BLOCKED})", first["failed_planning_job"])
            self.assertIn("job-2 new_idea for conversation c-2 (oracle.turn_shape_invalid)",
                          first["failed_planning_job"])
            self.assertEqual(fetched.count("/api/v1/jobs"), 1)
            tick()
            self.assertEqual([c for c, _ in sent if c == "failed_planning_job"], ["failed_planning_job"])
            self.assertNotIn("failed_planning_job", cleared)
            rows = None
            unreadable = tick()
            self.assertNotIn("failed_planning_job", unreadable)
            self.assertNotIn("failed_planning_job", cleared)
            rows = [self.job("job-1", association=("idea", "idea-7")),
                    self.job("job-3", status="done", ago=60, association=("idea", "idea-7")),
                    self.job("job-2", kind="new_idea", code="oracle.turn_shape_invalid", attempt=2,
                             association=("conversation", "c-2"), dismissed_at=self.NOW - 30)]
            settled = tick()
            self.assertIsNone(settled["failed_planning_job"])
            self.assertEqual(cleared.count("failed_planning_job"), 1)
            self.assertEqual([c for c, _ in sent if c == "failed_planning_job"], ["failed_planning_job"])

    PLANNED = "queued_idea.already_planned"

    def planned(self, job_id, idea, **extra):
        return self.job(job_id, kind="plan_queued_idea", code=self.PLANNED,
                        association=("idea", idea), **extra)

    def idea_snapshot(self, path, ideas):
        """Idea -> Conversation (derived_from) -> Mission (proposes) with its missions
        state; a state of None writes the Mission node without a missions row."""
        StalledBuildTest.snapshot(self, path, [])
        conn = sqlite3.connect(path)
        for idea, states in ideas.items():
            conn.execute("INSERT INTO nodes VALUES (?, 'Idea', '{\"status\": \"queued\"}')", (idea,))
            conversation = "conv-" + idea
            conn.execute("INSERT INTO nodes VALUES (?, 'Conversation', '{}')", (conversation,))
            conn.execute("INSERT INTO edges VALUES (?, ?, 'derived_from', 'asserted')", (conversation, idea))
            for index, state in enumerate(states):
                mission = f"m-{idea}-{index}"
                conn.execute("INSERT INTO nodes VALUES (?, 'Mission', '{}')", (mission,))
                conn.execute("INSERT INTO edges VALUES (?, ?, 'proposes', 'asserted')", (conversation, mission))
                if state is not None:
                    conn.execute("INSERT INTO missions (mission_id, state) VALUES (?, ?)", (mission, state))
        conn.commit()
        conn.close()

    def test_already_planned_job_whose_idea_has_a_live_build_does_not_page(self):
        # 8a7a0c60 and bb074c86 (2026-11-06): both ideas already had Builds.
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.idea_snapshot(graph, {"idea-run": ["RUNNING"], "idea-merged": ["MERGED"],
                                       "idea-mixed": ["CANCELLED", "QUEUED"]})
            rows = [self.planned("8a7a0c60", "idea-run"), self.planned("bb074c86", "idea-merged"),
                    self.planned("mixed", "idea-mixed")]
            self.assertEqual(wd.observe_failed_planning_jobs(rows, self.NOW, graph), [])
            self.assertIsNone(wd.evaluate_failed_planning_job(
                wd.observe_failed_planning_jobs(rows, self.NOW, graph)))

    def test_already_planned_job_finds_the_build_through_superseded_ideas_and_conversations(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.idea_snapshot(graph, {"idea-old": []})
            conn = sqlite3.connect(graph)
            conn.executescript(
                "INSERT INTO nodes VALUES ('idea-new', 'Idea', '{}');"
                "INSERT INTO edges VALUES ('idea-new', 'idea-old', 'supersedes', 'asserted');"
                "INSERT INTO nodes VALUES ('conv-rev', 'Conversation', '{}');"
                "INSERT INTO edges VALUES ('conv-rev', 'conv-idea-old', 'supersedes', 'asserted');"
                "INSERT INTO nodes VALUES ('m-rev', 'Mission', '{}');"
                "INSERT INTO edges VALUES ('conv-rev', 'm-rev', 'proposes', 'asserted');"
                "INSERT INTO missions (mission_id, state) VALUES ('m-rev', 'AWAITING_APPROVAL');")
            conn.commit()
            conn.close()
            self.assertEqual(wd.observe_failed_planning_jobs(
                [self.planned("job-1", "idea-new")], self.NOW, graph), [])

    def test_already_planned_job_without_a_live_build_still_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.idea_snapshot(graph, {"idea-none": [], "idea-cancelled": ["CANCELLED", "CANCELLED"],
                                       "idea-rowless": [None]})
            rows = [self.planned("none", "idea-none"), self.planned("cancelled", "idea-cancelled"),
                    self.planned("rowless", "idea-rowless"), self.planned("absent", "idea-absent")]
            self.assertEqual(self.failed_ids(rows), ["none", "cancelled", "rowless", "absent"])
            self.assertEqual([job["job_id"] for job in wd.observe_failed_planning_jobs(
                rows, self.NOW, graph)], ["none", "cancelled", "rowless", "absent"])
            corrupt = f"{tmp}/corrupt.sqlite3"
            with open(corrupt, "wb") as handle:
                handle.write(b"not a database" * 100)
            for unreadable in (f"{tmp}/missing.sqlite3", corrupt, None):
                with self.subTest(graph=unreadable):
                    self.assertEqual([job["job_id"] for job in wd.observe_failed_planning_jobs(
                        [self.planned("job-1", "idea-none")], self.NOW, unreadable)], ["job-1"])
            self.assertFalse(os.path.exists(f"{tmp}/missing.sqlite3"))

    def test_other_kinds_codes_and_associations_page_even_when_the_idea_has_a_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            self.idea_snapshot(graph, {"idea-live": ["RUNNING"]})
            rows = [
                self.job("reply", code=self.PLANNED, association=("idea", "idea-live")),
                self.job("new-idea", kind="new_idea", code=self.PLANNED, association=("idea", "idea-live")),
                self.job("other-code", kind="plan_queued_idea", code="worker_outcome_unknown",
                         detail="engine exited 2", association=("idea", "idea-live")),
                self.job("blocked", kind="plan_queued_idea", association=("idea", "idea-live")),
                self.job("conversation", kind="plan_queued_idea", code=self.PLANNED,
                         association=("conversation", "idea-live")),
                self.job("unassociated", kind="plan_queued_idea", code=self.PLANNED, association=None),
                self.planned("skipped", "idea-live"),
            ]
            self.assertEqual([job["job_id"] for job in wd.observe_failed_planning_jobs(
                rows, self.NOW, graph)],
                ["reply", "new-idea", "other-code", "blocked", "conversation", "unassociated"])

    def test_a_tick_leaves_out_already_planned_jobs_with_a_build_reading_the_jobs_list_once(self):
        sent, cleared, fetched = [], [], []
        rows = [self.planned("8a7a0c60", "idea-live"), self.planned("job-open", "idea-open")]

        def fetch(path):
            fetched.append(path)
            if path == "/api/v1/jobs":
                return 200, "application/json", json.dumps(rows).encode()
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "agentos.planning_retry_transient.retry_transient",
                side_effect=AssertionError("nothing is retried")):
            graph = f"{tmp}/snapshot.sqlite3"
            self.idea_snapshot(graph, {"idea-live": ["MERGED"], "idea-open": []})
            with open(graph, "rb") as handle:
                before = handle.read()
            findings = VerificationOverrunTest.tick(self, tmp, graph, sent, cleared, fetch=fetch)
            self.assertEqual(fetched.count("/api/v1/jobs"), 1)
            self.assertEqual([path for path in fetched if re.search("retry|cancel|dismiss|reconcile", path)], [])
            self.assertIn(f"job-open plan_queued_idea for idea idea-open ({self.PLANNED})",
                          findings["failed_planning_job"])
            self.assertNotIn("8a7a0c60", findings["failed_planning_job"])
            with open(graph, "rb") as handle:
                self.assertEqual(handle.read(), before)

    def test_card_carries_no_mission_idea_or_repository_scope(self):
        posted = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                wd.Pager, "_post_attention", lambda self, body: posted.append(body) or True):
            pager = wd.Pager(tmp, "token", now_fn=lambda: self.NOW)
            self.assertTrue(pager.page("failed_planning_job", f"job-1 reply for idea idea-7 ({self.BLOCKED})"))
            self.assertTrue(pager.clear("failed_planning_job"))
        card, withdrawn = posted
        self.assertEqual(set(card), {"condition", "source", "title", "message", "recovery_action",
                                     "no_action_reason", "episode"})
        self.assertEqual(card["condition"], "failed_planning_job")
        self.assertIsNone(card["recovery_action"])
        self.assertIn("nothing else is automatic", card["no_action_reason"])
        self.assertEqual(withdrawn, {"condition": "failed_planning_job", "source": "infra-watchdog",
                                     "state": "cleared"})


class EmptyRunwayEpisodeTest(unittest.TestCase):
    EVIDENCE = {"active_mission_count": 0, "eligible_idea_count": 2,
                "healthy_engine_count": 1}

    def test_threshold_is_strictly_more_than_sixty_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                wd.evaluate_empty_runway(tmp, self.EVIDENCE, 1000), (None, 0))
            self.assertEqual(wd.evaluate_empty_runway(
                tmp, self.EVIDENCE, 1000 + wd.EMPTY_RUNWAY_MIN_AGE),
                (None, wd.EMPTY_RUNWAY_MIN_AGE))
            finding, age = wd.evaluate_empty_runway(
                tmp, self.EVIDENCE, 1001 + wd.EMPTY_RUNWAY_MIN_AGE)
            self.assertIn("active_missions=0 eligible_ideas=2 healthy_engines=1",
                          finding)
            self.assertEqual(age, wd.EMPTY_RUNWAY_MIN_AGE + 1)

    def test_each_suppressing_condition_clears_episode(self):
        cases = (
            {**self.EVIDENCE, "active_mission_count": 1},
            {**self.EVIDENCE, "eligible_idea_count": 0},
            {**self.EVIDENCE, "healthy_engine_count": 0},
        )
        for evidence in cases:
            with self.subTest(evidence=evidence), tempfile.TemporaryDirectory() as tmp:
                wd.evaluate_empty_runway(tmp, self.EVIDENCE, 1000)
                self.assertEqual(
                    wd.evaluate_empty_runway(tmp, evidence, 5000), (None, 0))
                self.assertFalse(os.path.exists(
                    f"{tmp}/episode-empty_runway.json"))

    def test_recovery_requires_a_fresh_full_episode_and_clears_page_dedupe(self):
        sent = []
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: 5000,
                             send=lambda c, m, p: sent.append(c) or True,
                             recover=lambda c: True)
            wd.evaluate_empty_runway(tmp, self.EVIDENCE, 1000)
            finding, _ = wd.evaluate_empty_runway(tmp, self.EVIDENCE, 5000)
            self.assertTrue(pager.page("empty_runway", finding))
            self.assertFalse(pager.page("empty_runway", finding))
            suppressed = {**self.EVIDENCE, "active_mission_count": 1}
            self.assertEqual(
                wd.evaluate_empty_runway(tmp, suppressed, 5001), (None, 0))
            pager.clear("empty_runway")
            self.assertEqual(
                wd.evaluate_empty_runway(tmp, self.EVIDENCE, 5002), (None, 0))
            self.assertEqual(wd.evaluate_empty_runway(
                tmp, self.EVIDENCE, 5002 + wd.EMPTY_RUNWAY_MIN_AGE),
                (None, wd.EMPTY_RUNWAY_MIN_AGE))
            finding, _ = wd.evaluate_empty_runway(
                tmp, self.EVIDENCE, 5003 + wd.EMPTY_RUNWAY_MIN_AGE)
            self.assertTrue(pager.page("empty_runway", finding))
            self.assertEqual(sent, ["empty_runway", "empty_runway"])


class StrandedPlanningTest(unittest.TestCase):
    """An Idea left in planning with no job and no live Build pages one card."""

    NOW = VerificationOverrunTest.NOW

    def at(self, minutes_ago, tail):
        from agentos.ids import ulid_time_prefix
        return ulid_time_prefix(int((self.NOW - minutes_ago * 60) * 1000)) + tail.ljust(16, "0")

    def family(self, path, *, conversation_ago=150, mission_state="CANCELLED", newer_idea=False):
        """A planning Idea from 3 h ago, one Conversation and the Mission it proposed."""
        StalledBuildTest.snapshot(self, path, [])
        idea, conversation, mission = self.at(180, "I"), self.at(conversation_ago, "C"), self.at(140, "M")
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO nodes VALUES (?, 'Idea', '{\"status\": \"planning\"}')", (idea,))
        conn.execute("INSERT INTO nodes VALUES (?, 'Conversation', '{}')", (conversation,))
        conn.execute("INSERT INTO edges VALUES (?, ?, 'derived_from', 'asserted')", (conversation, idea))
        conn.execute("INSERT INTO nodes VALUES (?, 'Mission', '{}')", (mission,))
        conn.execute("INSERT INTO edges VALUES (?, ?, 'proposes', 'asserted')", (conversation, mission))
        conn.execute("INSERT INTO missions (mission_id, state) VALUES (?, ?)", (mission, mission_state))
        if newer_idea:
            queued = self.at(100, "Q")
            conn.execute("INSERT INTO nodes VALUES (?, 'Idea', '{\"status\": \"queued\"}')", (queued,))
            conn.execute("INSERT INTO edges VALUES (?, ?, 'supersedes', 'asserted')", (queued, idea))
        conn.commit()
        conn.close()
        return idea, conversation

    def stranded(self, path, jobs=()):
        return [item["idea_id"] for item in wd.observe_stranded_planning(path, list(jobs), self.NOW)]

    def test_a_planning_idea_nothing_moves_pages_with_its_age(self):
        # E20 (2026-11-08): its re-plan was cancelled and no job or Build was left.
        with tempfile.TemporaryDirectory() as tmp:
            idea, _ = self.family(f"{tmp}/snapshot.sqlite3")
            found = wd.observe_stranded_planning(f"{tmp}/snapshot.sqlite3", [], self.NOW)
            self.assertEqual(found, [{"idea_id": idea, "hours": 3}])
            self.assertEqual(wd.evaluate_stranded_planning(found), (
                "1 Idea(s) stuck in planning with no planning job and no live Build; "
                f"nothing was re-queued or retired: {idea} for 3 h"))
            self.assertIsNone(wd.evaluate_stranded_planning([]))

    def test_a_running_job_a_live_build_or_a_recent_change_keeps_it_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            idea, conversation = self.family(graph)
            for association in (("idea", idea), ("conversation", conversation)):
                job = {"job_id": "j", "status": "running",
                       "association": {"type": association[0], "id": association[1]}}
                self.assertEqual(self.stranded(graph, [job]), [], association)
            done = {"job_id": "j", "status": "done", "association": {"type": "idea", "id": idea}}
            self.assertEqual(self.stranded(graph, [done]), [idea])
            self.family(graph, mission_state="RUNNING")
            self.assertEqual(self.stranded(graph), [])
            self.family(graph, conversation_ago=10)
            self.assertEqual(self.stranded(graph), [])
            self.family(graph, newer_idea=True)
            self.assertEqual(self.stranded(graph), [])

    def test_an_open_owner_question_is_an_owner_wait_not_stranded_planning(self):
        # 2026-11-14 09:35-10:54: the newest Conversation waited on the owner's answers.
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            idea, conversation = self.family(graph)

            def interview(**fields):
                conn = sqlite3.connect(graph)
                conn.execute("UPDATE nodes SET payload=? WHERE id=?",
                              (json.dumps({"planning_interview": fields}), conversation))
                conn.commit()
                conn.close()
            interview(question_batch={"questions": ["Which repo?"]})
            self.assertEqual(self.stranded(graph), [], "the owner owes an answer")
            interview(question_batch={"questions": ["Which repo?"]}, owner_answer={"text": "this one"})
            self.assertEqual(self.stranded(graph), [idea], "an answered batch waits on nobody")
            interview(question_batch={"questions": ["Which repo?"]})
            older = self.at(170, "O")
            conn = sqlite3.connect(graph)
            conn.execute("UPDATE nodes SET payload='{}' WHERE id=?", (conversation,))
            conn.execute("INSERT INTO nodes VALUES (?, 'Conversation', ?)", (older, json.dumps(
                {"planning_interview": {"question_batch": {"questions": ["old"]}}})))
            conn.execute("INSERT INTO edges VALUES (?, ?, 'derived_from', 'asserted')", (older, idea))
            conn.commit()
            conn.close()
            self.assertEqual(self.stranded(graph), [idea], "only the newest Conversation counts")

    def test_a_family_failed_planning_job_already_names_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            graph = f"{tmp}/snapshot.sqlite3"
            idea, conversation = self.family(graph)
            failed = FailedPlanningJobTest.job(self, "job-1", association=("conversation", conversation))
            self.assertEqual(len(wd.observe_failed_planning_jobs([failed], self.NOW)), 1)
            self.assertEqual(self.stranded(graph, [failed]), [], "failed_planning_job already pages it")
            dismissed = {**failed, "dismissed_at": self.NOW - 30}
            self.assertEqual(self.stranded(graph, [dismissed]), [idea], "a dismissed failure names nothing")

    def test_an_unreadable_snapshot_or_jobs_list_neither_pages_nor_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(wd.observe_stranded_planning(f"{tmp}/missing.sqlite3", [], self.NOW))
            self.assertIsNone(wd.observe_stranded_planning(None, [], self.NOW))
            self.family(f"{tmp}/snapshot.sqlite3")
            self.assertIsNone(wd.observe_stranded_planning(f"{tmp}/snapshot.sqlite3", None, self.NOW))


class WorkerLoopStalledTest(unittest.TestCase):
    NOW = 100_000.0
    PID = 4242
    WORKER = "python3 -B -m agentos worker --state-root /data/agentos"
    SUPERVISED = ("python3 -B -P -m agentos.core_supervisor --state-root /data/agentos "
                  "--postgres-port 5432 --child worker")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = self.tmp.name
        self.actions = os.path.join(self.tmp.name, "infra-watchdog-actions.log")
        self.dumps = os.path.join(self.tmp.name, "logs", "thread-dumps.log")
        self.sent = []

    def heartbeat(self, *, tick_age=wd.WORKER_LOOP_STALL_SECONDS + 1, builds=2, at_age=10):
        return {"pid": self.PID, "at": self.NOW - at_age,
                "driver_last_tick_at": self.NOW - tick_age, "active_build_count": builds}

    def evaluate(self, heartbeat, now=NOW, command=WORKER, pid=PID):
        rows = [(1, 0, 9000, "/sbin/launchd"), (pid, 1, 3000, command)]
        return wd.evaluate_worker_loop_stalled(
            self.state_dir, heartbeat, rows, now,
            lambda target, sig: self.sent.append((target, sig)), self.actions, self.dumps)

    def episode_path(self):
        return os.path.join(self.state_dir, "episode-worker_loop_stalled.json")

    def test_opening_names_tick_age_build_count_and_dump_log(self):
        finding = self.evaluate(self.heartbeat())
        self.assertIn("601s", finding)
        self.assertIn("2 active Build(s)", finding)
        self.assertIn(self.dumps, finding)
        self.assertEqual(self.sent, [(self.PID, signal.SIGUSR1)])
        with open(self.episode_path()) as fh:
            self.assertTrue(json.load(fh)["dump_sent"])

    def test_idle_fresh_stale_and_incomplete_heartbeats_open_nothing(self):
        bare = self.heartbeat()
        del bare["driver_last_tick_at"]
        no_count = self.heartbeat()
        del no_count["active_build_count"]
        cases = {
            "idle": self.heartbeat(builds=0),
            "fresh tick": self.heartbeat(tick_age=wd.WORKER_LOOP_STALL_SECONDS),
            "stale heartbeat": self.heartbeat(at_age=wd.HEARTBEAT_MAX_AGE + 1),
            "no tick field": bare,
            "no count field": no_count,
            "null tick fields": {**self.heartbeat(), "driver_last_tick_at": None,
                                 "active_build_count": None},
        }
        for name, heartbeat in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.evaluate(heartbeat))
                self.assertFalse(os.path.exists(self.episode_path()))
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(self.actions))

    def test_episode_clears_when_tick_is_fresh_or_builds_reach_zero(self):
        for recovered in (self.heartbeat(tick_age=5), self.heartbeat(builds=0)):
            with self.subTest(recovered=recovered):
                self.assertIsNotNone(self.evaluate(self.heartbeat()))
                self.assertTrue(os.path.exists(self.episode_path()))
                self.assertIsNone(self.evaluate(recovered, now=self.NOW))
                self.assertFalse(os.path.exists(self.episode_path()))

    def test_one_signal_per_episode_and_again_only_after_it_clears(self):
        self.evaluate(self.heartbeat())
        for later in (60, 120, 3600):
            finding = self.evaluate(self.heartbeat(tick_age=wd.WORKER_LOOP_STALL_SECONDS + later))
            self.assertIn("one SIGUSR1 was sent", finding)
        self.assertEqual(len(self.sent), 1)
        self.evaluate(self.heartbeat(builds=0))
        self.evaluate(self.heartbeat())
        self.assertEqual(self.sent, [(self.PID, signal.SIGUSR1)] * 2)
        with open(self.actions) as fh:
            records = [json.loads(line) for line in fh]
        self.assertEqual([r["action"] for r in records], ["SIGUSR1", "SIGUSR1"])
        self.assertEqual({r["pid"] for r in records}, {self.PID})

    def test_action_line_is_written_before_the_signal(self):
        def signal_fn(target, sig):
            with open(self.actions) as fh:
                self.sent.append(json.loads(fh.readline())["condition"])
        wd.evaluate_worker_loop_stalled(
            self.state_dir, self.heartbeat(), [(self.PID, 1, 3000, self.WORKER)],
            self.NOW, signal_fn, self.actions, self.dumps)
        self.assertEqual(self.sent, ["worker_loop_stalled"])

    def test_pid_check_signals_only_the_worker(self):
        cases = (
            (self.WORKER, self.PID, True),
            (self.SUPERVISED, self.PID, True),
            (self.SUPERVISED.replace("--child worker", "--child serve"), self.PID, False),
            ("python3 -B -m agentos deploy-once", self.PID, False),
            ("python3 tools/infra_watchdog.py --tick", self.PID, False),
            (self.WORKER, self.PID + 1, False),  # the heartbeat pid is not this row
        )
        for command, row_pid, signalled in cases:
            with self.subTest(command=command, row_pid=row_pid):
                self.sent.clear()
                with contextlib.suppress(FileNotFoundError):
                    os.remove(self.episode_path())
                with contextlib.suppress(FileNotFoundError):
                    os.remove(self.actions)
                finding = self.evaluate(self.heartbeat(), command=command, pid=row_pid)
                self.assertEqual(self.sent, [(self.PID, signal.SIGUSR1)] if signalled else [])
                self.assertEqual(os.path.exists(self.actions), signalled)
                if not signalled:
                    self.assertIn("no thread dump was taken", finding)
                    self.assertIn(self.dumps, finding)

    def test_vanished_worker_reports_no_dump_and_never_retries(self):
        def gone(target, sig):
            self.sent.append(target)
            raise ProcessLookupError
        rows = [(self.PID, 1, 3000, self.WORKER)]
        for now in (self.NOW, self.NOW + 60):
            finding = wd.evaluate_worker_loop_stalled(
                self.state_dir, self.heartbeat(), rows, now, gone, self.actions, self.dumps)
            self.assertIn("no thread dump was taken", finding)
        self.assertEqual(self.sent, [self.PID])

    def test_tick_wires_the_finding_with_os_kill_as_the_signal_seam(self):
        pager = mock.Mock(deliveries={})
        root = self.tmp.name
        os.makedirs(f"{root}/infra-watchdog")
        with open(f"{root}/worker-heartbeat.json", "w") as fh:
            json.dump(self.heartbeat(), fh)
        runway = {"active_mission_count": 1, "eligible_idea_count": 0,
                  "healthy_engine_count": 1}
        with contextlib.ExitStack() as stack:
            for name, value in {"Pager": pager, "_agent_token": "topic",
                                "_gate_running": False, "_origin_main_tip": "abc",
                                "_process_rows": [(self.PID, 1, 3000, self.WORKER)],
                                "observe_runway": runway, "observe_deploy_lag": {}}.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            stack.enter_context(mock.patch.object(
                wd, "_http_fetch", side_effect=lambda path: (200, "text/html", b"<p>ok</p>")))
            stack.enter_context(mock.patch.object(
                wd.shutil, "disk_usage", return_value=mock.Mock(free=float("inf"))))
            kill = stack.enter_context(mock.patch.object(wd.os, "kill"))
            stack.enter_context(mock.patch("builtins.print"))
            findings = wd.run_tick(root, now=self.NOW)
        kill.assert_called_once_with(self.PID, signal.SIGUSR1)
        self.assertIn(f"{root}/logs/thread-dumps.log", findings["worker_loop_stalled"])
        self.assertIn("person's decision", wd.recovery_for("worker_loop_stalled")[1])


class RunwayObservationTest(unittest.TestCase):
    NOW = 1_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = f"{self.tmp.name}/snapshot.sqlite3"
        self.conn = sqlite3.connect(self.db)
        self.conn.executescript("""
            CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, payload TEXT);
            CREATE TABLE edges (src TEXT, dst TEXT, type TEXT, kind TEXT);
            CREATE TABLE missions (mission_id TEXT PRIMARY KEY, state TEXT);
        """)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def node(self, node_id, node_type, payload):
        self.conn.execute("INSERT INTO nodes VALUES (?, ?, ?)",
                          (node_id, node_type, json.dumps(payload)))

    def edge(self, src, dst, edge_type):
        self.conn.execute("INSERT INTO edges VALUES (?, ?, ?, 'asserted')",
                          (src, dst, edge_type))

    def canary(self, node_id, engine, passed=True, observed_at=None):
        self.node(node_id, "Event", {
            "kind": "engine.canary", "engine": engine, "passed": passed,
            "latency_ms": 100,
            "observed_at": self.NOW if observed_at is None else observed_at,
        })

    def observe(self):
        self.conn.commit()
        return wd.observe_runway(self.db, self.NOW)

    def test_counts_all_runway_mission_states(self):
        for index, state in enumerate(wd.ACTIVE_RUNWAY_STATES):
            self.conn.execute("INSERT INTO missions VALUES (?, ?)",
                              (f"m{index}", state))
        self.conn.execute("INSERT INTO missions VALUES ('settled', 'MERGED')")
        self.assertEqual(self.observe()["active_mission_count"], 4)

    def test_canonical_backlog_exclusions(self):
        self.node("i-eligible", "Idea", {"status": "queued"})
        self.node("i-retired", "Idea", {"status": "retired"})
        self.node("i-old", "Idea", {"status": "queued"})
        self.node("i-new-retired", "Idea", {"status": "retired"})
        self.edge("i-new-retired", "i-old", "supersedes")
        self.node("i-planning", "Idea", {"status": "queued"})
        self.node("c-planning", "Conversation", {"status": "planning"})
        self.edge("c-planning", "i-planning", "derived_from")
        self.node("i-live-old", "Idea", {"status": "retired"})
        self.node("i-live-head", "Idea", {"status": "queued"})
        self.edge("i-live-head", "i-live-old", "supersedes")
        self.node("c-live", "Conversation", {"status": "planned"})
        self.edge("c-live", "i-live-old", "derived_from")
        self.node("mission-node", "Mission", {})
        self.edge("c-live", "mission-node", "proposes")
        self.conn.execute("INSERT INTO missions VALUES ('mission-node', 'RUNNING')")
        self.assertEqual(self.observe()["eligible_idea_count"], 1)

    def test_only_latest_fresh_passing_canaries_count(self):
        self.canary("001", "codex", True)
        self.canary("002", "codex", False)
        self.canary("003", "claude", True,
                    self.NOW - wd.CANARY_MAX_AGE_SECONDS)
        self.canary("004", "grok", True, self.NOW + 1)
        self.canary("005", "kimi", True, self.NOW - 60)
        self.assertEqual(self.observe()["healthy_engine_count"], 1)

    def test_malformed_latest_canary_does_not_hide_prior_valid_observation(self):
        self.canary("001", "codex", True)
        self.node("002", "Event", {
            "kind": "engine.canary", "engine": "codex", "passed": "yes",
            "latency_ms": 1, "observed_at": self.NOW,
        })
        self.canary("003", "invented", True)
        self.assertEqual(self.observe()["healthy_engine_count"], 1)


class NativeRunwayTest(unittest.TestCase):
    NOW = 1_000_000.0
    ZERO = {"active_mission_count": 0, "eligible_idea_count": 0,
            "healthy_engine_count": 0}

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        real_import = builtins.__import__
        self.driver_imports = []

        def without_driver(name, *args, **kwargs):
            if name.startswith("psycopg"):
                self.driver_imports.append(name)
                raise AssertionError("native runway tests must not import psycopg")
            return real_import(name, *args, **kwargs)

        stack.enter_context(mock.patch("builtins.__import__", side_effect=without_driver))
        self.graph = mock.Mock()
        self.graph.mission_rows.return_value = []
        self.open_graph = stack.enter_context(mock.patch(
            "agentos.storage.runtime.open_graph", return_value=self.graph))
        self.ideas = stack.enter_context(mock.patch(
            "agentos.storage.idea_queue_reads.actionable_nodes", return_value=[object()]))
        self.canaries = stack.enter_context(mock.patch(
            "agentos.storage.node_reads.latest_canaries", return_value=[self.canary()]))

    def tearDown(self):
        self.assertEqual(self.driver_imports, [])

    def canary(self, **overrides):
        return mock.Mock(payload={"engine": "codex", "passed": True,
                                  "observed_at": self.NOW, "latency_ms": 100,
                                  **overrides})

    def tick(self, root, now, *, selected="postgres.json", overrides=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch(
                "agentos.storage.runtime.selected_config", return_value=selected))
            for name, value in {
                "Pager": mock.Mock(deliveries={}), "_agent_token": "topic",
                "_http_fetch": (200, "text/html", b"<p>ok</p>"),
                "_gate_running": False, "_origin_main_tip": "abc",
                "_process_rows": [], "_port_owner": None,
                "observe_stale_temp": [], "observe_stale_leftovers": [],
                "observe_stale_runs": ([], 0),
                "observe_stale_worktrees": ([], 0),
                "observe_stale_planning_snapshots": ([], 0),
                "observe_verification_overrun": None,
                **(overrides or {}),
            }.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            snapshot_reader = stack.enter_context(mock.patch.object(
                wd, "observe_runway", return_value=self.ZERO.copy()))
            stack.enter_context(mock.patch.object(wd.shutil, "disk_usage",
                return_value=mock.Mock(free=float("inf"))))
            stack.enter_context(mock.patch("builtins.print"))
            findings = wd._run_tick(root, now, f"{root}/snapshot.sqlite3")
            with open(f"{root}/infra-watchdog/status.json") as stream:
                context = json.load(stream)["context"]
            if selected is None:
                snapshot_reader.assert_called_once_with(f"{root}/snapshot.sqlite3", now)
            else:
                snapshot_reader.assert_not_called()
            return findings, {key: context[key] for key in self.ZERO}

    def test_native_tick_counts_and_bounds(self):
        self.graph.mission_rows.return_value = [object(), object()]
        self.ideas.return_value = [object()] * 105
        self.canaries.return_value = [
            self.canary(), self.canary(engine="kimi", observed_at=self.NOW - 60),
            self.canary(engine="claude", passed=False),
            self.canary(engine="grok", observed_at=self.NOW + 1),
            self.canary(engine="muse", observed_at=self.NOW - wd.CANARY_MAX_AGE_SECONDS),
            self.canary(engine="opencode", passed="yes"),
            self.canary(engine="invented"),
        ]
        with tempfile.TemporaryDirectory() as root:
            _, counts = self.tick(root, self.NOW)
            self.assertEqual(counts, {"active_mission_count": 2,
                "eligible_idea_count": 100, "healthy_engine_count": 2})
            self.assertEqual(self.open_graph.call_args.args, (pathlib.Path(root),))
        self.graph.mission_rows.assert_called_once_with(
            states=wd.ACTIVE_RUNWAY_STATES, limit=1000)
        self.ideas.assert_called_once_with(self.graph, ())
        self.canaries.assert_called_once_with(self.graph)
        self.graph.close.assert_called_once_with()

    def test_main_pass_reports_planning_snapshots_with_the_two_day_window(self):
        with tempfile.TemporaryDirectory() as root:
            snapshot = f"{root}/planning-snapshots/job-old"
            os.makedirs(snapshot)
            with open(f"{root}/watchdog-runs-retention", "w") as fh:
                fh.write("enabled\n")
            findings, _ = self.tick(root, self.NOW, overrides={
                "observe_stale_planning_snapshots": ([snapshot], 0)})
            self.assertIsNone(findings["stale_planning_snapshots"])
            self.assertFalse(os.path.exists(snapshot))

    def test_each_tick_sweeps_day_old_leftovers_with_the_temp_leaks(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
                wd, "cleanup_stale_temp", return_value=(0, 0)) as cleanup:
            for now in (self.NOW, self.NOW + 60):
                self.tick(root, now)
        self.assertEqual(cleanup.call_count, 2)
        for call, now in zip(cleanup.call_args_list, (self.NOW, self.NOW + 60)):
            self.assertEqual(call.kwargs["analytics_roots"], [f"{root}/analytics"])
            self.assertEqual(call.kwargs["temp_roots"], [])
            self.assertEqual(call.kwargs["now"], now)
            self.assertEqual(call.kwargs["actions_log"], f"{root}/infra-watchdog-actions.log")
            self.assertTrue(callable(call.kwargs["inspector"]))


    def test_native_episode_qualifies_and_active_mission_clears_it(self):
        with tempfile.TemporaryDirectory() as root:
            for elapsed, qualifies in ((0, False), (wd.EMPTY_RUNWAY_MIN_AGE, False),
                                       (wd.EMPTY_RUNWAY_MIN_AGE + 1, True)):
                findings, _ = self.tick(root, self.NOW + elapsed)
                self.assertEqual(bool(findings["empty_runway"]), qualifies)
            self.graph.mission_rows.return_value = [object()]
            findings, counts = self.tick(root, self.NOW + wd.EMPTY_RUNWAY_MIN_AGE + 2)
            self.assertIsNone(findings["empty_runway"])
            self.assertEqual(counts["active_mission_count"], 1)
            self.assertFalse(pathlib.Path(
                root, "infra-watchdog", "episode-empty_runway.json").exists())

    def test_local_tick_reads_the_tick_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            _, counts = self.tick(root, self.NOW, selected=None)
        self.assertEqual(counts, self.ZERO)
        self.open_graph.assert_not_called()

    def test_native_failures_return_zero_counts_and_clear_finding(self):
        for seam in (self.open_graph, self.graph.mission_rows, self.ideas, self.canaries):
            with self.subTest(seam=seam), tempfile.TemporaryDirectory() as root:
                state_dir = pathlib.Path(root, "infra-watchdog")
                state_dir.mkdir()
                (state_dir / "episode-empty_runway.json").write_text(json.dumps(
                    {"started_at": self.NOW - wd.EMPTY_RUNWAY_MIN_AGE - 1}))
                self.graph.close.reset_mock()
                seam.side_effect = RuntimeError("unavailable")
                try:
                    findings, counts = self.tick(root, self.NOW)
                finally:
                    seam.side_effect = None
                self.assertEqual(counts, self.ZERO)
                self.assertIsNone(findings["empty_runway"])
                if seam is self.open_graph:
                    self.graph.close.assert_not_called()
                else:
                    self.graph.close.assert_called_once_with()


class FinishedPlanningSnapshotTest(unittest.TestCase):
    """A finished conversation's planning snapshot goes on the next armed
    pass; the native storage read is stubbed."""
    NOW = 10_000_000.0

    @staticmethod
    def fact(root="conv-root", state=None, active=False, open_decision=False):
        return {"conversation_root": root, "mission_id": "m" if state else None,
                "mission_state": state, "active_job": active,
                "open_decision": open_decision}

    def snapshot(self, root, name, days):
        path = f"{root}/planning-snapshots/{name}"
        os.makedirs(path)
        with open(f"{path}/file", "w") as fh:
            fh.write("x" * 64)
        age = self.NOW - days * 86400
        os.utime(path, (age, age))
        return path

    def tick(self, root, facts, *, listed=(), armed=True):
        """One watchdog pass; returns (findings, names each read was given)."""
        if armed:
            with open(f"{root}/watchdog-runs-retention", "w") as fh:
                fh.write("enabled\n")
        reads = []

        def read(state_root, names):
            reads.append(list(names))
            self.assertEqual(str(state_root), root)
            if isinstance(facts, Exception):
                raise facts
            return facts

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch(
                "agentos.storage.runtime.selected_config", return_value=None))
            stack.enter_context(mock.patch(
                "agentos.storage.maintenance.planning_snapshot_facts", side_effect=read))
            for name, value in {
                "Pager": mock.Mock(deliveries={}), "_agent_token": "topic",
                "_http_fetch": (200, "text/html", b"<p>ok</p>"),
                "_gate_running": False, "_origin_main_tip": "abc",
                "_process_rows": [], "_port_owner": None,
                "observe_stale_temp": [], "observe_stale_leftovers": [],
                "observe_stale_runs": ([], 0),
                "observe_stale_worktrees": ([], 0),
                "observe_verification_overrun": None,
                "observe_runway": NativeRunwayTest.ZERO.copy(),
                "_planning_jobs": [{"job_id": job, "status": "done"} for job in listed],
            }.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            stack.enter_context(mock.patch.object(wd.shutil, "disk_usage",
                return_value=mock.Mock(free=float("inf"))))
            stack.enter_context(mock.patch("builtins.print"))
            findings = wd._run_tick(root, self.NOW, f"{root}/snapshot.sqlite3")
        return findings, reads

    def actions(self, root):
        try:
            with open(f"{root}/infra-watchdog-actions.log") as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def test_armed_pass_removes_merged_and_old_folders_and_keeps_the_active_one(self):
        for label, active in (("running job", self.fact(state="RUNNING", active=True)),
                              ("open decision", self.fact(state="SPEC_READY",
                                                          open_decision=True))):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                merged = self.snapshot(root, "job-merged", 0.01)
                old = self.snapshot(root, "job-old", 3)
                kept = self.snapshot(root, "job-active", 0.01)
                facts = {"job-merged": self.fact(state="MERGED"),
                         "job-old": self.fact(root=None), "job-active": active}
                findings, reads = self.tick(
                    root, facts, listed=("job-merged", "job-active"))
                self.assertEqual(reads, [["job-active", "job-merged", "job-old"]])
                self.assertFalse(os.path.exists(merged), "the MERGED conversation's folder goes")
                self.assertFalse(os.path.exists(old), "the two-day rule still applies")
                self.assertTrue(os.path.isfile(f"{kept}/file"), f"a {label} keeps the folder")
                self.assertIsNone(findings["stale_planning_snapshots"])
                lines = self.actions(root).splitlines()
                self.assertEqual(sorted(line.split(" ", 1)[1] for line in lines),
                                 ["pruned planning snapshot job-merged",
                                  "pruned planning snapshot job-old"])

    def test_symlinks_locks_and_folders_outside_planning_snapshots_survive(self):
        with tempfile.TemporaryDirectory() as root:
            finished = self.snapshot(root, "job-done", 0.01)
            os.makedirs(f"{root}/planning-snapshots/.locks")
            for outside in (f"{root}/job-linked", f"{root}/runs/job-linked",
                            f"{root}/job-done-elsewhere"):
                os.makedirs(outside)
                with open(f"{outside}/file", "w") as fh:
                    fh.write("keep")
            os.symlink(f"{root}/job-linked", f"{root}/planning-snapshots/job-linked")
            done = self.fact(state="MERGED")
            facts = {"job-done": done, "job-linked": done, ".locks": done,
                     "job-done-elsewhere": done}
            findings, reads = self.tick(root, facts, listed=("job-done", "job-linked"))
            self.assertEqual(reads, [["job-done"]],
                             "only real direct child directories are read")
            self.assertFalse(os.path.exists(finished))
            self.assertTrue(os.path.islink(f"{root}/planning-snapshots/job-linked"))
            self.assertTrue(os.path.isdir(f"{root}/planning-snapshots/.locks"))
            for outside in (f"{root}/job-linked", f"{root}/runs/job-linked",
                            f"{root}/job-done-elsewhere"):
                with open(f"{outside}/file") as fh:
                    self.assertEqual(fh.read(), "keep", outside)
            self.assertIsNone(findings["stale_planning_snapshots"])
            self.assertEqual(self.actions(root).count("pruned planning snapshot"), 1)

    def test_unavailable_read_or_disarmed_retention_leaves_only_the_two_day_rule(self):
        finished = {"job-merged": self.fact(state="MERGED"),
                    "job-old": self.fact(state="CANCELLED")}
        for label, facts, armed in (("read returns None", None, True),
                                    ("read raises", RuntimeError("down"), True),
                                    ("disarmed", finished, False)):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                merged = self.snapshot(root, "job-merged", 0.01)
                old = self.snapshot(root, "job-old", 3)
                findings, reads = self.tick(root, facts, listed=("job-merged",),
                                            armed=armed)
                self.assertTrue(os.path.isfile(f"{merged}/file"),
                                "the finished rule removes nothing")
                if armed:
                    self.assertEqual(reads, [["job-merged", "job-old"]])
                    self.assertFalse(os.path.exists(old))
                    self.assertIsNone(findings["stale_planning_snapshots"])
                    self.assertEqual(self.actions(root).count("pruned planning snapshot"), 1)
                else:
                    self.assertEqual(reads, [], "a disarmed pass does not read")
                    self.assertTrue(os.path.isdir(old))
                    self.assertIsNone(findings["stale_planning_snapshots"])
                    self.assertNotIn("pruned", self.actions(root))

    def test_finished_means_no_active_job_and_a_settled_mission_or_nothing_open(self):
        for fact, finished in (
                (self.fact(state="MERGED"), True),
                (self.fact(state="CANCELLED", open_decision=True), True),
                (self.fact(state="ALREADY_SATISFIED"), True),
                (self.fact(), True),
                (self.fact(state="FAILED"), True),
                (self.fact(state="MERGED", active=True), False),
                (self.fact(active=True), False),
                (self.fact(open_decision=True), False),
                (self.fact(state="RUNNING", open_decision=True), False),
                (self.fact(root=None, state="MERGED"), False),
                (None, False)):
            with self.subTest(fact=fact):
                self.assertIs(wd._conversation_finished(fact), finished)

    def test_finished_snapshots_without_a_folder_or_with_an_empty_root_read_nothing(self):
        read = mock.Mock(return_value={})
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(wd.observe_finished_planning_snapshots(root, read), [])
            os.makedirs(f"{root}/planning-snapshots/.locks")
            self.assertEqual(wd.observe_finished_planning_snapshots(root, read), [])
        read.assert_not_called()
        self.assertEqual(wd.merge_finished_snapshots(["a"], 5, ["a"]), (["a"], 5, None))


_TO_RUNNING = (("APPROVED", "approve"), ("RUNNING", "launch"))
_TO_MERGED = _TO_RUNNING + (("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                            ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"))


class RetentionGraphTest(NativeGraphCase):
    """Run retention reads unsettled missions from the state root's native
    graph. No SQLite graph exists in the state root."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        self.configure_native_state()

    @contextlib.contextmanager
    def state_root(self):
        yield str(self.root)

    def missions_graph(self, allocated_run):
        """One live run, one merged run, and one FAILED mission whose only
        run is recorded as an allocation. Returns the state root's graph
        path and each fixture run's folder name ("run-live", "run-done")."""
        names = {}
        for mission_id, steps in (("m-live", _TO_RUNNING), ("m-done", _TO_MERGED)):
            self.mission(mission_id, goal=mission_id)
            run = self.graph.put_node("Run", {"engine": "codex"},
                                      {"creator": "agentos", "mission": mission_id})
            self.graph.put_edge(mission_id, run.id, "executed_as")
            self.advance(mission_id, *steps, run_id=run.id)
            names["run-" + mission_id[2:]] = run.id
        self.mission("m-retry", goal="m-retry")
        self.advance("m-retry", *_TO_RUNNING, ("FAILED", "provider_failed"))
        allocation = self.graph.put_node(
            "Run", {"allocation": {"run_id": allocated_run}}, {"creator": "fixture"})
        self.graph.put_edge("m-retry", allocation.id, "executed_as")
        return os.path.join(self.root, "graph.sqlite3"), names

    def test_stale_runs_are_counted_disarmed_and_pruned_only_when_armed(self):
        now = 10_000_000.0
        with self.state_root() as tmp:
            graph, names = self.missions_graph("run-retry")
            run = lambda name: names.get(name, name)
            old = now - (wd.RUNS_RETENTION_DAYS + 1) * 86400
            for name, age in (("run-live", old), ("run-done", old),
                              ("run-retry", old), ("run-fresh", now - 60),
                              ("run-orphan", old)):
                folder = f"{tmp}/runs/{run(name)}"
                os.makedirs(folder)
                with open(f"{folder}/stdout", "w") as fh:
                    fh.write("x" * 1024)
                os.utime(folder, (age, age))
            stale, total = wd.observe_stale_runs(tmp, graph, now)
            self.assertEqual([os.path.basename(p) for p in stale],
                             [run("run-done"), "run-orphan"],
                             "live, retrying, and fresh runs are protected")
            self.assertEqual(total, 2048)
            pruned = []
            with mock.patch("builtins.print") as printed:
                self.assertIsNone(wd.evaluate_stale_runs(
                    stale, total, armed=False, prune=pruned.append))
            self.assertIn("retention disabled", printed.call_args.args[0])
            self.assertEqual(pruned, [], "disarmed: nothing removed")
            self.assertTrue(os.path.isdir(f"{tmp}/runs/{run('run-done')}"))
            self.assertIsNone(wd.evaluate_stale_runs([], 0, armed=True,
                                                     prune=pruned.append))
            with open(f"{tmp}/watchdog-runs-retention", "w") as fh:
                fh.write("enabled\n")
            self.assertTrue(wd._runs_retention_enabled(tmp))
            actions = f"{tmp}/infra-watchdog-actions.log"
            finding = wd.evaluate_stale_runs(
                stale, total, armed=True,
                prune=lambda paths: wd.prune_runs(paths, actions, now))
            self.assertIsNone(finding)
            self.assertFalse(os.path.exists(f"{tmp}/runs/{run('run-done')}"))
            self.assertTrue(os.path.isdir(f"{tmp}/runs/{run('run-live')}"))
            self.assertTrue(os.path.isdir(f"{tmp}/runs/run-retry"))
            with open(actions) as fh:
                self.assertEqual(fh.read().count("pruned run artifacts"), 2)
            # A state root without a native graph cannot answer; the retired
            # SQLite graph is not read in its place.
            self.assertEqual(wd.observe_stale_runs(tmp, f"{tmp}/retired/graph.sqlite3", now),
                             ([], 0), "an unreadable graph protects everything")
            self.assertEqual(wd.observe_stale_runs(f"{tmp}/none", graph, now),
                             ([], 0))

    def test_retained_worktrees_snapshots_and_backups_share_the_retention_flag(self):
        now = 10_000_000.0
        old = now - (wd.RUNS_RETENTION_DAYS + 1) * 86400
        with self.state_root() as tmp:
            graph, names = self.missions_graph("run-candidate")
            run = lambda name: names.get(name, name)

            def tree(path, age, marker=None):
                os.makedirs(path)
                with open(f"{path}/file", "w") as fh:
                    fh.write("x" * 512)
                if marker:
                    with open(f"{path}/.git", "w") as fh:
                        fh.write(marker)
                os.utime(path, (age, age))

            repo = f"{tmp}/worktrees/app"
            pointer = f"gitdir: {tmp}/nowhere/.git/worktrees/x"
            for name, age in (("run-live", old), ("run-done", old),
                              ("run-candidate", old), ("run-fresh", now - 60),
                              ("run-orphan", old)):
                tree(f"{repo}/{run(name)}", age, pointer)
            os.symlink(f"{repo}/{run('run-live')}", f"{repo}/run-link")
            snapshots = f"{tmp}/planning-snapshots"
            os.makedirs(f"{snapshots}/.locks")
            os.utime(f"{snapshots}/.locks", (old, old))
            for name, age in (("job-active", old), ("job-old", old),
                              ("job-fresh", now - 60)):
                tree(f"{snapshots}/{name}/worktree", age)
                os.utime(f"{snapshots}/{name}", (age, age))
            backups = f"{tmp}/backups"
            for index in range(10):
                path = f"{backups}/postgres-{index:02d}"
                tree(path, old)
                with open(f"{path}/manifest.json", "w") as fh:
                    fh.write("{}")
            tree(f"{backups}/postgres-incomplete", old)

            stale, total = wd.observe_stale_worktrees(tmp, graph, now)
            self.assertEqual([os.path.basename(p) for p in stale],
                             [run("run-done"), "run-orphan"],
                             "live, recovery-candidate, fresh and symlinked "
                             "worktrees are protected")
            self.assertEqual(total, 2 * (512 + len(pointer)))
            self.assertEqual(wd.observe_stale_worktrees(
                tmp, f"{tmp}/retired/graph.sqlite3", now), ([], 0))
            snaps, _ = wd.observe_stale_planning_snapshots(
                tmp, {"job-active"}, now)
            self.assertEqual([os.path.basename(p) for p in snaps], ["job-old"])
            self.assertEqual(wd.observe_stale_planning_snapshots(
                tmp, None, now), ([], 0), "an unknown job list protects everything")
            inventory = wd.observe_legacy_backups(tmp, 8)
            self.assertEqual((inventory["count"], inventory["retain"]), (10, 8))
            self.assertEqual([os.path.basename(p) for p in inventory["beyond_retention"]],
                             ["postgres-00", "postgres-01"])

            actions = f"{tmp}/infra-watchdog-actions.log"
            pruned = []
            with mock.patch("builtins.print") as printed:
                self.assertIsNone(wd.evaluate_stale_retained(
                    stale, total, label="execution worktrees", armed=False,
                    prune=pruned.append))
                self.assertIsNone(wd.evaluate_legacy_backups(
                    inventory, armed=False, prune=pruned.append))
            self.assertEqual(pruned, [], "disarmed: nothing removed")
            self.assertIn("retention disabled", printed.call_args.args[0])

            prune = lambda label: (lambda paths: wd.prune_retained(
                paths, actions, now, label))
            self.assertIsNone(wd.evaluate_stale_retained(
                stale, total, label="execution worktrees", armed=True,
                prune=prune("execution worktree")))
            self.assertIsNone(wd.evaluate_stale_retained(
                snaps, 0, label="planning snapshots", armed=True,
                prune=prune("planning snapshot"),
                keep_days=wd.PLANNING_SNAPSHOT_RETENTION_DAYS))
            self.assertIsNone(wd.evaluate_legacy_backups(
                inventory, armed=True, prune=prune("legacy backup set")))
            for kept in (f"worktrees/app/{run('run-live')}", "worktrees/app/run-candidate",
                         "worktrees/app/run-fresh", "planning-snapshots/job-active",
                         "planning-snapshots/job-fresh", "planning-snapshots/.locks",
                         "backups/postgres-02", "backups/postgres-09",
                         "backups/postgres-incomplete"):
                self.assertTrue(os.path.isdir(f"{tmp}/{kept}"), kept)
            for gone in (f"worktrees/app/{run('run-done')}", "worktrees/app/run-orphan",
                         "planning-snapshots/job-old", "backups/postgres-00",
                         "backups/postgres-01"):
                self.assertFalse(os.path.exists(f"{tmp}/{gone}"), gone)
            with open(actions) as fh:
                lines = fh.read()
            self.assertEqual(lines.count("pruned execution worktree"), 2)
            self.assertEqual(lines.count("pruned planning snapshot"), 1)
            self.assertEqual(lines.count("pruned legacy backup set"), 2)

            # A repeat pass finds nothing left to remove.
            self.assertEqual(wd.observe_stale_worktrees(tmp, graph, now), ([], 0))
            self.assertEqual(wd.observe_stale_planning_snapshots(
                tmp, {"job-active"}, now), ([], 0))
            self.assertEqual(wd.observe_legacy_backups(tmp, 8)["beyond_retention"], [])

    def test_prepared_worktree_of_an_unsettled_run_is_kept(self):
        now = 10_000_000.0
        old = now - 20 * 86400
        with self.state_root() as tmp:
            graph, names = self.missions_graph("run-candidate")
            for name in ("run-live", "run-candidate", "run-done"):
                path = f"{tmp}/worktrees/app/prepared-{names.get(name, name)}"
                os.makedirs(path)
                os.utime(path, (old, old))
            stale, _ = wd.observe_stale_worktrees(tmp, graph, now)
            self.assertEqual([os.path.basename(p) for p in stale],
                             [f"prepared-{names['run-done']}"],
                             "an unsettled run's prepared checkout stays; a "
                             "settled run's is stale")


class RuntimeTickRunwayTest(unittest.TestCase):
    def test_a_complete_prune_is_logged_and_only_leftovers_page(self):
        stale = ["a", "b", "c"]
        with mock.patch("builtins.print") as printed:
            self.assertIsNone(wd.evaluate_stale_retained(
                stale, 0, label="run artifact folders", armed=True,
                prune=lambda paths: list(paths)))
        self.assertIn("pruned 3 of 3 run artifact folders", printed.call_args.args[0])
        finding = wd.evaluate_stale_retained(
            stale, 0, label="run artifact folders", armed=True,
            prune=lambda paths: paths[:1])
        self.assertTrue(finding.startswith("pruned 1 of 3 run artifact folders"), finding)
        self.assertTrue(finding.endswith("; 2 remain"), finding)

    def test_planning_snapshots_use_the_two_day_window(self):
        now = 10_000_000.0
        self.assertEqual(wd.PLANNING_SNAPSHOT_RETENTION_DAYS, 2)
        self.assertEqual(wd.RUNS_RETENTION_DAYS, 14)
        with tempfile.TemporaryDirectory() as tmp:
            snapshots = f"{tmp}/planning-snapshots"
            for name, days in (("job-listed", 3), ("job-old", 3),
                               ("job-recent", 1), (".locks", 3)):
                os.makedirs(f"{snapshots}/{name}")
                age = now - days * 86400
                os.utime(f"{snapshots}/{name}", (age, age))
            stale, _ = wd.observe_stale_planning_snapshots(
                tmp, {"job-listed"}, now)
            self.assertEqual([os.path.basename(p) for p in stale], ["job-old"],
                             "a 3-day-old unlisted snapshot is stale; a 1-day-old "
                             "one, a listed job's and the lock directory stay")
            self.assertEqual(wd.observe_stale_planning_snapshots(
                tmp, None, now), ([], 0), "an unknown job list protects everything")

    def test_native_page_probe_uses_configured_identity_but_readiness_stays_bare(self):
        with mock.patch('agentos.storage.runtime.selected_config', return_value='fixture'), mock.patch(
                'agentos.storage.runtime.read_config', return_value={'browser_login': 'fixture@example.invalid'}) as config, mock.patch.object(
                wd.urllib.request, 'urlopen') as open_url:
            wd._http_fetch('/')
            request = open_url.call_args.args[0]
            self.assertEqual(request.get_header('Tailscale-user-login'), 'fixture@example.invalid')
            config.reset_mock()
            wd._http_fetch('/api/v1/readiness')
            self.assertEqual(open_url.call_args.args[0].header_items(), [])
            config.assert_not_called()

    def test_native_page_probe_falls_back_to_the_agent_token_when_no_browser_login_is_linked(self):
        # The core links no browser login, so pages answered 403 and the front
        # door read as dead on every tick (2026-10-12); the host's agent token
        # is the read-only bearer serve already accepts for GET pages.
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'agent-token'), 'w') as fh:
                fh.write('fixture-token\n')
            with mock.patch.object(wd, 'STATE_ROOT', tmp), mock.patch(
                    'agentos.storage.runtime.selected_config', return_value='fixture'), mock.patch(
                    'agentos.storage.runtime.read_config', return_value={}), mock.patch.object(
                    wd.urllib.request, 'urlopen') as open_url:
                wd._http_fetch('/')
                self.assertEqual(open_url.call_args.args[0].header_items(),
                                 [('Authorization', 'Bearer fixture-token')])
                wd._http_fetch('/api/v1/readiness')
                self.assertEqual(open_url.call_args.args[0].header_items(), [])
            os.remove(os.path.join(tmp, 'agent-token'))
            with mock.patch.object(wd, 'STATE_ROOT', tmp), mock.patch(
                    'agentos.storage.runtime.selected_config', return_value=None):
                self.assertIsNone(wd._page_credential())

    def test_unavailable_native_observation_keeps_health_checks_and_refuses_cleanup(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            os.makedirs(os.path.join(tmp, 'infra-watchdog'))
            stack.enter_context(mock.patch('agentos.report_graph.current_graph_snapshot', side_effect=RuntimeError('fixture unavailable')))
            stack.enter_context(mock.patch('agentos.live_proof.check_state', return_value={}))
            for name, value in {'Pager': mock.Mock(deliveries={}), '_agent_token': 'fixture',
                                '_gate_running': False, '_origin_main_tip': None,
                                '_process_rows': [], 'observe_deploy_lag': {}}.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            fetch = stack.enter_context(mock.patch.object(wd, '_http_fetch', side_effect=OSError('fixture offline')))
            cleanup = stack.enter_context(mock.patch.object(wd, 'observe_stale_runs'))
            stack.enter_context(mock.patch('builtins.print'))
            findings = wd.run_tick(tmp, now=5000)
            self.assertIn('unavailable', findings['graph_observation'])
            self.assertIsNone(findings['serve_readiness'], 'one missed reading is not an outage')
            fetch.assert_called_once_with('/api/v1/readiness')
            findings = wd.run_tick(tmp, now=5060)
            self.assertIn('fixture offline', findings['serve_readiness'], 'two ticks confirm')
            cleanup.assert_not_called()

    def test_tick_wires_finding_context_pager_and_summary(self):
        pages, clears = [], []
        pager = mock.Mock(deliveries={})
        pager.page.side_effect = lambda c, m: pages.append((c, m)) or True
        pager.clear.side_effect = lambda c: clears.append(c)
        now = 5000.0
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = f"{tmp}/infra-watchdog"
            os.makedirs(f"{tmp}/logs")
            os.makedirs(state_dir)
            with open(f"{state_dir}/episode-empty_runway.json", "w") as fh:
                json.dump({"started_at": now - wd.EMPTY_RUNWAY_MIN_AGE - 1}, fh)
            fetch = lambda path: (200, "text/html", b"<p>ok</p>")
            runway = {"active_mission_count": 0, "eligible_idea_count": 3,
                      "healthy_engine_count": 2}
            patches = (
                mock.patch.object(wd, "Pager", return_value=pager),
                mock.patch.object(wd, "_agent_token", return_value="topic"),
                mock.patch.object(wd, "_http_fetch", side_effect=fetch),
                mock.patch.object(wd, "_gate_running", return_value=False),
                mock.patch.object(wd, "_origin_main_tip", return_value="abc"),
                mock.patch.object(wd, "_process_rows", return_value=[]),
                mock.patch.object(wd, "observe_runway", return_value=runway),
                mock.patch.object(wd.shutil, "disk_usage",
                                  return_value=mock.Mock(free=float("inf"))),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                    patches[5], patches[6], patches[7], \
                    mock.patch("builtins.print") as printed:
                findings = wd.run_tick(tmp, now=now)
            self.assertIn("empty execution runway", findings["empty_runway"])
            self.assertTrue(any(c == "empty_runway" for c, _ in pages))
            with open(f"{state_dir}/status.json") as fh:
                status = json.load(fh)
            self.assertEqual(status["context"]["eligible_idea_count"], 3)
            self.assertEqual(status["context"]["healthy_engine_count"], 2)
            self.assertIn("runway=0/3/2 age=3601s", printed.call_args.args[0])


class RuntimeTickOrphanedWorkerTest(unittest.TestCase):
    def test_orphaned_worker_row_pages_through_the_standard_pager_path(self):
        pages, clears = [], []
        pager = mock.Mock(deliveries={})
        pager.page.side_effect = lambda c, m: pages.append((c, m)) or True
        pager.clear.side_effect = lambda c: clears.append(c)
        now = 5000.0
        rows = [(818, 1, wd.ORPHANED_WORKER_MIN_AGE + 5,
                 "/usr/bin/python3 -B -m agentos worker")]
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = f"{tmp}/infra-watchdog"
            os.makedirs(f"{tmp}/logs")
            os.makedirs(state_dir)
            fetch = lambda path: (200, "text/html", b"<p>ok</p>")
            runway = {"active_mission_count": 0, "eligible_idea_count": 0,
                      "healthy_engine_count": 0}
            patches = (
                mock.patch.object(wd, "Pager", return_value=pager),
                mock.patch.object(wd, "_agent_token", return_value="topic"),
                mock.patch.object(wd, "_http_fetch", side_effect=fetch),
                mock.patch.object(wd, "_gate_running", return_value=False),
                mock.patch.object(wd, "_origin_main_tip", return_value="abc"),
                mock.patch.object(wd, "_process_rows", return_value=rows),
                mock.patch.object(wd, "observe_runway", return_value=runway),
                mock.patch.object(wd.shutil, "disk_usage",
                                  return_value=mock.Mock(free=float("inf"))),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                    patches[5], patches[6], patches[7], \
                    mock.patch("builtins.print"):
                findings = wd.run_tick(tmp, now=now)
            self.assertIn("818", findings["orphaned_workers"])
            self.assertTrue(any(c == "orphaned_workers" for c, _ in pages))

    def test_no_orphaned_worker_clears_the_condition(self):
        pager = mock.Mock(deliveries={})
        pager.page.side_effect = lambda *a, **k: True
        clears = []
        pager.clear.side_effect = lambda c: clears.append(c)
        now = 5000.0
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = f"{tmp}/infra-watchdog"
            os.makedirs(f"{tmp}/logs")
            os.makedirs(state_dir)
            fixture = front_door_fixture(now)
            fetch = lambda path: fixture[path]
            runway = {"active_mission_count": 0, "eligible_idea_count": 0,
                      "healthy_engine_count": 0}
            patches = (
                mock.patch.object(wd, "Pager", return_value=pager),
                mock.patch.object(wd, "_agent_token", return_value="topic"),
                mock.patch.object(wd, "_http_fetch", side_effect=fetch),
                mock.patch.object(wd, "_gate_running", return_value=False),
                mock.patch.object(wd, "_origin_main_tip", return_value="abc"),
                mock.patch.object(wd, "_process_rows", return_value=[]),
                mock.patch.object(wd, "observe_runway", return_value=runway),
                mock.patch.object(wd.shutil, "disk_usage",
                                  return_value=mock.Mock(free=float("inf"))),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                    patches[5], patches[6], patches[7], \
                    mock.patch("builtins.print"):
                findings = wd.run_tick(tmp, now=now)
            self.assertIsNone(findings["orphaned_workers"])
            self.assertIn("orphaned_workers", clears)
            self.assertIn('/app.js', findings['front_door'])
            status = json.loads(pathlib.Path(state_dir, 'status.json').read_text())
            reading = status['context']['product_readings']['front_door']
            self.assertEqual(reading['status'], 'failed')
            self.assertEqual(reading['target']['commit'], 'a' * 40)


class StatusFileTest(unittest.TestCase):
    def test_write_status_is_atomic_and_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale_tmp = f"{tmp}/status.json.tmp"
            with open(stale_tmp, "w") as fh:
                fh.write("stale")
            os.chmod(stale_tmp, 0o644)
            wd.write_status(
                tmp,
                {"serve_readiness": None, "low_disk": "low"},
                {"gate_running": True, "origin_main_tip": "abc123456"},
                1234.5)
            with open(f"{tmp}/status.json") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["schema"],
                             "agentos.infra-watchdog-status.v1")
            self.assertEqual(payload["at"], 1234.5)
            self.assertEqual(payload["findings"]["low_disk"], "low")
            self.assertTrue(payload["context"]["gate_running"])
            self.assertEqual(
                os.stat(f"{tmp}/status.json").st_mode & 0o777, 0o600)
            self.assertFalse(
                [f for f in os.listdir(tmp) if f.endswith(".tmp")])


class ConfirmTwiceTest(unittest.TestCase):
    def test_one_tick_race_is_suppressed_two_ticks_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(wd.confirm_twice(tmp, "park", True, 1.0))
            self.assertTrue(wd.confirm_twice(tmp, "park", True, 2.0))
            self.assertFalse(wd.confirm_twice(tmp, "park", False, 3.0))
            self.assertFalse(wd.confirm_twice(tmp, "park", True, 4.0))


class GateFailedModulesTest(unittest.TestCase):
    RED = json.dumps({
        "status": "deferred", "reason": "candidate_gate_failed",
        "commit": "abc", "failed_at": 1.0,
        "detail": 'gate red {"brace": "inside a quoted detail"}',
        "failed_modules": ["test_alpha", "test_beta"],
    })
    GREEN = json.dumps({"status": "deployed", "commit": "def"})

    def test_newest_red_record_yields_modules(self):
        text = "deploy: swept stale candidate stages: x\n" + self.GREEN \
            + "\nnot json {broken\n" + self.RED
        self.assertEqual(wd.latest_gate_failed_modules(text),
                         ["test_alpha", "test_beta"])

    def test_green_after_red_means_no_current_red(self):
        self.assertIsNone(
            wd.latest_gate_failed_modules(self.RED + "\n" + self.GREEN))

    def test_empty_or_garbage_is_none(self):
        self.assertIsNone(wd.latest_gate_failed_modules(""))
        self.assertIsNone(wd.latest_gate_failed_modules("{not json"))
        red_without_modules = json.dumps(
            {"status": "deferred", "reason": "candidate_gate_failed"})
        self.assertIsNone(wd.latest_gate_failed_modules(red_without_modules))


class RedParkModulesTest(unittest.TestCase):
    def base_state(self, **extra):
        return {"deployed_commit": "aaa",
                "failed_candidate": {"commit": "bbb123456789",
                                     "failed_at": 0.0,
                                     "detail": "gate exited 1", **extra}}

    def test_attestation_modules_are_named(self):
        finding = wd.evaluate_red_park(
            self.base_state(failed_modules=["test_alpha", "test_beta"]),
            wd.RED_PARK_MAX_AGE + 1)
        self.assertIn("failed modules: test_alpha, test_beta", finding)

    def test_log_parsed_modules_fill_a_bare_attestation(self):
        finding = wd.evaluate_red_park(
            self.base_state(), wd.RED_PARK_MAX_AGE + 1,
            failed_modules=["test_gamma"])
        self.assertIn("failed modules: test_gamma", finding)

    def test_no_modules_anywhere_keeps_the_plain_page(self):
        finding = wd.evaluate_red_park(self.base_state(),
                                       wd.RED_PARK_MAX_AGE + 1)
        self.assertIn("gate exited 1", finding)
        self.assertNotIn("failed modules", finding)


class DeployLagTest(unittest.TestCase):
    NOW = 1_000_000.0

    def observation(self, **overrides):
        base = {"deployed": "a" * 40, "tip": "b" * 40,
                "lag": wd.DEPLOY_LAG_COMMITS + 1,
                "oldest_commit_at": self.NOW - wd.DEPLOY_LAG_MIN_AGE - 1,
                "error": None, "touches_deploy_py": False}
        base.update(overrides)
        return base

    def test_over_both_thresholds_pages_with_shas_and_lag(self):
        finding = wd.evaluate_deploy_lag(self.observation(), None, self.NOW)
        self.assertIn(f"{wd.DEPLOY_LAG_COMMITS + 1} commits undeployed",
                      finding)
        self.assertIn("a" * 9, finding)
        self.assertIn("b" * 9, finding)

    def test_lag_at_threshold_or_young_oldest_is_quiet(self):
        self.assertIsNone(wd.evaluate_deploy_lag(
            self.observation(lag=wd.DEPLOY_LAG_COMMITS), None, self.NOW))
        young = self.observation(
            oldest_commit_at=self.NOW - wd.DEPLOY_LAG_MIN_AGE)
        self.assertIsNone(wd.evaluate_deploy_lag(young, None, self.NOW))

    def test_fetch_failure_pages_lag_unknown_not_silence(self):
        broken = self.observation(error="git fetch failed (timeout)",
                                  lag=None, oldest_commit_at=None)
        finding = wd.evaluate_deploy_lag(broken, None, self.NOW)
        self.assertIn("deploy lag unknown", finding)
        self.assertIn("git fetch failed", finding)

    def test_red_gate_modules_are_named_in_the_page(self):
        finding = wd.evaluate_deploy_lag(
            self.observation(), ["test_alpha", "test_beta"], self.NOW)
        self.assertIn("gate red on: test_alpha, test_beta", finding)

    def test_no_deployed_commit_is_quiet(self):
        self.assertIsNone(wd.evaluate_deploy_lag(
            self.observation(deployed=""), None, self.NOW))


class SelfhealStrandedTest(unittest.TestCase):
    def observation(self, **overrides):
        base = {"deployed": "a" * 40, "tip": "b" * 40,
                "lag": wd.UNDEPLOYED_SELFHEAL_COMMITS + 1,
                "oldest_commit_at": 1.0, "error": None,
                "touches_deploy_py": True}
        base.update(overrides)
        return base

    def test_stranded_selfheal_fires(self):
        finding = wd.evaluate_selfheal(self.observation())
        self.assertIn("self-healing changes are stranded undeployed", finding)
        self.assertIn("agentos/deploy.py", finding)

    def test_thresholds_and_touch_requirement(self):
        self.assertIsNone(wd.evaluate_selfheal(
            self.observation(lag=wd.UNDEPLOYED_SELFHEAL_COMMITS)))
        self.assertIsNone(wd.evaluate_selfheal(
            self.observation(touches_deploy_py=False)))
        self.assertIsNone(wd.evaluate_selfheal(
            self.observation(error="git fetch failed")))

    def test_informational_page_fires_once_and_never_repeats(self):
        sent = []
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: clock[0],
                             send=lambda c, m, p: sent.append((c, p)) or True,
                             recover=lambda c: True)
            self.assertTrue(pager.page("undeployed_selfheal", "stranded",
                                       once=True, priority="default"))
            clock[0] += wd.PAGE_DEDUPE_SECONDS + 1
            self.assertFalse(pager.page("undeployed_selfheal", "stranded",
                                        once=True, priority="default"))
            self.assertEqual(sent, [("undeployed_selfheal", "default")])


class PagerEscalationTest(unittest.TestCase):
    def test_second_and_later_pages_escalate_to_urgent(self):
        sent = []
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: clock[0],
                             send=lambda c, m, p: sent.append(p) or True,
                             recover=lambda c: True)
            pager.page("deploy_lag", "lagging")
            clock[0] += wd.PAGE_DEDUPE_SECONDS + 1
            pager.page("deploy_lag", "lagging")
            clock[0] += wd.PAGE_DEDUPE_SECONDS + 1
            pager.page("deploy_lag", "lagging")
            self.assertEqual(sent, ["high", "urgent", "urgent"])

    def test_recovery_clear_resets_escalation(self):
        sent = []
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            pager = wd.Pager(tmp, "topic", now_fn=lambda: clock[0],
                             send=lambda c, m, p: sent.append(p) or True,
                             recover=lambda c: True)
            pager.page("deploy_lag", "lagging")
            clock[0] += wd.PAGE_DEDUPE_SECONDS + 1
            pager.page("deploy_lag", "lagging")
            pager.clear("deploy_lag")
            pager.page("deploy_lag", "lagging again")
            self.assertEqual(sent, ["high", "urgent", "high"])


class WedgedDeployOnceTest(unittest.TestCase):
    NOW = 1_000_000.0
    OLD = wd.WEDGED_DEPLOY_ONCE_AGE + 60

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = self.tmp.name
        self.actions_log = os.path.join(self.tmp.name, "actions.log")
        self.kills = []

    def kill_fn(self, pid):
        # The evidence line must exist BEFORE the kill runs (crash-safe).
        with open(self.actions_log) as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        self.kills.append((pid, records))
        return "terminated"

    def evaluate(self, hit, log_size, now):
        return wd.evaluate_wedged_deploy_once(
            self.state_dir, hit, log_size, now, self.kill_fn,
            self.actions_log)

    def test_matches_only_the_exact_deploy_once_command(self):
        rows = [
            (10, 1, self.OLD, "python3 -B -m agentos serve"),
            (11, 1, self.OLD, "python3 -B -m agentos worker"),
            (12, 1, self.OLD, "python3 -B tools/test_gate.py"),
            (13, 1, self.OLD, "Python -m unittest tests.test_deploy"),
            (14, 1, None, "python3 -B -m agentos deploy-once --repo r"),
            (15, 1, self.OLD,
             "/usr/bin/python3 -B -m agentos deploy-once --repo r --python p"),
        ]
        self.assertEqual(wd.find_deploy_once(rows), (15, self.OLD))
        self.assertIsNone(wd.find_deploy_once(rows[:5]))

    def test_young_or_absent_process_is_quiet_and_clears_episode(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        finding, killed = self.evaluate(
            (7, wd.WEDGED_DEPLOY_ONCE_AGE), 100, self.NOW + 120)
        self.assertIsNone(finding)
        self.assertFalse(killed)
        self.assertEqual(self.evaluate(None, 100, self.NOW + 240),
                         (None, False))
        self.assertFalse(os.path.exists(
            os.path.join(self.state_dir, "episode-wedged_deploy_once.json")))

    def test_first_detection_pages_only(self):
        finding, killed = self.evaluate((7, self.OLD), 100, self.NOW)
        self.assertIn("deploy-once pid 7", finding)
        self.assertFalse(killed)
        self.assertEqual(self.kills, [])

    def test_quiet_window_not_elapsed_never_kills(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        finding, killed = self.evaluate(
            (7, self.OLD), 100,
            self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET - 1)
        self.assertIn("kill only after", finding)
        self.assertFalse(killed)
        self.assertEqual(self.kills, [])

    def test_log_advance_blocks_the_kill_and_rearms(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        after_window = self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET + 1
        finding, killed = self.evaluate((7, self.OLD), 250, after_window)
        self.assertIn("deploy log advancing", finding)
        self.assertFalse(killed)
        # The re-armed window starts over: one hour later, still no kill.
        finding, killed = self.evaluate((7, self.OLD), 250,
                                        after_window + 3600)
        self.assertFalse(killed)
        self.assertEqual(self.kills, [])

    def test_full_quiet_window_with_no_log_advance_kills_once(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        kill_at = self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET
        finding, killed = self.evaluate((7, self.OLD), 100, kill_at)
        self.assertTrue(killed)
        self.assertIn("killed wedged deploy-once pid 7", finding)
        self.assertIn("next LaunchAgent cycle retries", finding)
        (pid, records_at_kill_time), = self.kills
        self.assertEqual(pid, 7)
        record, = records_at_kill_time
        self.assertEqual(record["condition"], "wedged_deploy_once")
        self.assertEqual(record["pid"], 7)
        self.assertEqual(record["age_seconds"], self.OLD)
        self.assertEqual(record["killed_at"], kill_at)
        self.assertEqual(record["evidence"]["first_seen"], self.NOW)
        self.assertEqual(record["evidence"]["log_size"], 100)
        self.assertFalse(os.path.exists(
            os.path.join(self.state_dir, "episode-wedged_deploy_once.json")))

    def test_disarmed_door_logs_evidence_and_pages_without_killing(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        kill_at = self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET
        finding, acted = wd.evaluate_wedged_deploy_once(
            self.state_dir, (7, self.OLD), 100, kill_at, self.kill_fn,
            self.actions_log, armed=False)
        self.assertTrue(acted)
        self.assertEqual(self.kills, [])
        self.assertIn("termination door is disabled", finding)
        self.assertIn("watchdog-kill-authority", finding)
        with open(self.actions_log) as fh:
            record, = [json.loads(line) for line in fh]
        self.assertIs(record["armed"], False)
        self.assertEqual(record["observed_at"], kill_at)
        self.assertNotIn("killed_at", record)
        # The episode survives, so an owner enable acts on the next tick.
        self.assertTrue(os.path.exists(
            os.path.join(self.state_dir, "episode-wedged_deploy_once.json")))

    def test_kill_authority_flag_file_controls_arming(self):
        flag = os.path.join(self.state_dir, "watchdog-kill-authority")
        self.assertFalse(wd._kill_authority_enabled(self.state_dir))
        with open(flag, "w") as fh:
            fh.write("enabled\n")
        self.assertTrue(wd._kill_authority_enabled(self.state_dir))
        with open(flag, "w") as fh:
            fh.write("anything else")
        self.assertFalse(wd._kill_authority_enabled(self.state_dir))

    def test_a_different_pid_restarts_detection(self):
        self.evaluate((7, self.OLD), 100, self.NOW)
        finding, killed = self.evaluate(
            (8, self.OLD), 100, self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET)
        self.assertIn("deploy-once pid 8", finding)
        self.assertFalse(killed)
        self.assertEqual(self.kills, [])


if __name__ == "__main__":
    unittest.main()


class StaleTempTest(unittest.TestCase):
    def test_sweep_removes_only_aged_leak_prefixes_and_never_follows_links(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = pathlib.Path(tmp)
            (pathlib.Path(outside) / "precious").write_text("keep")
            old = now - 25 * 3600
            for name, age, body in (("xcrun_db-old", old, "x" * 1000), ("xcrun_db-fresh", now - 60, "y"),
                                    ("agentos-old-fixture", old, "z" * 500), ("agentos-fresh", now - 3600, "q"),
                                    ("keep-me-old", old, "k")):
                directory = root / name
                directory.mkdir()
                (directory / "f").write_text(body)
                os.utime(directory / "f", (age, age))
                os.utime(directory, (age, age))
            link = root / "agentos-link"
            link.symlink_to(outside)
            os.utime(link, (old, old), follow_symlinks=False)
            observed = wd.observe_stale_temp(now, roots=[str(root)], inspector=lambda: set())
            self.assertEqual([os.path.basename(p) for p in observed],
                             ["agentos-link", "agentos-old-fixture", "xcrun_db-old"])
            actions = root / "actions.log"
            count, freed = wd.sweep_stale_temp(observed, str(actions), now,
                analytics_roots=[], temp_roots=[str(root)], inspector=lambda: set())
            self.assertEqual(count, 3)
            # The two swept trees hold exactly 1500 bytes; the symlink adds
            # its own platform-defined size and never the target's contents.
            self.assertGreaterEqual(freed, 1500)
            self.assertLess(freed, 1500 + 4096)
            self.assertTrue((pathlib.Path(outside) / "precious").exists())
            self.assertEqual(sorted(os.listdir(root)),
                             ["actions.log", "agentos-fresh", "keep-me-old", "xcrun_db-fresh"])
            self.assertIn("stale_temp swept=3", actions.read_text())
        self.assertIsNone(wd.evaluate_stale_temp(3, 1500))
        self.assertIn("stale temp leak", wd.evaluate_stale_temp(40, 6 * 1024 ** 3))

    def test_missing_root_is_ignored(self):
        self.assertEqual(wd.observe_stale_temp(0, roots=["/nonexistent/agentos-root"], inspector=lambda: set()), [])


class StaleLeftoverTest(unittest.TestCase):
    NOW = 1_800_000_000
    OLD = NOW - wd.STALE_LEFTOVER_SECONDS - 60

    def setUp(self):
        def directory(**kwargs):
            return pathlib.Path(os.path.realpath(
                self.enterContext(tempfile.TemporaryDirectory(**kwargs))))
        self.state = directory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.temp, self.proc, self.outside = directory(), directory(), directory()
        self.analytics = self.state / "analytics"
        self.analytics.mkdir()
        self.actions = self.state / "infra-watchdog-actions.log"

    def make(self, path, *, age=None, tree=False):
        """A file, or a folder holding sub/f; mtime is age seconds ago, or old."""
        if tree:
            (path / "sub").mkdir(parents=True)
            (path / "sub" / "f").write_text("x" * 100)
        else:
            path.write_text("x" * 100)
        stamp = self.OLD if age is None else self.NOW - age
        if tree:
            for child in (path / "sub" / "f", path / "sub"):
                os.utime(child, (stamp, stamp))
        os.utime(path, (stamp, stamp))
        return path

    def process(self, pid, *, cwd="/", fds=()):
        """A fake /proc/<pid> whose cwd and fd entries are symlinks."""
        (self.proc / str(pid) / "fd").mkdir(parents=True)
        (self.proc / str(pid) / "cwd").symlink_to(cwd)
        for number, target in enumerate(fds):
            (self.proc / str(pid) / "fd" / str(number)).symlink_to(target)

    def observe(self, proc_root=None):
        return wd.observe_stale_leftovers(
            str(self.state), self.NOW, temp_root=str(self.temp),
            inspector=lambda: wd.held_paths(str(self.proc if proc_root is None else proc_root)))

    def sweep(self, entries):
        return wd.sweep_stale_temp(entries, str(self.actions), self.NOW,
            analytics_roots=[str(self.analytics)], temp_roots=[str(self.temp)],
            inspector=lambda: wd.held_paths(str(self.proc)))

    def stale_set(self):
        return [self.make(self.analytics / ".graphmart.sqlite3.ab12cd.tmp"),
                self.make(self.analytics / ".graphmart.sqlite3.ab12cd.tmp-journal"),
                self.make(self.temp / "ag-mac-source-1f2e", tree=True),
                self.make(self.temp / "agentos-prospective-9a8b", tree=True)]

    def test_sweep_deletes_unheld_day_old_graphmart_and_mac_gate_leftovers(self):
        stale = self.stale_set()
        self.process(100, cwd=str(self.outside), fds=[str(self.make(self.outside / "log"))])
        observed = self.observe()
        self.assertEqual(observed, sorted(str(path) for path in stale))
        count, freed = self.sweep(observed)
        self.assertEqual((count, freed), (4, 400))
        self.assertFalse(any(path.exists() for path in stale))
        self.assertIn("stale_temp swept=4", self.actions.read_text())

    def test_killed_graphmart_builds_are_swept_after_three_quiet_hours(self):
        quiet = wd.GRAPHMART_LEFTOVER_SECONDS + 60
        dead = [self.make(self.analytics / ".graphmart.sqlite3.dead01.tmp", age=quiet),
                self.make(self.analytics / ".graphmart.sqlite3.dead01.tmp-journal", age=quiet)]
        live = self.make(self.analytics / ".graphmart.sqlite3.live02.tmp", age=quiet)
        recent = self.make(self.analytics / ".graphmart.sqlite3.recent.tmp", age=3600)
        staging = self.make(self.analytics / ".staging-report", age=quiet)
        mac = self.make(self.temp / "ag-mac-source-quiet", age=quiet, tree=True)
        self.process(200, cwd=str(self.outside), fds=[str(live)])
        observed = self.observe()
        self.assertEqual(observed, sorted(str(path) for path in dead))
        self.assertEqual(self.sweep(observed), (2, 200))
        self.assertFalse(any(path.exists() for path in dead))
        self.assertTrue(all(path.exists() for path in (live, recent, staging, mac)))

    def test_sweep_keeps_fresh_held_symlinked_and_unrelated_paths(self):
        kept = [self.make(self.analytics / ".graphmart.sqlite3.fresh.tmp", age=60),
                self.make(self.temp / "ag-mac-source-fresh", age=3600, tree=True),
                # A group is as young as its newest member.
                self.make(self.analytics / ".graphmart.sqlite3.live.tmp"),
                self.make(self.analytics / ".graphmart.sqlite3.live.tmp-wal", age=60),
                self.make(self.analytics / ".graphmart.sqlite3.held.tmp"),
                self.make(self.analytics / ".graphmart.sqlite3.held.tmp-journal"),
                self.make(self.temp / "ag-mac-source-cwd", tree=True),
                self.make(self.temp / "agentos-prospective-open", tree=True),
                self.make(self.analytics / "graphmart.sqlite3"),
                self.make(self.temp / "durable-data", tree=True),
                self.make(self.state / ".graphmart.sqlite3.root.tmp"),
                self.make(self.temp / ".graphmart.sqlite3.temp.tmp")]
        self.process(100, cwd=str(self.temp / "ag-mac-source-cwd"),
                     fds=[str(self.analytics / ".graphmart.sqlite3.held.tmp-journal")])
        self.process(200, fds=[str(self.temp / "agentos-prospective-open" / "sub" / "f")])
        precious = self.make(self.outside / "precious")
        link = self.temp / "ag-mac-source-link"
        link.symlink_to(self.outside)
        os.utime(link, (self.OLD, self.OLD), follow_symlinks=False)
        observed = self.observe()
        self.assertEqual(observed, [str(link)])
        self.assertEqual(self.sweep(observed)[0], 1)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(all(path.exists() for path in kept + [precious]))
        self.assertTrue((self.temp / "agentos-prospective-open" / "sub" / "f").exists())

    def test_nothing_is_removed_when_processes_cannot_be_inspected(self):
        stale = self.stale_set()
        self.assertEqual(self.observe(proc_root=self.proc / "missing"), [])
        self.assertIsNone(wd.held_paths(str(self.proc / "missing")))
        with mock.patch.object(wd.os, "listdir", side_effect=PermissionError("proc denied")):
            self.assertIsNone(wd.held_paths(str(self.proc)))
        self.assertTrue(all(path.exists() for path in stale))

    def test_unreadable_or_disappearing_process_does_not_block_eligible_entries(self):
        self.process(100)
        self.process(200)
        real_listdir = os.listdir
        for error in (PermissionError, ProcessLookupError, FileNotFoundError):
            with self.subTest(error=error):
                stale = self.stale_set()
                def listdir(path):
                    if str(path) == str(self.proc / "200" / "fd"):
                        raise error("process unavailable")
                    return real_listdir(path)
                with mock.patch.object(wd.os, "listdir", side_effect=listdir):
                    self.assertEqual(wd.held_paths(str(self.proc)), {"/"})
                    observed = self.observe()
                    self.assertEqual(len(observed), 4)
                    self.assertEqual(self.sweep(observed), (4, 400))
                self.assertFalse(any(path.exists() for path in stale))

    def test_held_paths_skip_processes_that_exit_during_the_scan(self):
        self.process(100, cwd=str(self.temp), fds=[str(self.outside / "log")])
        (self.proc / "300").mkdir()
        (self.proc / "self").symlink_to(self.proc / "100")
        self.assertEqual(wd.held_paths(str(self.proc)),
                         {str(self.temp), str(self.outside / "log")})

    def test_all_reported_temporary_families_and_orphan_companions_are_reclaimed(self):
        names = ["xcrun_db-cache", "agentos-fixture", "aos-fixture", "ag-local-fixture",
                 "ag-fixture", "ag-mac-source-copy", "agentos-prospective-copy", ".staging-copy"]
        stale = [self.make(self.temp / name, tree=index % 2 == 0)
                 for index, name in enumerate(names)]
        stale += [self.make(self.analytics / name, tree=name.startswith(".staging-")) for name in
                  (".staging-export", ".graphmart.sqlite3.token.tmp", ".graphmart.sqlite3.token.tmp-wal",
                   ".graphmart.sqlite3.token.tmp-shm", ".graphmart.sqlite3.orphan.tmp-journal",
                   "graphmart.sqlite3.legacy.tmp")]
        observed = self.observe()
        self.assertEqual(observed, sorted(map(str, stale)))
        self.assertEqual(self.sweep(observed), (len(stale), len(stale) * 100))
        log = self.actions.read_text()
        for path in stale:
            self.assertIn("removed=" + json.dumps(str(path)), log)
            self.assertFalse(path.exists())
        self.assertIn(f"swept={len(stale)} bytes={len(stale) * 100}", log)

    def test_age_bound_applies_to_every_tree_member_and_sqlite_companion(self):
        tree = self.make(self.temp / "agentos-recent-child", tree=True)
        os.utime(tree / "sub" / "f", (self.NOW, self.NOW))
        base = self.make(self.analytics / ".graphmart.sqlite3.active.tmp")
        companion = self.make(self.analytics / (base.name + "-wal"), age=60)
        boundary = self.make(self.temp / "aos-boundary", age=24 * 3600)
        recent = self.make(self.temp / "xcrun_db-recent", age=24 * 3600 - 1)
        self.assertEqual(self.observe(), [str(boundary)])
        self.assertEqual(self.sweep(self.observe()), (1, 100))
        self.assertTrue(all(path.exists() for path in (tree, base, companion, recent)))

    def test_real_open_file_protects_its_tree_using_only_a_controlled_process(self):
        tree = self.make(self.temp / "agentos-open-real", tree=True)
        file = tree / "sub" / "f"
        with file.open() as stream:
            # A real descriptor, copied into a private process fixture. No host pid enumeration.
            self.process(400, fds=[str(file)])
            self.assertFalse(stream.closed)
            self.assertEqual(self.observe(), [])
            self.assertEqual(self.sweep(self.observe()), (0, 0))
            self.assertEqual(stream.read(), "x" * 100)
        self.assertTrue(tree.exists())

    def test_changed_targets_and_new_holders_are_skipped(self):
        target = self.make(self.temp / "agentos-replaced")
        observed = self.observe()
        target.rename(self.temp / "original")
        self.make(target)
        self.assertEqual(self.sweep(observed), (0, 0))
        self.assertTrue(target.exists())
        self.assertIn("changed target skipped", self.actions.read_text())
        observed = self.observe()
        self.process(500, fds=[str(target)])
        self.assertEqual(self.sweep(observed), (0, 0))
        self.assertTrue(target.exists())

    def test_failed_deletions_and_inspection_errors_are_reported_without_reclamation(self):
        target = self.make(self.temp / "agentos-denied")
        observed = self.observe()
        with mock.patch.object(wd.os, "unlink", side_effect=PermissionError("unlink denied")):
            self.assertEqual(self.sweep(observed), (0, 0))
        self.assertTrue(target.exists())
        self.assertIn("removal failed", self.actions.read_text())
        self.assertNotIn("removed=", self.actions.read_text())
        with mock.patch.object(wd.os, "listdir", side_effect=PermissionError("list denied")):
            self.assertEqual(wd.cleanup_stale_temp(analytics_roots=[str(self.analytics)],
                temp_roots=[str(self.temp)], now=self.NOW, inspector=lambda: set(),
                actions_log=str(self.actions)), (0, 0))
        self.assertIn("discovery failed", self.actions.read_text())
        self.process(100, fds=[str(target)])
        with mock.patch.object(wd.os, "readlink", side_effect=PermissionError("readlink denied")):
            self.assertIsNone(wd.held_paths(str(self.proc)))
            self.assertEqual(self.observe(), [])
        self.assertTrue(target.exists())

    def test_empty_roots_and_inspection_results_never_use_ambient_defaults(self):
        with mock.patch.object(wd.os, "listdir", side_effect=AssertionError("ambient root")):
            self.assertEqual(wd.observe_stale_temp(self.NOW, roots=[],
                inspector=lambda: self.fail("empty roots need no process scan")), [])
            self.assertEqual(wd.observe_stale_leftovers("", self.NOW, temp_root="",
                inspector=lambda: self.fail("empty roots need no process scan")), [])
            self.assertEqual(wd.cleanup_stale_temp(analytics_roots=[], temp_roots=[], now=self.NOW,
                inspector=lambda: self.fail("ambient inspector"), actions_log=str(self.actions)), (0, 0))
        target = self.make(self.temp / "agentos-empty-inspection")
        with mock.patch.object(wd, "held_paths", side_effect=AssertionError("ambient process list")):
            count, size = wd.cleanup_stale_temp(analytics_roots=[], temp_roots=[str(self.temp)],
                now=self.NOW, inspector=lambda: set(), actions_log=str(self.actions))
        self.assertEqual((count, size), (1, 100))
        self.assertFalse(target.exists())

    def test_nested_configured_roots_do_not_expand_discovery_or_delete_the_container(self):
        container = self.temp / "s"
        nested = container / "t"
        nested.mkdir(parents=True)
        stale = self.make(nested / "ag-mac-source-stale", tree=True)
        durable = self.make(nested / "durable-data")
        # Parent roots are also configured; traversal must not nominate their children by age alone.
        count, size = wd.cleanup_stale_temp(analytics_roots=[str(self.analytics)],
            temp_roots=[str(self.temp), str(nested)], now=self.NOW,
            inspector=lambda: set(), actions_log=str(self.actions))
        self.assertEqual((count, size), (1, 100))
        self.assertFalse(stale.exists())
        self.assertTrue(durable.exists())
        self.assertTrue(container.exists())
        configured = self.make(nested / "agentos-configured-root", tree=True)
        count, size = wd.cleanup_stale_temp(analytics_roots=[],
            temp_roots=[str(nested), str(configured)], now=self.NOW,
            inspector=lambda: set(), actions_log=str(self.actions))
        self.assertEqual((count, size), (0, 0))
        self.assertTrue(configured.exists())

    def test_full_module_with_nested_tmpdir_exits_successfully(self):
        if os.environ.get("AGENTOS_WATCHDOG_NESTED_CHILD") == "1":
            return  # The child runs every other case, without recursive children.
        nested = self.outside / "s" / "t"
        nested.mkdir(parents=True)
        environment = {**os.environ, "TMPDIR": str(nested), "AGENTOS_WATCHDOG_NESTED_CHILD": "1"}
        result = subprocess.run([sys.executable, "-m", "unittest", "tests.test_infra_watchdog"],
            cwd=_PATH.parent.parent, env=environment, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)



class ServeHungTest(unittest.TestCase):
    """An alive serve that stops answering HTTP is killed once, after
    SERVE_HUNG_MIN_AGE, with the evidence line written first; a 503 while
    starting is an answer and never a hang."""
    NOW = 2_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.actions_log = os.path.join(self.tmp.name, "actions.log")
        self.episode = os.path.join(self.tmp.name, "episode-serve_hung.json")
        self.kills = []

    def kill_fn(self, pid):
        # Records (pid, number of evidence lines already on disk): the line
        # must precede the kill.
        self.kills.append((pid, sum(1 for _ in open(self.actions_log))))
        return "terminated"

    def records(self):
        with open(self.actions_log) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def evaluate(self, probe, pid, now, armed=True):
        return wd.evaluate_serve_hung(
            self.tmp.name, probe, pid, now, self.kill_fn, self.actions_log,
            armed=armed, group_fn=lambda owner: owner)

    def test_answered_or_no_owner_is_quiet_and_clears_episode(self):
        self.evaluate("no_answer", 41, self.NOW)
        self.assertTrue(os.path.exists(self.episode))
        self.assertEqual(self.evaluate("answered", 41, self.NOW + 60), (None, False))
        self.assertFalse(os.path.exists(self.episode))
        self.evaluate("no_answer", 41, self.NOW + 120)
        self.assertEqual(self.evaluate("no_answer", None, self.NOW + 180), (None, False))
        self.assertFalse(os.path.exists(self.episode))
        self.assertEqual(self.kills, [])

    def test_first_detection_observes_and_a_new_pid_restarts_the_clock(self):
        finding, acted = self.evaluate("no_answer", 41, self.NOW)
        self.assertIn("serve pid 41", finding)
        self.assertIn("observing", finding)
        self.assertFalse(acted)
        finding, acted = self.evaluate(
            "no_answer", 42, self.NOW + wd.SERVE_HUNG_MIN_AGE + 5)
        self.assertIn("serve pid 42", finding)
        self.assertIn("observing", finding)
        self.assertFalse(acted)
        self.assertEqual(self.kills, [])

    def test_kill_waits_for_the_minimum_age(self):
        self.evaluate("no_answer", 41, self.NOW)
        finding, acted = self.evaluate(
            "no_answer", 41, self.NOW + wd.SERVE_HUNG_MIN_AGE - 1)
        self.assertIn("kill after", finding)
        self.assertFalse(acted)
        self.assertEqual(self.kills, [])

    def test_hung_past_minimum_age_kills_once_with_evidence_first(self):
        self.evaluate("no_answer", 41, self.NOW)
        kill_at = self.NOW + wd.SERVE_HUNG_MIN_AGE
        finding, acted = self.evaluate("no_answer", 41, kill_at)
        self.assertTrue(acted)
        self.assertIn("killed hung serve pid 41", finding)
        self.assertEqual(self.kills, [(41, 1)])
        record, = self.records()
        self.assertEqual(record["condition"], "serve_hung")
        self.assertEqual(record["hung_seconds"], wd.SERVE_HUNG_MIN_AGE)
        self.assertEqual(record["killed_at"], kill_at)
        self.assertEqual(record["evidence"]["first_seen"], self.NOW)
        self.assertFalse(os.path.exists(self.episode))
        # A fresh detection after the kill starts a new episode, not a kill.
        finding, acted = self.evaluate("no_answer", 41, kill_at + 1)
        self.assertIn("observing", finding)
        self.assertFalse(acted)

    def test_disarmed_door_logs_and_pages_without_killing(self):
        self.evaluate("no_answer", 41, self.NOW)
        finding, acted = self.evaluate(
            "no_answer", 41, self.NOW + wd.SERVE_HUNG_MIN_AGE, armed=False)
        self.assertTrue(acted)
        self.assertEqual(self.kills, [])
        self.assertIn("termination door is disabled", finding)
        record, = self.records()
        self.assertIs(record["armed"], False)
        self.assertIn("observed_at", record)
        self.assertNotIn("killed_at", record)
        self.assertTrue(os.path.exists(self.episode))

    def signal_mocks(self, group_of):
        """Fake the OS signal calls. The group dies on SIGTERM, so the grace
        loop's probe (signal 0) finds it gone and returns at once."""
        sent = []

        def killpg(group, sig):
            sent.append(("killpg", group, sig))
            if sig == 0:
                raise ProcessLookupError

        def kill(pid, sig):
            sent.append(("kill", pid, sig))
            raise ProcessLookupError

        patches = [mock.patch.object(wd.os, "getpgid", side_effect=group_of),
                   mock.patch.object(wd.os, "killpg", side_effect=killpg),
                   mock.patch.object(wd.os, "kill", side_effect=kill)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return sent

    def hung_with_real_helpers(self, armed):
        self.evaluate("no_answer", 41, self.NOW)
        return wd.evaluate_serve_hung(
            self.tmp.name, "no_answer", 41, self.NOW + wd.SERVE_HUNG_MIN_AGE,
            (lambda pid: wd._kill_serve_group(pid, lambda: True)) if armed
            else wd._report_only_kill,
            self.actions_log, armed=armed)

    def test_armed_kill_signals_the_serve_process_group(self):
        # 2026-10-09: a pid-only kill left the serve's worker child alive as
        # an orphan that kept a mission "verifying" and deferred deploys.
        sent = self.signal_mocks(lambda pid: pid)
        finding, acted = self.hung_with_real_helpers(armed=True)
        self.assertTrue(acted)
        self.assertIn("process group", finding)
        self.assertEqual(sent, [("killpg", 41, signal.SIGTERM),
                                ("killpg", 41, 0)])
        record, = self.records()
        self.assertEqual(record["signalled"], "process_group")
        self.assertEqual(record["pgid"], 41)

    def test_report_only_door_signals_nothing(self):
        sent = self.signal_mocks(lambda pid: pid)
        finding, acted = self.hung_with_real_helpers(armed=False)
        self.assertTrue(acted)
        self.assertIn("termination door is disabled", finding)
        self.assertEqual(sent, [])
        record, = self.records()
        self.assertNotIn("pgid", record)

    def test_group_shared_with_the_watchdog_or_launchd_is_refused(self):
        own = os.getpgrp()
        for group in (own, 1, 7):
            sent = self.signal_mocks(lambda pid, group=group: group)
            self.assertIsNone(wd._serve_group(41))
            self.assertEqual(wd._kill_serve_group(41, lambda: True), "refused")
            self.assertEqual(sent, [])
        sent = self.signal_mocks(lambda pid: own)
        finding, acted = self.hung_with_real_helpers(armed=True)
        self.assertTrue(acted)
        self.assertIn("not killed", finding)
        self.assertEqual(sent, [])
        record, = self.records()
        self.assertEqual(record["signalled"], "refused")
        self.assertEqual(record["outcome"], "refused")
        self.assertIsNone(record["pgid"])
        self.assertTrue(os.path.exists(self.episode))

    def test_port_owner_parses_lsof_output(self):
        with mock.patch.object(wd.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="36673\n")
            self.assertEqual(wd._port_owner(), 36673)
            run.return_value = mock.Mock(stdout="")
            self.assertIsNone(wd._port_owner())
            run.side_effect = OSError("no lsof")
            self.assertIsNone(wd._port_owner())


class KillAuthorityAndGraceTest(unittest.TestCase):
    """Both kill paths, on a fake clock: the owner's kill-authority flag is
    reread before SIGTERM and before SIGKILL, children that outlive the
    leader still get SIGKILL, and a kill that did not finish is recorded,
    keeps its episode, and is never reported as killed."""
    NOW = 2_000_000.0
    DEPLOY_PID, DEPLOY_GROUP = 7, 700

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.flag = os.path.join(self.root, "watchdog-kill-authority")
        with open(self.flag, "w") as fh:
            fh.write("enabled\n")
        self.actions_log = os.path.join(self.root, "actions.log")
        self.sent = []
        self.clock = [1000.0]
        self.on_sleep = None

    def fake_os(self, group_of, children_survive):
        """The leader is already gone (os.kill finds nothing). The group
        answers signal 0 until SIGKILL when children survive SIGTERM."""
        def killpg(group, sig):
            self.sent.append((group, sig))
            if sig == 0 and not children_survive:
                raise ProcessLookupError

        def kill(pid, sig):
            raise ProcessLookupError

        def sleep(seconds):
            self.clock[0] += seconds
            if self.on_sleep:
                self.on_sleep()

        for name, fake in (("getpgid", mock.Mock(side_effect=group_of)),
                           ("killpg", mock.Mock(side_effect=killpg)),
                           ("kill", mock.Mock(side_effect=kill))):
            patch = mock.patch.object(wd.os, name, fake)
            patch.start()
            self.addCleanup(patch.stop)
        for name, fake in (("time", lambda: self.clock[0]), ("sleep", sleep)):
            patch = mock.patch.object(wd.time, name, fake)
            patch.start()
            self.addCleanup(patch.stop)

    def records(self):
        with open(self.actions_log) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def revoke(self):
        """The owner deletes the kill-authority flag mid-grace."""
        if os.path.exists(self.flag):
            os.remove(self.flag)

    def serve(self, group_fn=lambda pid: pid):
        kill = wd._armed_kill(wd._kill_serve_group, self.root)
        args = (self.root, "no_answer", 41)
        wd.evaluate_serve_hung(*args, self.NOW, kill, self.actions_log,
                               group_fn=group_fn)
        return wd.evaluate_serve_hung(
            *args, self.NOW + wd.SERVE_HUNG_MIN_AGE, kill, self.actions_log,
            group_fn=group_fn)

    def deploy_once(self):
        kill = wd._armed_kill(wd._kill_process_group, self.root)
        hit = (self.DEPLOY_PID, wd.WEDGED_DEPLOY_ONCE_AGE + 60)
        wd.evaluate_wedged_deploy_once(self.root, hit, 100, self.NOW, kill,
                                       self.actions_log)
        return wd.evaluate_wedged_deploy_once(
            self.root, hit, 100, self.NOW + wd.WEDGED_DEPLOY_ONCE_KILL_QUIET,
            kill, self.actions_log)

    def paths(self):
        def own_group(pid):
            return pid if pid == 41 else self.DEPLOY_GROUP
        return (("serve_hung", 41, 41, self.serve,
                 "episode-serve_hung.json", own_group),
                ("wedged_deploy_once", self.DEPLOY_PID, self.DEPLOY_GROUP,
                 self.deploy_once, "episode-wedged_deploy_once.json",
                 own_group))

    def assert_not_killed(self, condition, pid, outcome, episode, result):
        finding, acted = result
        self.assertTrue(acted)
        self.assertIn(f"not killed: {outcome}", finding)
        self.assertNotIn("killed hung", finding)
        before, after = self.records()
        self.assertEqual(before["outcome"], "pending")
        self.assertEqual(after, {"condition": condition, "pid": pid,
                                 "outcome": outcome, "at": after["at"]})
        self.assertTrue(os.path.exists(os.path.join(self.root, episode)))

    def test_surviving_children_get_sigkill_after_the_leader_exits(self):
        for condition, pid, group, run, episode, group_of in self.paths():
            with self.subTest(condition):
                self.setUp()
                self.fake_os(group_of, children_survive=True)
                finding, acted = run()
                self.assertTrue(acted)
                self.assertIn("killed", finding)
                self.assertNotIn("not killed", finding)
                self.assertEqual(self.sent[0], (group, signal.SIGTERM))
                self.assertEqual(self.sent[-1], (group, signal.SIGKILL))
                self.assertEqual(self.sent[1:-1], [(group, 0)] * 30)
                self.assertGreaterEqual(self.clock[0], 1030.0)
                self.assertEqual(len(self.records()), 1)

    def test_authority_revoked_before_sigterm_sends_nothing(self):
        for condition, pid, group, run, episode, group_of in self.paths():
            with self.subTest(condition):
                self.setUp()
                self.fake_os(group_of, children_survive=True)
                os.remove(self.flag)
                result = run()
                self.assertEqual(self.sent, [])
                self.assert_not_killed(condition, pid,
                                       "revoked_before_sigterm", episode,
                                       result)

    def test_authority_revoked_during_the_grace_sends_no_sigkill(self):
        for condition, pid, group, run, episode, group_of in self.paths():
            with self.subTest(condition):
                self.setUp()
                self.fake_os(group_of, children_survive=True)
                self.on_sleep = self.revoke
                result = run()
                self.assertEqual(self.sent[0], (group, signal.SIGTERM))
                self.assertNotIn((group, signal.SIGKILL), self.sent)
                self.assert_not_killed(condition, pid,
                                       "revoked_before_sigkill", episode,
                                       result)

    def test_group_refused_at_kill_time_is_not_reported_killed(self):
        # The evaluate-time lookup saw a group leader; by kill time the
        # pid's group is the watchdog's own, so nothing is signalled.
        self.fake_os(lambda pid: os.getpgrp(), children_survive=True)
        result = self.serve(group_fn=lambda pid: pid)
        self.assertEqual(self.sent, [])
        self.assert_not_killed("serve_hung", 41, "refused",
                               "episode-serve_hung.json", result)


class ObservationSnapshotReuseTest(unittest.TestCase):
    """A hosted workspace export is reused across ticks for up to thirty
    minutes; any other snapshot is taken and released with its tick."""

    def setUp(self):
        wd._release_observation_snapshot()
        self.addCleanup(wd._release_observation_snapshot)

    def _ticks(self, tmp, snapshot, times):
        from contextlib import ExitStack
        results = []
        with ExitStack() as stack:
            stack.enter_context(mock.patch("agentos.report_graph.current_graph_snapshot", snapshot))
            stack.enter_context(mock.patch("agentos.live_proof.check_state", return_value={}))
            for name, value in {"Pager": mock.Mock(deliveries={}), "_agent_token": None,
                                "_gate_running": False, "_origin_main_tip": None,
                                "_process_rows": [], "observe_deploy_lag": {}}.items():
                stack.enter_context(mock.patch.object(wd, name, return_value=value))
            stack.enter_context(mock.patch.object(wd, "_http_fetch", side_effect=OSError("offline")))
            stack.enter_context(mock.patch("builtins.print"))
            for now in times:
                results.append(wd.run_tick(tmp, now=now))
        return results

    def test_hosted_export_is_reused_until_it_ages_out(self):
        from contextlib import contextmanager
        taken, released = [], []
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "infra-watchdog"))
            hosted = os.path.join(tmp, "reports", "agentos-observation-abc")
            os.makedirs(hosted)
            path = os.path.join(hosted, "graph.sqlite3")
            sqlite3.connect(path).close()

            @contextmanager
            def snapshot(_root):
                taken.append(1)
                try:
                    yield path
                finally:
                    released.append(1)

            self._ticks(tmp, snapshot, [5000, 5000 + 60, 5000 + wd.GRAPH_SNAPSHOT_MAX_AGE_SECONDS - 1])
            self.assertEqual((len(taken), len(released)), (1, 0))
            self._ticks(tmp, snapshot, [5000 + wd.GRAPH_SNAPSHOT_MAX_AGE_SECONDS + 1])
            self.assertEqual((len(taken), len(released)), (2, 1))
            wd._release_observation_snapshot()
            self.assertEqual(len(released), 2)

    def test_other_snapshots_are_taken_and_released_every_tick(self):
        from contextlib import contextmanager
        taken, released = [], []
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "infra-watchdog"))
            path = os.path.join(tmp, "snapshot.sqlite3")
            sqlite3.connect(path).close()

            @contextmanager
            def snapshot(_root):
                taken.append(1)
                try:
                    yield path
                finally:
                    released.append(1)

            self._ticks(tmp, snapshot, [5000, 5060])
            self.assertEqual((len(taken), len(released)), (2, 2))


class ExpectedRestartTest(unittest.TestCase):
    """A self-release restart is not an outage to page about."""

    def test_pending_marker_or_recent_activation_is_expected(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(wd.expected_core_restart(root, {}, 1000.0))
            self.assertIsNone(wd.expected_core_restart(root, {"fly_core": {"proved_at": 1000.0 - wd.EXPECTED_RESTART_SECONDS - 1}}, 1000.0))
            self.assertIn("activated", wd.expected_core_restart(root, {"fly_core": {"proved_at": 940.0}}, 1000.0))
            self.assertIsNone(wd.expected_core_restart(root, {"fly_core": {"proved_at": "soon"}}, 1000.0))
            pathlib.Path(root, "fly-core-pending-release.json").write_text("{}")
            self.assertIn("pending", wd.expected_core_restart(root, {}, 1000.0))

    def test_an_expected_restart_suppresses_only_the_readiness_page(self):
        self.assertIsNone(wd.readiness_finding_unless_expected("serve not ready: HTTP Error 503", "core release pending"))
        self.assertEqual(wd.readiness_finding_unless_expected("serve not ready: HTTP Error 503", None),
                         "serve not ready: HTTP Error 503")
        self.assertIsNone(wd.readiness_finding_unless_expected(None, "core release pending"))
