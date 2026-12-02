"""Bounded project repository discovery for native planning requests."""

from .query_pages import complete_rows
from .database import StorageError, require_project


# Each Mission's root comes from its missions row, which a trigger fills from
# the same document, and only each root's newest Mission opens its document
# for the slug. Idea heads are found from indexes before their documents are
# opened. Decoding every Mission and Idea document took 804 ms on the live
# core against 142 ms this way, with the same rows, 20k calls (2026-11-25). A
# Mission without a current missions row still reads its own document.
INDEXED = """
  WITH missions AS (
    SELECT root,(SELECT s.query_payload #>> '{repository,slug}' FROM graph_nodes s
        WHERE s.workspace_id=%(w)s AND s.project_id=%(p)s AND s.id=newest.id) AS slug,
      created_at AS last_used FROM (
      SELECT DISTINCT ON (root) root,id,created_at FROM (
        SELECT n.id,n.created_at,CASE WHEN m.id IS NOT NULL THEN m.graph_repository_root
          ELSE n.query_payload #>> '{repository,root}' END AS root
        FROM graph_nodes n LEFT JOIN missions m ON m.workspace_id=n.workspace_id
          AND m.project_id=n.project_id AND m.id=n.id AND m.graph_present
        WHERE n.workspace_id=%(w)s AND n.project_id=%(p)s AND n.type='Mission'
      ) parsed WHERE coalesce(root,'')<>'' ORDER BY root,created_at DESC,id DESC) newest
  ), heads AS MATERIALIZED (
    SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%(w)s AND n.project_id=%(p)s AND n.type='Idea'
      AND NOT EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id
        AND e.project_id=n.project_id AND e.dst=n.id AND e.type='supersedes' AND e.kind='asserted')
  ), ideas AS (
    SELECT DISTINCT ON (root) root,created_at AS last_used FROM (
      SELECT i.id,i.created_at,i.root FROM heads h CROSS JOIN LATERAL (
        SELECT n.id,n.created_at,n.query_payload->>'repository_root' AS root FROM graph_nodes n
        WHERE n.workspace_id=%(w)s AND n.project_id=%(p)s AND n.id=h.id OFFSET 0) i
    ) parsed WHERE coalesce(root,'')<>'' ORDER BY root,created_at DESC,id DESC
  ) SELECT root,slug,last_used,true AS mission FROM missions
    UNION ALL SELECT root,NULL,last_used,false FROM ideas
      WHERE NOT EXISTS(SELECT 1 FROM missions m WHERE m.root=ideas.root)
    ORDER BY last_used DESC,root
  """
# Used only while some Mission or Idea has no query document.
DECODED = """
  WITH missions AS (
    SELECT DISTINCT ON (root) root,slug,created_at AS last_used FROM (
      SELECT id,created_at,convert_from(payload,'UTF8')::jsonb #>> '{repository,root}' AS root,
        convert_from(payload,'UTF8')::jsonb #>> '{repository,slug}' AS slug
      FROM graph_nodes WHERE workspace_id=%(w)s AND project_id=%(p)s AND type='Mission'
    ) parsed WHERE coalesce(root,'')<>'' ORDER BY root,created_at DESC,id DESC
  ), ideas AS (
    SELECT DISTINCT ON (root) root,created_at AS last_used FROM (
      SELECT n.id,n.created_at,convert_from(n.payload,'UTF8')::jsonb->>'repository_root' AS root
      FROM graph_nodes n WHERE n.workspace_id=%(w)s AND n.project_id=%(p)s AND n.type='Idea'
        AND NOT EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id
          AND e.project_id=n.project_id AND e.dst=n.id AND e.type='supersedes' AND e.kind='asserted')
    ) parsed WHERE coalesce(root,'')<>'' ORDER BY root,created_at DESC,id DESC
  ) SELECT root,slug,last_used,true AS mission FROM missions
    UNION ALL SELECT root,NULL,last_used,false FROM ideas
      WHERE NOT EXISTS(SELECT 1 FROM missions m WHERE m.root=ideas.root)
    ORDER BY last_used DESC,root
  """

def known(graph):
    from agentos.repo_identity import root_is_reachable_git
    from .query_documents import available
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        # The generated query document is indexed and already parsed; decoding
        # every payload made this read take seconds under load and time out
        # spec submission (293 statement timeouts in the serve log, 2026-09-14).
        indexed = all(available(conn, graph.scope, graph.project, node_type) for node_type in ("Mission", "Idea"))
        rows = list(complete_rows(conn, INDEXED if indexed else DECODED,
                                  {'w': graph.scope.workspace, 'p': graph.project}))
        return [{key: row[key] for key in ('root', 'slug', 'last_used')} for row in rows
                if row['mission'] or root_is_reachable_git(row['root'])]
