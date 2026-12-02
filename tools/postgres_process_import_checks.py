"""Generated process evidence and assertions for the combined migration proof."""

from agentos.runner.process import _REGISTRY_DDL
from agentos.storage import recovery
from agentos.storage.database import Scope, StorageError
from agentos.storage.process_import import import_processes
from agentos.storage.process_observations import ProcessObservationStore
from tools.postgres_core_proof import rejected


def fixture(source, run, private_run, mission, private_mission):
    source.executescript(_REGISTRY_DDL)
    source.executemany("INSERT INTO processes VALUES(?,?,?,?,?,?)", [
        (run, 123, "/absent/private/run", "running", "2024-01-01Z", "2024-01-02T03:04:05.123456-07:00"),
        (private_run, 123, "/absent/private/other", "finished", "original spelling", "2024-01-03Z"),
        ("pending-without-Run", 456, "/absent/pending", "future-status", "2024-01-01Z", "2024-01-03Z")])
    source.executemany("INSERT INTO wedged_idle_samples VALUES(?,?,?,?,?)", [
        (run, 33, 1.25, "2024-01-02T03:04:05Z", "[ [0, 0.0], [-1, -0.125] ]"),
        (private_run, None, None, None, None),
        ("sample-without-registry", 0, 0.0, "historical timestamp", "unknown historical encoding")])
    source.commit()
    rows = {kind: [dict(row) for row in source.execute(f"SELECT * FROM {table} ORDER BY run_node_id")]
            for kind, table in (("process", "processes"), ("idle_sample", "wedged_idle_samples"))}
    return {run: mission, private_run: private_mission, "pending-without-Run": mission,
            "sample-without-registry": mission}, rows


def check_archives(report, blobs, original):
    assert report["rows"] == {"process": 3, "idle_sample": 3}
    assert report["missing_graph_runs"] == 2 and report["missing_process_rows"] == 1
    assert not report["process_authority_transferred"]
    archived = {kind: [] for kind in original}
    for reference in report["source_archives"]:
        evidence = blobs.read_json(reference)
        archived[evidence["kind"]].append(evidence["row"])
    assert archived == original


def check_runtime(database, admin, scope, reader, project, private, blobs):
    import psycopg

    store = ProcessObservationStore(database)
    rows, after = [], None
    while True:
        page = store.page(scope, project, after=after, limit=1)
        rows += page["items"]
        after = page["next_after"]
        if after is None:
            break
    assert len(rows) == 4 and len(store.page(scope, private)["items"]) == 2
    assert store.page(Scope(scope.workspace, reader), project)["items"] == rows
    assert all(row["evidence_only"] for row in rows)
    assert any(row["recorded_status"] == "running" for row in rows)
    assert sum(not row["graph_run_present"] for row in rows) == 2
    assert sum(not row["process_row_present"] for row in rows) == 1
    rejected(psycopg.errors.InsufficientPrivilege, lambda: store.page(Scope(scope.workspace, reader), private))
    with database.transaction(Scope(scope.workspace, reader)) as conn:
        visible = conn.execute("SELECT * FROM process_observations").fetchall()
        assert len(visible) == 4
        assert not {"supervisor_pid", "run_dir", "window_deltas", "status"} & visible[0].keys()
    for statement in ("UPDATE process_observations SET recorded_status='running'", "DELETE FROM process_observations",
                      "INSERT INTO process_observations SELECT * FROM process_observations"):
        def denied():
            with database.transaction(scope) as conn:
                conn.execute(statement)
        rejected(psycopg.errors.InsufficientPrivilege, denied)
    with admin.transaction():
        rejected(psycopg.errors.CheckViolation, lambda: admin.execute("UPDATE agentos.process_observations SET evidence_only=false"))
    for assignment in ("observed_at='changed'", "graph_run_present=NOT graph_run_present", "process_row_present=NOT process_row_present"):
        with admin.transaction():
            admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            admin.execute("UPDATE agentos.process_observations SET " + assignment + " WHERE workspace_id=%s", (scope.workspace,))
            assert not recovery.verify(admin, scope.workspace, blobs)["healthy"]
            raise psycopg.Rollback()


def check_empty(adopt, admin, scope, source, project, options, blobs):
    report = adopt(actor=scope, source=source, **(options | {"deferral_projects": {}, "process_projects": {}}))
    assert report["domains"]["process_observations"]["rows"] == {"process": 0, "idle_sample": 0}
    rejected(StorageError, lambda: import_processes(admin, source, scope, process_projects={}, anchor_project=project, blobs=blobs))
    return report
