"""The monitor registry: every monitor inventoried, every reader live, every flag honest."""

import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from agentos import monitor_registry as registry
from tests.native_case import NativeCase
from agentos.monitor_registry import MONITORS, READERS, audit, monitor_ids, watchdog_finding_keys

ROOT = Path(__file__).resolve().parents[1]
WATCHDOG_SOURCE = (ROOT / "tools" / "infra_watchdog.py").read_text(encoding="utf-8")
BRAIN_JS = ROOT / "agentos" / "web" / "brain.js"
NOW = 1_800_000_000.0
WATCHDOG_KEYS = (
    "graph_observation", "serve_readiness", "front_door", "worker_heartbeat", "main_red_parked",
    "silent_park", "deploy_lag", "undeployed_selfheal", "wedged_deploy_once", "serve_hung",
    "wedged_gate", "orphan_tests", "orphaned_workers", "low_disk", "stale_temp", "stale_runs",
    "stale_worktrees", "stale_planning_snapshots", "legacy_backups", "flaky_modules", "empty_runway",
    "worker_loop_stalled", "stalled_build", "owner_wait", "driver_failure", "queued_planning", "failed_planning_job", "stranded_planning",
    "factory_report", "release_blocked")


def write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def fresh_state_root(root: Path, *, now: float = NOW, core: bool = True) -> None:
    """Every durable stamp the registry reads, written moments ago."""
    findings = {key: None for key in WATCHDOG_KEYS}
    write(root / "infra-watchdog" / "status.json", {
        "schema": "agentos.infra-watchdog-status.v1", "at": now - 20, "findings": findings,
        "context": {"gate_running": False, "origin_main_tip": "abc", "live_proof": {"checked": 2}}})
    write(root / "nightly-full-gate.json", {"day": "2027-01-15", "status": "passed", "commit": "f" * 40,
                                            "at": now - 3600, "started_at": now - 4000})
    write(root / "nightly-cost-guard.json", {"day": "2027-01-15", "status": "clean", "commit": "f" * 40,
                                             "at": now - 3000, "new": 0, "fixed": 0})
    write(root / "db-cost.json", {"checked_day": "2027-01-15", "checked_at": now - 7200,
                                  "last_result": {"status": "clear", "crossed": []}})
    write(root / "worker-heartbeat.json", {"schema": "agentos.worker-heartbeat.v1", "pid": 7, "at": now - 10,
                                           "canaries_ready": True, "verifying_reviewing": ["m1"]})
    write(root / "brain-heartbeat.json", {"schema": "agentos.brain-heartbeat.v1", "pid": 8, "at": now - 5,
                                          "roles": {"operator": {}}, "error": None})
    write(root / "continuous-deploy.json", {"schema": 1, "deployed_commit": "d" * 40, "proved_at": now - 900})
    write(root / "system-health-sweep.json", {"at": now - 15, "summary": {
        "deploy_gate_red": {"status": "clear"}, "worker_heartbeat_stale": {"status": "clear"}}})
    write(root / "fly-gate-reconciliation.json", {"pending": None, "history": [
        {"commit": "e" * 40, "written_at": now - 5000, "observed_at": now - 4900, "machine_ids": ["m"]}]})
    write(root / "fly-exec-minutes.json", {"schema": "agentos.fly-exec-minutes.v1", "intervals": [
        {"app": "agentos-exec-claude", "machine": "x", "start": now - 700, "end": now - 400}]})
    if core:
        for name, pid in (("deploy-ready.json", 1), ("watchdog-ready.json", 2)):
            write(root / "core" / name, {"pid": pid})
            os.utime(root / "core" / name, (now - 20, now - 20))  # the stamp is the mtime
        write(root / "core" / "log-signals.json", {"schema": "agentos.log-signals.v1", "at": now - 20,
                                                   "lines_seen": 4000, "signals": {}})


def rows_by_id(report: dict) -> dict:
    return {row["id"]: row for row in report["monitors"]}


