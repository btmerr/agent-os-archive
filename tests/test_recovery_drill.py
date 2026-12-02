"""The restore drill's safety results and append-only evidence (roadmap E24)."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from agentos import audit_checkpoint, audit_package, recovery_drill
from agentos.storage import recovery_restore
from agentos.storage.recovery_checkpoint import EXCLUDED_CREDENTIALS
from agentos.storage.recovery_restore import RECEIPT
from tests.support import requires_ssh_keygen

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
RESULTS = ("independent_copy", "credentials_fenced", "recovery_point",
           "recovery_time", "fenced", "uncertain_effects", "audit_evidence")


class DrillFixture:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))))
        self.source = self.root / "source"
        self.source.mkdir()
        self.history = self.source / "backups" / "recovery-drills.jsonl"
        self.checkpoint, self.into = self.root / "checkpoint", self.root / "restored"
        self.checkpoint.mkdir()
        self.export(hours_ago=2)

    def export(self, *, hours_ago):
        stamp = (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
        (self.checkpoint / "manifest.json").write_text(json.dumps({"exported_at": stamp, "journal_head": 41}))

    def restore(self, *, active=False, uncertain=None, credentials=()):
        def fake(checkpoint, into):
            into.mkdir()
            if (self.source / "audit").is_dir():
                # The host capture carries the state root's audit/ tree.
                shutil.copytree(self.source / "audit", into / "audit")
            (into / ("postgres.json" if active else "postgres.inactive.json")).write_text("{}")
            (into / RECEIPT).write_text(json.dumps({"verification": {"uncertain_effects": uncertain or {}}}))
            for name in credentials:
                if name == "secrets":
                    (into / name).mkdir()
                else:
                    (into / name).write_text("withheld-value-must-not-be-recorded")
            return {"ok": True, "active": active, "credentials_to_reseed": ["agent-token"],
                    "activation_command": "python3 -m agentos recover activate"}
        return fake

    def run_drill(self, *, minutes=3.0, device_lookup=None, restore_fn=None, **restore_options):
        ticks = iter([0.0, minutes * 60])
        return recovery_drill.drill(self.checkpoint, self.into, rpo_hours=24, rto_minutes=30,
                                    source_state_root=self.source,
                                    device_lookup=device_lookup or self.devices,
                                    restore_fn=restore_fn or self.restore(**restore_options), now=NOW,
                                    clock=lambda: next(ticks))

    def devices(self, path):
        return 2 if path == self.checkpoint else 1

    def assert_only_failure(self, report, *failed):
        self.assertEqual({key for key in RESULTS if not report[key]["ok"]}, set(failed))
        self.assertFalse(report["ok"])


class DrillTest(DrillFixture, unittest.TestCase):
    def test_a_fresh_checkpoint_restored_in_time_and_fenced_passes(self):
        report = self.run_drill(uncertain={"claimed": 2})
        self.assertTrue(report["ok"])
        self.assertEqual(report["independent_copy"], {"ok": True, "checkpoint_device": 2, "source_device": 1})
        self.assertEqual(report["credentials_fenced"], {"ok": True, "present": []})
        self.assertEqual((report["recovery_point"]["age_hours"], report["recovery_time"]["minutes"]), (2.0, 3.0))
        self.assertTrue(report["fenced"]["boot_decision"].startswith("refuse:"))
        self.assertEqual(report["uncertain_effects"]["counts"], {"claimed": 2})
        self.assertIn("nothing replays", report["uncertain_effects"]["action"])
        self.assertEqual(report["journal_head"], 41)
        self.assertTrue(report["uncertain_effects"]["ok"])

    def test_a_source_without_audit_checkpoints_has_zero_audit_evidence_and_passes(self):
        report = self.run_drill()
        self.assertTrue(report["ok"])
        self.assertTrue(report["audit_evidence"]["ok"])
        self.assertEqual((report["audit_evidence"]["checkpoints"], report["audit_evidence"]["packages"]), (0, 0))
        # The source's audit key is only ever read, never created by a drill.
        self.assertFalse((self.source / "audit").exists())

    def test_a_copy_on_the_source_device_fails_independence_alone(self):
        lookup = mock.Mock(return_value=7)
        report = self.run_drill(device_lookup=lookup)
        self.assert_only_failure(report, "independent_copy")
        self.assertEqual(report["independent_copy"], {"ok": False, "checkpoint_device": 7, "source_device": 7})
        self.assertEqual(lookup.call_args_list, [mock.call(self.checkpoint), mock.call(self.source)])

    def test_the_default_lookup_uses_the_real_filesystem_device(self):
        report = recovery_drill.drill(self.checkpoint, self.into, source_state_root=self.source,
                                     rpo_hours=24, rto_minutes=30, restore_fn=self.restore(), now=NOW)
        self.assert_only_failure(report, "independent_copy")
        self.assertEqual(report["independent_copy"]["checkpoint_device"], self.checkpoint.stat().st_dev)
        self.assertEqual(report["independent_copy"]["source_device"], self.source.stat().st_dev)

    def test_each_withheld_credential_fails_credential_fencing_alone(self):
        for name in EXCLUDED_CREDENTIALS:
            with self.subTest(name=name):
                self.into = self.root / f"restored-{name}"
                report = self.run_drill(credentials=[name])
                self.assert_only_failure(report, "credentials_fenced")
                self.assertEqual(report["credentials_fenced"]["present"], [name])
        self.assertNotIn("withheld-value-must-not-be-recorded", self.history.read_text())

    def test_a_dangling_credential_symlink_is_still_present(self):
        def restore(checkpoint, into):
            result = self.restore()(checkpoint, into)
            (into / "agent-token").symlink_to(into / "missing-token")
            return result
        report = self.run_drill(restore_fn=restore)
        self.assert_only_failure(report, "credentials_fenced")
        self.assertEqual(report["credentials_fenced"]["present"], ["agent-token"])

    def test_each_objective_fails_on_its_own(self):
        self.export(hours_ago=30)
        stale = self.run_drill()
        self.assertFalse(stale["recovery_point"]["ok"])
        self.assertTrue(stale["recovery_time"]["ok"])
        self.assertFalse(stale["ok"])
        self.assert_only_failure(stale, "recovery_point")

    def test_a_slow_restore_fails_recovery_time(self):
        slow = self.run_drill(minutes=45)
        self.assertEqual((slow["recovery_time"]["ok"], slow["recovery_point"]["ok"]), (False, True))
        self.assert_only_failure(slow, "recovery_time")

    def test_an_already_active_root_is_not_fenced(self):
        report = self.run_drill(active=True)
        self.assertFalse(report["fenced"]["ok"])
        self.assertEqual(report["fenced"]["boot_decision"], "configured")

    def test_uncertain_effects_require_a_fence_for_each_uncertain_status(self):
        for status in ("claimed", "ambiguous"):
            for active in (False, True):
                with self.subTest(status=status, active=active):
                    self.into = self.root / f"{status}-{active}"
                    report = self.run_drill(active=active, uncertain={status: 2})
                    self.assertEqual(report["uncertain_effects"]["ok"], not active)
                    self.assertEqual(report["uncertain_effects"]["counts"], {status: 2})
                    self.assertEqual(report["ok"], not active)
                    if active:
                        self.assert_only_failure(report, "fenced", "uncertain_effects")

    def test_the_report_is_written_beside_the_sealed_root(self):
        report = self.run_drill()
        self.assertEqual(Path(report["report"]).parent, self.root)
        self.assertEqual(sorted(p.name for p in self.into.iterdir()), sorted(["postgres.inactive.json", RECEIPT]))
        self.assertTrue(json.loads(Path(report["report"]).read_text())["ok"])

    def test_history_appends_passing_and_failing_drills_with_a_continuous_chain(self):
        first_report = self.run_drill()
        first_bytes = self.history.read_bytes()
        self.into = self.root / "second-restored"
        second_report = self.run_drill(device_lookup=lambda path: 1)
        lines = self.history.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], first_bytes)
        for line, report, previous in ((lines[0], first_report, None),
                                       (lines[1], second_report, hashlib.sha256(first_bytes).hexdigest())):
            self.assertEqual(json.loads(line), {**report, "previous_sha256": previous})

    def test_restore_error_is_chained_once_and_the_original_error_is_reraised(self):
        self.run_drill()
        previous = self.history.read_bytes()
        self.into = self.root / "failed-restored"
        failure = RuntimeError("credential-value-must-not-be-recorded")
        restore = mock.Mock(side_effect=failure)
        with self.assertRaises(RuntimeError) as raised:
            self.run_drill(restore_fn=restore)
        self.assertIs(raised.exception, failure)
        restore.assert_called_once_with(self.checkpoint, self.into)
        lines = self.history.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], previous)
        entry = json.loads(lines[1])
        self.assertEqual(entry["previous_sha256"], hashlib.sha256(previous).hexdigest())
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["error"], {"type": "RuntimeError"})
        self.assertEqual(entry["restored_root"], str(self.into))
        self.assertNotIn(str(failure), self.history.read_text())

    def test_an_existing_report_is_preserved_and_restore_is_not_attempted(self):
        report_path = self.root / "restored-drill.json"
        original = b'{"prior": "evidence"}\n'
        report_path.write_bytes(original)
        restore = mock.Mock()
        with self.assertRaises(FileExistsError):
            self.run_drill(restore_fn=restore)
        restore.assert_not_called()
        self.assertEqual(report_path.read_bytes(), original)
        [entry] = [json.loads(line) for line in self.history.read_bytes().splitlines()]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["error"], {"type": "FileExistsError"})
        self.assertIsNone(entry["previous_sha256"])

    def test_a_report_created_during_restore_cannot_be_overwritten(self):
        report_path = self.root / "restored-drill.json"
        def restore(checkpoint, into):
            result = self.restore()(checkpoint, into)
            report_path.write_text("concurrent report\n")
            return result
        with self.assertRaises(FileExistsError):
            self.run_drill(restore_fn=restore)
        self.assertEqual(report_path.read_text(), "concurrent report\n")
        [entry] = [json.loads(line) for line in self.history.read_bytes().splitlines()]
        self.assertEqual(entry["error"], {"type": "FileExistsError"})
        self.assertFalse(entry["ok"])

    def test_cli_requires_and_passes_the_source_root_using_the_real_drill(self):
        parser = argparse.ArgumentParser()
        recovery_restore.add_cli(parser.add_subparsers(dest="command", required=True))
        argv = ["recover", "drill", "--checkpoint", str(self.checkpoint), "--into", str(self.into),
                "--rpo-hours", "1000", "--rto-minutes", "30", "--postgres-bin", "/fixture/bin"]
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as missing:
            parser.parse_args(argv)
        self.assertEqual(missing.exception.code, 2)
        self.assertIn("--source-state-root", errors.getvalue())
        args = parser.parse_args([*argv, "--source-state-root", str(self.source)])
        output = io.StringIO()
        def restore(checkpoint, into, *, binaries):
            self.assertEqual(binaries, Path("/fixture/bin"))
            return self.restore()(checkpoint, into)
        with mock.patch.object(recovery_restore, "restore", side_effect=restore) as stub, redirect_stdout(output):
            code = recovery_restore.cli(args)
        stub.assert_called_once_with(self.checkpoint, self.into, binaries=Path("/fixture/bin"))
        self.assertEqual(code, 1)  # The real device lookup sees the same fixture filesystem.
        report = json.loads(output.getvalue())
        self.assert_only_failure(report, "independent_copy")
        self.assertEqual(report["source_state_root"], str(self.source))
        [entry] = [json.loads(line) for line in self.history.read_bytes().splitlines()]
        self.assertEqual(entry, {**report, "previous_sha256": None})


@requires_ssh_keygen
class AuditEvidenceTest(DrillFixture, unittest.TestCase):
    """Real signed packages and checkpoints restored beside a fake database."""

    def setUp(self):
        super().setUp()
        self.packages = self.source / "audit" / "packages"
        # Two checkpoints before the export two hours ago, one after it.
        self.names = [self.retain(index, hours_ago) for index, hours_ago in enumerate((5, 3, 1))]

    def retain(self, index, hours_ago):
        evidence = {"mission": {"id": f"m-{index}"}, "runs": [{"id": f"r-{index}"}],
                    "approval": {"answer": {"payload": {"approver": "owner"}}}}
        audit_package.package(evidence, f"# Evidence {index}\n", self.packages / f"package-{index}",
                              state_dir=self.source, signer="owner", created_at=NOW.timestamp())
        created = (NOW - timedelta(hours=hours_ago)).timestamp()
        with mock.patch.object(audit_checkpoint.time, "time", return_value=created):
            return audit_checkpoint.checkpoint(self.packages, state_dir=self.source).name

    def tampered(self, change):
        def restore(checkpoint, into):
            result = self.restore()(checkpoint, into)
            change(into / "audit")
            return result
        return restore

    def as_of_export(self, audit):
        (audit / "checkpoints" / self.names[2]).unlink()
        shutil.rmtree(audit / "packages" / "package-2")

    def test_a_chain_matching_the_source_at_export_passes_with_counts(self):
        report = self.run_drill(restore_fn=self.tampered(self.as_of_export))
        self.assertTrue(report["ok"])
        evidence = report["audit_evidence"]
        self.assertTrue(evidence["ok"])
        self.assertEqual((evidence["checkpoints"], evidence["packages"]), (2, 2))
        self.assertEqual((evidence["source_checkpoints"], evidence["required_checkpoints"]), (3, 2))

    def test_the_full_source_chain_also_passes(self):
        report = self.run_drill()
        self.assertTrue(report["ok"])
        self.assertEqual((report["audit_evidence"]["checkpoints"], report["audit_evidence"]["packages"]), (3, 3))

    def test_a_chain_missing_a_checkpoint_created_before_export_fails_alone(self):
        for index in (1, 0):
            with self.subTest(removed=self.names[index]):
                self.into = self.root / f"truncated-{index}"
                def truncate(audit):
                    self.as_of_export(audit)
                    (audit / "checkpoints" / self.names[index]).unlink()
                report = self.run_drill(restore_fn=self.tampered(truncate))
                self.assert_only_failure(report, "audit_evidence")
                self.assertEqual(report["audit_evidence"]["missing_checkpoints"], [self.names[index]])

    def test_a_checkpoint_the_source_never_had_fails_alone(self):
        def forge(audit):
            self.as_of_export(audit)
            # The restored copy of the key signs a checkpoint the source lacks.
            audit_checkpoint.checkpoint(audit / "packages", state_dir=audit.parent)
        report = self.run_drill(restore_fn=self.tampered(forge))
        self.assert_only_failure(report, "audit_evidence")
        self.assertEqual(report["audit_evidence"]["diverged_checkpoints"], [self.names[2]])

    def test_an_altered_or_removed_package_file_fails_alone_and_names_the_package(self):
        changes = {"altered": lambda package: (package / "evidence.md").write_text("# Rewritten\n"),
                   "removed": lambda package: (package / "evidence.json").unlink(),
                   "manifest": lambda package: (package / audit_package.MANIFEST).unlink()}
        for label, change in changes.items():
            with self.subTest(change=label):
                self.into = self.root / f"package-{label}"
                report = self.run_drill(restore_fn=self.tampered(lambda audit: change(audit / "packages" / "package-1")))
                self.assert_only_failure(report, "audit_evidence")
                [failed] = report["audit_evidence"]["failed_packages"]
                self.assertEqual(failed["package"], "package-1")
                self.assertEqual(report["audit_evidence"]["packages"], 2)

    def test_the_source_public_key_is_read_and_never_created(self):
        (self.source / "audit" / "signing-key.pub").unlink()
        report = self.run_drill()
        self.assert_only_failure(report, "audit_evidence")
        self.assertIn("signing-key.pub", report["audit_evidence"]["errors"][0])
        self.assertFalse((self.source / "audit" / "signing-key.pub").exists())


if __name__ == "__main__":
    unittest.main()
