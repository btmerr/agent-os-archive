"""Activate disposable imported credentials/devices without changing their secrets."""

from contextlib import closing
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import push
from agentos.graph import Graph
from agentos.principals import PrincipalError
from agentos.storage import cutover_authority, recovery
from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
from agentos.storage.blobs import BlobStore
from agentos.storage.credential_import import import_credentials
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.legacy import import_graph
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.push_registry import PushRegistry
from agentos.storage.security_import import import_security
from tools.postgres_core_proof import rejected
from tools.postgres_credential_proof import mapping
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-cutover-authority-') as directory, native_fixture(binaries) as (dsn, admin):
        root, snapshot = Path(directory), Path(directory) / 'closed.sqlite3'
        tokens = {name: 'fixture-secret-' + name for name in ('owner', 'reader', 'expired', 'revoked')}
        registration = push.validate_registration({'device_id': 'fixture-ipad-01', 'token': 'ab' * 32,
            'bundle_id': 'example.fixture', 'environment': 'sandbox'})
        older = push.validate_registration({'device_id': 'fixture-ipad-02', 'token': 'cd' * 32,
            'bundle_id': 'example.fixture', 'environment': 'sandbox'})
        event, private_event = closed_graph(admin, dsn, snapshot, 'closed cutover source', lambda graph: (
            graph.put_node('Event', {'kind': push.EVENT_KIND, 'token_fingerprint': registration.token_fingerprint,
                'platform': 'ios', 'registered_at': '2026-09-01T01:02:03+00:00'}, {'creator': 'fixture'}),
            graph.put_node('Event', {'kind': 'private'}, {'creator': 'fixture'})))
        with legacy_tables(snapshot) as tx, tx:
            tx.executescript(push._DDL)
            tx.execute('CREATE TABLE agent_principals(principal_id TEXT PRIMARY KEY,token_hash TEXT,scope TEXT,expires_at TEXT,'
                'created_at TEXT,rotated_at TEXT,revoked_at TEXT,owner INTEGER)')
            for name, token in tokens.items():
                tx.execute('INSERT INTO agent_principals VALUES(?,?,?,?,?,?,?,?)', (name, hashlib.sha256(token.encode()).hexdigest(),
                    'read-only' if name == 'reader' else 'full', '2020-01-01T00:00:00Z' if name == 'expired' else None,
                    '2020-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z' if name == 'revoked' else None,
                    int(name == 'owner')))
            tx.execute('INSERT INTO push_devices VALUES(?,?,?,?,?,?,?,?)', (registration.token_fingerprint, registration.token,
                *registration.identity, 'ios', event.id, event.payload['registered_at']))
            tx.execute('INSERT INTO push_devices VALUES(?,?,?,?,?,?,?,?)', (older.token_fingerprint, older.token,
                *older.identity, 'ios', 'event-in-an-older-epoch', event.payload['registered_at']))
        with closing(Graph.open_readonly(snapshot)) as graph:
            captured = [dict(row) for row in graph.operational().execute('SELECT * FROM agent_principals ORDER BY principal_id')]
        scope, reader, project, private = scoped_identity(admin, 'credential/device activation')
        identities = mapping(admin, scope.workspace, captured)
        blobs = BlobStore(root / 'bodies')
        options = dict(anchor_project=project, credential_ids=list(tokens),
            push_mapping={item.token_fingerprint: (project, scope.principal) for item in (registration, older)},
            blobs=blobs, reason='authorized disposable cutover')
        def activate(conn=admin, actor=scope, **changes):
            return cutover_authority.activate_imported(conn, actor, **(options | changes))
        rejected(StorageError, activate)
        import_graph(admin, snapshot, scope, node_projects={event.id: project, private_event.id: private},
            edge_projects={}, anchor_project=project, blobs=blobs)
        import_credentials(admin, snapshot, scope, principal_mapping=identities, anchor_project=project, blobs=blobs)
        import_security(admin, snapshot, scope, anchor_project=project, blobs=blobs)
        runtime_dsn = make_conninfo(dsn, user='aos_runtime')
        with psycopg.connect(runtime_dsn, autocommit=True) as runtime:
            rejected(StorageError, lambda: activate(conn=runtime))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: activate(actor=Scope(scope.workspace, reader)))
        rejected(StorageError, lambda: activate(credential_ids=['missing']))
        rejected(StorageError, lambda: activate(push_mapping={'missing': (project, scope.principal)}))
        rejected(StorageError, lambda: activate(push_mapping={registration.token_fingerprint: (private, scope.principal)}))
        before = recovery.verify(admin, scope.workspace, blobs)
        append = cutover_authority.append
        def interrupted(*args, **kwargs):
            append(*args, **kwargs)
            raise RuntimeError('fixture activation interrupted')
        with patch.object(cutover_authority, 'append', side_effect=interrupted):
            rejected(RuntimeError, activate)
        assert recovery.verify(admin, scope.workspace, blobs) == before
        assert activate() == {'credentials': 4, 'push_devices': 2, 'already_activated': False}
        assert activate()['already_activated']
        rejected(StorageError, lambda: activate(credential_ids=['owner']))
        database = Database(runtime_dsn)
        try:
            store = PostgresPrincipalStore(database, scope.workspace)
            owner = store.resolve(tokens['owner'], required_scope='full')
            assert owner.owner and owner.created_at == '2020-01-01T00:00:00Z' and owner.rotated_at == '2026-01-01T00:00:00Z'
            assert store.resolve(tokens['reader']).scope == 'read-only'
            for token, required in ((tokens['reader'], 'full'), (tokens['expired'], 'read-only'), (tokens['revoked'], 'read-only'), ('wrong', 'read-only')):
                rejected(PrincipalError, lambda: store.resolve(token, required_scope=required))
            native = ProjectGraph(database, scope, project)
            devices = PushRegistry(native).current_devices()
            assert len(devices) == 2 and {device.token for device in devices} == {registration.token, older.token}
            assert all(device.registered_at == event.payload['registered_at'] for device in devices)
            activation_events = [native.require(device.graph_event_id) for device in devices]
            assert {node.payload['source_event_available'] for node in activation_events} == {True, False}
            assert PushRegistry(ProjectGraph(database, Scope(scope.workspace, reader), project)).current_devices() == []
            # The owner's second project has no registration of its own, so it
            # borrows the owner's activated devices (cafe169f); others borrow nothing.
            borrowed = PushRegistry(ProjectGraph(database, scope, private)).current_devices()
            assert {device.token for device in borrowed} == {registration.token, older.token}
            journal = repr(admin.execute('SELECT body FROM agentos.journal WHERE workspace_id=%s', (scope.workspace,)).fetchall())
            assert registration.token not in journal and all(token not in journal for token in tokens.values())
            assert all(row['token_hash'] not in journal for row in captured)
            assert not admin.execute('SELECT activated FROM agentos.credential_history WHERE workspace_id=%s', (scope.workspace,)).fetchone()[0]
            assert recovery.verify(admin, scope.workspace, blobs)['healthy']
            references = [{'sha256': path.name, 'bytes': path.stat().st_size} for path in blobs.root.iterdir()]
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references) as (restored, _):
                restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                try:
                    assert PostgresPrincipalStore(restored_db, scope.workspace).resolve(tokens['owner']).owner
                    assert {device.token for device in PushRegistry(ProjectGraph(restored_db, scope, project)).current_devices()} == {registration.token, older.token}
                    CredentialAdmin(restored, scope.workspace).fence()
                    rejected(PrincipalError, lambda: PostgresPrincipalStore(restored_db, scope.workspace).resolve(tokens['owner']))
                    assert recovery.verify(restored, scope.workspace, blobs)['healthy']
                finally:
                    restored_db.close()
        finally:
            database.close()
        return {'healthy': True, 'same_hashes_owner_scope_expiry_and_tokens': True, 'expired_revoked_and_wrong_tokens_refused': True,
            'runtime_role_and_reader_activation_refused': True, 'exact_push_project_principal_required': True,
            'atomic_rollback_and_idempotence': True, 'no_secrets_in_journal': True, 'cold_restore_and_fence': True,
            'other_capabilities_not_activated': True, 'external_calls': False}


if __name__ == '__main__':
    proof_cli(prove, __doc__)
