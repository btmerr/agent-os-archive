"""agentos uninstall: LaunchAgents removed, state root archived, nothing deleted."""

from datetime import datetime, timezone
import hashlib
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import uninstall
from agentos.cli import main
from agentos.storage.recovery_checkpoint import build_manifest, verify

NOW = datetime(2026, 11, 7, 9, 30, 5, tzinfo=timezone.utc)
SERVICES = ("continuous-deploy", "infra-watchdog", "frontdoor-tripwire",
            "analytics-refresh", "corpus-refresh", "factory-report")


def tree(root):
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(root).rglob("*")) if path.is_file()}


class UninstallTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.agents = self.home / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True)
        for name in SERVICES:
            (self.agents / f"com.brian.agentos.{name}.plist").write_text(name)
        (self.agents / "com.example.other.plist").write_text("other")
        self.root = self.home / "state"
        (self.root / "checkpoint").mkdir(parents=True)
        (self.root / "graph.sqlite3").write_bytes(b"keep\x00history")
        (self.root / "checkpoint" / "database.dump").write_bytes(b"dump")
        build_manifest(self.root / "checkpoint", journal_head="h", deployed_commit="0" * 40,
                       schema_version="1", exported_at="t")
        self.before = tree(self.root)
        self.calls = []

    def run_fake(self, argv, **kwargs):
        self.calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def uninstall(self, *, yes=True, port_free=True, which="/bin/launchctl"):
        out = io.StringIO()
        code = uninstall.uninstall(
            yes=yes, home=self.home, root=self.root, now=NOW, run=self.run_fake,
            which=lambda name: which, port_free=lambda port: port_free, out=out)
        return code, out.getvalue()

    def assert_unchanged(self):
        self.assertEqual(tree(self.root), self.before)
        self.assertEqual(sorted(p.name for p in self.agents.iterdir()),
                         sorted([f"com.brian.agentos.{n}.plist" for n in SERVICES]
                                + ["com.example.other.plist"]))
        self.assertEqual(self.calls, [])
        self.assertFalse(uninstall.archive_path(self.root, NOW).exists())

    def test_yes_boots_out_and_removes_every_agent_os_plist_only(self):
        code, output = self.uninstall()
        self.assertEqual(code, 0, output)
        uid = os.getuid()
        self.assertEqual(self.calls, [
            ["launchctl", "bootout", f"gui/{uid}",
             str(self.agents / f"com.brian.agentos.{name}.plist")] for name in SERVICES])
        self.assertEqual([p.name for p in self.agents.iterdir()], ["com.example.other.plist"])
        self.assertEqual((self.agents / "com.example.other.plist").read_text(), "other")

    def test_without_launchctl_the_plists_are_still_removed(self):
        code, _ = self.uninstall(which=None)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual([p.name for p in self.agents.iterdir()], ["com.example.other.plist"])

    def test_state_root_is_renamed_to_a_dated_archive_byte_for_byte(self):
        code, output = self.uninstall()
        self.assertEqual(code, 0, output)
        archive = self.home / "state.archive-20261107T093005Z"
        self.assertIn(f"Archived state root: {archive}", output)
        self.assertFalse(self.root.exists())
        self.assertEqual(tree(archive), self.before)
        self.assertIn("database.dump", verify(archive / "checkpoint")["members"])

    def test_cli_archives_and_the_archived_checkpoint_verifies(self):
        out = io.StringIO()
        env = {"HOME": str(self.home), "AGENTOS_STATE_ROOT": str(self.root)}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agentos.uninstall._port_free", return_value=True), \
                mock.patch("agentos.uninstall.shutil.which", return_value=None), \
                mock.patch("sys.stdout", out):
            self.assertEqual(main(["uninstall", "--yes"]), 0)
            archive = Path(next(line.split(": ", 1)[1] for line in out.getvalue().splitlines()
                                if line.startswith("Archived state root: ")))
            self.assertEqual(archive.parent, self.home)
            self.assertRegex(archive.name, r"^state\.archive-\d{8}T\d{6}Z$")
            self.assertEqual(tree(archive), self.before)
            self.assertEqual(main(["checkpoint", "verify", str(archive / "checkpoint")]), 0)
        self.assertFalse(self.root.exists())
        self.assertEqual([p.name for p in self.agents.iterdir()], ["com.example.other.plist"])

    def test_without_yes_it_prints_the_plan_and_changes_nothing(self):
        code, output = self.uninstall(yes=False)
        self.assertEqual(code, 0)
        for name in SERVICES:
            self.assertIn(f"com.brian.agentos.{name}.plist", output)
        self.assertNotIn("com.example.other", output)
        self.assertIn(str(uninstall.archive_path(self.root, NOW)), output)
        self.assertIn("Nothing changed", output)
        self.assert_unchanged()

    def test_refuses_while_the_serve_port_is_in_use(self):
        code, output = self.uninstall(port_free=False)
        self.assertEqual(code, 1)
        self.assertIn("127.0.0.1:4747 is in use", output)
        self.assert_unchanged()

    def test_refuses_when_the_archive_path_exists(self):
        archive = uninstall.archive_path(self.root, NOW)
        archive.mkdir()
        code, output = self.uninstall()
        self.assertEqual(code, 1)
        self.assertIn(f"{archive} already exists", output)
        self.assertEqual(list(archive.iterdir()), [])
        archive.rmdir()
        self.assert_unchanged()

    def test_missing_state_root_only_removes_the_launch_agents(self):
        missing = self.home / "absent"
        out = io.StringIO()
        code = uninstall.uninstall(yes=True, home=self.home, root=missing, now=NOW,
                                   run=self.run_fake, which=lambda name: None,
                                   port_free=lambda port: True, out=out)
        self.assertEqual(code, 0)
        self.assertIn("nothing to archive", out.getvalue())
        self.assertFalse(missing.exists())
        self.assertEqual(tree(self.root), self.before)


if __name__ == "__main__":
    unittest.main()
