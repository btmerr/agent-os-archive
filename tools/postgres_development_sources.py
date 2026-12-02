"""Compose closed development sources without changing any live database."""

from contextlib import closing
from pathlib import Path
import sqlite3

from agentos.storage.credential_source import rows as credentials
from agentos.storage.security_source import rows as security, FIELDS
from agentos.storage.database import StorageError


def closed(path):
    path = Path(path).resolve(strict=True)
    if any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm')):
        raise StorageError('rehearsal.closed_source_required')
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def bundle(graph_path, operational_path, destination):
    """Retain validated security rows beside the exact copied graph history.

    The original database files stay separate and unchanged. This is a test
    import bundle, not proof of a simultaneous snapshot across live stores.
    """
    with closing(closed(graph_path)) as graph, closing(closed(operational_path)) as source, \
            closing(sqlite3.connect(destination)) as target:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - (set(FIELDS) | {'agent_principals', 'sqlite_sequence'}):
            raise StorageError('rehearsal.unknown_operational_tables')
        rows, _ = security(source)
        rows['agent_principals'] = credentials(source)
        graph.backup(target)
        counts = {}
        with target:
            for table in sorted(tables - {'sqlite_sequence'}):
                if target.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone():
                    raise StorageError('rehearsal.duplicate_source_table')
                ddl = source.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
                if not ddl.lstrip().upper().startswith('CREATE TABLE'):
                    raise StorageError('rehearsal.unsupported_source_table')
                target.execute(ddl)
                columns = [row[1] for row in source.execute(f'PRAGMA table_info({table})')]
                marks = ','.join('?' for _ in columns)
                target.executemany(f'INSERT INTO {table} VALUES({marks})',
                    [tuple(row[column] for column in columns) for row in rows[table]])
                counts[table] = len(rows[table])
    Path(destination).chmod(0o600)
    return counts


def principal_bindings(catalog, workspace, person, source, replay_path):
    subjects = {row['principal_id'] for row in credentials(source)}
    replay_subjects = set()
    if replay_path is not None:
        from agentos.storage.replay_import import snapshot
        with snapshot(replay_path) as (replay, tables):
            if 'agent_api_scoped_idempotency' in tables:
                replay_subjects = {row[0] for row in replay.execute('SELECT DISTINCT principal_id FROM agent_api_scoped_idempotency')}
    identities = {subject: catalog.principal(workspace, person, provider='legacy-agent-api', subject=subject)
                  for subject in sorted(subjects | replay_subjects)}
    return ({subject: identities[subject] for subject in subjects},
            {subject: identities[subject] for subject in replay_subjects})
