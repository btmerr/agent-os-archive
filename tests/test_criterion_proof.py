"""Mechanical criterion proof: the trusted executor's verdict beside review.

Fixture missions, observations, and manifests only; no provider, service,
or production state. Covers the resolver's rejection paths, the shadow
agreement record, and the review.mechanical_criteria switch (default off).
"""

import copy
import unittest
from unittest import mock

from agentos import criterion_proof, overseer, policy as policy_mod
from agentos.manifest import generate_manifest

try:
    from test_overseer import _real_diff_repo
    from support_scorer import FakeGradeScorer
    from test_review_verdict import _ScriptedAnalysisTransport, _cited
except ImportError:  # imported as tests.test_criterion_proof by some gates
    from tests.test_overseer import _real_diff_repo
    from tests.support_scorer import FakeGradeScorer
    from tests.test_review_verdict import _ScriptedAnalysisTransport, _cited

BASE, HEAD, DIGEST = 'b' * 40, 'h' * 40, 'd' * 64
CHECK = ['python3', '-m', 'unittest', 'tests.test_green']
MECHANICAL = 'The green suite passes.'
SEMANTIC = 'The page reads clearly.'
PASSED_OUTPUT = '....\n------\nRan 4 tests in 0.010s\n\nOK\n'


def mission(*, commands=(CHECK,), coverage=((MECHANICAL,),), marked=True, **row):
    return {'success_criteria': [MECHANICAL, SEMANTIC],
            'verification_commands': [list(command) for command in commands],
            'criteria_coverage': [list(item) for item in coverage],
            'criterion_obligations': [
                {'criterion': MECHANICAL, 'required_proof_type': 'command',
                 **({'mechanical': True} if marked else {}), **row},
                {'criterion': SEMANTIC, 'required_proof_type': 'review'}]}


def observation(argv=CHECK, *, base=BASE, head=HEAD, digest=DIGEST, manifest=None,
                exit_code=0, output=PASSED_OUTPUT, receipt=True):
    row = {'argv': list(argv), 'exit_code': exit_code, 'timed_out': False,
           'stdout_tail': '', 'stderr_tail': output, 'base_commit': base,
           'head_commit': head, 'manifest_digest': digest, 'manifest': manifest}
    if receipt:
        row['receipt'] = {
            'schema': 'verification-receipt.v4',
            'binding': {'argv': list(argv), 'base_commit': base, 'head_commit': head},
            'result': {'passed': exit_code == 0, 'exit_code': exit_code, 'timed_out': False}}
    return row


def manifest(*changes):
    return {'entries': [{'change_kind': kind, 'old_path': None if kind == 'added' else path,
                         'new_path': path} for kind, path in changes or [('modified', 'agentos/app.py')]]}


def resolve(payload=None, observations=None, changed=None):
    rows = criterion_proof.mechanical_proof(
        payload or mission(), [observation()] if observations is None else observations,
        manifest=changed or manifest(), base_commit=BASE, head_commit=HEAD,
        manifest_digest=DIGEST)
    return {row['criterion']: row for row in rows}


