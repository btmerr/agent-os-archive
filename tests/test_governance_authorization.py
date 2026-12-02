"""Behavioral authorization proof using only in-memory synthetic identities."""

from copy import deepcopy
import unittest

from agentos import governance_contracts as contracts
from agentos.governance_authorization import authorize, can_grant
from agentos.governance_catalog import ACTIONS, permissions

WORKSPACE = '00000000-0000-4000-8000-000000000001'
PROJECT = '00000000-0000-4000-8000-000000000002'
PERSON = '00000000-0000-4000-8000-000000000003'
PRINCIPAL = '00000000-0000-4000-8000-000000000004'
OTHER = '00000000-0000-4000-8000-000000000005'
DIGEST = 'sha256:' + '1' * 64


def layer(scope, *, rules=None, denied=None):
    return dict(schema='agentos.governance.policy.v1', scope=scope,
                workspace_id=None if scope == 'installation' else WORKSPACE,
                project_id=PROJECT if scope == 'project' else None, version=1,
                rules=rules or [], denied_actions=denied or [])


def fixture(action='work.read'):
    scope = ACTIONS[action].scope
    workspace = None if scope == 'installation' else WORKSPACE
    project = PROJECT if scope == 'project' else None
    subject = dict(schema='agentos.governance.subject.v1', id=PRINCIPAL,
                   workspace_id=workspace, person_id=PERSON, kind='human', active=True,
                   authority_epoch=2, authenticated_at=900, assertion_digest=DIGEST,
                   initiating_people=[])
    resource = dict(schema='agentos.governance.resource.v1', id='work/fixture', scope=scope,
                    workspace_id=workspace, project_id=project, version=3, digest=DIGEST)
    layers = [layer('installation')]
    if workspace:
        layers.append(layer('workspace'))
    if project:
        layers.append(layer('project'))
    context = dict(schema='agentos.governance.context.v1', principal_id=PRINCIPAL, workspace_id=workspace,
                   project_id=project, permissions=[action], grantable_permissions=[],
                   authority_epoch=2, authority_version=1, expires_at=2000,
                   now=1000, action=action, action_digest=DIGEST,
                   resource_digest=contracts.fingerprint(resource), policies=layers)
    return subject, resource, context


