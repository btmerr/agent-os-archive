import unittest
from types import SimpleNamespace

from agentos.scoreboard import _accumulate_continuations, _empty_engine_stats


def event(kind, **payload):
    return SimpleNamespace(payload={"kind": kind, **payload})


class ScoreboardContinuationTest(unittest.TestCase):
    def test_counts_grants_and_delivered_outcome(self):
        totals = {"grants": 0, "automatic": 0, "human": 0,
                  "outcomes": {"delivered": 0, "re_blocked": 0, "pending": 0}}
        stats = _empty_engine_stats()
        bundle = SimpleNamespace(runs=[SimpleNamespace(events=[
            event("continuation.granted", grant="automatic")])])
        _accumulate_continuations(totals, stats, bundle, "draft_ready")
        self.assertEqual(1, totals["grants"])
        self.assertEqual(1, totals["automatic"])
        self.assertEqual(1, totals["outcomes"]["delivered"])
        self.assertEqual(1, stats["runs"]["continuation_grants"])

    def test_counts_reblocked_outcome(self):
        totals = {"grants": 0, "automatic": 0, "human": 0,
                  "outcomes": {"delivered": 0, "re_blocked": 0, "pending": 0}}
        stats = _empty_engine_stats()
        bundle = SimpleNamespace(runs=[SimpleNamespace(events=[
            event("continuation.granted", grant="human"),
            event("continuation.decision_requested")])])
        _accumulate_continuations(totals, stats, bundle, "recovery_required")
        self.assertEqual(1, totals["human"])
        self.assertEqual(1, totals["outcomes"]["re_blocked"])


if __name__ == "__main__":
    unittest.main()