class MechanicalProofTest(unittest.TestCase):
    def assertDeclined(self, reason, **kwargs):
        row = resolve(**kwargs)[MECHANICAL]
        self.assertEqual((row['verdict'], row['reason']), ('declined', reason))
        self.assertEqual(criterion_proof.admitted(list(resolve(**kwargs).values())), [])

    def test_fixed_check_that_passed_on_the_bound_candidate_is_proven(self):
        rows = resolve()
        self.assertEqual(rows[MECHANICAL]['verdict'], 'proven')
        self.assertTrue(rows[MECHANICAL]['explicit'])
        self.assertEqual(criterion_proof.admitted(list(rows.values())), [MECHANICAL])

    def test_semantic_criterion_stays_with_the_reviewer(self):
        row = resolve()[SEMANTIC]
        self.assertEqual((row['verdict'], row['reason']), ('declined', 'not_command_proof'))

    def test_unmarked_command_criterion_is_computed_but_never_admitted(self):
        rows = resolve(payload=mission(marked=False))
        self.assertEqual(rows[MECHANICAL]['verdict'], 'proven')
        self.assertFalse(rows[MECHANICAL]['explicit'])
        self.assertEqual(criterion_proof.admitted(list(rows.values())), [])

    def test_missing_evidence_is_declined(self):
        self.assertDeclined('missing_evidence', observations=[])
        self.assertDeclined('missing_evidence', changed={'entries': None})

    def test_wrong_candidate_is_declined(self):
        for field in ('head', 'base', 'digest'):
            with self.subTest(field=field):
                self.assertDeclined('wrong_candidate',
                                    observations=[observation(**{field: 'x' * 40})])

    def test_skipped_command_is_declined(self):
        two = mission(commands=(CHECK, CHECK[:-1] + ['tests.test_other']),
                      coverage=((MECHANICAL,), (MECHANICAL,)))
        self.assertDeclined('missing_evidence', payload=two)
        for output in ('Ran 0 tests in 0.000s\n\nOK\n', 'Ran 4 tests in 0.1s\n\nOK (skipped=4)\n',
                       'Ran 4 tests in 0.1s\n\nNO TESTS RAN\n', ''):
            with self.subTest(output=output):
                self.assertDeclined('tests_skipped', observations=[observation(output=output)])

    def test_partial_coverage_is_declined(self):
        shell = ['bash', '-c', 'true']
        self.assertDeclined('partial_coverage', payload=mission(
            commands=(CHECK, shell), coverage=((MECHANICAL,), (MECHANICAL,))),
            observations=[observation(), observation(shell)])
        self.assertDeclined('no_mapped_check', payload=mission(coverage=((),)))

    def test_check_changed_to_always_succeed_is_declined(self):
        cases = {'check_changed': [('modified', 'tests/test_green.py')],
                 'check_support_changed': [('modified', 'tests/factories.py')],
                 'runner_shadowed': [('added', 'unittest/__main__.py')]}
        for reason, changes in cases.items():
            with self.subTest(reason=reason):
                self.assertDeclined(reason, changed=manifest(*changes))
        self.assertDeclined('runner_shadowed', changed=manifest(('added', 'sitecustomize.py')))
        self.assertDeclined('runner_shadowed', changed=manifest(('added', 'x/hook.pth')))
        # A new check the candidate wrote is model-authored, not reviewed.
        self.assertDeclined('check_changed', changed=manifest(('added', 'tests/test_green.py')))
        # A new, unrelated test module does not touch the fixed check.
        self.assertEqual(resolve(changed=manifest(('added', 'tests/test_new.py')))[MECHANICAL]
                         ['verdict'], 'proven')

    def test_model_authored_command_is_not_a_reviewed_fixed_check(self):
        for command in (['bash', '-c', 'exit 0'],
                        ['python3', '-c', "print('Ran 1 test in 0.1s'); print('OK')"],
                        ['python3', '-m', 'unittest', 'discover'],
                        ['python3', 'tests/test_green.py'],
                        ['python3', '-m', 'unittest', 'tests.test_green', '-k', 'nothing'],
                        ['python3', 'tools/postgres_store_proof.py'],
                        ['sh', 'tests/run.sh']):
            with self.subTest(command=command):
                self.assertEqual(criterion_proof.fixed_check(command), ())
                self.assertDeclined('not_fixed_check', payload=mission(commands=(command,)),
                                    observations=[observation(command)])

    def test_untrusted_observation_is_declined(self):
        tampered = observation()
        tampered['receipt']['binding']['argv'] = ['python3', '-m', 'unittest', 'tests.test_other']
        unpassed = observation()
        unpassed['receipt']['result']['passed'] = False
        for row in (observation(receipt=False), tampered, unpassed):
            with self.subTest(receipt=row.get('receipt')):
                self.assertDeclined('untrusted_observation', observations=[row])

    def test_later_stage_criterion_is_declined(self):
        self.assertDeclined('later_stage', payload=mission(
            stage='pre_landing', environment='host', command=CHECK))

    def test_failed_fixed_check_is_failed_and_never_admitted(self):
        rows = resolve(observations=[observation(exit_code=1, output='FAILED (failures=1)')])
        self.assertEqual((rows[MECHANICAL]['verdict'], rows[MECHANICAL]['reason']),
                         ('failed', 'check_failed'))
        self.assertEqual(criterion_proof.admitted(list(rows.values())), [])