class AuthorizationTest(unittest.TestCase):
    def evaluate(self, action='work.read'):
        s, r, c = fixture(action)
        return authorize(s, action, r, c)

    def test_read_and_write_need_permission_but_not_human_quorum(self):
        for action in ('work.read', 'work.comment'):
            with self.subTest(action=action):
                self.assertEqual(self.evaluate(action)['result'], 'allow')

    def test_delivery_and_grant_each_require_two_independent_humans(self):
        for action in ('mission.deliver', 'delivery.grant'):
            result = self.evaluate(action)
            self.assertEqual(result['result'], 'require_approval')
            self.assertEqual(result['quorum'], 2)
            self.assertIn('approval.security', result['required_capabilities'])

    def test_decision_cannot_drop_critical_safety_requirements(self):
        result = self.evaluate('mission.deliver')
        for field, value in (('result', 'allow'), ('step_up_seconds', 0),
                             ('required_capabilities', [])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                contracts.decision({**result, field: value})
        result = self.evaluate('audit.signing.manage')
        with self.assertRaises(ValueError):
            contracts.decision({**result, 'break_glass': True})

    def test_security_checks_cannot_be_satisfied_by_request_step_up(self):
        subject, resource, context = fixture('mission.deliver')
        context['permissions'] = []
        result = authorize(subject, 'mission.deliver', resource, context)
        self.assertEqual(result['result'], 'deny')
        self.assertEqual(result['reason'], 'governance.permission_missing')
        self.assertFalse(result['break_glass'])

    def test_expired_and_future_step_up_and_other_action_assertion_are_rejected(self):
        for timestamp, digest in ((100, DIGEST), (1001, DIGEST), (900, 'sha256:' + '2' * 64)):
            subject, resource, context = fixture('mission.deliver')
            subject.update(authenticated_at=timestamp, assertion_digest=digest)
            result = authorize(subject, 'mission.deliver', resource, context)
            self.assertEqual(result['result'], 'require_step_up')
            self.assertEqual(result['quorum'], 2)

    def test_machine_request_keeps_human_sponsor_and_quorum_obligations(self):
        subject, resource, context = fixture('mission.deliver')
        subject.update(kind='agent_workload', person_id=None, authenticated_at=None,
                       assertion_digest=None, initiating_people=[PERSON])
        result = authorize(subject, 'mission.deliver', resource, context)
        self.assertEqual(result['reason'], 'governance.human_sponsor_required')
        self.assertEqual(result['quorum'], 2)

    def test_machine_cannot_administer_identity_or_claim_personhood(self):
        subject, resource, context = fixture('identity.invite')
        subject.update(kind='service', person_id=None, authenticated_at=None, assertion_digest=None)
        self.assertEqual(authorize(subject, 'identity.invite', resource, context)['result'], 'deny')
        subject['person_id'] = PERSON
        with self.assertRaisesRegex(ValueError, 'machine_is_not_person'):
            authorize(subject, 'identity.invite', resource, context)

    def test_scope_mismatch_revocation_and_expiry_deny(self):
        cases = [('subject', 'id', OTHER), ('subject', 'workspace_id', OTHER), ('context', 'workspace_id', OTHER),
                 ('context', 'project_id', OTHER), ('subject', 'active', False),
                 ('subject', 'authority_epoch', 1), ('context', 'expires_at', 1000)]
        for target, key, value in cases:
            with self.subTest(target=target, key=key):
                subject, resource, context = fixture()
                (subject if target == 'subject' else context)[key] = value
                # Wrong-scope policy/context combinations must also fail closed.
                try:
                    result = authorize(subject, 'work.read', resource, context)
                except ValueError:
                    continue
                self.assertEqual(result['result'], 'deny')

    def test_approval_capability_cannot_be_silently_allowed_at_low_risk(self):
        subject, resource, context = fixture()
        for quorum in (0, 1):
            context['policies'][1]['rules'] = [dict(action='work.read', risk='low', quorum=quorum,
                required_capabilities=['approval.compliance'], break_glass=False)]
            with self.subTest(quorum=quorum), self.assertRaisesRegex(ValueError, 'approval_risk_required'):
                authorize(subject, 'work.read', resource, context)

    def test_role_diversity_across_policy_layers_needs_distinct_quorum_seats(self):
        subject, resource, context = fixture('mission.execute')
        for index, capability in ((1, 'approval.security'), (2, 'approval.compliance')):
            context['policies'][index]['rules'] = [dict(action='mission.execute', risk='high',
                quorum=1, required_capabilities=[capability], break_glass=False)]
        result = authorize(subject, 'mission.execute', resource, context)
        self.assertEqual(result['quorum'], 2)
        self.assertEqual(result['result'], 'require_approval')

    def test_missing_or_wrong_policy_layer_never_falls_back(self):
        for change in ('missing', 'duplicate', 'wrong_workspace'):
            subject, resource, context = fixture()
            if change == 'missing':
                context['policies'].pop()
            elif change == 'duplicate':
                context['policies'][1] = layer('installation')
            else:
                context['policies'][1]['workspace_id'] = OTHER
            with self.subTest(change=change), self.assertRaises(ValueError):
                authorize(subject, 'work.read', resource, context)

    def test_authority_snapshot_cannot_be_reused_for_another_resource_or_action(self):
        subject, resource, context = fixture()
        context['permissions'].append('work.comment')
        self.assertEqual(authorize(subject, 'work.comment', resource, context)['reason'],
                         'governance.authority_target_mismatch')
        for field, value in (('id', 'work/different'), ('version', 4)):
            changed = {**resource, field: value}
            self.assertEqual(authorize(subject, 'work.read', changed, context)['reason'],
                             'governance.authority_target_mismatch')

    def test_any_policy_denial_wins_over_other_layers(self):
        for index in range(3):
            subject, resource, context = fixture()
            context['policies'][index]['denied_actions'] = ['work.read']
            self.assertEqual(authorize(subject, 'work.read', resource, context)['reason'],
                             'governance.policy_denied')

    def test_policy_can_raise_risk_and_require_compliance_but_not_lower_floor(self):
        subject, resource, context = fixture('mission.execute')
        rule = dict(action='mission.execute', risk='critical', quorum=2,
                    required_capabilities=['approval.compliance'], break_glass=False)
        context['policies'][1]['rules'] = [rule]
        result = authorize(subject, 'mission.execute', resource, context)
        self.assertEqual(result['quorum'], 2)
        self.assertIn('approval.compliance', result['required_capabilities'])
        self.assertIn('approval.security', result['required_capabilities'])
        self.assertFalse(result['break_glass'])
        rule.update(risk='low', quorum=0)
        with self.assertRaisesRegex(ValueError, 'policy_floor'):
            authorize(subject, 'mission.execute', resource, context)

    def test_contract_input_and_result_are_not_shared_mutable_authority(self):
        subject, resource, context = fixture()
        before = deepcopy((subject, resource, context))
        first = authorize(subject, 'work.read', resource, context)
        first['required_capabilities'].append('approval.security')
        second = authorize(subject, 'work.read', resource, context)
        self.assertEqual(second['required_capabilities'], [])
        self.assertEqual((subject, resource, context), before)
        context['authority_version'] += 1
        self.assertNotEqual(second['evaluation_digest'],
                            authorize(subject, 'work.read', resource, context)['evaluation_digest'])

    def test_unknown_action_permission_kind_schema_and_policy_field_fail_closed(self):
        subject, resource, context = fixture()
        with self.assertRaisesRegex(ValueError, 'unknown_action'):
            authorize(subject, 'anything.*', resource, context)
        mutations = [('subject', 'kind', 'owner'), ('subject', 'schema', 'v2'),
                     ('context', 'permissions', ['*']), ('subject', 'active', 1)]
        for target, key, value in mutations:
            s, r, c = fixture()
            (s if target == 'subject' else c)[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                authorize(s, 'work.read', r, c)
        context['policies'][0]['ignore_denials'] = True
        with self.assertRaises(ValueError):
            authorize(subject, 'work.read', resource, context)

    def test_grantability_is_separate_from_possession(self):
        _, _, context = fixture('role.bind')
        self.assertFalse(can_grant(context, ['role.bind']))
        context['grantable_permissions'] = ['work.read']
        self.assertTrue(can_grant(context, ['work.read']))
        self.assertFalse(can_grant(context, ['installation.manage']))
        context['expires_at'] = context['now']
        self.assertFalse(can_grant(context, ['work.read']))

    def test_reserved_permissions_cannot_enter_custom_roles(self):
        self.assertEqual(permissions(['work.read'], custom=True), {'work.read'})
        for name in ('workspace.transfer', 'audit.signing.manage', 'break_glass.manage'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'reserved_permission'):
                permissions([name], custom=True)

    def test_no_email_alias_or_owner_boolean_can_replace_person_id(self):
        subject, _, _ = fixture()
        subject['person_id'] = 'alex@somewhere'
        with self.assertRaisesRegex(ValueError, 'invalid_identity'):
            contracts.subject(subject)
        subject['person_id'] = PERSON
        subject['owner'] = True
        with self.assertRaises(ValueError):
            contracts.subject(subject)
