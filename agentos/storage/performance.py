"""Pool-owned asynchronous diagnostics, scheduled by existing resident loops."""

import os
import threading
import time

from .database import StorageError, require_project
from .performance_history import publish, report
from .performance_sources import SOURCES, delta, free_disk, pool
from .project_graph import ProjectGraph

INTERVAL = 60


class Collector:
    def __init__(self, graph, role):
        self.database, self.scope, self.project = graph.database, graph.scope, graph.project
        self.root, self.role = graph.state_root, role
        self.lock = threading.Lock()
        self.stopped = False
        self.thread, self.connection = None, None
        self.next_at = 0
        self.previous = {}

    def schedule(self):
        # Called on existing background ticks: never collect, read history, or
        # wait for another sample on the supervisor/heartbeat thread.
        if not self.lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            if self.stopped or now < self.next_at or self.thread is not None and self.thread.is_alive():
                return
            self.next_at = now + INTERVAL
            self.thread = threading.Thread(target=self._publish, name='database-performance', daemon=True)
            try:
                self.thread.start()
            except (RuntimeError, OSError):
                self.thread = None
        finally:
            self.lock.release()

    def close(self):
        with self.lock:
            self.stopped = True
            thread = self.thread
            if self.connection is not None:
                try:
                    self.connection.cancel_safe(timeout=1)
                except Exception:
                    pass
        if thread is not None:
            thread.join()

    def _observe(self, reader):
        with self.database.transaction(self.scope, snapshot=True,
                pool_timeout=0.05, statement_timeout_ms=250) as conn:
            with self.lock:
                if self.stopped:
                    raise StorageError('metrics.stopped')
                self.connection = conn
            try:
                require_project(conn, self.scope, self.project)
                # require_access takes the established principal/membership
                # share locks. Turn read-only on AFTER those unchanged checks.
                conn.execute('SET TRANSACTION READ ONLY')
                return reader(conn, self.scope.workspace)
            finally:
                # close() holds this lock through cancellation. A pooled
                # connection cannot be returned/reused before it finishes.
                with self.lock:
                    self.connection = None

    def _group(self, reader, source, scope, kind):
        observed = time.time()
        try:
            result = self._observe(reader)
        except Exception as exc:
            state = getattr(exc, 'sqlstate', None)
            reason = ('permission_denied' if state == '42501' else
                      'timeout' if state in ('55P03', '57014') else 'observation_unavailable')
            result = dict(available=False, reason=reason, reset=None, values=None)
        return dict(source=source, scope=scope, observed_at=observed,
                    sample_interval_seconds=INTERVAL, kind=kind, **result)

    def collect(self):
        database = self.database
        build = os.environ.get('AGENTOS_BUILD_COMMIT', '')
        sample = dict(process=database.cache_identity, role=self.role, database=database.target_identity,
            workspace=str(self.scope.workspace), principal=str(self.scope.principal), observed_at=time.time(),
            pid=os.getpid(), build_commit=build if len(build) == 40 and all(c in '0123456789abcdef' for c in build) else None)
        metadata = dict(available=True, observed_at=sample['observed_at'], sample_interval_seconds=INTERVAL,
                        reset=database.cache_identity, scope='process_pool_all_callers', kind='cumulative')
        with database.query_metrics.suspended():
            sample['queries'] = dict(metadata, source='Psycopg cursor execute/fetch', values=database.query_metrics.snapshot())
            if self.role == 'serve':
                shared = {name: self._group(*source) for name, source in SOURCES.items()}
                shared['storage']['local_state_filesystem'] = free_disk(self.root)
                for name, fields, signed in (
                    ('rows_bytes', ('tup_returned', 'tup_fetched', 'tup_inserted', 'tup_updated',
                                    'tup_deleted', 'logical_block_read_bytes', 'logical_block_hit_bytes', 'deadlocks'), ()),
                    ('storage', ('database_bytes', 'generated_wal_bytes'), ('database_bytes',)),
                ):
                    shared[name]['delta'] = delta(shared[name], self.previous.get(name), fields, signed=signed)
                self.previous = shared
                sample['shared'] = shared
            sample['pool'] = dict(metadata, kind='gauges_and_cumulative', source='Psycopg pool.get_stats',
                                  values=pool(database))
        return sample

    def _publish(self):
        try:
            sample = self.collect()
            if not self.stopped:
                publish(self.root, sample)
        except Exception:
            # Optional diagnostics must never affect application health or emit
            # driver exceptions containing SQL/credentials. Old data ages stale.
            return


def schedule(graph, role):
    if not isinstance(graph, ProjectGraph) or role not in ('serve', 'worker'):
        return
    database = graph.database
    with database._performance_lock:
        if database._performance_closed:
            return
        if database.performance is None:
            database.performance = Collector(graph, role)
        collector = database.performance
    collector.schedule()


def operator_report(graph):
    """Private CLI composition only; shared HTTP projections never call this."""
    from .runtime import read_config, selected_config

    selected = selected_config(graph.state_root)
    if selected is None:
        return dict(available=False, reason='local_operator_configuration_unavailable')
    config = read_config(selected)
    if (graph.scope.workspace, graph.scope.principal, graph.project) != (
            config['workspace'], config['principal'], config['project']):
        raise StorageError('metrics.local_operator_required')
    # No cached snapshot is consulted until current authority has been checked.
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
    return report(graph.state_root, database=graph.database.target_identity,
                  workspace=graph.scope.workspace, principal=graph.scope.principal)
