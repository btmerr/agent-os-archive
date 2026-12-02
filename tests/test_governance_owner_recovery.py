"""Offline owner recovery never removes the installation's recovery barrier."""

from pathlib import Path
from unittest.mock import patch
from uuid import UUID
from tests.test_governance_owner_setup import OwnerSetupCase
from tests.governance_passkey_fixture import Authenticator
from agentos import governance_host_files as files
from agentos.storage import governance_owner_recovery as recovery, governance_journal, governance_recovery
from agentos.storage.governance_owner_enrollment import OwnerEnrollment,OwnerRecoveryEnrollment
from agentos.storage.governance_auth import Passkeys
from agentos.storage.governance_auth_sessions import Sessions


class OwnerRecoveryTest(OwnerSetupCase):
    def enroll_owner(self):
        initialized = self.initialize();conn=self.request_connection()
        ticket,_ = OwnerEnrollment(conn).exchange(initialized['enrollment_url'].split('#')[1],'request')
        key = Authenticator(UUID(initialized['account_id']))
        result = Passkeys(conn).finish_registration(ticket,key.registration(ticket['challenge']),'request')
        return initialized,conn,key,result

    def recover(self, **kwargs):
        return recovery.recover(self.admin,self.host,kit_path=self.options['kit_path'],
            new_kit_path=self.root/'replacement-kit.json',backup_path=self.root/'replacement-key-backup.json',**kwargs)

    def test_offline_rotation_retires_old_kit_and_enrolls_without_reopening(self):
        initial,conn,key,session = self.enroll_owner()
        rotated = self.recover()
        self.assertEqual(rotated['key_id'],initial['key_id'])
        with self.assertRaisesRegex(ValueError,'offline_proof_invalid'):
            self.recover()
        with self.assertRaises(ValueError):
            Sessions(conn).resolve(session['session'])
        ticket,_ = OwnerRecoveryEnrollment(conn).exchange(rotated['enrollment_url'].split('#')[1],'recover')
        newkey=Authenticator(UUID(initial['account_id']))
        finished = OwnerRecoveryEnrollment(conn).finish(ticket,newkey.registration(ticket['challenge']),'recover')
        self.assertIsNone(finished['session'])
        self.assertTrue(finished['recovery_required'])
        self.assertEqual(len(finished['recovery_codes']),10)
        self.assertTrue(governance_recovery.verify(self.admin)['recovery_required'])
        with self.assertRaises(ValueError):
            Passkeys(conn).begin_login('request')

    def test_interrupted_recovery_reuses_prepared_kit_and_signer(self):
        initial,conn,key,session = self.enroll_owner()
        original=governance_journal.append
        def fail(*args,**kwargs):
            if kwargs['operation']=='owner.recover':
                raise RuntimeError('audit failed')
            return original(*args,**kwargs)
        with patch.object(governance_journal,'append',fail),self.assertRaises(RuntimeError):
            self.recover()
        prepared=files.read(self.root/'replacement-kit.json')
        self.assertFalse(governance_recovery.verify(self.admin)['recovery_required'])
        self.assertEqual(Sessions(conn).resolve(session['session'])['account_id'],UUID(initial['account_id']))
        resumed=self.recover()
        self.assertEqual(files.read(self.root/'replacement-kit.json'),prepared)
        self.assertEqual(resumed['key_id'],initial['key_id'])

    def test_explicit_signing_backup_restores_same_identity_and_bad_kit_refuses(self):
        initial,conn,key,session=self.enroll_owner()
        (self.host/'signing-key.json').unlink()
        with self.assertRaises(FileNotFoundError):
            self.recover()
        result=self.recover(restore_signing_key=self.options['backup_path'])
        self.assertEqual(result['key_id'],initial['key_id'])

    def test_postcommit_response_loss_resumes_with_current_kit_without_rotating(self):
        initial,conn,key,session=self.enroll_owner()
        original=recovery._commit
        def lost(*args,**kwargs):
            original(*args,**kwargs)
            raise OSError('response lost after commit')
        with patch.object(recovery,'_commit',lost),self.assertRaises(OSError):
            self.recover()
        before=self.admin.execute('SELECT generation,key_id FROM agentos.auth_owner_setup').fetchone()
        resumed=recovery.recover(self.admin,self.host,kit_path=self.root/'replacement-kit.json',resume=True)
        self.assertTrue(resumed['enrollment_url'])
        self.assertEqual(self.admin.execute('SELECT generation,key_id FROM agentos.auth_owner_setup').fetchone(),before)
        with self.assertRaisesRegex(ValueError,'offline_proof_invalid'):
            recovery.recover(self.admin,self.host,kit_path=self.options['kit_path'],resume=True)

    def test_identity_pause_does_not_claim_worker_quiescence_or_rewrite_effects(self):
        from tools.postgres_effect_restore_proof import create_effect
        initial,conn,key,session=self.enroll_owner()
        create_effect(self.workflow,self.scope,self.project,'pending-work')
        before=self.admin.execute('SELECT id,state,version,claim_token FROM agentos.effects').fetchall()
        result=self.recover()
        self.assertEqual(self.admin.execute('SELECT id,state,version,claim_token FROM agentos.effects').fetchall(),before)
        self.assertFalse(result['fencing']['worker_quiescence_verified'])
        self.assertFalse(result['fencing']['core_fencing_complete'])
