"""Resident ownership of already-admitted work; no new execution authority.

Native Jobs retain principal/project/Goal fences. The existing operator spool
remains host-local and owns its exact human-submitted commit set. Neither path
accepts arbitrary commands or treats a finished attempt as a finished outcome.
"""

import os
import logging
from pathlib import Path
import signal
import subprocess
import sys
import json
import platform
import tempfile
import threading
import time

LOG = logging.getLogger(__name__)


def _accepted_principals(service):
    """Only an existing project owner may supervise other accepted principals."""
    from .storage.database import require_project
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s '
            'AND principal_id=%s', (graph.scope.workspace, graph.project, graph.scope.principal)).fetchone()
        if member is None or member['role'] != 'owner':
            return []
        # The stream name is built inside active_jobs. Row security keeps a
        # join condition with a function that is not leakproof ('job:'||id)
        # out of the index, so the journal read became a walk over the whole
        # project journal for each active job: ~46k buffers, 61 ms mean,
        # statement timeouts that aborted this tick 10-23 times an hour
        # (2026-11-13). job.accepted is version 0 of the job's stream.
        return [row['principal_id'] for row in conn.execute(
            "WITH active_jobs AS MATERIALIZED (SELECT j.workspace_id,j.project_id,'job:'||j.id AS stream "
            "FROM job_current j WHERE j.workspace_id=%s AND j.project_id=%s "
            "AND (j.status IN ('queued','running') OR (j.status='error' AND j.kind='land' AND EXISTS "
            "(SELECT 1 FROM job_attempts a WHERE a.workspace_id=j.workspace_id AND a.job_id=j.id "
            "AND a.attempt=j.current_attempt AND a.error_code='worker_outcome_unknown')))) "
            "SELECT DISTINCT e.principal_id FROM active_jobs j JOIN journal e ON "
            "e.workspace_id=j.workspace_id AND e.stream=j.stream AND e.version=0 "
            "WHERE e.project_id=j.project_id AND e.kind='job.accepted' AND e.principal_id<>%s "
            "ORDER BY e.principal_id LIMIT 64", (graph.scope.workspace, graph.project,
            graph.scope.principal)).fetchall()]


