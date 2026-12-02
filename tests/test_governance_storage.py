"""Opt-in identity expansion on private, disposable PostgreSQL 18 fixtures."""

import json
from unittest.mock import patch
from uuid import uuid4

from tests.native_case import NativeCase
from tests.governance_fixture import GovernanceCase
from agentos.storage import governance_schema as schema, governance_journal as journal
from agentos.storage.governance_identity import BootstrapIdentities


class GovernanceStorageTest(GovernanceCase):
    def setUp(self):
        super().setUp()
        schema.install(self.admin, runtime_role='aos_runtime')
        self.identities_new = BootstrapIdentities(self.admin)

    def event_count(self):
        return self.admin.execute('SELECT count(*) FROM agentos.installation_security_journal').fetchone()[0]

    def test_install_is_idempotent_and_does_not_enable_authentication(self):
        from agentos.storage import schema as core_schema
        before = self.admin.execute('SELECT * FROM agentos.governance_control').fetchall()
        schema.install(self.admin, runtime_role='aos_runtime')
        core_schema.install(self.admin, runtime_role='aos_runtime')
        self.assertEqual(self.admin.execute('SELECT * FROM agentos.governance_control').fetchall(), before)
        self.assertEqual(self.admin.execute('SELECT mode FROM agentos.governance_control').fetchone()[0], 'legacy')
        node = self.graph.put_node('Memory', {'text': 'existing owner workflow'}, {'creator': 'fixture'})
        self.assertEqual(self.graph.require(node.id).payload['text'], 'existing owner workflow')

    def test_unknown_extension_digest_and_privileged_runtime_are_refused(self):
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.governance_control SET schema_digest='unexpected'")
            with self.assertRaisesRegex(ValueError, 'schema_mismatch'):
                schema.install(self.admin, runtime_role='aos_runtime')
            self.admin.execute('UPDATE agentos.governance_control SET schema_digest=%s', (schema.DIGEST,))
        owner = self.admin.execute('SELECT current_user').fetchone()[0]
        with self.assertRaisesRegex(ValueError, 'privileged_runtime_role'):
            schema.install(self.admin, runtime_role=owner)

    def test_account_has_explicit_different_principals_across_workspaces(self):
        account = self.identities_new.create_account('Private profile value')
        self.identities_new.link_human(account, self.scope.workspace, self.scope.principal)
        other = self.identities.workspace('Other workspace')
        person = self.identities.person(other, 'Other person label')
        principal = self.identities.principal(other, person, provider='fixture', subject='other')
        self.identities_new.link_human(account, other, principal)
        rows = self.admin.execute('SELECT workspace_id,principal_id FROM agentos.account_principals '
                                  'WHERE account_id=%s ORDER BY workspace_id', (account,)).fetchall()
        self.assertEqual(set(rows), {(self.scope.workspace,self.scope.principal), (other,principal)})
        status = self.admin.execute('SELECT status FROM agentos.auth_accounts WHERE id=%s', (account,)).fetchone()[0]
        self.assertEqual(status, 'enrollment')
        bodies = self.admin.execute('SELECT body FROM agentos.installation_security_journal').fetchall()
        self.assertFalse(any(b'Private profile value' in bytes(body) for (body,) in bodies))

    def test_failed_audit_append_rolls_back_account_and_profile(self):
        before = self.admin.execute('SELECT count(*) FROM agentos.auth_accounts').fetchone()[0]
        with patch.object(journal, 'append', side_effect=ValueError('audit unavailable')):
            with self.assertRaisesRegex(ValueError, 'audit unavailable'):
                self.identities_new.create_account('Must not persist')
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_accounts').fetchone()[0], before)
        self.assertEqual(self.admin.execute("SELECT count(*) FROM agentos.auth_profiles WHERE display_name='Must not persist'").fetchone()[0], 0)

    def test_unknown_storage_audit_operations_are_rejected_before_writing(self):
        count = self.event_count()
        with self.identities_new.transaction() as (cursor, control):
            with self.assertRaisesRegex(ValueError, 'unknown_audit_operation'):
                journal.append(cursor, control, operation='unregistered', target=uuid4())
        self.assertEqual(self.event_count(), count)

    def test_failed_workspace_reference_rolls_back_both_journals_and_mutation(self):
        head = self.admin.execute('SELECT position,hash FROM agentos.installation_security_head').fetchall()
        workspace_head = self.admin.execute('SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s', (self.scope.workspace,)).fetchall()
        count = self.event_count()
        with patch.object(journal, '_append', side_effect=ValueError('workspace audit unavailable')):
            with self.assertRaisesRegex(ValueError, 'workspace audit unavailable'):
                self.identities_new.create_group(self.scope.workspace, 'Must roll back')
        self.assertEqual(self.event_count(), count)
        self.assertEqual(self.admin.execute('SELECT position,hash FROM agentos.installation_security_head').fetchall(), head)
        self.assertEqual(self.admin.execute('SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s', (self.scope.workspace,)).fetchall(), workspace_head)
        self.assertEqual(self.admin.execute("SELECT count(*) FROM agentos.governance_groups WHERE name='Must roll back'").fetchone()[0], 0)

    def test_machine_identity_does_not_invent_a_person_or_membership(self):
        principal = self.identities_new.create_machine(self.scope.workspace, kind='service', subject='fixture-service')
        self.assertEqual(self.admin.execute('SELECT kind,person_id FROM agentos.governance_principal_types '
                                           'WHERE workspace_id=%s AND principal_id=%s',
                                           (self.scope.workspace,principal)).fetchone(), ('service',None))
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.memberships WHERE principal_id=%s', (principal,)).fetchone()[0], 0)
        from agentos.storage.catalog import comparison
        with self.admin.transaction():
            self.assertTrue(comparison(self.admin, self.scope.workspace)['equal'])
        with self.assertRaisesRegex(ValueError, 'human_principal_required'):
            self.identities_new.link_human(self.identities_new.create_account('human'), self.scope.workspace, principal)

    def test_cross_workspace_role_group_and_person_binding_fail_atomically(self):
        import psycopg
        account = self.identities_new.create_account('member')
        self.identities_new.link_human(account, self.scope.workspace, self.scope.principal)
        other = self.identities.workspace('Other')
        group = self.identities_new.create_group(other, 'foreign group')
        role, version = self.identities_new.define_role(other, 'foreign role', ['work.read'])
        count = self.event_count()
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.identities_new.bind_role(self.scope.workspace, role, version, principal=self.scope.principal)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.identities_new.add_group_member(other, group, self.scope.principal)
        self.assertEqual(self.event_count(), count)

    def test_role_versions_are_immutable_and_bindings_pin_a_version(self):
        import psycopg
        account = self.identities_new.create_account('member')
        self.identities_new.link_human(account, self.scope.workspace, self.scope.principal)
        role, first = self.identities_new.define_role(self.scope.workspace, 'contributor', ['work.read'])
        binding = self.identities_new.bind_role(self.scope.workspace, role, first,
                                                principal=self.scope.principal, project=self.project)
        _, second = self.identities_new.define_role(self.scope.workspace, 'contributor', ['work.read','work.comment'], role_id=role)
        self.assertEqual(second, first + 1)
        self.assertEqual(self.admin.execute('SELECT role_version FROM agentos.governance_role_bindings WHERE id=%s', (binding,)).fetchone()[0], first)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.admin.execute("UPDATE agentos.governance_role_versions SET name='rewritten' WHERE id=%s", (role,))
        with self.assertRaisesRegex(ValueError, 'reserved_permission'):
            self.identities_new.define_role(self.scope.workspace, 'fake owner', ['audit.signing.manage'])

    def test_runtime_cannot_read_credentials_or_use_bootstrap_admin(self):
        import psycopg
        with psycopg.connect(self.runtime_dsn, autocommit=True) as runtime:
            for table in ('auth_accounts','auth_sessions','auth_passkeys','installation_security_journal'):
                with self.subTest(table=table), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    runtime.execute('SELECT * FROM agentos.' + table)
            with self.assertRaisesRegex(ValueError, 'administration_required'):
                BootstrapIdentities(runtime).create_account('intruder')

    def test_suspension_revokes_all_account_sessions_without_erasing_history(self):
        from datetime import datetime, timedelta, timezone
        account = self.identities_new.create_account('session owner')
        now = datetime.now(timezone.utc)
        from tests.governance_fixture import seed_credential
        for i in range(2):
            seed_credential(self, 'auth_sessions', id=uuid4(), account_id=account, client='web',
                            secret_hash=bytes([i])*32, authority_epoch=0, created_at=now,
                            last_seen_at=now, expires_at=now+timedelta(hours=1))
        before = self.event_count()
        self.identities_new.suspend_account(account)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions WHERE account_id=%s AND revoked_at IS NOT NULL', (account,)).fetchone()[0], 2)
        self.assertEqual(self.admin.execute('SELECT status,authority_epoch FROM agentos.auth_accounts WHERE id=%s', (account,)).fetchone(), ('suspended',1))
        self.assertEqual(self.event_count(), before + 1)

    def test_challenge_cannot_bind_a_different_accounts_session(self):
        import psycopg
        from datetime import datetime, timedelta, timezone
        from psycopg.types.json import Jsonb
        owner = self.identities_new.create_account('session owner')
        other = self.identities_new.create_account('other account')
        session, now = uuid4(), datetime.now(timezone.utc)
        self.admin.execute('INSERT INTO agentos.auth_sessions '
            '(id,account_id,client,secret_hash,authority_epoch,created_at,last_seen_at,expires_at) '
            "VALUES(%s,%s,'web',%s,0,%s,%s,%s)", (session,owner,b'x'*32,now,now,now+timedelta(hours=1)))
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.admin.execute('INSERT INTO agentos.auth_challenges '
                '(id,account_id,session_id,purpose,challenge_hash,binding,created_at,expires_at) '
                "VALUES(%s,%s,%s,'enroll',%s,%s,%s,%s)",
                (uuid4(),other,session,b'y'*32,Jsonb({}),now,now+timedelta(minutes=5)))

    def test_bootstrap_cannot_be_used_after_enforcement_begins(self):
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.governance_control SET mode='shadow'")
            with self.assertRaisesRegex(ValueError, 'bootstrap_closed'):
                self.identities_new.create_account('intruder')
            self.admin.execute("UPDATE agentos.governance_control SET mode='legacy'")

    def test_installation_audit_is_ordered_actor_bound_and_append_only(self):
        import psycopg
        from psycopg.rows import dict_row
        account = self.identities_new.create_account('Audit subject')
        self.identities_new.suspend_account(account)
        with self.admin.cursor(row_factory=dict_row) as cursor:
            self.assertGreaterEqual(journal.verify(cursor)['entries'], 2)
            rows = cursor.execute('SELECT body FROM agentos.installation_security_journal ORDER BY position DESC LIMIT 2').fetchall()
            events = [json.loads(bytes(r['body'])) for r in rows]
            self.assertEqual(events[0]['operation'], 'account.suspend')
            self.assertTrue(all(e['actor_kind']=='service' and e['database_actor'] for e in events))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.admin.execute('DELETE FROM agentos.installation_security_journal')
        for table in ('installation_security_journal', 'governance_role_versions'):
            with self.subTest(table=table), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.admin.execute('TRUNCATE agentos.' + table + ' CASCADE')

    def test_audit_verification_is_independent_of_database_session_timezone(self):
        from psycopg.rows import dict_row
        self.admin.execute("SET TIME ZONE 'UTC'")
        self.identities_new.create_account('UTC event')
        self.admin.execute("SET TIME ZONE 'Asia/Kolkata'")
        try:
            with self.admin.cursor(row_factory=dict_row) as cursor:
                self.assertGreater(journal.verify(cursor)['entries'], 0)
        finally:
            self.admin.execute("SET TIME ZONE 'UTC'")

    def test_core_recovery_rejects_corrupted_extension_history(self):
        from agentos.storage import recovery
        from agentos.storage.database import StorageError
        prior_hash = self.admin.execute('SELECT hash FROM agentos.installation_security_head').fetchone()[0]
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.installation_security_head SET hash='corrupted'")
            with self.assertRaisesRegex(StorageError, 'governance.journal_invalid'):
                schema.require_recovery_coverage(self.admin)
            self.admin.execute('UPDATE agentos.installation_security_head SET hash=%s', (prior_hash,))
        from agentos.storage.blobs import BlobStore
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            result = recovery.verify(self.admin, self.scope.workspace, BlobStore(directory))
        self.assertTrue(result['healthy'])
        self.assertTrue(result['identity_governance']['consistent'])

    def test_principal_person_cannot_change_after_typed_binding(self):
        import psycopg
        account = self.identities_new.create_account('member')
        self.identities_new.link_human(account, self.scope.workspace, self.scope.principal)
        other = self.identities.person(self.scope.workspace, 'different person')
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute('UPDATE agentos.principals SET person_id=%s WHERE workspace_id=%s AND id=%s',
                               (other,self.scope.workspace,self.scope.principal))


