"""Disposable signed connector lifecycle, owner isolation and restored activation proof."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from agentos.connector_devices import ConnectorDeviceRegistry, ConnectorDeviceError, PairingRejected
from agentos.storage import connector_history, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, proof_cli, scoped_identity, restored_native_fixture


def registry(database, scope, project, clock):
    return ConnectorDeviceRegistry(ProjectGraph(database, scope, project), '/unused-native-connector.sqlite3', clock=clock)


def versions(admin, workspace):
    return admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone()[0]


def checks(admin, database, scope, reader, project, private, clock, signing, key):
    import psycopg
    store = registry(database, scope, project, clock)
    outsider = registry(database, Scope(scope.workspace, reader), project, clock)
    device = store.register('fixture-device', key, {'model': 'fixture'}, actor='forged actor')
    assert store.graph.require(device.registration_evidence_id).provenance['creator'] == str(scope.principal)
    assert not store.eligible(device.identity)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: outsider.register('reader-device', key))
    identity = IdentityAdmin(admin)
    identity.membership(scope.workspace, project, reader, 'writer')
    for action in (lambda: outsider.register('writer-device', key), lambda: outsider.revoke(device.identity, owner='owner'),
                   lambda: outsider.issue_pairing_challenge(device.identity), lambda: outsider.remove(device.identity)):
        rejected(StorageError, action)
    with database.transaction(Scope(scope.workspace, reader)) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("UPDATE connector_records SET epoch=epoch+1"))
    with database.transaction(scope) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM connector_records"))
    rejected(ConnectorDeviceError, lambda: store.register('secret-device', key, {'private_key': 'refused'}))
    before = versions(admin, scope.workspace)
    with patch('agentos.storage.connector_history.append', side_effect=RuntimeError('fixture rollback')):
        rejected(RuntimeError, lambda: store.register('rollback-device', key))
    assert versions(admin, scope.workspace) == before
    assert not store.eligible('rollback-device')
    first = store.issue_pairing_challenge(device.identity)
    fresh = store.issue_pairing_challenge(device.identity)
    rejected(PairingRejected, lambda: store.answer_pairing(first.decision_id, choice='approve', signature=signing.sign(first.message)))
    rejected(StorageError, lambda: outsider.answer_pairing(fresh.decision_id, choice='approve', signature=signing.sign(fresh.message), owner='owner'))
    other = registry(database, scope, private, clock)
    other.register(device.identity, key)
    challenge = other.issue_pairing_challenge(device.identity)
    rejected(PairingRejected, lambda: other.answer_pairing(fresh.decision_id, choice='approve', signature=signing.sign(fresh.message)))
    rejected(PairingRejected, lambda: other.answer_pairing(challenge.decision_id, choice='approve', signature=signing.sign(fresh.message)))
    assert not other.eligible(device.identity)
    before = versions(admin, scope.workspace)
    original = connector_history.record
    def fail_activation(tx, kind, *args):
        if kind == 'device':
            raise RuntimeError('fixture failure after Answer and consumption')
        return original(tx, kind, *args)
    with patch.object(connector_history, 'record', side_effect=fail_activation):
        rejected(RuntimeError, lambda: store.answer_pairing(fresh.decision_id, choice='approve', signature=signing.sign(fresh.message)))
    assert versions(admin, scope.workspace) == before and not store.eligible(device.identity)
    def approve(_):
        try:
            return store.answer_pairing(fresh.decision_id, choice='approve', signature=signing.sign(fresh.message)).identity
        except PairingRejected:
            return None
    with ThreadPoolExecutor(max_workers=4) as workers:
        assert list(workers.map(approve, range(4))).count(device.identity) == 1
    assert store.eligible(device.identity)
    restored_pair = store.require_eligible(device.identity)
    assert store.graph.require(restored_pair.pairing_answer_id).provenance['creator'] == str(scope.principal)
    # An expired challenge is durably consumed; later changing the clock cannot reuse it.
    store.register('expires-device', key)
    expiring = store.issue_pairing_challenge('expires-device', ttl_seconds=1)
    future = registry(database, scope, project, lambda: clock() + timedelta(seconds=2))
    rejected(PairingRejected, lambda: future.answer_pairing(expiring.decision_id, choice='approve', signature=signing.sign(expiring.message)))
    rejected(PairingRejected, lambda: store.answer_pairing(expiring.decision_id, choice='approve', signature=signing.sign(expiring.message)))
    store.register('revoked-device', key)
    pending = store.issue_pairing_challenge('revoked-device')
    store.revoke('revoked-device')
    rejected(PairingRejected, lambda: store.answer_pairing(pending.decision_id, choice='approve', signature=signing.sign(pending.message)))
    assert store.remove('expires-device') and not store.remove('expires-device')
    new = store.register('expires-device', key)
    assert new.paired_at is None
    rejected(PairingRejected, lambda: store.answer_pairing(expiring.decision_id, choice='approve', signature=signing.sign(expiring.message)))
    decline = store.issue_pairing_challenge('expires-device')
    store.answer_pairing(decline.decision_id, choice='reject')
    assert not store.eligible('expires-device')
    return store


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    signing = Ed25519PrivateKey.generate()
    key = signing.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    now = datetime.now(timezone.utc)
    with TemporaryDirectory(prefix='aos-connectors-') as temporary, native_fixture(binaries) as (dsn, admin):
        root = Path(temporary)
        blobs = BlobStore(root / 'bodies')
        scope, reader, project, private = scoped_identity(admin, 'connector proof')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            with patch('agentos.connector_devices._connect', side_effect=AssertionError('SQLite fallback')):
                checks(admin, database, scope, reader, project, private, lambda: now, signing, key)
            assert recovery.verify(admin, scope.workspace, blobs)['healthy']
            with admin.transaction():
                admin.execute("UPDATE agentos.connector_records SET epoch=epoch+1 WHERE kind='device'")
                with admin.transaction():
                    assert not connector_history.comparison(admin, scope.workspace)['equal']
                raise psycopg.Rollback()
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
                restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                try:
                    old = registry(restored_db, scope, project, lambda: now)
                    pending = old.issue_pairing_challenge('expires-device')
                    recovery.fence_project(restored_db, scope, project, reason='disposable restore')
                    rejected(StorageError, lambda: old.eligible('fixture-device'))
                    new = registry(restored_db, scope, project, lambda: now)
                    assert not new.eligible('fixture-device') and not new.eligible('revoked-device')
                    rejected(PairingRejected, lambda: new.answer_pairing(pending.decision_id, choice='approve', signature=signing.sign(pending.message)))
                    renewed = new.issue_pairing_challenge('fixture-device')
                    new.answer_pairing(renewed.decision_id, choice='approve', signature=signing.sign(renewed.message))
                    assert new.eligible('fixture-device') and not new.eligible('revoked-device')
                    assert recovery.verify(restored, scope.workspace, restored_blobs)['healthy']
                finally:
                    restored_db.close()
        finally:
            database.close()
        return dict(schema='agentos.connector-proof.v1', owner_and_scope_denials=True,
            atomic_activation_and_rejection=True, four_contenders_one_activation=True,
            cold_restore_and_fresh_pairing=True, historical_state_drift_detected=True,
            sqlite_fallback=False, providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
