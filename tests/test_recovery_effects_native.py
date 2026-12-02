"""Host proof: settle an issued merge using the native merge Receipt path."""

from copy import deepcopy
from unittest.mock import Mock, patch
from uuid import uuid4

from agentos import recovery_effects as recovery
from agentos.storage import delivery_attempts
from agentos.storage.effects import EffectStore
from agentos.workflow import WorkflowCommand
from tests.native_case import NativeCase
from tests.test_recovery_effects import merged_observation


class RecoveryEffectsNativeTest(NativeCase):
    def issued(self):
        mission = self.mission('delivery', payload={'repository': {'base_branch': 'main'}})
        run = self.graph.put_node('Run', {}, {'creator': 'fixture', 'mission': mission.id})
        self.graph.put_edge(mission.id, run.id, 'executed_as')
        pr = self.graph.put_node('PullRequest', {'number': 42, 'repository': 'fixture/repo',
            'url': 'https://github.com/fixture/repo/pull/42', 'head_branch': 'fixture/work',
            'head_commit': 'b' * 40}, {'creator': 'fixture'})
        self.graph.put_edge(run.id, pr.id, 'delivered_as')
        # Record a pre-existing issued intent, as recovered from its journal.
        with self.graph.transaction() as tx:
            delivery_attempts.record(tx, None, {'attempt_id': str(uuid4()), 'mission_id': mission.id,
                'run_id': run.id, 'pr_id': pr.id, 'pr_digest': pr.digest,
                'reviewed_head': 'b' * 40, 'phase': 'issued', 'receipt_id': None})
        return mission, run, pr

    def workflow_effect(self, label, *, ambiguous):
        self.mission(label)
        with patch('agentos.storage.workflow.effect_intents', return_value=('notify',)):
            event = self.workflow.apply(self.scope, self.project,
                WorkflowCommand(label, 'APPROVED', 'approve', expected_version=0), key=label + '-approve')
        effects = EffectStore(self.database)
        claim = effects.claim(self.scope, self.project, transition_event_id=event['event_id'])
        if ambiguous:
            effects.interrupted(self.scope, self.project, claim['id'], claim['claim_token'],
                                label + '-unknown', {'error': 'interrupted'})
        return claim['id']

    def effect_row(self, identity):
        with self.database.read_snapshot(self.scope) as conn:
            return conn.execute('SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s AND id=%s',
                                (self.scope.workspace, self.project, identity)).fetchone()

    def test_merge_receipt_settles_issued_attempt_and_preserves_workflow_ambiguity(self):
        mission, run, pr = self.issued()
        effect_id = self.workflow_effect('uncertain-workflow', ambiguous=True)
        active_id = self.workflow_effect('active-workflow', ambiguous=False)
        before = deepcopy(self.effect_row(effect_id))
        provider = Mock()
        provider.observe.side_effect = merged_observation
        token = self.graph.mutation_token()
        listed = recovery.inspect(self.graph, observer=provider.observe)
        self.assertEqual(self.graph.mutation_token(), token)
        self.assertEqual({row['kind'] for row in listed['uncertain']}, {'merge', 'notify'})
        self.assertNotIn(str(active_id), {row['id'] for row in listed['uncertain']})
        provider.observe.assert_not_called()
        result = recovery.inspect(self.graph, settle=True, observer=provider.observe)
        self.assertEqual(result['uncertain'], [dict(id=str(effect_id), kind='notify',
            mission='uncertain-workflow', reason='workflow_ambiguous')])
        self.assertEqual(self.effect_row(effect_id), before)
        with self.graph.transaction() as tx:
            attempt = delivery_attempts.latest(tx, mission.id)['payload']
        self.assertEqual(attempt['phase'], 'merged')
        receipt = self.graph.require(attempt['receipt_id'])
        self.assertEqual(receipt.type, 'Receipt')
        self.assertEqual(receipt.payload['effect'], 'merge')
        self.assertEqual(receipt.payload['run'], run.id)
        self.assertEqual(receipt.payload['head_commit'], 'b' * 40)
        self.assertEqual(receipt.payload['sha'], 'c' * 40)
        self.assertEqual([node.id for _, node in self.graph.neighbors(receipt.id, edge_type='receipt_of')], [pr.id])
        token = self.graph.mutation_token()
        recovery.inspect(self.graph, settle=True, observer=provider.observe)
        self.assertEqual(self.graph.mutation_token(), token)
        self.assertEqual([call[0] for call in provider.mock_calls], ['observe'])

    def test_invalid_merge_proof_rolls_back_receipt_and_keeps_attempt_issued(self):
        from dataclasses import replace
        self.issued()
        token = self.graph.mutation_token()
        result = recovery.inspect(self.graph, settle=True,
            observer=lambda record: replace(merged_observation(record), merge_commit=None))
        self.assertEqual(result['uncertain'][0]['reason'], 'settlement_failed')
        self.assertEqual(self.graph.mutation_token(), token)
        self.assertEqual(result['settled'], [])
