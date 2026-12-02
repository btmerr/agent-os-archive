"""Disposable contract tests for the inactive credential broker.

Receipts are journaled in a disposable PostgreSQL project (tests/native_case.py).
"""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from agentos.access_broker import AccessBroker, AccessGrant, Observation, CREATE_GITHUB_DRAFT
from agentos import broker_protocol as wire
from agentos.credential_broker import CredentialBroker, load_credential, effect_fence
from agentos.ids import content_digest
from tests.native_case import NativeCase, refuse_sqlite_graph

NOW = datetime(2026, 10, 16, tzinfo=timezone.utc)
SECRET = "synthetic-broker-credential-never-serialize"


def grant_for(**changes):
    values = dict(workspace="/fixture", repository="acme/private", mission_id="mission",
                  run_id="run", principal="fixture-controller", operation=CREATE_GITHUB_DRAFT,
                  target=dict(repository="acme/private", base_branch="main", base_commit="a" * 40,
                              head_branch="agentos/run", head_commit="b" * 40, is_draft=True),
                  reviewed_candidate_digest=content_digest({"head": "b" * 40}),
                  destination=dict(provider="github", repository="acme/private",
                                   base_branch="main", head_branch="agentos/run"),
                  expires_at=(NOW + timedelta(minutes=5)).isoformat(), use_limit=1,
                  approving_answer_id="owner-answer")
    values.update(changes)
    return AccessGrant.derive(**values)


def result_for(grant):
    return {key: grant.target[key] for key in wire.RESULT_KEYS - {"number", "url"}} | {
        "number": 7, "url": f"https://github.com/{grant.repository}/pull/7"}


