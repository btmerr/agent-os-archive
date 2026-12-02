"""Preserve legacy prompt rows and compressed bytes without inventing Run links."""

from .artifact_source import snapshot, read_file, decode
from .database import StorageError, require_project
from .journal import append, envelopes

SCHEMA = "agentos.legacy-artifact-row.v1"


def import_artifacts(conn, root, scope, *, artifact_projects, anchor_project, blobs):
    """Admin-only atomic import of one closed index; no capture or execution."""
    from psycopg.rows import dict_row

    mappings = dict(artifact_projects)
    with conn.transaction():
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        owner = conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not owner or not owner[0]:
            raise StorageError("storage.artifact_import_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as cursor:
            for project in {anchor_project, *mappings.values()}:
                require_project(cursor, scope, project, write=True)
            if cursor.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind IN "
                              "('artifact.baseline','artifacts.imported','artifact_set.baseline','artifact_sets.imported') LIMIT 1", (scope.workspace,)).fetchone():
                raise StorageError("storage.artifact_import_target_not_empty")
            with snapshot(root) as (index, rows):
                if set(mappings) != {row["digest"] for row in rows}:
                    raise StorageError("storage.artifact_import_mapping_mismatch")
                references = []
                for row in rows:
                    digest = row["digest"].removeprefix("sha256:")
                    compressed = read_file(root, ("artifacts", digest[:2], digest))
                    decode(row, compressed)
                    reference = blobs.put_json({"schema": SCHEMA, "project": str(mappings[row["digest"]]),
                                                "row": row, "compressed_ref": blobs.put(compressed)})
                    append(cursor, scope, mappings[row["digest"]], stream="legacy_artifact:" + row["digest"], version=0,
                           kind="artifact.baseline", payload={"digest": row["digest"], "legacy_ref": reference})
                    references.append(reference)
                index_ref = blobs.put(index)
                append(cursor, scope, anchor_project, stream="legacy:artifacts", version=0, kind="artifacts.imported",
                       payload={"rows": len(rows), "index_ref": index_ref, "run_links_inferred": False})
                verified = verify(conn, scope.workspace, blobs)
                if verified["rows"] != len(rows):
                    raise StorageError("storage.artifact_import_comparison_failed")
        return {"rows": len(rows), "index_ref": index_ref, "source_archives": references,
                "run_links_inferred": False, "unindexed_files_imported": False, "service_ready": False}


def verify(conn, workspace, blobs):
    """Compare every adopted row with the exact archived index and compressed body."""
    import sqlite3
    from .artifact_sets import verify as verify_sets

    expected, references = {}, 0
    for fact in envelopes(conn, workspace, "artifact.baseline"):
        payload = fact["payload"]
        archive = blobs.read_json(payload["legacy_ref"])
        row = archive["row"]
        if (archive["schema"] != SCHEMA or archive["project"] != fact["project"]
                or row["digest"] != payload["digest"] or fact["version"] != 0 or row["digest"] in expected):
            raise StorageError("storage.legacy_artifact_archive_mismatch")
        decode(row, blobs.read(archive["compressed_ref"]))
        expected[row["digest"]] = row
        references += 2
    receipts = list(envelopes(conn, workspace, "artifacts.imported"))
    if not receipts and not expected:
        return verify_sets(conn, workspace, blobs)
    if len(receipts) != 1 or receipts[0]["payload"]["rows"] != len(expected) or receipts[0]["payload"]["run_links_inferred"] is not False:
        raise StorageError("storage.legacy_artifact_receipt_mismatch")
    source = sqlite3.connect(":memory:")
    try:
        source.deserialize(blobs.read(receipts[0]["payload"]["index_ref"]))
        source.row_factory = sqlite3.Row
        actual = {row["digest"]: dict(row) for row in source.execute("SELECT * FROM artifacts")}
        if actual != expected:
            raise StorageError("storage.legacy_artifact_index_mismatch")
    finally:
        source.close()
    sets = verify_sets(conn, workspace, blobs)
    return {"rows": len(expected) + sets['rows'], "references_verified": references + 1 + sets['references_verified']}


def load(conn, scope, project, digest, blobs):
    """Read a single adopted body only after checking project access."""
    import json

    require_project(conn, scope, project)
    row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s "
                       "AND stream=%s AND kind='artifact.baseline'", (scope.workspace, project, "legacy_artifact:" + digest)).fetchone()
    if row is None:
        from .artifact_sets import load as load_set
        return load_set(conn, scope, project, digest, blobs)
    archive = blobs.read_json(json.loads(bytes(row["body"]))["payload"]["legacy_ref"])
    if archive["schema"] != SCHEMA or archive["project"] != str(project) or archive["row"]["digest"] != digest:
        raise StorageError("storage.legacy_artifact_archive_mismatch")
    return decode(archive["row"], blobs.read(archive["compressed_ref"]))
