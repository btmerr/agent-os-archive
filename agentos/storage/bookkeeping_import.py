"""Preserve legacy global bookkeeping without seeding project execution state."""

from agentos.ids import content_digest
from agentos.postgres_import import _private_snapshot
from .bookkeeping import require_coverage, verify
from .bookkeeping_source import rows, retained
from .database import StorageError, require_project
from .graph import verify as verify_graph
from .journal import append
from .workflow_source import graph_manifest


def import_bookkeeping(conn, snapshot, scope, *, anchor_project, blobs):
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        captured = rows(source)
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.bookkeeping_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            require_project(runtime, scope, anchor_project, write=True)
            require_coverage(runtime)
            if (runtime.execute("SELECT 1 FROM bookkeeping_history WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'bookkeeping.%%' LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.bookkeeping_target_not_empty")
            manifest_ref = blobs.put_json(graph_manifest(conn, source, scope.workspace, blobs))
            if not graph.verify_integrity()["healthy"] or not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.bookkeeping_graph_unhealthy")
            references = []
            for kind, group in captured.items():
                for row in group:
                    body = retained(kind, row)
                    reference = blobs.put_json({"schema": "agentos.legacy-bookkeeping.v1", "project": str(anchor_project),
                                                "kind": kind, "row": row})
                    # Journal readers can lack whole-workspace visibility. Keep
                    # the global values in the protected table/private archive.
                    position = append(runtime, scope, anchor_project, stream="bookkeeping:" + content_digest([kind, body["source_key"]]),
                                      version=0, kind="bookkeeping.baseline", payload={"legacy_ref": reference})
                    runtime.execute("INSERT INTO bookkeeping_history VALUES(%s,%s,%s,%s,%s,'legacy_graph_wide',true,%s)",
                                    (scope.workspace, anchor_project, kind, body["source_key"], Jsonb(body), position))
                    references.append(reference)
            counts = {kind: len(group) for kind, group in captured.items()}
            append(runtime, scope, anchor_project, stream="legacy:bookkeeping", version=0, kind="bookkeeping.imported",
                   payload={"rows": counts, "observation_scope": "legacy_graph_wide", "live_state_adopted": False,
                            "graph_manifest_ref": manifest_ref})
        verify(conn, scope.workspace, blobs)
        return {"rows": counts, "source_archives": references, "observation_scope": "legacy_graph_wide",
                "graph_manifest_ref": manifest_ref, "live_state_adopted": False, "service_ready": False}
