"""Pure storage checks. Real PostgreSQL proof is tools/postgres_core_proof.py."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import inspect
import io
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID, uuid4

from agentos.storage import admission_preview, capacity_recovery, launch_recovery
from agentos.storage.capacity import CapacityStore
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Scope, StorageError
from agentos.storage.delivery_recovery_cards import operational as cards_operational
from agentos.storage.launch_reservations import LaunchReservationStore
from agentos.storage.workflow import WorkflowStore
from agentos.storage.queue_import import normalized
from agentos.storage.workflow_history import check_version
from agentos.storage.workflow_import import effect_state
from agentos.storage.conversation_import import normalized as conversation_row
from agentos.storage.migration import TABLES, coverage
from agentos.storage.deferrals import DeferralStore, normalized as deferral_row
from agentos.storage.github_source import current as github_current
from agentos.storage.github_ledgers import GitHubLedgerStore
from agentos.storage.process_observations import retained, ProcessObservationStore
from agentos.storage.admission_source import current as admission_current, validate_row
from agentos.storage.admission_holds import AdmissionHoldStore
from agentos.storage.artifact_source import decode as decode_artifact, snapshot as artifact_snapshot
from agentos.storage.mission_blockers import replay as replay_blocker
from agentos.storage.policy_staging import PolicyStagingStore
from agentos.storage.policy_staging_source import markers as policy_markers, files as policy_files, document as policy_document
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BudgetTests(unittest.TestCase):
    """Statement budgets by caller class resolve from policy, never one constant."""

    def test_classes_resolve_statement_and_lock_timeouts(self):
        from agentos.storage.database import budget_timeouts, budgeted

        self.assertEqual(("interactive", 5000, 4500), budget_timeouts())
        self.assertEqual(("interactive", 50, 1), budget_timeouts(statement_timeout_ms=50))
        self.assertEqual(("job", 30000, 20000), budget_timeouts("job"))
        self.assertEqual(("job", 10000, 9500), budget_timeouts("job", 10000))
        self.assertEqual(("report", 60000, 59500), budget_timeouts("report"))
        with budgeted("job"):
            self.assertEqual(("job", 30000, 20000), budget_timeouts())
            with budgeted("report"):
                self.assertEqual("report", budget_timeouts()[0])
            self.assertEqual("job", budget_timeouts()[0])
        self.assertEqual("interactive", budget_timeouts()[0])

    def test_bounds_and_names_are_enforced(self):
        from agentos.storage.database import budget_timeouts, budgeted

        for budget, statement in (("interactive", 5001), ("job", 30001), ("report", 60001),
                                  ("interactive", 0), ("interactive", 5.0), ("interactive", True)):
            with self.assertRaisesRegex(ValueError, "invalid_statement_timeout"):
                budget_timeouts(budget, statement)
        with self.assertRaisesRegex(ValueError, "invalid_budget"):
            budget_timeouts("batch")
        with self.assertRaisesRegex(ValueError, "invalid_budget"):
            with budgeted("batch"):
                pass


class BlobTests(unittest.TestCase):
    def test_bookkeeping_preserves_uninterpreted_legacy_values(self):
        from agentos.storage.bookkeeping_source import retained as bookkeeping_row

        row = {"singleton": 1, "heartbeat_at": "old opaque time", "observation_json": "{broken\n", "accepted_fingerprint": None}
        observed = bookkeeping_row("queue_groom", row)
        self.assertEqual(observed["recorded"], row)
        self.assertFalse(observed["observation_json_valid"])
        self.assertFalse(bookkeeping_row("queue_groom", row | {"observation_json": "NaN"})["observation_json_valid"])
        self.assertTrue(bookkeeping_row("queue_groom", row | {"observation_json": "{}"})["observation_json_valid"])
        self.assertEqual(bookkeeping_row("counter", {"name": "negative", "value": -4})["recorded"]["value"], -4)
        with self.assertRaises(StorageError):
            bookkeeping_row("counter", {"name": "bad", "value": True})

    def test_bookkeeping_lazy_tables_and_schema_refusal(self):
        from agentos.storage.bookkeeping_source import rows

        with closing(sqlite3.connect(":memory:")) as source:
            source.row_factory = sqlite3.Row
            self.assertEqual(rows(source), {"counter": [], "queue_groom": []})
            source.execute("CREATE VIEW service_counters AS SELECT 'x' AS name,1 AS value")
            with self.assertRaises(StorageError):
                rows(source)
            source.execute("DROP VIEW service_counters")
            source.execute("CREATE TABLE service_counters(name TEXT,value INTEGER,unexpected TEXT)")
            with self.assertRaises(StorageError):
                rows(source)

    def test_policy_marker_cannot_claim_a_different_stage_event(self):
        import json
        from agentos.policy import EVENT_KIND
        from agentos.storage.policy_staging_source import records

        with tempfile.TemporaryDirectory() as directory:
            blobs = BlobStore(Path(directory) / "blobs")
            stage = {"version": 1, "event_id": "file-event", "policy_path": "/old/policy.json", "key": "key", "actor": "owner",
                     "before_exists": False, "before_base64": "", "after": {"version": 1, "event_id": "file-event", "values": {"key": 1}}}
            row = {"event_id": "row-event", "policy_path": "/old/policy.json", "stage_path": "/old/.policy-stage-file-event.json", "created_at": "old"}
            manifest = {"policy_path": "/old/policy.json", "legacy_stage_root": "/old", "markers": [row],
                        "files": {".policy-stage-file-event.json": blobs.put(json.dumps(stage).encode())}}
            event = {"type": "Event", "payload": {"kind": EVENT_KIND, "key": "key", "actor": "owner", "new": 1}}
            result = {record["source_key"]: record for record, _ in records(manifest, blobs, lambda identity: event if identity == "row-event" else None)}
            flags = result["row:row-event"]["classification"]
            self.assertIn("event_id_mismatch", flags)
            self.assertIn("event_mismatch", flags)
            self.assertNotIn("committed", flags)

    def test_policy_staging_refuses_schema_drift_and_unsafe_directories(self):
        with closing(sqlite3.connect(":memory:")) as source:
            source.row_factory = sqlite3.Row
            self.assertEqual([], policy_markers(source))
            source.execute("CREATE TABLE policy_change_staging(event_id TEXT, policy_path TEXT, stage_path TEXT, created_at TEXT, extra TEXT)")
            with self.assertRaises(StorageError):
                policy_markers(source)
            source.execute("DROP TABLE policy_change_staging")
            source.execute("CREATE VIEW policy_change_staging AS SELECT 'fake' AS event_id")
            with self.assertRaises(StorageError):
                policy_markers(source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual({}, policy_files(root))
            linked = root / "linked"
            linked.symlink_to(root, target_is_directory=True)
            for path in (linked, root / "absent"):
                with self.subTest(path=path), self.assertRaises(StorageError):
                    policy_files(path)
        for body in (b"null", b"[]", b"{", b'{"version":true}', b"[" * 2000 + b"]" * 2000):
            self.assertIsNone(policy_document(body))
        for options in ({"limit": True}, {"limit": 101}, {"after": None}):
            with self.assertRaises(ValueError):
                PolicyStagingStore(None).page(None, None, **options)

    def test_advisory_history_cannot_change_workflow_authority(self):
        prior = {"mission_id": "fixture", "project_id": "project", "goal": "goal", "state": "RUNNING",
                 "version": 4, "run_id": "run", "blocked_reason": None, "source_position": 20}
        body = prior | {"blocked_reason": "advisory", "prior_source_position": 20}
        replay_blocker(body, prior)
        for changed in ({"state": "CANCELLED"}, {"version": 5}, {"run_id": "new"}, {"project_id": "other"},
                        {"goal": "changed"}, {"mission_id": "other"}, {"prior_source_position": 19}, {"blocked_reason": {}}):
            with self.subTest(changed=changed), self.assertRaises(StorageError):
                replay_blocker(body | changed, prior)
        with self.assertRaises(StorageError):
            replay_blocker(body, None)

    def test_legacy_prompt_import_refuses_incomplete_or_changed_evidence(self):
        import hashlib
        import zlib
        from agentos.flight_recorder import FlightRecorder

        body = b"retained fixture"
        compressed = zlib.compress(body)
        row = {"digest": "sha256:" + hashlib.sha256(body).hexdigest(), "kind": "unknown.kind",
               "size": len(body), "compressed_size": len(compressed), "meta": '{ "exact": true }'}
        self.assertEqual(body.decode(), decode_artifact(row, compressed))
        for changed in ({"size": 0}, {"size": True}, {"size": 2**30}, {"digest": "../private"}, {"meta": "[]"}):
            with self.subTest(changed=changed), self.assertRaises(StorageError):
                decode_artifact(row | changed, compressed)
        for bad in (compressed[:-1], compressed + b"trailer", zlib.compress(b"x" * 100000)):
            with self.subTest(size=len(bad)), self.assertRaises(StorageError):
                decode_artifact(row | {"compressed_size": len(bad)}, bad)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorder = FlightRecorder(root)
            recorder.record("fixture", "fixture")
            recorder.close()
            for suffix in ("-wal", "-journal"):
                sidecar = root / ("artifacts.db" + suffix)
                sidecar.write_bytes(b"live")
                with self.assertRaises(StorageError), artifact_snapshot(root):
                    pass
                sidecar.unlink()
            with self.assertRaises(StorageError), artifact_snapshot(root):
                with closing(sqlite3.connect(root / "artifacts.db")) as source, source:
                    source.execute("UPDATE artifacts SET kind='changed'")
            with self.assertRaises(StorageError), artifact_snapshot(root):
                (root / "artifacts.db-wal").write_bytes(b"new writer")

    def test_admission_adoption_retains_identity_but_never_old_owner_authority(self):
        row = {"reservation_id": "reservation", "mission_id": "mission", "workflow_version": 42,
               "owner": "old-worker", "created_at": "original", "resolved_at": None, "run_id": "reserved-run"}
        binding = {"mission_id": "mission", "evidence_id": None, "run_evidence_present": False}
        held = admission_current("reservation", row, binding)
        self.assertEqual("reconciliation_required", held["status"])
        self.assertEqual("reserved-run", held["recorded_run_id"])
        self.assertEqual(42, held["workflow_version"])
        self.assertNotIn("owner", held)
        self.assertFalse(held["run_evidence_present"])
        for changed in ({"workflow_version": True}, {"workflow_version": -1}, {"workflow_version": 2**63},
                        {"reservation_id": ""}, {"owner": None}, {"extra": "ignored"}):
            with self.subTest(changed=changed), self.assertRaises(StorageError):
                validate_row("reservation", row | changed)
        for options in ({"limit": True}, {"limit": 101}, {"after": ["claim"]}):
            with self.assertRaises(ValueError):
                AdmissionHoldStore(None).page(None, None, **options)

    def test_process_history_cannot_become_a_live_handle(self):
        row = {"run_node_id": "pending", "supervisor_pid": 123, "run_dir": "/must/not/read",
               "status": "running", "created_at": "original", "updated_at": "original"}
        result = retained("process", row, graph_run_present=False, process_row_present=True)
        self.assertTrue(result["evidence_only"])
        self.assertEqual("running", result["recorded_status"])
        self.assertFalse(result["graph_run_present"])
        self.assertFalse({"status", "supervisor_pid", "run_dir"} & result.keys())
        for change in ({"supervisor_pid": True}, {"supervisor_pid": 2**63}, {"status": None}, {"extra": 0}):
            with self.subTest(change=change), self.assertRaises(StorageError):
                retained("process", row | change, graph_run_present=False, process_row_present=True)
        sample = {"run_node_id": "orphan", "output_bytes": None, "cpu_seconds": None,
                  "sampled_at": None, "window_deltas": "unknown legacy encoding"}
        self.assertIsNone(retained("idle_sample", sample, graph_run_present=False, process_row_present=False)["observed_at"])
        for value in (float("nan"), float("inf"), "1.0", True):
            with self.assertRaises(StorageError):
                retained("idle_sample", sample | {"cpu_seconds": value}, graph_run_present=False, process_row_present=False)
        for options in ({"limit": True}, {"limit": 101}, {"after": "run"}, {"after": ["run", ""]}):
            with self.assertRaises(ValueError):
                ProcessObservationStore(None).page(None, None, **options)

    def test_github_native_evidence_excludes_payloads_and_active_authority(self):
        source = {"repository_id": 42, "full_name": "org/repository", "installation_id": 9,
                  "active": 1, "delivery_id": "delivery"}
        retained = github_current("repositories", source)
        self.assertEqual(1, retained["recorded_active"])
        self.assertEqual("reconciliation_required", retained["status"])
        self.assertNotIn("active", retained)
        self.assertEqual(1, source["active"])
        self.assertEqual({"delivery_id": "id"}, github_current("deliveries", {"delivery_id": "id", "payload_json": b"private"}))
        for options in ({"after": -1}, {"after": True}, {"limit": 101}, {"limit": 0}):
            with self.assertRaises(ValueError):
                GitHubLedgerStore(None).repositories(None, None, **options)

    def test_imported_deferrals_keep_retry_intent_without_old_claim_authority(self):
        source = {"run_id": "run", "mission_id": "mission", "stage": "unknown-future-stage",
                  "not_before": 1700000000, "delegated_by": "owner decision", "claimed_at": 1699999999}
        held = deferral_row(source)
        self.assertEqual("reconciliation_required", held["status"])
        self.assertNotIn("claimed_at", held)
        self.assertEqual(1699999999, source["claimed_at"])
        for field in ("not_before", "delegated_by", "stage"):
            self.assertEqual(source[field], held[field])
        self.assertEqual(held, deferral_row(source | {"claimed_at": None}))
        for changed in ({"not_before": True}, {"claimed_at": 1.5}, {"claimed_at": 2**63},
                        {"stage": ""}, {"mission_id": None}, {"delegated_by": {}}, {"extra": 0}):
            with self.subTest(changed=changed), self.assertRaises(StorageError):
                deferral_row(source | changed)
        for options in ({"limit": True}, {"limit": 101}, {"after": "run"}, {"after": ["run", ""]}):
            with self.assertRaises(ValueError):
                DeferralStore(None).page(None, None, **options)

    def test_migration_coverage_reports_unknown_tables_without_reading_values(self):
        with closing(sqlite3.connect(":memory:")) as source:
            for table in TABLES:
                source.execute(f'CREATE TABLE "{table}"(id INTEGER PRIMARY KEY AUTOINCREMENT)')
            source.execute("CREATE TABLE private_credentials(secret TEXT)")
            source.execute("INSERT INTO private_credentials VALUES('must not be inventoried')")
            source.set_authorizer(lambda action, table, *args: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_READ and table == "private_credentials"
                                  else sqlite3.SQLITE_OK)
            report = coverage(source)
            self.assertEqual(["private_credentials"], report["unimported_tables"])
            self.assertEqual(["sqlite_sequence"], report["sqlite_internal_tables"])
            self.assertFalse(report["complete_migration"])
            self.assertNotIn("must not be inventoried", repr(report))
            source.execute("DROP TABLE conversations")
            with self.assertRaisesRegex(StorageError, "source_tables_missing: conversations"):
                coverage(source)

    def test_imported_conversation_preserves_time_and_absent_mission(self):
        row = {"conversation_root": "root", "mission_id": None, "updated_at": "2024-01-02T03:04:05.123456-07:00"}
        self.assertEqual({**row, "updated_at": "2024-01-02T10:04:05.123456+00:00"}, conversation_row(row))
        self.assertEqual("2024-01-02T03:04:05.123456-07:00", row["updated_at"])
        for changed in ({**row, "mission_id": ""}, {**row, "conversation_root": ""},
                        {**row, "updated_at": None}, {**row, "updated_at": "2024-01-02T03:04:05"},
                        {**row, "updated_at": "2024-01-02T03:04:05.1234567Z"}, {**row, "extra": True}):
            with self.subTest(changed=changed), self.assertRaises(StorageError):
                conversation_row(changed)

    def test_imported_workflow_version_is_an_explicit_single_baseline(self):
        check_version("mission.baseline", 42, None)
        check_version("mission.transitioned", 43, 42)
        for kind, version, prior in (("mission.baseline", 42, 42), ("mission.created", 42, None),
                                     ("mission.transitioned", 44, 42), ("mission.baseline", -1, None)):
            with self.assertRaises(StorageError):
                check_version(kind, version, prior)

    def test_imported_effects_preserve_outcomes_without_claim_authority(self):
        workspace, project = uuid4(), uuid4()
        row = {"effect_id": "old:0", "mission_id": "m", "ordinal": 0, "effect": "notify",
               "delivered_at": None, "failed_at": None, "attempt_count": 7, "receipt_id": None,
               "failure_receipt_id": None, "claim_owner": "old-server", "claim_version": 7, "lease_until": 9999999999}
        current = effect_state(workspace, row, project)
        self.assertEqual("ambiguous", current["state"])
        self.assertEqual(7, current["attempts"])
        self.assertIsNone(current["claim_token"])
        self.assertIsNone(current["lease_until"])
        self.assertEqual(current, effect_state(workspace, row, project))
        self.assertEqual("delivered", effect_state(workspace, {**row, "delivered_at": "recorded", "receipt_id": "receipt"}, project)["state"])
        self.assertEqual("failed", effect_state(workspace, {**row, "failed_at": "recorded", "failure_receipt_id": "receipt"}, project)["state"])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = BlobStore(self.root)

    def test_content_addressed_round_trip_and_duplicate(self):
        reference = self.store.put_json({"answer": [42]})
        self.assertEqual(reference, self.store.put_json({"answer": [42]}))
        self.assertEqual({"answer": [42]}, self.store.read_json(reference))
        self.assertEqual([reference["sha256"]], [p.name for p in self.root.iterdir()])
        self.assertEqual(0, self.store.path(reference["sha256"]).stat().st_mode & 0o077)

    def test_missing_and_corrupted_bytes_refuse(self):
        reference = self.store.put(b"evidence")
        target = self.store.path(reference["sha256"])
        target.write_bytes(b"modified")
        with self.assertRaisesRegex(StorageError, "digest_mismatch"):
            self.store.read(reference)
        with self.assertRaises(StorageError):
            self.store.put(b"evidence")
        target.unlink()
        with self.assertRaisesRegex(StorageError, "unavailable"):
            self.store.read(reference)

    def test_symlinks_and_special_files_refuse_without_blocking(self):
        reference = self.store.put(b"fixture")
        target = self.store.path(reference["sha256"])
        moved = self.root / "original"
        target.rename(moved)
        target.symlink_to(moved)
        with self.assertRaises(StorageError):
            self.store.read(reference)
        target.unlink()
        os.mkfifo(target, 0o600)
        with self.assertRaisesRegex(StorageError, "blob_invalid"):
            self.store.read(reference)

    def test_private_directory_and_strict_reference(self):
        self.root.chmod(0o755)
        with self.assertRaisesRegex(StorageError, "not_private"):
            BlobStore(self.root)
        self.root.chmod(0o700)
        with self.assertRaises(ValueError):
            self.store.path("../escape")
        with self.assertRaises(ValueError):
            self.store.read({"sha256": "0" * 64, "bytes": True})

    def test_scope_requires_explicit_uuid_identity(self):
        self.assertIsInstance(Scope(uuid4(), uuid4()).workspace, type(uuid4()))
        with self.assertRaises(ValueError):
            Scope("brian", "brian@example.com")

    def test_mission_goal_mismatch_refuses_before_opening_database(self):
        store = WorkflowStore(None)
        for payload in ({}, {"goal": "different"}, {"goal": None}, {"goal": 42}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "storage.mission_goal_mismatch"):
                    store.create(Scope(uuid4(), uuid4()), uuid4(),
                                 mission_id="test", goal="expected", key="test",
                                 mission_payload=payload)

    def test_legacy_queue_normalization_preserves_instant_and_interval(self):
        row = {"mission_id": "m", "entered_at": "2024-01-02T03:04:05.123456-07:00", "interval": 9}
        self.assertEqual({**row, "entered_at": "2024-01-02T10:04:05.123456+00:00"}, normalized(row))
        self.assertEqual("2024-01-02T03:04:05.123456-07:00", row["entered_at"])
        self.assertEqual({**row, "entered_at": None}, normalized({**row, "entered_at": None}))

    def test_legacy_queue_rejects_ambiguous_times_and_invalid_intervals(self):
        row = {"mission_id": "m", "entered_at": "2024-01-02T03:04:05Z", "interval": 1}
        for at in ("", "yesterday", "2024-01-02T03:04:05", "2024-01-02T03:04:05.1234567Z", "2024-02-31T03:04:05Z", 42):
            with self.subTest(at=at), self.assertRaises(StorageError):
                normalized({**row, "entered_at": at})
        for interval in (-1, 0, True, 1.5, 2**63):
            with self.subTest(interval=interval), self.assertRaises(StorageError):
                normalized({**row, "interval": interval})


class DiskReadinessTests(unittest.TestCase):
    def test_reports_floor_ceiling_and_eviction_warning(self):
        from unittest import mock
        from agentos.storage.runtime_health import disk_readiness, execution_disk_blocker
        # Test processes run with the floor disabled; this test pins the default.
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                'os.environ', {'AGENTOS_DISK_FLOOR_BYTES': str(10 * 1024 ** 3)}):
            root = Path(directory)
            usage = lambda _path: type('usage', (), {'free': 30 * 1024 ** 3})()
            quiet = disk_readiness(root, usage=usage, now=1_000_000)
            self.assertEqual((quiet['below_floor'], quiet['warnings']), (False, []))
            self.assertEqual(quiet['repository_index_cache']['evictions'], {'count': 0, 'bytes': 0, 'last_at': None})
            self.assertGreater(quiet['repository_index_cache']['ceiling_bytes'], 0)
            self.assertIsNone(execution_disk_blocker(root, usage=usage))
            (root / 'repository-index').mkdir()
            (root / 'repository-index' / 'evictions.json').write_text(
                '{"count": 2, "bytes": 1073741824, "last_at": 999000}')
            recent = disk_readiness(root, usage=usage, now=1_000_000)
            self.assertEqual(recent['repository_index_cache']['evictions']['count'], 2)
            self.assertEqual(len(recent['warnings']), 1)
            stale = disk_readiness(root, usage=usage, now=1_000_000 + 2 * 86400)
            self.assertEqual(stale['warnings'], [])
            low = lambda _path: type('usage', (), {'free': 2 * 1024 ** 3})()
            held = disk_readiness(root, usage=low, now=1_000_000 + 2 * 86400)
            self.assertTrue(held['below_floor'])
            self.assertEqual(held['warnings'], ['free disk 2.0 GiB is below the 10 GiB execution floor'])
            self.assertEqual(execution_disk_blocker(root, usage=low),
                             'queued: disk below floor (2.0 GiB free < 10 GiB)')

    def test_missing_state_root_reports_its_volume(self):
        """A state root that does not exist yet must not crash readiness:
        postgres_service_jobs_proof died with FileNotFoundError on
        runtime-state (2026-09-16). The real disk usage of the nearest
        existing ancestor answers."""
        from agentos.storage.runtime_health import disk_readiness, execution_disk_blocker
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'runtime-state' / 'nested'
            seen = []
            usage = lambda path: seen.append(Path(path)) or type('usage', (), {'free': 30 * 1024 ** 3})()
            report = disk_readiness(root, usage=usage, now=1_000_000)
            self.assertEqual(seen, [Path(directory)])
            self.assertEqual((report['below_floor'], report['warnings']), (False, []))
            self.assertIsNone(execution_disk_blocker(root, usage=usage))

    def test_floor_override_for_one_host(self):
        """AGENTOS_DISK_FLOOR_BYTES sets the floor for one host; 0 disables it
        (gate shards and proof processes), an unreadable value keeps the
        default, and a negative value is unreadable."""
        from unittest import mock
        from agentos.deploy import DISK_FLOOR_BYTES as default
        from agentos.storage.runtime_health import disk_floor_bytes, execution_disk_blocker
        low = lambda _path: type('usage', (), {'free': 2 * 1024 ** 3})()
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict('os.environ', {'AGENTOS_DISK_FLOOR_BYTES': '0'}):
                self.assertEqual(disk_floor_bytes(), 0)
                self.assertIsNone(execution_disk_blocker(directory, usage=low))
            with mock.patch.dict('os.environ', {'AGENTOS_DISK_FLOOR_BYTES': str(1024 ** 3)}):
                self.assertIsNone(execution_disk_blocker(directory, usage=low))
            for raw in ('ten', '-1', ''):
                with mock.patch.dict('os.environ', {'AGENTOS_DISK_FLOOR_BYTES': raw}):
                    self.assertEqual(disk_floor_bytes(), default)


class DisposableClusterOptionsTest(unittest.TestCase):
    """Proof clusters hold disposable data: they must not fsync on the disk
    the live database shares (a deploy gate's parallel proofs stalled live
    statements past their budget, 2026-09-14)."""

    def test_cluster_starts_without_crash_durability(self):
        from contextlib import nullcontext
        import shutil
        import sys
        import types
        from unittest import mock
        from agentos.storage import disposable_cluster
        # The driver package is not part of this hermetic lane: supply the
        # one conninfo helper the fixture imports.
        conninfo = types.ModuleType("psycopg.conninfo")
        conninfo.make_conninfo = lambda **kw: " ".join(f"{k}={v}" for k, v in kw.items())
        driver = types.ModuleType("psycopg")
        driver.conninfo = conninfo
        for failed_stop in (False, True):
            commands = []
            def command(argv):
                argv = [str(a) for a in argv]
                commands.append(argv)
                if "start" in argv:
                    (Path(argv[argv.index("-D") + 1]) / "postmaster.pid").touch()
                if "stop" in argv and failed_stop:
                    raise disposable_cluster.StorageError("fixture.stop_failed")
            with self.subTest(failed_stop=failed_stop), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.dict("os.environ", {"TMPDIR": directory}), \
                    mock.patch.object(tempfile, "tempdir", None), \
                    mock.patch.dict(sys.modules, {"psycopg": driver, "psycopg.conninfo": conninfo}), \
                    mock.patch.object(disposable_cluster, "command", side_effect=command), \
                    mock.patch.object(disposable_cluster, "reap_orphans", return_value=[]):
                expected = self.assertRaisesRegex(disposable_cluster.StorageError, "fixture.stop_failed") if failed_stop else nullcontext()
                with expected:
                    with disposable_cluster.disposable_postgres(Path("/bin")) as dsn:
                        root = Path(dsn.split()[0].removeprefix("host="))
                        self.addCleanup(shutil.rmtree, root, True)
                        data = Path(commands[0][commands[0].index("-D") + 1])
                        self.assertEqual(root.parent, Path("/tmp").resolve())
                        self.assertEqual(data.parent, Path(directory).resolve())
                        self.assertTrue(root.exists() and data.exists())
                self.assertEqual(root.exists(), failed_stop)
                self.assertEqual(data.exists(), failed_stop)
                start = next(argv for argv in commands if "start" in argv)
                options = start[start.index("-o") + 1]
                for setting in ("-c fsync=off", "-c synchronous_commit=off", "-c full_page_writes=off", "-h ''"):
                    self.assertIn(setting, options)
                self.assertTrue(commands[0][0].endswith("initdb"))


class DisposableClusterReaperTest(unittest.TestCase):
    """2026-11-26: twelve proof clusters ran idle for days after their test
    processes were killed. The next disposable cluster stops them."""

    def setUp(self):
        import json
        from agentos.storage import disposable_cluster
        self.cluster = disposable_cluster
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.parent = Path(directory.name)
        self.json = json

    def leftover(self, name, *, pid, owner=True, running=True):
        root = self.parent / f"aos-pg-{name}"
        data = self.parent / f"aos-pg-data-{name}"
        root.mkdir()
        data.mkdir()
        if running:
            (data / "postmaster.pid").touch()
        if owner:
            (root / self.cluster.OWNER).write_text(self.json.dumps({"pid": pid, "data": str(data)}))
        return root, data

    def reap(self, *, stop_fails=False, alive=()):
        from unittest import mock
        stopped = []

        def command(argv):
            stopped.append(str(argv[argv.index("-D") + 1]))
            if stop_fails:
                raise self.cluster.StorageError("fixture.stop_failed")
        with mock.patch.object(self.cluster, "command", side_effect=command), \
                mock.patch.object(self.cluster, "_alive", side_effect=lambda pid: pid in alive):
            removed = self.cluster.reap_orphans(Path("/bin"), now=time.time() + 3600, parent=self.parent)
        return removed, stopped

    def test_a_cluster_whose_owner_died_is_stopped_and_removed(self):
        root, data = self.leftover("dead", pid=111)
        removed, stopped = self.reap()
        self.assertEqual((removed, stopped), ([root], [str(data)]))
        self.assertFalse(root.exists() or data.exists())

    def test_live_young_or_unowned_clusters_are_left_alone(self):
        live = self.leftover("live", pid=222)
        unowned = self.leftover("unowned", pid=333, owner=False)
        self.assertEqual(self.reap(alive={222}), ([], []))
        young = self.leftover("young", pid=444)
        from unittest import mock
        with mock.patch.object(self.cluster, "_alive", return_value=False), \
                mock.patch.object(self.cluster, "command") as command:
            self.assertEqual(self.cluster.reap_orphans(Path("/bin"), now=time.time(), parent=self.parent), [])
        command.assert_not_called()
        for root, data in (live, unowned, young):
            self.assertTrue(root.exists() and data.exists())

    def test_a_cluster_that_will_not_stop_is_kept_for_diagnosis(self):
        root, data = self.leftover("stuck", pid=555)
        removed, stopped = self.reap(stop_fails=True)
        self.assertEqual((removed, stopped), ([], [str(data)]))
        self.assertTrue(root.exists() and data.exists())

    def test_a_stopped_leftover_is_removed_without_a_stop(self):
        root, data = self.leftover("stopped", pid=666, running=False)
        self.assertEqual(self.reap(), ([root], []))
        self.assertFalse(root.exists() or data.exists())


class _Clock:
    """Fake monotonic clock. Sleep advances it and stops a runaway retry."""

    def __init__(self, limit):
        self.now = 0.0
        self.sleeps = []
        self.limit = limit

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.now >= self.limit:
            raise AssertionError("lock-wait retry ran past its limit")


class PlanningLeaseContentionTest(unittest.TestCase):
    """A commit-order lock wait must not turn a live planning claim into an unknown outcome."""

    def setUp(self):
        from agentos.storage.planning_worker import PlanningWorker, _LOCK_WAIT_BACKOFF_SECONDS
        self.PlanningWorker = PlanningWorker
        self.backoff = _LOCK_WAIT_BACKOFF_SECONDS
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def error(self, name, *, lock_wait):
        text = "canceling statement due to statement timeout"
        if lock_wait:
            text += ' while locking tuple in relation "journal_heads"'
        error = type(name, (Exception,), {})(text)
        if lock_wait:
            error.agentos_commit_order_busy = True
        return error

    def lease(self, seconds=300):
        from agentos.storage.planning_worker import _WorkerLease
        from unittest import mock
        attempt = mock.Mock()
        attempt.token = "token-1"
        stream = Path(self.temporary.name) / "missing.jsonl"
        return _WorkerLease(attempt, stream, seconds), attempt

    def pulse(self, lease):
        """Record a pulse failure the way the lease thread does."""
        try:
            lease._pulse()
        except Exception as exc:
            lease.lost = exc
            raise

    def worker(self, *, lease_seconds=300):
        from unittest import mock
        calls = []

        def handler(graph, request, job_id, stream):
            calls.append(job_id)
            return {"published": True}

        root = Path(self.temporary.name) / "streams"
        worker = self.PlanningWorker(
            mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock(),
            handlers={"plan": handler}, stream_root=root, lease_seconds=lease_seconds)
        worker.jobs = mock.Mock()
        worker.jobs.get.return_value = {"kind": "plan", "id": "job-1"}
        worker.handler_calls = calls
        return worker

    def run_claimed(self, worker, attempt, clock=None):
        from contextlib import ExitStack
        from unittest import mock
        claimed = {"token": "token-1", "request": {"idea_id": "idea-1"}, "attempt": 1}
        with ExitStack() as stack:
            stack.enter_context(mock.patch(
                "agentos.storage.planning_worker.PlanningAttempt", return_value=attempt))
            stack.enter_context(mock.patch("agentos.storage.planning_worker._WorkerLease"))
            if clock is not None:
                stack.enter_context(mock.patch(
                    "agentos.storage.planning_worker.time.monotonic", clock.monotonic))
                stack.enter_context(mock.patch(
                    "agentos.storage.planning_worker.time.sleep", clock.sleep))
            return worker._run_claimed("job-1", claimed)

    def assert_retried_once(self, worker, attempt):
        """One lock wait, then the handler result is committed."""
        clock = self.clock(worker.lease_seconds)
        result = self.run_claimed(worker, attempt, clock)
        self.assertEqual(result, {"published": True})
        self.assertEqual(worker.handler_calls, ["job-1"])
        self.assertEqual(attempt.renew.call_count, 2)
        self.assertEqual(clock.sleeps, [self.backoff])

    def clock(self, lease_seconds):
        return _Clock(lease_seconds / 2 + self.backoff)

    def test_lock_wait_cancel_once_keeps_the_job_running(self):
        from agentos.storage.database import commit_order_busy
        lease, attempt = self.lease()
        cancel = self.error("QueryCanceled", lock_wait=True)
        self.assertTrue(commit_order_busy(cancel))
        attempt.renew.side_effect = [cancel, {"version": 2}]
        opened = lease.renewed_at
        self.pulse(lease)
        lease.check()
        self.assertIsNone(lease.lost)
        self.assertEqual(lease.renewed_at, opened)
        self.pulse(lease)
        lease.check()
        self.assertGreater(lease.renewed_at, opened)
        self.assertEqual(attempt.renew.call_count, 2)

    def test_repeated_lock_wait_cancels_propagate_after_half_the_lease(self):
        lease, attempt = self.lease()
        cancel = self.error("QueryCanceled", lock_wait=True)
        attempt.renew.side_effect = cancel
        lease.renewed_at = time.monotonic() - (lease.seconds / 2) + 1
        self.pulse(lease)
        self.pulse(lease)
        lease.check()
        self.assertEqual(attempt.renew.call_count, 2)
        lease.renewed_at = time.monotonic() - (lease.seconds / 2)
        with self.assertRaises(type(cancel)) as caught:
            self.pulse(lease)
        self.assertIs(caught.exception, cancel)
        with self.assertRaises(type(cancel)):
            lease.check()

    def test_unrelated_query_cancel_propagates_inside_the_lease_window(self):
        from agentos.storage.database import commit_order_busy
        lease, attempt = self.lease()
        cancel = self.error("QueryCanceled", lock_wait=False)
        self.assertFalse(commit_order_busy(cancel))
        attempt.renew.side_effect = cancel
        with self.assertRaises(type(cancel)) as caught:
            self.pulse(lease)
        self.assertIs(caught.exception, cancel)
        self.assertEqual(attempt.renew.call_count, 1)
        with self.assertRaises(type(cancel)):
            lease.check()

    def test_short_writer_conflicts_still_wait_inside_the_lease_window(self):
        for name in ("LockNotAvailable", "SerializationFailure"):
            with self.subTest(name=name):
                lease, attempt = self.lease()
                conflict = self.error(name, lock_wait=False)
                attempt.renew.side_effect = [conflict, {"version": 2}]
                self.pulse(lease)
                lease.check()
                self.pulse(lease)
                self.assertEqual(attempt.renew.call_count, 2)
                self.assertIsNone(lease.lost)

    def test_final_renewal_lock_wait_finishes_with_the_result(self):
        from unittest import mock
        worker = self.worker()
        attempt = mock.Mock()
        cancel = self.error("QueryCanceled", lock_wait=True)
        attempt.renew.side_effect = [cancel, {"version": 2}]
        self.assert_retried_once(worker, attempt)
        worker.jobs.finish.assert_called_once_with(
            worker.scope, worker.project, "job-1", "token-1",
            result={"published": True}, stream=None)

    def test_final_finish_lock_wait_retries_with_the_same_result(self):
        from unittest import mock
        worker = self.worker()
        attempt = mock.Mock()
        attempt.renew.return_value = {"version": 2}
        cancel = self.error("QueryCanceled", lock_wait=True)
        worker.jobs.finish.side_effect = [cancel, None]
        self.assert_retried_once(worker, attempt)
        self.assertEqual(worker.jobs.finish.call_count, 2)
        for call in worker.jobs.finish.call_args_list:
            self.assertEqual(call.kwargs["result"], {"published": True})
            self.assertNotIn("error_code", call.kwargs)

    def test_lock_waits_past_half_the_lease_record_an_unknown_outcome(self):
        from unittest import mock
        worker = self.worker(lease_seconds=1)
        attempt = mock.Mock()
        cancel = self.error("QueryCanceled", lock_wait=True)
        attempt.renew.side_effect = cancel
        clock = self.clock(worker.lease_seconds)
        with self.assertRaises(type(cancel)) as caught:
            self.run_claimed(worker, attempt, clock)
        self.assertIs(caught.exception, cancel)
        self.assertEqual(worker.handler_calls, ["job-1"])
        self.assertGreater(attempt.renew.call_count, 1)
        half = worker.lease_seconds / 2
        self.assertGreaterEqual(clock.now, half)
        self.assertLess(clock.now, half + self.backoff)
        worker.jobs.finish.assert_called_once()
        self.assertEqual(worker.jobs.finish.call_args.kwargs["error_code"], "worker_outcome_unknown")
        self.assertNotIn("result", worker.jobs.finish.call_args.kwargs)

    def test_job_lease_lost_is_not_retried(self):
        from unittest import mock
        from agentos.storage.database import StorageError
        for code in ("storage.job_lease_lost", "storage.job_result_conflict"):
            with self.subTest(code=code):
                worker = self.worker()
                attempt = mock.Mock()
                attempt.renew.side_effect = StorageError(code)
                clock = self.clock(worker.lease_seconds)
                with self.assertRaises(StorageError) as caught:
                    self.run_claimed(worker, attempt, clock)
                self.assertEqual(str(caught.exception), code)
                self.assertEqual(attempt.renew.call_count, 1)
                self.assertEqual(clock.sleeps, [])
                self.assertEqual(worker.handler_calls, ["job-1"])
                worker.jobs.finish.assert_called_once()
                self.assertEqual(
                    worker.jobs.finish.call_args.kwargs["error_code"], "worker_outcome_unknown")
                self.assertNotIn("result", worker.jobs.finish.call_args.kwargs)

    def test_finish_lease_loss_is_not_retried(self):
        from unittest import mock
        from agentos.storage.database import StorageError
        worker = self.worker()
        attempt = mock.Mock()
        attempt.renew.return_value = {"version": 2}
        calls = []

        def finish(*args, **kwargs):
            calls.append(kwargs)
            if "result" in kwargs:
                raise StorageError("storage.job_lease_lost")

        worker.jobs.finish.side_effect = finish
        clock = self.clock(worker.lease_seconds)
        with self.assertRaises(StorageError) as caught:
            self.run_claimed(worker, attempt, clock)
        self.assertEqual(str(caught.exception), "storage.job_lease_lost")
        self.assertEqual(attempt.renew.call_count, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(sum(1 for kwargs in calls if "result" in kwargs), 1)
        self.assertEqual(calls[-1]["error_code"], "worker_outcome_unknown")

    def test_unrelated_cancel_on_the_final_renewal_is_not_retried(self):
        from unittest import mock
        worker = self.worker()
        attempt = mock.Mock()
        cancel = self.error("QueryCanceled", lock_wait=False)
        attempt.renew.side_effect = cancel
        clock = self.clock(worker.lease_seconds)
        with self.assertRaises(type(cancel)):
            self.run_claimed(worker, attempt, clock)
        self.assertEqual(attempt.renew.call_count, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(worker.handler_calls, ["job-1"])
        self.assertEqual(worker.jobs.finish.call_args.kwargs["error_code"], "worker_outcome_unknown")


class NoRunClaimSettlementTest(unittest.TestCase):
    """Exercise settlement SQL without sockets; PostgreSQL owns authorization proof."""

    def setUp(self):
        class Connection(sqlite3.Connection):
            def execute(self, query, parameters=()):
                query = query.replace("%s", "?").replace("::text", "").replace("::bigint", "").replace("::uuid", "")
                return super().execute(query, tuple(str(value) if isinstance(value, UUID) else value
                                                    for value in parameters))

        self.conn = sqlite3.connect(":memory:", factory=Connection)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = lambda cursor, row: dict(zip((column[0] for column in cursor.description), row))
        self.conn.create_function("clock_timestamp", 0, lambda: 100)
        self.conn.executescript("""
            CREATE TABLE capacity_claims(workspace_id,project_id,reservation_id,mission_id,host_id,principal_id,
                epoch,status,version,token,lease_until,source_position);
            CREATE TABLE launch_reservations(workspace_id,project_id,host_id,reservation_id,mission_id,workflow_version,
                owner,run_id,epoch,status,version DEFAULT 0,created_at,resolved_at,source_position);
            CREATE TABLE missions(workspace_id,project_id,id,state,run_id,version);
            CREATE TABLE admission_holds(workspace_id,project_id,mission_id);
            CREATE TABLE journal_heads(workspace_id,position);
            CREATE TABLE graph_nodes(workspace_id,project_id,id);
            CREATE TABLE process_registry(workspace_id,project_id,run_node_id,host_id,status,epoch,version);
            CREATE TABLE process_registry_fences(workspace_id,project_id,epoch);
            CREATE TABLE journal(workspace_id,project_id,stream,version,kind,body);
        """)
        # neighbors: no Program revision proposes these Builds (launch asks).
        graph = SimpleNamespace(database=mock.Mock(), scope=Scope(uuid4(), uuid4()), project=uuid4(),
                                neighbors=lambda *args, **kwargs: [])
        self.store = object.__new__(CapacityStore)
        self.store.graph, self.store.host = graph, "host"
        self.reservations = object.__new__(LaunchReservationStore)
        self.reservations.graph, self.reservations.host, self.reservations.epoch = graph, "host", 3
        self.store.reservations = self.reservations

        @contextmanager
        def transaction(*args, **kwargs):
            with self.conn:
                yield self.conn

        self.enterContext(mock.patch.object(self.store, "_access", transaction))
        self.enterContext(mock.patch.object(self.reservations, "_access", transaction))
        self.enterContext(mock.patch("agentos.storage.database.writer_snapshot", transaction))
        self.enterContext(mock.patch("agentos.storage.launch_reservations.epoch", return_value=3))
        for module in (capacity_recovery, launch_recovery):
            self.enterContext(mock.patch.object(module, "complete_rows", lambda conn, query, parameters: conn.execute(query, parameters)))
        self.journal = self.enterContext(mock.patch("agentos.storage.capacity_history.append", return_value=99))
        self.launches = self.enterContext(mock.patch("agentos.storage.launch_reservations.append", return_value=98))
        self.events = self.enterContext(mock.patch.object(capacity_recovery, "GraphStore")).return_value
        self.events.put_node.return_value.id = "event"
        self.events.conn, self.events.scope, self.events.project = self.conn, graph.scope, graph.project
        self.stopped = self.enterContext(mock.patch.object(self.store, "reconcile_stopped", return_value={"receipt_id": "receipt"}))

    def claim(self, name="cancelled", *, state="CANCELLED", status="reconciliation_required", run=None, version=2,
              process=None, process_host="host", process_epoch=0, lease_until=200):
        graph = self.store.graph
        scope = (graph.scope.workspace, graph.project)
        self.conn.execute("INSERT INTO capacity_claims VALUES(%s,%s,%s,%s,'host',%s,3,%s,2,'token',%s,0)",
                          (*scope, name, name, graph.scope.principal, status, lease_until))
        self.conn.execute("INSERT INTO launch_reservations(workspace_id,project_id,host_id,reservation_id,mission_id,"
                          "workflow_version,owner,run_id,epoch,status,version) VALUES(%s,%s,'host',%s,%s,1,'fixture',%s,3,'reserved',0)",
                          (*scope, name, name, f"run-{name}"))
        self.conn.execute("INSERT INTO missions VALUES(%s,%s,%s,%s,%s,%s)", (*scope, name, state, run, version))
        if process:
            self.conn.execute("INSERT INTO process_registry VALUES(%s,%s,%s,%s,%s,%s,1)",
                              (*scope, f"run-{name}", process_host, process, process_epoch))

    def sweep(self):
        return launch_recovery.settle_stopped(SimpleNamespace(capacity_store=self.store))

    def test_cancelled_no_run_releases_with_event_and_capacity_journal(self):
        self.claim()
        findings = self.sweep()
        self.assertEqual([(row["reservation_id"], row["reason"], row["event_id"]) for row in findings],
                         [("cancelled", "no_run_recorded", "event")])
        claim = self.conn.execute("SELECT * FROM capacity_claims").fetchone()
        self.assertEqual((claim["status"], claim["version"], claim["token"], claim["lease_until"], claim["source_position"]),
                         ("released", 3, None, None, 99))
        self.assertEqual(self.journal.call_args.kwargs, {"stream": "capacity:cancelled", "version": 3,
            "kind": "capacity.changed", "payload": {key: value for key, value in claim.items()
                                                     if key not in ("workspace_id", "source_position")}})
        self.assertEqual(self.events.put_node.call_args.args[:2], ("Event", {"kind": "capacity.no_run_released",
            "reservation_id": "cancelled", "mission": "cancelled", "run": "run-cancelled", "reason": "no_run_recorded"}))
        self.events.put_edge.assert_called_once_with("cancelled", "event", "produced")
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.journal.call_count, 1)

    def test_stopped_process_is_owned_by_reconcile_stopped(self):
        self.claim(run="run-cancelled", process="stopped")
        self.assertEqual(capacity_recovery.no_run_claims(self.store, self.conn), [])
        self.assertEqual(self.sweep()[0]["action"], "capacity_reconciled")
        self.stopped.assert_called_once_with("cancelled", expected_version=2)
        self.journal.assert_not_called()
        self.events.put_node.assert_not_called()

    def test_approved_without_current_run_releases_at_same_workflow_version(self):
        self.claim("approved", state="APPROVED", version=1)
        findings = self.sweep()
        self.assertEqual([(row["reservation_id"], row["action"]) for row in findings],
                         [("approved", "capacity_no_run_released")])
        self.assertEqual(self.conn.execute("SELECT status FROM capacity_claims").fetchone()["status"], "released")
        self.assertEqual(self.events.put_node.call_args.args[:2], ("Event", {"kind": "capacity.no_run_released",
            "reservation_id": "approved", "mission": "approved", "run": "run-approved", "reason": "no_run_recorded"}))
        self.events.put_edge.assert_called_once_with("approved", "event", "produced")

    def test_no_run_release_aborts_reservation_so_a_later_version_reserves(self):
        # A Build whose first dispatch was cut by a restart: its version-1 identity is
        # settled with the slot, so the approved version-2 workflow can launch again.
        from agentos.storage.process_registry import snapshot

        self.claim("restarted", state="APPROVED", version=2)
        self.assertEqual([(row["reservation_id"], row["action"]) for row in self.sweep()],
                         [("restarted", "capacity_no_run_released")])
        self.assertEqual(self.conn.execute("SELECT status FROM capacity_claims").fetchone()["status"], "released")
        aborted = self.conn.execute("SELECT * FROM launch_reservations").fetchone()
        self.assertEqual((aborted["status"], aborted["version"], aborted["source_position"]), ("aborted", 1, 98))
        self.launches.assert_called_once()
        self.assertEqual(self.launches.call_args.kwargs, {"stream": "launch:restarted", "version": 1,
                                                          "kind": "launch.aborted", "payload": snapshot(aborted)})
        row, created = self.reservations.reserve("restarted", 2, owner="fixture")
        self.assertTrue(created)
        self.assertNotEqual(row["reservation_id"], "restarted")
        self.assertEqual((row["mission_id"], row["workflow_version"], row["status"]), ("restarted", 2, "reserved"))
        self.assertEqual(self.launches.call_args.kwargs["kind"], "launch.reserved")

    def test_no_run_release_leaves_a_resolved_reservation_resolved(self):
        self.claim("resolved")
        self.conn.execute("UPDATE launch_reservations SET status='resolved'")
        result = capacity_recovery.release_no_run(self.store, "resolved", expected_version=2)
        self.assertEqual((result["status"], result["event_id"], result["reservation_aborted"]), ("released", "event", False))
        reservation = self.conn.execute("SELECT status,version FROM launch_reservations").fetchone()
        self.assertEqual((reservation["status"], reservation["version"]), ("resolved", 0))
        self.launches.assert_not_called()

    def test_claim_released_outside_no_run_release_keeps_its_reservation(self):
        # The release_unused shape: the claim is released but its reservation is not settled,
        # so a later workflow version still needs reconciliation before it can reserve.
        self.claim("unused", state="APPROVED", version=2, status="released")
        self.assertEqual(self.sweep(), [])
        with self.assertRaisesRegex(StorageError, "storage.launch_reconciliation_required"):
            self.reservations.reserve("unused", 2, owner="fixture")
        reservation = self.conn.execute("SELECT status,version FROM launch_reservations").fetchone()
        self.assertEqual((reservation["status"], reservation["version"]), ("reserved", 0))
        self.launches.assert_not_called()

    def test_expired_dispatch_lease_without_a_run_is_released_on_the_sweep(self):
        # The 2026-10-27 01M5Z5FJ55 shape: a self-release restarted the core between the
        # claim and the Run record; the dispatched claim held the engine slot until cancelled.
        self.claim("stranded", state="APPROVED", version=1, status="dispatched", lease_until=50)
        self.claim("never-begun", state="APPROVED", version=1, status="reserved", lease_until=50)
        self.claim("live", state="APPROVED", version=1, status="dispatched")
        findings = self.sweep()
        self.assertEqual([(row["reservation_id"], row["action"], row["reason"]) for row in findings],
                         [("never-begun", "capacity_no_run_released", "no_run_recorded"),
                          ("stranded", "capacity_no_run_released", "no_run_recorded")])
        rows = {row["reservation_id"]: row for row in self.conn.execute("SELECT * FROM capacity_claims")}
        for name in ("stranded", "never-begun"):
            self.assertEqual((rows[name]["status"], rows[name]["version"], rows[name]["token"], rows[name]["lease_until"]),
                             ("released", 4, None, None))
        self.assertEqual((rows["live"]["status"], rows["live"]["version"], rows["live"]["token"], rows["live"]["lease_until"]),
                         ("dispatched", 2, "token", 200))
        # Expiry is journaled before the release, so the history shows why the claim was releasable.
        self.assertEqual([call.kwargs["payload"]["status"] for call in self.journal.call_args_list],
                         ["reconciliation_required", "reconciliation_required", "released", "released"])
        self.assertEqual(self.events.put_node.call_count, 2)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.journal.call_count, 4)

    def test_expired_dispatch_lease_with_a_recorded_process_is_retained(self):
        self.claim("recorded", state="APPROVED", version=1, status="dispatched", lease_until=50, process="lost")
        self.assertEqual(self.sweep(), [])
        claim = self.conn.execute("SELECT status,token,lease_until FROM capacity_claims").fetchone()
        self.assertEqual((claim["status"], claim["token"], claim["lease_until"]), ("reconciliation_required", None, None))
        self.assertEqual(self.journal.call_count, 1)
        self.events.put_node.assert_not_called()
        self.stopped.assert_not_called()

    def test_running_mission_with_its_process_is_untouched(self):
        self.claim("running", state="RUNNING", run="run-running", process="running")
        before = list(self.conn.execute("SELECT * FROM capacity_claims"))
        self.assertEqual(self.sweep(), [])
        self.assertEqual(list(self.conn.execute("SELECT * FROM capacity_claims")), before)
        self.journal.assert_not_called()
        self.events.put_node.assert_not_called()
        self.stopped.assert_not_called()

    def test_predicate_preserves_live_dispatched_and_all_recorded_processes(self):
        eligible = {"CANCELLED", "FAILED", "MERGED", "ALREADY_SATISFIED", "retry", "same-version"}
        for state in sorted(eligible - {"retry", "same-version"}):
            self.claim(state, state=state)
        self.claim("retry", state="APPROVED", run="previous-run")
        self.claim("same-version", state="APPROVED", version=1)
        self.claim("current-run", run="run-current-run")
        self.claim("live", state="APPROVED", version=1, status="dispatched")
        self.claim("dispatched", status="dispatched")
        self.claim("reserved", status="reserved")
        self.claim("released", status="released")
        for state in ("DRAFT", "PLANNING", "SPEC_READY", "RUNNING", "VERIFYING", "REVIEWING"):
            self.claim(state, state=state)
        for status in ("running", "stopped", "finished", "lost", "reconciliation_required"):
            self.claim(f"process-{status}", process=status, process_host="other-host", process_epoch=8)
        before = list(self.conn.execute("SELECT * FROM capacity_claims WHERE reservation_id='live'"))
        findings = self.sweep()
        self.assertEqual({row["reservation_id"] for row in findings}, eligible)
        self.assertEqual(list(self.conn.execute("SELECT * FROM capacity_claims WHERE reservation_id='live'")), before)
        self.stopped.assert_not_called()

    def test_write_rechecks_process_workflow_and_claim_version(self):
        for change in ("process", "workflow", "claim"):
            with self.subTest(change=change):
                self.claim(change)
                observed, = capacity_recovery.no_run_claims(self.store, self.conn, reservation_id=change)
                if change == "process":
                    graph = self.store.graph
                    self.conn.execute("INSERT INTO process_registry VALUES(%s,%s,%s,'other','stopped',0,1)",
                                      (graph.scope.workspace, graph.project, f"run-{change}"))
                elif change == "workflow":
                    self.conn.execute("UPDATE missions SET state='RUNNING' WHERE id=%s", (change,))
                else:
                    self.conn.execute("UPDATE capacity_claims SET version=version+1 WHERE reservation_id=%s", (change,))
                with self.assertRaisesRegex(StorageError, "storage.capacity_no_run_unavailable"):
                    capacity_recovery.release_no_run(self.store, change, expected_version=observed["claim_version"])
        self.journal.assert_not_called()
        self.events.put_node.assert_not_called()

    def test_interrupted_retry_launch_without_its_run_is_released(self):
        # A retried launch cut by QueryCanceled before its Run was written: the
        # Build stays RECOVERY_REQUIRED on its earlier Run and the claim is held.
        from agentos.storage.process_registry import snapshot

        self.claim("retried", state="RECOVERY_REQUIRED", run="earlier-run")
        findings = self.sweep()
        self.assertEqual([(row["reservation_id"], row["action"], row["reason"], row["event_id"]) for row in findings],
                         [("retried", "capacity_no_run_released", "no_run_recorded", "event")])
        self.assertEqual(self.conn.execute("SELECT status FROM capacity_claims").fetchone()["status"], "released")
        self.assertEqual(self.events.put_node.call_args.args[:2], ("Event", {"kind": "capacity.no_run_released",
            "reservation_id": "retried", "mission": "retried", "run": "run-retried", "reason": "no_run_recorded"}))
        self.events.put_edge.assert_called_once_with("retried", "event", "produced")
        aborted = self.conn.execute("SELECT * FROM launch_reservations").fetchone()
        self.assertEqual((aborted["status"], aborted["version"]), ("aborted", 1))
        self.assertEqual(self.launches.call_args.kwargs, {"stream": "launch:retried", "version": 1,
                                                          "kind": "launch.aborted", "payload": snapshot(aborted)})
        self.assertEqual(self.sweep(), [])

    def retried(self, name, **claim):
        """The retry_run claim whose APPROVED transition this reservation launched."""
        graph = self.store.graph
        body = json.dumps({"payload": {"detail": {"recovery_receipt_id": "claim"}}}).encode()
        self.conn.execute("INSERT INTO journal VALUES(%s,%s,%s,1,'mission.transitioned',%s)",
                          (graph.scope.workspace, graph.project, f"mission:{name}", body))
        self.events.require.return_value = SimpleNamespace(id="claim", type="Receipt", payload={
            "effect": "restart_recovery", "action": "retry_run", "mission": name, "run": "earlier-run",
            "host": "host", "epoch": 3, "workflow_version": 0, **claim})

    def test_interrupted_retry_launch_release_settles_its_retry_claim(self):
        self.claim("retried", state="RECOVERY_REQUIRED", run="earlier-run", version=3)
        self.retried("retried")
        self.assertEqual([row["action"] for row in self.sweep()], ["capacity_no_run_released"])
        self.events.require.assert_called_once_with("claim")
        self.assertEqual(self.events.put_node.call_args.args[:2], ("Receipt", {
            "effect": "restart_recovery_result", "claim_id": "claim", "mission": "retried", "run": "earlier-run",
            "current_run": "earlier-run", "state": "RECOVERY_REQUIRED", "workflow_version": 3, "epoch": 3,
            "capacity_no_run_event_id": "event"}))
        self.assertEqual(self.events.put_edge.call_args_list, [mock.call("retried", "event", "produced"),
                                                               mock.call("event", "claim", "receipt_of")])
        self.assertEqual(self.conn.execute("SELECT status FROM capacity_claims").fetchone()["status"], "released")

    def test_interrupted_retry_launch_with_a_mismatched_retry_claim_is_kept(self):
        self.claim("mismatched", state="RECOVERY_REQUIRED", run="earlier-run", version=3)
        self.retried("mismatched", run="another-run")
        self.assertEqual([(row["action"], row["reason"]) for row in self.sweep()],
                         [("reconciliation_required", "storage.capacity_no_run_retry_binding_mismatch")])
        self.journal.assert_not_called()

    def test_interrupted_retry_launch_owned_by_a_run_is_kept(self):
        graph = self.store.graph
        self.claim("recorded", state="RECOVERY_REQUIRED", run="earlier-run", process="lost")
        self.claim("current", state="RECOVERY_REQUIRED", run="run-current")
        self.claim("written", state="RECOVERY_REQUIRED", run="earlier-run")
        self.conn.execute("INSERT INTO graph_nodes VALUES(%s,%s,'run-written')", (graph.scope.workspace, graph.project))
        # No Run and no receipt: a first launch's claim is settled by settle_orphan or require_retry instead.
        self.claim("unbound", state="RECOVERY_REQUIRED")
        before = list(self.conn.execute("SELECT * FROM capacity_claims ORDER BY reservation_id"))
        self.assertEqual(capacity_recovery.no_run_claims(self.store, self.conn), [])
        self.assertEqual(self.sweep(), [])
        self.assertEqual(list(self.conn.execute("SELECT * FROM capacity_claims ORDER BY reservation_id")), before)
        self.journal.assert_not_called()
        self.launches.assert_not_called()
        self.events.put_node.assert_not_called()

    def test_interrupted_retry_launch_release_rechecks_its_workflow(self):
        self.claim("raced", state="RECOVERY_REQUIRED", run="earlier-run")
        observed, = capacity_recovery.no_run_claims(self.store, self.conn, reservation_id="raced")
        self.conn.execute("UPDATE missions SET state='RUNNING' WHERE id='raced'")
        with self.assertRaisesRegex(StorageError, "storage.capacity_no_run_unavailable"):
            capacity_recovery.release_no_run(self.store, "raced", expected_version=observed["claim_version"])
        self.launches.assert_not_called()
        self.journal.assert_not_called()
        self.events.put_node.assert_not_called()

    def test_mission_release_settles_only_that_missions_claims(self):
        self.claim("mine", state="RECOVERY_REQUIRED", run="earlier-run")
        self.claim("other", state="RECOVERY_REQUIRED", run="earlier-run")
        self.assertEqual([row["reservation_id"] for row in capacity_recovery.no_run_claims(
            self.store, self.conn, mission_id="mine")], ["mine"])
        found = capacity_recovery.release_mission_no_run(self.store, "mine")
        self.assertEqual([row["reservation_id"] for row in found], ["mine"])
        statuses = {row["reservation_id"]: row["status"]
                    for row in self.conn.execute("SELECT reservation_id,status FROM capacity_claims")}
        self.assertEqual(statuses, {"mine": "released", "other": "reconciliation_required"})
        self.assertEqual(capacity_recovery.release_mission_no_run(self.store, "mine"), [])

    def test_mission_release_tolerates_a_claim_a_concurrent_sweep_settled(self):
        self.claim("swept", state="RECOVERY_REQUIRED", run="earlier-run")
        with mock.patch.object(capacity_recovery, "release_no_run",
                               side_effect=StorageError("storage.capacity_no_run_unavailable")) as release:
            found = capacity_recovery.release_mission_no_run(self.store, "swept")
        self.assertEqual([row["reservation_id"] for row in found], ["swept"])
        release.assert_called_once_with(self.store, "swept", expected_version=2)
        with mock.patch.object(capacity_recovery, "release_no_run",
                               side_effect=StorageError("storage.capacity_worker_fenced")):
            with self.assertRaisesRegex(StorageError, "storage.capacity_worker_fenced"):
                capacity_recovery.release_mission_no_run(self.store, "swept")

    def test_dispatch_race_before_entry_releases_only_its_own_claim(self):
        from agentos.storage import service_launch

        for stage, code in (("begin", "storage.capacity_reservation_changed"),
                            ("dispatch_graph", "storage.capacity_reservation_changed"),
                            ("dispatch_graph", "storage.capacity_claim_already_recorded")):
            for winner in (None, "APPROVED", "RUNNING"):
                with self.subTest(stage=stage, code=code, winner=winner):
                    self.conn.executescript("DELETE FROM capacity_claims; DELETE FROM launch_reservations; "
                                           "DELETE FROM missions; DELETE FROM process_registry;")
                    self.claim("loser", state="APPROVED", version=1, status="reserved")
                    token = uuid4()
                    self.conn.execute("UPDATE capacity_claims SET token=%s", (token,))
                    if winner:
                        self.claim("winner", state=winner, status="dispatched", run="run-winner" if winner == "RUNNING" else None,
                                   process="running" if winner == "RUNNING" else None)
                        self.conn.execute("UPDATE capacity_claims SET mission_id='loser' WHERE reservation_id='winner'")
                    before = self.conn.execute("SELECT * FROM capacity_claims WHERE reservation_id='winner'").fetchone()
                    reservation_before = self.conn.execute("SELECT * FROM launch_reservations WHERE reservation_id='winner'").fetchone()
                    mission = {"state": winner or "APPROVED", "blocked_reason": None}
                    queued = []
                    controller = SimpleNamespace(canonical_repository_identity=lambda repository: "repo",
                        _engine_slot_cap=lambda engine, record_degradation=False: 4,
                        _repo_slot_cap=lambda repository, identity=None: 2)

                    def observe(mission_id, state, *, trigger, cursor, blocked):
                        if mission["state"] == "RUNNING":
                            from agentos.workflow import WorkflowError
                            raise WorkflowError("workflow.stale_version")
                        mission.update(state=state, blocked_reason=blocked)

                    self.store.graph.database.transaction = self.store._access
                    service = SimpleNamespace(graph=self.store.graph, _admission_controller=lambda: controller,
                        _observe=observe, show=lambda mission_id: dict(mission),
                        _enter_queue=lambda mission_id, payload, notify: queued.append(mission_id))
                    reservation = {"reservation_id": "loser", "run_id": "run-loser"}
                    self.store.reservations.reserve = mock.Mock(return_value=(reservation, True))
                    original_begin = self.store.begin

                    def begin(identity, token):
                        if stage == "begin":
                            raise StorageError(code)
                        return original_begin(identity, token)

                    with mock.patch.object(service_launch, "select_host", return_value=(None, None)), \
                            mock.patch.object(service_launch, "host_binding", return_value={"host": "local"}), \
                            mock.patch.object(service_launch, "record") as launch_record, \
                            mock.patch("agentos.storage.graph.GraphStore"), \
                            mock.patch("agentos.storage.dispatch_worker.WorkerLease"), \
                            mock.patch.object(self.store, "claim", return_value={"token": str(token)}), \
                            mock.patch.object(self.store, "_reservation", return_value=reservation), \
                            mock.patch.object(self.store, "begin", side_effect=begin), \
                            mock.patch.object(self.store, "dispatch_graph", side_effect=StorageError(code)):
                        view = service_launch.start(service, SimpleNamespace(capacity_store=self.store), mission_id="loser",
                            payload={"repository": {"root": "/r"}}, cursor=SimpleNamespace(version=1), assessment=None)
                    self.assertEqual(self.conn.execute("SELECT status FROM capacity_claims WHERE reservation_id='loser'")
                                     .fetchone()["status"], "released")
                    self.assertEqual(self.conn.execute("SELECT * FROM capacity_claims WHERE reservation_id='winner'").fetchone(), before)
                    self.assertEqual(self.conn.execute("SELECT * FROM launch_reservations WHERE reservation_id='winner'").fetchone(),
                                     reservation_before)
                    self.assertEqual(self.conn.execute("SELECT status FROM launch_reservations WHERE reservation_id='loser'")
                                     .fetchone()["status"], "aborted")
                    self.assertEqual(launch_record.call_args.args[-1], "launch.aborted")
                    if winner == "RUNNING":
                        self.assertEqual(view["state"], "RUNNING")
                    else:
                        self.assertEqual(view["state"], "APPROVED")
                        self.assertNotIn("native launch claim already recorded", view["blocked_reason"] or "")
                        if not winner:
                            self.assertEqual(view["blocked_reason"], "queued: concurrent dispatch race, will retry")
                        else:
                            self.assertNotIn("concurrent dispatch", view["blocked_reason"] or "",
                                             "a loser writes nothing while the winner holds the claim")
                    self.assertEqual(queued, [] if winner else ["loser"])

    def test_pre_entry_cleanup_preserves_claim_with_any_process_row(self):
        from agentos.storage.service_launch import DispatchAttempt

        self.claim("recorded", state="APPROVED", version=1, process="lost")
        self.conn.commit()
        before = list(self.conn.execute("SELECT * FROM capacity_claims"))
        attempt = DispatchAttempt(self.store)
        attempt.acquired = "recorded", uuid4()
        attempt.release_not_entered(code="storage.capacity_reservation_changed")
        self.assertEqual(list(self.conn.execute("SELECT * FROM capacity_claims")), before)
        self.journal.assert_not_called()


class StrandedClaimSettlementTest(unittest.TestCase):
    """Stopped-Run claims settle only through CapacityStore.reconcile_stopped."""

    def persistence(self, outcomes=()):
        # neighbors: no Program revision proposes these Builds (launch asks).
        graph = SimpleNamespace(database=mock.Mock(), scope=Scope(uuid4(), uuid4()), project=uuid4(),
                                neighbors=lambda *args, **kwargs: [])
        store = mock.Mock(graph=graph, host=uuid4(), reservations=SimpleNamespace(epoch=3))
        store.reconcile_stopped.side_effect = list(outcomes)

        class Persistence:
            capacity_store, registry = store, mock.MagicMock()

            def reconcile(self, service):
                raise AssertionError("startup reconciliation is not a dispatch step")
        return Persistence()

    def settle(self, persistence, found, *, epoch=3):
        @contextmanager
        def snapshot(*args):
            yield "snapshot"
        with mock.patch("agentos.storage.database.writer_snapshot", snapshot), \
                mock.patch("agentos.storage.launch_reservations.epoch", return_value=epoch), \
                mock.patch.object(launch_recovery, "no_run_claims", return_value=[]), \
                mock.patch.object(launch_recovery, "stranded", return_value=found) as read:
            return launch_recovery.settle_stopped(persistence), read

    def test_stranded_binds_the_store_scope_and_only_reads(self):
        store, conn, seen = self.persistence().capacity_store, mock.Mock(), []
        row = {"reservation_id": "a", "claim_version": 2, "mission_id": "m", "run_id": "r", "state": "CANCELLED"}

        def rows(connection, query, parameters):
            seen.append((connection, query, parameters))
            return iter([row])
        with mock.patch.object(launch_recovery, "complete_rows", rows):
            found = launch_recovery.stranded(store, conn)
        self.assertEqual(found, [{"reservation_id": "a", "claim_version": 2, "mission_id": "m", "run_id": "r"}])
        (connection, query, parameters), = seen
        graph = store.graph
        self.assertEqual((connection, parameters), (conn, (graph.scope.workspace, graph.project, store.host, graph.scope.principal, 3)))
        self.assertNotRegex(query.upper(), r"\b(INSERT|UPDATE|DELETE|LOCK)\b")
        for predicate in ("c.status='reconciliation_required'", "r.status IN ('reserved','resolved')",
                          "m.state NOT IN ('RUNNING','APPROVED','DRAFT','PLANNING','SPEC_READY')",
                          "m.run_id=r.run_id AND m.version>r.workflow_version", "p.host_id=c.host_id",
                          "p.status IN ('stopped','finished') AND p.epoch=COALESCE(f.epoch,0)"):
            self.assertIn(predicate, query)
        self.assertEqual(conn.method_calls, [])
        store.reconcile_stopped.assert_not_called()

    def test_settle_uses_each_exact_claim_version_and_reports_refusals(self):
        persistence = self.persistence([{"status": "released", "receipt_id": "receipt"},
            StorageError("storage.capacity_reconciliation_changed"), StorageError("storage.capacity_stopped_run_unavailable")])
        versions = (("a", 2), ("b", 5), ("c", 7))
        findings, read = self.settle(persistence, [{"reservation_id": name, "claim_version": version,
            "mission_id": f"m-{name}", "run_id": f"r-{name}"} for name, version in versions])
        read.assert_called_once_with(persistence.capacity_store, "snapshot")
        self.assertEqual(persistence.capacity_store.reconcile_stopped.call_args_list,
                         [mock.call(name, expected_version=version) for name, version in versions])
        self.assertEqual([(item["mission"], item["run"], item["action"], item.get("receipt_id"), item.get("reason"))
                          for item in findings],
                         [("m-a", "r-a", "capacity_reconciled", "receipt", None),
                          ("m-b", "r-b", "reconciliation_required", None, "storage.capacity_reconciliation_changed"),
                          ("m-c", "r-c", "reconciliation_required", None, "storage.capacity_stopped_run_unavailable")])

    def test_no_candidate_only_expires_leases_and_a_fenced_epoch_refuses(self):
        persistence = self.persistence()
        self.assertEqual(self.settle(persistence, [])[0], [])
        with self.assertRaisesRegex(StorageError, "storage.capacity_worker_fenced"):
            self.settle(persistence, [{"reservation_id": "a", "claim_version": 2}], epoch=4)
        # Lease expiry is the sweep's only write of its own; the store's own access check fences it.
        self.assertEqual((persistence.capacity_store.mock_calls, persistence.capacity_store.graph.database.mock_calls),
                         ([mock.call.expire(), mock.call.expire()], []))

    def test_startup_reconcile_appends_settlement_after_adoption(self):
        persistence = self.persistence()
        adopted, settled = {"action": "launch_supervisor_adopted"}, {"action": "capacity_reconciled"}
        with mock.patch.object(launch_recovery, "candidates", side_effect=[[{"run_id": "r"}], []]), \
                mock.patch.object(launch_recovery, "recover", return_value=adopted), \
                mock.patch.object(launch_recovery, "settle_stopped", return_value=[settled]) as settle, \
                mock.patch("agentos.storage.database.writer_snapshot", mock.MagicMock()), \
                mock.patch("agentos.storage.launch_reservations.epoch", return_value=3):
            findings = launch_recovery.reconcile(SimpleNamespace(startup_canaries_ready=True), persistence)
        self.assertEqual(findings, [adopted, settled])
        settle.assert_called_once_with(persistence)

    def native_service(self, persistence, order):
        from agentos.service import MissionService
        from agentos.storage.project_graph import ProjectGraph
        service = object.__new__(MissionService)
        service.graph = mock.MagicMock(spec=ProjectGraph)
        service.graph.approved_mission_ids.return_value = ["m1"]
        service.graph.get.return_value = mock.Mock(payload={"repository": {"root": "/fixture"}})
        service.graph.transaction.side_effect = lambda: order.append("read-only refusal") or mock.MagicMock()
        service._native_reconcile = persistence.reconcile
        service._repository_dispatch_identity = lambda repository: "fixture"
        service._repository_approved_order = lambda repository: ["m1"]
        service._record_dispatch_failure = mock.Mock()
        service._admission_lock = threading.RLock()
        service._start_run_admitted = lambda mission_id: order.append(mission_id) or {"state": "RUNNING"}
        return service

    def test_native_dispatch_settles_once_before_starting_and_survives_refusal(self):
        for outcome in ([], StorageError("storage.capacity_worker_fenced")):
            persistence, order = self.persistence(), []
            service = self.native_service(persistence, order)

            def settle_stopped(bound, outcome=outcome):
                order.append("settle")
                if isinstance(outcome, StorageError):
                    raise outcome
                return outcome
            with mock.patch.object(launch_recovery, "settle_stopped", side_effect=settle_stopped) as settle:
                self.assertEqual(service.dispatch_queued(), ["m1"])
            settle.assert_called_once_with(persistence)
            self.assertEqual(order, ["read-only refusal", "settle", "m1"])
            service._record_dispatch_failure.assert_not_called()

    def test_read_only_projections_never_settle(self):
        persistence = self.persistence()
        store = persistence.capacity_store
        store.preview.return_value = {"engine_id": "codex", "blocker": "storage.capacity_engine_full",
            "host_id": "h", "repository_occupancy": 1, "engine_occupancy": 1, "host_occupancy": 1}
        controller = mock.Mock(_capacity_store=store, _placement_blocker=None)
        service = self.native_service(persistence, [])
        service._maybe_mission_row = lambda mission_id: None
        service._mission_show_cache_lock, service._mission_show_cache_key = threading.Lock(), None
        service._mission_detail = lambda mission_id, summary=False: {"mission_id": mission_id}
        with mock.patch.object(launch_recovery, "settle_stopped") as settle:
            admission_preview.assessment(controller, lambda *args, **fields: fields, mission_id="m1",
                payload={"repository": {}}, engine_id="codex", run_or_attempt_id="r")
            self.assertEqual(service.show("m1"), {"mission_id": "m1"})
        self.assertEqual((settle.call_count, store.reconcile_stopped.call_count), (0, 0))
        self.assertNotRegex(inspect.getsource(admission_preview), "settle_stopped|reconcile_stopped|launch_recovery")

    def reassessing_service(self, persistence, blockers):
        """A service whose successive admission assessments carry ``blockers`` in order."""
        from agentos.service import MissionService
        service = object.__new__(MissionService)
        service._native_reconcile = persistence.reconcile if persistence is not None else None
        service._admission_assessment = mock.Mock(side_effect=[SimpleNamespace(blocker=blocker) for blocker in blockers])
        return service

    def reassess(self, service):
        return service._settled_admission_assessment("m1", {"engine": "codex"}, "codex", SimpleNamespace(version=2))

    def test_capacity_blocker_sweeps_once_and_reassesses_once_when_a_claim_is_released(self):
        persistence = self.persistence()
        service = self.reassessing_service(persistence, ["queued: engine codex at capacity (1)", None])
        released = [{"mission": "old", "action": "capacity_no_run_released", "reason": "no_run_recorded"}]
        with mock.patch.object(launch_recovery, "settle_stopped", return_value=released) as settle:
            assessment = self.reassess(service)
        settle.assert_called_once_with(persistence)
        self.assertIsNone(assessment.blocker)
        self.assertEqual(service._admission_assessment.call_args_list,
                         [mock.call("m1", {"engine": "codex"}, "codex", run_or_attempt_id="m1:2")] * 2)

    def test_capacity_blocker_keeps_the_refusal_when_nothing_is_released_or_the_sweep_is_fenced(self):
        retained = [{"mission": "old", "action": "reconciliation_required", "reason": "storage.capacity_stopped_run_unavailable"}]
        for outcome in ([], retained, StorageError("storage.capacity_worker_fenced")):
            with self.subTest(outcome=outcome):
                service = self.reassessing_service(self.persistence(), ["queued: repo concurrency cap (2) held by other"])
                settle = mock.Mock(side_effect=outcome if isinstance(outcome, StorageError) else None,
                                   return_value=None if isinstance(outcome, StorageError) else outcome)
                with mock.patch.object(launch_recovery, "settle_stopped", settle):
                    assessment = self.reassess(service)
                self.assertEqual(settle.call_count, 1)
                self.assertEqual(assessment.blocker, "queued: repo concurrency cap (2) held by other")
                self.assertEqual(service._admission_assessment.call_count, 1)

    def test_only_capacity_blockers_on_a_native_store_sweep(self):
        for persistence, blocker in ((self.persistence(), None),
                                     (self.persistence(), "queued: engine codex disabled or unavailable"),
                                     (self.persistence(), "no host advertises darwin/arm64"),
                                     (None, "queued: engine codex at capacity (1)")):
            with self.subTest(blocker=blocker, native=persistence is not None):
                service = self.reassessing_service(persistence, [blocker])
                with mock.patch.object(launch_recovery, "settle_stopped") as settle:
                    assessment = self.reassess(service)
                settle.assert_not_called()
                self.assertEqual(assessment.blocker, blocker)
                self.assertEqual(service._admission_assessment.call_count, 1)
        for blocker in ("queued: engine codex at capacity (1)", "queued: repo concurrency cap (2) held by m0",
                        "queued: writable-path lease held by m0", "queued: native launch claim already held"):
            self.assertTrue(launch_recovery.capacity_blocker(blocker), blocker)
        for blocker in (None, "", "queued: engine codex disabled or unavailable", "engine codex at capacity (1)"):
            self.assertFalse(launch_recovery.capacity_blocker(blocker), blocker)


class CompetingClaimQueueReasonTest(unittest.TestCase):
    """A native launch refused by a competing claim before entry is queued visibly."""

    def start(self, code, mission, *, live_claim=False):
        from agentos.storage import service_launch
        events, queued = [], []

        def observe(mission_id, state, *, trigger, cursor, blocked):
            mission.update(state=state, blocked_reason=blocked)
            events.append({"kind": "workflow.transition", "trigger": trigger, "blocked": blocked})

        @contextmanager
        def transaction(scope=None, snapshot=False):
            yield connection
        connection = mock.Mock()
        connection.execute.return_value.fetchone.return_value = {"held": True} if live_claim else None
        controller = SimpleNamespace(canonical_repository_identity=lambda repository: "repo",
                                     _engine_slot_cap=lambda engine, record_degradation=False: 4,
                                     _repo_slot_cap=lambda repository, identity=None: 2)
        service = SimpleNamespace(
            graph=SimpleNamespace(database=SimpleNamespace(transaction=transaction), scope=Scope(uuid4(), uuid4()), project="p",
                                  neighbors=lambda *args, **kwargs: []),
            _admission_controller=lambda: controller, _observe=observe, show=lambda mission_id: dict(mission),
            _enter_queue=lambda mission_id, payload, notify: queued.append(notify))
        persistence = SimpleNamespace(capacity_store=mock.Mock(host="local", _access=transaction))
        worker = mock.Mock()
        worker.return_value.run.side_effect = StorageError(code)
        with mock.patch.object(service_launch, "select_host", return_value=(None, None)), \
                mock.patch.object(service_launch, "host_binding", return_value={"host": "local"}), \
                mock.patch.object(service_launch, "DispatchWorker", worker):
            view = service_launch.start(service, persistence, mission_id="m1",
                                        payload={"engine": "claude", "repository": {"root": "/r"}},
                                        cursor=SimpleNamespace(version=1), assessment=SimpleNamespace())
        return view, events, queued

    def test_engine_full_records_one_admission_event(self):
        mission = {"mission_id": "m1", "state": "APPROVED", "blocked_reason": None}
        view, events, queued = self.start("storage.capacity_engine_full", mission)
        self.assertEqual((view["state"], view["blocked_reason"]), ("APPROVED", "queued: engine claude at capacity (4)"))
        self.assertEqual(events, [{"kind": "workflow.transition", "trigger": "admission",
                                   "blocked": "queued: engine claude at capacity (4)"}])
        self.assertEqual(queued, [False])
        view, events, queued = self.start("storage.capacity_engine_full", mission)
        self.assertEqual((events, queued, view["blocked_reason"]), ([], [False], "queued: engine claude at capacity (4)"))

    def test_reservation_changed_names_the_race_and_requeues(self):
        mission = {"mission_id": "m1", "state": "APPROVED", "blocked_reason": None}
        view, events, queued = self.start("storage.capacity_reservation_changed", mission)
        self.assertEqual(view["state"], "APPROVED")
        self.assertTrue(view["blocked_reason"].startswith("queued:"))
        self.assertEqual(view["blocked_reason"], "queued: concurrent dispatch race, will retry")
        self.assertEqual([event["trigger"] for event in events], ["admission"])
        self.assertEqual(queued, [False])

    def test_existing_claim_is_left_to_its_owner_and_only_live_claim_waits(self):
        for live_claim in (False, True):
            with self.subTest(live_claim=live_claim):
                mission = {"mission_id": "m1", "state": "APPROVED", "blocked_reason": None}
                view, events, queued = self.start("storage.capacity_claim_already_recorded", mission, live_claim=live_claim)
                self.assertEqual(view["state"], "APPROVED")
                # A live claim belongs to the winner: no queue note, so its
                # version stays and its launch is not aborted as stale.
                self.assertEqual(view["blocked_reason"], None if live_claim else
                                 "queued: concurrent dispatch race, will retry")
                self.assertEqual(queued, [] if live_claim else [False])
                self.assertEqual(len(events), 0 if live_claim else 1)

    def test_fence_contention_before_entry_requeues_instead_of_failing(self):
        mission = {"mission_id": "m1", "state": "APPROVED", "blocked_reason": None}
        view, events, queued = self.start("storage.fenced_snapshot_changed", mission)
        self.assertEqual(view["state"], "APPROVED")
        self.assertTrue(view["blocked_reason"].startswith("queued: dispatch fence contention"))
        self.assertEqual(view["blocked_reason"], "queued: dispatch fence contention, will retry")
        self.assertEqual(events, [{"kind": "workflow.transition", "trigger": "admission",
                                   "blocked": "queued: dispatch fence contention, will retry"}])
        self.assertEqual(queued, [False])


class FencedTransactionRetryTest(unittest.TestCase):
    """A fenced ProjectGraph transaction retries only conflicts before its body ran."""

    def graph(self, failures):
        from psycopg.errors import SerializationFailure
        from agentos.storage import database, project_graph
        attempts, sleeps = [], []

        @contextmanager
        def transaction(scope, **options):
            attempts.append(options)
            if len(attempts) <= failures:
                raise SerializationFailure(f"fixture conflict {len(attempts)}")
            yield SimpleNamespace()
        inner = SimpleNamespace(transaction=transaction, cache_identity="fixture")
        fenced = database.FencedDatabase(inner, "s", "p", identity="fixture", validate=lambda conn: None,
                                         scope_error="fixture.scope_changed", sleep=sleeps.append)
        for module in (database, project_graph):
            patcher = mock.patch.object(module, "require_project", return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)
        return project_graph.ProjectGraph(fenced, "s", "p"), attempts, sleeps

    def test_constants_bound_attempts_and_backoff(self):
        from agentos.storage.database import FENCE_RETRY_ATTEMPTS, FENCE_RETRY_BASE_SECONDS
        self.assertEqual((FENCE_RETRY_ATTEMPTS, FENCE_RETRY_BASE_SECONDS), (5, 0.2))

    def test_four_pre_entry_conflicts_back_off_and_the_fifth_attempt_runs_the_body(self):
        graph, attempts, sleeps = self.graph(4)
        bodies = []
        with graph.transaction() as tx:
            bodies.append(tx)
        self.assertEqual(len(bodies), 1)
        self.assertEqual(len(attempts), 5)
        self.assertEqual(sleeps, [0.2, 0.4, 0.8, 1.6])

    def test_five_pre_entry_conflicts_refuse_without_a_sixth_attempt(self):
        from psycopg.errors import SerializationFailure
        graph, attempts, sleeps = self.graph(6)
        with self.assertRaises(StorageError) as refused:
            with graph.transaction():
                self.fail("A conflicted fenced transaction ran its caller")
        self.assertEqual(str(refused.exception), "storage.fenced_snapshot_changed")
        self.assertIsInstance(refused.exception.__cause__, SerializationFailure)
        self.assertEqual(len(attempts), 5)
        self.assertEqual(sleeps, [0.2, 0.4, 0.8, 1.6])

    def test_conflict_after_the_body_ran_propagates_without_retry(self):
        from psycopg.errors import SerializationFailure
        graph, attempts, sleeps = self.graph(0)
        error, bodies = SerializationFailure("fixture conflict after entry"), []
        with self.assertRaises(SerializationFailure) as raised:
            with graph.transaction() as tx:
                bodies.append(tx)
                raise error
        self.assertIs(raised.exception, error)
        self.assertEqual((len(bodies), len(attempts), sleeps), (1, 1, []))


class UnansweredConversationScanTest(unittest.TestCase):
    """Pending question batches are read from stored documents when every Conversation has one."""

    LEGACY = ("SELECT * FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Conversation' "
              "AND convert_from(payload,'UTF8')::json #>> '{planning_interview,question_batch}' IS NOT NULL "
              "AND convert_from(payload,'UTF8')::json #>> '{planning_interview,owner_answer}' IS NULL "
              "ORDER BY id ")

    def scan(self, *, undocumented):
        from agentos.storage import brain_planning, query_documents
        statements = []

        class Cursor:
            pages = [[{"id": "c-1"}, {"id": "c-2"}]]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                statements.append((sql, params))

            def fetchmany(self, size):
                return self.pages.pop(0) if self.pages else []

        class Recording:
            row_factory = None

            def execute(self, sql, params=()):
                statements.append((sql, params))
                return SimpleNamespace(fetchone=lambda: undocumented)

            def cursor(self, row_factory=None):
                return Cursor()

        @contextmanager
        def opened(graph):
            yield Recording()
        graph = SimpleNamespace(scope=SimpleNamespace(workspace="w"), project="p", database=object())
        with mock.patch.object(query_documents, "read_scope", opened), \
                mock.patch("agentos.graph._node", side_effect=lambda row: row["id"]):
            found = brain_planning.unanswered_conversations(graph)
        [probe, *selected] = statements
        self.assertIn("query_payload IS NULL OR query_provenance IS NULL", probe[0])
        self.assertEqual(probe[1], ("w", "p", "Conversation"))
        self.assertEqual(found, ["c-1", "c-2"])
        return selected

    def test_documented_conversations_filter_the_stored_document(self):
        [(sql, params)] = self.scan(undocumented=None)
        self.assertIn("query_payload #>> '{planning_interview,question_batch}' IS NOT NULL "
                      "AND query_payload #>> '{planning_interview,owner_answer}' IS NULL ORDER BY id", sql)
        self.assertNotIn("convert_from", sql)
        self.assertEqual(params, ("w", "p"))

    def test_an_undocumented_conversation_keeps_the_payload_decode(self):
        [(sql, params)] = self.scan(undocumented={"?column?": 1})
        self.assertEqual(sql, self.LEGACY)
        self.assertNotIn("query_payload", sql)
        self.assertEqual(params, ("w", "p"))


class ExecutorLedgerLookupTest(unittest.TestCase):
    """A detached executor ledger is found through the run index when every Evidence node is documented."""

    RUN, MISSION = "run-1", "mission-1"

    def lookup(self, *, documented, detached=None):
        from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
        from agentos.storage import query_documents, service_observations
        executed, created = [], []
        conn = SimpleNamespace(execute=lambda sql, params=(): executed.append((sql, params)) or SimpleNamespace(
            fetchone=lambda: detached))
        nodes = {self.RUN: SimpleNamespace(type="Run", provenance={"mission": self.MISSION}),
                 self.MISSION: SimpleNamespace(type="Mission")}
        transaction = SimpleNamespace(
            conn=conn, require=nodes.__getitem__, has_asserted_edge=lambda *args: True,
            put_node=lambda kind, payload, provenance: created.append(kind) or SimpleNamespace(id="ledger-1"),
            put_edge=lambda *args: created.append(args))

        @contextmanager
        def opened():
            yield transaction
        graph = SimpleNamespace(scope=SimpleNamespace(workspace="w"), project="p", transaction=opened)
        payload = {"run": self.RUN, "schema": EXECUTOR_DECISION_LEDGER_SCHEMA}
        with mock.patch("agentos.storage.graph.project_neighbors", return_value=[]), \
                mock.patch.object(query_documents, "available", return_value=documented), \
                mock.patch("agentos.graph._node", side_effect=lambda row: SimpleNamespace(id=row["id"])):
            ledger = service_observations.record_executor_ledger(graph, self.MISSION, self.RUN, payload)
        [(sql, params)] = [item for item in executed if "type='Evidence'" in item[0]]
        return ledger, sql, params, created

    def test_documented_evidence_uses_the_run_index_and_keeps_the_exact_predicate(self):
        from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
        ledger, sql, params, created = self.lookup(documented=True)
        self.assertIn("query_run=md5(%s)", sql)
        self.assertIn("->>'schema'=%s", sql)
        self.assertIn("->>'run'=%s", sql)
        self.assertEqual(params, ("w", "p", self.RUN, EXECUTOR_DECISION_LEDGER_SCHEMA, self.RUN))
        self.assertEqual((ledger.id, created), ("ledger-1", ["Evidence", (self.RUN, "ledger-1", "produced")]))

    def test_undocumented_evidence_keeps_the_full_predicate_read(self):
        from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
        _, sql, params, _ = self.lookup(documented=False)
        self.assertNotIn("query_run", sql)
        self.assertEqual(params, ("w", "p", EXECUTOR_DECISION_LEDGER_SCHEMA, self.RUN))

    def test_a_detached_legacy_ledger_is_reattached_not_duplicated(self):
        ledger, _, _, created = self.lookup(documented=True, detached={"id": "legacy-ledger"})
        self.assertEqual((ledger.id, created), ("legacy-ledger", [(self.RUN, "legacy-ledger", "produced")]))


class DeliveryObservationLeaseTest(unittest.TestCase):
    """Identical OPEN reads gain one fresh Event after an issued lease goes quiet."""

    def setUp(self):
        from agentos.storage import delivery_attempts as attempts, delivery_settlement as settlement

        self.attempts, self.settlement = attempts, settlement
        self.expiry = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
        self.threshold = self.expiry + attempts.QUIESCENT_AFTER_LEASE
        self.now = self.expiry - timedelta(minutes=1)
        self.body = {"mission_id": "mission-1", "phase": "issued", "epoch": 0,
                     "lease_until": self.expiry.isoformat()}
        self.detail = {"pull_request_state": "OPEN", "read_only": True, "observed_head": "c" * 40}
        self.events, self.times = [], {}
        self.original = self.put_node("Event", {"kind": "delivery.pull_request_observed", **self.detail}, {})
        self.now = self.threshold
        self.tx = SimpleNamespace(scope=SimpleNamespace(workspace="w"), project="p",
            conn=SimpleNamespace(execute=self.execute), put_node=self.put_node, put_edge=mock.Mock())

        @contextmanager
        def opened():
            yield self.tx
        self.graph = SimpleNamespace(transaction=opened)
        self.record = object()
        self.enterContext(mock.patch.object(settlement, "record_binding",
            return_value=(SimpleNamespace(id="mission-1"), None, None)))
        self.enterContext(mock.patch.object(settlement, "related", side_effect=lambda *args: self.events))

    def put_node(self, kind, payload, provenance):
        position = len(self.events) + 1
        node = SimpleNamespace(id=str(position), type=kind, payload=payload, created_at=self.now.isoformat())
        self.events.append(node)
        self.times[position] = self.now
        return node

    def execute(self, sql, params=()):
        if sql.startswith("SELECT body FROM journal"):
            self.assertEqual(params[2], "delivery-attempt:mission-1")
            row = {"body": json.dumps({"kind": self.attempts.KIND, "payload": self.body}).encode()} if self.body else None
        elif sql.startswith("SELECT epoch,source_position"):
            row = {"epoch": 0, "source_position": 0}
        elif sql.startswith("SELECT position FROM journal"):
            row = {"position": int(params[2].removeprefix("node:"))}
        elif sql.startswith("SELECT clock_timestamp()"):
            self.assertEqual(sql, "SELECT clock_timestamp()>=%s::timestamptz+%s AS quiet")
            self.assertEqual(params, (self.body["lease_until"], self.attempts.QUIESCENT_AFTER_LEASE))
            row = {"quiet": self.now >= datetime.fromisoformat(params[0]) + params[1]}
        elif sql.startswith("SELECT recorded_at>="):
            row = {"quiet": self.times[params[-1]] >= datetime.fromisoformat(params[0]) + params[1]}
        else:
            self.fail(f"unexpected SQL: {sql}")
        return SimpleNamespace(fetchone=lambda: row)

    def observe(self):
        return self.settlement.record_observation(self.graph, "run-1", self.record, self.detail)

    def test_one_fresh_open_at_the_quiescence_boundary_then_reuse(self):
        for moment in (self.expiry - timedelta(seconds=1), self.expiry,
                       self.threshold - timedelta(microseconds=1)):
            with self.subTest(moment=moment):
                self.now = moment
                self.assertIs(self.observe(), self.original)
        self.now = self.threshold
        fresh = self.observe()
        self.assertIsNot(fresh, self.original)
        self.assertEqual({key: fresh.payload[key] for key in self.detail}, self.detail)
        self.assertTrue(self.attempts.quiescent(self.tx, self.body, int(fresh.id)))
        for moment in (self.threshold, self.threshold + timedelta(minutes=1)):
            self.now = moment
            self.assertIs(self.observe(), fresh)
        self.assertEqual(len(self.events), 2)
        self.tx.put_edge.assert_called_once_with("run-1", fresh.id, "produced")

    def test_reuse_for_unissued_terminal_missing_and_non_open(self):
        issued = dict(self.body)
        for phase in ("reserved", "aborted", "merged", "closed", None):
            with self.subTest(phase=phase):
                self.body = {**issued, "phase": phase} if phase else None
                self.assertIs(self.observe(), self.original)
        self.body = issued
        for state in ("CLOSED", "MERGED", "UNKNOWN"):
            with self.subTest(state=state):
                self.detail["pull_request_state"] = state
                self.original.payload["pull_request_state"] = state
                self.assertIs(self.observe(), self.original)
        self.assertEqual(self.events, [self.original])
        self.tx.put_edge.assert_not_called()


class DeliveryLeaseSettlementTest(unittest.TestCase):
    """A lock wait never ends the delivery lease; a never-issued claim is settled, not unsettled."""

    LockNotAvailable = type("LockNotAvailable", (Exception,), {})

    def test_a_lock_wait_during_renewal_retries_on_the_next_pulse_within_half_the_lease(self):
        from agentos.storage import delivery_execution as execution
        leases, holder, clock = [], [{"version": 1}], [0.0]
        lease = SimpleNamespace(start=lambda: None, stop=lambda: None, check=lambda: None)
        renew = mock.Mock(side_effect=[{"version": 2}, self.LockNotAvailable(), {"version": 3},
                                       self.LockNotAvailable(), StorageError("storage.delivery_claim_lost")])

        def composer(*args):
            leases[0]()                      # a lock wait is retried later, not fatal
            leases[0]()
            self.assertEqual(holder[0], {"version": 3})
            clock[0] = execution.LEASE_SECONDS / 2
            with self.assertRaises(self.LockNotAvailable):
                leases[0]()                  # half the lease without a renewal ends it
            with self.assertRaisesRegex(StorageError, "claim_lost"):
                leases[0]()                  # a lost claim ends it at once
            return "gate"
        with mock.patch.object(execution.delivery_call, "renew", renew), \
                mock.patch.object(execution.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(execution, "WorkerLease", lambda **kw: leases.append(kw["pulse"]) or
                                  SimpleNamespace(**vars(lease), pulse=kw["pulse"])):
            self.assertEqual(execution.compose_renewing(SimpleNamespace(graph=None), SimpleNamespace(
                run=SimpleNamespace(id="run-1")), None, "owner", holder, composer=composer), "gate")

    def test_a_lapsed_never_issued_claim_is_settled_and_an_issued_one_stays_unsettled(self):
        from agentos.storage import delivery_attempts as attempts, delivery_execution as execution
        claim = {"payload": {"mission_id": "mission-1", "attempt_id": "a1"}}
        rows = lambda *phases: [{"attempt_id": "a1", "phase": phase} for phase in phases]
        graph = SimpleNamespace(transaction=contextmanager(lambda: (yield "tx")))
        cases = [(rows("reserved", "reserved", "aborted"), "a1", False, True),   # the sweep already aborted it
                 (rows("reserved", "reserved"), "a1", True, True),             # lease expired: abandon now
                 (rows("reserved"), "a1", False, False),                       # lease still alive
                 (rows("reserved"), "a2", True, False),                        # a newer attempt is current
                 (rows("reserved", "issued", "aborted"), "a1", True, False), ([], "a1", True, False)]
        for history, current, expired, settled in cases:
            with self.subTest(history=history, current=current), \
                    mock.patch.object(attempts, "history", lambda tx, mission_id: history), \
                    mock.patch.object(attempts, "latest", lambda tx, mission_id: {"payload": {"attempt_id": current}}), \
                    mock.patch.object(attempts, "abandon_unissued_in", lambda tx, mission_id, require_expired: expired):
                self.assertIs(attempts.ended_unissued(graph, claim), settled)
        for issued, ended, reason in ((False, True, "QueryCanceled"), (False, False, "delivery_outcome_unsettled"),
                                      (True, True, "delivery_outcome_unsettled")):
            service = mock.Mock()
            delivery = SimpleNamespace(mission=SimpleNamespace(id="mission-1"), run="run", pr="pr",
                                       record=SimpleNamespace(head_commit="c" * 40))
            with self.subTest(issued=issued, ended=ended), \
                    mock.patch.object(attempts, "abort_unissued", side_effect=StorageError("storage.delivery_claim_lost")), \
                    mock.patch.object(attempts, "ended_unissued", return_value=ended):
                execution.block(service, delivery, claim, {"merged": False, "reason": "QueryCanceled"}, "owner",
                                issued=issued)
            self.assertEqual(service._record_merge_blockage.call_args.args[4]["reason"], reason)
            self.assertEqual(service._set_blocked.called, reason == "delivery_outcome_unsettled")


class TimedRearmTest(unittest.TestCase):
    """An operational gate failure re-arms an automatic merge on a timer; a red test never does."""

    NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
    BASE, NEXT, HEAD = "a" * 40, "d" * 40, "c" * 40
    URL = "https://github.com/o/r/pull/7"
    EPISODE = "run-1:" + "c" * 40
    FLY = "fly_gate_unavailable: image_unpublished"

    def setUp(self):
        from agentos import policy as policy_api
        from agentos.storage import (database, delivery_attempts, delivery_decisions, delivery_gates,
                                     delivery_recovery_cards as cards, delivery_request, graph as graph_store,
                                     project_graph)
        self.nodes, self.edges, self.gates, self.attempt = {}, [], [], None
        # No main-red triage ran in these cases: the recovery sweep reads none beside the run.
        tx = SimpleNamespace(put_node=self.put_node, put_edge=lambda src, dst, kind: self.edges.append((src, dst, kind)),
                             produced_events=lambda run_id, *, kind: [])

        @contextmanager
        def opened(*args, **kwargs):
            yield tx
        graph_type = type("FixtureProjectGraph", (SimpleNamespace,), {})
        self.graph = graph_type(scope="s", project="p", transaction=opened, require=self.nodes.__getitem__,
                                database=SimpleNamespace(read_snapshot=opened),
                                produced_events=lambda run_id, *, kind: [],
                                neighbors=lambda identity, *, edge_type, direction: [])
        self.run = self.add("run-1", "Run", {}, minutes=60)
        self.pr = self.add("pr-1", "PullRequest", {"url": self.URL, "head_commit": self.HEAD}, minutes=60)
        self.record = SimpleNamespace(head_commit=self.HEAD)
        self.add("mission-1", "Mission", {}, minutes=60)
        self.merge_delivered = mock.Mock(return_value={"merged": True})
        self.lock = threading.RLock()  # Reentrant like the per-repository LandingMutex.
        self.service = SimpleNamespace(
            graph=self.graph, merge_delivered=self.merge_delivered, _repo_merge_lock=lambda repo: self.lock,
            _mission_row=lambda mission_id: {"blocked_reason": "Pre-landing gate failed: operational_failure"},
            merge_grants=SimpleNamespace(automatic=lambda repository: "grant", attribution=lambda grant: "owner"))
        defaults = {key: entry.default for key, entry in policy_api.REGISTRY.items()}
        patches = [
            (cards, "related", self.related), (delivery_request, "related", self.related),
            (cards, "utc_now", lambda: self.stamp(0)), (cards, "stale", lambda card: False),
            (cards, "GraphStore", lambda *args, **kwargs: tx), (cards, "require_project", lambda *args: None),
            (graph_store, "GraphStore", lambda *args, **kwargs: tx), (database, "require_project", lambda *args: None),
            (cards, "episode", self.episode), (cards, "latest", lambda tx, episode: self.latest()),
            (delivery_attempts, "latest", lambda tx, mission_id, before_position=None:
                {"payload": self.attempt} if self.attempt else None),
            (delivery_attempts, "abandon_unissued_in", lambda *args, **kwargs: False),
            (delivery_attempts, "in_progress", lambda tx, mission_id: None),
            (delivery_decisions, "mission_row", lambda tx, mission_id, run_id:
                {"state": "DRAFT_READY", "run_id": run_id}),
            (delivery_gates, "receipts", lambda tx, run_id, pr: list(self.gates)),
            (delivery_request, "binding", lambda tx, run_id: (self.nodes["mission-1"], self.run, self.pr)),
            (delivery_request, "mission_contract",
                lambda payload: SimpleNamespace(repository=SimpleNamespace(values={"slug": "o/r"}))),
            (project_graph, "ProjectGraph", graph_type), (policy_api, "get_int", defaults.__getitem__)]
        for module, name, value in patches:
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Cleanups run last-in first-out: settle the re-drive thread before the patches stop.
        self.addCleanup(delivery_request.settle_redrives, 5)
        self.first = self.recovery_card("card-1", minutes=40)
        self.attempted(self.first, minutes=17)

    def stamp(self, minutes):
        return (self.NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def add(self, identity, kind, payload, *, minutes, edge=None):
        from agentos.graph import Node
        node = Node(identity, kind, 1, payload, {"creator": "agentos"}, "digest-" + identity, self.stamp(minutes))
        self.nodes[identity] = node
        if edge:
            self.edges.append((identity, edge[1], edge[0]) if edge[0] != "produced" else (edge[1], identity, edge[0]))
        return node

    def put_node(self, kind, payload, provenance):
        return self.add(f"node-{len(self.nodes):03d}", kind, payload, minutes=0)

    def related(self, tx, identity, relation, direction="out"):
        if direction == "out":
            return [self.nodes[dst] for src, dst, kind in self.edges if src == identity and kind == relation]
        return [self.nodes[src] for src, dst, kind in self.edges if dst == identity and kind == relation]

    def payload(self, **extra):
        return {"kind": "delivery_recovery", "delivery_episode": self.EPISODE, "run_id": "run-1",
                "delivery_mode": "merge", "repository": "o/r", "options": ["resume", "defer"], **extra}

    def episode(self, tx, mission_id, run_id, record, *, mode, live):
        return self.nodes["mission-1"], self.run, self.pr, self.payload(), self.latest()

    def latest(self):
        cards = [node for node in self.nodes.values() if node.payload.get("kind") == "delivery_recovery"]
        return max(cards, key=lambda node: (node.created_at, node.id), default=None)

    def recovery_card(self, identity, *, minutes, rearm=None):
        card = self.add(identity, "Decision", self.payload(**({"rearm": rearm} if rearm else {})),
                        minutes=minutes, edge=("decides", "mission-1"))
        self.add(identity + "-requested", "Event", {"kind": "delivery.recovery_requested", "decision_id": identity,
                 "episode": self.EPISODE, "automatic_action": True}, minutes=minutes, edge=("produced", "run-1"))
        return card

    def attempted(self, card, *, minutes):
        """The card's attempt was reserved, answered and aborted before issue."""
        self.add(card.id + "-answer", "Answer", {"choice": "resume"}, minutes=minutes, edge=("answers", card.id))
        self.attempt = {"phase": "aborted", "decision_id": card.id, "gate_id": None, "observation_id": None,
                        "run_id": "run-1", "reserved_at": self.stamp(minutes)}

    def gate(self, *, minutes, base=None, **evidence):
        self.gates.append(self.add(f"gate-{len(self.gates)}", "Receipt", {"effect": "prospective_merge_gate",
            "run": "run-1", "base": base or self.BASE, "candidate": self.HEAD, "exit_code": None,
            "failed_modules": [], "wedged_modules": [], **evidence}, minutes=minutes))

    def operational_gate(self, *, minutes, base=None):
        self.gate(minutes=minutes, base=base, disposition="operational_failure",
                  error_code="FlyGateUnavailable", output=self.FLY)

    def blocked(self, *, minutes, reason="operational_failure", diagnostic=FLY, blocker="composition_gate"):
        return self.add(f"blocked-{minutes}", "Decision", {"kind": "auto_merge_blocked", "pr_url": self.URL,
            "blocker": blocker, "diagnostic": diagnostic, "why_now": "canonical composition gate blocked "
            f"auto-merge: {reason}; command: python3 tools/release_gate.py; evidence: {diagnostic}"},
            minutes=minutes, edge=("decides", "mission-1"))

    def sweep(self, base):
        """One Driver pass: the recovery decision, then the grant-path re-drive."""
        from agentos.delivery import DeliveryCoordinator
        from agentos.storage import delivery_request
        coordinator = DeliveryCoordinator.__new__(DeliveryCoordinator)
        coordinator.graph, coordinator.notifier = self.graph, SimpleNamespace(notify=lambda decision: None)
        remote = SimpleNamespace(resolve_merge_inputs=lambda record: {"base": base, "candidate": self.HEAD})
        decision, created = coordinator._delivery_recovery_decision(
            "mission-1", self.run, self.record, mode="merge", live={}, remote=remote)
        return decision, delivery_request.redrive(self.service, "mission-1", decision, {"reason": "observed"})

    def settled(self):
        from agentos.storage import delivery_request
        self.assertTrue(delivery_request.settle_redrives(5))

    def markers(self):
        from agentos.storage import delivery_request
        return [node for node in self.nodes.values() if node.payload.get("kind") == delivery_request.REDRIVE]

    def rearmed_for_redrive(self):
        """A timed re-arm card the Driver re-drives on its next pass."""
        self.operational_gate(minutes=16)
        self.blocked(minutes=16)

    def rearms(self):
        return [node for node in self.nodes.values() if node.type == "Decision" and node.payload.get("rearm")]

    def rearm(self, card, base, *, limit=3):
        from agentos.storage.delivery_recovery_cards import rearm
        return rearm(None, "mission-1", card, self.pr, base=base, limit=limit, delay=900)

    def test_default_delay_is_fifteen_minutes_within_its_bounds(self):
        from agentos.policy import REGISTRY
        entry = REGISTRY["github.automerge_rearm_delay_seconds"]
        self.assertEqual((entry.default, entry.bounds, entry.category), (900, (60, 7200), "delivery"))

    def test_fly_gate_unavailable_blocker_older_than_the_delay_rearms_once_through_redrive(self):
        self.operational_gate(minutes=16)
        self.blocked(minutes=16)
        decision, result = self.sweep(self.BASE)
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.settled()
        self.merge_delivered.assert_called_once_with("mission-1", wait=False, automatic=True, delegated_by="owner")
        self.assertEqual([node.id for node in self.rearms()], [decision.id])
        self.assertEqual(decision.payload["rearm"], {"base": self.BASE, "count": 1, "limit": 3,
            "prior_card": "card-1", "tried_bases": [self.BASE], "after_seconds": 900})
        self.assertIn("operational failure", decision.payload["why_now"])
        requested = [node for node in self.nodes.values() if node.payload.get("kind") == "delivery.recovery_requested"
                     and node.payload.get("decision_id") == decision.id]
        self.assertEqual([node.payload["automatic_action"] for node in requested], [True])
        # The next pass finds the re-arm card already re-driven: nothing repeats.
        again, result = self.sweep(self.BASE)
        self.settled()
        self.assertEqual(again.id, decision.id)
        self.assertEqual(result["reason"], "observed")
        self.assertEqual(len(self.rearms()), 1)
        self.merge_delivered.assert_called_once()

    def test_operational_blocker_younger_than_the_delay_waits(self):
        self.operational_gate(minutes=5)
        self.blocked(minutes=5)
        decision, result = self.sweep(self.BASE)
        self.assertEqual((decision.id, result["reason"]), ("card-1", "observed"))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()

    def test_structured_blocked_verdict_overrides_operational_wrappers_after_delay(self):
        self.operational_gate(minutes=16)
        blocked = self.blocked(minutes=16)
        refusal = 'required release proof missing: ' + json.dumps({
            'kind': 'blocked', 'reason': 'focused_proof_missing',
            'missing': ['agentos/new_behavior.py', 'tools/new_check.py']})
        requested = [node.id for node in self.nodes.values()
                     if node.payload.get('kind') == 'delivery.recovery_requested']
        for source in ('receipt', 'card', 'both'):
            with self.subTest(source=source):
                self.gates[0].payload['output'] = refusal if source != 'card' else self.FLY
                blocked.payload['diagnostic'] = refusal if source != 'receipt' else self.FLY
                decision, result = self.sweep(self.BASE)
                self.assertEqual((decision.id, result['reason']), ('card-1', 'observed'))
                self.assertIsNone(self.rearm(self.first, self.BASE))
        self.assertEqual([node.id for node in self.nodes.values()
                          if node.payload.get('kind') == 'delivery.recovery_requested'], requested)
        self.assertEqual(self.rearms(), [])
        self.assertEqual(self.markers(), [])
        self.merge_delivered.assert_not_called()

    def test_later_infrastructure_receipt_cannot_hide_a_same_base_deterministic_refusal(self):
        self.gate(minutes=30, disposition='operational_failure', output=json.dumps({
            'kind': 'blocked', 'reason': 'test_lane_registration', 'missing': ['tests/test_new.py']}))
        self.operational_gate(minutes=16)
        self.blocked(minutes=16)
        decision, result = self.sweep(self.BASE)
        self.assertEqual((decision.id, result['reason']), ('card-1', 'observed'))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()
        self.assertEqual(self.rearm(self.first, self.NEXT)['base'], self.NEXT)

    def test_preflight_retry_rejects_structured_refusal_inside_operational_failure(self):
        from agentos.storage import delivery_attempts, delivery_recovery_cards as cards
        self.operational_gate(minutes=16)
        self.attempt.update(attempt_id='attempt-1', decision_digest=self.first.digest,
                            pr_id=self.pr.id, pr_digest=self.pr.digest, reviewed_head=self.HEAD)
        self.nodes[self.first.id + '-answer'].payload['delivery_attempt'] = 'attempt-1'
        rows = [{'position': position, 'body': json.dumps({'payload': {'phase': phase}}).encode()}
                for position, phase in ((1, 'reserved'), (3, 'aborted'))]
        tx = SimpleNamespace(conn=SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchall=lambda: rows)),
                             scope=SimpleNamespace(workspace='s'), project='p')
        fact = {'payload': self.attempt, 'version': 1, 'position': 3}
        with mock.patch.object(delivery_attempts, 'latest', return_value=fact), \
                mock.patch.object(delivery_attempts, 'created_at', return_value=2):
            self.assertEqual(cards.preflight_abort(tx, 'mission-1', self.first, self.pr), {
                'attempt_id': 'attempt-1', 'attempt_version': 1,
                'gate_id': self.gates[0].id, 'gate_digest': self.gates[0].digest})
            self.gates[0].payload['output'] = 'required release proof missing: ' + json.dumps({
                'kind': 'blocked', 'reason': 'focused_proof_missing', 'missing': ['tools/new_check.py']})
            self.assertIsNone(cards.preflight_abort(tx, 'mission-1', self.first, self.pr))

    def fly_hold(self, *, pending=False, written_minutes=10, observed_minutes=0):
        from agentos.storage.delivery_recovery_cards import cleared_fly_hold
        if not hasattr(self.graph, 'state_root'):
            self.graph.state_root = Path(self.enterContext(
                tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))))
        written = self.NOW - timedelta(minutes=written_minutes)
        observed = self.NOW - timedelta(minutes=observed_minutes)
        hold = {'commit': self.HEAD, 'written_at': written.timestamp(), 'machine_ids': [],
                'infrastructure_blockers': [{'app': 'app', 'reason': 'fly_gate_outcome_unobserved',
                                             'retryable': False}]}
        history = {**hold, 'observed_at': observed.timestamp(), 'terminal_cleanup_observed': [
            {'app': 'app', 'census': {'created_after_hold': [], 'running': [], 'names': []}}]}
        (self.graph.state_root / 'fly-gate-reconciliation.json').write_text(json.dumps(
            {'pending': hold if pending else None, 'history': [] if pending else [history]}))
        return cleared_fly_hold(self.graph)

    def hold_blocked(self, *, wrapped=False):
        self.attempt['reserved_at'] = self.stamp(2)
        self.gate(minutes=2, disposition='operational_failure' if wrapped else 'fly_reconciliation_required',
                  error_code='FlyGateReconciliationRequired', output='fly_reconciliation_required')
        self.blocked(minutes=2, reason='operational_failure' if wrapped else 'fly_reconciliation_required',
                     diagnostic='fly_reconciliation_required')

    def test_cleared_fly_hold_rearms_same_base_before_delay_once_through_redrive(self):
        self.hold_blocked(wrapped=True)
        cleared = self.fly_hold()
        decision, result = self.sweep(self.BASE)
        self.assertEqual(result['reason'], 'delivery_automatic_redrive', result)
        self.settled()
        self.merge_delivered.assert_called_once_with('mission-1', wait=False, automatic=True, delegated_by='owner')
        self.assertEqual(decision.payload['rearm'], {'base': self.BASE, 'count': 1, 'limit': 3,
            'prior_card': 'card-1', 'tried_bases': [self.BASE], 'cleared_fly_hold': cleared})
        self.assertIn('hold cleared', decision.payload['why_now'])
        # Even if the merge aborts and the timer expires, the same clearance is spent.
        self.attempted(decision, minutes=0)
        from agentos.storage import delivery_recovery_cards as cards
        with mock.patch.object(cards, 'utc_now', return_value=self.stamp(-60)):
            again, result = self.sweep(self.BASE)
        self.settled()
        self.assertEqual((again.id, result['reason']), (decision.id, 'observed'))
        self.assertEqual(len(self.rearms()), 1)
        self.merge_delivered.assert_called_once()

    def test_cleared_fly_hold_covers_a_refusal_before_any_gate_receipt(self):
        self.hold_blocked()
        self.gates.clear()
        self.fly_hold()
        decision, result = self.sweep(self.BASE)
        self.assertIn('cleared_fly_hold', decision.payload['rearm'])
        self.assertEqual(result['reason'], 'delivery_automatic_redrive')
        self.settled()
        self.merge_delivered.assert_called_once()

    def test_pending_or_missing_fly_hold_never_rearms_the_hold_blocker(self):
        self.hold_blocked(wrapped=True)
        for pending in (None, True):
            with self.subTest(pending=pending):
                if pending:
                    self.fly_hold(pending=True)
                decision, result = self.sweep(self.BASE)
                self.assertEqual((decision.id, result['reason']), ('card-1', 'observed'))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()

    def test_hold_clearance_never_rearms_a_gate_that_named_a_failed_or_wedged_module(self):
        self.hold_blocked()
        self.fly_hold()
        for key in ('failed_modules', 'wedged_modules'):
            with self.subTest(key=key):
                self.gates.clear()
                self.gate(minutes=2, disposition='fly_reconciliation_required', **{key: ['tests.test_billing']})
                decision, result = self.sweep(self.BASE)
                self.assertEqual((decision.id, result['reason']), ('card-1', 'observed'))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()

    def test_fly_hold_clearance_must_cover_the_blocking_attempt(self):
        self.hold_blocked()
        for written, observed in ((10, 5), (1, 0)):
            with self.subTest(written=written, observed=observed):
                self.fly_hold(written_minutes=written, observed_minutes=observed)
                decision, result = self.sweep(self.BASE)
                self.assertEqual((decision.id, result['reason']), ('card-1', 'observed'))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()

    def test_hold_clear_rearms_share_the_existing_limit_and_allow_a_new_hold(self):
        self.hold_blocked()
        self.fly_hold()
        second, _ = self.sweep(self.BASE)
        self.settled()
        self.attempted(second, minutes=0)
        self.fly_hold(written_minutes=1)
        self.gate(minutes=0, disposition='fly_reconciliation_required')
        third, _ = self.sweep(self.BASE)
        self.settled()
        self.assertEqual(third.payload['rearm']['count'], 2)
        self.attempted(third, minutes=0)
        from agentos.storage.delivery_recovery_cards import rearm
        self.assertIsNone(rearm(None, 'mission-1', third, self.pr, base=self.BASE, limit=2, delay=900,
                               cleared_hold=self.fly_hold(written_minutes=0)))

    def test_a_failed_test_module_never_rearms_on_the_timer(self):
        self.gate(minutes=16, disposition="canonical_gate_failed", exit_code=1, failed_modules=["tests.test_billing"])
        for minutes in (16, 120, 60 * 24 * 7):
            with self.subTest(minutes=minutes):
                self.edges = [edge for edge in self.edges if not edge[0].startswith("blocked-")]
                self.blocked(minutes=minutes, reason="canonical_gate_failed", diagnostic="FAIL tests.test_billing")
                decision, result = self.sweep(self.BASE)
                self.assertEqual((decision.id, result["reason"]), ("card-1", "observed"))
                self.assertIsNone(self.rearm(self.first, self.BASE))
        self.assertEqual(self.rearms(), [])
        self.merge_delivered.assert_not_called()

    def test_an_old_operational_card_never_rearms_a_later_red_test(self):
        self.blocked(minutes=60)
        self.operational_gate(minutes=60)
        self.gate(minutes=20, base=self.NEXT, disposition="canonical_gate_failed", exit_code=1,
                  failed_modules=["tests.test_billing"])
        self.assertIsNone(self.rearm(self.first, self.NEXT))

    def test_deploy_lock_collision_before_any_gate_receipt_rearms_on_the_timer(self):
        self.blocked(minutes=16, reason="FlyGateUnavailable", blocker="composition_delivery_error",
                     diagnostic="another continuous-deploy transaction owns the deploy lock")
        self.assertEqual(self.rearm(self.first, self.BASE), {"base": self.BASE, "count": 1, "limit": 3,
            "prior_card": "card-1", "tried_bases": [], "after_seconds": 900})

    LOCK_WAIT = 'canceling statement due to lock timeout\nCONTEXT:  while locking tuple (1,10) in relation "journal_heads"'

    def test_a_database_timeout_in_delivery_rearms_on_the_timer_without_an_owner(self):
        # 2026-11-06 to 2026-11-16: nine Builds blocked this way waited for an owner answer.
        self.gate(minutes=16, disposition="green", exit_code=0)
        self.blocked(minutes=16, reason="LockNotAvailable", blocker="composition_delivery_error",
                     diagnostic=self.LOCK_WAIT)
        decision, result = self.sweep(self.BASE)
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.settled()
        self.merge_delivered.assert_called_once()
        self.assertEqual(decision.payload["rearm"]["after_seconds"], 900)
        self.assertTrue(cards_operational({"blocker": "composition_delivery_error", "why_now": "canonical composition "
            "gate blocked auto-merge: QueryCanceled; command: x", "diagnostic": "canceling statement due to statement timeout"}))

    def test_an_unsettled_outcome_or_a_red_module_never_rearms_on_a_database_timeout(self):
        blocked = self.blocked(minutes=16, reason="delivery_outcome_unsettled", blocker="composition_delivery_error",
                               diagnostic=self.LOCK_WAIT)
        self.assertFalse(cards_operational(blocked.payload))
        self.assertIsNone(self.rearm(self.first, self.BASE))
        self.gate(minutes=16, disposition="canonical_gate_failed", exit_code=1, failed_modules=["tests.test_billing"],
                  output="FAIL: test_billing\n" + self.LOCK_WAIT)
        self.blocked(minutes=15, reason="canonical_gate_failed", diagnostic=self.LOCK_WAIT)
        self.assertFalse(cards_operational(self.gates[-1].payload))
        self.assertIsNone(self.rearm(self.first, self.BASE))

    GITHUB = ("gh.command_failed: {'argv': ['pr', 'ready', '7', '--repo', 'o/r'], 'stderr': 'API call failed: "
              "GraphQL: Something went wrong while executing your query on 2026-11-04T10:40:28Z.'}")

    def merge_not_called(self, *, minutes, proven=True):
        """The card's attempt passed a green gate and was issued; its merge call never ran when proven."""
        self.gate(minutes=minutes, disposition="green", exit_code=0)
        self.attempt = {**self.attempt, "gate_id": self.gates[-1].id,
                        **({"abandoned": "provider_merge_not_called"} if proven else {})}

    def test_a_github_server_error_after_a_green_gate_rearms_on_the_timer(self):
        self.merge_not_called(minutes=16)
        self.blocked(minutes=16, reason="gh.command_failed", blocker="composition_delivery_error",
                     diagnostic=self.GITHUB)
        decision, result = self.sweep(self.BASE)
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.settled()
        self.merge_delivered.assert_called_once()
        self.assertEqual(decision.payload["rearm"], {"base": self.BASE, "count": 1, "limit": 3,
            "prior_card": "card-1", "tried_bases": [], "after_seconds": 900})

    def test_a_never_called_merge_waits_for_the_delay_and_a_server_error(self):
        self.merge_not_called(minutes=5)
        self.blocked(minutes=5, reason="gh.command_failed", blocker="composition_delivery_error",
                     diagnostic=self.GITHUB)
        self.assertIsNone(self.rearm(self.first, self.BASE), "before the delay")
        self.gates.clear()
        self.merge_not_called(minutes=16)
        self.blocked(minutes=16, reason="gh.command_failed", blocker="composition_delivery_error",
                     diagnostic="gh.command_failed: {'stderr': 'GraphQL: Resource not accessible by integration'}")
        self.assertIsNone(self.rearm(self.first, self.BASE), "a GitHub refusal is not a server error")

    def test_an_issued_merge_without_proof_it_never_ran_never_rearms(self):
        self.merge_not_called(minutes=16, proven=False)
        self.blocked(minutes=16, reason="gh.command_failed", blocker="composition_delivery_error",
                     diagnostic=self.GITHUB)
        self.assertIsNone(self.rearm(self.first, self.BASE))
        self.assertIsNone(self.rearm(self.first, self.NEXT))

    def test_fly_gate_unavailable_abort_rearms_when_main_moves_like_a_red_gate(self):
        for kind in ("operational", "red"):
            with self.subTest(kind=kind):
                self.gates.clear()
                if kind == "operational":
                    self.operational_gate(minutes=2)
                    self.blocked(minutes=2)
                else:
                    self.gate(minutes=2, disposition="canonical_gate_failed", exit_code=1,
                              failed_modules=["tests.test_unrelated"])
                self.assertIsNone(self.rearm(self.first, self.BASE))
                self.assertEqual(self.rearm(self.first, self.NEXT), {"base": self.NEXT, "count": 1, "limit": 3,
                    "prior_card": "card-1", "tried_bases": [self.BASE]})
        self.gates.clear()
        self.operational_gate(minutes=2)
        decision, result = self.sweep(self.NEXT)
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.assertNotIn("after_seconds", decision.payload["rearm"])
        self.settled()
        self.merge_delivered.assert_called_once()

    def test_redrive_returns_while_its_merge_runs_on_a_background_thread(self):
        from agentos.storage import delivery_request
        started, release, seen = threading.Event(), threading.Event(), {}

        def merge(mission_id, **options):
            seen.update(thread=threading.current_thread(), markers=len(self.markers()))
            started.set()
            release.wait(5)
            return {"merged": True}
        self.merge_delivered.side_effect = merge
        self.addCleanup(release.set)
        self.rearmed_for_redrive()
        decision, result = self.sweep(self.BASE)
        self.assertEqual((result["reason"], result["automatic_action"], result["read_only"]),
                         ("delivery_automatic_redrive", True, False), result)
        self.assertNotIn("redrive", result)
        self.assertTrue(started.wait(5))
        self.assertFalse(release.is_set())
        self.assertIsNot(seen["thread"], threading.current_thread())
        # The marker committed before the merge, and the thread holds the landing lock.
        self.assertEqual(seen["markers"], 1)
        self.assertFalse(self.lock.acquire(blocking=False))
        # A second Driver pass while the merge runs starts nothing, even for a card it would re-drive.
        with mock.patch.object(delivery_request, "_redrivable", return_value=True):
            second = delivery_request.redrive(self.service, "mission-1", decision, {"reason": "observed"})
        self.assertEqual(second, {"reason": "observed"})
        self.assertFalse(delivery_request.settle_redrives(0.05))
        release.set()
        self.settled()
        self.merge_delivered.assert_called_once_with("mission-1", wait=False, automatic=True, delegated_by="owner")
        self.assertEqual([node.payload["decision_id"] for node in self.markers()], [decision.id])
        self.assertTrue(self.lock.acquire(blocking=False))
        self.lock.release()

    def test_redrive_behind_a_held_landing_lock_writes_nothing_and_can_rerun(self):
        from agentos.storage import delivery_request
        self.rearmed_for_redrive()
        self.lock.acquire()
        try:
            decision, result = self.sweep(self.BASE)
            self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
            self.settled()
        finally:
            self.lock.release()
        self.merge_delivered.assert_not_called()
        self.assertEqual(self.markers(), [])
        result = delivery_request.redrive(self.service, "mission-1", decision, {"reason": "observed"})
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.settled()
        self.merge_delivered.assert_called_once_with("mission-1", wait=False, automatic=True, delegated_by="owner")
        self.assertEqual(len(self.markers()), 1)

    def test_a_failed_background_merge_is_reported_and_frees_the_lock_and_slot(self):
        from agentos.storage import delivery_request
        self.merge_delivered.side_effect = RuntimeError("fixture merge failure")
        self.rearmed_for_redrive()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            decision, result = self.sweep(self.BASE)
            self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
            self.settled()
        report = stderr.getvalue()
        self.assertIn("mission-1", report)
        self.assertIn("Traceback", report)
        self.assertIn("RuntimeError: fixture merge failure", report)
        self.assertTrue(self.lock.acquire(blocking=False))
        self.lock.release()
        self.assertEqual(delivery_request._redrives, {})
        # The marker stays, so a later pass never re-drives the card a second time.
        self.assertEqual(len(self.markers()), 1)
        again = delivery_request.redrive(self.service, "mission-1", decision, {"reason": "observed"})
        self.settled()
        self.assertEqual(again, {"reason": "observed"})
        self.merge_delivered.assert_called_once()

    def test_the_merge_reruns_an_operational_gate_but_never_a_red_test_on_the_same_inputs(self):
        """PR #1343 (2026-10-31): three timed re-drives on the same main each stopped on the
        stored FlyGateUnavailable receipt as composition_gate_already_blocked."""
        from agentos.storage import delivery_gates
        inputs = {"base": self.BASE, "candidate": self.HEAD}
        with mock.patch.object(delivery_gates, "current", lambda tx, run_id, pr: None):
            self.operational_gate(minutes=20)
            self.gate(minutes=19, disposition="infrastructure_blocked", blockers=["fly_shard_unavailable"])
            self.assertIsNone(delivery_gates.prior_blocked(self.graph, "run-1", self.pr, inputs))
            self.gate(minutes=18, disposition="canonical_gate_failed", exit_code=1, failed_modules=["tests.test_x"])
            self.operational_gate(minutes=17)
            self.gate(minutes=16, base=self.NEXT, disposition="canonical_gate_failed", failed_modules=["tests.test_y"])
            self.assertIs(delivery_gates.prior_blocked(self.graph, "run-1", self.pr, inputs), self.gates[2])

    def test_timed_and_main_movement_rearms_share_one_limit(self):
        self.blocked(minutes=60)
        self.operational_gate(minutes=50)
        moved = self.recovery_card("card-2", minutes=40, rearm={"base": self.NEXT, "count": 1, "limit": 2})
        self.attempted(moved, minutes=39)
        self.operational_gate(minutes=38, base=self.NEXT)
        timed = self.rearm(moved, self.NEXT, limit=2)
        self.assertEqual((timed["count"], timed["after_seconds"]), (2, 900))
        third = self.recovery_card("card-3", minutes=30, rearm=timed)
        self.attempted(third, minutes=29)
        self.operational_gate(minutes=28, base=self.NEXT)
        self.assertIsNone(self.rearm(third, self.NEXT, limit=2))
        self.assertIsNone(self.rearm(third, "e" * 40, limit=2))
        self.assertEqual(self.rearm(third, "e" * 40, limit=3)["count"], 3)


