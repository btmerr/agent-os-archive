"""Lifecycle proofs; no database binaries, tailscale or real children run.

The one socket is the loopback health relay bound to an ephemeral port.
"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

from agentos import core_supervisor as core



class ChildArgvTest(unittest.TestCase):
    def test_children_never_import_from_their_working_directory(self):
        """Children run with cwd inside the deploy checkout; -P keeps that
        checkout's stale agentos package off sys.path."""
        from agentos import core_supervisor
        with tempfile.TemporaryDirectory() as root:
            plan = core_supervisor.make_plan(Path(root), postgres_port=5433)
        for child in plan['children']:
            argv = list(child['argv'])
            self.assertIn('-P', argv)
            self.assertLess(argv.index('-P'), argv.index('-m'))

class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.on_sleep = lambda: None

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.now += delay
        self.on_sleep()


class FakeProcess:
    def __init__(self, name, pid):
        self.name, self.pid, self.code = name, pid, None

    def poll(self):
        return self.code


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        # All state lives in a disposable child of the harness scratch root.
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plan = core.make_plan(self.root)
        core.validate_plan(self.plan)
        self.clock = FakeClock()
        self.events, self.spawns = [], []
        self.probe = lambda child, process, plan: True
        self.on_spawn = lambda process: None
        self.recorded, self.live_pids = [], set()
        self.supervisor = core.Supervisor(
            self.plan, popen=self.spawn,
            probe=lambda *args: self.probe(*args), clock=self.clock,
            sleep=self.clock.sleep, terminate=self.terminate, backoff_cap=4,
            record=lambda event, **fields: self.recorded.append((event, fields)),
            alive=lambda pid: pid in self.live_pids)
        self.request = self.root / 'core/request.json'
        self.response = self.root / 'core/response.json'

    def spawn(self, argv, **kwargs):
        process = FakeProcess(argv[-1], len(self.spawns) + 100)
        self.spawns.append((process, kwargs, self.clock()))
        self.events.append(('start', process.name))
        self.on_spawn(process)
        return process

    def terminate(self, process):
        self.events.append(('stop', process.name))
        process.code = -signal.SIGTERM

    def names(self):
        return [process.name for process, _, _ in self.spawns]

    def test_order_and_each_readiness_barrier(self):
        polls = dict.fromkeys(core.NAMES, 0)

        def probe(child, process, plan):
            polls[child.name] += 1
            self.assertEqual(self.names()[-1], child.name)
            if polls[child.name] < 3:
                return False
            self.events.append(('ready', child.name))
            return True

        self.probe = probe
        self.supervisor.start_all()
        self.assertEqual(self.events, [event for name in core.NAMES
                                      for event in [('start', name), ('ready', name)]])
        self.assertTrue(all(count == 3 for count in polls.values()))

    def test_alive_wrapper_timeout_restarts_before_next_child(self):
        self.supervisor.children[0] = core.Child(
            **{**self.plan['children'][0], 'timeout': 0.2})
        self.probe = lambda child, process, plan: process.pid != 100
        self.supervisor.start_all()
        self.assertEqual(self.names(), ['postgres', *core.NAMES])
        self.assertAlmostEqual(self.spawns[1][2], 1.2)
        self.assertEqual(self.events[:3], [('start', 'postgres'),
                                         ('stop', 'postgres'), ('start', 'postgres')])

    def test_nonzero_exit_backoff_grows_and_caps_on_injected_clock(self):
        failures = 0

        def fail_worker():
            nonlocal failures
            worker = self.supervisor.running.get('worker')
            if worker is not None and worker.code is None:
                if failures == 4:
                    self.supervisor.handle_sigterm(signal.SIGTERM, None)
                else:
                    worker.code = 9
                    failures += 1

        self.clock.on_sleep = fail_worker
        self.supervisor.run()
        times = [at for process, _, at in self.spawns if process.name == 'worker']
        # Each observation-loop poll adds 0.1, separate from restart delay.
        delays = [round(b - a - 0.1, 6) for a, b in zip(times, times[1:])]
        self.assertEqual(delays, [1, 2, 4, 4])
        self.assertEqual(len([p for p, _, _ in self.spawns if p.name == 'serve']), 1)

    def test_sigterm_shutdown_reverse_order(self):
        self.clock.on_sleep = lambda: self.supervisor.handle_sigterm(signal.SIGTERM, None)
        self.supervisor.run()
        self.assertEqual(self.names(), list(core.NAMES))
        self.assertEqual(self.events[-5:], [('stop', name) for name in reversed(core.NAMES)])

    def test_shutdown_order_tracks_replacement_starts(self):
        self.supervisor.start_all()
        self.supervisor.running['worker'].code = 1
        self.supervisor._restart(self.supervisor.children[2])
        self.clock.on_sleep = self.supervisor.stop.set
        with patch.object(self.supervisor, 'start_all'):
            self.supervisor.run()
        self.assertEqual(self.events[-5:], [('stop', name) for name in
                         ('worker', 'watchdog', 'deploy', 'serve', 'postgres')])

    def test_sigterm_during_spawn_does_not_start_later_child(self):
        self.on_spawn = lambda process: self.supervisor.handle_sigterm(signal.SIGTERM, None)
        self.supervisor.run()
        self.assertEqual(self.events, [('start', 'postgres'), ('stop', 'postgres')])

    def test_sigterm_in_readiness_wait(self):
        self.probe = lambda *args: False
        self.clock.on_sleep = lambda: self.supervisor.handle_sigterm(signal.SIGTERM, None)
        self.supervisor.run()
        self.assertEqual(self.events, [('start', 'postgres'), ('stop', 'postgres')])

    def test_sigterm_in_restart_delay(self):
        self.on_spawn = lambda process: setattr(process, 'code', 2)
        self.clock.on_sleep = lambda: self.supervisor.handle_sigterm(signal.SIGTERM, None)
        self.supervisor.run()
        self.assertEqual(self.names(), ['postgres'])
        self.assertTrue(self.supervisor.stop.is_set())

    def test_stop_already_set_guards_every_entrypoint(self):
        self.supervisor.stop.set()
        self.supervisor.start_all()
        child = self.supervisor.children[0]
        self.assertFalse(self.supervisor._wait_ready(child))
        self.assertFalse(self.supervisor._restart(child))
        self.supervisor._spawn(child)
        self.assertEqual(self.spawns, [])

    def test_loop_exception_still_shuts_every_child_down(self):
        self.clock.on_sleep = Mock(side_effect=RuntimeError('loop failed'))
        with self.assertRaisesRegex(RuntimeError, 'loop failed'):
            self.supervisor.run()
        self.assertEqual(self.events[-5:], [('stop', name) for name in reversed(core.NAMES)])

    def test_startup_exception_still_shuts_started_children_down(self):
        self.probe = Mock(side_effect=RuntimeError('probe failed'))
        with self.assertRaisesRegex(RuntimeError, 'probe failed'):
            self.supervisor.run()
        self.assertEqual(self.events, [('start', 'postgres'), ('stop', 'postgres')])

    def test_clean_exit_is_not_restarted(self):
        self.on_spawn = lambda process: None
        self.supervisor.start_all()
        self.supervisor.running['worker'].code = 0
        self.clock.on_sleep = self.supervisor.stop.set
        # Do not invoke startup twice to inspect the monitor loop.
        with patch.object(self.supervisor, 'start_all'):
            self.supervisor.run()
        self.assertEqual(self.names(), list(core.NAMES))
        self.assertNotIn('worker', self.supervisor.running)
        self.assertEqual(self.recorded, [('supervisor.child_exited', {'child': 'worker', 'code': 0})])

    def test_a_request_during_a_readiness_wait_is_refused_with_its_reason(self):
        # Requests were serviced only between starts, so a deploy waited on a
        # slow readiness wait (finding 1 of the PR #1179 review).
        def probe(child, process, plan):
            if child.name != 'serve':
                return True
            if not self.request.exists() and not self.response.exists():
                core.write_json(self.request, {'id': 'deploy-1', 'action': 'stop', 'pid': 4321})
                return False
            return self.response.exists()

        self.probe = probe
        self.supervisor.start_all()
        answer = json.loads(self.response.read_text())
        self.assertEqual(answer, {'id': 'deploy-1', 'pid': None,
                                  'error': 'supervisor busy: serve is starting'})
        self.assertFalse(self.request.exists())
        self.assertEqual(self.names(), list(core.NAMES))
        self.assertEqual(self.supervisor.held, set())
        self.assertEqual(self.recorded, [('supervisor.request_refused',
                                          {'action': 'stop', 'reason': 'serve is starting'})])

    def test_a_request_during_restart_backoff_is_refused(self):
        self.supervisor.start_all()
        core.write_json(self.request, {'id': 'deploy-2', 'action': 'start', 'pid': 4321})
        self.supervisor.running['worker'].code = 1
        self.assertTrue(self.supervisor._restart(self.supervisor.children[2]))
        self.assertEqual(json.loads(self.response.read_text())['error'],
                         'supervisor busy: worker is restarting')

    def test_a_probe_is_answered_only_when_a_switch_could_run(self):
        # A release asks before it applies a schema version. While a child
        # restarts the answer is the refusal a switch would get (2026-11-29).
        self.supervisor.start_all()
        before = (list(self.events), dict(self.supervisor.running))
        core.write_json(self.request, {'id': 'probe-1', 'action': 'probe', 'pid': 4321})
        self.supervisor._control()
        self.assertEqual(json.loads(self.response.read_text()),
                         {'id': 'probe-1', 'pid': self.supervisor.running['serve'].pid, 'error': None})
        self.assertEqual((list(self.events), dict(self.supervisor.running)), before)
        core.write_json(self.request, {'id': 'probe-2', 'action': 'probe', 'pid': 4321})
        self.supervisor.running['worker'].code = 1
        self.assertTrue(self.supervisor._restart(self.supervisor.children[2]))
        self.assertEqual(json.loads(self.response.read_text()),
                         {'id': 'probe-2', 'pid': None, 'error': 'supervisor busy: worker is restarting'})

    def test_held_children_restart_when_the_deploy_that_stopped_them_is_gone(self):
        # A deploy that died between 'stop' and 'start' left serve and worker
        # stopped and held for good (finding 2).
        self.live_pids.add(4321)
        self.supervisor.start_all()
        core.write_json(self.request, {'id': 'stop-id', 'action': 'stop', 'pid': 4321})
        self.supervisor._control()
        self.supervisor._release_orphaned_hold()
        self.assertEqual(self.supervisor.held, {'serve', 'worker'})
        self.assertNotIn('serve', self.supervisor.running)
        self.live_pids.clear()
        self.clock.on_sleep = self.supervisor.stop.set
        with patch.object(self.supervisor, 'start_all'):
            self.supervisor.run()
        self.assertEqual(self.names()[-2:], ['serve', 'worker'])
        self.assertEqual(self.supervisor.held, set())
        self.assertIn(('supervisor.hold_released', {'children': ['serve', 'worker'], 'owner': 4321}),
                      self.recorded)

    def test_pid_alive_reads_only_real_process_ids(self):
        self.assertTrue(core.pid_alive(os.getpid()))
        for pid in (None, 0, -1, True, '123'):
            self.assertFalse(core.pid_alive(pid))
        with patch.object(core.os, 'kill', side_effect=ProcessLookupError):
            self.assertFalse(core.pid_alive(123))
        with patch.object(core.os, 'kill', side_effect=PermissionError):
            self.assertTrue(core.pid_alive(123))

    def test_lifecycle_request_names_its_sender(self):
        core.write_json(self.response, {'id': 'fixed', 'pid': 77})
        with patch.object(core.uuid, 'uuid4', return_value=Mock(hex='fixed')):
            self.assertEqual(core.lifecycle_request(self.root, 'stop'), 77)
        self.assertEqual(json.loads(self.request.read_text()),
                         {'id': 'fixed', 'action': 'stop', 'pid': os.getpid()})

    def test_backoff_and_failure_count_reset_after_a_stable_window(self):
        # Backoff only ever grew, so one bad hour left every later crash at
        # the cap (finding 3).
        self.supervisor.start_all()
        worker = self.supervisor.children[2]
        for _ in range(3):
            self.supervisor.running['worker'].code = 1
            self.supervisor._restart(worker)
        self.assertEqual((self.supervisor.delays['worker'], self.supervisor.failures['worker']), (4, 3))
        self.clock.now += core.STABLE_SECONDS - 1
        self.supervisor._observe(worker, None)
        self.assertEqual(self.supervisor.failures['worker'], 3)
        self.clock.now += 1
        self.supervisor._observe(worker, None)
        self.assertNotIn('worker', self.supervisor.failures)
        self.assertNotIn('worker', self.supervisor.delays)
        self.supervisor.running['worker'].code = 1
        before = self.clock()
        self.supervisor._restart(worker)
        self.assertAlmostEqual(self.spawns[-1][2] - before, 1.0, places=6)

    def test_an_auxiliary_child_is_held_after_bounded_failures_and_the_core_keeps_serving(self):
        self.supervisor.max_failures = 3
        self.supervisor.start_all()
        self.on_spawn = lambda process: setattr(process, 'code', 1) if process.name == 'watchdog' else None
        self.supervisor.running['watchdog'].code = 1
        self.assertFalse(self.supervisor._restart(self.supervisor.children[4]))
        self.assertEqual(self.names().count('watchdog'), 3)
        self.assertNotIn('watchdog', self.supervisor.running)
        self.assertFalse(self.supervisor.stop.is_set())
        self.assertEqual(self.supervisor.exit_code, 0)
        self.assertEqual(self.recorded, [('supervisor.child_failed',
                                          {'child': 'watchdog', 'failures': 3, 'action': 'hold'})])

    def test_an_auxiliary_child_failing_at_startup_does_not_block_later_children(self):
        self.supervisor.max_failures = 2
        self.on_spawn = lambda process: setattr(process, 'code', 1) if process.name == 'deploy' else None
        self.supervisor.start_all()
        self.assertEqual(self.names(), ['postgres', 'serve', 'worker', 'deploy', 'deploy', 'watchdog'])

    def test_an_essential_child_that_keeps_failing_exits_the_supervisor_non_zero(self):
        self.supervisor.max_failures = 2
        self.on_spawn = lambda process: setattr(process, 'code', 1) if process.name == 'serve' else None
        self.supervisor.run()
        self.assertEqual(self.names(), ['postgres', 'serve', 'serve'])
        self.assertEqual(self.supervisor.exit_code, 1)
        self.assertEqual(self.recorded, [('supervisor.child_failed',
                                          {'child': 'serve', 'failures': 2, 'action': 'exit'})])
        self.assertEqual(self.events[-1], ('stop', 'postgres'))
        with patch.object(core, 'Supervisor') as supervisor, patch.object(core.signal, 'signal'):
            supervisor.return_value.exit_code = 1
            self.assertEqual(core.main(['--state-root', str(self.root)]), 1)

    def test_roots_move_every_durable_path_and_child_environment(self):
        for root in (self.root / 'one', self.root / 'two'):
            plan = core.make_plan(root)
            core.validate_plan(plan)
            self.assertEqual(set(plan['paths']), set(core.DIRECTORIES | core.FILES))
            for name, path in plan['paths'].items():
                self.assertEqual(Path(path).parent, root)
                if name in core.DIRECTORIES:
                    self.assertTrue(Path(path).is_dir())
            with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': '/wrong',
                                         'AGENTOS_POSTGRES_CONFIG': '/wrong/config'}):
                env = core.child_environment(plan)
            self.assertEqual(env['AGENTOS_STATE_ROOT'], str(root))
            self.assertNotIn('AGENTOS_POSTGRES_CONFIG', env)
        self.supervisor.start_all()
        for _, kwargs, _ in self.spawns:
            self.assertEqual(kwargs['env']['AGENTOS_STATE_ROOT'], str(self.root))
            self.assertEqual(kwargs['cwd'], str(self.root / 'deploy-checkout'))

    def test_state_root_precedence(self):
        with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(self.root / 'env')}):
            self.assertEqual(core.resolve_state_root(self.root), self.root)
            self.assertEqual(core.resolve_state_root(), self.root / 'env')
        with patch.dict(os.environ, {}, clear=True), patch.object(
                core.paths, 'state_root', return_value=self.root / 'fallback') as fallback:
            self.assertEqual(core.resolve_state_root(), self.root / 'fallback')
            fallback.assert_called_once_with()

    def test_check_prints_json_creates_directories_without_processes(self):
        output = io.StringIO()
        with patch.object(core, 'Supervisor') as supervisor, patch.object(
                core.subprocess, 'run') as run, redirect_stdout(output):
            self.assertEqual(core.main(['--state-root', str(self.root / 'empty'), '--check']), 0)
        plan = json.loads(output.getvalue())
        self.assertEqual([row['name'] for row in plan['children']], list(core.NAMES))
        self.assertEqual(plan['state_root'], str(self.root / 'empty'))
        for name in ('postgres', 'bodies', 'runs', 'worktrees'):
            self.assertTrue((self.root / 'empty' / name).is_dir())
        supervisor.assert_not_called()
        run.assert_not_called()

    def test_validate_plan_rechecks_the_postgres_port(self):
        for port in (4747, 4748, 0, 70000, '5432', True, None):
            with self.subTest(port=port):
                plan = core.make_plan(self.root)
                plan['postgres_port'] = port
                with self.assertRaisesRegex(ValueError, 'PostgreSQL port'):
                    core.validate_plan(plan)

    def test_rejects_escaping_paths_and_invalid_definitions(self):
        for field in ('postgres', 'bodies', 'deploy_checkout', 'repositories', 'postgres_config'):
            with self.subTest(field=field):
                plan = core.make_plan(self.root)
                plan['paths'][field] = str(self.root.parent / 'outside')
                with self.assertRaises(ValueError):
                    core.validate_plan(plan)
        plan = core.make_plan(self.root)
        plan['children'].reverse()
        with self.assertRaises(ValueError):
            core.validate_plan(plan)
        (self.root / 'repositories.json').symlink_to(self.root / 'elsewhere')
        with self.assertRaises(ValueError):
            core.validate_plan(self.plan)

    def test_postgres_config_cannot_redirect_bodies_or_dsn(self):
        config = self.root / 'postgres.json'
        config.write_text(json.dumps({'blobs_dir': str(self.root / 'bodies'),
                                      'dsn_file': str(self.root / 'runtime.dsn')}))
        core.validate_plan(self.plan)
        self.assertEqual(core.child_environment(self.plan)['AGENTOS_POSTGRES_CONFIG'], str(config))
        config.write_text(json.dumps({'blobs_dir': '/outside'}))
        with self.assertRaises(ValueError):
            core.validate_plan(self.plan)

    def test_postgres_application_probe_uses_configured_port(self):
        child = self.supervisor.children[0]
        with patch.object(core.subprocess, 'run', return_value=Mock(returncode=1)) as run:
            self.assertFalse(core.application_ready(child, FakeProcess('postgres', 1), self.plan))
            self.assertIn('5432', run.call_args.args[0])
            run.return_value.returncode = 0
            self.assertTrue(core.application_ready(child, FakeProcess('postgres', 1), self.plan))

    def test_serve_application_probe_requires_the_listener_to_answer(self):
        from urllib.error import HTTPError
        child = self.supervisor.children[1]
        with patch.object(core, 'urlopen', side_effect=OSError('not listening')):
            self.assertFalse(core.application_ready(child, FakeProcess('serve', 1), self.plan))
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(core, 'urlopen', return_value=response) as opener:
            self.assertTrue(core.application_ready(child, FakeProcess('serve', 1), self.plan))
            opener.assert_called_once_with('http://127.0.0.1:4747/api/v1/readiness', timeout=2)
        # 503 while canaries run, or any other HTTP answer, means the listener is up;
        # a restored owner identity must not turn the probe into a restart loop.
        for status in (503, 403):
            with self.subTest(status=status), patch.object(core, 'urlopen', side_effect=HTTPError(
                    'http://127.0.0.1:4747/api/v1/readiness', status, 'answered', {}, None)):
                self.assertTrue(core.application_ready(child, FakeProcess('serve', 1), self.plan))

    def test_loop_ack_requires_current_application_pid(self):
        child = self.supervisor.children[3]
        process = FakeProcess('deploy', 100)
        ack = self.root / 'core/deploy-ready.json'
        self.assertFalse(core.application_ready(child, process, self.plan))
        ack.write_text('{"pid": 99}')
        self.assertFalse(core.application_ready(child, process, self.plan))
        ack.write_text('{"pid": 100}')
        self.assertTrue(core.application_ready(child, process, self.plan))

    def test_deploy_replacement_retains_supervisor_ownership(self):
        self.supervisor.start_all()
        request = self.root / 'core/request.json'
        core.write_json(request, {'id': 'stop-id', 'action': 'stop'})
        self.supervisor._control()
        self.assertEqual(self.events[-2:], [('stop', 'worker'), ('stop', 'serve')])
        core.write_json(request, {'id': 'start-id', 'action': 'start'})
        self.supervisor._control()
        self.assertEqual(self.names()[-2:], ['serve', 'worker'])
        response = json.loads((self.root / 'core/response.json').read_text())
        self.assertEqual(response['pid'], self.supervisor.running['serve'].pid)
        self.assertEqual(self.supervisor.held, set())

    def test_an_unreadable_control_request_is_dropped_not_fatal(self):
        self.supervisor.start_all()
        request = self.root / 'core/request.json'
        request.write_text('{not json')
        self.supervisor._control()
        self.assertFalse(request.exists())
        request.write_text('{"id": "x", "action": "start"}')
        with patch.object(core.Path, 'read_text', side_effect=PermissionError(13, 'denied')):
            self.supervisor._control()
        self.assertFalse(request.exists())
        self.assertFalse(self.supervisor.stop.is_set())
        self.assertIn('serve', self.supervisor.running)

    def test_main_installs_sigterm_handler_and_restores_it(self):
        # The hosted core's own environment (AGENTOS_CORE_REQUIRE_CHECKPOINT,
        # FLY_PRIVATE_IP) must not turn this into a checkpoint wait in its gate.
        with patch.object(core, 'Supervisor') as supervisor, patch.object(
                core.signal, 'signal', return_value='old') as install, \
                patch.object(core, 'start_relay'), patch.object(core, 'await_boot', return_value='initdb'):
            supervisor.return_value.exit_code = 0
            self.assertEqual(core.main(['--state-root', str(self.root)]), 0)
        self.assertEqual(install.call_args_list[0].args,
                         (signal.SIGTERM, supervisor.return_value.handle_sigterm))
        self.assertEqual(install.call_args_list[-1].args, (signal.SIGTERM, 'old'))
        supervisor.return_value.run.assert_called_once_with()

    def test_process_group_shutdown_escalates_and_reaps(self):
        process = Mock(pid=123)
        process.wait.side_effect = [subprocess.TimeoutExpired('child', 10), 0]
        with patch.object(core.os, 'killpg') as kill:
            core.stop_process(process)
        self.assertEqual(kill.call_args_list[0].args, (123, signal.SIGTERM))
        self.assertIn(unittest.mock.call(123, signal.SIGKILL), kill.call_args_list)
        self.assertEqual(process.wait.call_count, 2)

    def test_core_image_runs_supervisor_as_non_root_from_data(self):
        # The release gate's focused proof for containers/core/Dockerfile
        # (agentos/release_checks.py SUPPORT_CHECKS). PostgreSQL refuses to
        # run as root, so the entrypoint must drop privileges before the
        # command; Fly mounts the volume root-owned, so it runs as root first.
        core_dir = Path(__file__).resolve().parents[1] / 'containers' / 'core'
        text = (core_dir / 'Dockerfile').read_text()
        self.assertIn('postgresql-18', text)
        self.assertIn('AGENTOS_STATE_ROOT=/data/agentos', text)
        self.assertNotIn('USER ', text)
        self.assertIn('ENTRYPOINT ["/opt/agentos/containers/core/entrypoint.sh"]', text)
        self.assertIn('CMD ["python3", "-m", "agentos.core_supervisor"]', text)
        entrypoint = (core_dir / 'entrypoint.sh').read_text()
        self.assertIn('exec setpriv --reuid=agentos --regid=agentos', entrypoint)
        self.assertLess(entrypoint.index('chown agentos:agentos "$volume"'),
                        entrypoint.index('exec setpriv'))

    def test_core_image_proof_builds_the_image_and_boots_as_agentos(self):
        # tools/core_image_proof.sh is the operator's docker proof (docker is
        # not available to contained verification); this pins what it proves.
        script = (Path(__file__).resolve().parents[1] / 'tools' / 'core_image_proof.sh').read_text()
        self.assertTrue(script.startswith('#!/bin/sh\n'))
        self.assertIn('set -eu', script)
        self.assertIn('-f "$root/containers/core/Dockerfile"', script)
        self.assertIn('test "$(id -u)" = 10001', script)
        self.assertIn('python3 -m agentos.core_supervisor --state-root /data --check', script)
        self.assertLess(script.index('initdb -D'), script.index('pg_isready -h 127.0.0.1'))
        self.assertIn('from agentos.core_supervisor import postgres_options', script)
        self.assertIn('FROM pg_stat_statements', script)
        for secret in ('TS_AUTHKEY', 'AGENTOS_AGENT_TOKEN', 'GH_TOKEN', ' -e ', '--env'):
            self.assertNotIn(secret, script)


