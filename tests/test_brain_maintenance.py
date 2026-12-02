"""Owner-scoped protected repairs; disposable graph and checkout only."""

from copy import deepcopy
from unittest import mock
from types import SimpleNamespace

from agentos import brain_maintenance as maintenance, brain_trust, brain_delegation
from agentos.brain import OperatorBrain
from agentos.errors import ServiceError
from agentos.ids import utc_now
from agentos.mission import mission_digest
from tests.support_brain import ScriptedTransport, proposal
from tests import test_submit_spec as submit_spec_fixture
from tests.test_submit_spec import _spec, _git
from tests.factories import NativeGraphCase


class MaintenanceAssertions:
    def prepare(self):
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.service.transports['claude'] = ScriptedTransport()
        self.service.check_engine_mix = lambda **kwargs: {}
        self.service._planning_execution_engines = lambda _engine: {'claude', 'codex'}
        self.brain = OperatorBrain(self.service, self.repo)
        self.core = self.spec(['agentos/access_broker.py', 'agentos/service.py', 'tests/gate_manifest.json'], 'core recovery')
        self.kimi = self.spec(['agentos/mission.py', 'agentos/routing.py', 'tests/gate_manifest.json'], 'Kimi settings repair')
        self.brain.nudge('Complete Mission ' + self.core['mission_id'] + ' and Mission ' + self.kimi['mission_id'])

    def spec(self, paths, goal='repair', **extra):
        return self.service.submit_spec(spec=_spec(goal=goal, outcome='The requested repair works',
            included_scope=['Repair this exact code'], excluded_scope=['No new privileges'], writable_paths=paths,
            limits={'max_files': 6, 'timeout_seconds': 900, 'max_diff_lines': 500}, **extra),
            repo_root=str(self.repo), execution_engine='claude', review_engine='codex')

    def grant(self, authorize=True):
        issued = self.brain.conversational_intent('/delegate-maintenance '
            + self.core['mission_id'] + ' ' + self.kimi['mission_id'])
        if authorize:
            self.service.answer_decision(decision_id=issued['decision_id'], choice='authorize',
                approver=self.owner, channel='browser')
        return self.graph.require(issued['decision_id'])

    def bind(self, card, view=None, action='approve', context=None):
        view = view or self.core
        return maintenance.binding(self.service, card, self.graph.require(view['mission_id']),
            action, context or {}, world_digest='observed-world')

    def observe_trust(self, item):
        self.observed_world_digest = self.brain.sense()[1]
        return self.brain._trust_provenance(item, observed_world_digest=self.observed_world_digest)

    def test_explicit_card_covers_core_and_kimi_and_keeps_old_grants_inert(self):
        card = self.grant(False)
        self.assertIn('independent review', card.payload['question'])
        self.assertIn('agentos/mission.py', card.payload['question'])
        self.assertIn('agentos/access_broker.py', card.payload['question'])
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'owner_authorization_required'):
            self.bind(card)
        with self.assertRaisesRegex(ServiceError, 'owner_channel_required'):
            self.service.answer_decision(decision_id=card.id, choice='authorize', approver='operator-brain')
        self.service.answer_decision(decision_id=card.id, choice='authorize', approver=self.owner, channel='browser')
        for view in (self.core, self.kimi):
            grant = self.bind(card, view)
            self.assertEqual(maintenance.require(self.service, grant, mission_id=view['mission_id']), grant)
            self.assertEqual(brain_trust.classify_action(proposal('approve', {'mission_id':view['mission_id']}),
                affected_paths=view['mission']['writable_paths']).band, brain_trust.BAND_DENIED)
        old = brain_delegation.create_decision(self.graph, goal=self.brain._active_intent_node(),
            idea_ids=[], mission_ids=[self.core['mission_id']], repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)[0]
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'grant_invalid'):
            self.bind(old)

    def test_reply_claim_fences_only_the_conversation_head_it_answered(self):
        from agentos.intent_trace import resolve_planning_conversation
        mission_id = self.core['mission_id']
        head = resolve_planning_conversation(self.graph, self.graph.require(mission_id))
        self.assertIsNotNone(head)
        def claim(action, mission=mission_id):
            return self.service.claim_operator_brain_action(mission_id=mission,
                mission_version=self.service.operator_mission_version(mission),
                world_digest='observed-world', action=action, actor='operator-brain')
        first = claim('reply')
        self.assertTrue(first['effect'], first)
        self.assertEqual(self.graph.require(first['claim_id']).payload['conversation_head'], head.id)
        # The same head again is a replay of the same reply.
        replay = claim('reply')
        self.assertEqual((replay['status'], replay['claim_id']), ('duplicate', first['claim_id']))
        # The owner amended the conversation: the head advanced, but the Brain's
        # admitted reply never reached it, so the claim still fences.
        amended = self.graph.put_node('Conversation', {**head.payload, 'turns': [
            *head.payload['turns'], {'role': self.owner, 'text': 'Narrow it.', 'at': utc_now()}]},
            {'creator': 'fixture'})
        self.graph.put_edge(amended.id, head.id, 'supersedes')
        fenced = claim('reply')
        self.assertEqual((fenced['status'], fenced['claim_id']), ('duplicate', first['claim_id']))
        # The Brain's reply reached the conversation and the planner answered it:
        # the next reply is a new effect at the unchanged mission version.
        answered = self.graph.put_node('Conversation', {**amended.payload, 'turns': [
            *amended.payload['turns'],
            {'role': brain_trust.OPERATOR_ACTOR, 'text': 'Take option 1.', 'at': utc_now()},
            {'role': 'oracle', 'text': 'Which base?', 'kind': 'message', 'at': utc_now()}]},
            {'creator': 'fixture'})
        self.graph.put_edge(answered.id, amended.id, 'supersedes')
        second = claim('reply')
        self.assertTrue(second['effect'], second)
        self.assertEqual(self.graph.require(second['claim_id']).payload['conversation_head'], answered.id)
        self.assertEqual(claim('reply')['status'], 'duplicate')
        # Reply claims still fence every other action at this version.
        self.assertEqual(claim('land')['status'], 'duplicate')
        # A reply claim recorded without a head (older Brains) keeps fencing.
        kimi = self.kimi['mission_id']
        with self.graph.transaction() as tx:
            old = tx.put_node('Event', {'kind': 'operator_brain.effect_claimed', 'repo_root': str(self.repo),
                'mission_id': kimi, 'mission_version': self.service.operator_mission_version(kimi),
                'world_digest': 'observed-world', 'action': 'reply'}, {'creator': 'operator-brain'})
            tx.put_edge(old.id, kimi, 'derived_from')
        fenced = claim('reply', kimi)
        self.assertEqual((fenced['status'], fenced['claim_id']), ('duplicate', old.id))

    def test_an_answered_reply_claim_lets_the_replaced_build_be_cancelled(self):
        # 2026-11-06: a corrective reply on a ready Build left its version
        # unchanged, so the reply's claim fenced the cancel of that Build.
        from agentos.intent_trace import resolve_planning_conversation
        mission_id = self.core['mission_id']
        head = resolve_planning_conversation(self.graph, self.graph.require(mission_id))
        def claim(action):
            return self.service.claim_operator_brain_action(mission_id=mission_id,
                mission_version=self.service.operator_mission_version(mission_id),
                world_digest='observed-world', action=action, actor='operator-brain')
        first = claim('reply')
        self.assertTrue(first['effect'], first)
        self.assertEqual(claim('cancel')['status'], 'duplicate')
        amended = self.graph.put_node('Conversation', {**head.payload, 'turns': [
            *head.payload['turns'], {'role': self.owner, 'text': 'Narrow it.', 'at': utc_now()}]},
            {'creator': 'fixture'})
        self.graph.put_edge(amended.id, head.id, 'supersedes')
        self.assertEqual(claim('cancel')['status'], 'duplicate', "an owner amendment answers nothing")
        answered = self.graph.put_node('Conversation', {**amended.payload, 'turns': [
            *amended.payload['turns'],
            {'role': brain_trust.OPERATOR_ACTOR, 'text': 'Re-issue it on main.', 'at': utc_now()},
            {'role': 'oracle', 'text': 'Re-issued.', 'kind': 'message', 'at': utc_now()}]},
            {'creator': 'fixture'})
        self.graph.put_edge(answered.id, amended.id, 'supersedes')
        self.assertEqual(claim('land')['status'], 'duplicate')
        cancel = claim('cancel')
        self.assertTrue(cancel['effect'], cancel)
        self.assertNotIn('conversation_head', self.graph.require(cancel['claim_id']).payload)
        self.assertEqual(claim('cancel')['status'], 'duplicate')

    def test_guarded_native_approval_still_requires_digest_ready_spec_and_no_override(self):
        grant = self.bind(self.grant())
        args = dict(mission_id=self.core['mission_id'], digest=self.core['mission_digest'],
                    base_commit=self.core['mission']['repository']['base_commit'],
                    approver='operator-brain', goal_delegation=grant)
        with self.assertRaisesRegex(ServiceError, 'override_forbidden'):
            self.service.approve(**args, override_preflight=True, preflight_override_reason='Do not allow this')
        with self.assertRaisesRegex(Exception, 'digest'):
            self.service.approve(**{**args, 'digest': 'sha256:wrong'})
        with mock.patch.object(self.service, '_run_effects'):
            self.assertEqual(self.service.approve(**args)['state'], 'APPROVED')
        self.assertEqual(self.service._recorded_lane(self.core['mission_id'])['workflow_mode'], 'guarded')

    def test_successor_must_stay_in_family_paths_limits_and_authority(self):
        card = self.grant()
        successor = self.spec(self.core['mission']['writable_paths'], 'corrected core recovery')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'mission_out_of_scope'):
            self.bind(card, successor)
        self.graph.put_edge(successor['mission_id'], self.core['mission_id'], 'supersedes')
        self.bind(card, successor)
        extra = self.spec([*self.core['mission']['writable_paths'], 'agentos/principals.py'])
        self.graph.put_edge(extra['mission_id'], self.core['mission_id'], 'supersedes')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'paths_exceed_grant'):
            self.bind(card, extra)
        for field, value, error in [('limits', {**successor['mission']['limits'], 'timeout_seconds': 9999}, 'limits_exceed_grant'),
                ('network', True, 'runtime_authority_changed')]:
            payload = {**successor['mission'], field: value}
            node = self.graph.put_node('Mission', payload, {'creator':'fixture'})
            self.graph.put_edge(node.id, self.core['mission_id'], 'supersedes')
            with self.assertRaisesRegex(brain_delegation.DelegationError, error):
                self.bind(card, {'mission_id':node.id})

    def test_pause_supersede_revocation_and_foreign_repository_refuse_existing_binding(self):
        card = self.grant()
        grant = self.bind(card)
        self.brain.conversational_intent('/pause')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'goal_inactive'):
            maintenance.require(self.service, grant, mission_id=self.core['mission_id'])
        self.brain.conversational_intent('/resume')
        maintenance.require(self.service, grant, mission_id=self.core['mission_id'])
        self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'grant_invalid'):
            maintenance.require(self.service, grant, mission_id=self.core['mission_id'])
        card = self.grant()
        grant = self.bind(card)
        with mock.patch.object(self.service, '_canonical_repository_identity', return_value='other-repository'):
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'grant_invalid'):
                maintenance.require(self.service, grant, mission_id=self.core['mission_id'])
        self.brain.nudge('A different assignment')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'goal_inactive'):
            maintenance.require(self.service, grant, mission_id=self.core['mission_id'])

    def test_no_grant_for_destructive_credential_acceptance_or_general_decision_actions(self):
        card = self.grant()
        for action in ('cancel', 'answer_decision', 'submit_idea', 'deploy', 'accept_result', 'grant', 'shell'):
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'action_unsupported'):
                self.bind(card, action=action)

    def test_owner_can_revoke_while_goal_is_paused_without_resuming_work(self):
        card = self.grant()
        value = self.bind(card)
        self.brain.conversational_intent('/pause')
        self.assertEqual(self.brain.conversational_intent('/revoke-maintenance ' + card.id)['status'], 'revoked')
        self.brain.conversational_intent('/resume')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'grant_invalid'):
            maintenance.require(self.service, value, mission_id=self.core['mission_id'])

    def test_classifier_and_claim_recheck_current_grant(self):
        card = self.grant()
        item = {**proposal('approve', {'mission_id':self.core['mission_id']}),
                'mission_id':self.core['mission_id'], 'world_digest':'observed-world',
                'mission_version':self.service.operator_mission_version(self.core['mission_id'])}
        classification, trust = self.brain._trust_provenance(item)
        self.assertNotEqual(classification.band, brain_trust.BAND_DENIED)
        self.assertEqual(trust['authorization_mode'], brain_delegation.AUTHORIZATION_MODE)
        self.assertFalse(self.brain._authorization_required(item))
        self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'grant_invalid'):
            self.service.claim_operator_brain_action(mission_id=self.core['mission_id'],
                mission_version=item['mission_version'], world_digest=item['world_digest'], action='approve',
                actor='operator-brain', goal_delegation=trust['goal_delegation'])

    def test_existing_pending_correction_runs_under_grant_without_a_new_owner_card(self):
        goal = self.brain._active_intent_node()
        item = proposal('reply', {'conversation_id': self.core['conversation_id'],
                                'message': 'Correct the recorded review findings; retain the approved scope.'})
        _, trust = self.observe_trust(item)
        event = self.brain._event('operator_brain.decision', {**item, **trust,
            'standing_intent_id': goal.id, 'repo_root': self.brain.repo_root,
            'state_digest': self.observed_world_digest}, goal.id)
        pending = self.brain._escalate(item, event)
        self.assertEqual(pending['status'], 'awaiting_human')
        self.grant()
        with mock.patch.object(self.service, 'reply', return_value={'state':'PLANNING'}) as reply, \
                mock.patch.object(self.brain, 'sense', side_effect=AssertionError('classification re-sensed')):
            resumed = brain_delegation.withdraw_grant_covered_cards(self.brain, goal.id)
        self.assertEqual(len(resumed), 1)
        reply.assert_called_once()
        self.assertEqual(resumed[0]['status'], 'acted')
        self.assertFalse(self.brain._pending_authorizations())
        batch = brain_delegation.goal_ratification_batch(self.graph, goal=goal, brain_epoch=2,
            actor=self.brain.actor, owner_actors={self.owner})
        self.assertTrue(batch['effects'][0]['audit'], batch)
        self.assertIsNone(batch['effects'][0]['mission_id'], 'A pending reply is not a delivered Mission')

    def test_structured_amendment_is_not_a_substantive_replan_and_target_is_bound(self):
        self.grant()
        target = {'conversation_id':self.core['conversation_id'],
                  'expected_conversation_id':self.core['conversation_id'],
                  'message':'REVISED: change the repair implementation after this control edit.',
                  'amendments':{'phase_controls':{'review_engine':'codex'}}}
        _, trust = self.observe_trust(proposal('reply', target))
        grant = trust['goal_delegation']
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'target_changed'):
            maintenance.require(self.service, grant, mission_id=self.core['mission_id'], action='reply',
                                target={**target, 'message':'Different effect'})
        revised = self.service.reply(**target, actor='operator-brain')
        for field in ('goal', 'outcome', 'included_scope', 'success_criteria', 'verification_commands'):
            self.assertEqual(revised['mission'][field], self.core['mission'][field])
        next_target = {'conversation_id':revised['conversation_id'],
                       'message':'REVISED: apply the independent review findings within this same scope.'}
        _, trust = self.observe_trust(proposal('reply', next_target))
        self.assertIn('goal_delegation', trust)
        reply_binding = trust['goal_delegation']
        from tests.factories import ScriptedOracleTransport
        planner = ScriptedOracleTransport([{'kind':'proposal', 'text':'Corrected implementation plan',
            'mission':_spec(goal='Correct the recorded core review findings', outcome='The requested repair works',
                included_scope=['Repair this exact code'], excluded_scope=['No new privileges'],
                writable_paths=self.core['mission']['writable_paths'], limits=self.core['mission']['limits'])}])
        self.service.transports['codex'] = planner
        successor = self.service.reply(**next_target, actor='operator-brain')
        self.assertEqual(len(planner.calls), 1)
        self.assertNotEqual(successor['mission_id'], revised['mission_id'])
        self.assertEqual(successor['mission']['goal'], 'Correct the recorded core review findings')
        event = SimpleNamespace(payload={'action':'reply', 'target':next_target,
            'goal_delegation':reply_binding, 'result':successor})
        self.assertEqual(maintenance.reply_result_mission_id(self.graph, event), successor['mission_id'])
        _, trust = self.observe_trust(proposal('approve', {'mission_id':successor['mission_id']}))
        self.assertIn('goal_delegation', trust, 'Real amendment and replan lineage lost scoped authority')

    def test_dispatch_time_revocation_records_a_durable_refusal(self):
        card = self.grant()
        item = proposal('reply', {'conversation_id':self.core['conversation_id'], 'message':'Correct this plan.'})
        _, trust = self.observe_trust(item)
        goal = self.brain._active_intent_node()
        source = self.brain._event('operator_brain.decision', {**item, **trust,
            'standing_intent_id':goal.id, 'repo_root':self.brain.repo_root}, goal.id)
        self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        with mock.patch.object(self.service, 'reply') as reply:
            result = self.brain._execute(item, source=source.id, trust_provenance=trust)
        reply.assert_not_called()
        self.assertEqual(result['status'], 'failure')
        event = self.graph.require(result['event_id'])
        self.assertEqual(event.payload['kind'], 'operator_brain.action')
        self.assertIn('brain.maintenance.grant_invalid', event.payload['error'])

    def test_supplied_observation_never_resenses_and_missing_observation_grants_nothing(self):
        self.grant()
        item = proposal('reply', {'conversation_id': self.core['conversation_id'], 'message': 'Correct this plan.'})
        observed = self.brain.sense()[1]
        with mock.patch.object(self.brain, 'sense', side_effect=AssertionError('classification re-sensed')):
            _, granted = self.brain._trust_provenance(item, observed_world_digest=observed)
            _, absent = self.brain._trust_provenance(item)
        self.assertEqual(granted['goal_delegation']['world_digest'], observed)
        self.assertNotIn('goal_delegation', absent)

    def test_board_dispatch_reuses_its_harness_observation(self):
        self.grant()
        item = proposal('reply', {'conversation_id': self.core['conversation_id'], 'message': 'Correct this plan.'})
        observed = self.brain.sense()[1]
        goal = self.brain._active_intent_node()
        with mock.patch.object(self.brain, 'sense', side_effect=AssertionError('classification re-sensed')), \
                mock.patch.object(self.service, 'reply', return_value={'state': 'PLANNING'}):
            result = self.brain._dispatch_board_proposal(item, state_digest=observed,
                intent=goal, transport=self.service.transports['claude'])
        self.assertEqual(result['status'], 'acted', result)
        event = self.graph.require(result['event_id'])
        self.assertEqual(event.payload['goal_delegation']['world_digest'], observed)

    def test_interactive_dispatch_observes_once_and_passes_that_context(self):
        self.grant()
        item = proposal('reply', {'conversation_id': self.core['conversation_id'], 'message': 'Correct this plan.'})
        self.service.transports['claude'].responses.append(item)
        self.brain.conversational_intent('Correct the existing core plan.', mode='follow_up')
        turn = self.brain._pending_conversation()
        with mock.patch.object(self.brain, 'sense', wraps=self.brain.sense) as sense, \
                mock.patch.object(self.service, 'reply', return_value={'state': 'PLANNING'}):
            result = self.brain._answer_conversation(turn)
        self.assertEqual(result['status'], 'acted', result)
        sense.assert_called_once()
        self.assertTrue(self.graph.require(result['event_id']).payload['goal_delegation']['world_digest'])

    def test_recorded_observation_cannot_reuse_a_changed_mission_version(self):
        self.grant()
        item = proposal('approve', {'mission_id': self.core['mission_id']})
        _, trust = self.observe_trust(item)
        grant = trust['goal_delegation']
        with mock.patch.object(self.service, '_run_effects'):
            self.service.approve(mission_id=self.core['mission_id'], digest=self.core['mission_digest'],
                base_commit=self.core['mission']['repository']['base_commit'],
                approver='operator-brain', goal_delegation=grant)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'binding_stale'):
            maintenance.require(self.service, grant, mission_id=self.core['mission_id'], action='approve')

    def test_historical_maintenance_approval_remains_auditable_after_revocation_and_completion(self):
        card = self.grant()
        item = {**proposal('approve', {'mission_id':self.core['mission_id']}),
                'mission_id':self.core['mission_id'], 'world_digest':'observed-world',
                'mission_version':self.service.operator_mission_version(self.core['mission_id'])}
        _, trust = self.brain._trust_provenance(item)
        goal = self.brain._active_intent_node()
        source = self.brain._event('operator_brain.decision', {**item, **trust,
            'standing_intent_id':goal.id, 'repo_root':self.brain.repo_root}, goal.id)
        with mock.patch.object(self.service, '_run_effects'):
            result = self.brain._execute(item, source=source.id, trust_provenance=trust)
        self.assertEqual(result['status'], 'acted', result)
        event = self.graph.require(result['event_id'])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event, owner_actors={self.owner}))
        self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        self.brain.conversational_intent('/complete')
        batch = brain_delegation.goal_ratification_batch(self.graph, goal=goal,
            brain_epoch=2, actor=self.brain.actor, owner_actors={self.owner})
        self.assertEqual(len(batch['effects']), 1, batch)
        self.assertTrue(batch['effects'][0]['audit'], batch)
        self.assertEqual(batch['effects'][0]['mission_id'], self.core['mission_id'])
        forged = self.graph.put_node('Event', {**event.payload,
            'goal_delegation':{**event.payload['goal_delegation'], 'mission_digest':'different'}},
            {'creator':self.brain.actor})
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, forged, owner_actors={self.owner}))

    def test_maintenance_retry_uses_the_existing_diagnosis_budget_counter(self):
        card = self.grant()
        diagnosis = self.brain._event(brain_delegation.RECOVERY_DIAGNOSIS_KIND,
            {'mission_id':self.core['mission_id'], 'disposition':'retry_pipeline', 'budget_limit':1,
             'digest':'fixture-diagnosis', 'proposed_action':{'action':'retry_pipeline'}}, self.core['mission_id'])
        state = {**self.service._mission_row(self.core['mission_id']), 'state':'FAILED'}
        with mock.patch.object(self.service, '_mission_row', return_value=state):
            value = self.bind(card, action='retry_pipeline',
                context={'diagnosis_id':diagnosis.id, 'diagnosis_digest':'fixture-diagnosis'})
            self.brain._event('operator_brain.action', {'status':'failure', 'action':'retry_pipeline',
                'authorization_mode':brain_delegation.AUTHORIZATION_MODE, 'goal_delegation':value}, diagnosis.id)
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'retry_budget_exhausted'):
                self.bind(card, action='retry_pipeline',
                    context={'diagnosis_id':diagnosis.id, 'diagnosis_digest':'fixture-diagnosis'})

    def test_landing_adapter_preserves_the_exact_maintenance_binding(self):
        from agentos.brain_autopilot import plain_effect
        value = self.bind(self.grant(), action='land')
        with mock.patch.object(self.service, 'merge_delivered', return_value={'merged':False, 'reason':'fixture'}) as merge:
            plain_effect(self.brain, 'land', {'mission_id':self.core['mission_id']}, {'goal_delegation':value})
        merge.assert_called_once_with(self.core['mission_id'], delegated_by='operator-brain', goal_delegation=value)

    def test_zero_fix_budget_is_preserved_and_cannot_be_increased(self):
        self.core = self.service.submit_spec(spec=_spec(goal='No automatic fix attempts',
            writable_paths=['agentos/mission.py'], limits={'max_files':1, 'timeout_seconds':900,
                'max_diff_lines':100, 'max_fix_runs':0}), repo_root=str(self.repo),
                execution_engine='claude', review_engine='codex')
        self.brain.nudge('Repair Mission ' + self.core['mission_id'] + ' and Mission ' + self.kimi['mission_id'])
        card = self.grant()
        self.bind(card)
        payload = {**self.core['mission'], 'limits':{**self.core['mission']['limits'], 'max_fix_runs':1}}
        successor = self.graph.put_node('Mission', payload, {'creator':'fixture'})
        self.graph.put_edge(successor.id, self.core['mission_id'], 'supersedes')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'limits_exceed_grant'):
            self.bind(card, {'mission_id':successor.id})

    def test_existing_high_assurance_per_merge_authority_is_not_bypassed(self):
        card = self.grant()
        with mock.patch.object(brain_delegation, '_mission_workflow_mode', return_value='high_assurance'):
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'owner_merge_required'):
                self.bind(card, action='land')


class MaintenanceTest(MaintenanceAssertions, NativeGraphCase):
    def setUp(self):
        super().setUp()
        submit_spec_fixture.set_up_submit_spec(self)
        self.owner = 'brian'
        self.prepare()