class GreenDeployRearmTest(TimedRearmTest):
    """A red gate re-arms once more when a later green deploy gate receipt covers its red modules."""

    GREEN, OLD = "b" * 40, "e" * 40

    def setUp(self):
        super().setUp()
        self.graph.state_root = Path(self.enterContext(
            tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))))
        self.deploys = self.graph.state_root / "verification-evidence" / "deploy"
        self.deploys.mkdir(parents=True)
        self.add("mission-1", "Mission", {"writable_paths": ["agentos/billing.py", "tests/test_billing.py"]},
                 minutes=60)
        # Three main-movement re-arms already spent the default cap of three.
        for count, base in enumerate((self.NEXT, self.OLD, "f" * 40), 1):
            self.last = self.recovery_card(f"card-{count + 1}", minutes=40 - 5 * count,
                                           rearm={"base": base, "count": count, "limit": 3})
            self.attempted(self.last, minutes=39 - 5 * count)

    def red_gate(self, *, minutes=20, modules=("tests.test_billing",), **evidence):
        self.gate(minutes=minutes, disposition="canonical_gate_failed", exit_code=1,
                  failed_modules=list(modules), **evidence)
        self.blocked(minutes=minutes, reason="canonical_gate_failed", diagnostic="FAIL " + " ".join(modules))

    def deploy(self, commit, modules, *, minutes, passed=True, scope="focused"):
        path = self.deploys / f"{commit}.json"
        path.write_text(json.dumps({"schema": "agentos.deploy-gate-receipt.v1", "binding": {"head_commit": commit},
            "result": {"passed": passed, "gate_scope": {"kind": scope, "modules": modules}}}))
        written = (self.NOW - timedelta(minutes=minutes)).timestamp()
        os.utime(path, (written, written))

    def green_rearm(self):
        from agentos.storage.delivery_recovery_cards import rearm
        return rearm(None, "mission-1", self.latest(), self.pr, base=self.BASE, limit=3, delay=900,
                     deploy_root=self.graph.state_root)

    def assert_no_rearm(self):
        decision, result = self.sweep(self.BASE)
        self.settled()
        self.assertEqual((decision.id, result["reason"]), ("card-4", "observed"))
        self.assertIsNone(self.green_rearm())
        self.assertEqual(len(self.rearms()), 3)
        self.merge_delivered.assert_not_called()

    def assert_rearms_once(self):
        self.deploy(self.GREEN, ["tests.test_billing", "tests.test_x"], minutes=10)
        decision, result = self.sweep(self.BASE)
        self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
        self.settled()
        self.merge_delivered.assert_called_once_with("mission-1", wait=False, automatic=True, delegated_by="owner")
        self.assertEqual(decision.payload["rearm"], {"base": self.BASE, "count": 4, "limit": 3,
            "prior_card": "card-4", "tried_bases": sorted([self.BASE, self.NEXT, self.OLD, "f" * 40]),
            "green_deploy": {"receipt": "gate-0", "modules": ["tests.test_billing"],
                             "covering": {"tests.test_billing": self.GREEN}}})
        self.assertIn("deploy gate proved tests.test_billing green again at bbbbbbbbbbbb", decision.payload["why_now"])
        requested = [node for node in self.nodes.values() if node.payload.get("kind") == "delivery.recovery_requested"
                     and node.payload.get("decision_id") == decision.id]
        self.assertEqual([node.payload["automatic_action"] for node in requested], [True])
        # The next pass finds the card already re-driven; an abort with no new receipt spends the door.
        again, result = self.sweep(self.BASE)
        self.settled()
        self.assertEqual((again.id, result["reason"]), (decision.id, "observed"))
        self.attempted(decision, minutes=0)
        again, result = self.sweep(self.BASE)
        self.settled()
        self.assertEqual((again.id, result["reason"]), (decision.id, "observed"))
        self.assertEqual(len(self.rearms()), 4)
        self.merge_delivered.assert_called_once()

    def test_a_foreign_red_rearms_once_past_the_spent_cap_after_a_later_green_deploy(self):
        self.red_gate()
        self.assert_rearms_once()

    def test_a_red_owned_only_through_impact_selection_rearms_once_after_a_later_green_deploy(self):
        self.add("impact", "Event", {"kind": "verification.test_impact_selected",
                 "covered_modules": ["tests.test_billing"]}, minutes=50, edge=("produced", "run-1"))
        self.red_gate()
        self.assert_rearms_once()

    def test_a_red_owned_through_the_bound_scope_or_a_writable_path_tail_never_rearms(self):
        scope = {"gate_receipt": {"binding": {"head_commit": self.HEAD}, "result": {"gate_scope": {
            "kind": "focused", "base_commit": self.BASE, "declarations_commit": self.HEAD,
            "modules": ["tests.test_billing"]}}}}
        for name, evidence in (("scope", scope), ("tail", {"output": "File agentos/billing.py, line 3"}),
                               ("test path", {"output": 'File "tests/test_billing.py", line 9, in test_total'})):
            with self.subTest(owned=name):
                self.gates.clear()
                self.red_gate(**evidence)
                self.deploy(self.GREEN, ["tests.test_billing"], minutes=10)
                self.assert_no_rearm()

    def test_a_deploy_receipt_failure_output_naming_the_writable_test_module_never_rearms(self):
        test = "tests.test_billing.BillingTest.test_total"
        row = {"test": test, "module": "tests.test_billing",
               "output_tail": "x" * 1900 + "AssertionError: [('test_billing', '1 forbidden-marker family hit(s)')]"}
        filler = {"test": test + "_later", "module": "tests.test_billing", "output_tail": "y" * 2000}
        self.red_gate(gate_receipt={"result": {"failing_tests": [test, filler["test"]],
                                               "failure_output": [row, filler]}})
        self.deploy(self.GREEN, ["tests.test_billing"], minutes=10)
        self.assert_no_rearm()

    def test_an_earlier_owned_red_blocks_a_later_foreign_red(self):
        self.red_gate(minutes=30, output="File agentos/billing.py, line 3")
        self.red_gate(modules=["tests.test_x"])
        self.deploy(self.GREEN, ["tests.test_billing", "tests.test_x"], minutes=10)
        self.assert_no_rearm()

    def test_no_later_covering_green_deploy_receipt_never_rearms(self):
        self.red_gate()
        cases = (("none", None), ("other module", (["tests.test_x"], 10, True)), ("earlier", (["tests.test_billing"], 25, True)),
                 ("red deploy", (["tests.test_billing"], 10, False)))
        for name, receipt in cases:
            with self.subTest(case=name):
                for path in self.deploys.iterdir():
                    path.unlink()
                if receipt:
                    modules, minutes, passed = receipt
                    self.deploy(self.GREEN, modules, minutes=minutes, passed=passed)
                self.assert_no_rearm()

    def test_every_red_module_of_the_newest_receipt_needs_cover(self):
        self.red_gate(modules=["tests.test_billing", "tests.test_x"])
        self.deploy(self.GREEN, ["tests.test_billing"], minutes=10)
        self.assert_no_rearm()
        self.deploy(self.OLD, ["tests.test_x"], minutes=5)
        self.assertEqual(self.green_rearm()["green_deploy"]["covering"],
                         {"tests.test_billing": self.GREEN, "tests.test_x": self.OLD})

    def test_only_the_newest_two_hundred_receipt_files_are_read(self):
        from agentos.main_red import green_deploys_after
        after = (self.NOW - timedelta(minutes=20)).timestamp()
        self.deploy(self.GREEN, ["tests.test_billing"], minutes=15)
        self.assertEqual(green_deploys_after(self.graph.state_root, ["tests.test_billing"], after),
                         {"tests.test_billing": self.GREEN})
        (self.deploys / f"{self.OLD}.release.json").write_text("{}")
        for index in range(200):
            self.deploy(f"{index:040x}", ["tests.test_x"], minutes=10)
        self.assertEqual(green_deploys_after(self.graph.state_root, ["tests.test_billing"], after), {})


