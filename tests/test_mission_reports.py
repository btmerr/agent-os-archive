"""Product report integration checks, separate from frozen trial acceptance."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


ROOT = Path(__file__).resolve().parents[1]


class MissionReportIntegrationTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.configure_native_state(self.root / "state")

    def snapshot(self):
        """Read all project nodes and edges in one native snapshot."""
        with self.database.read_snapshot(self.scope) as connection:
            return tuple(connection.execute(
                f"SELECT * FROM {table} WHERE workspace_id=%s AND project_id=%s ORDER BY id",
                (self.scope.workspace, self.project),
            ).fetchall() for table in ("graph_nodes", "graph_edges"))

    def invoke(self, report, mission_id, path):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / f"tools/mission_{report}.py"),
             mission_id, "--graph", str(path), "--json"],
            text=True, capture_output=True, check=False,
        )

    def test_reports_read_committed_native_rows_without_changing_source(self):
        path = self.state_root / "graph.sqlite3"
        provenance = {"creator": "test"}
        mission = self.graph.put_node("Mission", {"goal": "fixture"}, provenance)
        run = self.graph.put_node("Run", {"engine": "codex"}, provenance)
        self.graph.put_edge(mission.id, run.id, "executed_as")
        usage = self.graph.put_node("Event", {
            "kind": "run.usage", "tokens": 100, "cost_usd": 1.25,
        }, provenance)
        self.graph.put_edge(run.id, usage.id, "produced")
        before = self.snapshot()
        for report in ("cost", "timeline"):
            with self.subTest(report=report):
                result = self.invoke(report, mission.id, path)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["mission_id"], mission.id)
                if report == "cost":
                    self.assertEqual(payload["observed_cost_usd"], 1.25)
                    self.assertFalse(payload["cost_complete"])
                else:
                    self.assertEqual(payload["state"], "SPEC_READY")
                    execution = [item for item in payload["intervals"]
                                 if item["phase"] == "execution"]
                    self.assertEqual(execution[0]["status"], "unknown")
                    self.assertIsNone(execution[0]["duration_seconds"])
                self.assertEqual(self.snapshot(), before)

    def test_missing_or_corrupt_source_is_not_initialized(self):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            missing = Path(tmp) / "missing.sqlite3"
            corrupt = Path(tmp) / "corrupt.sqlite3"
            corrupt.write_bytes(b"not a database")
            for report in ("cost", "timeline"):
                for path in (missing, corrupt):
                    with self.subTest(report=report, path=path.name):
                        result = self.invoke(report, "missing-mission", path)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertTrue(result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(missing.exists())
            self.assertEqual(corrupt.read_bytes(), b"not a database")


if __name__ == "__main__":
    unittest.main()
