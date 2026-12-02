"""Permission reductions cannot hide a changed outcome, proof or runtime."""

from copy import deepcopy
import unittest

from agentos.routing_ledger import load_routing_policy
from agentos.planning_scope_narrowing import is_scope_narrowing, preserves_contract


class ScopeNarrowingTest(unittest.TestCase):
    def setUp(self):
        self.prior = {'writable_paths': ['tests/test_prompt_registry.py', 'tools/slopcheck_baselines.json'],
            'included_scope': ['Repair the fixture and update the baseline only if needed.'],
            'excluded_scope': ['No production changes.', 'No retry of the uncertain effect.'],
            'limits': {'max_files': 2, 'max_diff_lines': 80, 'timeout_seconds': 900},
            'goal': 'Repair the fixture', 'outcome': 'The original provenance assertions pass',
            'success_criteria': ['Preserve every original assertion.'],
            'verification_commands': [['python3', '-m', 'unittest', 'tests.test_prompt_registry'],
                                      ['python3', '-m', 'unittest', 'tests.test_structure_ratchet_lane'],
                                      ['git', 'diff', '--check']],
            'engine': 'codex', 'model': load_routing_policy()['classes']['service-core']['model'], 'execution_effort': 'medium',
            'engine_mix': {'execution': 'codex', 'review': 'claude'}, 'network': False,
            'authority_envelope': {'writable_data': {'granted': ['tests/test_prompt_registry.py',
                'tools/slopcheck_baselines.json'], 'enforced': True}, 'credentials': 'unchanged'}}
        self.changes = {'scope': {'writable_paths': ['tests/test_prompt_registry.py'],
            'limits': {'max_files': 1}, 'included_scope': ['Repair only the fixture; keep every check.'],
            'excluded_scope': list(self.prior['excluded_scope'])}}

    def revised(self):
        result = deepcopy(self.prior)
        result.update(self.changes['scope'])
        result['limits'] = {**self.prior['limits'], **self.changes['scope']['limits']}
        result['authority_envelope']['writable_data']['granted'] = list(result['writable_paths'])
        return result

    def test_actual_one_file_repair_reduction_retains_complete_contract(self):
        self.assertTrue(is_scope_narrowing(self.prior, self.changes, 'current-conversation'))
        self.assertTrue(preserves_contract(self.prior, self.revised()))

    def test_path_scope_is_directional_and_segment_bound(self):
        prior = {**self.prior, 'writable_paths': ['tests']}
        for path, allowed in [('tests/unit/test_one.py', True), ('tests', False),
                              ('tests2/file.py', False), ('tests/../agentos/policy.py', False),
                              ('/tests/file.py', False), ('tests/*', False)]:
            with self.subTest(path=path):
                self.assertEqual(is_scope_narrowing(prior, {'scope': {'writable_paths': [path]}}, 'head'), allowed)

    def test_limits_exclusions_phase_and_invalid_values_never_expand(self):
        cases = [
            {'scope': {'limits': {'timeout_seconds': 901}}},
            {'scope': {'limits': {'max_files': True}}},
            {'scope': {'limits': {'max_files': 0}}},
            {'scope': {**self.changes['scope'], 'excluded_scope': []}},
            {**self.changes, 'phase_controls': {'execution_engine': 'claude'}},
            {'scope': {'included_scope': ['A different description.']}},
        ]
        for changed in cases:
            with self.subTest(changed=changed):
                self.assertFalse(is_scope_narrowing(self.prior, changed, 'head'))
        self.assertFalse(is_scope_narrowing(self.prior, self.changes, ''))

    def test_normalized_or_redundant_paths_are_not_a_reduction(self):
        prior = {**self.prior, 'writable_paths': ['tests', 'tests/unit']}
        self.assertFalse(is_scope_narrowing(prior, {'scope': {'writable_paths': ['tests/']}}, 'head'))

    def test_composed_result_cannot_change_any_outcome_proof_or_runtime_authority(self):
        for key, value in [('goal', 'A different goal'), ('outcome', 'Less work'),
                ('success_criteria', []), ('verification_commands', []), ('engine', 'claude'),
                ('model', 'different'), ('execution_effort', 'low'), ('network', True),
                ('future_permission', True), ('repository', {'root': '/another'})]:
            with self.subTest(key=key):
                revised = self.revised()
                revised[key] = value
                self.assertFalse(preserves_contract(self.prior, revised))
        revised = self.revised()
        revised['authority_envelope']['credentials'] = 'expanded'
        self.assertFalse(preserves_contract(self.prior, revised))
        revised = self.revised()
        revised['authority_envelope']['writable_data']['granted'].append('outside')
        self.assertFalse(preserves_contract(self.prior, revised))

    def test_derived_routing_metadata_may_change_without_changing_execution(self):
        revised = self.revised()
        revised.update(routing={'recommendation': 'smaller'}, planning_amendment={'source': 'same'},
                       mission_class='documentation', planning_impact={'writable_paths': revised['writable_paths']})
        self.assertTrue(preserves_contract(self.prior, revised))

    def test_explicit_scope_controls_are_not_rewritten_as_a_permission_reduction(self):
        controls = {'included_scope': tuple(self.prior['included_scope'])}
        self.assertFalse(is_scope_narrowing(self.prior, self.changes, 'head', scope_controls=controls))
        self.assertFalse(preserves_contract(self.prior, self.revised(), scope_controls=controls))
        changes = deepcopy(self.changes)
        changes['scope']['included_scope'] = list(controls['included_scope'])
        self.assertTrue(is_scope_narrowing(self.prior, changes, 'head', scope_controls=controls))

    def test_optional_and_future_limits_are_preserved_exactly_in_composed_result(self):
        self.prior['limits'].update(max_fix_runs=0, future_budget=7)
        revised = self.revised()
        self.assertTrue(preserves_contract(self.prior, revised))
        boolean = deepcopy(revised)
        boolean['limits']['max_fix_runs'] = False
        self.assertFalse(preserves_contract(self.prior, boolean))
        for key in ('max_fix_runs', 'future_budget'):
            for mode in ('drop', 'increase', 'type_change'):
                with self.subTest(key=key, mode=mode):
                    changed = deepcopy(revised)
                    if mode == 'drop':
                        changed['limits'].pop(key)
                    else:
                        changed['limits'][key] = revised['limits'][key] + 1 if mode == 'increase' else str(revised['limits'][key])
                    self.assertFalse(preserves_contract(self.prior, changed))

    def test_typed_snapshot_preserves_unknown_limits_and_rejects_malformed_source_paths(self):
        self.prior['limits']['future_budget'] = {'calls': [0, 7]}
        revised = deepcopy(self.revised())
        self.assertTrue(preserves_contract(self.prior, revised))
        revised['limits']['future_budget']['calls'].append(8)
        self.assertFalse(preserves_contract(self.prior, revised))
        for paths in (['tests/test_prompt_registry.py', 7], 'tests/test_prompt_registry.py', None):
            with self.subTest(paths=paths):
                malformed = {**self.prior, 'writable_paths': paths}
                self.assertFalse(is_scope_narrowing(malformed, self.changes, 'head'))
