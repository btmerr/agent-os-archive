"""Scoped remote-health observations; stale or imported success is not authority."""

from datetime import datetime
import json
import re

from agentos.ids import content_digest
from .database import StorageError, require_project
from .journal import append, envelopes

HEALTH, REGISTRY = 'remote.pool_health', 'remote.registry_observed'
FRESH_SECONDS = 300


def _stream(project, host=None, engine=None):
    return f'remote-health:{project}:' + (content_digest([host, engine]) if host is not None else 'registry')


def _latest(conn, scope, project, stream):
    row = conn.execute('SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s '
        'ORDER BY version DESC LIMIT 1', (scope.workspace, project, stream)).fetchone()
    return json.loads(bytes(row['body'])) if row else None


def _record(tx, kind, stream, payload):
    previous = _latest(tx.conn, tx.scope, tx.project, stream)
    return append(tx.conn, tx.scope, tx.project, stream=stream,
        version=previous['version'] + 1 if previous else 0, kind=kind, payload=payload)


def activate(graph, identity):
    if identity is not None and (not isinstance(identity, str) or not identity):
        raise ValueError('storage.remote_registry_invalid')
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        previous = _latest(conn, graph.scope, graph.project, _stream(graph.project))
        if previous and previous['payload']['registry_identity'] == identity:
            return
        if getattr(conn, '_agentos_read_snapshot', False):
            # The placement scorer runs inside admission's read snapshot, where
            # a write is forbidden. The activation record is bookkeeping for
            # health resets; parking checks key on the identity the caller
            # already holds. Recording waits for the next writable caller;
            # raising here silently made every remote host ineligible on the
            # native store (2026-09-15: "owner Mac setup required" with a
            # reachable, unparked jamburgr).
            return
    with graph.transaction() as tx:
        stream = _stream(tx.project)
        previous = _latest(tx.conn, tx.scope, tx.project, stream)
        if previous and previous['payload']['registry_identity'] == identity:
            return
        _record(tx, REGISTRY, stream, {'registry_identity': identity, 'reset': previous is not None})


def _read(tx, host, engine, identity):
    raw = tx.conn.execute("WITH registry AS (SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s ORDER BY version DESC LIMIT 1), health AS (SELECT body FROM journal "
        "WHERE workspace_id=%s AND project_id=%s AND stream=%s ORDER BY version DESC LIMIT 1), "
        "reset AS (SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND convert_from(body,'UTF8')::jsonb #> '{payload,reset}'='true'::jsonb) "
        "SELECT r.body AS registry,h.body AS health,reset.position,clock_timestamp() AS now "
        "FROM (VALUES(1)) seed(x) LEFT JOIN registry r ON true LEFT JOIN health h ON true CROSS JOIN reset",
        (tx.scope.workspace, tx.project, _stream(tx.project), tx.scope.workspace, tx.project,
         _stream(tx.project, host, engine), tx.scope.workspace, tx.project, _stream(tx.project))).fetchone()
    registry = json.loads(bytes(raw['registry'])) if raw['registry'] else None
    if identity is None or registry and registry['payload']['registry_identity'] != identity:
        return None
    row = json.loads(bytes(raw['health'])) if raw['health'] else None
    if row is None or row['payload']['registry_identity'] != identity:
        return None
    reset = raw['position']
    if reset is not None and row['position'] < reset:
        return None
    payload = dict(row['payload'])
    at = datetime.fromisoformat(payload['updated_at'])
    payload['stale'] = payload['imported'] or not 0 <= (raw['now'] - at).total_seconds() <= FRESH_SECONDS
    if payload['imported']:
        payload.pop('canary_signature', None)
    if payload['stale'] and not payload['parked']:
        payload['failure_count'] = 0
    return payload


def read(graph, host, engine, identity):
    from .graph import GraphStore
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return _read(GraphStore(conn, graph.scope, graph.project, project_only=True), host, engine, identity)


