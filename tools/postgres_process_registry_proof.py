#!/usr/bin/env python3
"""Disposable process-registry and restore proof; never starts or probes a PID."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.process_registry import PostgresProcessRegistry
from agentos.storage.project_graph import ProjectGraph
from agentos.storage import recovery
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture


def new_handle(graph, label):
    directory = f"/disposable-proof-not-accessed/{label}"
    node = graph.put_node("Run", {"supervisor_pid": 4242, "run_dir": directory}, {"creator": "fixture"})
    return ProcessHandle(node.id, 4242, RunPaths(Path(directory)))


def exercise(admin, database, scope, reader, project, private, host, other_host, blobs):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    registry = PostgresProcessRegistry(database, scope, project, host=host)
    alternate = PostgresProcessRegistry(database, scope, project, host=other_host)
    read_only = PostgresProcessRegistry(database, Scope(scope.workspace, reader), project, host=host)
    handle = new_handle(graph, "first")
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: registry.record(handle), range(2)))
    assert registry.get(handle.run_node_id) == handle
    assert len(registry.active()) == 1 and alternate.active() == []
    assert read_only.get(handle.run_node_id) == handle
    assert alternate.get(handle.run_node_id) is None
    rejected(StorageError, lambda: alternate.record(handle))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: read_only.mark(handle.run_node_id, "stopped"))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: PostgresProcessRegistry(
        database, Scope(scope.workspace, reader), private, host=host))
    rejected(StorageError, lambda: registry.record(ProcessHandle(handle.run_node_id, 9999, handle.paths)))
    rejected(ValueError, lambda: registry.mark(handle.run_node_id, "running"))
    for _ in range(4):
        sample = registry.sample_wedged_idle(handle.run_node_id, output_bytes=10, cpu_seconds=1, min_interval_seconds=0)
    assert sample.wedged and len(sample.window_deltas) == 3
    skipped = registry.sample_wedged_idle(handle.run_node_id, output_bytes=None, cpu_seconds=None)
    assert skipped == sample
    assert registry.sample_wedged_idle(handle.run_node_id, output_bytes=20, cpu_seconds=2, min_interval_seconds=1000) == sample
    assert not registry.sample_wedged_idle(handle.run_node_id, output_bytes=20, cpu_seconds=2, min_interval_seconds=0).wedged
    assert not registry.sample_wedged_idle("missing", output_bytes=0, cpu_seconds=0).wedged
    registry.mark(handle.run_node_id, "finished")
    registry.mark(handle.run_node_id, "finished")
    assert registry.active() == [] and registry.get(handle.run_node_id) == handle
    rejected(StorageError, lambda: registry.record(handle))
    pending = new_handle(graph, "pending")
    with patch("agentos.storage.process_registry.record", side_effect=RuntimeError("journal unavailable")):
        rejected(RuntimeError, lambda: registry.record(pending))
    assert registry.get(pending.run_node_id) is None
    registry.record(pending)
    with patch("agentos.storage.process_registry.record", side_effect=RuntimeError("fence journal unavailable")):
        rejected(RuntimeError, lambda: recovery.fence_project(database, scope, project, reason="interrupted fixture fence"))
    assert [row["run_node_id"] for row in registry.active()] == [pending.run_node_id]
    with database.transaction(scope) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM process_registry"))
    before = recovery.verify(admin, scope.workspace, blobs)
    assert before["healthy"] and before["process_registry"]["rows"] == 2
    with admin.transaction():
        admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        admin.execute("UPDATE agentos.process_registry SET supervisor_pid=99 WHERE run_node_id=%s", (handle.run_node_id,))
        assert not recovery.verify(admin, scope.workspace, blobs)["healthy"]
        raise psycopg.Rollback()
    return handle, pending, new_handle(graph, "unregistered-before-fence")


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-process-registry-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / "bodies")
        scope, reader, project, private = scoped_identity(admin, "native process registry")
        catalog = IdentityAdmin(admin)
        host, other_host = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "second")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            handle, pending, unregistered = exercise(admin, database, scope, reader, project, private, host, other_host, blobs)
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
            database = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
            try:
                stale = PostgresProcessRegistry(database, scope, project, host=host)
                fenced = recovery.fence_project(database, scope, project, reason="restored fixture; no real PIDs")
                assert fenced["process_registry"] == {"epoch": 1, "records": 2}
                rejected(StorageError, stale.active)
                rejected(StorageError, lambda: stale.mark(pending.run_node_id, "finished"))
                rejected(StorageError, lambda: stale.record(pending))
                current = PostgresProcessRegistry(database, scope, project, host=host)
                assert current.active() == []
                rejected(StorageError, lambda: current.get(handle.run_node_id))
                rejected(StorageError, lambda: current.record(pending))
                rejected(StorageError, lambda: current.record(unregistered))
                graph = ProjectGraph(database, scope, project)
                fresh = new_handle(graph, "after-fence")
                current.record(fresh)
                assert current.get(fresh.run_node_id) == fresh
                assert recovery.verify(restored, scope.workspace, restored_blobs)["healthy"]
            finally:
                database.close()
    return {"host_and_project_isolation": True, "exact_run_identity_required": True,
            "sampling_uses_existing_idle_rule": True, "journal_failure_rolls_back": True,
            "native_process_history_compares": True, "cold_restore_equal": True,
            "old_worker_and_restored_pid_records_fenced": True,
            "only_new_post_fence_run_can_register": True, "production_connected": False, "pids_probed_or_started": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