class Provider:
    def __init__(self):
        self.calls = 0
        self.observations = 0
        self.record = None
        self.mode = "success"

    def mutate(self, grant):
        self.calls += 1
        if self.mode == "death_before":
            raise KeyboardInterrupt()
        if self.mode == "secret_error":
            error = RuntimeError(SECRET)
            error.code = "github." + SECRET
            raise error
        self.record = result_for(grant)
        if self.mode == "death_after":
            raise KeyboardInterrupt()
        if self.mode == "timeout":
            raise TimeoutError(SECRET)
        if self.mode == "url_secret":
            self.record["url"] += "?token=" + SECRET
        return {**self.record, "token": SECRET}

    def observe(self, grant):
        self.observations += 1
        return (Observation.FOUND, self.record) if self.record else (Observation.ABSENT, None)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class CredentialBrokerTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.fences = self.root / "fences"
        self.fences.mkdir(mode=0o700)
        self.grant = grant_for()
        self.grants = {self.grant.id: self.grant}
        self.provider = Provider()
        self.revoked = False
        self.access = AccessBroker(self.graph, clock=lambda: NOW)
        self.broker = CredentialBroker(
            access=self.access, resolve_grant=self.grants.get,
            approval_check=lambda g: "access.approval_revoked" if self.revoked else None,
            provider=self.provider, allowed_uid=10002, principal="fixture-controller",
            grant_id=self.grant.id, fence_root=self.fences)

    def call(self, request=None):
        return self.broker.dispatch(request or wire.request_for(self.grant), uid=10002)

    def test_intent_precedes_provider_and_duplicate_is_cached(self):
        mutate = self.provider.mutate
        def checked(grant):
            self.assertTrue(any(n.payload.get("access_status") == "intent"
                                for n in self.access._receipts(grant.id)))
            return mutate(grant)
        self.provider.mutate = checked
        self.assertEqual(self.call()["status"], "success")
        self.assertEqual(self.call()["status"], "success")
        self.assertEqual(self.provider.calls, 1)
        self.assertNotIn(SECRET, json.dumps([n.payload for n in self.access._receipts(self.grant.id)]))

    def test_unknown_fields_operations_effect_ids_and_peer_cannot_call(self):
        base = wire.request_for(self.grant)
        mutations = [dict(base, principal="owner"), dict(base, command="rm -rf /"),
                     dict(base, credentials=SECRET), dict(base, url="https://evil.invalid"),
                     dict(base, provider="other"), dict(base, operation="github.merge"),
                     dict(base, effect_id="effect-" + content_digest("forged"))]
        for value in mutations:
            with self.subTest(value=list(value)):
                self.assertEqual(self.call(value)["status"], "refused")
        self.assertEqual(self.broker.dispatch(base, uid=10003)["code"], "broker.peer_refused")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.access._receipts(self.grant.id), [])

    def test_nested_drift_refused_without_mutation(self):
        for field in ("head_commit", "repository", "base_branch"):
            value = deepcopy(wire.request_for(self.grant))
            value["binding"]["target"][field] = "c" * 40 if field == "head_commit" else "other"
            self.assertEqual(self.call(value)["status"], "refused")
        value = deepcopy(wire.request_for(self.grant))
        value["binding"]["reviewed_candidate_digest"] = content_digest("different")
        self.assertEqual(self.call(value)["code"], "access.reviewed_candidate_stale")
        self.assertEqual(self.provider.calls, 0)

    def test_revoked_expired_and_changed_authority_refuse_cached_success(self):
        self.assertEqual(self.call()["status"], "success")
        self.revoked = True
        self.assertEqual(self.call()["code"], "access.approval_revoked")
        self.revoked = False
        self.access.clock = lambda: NOW + timedelta(hours=1)
        self.assertEqual(self.call()["code"], "access.expired")
        self.access.clock = lambda: NOW
        self.grants.clear()
        self.assertEqual(self.call()["status"], "refused")
        self.assertEqual(self.provider.calls, 1)

    def test_revocation_after_intent_stops_emission(self):
        calls = []
        def approval(grant):
            calls.append(grant.id)
            return "access.approval_revoked" if self.access._receipts(grant.id) else None
        self.broker.approval_check = approval
        self.assertEqual(self.call()["code"], "access.approval_revoked")
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(self.provider.calls, 0)

    def test_death_before_call_never_replays_after_absence(self):
        self.provider.mode = "death_before"
        with self.assertRaises(KeyboardInterrupt): self.call()
        self.provider.mode = "success"
        self.assertEqual(self.call()["status"], "unresolved")
        self.assertEqual(self.provider.calls, 1)

    def test_death_after_call_recovers_existing_object(self):
        self.provider.mode = "death_after"
        with self.assertRaises(KeyboardInterrupt): self.call()
        self.provider.mode = "success"
        self.assertEqual(self.call()["status"], "success")
        self.assertEqual(self.provider.calls, 1)

    def test_timeout_requires_observe_only_and_never_reemits(self):
        self.provider.mode = "timeout"
        self.assertEqual(self.call()["status"], "unresolved")
        self.assertEqual(self.call()["status"], "unresolved")
        observed = self.call(wire.request_for(self.grant, action="observe"))
        self.assertEqual(observed["status"], "success")
        self.assertEqual(self.call()["status"], "success")
        self.assertEqual(self.provider.calls, 1)

    def test_new_expiry_cannot_reset_effect_identity(self):
        self.provider.mode = "death_before"
        with self.assertRaises(KeyboardInterrupt): self.call()
        renewed = grant_for(expires_at=(NOW + timedelta(hours=1)).isoformat())
        self.grants[renewed.id] = renewed
        self.broker.grant_id = renewed.id  # A new trusted launch binding, not client input.
        self.assertEqual(wire.effect_id(renewed), wire.effect_id(self.grant))
        self.assertEqual(self.call(wire.request_for(renewed))["code"], "broker.effect_already_bound")
        self.assertEqual(self.provider.calls, 1)

    def test_secrets_in_errors_and_urls_never_reach_receipts(self):
        for mode in ("secret_error", "url_secret"):
            self.provider.mode = mode
            grant = grant_for(run_id=mode)
            self.grants[grant.id] = grant
            self.broker.grant_id = grant.id
            response = self.call(wire.request_for(grant))
            self.assertNotIn(SECRET, json.dumps(response))
            self.assertNotIn(SECRET, json.dumps([n.payload for n in self.access._receipts(grant.id)]))
            self.assertNotEqual(response["status"], "success")

    def test_cross_instance_effect_fence_refuses_overlap(self):
        with effect_fence(self.fences, wire.effect_id(self.grant)):
            self.assertEqual(self.call()["code"], "broker.busy")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.call()["status"], "success")

    def test_valid_other_grant_cannot_expand_the_launch_scope(self):
        other = grant_for(run_id="other-run")
        self.grants[other.id] = other
        self.assertEqual(self.call(wire.request_for(other))["code"], "broker.scope_refused")
        self.assertEqual(self.provider.calls, 0)

    def test_observation_without_intent_does_not_create_authority(self):
        self.assertEqual(self.call(wire.request_for(self.grant, action="observe"))["code"],
                         "access.intent_missing")
        self.assertEqual(self.provider.observations, 0)
        self.assertEqual(self.access._receipts(self.grant.id), [])

    def test_repeated_unknown_observations_do_not_grow_receipts(self):
        self.provider.mode = "death_before"
        with self.assertRaises(KeyboardInterrupt): self.call()
        request = wire.request_for(self.grant, action="observe")
        for _ in range(20): self.assertEqual(self.call(request)["status"], "unresolved")
        self.assertEqual(len(self.access._receipts(self.grant.id)), 2)
        self.assertEqual(self.provider.calls, 1)

    def test_unrecordable_intent_never_calls_provider(self):
        from psycopg.errors import ReadOnlySqlTransaction
        # The database refuses every receipt write, as a read-only session would.
        refused = ReadOnlySqlTransaction("cannot execute INSERT in a read-only transaction")
        with patch.object(self.access, "_append", side_effect=refused):
            self.assertNotEqual(self.call()["status"], "success")
        self.assertEqual(self.provider.calls, 0)

    def test_unexpected_failure_after_provider_is_unresolved_not_refused(self):
        with patch.object(self.access, "_success", side_effect=RuntimeError(SECRET)):
            response = self.call()
        self.assertEqual(response["status"], "unresolved")
        self.assertNotIn(SECRET, json.dumps(response))
        self.assertEqual(self.call()["status"], "success")
        self.assertEqual(self.provider.calls, 1)

    def test_every_removed_binding_field_and_type_confusion_refuses(self):
        original = wire.request_for(self.grant)
        paths = [(), ("binding",), ("binding", "target"), ("binding", "destination")]
        for path in paths:
            base = original
            for key in path: base = base[key]
            for key in base:
                value = deepcopy(original)
                node = value
                for part in path: node = node[part]
                node.pop(key)
                self.assertEqual(self.call(value)["status"], "refused", (path, key))
        for confused in ({}, [], None, True, 42):
            value = deepcopy(original)
            value["action"] = confused
            self.assertEqual(self.call(value)["status"], "refused")
        self.assertEqual(self.provider.calls, 0)

    def test_oversize_and_trailing_frames_refuse_before_dispatch(self):
        for payload in (struct.pack("!I", wire.MAX_BYTES + 1),
                        struct.pack("!I", 2) + b"{}x"):
            first, second = socket.socketpair()
            try:
                first.sendall(payload); first.shutdown(socket.SHUT_WR)
                with self.assertRaises(wire.BrokerRefusal): wire.receive(second)
            finally:
                first.close(); second.close()

    def test_runtime_refuses_unqualified_platform(self):
        with patch("agentos.credential_broker.sys.platform", "darwin"):
            with self.assertRaises(wire.BrokerRefusal): self.broker.serve(None)

    def test_runtime_refuses_missing_controls_and_elevated_peer(self):
        from agentos.credential_broker import _qualified_runtime, _restricted_process
        with patch("agentos.credential_broker.Path.read_text", side_effect=PermissionError):
            self.assertFalse(_qualified_runtime())
        safe = "Uid:\t10002 10002 10002 10002\nNoNewPrivs:\t1\nCapEff:\t0\nCapPrm:\t0\nCapAmb:\t0\n"
        for changed in (safe.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0"),
                        safe.replace("CapPrm:\t0", "CapPrm:\t1"),
                        safe.replace("10002 10002 10002 10002", "10002 10002 0 10002"),
                        safe.replace("10002 10002 10002 10002", "")):
            with patch("agentos.credential_broker.Path.read_text", return_value=changed):
                self.assertFalse(_restricted_process(123, 10002))
        with patch("agentos.credential_broker.Path.read_text", return_value=safe):
            self.assertTrue(_restricted_process(123, 10002))

    def test_strict_json_framing_and_credential_file_rules(self):
        for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'x', b'[]' * 10000):
            with self.assertRaises(wire.BrokerRefusal): wire.decode(raw)
        path = self.root / "credential"
        os.chmod(self.root, 0o700)
        path.write_text(SECRET)
        os.chmod(path, 0o600)
        self.assertEqual(load_credential(path), SECRET)
        os.chmod(path, 0o644)
        with self.assertRaises(wire.BrokerRefusal): load_credential(path)
        os.chmod(path, 0o600)
        link = self.root / "credential-link"
        link.symlink_to(path)
        with self.assertRaises(wire.BrokerRefusal): load_credential(link)
        first, second = socket.socketpair()
        self.addCleanup(first.close); self.addCleanup(second.close)
        wire.send(first, wire.request_for(self.grant))
        self.assertEqual(wire.receive(second), wire.request_for(self.grant))


if __name__ == "__main__":
    unittest.main()