class CoreServeTest(unittest.TestCase):
    def test_core_serve_reads_walk_reports_and_spawns_the_reports_plane(self):
        from types import SimpleNamespace
        from agentos import server
        service = SimpleNamespace(graph=object())
        with patch.object(server, "_WorkerSupervisor", server._WorkerSupervisor), \
                patch.object(server, "serve") as serve, \
                patch("agentos.cli.build_service", return_value=service), \
                patch("agentos.heap_report.arm_gc_posture"), \
                patch("agentos.storage.report_walks.install") as install, \
                patch("agentos.storage.report_walks.installed", side_effect=[True, False]):
            core.run_serve()
            install.assert_called_once_with(service.graph)
            serve.assert_called_once_with(service, port=4747, ts_identity=ANY, listener=None)
            spawned = []
            supervisor = SimpleNamespace(service=service, _spawn_plane=spawned.append)
            server._WorkerSupervisor._spawn(supervisor)
            self.assertEqual(spawned, ["brain", "reports"])
            # A store the reports plane cannot read keeps its walks in serve.
            spawned.clear()
            server._WorkerSupervisor._spawn(supervisor)
            self.assertEqual(spawned, ["brain"])


class ServeStartupProofTest(unittest.TestCase):
    def setUp(self):
        # cli.main reads the state root before it serves. A disposable root and
        # HOME keep the developer's real state (a writer handover) out of it.
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'AGENTOS_STATE_ROOT': str(scratch / 'state'), 'HOME': str(scratch / 'home')}))
        from agentos import server
        self.server = server
        self.service = Mock(graph=Mock(), state_root=Path('state'))
        self.parts = {}
        for name in ('start_backup_scheduler', '_WorkerSupervisor', 'schedule_rebuild',
                     'Jobs', 'BrainRuntime', 'make_handler', 'ThreadingHTTPServer',
                     'shutdown_rebuild', 'apply_gc_posture'):
            self.parts[name] = self.enterContext(patch.object(server, name))
        self.reconcile = self.enterContext(patch.object(server.follow_through, 'reconcile_at_startup'))
        self.enterContext(patch.object(server.policy_api, 'get_bool', return_value=True))
        self.enterContext(patch('agentos.storage.brain_binding.resident_repo_root', return_value=Path('repo')))
        self.enterContext(patch('agentos.storage.runtime.http_authority', return_value={}))
        self.install = self.enterContext(patch('agentos.browser_http.install_serving_runtime'))
        self.enterContext(patch('agentos.cli.build_service', return_value=self.service))
        self.enterContext(patch('agentos.heap_report.arm_gc_posture'))
        self.enterContext(patch('agentos.storage.report_walks.install'))
        self.listener = self.parts['ThreadingHTTPServer'].return_value
        self.listener.server_address = ('127.0.0.1', 39517)

    def test_cli_proof_binds_and_closes_without_background_work(self):
        from agentos import cli
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(['serve', '--startup-proof', '--port', '0']), 0)
        proofs = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{')]
        self.assertEqual(proofs, [{'schema': 'agentos.serve-startup-proof.<redacted>',
                                  'listening': True, 'port': 39517}])
        self.parts['Jobs'].assert_called_once_with(self.service)
        runtime = self.parts['BrainRuntime']
        runtime.assert_called_once_with(self.service, self.parts['Jobs'].return_value,
                                        Path('repo'), drive=False)
        self.parts['make_handler'].assert_called_once()
        self.assertIsNone(self.parts['make_handler'].call_args.kwargs['readiness_probe'])
        self.parts['ThreadingHTTPServer'].assert_called_once_with(
            ('127.0.0.1', 0), self.parts['make_handler'].return_value)
        for name in ('start_backup_scheduler', '_WorkerSupervisor', 'schedule_rebuild',
                     'shutdown_rebuild'):
            self.parts[name].assert_not_called()
        self.reconcile.assert_not_called()
        self.listener.serve_forever.assert_not_called()
        self.listener.shutdown.assert_not_called()  # shutdown without serve_forever deadlocks
        self.listener.server_close.assert_called_once_with()
        runtime.return_value.close.assert_called_once_with()
        self.parts['Jobs'].return_value.close.assert_called_once_with()

    def test_startup_failure_propagates_through_cli_with_output(self):
        from agentos import cli
        self.parts['ThreadingHTTPServer'].side_effect = RuntimeError('startup bind refused')
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            with self.assertRaisesRegex(RuntimeError, 'startup bind refused'):
                cli.main(['serve', '--startup-proof', '--port', '0'])
        self.assertIn('RuntimeError: startup bind refused', errors.getvalue())
        self.assertNotIn('agentos.serve-startup-proof.', output.getvalue())
        self.parts['BrainRuntime'].return_value.close.assert_called_once_with()
        self.parts['Jobs'].return_value.close.assert_called_once_with()

    def test_cli_without_flag_preserves_normal_startup_order(self):
        from agentos import cli
        calls = Mock()
        for name in ('start_backup_scheduler', '_WorkerSupervisor', 'schedule_rebuild',
                     'Jobs', 'BrainRuntime', 'make_handler', 'ThreadingHTTPServer'):
            calls.attach_mock(self.parts[name], name)
        calls.attach_mock(self.reconcile, 'reconcile')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['serve', '--port', '0']), 0)
        startup = [call[0] for call in calls.mock_calls if call[0] in (
            'start_backup_scheduler', '_WorkerSupervisor', '_WorkerSupervisor().start',
            'schedule_rebuild', 'Jobs', 'reconcile', 'BrainRuntime', 'make_handler',
            'ThreadingHTTPServer', 'ThreadingHTTPServer().serve_forever')]
        self.assertEqual(startup, ['start_backup_scheduler', '_WorkerSupervisor',
                                  '_WorkerSupervisor().start', 'schedule_rebuild', 'Jobs',
                                  'reconcile', 'BrainRuntime', 'make_handler',
                                  'ThreadingHTTPServer', 'ThreadingHTTPServer().serve_forever'])
        self.listener.shutdown.assert_called_once_with()
        self.parts['shutdown_rebuild'].assert_called_once_with(self.service.graph)

    def test_serve_timeout_constant_keeps_the_plan_unchanged(self):
        plan = core.make_plan(Path('state'), tailscale=True)
        self.assertEqual(core.SERVE_READINESS_TIMEOUT_SECONDS, 120.0)
        self.assertEqual([child['timeout'] for child in plan['children']],
                         [120.0] * len(core.NAMES) + [300.0])


