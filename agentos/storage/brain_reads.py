"""Native keyed reads for Brain authority and its durable thread."""

from .query_pages import complete_rows
from .node_reads import iter_select
from agentos.graph import GraphError, _node
from .database import StorageError, require_project
from .node_reads import select


def recovery_attempt_count(graph, mission_id, disposition):
    """Count executed authorization and delegated retry effects in one snapshot."""
    from .query_documents import read_scope
    with read_scope(graph) as conn:
        row = conn.execute("WITH events AS MATERIALIZED (SELECT "
            "convert_from(payload,'UTF8')::jsonb AS p FROM graph_nodes "
            "WHERE workspace_id=%s AND project_id=%s AND type='Event' "
            "AND convert_from(provenance,'UTF8')::jsonb->>'creator'='operator-brain' "
            "AND convert_from(payload,'UTF8')::jsonb->>'kind'='operator_brain.action' "
            "AND convert_from(payload,'UTF8')::jsonb->>'status' IN ('success','failure')) "
            "SELECT (SELECT count(*) FROM graph_nodes d WHERE workspace_id=%s AND project_id=%s "
            "AND type='Decision' AND convert_from(payload,'UTF8')::jsonb->>'kind'='operator_brain.authorization' "
            "AND convert_from(payload,'UTF8')::jsonb->>'recovery_mission_id'=%s "
            "AND convert_from(payload,'UTF8')::jsonb->>'recovery_disposition'=%s "
            "AND EXISTS (SELECT 1 FROM events WHERE p->>'authorization_id'=d.id)) + "
            "(SELECT count(*) FROM events WHERE p->>'authorization_mode'='goal_delegated' "
            "AND p #>> '{goal_delegation,action_class}'='retry' "
            "AND p #>> '{goal_delegation,mission_id}'=%s "
            "AND p #>> '{goal_delegation,action}'=%s) AS count",
            (graph.scope.workspace, graph.project, graph.scope.workspace, graph.project,
             mission_id, disposition, mission_id, disposition)).fetchone()
        return row['count']


def result_events(graph, payload, contains, limit, newest):
    """Apply exact result-tree value matching before the Event page bound."""
    from psycopg.types.json import Jsonb
    if not isinstance(contains, str) or type(limit) is not int or limit < 1:
        raise GraphError('graph.event_filter_invalid')
    bound = min(limit, 10000)
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        # The payload always names the Event kind: reach it through the kind
        # index before decoding, not by decoding every Event (16 M plan cost
        # at production scale, 2026-11-27).
        from .query_documents import available
        kind = payload.get('kind') if isinstance(payload, dict) else None
        indexed = isinstance(kind, str) and bool(kind) and available(conn, graph.scope, graph.project, 'Event')
        rows = conn.execute("SELECT n.* FROM graph_nodes n WHERE workspace_id=%s AND project_id=%s "
            "AND type='Event' " + ("AND query_kind=md5(%s) " if indexed else "")
            + "AND convert_from(payload,'UTF8')::jsonb @> %s::jsonb AND EXISTS ("
            "WITH RECURSIVE parts(value) AS (SELECT convert_from(n.payload,'UTF8')::json->'result' "
            "UNION ALL SELECT child.value FROM parts CROSS JOIN LATERAL ("
            "SELECT value FROM json_each(CASE json_typeof(parts.value) WHEN 'object' THEN parts.value ELSE '{}'::json END) "
            "UNION ALL SELECT value FROM json_array_elements(CASE json_typeof(parts.value) "
            "WHEN 'array' THEN parts.value ELSE '[]'::json END)) child) "
            "SELECT 1 FROM parts WHERE CASE WHEN json_typeof(value)='boolean' "
            "THEN CASE value::text WHEN 'true' THEN '1' ELSE '0' END ELSE value #>> '{}' END=%s) "
            + ('ORDER BY id DESC ' if newest else 'ORDER BY id ASC ') + 'LIMIT %s',
            (graph.scope.workspace, graph.project, *([kind] if indexed else []), Jsonb(payload), contains,
             bound + (limit > bound))).fetchall()
        if len(rows) > bound:
            raise StorageError('storage.graph_materialization_limit')
        return [_node(row) for row in rows]


def standing_intents(graph, creator, epoch):
    return list(iter_select(graph, 'Memory', provenance={'creator': creator},
                  tags=('standing-intent', f'brain-epoch-{epoch}')))


def gate_action_recorded(graph, intent_id, target, creator):
    return bool(select(graph, 'Event', payload={
        'kind': 'operator_brain.action', 'action': 'queue_gate_repair',
        'standing_intent_id': intent_id, 'target.candidate_sha': target.get('candidate_sha'),
        'target.verdict_digest': target.get('verdict_digest')},
        provenance={'creator': creator}, limit=1))


