"""Weekly analytics refresh and advisory doctor freshness proofs."""

from __future__ import annotations

import calendar
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import cli
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


ROOT = Path(__file__).parents[1]
NOW = 1_788_000_000.0


def _load_installer():
    path = ROOT / "tools" / "install-analytics-refresh.py"
    spec = importlib.util.spec_from_file_location(
        "test_install_analytics_refresh", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_artifacts(root: Path, generated_at: str) -> None:
    analytics = root / "analytics"
    analytics.mkdir(parents=True, exist_ok=True)
    (analytics / "phase-dwell-baselines.json").write_text(json.dumps({
        "generated_at": generated_at,
    }), encoding="utf-8")
    connection = sqlite3.connect(analytics / "failure-index.sqlite3")
    try:
        connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        connection.execute(
            "INSERT INTO meta VALUES('generated_at', ?)", (generated_at,))
        connection.commit()
    finally:
        connection.close()


class AnalyticsRefreshInstallerTest(unittest.TestCase):
    def test_install_restores_prior_registration_after_activation_failure(self):
        import io
        from unittest import mock
        installer = self.installer
        cases = [(stage, prior, "ok") for stage in
                 ("ok", "serialize", "replace", "bootstrap_exception", "bootstrap_return")
                 for prior in (False, True)]
        cases += [(stage, True, restore) for stage in ("replace", "bootstrap_exception")
                  for restore in ("exception", "return")]
        for stage, prior, restore in cases:
            with self.subTest(stage=stage, prior=prior, restore=restore), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp); path = installer.plist_path(home)
                path.parent.mkdir(parents=True)
                if prior:
                    path.write_bytes(b"exact previous plist")
                original = OSError("original activation error")
                seen = []
                def bootstrap(target):
                    seen.append(target.read_bytes())
                    restoring = stage == "replace" or len(seen) == 2
                    if restoring and restore == "exception":
                        raise OSError("restoration error")
                    if not restoring and stage == "bootstrap_exception":
                        raise original
                    failed = (restoring and restore == "return") or (not restoring and stage == "bootstrap_return")
                    return installer.subprocess.CompletedProcess([], int(failed), stderr="bootstrap rejected")
                with mock.patch.object(installer.Path, "home", return_value=home), \
                        mock.patch.object(installer, "_bootout") as bootout, \
                        mock.patch.object(installer, "_bootstrap", side_effect=bootstrap), \
                        mock.patch.object(installer.plistlib, "dump", wraps=installer.plistlib.dump,
                                          side_effect=original if stage == "serialize" else None), \
                        mock.patch.object(installer.os, "replace", wraps=installer.os.replace,
                                          side_effect=original if stage == "replace" else None), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as errors, \
                        mock.patch("sys.stdout", new_callable=io.StringIO):
                    if stage == "ok":
                        installer.install(ROOT, Path(sys.executable), home / "state")
                    else:
                        with self.assertRaises((OSError, SystemExit)) as caught:
                            installer.install(ROOT, Path(sys.executable), home / "state")
                        if stage != "bootstrap_return":
                            self.assertIs(caught.exception, original)
                        else:
                            self.assertIn("launchctl bootstrap failed: bootstrap rejected", str(caught.exception))
                    self.assertEqual("installer rollback failed:" in errors.getvalue(), restore != "ok")
                self.assertEqual(bootout.call_count, int(stage != "serialize"))
                expected = int(stage not in ("serialize", "replace")) + int(prior and stage not in ("ok", "serialize"))
                self.assertEqual(len(seen), expected)
                if prior and stage != "ok":
                    self.assertEqual(path.read_bytes(), b"exact previous plist")
                    if stage != "serialize":
                        self.assertEqual(seen[-1], b"exact previous plist")
                else:
                    self.assertEqual(path.exists(), stage == "ok")
                self.assertFalse(path.with_suffix(".plist.tmp").exists())

    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def test_failure_from_second_rebuild_is_returned(self) -> None:
        completed = [
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 7),
        ]
        with (
            mock.patch.object(
                self.installer.subprocess, "run", side_effect=completed) as run,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = self.installer.refresh_once(
                ROOT, Path(sys.executable), Path("/tmp/analytics-state"))

        self.assertEqual(result, 7)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0][-2:],
            ["phase-dwell", "rebuild"],
        )
        self.assertEqual(
            run.call_args_list[1].args[0][-2:], ["failures", "rebuild"])

    def test_launch_agent_is_weekly_and_backgrounded(self) -> None:
        state = Path("/tmp/analytics-state")
        agent = self.installer.launch_agent(
            ROOT, Path(sys.executable), state)

        self.assertEqual(agent["Label"], "com.brian.agentos.analytics-refresh")
        self.assertEqual(agent["StartInterval"], 604800)
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["ProcessType"], "Background")
        self.assertIn("--run", agent["ProgramArguments"])
        self.assertEqual(
            agent["StandardErrorPath"],
            str(state / "logs" / "analytics-refresh.error.log"),
        )


