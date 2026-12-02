"""Reconstruct effect authority from intent, claim, lease and outcome facts."""

from datetime import datetime, timezone
import json
from uuid import UUID, uuid5

from .database import StorageError
from .job_history import plain
from .journal import append


def record_renewal(conn, scope, project, row):
    # A renewal preserves the claim version used by receipt bindings. Its own
    # stream versions the changing lease without pretending it is another claim.
    stream = f"effect-lease:{row['id']}"
    version = conn.execute('SELECT coalesce(max(version),-1)+1 AS version FROM journal '
        'WHERE workspace_id=%s AND stream=%s', (scope.workspace, stream)).fetchone()['version']
    append(conn, scope, project, stream=stream, version=version, kind='effect.renewed', payload={
        'effect_id': str(row['id']), 'effect_version': row['version'],
        'claim_token': str(row['claim_token']), 'lease_until': row['lease_until'].isoformat()})


def _timestamp(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError('lease timestamp requires a timezone')
    return at.astimezone(timezone.utc).isoformat()


def _intents(expected, workspace, event):
    body = event['payload']
    intents = body['effect_intents']
    if len(intents) != len(body['effects']):
        raise StorageError('storage.effect_intents_invalid')
    for ordinal, intent in enumerate(intents):
        identity = str(uuid5(workspace, f"effect:{body['mission_id']}:{body['version']}:{ordinal}"))
        if (intent != {'id': identity, 'ordinal': ordinal, 'effect': body['effects'][ordinal]}
                or identity in expected or body['project_id'] != event['project']):
            raise StorageError('storage.effect_intents_invalid')
        expected[identity] = {'workspace_id': str(workspace), 'id': identity, 'project_id': event['project'],
            'mission_id': body['mission_id'], 'source_position': event['position'],
            'ordinal': ordinal, 'effect': intent['effect'], 'state': 'pending', 'claim_token': None,
            'lease_until': None, 'attempts': 0, 'receipt_id': None, 'version': 0}


def _change(expected, lease_versions, event):
    body, kind = event['payload'], event['kind']
    identity = str(UUID(body['effect_id']))
    prior = expected.get(identity)
    if prior is None or event['project'] != prior['project_id']:
        raise StorageError('storage.effect_history_identity_mismatch')
    if kind == 'effect.renewed':
        if (event['stream'] != f'effect-lease:{identity}'
                or event['version'] != lease_versions.get(identity, -1) + 1
                or body['effect_version'] != prior['version'] or prior['state'] != 'claimed'
                or body['claim_token'] != prior['claim_token']):
            raise StorageError('storage.effect_lease_history_invalid')
        lease_versions[identity] = event['version']
        prior['lease_until'] = _timestamp(body['lease_until'])
        return
    if event['stream'] != f'effect:{identity}' or event['version'] != prior['version'] + 1:
        raise StorageError('storage.effect_history_version_gap')
    if kind == 'effect.claimed':
        if prior['state'] != 'pending' or body['mission_id'] != prior['mission_id']:
            raise StorageError('storage.effect_claim_history_invalid')
        prior.update(state='claimed', claim_token=str(UUID(body['claim_token'])),
                     attempts=prior['attempts'] + 1, lease_until=_timestamp(body['lease_until']))
    elif kind in ('effect.delivered', 'effect.ambiguous'):
        if 'receipt_id' in body:
            if (prior['state'] != 'claimed' or body['claim_token'] != prior['claim_token']
                    or not isinstance(body['receipt_id'], str) or not body['receipt_id']
                    or not isinstance(body['observation'], dict) or not body['observation']):
                raise StorageError('storage.effect_outcome_history_invalid')
            prior['receipt_id'] = body['receipt_id']
        elif kind != 'effect.ambiguous':
            raise StorageError('storage.effect_outcome_history_invalid')
        elif 'reason' in body:
            if (prior['state'] not in ('pending', 'claimed')
                    or body.get('prior_state', 'claimed') != prior['state']
                    or not isinstance(body['reason'], str) or not body['reason'].strip()):
                raise StorageError('storage.effect_fence_history_invalid')
            prior['claim_token'] = None
        elif prior['state'] != 'claimed' or body['mission_id'] != prior['mission_id']:
            raise StorageError('storage.effect_expiry_history_invalid')
        prior['state'] = kind.removeprefix('effect.')
    else:
        raise StorageError('storage.effect_history_kind_unknown')
    prior['version'] = event['version']


def verify_current(conn, scope, project, row):
    """Reconstruct one native intent before a derived-cache reconciliation."""
    record = conn.execute('SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND position=%s',
        (scope.workspace, project, row['source_position'])).fetchone()
    if record is None:
        raise StorageError('storage.effect_history_identity_mismatch')
    event = json.loads(bytes(record['body']))
    if event['kind'] != 'mission.transitioned':
        raise StorageError('storage.effect_reconciliation_native_intent_required')
    expected, leases = {}, {}
    _intents(expected, scope.workspace, event)
    identity = str(row['id'])
    if identity not in expected:
        raise StorageError('storage.effect_history_identity_mismatch')
    history = conn.execute('SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s '
        'AND stream IN (%s,%s) ORDER BY position',
        (scope.workspace, project, 'effect:' + identity, 'effect-lease:' + identity)).fetchall()
    for item in history:
        _change(expected, leases, json.loads(bytes(item['body'])))
    if expected[identity] != plain(row):
        raise StorageError('storage.effect_history_row_mismatch')
    return event['payload']


def comparison(conn, workspace):
    """Caller owns a stable administration snapshot; no effects are executed."""
    from psycopg.rows import dict_row

    expected, lease_versions, imported = {}, {}, set()
    with conn.cursor(name='effect_history_replay') as cursor:
        cursor.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s "
            "AND (kind='mission.transitioned' OR kind LIKE 'effect.%%') ORDER BY position", (workspace,))
        for (raw,) in cursor:
            event = json.loads(bytes(raw))
            try:
                if event['kind'] == 'mission.transitioned':
                    _intents(expected, workspace, event)
                elif event['kind'] == 'effect.baseline':
                    row = event['payload']['current']
                    identity = str(UUID(row['id']))
                    if (identity in expected or event['stream'] != f'effect:{identity}' or event['version'] != 0
                            or row['version'] != 0 or row['project_id'] != event['project']):
                        raise StorageError('storage.effect_baseline_invalid')
                    expected[identity] = {**row, 'workspace_id': str(workspace), 'source_position': event['position']}
                    imported.add(identity)
                else:
                    _change(expected, lease_versions, event)
            except (KeyError, TypeError, ValueError) as exc:
                raise StorageError('storage.effect_history_invalid') from exc
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {str(row['id']): plain(row) for row in cursor.execute(
            'SELECT * FROM agentos.effects WHERE workspace_id=%s', (workspace,))}
    different = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {'equal': not different, 'current_rows': len(actual), 'native_rows': len(expected) - len(imported),
            'imported_rows': len(imported), 'mismatched_rows': different}
