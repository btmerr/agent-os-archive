"""The incident spool records failures without the database and folds them by fingerprint.

Hermetic: a temporary state root only. No database, network or service.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from agentos import incidents

NOW = 1_800_000_000.0


class IncidentSpoolTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.spool = self.root / "incidents" / incidents.SPOOL_NAME

    def lines(self, path=None):
        return [json.loads(line) for line in (path or self.spool).read_text().splitlines()]

    def test_record_appends_one_line_with_a_stable_fingerprint(self):
        first = incidents.record(self.root, component="driver_advance", cause="QueryCanceled",
                                 detail="canceling statement", mission_id="m-1", now=NOW)
        incidents.record(self.root, component="driver_advance", cause="QueryCanceled", now=NOW + 1)
        incidents.record(self.root, component="remedy_apply", cause="QueryCanceled", now=NOW + 2)
        rows = self.lines()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], first)
        self.assertEqual(first["fingerprint"], incidents.fingerprint("driver_advance", "QueryCanceled"))
        self.assertEqual(first["fingerprint"], rows[1]["fingerprint"])
        self.assertNotEqual(first["fingerprint"], rows[2]["fingerprint"])
        self.assertEqual(len(first["fingerprint"]), 16)
        self.assertEqual((first["mission_id"], first["detail"], first["at"]), ("m-1", "canceling statement", NOW))
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "incidents").st_mode) & 0o077, 0)

    def test_detail_is_redacted_and_capped(self):
        token = "ghp_" + "a" * 36
        entry = incidents.record(self.root, component="remedy_apply", cause="RuntimeError",
                                 detail=f"auth failed: password=hunter2 Bearer {'b' * 40} {token} " + "x" * 2000,
                                 now=NOW)
        written = self.lines()[0]["detail"]
        for secret in ("hunter2", "b" * 40, token):
            self.assertNotIn(secret, written)
        self.assertEqual(entry["detail"], written)
        self.assertLessEqual(len(written), incidents.DETAIL_LIMIT)

    def test_record_never_raises(self):
        blocker = self.root / "blocked"
        blocker.write_text("a file where the directory should be")
        entry = incidents.record(blocker, component="driver_advance", cause="OSError", now=NOW)
        self.assertEqual(entry["component"], "driver_advance")
        with mock.patch("agentos.incidents.os.open", side_effect=OSError("disk full")):
            incidents.record(self.root, component="driver_advance", cause="OSError", now=NOW)
        with mock.patch("agentos.log_signals.redact_line", side_effect=RuntimeError("bad pattern")):
            entry = incidents.record(self.root, component="remedy_apply", cause="X", detail="secret", now=NOW)
        self.assertEqual(entry["detail"], "[redaction failed]")

        class Unprintable(Exception):
            def __str__(self):
                raise ValueError("no text")
        incidents.record(self.root, component="remedy_apply", cause="X", detail=Unprintable(), now=NOW)
        self.assertEqual(incidents.record(None, component="c", cause="d", now=NOW)["component"], "c")
        self.assertEqual(incidents.record(mock.Mock(), component="c", cause="d", now=NOW)["cause"], "d")

    def test_spool_rotates_past_the_bound_and_keeps_one_old_file(self):
        with mock.patch.object(incidents, "MAX_SPOOL_BYTES", 400):
            for index in range(12):
                incidents.record(self.root, component="driver_advance", cause="QueryCanceled",
                                 detail=f"attempt {index}", now=NOW + index)
        files = sorted(path.name for path in (self.root / "incidents").iterdir())
        self.assertEqual(files, [incidents.ROTATED_NAME, incidents.SPOOL_NAME])
        self.assertLess(self.spool.stat().st_size, 400 + 400)
        kept = self.lines(self.root / "incidents" / incidents.ROTATED_NAME) + self.lines()
        self.assertEqual(kept[-1]["detail"], "attempt 11")
        self.assertLess(len(kept), 12)
        (row,) = incidents.ledger(self.root, now=NOW + 20)
        self.assertEqual(row["count"], len(kept))
        self.assertEqual(row["last_detail"], "attempt 11")

    def test_ledger_folds_both_files_counts_the_last_day_and_orders_stably(self):
        directory = self.root / "incidents"
        directory.mkdir()
        old = {"at": NOW - 2 * incidents.DAY_SECONDS, "component": "driver_advance", "cause": "QueryCanceled",
               "fingerprint": incidents.fingerprint("driver_advance", "QueryCanceled"),
               "detail": "old", "mission_id": "m-old"}
        (directory / incidents.ROTATED_NAME).write_text(json.dumps(old) + "\nnot json\n{}\n")
        incidents.record(self.root, component="driver_advance", cause="QueryCanceled", detail="new",
                         mission_id="m-2", now=NOW - 60)
        for offset in (10, 20):
            incidents.record(self.root, component="remedy_apply", cause="QueryCanceled",
                             detail=f"r{offset}", now=NOW - offset)
        incidents.record(self.root, component="heap_ceiling", cause="rss_over_limit", now=NOW - 5)
        rows = incidents.ledger(self.root, now=NOW)
        self.assertEqual([row["component"] for row in rows], ["remedy_apply", "heap_ceiling", "driver_advance"])
        remedy, heap, driver = rows
        self.assertEqual((remedy["count"], remedy["count_24h"], remedy["last_detail"]), (2, 2, "r10"))
        self.assertEqual((remedy["first_at"], remedy["last_at"]), (NOW - 20, NOW - 10))
        self.assertEqual((driver["count"], driver["count_24h"]), (2, 1))
        self.assertEqual((driver["first_at"], driver["last_mission_id"]), (NOW - 2 * incidents.DAY_SECONDS, "m-2"))
        self.assertEqual(set(driver), {"fingerprint", "component", "cause", "count", "first_at", "last_at",
                                       "last_detail", "last_mission_id", "count_24h"})
        self.assertEqual(heap["count_24h"], 1)
        # A day later nothing counts in the last day; order falls back to recency.
        later = incidents.ledger(self.root, now=NOW + 2 * incidents.DAY_SECONDS)
        self.assertEqual([row["count_24h"] for row in later], [0, 0, 0])
        self.assertEqual([row["component"] for row in later], ["heap_ceiling", "remedy_apply", "driver_advance"])

    def test_open_incidents_keeps_rows_inside_the_window(self):
        incidents.record(self.root, component="driver_advance", cause="QueryCanceled", now=NOW - 7200)
        incidents.record(self.root, component="remedy_apply", cause="QueryCanceled", now=NOW - 60)
        self.assertEqual([row["component"] for row in incidents.open_incidents(self.root, now=NOW)],
                         ["remedy_apply"])
        self.assertEqual(len(incidents.open_incidents(self.root, window_seconds=86400, now=NOW)), 2)
        self.assertEqual(incidents.open_incidents(self.root / "missing", now=NOW), [])


if __name__ == "__main__":
    unittest.main()
