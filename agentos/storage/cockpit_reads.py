"""Select the visible cockpit records before decoding graph payloads."""

from agentos.graph import NODE_TYPES, _node
from .graph import NODE_COLUMNS
from .query_documents import read_scope


def activity_nodes(graph, limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('storage.invalid_page_size')
    columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
    with read_scope(graph) as conn:
        rows = conn.execute("WITH chosen AS MATERIALIZED (SELECT recent.id FROM unnest(%s::text[]) t(type) "
            "CROSS JOIN LATERAL (SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type=t.type ORDER BY id DESC LIMIT %s) recent ORDER BY recent.id DESC LIMIT %s) "
            f"SELECT {columns} FROM chosen JOIN graph_nodes n ON n.id=chosen.id "
            "WHERE n.workspace_id=%s AND n.project_id=%s ORDER BY n.id DESC",
            (sorted(NODE_TYPES - {'Memory'}), graph.scope.workspace, graph.project, limit, limit,
             graph.scope.workspace, graph.project)).fetchall()
        return [_node(row) for row in rows]


def open_conversation_rows(graph):
    with read_scope(graph) as conn:
        rows = conn.execute('SELECT conversation_root,updated_at FROM conversation_bindings '
            'WHERE workspace_id=%s AND project_id=%s AND mission_id IS NULL '
            'ORDER BY updated_at DESC LIMIT 50', (graph.scope.workspace, graph.project)).fetchall()
        return [{**row, 'updated_at': row['updated_at'].isoformat()} for row in rows]