class BootDecisionTest(unittest.TestCase):
    """How the core obtains its database: configured, restore, existing, initdb, or refuse."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(self.temp.cleanup)
        # Resolved: the real restore refuses a symlinked path (/var on macOS)
        # before it ever reaches digest verification.
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / 'state'
        self.checkpoint = self.base / 'restore' / 'checkpoint'
        self.checkpoint.mkdir(parents=True)

    def decide(self, **kwargs):
        return core.boot_decision(self.root, **kwargs)

    def test_empty_root_without_checkpoint_initializes_unless_the_deployment_forbids_it(self):
        self.assertEqual(self.decide(), 'initdb')
        self.assertTrue(self.decide(require_checkpoint=True).startswith('refuse:empty state root'))

    def test_checkpoint_needs_the_sole_writer_declaration_and_an_empty_root(self):
        self.assertTrue(self.decide(checkpoint=self.checkpoint).startswith(
            'refuse:checkpoint present without'))
        self.assertEqual(self.decide(checkpoint=self.checkpoint, sole_writer=True), 'restore')
        self.root.mkdir()
        self.assertEqual(self.decide(checkpoint=self.checkpoint, sole_writer=True), 'restore')
        (self.root / 'stray').write_text('x')
        self.assertTrue(self.decide(checkpoint=self.checkpoint, sole_writer=True).startswith(
            'refuse:checkpoint present but'))
        self.assertEqual(self.decide(checkpoint=self.base / 'absent', sole_writer=True), 'initdb')

    def test_configured_existing_and_unactivated_roots(self):
        (self.root / 'postgres').mkdir(parents=True)
        (self.root / 'postgres' / 'PG_VERSION').write_text('18')
        self.assertEqual(self.decide(require_checkpoint=True), 'existing')
        (self.root / 'postgres.inactive.json').write_text('{}')
        self.assertTrue(self.decide().startswith('refuse:restored state root was never activated'))
        (self.root / 'postgres.json').write_text('{}')
        self.assertEqual(self.decide(checkpoint=self.checkpoint), 'configured')

    def test_main_refuses_without_starting_anything(self):
        self.root.mkdir()
        (self.root / 'postgres.inactive.json').write_text('{}')
        errors = io.StringIO()
        with patch.object(core, 'Supervisor') as supervisor, patch.object(
                core, 'restore_into') as restore, patch.object(
                core, 'start_relay'), redirect_stderr(errors):
            code = core.main(['--state-root', str(self.root)])
        self.assertEqual(code, 3)
        self.assertIn('refuse:restored state root', json.loads(errors.getvalue())['boot'])
        supervisor.assert_not_called()
        restore.assert_not_called()
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['postgres.inactive.json'])

    def test_hosted_core_waits_for_the_checkpoint_and_declaration(self):
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                (self.checkpoint.parent / core.SOLE_WRITER_FILE).write_text('')

        declared = lambda: (self.checkpoint.parent / core.SOLE_WRITER_FILE).is_file()
        with redirect_stderr(io.StringIO()) as errors:
            decision = core.await_boot(self.root, checkpoint=self.checkpoint, declared=declared,
                                       require_checkpoint=True, sleep=sleep)
        self.assertEqual(decision, 'restore')
        self.assertEqual(waits, [core.WAIT_SECONDS] * 2)
        lines = [json.loads(line) for line in errors.getvalue().splitlines()]
        self.assertTrue(all(line['boot'].startswith('refuse:checkpoint present without') for line in lines))
        self.assertFalse(self.root.exists())
        # Without the hosted requirement a refusal returns at once for a visible exit.
        (self.checkpoint.parent / core.SOLE_WRITER_FILE).unlink()
        decision = core.await_boot(self.root, checkpoint=self.checkpoint, declared=declared,
                                   require_checkpoint=False, sleep=Mock(side_effect=AssertionError))
        self.assertTrue(decision.startswith('refuse:'))

    def test_main_restores_then_supervises_when_the_declaration_file_is_present(self):
        (self.checkpoint.parent / core.SOLE_WRITER_FILE).write_text('')
        calls = []

        def fake_restore(root, checkpoint):
            calls.append((Path(root), Path(checkpoint)))
            root.mkdir()
            (root / 'postgres.json').write_text(json.dumps({
                'blobs_dir': str(root / 'bodies'), 'data_dir': str(root / 'postgres')}))
            return {'ok': True}

        with patch.object(core, 'Supervisor') as supervisor, patch.object(
                core, 'restore_into', side_effect=fake_restore), patch.object(
                core, 'start_relay'), redirect_stdout(io.StringIO()):
            supervisor.return_value.exit_code = 0
            code = core.main(['--state-root', str(self.root),
                              '--restore-checkpoint', str(self.checkpoint)])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [(self.root, self.checkpoint)])
        supervisor.return_value.run.assert_called_once_with()
        self.assertEqual(supervisor.call_args.args[0]['boot'], 'restore')

    def test_check_reports_the_decision_without_restoring(self):
        output = io.StringIO()
        with patch.object(core, 'restore_into') as restore, redirect_stdout(output):
            code = core.main(['--state-root', str(self.root), '--check',
                              '--restore-checkpoint', str(self.checkpoint), '--i-am-the-only-writer'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())['boot'], 'restore')
        restore.assert_not_called()

    def test_restore_refuses_a_digest_mismatched_checkpoint_before_touching_the_root(self):
        from agentos.storage.recovery_checkpoint import CheckpointVerificationError, build_manifest
        (self.checkpoint / 'database.dump').write_bytes(b'dump')
        (self.checkpoint / 'roles.sql').write_bytes(b'roles')
        build_manifest(self.checkpoint, journal_head='1:' + '0' * 64, deployed_commit='0' * 40,
                       schema_version='1', exported_at='2026-10-07T00:00:00Z')
        (self.checkpoint / 'database.dump').write_bytes(b'tampered')
        with self.assertRaises(CheckpointVerificationError) as caught:
            core.restore_into(self.root, self.checkpoint)
        self.assertEqual(caught.exception.problems[0]['member'], 'database.dump')
        self.assertFalse(self.root.exists())

    def test_restore_runs_restore_then_activate_with_the_declaration(self):
        order = []
        with patch('agentos.storage.recovery_restore.restore',
                   side_effect=lambda *a: order.append(('restore', a))), patch(
                   'agentos.storage.recovery_restore.activate',
                   side_effect=lambda root, **kw: order.append(('activate', root, kw)) or {'ok': True}):
            self.assertEqual(core.restore_into(self.root, self.checkpoint), {'ok': True})
        self.assertEqual(order, [('restore', (self.checkpoint, self.root)),
                                 ('activate', self.root, {'i_am_the_only_writer': True})])


class HostedCoreTest(unittest.TestCase):
    """The pieces a Fly Machine adds: restored layout, tailnet child, health relay."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def restored_config(self):
        config = {'blobs_dir': str(self.root / 'blobs'), 'data_dir': str(self.root / 'cluster' / 'data'),
                  'dsn_file': str(self.root / 'runtime.dsn')}
        (self.root / 'postgres.json').write_text(json.dumps(config))
        return config

    def test_restored_layout_moves_cluster_and_bodies_and_keeps_the_socket_beside_data(self):
        self.restored_config()
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        self.assertEqual(plan['paths']['postgres'], str(self.root / 'cluster' / 'data'))
        self.assertEqual(plan['paths']['bodies'], str(self.root / 'blobs'))
        self.assertTrue((self.root / 'cluster' / 'data').is_dir())
        self.assertEqual(core.postgres_socket(plan), self.root / 'cluster')
        argv = core.postgres_argv(plan)
        self.assertEqual(argv[argv.index('-k') + 1], str(self.root / 'cluster'))
        self.assertEqual(argv[argv.index('-D') + 1], str(self.root / 'cluster' / 'data'))

    def test_default_layout_keeps_socket_in_the_data_directory(self):
        plan = core.make_plan(self.root)
        self.assertEqual(core.postgres_socket(plan), self.root / 'postgres')
        with patch.dict(os.environ, {'AGENTOS_POSTGRES_SHARED_BUFFERS': '2GB'}):
            self.assertEqual(core.postgres_argv(plan)[-2:], ['-c', 'shared_buffers=2GB'])
        with patch.dict(os.environ, {'AGENTOS_POSTGRES_SHARED_BUFFERS': '2GB; rm'}):
            with self.assertRaises(ValueError):
                core.postgres_options()

    def test_postgres_starts_with_query_statistics_and_the_measured_settings(self):
        # Ideas 01M5X3D29A and 01M5X3SD6R, measured on the core 2026-10-26.
        argv = core.postgres_argv(core.make_plan(self.root))
        settings = [argv[i + 1] for i, arg in enumerate(argv) if arg == '-c']
        for expected in ('shared_preload_libraries=pg_stat_statements', 'pg_stat_statements.track=top',
                         'work_mem=32MB', 'maintenance_work_mem=256MB', 'random_page_cost=1.1',
                         'jit=off', 'max_wal_size=4GB'):
            self.assertIn(expected, settings)
        self.assertFalse(any(setting.startswith('idle_in_transaction') for setting in settings))

    def test_release_migration_creates_statistics_only_where_preloaded(self):
        from agentos.storage import deploy_state

        class Conn:
            def __init__(self, preloaded):
                self.preloaded, self.statements = preloaded, []

            def execute(self, query, params=None):
                self.statements.append(query)
                return Mock(fetchone=lambda: (self.preloaded,))
        loaded = Conn('pg_stat_statements')
        deploy_state.query_posture(loaded)
        self.assertIn('CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA public', loaded.statements)
        for table in ('agentos.graph_nodes', 'agentos.graph_edges'):
            self.assertIn(f'ALTER TABLE {table} SET (autovacuum_analyze_scale_factor=0.02)', loaded.statements)
        self.assertEqual(loaded.statements[-1],
                         'ANALYZE agentos.graph_nodes, agentos.graph_edges, agentos.journal')
        plain = Conn('')
        deploy_state.query_posture(plain)
        self.assertFalse(any('CREATE EXTENSION' in query for query in plain.statements))

    def test_read_only_login_needs_a_superuser_administration_login(self):
        # Idea 01M5X3SSZ8: only a superuser can give the login BYPASSRLS; any
        # other administration login leaves the database and the state root alone.
        from agentos.storage import deploy_state
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (False,)
        target = self.root / 'readonly.dsn'
        self.assertIsNone(deploy_state.readonly_login(conn, target))
        self.assertEqual(conn.execute.call_count, 1)
        self.assertFalse(target.exists())

    def test_restored_config_cannot_leave_the_root_or_disagree_with_the_plan(self):
        config = self.restored_config()
        plan = core.make_plan(self.root)
        config['data_dir'] = str(self.root.parent / 'elsewhere')
        (self.root / 'postgres.json').write_text(json.dumps(config))
        with self.assertRaises(ValueError):
            core.validate_plan(core.make_plan(self.root))
        with self.assertRaises(ValueError):
            core.validate_plan(plan)

    def test_tailscale_child_is_optional_last_and_alone_receives_the_key(self):
        self.assertEqual([row['name'] for row in core.make_plan(self.root)['children']], list(core.NAMES))
        plan = core.make_plan(self.root, tailscale=True)
        core.validate_plan(plan)
        self.assertEqual([row['name'] for row in plan['children']], [*core.NAMES, 'tailscale'])
        self.assertEqual(plan['children'][-1]['readiness'], 'ack')
        with patch.dict(os.environ, {'AGENTOS_CORE_TAILSCALE': '1'}):
            self.assertEqual(core.make_plan(self.root)['children'][-1]['name'], 'tailscale')
        with patch.dict(os.environ, {'TS_AUTHKEY': 'tskey-secret'}):
            self.assertNotIn('TS_AUTHKEY', core.child_environment(plan, 'serve'))
            self.assertNotIn('TS_AUTHKEY', core.child_environment(plan))
            self.assertEqual(core.child_environment(plan, 'tailscale')['TS_AUTHKEY'], 'tskey-secret')
        plan['children'].insert(0, plan['children'].pop())
        with self.assertRaises(ValueError):
            core.validate_plan(plan)

    def test_tailscale_commands_persist_state_publish_serve_and_never_carry_the_key(self):
        plan = core.make_plan(self.root, tailscale=True)
        with patch.dict(os.environ, {'TS_AUTHKEY': 'tskey-secret', 'AGENTOS_TS_HOSTNAME': 'agentos-core'}):
            commands = core.tailscale_commands(plan)
        self.assertIn('--tun=userspace-networking', commands['daemon'])
        self.assertIn(f'--statedir={self.root / "tailscale"}', commands['daemon'])
        self.assertEqual(commands['up'][-1], '--hostname=agentos-core')
        self.assertEqual(commands['serve'][-3:], ['--bg', '--https=443', 'http://127.0.0.1:4747'])
        self.assertNotIn('tskey-secret', json.dumps(commands))
        with patch.dict(os.environ, {'AGENTOS_TS_HOSTNAME': 'Bad Host'}):
            with self.assertRaises(ValueError):
                core.tailscale_commands(plan)

    def test_tailscale_child_retries_login_then_acks_and_follows_the_daemon(self):
        plan = core.make_plan(self.root, tailscale=True)
        core.validate_plan(plan)
        daemon = Mock()
        daemon.poll.return_value = None
        daemon.wait.return_value = 0
        results = iter([Mock(returncode=1), Mock(returncode=0), Mock(returncode=0)])
        runs = []

        def run(argv, **kwargs):
            runs.append(argv[2] if argv[0] == 'tailscale' else argv[0])
            return next(results)

        code = core.run_tailscale(plan, popen=Mock(return_value=daemon), run=run,
                                  clock=Mock(side_effect=[0, 1, 2]), sleep=lambda _s: None)
        self.assertEqual(runs, ['up', 'up', 'serve'])
        self.assertEqual(code, 1)
        ack = json.loads((self.root / 'core' / 'tailscale-ready.json').read_text())
        self.assertEqual(ack['pid'], os.getpid())
        daemon.poll.return_value = 2
        code = core.run_tailscale(plan, popen=Mock(return_value=daemon),
                                  run=Mock(return_value=Mock(returncode=1)),
                                  clock=Mock(side_effect=[0, 1]), sleep=lambda _s: None)
        self.assertEqual(code, 1)
        daemon.terminate.assert_called_once_with()

    def test_tailscale_login_hands_the_key_over_as_a_private_file_then_removes_it(self):
        plan = core.make_plan(self.root, tailscale=True)
        core.validate_plan(plan)
        daemon = Mock()
        daemon.poll.return_value = None
        daemon.wait.return_value = 0
        seen = []

        def run(argv, **kwargs):
            if argv[2] == 'up':
                key_args = [arg for arg in argv if arg.startswith('--auth-key=')]
                seen.append(key_args)
                path = Path(key_args[0].removeprefix('--auth-key=file:'))
                seen.append((path.read_text(), oct(path.stat().st_mode & 0o777)))
            return Mock(returncode=0)

        with patch.dict(os.environ, {'TS_AUTHKEY': 'tskey-secret'}):
            core.run_tailscale(plan, popen=Mock(return_value=daemon), run=run,
                               clock=Mock(side_effect=[0, 1]), sleep=lambda _s: None)
        self.assertTrue(seen[0][0].startswith('--auth-key=file:'))
        self.assertNotIn('tskey-secret', seen[0][0])
        self.assertEqual(seen[1], ('tskey-secret', '0o600'))
        self.assertFalse((self.root / 'core' / '.tailscale-authkey').exists())

    def test_tailscale_login_without_a_key_passes_no_auth_key(self):
        plan = core.make_plan(self.root, tailscale=True)
        core.validate_plan(plan)
        daemon = Mock()
        daemon.poll.return_value = None
        daemon.wait.return_value = 0
        argvs = []
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TS_AUTHKEY', None)
            core.run_tailscale(plan, popen=Mock(return_value=daemon),
                               run=lambda argv, **kw: argvs.append(argv) or Mock(returncode=0),
                               clock=Mock(side_effect=[0, 1]), sleep=lambda _s: None)
        self.assertFalse(any(arg.startswith('--auth-key') for argv in argvs for arg in argv))

    def test_readiness_status_reports_upstream_code_or_zero(self):
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock(return_value=response)
        self.assertEqual(core.readiness_status(opener), 200)
        opener.assert_called_once_with('http://127.0.0.1:4747/api/v1/readiness', timeout=5)
        from urllib.error import HTTPError
        error = HTTPError('u', 503, 'not ready', {}, None)
        self.addCleanup(error.close)
        self.assertEqual(core.readiness_status(Mock(side_effect=error)), 503)
        self.assertEqual(core.readiness_status(Mock(side_effect=OSError('down'))), 0)

    def test_relay_answers_the_machine_check_from_loopback_readiness(self):
        from urllib.error import HTTPError
        upstream, clock = {'status': 503}, FakeClock()
        relay = core.ReadinessRelay('127.0.0.1', port=0, status=lambda: upstream['status'],
                                    clock=clock, interval=3600, max_age=45)
        relay.start()
        self.addCleanup(relay.close)
        self.assertTrue(relay.primed.wait(5))
        url = f'http://127.0.0.1:{relay.server.server_address[1]}/api/v1/readiness'

        def fetch():
            try:
                with core.urlopen(url, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as exc:
                with exc:
                    return exc.code, json.loads(exc.read())

        # The thread's first probe saw 503: not ready, and the body says why.
        self.assertEqual(fetch(), (503, {'ready': False, 'upstream_status': 503, 'observed_age_seconds': 0.0,
                                         'ready_age_seconds': None, 'max_age_seconds': 45}))
        upstream['status'] = 200
        clock.now = 10.0
        self.assertEqual(relay.probe(), 200)
        self.assertEqual(fetch(), (200, {'ready': True, 'upstream_status': 200, 'observed_age_seconds': 0.0,
                                         'ready_age_seconds': 0.0, 'max_age_seconds': 45}))
        with patch.dict(os.environ, {'FLY_PRIVATE_IP': '', 'AGENTOS_CORE_HEALTH_BIND': ''}):
            self.assertIsNone(core.start_relay())

    def test_relay_check_never_waits_on_serve_and_tolerates_a_short_upstream_stall(self):
        # The handler answers from the last probes: a probe that is still
        # blocked in serve, or a few seconds of 503 (serve's readiness route
        # fails its own 100 ms latency budget during PostgreSQL checkpoints),
        # does not fail the Machine check while a 200 is at most max_age old.
        import threading
        from urllib.error import HTTPError
        upstream, clock, release = {'status': 200}, FakeClock(), threading.Event()
        calls = []

        def status():
            calls.append(clock.now)
            if upstream['status'] == 'hang':
                release.wait(5)
                return 0
            return upstream['status']
        relay = core.ReadinessRelay('127.0.0.1', port=0, status=status, clock=clock, interval=3600, max_age=45)
        relay.start()
        self.addCleanup(relay.close)
        self.addCleanup(release.set)
        self.assertTrue(relay.primed.wait(5))
        url = f'http://127.0.0.1:{relay.server.server_address[1]}/api/v1/readiness'
        self.assertEqual(calls, [0.0])
        upstream['status'] = 'hang'
        blocked = threading.Thread(target=relay.probe, daemon=True)
        blocked.start()
        clock.now = 20.0
        with core.urlopen(url, timeout=1) as response:
            self.assertEqual(json.loads(response.read())['ready_age_seconds'], 20.0)
        release.set()
        blocked.join(5)
        self.assertEqual(relay.answer()[1]['upstream_status'], 0)
        # Short stall: 503s for 15 s after a 200 at t=20 keep the check green.
        upstream['status'] = 200
        clock.now = 20.0
        relay.probe()
        upstream['status'] = 503
        for clock.now in (25.0, 30.0, 35.0):
            relay.probe()
            self.assertEqual(relay.answer()[0], True)
        # Honest: once the last 200 is older than max_age the check fails.
        clock.now = 65.1
        relay.probe()
        with self.assertRaises(HTTPError) as caught:
            core.urlopen(url, timeout=5)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(relay.answer()[1]['ready_age_seconds'], 45.1)
        # Serve gone (0, unreachable) fails the same way; the probe loop is
        # what refreshes the cache, with the short probe timeout.
        self.assertEqual(relay.answer()[1]['upstream_status'], 503)
        self.assertEqual((core.PROBE_INTERVAL, core.PROBE_TIMEOUT, core.READY_MAX_AGE), (5.0, 2.0, 45.0))

    def test_relay_default_probe_uses_the_short_timeout(self):
        probe = Mock(return_value=0)
        relay = core.ReadinessRelay('127.0.0.1', port=0)
        self.addCleanup(relay.server.server_close)
        with patch.object(core, 'readiness_status', probe):
            self.assertEqual(relay.status(), 0)
        probe.assert_called_once_with(timeout=2.0)

    def test_relay_listens_on_every_address_on_a_fly_machine(self):
        # Fly's check connects over the Machine's IPv4 address; a 6PN-only
        # bind answered "connection refused" for 20 hours (2026-10-08).
        made = []
        fake = Mock(side_effect=lambda bind: made.append(bind) or Mock())
        with patch.object(core, 'ReadinessRelay', fake):
            with patch.dict(os.environ, {'FLY_PRIVATE_IP': '2001:db8::2', 'AGENTOS_CORE_HEALTH_BIND': ''}):
                core.start_relay()
            with patch.dict(os.environ, {'FLY_PRIVATE_IP': '2001:db8::2', 'AGENTOS_CORE_HEALTH_BIND': '127.0.0.1'}):
                core.start_relay()
        self.assertEqual(made, ['::', '127.0.0.1'])

    def test_tailscale_state_outside_the_root_survives_emptying_it(self):
        plan = core.make_plan(self.root, tailscale=True)
        core.validate_plan(plan)
        # Its own directory: beside the root it was shared across runs whenever
        # the root fell back to the system temporary directory.
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'tailscale-node'
        legacy = self.root / 'tailscale'
        (legacy / 'tailscaled.state').write_text('node-key')
        (legacy / 'derpmap.cached.json').write_text('{}')
        with patch.dict(os.environ, {'AGENTOS_TAILSCALE_STATE': str(outside)}):
            self.assertIn(f'--statedir={outside}', core.tailscale_commands(plan)['daemon'])
            self.assertEqual(core.adopt_tailscale_state(plan), outside)
            self.assertEqual((outside / 'tailscaled.state').read_text(), 'node-key')
            self.assertEqual(list(legacy.iterdir()), [])
            # An existing node key outside the root is never overwritten.
            (legacy / 'tailscaled.state').write_text('stale')
            core.adopt_tailscale_state(plan)
            self.assertEqual((outside / 'tailscaled.state').read_text(), 'node-key')
            self.assertEqual((legacy / 'tailscaled.state').read_text(), 'stale')
        for bad in ('relative/dir', str(self.root / 'tailscale'), str(self.root)):
            with patch.dict(os.environ, {'AGENTOS_TAILSCALE_STATE': bad}):
                with self.assertRaises(ValueError):
                    core.tailscale_state_dir(plan)
        with patch.dict(os.environ, {'AGENTOS_TAILSCALE_STATE': ''}):
            self.assertEqual(core.adopt_tailscale_state(plan), legacy)

    def test_deploy_child_creates_the_read_only_login_once_per_boot(self):
        # Idea 01M5X3SSZ8: a core release is a new image, not the deploy
        # driver's migration step, so the deploy child creates the login at
        # boot. A failure names only its type and never stops the child.
        from agentos.storage import deploy_state
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        calls = []

        class Stop(Exception):
            pass

        def sleep(_seconds):
            if len(calls) >= 3:
                raise Stop
        with patch.dict(os.environ, {}), \
                patch.object(core, 'provision_readonly_login', side_effect=lambda _plan: calls.append('login')), \
                patch.object(core, 'deploy_tick', side_effect=lambda _plan: calls.append('tick')), \
                patch.object(core.time, 'sleep', side_effect=sleep):
            with self.assertRaises(Stop):
                core.run_child('deploy', plan)
        self.assertEqual(calls, ['login', 'tick', 'tick'])
        output = io.StringIO()
        with redirect_stdout(output), patch.object(
                deploy_state, 'provision_readonly', side_effect=OSError('host=/data password=secret')):
            core.provision_readonly_login(plan)
        self.assertEqual(json.loads(output.getvalue()), {'readonly_login': 'failed', 'error': 'OSError'})

    def test_deploy_tick_skips_without_a_checkout_and_agent_token_seeds_once(self):
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        output = io.StringIO()
        with redirect_stdout(output):
            core.deploy_tick(plan)
        self.assertEqual(json.loads(output.getvalue())['status'], 'skipped')
        with patch.dict(os.environ, {'AGENTOS_AGENT_TOKEN': ' seeded-token '}):
            self.assertTrue(core.seed_agent_token(self.root))
            self.assertFalse(core.seed_agent_token(self.root))
        token = self.root / 'agent-token'
        self.assertEqual(token.read_text(), 'seeded-token\n')
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(core.seed_agent_token(self.root / 'other'))


    def test_fly_api_token_seeds_owner_only_rotates_and_stays_out_of_children(self):
        token = self.root / 'fly-api-token'
        with patch.dict(os.environ, {'AGENTOS_FLY_API_TOKEN': ' first-token '}):
            self.assertTrue(core.seed_fly_api_token(self.root))
            self.assertFalse(core.seed_fly_api_token(self.root))
            plan = core.make_plan(self.root)
            core.validate_plan(plan)
            for child in ('serve', 'worker', 'tailscale', None):
                self.assertNotIn('AGENTOS_FLY_API_TOKEN', core.child_environment(plan, child))
        self.assertEqual(token.read_text(), 'first-token\n')
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, {'AGENTOS_FLY_API_TOKEN': 'rotated-token'}):
            self.assertTrue(core.seed_fly_api_token(self.root))
        self.assertEqual(token.read_text(), 'rotated-token\n')
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(core.seed_fly_api_token(self.root))
        self.assertEqual(token.read_text(), 'rotated-token\n')

