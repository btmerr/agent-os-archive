"""Small disposable PostgreSQL proof of local database performance diagnostics."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.performance import Collector, operator_report
from agentos.storage.performance_history import publish, read
from agentos.storage.performance_sources import locks, storage
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.projections import VERSION
from agentos.storage.workflow import WorkflowStore
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli, ready_within_latency
from tests.support import wait_until

SECRET = 'metrics-secret-parameter-never-retained-731f'


def queries(database, scope):
    import psycopg
    from psycopg.rows import tuple_row

    metrics = database.query_metrics
    before = metrics.snapshot()['totals']
    with database.transaction(scope) as conn:
        label = metrics.label('SELECT %s::text AS value,pg_sleep(%s)')
        untouched = {key: dict(value) for key, value in metrics.rows.items() if key != label}
        row = conn.execute('SELECT %s::text AS value,pg_sleep(%s)', (SECRET, .02)).fetchone()
        assert row['value'] == SECRET
        assert untouched == {key: value for key, value in metrics.rows.items() if key != label}
        with conn.cursor(name='private-name-' + SECRET, row_factory=tuple_row) as cursor:
            cursor.itersize = 2
            cursor.execute('SELECT generate_series(1,5) AS value')
            assert list(cursor) == [(n,) for n in range(1, 6)]
        with conn.cursor(name='pages', binary=True) as cursor:
            cursor.execute('SELECT generate_series(1,5) AS value')
            assert len(cursor.fetchmany(2)) == 2 and len(cursor.fetchall()) == 3
        conn.execute('CREATE TEMP TABLE measured_rows(value integer) ON COMMIT DROP')
        with conn.cursor() as cursor:
            cursor.executemany('INSERT INTO measured_rows VALUES(%s)', [(1,), (2,), (3,)])
        with conn.cursor() as cursor:
            cursor.execute('SELECT * FROM measured_rows ORDER BY value')
            assert cursor.fetchone()['value'] == 1
            assert len(cursor.fetchmany()) == 1 and len(cursor.fetchall()) == 1
    def failed():
        with database.transaction(scope) as conn:
            conn.execute('SELECT %s::int', (SECRET,))
    rejected(psycopg.errors.InvalidTextRepresentation, failed)
    def failed_fetch():
        with database.transaction(scope) as conn, conn.cursor(name='late-failure') as cursor:
            cursor.execute('SELECT 1/(i-2) AS n FROM generate_series(1,3) i')
            cursor.fetchall()
    rejected(psycopg.errors.DivisionByZero, failed_fetch)
    result = metrics.snapshot()
    assert result['totals']['failures'] == before['failures'] + 1
    assert result['totals']['fetch_failures'] == before['fetch_failures'] + 1
    assert result['totals']['affected_rows'] == before['affected_rows'] + 3
    assert result['totals']['max_execute_ms'] >= 15
    assert result['totals']['fetched_rows'] >= before['fetched_rows'] + 14
    assert SECRET not in json.dumps(result)
    # The failed body rolled back and pool checkout does not retain identity.
    with database.pool.connection() as conn:
        assert not conn.execute("SELECT current_setting('agentos.principal_id',true) AS value").fetchone()['value']
    with database.transaction(scope):
        def nested():
            with database.transaction(Scope(scope.workspace, uuid4())):
                pass
        rejected(StorageError, nested)
    return 'named_cursors_fetch_rows_failures_and_pool_scope_preserved'


def waiting(database, graph, admin):
    from psycopg_pool import PoolTimeout
    from psycopg.errors import LockNotAvailable, QueryCanceled

    held = [database.pool.getconn() for _ in range(2)]
    try:
        def exhaust():
            with database.pool.connection(timeout=.15):
                pass
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(exhaust)
            assert wait_until(lambda: database.pool.get_stats().get('requests_waiting', 0) > 0, timeout=2)
            rejected(PoolTimeout, future.result)
        assert database.query_metrics.pool_timeouts > 0
        assert database.pool.get_stats()['requests_wait_ms'] > 0
        unavailable = Collector(graph, 'serve')._group(locks, 'locks', 'database', 'gauge')
        assert not unavailable['available'] and unavailable['values'] is None
    finally:
        for conn in held:
            database.pool.putconn(conn)
    admin.execute('SELECT pg_advisory_lock(975312)')
    def block():
        try:
            with database.transaction(graph.scope, statement_timeout_ms=1000) as conn:
                conn.execute('SELECT pg_advisory_xact_lock(975312)')
        except (LockNotAvailable, QueryCanceled):
            return 'timeout'
        return 'acquired'
    try:
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(block)
            collector = Collector(graph, 'serve')
            observed = []
            def blocked():
                value = collector._observe(locks)
                if value['values']['observed_blocked_sessions']:
                    observed.append(value)
                    return True
                return False
            assert wait_until(blocked, timeout=2)
            row = observed[0]['values']['sessions'][0]
            assert row['wait_seconds'] is not None and 0 <= row['wait_seconds'] < 2
            assert future.result(timeout=3) == 'timeout'
        totals = database.query_metrics.snapshot()['totals']
        assert totals['lock_unavailable'] + totals['query_canceled'] > 0
    finally:
        admin.execute('SELECT pg_advisory_unlock(975312)')
    return 'pool_wait_timeout_and_sampled_real_lock_wait'


def durable_gauges(database, graph, admin):
    scope, project = graph.scope, graph.project
    collector = Collector(graph, 'serve')
    initial = collector.collect()
    assert initial['shared']['lag']['values']['position_lag'] is None
    WorkflowStore(database).create(scope, project, mission_id='metrics-fixture', goal='fixture', key='metrics-create')
    source = admin.execute("SELECT source_position FROM agentos.missions WHERE id='metrics-fixture'").fetchone()[0]
    admin.execute("UPDATE agentos.journal SET recorded_at=clock_timestamp()-interval '1 hour' "
                  "WHERE workspace_id=%s AND position=%s", (scope.workspace, source))
    for ordinal, state in enumerate(('pending', 'claimed', 'claimed', 'ambiguous')):
        admin.execute("INSERT INTO agentos.effects(workspace_id,id,project_id,mission_id,source_position,ordinal,effect,state,lease_until) "
            "VALUES(%s,%s,%s,'metrics-fixture',%s,%s,'fixture',%s,clock_timestamp()+%s*interval '1 hour')",
            (scope.workspace, uuid4(), project, source, ordinal, state, -1 if ordinal == 1 else 1))
    head = admin.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s', (scope.workspace,)).fetchone()[0]
    admin.execute("INSERT INTO agentos.projection_generations(workspace_id,id,version,position,state) VALUES(%s,%s,%s,%s,'active')",
                  (scope.workspace, uuid4(), VERSION, head - 2))
    snapshot = collector.collect()
    shared = snapshot['shared']
    assert all(group['available'] for group in shared.values()), shared
    assert shared['lag']['values']['position_lag'] == 2
    states = shared['pending_effects']['values']['states']
    assert states['pending']['count'] == 1 and states['claimed']['count'] == 2 and states['ambiguous']['count'] == 1
    assert states['claimed']['expired_claims'] == 1
    assert all(3590 < row['oldest_intent_seconds'] < 3620 for row in states.values())
    counters = shared['rows_bytes']['values']
    assert counters['logical_block_read_bytes'] == counters['blks_read'] * counters['block_size']
    assert not shared['storage']['retained_wal']['available']
    admin.execute("CREATE TABLE public.metrics_growth AS SELECT repeat('x',1024) AS value FROM generate_series(1,100)")
    admin.execute('SELECT pg_stat_force_next_flush()')
    later = []
    def grew():
        current = collector.collect()
        later.append(current)
        return current['shared']['storage']['values']['generated_wal_bytes'] > shared['storage']['values']['generated_wal_bytes']
    assert wait_until(grew, timeout=4)
    assert later[-1]['shared']['storage']['values']['database_bytes'] > shared['storage']['values']['database_bytes']
    assert later[-1]['shared']['storage']['delta']['available']
    admin.execute('SELECT pg_stat_reset()')
    assert not collector.collect()['shared']['rows_bytes']['delta']['available']
    admin.execute('REVOKE SELECT ON pg_stat_wal FROM PUBLIC')
    denied = collector.collect()['shared']['storage']
    assert not denied['available'] and denied['reason'] == 'permission_denied' and denied['values'] is None
    admin.execute('GRANT SELECT ON pg_stat_wal TO PUBLIC')
    from psycopg.errors import ReadOnlySqlTransaction
    rejected(ReadOnlySqlTransaction, lambda: collector._observe(
        lambda conn, workspace: conn.execute('CREATE TABLE public.forbidden(value int)')))
    return collector


def authority(database, graph, reader, admin, collector):
    import psycopg
    from agentos import server
    from agentos.storage import performance_history

    # Populate local operator cache, then prove shared request paths never read
    # it or invoke collection, even for the local-config principal.
    before = database.query_metrics.snapshot()
    snapshot = collector.collect()
    assert database.query_metrics.snapshot() == before
    publish(graph.state_root, snapshot)
    service = SimpleNamespace(graph=graph, state_root=graph.state_root, engines={}, transports={})
    with patch.object(performance_history, 'read', side_effect=AssertionError('request history scan')), \
            patch.object(Collector, 'collect', side_effect=AssertionError('request collection')):
        doctor = server.agent_doctor_projection(service)
        ready = ready_within_latency(lambda: server.readiness_projection(service, build={'exact': True},
            policy={'status': 'ready'}, canaries={'status': 'not_configured',
                'healthy_execution_engines': 0, 'engines': []}))
        assert 'database_performance' not in doctor
        assert 'database_performance' not in ready
        assert ready['status'] == 'ready', ready
    assert operator_report(graph)['shared']['storage']['available']
    restricted = ProjectGraph(database, Scope(graph.scope.workspace, reader), graph.project)
    restricted.state_root = graph.state_root
    rejected(StorageError, lambda: operator_report(restricted))
    assert SECRET not in json.dumps(read(graph.state_root))
    IdentityAdmin(admin).revoke(graph.scope.workspace, graph.scope.principal)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: operator_report(graph))


def shutdown(database, graph, admin):
    collector = Collector(graph, 'serve')
    database.performance = collector
    def slow(conn, workspace):
        return conn.execute('SELECT pg_sleep(4)').fetchone()
    collector.thread = threading.Thread(target=lambda: collector._group(slow, 'fixture', 'fixture', 'gauge'))
    collector.thread.start()
    assert wait_until(lambda: collector.connection is not None, timeout=2)
    closed = []
    close_pool = database.pool.close
    def close():
        assert not collector.thread.is_alive()
        closed.append(True)
        close_pool()
    with patch.object(database.pool, 'close', side_effect=close):
        database.close()
    assert closed and not collector.thread.is_alive()


def overhead(database, scope):
    from psycopg import Cursor
    from agentos.storage.metrics_cursor import ClientCursor
    timings = {'plain_ms': [], 'measured_ms': []}
    with database.pool.connection() as conn:
        for factory, key in ((Cursor, 'plain_ms'), (ClientCursor, 'measured_ms')) * 3:
            conn.cursor_factory = factory
            started = time.perf_counter()
            for _ in range(100):
                conn.execute('SELECT %s::int AS n', (1,)).fetchone()
            timings[key].append((time.perf_counter() - started) * 1000)
        conn.cursor_factory = ClientCursor
    return dict(queries_per_batch=100, batches=timings, tight_timing_gate=False)


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-performance-proof-') as temporary, native_fixture(binaries) as (dsn, admin):
        root = Path(temporary)
        scope, reader, project, _ = scoped_identity(admin, 'performance fixture')
        database = Database(make_conninfo(dsn, user='aos_runtime'), max_connections=2)
        graph = ProjectGraph(database, scope, project)
        graph.state_root = root
        config = dict(version=1, workspace=str(scope.workspace), principal=str(scope.principal),
            project=str(project), host=str(IdentityAdmin(admin).host(scope.workspace, 'fixture')),
            dsn_file=str(root / 'unused.dsn'), blobs_dir=str(root / 'blobs'))
        path = root / 'postgres.json'
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        try:
            checks = [queries(database, scope), waiting(database, graph, admin)]
            collector = durable_gauges(database, graph, admin)
            timing = overhead(database, scope)
            authority(database, graph, reader, admin, collector)
            # Revocation remains rejected; cancellation proof uses a fresh
            # disposable identity instead of weakening the revoked principal.
            replacement, _, replacement_project, _ = scoped_identity(admin, 'shutdown fixture')
            graph.scope, graph.project = replacement, replacement_project
            shutdown(database, graph, admin)
        finally:
            database.close()
    return dict(schema='agentos.database-performance-proof.v1', checks=checks,
        seven_groups=True, permission_reset_and_missing_checkpoint=True, readonly_and_cancellable=True,
        operator_only_and_revocation=True, request_path_no_collection=True, no_secrets=True,
        shutdown_before_pool_close=True, overhead=timing, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
