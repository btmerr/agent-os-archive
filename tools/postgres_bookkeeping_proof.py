"""Disposable preservation and access checks for global historical bookkeeping."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import Graph
from agentos.storage import recovery, schema
from agentos.storage.blobs import BlobStore
from agentos.storage.bookkeeping import BookkeepingHistoryStore, verify
from agentos.storage.bookkeeping_import import import_bookkeeping
from agentos.storage.bookkeeping_source import rows
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.legacy import import_graph
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.queue_groom import latest
from agentos.storage.service_observations import counter
from tools.postgres_core_proof import rejected
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def fixture(snapshot):
    with legacy_tables(snapshot) as tx, tx:
        tx.execute("CREATE TABLE IF NOT EXISTS service_counters(name TEXT PRIMARY KEY,value INTEGER NOT NULL)")
        tx.execute("CREATE TABLE IF NOT EXISTS queue_groom_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
                   "heartbeat_at TEXT NOT NULL,observation_json TEXT NOT NULL,accepted_fingerprint TEXT)")
        tx.executemany("INSERT OR REPLACE INTO service_counters VALUES(?,?)",
                       [("historical-total", 17), ("negative-retained", -2), ("zero-retained", 0)])
        tx.execute("INSERT OR REPLACE INTO queue_groom_state VALUES(1,?,?,?)",
                   ("unparsed legacy time", "{ malformed historical observation\n", None))
    with closing(Graph.open_readonly(snapshot)) as graph:
        return rows(graph.operational())


def exercise(dsn, admin, root, identity):
    import psycopg
    from psycopg.conninfo import make_conninfo

    scope, reader, project, private = identity
    snapshot = root / "bookkeeping.sqlite3"
    first, second = closed_graph(admin, dsn, snapshot, "closed bookkeeping source", lambda graph: (
        graph.put_node("Event", {"kind": "fixture.public"}, {"creator": "fixture"}),
        graph.put_node("Event", {"kind": "fixture.private"}, {"creator": "fixture"})))
    captured = fixture(snapshot)
    source_digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    blobs = BlobStore(root / "bodies")
    def adopt(conn=admin, actor=scope):
        return import_bookkeeping(conn, snapshot, actor, anchor_project=project, blobs=blobs)
    rejected(StorageError, adopt)
    imported_graph = import_graph(admin, snapshot, scope, node_projects={first.id: project, second.id: private},
                                  edge_projects={}, anchor_project=project, blobs=blobs)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog = IdentityAdmin(admin)
    catalog.membership(scope.workspace, project, reader, "writer")
    rejected(StorageError, lambda: adopt(actor=Scope(scope.workspace, reader)))
    catalog.membership(scope.workspace, project, reader, "reader")
    before = recovery.verify(admin, scope.workspace, blobs)
    with psycopg.connect(make_conninfo(dsn, user="aos_runtime"), autocommit=True) as runtime:
        rejected(StorageError, lambda: adopt(conn=runtime))
    from agentos.storage.bookkeeping_import import append
    def fail_after_journal(*args, **kwargs):
        append(*args, **kwargs)
        raise RuntimeError("fixture import interrupted")
    with patch("agentos.storage.bookkeeping_import.append", side_effect=fail_after_journal):
        rejected(RuntimeError, adopt)
    assert recovery.verify(admin, scope.workspace, blobs) == before
    def wrong_source(*args, **kwargs):
        if kwargs["kind"] == "bookkeeping.imported":
            kwargs["payload"] = kwargs["payload"] | {"graph_manifest_ref": blobs.put_json({"wrong": "source"})}
        return append(*args, **kwargs)
    with patch("agentos.storage.bookkeeping_import.append", side_effect=wrong_source):
        rejected(StorageError, adopt)
    assert recovery.verify(admin, scope.workspace, blobs) == before
    report = adopt()
    assert report["graph_manifest_ref"] == imported_graph["manifest_ref"]
    rejected(StorageError, adopt)
    assert report["rows"] == {kind: len(group) for kind, group in captured.items()}
    archives = [blobs.read_json(ref) for ref in report["source_archives"]]
    assert {kind: [item["row"] for item in archives if item["kind"] == kind] for kind in captured} == captured
    assert not report["live_state_adopted"] and report["observation_scope"] == "legacy_graph_wide"
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == source_digest
    database = Database(make_conninfo(dsn, user="aos_runtime"))
    try:
        store = BookkeepingHistoryStore(database)
        first_page = store.page(scope, limit=2)
        second_page = store.page(scope, after=first_page["next_after"], limit=2)
        items = first_page["items"] + second_page["items"]
        assert len(items) == 4 and second_page["next_after"] is None
        assert all(row["evidence_only"] and row["observation_scope"] == "legacy_graph_wide" for row in items)
        groom = next(row for row in items if row["kind"] == "queue_groom")
        assert groom["body"]["observation_json_valid"] is False
        partial = Scope(scope.workspace, reader)
        rejected(StorageError, lambda: store.page(partial))
        with database.transaction(partial) as conn:
            assert conn.execute("SELECT count(*) AS n FROM bookkeeping_history").fetchone()["n"] == 0
            assert conn.execute("SELECT body FROM journal WHERE kind LIKE 'bookkeeping.%%'").fetchall() == []
            assert conn.execute("SELECT body FROM journal WHERE kind='graph.imported'").fetchall()
        for verb in ("DELETE FROM", "INSERT INTO", "UPDATE"):
            def refused_write():
                with database.transaction(scope) as conn:
                    suffix = " SELECT * FROM bookkeeping_history" if verb == "INSERT INTO" else " SET body=body" if verb == "UPDATE" else ""
                    conn.execute(verb + " bookkeeping_history" + suffix)
            rejected(psycopg.errors.InsufficientPrivilege, refused_write)
        native = ProjectGraph(database, scope, project)
        assert counter(native, "historical-total") == 0 and latest(native) is None
        catalog = IdentityAdmin(admin)
        catalog.membership(scope.workspace, private, reader, "reader")
        assert store.page(partial)["items"] == items
        with database.transaction(partial) as conn:
            assert conn.execute("SELECT count(*) AS n FROM journal WHERE kind LIKE 'bookkeeping.%%'").fetchone()["n"] == 5
        foreign, _, _, _ = scoped_identity(admin, "other workspace")
        assert store.page(foreign)["items"] == []
    finally:
        database.close()
    with admin.transaction():
        admin.execute("SAVEPOINT fixture_drift")
        admin.execute("UPDATE agentos.bookkeeping_history SET body='{}' WHERE workspace_id=%s", (scope.workspace,))
        rejected(StorageError, lambda: verify(admin, scope.workspace, blobs))
        admin.execute("ROLLBACK TO SAVEPOINT fixture_drift")
    with admin.transaction():
        try:
            admin.execute("UPDATE agentos.bookkeeping_history SET evidence_only=false WHERE workspace_id=%s", (scope.workspace,))
        except psycopg.errors.CheckViolation:
            raise psycopg.Rollback()
        raise AssertionError("historical bookkeeping accepted as live")
    archive_path = blobs.path(report["source_archives"][0]["sha256"])
    original = archive_path.read_bytes()
    archive_path.write_bytes(b"corrupt fixture body")
    rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
    archive_path.write_bytes(original)

    concurrent, _, concurrent_project, concurrent_private = scoped_identity(admin, "concurrent bookkeeping import")
    import_graph(admin, snapshot, concurrent, node_projects={first.id: concurrent_project, second.id: concurrent_private},
                 edge_projects={}, anchor_project=concurrent_project, blobs=blobs)
    def race(_):
        try:
            with psycopg.connect(dsn, autocommit=True) as connection:
                import_bookkeeping(connection, snapshot, concurrent, anchor_project=concurrent_project, blobs=blobs)
            return True
        except StorageError as exc:
            assert str(exc) == "storage.bookkeeping_target_not_empty"
            return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(race, range(2))) == 1

    empty_snapshot = root / "empty-bookkeeping.sqlite3"
    closed_graph(admin, dsn, empty_snapshot, "closed empty bookkeeping source")
    with closing(Graph.open_readonly(empty_snapshot)) as graph:
        assert rows(graph.operational()) == {"counter": [], "queue_groom": []}
    empty, _, anchor, _ = scoped_identity(admin, "absent lazy bookkeeping tables")
    import_graph(admin, empty_snapshot, empty, node_projects={}, edge_projects={}, anchor_project=anchor, blobs=blobs)
    def import_empty():
        return import_bookkeeping(admin, empty_snapshot, empty, anchor_project=anchor, blobs=blobs)
    assert import_empty()["rows"] == {"counter": 0, "queue_groom": 0}
    rejected(StorageError, import_empty)
    assert recovery.verify(admin, empty.workspace, blobs)["healthy"]
    return blobs


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from agentos.storage import bookkeeping_schema
    from tools.postgres_rehearsal import prior_native_fixture
    install_bookkeeping = bookkeeping_schema.install

    with prior_native_fixture(binaries, bookkeeping_schema) as (dsn, prior):
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()[:18]
        legacy_identity = scoped_identity(prior, "version 18 retained workspace")
        rejected(StorageError, lambda: Database(make_conninfo(dsn, user="aos_runtime")))
        def failed_upgrade(*args):
            install_bookkeeping(*args)
            raise RuntimeError("fixture upgrade interrupted")
        with patch("agentos.storage.bookkeeping_schema.install", side_effect=failed_upgrade):
            rejected(RuntimeError, lambda: schema.install(prior, runtime_role="aos_runtime"))
        assert prior.execute("SELECT to_regclass('agentos.bookkeeping_history')").fetchone()[0] is None
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()[:18]
        schema.install(prior, runtime_role="aos_runtime")
        schema.install(prior, runtime_role="aos_runtime")
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()
        assert prior.execute("SELECT 1 FROM agentos.workspaces WHERE id=%s", (legacy_identity[0].workspace,)).fetchone()
    with TemporaryDirectory(prefix="aos-bookkeeping-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        identity = scoped_identity(admin, "bookkeeping preservation")
        blobs = exercise(dsn, admin, root, identity)
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, identity[0].workspace, root, blobs, references):
            pass
        return {"exact_global_source_values_preserved": True, "malformed_observation_retained_without_activation": True,
                "partial_visibility_cannot_read_global_values": True, "runtime_writes_refused": True,
                "partial_journal_reader_cannot_obtain_bookkeeping_archives": True, "source_graph_manifest_bound": True,
                "native_project_counters_and_groom_state_not_seeded_from_global_totals": True,
                "atomic_rollback_and_concurrent_single_import": True, "archive_and_table_drift_refuse_recovery": True,
                "absent_lazy_tables_import_once": True,
                "version_18_upgrade_rollback_and_idempotence": True, "cold_restore": True, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