class ShadowAgreementTest(unittest.TestCase):
    """Shadow mode on fixture cases: the mechanical verdict beside the
    reviewer's own confirmations, with acceptance unchanged."""

    CASES = [  # (observations, manifest changes, reviewer confirmed, expected agrees)
        ([observation()], (), [MECHANICAL, SEMANTIC], True),
        ([observation()], (), [SEMANTIC], False),
        ([observation(exit_code=1, output='FAILED')], (), [], True),
        ([observation(exit_code=1, output='FAILED')], (), [MECHANICAL], False),
        ([observation()], (('modified', 'tests/test_green.py'),), [MECHANICAL], None),
        ([], (), [MECHANICAL], None),
    ]

    def test_agreement_is_recorded_for_decided_rows_only(self):
        decided = agreed = 0
        for observations, changes, confirmed, expected in self.CASES:
            rows = list(resolve(observations=observations,
                                changed=manifest(*changes) if changes else None).values())
            record = criterion_proof.shadow_record(rows, confirmed, enabled=False)
            row = record['criteria'][0]
            with self.subTest(case=(row['verdict'], row['reason'], confirmed)):
                self.assertEqual(row['agrees'], expected)
                self.assertEqual(record['admitted'], [])
                self.assertIsNone(record['criteria'][1]['agrees'])
            decided, agreed = decided + record['decided'], agreed + record['agreed']
        self.assertEqual((decided, agreed), (4, 2))


def _enabled(key):
    return True if key == 'review.mechanical_criteria' else policy_mod.REGISTRY[key].default


