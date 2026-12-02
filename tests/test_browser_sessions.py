"""Portable contract checks; no browser, provider, or live service."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from agentos.browser_sessions import BrowserSessions, BrowserSessionError, MAX_REQUEST_BODY, _binding, _route, _action, _viewport
from agentos import browser_sessions
from agentos.runner import linux_sandbox, verify


def binding():
    return dict(goal_id='goal', goal_digest='sha256:goal', project_id='project', principal_id='principal',
                work_id='idea-fixture', mission_id=None, canonical_origin='https://fixture.invalid', serving_commit='a' * 40)


class BrowserSessionContractTest(unittest.TestCase):
    def test_missing_broker_or_current_authority_cannot_start_a_process(self):
        with TemporaryDirectory() as root:
            launcher = Mock()
            for kwargs in ({}, {'request_authorizer': Mock()}):
                host = BrowserSessions(Path(root), launcher=launcher, **kwargs)
                with self.assertRaises(BrowserSessionError):
                    host.open(binding(), '/', {'width': 390, 'height': 844})
            launcher.assert_not_called()

    def test_authority_lookup_failure_is_a_pre_effect_refusal(self):
        with TemporaryDirectory() as root:
            launcher = Mock()
            host = BrowserSessions(Path(root), launcher=launcher,
                current_authority=Mock(side_effect=TimeoutError('lookup unavailable')), request_authorizer=Mock())
            with self.assertRaises(BrowserSessionError) as caught:
                host.open(binding(), '/', {'width': 390, 'height': 844})
            self.assertEqual(caught.exception.outcome, 'refused')
            self.assertEqual(caught.exception.code, 'browser.authority_refused')
            launcher.assert_not_called()

    def test_binding_and_navigation_cannot_introduce_credentials_or_foreign_origins(self):
        for changed in ({'principal_id': None}, {'work_id': None}, {'serving_commit': 'main'},
                        {'canonical_origin': 'https://owner:secret@fixture.invalid'}, {'token': 'secret'}):
            with self.subTest(changed=changed), self.assertRaises(BrowserSessionError):
                _binding({**binding(), **changed})
        for route in ('https://other.invalid/', '//other.invalid/', 'file:///etc/passwd', '/\\other', '/\nother'):
            with self.subTest(route=route), self.assertRaises(BrowserSessionError):
                _route(binding()['canonical_origin'], route)
        self.assertEqual(_route(binding()['canonical_origin'], '/work#/idea-fixture'),
                         'https://fixture.invalid/work#/idea-fixture')

    def test_actions_are_typed_observed_controls_not_arbitrary_scripts_or_selectors(self):
        for action in ({'type': 'evaluate', 'script': 'alert(1)'},
                       {'type': 'click', 'selector': 'button'},
                       {'type': 'press', 'control_id': 'c1', 'key': 'Meta+L'},
                       {'type': 'fill', 'control_id': 'c1', 'text': 'x' * (MAX_REQUEST_BODY + 1)},
                       {'type': 'check', 'control_id': 'c1', 'checked': 'yes'}):
            with self.subTest(action=action), self.assertRaises(BrowserSessionError):
                _action(action)
        self.assertEqual(_action({'type': 'click', 'control_id': 'c1'})['type'], 'click')
        with self.assertRaises(BrowserSessionError):
            _viewport({'width': 10000, 'height': 844})


class BrowserLaunchTest(unittest.TestCase):
    def setUp(self):
        self.helpers = {}
        values = {
            '_resolve_executable': '/usr/local/bin/python3',
            '_command_dependencies': (None, ()),
            '_loadable_runtime_resources': ((), (), ()),
            '_containment_profile': ('(version 1)', {'provider': 'seatbelt', 'available': True}),
            '_compile_seatbelt_profile': None,
            '_require_host_seatbelt_compile': None,
            '_configured_wrapper': '/usr/bin/sandbox-exec',
            '_nested_developer_directory': None,
            '_host_python_user_base': None,
        }
        for name, value in values.items():
            self.helpers[name] = self.enterContext(patch.object(verify, name, return_value=value))
        self.child_env = self.enterContext(patch.object(verify, '_child_env', wraps=verify._child_env))
        self.capture = self.enterContext(patch.object(verify, '_CappedCapture')).return_value
        self.popen = self.enterContext(patch.object(browser_sessions.subprocess, 'Popen'))
        self.probe = self.enterContext(patch.object(linux_sandbox, 'probe', return_value=(True, '')))
        self.contained = self.enterContext(patch.object(
            linux_sandbox, 'contained_argv', wraps=linux_sandbox.contained_argv))
        self.executable = Path('/opt/ms-playwright/chromium-123/chrome-linux/chrome')
        self.bundle = self.executable.parents[1]

    def launch(self, root):
        return browser_sessions._launch(root, self.executable, self.bundle)

    def assert_no_seatbelt(self):
        for name in ('_command_dependencies', '_loadable_runtime_resources', '_containment_profile',
                     '_compile_seatbelt_profile', '_require_host_seatbelt_compile', '_configured_wrapper'):
            self.helpers[name].assert_not_called()

    def test_linux_masks_state_and_binds_only_session_with_private_tmp_and_no_network(self):
        self.enterContext(patch.object(browser_sessions.sys, 'platform', 'linux'))
        # Linux has no /var and /tmp links; on macOS they resolve under /private.
        self.enterContext(patch.object(Path, 'resolve', lambda path, strict=False: path))
        self.enterContext(patch.dict(os.environ, {
            'GH_TOKEN': 'sentinel-gh', 'TS_AUTHKEY': 'sentinel-ts',
            'AGENTOS_AGENT_TOKEN': 'sentinel-agent', 'HOME': '/data/home'}))
        for state in ('/data/agentos', '/data', '/var/lib/agentos-state', '/data-other/state', '/tmp/state'):
            with self.subTest(state=state):
                root = Path(state) / 'browser-sessions' / 'fixture'
                process, containment = self.launch(root)
                worker = ['/usr/local/bin/python3', '-I', '-B', '-c',
                          browser_sessions.WORKER, str(self.executable)]
                self.contained.assert_called_with(worker, worktree=root, run_dir=root, network=False)
                argv = self.popen.call_args.args[0]
                self.assertEqual(argv[0], linux_sandbox.BWRAP)
                self.assertEqual(argv[argv.index('--') + 1:], worker)
                self.assertIn('--unshare-net', argv)
                binds = [(i, part, argv[i + 1], argv[i + 2]) for i, part in enumerate(argv)
                         if part in ('--bind', '--bind-try', '--ro-bind', '--ro-bind-try')]
                self.assertEqual([(kind, source, target) for _, kind, source, target in binds],
                                 [('--ro-bind', '/', '/'), ('--bind', str(root), str(root))])
                state_sources = [source for _, _, source, _ in binds if Path(source).is_relative_to(state)]
                self.assertEqual(state_sources, [str(root)])
                tmpfs = [(i, argv[i + 1]) for i, part in enumerate(argv) if part == '--tmpfs']
                masks = ['/data'] + ([state] if not Path(state).is_relative_to('/data') else [])
                self.assertEqual([path for _, path in tmpfs], ['/tmp', *masks])
                self.assertLess(binds[0][0], tmpfs[0][0])
                self.assertLess(tmpfs[-1][0], binds[1][0])
                self.assertEqual(argv[binds[1][0] - 2 * len(masks):binds[1][0]],
                                 [part for mask in masks for part in ('--tmpfs', mask)])
                self.assertEqual(containment, {'provider': 'bubblewrap', 'available': True,
                                              'network': False, 'masked_roots': masks})
                options = self.popen.call_args.kwargs
                self.assertEqual(options['env']['HOME'], str(root))
                self.assertFalse({'GH_TOKEN', 'TS_AUTHKEY', 'AGENTOS_AGENT_TOKEN'} & options['env'].keys())
                self.assertNotIn('sentinel-', repr(options['env']))
                self.assertEqual(options['stdin'], subprocess.PIPE)
                self.assertEqual(options['stdout'], subprocess.PIPE)
                self.assertEqual(options['stderr'], self.capture.write_fd)
                self.assertTrue(options['start_new_session'])
                self.assertEqual(options['bufsize'], 0)
                self.assertEqual(options['cwd'], Path(browser_sessions.__file__).resolve().parents[1])
                self.assertIs(process._browser_stderr_capture, self.capture)
        self.assert_no_seatbelt()
        self.probe.assert_called_with()
        self.assertEqual(self.probe.call_count, 5)
        self.assertEqual(self.capture.start.call_count, 5)

    def test_linux_probe_failure_refuses_before_starting_worker(self):
        self.enterContext(patch.object(browser_sessions.sys, 'platform', 'linux'))
        self.probe.return_value = (False, 'bubblewrap unavailable')
        with self.assertRaises(BrowserSessionError) as caught:
            self.launch(Path('/data/agentos/browser-sessions/fixture'))
        self.assertEqual(caught.exception.code, 'browser.containment_unavailable')
        self.popen.assert_not_called()
        self.contained.assert_not_called()
        self.child_env.assert_not_called()
        self.assert_no_seatbelt()

    def test_linux_missing_or_misordered_mounts_refuse_before_starting_worker(self):
        self.enterContext(patch.object(browser_sessions.sys, 'platform', 'linux'))
        root = Path('/data/agentos/browser-sessions/fixture')
        required = [['--ro-bind', '/', '/'], ['--tmpfs', '/tmp'], ['--bind', str(root), str(root)]]
        for groups in (required[:2], required[1:], [required[0], required[2]], required[::-1]):
            with self.subTest(groups=groups):
                self.contained.return_value = [linux_sandbox.BWRAP, *(arg for group in groups for arg in group)]
                with self.assertRaises(BrowserSessionError) as caught:
                    self.launch(root)
                self.assertEqual(caught.exception.code, 'browser.containment_unavailable')
        self.popen.assert_not_called()
        self.child_env.assert_not_called()

    def test_macos_preserves_seatbelt_profile_wrapper_and_environment(self):
        self.enterContext(patch.object(browser_sessions.sys, 'platform', 'darwin'))
        with TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT')) as temporary:
            root = Path(temporary)
            process, containment = self.launch(root)
            profile = root / 'browser.sbpl'
            self.assertEqual(profile.read_text(), '(version 1)')
            self.assertEqual(self.popen.call_args.args[0], [
                '/usr/bin/sandbox-exec', '-f', str(profile), '/usr/local/bin/python3',
                '-I', '-B', '-c', browser_sessions.WORKER, str(self.executable)])
            self.helpers['_configured_wrapper'].assert_called_once_with('seatbelt')
            self.helpers['_compile_seatbelt_profile'].assert_called_once_with('(version 1)')
            self.helpers['_require_host_seatbelt_compile'].assert_called_once_with(
                '(version 1)', label='persistent browser profile')
            self.helpers['_containment_profile'].assert_called_once_with(
                worktree=Path(browser_sessions.__file__).resolve().parents[1], scratch=root,
                network=False, dependency_roots=(), extra_read_roots=(self.bundle,),
                runtime_read_roots=(), runtime_read_literals=())
            self.assertEqual(self.popen.call_args.kwargs['env']['MAC_CHROMIUM_TMPDIR'], str(root))
            self.assertIs(process, self.popen.return_value)
            self.assertEqual(containment, {'provider': 'seatbelt', 'available': True})
        self.probe.assert_not_called()
        self.contained.assert_not_called()
