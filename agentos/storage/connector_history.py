"""Public connector snapshots; pairing evidence and current state commit together."""

import json

from .database import StorageError
from .journal import append
from .process_registry import snapshot


def record(tx, kind, key, identity, evidence_id, epoch, body):
    from psycopg.types.json import Jsonb
    old = get(tx, kind, key)
    version = old['version'] + 1 if old else 0
    value = dict(project_id=str(tx.project), kind=kind, key=key, identity=identity,
                 evidence_id=evidence_id, epoch=epoch, version=version, body=body)
    position = append(tx.conn, tx.scope, tx.project, stream=f"connector:{tx.project}:{kind}:{key}",
                      version=version, kind="connector.recorded", payload=value)
    tx.conn.execute("INSERT INTO connector_records VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT(workspace_id,project_id,kind,key) DO UPDATE SET identity=EXCLUDED.identity,"
        "evidence_id=EXCLUDED.evidence_id,epoch=EXCLUDED.epoch,version=EXCLUDED.version,"
        "body=EXCLUDED.body,source_position=EXCLUDED.source_position",
        (tx.scope.workspace, tx.project, kind, key, identity, evidence_id, epoch, version, Jsonb(body), position))


def get(tx, kind, key):
    return tx.conn.execute("SELECT * FROM connector_records WHERE workspace_id=%s AND project_id=%s AND kind=%s AND key=%s",
                           (tx.scope.workspace, tx.project, kind, key)).fetchone()


def consume(tx, row, timestamp, result):
    record(tx, 'challenge', row['key'], row['identity'], row['evidence_id'], row['epoch'],
           {**row['body'], 'consumed_at': timestamp, 'result': result})


def consume_pending(tx, identity, timestamp, result):
    # There is at most one pending challenge per identity through this store.
    from .query_pages import complete_rows
    rows = list(complete_rows(tx.conn, "SELECT * FROM connector_records WHERE workspace_id=%s AND project_id=%s "
        "AND kind='challenge' AND identity=%s AND body->>'consumed_at' IS NULL",
        (tx.scope.workspace, tx.project, identity)))
    for row in rows:
        consume(tx, row, timestamp, result)


def comparison(conn, workspace):
    from psycopg.rows import dict_row
    history = {}
    with conn.cursor(name="connector_history") as cursor:
        cursor.execute("SELECT position,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind='connector.recorded' ORDER BY position", (workspace,))
        for position, raw in cursor:
            event = json.loads(bytes(raw))
            body = event['payload']
            key = (body['project_id'], body['kind'], body['key'])
            prior = history.get(key)
            if (event['project'] != key[0] or event['version'] != body['version']
                    or body['version'] != (prior['version'] + 1 if prior else 0)
                    or event['stream'] != f"connector:{key[0]}:{key[1]}:{key[2]}"):
                raise StorageError("storage.connector_history_invalid")
            history[key] = {**body, 'source_position': position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {(str(row['project_id']), row['kind'], row['key']):
                  {**snapshot(row), 'source_position': row['source_position']}
                  for row in cursor.execute("SELECT * FROM agentos.connector_records WHERE workspace_id=%s", (workspace,))}
    mismatches = sorted(key for key in history.keys() | actual.keys() if history.get(key) != actual.get(key))
    return dict(equal=not mismatches, rows=len(actual), mismatched_rows=mismatches)
