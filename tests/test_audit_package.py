"""Signed audit packages verified offline (roadmap E04, first slice)."""

import json
import io
import os
import shutil
import sys
from pathlib import Path
import subprocess as _process
import tempfile
import unittest
from unittest import mock

from agentos import audit_package as audit
from agentos import audit_checkpoint as checkpoints
from tests.factories import NativeGraphCase
from tests.support import requires_ssh_keygen

TOKEN = "ghp_" + "Q1w2E3r4" * 5
AWS = "AKIA" + "QWERTYUIOPASDFGH"
NOW = 1_800_000_000.0


def pack(**overrides):
    value = {"mission": {"id": "m-1", "payload": {"goal": "ship"}},
             "approval": {"answer": {"payload": {"approver": "brian"}, "creator": "brian"}},
             "runs": [{"id": "r-1", "log": f"pushed with {TOKEN} and {AWS}", "password": "password=hunter2hunter2"}]}
    value.update(overrides)
    return value


@requires_ssh_keygen
class AuditPackageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.state.mkdir()
        self.trusted = audit.public_key(self.state)

    def made(self, name="pkg", **overrides):
        out = self.root / name
        audit.package(pack(**overrides), "# Evidence\n" + TOKEN + "\n", out, state_dir=self.state,
                      signer="brian", created_at=NOW)
        return out

    def test_an_untouched_package_verifies_on_every_dimension(self):
        report = audit.verify(self.made(), self.trusted, now=NOW + 60)
        self.assertTrue(report["ok"])
        self.assertTrue(report["integrity"]["ok"] and report["completeness"]["ok"] and report["attribution"]["ok"])
        self.assertEqual((report["attribution"]["signer"], report["attribution"]["approver"]), ("brian", "brian"))
        self.assertIsNone(report["freshness"]["ok"])

    def test_a_modified_record_fails_integrity_only(self):
        package = self.made()
        (package / "evidence.json").write_text("{}\n")
        report = audit.verify(package, self.trusted, now=NOW)
        self.assertEqual(report["integrity"]["modified"], ["evidence.json"])
        self.assertFalse(report["integrity"]["ok"])
        self.assertTrue(report["completeness"]["ok"])

    def test_omitted_and_added_files_fail_completeness(self):
        package = self.made()
        (package / "evidence.md").unlink()
        (package / "smuggled.json").write_text("{}\n")
        report = audit.verify(package, self.trusted, now=NOW)
        self.assertEqual((report["completeness"]["omitted"], report["completeness"]["unlisted"]),
                         (["evidence.md"], ["smuggled.json"]))
        self.assertFalse(report["ok"])

    def test_a_missing_required_record_is_reported(self):
        report = audit.verify(self.made(approval=None), self.trusted, now=NOW)
        self.assertEqual(report["completeness"]["missing_records"], ["approval"])
        self.assertFalse(report["attribution"]["ok"])

    def test_another_key_or_an_edited_manifest_breaks_the_signature(self):
        other = self.root / "other"
        other.mkdir()
        report = audit.verify(self.made(), audit.public_key(other), now=NOW)
        self.assertFalse(report["integrity"]["ok"])
        self.assertIsNone(report["attribution"]["signer"])
        package = self.made("edited")
        manifest = json.loads((package / "manifest.json").read_text())
        manifest["approver"] = "someone else"
        (package / "manifest.json").write_text(json.dumps(manifest))
        self.assertIn("does not match", audit.verify(package, self.trusted, now=NOW)["integrity"]["signature"])

    def test_a_stale_package_is_reported_separately(self):
        report = audit.verify(self.made(), self.trusted, max_age_days=7, now=NOW + 8 * 86400)
        self.assertFalse(report["freshness"]["ok"])
        self.assertTrue(report["integrity"]["ok"])

    def test_the_sharing_copy_is_separate_redacted_and_verifiable(self):
        original = self.made()
        before = {p.name: p.read_bytes() for p in original.iterdir()}
        shared = self.root / "shared"
        manifest = audit.share(original, shared, state_dir=self.state, created_at=NOW)
        self.assertEqual({p.name: p.read_bytes() for p in original.iterdir()}, before)
        text = (shared / "evidence.json").read_text() + (shared / "evidence.md").read_text()
        for secret in (TOKEN, AWS, "hunter2hunter2"):
            self.assertNotIn(secret, text)
        self.assertTrue(manifest["redacted"])
        self.assertGreaterEqual(manifest["redacted_values"], 3)
        self.assertEqual(manifest["original_manifest_sha256"],
                         audit._digest((original / "manifest.json").read_bytes()))
        self.assertTrue(audit.verify(shared, self.trusted, now=NOW)["ok"])

    def test_sharing_refuses_an_original_that_fails_integrity(self):
        original = self.made()
        (original / "evidence.json").write_text("{}\n")
        with self.assertRaisesRegex(ValueError, "original_integrity_failed"):
            audit.share(original, self.root / "shared", state_dir=self.state)

    def test_an_existing_directory_is_never_overwritten(self):
        self.made()
        with self.assertRaises(FileExistsError):
            self.made()

    def test_the_signing_key_is_owner_only(self):
        key = audit.signing_key(self.state)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(_process.run(["ssh-keygen", "-l", "-f", str(key) + ".pub"],
                                      capture_output=True).returncode, 0)


