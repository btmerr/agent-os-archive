"""Disposable APNs token lifecycle and actual sender with a local fake transport."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric import ec
from agentos import push
from agentos.apns import APNSChannel, APNSConfig
from agentos.storage import push_history, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.push_registry import PushRegistry
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


BODY = dict(device_id='fixture-device-01', bundle_id='example.fixture', environment='sandbox', token='ab' * 32)


class Transport:
    def __init__(self):
        self.calls = []
        self.status, self.reason = 200, None
        self.before_response = lambda: None

    def post(self, url, *, headers, content):
        self.calls.append((url, content))
        self.before_response()
        return SimpleNamespace(status_code=self.status, json=lambda: {'reason': self.reason})


def send(channel):
    return channel.deliver_notification(dict(title='Fixture', body='Disposable sender proof', mission='fixture'))


def checks(admin, database, scope, reader, project, private):
    import psycopg
    graph = ProjectGraph(database, scope, project)
    store = PushRegistry(graph)
    register = lambda body=BODY: push.register_device(graph, body, operational_path='/unused-native-push.sqlite3')
    with ThreadPoolExecutor(max_workers=4) as workers:
        records = list(workers.map(lambda _: register(), range(4)))
    assert sum(item['created'] for item in records) == 1
    first = store.current_devices()[0]
    assert graph.require(first.graph_event_id).provenance['creator'] == str(scope.principal)
    reading = PushRegistry(ProjectGraph(database, Scope(scope.workspace, reader), project))
    assert reading.current_devices() == []
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.register(BODY))
    IdentityAdmin(admin).membership(scope.workspace, project, reader, 'writer')
    reading.register({**BODY, 'token': 'cd' * 32})
    assert store.current_devices() == [first]
    assert reading.current_devices()[0].token == 'cd' * 32
    # A project with no registration of its own pushes to its owner's devices
    # registered in another project; a non-owner member borrows nothing, and
    # the borrower never prunes a device it borrowed.
    borrower = PushRegistry(ProjectGraph(database, scope, private))
    assert borrower.current_devices() == [first]
    assert not borrower.prune(first) and store.current_devices() == [first]
    borrow_transport = Transport()
    borrow_channel = APNSChannel(ProjectGraph(database, scope, private), '/unused-native-push.sqlite3',
                                 APNSConfig('FIXTURE', 'FIXTURE', ec.generate_private_key(ec.SECP256R1())),
                                 transport=borrow_transport)
    assert send(borrow_channel)['succeeded'] == 1 and borrow_transport.calls[-1][0].endswith(first.token)
    IdentityAdmin(admin).membership(scope.workspace, private, reader, 'writer')
    assert PushRegistry(ProjectGraph(database, Scope(scope.workspace, reader), private)).current_devices() == []
    rejected(push.PushRegistrationError, lambda: register({**BODY, 'device_id': 'different-device-02'}))
    before = graph.mutation_token()
    with patch.object(push_history, 'record', side_effect=RuntimeError('fixture token rotation rollback')):
        rejected(RuntimeError, lambda: register({**BODY, 'token': 'ef' * 32}))
    assert graph.mutation_token() == before and store.current_devices() == [first]
    rotated = register({**BODY, 'token': 'ef' * 32})
    assert rotated['supersedes'] == first.graph_event_id
    assert not store.prune(first)
    current = store.current_devices()[0]
    transport = Transport()
    config = APNSConfig('FIXTURE', 'FIXTURE', ec.generate_private_key(ec.SECP256R1()))
    channel = APNSChannel(graph, '/unused-native-push.sqlite3', config, transport=transport)
    assert send(channel)['succeeded'] == 1 and transport.calls[-1][0].endswith(current.token)
    assert channel.device_store.health()['last_send']['succeeded'] == 1
    before = graph.mutation_token()
    with patch.object(GraphStore, 'put_edge', side_effect=RuntimeError('fixture prune evidence rollback')):
        rejected(RuntimeError, lambda: store.prune(current))
    assert graph.mutation_token() == before and store.current_devices() == [current]
    # APNs returns 410 for an old token after the same device has rotated.
    transport.status, transport.reason = 410, 'Unregistered'
    transport.before_response = lambda: register({**BODY, 'token': '12' * 32})
    response = send(channel)
    assert response['failed'] == 1 and response['unregistered'] == 0
    newest = store.current_devices()[0]
    assert newest.token == '12' * 32
    rejected(StorageError, lambda: channel._send_device(current, 'fixture', b'{}'))
    transport.before_response = lambda: None
    assert send(channel)['unregistered'] == 1
    assert store.current_devices() == []
    assert admin.execute('SELECT token,removed FROM agentos.push_registrations WHERE workspace_id=%s AND principal_id=%s',
                         (scope.workspace, scope.principal)).fetchone() == (None, True)
    renewed = register({**BODY, 'token': '12' * 32})
    assert renewed['created'] and renewed['registration_id'] != newest.graph_event_id
    assert not store.prune(newest)
    def wrong_fingerprint():
        with admin.transaction():
            admin.execute("UPDATE agentos.push_registrations SET token_fingerprint=repeat('0',64) WHERE NOT removed")
    rejected(psycopg.errors.CheckViolation, wrong_fingerprint)
    long_body = {**BODY, 'device_id': 'long-token-device', 'token': '34' * 256}
    register(long_body)
    long_device = next(item for item in store.current_devices() if item.device_id == long_body['device_id'])
    assert store.prune(long_device)
    with patch.object(push_history, 'append', side_effect=RuntimeError('fixture summary rollback')):
        rejected(RuntimeError, lambda: store.record_send_summary(dict(attempted=0, succeeded=0, failed=0, unregistered=0, failures=[], ok=True)))
    assert store.health()['last_send']['unregistered'] == 1
    rejected(ValueError, lambda: store.record_send_summary({'token': BODY['token']}))
    raw = b''.join(bytes(row[0]) for row in admin.execute('SELECT body FROM agentos.journal WHERE workspace_id=%s', (scope.workspace,)))
    for token in (BODY['token'], 'cd' * 32, 'ef' * 32, '12' * 32):
        assert token.encode() not in raw
    return config


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-push-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / 'bodies')
        scope, reader, project, private = scoped_identity(admin, 'native push proof')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            with patch.object(push, '_connect', side_effect=AssertionError('SQLite fallback')):
                config = checks(admin, database, scope, reader, project, private)
                assert recovery.verify(admin, scope.workspace, blobs)['healthy']
                with admin.transaction():
                    admin.execute("UPDATE agentos.push_registrations SET registered_at='drift' WHERE NOT removed")
                    with admin.transaction():
                        assert not push_history.comparison(admin, scope.workspace)['equal']
                    raise psycopg.Rollback()
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
                    restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                    try:
                        graph = ProjectGraph(restored_db, scope, project)
                        old = APNSChannel(graph, '/unused-native-push.sqlite3', config, transport=Transport())
                        recovery.fence_project(restored_db, scope, project, reason='disposable push restore')
                        rejected(StorageError, lambda: send(old))
                        assert not old.transport.calls
                        fresh = APNSChannel(graph, '/unused-native-push.sqlite3', config, transport=Transport())
                        assert send(fresh)['attempted'] == 0 and not fresh.transport.calls
                        updated = push.register_device(graph, {**BODY, 'token': '12' * 32}, operational_path='/unused-native-push.sqlite3')
                        assert updated['created']
                        assert send(fresh)['succeeded'] == 1 and len(fresh.transport.calls) == 1
                        assert recovery.verify(restored, scope.workspace, restored_blobs)['healthy']
                    finally:
                        restored_db.close()
        finally:
            database.close()
        return dict(schema='agentos.push-proof.v1', atomic_rotation_and_pruning=True, four_registration_contenders=True,
            stale_410_cannot_remove_replacement=True, principal_and_project_isolation=True,
            native_apns_sender_fake_transport=True, token_material_private=True, sanitized_health=True,
            cold_restore_requires_renewal=True, sqlite_fallback=False, providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
