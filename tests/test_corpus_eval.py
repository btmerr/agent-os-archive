"""The fixed corpus retrieval evaluation clears its promotion thresholds.

This lives apart from test_corpus on purpose. Editing a corpus document
shifts search rankings, and corpus packets reach a Build only by opt-in,
so a dip below these thresholds blocked unrelated merges (it failed alone
five times, 2026-11). An edited document selects test_corpus, which still
catches a broken build or index. This module runs when the corpus code or
the cases change, and in the nightly full gate, which pages on a red.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import corpus  # noqa: E402
from agentos import corpus as corpus_core  # noqa: E402
from tests.test_corpus import CLI_EVALUATION_PATHS, _fts5_available  # noqa: E402


@unittest.skipUnless(_fts5_available(), "sqlite FTS5 unavailable")
class CorpusEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "corpus.db"
        with contextlib.redirect_stdout(io.StringIO()):
            corpus.build(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_fixed_retrieval_evaluation_clears_promotion_thresholds(self):
        cases = json.loads((
            ROOT / "tests/fixtures/corpus_retrieval_cases.json"
        ).read_text(encoding="utf-8"))
        result = corpus_core.evaluate(cases, db_path=self.db, repo=ROOT)
        self.assertTrue(result["passed"])
        self.assertEqual(result["evaluation_date"], "2026-11-04")
        self.assertEqual(result["case_count"], 31)
        self.assertEqual(
            {case["request"]["stage"] for case in cases["cases"]},
            corpus_core.STAGES,
        )
        self.assertEqual(result["metrics"]["harmful_hits"], 0)
        self.assertTrue(result["metrics"]["all_packets_ready"])
        self.assertTrue(result["metrics"]["deterministic"])
        self.assertTrue(result["metrics"]["within_budget"])
        self.assertGreaterEqual(
            result["metrics"]["must_hit_recall_at_3"], 0.90)
        self.assertEqual(
            result["metrics"]["required_excerpt_recall_at_3"], 1.0)
        rows = {row["id"]: row for row in result["cases"]}
        for identifier, required_path in CLI_EVALUATION_PATHS.items():
            self.assertIn(required_path, rows[identifier]["paths"][:3])

        synthesis = next(
            case for case in cases["cases"]
            if case["id"] == "ipad-spatial-synthesis"
        )
        # Rank at the fixture's evaluation date, as evaluate() does; patching
        # dt.date instead would reject every document fetched after it.
        packet = corpus_core._make_packet(
            corpus_core.CorpusRequest.from_dict(synthesis["request"]),
            db_path=self.db,
            repo=ROOT,
            freshness_date=datetime.date.fromisoformat(
                cases["evaluation_date"]),
        )
        hit = next(
            item for item in packet.hits
            if item.path == "corpus/design/ipad/SYNTHESIS.md"
        )
        self.assertIn("retired UX2", hit.qualification)
        self.assertIn("qualification=", packet.render())


if __name__ == "__main__":
    unittest.main()
