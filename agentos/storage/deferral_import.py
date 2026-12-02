"""Adopt GitHub retry/delegation evidence without transferring worker authority."""

import json

from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .deferrals import normalized, verify
from .graph import verify as verify_graph
from .journal import append
from .workflow_source import graph_manifest


def import_deferrals(conn, snapshot, scope, *, deferral_projects, anchor_project, blobs):
    """Admin only. Require same-source graph and adopted Missions; retain holds."""
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        if not graph.verify_integrity()["healthy"]:
            raise StorageError("storage.legacy_deferral_graph_unhealthy")
        if {row["name"] for row in source.execute("PRAGMA table_info(github_deferrals)")} != {
                "run_id", "stage", "mission_id", "not_before", "delegated_by", "claimed_at"}:
            raise StorageError("storage.legacy_deferral_schema_mismatch")
        rows = [dict(row) for row in source.execute("SELECT * FROM github_deferrals ORDER BY run_id,stage")]
        if set(deferral_projects) != {(row["run_id"], row["stage"]) for row in rows}:
            raise StorageError("storage.legacy_deferral_mapping_mismatch")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.legacy_deferral_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            for project in {anchor_project, *deferral_projects.values()}:
                require_project(runtime, scope, project, write=True)
            if (runtime.execute("SELECT 1 FROM github_deferrals WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'github_deferral%%' LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.legacy_deferral_target_not_empty")
            manifest = graph_manifest(conn, source, scope.workspace, blobs)
            if not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.legacy_deferral_graph_unhealthy")
            archives = []
            for row in rows:
                current = normalized(row)
                project = deferral_projects[(row["run_id"], row["stage"])]
                run = source.execute("SELECT provenance FROM nodes WHERE id=? AND type='Run'", (row["run_id"],)).fetchone()
                if (run is None or json.loads(run[0]).get("mission") != row["mission_id"]
                        or any(manifest["node_projects"].get(ref) != str(project) for ref in (row["run_id"], row["mission_id"]))
                        or not runtime.execute("SELECT 1 FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                               (scope.workspace, project, row["mission_id"])).fetchone()):
                    raise StorageError("storage.legacy_deferral_binding_mismatch")
                archive = blobs.put_json({"schema": "agentos.legacy-github-deferral.v1", "project": str(project), "row": row})
                position = append(runtime, scope, project, stream="github_deferral:" + json.dumps([row["run_id"], row["stage"]]),
                    version=0, kind="github_deferral.baseline", payload={"current": current, "legacy_ref": archive})
                runtime.execute("INSERT INTO github_deferrals(workspace_id,project_id,run_id,stage,mission_id,not_before,delegated_by,source_position) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)", (scope.workspace, project, row["run_id"], row["stage"],
                    row["mission_id"], row["not_before"], row["delegated_by"], position))
                archives.append(archive)
            append(runtime, scope, anchor_project, stream="legacy:github_deferrals", version=0,
                   kind="github_deferrals.imported", payload={"rows": len(rows), "claims_transferred": False})
        if not verify(conn, scope.workspace, blobs)["equal"]:
            raise StorageError("storage.legacy_deferral_comparison_failed")
        return {"rows": len(rows), "source_archives": archives, "claims_transferred": False,
                "reconciliation_required": len(rows), "work_launched": False, "service_ready": False}
