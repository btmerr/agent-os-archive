import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest import mock


# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from native_case import refuse_sqlite_graph

from agentos.plan_lift import estimate_plan_lift
from agentos.routing_ledger import (CLASSIFIER_VERSION, LEDGER_MERGED_THRESHOLD,
                                    MISSION_CLASSES)


def payload(paths, *, files=10, diff=1000, engine="codex", size=None,
            planning_effort=None, reviewer_tier=None):
    body = {"goal": "one", "writable_paths": paths,
            "verification_commands": [["python3", "-m", "unittest"]],
            "limits": {"max_files": files, "max_diff_lines": diff},
            "engine": engine}
    if size is not None:
        body["routing"] = {"size": size, "selected": {
            "executor": engine,
            "planning_effort": planning_effort or "medium",
            "reviewer_tier": reviewer_tier or "standard"}}
    return body


UNCERTAINTY_KEYS = {"sample_n", "confidence", "provider_version_changed",
                    "rate_card_version_changed", "missing_usage_evidence"}


def admit_every_snapshot(case):
    """The core's background write budget meters this whole process on Linux
    (/proc/self/io), and seeding a native fixture writes well over a minute's
    budget, so every snapshot export was skipped there. These tests are not
    about the budget; tests/test_write_budget.py is."""
    case.enterContext(mock.patch("agentos.storage.write_budget.admit", return_value=None))


class PlanLiftTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        admit_every_snapshot(self)
        # The native scoreboard snapshot reads the state root.
        self.graph.state_root = self.root
        self.rows = []


    def mission(self, *, state="FAILED", engine="codex", paths=None,
                files=2, diff=100, size=None, planning_effort=None,
                reviewer_tier=None, mission_class="bounded-fix"):
        body = payload(paths or ["agentos/tiny.py"], files=files, diff=diff,
                       engine=engine, size=size,
                       planning_effort=planning_effort,
                       reviewer_tier=reviewer_tier)
        body.update({"mission_class": mission_class,
                     "mission_class_version": CLASSIFIER_VERSION})
        # The native scoreboard reads workflow mission rows, so each Mission
        # is a real workflow mission that report() moves to its final state.
        node = super().mission(f"mission-{len(self.rows) + 1}", goal=body["goal"],
                               payload=body)
        self.rows.append({"mission_id": node.id, "state": state, "run_id": None})
        return node

    def add_run(self, mission, *, cost="missing", wall_time=None):
        node = self.graph.put_node("Run", {"engine": mission.payload["engine"]},
                                   {"creator": "agentos"})
        self.graph.put_edge(mission.id, node.id, "executed_as")
        next(row for row in self.rows
             if row["mission_id"] == mission.id)["run_id"] = node.id
        if cost != "missing" or wall_time is not None:
            usage = {"kind": "run.usage", "engine": mission.payload["engine"]}
            if cost != "missing":
                usage["cost_usd"] = cost
            if wall_time is not None:
                usage["wall_time_seconds"] = wall_time
            event = self.graph.put_node("Event", usage, {"creator": "agentos"})
            self.graph.put_edge(node.id, event.id, "produced")
        return node

    def merge(self, run):
        pr = self.graph.put_node("PullRequest", {}, {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node("Receipt", {"effect": "merge", "run": run.id},
                                      {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def decide(self, mission):
        decision = self.graph.put_node("Decision", {
            "options": ["approve", "revise"], "mission_digest": "x"},
            {"creator": "agentos"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        return decision

    #: Workflow steps from SPEC_READY to each final state these tests use.
    PATHS = {
        "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"),
                   ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                   ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
        "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"),
                   ("FAILED", "provider_failed")),
    }

    def report(self):
        for row in self.rows:
            if self._version(row["mission_id"], self.graph) == 0:
                self.advance(row["mission_id"], *self.PATHS[row["state"]],
                             run_id=row["run_id"])
        return estimate_plan_lift(self.graph, self.rows)

    def test_all_classes_grouped_with_uncertainty_fields(self):
        cases = {
            "ui-proofed": dict(paths=["agentos/web/app.js"], files=10, diff=1000),
            "hardest-design": dict(paths=["docs/design/work-canvas.md"], files=1, diff=100),
            "research": dict(paths=["corpus/research/release.md"], files=1, diff=100),
            "docs-sweep": dict(paths=["docs/a.md", "docs/b.md"], files=10, diff=1000),
            "adapter": dict(paths=["agentos/runner/codex.py"], files=10, diff=1000),
            "graph-module": dict(paths=["agentos/graph.py"], files=10, diff=1000),
            "test-infra": dict(paths=["tests/test_gate.py", "tools/gate.py"],
                               files=10, diff=1000),
            "enforcement-core": dict(paths=["agentos/service.py"], files=10, diff=1000),
            "product-surface": dict(paths=["agentos/work_product.py"], files=10, diff=1000),
            "analytics-read-side": dict(paths=["agentos/factory_analytics.py"],
                                         files=10, diff=1000),
            "service-core": dict(paths=["agentos/chunking.py"], files=10, diff=1000),
            "bounded-fix": dict(paths=["agentos/tiny.py"], files=2, diff=100),
        }
        self.assertEqual(set(cases), set(MISSION_CLASSES))
        for mission_class, kwargs in cases.items():
            mission = self.mission(state="MERGED", mission_class=mission_class,
                                   **kwargs)
            run = self.add_run(mission, cost=1.0, wall_time=120.0)
            self.merge(run)
        report = self.report()
        self.assertEqual(set(report["classes"]), set(MISSION_CLASSES))
        self.assertEqual(report["class_order"], list(MISSION_CLASSES))
        self.assertEqual(report["missions_observed"], len(MISSION_CLASSES))
        self.assertTrue(report["advisory_only"])
        json.dumps(report)  # the CLI prints this verbatim — must serialize
        for mission_class in MISSION_CLASSES:
            with self.subTest(mission_class):
                result = report["classes"][mission_class]
                self.assertEqual(result["baseline"]["sample_n"], 1)
                self.assertEqual(result["baseline"]["merged_n"], 1)
                self.assertEqual(result["baseline"]["success_rate"], 1.0)
                for block in ("baseline", "instability", "sensitivity",
                              "cost", "attention"):
                    self.assertIn(block, result)
                    self.assertIn("uncertainty", result[block])
                    self.assertEqual(
                        UNCERTAINTY_KEYS & set(result[block]["uncertainty"]),
                        UNCERTAINTY_KEYS)
                sensitivity = result["sensitivity"]
                self.assertIn("by_size_judgment", sensitivity)
                self.assertIn("wall_time_seconds",
                              sensitivity["by_horizon"])
                self.assertIn("diff_lines_envelope",
                              sensitivity["by_horizon"])

    def test_lift_threshold_marks_insufficient_sample(self):
        for _ in range(LEDGER_MERGED_THRESHOLD):
            mission = self.mission(state="MERGED", engine="codex",
                                   planning_effort="low", size="small-code")
            run = self.add_run(mission, cost=1.0)
            self.merge(run)
        for _ in range(LEDGER_MERGED_THRESHOLD - 1):
            mission = self.mission(state="FAILED", engine="grok",
                                   planning_effort="high", size="small-code")
            self.add_run(mission, cost=0.5)
        report = self.report()
        result = report["classes"]["bounded-fix"]
        baseline = result["baseline"]
        self.assertEqual(baseline["sample_n"], 2 * LEDGER_MERGED_THRESHOLD - 1)
        self.assertEqual(baseline["success_rate"],
                         round(LEDGER_MERGED_THRESHOLD
                               / (2 * LEDGER_MERGED_THRESHOLD - 1), 3))
        lift = result["lift"]
        self.assertEqual(lift["threshold"], LEDGER_MERGED_THRESHOLD)
        sufficient = lift["dimensions"]["engine"]["codex"]
        self.assertFalse(sufficient["insufficient_sample"])
        self.assertIsNotNone(sufficient["lift_delta_vs_baseline"])
        self.assertEqual(sufficient["lift_delta_vs_baseline"],
                         round(1.0 - baseline["success_rate"], 3))
        insufficient = lift["dimensions"]["engine"]["grok"]
        self.assertTrue(insufficient["insufficient_sample"])
        self.assertIsNone(insufficient["lift_delta_vs_baseline"])
        # The same gate binds the planning_effort dimension.
        effort = lift["dimensions"]["planning_effort"]
        self.assertFalse(effort["low"]["insufficient_sample"])
        self.assertTrue(effort["high"]["insufficient_sample"])
        self.assertIsNone(effort["high"]["lift_delta_vs_baseline"])
        # The sufficient engine cell embeds the canonical ledger view.
        self.assertIsNotNone(sufficient["ledger"])
        self.assertEqual(sufficient["ledger"]["merged_rate"], 1.0)

    def test_exactly_threshold_observations_is_sufficient(self):
        for _ in range(LEDGER_MERGED_THRESHOLD):
            mission = self.mission(state="MERGED", engine="codex")
            run = self.add_run(mission, cost=1.0)
            self.merge(run)
        cells = self.report()["classes"]["bounded-fix"]["lift"]["dimensions"]
        cell = cells["engine"]["codex"]
        self.assertFalse(cell["insufficient_sample"])
        self.assertEqual(cell["lift_delta_vs_baseline"], 0.0)

    def test_instability_cost_and_attention_figures(self):
        quick = self.mission(state="MERGED")
        run = self.add_run(quick, cost=1.0, wall_time=60.0)
        self.merge(run)
        slow = self.mission(state="MERGED")
        first = self.add_run(slow, cost=2.0, wall_time=5000.0)
        second = self.add_run(slow, cost=3.0, wall_time=100.0)
        third = self.add_run(slow, cost=4.0, wall_time=100.0)
        self.merge(third)
        self.decide(slow)
        self.decide(slow)
        failed = self.mission(state="FAILED")
        self.add_run(failed)  # no usage event: missing-usage evidence
        result = self.report()["classes"]["bounded-fix"]
        instability = result["instability"]
        self.assertEqual(instability["attempts_mean"], round(5 / 3, 3))
        self.assertEqual(instability["attempts_max"], 3)
        self.assertEqual(instability["median_attempts_to_merge"], 2.0)
        self.assertEqual(instability["rerun_rate"], round(1 / 3, 3))
        cost = result["cost"]
        self.assertEqual(cost["cost_per_merged_usd"], 5.0)
        self.assertEqual(cost["merged_n"], 2)
        self.assertEqual(cost["merged_costed_n"], 2)
        self.assertEqual(cost["merged_uncosted_n"], 0)
        attention = result["attention"]
        self.assertEqual(attention["decisions_mean"], 0.667)
        self.assertEqual(attention["decisions_total"], 2)
        self.assertTrue(result["baseline"]["uncertainty"]
                        ["missing_usage_evidence"])
        horizon = result["sensitivity"]["by_horizon"]["wall_time_seconds"]
        self.assertIn("<15m", horizon)
        self.assertIn("1-4h", horizon)
        self.assertIn("unobserved", horizon)

    def test_unpriced_merged_mission_is_excluded_from_cost(self):
        merged = self.mission(state="MERGED")
        run = self.add_run(merged)  # run with no usage event at all
        self.merge(run)
        result = self.report()["classes"]["bounded-fix"]
        cost = result["cost"]
        self.assertIsNone(cost["cost_per_merged_usd"])
        self.assertEqual(cost["merged_costed_n"], 0)
        self.assertEqual(cost["merged_uncosted_n"], 1)
        self.assertTrue(cost["uncertainty"]["missing_usage_evidence"])

    def test_empty_graph_reports_zero_sample_classes(self):
        report = self.report()
        for mission_class in MISSION_CLASSES:
            result = report["classes"][mission_class]
            self.assertEqual(result["baseline"]["sample_n"], 0)
            self.assertIsNone(result["baseline"]["success_rate"])
            self.assertEqual(result["baseline"]["uncertainty"]["confidence"],
                             "none")
            self.assertEqual(result["lift"]["dimensions"]["engine"], {})


class ReportGraphInputTests(NativeGraphCase):
    """Regression coverage for the shared report-graph input policy that
    tools/plan_lift_report.py (and the other graph-backed report CLIs)
    use to read live state: agentos.report_graph.open_report_graph.
    SQLite graph files exist only as report snapshots of the native graph."""

    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        admit_every_snapshot(self)
        self.tmp_path = self.root / "state"
        self.tmp_path.mkdir()

    def snapshot(self):
        """A report snapshot of one native Mission at the state root's graph path."""
        from agentos.storage.report_snapshot import export_snapshot

        self.graph.put_node(
            "Mission", payload(["agentos/tiny.py"]), {"creator": "oracle"})
        source = self.tmp_path / "graph.sqlite3"
        export_snapshot(None, source, graph=self.graph)
        return source

    def test_sqlite_graph_without_native_config_is_refused_without_touching_source(self):
        from agentos.report_graph import (
            ReportGraphError, current_graph_snapshot, native_report_graph,
            open_report_connection, open_report_graph)

        source = self.snapshot()
        before = sorted((path.name, path.read_bytes())
                        for path in self.tmp_path.iterdir())
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            for opener in (open_report_graph, open_report_connection,
                           native_report_graph):
                with self.subTest(opener=opener.__name__):
                    with self.assertRaisesRegex(ReportGraphError,
                                                "native_graph_required"):
                        with opener(source, explicit=False):
                            pass
            with self.assertRaisesRegex(ReportGraphError, "native_graph_required"):
                with current_graph_snapshot(self.tmp_path):
                    pass
        after = sorted((path.name, path.read_bytes())
                       for path in self.tmp_path.iterdir())
        self.assertEqual(
            before, after, "refusing a SQLite graph must not alter its files")

    def test_explicit_stable_copy_rejects_writes(self):
        from agentos.report_graph import open_report_graph

        source = self.snapshot()

        with open_report_graph(source, explicit=True) as stable:
            # The snapshot reader has no write surface, and its immutable
            # connection refuses a raw write.
            for name in ("put_node", "put_edge", "transaction"):
                self.assertFalse(hasattr(stable, name), name)
            with self.assertRaises(sqlite3.Error):
                stable.operational().execute(
                    "DELETE FROM nodes WHERE type='Mission'")

    def test_missing_graph_raises_report_graph_error(self):
        from agentos.report_graph import ReportGraphError, open_report_graph

        missing = self.tmp_path / "missing.sqlite3"
        with self.assertRaises(ReportGraphError):
            with open_report_graph(missing, explicit=False):
                pass
        with self.assertRaises(ReportGraphError):
            with open_report_graph(missing, explicit=True):
                pass

    def test_corrupt_graph_snapshot_raises_report_graph_error(self):
        from agentos.report_graph import ReportGraphError, open_report_graph

        corrupt = self.tmp_path / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a sqlite database")
        with self.assertRaises(ReportGraphError):
            with open_report_graph(corrupt, explicit=False):
                pass

    def test_snapshot_of_a_root_without_postgresql_is_refused(self):
        from agentos.report_graph import ReportGraphError, snapshot_graph

        source = self.tmp_path / "graph.sqlite3"
        source.write_bytes(b"")
        target = self.tmp_path / "snapshot.sqlite3"
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            with self.assertRaisesRegex(ReportGraphError, "native_graph_required"):
                snapshot_graph(source, target)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
