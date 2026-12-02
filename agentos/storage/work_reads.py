"""Native snapshot facts for the existing Work membership projection."""

from .query_pages import complete_rows
from .database import StorageError, require_project
from .graph import NODE_COLUMNS

# The Work membership graph decodes every Idea, Conversation and Mission
# payload of the project on each rebuild and keeps the raw rows per cached
# version. On the core's project (2026-10-13) Conversation payloads weighed
# 771 MB (planning_impact 276 MB, turns 121 MB) and Mission planning_impact
# 37 MB; each rebuild grew serve by 3 GB and the kernel killed it at 9 GB.
# Membership and summaries read only status, work_binding, repository, goal,
# the manifest keys, and each turn's role and text, so the read projects the
# payload to that: planning_impact and obligation_contract leave, turns keep
# role and text. Ideas (13 MB) and rows without a query payload stay whole.
TURNS_PROJECTION = ("coalesce((SELECT jsonb_agg(jsonb_build_object('role', t->'role', 'text', t->'text')) "
                    "FROM jsonb_array_elements(query_payload->'turns') t), '[]'::jsonb)")
PAYLOAD_PROJECTION = (
    "CASE WHEN query_payload IS NULL OR type='Idea' THEN payload "
    "WHEN type='Mission' THEN convert_to((query_payload - 'planning_impact' - 'obligation_contract')::text,'UTF8') "
    f"WHEN jsonb_typeof(query_payload->'turns')='array' THEN convert_to(jsonb_set(query_payload - 'planning_impact', "
    f"'{{turns}}', {TURNS_PROJECTION})::text,'UTF8') "
    "ELSE convert_to((query_payload - 'planning_impact')::text,'UTF8') END")
PROJECTED_NODE_COLUMNS = NODE_COLUMNS.replace(",payload,", f",{PAYLOAD_PROJECTION} AS payload,", 1)
assert PROJECTED_NODE_COLUMNS != NODE_COLUMNS
# The first build after a release read all Work history in one statement per
# input and hit the statement timeout, so every retry started over. A cold
# hydration reads at most this many rows per statement and resumes after its
# last completed page.
HYDRATION_PAGE_ROWS = 1000
NODE_PAGE = (f"SELECT {PROJECTED_NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
             "AND source_order>%s AND source_order<=%s AND type IN ('Idea','Conversation','Mission') "
             "ORDER BY source_order LIMIT %s")
EDGE_PAGE = ("SELECT id,src,dst,type FROM graph_edges WHERE workspace_id=%s AND project_id=%s "
             "AND id>%s AND id<=%s AND query_work AND kind='asserted' AND type=ANY(%s) ORDER BY id LIMIT %s")
PRODUCED_PAGE = ("SELECT count(*) AS edges,max(id) AS last FROM (SELECT id FROM graph_edges "
                 "WHERE workspace_id=%s AND project_id=%s AND id>%s AND id<=%s AND query_work "
                 "AND kind='asserted' AND type='produced' ORDER BY id LIMIT %s) page")
ACTIVITY = ("SELECT e.src AS mission_id,max(coalesce("
            "coalesce(n.query_payload,convert_from(n.payload,'UTF8')::jsonb)->>'at',n.created_at)) AS stamp "
            "FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id "
            "AND n.project_id=e.project_id AND n.id=e.dst WHERE e.workspace_id=%s AND e.project_id=%s "
            "AND e.id>%s AND e.id<=%s AND e.query_work AND e.kind='asserted' AND e.type='produced' "
            "AND n.source_order<=%s AND n.type='Event' "
            "AND coalesce(n.query_payload,convert_from(n.payload,'UTF8')::jsonb)->>'kind'='workflow.transition' "
            "GROUP BY e.src")
# A page's range holds at most the limit's produced edges, so the limit never
# drops a mission; it only bounds the statement.
ACTIVITY_PAGE = ACTIVITY + " LIMIT %s"


def mission_rows(graph, identities):

    result = []
    for offset in range(0, len(identities), 1000):
        result.extend(graph.mission_rows(mission_ids=identities[offset:offset+1000], limit=1000))
    return result


def snapshot(graph):
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        row = conn.execute('SELECT node_position,edge_position FROM graph_heads WHERE workspace_id=%s',
            (graph.scope.workspace,)).fetchone()
        return {'snapshot_node_rowid': row['node_position'], 'snapshot_edge_id': row['edge_position']}


