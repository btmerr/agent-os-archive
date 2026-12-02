"""Verified, create-only adoption of closed SQLite graph history into native stores.

Project mappings must be complete and explicit. Operational ledgers and
credentials are not imported here; this is not a runnable-service migration.
"""

import hashlib

from agentos.postgres_import import _private_snapshot, _source_rows, _row_digest, _COLUMNS, _BYTE_COLUMNS
from .database import StorageError, require_project
from .graph import verify
from .journal import append


def import_graph(conn, snapshot, scope, *, node_projects, edge_projects, anchor_project, blobs):
    """Administration connection only; import and anchor commit or roll back together."""
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as source, conn.transaction():
        integrity = source.verify_integrity()
        if not integrity["healthy"]:
            raise StorageError("storage.legacy_integrity_failed")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            for project in {anchor_project, *node_projects.values(), *edge_projects.values()}:
                require_project(runtime, scope, project, write=True)
            head = runtime.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE",
                                   (scope.workspace,)).fetchone()
            occupied = runtime.execute("SELECT 1 FROM graph_nodes WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
            noncatalog = runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind<>'catalog.changed' LIMIT 1",
                                         (scope.workspace,)).fetchone()
            if head is None or noncatalog or occupied:
                raise StorageError("storage.legacy_target_not_empty")
            copied = {}
            for table, mapping in (("nodes", node_projects), ("edges", edge_projects)):
                copied[table] = _copy(source.operational(), conn, scope.workspace, table, mapping)
            invalid = runtime.execute("SELECT 1 FROM graph_edges e JOIN graph_nodes s ON s.workspace_id=e.workspace_id AND s.id=e.src "
                                      "JOIN graph_nodes d ON d.workspace_id=e.workspace_id AND d.id=e.dst "
                                      "WHERE e.workspace_id=%s AND e.kind='asserted' AND e.type='supersedes' "
                                      "AND (s.type='Conversation' OR d.type='Conversation') "
                                      "AND (s.type<>d.type OR s.project_id<>d.project_id OR e.project_id<>s.project_id) LIMIT 1",
                                      (scope.workspace,)).fetchone()
            if invalid:
                raise StorageError("storage.legacy_conversation_scope_mismatch")
            last_node = runtime.execute("SELECT source_order,chain_hash,envelope_chain_hash FROM graph_nodes "
                                        "WHERE workspace_id=%s ORDER BY source_order DESC LIMIT 1", (scope.workspace,)).fetchone()
            last_edge = runtime.execute("SELECT chain_hash FROM graph_edges WHERE workspace_id=%s AND kind='asserted' "
                                        "ORDER BY id DESC LIMIT 1", (scope.workspace,)).fetchone()
            edge_position = runtime.execute("SELECT coalesce(max(id),0) AS last FROM graph_edges WHERE workspace_id=%s",
                                            (scope.workspace,)).fetchone()["last"]
            runtime.execute("UPDATE graph_heads SET node_position=%s,node_hash=%s,envelope_hash=%s,edge_position=%s,edge_hash=%s "
                            "WHERE workspace_id=%s", (last_node["source_order"] if last_node else 0,
                            last_node["chain_hash"] or "" if last_node else "",
                            last_node["envelope_chain_hash"] or "" if last_node else "",
                            edge_position, last_edge["chain_hash"] or "" if last_edge else "", scope.workspace))
            native = verify(conn, scope.workspace)
            if not native["healthy"]:
                raise StorageError("storage.legacy_target_integrity_failed")
            manifest = {"schema": "agentos.legacy-graph-manifest.v1", "tables": copied,
                        "node_projects": {key: str(value) for key, value in node_projects.items()},
                        "edge_projects": {str(key): str(value) for key, value in edge_projects.items()},
                        "legacy_meta": dict(source.operational().execute("SELECT key,value FROM meta ORDER BY key"))}
            reference = blobs.put_json(manifest)
            append(runtime, scope, anchor_project, stream="legacy:graph", version=0, kind="graph.imported",
                   payload={"manifest_ref": reference, "tables": copied, "operational_tables_imported": False})
            return {"tables": copied, "manifest_ref": reference, "healthy": True,
                    "operational_tables_imported": False, "service_ready": False}


def _copy(source, target, workspace, table, projects):
    from psycopg import sql

    columns = [name for name, _ in _COLUMNS[table]]
    query = sql.SQL("COPY {} ({}) FROM STDIN").format(sql.Identifier("agentos", "graph_" + table),
            sql.SQL(",").join(map(sql.Identifier, ["workspace_id", "project_id", *columns])))
    count, digest = 0, hashlib.sha256()
    with target.cursor().copy(query) as copy:
        for row in _source_rows(source, table):
            identity = row["id"]
            if identity not in projects:
                raise StorageError("storage.legacy_project_mapping_missing")
            _row_digest(digest, tuple(row))
            values = tuple(row[name].encode("utf-8") if name in _BYTE_COLUMNS else row[name] for name in columns)
            copy.write_row((workspace, projects[identity], *values))
            count += 1
    if count != len(projects):
        raise StorageError("storage.legacy_project_mapping_extra")
    copied, target_digest = 0, hashlib.sha256()
    with target.cursor(name="verify_import_" + table) as cursor:
        cursor.execute(sql.SQL("SELECT {} FROM {} WHERE workspace_id=%s ORDER BY {}").format(
            sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier("agentos", "graph_" + table),
            sql.Identifier(columns[0])), (workspace,))
        for row in cursor:
            _row_digest(target_digest, tuple(bytes(value).decode("utf-8") if name in _BYTE_COLUMNS else value
                                            for name, value in zip(columns, row)))
            copied += 1
    if count != copied or digest.digest() != target_digest.digest():
        raise StorageError("storage.legacy_copy_mismatch")
    return {"rows": count, "sha256": digest.hexdigest()}
