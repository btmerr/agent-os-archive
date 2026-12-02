"""Scanner readiness through synthetic host observations; no network or database."""

import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agentos.runner import remote
from agentos.security_scanners import ADAPTERS


def scanner_rows(**overrides):
    rows = []
    for name in remote.required_security_scanners():
        row = dict(scanner=name, installed=True, version=f'{name} 1.2.3', status='ready')
        row.update(overrides.get(name, {}))
        rows.append(row)
    return rows


class SecurityScannerReadinessTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.host = remote.RemoteHost('studio', 'runner@studio', '/srv/repo', ('codex',))
        self.build = dict(engine='codex', writable_paths=['app.py'])
        self.write_hosts(self.host)
        self.rows = scanner_rows()
        self.calls = []

    def write_hosts(self, *hosts):
        (self.root / 'hosts.json').write_text(json.dumps({'hosts': [h.to_dict() for h in hosts]}))
        identity = remote.hosts_registry_identity(hosts)
        self.bindings = {(h.name, 'codex', identity): 'synthetic-launch-binding' for h in hosts}

    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        command = shlex.split(argv[-1])
        if command == remote.probe_command(self.host):
            output = f'1000\ngit 2.0\n{"a" * 40}\n{remote.LAUNCHER_PROTOCOL_VERSION}\n'
        elif command[:2] == ['/bin/sh', '-lc']:
            self.assertEqual(shlex.split(command[2])[-2], remote.SCANNER_PROBE_PROGRAM)
            self.assertIn('cd /srv/repo', command[2])
            output = 'origin\n' + 'a' * 40 + '\n1.0\n' + json.dumps(self.rows) + '\n'
        else:
            self.assertEqual(command, ['codex', '--version'])
            output = 'codex 1.0\n'
        return subprocess.CompletedProcess(argv, 0, output, '')

    def diagnose(self, **kwargs):
        return remote.diagnose_hosts(self.root, remote.SSHTransport(runner=self.runner),
            now=1000, bindings=self.bindings, build=self.build, **kwargs)

    def test_integrated_ready_host_reports_scanner_identity_installation_and_version(self):
        report = self.diagnose()
        self.assertEqual(report['status'], 'healthy')
        host = report['hosts'][0]
        self.assertEqual(host['name'], 'studio')
        self.assertTrue(host['build_readiness']['ready'])
        self.assertEqual(host['build_readiness']['required_scanners'], ['bandit', 'scancode', 'semgrep'])
        self.assertEqual({row['scanner'] for row in host['scanners']},
                         {a.tool for adapters in ADAPTERS.values() for a in adapters})
        for row in host['scanners']:
            self.assertIs(row['installed'], True)
            self.assertEqual(row['version'], f"{row['scanner']} 1.2.3")
        self.assertEqual(len(self.calls), 3)  # host, clone + scanners, engine

    def test_required_absence_rejects_build_and_names_host_and_scanner(self):
        self.rows = scanner_rows(bandit=dict(installed=False, version=None, status='missing'))
        report = self.diagnose()
        self.assertEqual(report['status'], 'degraded')
        readiness = report['hosts'][0]['build_readiness']
        self.assertFalse(readiness['ready'])
        self.assertEqual(readiness['reasons'], ['host studio: scanner bandit missing'])

    def test_unrelated_absence_does_not_reject_an_eligible_build(self):
        self.rows = scanner_rows(hadolint=dict(installed=False, version=None, status='missing'))
        host = self.diagnose()['hosts'][0]
        self.assertTrue(host['build_readiness']['ready'])
        missing = next(row for row in host['scanners'] if row['scanner'] == 'hadolint')
        self.assertIs(missing['installed'], False)
        self.assertIsNone(missing['version'])

    def test_unreachable_host_has_unavailable_evidence_and_cannot_qualify(self):
        unreachable = remote.SSHTransport(runner=lambda argv, **kw:
            subprocess.CompletedProcess(argv, 255, '', 'connection refused'))
        host = remote.diagnose_hosts(self.root, unreachable, build=self.build,
                                    bindings=self.bindings)['hosts'][0]
        self.assertEqual(host['status'], 'unreachable')
        self.assertFalse(host['build_readiness']['ready'])
        self.assertIn('host studio: scanner bandit unavailable', host['build_readiness']['reasons'])
        for row in host['scanners']:
            self.assertEqual(row['status'], 'unavailable')
            self.assertIsNone(row['installed'])
            self.assertIsNone(row['version'])

    def test_failed_probe_is_installed_but_not_ready(self):
        self.rows = scanner_rows(semgrep=dict(status='failed', version=None, reason='TimeoutError'))
        host = self.diagnose()['hosts'][0]
        semgrep = next(row for row in host['scanners'] if row['scanner'] == 'semgrep')
        self.assertIs(semgrep['installed'], True)
        self.assertEqual(semgrep['status'], 'failed')
        self.assertFalse(host['build_readiness']['ready'])
        self.assertIn('scanner semgrep failed', ' '.join(host['build_readiness']['reasons']))

    def test_malformed_or_partial_observations_cannot_claim_absence_or_readiness(self):
        samples = [None, {}, [None], [{'scanner': 'bandit', 'status': 'ready', 'installed': True}],
                   scanner_rows(bandit=dict(installed=False)), scanner_rows(bandit=dict(version=''))]
        for sample in samples:
            with self.subTest(sample=sample):
                self.rows = sample
                host = self.diagnose()['hosts'][0]
                self.assertFalse(host['build_readiness']['ready'])
                row = next(row for row in host['scanners'] if row['scanner'] == 'bandit')
                self.assertEqual(row['status'], 'unavailable')
                self.assertIsNone(row['installed'])

    def test_no_transport_does_not_reuse_engine_binding_as_scanner_evidence(self):
        host = remote.diagnose_hosts(self.root, bindings=self.bindings,
                                    build=self.build)['hosts'][0]
        self.assertFalse(host['build_readiness']['ready'])
        self.assertTrue(all(row['installed'] is None for row in host['scanners']))

    def test_scanner_results_remain_host_scoped(self):
        off = remote.RemoteHost('off', 'off', '/srv/repo', ('codex',))
        self.write_hosts(self.host, off)
        def run(argv, **kwargs):
            if argv[-2] == 'off':
                return subprocess.CompletedProcess(argv, 255, '', 'connection refused')
            return self.runner(argv, **kwargs)
        report = remote.diagnose_hosts(self.root, remote.SSHTransport(runner=run), now=1000,
            bindings=self.bindings, build=self.build)
        self.assertEqual([h['build_readiness']['ready'] for h in report['hosts']], [True, False])

    def test_scanners_do_not_override_platform_engine_or_selected_host(self):
        observation = self.diagnose()['hosts'][0]
        for delta in [dict(engine='claude'), dict(execution_host='other'),
                      dict(platform_requirement=dict(os='linux', architecture='arm64',
                                                     minimum_version=None, capabilities=[]))]:
            with self.subTest(delta=delta):
                result = remote.qualify_host(self.host, {**self.build, **delta}, observation)
                self.assertFalse(result['ready'])
        self.assertFalse(remote.qualify_host(self.host, self.build,
                                            {**observation, 'name': 'other'})['ready'])

    def test_requirements_reuse_input_predicates_and_exact_changed_files(self):
        cases = [(['requirements.txt'], ['osv-scanner', 'pip-audit', 'scancode']),
                 (['package-lock.json'], ['osv-scanner', 'scancode']),
                 (['Dockerfile'], ['checkov', 'hadolint', 'scancode']),
                 (['infra/main.tf'], ['checkov', 'scancode']),
                 (['docs/readme.md'], ['scancode']), ([], [])]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(remote.required_security_scanners(dict(writable_paths=paths)), expected)
        for scope in (None, ['src/'], ['src'], ['src/*.py'], ['.github/workflows/']):
            self.assertEqual(remote.required_security_scanners(dict(writable_paths=scope)),
                             remote.required_security_scanners())
        self.assertEqual(remote.required_security_scanners(dict(writable_paths=['src/']),
                                                          changed_files=['LICENSE']), ['scancode'])
        self.rows = scanner_rows(bandit=dict(installed=False, version=None, status='missing'))
        self.assertTrue(self.diagnose(changed_files=['docs/readme.md'])['hosts'][0]['build_readiness']['ready'])

    def test_version_evidence_is_bounded_and_redacted(self):
        self.rows = scanner_rows(bandit=dict(version='token=secret-value ' + 'x' * 1000))
        row = next(r for r in self.diagnose()['hosts'][0]['scanners'] if r['scanner'] == 'bandit')
        self.assertNotIn('secret-value', row['version'])
        self.assertLessEqual(len(row['version']), 200)


