"""Scripted eligibility, one-shot admission and ordinary reply publication proof."""

from copy import deepcopy
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import gate_reissue as reissue
from agentos.ids import utc_now
from agentos.oracle.planner import Planner
from agentos.review_threads import REVISION_REQUESTED
from agentos.runner.worktrees import WorktreeManager
from tests.factories import NativeGraphCase, ScriptedOracleTransport
from tests.native_case import refuse_sqlite_graph
from tests.test_submit_spec import _spec


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def facts(**changes):
    return {'state': 'DRAFT_READY', 'rearm_available': False,
            'receipts': [{'disposition': 'canonical_gate_failed', 'base': 'a' * 40,
                          'failed_modules': ['tests.unrelated'], 'wedged_modules': []}],
            'blocked': {'kind': 'auto_merge_blocked', 'blocker': 'composition_gate'},
            'own_modules': {'tests.own'}, 'tried_bases': {'a' * 40}, **changes}


TAIL = 'FAIL: test_widget_width (tests.own.WidgetTest)\nAssertionError: 2 != 3'
OWN_RED = {'disposition': 'canonical_gate_failed', 'base': 'a' * 40, 'exit_code': 1,
           'failed_modules': ['tests.own'], 'wedged_modules': [],
           'canonical_result': {'exit_code': 1, 'output': 'x' * 5000 + TAIL}}


def own_red(**changes):
    return facts(**{'receipts': [OWN_RED], **changes})


EVIDENCE_TAIL = "AssertionError: [('test_gate_reissue', '1 forbidden-marker family hit(s)')]"
OWN_PATHS = ('agentos/gate_reissue.py', 'tests/test_gate_reissue.py')


def evidence_red(output=EVIDENCE_TAIL):
    return {'disposition': 'canonical_gate_failed', 'base': 'a' * 40, 'exit_code': 1,
            'failed_modules': ['tests.test_test_impact'], 'wedged_modules': [],
            'canonical_result': {'exit_code': 1, 'output': output}}


# A deploy-context proof the Build's own focused gate scope selected; the
# gate ran head 'c' * 40 against the receipt's base 'a' * 40.
PROOF = 'tools/postgres_delivery_redrive_cases.py'
SCOPE_TAIL = 'FAIL: redrive case 4\nAssertionError: redriven twice'
SCOPE = {'kind': 'focused', 'modules': ['tests.test_widget', PROOF], 'base_commit': 'a' * 40,
         'declarations_commit': 'c' * 40}


def scoped_red(scope=SCOPE, **changes):
    result = {'passed': False, 'failing_tests': [PROOF], **({'gate_scope': scope} if scope is not None else {})}
    return {'disposition': 'canonical_gate_failed', 'base': 'a' * 40, 'exit_code': 1,
            'failed_modules': [PROOF], 'wedged_modules': [],
            'canonical_result': {'exit_code': 1, 'output': 'z' * 5000 + SCOPE_TAIL},
            'gate_receipt': {'binding': {'head_commit': 'c' * 40}, 'result': result}, **changes}


UNBOUND_SCOPES = {'no scope': None, 'full scope': {'kind': 'full', 'base_commit': 'a' * 40},
                  'another base': {**SCOPE, 'base_commit': 'd' * 40},
                  'another head': {**SCOPE, 'declarations_commit': 'd' * 40},
                  'blocked scope': {**SCOPE, 'kind': 'blocked'}}

HOST_COMMAND = ['python3', '-m', 'unittest', 'tests.test_widget_host', '-v']
HOST_TAIL = 'FAIL: test_widget_on_host (tests.test_widget_host.HostTest)\nAssertionError: 0 != 1'


def host_red(mission_id='M1', head='f' * 40, results=None):
    if results is None:
        results = [{'criterion': 'host', 'command': HOST_COMMAND, 'passed': False, 'exit_code': 1,
                    'output_tail': 'y' * 5000 + HOST_TAIL},
                   {'criterion': 'other', 'command': ['python3', '-m', 'unittest', 'tests.test_ok'],
                    'passed': True, 'exit_code': 0, 'output_tail': 'OK'}]
    return {'disposition': 'protected_acceptance_failed', 'base': 'a' * 40, 'candidate': 'f' * 40,
            'exit_code': 1, 'failed_modules': [], 'wedged_modules': [],
            'protected_acceptance': {'passed': False, 'host_proofs': {
                'mission_id': mission_id, 'run_id': 'run', 'candidate_head': head, 'checked_head': 'c' * 40,
                'candidate_unchanged': True, 'results': results}}}


REMEDY = ('retained candidate', 'keep its code', 'change only what the failure shows',
          'writable_paths only when it is outside them', "preserving each assertion's intent",
          'every other success criterion', 'the composition gate runs it again',
          'Name no commit in any success criterion',
          'Request no delivery, model or effort override', 'ordinary approval')


class EligibilityTest(unittest.TestCase):
    def verdict(self, *, current_main='b' * 40, lineage=None, **changes):
        return reissue.eligible(**facts(**changes), current_main=current_main, lineage=lineage or {})

    def test_external_red_requires_uncovered_rearm_and_a_new_base(self):
        self.assertTrue(self.verdict())
        for changes in ({'rearm_available': True}, {'current_main': 'a' * 40},
                        {'current_main': 'invalid'}, {'current_main': None}, {'tried_bases': set()},
                        {'current_main': 'c' * 40, 'tried_bases': {'a' * 40, 'c' * 40}},
                        {'state': 'MERGED'}, {'blocked': None}):
            with self.subTest(changes=changes):
                self.assertFalse(self.verdict(**changes))

    def test_every_red_must_be_outside_the_builds_own_modules(self):
        external = facts()['receipts'][0]
        for field in ('failed_modules', 'wedged_modules'):
            own = {**external, field: ['tests.own']}
            self.assertFalse(self.verdict(receipts=[external, own]))
        self.assertTrue(self.verdict(receipts=[external, {**external, 'failed_modules': ['tests.another']}]))
        self.assertFalse(self.verdict(receipts=[{'disposition': 'stale_inputs'}]))
        self.assertFalse(self.verdict(receipts=[]))

    def test_operational_failures_include_fly_reconciliation(self):
        for reason in ('operational_failure', 'fly_gate_unavailable', 'infrastructure_blocked',
                       'fly_reconciliation_required'):
            proof = {'disposition': reason, 'failed_modules': [], 'wedged_modules': []}
            blocker = {'kind': 'auto_merge_blocked', 'why_now': f'blocked auto-merge: {reason}; stopped'}
            with self.subTest(reason=reason):
                self.assertTrue(self.verdict(receipts=[proof]))
                self.assertTrue(self.verdict(receipts=[], blocked=blocker))
                self.assertFalse(self.verdict(receipts=[proof], rearm_available=True))
                self.assertFalse(self.verdict(receipts=[proof], current_main='a' * 40))
                self.assertFalse(self.verdict(receipts=[{**proof, 'failed_modules': ['tests.own']}]))

    def test_lineage_and_successor_each_close_the_door(self):
        for reason in ('requested', 'successor', 'reissued', 'unobservable'):
            self.assertFalse(self.verdict(lineage={reason: True}))


def conflict_facts(**changes):
    return {'state': 'DRAFT_READY', 'reviewed_head': 'f' * 40,
            'conflict': {'outcome': 'declined', 'reason': 'protected_acceptance_failed',
                         'attempted_head': 'f' * 40, 'conflicts': list(OWN_PATHS)}, **changes}


class ConflictEligibilityTest(unittest.TestCase):
    def test_declines_other_than_landing_busy_use_the_same_spec_on_observed_main(self):
        for reason in ('protected_acceptance_failed', 'conflicts_not_baselines_only', 'new_reason'):
            known = conflict_facts()
            known['conflict']['reason'] = reason
            self.assertTrue(reissue.conflict_eligible(**known, current_main='b' * 40, lineage={}))
        # Unlike an unrelated gate red, a conflict decline needs no base movement.
        self.assertTrue(reissue.conflict_eligible(**known, current_main='f' * 40, lineage={}))

    def test_state_head_main_and_lineage_must_all_be_eligible(self):
        for changes in ({'state': 'MERGED'}, {'state': None}, {'reviewed_head': 'c' * 40},
                        {'reviewed_head': 'short'}, {'conflict': None}):
            with self.subTest(changes=changes):
                self.assertFalse(reissue.conflict_eligible(
                    **conflict_facts(**changes), current_main='b' * 40, lineage={}))
        for main in (None, '', 'origin/main', 'b' * 39, 'b' * 41):
            self.assertFalse(reissue.conflict_eligible(**conflict_facts(), current_main=main, lineage={}))
        for flag in ('requested', 'successor', 'reissued', 'unobservable'):
            self.assertFalse(reissue.conflict_eligible(
                **conflict_facts(), current_main='b' * 40, lineage={flag: True}))

    def test_only_a_reasoned_decline_bound_to_the_reviewed_head_qualifies(self):
        original = conflict_facts()['conflict']
        for changes in ({'outcome': 'failed'}, {'outcome': 'pushed'}, {'reason': 'landing_busy'},
                        {'reason': None}, {'reason': ''}, {'attempted_head': None},
                        {'attempted_head': 'e' * 40}):
            with self.subTest(changes=changes):
                self.assertFalse(reissue.conflict_eligible(
                    **conflict_facts(conflict={**original, **changes}), current_main='b' * 40, lineage={}))


class MainRedFactsTest(unittest.TestCase):
    """What the recovery sweep reads from the main-red triage of the newest failed gate."""

    CANDIDATE = 'c' * 40

    def facts(self, proofs, events=()):
        from agentos.storage.delivery_request import _main_red_facts
        tx = SimpleNamespace(produced_events=lambda run_id, kind: [
            SimpleNamespace(payload=payload) for payload in events if payload['kind'] == kind])
        return _main_red_facts(tx, 'run', proofs)

    def proof(self, *, disposition='canonical_gate_failed', created_at=None, candidate=None):
        return SimpleNamespace(id='p', created_at=created_at or utc_now(), payload={
            'disposition': disposition, 'candidate': candidate or self.CANDIDATE})

    def test_no_failed_gate_or_an_untriaged_kind_needs_no_wait(self):
        for proofs in ([], [self.proof(disposition='green')], [self.proof(disposition='canonical_gate_wedged')],
                       [self.proof(disposition='protected_acceptance_failed')]):
            with self.subTest(proofs=len(proofs)):
                self.assertEqual(self.facts(proofs), {'main_red': (), 'triage_settled': True})

    def test_a_fresh_failed_gate_waits_until_its_triage_reports_or_skips(self):
        self.assertEqual(self.facts([self.proof()]), {'main_red': (), 'triage_settled': False})
        complete = {'kind': 'main_red.triage_complete', 'candidate': self.CANDIDATE,
                    'main_red_modules': ['test_shared']}
        self.assertEqual(self.facts([self.proof()], [complete]),
                         {'main_red': ('test_shared',), 'triage_settled': True})
        skipped = {'kind': 'main_red.skipped', 'candidate': self.CANDIDATE, 'reason': 'triage_running'}
        self.assertEqual(self.facts([self.proof()], [skipped]), {'main_red': (), 'triage_settled': True})

    def test_another_gates_triage_does_not_count(self):
        other = {'kind': 'main_red.triage_complete', 'candidate': 'd' * 40, 'main_red_modules': ['test_shared']}
        self.assertEqual(self.facts([self.proof()], [other]), {'main_red': (), 'triage_settled': False})

    def test_a_finding_published_before_the_budget_ran_out_counts(self):
        found = {'kind': 'main.red', 'candidate': self.CANDIDATE, 'status': 'complete', 'module': 'test_shared'}
        self.assertEqual(self.facts([self.proof()], [found]),
                         {'main_red': ('test_shared',), 'triage_settled': False})

    def test_a_gate_older_than_the_triage_budget_no_longer_waits(self):
        self.assertEqual(self.facts([self.proof(created_at='2026-11-01T00:00:00.000Z')]),
                         {'main_red': (), 'triage_settled': True})


