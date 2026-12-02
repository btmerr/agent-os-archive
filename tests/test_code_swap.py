"""Code-swap releases: classification, the release directory, the operator
command, the supervisor's switch, the shared serve socket, rollback, the
boot rule after an image release and the build-stamp readers.

Everything runs in a disposable directory. The end-to-end proof starts real
child processes of the real supervisor on an ephemeral loopback port; no
database, Fly API or production state is touched.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from unittest import mock

from agentos import code_release, code_swap, core_release, core_supervisor as core, server
from tests.support import wait_until

ROOT = Path(__file__).resolve().parents[1]
OLD, NEW = '1' * 40, '2' * 40
TREE_OLD, TREE_NEW = 'a' * 40, 'b' * 40


def scratch(test):
    directory = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
    test.addCleanup(directory.cleanup)
    return Path(directory.name).resolve()


def fake_release(state_root, commit, tree, *, package=False):
    """A release directory: its stamp, and with ``package`` this checkout's agentos."""
    path = code_swap.releases_dir(state_root) / commit
    path.mkdir(parents=True)
    if package:
        shutil.copytree(ROOT / 'agentos', path / 'agentos',
                        ignore=shutil.ignore_patterns('__pycache__'))
    code_swap.write_json(path / code_swap.STAMP, {'commit': commit, 'tree': tree})
    return {'commit': commit, 'tree': tree, 'path': str(path)}


class ClassificationTest(unittest.TestCase):
    def test_each_image_input_forces_the_image_path(self):
        inputs = ['containers/core/Dockerfile', 'containers/core/entrypoint.sh',
                  'fly.core.toml', 'pyproject.toml',
                  'setup.cfg', 'requirements-dev.txt', 'uv.lock', '.dockerignore', 'Dockerfile',
                  'deploy/Dockerfile.gate', *code_release.SUPERVISOR_MODULES]
        for path in inputs:
            with self.subTest(path=path):
                self.assertEqual(code_release.image_inputs([path, 'agentos/server.py']), [path])

    def test_application_code_schema_web_tools_tests_and_docs_swap(self):
        self.assertEqual(code_release.image_inputs([
            'agentos/server.py', 'agentos/core_release.py', 'agentos/code_release.py',
            'agentos/storage/schema.py', 'agentos/storage/migrations/v40.sql', 'agentos/web/app.js',
            'tools/infra_watchdog.py', 'tests/test_server.py', 'docs/OPERATIONS.md',
            # Other Machines' recipes: the core reads them from a checkout as code.
            'tools/fly-gate/Dockerfile', 'tools/fly-stage1/Dockerfile', 'tools/gate/Dockerfile.gate']), [])

    def test_supervisor_modules_are_exactly_what_the_supervisor_imports_at_start(self):
        program = ('import sys, agentos.core_supervisor, agentos.log_signals, agentos.core_memory_guard;'
                   'print("\\n".join(sorted(m for m in sys.modules if m.split(".")[0] == "agentos")))')
        names = subprocess.run([sys.executable, '-B', '-c', program], cwd=ROOT, text=True,
                               capture_output=True, check=True).stdout.split()
        paths = {'agentos/__init__.py' if name == 'agentos'
                 else name.replace('.', '/') + '.py' for name in names}
        self.assertEqual(paths, set(code_release.SUPERVISOR_MODULES))


