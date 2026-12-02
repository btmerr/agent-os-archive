from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import logging
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from agentos.connector_devices import (
    ConnectorDeviceError,
    DeviceUnavailable,
    PairingRejected,
    REGISTRATION_KIND,
    REMOVAL_KIND,
    REVOCATION_KIND,
    ConnectorDeviceRegistry,
    register_device,
)
from agentos.storage import connector_history
from agentos.storage.blobs import BlobStore
from agentos.storage.connector_registry import device
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


UTC = timezone.utc
NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


class ConnectorDeviceRegistryTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.operational = self.root / "operational.db"
        self.graph.blobs = BlobStore(self.root / "blobs")
        self.private_key = ed25519.Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")

    def registry(self, now=NOW):
        return ConnectorDeviceRegistry(
            self.graph, self.operational, clock=lambda: now)

    def current(self, identity):
        with self.registry().access() as tx:
            row = connector_history.get(tx, "device", identity)
        return device(row) if row and not row["body"]["removed"] else None

    def register(self, identity="connector-device-1", *, expires_at=None):
        return self.registry().register(
            identity, self.public_key,
            {"model": "customer-cli", "label": "Studio Mac"},
            expires_at=expires_at, actor="brian")

    def challenge(self, identity="connector-device-1", *, now=NOW, ttl=300):
        return self.registry(now).issue_pairing_challenge(identity, ttl_seconds=ttl)

    def approve(self, challenge, *, now=NOW, signature=None):
        proof = signature if signature is not None else self.private_key.sign(
            challenge.message)
        return self.registry(now).answer_pairing(
            challenge.decision_id, choice="approve", signature=proof, owner="brian")

    def test_registration_persists_public_identity_and_metadata_only(self):
        registered = self.register()

        self.assertEqual(registered.identity, "connector-device-1")
        self.assertEqual(registered.public_key, self.public_key.strip())
        self.assertEqual(registered.metadata, {
            "label": "Studio Mac", "model": "customer-cli"})
        evidence = self.graph.get(registered.registration_evidence_id)
        self.assertEqual(evidence.type, "Evidence")
        self.assertEqual(evidence.payload["kind"], REGISTRATION_KIND)
        self.assertEqual(evidence.payload["identity"], registered.identity)
        self.assertEqual(evidence.payload["public_key"], self.public_key.strip())
        self.assertEqual(dict(evidence.payload["metadata"]), registered.metadata)
        self.assertNotIn("private_key", evidence.payload)
        self.assertNotIn("credential", evidence.payload)

    def test_valid_owner_answer_activates_and_reject_answer_does_not(self):
        self.register()
        challenge = self.challenge()
        decision = self.graph.get(challenge.decision_id)
        self.assertEqual(decision.type, "Decision")
        self.assertEqual(decision.payload["options"], ["approve", "reject"])
        self.assertTrue(decision.payload["owner_required"])
        self.assertEqual(decision.payload["expires_at"], challenge.expires_at)

        paired = self.approve(challenge)
        self.assertTrue(self.registry().eligible(
            paired.identity))
        answers = self.graph.neighbors(
            challenge.decision_id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "approve")
        self.assertEqual(answers[0][1].provenance["creator"], str(self.scope.principal))

        self.register("connector-device-2")
        rejected_challenge = self.challenge("connector-device-2")
        rejected = self.registry().answer_pairing(
            rejected_challenge.decision_id, choice="reject",
            owner="brian",
        )
        self.assertIsNone(rejected.paired_at)
        self.assertFalse(self.registry().eligible(
            rejected.identity))

    def test_wrong_signature_is_consumed_and_cannot_be_replayed(self):
        self.register()
        challenge = self.challenge()
        other_key = ed25519.Ed25519PrivateKey.generate()
        with self.assertRaisesRegex(PairingRejected, "invalid_signature"):
            self.approve(challenge, signature=other_key.sign(challenge.message))
        self.assertIsNone(self.current(
            "connector-device-1").paired_at)
        with self.assertRaisesRegex(PairingRejected, "replayed"):
            self.approve(challenge)
        self.assertFalse(self.registry().eligible(
            "connector-device-1"))

    def test_expired_challenge_is_hard_rejected(self):
        self.register()
        challenge = self.challenge(ttl=10)
        with self.assertRaisesRegex(PairingRejected, "expired"):
            self.approve(challenge, now=NOW + timedelta(seconds=10))
        device = self.current("connector-device-1")
        self.assertIsNone(device.paired_at)
        self.assertFalse(self.registry(NOW + timedelta(seconds=10)).eligible(
            device.identity))

    def test_successful_challenge_cannot_be_replayed(self):
        self.register()
        challenge = self.challenge()
        paired = self.approve(challenge)
        with self.assertRaisesRegex(PairingRejected, "replayed"):
            self.approve(challenge, now=NOW + timedelta(seconds=1))
        self.assertEqual(
            self.current(paired.identity).pairing_answer_id,
            paired.pairing_answer_id,
        )

    def test_revocation_and_device_expiry_are_hard_unavailability(self):
        self.register()
        paired = self.approve(self.challenge())
        self.assertEqual(self.registry().require_eligible(
            paired.identity).identity, paired.identity)
        revoked = self.registry(NOW + timedelta(seconds=1)).revoke(
            paired.identity,
            owner="brian",
            reason="retired laptop",
        )
        self.assertIsNotNone(revoked.revoked_at)
        self.assertFalse(self.registry(NOW + timedelta(seconds=1)).eligible(
            paired.identity))
        with self.assertRaises(DeviceUnavailable):
            self.registry(NOW + timedelta(seconds=1)).require_eligible(
                paired.identity)
        revocation = self.graph.get(revoked.revocation_evidence_id)
        self.assertEqual(revocation.payload["kind"], REVOCATION_KIND)
        self.assertEqual(revocation.provenance["creator"], str(self.scope.principal))

        expires = NOW + timedelta(minutes=1)
        self.register("connector-device-2", expires_at=expires)
        expiring = self.approve(self.challenge("connector-device-2"))
        self.assertTrue(self.registry(expires - timedelta(microseconds=1)).eligible(
            expiring.identity))
        self.assertFalse(self.registry(expires).eligible(
            expiring.identity))
        with self.assertRaises(DeviceUnavailable):
            self.registry(expires).require_eligible(expiring.identity)

    def test_removal_clears_operation_but_preserves_append_only_history(self):
        registered = self.register()
        self.approve(self.challenge())
        revoked = self.registry(NOW + timedelta(seconds=1)).revoke(
            registered.identity,
            owner="brian",
        )
        node_count = len(self.graph.recent(limit=1000))
        self.assertTrue(self.registry(NOW + timedelta(seconds=2)).remove(
            registered.identity,
            owner="brian",
        ))
        self.assertIsNone(self.current(registered.identity))
        self.assertFalse(self.registry(NOW + timedelta(seconds=2)).eligible(
            registered.identity))
        self.assertIsNotNone(self.graph.get(registered.registration_evidence_id))
        self.assertIsNotNone(self.graph.get(revoked.revocation_evidence_id))
        removals = [node for node in self.graph.nodes_of_type("Evidence")
                    if node.payload.get("kind") == REMOVAL_KIND]
        self.assertEqual(len(removals), 1)
        self.assertGreater(len(self.graph.recent(limit=1000)), node_count)

    def test_private_keys_and_credentials_are_never_persisted_or_logged(self):
        private_pem = self.private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        credential = "sk-customer-cli-credential-never-store"
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        self.addCleanup(root_logger.removeHandler, handler)

        with self.assertRaises(ConnectorDeviceError):
            register_device(
                self.graph,
                {"identity": "connector-private", "public_key": private_pem},
                operational_path=self.operational,
                now=NOW,
            )
        with self.assertRaises(ConnectorDeviceError):
            register_device(
                self.graph,
                {"identity": "connector-credential", "public_key": self.public_key,
                 "credential": credential},
                operational_path=self.operational,
                now=NOW,
            )
        with self.assertRaises(ConnectorDeviceError):
            register_device(
                self.graph,
                {"identity": "connector-metadata", "public_key": self.public_key,
                 "metadata": {"api_key": credential}},
                operational_path=self.operational,
                now=NOW,
            )
        self.register()
        challenge = self.challenge()
        signature = self.private_key.sign(challenge.message)
        self.approve(challenge, signature=signature)

        from psycopg import sql

        def stored_bytes(value):
            if isinstance(value, (bytes, memoryview)):
                raw = bytes(value)
                yield raw
                try:
                    yield from stored_bytes(json.loads(raw))
                except (ValueError, UnicodeDecodeError):
                    pass
            elif isinstance(value, str):
                yield value.encode()
            elif isinstance(value, dict):
                yield from stored_bytes(list(value.keys()))
                yield from stored_bytes(list(value.values()))
            elif isinstance(value, (list, tuple)):
                for item in value:
                    yield from stored_bytes(item)

        tables = self.admin.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='agentos' AND table_type='BASE TABLE'"
        ).fetchall()
        rows = []
        for (table,) in tables:
            rows.extend(self.admin.execute(sql.SQL("SELECT * FROM agentos.{}").format(
                sql.Identifier(table))).fetchall())
        graph_text = b"\0".join(stored_bytes(rows))
        operational_text = b"\0".join(
            path.read_bytes() for path in self.graph.blobs.root.rglob("*") if path.is_file())
        logs = stream.getvalue().encode()
        for forbidden in (private_pem.encode(), credential.encode(), signature):
            self.assertNotIn(forbidden, graph_text)
            self.assertNotIn(forbidden, operational_text)
            self.assertNotIn(forbidden, logs)
        columns = {row[0] for row in self.admin.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='agentos' AND table_name='connector_records'")}
        self.assertFalse(columns & {
            "private_key", "credential", "credentials", "token", "password"})


if __name__ == "__main__":
    unittest.main()
