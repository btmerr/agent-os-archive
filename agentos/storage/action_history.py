"""Action receipts and comparison snapshots never expose nonce or claim digests."""

import hashlib
import json

from .database import StorageError
from .journal import append
from .process_registry import snapshot


def public(row):
    body = snapshot(row)
    # Commit to the private binding without publishing the stored lookup key.
    body['nonce_commitment'] = hashlib.sha256(body.pop('nonce_digest').encode()).hexdigest()
    token = body.pop('claim_token')
    body['claim_commitment'] = hashlib.sha256(token.encode()).hexdigest() if token else None
    return body


def record(tx, row, *, receipt=True):
    from agentos.attention import EFFECT_NOTIFICATION_ACTION_ISSUED, EFFECT_NOTIFICATION_ACTION_CONSUMED
    position = append(tx.conn, tx.scope, tx.project, stream=f"notification-action:{row['id']}",
        version=row['version'], kind='notification.action_changed', payload=public(row))
    tx.conn.execute("UPDATE notification_actions SET source_position=%s WHERE workspace_id=%s AND id=%s",
                    (position, tx.scope.workspace, row['id']))
    if receipt:
        node = tx.put_node('Receipt', dict(effect=EFFECT_NOTIFICATION_ACTION_ISSUED if row['state'] == 'pending'
            else EFFECT_NOTIFICATION_ACTION_CONSUMED, decision=row['decision_id'], choice=row['choice'],
            channel=row['channel'], actor=str(row['principal_id']), at=row['consumed_at'] or row['issued_at'],
            outcome=row['outcome'], expires_at=row['expires_at']), {'creator': 'agentos'})
        tx.put_edge(node.id, row['decision_id'], 'receipt_of')


def settle(tx, row, *, state, outcome, now):
    updated = tx.conn.execute("UPDATE notification_actions SET state=%s,outcome=%s,consumed_at=%s,claim_token=NULL,"
        "version=version+1 WHERE workspace_id=%s AND id=%s AND version=%s RETURNING *",
        (state, outcome, now, tx.scope.workspace, row['id'], row['version'])).fetchone()
    if updated is None:
        raise StorageError('storage.notification_action_changed')
    record(tx, updated)


def comparison(conn, workspace):
    from psycopg.rows import dict_row
    history = {}
    with conn.cursor(name='notification_action_history') as cursor:
        cursor.execute("SELECT position,body FROM agentos.journal WHERE workspace_id=%s "
            "AND kind='notification.action_changed' ORDER BY position", (workspace,))
        for position, raw in cursor:
            event = json.loads(bytes(raw))
            body = event['payload']
            prior = history.get(body['id'])
            if (event['version'] != body['version'] or body['version'] != (prior['version'] + 1 if prior else 0)
                    or event['project'] != body['project_id'] or event['principal'] != body['principal_id']
                    or event['stream'] != f"notification-action:{body['id']}"):
                raise StorageError('storage.notification_action_history_invalid')
            history[body['id']] = {**body, 'source_position': position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {str(row['id']): {**public(row), 'source_position': row['source_position']} for row in
            cursor.execute("SELECT * FROM agentos.notification_actions WHERE workspace_id=%s", (workspace,))}
    mismatch = sorted(key for key in history.keys() | actual.keys() if history.get(key) != actual.get(key))
    return dict(equal=not mismatch, rows=len(actual), mismatched_rows=mismatch)
