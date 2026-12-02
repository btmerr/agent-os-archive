#!/usr/bin/env python3
"""Prove queue import on disposable PostgreSQL, without running any provider."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.queue import QueueStore, comparison
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.queue_import import import_queue
from agentos.storage.report_snapshot import export_snapshot
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, disposable_postgres, scoped_identity


def source_fixture(graph, path):
    """Export a native graph, then add the closed legacy queue ledger beside it.

    The departed mission's history Events have the shape the retired SQLite
    queue writer recorded; the waiting mission has no recorded history.
    """
    waiting = graph.put_node("Mission", {"goal": "waiting"}, {"creator": "fixture"}).id
    departed = graph.put_node("Mission", {"goal": "departed"}, {"creator": "fixture"}).id
    entered = {"mission_id": departed, "entered_at": "2024-01-01T00:00:00Z", "interval": 1}
    left = {**entered, "entered_at": None}
    for kind, prior, current in (("queue.entered", None, entered), ("queue.left", entered, left)):
        event = graph.put_node("Event", {"schema": "agentos.queue-history.v1", "kind": kind, "mission": departed,
                                         "prior": prior, "current": current},
                               {"creator": "agentos.queue", "mission": departed})
        graph.put_edge(departed, event.id, "produced")
    export_snapshot(None, path, graph=graph)
    edit(path, "CREATE TABLE mission_queue(mission_id TEXT PRIMARY KEY,entered_at TEXT,interval INTEGER NOT NULL DEFAULT 0)",
         ("INSERT INTO mission_queue VALUES(?,?,9)", (waiting, "2024-01-02T03:04:05.123456-07:00")),
         ("INSERT INTO mission_queue VALUES(?,NULL,1)", (departed,)))
    return waiting, departed


def edit(path, *statements):
    """Change the closed SQLite archive directly, as another process could."""
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(*(statement if isinstance(statement, tuple) else (statement,)))
        conn.commit()


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-queue-import-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        snapshot = root / "closed.sqlite3"
        runtime_dsn = make_conninfo(dsn, user="aos_runtime")
        origin, _, origin_project, _ = scoped_identity(admin, "queue source")
        source_database = Database(runtime_dsn)
        try:
            waiting, departed = source_fixture(ProjectGraph(source_database, origin, origin_project), snapshot)
        finally:
            source_database.close()
        blobs = BlobStore(root / "bodies")
        catalog = IdentityAdmin(admin)
        workspace = catalog.workspace("queue import")
        person = catalog.person(workspace, "fixture")
        principal = catalog.principal(workspace, person, provider="proof", subject="owner")
        reader = catalog.principal(workspace, person, provider="proof", subject="reader")
        project, private = catalog.project(workspace, "one"), catalog.project(workspace, "two")
        catalog.membership(workspace, project, principal, "owner")
        catalog.membership(workspace, private, principal, "owner")
        catalog.membership(workspace, project, reader, "reader")
        scope = Scope(workspace, principal)
        mapping = {waiting: project, departed: private}
        database = Database(runtime_dsn)
        try:
            workflow = WorkflowStore(database)
            workflow.create(scope, project, mission_id=waiting, goal="waiting", key="waiting")
            workflow.create(scope, private, mission_id=departed, goal="departed", key="departed")
            workflow.apply(scope, project, WorkflowCommand(waiting, "APPROVED", "approve", expected_version=0), key="approve")
            before = admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone()
            effects = admin.execute("SELECT count(*) FROM agentos.effects").fetchone()[0]

            def adopt(conn=admin, projects=mapping, actor=scope):
                return import_queue(conn, snapshot, actor, mission_projects=projects, blobs=blobs)

            rejected(StorageError, lambda: adopt(projects={}))
            rejected(StorageError, lambda: adopt(projects={**mapping, "extra": project}))
            rejected(StorageError, lambda: adopt(projects={waiting: private, departed: private}))
            rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(workspace, reader)))
            with psycopg.connect(runtime_dsn, autocommit=True) as unprivileged:
                rejected(StorageError, lambda: adopt(conn=unprivileged))
            # Changed operational rows cannot be blessed over recorded history.
            edit(snapshot, ("UPDATE mission_queue SET interval=50 WHERE mission_id=?", (departed,)))
            rejected(StorageError, adopt)
            edit(snapshot, ("UPDATE mission_queue SET interval=1 WHERE mission_id=?", (departed,)),
                 "ALTER TABLE mission_queue ADD COLUMN unexpected TEXT")
            rejected(StorageError, adopt)
            edit(snapshot, "ALTER TABLE mission_queue DROP COLUMN unexpected")
            source_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            with patch("agentos.storage.queue_import.comparison", return_value={"equal": False}):
                rejected(StorageError, adopt)
            assert admin.execute("SELECT count(*) FROM agentos.queue_entries").fetchone()[0] == 0
            assert admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone() == before

            # Two independent importers serialize; exactly one can establish the baseline.
            def contender(_):
                with psycopg.connect(dsn, autocommit=True) as conn:
                    try:
                        return adopt(conn=conn)
                    except StorageError as exc:
                        assert str(exc) == "storage.legacy_queue_target_not_empty"
                        return None
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(contender, range(2)))
            assert sum(result is not None for result in results) == 1
            report = next(result for result in results if result is not None)
            assert report["rows"] == 2 and report["uncovered_legacy_rows"] == [waiting]
            assert not report["work_launched"] and not report["service_ready"]
            archived = {blobs.read_json(ref)["row"]["mission_id"]: blobs.read_json(ref)["row"]
                        for ref in report["source_archives"]}
            assert archived[waiting]["entered_at"] == "2024-01-02T03:04:05.123456-07:00"
            queue = QueueStore(database)
            assert queue.get(scope, project, waiting)["entered_at"] == "2024-01-02T10:04:05.123456+00:00"
            assert queue.get(scope, project, waiting)["interval"] == 9
            assert queue.get(scope, private, departed)["entered_at"] is None
            assert queue.get(scope, private, departed)["interval"] == 1
            reader_scope = Scope(workspace, reader)
            assert queue.get(reader_scope, project, waiting)["interval"] == 9
            rejected(psycopg.errors.InsufficientPrivilege, lambda: queue.get(reader_scope, private, departed))
            rejected(psycopg.errors.InsufficientPrivilege,
                     lambda: queue.leave(reader_scope, project, waiting, key="denied", expected_version=0))
            assert workflow.get(scope, project, waiting)["state"] == "APPROVED"
            assert admin.execute("SELECT count(*) FROM agentos.effects").fetchone()[0] == effects
            assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == source_hash
            assert recovery.verify(admin, workspace, blobs)["healthy"]
            queue.leave(scope, project, waiting, key="leave", expected_version=0)
            reopened = queue.enter(scope, project, waiting, key="reenter", expected_version=1, expected_mission_version=1)
            assert reopened["interval"] == 10
            assert recovery.verify(admin, workspace, blobs)["healthy"]
            with admin.transaction():
                admin.execute("UPDATE agentos.queue_entries SET interval=99 WHERE mission_id=%s", (waiting,))
                assert not comparison(admin, workspace)["equal"]
                raise psycopg.Rollback()
            expected = recovery.verify(admin, workspace, blobs)
        finally:
            database.close()

        backup = root / "queue.dump"
        subprocess.run([str(binaries / "pg_dump"), "--dbname", dsn, "--format=custom", "--file", str(backup)],
                       check=True, capture_output=True, timeout=30)
        backup.chmod(0o600)
        restored_blobs = BlobStore(root / "restored-bodies")
        for reference in report["source_archives"]:
            assert restored_blobs.put(blobs.read(reference)) == reference
        with disposable_postgres(binaries) as restored_dsn, psycopg.connect(restored_dsn, autocommit=True) as restored:
            restored.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
            subprocess.run([str(binaries / "pg_restore"), "--dbname", restored_dsn, "--exit-on-error", str(backup)],
                           check=True, capture_output=True, timeout=30)
            assert recovery.verify(restored, workspace, restored_blobs) == expected
            absent = BlobStore(root / "missing-bodies")
            rejected(StorageError, lambda: recovery.verify(restored, workspace, absent))
            path = restored_blobs.path(report["source_archives"][0]["sha256"])
            path.write_bytes(b"corrupted fixture archive")
            rejected(StorageError, lambda: recovery.verify(restored, workspace, restored_blobs))
        return {"schema": "agentos.queue-import-proof.v1", "rows": 2,
                "original_times_and_intervals_retained": True, "source_unchanged": True,
                "mapping_and_scope_denials_proved": True, "comparison_failure_rolled_back": True,
                "concurrent_import_has_one_winner": True, "no_admission_or_effects_created": True,
                "reentry_continues_prior_interval": True, "drift_detected": True,
                "logical_restore_equal": True, "missing_and_corrupt_archives_refused": True,
                "production_connected": False, "service_integration_complete": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
