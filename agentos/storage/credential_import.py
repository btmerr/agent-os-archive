"""Preserve a frozen principal registry under explicit native identity mappings."""

from uuid import UUID

from agentos.postgres_import import _private_snapshot
from .credential_history import bound_principal, digest, verify
from .credential_source import rows
from .database import StorageError
from .journal import append
from .private_import import require_empty
from .workflow_source import graph_manifest


def import_credentials(conn, snapshot, scope, *, principal_mapping, anchor_project, blobs):
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    mapping = dict(principal_mapping)
    with conn.transaction():
        require_empty(conn, scope, anchor_project, "credential")
        with _private_snapshot(snapshot) as source:
            captured = rows(source.operational())
            if (set(mapping) != {row["principal_id"] for row in captured} or len(set(mapping.values())) != len(mapping)
                    or any(not isinstance(mapped, UUID) for mapped in mapping.values())):
                raise StorageError("storage.credential_explicit_identity_mapping_required")
            for legacy, mapped in mapping.items():
                bound_principal(conn, scope.workspace, legacy, mapped)
            if not source.verify_integrity()["healthy"]:
                raise StorageError("storage.credential_graph_unhealthy")
            manifest = blobs.put_json(graph_manifest(conn, source.operational(), scope.workspace, blobs))
            with conn.cursor(row_factory=dict_row) as runtime:
                for row in captured:
                    mapped = mapping[row["principal_id"]]
                    archive = {"schema": "agentos.legacy-credential.v1", "project": str(anchor_project),
                               "row": row, "principal_id": str(mapped)}
                    position = append(runtime, scope, anchor_project, stream=f"credential:{mapped}", version=0,
                                      kind="credential.baseline", payload={"digest": digest(archive)})
                    runtime.execute("INSERT INTO credential_history(workspace_id,legacy_principal_id,principal_id,archive,source_position) "
                                    "VALUES(%s,%s,%s,%s,%s)", (scope.workspace, row["principal_id"], mapped, Jsonb(archive), position))
                append(runtime, scope, anchor_project, stream="legacy:credentials", version=0, kind="credential.imported",
                       payload={"rows": len(captured), "credentials_activated": False, "graph_manifest_ref": manifest})
        verify(conn, scope.workspace, blobs)
        return {"rows": len(captured), "graph_manifest_ref": manifest,
                "credentials_activated": False, "service_ready": False}
