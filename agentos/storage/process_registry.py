"""Native host-bound process registry; restored records do not authorize PIDs."""

from contextlib import contextmanager
from datetime import timezone
from pathlib import Path
from uuid import UUID
import math

from agentos.runner.process import ProcessHandle, RunPaths, WedgedIdleSample, fold_wedged_idle, TERMINAL_PROCESS_STATUSES
from .database import StorageError, require_project
from .graph import GraphStore
from .journal import append


def supervisor_identity(run, *, remote=False):
    """The (pid, run directory) a Run recorded for its supervisor, local or remote."""
    payload = run.payload
    location = payload.get("remote_location") or {} if remote else payload
    pid = location.get("supervisor_pid")
    return pid if type(pid) is int else None, payload.get("remote_run_dir" if remote else "run_dir")


def snapshot(row):
    return {key: value.astimezone(timezone.utc).isoformat() if hasattr(value, "isoformat") else str(value) if isinstance(value, UUID) else value
            for key, value in row.items() if key not in ("workspace_id", "source_position")}


def record(conn, scope, project, row, kind):
    body = snapshot(row)
    position = append(conn, scope, project, stream=f"process:{row['run_node_id']}",
                      version=row["version"], kind=kind, payload=body)
    conn.execute("UPDATE process_registry SET source_position=%s WHERE workspace_id=%s AND run_node_id=%s",
                 (position, scope.workspace, row["run_node_id"]))
    return position


def fence(conn, scope, project, *, reason):
    """Called in the recovery transaction after the workspace write lock."""
    prior = conn.execute("SELECT epoch FROM process_registry_fences WHERE workspace_id=%s AND project_id=%s FOR UPDATE",
                         (scope.workspace, project)).fetchone()
    epoch = prior["epoch"] + 1 if prior else 1
    position = append(conn, scope, project, stream=f"process-fence:{project}", version=epoch - 1,
                      kind="process.fenced", payload={"project_id": str(project), "epoch": epoch, "reason": reason})
    conn.execute("INSERT INTO process_registry_fences VALUES(%s,%s,%s,%s) "
                 "ON CONFLICT(workspace_id,project_id) DO UPDATE SET epoch=EXCLUDED.epoch,source_position=EXCLUDED.source_position",
                 (scope.workspace, project, epoch, position))
    rows = conn.execute("UPDATE process_registry SET status='reconciliation_required',version=version+1,"
                        "updated_at=clock_timestamp() WHERE workspace_id=%s AND project_id=%s "
                        "AND status<>'reconciliation_required' RETURNING *", (scope.workspace, project)).fetchall()
    for row in rows:
        record(conn, scope, project, row, "process.reconciliation_required")
    return {"epoch": epoch, "records": len(rows)}


