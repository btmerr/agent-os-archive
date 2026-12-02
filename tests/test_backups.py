import json
import os
import pathlib
import stat
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path
from unittest.mock import patch

import agentos.backup as backup_mod
import agentos.server as server_mod
from agentos.backup import (
    BACKUP_RETAIN,
    BackupScheduler,
    scheduled_backup_interval,
    start_backup_scheduler,
    resolve_mirror,
)
from agentos.backup import MirrorResolution, create_backup
from agentos.storage.backup_diagnostics import report as backup_report
from agentos.storage.blobs import BlobStore
from tests.factories import NativeGraphCase
from tests.native_case import postgres_binaries
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class MirrorResolutionTest(unittest.TestCase):
    def test_explicit_env_wins(self):
        resolution = resolve_mirror(
            env={"AGENTOS_BACKUP_MIRROR": "/tmp/explicit-mirror"},
            home=Path("/no/such/home"),
        )
        self.assertEqual(resolution.source, "environment")
        self.assertEqual(resolution.path, Path("/tmp/explicit-mirror"))
        self.assertIsNone(resolution.warning)

    def test_default_icloud_used_when_parent_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            icloud = home / "Library/Mobile Documents/com~apple~CloudDocs"
            icloud.mkdir(parents=True)
            resolution = resolve_mirror(env={}, home=home)
            self.assertEqual(resolution.source, "default")
            self.assertEqual(resolution.path, icloud / "agentos-backups")
            self.assertIsNone(resolution.warning)

    def test_unavailable_default_warns_and_resolves_no_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolution = resolve_mirror(env={}, home=Path(tmp))
            self.assertEqual(resolution.source, "unavailable")
            self.assertIsNone(resolution.path)
            self.assertIn("AGENTOS_BACKUP_MIRROR", resolution.warning)

    def test_blank_env_value_counts_as_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolution = resolve_mirror(
                env={"AGENTOS_BACKUP_MIRROR": "  "}, home=Path(tmp))
            self.assertEqual(resolution.source, "unavailable")
            self.assertIsNone(resolution.path)


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Pin an explicit temp mirror so rotation never touches the real
        # iCloud default on machines where it is available.
        self.mirror = self.root / "mirror"
        self.enterContext(patch.dict(
            os.environ, {"AGENTOS_BACKUP_MIRROR": self.mirror.as_posix()}))

    def test_scheduler_retries_after_failure(self):
        attempted = threading.Event()
        succeeded = threading.Event()
        calls = 0

        def flaky(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                attempted.set()
                raise OSError("simulated")
            succeeded.set()
            return self.root / "backups" / "postgres-1"

        with patch("agentos.backup.create_backup", side_effect=flaky):
            scheduler = BackupScheduler(object(), self.root, interval=0.01)
            scheduler.start()
            self.assertTrue(attempted.wait(1))
            self.assertTrue(succeeded.wait(1))
            scheduler.stop()
            scheduler.join(1)
        self.assertGreaterEqual(calls, 2)

    def test_doctor_clearly_reports_no_backup(self):
        report = backup_report(self.root, resolve_mirror())
        self.assertEqual(report["backend"], "postgresql")
        self.assertEqual(report["completed_count"], 0)
        self.assertIsNone(report["newest_path"])
        self.assertIsNone(report["newest_set"])
        self.assertIn("no complete verified local PostgreSQL recovery set",
                      report["warnings"])


class NativeBackupModesTest(NativeGraphCase):
    """A native recovery set on disk is readable by its owner only."""

    def test_recovery_set_files_are_0600_and_directories_0700(self):
        def private(path, text):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
            return path

        state = self.root / "state"
        state.mkdir(mode=0o700)
        private(state / "policy.json", "{}")
        private(state / "runs" / "run-1" / "stdout.log", "fixture output")
        blobs = BlobStore(self.root / "blobs")
        blobs.put(b"fixture body")
        self.graph.runtime_config = {
            "backup_dsn_file": str(private(self.root / "backup.dsn", self.dsn)),
            "dsn_file": str(private(self.root / "runtime.dsn", self.runtime_dsn)),
            "postgres_bin": str(postgres_binaries()), "blobs_dir": str(blobs.root)}
        # The mirror check refuses a path that resolves elsewhere; the
        # temporary directory sits under a symlinked /var on macOS.
        mirror = MirrorResolution(self.root.resolve() / "mirror", "environment")
        # A permissive umask must not widen what the backup writes.
        previous = os.umask(0o022)
        try:
            backup = create_backup(self.graph, state, mirror=mirror)
        finally:
            os.umask(previous)
        for top in (backup, mirror.path / backup.name):
            members = [top, *top.rglob("*")]
            self.assertTrue(any(path.is_file() for path in members))
            for path in members:
                expected = 0o700 if path.is_dir() else 0o600
                self.assertEqual(
                    stat.S_IMODE(path.lstat().st_mode), expected, path)
        self.assertEqual(stat.S_IMODE((state / "backups").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(mirror.path.stat().st_mode), 0o700)


class ServerCompatibilityTest(unittest.TestCase):
    """The move to agentos.backup preserves the server-facing names."""

    def test_server_reexports_backup_surface(self):
        self.assertIs(server_mod.create_backup, backup_mod.create_backup)
        self.assertIs(server_mod.completed_backups, backup_mod.completed_backups)
        self.assertIs(server_mod.BackupScheduler, backup_mod.BackupScheduler)
        self.assertEqual(server_mod.BACKUP_RETAIN, BACKUP_RETAIN)
        self.assertEqual(server_mod.BACKUP_INTERVAL_SECONDS,
                         backup_mod.BACKUP_INTERVAL_SECONDS)


class ScheduledIntervalTest(unittest.TestCase):
    def test_automatic_backups_are_off_unless_a_positive_interval_is_set(self):
        self.assertIsNone(scheduled_backup_interval({}))
        for raw in ("", "0", "-5", "abc", " "):
            self.assertIsNone(scheduled_backup_interval({"AGENTOS_BACKUP_INTERVAL_SECONDS": raw}), raw)
        self.assertEqual(scheduled_backup_interval({"AGENTOS_BACKUP_INTERVAL_SECONDS": "3600"}), 3600.0)
        self.assertEqual(scheduled_backup_interval({"AGENTOS_BACKUP_INTERVAL_SECONDS": " 90.5 "}), 90.5)

    def test_environment_decides_the_default(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop("AGENTOS_BACKUP_INTERVAL_SECONDS", None)
            self.assertIsNone(scheduled_backup_interval())
        with mock.patch.dict("os.environ", {"AGENTOS_BACKUP_INTERVAL_SECONDS": "60"}):
            self.assertEqual(scheduled_backup_interval(), 60.0)


class StartBackupSchedulerTest(unittest.TestCase):
    def test_disabled_returns_an_unstarted_scheduler_and_enabled_starts_one(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop("AGENTOS_BACKUP_INTERVAL_SECONDS", None)
            scheduler = start_backup_scheduler(mock.Mock(), pathlib.Path("state"))
        self.assertFalse(scheduler.is_alive())
        self.assertIsNone(scheduler.ident)
        scheduler.stop()  # a no-op on an unstarted scheduler; serve calls it unconditionally
        with mock.patch.dict("os.environ", {"AGENTOS_BACKUP_INTERVAL_SECONDS": "3600"}), \
                mock.patch("agentos.backup.BackupScheduler") as cls:
            started = start_backup_scheduler(mock.Mock(), pathlib.Path("state"))
        self.assertEqual(cls.call_args.kwargs["interval"], 3600.0)
        started.start.assert_called_once()
