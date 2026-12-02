"""One immutable launch identity per approved workflow version; no launch grants."""

from contextlib import contextmanager
from uuid import UUID
import json

from agentos.ids import ulid
from .database import StorageError, require_project
from .journal import append
from .process_registry import snapshot


def epoch(conn, scope, project):
    row = conn.execute("SELECT version FROM journal WHERE workspace_id=%s AND project_id=%s "
                       "AND stream=%s AND kind='launch.fenced' ORDER BY version DESC LIMIT 1",
                       (scope.workspace, project, f"launch-fence:{project}")).fetchone()
    return row["version"] + 1 if row else 0


def record(conn, scope, project, row, kind):
    position = append(conn, scope, project, stream=f"launch:{row['reservation_id']}", version=row["version"],
                      kind=kind, payload=snapshot(row))
    conn.execute("UPDATE launch_reservations SET source_position=%s WHERE workspace_id=%s AND reservation_id=%s",
                 (position, scope.workspace, row["reservation_id"]))


def fence(conn, scope, project, *, reason):
    current = epoch(conn, scope, project) + 1
    append(conn, scope, project, stream=f"launch-fence:{project}", version=current - 1, kind="launch.fenced",
           payload={"project_id": str(project), "epoch": current, "reason": reason})
    rows = conn.execute("UPDATE launch_reservations SET status='reconciliation_required',version=version+1 "
                        "WHERE workspace_id=%s AND project_id=%s AND status<>'reconciliation_required' RETURNING *",
                        (scope.workspace, project)).fetchall()
    for row in rows:
        record(conn, scope, project, row, "launch.reconciliation_required")
    return {"epoch": current, "records": len(rows)}


def comparison(conn, workspace):
    from psycopg.rows import dict_row

    history, fences = {}, {}
    with conn.cursor(name="launch_history") as cursor:
        cursor.execute("SELECT position,body FROM agentos.journal WHERE workspace_id=%s AND kind LIKE 'launch.%%' ORDER BY position", (workspace,))
        for position, raw in cursor:
            event = json.loads(bytes(raw))
            body, project = event["payload"], event["project"]
            if event["kind"] == "launch.fenced":
                expected_epoch = fences.get(project, 0) + 1
                if body["epoch"] != expected_epoch or event["version"] != expected_epoch - 1 or body["project_id"] != project:
                    raise StorageError("storage.launch_fence_history_invalid")
                fences[project] = expected_epoch
                continue
            identity = body["reservation_id"]
            previous = history.get(identity)
            if (event["kind"] not in {"launch.reserved", "launch.resolved", "launch.reconciliation_required", "launch.aborted"}
                    or body["version"] != (previous["version"] + 1 if previous else 0)
                    or event["version"] != body["version"] or body["project_id"] != project
                    or event["stream"] != f"launch:{identity}"):
                raise StorageError("storage.launch_history_invalid")
            history[identity] = {**body, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["reservation_id"]: {**snapshot(row), "source_position": row["source_position"]}
                  for row in cursor.execute("SELECT * FROM agentos.launch_reservations WHERE workspace_id=%s", (workspace,))}
    differences = sorted(key for key in history.keys() | actual.keys() if history.get(key) != actual.get(key))
    return {"equal": not differences, "rows": len(actual), "fenced_projects": len(fences), "mismatched_rows": differences}


