"""Export allowlist/validation checks without a database or analytics runtime."""

import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from agentos.storage.database import Scope, StorageError
from agentos.storage.exports import export_project, node_summary, read_manifest, _journal_summary


class ExportSummaryTests(unittest.TestCase):
    def test_imported_workflow_export_includes_state_without_archive_or_payload(self):
        row = {"position": 10, "id": uuid4(), "kind": "mission.baseline", "version": 42,
               "recorded_at": datetime.now(timezone.utc), "hash": "fixture", "body": json.dumps({"payload": {
                   "mission_id": "mission", "state": "RUNNING", "goal": "PRIVATE", "legacy_ref": "PRIVATE"}}).encode()}
        summary = _journal_summary(row)
        self.assertEqual("mission", summary["mission_id"])
        self.assertEqual("RUNNING", summary["state"])
        self.assertEqual(42, summary["version"])
        self.assertNotIn("PRIVATE", json.dumps(summary))

    def row(self, payload, type="Event"):
        return {"id": "fixture", "source_order": 1, "type": type, "created_at": "2026-09-07T12:00:00Z",
                "digest": "digest", "payload": json.dumps(payload).encode()}

    def test_raw_bodies_are_not_analytical_columns(self):
        summary = node_summary(self.row({"goal": "SECRET", "prompt": "SECRET", "token": "SECRET"}, type="Mission"))
        self.assertNotIn("SECRET", json.dumps(summary))
        self.assertEqual("Mission", summary["type"])
        self.assertIsNone(summary["cost_usd"])

    def test_usage_normalization_preserves_missingness(self):
        self.assertEqual(2.5, node_summary(self.row({"kind": "run.usage", "cost_usd": 2.5}))["cost_usd"])
        self.assertIsNone(node_summary(self.row({"kind": "run.usage", "cost_usd": True}))["cost_usd"])
        self.assertIsNone(node_summary(self.row({"kind": "unrelated", "cost_usd": 20}))["cost_usd"])

    def test_parent_traversal_refused_before_connecting(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(ValueError, "invalid_export_parent"):
            export_project("not-a-database", Scope(uuid4(), uuid4()), uuid4(), root, previous="../elsewhere")

    def test_public_directory_refused(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root.chmod(0o755)
        with self.assertRaisesRegex(StorageError, "not_private"):
            read_manifest(root)
