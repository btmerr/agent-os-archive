"""Native retry history and exact private return across transport failures."""

import subprocess
import json
import os
import shlex
import signal
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import remote_recovery
from agentos.runner.remote import RemoteError, SSHTransport, TransportFailure
from agentos.runner.fly_exec import FlyExecTransport, _CANCEL_PROGRAM, _POLL_PROGRAM
from agentos.runner.host_lease import HostLease
from tests.native_case import NativeCase, refuse_sqlite_graph
from tests.test_remote_lifecycle import NativeCandidateReturnTests, RemoteLifecycleFixture, _git


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class FlyPollProgramTests(unittest.TestCase):
    """Exercise the shipped Machine program with live, locally owned pids."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(directory.cleanup)
        self.run_dir = Path(directory.name)

    def _live_process(self, *argv):
        child = subprocess.Popen([sys.executable, '-c',
            'import sys; print("ready", flush=True); sys.stdin.read()', *argv],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        def stop():
            child.communicate(timeout=5)
        self.addCleanup(stop)
        self.assertEqual(child.stdout.readline().strip(), 'ready')
        return child.pid

    def _poll(self, pid, prefix=''):
        result = subprocess.run([sys.executable, '-c', prefix + _POLL_PROGRAM,
            str(self.run_dir), str(pid)], capture_output=True, text=True, check=True, timeout=5)
        return json.loads(result.stdout)['status']

    @unittest.skipUnless(Path('/proc/self/cmdline').exists(), 'Linux procfs proof')
    def test_unrelated_live_pid_is_lost(self):
        self.assertEqual(self._poll(self._live_process()), 'lost')

    @unittest.skipUnless(Path('/proc/self/cmdline').exists(), 'Linux procfs proof')
    def test_matching_live_supervisor_argv_is_running(self):
        pid = self._live_process('-m', 'agentos.runner.remote', 'launch',
                                 str(self.run_dir / 'launch.json'))
        self.assertEqual(self._poll(pid), 'running')

    @unittest.skipUnless(Path('/proc/self/cmdline').exists(), 'Linux procfs proof')
    def test_another_run_or_partial_argv_is_lost(self):
        for argv in (('agentos.runner.remote', str(self.run_dir / 'other.json')),
                     ('other.module', str(self.run_dir / 'launch.json')),
                     ('prefix.agentos.runner.remote', str(self.run_dir / 'launch.json'))):
            with self.subTest(argv=argv):
                self.assertEqual(self._poll(self._live_process(*argv)), 'lost')

    @unittest.skipUnless(Path('/proc/self/cmdline').exists(), 'Linux procfs proof')
    def test_permission_error_still_checks_process_identity(self):
        prefix = 'import os\ndef denied(*args): raise PermissionError()\nos.kill=denied\n'
        for matching in (False, True):
            argv = ('agentos.runner.remote', str(self.run_dir / 'launch.json')) if matching else ()
            with self.subTest(matching=matching):
                self.assertEqual(self._poll(self._live_process(*argv), prefix),
                                 'running' if matching else 'lost')

    def test_without_procfs_the_kill_zero_result_is_preserved(self):
        prefix = 'import os\nos.path.isdir=lambda path: False\n'
        self.assertEqual(self._poll(self._live_process(), prefix), 'running')

    def test_recorded_outcome_wins_over_process_identity(self):
        (self.run_dir / 'outcome').write_text(json.dumps({'status': 'succeeded'}))
        self.assertEqual(self._poll(self._live_process()), 'succeeded')


class FlyRemoteDeadlineTests(RemoteLifecycleFixture):
    """Real Build transitions and host leases through an injected Fly Machine."""

    def setUp(self):
        super().setUp()
        self.mission_id, self.run = self._dispatch()
        self.host = replace(self.host, kind='fly')
        self.enterContext(mock.patch.object(self.service, '_remote_host_for_run', return_value=self.host))
        self.fly = FlyExecTransport(state_root=self.state_root,
            http=mock.Mock(side_effect=AssertionError('no real Machines API')))
        self.fly._started_machine = mock.Mock(return_value='machine')
        self.fly._exec = mock.Mock(side_effect=self._machine_exec)
        self.service.remote_transport = self.fly
        self.outcome = {'status': 'running', 'stream_preview': {
            'observed_at': 1, 'bytes': None, 'last_output_at': None, 'stdout_tail': None}}
        self.poll_error = self.cancel_error = None
        self.run_dir = self.run.payload['remote_location']['run_dir']
        self.fly._settle_run_lease(self.host, self.run_dir, self.outcome)
        self.addCleanup(self.fly._settle_run_lease, self.host, self.run_dir, {'status': 'lost'})
        self.deadline = datetime.fromisoformat(self.run.created_at.replace('Z', '+00:00')).timestamp() + 120 + 600
        self.observed = self.enterContext(mock.patch.object(self.service, '_observe', wraps=self.service._observe))
        self.marked = self.enterContext(mock.patch.object(self.service, '_mark_remote_supervisor',
                                                        wraps=self.service._mark_remote_supervisor))

    def _machine_exec(self, host, machine_id, argv, **kwargs):
        self.assertEqual(machine_id, 'machine')
        if argv[2] == _POLL_PROGRAM:
            if self.poll_error:
                raise self.poll_error
            stdout = json.dumps(self.outcome)
        elif argv[2] == _CANCEL_PROGRAM:
            if self.cancel_error:
                raise self.cancel_error
            stdout = ''
        else:
            stdout = json.dumps(self.transport.observe_stats)
        return {'exit_code': 0, 'stdout': stdout, 'stderr': ''}

    def _poll_at(self, now):
        from agentos.remote_poll import poll
        row = self.service._mission_row(self.mission_id)
        with mock.patch('agentos.remote_poll.time.time', return_value=now):
            poll(self.service, row, self.run, self.service._cursor_for(self.mission_id, row))

    def _error(self, code):
        return RemoteError(TransportFailure.refused(code=code, host=self.host.name, leg='supervisor_boot'))

    def _assert_recovery(self, reason):
        self.assertEqual(self.service._mission_row(self.mission_id)['state'], 'RECOVERY_REQUIRED')
        args, kwargs = self.observed.call_args
        self.assertEqual(args, (self.mission_id, 'RECOVERY_REQUIRED'))
        self.assertEqual(kwargs['trigger'], 'supervisor_lost')
        self.assertIn(reason, kwargs['blocked'])
        self.assertIn(self.host.name, kwargs['blocked'])
        self.marked.assert_called_once_with(self.run, 'lost')
        lease = HostLease(self.state_root, self.host.name)
        self.addCleanup(lease.release)
        self.assertTrue(lease.acquire(0), 'the host can be used by another run')
        lease.release()

    def _cancel_calls(self):
        return [call for call in self.fly._exec.call_args_list if call.args[2][2] == _CANCEL_PROGRAM]

    def test_missing_supervisor_recovers_build_and_releases_lease(self):
        self.outcome = {'status': 'lost'}
        self._poll_at(self.deadline - 1)
        self._assert_recovery('remote.supervisor_lost')
        self.assertEqual(self._cancel_calls(), [])

    def test_running_past_budget_and_grace_is_cancelled_and_recovered(self):
        self._poll_at(self.deadline + 1)
        self._assert_recovery('remote.run_deadline_exceeded')
        self.assertIn('120s', self.observed.call_args.kwargs['blocked'])
        self.assertEqual(len(self._cancel_calls()), 1)
        self.assertEqual(remote_recovery.latest(self.service, self.run), {})

    def test_retryable_poll_past_deadline_does_not_defer(self):
        self.poll_error = self._error('fly_exec.api_failed')
        self._poll_at(self.deadline + 1)
        self._assert_recovery('remote.run_deadline_exceeded')
        self.assertEqual(len(self._cancel_calls()), 1)
        self.assertEqual(remote_recovery.latest(self.service, self.run), {})

    def test_cancel_failure_is_recorded_and_recovery_continues(self):
        self.cancel_error = self._error('fly_exec.api_failed')
        self._poll_at(self.deadline + 1)
        self._assert_recovery('remote.run_deadline_exceeded')
        events = self.graph.produced_events(self.run.id, kind='remote.cancel_failed')
        payload = events[-1].payload
        self.assertEqual(payload['host'], self.host.name)
        self.assertEqual(payload['code'], 'fly_exec.api_failed')
        self.assertEqual(payload['kind'], 'remote.cancel_failed')

    def test_running_at_deadline_keeps_build_and_lease_running(self):
        self._poll_at(self.deadline)
        self.assertEqual(self.service._mission_row(self.mission_id)['state'], 'RUNNING')
        self.observed.assert_not_called()
        self.assertTrue(HostLease.held(self.state_root, self.host.name))
        self.assertEqual(self._cancel_calls(), [])

    def test_retryable_poll_before_deadline_waits_then_deadline_overrides_delay(self):
        self.poll_error = self._error('remote.connection_unavailable')
        self._poll_at(self.deadline - 1)
        self.assertEqual(self.service._mission_row(self.mission_id)['state'], 'RUNNING')
        self.observed.assert_not_called()
        self.assertTrue(HostLease.held(self.state_root, self.host.name))
        record = remote_recovery.latest(self.service, self.run)
        self.assertEqual(record['status'], 'waiting')
        self.assertEqual(self._cancel_calls(), [])
        self._poll_at(self.deadline + 0.5)
        self._assert_recovery('remote.run_deadline_exceeded')
        self.assertEqual(len(self._cancel_calls()), 1)
        self.assertEqual(remote_recovery.latest(self.service, self.run), record)

    def test_succeeded_outcome_past_deadline_is_adopted(self):
        self._complete_remote_run(self.run)
        self.outcome = self.transport.poll_scripts[self.run_dir][0]
        from agentos import remote_poll
        with mock.patch.object(remote_poll, 'collect_candidate') as collect, \
                mock.patch.object(self.fly, 'sync_artifacts', side_effect=self.transport.sync_artifacts), \
                mock.patch.object(remote_poll, 'adopt_succeeded') as adopt:
            self._poll_at(self.deadline + 1)
        collect.assert_called_once()
        adopt.assert_called_once()
        self.marked.assert_called_once_with(self.run, 'succeeded')
        self.observed.assert_not_called()
        self.assertFalse(HostLease.held(self.state_root, self.host.name))
        self.assertEqual(self._cancel_calls(), [])


class ReplayOutcomeTests(unittest.TestCase):
    """Socket-free proof of the poll and collected-candidate adoption guards."""

    def setUp(self):
        self.stamp = {'run_id': 'current', 'request_digest': 'digest', 'profile_binding': 'binding'}
        self.run = SimpleNamespace(id='current', payload={
            'execution_host': 'worker', 'engine': 'codex', 'run_dir': '/unused/local',
            'remote_run_dir': '/unused/remote', 'remote_location': dict(self.stamp),
            'allocation': {'base_commit': 'a' * 40}})
        self.outcome = {'status': 'succeeded', 'run_id': 'current', 'attempt': dict(self.stamp),
                        'handoff': {'base_commit': 'a' * 40, 'head_commit': 'b' * 40}}
        self.service = mock.MagicMock()
        self.host = SimpleNamespace(name='worker')
        self.service._remote_host_for_run.return_value = self.host

    def test_poll_refuses_each_replay_before_collection_or_adoption(self):
        from agentos import remote_poll
        for field in ('run_id', 'request_digest', 'profile_binding', 'head', 'missing_stamp', 'outer_run_id'):
            outcome = {**self.outcome, 'attempt': dict(self.stamp), 'handoff': dict(self.outcome['handoff'])}
            if field == 'head':
                outcome['handoff']['base_commit'] = 'c' * 40
            elif field == 'missing_stamp':
                del outcome['attempt']
            elif field == 'outer_run_id':
                outcome['run_id'] = 'earlier'
            else:
                outcome['attempt'][field] = 'earlier'
            self.service.reset_mock()
            self.service.remote_transport.poll.return_value = outcome
            with self.subTest(field=field), \
                    mock.patch.object(remote_recovery, 'due', return_value=True), \
                    mock.patch.object(remote_poll, 'collect_candidate') as collect:
                remote_poll.poll(self.service, {'mission_id': 'mission'}, self.run, None)
            collect.assert_not_called()
            self.service.remote_transport.sync_artifacts.assert_not_called()
            self.service._adopt_remote_candidate.assert_not_called()
            args, kwargs = self.service._observe.call_args
            self.assertEqual(args, ('mission', 'RECOVERY_REQUIRED'))
            self.assertIn('remote.outcome_replayed', kwargs['blocked'])

    def test_matching_and_legacy_outcomes_keep_the_existing_adoption_path(self):
        from agentos import remote_poll
        for legacy in (False, True):
            outcome = dict(self.outcome)
            if legacy:
                del self.run.payload['remote_location']['request_digest']
                del outcome['attempt']
                del outcome['run_id']
            self.service.reset_mock()
            self.service.remote_transport.poll.return_value = outcome
            with self.subTest(legacy=legacy), \
                    mock.patch.object(remote_recovery, 'due', return_value=True), \
                    mock.patch.object(remote_recovery, 'recovered'), \
                    mock.patch.object(remote_poll, 'collect_candidate'), \
                    mock.patch.object(remote_poll, 'replayed_outcome',
                                      wraps=remote_poll.replayed_outcome) as checked, \
                    mock.patch('agentos.storage.remote_return.record'):
                remote_poll.poll(self.service, {'mission_id': 'mission'}, self.run, None)
            self.assertEqual(checked.call_count, 0 if legacy else 1)
            self.service._adopt_remote_candidate.assert_called_once()
            self.service._observe.assert_not_called()

    def test_collected_candidate_adoption_also_refuses_a_replay(self):
        from agentos import remote_poll
        self.outcome['attempt']['request_digest'] = 'earlier'
        with mock.patch('agentos.storage.remote_return.record') as record:
            remote_poll.adopt_succeeded(self.service, 'mission', self.run, self.outcome,
                                        self.host, None, None)
        record.assert_not_called()
        self.service._adopt_remote_candidate.assert_not_called()
        args, kwargs = self.service._observe.call_args
        self.assertEqual(args, ('mission', 'RECOVERY_REQUIRED'))
        self.assertIn('remote.outcome_replayed', kwargs['blocked'])

    def test_collected_resume_checks_the_original_remote_attempt_once(self):
        from agentos import remote_poll
        with mock.patch.object(remote_poll, 'ProcessHandle') as handle, \
                mock.patch.object(remote_poll, 'replayed_outcome',
                                  wraps=remote_poll.replayed_outcome) as checked, \
                mock.patch('agentos.storage.remote_return.record'), \
                remote_poll.defer_adopted_poll():
            handle.return_value.outcome.return_value = self.outcome
            remote_poll.readopt(self.service, 'mission', self.run, self.run,
                                self.outcome['handoff'], None)
        checked.assert_called_once_with({**self.stamp, 'head': 'a' * 40}, self.outcome)
        self.service._adopt_remote_candidate.assert_called_once()
        self.service._poll_running.assert_not_called()
        self.service._observe.assert_not_called()

    def test_collected_resume_refuses_replayed_stamps_and_heads(self):
        from agentos import remote_poll
        for field in (*self.stamp, 'head'):
            outcome = {**self.outcome, 'attempt': dict(self.stamp),
                       'handoff': dict(self.outcome['handoff'])}
            if field == 'head':
                outcome['handoff']['base_commit'] = 'c' * 40
            else:
                outcome['attempt'][field] = 'earlier'
            self.service.reset_mock()
            with self.subTest(field=field), \
                    mock.patch.object(remote_poll, 'ProcessHandle') as handle, \
                    mock.patch('agentos.storage.remote_return.record') as record:
                handle.return_value.outcome.return_value = outcome
                remote_poll.readopt(self.service, 'mission', self.run, self.run,
                                    self.outcome['handoff'], None)
            record.assert_not_called()
            self.service._adopt_remote_candidate.assert_not_called()
            args, kwargs = self.service._observe.call_args
            self.assertEqual(args, ('mission', 'RECOVERY_REQUIRED'))
            self.assertIn('remote.outcome_replayed', kwargs['blocked'])

    def test_collected_local_candidate_resumes_without_rechecking_the_remote_attempt(self):
        from agentos import remote_poll
        local = SimpleNamespace(id='adopted', payload={'execution_host': 'local',
            'prepared_candidate': {'remote_run_id': self.run.id}})
        with mock.patch.object(remote_poll, 'replayed_outcome') as checked:
            remote_poll.readopt(self.service, 'mission', local, self.run,
                                self.outcome['handoff'], None)
        checked.assert_not_called()
        self.service._poll_running.assert_called_once()
        self.service._adopt_remote_candidate.assert_not_called()
        self.service.remote_transport.sync_artifacts.assert_not_called()


class RemoteRecoveryTests(NativeCandidateReturnTests):
    def test_return_retries_after_reconstructed_service_without_republishing(self):
        error = RemoteError(TransportFailure.process_exit(
            code="remote.connection_unavailable", host=self.host.name,
            leg="transfer", exit_code=255))
        transport = self.service.remote_transport
        with mock.patch.object(transport, "run", side_effect=error), \
                mock.patch("agentos.remote_recovery.time.time", return_value=100):
            self.resume()
        self.service._observe.assert_not_called()
        self.service._finalize_succeeded_run.assert_not_called()
        self.assertEqual(remote_recovery.latest(self.service, self.prepared)["attempt"], 1)
        # A new graph object has no process-local retry state.
        from agentos.storage.project_graph import ProjectGraph
        self.service.graph = ProjectGraph(self.database, self.scope, self.project)
        with mock.patch("agentos.remote_recovery.time.time", return_value=101), \
                mock.patch.object(transport, "run", side_effect=AssertionError("too early")):
            self.resume()
        with mock.patch("agentos.remote_recovery.time.time", return_value=103):
            self.resume()
        self.service._finalize_succeeded_run.assert_called_once()
        self.assertEqual(remote_recovery.latest(self.service, self.prepared)["status"], "recovered")
        self.assertEqual(_git(self.repo, "ls-remote", "--heads", "origin", self.branch), "")
        self.assertTrue(self.manager.is_exact_candidate(self.allocation, head_commit=self.head))

    def test_retry_window_exhaustion_is_durable(self):
        error = RemoteError(TransportFailure.refused(
            code="remote.connection_unavailable", host=self.host.name, leg="transfer"))
        with mock.patch("agentos.remote_recovery.time.time", return_value=100):
            self.assertTrue(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        with mock.patch("agentos.remote_recovery.time.time", return_value=400):
            self.assertFalse(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        self.assertEqual(remote_recovery.latest(self.service, self.prepared)["status"], "exhausted")
        with mock.patch("agentos.remote_recovery.time.time", return_value=900):
            self.assertFalse(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        self.assertEqual(remote_recovery.latest(self.service, self.prepared)["started_at"], 100)

    def test_briefly_busy_core_storage_is_retried_not_a_lost_run(self):
        # 2026-10-14: a succeeded run (mission SNDP57) was marked supervisor_lost
        # because one post-run read hit a database PoolTimeout.
        busy = type("PoolTimeout", (Exception,), {})("couldn't get a connection after 30 sec")
        with mock.patch("agentos.remote_recovery.time.time", return_value=100):
            self.assertTrue(remote_recovery.defer(self.service, self.prepared, busy, stage="execution_configuration"))
        record = remote_recovery.latest(self.service, self.prepared)
        self.assertEqual((record["status"], record["code"]), ("waiting", "PoolTimeout"))
        self.assertTrue(record["message"].startswith("Core storage unavailable"))
        self.assertFalse(remote_recovery.defer(self.service, self.prepared, ValueError("real defect"),
                                               stage="execution_configuration"), "a real failure still stops")

    def test_a_fly_api_failure_while_polling_retries_the_observation(self):
        # 2026-11-02: one fly_exec.api_failed poll parked a Build whose run kept going.
        for code in ("fly_exec.api_failed", "fly_exec.start_timeout"):
            with self.subTest(code=code):
                error = RemoteError(TransportFailure.refused(code=code, host=self.host.name, leg="transfer"))
                self.assertTrue(remote_recovery._retryable(error, "poll"))
                self.assertFalse(remote_recovery._retryable(error, "candidate_collection"))
        error = RemoteError(TransportFailure.refused(code="fly_exec.api_failed", host=self.host.name, leg="transfer"))
        with mock.patch("agentos.remote_recovery.time.time", return_value=100):
            self.assertTrue(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        record = remote_recovery.latest(self.service, self.prepared)
        self.assertEqual((record["status"], record["code"]), ("waiting", "fly_exec.api_failed"))
        self.assertTrue(record["message"].startswith("Worker connection unavailable"))

    def test_auth_identity_and_git_failures_are_not_retried(self):
        for code in ("remote.authentication_failed", "remote.candidate_head_altered", "remote.command_failed", "remote.poll_invalid"):
            with self.subTest(code=code):
                error = RemoteError(TransportFailure.refused(code=code, host=self.host.name, leg="transfer"))
                self.assertFalse(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        self.assertEqual(remote_recovery.latest(self.service, self.prepared), {})

    def test_malformed_live_observation_retries_the_same_run(self):
        from agentos.remote_poll import poll
        run = self.graph.put_node("Run", {
            **dict(self.original.payload), "engine": "stub",
            "remote_location": {"run_dir": str(self.root / "observation-run")},
            "allocation": self.allocation.to_dict(),
        }, {"creator": "test"})
        self.service._remote_parking = {}
        error = RemoteError(TransportFailure.refused(
            code="remote.observation_invalid", host=self.host.name, leg="artifact_handshake"))
        self.assertFalse(remote_recovery.defer(self.service, run, error, stage="execution_configuration"))
        transport = self.service.remote_transport
        with mock.patch.object(transport, "observe_candidate", side_effect=[error, {}]) as observe:
            with mock.patch("agentos.remote_recovery.time.time", return_value=100):
                poll(self.service, {"mission_id": "return"}, run, None)
            self.service._observe.assert_not_called()
            self.assertEqual(remote_recovery.latest(self.service, run)["status"], "waiting")
            with mock.patch("agentos.remote_recovery.time.time", return_value=103):
                poll(self.service, {"mission_id": "return"}, run, None)
            self.assertEqual(observe.call_count, 2)
        self.assertEqual(remote_recovery.latest(self.service, run)["status"], "recovered")
        self.service._observe.assert_not_called()
        self.assertFalse(any(call[0] in {"launch", "cancel"} for call in transport.calls))

    def test_malformed_observation_exhausts_the_existing_retry_window(self):
        error = RemoteError(TransportFailure.refused(
            code="remote.observation_invalid", host=self.host.name, leg="artifact_handshake"))
        with mock.patch("agentos.remote_recovery.time.time", return_value=100):
            self.assertTrue(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        with mock.patch("agentos.remote_recovery.time.time", return_value=400):
            self.assertFalse(remote_recovery.defer(self.service, self.prepared, error, stage="poll"))
        self.assertEqual(remote_recovery.latest(self.service, self.prepared)["status"], "exhausted")

    def test_private_return_does_not_require_candidate_push_permission(self):
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        self.resume()
        self.service._finalize_succeeded_run.assert_called_once()
        self.assertTrue(self.manager.is_exact_candidate(self.allocation, head_commit=self.head))

    def test_remote_branch_substitution_cannot_import_a_different_head(self):
        _git(self.remote, "update-ref", "refs/heads/" + self.branch, self.base)
        self.resume()
        self.service._finalize_succeeded_run.assert_not_called()
        self.service._observe.assert_called_once()
        self.assertEqual(self.manager.observe_head(self.allocation), self.base)


class TransportClassificationTests(NativeCase):
    def test_connection_auth_and_remote_command_have_distinct_codes(self):
        from agentos.runner.remote import RemoteHost
        host = RemoteHost("host", "host.local", "/repo", ("codex",))
        for exit_code, stderr, expected in (
            (255, "Connection refused", "remote.connection_unavailable"),
            (255, "Permission denied (publickey)", "remote.authentication_failed"),
            (1, "pre-receive hook declined", "remote.git_rejected"),
        ):
            transport = SSHTransport(runner=mock.Mock(return_value=subprocess.CompletedProcess([], exit_code, "", stderr)))
            with self.subTest(expected=expected), self.assertRaises(RemoteError) as caught:
                transport.run(host, ["git", "status"])
            self.assertEqual(caught.exception.code, expected)


class LaunchAcknowledgmentTests(NativeCandidateReturnTests):
    def test_launch_acknowledges_before_remote_worker_finishes(self):
        from tests.test_remote_canary import _request
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        finished = self.root / "finished"
        python = bin_dir / "python3"
        worker = f"import time,pathlib; time.sleep(3); pathlib.Path({str(finished)!r}).touch()"
        python.write_text("#!/bin/sh\nif [ \"$1\" = '-c' ]; then exec " + shlex.quote(sys.executable)
                          + ' "$@"; fi\nexec ' + shlex.quote(sys.executable) + ' -B -c ' + shlex.quote(worker) + '\n')
        python.chmod(0o700)
        def shell_runner(argv, **kwargs):
            return subprocess.run(["/bin/sh", "-c", argv[-1]], input=kwargs.get("input"),
                text=True, capture_output=True, env={"PATH": str(bin_dir) + ":/usr/bin:/bin"}, timeout=10)
        transport = SSHTransport(runner=shell_runner)
        request = _request("codex")
        request.update(repository_path=str(self.remote), worktree_path=str(self.remote),
                       run_dir=str(self.root / "launch-run"))
        with mock.patch("agentos.runner.remote.establish_remote_containment", return_value={}):
            result = transport.launch(self.host, request)
        pid = result["supervisor_pid"]
        try:
            self.assertFalse(finished.exists(), "SSH stayed open until the remote worker finished")
            os.kill(pid, 0)
        finally:
            try: os.kill(pid, signal.SIGTERM)
            except ProcessLookupError: pass


class StartupDeferredAdoptionTests(RemoteLifecycleFixture):
    """Startup resume adopts a succeeded remote candidate and leaves its
    verification, review and delivery to the next driver tick."""

    _complete_unstamped_run = RemoteLifecycleFixture._complete_remote_run

    def setUp(self):
        super().setUp()
        # Model the trusted launcher's location without changing the legacy
        # transport shared by test_remote_lifecycle.
        from agentos.runner.remote import launch_profile_for, profile_binding_digest, request_digest
        launch = self.transport.launch

        def stamped_launch(host, request):
            return {**launch(host, request), 'request_digest': request_digest(request),
                    'profile_binding': profile_binding_digest(launch_profile_for(host, request),
                        run_dir=request['run_dir'], worktree_path=request['worktree_path'])}

        self.enterContext(mock.patch.object(self.transport, 'launch', side_effect=stamped_launch))

    def _complete_remote_run(self, run):
        head = self._complete_unstamped_run(run)
        location = run.payload['remote_location']
        outcome = self.transport.poll_scripts[location['run_dir']][0]
        outcome['attempt'] = {'run_id': run.id, **{
            field: location[field] for field in ('request_digest', 'profile_binding')}}
        return head

    def test_deferred_adoption_leaves_a_running_candidate_for_the_next_tick(self):
        from agentos.remote_poll import defer_adopted_poll
        mission_id, remote_run = self._dispatch()
        head = self._complete_remote_run(remote_run)
        with mock.patch.object(self.service, "_poll_running", wraps=self.service._poll_running) as running, \
                mock.patch.object(self.service, "_verify_and_review",
                                  side_effect=AssertionError("startup must not verify")) as verify:
            with defer_adopted_poll():
                self.service.poll(mission_id=mission_id)
        self.assertEqual(running.call_count, 1, "only the outer poll; adoption did not re-poll")
        verify.assert_not_called()
        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], "RUNNING")
        adopted = self.graph.require(row["run_id"])
        self.assertNotEqual(adopted.id, remote_run.id)
        self.assertEqual(adopted.payload["execution_host"], "local")
        self.assertEqual(adopted.payload["prepared_candidate"]["head_commit"], head)

        resume = self.service._resume_prepared_candidate
        with mock.patch.object(self.service, "_resume_prepared_candidate", wraps=resume) as resumed, \
                mock.patch.object(self.service, "_verify_and_review",
                                  wraps=self.service._verify_and_review) as verify:
            view = self.service.poll(mission_id=mission_id)
        resumed.assert_called_once()
        verify.assert_called()
        self.assertEqual(view["state"], "WAITING")

    def test_adoption_outside_startup_still_polls_the_adopted_run(self):
        from agentos import remote_poll
        service = mock.MagicMock()
        outcome = {"status": "succeeded", "handoff": {"head_commit": "a" * 40}}
        with mock.patch("agentos.storage.remote_return.record"):
            remote_poll.adopt_succeeded(service, "m", mock.MagicMock(), outcome,
                                        mock.MagicMock(), None, None)
            service._adopt_remote_candidate.assert_called_once()
            service._poll_running.assert_called_once()
            service.reset_mock()
            with remote_poll.defer_adopted_poll():
                remote_poll.adopt_succeeded(service, "m", mock.MagicMock(), outcome,
                                            mock.MagicMock(), None, None)
            service._adopt_remote_candidate.assert_called_once()
            service._poll_running.assert_not_called()

    def _resume_with(self, poll):
        from agentos.storage import startup_reconcile
        bound = mock.MagicMock()
        bound.poll.side_effect = poll
        graph = mock.MagicMock()
        with mock.patch.object(startup_reconcile, "pipeline_owner"), \
                mock.patch.object(startup_reconcile, "epoch_graph", return_value=graph), \
                mock.patch.object(startup_reconcile, "bound_service", return_value=bound), \
                mock.patch.object(startup_reconcile, "close_bound_service") as close:
            try:
                return startup_reconcile.resume(mock.MagicMock(), mock.MagicMock(), {
                    "mission_id": "m", "run_id": "r", "workflow_version": 1})
            finally:
                close.assert_called_once_with(bound)

    def test_startup_resume_scopes_the_deferral_to_its_poll(self):
        from agentos import remote_poll
        seen = []

        def poll(mission_id):
            seen.append(remote_poll._DEFER_ADOPTED_POLL.get())
            return {"state": "RUNNING"}
        self.assertEqual(self._resume_with(poll)["state"], "RUNNING")
        self.assertEqual(seen, [True])
        self.assertFalse(remote_poll._DEFER_ADOPTED_POLL.get())

        def failing(mission_id):
            raise RuntimeError("poll failed")
        with self.assertRaisesRegex(RuntimeError, "poll failed"):
            self._resume_with(failing)
        self.assertFalse(remote_poll._DEFER_ADOPTED_POLL.get())