# GreenDeployRearmTest reuses the fixture only; TimedRearmTest's own tests run once, there.
for _name in [name for name in vars(TimedRearmTest) if name.startswith("test_")]:
    setattr(GreenDeployRearmTest, _name, None)


from tests.native_case import NativeCase  # noqa: E402
from agentos.storage.project_graph import ProjectGraph  # noqa: E402


class SupersessionSweepCandidatesTest(NativeCase):
    """Between full sweeps a Driver tick skips settled, unchanged Missions.

    2026-11-09: every tick walked all 1,980 Missions with several reads each.
    """

    def test_settled_missions_unchanged_since_the_full_sweep_are_left_out(self):
        from agentos.storage.maintenance import supersession_missions
        old, changed, live = (self.mission(f"sweep-{name}") for name in ("old", "changed", "live"))
        for mission in (old, changed):
            self.advance(mission.id, ("CANCELLED", "cancel"))
        since = datetime.now(timezone.utc)
        self.admin.execute("UPDATE agentos.missions SET updated_at=%s WHERE workspace_id=%s AND id=%s",
                           (since - timedelta(hours=2), self.scope.workspace, old.id))
        self.admin.execute("UPDATE agentos.missions SET updated_at=%s WHERE workspace_id=%s AND id=%s",
                           (since + timedelta(seconds=1), self.scope.workspace, changed.id))
        everything = {node.id for node in supersession_missions(self.graph)}
        self.assertEqual(everything, {old.id, changed.id, live.id})
        between = [node.id for node in supersession_missions(self.graph, since=since)]
        self.assertEqual(sorted(between), sorted([changed.id, live.id]))
        self.assertEqual(between, sorted(between, reverse=True), "newest first, as the full sweep")


