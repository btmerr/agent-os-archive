"""Stage-bound proof on disposable native graphs; no provider or production calls."""

import copy
import json
from pathlib import Path
import tempfile
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import host_proof, proof_stages
from agentos.bundles import collect_mission_bundle
from agentos.criterion_proof import authored_findings, executor_checklist
from agentos.ids import content_digest
from agentos.mission import mission_digest, compile_mission_obligations, obligation_contract_problems
from agentos.outcome import completion_certificate
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def spec():
    return {'success_criteria': ['portable works', 'native checks pass'],
            'verification_commands': [['python3', '-m', 'unittest', 'tests.test_green']],
            'criteria_coverage': [['portable works']],
            'criterion_obligations': [
                {'criterion': 'portable works', 'required_proof_type': 'command'},
                {'criterion': 'native checks pass', 'required_proof_type': 'command',
                 'stage': 'pre_landing', 'environment': 'host',
                 'command': ['python3', '-B', '-m', 'unittest', 'tests.test_native', '-v']}]}


class ContainedHostCheckTest(unittest.TestCase):
    """Host-proof modules the executor may run first in its own sandbox."""

    def _payload(self, module, root):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = [
            'python3', '-B', '-m', 'unittest', f'tests.{module}', '-v']
        if root is not None:
            payload['repository'] = {'root': str(root), 'base_commit': 'a' * 40}
        return payload

    def _repo(self, name, source):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'tests').mkdir()
        (root / 'tests' / f'{name}.py').write_text(source)
        return root

    def test_a_plain_native_module_is_run_first(self):
        root = self._repo('test_native', 'from tests.native_case import NativeCase\n')
        checklist = executor_checklist(self._payload('test_native', root))
        self.assertIn('Required host command (run it here first)', checklist)
        self.assertIn('never report it as passed', checklist)

    def test_hazardous_or_unknown_modules_keep_the_old_instruction(self):
        cases = {
            'candidate-mutating': ('test_gate', self._repo('test_gate', '')),
            'non-hermetic': ('test_brain_server', self._repo('test_brain_server', '')),
            'supervisor-spawning': ('test_spawn', self._repo(
                'test_spawn', 'import agentos.runner.process\n')),
            'no repository': ('test_native', None),
        }
        for label, (module, root) in cases.items():
            with self.subTest(case=label):
                checklist = executor_checklist(self._payload(module, root))
                self.assertIn('do not run inside containment', checklist)
                self.assertNotIn('run it here first', checklist)