class ScannerProbeBoundsTest(unittest.TestCase):
    def probe(self, *, executable='/opt/checks/bandit', chunks=(b'bandit 1.2\n', b''), code=0,
              events=True, wait_error=None):
        process = mock.Mock(pid=987654)
        process.wait.side_effect = [wait_error, 0] if wait_error else None
        process.wait.return_value = code
        selector = mock.MagicMock()
        registered = [True]
        selector.__enter__.return_value = selector
        selector.get_map.side_effect = lambda: {1: True} if registered[0] else {}
        selector.unregister.side_effect = lambda stream: registered.__setitem__(0, False)
        selector.select.return_value = [1] if events else []
        output = io.StringIO()
        with mock.patch('sys.argv', ['probe', '["bandit"]']), \
                mock.patch('shutil.which', return_value=executable), \
                mock.patch('subprocess.Popen', return_value=process) as popen, \
                mock.patch('selectors.DefaultSelector', return_value=selector), \
                mock.patch('time.monotonic', return_value=100), \
                mock.patch('os.read', side_effect=list(chunks)), \
                mock.patch('os.killpg') as kill, redirect_stdout(output):
            exec(compile(remote.SCANNER_PROBE_PROGRAM, '<scanner-probe>', 'exec'), {})
        return json.loads(output.getvalue())[0], popen, process, kill

    def test_success_uses_version_only_in_inherited_check_environment(self):
        row, popen, process, kill = self.probe()
        self.assertEqual(row, dict(scanner='bandit', installed=True, version='bandit 1.2', status='ready'))
        popen.assert_called_once_with(['/opt/checks/bandit', '--version'], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        process.wait.assert_any_call(timeout=3)
        kill.assert_called_once_with(process.pid, signal.SIGKILL)

    def test_confirmed_absence_never_executes_a_tool(self):
        row, popen, _, kill = self.probe(executable=None)
        self.assertEqual(row['status'], 'missing')
        self.assertIs(row['installed'], False)
        popen.assert_not_called()
        kill.assert_not_called()

    def test_timeout_overflow_nonzero_and_empty_version_are_failed_not_missing(self):
        for options in [dict(events=False), dict(chunks=[b'x' * 4097]), dict(code=2),
                        dict(chunks=[b'']), dict(wait_error=subprocess.TimeoutExpired('bandit', 3))]:
            with self.subTest(options=options):
                row, _, process, kill = self.probe(**options)
                self.assertEqual(row['status'], 'failed')
                self.assertIs(row['installed'], True)
                self.assertIsNone(row['version'])
                kill.assert_called_once_with(process.pid, signal.SIGKILL)
                process.stdout.close.assert_called_once()


class FlyScannerObservationTest(unittest.TestCase):
    def test_only_an_already_started_eligible_machine_is_probed(self):
        host = remote.RemoteHost('fly-codex', 'unused', '/repo', ('codex',), kind='fly', os='linux')
        for status, state in [('healthy', 'started'), ('healthy', 'stopped'),
                              ('disabled', 'started'), ('unreachable', None)]:
            with self.subTest(status=status, state=state):
                transport = SimpleNamespace(diagnose_fly=mock.Mock(return_value=dict(name=host.name,
                    status=status, machine_state=state, machine_id='observed-machine')), run=mock.Mock(),
                    fly=SimpleNamespace(_exec=mock.Mock(return_value=dict(
                        exit_code=0, stdout=json.dumps(scanner_rows())))))
                report = remote._diagnose_fly(transport, host)
                transport.run.assert_not_called()
                if (status, state) == ('healthy', 'started'):
                    self.assertTrue(all(row['status'] == 'ready' for row in report['scanners']))
                    transport.fly._exec.assert_called_once_with(host, 'observed-machine', ['python3', '-c',
                        remote.SCANNER_PROBE_PROGRAM, json.dumps(remote.required_security_scanners())],
                        timeout=30, leg='transfer', activity=False)
                else:
                    transport.fly._exec.assert_not_called()

    def test_failed_transport_leaves_unavailable_evidence(self):
        host = remote.RemoteHost('fly', 'unused', '/repo', ('codex',), kind='fly')
        transport = SimpleNamespace(diagnose_fly=lambda h: dict(status='healthy', machine_state='started',
            machine_id='observed-machine'), fly=SimpleNamespace(_exec=mock.Mock(
                side_effect=remote.RemoteError(remote.TransportFailure.refused(
                    code='remote.connection_unavailable', host=host.name, leg='transfer')))))
        report = remote._diagnose_fly(transport, host)
        self.assertTrue(all(row['status'] == 'unavailable' and row['installed'] is None
                            for row in report['scanners']))


if __name__ == '__main__':
    unittest.main()
