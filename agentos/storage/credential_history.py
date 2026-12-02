"""Verify private credential authority against hash-bound journal attestations."""

import hashlib

from agentos.ids import canonical_json

from .credential_source import validate
from .database import StorageError
from .journal import envelopes


def digest(archive):
    return hashlib.sha256(canonical_json(archive).encode()).hexdigest()


def bound_principal(conn, workspace, legacy, mapped):
    row = conn.execute("SELECT provider,subject FROM agentos.principals WHERE workspace_id=%s AND id=%s",
                       (workspace, mapped)).fetchone()
    if row != ("legacy-agent-api", legacy):
        raise StorageError("storage.credential_identity_binding_mismatch")


def verify(conn, workspace, blobs):
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["source_position"]: row for row in cursor.execute(
            "SELECT * FROM agentos.credential_history WHERE workspace_id=%s", (workspace,))}
    expected, references, principals, hashes = {}, [], set(), set()
    for fact in envelopes(conn, workspace, "credential.baseline"):
        stored = actual.get(fact["position"])
        if stored is None:
            raise StorageError("storage.credential_history_mismatch")
        archive = stored["archive"]
        if not isinstance(archive, dict) or set(archive) != {"schema", "project", "row", "principal_id"}:
            raise StorageError("storage.credential_archive_mismatch")
        row, mapped = archive["row"], archive["principal_id"]
        validate(row)
        legacy = row["principal_id"]
        if (archive["schema"] != "agentos.legacy-credential.v1" or archive["project"] != fact["project"]
                or fact["version"] != 0 or fact["stream"] != f"credential:{mapped}"
                or fact["payload"] != {"digest": digest(archive)} or legacy in expected
                or stored["legacy_principal_id"] != legacy or str(stored["principal_id"]) != mapped or stored["activated"]
                or mapped in principals or row["token_hash"] in hashes):
            raise StorageError("storage.credential_archive_mismatch")
        bound_principal(conn, workspace, legacy, mapped)
        expected[legacy] = fact["position"]
        principals.add(mapped)
        hashes.add(row["token_hash"])
    imports = list(envelopes(conn, workspace, "credential.imported"))
    graphs = list(envelopes(conn, workspace, "graph.imported")) if imports else []
    if len(imports) > 1 or expected and not imports or imports and len(graphs) != 1:
        raise StorageError("storage.credential_import_mismatch")
    if imports:
        manifest = graphs[0]["payload"]["manifest_ref"]
        if imports[0]["payload"] != {"rows": len(expected), "credentials_activated": False, "graph_manifest_ref": manifest}:
            raise StorageError("storage.credential_import_mismatch")
        blobs.read(manifest)
        references.append(manifest)
    if set(actual) != set(expected.values()):
        raise StorageError("storage.credential_history_mismatch")
    return {"equal": True, "rows": len(expected), "references_verified": len(references), "references": references,
            "credentials_activated": False}