class ProofStageTest(unittest.TestCase):
    def test_later_proof_stays_required_without_contained_command_mapping(self):
        payload = spec()
        self.assertEqual(authored_findings(payload), [])
        view, explanation = proof_stages.review_payload(payload)
        self.assertEqual(view['success_criteria'], ['portable works'])
        self.assertEqual(payload['success_criteria'], ['portable works', 'native checks pass'])
        self.assertIn('native checks pass', explanation)
        self.assertIn('not observed', explanation)
        self.assertIn('Do not lower any score', explanation)
        checklist = executor_checklist(payload)
        self.assertIn('do not run inside containment', checklist)
        compiled = compile_mission_obligations(payload)
        self.assertEqual(obligation_contract_problems(payload), [])
        obligation = next(row for row in compiled['obligations']
                          if row['structured_reference'] == 'success_criteria.1')
        self.assertEqual(obligation['required_evidence_shape'], 'host_command_result')

    def test_unsupported_stages_and_arbitrary_host_commands_are_rejected(self):
        for patch in [{'stage': 'later'}, {'environment': 'contained'}, {'stage': []},
                      {'stage': 0}, {'environment': ''},
                      {'environment': {}},
                      {'required_proof_type': 'review'}, {'command': ['sh', '-c', 'true']},
                      {'command': ['python3', '-c', 'print(1)']},
                      {'command': ['python3', '-m', 'unittest', 'discover']},
                      {'command': ['python3', '-m', 'unittest', 'tests.test_a.method']},
                      {'command': None}]:
            with self.subTest(patch=patch):
                payload = spec()
                payload['criterion_obligations'][1].update(patch)
                self.assertTrue(authored_findings(payload))

    def test_candidate_command_cannot_escape_coverage(self):
        payload = spec()
        payload['criterion_obligations'][1] = {'criterion': 'native checks pass',
                                              'required_proof_type': 'command'}
        self.assertTrue(authored_findings(payload))

    def test_system_python_prefix_is_supported_but_arbitrary_programs_are_not(self):
        self.assertEqual(proof_stages.host_checks(
            ['/usr/bin/python3', '-m', 'unittest', 'tests.test_native']), ['test_native'])
        self.assertEqual(proof_stages.host_checks(
            ['/tmp/untrusted/python3', '-m', 'unittest', 'tests.test_native']), [])
        self.assertEqual(proof_stages.host_checks(['python3', 'tools/browser_proof.py']), [])

    def test_a_contained_verification_proof_is_refused_as_a_host_proof_off_a_mac(self):
        # #1426 (2026-11-01): approved with the capacity proof as a host proof, which
        # the Linux core cannot run on any commit; the merge failed an hour later.
        payload = spec()
        payload['criterion_obligations'][1]['command'] = ['python3', 'tools/postgres_capacity_proof.py']
        with mock.patch.object(proof_stages, 'host_contains_verification', return_value=False):
            findings = authored_findings(payload)
            self.assertEqual([row['code'] for row in findings], ['criterion_proof.host_unrunnable'])
            self.assertEqual(findings[0]['severity'], 'blocking')
            self.assertIn('tools/postgres_capacity_proof.py', findings[0]['message'])
            payload['criterion_obligations'][1]['command'] = ['python3', 'tools/postgres_launch_recovery_proof.py']
            self.assertEqual(authored_findings(payload), [])
        payload['criterion_obligations'][1]['command'] = ['python3', 'tools/postgres_capacity_proof.py']
        with mock.patch.object(proof_stages, 'host_contains_verification', return_value=True):
            self.assertEqual(authored_findings(payload), [])

    def test_an_unrunnable_host_proof_blocks_composition_before_it_runs(self):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = ['python3', 'tools/postgres_capacity_proof.py']
        mission, run = SimpleNamespace(id='m', payload=payload), SimpleNamespace(id='r')
        runner = mock.Mock(return_value={'passed': True, 'exit_code': 0})
        verifier = host_proof.composition_verifier(mission, run, reviewed_head='a', runner=runner)
        with mock.patch.object(proof_stages, 'host_contains_verification', return_value=False):
            result = verifier(Path('.'), 'b')
        self.assertEqual((result['passed'], result['reason']), (False, 'invalid_host_proof_contract'))
        runner.assert_not_called()

    def test_criteria_that_share_a_command_run_it_once(self):
        """2026-11-10: three criteria ran test_test_impact three times in one merge gate (PR #1682)."""
        payload = spec()
        shared = payload['criterion_obligations'][1]
        payload['success_criteria'].append('native checks stay fast')
        payload['criterion_obligations'].append({**shared, 'criterion': 'native checks stay fast'})
        payload['criterion_obligations'].append({**shared, 'criterion': 'another module passes',
                                                 'command': ['python3', '-m', 'unittest', 'tests.test_other']})
        payload['success_criteria'].append('another module passes')
        mission, run = SimpleNamespace(id='m', payload=payload), SimpleNamespace(id='r')
        runner = mock.Mock(side_effect=lambda _cwd, checks, **_: {'passed': True, 'exit_code': 0, 'ran': checks})
        verifier = host_proof.composition_verifier(mission, run, reviewed_head='a', runner=runner)
        with mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
            result = verifier(Path('/unused'), 'b')
        self.assertTrue(result['passed'], result)
        self.assertEqual([call.args[1] for call in runner.call_args_list], [['test_native'], ['test_other']])
        self.assertEqual([(row['criterion'], row['ran']) for row in result['host_proofs']['results']],
                         [('native checks pass', ['test_native']), ('native checks stay fast', ['test_native']),
                          ('another module passes', ['test_other'])])

    def test_host_failure_or_preceding_failure_blocks_composition(self):
        mission = SimpleNamespace(id='m', payload=spec())
        run = SimpleNamespace(id='r')
        runner = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        verifier = host_proof.composition_verifier(mission, run, reviewed_head='a', runner=runner)
        with mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
            self.assertFalse(verifier(Path('/unused'), 'b')['passed'])
        self.assertEqual(runner.call_count, 1)
        runner.reset_mock()
        verifier = host_proof.composition_verifier(mission, run, reviewed_head='a', runner=runner,
                                                 preceding=lambda *_: {'passed': False})
        self.assertFalse(verifier(Path('/unused'), 'b')['passed'])
        runner.assert_not_called()

    def test_native_receipt_requires_exact_mission_run_head_command_and_provenance(self):
        payload = spec()
        mission = SimpleNamespace(id='m', payload=payload)
        run = SimpleNamespace(run=SimpleNamespace(id='r'))
        rows = [proof_stages.requirements(payload)[1]]
        summary = {'mission_id': 'm', 'mission_digest': mission_digest(payload), 'run_id': 'r',
                   'candidate_head': 'a', 'checked_head': 'b', 'candidate_unchanged': True,
                   'requirements_digest': content_digest(rows),
                   'results': [{'criterion': 'native checks pass', 'command_digest': content_digest(rows[0]['command']),
                                'passed': True, 'exit_code': 0, 'tests_run': 2}]}
        receipt = {'effect': 'prospective_merge_gate', 'run': 'r', 'candidate': 'a', 'prospective': 'b',
                   'protected_acceptance': {'host_proofs': summary}}
        binding = {'candidate_head': 'a', 'manifest_digest': 'd'}
        def signals(value, creator='agentos'):
            node = SimpleNamespace(id='receipt', payload=value, provenance={'creator': creator})
            bundle = SimpleNamespace(mission=mission, receipts=[node])
            return host_proof.receipt_signals(bundle, run, rows, binding)
        self.assertEqual(signals(receipt)[0]['signal'], 'passed')
        self.assertEqual(signals(receipt, 'executor'), [])
        for key, value in [('mission_digest', 'stale'), ('run_id', 'other'), ('candidate_head', 'stale'),
                           ('checked_head', 'stale'), ('requirements_digest', 'stale')]:
            altered = copy.deepcopy(receipt)
            altered['protected_acceptance']['host_proofs'][key] = value
            self.assertEqual(signals(altered), [], key)
        altered = copy.deepcopy(receipt)
        altered['protected_acceptance']['host_proofs']['results'][0]['command_digest'] = 'stale'
        self.assertEqual(signals(altered), [])
        for patch in [{'exit_code': 1}, {'tests_run': 0}, {'incomplete': True}]:
            altered = copy.deepcopy(receipt)
            altered['protected_acceptance']['host_proofs']['results'][0].update(patch)
            self.assertEqual(signals(altered)[0]['signal'], 'failed')


    def mac_gate(self, **result):
        """The merge gate's deploy receipt (agentos.deploy-gate-receipt.v1)."""
        return {'schema': 'agentos.deploy-gate-receipt.v1', 'binding': {'head_commit': 'b'},
                'result': {'passed': True, 'executed_checks': ['test_supervisor'],
                           'deferred_checks': [], 'failed_modules': [], 'wedged_modules': [],
                           **result}}

    def landing_gate(self, **result):
        """A landing receipt: per-check rows plus covered_checks."""
        return {'binding': {'head_commit': 'b'},
                'executed_checks': [{'check': 'test_supervisor', 'exit_code': 0, 'passed': True}],
                'result': {'passed': True, 'covered_checks': ['test_supervisor'],
                           'deferred_checks': [], **result}}

    def mac_verifier(self, runner):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = [
            'python3', '-B', '-m', 'unittest', 'tests.test_supervisor', '-v']
        return host_proof.composition_verifier(SimpleNamespace(id='m', payload=payload),
                                               SimpleNamespace(id='r'), reviewed_head='a',
                                               runner=runner)

    def test_linux_host_takes_the_gates_mac_result_for_a_mac_only_check(self):
        runner = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        verifier = self.mac_verifier(runner)
        with mock.patch('agentos.host_proof.sys.platform', 'linux'), \
             mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
            checked = verifier(Path('/unused'), 'b', gate_receipt=self.mac_gate())
        self.assertTrue(checked['passed'], checked)
        self.assertEqual(checked['host_proofs']['results'][0]['source'], 'canonical_gate')
        runner.assert_not_called()

    def test_a_deferred_failed_or_foreign_gate_result_never_proves_a_mac_check(self):
        self.enterContext(mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False))  # blocking mode
        foreign = self.mac_gate()
        foreign['binding']['head_commit'] = 'other'
        landing_red = self.landing_gate()
        landing_red['executed_checks'][0].update(passed=False, exit_code=1)
        cases = [('deferred', self.mac_gate(deferred_checks=['test_supervisor'])),
                 ('not executed', self.mac_gate(executed_checks=['test_other'])),
                 ('module failed', self.mac_gate(failed_modules=['test_supervisor'])),
                 ('module wedged', self.mac_gate(wedged_modules=['test_supervisor'])),
                 ('gate red', self.mac_gate(passed=False)), ('other head', foreign),
                 ('landing uncovered', self.landing_gate(covered_checks=[])),
                 ('landing module red', landing_red),
                 ('malformed', {'binding': [], 'result': 'x'})]
        for name, receipt in cases:
            with self.subTest(name):
                runner = mock.Mock()
                with mock.patch('agentos.host_proof.sys.platform', 'linux'), \
                     mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
                    checked = self.mac_verifier(runner)(Path('/unused'), 'b', gate_receipt=receipt)
                self.assertFalse(checked['passed'])
                self.assertEqual(checked['host_proofs']['results'][0]['reason'],
                                 'host_check_not_proved_by_gate')
                runner.assert_not_called()

    def test_the_gate_runs_the_mac_modules_host_proofs_name(self):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = [
            'python3', '-B', '-m', 'unittest', 'tests.test_supervisor', 'tests.test_native', '-v']
        with mock.patch('agentos.host_proof.sys.platform', 'linux'):
            self.assertEqual(host_proof.gate_modules(payload), ['test_supervisor'])
        with mock.patch('agentos.host_proof.sys.platform', 'darwin'):
            self.assertEqual(host_proof.gate_modules(payload), [])
        self.assertEqual(host_proof.gate_modules({'success_criteria': ['x']}), [])

    def test_a_mixed_command_proves_mac_checks_from_the_gate_and_runs_the_rest(self):
        self.enterContext(mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False))  # blocking mode
        payload = spec()
        payload['criterion_obligations'][1]['command'] = [
            'python3', '-B', '-m', 'unittest', 'tests.test_supervisor', 'tests.test_native', '-v']
        mission, run = SimpleNamespace(id='m', payload=payload), SimpleNamespace(id='r')
        for name, local_passed, gate, expected in [
                ('both pass', True, self.mac_gate(), True),
                ('portable part fails', False, self.mac_gate(), False),
                ('gate did not run the Mac part', True, self.mac_gate(executed_checks=[]), False)]:
            with self.subTest(name):
                runner = mock.Mock(return_value={'passed': local_passed, 'exit_code': 0 if local_passed else 1,
                                                 'tests_run': 1})
                verifier = host_proof.composition_verifier(mission, run, reviewed_head='a', runner=runner)
                with mock.patch('agentos.host_proof.sys.platform', 'linux'), \
                     mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
                    checked = verifier(Path('/unused'), 'b', gate_receipt=gate)
                self.assertEqual(checked['passed'], expected)
                self.assertEqual(runner.call_args.args[1], ['test_native'])
                self.assertEqual(checked['host_proofs']['results'][0]['gate_checks'], ['test_supervisor'])

    def test_host_runs_the_check_on_a_mac_without_a_gate_or_for_portable_checks(self):
        self.enterContext(mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False))  # blocking mode
        green = {'passed': True, 'exit_code': 0, 'tests_run': 1}
        cases = [('mac host', 'darwin', self.mac_verifier, self.mac_gate()),
                 ('no gate receipt', 'linux', self.mac_verifier, None),
                 ('portable check', 'linux', lambda runner: host_proof.composition_verifier(
                     SimpleNamespace(id='m', payload=spec()), SimpleNamespace(id='r'),
                     reviewed_head='a', runner=runner), self.mac_gate())]
        for name, platform, build, receipt in cases:
            with self.subTest(name):
                runner = mock.Mock(return_value=green)
                with mock.patch('agentos.host_proof.sys.platform', platform), \
                     mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
                    checked = build(runner)(Path('/unused'), 'b', gate_receipt=receipt)
                self.assertTrue(checked['passed'])
                runner.assert_called_once()
                self.assertNotIn('source', checked['host_proofs']['results'][0])

    def test_gate_sourced_receipt_signal_rechecks_the_stored_gate_record(self):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = [
            'python3', '-B', '-m', 'unittest', 'tests.test_supervisor', '-v']
        mission = SimpleNamespace(id='m', payload=payload)
        run = SimpleNamespace(run=SimpleNamespace(id='r'))
        rows = [proof_stages.requirements(payload)[1]]
        summary = {'mission_id': 'm', 'mission_digest': mission_digest(payload), 'run_id': 'r',
                   'candidate_head': 'a', 'checked_head': 'b', 'candidate_unchanged': True,
                   'requirements_digest': content_digest(rows),
                   'results': [{'criterion': 'native checks pass', 'source': 'canonical_gate',
                                'command_digest': content_digest(rows[0]['command']),
                                'passed': True, 'exit_code': 0}]}
        receipt = {'effect': 'prospective_merge_gate', 'run': 'r', 'candidate': 'a', 'prospective': 'b',
                   'gate_receipt': self.mac_gate(), 'protected_acceptance': {'host_proofs': summary}}
        def signal(value):
            node = SimpleNamespace(id='receipt', payload=value, provenance={'creator': 'agentos'})
            bundle = SimpleNamespace(mission=mission, receipts=[node])
            return host_proof.receipt_signals(bundle, run, rows,
                                              {'candidate_head': 'a', 'manifest_digest': 'd'})[0]['signal']
        self.assertEqual(signal(receipt), 'passed')
        self.assertEqual(signal({**receipt, 'gate_receipt': self.landing_gate()}), 'passed')
        for name, gate in [('deferred', self.mac_gate(deferred_checks=['test_supervisor'])),
                           ('gate red', self.mac_gate(passed=False)), ('missing', None)]:
            with self.subTest(name):
                self.assertEqual(signal({**receipt, 'gate_receipt': gate}), 'failed')