class FollowThrough:
    def __init__(self, service):
        from .storage.project_graph import ProjectGraph
        from .storage.service_jobs import ServiceJobs
        self.root = Path(service.state_root)
        self.service = service
        self.jobs = ServiceJobs(service) if isinstance(service.graph, ProjectGraph) else None
        self.bindings = {}
        self.blocked_scopes = set()
        self.child = None
        self.output = None
        self.errors = {}

    def tick(self):
        """Launch due native work and supervise one host-local queue drainer."""
        if self.jobs is not None:
            try:
                self._native_tick()
                self.errors.pop('native', None)
            except Exception as error:
                self.errors['native'] = type(error).__name__
                LOG.exception('Native follow-through reconciliation failed; accepted Jobs remain durable')
        try:
            self._operator_tick()
            self.errors.pop('operator', None)
        except Exception as error:
            self.errors['operator'] = type(error).__name__
            LOG.exception('Operator follow-through supervision failed; retained requests remain pending')

    def _native_tick(self):
        from .storage.database import Scope
        from .storage.http_service import compose
        from .storage.service_launch import close_bound_service
        self.jobs.reconcile()
        from .planning_retry_transient import retry_transient_tick
        retry_transient_tick(self, jobs=self.jobs)
        principals = _accepted_principals(self.service)
        self.blocked_scopes.clear()
        for principal in list(self.bindings):
            bound, jobs = self.bindings[principal]
            with jobs._launch_lock:
                idle = not jobs._workers
            if principal not in principals and idle:
                jobs.close()
                close_bound_service(bound)
                bound.graph.close()
                del self.bindings[principal]
        for principal in principals:
            try:
                if principal not in self.bindings:
                    if len(self.bindings) >= 64:
                        self.blocked_scopes.add(principal)
                        continue
                    graph = self.service.graph
                    self.bindings[principal] = compose(self.service, Scope(graph.scope.workspace, principal), graph.project)
                bound, jobs = self.bindings[principal]
                bound.startup_canaries_ready = self.service.startup_canaries_ready
                jobs.reconcile()
            except Exception:
                self.blocked_scopes.add(principal)
                LOG.exception('Accepted principal scope unavailable; disjoint admitted work continues')

    def status(self):
        """Bounded worker health, without private repo paths or candidate content."""
        counts = {state: 0 for state in ('waiting', 'waiting_for_worker', 'running', 'complete', 'blocked', 'cancelled')}
        try:
            from tools.landing_queue import status
            for row in status(self.root / 'landing-queue'):
                counts[row['state']] += 1
            self.errors.pop('operator_status', None)
        except (OSError, ValueError, ImportError):
            self.errors['operator_status'] = 'unreadable_request'
        return {'operator': counts, 'operator_sample_limit': 100,
                'native_scheduler': self.jobs is not None, 'native_blocked_scopes': len(self.blocked_scopes),
                'errors': dict(self.errors)}

    def _operator_tick(self):
        queue = self.root / 'landing-queue'
        queue.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode='w', dir=queue, prefix='.supervisor-', delete=False) as output:
            json.dump({'host': platform.node(), 'observed_at': time.time(), 'pid': os.getpid()}, output)
            output.flush()
            os.fsync(output.fileno())
            marker = output.name
        os.replace(marker, queue / 'supervisor.json')
        if self.child is not None:
            if self.child.poll() is None:
                return
            self.child = None
            self.output.close()
            self.output = None
        if not any(any((queue / part).glob('*.json')) for part in ('requests', 'active')):
            return
        from tools.landing_queue import status
        if not any(row.get('execution_pending') and row['state'] in
                   {'waiting', 'waiting_for_worker', 'running', 'cancelled'} for row in status(queue)):
            return
        script = Path(__file__).resolve().parents[1] / 'tools/operator.py'
        log = queue / 'worker.log'
        self.output = log.open('ab')
        try:
            self.child = subprocess.Popen(
                [sys.executable, '-B', str(script), 'drain', '--once'],
                cwd=script.parents[1], stdin=subprocess.DEVNULL,
                stdout=self.output, stderr=subprocess.STDOUT, start_new_session=True,
                env={**os.environ, 'AGENTOS_STATE_ROOT': str(self.root)},
            )
        except BaseException:
            self.output.close()
            self.output = None
            raise

    def close(self):
        """Stop only this supervisor's child; retained claims reconcile later."""
        try:
            if self.child is not None and self.child.poll() is None:
                try:
                    os.killpg(self.child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    self.child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.child.wait(timeout=5)
        finally:
            if self.output is not None:
                self.output.close()
            if self.jobs is not None:
                self.jobs.close()
            from .storage.service_launch import close_bound_service
            for bound, jobs in self.bindings.values():
                jobs.close()
                close_bound_service(bound)
                bound.graph.close()
            marker = self.root / 'landing-queue/supervisor.json'
            try:
                if json.loads(marker.read_text()).get('pid') == os.getpid():
                    marker.unlink()
            except (OSError, ValueError):
                pass


def _query_canceled(error):
    """Statement timeouts, matched by class name so this module never imports psycopg."""
    return any(cls.__name__ == 'QueryCanceled' for cls in type(error).__mro__)


class _StartupReconcile:
    """Background retry of a deferred startup reconcile, bound to one Jobs instance."""

    def __init__(self, jobs, interval):
        self.jobs = jobs
        self.interval = interval
        self.stopped = threading.Event()
        self.thread = None

    def start(self):
        original_close = self.jobs.close

        def close(*args, **kwargs):
            self.stop()
            return original_close(*args, **kwargs)

        # Instance-only override: the Jobs class stays untouched.
        self.jobs.close = close
        self.thread = threading.Thread(target=self._run, name='agentos-startup-reconcile', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.wait(self.interval):
            try:
                self.jobs.reconcile()
            except Exception as error:
                if not _query_canceled(error):
                    LOG.exception('serve.startup_reconcile_failed: retry ended; accepted Jobs remain durable')
                    return
                LOG.warning('serve.startup_reconcile_deferred: retry hit %s; retrying in %ss',
                            type(error).__name__, self.interval)
                continue
            LOG.info('serve.startup_reconcile_recovered: deferred startup reconcile succeeded')
            return

    def stop(self):
        """Signal and wake the retry, then join it; safe when no retry started."""
        self.stopped.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()


def reconcile_at_startup(jobs, *, interval=30):
    """Reconcile Jobs, deferring a statement timeout to a background retry.

    Only QueryCanceled defers; every other error propagates so startup still
    fails closed. On deferral, closing ``jobs`` stops the retry first.
    """
    handle = _StartupReconcile(jobs, interval)
    try:
        jobs.reconcile()
    except Exception as error:
        if not _query_canceled(error):
            raise
        LOG.warning('serve.startup_reconcile_deferred: startup reconcile hit %s; serving and retrying every %ss',
                    type(error).__name__, interval)
        handle.start()
    return handle


def start(service):
    """Only real worker services own jobs; lightweight worker embeddings do not."""
    from .service import MissionService
    if not isinstance(service, MissionService):
        return None
    owner = FollowThrough(service)
    try:
        owner.tick()
    except BaseException:
        owner.close()
        raise
    return owner
