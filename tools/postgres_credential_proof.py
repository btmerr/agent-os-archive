"""Disposable credential preservation with no bearer activation or token output."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.graph import Graph
from agentos.storage import credential_import, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.credential_source import rows, validate
from agentos.storage.credential_history import verify as verify_credentials
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.exports import export_project, read_manifest, _stream, _journal_summary
from agentos.storage.legacy import import_graph
from tools.postgres_core_proof import rejected
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli

# Optional extras this proof needs; the release runner reports a missing
# one as unavailable runtime, not as a product failure.
REQUIRED_EXTRAS = (("duckdb", "analytics"),)


def fixture(snapshot, *, owner_column=True):
    with legacy_tables(snapshot) as tx, tx:
        tx.execute("CREATE TABLE agent_principals(principal_id TEXT PRIMARY KEY,token_hash TEXT NOT NULL UNIQUE,"
                   "scope TEXT NOT NULL,expires_at TEXT,created_at TEXT NOT NULL,rotated_at TEXT NOT NULL,revoked_at TEXT"
                   + (",owner INTEGER NOT NULL DEFAULT 0" if owner_column else "") + ")")
        for principal, scope, expiry, revoked, owner in (
                ("owner-device", "full", "2020-01-01T00:00:00Z", None, 1),
                ("revoked-agent", "read-only", None, "2026-09-01T00:00:00Z", 0),
                ("legacy-agent", "full", "unparsed historical expiry", None, 0)):
            values = [principal, hashlib.sha256(("disposable-" + principal).encode()).hexdigest(), scope,
                      expiry, "2020-01-01T00:00:00Z", "2026-08-01T00:00:00Z", revoked]
            if owner_column:
                values.append(owner)
            tx.execute("INSERT INTO agent_principals VALUES(" + ",".join("?" for _ in values) + ")", values)
    return source_rows(snapshot)


def source_rows(snapshot):
    with closing(Graph.open_readonly(snapshot)) as graph:
        return rows(graph.operational())


def mapping(admin, workspace, captured):
    catalog = IdentityAdmin(admin)
    person = catalog.person(workspace, "Explicit disposable identity mapping")
    return {row["principal_id"]: catalog.principal(workspace, person, provider="legacy-agent-api", subject=row["principal_id"])
            for row in captured}


def preserved_rows(admin, workspace):
    return [row[0] for row in admin.execute("SELECT archive->'row' FROM agentos.credential_history "
        "WHERE workspace_id=%s ORDER BY source_position", (workspace,))]


def denied_import_roles(admin, dsn, scope, reader, project, adopt):
    import psycopg
    from psycopg.conninfo import make_conninfo

    rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog = IdentityAdmin(admin)
    catalog.membership(scope.workspace, project, reader, "writer")
    rejected(StorageError, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog.membership(scope.workspace, project, reader, "reader")
    runtime_dsn = make_conninfo(dsn, user="aos_runtime")
    with psycopg.connect(runtime_dsn, autocommit=True) as runtime:
        rejected(StorageError, lambda: adopt(conn=runtime))
    return runtime_dsn


def denied_runtime_history(runtime_dsn, scope, reader, table):
    import psycopg
    from psycopg import sql

    database = Database(runtime_dsn)
    try:
        for actor in (scope, Scope(scope.workspace, reader)):
            for query in (sql.SQL("SELECT * FROM {}"), sql.SQL("UPDATE {} SET activated=true")):
                def denied():
                    with database.transaction(actor) as conn:
                        conn.execute(query.format(sql.Identifier(table)))
                rejected(psycopg.errors.InsufficientPrivilege, denied)
            with database.transaction(actor) as conn:
                assert conn.execute("SELECT body FROM journal WHERE kind LIKE 'credential.%%'").fetchall() == []
    finally:
        database.close()


def private_storage(admin, dsn, runtime_dsn, scope, project, root, blobs, captured):
    import duckdb
    import psycopg
    from psycopg.rows import dict_row

    for path in blobs.root.iterdir():
        body = path.read_bytes()
        assert b'token_hash' not in body
        assert all(row["token_hash"].encode() not in body for row in captured)
    journal = admin.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s", (scope.workspace,)).fetchall()
    assert "token_hash" not in repr(journal)
    assert all(row["token_hash"] not in repr(journal) for row in captured)
    rejected(StorageError, lambda: export_project(dsn, scope, project, root / "admin"))
    # Exercise the content filter without runtime RLS as defense in depth.
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        _stream(conn, scope, project, "journal", "position", 0, root / "admin-stream.jsonl", _journal_summary, time.monotonic() + 10)
    assert "credential." not in (root / "admin-stream.jsonl").read_text()
    first = export_project(runtime_dsn, scope, project, root / "runtime")
    second = export_project(runtime_dsn, scope, project, first.parent, previous=first.name)
    assert all(item["rows"] == 0 for item in read_manifest(second)["files"].values())
    with duckdb.connect() as conn:
        records = conn.execute("SELECT * FROM read_parquet(?)", [str(first / "journal.parquet")]).fetchall()
        assert "credential." not in repr(records) and "legacy_ref" not in repr(records)
        assert "token_hash" not in repr(records)
        assert all(row["token_hash"] not in repr(records) for row in captured)


def prove(binaries):
    import psycopg

    with TemporaryDirectory(prefix="aos-credentials-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        source = root / "closed.sqlite3"
        node = closed_graph(admin, dsn, source, "closed credential source",
                            lambda graph: graph.put_node("Event", {"kind": "fixture"}, {"creator": "fixture"}))
        captured = fixture(source)
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        scope, reader, project, private = scoped_identity(admin, "credential preservation")
        identities = mapping(admin, scope.workspace, captured)
        blobs = BlobStore(root / "archives")
        def adopt(conn=admin, actor=scope, mapped=identities):
            return credential_import.import_credentials(conn, source, actor, principal_mapping=mapped,
                                                        anchor_project=project, blobs=blobs)
        rejected(StorageError, adopt)
        import_graph(admin, source, scope, node_projects={node.id: project}, edge_projects={}, anchor_project=project, blobs=blobs)
        before = recovery.verify(admin, scope.workspace, blobs)
        for bad in ({}, {**identities, "extra": reader}, {key: reader for key in identities},
                    {**identities, "owner-device": reader}):
            rejected(StorageError, lambda: adopt(mapped=bad))
        runtime_dsn = denied_import_roles(admin, dsn, scope, reader, project, adopt)
        # Catalog changes above are explicit fixture setup, not import effects.
        before = recovery.verify(admin, scope.workspace, blobs)
        append = credential_import.append
        def interrupted(*args, **kwargs):
            append(*args, **kwargs)
            raise RuntimeError("fixture credential journal interrupted")
        with patch.object(credential_import, "append", new=interrupted):
            rejected(RuntimeError, adopt)
        assert recovery.verify(admin, scope.workspace, blobs) == before
        assert preserved_rows(admin, scope.workspace) == []
        def wrong_manifest(*args, **kwargs):
            if kwargs["kind"] == "credential.imported":
                kwargs["payload"] = {**kwargs["payload"], "graph_manifest_ref": blobs.put_json({"wrong": "source"})}
            return append(*args, **kwargs)
        with patch.object(credential_import, "append", new=wrong_manifest):
            rejected(StorageError, adopt)
        assert recovery.verify(admin, scope.workspace, blobs) == before
        assert preserved_rows(admin, scope.workspace) == []
        private_storage(admin, dsn, runtime_dsn, scope, project, root / "rollback", blobs, captured)
        report = adopt()
        assert report["rows"] == len(captured) and not report["credentials_activated"]
        assert preserved_rows(admin, scope.workspace) == captured
        private_storage(admin, dsn, runtime_dsn, scope, project, root / "committed", blobs, captured)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
        after = recovery.verify(admin, scope.workspace, blobs)
        assert after["catalog"] == before["catalog"] and after["credential_history"]["equal"]
        rejected(StorageError, adopt)
        denied_runtime_history(runtime_dsn, scope, reader, "credential_history")
        with admin.transaction():
            rejected(psycopg.errors.CheckViolation, lambda: admin.execute("UPDATE agentos.credential_history SET activated=true"))
        with admin.transaction():
            admin.execute("UPDATE agentos.credential_history SET archive='{}'")
            rejected(StorageError, lambda: verify_credentials(admin, scope.workspace, blobs))
            raise psycopg.Rollback()
        assert recovery.verify(admin, scope.workspace, blobs) == after
        references = after["credential_history"]["references"]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references) as (restored, restored_blobs):
            assert preserved_rows(restored, scope.workspace) == captured
            for change in ("DELETE FROM agentos.credential_history", "UPDATE agentos.credential_history SET archive='{}'"):
                with restored.transaction():
                    restored.execute(change)
                    rejected(StorageError, lambda: verify_credentials(restored, scope.workspace, restored_blobs))
                    raise psycopg.Rollback()
            assert recovery.verify(restored, scope.workspace, restored_blobs) == after
        legacy_variants(admin, dsn, root, source, node.id, captured, blobs)
        return {"exact_private_credential_rows_preserved": True, "explicit_identity_mapping_enforced": True,
                "expiry_revocation_owner_and_old_schema_preserved": True, "credentials_and_memberships_not_activated": True,
                "runtime_table_and_journal_access_denied": True, "interrupted_and_duplicate_imports_refused": True,
                "no_credentials_in_blobs_journal_or_analytics": True,
                "concurrent_adoption_serialized": True, "archive_and_table_drift_refuse_recovery": True,
                "cold_restore": True, "production_connected": False, "tokens_emitted": False}


def legacy_variants(admin, dsn, root, source, node_id, captured, blobs):
    import psycopg

    actor, _, anchor, _ = scoped_identity(admin, "concurrent credentials")
    mapped = mapping(admin, actor.workspace, captured)
    import_graph(admin, source, actor, node_projects={node_id: anchor}, edge_projects={}, anchor_project=anchor, blobs=blobs)
    def race(_):
        with psycopg.connect(dsn, autocommit=True) as conn:
            try:
                credential_import.import_credentials(conn, source, actor, principal_mapping=mapped, anchor_project=anchor, blobs=blobs)
                return True
            except StorageError as exc:
                assert str(exc) == "storage.credential_target_not_empty"
                return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(race, range(2))) == 1
    for present in (False, True):
        snapshot = root / f"old-{present}.sqlite3"
        closed_graph(admin, dsn, snapshot, f"closed old credential source {present}")
        old = fixture(snapshot, owner_column=False) if present else source_rows(snapshot)
        assert all("owner" not in row for row in old)
        actor, _, anchor, _ = scoped_identity(admin, f"old credential schema {present}")
        mapped = mapping(admin, actor.workspace, old)
        import_graph(admin, snapshot, actor, node_projects={}, edge_projects={}, anchor_project=anchor, blobs=blobs)
        def adopt_old():
            return credential_import.import_credentials(admin, snapshot, actor, principal_mapping=mapped, anchor_project=anchor, blobs=blobs)
        report = adopt_old()
        assert preserved_rows(admin, actor.workspace) == old
        rejected(StorageError, adopt_old)
    for fields in ({"token_hash": "not-a-hash"}, {"scope": "admin"}, {"owner": 2}, {"raw_token": "forbidden extra column"}):
        rejected(StorageError, lambda: validate({**captured[0], **fields}))


if __name__ == "__main__":
    proof_cli(prove, __doc__)
