"""Inspect native recovery sets without connecting to a backup credential or restoring."""

from pathlib import Path
import time

from agentos.backup import DRILL_FRESH_SECONDS, last_drill, resolve_mirror
from .native_backup import verify, SCHEMA


def completed(directory):
    if directory is None or not Path(directory).is_dir():
        return []
    return sorted((path for path in Path(directory).glob('postgres-*')
        if path.name.removeprefix('postgres-').isdigit() and not path.is_symlink()
        and (path / 'manifest.json').is_file()), key=lambda path: int(path.name.removeprefix('postgres-')))


def inspect(path):
    if path is None:
        return None
    try:
        manifest = verify(path)
        roles = manifest['schema'] == SCHEMA and manifest.get('roles_archived') is True
        coverage = manifest.get('host_coverage')
        return {'complete': roles and bool(coverage and coverage['complete']), 'schema': manifest['schema'], 'files_verified': len(manifest['files']),
            'host_coverage': coverage,
            'roles_archived': roles, 'database_snapshot_consistent': manifest.get('database_snapshot_consistent') is True,
            'host_files_coordinated_with_database': manifest.get('host_files_coordinated_with_database') is True,
            'roles_snapshot_coordinated_with_database': manifest.get('roles_snapshot_coordinated_with_database') is True,
            'off_host_verified': False, 'findings': [] if roles else [{'code': 'storage.backup_roles_missing'}]}
    except Exception:
        # Never expose manifest contents, private paths, DSNs, or exception text.
        return {'complete': False, 'findings': [{'code': 'storage.backup_verification_failed'}]}


def report(root, mirror):
    resolution = resolve_mirror() if mirror is None else mirror
    local, mirrored = completed(Path(root) / 'backups'), completed(resolution.path)
    newest, mirrored_newest = local[-1] if local else None, mirrored[-1] if mirrored else None
    local_set, mirror_set = inspect(newest), inspect(mirrored_newest)
    drill, now = last_drill(root), time.time()
    native_drill = drill if drill and drill.get('backend') == 'postgresql' else None
    age = max(0, now - float(native_drill['verified_at'])) if native_drill else None
    behind = bool(newest and resolution.path and (not mirrored_newest or
        int(mirrored_newest.name.removeprefix('postgres-')) < int(newest.name.removeprefix('postgres-'))))
    warnings = [resolution.warning] if resolution.warning else []
    if not local_set or not local_set['complete']:
        warnings.append('no complete verified local PostgreSQL recovery set')
    if behind:
        warnings.append('mirror is behind the newest local snapshot')
    if mirror_set and not mirror_set['complete']:
        warnings.append('newest mirrored PostgreSQL recovery set failed verification')
    if age is None or age > DRILL_FRESH_SECONDS:
        warnings.append('no fresh PostgreSQL restore drill; run `agentos restore --verify`')
    return {'backend': 'postgresql', 'directory': str(Path(root) / 'backups'), 'completed_count': len(local),
        'newest_path': str(newest) if newest else None, 'newest_set': local_set,
        'mirror': {'path': str(resolution.path) if resolution.path else None, 'source': resolution.source,
            'coverage': 'database_roles_and_archived_files', 'newest_path': str(mirrored_newest) if mirrored_newest else None,
            'behind_local': behind, 'newest_set': mirror_set, 'off_host_verified': False},
        'last_restore_drill': {**native_drill, 'age_seconds': age} if native_drill else None,
        'restore_drill_fresh': age is not None and age <= DRILL_FRESH_SECONDS, 'warnings': warnings}
