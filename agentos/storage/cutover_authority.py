"""Explicit administration-only activation of selected, verified legacy authority."""

from datetime import datetime
import json
from uuid import UUID, uuid4

from agentos import push
from . import bearer_history, credential_history, security_history, push_history
from .database import Scope, StorageError, require_project
from .graph import GraphStore
from .journal import append, envelopes
from .launch_reservations import epoch

KIND = 'credential.cutover_activated'


def metadata(row):
    result = {key: value for key, value in row.items() if key != 'token_hash'}
    result.update(owner=bool(row.get('owner', 0)), epoch=0, fenced=False)
    for key in ('created_at', 'rotated_at', 'expires_at', 'revoked_at'):
        if result[key] is not None:
            try:
                parsed = datetime.fromisoformat(result[key].replace('Z', '+00:00'))
                if parsed.tzinfo is None:
                    raise ValueError
            except (ValueError, TypeError):
                raise StorageError('storage.cutover_credential_time_invalid') from None
    return result


def select_scope(cursor, scope, project):
    cursor.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                   (str(scope.workspace), str(scope.principal)))
    require_project(cursor, scope, project, write=True)


def activate_push(cursor, scope, project, imported, node_projects):
    row = imported['archive']['row']
    registration = push.validate_registration(row)
    if registration.token_fingerprint != row['token_fingerprint'] or row['platform'] != 'ios':
        raise StorageError('storage.cutover_push_binding_invalid')
    mapped = node_projects.get(row['graph_event_id'])
    if mapped is not None and mapped != str(project):
        raise StorageError('storage.cutover_push_event_mismatch')
    select_scope(cursor, scope, project)
    tx = GraphStore(cursor, scope, project, project_only=True)
    source = tx.get(row['graph_event_id'])
    if (source is None and mapped is not None or source is not None and (
            source.type != 'Event' or source.payload.get('kind') != push.EVENT_KIND
            or source.payload.get('token_fingerprint') != registration.token_fingerprint)):
        raise StorageError('storage.cutover_push_event_mismatch')
    if cursor.execute('SELECT 1 FROM push_registrations WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
            'AND (token_fingerprint=%s OR (device_id=%s AND bundle_id=%s AND environment=%s)) LIMIT 1',
            (scope.workspace, project, scope.principal, registration.token_fingerprint, *registration.identity)).fetchone():
        raise StorageError('storage.cutover_push_target_not_empty')
    node = tx.put_node('Event', {'kind': 'push.device_activated_legacy', 'token_fingerprint': registration.token_fingerprint,
        'platform': 'ios', 'source_position': imported['source_position'], 'source_event_available': source is not None}, {'creator': str(scope.principal)})
    if source is not None:
        tx.put_edge(node.id, source.id, 'derived_from')
    identity = uuid4()
    record = cursor.execute('INSERT INTO push_registrations(workspace_id,project_id,principal_id,id,device_id,bundle_id,environment,'
        'token,token_fingerprint,graph_event_id,registered_at,epoch,version,removed,source_position) '
        'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,false,(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *',
        (scope.workspace, project, scope.principal, identity, *registration.identity, registration.token,
         registration.token_fingerprint, node.id, row['registered_at'], epoch(cursor, scope, project), scope.workspace)).fetchone()
    push_history.record(tx, record, 'device')
    return {'source_position': imported['source_position'], 'project': str(project), 'principal': str(scope.principal),
            'registration_id': str(identity), 'event_id': node.id}