class CorrectiveEligibilityTest(unittest.TestCase):
    def verdict(self, *, lineage=None, **changes):
        return reissue.corrective_eligible(**own_red(**changes), lineage=lineage or {})

    def test_own_module_test_red_is_eligible_without_base_movement(self):
        self.assertTrue(self.verdict())

    def test_a_red_that_main_shares_is_not_the_builds_own(self):
        """2026-11-10: a Build was asked to correct two modules main had broken."""
        for spelling in ('tests.own', 'own'):
            with self.subTest(main_red=spelling):
                self.assertFalse(self.verdict(main_red=(spelling,)))
                # The unchanged re-issue takes it instead, once main moves.
                self.assertTrue(reissue.precheck(**own_red(main_red=(spelling,)), lineage={}))
                self.assertTrue(reissue.eligible(**own_red(main_red=(spelling,)),
                                                 current_main='b' * 40, lineage={}))
        self.assertTrue(self.verdict(main_red=('tests.elsewhere',)))
        self.assertFalse(reissue.precheck(**own_red(main_red=('tests.elsewhere',)), lineage={}))

    def test_a_second_own_red_stays_the_builds_own(self):
        both = {**OWN_RED, 'failed_modules': ['tests.own', 'tests.shared']}
        known = facts(receipts=[both], own_modules={'tests.own', 'tests.shared'}, main_red=('shared',))
        self.assertTrue(reissue.corrective_eligible(**known, lineage={}))
        message = reissue.corrective_message('M1', 'f' * 40, known['receipts'], known['own_modules'],
                                             main_red=known['main_red'])
        self.assertIn('including its own tests.own; main itself fails in tests.shared, so leave those alone',
                      message)

    def test_the_correction_waits_for_the_main_red_triage(self):
        self.assertFalse(self.verdict(triage_settled=False))
        self.assertTrue(self.verdict(triage_settled=True))
        self.assertTrue(self.verdict(tried_bases=set()))
        wedged = {**OWN_RED, 'disposition': 'canonical_gate_wedged', 'failed_modules': [],
                  'wedged_modules': ['tests.own']}
        self.assertTrue(self.verdict(receipts=[wedged]))
        external = facts()['receipts'][0]
        self.assertTrue(self.verdict(receipts=[OWN_RED, external]))
        for changes in ({'rearm_available': True}, {'state': 'MERGED'}, {'blocked': None},
                        {'blocked': {'kind': 'delivery_recovery'}}, {'receipts': []},
                        {'receipts': [external]}, {'own_modules': set()}):
            with self.subTest(changes=changes):
                self.assertFalse(self.verdict(**changes))

    def test_operational_or_environment_reds_are_never_corrective(self):
        for reason in ('operational_failure', 'fly_gate_unavailable', 'infrastructure_blocked',
                       'fly_reconciliation_required', 'stale_inputs'):
            for modules in ([], ['tests.own']):
                proof = {'disposition': reason, 'failed_modules': modules, 'wedged_modules': []}
                with self.subTest(reason=reason, modules=modules):
                    self.assertFalse(self.verdict(receipts=[proof]))
                    self.assertFalse(self.verdict(receipts=[OWN_RED, proof]))

    def test_lineage_and_successor_each_close_the_door(self):
        for reason in ('requested', 'successor', 'reissued', 'unobservable'):
            self.assertFalse(self.verdict(lineage={reason: True}))

    def test_message_quotes_the_receipts_bounded_tail(self):
        worktree = reissue.corrective_message('M1', 'f' * 40, [OWN_RED], {'tests.own'})
        self.assertIn(reissue.NO_NEW_CRITERIA, worktree)
        self.assertIn(TAIL, worktree)
        self.assertNotIn('x' * (reissue.OUTPUT_LIMIT + 1), worktree)
        deploy = {**OWN_RED, 'canonical_result': None,
                  'gate_receipt': {'result': {'failing_tests': ['tests.own.WidgetTest.test_widget_width']}}}
        self.assertIn('tests.own.WidgetTest.test_widget_width',
                      reissue.corrective_message('M1', 'f' * 40, [deploy], {'tests.own'}))
        with self.assertRaisesRegex(ValueError, 'reviewed_head_invalid'):
            reissue.corrective_message('M1', 'main', [OWN_RED], {'tests.own'})

    def test_red_in_a_bound_gate_scope_is_own(self):
        for proof in (scoped_red(), scoped_red(scope={**SCOPE, 'modules': ['tests.test_widget'],
                                                       'host_proof_modules': [PROOF]})):
            with self.subTest(scope=proof['gate_receipt']['result']['gate_scope']):
                self.assertFalse(reissue.precheck(**facts(receipts=[proof]), lineage={}))
                self.assertTrue(self.verdict(receipts=[proof]))
                self.assertTrue(self.verdict(receipts=[proof, facts()['receipts'][0]]))
                self.assertFalse(self.verdict(receipts=[proof], lineage={'requested': True}))
        message = reissue.corrective_message('M1', 'f' * 40, [scoped_red()], set())
        self.assertIn(f'including its own {PROOF}', message)
        self.assertIn(SCOPE_TAIL, message)
        self.assertNotIn('z' * (reissue.OUTPUT_LIMIT + 1), message)

    def test_red_outside_own_modules_and_bound_scope_keeps_the_reissue(self):
        for name, scope in UNBOUND_SCOPES.items():
            with self.subTest(scope=name):
                known = facts(receipts=[scoped_red(scope=scope)])
                self.assertTrue(reissue.precheck(**known, lineage={}))
                self.assertTrue(reissue.eligible(**known, current_main='b' * 40, lineage={}))
                self.assertFalse(reissue.corrective_eligible(**known, lineage={}))
        # A scope the gate bound to its own base and head that lists other
        # modules does not own this red either.
        other = scoped_red(scope={**SCOPE, 'modules': ['tests.test_widget']})
        self.assertTrue(reissue.precheck(**facts(receipts=[other]), lineage={}))

    def test_own_failing_host_proof_result_is_eligible(self):
        def verdict(proof, **narrow):
            return reissue.corrective_eligible(**facts(receipts=[proof]), lineage={}, **narrow)
        own = {'mission_id': 'M1', 'reviewed_head': 'f' * 40}
        self.assertTrue(verdict(host_red(), **own))
        self.assertTrue(verdict(host_red()))
        self.assertFalse(reissue.precheck(**facts(receipts=[host_red()]), lineage={}))
        self.assertFalse(reissue.corrective_eligible(**facts(receipts=[host_red()], rearm_available=True),
                                                     lineage={}, **own))
        self.assertFalse(reissue.corrective_eligible(**facts(receipts=[host_red()]), lineage={'requested': True},
                                                     **own))
        passing = [{'criterion': 'host', 'command': HOST_COMMAND, 'passed': True, 'exit_code': 0}]
        for proof, narrow in ((host_red(mission_id='M2'), own), (host_red(results=passing), own),
                              (host_red(results=[]), own), (host_red(head='e' * 40), {}),
                              (host_red(), {'mission_id': 'M1', 'reviewed_head': 'e' * 40}),
                              ({**host_red(), 'protected_acceptance': {'passed': False,
                                                                       'reason': 'host_proof_candidate_changed'}}, own),
                              ({**host_red(), 'disposition': 'canonical_gate_failed'}, own)):
            with self.subTest(proof=proof, narrow=narrow):
                self.assertFalse(verdict(proof, **narrow))
        # Another Mission's host proof beside the Build's own red is no longer own-only.
        self.assertFalse(verdict(host_red(mission_id='M2'), **own))
        self.assertFalse(reissue.corrective_eligible(**own_red(receipts=[OWN_RED, host_red(mission_id='M2')]),
                                                     lineage={}, **own))

    def test_host_proof_message_quotes_command_and_bounded_tail(self):
        message = reissue.corrective_message('M1', 'f' * 40, [host_red()], set())
        self.assertIn(' '.join(HOST_COMMAND), message)
        self.assertIn(HOST_TAIL, message)
        self.assertNotIn('y' * (reissue.OUTPUT_LIMIT + 1), message)
        self.assertNotIn('tests.test_ok', message)
        nested = host_red(results=[{'criterion': 'host', 'command': HOST_COMMAND, 'passed': False,
            'checks': [{'check': 'tests.test_widget_host', 'passed': False, 'output_tail': HOST_TAIL}]}])
        self.assertIn(HOST_TAIL, reissue.corrective_message('M1', 'f' * 40, [nested], set()))

    def test_message_states_the_remedy_rules(self):
        for receipts in ([OWN_RED], [scoped_red()], [host_red()]):
            message = reissue.corrective_message('M1', 'f' * 40, receipts, {'tests.own'})
            for required in REMEDY:
                with self.subTest(receipts=receipts[0]['disposition'], required=required):
                    self.assertIn(required, message)
            for forbidden in ('integrate_upstream', 'execution_effort', 'execution_model'):
                self.assertNotIn(forbidden, message)


class EvidenceOwnershipTest(unittest.TestCase):
    def assert_ownership(self, proof, expected, own_paths=OWN_PATHS):
        known = facts(receipts=[proof], own_paths=own_paths)
        self.assertNotIn('tests.test_test_impact', known['own_modules'])
        self.assertEqual(reissue.corrective_eligible(**known, lineage={}), expected)
        self.assertEqual(reissue.precheck(**known, lineage={}), not expected)
        self.assertEqual(reissue.eligible(**known, current_main='b' * 40, lineage={}), not expected)

    def test_test_impact_receipt_names_the_builds_own_test_file(self):
        self.assert_ownership(evidence_red(), True)
        self.assert_ownership(evidence_red(), False, own_paths=('agentos/gate_reissue.py',))
        self.assert_ownership(evidence_red(), False, own_paths=())

    def test_whole_paths_dotted_modules_and_bare_test_modules_are_own(self):
        for output in ('File "/repo/agentos/gate_reissue.py", line 10',
                       'AssertionError: agentos.gate_reissue',
                       'tests/test_gate_reissue.py:123: failed',
                       'tests.test_gate_reissue', EVIDENCE_TAIL):
            with self.subTest(output=output):
                proof = evidence_red(output)
                self.assert_ownership(proof, True)
                message = reissue.corrective_message('M1', 'f' * 40, [proof], {'tests.own'},
                                                      own_paths=OWN_PATHS)
                self.assertIn('including its own tests.test_test_impact', message)

    def test_longer_tokens_directories_and_bare_source_names_are_not_own(self):
        for output in ('test_gate_reissue_extra', 'extra_test_gate_reissue',
                       'agentos.gate_reissue_extra', 'extra.agentos.gate_reissue',
                       'agentos/gate_reissue.py.bak', 'other_agentos/gate_reissue.py',
                       'tests/test_gate_reissue.py_extra', 'gate_reissue',
                       'agentos/other.py', 'tests/test_other.py'):
            with self.subTest(output=output):
                self.assert_ownership(evidence_red(output), False)
        self.assert_ownership(evidence_red('tests/test_gate_reissue.py'), False, own_paths=('tests/',))

    def test_only_the_receipts_bounded_failure_tail_counts(self):
        self.assert_ownership(evidence_red(EVIDENCE_TAIL + '\n' + 'x' * reissue.OUTPUT_LIMIT), False)
        self.assert_ownership(evidence_red('x' * 5000 + EVIDENCE_TAIL), True)
        for proof in ({**evidence_red(), 'output_tail': 'unrelated failure'},
                      {**evidence_red(), 'output': 'unrelated failure'}):
            with self.subTest(proof=proof):
                self.assert_ownership(proof, False)
        for field in ('output_tail', 'output'):
            proof = {**evidence_red('unrelated failure'), field: EVIDENCE_TAIL}
            self.assert_ownership(proof, True)
        deploy = {**evidence_red(), 'canonical_result': None,
                  'gate_receipt': {'result': {'failing_tests': [EVIDENCE_TAIL]}}}
        self.assert_ownership(deploy, True)

    def test_deploy_receipt_failure_output_is_the_tail_before_failing_test_names(self):
        def deploy(**result):
            return {**evidence_red(), 'canonical_result': None, 'gate_receipt': {'result': {
                'failing_tests': ['tests.test_test_impact.ImpactTest.test_markers'], **result}}}
        rows = [{'test': 'tests.test_test_impact.ImpactTest.test_markers', 'module': 'tests.test_test_impact',
                 'output_tail': 'w' * 2000},
                {'test': 'tests.test_test_impact.ImpactTest.test_other', 'module': 'tests.test_test_impact',
                 'output_tail': EVIDENCE_TAIL}]
        tail = reissue._output_tail(deploy(failure_output=rows))
        self.assertTrue(tail.endswith('tests.test_test_impact.ImpactTest.test_other:\n' + EVIDENCE_TAIL), tail)
        self.assertEqual(len(tail), reissue.OUTPUT_LIMIT)
        self.assertNotIn('ImpactTest.test_markers', tail)
        for result in ({}, {'failure_output': []}, {'failure_output': [{'test': 'x', 'output_tail': ' '}]}):
            with self.subTest(result=result):
                self.assertEqual(reissue._output_tail(deploy(**result)),
                                 'tests.test_test_impact.ImpactTest.test_markers')

    def test_all_retained_failure_output_names_the_builds_own_test_module(self):
        rows = [{'test': 'tests.test_test_impact.ImpactTest.test_markers', 'module': 'tests.test_test_impact',
                 'output_tail': EVIDENCE_TAIL},
                {'test': 'tests.test_test_impact.ImpactTest.test_other', 'module': 'tests.test_test_impact',
                 'output_tail': 'x' * 2000}]
        deploy = {**evidence_red(), 'canonical_result': None, 'gate_receipt': {'result': {
            'failing_tests': [row['test'] for row in rows], 'failure_output': rows}}}
        # The owning row sits outside the 1500-character tail but inside the retained output.
        self.assertNotIn(EVIDENCE_TAIL, reissue._output_tail(deploy))
        self.assert_ownership(deploy, True)
        self.assert_ownership(deploy, False, own_paths=('agentos/gate_reissue.py',))
        unrelated = {**deploy, 'gate_receipt': {'result': {'failure_output': [{**rows[0], 'output_tail': 'boom'}]}}}
        self.assert_ownership(unrelated, False)

    def test_other_receipts_evidence_does_not_make_a_red_own(self):
        unrelated = evidence_red('unrelated failure')
        green = {**evidence_red(), 'disposition': 'green', 'failed_modules': []}
        known = facts(receipts=[unrelated, green], own_paths=OWN_PATHS)
        self.assertFalse(reissue.corrective_eligible(**known, lineage={}))
        self.assertTrue(reissue.precheck(**known, lineage={}))
        self.assertNotIn('including its own', reissue.corrective_message(
            'M1', 'f' * 40, [unrelated, green], set(), own_paths=OWN_PATHS))


class ReplyTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.service.submit_spec = mock.Mock(side_effect=AssertionError('submit_spec'))
        self.repository = {'root': str(self.root), 'slug': 'fixture/repo',
                           'base_branch': 'main', 'base_commit': 'a' * 40}
        self.parsed = {'kind': 'proposal', 'text': 'Retain the bounded change', 'mission':
            _spec(size_judgment='docs-only', executor=None, planning_effort=None, reviewer_tier=None,
                  delivery={'title': 'Document widget', 'endpoint': 'pull_request'})}
        self.conversation = self.graph.put_node('Conversation', {'engine': 'codex', 'repository': self.repository,
            'turns': [], 'engine_mix': {'planning': 'codex', 'execution': 'auto', 'review': 'auto'},
            'available_execution_engines': ['claude', 'codex'], 'execution_role': None}, {'creator': 'oracle'})
        idea = self.graph.put_node('Idea', {'text': 'Document widget'}, {'creator': 'fixture'})
        self.graph.put_edge(self.conversation.id, idea.id, 'derived_from')
        self.planner = Planner(self.graph, {}, execution_engines={'claude', 'codex'})
        history = mock.patch('agentos.oracle.planner._routing_history', return_value=({}, [], []))
        history.start()
        self.addCleanup(history.stop)
        payload = self.planner._canonical_mission(self.conversation, deepcopy(self.parsed))
        self.predecessor = self.graph.put_node('Mission', payload, {'creator': 'oracle'})
        self.graph.put_edge(self.conversation.id, self.predecessor.id, 'proposes')
        self.run = self.graph.put_node('Run', {'allocation': {}}, {'creator': 'fixture'})
        self.graph.put_edge(self.predecessor.id, self.run.id, 'executed_as')

    def queue(self, **changes):
        return reissue.queue(self.service, self.predecessor.id, self.run.id, 'f' * 40,
            current_main='b' * 40, facts=lambda tx: facts(**changes))

    def correct(self, **changes):
        return reissue.correct(self.service, self.predecessor.id, self.run.id, 'f' * 40,
            facts=lambda tx: own_red(**changes))

    def markers(self, kind):
        return self.graph.produced_events(self.run.id, kind=kind)

    def conflict_event(self, **changes):
        event = self.graph.put_node('Event', {'kind': 'delivery.baselines_conflict_resolution',
            **conflict_facts()['conflict'], **changes}, {'creator': 'agentos'})
        self.graph.put_edge(self.run.id, event.id, 'produced')
        return event

    def conflict_redrive_setup(self):
        """Use real native graph lineage, conflict facts and admission; the Build's delivery rows are stubbed."""
        from agentos.storage import delivery_request
        self.conflict_event()
        pr = self.graph.put_node('PullRequest', {'number': 7, 'url': 'https://github.com/fixture/repo/pull/7',
            'repository': 'fixture/repo', 'head_branch': 'agentos/build', 'head_commit': 'f' * 40},
            {'creator': 'fixture'})
        self.graph.put_edge(self.run.id, pr.id, 'delivered_as')
        self.card = self.graph.put_node('Decision', {'kind': 'delivery_recovery', 'run_id': self.run.id,
            'delivery_mode': 'recover', 'delivery_episode': f'{self.run.id}:{"f" * 40}',
            'reviewed_head': 'f' * 40, 'pr_url': pr.payload['url'], 'pr_number': 7,
            'repository': 'fixture/repo', 'options': ['resume', 'defer']}, {'creator': 'agentos'})
        self.graph.put_edge(self.card.id, self.predecessor.id, 'decides')
        remote = mock.Mock()
        remote.resolve_merge_inputs.return_value = {'base': 'b' * 40}
        self.service.remote_factory = mock.Mock(return_value=remote)
        self.service.merge_grants = SimpleNamespace(automatic=mock.Mock(return_value={'active': True}))
        self.service._mission_row = mock.Mock(return_value={'state': 'DRAFT_READY', 'blocked_reason': 'conflict'})
        self.conflict_seams = ExitStack()
        self.addCleanup(self.conflict_seams.close)
        for patch in (
            mock.patch.object(reissue, '_job_result', return_value=None),
            mock.patch.object(delivery_request, 'binding', return_value=(self.predecessor, self.run, pr)),
            mock.patch('agentos.storage.delivery_decisions.mission_row', return_value={'state': 'DRAFT_READY'}),
            mock.patch('agentos.storage.delivery_recovery_cards.reviewed'),
            mock.patch('agentos.storage.delivery_recovery_cards.related', side_effect=lambda tx, identity,
                       relation, direction='out': [node for _, node in self.graph.neighbors(
                           identity, edge_type=relation, direction=direction)]),
        ):
            self.conflict_seams.enter_context(patch)
        return remote

    def conflict_sweep(self):
        from agentos.storage import delivery_request
        return delivery_request.redrive(self.service, self.predecessor.id, self.card,
            {'observed': True, 'decision_id': self.card.id, 'automatic_action': False, 'read_only': True})

    def test_recover_card_queues_one_system_conflict_reply_and_preserves_owner_card(self):
        remote = self.conflict_redrive_setup()
        original_card = deepcopy(self.card.payload)
        with mock.patch.object(reissue, '_accept_reply') as accept:
            result = self.conflict_sweep()
            self.assertTrue(result['automatic_action'])
            self.assertFalse(result['read_only'])
            self.assertEqual(result['decision_id'], self.card.id)
            self.assertNotIn('gate_reissue', self.conflict_sweep())
        accept.assert_called_once()
        request, meta = accept.call_args.args[2:]
        self.assertEqual(request['actor'], 'agentos')
        self.assertEqual(request['conversation_id'], self.conversation.id)
        for text in (self.predecessor.id, 'f' * 40, 'b' * 40, 'origin/main', 'repository.base_commit',
                     'retained candidate', 'Re-apply', 'same outcome', *OWN_PATHS):
            self.assertIn(text, request['message'])
        remote.resolve_merge_inputs.assert_called_once()
        self.assertEqual(meta['source_kind'], reissue.METHOD)
        marker = self.markers(reissue.REQUESTED)[0]
        self.assertEqual(marker.payload['job_id'], result['gate_reissue']['job_id'])
        self.assertEqual(marker.payload['current_main'], 'b' * 40)
        self.assertEqual(marker.payload['conflicts'], list(OWN_PATHS))
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])
        self.assertEqual(self.graph.require(self.card.id).payload, original_card)
        self.assertEqual(self.graph.neighbors(self.card.id, edge_type='answers', direction='in'), [])

    def test_conflict_reply_respects_an_existing_reissue_marker(self):
        self.assert_conflict_budget_spent(self.queue)

    def test_conflict_reply_respects_an_existing_corrective_marker(self):
        self.assert_conflict_budget_spent(self.correct)

    def assert_conflict_budget_spent(self, first):
        with mock.patch.object(reissue, '_accept_reply'):
            self.assertIsNotNone(first())
        remote = self.conflict_redrive_setup()
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertNotIn('gate_reissue', self.conflict_sweep())
        accept.assert_not_called()
        remote.resolve_merge_inputs.assert_not_called()

    def test_latest_conflict_event_controls_admission_and_busy_never_spends_the_reply(self):
        remote = self.conflict_redrive_setup()
        with mock.patch.object(reissue, '_accept_reply') as accept:
            for changes in ({'reason': 'landing_busy', 'attempted_head': None},
                            {'outcome': 'failed'}, {'outcome': 'pushed'}, {'attempted_head': 'e' * 40}):
                self.conflict_event(**changes)
                self.assertNotIn('gate_reissue', self.conflict_sweep())
            accept.assert_not_called()
            remote.resolve_merge_inputs.assert_not_called()
            self.conflict_event(reason='another_decline')
            self.assertIn('gate_reissue', self.conflict_sweep())
        accept.assert_called_once()

    def test_uncovered_recover_card_reads_no_remote_and_queues_nothing(self):
        remote = self.conflict_redrive_setup()
        self.service.merge_grants.automatic.return_value = None
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertNotIn('gate_reissue', self.conflict_sweep())
        accept.assert_not_called()
        remote.resolve_merge_inputs.assert_not_called()

    def test_conflict_is_rechecked_in_the_queue_transaction_after_the_remote_read(self):
        remote = self.conflict_redrive_setup()

        def changed(record):
            self.conflict_event(outcome='pushed')
            return {'base': 'b' * 40}
        remote.resolve_merge_inputs.side_effect = changed
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertNotIn('gate_reissue', self.conflict_sweep())
        accept.assert_not_called()
        self.assertEqual(self.markers(reissue.REQUESTED), [])

    def test_unobservable_or_short_main_never_spends_the_conflict_reply(self):
        remote = self.conflict_redrive_setup()
        with mock.patch.object(reissue, '_accept_reply') as accept:
            remote.resolve_merge_inputs.side_effect = RuntimeError('remote unavailable')
            self.assertNotIn('gate_reissue', self.conflict_sweep())
            remote.resolve_merge_inputs.side_effect = None
            remote.resolve_merge_inputs.return_value = {'base': 'short'}
            self.assertNotIn('gate_reissue', self.conflict_sweep())
        accept.assert_not_called()
        self.assertEqual(self.markers(reissue.REQUESTED), [])

    def test_conflict_reply_publishes_a_successor_with_the_existing_reissue_method(self):
        self.conflict_redrive_setup()
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = self.conflict_sweep()['gate_reissue']
        self.conflict_seams.close()
        self.assert_reply_publication(queued, accept.call_args.args[2])

    def test_non_settlement_conflict_observation_redrives_its_recover_card(self):
        from agentos.service import MissionService
        remote = self.conflict_redrive_setup()
        self.service._mission_row.return_value['run_id'] = self.run.id
        remote.observe_pull_request.return_value = {'state': 'OPEN', 'mergeable': 'CONFLICTING'}
        # No checkout at the allocation root: the base-commit read fails before
        # starting git, so no base commit is observed and no process runs.
        real_observer = self.service._delivery_observer

        def present_checkout(run):
            observer, missing = real_observer(run)
            return (*observer[:3], True), missing
        with mock.patch.object(self.service, '_receipt_for', return_value=None), \
                mock.patch.object(self.service, '_delivery_observer', side_effect=present_checkout), \
                mock.patch.object(self.service, '_approved_review_head', return_value='f' * 40), \
                mock.patch('agentos.service.WorktreeAllocation.from_dict',
                           return_value=SimpleNamespace(repository_root=str(self.root / 'no-checkout'))), \
                mock.patch.object(self.service, '_delivery_poll_state', return_value=(None, None)), \
                mock.patch.object(self.service, '_record_delivery_poll'), \
                mock.patch.object(self.service.delivery, '_record_pull_request_observation'), \
                mock.patch.object(MissionService, '_recorded_lane', return_value={'workflow_mode': 'guarded'}), \
                mock.patch.object(self.service, '_attempt_baselines_conflict_resolution', return_value=None), \
                mock.patch.object(self.service.delivery, '_delivery_recovery_decision',
                                  return_value=(self.card, False)) as recovery, \
                mock.patch.object(reissue, '_accept_reply') as accept:
            result = self.service.observe_draft_ready(self.predecessor.id, settlement_only=False)
        self.assertIn('gate_reissue', result)
        self.assertEqual(result['decision_id'], self.card.id)
        self.assertEqual(recovery.call_args.kwargs['mode'], 'recover')
        accept.assert_called_once()

    def test_conflict_reply_gets_the_existing_once_only_message_follow_up(self):
        self.conflict_redrive_setup()
        with mock.patch.object(reissue, '_accept_reply'):
            queued = self.conflict_sweep()['gate_reissue']
        revision = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
        self.graph.put_edge(revision.id, self.conversation.id, 'supersedes')
        result = {'conversation_id': revision.id, 'message': 'Ready to publish.'}
        with mock.patch.object(reissue, '_job_result', side_effect=lambda service, job:
                               result if job == queued['job_id'] else None), \
                mock.patch.object(reissue, '_conversation_has_job', return_value=False), \
                mock.patch.object(reissue, '_accept_reply') as accept:
            self.conflict_sweep()
            self.conflict_sweep()
        accept.assert_called_once()
        self.assertEqual(accept.call_args.args[2]['actor'], 'agentos')
        self.assertEqual(accept.call_args.args[2]['conversation_id'], revision.id)
        markers = self.markers(reissue.REQUESTED)
        self.assertEqual(len(markers), 2)
        self.assertEqual(markers[-1].payload['follow_up_of'], queued['event_id'])

    def message_reply(self, kind=reissue.REQUESTED):
        revision = self.graph.put_node('Conversation', {'engine': 'claude'}, {'creator': 'oracle'})
        marker = self.graph.put_node('Event', {'kind': kind, 'at': utc_now(),
            'mission_id': self.predecessor.id, 'run_id': self.run.id, 'job_id': f'job-{revision.id}',
            'conversation_id': self.conversation.id}, {'creator': 'agentos'})
        self.graph.put_edge(self.run.id, marker.id, 'produced')
        self.graph.put_edge(revision.id, self.conversation.id, 'supersedes')
        return marker, revision

    def delivery_sweep(self):
        from agentos import policy
        from agentos.storage import delivery_request
        # Only the rearm limit and delay are fixture values. Every other key,
        # including the database statement budget, keeps its real policy value:
        # a blanket 3 here made every native statement time out after 3 ms.
        rearm = {'github.automerge_rearm_limit': 3, 'github.automerge_rearm_delay_seconds': 3}
        real_get_int = policy.get_int

        def get_int(key, *args, **kwargs):
            return rearm[key] if key in rearm else real_get_int(key, *args, **kwargs)
        with mock.patch('agentos.policy.get_int', side_effect=get_int), \
                mock.patch.object(delivery_request, '_reissue_facts', return_value=facts(state='DELIVERED')):
            # Eligibility returns early, after linking and following up.
            delivery_request._gate_reissue(self.service, self.predecessor.id,
                                          SimpleNamespace(payload={'run_id': self.run.id}))

    def test_sweep_follows_up_each_gate_kind_once_without_following_a_follow_up(self):
        for kind, method in reissue.METHODS.items():
            with self.subTest(kind=kind):
                original, revision = self.message_reply(kind)
                results = {original.payload['job_id']: {'conversation_id': revision.id,
                                                       'message': 'I have described the retained spec.'}}

                def accepted(service, job_id, request, meta):
                    self.assertFalse(self.graph.database.transaction_active)
                    follow = next(node for node in self.markers(kind)
                                  if node.payload.get('follow_up_of') == original.id)
                    self.assertEqual(follow.payload, {'kind': kind, 'at': follow.payload['at'],
                        'mission_id': self.predecessor.id, 'run_id': self.run.id, 'job_id': job_id,
                        'conversation_id': revision.id, 'follow_up_of': original.id})
                    self.assertTrue(follow.payload['at'])
                    self.assertEqual(follow.provenance['creator'], 'agentos')
                    self.assertNotEqual(job_id, original.payload['job_id'])
                    self.assertEqual(set(request), {'conversation_id', 'message', 'actor'})
                    self.assertEqual(request['conversation_id'], revision.id)
                    self.assertEqual(request['actor'], 'agentos')
                    self.assertIn(f'Build {self.predecessor.id}', request['message'])
                    self.assertIn('publish the spec you described as a proposal now', request['message'])
                    self.assertIn('Do not ask a question', request['message'])
                    self.assertNotIn('?', request['message'])
                    self.assertEqual(meta, {'source_kind': method, 'actor': 'agentos',
                        'conversation_id': revision.id, 'submitted_text': request['message'],
                        'engine': 'claude', f'{method}_event': follow.id})
                    newer = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
                    self.graph.put_edge(newer.id, revision.id, 'supersedes')
                    results[job_id] = {'conversation_id': newer.id, 'message': 'Still describing the spec.'}

                with mock.patch.object(reissue, '_accept_reply', side_effect=accepted) as accept, \
                        mock.patch.object(reissue, '_job_result', side_effect=lambda service, job: results.get(job)), \
                        mock.patch.object(reissue, '_conversation_has_job', return_value=False) as lookup:
                    self.delivery_sweep()
                    self.delivery_sweep()
                    reissue.follow_up(self.service, self.predecessor.id, self.run.id)
                accept.assert_called_once()
                lookup.assert_called_once_with(mock.ANY, revision.id)
                self.assertEqual(len(self.markers(kind)), 2)
        self.service.submit_spec.assert_not_called()

    def test_follow_up_refuses_any_associated_job_or_newer_conversation(self):
        for kind in reissue.METHODS:
            original, revision = self.message_reply(kind)
            result = {'conversation_id': revision.id, 'message': 'Ready to publish.'}
            with self.subTest(kind=kind), mock.patch.object(reissue, '_accept_reply') as accept, \
                    mock.patch.object(reissue, '_job_result', side_effect=lambda service, job:
                                      result if job == original.payload['job_id'] else None), \
                    mock.patch.object(reissue, '_conversation_has_job', return_value=True) as lookup:
                reissue.follow_up(self.service, self.predecessor.id, self.run.id)
                lookup.assert_called_once_with(mock.ANY, revision.id)
                lookup.reset_mock()
                lookup.return_value = False
                newer = self.graph.put_node('Conversation', {}, {'creator': 'owner'})
                self.graph.put_edge(newer.id, revision.id, 'supersedes')
                reissue.follow_up(self.service, self.predecessor.id, self.run.id)
                lookup.assert_not_called()
            accept.assert_not_called()
            self.assertEqual([node.id for node in self.markers(kind)], [original.id])

    def test_follow_up_requires_a_message_only_result_in_its_conversation_lineage(self):
        original, revision = self.message_reply()
        from agentos.graph import GraphError
        foreign = self.graph.put_node('Conversation', {}, {'creator': 'owner'})
        wrong_type = self.graph.put_node('Event', {'kind': 'fixture'}, {'creator': 'fixture'})
        # The native store refuses a non-Conversation in a Conversation lineage outright.
        with self.assertRaisesRegex(GraphError, 'conversation.lineage_project_mismatch'):
            self.graph.put_edge(wrong_type.id, self.conversation.id, 'supersedes')
        invalid = [None, [], {}, {'conversation_id': revision.id},
                   {'conversation_id': revision.id, 'message': ''},
                   {'conversation_id': revision.id, 'message': '  '},
                   {'conversation_id': revision.id, 'message': ['text']},
                   {'message': 'text'}, {'conversation_id': 'missing', 'message': 'text'},
                   {'conversation_id': foreign.id, 'message': 'text'},
                   {'conversation_id': wrong_type.id, 'message': 'text'}]
        with mock.patch.object(reissue, '_accept_reply') as accept, \
                mock.patch.object(reissue, '_job_result') as job, \
                mock.patch.object(reissue, '_conversation_has_job', return_value=False) as lookup:
            for result in invalid:
                with self.subTest(result=result):
                    job.return_value = result
                    reissue.follow_up(self.service, self.predecessor.id, self.run.id)
            job.reset_mock()
            reissue.follow_up(self.service, 'another-mission', self.run.id)
            job.assert_not_called()
        accept.assert_not_called()
        lookup.assert_not_called()
        self.assertEqual([node.id for node in self.markers(reissue.REQUESTED)], [original.id])

    def test_follow_up_is_spent_by_either_marker_kind_even_if_acceptance_stops(self):
        original, revision = self.message_reply()
        result = {'conversation_id': revision.id, 'message': 'The spec is ready.'}
        with mock.patch.object(reissue, '_accept_reply', side_effect=RuntimeError('stopped')) as accept, \
                mock.patch.object(reissue, '_job_result', return_value=result), \
                mock.patch.object(reissue, '_conversation_has_job', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                reissue.follow_up(self.service, self.predecessor.id, self.run.id)
            reissue.follow_up(self.service, self.predecessor.id, self.run.id)
        accept.assert_called_once()
        # An existing marker of the other kind also spends the original's follow-up.
        other = self.graph.put_node('Run', {}, {'creator': 'fixture'})
        self.graph.put_edge(other.id, original.id, 'produced')
        follow = self.graph.put_node('Event', {'kind': reissue.CORRECTIVE_REQUESTED,
            'mission_id': self.predecessor.id, 'follow_up_of': original.id}, {'creator': 'agentos'})
        self.graph.put_edge(other.id, follow.id, 'produced')
        with mock.patch.object(reissue, '_accept_reply') as accept, \
                mock.patch.object(reissue, '_job_result', return_value=result), \
                mock.patch.object(reissue, '_conversation_has_job', return_value=False):
            reissue.follow_up(self.service, self.predecessor.id, other.id)
        accept.assert_not_called()

    def test_published_original_and_follow_up_link_with_the_original_method(self):
        for kind, method in reissue.METHODS.items():
            for follow_up in (False, True):
                with self.subTest(kind=kind, follow_up=follow_up):
                    original, revision = self.message_reply(kind)
                    results = {original.payload['job_id']: {'conversation_id': revision.id, 'message': 'Spec ready.'}}
                    with mock.patch.object(reissue, '_accept_reply') as accept, \
                            mock.patch.object(reissue, '_job_result', side_effect=lambda service, job: results.get(job)), \
                            mock.patch.object(reissue, '_conversation_has_job', return_value=False):
                        if follow_up:
                            reissue.follow_up(self.service, self.predecessor.id, self.run.id)
                            accept.assert_called_once()
                            job_id = accept.call_args.args[1]
                            parent = revision
                            revision = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
                            self.graph.put_edge(revision.id, parent.id, 'supersedes')
                        else:
                            job_id = original.payload['job_id']
                        successor = self.graph.put_node('Mission', dict(self.predecessor.payload),
                            {'creator': 'oracle', 'planning_job': job_id})
                        self.graph.put_edge(revision.id, successor.id, 'proposes')
                        results[job_id] = {'conversation_id': revision.id, 'mission_id': successor.id,
                                           'message': 'Published the spec.'}
                        accept.reset_mock()
                        self.delivery_sweep()
                        self.delivery_sweep()
                        accept.assert_not_called()
                    links = self.graph.neighbors(successor.id, edge_type='supersedes')
                    self.assertEqual([(edge.method, node.id) for edge, node in links],
                                     [(method, self.predecessor.id)])

    def test_job_lookup_is_a_bounded_native_read_of_any_conversation_job(self):
        tx = SimpleNamespace(conn=mock.MagicMock(), scope=SimpleNamespace(workspace='workspace'), project='project')
        with mock.patch('agentos.storage.database.require_project') as require:
            for row in (None, {'present': 1}):
                tx.conn.execute.return_value.fetchone.return_value = row
                self.assertEqual(reissue._conversation_has_job(tx, 'conversation'), row is not None)
        require.assert_called_with(tx.conn, tx.scope, tx.project)
        sql, parameters = tx.conn.execute.call_args.args
        self.assertIn('LIMIT 1', sql)
        self.assertIn("association_type='conversation'", sql)
        self.assertNotIn('status', sql)
        self.assertNotIn('kind=', sql)
        self.assertEqual(parameters, ('workspace', 'project', 'conversation'))

    def test_only_a_done_reply_exposes_a_result_for_follow_up(self):
        graph = SimpleNamespace(blobs=object())
        result = {'conversation_id': 'revision', 'message': 'Spec ready.'}
        with mock.patch('agentos.storage.job_views.JobViews') as views:
            for kind, status in (('reply', 'done'), ('reply', 'error'), ('reply', 'running'),
                                 ('reply', 'queued'), ('plan', 'done')):
                views.return_value.read.return_value = {'kind': kind, 'status': status, 'result': result}
                self.assertEqual(reissue._job_result(SimpleNamespace(graph=graph), 'job'),
                                 result if kind == 'reply' and status == 'done' else None)

    def test_own_module_red_queues_one_corrective_reply_on_own_conversation(self):
        def accepted(service, job_id, request, meta):
            # The Run's Event names this Job and is committed before acceptance.
            self.assertFalse(self.graph.database.transaction_active)
            markers = self.markers(reissue.CORRECTIVE_REQUESTED)
            self.assertEqual([node.payload['job_id'] for node in markers], [job_id])
            self.assertEqual(markers[0].provenance['creator'], 'agentos')
            self.assertEqual(markers[0].payload['own_red_modules'], ['tests.own'])
            self.assertEqual(meta['gate_corrective_event'], markers[0].id)
            self.assertEqual(meta['source_kind'], reissue.CORRECTIVE_METHOD)
        with mock.patch.object(reissue, '_accept_reply', side_effect=accepted) as accept:
            queued = self.correct()
            self.assertIsNotNone(queued)
            self.assertIsNone(self.correct())
            self.assertIsNone(self.queue())
        accept.assert_called_once()
        _service, job_id, request, _meta = accept.call_args.args
        self.assertEqual(queued['job_id'], job_id)
        self.assertEqual(queued['event_id'], self.markers(reissue.CORRECTIVE_REQUESTED)[0].id)
        self.assertEqual(self.markers(reissue.REQUESTED), [])
        self.assertEqual(request, {'conversation_id': self.conversation.id, 'actor': 'agentos',
                                   'message': request['message']})
        message = request['message']
        for required in ('tests.own', TAIL, 'f' * 40, 'except where this failure requires',
                         'failing test module, deploy-context proof or host proof', *REMEDY):
            self.assertIn(required, message)
        for forbidden in ('integrate_upstream', 'execution_effort', 'execution_model'):
            self.assertNotIn(forbidden, message)
        self.service.submit_spec.assert_not_called()

    def assert_one_corrective_reply(self, receipts, *required):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = self.correct(receipts=receipts)
            self.assertIsNotNone(queued)
            # A second sweep of the same lineage queues neither kind.
            self.assertIsNone(self.correct(receipts=receipts))
            self.assertIsNone(self.queue())
            self.assertIsNone(self.queue(receipts=[scoped_red(scope=None)]))
        accept.assert_called_once()
        self.assertEqual(accept.call_args.args[3]['source_kind'], reissue.CORRECTIVE_METHOD)
        markers = self.markers(reissue.CORRECTIVE_REQUESTED)
        self.assertEqual([node.id for node in markers], [queued['event_id']])
        self.assertEqual(self.markers(reissue.REQUESTED), [])
        message = accept.call_args.args[2]['message']
        for text in (*required, *REMEDY):
            self.assertIn(text, message)
        return markers[0], message

    def test_bound_scope_red_queues_one_corrective_reply(self):
        marker, message = self.assert_one_corrective_reply([scoped_red()], PROOF, SCOPE_TAIL)
        self.assertEqual(marker.payload['own_red_modules'], [PROOF])
        self.assertEqual(marker.payload['failed_host_proofs'], [])
        self.assertNotIn('z' * (reissue.OUTPUT_LIMIT + 1), message)

    def test_evidence_owned_red_queues_one_corrective_reply(self):
        known = facts(receipts=[evidence_red()], own_paths=OWN_PATHS)
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = reissue.correct(self.service, self.predecessor.id, self.run.id, 'f' * 40,
                                     facts=lambda tx: known)
            self.assertIsNotNone(queued)
            self.assertIsNone(reissue.correct(self.service, self.predecessor.id, self.run.id, 'f' * 40,
                                              facts=lambda tx: known))
            self.assertIsNone(self.queue())
        accept.assert_called_once()
        marker = self.markers(reissue.CORRECTIVE_REQUESTED)[0]
        self.assertEqual(marker.payload['own_red_modules'], ['tests.test_test_impact'])
        self.assertEqual(marker.payload['red_modules'], ['tests.test_test_impact'])
        self.assertIn('including its own tests.test_test_impact', accept.call_args.args[2]['message'])
        self.assertIn(EVIDENCE_TAIL, accept.call_args.args[2]['message'])

    def test_correct_accepts_explicit_own_paths_when_facts_omit_them(self):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNotNone(reissue.correct(
                self.service, self.predecessor.id, self.run.id, 'f' * 40, own_paths=OWN_PATHS,
                facts=lambda tx: facts(receipts=[evidence_red()])))
        accept.assert_called_once()
        self.assertIn('including its own tests.test_test_impact', accept.call_args.args[2]['message'])

    def test_own_host_proof_failure_queues_one_corrective_reply(self):
        marker, message = self.assert_one_corrective_reply(
            [host_red(mission_id=self.predecessor.id)], ' '.join(HOST_COMMAND), HOST_TAIL)
        self.assertEqual(marker.payload['failed_host_proofs'], [' '.join(HOST_COMMAND)])
        self.assertEqual(marker.payload['red_modules'], [])
        self.assertNotIn('y' * (reissue.OUTPUT_LIMIT + 1), message)

    def test_foreign_or_passing_host_proof_queues_no_reply(self):
        passing = [{'criterion': 'host', 'command': HOST_COMMAND, 'passed': True, 'exit_code': 0}]
        with mock.patch.object(reissue, '_accept_reply') as accept:
            for proof in (host_red(mission_id='another-mission'), host_red(mission_id=self.predecessor.id,
                                                                            results=passing)):
                with self.subTest(proof=proof):
                    self.assertIsNone(self.correct(receipts=[proof]))
                    self.assertIsNone(self.queue(receipts=[proof]))
        accept.assert_not_called()
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])

    def test_red_outside_a_bound_scope_queues_the_unchanged_reissue(self):
        for name, scope in UNBOUND_SCOPES.items():
            with self.subTest(scope=name), mock.patch.object(reissue, '_accept_reply') as accept:
                run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
                conversation = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
                mission = self.graph.put_node('Mission', dict(self.predecessor.payload), {'creator': 'oracle'})
                self.graph.put_edge(conversation.id, mission.id, 'proposes')
                self.graph.put_edge(mission.id, run.id, 'executed_as')
                known = lambda tx: facts(receipts=[scoped_red(scope=scope)])
                self.assertIsNone(reissue.correct(self.service, mission.id, run.id, 'f' * 40, facts=known))
                self.assertIsNotNone(reissue.queue(self.service, mission.id, run.id, 'f' * 40,
                                                   current_main='b' * 40, facts=known))
                accept.assert_called_once()
                self.assertEqual(accept.call_args.args[2]['message'], reissue.reply_message(mission.id, 'f' * 40))
                self.assertEqual(self.graph.produced_events(run.id, kind=reissue.CORRECTIVE_REQUESTED), [])

    def test_a_reissued_lineage_never_queues_a_corrective_reply(self):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNotNone(self.queue())
            self.assertIsNone(self.correct())
        accept.assert_called_once()
        self.assertEqual(accept.call_args.args[3]['source_kind'], reissue.METHOD)
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])

    def test_a_corrected_successor_closes_both_kinds_and_links_by_its_method(self):
        with mock.patch.object(reissue, '_accept_reply'):
            queued = self.correct()
        successor = self.graph.put_node('Mission', dict(self.predecessor.payload),
                                        {'creator': 'oracle', 'planning_job': queued['job_id']})
        revision = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
        self.graph.put_edge(revision.id, successor.id, 'proposes')
        self.graph.put_edge(revision.id, self.conversation.id, 'supersedes')
        result = {'mission_id': successor.id, 'conversation_id': revision.id}
        with mock.patch.object(reissue, '_job_result', return_value=result):
            reissue.link_successor(self.service, self.predecessor.id, self.run.id)
            reissue.link_successor(self.service, self.predecessor.id, self.run.id)
        links = self.graph.neighbors(successor.id, edge_type='supersedes')
        self.assertEqual([(edge.method, node.id) for edge, node in links],
                         [(reissue.CORRECTIVE_METHOD, self.predecessor.id)])
        run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
        self.graph.put_edge(successor.id, run.id, 'executed_as')
        with mock.patch.object(reissue, '_accept_reply') as accept:
            for kind in (reissue.queue, reissue.correct):
                for mission_id, run_id in ((self.predecessor.id, self.run.id), (successor.id, run.id)):
                    with self.subTest(kind=kind.__name__, mission=mission_id):
                        if kind is reissue.queue:
                            self.assertIsNone(kind(self.service, mission_id, run_id, 'f' * 40,
                                current_main='b' * 40, facts=lambda tx: facts()))
                        else:
                            self.assertIsNone(kind(self.service, mission_id, run_id, 'f' * 40,
                                facts=lambda tx: own_red()))
        accept.assert_not_called()

    def test_unobservable_lineage_queues_no_corrective_reply(self):
        fork = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
        self.graph.put_edge(fork.id, self.predecessor.id, 'proposes')
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNone(self.correct())
        accept.assert_not_called()
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])

    def test_operational_and_environment_reds_queue_no_corrective_reply(self):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            for proof in ({'disposition': 'operational_failure', 'failed_modules': [], 'wedged_modules': [],
                           'exit_code': None, 'output': 'fly_gate_unavailable'},
                          {'disposition': 'infrastructure_blocked', 'failed_modules': ['tests.own'],
                           'wedged_modules': [], 'infrastructure_blockers': ['fly']}):
                with self.subTest(disposition=proof['disposition']):
                    self.assertIsNone(self.correct(receipts=[proof]))
        accept.assert_not_called()
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])

    def test_external_only_red_keeps_the_unchanged_reissue(self):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNone(reissue.correct(self.service, self.predecessor.id, self.run.id, 'f' * 40,
                                              facts=lambda tx: facts()))
            self.assertIsNotNone(self.queue())
        accept.assert_called_once()
        request = accept.call_args.args[2]
        self.assertEqual(request['message'], reissue.reply_message(self.predecessor.id, 'f' * 40))
        self.assertEqual(self.markers(reissue.CORRECTIVE_REQUESTED), [])
        self.assertEqual(len(self.markers(reissue.REQUESTED)), 1)

    def test_reply_is_once_on_own_conversation_with_no_owner_settings(self):
        def accepted(service, job_id, request, meta):
            # The marker is committed before native Job acceptance, never
            # merely staged in the caller's transaction.
            self.assertFalse(self.graph.database.transaction_active)
            markers = self.graph.produced_events(self.run.id, kind=reissue.REQUESTED)
            self.assertEqual([node.payload['job_id'] for node in markers], [job_id])
            self.assertEqual(markers[0].provenance['creator'], 'agentos')
        with mock.patch.object(reissue, '_accept_reply', side_effect=accepted) as accept:
            queued = self.queue()
            self.assertIsNotNone(queued)
            self.assertIsNone(self.queue())
        accept.assert_called_once()
        _service, _job, request, _meta = accept.call_args.args
        self.assertEqual(set(request), {'conversation_id', 'message', 'actor'})
        self.assertEqual(request['conversation_id'], self.conversation.id)
        self.assertEqual(request['actor'], 'agentos')
        message = request['message']
        for required in ('unchanged on current main', 'retained candidate', 'f' * 40,
                         'every success criterion', 'writable path', 'exclusion', 'limit', 'ordinary approval'):
            self.assertIn(required, message)
        for forbidden in ('integrate_upstream', 'execution_effort', 'execution_model', 'override'):
            self.assertNotIn(forbidden, message)
        self.service.submit_spec.assert_not_called()

    def test_native_acceptance_preserves_system_actor_and_reply_shape(self):
        graph = SimpleNamespace(database=object(), blobs=object(), scope=object(), project='project')
        request = {'conversation_id': self.conversation.id, 'message': 'same spec', 'actor': 'agentos'}
        with mock.patch('agentos.storage.jobs.JobStore') as store:
            reissue._accept_reply(SimpleNamespace(graph=graph), 'job-id', request, {'actor': 'agentos'})
        store.return_value.accept.assert_called_once_with(graph.scope, graph.project,
            job_id='job-id', kind='reply', request=request, meta={'actor': 'agentos'})

    def test_admission_failure_is_spent_and_cannot_queue_a_second_reply(self):
        with mock.patch.object(reissue, '_accept_reply', side_effect=RuntimeError('stopped')) as accept:
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                self.queue()
            self.assertIsNone(self.queue())
        accept.assert_called_once()

    def test_existing_successor_and_reissued_build_never_queue(self):
        successor = self.graph.put_node('Mission', dict(self.predecessor.payload), {'creator': 'oracle'})
        self.graph.put_edge(successor.id, self.predecessor.id, 'supersedes', method=reissue.METHOD)
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNone(self.queue())
            conversation = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
            self.graph.put_edge(conversation.id, successor.id, 'proposes')
            run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
            self.graph.put_edge(successor.id, run.id, 'executed_as')
            self.assertIsNone(reissue.queue(self.service, successor.id, run.id, 'f' * 40,
                current_main='b' * 40, facts=lambda tx: facts()))
        accept.assert_not_called()

    def test_fresh_conversation_reply_is_spec_ready_without_new_owner_directives(self):
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = self.queue()
        request = accept.call_args.args[2]
        self.assert_reply_publication(queued, request)

    def assert_reply_publication(self, queued, request):
        transport = ScriptedOracleTransport([deepcopy(self.parsed)])
        self.planner.transports['codex'] = transport
        current = {**self.repository, 'base_commit': 'b' * 40}
        with mock.patch('agentos.oracle.planner.observe_repository', return_value=current), \
                mock.patch('agentos.oracle.planner.repository_digest', return_value={}), \
                mock.patch('agentos.oracle.planner.planning_impact_snapshot',
                           return_value=deepcopy(self.predecessor.payload['planning_impact'])), \
                mock.patch('agentos.oracle.planner.planning_gate_obligations', return_value={}), \
                mock.patch('agentos.oracle.planner.preflight_verification', return_value=[]):
            view = self.planner.reply(conversation_id=request['conversation_id'], user_message=request['message'],
                                      actor=request['actor'], planning_job_id=queued['job_id'])
        self.graph.absorb_planner_view(self.conversation.id, view, utc_now())
        self.assertEqual(view['state'], 'SPEC_READY')
        self.assertNotEqual(view['mission_id'], self.predecessor.id)
        self.assertEqual(self.graph.mission_rows(mission_id=view['mission_id'])[0]['state'], 'SPEC_READY')
        self.assertFalse(self.graph.neighbors(view['decision_id'], edge_type='answers', direction='in'))
        for field in ('success_criteria', 'writable_paths', 'included_scope', 'excluded_scope', 'limits'):
            self.assertEqual(view['mission'][field], self.predecessor.payload[field])
        reasons = view['mission']['routing_decision']['reasons']
        for field in ('execution_effort', 'model', 'execution_host', 'integrate_upstream'):
            self.assertNotEqual(reasons.get(field), 'owner-directive', field)
        self.assertEqual(view['mission']['repository']['base_commit'], 'b' * 40)
        with mock.patch.object(reissue, '_job_result', return_value=view):
            reissue.link_successor(self.service, self.predecessor.id, self.run.id)
            reissue.link_successor(self.service, self.predecessor.id, self.run.id)
        links = self.graph.neighbors(view['mission_id'], edge_type='supersedes')
        self.assertEqual([(edge.method, node.id) for edge, node in links], [(reissue.METHOD, self.predecessor.id)])
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertIsNone(self.queue())
        accept.assert_not_called()
        self.service.submit_spec.assert_not_called()

    def test_link_ignores_a_job_result_outside_the_predecessor_lineage(self):
        with mock.patch.object(reissue, '_accept_reply'):
            queued = self.queue()
        foreign = self.graph.put_node('Mission', {}, {'creator': 'oracle', 'planning_job': queued['job_id']})
        conversation = self.graph.put_node('Conversation', {}, {'creator': 'oracle'})
        self.graph.put_edge(conversation.id, foreign.id, 'proposes')
        result = {'mission_id': foreign.id, 'conversation_id': conversation.id}
        with mock.patch.object(reissue, '_job_result', return_value=result):
            reissue.link_successor(self.service, self.predecessor.id, self.run.id)
        self.assertFalse(self.graph.neighbors(foreign.id, edge_type='supersedes'))