class MechanicalAdmissionGateTest(unittest.TestCase):
    """The binding gate with real Git: shadow by default, narrow switch on."""

    def setUp(self):
        self._tmp, self.repo, self.base, self.head = _real_diff_repo()
        self.addCleanup(self._tmp.cleanup)
        generated = generate_manifest(str(self.repo), self.base, self.head)
        self.manifest, self.digest = generated.to_dict(), generated.digest

    def _observation(self, **overrides):
        return observation(**{'base': self.base, 'head': self.head, 'digest': self.digest,
                              'manifest': self.manifest, **overrides})

    def _gate(self, transport, *, payload=None, observations=None, scorer=True, enabled=False):
        kwargs = dict(
            mission=copy.deepcopy(payload or mission()), worktree_path=str(self.repo),
            base_commit=self.base, head_commit=self.head, stats={},
            verification_observations=([self._observation()] if observations is None
                                       else observations),
            manifest=self.manifest, manifest_digest=self.digest,
            review_transports=[transport],
            review_scorer=(FakeGradeScorer() if scorer is True
                           else scorer or None))
        if not enabled:
            return overseer.gate(**kwargs)
        with mock.patch.object(overseer.policy_mod, 'get_bool', side_effect=_enabled):
            return overseer.gate(**kwargs)

    def test_policy_key_defaults_off(self):
        entry = policy_mod.REGISTRY['review.mechanical_criteria']
        self.assertIs(entry.default, False)
        self.assertEqual(entry.category, 'review')

    def test_shadow_mode_records_the_verdict_and_keeps_acceptance(self):
        transport = _ScriptedAnalysisTransport(
            {'reviewed_criteria': _cited([SEMANTIC])}, {'reviewed_criteria': []})
        verdict = self._gate(transport)
        self.assertEqual(verdict.outcome, overseer.GateOutcome.REVIEWER_BLOCKED)
        self.assertEqual(verdict.blockers, ['criterion_unverified.1'])
        self.assertEqual(len(transport.prompts), 2)
        shadow = verdict.evidence['mechanical_proof']
        self.assertFalse(shadow['admission_enabled'])
        self.assertEqual(shadow['admitted'], [])
        self.assertEqual(shadow['criteria'][0]['verdict'], 'proven')
        self.assertIs(shadow['criteria'][0]['agrees'], False)

    def test_switch_on_admits_the_proven_mechanical_criterion_only(self):
        transport = _ScriptedAnalysisTransport(
            {'reviewed_criteria': _cited([SEMANTIC])})
        verdict = self._gate(transport, enabled=True)
        self.assertEqual(verdict.outcome, overseer.GateOutcome.APPROVED)
        self.assertEqual(len(transport.prompts), 1)
        self.assertEqual(verdict.reviewed_criteria, [MECHANICAL, SEMANTIC])
        self.assertEqual(verdict.evidence['mechanical_proof']['admitted'], [MECHANICAL])
        self.assertFalse(verdict.evidence['mechanical_proof']['criteria'][0]['reviewer_confirmed'])

    def test_switch_on_never_confirms_a_semantic_criterion(self):
        transport = _ScriptedAnalysisTransport({'reviewed_criteria': []})
        verdict = self._gate(transport, enabled=True)
        self.assertEqual(verdict.blockers, ['criterion_unverified.2'])
        confirmation = transport.prompts[1].split('CRITERIA CONFIRMATION PASS.', 1)[1]
        self.assertIn('success_criteria.1: ' + SEMANTIC, confirmation)
        self.assertNotIn('success_criteria.0: ' + MECHANICAL, confirmation)

    def test_switch_on_still_honours_low_rubric_scores(self):
        transport = _ScriptedAnalysisTransport({'reviewed_criteria': _cited([SEMANTIC])})
        verdict = self._gate(transport, enabled=True, scorer=FakeGradeScorer('A'))
        self.assertEqual(verdict.outcome, overseer.GateOutcome.REVIEWER_BLOCKED)
        self.assertTrue(all(b.startswith('score_threshold.') for b in verdict.blockers))

    def test_switch_on_refuses_every_rejection_path(self):
        shell = ['bash', '-c', 'exit 0']
        cases = {
            'missing evidence': dict(observations=[]),
            'skipped tests': dict(observations=[self._observation(output='OK (skipped=4)')]),
            'no receipt': dict(observations=[self._observation(receipt=False)]),
            'not marked': dict(payload=mission(marked=False)),
            'model-authored command': dict(payload=mission(commands=(shell,)),
                                           observations=[self._observation(argv=shell)]),
        }
        for name, kwargs in cases.items():
            for scorer in (True, False):
                with self.subTest(case=name, scored=scorer):
                    transport = _ScriptedAnalysisTransport(
                        {'reviewed_criteria': _cited([SEMANTIC])}, {'reviewed_criteria': []})
                    verdict = self._gate(transport, enabled=True, scorer=scorer, **kwargs)
                    self.assertIn('criterion_unverified.1', verdict.blockers)
                    self.assertEqual(verdict.evidence['mechanical_proof']['admitted'], [])

    def test_wrong_candidate_never_reaches_a_reviewer(self):
        transport = _ScriptedAnalysisTransport({'reviewed_criteria': _cited([SEMANTIC])})
        verdict = self._gate(transport, enabled=True,
                             observations=[self._observation(head='0' * 40)])
        self.assertFalse(verdict.approve)
        self.assertEqual(transport.prompts, [])

    def test_scorer_grades_against_later_host_criteria_marked_as_later(self):
        # Build 01M807YCE2 (2026-11-22): every criterion describing the change
        # was host-proved, so the scorer saw only unrelated reviewable ones
        # and graded specification_compliance 0.08. It now sees them all.
        scorer = FakeGradeScorer()
        transport = _ScriptedAnalysisTransport({'reviewed_criteria': _cited([SEMANTIC])})
        verdict = self._gate(transport, scorer=scorer, payload=mission(
            stage='pre_landing', environment='host', command=CHECK))
        later = overseer.LATER_CRITERION_PREFIX + MECHANICAL
        self.assertEqual(verdict.scoring['success_criteria'], [SEMANTIC, later])
        self.assertTrue(scorer.prompts)
        self.assertTrue(all(later in prompt for prompt in scorer.prompts))
        self.assertEqual(verdict.outcome, overseer.GateOutcome.APPROVED)
        self.assertEqual(verdict.reviewed_criteria, [SEMANTIC])

    def test_switch_on_applies_to_the_model_authored_verdict_path(self):
        transport = _ScriptedAnalysisTransport({'reviewed_criteria': _cited([SEMANTIC])})
        verdict = self._gate(transport, enabled=True, scorer=False)
        self.assertEqual(verdict.outcome, overseer.GateOutcome.APPROVED)
        self.assertEqual(verdict.reviewed_criteria, [MECHANICAL, SEMANTIC])


if __name__ == '__main__':
    unittest.main()
