"""Exercise scheduled native backups and restore only into disposable clusters."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.backup import BackupScheduler, MirrorResolution, create_backup
from agentos.storage import native_backup, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, disposable_postgres, proof_cli


def private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(text)
    path.chmod(0o600)
    return path


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-backup-proof-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory).resolve()
        scope, _, project, _ = scoped_identity(admin, 'scheduled native recovery')
        from agentos.storage.identity import IdentityAdmin
        host = IdentityAdmin(admin).host(scope.workspace, 'backup fixture')
        admin.execute("CREATE ROLE backup_fixture_secret LOGIN PASSWORD 'private-restore-fixture'")
        password = admin.execute("SELECT rolpassword FROM pg_authid WHERE rolname='backup_fixture_secret'").fetchone()[0]
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(root / 'bodies')
        graph = ProjectGraph(database, scope, project)
        body = blobs.put(b'fixture prompt with private content')
        graph.put_node('Event', {'body': body}, {'creator': 'fixture'})
        expected = recovery.verify(admin, scope.workspace, blobs)
        state = root / 'state'
        private(state / 'policy.json', '{"fixture":true}')
        private(state / 'agent-token', 'fixture-secret-never-printed')
        private(state / 'runs/run/output.log', 'fixture observed result')
        private(root / 'outside', 'must not follow link')
        (state / 'runs/run/outside-link').symlink_to(root / 'outside')
        from tools.postgres_host_fixture import populate, check, missing_repository, incomplete_history
        populate(root, state, private)
        missing_repository(root, state)
        incomplete_history(root, private)
        # More than the runtime configuration reader's 64 KiB limit: backup
        # manifests must accommodate real artifact inventories.
        for index in range(550):
            private(state / f'oracle-streams/stream-{index:04}.jsonl', '{}\n')
        graph.runtime_config = {'backup_dsn_file': str(private(root / 'backup.dsn', dsn)),
            'dsn_file': str(private(root / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime'))),
            'postgres_bin': str(binaries), 'blobs_dir': str(blobs.root), 'version': 1,
            'workspace': scope.workspace, 'principal': scope.principal, 'project': project, 'host': host}
        mirror = MirrorResolution(root / 'mirror', 'environment')
        try:
            with patch.object(native_backup, 'database_command', side_effect=StorageError('fixture interrupted dump')):
                rejected(StorageError, lambda: create_backup(graph, state, mirror=mirror))
            assert not list((state / 'backups').glob('postgres-*'))
            with disposable_postgres(binaries) as different:
                private(root / 'backup.dsn', different)
                rejected(StorageError, lambda: create_backup(graph, state, mirror=mirror))
                private(root / 'backup.dsn', dsn)
            backup = create_backup(graph, state, mirror=mirror)
            manifest = native_backup.verify(backup)
            check(backup, manifest)
            assert (backup / 'manifest.json').stat().st_size > 65536
            assert native_backup.verify(mirror.path / backup.name) == manifest
            assert (backup / 'host/agent-token').read_text() == 'fixture-secret-never-printed'
            assert (backup / 'host/runs/run/output.log').read_text() == 'fixture observed result'
            assert not (backup / 'host/runs/run/outside-link').exists()
            assert manifest['symlinks_not_followed']['host/runs/run/outside-link'] == str(root / 'outside')
            path = backup / 'host/runs/run/output.log'
            original = path.read_bytes()
            path.write_bytes(b'changed')
            rejected(StorageError, lambda: native_backup.verify(backup))
            path.write_bytes(original)
            # Public scheduler selects the native implementation without a
            # SQLite connection or a process/provider restart.
            with patch('agentos.backup.resolve_mirror', return_value=mirror):
                scheduler = BackupScheduler(graph, state)
                original_create = native_backup.create
                def once(*args, **kwargs):
                    try:
                        return original_create(*args, **kwargs)
                    finally:
                        scheduler.stop()
                with patch.object(native_backup, 'create', side_effect=once):
                    scheduler.run()
            assert len(list((state / 'backups').glob('postgres-*'))) == 2
            assert not (state / 'graph.sqlite3').exists() and not (state / 'operational.db').exists()
            with disposable_postgres(binaries) as restored_dsn, psycopg.connect(restored_dsn, autocommit=True) as restored:
                restored.execute('CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS')
                native_backup.database_command(binaries / 'pg_restore', restored_dsn,
                    ['--exit-on-error', backup / 'database.dump'])
                restored_blobs = BlobStore(backup / 'blobs')
                assert recovery.verify(restored, scope.workspace, restored_blobs) == expected
                assert restored_blobs.read(body) == b'fixture prompt with private content'
            from agentos.storage import native_restore
            from agentos import cli
            config = private(root / 'runtime.json', json.dumps(graph.runtime_config, default=str))
            # Restore remains usable with the operating database unreachable.
            private(root / 'runtime.dsn', 'host=/unavailable-agentos-fixture dbname=missing user=aos_runtime')
            @contextmanager
            def inspect_restored(*args, **kwargs):
                with disposable_postgres(*args, **kwargs) as target:
                    yield target
                    with psycopg.connect(target, autocommit=True) as restored:
                        assert restored.execute("SELECT rolpassword FROM pg_authid WHERE rolname='backup_fixture_secret'").fetchone()[0] == password
                        assert restored.execute('SHOW listen_addresses').fetchone()[0] == ''
            output = StringIO()
            with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(state), 'AGENTOS_POSTGRES_CONFIG': str(config)}), \
                    patch('agentos.graph.Graph.__init__', side_effect=AssertionError('SQLite fallback')), \
                    patch('agentos.backup.resolve_mirror', return_value=mirror), \
                    patch.object(native_restore, 'disposable_postgres', inspect_restored), redirect_stdout(output):
                assert cli.main(['restore', '--verify']) == 0, output.getvalue()
            report = json.loads(output.getvalue())
            assert report['roles_restored'] and report['runtime_project_read_verified']
            assert report['repository_bundles_restored'] == 2 and report['host_coverage']['retained_epochs_verified'] == 1
            assert not report['live_database_connected'] and not report['workers_started']
            assert report['source'] == 'mirror' and report['restored_nodes'] == 1
            assert 'private-restore-fixture' not in output.getvalue() and password not in output.getvalue()
            from agentos.backup import last_drill
            successful = last_drill(state)
            newest = sorted((state / 'backups').glob('postgres-*'))[-1]
            with patch.object(native_restore, 'disposable_postgres', side_effect=AssertionError('invalid set started a cluster')):
                from uuid import uuid4
                wrong_scope = native_restore.restore_verify(state, {**graph.runtime_config, 'project': uuid4()}, mirror=mirror)
                assert wrong_scope['error'] == 'storage.restore_scope_mismatch'
                original_manifest = (newest / 'manifest.json').read_bytes()
                old_format = json.loads(original_manifest)
                old_format['schema'] = 'agentos.postgres-backup.v1'
                (newest / 'manifest.json').write_text(json.dumps(old_format))
                old = native_restore.restore_verify(state, graph.runtime_config, mirror=MirrorResolution(None, 'disabled'))
                assert old['error'] == 'storage.backup_roles_missing'
                (newest / 'manifest.json').write_bytes(original_manifest)
            (newest / 'roles.sql').write_text('corrupted')
            denied = native_restore.restore_verify(state, graph.runtime_config, mirror=MirrorResolution(None, 'disabled'))
            assert not denied['ok'] and denied['error'] == 'storage.backup_member_mismatch'
            assert last_drill(state) == successful
        finally:
            database.close()
        return dict(schema='agentos.native-backup-proof.v1', scheduled_database_and_files=True,
            native_planning_streams_and_secrets=True, retained_epoch_verified=True,
            dirty_repository_and_linked_worktree_restored=True, required_host_member_omission_refused=True,
            wrong_database_refused=True, failed_dump_not_published=True, corrupted_member_refused=True,
            private_configuration_preserved=True, symlinks_archived_without_following=True,
            separate_directory_mirror_verified=True, cold_restore=True,
            offline_cli_restore=True, role_passwords_restored=True, runtime_role_and_scope_verified=True,
            providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