CORE_CASES = ('test_fly_verify', 'test_brain', 'test_brain_autopilot', 'test_brain_product')


def host_spec(*modules):
    payload = spec()
    payload['criterion_obligations'][1]['command'] = [
        'python3', '-B', '-m', 'unittest', *(f'tests.{name}' for name in modules), '-v']
    return payload


def fly_gate(module, **result):
    """The merge gate's deploy receipt after its Fly cell ran one module."""
    return {'schema': 'agentos.deploy-gate-receipt.v1', 'binding': {'head_commit': 'b'},
            'result': {'passed': True, 'executed_checks': [module], 'deferred_checks': [],
                       'failed_modules': [], 'wedged_modules': [], **result}}


class ProofStageGraphTest(NativeCase):
    def test_missing_host_receipt_is_pending_and_executor_claim_cannot_satisfy_it(self):
        graph = self.graph
        mission = graph.put_node('Mission', spec(), {'creator': 'test'})
        run = graph.put_node('Run', {'engine': 'codex'}, {'creator': 'test'})
        graph.put_edge(mission.id, run.id, 'executed_as')
        node = graph.put_node('Evidence', {'verified_criteria': spec()['success_criteria'],
                              'head_commit': 'a' * 40, 'manifest_digest': 'manifest'},
                              {'creator': 'executor'})
        graph.put_edge(run.id, node.id, 'produced')
        certificate = completion_certificate(graph, collect_mission_bundle(graph, mission.id),
                                              mission_snapshot=('DRAFT_READY', run.id))
        self.assertTrue(certificate['candidate_ready'])
        self.assertFalse(certificate['complete'])
        self.assertEqual(certificate['deferred_proof'][0]['gate'], 'pre_landing')
        self.assertEqual(certificate['criteria'][1]['classification'], 'unobserved')