class MaterializeTest(unittest.TestCase):
    def setUp(self):
        self.root = scratch(self)
        self.source = self.root / 'source'
        self.state = self.root / 'state'
        self.state.mkdir()
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false']
        self.git = lambda *args: subprocess.run([*git, '-C', str(self.source), *args], check=True,
                                                text=True, capture_output=True).stdout.strip()
        self.source.mkdir()
        self.git('init', '-q')
        (self.source / 'agentos').mkdir()
        (self.source / 'agentos' / '__init__.py').write_text('VALUE = 1\n')
        (self.source / 'run.sh').write_text('#!/bin/sh\n')
        (self.source / 'run.sh').chmod(0o755)
        (self.source / 'link').symlink_to('run.sh')
        (self.source / '.gitignore').write_text('ignored.txt\n')
        (self.source / 'ignored.txt').write_text('tracked though ignored\n')
        self.git('add', '-A')
        self.git('add', '-f', 'ignored.txt')
        self.git('commit', '-qm', 'one')
        self.commit, self.tree = self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD^{tree}')
        self.git_dir = str(self.source / '.git')

    def test_the_release_is_the_exact_gated_tree_read_only_with_its_stamp(self):
        release = code_release.materialize(self.git_dir, self.state, self.commit, self.tree)
        path = Path(release['path'])
        self.assertEqual(path, self.state / 'releases' / self.commit)
        self.assertEqual(code_release.tree_hash(self.git_dir, path), self.tree)
        self.assertEqual(code_swap.read_stamp(path / code_swap.STAMP),
                         {'commit': self.commit, 'tree': self.tree})
        self.assertEqual((path / 'ignored.txt').read_text(), 'tracked though ignored\n')
        self.assertTrue(os.access(path / 'run.sh', os.X_OK))
        self.assertEqual(os.readlink(path / 'link'), 'run.sh')
        self.assertFalse(os.stat(path / 'agentos' / '__init__.py').st_mode & 0o222, 'read-only')
        self.assertFalse(list(path.parent.glob('.stage-*')) + list(path.parent.glob('.index-*')))
        # A second materialization reuses the verified directory.
        inode = path.stat().st_ino
        self.assertEqual(code_release.materialize(self.git_dir, self.state, self.commit, self.tree), release)
        self.assertEqual(path.stat().st_ino, inode)

    def test_a_changed_release_is_detected_and_rebuilt(self):
        release = code_release.materialize(self.git_dir, self.state, self.commit, self.tree)
        path = Path(release['path'])
        code_release._set_writable(path, True)
        (path / 'agentos' / '__init__.py').write_text('VALUE = 2\n')
        (path / 'extra.py').write_text('')
        self.assertNotEqual(code_release.tree_hash(self.git_dir, path), self.tree)
        code_release.materialize(self.git_dir, self.state, self.commit, self.tree)
        self.assertEqual((path / 'agentos' / '__init__.py').read_text(), 'VALUE = 1\n')
        self.assertFalse((path / 'extra.py').exists())
        self.assertEqual(code_release.tree_hash(self.git_dir, path), self.tree)

    def test_a_tree_that_is_not_the_candidates_is_refused(self):
        with self.assertRaisesRegex(code_release.ReleaseError, 'is not the tree of'):
            code_release.materialize(self.git_dir, self.state, self.commit, 'f' * 40)
        self.assertFalse((self.state / 'releases' / self.commit).exists())

    def test_prune_keeps_the_newest_three_and_never_a_protected_release(self):
        releases = []
        for index in range(5):
            release = fake_release(self.state, f'{index}' * 40, TREE_OLD)
            os.utime(Path(release['path']) / code_swap.STAMP, (1000 + index, 1000 + index))
            releases.append(release['path'])
        removed = code_release.prune(self.state, keep=(releases[0],))
        self.assertEqual(sorted(removed), ['1' * 40, '2' * 40])
        self.assertEqual(sorted(p.name for p in (self.state / 'releases').iterdir()),
                         ['0' * 40, '3' * 40, '4' * 40])


def git_repository(path):
    """A disposable repository and a committing helper: commit(files) -> sha."""
    path.mkdir(parents=True)
    base = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false', '-C', str(path)]
    run = lambda *args: subprocess.run([*base, *args], check=True, text=True, capture_output=True).stdout.strip()
    run('init', '-q')

    def commit(files):
        for name, text in files.items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(text)
        run('add', '-A')
        run('commit', '-qm', 'change')
        return run('rev-parse', 'HEAD')
    return run, commit


