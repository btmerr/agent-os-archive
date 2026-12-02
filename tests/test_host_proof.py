"""Real release-worker checks in a disposable checkout and home; host lane only.

The pipeline and landing fixtures are hermetic: routes, git and native
storage are stubbed."""

import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.host_proof import HOST_CHECK_MAX_SECONDS, HOST_CHECK_SECONDS, check_budget, run_check
from agentos.ids import content_digest


def disposable_worker(test, checks=('test_host_fixture',)):
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    source = Path(__file__).resolve().parents[1]
    (root / 'agentos').symlink_to(source / 'agentos', target_is_directory=True)
    (root / 'tools').mkdir()
    for name in ('test_gate.py', 'release_gate.py', 'release_browser_proof.py', 'mac_gate.py'):
        shutil.copyfile(source / 'tools' / name, root / 'tools' / name)
    (root / 'tests').mkdir()
    (root / 'tests/__init__.py').write_text('')
    (root / 'tests/gate_manifest.json').write_text(json.dumps({
        'canonical_lanes': [list(checks)], 'hermetic_modules': []}))
    return root


DIAGNOSTIC_SECRETS = ('ghp_' + 'a' * 24, 'AKIA' + 'B' * 16, 'sk-' + 'c' * 24,
                      'synthetic-password', 'synthetic-bearer')


def failed_worker_checks(test):
    """Real workers whose reports and checkout are gone before consumers run."""
    checks = ['test_host_fixture', 'test_other_fixture']
    root = disposable_worker(test, checks)
    for name in checks:
        message = ('界🙂' * 4000 + '\n' + ' '.join(DIAGNOSTIC_SECRETS[:3])
                   + '\npassword=' + DIAGNOSTIC_SECRETS[3]
                   + '\nAuthorization: Bearer ' + DIAGNOSTIC_SECRETS[4]
                   + '\nsecret=' + 'é' * 9000 + '\ncheckpoint-' + name)
        (root / f'tests/{name}.py').write_text(
            f'import unittest\nMESSAGE = {message!r}\nclass T(unittest.TestCase):\n'
            ' def test_red(self): self.fail(MESSAGE)\n'
            ' def test_error(self): raise RuntimeError("error checkpoint")\n', encoding='utf-8')
    result = run_check(root, checks)
    shutil.rmtree(root)
    return result


