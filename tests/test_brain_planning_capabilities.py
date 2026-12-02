"""Operator planning controls retain exact owner and delegation bindings."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agentos import brain_delegation, brain_planning, brain_trust
from agentos.brain import BrainError, OperatorBrain
from agentos.mission import MissionError, check_engine_mix_request, engine_mix_request
from tests.test_brain_delegation import NativeGrantFixture
from tests.support_brain import proposal


class PlanningCapabilitiesTest(NativeGrantFixture):
    def _brain(self):
        def check(**fields):
            value = engine_mix_request(planning=fields['engine'], execution=fields.get('execution_engine'),
                                       review=fields.get('review_engine'))
            return check_engine_mix_request(value, oracle_engines={'codex', 'claude'},
                execution_engines={'codex', 'claude'}, reviewer_engines={'codex', 'claude'})
        return SimpleNamespace(graph=self.graph, service=SimpleNamespace(check_engine_mix=Mock(side_effect=check)))

    def test_nullable_phase_controls_are_optional_and_qualified(self):
        idea = self._idea()
        target = {'idea_id': idea.id, 'engine': 'codex', 'execution_engine': 'claude', 'review_engine': 'codex'}
        parsed = OperatorBrain._validate(proposal('plan_queued', target))
        self.assertEqual(brain_planning.prepare_plan(self._brain(), parsed['target']),
                         {'execution_engine': 'claude', 'review_engine': 'codex'})
        missing = OperatorBrain._validate(proposal('plan_queued', {**target, 'execution_engine': None, 'review_engine': None}))
        self.assertNotIn('execution_engine', missing['target'])
        with self.assertRaises(MissionError):
            brain_planning.prepare_plan(self._brain(), {**target, 'review_engine': 'claude'})
        with self.assertRaises(MissionError):
            brain_planning.prepare_plan(self._brain(), {**target, 'execution_engine': 'unqualified'})

    def test_pinned_choices_are_retained_and_conflicts_refuse(self):
        idea = self._idea(planning_controls={'execution_engine': 'claude', 'review_engine': 'codex'})
        requested = {'idea_id': idea.id, 'engine': 'codex'}
        brain_planning.prepare_plan(self._brain(), requested)
        self.assertEqual(requested['execution_engine'], 'claude')
        for changed in ({'execution_engine': 'auto'}, {'review_engine': 'claude'}):
            with self.subTest(changed=changed), self.assertRaisesRegex(BrainError, 'owner_control_conflict'):
                brain_planning.prepare_plan(self._brain(), {**requested, **changed})

    def test_phase_choice_changes_cannot_reuse_an_old_goal_binding(self):
        idea = self._idea(repository_root='/repo')
        goal = self._goal('Plan ' + idea.id)
        self._grant(goal, idea_ids=[idea.id])
        options = {'idea_id': idea.id, 'engine': 'codex', 'idea_in_repository': True,
            'repository_identity': self.IDENTITY, 'brain_epoch': 2, 'actor': self.ACTOR,
            'execution_engine': 'claude', 'review_engine': 'codex'}
        binding = brain_delegation.active_plan_grant(self.graph, **options)
        self.assertEqual(binding['execution_engine'], 'claude')
        self.assertEqual(binding['review_engine'], 'codex')
        brain_delegation.require_plan_queued(self.graph, delegation=binding, **options)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'binding_stale'):
            brain_delegation.require_plan_queued(self.graph, delegation=binding,
                **{**options, 'review_engine': 'auto'})

    def test_retry_is_not_a_learned_unscoped_grant_and_cannot_override_request(self):
        requested = proposal('retry_planning', {'job_id': 'job', 'expected_version': 4})
        parsed = OperatorBrain._validate(requested)
        classified = brain_trust.classify_action(parsed)
        self.assertEqual(classified.action_class, 'planning_retry')
        self.assertEqual(brain_trust.authorization_mode(classified, {'eligible': True}, {'graduated': True}), 'ask_first')
        altered = deepcopy(requested)
        altered['target']['execution_engine'] = 'claude'
        with self.assertRaises(BrainError):
            OperatorBrain._validate(altered)
        altered = deepcopy(requested)
        altered['target']['expected_version'] = True
        with self.assertRaises(BrainError):
            OperatorBrain._validate(altered)

    def test_new_grant_names_retry_bound_and_old_grant_is_not_rewritten(self):
        idea = self._idea()
        goal = self._goal('Plan ' + idea.id)
        current = self._grant(goal, idea_ids=[idea.id], answered=False)
        old_payload = {key: value for key, value in current.payload.items() if key != 'planning_retry_limit'}
        old_payload['action_classes'] = [name for name in old_payload['action_classes'] if name != 'planning_retry']
        old = self.graph.put_node('Decision', old_payload, {'creator': self.ACTOR})
        self.graph.put_edge(old.id, goal.id, 'decides')
        self._authorize(old)
        self.assertNotIn('planning_retry', self.graph.require(old.id).payload['action_classes'])
        self.assertEqual(current.payload['planning_retry_limit'], 2)
        self.assertIn('at most two retries', current.payload['question'])

    def test_planning_and_mission_retries_use_their_distinct_grant_validators(self):
        for action, target, selected, unselected in (
                ('retry_planning', {'job_id': 'job', 'expected_version': 2},
                 'agentos.brain_planning.active_retry_grant', 'agentos.brain_delegation.active_retry_grant'),
                ('retry_pipeline', {'mission_id': 'mission'},
                 'agentos.brain_delegation.active_retry_grant', 'agentos.brain_planning.active_retry_grant')):
            with self.subTest(action=action), patch(selected, return_value={'fixture': action}) as validator, \
                    patch(unselected) as other:
                requested = proposal(action, target)
                classification = brain_trust.classify_action(requested)
                result = brain_delegation.delegated_provenance(self.graph, service=SimpleNamespace(),
                    classification=classification, proposal=requested, context={},
                    eligible={'eligible': True}, mode='ask_first', repository_identity=self.IDENTITY,
                    brain_epoch=2, actor=self.ACTOR)
                self.assertEqual(result, {'fixture': action})
                validator.assert_called_once()
                other.assert_not_called()