class ReleaseCommandTest(unittest.TestCase):
    """``python3 -m agentos.code_swap release|rollback`` against a stand-in supervisor."""

    def setUp(self):
        self.root = scratch(self)
        self.state = self.root / 'state'
        (self.state / 'core').mkdir(parents=True)
        self.run, commit = git_repository(self.state / code_swap.SOURCE)
        self.commit = commit
        self.image = commit({'agentos/__init__.py': '', 'agentos/server.py': 'A = 1\n'})
        self.app = commit({'agentos/server.py': 'A = 2\n'})
        self.infra = commit({'fly.core.toml': 'app = "x"\n'})
        stamp = self.root / 'image' / code_swap.STAMP
        stamp.parent.mkdir()
        stamp.write_text(json.dumps({'commit': self.image, 'tree': self.run('rev-parse', f'{self.image}^{{tree}}')}))
        self.enterContext(mock.patch.dict(os.environ, {code_swap.BUILD_STAMP_ENV: str(stamp)}))
        os.environ.pop(code_swap.IMAGE_STAMP_ENV, None)
        self.versions = {'live': [36, 37], 'release': [36, 37]}
        self.enterContext(mock.patch.object(code_release, 'smoke'))
        self.enterContext(mock.patch.object(code_release, 'schema_versions', side_effect=lambda python, code: (
            self.versions['release'] if str(code).startswith(str(self.state / 'releases')) else self.versions['live'])))
        self.migrate = self.enterContext(mock.patch.object(code_release, 'migrate'))
        code_swap.write_json(self.state / 'core' / code_swap.CAPABILITY, {'pid': os.getpid(), 'code_swap': True})
        attestation = self.state / 'continuous-deploy.json'
        attestation.write_text(json.dumps({'schema': 1, 'deployed_commit': self.image,
                                           'fly_core': {'deployed_commit': self.image, 'image_digest': 'd'}}))
        attestation.chmod(0o600)
        self.seen = []

    def supervisor(self, outcome='healthy'):
        """Answer one swap request the way core_supervisor._control does."""
        control = self.state / 'core'

        def answer():
            try:
                message = wait_until(lambda: code_swap.read_json(control / 'request.json'),
                                     timeout=30, interval=0.05, describe='no swap request')
            except AssertionError:
                return  # a release refused before the switch sends no request
            self.seen.append((message, (self.state / code_release.PENDING_NAME).exists()))
            (control / 'request.json').unlink()
            code_swap.write_json(control / 'response.json', {
                'id': message['id'], 'error': None, 'verdict': {'outcome': outcome}})
        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)

    def test_a_commit_that_changes_an_image_input_is_refused_before_anything_changes(self):
        with self.assertRaisesRegex(code_release.ReleaseError, 'needs an image release.*fly.core.toml'):
            code_release.release(self.state, self.infra)
        self.assertFalse((self.state / 'releases' / self.infra).exists())
        self.assertFalse((self.state / 'core' / 'request.json').exists())

    def test_a_verifier_the_pinned_check_image_lacks_is_refused_before_anything_changes(self):
        verifier = self.commit({'agentos/runner/fly_verify.py': 'PROBE = 1\n'})
        # The fixture's history is linear; only the check-image refusal is under test.
        self.enterContext(mock.patch.object(code_release, 'image_inputs', return_value=[]))
        pinned = 'registry.fly.io/agentos-exec:worker-{}@sha256:' + 'a' * 64
        cases = {
            # The check cell would run an older verifier than the core expects.
            (pinned.format(self.app[:12]), verifier): 'rebuilds the check-cell image.*fly_verify',
            # An untagged pin cannot show its verifier matches.
            ('registry.fly.io/agentos-check-cell@sha256:' + 'b' * 64, self.app): 'no worker-<commit> tag',
        }
        for (image, commit), refusal in cases.items():
            with self.subTest(refusal), mock.patch.dict(os.environ, {'AGENTOS_FLY_CHECK_IMAGE': image}):
                with self.assertRaisesRegex(code_release.ReleaseError, refusal):
                    code_release.release(self.state, commit)
                self.assertFalse((self.state / 'releases' / commit).exists())
                self.assertFalse((self.state / 'core' / 'request.json').exists())
        # A pin built from the same verifier source lets the swap through.
        self.supervisor()
        with mock.patch.dict(os.environ, {'AGENTOS_FLY_CHECK_IMAGE': pinned.format(verifier[:12])}):
            self.assertEqual(code_release.release(self.state, verifier)['verdict']['outcome'], 'healthy')

    def test_release_builds_migrates_new_schema_then_switches_and_records_the_commit(self):
        self.versions['release'] = [36, 37, 38]
        self.supervisor()
        result = code_release.release(self.state, self.app[:12])
        path = str(self.state / 'releases' / self.app)
        self.assertEqual((result['commit'], result['path'], result['verdict']['outcome']),
                         (self.app, path, 'healthy'))
        self.assertEqual(result['applied_schema_versions'], [38])
        self.migrate.assert_called_once()
        self.assertEqual(self.migrate.call_args.args[2]['path'], path)
        [(message, pending)] = self.seen
        self.assertEqual((message['action'], message['commit'], message['path'],
                          message['applied_schema_versions']), ('swap', self.app, path, [38]))
        self.assertTrue(pending, 'deliveries wait while the switch runs')
        self.assertFalse((self.state / code_release.PENDING_NAME).exists())
        attestation = self.state / 'continuous-deploy.json'
        data = json.loads(attestation.read_text())
        self.assertEqual((data['deployed_commit'], data['fly_core']['deployed_commit'],
                          data['fly_core']['code_swap']['path'], data['fly_core']['image_digest']),
                         (self.app, self.app, path, 'd'))
        self.assertEqual(attestation.stat().st_mode & 0o777, 0o600)

    def answers(self, *replies):
        """Answer each request in turn with ``{error, verdict}``; record what was asked."""
        control = self.state / 'core'

        def answer():
            for reply in replies:
                try:
                    message = wait_until(lambda: code_swap.read_json(control / 'request.json'),
                                         timeout=30, interval=0.05, describe='no request')
                except AssertionError:
                    return
                self.seen.append((message['action'], self.migrate.call_count))
                (control / 'request.json').unlink()
                code_swap.write_json(control / 'response.json', {'id': message['id'], **reply})
        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)

    def test_a_schema_step_waits_for_a_supervisor_that_can_switch(self):
        # A release applied a schema version while the worker restarted in a
        # loop. The switch was refused, the code that stayed could not open
        # the new schema, and the core was down (2026-11-29).
        capability = self.state / 'core' / code_swap.CAPABILITY
        code_swap.write_json(capability, {'pid': os.getpid(), 'code_swap': True, 'probe': True})
        self.versions['release'] = [36, 37, 38]
        self.answers({'error': 'supervisor busy: worker is restarting'})
        with self.assertRaisesRegex(code_release.ReleaseError, 'supervisor busy: worker is restarting'):
            code_release.release(self.state, self.app)
        self.migrate.assert_not_called()
        self.assertEqual(self.seen, [('probe', 0)])
        self.assertFalse((self.state / code_release.PENDING_NAME).exists())
        self.assertEqual(json.loads((self.state / 'continuous-deploy.json').read_text())['deployed_commit'],
                         self.image)

    def test_a_ready_supervisor_is_asked_then_the_schema_step_and_the_switch_run(self):
        capability = self.state / 'core' / code_swap.CAPABILITY
        code_swap.write_json(capability, {'pid': os.getpid(), 'code_swap': True, 'probe': True})
        self.versions['release'] = [36, 37, 38]
        self.answers({'error': None}, {'error': None, 'verdict': {'outcome': 'healthy'}})
        result = code_release.release(self.state, self.app)
        self.assertEqual((result['verdict']['outcome'], result['applied_schema_versions']), ('healthy', [38]))
        self.assertEqual(self.seen, [('probe', 0), ('swap', 1)])

    def test_a_release_without_a_schema_step_sends_no_probe(self):
        capability = self.state / 'core' / code_swap.CAPABILITY
        code_swap.write_json(capability, {'pid': os.getpid(), 'code_swap': True, 'probe': True})
        self.answers({'error': None, 'verdict': {'outcome': 'healthy'}})
        code_release.release(self.state, self.app)
        self.assertEqual(self.seen, [('swap', 0)])

    def test_no_new_schema_versions_means_no_migration(self):
        self.supervisor()
        self.assertEqual(code_release.release(self.state, self.app)['applied_schema_versions'], [])
        self.migrate.assert_not_called()

    def test_a_failed_switch_records_nothing_and_exits_non_zero(self):
        self.supervisor('restored')
        with mock.patch('sys.stdout'):
            self.assertEqual(code_release.main(['--state-root', str(self.state), 'release', self.app]), 2)
        self.assertEqual(json.loads((self.state / 'continuous-deploy.json').read_text())['deployed_commit'],
                         self.image)

    def test_without_a_swapping_supervisor_the_release_is_refused(self):
        (self.state / 'core' / code_swap.CAPABILITY).unlink()
        with self.assertRaisesRegex(code_release.ReleaseError, 'no running supervisor'):
            code_release.release(self.state, self.app)
        self.assertFalse((self.state / code_release.PENDING_NAME).exists())

    def test_rollback_returns_to_the_previous_code_and_guards_applied_schema(self):
        tree = self.run('rev-parse', f'{self.app}^{{tree}}')
        release = fake_release(self.state, self.app, tree)
        code_swap.write_live(self.state, release, previous=None, applied=[38])
        with self.assertRaisesRegex(code_release.ReleaseError, 'applied schema versions'):
            code_release.rollback(self.state)
        self.supervisor()
        result = code_release.rollback(self.state, force=True)
        [(message, _pending)] = self.seen
        self.assertTrue(message['image'], 'the first swap rolls back to the image code')
        self.assertEqual(result['verdict']['outcome'], 'healthy')
        self.assertEqual(json.loads((self.state / 'continuous-deploy.json').read_text())['deployed_commit'],
                         self.image)

    def test_status_names_what_runs_and_root_is_refused(self):
        self.assertEqual(code_release.status(self.state)['runs'], 'image')
        with mock.patch.object(os, 'geteuid', return_value=0), mock.patch('sys.stdout'):
            self.assertEqual(code_release.main(['--state-root', str(self.state), 'status']), 4)


