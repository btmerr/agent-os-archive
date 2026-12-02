"""Freshness of the recorded projection drill receipt.

The native drill and repair run through `agentos rebuild-projections` with an
explicit administration credential; tools/postgres_cli_proof.py proves the
drill, the repair, the refusal without a fresh drill and the refusal after the
graph moved. This module pins the receipt clock those commands share.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
import stat
import tempfile
import unittest

import agentos.service as service
from agentos.service import (
    PROJECTION_DRILL_FILENAME,
    PROJECTION_DRILL_FRESH_SECONDS,
    _MISSIONS_DDL,
    _derive_projection_rows,
    _projection_rows,
    _replace_projection_rows,
    _record_projection_drill,
    projection_drill_status,
)


class ProjectionDrillReceiptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_scratch_sqlite_rebuild_is_removed_and_shared_helpers_remain(self) -> None:
        self.assertFalse(hasattr(service, "rebuild_projections"))
        self.assertFalse(hasattr(service, "_projection_diff"))
        source = inspect.getsource(service)
        self.assertNotRegex(source, r"\bsqlite3\.connect\s*\(")
        self.assertNotRegex(source, r"(?<![\w.])Graph\s*\(")
        for helper in (_projection_rows, _derive_projection_rows, _replace_projection_rows):
            self.assertTrue(callable(helper))
        self.assertIsInstance(_MISSIONS_DDL, str)

    def test_missing_receipt_is_not_fresh(self) -> None:
        status = projection_drill_status(self.root)
        self.assertEqual(status["status"], "missing")
        self.assertFalse(status["fresh"])

    def test_green_receipt_turns_stale_after_the_fresh_window(self) -> None:
        _record_projection_drill(self.root, {
            "ok": True, "equal": True, "backend": "postgresql",
            "verified_at": 1_000.0})
        path = self.root / PROJECTION_DRILL_FILENAME
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        recorded = json.loads(path.read_text(encoding="utf-8"))
        green = projection_drill_status(self.root, now=recorded["verified_at"] + 1)
        self.assertEqual(green["status"], "green")
        self.assertTrue(green["fresh"])
        stale = projection_drill_status(
            self.root,
            now=recorded["verified_at"] + PROJECTION_DRILL_FRESH_SECONDS + 1)
        self.assertEqual(stale["status"], "stale")
        self.assertFalse(stale["fresh"])

    def test_unequal_or_invalid_receipt_is_never_fresh(self) -> None:
        _record_projection_drill(self.root, {"equal": False, "verified_at": 1_000.0})
        self.assertEqual(projection_drill_status(self.root, now=1_001.0)["status"], "drift")
        (self.root / PROJECTION_DRILL_FILENAME).write_text("{}", encoding="utf-8")
        invalid = projection_drill_status(self.root, now=1_001.0)
        self.assertEqual(invalid["status"], "invalid")
        self.assertFalse(invalid["fresh"])


if __name__ == "__main__":
    unittest.main()
