"""Installation security history and workspace references in one transaction."""

import hashlib
import json
from datetime import timezone
from uuid import uuid4

from agentos.ids import canonical_json, content_digest
from .journal import _append
from . import governance_rows as state
from . import governance_auth_audit as auth_audit

OPERATIONS = frozenset({'schema.install', 'account.stage', 'account.link', 'account.suspend', 'principal.stage',
                        'group.create', 'group.member_add', 'role.define', 'role.bind', 'restore.fence',
                        'credential.stage', 'credential.revoke', 'schema.auth_upgrade','schema.owner_upgrade',
                        'owner.prepare','owner.ready','owner.link_renew','owner.recover'})


def append(cursor, control, *, operation, target, workspace=None, before=None, after=None, captures=(), authentication=None):
    """Caller holds installation head, then optional workspace head, until commit.

    Only the explicit host bootstrap administrator calls this initial adapter.
    The recorded actor is a service identity, never a claimed human approver.
    Sensitive values and profile data stay out of the immutable event body.
    """
    is_auth = type(operation) is str and operation in auth_audit.OPERATIONS
    if type(operation) is not str or (operation not in OPERATIONS and not is_auth):
        raise ValueError('governance.unknown_audit_operation')
    if is_auth:
        auth_audit.validate(authentication)
    elif authentication is not None:
        raise ValueError('governance.invalid_auth_audit')
    from psycopg.types.json import Jsonb
    changes = state.changes(cursor, captures)
    if not changes and operation != 'auth.denied':
        raise ValueError('governance.state_changes_required')
    for change in changes:
        prior = cursor.execute('SELECT body FROM agentos.installation_security_journal WHERE changes @> %s '
                               'ORDER BY position DESC LIMIT 1',
                               (Jsonb([{'table': change['table'], 'key': change['key']}]),)).fetchone()
        expected = None
        if prior:
            expected = next(c['after'] for c in json.loads(bytes(prior['body']))['changes']
                            if c['table'] == change['table'] and c['key'] == change['key'])
        if expected != change['before']:
            raise ValueError('governance.unrecorded_state')
    head = cursor.execute('SELECT position,hash FROM agentos.installation_security_head '
                          'WHERE singleton FOR UPDATE').fetchone()
    position = head['position'] + 1
    event_id = uuid4()
    now = cursor.execute('SELECT clock_timestamp() AS now,session_user AS recorder').fetchone()
    body = dict(schema=auth_audit.SCHEMA if is_auth else 'agentos.governance.catalog_change.v2', installation_id=str(control['installation_id']),
                position=position, id=str(event_id), actor=str(control['bootstrap_actor']),
                actor_kind='service', actor_source='authentication-service' if is_auth else 'installation-bootstrap', database_actor=now['recorder'],
                operation=operation, target=str(target), workspace_id=str(workspace) if workspace else None,
                before_digest=content_digest(before) if before is not None else None,
                after_digest=content_digest(after) if after is not None else None,
                recorded_at=now['now'].astimezone(timezone.utc).isoformat(), changes=changes)
    if is_auth:
        body['authentication'] = authentication
    encoded = canonical_json(body).encode('utf-8')
    digest = hashlib.sha256(head['hash'].encode('ascii') + encoded).hexdigest()
    cursor.execute('INSERT INTO agentos.installation_security_journal(position,id,actor,body,hash,recorded_at,changes) '
                   'VALUES(%s,%s,%s,%s,%s,%s,%s)',
                   (position, event_id, control['bootstrap_actor'], encoded, digest, now['now'], Jsonb(changes)))
    cursor.execute('UPDATE agentos.installation_security_head SET position=%s,hash=%s WHERE singleton',
                   (position, digest))
    if workspace is not None:
        _append(cursor, workspace, None, None, stream='governance:installation', version=position,
                kind='governance.catalog_reference', payload=dict(installation_event=str(event_id),
                    installation_position=position, installation_hash=digest, operation=operation))
    return {'id': str(event_id), 'position': position, 'hash': digest}


def verified_events(conn, control):
    """Stream committed transitions. Caller owns a consistent transaction."""
    from psycopg.rows import dict_row
    previous, expected = '', 1
    with conn.cursor(name='governance_events', row_factory=dict_row) as reader:
        reader.execute('SELECT * FROM agentos.installation_security_journal ORDER BY position')
        for row in reader:
            body = json.loads(bytes(row['body']))
            digest = hashlib.sha256(previous.encode('ascii') + bytes(row['body'])).hexdigest()
            if not valid_event(body, row, control, expected, digest):
                raise ValueError('governance.journal_mismatch')
            previous, expected = digest, expected + 1
            yield body, digest
    with conn.cursor(row_factory=dict_row) as cursor:
        head = cursor.execute('SELECT position,hash FROM agentos.installation_security_head WHERE singleton').fetchone()
        if head != {'position': expected - 1, 'hash': previous}:
            raise ValueError('governance.journal_head_mismatch')


def valid_event(body, row, control, expected, digest):
    if type(body) is not dict or type(body.get('position')) is not int:
        return False
    is_auth = body.get('schema') == auth_audit.SCHEMA
    if is_auth:
        try:
            auth_audit.validate(body.get('authentication'))
        except (ValueError,TypeError,KeyError):
            return False
    return (body.get('schema') == (auth_audit.SCHEMA if is_auth else 'agentos.governance.catalog_change.v2')
            and type(body.get('operation')) is str and body['operation'] in (auth_audit.OPERATIONS if is_auth else OPERATIONS)
            and type(body.get('changes')) is list and (body['changes'] or (is_auth and body['operation']=='auth.denied'))
            and body.get('actor_kind') == 'service' and body.get('actor_source') == ('authentication-service' if is_auth else 'installation-bootstrap')
            and body.get('installation_id') == str(control['installation_id'])
            and body.get('actor') == str(control['bootstrap_actor']) == str(row['actor'])
            and body.get('position') == row['position'] == expected
            and body.get('id') == str(row['id']) and body.get('changes') == row['changes']
            and body.get('recorded_at') == row['recorded_at'].astimezone(timezone.utc).isoformat()
            and digest == row['hash'])


def verify(cursor):
    """Check history bytes only; full state recovery uses governance_recovery."""
    with cursor.connection.transaction():
        control = cursor.execute('SELECT * FROM agentos.governance_control WHERE singleton').fetchone()
        count, digest = 0, ''
        for body, digest in verified_events(cursor.connection, control):
            count += 1
        return dict(entries=count, hash=digest)
