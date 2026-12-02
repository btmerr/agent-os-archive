"""Portfolio facts on the native backend: the same contract test_portfolio holds for SQLite."""

import json
import unittest

from agentos.storage.portfolio_report import resource
from tests.native_case import NativeCase

RUNNING = (("APPROVED", "approve"), ("RUNNING", "launch"))
MERGED = RUNNING + (("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                    ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"))


class PortfolioNativeTest(NativeCase):
    def report(self, graph=None, **kwargs):
        result = resource(graph or self.graph, **kwargs)
        self.assertTrue(result["available"] and result["error"] is None, result)
        return result["value"]

    def delivery(self, mission, *, kind="asserted", effect="merge", graph=None):
        graph = graph or self.graph
        run = graph.put_node("Run", {}, {"creator": "fixture"})
        graph.put_edge(mission.id, run.id, "executed_as", kind=kind, method="fixture" if kind == "derived" else None)
        receipt = graph.put_node("Receipt", {"effect": effect, "run": run.id}, {"creator": "fixture"})
        return receipt, run

    def test_state_counts_sections_and_truncation(self):
        for name, steps in (("m-running", RUNNING), ("m-waiting", RUNNING + (("WAITING", "amendment_requested"),)),
                            ("m-merged", MERGED)):
            self.mission(name, payload={"repository": {"root": "/repo/a"}})
            self.advance(name, *steps)
        result = self.report(limit=1)
        self.assertEqual(result["active"]["total"], 2)
        self.assertTrue(result["active"]["truncated"])
        self.assertEqual(result["attention"]["total"], 1)
        self.assertEqual(result["attention"]["items"][0]["mission_id"], "m-waiting")
        self.assertEqual(result["projects"][0]["state_counts"], {"MERGED": 1, "RUNNING": 1, "WAITING": 1})
        self.assertEqual(result["delivery"]["mission_count"], 0)
        self.assertIsNone(result["cost"]["total_cost_usd"])

    def test_blocked_terminal_mission_does_not_request_attention(self):
        self.mission("m-cancelled")
        self.advance("m-cancelled", ("CANCELLED", "cancel", "old failure"))
        self.mission("m-blocked")
        self.advance("m-blocked", *RUNNING, ("WAITING", "amendment_requested"), ("WAITING", "delivery_blocked", "paused"))
        result = self.report()
        self.assertEqual([item["mission_id"] for item in result["attention"]["items"]], ["m-blocked"])
        self.assertEqual(result["attention"]["items"][0]["blocked_reason"], "paused")

    def test_delivery_requires_merge_receipt_on_asserted_lineage(self):
        mission = self.mission("m-delivered")
        receipt, run = self.delivery(mission)
        self.delivery(mission, kind="derived")
        self.delivery(mission, effect="pull_request")
        result = self.report()["delivery"]
        self.assertEqual(result["receipt_count"], 1)
        self.assertEqual(result["mission_count"], 1)
        self.assertEqual(result["items"][0]["receipt_id"], receipt.id)
        self.assertEqual(result["items"][0]["run_id"], run.id)

    def test_receipts_outside_the_window_are_not_counted(self):
        receipt, _ = self.delivery(self.mission("m-old"))
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.graph_nodes SET created_at=%s WHERE id=%s",
                               ("2000-01-01T00:00:00.000Z", receipt.id))
        self.assertEqual(self.report()["delivery"]["receipt_count"], 0)
        self.assertEqual(self.report(days=3650)["delivery"]["receipt_count"], 0)
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.graph_nodes SET created_at=%s WHERE id=%s",
                               ("2999-01-01T00:00:00.000Z", receipt.id))
        self.assertEqual(self.report()["delivery"]["receipt_count"], 0)

    def test_cost_uses_latest_asserted_usage_and_exposes_missing_coverage(self):
        mission = self.mission("m-cost")
        _, run = self.delivery(mission)
        for cost in (2.0, 1.25):
            usage = self.graph.put_node("Event", {"kind": "run.usage", "cost_usd": cost}, {"creator": "fixture"})
            self.graph.put_edge(run.id, usage.id, "produced")
        derived = self.graph.put_node("Event", {"kind": "run.usage", "cost_usd": 999}, {"creator": "fixture"})
        self.graph.put_edge(run.id, derived.id, "produced", kind="derived", method="fixture")
        self.delivery(mission)  # one unpriced run
        cost = self.report()["cost"]
        self.assertEqual(cost["observed_cost_usd"], 1.25)
        self.assertIsNone(cost["total_cost_usd"])
        self.assertEqual(cost["coverage"], .5)
        self.assertEqual(cost["unpriced_runs"], 1)

    def test_report_is_json_serializable_with_live_rows(self):
        self.mission("m-json")
        self.advance("m-json", *RUNNING)
        result = resource(self.graph)
        json.dumps(result, allow_nan=False)
        item = result["value"]["active"]["items"][0]
        self.assertEqual(item["mission_id"], "m-json")
        self.assertIsInstance(item["updated_at"], str)
        self.assertEqual(result["value"]["source"]["backend"], "postgresql")

    def test_reader_sees_only_projects_it_belongs_to(self):
        self.mission("m-public")
        self.advance("m-public", *RUNNING)
        hidden = self.graph.__class__(self.database, self.scope, self.private)
        self.mission("m-private", graph=hidden)
        self.advance("m-private", *RUNNING, graph=hidden)
        owner_view = self.report(workspace=True)
        reader_view = self.report(self.reader_graph(), workspace=True)
        self.assertEqual(owner_view["coverage"]["missions"], 2)
        self.assertEqual(reader_view["coverage"]["missions"], 1)
        self.assertEqual([item["mission_id"] for item in reader_view["active"]["items"]], ["m-public"])
        self.identities.remove_membership(self.scope.workspace, self.project, self.reader)
        with self.assertRaises(Exception):
            resource(self.reader_graph())

    def test_invalid_inputs_are_refused(self):
        for kwargs in ({"days": 0}, {"limit": 501}, {"days": 3651}):
            with self.assertRaises(ValueError):
                resource(self.graph, **kwargs)