def scripted_git(main, changed, *, observable=True):
    """A scripted git runner: ``main`` is origin/main, ``changed`` its diff from the base."""
    calls = []

    def run(repo_root, argv):
        calls.append(argv)
        if argv[0] == 'rev-parse':
            return SimpleNamespace(returncode=0 if observable else 128, stdout=f'{main}\n',
                                   stderr='' if observable else 'unknown revision origin/main')
        if argv[0] == 'diff':
            return SimpleNamespace(returncode=0, stdout='\0'.join(changed) + '\0', stderr='')
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    run.calls = calls
    return run


KEEP = ('Keep every success criterion, scope entry, writable path, exclusion, limit and verification '
        'command unchanged')


class StaleSpecRefreshTest(NativeGraphCase):
    """A SPEC_READY spec main made stale earns one system reply per main commit, two in all."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.service.submit_spec = mock.Mock(side_effect=AssertionError('submit_spec'))
        repository = {'root': str(self.root), 'slug': 'fixture/repo', 'base_branch': 'main', 'base_commit': 'a' * 40}
        parsed = {'kind': 'proposal', 'text': 'Retain the bounded change', 'mission':
            _spec(size_judgment='docs-only', executor=None, planning_effort=None, reviewer_tier=None,
                  delivery={'title': 'Document widget', 'endpoint': 'pull_request'})}
        self.conversation = self.graph.put_node('Conversation', {'engine': 'claude', 'repository': repository,
            'turns': [], 'engine_mix': {'planning': 'claude', 'execution': 'auto', 'review': 'auto'},
            'available_execution_engines': ['claude', 'codex'], 'execution_role': None}, {'creator': 'oracle'})
        planner = Planner(self.graph, {}, execution_engines={'claude', 'codex'})
        with mock.patch('agentos.oracle.planner._routing_history', return_value=({}, [], [])):
            payload = planner._canonical_mission(self.conversation, parsed)
        # A SPEC_READY Build proposed by the Conversation, through the workflow store.
        self.workflow.create(self.graph.scope, self.graph.project, mission_id='spec-ready-build',
                             goal=payload['goal'], key='spec-ready-build', mission_payload=payload,
                             conversation_id=self.conversation.id)
        self.mission = self.graph.require('spec-ready-build')
        self.graph.absorb_planner_view(self.conversation.id, {'conversation_id': self.conversation.id,
                                                              'mission_id': self.mission.id}, utc_now())
        self.active = mock.Mock(return_value=None)

    def refresh(self, main='b' * 40, changed=('docs/widget.md',), **options):
        git = scripted_git(main, changed, **options)
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = reissue.refresh_stale_specs(self.service, git_runner=git, active_job=self.active)
        return queued, accept, git

    def markers(self):
        return self.graph.produced_events(self.mission.id, kind=reissue.REFRESH_REQUESTED)

    def test_stale_writable_path_queues_one_system_reply_on_the_proposing_revision(self):
        def accepted(service, job_id, request, meta):
            # The Mission's Event names this Job and is committed before acceptance.
            self.assertFalse(self.graph.database.transaction_active)
            self.assertEqual([node.payload['job_id'] for node in self.markers()], [job_id])
        git = scripted_git('b' * 40, ['docs/widget.md', 'agentos/other.py'])
        with mock.patch.object(reissue, '_accept_reply', side_effect=accepted) as accept:
            queued = reissue.refresh_stale_specs(self.service, git_runner=git, active_job=self.active)
            self.assertEqual(reissue.refresh_stale_specs(self.service, git_runner=git, active_job=self.active), [])
        accept.assert_called_once()
        self.assertNotIn(['fetch'], [argv[:1] for argv in git.calls])
        _service, job_id, request, meta = accept.call_args.args
        [marker] = self.markers()
        self.assertEqual(queued, [{'mission_id': self.mission.id, 'job_id': job_id, 'event_id': marker.id}])
        self.assertEqual(marker.payload, {'kind': reissue.REFRESH_REQUESTED, 'at': marker.payload['at'],
            'mission_id': self.mission.id, 'current_main': 'b' * 40, 'job_id': job_id,
            'conversation_id': self.conversation.id})
        self.assertEqual(marker.provenance['creator'], 'agentos')
        self.assertNotIn(reissue.REFRESH_REQUESTED, reissue.METHODS)
        self.assertEqual(request, {'conversation_id': self.conversation.id, 'actor': 'agentos',
                                   'message': reissue.refresh_message(self.mission.id, 'b' * 40)})
        self.assertEqual(meta, {'source_kind': reissue.REFRESH_METHOD, 'actor': 'agentos',
            'conversation_id': self.conversation.id, 'submitted_text': request['message'], 'engine': 'claude',
            f'{reissue.REFRESH_METHOD}_event': marker.id})
        self.active.assert_called_with(mock.ANY, self.conversation.id)
        for required in ('b' * 40, self.mission.id, KEEP, 're-fitted only where those new commits require it',
                         'ordinary approval'):
            self.assertIn(required, request['message'])
        for forbidden in ('integrate_upstream', 'execution_effort', 'execution_model'):
            self.assertNotIn(forbidden, request['message'])
        with self.assertRaisesRegex(ValueError, 'current_main_invalid'):
            reissue.refresh_message(self.mission.id, 'main')
        self.service.submit_spec.assert_not_called()

    def test_one_refresh_per_main_commit_and_two_per_mission(self):
        for main, expected in (('b' * 40, 1), ('b' * 40, 0), ('c' * 40, 1), ('d' * 40, 0), ('c' * 40, 0)):
            with self.subTest(main=main):
                queued, accept, _git = self.refresh(main)
                self.assertEqual((len(queued), accept.call_count), (expected, expected))
        self.assertEqual([node.payload['current_main'] for node in self.markers()], ['b' * 40, 'c' * 40])
        # A spent Mission reads no git at all.
        queued, accept, git = self.refresh('e' * 40)
        self.assertEqual((queued, git.calls), ([], []))
        accept.assert_not_called()

    def test_refresh_spends_no_gate_reissue_and_is_never_followed_up_or_linked(self):
        self.refresh()
        [marker] = self.markers()
        self.assertNotIn('follow_up_of', marker.payload)
        run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
        self.graph.put_edge(self.mission.id, run.id, 'executed_as')
        self.graph.put_edge(run.id, marker.id, 'produced')
        _source, lineage, markers = reissue.planning_lineage(self.graph, self.mission.id)
        self.assertEqual((lineage['requested'], markers), (False, []))
        result = {'conversation_id': self.conversation.id, 'message': 'Spec described.'}
        with mock.patch.object(reissue, '_accept_reply') as accept, \
                mock.patch.object(reissue, '_job_result', return_value=result) as job, \
                mock.patch.object(reissue, '_conversation_has_job', return_value=False):
            reissue.follow_up(self.service, self.mission.id, run.id)
            reissue.link_successor(self.service, self.mission.id, run.id)
            job.assert_not_called()
            accept.assert_not_called()
            self.assertIsNotNone(reissue.queue(self.service, self.mission.id, run.id, 'f' * 40,
                                               current_main='b' * 40, facts=lambda tx: facts()))
        accept.assert_called_once()
        self.assertEqual(accept.call_args.args[3]['source_kind'], reissue.METHOD)

    def test_disjoint_or_unobservable_main_queues_nothing(self):
        for changes in ({'changed': ['docs/other.md']}, {'changed': []}, {'main': 'a' * 40},
                        {'observable': False}, {'main': 'not-a-commit'}):
            with self.subTest(changes=changes):
                queued, accept, _git = self.refresh(**changes)
                self.assertEqual(queued, [])
                accept.assert_not_called()
        self.active.assert_not_called()
        self.assertEqual(self.markers(), [])

    def test_mission_must_still_be_spec_ready(self):
        def approve(repo_root, argv):
            if not self.workflow.get(self.graph.scope, self.graph.project, self.mission.id)['state'] == 'APPROVED':
                self.advance(self.mission.id, ('APPROVED', 'approve'))
            return git(repo_root, argv)
        git = scripted_git('b' * 40, ['docs/widget.md'])
        with mock.patch.object(reissue, '_accept_reply') as accept:
            # Approved while main was observed: the transaction re-check refuses.
            self.assertEqual(reissue.refresh_stale_specs(self.service, git_runner=approve,
                                                         active_job=self.active), [])
            # Approved beforehand: the Mission is no longer read at all.
            self.assertEqual(reissue.refresh_stale_specs(self.service, git_runner=git,
                                                         active_job=self.active), [])
        accept.assert_not_called()
        self.active.assert_not_called()
        self.assertEqual(git.calls, [['rev-parse', '--verify', 'origin/main^{commit}'],
                                     ['cat-file', '-e', f'{"a" * 40}^{{commit}}'],
                                     ['merge-base', '--is-ancestor', 'a' * 40, 'b' * 40],
                                     ['diff', '--name-only', '-z', 'a' * 40, 'b' * 40, '--']])
        self.assertEqual(self.markers(), [])

    def test_newer_revision_or_active_conversation_job_queues_nothing(self):
        for status in ('queued', 'running'):
            with self.subTest(status=status):
                self.active.return_value = {'id': 'job', 'status': status}
                queued, accept, _git = self.refresh()
                self.assertEqual(queued, [])
                accept.assert_not_called()
                self.active.assert_called_once_with(mock.ANY, self.conversation.id)
                self.active.reset_mock()
        self.active.return_value = None
        newer = self.graph.put_node('Conversation', {}, {'creator': 'owner'})
        self.graph.put_edge(newer.id, self.conversation.id, 'supersedes')
        queued, accept, _git = self.refresh()
        self.assertEqual(queued, [])
        accept.assert_not_called()
        self.active.assert_not_called()
        self.assertEqual(self.markers(), [])

    def test_native_reader_counts_only_queued_or_running_conversation_jobs(self):
        with mock.patch('agentos.storage.ideas.active_job', return_value=None) as active:
            self.assertIsNone(reissue._active_conversation_job('tx', 'conversation'))
        active.assert_called_once_with('tx', ['conversation'], association_type='conversation')
        # Without a native job store, the default step reads no git and queues nothing.
        git = scripted_git('b' * 40, ['docs/widget.md'])
        with mock.patch.object(reissue, '_accept_reply') as accept:
            self.assertEqual(reissue.refresh_stale_specs(SimpleNamespace(graph=SimpleNamespace()),
                                                         git_runner=git), [])
        accept.assert_not_called()
        self.assertEqual(git.calls, [])
        # On the native store the default reader finds no job on this Conversation and queues one reply.
        with mock.patch.object(reissue, '_accept_reply') as accept:
            queued = reissue.refresh_stale_specs(self.service, git_runner=git)
        self.assertEqual([row['mission_id'] for row in queued], [self.mission.id])
        accept.assert_called_once()


class HousekeepingTest(unittest.TestCase):
    def test_housekeeping_runs_the_refresh_and_survives_its_failure(self):
        from agentos import server
        order = mock.Mock()
        order.fly.return_value = {'machines': []}
        order.refresh.side_effect = RuntimeError('refresh failed')
        with mock.patch.object(server, 'database_cost_check'), mock.patch.object(server, 'nightly_full_gate'), \
                mock.patch.object(server, 'reclaim_settled_redelivery_worktrees'), \
                mock.patch.object(server, 'refresh_stale_specs', order.refresh), \
                mock.patch.object(server, 'fly_housekeeping', order.fly), \
                mock.patch.object(server.traceback, 'print_exc'):
            self.assertEqual(server._housekeeping('service'), {'machines': []})
        self.assertEqual(order.mock_calls[:2], [mock.call.refresh('service'), mock.call.fly('service')])
        self.assertIs(server.refresh_stale_specs, reissue.refresh_stale_specs)


class CallSiteTest(unittest.TestCase):
    """The settlement sweep tries the corrective reply only after the re-issue precheck refuses."""

    def sweep(self, known):
        from agentos.storage import delivery_request
        graph = SimpleNamespace(database=mock.MagicMock(), scope='scope', project='project')
        remote = mock.Mock()
        remote.resolve_merge_inputs.return_value = {'base': 'b' * 40}
        service = SimpleNamespace(graph=graph, remote_factory=mock.Mock(return_value=remote))
        card = SimpleNamespace(payload={'run_id': 'run'})
        pr = SimpleNamespace(payload={'number': 7, 'url': 'https://example.test/pr/7', 'repository': 'fixture/repo',
                                      'head_branch': 'agentos/build', 'head_commit': 'f' * 40})
        mission = SimpleNamespace(payload={'repository': {'root': '/repo'}})
        facts_calls = []

        def read_facts(tx, mission_id, card, *, base, limit, delay):
            facts_calls.append(base)
            return deepcopy(known)
        with mock.patch.object(reissue, 'link_successor'), \
                mock.patch.object(reissue, 'follow_up'), \
                mock.patch.object(reissue, 'planning_lineage', return_value=(None, {}, [])), \
                mock.patch.object(reissue, 'queue', return_value={'job_id': 'reissue'}) as queue, \
                mock.patch.object(reissue, 'correct', return_value={'job_id': 'corrective'}) as correct, \
                mock.patch.object(delivery_request, '_reissue_facts', side_effect=read_facts), \
                mock.patch.object(delivery_request, 'binding', return_value=(mission, None, pr)), \
                mock.patch('agentos.storage.database.require_project'), \
                mock.patch('agentos.storage.graph.GraphStore'), \
                mock.patch('agentos.policy.get_int', return_value=3):
            result = delivery_request._gate_reissue(service, 'M1', card)
            for call in (queue, correct):
                if call.called:
                    call.call_args.kwargs['facts']('tx')
        return result, queue, correct, service.remote_factory, facts_calls

    def test_own_red_tries_corrective_without_reading_the_remote(self):
        result, queue, correct, remote, bases = self.sweep(own_red())
        self.assertEqual(result, {'job_id': 'corrective'})
        correct.assert_called_once()
        self.assertEqual(correct.call_args.args[1:], ('M1', 'run', 'f' * 40))
        queue.assert_not_called()
        remote.assert_not_called()
        self.assertEqual(bases, [None, None])

    def test_evidence_owned_red_tries_corrective_without_reading_the_remote(self):
        result, queue, correct, remote, bases = self.sweep(
            facts(receipts=[evidence_red()], own_paths=OWN_PATHS))
        self.assertEqual(result, {'job_id': 'corrective'})
        correct.assert_called_once()
        queue.assert_not_called()
        remote.assert_not_called()
        self.assertEqual(bases, [None, None])

    def test_bound_scope_and_own_host_proof_reds_try_corrective(self):
        for receipts in ([scoped_red()], [host_red()]):
            with self.subTest(disposition=receipts[0]['disposition']):
                result, queue, correct, remote, _bases = self.sweep(facts(receipts=receipts))
                self.assertEqual(result, {'job_id': 'corrective'})
                correct.assert_called_once()
                queue.assert_not_called()
                remote.assert_not_called()

    def test_passing_precheck_keeps_the_reissue_path(self):
        result, queue, correct, remote, bases = self.sweep(facts())
        self.assertEqual(result, {'job_id': 'reissue'})
        queue.assert_called_once()
        correct.assert_not_called()
        remote.assert_called_once()
        self.assertEqual(bases, [None, 'b' * 40])

    def test_refusal_of_both_reads_nothing_more(self):
        operational = facts(receipts=[{'disposition': 'infrastructure_blocked', 'failed_modules': ['tests.own'],
                                       'wedged_modules': []}])
        result, queue, correct, remote, _bases = self.sweep(operational)
        self.assertIsNone(result)
        queue.assert_not_called()
        correct.assert_not_called()
        remote.assert_not_called()


class ReissueStartTest(NativeGraphCase):
    """Real tempfile Git composition and the native local launch call site."""

    def setUp(self):
        super().setUp()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        (self.repo / 'shared.txt').write_text('original\n')
        self.commit('initial')
        self.git('checkout', '-b', 'reviewed')
        (self.repo / 'reviewed.txt').write_text('reviewed code\n')
        self.commit('reviewed addition')
        (self.repo / 'shared.txt').write_text('reviewed change\n')
        self.reviewed = self.commit('reviewed change')
        self.git('checkout', 'main')
        (self.repo / 'main.txt').write_text('new main code\n')
        self.base = self.commit('main advanced')
        self.manager = WorktreeManager(repository_root=self.repo, allocation_root=self.root / 'allocations')
        self.service = SimpleNamespace(graph=self.graph, _worktree_manager=lambda root: self.manager)
        self.conversation = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
        predecessor = self.graph.put_node('Mission', {}, {'creator': 'fixture'})
        self.graph.put_edge(self.conversation.id, predecessor.id, 'proposes')
        self.run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
        self.graph.put_edge(predecessor.id, self.run.id, 'executed_as')
        self.predecessor = predecessor

    def git(self, *args, cwd=None):
        result = WorktreeManager._run_git(cwd or self.repo, '-c', 'user.name=Fixture',
                                         '-c', 'user.email=fixture@local', *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def successor(self, kind=reissue.REQUESTED, *, follow_up=False, job='reply-job'):
        field = 'head' if kind == REVISION_REQUESTED else 'reviewed_head'
        marker = self.graph.put_node('Event', {'kind': kind, 'job_id': 'reply-job',
            'conversation_id': self.conversation.id, 'mission_id': self.predecessor.id,
            'run_id': self.run.id, field: self.reviewed}, {'creator': 'fixture'})
        self.graph.put_edge(self.run.id, marker.id, 'produced')
        revision = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
        self.graph.put_edge(revision.id, self.conversation.id, 'supersedes')
        if follow_up:
            follow = self.graph.put_node('Event', {'kind': kind, 'job_id': 'follow-job',
                'conversation_id': revision.id, 'mission_id': self.predecessor.id,
                'run_id': self.run.id, 'follow_up_of': marker.id}, {'creator': 'fixture'})
            self.graph.put_edge(self.run.id, follow.id, 'produced')
            newer = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
            self.graph.put_edge(newer.id, revision.id, 'supersedes')
            revision, job = newer, 'follow-job'
        mission = self.graph.put_node('Mission', {}, {'creator': 'fixture', 'planning_job': job})
        self.graph.put_edge(revision.id, mission.id, 'proposes')
        return mission

    def allocate(self, mission):
        return self.manager.allocate(run_id=mission.id, base_commit=self.base,
                                     branch_name=f'agentos/{mission.id}')

    def conflict_on_main(self):
        (self.repo / 'shared.txt').write_text('conflicting main change\n')
        self.base = self.commit('conflicting main')

    def report(self, *, applied=True, missing=False, conflicts=()):
        return {'applied': applied, 'head': self.reviewed, 'missing': missing, 'conflicts': list(conflicts)}

    def worktrees(self):
        return self.git('worktree', 'list', '--porcelain').count('worktree ')

    def assert_unpinned(self):
        self.assertEqual(self.git('for-each-ref', 'refs/agentos/gate-reissue/'), '')

    def assert_reviewed_start(self, allocation):
        path = self.root / 'allocations' / allocation.run_id
        self.assertEqual((path / 'reviewed.txt').read_text(), 'reviewed code\n')
        self.assertEqual((path / 'main.txt').read_text(), 'new main code\n')
        self.assertEqual((path / 'shared.txt').read_text(), 'reviewed change\n')
        self.assertEqual(self.git('rev-parse', 'HEAD^', cwd=path), self.base)
        self.assertEqual(self.git('rev-list', '--count', f'{self.base}..HEAD', cwd=path), '1')
        self.assertEqual(self.git('status', '--porcelain', cwd=path), '')

    def assert_base_start(self, allocation):
        path = self.root / 'allocations' / allocation.run_id
        self.assertEqual(self.manager.observe_head(allocation), self.base)
        self.assertFalse((path / 'reviewed.txt').exists())
        self.assertEqual(self.git('status', '--porcelain', cwd=path), '')

    def test_prepare_composes_reviewed_history_onto_allocation_base_and_pins_it(self):
        mission = self.successor()
        allocation = self.allocate(mission)
        prepared, report = reissue.prepare_start(self.service, mission.id, allocation)
        self.assertIs(prepared, allocation)
        self.assertEqual(report, self.report())
        self.assert_reviewed_start(prepared)
        head = self.manager.observe_head(prepared)
        self.assertEqual(self.git('for-each-ref', '--format=%(objectname)', 'refs/agentos/gate-reissue/'), head)
        self.assertEqual(self.worktrees(), 2)

    def test_reissue_corrective_and_revision_replies_start_from_the_reviewed_head(self):
        for kind in (reissue.REQUESTED, reissue.CORRECTIVE_REQUESTED, REVISION_REQUESTED):
            for follow_up in (False, True):
                with self.subTest(kind=kind, follow_up=follow_up):
                    mission = self.successor(kind, follow_up=follow_up)
                    self.assertEqual(reissue.reissue_source(self.graph, mission.id), self.reviewed)
                    prepared, report = reissue.prepare_start(self.service, mission.id, self.allocate(mission))
                    self.assertEqual(report, self.report())
                    self.assert_reviewed_start(prepared)

    def test_follow_up_must_name_an_original_of_its_own_kind(self):
        self.successor(reissue.REQUESTED)
        original = self.graph.produced_events(self.run.id, kind=reissue.REQUESTED)[0]
        revision = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
        self.graph.put_edge(revision.id, original.payload['conversation_id'], 'supersedes')
        follow = self.graph.put_node('Event', {'kind': reissue.CORRECTIVE_REQUESTED, 'job_id': 'mixed-job',
            'conversation_id': revision.id, 'mission_id': self.predecessor.id,
            'run_id': self.run.id, 'follow_up_of': original.id}, {'creator': 'fixture'})
        self.graph.put_edge(self.run.id, follow.id, 'produced')
        newer = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
        self.graph.put_edge(newer.id, revision.id, 'supersedes')
        mission = self.graph.put_node('Mission', {}, {'creator': 'fixture', 'planning_job': 'mixed-job'})
        self.graph.put_edge(newer.id, mission.id, 'proposes')
        with self.assertRaisesRegex(ValueError, 'gate_reissue.source_invalid'):
            reissue.reissue_source(self.graph, mission.id)

    def test_unrelated_jobs_keep_bare_base(self):
        mission = self.successor(reissue.REQUESTED, job='ordinary-job')
        plain = self.graph.put_node('Mission', {}, {'creator': 'fixture'})
        for mission in (mission, plain):
            with self.subTest(mission=mission.id):
                allocation = self.allocate(mission)
                self.assertIsNone(reissue.reissue_source(self.graph, mission.id))
                self.assertEqual(reissue.prepare_start(self.service, mission.id, allocation), (allocation, None))
                self.assert_base_start(allocation)
        self.assert_unpinned()

    def test_matching_job_outside_conversation_ancestry_is_not_a_reissue(self):
        self.successor()
        foreign = self.graph.put_node('Conversation', {}, {'creator': 'fixture'})
        mission = self.graph.put_node('Mission', {}, {'creator': 'fixture', 'planning_job': 'reply-job'})
        self.graph.put_edge(foreign.id, mission.id, 'proposes')
        self.assertIsNone(reissue.reissue_source(self.graph, mission.id))

    def test_conflicts_report_paths_and_remove_scratch_worktree(self):
        self.conflict_on_main()
        before = self.git('worktree', 'list', '--porcelain')
        evidence = reissue.compose_reissue_start(self.manager, base=self.base, reviewed_head=self.reviewed)
        self.assertEqual(evidence['disposition'], 'textual_conflicts')
        self.assertEqual(evidence['conflicts'], ['shared.txt'])
        self.assertIsNone(evidence['prospective'])
        self.assertEqual(self.git('worktree', 'list', '--porcelain'), before)
        self.assert_unpinned()

    def test_conflicting_prepare_falls_back_to_the_bare_base(self):
        self.conflict_on_main()
        mission = self.successor(reissue.CORRECTIVE_REQUESTED)
        allocation = self.allocate(mission)
        prepared, report = reissue.prepare_start(self.service, mission.id, allocation)
        self.assertIs(prepared, allocation)
        self.assertEqual(report, self.report(applied=False, conflicts=['shared.txt']))
        self.assert_base_start(prepared)
        self.assertEqual(self.worktrees(), 2)
        self.assert_unpinned()

    def test_missing_reviewed_head_falls_back_to_the_bare_base(self):
        self.reviewed = 'f' * 40
        mission = self.successor(REVISION_REQUESTED)
        allocation = self.allocate(mission)
        prepared, report = reissue.prepare_start(self.service, mission.id, allocation)
        self.assertEqual(report, self.report(applied=False, missing=True))
        self.assert_base_start(prepared)
        self.assertEqual(self.worktrees(), 2)
        self.assert_unpinned()

    def test_already_composed_head_still_gets_one_squash_commit(self):
        self.git('merge', '--squash', self.reviewed)
        self.base = self.commit('already applied')
        mission = self.successor()
        self.assert_reviewed_start(reissue.prepare_start(self.service, mission.id, self.allocate(mission))[0])

    def test_remote_start_returns_composed_commit_pinned_in_core(self):
        for kind in (reissue.REQUESTED, reissue.CORRECTIVE_REQUESTED, REVISION_REQUESTED):
            with self.subTest(kind=kind):
                mission = self.successor(kind, follow_up=True)
                head, report = reissue.prepare_remote_start(self.service, mission.id,
                                                            {'root': str(self.repo), 'base_commit': self.base})
                self.assertEqual(report, self.report())
                self.assertEqual(self.git('rev-parse', f'{head}^'), self.base)
                self.assertEqual(self.git('show', f'{head}:reviewed.txt'), 'reviewed code')
                self.assertEqual(self.git('show', f'{head}:main.txt'), 'new main code')
                self.assertEqual(self.git('show', f'{head}:shared.txt'), 'reviewed change')
                self.assertIn(head, self.git('for-each-ref', '--format=%(objectname)', 'refs/agentos/gate-reissue/'))
                self.assertEqual(self.worktrees(), 1)

    def test_remote_start_without_reissue_source_does_not_open_checkout(self):
        mission = self.successor(reissue.REQUESTED, job='ordinary-job')
        plain = self.graph.put_node('Mission', {}, {'creator': 'fixture'})
        for mission in (mission, plain):
            with self.subTest(mission=mission.id), \
                    mock.patch.object(self.service, '_worktree_manager') as manager:
                self.assertEqual(reissue.prepare_remote_start(self.service, mission.id, {}), (None, None))
                manager.assert_not_called()

    def test_remote_start_conflict_falls_back_and_cleans_scratch(self):
        self.conflict_on_main()
        mission = self.successor(reissue.CORRECTIVE_REQUESTED)
        before = self.git('worktree', 'list', '--porcelain')
        start = reissue.prepare_remote_start(self.service, mission.id,
                                             {'root': str(self.repo), 'base_commit': self.base})
        self.assertEqual(start, (None, self.report(applied=False, conflicts=['shared.txt'])))
        self.assertEqual(self.git('worktree', 'list', '--porcelain'), before)
        self.assert_unpinned()

    def test_remote_start_missing_reviewed_head_falls_back(self):
        self.reviewed = 'f' * 40
        mission = self.successor()
        start = reissue.prepare_remote_start(self.service, mission.id,
                                             {'root': str(self.repo), 'base_commit': self.base})
        self.assertEqual(start, (None, self.report(applied=False, missing=True)))
        self.assertEqual(self.worktrees(), 1)
        self.assert_unpinned()

    def test_start_note_names_the_head_and_whether_it_was_applied(self):
        self.assertEqual(reissue.start_note(None), '')
        applied = reissue.start_note(self.report())
        self.assertIn(self.reviewed, applied)
        self.assertIn('already applied', applied)
        conflicted = reissue.start_note(self.report(applied=False, conflicts=['a.py', 'shared.txt']))
        self.assertIn(self.reviewed, conflicted)
        self.assertIn('were not applied', conflicted)
        self.assertIn('a.py, shared.txt', conflicted)
        self.assertIn('bare base', conflicted)
        missing = reissue.start_note(self.report(applied=False, missing=True))
        self.assertIn('were not applied', missing)
        self.assertIn('missing', missing)

    def local_launch(self, mission, engine_entry, *, host=None, applied=True):
        from agentos.storage import service_launch
        service = mock.Mock(graph=self.graph)
        bound = mock.Mock(graph=self.graph)
        bound._worktree_manager.return_value = self.manager
        bound._launch_engine.side_effect = engine_entry
        bound._launch_remote_engine.side_effect = engine_entry

        def prompt(payload, branch):
            # Observe the real start at prompt construction, before engine entry.
            pinned = self.git('for-each-ref', '--format=%(objectname)', 'refs/agentos/gate-reissue/')
            if not applied:
                self.assertEqual(pinned, '')
                if host is None:
                    self.assertEqual(self.git('rev-parse', branch), self.base)
                return self.prompt, self.reference
            head = pinned if host else branch
            self.assertEqual(self.git('rev-parse', f'{head}^'), self.base)
            self.assertEqual(self.git('show', f'{head}:reviewed.txt'), 'reviewed code')
            return self.prompt, self.reference

        bound._executor_prompt_with_ref.side_effect = prompt

        def worker(graph, *, launch, **kwargs):
            return SimpleNamespace(run=lambda *a, **k: launch(graph, {
                'run_id': mission.id, 'reservation_id': 'reservation'}))

        with mock.patch.object(service_launch, 'select_host', return_value=(host, None)), \
                mock.patch.object(service_launch, 'host_binding', return_value={'host': 'local'}), \
                mock.patch.object(service_launch, 'bound_service', return_value=bound), \
                mock.patch.object(service_launch, 'close_bound_service'), \
                mock.patch.object(service_launch, 'DispatchWorker', side_effect=worker), \
                mock.patch('agentos.program_admission.launch_blocker', return_value=None), \
                mock.patch('agentos.storage.dispatch_failure.not_started', return_value='recorded'):
            try:
                service_launch.start(service, SimpleNamespace(capacity_store=mock.Mock(host='local')),
                    mission_id=mission.id, payload={'repository': {'root': str(self.repo), 'base_commit': self.base}},
                    cursor=SimpleNamespace(version=1), assessment=SimpleNamespace(fingerprint='fingerprint'))
            finally:
                self.bound = bound

    @property
    def prompt(self):
        return 'executor prompt'

    @property
    def reference(self):
        from agentos.context_assembly import Section, assemble
        from agentos.prompt_registry import text_digest
        prompt, context = assemble([Section('body', self.prompt, 'fixture', 'fixture body')],
                                   phase='execution', mode='observe', budget=10_000)
        return {'template': 'fixture', 'prompt_digest': text_digest(prompt), 'prompt_chars': len(prompt),
                'context': context}

    def assert_prompt(self, prompt, reference, note):
        from agentos.context_assembly import projection
        from agentos.prompt_registry import text_digest
        self.assertEqual(prompt, f'{self.prompt}\n\n{note}\n' if note else self.prompt)
        self.assertEqual(reference['prompt_digest'], text_digest(prompt))
        self.assertEqual(reference['prompt_chars'], len(prompt))
        self.assertEqual(reference['template'], 'fixture')
        accounted = projection(reference)
        self.assertEqual(accounted['status'], 'observed')
        self.assertEqual(accounted['prompt_bytes'], len(prompt.encode('utf-8')))

    def test_local_launch_enters_engine_with_reviewed_code_and_note(self):
        mission = self.successor(reissue.CORRECTIVE_REQUESTED, follow_up=True)

        def engine_entry(**kwargs):
            self.assert_reviewed_start(kwargs['allocation'])
            self.assert_prompt(kwargs['prompt'], kwargs['run_extra']['prompt_ref'],
                               reissue.start_note(self.report()))
            self.assertIn(f'reviewed head commit {self.reviewed} already applied', kwargs['prompt'])
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry)
        self.bound._launch_engine.assert_called_once()
        self.bound._executor_prompt_with_ref.assert_called_once()

    def test_conflicting_local_launch_reaches_executor_from_the_base(self):
        self.conflict_on_main()
        mission = self.successor()

        def engine_entry(**kwargs):
            self.assert_base_start(kwargs['allocation'])
            note = reissue.start_note(self.report(applied=False, conflicts=['shared.txt']))
            self.assert_prompt(kwargs['prompt'], kwargs['run_extra']['prompt_ref'], note)
            self.assertIn('were not applied', kwargs['prompt'])
            self.assertIn('shared.txt', kwargs['prompt'])
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry, applied=False)
        self.bound._launch_engine.assert_called_once()
        self.assertEqual(self.worktrees(), 2)
        self.assert_unpinned()

    def test_local_launch_without_reply_gets_bare_base_and_no_note(self):
        mission = self.graph.put_node('Mission', {}, {'creator': 'fixture'})

        def engine_entry(**kwargs):
            self.assert_base_start(kwargs['allocation'])
            self.assertEqual(kwargs['run_extra']['prompt_ref'], self.reference)
            self.assert_prompt(kwargs['prompt'], kwargs['run_extra']['prompt_ref'], '')
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry, applied=False)
        self.bound._launch_engine.assert_called_once()

    def test_host_launch_passes_composed_commit_and_note_before_executor_entry(self):
        mission = self.successor(REVISION_REQUESTED)
        host = mock.Mock(name='worker', repository_path='/worker/repo')

        def engine_entry(**kwargs):
            head = kwargs['start_commit']
            self.assertEqual(self.git('rev-parse', f'{head}^'), self.base)
            self.assertEqual(self.git('show', f'{head}:reviewed.txt'), 'reviewed code')
            self.assertEqual(self.git('for-each-ref', '--format=%(objectname)', 'refs/agentos/gate-reissue/'), head)
            self.assert_prompt(kwargs['prompt'], kwargs['prompt_ref'], reissue.start_note(self.report()))
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry, host=host)
        self.bound._launch_remote_engine.assert_called_once()
        self.bound._launch_engine.assert_not_called()
        self.assertEqual(self.worktrees(), 1)

    def test_conflicting_host_launch_reaches_executor_from_the_base(self):
        self.conflict_on_main()
        mission = self.successor(reissue.CORRECTIVE_REQUESTED)

        def engine_entry(**kwargs):
            self.assertIsNone(kwargs['start_commit'])
            note = reissue.start_note(self.report(applied=False, conflicts=['shared.txt']))
            self.assert_prompt(kwargs['prompt'], kwargs['prompt_ref'], note)
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry, host=mock.Mock(repository_path='/worker/repo'), applied=False)
        self.bound._launch_remote_engine.assert_called_once()
        self.assertEqual(self.worktrees(), 1)
        self.assert_unpinned()

    def test_host_launch_without_reply_gets_no_start_commit_or_note(self):
        mission = self.graph.put_node('Mission', {}, {'creator': 'fixture'})

        def engine_entry(**kwargs):
            self.assertIsNone(kwargs['start_commit'])
            self.assertEqual(kwargs['prompt_ref'], self.reference)
            self.assert_prompt(kwargs['prompt'], kwargs['prompt_ref'], '')
            return SimpleNamespace(id='run')

        self.local_launch(mission, engine_entry, host=mock.Mock(repository_path='/worker/repo'), applied=False)
        self.bound._launch_remote_engine.assert_called_once()
        self.assertEqual(self.worktrees(), 1)
        self.assert_unpinned()


class ReissueFactsTest(unittest.TestCase):
    def test_own_paths_come_from_the_bound_missions_real_contract(self):
        from agentos.mission_contract import mission_contract
        from agentos.storage import delivery_request
        mission = SimpleNamespace(id='M1', payload={'writable_paths': list(OWN_PATHS)})
        run = SimpleNamespace(id='run', payload={})
        card = SimpleNamespace(id='card', payload={'run_id': 'run', 'delivery_episode': 'episode'})
        with mock.patch.object(delivery_request, 'binding', return_value=(mission, run, object())), \
                mock.patch.object(delivery_request, 'related', return_value=[]), \
                mock.patch.object(delivery_request, 'mission_contract',
                                  return_value=SimpleNamespace(repository=object())) as stand_in, \
                mock.patch('agentos.storage.delivery_attempts.latest', return_value=None), \
                mock.patch('agentos.storage.delivery_gates.receipts', return_value=[]), \
                mock.patch('agentos.storage.delivery_recovery_cards.blocked_card', return_value=None), \
                mock.patch('agentos.storage.delivery_recovery_cards.own_lane_modules', return_value=set()), \
                mock.patch('agentos.storage.delivery_recovery_cards.rearm', return_value=None):
            known = delivery_request._reissue_facts('tx', 'M1', card, base=None, limit=3, delay=900)
        self.assertEqual(known['own_paths'], mission_contract(mission.payload).writable_paths)
        self.assertEqual(known['own_paths'], OWN_PATHS)
        stand_in.assert_not_called()


if __name__ == '__main__':
    unittest.main()
