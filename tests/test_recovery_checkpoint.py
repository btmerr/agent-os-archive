"""Coordinated recovery checkpoint: manifest sealing and fail-closed verify.

Hermetic: no PostgreSQL cluster and no network. export()'s three injectable
seams (dump_runner, bundle_runner) are exercised with fakes
that write known bytes, so the destination layout and every manifest digest
can be asserted without a live cluster. host_inventory runs for real
against an empty fixture state root, which it handles by recording every
optional path as absent.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from agentos.storage import recovery_checkpoint as rc
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError

ROOT = Path(__file__).resolve().parents[1]


class BuildManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'blobs').mkdir()
        (self.root / 'database.dump').write_bytes(b'dump-bytes')
        (self.root / 'blobs' / 'aa').write_bytes(b'blob-body')
        (self.root / 'host-inventory.json').write_text('{}', encoding='utf-8')

    def test_manifest_lists_every_member_by_path_and_sha256_and_binds_fields(self):
        manifest = rc.build_manifest(
            self.root, journal_head='0/1A2B3C', deployed_commit='0' * 40,
            schema_version='29', exported_at='2026-09-30T00:00:00Z')
        self.assertEqual(manifest['schema'], rc.SCHEMA)
        self.assertEqual(set(manifest['members']),
                         {'database.dump', 'blobs/aa', 'host-inventory.json'})
        for entry in manifest['members'].values():
            self.assertEqual(set(entry), {'sha256'})
            self.assertRegex(entry['sha256'], r'^[0-9a-f]{64}$')
        self.assertEqual(manifest['journal_head'], '0/1A2B3C')
        self.assertEqual(manifest['deployed_commit'], '0' * 40)
        self.assertEqual(manifest['schema_version'], '29')
        self.assertEqual(manifest['exported_at'], '2026-09-30T00:00:00Z')

    def test_build_manifest_returns_the_manifest_it_wrote(self):
        manifest = rc.build_manifest(
            self.root, journal_head='h', deployed_commit='c' * 40,
            schema_version='1', exported_at='t')
        on_disk = json.loads((self.root / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest, on_disk)

    def test_manifest_json_itself_is_never_sealed_as_a_member(self):
        manifest = rc.build_manifest(
            self.root, journal_head='h', deployed_commit='c' * 40,
            schema_version='1', exported_at='t')
        self.assertNotIn('manifest.json', manifest['members'])

    def test_manifest_records_the_withheld_credential_names_sorted(self):
        manifest = rc.build_manifest(
            self.root, journal_head='h', deployed_commit='c' * 40,
            schema_version='1', exported_at='t',
            credentials_excluded=('fly-api-token', 'agent-token'))
        self.assertEqual(manifest['credentials_excluded'], ['agent-token', 'fly-api-token'])
        on_disk = json.loads((self.root / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(on_disk['credentials_excluded'], ['agent-token', 'fly-api-token'])
        plain = rc.build_manifest(
            self.root, journal_head='h', deployed_commit='c' * 40,
            schema_version='1', exported_at='t')
        self.assertEqual(plain['credentials_excluded'], [])

    def test_reseed_instructions_name_each_withheld_credential_at_the_restored_root(self):
        rows = rc.reseed_instructions({'credentials_excluded': ['secrets', 'agent-token']}, '/data/agentos')
        self.assertEqual([row['name'] for row in rows], ['agent-token', 'secrets'])
        self.assertIn('AGENTOS_AGENT_TOKEN', rows[0]['instruction'])
        self.assertIn('/data/agentos/agent-token', rows[0]['instruction'])
        self.assertIn('/data/agentos/secrets/', rows[1]['instruction'])
        # Every ruled-out entry has an exact step; a name outside the list still gets one.
        for name in rc.EXCLUDED_CREDENTIALS:
            self.assertTrue(rc.reseed_instructions({'credentials_excluded': [name]})[0]['instruction'])
        self.assertIn('/x/other', rc.reseed_instructions({'credentials_excluded': ['other']}, '/x')[0]['instruction'])
        self.assertEqual(rc.reseed_instructions({}), [])


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'blobs').mkdir()
        (self.root / 'a.txt').write_bytes(b'alpha')
        (self.root / 'blobs' / 'b.txt').write_bytes(b'beta')
        (self.root / 'c.txt').write_bytes(b'gamma')
        rc.build_manifest(
            self.root, journal_head='h', deployed_commit='0' * 40,
            schema_version='1', exported_at='2026-09-30T00:00:00Z')

    def test_verify_passes_for_an_intact_checkpoint(self):
        manifest = rc.verify(self.root)
        self.assertEqual(set(manifest['members']),
                         {'a.txt', 'blobs/b.txt', 'c.txt'})

    def test_verify_refuses_a_missing_member(self):
        (self.root / 'a.txt').unlink()
        with self.assertRaises(rc.CheckpointVerificationError) as ctx:
            rc.verify(self.root)
        self.assertEqual(ctx.exception.problems,
                         [{'member': 'a.txt', 'problem': 'missing'}])

    def test_verify_refuses_a_digest_mismatch(self):
        (self.root / 'c.txt').write_bytes(b'tampered')
        with self.assertRaises(rc.CheckpointVerificationError) as ctx:
            rc.verify(self.root)
        [problem] = ctx.exception.problems
        self.assertEqual(problem['member'], 'c.txt')
        self.assertEqual(problem['problem'], 'mismatch')
        self.assertNotEqual(problem['expected'], problem['observed'])

    def test_verify_reports_every_problem_not_only_the_first(self):
        (self.root / 'a.txt').unlink()
        (self.root / 'blobs' / 'b.txt').write_bytes(b'tampered')
        with self.assertRaises(rc.CheckpointVerificationError) as ctx:
            rc.verify(self.root)
        found = {item['member']: item['problem'] for item in ctx.exception.problems}
        self.assertEqual(found, {'a.txt': 'missing', 'blobs/b.txt': 'mismatch'})

    def test_verify_rejects_an_unrecognized_schema(self):
        manifest = json.loads((self.root / 'manifest.json').read_text(encoding='utf-8'))
        manifest['schema'] = 'agentos.something-else.v1'
        (self.root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaises(StorageError):
            rc.verify(self.root)


class ExportTest(unittest.TestCase):
    """export() composes injected seams with host_inventory, no live cluster."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_root = Path(self.tmp.name) / 'state'
        self.state_root.mkdir()
        (self.state_root / 'continuous-deploy.json').write_text(
            json.dumps({'deployed_commit': 'a' * 40}), encoding='utf-8')
        (self.state_root / 'runtime.dsn').write_text('postgresql://runtime/db\n', encoding='utf-8')
        os.chmod(self.state_root / 'runtime.dsn', 0o600)
        (self.state_root / 'backup.dsn').write_text('postgresql://backup/db\n', encoding='utf-8')
        os.chmod(self.state_root / 'backup.dsn', 0o600)
        config = {
            'version': 1,
            'workspace': str(uuid.uuid4()), 'principal': str(uuid.uuid4()),
            'project': str(uuid.uuid4()), 'host': str(uuid.uuid4()),
            'dsn_file': str(self.state_root / 'runtime.dsn'),
            'backup_dsn_file': str(self.state_root / 'backup.dsn'),
            'postgres_bin': '/usr/lib/postgresql/18/bin',
            'blobs_dir': str(self.state_root / 'blobs'),
        }
        self.config_path = self.state_root / 'postgres.json'
        self.config_path.write_text(json.dumps(config), encoding='utf-8')
        os.chmod(self.config_path, 0o600)
        (self.state_root / 'blobs').mkdir(mode=0o700)
        self.destination = Path(self.tmp.name) / 'checkpoint'
        self.env = mock.patch.dict(
            os.environ, {'AGENTOS_POSTGRES_CONFIG': str(self.config_path)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _put_blob(self, body):
        return BlobStore(self.state_root / 'blobs').put(body)['sha256']

    @staticmethod
    def _fake_dump_runner(_config, destination):
        (destination / 'database.sql').write_bytes(b'DUMP-FIXTURE-BYTES')
        return {'schema_version': '29', 'journal_head': '0/1A2B3C'}

    @staticmethod
    def _fake_bundle_runner(_state_root, destination):
        checkout = destination / 'repository-recovery' / '0'
        checkout.mkdir(parents=True)
        (checkout / 'repository.bundle').write_bytes(b'BUNDLE-FIXTURE-BYTES')
        return {'items': [{'directory': 'repository-recovery/0', 'head': 'f' * 40}],
                'unresolved': []}

    def test_export_composes_dump_blobs_bundles_inventory_and_manifest(self):
        digest = self._put_blob(b'hello-checkpoint')
        with mock.patch('agentos.ids.utc_now', return_value='2026-09-30T01:02:03.000Z'):
            manifest = rc.export(self.state_root, self.destination,
                dump_runner=self._fake_dump_runner,
                bundle_runner=self._fake_bundle_runner)
        # Exact destination layout: the fakes' own known bytes, the blob
        # copy by digest, the real host-inventory capture, and the sealed
        # bundle registration.
        self.assertTrue((self.destination / 'database.sql').is_file())
        self.assertEqual((self.destination / 'database.sql').read_bytes(), b'DUMP-FIXTURE-BYTES')
        self.assertEqual((self.destination / 'blobs' / digest).read_bytes(), b'hello-checkpoint')
        self.assertTrue((self.destination / 'host-inventory.json').is_file())
        self.assertEqual(
            (self.destination / 'repository-recovery' / '0' / 'repository.bundle').read_bytes(),
            b'BUNDLE-FIXTURE-BYTES')
        repositories = json.loads((self.destination / 'repositories.json').read_text(encoding='utf-8'))
        self.assertEqual(repositories['items'],
                         [{'directory': 'repository-recovery/0', 'head': 'f' * 40}])
        self.assertTrue((self.destination / 'manifest.json').is_file())

        # Every manifest digest matches the known bytes each fake wrote.
        import hashlib
        self.assertEqual(manifest['members']['database.sql']['sha256'],
                         hashlib.sha256(b'DUMP-FIXTURE-BYTES').hexdigest())
        self.assertEqual(manifest['members'][f'blobs/{digest}']['sha256'], digest)
        self.assertEqual(manifest['members']['repository-recovery/0/repository.bundle']['sha256'],
                         hashlib.sha256(b'BUNDLE-FIXTURE-BYTES').hexdigest())
        self.assertIn('host-inventory.json', manifest['members'])
        self.assertIn('repositories.json', manifest['members'])

        # No credential file existed, so nothing was withheld.
        self.assertEqual(manifest['credentials_excluded'], [])

        # The four recorded binding fields.
        self.assertEqual(manifest['journal_head'], '0/1A2B3C')
        self.assertEqual(manifest['deployed_commit'], 'a' * 40)
        self.assertEqual(manifest['schema_version'], '29')
        self.assertEqual(manifest['exported_at'], '2026-09-30T01:02:03.000Z')

        # A freshly exported checkpoint must verify clean against its own manifest.
        rc.verify(self.destination)

    def test_export_withholds_every_credential_entry_and_records_the_names(self):
        # Owner ruling 2026-10-12: an off-host copy must not carry credentials.
        for name in ('agent-token', 'claude-oauth-token', 'fly-api-token', 'grok-api-key'):
            (self.state_root / name).write_text('SECRET-' + name + '\n', encoding='utf-8')
            os.chmod(self.state_root / name, 0o600)
        (self.state_root / 'policy.json').write_text('{"fixture": true}\n', encoding='utf-8')
        os.chmod(self.state_root / 'policy.json', 0o600)
        (self.state_root / 'secrets').mkdir(mode=0o700)
        (self.state_root / 'secrets' / 'github-app.pem').write_text('SECRET-pem\n', encoding='utf-8')
        os.chmod(self.state_root / 'secrets' / 'github-app.pem', 0o600)
        manifest = rc.export(self.state_root, self.destination,
            dump_runner=self._fake_dump_runner, bundle_runner=self._fake_bundle_runner)
        self.assertEqual(manifest['credentials_excluded'], sorted(rc.EXCLUDED_CREDENTIALS))
        for name in rc.EXCLUDED_CREDENTIALS:
            self.assertFalse((self.destination / 'host' / name).exists(), name)
            self.assertFalse(any(member.startswith('host/' + name) for member in manifest['members']), name)
        # The other host members and the manifest itself still verify.
        self.assertIn('host/policy.json', manifest['members'])
        inventory = json.loads((self.destination / 'host-inventory.json').read_text(encoding='utf-8'))
        self.assertEqual(inventory['credentials_excluded'], sorted(rc.EXCLUDED_CREDENTIALS))
        self.assertFalse(set(rc.EXCLUDED_CREDENTIALS) & set(inventory['absent_optional_paths']))
        self.assertFalse(set(rc.EXCLUDED_CREDENTIALS) & set(inventory['files']))
        # The DSN files beside postgres.json were never host members.
        self.assertFalse({'host/runtime.dsn', 'host/backup.dsn'} & set(manifest['members']))
        self.assertNotIn(b'SECRET-', b''.join(
            path.read_bytes() for path in self.destination.rglob('*') if path.is_file()))
        rc.verify(self.destination)

    def test_export_captures_the_audit_checkpoints_and_packages(self):
        retained = {'audit/checkpoints/00000000000000000001.json': b'{"sequence": 1}\n',
                    'audit/packages/mission-1/manifest.json': b'{"files": []}\n',
                    'audit/packages/mission-1/manifest.json.sig': b'SIGNATURE-FIXTURE\n',
                    'audit/packages/mission-1/evidence.md': b'# Evidence\n'}
        for name, body in retained.items():
            path = self.state_root / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_bytes(body)
            os.chmod(path, 0o600)
        manifest = rc.export(self.state_root, self.destination,
            dump_runner=self._fake_dump_runner, bundle_runner=self._fake_bundle_runner)
        inventory = json.loads((self.destination / 'host-inventory.json').read_text(encoding='utf-8'))
        import hashlib
        for name, body in retained.items():
            self.assertEqual((self.destination / 'host' / name).read_bytes(), body, name)
            # Nested manifest.json files are sealed through host-inventory.json.
            self.assertEqual(inventory['files'][name]['sha256'], hashlib.sha256(body).hexdigest())
        self.assertIn('host/audit/checkpoints/00000000000000000001.json', manifest['members'])
        self.assertNotIn('audit', inventory['absent_optional_paths'])
        rc.verify(self.destination)

    def test_export_raises_and_writes_no_manifest_when_the_dump_binds_no_head(self):
        # The head comes from inside the dump's snapshot; a dump runner that
        # reports none leaves nothing a checkpoint could honestly name.
        def headless_dump(_config, destination):
            (destination / 'database.sql').write_bytes(b'DUMP-FIXTURE-BYTES')
            return {'schema_version': '29'}
        with self.assertRaises(StorageError) as caught:
            rc.export(self.state_root, self.destination,
                dump_runner=headless_dump, bundle_runner=self._fake_bundle_runner)
        self.assertEqual(str(caught.exception), 'storage.checkpoint_journal_head_unbound')
        self.assertFalse((self.destination / 'manifest.json').exists())

    def test_export_requires_native_postgres_config(self):
        self.env.stop()
        os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)
        self.config_path.unlink()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        with self.assertRaises(StorageError):
            rc.export(self.state_root, self.destination)

    def test_export_default_dump_runner_is_the_native_backup_primitive(self):
        # No dump_runner override: the default dispatches to the module's
        # own _run_dump (native_backup's dump commands), not a no-op.
        with mock.patch.object(rc, '_run_dump',
                 side_effect=AssertionError('default dump_runner did not call _run_dump')) as fake:
            with self.assertRaises(AssertionError):
                rc.export(self.state_root, self.destination, bundle_runner=self._fake_bundle_runner)
            fake.assert_called_once()

    def test_export_default_bundle_runner_is_repository_recovery(self):
        # No bundle_runner override: the default dispatches to
        # repository_recovery.capture, not a no-op.
        with mock.patch('agentos.storage.repository_recovery.capture',
                 side_effect=AssertionError('default bundle_runner did not call repository_recovery.capture')) as fake:
            with self.assertRaises(AssertionError):
                rc.export(self.state_root, self.destination, dump_runner=self._fake_dump_runner)
            fake.assert_called_once()

    def test_manifest_names_the_head_the_dump_snapshot_reported(self):
        # No separate before/after head read: the manifest binds exactly the
        # head the dump runner observed inside its snapshot, so a journal that
        # keeps moving during the dump can neither fail nor mis-bind an export.
        def moving_dump(_config, destination):
            (destination / 'database.sql').write_bytes(b'DUMP-FIXTURE-BYTES')
            return {'schema_version': '29', 'journal_head': '7:SNAPSHOT-HEAD'}
        manifest = rc.export(self.state_root, self.destination,
            dump_runner=moving_dump, bundle_runner=self._fake_bundle_runner)
        self.assertEqual(manifest['journal_head'], '7:SNAPSHOT-HEAD')
        self.assertFalse(hasattr(rc, '_journal_head'))


class CliEndToEndTest(unittest.TestCase):
    """python3 -m agentos checkpoint export/verify drives both from the command line."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'checkpoint'
        self.root.mkdir()
        (self.root / 'blobs').mkdir()
        (self.root / 'database.sql').write_bytes(b'dump')
        (self.root / 'blobs' / 'aa').write_bytes(b'blob')
        rc.build_manifest(
            self.root, journal_head='0/1', deployed_commit='0' * 40,
            schema_version='1', exported_at='2026-09-30T00:00:00Z')

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, '-m', 'agentos', 'checkpoint', *args],
            capture_output=True, text=True, cwd=str(ROOT), timeout=60)

    def test_cli_verify_exits_zero_for_an_intact_checkpoint(self):
        result = self._run('verify', str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['ok'])

    def test_cli_verify_exits_nonzero_and_reports_every_problem(self):
        (self.root / 'database.sql').write_text('tampered', encoding='utf-8')
        (self.root / 'blobs' / 'aa').unlink()
        result = self._run('verify', str(self.root))
        self.assertNotEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertFalse(payload['ok'])
        found = {item['member']: item['problem'] for item in payload['problems']}
        self.assertEqual(found, {'database.sql': 'mismatch', 'blobs/aa': 'missing'})

    def test_cli_verify_refuses_an_absent_directory(self):
        result = self._run('verify', str(self.root / 'does-not-exist'))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['ok'])



class DigestMemoTest(unittest.TestCase):
    """A restore hashes each unchanged file once; any rewrite is hashed again."""

    def setUp(self):
        from agentos.storage import native_backup
        self.native = native_backup
        self.temporary = tempfile.TemporaryDirectory(prefix='aos-digest-memo-')
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name).resolve() / 'member.bin'
        self.path.write_bytes(b'first body')

    def reads(self, work):
        real = Path.open
        count = []
        def counting(path, *args, **kwargs):
            if Path(path) == self.path and 'b' in (args[0] if args else kwargs.get('mode', 'r')):
                count.append(1)
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, 'open', counting):
            result = work()
        return result, len(count)

    def test_unchanged_file_is_hashed_once_inside_the_scope(self):
        with self.native.digest_memo():
            first, opened_first = self.reads(lambda: self.native.file_record(self.path))
            second, opened_second = self.reads(lambda: self.native.file_record(self.path))
        self.assertEqual(first, second)
        self.assertEqual((opened_first, opened_second), (1, 0))

    def test_a_rewritten_file_is_hashed_again(self):
        import hashlib
        with self.native.digest_memo():
            self.native.file_record(self.path)
            self.path.write_bytes(b'second body, longer')
            record, opened = self.reads(lambda: self.native.file_record(self.path))
        self.assertEqual(opened, 1)
        self.assertEqual(record['sha256'], hashlib.sha256(b'second body, longer').hexdigest())

    def test_nothing_is_reused_outside_the_scope(self):
        with self.native.digest_memo():
            self.native.file_record(self.path)
        _, opened = self.reads(lambda: self.native.file_record(self.path))
        self.assertEqual(opened, 1)

    def test_a_copy_records_both_sides_for_later_checks(self):
        destination = self.path.parent / 'copy.bin'
        with self.native.digest_memo():
            copied = self.native.copy_file(self.path, destination)
            source, opened_source = self.reads(lambda: self.native.file_record(self.path))
        self.assertEqual((copied['sha256'], opened_source), (source['sha256'], 0))


class RestoreSiblingLinkRuleTest(unittest.TestCase):
    """Only a bare sibling link to a captured file may be recreated on restore."""

    def setUp(self):
        from agentos.storage.recovery_restore import _sibling_links
        self.rule = _sibling_links

    def test_sibling_link_to_a_captured_file_is_allowed(self):
        captured = {'AGENTS.md', 'worktrees/a/AGENTS.md'}
        links = {'CLAUDE.md': 'AGENTS.md', 'worktrees/a/CLAUDE.md': 'AGENTS.md'}
        self.assertEqual(self.rule(links, captured, code='refused'), links)

    def test_every_other_link_shape_refuses_the_checkpoint(self):
        captured = {'AGENTS.md', 'sub/AGENTS.md'}
        for name, target in (('CLAUDE.md', '/etc/passwd'), ('CLAUDE.md', '../AGENTS.md'),
                             ('CLAUDE.md', 'sub/AGENTS.md'), ('CLAUDE.md', 'missing.md'),
                             ('CLAUDE.md', '..'), ('CLAUDE.md', '.'), ('CLAUDE.md', ''),
                             ('../CLAUDE.md', 'AGENTS.md'), ('/abs/CLAUDE.md', 'AGENTS.md'),
                             ('sub/CLAUDE.md', 'missing.md'), ('CLAUDE.md', None)):
            with self.subTest(name=name, target=target):
                with self.assertRaises(StorageError) as caught:
                    self.rule({name: target}, captured, code='refused')
                self.assertIn(str(caught.exception), ('refused', 'storage.restore_path_invalid'))


class RecoveryRestoreTest(unittest.TestCase):
    """Restore boundaries are fake; hashes, files, receipts and CLI are real."""

    def setUp(self):
        from contextlib import contextmanager, nullcontext
        from agentos.storage import recovery_restore as restore
        from agentos.storage.host_inventory import capture
        from agentos.storage.native_backup import write_json
        self.restore = restore
        self.temporary = tempfile.TemporaryDirectory(prefix='aos-restore-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.source = self.root / 'source'
        self.source.mkdir(mode=0o700)
        (self.source / 'policy.json').write_text(json.dumps({'path': str(self.source / 'runs')}))
        (self.source / 'runs').mkdir(mode=0o700)
        (self.source / 'runs' / 'manifest.json').write_text('{"fixture":true}')
        self.checkpoint = self.root / 'checkpoint'
        self.checkpoint.mkdir(mode=0o700)
        for name in ('database.dump', 'roles.sql'):
            (self.checkpoint / name).write_bytes(b'synthetic database boundary')
        inventory = capture(self.source, self.checkpoint / 'host')
        write_json(self.checkpoint / 'host-inventory.json', inventory)
        write_json(self.checkpoint / 'repositories.json', {'items': [], 'unresolved': []})
        self.blob = BlobStore(self.checkpoint / 'blobs').put(b'preserved body')
        self.head = '7:' + 'a' * 64
        self.seal()
        self.target = self.root / 'restored'
        self.events = []
        self.conn = mock.MagicMock()
        self.conn.info.server_version = 180000
        def execute(sql, *args):
            self.events.append(sql)
            result = mock.Mock()
            result.fetchone.return_value = (str(self.target / 'cluster' / 'data'),) if sql == 'SHOW data_directory' else ('',)
            result.fetchall.return_value = [('workspace',)]
            return result
        self.conn.execute.side_effect = execute
        self.conn.transaction.side_effect = lambda **kw: nullcontext()
        @contextmanager
        def cluster(*args, **kw):
            self.events.append(('start', kw))
            kw['root'].mkdir(mode=0o700, exist_ok=True)
            try:
                yield 'target-only-dsn'
            finally:
                self.events.append('stop')
        self.cluster = cluster
        self.report = {'ok': True, 'heads': {'workspace': self.head}, 'counts': {'graph_nodes': 2},
                       'projections_verified': True}
        self.verify = mock.Mock(side_effect=lambda *a, **kw: dict(self.report))
        self.seams = dict(binaries=Path('/fixture/bin'), cluster=cluster,
            connect=lambda dsn: nullcontext(self.conn), verify=self.verify,
            identify=lambda *a: {'workspace': 'workspace'},
            configure=lambda root, dsn, identity, binaries: dict(identity, postgres_bin=str(binaries)),
            dump=lambda *a: self.events.append(('dump', a)))

    def seal(self, **fields):
        return rc.build_manifest(self.checkpoint, journal_head=self.head,
            deployed_commit='b' * 40, schema_version='1', exported_at='fixture', **fields)

    def run_restore(self, **changes):
        return self.restore.restore(self.checkpoint, self.target, **{**self.seams, **changes})

    def run_activate(self, **changes):
        return self.restore.activate(self.target, i_am_the_only_writer=True,
            **{key: value for key, value in {**self.seams, **changes}.items()
               if key in ('cluster', 'connect', 'verify')})

    def test_restore_prints_a_reseed_step_per_withheld_credential_and_needs_none_present(self):
        from argparse import Namespace
        from contextlib import redirect_stdout
        from io import StringIO
        self.seal(credentials_excluded=('secrets', 'fly-api-token', 'agent-token'))
        output = StringIO()
        original = self.restore.restore
        # The CLI is the operator's view: it prints the rows restore returns.
        with mock.patch.object(self.restore, 'restore',
                               lambda checkpoint, into, **kw: original(checkpoint, into, **self.seams)):
            with redirect_stdout(output):
                code = self.restore.cli(Namespace(recover_command='restore', checkpoint=self.checkpoint,
                                                  into=self.target, postgres_bin=None))
        self.assertEqual(code, 0, output.getvalue())
        printed = json.loads(output.getvalue())
        self.assertTrue(printed['ok'])
        self.assertEqual([row['name'] for row in printed['credentials_to_reseed']],
                         ['agent-token', 'fly-api-token', 'secrets'])
        self.assertEqual(printed['credentials_to_reseed'], rc.reseed_instructions(
            {'credentials_excluded': ['agent-token', 'fly-api-token', 'secrets']}, self.target))
        for row in printed['credentials_to_reseed']:
            self.assertIn(str(self.target), row['instruction'])
        self.assertIn('AGENTOS_FLY_API_TOKEN', printed['credentials_to_reseed'][1]['instruction'])
        # The restored root starts without the withheld files and is still valid.
        for name in ('agent-token', 'fly-api-token', 'secrets'):
            self.assertFalse((self.target / name).exists())
        self.assertTrue((self.target / self.restore.MARKER).is_file())

    def test_success_is_inactive_durable_private_and_source_independent(self):
        def mutate_source(*args):
            (self.checkpoint / 'database.dump').write_bytes(b'changed after snapshot')
            self.assertEqual(Path(args[2][-1]).read_bytes(), b'synthetic database boundary')
        result = self.run_restore(dump=mutate_source)
        self.assertFalse(result['active'])
        self.assertIn('--i-am-the-only-writer', result['activation_command'])
        self.assertIn(str(self.target), result['activation_command'])
        self.assertFalse((self.target / 'postgres.json').exists())
        self.assertEqual(self.events[-1], 'stop')
        self.assertEqual(BlobStore(self.target / 'blobs').read(self.blob), b'preserved body')
        self.assertTrue(json.loads((self.target / 'runs/manifest.json').read_text())['fixture'])
        self.assertEqual(json.loads((self.target / 'policy.json').read_text())['path'], str(self.target / 'runs'))
        self.assertEqual((self.target / 'policy.json').stat().st_mode & 0o777, 0o600)
        receipt = json.loads((self.target / self.restore.RECEIPT).read_text())
        self.assertEqual(receipt['checkpoint_head'], self.head)
        self.assertEqual(receipt['target']['path'], str(self.target))
        self.assertTrue(self.run_activate()['active'])
        selected = json.loads((self.target / 'postgres.json').read_text())
        self.assertTrue(selected['recovery_activation']['i_am_the_only_writer'])

    def test_invalid_checkpoints_do_not_create_target_or_start_database(self):
        for action in ('tamper', 'missing', 'roles_metadata', 'inventory', 'symlink', 'parent_symlink', 'traversal'):
            with self.subTest(action=action), tempfile.TemporaryDirectory(dir=self.root) as temporary:
                import shutil
                checkpoint = Path(temporary) / 'checkpoint'
                shutil.copytree(self.checkpoint, checkpoint)
                if action in ('tamper', 'missing'):
                    (checkpoint / 'database.dump').unlink()
                    if action == 'tamper':
                        (checkpoint / 'database.dump').write_bytes(b'bad')
                elif action == 'roles_metadata':
                    manifest = json.loads((checkpoint / 'manifest.json').read_text())
                    del manifest['members']['roles.sql']
                    (checkpoint / 'manifest.json').write_text(json.dumps(manifest))
                elif action == 'inventory':
                    (checkpoint / 'host-inventory.json').write_text('{}')
                elif action == 'symlink':
                    (checkpoint / 'roles.sql').unlink()
                    (checkpoint / 'roles.sql').symlink_to(self.checkpoint / 'roles.sql')
                elif action == 'parent_symlink':
                    shutil.rmtree(checkpoint / 'blobs')
                    (checkpoint / 'blobs').symlink_to(self.checkpoint / 'blobs', target_is_directory=True)
                else:
                    manifest = json.loads((checkpoint / 'manifest.json').read_text())
                    manifest['members']['../outside'] = {'sha256': 'a' * 64}
                    (checkpoint / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises((StorageError, KeyError)):
                    self.restore.restore(checkpoint, self.target, **self.seams)
                self.assertFalse(self.target.exists())
                self.assertEqual(self.events, [])

    def test_occupied_overlapping_and_symlink_targets_refused(self):
        self.target.mkdir()
        (self.target / 'keep').write_text('keep')
        for target in (self.target, self.checkpoint / 'nested', self.root):
            with self.subTest(target=target), self.assertRaises(StorageError):
                self.restore.restore(self.checkpoint, target, **self.seams)
        link = self.root / 'link'
        link.symlink_to(self.target, target_is_directory=True)
        with self.assertRaises(StorageError):
            self.restore.restore(self.checkpoint, link, **self.seams)
        self.assertEqual((self.target / 'keep').read_text(), 'keep')
        self.assertEqual(self.events, [])

    def test_restore_failure_stops_cluster_without_marker(self):
        with self.assertRaisesRegex(StorageError, 'injected'):
            self.run_restore(verify=mock.Mock(side_effect=StorageError('injected')))
        self.assertEqual(self.events[-1], 'stop')
        self.assertFalse((self.target / self.restore.MARKER).exists())

    def test_resealed_invalid_metadata_is_refused_before_database(self):
        inventory = self.checkpoint / 'host-inventory.json'
        value = json.loads(inventory.read_text())
        value['files'] = {}
        inventory.write_text(json.dumps(value))
        self.seal()
        with self.assertRaisesRegex(StorageError, 'inventory_member_missing'):
            self.run_restore()
        self.assertFalse(self.target.exists())
        self.assertEqual(self.events, [])

    def test_transitively_sealed_nested_manifest_tampering_is_refused(self):
        path = self.checkpoint / 'host/runs/manifest.json'
        self.assertNotIn('host/runs/manifest.json', self.seal()['members'])
        path.write_text('{"fixture":false}')
        with self.assertRaisesRegex(StorageError, 'inventory_member_mismatch'):
            self.run_restore()
        self.assertFalse(self.target.exists())

    def test_repository_metadata_requires_all_bundle_members(self):
        metadata = self.checkpoint / 'repositories.json'
        metadata.write_text(json.dumps({'items': [{'directory': '../escape'}], 'unresolved': []}))
        self.seal()
        with self.assertRaisesRegex(StorageError, 'repository_manifest_invalid'):
            self.run_restore()
        self.assertEqual(self.events, [])

    def test_checkpoint_head_must_equal_restored_head(self):
        self.report['heads'] = {'workspace': 'wrong'}
        with self.assertRaisesRegex(StorageError, 'journal_head_mismatch'):
            self.run_restore()
        self.assertEqual(self.events[-1], 'stop')
        self.assertFalse((self.target / self.restore.MARKER).exists())

    def test_activation_requires_declaration_and_refuses_repeat(self):
        self.run_restore()
        self.events.clear()
        with self.assertRaisesRegex(StorageError, 'sole_writer_required'):
            self.restore.activate(self.target)
        self.assertEqual(self.events, [])
        self.run_activate()
        with self.assertRaisesRegex(StorageError, 'already_active'):
            self.run_activate()

    def test_missing_and_mismatched_receipts_and_markers_refused_before_start(self):
        self.run_restore()
        for name in (self.restore.RECEIPT, self.restore.MARKER):
            path = self.target / name
            original = path.read_bytes()
            for content in (None, b'{}'):
                with self.subTest(name=name, content=content):
                    path.unlink(missing_ok=True)
                    if content is not None:
                        path.write_bytes(content)
                    self.events.clear()
                    with self.assertRaises((StorageError, OSError, KeyError)):
                        self.run_activate()
                    self.assertEqual(self.events, [])
                    self.assertFalse((self.target / 'postgres.json').exists())
            path.write_bytes(original)

    def test_modified_body_and_configuration_refused(self):
        self.run_restore()
        path = self.target / 'blobs' / self.blob['sha256']
        path.write_bytes(b'modified')
        with self.assertRaisesRegex(StorageError, 'receipt_mismatch'):
            self.run_activate()
        self.assertFalse((self.target / 'postgres.json').exists())

    def test_revalidation_and_competing_writer_cannot_be_overridden(self):
        self.run_restore()
        with self.assertRaisesRegex(StorageError, 'revalidation_failed'):
            self.run_activate(verify=lambda *a, **kw: {'ok': False})
        self.assertEqual(self.events[-1], 'stop')
        original = self.conn.execute.side_effect
        class Locked(Exception):
            sqlstate = '55P03'
        def competing(sql, *args):
            if 'FOR UPDATE NOWAIT' in sql:
                raise Locked()
            return original(sql, *args)
        self.conn.execute.side_effect = competing
        with self.assertRaisesRegex(StorageError, 'competing_writer'):
            self.run_activate()
        self.assertFalse((self.target / 'postgres.json').exists())
        self.assertEqual(self.events[-1], 'stop')

    def test_activation_is_serialized_by_nonblocking_filesystem_lock(self):
        self.run_restore()
        with self.restore._operation_lock(self.target):
            with self.assertRaisesRegex(StorageError, 'competing_writer'):
                self.run_activate()

    def test_cli_dispatch_and_actual_module_refusals(self):
        import io
        from contextlib import redirect_stdout
        from agentos.cli import main
        commands = [('restore', '--checkpoint', str(self.checkpoint), '--into', str(self.target)),
                    ('activate', '--state-root', str(self.target), '--i-am-the-only-writer')]
        for command in commands:
            with mock.patch.object(self.restore, command[0], return_value={'ok': True}) as called, redirect_stdout(io.StringIO()):
                self.assertEqual(main(['recover', *command]), 0)
                called.assert_called_once()
        empty = self.root / 'empty'
        empty.mkdir()
        for command, expected in [
                (['restore', '--checkpoint', str(empty), '--into', str(self.target)], 'storage.checkpoint_manifest_unavailable'),
                (['activate', '--state-root', str(empty)], 'storage.restore_input_invalid')]:
            result = subprocess.run([sys.executable, '-m', 'agentos', 'recover', *command],
                capture_output=True, text=True, cwd=ROOT, timeout=30)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(expected, result.stdout + result.stderr)
        self.assertFalse(self.target.exists())


class ClusterLifecycleTest(unittest.TestCase):
    def test_lifecycle_defaults_cleanup_and_explicit_roots_retain(self):
        from agentos.storage import disposable_cluster as cluster
        from types import ModuleType
        conninfo = ModuleType('psycopg.conninfo')
        conninfo.make_conninfo = lambda **kw: 'local-fixture'
        for retained in (False, True):
            for failure in (False, True):
                with self.subTest(retained=retained, failure=failure), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary).resolve() / 'cluster'
                    data = root / 'data' if retained else Path(temporary).resolve() / 'data'
                    def command(argv):
                        if Path(argv[0]).name == 'initdb':
                            self.assertEqual(Path(argv[2]), data)
                            data.mkdir()
                            (data / 'PG_VERSION').write_text('18')
                        elif argv[-1] == 'start':
                            (data / 'postmaster.pid').touch()
                        elif argv[-1] == 'stop':
                            (data / 'postmaster.pid').unlink()
                    with mock.patch.dict(sys.modules, {'psycopg.conninfo': conninfo}), \
                            mock.patch.object(cluster, 'command', side_effect=command) as run, \
                            mock.patch.object(cluster.tempfile, 'mkdtemp',
                                              side_effect=[str(root), str(data)]):
                        try:
                            with cluster.disposable_postgres('/fixture', **({'root': root} if retained else {})):
                                if failure:
                                    raise ValueError('injected')
                        except ValueError:
                            self.assertTrue(failure)
                    self.assertEqual(root.exists(), retained)
                    self.assertEqual(data.exists(), retained)
                    self.assertEqual(run.call_args.args[0][-1], 'stop')
                    start = next(call.args[0] for call in run.call_args_list if call.args[0][-1] == 'start')
                    self.assertIn("-h ''", start[start.index('-o') + 1])
                    self.assertEqual('fsync=off' in start[start.index('-o') + 1], not retained)


class WriterHandoverTest(unittest.TestCase):
    """The old primary's fence after cutover: nothing on it may open the graph again."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.down = mock.Mock(side_effect=ConnectionRefusedError())

    def handover(self, **overrides):
        from agentos.storage.runtime import write_handover
        values = dict(to='https://agentos-core.example.ts.net', journal_head=220104,
                      now='2026-10-08T23:00:00Z', probe=self.down)
        return write_handover(self.root, **{**values, **overrides})

    def test_handover_refuses_while_serve_still_answers(self):
        with self.assertRaisesRegex(StorageError, 'storage.handover_writer_running'):
            self.handover(probe=mock.Mock(return_value=None))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_handover_is_private_written_once_and_validated(self):
        record = self.handover()
        marker = self.root / 'writer-handover.json'
        self.assertEqual(json.loads(marker.read_text()), record)
        self.assertEqual(record['schema'], 'agentos.writer-handover.v1')
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(StorageError, 'storage.handover_already_recorded'):
            self.handover()
        for bad, code in (({'to': 'http://jammy'}, 'target_invalid'), ({'journal_head': 0}, 'journal_head_invalid'),
                          ({'journal_head': True}, 'journal_head_invalid')):
            marker.unlink(missing_ok=True)
            with self.assertRaisesRegex(StorageError, f'storage.handover_{code}'):
                self.handover(**bad)
            self.assertFalse(marker.exists())

    def test_fenced_root_never_opens_the_graph(self):
        from agentos.storage.runtime import open_graph
        self.handover()
        with self.assertRaisesRegex(StorageError, 'storage.writer_handed_over'):
            open_graph(self.root)
        (self.root / 'writer-handover.json').write_text('not json')
        with self.assertRaisesRegex(StorageError, 'storage.writer_handed_over'):
            open_graph(self.root)

    def test_fenced_root_refuses_every_cli_command_but_checkpoint(self):
        from agentos import cli
        self.handover()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(self.root)}), redirect_stderr(errors):
            self.assertEqual(cli.main(['state-permissions', '--audit']), 2)
        self.assertEqual(json.loads(errors.getvalue())['error'], 'storage.writer_handed_over')

    def test_recover_handover_command_reports_the_record(self):
        from agentos import cli
        output = io.StringIO()
        with mock.patch('agentos.storage.runtime.write_handover', return_value={'to': 'x'}) as write, \
                redirect_stdout(output):
            code = cli.main(['recover', 'handover', '--state-root', str(self.root),
                             '--to', 'https://agentos-core.example.ts.net', '--journal-head', '7'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()), {'ok': True, 'handover': {'to': 'x'}})
        self.assertEqual(write.call_args.kwargs['journal_head'], 7)