class BlockedCardLookupTest(NativeCase):
    """One blocked card per pull request, found without decoding every card.

    2026-11-11: the lookup decoded all 5,228 Decision payloads of the project
    (4 s), timed out inside the write transaction, and the red gate of PR #1750
    left no Receipt and no card.
    """
    URL = "https://example.test/pr/7"

    def offered(self, url=URL, *, reraise=False, statements=None):
        from agentos.storage.delivery_gates import should_offer
        with self.graph.transaction() as tx:
            if statements is not None:
                execute = tx.conn.execute
                tx.conn = mock.Mock(wraps=tx.conn)
                tx.conn.execute.side_effect = lambda sql, *args: (statements.append(str(sql)), execute(sql, *args))[1]
            return should_offer(tx, url, reraise=reraise)

    def card(self, payload):
        return self.graph.put_node("Decision", {"options": ["acknowledge"], **payload}, {"creator": "agentos"})

    def test_a_card_for_the_same_pull_request_suppresses_a_second_one(self):
        self.card({"title": "Auto-merge blocked: https://example.test/pr/8"})
        self.card({"kind": "auto_merge_blocked", "title": "Blocked", "pr_url": "https://example.test/pr/9"})
        self.card({"kind": "operator_attention", "title": "Other", "pr_url": self.URL})
        self.assertTrue(self.offered())
        self.card({"title": f"Auto-merge blocked: {self.URL}"})
        self.assertFalse(self.offered())
        self.assertFalse(self.offered("https://example.test/pr/9"))
        self.assertTrue(self.offered("https://example.test/pr/10"))

    def test_an_answered_card_suppresses_unless_cards_are_raised_again(self):
        card = self.card({"kind": "auto_merge_blocked", "title": "Blocked", "pr_url": self.URL})
        answer = self.graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, card.id, "answers")
        self.assertFalse(self.offered())
        self.assertTrue(self.offered(reraise=True))

    def test_the_lookup_reads_the_stored_document_not_every_payload(self):
        statements = []
        self.offered(statements=statements)
        self.assertEqual(len(statements), 1)
        self.assertIn("query_payload", statements[0])
        self.assertNotIn("convert_from", statements[0])


