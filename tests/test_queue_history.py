"""Queue history stays atomic and never resets waiting intervals."""

from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import Mock, patch

from agentos.graph import GraphError
from agentos import queue_history as history
from agentos.service import MissionService
from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.queue import comparison
from tests.factories import NativeGraphCase

FIRST = "2026-10-08T12:00:00+00:00"
SECOND = "2026-10-08T13:00:00+00:00"


class QueueHistoryTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission = "mission-queue-fixture"
        self.insert_mission_row(self.mission, "APPROVED")

    def queue_events(self):
        return [event for event in self.graph.nodes_of_type("Event")
                if event.payload.get("schema") == "agentos.queue-history.v1"]

    def comparison(self):
        with self.admin.transaction():
            return comparison(self.admin, self.scope.workspace)

    def test_repeated_entry_and_exit_preserve_intervals(self):
        self.assertEqual(1, self.graph.enter_queue(self.mission, FIRST))
        self.assertIsNone(self.graph.enter_queue(self.mission, "2026-10-08T12:30:00+00:00"))
        self.assertEqual(FIRST, self.graph.queue_entry(self.mission)["entered_at"])
        self.assertTrue(self.graph.leave_queue(self.mission))
        self.assertFalse(self.graph.leave_queue(self.mission))
        self.assertIsNone(self.graph.queue_entry(self.mission)["entered_at"])
        self.assertEqual(2, self.graph.enter_queue(self.mission, SECOND))
        entry = self.graph.queue_entry(self.mission)
        self.assertEqual({"mission_id": self.mission, "entered_at": SECOND, "interval": 2},
                         {key: entry[key] for key in ("mission_id", "entered_at", "interval")})
        self.assertTrue(self.comparison()["equal"])
        self.assertEqual(["queue.entered", "queue.left", "queue.entered"],
                         [event.payload["kind"] for event in reversed(self.queue_events())])

    def test_failed_fact_write_rolls_back_queue_entry(self):
        with patch("agentos.storage.queue.append", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.graph.enter_queue(self.mission, FIRST)
        self.assertIsNone(self.graph.queue_entry(self.mission))
        self.assertEqual([], self.queue_events())
        self.assertTrue(self.comparison()["equal"])

    def test_unrecorded_projection_drift_is_reported_not_repaired(self):
        self.assertEqual(1, self.graph.enter_queue(self.mission, FIRST))
        self.assertTrue(self.comparison()["equal"])
        self.admin.execute("UPDATE agentos.queue_entries SET interval=9 WHERE workspace_id=%s AND mission_id=%s",
                           (self.scope.workspace, self.mission))
        result = self.comparison()
        self.assertFalse(result["equal"])
        self.assertEqual([self.mission], result["differences"])
        # The next interval continues from the stored row; nothing resets it.
        self.assertTrue(self.graph.leave_queue(self.mission))
        self.assertEqual(10, self.graph.enter_queue(self.mission, SECOND))
        # Facts recorded over the drifted row no longer replay as authority.
        with self.assertRaisesRegex(GraphError, "queue.history_prior_mismatch"):
            self.comparison()

    def test_two_connections_record_only_one_entry(self):
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        second = ProjectGraph(database, self.scope, self.project)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda graph: graph.enter_queue(self.mission, FIRST), [self.graph, second]))
        self.assertEqual(1, results.count(1))
        self.assertEqual(1, results.count(None))
        self.assertEqual(1, len(self.queue_events()))
        self.assertEqual(1, self.graph.queue_entry(self.mission)["interval"])

    def test_service_notifies_once_per_interval(self):
        service = object.__new__(MissionService)
        service.graph = self.graph
        service.notifier = Mock()
        service._mission_row = lambda _: {}
        service._admission_projection = lambda *_: {"position": 1, "reason": "engine capacity", "holder_ref": None}
        with patch("agentos.storage.notification_warnings.notify") as notify:
            service._enter_queue(self.mission, {"goal": "fixture"})
            service._enter_queue(self.mission, {"goal": "fixture"})
            self.assertEqual(1, notify.call_count)
            service._leave_queue(self.mission)
            service._enter_queue(self.mission, {"goal": "fixture"})
        self.assertEqual(2, notify.call_count)
        self.assertEqual(2, notify.call_args.args[2]["transition"])
        self.assertEqual("mission_queued", notify.call_args.args[2]["event_class"])

    def test_malformed_history_does_not_become_recovery_authority(self):
        with self.assertRaisesRegex(GraphError, "queue.history_invalid"):
            history.apply_fact({}, {"schema": "agentos.queue-history.v1", "kind": "queue.left",
                                    "mission": self.mission, "prior": [], "current": {}})


if __name__ == "__main__":
    unittest.main()