class MacOSSkipDetectionTest(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(proof_stages.macos_test_modules.cache_clear)
        sources = {
            'test_platform_class': '''
                @unittest.skipUnless(sys.platform == "darwin", "Mac required")
                @unittest.skipUnless(enabled, "opt in")
                class NativeTest(unittest.TestCase):
                    def test_first(self): pass
                    def test_second(self): pass
            ''',
            'test_platform_method': '''
                class MixedTest(unittest.TestCase):
                    @skipUnless(sys.platform == 'darwin', 'Mac required')
                    def test_native(self): pass
                    def test_portable(self): pass
            ''',
            'test_containment': '''
                @unittest.skipUnless(DARWIN_CONTAINMENT, 'Seatbelt required')
                class ContainedTest(unittest.TestCase):
                    def test_contained(self): pass
            ''',
            'test_sandbox': '''
                class SandboxTest(unittest.TestCase):
                    @unittest.skipUnless(Path(SANDBOX_EXEC).is_file(), 'Seatbelt required')
                    def test_seatbelt(self): pass
            ''',
            'test_skip_if': '''
                class InvertedTest(unittest.TestCase):
                    @unittest.skipIf(sys.platform != 'darwin', 'Mac required')
                    async def test_native(self): pass
            ''',
            'test_portable': '''
                platform_name = 'darwin'
                fixture = "@unittest.skipUnless(sys.platform == 'darwin', 'fixture')"
                class PortableTest(unittest.TestCase):
                    def test_portable(self): pass
            ''',
            'test_skips_mac': '''
                @unittest.skipIf(sys.platform == 'darwin', 'Linux required')
                class LinuxTest(unittest.TestCase):
                    @unittest.skipUnless(sys.platform != 'darwin', 'Linux required')
                    def test_linux(self): pass
            ''',
        }
        for name, source in sources.items():
            Path(self.root, name + '.py').write_text(dedent(source), encoding='utf-8')

    def test_scan_names_guarded_classes_and_methods_without_matching_data(self):
        detected = proof_stages.macos_test_modules(self.root)
        self.assertEqual(detected, {
            'test_platform_class': ('NativeTest', 'NativeTest.test_first', 'NativeTest.test_second'),
            'test_platform_method': ('MixedTest.test_native',),
            'test_containment': ('ContainedTest', 'ContainedTest.test_contained'),
            'test_sandbox': ('SandboxTest.test_seatbelt',),
            'test_skip_if': ('InvertedTest.test_native',),
        })
        self.assertIs(proof_stages.macos_test_modules(self.root), detected)

    def test_detected_modules_route_by_platform_and_pinning_and_refuse_approval(self):
        detected = proof_stages.macos_test_modules(self.root)
        with mock.patch.object(proof_stages, 'macos_test_modules', return_value=detected), \
             mock.patch('agentos.runner.fly_gate.MACOS_PINNED_MODULES', {'test_platform_class'}), \
             mock.patch.object(proof_stages, 'node_test_modules', return_value=frozenset(detected)):
            limits = proof_stages.landing_capabilities()
            self.assertEqual(limits['test_platform_class']['hosts'], ['mac', 'mac_gate'])
            for name, tests in detected.items():
                if name != 'test_platform_class':
                    self.assertEqual(limits[name]['hosts'], ['mac'])
                    for test in tests:
                        self.assertIn(test, limits[name]['reason'])
                for platform, expected in [('linux', 'merge_gate' if name == 'test_platform_class' else None),
                                           ('darwin', 'local')]:
                    with self.subTest(module=name, platform=platform), \
                         mock.patch('agentos.proof_stages.sys.platform', platform):
                        self.assertEqual(proof_stages.host_route(name), expected)
                        findings = authored_findings(host_spec(name))
                        if expected is None:
                            self.assertEqual([row['code'] for row in findings],
                                             ['criterion_proof.host_unrunnable'])
                            for test in tests:
                                self.assertIn(test, findings[0]['message'])
                        else:
                            self.assertEqual(findings, [])
            with mock.patch('agentos.proof_stages.sys.platform', 'linux'):
                for name in ('test_portable', 'test_skips_mac'):
                    self.assertEqual(proof_stages.host_route(name), 'local')
                    self.assertEqual(authored_findings(host_spec(name)), [])

    def test_core_unrunnable_rows_keep_precedence_over_detected_skips(self):
        with mock.patch.object(proof_stages, 'macos_test_modules', return_value={
                'test_fly_verify': ('PrivilegedTest.test_cell',)}):
            self.assertEqual(proof_stages.landing_capabilities()['test_fly_verify']['hosts'], ['fly_gate'])


class AppleNativeTest(unittest.TestCase):
    """Only Apple-native changes keep the merge gate's Mac groups blocking."""

    def test_apple_native_paths(self):
        for path in ('apps/ios/AgentOS/Theme/Tokens.swift', 'apps/ios/project.yml', 'apps/ios/Signing.xcconfig',
                     'tools/launch/agent.plist', 'apps/ios/AgentOS/Assets.xcassets/AppIcon.appiconset/x.png',
                     'agentos/runner/sandbox.py'):
            with self.subTest(path=path):
                self.assertTrue(proof_stages.apple_native(['docs/x.md', path]))

    def test_other_paths_are_not_apple_native(self):
        self.assertFalse(proof_stages.apple_native(
            ['agentos/service.py', 'agentos/runner/verify.py', 'tests/test_ios_theme.py', 'docs/OPERATIONS.md']))
        self.assertFalse(proof_stages.apple_native([]))

    def test_unknown_paths_count_as_apple_native(self):
        self.assertTrue(proof_stages.apple_native(None))


class LandingCapabilityTest(unittest.TestCase):
    """Every host proof is runnable on the landing host, proved by the merge
    gate, or refused at approval; none is left to fail at landing."""

    def test_the_map_names_each_known_core_case_with_its_hosts_and_reason(self):
        limits = proof_stages.landing_capabilities()
        for name in CORE_CASES:
            with self.subTest(name):
                self.assertNotIn('core', limits[name]['hosts'])
                self.assertIn('fly_gate', limits[name]['hosts'])
                self.assertTrue(limits[name]['reason'])
        self.assertIn('privileged cell', limits['test_fly_verify']['reason'])
        self.assertNotIn('mac', limits['test_fly_verify']['hosts'])
        for name in ('test_brain', 'test_brain_autopilot'):
            self.assertIn('nested containment', limits[name]['reason'])
        self.assertIn('Node.js', limits['test_brain_product']['reason'])

    def test_test_modules_that_start_node_go_to_the_fly_gate(self):
        limits = proof_stages.landing_capabilities()
        for name in ('test_report_walks', 'test_decision_card_web', 'test_build_product'):
            with self.subTest(name):
                self.assertEqual(limits[name]['hosts'], ['mac', 'fly_gate'])
                self.assertIn('Node.js', limits[name]['reason'])
        self.assertNotIn('test_proof_stages', proof_stages.node_test_modules())
        with tempfile.TemporaryDirectory() as tmp:
            # Split so this module's own source does not match the scan.
            Path(tmp, 'test_uses_node.py').write_text('subprocess.run([' '"node", "-e", src])\n')
            Path(tmp, 'test_names_nodes.py').write_text('graph_node = step["node"]\n')
            self.assertEqual(proof_stages.node_test_modules(tmp), frozenset({'test_uses_node'}))

    def test_the_map_derives_the_mac_pinned_and_contained_classes_from_their_lists(self):
        from agentos.runner.fly_gate import MACOS_PINNED_MODULES
        limits = proof_stages.landing_capabilities()
        for name in MACOS_PINNED_MODULES:
            self.assertEqual(limits[name]['hosts'], ['mac', 'mac_gate'], name)
        for name in proof_stages.CONTAINED_VERIFICATION_CHECKS:
            self.assertEqual(limits[name]['hosts'], ['mac', 'deploy_gate'], name)
        from agentos.runner.fly_gate import BROWSER_PROOF_MODULES
        for name in (*BROWSER_PROOF_MODULES, *proof_stages.BROWSER_PROOF_CHECKS):
            self.assertEqual(limits[name]['hosts'], ['mac', 'deploy_gate'], name)
            self.assertIn('Chromium', limits[name]['reason'])
        self.assertNotIn('test_proof_stages', limits)
        for name, row in limits.items():
            self.assertLessEqual(set(row['hosts']), set(proof_stages.LANDING_HOSTS), name)
            self.assertNotIn('core', row['hosts'], name)

    def test_browser_proof_checks_match_the_registered_browser_proofs(self):
        from tools.release_browser_proof import CHECKS
        self.assertEqual(set(proof_stages.BROWSER_PROOF_CHECKS), set(CHECKS))

    def test_each_known_case_is_a_gate_lane_module_the_fly_cell_runs(self):
        from agentos import static_facts
        from agentos.runner.fly_gate import MACOS_PINNED_MODULES
        root = Path(__file__).resolve().parents[1]
        registered = static_facts.gate_registered_modules(str(root))
        for name in CORE_CASES:
            with self.subTest(name):
                self.assertTrue((root / 'tests' / f'{name}.py').is_file())
                self.assertIn(name, registered)
                self.assertNotIn(name, MACOS_PINNED_MODULES)

    def test_routes_on_the_core_and_on_a_mac(self):
        script = 'tools/postgres_capacity_proof.py'
        expected = {
            'linux': {**{name: 'merge_gate' for name in CORE_CASES}, 'test_supervisor': 'merge_gate',
                      script: None, 'test_native': 'local', 'tools/postgres_launch_recovery_proof.py': 'local',
                      'test_brain_browser_native': None, 'test_browser_sessions_native': None,
                      'tools/postgres_pipeline_recovery_browser_proof.py': None},
            'darwin': {'test_fly_verify': 'merge_gate', 'test_brain': 'local', 'test_brain_autopilot': 'local',
                       'test_brain_product': 'local', 'test_supervisor': 'local', script: 'local',
                       'test_native': 'local', 'test_brain_browser_native': 'local',
                       'tools/postgres_pipeline_recovery_browser_proof.py': 'local'}}
        for platform, routes in expected.items():
            with mock.patch('agentos.proof_stages.sys.platform', platform):
                for name, route in routes.items():
                    self.assertEqual(proof_stages.host_route(name), route, (platform, name))

    def test_approval_accepts_each_known_case_on_the_core(self):
        with mock.patch.object(proof_stages, 'host_contains_verification', return_value=False):
            for name in CORE_CASES:
                with self.subTest(name):
                    self.assertEqual(authored_findings(host_spec(name)), [])

    def test_approval_refuses_a_host_proof_no_landing_host_can_run_and_names_why(self):
        payload = spec()
        payload['criterion_obligations'][1]['command'] = ['python3', 'tools/postgres_capacity_proof.py']
        with mock.patch.object(proof_stages, 'host_contains_verification', return_value=False):
            message = authored_findings(payload)[0]['message']
        self.assertIn('contained verification', message)
        self.assertIn('named unittest module', message)
        limits = {'test_release_only': (('deploy_gate',), 'it needs the release host')}
        with mock.patch.dict(proof_stages.CORE_UNRUNNABLE_MODULES, limits):
            for runs_here in (False, True):
                with self.subTest(mac=runs_here), mock.patch.object(
                        proof_stages, 'host_contains_verification', return_value=runs_here):
                    findings = authored_findings(host_spec('test_release_only', 'test_native'))
                    self.assertEqual([row['code'] for row in findings], ['criterion_proof.host_unrunnable'])
                    self.assertIn('test_release_only: it needs the release host', findings[0]['message'])
                    self.assertNotIn('test_native', findings[0]['message'])

    def test_the_core_sends_each_known_case_to_the_merge_gate(self):
        with mock.patch('agentos.proof_stages.sys.platform', 'linux'):
            self.assertEqual(host_proof.gate_modules(host_spec(*CORE_CASES, 'test_native')), sorted(CORE_CASES))
        with mock.patch('agentos.proof_stages.sys.platform', 'darwin'):
            self.assertEqual(host_proof.gate_modules(host_spec(*CORE_CASES, 'test_native')), ['test_fly_verify'])

    def test_the_core_takes_the_merge_gates_result_for_each_known_case(self):
        for name in CORE_CASES:
            with self.subTest(name):
                runner = mock.Mock(return_value={'passed': False, 'exit_code': 1})
                verifier = host_proof.composition_verifier(
                    SimpleNamespace(id='m', payload=host_spec(name)), SimpleNamespace(id='r'),
                    reviewed_head='a', runner=runner)
                with mock.patch('agentos.proof_stages.sys.platform', 'linux'), \
                     mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
                    checked = verifier(Path('/unused'), 'b', gate_receipt=fly_gate(name))
                self.assertTrue(checked['passed'], checked)
                result = checked['host_proofs']['results'][0]
                self.assertEqual((result['source'], result['gate_checks']), ('canonical_gate', [name]))
                runner.assert_not_called()

    def test_a_missing_or_red_gate_result_never_proves_a_known_case(self):
        for name in CORE_CASES:
            for label, receipt in [('not executed', fly_gate(name, executed_checks=[])),
                                   ('deferred', fly_gate(name, deferred_checks=[name])),
                                   ('module failed', fly_gate(name, failed_modules=[name])),
                                   ('gate red', fly_gate(name, passed=False))]:
                with self.subTest(name=name, case=label):
                    runner = mock.Mock()
                    verifier = host_proof.composition_verifier(
                        SimpleNamespace(id='m', payload=host_spec(name)), SimpleNamespace(id='r'),
                        reviewed_head='a', runner=runner)
                    with mock.patch('agentos.proof_stages.sys.platform', 'linux'), \
                         mock.patch('agentos.host_proof.capture', side_effect=[b'b', b'', b'b', b'']):
                        checked = verifier(Path('/unused'), 'b', gate_receipt=receipt)
                    self.assertFalse(checked['passed'])
                    self.assertEqual(checked['host_proofs']['results'][0]['reason'],
                                     'host_check_not_proved_by_gate')
                    runner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