class LaunchReservationStore:
    def __init__(self, graph, *, host):
        if not isinstance(host, UUID):
            raise ValueError("storage.launch_host_required")
        self.graph, self.host = graph, host
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            if conn.execute("SELECT 1 FROM hosts WHERE workspace_id=%s AND id=%s", (graph.scope.workspace, host)).fetchone() is None:
                raise StorageError("storage.launch_host_unavailable")
            self.epoch = epoch(conn, graph.scope, graph.project)

    @contextmanager
    def _access(self):
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project, write=True)
            if epoch(conn, self.graph.scope, self.graph.project) != self.epoch:
                raise StorageError("storage.launch_worker_fenced")
            yield conn

    def reserve(self, mission_id, workflow_version, *, owner):
        if type(workflow_version) is not int or workflow_version < 0 or not isinstance(owner, str) or not 1 <= len(owner) <= 256:
            raise ValueError("storage.invalid_launch_reservation")
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            mission = conn.execute("SELECT state,version FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                   (scope.workspace, project, mission_id)).fetchone()
            if mission is None or mission["state"] != "APPROVED" or mission["version"] != workflow_version:
                raise StorageError("storage.launch_workflow_changed")
            if conn.execute("SELECT 1 FROM admission_holds WHERE workspace_id=%s AND project_id=%s AND mission_id=%s LIMIT 1",
                            (scope.workspace, project, mission_id)).fetchone():
                raise StorageError("storage.launch_reconciliation_required")
            # A claim requires the reservation's version to be the mission's
            # current one, so an older reservation without a claim can never
            # launch (and the launch guard re-checks the version before any
            # spawn). Settle it rather than refuse this launch forever.
            for stale in conn.execute("SELECT reservation_id FROM launch_reservations r WHERE r.workspace_id=%s "
                                      "AND r.project_id=%s AND r.mission_id=%s AND r.status='reserved' AND r.workflow_version<%s "
                                      "AND NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.workspace_id=r.workspace_id "
                                      "AND c.reservation_id=r.reservation_id)",
                                      (scope.workspace, project, mission_id, workflow_version)).fetchall():
                aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 WHERE workspace_id=%s "
                                       "AND reservation_id=%s AND status='reserved' RETURNING *",
                                       (scope.workspace, stale["reservation_id"])).fetchone()
                if aborted:
                    record(conn, scope, project, aborted, "launch.aborted")
            if conn.execute("SELECT 1 FROM launch_reservations WHERE workspace_id=%s AND project_id=%s AND mission_id=%s "
                            "AND (status='reconciliation_required' OR (status='reserved' AND workflow_version<>%s)) LIMIT 1",
                            (scope.workspace, project, mission_id, workflow_version)).fetchone():
                raise StorageError("storage.launch_reconciliation_required")
            existing = conn.execute("SELECT * FROM launch_reservations WHERE workspace_id=%s AND project_id=%s "
                                    "AND mission_id=%s AND workflow_version=%s",
                                    (scope.workspace, project, mission_id, workflow_version)).fetchone()
            if existing:
                if existing["host_id"] != self.host or existing["epoch"] != self.epoch or existing["status"] != "reserved":
                    raise StorageError("storage.launch_identity_unavailable")
                return snapshot(existing), False
            row = conn.execute("INSERT INTO launch_reservations VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved',0,"
                               "clock_timestamp(),NULL,(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *",
                               (scope.workspace, project, self.host, ulid().lower(), mission_id, workflow_version,
                                owner, ulid().lower(), self.epoch, scope.workspace)).fetchone()
            record(conn, scope, project, row, "launch.reserved")
            return snapshot(row), True

    def resolve(self, reservation_id, run_id, *, expected_run_id=None):
        with self._access() as conn:
            self.resolve_recorded(conn, reservation_id, run_id, expected_run_id=expected_run_id)

    def resolve_recorded(self, conn, reservation_id, run_id, *, expected_run_id=None):
        """Resolve within the caller's scoped write transaction."""
        scope, project = self.graph.scope, self.graph.project
        require_project(conn, scope, project, write=True)
        if epoch(conn, scope, project) != self.epoch:
            raise StorageError("storage.launch_worker_fenced")
        row = conn.execute("SELECT * FROM launch_reservations WHERE workspace_id=%s AND project_id=%s AND reservation_id=%s",
                           (scope.workspace, project, reservation_id)).fetchone()
        if (row is None or row["host_id"] != self.host or row["epoch"] != self.epoch
                or row["status"] not in {"reserved", "resolved"} or row["run_id"] != run_id
                or row["run_id"] != (expected_run_id or run_id)):
            raise StorageError("storage.launch_identity_unavailable")
        run = conn.execute("SELECT 1 FROM graph_nodes n JOIN graph_edges e ON e.workspace_id=n.workspace_id "
                           "AND e.project_id=n.project_id AND e.dst=n.id WHERE n.workspace_id=%s AND n.project_id=%s "
                           "AND n.id=%s AND n.type='Run' AND e.src=%s AND e.type='executed_as' AND e.kind='asserted' "
                           "AND convert_from(n.provenance,'UTF8')::jsonb->>'mission'=%s",
                           (scope.workspace, project, run_id, row["mission_id"], row["mission_id"])).fetchone()
        if run is None:
            raise StorageError("storage.launch_run_unavailable")
        if row["status"] == "resolved":
            return
        updated = conn.execute("UPDATE launch_reservations SET status='resolved',resolved_at=clock_timestamp(),version=version+1 "
                               "WHERE workspace_id=%s AND reservation_id=%s RETURNING *", (scope.workspace, reservation_id)).fetchone()
        record(conn, scope, project, updated, "launch.resolved")