class UnconfiguredRootTest(unittest.TestCase):
    """A state root without postgres.json has no graph: the retired SQLite
    store is never opened in its place, and the CLI names the cause."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'graph.sqlite3').write_bytes(b'')
        env = {key: value for key, value in os.environ.items() if key != 'AGENTOS_POSTGRES_CONFIG'}
        env['AGENTOS_STATE_ROOT'] = str(self.root)
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch('agentos.graph.Graph.__init__', side_effect=AssertionError('SQLite graph opened')))

    def test_open_graph_refuses_without_a_native_configuration(self):
        from agentos.storage.runtime import open_graph
        with self.assertRaisesRegex(StorageError, '^storage.native_runtime_unavailable$'):
            open_graph(self.root)

    def test_graph_commands_fail_with_the_native_runtime_error(self):
        from agentos import cli
        for argv in (['program', 'status', 'r1'], ['effort', 'show', 'm1'], ['rebuild-projections'],
                     ['restore', '--verify'], ['phase-dwell', 'rebuild'], ['failures', 'odds'],
                     ['canary-start', 'i1', 'i2', 'i3', 'i4', 'i5', '--repo-root', str(self.root), '--goal-id', 'g1']):
            with self.subTest(argv=argv):
                errors = io.StringIO()
                with redirect_stderr(errors), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(argv), 2)
                self.assertEqual(json.loads(errors.getvalue()),
                                 {'ok': False, 'error': 'storage.native_runtime_unavailable'})


if __name__ == '__main__':
    unittest.main()