class SupersessionFullSweepTimingTest(unittest.TestCase):
    def test_the_first_sweep_and_one_an_hour_are_full(self):
        from agentos.service import MissionService
        holder = SimpleNamespace(SUPERSESSION_FULL_SWEEP_SECONDS=3600, _supersession_full_at=None)
        start = datetime(2026, 11, 9, 23, 0, tzinfo=timezone.utc)
        moments = iter([start, start + timedelta(minutes=5), start + timedelta(minutes=59), start + timedelta(hours=1)])
        with mock.patch("agentos.service.datetime") as clock:
            clock.now.side_effect = lambda tz=None: next(moments)
            sweeps = [MissionService._supersession_since(holder) for _ in range(4)]
        self.assertEqual(sweeps, [None, start, start, None])
        self.assertEqual(holder._supersession_full_at, start + timedelta(hours=1))

    def test_a_full_sweep_runs_in_timed_slices_and_restarts_only_when_done(self):
        # 2026-11-10: one full sweep held the Driver loop for 13 minutes with 12 Builds active.
        from agentos.service import MissionService
        start = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
        holder = SimpleNamespace(SUPERSESSION_SLICE_SECONDS=30, _supersession_backlog=(),
                                 _supersession_full_at=None, graph=object(), full_due=True)

        def since():
            if holder.full_due:
                holder.full_due, holder._supersession_full_at = False, start
                return None
            return holder._supersession_full_at
        holder._supersession_since = since
        reads = []

        def missions(graph, *, since=None):
            reads.append(since)
            return ["old-3", "old-2", "old-1"] if since is None else ["open"]
        ticks = iter([0, 0, 31, 100, 100, 100, 131, 140, 200])
        with mock.patch("agentos.storage.maintenance.supersession_missions", missions), \
                mock.patch("agentos.service.time.monotonic", lambda: next(ticks)):
            first = list(MissionService._supersession_missions(holder))
            holder.full_due = True  # An hour passed, but the backlog is not empty.
            second = list(MissionService._supersession_missions(holder))
            third = list(MissionService._supersession_missions(holder))
        self.assertEqual(first, ["open", "old-3"])
        self.assertEqual(second, ["open", "old-2", "old-1"])
        self.assertEqual(third, ["open", "old-3"])
        self.assertEqual(reads, [None, start, start, None, start])


