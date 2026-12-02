#!/usr/bin/env python3
"""Private PostgreSQL launch-reservation concurrency and recovery proof."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.launch_reservations import LaunchReservationStore, comparison
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project, verify
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture


def approved(graph, identity):
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id=identity, goal=identity, key=identity)
    workflow.apply(graph.scope, graph.project, WorkflowCommand(identity, "APPROVED", "approve", expected_version=0), key=identity)


def exercise(admin, database, scope, reader, project, private, host, other_host, blobs):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    store = LaunchReservationStore(graph, host=host)
    for identity in ("racing", "rollback", "pending", "held"):
        approved(graph, identity)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: store.reserve("racing", 1, owner="worker"), range(2)))
    assert sum(created for _, created in results) == 1 and results[0][0] == results[1][0]
    reservation = results[0][0]
    rejected(StorageError, lambda: store.reserve("racing", 0, owner="worker"))
    rejected(StorageError, lambda: LaunchReservationStore(graph, host=other_host).reserve("racing", 1, owner="other"))
    reading = LaunchReservationStore(ProjectGraph(database, Scope(scope.workspace, reader), project), host=host)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.reserve("pending", 1, owner="reader"))
    alternate = LaunchReservationStore(ProjectGraph(database, scope, private), host=host)
    rejected(StorageError, lambda: alternate.reserve("racing", 1, owner="foreign"))
    with patch("agentos.storage.launch_reservations.record", side_effect=RuntimeError("journal unavailable")):
        rejected(RuntimeError, lambda: store.reserve("rollback", 1, owner="worker"))
    with database.transaction(scope) as conn:
        assert conn.execute("SELECT count(*) AS n FROM launch_reservations").fetchone()["n"] == 1
    rejected(StorageError, lambda: store.resolve(reservation["reservation_id"], reservation["run_id"]))
    graph.put_node("Run", {}, {"creator": "fixture", "mission": "racing"}, node_id=reservation["run_id"])
    rejected(StorageError, lambda: store.resolve(reservation["reservation_id"], reservation["run_id"]))
    graph.put_edge("racing", reservation["run_id"], "executed_as")
    rejected(StorageError, lambda: store.resolve(reservation["reservation_id"], reservation["run_id"], expected_run_id="wrong"))
    rejected(StorageError, lambda: alternate.resolve(reservation["reservation_id"], reservation["run_id"]))
    with patch("agentos.storage.launch_reservations.record", side_effect=RuntimeError("resolution journal unavailable")):
        rejected(RuntimeError, lambda: store.resolve(reservation["reservation_id"], reservation["run_id"]))
    assert store.reserve("racing", 1, owner="worker")[0] == reservation
    store.resolve(reservation["reservation_id"], reservation["run_id"])
    store.resolve(reservation["reservation_id"], reservation["run_id"])
    rejected(StorageError, lambda: store.reserve("racing", 1, owner="worker"))
    pending, _ = store.reserve("pending", 1, owner="worker")
    # A synthetic imported hold tests the admission boundary. It is removed
    # from this disposable fixture before archive/replay comparison.
    admin.execute("INSERT INTO agentos.admission_holds(workspace_id,project_id,mission_id,kind,source_id,status,source_position) "
                  "SELECT %s,%s,'held','reservation','fixture-hold','reconciliation_required',position "
                  "FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace, project, scope.workspace))
    rejected(StorageError, lambda: store.reserve("held", 1, owner="worker"))
    admin.execute("DELETE FROM agentos.admission_holds WHERE source_id='fixture-hold'")
    with patch("agentos.storage.launch_reservations.record", side_effect=RuntimeError("fence journal unavailable")):
        rejected(RuntimeError, lambda: fence_project(database, scope, project, reason="fixture rollback"))
    assert store.reserve("pending", 1, owner="worker")[0] == pending
    assert verify(admin, scope.workspace, blobs)["healthy"]
    with admin.transaction():
        admin.execute("UPDATE agentos.launch_reservations SET owner='drift' WHERE reservation_id=%s", (pending["reservation_id"],))
        assert not comparison(admin, scope.workspace)["equal"]
        raise psycopg.Rollback()
    with database.transaction(scope) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM launch_reservations"))


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-launch-proof-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / "bodies")
        scope, reader, project, private = scoped_identity(admin, "launch proof")
        catalog = IdentityAdmin(admin)
        host, other_host = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "second")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            exercise(admin, database, scope, reader, project, private, host, other_host, blobs)
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
            database = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
            try:
                graph = ProjectGraph(database, scope, project)
                old_worker = LaunchReservationStore(graph, host=host)
                fenced = fence_project(database, scope, project, reason="private restore")
                assert fenced["launch_reservations"] == {"epoch": 1, "records": 2}
                rejected(StorageError, lambda: old_worker.reserve("pending", 1, owner="old"))
                fresh = LaunchReservationStore(graph, host=host)
                rejected(StorageError, lambda: fresh.reserve("pending", 1, owner="fresh"))
                WorkflowStore(database).apply(scope, project, ObservedEvent("pending", "APPROVED", "admission", expected_version=1), key="after-fence-admission")
                rejected(StorageError, lambda: fresh.reserve("pending", 2, owner="fresh"))
                approved(graph, "after-restore")
                assert fresh.reserve("after-restore", 1, owner="fresh")[1]
                assert verify(restored, scope.workspace, restored_blobs)["healthy"]
            finally:
                database.close()
    return {"concurrent_reservation_has_one_run_identity": True, "host_project_and_writer_checks": True,
            "exact_run_and_mission_edge_required_for_resolution": True, "journal_and_fence_failure_roll_back": True,
            "imported_holds_block_reservation": True, "cold_replay_and_restore_equal": True,
            "old_workers_and_restored_reservations_fenced": True, "production_connected": False, "processes_started": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
