"""The query cost guard: shape capture, plan rules, and the allowlist ratchet.

The plan tests seed a disposable database with 20,000 nodes, 60,000 edges
and 50,000 journal rows, enough that PostgreSQL prefers an index for an
indexed lookup. They plan as the runtime role under row security.
"""

import json
from pathlib import Path
import unittest

from tests.native_case import native_database
from tools import query_cost_guard as guard
from tools import query_shape_capture as capture

ROOT = Path(__file__).resolve().parents[1]


def scan(kind, relation, rows, cost=10.0, **extra):
    return {"Node Type": kind, "Relation Name": relation, "Alias": relation, "Plan Rows": rows,
            "Total Cost": cost, **extra}


class ShapeTest(unittest.TestCase):
    def test_placeholders_become_numbered_parameters(self):
        self.assertEqual(capture.numbered("SELECT %s, %s WHERE a LIKE 'x%%'"), "SELECT $1, $2 WHERE a LIKE 'x%'")
        self.assertEqual(capture.numbered("WHERE a=%(w)s AND b=%(p)s AND c=%(w)s"),
                         "WHERE a=$1 AND b=$2 AND c=$1")

    def test_list_lengths_and_numbers_share_a_shape_but_text_does_not(self):
        self.assertEqual(capture.digest("SELECT * FROM t WHERE id IN ($1,$2) LIMIT 5"),
                         capture.digest("SELECT *  FROM t\nWHERE id IN ($1, $2, $3) LIMIT 50"))
        self.assertEqual(capture.digest("INSERT INTO t VALUES ($1,$2),($3,$4)"),
                         capture.digest("INSERT INTO t VALUES ($1,$2)"))
        self.assertNotEqual(capture.digest("SELECT 1 FROM t WHERE type='Event'"),
                            capture.digest("SELECT 1 FROM t WHERE type='Receipt'"))

    def test_site_is_the_frame_holding_the_text_and_via_names_the_builder_caller(self):
        import sys

        def load(relative, source):
            namespace = {}
            exec(compile(source, str(ROOT / relative), "exec"), namespace)
            return namespace

        builder = load("agentos/storage/fake_builder.py", "def build(run, where):\n    return run('SELECT id FROM t WHERE ' + where)\n")
        caller = load("agentos/fake_caller.py", "def short(build, run):\n    return build(run, 'a=$1')\n"
                      "def held(build, run):\n    return build(run, 'a_statement_fragment_longer_than_24=$1')\n")
        run = lambda sql: capture.call_site(sql, sys._getframe(1))
        site, test_frame = caller["short"](builder["build"], run)
        self.assertEqual(site, {"path": "agentos/storage/fake_builder.py", "line": 2, "function": "build",
                                "via": "agentos/fake_caller.py:2"})
        self.assertTrue(test_frame.startswith("tests/test_query_cost_guard.py:"))
        site, _ = caller["held"](builder["build"], run)
        self.assertEqual((site["path"], site["line"], site.get("via")), ("agentos/fake_caller.py", 4, None))

    def test_merge_sums_counts_and_bounds_sites(self):
        def document(count, line):
            return {"schema": "agentos-query-shapes", "version": 1, "dropped": 0, "faults": 0, "shapes": [
                {"digest": "a", "sql": "SELECT 1", "truncated": False, "parameter_types": None, "count": count,
                 "sites": [{"path": "agentos/x.py", "line": line, "function": "f"}], "callers": []}]}

        merged = capture.merge([document(2, line) for line in range(1, 7)])
        self.assertEqual(merged["shapes"][0]["count"], 12)
        self.assertEqual(len(merged["shapes"][0]["sites"]), capture.SITE_LIMIT)
        with self.assertRaises(ValueError):
            capture.merge([{"schema": "other"}])

    def test_only_planable_statements_are_explained(self):
        for sql in ("SELECT 1", " (SELECT 1)", "WITH a AS (SELECT 1) SELECT * FROM a", "UPDATE t SET a=1"):
            self.assertTrue(guard.explainable(sql), sql)
        for sql in ("SET LOCAL x=1", "LISTEN x", "SAVEPOINT a", "LOCK TABLE t", "ANALYZE t"):
            self.assertFalse(guard.explainable(sql), sql)

    def test_outside_references_become_parameters(self):
        self.assertEqual(
            guard.standalone_condition("((workspace_id = $3) AND (src = n.id) AND (e.type = 'a.b'))", "e", "graph_edges"),
            "((workspace_id = $1) AND (src = $2) AND (type = 'a.b'))")
        self.assertEqual(guard.standalone_condition("(id = (InitPlan 1).col1)", "graph_nodes", "graph_nodes"),
                         "(id = $1)")


