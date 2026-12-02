"""Resident ownership proof with disposable spools and fake child processes."""

from pathlib import Path
import signal
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
import json
import platform
import time
from uuid import uuid4
from unittest import mock

from agentos.follow_through import FollowThrough, reconcile_at_startup, start
from agentos import worker
from agentos.storage.project_graph import ProjectGraph
from agentos.storage import http_service
from agentos.storage.service_jobs import ServiceJobs


class FollowThroughTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = SimpleNamespace(state_root=self.root, graph=object.__new__(ProjectGraph))
        self.registry = mock.Mock()
        self.patch = mock.patch('agentos.storage.service_jobs.ServiceJobs', return_value=self.registry)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.accepted = mock.patch('agentos.follow_through._accepted_principals', return_value=[])
        self.accepted.start()
        self.addCleanup(self.accepted.stop)
        self.owner = FollowThrough(self.service)

    def request(self):
        requests = self.root / 'landing-queue/requests'
        requests.mkdir(parents=True)
        (requests / '000001.json').write_text(json.dumps(self.request_body()))

    @staticmethod
    def request_body():
        return {'id': '000001', 'host': platform.node(), 'attempts': 0, 'due_at': 0,
                'candidate': '/disposable/retained', 'base': '0' * 40, 'origin': '/disposable/origin'}

    def test_native_jobs_are_reconciled_each_tick_even_after_registry_recreation(self):
        self.owner.tick()
        self.owner.close()
        recreated = FollowThrough(self.service)
        recreated.tick()
        recreated.close()
        self.assertEqual(self.registry.reconcile.call_count, 2)

    def test_temporary_native_failure_does_not_starve_operator_queue(self):
        self.request()
        self.registry.reconcile.side_effect = RuntimeError('disposable lock contention')
        child = mock.Mock()
        child.poll.return_value = None
        with mock.patch('agentos.follow_through.subprocess.Popen', return_value=child) as launch, \
                self.assertLogs('agentos.follow_through', 'ERROR'):
            self.owner.tick()
        launch.assert_called_once()
        child.poll.return_value = 0
        self.owner.close()

    def test_operator_tick_is_nonblocking_and_uses_fixed_host_local_command(self):
        self.request()
        child = mock.Mock()
        child.poll.return_value = None
        with mock.patch('agentos.follow_through.subprocess.Popen', return_value=child) as launch:
            self.owner.tick()
            self.owner.tick()
        launch.assert_called_once()
        args, kwargs = launch.call_args
        self.assertEqual(args[0][-2:], ['drain', '--once'])
        self.assertEqual(kwargs['env']['AGENTOS_STATE_ROOT'], str(self.root))
        self.assertTrue(kwargs['start_new_session'])
        child.poll.return_value = 0
        self.owner.close()
        self.assertTrue(self.owner.output.closed)

    def test_dead_drainer_is_restarted_from_retained_queue_on_next_tick(self):
        self.request()
        first, second = mock.Mock(), mock.Mock()
        first.poll.return_value = 1
        second.poll.return_value = None
        with mock.patch('agentos.follow_through.subprocess.Popen', side_effect=[first, second]) as launch:
            self.owner.tick()
            self.owner.tick()
        self.assertEqual(launch.call_count, 2)
        second.poll.return_value = 0
        self.owner.close()

    def test_close_terminates_only_owned_process_group_and_closes_registry(self):
        child = mock.Mock(pid=123456)
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired('fixture', 5), 0]
        self.owner.child = child
        with mock.patch('agentos.follow_through.os.killpg') as kill:
            self.owner.close()
        self.assertEqual(kill.call_args_list, [mock.call(123456, signal.SIGTERM), mock.call(123456, signal.SIGKILL)])
        self.registry.close.assert_called_once()

    def test_lightweight_worker_embedding_does_not_acquire_execution_authority(self):
        self.assertIsNone(start(SimpleNamespace(state_root=self.root)))

    def test_constructor_mock_does_not_replace_scoped_service_factory(self):
        # compose retains a real constructor even while this fixture patches
        # the module used by FollowThrough's own registry.
        self.assertIs(http_service.ServiceJobs, ServiceJobs)

    def test_follow_through_health_round_trips_real_worker_heartbeat(self):
        health = self.owner.status()
        worker.write_heartbeat(self.root, canaries_ready=True, follow_through=health)
        self.assertEqual(worker.read_heartbeat(self.root)['follow_through'], health)

    def test_supervisor_errors_leave_requests_pending_and_are_reported(self):
        self.request()
        with mock.patch('agentos.follow_through.subprocess.Popen', side_effect=OSError('fixture unavailable')), \
                self.assertLogs('agentos.follow_through', 'ERROR'):
            self.owner.tick()
        self.assertEqual(self.owner.status()['errors']['operator'], 'OSError')
        self.assertTrue((self.root / 'landing-queue/requests/000001.json').exists())
        self.owner.close()

    def test_counts_prefer_current_attempt_and_exclude_foreign_host(self):
        queue = self.root / 'landing-queue'
        for part in ('active', 'requests', 'results'):
            (queue / part).mkdir(parents=True, exist_ok=True)
        request = {**self.request_body(), 'attempts': 2}
        (queue / 'active/000001.json').write_text(json.dumps(request))
        (queue / 'results/000001.json').write_text(json.dumps({'status': 'waiting', 'reason': 'landing_lock_busy'}))
        (queue / 'requests/000002.json').write_text(json.dumps({'id': '000002', 'host': 'different-fixture-host'}))
        (queue / 'supervisor.json').write_text(json.dumps({'host': platform.node(), 'observed_at': time.time()}))
        counts = self.owner.status()['operator']
        self.assertEqual(counts['running'], 1)
        self.assertEqual(counts['waiting'], 0)
        self.assertEqual(counts['waiting_for_worker'], 0)
        self.owner.close()

    def test_legacy_unbound_requests_are_visible_but_never_launch_drainer(self):
        queue = self.root / 'landing-queue/requests'
        queue.mkdir(parents=True)
        (queue / '000001.json').write_text(json.dumps({'id': '000001', 'worktree': '/old/path'}))
        with mock.patch('agentos.follow_through.subprocess.Popen') as launch:
            self.owner.tick()
        launch.assert_not_called()
        self.assertEqual(self.owner.status()['operator']['blocked'], 1)
        self.owner.close()

    def test_unavailable_acceptance_scope_does_not_starve_other_admitted_work(self):
        self.service.graph.scope = SimpleNamespace(workspace=uuid4())
        self.service.graph.project = uuid4()
        self.service.startup_canaries_ready = True
        bound, jobs = mock.Mock(), mock.Mock()
        with mock.patch('agentos.follow_through._accepted_principals', return_value=[uuid4(), uuid4()]), \
                mock.patch('agentos.storage.http_service.compose', side_effect=[PermissionError('revoked'), (bound, jobs)]), \
                mock.patch('agentos.storage.service_launch.close_bound_service'), \
                self.assertLogs('agentos.follow_through', 'ERROR'):
            self.owner.tick()
            jobs.reconcile.assert_called_once()
            self.assertEqual(self.owner.status()['native_blocked_scopes'], 1)
            self.owner.close()

    def test_worker_owns_continuation_lifecycle_through_shutdown(self):
        stop = threading.Event()
        service = mock.Mock(state_root=self.root, startup_canaries_ready=True)
        service.list_missions.return_value = []
        continuation = mock.Mock()
        continuation.tick.side_effect = stop.set
        with mock.patch('agentos.follow_through.start', return_value=continuation) as create, \
                mock.patch('agentos.server.Driver'), \
                mock.patch('agentos.worker._cohort_watchdog'), \
                mock.patch('agentos.worker._pipeline_watchdog'), \
                mock.patch('agentos.storage.worker_projects.pipeline_rows', return_value=[]), \
                mock.patch('agentos.heap_report.apply_gc_posture'):
            worker._run_worker(service, heartbeat_interval=0.001, stop_event=stop,
                parent_watch=False, heartbeat=mock.Mock(), canaries=lambda _: None)
        create.assert_called_once_with(service)
        continuation.tick.assert_called_once()
        continuation.close.assert_called_once()


    def test_a_failed_in_flight_read_keeps_the_worker_beating(self):
        """2026-11-14: a statement timeout in pipeline_rows stopped the whole
        worker, and its heartbeat went dark while shutdown waited on gates."""
        stop = threading.Event()
        service = mock.Mock(state_root=self.root, startup_canaries_ready=True)
        service.list_missions.return_value = []
        heartbeat = mock.Mock()
        reads = [QueryCanceled("canceling statement due to statement timeout"), [{"mission_id": "m1"}], []]
        def read(_service):
            outcome = reads.pop(0)
            if not reads:
                stop.set()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        with mock.patch('agentos.follow_through.start', return_value=None), \
                mock.patch('agentos.server.Driver'), \
                mock.patch('agentos.worker._cohort_watchdog'), \
                mock.patch('agentos.worker._pipeline_watchdog'), \
                mock.patch('agentos.storage.worker_projects.pipeline_rows', side_effect=read), \
                mock.patch('agentos.heap_report.apply_gc_posture'), \
                self.assertLogs('agentos.worker', 'ERROR'):
            worker._run_worker(service, heartbeat_interval=0.001, stop_event=stop,
                parent_watch=False, heartbeat=heartbeat, canaries=lambda _: None)
        beats = [call.kwargs.get("verifying_reviewing") for call in heartbeat.call_args_list
                 if "verifying_reviewing" in call.kwargs]
        self.assertEqual(beats[:2], [[], ["m1"]])


