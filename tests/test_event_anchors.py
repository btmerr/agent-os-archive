"""Event-diet Merkle anchors: batch shape, tamper detection, idempotency,
the per-cycle bound, and the append-only taxonomy discipline. Hermetic —
no runner.process."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from agentos import event_anchors
from agentos.graph import GraphError, NODE_TYPES
from agentos.ids import content_digest
from agentos.service import MissionService
from tests import factories

PROV = {"creator": "test"}


class EventAnchorsTestCase(factories.NativeGraphCase):
    def _events(self, count: int) -> list:
        return [
            self.graph.put_node(
                "Event", {"kind": "test.tick", "seq": index}, PROV)
            for index in range(count)
        ]


class BatchShapeTest(EventAnchorsTestCase):
    def test_anchor_payload_matches_brief_exactly(self):
        events = self._events(5)
        [receipt] = event_anchors.run_cycle(
            self.graph, batch_size=10, max_batches=1)
        self.assertEqual(receipt.type, "Receipt")
        self.assertEqual(set(receipt.payload.keys()), {
            "kind", "merkle_root", "first_ulid", "last_ulid", "count",
            "log_segment",
        })
        self.assertEqual(receipt.payload["kind"], "event_batch_anchor")
        self.assertEqual(receipt.payload["first_ulid"], events[0].id)
        self.assertEqual(receipt.payload["last_ulid"], events[-1].id)
        self.assertEqual(receipt.payload["count"], 5)
        self.assertEqual(receipt.payload["log_segment"], "graph")
        expected_root = event_anchors.merkle_root(
            [content_digest(event.payload) for event in events])
        self.assertEqual(receipt.payload["merkle_root"], expected_root)

    def test_empty_graph_anchors_nothing(self):
        self.assertEqual(event_anchors.run_cycle(self.graph), [])

    def test_single_event_batch_root_is_its_own_digest(self):
        [event] = self._events(1)
        [receipt] = event_anchors.run_cycle(self.graph, max_batches=1)
        self.assertEqual(
            receipt.payload["merkle_root"], content_digest(event.payload))


class VerifyTest(EventAnchorsTestCase):
    def test_verify_passes_on_an_intact_batch(self):
        self._events(4)
        [receipt] = event_anchors.run_cycle(self.graph, max_batches=1)
        self.assertTrue(event_anchors.verify_anchor(self.graph, receipt))

    def test_verify_fails_on_a_tampered_event(self):
        events = self._events(4)
        [receipt] = event_anchors.run_cycle(self.graph, max_batches=1)
        with self.admin.transaction():
            self.admin.execute(
                "UPDATE agentos.graph_nodes SET payload = %s"
                " WHERE workspace_id = %s AND id = %s",
                (json.dumps({"kind": "test.tick", "seq": 9999}),
                 self.scope.workspace, events[1].id),
            )
        self.assertFalse(event_anchors.verify_anchor(self.graph, receipt))

    def test_verify_rejects_a_non_anchor_receipt(self):
        plain = self.graph.put_node(
            "Receipt", {"kind": "merge", "run": "x"}, PROV)
        with self.assertRaises(GraphError):
            event_anchors.verify_anchor(self.graph, plain)


class IdempotencyTest(EventAnchorsTestCase):
    def test_repeated_cycles_never_reanchor_a_window(self):
        self._events(3)
        first = event_anchors.run_cycle(self.graph, batch_size=10, max_batches=1)
        self.assertEqual(len(first), 1)
        second = event_anchors.run_cycle(self.graph, batch_size=10, max_batches=1)
        self.assertEqual(second, [])
        self._events(2)
        third = event_anchors.run_cycle(self.graph, batch_size=10, max_batches=1)
        self.assertEqual(len(third), 1)
        self.assertEqual(third[0].payload["count"], 2)
        self.assertGreater(third[0].payload["first_ulid"], first[0].payload["last_ulid"])


    def test_cursor_reads_the_indexed_kind_and_matches_the_payload_scan(self):
        from agentos.storage import query_documents
        self._events(3)
        self.graph.put_node("Receipt", {"kind": "other", "last_ulid": "Z" * 26}, PROV)
        [anchor] = event_anchors.run_cycle(self.graph, batch_size=10, max_batches=1)
        with query_documents.read_scope(self.graph) as conn:
            self.assertEqual(
                query_documents.literal_clause(conn, self.graph.scope, self.graph.project, "Receipt", "kind",
                                               event_anchors.ANCHOR_KIND),
                "AND query_kind=md5('event_batch_anchor') ")
        indexed = event_anchors._last_anchored_ulid(self.graph)
        with mock.patch.object(query_documents, "available", return_value=False):
            scanned = event_anchors._last_anchored_ulid(self.graph)
        self.assertEqual((indexed, scanned), (anchor.payload["last_ulid"],) * 2)


class BoundedCycleTest(EventAnchorsTestCase):
    def test_per_cycle_cap_limits_batches_written(self):
        self._events(20)
        first = event_anchors.run_cycle(self.graph, batch_size=3, max_batches=2)
        self.assertEqual(len(first), 2)
        total_anchored = sum(r.payload["count"] for r in first)
        self.assertEqual(total_anchored, 6)
        second = event_anchors.run_cycle(self.graph, batch_size=3, max_batches=2)
        self.assertEqual(len(second), 2)
        third = event_anchors.run_cycle(self.graph, batch_size=3, max_batches=2)
        self.assertEqual(len(third), 2)
        remaining = event_anchors.next_batch(self.graph, batch_size=100)
        self.assertEqual(len(remaining), 20 - 6 - 6 - 6)


class AppendOnlyDisciplineTest(EventAnchorsTestCase):
    def test_anchors_are_plain_receipts_with_no_edges(self):
        self._events(3)
        [receipt] = event_anchors.run_cycle(self.graph, max_batches=1)
        self.assertIn(receipt.type, NODE_TYPES)
        self.assertEqual(receipt.type, "Receipt")
        self.assertEqual(self.graph.neighbors(receipt.id, direction="both"), [])

    def test_run_cycle_writes_no_event_or_other_node_types(self):
        self._events(3)
        before = {node.id for node in self.graph.nodes_of_type(
            "Event", limit=1000)}
        event_anchors.run_cycle(self.graph, max_batches=1)
        after = {node.id for node in self.graph.nodes_of_type(
            "Event", limit=1000)}
        self.assertEqual(before, after)


class HousekeepingHookTest(EventAnchorsTestCase):
    def _service(self) -> MissionService:
        service = MissionService.__new__(MissionService)
        service.graph = self.graph
        return service

    def test_reconcile_supersession_cleanup_anchors_pending_events(self):
        self._events(3)
        service = self._service()
        outcomes = service.reconcile_supersession_cleanup()
        self.assertEqual(outcomes, [])
        anchors = [
            node for node in self.graph.nodes_of_type(
                "Receipt", limit=1000)
            if node.payload.get("kind") == "event_batch_anchor"
        ]
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0].payload["count"], 3)

    def test_repeated_hook_calls_never_double_anchor(self):
        self._events(3)
        service = self._service()
        service.reconcile_supersession_cleanup()
        service.reconcile_supersession_cleanup()
        anchors = [
            node for node in self.graph.nodes_of_type(
                "Receipt", limit=1000)
            if node.payload.get("kind") == "event_batch_anchor"
        ]
        self.assertEqual(len(anchors), 1)

    def test_anchor_failure_is_degraded_not_raised(self):
        self._events(2)
        service = self._service()
        with mock.patch(
            "agentos.service.event_anchors.run_cycle",
            side_effect=RuntimeError("boom"),
        ):
            outcomes = service.reconcile_supersession_cleanup()
        self.assertEqual(outcomes, [])
        degraded = [
            node for node in self.graph.nodes_of_type(
                "Event", limit=1000)
            if node.payload.get("kind") == "event_anchor.degraded"
        ]
        self.assertEqual(len(degraded), 1)


if __name__ == "__main__":
    unittest.main()