def authorization_status(graph, authorization_id, *, authorization_kind, action_kind, creator):
    if any(not isinstance(value, str) or not value for value in
           (authorization_id, authorization_kind, action_kind, creator)):
        raise GraphError('graph.authorization_lookup_invalid')
    from .query_documents import available
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        if available(conn, graph.scope, graph.project, 'Event'):
            action_filter, action_params = (
                "n.query_kind=md5(%s) AND n.query_payload->>'kind'=%s "
                "AND n.query_payload->>'authorization_id'=d.id "
                "AND n.query_provenance->>'creator'=%s", (action_kind, action_kind, creator))
        else:
            action_filter, action_params = (
                "convert_from(n.payload,'UTF8')::jsonb->>'kind'=%s "
                "AND convert_from(n.payload,'UTF8')::jsonb->>'authorization_id'=d.id "
                "AND convert_from(n.provenance,'UTF8')::jsonb->>'creator'=%s", (action_kind, creator))
        rows = conn.execute("WITH decision AS MATERIALIZED (SELECT * FROM graph_nodes "
            "WHERE workspace_id=%s AND project_id=%s AND id=%s AND type='Decision' "
            "AND convert_from(payload,'UTF8')::jsonb->>'kind'=%s "
            "AND convert_from(provenance,'UTF8')::jsonb->>'creator'=%s) "
            "SELECT 'decision' AS role,d.* FROM decision d UNION ALL "
            "(SELECT 'answer',n.* FROM graph_nodes n JOIN graph_edges e "
            "ON e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.src=n.id "
            "JOIN decision d ON d.workspace_id=e.workspace_id AND d.project_id=e.project_id AND d.id=e.dst "
            "WHERE n.type='Answer' AND e.type='answers' AND e.kind='asserted' ORDER BY n.id DESC LIMIT 1) "
            "UNION ALL (SELECT 'action',n.* FROM graph_nodes n JOIN decision d "
            "ON d.workspace_id=n.workspace_id AND d.project_id=n.project_id "
            # An action names its card, so it is always stored after the card. The bound keeps
            # a pending card from reading every action the Brain ever recorded.
            f"WHERE n.type='Event' AND n.source_order>d.source_order AND {action_filter} "
            "ORDER BY n.id LIMIT 1)",
            (graph.scope.workspace, graph.project, authorization_id, authorization_kind, creator)
            + action_params).fetchall()
        found = {row['role']: _node(row) for row in rows}
        decision, answer, action = (found.get(role) for role in ('decision', 'answer', 'action'))
        if decision is None:
            return None
        status = 'executed' if action else 'withdrawn' if answer and answer.payload.get('choice') == 'withdrawn' else 'pending'
        return {'status': status, 'decision': decision, 'answer': answer, 'action': action}


def trust_judgment_pairs(graph, *, repository_identity, action_class, trust_band,
                         trust_contract_version, decision_kinds, action_kind, creator):
    if (any(not isinstance(value, str) or not value for value in
            (repository_identity, action_class, trust_band, action_kind, creator))
            or type(trust_contract_version) is not int or not isinstance(decision_kinds, (list, tuple))
            or len(decision_kinds) != 2 or any(not isinstance(kind, str) or not kind for kind in decision_kinds)):
        raise GraphError('graph.trust_judgment_lookup_invalid')
    key = dict(repository_identity=repository_identity, action_class=action_class,
               trust_band=trust_band, trust_contract_version=trust_contract_version)
    from psycopg.types.json import Jsonb
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = list(complete_rows(conn, "WITH candidates AS MATERIALIZED (SELECT * FROM graph_nodes "
            "WHERE workspace_id=%s AND project_id=%s AND type IN ('Decision','Event') "
            "AND convert_from(payload,'UTF8')::jsonb @> %s::jsonb) "
            "(SELECT * FROM candidates WHERE type='Decision' "
            "AND convert_from(payload,'UTF8')::jsonb->>'kind'=ANY(%s) "
            "AND convert_from(provenance,'UTF8')::jsonb->>'creator'=%s ORDER BY id ) "
            "UNION ALL (SELECT * FROM candidates WHERE type='Event' "
            "AND convert_from(payload,'UTF8')::jsonb->>'kind'=%s ORDER BY id ) ORDER BY id",
            (graph.scope.workspace, graph.project, Jsonb(key), list(decision_kinds), creator, action_kind)))
        decisions = [_node(row) for row in rows if row['type'] == 'Decision']
        actions = [_node(row) for row in rows if row['type'] == 'Event']

    by_decision = {}
    for event in actions:
        identity = event.payload.get('authorization_id')
        if isinstance(identity, str):
            by_decision.setdefault(identity, []).append(event)
    return [(decision, event) for decision in decisions for event in by_decision.get(decision.id, [None])]
