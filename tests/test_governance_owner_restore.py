"""Owner v4 catalog and request-role identity survive an inert native restore."""

from contextlib import contextmanager
from tempfile import TemporaryDirectory
from pathlib import Path
import shutil
from unittest.mock import patch
from uuid import UUID

from tests.test_governance_owner_setup import OwnerSetupCase
from tests.governance_passkey_fixture import Authenticator
from tests.native_case import postgres_binaries
from agentos import governance_host_files as files
from agentos.storage import governance_recovery, governance_owner_recovery, native_restore
from agentos.storage.disposable_cluster import disposable_postgres
from agentos.storage.native_backup import database_command
from agentos.storage.governance_auth import Passkeys
from agentos.storage.governance_auth_sessions import Sessions
from agentos.storage.governance_owner_enrollment import OwnerEnrollment, OwnerRecoveryEnrollment


class OwnerRestoreTest(OwnerSetupCase):
    def recover_restored_owner(self, restored_dsn, owner, profile):
        import psycopg
        from psycopg.conninfo import make_conninfo

        with TemporaryDirectory() as directory:
            private=Path(directory)
            host=private/'auth'
            shutil.copytree(self.host,host)
            signer=files.read(host/'signing-key.json')
            current_kit=private/'replacement-kit.json'
            # Connections target the disposable restore explicitly. The copied
            # request DSN still names the source fixture and is never opened.
            with psycopg.connect(restored_dsn,autocommit=True) as admin:
                recovered=governance_owner_recovery.recover(admin,host,kit_path=self.options['kit_path'],
                    new_kit_path=current_kit,backup_path=private/'signing-backup.json')
                self.assertEqual(recovered['key_id'],owner[2])
                self.assertFalse(recovered['product_access_enabled'])
                self.assertTrue(recovered['recovery_required'])
                generation=admin.execute('SELECT generation FROM agentos.auth_owner_setup').fetchone()[0]
                self.assertNotEqual(generation,owner[1])
                resumed=governance_owner_recovery.recover(admin,host,kit_path=current_kit,resume=True)
                self.assertEqual(resumed['enrollment_url'],recovered['enrollment_url'])
                self.assertEqual(admin.execute('SELECT generation FROM agentos.auth_owner_setup').fetchone()[0],generation)
                with self.assertRaisesRegex(ValueError,'offline_proof_invalid'):
                    governance_owner_recovery.recover(admin,host,kit_path=self.options['kit_path'],resume=True)
                with psycopg.connect(make_conninfo(restored_dsn,user=owner[3],password=profile['password']),autocommit=True) as auth:
                    ticket,_=OwnerRecoveryEnrollment(auth).exchange(resumed['enrollment_url'].split('#')[1],'restored recovery')
                    key=Authenticator(owner[0])
                    finished=OwnerRecoveryEnrollment(auth).finish(ticket,key.registration(ticket['challenge']),'restored recovery')
                    self.assertIsNone(finished['session'])
                    self.assertEqual(len(finished['recovery_codes']),10)
                    self.assertTrue(finished['recovery_required'])
                    with self.assertRaises(ValueError):
                        Passkeys(auth).begin_login('ordinary access stays closed')
                completed=governance_owner_recovery.recover(admin,host,kit_path=current_kit,resume=True)
                self.assertEqual(completed['status'],'owner_recovery_enrolled')
                self.assertIsNone(completed['enrollment_url'])
                self.assertFalse(completed['product_access_enabled'])
                verified=governance_recovery.verify(admin)
                self.assertTrue(verified['consistent'])
                self.assertTrue(verified['recovery_required'])
                self.assertFalse(verified['activation_ready'])
                self.assertEqual(admin.execute('SELECT status FROM agentos.auth_accounts WHERE id=%s',(owner[0],)).fetchone()[0],'enrollment')
                self.assertEqual(admin.execute('SELECT count(*) FROM agentos.auth_sessions WHERE revoked_at IS NULL').fetchone()[0],0)
                self.assertEqual(files.read(host/'signing-key.json'),signer)
                self.assertEqual(files.read(self.host/'signing-key.json'),signer)

    def test_v4_dump_restore_preserves_catalog_and_role_identity_without_activation(self):
        import psycopg
        from psycopg.conninfo import make_conninfo

        initialized=self.initialize()
        request=self.request_connection()
        ticket,_=OwnerEnrollment(request).exchange(initialized['enrollment_url'].split('#')[1],'restore fixture')
        key=Authenticator(UUID(initialized['account_id']))
        issued=Passkeys(request).finish_registration(ticket,key.registration(ticket['challenge']),'restore fixture')
        expected_head=governance_recovery.verify(self.admin)['head']
        catalog=self.admin.execute('SELECT schema_version,schema_digest,catalog_digest FROM agentos.governance_control').fetchone()
        self.assertEqual(catalog[0],4)
        owner=self.admin.execute('SELECT account_id,generation,key_id,request_role FROM agentos.auth_owner_setup').fetchone()
        profile=files.read(self.host/'setup.json')
        self.assertEqual(owner[3],profile['request_role'])
        role_query=('SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls '
                    'FROM pg_roles WHERE rolname=%s')
        role=self.admin.execute(role_query,(owner[3],)).fetchone()
        self.assertEqual(role,(owner[3],True,False,False,False,False,False,False))
        inspected=[]

        @contextmanager
        def inspect_restored(*args,**kwargs):
            with disposable_postgres(*args,**kwargs) as restored_dsn:
                yield restored_dsn
                with psycopg.connect(restored_dsn,autocommit=True) as restored:
                    self.assertEqual(restored.execute('SELECT schema_version,schema_digest,catalog_digest FROM agentos.governance_control').fetchone(),catalog)
                    self.assertEqual(restored.execute('SELECT account_id,generation,key_id,request_role FROM agentos.auth_owner_setup').fetchone(),owner)
                    self.assertEqual(restored.execute(role_query,(owner[3],)).fetchone(),role)
                    verified=governance_recovery.verify(restored)
                    self.assertTrue(verified['consistent'])
                    self.assertTrue(verified['recovery_required'])
                    self.assertFalse(verified['activation_ready'])
                    for table in ('auth_passkeys','auth_sessions','auth_recovery_codes','auth_enrollment_grants'):
                        with self.subTest(table=table):
                            self.assertEqual(restored.execute('SELECT count(*) FROM agentos.'+table+' WHERE revoked_at IS NULL').fetchone()[0],0)
                    self.assertEqual(restored.execute('SELECT status FROM agentos.auth_accounts WHERE id=%s',(owner[0],)).fetchone()[0],'suspended')
                with psycopg.connect(make_conninfo(restored_dsn,user=owner[3],password=profile['password']),autocommit=True) as auth:
                    self.assertEqual(auth.execute('SELECT current_user').fetchone()[0],owner[3])
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        auth.execute('SELECT * FROM agentos.memberships')
                    with self.assertRaises(ValueError):
                        Sessions(auth).resolve(issued['session'])
                    with self.assertRaises(ValueError):
                        OwnerEnrollment(auth).exchange(initialized['enrollment_url'].split('#')[1],'restored link')
                self.recover_restored_owner(restored_dsn,owner,profile)
                inspected.append(True)

        binaries=postgres_binaries()
        with TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'blobs').mkdir(mode=0o700)  # a backup's blob store is private, as BlobStore requires
            database_command(binaries/'pg_dump',self.dsn,['--format=custom','--file',root/'database.dump'])
            database_command(binaries/'pg_dumpall',self.dsn,['--roles-only','--file',root/'roles.sql'])
            config=dict(workspace=self.scope.workspace,principal=self.scope.principal,project=self.project)
            manifest=dict(runtime_role='aos_runtime',host_files_coordinated_with_database=False)
            with patch.object(native_restore,'disposable_postgres',inspect_restored):
                result=native_restore._restore(root,binaries,config,manifest,expected_governance_head=expected_head)
        self.assertEqual(inspected,[True])
        self.assertTrue(result['ok'])
        self.assertTrue(result['runtime_restore_barrier_verified'])
        self.assertTrue(result['identity_governance']['credential_fencing'])
        self.assertFalse(result['identity_governance']['activation_ready'])
        self.assertFalse(result['identity_governance']['external_effects_reconciled'])
        self.assertFalse(governance_recovery.verify(self.admin)['recovery_required'])
        self.assertEqual(Sessions(request).resolve(issued['session'])['account_id'],owner[0])
