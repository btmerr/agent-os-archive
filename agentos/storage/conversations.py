"""Scoped, versioned conversation navigation with exact graph lineage."""

from .query_pages import complete_rows
from datetime import timezone
import json

from agentos.conversation_history import apply_fact
from .commands import execute
from .database import StorageError, require_project
from .graph import GraphStore
from .journal import append


def _lineage(conn, scope, project, revision):
    # UNION deduplicates cycles. A bounded outer read avoids unbounded lineage
    # transfer; the transaction statement timeout also bounds database work.
    # Each step looks its edge up by key behind OFFSET 0: as a join, cheaper
    # access policies let the planner hash the project's supersedes edges on
    # every step, 2 s for a 300-revision lineage (2026-11-27).
    rows = list(complete_rows(conn, """
        WITH RECURSIVE lineage(id) AS (
          SELECT %s::text UNION
          SELECT e.dst FROM lineage l CROSS JOIN LATERAL (SELECT e.dst FROM graph_edges e
            WHERE e.workspace_id=%s AND e.project_id=%s AND e.src=l.id
            AND e.kind='asserted' AND e.type='supersedes' OFFSET 0) e
        )
        SELECT l.id,n.type,(SELECT count(*) FROM (
          SELECT DISTINCT e.dst FROM graph_edges e WHERE e.workspace_id=%s AND e.project_id=%s
          AND e.src=l.id AND e.kind='asserted' AND e.type='supersedes' LIMIT 2
        ) parents) AS parents
        FROM lineage l LEFT JOIN graph_nodes n ON n.id=l.id AND n.workspace_id=%s AND n.project_id=%s

        """, (revision, scope.workspace, project, scope.workspace, project, scope.workspace, project)))

    if any(row["type"] != "Conversation" or row["parents"] > 1 for row in rows):
        raise StorageError("storage.conversation_lineage_invalid")
    roots = [row["id"] for row in rows if row["parents"] == 0]
    if len(roots) != 1:
        raise StorageError("storage.conversation_lineage_cycle")
    return roots[0], {row["id"] for row in rows}


def _root(conn, scope, project, revision):
    return _lineage(conn, scope, project, revision)[0]


def _state(row):
    return {"conversation_root": row["conversation_root"], "mission_id": row["mission_id"],
            "updated_at": row["updated_at"].astimezone(timezone.utc).isoformat()}


def _view(row):
    return {**_state(row), "revision_id": row["revision_id"], "version": row["version"], "source_position": row["source_position"]}


class ConversationStore:
    def __init__(self, database):
        self.database = database

    def bind(self, scope, project, revision, mission=None, *, expected_version, key):
        """Record navigation only. Approval and workflow adoption remain separate."""
        if type(expected_version) is not int or expected_version < -1:
            raise ValueError("storage.invalid_conversation_version")

        def mutate(conn):
            return self.bind_in_transaction(conn, scope, project, revision, mission, expected_version=expected_version)

        return execute(self.database, scope, project, "conversation.bind", key,
                       {"revision": revision, "mission": mission, "expected_version": expected_version}, mutate)

    def bind_in_transaction(self, conn, scope, project, revision, mission, *, expected_version):
        """Share one authorized transaction with planner mission adoption."""
        require_project(conn, scope, project, write=True)
        root = _root(conn, scope, project, revision)
        if mission is not None and conn.execute(
            "SELECT 1 FROM graph_nodes n JOIN graph_edges e ON e.workspace_id=n.workspace_id AND e.dst=n.id "
            "WHERE n.workspace_id=%s AND n.project_id=%s AND n.id=%s AND n.type='Mission' "
            "AND e.src=%s AND e.project_id=%s AND e.kind='asserted' AND e.type='proposes' LIMIT 1",
            (scope.workspace, project, mission, revision, project)).fetchone() is None:
            raise StorageError("storage.conversation_proposal_binding_missing")
        prior = conn.execute("SELECT * FROM conversation_bindings WHERE workspace_id=%s AND conversation_root=%s FOR UPDATE",
                             (scope.workspace, root)).fetchone()
        if (prior["version"] if prior else -1) != expected_version:
            raise StorageError("storage.conversation_stale_version")
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        current = {"conversation_root": root, "mission_id": mission, "updated_at": now.astimezone(timezone.utc).isoformat()}
        body = {"schema": "agentos.conversation-history.v1", "kind": "conversation.bound", "revision_id": revision,
                "prior": _state(prior) if prior else None, "current": current}
        graph = GraphStore(conn, scope, project)
        event = graph.put_node("Event", body, {"creator": str(scope.principal), "conversation": root})
        graph.put_edge(revision, event.id, "produced")
        version = expected_version + 1
        position = append(conn, scope, project, stream=f"conversation:{root}", version=version,
                          kind="conversation.bound", payload=body)
        row = conn.execute("INSERT INTO conversation_bindings VALUES(%s,%s,%s,%s,%s,%s,%s,%s) "
                           "ON CONFLICT(workspace_id,conversation_root) DO UPDATE SET revision_id=EXCLUDED.revision_id,"
                           "mission_id=EXCLUDED.mission_id,updated_at=EXCLUDED.updated_at,version=EXCLUDED.version,"
                           "source_position=EXCLUDED.source_position RETURNING *",
                           (scope.workspace, project, root, revision, mission, now, version, position)).fetchone()
        return _view(row)

    def get(self, scope, project, root):
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            row = conn.execute("SELECT * FROM conversation_bindings WHERE workspace_id=%s AND project_id=%s AND conversation_root=%s",
                               (scope.workspace, project, root)).fetchone()
            return _view(row) if row else None


def comparison(conn, workspace):
    """Cold administration snapshot; graph/journal integrity is checked separately."""
    from psycopg.rows import dict_row

    states, expected = {}, {}
    with conn.cursor(name="conversation_replay") as cursor:
        cursor.execute("SELECT version,position,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind IN ('conversation.bound','conversation.baseline') ORDER BY position", (workspace,))
        for version, position, raw in cursor:
            body = json.loads(bytes(raw))["payload"]
            root = body["current"]["conversation_root"]
            if version != (expected[root]["version"] + 1 if root in expected else 0):
                raise StorageError("storage.conversation_history_version_gap")
            apply_fact(states, body)
            revision = body.get("legacy_revision_id") if body["kind"] == "conversation.baseline" else body["revision_id"]
            expected[root] = {**states[root], "revision_id": revision, "version": version, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["conversation_root"]: _view(row) for row in cursor.execute(
            "SELECT * FROM agentos.conversation_bindings WHERE workspace_id=%s", (workspace,))}
    different = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not different, "mismatched_rows": different, "current_rows": len(actual)}
