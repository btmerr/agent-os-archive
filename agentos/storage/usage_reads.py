"""Complete scoped usage totals with bounded diagnostic source details."""

import json

from agentos.graph import GraphError
from agentos.usage import normalize_usage_observation
from .database import require_project


def run_head(graph, run):
    """Read only usage roots; retain anchor, complete history and worker fences."""
    from agentos.usage import _usage_head
    from .read_batch import found, lookup
    # A request batch prefetched this Run and its usage Events together.
    known = lookup(graph, "node", run.id)
    if found(known) and known is not None and found(events := lookup(graph, "produced", (run.id, "run.usage"))):
        return _usage_head(graph, events)
    with graph.database.read_snapshot(graph.scope):
        # produced_events alone returns [] for a missing anchor. The original
        # neighbors path refused an absent or foreign-project Run.
        if graph.get(run.id) is None:
            raise GraphError('graph.node_missing', run.id)
        events = graph.produced_events(run.id, kind='run.usage')
        return _usage_head(graph, events)


def sources(graph, conn):
    # A server cursor bounds transfer; the caller owns one repeatable snapshot
    # so concurrent revisions cannot duplicate conversation or usage heads.
    with conn.cursor(name='diagnostic_usage') as cursor:
        cursor.itersize = 100
        cursor.execute("""
            WITH RECURSIVE nodes AS NOT MATERIALIZED (
              SELECT * FROM graph_nodes WHERE workspace_id=%s AND project_id=%s
            ), edges AS NOT MATERIALIZED (
              SELECT * FROM graph_edges WHERE workspace_id=%s AND project_id=%s AND kind='asserted'
            ), successor AS MATERIALIZED (
              SELECT e.dst,max(e.src) AS src FROM edges e JOIN nodes n ON n.id=e.src
              WHERE e.type='supersedes' GROUP BY e.dst
            ), versions(run_id,id,depth) AS (
              SELECT r.id,e.dst,0 FROM nodes r JOIN edges e ON e.src=r.id AND e.type='produced'
              JOIN nodes u ON u.id=e.dst AND u.type='Event'
              WHERE r.type='Run' AND convert_from(u.payload,'UTF8')::jsonb->>'kind'='run.usage'
              UNION ALL
              SELECT v.run_id,s.src,v.depth+1 FROM versions v JOIN successor s ON s.dst=v.id WHERE v.depth<64
            ), heads AS (
              SELECT DISTINCT ON(v.run_id) v.run_id,v.id FROM versions v
              WHERE NOT EXISTS(SELECT 1 FROM successor s WHERE s.dst=v.id)
              ORDER BY v.run_id,v.id DESC
            )
            SELECT n.type,n.id,NULL::text AS run_id,n.payload FROM nodes n WHERE n.type='Conversation'
              AND NOT EXISTS(SELECT 1 FROM successor s WHERE s.dst=n.id)
            UNION ALL SELECT 'Run',n.id,h.run_id,n.payload FROM heads h JOIN nodes n ON n.id=h.id
            UNION ALL SELECT 'cycle',v.id,v.run_id,NULL::bytea FROM versions v WHERE v.depth=64
            ORDER BY id DESC
            """, (graph.scope.workspace, graph.project) * 2)
        for row in cursor:
            if row['type'] == 'cycle':
                raise GraphError('graph.supersedes_cycle', row['id'])
            payload = json.loads(bytes(row['payload']))
            if row['type'] == 'Conversation':
                for index, turn in enumerate(payload.get('turns') or []):
                    if turn.get('role') == 'oracle':
                        yield {'source': 'oracle', 'conversation_id': row['id'], 'turn': index,
                            'engine': payload.get('engine'), 'tokens': turn.get('tokens'), 'cost_usd': None}
            else:
                yield {'source': 'run', 'run_id': row['run_id'], 'engine': payload.get('engine'),
                    'tokens': payload.get('tokens'), 'cost_usd': payload.get('cost_usd'),
                    'usage_event_id': row['id']}


def lifetime(graph):
    details, tokens, cost, unknown_tokens, unknown_cost, count = [], 0, 0.0, 0, 0, 0
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        for item in sources(graph, conn):
            observation = normalize_usage_observation(item)
            count += 1
            tokens += observation.tokens or 0
            cost += observation.cost_usd or 0
            unknown_tokens += observation.tokens is None
            unknown_cost += observation.cost_usd is None
            if len(details) < 50:
                details.append({**item, **observation.as_dict()})
    return {'sources': details, 'runs': [item for item in details if item['source'] == 'run'],
        'observed_tokens': tokens if count else None, 'observed_cost_usd': cost if count else None,
        'unknown_token_records': unknown_tokens, 'unknown_cost_records': unknown_cost,
        'record_count': count, 'complete': bool(count) and not unknown_tokens and not unknown_cost,
        'source_details_limit': 50, 'source_details_truncated_count': max(0, count - 50),
        'aggregation_scope': 'current project; all conversation and run usage heads'}