class TargetKeyColumnSchemaTest(unittest.TestCase):
    """Version 35 digests the payload target_key into a plain indexed column."""

    def test_version_35_adds_the_column_trigger_and_index_with_rerun_safe_statements(self):
        import hashlib
        from agentos.storage import query_schema, schema

        ddl = schema.V35_DDL
        self.assertIn("ALTER TABLE agentos.graph_nodes ADD COLUMN IF NOT EXISTS query_target_key text;\n", ddl)
        self.assertNotIn("GENERATED", ddl)
        self.assertNotIn("DEFAULT", ddl)
        self.assertIn("CREATE OR REPLACE FUNCTION agentos.populate_query_documents()", ddl)
        self.assertIn("SECURITY DEFINER", ddl)
        self.assertIn(" NEW.query_payload := agentos.query_document(NEW.payload);\n"
                      " NEW.query_provenance := agentos.query_document(NEW.provenance);\n"
                      " NEW.query_target_key := md5(NEW.query_payload->>'target_key');\n RETURN NEW;", ddl)
        self.assertIn("REVOKE ALL ON FUNCTION agentos.populate_query_documents() FROM PUBLIC;", ddl)
        self.assertIn("CREATE INDEX IF NOT EXISTS graph_event_target_key ON agentos.graph_nodes\n"
                      " (workspace_id,project_id,type,query_kind,query_target_key,id) "
                      "WHERE query_target_key IS NOT NULL;", ddl)
        self.assertNotIn("CONCURRENTLY", ddl)
        self.assertNotIn("type='Event'", ddl)
        creates = [line for line in ddl.splitlines() if line.startswith("CREATE ")]
        self.assertTrue(all(line.startswith(("CREATE OR REPLACE", "CREATE INDEX IF NOT EXISTS"))
                            for line in creates), creates)
        # Version 29 keeps its own definition and generated columns.
        self.assertIn("CREATE FUNCTION agentos.populate_query_documents()", query_schema.DDL)
        self.assertNotIn("target_key", query_schema.DDL)
        self.assertNotIn("target_key", query_schema.FIELDS)
        backfill = schema.V35_BACKFILL
        self.assertTrue(backfill.startswith(
            "UPDATE agentos.graph_nodes SET query_target_key=md5(query_payload->>'target_key')\n"))
        self.assertIn("WHERE query_payload ? 'target_key' AND "
                      "query_target_key IS DISTINCT FROM md5(query_payload->>'target_key');", backfill)
        self.assertNotIn(",", backfill[:backfill.index("WHERE")], "the backfill sets only query_target_key")
        self.assertEqual(schema.V35_DIGEST,
                         hashlib.sha256((schema.V35_DDL + schema.V35_BACKFILL).encode()).hexdigest())

    def test_version_35_runs_ddl_backfill_and_analyze_before_its_record(self):
        from agentos.storage import schema

        conn = mock.Mock()
        schema._upgrade_v35(conn)
        statements = [call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(statements[:3], [schema.V35_DDL, schema.V35_BACKFILL, "ANALYZE agentos.graph_nodes"])
        self.assertEqual(len(statements), 4)
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(35,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V35_DIGEST,))

    def test_version_35_waits_for_recorded_version_34(self):
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {33}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v34") as previous, \
                mock.patch.object(schema, "_upgrade_v35") as upgrade:
            schema._upgrade_current(conn, "runtime", start=35)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(34)
            schema._upgrade_current(conn, "runtime", start=34)
            previous.assert_called_once_with(conn)
            upgrade.assert_called_once_with(conn)

    def test_expected_versions_end_with_version_35_and_a_missing_record_reruns_it(self):
        from agentos.storage import schema

        versions = schema.expected_versions()
        self.assertGreaterEqual(schema.VERSION, 35)
        self.assertEqual(versions[33:35], [(34, schema.V34_DIGEST), (35, schema.V35_DIGEST)])
        self.assertEqual(schema._upgrade_start(versions[:34], versions), 35)
        self.assertEqual(schema._upgrade_start([row for row in versions if row[0] != 34], versions), 34)
        self.assertIsNone(schema._upgrade_start(versions[:34] + [(35, "other")], versions))

    def test_equality_clauses_narrow_a_string_target_key_only(self):
        from agentos.storage.query_documents import COLUMN_FIELDS, equality_clauses

        self.assertEqual(COLUMN_FIELDS, ("target_key",))
        clauses, params = [], []
        equality_clauses({"kind": "operator_brain.progress_skip", "standing_intent_id": "goal",
                          "target_key": "plan:idea"}, clauses, params)
        self.assertEqual(clauses, ["query_kind=md5(%s)", "query_target_key=md5(%s)"])
        self.assertEqual(params, ["operator_brain.progress_skip", "plan:idea"])
        for payload in ({"kind": "operator_brain.progress_skip"},
                        {"kind": "operator_brain.progress_skip", "target_key": 7},
                        {"kind": "operator_brain.progress_skip", "target_key": None},
                        {"kind": "operator_brain.progress_skip", "target_key": "plan:\x00idea"}):
            with self.subTest(payload=payload):
                clauses, params = [], []
                equality_clauses(payload, clauses, params)
                self.assertEqual(clauses, ["query_kind=md5(%s)"])
                self.assertEqual(params, ["operator_brain.progress_skip"])

    def test_select_keeps_the_exact_payload_checks_beside_the_narrowing(self):
        from agentos.storage.node_reads import _select_query

        graph = SimpleNamespace(scope=Scope(uuid4(), uuid4()), project=uuid4())
        payload = {"kind": "operator_brain.progress_skip", "standing_intent_id": "goal", "target_key": "plan:idea"}
        query, params = _select_query(graph, "Event", payload, {"creator": "operator"}, (), None,
                                      "operator_brain.progress_skip", 1, True, False, None, True)
        self.assertIn("query_target_key=md5(%s)", query)
        self.assertEqual(query.count("NULLIF(jsonb_extract_path("), 4)
        self.assertIn(["target_key"], params)
        legacy, _ = _select_query(graph, "Event", payload, None, (), None, None, 1, True, False, None, False)
        self.assertNotIn("query_target_key", legacy)
        self.assertEqual(legacy.count("NULLIF(jsonb_extract_path("), 3)


class TargetKeyColumnNativeTest(NativeCase):
    """The version 35 trigger and backfill keep query_target_key equal to the payload digest."""

    def stored(self, node_id):
        return self.admin.execute("SELECT query_target_key, md5(query_payload->>'target_key') FROM agentos.graph_nodes "
                                  "WHERE workspace_id=%s AND id=%s", (self.scope.workspace, node_id)).fetchone()

    def test_insert_and_update_fill_the_column(self):
        keyed = self.graph.put_node("Event", {"kind": "fixture.skip", "target_key": "plan:one"}, {"creator": "fixture"})
        plain = self.graph.put_node("Event", {"kind": "fixture.skip"}, {"creator": "fixture"})
        numeric = self.graph.put_node("Event", {"kind": "fixture.skip", "target_key": 7}, {"creator": "fixture"})
        stored, expected = self.stored(keyed.id)
        self.assertEqual(stored, expected)
        self.assertEqual(stored, md5_hex("plan:one"))
        self.assertEqual(self.stored(plain.id), (None, None))
        self.assertEqual(self.stored(numeric.id)[0], md5_hex("7"))
        self.admin.execute("UPDATE agentos.graph_nodes SET payload=convert_to(%s,'UTF8') WHERE workspace_id=%s AND id=%s",
                           (json.dumps({"kind": "fixture.skip", "target_key": "plan:two"}), self.scope.workspace, keyed.id))
        self.assertEqual(self.stored(keyed.id)[0], md5_hex("plan:two"))
        self.admin.execute("UPDATE agentos.graph_nodes SET payload=convert_to(%s,'UTF8') WHERE workspace_id=%s AND id=%s",
                           (json.dumps({"kind": "fixture.skip"}), self.scope.workspace, keyed.id))
        self.assertEqual(self.stored(keyed.id), (None, None))

    def test_version_35_rerun_repairs_a_cleared_value(self):
        from agentos.storage import schema
        keyed = self.graph.put_node("Event", {"kind": "fixture.skip", "target_key": "plan:one"}, {"creator": "fixture"})
        plain = self.graph.put_node("Event", {"kind": "fixture.skip"}, {"creator": "fixture"})
        with self.admin.transaction():
            self.admin.execute("ALTER TABLE agentos.graph_nodes DISABLE TRIGGER graph_query_documents")
            self.admin.execute("UPDATE agentos.graph_nodes SET query_target_key=NULL WHERE workspace_id=%s",
                               (self.scope.workspace,))
            self.admin.execute("ALTER TABLE agentos.graph_nodes ENABLE TRIGGER graph_query_documents")
        self.assertIsNone(self.stored(keyed.id)[0])
        with self.admin.transaction():
            self.admin.execute("DELETE FROM agentos.schema_versions WHERE version=35")
            schema.install(self.admin, runtime_role="aos_runtime")
        self.assertEqual(self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version")
                         .fetchall(), schema.expected_versions())
        self.assertEqual(self.stored(keyed.id)[0], md5_hex("plan:one"))
        self.assertEqual(self.stored(plain.id), (None, None))
        # A second run finds nothing to repair and records nothing new.
        self.assertEqual(self.admin.execute(schema.V35_BACKFILL).rowcount, 0)
        schema._upgrade_v35(self.admin)
        self.assertEqual(self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version")
                         .fetchall(), schema.expected_versions())


def md5_hex(text):
    import hashlib
    return hashlib.md5(text.encode()).hexdigest()


def plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from plan_nodes(child)


