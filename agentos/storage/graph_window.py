"""Bounded, project-scoped native graph explorer reads."""

from agentos.graph import NODE_TYPES, _node
from agentos.mission_queries import _summarize, _ulid_bound, GRAPH_WINDOW_SCAN_CAP
from agentos import policy
from .database import StorageError
from .query_documents import read_scope


def mission_events(graph, *, after='', limit=100, mission_id=None, kind=None):
    from agentos.graph import GraphError
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise GraphError('graph.event_limit_invalid', limit)
    with read_scope(graph) as conn:
        rows = conn.execute("SELECT ev.*, linked.mission_id FROM graph_nodes ev CROSS JOIN LATERAL ("
            "SELECT min(m.id) AS mission_id FROM graph_edges p JOIN graph_nodes run "
            "ON run.workspace_id=p.workspace_id AND run.project_id=p.project_id AND run.id=p.src AND run.type='Run' "
            "JOIN graph_edges x ON x.workspace_id=run.workspace_id AND x.project_id=run.project_id "
            "AND x.dst=run.id AND x.type='executed_as' AND x.kind='asserted' JOIN graph_nodes m "
            "ON m.workspace_id=x.workspace_id AND m.project_id=x.project_id AND m.id=x.src AND m.type='Mission' "
            "WHERE p.workspace_id=ev.workspace_id AND p.project_id=ev.project_id AND p.dst=ev.id "
            "AND p.type='produced' AND p.kind='asserted' AND (%s::text IS NULL OR m.id=%s)) linked "
            "WHERE ev.workspace_id=%s AND ev.project_id=%s AND ev.type='Event' AND ev.id>%s "
            "AND linked.mission_id IS NOT NULL AND (%s::text IS NULL OR convert_from(ev.payload,'UTF8')::jsonb->>'kind'=%s) "
            "ORDER BY ev.id LIMIT %s", (mission_id or None, mission_id or None, graph.scope.workspace, graph.project,
                after, kind or None, kind or None, limit + 1)).fetchall()
        return [(_node(row), row['mission_id']) for row in rows[:limit]], len(rows) > limit


def read(graph, *, since='', until='', types=None, kinds='asserted', q='', limit=None, edges='within'):
    limit = max(1, min(int(limit if limit is not None else policy.get_int('graph.window_default')),
                       policy.get_int('graph.window_max')))
    lower, upper = _ulid_bound(since, end=False), _ulid_bound(until, end=True)
    kinds = kinds if kinds in ('asserted', 'derived', 'all') else 'asserted'
    clauses, params = ['workspace_id=%s', 'project_id=%s'], [graph.scope.workspace, graph.project]
    for bound, operator in ((lower, '>'), (upper, '<=')):
        if bound:
            clauses.append(f'id {operator} %s')
            params.append(bound)
    if types is not None:
        clauses.append('type=ANY(%s)')
        params.append(sorted(set(types) & NODE_TYPES))
    where = ' AND '.join(clauses)
    needle, nodes, edge_views, truncated = q.strip().lower(), [], [], False
    with read_scope(graph) as conn:
        rows = conn.execute(f'SELECT * FROM graph_nodes WHERE {where} ORDER BY id DESC LIMIT %s',
                            (*params, GRAPH_WINDOW_SCAN_CAP + 1))
        for index, row in enumerate(rows):
            if index >= GRAPH_WINDOW_SCAN_CAP:
                truncated = True
                break
            node = _node(row)
            summary = _summarize(node)
            if needle and needle not in summary.lower():
                continue
            if len(nodes) >= limit:
                truncated = True
                break
            nodes.append(dict(id=node.id, type=node.type, summary=summary, created_at=node.created_at,
                creator=node.provenance.get('creator'), **({'event_kind': node.payload.get('kind')}
                    if node.type == 'Event' else {})))
        counts = {row['type']: row['n'] for row in conn.execute(
            f'SELECT type,count(*) AS n FROM graph_nodes WHERE {where} GROUP BY type', params)}
        ids = [node['id'] for node in nodes]
        operator = 'OR' if edges == 'touching' else 'AND'
        clause = '' if kinds == 'all' else ' AND kind=%s'
        edge_limit = policy.get_int('limits.graph_edges')
        edge_views = conn.execute('SELECT src,dst,type,kind,weight FROM graph_edges WHERE workspace_id=%s AND project_id=%s '
            f'AND (src=ANY(%s) {operator} dst=ANY(%s)){clause} ORDER BY type,src,dst LIMIT %s',
            (graph.scope.workspace, graph.project, ids, ids, *([] if kinds == 'all' else [kinds]), edge_limit + 1)).fetchall()
        if len(edge_views) > edge_limit:
            truncated = True
            edge_views = edge_views[:edge_limit]
    return dict(nodes=nodes, edges=edge_views, truncated=truncated, total_nodes=sum(counts.values()),
        type_counts=counts, window={'since': lower, 'until': upper}, latest_id=nodes[0]['id'] if nodes else '')