class GovernanceExpansionTest(NativeCase):
    def test_existing_bearer_history_survives_expansion(self):
        from agentos.storage.bearer import CredentialAdmin
        from agentos.storage.governance_recovery import verify
        with self.admin.transaction(force_rollback=True):
            person = self.identities.person(self.scope.workspace, 'existing owner')
            self.identities.principal(self.scope.workspace, person, provider='legacy-agent-api', subject='before-expansion')
            credentials = CredentialAdmin(self.admin, self.scope.workspace)
            credentials.create('before-expansion')
            before = self.admin.execute("SELECT body,hash FROM agentos.journal WHERE kind='credential.bearer'").fetchall()
            schema.install(self.admin, runtime_role='aos_runtime')
            self.assertEqual(self.admin.execute("SELECT body,hash FROM agentos.journal WHERE kind='credential.bearer'").fetchall(), before)
            self.assertEqual(credentials.fence()['fenced_credentials'], 1)
            self.assertTrue(verify(self.admin)['consistent'])

    def test_failed_expansion_rolls_back_ddl_and_legacy_constraint(self):
        import psycopg
        with patch.object(schema, 'DDL', schema.DDL + 'SELECT 1/0;'):
            with self.assertRaises(psycopg.errors.DivisionByZero):
                schema.install(self.admin, runtime_role='aos_runtime')
        self.assertIsNone(self.admin.execute("SELECT to_regclass('agentos.governance_control')").fetchone()[0])
        self.assertTrue(self.admin.execute("SELECT attnotnull FROM pg_attribute WHERE attrelid='agentos.principals'::regclass AND attname='person_id'").fetchone()[0])
        schema.require_recovery_coverage(self.admin)