class AnalyticsRefreshNativeRunTest(NativeGraphCase):
    """The weekly refresh reads the PostgreSQL graph, never a SQLite copy."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.installer = _load_installer()

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.state = self.configure_native_state(self.root / "state")
        # Any SQLite report export would leave its cache here.
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_REPORT_ROOT": str(self.reports)}))
        run = self.graph.put_node(
            "Run", {"engine": "stub", "run_dir": str(self.state / "runs" / "run-bad")},
            {"creator": "agentos", "mission": "failed-fixture"})
        self.mission("failed-fixture")
        self.advance("failed-fixture", ("APPROVED", "approve"))
        self.advance("failed-fixture", ("RUNNING", "launch"), run_id=run.id)
        self.advance("failed-fixture", ("FAILED", "provider_failed"))

    def test_rebuild_inputs_come_from_the_native_graph(self) -> None:
        from agentos.failure_index import graph_event_rows
        from agentos.phase_analytics import graph_run_labels

        source = self.state / "graph.sqlite3"
        with mock.patch("agentos.storage.report_snapshot.export_snapshot",
                        side_effect=AssertionError("SQLite snapshot exported")):
            rows = graph_event_rows(source)
            labels = graph_run_labels(source)

        self.assertEqual(
            [(row["mission_id"], row["state"]) for row in rows],
            [("failed-fixture", "APPROVED"), ("failed-fixture", "RUNNING"),
             ("failed-fixture", "FAILED")])
        self.assertEqual(labels, {"run-bad": "bad"})
        self.assertFalse(source.exists())

    def test_run_rebuilds_both_artifacts_with_fresh_timestamps(self) -> None:
        state = self.state
        started = time.time() - 1

        result = self.installer.main([
            "--run", "--checkout", str(ROOT),
            "--python", sys.executable, "--state-root", str(state),
        ])

        self.assertEqual(result, 0)
        baseline = json.loads((
            state / "analytics" / "phase-dwell-baselines.json"
        ).read_text(encoding="utf-8"))
        connection = sqlite3.connect(
            state / "analytics" / "failure-index.sqlite3")
        try:
            indexed = connection.execute(
                "SELECT value FROM meta WHERE key='generated_at'"
            ).fetchone()[0]
            episodes = connection.execute(
                "SELECT mission_id FROM episodes").fetchall()
        finally:
            connection.close()
        for generated_at in (baseline["generated_at"], indexed):
            epoch = calendar.timegm(time.strptime(
                generated_at, "%Y-%m-%dT%H:%M:%SZ"))
            self.assertGreaterEqual(epoch, started)
        # The failure index holds the native mission's failure episode.
        self.assertEqual(episodes, [("failed-fixture",)])
        self.assertFalse((state / "graph.sqlite3").exists())
        self.assertFalse((state / "report-snapshots").exists())
        self.assertEqual(list(self.reports.iterdir()), [])


class AnalyticsDoctorFreshnessTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.graph.state_root = self.root
        # An empty mirror keeps the doctor off this host's real backups.
        mirror = self.root / "backup-mirror"
        mirror.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENTOS_BACKUP_MIRROR": str(mirror),
            "AGENTOS_STATE_ROOT": str(self.root)}))

    def _doctor(self) -> tuple[int, dict]:
        service = SimpleNamespace(
            graph=self.graph,
            engine_capabilities=lambda: {},
            engine_slots={},
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "build_service", return_value=service),
            mock.patch("agentos.doctor.state_root", return_value=self.root),
            mock.patch("agentos.doctor.time.time", return_value=NOW),
            mock.patch("sys.stdout", stdout),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            code = cli.main(["doctor"])
        return code, json.loads(stdout.getvalue())

    def test_doctor_reports_fresh_artifacts_without_warnings(self) -> None:
        generated_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 60))
        _write_artifacts(self.root, generated_at)

        code, report = self._doctor()

        freshness = report["analytics_freshness"]
        self.assertEqual(code, 0)
        self.assertEqual(freshness["warnings"], [])
        for artifact in freshness["artifacts"].values():
            self.assertEqual(artifact["status"], "fresh")
            self.assertEqual(artifact["generated_at"], generated_at)
            self.assertEqual(artifact["age_seconds"], 60.0)

    def test_doctor_reports_old_artifacts_as_advisory_stale(self) -> None:
        generated_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 15 * 86400))
        _write_artifacts(self.root, generated_at)

        code, report = self._doctor()

        freshness = report["analytics_freshness"]
        self.assertEqual(code, 0)
        self.assertEqual(
            {row["status"] for row in freshness["artifacts"].values()},
            {"stale"},
        )
        self.assertTrue(all(
            warning.startswith("advisory:")
            for warning in freshness["warnings"]))
        self.assertIn("stale", " ".join(freshness["warnings"]))

    def test_doctor_reports_missing_artifact_as_advisory(self) -> None:
        generated_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 60))
        _write_artifacts(self.root, generated_at)
        (self.root / "analytics" / "phase-dwell-baselines.json").unlink()

        code, report = self._doctor()

        freshness = report["analytics_freshness"]
        self.assertEqual(code, 0)
        self.assertEqual(
            freshness["artifacts"]["phase_dwell_baselines"]["status"],
            "missing",
        )
        self.assertEqual(
            freshness["artifacts"]["failure_index"]["status"], "fresh")
        warning_text = " ".join(freshness["warnings"])
        self.assertIn("advisory: phase-dwell baselines freshness is stale",
                      warning_text)
        self.assertIn("artifact is missing", warning_text)


if __name__ == "__main__":
    unittest.main()
