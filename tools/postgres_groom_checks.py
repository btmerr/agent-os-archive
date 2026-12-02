"""Native queue-groom bookkeeping, using disposable PostgreSQL only."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.queue_groom import FIELDS, KIND, OPTIONAL_FIELDS, latest, record, verify
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def journal_rows(admin, graph):
    return admin.execute("SELECT count(*) FROM agentos.journal WHERE workspace_id=%s AND kind=%s",
                         (graph.scope.workspace, KIND)).fetchone()[0]


def unchanged_skips_commit_order(admin, graph, outcome, observed_at):
    """An unchanged observation finishes while another writer holds the commit-order lock."""
    rows = journal_rows(admin, graph)
    with admin.transaction(), ThreadPoolExecutor(max_workers=1) as worker:
        admin.execute("SELECT 1 FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE", (graph.scope.workspace,))
        result = worker.submit(record, graph, outcome, observed_at).result(timeout=10)
    assert result["changed"] is False and journal_rows(admin, graph) == rows
    return result


def concurrent_groomers_agree(admin, graph, outcomes, rounds=6, workers=4):
    """Every observation advances the version exactly once, and the history still verifies."""
    start = latest(graph)["version"]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda index: record(graph, outcomes[index % len(outcomes)], "2026-09-09T02:00:00Z"),
                                range(rounds * workers)))
    assert sorted(row["version"] for row in results) == list(range(start + 1, start + 1 + rounds * workers))
    newest = latest(graph)
    assert newest["version"] == start + rounds * workers
    with admin.transaction():
        verify(admin, graph.scope.workspace)
    return newest


def exercise_groom(admin, service, reading, other):
    import psycopg

    graph = service.graph
    # The service always records every field, the optional ones included.
    empty = {field: [] for field in FIELDS | OPTIONAL_FIELDS}
    first_time, second_time = "2026-09-09T01:00:00Z", "2026-09-09T01:03:00Z"
    assert latest(graph) is latest(other) is None
    with patch("agentos.service.utc_now", side_effect=[first_time, second_time]):
        service._record_queue_groom_receipt(empty)
        first = latest(graph)
        service._record_queue_groom_receipt(empty)
    second = latest(graph)
    assert set(second) == set(first) == {"observed_at", "outcome", "fingerprint", "receipt_id", "changed",
                                         "version", "source_position"}
    assert second["version"] == first["version"] + 1 and second["source_position"] == first["source_position"]
    assert first["receipt_id"] == second["receipt_id"]
    assert second["observed_at"] == second_time and second["outcome"] == empty
    assert second["changed"] is False and latest(reading.graph) == second
    assert latest(other) is None
    changed = {**empty, "degraded": [{"stage": "load", "reason": "fixture"}]}
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: record(graph, changed, second_time), range(2)))
    assert sum(row["changed"] for row in results) == 1
    assert len({row["receipt_id"] for row in results}) == 1
    # Reconstructing the adapter after restart preserves the accepted value.
    restarted = ProjectGraph(graph.database, graph.scope, graph.project)
    assert record(restarted, changed, first_time)["changed"] is False
    before = latest(graph)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: record(reading.graph, empty, second_time))
    with patch("agentos.storage.queue_groom.append", side_effect=RuntimeError("fixture journal unavailable")):
        rejected(RuntimeError, lambda: record(graph, empty, second_time))
    assert latest(graph) == before
    with admin.transaction():
        report = verify(admin, graph.scope.workspace)
    # Five observations; only the two changed ones are journal rows.
    assert before["version"] == 4 and journal_rows(admin, graph) == 2
    assert report == {"equal": True, "projects": 1, "observations": 2, "changed_receipts": 2, "heartbeats": 1}
    assert unchanged_skips_commit_order(admin, graph, changed, second_time)["version"] == 5
    # The reader can see the heartbeat but its own write changes no row.
    with reading.graph.database.transaction(reading.graph.scope) as conn:
        assert conn.execute("UPDATE agentos.queue_groom_heartbeat SET version=0 RETURNING 1").fetchall() == []
        assert len(conn.execute("SELECT 1 FROM agentos.queue_groom_heartbeat").fetchall()) == 1
    before = latest(graph)
    for column, value in (("fingerprint", "drifted"), ("version", 0), ("observed_at", "not a time")):
        with admin.transaction():
            admin.execute("SAVEPOINT fixture_heartbeat")
            admin.execute(f"UPDATE agentos.queue_groom_heartbeat SET {column}=%s WHERE workspace_id=%s",
                          (value, graph.scope.workspace))
            rejected((StorageError, ValueError), lambda: verify(admin, graph.scope.workspace))
            admin.execute("ROLLBACK TO SAVEPOINT fixture_heartbeat")
    with patch("agentos.storage.graph.GraphStore.put_node", side_effect=RuntimeError("fixture receipt unavailable")):
        rejected(RuntimeError, lambda: record(graph, empty, second_time))
    assert latest(graph) == before
    assert record(graph, empty, second_time)["changed"] is True
    assert record(other, empty, second_time)["changed"] is True
    rejected(ValueError, lambda: record(graph, {"retired": []}, second_time))
    rejected(ValueError, lambda: record(graph, {**empty, "degraded": [{"value": float("nan")}]}, second_time))
    rejected(ValueError, lambda: record(graph, empty, "2026-09-09T00:00:00"))
    rejected(ValueError, lambda: record(graph, {**empty, "degraded": ["x" * (4 * 1024 * 1024)]}, second_time))
    with admin.transaction():
        admin.execute("SAVEPOINT fixture_corruption")
        admin.execute("UPDATE agentos.graph_nodes SET payload=convert_to('{}','UTF8') WHERE workspace_id=%s AND id=%s",
                      (graph.scope.workspace, first["receipt_id"]))
        rejected(StorageError, lambda: verify(admin, graph.scope.workspace))
        admin.execute("ROLLBACK TO SAVEPOINT fixture_corruption")
    with admin.transaction():
        assert verify(admin, graph.scope.workspace)["changed_receipts"] == 4
    concurrent_groomers_agree(admin, graph, [empty, changed])
    rejected(psycopg.errors.InsufficientPrivilege, lambda: latest(ProjectGraph(
        graph.database, Scope(graph.scope.workspace, reading.graph.scope.principal), other.project)))


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-groom-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "queue groom proof")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                exercise_groom(admin, service, reading, ProjectGraph(database, scope, private))
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, scope.workspace, root, BlobStore(root / "bodies"), []):
            pass
        assert not list(root.rglob("*.db"))
        return {"public_service_heartbeat_uses_native_storage": True,
                "unchanged_observations_reuse_changed_receipt_across_restart": True,
                "unchanged_observations_skip_journal_and_commit_order_lock": True,
                "concurrent_groomers_count_every_observation_once": True,
                "heartbeat_drift_refuses_recovery": True,
                "concurrent_changed_outcome_appends_one_receipt": True,
                "heartbeat_and_receipt_rollback_together": True,
                "reader_write_denial_and_project_isolation": True,
                "receipt_drift_refuses_recovery": True, "cold_restore": True,
                "legacy_bookkeeping_import_complete": False, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
