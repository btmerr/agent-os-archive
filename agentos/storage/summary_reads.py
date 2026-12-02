"""Batch the selected mission page's nodes, counts, settlement facts, and
per-row projection reads."""

from .query_pages import complete_rows
from contextlib import contextmanager
from contextvars import ContextVar

from agentos.graph import _edge, _node, GraphError
from agentos.projections import MissionSettlement, displayed_mission_state, supersession_reference
from agentos.transitions import FINAL_STATES
from .database import StorageError, require_project
from .graph import NODE_COLUMNS

_page = ContextVar('mission_summary_facts', default=None)


@contextmanager
def page(graph, *, prefetch=False):
    """Reuse advisory facts only within the enclosing summary snapshot.

    With ``prefetch=True`` the page's ``facts`` read may also fill the open
    read batch with the rows' per-row projection reads. Only the mission-page
    materializer passes that, so no other caller with an open batch silently
    inherits the page's set-based reads (or their per-state row cost).
    """
    token = _page.set((graph, {}, prefetch))
    try:
        yield
    finally:
        _page.reset(token)


def approved_nodes(graph):
    context = _page.get()
    cache = context[1] if context is not None and context[0] is graph else {}
    if 'approved_nodes' not in cache:
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
            # Each node is read by its primary key in a fenced lateral
            # subquery, and the project check applies after it. A plain join
            # let the planner, without fresh statistics, scan every node in
            # the project once per APPROVED Mission.
            rows = list(complete_rows(conn, "WITH approved AS (SELECT id FROM missions WHERE workspace_id=%s "
                "AND project_id=%s AND state='APPROVED' ORDER BY id ) "
                f"SELECT {columns} FROM approved a LEFT JOIN LATERAL (SELECT {NODE_COLUMNS} FROM graph_nodes "
                "WHERE workspace_id=%s AND id=a.id OFFSET 0) n ON n.project_id=%s ORDER BY a.id",
                (graph.scope.workspace, graph.project, graph.scope.workspace, graph.project)))

            cache['approved_nodes'] = [_node(row) for row in rows if row['id'] is not None]
    return cache['approved_nodes']


def facts(graph, rows):
    if not rows:
        return {}
    if len(rows) > 1000:
        raise StorageError('storage.mission_page_required')
    missions = [row['mission_id'] for row in rows]
    runs = list({row['run_id'] for row in rows if row['run_id']})
    from .read_batch import active
    context = _page.get()
    prefetched = (active(graph) if context is not None and context[0] is graph and context[2]
                  else None)
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        scope = (graph.scope.workspace, graph.project)
        nodes = {row['id']: _node(row) for row in list(complete_rows(conn,
            f'SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
            (*scope, missions + runs)))}
        counts = {row['src']: row['events'] for row in list(complete_rows(conn,
            "SELECT e.src,count(*) AS events FROM graph_edges e JOIN graph_nodes n "
            "ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.dst "
            "WHERE e.workspace_id=%s AND e.project_id=%s AND e.src=ANY(%s) "
            "AND e.type='produced' AND e.kind='asserted' AND n.type='Event' GROUP BY e.src",
            (*scope, runs)))} if runs else {}
        candidates = _produced_rows(conn, graph, missions, (
            "pair.body->>'kind'='workflow.transition' AND pair.body->>'state'=ANY(%s) "
            "AND pair.body #>> '{detail,superseded_by}' IS NOT NULL"), (list(FINAL_STATES),), order_by='edge_id')

        superseded = {}
        for candidate in candidates:
            reference = supersession_reference(_node(candidate))
            if reference is not None:
                identity = candidate['anchor_id']
                superseded[identity] = max(superseded.get(identity, reference), reference)
        recovery = {row['mission_id']: row for row in list(complete_rows(conn,
            "SELECT chosen.mission_id,successor.id AS successor,decision.id AS decision FROM unnest(%s::text[]) chosen(mission_id) "
            "LEFT JOIN LATERAL (SELECT n.id FROM graph_edges e JOIN graph_nodes n "
            "ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.src "
            "WHERE e.workspace_id=%s AND e.project_id=%s AND e.dst=chosen.mission_id "
            "AND e.type='supersedes' AND e.kind='asserted' AND n.type='Mission' ORDER BY e.id DESC LIMIT 1) successor ON true "
            "LEFT JOIN LATERAL (SELECT n.id FROM graph_edges e JOIN graph_nodes n "
            "ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.src "
            "WHERE e.workspace_id=%s AND e.project_id=%s AND e.dst=chosen.mission_id "
            "AND e.type='decides' AND e.kind='asserted' AND n.type='Decision' "
            "AND coalesce(n.query_payload,convert_from(n.payload,'UTF8')::jsonb)->>'kind'='fix_exhausted_disposition' "
            "AND NOT EXISTS(SELECT 1 FROM graph_edges a JOIN graph_nodes answer "
            "ON answer.workspace_id=a.workspace_id AND answer.project_id=a.project_id AND answer.id=a.src "
            "WHERE a.workspace_id=e.workspace_id AND a.project_id=e.project_id AND a.dst=n.id "
            "AND a.type='answers' AND a.kind='asserted') ORDER BY e.id LIMIT 1) decision ON true",
            (missions, *scope, *scope)))}
        if prefetched is not None:
            _row_facts(conn, graph, prefetched, rows, nodes)
        result = {}
        for row in rows:
            identity, state = row['mission_id'], row['state']
            replacement = superseded[identity][2] if identity in superseded else None
            merged = state == 'MERGED'
            result[identity] = dict(mission=nodes.get(identity), run=nodes.get(row['run_id']),
                recovery_successor=recovery[identity]['successor'], recovery_decision_id=recovery[identity]['decision'],
                event_count=counts.get(row['run_id'], 0), settlement=MissionSettlement(
                    displayed_mission_state(state, merged=merged, superseded_by=replacement), merged, replacement))
        return result