class BootRuleTest(unittest.TestCase):
    """Which code a booting supervisor runs after an image release."""

    def setUp(self):
        self.root = scratch(self)
        self.state = self.root / 'state'
        self.run, commit = git_repository(self.state / code_swap.SOURCE)
        self.a = commit({'agentos/one.py': '1'})
        self.b = commit({'agentos/one.py': '2'})
        self.c = commit({'agentos/one.py': '3'})
        self.releases = {sha: fake_release(self.state, sha, TREE_OLD) for sha in (self.b, self.c)}

    def boot(self, image, record, swapped_onto):
        code_swap.write_json(self.state / 'releases' / code_swap.LIVE, {
            'schema': code_swap.LIVE_SCHEMA, **self.releases[record], 'image': swapped_onto})
        return code_swap.boot_release(self.state, {'commit': image, 'tree': TREE_OLD})

    def test_a_restart_on_the_same_image_keeps_the_swapped_release(self):
        self.assertEqual(self.boot(self.a, self.b, self.a), self.releases[self.b])
        self.assertEqual((self.state / 'releases' / code_swap.LIVE_PATH).read_text().strip(),
                         self.releases[self.b]['path'])

    def test_an_image_from_the_same_or_newer_code_runs_its_own_code(self):
        self.assertIsNone(self.boot(self.b, self.b, self.a), 'same commit as the release')
        self.assertIsNone(self.boot(self.c, self.b, self.a), 'newer than the release')
        self.assertFalse((self.state / 'releases' / code_swap.LIVE_PATH).exists())

    def test_a_newer_swapped_release_outranks_an_older_image(self):
        self.assertEqual(self.boot(self.a, self.c, self.b), self.releases[self.c])

    def test_without_the_source_repository_only_the_same_image_keeps_a_release(self):
        shutil.rmtree(self.state / code_swap.SOURCE)
        self.assertIsNone(self.boot(self.a, self.c, self.b))
        self.assertEqual(self.boot(self.b, self.c, self.b), self.releases[self.c])


