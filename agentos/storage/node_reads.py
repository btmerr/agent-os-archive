"""Project-scoped graph predicates applied before bounded materialization."""

import json
import logging
from agentos.graph import GraphError, NODE_TYPES, _node
from .database import StorageError
from .graph import NODE_COLUMNS
from .query_documents import available, equality_clauses, read_scope, scoped_clauses

_log = logging.getLogger(__name__)


def publication_positions(graph, identities):
    """Actual publication order, independent of preallocated or backdated IDs."""
    identities = list(dict.fromkeys(identities))
    if not identities:
        return {}
    if hasattr(graph, 'database'):
        with read_scope(graph) as conn:
            rows = conn.execute('SELECT id,source_order AS position FROM graph_nodes '
                'WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
                (graph.scope.workspace, graph.project, identities)).fetchall()
    else:
        with graph.lock:
            rows = graph.operational().execute('SELECT id,rowid AS position FROM nodes '
                'WHERE id IN (SELECT value FROM json_each(?))', (json.dumps(identities),)).fetchall()
    return {row['id']: row['position'] for row in rows}


def links_precede_node(graph, edges, node):
    """Native journal order proves that authority links existed at the witness."""
    if not hasattr(graph, 'database'):
        return all(edge.created_at <= node.created_at for edge in edges)
    streams = {f'edge:{edge.id}' for edge in edges} | {f'node:{node.id}'}
    with read_scope(graph) as conn:
        positions = {row['stream']: row['position'] for row in conn.execute(
            'SELECT stream,position FROM journal WHERE workspace_id=%s AND project_id=%s '
            'AND version=0 AND stream=ANY(%s)', (graph.scope.workspace, graph.project, list(streams))).fetchall()}
    return (positions.keys() == streams and all(positions[f'edge:{edge.id}'] < positions[f'node:{node.id}']
                                               for edge in edges))


LARGE_DECISION_BACKLOG = 200


def decision_candidates(graph):
    """Every unanswered, option-bearing Decision, newest first, in one statement.

    There is no age window: an old unanswered card stays in Needs you however
    many newer Decisions follow it. The answer, option and ceiling_amendment
    checks run in SQL, so option-less history rows are never decoded. A
    backlog above LARGE_DECISION_BACKLOG cards is logged, never truncated.
    """
    with read_scope(graph) as conn:
        # Unanswered Decisions first, from indexes alone, then the option
        # checks on those few rows. With the checks in the same scan,
        # PostgreSQL decompressed every Decision's document before the answer
        # test: 6,567 rows for 2 unanswered, 655 ms against 98 ms on the live
        # core (2026-11-25). OFFSET 0 keeps the lookup per unanswered id.
        rows = conn.execute("WITH unanswered AS MATERIALIZED (SELECT d.id FROM graph_nodes d "
            "WHERE d.workspace_id=%s AND d.project_id=%s AND d.type='Decision' "
            "AND NOT EXISTS (SELECT 1 FROM graph_edges e JOIN graph_nodes answer "
            "ON answer.workspace_id=e.workspace_id AND answer.project_id=e.project_id AND answer.id=e.src "
            "WHERE e.workspace_id=d.workspace_id AND e.project_id=d.project_id "
            "AND e.dst=d.id AND e.type='answers' AND e.kind='asserted')) "
            f"SELECT n.* FROM unanswered u CROSS JOIN LATERAL (SELECT {NODE_COLUMNS} FROM graph_nodes d "
            "WHERE d.workspace_id=%s AND d.project_id=%s AND d.id=u.id AND d.type='Decision' "
            "AND (d.query_payload IS NULL OR ("
            "d.query_payload->>'kind' IS DISTINCT FROM 'ceiling_amendment' AND EXISTS ("
            "SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.query_payload->'options')='array' "
            "THEN d.query_payload->'options' ELSE '[]'::jsonb END) option "
            "WHERE jsonb_typeof(option)='string' AND option #>> '{}' <> ''))) OFFSET 0) n ORDER BY n.id DESC",
            (graph.scope.workspace, graph.project, graph.scope.workspace, graph.project)).fetchall()
        # The service retains exact Python whitespace/options checks, answer
        # and mission-state resolution. Exceptional JSON stays fail-closed.
        candidates = [_node(row) for row in rows]
    if len(candidates) > LARGE_DECISION_BACKLOG:
        _log.warning('storage.decision_backlog_large count=%s limit=%s',
                     len(candidates), LARGE_DECISION_BACKLOG)
    return candidates


