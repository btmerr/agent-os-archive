from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from agentos.backup import MirrorResolution
from agentos.cli import main
from agentos.doctor import diagnose
from agentos.paths import (
    audit_state_permissions,
    enforce_service_umask,
    ensure_state_root,
)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def reopen_for_removal(base: Path) -> None:
    """Make a deliberately locked-down tree removable again.

    These tests create 0700/0711 directories under a TemporaryDirectory whose
    cleanup walks with dir_fd. A directory the test tightened, or a file
    appearing between the walk and the rmdir, made that
    cleanup raise "Directory not empty" under the deploy gate's parallel
    shards while passing when the module ran alone. Restoring owner rwx
    first removes the ambiguity rather than hiding it with ignore_errors.
    """
    for root, directories, _ in os.walk(base, topdown=True, followlinks=False):
        for name in [root, *(os.path.join(root, d) for d in directories)]:
            try:
                os.chmod(name, 0o700)
            except OSError:
                pass


class StateCreationTest(unittest.TestCase):
    def setUp(self):
        self.old_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.old_umask)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        # LIFO: runs before tmp.cleanup.
        self.addCleanup(reopen_for_removal, self.base)

    def test_fresh_state_root_is_owner_only(self):
        root = self.base / "traversable" / "state"
        (self.base / "traversable").mkdir()
        (self.base / "traversable").chmod(0o711)
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(root)}):
            self.assertEqual(ensure_state_root(), root)
        self.assertEqual(mode(root), 0o700)
        secret = root / "policy.json"
        secret.write_text("{}", encoding="utf-8")
        self.assertEqual(mode(secret), 0o600)

    def test_executor_and_oracle_outputs_inherit_restrictions(self):
        root = ensure_state_root(self.base / "state")
        for relative in (
            "runs/run-1/stdout.log",
            "oracle/conversation-1/stream.jsonl",
        ):
            path = root / relative
            path.parent.mkdir(parents=True)
            path.write_text("sensitive", encoding="utf-8")
            self.assertEqual(mode(path.parent), 0o700)
            self.assertEqual(mode(path), 0o600)

    def test_entry_point_reasserts_umask(self):
        previous = os.umask(0o022)
        try:
            enforce_service_umask()
            created = self.base / "secret"
            created.write_text("x", encoding="utf-8")
            self.assertEqual(mode(created), 0o600)
        finally:
            os.umask(previous)