def _row_facts(conn, graph, facts, rows, nodes):
    """Prefetch every per-row projection read into the page's read batch.

    The summary row builders otherwise read these facts one Mission at a
    time — the mission row, queue entry and admission assessment for the
    admission projection, the mission/run nodes and approved nodes, and the
    decides/supersedes/produced/reviewed_by/answers neighbor relations for
    the recovery projection — each in a transaction of its own. Inside the
    page batch one statement per kind covers the whole page in the page
    snapshot, so a row with no relation of a kind reads its empty list from
    the batch instead of falling back to a per-row query.

    Only states whose projections actually read events pay for them:
    DRAFT_READY and failed rows read their run's produced/reviewed neighbors
    (delivery readiness, binding reviews, failure diagnosis), failed rows
    also read the mission's workflow.transition Events, and VERIFYING/REVIEWING rows
    read just the two pipeline-recovery event kinds. RUNNING and resting
    rows read no events at all — their event count comes from the SQL count
    in ``facts`` — so a long-running mission's history never enters the page
    read. The process registry liveness read stays per-row: it runs as a
    nested savepoint in this same snapshot, but batching it would need a new
    registry method that keeps its worker-fence and reconciliation refusals.
    """
    from .pipeline_choice_service import PIPELINE_STATES
    from .read_batch import _mission_rows, _nodes
    from agentos.transitions import STUCK_STATES
    missions = [row['mission_id'] for row in rows]
    detail_runs, pipeline_runs, failed_missions = [], [], []
    for row in rows:
        state, run_id = row['state'], row['run_id']
        if state in STUCK_STATES:
            failed_missions.append(row['mission_id'])
            if run_id:
                detail_runs.append(run_id)
        elif run_id and state == 'DRAFT_READY':
            detail_runs.append(run_id)
        elif run_id and state in PIPELINE_STATES:
            pipeline_runs.append(run_id)
    _mission_rows(conn, graph, facts, missions)
    _nodes(facts, nodes.values())
    _nodes(facts, approved_nodes(graph))
    decided = _relation_facts(conn, graph, facts, missions, ('decides', 'supersedes'), 'in')
    # Failed rows read only their workflow.transition trail and the Events
    # the recovery scan can match, never the Mission's whole produced
    # history (#1241).
    _produced_kind_facts(conn, graph, facts, failed_missions, ('workflow.transition',))
    for mission_id, pairs in _recovery_rows(conn, graph, failed_missions).items():
        facts.put('recovery_events', mission_id, pairs)
    relations = _relation_facts(conn, graph, facts, detail_runs, ('produced', 'reviewed_by'), 'out')
    for run_id, by_type in relations.items():
        by_kind = {}
        for _, node in by_type['produced']:
            if node.type == 'Event':
                by_kind.setdefault(node.payload.get('kind'), []).append(node)
        for kind, events in by_kind.items():
            events.sort(key=lambda node: node.id)
            facts.put('produced', (run_id, kind), events)
    _pipeline_event_facts(conn, graph, facts, pipeline_runs)
    decisions = [node.id for by_type in decided.values()
                 for _, node in by_type['decides'] if node.type == 'Decision']
    decisions.extend(row['decision_id'] for row in rows if row.get('decision_id'))
    _relation_facts(conn, graph, facts, decisions, ('answers',), 'in')