def dependency_key(graph, boundary):
    """Ignore unrelated history while retaining the cursor's exact boundary."""
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        current = snapshot(graph)
        if any(boundary[key] > current[key] for key in current):
            raise StorageError('storage.work_snapshot_invalid')
        row = conn.execute("SELECT (SELECT coalesce(max(source_order),0) FROM graph_nodes "
            "WHERE workspace_id=%s AND project_id=%s AND source_order<=%s "
            "AND type IN ('Idea','Conversation','Mission')) AS nodes, "
            "(SELECT coalesce(max(e.id),0) FROM graph_edges e WHERE e.workspace_id=%s AND e.project_id=%s "
            "AND e.id<=%s AND e.query_work AND e.query_source_order<=%s AND e.query_target_order<=%s) AS edges",
            (graph.scope.workspace, graph.project, boundary['snapshot_node_rowid'], graph.scope.workspace,
             graph.project, boundary['snapshot_edge_id'], boundary['snapshot_node_rowid'], boundary['snapshot_node_rowid'])).fetchone()
        return row['nodes'], row['edges']


def facts(graph, boundary, edge_types, *, after=None):
    after = after or {'snapshot_node_rowid': 0, 'snapshot_edge_id': 0}
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        scope = (graph.scope.workspace, graph.project)
        nodes = list(complete_rows(conn, f"SELECT {PROJECTED_NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND source_order>%s AND source_order<=%s AND type IN ('Idea','Conversation','Mission') ORDER BY source_order",
            (*scope, after['snapshot_node_rowid'], boundary['snapshot_node_rowid'])))
        edges = list(complete_rows(conn, "SELECT src,dst,type FROM graph_edges WHERE workspace_id=%s AND project_id=%s "
            "AND id>%s AND id<=%s AND query_work AND kind='asserted' AND type=ANY(%s) ORDER BY id",
            (*scope, after['snapshot_edge_id'], boundary['snapshot_edge_id'], list(edge_types))))

        # Materialize each scoped input once. A join over the RLS-protected base
        # tables can repeatedly scan/decode Event history on imported datasets.
        # Every edge follows its target node. Only newly appended produced
        # edges can add activity, including a new link to an older Event.
        activity = list(complete_rows(conn, ACTIVITY,
            (*scope, after['snapshot_edge_id'], boundary['snapshot_edge_id'], boundary['snapshot_node_rowid'])))

        return nodes, edges, {row['mission_id']: row['stamp'] for row in activity}


def hydration(boundary):
    """Unpublished progress of one cold facts() read at boundary."""
    return {'boundary': dict(boundary), 'nodes': [], 'edges': [], 'activity': {},
            'after': {'nodes': 0, 'edges': 0, 'activity': 0}}


def _page(graph, query, parameters):
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return list(complete_rows(conn, query, parameters))


def hydrate(graph, progress, edge_types):
    """Finish a cold facts() read at progress['boundary'] in LIMIT-bounded pages.

    Each page is its own short read. Its rows join progress only once the whole
    page arrived, so a failed page leaves the completed pages for the next call
    to continue after. Positions at or below the boundary never change, so
    pages read in separate snapshots compose into the same facts.
    """
    boundary, after, limit = progress['boundary'], progress['after'], HYDRATION_PAGE_ROWS
    scope = (graph.scope.workspace, graph.project)
    while after['nodes'] is not None:
        rows = _page(graph, NODE_PAGE, (*scope, after['nodes'], boundary['snapshot_node_rowid'], limit))
        progress['nodes'].extend(rows)
        after['nodes'] = rows[-1]['source_order'] if len(rows) == limit else None
    while after['edges'] is not None:
        rows = _page(graph, EDGE_PAGE, (*scope, after['edges'], boundary['snapshot_edge_id'], list(edge_types), limit))
        progress['edges'].extend({'src': row['src'], 'dst': row['dst'], 'type': row['type']} for row in rows)
        after['edges'] = rows[-1]['id'] if len(rows) == limit else None
    while after['activity'] is not None:
        # Group one range of at most `limit` produced edges at a time; a
        # mission's latest transition is the max over its ranges.
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            produced = conn.execute(PRODUCED_PAGE, (*scope, after['activity'], boundary['snapshot_edge_id'], limit)).fetchone()
            rows = list(complete_rows(conn, ACTIVITY_PAGE, (*scope, after['activity'], produced['last'],
                boundary['snapshot_node_rowid'], limit))) if produced['edges'] else []
        activity = progress['activity']
        for row in rows:
            mission, stamp = row['mission_id'], row['stamp']
            activity[mission] = max(activity[mission], stamp) if mission in activity else stamp
        after['activity'] = produced['last'] if produced['edges'] == limit else None
    return progress['nodes'], progress['edges'], progress['activity']
