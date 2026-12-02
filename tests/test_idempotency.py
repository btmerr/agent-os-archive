"""Adversarial durability tests for Agent API request idempotency."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import time
import unittest

from agentos.idempotency import RequestIdempotency, canonical_request_digest


class RequestIdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "requests.sqlite3"
        self.body_digest = canonical_request_digest({"b": 2, "a": 1})

    def tearDown(self):
        self.tmp.cleanup()

    def test_canonical_digest_ignores_object_order(self):
        self.assertEqual(
            self.body_digest,
            canonical_request_digest({"a": 1, "b": 2}),
        )

    def test_completed_response_replays_exactly_after_restart(self):
        first = RequestIdempotency(self.path, instance_id="first-process")
        decision = first.begin("legacy-agent", "retry-1", "/api/agent/v1/backlog",
                               self.body_digest)
        self.assertEqual(decision.action, "execute")
        exact = json.dumps({"z": 1, "result": ["same", "bytes"]})
        first.complete("legacy-agent", "retry-1", "/api/agent/v1/backlog",
                       self.body_digest, 202, exact)

        restarted = RequestIdempotency(
            self.path, instance_id="restarted-process")
        replay = restarted.begin("legacy-agent",
            "retry-1", "/api/agent/v1/backlog", self.body_digest)
        self.assertEqual(
            (replay.action, replay.status, replay.response_json),
            ("replay", 202, exact),
        )

    def test_same_key_different_route_or_body_is_stable_conflict(self):
        store = RequestIdempotency(self.path, instance_id="server")
        self.assertEqual(
            store.begin("legacy-agent", "same-key", "/api/agent/v1/backlog",
                        self.body_digest).action,
            "execute",
        )
        different = canonical_request_digest({"a": 2, "b": 2})
        self.assertEqual(
            store.begin("legacy-agent", "same-key", "/api/agent/v1/memories",
                        self.body_digest).action,
            "conflict",
        )
        self.assertEqual(
            store.begin("legacy-agent", "same-key", "/api/agent/v1/backlog",
                        different).action,
            "conflict",
        )

    def test_concurrent_follower_waits_and_receives_exact_response(self):
        store = RequestIdempotency(self.path, instance_id="server")
        self.assertEqual(
            store.begin("legacy-agent", "concurrent", "/api/agent/v1/backlog",
                        self.body_digest).action,
            "execute",
        )
        observed = []
        entered = threading.Event()

        def follow():
            entered.set()
            observed.append(store.begin("legacy-agent",
                "concurrent", "/api/agent/v1/backlog", self.body_digest))

        follower = threading.Thread(target=follow)
        follower.start()
        self.assertTrue(entered.wait(1))
        time.sleep(0.05)
        self.assertTrue(follower.is_alive())
        exact = '{"status": "accepted", "job_id": "01EXACT"}'
        store.complete("legacy-agent", "concurrent", "/api/agent/v1/backlog",
                       self.body_digest, 202, exact)
        follower.join(timeout=2)
        self.assertFalse(follower.is_alive())
        self.assertEqual(
            (observed[0].action, observed[0].status,
             observed[0].response_json),
            ("replay", 202, exact),
        )

    def test_restart_after_possible_mutation_never_executes_again(self):
        original = RequestIdempotency(self.path, instance_id="crashed")
        self.assertEqual(
            original.begin("legacy-agent", "crash-window", "/api/agent/v1/backlog",
                           self.body_digest).action,
            "execute",
        )
        # Model a crash after the service mutation and before response commit:
        # the durable reservation survives but has no safe response to replay.
        restarted = RequestIdempotency(self.path, instance_id="replacement")
        self.assertEqual(
            restarted.begin("legacy-agent", "crash-window", "/api/agent/v1/backlog",
                            self.body_digest).action,
            "ambiguous",
        )
        self.assertEqual(
            restarted.begin("legacy-agent", "crash-window", "/api/agent/v1/backlog",
                            self.body_digest).action,
            "ambiguous",
        )

    def test_abandoned_leader_in_same_process_does_not_block_forever(self):
        store = RequestIdempotency(self.path, instance_id="still-running")
        self.assertEqual(
            store.begin("legacy-agent", "abandoned", "/api/agent/v1/backlog",
                        self.body_digest).action,
            "execute",
        )
        started = time.monotonic()
        decision = store.begin("legacy-agent",
            "abandoned", "/api/agent/v1/backlog", self.body_digest,
            follower_timeout=0.02)
        self.assertEqual(decision.action, "ambiguous")
        self.assertLess(time.monotonic() - started, 0.5)

    def test_key_validation_bounds_storage_input(self):
        store = RequestIdempotency(self.path)
        self.assertTrue(store.validate_key("agent-retry_01"))
        for invalid in ("", " padded", "padded ", "line\nbreak", "x" * 201):
            self.assertFalse(store.validate_key(invalid), invalid)

    def test_principals_never_share_results_or_pending_ownership(self):
        store = RequestIdempotency(self.path, instance_id="server")
        route = "/api/agent/v1/backlog"
        self.assertEqual("execute", store.begin("alice", "same", route, self.body_digest).action)
        self.assertEqual("execute", store.begin("bob", "same", route, self.body_digest).action)
        store.complete("alice", "same", route, self.body_digest, 200, '{"owner":"alice"}')
        self.assertEqual("ambiguous", store.begin("bob", "same", route, self.body_digest, follower_timeout=0).action)
        store.complete("bob", "same", route, self.body_digest, 201, '{"owner":"bob"}')
        self.assertEqual('{"owner":"alice"}', store.begin("alice", "same", route, self.body_digest).response_json)
        self.assertEqual('{"owner":"bob"}', store.begin("bob", "same", route, self.body_digest).response_json)
        with self.assertRaises(RuntimeError):
            store.complete("mallory", "same", route, self.body_digest, 200, "stolen")

    def test_old_unscoped_responses_are_retained_but_never_disclosed_or_reexecuted(self):
        store = RequestIdempotency(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO agent_api_idempotency VALUES(?,?,?,'completed','old',200,?,1,1)",
                       ("old-key", "/route", self.body_digest, '{"private":"retained"}'))
        for principal in ("alice", "bob"):
            decision = store.begin(principal, "old-key", "/route", self.body_digest)
            self.assertEqual("ambiguous", decision.action)
            self.assertIsNone(decision.response_json)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual('{"private":"retained"}', db.execute("SELECT response_json FROM agent_api_idempotency").fetchone()[0])
            self.assertEqual(0, db.execute("SELECT count(*) FROM agent_api_scoped_idempotency").fetchone()[0])

    def test_principal_is_required_before_reservation(self):
        store = RequestIdempotency(self.path)
        with self.assertRaises(ValueError):
            store.begin("", "key", "/route", self.body_digest)


if __name__ == "__main__":
    unittest.main()
