"""Retain device and capability history without reviving any legacy grant."""

from agentos.postgres_import import _private_snapshot
from .credential_history import digest
from .database import StorageError
from .journal import append
from .private_import import require_empty
from .security_history import verify
from .security_source import FIELDS, rows
from .workflow_source import graph_manifest


def import_security(conn, snapshot, scope, *, anchor_project, blobs):
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    with conn.transaction():
        require_empty(conn, scope, anchor_project, "security")
        with _private_snapshot(snapshot) as source:
            captured, inventory = rows(source.operational())
            if not source.verify_integrity()["healthy"]:
                raise StorageError("storage.security_graph_unhealthy")
            manifest = blobs.put_json(graph_manifest(conn, source.operational(), scope.workspace, blobs))
            with conn.cursor(row_factory=dict_row) as runtime:
                for table, records in captured.items():
                    for row in records:
                        key = row[FIELDS[table].split()[0]]
                        archive = {"schema": "agentos.legacy-security.v1", "project": str(anchor_project), "table": table, "row": row}
                        position = append(runtime, scope, anchor_project, stream="security:" + digest([table, key]), version=0,
                                          kind="credential.security.baseline", payload={"digest": digest(archive)})
                        runtime.execute("INSERT INTO security_history(workspace_id,source_table,source_key,archive,source_position) "
                                        "VALUES(%s,%s,%s,%s,%s)", (scope.workspace, table, key, Jsonb(archive), position))
                append(runtime, scope, anchor_project, stream="legacy:security", version=0, kind="credential.security.imported",
                       payload={"tables": inventory, "authority_activated": False, "graph_manifest_ref": manifest})
        verify(conn, scope.workspace, blobs)
        return {"tables": inventory, "graph_manifest_ref": manifest, "authority_activated": False, "service_ready": False}
