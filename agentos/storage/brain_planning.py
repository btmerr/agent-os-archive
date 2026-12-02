"""Resolve Brain planning outcomes within one authenticated project."""

from .query_pages import complete_rows
from collections.abc import Mapping

from .database import StorageError, require_project


def unanswered_conversations(graph):
    """Filter pending question batches before the project materialization bound."""
    from agentos.graph import _node
    from .query_documents import available, read_scope
    with read_scope(graph) as conn:
        # Decoding every Conversation payload grows with transcript size; the
        # stored document answers the same predicate when every row has one.
        indexed = available(conn, graph.scope, graph.project, 'Conversation')
        document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::json"
        rows = list(complete_rows(conn, "SELECT * FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Conversation' "
            f"AND {document} #>> '{{planning_interview,question_batch}}' IS NOT NULL "
            f"AND {document} #>> '{{planning_interview,owner_answer}}' IS NULL "
            "ORDER BY id ", (graph.scope.workspace, graph.project)))

        return [_node(row) for row in rows]


def merged_mission_ids(graph):
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = list(complete_rows(conn, "SELECT id FROM missions WHERE workspace_id=%s AND project_id=%s "
            "AND state='MERGED' ORDER BY id ", (graph.scope.workspace, graph.project)))

        return {row['id'] for row in rows}


def plan_result(graph, result, *, idea_id=None):
    if not isinstance(result, Mapping):
        return None
    identity = result.get('mission_id')
    if isinstance(identity, str) and identity:
        return identity
    job_id = result.get('job_id')
    if not isinstance(job_id, str) or not job_id:
        return None
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        row = conn.execute("SELECT request_ref,result_ref FROM job_current "
            "WHERE workspace_id=%s AND project_id=%s AND id=%s "
            "AND kind='plan_queued_idea' AND status='done'",
            (graph.scope.workspace, graph.project, job_id)).fetchone()
        if row is None or row['result_ref'] is None:
            return None
        if graph.blobs is None:
            raise StorageError('storage.planning_blobs_required')
        request, settled = (graph.blobs.read_json(row[key]) for key in ('request_ref', 'result_ref'))
        if not isinstance(request, dict) or idea_id is not None and request.get('idea_id') != idea_id:
            return None
        if not isinstance(settled, dict):
            return None
        identity = settled.get('mission_id')
        if isinstance(identity, str) and identity:
            return identity
        return conversation_mission(graph, settled.get('conversation_id'))


def conversation_mission(graph, conversation_id):
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    return max(conversation_mission_ids(graph, [conversation_id]), default=None)


def conversation_mission_ids(graph, conversation_ids):
    """Read family membership as ids, without decoding planning transcripts.

    Each step reads a revision's own supersedes edges by key, each way. An
    OR join over both ends let the planner hash the project's edges on every
    step once access checks became cheap (the lineage walk took 2 s per
    300 revisions that way, 2026-11-27).
    """
    if not conversation_ids:
        return set()
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute("""
            WITH RECURSIVE family(id) AS (
              SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s
                AND id=ANY(%s) AND type='Conversation'
              UNION
              SELECT adjacent.id FROM family f CROSS JOIN LATERAL (
                SELECT e.dst AS id FROM graph_edges e WHERE e.workspace_id=%s AND e.project_id=%s
                  AND e.src=f.id AND e.type='supersedes' AND e.kind='asserted'
                UNION ALL
                SELECT e.src FROM graph_edges e WHERE e.workspace_id=%s AND e.project_id=%s
                  AND e.dst=f.id AND e.type='supersedes' AND e.kind='asserted' OFFSET 0) adjacent
              JOIN graph_nodes n ON n.workspace_id=%s AND n.project_id=%s
                AND n.id=adjacent.id AND n.type='Conversation'
            ), bounded AS MATERIALIZED (SELECT id FROM family )
            SELECT DISTINCT n.id AS mission_id
            FROM bounded f JOIN graph_edges e ON e.src=f.id
            JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id
              AND n.id=e.dst AND n.type='Mission'
            WHERE e.workspace_id=%s AND e.project_id=%s AND e.type='proposes' AND e.kind='asserted'
            """, (graph.scope.workspace, graph.project, list(conversation_ids),
                  *(graph.scope.workspace, graph.project) * 3,
                  graph.scope.workspace, graph.project)).fetchall()

        return {row['mission_id'] for row in rows}
