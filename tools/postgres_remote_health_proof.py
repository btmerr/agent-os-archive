"""Disposable native remote parking, observation expiry, import and restore proof."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.graph import Graph
from agentos.service import MissionService
from agentos.storage import recovery, remote_health
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.legacy import import_graph
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.remote_health_import import import_remote_health
from tools.postgres_core_proof import rejected
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def service(graph, root, identity='registry-one'):
    instance = MissionService.__new__(MissionService)
    instance.graph, instance.state_root = graph, root
    instance._remote_registry_identity = identity
    instance._remote_parking, instance._remote_canary_bindings, instance._remote_canary_failures = {}, {}, {}
    def offerings():
        instance._activate_remote_registry(instance._remote_registry_identity)
        return (), instance._remote_registry_identity
    instance._load_remote_offerings = offerings
    instance._activate_remote_registry(identity)
    return instance


def exercise_service(graph, root):
    # Admission's placement scorer activates the registry inside a read
    # snapshot: that must select hosts, not raise a forbidden-write error.
    def latest_registry_identity():
        with graph.database.transaction(graph.scope) as conn:
            latest = remote_health._latest(conn, graph.scope, graph.project, remote_health._stream(graph.project))
            return latest['payload']['registry_identity'] if latest else None
    with graph.database.read_snapshot(graph.scope):
        snapshot_bound = service(graph, root, identity='registry-snapshot')
        assert not snapshot_bound._remote_pool_is_parked('any-host', 'codex', 'registry-snapshot')
    assert latest_registry_identity() != 'registry-snapshot'
    current = service(graph, root)
    assert latest_registry_identity() == 'registry-one'
    assert current._remote_pool_is_parked('auth-host', 'codex', 'registry-one')
    run = graph.put_node('Run', {'execution_host': 'worker', 'engine': 'codex',
        'remote_registry_identity': 'registry-one'}, {'creator': 'fixture'})
    failure = {'status': 'provider_failed', 'reason': 'fixture failure',
        'started_at': '2026-09-10T00:00:00+00:00', 'observed_at': '2026-09-10T00:00:01+00:00'}
    current._record_remote_pool_outcome(run, failure)
    assert remote_health.read(graph, 'worker', 'codex', 'registry-one')['failure_count'] == 1
    current._record_remote_pool_outcome(run, {'status': 'succeeded'})
    assert remote_health.read(graph, 'worker', 'codex', 'registry-one')['failure_count'] == 0
    # Expired partial streaks cannot combine with a later observation to park.
    current._record_remote_pool_outcome(run, failure)
    with patch.object(remote_health, 'FRESH_SECONDS', 0):
        current._record_remote_pool_outcome(run, failure)
        assert remote_health.read(graph, 'worker', 'codex', 'registry-one')['failure_count'] == 0
    assert remote_health.read(graph, 'worker', 'codex', 'registry-one')['failure_count'] == 1
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda _: current._record_remote_pool_outcome(run, failure), range(8)))
    assert current._remote_pool_is_parked('worker', 'codex', 'registry-one')
    assert len(graph.produced_events(run.id, kind='remote.pool_parked')) == 1
    current._record_remote_pool_outcome(run, {'status': 'succeeded'})
    with patch.object(remote_health, 'FRESH_SECONDS', 0):
        assert current._remote_pool_is_parked('worker', 'codex', 'registry-one')
    assert current._durable_park_canary_failure(('auth-native', 'codex'), 'authentication failed', 'registry-one', force=True)
    rebuilt = service(graph, root)
    assert rebuilt._remote_pool_is_parked('auth-native', 'codex', 'registry-one')
    rebuilt._remote_parking[('auth-native', 'codex')] = 'authentication failed'
    rebuilt._release_transient_remote_park('auth-native', 'codex', 'registry-one')
    assert ('auth-native', 'codex') in rebuilt._remote_parking
    rebuilt._activate_remote_registry('registry-two')
    assert not rebuilt._remote_pool_is_parked('auth-host', 'codex', 'registry-one')
    assert not rebuilt._durable_park_canary_failure(('worker', 'codex'), 'stale run', 'registry-one', force=True)
    rebuilt._record_remote_pool_outcome(run, failure)
    assert remote_health.read(graph, 'worker', 'codex', 'registry-two') is None
    rebuilt._activate_remote_registry('registry-one')
    assert not rebuilt._remote_pool_is_parked('worker', 'codex', 'registry-one')
    assert not rebuilt._remote_pool_is_parked('auth-host', 'codex', 'registry-one')
    assert rebuilt._durable_park_canary_failure(('restored', 'codex'), 'authentication failed', 'registry-one', force=True)
    with graph.transaction():
        assert rebuilt._remote_pool_is_parked('restored', 'codex', 'registry-one')
    try:
        with graph.transaction():
            rebuilt._activate_remote_registry('rollback')
            raise RuntimeError('fixture interrupted')
    except RuntimeError:
        pass
    assert remote_health.read(graph, 'restored', 'codex', 'registry-one')['parked']


def exercise(dsn, admin, root, identity):
    import psycopg
    from psycopg.conninfo import make_conninfo

    scope, reader, project, private = identity
    snapshot, blobs = root / 'remote-health.sqlite3', BlobStore(root / 'bodies')
    first, second = closed_graph(admin, dsn, snapshot, 'closed remote health source', lambda legacy: (
        legacy.put_node('Event', {'kind': 'fixture.public'}, {'creator': 'fixture'}),
        legacy.put_node('Event', {'kind': 'fixture.private'}, {'creator': 'fixture'})))
    with legacy_tables(snapshot) as tx, tx:
        tx.execute('CREATE TABLE remote_pool_health(host TEXT,engine TEXT,registry_identity TEXT,'
            'failure_count INTEGER,reason TEXT,parked INTEGER,updated_at TEXT,PRIMARY KEY(host,engine))')
        tx.executemany('INSERT INTO remote_pool_health VALUES(?,?,?,?,?,?,?)', [
            ('auth-host', 'codex', 'registry-one', 3, 'authentication failed', 1, '2020-01-01T00:00:00+00:00'),
            ('partial', 'codex', 'registry-one', 2, 'partial failure', 0, '2099-01-01T00:00:00+00:00')])
    with closing(Graph.open_readonly(snapshot)) as legacy:
        captured = [dict(row) for row in legacy.operational().execute('SELECT * FROM remote_pool_health ORDER BY host,engine')]
    digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    def adopt(conn=admin, actor=scope):
        return import_remote_health(conn, snapshot, actor, anchor_project=project, blobs=blobs)
    rejected(StorageError, adopt)
    imported = import_graph(admin, snapshot, scope, node_projects={first.id: project, second.id: private},
        edge_projects={}, anchor_project=project, blobs=blobs)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog = IdentityAdmin(admin)
    catalog.membership(scope.workspace, project, reader, 'writer')
    rejected(StorageError, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog.membership(scope.workspace, project, reader, 'reader')
    with psycopg.connect(make_conninfo(dsn, user='aos_runtime'), autocommit=True) as runtime:
        rejected(StorageError, lambda: adopt(conn=runtime))
    before = recovery.verify(admin, scope.workspace, blobs)
    from agentos.storage.remote_health_import import append
    def interrupted(*args, **kwargs):
        append(*args, **kwargs)
        raise RuntimeError('fixture import interrupted')
    with patch('agentos.storage.remote_health_import.append', side_effect=interrupted):
        rejected(RuntimeError, adopt)
    assert recovery.verify(admin, scope.workspace, blobs) == before
    report = adopt()
    rejected(StorageError, adopt)
    assert report['graph_manifest_ref'] == imported['manifest_ref']
    assert report['rows'] == 2 and report['parked_rows_retained'] == 1
    assert [blobs.read_json(ref)['row'] for ref in report['source_archives']] == captured
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == digest
    database = Database(make_conninfo(dsn, user='aos_runtime'))
    try:
        graph = ProjectGraph(database, scope, project)
        remote_health.activate(graph, 'registry-one')
        assert remote_health.read(graph, 'auth-host', 'codex', 'registry-one')['stale']
        assert remote_health.read(graph, 'partial', 'codex', 'registry-one')['failure_count'] == 0
        other = ProjectGraph(database, scope, private)
        assert remote_health.read(other, 'auth-host', 'codex', 'registry-one') is None
        partial = ProjectGraph(database, Scope(scope.workspace, reader), project)
        assert remote_health.read(partial, 'auth-host', 'codex', 'registry-one')['parked']
        remote_health.activate(partial, 'registry-one')
        rejected(psycopg.errors.InsufficientPrivilege, lambda: remote_health.activate(partial, 'replacement'))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: remote_health.observe(partial,
            'auth-host', 'codex', 'registry-one', reason='', limit=3, success=True))
        exercise_service(graph, root)
        catalog.revoke(scope.workspace, reader)
        rejected(psycopg.errors.InsufficientPrivilege, lambda: remote_health.read(partial, 'restored', 'codex', 'registry-one'))
    finally:
        database.close()
    assert recovery.verify(admin, scope.workspace, blobs)['healthy']
    path = blobs.path(report['source_archives'][0]['sha256'])
    original = path.read_bytes()
    path.unlink()
    rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
    path.write_bytes(b'corrupt fixture archive')
    rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
    path.write_bytes(original)
    return blobs


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-remote-health-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        identity = scoped_identity(admin, 'remote health')
        blobs = exercise(dsn, admin, root, identity)
        references = [{'sha256': path.name, 'bytes': path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, identity[0].workspace, root, blobs, references) as (restored, _):
            database = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
            try:
                graph = ProjectGraph(database, identity[0], identity[2])
                rebuilt = service(graph, root)
                assert rebuilt._remote_pool_is_parked('restored', 'codex', 'registry-one')
                assert not rebuilt._remote_pool_is_parked('auth-host', 'codex', 'registry-one')
                assert recovery.verify(restored, identity[0].workspace, blobs)['healthy']
            finally:
                database.close()
        return {'healthy': True, 'exact_import_timestamps_retained': True, 'imported_partial_streaks_expired': True,
            'parked_auth_failures_retained': True, 'registry_change_invalidates_without_resurrection': True,
            'native_service_concurrent_failures_park_once': True, 'success_cannot_clear_park': True,
            'reader_and_project_isolation': True, 'atomic_rollback': True, 'missing_and_corrupt_archives_refused': True,
            'cold_restore_verified': True, 'external_calls': False}


if __name__ == '__main__':
    proof_cli(prove, __doc__)