class BrainProgressSkipLookupIndexTest(NativeCase):
    """The Brain progress skip lookup reads only the Events of its target_key.

    brain_progress._events finds the latest operator_brain.progress_skip Event
    for one target_key, once per skip and once per queued Idea in
    idea_decisions. Under the runtime role's row security only the indexed
    query_kind narrowed that read, so each lookup decoded every skip Event of
    the project, and on 2026-11-22 those reads hit the statement timeout during
    PR 1901. Schema version 35 indexes a digest of target_key beside query_kind.
    """

    SKIPS = 5000
    UPGRADED_AT = 1000
    GOAL = "goal-standing-intent"

    def setUp(self):
        super().setUp()
        from agentos.brain_progress import SKIP_KIND
        from agentos.storage import schema
        self.kind = SKIP_KIND
        self.brain = SimpleNamespace(graph=self.graph, actor="operator")
        # The looked-up target was skipped twice before every other target, so
        # neither scan direction of an id-ordered index reaches it early.
        with self.graph.transaction() as tx:
            skips = [tx.put_node("Event", {"kind": SKIP_KIND, "standing_intent_id": self.GOAL, "step": "plan",
                                           "target_key": "plan:looked-up", "reason": reason},
                                 {"creator": "operator"}) for reason in ("held", "needs_decision")]
            self.skip_others(tx, 0, self.UPGRADED_AT - 2)
        self.newest = skips[-1]
        # Stale statistics are the ones the upgrade leaves behind: it analyzed
        # part of the history, and most skips arrived after it.
        with self.admin.transaction():
            self.admin.execute("DELETE FROM agentos.schema_versions WHERE version=35")
            schema.install(self.admin, runtime_role="aos_runtime")
        with self.graph.transaction() as tx:
            self.skip_others(tx, self.UPGRADED_AT - 2, self.SKIPS - 2)

    def skip_others(self, tx, first, last):
        for index in range(first, last):
            tx.put_node("Event", {"kind": self.kind, "standing_intent_id": self.GOAL, "step": "plan",
                                  "target_key": f"plan:idea-{index:05d}", "reason": "held"},
                        {"creator": "operator"})

    def lookup(self, target_key):
        """The rows and the (query, params) select() built for brain_progress._events."""
        from agentos.brain_progress import _events
        from agentos.storage import node_reads
        built = []

        def recording(*args):
            built.append(select_query(*args))
            return built[-1]
        select_query = node_reads._select_query
        with mock.patch.object(node_reads, "_select_query", recording):
            rows = _events(self.brain, self.kind, limit=1, standing_intent_id=self.GOAL, target_key=target_key)
        (query, params), = built
        return rows, query, params

    def explain(self, query, params, *, generic=False):
        import re
        from psycopg import sql
        from agentos.storage.query_documents import read_scope
        with read_scope(self.graph) as conn:
            role = conn.execute("SELECT current_user AS name, c.relforcerowsecurity AS forced FROM pg_class c "
                                "WHERE c.oid='agentos.graph_nodes'::regclass").fetchone()
            self.assertEqual((role["name"], role["forced"]), ("aos_runtime", True))
            if not generic:
                plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params).fetchone()["QUERY PLAN"]
            else:
                numbered = iter(range(1, len(params) + 1))
                prepared = re.sub("%s", lambda _: f"${next(numbered)}", query)
                conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
                conn.execute("PREPARE skip_lookup AS " + prepared)
                arguments = sql.SQL(",").join(map(sql.Literal, params)).as_string(conn)
                try:
                    plan = conn.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE skip_lookup({arguments})"
                                        ).fetchone()["QUERY PLAN"]
                finally:
                    conn.execute("DEALLOCATE skip_lookup")
        return list(plan_nodes(plan[0]["Plan"]))

    def test_the_skip_lookup_reads_only_its_target_key(self):
        rows, query, params = self.lookup("plan:looked-up")
        self.assertEqual([node.id for node in rows], [self.newest.id])
        self.assertEqual(rows[0].payload["reason"], "needs_decision")
        self.assertIn("query_target_key=md5(%s)", query)
        self.assertIn("jsonb_extract_path(query_payload", query)
        self.assertEqual(self.lookup("plan:absent")[0], [])
        # Stale statistics first, then fresh ones, then the plan a prepared statement reuses.
        for mode in ("stale", "fresh", "generic"):
            with self.subTest(statistics=mode):
                if mode == "fresh":
                    self.admin.execute("ANALYZE agentos.graph_nodes")
                nodes = self.explain(query, params, generic=mode == "generic")
                scans = [node for node in nodes if node.get("Relation Name") == "graph_nodes"]
                self.assertTrue(scans, nodes)
                self.assertFalse(any(node["Node Type"] == "Seq Scan" for node in scans), scans)
                indexed = [node for node in scans if node.get("Index Name") == "graph_event_target_key"]
                self.assertTrue(indexed, scans)
                self.assertTrue(all(node["Node Type"] == "Index Scan" for node in indexed), indexed)
                self.assertTrue(all("query_target_key" in node.get("Index Cond", "") for node in indexed), indexed)
                # A generic plan compares the indexed digest with a parameter, never a constant.
                self.assertEqual(all("$" in node["Index Cond"] for node in indexed), mode == "generic", indexed)
                read = sum(node["Actual Rows"] * node["Actual Loops"] + node.get("Rows Removed by Filter", 0)
                           + node.get("Rows Removed by Index Recheck", 0) for node in scans)
                self.assertLess(read, 100, scans)
        self.assertEqual(self.admin.execute("SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s "
                                            "AND query_payload->>'kind'=%s", (self.scope.workspace, self.kind))
                         .fetchone()[0], self.SKIPS)


def runtime_plan(test, conn, query, params, *, generic=False):
    """Every node of the runtime role's EXPLAIN ANALYZE of the application's own statement.

    generic forces the plan a prepared statement reuses: each bound value is a
    parameter the planner cannot see. Sequential scans stay enabled.
    """
    import re
    from psycopg import sql
    role = conn.execute("SELECT current_user AS name, bool_and(c.relforcerowsecurity) AS forced FROM pg_class c "
                        "WHERE c.oid IN ('agentos.graph_nodes'::regclass,'agentos.journal'::regclass)").fetchone()
    test.assertEqual((role["name"], role["forced"]), ("aos_runtime", True))
    test.assertEqual(conn.execute("SHOW enable_seqscan").fetchone()["enable_seqscan"], "on")
    if not generic:
        plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params).fetchone()["QUERY PLAN"]
    else:
        numbered = iter(range(1, len(params) + 1))
        prepared = re.sub("%s", lambda _: f"${next(numbered)}", query)
        conn.execute("SET LOCAL plan_cache_mode=force_generic_plan")
        conn.execute("PREPARE indexed_lookup AS " + prepared)
        arguments = sql.SQL(",").join(map(sql.Literal, params)).as_string(conn)
        try:
            plan = conn.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE indexed_lookup({arguments})"
                                ).fetchone()["QUERY PLAN"]
        finally:
            conn.execute("DEALLOCATE indexed_lookup")
    return list(plan_nodes(plan[0]["Plan"]))


def rows_returned(scans):
    # PostgreSQL 18 reports Actual Rows as a per-loop average.
    return round(sum(node["Actual Rows"] * node["Actual Loops"] for node in scans))


def rows_read(scans):
    return rows_returned(scans) + sum(node.get("Rows Removed by Filter", 0)
                                      + node.get("Rows Removed by Index Recheck", 0) for node in scans)


def index_access(test, nodes, relation, index, condition):
    """The relation's scans and the index nodes that select them.

    Each scan of the relation is an index scan of ``index``, or a bitmap
    heap scan fed only by it, with ``condition`` in its index condition:
    never a sequential scan or another index's range.
    """
    scans = [node for node in nodes if node.get("Relation Name") == relation]
    test.assertTrue(scans, nodes)
    selecting = []
    for scan in scans:
        if scan["Node Type"] == "Bitmap Heap Scan":
            selecting += [child for child in scan.get("Plans", ()) if child.get("Parent Relationship") == "Outer"]
        else:
            test.assertIn(scan["Node Type"], ("Index Scan", "Index Only Scan"), scans)
            selecting.append(scan)
    test.assertTrue(all(node["Node Type"] in ("Index Scan", "Index Only Scan", "Bitmap Index Scan")
                        and node["Index Name"] == index and condition in node["Index Cond"]
                        for node in selecting), scans)
    return scans, selecting


class _RecordingConnection:
    """A connection whose execute calls are kept as (query, params) and then run."""

    def __init__(self, conn):
        self.conn, self.statements = conn, []

    def execute(self, query, params=()):
        self.statements.append((query, params))
        return self.conn.execute(query, params)


class JournalCooldownIndexSchemaTest(unittest.TestCase):
    """Version 36 indexes the journal for the newest cooldown per stream."""

    def test_version_36_creates_one_rerun_safe_journal_index(self):
        import hashlib
        from agentos.storage import schema

        self.assertEqual(schema.V36_DDL, "\nCREATE INDEX IF NOT EXISTS journal_project_kind_stream ON agentos.journal\n"
                                         " (workspace_id,project_id,kind,stream,version DESC);\n")
        self.assertNotIn("CONCURRENTLY", schema.V36_DDL)
        self.assertNotIn("WHERE", schema.V36_DDL, "a generic plan compares kind with a parameter")
        self.assertEqual(schema.V36_DIGEST, hashlib.sha256(schema.V36_DDL.encode()).hexdigest())

    def test_version_36_runs_its_ddl_before_its_record(self):
        from agentos.storage import schema

        conn = mock.Mock()
        schema._upgrade_v36(conn)
        statements = [call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(statements[0], schema.V36_DDL)
        self.assertEqual(len(statements), 2)
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(36,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V36_DIGEST,))

    def test_version_36_waits_for_recorded_version_35(self):
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {34}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v35") as previous, \
                mock.patch.object(schema, "_upgrade_v36") as upgrade:
            schema._upgrade_current(conn, "runtime", start=36)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(35)
            schema._upgrade_current(conn, "runtime", start=35)
            previous.assert_called_once_with(conn)
            upgrade.assert_called_once_with(conn)

    def test_expected_versions_end_with_version_36_and_a_missing_record_reruns_it(self):
        from agentos.storage import schema

        versions = schema.expected_versions()
        self.assertGreaterEqual(schema.VERSION, 36)
        self.assertEqual(versions[34:36], [(35, schema.V35_DIGEST), (36, schema.V36_DIGEST)])
        self.assertEqual(schema._upgrade_start(versions[:35], versions), 36)
        self.assertEqual(schema._upgrade_start([row for row in versions if row[0] != 35], versions), 35)
        self.assertIsNone(schema._upgrade_start(versions[:35] + [(36, "other")], versions))


class LinearIdeaReplaySchemaTest(unittest.TestCase):
    """Version 38 replays Idea families in linear time and changes nothing else."""

    def test_version_38_replaces_only_the_family_walk(self):
        import hashlib
        from agentos.storage import schema

        ddl = schema.V38_DDL
        self.assertNotIn("l.src=r.id OR l.dst=r.id", ddl)
        self.assertIn("SELECT r.origin,w.b FROM reach r JOIN both_ways w ON w.a=r.id", ddl)
        both_ways = (" ), both_ways AS MATERIALIZED (\n  SELECT src AS a,dst AS b FROM links UNION ALL "
                     "SELECT dst,src FROM links\n")
        restored = ddl.replace(schema._V38_REACH, schema._V31_REACH).replace(both_ways, "")
        self.assertEqual(restored.replace("CREATE OR REPLACE FUNCTION", "CREATE FUNCTION"), schema.V31_IDEAS)
        self.assertEqual(schema.V38_DIGEST, hashlib.sha256(ddl.encode()).hexdigest())

    def test_version_38_records_only_after_every_project_compares_equal(self):
        from agentos.storage import projections, schema

        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [("ws", "one"), ("ws", "two")]
        with mock.patch.object(projections, "compare_brain", side_effect=[True, False]) as compare:
            with self.assertRaisesRegex(ValueError, "projection_comparison_failed"):
                schema._upgrade_v38(conn)
        self.assertEqual([call.args[2:4] for call in compare.call_args_list],
                         [("one", projections.LIVE), ("two", projections.LIVE)])
        self.assertNotIn("schema_versions", " ".join(str(call.args[0]) for call in conn.execute.call_args_list))
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [("ws", "one")]
        with mock.patch.object(projections, "compare_brain", return_value=True):
            schema._upgrade_v38(conn)
        self.assertEqual(conn.execute.call_args_list[0].args[0], schema.V38_DDL)
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(38,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V38_DIGEST,))

    def test_version_38_waits_for_recorded_version_37(self):
        from agentos.storage import schema

        conn = mock.Mock()
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version == 36), \
                mock.patch.object(schema, "_upgrade_v37"), mock.patch.object(schema, "_upgrade_v38") as upgrade:
            schema._upgrade_current(conn, "runtime", start=38)
        upgrade.assert_not_called()


class QueueGroomHeartbeatSchemaTest(unittest.TestCase):
    """Version 39 keeps one queue-groom latest-state row per project."""

    def test_version_39_table_is_one_row_per_project_with_scoped_row_security(self):
        import hashlib
        from agentos.storage import schema

        ddl = schema.V39_DDL
        self.assertIn("CREATE TABLE IF NOT EXISTS agentos.queue_groom_heartbeat(", ddl)
        self.assertIn("PRIMARY KEY(workspace_id,project_id),", ddl)
        self.assertIn("REFERENCES agentos.projects(workspace_id,id)", ddl)
        self.assertIn("REFERENCES agentos.journal(workspace_id,position)", ddl)
        self.assertIn("FORCE ROW LEVEL SECURITY;", ddl)
        read = schema._member_access("queue_groom_heartbeat")
        self.assertIn(f"CREATE POLICY scope_read ON agentos.queue_groom_heartbeat FOR SELECT USING ({read}));", ddl)
        writing = read + " AND m.role IN ('writer','owner'))"
        self.assertIn(f"FOR ALL USING ({writing}) WITH CHECK ({writing});", ddl)
        # Every statement tolerates an earlier run of this version.
        creates = [line for line in ddl.splitlines() if line.startswith("CREATE POLICY")]
        self.assertEqual(ddl.count("DROP POLICY IF EXISTS"), len(creates))
        self.assertEqual(schema.V39_DIGEST, hashlib.sha256(
            (ddl + "owner-administration-runtime-select-insert-update.v1").encode()).hexdigest())

    def test_version_39_grants_the_runtime_no_delete_and_records_last(self):
        from agentos.storage import schema

        conn = mock.MagicMock()
        conn.execute.return_value.fetchone.return_value = ("owner",)
        schema._upgrade_v39(conn, "runtime")
        statements = [call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(statements[0], schema.V39_DDL)
        shown = [repr(statement) for statement in statements]
        administration = next(index for index, text in enumerate(shown) if "CREATE POLICY administration" in text)
        self.assertIn("DROP POLICY IF EXISTS administration", shown[administration - 1])
        revoke = next(index for index, text in enumerate(shown) if "REVOKE ALL ON" in text)
        self.assertIn("GRANT SELECT,INSERT,UPDATE ON ", shown[revoke + 1])
        self.assertNotIn("DELETE", " ".join(shown))
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(39,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V39_DIGEST,))

    def test_version_39_waits_for_recorded_version_38(self):
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {37}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v38") as previous, \
                mock.patch.object(schema, "_upgrade_v39") as upgrade:
            schema._upgrade_current(conn, "runtime", start=39)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(38)
            schema._upgrade_current(conn, "runtime", start=38)
            previous.assert_called_once_with(conn)
            upgrade.assert_called_once_with(conn, "runtime")

    def test_expected_versions_end_with_version_39_and_a_missing_record_reruns_it(self):
        from agentos.storage import schema

        versions = schema.expected_versions()
        self.assertGreaterEqual(schema.VERSION, 39)
        self.assertEqual(versions[38], (39, schema.V39_DIGEST))
        self.assertEqual(schema._upgrade_start(versions[:38], versions), 39)
        self.assertIsNone(schema._upgrade_start(versions[:38] + [(39, "other")], versions))


class ReadingDigestTitleSchemaTest(unittest.TestCase):
    """Version 37 stores a product reading's digest and a Decision's title digest."""

    def test_version_37_adds_columns_then_backfills_then_builds_partial_indexes(self):
        import hashlib
        from agentos import system_health
        from agentos.storage import schema

        self.assertEqual(schema.READING_KIND, system_health.PRODUCT_READING_KIND)
        ddl = schema.V37_DDL
        self.assertIn("ADD COLUMN IF NOT EXISTS query_reading_digest text;", ddl)
        self.assertIn("ADD COLUMN IF NOT EXISTS query_title text;", ddl)
        self.assertIn("CREATE OR REPLACE FUNCTION agentos.populate_query_documents()", ddl)
        # Version 35's target_key line stays, and the new lines are scoped to the nodes they name.
        self.assertIn("NEW.query_target_key := md5(NEW.query_payload->>'target_key');", ddl)
        self.assertIn("CASE WHEN NEW.type='Event' AND NEW.query_payload->>'kind'='system_health.product_reading'", ddl)
        self.assertIn("NEW.query_title := CASE WHEN NEW.type='Decision' THEN", ddl)
        self.assertNotIn("CREATE INDEX", ddl, "indexes are built after the backfill")
        for statement in schema.V37_BACKFILL.split(";")[:2]:
            # Each backfill reaches its rows through an index, never every document.
            self.assertTrue("type='Event' AND query_kind=md5(" in statement or "type='Decision'" in statement)
            self.assertIn("IS DISTINCT FROM", statement)
        creates = [line for line in schema.V37_INDEXES.splitlines() if line.startswith("CREATE")]
        self.assertEqual(len(creates), 2)
        self.assertTrue(all(line.startswith("CREATE INDEX IF NOT EXISTS") for line in creates))
        self.assertNotIn("CONCURRENTLY", schema.V37_INDEXES)
        self.assertEqual(schema.V37_INDEXES.count("IS NOT NULL;"), 2)
        self.assertEqual(schema.V37_DIGEST, hashlib.sha256(
            (schema.V37_DDL + schema.V37_BACKFILL + schema.V37_INDEXES).encode()).hexdigest())

    def test_version_37_runs_in_order_before_its_record(self):
        from agentos.storage import schema

        conn = mock.Mock()
        schema._upgrade_v37(conn)
        statements = [call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(statements[:3], [schema.V37_DDL, schema.V37_BACKFILL, schema.V37_INDEXES])
        self.assertEqual(len(statements), 4)
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(37,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V37_DIGEST,))

    def test_version_37_waits_for_recorded_version_36(self):
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {35}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v36") as previous, \
                mock.patch.object(schema, "_upgrade_v37") as upgrade:
            schema._upgrade_current(conn, "runtime", start=37)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(36)
            schema._upgrade_current(conn, "runtime", start=36)
            previous.assert_called_once_with(conn)
            upgrade.assert_called_once_with(conn)

    def test_expected_versions_end_with_version_37_and_a_missing_record_reruns_it(self):
        from agentos.storage import schema

        versions = schema.expected_versions()
        self.assertGreaterEqual(schema.VERSION, 37)
        self.assertEqual(versions[35:37], [(36, schema.V36_DIGEST), (37, schema.V37_DIGEST)])
        self.assertEqual(schema._upgrade_start(versions[:36], versions), 37)
        self.assertIsNone(schema._upgrade_start(versions[:36] + [(37, "other")], versions))

    def test_expected_versions_end_with_version_38_and_a_missing_record_reruns_it(self):
        from agentos.storage import schema

        versions = schema.expected_versions()
        self.assertEqual(versions[37], (38, schema.V38_DIGEST))
        self.assertEqual(schema._upgrade_start(versions[:37], versions), 38)

    def test_scoped_clauses_narrow_only_the_nodes_the_columns_cover(self):
        from agentos.storage.query_documents import scoped_clauses

        reading = {"kind": "system_health.product_reading", "reading_digest": "d", "repository_identity": "r"}
        for node_type, payload, expected in (
                ("Event", reading, ["query_reading_digest=md5(%s)"]),
                ("Event", {**reading, "kind": "system_health.condition_recorded"}, []),
                ("Event", {"reading_digest": "d"}, []),
                ("Decision", {"title": "Infra watchdog"}, ["query_title=md5(%s)"]),
                ("Event", {"title": "Infra watchdog"}, []),
                ("Decision", {"title": 5}, [])):
            clauses, params = [], []
            scoped_clauses(node_type, payload, clauses, params)
            self.assertEqual(clauses, expected, (node_type, payload))
            self.assertEqual(len(params), len(expected))


class ReadingDigestTitleNativeTest(NativeCase):
    """The version 37 columns are complete for their nodes, and lookups through them match."""

    def node(self, type, payload):
        return self.graph.put_node(type, payload, {"creator": "fixture"})

    def stored(self, identity):
        return self.admin.execute("SELECT query_reading_digest,query_title FROM agentos.graph_nodes "
                                  "WHERE workspace_id=%s AND id=%s", (self.scope.workspace, identity)).fetchone()

    def test_backfill_restores_the_columns_the_trigger_fills(self):
        import hashlib
        from agentos.storage import schema

        def md5(text):
            return hashlib.md5(text.encode()).hexdigest()
        reading = self.node("Event", {"kind": schema.READING_KIND, "reading_digest": "one"})
        other = self.node("Event", {"kind": "system_health.condition_recorded", "reading_digest": "two"})
        decision = self.node("Decision", {"title": "Infra watchdog: stalled", "options": ["acknowledge"]})
        untitled = self.node("Decision", {"options": ["yes"]})
        self.assertEqual(self.stored(reading.id), (md5("one"), None))
        self.assertEqual(self.stored(other.id), (None, None))
        self.assertEqual(self.stored(decision.id), (None, md5("Infra watchdog: stalled")))
        self.assertEqual(self.stored(untitled.id), (None, None))
        # Rows written before version 37 have no digests.
        with self.admin.transaction():
            self.admin.execute("SET LOCAL session_replication_role=replica")
            self.admin.execute("UPDATE agentos.graph_nodes SET query_reading_digest=NULL,query_title=NULL "
                               "WHERE workspace_id=%s", (self.scope.workspace,))
        self.assertEqual(self.stored(reading.id), (None, None))
        self.admin.execute(schema.V37_BACKFILL)
        self.assertEqual(self.stored(reading.id), (md5("one"), None))
        self.assertEqual(self.stored(other.id), (None, None))
        self.assertEqual(self.stored(decision.id), (None, md5("Infra watchdog: stalled")))
        self.assertEqual(self.stored(untitled.id), (None, None))

    def test_product_reading_lookup_uses_the_digest_and_finds_the_same_event(self):
        from agentos.storage import schema
        from agentos.storage.node_reads import _select_query

        payload = {"kind": schema.READING_KIND, "reading_digest": "same", "repository_identity": "repo"}
        first = self.graph.put_node("Event", payload, {"creator": "agentos:system-health"})
        self.graph.put_node("Event", {**payload, "reading_digest": "newer"}, {"creator": "agentos:system-health"})
        query, _ = _select_query(self.graph, "Event", payload, {"creator": "agentos:system-health"}, (), None,
                                 schema.READING_KIND, 1, True, False, None, True)
        self.assertIn("query_reading_digest=md5(%s)", query)
        found = self.graph.events_with_kind_prefix(kind_prefix=schema.READING_KIND, payload_equals=payload,
                                                   creator="agentos:system-health", limit=1)
        self.assertEqual([node.id for node in found], [first.id])
        missing = self.graph.events_with_kind_prefix(kind_prefix=schema.READING_KIND,
            payload_equals={**payload, "reading_digest": "never"}, creator="agentos:system-health", limit=1)
        self.assertEqual(missing, [])


