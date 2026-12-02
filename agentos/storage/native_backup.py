"""Private PostgreSQL recovery sets: one database snapshot and durable files."""

import contextlib
import contextvars
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time

from .database import StorageError
from .runtime import private_text

SCHEMA = 'agentos.postgres-backup.v2'
from .host_inventory import FILES as HOST_FILES, TREES as HOST_TREES


_DIGESTS = contextvars.ContextVar('agentos_file_digests', default=None)


def _file_identity(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


@contextlib.contextmanager
def digest_memo():
    """Within one restore or activation, hash each unchanged file once.

    A digest is reused only for the same device, inode, size, mtime and ctime
    (the identity copy_file already uses to detect a changing source), so any
    rewrite or replacement is hashed again. Outside this scope nothing is kept.
    """
    token = _DIGESTS.set({})
    try:
        yield
    finally:
        _DIGESTS.reset(token)


def _remember(metadata, record):
    memo = _DIGESTS.get()
    if memo is not None:
        memo[_file_identity(metadata)] = dict(record)


def copy_file(source, destination):
    source, destination = Path(source), Path(destination)
    if source.parent.resolve() != source.parent.absolute():
        raise StorageError('storage.backup_source_symlink')
    missing, parent = [], destination.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for parent in reversed(missing):
        parent.mkdir(mode=0o700)
    digest = hashlib.sha256()
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as incoming:
        before = os.fstat(incoming.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise StorageError('storage.backup_source_not_regular')
        if shutil.disk_usage(destination.parent).free < before.st_size + 1024**3:
            raise StorageError('storage.backup_disk_reserve_required')
        with destination.open('xb') as outgoing:
            os.chmod(destination, 0o600)
            while chunk := incoming.read(1024 * 1024):
                digest.update(chunk)
                outgoing.write(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        after = os.fstat(incoming.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise StorageError('storage.backup_source_changed')
    record = {'sha256': digest.hexdigest(), 'bytes': after.st_size}
    _remember(after, record)
    _remember(os.stat(destination), record)
    return record


#: A whole-database dump or restore. The external database dumped 1.4 GB in
#: the old 300 s limit and was cut off there (2026-11-28); the limit only
#: stops a hung command.
DATABASE_COMMAND_SECONDS = 4 * 3600


def database_command(binary, dsn, arguments):
    from psycopg import pq
    from psycopg.conninfo import conninfo_to_dict
    # Keep connection secrets out of argv and exception/log text. The private
    # configured credential is available only to this backup subprocess.
    environment = {key: value for key, value in os.environ.items() if not key.startswith('PG')}
    names = {option.keyword.decode(): option.envvar.decode() for option in pq.Conninfo.get_defaults() if option.envvar}
    for key, value in conninfo_to_dict(dsn).items():
        if key not in names:
            raise StorageError('storage.backup_connection_option_unsupported')
        environment[names[key]] = value
    try:
        result = subprocess.run([str(binary), '--dbname', '', *map(str, arguments)], env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=DATABASE_COMMAND_SECONDS)
    except subprocess.TimeoutExpired:
        raise StorageError('storage.backup_command_timed_out') from None
    except OSError:
        raise StorageError('storage.backup_command_unavailable') from None
    if result.returncode:
        raise StorageError('storage.backup_command_failed')


def identity(conn):
    return (conn.info.host, conn.info.port, conn.info.dbname,
            conn.execute('SELECT pg_postmaster_start_time()').fetchone()[0])


def file_record(path):
    memo = _DIGESTS.get()
    if memo is not None:
        known = memo.get(_file_identity(os.stat(path)))
        if known is not None:
            return dict(known)
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        before = os.fstat(stream.fileno())
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    record = {'sha256': digest.hexdigest(), 'bytes': Path(path).stat().st_size}
    if _file_identity(before) == _file_identity(after):
        _remember(after, record)
    return record


def write_json(path, value):
    with Path(path).open('x') as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream, default=str, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def sync_directories(root):
    for base, _, _ in os.walk(root, topdown=False):
        descriptor = os.open(base, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def create(graph, state_root, *, retain, mirror):
    import psycopg
    from psycopg.rows import tuple_row

    config = getattr(graph, 'runtime_config', {})
    try:
        credential = Path(config['backup_dsn_file'])
        binaries = Path(config['postgres_bin'])
        if not credential.is_absolute() or not binaries.is_absolute():
            raise ValueError
        backup_dsn = private_text(credential).strip()
        blobs_root = Path(config['blobs_dir']).resolve()
    except (KeyError, TypeError, ValueError):
        raise StorageError('storage.backup_config_required') from None
    if type(retain) is not int or retain < 1:
        raise ValueError('storage.backup_retention_invalid')
    state_root = Path(state_root).resolve()
    directory = state_root / 'backups'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise StorageError('storage.backup_directory_not_private')
    with tempfile.TemporaryDirectory(prefix='.postgres-', dir=directory) as temporary:
        staging = Path(temporary)
        with psycopg.connect(backup_dsn, autocommit=True) as source:
            with graph.database.transaction(graph.scope) as runtime:
                runtime_role = runtime.info.user
                with runtime.cursor(row_factory=tuple_row) as cursor:
                    runtime_identity = (runtime.info.host, runtime.info.port, runtime.info.dbname,
                        cursor.execute('SELECT pg_postmaster_start_time()').fetchone()[0])
            if identity(source) != runtime_identity:
                raise StorageError('storage.backup_database_mismatch')
            database_command(binaries / 'pg_dumpall', backup_dsn,
                ['--roles-only', '--file', staging / 'roles.sql'])
            (staging / 'roles.sql').chmod(0o600)
            with source.transaction():
                source.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                snapshot = source.execute('SELECT pg_export_snapshot()').fetchone()[0]
                database_command(binaries / 'pg_dump', backup_dsn,
                    ['--format=custom', '--snapshot', snapshot, '--file', staging / 'database.dump'])
            (staging / 'database.dump').chmod(0o600)
            for member in ('database.dump', 'roles.sql'):
                with (staging / member).open('rb') as dump:
                    os.fsync(dump.fileno())
        files, absent, symlinks = {}, [], {}
        def capture(source, relative):
            files[relative] = copy_file(source, staging / relative)
        # Blob publication precedes the referring database commit. Capturing
        # all immutable blobs after the database snapshot includes every old
        # reference; concurrent additions may safely be retained as surplus.
        from .blobs import BlobStore
        blobs = BlobStore(blobs_root)
        for path in sorted(blobs.root.iterdir()):
            if path.name.startswith('.staged-'):
                continue
            blobs.path(path.name)
            capture(path, 'blobs/' + path.name)
            if files['blobs/' + path.name]['sha256'] != path.name:
                raise StorageError('storage.backup_blob_digest_mismatch')
        from .host_inventory import capture as capture_host, verify as verify_host
        host_inventory = capture_host(state_root, staging / 'host')
        files.update({'host/' + name: record for name, record in host_inventory['files'].items()})
        symlinks.update({'host/' + name: target for name, target in host_inventory['symlinks_not_followed'].items()})
        absent = host_inventory['absent_optional_paths']
        write_json(staging / 'host-inventory.json', host_inventory)
        files['host-inventory.json'] = file_record(staging / 'host-inventory.json')
        host_coverage = verify_host(staging / 'host', host_inventory)
        private_text(config['dsn_file'])
        capture(credential.resolve(), 'configuration/backup.dsn')
        capture(Path(config['dsn_file']).resolve(), 'configuration/runtime.dsn')
        write_json(staging / 'configuration/runtime.json', config)
        for relative in ('database.dump', 'roles.sql', 'configuration/runtime.json'):
            files[relative] = file_record(staging / relative)
        manifest = {'schema': SCHEMA, 'created_at': time.time(), 'files': files,
                    'workspace': str(graph.scope.workspace), 'principal': str(graph.scope.principal),
                    'project': str(graph.project), 'runtime_role': runtime_role,
                    'host_inventory': 'host-inventory.json', 'host_coverage': host_coverage,
                    'symlinks_not_followed': symlinks,
                    'absent_optional_host_paths': absent, 'database_snapshot_consistent': True,
                    'roles_archived': True, 'roles_snapshot_coordinated_with_database': False,
                    'host_files_coordinated_with_database': False, 'automatic_activation': False}
        write_json(staging / 'manifest.json', manifest)
        verify(staging)
        sync_directories(staging)
        final = directory / f'postgres-{time.time_ns()}'
        staging.rename(final)
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    prune(directory, retain)
    if mirror is not None and mirror.path is not None:
        publish(final, mirror.path, retain=retain)
    return final


def prune(directory, retain):
    for old in sorted(directory.glob('postgres-*'))[:-retain]:
        if old.is_dir() and not old.is_symlink() and (old / 'manifest.json').is_file():
            shutil.rmtree(old)


def verify(root):
    from .artifact_source import read_file
    root = Path(root)
    if root.is_symlink() or root.stat().st_mode & 0o077 or (root / 'manifest.json').stat().st_mode & 0o077:
        raise StorageError('storage.backup_directory_not_private')
    manifest = json.loads(read_file(root, ('manifest.json',)))
    if manifest.get('schema') not in {SCHEMA, 'agentos.postgres-backup.v1'} or not {'database.dump', 'configuration/runtime.json'} <= manifest['files'].keys():
        raise StorageError('storage.backup_manifest_invalid')
    if manifest['schema'] == SCHEMA and 'roles.sql' not in manifest['files']:
        raise StorageError('storage.backup_roles_missing')
    for name in (*manifest['files'], *manifest['symlinks_not_followed']):
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
            raise StorageError('storage.backup_manifest_path_invalid')
    for name, reference in manifest['files'].items():
        relative = Path(name)
        path = root / relative
        if path.resolve() != path.absolute() or not path.is_file() or path.stat().st_mode & 0o077:
            raise StorageError('storage.backup_member_invalid')
        if file_record(path) != reference:
            raise StorageError('storage.backup_member_mismatch')
    if 'host_inventory' in manifest:
        from .host_inventory import verify as verify_host
        if manifest['host_inventory'] != 'host-inventory.json' or 'host-inventory.json' not in manifest['files']:
            raise StorageError('storage.host_inventory_missing')
        coverage = verify_host(root / 'host', json.loads((root / 'host-inventory.json').read_bytes()))
        if coverage != manifest['host_coverage']:
            raise StorageError('storage.host_coverage_mismatch')
    return manifest


def publish(source, mirror, *, retain):
    # As with SQLite backups, mirror failure never invalidates the local set.
    import warnings
    mirror = Path(mirror)
    try:
        mirror.mkdir(parents=True, exist_ok=True, mode=0o700)
        if mirror.is_symlink() or mirror.stat().st_mode & 0o077:
            raise StorageError('storage.backup_mirror_not_private')
        with tempfile.TemporaryDirectory(prefix='.postgres-', dir=mirror) as temporary:
            staged = Path(temporary) / source.name
            shutil.copytree(source, staged, symlinks=True)
            verify(staged)
            staged.rename(mirror / source.name)
        prune(mirror, retain)
    except (OSError, StorageError, ValueError):
        warnings.warn('storage.backup_mirror_failed', RuntimeWarning, stacklevel=2)
