"""Preserve registry and idle-sample rows without adopting any process authority."""

from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .graph import verify as verify_graph
from .journal import append
from .process_observations import COLUMNS, retained, verify
from .workflow_source import graph_manifest


def import_processes(conn, snapshot, scope, *, process_projects, anchor_project, blobs):
    """Admin only. Explicitly map all run IDs, including absent historical Runs.

    Archived paths are never followed, PIDs never probed, idle windows never
    resumed. Existing graph nodes must be Runs in the mapped project. Missing
    graph or registry rows are recorded without inventing them.
    """
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        rows = {}
        for kind, table in (("process", "processes"), ("idle_sample", "wedged_idle_samples")):
            if {row["name"] for row in source.execute(f"PRAGMA table_info({table})")} != set(COLUMNS[kind]):
                raise StorageError("storage.legacy_process_schema_mismatch")
            rows[kind] = [dict(row) for row in source.execute(f"SELECT * FROM {table} ORDER BY run_node_id")]
        if set(process_projects) != {row["run_node_id"] for group in rows.values() for row in group}:
            raise StorageError("storage.legacy_process_mapping_mismatch")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.legacy_process_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            for project in {anchor_project, *process_projects.values()}:
                require_project(runtime, scope, project, write=True)
            if (runtime.execute("SELECT 1 FROM process_observations WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'process_observation%%' LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.legacy_process_target_not_empty")
            manifest = graph_manifest(conn, source, scope.workspace, blobs)
            if not graph.verify_integrity()["healthy"] or not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.legacy_process_graph_unhealthy")
            present = {row["run_node_id"] for row in rows["process"]}
            archives, absent_runs, absent_processes = [], set(), set()
            for kind, group in rows.items():
                for row in group:
                    run, project = row["run_node_id"], process_projects[row["run_node_id"]]
                    node = source.execute("SELECT type FROM nodes WHERE id=?", (run,)).fetchone()
                    if node is not None and (node[0] != "Run" or manifest["node_projects"].get(run) != str(project)):
                        raise StorageError("storage.legacy_process_binding_mismatch")
                    current = retained(kind, row, graph_run_present=node is not None, process_row_present=run in present)
                    if node is None:
                        absent_runs.add(run)
                    if run not in present:
                        absent_processes.add(run)
                    archive = blobs.put_json({"schema": "agentos.legacy-process-observation.v1", "project": str(project),
                        "kind": kind, "row": row, "graph_run_present": node is not None, "process_row_present": run in present})
                    position = append(runtime, scope, project, stream=f"process_observation:{kind}:{run}", version=0,
                                      kind="process_observation.baseline", payload={"current": current, "legacy_ref": archive})
                    runtime.execute("INSERT INTO process_observations(workspace_id,project_id,run_id,kind,recorded_status,"
                        "observed_at,graph_run_present,process_row_present,source_position) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (scope.workspace, project, run, kind, current["recorded_status"], current["observed_at"],
                         current["graph_run_present"], current["process_row_present"], position))
                    archives.append(archive)
            counts = {kind: len(group) for kind, group in rows.items()}
            append(runtime, scope, anchor_project, stream="legacy:process_observations", version=0,
                   kind="process_observations.imported", payload={"rows": counts, "process_authority_transferred": False})
        if not verify(conn, scope.workspace, blobs)["equal"]:
            raise StorageError("storage.legacy_process_comparison_failed")
        return {"rows": counts, "source_archives": archives, "missing_graph_runs": len(absent_runs),
                "missing_process_rows": len(absent_processes), "process_authority_transferred": False,
                "work_launched": False, "service_ready": False}
