"""The once-a-day database cost check pages one owner card naming the top offender.

Hermetic: a disposable state root, the native graph fixture, a recording
channel and fake pg_stat_statements snapshots. The native read path (and a
missing extension on a real cluster) is covered by
tests/test_route_statement_budget.py.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import policy
from agentos.attention import Notifier
from agentos.storage import db_cost
from agentos.system_health import OPERATOR_ATTENTION, answered, cards
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_system_health import Channel

DAY = 86400
#: 2026-10-08 00:30 UTC; the statistics were reset 43 hours earlier.
NOW = 1_791_419_400.0
RESET = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(NOW - 43 * 3600))
LIMITS = {"calls_per_hour": 2_000_000, "exec_seconds_per_hour": 300, "top_share_percent": 20}


def live_like(calls, total_ms, *, lock_ms, reset=RESET):
    """A snapshot shaped like the 2026-10-08 evidence, cumulative since ``reset``."""
    return {"captured_at": "unused", "stats_reset": reset,
            "totals": {"statements": 3, "calls": calls, "total_ms": total_ms, "rows": calls},
            "top": [{"queryid": "-7209443130701304466", "calls": calls // 340, "total_ms": lock_ms,
                     "rows": calls // 340, "query": "SELECT position FROM journal_heads WHERE workspace_id=$1 FOR UPDATE"},
                    {"queryid": "7318785724082186174", "calls": calls // 8, "total_ms": total_ms // 30,
                     "rows": calls // 8, "query": "SELECT agentos.require_access($1,$2)"}]}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DatabaseCostCheckTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.state = self.service.state_root
        self.state.mkdir(parents=True, exist_ok=True)
        self.channel = Channel()
        self.service.notifier = Notifier(self.graph, channels=[self.channel])
        self.reads = []
        # 43 h at today's rates: 170 M calls, 22,800 s, 26 % in the commit-order lock.
        self.next = live_like(170_000_000, 22_800_000, lock_ms=6_000_000)

    def read(self, _service):
        self.reads.append(self.next)
        return json.loads(json.dumps(self.next))

    def check(self, now, **options):
        result = db_cost.daily_check(self.service, now=now, read=options.pop("read", self.read),
                                     limits=options.pop("limits", LIMITS), **options)
        self.service.notifier.flush_due_digests()
        return result

    def open_cards(self):
        return [card for card in cards(self.graph, OPERATOR_ATTENTION)
                if card.payload.get("source") == "database-cost" and not answered(self.graph, card)]

    def test_todays_rates_page_once_naming_the_top_offender(self):
        result = self.check(NOW)
        self.assertEqual(result["status"], "paged")
        self.assertEqual(result["crossed"], ["calls_per_hour", "exec_seconds_per_hour", "top_share_percent"])
        self.assertEqual(result["condition"], "database_cost.2026-10-08")
        (card,) = self.open_cards()
        why = card.payload["why_now"]
        self.assertIn("3,953,488 statements per hour (threshold 2,000,000)", why)
        self.assertIn("530 s of execution per hour (threshold 300)", why)
        self.assertIn("The largest statement used 26% of execution time (threshold 20%)", why)
        self.assertIn("SELECT position FROM journal_heads", why)
        self.assertIn("database.cost.top_statement_share_percent", why)
        self.assertEqual(card.payload["title"], "Database cost over threshold (2026-10-08 UTC)")
        self.assertEqual(len(self.channel.immediate), 1)
        # The same UTC day never reads or pages again, even after a restart.
        self.assertIsNone(self.check(NOW + 3600))
        self.assertEqual(len(self.reads), 1)
        saved = json.loads((self.state / db_cost.STATE_FILENAME).read_text())
        self.assertEqual((saved["checked_day"], saved["open_condition"]), ("2026-10-08", "database_cost.2026-10-08"))

    def test_next_day_uses_the_interval_and_withdraws_after_the_sweep(self):
        self.check(NOW)
        # The next 24 h add only 12 M calls and 1,200 s: under every threshold.
        before = self.next
        self.next = live_like(182_000_000, 24_000_000, lock_ms=6_100_000)
        self.next["top"][1]["total_ms"] = before["top"][1]["total_ms"] + 300_000
        result = self.check(NOW + DAY)
        self.assertEqual(result["status"], "clear", result)
        self.assertAlmostEqual(result["window_hours"], 24.0)
        self.assertAlmostEqual(result["totals"]["calls_per_hour"], 500_000.0)
        self.assertEqual(result["withdrawn"], 1)
        self.assertEqual(self.open_cards(), [])
        self.assertEqual(len(self.channel.immediate), 1)

    def test_a_later_crossing_replaces_the_open_card_with_one_for_its_day(self):
        self.check(NOW)
        self.next = live_like(340_000_000, 45_600_000, lock_ms=12_000_000)
        result = self.check(NOW + DAY)
        self.assertEqual(result["condition"], "database_cost.2026-10-09")
        (card,) = self.open_cards()
        self.assertEqual(card.payload["episode"], "database_cost.2026-10-09")
        self.assertEqual(len(self.channel.immediate), 2)

    def test_a_reset_falls_back_to_the_window_since_the_reset(self):
        self.check(NOW)
        self.next = live_like(1_000_000, 60_000, lock_ms=10_000,
                              reset=time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(NOW + DAY - 10 * 3600)))
        result = self.check(NOW + DAY)
        self.assertEqual(result["status"], "clear")
        self.assertAlmostEqual(result["window_hours"], 10.0)
        self.assertAlmostEqual(result["totals"]["calls_per_hour"], 100_000.0)

    def test_a_short_window_waits_for_more_evidence(self):
        self.next = live_like(1_000, 100, lock_ms=10,
                              reset=time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(NOW - 600)))
        self.assertEqual(self.check(NOW)["status"], "unmeasured")
        self.assertEqual(self.open_cards(), [])

    def test_missing_extension_and_read_failures_never_raise(self):
        self.assertEqual(self.check(NOW, read=lambda _service: None)["status"], "unavailable")

        def broken(_service):
            raise RuntimeError("relation \"pg_stat_statements\" does not exist")

        with self.assertLogs("agentos.storage.db_cost", "WARNING"):
            result = self.check(NOW + DAY, read=broken)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("RuntimeError", result["error"])
        self.assertEqual(self.open_cards(), [])

    def test_legacy_graph_and_missing_state_root_are_skipped_without_a_file(self):
        # A graph without a PostgreSQL database and scope (the legacy graph)
        # has nothing to read, so the check skips it before touching state.
        legacy = SimpleNamespace(graph=object(), state_root=self.state)
        self.assertIsNone(db_cost.daily_check(legacy, now=NOW))
        self.assertFalse((self.state / db_cost.STATE_FILENAME).exists())
        self.service.state_root = None
        self.assertIsNone(self.check(NOW))

    def test_default_thresholds_trip_on_todays_rates_and_not_after_the_sweep(self):
        with mock.patch.dict("os.environ", {"AGENTOS_STATE_ROOT": str(self.state)}):
            limits = db_cost.thresholds()
        self.assertEqual(limits, {name: float(policy.REGISTRY[key].default)
                                  for name, key in db_cost.THRESHOLD_KEYS.items()})
        today = db_cost.rates({**self.next, "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(NOW))})
        self.assertEqual(len(db_cost.crossings(today, limits)), 3)
        swept = live_like(43 * 800_000, 43 * 150_000, lock_ms=43 * 20_000)
        swept = db_cost.rates({**swept, "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(NOW))})
        self.assertEqual(db_cost.crossings(swept, limits), [])


class HousekeepingWiringTest(unittest.TestCase):
    def test_server_housekeeping_runs_the_check_and_survives_its_failure(self):
        from agentos import server
        service = object()
        with mock.patch.object(server, "database_cost_check") as check, \
                mock.patch.object(server, "fly_housekeeping", return_value={"stopped": []}) as fly:
            self.assertEqual(server._housekeeping(service), {"stopped": []})
            check.assert_called_once_with(service)
            check.side_effect = RuntimeError("fixture failure")
            with mock.patch("traceback.print_exc"):
                self.assertEqual(server._housekeeping(service), {"stopped": []})
            self.assertEqual(fly.call_count, 2)


if __name__ == "__main__":
    unittest.main()