class JudgeTest(unittest.TestCase):
    def test_sequential_scan_on_a_large_table_offends(self):
        verdict = guard.judge(scan("Seq Scan", "journal", 10), lambda node: 90.0)
        self.assertEqual([item["rule"] for item in verdict["findings"]], ["seq_scan"])

    def test_scans_of_other_tables_never_offend(self):
        verdict = guard.judge(scan("Seq Scan", "missions", 10, cost=10**9, Filter="x"), lambda node: 10**9)
        self.assertEqual(verdict["findings"], [])
        self.assertEqual(verdict["tables"], [])

    def test_filtered_rows_count_every_loop_of_a_nested_loop(self):
        inner = scan("Index Scan", "graph_nodes", 1, **{"Parent Relationship": "Inner", "Filter": "(x)"})
        outer = scan("Index Scan", "graph_edges", 200, **{"Parent Relationship": "Outer"})
        plan = {"Node Type": "Nested Loop", "Plan Rows": 200, "Total Cost": 500.0, "Plans": [outer, inner]}
        verdict = guard.judge(plan, lambda node: 100.0, filter_rows=10_000)
        self.assertEqual(verdict["findings"], [{"rule": "filter_rows", "scan": "Index Scan on graph_nodes",
                                                 "filter": "(x)", "estimated_removed": 20_000}])
        self.assertEqual(guard.judge(plan, lambda node: 49.0, filter_rows=10_000)["findings"], [])

    def test_a_limit_counts_only_the_share_of_its_input_it_reads(self):
        child = scan("Index Scan", "graph_nodes", 1_000, Filter="(x)")
        plan = {"Node Type": "Limit", "Plan Rows": 100, "Total Cost": 50.0, "Plans": [child]}
        verdict = guard.judge(plan, lambda node: 200_000.0, filter_rows=10_000)
        self.assertEqual(verdict["findings"][0]["estimated_removed"], 20_000)

    def test_an_unestimated_filter_is_reported_not_guessed(self):
        verdict = guard.judge(scan("Index Scan", "graph_nodes", 1, Filter="(x)"), lambda node: None)
        self.assertEqual(verdict["findings"], [])
        self.assertEqual(verdict["filter_unestimated"], ["Index Scan on graph_nodes"])

    def test_cost_budget_applies_to_plans_that_touch_a_large_table(self):
        plan = scan("Index Scan", "graph_edges", 5, cost=2_000.0)
        self.assertEqual(guard.judge(plan, lambda node: 5.0, cost_budget=1_000)["findings"],
                         [{"rule": "cost", "total_cost": 2_000}])
        self.assertEqual(guard.judge(plan, lambda node: 5.0, cost_budget=5_000)["findings"], [])


class RatchetTest(unittest.TestCase):
    allowlist = {"entries": [{"digest": "old", "site": "agentos/a.py:1", "rules": ["seq_scan"]},
                             {"digest": "fixed", "site": "agentos/b.py:2", "rules": ["cost"]},
                             {"digest": "gone", "site": "agentos/c.py:3", "rules": ["cost"]}]}

    def test_new_fixed_and_missing_entries_each_fail(self):
        offenders = [{"digest": "old", "peak": "seq_scan"}, {"digest": "new", "peak": 3.0}]
        result = guard.ratchet(offenders, self.allowlist, {"old", "new", "fixed"})
        self.assertEqual([item["digest"] for item in result["new"]], ["new"])
        self.assertEqual([item["digest"] for item in result["fixed"]], ["fixed"])
        self.assertEqual([item["digest"] for item in result["missing"]], ["gone"])
        self.assertEqual(result["borderline"], [])

    def test_known_offenders_alone_pass(self):
        offenders = [{"digest": digest, "peak": 2.0} for digest in ("old", "fixed", "gone")]
        result = guard.ratchet(offenders, self.allowlist, {"old", "fixed", "gone"})
        self.assertFalse(any(result.values()))

    def test_results_within_the_noise_margin_neither_fail_nor_count_as_fixed(self):
        offenders = [{"digest": "old", "peak": 2.0}, {"digest": "gone", "peak": 2.0},
                     {"digest": "edge", "peak": 1 + guard.MARGIN / 2}]
        near = [{"digest": "fixed", "peak": 1 - guard.MARGIN / 2}]
        result = guard.ratchet(offenders, self.allowlist, {"old", "fixed", "gone", "edge"}, near)
        self.assertEqual([result["new"], result["fixed"], result["missing"]], [[], [], []])
        self.assertEqual([item["digest"] for item in result["borderline"]], ["edge"])

    def test_peak_is_the_largest_share_of_any_limit(self):
        plan = scan("Index Scan", "graph_nodes", 1, cost=500.0, Filter="(x)")
        self.assertEqual(guard.judge(plan, lambda node: 300.0, filter_rows=1_000, cost_budget=1_000)["peak"], 0.5)
        self.assertEqual(guard.judge(scan("Seq Scan", "journal", 1), lambda node: 0.0)["peak"], float("inf"))

    def test_checked_in_allowlist_names_a_site_for_every_entry(self):
        document = json.loads((ROOT / "tools/query_cost_allowlist.json").read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "agentos-query-cost-allowlist")
        self.assertEqual(set(document["settings"]), {"scale", "filter_rows", "cost_budget", "payload_bytes"})
        for entry in document["entries"]:
            path, line = entry["site"].rsplit(":", 1)
            self.assertTrue((ROOT / path).is_file(), entry)
            self.assertTrue(int(line) > 0 and entry["rules"], entry)
        digests = [entry["digest"] for entry in document["entries"]]
        self.assertEqual(len(digests), len(set(digests)))


