"""Bounded pages over an immutable, project-scoped node publication horizon.

Each page releases its read connection before yielding nodes. New publications
cannot extend a scan indefinitely or slip behind its cursor. A caller performing
an authoritative read/write decision must supply its encompassing transaction;
that transaction remains the consistency and authorization boundary.
"""

import heapq
import sys

from agentos.graph import GraphError, _node
from .node_reads import _select_query, select, validate_selection
from .query_documents import available, read_scope

PAGE_SIZE = 1000


def events(graph, *, kind=None, action=None, kind_prefix=None, payload_equals=None,
           creator=None, newest_first=True):
    """Typed Event scans preserve the existing equality-filter contract."""
    selected = kind if kind is not None else kind_prefix
    if not isinstance(selected, str) or not selected:
        raise GraphError('graph.event_filter_invalid')
    if creator is not None and (not isinstance(creator, str) or not creator):
        raise GraphError('graph.event_filter_invalid')
    payload = dict(payload_equals or {})
    if kind is not None:
        payload['kind'] = kind
        if action is not None:
            payload['action'] = action
    else:
        for key in payload:
            if not isinstance(key, str) or not key or not key.replace('_', 'a').isalnum():
                raise GraphError('graph.event_filter_invalid', key)
        if any(value is None for value in payload.values()):
            return iter(())
    return graph.iter_type('Event', payload=payload, kind_prefix=kind_prefix,
                           provenance={'creator': creator} if creator is not None else None,
                           newest_first=newest_first)


def _horizon_clause(insertion_order):
    # An id-ordered page must walk the id index and stop at the page size.
    # An indexable bound made PostgreSQL read every Event through a
    # source_order index and sort them (2.6 s per Brain thread page on
    # 146,000 Events, 0.13 s without, 2026-11-10).
    return ' AND source_order<=%s' if insertion_order else ' AND source_order+0<=%s'


def scan(graph, node_type, *, payload=None, provenance=None, tags=(), kinds=None,
         kind_prefix=None, newest_first=True, insertion_order=False, before=None, page_size=None):
    validate_selection(node_type, payload, provenance, kind_prefix, before)
    page_size = PAGE_SIZE if page_size is None else page_size
    if type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE:
        raise ValueError('storage.invalid_page_size')
    # Archived SQLite consumers retain their historical single-read snapshot.
    # Native callers never use this compatibility materialization path.
    if not hasattr(graph, 'database'):
        yield from select(graph, node_type, payload=payload, provenance=provenance,
            tags=tags, kinds=kinds, kind_prefix=kind_prefix, limit=sys.maxsize,
            newest_first=newest_first, insertion_order=insertion_order, before=before)
        return
    with read_scope(graph) as conn:
        horizon = conn.execute('SELECT coalesce(max(source_order),0) AS position FROM graph_nodes '
            'WHERE workspace_id=%s AND project_id=%s AND type=%s',
            (graph.scope.workspace, graph.project, node_type)).fetchone()['position']
    kinds = None if kinds is None else tuple(kinds)
    pages = lambda selected: _pages(graph, node_type, payload, provenance, tags, selected,
        kind_prefix, newest_first, insertion_order, before, page_size, horizon)
    if kinds is not None and len(set(kinds)) > 1:
        # One ordered read per kind, merged here. Each reads the kind index
        # in order and stops at its page; a scan over several kinds at once
        # walked the whole project in source order and filtered once the
        # version 40 access policies made each row cheap (cost guard,
        # 2026-11-27), which for a rare kind is every node of the project.
        merged = heapq.merge(*(pages((kind,)) for kind in sorted(set(kinds))),
                             key=lambda item: item[0], reverse=newest_first)
        yield from (node for _, node in merged)
        return
    yield from (node for _, node in pages(kinds))


def _pages(graph, node_type, payload, provenance, tags, kinds, kind_prefix,
           newest_first, insertion_order, before, page_size, horizon):
    """``(order key, node)`` in scan order, one page per read connection."""
    cursor = None
    direction, comparison = ('DESC', '<') if newest_first else ('ASC', '>')
    order = f'source_order {direction},id {direction}' if insertion_order else f'id {direction}'
    while True:
        with read_scope(graph) as conn:
            indexed = available(conn, graph.scope, graph.project, node_type)
            query, values = _select_query(graph, node_type, payload, provenance, tags,
                kinds, kind_prefix, page_size, newest_first, insertion_order, before, indexed)
            query = query.rsplit(' ORDER BY ', 1)[0] + _horizon_clause(insertion_order)
            values = (*values[:-1], horizon)
            if cursor is not None:
                if insertion_order:
                    query += f' AND (source_order,id){comparison}(%s,%s)'
                    values += cursor
                else:
                    query += f' AND id{comparison}%s'
                    values += (cursor,)
            rows = conn.execute(query + f' ORDER BY {order} LIMIT %s',
                                (*values, page_size)).fetchall()
        if not rows:
            return
        cursor = (rows[-1]['source_order'], rows[-1]['id']) if insertion_order else rows[-1]['id']
        yield from (((row['source_order'], row['id']) if insertion_order else row['id'], _node(row))
                    for row in rows)
        if len(rows) < page_size:
            return
