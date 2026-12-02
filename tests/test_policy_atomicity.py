"""Crash-window and authority-contract tests for owner policy writes."""

from __future__ import annotations

from contextlib import contextmanager
import inspect
import json
import unittest
from unittest import mock

from agentos import policy
from tests.factories import NativeGraphCase


class _TransactionProxy:
    def __init__(self, transaction, *, fail_put: bool = False) -> None:
        self.transaction = transaction
        self.fail_put = fail_put

    def put_node(self, *args, **kwargs):
        if self.fail_put:
            raise RuntimeError("simulated graph write failure")
        return self.transaction.put_node(*args, **kwargs)

    def execute(self, *args, **kwargs):
        return self.transaction.execute(*args, **kwargs)


class _GraphWriteFailure:
    def __init__(self, graph) -> None:
        self.graph = graph
        self.database = graph.database

    @contextmanager
    def transaction(self):
        with self.graph.transaction() as transaction:
            yield _TransactionProxy(transaction, fail_put=True)


class _CrashBeforeCommit:
    def __init__(self, graph) -> None:
        self.graph = graph
        self.database = graph.database

    @contextmanager
    def transaction(self):
        with self.graph.transaction() as transaction:
            yield transaction
            raise KeyboardInterrupt("simulated process death")


class PolicyAtomicityTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.configure_native_state()
        self.path = self.root / "policy.json"

    def test_graph_write_failure_leaves_policy_file_byte_identical(self):
        store = policy.PolicyStore(self.path, graph=self.graph)
        store.set_value(
            "driver.poll_seconds", 8, "owner", graph=self.graph)
        before = self.path.read_bytes()

        with self.assertRaises(policy.PolicyError) as raised:
            store.set_value(
                "driver.poll_seconds", 9, "owner",
                graph=_GraphWriteFailure(self.graph),
            )

        self.assertEqual(raised.exception.code, policy.ERR_TRANSACTION_FAILED)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(store.get_float("driver.poll_seconds"), 8.0)
        self.assertEqual(list(self.root.glob(".policy-stage-*.json")), [])
        events = [
            node for node in self.graph.nodes_of_type("Event", limit=100)
            if node.payload.get("kind") == policy.EVENT_KIND
        ]
        self.assertEqual(len(events), 1)

    def test_uncommitted_stage_is_rolled_back_and_logged_on_load(self):
        store = policy.PolicyStore(self.path, graph=self.graph)
        store.set_value(
            "driver.poll_seconds", 8, "owner", graph=self.graph)
        before = self.path.read_bytes()

        with self.assertRaises(KeyboardInterrupt):
            store.set_value(
                "driver.poll_seconds", 9, "owner",
                graph=_CrashBeforeCommit(self.graph),
            )
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(list(self.root.glob(".policy-stage-*.json"))), 1)

        with self.assertLogs("agentos.policy", level="WARNING") as logs:
            # Normal registry construction finds the configured native graph itself.
            recovered = policy.PolicyStore(self.path)

        self.assertEqual(recovered.get_float("driver.poll_seconds"), 8.0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".policy-stage-*.json")), [])
        self.assertTrue(any("rolled back" in line for line in logs.output))

    def test_committed_stage_completes_file_on_load(self):
        store = policy.PolicyStore(self.path, graph=self.graph)
        with mock.patch.object(
                store, "_persist_values",
                side_effect=KeyboardInterrupt("simulated process death")):
            with self.assertRaises(KeyboardInterrupt):
                store.set_value(
                    "driver.poll_seconds", 9, "owner", graph=self.graph)
        self.assertFalse(self.path.exists())
        stage = json.loads(next(
            self.root.glob(".policy-stage-*.json")).read_text(encoding="utf-8"))
        event = self.graph.require(stage["event_id"])
        self.assertEqual(event.type, "Event")
        self.assertEqual(event.payload["kind"], policy.EVENT_KIND)
        self.assertEqual(event.payload["key"], stage["key"])
        self.assertEqual(event.payload["new"], 9.0)

        with self.assertLogs("agentos.policy", level="WARNING") as logs:
            recovered = policy.PolicyStore(self.path, graph=self.graph)

        self.assertEqual(recovered.get_float("driver.poll_seconds"), 9.0)
        persisted = json.loads(self.path.read_text(encoding="utf-8"))
        event = self.graph.require(persisted["event_id"])
        self.assertEqual(event.payload["kind"], policy.EVENT_KIND)
        self.assertTrue(any("completed" in line for line in logs.output))

    def test_graph_authority_is_mandatory_for_both_setters(self):
        for setter in (policy.PolicyStore.set_value, policy.set_value):
            parameter = inspect.signature(setter).parameters["graph"]
            self.assertIs(parameter.default, policy._GRAPH_UNSET)
            self.assertEqual(parameter.kind, inspect.Parameter.KEYWORD_ONLY)

        store = policy.PolicyStore(self.path)
        with self.assertRaises(policy.PolicyError) as raised:
            store.set_value(
                "driver.poll_seconds", 9, "owner-test", graph=None)
        self.assertEqual(raised.exception.code, policy.ERR_TRANSACTION_FAILED)
        self.assertFalse(self.path.exists())

        # Legacy omission resolves a real configured native graph; it never falls back
        # to the pre-K2 file-only behavior.
        store.set_value("driver.poll_seconds", 9, "owner-test")
        persisted = json.loads(self.path.read_text(encoding="utf-8"))
        event = self.graph.require(persisted["event_id"])
        self.assertEqual(event.payload["kind"], policy.EVENT_KIND)

    def test_event_and_file_share_the_authority_id(self):
        store = policy.PolicyStore(self.path, graph=self.graph)
        store.set_value(
            "notify.digest_max_count", 9, "owner-test", graph=self.graph)
        persisted = json.loads(self.path.read_text(encoding="utf-8"))
        event = self.graph.require(persisted["event_id"])

        self.assertEqual(event.payload, {
            "kind": policy.EVENT_KIND,
            "key": "notify.digest_max_count",
            "old": 5,
            "new": 9,
            "actor": "owner-test",
        })
        self.assertEqual(event.provenance, {"creator": "owner-test"})


if __name__ == "__main__":
    unittest.main()