class NativeFixtureTest(NativeCase):
    """tests/native_case.py: one cluster per process, a database per class,
    a workspace and project per test."""

    def test_each_test_gets_a_fresh_workspace_and_project(self):
        other = type(self)("test_one_cluster_per_process_and_a_database_per_class")
        other.setUp()
        self.addCleanup(other.doCleanups)
        self.assertEqual(other.dsn, self.dsn)
        self.assertNotEqual(other.scope.workspace, self.scope.workspace)
        self.assertNotEqual(other.project, self.project)
        self.mission("m-isolated")
        self.assertEqual(len(self.graph.mission_rows(mission_id="m-isolated")), 1)
        self.assertEqual(other.graph.mission_rows(mission_id="m-isolated"), [])

    def test_one_cluster_per_process_and_a_database_per_class(self):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        from tests import native_case

        cluster_dsn = native_case.shared_cluster()[0]
        self.assertEqual(native_case.shared_cluster()[0], cluster_dsn)
        mine = conninfo_to_dict(self.dsn)
        self.assertEqual(mine["host"], conninfo_to_dict(cluster_dsn)["host"])
        workspace = "SELECT count(*) FROM agentos.workspaces WHERE id = %s"
        with native_case.native_database() as (dsn, admin):
            other = conninfo_to_dict(dsn)
            self.assertEqual(other["host"], mine["host"])
            self.assertNotEqual(other["dbname"], mine["dbname"])
            self.assertEqual(self.admin.execute(workspace, (self.scope.workspace,)).fetchone()[0], 1)
            self.assertEqual(admin.execute(workspace, (self.scope.workspace,)).fetchone()[0], 0)
            lingering = psycopg.connect(dsn)
            self.addCleanup(lingering.close)
        exists = "SELECT 1 FROM pg_database WHERE datname = %s"
        self.assertIsNone(self.admin.execute(exists, (other["dbname"],)).fetchone(),
                          "the database is dropped, with the session still in it")
        self.assertIsNotNone(self.admin.execute(exists, (mine["dbname"],)).fetchone())

    def test_process_exit_stops_the_cluster_and_a_forked_child_does_not(self):
        from pathlib import Path
        import subprocess
        import sys

        # disposable_postgres removes both directories only after pg_ctl
        # confirmed the stop; a failed stop keeps them.
        script = (
            "import os\n"
            "from psycopg.conninfo import conninfo_to_dict\n"
            "from tests import native_case\n"
            "dsn, admin = native_case.shared_cluster()\n"
            "data = admin.execute('SHOW data_directory').fetchone()[0]\n"
            "child = os.fork()\n"
            "if child == 0:\n"
            "    native_case._cluster.stop()\n"
            "    os._exit(0)\n"
            "os.waitpid(child, 0)\n"
            "admin.execute('SELECT 1')\n"
            "print(data, conninfo_to_dict(dsn)['host'], flush=True)\n")
        root = Path(__file__).resolve().parents[1]
        completed = subprocess.run([sys.executable, "-B", "-c", script], cwd=root,
                                   capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        for directory in completed.stdout.split():
            self.assertTrue(Path(directory).is_absolute(), directory)
            self.assertFalse(Path(directory).exists(), "the cluster is stopped and removed at exit")


if __name__ == "__main__":
    unittest.main()