class PostgresProcessRegistry:
    def __init__(self, database, scope, project, *, host):
        if not isinstance(host, UUID):
            raise ValueError("storage.process_host_required")
        self.database, self.scope, self.project, self.host = database, scope, project, host
        with database.transaction(scope) as conn:
            require_project(conn, scope, project)
            if conn.execute("SELECT 1 FROM hosts WHERE workspace_id=%s AND id=%s", (scope.workspace, host)).fetchone() is None:
                raise StorageError("storage.process_host_unavailable")
            row = conn.execute("SELECT epoch FROM process_registry_fences WHERE workspace_id=%s AND project_id=%s",
                               (scope.workspace, project)).fetchone()
            self.epoch = row["epoch"] if row else 0

    @contextmanager
    def _access(self, *, write=False):
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project, write=write)
            fence_row = conn.execute("SELECT epoch,source_position FROM process_registry_fences "
                                     "WHERE workspace_id=%s AND project_id=%s", (self.scope.workspace, self.project)).fetchone()
            if self.epoch != (fence_row["epoch"] if fence_row else 0):
                raise StorageError("storage.process_worker_fenced")
            yield conn, fence_row["source_position"] if fence_row else 0

    def _row(self, conn, run_id, *, any_host=False):
        return conn.execute("SELECT * FROM process_registry WHERE workspace_id=%s AND project_id=%s "
                            "AND (host_id=%s OR %s) AND run_node_id=%s",
                            (self.scope.workspace, self.project, self.host, any_host, run_id)).fetchone()

    def record(self, handle: ProcessHandle):
        with self._access(write=True) as (conn, _):
            self.record_locked(conn, handle)

    def record_locked(self, conn, handle: ProcessHandle, *, host=None):
        """Register in an existing launch-adoption transaction with the same fences.

        ``host`` is another registered host when the supervisor runs there (a
        remote placement); the Run then binds through its remote launch facts.
        """
        host = self.host if host is None else host
        pid, directory = handle.supervisor_pid, handle.paths.run_dir.as_posix()
        if type(pid) is not int or not 0 < pid < 2**31 or not handle.paths.run_dir.is_absolute():
            raise ValueError("storage.invalid_process_handle")
        require_project(conn, self.scope, self.project, write=True)
        fenced = conn.execute("SELECT epoch,source_position FROM process_registry_fences WHERE workspace_id=%s AND project_id=%s",
                              (self.scope.workspace, self.project)).fetchone()
        if self.epoch != (fenced["epoch"] if fenced else 0):
            raise StorageError("storage.process_worker_fenced")
        graph = GraphStore(conn, self.scope, self.project, project_only=True)
        run = graph.require(handle.run_node_id)
        if run.type != "Run" or supervisor_identity(run, remote=host != self.host) != (pid, directory):
            raise StorageError("storage.process_run_binding_mismatch")
        original = conn.execute("SELECT position FROM journal WHERE workspace_id=%s AND project_id=%s "
                                "AND stream=%s AND kind='graph.node_created'",
                                (self.scope.workspace, self.project, f"node:{run.id}")).fetchone()
        if original is None or original["position"] <= (fenced["source_position"] if fenced else 0):
            raise StorageError("storage.process_reconciliation_required")
        prior = conn.execute("SELECT * FROM process_registry WHERE workspace_id=%s AND run_node_id=%s",
                             (self.scope.workspace, run.id)).fetchone()
        if prior:
            if (prior["project_id"], prior["host_id"], prior["supervisor_pid"], prior["run_dir"], prior["status"], prior["epoch"]) != (
                    self.project, host, pid, directory, "running", self.epoch):
                raise StorageError("storage.process_identity_conflict")
            return
        row = conn.execute(
            "INSERT INTO process_registry(workspace_id,project_id,host_id,run_node_id,supervisor_pid,run_dir,status,"
            "epoch,version,created_at,updated_at,source_position) "
            "VALUES(%s,%s,%s,%s,%s,%s,'running',%s,0,clock_timestamp(),clock_timestamp(),%s) RETURNING *",
            (self.scope.workspace, self.project, host, run.id, pid, directory, self.epoch, original["position"])).fetchone()
        record(conn, self.scope, self.project, row, "process.recorded")

    def mark(self, run_node_id, status):
        """Mark the Run's one registry row, on whichever registered host it runs."""
        if status not in TERMINAL_PROCESS_STATUSES:
            raise ValueError("storage.invalid_process_status")
        with self._access(write=True) as (conn, _):
            self._mark(conn, run_node_id, status)

    def mark_locked(self, conn, run_node_id, status):
        """Mark in an existing launch-settlement transaction with the same fence."""
        if status not in TERMINAL_PROCESS_STATUSES:
            raise ValueError("storage.invalid_process_status")
        require_project(conn, self.scope, self.project, write=True)
        fenced = conn.execute("SELECT epoch FROM process_registry_fences WHERE workspace_id=%s AND project_id=%s",
                              (self.scope.workspace, self.project)).fetchone()
        if self.epoch != (fenced["epoch"] if fenced else 0):
            raise StorageError("storage.process_worker_fenced")
        self._mark(conn, run_node_id, status)

    def _mark(self, conn, run_node_id, status):
        prior = self._row(conn, run_node_id, any_host=True)
        if prior is None or prior["status"] == status:
            return
        if prior["status"] == "reconciliation_required":
            raise StorageError("storage.process_reconciliation_required")
        row = conn.execute("UPDATE process_registry SET status=%s,version=version+1,updated_at=clock_timestamp() "
                           "WHERE workspace_id=%s AND run_node_id=%s RETURNING *",
                           (status, self.scope.workspace, run_node_id)).fetchone()
        record(conn, self.scope, self.project, row, "process.marked")

    def get(self, run_node_id):
        with self._access() as (conn, _):
            row = self._row(conn, run_node_id)
            if row is None:
                return None
            if row["status"] == "reconciliation_required":
                raise StorageError("storage.process_reconciliation_required")
            return ProcessHandle(row["run_node_id"], row["supervisor_pid"], RunPaths(Path(row["run_dir"])))

    def active(self):
        with self._access() as (conn, _):
            rows = conn.execute("SELECT * FROM process_registry WHERE workspace_id=%s AND project_id=%s "
                                "AND host_id=%s AND status='running' ORDER BY run_node_id LIMIT 1001",
                                (self.scope.workspace, self.project, self.host)).fetchall()
            if len(rows) > 1000:
                raise StorageError("storage.process_page_required")
            return [snapshot(row) for row in rows]

    def sample_wedged_idle(self, run_node_id, *, output_bytes, cpu_seconds,
                           min_interval_seconds=5.0, threshold=3, history_limit=6):
        if (type(history_limit) is not int or not 1 <= history_limit <= 100
                or output_bytes is not None and (type(output_bytes) is not int or output_bytes < 0)
                or cpu_seconds is not None and (type(cpu_seconds) not in (int, float) or not math.isfinite(cpu_seconds) or cpu_seconds < 0)
                or not math.isfinite(min_interval_seconds) or min_interval_seconds < 0):
            raise ValueError("storage.invalid_idle_sample")
        from psycopg.types.json import Jsonb
        with self._access(write=True) as (conn, _):
            row = self._row(conn, run_node_id)
            if row is None:
                return WedgedIdleSample([], False)
            if row["status"] == "reconciliation_required":
                raise StorageError("storage.process_reconciliation_required")
            now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].astimezone(timezone.utc).isoformat()
            sample, changed = fold_wedged_idle(
                row["idle_sample"], output_bytes=output_bytes, cpu_seconds=cpu_seconds, now=now,
                min_interval_seconds=min_interval_seconds, threshold=threshold, history_limit=history_limit)
            if changed:
                body = {"output_bytes": output_bytes, "cpu_seconds": cpu_seconds,
                        "sampled_at": now, "window_deltas": sample.window_deltas}
                row = conn.execute("UPDATE process_registry SET idle_sample=%s,version=version+1,updated_at=clock_timestamp() "
                                   "WHERE workspace_id=%s AND run_node_id=%s RETURNING *",
                                   (Jsonb(body), self.scope.workspace, run_node_id)).fetchone()
                record(conn, self.scope, self.project, row, "process.sampled")
            return sample