class QueryCanceled(Exception):
    """Local stand-in for psycopg's statement-timeout error."""


class StatementTimeout(QueryCanceled):
    pass


class FakeJobs:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.closes = 0
        self.handle = None
        self.retry_alive_at_close = None
        self.changed = threading.Condition()

    def reconcile(self):
        with self.changed:
            self.calls += 1
            self.changed.notify_all()
            outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome

    def close(self):
        self.closes += 1
        if self.handle is not None:
            self.retry_alive_at_close = self.handle.thread.is_alive()

    def wait_for_calls(self, count):
        with self.changed:
            return self.changed.wait_for(lambda: self.calls >= count, timeout=5)


class StartupReconcileTest(unittest.TestCase):
    def defer(self, jobs, interval=60):
        handle = reconcile_at_startup(jobs, interval=interval)
        self.addCleanup(handle.stop)
        return handle

    def test_statement_timeout_defers_with_one_warning_and_no_traceback(self):
        jobs = FakeJobs(QueryCanceled('canceling statement due to statement timeout'))
        with self.assertLogs('agentos.follow_through', 'INFO') as logs:
            handle = self.defer(jobs)
            self.assertTrue(handle.thread.daemon)
            self.assertTrue(handle.thread.is_alive())
        self.assertEqual(len(logs.records), 1)
        record = logs.records[0]
        self.assertEqual(record.levelname, 'WARNING')
        self.assertIn('serve.startup_reconcile_deferred', record.getMessage())
        self.assertIsNone(record.exc_info)
        self.assertEqual(jobs.calls, 1)

    def test_retry_continues_through_timeouts_and_stops_after_first_success(self):
        jobs = FakeJobs(QueryCanceled('timeout'), StatementTimeout('timeout'), QueryCanceled('timeout'))
        with self.assertLogs('agentos.follow_through', 'INFO') as logs:
            handle = self.defer(jobs, interval=0.01)
            handle.thread.join(5)
        self.assertFalse(handle.thread.is_alive())
        self.assertEqual(jobs.calls, 4)
        deferred = [r for r in logs.records if 'serve.startup_reconcile_deferred' in r.getMessage()]
        self.assertEqual(len(deferred), 3)
        self.assertTrue(all(r.exc_info is None for r in deferred))
        time.sleep(0.05)
        self.assertEqual(jobs.calls, 4)

    def test_retry_waits_for_the_interval_before_calling_reconcile_again(self):
        jobs = FakeJobs(QueryCanceled('timeout'))
        with self.assertLogs('agentos.follow_through', 'WARNING'):
            handle = self.defer(jobs, interval=0.2)
        time.sleep(0.05)
        self.assertEqual(jobs.calls, 1)
        self.assertTrue(jobs.wait_for_calls(2))
        handle.thread.join(5)
        self.assertFalse(handle.thread.is_alive())

    def test_non_timeout_retry_error_is_logged_and_ends_retries(self):
        jobs = FakeJobs(QueryCanceled('timeout'), RuntimeError('lease table missing'))
        with self.assertLogs('agentos.follow_through', 'INFO') as logs:
            handle = self.defer(jobs, interval=0.01)
            handle.thread.join(5)
        self.assertFalse(handle.thread.is_alive())
        self.assertEqual(jobs.calls, 2)
        failed = [r for r in logs.records if r.levelname == 'ERROR']
        self.assertEqual(len(failed), 1)
        self.assertIsNotNone(failed[0].exc_info)

    def test_stop_wakes_and_joins_retry_without_another_reconcile(self):
        jobs = FakeJobs(QueryCanceled('timeout'))
        with self.assertLogs('agentos.follow_through', 'WARNING'):
            handle = self.defer(jobs)
        started = time.monotonic()
        handle.stop()
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(handle.thread.is_alive())
        self.assertEqual(jobs.calls, 1)

    def test_closing_jobs_stops_retry_before_original_close_runs_once(self):
        jobs = FakeJobs(QueryCanceled('timeout'))
        original = FakeJobs.close
        with self.assertLogs('agentos.follow_through', 'WARNING'):
            jobs.handle = self.defer(jobs)
        self.assertIn('close', vars(jobs))
        started = time.monotonic()
        jobs.close()
        self.assertLess(time.monotonic() - started, 2)
        self.assertIs(jobs.retry_alive_at_close, False)
        self.assertEqual(jobs.closes, 1)
        self.assertEqual(jobs.calls, 1)
        self.assertIs(FakeJobs.close, original)
        self.assertNotIn('close', vars(FakeJobs()))

    def test_first_success_leaves_close_untouched_and_stop_is_safe(self):
        jobs = FakeJobs()
        handle = reconcile_at_startup(jobs)
        self.assertIsNone(handle.thread)
        self.assertNotIn('close', vars(jobs))
        handle.stop()
        jobs.close()
        self.assertEqual((jobs.calls, jobs.closes), (1, 1))

    def test_other_startup_error_propagates_without_retry_thread(self):
        jobs = FakeJobs(RuntimeError('startup lock conflict'))
        before = {t for t in threading.enumerate() if t.name == 'agentos-startup-reconcile'}
        with self.assertRaisesRegex(RuntimeError, 'startup lock conflict'):
            reconcile_at_startup(jobs, interval=0.01)
        after = {t for t in threading.enumerate() if t.name == 'agentos-startup-reconcile'}
        self.assertEqual(after, before)
        self.assertNotIn('close', vars(jobs))
        time.sleep(0.05)
        self.assertEqual(jobs.calls, 1)


if __name__ == '__main__':
    unittest.main()