class FakeProcess:
    def __init__(self, name, pid, env):
        self.name, self.pid, self.env, self.code = name, pid, env, None

    def poll(self):
        return self.code


class SwitchTest(unittest.TestCase):
    """The supervisor's switch over fake children."""

    def setUp(self):
        # Children of the image's code get no PYTHONPATH from the switch.
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('PYTHONPATH', None)
        self.root = scratch(self)
        self.plan = core.make_plan(self.root)
        core.validate_plan(self.plan)
        self.now = [0.0]
        self.events, self.processes, self.recorded = [], [], []
        self.unready = lambda process: False
        self.status = 200
        clock = lambda: self.now[0]

        def sleep(seconds):
            self.now[0] += seconds

        self.supervisor = core.Supervisor(
            self.plan, popen=self.spawn, probe=lambda child, process, plan: not self.unready(process),
            clock=clock, sleep=sleep, terminate=self.terminate, drain=self.drain,
            record=lambda event, **fields: self.recorded.append((event, fields)),
            health=lambda: self.status)
        self.supervisor.listener = SimpleNamespace(fileno=lambda: 7)
        self.supervisor.start_all()
        self.events.clear()
        self.release = fake_release(self.root, NEW, TREE_NEW)

    def spawn(self, argv, **kwargs):
        process = FakeProcess(argv[-1], 100 + len(self.processes), kwargs['env'])
        process.kwargs = kwargs
        self.processes.append(process)
        self.events.append(('start', process.name))
        return process

    def terminate(self, process):
        self.events.append(('stop', process.name))
        process.code = -signal.SIGTERM

    def drain(self, process):
        self.events.append(('drain', process.name))
        process.code = 0

    def swap(self, **extra):
        message = {'id': 'swap-1', 'action': 'swap', 'pid': 1, 'path': self.release['path'],
                   'commit': NEW, 'tree': TREE_NEW, **extra}
        core.write_json(self.root / 'core' / 'request.json', message)
        self.supervisor._control()
        return json.loads((self.root / 'core' / 'response.json').read_text())

    def test_application_children_switch_in_order_and_postgres_is_untouched(self):
        postgres, old_serve = self.supervisor.running['postgres'], self.supervisor.running['serve']
        response = self.swap()
        self.assertEqual(self.events, [
            ('start', 'serve'), ('drain', 'serve'), ('stop', 'worker'), ('start', 'worker'),
            ('stop', 'watchdog'), ('start', 'watchdog'), ('stop', 'deploy'), ('start', 'deploy')])
        self.assertIs(self.supervisor.running['postgres'], postgres)
        self.assertIsNone(postgres.poll())
        new = {name: self.supervisor.running[name] for name in code_swap.APPLICATION}
        for name, process in new.items():
            self.assertEqual(process.env['PYTHONPATH'], self.release['path'], name)
            self.assertEqual(process.env[code_swap.BUILD_STAMP_ENV],
                             str(Path(self.release['path']) / code_swap.STAMP))
        serve = new['serve']
        self.assertEqual(serve.env[code_swap.LISTEN_FD_ENV], '7')
        self.assertEqual(serve.env[code_swap.PREDECESSOR_ENV], str(old_serve.pid))
        self.assertEqual(serve.kwargs['pass_fds'], (7,))
        self.assertNotIn('PYTHONPATH', postgres.env)
        verdict = response['verdict']
        self.assertEqual((verdict['outcome'], verdict['candidate'], verdict['rollback']),
                         ('healthy', NEW, {'taken': False}))
        self.assertEqual(code_swap.read_json(self.root / 'releases' / code_swap.VERDICT)['id'], 'swap-1')
        live = code_swap.read_json(self.root / 'releases' / code_swap.LIVE)
        self.assertEqual((live['commit'], live['path'], live['previous']), (NEW, self.release['path'], None))
        self.assertEqual((self.root / 'releases' / code_swap.LIVE_PATH).read_text().strip(),
                         self.release['path'])
        self.assertEqual(self.supervisor.release, {'commit': NEW, 'tree': TREE_NEW,
                                                   'path': self.release['path']})
        # A later crash restart stays on the release.
        self.supervisor._restart(self.supervisor.child('worker'))
        self.assertEqual(self.supervisor.running['worker'].env['PYTHONPATH'], self.release['path'])

    def test_a_new_serve_that_never_becomes_ready_leaves_the_old_one_serving(self):
        old_serve = self.supervisor.running['serve']
        self.unready = lambda process: process.env.get('PYTHONPATH') == self.release['path']
        verdict = self.swap()['verdict']
        self.assertEqual(self.events, [('start', 'serve'), ('stop', 'serve')])
        self.assertIs(self.supervisor.running['serve'], old_serve)
        self.assertEqual((verdict['outcome'], verdict['rollback']['status']), ('restored', 'restored'))
        self.assertIn('serve did not become ready', verdict['detail'])
        self.assertIsNone(self.supervisor.release)
        self.assertFalse((self.root / 'releases' / code_swap.LIVE).exists())

    def test_a_failed_readiness_switches_back_the_same_way(self):
        self.unready = lambda process: (process.name == 'worker'
                                        and process.env.get('PYTHONPATH') == self.release['path'])
        verdict = self.swap()['verdict']
        self.assertEqual(self.events, [
            ('start', 'serve'), ('drain', 'serve'), ('stop', 'worker'), ('start', 'worker'),
            ('start', 'serve'), ('drain', 'serve'), ('stop', 'worker'), ('start', 'worker')])
        for name in ('serve', 'worker', 'watchdog', 'deploy'):
            self.assertNotIn('PYTHONPATH', self.supervisor.running[name].env, name)
        self.assertEqual(verdict['outcome'], 'restored')
        self.assertEqual(verdict['rollback']['to'], None)
        self.assertIn('worker did not become ready', verdict['detail'])

    def test_failed_health_after_the_switch_moves_every_child_back(self):
        self.status = 503
        verdict = self.swap()['verdict']
        self.assertEqual(verdict['outcome'], 'rollback_failed', 'still 503 on the previous code')
        self.status = 503
        self.assertEqual([event for event in self.events if event[0] == 'start'],
                         [('start', name) for name in code_swap.APPLICATION] * 2)
        self.assertIn('did not answer 200', verdict['detail'])

    def test_a_release_that_migrated_the_schema_is_held_not_switched_back(self):
        self.status = 503
        verdict = self.swap(applied_schema_versions=[41])['verdict']
        self.assertEqual(verdict['outcome'], 'held')
        self.assertEqual(verdict['rollback'], {'taken': False})
        self.assertEqual(len([event for event in self.events if event[0] == 'start']), 4)
        self.assertEqual(code_swap.read_json(self.root / 'releases' / code_swap.LIVE)['commit'], NEW)

    def test_a_release_that_does_not_match_its_stamp_is_refused_before_anything_moves(self):
        response = self.swap(tree=TREE_OLD)
        self.assertIn('does not match its stamp', response['error'])
        self.assertEqual(self.events, [])

    def test_the_switch_back_from_one_release_to_another_records_the_previous(self):
        self.swap()
        newer = fake_release(self.root, '3' * 40, TREE_OLD)
        self.release = newer
        message = {'id': 'swap-2', 'action': 'swap', 'pid': 1, 'path': newer['path'],
                   'commit': '3' * 40, 'tree': TREE_OLD}
        core.write_json(self.root / 'core' / 'request.json', message)
        self.supervisor._control()
        live = code_swap.read_json(self.root / 'releases' / code_swap.LIVE)
        self.assertEqual((live['commit'], live['previous']['commit']), ('3' * 40, NEW))


    def test_switching_back_to_the_image_code_clears_the_live_record(self):
        self.swap()
        core.write_json(self.root / 'core' / 'request.json', {'id': 'img', 'action': 'swap', 'pid': 1,
                                                              'image': True})
        self.supervisor._control()
        verdict = json.loads((self.root / 'core' / 'response.json').read_text())['verdict']
        self.assertEqual((verdict['outcome'], verdict['path']), ('healthy', None))
        for name in code_swap.APPLICATION:
            self.assertNotIn('PYTHONPATH', self.supervisor.running[name].env, name)
        self.assertFalse((self.root / 'releases' / code_swap.LIVE).exists())
        self.assertFalse((self.root / 'releases' / code_swap.LIVE_PATH).exists())


