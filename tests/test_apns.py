from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import os
import threading
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from agentos import apns as apns_module
from agentos.apns import APNSChannel, APNSConfig, HTTP2Transport
from agentos.attention import (
    EFFECT_DECISION_NOTIFICATION,
    EFFECT_NOTIFICATION_ATTEMPT,
    EFFECT_NOTIFICATION_DIGEST,
    Notifier,
)
from agentos.doctor import diagnose
from agentos.cooccurrence import SettleResult
from agentos.backup import resolve_mirror
from agentos.push import register_device
from agentos.storage.push_registry import PushRegistry
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

try:
    from support import install_thread_leak_check
except ImportError:  # imported as tests.test_apns
    from tests.support import install_thread_leak_check


# A delivery worker commits its dispatch and outcome in PostgreSQL
# transactions. The waits below return as soon as the fact appears; the bound
# leaves room for check machines that run about 16 times slower.
WORKER_BOUND_SECONDS = 30.0


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@contextmanager
def capture_provider_signings(times):
    signed = []
    provider_token = APNSConfig.provider_token
    # The mock clock must never exhaust: an extra time.time() read under
    # gate load turned a finite side_effect list into StopIteration and
    # redded an unrelated candidate (c60fa46, 2026-08-10). Consume the
    # provisioned instants in order, then hold the last one steady.
    # Instants are consumed ONLY by the test's own thread: a background
    # thread leaked from an earlier module in the same shard process can
    # otherwise steal an instant and shift every later signing by one
    # ([1001] != [1000], gate red on 6ead103, 2026-08-10).
    queue = list(times)
    held = [queue[0] if queue else 0.0]
    test_thread = threading.get_ident()

    def clock():
        if queue and threading.get_ident() == test_thread:
            held[0] = queue.pop(0)
        return held[0]

    def sign(config, *, issued_at=None):
        signed.append((config.team_id, config.key_id, issued_at))
        return provider_token(config, issued_at=issued_at)

    with mock.patch.object(APNSConfig, "provider_token", new=sign), \
            mock.patch("agentos.apns.time.time", side_effect=clock):
        yield signed


class Response:
    def __init__(self, status=200, reason=None):
        self.status_code = status
        self.reason = reason
    def json(self):
        return {} if self.reason is None else {"reason": self.reason}


class Transport:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])
        self.called = threading.Event()
    def post(self, url, *, headers, content):
        self.calls.append((url, headers, json.loads(content)))
        self.called.set()
        response = self.responses.pop(0) if self.responses else Response()
        if isinstance(response, Exception):
            raise response
        return response


