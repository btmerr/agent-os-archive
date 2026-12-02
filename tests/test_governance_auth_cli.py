"""Real auth command-line entry against disposable native configuration."""

import json,os,subprocess,sys
from uuid import UUID
from tests.test_governance_owner_setup import OwnerSetupCase
from tests.governance_passkey_fixture import Authenticator
from agentos import governance_host_files as files
from agentos.storage.identity import IdentityAdmin
from agentos.storage.governance_auth import Passkeys
from agentos.storage.governance_auth_sessions import Sessions
from agentos.storage.governance_owner_enrollment import OwnerEnrollment,OwnerRecoveryEnrollment


class AuthCLITest(OwnerSetupCase):
    def configure_cli(self):
        state=self.root/'state';state.mkdir()
        self.host=state/'auth'
        admin=state/'admin.dsn';admin.write_text(self.dsn);admin.chmod(0o600)
        runtime=state/'runtime.dsn';runtime.write_text(self.runtime_dsn);runtime.chmod(0o600)
        config=dict(version=1,workspace=str(self.scope.workspace),principal=str(self.scope.principal),project=str(self.project),
                    host=str(IdentityAdmin(self.admin).host(self.scope.workspace,'CLI fixture')),dsn_file=str(runtime),blobs_dir=str(state/'blobs'))
        marker=state/'postgres.json';marker.write_text(json.dumps(config));marker.chmod(0o600)
        self.cli_env={**os.environ,'AGENTOS_STATE_ROOT':str(state),'AGENTOS_POSTGRES_CONFIG':str(marker),'PYTHONDONTWRITEBYTECODE':'1'}
        self.admin_file=admin
        return ['--origin',self.options['origin'],'--rp-id',self.options['rp_id'],'--owner-principal',str(self.scope.principal),
                '--kit-output',str(self.options['kit_path']),'--key-backup',str(self.options['backup_path'])]

    def run_auth(self, action, *options, expected_exit=0):
        command=[sys.executable,'-B','-P','-m','agentos','auth',action,'--admin-dsn-file',str(self.admin_file),*options]
        completed=subprocess.run(command,env=self.cli_env,capture_output=True,text=True,timeout=30)
        self.assertEqual(completed.returncode,expected_exit,completed.stdout+completed.stderr)
        self.assertNotIn(self.dsn,completed.stdout)
        return json.loads(completed.stdout)

    def test_real_init_command_and_idempotent_retry_keep_identity(self):
        options=self.configure_cli()
        first=self.run_auth('init',*options)
        second=self.run_auth('init',*options)
        self.assertEqual(first,second)
        self.assertFalse(first['product_access_enabled'])

    def test_real_recover_and_current_kit_resume_keep_access_closed(self):
        initialized=self.run_auth('init',*self.configure_cli())
        conn=self.request_connection()
        ticket,_=OwnerEnrollment(conn).exchange(initialized['enrollment_url'].split('#')[1],'CLI enrollment')
        key=Authenticator(UUID(initialized['account_id']))
        issued=Passkeys(conn).finish_registration(ticket,key.registration(ticket['challenge']),'CLI enrollment')
        replacement=self.root/'cli-replacement-kit.json'
        recovered=self.run_auth('recover','--kit',str(self.options['kit_path']),
            '--new-kit',str(replacement),'--key-backup',str(self.root/'cli-replacement-key.json'))
        self.assertEqual(recovered['key_id'],initialized['key_id'])
        self.assertTrue(recovered['recovery_required'])
        self.assertFalse(recovered['product_access_enabled'])
        self.assertFalse(recovered['fencing']['worker_quiescence_verified'])
        with self.assertRaises(ValueError):
            Sessions(conn).resolve(issued['session'])
        before=self.admin.execute('SELECT generation,key_id,kit_digest FROM agentos.auth_owner_setup').fetchone()
        resumed=self.run_auth('recover','--kit',str(replacement),'--resume')
        self.assertEqual(resumed['enrollment_url'],recovered['enrollment_url'])
        self.assertEqual(self.admin.execute('SELECT generation,key_id,kit_digest FROM agentos.auth_owner_setup').fetchone(),before)
        rejected=self.run_auth('recover','--kit',str(self.options['kit_path']),'--resume',expected_exit=1)
        self.assertEqual(rejected['error'],'governance.offline_proof_invalid')
        self.assertFalse(rejected['product_access_enabled'])
        self.assertNotIn(files.read(replacement)['recovery']['secret'],json.dumps((recovered,resumed,rejected)))
        ticket,_=OwnerRecoveryEnrollment(conn).exchange(resumed['enrollment_url'].split('#')[1],'CLI recovery')
        replacement_key=Authenticator(UUID(initialized['account_id']))
        finished=OwnerRecoveryEnrollment(conn).finish(ticket,replacement_key.registration(ticket['challenge']),'CLI recovery')
        self.assertIsNone(finished['session'])
        completed=self.run_auth('recover','--kit',str(replacement),'--resume')
        self.assertEqual(completed['status'],'owner_recovery_enrolled')
        self.assertIsNone(completed['enrollment_url'])
        self.assertTrue(completed['recovery_required'])
        self.assertFalse(completed['product_access_enabled'])
