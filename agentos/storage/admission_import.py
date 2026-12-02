"""Adopt launch reservations, claims and admission evidence as inactive holds."""

from agentos.postgres_import import _private_snapshot
from .admission_holds import verify
from .admission_source import TABLES, source_rows, current
from .database import StorageError, require_project
from .graph import verify as graph_integrity
from .journal import append
from .workflow_source import graph_manifest


def import_admission(conn, snapshot, scope, *, admission_projects, anchor_project, blobs):
    """Import exact bindings; old owners and reservations confer no new authority."""
    from psycopg import sql
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        rows = source_rows(graph.operational())
        if {binding["mission_id"] for _, _, binding in rows} != set(admission_projects):
            raise StorageError("storage.admission_mapping_mismatch")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        owner = conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not owner or not owner[0]:
            raise StorageError("storage.admission_import_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as cursor:
            for project in {anchor_project, *admission_projects.values()}:
                require_project(cursor, scope, project, write=True)
            if cursor.execute("SELECT 1 FROM admission_holds WHERE workspace_id=%s UNION ALL "
                "SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'admission_hold%%' LIMIT 1", (scope.workspace,)*2).fetchone():
                raise StorageError("storage.admission_target_not_empty")
            manifest = graph_manifest(conn, graph.operational(), scope.workspace, blobs)
            if not graph.verify_integrity()["healthy"] or not graph_integrity(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.admission_graph_unhealthy")
            archives, counts = [], dict.fromkeys(TABLES, 0)
            for kind, row, binding in rows:
                mission, project = binding["mission_id"], admission_projects[binding["mission_id"]]
                references = [mission, binding["evidence_id"]]
                if binding["run_evidence_present"]:
                    references.append(row["run_id"])
                native = cursor.execute("SELECT version FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                        (scope.workspace, project, mission)).fetchone()
                if (native is None or any(manifest["node_projects"].get(ref) != str(project) for ref in references if ref is not None)
                        or kind == "reservation" and row["workflow_version"] > native["version"]):
                    raise StorageError("storage.admission_scope_or_version_mismatch")
                state = current(kind, row, binding)
                archive = blobs.put_json({"schema": "agentos.legacy-admission-row.v1", "project": str(project),
                                          "kind": kind, "row": row, "binding": binding})
                position = append(cursor, scope, project, stream=f"admission_hold:{kind}:{state['source_id']}", version=0,
                                  kind="admission_hold.baseline", payload={"current": state, "legacy_ref": archive})
                record = {"workspace_id": scope.workspace, "project_id": project, **state, "source_position": position}
                cursor.execute(sql.SQL("INSERT INTO agentos.admission_holds ({}) VALUES ({})").format(
                    sql.SQL(",").join(map(sql.Identifier, record)), sql.SQL(",").join(sql.Placeholder() for _ in record)), list(record.values()))
                archives.append(archive)
                counts[kind] += 1
            append(cursor, scope, anchor_project, stream="legacy:admission_holds", version=0,
                   kind="admission_holds.imported", payload={"rows": counts, "claims_transferred": False})
        if not verify(conn, scope.workspace, blobs)["equal"]:
            raise StorageError("storage.admission_comparison_failed")
        return {"rows": counts, "source_archives": archives, "claims_transferred": False,
                "reconciliation_required": sum(counts.values()), "work_launched": False, "service_ready": False}