class CheckpointCases:
    """Identical behavioral proof with stubbed signing and real OpenSSH."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.retained = self.root / "retained"
        self.retained.mkdir()
        self.trusted = audit.public_key(self.state)

    def made(self, name="one", **overrides):
        directory = self.retained / name
        audit.package(pack(**overrides), f"# Evidence\n{TOKEN}\n{AWS}\npassword=hunter2hunter2\n",
                      directory, state_dir=self.state, signer="brian", created_at=NOW)
        return directory

    def checkpoint(self):
        return checkpoints.checkpoint(self.retained, state_dir=self.state)

    def exported(self, name="export", redacted=False):
        directory = self.root / name
        checkpoints.export(self.retained, directory, state_dir=self.state, redacted=redacted)
        return directory

    def verify(self, directory, checkpoint):
        return checkpoints.verify(directory, self.trusted, checkpoint)

    def snapshot(self, directory):
        return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}

    def resign(self, path, state=None):
        document = json.loads(path.read_text())
        document["signature"] = checkpoints._checkpoint_signature(
            document, key=audit.signing_key(state or self.state))
        path.write_bytes(audit._canonical(document))

    def test_checkpoint_inventory_chain_and_no_overwrite(self):
        original = self.made()
        first = self.checkpoint()
        before = first.read_bytes()
        self.made("nested/two")
        second = self.checkpoint()
        document = json.loads(second.read_text())
        self.assertEqual(first.parent, self.state / "audit" / "checkpoints")
        self.assertEqual(document["previous_sha256"], audit._digest(before))
        self.assertEqual(document["records"][1], {"path": "one", "manifest_sha256":
                         audit._digest((original / audit.MANIFEST).read_bytes())})
        self.assertEqual(first.read_bytes(), before)
        self.assertNotEqual(first, second)
        with mock.patch.object(checkpoints, "_chain", return_value=[]):
            with self.assertRaises(FileExistsError):
                self.checkpoint()
        self.assertEqual(first.read_bytes(), before)

    def test_checkpoint_refuses_redacted_originals(self):
        original = self.made()
        audit.share(original, self.retained / "shared", state_dir=self.state)
        with self.assertRaisesRegex(ValueError, "redacted_original.*shared"):
            self.checkpoint()

    def test_checkpoint_refuses_modified_or_incomplete_packages(self):
        original = self.made()
        (original / "evidence.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "original_integrity_failed.*one"):
            self.checkpoint()
        shutil.rmtree(original)
        original = self.made()
        (original / "evidence.md").unlink()
        with self.assertRaisesRegex(ValueError, "original_integrity_failed.*one"):
            self.checkpoint()

    def test_checkpoint_refuses_missing_or_validly_replaced_retained_record(self):
        original = self.made()
        first = self.checkpoint()
        saved = first.read_bytes()
        shutil.rmtree(original)
        with self.assertRaisesRegex(ValueError, "missing_or_changed.*one"):
            self.checkpoint()
        self.made(runs=[{"id": "replacement"}])
        with self.assertRaisesRegex(ValueError, "missing_or_changed.*one"):
            self.checkpoint()
        self.assertEqual(first.read_bytes(), saved)
        self.assertEqual(len(list(first.parent.glob("*.json"))), 1)

    def test_original_export_is_byte_exact_and_offline(self):
        self.made()
        first = self.checkpoint()
        self.made("nested/two")
        latest = self.checkpoint()
        before = self.snapshot(self.retained)
        directory = self.exported()
        self.assertEqual(self.snapshot(directory / "packages"), before)
        self.assertEqual(self.snapshot(directory / "checkpoints"), self.snapshot(first.parent))
        shutil.rmtree(self.retained)
        shutil.rmtree(self.state)
        # No local private key, retained packages, graph, or network is needed.
        trusted_copy = directory / "checkpoints" / latest.name
        report = self.verify(directory, trusted_copy)
        self.assertTrue(report["ok"], report)
        for dimension in ("integrity", "completeness", "attribution", "freshness"):
            self.assertTrue(report[dimension]["ok"], report)

    def test_redacted_export_has_no_seeded_secrets_in_any_file(self):
        self.made(mission={"id": TOKEN}, approval={"answer": {"payload": {"approver": AWS}}})
        cp = self.checkpoint()
        originals = self.snapshot(self.retained)
        directory = self.exported(redacted=True)
        self.assertEqual(self.snapshot(self.retained), originals)
        for name, data in self.snapshot(directory).items():
            for secret in (TOKEN, AWS, "hunter2hunter2"):
                self.assertNotIn(secret.encode(), data, name)
        report = self.verify(directory, cp)
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["records"]["one"]["redacted"])

    def test_export_requires_checkpoint_and_never_overwrites(self):
        self.made()
        with self.assertRaisesRegex(ValueError, "checkpoint_required"):
            self.exported()
        self.checkpoint()
        self.exported()
        with self.assertRaises(FileExistsError):
            self.exported()

    def test_export_only_includes_checkpointed_records_and_refuses_changed_original(self):
        original = self.made()
        self.checkpoint()
        self.made("later")
        directory = self.exported()
        self.assertFalse((directory / "packages" / "later").exists())
        (original / "evidence.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "original_integrity_failed.*one"):
            self.exported("bad")

    def test_modified_record_is_named_under_integrity(self):
        self.made()
        cp = self.checkpoint()
        directory = self.exported()
        (directory / "packages/one/evidence.md").write_text("modified")
        report = self.verify(directory, cp)
        self.assertFalse(report["integrity"]["ok"])
        self.assertEqual(report["integrity"]["modified"], ["one"])
        self.assertEqual(report["records"]["one"]["integrity"]["modified"], ["evidence.md"])
        self.assertTrue(report["completeness"]["ok"])

    def test_modified_manifest_is_named_even_if_it_is_unreadable(self):
        self.made()
        cp = self.checkpoint()
        directory = self.exported()
        (directory / "packages/one/manifest.json").write_text("not json")
        report = self.verify(directory, cp)
        self.assertEqual(report["integrity"]["modified"], ["one"])
        self.assertFalse(report["ok"])

    def test_omitted_record_and_omitted_file_are_named_under_completeness(self):
        self.made()
        self.made("two")
        cp = self.checkpoint()
        directory = self.exported()
        shutil.rmtree(directory / "packages/one")
        (directory / "packages/two/evidence.md").unlink()
        report = self.verify(directory, cp)
        self.assertEqual(report["completeness"]["omitted"], ["one", "two"])
        self.assertFalse(report["completeness"]["ok"])
        self.assertTrue(report["integrity"]["ok"])

    def test_export_older_by_multiple_checkpoints_names_stale_records(self):
        self.made()
        self.checkpoint()
        directory = self.exported()
        self.made("two")
        self.checkpoint()
        self.made("three")
        trusted = self.checkpoint()
        report = self.verify(directory, trusted)
        self.assertTrue(report["integrity"]["ok"], report)
        self.assertEqual(report["freshness"]["stale"], ["three", "two"])
        self.assertFalse(report["freshness"]["ok"])
        self.assertEqual(report["completeness"]["omitted"], ["three", "two"])

    def test_records_beyond_trusted_checkpoint_are_unknown(self):
        self.made()
        trusted = self.checkpoint()
        self.made("two")
        self.checkpoint()
        report = self.verify(self.exported(), trusted)
        self.assertTrue(report["integrity"]["ok"], report)
        self.assertIsNone(report["completeness"]["ok"])
        self.assertIsNone(report["freshness"]["ok"])
        self.assertEqual(report["freshness"]["beyond_checkpoint"], ["two"])
        self.assertIsNone(report["records"]["two"]["completeness"]["ok"])
        self.assertIsNone(report["records"]["two"]["freshness"]["ok"])

    def test_older_checkpoint_is_stale_even_when_inventory_is_unchanged(self):
        self.made()
        self.checkpoint()
        directory = self.exported()
        trusted = self.checkpoint()
        report = self.verify(directory, trusted)
        self.assertTrue(report["integrity"]["ok"], report)
        self.assertTrue(report["completeness"]["ok"])
        self.assertFalse(report["freshness"]["ok"])
        self.assertEqual(report["freshness"]["stale"], ["one"])

    def test_uncheckpointed_extra_record_cannot_claim_completeness_or_freshness(self):
        self.made()
        trusted = self.checkpoint()
        directory = self.exported()
        extra = self.made("two")
        shutil.copytree(extra, directory / "packages/two")
        report = self.verify(directory, trusted)
        self.assertTrue(report["integrity"]["ok"], report)
        self.assertIsNone(report["completeness"]["ok"])
        self.assertIsNone(report["freshness"]["ok"])

    def test_wrong_signer_for_export_or_trusted_checkpoint_fails_integrity(self):
        self.made()
        trusted = self.checkpoint()
        directory = self.exported()
        other = self.root / "other-state"
        exported_cp = directory / "checkpoints" / trusted.name
        self.resign(exported_cp, state=other)
        report = self.verify(directory, trusted)
        self.assertFalse(report["integrity"]["ok"])
        self.assertIn("signature_failed", report["integrity"]["errors"][0])
        self.resign(trusted, state=other)
        report = self.verify(directory, trusted)
        self.assertFalse(report["integrity"]["ok"])
        self.assertIn("trusted_checkpoint_signature_failed", report["integrity"]["errors"][0])

    def test_same_key_fork_and_missing_chain_link_fail_integrity(self):
        self.made()
        trusted = self.checkpoint()
        self.checkpoint()
        directory = self.exported()
        exported_cp = directory / "checkpoints" / trusted.name
        document = json.loads(exported_cp.read_text())
        document["created_at"] += 1
        exported_cp.write_bytes(audit._canonical(document))
        self.resign(exported_cp)
        report = self.verify(directory, trusted)
        self.assertFalse(report["integrity"]["ok"])
        self.assertIn("chain_diverged", report["integrity"]["errors"][0])
        exported_cp.unlink()
        self.assertFalse(self.verify(directory, trusted)["integrity"]["ok"])

    def test_single_checkpoint_fork_fails_against_independently_kept_copy(self):
        self.made()
        trusted = self.checkpoint()
        directory = self.exported()
        exported_cp = directory / "checkpoints" / trusted.name
        document = json.loads(exported_cp.read_text())
        document["created_at"] += 1
        exported_cp.write_bytes(audit._canonical(document))
        self.resign(exported_cp)
        self.assertIn("chain_diverged", self.verify(directory, trusted)["integrity"]["errors"][0])

    def test_signed_but_unsafe_inventory_is_rejected(self):
        self.made()
        trusted = self.checkpoint()
        directory = self.exported()
        exported_cp = directory / "checkpoints" / trusted.name
        document = json.loads(exported_cp.read_text())
        document["records"][0]["path"] = "../escape"
        exported_cp.write_bytes(audit._canonical(document))
        self.resign(exported_cp)
        self.assertIn("unsafe_record_path", self.verify(directory, trusted)["integrity"]["errors"][0])


class StubbedSigning:
    """Shared signing seam for workflows on machines without ssh-keygen."""

    def setUp(self):
        def key_for(state):
            key = Path(state) / "audit/signing-key"
            key.parent.mkdir(parents=True, exist_ok=True)
            if not key.exists():
                key.write_text(audit._digest(str(state).encode()))
                Path(str(key) + ".pub").write_bytes(key.read_bytes())
            return key

        def sign(key, manifest):
            Path(str(manifest) + ".sig").write_text(audit._digest(key.read_bytes() + manifest.read_bytes()))

        def signature_ok(directory, trusted):
            signature = directory / audit.SIGNATURE
            valid = signature.exists() and signature.read_text() == audit._digest(
                trusted.encode() + (directory / audit.MANIFEST).read_bytes())
            return valid, "stubbed signature"

        self.enterContext(mock.patch.object(audit, "signing_key", side_effect=key_for))
        self.enterContext(mock.patch.object(audit, "_sign", side_effect=sign))
        self.enterContext(mock.patch.object(audit, "_signature_ok", side_effect=signature_ok))
        self.enterContext(mock.patch.object(audit.subprocess, "run", side_effect=AssertionError("no subprocess")))
        super().setUp()


class StubbedCheckpointTest(StubbedSigning, CheckpointCases, unittest.TestCase):
    pass


class IncidentTest(StubbedSigning, NativeGraphCase):
    START = "2026-11-01T00:00:00Z"
    END = "2026-11-02T00:00:00Z"

    def setUp(self):
        super().setUp()
        self.state = self.configure_native_state(self.root / "state")
        self.trusted = self.root / "trusted.pub"
        self.trusted.write_text(audit.public_key(self.state))

    def command(self, *arguments, expected=0):
        from agentos.cli import main
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            status = main(["audit", *map(str, arguments)])
        self.assertEqual(status, expected, output.getvalue())
        return json.loads(output.getvalue())

    def row(self, source="journal", *, at=START, mission="m-1", identifier="included"):
        return {"source": source, "recorded_at": at, "mission_id": mission,
                "record": {"id": identifier, "detail": "original"}}

    def made(self, rows=None, *options):
        directory = self.root / "incident"
        with mock.patch.object(audit, "read_incident", return_value=rows or []) as reader:
            self.command("incident", "--from", self.START, "--to", self.END,
                         "--out", directory, *options)
        return directory, reader

    def test_cli_filters_all_four_sources_and_verifies_offline(self):
        rows = []
        for source in ("journal", "receipt", "effect", "authentication"):
            rows.extend([self.row(source), self.row(source, mission="m-2", identifier="other-build"),
                         self.row(source, at="2026-10-31T23:59:59Z", identifier="before"),
                         self.row(source, at=self.END, identifier="exclusive-end"),
                         self.row(source, mission=None, identifier="unassociated")])
        directory, reader = self.made(rows, "--mission", "m-1", "--root", self.state)
        self.assertEqual(reader.call_args.args, (self.state,))
        self.assertEqual(reader.call_args.kwargs["missions"], ["m-1"])
        record = json.loads((directory / "incident-record.json").read_text())
        bodies = [entry["body"] for entry in record["entries"]]
        self.assertEqual({row["source"] for row in bodies}, {"journal", "receipt", "effect", "authentication"})
        self.assertEqual(len(bodies), 4)
        self.assertEqual({row["record"]["id"] for row in bodies}, {"included"})
        shutil.rmtree(self.state)
        with mock.patch.object(audit, "read_incident", side_effect=AssertionError("offline")):
            report = self.command("verify", directory, "--trust", self.trusted)
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["incident"]["ok"])

    def test_repeatable_missions_and_unfiltered_authentication(self):
        rows = [self.row(mission=value) for value in ("m-1", "m-2", "m-3", None)]
        directory, _ = self.made(rows, "--mission", "m-1", "--mission", "m-2")
        record = json.loads((directory / "incident-record.json").read_text())
        self.assertEqual(record["missions"], ["m-1", "m-2"])
        self.assertEqual(record["count"], 2)
        all_rows = audit.assemble_incident(rows, start=self.START, end=self.END)
        self.assertEqual(all_rows["count"], 4)

    def test_cap_is_total_across_sources_and_truncation_is_exact(self):
        rows = [self.row(source, identifier=str(i)) for i in range(3)
                for source in ("journal", "receipt", "effect", "authentication")]
        with mock.patch.object(audit, "INCIDENT_ITEM_CAP", 5):
            directory, _ = self.made(rows)
            record = json.loads((directory / "incident-record.json").read_text())
            self.assertEqual((record["count"], len(record["entries"])), (5, 5))
            self.assertTrue(record["truncated"])
            self.assertTrue(self.command("verify", directory, "--trust", self.trusted)["ok"])
            exact = audit.assemble_incident(rows[:5], start=self.START, end=self.END)
            self.assertFalse(exact["truncated"])

    def test_bad_windows_fail_before_reading_or_writing(self):
        for end in (self.START, "2026-10-01", "", "not-ISO"):
            with self.subTest(end=end), mock.patch.object(audit, "read_incident") as reader:
                directory = self.root / "invalid"
                result = self.command("incident", "--from", self.START, "--to", end,
                                      "--out", directory, expected=1)
                self.assertEqual(result["error"], "incident.invalid_window")
                self.assertFalse(directory.exists())
                reader.assert_not_called()
                with self.assertRaisesRegex(ValueError, "incident.invalid_window"):
                    audit.assemble_incident([], start=self.START, end=end)

    def test_timestamp_offsets_determinism_and_empty_record(self):
        rows = [self.row(at="2026-11-01T01:00:00+01:00"),
                self.row(at="2026-11-02T01:00:00+01:00", identifier="end")]
        record = audit.assemble_incident(rows, start=self.START, end=self.END)
        self.assertEqual(record["count"], 1)
        self.assertEqual(record, audit.assemble_incident(reversed(rows), start=self.START, end=self.END))
        directory, _ = self.made()
        self.assertTrue(self.command("verify", directory, "--trust", self.trusted)["ok"])

    def test_cli_rejects_changed_body_removed_entry_and_edited_manifest(self):
        original, _ = self.made([self.row(identifier=str(i)) for i in range(3)])
        for change in ("body", "remove", "manifest"):
            with self.subTest(change=change):
                directory = self.root / change
                shutil.copytree(original, directory)
                path = directory / (audit.MANIFEST if change == "manifest" else "incident-record.json")
                document = json.loads(path.read_text())
                if change == "body":
                    document["entries"][0]["body"]["record"]["detail"] = "tampered"
                elif change == "remove":
                    document["entries"].pop()
                else:
                    document["signer"] = "forged"
                path.write_bytes(audit._canonical(document))
                self.assertFalse(self.command("verify", directory, "--trust", self.trusted, expected=1)["ok"])

    def test_record_check_recomputes_links_even_with_a_valid_manifest(self):
        original = audit.assemble_incident([self.row(), self.row(identifier="second")],
                                           start=self.START, end=self.END)
        for change in ("body", "previous_hash", "hash", "remove", "count", "head"):
            record = json.loads(json.dumps(original))
            if change == "body":
                record["entries"][0]["body"]["record"]["detail"] = "changed"
            elif change in ("previous_hash", "hash"):
                record["entries"][1][change] = "0" * 64
            elif change == "remove":
                record["entries"].pop()
            else:
                record[change] = "incorrect"
            directory = self.root / change
            audit._write_package(directory, {"incident-record.json": audit._canonical(record)},
                                 {"incident": True, "created_at": NOW}, audit.signing_key(self.state))
            report = self.command("verify", directory, "--trust", self.trusted, expected=1)
            self.assertTrue(report["integrity"]["ok"])
            self.assertFalse(report["incident"]["ok"])

    def test_native_reader_uses_admin_dsn_and_one_read_only_snapshot(self):
        from contextlib import contextmanager
        from datetime import datetime, timezone
        from uuid import UUID
        config = {"version": 1, **{key: str(UUID(int=1)) for key in ("workspace", "principal", "project", "host")},
                  "dsn_file": str(self.state / "runtime.dsn"), "blobs_dir": str(self.state / "blobs"),
                  "backup_dsn_file": str(self.state / "admin.dsn")}
        for name, content in (("postgres.json", json.dumps(config)), ("admin.dsn", "admin-connection")):
            path = self.state / name
            path.write_text(content)
            path.chmod(0o600)
        queries, transactions = [], []
        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            @contextmanager
            def transaction(self):
                transactions.append("begin")
                yield
                transactions.append("end")

            def execute(self, query, parameters=()):
                self_test.assertEqual(transactions, ["begin"])
                queries.append((query, parameters))
                return self

            def fetchall(self):
                return [(datetime(2026, 11, 1, tzinfo=timezone.utc), "m-1", {"id": "native"})]

        self_test = self
        connect = mock.Mock(return_value=Connection())
        rows = audit.read_incident(self.state, start=self.START, end=self.END, missions=["m-1"], connect=connect)
        connect.assert_called_once_with("admin-connection", autocommit=True)
        self.assertEqual(transactions, ["begin", "end"])
        self.assertEqual(queries[0], ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY", ()))
        self.assertEqual(len(queries), 5)
        self.assertEqual({row["source"] for row in rows}, {"journal", "receipt", "effect", "authentication"})
        for (query, parameters), table in zip(queries[1:], ("journal", "graph_nodes", "effects", "installation_security_journal")):
            self.assertIn("agentos." + table, query)
            self.assertNotRegex(query.upper(), r"\b(INSERT|UPDATE|DELETE)\b")
            self.assertEqual(parameters[-3:], (["m-1"], ["m-1"], audit.INCIDENT_ITEM_CAP + 1))
        self.assertIn("LIKE 'auth.%%'", queries[-1][0])


@requires_ssh_keygen
class SSHCheckpointTest(CheckpointCases, NativeGraphCase):
    def setUp(self):
        NativeGraphCase.setUp(self)
        CheckpointCases.setUp(self)
        self.configure_native_state(self.state)

    def test_three_cli_commands_in_subprocesses(self):
        self.made()
        environment = {**os.environ, "AGENTOS_STATE_ROOT": str(self.state)}

        def command(*arguments, expected=0):
            result = _process.run([sys.executable, "-m", "agentos", "audit", *map(str, arguments)],
                                  env=environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
            return json.loads(result.stdout)

        trusted = Path(command("checkpoint", self.retained)["checkpoint"])
        exported = self.root / "cli-export"
        command("export", self.retained, "--out", exported, "--redacted")
        # Verify under a separate state root, carrying only a public key and checkpoint.
        public = self.root / "trusted.pub"
        public.write_text(self.trusted)
        environment["AGENTOS_STATE_ROOT"] = str(self.configure_native_state(self.root / "offline-state"))
        report = command("verify", exported, "--trust", public, "--checkpoint", trusted)
        self.assertTrue(report["ok"], report)
        (exported / "packages/one/evidence.md").write_text("tampered")
        report = command("verify", exported, "--trust", public, "--checkpoint", trusted, expected=1)
        self.assertEqual(report["integrity"]["modified"], ["one"])


if __name__ == "__main__":
    unittest.main()