def _pipeline_event_facts(conn, graph, facts, runs):
    """The two pipeline-recovery event kinds for VERIFYING/REVIEWING rows.

    ``interruption_hint`` reads exactly ``pipeline.journal_write_interrupted``
    and ``recovery.pipeline_resumed`` for a pipeline row's run — one
    kind-filtered statement covers the whole page, and every pipeline run
    records a list for both kinds (empty when the run has no such event) so
    those reads stay inside the batch instead of falling back to one
    statement per row per kind.
    """
    from .pipeline_choice_service import INTERRUPTED, RESUMED
    _produced_kind_facts(conn, graph, facts, runs, (INTERRUPTED, RESUMED))


def _produced_kind_facts(conn, graph, facts, anchors, kinds):
    """Each anchor's produced Events of ``kinds`` only, as ``produced_events`` facts.

    Every anchor records a list per kind (empty when it has none), so the
    rows' ``produced_events`` reads stay inside the batch.
    """
    if not anchors:
        return
    rows = _produced_rows(conn, graph, anchors, "pair.body->>'kind'=ANY(%s)", (list(kinds),), order_by='id')
    events = {anchor: {kind: [] for kind in kinds} for anchor in anchors}
    for row in rows:
        events[row['anchor_id']][row['event_kind']].append(_node(row))
    for anchor, by_kind in events.items():
        for kind, nodes in by_kind.items():
            facts.put('produced', (anchor, kind), nodes)


def recovery_events(graph, mission_id):
    """``mission_recovery_events`` on the native store: matchable Events only."""
    from .read_batch import found, lookup
    if found(known := lookup(graph, 'recovery_events', mission_id)):
        return list(known)
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return _recovery_rows(conn, graph, [mission_id])[mission_id]


def _recovery_rows(conn, graph, missions):
    """Each Mission's produced Events that match a recovery trigger or kind.

    One statement for every Mission; the payload filter runs in the
    database, so only candidate Events are transferred.
    """
    from agentos.projections import (RECOVERY_INCOMPLETE_KIND, RECOVERY_INFRA_KIND_MARKERS,
                                     RECOVERY_INFRA_TRIGGERS)
    found = {mission_id: [] for mission_id in missions}
    rows = _produced_rows(conn, graph, missions, (
        "(pair.body->>'trigger'=ANY(%s) OR pair.body->>'kind'=%s OR EXISTS (SELECT 1 FROM "
        "unnest(%s::text[]) marker WHERE strpos(coalesce(pair.body->>'kind',''),marker)>0))"),
        (list(RECOVERY_INFRA_TRIGGERS), RECOVERY_INCOMPLETE_KIND, list(RECOVERY_INFRA_KIND_MARKERS)),
        order_by='edge_id')
    for row in rows:
        found[row['anchor_id']].append((_edge(row['edge']), _node(row)))
    return found


