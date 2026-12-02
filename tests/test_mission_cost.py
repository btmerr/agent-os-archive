"""Product cost-report contract, derived from the frozen September 5 trial.

The trial copies stay frozen; this suite reports from native project data
and verifies that reporting leaves its nodes and edges unchanged.
"""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


ROOT = Path(__file__).resolve().parents[1]


class MissionCostAcceptanceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.configure_native_state(self.root / "state")
        self.path = self.state_root / "graph.sqlite3"
        self.mission = self.node("Mission", {"goal": "fixture"})

    def snapshot(self):
        """Read all project nodes and edges in one native snapshot."""
        with self.database.read_snapshot(self.scope) as connection:
            return tuple(connection.execute(
                f"SELECT * FROM {table} WHERE workspace_id=%s AND project_id=%s ORDER BY id",
                (self.scope.workspace, self.project),
            ).fetchall() for table in ("graph_nodes", "graph_edges"))

    def node(self, kind, payload, **provenance):
        return self.graph.put_node(kind, payload, {"creator": "fixture", **provenance})

    def run_record(self, tokens=None, cost=None, prepared=False):
        run = self.node("Run", {"engine": "codex", "prepared_candidate": prepared})
        self.graph.put_edge(self.mission.id, run.id, "executed_as")
        usage = self.node("Event", {"kind": "run.usage", "engine": "codex",
                                    "tokens": tokens, "cost_usd": cost})
        self.graph.put_edge(run.id, usage.id, "produced")
        return run, usage

    def invoke(self, mission_id=None, graph_path=None, text=False):
        self.assertTrue((ROOT / "tools/mission_cost.py").is_file(), "candidate CLI is absent")
        args = [sys.executable, "-B", str(ROOT / "tools/mission_cost.py"),
                mission_id or self.mission.id, "--graph", str(graph_path or self.path)]
        if not text:
            args.append("--json")
        return subprocess.run(args, text=True, capture_output=True, timeout=20)

    def report(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_planning_and_review_provider_receipts_are_included(self):
        conversation = self.node("Conversation", {"turns": [{"role": "oracle", "tokens": 10,
            "usage": {"tokens": 10, "cost_usd": 0.2, "engine": "claude"}}]})
        self.mission = self.node("Mission", {"goal": "fixture"}, conversation=conversation.id)
        run, _ = self.run_record(20, 0.3)
        review = self.node("Review", {"usage_observations": [
            {"engine": "codex", "tokens": 30, "cost_usd": 0.1, "effective_model": "fixture"}]})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        report = self.report()
        self.assertAlmostEqual(report["observed_cost_usd"], 0.6)
        self.assertTrue(report["cost_complete"])
        self.assertEqual(report["phases"]["review"]["observed_tokens"], 30)

    def test_cost_retries_corrections_planning_reviews_and_readonly(self):
        old = self.node("Conversation", {"engine": "codex", "turns": [
            {"role": "oracle", "tokens": 10}]})
        current = self.node("Conversation", {"engine": "codex", "turns": [
            {"role": "oracle", "tokens": 10},
            {"role": "owner", "text": "yes"},
            {"role": "oracle", "tokens": 20}]})
        self.graph.put_edge(current.id, old.id, "supersedes")
        self.mission = self.node("Mission", {"goal": "fixture"}, conversation=old.id)
        first, initial = self.run_record(999, 99)
        correction = self.node("Event", {"kind": "run.usage", "engine": "codex",
                                         "tokens": 100, "cost_usd": 1.25})
        self.graph.put_edge(correction.id, initial.id, "supersedes")
        self.graph.put_edge(first.id, correction.id, "produced")
        zero, _ = self.run_record(0, 0)
        missing, _ = self.run_record(True, -3)
        self.run_record(9999, 9999, prepared=True)
        review = self.node("Review", {"verdict": "APPROVE", "cost_usd": 999})
        self.graph.put_edge(first.id, review.id, "reviewed_by")
        self.graph.put_edge(zero.id, review.id, "reviewed_by")
        before = self.snapshot()
        report = self.report()
        after = self.snapshot()
        self.assertEqual(before, after)
        self.assertEqual(report["mission_id"], self.mission.id)
        self.assertEqual(report["observed_cost_usd"], 1.25)
        self.assertFalse(report["cost_complete"])
        phases = report["phases"]
        self.assertEqual(phases["planning"]["record_count"], 2)
        self.assertEqual(phases["planning"]["observed_tokens"], 30)
        self.assertIsNone(phases["planning"]["observed_cost_usd"])
        self.assertEqual(phases["execution"]["record_count"], 3)
        self.assertEqual(phases["execution"]["observed_tokens"], 100)
        self.assertEqual(phases["execution"]["unknown_cost_records"], 1)
        self.assertEqual(phases["review"]["record_count"], 1)
        self.assertIsNone(phases["review"]["observed_cost_usd"])
        sources = {s["source_id"]: s for s in report["sources"]}
        self.assertEqual(set(sources), {first.id, zero.id, missing.id, review.id,
                                       current.id + ":0", current.id + ":2"})
        self.assertEqual(sources[first.id]["usage_event_id"], correction.id)
        self.assertEqual(sources[zero.id]["cost_usd"], 0)
        self.assertIsNone(sources[missing.id]["tokens"])
        self.assertTrue(sources[missing.id]["unknown_reason"])
        self.assertTrue(sources[review.id]["unknown_reason"])

    def test_unknown_is_not_free_and_text_is_actionable(self):
        report = self.report()
        self.assertIsNone(report["observed_cost_usd"])
        self.assertFalse(report["cost_complete"])
        self.assertTrue(any("review" in s.lower() for s in report["limitations"]))
        text = self.invoke(text=True)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn(self.mission.id, text.stdout)
        self.assertIn("unknown", text.stdout.lower())

    def test_bad_inputs_do_not_initialize_or_traceback(self):
        absent = self.root / "absent.sqlite3"
        for result in (self.invoke(graph_path=absent),
                       self.invoke(mission_id="does-not-exist"),
                       self.invoke(mission_id=self.node("Event", {"kind": "test"}).id)):
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())
            self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(absent.exists())


if __name__ == "__main__":
    unittest.main()
