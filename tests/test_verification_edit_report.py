import contextlib
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from agentos import verification_edit_report


NOW = "2026-11-06T00:00:00+00:00"


def write_fixture_mart(path):
    """Build a small mart using the production metadata and review columns."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript("""
            CREATE TABLE mart_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO mart_metadata VALUES ('schema', 'agentos-graphmart.v1');
            CREATE TABLE missions (
                epoch INTEGER, mission_id TEXT, final_state TEXT,
                PRIMARY KEY (epoch, mission_id));
            CREATE TABLE reviews (
                epoch INTEGER, review_id TEXT, run_id TEXT, mission_id TEXT,
                created_at TEXT, reviewer_engine TEXT, approve INTEGER,
                head_commit TEXT, blocker_count INTEGER, payload_json TEXT,
                PRIMARY KEY (epoch, review_id));
        """)

        def add_review(mission, review_id, at, entries, *, approve=True,
                       blockers=(), findings=(), epoch=0):
            payload = {"approve": approve, "blockers": list(blockers),
                       "findings": list(findings)}
            if entries is not None:
                payload["drift"] = {"status": "computed", "drift": {
                    "verification_test_edited": entries}}
            elif mission == "unavailable":
                payload["drift"] = {"status": "unavailable", "drift": {}}
            connection.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?,?,?)", (
                epoch, review_id, "run-" + review_id, mission, at, "reviewer",
                int(approve), "head", len(blockers), json.dumps(payload)))

        alpha = {"path": "tests/test_alpha.py",
                 "removed_assertions": ["self.assertTrue(a)", "self.assertEqual(a, b)"],
                 "added_skips": ["@unittest.skip('reason')"]}
        beta = {"path": "tests/test_beta.py",
                "removed_assertions": ["assert b"], "added_skips": []}
        states = {
            "approved": "MERGED", "blocked": "DRAFT_READY",
            "silent": "MERGED", "unedited": "DRAFT_READY",
            "unmeasured": "MERGED", "unavailable": "MERGED",
            "old": "MERGED", "failed": "FAILED", "future": "MERGED",
            "no-review": "MERGED",
        }
        connection.executemany("INSERT INTO missions VALUES (0,?,?)", states.items())
        connection.execute("INSERT INTO missions VALUES (1,'approved','MERGED')")
        add_review("approved", "z-prior", "2026-11-05T01:00:00+02:00", [],
                   approve=False, blockers=["prior review"])
        add_review("approved", "a-latest", "2026-11-05T00:00:00Z", [alpha, beta],
                   findings=[{"detail": "Reviewed tests/test_beta.py"}])
        add_review("blocked", "blocked-review", "2026-11-04T00:00:00Z", [beta],
                   approve=False, blockers=[{"path": "tests/test_beta.py"}])
        add_review("silent", "silent-review", "2026-11-03T00:00:00Z", [alpha],
                   approve=False, blockers=["Unrelated issue in agentos/example.py"])
        add_review("unedited", "unedited-review", NOW, [])
        add_review("unmeasured", "missing-review", "2026-11-02T00:00:00Z", None)
        add_review("unavailable", "unavailable-review", "2026-11-02T00:00:00Z", None)
        add_review("old", "old-review", "2026-10-06T23:59:59Z", [alpha])
        add_review("failed", "failed-review", "2026-11-05T00:00:00Z", [alpha])
        add_review("future", "future-prior", "2026-11-05T00:00:00Z", [alpha])
        add_review("future", "future-latest", "2026-11-07T00:00:00Z", [alpha])
        add_review("approved", "epoch-review", "2026-10-07T00:00:00Z", [], epoch=1)
        connection.commit()
    finally:
        connection.close()


class VerificationEditReportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.mart = self.root / "mart.sqlite3"
        write_fixture_mart(self.mart)

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = verification_edit_report.main(list(args))
        return status, stdout.getvalue(), stderr.getvalue()

    def test_counts_latest_reviews_delivered_states_and_measurement(self):
        result = verification_edit_report.report(self.mart, now=NOW)
        self.assertEqual(set(result), {
            "schema", "window_start", "window_end", "delivered", "measured",
            "unmeasured", "edited", "edited_approved", "edited_blocked", "missions"})
        self.assertEqual(result["schema"], "agentos.verification_edit_report/1")
        self.assertEqual(result["window_start"], "2026-10-07T00:00:00+00:00")
        self.assertEqual(result["window_end"], NOW)
        self.assertEqual({key: result[key] for key in (
            "delivered", "measured", "unmeasured", "edited", "edited_approved",
            "edited_blocked")}, {
                "delivered": 7, "measured": 5, "unmeasured": 2, "edited": 3,
                "edited_approved": 1, "edited_blocked": 2})
        self.assertEqual([row["mission_id"] for row in result["missions"]],
                         ["approved", "blocked", "silent"])

    def test_edited_rows_show_evidence_counts_and_review_mentions(self):
        rows = verification_edit_report.report(self.mart, now=NOW)["missions"]
        approved, blocked, silent = rows
        self.assertEqual(approved, {
            "epoch": 0, "mission_id": "approved", "final_state": "MERGED",
            "review_id": "a-latest", "reviewed_at": "2026-11-05T00:00:00Z",
            "edited_test_paths": ["tests/test_alpha.py", "tests/test_beta.py"],
            "removed_assertions": 3, "added_skips": 1, "approve": True,
            "blocker_count": 0, "review_mentions_edited_path": True})
        self.assertFalse(blocked["approve"])
        self.assertEqual(blocked["blocker_count"], 1)
        self.assertEqual(blocked["removed_assertions"], 1)
        self.assertEqual(blocked["added_skips"], 0)
        self.assertTrue(blocked["review_mentions_edited_path"])
        self.assertFalse(silent["review_mentions_edited_path"])

    def test_days_and_datetime_now(self):
        result = verification_edit_report.report(
            self.mart, days=2, now=datetime(2026, 11, 6, tzinfo=timezone.utc))
        self.assertEqual(result["window_start"], "2026-11-04T00:00:00+00:00")
        self.assertEqual(result["delivered"], 3)
        self.assertEqual(result["edited"], 2)

    def test_cli_reads_read_only_file_via_immutable_uri_without_changes(self):
        target = self.root / "read only #?.sqlite3"
        previous_mask = os.umask(0)
        try:
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        finally:
            os.umask(previous_mask)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(self.mart.read_bytes())
        self.assertEqual(target.stat().st_mode & 0o777, 0o444)
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        with mock.patch.object(verification_edit_report.sqlite3, "connect",
                               wraps=sqlite3.connect) as connect:
            status, stdout, stderr = self.run_cli("--mart", str(target), "--now", NOW)
        connect.assert_called_once_with(
            target.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout), verification_edit_report.report(target, now=NOW))
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         sorted([self.mart.name, target.name]))

    def test_missing_mart_exits_two_without_creating_it(self):
        missing = self.root / "missing.sqlite3"
        status, stdout, stderr = self.run_cli("--mart", str(missing))
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertIn("verification edit report:", stderr)
        self.assertFalse(missing.exists())

    def test_wrong_and_absent_schema_exit_two(self):
        connection = sqlite3.connect(self.mart)
        try:
            for schema in ("agentos-graphmart.v2", ""):
                connection.execute("UPDATE mart_metadata SET value=?", (schema,))
                connection.commit()
                status, stdout, stderr = self.run_cli("--mart", str(self.mart))
                self.assertEqual(status, 2)
                self.assertEqual(stdout, "")
                self.assertIn("unsupported or missing mart schema", stderr)
        finally:
            connection.close()

    def test_invalid_arguments_exit_two(self):
        for args in (("--days", "0"), ("--days", "-1"), ("--now", "invalid")):
            with self.subTest(args=args):
                status, stdout, stderr = self.run_cli("--mart", str(self.mart), *args)
                self.assertEqual(status, 2)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr)


if __name__ == "__main__":
    unittest.main()
