"""Real passkey ceremonies and session races on private disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Barrier
import json
from unittest.mock import patch
from uuid import UUID, uuid4

from tests.governance_fixture import GovernanceCase
from tests.governance_passkey_fixture import Authenticator
from agentos import governance_webauthn as edge
from agentos.storage import governance_schema, governance_auth_schema, governance_recovery, governance_journal
from agentos.storage.governance_identity import BootstrapIdentities
from agentos.storage.governance_auth import Passkeys
from agentos.storage.governance_auth_sessions import Sessions
from agentos.storage.governance_auth_recovery import RecoveryCodes
from agentos.storage.governance_rows import capture


class AuthenticationTest(GovernanceCase):
    def setUp(self):
        super().setUp()
        governance_schema.install(self.admin,runtime_role='aos_runtime')
        self.identities_new = BootstrapIdentities(self.admin)
        self.account = self.identities_new.create_account('Owner fixture')
        self.identities_new.link_human(self.account,self.scope.workspace,self.scope.principal)
        self.old_history = self.admin.execute('SELECT position,body,hash FROM agentos.installation_security_journal ORDER BY position').fetchall()
        governance_auth_schema.install(self.admin,runtime_role='aos_runtime',origin='https://login.example.test',rp_id='example.test')
        self.auth, self.sessions = Passkeys(self.admin), Sessions(self.admin)
        self.key = Authenticator(self.account)

    def enroll(self):
        ticket, _ = self.auth.stage_bootstrap(self.account,'host fixture')
        result = self.auth.finish_registration(ticket,self.key.registration(ticket['challenge']),'browser fixture')
        self.assertEqual(len(result['recovery_codes']),10)
        return result

    def login(self, *, count=0):
        ticket, _ = self.auth.begin_login('browser fixture')
        return self.auth.finish_login(ticket,self.key.assertion(ticket['challenge'],count=count),'browser fixture')

    def change_session(self, value, sql):
        ident = UUID(value.split('.')[0])
        with self.auth.transaction() as (cursor,control,now):
            before = capture(cursor,'auth_sessions',id=ident)
            cursor.execute(sql,(ident,))
            self.auth.record(cursor,control,uuid4(),'session','auth.session',[before],subject=self.account)

    def test_upgrade_preserves_old_history_and_refuses_origin_change(self):
        self.assertEqual(self.admin.execute('SELECT position,body,hash FROM agentos.installation_security_journal WHERE position<=%s ORDER BY position',
                                           (self.old_history[-1][0],)).fetchall(), self.old_history)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])
        governance_auth_schema.install(self.admin,runtime_role='aos_runtime',origin='https://login.example.test',rp_id='example.test')
        with self.assertRaisesRegex(ValueError,'relying_party_migration_required'):
            governance_auth_schema.install(self.admin,runtime_role='aos_runtime',origin='https://other.example.test',rp_id='example.test')

    def test_bootstrap_login_rotates_session_and_keeps_secrets_out_of_history(self):
        enrolled = self.enroll()
        signed_in = self.login()
        self.assertNotEqual(enrolled['session'],signed_in)
        result = self.sessions.resolve(signed_in)
        self.assertEqual(result['account_id'],self.account)
        self.assertIsNotNone(result['authenticated_at'])
        bodies = b''.join(bytes(row[0]) for row in self.admin.execute('SELECT body FROM agentos.installation_security_journal'))
        for value in (signed_in,enrolled['session'],*enrolled['recovery_codes']):
            self.assertNotIn(value.split('.')[1].encode(),bodies)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])
        with self.assertRaises(edge.AuthenticationError):
            self.auth.stage_bootstrap(self.account,'host fixture')

    def test_wrong_browser_cannot_consume_ticket_but_bad_bound_assertion_does(self):
        self.enroll()
        ticket, _ = self.auth.begin_login('browser fixture')
        response = self.key.assertion(ticket['challenge'])
        with self.assertRaises(edge.AuthenticationError):
            self.auth.finish_login({**ticket,'browser_token':'x'*43},response,'browser fixture')
        self.assertIsNone(self.admin.execute('SELECT consumed_at FROM agentos.auth_challenges WHERE id=%s',(ticket['id'],)).fetchone()[0])
        response['response']['signature'] = 'ZmFrZQ'
        with self.assertRaises(edge.AuthenticationError):
            self.auth.finish_login(ticket,response,'browser fixture')
        self.assertIsNotNone(self.admin.execute('SELECT consumed_at FROM agentos.auth_challenges WHERE id=%s',(ticket['id'],)).fetchone()[0])
        with self.assertRaises(edge.AuthenticationError):
            self.auth.finish_login(ticket,self.key.assertion(ticket['challenge']),'browser fixture')
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_simultaneous_completions_issue_one_session(self):
        import psycopg
        self.enroll()
        ticket, _ = self.auth.begin_login('race fixture')
        response, barrier = self.key.assertion(ticket['challenge']), Barrier(2)
        original = edge.authenticate
        def verify(*args,**kwargs):
            result = original(*args,**kwargs)
            barrier.wait(timeout=10)
            return result
        def finish(_):
            with psycopg.connect(self.dsn,autocommit=True) as conn:
                try:
                    return bool(Passkeys(conn).finish_login(ticket,response,'race fixture'))
                except edge.AuthenticationError:
                    return False
        with patch.object(edge,'authenticate',verify),ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(finish,range(2))),[False,True])
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions').fetchone()[0],2)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_suspension_during_crypto_blocks_completion(self):
        self.enroll()
        ticket, _ = self.auth.begin_login('browser fixture')
        original = edge.authenticate
        def suspend(*args,**kwargs):
            result = original(*args,**kwargs)
            self.identities_new.suspend_account(self.account)
            return result
        with patch.object(edge,'authenticate',suspend),self.assertRaises(edge.AuthenticationError):
            self.auth.finish_login(ticket,self.key.assertion(ticket['challenge']),'browser fixture')
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions WHERE revoked_at IS NULL').fetchone()[0],0)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_nonincreasing_counter_is_durable_risk_not_a_login(self):
        self.enroll()
        self.login(count=2)
        with self.assertRaisesRegex(edge.AuthenticationError,'counter_risk'):
            self.login(count=1)
        row = self.admin.execute('SELECT body FROM agentos.installation_security_journal ORDER BY position DESC LIMIT 1').fetchone()
        self.assertEqual(json.loads(bytes(row[0]))['authentication']['reason'],'counter_risk')
        self.assertEqual(self.admin.execute('SELECT sign_count FROM agentos.auth_passkeys').fetchone()[0],2)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions').fetchone()[0],2)

    def test_session_expiry_and_logout_do_not_refresh_fresh_authentication(self):
        session = self.enroll()['session']
        before = self.sessions.resolve(session)
        self.assertEqual(self.sessions.resolve(session)['authenticated_at'],before['authenticated_at'])
        self.change_session(session,"UPDATE agentos.auth_sessions SET created_at=created_at-interval '2 hours',last_seen_at=last_seen_at-interval '2 hours',expires_at=expires_at-interval '2 hours' WHERE id=%s")
        previous = self.admin.execute('SELECT last_seen_at FROM agentos.auth_sessions').fetchone()[0]
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(session)
        self.assertEqual(self.admin.execute('SELECT last_seen_at FROM agentos.auth_sessions').fetchone()[0],previous)
        current = self.login()
        self.sessions.logout(current)
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(current)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_recovery_code_reuse_and_old_credentials_fail_after_replacement(self):
        issued = self.enroll()
        recovery = RecoveryCodes(self.admin).consume(issued['recovery_codes'][0],'recovery fixture')
        with self.assertRaises(edge.AuthenticationError):
            RecoveryCodes(self.admin).consume(issued['recovery_codes'][0],'recovery fixture')
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(recovery)
        ticket, _ = self.auth.begin_add(recovery,'recovery fixture',recovery=True)
        replacement = Authenticator(self.account)
        result = self.auth.finish_registration(ticket,replacement.registration(ticket['challenge']),'recovery fixture',session_token=recovery)
        self.assertEqual(len(result['recovery_codes']),10)
        self.assertEqual(self.sessions.resolve(result['session'])['account_id'],self.account)
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(issued['session'])
        with self.assertRaises(edge.AuthenticationError):
            self.login()
        with self.assertRaises(edge.AuthenticationError):
            RecoveryCodes(self.admin).consume(issued['recovery_codes'][1],'recovery fixture')
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_added_key_rotates_sessions_and_revocation_invalidates_sessions(self):
        issued = self.enroll()
        ticket, _ = self.auth.begin_add(issued['session'],'browser fixture')
        added = Authenticator(self.account)
        result = self.auth.finish_registration(ticket,added.registration(ticket['challenge']),'browser fixture',session_token=issued['session'])
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(issued['session'])
        self.sessions.revoke_passkey(result['session'],self.key.ident)
        with self.assertRaises(edge.AuthenticationError):
            self.sessions.resolve(result['session'])
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_enrollment_freshness_is_rechecked_after_cryptography(self):
        issued = self.enroll()
        ident = UUID(issued['session'].split('.')[0])
        with self.auth.transaction() as (cursor,control,now):
            changes = [capture(cursor,'auth_sessions',id=ident),capture(cursor,'auth_session_evidence',session_id=ident)]
            cursor.execute("UPDATE agentos.auth_sessions SET created_at=created_at-interval '14 minutes',expires_at=expires_at-interval '14 minutes' WHERE id=%s",(ident,))
            cursor.execute("UPDATE agentos.auth_session_evidence SET authenticated_at=authenticated_at-interval '14 minutes' WHERE session_id=%s",(ident,))
            self.auth.record(cursor,control,uuid4(),'session','auth.session',changes,subject=self.account)
        ticket, _ = self.auth.begin_add(issued['session'],'browser fixture')
        key = Authenticator(self.account)
        original, calls = self.auth.transaction, []
        @contextmanager
        def advance():
            with original() as (cursor,control,now):
                calls.append(1)
                yield cursor,control,now+timedelta(minutes=2) if len(calls)>=3 else now
        with patch.object(self.auth,'transaction',advance),self.assertRaises(edge.AuthenticationError):
            self.auth.finish_registration(ticket,key.registration(ticket['challenge']),'browser fixture',session_token=issued['session'])
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_passkeys').fetchone()[0],1)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions').fetchone()[0],1)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_audit_failure_rolls_back_issuance_and_rate_reservation_survives(self):
        self.enroll()
        ticket, _ = self.auth.begin_login('browser fixture')
        original = governance_journal.append
        def append(*args,**kwargs):
            if kwargs['operation']=='auth.login':
                raise RuntimeError('audit unavailable')
            return original(*args,**kwargs)
        with patch.object(governance_journal,'append',append),self.assertRaisesRegex(RuntimeError,'audit unavailable'):
            self.auth.finish_login(ticket,self.key.assertion(ticket['challenge']),'browser fixture')
        self.assertIsNone(self.admin.execute('SELECT consumed_at FROM agentos.auth_challenges WHERE id=%s',(ticket['id'],)).fetchone()[0])
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions').fetchone()[0],1)
        self.assertGreater(self.admin.execute('SELECT sum(attempts) FROM agentos.auth_rate_buckets').fetchone()[0],0)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_rate_limits_commit_and_restore_blocks_every_auth_path(self):
        for _ in range(10):
            self.auth.begin_login('rate fixture')
        with self.assertRaisesRegex(edge.AuthenticationError,'rate_limited'):
            self.auth.begin_login('rate fixture')
        self.assertLessEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_rate_buckets').fetchone()[0],1025)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])
        governance_recovery.fence(self.admin)
        with self.assertRaises(edge.AuthenticationError):
            self.auth.begin_login('other fixture')

    def test_recovery_code_concurrency_issues_one_restricted_session(self):
        import psycopg
        from agentos.storage import governance_auth_recovery as recovery
        issued = self.enroll()
        barrier, original = Barrier(2),recovery.recovery_verifier
        def verifier(*args):
            result = original(*args)
            barrier.wait(timeout=10)
            return result
        def redeem(_):
            with psycopg.connect(self.dsn,autocommit=True) as conn:
                try:
                    return bool(RecoveryCodes(conn).consume(issued['recovery_codes'][0],'race recovery'))
                except edge.AuthenticationError:
                    return False
        with patch.object(recovery,'recovery_verifier',verifier),ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(redeem,range(2))),[False,True])
        self.assertEqual(self.admin.execute("SELECT count(*) FROM agentos.auth_sessions WHERE client='recovery'").fetchone()[0],1)
        self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_bootstrap_and_add_denials_are_committed(self):
        issued = self.enroll()
        for attempt in (lambda:self.auth.stage_bootstrap(self.account,'host fixture'),
                        lambda:self.auth.begin_add('invalid session','browser fixture')):
            with self.assertRaises(edge.AuthenticationError):
                attempt()
            body = json.loads(bytes(self.admin.execute('SELECT body FROM agentos.installation_security_journal ORDER BY position DESC LIMIT 1').fetchone()[0]))
            self.assertEqual(body['operation'],'auth.denied')
            self.assertEqual(body['authentication']['outcome'],'denied')

    def test_challenge_expiry_and_wrong_session_refuse_without_new_credentials(self):
        issued = self.enroll()
        ticket, _ = self.auth.begin_add(issued['session'],'browser fixture')
        key = Authenticator(self.account)
        with self.assertRaises(edge.AuthenticationError):
            self.auth.finish_registration(ticket,key.registration(ticket['challenge']),'browser fixture',session_token=self.login())
        original = self.auth.transaction
        @contextmanager
        def expired():
            with original() as (cursor,control,now):
                yield cursor,control,now+timedelta(minutes=5)
        with patch.object(self.auth,'transaction',expired),self.assertRaises(edge.AuthenticationError):
            self.auth.finish_registration(ticket,key.registration(ticket['challenge']),'browser fixture',session_token=issued['session'])
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_passkeys').fetchone()[0],1)

    def test_real_auth_snapshot_restores_fenced_and_preserves_replay(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tests.native_case import postgres_binaries
        from agentos.storage.native_backup import database_command
        from agentos.storage.native_restore import _restore
        self.enroll()
        self.login()
        expected = governance_recovery.verify(self.admin)['head']
        binaries = postgres_binaries()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'blobs').mkdir()
            database_command(binaries/'pg_dump',self.dsn,['--format=custom','--file',root/'database.dump'])
            database_command(binaries/'pg_dumpall',self.dsn,['--roles-only','--file',root/'roles.sql'])
            result = _restore(root,binaries,dict(workspace=self.scope.workspace,principal=self.scope.principal,project=self.project),
                              dict(runtime_role='aos_runtime',host_files_coordinated_with_database=False),expected_governance_head=expected)
        self.assertTrue(result['ok'])
        self.assertTrue(result['runtime_restore_barrier_verified'])
        self.assertTrue(result['identity_governance']['credential_fencing'])
        self.assertFalse(result['identity_governance']['activation_ready'])


class AuthUpgradeTest(GovernanceCase):
    def setUp(self):
        super().setUp()
        governance_schema.install(self.admin,runtime_role='aos_runtime')

    def upgrade(self):
        governance_auth_schema.install(self.admin,runtime_role='aos_runtime',origin='https://login.example.test',rp_id='example.test')

    def test_upgrade_audit_failure_rolls_back_schema_and_control(self):
        before = governance_recovery.verify(self.admin)
        with patch.object(governance_journal,'append',side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError):
                self.upgrade()
        self.assertEqual(governance_recovery.verify(self.admin),before)
        self.assertIsNone(self.admin.execute("SELECT to_regclass('agentos.auth_settings')").fetchone()[0])

    def test_concurrent_restore_fence_blocks_upgrade(self):
        import psycopg
        original, intercepted = governance_recovery.control_state, []
        def interleave(conn):
            state = original(conn)
            if conn is self.admin and not intercepted:
                intercepted.append(True)
                with psycopg.connect(self.dsn,autocommit=True) as writer:
                    governance_recovery.fence(writer)
            return state
        with patch.object(governance_recovery,'control_state',interleave),self.assertRaisesRegex(ValueError,'auth_upgrade_refused'):
            self.upgrade()
        self.assertTrue(governance_recovery.verify(self.admin)['recovery_required'])
        self.assertIsNone(self.admin.execute("SELECT to_regclass('agentos.auth_settings')").fetchone()[0])