class PlanTest(unittest.TestCase):
    """Real generic plans on a small seeded database, as the runtime role."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.conninfo import make_conninfo
        from tools.postgres_rehearsal import scoped_identity

        cls.database = native_database()
        dsn, cls.admin = cls.database.__enter__()
        cls.scope, _, project, private = scoped_identity(cls.admin, "query-cost-guard-test")
        guard.seed(cls.admin, cls.scope, project, private,
                   {"graph_nodes": 20_000, "graph_edges": 60_000, "journal": 50_000}, payload_bytes=64,
                   log=lambda message: None)
        cls.runtime = psycopg.connect(make_conninfo(dsn, user="aos_runtime"), autocommit=True,
                                      options="-c search_path=agentos,pg_catalog")
        cls.estimator = guard.Estimator(cls.admin, cls.runtime, cls.scope)

    @classmethod
    def tearDownClass(cls):
        cls.runtime.close()
        cls.database.__exit__(None, None, None)

    def verdict(self, sql, **limits):
        plan = guard.plan_of(self.runtime, self.scope, {"sql": sql, "parameter_types": None})
        self.assertNotIn("error", plan)
        return plan, guard.judge(plan, self.estimator, **limits)

    def rules(self, verdict):
        return {item["rule"] for item in verdict["findings"]}

    def test_payload_decode_walks_the_table(self):
        _, verdict = self.verdict("SELECT id FROM graph_nodes WHERE workspace_id=$1 "
                                  "AND convert_from(payload,'UTF8')::jsonb->>'title'=$2", filter_rows=1_000)
        self.assertIn("seq_scan", self.rules(verdict))
        self.assertIn("filter_rows", self.rules(verdict))

    def test_json_filter_behind_an_index_counts_the_rows_it_discards(self):
        _, verdict = self.verdict("SELECT id FROM graph_nodes WHERE workspace_id=$1 AND project_id=$2 "
                                  "AND type='Event' AND query_payload->>'title'=$3", filter_rows=1_000)
        self.assertNotIn("seq_scan", self.rules(verdict))
        self.assertIn("filter_rows", self.rules(verdict))

    def test_row_security_clauses_are_not_counted_as_discards(self):
        # The plan's filter holds only row-security clauses here. The planner
        # guesses they keep a quarter of the rows; at runtime they keep all.
        plan, verdict = self.verdict("SELECT id FROM graph_nodes WHERE workspace_id=$1 AND project_id=$2 "
                                     "AND type=$3", filter_rows=100)
        self.assertIn('"Filter"', json.dumps(plan))
        self.assertNotIn("filter_rows", self.rules(verdict), guard.outline(plan))

    def test_indexed_lookup_passes(self):
        plan, verdict = self.verdict("SELECT * FROM graph_nodes WHERE workspace_id=$1 AND id=$2",
                                     filter_rows=1_000, cost_budget=1_000)
        self.assertEqual(verdict["findings"], [], guard.outline(plan))
        self.assertEqual(verdict["tables"], ["graph_nodes"])

    def test_plans_run_under_row_security(self):
        plan, _ = self.verdict("SELECT id FROM graph_nodes WHERE workspace_id=$1 AND id=$2")
        self.assertIn("memberships", json.dumps(plan))

    def test_untyped_parameters_fall_back_to_captured_types(self):
        shape = {"sql": "SELECT $1 IS NULL OR EXISTS (SELECT 1 FROM graph_nodes WHERE id=$2)",
                 "parameter_types": ["str", "str"]}
        plan = guard.plan_of(self.runtime, self.scope, shape)
        self.assertNotIn("error", plan)

    def test_capture_names_the_agentos_line_that_ran_a_statement(self):
        from agentos.storage.database import Database
        from agentos.storage.metrics_cursor import MeasuredCursor
        from psycopg.conninfo import make_conninfo

        original = MeasuredCursor._execute_measured
        recorder = capture.install(None)
        try:
            database = Database(make_conninfo(self.runtime.info.dsn, user="aos_runtime"))
            try:
                with database.transaction(self.scope) as conn:
                    conn.execute("SELECT count(*) FROM graph_nodes WHERE workspace_id=%s", (self.scope.workspace,))
            finally:
                database.close()
        finally:
            capture.uninstall()
        self.assertIs(MeasuredCursor._execute_measured, original)
        shapes = {item["sql"]: item for item in recorder.document()["shapes"]}
        self.assertIn("SELECT count(*) FROM graph_nodes WHERE workspace_id=$1", shapes)
        access = next(item for sql, item in shapes.items() if "require_access" in sql)
        self.assertEqual(access["sites"][0]["path"], "agentos/storage/database.py")
        self.assertEqual(access["parameter_types"], ["str", "str", "str", "str", "str"])


if __name__ == "__main__":
    unittest.main()
