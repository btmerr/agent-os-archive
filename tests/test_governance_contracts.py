"""Audit and cutover rejection cases. No DB, network, or production state."""

from copy import deepcopy
import unittest
import json
from pathlib import Path
import subprocess
import sys

from agentos import governance_audit as audit, governance_contracts as c
from agentos import governance_migration as migration
from tests.test_governance_authorization import fixture, WORKSPACE, PROJECT, OTHER, DIGEST


def event():
    subject, _, _ = fixture()
    return dict(schema='agentos.governance.audit_event.v1', id=OTHER,
                journal='workspace', workspace_id=WORKSPACE, project_id=PROJECT,
                sequence=1, actor=subject, request_id='request-fixture', action='work.read',
                action_digest=DIGEST, policy_digest=DIGEST, outcome='succeeded',
                recorded_at=1000, approval_ids=[], evidence_digests=[], assurance='attributed')


def migration_state():
    return dict(schema='agentos.governance.migration.v1', mode='enforced',
                candidate_commit='a' * 40, contract_digest=DIGEST,
                verified_gates=sorted(migration.GATES), verified_surfaces=sorted(migration.SURFACES))


class AuditTest(unittest.TestCase):
    def test_owner_probe_rejects_untrusted_checkpoint_and_duplicate_csrf_header(self):
        command = [sys.executable, '-B', '-P', str(Path(__file__).resolve().parents[1] /
                   'tools/governance_contract_probe.py'), 'batch']
        inputs = [dict(mode='signed_checkpoint', input=dict(checkpoint={},trusted_public_key='00'*32)),
                  dict(mode='auth_csrf', input=dict(headers=[['X-AgentOS-Auth-CSRF','0'*64]]*2,
                                                   key='fixture',context='session',cookie='fixture'))]
        completed = subprocess.run([*command,*map(json.dumps,inputs)],capture_output=True,text=True)
        self.assertEqual(completed.returncode,0,completed.stderr)
        self.assertEqual([json.loads(line) for line in completed.stdout.splitlines()],
                         [{'error':'governance.checkpoint_invalid'},{'error':'governance.authentication_failed'}])

    def test_private_storage_probe_exposes_replay_rejection_and_private_projection(self):
        command = [sys.executable, '-B', '-P', str(Path(__file__).resolve().parents[1] /
                   'tools/governance_contract_probe.py'), 'batch']
        inputs = [{'mode': 'state_replay', 'input': [[]]},
                  {'mode': 'state_projection', 'input': {'id': OTHER, 'name': 'private label'}}]
        completed = subprocess.run([*command, *map(json.dumps, inputs)], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        values = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(values[0], {'error': 'governance.transition_invalid'})
        self.assertEqual(values[1]['id'], OTHER)
        self.assertNotIn('private label', completed.stdout)
        self.assertEqual(set(values[1]['name']), {'commitment'})

    def test_private_acceptance_probe_runs_real_contract_code(self):
        command = [sys.executable, '-B', '-P', str(Path(__file__).resolve().parents[1] /
                   'tools/governance_contract_probe.py'), 'event']
        for payload, expected in ((event(), {'valid': True}),
                                  ({**event(), 'project_id': None}, {'error': 'governance.audit_scope_mismatch'})):
            completed = subprocess.run([*command, json.dumps(payload)], capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout), expected)

    def test_private_acceptance_batch_keeps_every_case_result(self):
        command = [sys.executable, '-B', '-P', str(Path(__file__).resolve().parents[1] /
                   'tools/governance_contract_probe.py'), 'batch']
        inputs = [event(), {**event(), 'project_id': None}]
        completed = subprocess.run([*command, *[json.dumps({'mode': 'event', 'input': item})
                                                for item in inputs]], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual([json.loads(line) for line in completed.stdout.splitlines()],
                         [{'valid': True}, {'error': 'governance.audit_scope_mismatch'}])
    def test_action_cannot_use_the_wrong_journal_or_drop_its_project(self):
        for field, replacement in (('project_id', None), ('action', 'installation.manage'),
                                   ('action', 'auth.login')):
            value = {**event(), field: replacement}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'audit_scope_mismatch'):
                audit.event(value)

    def test_actor_attribution_cannot_cross_workspace(self):
        value = event()
        self.assertEqual(audit.event(value), value)
        value['actor']['workspace_id'] = OTHER
        with self.assertRaisesRegex(ValueError, 'audit_scope_mismatch'):
            audit.event(value)

    def test_pre_workspace_failure_has_no_fabricated_actor(self):
        value = event()
        value.update(journal='installation', workspace_id=None, project_id=None,
                     actor=None, action='auth.denied', outcome='denied',
                     action_digest=None, policy_digest=None)
        self.assertIsNone(audit.event(value)['actor'])
        value['outcome'] = 'succeeded'
        with self.assertRaisesRegex(ValueError, 'unresolved_actor_success'):
            audit.event(value)

    def test_unknown_actor_cannot_select_victim_workspace_log(self):
        value = event()
        value.update(actor=None, outcome='denied')
        with self.assertRaisesRegex(ValueError, 'unresolved_workspace_actor'):
            audit.event(value)

    def test_arbitrary_secret_payload_and_unknown_event_version_are_rejected(self):
        for field, payload in (('token', 'secret'), ('schema', 'agentos.governance.audit_event.v2'),
                               ('action', 'unregistered.action'), ('sequence', True)):
            value = event()
            value[field] = payload
            with self.subTest(field=field), self.assertRaises(ValueError):
                audit.event(value)

    def test_checkpoint_binds_log_and_does_not_assert_signature_verification(self):
        value = dict(schema='agentos.governance.checkpoint.v1', installation_id=OTHER,
                     workspace_id=WORKSPACE, epoch=1, tree_size=2, root=DIGEST,
                     journal_head=DIGEST, previous_checkpoint=None, key_id='key/1', recorded_at=1000)
        validated = audit.checkpoint(value)
        self.assertNotIn('verified', validated)
        value['workspace_id'] = OTHER
        self.assertNotEqual(c.fingerprint(validated), c.fingerprint(audit.checkpoint(value)))

    def test_approval_has_exact_resource_requester_policy_and_lifetime(self):
        subject, resource, _ = fixture('mission.deliver')
        value = dict(schema='agentos.governance.approval.v1', id=OTHER,
                     action='mission.deliver', risk='critical',
                     action_digest=DIGEST, policy_digest=DIGEST, resource=resource,
                     requester=subject, executor_people=[], quorum=2,
                     required_capabilities=['approval.security'], created_at=1000, expires_at=1500)
        self.assertEqual(c.approval(value), value)
        for field, replacement in (('quorum', 1), ('risk', 'high'),
                                   ('required_capabilities', ['work.read']),
                                   ('expires_at', 4601)):
            changed = {**value, field: replacement}
            with self.subTest(field=field), self.assertRaises(ValueError):
                c.approval(changed)
        value['requester']['workspace_id'] = OTHER
        with self.assertRaises(ValueError):
            c.approval(value)


