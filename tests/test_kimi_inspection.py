"""Offline acceptance-inspector proof over invented evidence; no provider runs."""
import json
from pathlib import Path
import sys
import tempfile

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_case import NativeCase, refuse_sqlite_graph

from agentos.storage.report_snapshot import export_snapshot
from tools.verify_kimi_live import inspect


class KimiInspectionTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())

    def test_requires_success_usage_and_independent_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "graph.sqlite3"
            mission = self.graph.put_node("Mission", {}, {"creator": "fixture"})
            run = self.graph.put_node("Run", {"engine": "kimi", "run_dir": str(root)}, {"creator": "fixture"})
            self.graph.put_edge(mission.id, run.id, "executed_as", kind="asserted")
            evidence = self.graph.put_node("Evidence", {"passed": True}, {"creator": "fixture"})
            self.graph.put_edge(run.id, evidence.id, "produced", kind="asserted")
            usage = self.graph.put_node("Event", {"kind": "run.usage", "tokens": 7, "session_id": "fixture"}, {"creator": "fixture"})
            self.graph.put_edge(run.id, usage.id, "produced", kind="asserted")
            review = self.graph.put_node("Review", {"approve": True, "reviewer_engine": "fixture-reviewer"}, {"creator": "fixture"})
            self.graph.put_edge(run.id, review.id, "reviewed_by", kind="asserted")
            # The inspector reads a read-only report snapshot, never a live graph.
            export_snapshot(None, database, graph=self.graph)
            (root / "outcome").write_text(json.dumps({"status": "succeeded", "provider_exit_code": 0}))
            before = database.read_bytes()
            report = inspect(mission.id, db_path=database)
            self.assertTrue(report["ok"], report)
            self.assertEqual(database.read_bytes(), before)
            (root / "outcome").write_text(json.dumps({"status": "provider_failed", "provider_exit_code": 1}))
            report = inspect(mission.id, db_path=database)
            self.assertFalse(report["ok"])
            self.assertIn("Kimi Run provider exit is not authoritative success", report["failures"])