class InventoryTest(unittest.TestCase):
    def test_every_watchdog_finding_is_registered(self):
        keys = watchdog_finding_keys(WATCHDOG_SOURCE) | {"graph_observation"}
        self.assertEqual(sorted(keys), sorted(WATCHDOG_KEYS))
        registered = set(monitor_ids())
        self.assertEqual(sorted(keys - registered), [])
        self.assertIn(registry.VERIFICATION_OVERRUN, registered)

    def test_every_named_monitor_is_registered_with_four_answers(self):
        ids = set(monitor_ids())
        for expected in ("nightly_full_gate", "db_cost_check", "readiness_relay", "engine_canaries",
                         "remote_pool_health", "integrity_walker", "scoreboard", "deploy_attestation",
                         "live_proof", "system_health_deploy_gate_red", "system_health_worker_heartbeat_stale",
                         "fly_gate_reconciliation", "fly_exec_minutes", "brain_heartbeat"):
            self.assertIn(expected, ids)
        self.assertEqual(len(ids), len(MONITORS), "duplicate monitor id")
        for monitor in MONITORS:
            self.assertTrue(monitor.observes and monitor.run_proof and monitor.authority_bound, monitor.id)
            self.assertIn(monitor.authority, registry.AUTHORITIES, monitor.id)
            self.assertIn(monitor.missing_reads_as, registry.MISSING, monitor.id)
            self.assertIn(monitor.reader, READERS, monitor.id)

    def test_watchdog_pager_conditions_match_the_finding_keys(self):
        paged = {monitor.id for monitor in MONITORS if monitor.group == "watchdog"
                 and monitor.authority in ("page", "act")}
        self.assertTrue(set(WATCHDOG_KEYS) - {"graph_observation"} <= paged)
        acting = {monitor.id for monitor in MONITORS if monitor.authority == "act"}
        self.assertEqual(acting, {"wedged_deploy_once", "serve_hung", "stale_temp", "stale_runs",
                                  "stale_worktrees", "stale_planning_snapshots", "legacy_backups",
                                  "worker_loop_stalled"})


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_every_reader_reads_the_fresh_fixture(self):
        fresh_state_root(self.root)
        report = audit(self.root, now=NOW)
        rows = rows_by_id(report)
        self.assertEqual(report["summary"]["count"], len(MONITORS))
        stamped = [row for row in rows.values() if row["applies"]
                   and row["reader"] not in ("engine_canaries", "remote_pool_health", "readiness_relay",
                                             "integrity_walker", "scoreboard")]
        for row in stamped:
            self.assertIsNotNone(row["last_run_at"], row["id"])
            self.assertTrue(row["result_present"], row["id"])
            self.assertFalse(row["flags"]["no_run_proof"], row["id"])
            self.assertNotEqual(row["tone"], "danger", row["id"])
        self.assertEqual(rows["front_door"]["result"], "ok")
        self.assertEqual(rows["graph_observation"]["tone"], "positive")
        self.assertEqual(rows["front_door"]["tone"], "attention")  # skipped reads green: labelled
        self.assertEqual(rows["serve_readiness"]["tone"], "attention")  # proxy, honestly labelled
        self.assertEqual(rows["live_proof"]["result"], '{"checked": 2}')
        self.assertIn("passed on ffffffffffff", rows["nightly_full_gate"]["result"])
        self.assertEqual(rows["db_cost_check"]["result"], "clear")
        self.assertIn("deployed dddddddddddd", rows["deploy_attestation"]["result"])
        self.assertIn("no hold", rows["fly_gate_reconciliation"]["result"])
        self.assertIn("5 Machine-minutes", rows["fly_exec_minutes"]["result"])
        self.assertEqual(rows["core_deploy_tick"]["result"], "pid 1")
        # No graph: the graph-backed monitors report a missing read, never green.
        for key in ("engine_canaries", "remote_pool_health"):
            self.assertFalse(rows[key]["result_present"], key)
            self.assertEqual(rows[key]["tone"], "danger", key)
        for key in ("integrity_walker", "scoreboard", "readiness_relay"):
            self.assertTrue(rows[key]["flags"]["no_run_proof"], key)
            self.assertEqual(rows[key]["tone"], "danger", key)

    def test_a_stopped_monitor_loses_its_run_proof_and_turns_red(self):
        fresh_state_root(self.root)
        write(self.root / "infra-watchdog" / "status.json", {
            "at": NOW - 2 * 3600, "findings": {key: None for key in WATCHDOG_KEYS}, "context": {}})
        (self.root / "nightly-full-gate.json").unlink()
        write(self.root / "db-cost.json", {"checked_day": "2027-01-14"})
        rows = rows_by_id(audit(self.root, now=NOW))
        for key in WATCHDOG_KEYS:
            self.assertTrue(rows[key]["stale"], key)
            self.assertTrue(rows[key]["flags"]["no_run_proof"], key)
            self.assertEqual(rows[key]["tone"], "danger", key)
        self.assertEqual(rows["live_proof"]["tone"], "danger")
        self.assertFalse(rows["live_proof"]["result_present"])
        self.assertTrue(rows["nightly_full_gate"]["flags"]["no_run_proof"])
        self.assertIn("never decided a day", rows["nightly_full_gate"]["result"])
        self.assertFalse(rows["db_cost_check"]["result_present"])
        self.assertIn("without a recorded result", rows["db_cost_check"]["result"])
        self.assertEqual(rows["db_cost_check"]["tone"], "danger")

    def test_a_watchdog_finding_and_an_absent_key_are_both_red(self):
        fresh_state_root(self.root)
        findings = {key: None for key in WATCHDOG_KEYS if key != "low_disk"}
        findings["worker_heartbeat"] = "worker heartbeat stale 442s (pid 992)"
        findings["verification_overrun.m1"] = "verification overran its 600s limit"
        write(self.root / "infra-watchdog" / "status.json", {"at": NOW - 30, "findings": findings, "context": {}})
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertEqual(rows["worker_heartbeat"]["tone"], "danger")
        self.assertIn("stale 442s", rows["worker_heartbeat"]["result"])
        self.assertFalse(rows["low_disk"]["result_present"])
        self.assertEqual(rows["low_disk"]["tone"], "danger")
        self.assertIn("m1", rows[registry.VERIFICATION_OVERRUN]["result"])
        self.assertEqual(rows[registry.VERIFICATION_OVERRUN]["tone"], "danger")

    def test_open_incidents_read_as_one_family_monitor(self):
        fresh_state_root(self.root)
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertEqual(rows[registry.INCIDENT]["result"], "ok")
        findings = {key: None for key in WATCHDOG_KEYS}
        findings["incident.0123abcd"] = "remedy_apply failed: QueryCanceled"
        findings["incident.ffff"] = None
        findings["incidental"] = "not of the family"
        write(self.root / "infra-watchdog" / "status.json", {"at": NOW - 30, "findings": findings, "context": {}})
        row = rows_by_id(audit(self.root, now=NOW))[registry.INCIDENT]
        self.assertEqual(row["result"], "incident.0123abcd: remedy_apply failed: QueryCanceled")
        self.assertEqual(row["tone"], "danger")
        self.assertEqual((row["group"], row["authority"]), ("watchdog", "page"))

    def test_missing_files_never_read_green_and_core_rows_are_not_applicable_off_core(self):
        rows = rows_by_id(audit(self.root, now=NOW))
        for key in ("worker_heartbeat_file", "deploy_attestation", "brain_heartbeat",
                    "system_health_deploy_gate_red", "fly_exec_minutes"):
            self.assertFalse(rows[key]["result_present"], key)
            self.assertEqual(rows[key]["tone"], "danger", key)
        for key in ("core_deploy_tick", "core_watchdog_tick", "readiness_relay", "log_signals"):
            self.assertFalse(rows[key]["applies"], key)
            self.assertEqual(rows[key]["tone"], "neutral", key)

    def test_static_flags_name_the_known_structural_gaps(self):
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertTrue(rows["scoreboard"]["flags"]["proxy_only"])
        self.assertTrue(rows["main_red_parked"]["flags"]["missing_invisible"])
        self.assertTrue(rows["silent_park"]["flags"]["missing_invisible"])
        self.assertFalse(rows["worker_heartbeat"]["flags"]["missing_invisible"])
        self.assertFalse(any(row["flags"]["unbounded_authority"] for row in rows.values()))

    def test_the_log_signal_monitor_reads_green_quiet_and_red_when_firing_stale_or_missing(self):
        (monitor,) = [row for row in MONITORS if row.id == "log_signals"]
        self.assertEqual((monitor.group, monitor.reader, monitor.authority, monitor.missing_reads_as),
                         ("core", "log_signals", "page", "failure"))
        self.assertIn("core/log-signals.json 'at'", monitor.run_proof)
        self.assertEqual(monitor.stale_after, 300)
        fresh_state_root(self.root)
        row = rows_by_id(audit(self.root, now=NOW))["log_signals"]
        self.assertEqual((row["result"], row["tone"], row["last_run_at"]), ("ok", "positive", NOW - 20))
        signal = {"id": "oom_kill-1", "class": "oom_kill", "count": 2, "last_fired_at": NOW - 60}
        write(self.root / "core" / "log-signals.json", {"schema": "agentos.log-signals.v1", "at": NOW - 5,
                                                        "signals": {"oom_kill": signal}})
        row = rows_by_id(audit(self.root, now=NOW))["log_signals"]
        self.assertEqual((row["result"], row["tone"]), ("oom_kill: 2 lines", "danger"))
        signal["last_fired_at"] = NOW - 3601
        write(self.root / "core" / "log-signals.json", {"schema": "agentos.log-signals.v1", "at": NOW - 5,
                                                        "signals": {"oom_kill": signal}})
        self.assertEqual(rows_by_id(audit(self.root, now=NOW))["log_signals"]["result"], "ok",
                         "a class quiet for an hour has ended")
        write(self.root / "core" / "log-signals.json", {"schema": "agentos.log-signals.v1", "at": NOW - 400})
        row = rows_by_id(audit(self.root, now=NOW))["log_signals"]
        self.assertTrue(row["flags"]["no_run_proof"])
        self.assertEqual(row["tone"], "danger")
        (self.root / "core" / "log-signals.json").unlink()
        row = rows_by_id(audit(self.root, now=NOW))["log_signals"]
        self.assertFalse(row["result_present"])
        self.assertIn("absent", row["result"])
        self.assertEqual(row["tone"], "danger")

    def test_a_reader_fault_is_a_missing_result(self):
        fresh_state_root(self.root)
        (self.root / "worker-heartbeat.json").write_text("{not json", encoding="utf-8")
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertFalse(rows["worker_heartbeat_file"]["result_present"])
        self.assertEqual(rows["worker_heartbeat_file"]["tone"], "danger")


