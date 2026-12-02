"""Private push state is compared to commitment-only journal records."""

import hashlib

from agentos.ids import canonical_json
from .database import StorageError
from .journal import append, envelopes
from .process_registry import snapshot


def binding(row):
    return hashlib.sha256(canonical_json(snapshot(row)).encode()).hexdigest()


def record(tx, row, kind):
    key = str(row['id']) if kind == 'device' else f"{tx.project}:{tx.scope.principal}"
    position = append(tx.conn, tx.scope, tx.project, stream=f'push-{kind}:{key}', version=row['version'],
        kind=f'push.{kind}_changed', payload=dict(key=key, digest=binding(row)))
    if kind == 'device':
        tx.conn.execute('UPDATE push_registrations SET source_position=%s WHERE workspace_id=%s AND id=%s',
                        (position, tx.scope.workspace, row['id']))
    else:
        tx.conn.execute('UPDATE push_summaries SET source_position=%s WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                        (position, tx.scope.workspace, tx.project, tx.scope.principal))


def comparison(conn, workspace):
    from psycopg.rows import dict_row
    counts, mismatches = {}, []
    for kind, table in (('device', 'push_registrations'), ('summary', 'push_summaries')):
        history = {}
        for event in envelopes(conn, workspace, f'push.{kind}_changed'):
            key = event['payload']['key']
            prior = history.get(key)
            if event['stream'] != f'push-{kind}:{key}' or event['version'] != (prior['version'] + 1 if prior else 0):
                raise StorageError('storage.push_history_invalid')
            history[key] = dict(version=event['version'], digest=event['payload']['digest'],
                project=event['project'], principal=event['principal'], position=event['position'])
        with conn.cursor(row_factory=dict_row) as cursor:
            actual = {}
            for row in cursor.execute(f'SELECT * FROM agentos.{table} WHERE workspace_id=%s', (workspace,)):
                key = str(row['id']) if kind == 'device' else f"{row['project_id']}:{row['principal_id']}"
                actual[key] = dict(version=row['version'], digest=binding(row), project=str(row['project_id']),
                    principal=str(row['principal_id']), position=row['source_position'])
        mismatches.extend((kind, key) for key in history.keys() | actual.keys() if history.get(key) != actual.get(key))
        counts[kind] = len(actual)
    return dict(equal=not mismatches, rows=counts, mismatched_rows=sorted(mismatches))
