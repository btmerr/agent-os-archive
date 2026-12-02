"""Disposable policy evidence adoption, isolation, rollback and cold restore."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.policy import EVENT_KIND, STAGE_PREFIX, STAGE_SUFFIX
from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.legacy import import_graph
from agentos.storage.policy_staging import PolicyStagingStore, verify
from agentos.storage.policy_staging_import import import_staging
from tools.postgres_core_proof import rejected
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli

POLICY_PATH = "/retained/source-host/policy.json"


def fixture(admin, dsn, snapshot, root):
    root.mkdir()
    (root / "policy.json").write_bytes(b'{ "version":1, "values":{} }\n')
    ownership, mapping = {}, {}
    key = "routing.reroute_decision_after_seconds"
    labels = ("committed", "private", "foreign", "orphan", "missing-event", "missing-file", "malformed")
    def events(graph):
        for label in labels:
            if label not in {"missing-event", "missing-file", "malformed"}:
                event = graph.put_node("Event", {"kind": EVENT_KIND, "key": key, "old": 1800, "new": 1200, "actor": "fixture"},
                                       {"creator": "fixture"}, node_id="policy-" + label)
                ownership[event.id] = label == "private"
    closed_graph(admin, dsn, snapshot, "closed policy staging source", events)
    with legacy_tables(snapshot) as tx, tx:
        tx.execute("CREATE TABLE IF NOT EXISTS policy_change_staging (event_id TEXT PRIMARY KEY, policy_path TEXT NOT NULL, stage_path TEXT NOT NULL, created_at TEXT NOT NULL)")
        for label in labels:
            event_id = "policy-" + label
            name = STAGE_PREFIX + event_id + STAGE_SUFFIX
            legacy_path = str(Path(POLICY_PATH).parent / name)
            private = label == "private"
            if label not in {"orphan", "malformed"}:
                tx.execute("INSERT INTO policy_change_staging VALUES(?,?,?,?)", (event_id, POLICY_PATH, legacy_path, "2020-01-02T03:04:05Z"))
                mapping["row:" + event_id] = private
            if label != "missing-file":
                stage = {"version": 1, "event_id": event_id,
                         "policy_path": "/another-host/policy.json" if label == "foreign" else POLICY_PATH,
                         "key": key, "actor": "fixture", "before_exists": True,
                         "before_base64": base64.b64encode(b'{"version":1,"values":{}}\n').decode(),
                         "after": {"version": 1, "event_id": event_id, "values": {key: 1200}}}
                (root / name).write_bytes(b"malformed json\x00" if label == "malformed" else json.dumps(stage, indent=3).encode() + b"\n")
                mapping["file:" + name] = private
    return ownership, mapping


def exercise(root, dsn, admin, identity):
    import psycopg
    from psycopg.conninfo import make_conninfo

    scope, reader, project, private = identity
    snapshot, stages = root / "graph.sqlite3", root / "stages"
    ownership, labels = fixture(admin, dsn, snapshot, stages)
    blobs = BlobStore(root / "bodies")
    projects = {key: private if hidden else project for key, hidden in labels.items()}
    import_graph(admin, snapshot, scope, node_projects={key: private if hidden else project for key, hidden in ownership.items()},
                 edge_projects={}, anchor_project=project, blobs=blobs)
    before_files = {path.name: path.read_bytes() for path in stages.iterdir()}
    def adopt(connection=admin, actor=scope, mapped=projects, legacy_root=str(Path(POLICY_PATH).parent)):
        return import_staging(connection, snapshot, actor, stage_root=stages, policy_path=POLICY_PATH,
                              legacy_stage_root=legacy_root,
                              projects=mapped, anchor_project=project, blobs=blobs)
    head = admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone()
    rejected(StorageError, lambda: adopt(mapped={}))
    rejected(ValueError, lambda: adopt(legacy_root="/wrong/source-directory"))
    rejected(StorageError, lambda: adopt(mapped={key: project for key in projects}))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(scope.workspace, reader)))
    with psycopg.connect(make_conninfo(dsn, user="aos_runtime"), autocommit=True) as runtime:
        rejected(StorageError, lambda: adopt(connection=runtime))
    from agentos.storage.policy_staging_import import append
    count = 0
    def interrupted(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 3:
            raise RuntimeError("fixture third record interrupted")
        return append(*args, **kwargs)
    with patch("agentos.storage.policy_staging_import.append", side_effect=interrupted):
        rejected(RuntimeError, adopt)
    def changing_source(*args, **kwargs):
        result = append(*args, **kwargs)
        if kwargs["kind"] == "policy_staging.imported":
            path = stages / (STAGE_PREFIX + "policy-committed.json")
            path.write_bytes(path.read_bytes() + b" ")
        return result
    with patch("agentos.storage.policy_staging_import.append", side_effect=changing_source):
        rejected(StorageError, adopt)
    for name, body in before_files.items():
        (stages / name).write_bytes(body)
    link = stages / (STAGE_PREFIX + "symlink" + STAGE_SUFFIX)
    link.symlink_to(stages / "policy.json")
    rejected(OSError, adopt)
    link.unlink()
    assert admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone() == head
    assert admin.execute("SELECT count(*) FROM agentos.policy_staging WHERE workspace_id=%s", (scope.workspace,)).fetchone()[0] == 0
    def concurrent(_):
        with psycopg.connect(dsn, autocommit=True) as connection:
            try:
                return adopt(connection=connection)
            except StorageError as exc:
                assert str(exc) == "storage.policy_staging_target_not_empty"
                return None
    with patch("agentos.policy.PolicyStore._atomic_write", side_effect=AssertionError("import must not activate policy")), \
            ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(concurrent, range(2)))
    assert sum(result is not None for result in results) == 1
    assert {path.name: path.read_bytes() for path in stages.iterdir()} == before_files
    report = next(result for result in results if result)
    assert report["source_rows"] == 5 and report["stage_files"] == 6 and report["entries"] == 11
    assert report["classification_counts"]["file_missing"] == 1
    assert report["classification_counts"]["row_missing"] == 2
    database = Database(make_conninfo(dsn, user="aos_runtime"))
    try:
        store = PolicyStagingStore(database)
        records, after = [], ""
        while True:
            page = store.page(Scope(scope.workspace, reader), project, after=after, limit=2)
            records.extend(page["items"])
            if page["next_after"] is None:
                break
            after = page["next_after"]
        assert len(records) == 9
        assert all(row["status"] == "reconciliation_required" for row in records)
        assert len(store.page(scope, private)["items"]) == 2
        rejected(psycopg.errors.InsufficientPrivilege, lambda: store.page(Scope(scope.workspace, reader), private))
        by_key = {row["source_key"]: row["body"] for row in records}
        assert "file_missing" in by_key["row:policy-missing-file"]["classification"]
        assert by_key["row:policy-missing-event"]["graph_event_id"] is None
        assert "foreign_path" in by_key["row:policy-foreign"]["classification"]
        assert "row_missing" in by_key["file:" + STAGE_PREFIX + "policy-orphan.json"]["classification"]
        assert "file_invalid" in by_key["file:" + STAGE_PREFIX + "policy-malformed.json"]["classification"]
        for sql in ("DELETE FROM policy_staging WHERE false", "UPDATE policy_staging SET status='reconciliation_required' WHERE false",
                    "INSERT INTO policy_staging SELECT * FROM policy_staging WHERE false"):
            def denied_write():
                with database.transaction(scope) as conn:
                    conn.execute(sql)
            rejected(psycopg.errors.InsufficientPrivilege, denied_write)
        foreign, _, foreign_project, _ = scoped_identity(admin, "unrelated policy workspace")
        with database.transaction(foreign) as conn:
            assert conn.execute("SELECT count(*) AS n FROM policy_staging").fetchone()["n"] == 0
        assert store.page(foreign, foreign_project)["items"] == []
        from agentos.storage.project_graph import ProjectGraph
        frozen_result = recovery.verify(admin, scope.workspace, blobs)["policy_staging"]
        ProjectGraph(database, scope, project).put_node("Event", {"kind": EVENT_KIND,
            "key": "routing.reroute_decision_after_seconds", "old": 1800, "new": 1200, "actor": "fixture"},
            {"creator": "fixture"}, node_id="policy-missing-event")
        assert recovery.verify(admin, scope.workspace, blobs)["policy_staging"] == frozen_result
        assert store.page(scope, project)["items"] == records
    finally:
        database.close()
    assert recovery.verify(admin, scope.workspace, blobs)["healthy"]
    with admin.transaction():
        admin.execute("UPDATE agentos.policy_staging SET body='{}' WHERE workspace_id=%s", (scope.workspace,))
        assert not verify(admin, scope.workspace, blobs)["equal"]
        raise psycopg.Rollback()
    manifest = blobs.read_json(report["manifest_ref"])
    selected = next(iter(manifest["files"].values()))
    target = blobs.path(selected["sha256"])
    original = target.read_bytes()
    target.write_bytes(b"broken")
    rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
    target.write_bytes(original)
    # Include the graph import manifest in the cold backup as well.
    references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
    return blobs, references


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from agentos.storage.schema import install, expected_versions
    from agentos.storage import policy_staging_schema
    from tools.postgres_rehearsal import prior_native_fixture
    install_staging = policy_staging_schema.install

    with ExitStack() as stack:
        dsn, prior = stack.enter_context(prior_native_fixture(binaries, policy_staging_schema))
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == expected_versions()[:17]
        legacy_identity = scoped_identity(prior, "version 17 retained workspace")
        rejected(StorageError, lambda: Database(make_conninfo(dsn, user="aos_runtime")))
        def failed_upgrade(*args):
            install_staging(*args)
            raise RuntimeError("fixture interrupted schema upgrade")
        with patch("agentos.storage.policy_staging_schema.install", side_effect=failed_upgrade):
            rejected(RuntimeError, lambda: install(prior, runtime_role="aos_runtime"))
        assert prior.execute("SELECT to_regclass('agentos.policy_staging')").fetchone()[0] is None
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == expected_versions()[:17]
        install(prior, runtime_role="aos_runtime")
        install(prior, runtime_role="aos_runtime")
        assert prior.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == expected_versions()
        assert prior.execute("SELECT 1 FROM agentos.workspaces WHERE id=%s", (legacy_identity[0].workspace,)).fetchone()
        with prior.transaction():
            try:
                prior.execute("INSERT INTO agentos.policy_staging(workspace_id,project_id,source_key,body,status,source_position) "
                              "VALUES(%s,%s,'invalid','{}','active',0)", (legacy_identity[0].workspace, legacy_identity[2]))
            except psycopg.errors.CheckViolation:
                raise psycopg.Rollback()
            raise AssertionError("active policy status accepted")
    with TemporaryDirectory(prefix="aos-policy-preservation-") as directory:
        root = Path(directory)
        with native_fixture(binaries) as (dsn, admin):
            identity = scoped_identity(admin, "policy staging proof")
            blobs, references = exercise(root, dsn, admin, identity)
            with restored_native_fixture(binaries, admin, identity[0].workspace, root, blobs, references):
                pass
            # The table is lazy; an empty source without it still yields a receipt.
            empty = root / "empty.sqlite3"
            closed_graph(admin, dsn, empty, "closed empty policy source")
            empty_stages = root / "empty-stages"
            empty_stages.mkdir()
            other, _, project, _ = scoped_identity(admin, "empty policy source")
            import_graph(admin, empty, other, node_projects={}, edge_projects={}, anchor_project=project, blobs=blobs)
            result = import_staging(admin, empty, other, stage_root=empty_stages, policy_path=POLICY_PATH,
                                    legacy_stage_root=str(Path(POLICY_PATH).parent),
                                    projects={}, anchor_project=project, blobs=blobs)
            assert result["entries"] == result["source_rows"] == 0
            rejected(StorageError, lambda: import_staging(admin, empty, other, stage_root=empty_stages,
                policy_path=POLICY_PATH, legacy_stage_root=str(Path(POLICY_PATH).parent), projects={}, anchor_project=project, blobs=blobs))
        return {"exact_markers_and_stage_bytes_preserved": True, "orphans_foreign_paths_and_missing_events_retained": True,
                "version_17_upgrade_rollback_and_idempotence": True,
                "later_graph_events_cannot_reclassify_imported_findings": True,
                "project_and_workspace_isolation": True, "runtime_writes_refused": True, "atomic_import_and_one_winner": True,
                "missing_table_is_empty": True, "cold_restore_and_missing_blob_detection": True,
                "policy_activated": False, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