class RouteTest(unittest.TestCase):
    def test_monitors_route_returns_the_audit(self):
        from agentos.server import _GET_ROUTES, _get_monitors
        self.assertTrue(any(route[1] == "/api/v1/monitors" for route in _GET_ROUTES))
        sent = []
        with tempfile.TemporaryDirectory() as tmp:
            fresh_state_root(Path(tmp))
            request = SimpleNamespace(_send_json=lambda payload, status=200: sent.append((status, payload)))
            _get_monitors(request, SimpleNamespace(state_root=tmp, graph=None), None, None)
        (status, payload), = sent
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema"], "agentos.monitor-audit.v1")
        self.assertEqual(len(payload["monitors"]), len(MONITORS))


class BrainPageTest(unittest.TestCase):
    def test_monitors_section_lists_every_row_and_never_greens_a_missing_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            fresh_state_root(Path(tmp))
            report = audit(Path(tmp), now=NOW)
        harness = r"""
const assert = require('node:assert/strict');
global.window = {};
require(process.argv[1]);
const report = JSON.parse(process.argv[2]);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const render = (monitors) => window.BrainDashboardUI.renderRole({
  role: 'operator', status: { roles: { operator: { enabled: true, dashboard: {} } } },
  thread: { roles: { operator: { entries: [] } } }, monitors, esc, attr: esc, renderTurn: () => '' });
const html = render(report);
assert.ok(html.includes('Monitors'));
for (const row of report.monitors) {
  assert.ok(html.includes(esc(row.title)), row.id);
  if (!row.result_present || row.flags.no_run_proof) {
    assert.notEqual(row.tone, 'positive', row.id);
  }
}
assert.ok(html.includes('brain-monitor-row brain-tone-danger'));
assert.ok(html.includes('brain-monitor-row brain-tone-positive'));
assert.ok(html.includes('no run proof'));
const missing = render(undefined);
assert.ok(missing.includes('Audit unavailable'));
assert.ok(missing.includes('brain-tone-danger'));
const failed = render({ error: 'HTTP 500' });
assert.ok(failed.includes('HTTP 500'));
assert.ok(window.BrainDashboardUI.renderRole({
  role: 'assistant', status: {}, thread: {}, esc, attr: esc, renderTurn: () => '' }).includes('Assistant'));
"""
        subprocess.run(["node", "-e", harness, str(BRAIN_JS), json.dumps(report)],
                       check=True, capture_output=True)

    def test_app_fetches_the_audit_beside_brain_status(self):
        app = (ROOT / "agentos" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('api("/api/v1/monitors").catch', app)
        self.assertIn("status, thread, monitors, esc, attr", app)


class CheapFixesTest(unittest.TestCase):
    """The run stamps this audit asked for."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_nightly_gate_state_is_dated_on_every_save(self):
        from agentos import nightly_gate
        before = time.time()
        nightly_gate._save_state(self.root / "nightly-full-gate.json", {"day": "2027-01-15", "status": "no_clone"})
        saved = json.loads((self.root / "nightly-full-gate.json").read_text())
        self.assertGreaterEqual(saved["at"], before)
        rows = rows_by_id(audit(self.root, now=time.time()))
        self.assertFalse(rows["nightly_full_gate"]["flags"]["no_run_proof"])

    def test_db_cost_state_keeps_the_last_result(self):
        from agentos.storage import db_cost
        path = self.root / db_cost.STATE_FILENAME
        db_cost._save_state(path, {"checked_day": "2027-01-15", "checked_at": NOW},
                            {"status": "unavailable", "reason": "pg_stat_statements is not installed"})
        saved = json.loads(path.read_text())
        self.assertEqual(saved["last_result"], {"status": "unavailable",
                                                "reason": "pg_stat_statements is not installed"})
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertTrue(rows["db_cost_check"]["result_present"])
        self.assertEqual(rows["db_cost_check"]["result"], "unavailable: pg_stat_statements is not installed")

    def test_watchdog_keeps_the_live_proof_result_in_its_status_context(self):
        self.assertRegex(WATCHDOG_SOURCE, r'"live_proof": live_proof,')
        self.assertRegex(WATCHDOG_SOURCE, r'live_proof = \{"error": type\(exc\).__name__\}')


class GraphReadersTest(NativeCase):
    """The graph-backed readers over a disposable PostgreSQL project."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_graph_backed_readers_use_a_real_graph(self):
        graph = self.graph
        graph.put_node("Event", {"kind": "engine.canary", "engine": "codex", "passed": True,
                                 "observed_at": NOW - 60, "latency_ms": 12}, {"creator": "test"})
        rows = rows_by_id(audit(self.root, graph=graph, now=NOW))
        canaries = rows["engine_canaries"]
        self.assertTrue(canaries["result_present"], canaries["result"])
        self.assertIn("codex", canaries["result"])
        self.assertFalse(canaries["flags"]["no_run_proof"])
        pools = rows["remote_pool_health"]
        self.assertFalse(pools["result_present"])
        self.assertIn("placement", pools["result"])
        self.assertEqual(pools["tone"], "danger")

    def test_remote_pool_health_reads_the_native_journal(self):
        from agentos.storage import remote_health
        remote_health.activate(self.graph, "registry-1")
        remote_health.observe(self.graph, "jamburgr", "codex", "registry-1",
                              reason="probe failed", limit=1, force=True)
        remote_health.observe(self.graph, "jamburgr", "claude", "registry-1",
                              reason="probe failed", limit=3)
        pools = rows_by_id(audit(self.root, graph=self.graph, now=NOW))["remote_pool_health"]
        self.assertTrue(pools["result_present"], pools["result"])
        self.assertEqual(pools["result"], "1 of 2 host/engine pools parked")
        self.assertIsInstance(pools["last_run_at"], float)
        # A new registry identity resets what counts.
        remote_health.activate(self.graph, "registry-2")
        pools = rows_by_id(audit(self.root, graph=self.graph, now=NOW))["remote_pool_health"]
        self.assertFalse(pools["result_present"])
        self.assertIn("no placement was ever observed", pools["result"])


class SystemHealthSweepTest(NativeCase):
    """The system health sweep over a disposable PostgreSQL project leaves its run stamp."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_system_health_sweep_leaves_a_stamp(self):
        from agentos.system_health import SWEEP_STAMP, SystemHealthPager
        pager = SystemHealthPager(SimpleNamespace(state_root=self.root, graph=self.graph), started_at=NOW - 600)
        summary = pager.sweep(NOW)
        stamp = json.loads((self.root / SWEEP_STAMP).read_text())
        self.assertEqual(stamp["at"], NOW)
        self.assertEqual(sorted(stamp["summary"]), sorted(summary))
        rows = rows_by_id(audit(self.root, now=NOW))
        self.assertFalse(rows["system_health_deploy_gate_red"]["flags"]["no_run_proof"])


if __name__ == "__main__":
    unittest.main()