class APNSTest(NativeGraphCase):
    """The APNs channel's provider requests on the PostgreSQL project graph."""

    def setUp(self):
        super().setUp()
        # Before any channel work, so the check runs after its cleanups
        # (two leaked notification-apns threads from this module sat in the
        # 2026-08-11 shard-6 wedge dump).
        install_thread_leak_check(self)
        # Native channels keep devices in the project's push registry; the
        # path stays only because APNSChannel and register_device take one.
        self.operational = self.root / "operational.db"
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.config = APNSConfig("KEY123", "TEAM123", self.key)
        with apns_module._provider_token_lock:
            apns_module._provider_token_cache.clear()

    def register(self, token_char, environment="sandbox", device="device-123"):
        return register_device(self.graph, {"device_id": device,
            "token": token_char * 64, "bundle_id": "com.btm.agentos",
            "environment": environment}, operational_path=self.operational)

    def test_provider_token_shape_and_signature(self):
        token = self.config.provider_token(issued_at=123456)
        header, claims, signature = token.split(".")
        self.assertEqual(json.loads(decode(header)), {"alg": "ES256", "kid": "KEY123"})
        self.assertEqual(json.loads(decode(claims)), {"iss": "TEAM123", "iat": 123456})
        raw = decode(signature)
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                   int.from_bytes(raw[32:], "big"))
        self.key.public_key().verify(der, f"{header}.{claims}".encode(),
                                     ec.ECDSA(hashes.SHA256()))

    def test_routes_every_device_and_builds_alert(self):
        self.register("a", "sandbox", "device-aaa")
        self.register("b", "production", "device-bbb")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        result = channel.deliver_notification({"title": "Mission failed", "body": "boom",
                                               "mission": "M123",
                                               "controls": ["Resume", "Review"]})
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(transport.calls[0][0],
                         f"https://api.sandbox.push.apple.com/3/device/{'a' * 64}")
        self.assertEqual(transport.calls[1][0],
                         f"https://api.push.apple.com/3/device/{'b' * 64}")
        for url, headers, payload in transport.calls:
            self.assertEqual(headers["apns-topic"], "com.btm.agentos")
            self.assertEqual(headers["apns-push-type"], "alert")
            self.assertEqual(headers["apns-priority"], "10")
            self.assertTrue(headers["authorization"].startswith("bearer "))
            self.assertEqual(payload["deep_link"], "agentos://mission/M123")
            self.assertEqual(payload["aps"]["alert"]["title"], "Mission failed")
            self.assertEqual(payload["aps"]["category"], "AGENTOS_RESUME")
            self.assertEqual(payload["aps"]["thread-id"], "agentos.mission-M123")
            self.assertEqual(headers["apns-collapse-id"], "mission-M123")
            self.assertEqual(payload["controls"], ["Resume", "Review"])

    def test_priority_follows_the_notification_tier(self):
        self.register("a", "sandbox", "device-aaa")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        channel.deliver_notification({"title": "Digest", "body": "routine", "tier": "FYI", "digest": True})
        channel.deliver_notification({"title": "Blocked", "body": "now", "tier": "BLOCKED", "mission": "M1"})
        channel.deliver_notification({"title": "Untiered", "body": "default"})
        self.assertEqual([headers["apns-priority"] for _, headers, _ in transport.calls], ["5", "10", "10"])

    def test_provider_token_reuses_then_refreshes_at_window_expiry(self):
        self.register("a")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        with capture_provider_signings(
                [1000.0, 2799.0, 2800.0]) as signed:
            channel.deliver_notification({"title": "One", "body": "first"})
            channel.deliver_notification({"title": "Two", "body": "second"})
            channel.deliver_notification({"title": "Three", "body": "third"})

        self.assertEqual([row[2] for row in signed], [1000, 2800])
        authorizations = [call[1]["authorization"] for call in transport.calls]
        self.assertEqual(authorizations[0], authorizations[1])
        self.assertNotEqual(authorizations[1], authorizations[2])

    def test_provider_token_cache_is_scoped_to_team_and_key_id(self):
        self.register("a")
        transport = Transport()
        changed = APNSConfig("KEY456", "TEAM123", self.key)
        with capture_provider_signings([1000.0, 1001.0]) as signed:
            APNSChannel(self.graph, self.operational, self.config,
                        transport).deliver_notification({"title": "One"})
            APNSChannel(self.graph, self.operational, changed,
                        transport).deliver_notification({"title": "Two"})

        self.assertEqual(signed, [
            ("TEAM123", "KEY123", 1000), ("TEAM123", "KEY456", 1001),
        ])

    def test_429_is_recorded_without_immediate_token_remint(self):
        self.register("a")
        transport = Transport([
            Response(429, "TooManyProviderTokenUpdates"), Response(),
        ])
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        with capture_provider_signings([1000.0, 1001.0]) as signed:
            failed = channel.deliver_notification({"title": "One"})
            recorded = PushRegistry(self.graph).health()["last_send"]
            channel.deliver_notification({"title": "Two"})

        self.assertFalse(failed["ok"])
        self.assertEqual(failed["failures"][0]["status"], 429)
        self.assertEqual(failed["failures"][0]["reason"],
                         "TooManyProviderTokenUpdates")
        self.assertEqual(recorded["failures"][0]["reason"],
                         "TooManyProviderTokenUpdates")
        self.assertEqual([row[2] for row in signed], [1000])
        self.assertEqual(transport.calls[0][1]["authorization"],
                         transport.calls[1][1]["authorization"])

    def test_digest_and_unscoped_notifications_open_the_app_root(self):
        self.register("a")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        channel.deliver_notification({"title": "Daily digest", "body": "Two builds need you",
                                      "digest": True, "controls": ["Review", "Defer"]})
        channel.deliver_notification({"title": "Agent OS", "body": "Open the app"})
        self.assertEqual([call[2]["deep_link"] for call in transport.calls],
                         ["agentos://", "agentos://"])
        self.assertEqual(transport.calls[0][2]["aps"]["category"], "AGENTOS_REVIEW")
        self.assertEqual(transport.calls[0][2]["aps"]["thread-id"], "agentos.digest")
        self.assertEqual(transport.calls[0][1]["apns-collapse-id"], "digest")
        self.assertNotIn("category", transport.calls[1][2]["aps"])

    def test_failure_continues_and_410_prunes_with_provenance(self):
        self.register("a", device="device-aaa")
        self.register("b", device="device-bbb")
        transport = Transport([Response(410, "Unregistered"), RuntimeError("secret")])
        result = APNSChannel(self.graph, self.operational, self.config, transport)._send(
            "t", "b", "agentos://mission/M")
        self.assertEqual(result["attempted"], 2)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["unregistered"], 1)
        self.assertEqual(len(PushRegistry(self.graph).current_devices()), 1)
        events = [n for n in self.graph.nodes_of_type("Event")
                  if n.payload.get("kind") == "push.device_unregistered"]
        self.assertEqual(len(events), 1)
        prior = self.graph.neighbors(events[0].id, edge_type="derived_from", direction="out")
        self.assertTrue(prior)
        serialized = json.dumps(result)
        self.assertNotIn("a" * 64, serialized)
        self.assertNotIn("secret", serialized)

    def test_decision_payload_carries_full_contract_and_target_identifiers(self):
        self.register("a")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        decision = self.graph.put_node("Decision", {
            "title": "Approve the change", "options": ["approve", "reject"],
            "mission_id": "M999", "mission_goal": "Ship the thing",
            "why_now": "A decision is waiting.",
        }, {"creator": "test"})
        channel.deliver(decision)
        payload = transport.calls[0][2]
        self.assertEqual(payload["contract_version"], 2)
        self.assertEqual(payload["tier"], "NEEDS-YOU")
        self.assertEqual(payload["action"], "Review the decision")
        self.assertTrue(payload["reason"])
        self.assertEqual(payload["consequence"],
                         "Work on the affected goal remains blocked until it is resolved.")
        self.assertTrue(payload["recommendation"])
        self.assertEqual(payload["affected_goal"], "Ship the thing")
        self.assertEqual(payload["decision"], decision.id)
        self.assertEqual(payload["mission_id"], "M999")
        self.assertEqual(payload["deep_link"], f"agentos://decision/{decision.id}")
        self.assertEqual(payload["controls"], ["Review", "Revise", "Defer"])
        self.assertNotIn("digest", payload)
        self.assertNotIn("delivery_id", payload)

    def test_semantic_payload_stays_within_apns_limit(self):
        self.register("a")

        class SizedTransport(Transport):
            raw_length = 0

            def post(self, url, *, headers, content):
                result = super().post(url, headers=headers, content=content)
                self.raw_length = len(content)
                return result

        transport = SizedTransport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        decision = self.graph.put_node("Decision", {
            "title": "T" * 200,
            "options": ["approve", "reject"],
            "mission_id": "M" * 40,
            "mission_goal": "G" * 500,
            "why_now": "W" * 2000,
            "pr_url": "https://example.com/" + ("x" * 3000),
            "evidence_pack": {
                "risk_tier": "high",
                "blast_radius": {
                    "writable_paths": ["p" * 400], "engine": "codex",
                    "max_diff_lines": 500,
                    "containment": {"summary": "c" * 400},
                },
                "routing": {
                    "size": "large",
                    "selected": {"planning_effort": "high", "executor": "codex",
                                "reviewer_tier": "strict"},
                    "overrides": {"planning_effort": True},
                },
                "engine_mix": {"planning": "codex", "execution": "codex",
                               "review": "reviewer"},
                "action": "A" * 1000,
            },
        }, {"creator": "test"})
        channel.deliver(decision)
        self.assertLessEqual(transport.raw_length, 4096)

    def test_http2_transport_has_no_elapsed_time_verdict(self):
        client = mock.Mock()
        with mock.patch("agentos.apns.httpx.Client", return_value=client) as create:
            transport = HTTP2Transport()
        create.assert_called_once_with(http2=True, timeout=None)
        self.assertIs(transport.client, client)

    def test_doctor_is_read_only_and_configuration_is_secret_free(self):
        self.graph.state_root = self.root.resolve()
        # No backup mirror: the default resolves to this host's real mirror.
        no_mirror = resolve_mirror(env={}, home=self.root / "no-home")
        with mock.patch.dict(os.environ, {}, clear=True):
            report = diagnose(self.graph, mirror=no_mirror)["apns"]
        self.assertEqual(report["status"], "not_configured")
        self.assertEqual(report["environment"], "none")
        self.assertEqual(report["registered_device_count"], 0)
        # Read-only: no registration, no send summary, no operational file.
        self.assertEqual(PushRegistry(self.graph).current_devices(), [])
        self.assertIsNone(PushRegistry(self.graph).health()["last_send"])
        self.assertFalse(self.operational.exists())

    def test_partial_or_unusable_configuration_is_disabled(self):
        key_path = self.root / "key.p8"
        key_path.write_bytes(self.key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        with mock.patch.dict(os.environ, {"AGENTOS_APNS_KEY_PATH": str(key_path),
                                          "AGENTOS_APNS_KEY_ID": "KEY"}, clear=True):
            self.assertIsNone(APNSConfig.from_environment())


class APNSNotifierTest(NativeGraphCase):
    """The Notifier's APNs delivery on the PostgreSQL project graph."""

    def setUp(self):
        super().setUp()
        # Digest members enter through the service's terminal-state effect.
        # This fixture specifies notifications, not the cooccurrence cache.
        self.enterContext(mock.patch(
            "agentos.service.schedule_rebuild", return_value=SettleResult(0, 0)))
        self.service = self.make_service()
        # After the native service, whose artifact recorder writer lives for
        # the fixture; before the notifier, so the check still runs after the
        # notifier cleanups have stopped the delivery workers.
        install_thread_leak_check(self)
        self.operational = self.root / "operational.db"
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.config = APNSConfig("KEY123", "TEAM123", self.key)
        with apns_module._provider_token_lock:
            apns_module._provider_token_cache.clear()

    register = APNSTest.register

    def terminal_mission(self, notifier, goal):
        """Drive a Mission to FAILED; its notify_terminal effect queues one
        digest member through ``notifier``, under a live workflow claim."""
        self.service.notifier = notifier
        mission = self.mission("mission-apns", goal=goal,
                               payload={"engine": "stub", "repository": {}})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        self.service._observe(mission.id, "FAILED", trigger="provider_failed", blocked=goal)

    def test_receipt_deduplicates_channel(self):
        self.register("a")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        decision = self.graph.put_node("Decision", {"title": "Approve", "options": []},
                                       {"creator": "test"})
        notifier = Notifier(self.graph, channels=[channel])
        self.addCleanup(notifier.close)
        notifier.notify(decision)
        notifier.notify(decision)
        # v2 answer-race rule: pushes are scheduled, never synchronous; drive
        # the fire tick past the hold-down window deterministically.
        notifier.flush_due_digests(now=time.time() + 3600)
        self.assertTrue(transport.called.wait(WORKER_BOUND_SECONDS))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][2]["deep_link"],
                         f"agentos://decision/{decision.id}")
        self.assertEqual(transport.calls[0][2]["aps"]["category"], "AGENTOS_REVIEW")
        self.assertEqual(transport.calls[0][1]["apns-collapse-id"],
                         f"decision-{decision.id}")
        for _ in range(int(WORKER_BOUND_SECONDS / 0.01)):
            receipts = [
                node for _, node in self.graph.neighbors(
                    decision.id, edge_type="receipt_of", direction="in")
            ]
            if any(node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
                   for node in receipts):
                break
            threading.Event().wait(0.01)
        self.assertTrue(any(
            node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
            for node in receipts))

    def test_digest_delivery_identity_drives_collapse_not_a_shared_id(self):
        self.register("a")
        transport = Transport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        notifier = Notifier(self.graph, channels=[channel])
        self.addCleanup(notifier.close)
        self.terminal_mission(notifier, "Ship it")
        notifier.flush_due_digests(now=time.time() + 3600)
        self.assertTrue(transport.called.wait(WORKER_BOUND_SECONDS))
        payload = transport.calls[0][2]
        self.assertTrue(payload.get("delivery_id"))
        self.assertEqual(payload["contract_version"], 2)
        self.assertIn("count", payload)
        # apns-collapse-id is header-bounded to 64 bytes (existing _send_device
        # behavior); the sha256 delivery_id alone already exceeds that, so the
        # header carries a truncated prefix of the "digest-<id>" identity.
        self.assertEqual(transport.calls[0][1]["apns-collapse-id"],
                         f"digest-{payload['delivery_id']}"[:64])
        self.assertEqual(payload["aps"]["thread-id"],
                         f"agentos.digest-{payload['delivery_id']}")
        # Wait for the background completion write before tearDown closes
        # the graph, so the delivery worker never races a closed database.
        for _ in range(int(WORKER_BOUND_SECONDS / 0.01)):
            receipts = self.graph.nodes_of_type("Receipt", limit=1000)
            if any(node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST
                   and node.payload.get("delivery_id") == payload["delivery_id"]
                   for node in receipts):
                break
            threading.Event().wait(0.01)
        else:
            self.fail("digest outcome receipt was never recorded")

    def test_slow_provider_is_watched_off_driver_and_never_replayed(self):
        self.register("a")
        entered = threading.Event()
        release = threading.Event()

        class BlockingTransport(Transport):
            def post(inner, url, *, headers, content):
                inner.calls.append((url, headers, json.loads(content)))
                entered.set()
                release.wait()
                return Response()

        transport = BlockingTransport()
        channel = APNSChannel(self.graph, self.operational, self.config, transport)
        decision = self.graph.put_node(
            "Decision", {"title": "Review", "options": []}, {"creator": "test"})
        notifier = Notifier(self.graph, channels=[channel])
        # A failed assertion must not strand the provider thread on
        # release.wait(); the leak check would then blame the wrong line.
        self.addCleanup(notifier.close)
        self.addCleanup(release.set)

        notifier.notify(decision)
        notifier.flush_due_digests(now=time.time() + 3600)
        self.assertTrue(entered.wait(WORKER_BOUND_SECONDS))
        notifier.notify(decision)
        receipts = [
            node for _, node in self.graph.neighbors(
                decision.id, edge_type="receipt_of", direction="in")
        ]
        # v2 schedules record a decision_push_scheduled receipt before the
        # attempt; the single-attempt invariant is the ATTEMPT count.
        attempts = [node for node in receipts
                    if node.payload.get("effect") == EFFECT_NOTIFICATION_ATTEMPT]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(transport.calls), 1)

        release.set()
        for _ in range(int(WORKER_BOUND_SECONDS / 0.01)):
            receipts = [
                node for _, node in self.graph.neighbors(
                    decision.id, edge_type="receipt_of", direction="in")
            ]
            if any(node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
                   for node in receipts):
                break
            threading.Event().wait(0.01)
        self.assertTrue(any(
            node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
            for node in receipts))
        self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
