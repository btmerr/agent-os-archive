"""tools/db_cost_report.py and its rate arithmetic, on fake pg_stat_statements rows.

Hermetic: no database. A fake connection answers the three read statements;
snapshots are small JSON files in a temporary directory.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest

from agentos.storage import db_cost
from tools import db_cost_report

RESET = "2026-10-06 17:46:10.872123-07:00"


def row(queryid, calls, total_ms, rows, query):
    return {"queryid": queryid, "calls": calls, "total_ms": total_ms, "rows": rows, "query": query}


def snapshot(captured_at, top, *, reset=RESET, totals=None):
    value = {"captured_at": captured_at, "stats_reset": reset, "top": top}
    if totals is not None:
        value["totals"] = totals
    return value


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeConnection:
    """Answers db_cost.read_snapshot's statements; records each one."""

    def __init__(self, *, present=True, rows=()):
        self.present, self.rows, self.statements = present, list(rows), []

    def execute(self, query, params=None):
        self.statements.append((query, params))
        if query.startswith("SELECT to_regclass"):
            return FakeResult([{"present": self.present, "info": self.present}])
        if "pg_stat_statements_info" in query:
            return FakeResult([{"stats_reset": datetime.fromisoformat(RESET)}])
        if query.startswith("SELECT count(*)"):
            return FakeResult([{"statements": 3, "calls": 1000, "total_ms": 9000.0, "rows": 5000}])
        return FakeResult(self.rows)


class ReadSnapshotTest(unittest.TestCase):
    def test_missing_extension_reads_nothing_else(self):
        conn = FakeConnection(present=False)
        self.assertIsNone(db_cost.read_snapshot(conn))
        self.assertEqual(len(conn.statements), 1)

    def test_snapshot_uses_the_baseline_format_plus_totals(self):
        conn = FakeConnection(rows=[
            {"queryid": "-72", "calls": 600, "total_ms": 6000.04, "rows": 600, "query": "SELECT  position\n FROM t"},
            {"queryid": "hidden", "calls": 400, "total_ms": 3000.0, "rows": 4400, "query": None}])
        value = db_cost.read_snapshot(conn, limit=5, now=1_791_000_000)
        self.assertEqual(set(value), {"captured_at", "stats_reset", "totals", "top"})
        self.assertEqual(value["stats_reset"], RESET)
        self.assertEqual(value["totals"], {"statements": 3, "calls": 1000, "total_ms": 9000.0, "rows": 5000})
        self.assertEqual(value["top"][0], row("-72", 600, 6000.0, 600, "SELECT position FROM t"))
        self.assertEqual(value["top"][1]["query"], "")
        db_cost.parse_time(value["captured_at"])
        # Every read is a SELECT; the top statement receives the three limits.
        self.assertTrue(all(query.lstrip().upper().startswith(("SELECT", "WITH")) for query, _ in conn.statements))
        self.assertEqual(conn.statements[-1][1], (db_cost.QUERY_TEXT_LIMIT, 5, 5, 5))


class DoctorTopStatementsTest(unittest.TestCase):
    """The doctor's database section (idea 01M5X3D29A): never fails the doctor."""

    def graph(self, conn=None, error=None):
        from contextlib import contextmanager
        from types import SimpleNamespace

        @contextmanager
        def read_snapshot(scope):
            if error is not None:
                raise error
            yield conn
        return SimpleNamespace(scope="scope", database=SimpleNamespace(read_snapshot=read_snapshot))

    def test_the_ten_costliest_statements_with_mean_and_a_short_prefix(self):
        rows = [{"queryid": str(n), "calls": 4, "total_ms": 100.0 - n, "rows": 1,
                 "query": "SELECT " + "x" * 300} for n in range(12)]
        value = db_cost.top_statements(self.graph(FakeConnection(rows=rows)))
        self.assertEqual(value["status"], "available")
        self.assertEqual(len(value["statements"]), db_cost.DOCTOR_TOP)
        first = value["statements"][0]
        self.assertEqual((first["calls"], first["total_ms"], first["mean_ms"]), (4, 100.0, 25.0))
        self.assertEqual(len(first["query"]), db_cost.DOCTOR_QUERY_PREFIX)

    def test_absent_extension_unloaded_library_or_sqlite_reports_unavailable(self):
        from types import SimpleNamespace
        self.assertEqual(db_cost.top_statements(self.graph(FakeConnection(present=False)))["status"], "unavailable")
        failed = db_cost.top_statements(self.graph(error=RuntimeError("must be loaded via shared_preload_libraries")))
        self.assertEqual(failed, {"status": "unavailable", "reason": "RuntimeError"})
        self.assertEqual(db_cost.top_statements(SimpleNamespace())["status"], "unavailable")


