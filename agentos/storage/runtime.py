"""Explicit PostgreSQL startup configuration shared by the API and worker."""

import json
import os
from pathlib import Path
import stat
from uuid import UUID

from .database import Database, Scope, StorageError, require_project
from .project_graph import ProjectGraph


def private_text(path, *, max_bytes=65536):
    if type(max_bytes) is not int or not 1 <= max_bytes <= 64 * 1024 * 1024:
        raise ValueError('storage.private_file_limit_invalid')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077
                    or metadata.st_uid != os.getuid() or metadata.st_size > max_bytes):
                raise StorageError('storage.runtime_file_not_private')
            value = stream.read(max_bytes + 1)
            if len(value) > max_bytes:
                raise StorageError('storage.runtime_file_not_private')
            return value.decode('utf-8')
    except (OSError, UnicodeDecodeError):
        raise StorageError('storage.runtime_file_unavailable') from None


def read_config(selected):
    """Validate private configuration without connecting to the operating database."""
    try:
        config = json.loads(private_text(selected))
        if type(config.get('version')) is not int or config['version'] != 1:
            raise ValueError
        if 'browser_login' in config and (not isinstance(config['browser_login'], str)
                or not config['browser_login'] or len(config['browser_login']) > 320):
            raise ValueError
        for key in ('workspace', 'principal', 'project', 'host'):
            config[key] = UUID(config[key])
        for key in ('dsn_file', 'blobs_dir'):
            if not isinstance(config[key], str) or not Path(config[key]).is_absolute():
                raise ValueError
        for key in ('backup_dsn_file', 'postgres_bin'):
            if key in config and (not isinstance(config[key], str) or not Path(config[key]).is_absolute()):
                raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise StorageError('storage.runtime_config_invalid') from None
    return config


def selected_config(root):
    selected = os.environ.get('AGENTOS_POSTGRES_CONFIG')
    marker = Path(root) / 'postgres.json'
    return selected if selected is not None else str(marker) if marker.exists() or marker.is_symlink() else None


HANDOVER_FILE = 'writer-handover.json'
SERVE_ADDRESS = ('127.0.0.1', 4747)


def handover_record(root):
    """The fence a cutover leaves in the old primary's state root, or None."""
    marker = Path(root) / HANDOVER_FILE
    if not (marker.exists() or marker.is_symlink()):
        return None
    try:
        record = json.loads(marker.read_text())
    except (OSError, ValueError):
        record = None
    # An unreadable marker still fences: only its deliberate removal reopens.
    return record if isinstance(record, dict) else {'schema': 'unreadable'}


def write_handover(root, *, to, journal_head, now, probe=None):
    """Fence this state root after its writers stopped and its final checkpoint exists.

    Every later open of the graph here refuses, so a
    restarted service cannot become a second writer beside the new primary.
    """
    import socket
    root = Path(root)
    if not isinstance(to, str) or not to.startswith('https://') or len(to) > 300:
        raise StorageError('storage.handover_target_invalid')
    if type(journal_head) is not int or journal_head < 1:
        raise StorageError('storage.handover_journal_head_invalid')
    if handover_record(root) is not None:
        raise StorageError('storage.handover_already_recorded')
    connect = probe or (lambda: socket.create_connection(SERVE_ADDRESS, timeout=2).close())
    try:
        connect()
    except OSError:
        pass
    else:
        raise StorageError('storage.handover_writer_running')
    record = {'schema': 'agentos.writer-handover.v1', 'to': to, 'journal_head': journal_head, 'at': now}
    temporary = root / (HANDOVER_FILE + '.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, root / HANDOVER_FILE)
    return record


def open_graph(root, *, newer_schema=False):
    """The PostgreSQL project graph this state root selects.

    A state root without a PostgreSQL configuration is refused: the SQLite
    graph store is retired and is never opened as a fallback.
    """
    if handover_record(root) is not None:
        raise StorageError('storage.writer_handed_over')
    selected = selected_config(root)
    if selected is None:
        raise StorageError('storage.native_runtime_unavailable')
    config = read_config(selected)
    database = None
    try:
        database = Database(private_text(config['dsn_file']).strip(), newer_schema=newer_schema)
        scope = Scope(config['workspace'], config['principal'])
        with database.transaction(scope) as conn:
            require_project(conn, scope, config['project'], write=True)
            if conn.execute('SELECT 1 FROM hosts WHERE workspace_id=%s AND id=%s',
                    (scope.workspace, config['host'])).fetchone() is None:
                raise StorageError('storage.runtime_host_unavailable')
        graph = ProjectGraph(database, scope, config['project'])
        graph.owns_database = True
        graph.runtime_config = config
        graph.state_root = Path(root)
        database.long_hold_root = Path(root)
        return graph
    except Exception:
        if database is not None:
            database.close()
        raise StorageError('storage.native_runtime_unavailable') from None


def service_persistence(graph, root):
    if not isinstance(graph, ProjectGraph):
        return None
    from agentos.attention import default_channels
    from .blobs import BlobStore
    from .service import PostgresServicePersistence
    return PostgresServicePersistence(graph, host=graph.runtime_config['host'],
        blobs=BlobStore(Path(graph.runtime_config['blobs_dir'])),
        notification_channels=default_channels(graph, Path(root) / 'operational.db'))


def http_authority(graph):
    if not isinstance(graph, ProjectGraph):
        return {}
    from .bearer import PostgresPrincipalStore
    from .replay import RequestReplay
    database, workspace = graph.database, graph.scope.workspace
    return {'principal_store': PostgresPrincipalStore(database, workspace),
        'request_replay': RequestReplay(database, lambda subject: database.resolve_verified_identity(
            workspace, provider='legacy-agent-api', subject=subject))}