def activate_imported(conn, scope, *, anchor_project, credential_ids, push_mapping, blobs, reason):
    """Preserve selected hashes/metadata and device tokens; never print or rotate secrets.

    push_mapping maps each exact imported fingerprint to (project UUID, principal UUID).
    Original private import archives remain immutable. Other capability domains stay inactive.
    """
    from psycopg.rows import dict_row

    selected, devices = sorted(set(credential_ids)), dict(push_mapping)
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 500
            or any(not isinstance(value, str) for value in selected)
            or any(not isinstance(key, str) or len(value) != 2 or any(not isinstance(item, UUID) for item in value)
                   for key, value in devices.items())):
        raise ValueError('storage.cutover_selection_invalid')
    selection = credential_history.digest({'credential_ids': selected,
        'push_mapping': {key: list(map(str, value)) for key, value in sorted(devices.items())}})
    with conn.transaction():
        conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError('storage.cutover_administration_required')
        with conn.cursor(row_factory=dict_row) as cursor:
            select_scope(cursor, scope, anchor_project)
            if not cursor.execute('SELECT workspace_visibility_complete() AS complete').fetchone()['complete']:
                raise StorageError('storage.cutover_visibility_incomplete')
            credential_history.verify(conn, scope.workspace, blobs)
            security_history.verify(conn, scope.workspace, blobs)
            bearer_history.verify(conn, scope.workspace)
            if not push_history.comparison(conn, scope.workspace)['equal']:
                raise StorageError('storage.cutover_push_history_mismatch')
            prior = list(envelopes(conn, scope.workspace, KIND))
            if prior:
                if len(prior) != 1 or prior[0]['payload']['selection_digest'] != selection:
                    raise StorageError('storage.cutover_already_activated')
                verify(conn, scope.workspace)
                return {'credentials': len(prior[0]['payload']['credentials']), 'push_devices': len(prior[0]['payload']['push']), 'already_activated': True}
            credentials = {row['legacy_principal_id']: row for row in cursor.execute(
                'SELECT * FROM credential_history WHERE workspace_id=%s', (scope.workspace,))}
            pushes = {row['source_key']: row for row in cursor.execute("SELECT * FROM security_history WHERE workspace_id=%s AND source_table='push_devices'",
                (scope.workspace,))}
            if not set(selected) <= credentials.keys() or not devices.keys() <= pushes.keys():
                raise StorageError('storage.cutover_source_missing')
            activated = []
            for legacy in selected:
                source = credentials[legacy]
                identity, row = source['principal_id'], source['archive']['row']
                if bearer_history.current(cursor, scope.workspace, identity) is not None:
                    raise StorageError('storage.cutover_bearer_target_not_empty')
                bearer_history.record(cursor, scope.workspace, identity, None, row['token_hash'], metadata(row),
                    f"activate_legacy:{source['source_position']}")
                activated.append({'source_position': source['source_position'], 'principal': str(identity)})
            graph_import = list(envelopes(conn, scope.workspace, 'graph.imported'))
            if len(graph_import) != 1:
                raise StorageError('storage.cutover_source_missing')
            node_projects = blobs.read_json(graph_import[0]['payload']['manifest_ref'])['node_projects']
            activated_push = [activate_push(cursor, Scope(scope.workspace, principal), project, pushes[fingerprint], node_projects)
                              for fingerprint, (project, principal) in sorted(devices.items())]
            select_scope(cursor, scope, anchor_project)
            append(cursor, scope, anchor_project, stream='legacy:authority-activation', version=0, kind=KIND,
                payload={'selection_digest': selection, 'credentials': activated, 'push': activated_push, 'reason': reason})
        verify(conn, scope.workspace)
        bearer_history.verify(conn, scope.workspace)
        if not push_history.comparison(conn, scope.workspace)['equal']:
            raise StorageError('storage.cutover_push_history_mismatch')
        return {'credentials': len(activated), 'push_devices': len(activated_push), 'already_activated': False}


def verify(conn, workspace):
    receipts = list(envelopes(conn, workspace, KIND))
    if len(receipts) > 1:
        raise StorageError('storage.cutover_receipt_mismatch')
    expected = {}
    for receipt in receipts:
        if receipt['stream'] != 'legacy:authority-activation' or receipt['version'] != 0:
            raise StorageError('storage.cutover_receipt_mismatch')
        for item in receipt['payload']['credentials']:
            row = conn.execute('SELECT archive FROM agentos.credential_history WHERE workspace_id=%s AND source_position=%s AND principal_id=%s',
                (workspace, item['source_position'], item['principal'])).fetchone()
            if row is None:
                raise StorageError('storage.cutover_source_missing')
            expected[item['principal']] = (row[0]['row']['token_hash'], metadata(row[0]['row']), f"activate_legacy:{item['source_position']}")
        for item in receipt['payload']['push']:
            record = conn.execute('SELECT source_position FROM agentos.security_history WHERE workspace_id=%s '
                "AND source_position=%s AND source_table='push_devices'", (workspace, item['source_position'])).fetchone()
            event = conn.execute('SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=%s',
                (workspace, item['project'], item['event_id'])).fetchone()
            if record is None or event is None or json.loads(bytes(event[0])).get('source_position') != item['source_position']:
                raise StorageError('storage.cutover_push_receipt_mismatch')
    rows = conn.execute("SELECT principal_id,archive FROM agentos.bearer_history WHERE workspace_id=%s AND version=0 "
        "AND archive->>'operation' LIKE 'activate_legacy:%%'", (workspace,)).fetchall()
    actual = {str(identity): (body['token_hash'], body['metadata'], body['operation']) for identity, body in rows}
    if actual != expected:
        raise StorageError('storage.cutover_credential_receipt_mismatch')
    return {'equal': True, 'credentials': len(expected), 'push_devices': sum(len(row['payload']['push']) for row in receipts)}