def latest_canaries(graph):
    """Seek the latest Event for each engine the canary decoder accepts."""
    from agentos.engine_health import CANARY_ENGINE_IDS

    return _latest_groups(graph, 'engine.canary', 'engine', sorted(CANARY_ENGINE_IDS))


def _latest_groups(graph, kind, field, groups):
    with read_scope(graph) as conn:
        indexed = available(conn, graph.scope, graph.project, 'Event')
        document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
        narrowing = (f"AND query_kind=md5(%s) "
                     f"AND query_{field}=md5(group_key) " if indexed else '')
        rows = conn.execute("SELECT n.* FROM unnest(%s::text[]) group_key CROSS JOIN LATERAL ("
            f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
            + narrowing + f"AND {document}->>'kind'=%s AND {document}->>'{field}'=group_key "
            "ORDER BY id DESC LIMIT 1) n ORDER BY group_key",
            (groups, graph.scope.workspace, graph.project, *([kind] if indexed else []), kind)).fetchall()
        return [_node(row) for row in rows]


def latest_policy_changes(graph):
    """One latest Event per registered key, independent of history length."""
    from agentos.policy import EVENT_KIND, REGISTRY

    return _latest_groups(graph, EVENT_KIND, 'key', list(REGISTRY))


def validate_selection(node_type, payload, provenance, kind_prefix, before):
    if node_type not in NODE_TYPES:
        raise GraphError('graph.unknown_node_type', node_type)
    if before is not None and (not isinstance(before, str) or not before):
        raise ValueError('storage.invalid_node_cursor')
    for values in (payload, provenance):
        for key in values or {}:
            if not isinstance(key, str) or any(not part or not part.replace('_', 'a').isalnum() for part in key.split('.')):
                raise GraphError('graph.event_filter_invalid', key)
    if kind_prefix is not None and (not isinstance(kind_prefix, str) or not kind_prefix):
        raise GraphError('graph.event_filter_invalid')


def iter_select(graph, node_type, *, payload=None, provenance=None, tags=(), kinds=None,
                kind_prefix=None, newest_first=True, insertion_order=False, before=None, page_size=None):
    """Iterate a finite set of immutable nodes through bounded native pages."""
    from .node_scans import scan
    return scan(graph, node_type, payload=payload, provenance=provenance, tags=tags,
                kinds=kinds, kind_prefix=kind_prefix, newest_first=newest_first,
                insertion_order=insertion_order, before=before, page_size=page_size)


def select(graph, node_type, *, payload=None, provenance=None, tags=(), kinds=None,
           kind_prefix=None, limit=100, newest_first=True, insertion_order=False, before=None):
    validate_selection(node_type, payload, provenance, kind_prefix, before)
    if type(limit) is not int or limit < 1:
        raise ValueError('storage.invalid_page_size')
    if hasattr(graph, 'select_nodes'):
        # An in-memory graph (agentos.memory_graph) filters its own rows.
        return graph.select_nodes(node_type, payload=payload, provenance=provenance, tags=tags,
                                  kinds=kinds, kind_prefix=kind_prefix, limit=limit,
                                  newest_first=newest_first, insertion_order=insertion_order,
                                  before=before)
    if not hasattr(graph, 'database'):
        return _legacy(graph, node_type, payload, provenance, tags, kinds, kind_prefix,
                       limit, newest_first, insertion_order, before)
    with read_scope(graph) as conn:
        indexed = available(conn, graph.scope, graph.project, node_type)
        query, params = _select_query(graph, node_type, payload, provenance, tags, kinds, kind_prefix,
                                      limit, newest_first, insertion_order, before, indexed)
        rows = conn.execute(query, params).fetchall()
        if len(rows) > min(limit, 10000):
            raise StorageError('storage.graph_materialization_limit')
        return [_node(row) for row in rows]