def status(graph):
    """Bounded current parking evidence; no host probe or success claim."""
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute("WITH registry AS (SELECT convert_from(body,'UTF8')::jsonb AS body FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND stream=%s ORDER BY version DESC LIMIT 1), "
            "health AS (SELECT DISTINCT ON(stream) convert_from(body,'UTF8')::jsonb AS body FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND kind=%s ORDER BY stream,version DESC), "
            "reset AS (SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND convert_from(body,'UTF8')::jsonb #> '{payload,reset}'='true'::jsonb) "
            "SELECT registry.body #>> '{payload,registry_identity}' AS identity,health.body->'payload' AS pool "
            "FROM registry CROSS JOIN reset LEFT JOIN health ON health.body #> '{payload,parked}'='true'::jsonb "
            "AND health.body #>> '{payload,registry_identity}'=registry.body #>> '{payload,registry_identity}' "
            "AND (reset.position IS NULL OR (health.body->>'position')::bigint>reset.position) "
            "ORDER BY health.body #>> '{payload,host}',health.body #>> '{payload,engine}' LIMIT 51",
            (graph.scope.workspace, graph.project, _stream(graph.project), graph.scope.workspace, graph.project, HEALTH,
             graph.scope.workspace, graph.project, _stream(graph.project))).fetchall()
    if not rows or rows[0]['identity'] is None:
        return {'status': 'unknown', 'parked_count': None, 'parked_pools': None, 'positive_health_verified': False}
    pools = [row['pool'] for row in rows if row['pool'] is not None]
    return {'status': 'observed', 'parked_count': len(pools) if len(pools) <= 50 else None,
        'parked_pools': [{key: pool[key] for key in ('host', 'engine', 'reason', 'updated_at', 'imported')} for pool in pools[:50]],
        'truncated': len(pools) > 50, 'positive_health_verified': False}


def pool_summary(graph):
    """(pools observed, pools parked, newest update as epoch seconds or None)
    under the current registry identity, for the monitor inventory."""
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        row = conn.execute("WITH registry AS (SELECT convert_from(body,'UTF8')::jsonb AS body FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND stream=%s ORDER BY version DESC LIMIT 1), "
            "health AS (SELECT DISTINCT ON(stream) convert_from(body,'UTF8')::jsonb AS body FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND kind=%s ORDER BY stream,version DESC), "
            "reset AS (SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND convert_from(body,'UTF8')::jsonb #> '{payload,reset}'='true'::jsonb) "
            "SELECT count(health.body) AS total, "
            "count(health.body) FILTER (WHERE health.body #> '{payload,parked}'='true'::jsonb) AS parked, "
            "extract(epoch FROM max((health.body #>> '{payload,updated_at}')::timestamptz)) AS updated "
            "FROM registry CROSS JOIN reset JOIN health "
            "ON health.body #>> '{payload,registry_identity}'=registry.body #>> '{payload,registry_identity}' "
            "AND (reset.position IS NULL OR (health.body->>'position')::bigint>reset.position)",
            (graph.scope.workspace, graph.project, _stream(graph.project), graph.scope.workspace, graph.project, HEALTH,
             graph.scope.workspace, graph.project, _stream(graph.project))).fetchone()
    updated = row['updated']
    return int(row['total']), int(row['parked']), float(updated) if updated is not None else None


def observe(graph, host, engine, identity, *, reason, limit, success=False, auth=False, force=False,
            canary_signature=None):
    if (any(not isinstance(value, str) or not value for value in (host, engine, identity))
            or type(limit) is not int or not 1 <= limit <= 100 or not isinstance(reason, str) or len(reason) > 300):
        raise ValueError('storage.remote_health_invalid')
    force = force or auth
    with graph.transaction() as tx:
        registry = _latest(tx.conn, tx.scope, tx.project, _stream(tx.project))
        if registry is None or registry['payload']['registry_identity'] != identity:
            return False
        previous = _read(tx, host, engine, identity)
        force = force or bool(canary_signature and previous
                              and previous.get('canary_signature') == canary_signature)
        if previous and previous['parked']:
            return force
        if success and previous is None:
            return False
        count = 0 if success else limit if force else min(limit, (previous['failure_count'] if previous else 0) + 1)
        now = tx.conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        body = dict(host=host, engine=engine, registry_identity=identity, failure_count=count,
            reason='' if success else reason, parked=count >= limit, updated_at=now.isoformat(), imported=False)
        signature = canary_signature or (previous or {}).get('canary_signature')
        if signature is not None and not success:
            body['canary_signature'] = signature
        validated({key: value for key, value in body.items() if key != 'imported'})
        _record(tx, HEALTH, _stream(tx.project, host, engine), body)
        return body['parked']


