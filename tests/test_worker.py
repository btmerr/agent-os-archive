"""Worker-plane contract: heartbeat truth and startup order (RUNTIME-1)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import agentos.worker as worker_module
from agentos.runner.process import _process_identity, identity_still_matches
from agentos.worker import (
    HEARTBEAT_FRESH_SECONDS, heartbeat_path, read_heartbeat, run_worker,
    write_heartbeat,
)
from support import load_scaled, wait_until

REPO_ROOT = Path(__file__).resolve().parent.parent

# A standalone worker-plane driver: it never imports the test module (it runs
# as its own subprocess, potentially already orphaned), so every dependency
# it needs travels in via argv. Mirrors the real serve->worker contract
# closely enough to exercise agentos.worker.run_worker end to end, with a
# mocked Driver standing in for the full mission-service stack.
_WORKER_DRIVER_SCRIPT = textwrap.dedent("""
    import os
    import sys
    import time
    from pathlib import Path
    from unittest import mock

    (state_dir, pid_file, heartbeat_interval, parent_poll_seconds,
     startup_delay) = sys.argv[1:6]

    with open(pid_file, "w") as fh:
        fh.write(str(os.getpid()))

    delay = float(startup_delay)
    if delay > 0:
        time.sleep(delay)

    from agentos.worker import run_worker

    class FakeService:
        def __init__(self, state_root):
            self.state_root = Path(state_root)
            self.startup_canaries_ready = False

        def run_startup_canaries(self):
            self.startup_canaries_ready = True

        def reconcile(self):
            pass

        def dispatch_queued(self):
            pass

        def recover_restart_failures(self):
            pass

        def observe_orphaned_pipelines(self):
            pass

        def _reconcile_idea_settlements(self):
            return []

        def retire_stale_recovery_decisions(self):
            pass

        def list_missions(self, states=()):
            return []

    service = FakeService(state_dir)
    with mock.patch("agentos.server.Driver") as driver_cls:
        driver_cls.return_value.start = lambda: None
        driver_cls.return_value.stop = lambda: None
        driver_cls.return_value.join = lambda: None
        run_worker(
            service,
            heartbeat_interval=float(heartbeat_interval),
            parent_watch=True,
            parent_poll_seconds=float(parent_poll_seconds),
        )
    """)

# A "serve" stand-in: spawns the worker driver above as its own direct child
# (no new session, matching server.py's _WorkerSupervisor._spawn) and then
# either holds itself alive for `hold_seconds` or exits immediately -- the
# two shapes needed to exercise "parent dies after the worker is running"
# and "parent is already dead before the worker's own code observes it".
_FAKE_PARENT_SCRIPT = textwrap.dedent("""
    import subprocess
    import sys
    import time

    (worker_script, state_dir, pid_file, heartbeat_interval,
     parent_poll_seconds, startup_delay, hold_seconds) = sys.argv[1:8]

    subprocess.Popen([
        sys.executable, worker_script, state_dir, pid_file,
        heartbeat_interval, parent_poll_seconds, startup_delay,
    ])
    time.sleep(float(hold_seconds))
    """)


def _wait_for_text(path, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text().strip()
        except OSError:
            text = ""
        if text:
            return text
        time.sleep(0.02)
    return None


def _wait_until_dead(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def _kill_quietly(pid, sig=signal.SIGKILL):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_roundtrip_and_atomic_location(self):
        written = write_heartbeat(self.state, canaries_ready=True, now=1000.0)
        self.assertTrue(heartbeat_path(self.state).is_file())
        beat = read_heartbeat(self.state, now=1000.0 + 5)
        self.assertEqual(beat, written)
        self.assertTrue(beat["canaries_ready"])

    def test_stale_heartbeat_reads_as_absent(self):
        write_heartbeat(self.state, canaries_ready=True, now=1000.0)
        self.assertIsNone(read_heartbeat(
            self.state, now=1000.0 + HEARTBEAT_FRESH_SECONDS + 1))

    def test_malformed_and_missing_read_as_absent(self):
        self.assertIsNone(read_heartbeat(self.state))
        heartbeat_path(self.state).write_text("{not json")
        self.assertIsNone(read_heartbeat(self.state))
        heartbeat_path(self.state).write_text('{"schema": "other", "at": 1}')
        self.assertIsNone(read_heartbeat(self.state))


    def test_canary_only_legacy_heartbeat_does_not_prove_startup_complete(self):
        for fields in ({}, {'startup_complete': False}, {'startup_complete': True}):
            beat = write_heartbeat(self.state, canaries_ready=True, **fields)
            self.assertEqual(worker_module.heartbeat_ready(beat), fields.get('startup_complete') is True)
        self.assertFalse(worker_module.heartbeat_ready({'canaries_ready': False, 'startup_complete': True}))

    def test_startup_in_progress_reports_only_a_live_closed_barrier(self):
        self.assertIsNone(worker_module.startup_in_progress(self.state))
        write_heartbeat(self.state, canaries_ready=True, now=1000.0)
        self.assertIsNone(worker_module.startup_in_progress(self.state, now=1001.0))
        phase = {'phase': 'reconcile', 'status': 'running', 'attempt': 1}
        write_heartbeat(self.state, canaries_ready=True, startup_complete=False, startup=phase, now=1000.0)
        self.assertEqual(worker_module.startup_in_progress(self.state, now=1001.0), phase)
        self.assertIsNone(worker_module.startup_in_progress(
            self.state, now=1000.0 + HEARTBEAT_FRESH_SECONDS + 1))
        write_heartbeat(self.state, canaries_ready=True, startup_complete=True, now=1000.0)
        self.assertIsNone(worker_module.startup_in_progress(self.state, now=1001.0))

    def test_startup_report_takes_the_slowest_project(self):
        self.assertIsNone(worker_module.startup_report(None))
        fast = {'phase': 'complete', 'machine_started_at': 900.0, 'completed_at': 1010.0,
                'durations': {'canaries': 3.0, 'reconcile': 1.0}}
        slow = {**fast, 'completed_at': 1040.0, 'durations': {'canaries': 2.0, 'reconcile': 30.0}}
        beat = {'worker_started_at': 1000.0, 'startup_complete': True,
                'startup': {'projects': {'a': fast, 'b': slow}},
                'pipeline_recovery': {'projects': {'a': {'complete': True, 'durations': {'idea_settlements': 400.0}},
                                                   'b': {'complete': False, 'durations': {'pipelines': 2.0}}}}}
        report = worker_module.startup_report(beat)
        self.assertEqual(report['phases'], {'canaries': 3.0, 'reconcile': 30.0})
        self.assertEqual((report['barrier_seconds'], report['seconds_from_machine_start']), (40.0, 140.0))
        self.assertEqual(report['background_phases'], {'idea_settlements': 400.0, 'pipelines': 2.0})
        self.assertFalse(report['background_complete'])
        from types import SimpleNamespace
        self.assertIsNone(worker_module.worker_startup_report(SimpleNamespace(state_root=mock.Mock())))
        write_heartbeat(self.state, canaries_ready=True, startup_complete=True, worker_started_at=1000.0,
                        startup=beat['startup'])
        served = worker_module.worker_startup_report(SimpleNamespace(state_root=self.state))
        self.assertEqual(served['barrier_seconds'], 40.0)
        closed = worker_module.startup_report({**beat, 'startup_complete': False})
        self.assertIsNone(closed['completed_at'])
        self.assertIsNone(closed['barrier_seconds'])


class MergeStartupBarrierTest(unittest.TestCase):
    """A merge waits on the worker startup barrier and rides out commit-order contention.

    After the 2026-10-12 06:59 core restart, merges that arrived while the
    worker's startup phases held the workspace lock died on LockNotAvailable.
    """

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.service = mock.Mock()
        self.service.state_root = Path(temporary.name)
        self.clock, self.sleeps = [0.0], []
        self.once = self.enterContext(mock.patch('agentos.storage.delivery_request._merge_once'))

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock[0] += seconds

    def merge(self, *, wait, sleep=None):
        from agentos.storage import delivery_request
        return delivery_request.merge(self.service, {'run_id': 'run'}, delegated_by='owner', automatic=True,
                                      wait=wait, sleep=sleep or self.sleep, clock=lambda: self.clock[0])

    def starting(self, phase):
        write_heartbeat(self.service.state_root, canaries_ready=True, startup_complete=False,
                        startup={'phase': phase})

    def test_waits_for_the_startup_barrier_then_merges_once(self):
        self.starting('reconcile')
        self.once.return_value = {'merged': True}

        def finish(seconds):
            self.sleep(seconds)
            if len(self.sleeps) == 3:
                write_heartbeat(self.service.state_root, canaries_ready=True, startup_complete=True)
        self.assertEqual(self.merge(wait=True, sleep=finish), {'merged': True})
        self.assertEqual(len(self.sleeps), 3)
        self.once.assert_called_once()
        self.assertEqual(self.once.call_args.kwargs['wait'], True)

    def test_non_blocking_caller_sees_merge_busy_during_startup(self):
        self.starting('dispatch')
        self.assertEqual(self.merge(wait=False),
                         {'merged': False, 'reason': 'merge_busy', 'startup': {'phase': 'dispatch'}})
        self.once.assert_not_called()

    def test_startup_wait_is_bounded(self):
        from agentos.storage.delivery_request import STARTUP_WAIT_SECONDS
        self.starting('recover_failures')
        self.once.return_value = {'merged': True}
        self.assertEqual(self.merge(wait=True), {'merged': True})
        self.assertGreaterEqual(self.clock[0], STARTUP_WAIT_SECONDS)
        self.assertLess(self.clock[0], STARTUP_WAIT_SECONDS + 5)
        self.once.assert_called_once()

    def test_commit_order_contention_retries_then_reports(self):
        from agentos.storage.delivery_request import CONTENTION_RETRIES
        busy = RuntimeError('canceling statement due to lock timeout')
        busy.agentos_commit_order_busy = True
        self.once.side_effect = [busy, busy, {'merged': True}]
        self.assertEqual(self.merge(wait=True), {'merged': True})
        self.assertEqual(self.once.call_count, 3)
        self.assertEqual(self.sleeps, [2.0, 4.0])
        self.once.reset_mock()
        self.once.side_effect = [busy] * (CONTENTION_RETRIES + 1)
        with self.assertRaises(RuntimeError):
            self.merge(wait=True)
        self.assertEqual(self.once.call_count, CONTENTION_RETRIES + 1)
        self.once.reset_mock()
        self.once.side_effect = [busy]
        self.assertEqual(self.merge(wait=False),
                         {'merged': False, 'reason': 'merge_busy', 'contention': 'commit_order'})
        self.once.assert_called_once()

    def test_other_errors_propagate_without_retry(self):
        self.once.side_effect = ValueError('row lock')
        with self.assertRaises(ValueError):
            self.merge(wait=True)
        self.once.assert_called_once()
        self.assertEqual(self.sleeps, [])


class StartupContentionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.service = mock.Mock()
        self.service.state_root = Path(temporary.name)
        self.service.run_startup_canaries.side_effect = lambda: setattr(self.service, 'startup_canaries_ready', True)
        self.service.reconcile.return_value = []
        self.service.list_missions.return_value = []
        self.stop, self.started = threading.Event(), threading.Event()
        self.errors, self.beats = [], []
        self.driver = self.enterContext(mock.patch('agentos.server.Driver'))
        self.driver.return_value.start.side_effect = self.started.set

    def launch(self, *, parent_watch=False, canaries=None):
        def publish(**values):
            self.beats.append(values)
            return write_heartbeat(self.service.state_root, **values)
        def run():
            try:
                worker_module._run_worker(self.service, stop_event=self.stop,
                    parent_watch=parent_watch, parent_poll_seconds=.01,
                    heartbeat_interval=.01, heartbeat=publish, canaries=canaries)
            except BaseException as exc:
                self.errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        def cleanup():
            self.stop.set()
            thread.join(load_scaled(5))
            self.assertFalse(thread.is_alive())
        self.addCleanup(cleanup)
        return thread

    @staticmethod
    def busy():
        error = RuntimeError('fixture commit-order contention')
        error.agentos_commit_order_busy = True
        return error

    def test_recovery_retry_preserves_completed_phases_and_canaries(self):
        self.service.recover_restart_failures.side_effect = [self.busy(), None]
        thread = self.launch()
        self.assertTrue(wait_until(lambda: any(beat.get('startup_complete') for beat in self.beats), timeout=3))
        self.stop.set()
        thread.join(load_scaled(3))
        self.assertFalse(self.errors)
        for operation in ('run_startup_canaries', 'reconcile', 'dispatch_queued', 'retire_stale_recovery_decisions'):
            getattr(self.service, operation).assert_called_once()
        self.assertEqual(self.service.recover_restart_failures.call_count, 2)
        waiting = next(beat for beat in self.beats if beat.get('startup', {}).get('status') == 'waiting_for_database')
        self.assertEqual(waiting['startup']['phase'], 'recover_failures')
        self.assertEqual(waiting['startup']['completed_phases'], ['canaries', 'reconcile', 'dispatch'])
        self.assertTrue(waiting['canaries_ready'])
        self.assertFalse(worker_module.heartbeat_ready(waiting))

    def test_slow_startup_keeps_heartbeat_fresh_without_admitting_work(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.service.reconcile.side_effect = lambda: release.wait(load_scaled(3))
        self.launch()
        self.assertTrue(wait_until(lambda: len([row for row in self.beats
            if row.get('startup', {}).get('phase') == 'reconcile']) >= 3, timeout=2))
        self.assertFalse(any(worker_module.heartbeat_ready(row) for row in self.beats))
        self.driver.return_value.start.assert_not_called()
        release.set()
        self.assertTrue(self.started.wait(load_scaled(3)))

    def test_stop_or_parent_loss_interrupts_retry_without_dispatch(self):
        self.service.reconcile.side_effect = self.busy()
        parent_gone = threading.Event()
        with mock.patch.object(worker_module, '_parent_lost', side_effect=lambda _: parent_gone.is_set()):
            thread = self.launch(parent_watch=True)
            self.assertTrue(wait_until(lambda: any(row.get('startup', {}).get('status') == 'waiting_for_database'
                for row in self.beats), timeout=2))
            parent_gone.set()
            thread.join(load_scaled(3))
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.errors)
        self.service.dispatch_queued.assert_not_called()
        self.driver.return_value.start.assert_not_called()

    def test_unknown_or_authorization_error_is_not_retried(self):
        error = ValueError('authorization or epoch rejected')
        self.service.reconcile.side_effect = error
        thread = self.launch()
        thread.join(load_scaled(3))
        self.assertEqual(self.errors, [error])
        self.service.reconcile.assert_called_once()
        self.service.dispatch_queued.assert_not_called()
        self.driver.return_value.start.assert_not_called()

    def test_async_pipeline_work_does_not_become_a_global_startup_barrier(self):
        release = threading.Event()
        self.addCleanup(release.set)
        # The test releases the barrier itself; a short self-release let it
        # finish before the assertions on a loaded host (2026-10-31).
        self.service.observe_orphaned_pipelines.side_effect = lambda: release.wait(load_scaled(30))
        self.launch()
        self.assertTrue(wait_until(lambda: any(worker_module.heartbeat_ready(row) for row in self.beats), timeout=2))
        current = self.beats[-1]
        self.assertFalse(current['pipeline_recovery']['complete'])
        self.assertEqual(current['pipeline_recovery']['phase'], 'pipelines')
        release.set()
        self.assertTrue(wait_until(lambda: self.beats[-1]['pipeline_recovery']['complete'], timeout=2))

    def test_idea_settlement_runs_after_the_barrier(self):
        # On the core it held the barrier 7-9 minutes per release (2026-10-15).
        release = threading.Event()
        self.addCleanup(release.set)
        self.service._reconcile_idea_settlements.side_effect = lambda: release.wait(load_scaled(30))
        self.launch()
        self.assertTrue(wait_until(lambda: any(worker_module.heartbeat_ready(row) for row in self.beats), timeout=2))
        self.assertTrue(wait_until(
            lambda: self.beats[-1].get('pipeline_recovery', {}).get('phase') == 'idea_settlements', timeout=2))
        self.assertFalse(self.beats[-1]['pipeline_recovery']['complete'])
        self.assertTrue(self.started.is_set())
        release.set()
        self.assertTrue(wait_until(lambda: self.beats[-1]['pipeline_recovery']['complete'], timeout=2))
        self.service._reconcile_idea_settlements.assert_called_once()
        self.assertIn('idea_settlements', self.beats[-1]['pipeline_recovery']['durations'])

    def test_startup_phase_durations_stay_in_the_heartbeat(self):
        self.service.reconcile.side_effect = lambda: time.sleep(0.05)
        self.launch()
        self.assertTrue(wait_until(lambda: len([row for row in self.beats
            if worker_module.heartbeat_ready(row)]) >= 2, timeout=3))
        steady = self.beats[-1]['startup']
        self.assertEqual(steady['phase'], 'complete')
        self.assertEqual(set(steady['durations']), {'canaries', 'reconcile', 'dispatch', 'recover_failures',
                                                    'pipeline_recovery_started', 'retire_recovery'})
        self.assertGreaterEqual(steady['durations']['reconcile'], 0.05)
        self.assertGreaterEqual(steady['total_seconds'], steady['durations']['reconcile'])
        report = worker_module.startup_report(read_heartbeat(self.service.state_root))
        self.assertTrue(report['complete'])
        self.assertGreaterEqual(report['phases']['reconcile'], 0.05)
        self.assertGreaterEqual(report['completed_at'] - steady['started_at'], 0.05)

    def test_async_pipeline_contention_retries_and_unknown_error_stops_worker(self):
        error = ValueError('pipeline epoch revoked')
        self.service.observe_orphaned_pipelines.side_effect = [self.busy(), error]
        thread = self.launch()
        thread.join(load_scaled(3))
        self.assertEqual(self.service.observe_orphaned_pipelines.call_count, 2)
        self.assertEqual(self.errors, [error])
        self.assertTrue(self.stop.is_set())

    def test_only_completed_shared_canary_sync_retries_without_provider_replay(self):
        from agentos.storage.worker_projects import HostCanaries
        shared = HostCanaries(self.service, [self.service])
        with mock.patch.object(shared, 'sync', side_effect=[self.busy(), None]) as sync:
            self.launch(canaries=shared.startup)
            self.assertTrue(self.started.wait(load_scaled(3)))
        self.service.run_startup_canaries.assert_called_once()
        self.assertEqual(sync.call_count, 2)

    def test_provider_canary_failure_is_not_retried(self):
        error = self.busy()
        self.service.run_startup_canaries.side_effect = error
        thread = self.launch()
        thread.join(load_scaled(3))
        self.assertEqual(self.errors, [error])
        self.service.run_startup_canaries.assert_called_once()
        self.service.reconcile.assert_not_called()

    def test_driver_start_failure_is_not_masked_by_joining_an_unstarted_thread(self):
        error = RuntimeError('cannot start driver thread')
        self.driver.return_value.start.side_effect = error
        thread = self.launch()
        thread.join(load_scaled(3))
        self.assertEqual(self.errors, [error])
        self.driver.return_value.join.assert_not_called()
        self.assertFalse(any(worker_module.heartbeat_ready(row) for row in self.beats))


class IdentityStillMatchesTest(unittest.TestCase):
    """The exec-stable identity check that gates post-restart RUNNING
    liveness (M1): live self-match, dead pid, recycled pid — never raises."""

    def test_live_process_matches_its_own_identity(self):
        pid = os.getpid()
        identity = _process_identity(pid)
        self.assertTrue(identity_still_matches(pid, identity))

    def test_dead_pid_is_rejected_without_raising(self):
        pid = os.getpid()
        identity = _process_identity(pid)
        with mock.patch(
                "agentos.runner.process.os.getpgid",
                side_effect=ProcessLookupError(3, "No such process")):
            self.assertFalse(identity_still_matches(pid, identity))

    def test_recycled_pid_with_mismatched_stable_facts_is_rejected(self):
        pid = os.getpid()
        identity = _process_identity(pid)
        recycled = dict(identity)
        recycled["started_at"] = "0.000000"
        self.assertFalse(identity_still_matches(pid, recycled))


class RunWorkerTest(unittest.TestCase):
    def test_startup_order_and_barrier_before_dispatch(self):
        """Canaries complete and are published before reconcile/dispatch."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        order = []
        barrier_at_dispatch = []

        service = mock.Mock()
        service.state_root = state
        def run_startup_canaries():
            order.append("canaries")
            service.startup_canaries_ready = True

        service.run_startup_canaries.side_effect = run_startup_canaries
        service.reconcile.side_effect = lambda: order.append("reconcile")

        def dispatch():
            order.append("dispatch")
            barrier_at_dispatch.append(service.startup_canaries_ready)
            beat = read_heartbeat(state)
            barrier_at_dispatch.append(
                bool(beat and beat["canaries_ready"]))
            barrier_at_dispatch.append(
                bool(beat and beat["worker_started_at"] <= beat["at"]))

        service.dispatch_queued.side_effect = dispatch
        stop = threading.Event()
        with mock.patch("agentos.server.Driver") as driver_cls:
            driver_cls.return_value.start.side_effect = stop.set
            run_worker(service, stop_event=stop, parent_watch=False)

        self.assertEqual(order, ["canaries", "reconcile", "dispatch"])
        self.assertEqual(barrier_at_dispatch, [True, True, True])
        self.assertIsInstance(service.worker_started_at, float)
        driver_cls.assert_called_once_with(service)
        driver_cls.return_value.start.assert_called_once()
        driver_cls.return_value.stop.assert_called_once()

    def test_worker_keeps_running_while_expected_parent_is_alive(self):
        """A live, unchanged parent (this test process itself) must never
        trip parent-watch: preserves normal operation, success criterion."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)

        service = mock.Mock()
        service.state_root = state
        service.run_startup_canaries.side_effect = (
            lambda: setattr(service, "startup_canaries_ready", True))
        service.list_missions.return_value = []
        stop = threading.Event()

        with mock.patch("agentos.server.Driver") as driver_cls, \
                mock.patch("agentos.heap_report.apply_gc_posture") as posture:
            thread = threading.Thread(
                target=run_worker, kwargs=dict(
                    service=service, heartbeat_interval=0.02,
                    stop_event=stop, parent_watch=True,
                    parent_poll_seconds=0.01))
            thread.start()
            time.sleep(0.2)
            self.assertTrue(
                thread.is_alive(),
                "worker exited even though its real parent is alive")
            stop.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        driver_cls.return_value.stop.assert_called_once()
        driver_cls.return_value.join.assert_called_once()
        # GC posture (freeze + relaxed full collections) follows startup.
        posture.assert_called_once_with()

    def test_live_prior_cohort_is_rechecked_after_handoff(self):
        """Startup defers a live prior owner, then retries cleanup after it exits."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = mock.Mock()
        service.state_root = Path(tmp.name)
        service.run_startup_canaries.side_effect = (
            lambda: setattr(service, "startup_canaries_ready", True))
        service.reconcile.return_value = [{
            "run": "run-1", "mission": "mission-1",
            "action": "best_of_n_cohort_owner_alive",
        }]
        service.list_missions.return_value = []
        rechecked = threading.Event()
        service._reconcile_orphaned_cohorts.side_effect = (
            lambda: rechecked.set() or [])
        stop = threading.Event()

        with mock.patch("agentos.server.Driver"):
            thread = threading.Thread(
                target=run_worker, kwargs=dict(
                    service=service, heartbeat_interval=0.02,
                    stop_event=stop, parent_watch=False))
            thread.start()
            self.assertTrue(rechecked.wait(timeout=2))
            stop.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        service._reconcile_orphaned_cohorts.assert_called()


