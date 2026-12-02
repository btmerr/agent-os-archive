"""Failure retrieval index: build, match, and degrade gracefully."""

import tempfile
import unittest
from pathlib import Path

try:
    from factories import transition_event_row as transition
except ImportError:  # service verification imports as tests.<module>
    from tests.factories import transition_event_row as transition

from agentos.failure_index import (
    index_path,
    rebuild_index,
    similar_failures,
)


def _episode_rows(mid, blocked, *, action="retry_pipeline",
                  final_state="MERGED", final_trigger="merge_finalized"):
    return [
        transition(mid, 1, "FAILED", "verification_failed",
                   prior="VERIFYING", input_kind="observation",
                   blocked=blocked),
        transition(mid, 2, "VERIFYING", action, prior="FAILED"),
        transition(mid, 3, final_state, final_trigger,
                   prior="VERIFYING", input_kind="observation"),
    ]


class FailureIndexTest(unittest.TestCase):
    def test_pasted_stderr_matches_the_right_episode(self):
        rows = (_episode_rows(
                    "m-quota",
                    "run.provider_failed: 403 usage limit for this "
                    "billing cycle")
                + _episode_rows(
                    "m-null",
                    "wedged-idle: executor produced no stdout"))
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            report = rebuild_index(rows, root)
            self.assertEqual(report["episodes_indexed"], 2)
            self.assertTrue(index_path(root).is_file())
            result = similar_failures(
                "error: 403 You've reached your usage limit", root)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["matches"][0]["mission_id"], "m-quota")
        self.assertEqual(result["matches"][0]["outcome"], "recovered")
        self.assertEqual(result["matches"][0]["action"],
                         "retry_pipeline (command)")

    def test_missing_index_reports_hint_and_empty_query_is_typed(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self.assertEqual(similar_failures("boom", root)["status"],
                             "no_index")
            rebuild_index([], root)
            self.assertEqual(similar_failures("  ", root)["status"],
                             "empty_query")

    def test_fts_syntax_in_pasted_text_cannot_break_the_query(self):
        rows = _episode_rows("m-1", "verification failed: NEAR miss (AND)")
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rebuild_index(rows, root)
            result = similar_failures(
                'NEAR("a" AND b) OR * "unclosed', root)
        self.assertEqual(result["status"], "ok")

    def test_rebuild_replaces_the_index_atomically(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rebuild_index(_episode_rows("m-old", "old failure text"), root)
            rebuild_index(_episode_rows("m-new", "fresh failure text"), root)
            result = similar_failures("failure text", root)
        self.assertEqual([m["mission_id"] for m in result["matches"]],
                         ["m-new"])


if __name__ == "__main__":
    unittest.main()