class CooldownHoldLookupIndexTest(NativeCase):
    """The delivery tick's newest cooldown per stream reads only cooldown rows.

    deferrals.holds_in runs on every delivery tick through open_holds. The
    journal had only (workspace_id,project_id,position) for a project, so the
    read filtered every journal row of the project by kind and sorted the
    cooldowns by stream. Version 36 orders the project's rows by kind, stream
    and newest version, the order DISTINCT ON keeps.
    """

    UNRELATED = 100_000

    def cooldown(self, run_id, stage, reset_epoch, *, project=None):
        from agentos.storage.delivery_polling import COOLDOWN, record
        graph = self.graph if project is None else ProjectGraph(self.database, self.scope, project)
        with graph.transaction() as tx:
            record(tx, COOLDOWN, {"mission_id": f"mission-{run_id}", "run_id": run_id, "stage": stage,
                                  "reset_epoch": reset_epoch, "quota": {"remaining": 0}, "delegated_by": None})

    def holds(self):
        """holds_in's result and the journal statement it ran, on the runtime role."""
        from agentos.storage.deferrals import holds_in
        from agentos.storage.query_documents import read_scope
        with read_scope(self.graph) as conn:
            recording = _RecordingConnection(conn)
            result = holds_in(recording, self.scope, self.project)
        statement, = [entry for entry in recording.statements if "FROM journal" in entry[0]]
        return sorted(result, key=lambda hold: (hold["run_id"], hold["stage"])), statement

    def expected(self):
        """The newest cooldown of each of this project's streams, from every journal row."""
        from agentos.storage.delivery_polling import COOLDOWN
        newest = {}
        for stream, version, body in self.admin.execute(
                "SELECT stream,version,body FROM agentos.journal WHERE workspace_id=%s AND project_id=%s AND kind=%s",
                (self.scope.workspace, self.project, COOLDOWN)):
            if stream not in newest or version > newest[stream][0]:
                newest[stream] = (version, json.loads(bytes(body))["payload"])
        return sorted(({"run_id": payload["run_id"], "stage": payload["stage"], "mission_id": payload["mission_id"],
                        "not_before": payload["reset_epoch"], "delegated_by": payload["delegated_by"],
                        "source": "native"} for _, payload in newest.values()),
                      key=lambda hold: (hold["run_id"], hold["stage"]))

    def unrelated_rows(self):
        """Other kinds in this project and cooldown-kind rows of the private project."""
        from agentos.storage.delivery_polling import COOLDOWN
        with self.admin.transaction():
            head = self.admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE",
                                      (self.scope.workspace,)).fetchone()[0]
            self.admin.execute(
                "INSERT INTO agentos.journal(workspace_id,position,id,project_id,principal_id,stream,version,kind,body,hash) "
                "SELECT %s,%s+i,gen_random_uuid(),CASE WHEN i%%10=0 THEN %s ELSE %s END,%s,"
                "'fixture:'||(i%%1000),i/1000,CASE WHEN i%%10=0 THEN %s ELSE "
                "(ARRAY['github.poll_completed','graph.node_created','workflow.transition'])[1+i%%3] END,"
                "convert_to('{}','UTF8'),md5(i::text) FROM generate_series(1,%s) i",
                (self.scope.workspace, head, self.private, self.project, self.scope.principal, COOLDOWN,
                 self.UNRELATED))
            self.admin.execute("UPDATE agentos.journal_heads SET position=position+%s WHERE workspace_id=%s",
                               (self.UNRELATED, self.scope.workspace))
        # A release analyzes the journal (deploy_state.query_posture); later
        # cooldowns are newer than those statistics.
        self.admin.execute("ANALYZE agentos.journal")

    def assert_selective(self, statement, *, matched):
        query, params = statement
        from agentos.storage.query_documents import read_scope
        for mode in ("stale", "fresh", "generic"):
            with self.subTest(statistics=mode, matched=matched):
                if mode == "fresh":
                    self.admin.execute("ANALYZE agentos.journal")
                with read_scope(self.graph) as conn:
                    nodes = runtime_plan(self, conn, query, params, generic=mode == "generic")
                scans, selecting = index_access(self, nodes, "journal", "journal_project_kind_stream", "kind = ")
                self.assertEqual(all("$" in node["Index Cond"] for node in selecting), mode == "generic", scans)
                self.assertEqual(rows_returned(scans), matched, scans)
                self.assertLess(rows_read(scans), 100, scans)

    def test_the_newest_cooldown_per_stream_is_kept_per_project(self):
        from agentos.storage.deferrals import open_holds
        self.assertEqual(self.holds()[0], [])
        self.cooldown("run-1", "observation", 100, project=self.private)
        for reset in (101, 103, 102):
            self.cooldown("run-1", "observation", reset)
        self.cooldown("run-1", "delivery", 200)
        self.cooldown("run-2", "observation", 50)
        holds, _ = self.holds()
        self.assertEqual(holds, self.expected())
        self.assertEqual([(hold["run_id"], hold["stage"], hold["not_before"]) for hold in holds],
                         [("run-1", "delivery", 200), ("run-1", "observation", 102), ("run-2", "observation", 50)])
        opened = open_holds(self.graph)
        self.assertEqual((opened["count"], opened["next_retry_at"]), (3, 50))
        private = ProjectGraph(self.database, self.scope, self.private)
        self.assertEqual([(hold["run_id"], hold["not_before"]) for hold in open_holds(private)["holds"]],
                         [("run-1", 100)])

    def test_fresh_install_and_reruns_keep_the_index_and_the_journal(self):
        from agentos.storage import schema
        self.cooldown("run-1", "observation", 100)

        def state():
            index = self.admin.execute("SELECT indexdef FROM pg_indexes WHERE schemaname='agentos' "
                                       "AND indexname='journal_project_kind_stream'").fetchone()
            journal = self.admin.execute("SELECT position,hash FROM agentos.journal WHERE workspace_id=%s "
                                         "ORDER BY position", (self.scope.workspace,)).fetchall()
            versions = self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()
            return index and index[0], journal, versions
        index, journal, versions = state()
        self.assertEqual(index, "CREATE INDEX journal_project_kind_stream ON agentos.journal USING btree "
                                "(workspace_id, project_id, kind, stream, version DESC)")
        self.assertEqual(versions, schema.expected_versions())
        self.assertTrue(journal)
        # An upgrade from version 35, then a rerun that finds the index already built.
        for drop_index in (True, False):
            with self.subTest(drop_index=drop_index), self.admin.transaction():
                if drop_index:
                    self.admin.execute("DROP INDEX agentos.journal_project_kind_stream")
                self.admin.execute("DELETE FROM agentos.schema_versions WHERE version=36")
                schema.install(self.admin, runtime_role="aos_runtime")
            self.assertEqual(state(), (index, journal, versions))
        schema.install(self.admin, runtime_role="aos_runtime")
        schema._upgrade_v36(self.admin)
        self.assertEqual(state(), (index, journal, versions))

    def test_idle_and_selective_reads_use_the_index_among_unrelated_rows(self):
        self.unrelated_rows()
        self.cooldown("run-1", "observation", 100, project=self.private)
        self.assertGreaterEqual(self.admin.execute(
            "SELECT count(*) FROM agentos.journal WHERE workspace_id=%s", (self.scope.workspace,)).fetchone()[0],
            self.UNRELATED)
        # Idle: this project has no cooldown at all.
        holds, statement = self.holds()
        self.assertEqual(holds, [])
        self.assert_selective(statement, matched=0)
        for reset in (101, 102):
            self.cooldown("run-1", "observation", reset)
        self.cooldown("run-2", "delivery", 300)
        holds, statement = self.holds()
        self.assertEqual(holds, self.expected())
        self.assertEqual([(hold["run_id"], hold["not_before"]) for hold in holds], [("run-1", 102), ("run-2", 300)])
        self.assert_selective(statement, matched=3)


class ReceiptRunLookupTest(NativeCase):
    """receipts_for_runs narrows by the indexed run digest and keeps the exact run comparison.

    Driver advances read their runs' Receipts. The read decoded every Receipt
    payload of the project to compare its run, so its cost grew with all
    delivery history instead of the runs asked for.
    """

    # The statement before version 36's change: the reference result.
    PAYLOAD_SCAN = ("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
                    "AND convert_from(payload,'UTF8')::jsonb->>'run'=ANY(%s) ORDER BY id")
    BULK = 100_000

    def receipt(self, payload, *, node_type="Receipt", project=None):
        graph = self.graph if project is None else ProjectGraph(self.database, self.scope, project)
        return graph.put_node(node_type, payload, {"creator": "fixture"}).id

    def lookup(self, run_ids):
        """The nodes receipts_for_runs returns and the statement it ran."""
        from agentos.storage import project_graph
        statements = []
        real = project_graph.complete_rows

        def recording(conn, query, parameters=()):
            statements.append((query, parameters))
            return real(conn, query, parameters)
        with mock.patch.object(project_graph, "complete_rows", recording):
            nodes = self.graph.receipts_for_runs(run_ids)
        statement, = statements
        return nodes, statement

    def reference(self, run_ids):
        with self.database.transaction(self.scope) as conn:
            return [row["id"] for row in conn.execute(self.PAYLOAD_SCAN, (self.scope.workspace, self.project,
                                                                          list(run_ids)))]

    def fixture(self):
        made = {"a-merged": self.receipt({"run": "run-a", "effect": "pull_request_merged"}),
                "a-closed": self.receipt({"run": "run-a", "effect": "pull_request_closed"}),
                "b": self.receipt({"run": "run-b", "effect": "pull_request_merged"}),
                "numeric": self.receipt({"run": 7, "effect": "pull_request_merged"}),
                "null": self.receipt({"run": None, "effect": "pull_request_merged"}),
                "missing": self.receipt({"effect": "pull_request_merged"})}
        self.receipt({"run": "run-a", "effect": "pull_request_merged"}, project=self.private)
        self.receipt({"kind": "fixture", "run": "run-a"}, node_type="Event")
        return made

    CASES = ([], ["run-absent"], ["run-a"], ["run-a", "run-a"], ["run-b", "run-a", "run-b"], ["7"],
             ["run-a", "7", "run-b", "run-absent"], ["", "null", "None"])

    def test_results_match_the_payload_comparison(self):
        made = self.fixture()
        for run_ids in self.CASES:
            with self.subTest(run_ids=run_ids):
                nodes, (query, _) = self.lookup(run_ids)
                self.assertIn("query_run=ANY(SELECT md5(value) FROM unnest(%s::text[]) value)", query)
                self.assertIn("query_payload->>'run'=ANY(%s)", query)
                self.assertNotIn("convert_from", query)
                self.assertEqual([node.id for node in nodes], self.reference(run_ids))
                self.assertEqual([node.id for node in nodes], sorted(node.id for node in nodes))
                self.assertTrue(all(node.type == "Receipt" for node in nodes))
        nodes, _ = self.lookup(iter(["run-b", "run-a"]))
        self.assertEqual({node.id for node in nodes}, {made["a-merged"], made["a-closed"], made["b"]})
        self.assertEqual({node.id for node in self.lookup(("7",))[0]}, {made["numeric"]})
        self.assertEqual(self.graph.require(made["missing"]).payload, {"effect": "pull_request_merged"})
        private = ProjectGraph(self.database, self.scope, self.private).receipts_for_runs(["run-a"])
        self.assertEqual([(node.type, node.payload["run"]) for node in private], [("Receipt", "run-a")])
        self.assertNotIn(private[0].id, {node.id for node in self.lookup(["run-a"])[0]})

    def test_a_receipt_without_a_query_document_keeps_the_payload_comparison(self):
        made = self.fixture()
        with self.admin.transaction():
            self.admin.execute("ALTER TABLE agentos.graph_nodes DISABLE TRIGGER graph_query_documents")
            self.admin.execute("UPDATE agentos.graph_nodes SET query_payload=NULL WHERE workspace_id=%s AND id=%s",
                               (self.scope.workspace, made["missing"]))
            self.admin.execute("ALTER TABLE agentos.graph_nodes ENABLE TRIGGER graph_query_documents")
        for run_ids in self.CASES:
            with self.subTest(run_ids=run_ids):
                nodes, (query, _) = self.lookup(run_ids)
                self.assertNotIn("query_run", query)
                self.assertIn("convert_from(payload,'UTF8')::jsonb->>'run'=ANY(%s)", query)
                self.assertEqual([node.id for node in nodes], self.reference(run_ids))

    def test_idle_and_selective_reads_use_the_run_index_among_unrelated_receipts(self):
        with self.admin.transaction():
            head = self.admin.execute("SELECT node_position FROM agentos.graph_heads WHERE workspace_id=%s FOR UPDATE",
                                      (self.scope.workspace,)).fetchone()[0]
            self.admin.execute(
                "INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,schema_version,"
                "payload,provenance,digest,created_at) "
                "SELECT %s,%s,'bulk-receipt-'||lpad(i::text,6,'0'),%s+i,'Receipt',1,"
                "convert_to(json_build_object('run','bulk-run-'||(i%%50000),'effect','pull_request_merged')::text,'UTF8'),"
                "convert_to('{\"creator\":\"fixture\"}','UTF8'),md5(i::text),'2026-11-01T00:00:00Z' "
                "FROM generate_series(1,%s) i", (self.scope.workspace, self.project, head, self.BULK))
            self.admin.execute("UPDATE agentos.graph_heads SET node_position=node_position+%s WHERE workspace_id=%s",
                               (self.BULK, self.scope.workspace))
        # A release analyzes graph_nodes (deploy_state.query_posture); the
        # looked-up Receipts arrive after those statistics.
        self.admin.execute("ANALYZE agentos.graph_nodes")
        made = self.fixture()
        self.assertGreaterEqual(self.admin.execute(
            "SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt'",
            (self.scope.workspace, self.project)).fetchone()[0], self.BULK)
        from agentos.storage.query_documents import available
        with self.database.transaction(self.scope) as conn:
            self.assertTrue(available(conn, self.scope, self.project, "Receipt"))
        # Idle reads first: nothing asked for, then only runs without Receipts.
        cases = (([], set()), (["run-absent", "run-absent"], set()),
                 (["run-a", "run-b", "run-a", "7"], {made["a-merged"], made["a-closed"], made["b"], made["numeric"]}),
                 (["bulk-run-17"], {"bulk-receipt-000017", "bulk-receipt-050017"}))
        for mode in ("stale", "fresh", "generic"):
            if mode == "fresh":
                self.admin.execute("ANALYZE agentos.graph_nodes")
            for run_ids, expected in cases:
                with self.subTest(statistics=mode, run_ids=run_ids):
                    nodes, (query, params) = self.lookup(run_ids)
                    self.assertEqual({node.id for node in nodes}, expected)
                    self.assertEqual([node.id for node in nodes], self.reference(run_ids))
                    with self.database.transaction(self.scope) as conn:
                        plan = runtime_plan(self, conn, query, params, generic=mode == "generic")
                    scans = [node for node in plan if node.get("Relation Name") == "graph_nodes"]
                    self.assertTrue(scans, plan)
                    self.assertFalse([node for node in scans if node["Node Type"] == "Seq Scan"], scans)
                    # Only the asked runs' Receipts reach the payload comparison.
                    self.assertEqual(rows_returned(scans), len(expected), scans)
                    self.assertLess(rows_read(scans), 100, scans)
                    if not run_ids:
                        # An empty list refutes every row: no index entry is read.
                        self.assertEqual(rows_read(scans), 0, scans)
                        continue
                    scans, selecting = index_access(self, plan, "graph_nodes", "graph_receipt_run_effect",
                                                    "query_run = ")
                    self.assertEqual(all("$" in node["Index Cond"] for node in selecting), mode == "generic", scans)


class AccessPolicySchemaTest(unittest.TestCase):
    """Version 41 replaces the access policies only, with no row-correlated membership test."""

    def test_version_41_only_replaces_policies_without_row_correlation(self):
        import hashlib
        import re
        from agentos.storage import schema

        ddl = schema.V41_DDL
        statements = [line for line in ddl.splitlines() if line]
        self.assertTrue(all(line.startswith(("DROP POLICY IF EXISTS ", "CREATE POLICY ")) for line in statements))
        self.assertEqual(len(statements), 2 * 27)
        tables = set(re.findall(r"CREATE POLICY \w+ ON agentos\.(\w+)", ddl))
        self.assertEqual(tables, (schema.WORKSPACE_TABLES - {"principals"}) | {
            "conversation_bindings", "queue_entries", "notification_attempted", "notification_unattempted",
            "goal_targets", "idea_heads", schema.QUEUE_GROOM_HEARTBEAT})
        # Membership and principal tests compare the bound settings, never a row column.
        self.assertNotRegex(ddl, r"\b[mp]\.\w+=(?![mp]\.)[a-z_]+\.")
        self.assertEqual(ddl.count("n.id=graph_edges.src OFFSET 0)"), 2)
        self.assertEqual(ddl.count("n.id=graph_edges.dst OFFSET 0)"), 2)
        self.assertEqual(schema.V41_DIGEST, hashlib.sha256(ddl.encode()).hexdigest())

    def test_version_41_runs_after_recorded_version_40(self):
        from agentos.storage import schema

        conn = mock.Mock()
        schema._upgrade_v41(conn)
        self.assertEqual(conn.execute.call_args_list[0].args, (schema.V41_DDL,))
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(41,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V41_DIGEST,))
        recorded = {39}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v40") as previous, \
                mock.patch.object(schema, "_upgrade_v41") as upgrade:
            schema._upgrade_current(conn, "runtime", start=41)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(40)
            schema._upgrade_current(conn, "runtime", start=40)
            upgrade.assert_called_once_with(conn)
        versions = schema.expected_versions()
        self.assertEqual(versions[39:41], [(40, schema.V40_DIGEST), (41, schema.V41_DIGEST)])
        self.assertEqual(schema._upgrade_start(versions[:40], versions), 41)

    def test_version_42_replaces_the_document_function_then_fills_missing_documents(self):
        from agentos.storage import schema

        conn = mock.Mock()
        schema._upgrade_v42(conn)
        self.assertEqual([call.args[0] for call in conn.execute.call_args_list[:2]],
                         [schema.V42_DDL, schema.V42_BACKFILL])
        query, params = conn.execute.call_args.args
        self.assertIn("VALUES(42,%s) ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V42_DIGEST,))
        # Only records without a document are rewritten, and only their derived columns.
        self.assertIn("WHERE query_payload IS NULL OR query_provenance IS NULL", schema.V42_BACKFILL)
        self.assertNotRegex(schema.V42_BACKFILL, r"SET\s+(payload|provenance|digest)\b")
        recorded = {40}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v41") as previous, \
                mock.patch.object(schema, "_upgrade_v42") as upgrade:
            schema._upgrade_current(conn, "runtime", start=42)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(41)
            schema._upgrade_current(conn, "runtime", start=41)
            upgrade.assert_called_once_with(conn)
        versions = schema.expected_versions()
        self.assertEqual(versions[41], (42, schema.V42_DIGEST))
        self.assertEqual(schema._upgrade_start(versions[:41], versions), 42)


class _RollBack(Exception):
    pass


class AccessPolicyNativeTest(NativeCase):
    """Row security keeps every access rule after version 41 and checks membership once per statement.

    The owner principal owns both projects; the reader reads only the first.
    An outsider has no membership, a revoked principal owned the first
    project, and a foreign principal owns a project in another workspace.
    """

    PROJECT_TABLES = ("graph_nodes", "graph_edges", "journal", "missions", "idea_heads",
                      "notification_unattempted", "queue_entries")
    WORKSPACE_TABLES = ("people", "projects", "memberships", "journal_heads", "graph_heads")

    def setUp(self):
        from agentos.storage.project_graph import ProjectGraph

        super().setUp()
        ws = self.scope.workspace
        person = self.identities.person(ws, "others")
        self.outsider = self.identities.principal(ws, person, provider="fixture", subject="outsider")
        self.revoked = self.identities.principal(ws, person, provider="fixture", subject="revoked")
        self.identities.membership(ws, self.project, self.revoked, "owner")
        self.identities.revoke(ws, self.revoked)
        self.foreign_ws = self.identities.workspace(self.id() + "-foreign")
        self.foreign = self.identities.principal(self.foreign_ws, self.identities.person(self.foreign_ws, "f"),
                                                 provider="fixture", subject="foreign")
        self.foreign_project = self.identities.project(self.foreign_ws, "foreign")
        self.identities.membership(self.foreign_ws, self.foreign_project, self.foreign, "owner")
        private = ProjectGraph(self.database, self.scope, self.private)
        self.a = self.graph.put_node("Idea", {"title": "a"}, {"creator": "fixture"})
        self.b = self.graph.put_node("Idea", {"title": "b"}, {"creator": "fixture"})
        self.graph.put_edge(self.a.id, self.b.id, "supersedes")
        self.hidden = private.put_node("Idea", {"title": "c"}, {"creator": "fixture"})
        # An edge of the first project whose end node lives in the private project.
        self.admin.execute("INSERT INTO agentos.graph_edges(workspace_id,project_id,id,src,dst,type,kind,created_at) "
                           "VALUES(%s,%s,1000000,%s,%s,'cites','derived','2026-11-25T00:00:00Z')",
                           (ws, self.project, self.a.id, self.hidden.id))
        self.mission("m-first")
        self.mission("m-private", graph=private)
        for project, mission in ((self.project, "m-first"), (self.private, "m-private")):
            position = self.admin.execute("SELECT source_position FROM agentos.missions WHERE workspace_id=%s "
                                          "AND id=%s", (ws, mission)).fetchone()[0]
            self.admin.execute("INSERT INTO agentos.queue_entries VALUES(%s,%s,%s,now(),0,0,%s)",
                               (ws, project, mission, position))
            self.admin.execute("INSERT INTO agentos.idea_heads(workspace_id,project_id,generation_id,family_root,"
                               "source_position,body) VALUES(%s,%s,%s,%s,0,'{}')", (ws, project, uuid4(), mission))
            self.admin.execute("INSERT INTO agentos.notification_unattempted(workspace_id,project_id,channel,"
                               "receipt_id,member_id) VALUES(%s,%s,'apns',%s,'member')", (ws, project, mission))

    @contextmanager
    def bound(self, principal, workspace=None):
        """A runtime transaction bound to the identity, without the access function's own check."""
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(self.runtime_dsn, autocommit=True, row_factory=dict_row) as conn, conn.transaction():
            conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                         (str(workspace or self.scope.workspace), str(principal)))
            yield conn

    def projects(self, conn, table):
        return {row["project"] for row in conn.execute(
            f"SELECT DISTINCT project_id AS project FROM agentos.{table}").fetchall()}

    def count(self, conn, table):
        return conn.execute(f"SELECT count(*) AS n FROM agentos.{table}").fetchone()["n"]

    def test_members_read_only_their_projects_and_edges_need_both_ends_visible(self):
        both, first = {self.project, self.private}, {self.project}
        for principal, expected in ((self.scope.principal, both), (self.reader, first)):
            with self.bound(principal) as conn:
                for table in self.PROJECT_TABLES:
                    with self.subTest(principal=principal, table=table):
                        # The private project has no edge of its own.
                        self.assertEqual(self.projects(conn, table), first if table == "graph_edges" else expected)
                self.assertEqual({row["id"] for row in conn.execute("SELECT id FROM agentos.projects")}, expected)
                edges = {(row["src"], row["dst"]) for row in conn.execute("SELECT src,dst FROM agentos.graph_edges")}
                self.assertIn((self.a.id, self.b.id), edges)
                # The edge into the private project is visible only with its end node.
                self.assertEqual((self.a.id, self.hidden.id) in edges, principal == self.scope.principal)

    def test_non_member_revoked_and_foreign_principals_see_no_project_row(self):
        # An unrevoked principal of a workspace sees that workspace's own rows
        # (people and heads) and nothing of a project it is not a member of.
        own = ("people", "journal_heads", "graph_heads")
        cases = ((self.outsider, None, self.scope.workspace), (self.revoked, None, None),
                 (self.foreign, self.foreign_ws, self.foreign_ws),
                 # A principal bound to a workspace it does not belong to.
                 (self.scope.principal, self.foreign_ws, None))
        for principal, workspace, visible in cases:
            with self.bound(principal, workspace) as conn:
                for table in self.PROJECT_TABLES + self.WORKSPACE_TABLES:
                    with self.subTest(principal=principal, workspace=workspace, table=table):
                        rows = conn.execute(f"SELECT * FROM agentos.{table}").fetchall()
                        if visible is None or table in self.PROJECT_TABLES or (
                                principal == self.outsider and table not in own):
                            self.assertEqual(rows, [])
                        else:
                            self.assertTrue(rows, table)
                            self.assertEqual({row["workspace_id"] for row in rows}, {visible})

    def test_reader_revoked_outsider_and_cross_workspace_writes_are_refused(self):
        import psycopg

        def insert(principal, project, workspace=None, row_workspace=None):
            row_workspace = row_workspace or workspace or self.scope.workspace
            with self.bound(principal, workspace) as conn:
                conn.execute("INSERT INTO agentos.idea_heads(workspace_id,project_id,generation_id,family_root,"
                             "source_position,body) VALUES(%s,%s,%s,'new',0,'{}')", (row_workspace, project, uuid4()))
                conn.execute("INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,"
                             "schema_version,payload,provenance,digest,created_at) VALUES(%s,%s,%s,1000000,'Idea',1,"
                             "'{}','{}','d','2026-11-25T00:00:00Z')", (row_workspace, project, f"new-{uuid4().hex}"))
                raise _RollBack()

        # The owner's writes pass both policies; the rollback discards them.
        with self.assertRaises(_RollBack):
            insert(self.scope.principal, self.private)
        for principal, project, workspace, row_workspace in (
                (self.reader, self.project, None, None), (self.revoked, self.project, None, None),
                (self.outsider, self.project, None, None),
                (self.scope.principal, self.foreign_project, None, self.foreign_ws),
                (self.foreign, self.project, self.foreign_ws, self.scope.workspace)):
            with self.subTest(principal=principal, project=project):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    insert(principal, project, workspace, row_workspace)
        with self.bound(self.reader) as conn, self.assertRaises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE agentos.missions SET state=state WHERE id='m-first'")

    def test_revocation_and_removed_membership_apply_to_the_next_transaction(self):
        with self.bound(self.reader) as conn:
            self.assertEqual(self.projects(conn, "graph_nodes"), {self.project})
        self.identities.remove_membership(self.scope.workspace, self.project, self.reader)
        with self.bound(self.reader) as conn:
            self.assertEqual(self.count(conn, "graph_nodes"), 0)
        with self.bound(self.scope.principal) as conn:
            self.assertEqual(self.projects(conn, "graph_nodes"), {self.project, self.private})
        self.identities.revoke(self.scope.workspace, self.scope.principal)
        with self.bound(self.scope.principal) as conn:
            for table in self.PROJECT_TABLES + self.WORKSPACE_TABLES:
                self.assertEqual(self.count(conn, table), 0, table)

    def test_membership_and_principal_checks_run_once_per_statement(self):
        for index in range(20):
            node = self.graph.put_node("Idea", {"title": f"t{index}"}, {"creator": "fixture"})
            self.graph.put_edge(self.a.id, node.id, "supersedes")
        self.admin.execute("ANALYZE agentos.graph_nodes,agentos.graph_edges")
        query = ("SELECT e.src,e.dst,n.id FROM agentos.graph_edges e JOIN agentos.graph_nodes n "
                 "ON n.workspace_id=e.workspace_id AND n.id=e.dst WHERE e.workspace_id=%s AND e.project_id=%s "
                 "AND e.src=%s AND n.query_payload->>'title' IS NOT NULL")
        for generic in (False, True):
            with self.subTest(generic=generic), self.database.transaction(self.scope) as conn:
                plan = runtime_plan(self, conn, query, (self.scope.workspace, self.project, self.a.id),
                                    generic=generic)
                checks = [node for node in plan if node.get("Relation Name") in ("memberships", "principals")]
                self.assertTrue(checks, plan)
                # Before version 41 the checks were SubPlans correlated to each row
                # (hashed, or run again in each edge's end-node lookups).
                self.assertEqual({node["Parent Relationship"] for node in checks}, {"InitPlan"}, checks)
                self.assertEqual({node["Actual Loops"] for node in checks}, {1}, checks)
