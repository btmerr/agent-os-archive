"""Restore private recovery sets into an isolated cluster; never activate them."""

import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from .blobs import BlobStore
from .database import Database, Scope, StorageError, require_project
from .disposable_cluster import disposable_postgres
from .native_backup import database_command, verify, SCHEMA
from .recovery import verify as verify_recovery
from .schema import expected_versions


def newest(state_root, mirror):
    candidates = []
    locations = [(Path(state_root) / 'backups', 'local')]
    if mirror.path is not None:
        locations.append((Path(mirror.path), 'mirror'))
    for directory, source in locations:
        if not directory.is_dir():
            continue
        for path in directory.glob('postgres-*'):
            suffix = path.name.removeprefix('postgres-')
            if suffix.isdigit() and (path / 'manifest.json').is_file():
                candidates.append((int(suffix), source, path))
    return max(candidates, key=lambda item: item[:2]) if candidates else None


def restore_verify(state_root, config, *, mirror=None, expected_governance_head=None):
    from agentos.backup import resolve_mirror, record_drill
    import psycopg

    result = {'ok': False, 'backend': 'postgresql', 'automatic_activation': False,
              'workers_started': False, 'live_database_connected': False}
    try:
        binaries = Path(config['postgres_bin'])
        if not binaries.is_absolute():
            raise StorageError('storage.restore_binaries_required')
        selected = newest(state_root, resolve_mirror() if mirror is None else mirror)
        if selected is None:
            return {**result, 'error': 'no_snapshot'}
        _, source, path = selected
        result.update(snapshot=path.name, source=source)
        original = verify(path)
        if original['schema'] != SCHEMA:
            raise StorageError('storage.backup_roles_missing')
        for key in ('workspace', 'principal', 'project'):
            if original.get(key) != str(config[key]):
                raise StorageError('storage.restore_scope_mismatch')
        with TemporaryDirectory(prefix='aos-restore-') as temporary:
            copied = Path(temporary).resolve() / 'recovery-set'
            shutil.copytree(path, copied, symlinks=True)
            if verify(copied) != original:
                raise StorageError('storage.backup_source_changed')
            result.update(_restore(copied, binaries, config, original, expected_governance_head=expected_governance_head))
        if not result['ok']:
            return result
        result.update(verified_at=time.time(), backup_set_schema=SCHEMA)
        record_drill(state_root, result)
        return result
    except StorageError as exc:
        return {**result, 'ok': False, 'error': str(exc)}
    except psycopg.Error:
        return {**result, 'ok': False, 'error': 'storage.restore_database_failed'}
    except (OSError, ValueError, KeyError, TypeError):
        return {**result, 'ok': False, 'error': 'storage.restore_set_invalid'}


def _restore(root, binaries, config, manifest, *, expected_governance_head=None):
    import psycopg
    from psycopg.conninfo import make_conninfo
    repositories = None
    if 'host_inventory' in manifest:
        from .repository_recovery import verify as verify_repositories
        inventory = json.loads((root / 'host-inventory.json').read_bytes())
        repositories = verify_repositories(root / 'host', inventory)

    # The fresh bootstrap name cannot collide with any source role. Role
    # passwords and grants stay in the private SQL file and subprocess input.
    with disposable_postgres(binaries, username='aos_restore_' + uuid4().hex) as dsn:
        database_command(binaries / 'psql', dsn,
                         ['--no-psqlrc', '--set', 'ON_ERROR_STOP=1', '--file', root / 'roles.sql'])
        database_command(binaries / 'pg_restore', dsn,
                         ['--exit-on-error', '--single-transaction', root / 'database.dump'])
        with psycopg.connect(dsn, autocommit=True) as conn:
            versions = conn.execute('SELECT version,digest FROM agentos.schema_versions ORDER BY version').fetchall()
            if versions != expected_versions():
                raise StorageError('storage.schema_version_mismatch')
            from .governance_recovery import verify as verify_governance
            governance = verify_governance(conn, expected_head=expected_governance_head)
            workspaces = conn.execute('SELECT id FROM agentos.workspaces ORDER BY id').fetchall()
            blobs = BlobStore(root / 'blobs')
            for (workspace,) in workspaces:
                if not verify_recovery(conn, workspace, blobs)['healthy']:
                    raise StorageError('storage.restore_history_mismatch')
            nodes = conn.execute('SELECT count(*) FROM agentos.graph_nodes').fetchone()[0]
            edges = conn.execute('SELECT count(*) FROM agentos.graph_edges').fetchone()[0]
        runtime_dsn = make_conninfo(dsn, user=manifest['runtime_role'])
        runtime_read = _runtime_read(runtime_dsn, config, fenced=bool(governance and governance['recovery_required']))
        runtime_barrier = not runtime_read
        if governance is not None:
            from .governance_restore import fence_restored
            with psycopg.connect(dsn, autocommit=True) as conn:
                governance = fence_restored(conn, expected_head=expected_governance_head)
                for (workspace,) in workspaces:
                    if not verify_recovery(conn, workspace, blobs)['healthy']:
                        raise StorageError('storage.restore_history_mismatch')
            runtime_barrier = not _runtime_read(runtime_dsn, config, fenced=True)
    return {'ok': True, 'roles_restored': True, 'runtime_project_read_verified': runtime_read,
            'verified_workspaces': len(workspaces), 'restored_nodes': nodes, 'restored_edges': edges,
            'database_and_artifact_history_verified': True, 'off_host_verified': False,
            'host_coverage': manifest.get('host_coverage'),
            'repository_bundles_restored': repositories,
            'host_files_coordinated_with_database': manifest['host_files_coordinated_with_database'],
            **({'identity_governance': governance, 'runtime_restore_barrier_verified': runtime_barrier} if governance is not None else {})}


def _runtime_read(dsn, config, *, fenced):
    import psycopg
    database = Database(dsn)
    try:
        scope = Scope(config['workspace'], config['principal'])
        try:
            with database.transaction(scope) as conn:
                require_project(conn, scope, config['project'])
                conn.execute('SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s LIMIT 1',
                             (scope.workspace, config['project'])).fetchall()
        except psycopg.errors.InsufficientPrivilege as exc:
            if not fenced or 'governance.restore_fenced' not in str(exc):
                raise
            return False
        if fenced:
            raise StorageError('governance.runtime_barrier_missing')
        return True
    finally:
        database.close()


def cli_verify(state_root, selected):
    from .runtime import read_config
    try:
        report = restore_verify(state_root, read_config(selected))
    except StorageError as exc:
        report = {'ok': False, 'backend': 'postgresql', 'error': str(exc)}
    print(json.dumps(report, indent=2))
    return 0 if report['ok'] else 1
