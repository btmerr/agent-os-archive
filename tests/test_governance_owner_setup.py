"""First-owner lifecycle and unprivileged auth requests on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID,uuid4

from tests.governance_fixture import GovernanceCase,seed_credential
from tests.governance_passkey_fixture import Authenticator
from agentos import governance_host_files as files, governance_signing as signing
from agentos.storage import governance_owner_init as owner, governance_recovery, governance_journal
from agentos.storage.governance_auth import Passkeys
from agentos.storage.governance_auth_sessions import Sessions
from agentos.storage.governance_owner_enrollment import OwnerEnrollment


class OwnerSetupCase(GovernanceCase):
    def setUp(self):
        super().setUp()
        self.tmp = TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.host = self.root/'auth'
        self.options = dict(workspace=self.scope.workspace,principal=self.scope.principal,project=self.project,
            origin='https://login.example.test',rp_id='example.test',runtime_role='aos_runtime',
            kit_path=self.root/'offline-kit.json',backup_path=self.root/'key-backup.json')

    def initialize(self):
        return owner.initialize(self.admin,self.host,**self.options)

    def request_connection(self):
        import psycopg
        conn = psycopg.connect(files.read(self.host/'request-connection.json')['dsn'],autocommit=True)
        self.addCleanup(conn.close)
        return conn


class OwnerSetupTest(OwnerSetupCase):
    def test_initialization_is_resumable_and_separates_offline_material(self):
        first = self.initialize()
        self.assertEqual(self.initialize(),first)
        kit = files.read(self.options['kit_path'])
        key = files.read(self.host/'signing-key.json')
        self.assertNotIn(key['private_key'],self.options['kit_path'].read_text())
        for path in self.host.glob('*.json'):
            self.assertNotIn(kit['recovery']['secret'],path.read_text())
        self.assertEqual(signing.verify_checkpoint(kit['audit']['checkpoint'],trusted_public_key=key['public_key'])['installation_id'],kit['installation'])
        self.assertEqual(self.options['kit_path'].stat().st_mode&0o777,0o600)
        self.assertFalse(first['product_access_enabled'])
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_request_role_can_enroll_but_cannot_grant_itself_owner_authority(self):
        import psycopg
        result = self.initialize();conn=self.request_connection()
        for command in ("SELECT * FROM agentos.memberships", "UPDATE agentos.governance_control SET recovery_required=false",
                        "UPDATE agentos.auth_settings SET origin='https://evil.test'", "DELETE FROM agentos.installation_security_journal",
                        "INSERT INTO agentos.auth_accounts(id) VALUES(gen_random_uuid())"):
            with self.subTest(command=command),self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute(command)
        with self.assertRaises(ValueError):
            owner.initialize(conn,self.root/'forbidden-auth',**self.options)
        with self.assertRaises(ValueError):
            Passkeys(conn).stage_bootstrap(UUID(result['account_id']),'request')
        ticket,options = OwnerEnrollment(conn).exchange(result['enrollment_url'].split('#')[1],'request')
        authenticator = Authenticator(UUID(result['account_id']))
        completed = Passkeys(conn).finish_registration(ticket,authenticator.registration(ticket['challenge']),'request')
        self.assertEqual(Sessions(conn).resolve(completed['session'])['account_id'],UUID(result['account_id']))
        self.assertEqual(self.initialize()['status'],'already_enrolled')
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_concurrent_exchange_has_one_winner_and_durable_denials(self):
        import psycopg
        result = self.initialize();dsn=files.read(self.host/'request-connection.json')['dsn']
        def exchange(_):
            with psycopg.connect(dsn,autocommit=True) as conn:
                try:
                    OwnerEnrollment(conn).exchange(result['enrollment_url'].split('#')[1],'race')
                    return True
                except ValueError:
                    return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(exchange,range(2))),[False,True])
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_crash_after_database_prepare_resumes_same_signing_identity(self):
        original = files.write_once
        def interrupted(path,value):
            if Path(path).name=='request-connection.json':
                raise OSError('fixture crash')
            return original(path,value)
        with patch.object(files,'write_once',interrupted),self.assertRaises(OSError):
            self.initialize()
        key = files.read(self.host/'signing-key.json')
        self.assertFalse(self.admin.execute('SELECT ready FROM agentos.auth_owner_setup').fetchone()[0])
        result = self.initialize()
        self.assertEqual(result['key_id'],key['key_id'])
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_accounts').fetchone()[0],1)

    def test_audit_failure_rolls_back_schema_role_and_account_then_reuses_files(self):
        original = governance_journal.append
        def interrupted(*args,**kwargs):
            if kwargs['operation']=='owner.prepare':
                raise RuntimeError('audit unavailable')
            return original(*args,**kwargs)
        with patch.object(governance_journal,'append',interrupted),self.assertRaises(RuntimeError):
            self.initialize()
        key = files.read(self.host/'signing-key.json')
        self.assertEqual(self.admin.execute('SELECT schema_version FROM agentos.governance_control').fetchone()[0],3)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_accounts').fetchone()[0],0)
        self.assertEqual(self.initialize()['key_id'],key['key_id'])

    def test_missing_committed_signing_key_never_mints_a_new_identity(self):
        self.initialize()
        (self.host/'signing-key.json').unlink()
        with self.assertRaises(FileNotFoundError):
            self.initialize()
        self.assertFalse((self.host/'signing-key.json').exists())

    def test_fifo_and_changed_cached_link_refuse_without_hanging_or_reissuing(self):
        import json,os
        fifo = self.root/'unsafe-fifo'
        os.mkfifo(fifo,0o600)
        with self.assertRaisesRegex(ValueError,'unsafe_host_file'):
            files.read(fifo)
        result = self.initialize()
        ident = result['enrollment_url'].split('#')[1].split('.')[0]
        path = self.host/('link-'+ident+'.json')
        row = files.read(path);row['secret']='x'*43;path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError,'host_link_mismatch'):
            self.initialize()
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_enrollment_grants').fetchone()[0],1)

    def test_restore_revokes_pending_owner_links(self):
        result = self.initialize();conn=self.request_connection()
        governance_recovery.fence(self.admin)
        self.assertIsNotNone(self.admin.execute('SELECT revoked_at FROM agentos.auth_enrollment_grants').fetchone()[0])
        with self.assertRaises(ValueError):
            OwnerEnrollment(conn).exchange(result['enrollment_url'].split('#')[1],'request')

    def test_session_credential_must_belong_to_its_account(self):
        from agentos.storage.governance_identity import BootstrapIdentities
        from agentos.storage.governance_rows import capture
        result = self.initialize();conn=self.request_connection()
        ticket,_ = OwnerEnrollment(conn).exchange(result['enrollment_url'].split('#')[1],'request')
        account = UUID(result['account_id']);key=Authenticator(account)
        issued = Passkeys(conn).finish_registration(ticket,key.registration(ticket['challenge']),'request')
        self.identities_new = BootstrapIdentities(self.admin)
        other = self.identities_new.create_account('Other account')
        other_key = Authenticator(other)
        seed_credential(self,'auth_passkeys',credential_id=other_key.ident,account_id=other,public_key=other_key.public,
                        sign_count=0,backup_eligible=True,backed_up=False)
        auth = Passkeys(self.admin)
        with auth.transaction() as (cursor,control,now):
            with self.assertRaises(ValueError):
                auth.issue_session(cursor,control,now,auth.account(cursor,account),other_key.ident)
            sid = UUID(issued['session'].split('.')[0])
            prior = capture(cursor,'auth_session_evidence',session_id=sid)
            cursor.execute('UPDATE agentos.auth_session_evidence SET credential_id=%s WHERE session_id=%s',(other_key.ident,sid))
            auth.record(cursor,control,uuid4(),'session','auth.session',[prior],subject=account)
        with self.assertRaises(ValueError):
            Sessions(conn).resolve(issued['session'])

    def test_request_role_privilege_drift_refuses_admission_and_recovery_verification(self):
        from psycopg import sql
        from agentos.storage.database import StorageError
        from agentos.storage.governance_auth_store import AuthStore
        self.initialize();conn=self.request_connection()
        role = files.read(self.host/'setup.json')['request_role']
        owner_role = self.admin.execute('SELECT current_user').fetchone()[0]
        for change in (sql.SQL('ALTER ROLE {} INHERIT').format(sql.Identifier(role)),
                       sql.SQL('ALTER ROLE {} CREATEDB').format(sql.Identifier(role)),
                       sql.SQL('GRANT aos_runtime TO {}').format(sql.Identifier(role)),
                       sql.SQL('GRANT {} TO {}').format(sql.Identifier(owner_role),sql.Identifier(role)),
                       sql.SQL('GRANT SELECT ON agentos.memberships TO {}').format(sql.Identifier(role)),
                       sql.SQL('GRANT UPDATE ON agentos.auth_owner_setup TO {}').format(sql.Identifier(role))):
            with self.subTest(change=str(change)):
                self.admin.execute(change)
                try:
                    with self.assertRaises(ValueError):
                        AuthStore(conn).reserve_attempt('drift','login',uuid4())
                    with self.assertRaisesRegex(StorageError,'schema_layout_mismatch'):
                        governance_recovery.verify(self.admin)
                finally:
                    self.admin.execute(sql.SQL('ALTER ROLE {} NOINHERIT NOCREATEDB').format(sql.Identifier(role)))
                    self.admin.execute(sql.SQL('REVOKE aos_runtime,{} FROM {}').format(sql.Identifier(owner_role),sql.Identifier(role)))
                    self.admin.execute(sql.SQL('REVOKE SELECT ON agentos.memberships FROM {}').format(sql.Identifier(role)))
                    self.admin.execute(sql.SQL('REVOKE UPDATE ON agentos.auth_owner_setup FROM {}').format(sql.Identifier(role)))
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])