def release(graph, host, engine, identity):
    """Explicit requalification of one pair under the current registry identity."""
    if any(not isinstance(value, str) or not value for value in (host, engine, identity)):
        raise ValueError('storage.remote_health_invalid')
    with graph.transaction() as tx:
        registry = _latest(tx.conn, tx.scope, tx.project, _stream(tx.project))
        if registry is None or registry['payload']['registry_identity'] != identity:
            return False
        now = tx.conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        body = dict(host=host, engine=engine,
            registry_identity=identity, failure_count=0, reason='', parked=False,
            updated_at=now.isoformat(), imported=False)
        validated({key: value for key, value in body.items() if key != 'imported'})
        _record(tx, HEALTH, _stream(tx.project, host, engine), body)
        return True


def validated(row):
    expected = {'host', 'engine', 'registry_identity', 'failure_count', 'reason', 'parked', 'updated_at'}
    if (set(row) - {'canary_signature'} != expected
            or any(not isinstance(row[key], str) or not row[key] for key in ('host', 'engine', 'registry_identity'))
            or type(row['failure_count']) is not int or row['failure_count'] < 0
            or type(row['parked']) not in (bool, int) or row['parked'] not in (False, True)
            or not isinstance(row['reason'], str) or not isinstance(row['updated_at'], str)):
        raise StorageError('storage.remote_health_row_invalid')
    if ('canary_signature' in row and (not isinstance(row['canary_signature'], str)
            or re.fullmatch(r'sha256:[0-9a-f]{64}', row['canary_signature']) is None)):
        raise StorageError('storage.remote_health_row_invalid')
    try:
        at = datetime.fromisoformat(row['updated_at'])
    except ValueError as exc:
        raise StorageError('storage.remote_health_time_invalid') from exc
    if at.tzinfo is None:
        raise StorageError('storage.remote_health_time_invalid')
    return {**row, 'parked': bool(row['parked'])}


def verify(conn, workspace, blobs):
    from agentos.runner.remote import redact_secret_material
    versions, references, rows, imported, parks = {}, 0, 0, 0, 0
    for kind in (REGISTRY, HEALTH):
        for event in envelopes(conn, workspace, kind):
            body = event['payload']
            if kind == HEALTH:
                if (type(body.get('imported')) is not bool
                        or ('legacy_ref' in body) != body['imported']
                        or body['imported'] and 'canary_signature' in body):
                    raise StorageError('storage.remote_health_history_invalid')
                row = validated({key: value for key, value in body.items() if key not in ('imported', 'legacy_ref')})
                stream = _stream(event['project'], row['host'], row['engine'])
                if body['imported']:
                    archive = blobs.read_json(body['legacy_ref'])
                    retained = validated(archive['row'])
                    retained['reason'] = redact_secret_material(retained['reason'])[:300]
                    if (set(archive) != {'schema', 'project', 'row'} or archive['schema'] != 'agentos.legacy-remote-health.v1'
                            or archive['project'] != event['project'] or row != retained or event['version'] != 0):
                        raise StorageError('storage.remote_health_archive_mismatch')
                    references += 1
                    imported += 1
                    parks += row['parked']
                rows += 1
            else:
                if (set(body) != {'registry_identity', 'reset'} or type(body['reset']) is not bool
                        or body['registry_identity'] is not None and (
                            not isinstance(body['registry_identity'], str) or not body['registry_identity'])):
                    raise StorageError('storage.remote_registry_history_invalid')
                stream = _stream(event['project'])
            if event['stream'] != stream or event['version'] != versions.get(stream, -1) + 1:
                raise StorageError('storage.remote_health_history_invalid')
            versions[stream] = event['version']
    receipts = list(envelopes(conn, workspace, 'remote.health_imported'))
    if imported or receipts:
        graphs = list(envelopes(conn, workspace, 'graph.imported'))
        if len(receipts) != 1 or len(graphs) != 1:
            raise StorageError('storage.remote_health_import_incomplete')
        reference = graphs[0]['payload']['manifest_ref']
        if receipts[0]['payload'] != {'rows': imported, 'graph_manifest_ref': reference,
                'positive_observations_expired': True, 'parked_rows_retained': parks}:
            raise StorageError('storage.remote_health_import_mismatch')
        blobs.read(reference)
        references += 1
    return {'equal': True, 'observations': rows, 'references_verified': references}