class BootAndStampTest(unittest.TestCase):
    def setUp(self):
        self.root = scratch(self)
        self.image_stamp = self.root / 'image' / code_swap.STAMP
        self.image_stamp.parent.mkdir()
        self.image_stamp.write_text(json.dumps({'commit': OLD, 'tree': TREE_OLD}))
        patcher = mock.patch.dict(os.environ, {code_swap.BUILD_STAMP_ENV: str(self.image_stamp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(code_swap.IMAGE_STAMP_ENV, None)

    def test_boot_runs_the_live_release_only_on_the_image_it_was_swapped_onto(self):
        release = fake_release(self.root, NEW, TREE_NEW)
        code_swap.write_live(self.root, release, previous=None)
        self.assertEqual(code_swap.boot_release(self.root), release)
        self.assertEqual((self.root / 'releases' / code_swap.LIVE_PATH).read_text().strip(), release['path'])
        # A newer image (the next image release) starts on its own code.
        self.image_stamp.write_text(json.dumps({'commit': '4' * 40, 'tree': TREE_OLD}))
        self.assertIsNone(code_swap.boot_release(self.root))
        self.assertFalse((self.root / 'releases' / code_swap.LIVE_PATH).exists())
        # A rollback to the image it was swapped onto resumes the release.
        self.image_stamp.write_text(json.dumps({'commit': OLD, 'tree': TREE_OLD}))
        self.assertEqual(code_swap.boot_release(self.root), release)
        # A damaged release falls back to the image's code.
        (Path(release['path']) / code_swap.STAMP).write_text('{}')
        self.assertIsNone(code_swap.boot_release(self.root))

    def test_build_stamp_readers_report_the_swapped_commit(self):
        release = fake_release(self.root, NEW, TREE_NEW, package=True)
        # serve's identity: a hosted checkout has no git, so it reads its own stamp.
        build = server._image_build(Path(release['path']), None)
        self.assertEqual((build['commit'], build['tree'], build['exact']), (NEW, TREE_NEW, True))
        self.assertEqual(core_release.build_stamp(Path(release['path']) / code_swap.STAMP),
                         {'commit': NEW, 'tree': TREE_NEW})
        # The releaser and serve on the release read it through the child environment.
        env = {**os.environ, **code_swap.release_env(release)}
        program = ('import agentos, agentos.core_release as r, agentos.code_swap as c;'
                   'print(agentos.__file__); print(r.build_stamp()["commit"]); print(c.image_stamp_path())')
        lines = subprocess.run([sys.executable, '-B', '-P', '-c', program], env=env, cwd=self.root,
                               text=True, capture_output=True, check=True).stdout.split()
        self.assertEqual(lines, [str(Path(release['path']) / 'agentos' / '__init__.py'), NEW,
                                 str(self.image_stamp)])
        self.assertEqual(code_swap.release_env(None), {})


CHILD = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
name = sys.argv[1]
import agentos, agentos.code_swap as cs
ack = Path(os.environ['AGENTOS_STATE_ROOT']) / 'core' / f'{name}-ready.json'
if name != 'serve':
    cs.write_json(ack, {'pid': os.getpid(), 'agentos': agentos.__file__})
    while True:
        time.sleep(1)
listener = cs.inherited_listener()

class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        if self.path.startswith('/slow'):
            time.sleep(float(self.path.split('=')[1]))
        body = json.dumps({'pid': os.getpid(), 'agentos': agentos.__file__}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

server = cs.http_server(('127.0.0.1', 0), Handler, listener)
server.daemon_threads, server.block_on_close = False, True
try:
    server.serve_forever()
finally:
    server.server_close()
'''


def get(port, path='/', timeout=10.0):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request('GET', path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class EndToEndTest(unittest.TestCase):
    """The real supervisor, real child processes and one shared socket."""

    def test_switch_keeps_postgres_and_every_connection(self):
        # The image's code: what children import before the switch.
        self.enterContext(mock.patch.dict(os.environ, {'PYTHONPATH': str(ROOT)}))
        root = scratch(self)
        plan = core.make_plan(root / 'state')
        core.validate_plan(plan)
        script = root / 'child.py'
        script.write_text(CHILD)
        for row in plan['children']:
            row['argv'] = (sys.executable, '-B', '-P', str(script), row['name'])
        release = fake_release(plan['state_root'], NEW, TREE_NEW, package=True)
        control = Path(plan['paths']['control'])
        port = []

        def listen(_port):
            sock = code_swap.bind_listener(0)
            port.append(sock.getsockname()[1])
            return sock

        def probe(child, process, plan):
            if child.name == 'serve':
                try:
                    return get(port[0], timeout=2)[0] == 200
                except OSError:
                    return False
            return (code_swap.read_json(control / f'{child.name}-ready.json') or {}).get('pid') == process.pid

        def health():
            try:
                return get(port[0], timeout=2)[0]
            except OSError:
                return 0

        supervisor = core.Supervisor(plan, probe=probe, listen=listen, health=health, record=lambda *a, **k: None,
                                     drain=lambda process: code_swap.drain_process(process, seconds=20))
        runner = threading.Thread(target=supervisor.run, daemon=True)
        runner.start()
        self.addCleanup(runner.join, 60)
        self.addCleanup(supervisor.stop.set)
        wait_until(lambda: len(supervisor.running) == 5 and (control / 'deploy-ready.json').exists(),
                   interval=0.1, describe='children did not start')
        postgres = supervisor.running['postgres']
        _, before = get(port[0])
        self.assertEqual(Path(before['agentos']).parent.parent, ROOT)
        slow, answers, failures, done = [], [], [], threading.Event()
        threading.Thread(target=lambda: slow.append(get(port[0], '/slow?seconds=3')), daemon=True).start()
        time.sleep(0.5)  # accepted by the old serve before the switch begins

        def keep_connecting():
            while not done.is_set():
                try:
                    answers.append(get(port[0]))
                except OSError as exc:
                    failures.append(repr(exc))
                time.sleep(0.05)

        connector = threading.Thread(target=keep_connecting, daemon=True)
        connector.start()
        core.write_json(control / 'request.json', {
            'id': 'e2e', 'action': 'swap', 'pid': os.getpid(), 'path': release['path'],
            'commit': NEW, 'tree': TREE_NEW})
        def answered():
            response = code_swap.read_json(control / 'response.json') or {}
            return response if response.get('id') == 'e2e' else None
        response = wait_until(answered, interval=0.2, describe='no swap response')
        done.set()
        connector.join(15)
        self.assertEqual(response['verdict']['outcome'], 'healthy', response)
        self.assertIs(supervisor.running['postgres'], postgres)
        self.assertIsNone(postgres.poll(), 'PostgreSQL never restarted')
        self.assertEqual(slow, [(200, before)], 'the in-flight request finished on the old serve')
        self.assertEqual(failures, [], 'no connection was refused during the switch')
        release_package = str(Path(release['path']) / 'agentos' / '__init__.py')
        self.assertIn(release_package, {body['agentos'] for _, body in answers})
        _, after = get(port[0])
        self.assertNotEqual(after['pid'], before['pid'])
        self.assertEqual(after['agentos'], release_package)
        for name in ('worker', 'watchdog', 'deploy'):
            self.assertEqual(code_swap.read_json(control / f'{name}-ready.json')['agentos'], release_package)
        print(json.dumps({'postgres_pid': postgres.pid, 'serve_pid': [before['pid'], after['pid']],
                          'answers_during_switch': len(answers), 'refused': len(failures)}))


if __name__ == '__main__':
    unittest.main()


class OtherMachineInputsTest(unittest.TestCase):
    def test_other_machines_images_and_configs_do_not_block_a_core_swap(self):
        from agentos.code_release import image_inputs
        self.assertEqual(image_inputs(["containers/db/Dockerfile", "containers/db/entrypoint.sh",
                                       "containers/worker/Dockerfile", "fly.db.toml", "fly.exec.toml",
                                       "fly.gate.toml", "agentos/server.py"]), [])
        self.assertEqual(image_inputs(["containers/core/Dockerfile", "fly.core.toml", "pyproject.toml",
                                       "agentos/core_supervisor.py"]),
                         ["agentos/core_supervisor.py", "containers/core/Dockerfile", "fly.core.toml",
                          "pyproject.toml"])