class HeartbeatWriteRaceTest(unittest.TestCase):
    def test_parent_loss_shutdown_waits_for_in_flight_heartbeat_write(self):
        """A heartbeat write already in flight when parent-loss is observed
        must finish -- and land as one complete, well-formed file -- before
        shutdown is allowed to proceed."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)

        service = mock.Mock()
        service.state_root = state
        service.run_startup_canaries.side_effect = (
            lambda: setattr(service, "startup_canaries_ready", True))
        service.list_missions.return_value = []

        real_write_heartbeat = worker_module.write_heartbeat
        write_started = threading.Event()
        release_write = threading.Event()
        calls = []

        def slow_write_heartbeat(*args, **kwargs):
            calls.append(kwargs.get("canaries_ready"))
            if len(calls) == 3:  # the first loop-tick publish
                write_started.set()
                release_write.wait(timeout=5)
            return real_write_heartbeat(*args, **kwargs)

        stop = threading.Event()
        parent_gone = threading.Event()

        with mock.patch("agentos.server.Driver"), \
                mock.patch.object(
                    worker_module, "write_heartbeat",
                    side_effect=slow_write_heartbeat), \
                mock.patch.object(
                    worker_module, "_parent_lost",
                    side_effect=lambda expected: parent_gone.is_set()):
            thread = threading.Thread(
                target=worker_module.run_worker, kwargs=dict(
                    service=service, heartbeat_interval=0.02,
                    stop_event=stop, parent_watch=True,
                    parent_poll_seconds=0.01))
            thread.start()
            self.assertTrue(
                write_started.wait(timeout=5),
                "loop-tick heartbeat write never started")
            parent_gone.set()
            time.sleep(0.2)
            self.assertFalse(
                stop.is_set(),
                "watcher flipped stop while a heartbeat write was in flight")
            release_write.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertTrue(stop.is_set())
        beat = json.loads(heartbeat_path(state).read_text())
        self.assertEqual(beat["schema"], "agentos.worker-heartbeat.v1")
        self.assertTrue(beat["canaries_ready"])


class RealParentLossTest(unittest.TestCase):
    """End-to-end proofs over real OS processes: no mocked os.getppid()."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        self.worker_script = root / "worker_driver.py"
        self.worker_script.write_text(_WORKER_DRIVER_SCRIPT)
        self.fake_parent_script = root / "fake_parent.py"
        self.fake_parent_script.write_text(_FAKE_PARENT_SCRIPT)
        self.env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        self._spawned = []
        self.addCleanup(self._reap)

    def _reap(self):
        for pid in self._spawned:
            _kill_quietly(pid)

    def _spawn_fake_parent(self, *, hold_seconds, startup_delay=0.0,
                            heartbeat_interval=0.05, parent_poll_seconds=0.05):
        pid_file = Path(self.tmp.name) / f"worker-{len(self._spawned)}.pid"
        log = open(Path(self.tmp.name) / f"parent-{len(self._spawned)}.log",
                   "wb")
        self.addCleanup(log.close)
        proc = subprocess.Popen(
            [sys.executable, str(self.fake_parent_script),
             str(self.worker_script), str(self.state_dir), str(pid_file),
             str(heartbeat_interval), str(parent_poll_seconds),
             str(startup_delay), str(hold_seconds)],
            env=self.env, start_new_session=True,
            stdout=log, stderr=log,
        )
        self._spawned.append(proc.pid)
        worker_pid_text = _wait_for_text(
            pid_file, timeout=load_scaled(5.0))
        self.assertIsNotNone(worker_pid_text, "worker never reported its pid")
        worker_pid = int(worker_pid_text)
        self._spawned.append(worker_pid)
        return proc, worker_pid

    def test_worker_exits_when_its_real_parent_dies(self):
        parent, worker_pid = self._spawn_fake_parent(hold_seconds=60)
        self.assertFalse(
            _wait_until_dead(worker_pid, timeout=0.2),
            "worker died before its parent was even killed")
        _kill_quietly(parent.pid, signal.SIGKILL)
        parent.wait(timeout=load_scaled(5.0))
        self.assertTrue(
            _wait_until_dead(worker_pid, timeout=load_scaled(5.0)),
            "worker survived its real parent's death past the bounded "
            "interval this regression exercises")

    def test_worker_exits_when_started_already_orphaned(self):
        # The fake parent spawns the worker, then exits immediately with no
        # hold -- while the worker (startup_delay) is still "importing",
        # simulating serve dying during the child's own Python startup.
        # This exercises the pgid fallback in agentos.worker._launch_parent_pid.
        parent, worker_pid = self._spawn_fake_parent(
            hold_seconds=0, startup_delay=1.0)
        parent.wait(timeout=load_scaled(5.0))
        self.assertFalse(
            _wait_until_dead(worker_pid, timeout=0.5),
            "worker exited before it even finished its simulated startup")
        self.assertTrue(
            _wait_until_dead(worker_pid, timeout=load_scaled(5.0)),
            "worker that started already orphaned never exited")
