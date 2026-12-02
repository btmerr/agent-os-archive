#!/usr/bin/env python3
"""Preserve old prompt indexes on disposable clusters, including cold restore."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.flight_recorder import FlightRecorder
from agentos.storage.artifact_import import import_artifacts, verify
from agentos.storage.artifact_recorder import NativeArtifactRecorder
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage import recovery
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def fixture(root):
    root.mkdir()
    recorder = FlightRecorder(root)
    first = recorder.record("review.analysis", "first fixture prompt", {"head_commit": "recorded", "unknown": "preserve"})
    second = recorder.record("future.unknown", "second private prompt", {"original": [1, None]})
    recorder.close()
    # close() joins the writer thread for at most five seconds. Under a loaded
    # gate host (four proof workers and their clusters sharing one volume, as
    # on the core 2026-10-13) the two index writes can land later than that,
    # so wait for the writer itself; a drop still stays visible in the counters.
    deadline = time.monotonic() + 60
    while recorder.counters()["written"] < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert recorder.counters() == {"recorded": 2, "written": 2, "dropped": 0}, recorder.counters()
    with closing(sqlite3.connect(root / "artifacts.db")) as source, source:
        source.execute("UPDATE artifacts SET meta=? WHERE digest=?", ('{ "unknown" : "preserve", "head_commit":"recorded" }', first))
    return first, second


def exercise(dsn, admin, scope, reader, project, private, root, blobs):
    import psycopg
    from psycopg.conninfo import make_conninfo

    source = root / "legacy"
    first, second = fixture(source)
    mappings = {first: project, second: private}
    def adopt(connection=admin, identity=scope, mapping=mappings):
        return import_artifacts(connection, source, identity, artifact_projects=mapping,
                                anchor_project=project, blobs=blobs)
    before = admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone()
    rejected(StorageError, lambda: adopt(mapping={first: project}))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(identity=Scope(scope.workspace, reader)))
    with psycopg.connect(make_conninfo(dsn, user="aos_runtime"), autocommit=True) as runtime:
        rejected(StorageError, lambda: adopt(connection=runtime))
    with patch("agentos.storage.artifact_import.verify", side_effect=RuntimeError("fixture comparison failure")):
        rejected(RuntimeError, adopt)
    assert admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone() == before
    selected = source / "artifacts" / second[7:9] / second[7:]
    compressed = selected.read_bytes()
    selected.unlink()
    rejected(FileNotFoundError, adopt)
    selected.write_bytes(b"corrupt")
    rejected(StorageError, adopt)
    selected.unlink()
    selected.symlink_to(source / "artifacts" / first[7:9] / first[7:])
    rejected(OSError, adopt)
    selected.unlink()
    selected.write_bytes(compressed)
    original = (source / "artifacts.db").read_bytes()
    with closing(sqlite3.connect(source / "artifacts.db")) as index, index:
        index.execute("ALTER TABLE artifacts ADD COLUMN unexpected TEXT")
    rejected(StorageError, adopt)
    (source / "artifacts.db").write_bytes(original)
    with patch("agentos.storage.artifact_import.verify", return_value={"rows": -1}):
        rejected(StorageError, adopt)

    def concurrent(_):
        with psycopg.connect(dsn, autocommit=True) as connection:
            try:
                return adopt(connection=connection)
            except StorageError as exc:
                assert str(exc) == "storage.artifact_import_target_not_empty"
                return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(concurrent, range(2)))
    assert sum(result is not None for result in results) == 1
    imported = next(result for result in results if result)
    rejected(StorageError, adopt)
    assert (source / "artifacts.db").read_bytes() == original
    assert selected.read_bytes() == compressed
    assert blobs.read(imported["index_ref"]) == original
    assert imported["rows"] == 2 and not imported["run_links_inferred"]
    archived = [blobs.read_json(reference) for reference in imported["source_archives"]]
    assert archived[0]["row"]["meta"].startswith('{ "unknown"') or archived[1]["row"]["meta"].startswith('{ "unknown"')
    assert {row["row"]["kind"] for row in archived} == {"review.analysis", "future.unknown"}
    for row in archived:
        digest = row["row"]["digest"][7:]
        assert blobs.read(row["compressed_ref"]) == (source / "artifacts" / digest[:2] / digest).read_bytes()
    database = Database(make_conninfo(dsn, user="aos_runtime"))
    try:
        reading = NativeArtifactRecorder(ProjectGraph(database, Scope(scope.workspace, reader), project), blobs)
        denied = NativeArtifactRecorder(ProjectGraph(database, Scope(scope.workspace, reader), private), blobs)
        try:
            assert reading.load(first) == "first fixture prompt"
            assert reading.load(second) is None
            rejected(psycopg.errors.InsufficientPrivilege, lambda: denied.load(second))
        finally:
            reading.close()
            denied.close()
    finally:
        database.close()
    assert recovery.verify(admin, scope.workspace, blobs)["healthy"]
    for reference in [imported["index_ref"], imported["source_archives"][0], archived[0]["compressed_ref"]]:
        path = blobs.path(reference["sha256"])
        original_body = path.read_bytes()
        path.unlink()
        rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
        blobs.put(original_body)
    return {"rows": 2, "exact_index_rows_and_compressed_bytes": True, "missing_corrupt_schema_and_mapping_refused": True,
            "reader_and_runtime_import_denied": True, "concurrent_import_one_winner": True,
            "atomic_rollback": True, "project_scoped_legacy_reads": True,
            "source_index_sha256": hashlib.sha256(original).hexdigest()}


def prove(binaries):
    with TemporaryDirectory(prefix="aos-artifact-import-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "artifact import")
        blobs = BlobStore(root / "bodies")
        report = exercise(dsn, admin, scope, reader, project, private, root, blobs)
        empty_scope, _, empty_project, _ = scoped_identity(admin, "empty artifact import")
        empty_root = root / "empty-artifacts"
        fixture(empty_root)
        with closing(sqlite3.connect(empty_root / "artifacts.db")) as index, index:
            index.execute("DELETE FROM artifacts")
        def adopt_empty():
            return import_artifacts(admin, empty_root, empty_scope, artifact_projects={}, anchor_project=empty_project, blobs=blobs)
        assert adopt_empty()["rows"] == 0
        rejected(StorageError, adopt_empty)
        report["empty_import_replay_refused"] = True
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references) as (restored, copied):
            with restored.transaction():
                assert verify(restored, scope.workspace, copied)["rows"] == 2
        report.update(cold_restore_equal=True, production_connected=False, providers_invoked=False)
        return report


if __name__ == "__main__":
    proof_cli(prove, __doc__)
