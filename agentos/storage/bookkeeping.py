"""Historical whole-graph values, separate from current project counters."""

from agentos.ids import content_digest
from .database import StorageError, validate_pair_page
from .bookkeeping_source import retained, TABLES
from .journal import envelopes


def require_coverage(conn):
    if not conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()["complete"]:
        raise StorageError("storage.bookkeeping_visibility_incomplete")


class BookkeepingHistoryStore:
    def __init__(self, database):
        self.database = database

    def page(self, scope, *, after=None, limit=100):
        validate_pair_page(after, limit, error="storage.bookkeeping_page_invalid")
        with self.database.transaction(scope) as conn:
            require_coverage(conn)
            parameters = [scope.workspace]
            query = "SELECT kind,source_key,body,observation_scope,evidence_only,source_position FROM bookkeeping_history WHERE workspace_id=%s"
            if after is not None:
                query += " AND (kind,source_key)>(%s,%s)"
                parameters.extend(after)
            rows = conn.execute(query + " ORDER BY kind,source_key LIMIT %s", (*parameters, limit + 1)).fetchall()
            items = rows[:limit]
            return {"items": items, "next_after": [items[-1]["kind"], items[-1]["source_key"]] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    from psycopg.rows import dict_row

    expected, references, counts = {}, [], dict.fromkeys(TABLES, 0)
    for fact in envelopes(conn, workspace, "bookkeeping.baseline"):
        reference = fact["payload"]["legacy_ref"]
        archive = blobs.read_json(reference)
        body = retained(archive["kind"], archive["row"])
        key = (body["kind"], body["source_key"])
        if (archive["schema"] != "agentos.legacy-bookkeeping.v1" or archive["project"] != fact["project"]
                or fact["version"] != 0 or key in expected or set(fact["payload"]) != {"legacy_ref"}
                or fact["stream"] != "bookkeeping:" + content_digest(list(key))):
            raise StorageError("storage.bookkeeping_archive_mismatch")
        expected[key] = {"project_id": fact["project"], "body": body, "observation_scope": "legacy_graph_wide",
                         "evidence_only": True, "source_position": fact["position"]}
        references.append(reference)
        counts[body["kind"]] += 1
    receipts = list(envelopes(conn, workspace, "bookkeeping.imported"))
    graphs = list(envelopes(conn, workspace, "graph.imported")) if receipts else []
    if receipts and len(graphs) != 1:
        raise StorageError("storage.bookkeeping_graph_manifest_missing")
    manifest_ref = graphs[0]["payload"]["manifest_ref"] if graphs else None
    if (len(receipts) > 1 or expected and not receipts or receipts and receipts[0]["payload"] != {
            "rows": counts, "observation_scope": "legacy_graph_wide", "live_state_adopted": False,
            "graph_manifest_ref": manifest_ref}):
        raise StorageError("storage.bookkeeping_receipt_mismatch")
    if manifest_ref is not None:
        blobs.read(manifest_ref)
        references.append(manifest_ref)
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {(row["kind"], row["source_key"]): {
            "project_id": str(row["project_id"]), **{key: row[key] for key in ("body", "observation_scope", "evidence_only", "source_position")}}
            for row in cursor.execute("SELECT * FROM agentos.bookkeeping_history WHERE workspace_id=%s", (workspace,))}
    if actual != expected:
        raise StorageError("storage.bookkeeping_history_mismatch")
    return {"equal": True, "rows": counts, "references_verified": len(references), "references": references}
