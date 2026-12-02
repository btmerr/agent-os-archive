"""Native selection and atomic retention of system-health cards."""

from agentos.graph import _node
from .graph import NODE_COLUMNS
from .query_documents import literal_clause, read_scope

_KIND = "AND convert_from(payload,'UTF8')::jsonb->>'kind'=%s "


def recent(graph, kind, limit):
    """Recent Decisions of one system-health kind, newest first."""
    with read_scope(graph) as conn:
        rows = conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Decision' " + literal_clause(conn, graph.scope, graph.project, "Decision", "kind", kind)
            + _KIND + "ORDER BY id DESC LIMIT %s", (graph.scope.workspace, graph.project, kind, limit)).fetchall()
        return [_node(row) for row in rows]


def open_decisions(graph, kinds):
    """Unanswered Decisions of the given kinds, oldest first, in one read.

    The ceremony auto-answer sweep loaded all 7,691 Decisions and asked once
    per ceremony card whether it was answered, about 2,000 neighbor reads
    every five minutes for one open card (worker thread dumps, 2026-11-26).
    """
    kinds = sorted(set(kinds))
    with read_scope(graph) as conn:
        from .query_documents import available
        indexed = ("AND query_kind=ANY(ARRAY(SELECT md5(value) FROM unnest(%s::text[]) value)) "
                   if available(conn, graph.scope, graph.project, "Decision") else "")
        rows = conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes n WHERE n.workspace_id=%s "
            "AND n.project_id=%s AND n.type='Decision' " + indexed
            + "AND convert_from(n.payload,'UTF8')::jsonb->>'kind'=ANY(%s) AND NOT EXISTS (SELECT 1 FROM graph_edges e "
            "WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.dst=n.id "
            "AND e.type='answers' AND e.kind='asserted') ORDER BY n.id",
            (graph.scope.workspace, graph.project, *([kinds] if indexed else []), kinds)).fetchall()
        return [_node(row) for row in rows]


def retain(graph, payload):
    """One Decision per (kind, episode): the first writer wins inside the workspace transaction."""
    with graph.transaction() as tx:
        row = tx.conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Decision' "
            + literal_clause(tx.conn, tx.scope, tx.project, "Decision", "kind", payload["kind"]) + _KIND
            + "AND convert_from(payload,'UTF8')::jsonb->>'episode'=%s ORDER BY id LIMIT 1",
            (tx.scope.workspace, tx.project, payload["kind"], payload["episode"])).fetchone()
        return tx.require(row["id"]) if row else tx.put_node("Decision", payload, {"creator": "agentos"})