def _select_query(graph, node_type, payload, provenance, tags, kinds, kind_prefix,
                  limit, newest_first, insertion_order, before, indexed):
    from psycopg.types.json import Jsonb
    bound = min(limit, 10000)
    clauses = ['workspace_id=%s', 'project_id=%s', 'type=%s']
    params = [graph.scope.workspace, graph.project, node_type]
    if indexed:
        equality_clauses(payload, clauses, params)
        scoped_clauses(node_type, payload, clauses, params)
    for column, values in (('payload', payload), ('provenance', provenance)):
        document = 'query_' + column if indexed else f"convert_from({column},'UTF8')::jsonb"
        for key, value in (values or {}).items():
            path = key.split('.')
            # JSON null and missing both match the legacy NULL-safe key lookup.
            expression = f"jsonb_extract_path({document},VARIADIC %s::text[])"
            clauses.append(f"NULLIF({expression},'null'::jsonb) IS NOT DISTINCT FROM %s::jsonb")
            params.extend((path, Jsonb(value) if value is not None else None))
    document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
    if tags:
        clauses.append(f"{document}->'tags' @> %s::jsonb")
        params.append(Jsonb(list(tags)))
    if kinds is not None:
        kinds = list(kinds)
        if indexed and len(set(kinds)) == 1:
            # Equality lets graph_event_kind_order return the kind in order.
            clauses.append("query_kind=md5(%s)")
            params.append(next(iter(kinds)))
        elif indexed:
            clauses.append("query_kind=ANY(ARRAY(SELECT md5(k) FROM unnest(%s::text[]) k))")
            params.append(list(kinds))
        clauses.append(f"{document}->>'kind'=ANY(%s)")
        params.append(list(kinds))
    if kind_prefix is not None:
        clauses.append(f"starts_with({document}->>'kind',%s)")
        params.append(kind_prefix)
    if before is not None:
        clauses.append('id<%s')
        params.append(before)
    order = ('source_order' if insertion_order else 'id') + (' DESC' if newest_first else ' ASC')
    return (f'SELECT {NODE_COLUMNS} FROM graph_nodes WHERE ' + ' AND '.join(clauses)
            + f' ORDER BY {order} LIMIT %s', (*params, bound + (limit > bound)))


def _legacy(graph, node_type, payload, provenance, tags, kinds, prefix, limit, newest, insertion, before):
    """Keep SQLite callers on their existing read connection during adoption."""
    import json

    clauses, params = ['type=?'], [node_type]
    for column, values in (('payload', payload), ('provenance', provenance)):
        for key, value in (values or {}).items():
            clauses.append(f'json_extract({column},?) IS json_extract(?,\'$\')')
            params.extend(('$.' + key, json.dumps(value)))
    for tag in tags:
        clauses.append("EXISTS (SELECT 1 FROM json_each(payload,'$.tags') WHERE value=?)")
        params.append(tag)
    if kinds is not None:
        clauses.append("json_extract(payload,'$.kind') IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(list(kinds)))
    if prefix is not None:
        clauses.append("substr(json_extract(payload,'$.kind'),1,?)=?")
        params.extend((len(prefix), prefix))
    if before is not None:
        clauses.append('id<?')
        params.append(before)
    order = ('rowid' if insertion else 'id') + (' DESC' if newest else ' ASC')
    with graph.lock:
        rows = graph.operational().execute('SELECT * FROM nodes WHERE ' + ' AND '.join(clauses)
            + f' ORDER BY {order} LIMIT ?', (*params, limit)).fetchall()
    return [_node(row) for row in rows]