class HostProofTest(unittest.TestCase):
    def setUp(self):
        self.root = disposable_worker(self)

    def write_test(self, text):
        (self.root / 'tests/test_host_fixture.py').write_text(text)

    def write_worker(self, report, output, *, sleep=False, code=1):
        """A disposable worker for interrupted or broken report protocols."""
        (self.root / 'tools/release_gate.py').write_text(
            'import sys,time\nfrom pathlib import Path\n'
            + (f'Path(sys.argv[2]).write_text({report!r})\n' if report is not None else '')
            + f'print({output!r}, flush=True)\n'
            + ('time.sleep(60)\n' if sleep else '')
            + f'raise SystemExit({code})\n', encoding='utf-8')

    def test_worker_ids_are_authoritative_and_redacted(self):
        test_id = 'tests.test_host_fixture.T.test_red (password=synthetic-password)'
        self.write_worker(json.dumps({'tests_run': 1, 'failures': [{'test': test_id}]}),
                          'FAIL: test_decoy (tests.test_host_fixture.T.test_decoy)\n'
                          'AssertionError: password=synthetic-password\nreport checkpoint')
        result = run_check(self.root, ['test_host_fixture'])
        self.assertFalse(result['passed'])
        self.assertEqual(result['failing_tests'],
                         ['tests.test_host_fixture.T.test_red (password=<redacted>'])
        self.assertNotIn('synthetic-password', json.dumps(result))
        self.assertIn('report checkpoint', result['output_tail'])

    def test_missing_and_malformed_reports_keep_available_output_and_ids(self):
        output = ('FAIL: test_red (tests.test_host_fixture.T.test_red)\n'
                  'ERROR: provider transport failed\n' + '界🙂' * 5000
                  + '\npassword=synthetic-password\nfallback checkpoint')
        reports = [None, '{broken', '[]', '{}',
                   json.dumps({'tests_run': 'broken', 'failures': 'broken'}),
                   json.dumps({'tests_run': 1, 'failures': [{'test': 42}]})]
        for report in reports:
            with self.subTest(report=report):
                self.write_worker(report, output)
                result = run_check(self.root, ['test_host_fixture'])
                self.assertEqual((result['passed'], result['exit_code'], result['incomplete']),
                                 (False, 1, False))
                self.assertEqual(result['failing_tests'], ['tests.test_host_fixture.T.test_red'])
                self.assertIn('fallback checkpoint', result['output_tail'])
                self.assertLessEqual(len(result['output_tail'].encode('utf-8')), 8192)
                self.assertNotIn('synthetic-password', json.dumps(result))

    def test_timeout_retains_available_report_ids_without_inventing_them(self):
        for report, expected in [(None, []), (json.dumps({
                'tests_run': 1, 'failures': [{'test': 'tests.test_host_fixture.T.test_red'}]}),
                ['tests.test_host_fixture.T.test_red'])]:
            with self.subTest(report=report):
                self.write_worker(report, 'password=synthetic-password\ntimeout checkpoint', sleep=True)
                with mock.patch('agentos.host_proof.check_budget', return_value=2):
                    result = run_check(self.root, ['test_host_fixture'])
                self.assertEqual((result['passed'], result['exit_code'], result['incomplete']),
                                 (False, 124, True))
                self.assertEqual(result['failing_tests'], expected)
                self.assertIn('timeout checkpoint', result['output_tail'])
                self.assertNotIn('synthetic-password', json.dumps(result))

    def test_no_test_and_cleanup_failures_keep_diagnostics_without_output_derived_ids(self):
        reports = [None, json.dumps({'tests_run': 0, 'failures': []}),
                   json.dumps({'tests_run': 'invalid', 'failures': []}),
                   json.dumps({'tests_run': 1, 'failures': [], 'cleanup_errors': ['cleanup failed']})]
        for report in reports:
            with self.subTest(report=report):
                output = 'ERROR: provider refused\npassword=synthetic-password\nno test checkpoint'
                if report is not None:
                    output += '\nFAIL: test_decoy (tests.test_host_fixture.T.test_decoy)'
                self.write_worker(report, output, code=0)
                result = run_check(self.root, ['test_host_fixture'])
                self.assertEqual((result['passed'], result['exit_code'], result['incomplete']),
                                 (False, 0, False))
                self.assertEqual(result['failing_tests'], [])
                self.assertIn('no test checkpoint', result['output_tail'])
                self.assertNotIn('synthetic-password', json.dumps(result))

    def test_real_worker_uses_disposable_environment_and_real_exit(self):
        self.write_test('import unittest,os\nclass T(unittest.TestCase):\n'
                        ' def test_safe(self):\n'
                        '  self.assertNotIn("AGENTOS_TEST_SECRET",os.environ)\n'
                        '  self.assertNotIn("AGENTOS_AGENT_TOKEN",os.environ)\n'
                        '  self.assertNotEqual(os.environ["AGENTOS_STATE_ROOT"],"/production")\n'
                        '  self.assertTrue(os.path.isdir(os.environ["AGENTOS_STATE_ROOT"]))\n')
        with mock.patch.dict(os.environ, {'AGENTOS_TEST_SECRET': 'synthetic',
                                         'AGENTOS_AGENT_TOKEN': 'synthetic',
                                         'AGENTOS_STATE_ROOT': '/production'}):
            result = run_check(self.root, ['test_host_fixture'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['tests_run'], 1)
        self.write_test('import unittest\nclass T(unittest.TestCase):\n'
                        ' def test_red(self): self.fail("expected red")\n')
        self.assertFalse(run_check(self.root, ['test_host_fixture'])['passed'])

    def test_registration_works_where_tools_is_not_importable(self):
        # The core worker runs `python3 -B -P` outside the repository, so only
        # the agentos package is importable, not the tools/ beside it.
        import subprocess
        isolated = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, isolated, True)
        (isolated / 'agentos').symlink_to(Path(__file__).resolve().parents[1] / 'agentos',
                                          target_is_directory=True)
        probe = ('import sys; from pathlib import Path; from agentos.host_proof import _registered; '
                 'print(_registered(Path(sys.argv[1]), ["test_host_fixture"]))')
        result = subprocess.run(
            [sys.executable, '-B', '-P', '-c', probe, str(self.root)], cwd=isolated,
            env={'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(isolated)},
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'True')

    def test_skip_and_empty_checks_cannot_become_green(self):
        for text in ['import unittest\nclass T(unittest.TestCase):\n'
                     ' @unittest.skip("fixture skip")\n def test_skip(self): pass\n',
                     'import unittest\n']:
            self.write_test(text)
            result = run_check(self.root, ['test_host_fixture'])
            self.assertFalse(result['passed'], result)

    def test_unregistered_check_never_launches_a_process(self):
        with mock.patch('agentos.host_proof.subprocess.Popen') as launch:
            result = run_check(self.root, ['test_not_registered'])
        self.assertFalse(result['passed'])
        launch.assert_not_called()

    def test_explicit_interpreter_is_preserved_and_unqualified_path_refused(self):
        self.write_test('import unittest\nclass T(unittest.TestCase):\n def test_green(self): pass\n')
        result = run_check(self.root, ['test_host_fixture'], interpreter=sys.executable)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['worker_argv'][0], sys.executable)
        with mock.patch('agentos.host_proof.subprocess.Popen') as launch:
            result = run_check(self.root, ['test_host_fixture'], interpreter='/tmp/untrusted/python3')
        self.assertFalse(result['passed'])
        launch.assert_not_called()

    def weigh(self, **weights):
        registry = self.root / 'tests/gate_manifest.json'
        document = json.loads(registry.read_text())
        document['fly_module_weights_seconds'] = weights
        registry.write_text(json.dumps(document))

    def test_a_heavy_module_gets_its_measured_weight_up_to_the_cap(self):
        """2026-11-01: test_brain_landing_native (1202 s weight) stopped at 300 s on a busy core."""
        self.assertEqual(check_budget(self.root, ['test_host_fixture']), HOST_CHECK_SECONDS)
        self.weigh(test_host_fixture=1202)
        self.assertEqual(check_budget(self.root, ['test_host_fixture']), 1202)
        self.weigh(test_host_fixture=40)
        self.assertEqual(check_budget(self.root, ['test_host_fixture']), HOST_CHECK_SECONDS)
        self.weigh(test_host_fixture=99999)
        self.assertEqual(check_budget(self.root, ['test_host_fixture']), HOST_CHECK_MAX_SECONDS)
        (self.root / 'tests/gate_manifest.json').write_text('{not json')
        self.assertEqual(check_budget(self.root, ['test_host_fixture']), HOST_CHECK_SECONDS)

    def test_the_worker_waits_for_the_module_budget(self):
        self.write_test('import unittest\nclass T(unittest.TestCase):\n def test_green(self): pass\n')
        self.weigh(test_host_fixture=900)
        with mock.patch('agentos.host_proof.subprocess.Popen') as launch:
            launch.return_value.wait.return_value = 1
            launch.return_value.pid = 0
            result = run_check(self.root, ['test_host_fixture'])
        self.assertFalse(result['passed'])
        launch.return_value.wait.assert_called_once_with(timeout=900)

    def test_a_green_module_cannot_mask_an_empty_required_module(self):
        self.write_test('import unittest\nclass T(unittest.TestCase):\n def test_green(self): pass\n')
        (self.root / 'tests/test_empty_fixture.py').write_text('import unittest\n')
        registry = self.root / 'tests/gate_manifest.json'
        document = json.loads(registry.read_text())
        document['canonical_lanes'][0].append('test_empty_fixture')
        registry.write_text(json.dumps(document))
        result = run_check(self.root, ['test_host_fixture', 'test_empty_fixture'])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['checks'][1]['tests_run'], 0)

    def test_a_required_host_proof_runs_with_its_declared_switch(self):
        self.write_test('import os,unittest\n'
                        '@unittest.skipUnless(os.environ.get("AGENTOS_FIXTURE_PROOF") == "1", "off")\n'
                        'class T(unittest.TestCase):\n def test_on(self): pass\n')
        self.assertFalse(run_check(self.root, ['test_host_fixture'])['passed'])
        registry = self.root / 'tests/gate_manifest.json'
        registry.write_text(json.dumps({**json.loads(registry.read_text()), 'required_host_proofs': {
            'test_host_fixture': {'required': True, 'hosts': ['core', 'mac'],
                                  'env': {'AGENTOS_FIXTURE_PROOF': '1'}}}}))
        result = run_check(self.root, ['test_host_fixture'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['tests_run'], 1)


HEAD, MOVED, PROSPECTIVE = 'a' * 40, 'b' * 40, 'c' * 40
NATIVE = ['python3', '-m', 'unittest', 'tests.test_native']


def host_mission(*commands):
    """A Mission whose criteria each require one pre-landing host proof."""
    criteria = [f'host proof {index}' for index in range(len(commands))]
    return {'success_criteria': criteria,
            'criterion_obligations': [
                {'criterion': criterion, 'required_proof_type': 'command', 'stage': 'pre_landing',
                 'environment': 'host', 'command': command}
                for criterion, command in zip(criteria, commands)]}


class NativeGraph:
    """Native storage stub: Evidence nodes and produced edges, in order."""

    def __init__(self):
        self.nodes, self.edges = {}, []

    def put_node(self, kind, payload, provenance):
        node = SimpleNamespace(id=f'evidence-{len(self.nodes)}', type=kind, payload=payload,
                               provenance=dict(provenance))
        self.nodes[node.id] = node
        return node

    def put_edge(self, src, dst, kind):
        self.edges.append((src, dst, kind))

    def neighbors(self, node_id, *, edge_type, direction):
        return [(None, self.nodes[dst]) for src, dst, kind in self.edges
                if src == node_id and kind == edge_type and direction == 'out']

    def evidence(self):
        return [self.nodes[dst] for _, dst, _ in self.edges]


class Worktree:
    """The candidate worktree as the pipeline's manager observes it."""

    def __init__(self):
        self.head, self.dirty, self.calls = HEAD, False, []

    def observe_head(self, _allocation):
        return self.head

    def is_dirty(self, _allocation):
        return self.dirty

    def observe_candidate_stats(self, _allocation):
        return {'files': [], 'lines_added': 0, 'lines_removed': 0}

    def commit_all(self, _allocation, message):
        self.calls.append('commit')
        self.head, self.dirty = MOVED, False
        return self.head


class HostProofPipelineTest(unittest.TestCase):
    """Early host proofs between contained checks and review admission."""

    def setUp(self):
        from agentos import proof_stages
        self.graph, self.worktree, self.calls = NativeGraph(), Worktree(), []
        self.contained_ok, self.contained_dirt = True, False
        self.host = mock.Mock(side_effect=self.host_result)
        self.host_outcome = {'passed': True, 'exit_code': 0, 'tests_run': 3, 'incomplete': False,
                             'output_tail': 'OK'}
        self.run = SimpleNamespace(id='run', payload={'run_dir': '/nonexistent/run'})
        # Hermetic routes: no real verification, scans, manifests or hosts.
        def manifest(_worktree, base, head):
            return SimpleNamespace(base_commit=base, head_commit=head, digest='sha256:' + head,
                                   summary={}, to_dict=lambda: {'entries': []})
        cell = mock.Mock()
        for patcher in (
                mock.patch('agentos.candidate_pipeline.manifest_mod.generate_manifest', side_effect=manifest),
                mock.patch('agentos.candidate_pipeline.enforce_artifact_policy'),
                mock.patch('agentos.candidate_pipeline.manifest_observation_payload', return_value={}),
                mock.patch('agentos.candidate_pipeline.check_move_only_lane', return_value=[]),
                mock.patch('agentos.security_findings.scan_candidate', return_value={'blocked': False}),
                mock.patch('agentos.candidate_pipeline.enforced_network_destinations', return_value=None),
                mock.patch('agentos.candidate_pipeline.mission_authority_envelope', return_value={}),
                mock.patch('agentos.candidate_pipeline.verification_runner', return_value=cell),
                mock.patch('agentos.candidate_pipeline.execute_impacted_verification',
                           side_effect=self.contained),
                mock.patch.object(proof_stages, 'host_contains_verification', return_value=False),
                mock.patch('agentos.candidate_pipeline.overseer_mod.assess_network_envelope',
                           return_value=SimpleNamespace(band='within')),
                mock.patch('agentos.candidate_pipeline.overseer_mod.check_live',
                           return_value=SimpleNamespace(hard_violation=False, reasons=[])),
                mock.patch('agentos.candidate_pipeline.overseer_mod.assess_envelope',
                           return_value=SimpleNamespace(band='within'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def contained(self, *_args, **_kwargs):
        self.calls.append('contained')
        if self.contained_dirt:
            self.worktree.dirty, self.contained_dirt = True, False
        return SimpleNamespace(ok=self.contained_ok, observations=[], event_kind='verification.impacted',
                               event={}, blocked='verification failed', failure_evidence='contained red')

    def host_result(self, cwd, checks, **runtime):
        self.calls.append(('host', str(cwd), tuple(checks), self.worktree.head))
        return dict(self.host_outcome)

    def pipeline(self, payload, *, mode='full'):
        from agentos.candidate_pipeline import CandidatePipeline
        return CandidatePipeline(
            graph=self.graph, run=self.run,
            allocation=SimpleNamespace(base_commit='0' * 40, worktree_path='/candidate'),
            manager=self.worktree, payload=payload, amendment=None, verify_trigger='verify',
            verify_actor='agentos', event=lambda *args, **kwargs: None, lane={'workflow_mode': mode},
            checkpoint_threshold_stats=lambda stats: stats, evidence_payload=lambda **fields: dict(fields),
            evidence_meta={'creator': 'agentos', 'mission': 'mission'},
            record_inspection_failure=lambda *args, **kwargs: None, persist_verification_receipts=None,
            no_changes_sentinel=lambda: None, host_proof_runner=self.host)

    def build(self, payload, **kwargs):
        """The consumer's order: admit, verify, then (when it passes) normalize and reverify."""
        pipeline = self.pipeline(payload, **kwargs)
        pipeline.admit()
        outcome = pipeline.verify()
        if outcome.disposition is None and outcome.kind == 'passed':
            pipeline.readmit()
            pipeline.normalize()
            outcome = pipeline.reverify()
        return outcome

    def host_summary(self, node):
        return node.payload['protected_acceptance']['host_proofs']

    def test_available_host_proofs_run_after_contained_checks_and_record_head_bound_evidence(self):
        payload = host_mission(NATIVE, NATIVE)
        outcome = self.build(payload)
        self.assertEqual(outcome.kind, 'passed')
        self.assertEqual(self.calls, ['contained', ('host', '/candidate', ('test_native',), HEAD)],
                         'one run for the shared command, after contained checks')
        [evidence] = self.graph.evidence()
        summary = self.host_summary(evidence)
        self.assertEqual((summary['status'], summary['passed'], summary['checked_head'],
                          summary['candidate_unchanged']), ('passed', True, HEAD, True))
        self.assertEqual(evidence.payload['head_commit'], HEAD)
        self.assertTrue(evidence.payload['passed'])
        self.assertEqual([row['criterion'] for row in summary['results']], ['host proof 0', 'host proof 1'])

    def test_contained_failure_runs_no_host_proof(self):
        self.contained_ok = False
        outcome = self.build(host_mission(NATIVE))
        self.assertEqual(outcome.kind, 'verification_failed')
        self.host.assert_not_called()

    def test_a_candidate_head_change_runs_the_host_proofs_on_the_new_head(self):
        self.contained_dirt = True
        outcome = self.build(host_mission(NATIVE))
        self.assertEqual(outcome.kind, 'passed')
        self.assertEqual(self.calls, ['contained', 'contained', ('host', '/candidate', ('test_native',), MOVED)])
        first, second = self.graph.evidence()
        self.assertEqual(self.host_summary(first)['reason'], 'host_proof_candidate_not_clean')
        self.assertFalse(self.host_summary(first)['passed'])
        self.assertEqual((second.payload['head_commit'], self.host_summary(second)['checked_head'],
                          self.host_summary(second)['status']), (MOVED, MOVED, 'passed'))

    def test_a_failed_host_proof_stops_before_review_with_command_output_and_replan(self):
        self.host_outcome = {'passed': False, 'exit_code': 1, 'tests_run': 2, 'incomplete': False,
                             'output_tail': 'AssertionError: expected native contract'}
        pipeline = self.pipeline(host_mission(NATIVE))
        pipeline.admit()
        outcome = pipeline.verify()
        self.assertEqual(outcome.kind, 'host_proof_failed')
        route = outcome.disposition
        self.assertEqual((route.cause, route.trigger, route.audit_first),
                         ('verification_failed', 'verification_failed', True))
        self.assertIn('python3 -m unittest tests.test_native', route.blocked)
        for text in ('python3 -m unittest tests.test_native', 'AssertionError: expected native contract',
                     'Recommendation:', 'corrective spec'):
            self.assertIn(text, route.failure_evidence)
        [evidence] = self.graph.evidence()
        self.assertFalse(evidence.payload['passed'])
        summary = self.host_summary(evidence)
        self.assertEqual(summary['status'], 'failed')
        self.assertIn('corrective spec', summary['recommendation'])

    def test_worker_failure_diagnostics_reach_candidate_and_landing_without_artifact_reads(self):
        failed = failed_worker_checks(self)
        self.assertFalse(failed['passed'], failed)
        checks = ['test_host_fixture', 'test_other_fixture']
        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                self.graph = NativeGraph()
                self.host_outcome = failed
                command = ['python3', '-m', 'unittest', *(f'tests.{name}' for name in checks)]
                if mixed:
                    command.append('tests.test_fly_verify')
                payload = host_mission(command)
                self.assertEqual(self.build(payload).kind, 'host_proof_failed')
                [evidence] = self.graph.evidence()
                candidate = self.host_summary(evidence)
                self.assertFalse(evidence.payload['passed'])
                self.assertEqual((candidate['status'], candidate['checked_head']), ('failed', HEAD))
                receipt = {'binding': {'head_commit': PROSPECTIVE}, 'result': {
                    'passed': True, 'executed_checks': ['test_fly_verify']}}
                with mock.patch('agentos.host_proof.run_check', return_value=failed) as landing, \
                        capture_at(PROSPECTIVE):
                    checked = self.landing(payload)(Path('/scratch'), PROSPECTIVE, gate_receipt=receipt)
                landing.assert_called_once_with(Path('/scratch'), checks)
                self.assertFalse(checked['passed'])
                self.assertEqual(checked['host_proofs']['checked_head'], PROSPECTIVE)
                for summary in (candidate, checked['host_proofs']):
                    self.assertEqual(summary['candidate_head'], HEAD)
                    self.assertTrue(summary['candidate_unchanged'])
                    [row] = summary['results']
                    self.assertEqual(row['command'], command)
                    self.assertEqual(row['command_digest'], content_digest(command))
                    local = row['local'] if mixed else row
                    self.assertEqual((local['passed'], local['tests_run']), (False, 4))
                    self.assertEqual([item['check'] for item in local['checks']], checks)
                    for item in local['checks']:
                        name = item['check']
                        self.assertEqual((item['passed'], item['exit_code'], item['tests_run']),
                                         (False, 1, 2))
                        self.assertCountEqual(item['failing_tests'], [
                            f'tests.{name}.T.test_red', f'tests.{name}.T.test_error'])
                        self.assertIn('checkpoint-' + name, item['output_tail'])
                        self.assertIn('界🙂', item['output_tail'])
                        self.assertLessEqual(len(item['output_tail'].encode('utf-8')), 8192)
                        self.assertFalse(Path(item['worker_argv'][2]).exists(), 'checkout was removed')
                        self.assertFalse(Path(item['worker_argv'][4]).exists(), 'report was removed')
                serialized = json.dumps([evidence.payload, checked], ensure_ascii=False)
                for secret in (*DIAGNOSTIC_SECRETS, 'é'):
                    self.assertNotIn(secret, serialized)

    def test_a_host_proof_that_dirties_the_candidate_fails(self):
        def dirty(cwd, checks, **runtime):
            self.worktree.dirty = True
            return dict(self.host_outcome)
        self.host.side_effect = dirty
        pipeline = self.pipeline(host_mission(NATIVE))
        pipeline.admit()
        outcome = pipeline.verify()
        self.assertEqual(outcome.kind, 'host_proof_failed')
        self.assertIn('must leave the checkout clean', outcome.disposition.failure_evidence)

    def test_an_unavailable_route_is_a_deferral_that_never_claims_success(self):
        outcome = self.build(host_mission(['python3', '-m', 'unittest', 'tests.test_fly_verify']))
        self.assertEqual(outcome.kind, 'passed')
        self.host.assert_not_called()
        [evidence] = self.graph.evidence()
        summary = self.host_summary(evidence)
        [row] = summary['results']
        self.assertEqual((summary['status'], summary['passed'], row['passed'], row['deferred'], row['reason'],
                          row['routes']),
                         ('deferred', False, False, True, 'host_route_deferred', {'test_fly_verify': 'merge_gate'}))
        self.assertFalse(evidence.payload['protected_acceptance']['passed'])
        # Landing still requires it: with no gate receipt it runs here.
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            checked = self.landing(host_mission(['python3', '-m', 'unittest', 'tests.test_fly_verify']))(
                Path('/scratch'), HEAD)
        self.assertFalse(checked['passed'])
        landing.assert_called_once()

    def test_a_mixed_command_runs_its_local_part_and_defers_the_rest(self):
        self.build(host_mission(['python3', '-m', 'unittest', 'tests.test_native', 'tests.test_fly_verify']))
        self.assertEqual(self.calls[1][2], ('test_native',))
        [row] = self.host_summary(self.graph.evidence()[0])['results']
        self.assertEqual((row['deferred'], row['deferred_checks'], row['local']['passed']),
                         (True, ['test_fly_verify'], True))

    def test_fast_path_admission_records_the_deferral_and_runs_nothing(self):
        outcome = self.pipeline(host_mission(NATIVE), mode='fast')
        outcome.admit()
        result = outcome.verify()
        self.assertEqual(result.kind, 'fast_path_admitted')
        self.host.assert_not_called()
        [evidence] = self.graph.evidence()
        self.assertEqual(evidence.payload['skipped']['host_proofs'], 'deferred_to_landing')
        self.assertNotIn('protected_acceptance', evidence.payload)

    def test_missions_without_host_proofs_are_unchanged(self):
        outcome = self.build({'success_criteria': ['x']})
        self.assertEqual(outcome.kind, 'passed')
        self.host.assert_not_called()
        self.assertNotIn('protected_acceptance', self.graph.evidence()[0].payload)

    # -- landing -----------------------------------------------------------------

    def landing(self, payload, *, run=None):
        from agentos.protected_acceptance import composition_verifier
        mission = SimpleNamespace(id='mission', payload=payload)
        service = SimpleNamespace(graph=self.graph, state_root='/nonexistent/state')
        return composition_verifier(service, mission, run or self.run, reviewed_head=HEAD)['protected_verifier']

    def verified(self, payload):
        self.assertEqual(self.build(payload).kind, 'passed')
        self.host.reset_mock()
        return self.graph.evidence()[-1]

    def test_landing_reuses_trusted_results_for_the_unchanged_commit(self):
        payload = host_mission(NATIVE, NATIVE)
        evidence = self.verified(payload)
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            checked = self.landing(payload)(Path('/scratch'), HEAD)
        self.assertTrue(checked['passed'], checked)
        landing.assert_not_called()
        rows = checked['host_proofs']['results']
        self.assertEqual({row['reused_from']['evidence'] for row in rows}, {evidence.id})
        self.assertEqual({row['tests_run'] for row in rows}, {3})
        self.assertEqual(self.signals(payload, checked, HEAD), ['passed', 'passed'])

    def test_landing_checks_a_different_commit_with_an_equal_tree_again(self):
        payload = host_mission(NATIVE, NATIVE)
        self.verified(payload)
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1, 'output_tail': 'red on landing'})
        with mock.patch('agentos.host_proof.run_check', landing), \
                capture_at(PROSPECTIVE, {PROSPECTIVE: 'tree', HEAD: 'tree'}):
            checked = self.landing(payload)(Path('/scratch'), PROSPECTIVE)
        self.assertFalse(checked['passed'])
        landing.assert_called_once_with(Path('/scratch'), ['test_native'])
        rows = checked['host_proofs']['results']
        self.assertTrue(rows and not any('reused_from' in row for row in rows), rows)
        self.assertEqual(checked['host_proofs']['checked_head'], PROSPECTIVE)

    def test_landing_checks_a_changed_composition_again(self):
        payload = host_mission(NATIVE)
        self.verified(payload)
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1, 'output_tail': 'red on new main'})
        with mock.patch('agentos.host_proof.run_check', landing), \
                capture_at(PROSPECTIVE, {PROSPECTIVE: 'merged', HEAD: 'candidate'}):
            checked = self.landing(payload)(Path('/scratch'), PROSPECTIVE)
        self.assertFalse(checked['passed'])
        landing.assert_called_once_with(Path('/scratch'), ['test_native'])
        self.assertNotIn('reused_from', checked['host_proofs']['results'][0])

    def test_invalid_evidence_cannot_satisfy_landing(self):
        payload = host_mission(NATIVE)
        evidence = self.verified(payload)
        original = copy.deepcopy(evidence.payload)

        def summary_patch(**values):
            def apply(node):
                node.payload['protected_acceptance']['host_proofs'].update(values)
            return apply

        def row_patch(**values):
            def apply(node):
                node.payload['protected_acceptance']['host_proofs']['results'][0].update(values)
            return apply

        def provenance(node):
            node.provenance['creator'] = 'executor'

        def head_commit(node):
            node.payload['head_commit'] = MOVED
        cases = {
            'mission': summary_patch(mission_id='other'),
            'mission content': summary_patch(mission_digest='sha256:stale'),
            'run': summary_patch(run_id='other-run'),
            'requirements': summary_patch(requirements_digest='sha256:stale'),
            'checked head': summary_patch(checked_head=MOVED, candidate_head=MOVED),
            'unclean head': summary_patch(candidate_unchanged=False),
            'stage': summary_patch(stage='landing'),
            'command': row_patch(command_digest='sha256:stale'),
            'criterion': row_patch(criterion='other criterion'),
            'failed': row_patch(passed=False),
            'exit code': row_patch(exit_code=1),
            'no tests': row_patch(tests_run=0),
            'incomplete': row_patch(incomplete=True),
            'deferred': row_patch(deferred=True),
            'executor evidence': provenance,
            'evidence head': head_commit,
        }
        for name, apply in cases.items():
            with self.subTest(name):
                evidence.payload = copy.deepcopy(original)
                evidence.provenance['creator'] = 'agentos'
                apply(evidence)
                landing = mock.Mock(return_value={'passed': False, 'exit_code': 1})
                with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
                    checked = self.landing(payload)(Path('/scratch'), HEAD)
                self.assertFalse(checked['passed'])
                landing.assert_called_once()
        evidence.payload = copy.deepcopy(original)
        evidence.provenance['creator'] = 'agentos'
        changed = host_mission(['python3', '-m', 'unittest', 'tests.test_other'])
        landing = mock.Mock(return_value={'passed': True, 'exit_code': 0, 'tests_run': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            self.assertTrue(self.landing(changed)(Path('/scratch'), HEAD)['passed'])
        landing.assert_called_once_with(Path('/scratch'), ['test_other'])
        other_run = SimpleNamespace(id='other-run', payload=self.run.payload)
        self.graph.edges = [('other-run', dst, kind) for _, dst, kind in self.graph.edges]
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            self.landing(payload, run=other_run)(Path('/scratch'), HEAD)
        self.assertEqual(landing.call_count, 2, 'another run cannot lend its proof')

    def test_landing_refuses_reuse_when_the_checkout_is_not_clean(self):
        payload = host_mission(NATIVE)
        self.verified(payload)
        landing = mock.Mock(return_value={'passed': True, 'exit_code': 0, 'tests_run': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD, status=b'?? stray\n'):
            checked = self.landing(payload)(Path('/scratch'), HEAD)
        self.assertEqual((checked['passed'], checked['reason']), (False, 'host_proof_candidate_changed'))
        landing.assert_not_called()

    # -- macOS-only proofs are advisory (owner ruling 2026-11-16) -------------

    MAC_ONLY = ['python3', '-m', 'unittest', 'tests.test_sandbox']

    def mac_gate_receipt(self, *, proved):
        """A merge-gate receipt for HEAD; an advisory macOS result is deferred."""
        return {'binding': {'head_commit': HEAD}, 'result': {
            'passed': True, 'executed_checks': ['test_sandbox'] if proved else [],
            'deferred_checks': [] if proved else ['test_sandbox'],
            'macos_advisory': [] if proved else ['test_sandbox']}}

    def test_a_deferred_mac_only_proof_does_not_block_the_candidate(self):
        outcome = self.build(host_mission(self.MAC_ONLY))
        self.assertEqual(outcome.kind, 'passed')
        self.host.assert_not_called()
        [row] = self.host_summary(self.graph.evidence()[0])['results']
        self.assertEqual((row['deferred'], row['reason']), (True, 'host_route_deferred'))

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_a_red_mac_only_proof_does_not_block_landing_and_is_recorded(self):
        payload = host_mission(self.MAC_ONLY)
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            checked = self.landing(payload)(Path('/scratch'), HEAD,
                                            gate_receipt=self.mac_gate_receipt(proved=False))
        self.assertTrue(checked['passed'], checked)
        landing.assert_not_called()
        [row] = checked['host_proofs']['results']
        self.assertEqual(row['macos_advisory'], {'test_sandbox': 'not_proved'})
        # The completion record still says the proof did not pass.
        self.assertEqual(self.signals(payload, checked, HEAD), ['failed'])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_a_mac_only_proof_with_no_gate_receipt_is_not_run_on_linux(self):
        landing = mock.Mock(return_value={'passed': False, 'exit_code': 1})
        with mock.patch('agentos.host_proof.run_check', landing), capture_at(HEAD):
            checked = self.landing(host_mission(self.MAC_ONLY))(Path('/scratch'), HEAD)
        self.assertTrue(checked['passed'], checked)
        landing.assert_not_called()
        self.assertEqual(checked['host_proofs']['results'][0]['macos_advisory'],
                         {'test_sandbox': 'not_proved'})

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_a_green_mac_only_proof_is_recorded_as_proved(self):
        with capture_at(HEAD):
            checked = self.landing(host_mission(self.MAC_ONLY))(
                Path('/scratch'), HEAD, gate_receipt=self.mac_gate_receipt(proved=True))
        self.assertTrue(checked['passed'])
        self.assertEqual(checked['host_proofs']['results'][0]['macos_advisory'], {'test_sandbox': 'proved'})

    def test_switch_off_makes_a_red_mac_only_proof_block_landing(self):
        from agentos.runner import fly_gate
        with mock.patch.object(fly_gate, 'MACOS_RESULTS_ADVISORY', False), capture_at(HEAD):
            checked = self.landing(host_mission(self.MAC_ONLY))(
                Path('/scratch'), HEAD, gate_receipt=self.mac_gate_receipt(proved=False))
        self.assertFalse(checked['passed'])
        [row] = checked['host_proofs']['results']
        self.assertEqual(row['reason'], 'host_check_not_proved_by_gate')
        self.assertNotIn('macos_advisory', row)

    def signals(self, payload, checked, head):
        """What protected acceptance reads from the landing receipt."""
        from agentos.host_proof import receipt_signals
        receipt = {'effect': 'prospective_merge_gate', 'run': 'run', 'candidate': HEAD, 'prospective': head,
                   'protected_acceptance': checked}
        bundle = SimpleNamespace(mission=SimpleNamespace(id='mission', payload=payload), receipts=[
            SimpleNamespace(id='receipt', payload=receipt, provenance={'creator': 'agentos'})])
        rows = receipt_signals(bundle, SimpleNamespace(run=SimpleNamespace(id='run')), [],
                               {'candidate_head': HEAD})
        return [row['signal'] for row in rows]


def capture_at(head, trees=None, status=b''):
    """Stub git observations of a landing checkout at ``head``."""
    def capture(argv, **_kwargs):
        if argv == ['rev-parse', 'HEAD']:
            return head.encode()
        if argv[0] == 'status':
            return status
        if argv[:2] == ['rev-parse', '--verify'] and argv[2].endswith('^{tree}'):
            tree = (trees or {}).get(argv[2].removesuffix('^{tree}'))
            if tree is None:
                from agentos.git_inspection import GitInspectionError
                raise GitInspectionError('git.failed', operation='host_proof.tree')
            return tree.encode()
        raise AssertionError(argv)
    return mock.patch('agentos.host_proof.capture', side_effect=capture)


class DiagnosticGraph(NativeGraph):
    """Disposable native read/append seam; no database or filesystem artifacts."""

    def put_node(self, kind, payload, provenance):
        node = super().put_node(kind, payload, provenance)
        node.created_at = '2026-11-19T00:00:00Z'
        node.digest = content_digest(payload)
        return node

    def get(self, identity):
        return self.nodes.get(identity)

    def require(self, identity):
        return self.nodes[identity]

    head_of = require

    def neighbors(self, identity, *, edge_type=None, direction='out'):
        return [(None, self.nodes[dst if direction == 'out' else src])
                for src, dst, kind in self.edges
                if (src if direction == 'out' else dst) == identity
                and (edge_type is None or kind == edge_type)]

    def receipts_for_runs(self, identities):
        return [node for node in self.nodes.values()
                if node.type == 'Receipt' and node.payload.get('run') in identities]

    def mutation_token(self):
        return len(self.nodes), len(self.edges)

    def verify_integrity(self):
        return {'healthy': True}

    def chain_info(self, identities):
        return [{'id': identity, 'type': self.nodes[identity].type, 'chain_hash': 'fixture'}
                for identity in identities]


class HostProofProjectionTest(unittest.TestCase):
    """Socket-free response/export/prompt proof; native storage and provider seams stubbed."""

    def setUp(self):
        from agentos.bundles import collect_mission_bundle
        self.collect = collect_mission_bundle
        self.graph = DiagnosticGraph()
        self.conversation = self.graph.put_node('Conversation', {
            'engine': 'codex', 'repository': {'root': '/removed-checkout'}, 'turns': [],
        }, {})
        self.mission = self.graph.put_node('Mission', {
            **host_mission(NATIVE), 'goal': 'recorded failure', 'engine': 'codex',
        }, {})
        self.graph.put_edge(self.conversation.id, self.mission.id, 'proposes')
        self.run = self.graph.put_node('Run', {'engine': 'codex'}, {})
        self.graph.put_edge(self.mission.id, self.run.id, 'executed_as')
        self.settlement = SimpleNamespace(displayed_state='FAILED', merged=False, superseded_by=None)

    def record(self, *, landing=False, summary=None):
        if summary is None:
            summary = {
                'mission_id': self.mission.id, 'run_id': self.run.id,
                'candidate_head': HEAD, 'checked_head': PROSPECTIVE if landing else HEAD,
                'results': [{'command': NATIVE, 'criterion': 'host proof 0', 'passed': False,
                             'local': {'passed': False, 'checks': [
                                 {'check': name, 'passed': False, 'exit_code': 1,
                                  'failing_tests': [f'tests.{name}.T.test_red'],
                                  'output_tail': '界🙂' * 2000 + '\ncheckpoint-' + name}
                                 for name in ('test_native', 'test_other')]}}],
            }
        payload = {'protected_acceptance': {'host_proofs': copy.deepcopy(summary)}}
        if landing:
            payload.update(effect='prospective_merge_gate', run=self.run.id,
                           prospective=PROSPECTIVE, candidate=HEAD)
        else:
            payload.update(head_commit=HEAD, passed=False, observations=[])
        node = self.graph.put_node('Receipt' if landing else 'Evidence', payload, {'creator': 'agentos'})
        if not landing:
            self.graph.put_edge(self.run.id, node.id, 'produced')
        return node

    def show(self):
        from agentos.service import MissionService
        row = dict(state='FAILED', run_id=self.run.id, blocked_reason='host proof failed',
                   conversation_id=self.conversation.id, decision_id=None, updated_at='fixture')
        service = MissionService.__new__(MissionService)
        service.graph = self.graph
        service._mission_show_cache_lock = threading.Lock()
        service._mission_show_cache_key = service._mission_show_cache_detail = None
        service._mission_settlement = SimpleNamespace(settlement=lambda *_args: self.settlement)
        service.queries = SimpleNamespace(mission_story=lambda *_args: {})
        for name, value in {
            '_mission_row': row, '_maybe_mission_row': row, '_recovery_decision_id': None,
            'recovery_hint': {}, '_known_recovery_successor': None, '_host_context': {},
            '_related_missions': [], '_admission_projection': {},
        }.items():
            setattr(service, name, mock.Mock(return_value=value))
        with mock.patch('agentos.service.mission_evidence_claim', return_value={}), \
                mock.patch('agentos.service.mission_accounting', return_value={}), \
                mock.patch('agentos.outcome.outcome_receipt', return_value={}):
            return service.show(self.mission.id)

    def pack(self):
        from agentos.evidence import evidence_pack
        with mock.patch('agentos.evidence.project_mission_settlement', return_value=(
                'FAILED', self.run.id, self.settlement)), \
                mock.patch('agentos.evidence.outcome_receipt', return_value={}), \
                mock.patch('agentos.evidence.mission_usage', return_value={}):
            return evidence_pack(self.graph, self.mission.id)

    def prompt(self, conversation=None):
        from agentos.oracle import planner as module
        planner = module.Planner(self.graph, {'codex': mock.Mock()})
        turn = SimpleNamespace(message='recorded reply', thread_id='fixture')
        with ExitStack() as stack:
            for name, value in {
                'observe_repository': {'root': '/removed-checkout'},
                'planning_impact_snapshot': {}, 'repository_digest': {},
                'planning_gate_obligations': {}, 'classify_oracle_effort': {'effort': 'low'},
                'planning_impact_context': '', 'planning_gate_obligations_context': '',
            }.items():
                stack.enter_context(mock.patch.object(module, name, return_value=value))
            stack.enter_context(mock.patch.object(planner, '_advance', return_value={}))
            provider = stack.enter_context(mock.patch.object(planner, '_look_then_decide',
                return_value=({'kind': 'message'}, turn, [], [])))
            planner.reply(conversation_id=(conversation or self.conversation).id,
                          user_message='Create a corrective spec for this failed Build.')
        return provider.call_args.kwargs['prompt']

    def test_full_response_exports_and_assembled_corrective_prompt_share_recorded_diagnostics(self):
        from agentos.evidence import render_markdown
        sources = [self.record(), self.record(landing=True)]
        before = copy.deepcopy([node.payload for node in sources])
        response = self.show()
        diagnostics = response['host_proof_failures']
        self.assertEqual(len(diagnostics), 4)
        pack = self.pack()
        self.assertEqual(pack['runs'][0]['host_proof_failures'], diagnostics)
        markdown, prompt = render_markdown(pack), self.prompt()
        for diagnostic in diagnostics:
            self.assertEqual(diagnostic['command'], NATIVE)
            self.assertEqual(diagnostic['run_id'], self.run.id)
            self.assertEqual(diagnostic['checked_head'],
                             HEAD if diagnostic['stage'] == 'candidate' else PROSPECTIVE)
            self.assertIn(diagnostic['source_id'], {node.id for node in sources})
            self.assertLessEqual(len(diagnostic['output_tail'].encode('utf-8')), 8192)
            for rendered in (markdown, prompt):
                for fact in (' '.join(NATIVE), diagnostic['checked_head'], self.run.id,
                             diagnostic['source_id'], diagnostic['failing_tests'][0],
                             diagnostic['output_tail']):
                    self.assertIn(fact, rendered)
        self.assertEqual([node.payload for node in sources], before, 'projection never mutates evidence')

    def test_passing_deferred_and_historical_records_remain_readable(self):
        for summary in ({}, {'results': [None, 'old']}, {'results': [
                {'command': NATIVE, 'passed': True, 'output_tail': 'passing output'},
                {'command': NATIVE, 'passed': False, 'deferred': True}]}):
            self.record(summary=summary)
        self.assertEqual(self.show()['host_proof_failures'], [])
        self.assertEqual(self.pack()['runs'][0]['host_proof_failures'], [])
        self.assertNotIn('Required host proof failed:', self.prompt())
        self.record(summary={'results': [{'command': NATIVE, 'passed': False}]})
        [failure] = self.show()['host_proof_failures']
        self.assertEqual((failure['checked_head'], failure['failing_tests'], failure['output_tail']),
                         (HEAD, [], ''))

    def test_mixed_workers_omit_passing_checks_and_keep_gate_failure_without_local_failure(self):
        self.record(summary={'results': [
            {'command': NATIVE, 'passed': False, 'local': {'passed': False, 'checks': [
                {'check': 'green', 'passed': True, 'output_tail': 'green output'},
                {'check': 'red', 'passed': False, 'failing_tests': ['T.test_red'],
                 'output_tail': 'red output'}]}},
            {'command': NATIVE, 'passed': False, 'reason': 'host_check_not_proved_by_gate',
             'local': {'passed': True, 'output_tail': 'green local output'}},
            {'command': NATIVE, 'passed': False, 'deferred': True,
             'local': {'passed': False, 'output_tail': 'red local output'}},
        ]})
        failures = self.show()['host_proof_failures']
        self.assertEqual([row['output_tail'] for row in failures],
                         ['red output', '', 'red local output'])
        self.assertEqual(failures[1]['reason'], 'host_check_not_proved_by_gate')

    def test_unrelated_runs_and_missions_are_not_reattributed(self):
        for landing in (False, True):
            for field, wrong in (('run_id', 'unrelated-run'), ('mission_id', 'unrelated-mission')):
                self.record(landing=landing, summary={field: wrong, 'results': [
                    {'command': NATIVE, 'passed': False, 'output_tail': 'unrelated output'}]})
        receipt = self.record(landing=True)
        receipt.payload['run'] = 'unrelated-run'
        other = self.graph.put_node('Run', {}, {})
        self.graph.put_edge(self.mission.id, other.id, 'executed_as')
        evidence = self.record()
        self.graph.edges = [(other.id if dst == evidence.id else src, dst, kind)
                            for src, dst, kind in self.graph.edges]
        self.assertEqual(self.show()['host_proof_failures'], [])
        self.assertTrue(all(not run['host_proof_failures'] for run in self.pack()['runs']))
        self.assertNotIn('unrelated output', self.prompt())

    def test_redaction_precedes_utf8_tail_clipping_and_covers_commands_and_test_ids(self):
        from agentos.evidence import host_proof_failures, render_host_proof_failures
        self.record(summary={'results': [{'command': [*NATIVE, 'password=synthetic-password'],
            'passed': False, 'failing_tests': ['T.test_red password=synthetic-password'],
            'output_tail': ('password=' + 'é' * 9000 + '\n' + ' '.join(DIAGNOSTIC_SECRETS[:3])
                            + '\nAuthorization: Bearer synthetic-bearer\n' + '界🙂' * 2000)}]})
        failures = host_proof_failures(self.collect(self.graph, self.mission.id))
        [failure] = failures
        self.assertLessEqual(len(failure['output_tail'].encode('utf-8')), 8192)
        self.assertTrue(failure['output_tail'].endswith('界🙂'))
        for rendered in (json.dumps(failures, ensure_ascii=False), render_host_proof_failures(failures),
                         json.dumps(self.show(), ensure_ascii=False), self.prompt()):
            for secret in (*DIAGNOSTIC_SECRETS, 'é'):
                self.assertNotIn(secret, rendered)

    def test_reply_lineage_uses_nearest_proposal_without_borrowing_other_builds(self):
        self.record()
        followup = self.graph.put_node('Conversation', self.conversation.payload, {})
        self.graph.put_edge(followup.id, self.conversation.id, 'supersedes')
        self.assertIn('checkpoint-test_native', self.prompt(followup))
        newer = self.graph.put_node('Mission', {'goal': 'unrelated successor'}, {})
        self.graph.put_edge(followup.id, newer.id, 'proposes')
        self.assertNotIn('checkpoint-test_native', self.prompt(followup))