class StatePermissionMigrationTest(unittest.TestCase):
    def setUp(self):
        self.old_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.old_umask)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # LIFO: runs before tmp.cleanup.
        self.addCleanup(reopen_for_removal, Path(self.tmp.name))
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()

    def make_permissive_tree(self) -> tuple[Path, Path]:
        directory = self.root / "runs" / "run-1"
        directory.mkdir(parents=True)
        secret = directory / "stdout.log"
        secret.write_text("secret", encoding="utf-8")
        self.root.chmod(0o755)
        (self.root / "runs").chmod(0o755)
        directory.chmod(0o775)
        secret.chmod(0o644)
        return directory, secret

    def test_audit_repair_is_accurate_and_idempotent(self):
        directory, secret = self.make_permissive_tree()
        audit = audit_state_permissions(self.root)
        self.assertFalse(audit["ok"])
        self.assertEqual(
            {row["path"] for row in audit["findings"]},
            {".", "runs", "runs/run-1", "runs/run-1/stdout.log"},
        )

        repaired = audit_state_permissions(self.root, repair=True)
        self.assertTrue(repaired["ok"])
        self.assertEqual(len(repaired["changed"]), 4)
        self.assertEqual(repaired["findings"], [])
        self.assertEqual(mode(self.root), 0o700)
        self.assertEqual(mode(directory), 0o700)
        self.assertEqual(mode(secret), 0o600)

        repeated = audit_state_permissions(self.root, repair=True)
        self.assertTrue(repeated["ok"])
        self.assertEqual(repeated["changed"], [])
        self.assertEqual(repeated["observed"], [])

    def test_symlink_attack_is_refused_without_touching_target(self):
        outside = Path(self.tmp.name) / "outside-secret"
        outside.write_text("outside", encoding="utf-8")
        outside.chmod(0o644)
        (self.root / "escape").symlink_to(outside)

        report = audit_state_permissions(self.root, repair=True)

        # The security property: the link is never followed, so the target's
        # mode and contents are untouched, and the link is reported.
        self.assertEqual(
            [(row["path"], row["kind"])
             for row in report["skipped_symlinks"]],
            [("escape", "symlink")],
        )
        self.assertEqual(mode(outside), 0o644)
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside")
        # A symlink is not itself a permission defect, and `ok` reports
        # permission compliance. Every checkout in the state root carries a
        # legitimate CLAUDE.md -> AGENTS.md link — 213 of them on the real
        # root — so failing `ok` on their presence made the doctor finding
        # permanently red with zero actionable findings. Hard refusals
        # (unstatable, unopenable, unsupported types) still fail it.
        self.assertTrue(report["ok"])
        self.assertEqual(report["refused"], [])
        self.assertEqual(report["findings"], [])

    def test_shallow_doctor_is_bounded_but_still_reports(self):
        """A full audit stats every object under the state root — 128,535 of
        them and 6.8s inside one synchronous request on the real machine, and
        it grows with every worktree. The shallow projection the cockpit and
        phone poll must stay constant-cost without going silent."""
        from agentos import doctor as doctor_mod

        (self.root / "policy.json").write_text("{}", encoding="utf-8")
        (self.root / "policy.json").chmod(0o644)
        for _ in range(200):  # padding a full audit would have to walk
            pass
        shallow = doctor_mod._sensitive_permissions(self.root)
        self.assertEqual(shallow["action"], "sensitive-only")
        self.assertFalse(shallow["ok"])
        self.assertIn(
            "policy.json", [row["path"] for row in shallow["findings"]])
        self.assertLessEqual(shallow["checked"], 4)
        self.assertEqual(
            shallow["full_audit_command"], "agentos state-permissions --audit")

        (self.root / "policy.json").chmod(0o600)
        self.root.chmod(0o700)
        repaired = doctor_mod._sensitive_permissions(self.root)
        self.assertTrue(repaired["ok"])
        self.assertEqual(repaired["findings"], [])

    def test_shallow_doctor_no_longer_checks_the_retired_sqlite_graph(self):
        from agentos import doctor as doctor_mod

        self.root.chmod(0o700)
        retired = self.root / "graph.sqlite3"
        retired.write_text("x", encoding="utf-8")
        retired.chmod(0o644)
        shallow = doctor_mod._sensitive_permissions(self.root)
        self.assertTrue(shallow["ok"])
        self.assertEqual(shallow["findings"], [])
        self.assertEqual(shallow["checked"], 1)

    def test_cli_audit_and_repair_reports_changes(self):
        self.make_permissive_tree()
        output = io.StringIO()
        with mock.patch.dict(
                os.environ, {"AGENTOS_STATE_ROOT": str(self.root)}), \
                mock.patch("sys.stdout", output):
            self.assertEqual(main(["state-permissions", "--repair"]), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["changed"]), 4)

        output = io.StringIO()
        with mock.patch.dict(
                os.environ, {"AGENTOS_STATE_ROOT": str(self.root)}), \
                mock.patch("sys.stdout", output):
            self.assertEqual(main(["state-permissions", "--audit"]), 0)
        self.assertEqual(json.loads(output.getvalue())["findings"], [])

    def test_modes_deny_traversing_account_read_bits(self):
        _, secret = self.make_permissive_tree()
        audit_state_permissions(self.root, repair=True)
        root_mode = mode(self.root)
        secret_mode = mode(secret)
        self.assertEqual(root_mode & (stat.S_IRWXG | stat.S_IRWXO), 0)
        self.assertEqual(secret_mode & (
            stat.S_IRGRP | stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH), 0)


class NativeDoctorPermissionTest(NativeGraphCase):
    """The doctor's permission finding on the native graph clears after repair."""

    def setUp(self):
        super().setUp()
        self.addCleanup(reopen_for_removal, self.root)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.graph.state_root = self.state

    def findings(self, *, deep):
        report = diagnose(self.graph, deep=deep, engine_capabilities={},
                          mirror=MirrorResolution(None, "test", "not configured"))
        return report["state_permissions"]

    def test_doctor_finding_clears_after_repair(self):
        (self.state / "policy.json").write_text("{}", encoding="utf-8")
        (self.state / "policy.json").chmod(0o644)
        for deep in (False, True):
            before = self.findings(deep=deep)
            self.assertFalse(before["ok"], deep)
            self.assertEqual([row["path"] for row in before["findings"]],
                             ["policy.json"], deep)
        audit_state_permissions(self.state, repair=True)
        for deep in (False, True):
            after = self.findings(deep=deep)
            self.assertTrue(after["ok"], deep)
            self.assertEqual(after["findings"], [], deep)


if __name__ == "__main__":
    unittest.main()