class RatesTest(unittest.TestCase):
    def setUp(self):
        # 10 hours after the reset.
        self.before = snapshot("2026-10-07T03:46:10.872123-07:00", [
            row("lock", 1000, 3_600_000, 1000, "SELECT position FROM journal_heads"),
            row("fetch", 5000, 720_000, 2_500_000, 'FETCH FORWARD 500 FROM "report_edges"')],
            totals={"calls": 10_000, "total_ms": 7_200_000, "rows": 3_000_000})
        # Two more hours: the lock statement grew, the fetch stopped, a new one entered.
        self.after = snapshot("2026-10-07T05:46:10.872123-07:00", [
            row("lock", 1200, 3_960_000, 1200, "SELECT position FROM journal_heads"),
            row("fetch", 5000, 720_000, 2_500_000, 'FETCH FORWARD 500 FROM "report_edges"'),
            row("new", 50, 36_000, 50, "SELECT id FROM graph_nodes")],
            totals={"calls": 12_000, "total_ms": 7_920_000, "rows": 3_100_000})

    def test_own_window_is_since_reset(self):
        measured = db_cost.rates(self.before)
        self.assertEqual(measured["window"]["basis"], "since_reset")
        self.assertAlmostEqual(measured["window"]["hours"], 10.0)
        self.assertAlmostEqual(measured["totals"]["calls_per_hour"], 1000.0)
        self.assertAlmostEqual(measured["totals"]["exec_seconds_per_hour"], 720.0)
        lock = measured["statements"][0]
        self.assertEqual(lock["queryid"], "lock")
        self.assertAlmostEqual(lock["exec_seconds_per_hour"], 360.0)
        self.assertAlmostEqual(lock["share"], 0.5)

    def test_interval_uses_differences_and_marks_new_statements(self):
        measured = db_cost.rates(self.after, since=self.before)
        self.assertEqual(measured["window"]["basis"], "interval")
        self.assertAlmostEqual(measured["window"]["hours"], 2.0)
        self.assertAlmostEqual(measured["totals"]["calls_per_hour"], 1000.0)
        self.assertAlmostEqual(measured["totals"]["exec_seconds_per_hour"], 360.0)
        by_id = {item["queryid"]: item for item in measured["statements"]}
        self.assertAlmostEqual(by_id["lock"]["exec_seconds_per_hour"], 180.0)
        self.assertAlmostEqual(by_id["lock"]["calls_per_hour"], 100.0)
        self.assertEqual(by_id["fetch"]["calls_per_hour"], 0.0)
        self.assertTrue(by_id["new"]["entered_top"])

    def test_interval_without_totals_sums_only_shared_statements(self):
        before, after = dict(self.before), dict(self.after)
        del before["totals"]
        measured = db_cost.rates(after, since=before)
        self.assertTrue(measured["window"]["totals_from_top"])
        # lock +200 calls, fetch +0; the entered "new" row is not in the total.
        self.assertAlmostEqual(measured["totals"]["calls_per_hour"], 100.0)

    def test_an_evicted_and_readded_statement_uses_its_own_counters(self):
        after = snapshot(self.after["captured_at"], [row("lock", 10, 2000, 10, "SELECT position")],
                         totals=self.after["totals"])
        (lock,) = db_cost.rates(after, since=self.before)["statements"]
        self.assertTrue(lock["readded"])
        self.assertAlmostEqual(lock["calls_per_hour"], 5.0)

    def test_compare_switches_to_own_windows_after_a_reset(self):
        reset_after = dict(self.after, stats_reset="2026-10-07 04:46:10.872123-07:00")
        first, second = db_cost.compare(self.before, reset_after)
        self.assertEqual((first["window"]["basis"], second["window"]["basis"]), ("since_reset", "since_reset"))
        self.assertAlmostEqual(second["window"]["hours"], 1.0)
        with self.assertRaisesRegex(ValueError, "different stats_reset"):
            db_cost.rates(reset_after, since=self.before)
        first, second = db_cost.compare(self.before, self.after)
        self.assertEqual(second["window"]["basis"], "interval")

    def test_crossings_name_each_threshold_and_respect_the_share_floor(self):
        limits = {"calls_per_hour": 500, "exec_seconds_per_hour": 600, "top_share_percent": 40}
        self.assertEqual(db_cost.crossings(db_cost.rates(self.before), limits),
                         ["calls_per_hour", "exec_seconds_per_hour", "top_share_percent"])
        quiet = snapshot(self.before["captured_at"], [row("only", 10, 100_000, 10, "SELECT 1")],
                         totals={"calls": 10, "total_ms": 100_000, "rows": 10})
        # 100 % share, but 10 s per hour is under the floor.
        self.assertEqual(db_cost.crossings(db_cost.rates(quiet), limits), [])


class ReportToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        RatesTest.setUp(self)  # the same before/after snapshots

    def run_tool(self, *argv, reader=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = db_cost_report.main(list(argv), **({"snapshot_reader": reader} if reader else {}))
        return code, out.getvalue(), err.getvalue()

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value))
        return path

    def test_report_ranks_by_time_calls_and_rows_with_share_and_rate(self):
        code, out, _ = self.run_tool("--from", str(self.write("before.json", self.before)))
        self.assertEqual(code, 0)
        self.assertIn("(10.0 h)", out)
        self.assertIn("Totals: 10.0k calls (1.0k/h), 7,200 s execution (720 s/h)", out)
        for title in ("Top 2 by total time:", "Top 2 by calls:", "Top 2 by rows:"):
            self.assertIn(title, out)
        by_time = out.split("Top 2 by total time:")[1].splitlines()[2]
        self.assertIn("50.0%", by_time)
        self.assertIn("360 s/h", by_time)
        self.assertIn("journal_heads", by_time)
        by_rows = out.split("Top 2 by rows:")[1].splitlines()[2]
        self.assertIn("83.3%", by_rows)
        self.assertIn("report_edges", by_rows)

    def test_baseline_without_totals_is_reported_from_its_top_rows(self):
        bare = {key: value for key, value in self.before.items() if key != "totals"}
        code, out, _ = self.run_tool("--from", str(self.write("bare.json", bare)))
        self.assertEqual(code, 0)
        self.assertIn("[sum of saved top rows]", out)
        self.assertIn("6.0k calls", out)

    def test_diff_prints_per_hour_rates_for_both_windows(self):
        code, out, _ = self.run_tool("--diff", str(self.write("a.json", self.before)),
                                     str(self.write("b.json", self.after)))
        self.assertEqual(code, 0, out)
        self.assertIn("(10.0 h)", out)
        self.assertIn("(2.0 h, interval between the snapshots)", out)
        self.assertIn("execution s per hour         720 ->       360  -50%", out)
        self.assertIn("[entered top]", next(line for line in out.splitlines() if "graph_nodes" in line))
        lock = next(line for line in out.splitlines() if "journal_heads" in line)
        self.assertIn("360.0 ->    180.0", lock)
        self.assertIn("-50%", lock)

    def test_save_writes_the_snapshot_and_never_prints_the_dsn(self):
        dsn = self.root / "admin.dsn"
        dsn.write_text("postgresql://aos_admin:secret-password@127.0.0.1/agentos")
        seen = []

        def reader(path, limit):
            seen.append((path, limit))
            return self.after

        target = self.root / "saved.json"
        code, out, err = self.run_tool("--dsn-file", str(dsn), "--save", str(target), "--limit", "3", reader=reader)
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [(dsn, db_cost.TOP_LIMIT)])
        self.assertEqual(json.loads(target.read_text()), self.after)
        self.assertIn("Saved snapshot", out)
        self.assertNotIn("secret-password", out + err)

    def test_failures_exit_nonzero_without_connection_details(self):
        class Failure(Exception):
            sqlstate = "28P01"

        def failing(_path, _limit):
            raise Failure("password authentication failed for postgresql://aos_admin:secret-password@host")

        code, out, err = self.run_tool(reader=failing)
        self.assertEqual(code, 1)
        self.assertIn("database read failed (Failure, sqlstate 28P01)", err)
        self.assertNotIn("secret", out + err)
        self.assertEqual(self.run_tool(reader=lambda _path, _limit: None)[0], 1)
        self.assertEqual(self.run_tool("--from", str(self.root / "absent.json"))[0], 2)
        self.assertEqual(self.run_tool("--from", str(self.write("bad.json", {"top": 3})))[0], 2)

    def test_live_reader_refuses_a_shared_dsn_file(self):
        dsn = self.root / "shared.dsn"
        dsn.write_text("postgresql://example.invalid/agentos")
        dsn.chmod(0o644)
        code, out, err = self.run_tool("--dsn-file", str(dsn))
        self.assertEqual(code, 2)
        self.assertIn("storage.runtime_file_not_private", err)
        self.assertNotIn("example.invalid", out + err)


if __name__ == "__main__":
    unittest.main()