class MigrationTest(unittest.TestCase):
    def admission(self, value):
        return migration.admission(value, expected_commit='a' * 40, expected_contract_digest=DIGEST)

    def test_all_required_proofs_are_bound_before_multi_user_admission(self):
        value = migration_state()
        self.assertTrue(self.admission(value)['allowed'])
        for field in ('verified_gates', 'verified_surfaces'):
            for missing in value[field]:
                changed = deepcopy(value)
                changed[field].remove(missing)
                result = self.admission(changed)
                self.assertFalse(result['allowed'])
                self.assertTrue(any(missing in reason for reason in result['reasons']))

    def test_legacy_and_shadow_never_admit_new_multi_user_sessions(self):
        for mode in ('legacy', 'shadow'):
            value = migration_state()
            value['mode'] = mode
            self.assertIn('governance.not_enforced', self.admission(value)['reasons'])

    def test_foreign_commit_or_contract_proof_is_not_reused(self):
        for field, other in (('candidate_commit', 'b' * 40), ('contract_digest', 'sha256:' + '2' * 64)):
            value = migration_state()
            value[field] = other
            self.assertIn('governance.stale_migration_proof', self.admission(value)['reasons'])

    def test_enforcement_cannot_reopen_legacy_after_rollback(self):
        before = migration_state()
        for mode in ('legacy', 'shadow'):
            after = {**before, 'mode': mode}
            with self.assertRaisesRegex(ValueError, 'legacy_reopening_forbidden'):
                migration.transition(before, after, expected_commit='a' * 40, expected_contract_digest=DIGEST)

    def test_unknown_modes_and_fabricated_gates_fail_closed(self):
        for field, value in (('mode', 'bypass'), ('verified_gates', ['all']),
                             ('candidate_commit', 'HEAD'), ('contract_digest', 'trusted')):
            state = migration_state()
            state[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.admission(state)

    def test_transition_to_enforced_requires_full_proof(self):
        before = migration_state()
        before['mode'] = 'shadow'
        after = migration_state()
        after['verified_gates'].remove('privileged_approvals')
        with self.assertRaisesRegex(ValueError, 'migration_proof_incomplete'):
            migration.transition(before, after, expected_commit='a' * 40, expected_contract_digest=DIGEST)
