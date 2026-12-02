"""Real identity recovery against disposable PostgreSQL, including dump/restore."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from tests.governance_fixture import GovernanceCase, seed_credential
from tests.native_case import postgres_binaries
from agentos.storage import governance_schema as schema, governance_recovery as recovery
from agentos.storage import governance_journal as journal
from agentos.storage.governance_identity import BootstrapIdentities
from agentos.storage.database import StorageError


class GovernanceRecoveryTest(GovernanceCase):
    def setUp(self):
        super().setUp()
        schema.install(self.admin, runtime_role='aos_runtime')
        self.identities_new = BootstrapIdentities(self.admin)

    def seed_authority(self):
        account = self.identities_new.create_account('private profile must stay mutable')
        self.identities_new.link_human(account, self.scope.workspace, self.scope.principal)
        machine = self.identities_new.create_machine(self.scope.workspace, kind='service', subject='fixture machine')
        group = self.identities_new.create_group(self.scope.workspace, 'private group label')
        self.identities_new.add_group_member(self.scope.workspace, group, self.scope.principal)
        role, version = self.identities_new.define_role(self.scope.workspace, 'private role label', ['work.read'])
        binding = self.identities_new.bind_role(self.scope.workspace, role, version, principal=self.scope.principal, project=self.project)
        return dict(account=account, machine=machine, group=group, role=role, binding=binding)

    def credentials(self, account):
        now = datetime.now(timezone.utc)
        session, challenge, invitation, code = uuid4(), uuid4(), uuid4(), uuid4()
        seed_credential(self, 'auth_sessions', id=session, account_id=account, client='web', secret_hash=b's'*32,
                        authority_epoch=0, created_at=now, last_seen_at=now, expires_at=now+timedelta(hours=1))
        seed_credential(self, 'auth_challenges', id=challenge, account_id=account, session_id=session,
                        purpose='login', challenge_hash=b'c'*32, binding={'origin':'https://fixture.invalid'},
                        created_at=now, expires_at=now+timedelta(minutes=5))
        seed_credential(self, 'auth_invitations', id=invitation, workspace_id=self.scope.workspace,
                        token_hash=b'i'*32, authority={'permissions':['work.read']}, created_at=now,
                        expires_at=now+timedelta(hours=1))
        seed_credential(self, 'auth_passkeys', credential_id=b'private-credential-id', account_id=account,
                        public_key=b'private-public-key-bytes', sign_count=0, backup_eligible=True, backed_up=False)
        seed_credential(self, 'auth_recovery_codes', id=code, account_id=account, salt=b'r'*32, verifier=b'v'*64)
        return dict(session=session, challenge=challenge, invitation=invitation, code=code)

    def test_replay_covers_every_authority_domain_and_private_commitment(self):
        ids = self.seed_authority()
        self.credentials(ids['account'])
        result = recovery.verify(self.admin)
        self.assertTrue(result['consistent'])
        self.assertEqual(result['freshness'], 'unknown')
        self.assertFalse(result['activation_ready'])
        bodies = b''.join(bytes(row[0]) for row in self.admin.execute('SELECT body FROM agentos.installation_security_journal'))
        for secret in (b'private profile', b'private group label', b'private role label', b'private-credential-id',
                       b'private-public-key-bytes', (b'v'*64).hex().encode()):
            self.assertNotIn(secret, bodies)

    def test_unrecorded_changed_added_and_missing_rows_are_rejected(self):
        ids = self.seed_authority()
        self.credentials(ids['account'])
        mutations = [
            "UPDATE agentos.auth_accounts SET status='active'",
            'UPDATE agentos.governance_principal_types SET authority_epoch=authority_epoch+1',
            'UPDATE agentos.governance_groups SET version=version+1',
            'DELETE FROM agentos.governance_group_members',
            'DELETE FROM agentos.account_principals',
            'UPDATE agentos.governance_role_bindings SET project_id=NULL',
            "UPDATE agentos.auth_invitations SET authority='{}'::jsonb",
            'UPDATE agentos.auth_passkeys SET sign_count=1',
            'UPDATE agentos.auth_recovery_codes SET consumed_at=clock_timestamp()',
            'UPDATE agentos.auth_sessions SET revoked_at=clock_timestamp()',
            'UPDATE agentos.auth_challenges SET consumed_at=clock_timestamp()',
            'INSERT INTO agentos.auth_accounts(id) VALUES(gen_random_uuid())',
        ]
        for command in mutations:
            with self.subTest(command=command), self.admin.transaction(force_rollback=True):
                self.admin.execute(command)
                with self.assertRaisesRegex(StorageError, 'governance.state_mismatch'):
                    recovery.verify(self.admin)
        self.assertTrue(recovery.verify(self.admin)['consistent'])

    def test_changed_control_and_schema_and_partial_installation_fail(self):
        for command in ("UPDATE agentos.governance_control SET installation_id=gen_random_uuid()",
                        "UPDATE agentos.governance_control SET bootstrap_actor=gen_random_uuid()",
                        'UPDATE agentos.governance_control SET authority_epoch=authority_epoch+1',
                        'ALTER TABLE agentos.auth_sessions DISABLE ROW LEVEL SECURITY',
                        'GRANT SELECT ON agentos.auth_sessions TO aos_runtime',
                        'GRANT SELECT(secret_hash) ON agentos.auth_sessions TO aos_runtime',
                        'ALTER FUNCTION agentos.require_access(uuid,boolean) OWNER TO aos_runtime',
                        'GRANT CREATE ON SCHEMA agentos TO aos_runtime',
                        'REVOKE EXECUTE ON FUNCTION agentos.require_access(uuid,boolean) FROM aos_runtime',
                        'ALTER TABLE agentos.installation_security_journal DISABLE TRIGGER immutable_installation_security',
                        'UPDATE agentos.governance_control SET schema_version=1',
                        'CREATE TABLE agentos.auth_unrecognized(id uuid)',
                        'DROP TABLE agentos.auth_profiles'):
            with self.subTest(command=command), self.admin.transaction(force_rollback=True):
                self.admin.execute(command)
                with self.assertRaises(StorageError):
                    recovery.verify(self.admin)

    def test_missing_or_forged_workspace_references_fail(self):
        self.seed_authority()
        for command in ("DELETE FROM agentos.journal WHERE kind='governance.catalog_reference'",
                        "UPDATE agentos.journal SET body=convert_to('{}','UTF8') WHERE kind='governance.catalog_reference'"):
            with self.subTest(command=command), self.admin.transaction(force_rollback=True):
                self.admin.execute(command)
                with self.assertRaises((StorageError, ValueError, KeyError)):
                    recovery.verify(self.admin)

    def test_independent_expected_head_is_not_inferred_from_restored_state(self):
        earlier = recovery.verify(self.admin)['head']
        self.identities_new.create_account('later event')
        current = recovery.verify(self.admin)['head']
        with self.assertRaisesRegex(StorageError, 'expected_head_mismatch'):
            recovery.verify(self.admin, expected_head=earlier)
        self.assertTrue(recovery.verify(self.admin, expected_head=current)['trusted_head_match'])
        self.assertIsNone(recovery.verify(self.admin)['trusted_head_match'])
        for malformed in ({**current, 'position': True}, {**current, 'position': float(current['position'])}, []):
            with self.assertRaisesRegex(StorageError, 'expected_head_invalid'):
                recovery.verify(self.admin, expected_head=malformed)

    def test_verify_reports_control_after_concurrent_fence(self):
        import psycopg
        original = recovery.control_state
        fenced = []
        def interleave(conn):
            state = original(conn)
            if conn is self.admin and not fenced:
                fenced.append(None)
                with psycopg.connect(self.dsn, autocommit=True) as writer:
                    fenced[0] = recovery.fence(writer)
            return state
        with patch.object(recovery, 'control_state', interleave):
            result = recovery.verify(self.admin)
        self.assertTrue(result['recovery_required'])
        self.assertEqual(result['generation'], fenced[0]['generation'])
        self.assertEqual(result['head'], fenced[0]['fenced_state']['head'])

    def test_repeat_restore_with_project_without_writer_preserves_global_barrier(self):
        import psycopg
        from agentos.storage.governance_restore import fence_restored
        ids = self.seed_authority()
        self.credentials(ids['account'])
        orphan = self.identities.project(self.scope.workspace, 'no members')
        first = fence_restored(self.admin)
        second = fence_restored(self.admin)
        self.assertNotEqual(first['generation'], second['generation'])
        self.assertFalse(second['core_fencing_complete'])
        self.assertEqual(second['core_projects_without_context'],
                         [{'workspace': str(self.scope.workspace), 'project': str(orphan)}])
        self.assertEqual(second['core_projects_fenced'], 2)
        self.assertFalse(second['activation_ready'])
        for table in ('auth_sessions','auth_challenges','auth_invitations','auth_passkeys','auth_recovery_codes'):
            self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.'+table+' WHERE revoked_at IS NULL').fetchone()[0], 0)
        with self.assertRaisesRegex(psycopg.errors.InsufficientPrivilege, 'governance.restore_fenced'):
            with self.database.transaction(self.scope):
                pass

    def test_restore_late_audit_failure_rolls_back_legacy_and_core_fences(self):
        from agentos.storage.governance_restore import fence_restored
        from agentos.storage.bearer import CredentialAdmin
        person = self.identities.person(self.scope.workspace, 'legacy owner')
        self.identities.principal(self.scope.workspace, person, provider='legacy-agent-api', subject='old-token')
        credentials = CredentialAdmin(self.admin, self.scope.workspace)
        credentials.create('old-token')
        before = self.admin.execute('SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s',
                                    (self.scope.workspace,)).fetchone()
        with patch.object(journal, 'append', side_effect=ValueError('audit failed')):
            with self.assertRaisesRegex(ValueError, 'audit failed'):
                fence_restored(self.admin)
        self.assertEqual(self.admin.execute('SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s',
                                          (self.scope.workspace,)).fetchone(), before)
        self.assertFalse(self.admin.execute('SELECT recovery_required FROM agentos.governance_control').fetchone()[0])
        self.assertFalse(self.admin.execute("SELECT (metadata->>'fenced')::boolean FROM agentos.bearer_credentials").fetchone()[0])
        self.assertEqual(fence_restored(self.admin)['legacy_credentials_fenced'], 1)
        self.assertTrue(self.admin.execute("SELECT (metadata->>'fenced')::boolean FROM agentos.bearer_credentials").fetchone()[0])

    def test_fence_revokes_all_credentials_and_blocks_normal_runtime_and_bootstrap(self):
        import psycopg
        ids = self.seed_authority()
        self.credentials(ids['account'])
        head = recovery.verify(self.admin)['head']
        first = recovery.fence(self.admin, expected_head=head)
        for table in ('auth_sessions','auth_challenges','auth_invitations','auth_passkeys','auth_recovery_codes'):
            self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.'+table+' WHERE revoked_at IS NULL').fetchone()[0], 0)
        self.assertEqual(self.admin.execute('SELECT status FROM agentos.auth_accounts WHERE id=%s', (ids['account'],)).fetchone()[0], 'suspended')
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with self.database.transaction(self.scope):
                pass
        with self.assertRaisesRegex(ValueError, 'bootstrap_closed'):
            self.identities_new.create_account('cannot reopen')
        second = recovery.fence(self.admin)
        self.assertNotEqual(first['generation'], second['generation'])
        self.assertFalse(first['activation_ready'])
        self.assertFalse(first['external_effects_reconciled'])

    def test_fence_audit_failure_rolls_back_every_identity_change(self):
        ids = self.seed_authority()
        self.credentials(ids['account'])
        before = recovery.verify(self.admin)
        with patch.object(journal, 'append', side_effect=ValueError('audit failed')):
            with self.assertRaisesRegex(ValueError, 'audit failed'):
                recovery.fence(self.admin)
        self.assertEqual(recovery.verify(self.admin), before)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.auth_sessions WHERE revoked_at IS NULL').fetchone()[0], 1)

    def test_fence_never_hides_preexisting_drift(self):
        ids = self.seed_authority()
        with self.admin.transaction(force_rollback=True):
            self.admin.execute('UPDATE agentos.auth_accounts SET authority_epoch=99 WHERE id=%s', (ids['account'],))
            with self.assertRaisesRegex(StorageError, 'state_mismatch'):
                recovery.fence(self.admin)
            self.assertFalse(self.admin.execute('SELECT recovery_required FROM agentos.governance_control').fetchone()[0])

    def test_zero_workspace_installation_still_verifies_and_rejects_corruption(self):
        conn = self.__class__.admin
        with conn.transaction(force_rollback=True):
            self.assertEqual(conn.execute('SELECT count(*) FROM agentos.workspaces').fetchone()[0], 0)
            self.assertIsNone(recovery.verify(conn))
            schema.install(conn, runtime_role='aos_runtime')
            self.assertTrue(recovery.verify(conn)['consistent'])
            conn.execute("UPDATE agentos.installation_security_head SET hash='corrupted'")
            with self.assertRaisesRegex(StorageError, 'journal_invalid'):
                recovery.verify(conn)

    def test_restore_fences_pending_and_claimed_effects_without_replaying(self):
        from agentos.storage.governance_restore import fence_restored
        from agentos.storage.effects import EffectStore
        from tools.postgres_effect_restore_proof import create_effect
        create_effect(self.workflow, self.scope, self.project, 'pending')
        claimed = create_effect(self.workflow, self.scope, self.project, 'claimed')
        claim = EffectStore(self.database).claim(self.scope, self.project, transition_event_id=claimed['event_id'])
        self.assertIsNotNone(claim)
        result = fence_restored(self.admin)
        self.assertEqual(result['effects_marked_ambiguous'], 2)
        self.assertFalse(result['external_effects_reconciled'])
        rows = self.admin.execute('SELECT state,claim_token FROM agentos.effects ORDER BY id').fetchall()
        self.assertEqual(rows, [('ambiguous', None), ('ambiguous', None)])
        self.assertEqual(fence_restored(self.admin)['effects_marked_ambiguous'], 0)

    def test_real_dump_restore_blocks_old_credentials_and_checks_newer_head(self):
        import psycopg
        from agentos.storage import native_restore
        from agentos.storage.native_backup import database_command
        from agentos.storage.disposable_cluster import disposable_postgres
        ids = self.seed_authority()
        self.credentials(ids['account'])
        old_head = recovery.verify(self.admin)['head']
        binaries = postgres_binaries()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'blobs').mkdir()
            database_command(binaries/'pg_dump', self.dsn, ['--format=custom','--file',root/'database.dump'])
            database_command(binaries/'pg_dumpall', self.dsn, ['--roles-only','--file',root/'roles.sql'])
            self.identities_new.suspend_account(ids['account'])
            newer_head = recovery.verify(self.admin)['head']
            config = {'workspace':self.scope.workspace,'principal':self.scope.principal,'project':self.project}
            manifest = {'runtime_role':'aos_runtime','host_files_coordinated_with_database':False}
            with self.assertRaisesRegex(StorageError, 'expected_head_mismatch'):
                native_restore._restore(root, binaries, config, manifest, expected_governance_head=newer_head)
            observed = []
            @contextmanager
            def inspect(*args, **kwargs):
                with disposable_postgres(*args, **kwargs) as dsn:
                    yield dsn
                    with psycopg.connect(dsn, autocommit=True) as restored:
                        observed.append(restored.execute('SELECT recovery_required FROM agentos.governance_control').fetchone()[0])
                        self.assertEqual(restored.execute('SELECT count(*) FROM agentos.auth_passkeys WHERE revoked_at IS NULL').fetchone()[0], 0)
                        self.assertEqual(restored.execute('SELECT count(*) FROM agentos.auth_recovery_codes WHERE revoked_at IS NULL').fetchone()[0], 0)
            with patch.object(native_restore, 'disposable_postgres', inspect):
                result = native_restore._restore(root, binaries, config, manifest, expected_governance_head=old_head)
            self.assertTrue(result['ok'])
            self.assertEqual(observed, [True])
            self.assertTrue(result['identity_governance']['credential_fencing'])
            self.assertTrue(result['runtime_restore_barrier_verified'])
            self.assertFalse(result['identity_governance']['activation_ready'])
            # A backup taken after a prior fence must remain recoverable and blocked.
            from agentos.storage.governance_restore import fence_restored
            fenced = fence_restored(self.admin)
            database_command(binaries/'pg_dump', self.dsn, ['--format=custom','--file',root/'database.dump'])
            result = native_restore._restore(root, binaries, config, manifest,
                                            expected_governance_head=fenced['fenced_state']['head'])
            self.assertTrue(result['ok'])
            self.assertTrue(result['runtime_restore_barrier_verified'])
            self.assertFalse(result['runtime_project_read_verified'])
