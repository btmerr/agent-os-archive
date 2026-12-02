"""Resident startup survives real workspace journal contention on disposable PG.

Both project services, access checks, epochs and startup methods are native.
The steady-state Driver is held inert; the services have no provider engines.
Only the lock timeout is shortened to expose actual PostgreSQL contention.
"""

from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from unittest.mock import Mock, patch

from agentos import worker
from agentos.service import MissionService
from agentos.storage import database as native_database
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase
from tests.support import load_scaled, wait_until


PHASES = {
    'canaries': 'run_startup_canaries', 'reconcile': 'reconcile',
    'dispatch': 'dispatch_queued', 'recover_failures': 'recover_restart_failures',
    'pipelines': 'observe_orphaned_pipelines', 'retire_recovery': 'retire_stale_recovery_decisions',
}


class WorkerStartupNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='native-worker-startup-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        blobs = BlobStore(root / 'blobs')
        host = self.identities.host(self.scope.workspace, 'disposable startup host')
        self.services = []
        for project in (self.project, self.private):
            graph = ProjectGraph(self.database, self.scope, project, blobs=blobs)
            service = MissionService(graph, state_root=root / str(project), engines={}, oracle_transports={},
                persistence=PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs))
            self.addCleanup(service.notifier.close)
            self.services.append(service)
        self.service, self.other_project = self.services

    @contextmanager
    def running(self, *, blocked=None, parent_watch=False, fail=None, canaries=None):
        calls, errors, lock_errors, contention = Counter(), [], [], []
        held, release, stop, parent_lost, driver_started = (Event() for _ in range(5))
        markers = []

        def hold_other_project():
            try:
                with self.other_project.graph.transaction():
                    held.set()
                    if not release.wait(load_scaled(300)):
                        raise AssertionError('Fixture did not release its journal lock')
            except BaseException as error:
                lock_errors.append(error)
        holder = Thread(target=hold_other_project, name='fixture-other-project-writer')

        def hold():
            holder.start()
            wait_until(lambda: held.is_set() or lock_errors,
                       describe='Second project did not acquire the shared journal lock')
            if lock_errors:
                raise lock_errors[0]

        def observed_call(name, call):
            try:
                return call()
            except Exception as error:
                if native_database.commit_order_busy(error):
                    contention.append((name, error))
                raise

        def observe_phase(name, real):
            def run(*args, **kwargs):
                calls[name] += 1
                if name == blocked and calls[name] == 1:
                    hold()
                if fail is not None and name == 'reconcile':
                    fail()
                result = observed_call(name, lambda: real(*args, **kwargs))
                marker = self.service.graph.put_node('Event', {'kind':'fixture.startup_phase', 'phase':name},
                                                     {'creator':'fixture'})
                markers.append((name, marker.id))
                if name == 'canaries' and blocked == 'canary_sync':
                    from agentos.engine_health import record_canary_event
                    record_canary_event(self.service.graph, {'engine':'codex', 'passed':True,
                        'observed_at':time.time(), 'latency_ms':0})
                    hold()
                return result
            return run

        budgets = native_database.budget_timeouts
        def short_lock_timeout(*args, **kwargs):
            budget, statement, lock = budgets(*args, **kwargs)
            return budget, statement, min(lock, 100)

        def target():
            try:
                worker._run_worker(self.service, heartbeat_interval=0.03, stop_event=stop,
                    parent_watch=parent_watch, parent_poll_seconds=0.01,
                    canaries=(lambda service: observed_call('canaries', lambda: canaries(service))) if canaries else None)
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=target, name='fixture-native-worker')
        driver = Mock()
        driver.start.side_effect = driver_started.set
        with ExitStack() as patches:
            patches.enter_context(patch.object(native_database, 'budget_timeouts', side_effect=short_lock_timeout))
            patches.enter_context(patch('agentos.server.Driver', return_value=driver))
            patches.enter_context(patch.object(worker, '_parent_lost', side_effect=lambda _pid: parent_lost.is_set()))
            for phase, method in PHASES.items():
                patches.enter_context(patch.object(self.service, method,
                    side_effect=observe_phase(phase, getattr(self.service, method))))
            thread.start()
            try:
                yield dict(thread=thread, calls=calls, errors=errors, held=held, release=release,
                           stop=stop, parent_lost=parent_lost, driver_started=driver_started,
                           markers=markers, contention=contention)
            finally:
                stop.set()
                release.set()
                thread.join(timeout=load_scaled(10))
                if holder.ident is not None:
                    holder.join(timeout=load_scaled(10))
                self.assertFalse(thread.is_alive(), worker.read_heartbeat(self.service.state_root))
                self.assertFalse(holder.is_alive())
                self.assertFalse(lock_errors, lock_errors)

    def wait_for_contention(self, run, phase, *, canaries_ready=True):
        def waiting():
            heartbeat = worker.read_heartbeat(self.service.state_root) or {}
            startup = heartbeat.get('startup') or {}
            return run['errors'] or (run['contention'] and startup.get('phase') == phase
                and startup.get('status') == 'waiting_for_database')
        wait_until(waiting, describe='Native startup never reported the real journal-lock refusal',
                   evidence=lambda: {'heartbeat':worker.read_heartbeat(self.service.state_root), 'errors':run['errors']})
        self.assertFalse(run['errors'], run['errors'])
        from psycopg.errors import LockNotAvailable
        self.assertTrue(run['contention'])
        self.assertTrue(all(isinstance(error, LockNotAvailable) and native_database.commit_order_busy(error)
                            for _, error in run['contention']))
        self.assertTrue(run['thread'].is_alive())
        self.assertFalse(run['driver_started'].is_set())
        heartbeat = worker.read_heartbeat(self.service.state_root)
        self.assertEqual(heartbeat['worker_started_at'], self.service.worker_started_at)
        self.assertEqual(heartbeat['canaries_ready'], canaries_ready)
        self.assertFalse(heartbeat['startup_complete'])
        self.assertFalse(worker.heartbeat_ready(heartbeat))
        return heartbeat

    def test_other_project_journal_contention_retries_only_the_unfinished_phase(self):
        for phase in ('reconcile', 'recover_failures'):
            with self.subTest(phase=phase), self.running(blocked=phase) as run:
                heartbeat = self.wait_for_contention(run, phase)
                self.assertIn('canaries', heartbeat['startup']['completed_phases'])
                wait_until(lambda: (worker.read_heartbeat(self.service.state_root) or {}).get('at', 0) > heartbeat['at'],
                           describe='The waiting worker stopped publishing liveness')
                wait_until(lambda: run['calls'][phase] >= 2 or run['errors'],
                           describe='The refused phase was not retried')
                self.assertEqual(run['calls']['canaries'], 1)
                if phase == 'recover_failures':
                    self.assertEqual(run['calls']['reconcile'], 1)
                    self.assertEqual(run['calls']['dispatch'], 1)
                run['release'].set()
                wait_until(lambda: run['errors'] or (run['driver_started'].is_set()
                    and (worker.read_heartbeat(self.service.state_root) or {}).get('startup_complete')),
                           describe='Native startup did not finish after the journal lock was released')
                self.assertFalse(run['errors'], run['errors'])
                self.assertTrue(run['driver_started'].is_set())
                self.assertTrue(worker.read_heartbeat(self.service.state_root)['startup_complete'])
                wait_until(lambda: len(run['markers']) == len(PHASES), describe='A native startup phase never completed')
                self.assertEqual(Counter(name for name, _ in run['markers']), Counter(PHASES.keys()))
                for name, identity in run['markers']:
                    self.assertEqual(self.service.graph.require(identity).payload['phase'], name)

    def test_stop_and_parent_loss_abort_pending_startup_without_later_effects(self):
        for parent in (False, True):
            with self.subTest(parent_loss=parent), self.running(blocked='reconcile', parent_watch=parent) as run:
                self.wait_for_contention(run, 'reconcile')
                (run['parent_lost'] if parent else run['stop']).set()
                wait_until(lambda: not run['thread'].is_alive(), describe='Stopped startup kept retrying')
                self.assertFalse(run['errors'], run['errors'])
                self.assertFalse(run['driver_started'].is_set())
                self.assertEqual([name for name, _ in run['markers']], ['canaries'])
                self.assertFalse(worker.read_heartbeat(self.service.state_root)['startup_complete'])

    def test_shared_canary_publication_retries_without_repeating_the_provider_cycle(self):
        from agentos.engine_health import cached_canary_table
        from agentos.storage.worker_projects import HostCanaries
        shared = HostCanaries(self.service, self.services)
        with self.running(blocked='canary_sync', canaries=shared.startup) as run:
            self.wait_for_contention(run, 'canaries', canaries_ready=False)
            wait_until(lambda: (worker.read_heartbeat(self.service.state_root) or {}).get('startup', {}).get('attempt', 0) >= 2,
                       describe='Completed canary observations were not retried for publication')
            self.assertEqual(run['calls']['canaries'], 1)
            source = cached_canary_table(self.service.graph)['codex']['event_id']
            self.assertNotIn('codex', cached_canary_table(self.other_project.graph))
            run['release'].set()
            wait_until(lambda: run['errors'] or (run['driver_started'].is_set()
                and (worker.read_heartbeat(self.service.state_root) or {}).get('startup_complete')),
                describe='Shared canaries were not published after contention ended')
            self.assertFalse(run['errors'], run['errors'])
            self.assertEqual(run['calls']['canaries'], 1)
            recorded = self.other_project.graph.events_matching(kind='engine.canary', limit=10)
            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0].payload['shared_host_source_event'], source)

    def test_epoch_fence_is_fatal_not_a_contention_retry(self):
        fence_project(self.database, self.scope, self.project, reason='Disposable startup epoch proof')
        with self.running() as run:
            wait_until(lambda: not run['thread'].is_alive(), describe='Fenced worker did not terminate')
            self.assertEqual(len(run['errors']), 1, run['errors'])
            self.assertIsInstance(run['errors'][0], StorageError)
            self.assertEqual(str(run['errors'][0]), 'storage.startup_worker_fenced')
            self.assertEqual(run['calls']['reconcile'], 1)
            self.assertFalse(run['driver_started'].is_set())

    def test_revoked_membership_is_fatal_not_a_contention_retry(self):
        from psycopg.errors import InsufficientPrivilege
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'reader')
        with self.running() as run:
            wait_until(lambda: not run['thread'].is_alive(), describe='Unauthorized worker did not terminate')
            self.assertEqual(len(run['errors']), 1, run['errors'])
            self.assertIsInstance(run['errors'][0], InsufficientPrivilege)
            self.assertEqual(run['calls']['canaries'], 1)
            self.assertFalse(run['driver_started'].is_set())

    def test_launch_candidate_read_timeout_retries_without_repeating_canaries(self):
        from agentos.storage import launch_recovery
        original = launch_recovery.candidates
        first = [True]

        def timeout_once(store, conn, *args, **kwargs):
            if first[0]:
                first[0] = False
                conn.execute("SELECT set_config('statement_timeout','30ms',true)")
                conn.execute('SELECT pg_sleep(0.1)')
            return original(store, conn, *args, **kwargs)

        with patch.object(launch_recovery, 'candidates', side_effect=timeout_once):
            with self.running() as run:
                wait_until(lambda: run['errors'] or (run['driver_started'].is_set()
                    and (worker.read_heartbeat(self.service.state_root) or {}).get('startup_complete')),
                    describe='Launch reconciliation read did not recover')
                self.assertFalse(run['errors'], run['errors'])
                self.assertEqual(run['calls']['canaries'], 1)
                self.assertEqual(run['calls']['reconcile'], 2)

    def test_empty_job_expiry_does_not_wait_for_another_projects_writer(self):
        from agentos.storage.jobs import JobStore
        jobs = JobStore(self.database, self.service.graph.blobs)
        with self.running(blocked='reconcile') as run:
            self.wait_for_contention(run, 'reconcile')
            self.assertEqual(jobs.expire(self.scope, self.project), 0)

    def test_job_expiry_rechecks_lease_and_preserves_writer_authority(self):
        from psycopg.errors import InsufficientPrivilege
        from agentos.storage.database import Scope
        from agentos.storage.jobs import JobStore
        jobs = JobStore(self.database, self.service.graph.blobs)
        with self.assertRaises(InsufficientPrivilege):
            jobs.expire(Scope(self.scope.workspace, self.reader), self.project)
        jobs.accept(self.scope, self.project, job_id='expiry-race', kind='planning', request={})
        claim = jobs.claim(self.scope, self.project, 'expiry-race', expected_version=0)
        self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                           "WHERE workspace_id=%s AND id='expiry-race'", (self.scope.workspace,))
        original = native_database.writer_snapshot

        @contextmanager
        def lease_changed_after_read(*args):
            with original(*args) as conn:
                yield conn
            self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()+interval '1 minute' "
                               "WHERE workspace_id=%s AND id='expiry-race'", (self.scope.workspace,))

        with patch.object(native_database, 'writer_snapshot', lease_changed_after_read):
            self.assertEqual(jobs.expire(self.scope, self.project), 0)
        self.assertEqual(jobs.get(self.scope, self.project, 'expiry-race')['status'], 'running')
        self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                           "WHERE workspace_id=%s AND id='expiry-race'", (self.scope.workspace,))
        self.assertEqual(jobs.expire(self.scope, self.project), 1)
        self.assertEqual(jobs.get(self.scope, self.project, 'expiry-race')['status'], 'error')
        with self.assertRaises(StorageError):
            jobs.finish(self.scope, self.project, 'expiry-race', claim['token'], result={})

    def test_unmarked_statement_timeout_is_fatal_not_a_contention_retry(self):
        from psycopg.errors import QueryCanceled
        def cancelled_read():
            with self.database.read_snapshot(self.scope) as conn:
                conn.execute("SELECT set_config('statement_timeout','50ms',true)")
                conn.execute('SELECT pg_sleep(0.2)')
        with self.running(fail=cancelled_read) as run:
            wait_until(lambda: not run['thread'].is_alive(), describe='Unmarked statement timeout was retried')
            self.assertEqual(len(run['errors']), 1, run['errors'])
            self.assertIsInstance(run['errors'][0], QueryCanceled)
            self.assertFalse(native_database.commit_order_busy(run['errors'][0]))
            self.assertEqual(run['calls']['reconcile'], 1)
            self.assertFalse(run['driver_started'].is_set())

    def test_a_stopped_worker_hands_its_live_pipelines_to_the_next_worker(self):
        # 2026-10-15: a core release stopped the worker while FW8Y2H was in
        # review. The shutdown heartbeat dropped verifying_reviewing, so the
        # next worker could not correlate the interruption with its restart
        # and raised an owner card instead of resuming once.
        from agentos.storage.worker_projects import run_projects
        self.service.graph.runtime_config = {'worker_projects':[str(self.project), str(self.private)]}
        live = {self.project: ['m-reviewing'], self.private: ['m-verifying']}
        handed = {}

        def run_once(stop, on_start):
            def project_worker(bound, *, heartbeat, stop_event, incarnation, **_):
                on_start(bound.graph.project, incarnation)
                heartbeat(canaries_ready=True, startup_complete=True, verifying_reviewing=live[bound.graph.project])
                stop_event.wait(load_scaled(300))
            thread = Thread(target=run_projects, args=(self.service, project_worker),
                            kwargs={'stop_event': stop, 'parent_watch': False}, name='fixture-aggregate-worker')
            thread.start()
            return thread

        first_stop = Event()
        first = run_once(first_stop, lambda project, incarnation: None)
        try:
            wait_until(lambda: (worker.read_heartbeat(self.service.state_root) or {}).get('verifying_reviewing')
                       == ['m-reviewing', 'm-verifying'], describe='Projects never published their pipelines')
        finally:
            first_stop.set()
            first.join(timeout=load_scaled(10))
        self.assertFalse(first.is_alive())
        stopped = worker.read_heartbeat(self.service.state_root)
        self.assertFalse(worker.heartbeat_ready(stopped))
        self.assertEqual(stopped['verifying_reviewing'], ['m-reviewing', 'm-verifying'])

        second_stop = Event()
        second = run_once(second_stop, lambda project, incarnation: handed.setdefault(project, incarnation))
        try:
            wait_until(lambda: len(handed) == 2, describe='The next worker never started its projects')
        finally:
            second_stop.set()
            second.join(timeout=load_scaled(10))
        for _, previous in handed.values():
            self.assertEqual(previous['verifying_reviewing'], ['m-reviewing', 'm-verifying'])

    def test_all_selected_projects_must_complete_startup_before_readiness(self):
        from agentos.storage.worker_projects import run_projects
        legacy = worker.write_heartbeat(self.service.state_root, canaries_ready=True)
        self.assertFalse(worker.heartbeat_ready(legacy))
        self.service.graph.runtime_config = {'worker_projects':[str(self.project), str(self.private)]}
        stop, release = Event(), Event()
        published = {project:Event() for project in (self.project, self.private)}
        errors = []

        def publish_project(bound, *, heartbeat, stop_event, **_):
            project = bound.graph.project
            complete = project == self.project
            heartbeat(canaries_ready=True, startup_complete=complete,
                startup={'phase':'complete' if complete else 'reconcile',
                         'status':'complete' if complete else 'waiting_for_database'})
            published[project].set()
            if not complete:
                wait_until(lambda: release.is_set() or stop_event.is_set(),
                           describe='Fixture never released the pending project')
                if release.is_set():
                    heartbeat(canaries_ready=True, startup_complete=True,
                              startup={'phase':'complete', 'status':'complete'})
            stop_event.wait(load_scaled(300))

        def run():
            try:
                run_projects(self.service, publish_project, stop_event=stop,
                             heartbeat_interval=0.03, parent_watch=False)
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=run, name='fixture-aggregate-worker')
        thread.start()
        try:
            wait_until(lambda: errors or all(event.is_set() for event in published.values()),
                       describe='Both native projects did not publish startup state')
            self.assertFalse(errors, errors)
            pending = worker.read_heartbeat(self.service.state_root)
            self.assertTrue(pending['canaries_ready'])
            self.assertFalse(pending['startup_complete'])
            self.assertFalse(worker.heartbeat_ready(pending))
            self.assertEqual(pending['startup']['projects'][str(self.private)]['phase'], 'reconcile')
            release.set()
            wait_until(lambda: worker.heartbeat_ready(worker.read_heartbeat(self.service.state_root)),
                       describe='Completed native projects did not open readiness')
        finally:
            stop.set()
            release.set()
            thread.join(timeout=load_scaled(10))
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertFalse(worker.heartbeat_ready(worker.read_heartbeat(self.service.state_root)))