if __name__ == '__main__':
    unittest.main()


class WatchdogModuleReuseTest(unittest.TestCase):
    def test_the_watchdog_module_is_loaded_once_per_process(self):
        from agentos import core_supervisor
        core_supervisor._watchdog_module = None
        self.addCleanup(setattr, core_supervisor, "_watchdog_module", None)
        first = core_supervisor.watchdog_module()
        second = core_supervisor.watchdog_module()
        self.assertIs(first, second)
        self.assertTrue(callable(first.run_tick))
        ticks = []
        first.run_tick = lambda state_root: ticks.append(state_root)
        plan = {"state_root": "/tmp/state-a", "paths": {"deploy_checkout": "/tmp/checkout"}}
        core_supervisor.watchdog_tick(plan)
        core_supervisor.watchdog_tick(plan)
        self.assertEqual(ticks, ["/tmp/state-a", "/tmp/state-a"])
        self.assertEqual(first.STATE_ROOT, "/tmp/state-a")


class MemoryGuardTest(unittest.TestCase):
    """The supervisor's /proc memory backstop (Brain OOM kills, 2026-11-14)."""

    MB = 1024 * 1024

    def setUp(self):
        from agentos import core_memory_guard
        self.mg = core_memory_guard
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.proc = Path(temporary.name) / 'proc'
        self.state = Path(temporary.name) / 'state'
        self.proc.mkdir()
        self.state.mkdir()
        self.meminfo(total_mb=8192, available_mb=4096)
        self.now = [0.0]
        self.signals, self.sleeps, self.lines = [], [], []

    def meminfo(self, *, total_mb, available_mb):
        (self.proc / 'meminfo').write_text(
            f'MemTotal: {total_mb * 1024} kB\nMemFree: 1 kB\nMemAvailable: {available_mb * 1024} kB\n')
        (self.proc / 'pressure').mkdir(exist_ok=True)
        (self.proc / 'pressure/memory').write_text(
            'some avg10=12.50 avg60=3.00 avg300=1.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n')

    def process(self, pid, ppid, argv, rss_mb, *, uid=1000, dumps=False, start=100):
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        (folder / 'cmdline').write_bytes(b'\0'.join(part.encode() for part in argv) + b'\0')
        (folder / 'status').write_text(
            f'Name:\t{Path(argv[0]).name}\nState:\tS (sleeping)\nPPid:\t{ppid}\n'
            f'Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nVmRSS:\t{rss_mb * 1024} kB\n'
            f'SigCgt:\t{"0000000000000200" if dumps else "0000000000004000"}\n')
        self.restart(pid, start)

    def restart(self, pid, start):
        fields = ['S'] + ['0'] * 18 + [str(start)] + ['0'] * 10
        (self.proc / str(pid) / 'stat').write_text(f'{pid} (python3 x) ' + ' '.join(fields) + '\n')

    def guard(self, *, on_kill=lambda pid, signum: None):
        def kill(pid, signum):
            self.signals.append((pid, signum))
            on_kill(pid, signum)

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.now[0] += seconds

        return self.mg.MemoryGuard(
            self.state, root_pid=1, uid=1000, proc_root=self.proc, clock=lambda: self.now[0],
            kill=kill, sleep=sleep, emit=self.lines.append, limit_mb=3072)

    def die(self, pid, signum):
        if signum in (signal.SIGTERM, signal.SIGKILL):
            for name in ('status', 'stat', 'cmdline'):
                (self.proc / str(pid) / name).unlink()

    def test_stops_only_the_grandchild_brain_and_records_an_incident(self):
        python = '/usr/bin/python3'
        self.process(10, 1, [python, '-m', 'agentos.core_supervisor', '--child', 'serve'], 600, dumps=True)
        self.process(11, 10, [python, '-B', '-P', '-m', 'agentos', 'brain'], 4200, dumps=True)
        self.process(12, 1, ['postgres', '-D', '/data/agentos/postgres'], 5000)
        self.process(13, 999, [python, '-m', 'agentos', 'brain'], 5000)
        self.process(14, 1, [python, '-m', 'agentos', 'worker'], 5000, uid=0)
        self.process(15, 1, [python, 'tool.py'], 5000)
        stops = self.guard(on_kill=self.die).check()
        self.assertEqual(self.signals, [(11, signal.SIGUSR1), (11, signal.SIGTERM)])
        self.assertEqual(self.sleeps[0], self.mg.DUMP_WAIT_SECONDS)
        self.assertEqual([stop['cause'] for stop in stops], ['rss_over_limit'])
        self.assertEqual(self.lines[0]['event'], 'supervisor.memory_guard_stop')
        self.assertEqual((self.lines[0]['pid'], self.lines[0]['rss_mb'],
                          self.lines[0]['signals']), (11, 4200, ['SIGUSR1', 'SIGTERM']))
        self.assertEqual(self.lines[0]['pressure_avg10'], 12.5)
        rows = [json.loads(line) for line in
                (self.state / 'incidents/spool.jsonl').read_text().splitlines()]
        self.assertEqual([(row['component'], row['cause']) for row in rows],
                         [('memory_guard', 'rss_over_limit')])
        self.assertIn('pid=11', rows[0]['detail'])

    def test_the_margin_lets_the_in_process_ceiling_act_first(self):
        self.process(11, 1, ['/usr/bin/python3', '-m', 'agentos', 'brain'], 3072 + 500)
        self.assertEqual(self.guard().check(), [])
        self.assertEqual(self.signals, [])

    def test_escalates_to_sigkill_without_a_dump_handler_and_rate_limits(self):
        self.process(11, 1, ['/usr/bin/python3', '-m', 'agentos', 'brain'], 3700)
        guard = self.guard()
        guard.check()
        self.assertEqual(self.signals, [(11, signal.SIGTERM), (11, signal.SIGKILL)])
        self.assertGreaterEqual(sum(self.sleeps), self.mg.TERM_WAIT_SECONDS)
        self.now[0] += 30
        guard.check()
        self.assertEqual(len(self.signals), 2)
        self.now[0] += 31
        guard.check()
        self.assertEqual(len(self.signals), 4)

    def test_a_reused_pid_is_never_signalled(self):
        self.process(11, 1, ['/usr/bin/python3', '-m', 'agentos', 'brain'], 4000, dumps=True)
        self.guard(on_kill=lambda pid, signum: self.restart(pid, 999)).check()
        self.assertEqual(self.signals, [(11, signal.SIGUSR1)])

    def test_memory_pressure_stops_the_largest_process_above_the_ceiling(self):
        self.process(10, 1, ['/usr/bin/python3', '-m', 'agentos', 'serve'], 1000)
        self.process(11, 10, ['/usr/bin/python3', '-m', 'agentos', 'brain'], 3200)
        self.assertEqual(self.guard(on_kill=self.die).check(), [])
        self.meminfo(total_mb=8192, available_mb=300)
        stops = self.guard(on_kill=self.die).check()
        self.assertEqual([(stop['pid'], stop['cause']) for stop in stops], [(11, 'memory_pressure')])
        self.process(11, 10, ['/usr/bin/python3', '-m', 'agentos', 'brain'], 3000)
        self.assertEqual(self.guard().check(), [])

    def test_ceiling_reads_policy_with_a_safe_fallback(self):
        from agentos import policy
        self.assertEqual(self.mg.exit_mb(self.state), 3072)
        with patch.object(policy.PolicyStore, 'get_int', return_value=6144):
            self.assertEqual(self.mg.exit_mb(self.state), 6144)
        with patch.object(policy.PolicyStore, 'get_int', side_effect=OSError('unreadable')):
            self.assertEqual(self.mg.exit_mb(self.state), 3072)

    def test_guard_thread_starts_only_where_proc_exists_and_stops_with_the_supervisor(self):
        import threading
        stop = threading.Event()
        self.assertIsNone(self.mg.start_guard(self.state, stop, proc_root=self.state))
        thread = self.mg.start_guard(self.state, stop, proc_root=self.proc, root_pid=1, uid=1000)
        stop.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())

    def test_main_starts_the_guard_on_the_supervisor_stop_event(self):
        from agentos import core_memory_guard
        with tempfile.TemporaryDirectory() as root, \
                patch.object(core, 'Supervisor') as supervisor, patch.object(core.signal, 'signal'), \
                patch.object(core, 'start_relay'), patch.object(core, 'await_boot', return_value='initdb'), \
                patch.object(core_memory_guard, 'start_guard') as start:
            supervisor.return_value.exit_code = 0
            self.assertEqual(core.main(['--state-root', root]), 0)
        start.assert_called_once_with(os.path.abspath(root), supervisor.return_value.stop)