def _produced_rows(conn, graph, anchors, condition, parameters, *, order_by):
    """Each anchor's produced Events meeting ``condition`` on ``pair.body``.

    Each anchor's edges and each edge's node are read by key in fenced
    lateral subqueries, and the project and type checks apply after them,
    so the plan stays on the source and primary-key indexes however stale
    the planner's statistics are. A flat join let the planner decode every
    Event payload in the project once per edge (#1241).
    """
    if not anchors:
        return []
    columns = NODE_COLUMNS.split(',')
    return conn.execute(
        "SELECT chosen.anchor_id,pair.edge_id,pair.edge,pair.body->>'kind' AS event_kind,"
        + ','.join('pair.' + name for name in columns) +
        " FROM unnest(%s::text[]) chosen(anchor_id) CROSS JOIN LATERAL (SELECT e.id AS edge_id,"
        "e.project_id AS edge_project,row_to_json(e) AS edge,node.* FROM graph_edges e CROSS JOIN LATERAL "
        "(SELECT " + ','.join(columns) + ",convert_from(payload,'UTF8')::jsonb AS body FROM graph_nodes "
        "WHERE workspace_id=e.workspace_id AND id=e.dst OFFSET 0) node WHERE e.workspace_id=%s "
        "AND e.src=chosen.anchor_id AND e.type='produced' AND e.kind='asserted' OFFSET 0) pair "
        "WHERE pair.edge_project=%s AND pair.project_id=%s AND pair.type='Event' "
        f"AND {condition} ORDER BY chosen.anchor_id,pair.{order_by}",
        (list(dict.fromkeys(anchors)), graph.scope.workspace, graph.project, graph.project,
         *parameters)).fetchall()


def produced_event_count(graph, node_id):
    """How many Events ``node_id`` produced, counted in the database."""
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return conn.execute(
            "SELECT count(*) AS events FROM graph_edges e CROSS JOIN LATERAL (SELECT type,project_id "
            "FROM graph_nodes WHERE workspace_id=e.workspace_id AND id=e.dst OFFSET 0) n "
            "WHERE e.workspace_id=%s AND e.src=%s AND e.type='produced' AND e.kind='asserted' "
            "AND e.project_id=%s AND n.project_id=%s AND n.type='Event'",
            (graph.scope.workspace, node_id, graph.project, graph.project)).fetchone()['events']


def _relation_facts(conn, graph, facts, anchors, edge_types, direction):
    """One statement for one direction of relation over every anchor.

    The read joins from ``graph_nodes`` like ``project_neighbors_many``: only
    anchors that exist record a fact — the pairs a per-row ``neighbors`` read
    returns, in edge-id order, with the neighbor nodes recorded as node
    facts. A missing anchor records nothing, so its consumer's per-row
    fallback still refuses it with ``graph.node_missing`` instead of silently
    reading an empty list the graph never validated.
    """
    relations = {}
    if anchors:
        from .read_batch import _nodes as record_nodes
        anchor, target = ('dst', 'src') if direction == 'in' else ('src', 'dst')
        columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
        rows = conn.execute(
            f"SELECT a.id AS anchor_id,pair.* FROM graph_nodes a "
            f"LEFT JOIN LATERAL (SELECT e.id AS edge_id,e.type AS relation_type,row_to_json(e) AS edge,{columns} "
            "FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id "
            f"AND n.id=e.{target} WHERE e.workspace_id=a.workspace_id AND e.project_id=a.project_id "
            f"AND e.{anchor}=a.id AND e.kind='asserted' AND e.type=ANY(%s) ORDER BY e.id) pair ON true "
            "WHERE a.workspace_id=%s AND a.project_id=%s AND a.id=ANY(%s) ORDER BY a.id,pair.edge_id",
            (list(edge_types), graph.scope.workspace, graph.project, list(dict.fromkeys(anchors)))).fetchall()
        for row in rows:
            by_type = relations.setdefault(row['anchor_id'], {edge_type: [] for edge_type in edge_types})
            if row['edge'] is not None:
                by_type[row['relation_type']].append((_edge(row['edge']), _node(row)))
        for anchor_id, by_type in relations.items():
            for edge_type, pairs in by_type.items():
                facts.put('neighbors', (anchor_id, edge_type, direction, 'asserted'), pairs)
        record_nodes(facts, (node for by_type in relations.values()
                             for pairs in by_type.values() for _, node in pairs))
    return relations
