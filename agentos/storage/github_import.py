"""Atomic preservation of GitHub repository links and webhook deduplication."""

from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .github_ledgers import verify
from .github_source import source_rows, current, TABLES
from .graph import verify as graph_integrity
from .journal import append
from .workflow_source import graph_manifest


def import_github(conn, snapshot, scope, *, delivery_projects, repository_projects, anchor_project, blobs):
    """Admin-only adoption; private source payloads never become runtime credentials."""
    from psycopg import sql
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        if not graph.verify_integrity()["healthy"]:
            raise StorageError("storage.github_source_graph_unhealthy")
        rows = source_rows(graph.operational())
        mappings = {"deliveries": dict(delivery_projects), "repositories": dict(repository_projects)}
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        owner = conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not owner or not owner[0]:
            raise StorageError("storage.github_import_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as cursor:
            for project in {anchor_project, *delivery_projects.values(), *repository_projects.values()}:
                require_project(cursor, scope, project, write=True)
            occupied = cursor.execute("SELECT 1 FROM github_webhook_deliveries WHERE workspace_id=%s UNION ALL "
                "SELECT 1 FROM github_repository_links WHERE workspace_id=%s UNION ALL "
                "SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'github_ledger%%' LIMIT 1", (scope.workspace,)*3).fetchone()
            if occupied:
                raise StorageError("storage.github_import_target_not_empty")
            manifest = graph_manifest(conn, graph.operational(), scope.workspace, blobs)
            if not graph_integrity(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.github_target_graph_unhealthy")
            archives = []
            for ledger, table in TABLES.items():
                field = "delivery_id" if ledger == "deliveries" else "repository_id"
                if set(mappings[ledger]) != {row[field] for row in rows[ledger]}:
                    raise StorageError("storage.github_import_mapping_mismatch")
                for row in rows[ledger]:
                    project = mappings[ledger][row[field]]
                    if ledger == "deliveries" and (manifest["node_projects"].get(row["graph_event_id"]) != str(project)
                            or row["repository_id"] in repository_projects and repository_projects[row["repository_id"]] != project):
                        raise StorageError("storage.github_delivery_scope_mismatch")
                    retained = row | {"payload_json": blobs.put(row["payload_json"])} if ledger == "deliveries" else row
                    archive = blobs.put_json({"schema": "agentos.legacy-github-ledger-row.v1", "ledger": ledger,
                                              "project": str(project), "row": retained})
                    state = current(ledger, row)
                    position = append(cursor, scope, project, stream=f"github_ledger:{ledger}:{row[field]}", version=0,
                        kind="github_ledger." + ledger, payload={"current": state, "legacy_ref": archive})
                    record = {"workspace_id": scope.workspace, "project_id": project, **state, "source_position": position}
                    cursor.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(sql.Identifier("agentos", table),
                        sql.SQL(",").join(map(sql.Identifier, record)), sql.SQL(",").join(sql.Placeholder() for _ in record)), list(record.values()))
                    archives.append(archive)
            counts = {ledger: len(values) for ledger, values in rows.items()}
            append(cursor, scope, anchor_project, stream="legacy:github_ledgers", version=0,
                   kind="github_ledgers.imported", payload={"rows": counts, "provider_access_activated": False})
        if not verify(conn, scope.workspace, blobs)["equal"]:
            raise StorageError("storage.github_import_comparison_failed")
        return {"rows": counts, "source_archives": archives, "provider_access_activated": False,
                "work_launched": False, "service_ready": False}
