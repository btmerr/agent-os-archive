"""Verify protected source authority against private, hash-bound attestations."""

from .credential_history import digest
from .database import StorageError
from .journal import envelopes
from .security_source import FIELDS, validate


def verify(conn, workspace, blobs):
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cursor:
        stored = {row["source_position"]: row for row in cursor.execute(
            "SELECT * FROM agentos.security_history WHERE workspace_id=%s", (workspace,))}
    seen, counts = set(), {table: 0 for table in FIELDS}
    for fact in envelopes(conn, workspace, "credential.security.baseline"):
        current = stored.get(fact["position"])
        if current is None:
            raise StorageError("storage.security_history_mismatch")
        archive = current["archive"]
        if not isinstance(archive, dict) or set(archive) != {"schema", "project", "table", "row"}:
            raise StorageError("storage.security_archive_mismatch")
        table = archive["table"]
        key, _ = validate(table, archive["row"])
        if (archive["schema"] != "agentos.legacy-security.v1" or archive["project"] != fact["project"]
                or current["source_table"] != table or current["source_key"] != key or current["activated"]
                or fact["version"] != 0 or fact["stream"] != "security:" + digest([table, key])
                or fact["payload"] != {"digest": digest(archive)}):
            raise StorageError("storage.security_archive_mismatch")
        seen.add(fact["position"])
        counts[table] += 1
    imports = list(envelopes(conn, workspace, "credential.security.imported"))
    references = []
    if set(stored) != seen or len(imports) > 1 or seen and not imports:
        raise StorageError("storage.security_history_mismatch")
    if imports:
        payload = imports[0]["payload"]
        graphs = list(envelopes(conn, workspace, "graph.imported"))
        if (len(graphs) != 1 or set(payload) != {"tables", "authority_activated", "graph_manifest_ref"}
                or payload["authority_activated"] is not False or set(payload["tables"]) != set(FIELDS)
                or payload["graph_manifest_ref"] != graphs[0]["payload"]["manifest_ref"]):
            raise StorageError("storage.security_import_mismatch")
        for table, count in counts.items():
            inventory = payload["tables"][table]
            if (set(inventory) != {"present", "rows"} or type(inventory["present"]) is not bool
                    or type(inventory["rows"]) is not int or inventory["rows"] != count
                    or count and not inventory["present"]):
                raise StorageError("storage.security_inventory_mismatch")
        blobs.read(payload["graph_manifest_ref"])
        references.append(payload["graph_manifest_ref"])
    return {"equal": True, "rows": counts, "references": references, "references_verified": len(references),
            "authority_activated": False}
