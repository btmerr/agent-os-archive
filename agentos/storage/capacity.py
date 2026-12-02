"""Native capacity reservation for a trusted dispatcher, not an execution API.

Caps come from the dispatcher's existing policy. Project IDs and registered host
IDs are capacity identities; legacy checkout strings cannot manufacture slots.
A claim occupies the placed execution host (the dispatcher's own host unless a
placement names another registered host); the dispatcher's launch reservation
keeps ownership of the dispatch right either way.
Server launch adoption remains separate. No method starts a process or provider.
"""

from .query_pages import complete_rows
from contextlib import contextmanager
import json
from uuid import UUID, uuid4

from .database import StorageError, require_project, FencedDatabase
from .launch_reservations import LaunchReservationStore, epoch
from .capacity_history import record
from . import capacity_rules


def occupants(conn, scope, *, replacing_mission=None):
    if not conn.execute("SELECT workspace_visibility_complete() AS complete").fetchone()["complete"]:
        raise StorageError("storage.capacity_visibility_incomplete")
    if conn.execute("SELECT 1 FROM admission_holds WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone():
        raise StorageError("storage.capacity_reconciliation_required")
    rows = list(complete_rows(conn, "SELECT c.mission_id,c.project_id,c.host_id,c.engine_id,c.writable_paths "
                        "FROM capacity_claims c WHERE workspace_id=%s AND status<>'released'",
                        (scope.workspace,)))

    claims = {row["mission_id"]: row for row in rows if row["mission_id"] != replacing_mission}
    active = list(complete_rows(conn, "SELECT m.id,m.project_id,m.state,m.run_id,n.payload,r.payload AS run_payload,p.host_id,p.status AS process_status "
                          "FROM missions m LEFT JOIN graph_nodes n ON n.workspace_id=m.workspace_id AND n.id=m.id "
                          "LEFT JOIN graph_nodes r ON r.workspace_id=m.workspace_id AND r.project_id=m.project_id AND r.id=m.run_id "
                          "LEFT JOIN process_registry p ON p.workspace_id=m.workspace_id AND p.project_id=m.project_id AND p.run_node_id=m.run_id "
                          "WHERE m.workspace_id=%s AND m.state IN ('RUNNING','VERIFYING','REVIEWING')",
                          (scope.workspace,)))

    for row in active:
        if row["id"] == replacing_mission:
            continue
        collecting = prepared_return(conn, scope, row)
        payload = json.loads(bytes(row["payload"])) if row["payload"] is not None else None
        if not isinstance(payload, dict) or row["state"] == "RUNNING" and not collecting and (
                row["host_id"] is None or row["process_status"] == "reconciliation_required"):
            raise StorageError("storage.capacity_active_run_unreconciled")
        claim = claims.get(row["id"])
        if claim:
            if (claim["project_id"] != row["project_id"] or claim["engine_id"] != str(payload.get("engine") or "codex")
                    or row["state"] == "RUNNING" and not collecting and claim["host_id"] != row["host_id"]):
                raise StorageError("storage.capacity_active_run_unreconciled")
            continue
        claims[row["id"]] = {"mission_id": row["id"], "project_id": row["project_id"],
                              "host_id": row["host_id"] if row["state"] == "RUNNING" and not collecting else None,
                              "engine_id": str(payload.get("engine") or "codex"),
                              "writable_paths": payload.get("writable_paths") or []}
    return list(claims.values())


def prepared_return(conn, scope, row):
    """A durably finished remote executor now owns pipeline work, not an engine slot."""
    if row["state"] != "RUNNING" or row["run_payload"] is None:
        return False
    payload = json.loads(bytes(row["run_payload"]))
    prepared = payload.get("prepared_candidate")
    if (payload.get("run_kind") != "prepared_candidate" or payload.get("execution_host") != "local"
            or not isinstance(prepared, dict) or not isinstance(prepared.get("remote_run_id"), str)):
        return False
    # An integration claim can represent a spawned process whose registration
    # was interrupted. Preserve unknown occupancy until it is reconciled.
    if conn.execute("SELECT 1 FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id "
            "AND n.project_id=e.project_id AND n.id=e.dst WHERE e.workspace_id=%s AND e.project_id=%s "
            "AND e.src=%s AND e.type='produced' AND e.kind='asserted' AND n.type='Event' "
            "AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='upstream.integration_claimed' LIMIT 1",
            (scope.workspace, row["project_id"], row["run_id"])).fetchone():
        return False
    return conn.execute(
        "SELECT 1 FROM process_registry p JOIN graph_nodes n ON n.workspace_id=p.workspace_id "
        "AND n.project_id=p.project_id AND n.id=p.run_node_id WHERE p.workspace_id=%s AND p.project_id=%s "
        "AND p.run_node_id=%s AND p.status='finished' AND n.type='Run' "
        "AND convert_from(n.provenance,'UTF8')::jsonb->>'mission'=%s "
        "AND convert_from(n.payload,'UTF8')::jsonb->>'execution_host'<>'local'",
        (scope.workspace, row["project_id"], prepared["remote_run_id"], row["id"])).fetchone() is not None


class CapacityStore:
    def __init__(self, graph, *, host):
        self.graph, self.host = graph, host
        self.reservations = LaunchReservationStore(graph, host=host)

    @contextmanager
    def _access(self):
        graph = self.graph
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project, write=True)
            if epoch(conn, graph.scope, graph.project) != self.reservations.epoch:
                raise StorageError("storage.capacity_worker_fenced")
            yield conn

    def _reservation(self, conn, identity):
        scope, project = self.graph.scope, self.graph.project
        row = conn.execute("SELECT r.*,m.state,m.version AS current_version,n.payload FROM launch_reservations r "
                           "JOIN missions m ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id "
                           "JOIN graph_nodes n ON n.workspace_id=m.workspace_id AND n.project_id=m.project_id AND n.id=m.id "
                           "WHERE r.workspace_id=%s AND r.project_id=%s AND r.reservation_id=%s",
                           (scope.workspace, project, identity)).fetchone()
        if (row is None or row["host_id"] != self.host or row["epoch"] != self.reservations.epoch
                or row["status"] != "reserved" or row["state"] != "APPROVED"
                or row["current_version"] != row["workflow_version"]):
            raise StorageError("storage.capacity_reservation_changed")
        return row

    @staticmethod
    def _placement(placement):
        """The execution host and checkout root a claim occupies; None means the dispatcher's own."""
        if placement is None:
            return None, None
        try:
            return UUID(str(placement["host_id"])), str(placement["checkout_root"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("storage.capacity_placement_invalid") from None

    @staticmethod
    def _duration(seconds):
        if type(seconds) is not int or not 1 <= seconds <= 600:
            raise ValueError("storage.capacity_lease_invalid")
        return seconds

    def claim(self, reservation_id, *, engine_cap, repository_cap, lease_seconds=60, placement=None):
        from psycopg.types.json import Jsonb

        self._duration(lease_seconds)
        capacity_rules.policy(engine_cap, repository_cap)
        execution_host, root = self._placement(placement)
        host = execution_host or self.host
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            reservation = self._reservation(conn, reservation_id)
            payload = json.loads(bytes(reservation["payload"]))
            engine, paths = capacity_rules.requirements(conn, scope, project, host, payload, root=root)
            if conn.execute("SELECT 1 FROM capacity_claims WHERE workspace_id=%s AND reservation_id=%s",
                            (scope.workspace, reservation_id)).fetchone():
                raise StorageError("storage.capacity_claim_already_recorded")
            assessment = capacity_rules.assess(occupants(conn, scope), mission_id=reservation["mission_id"],
                project=project, host=host, engine=engine, paths=paths, engine_cap=engine_cap, repository_cap=repository_cap)
            if assessment["blocker"]:
                refusal = StorageError(assessment["blocker"])
                refusal.holder = assessment["holder"]
                raise refusal
            row = conn.execute("INSERT INTO capacity_claims VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                               "clock_timestamp()+make_interval(secs=>%s),%s,'reserved',0,clock_timestamp(),"
                               "(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *",
                               (scope.workspace, project, reservation_id, reservation["mission_id"], host, scope.principal,
                                engine, Jsonb(paths), engine_cap, repository_cap, uuid4(), lease_seconds,
                                self.reservations.epoch, scope.workspace)).fetchone()
            return record(conn, scope, project, row)

    def preview(self, mission_id, *, engine_cap, repository_cap, placement=None):
        """Observe bound capacity without reserving identity, claims or journal facts."""
        capacity_rules.policy(engine_cap, repository_cap)
        execution_host, root = self._placement(placement)
        host = execution_host or self.host
        scope, project = self.graph.scope, self.graph.project
        with self.graph.database.transaction(scope, snapshot=True) as conn:
            require_project(conn, scope, project)
            if epoch(conn, scope, project) != self.reservations.epoch:
                raise StorageError("storage.capacity_worker_fenced")
            row = conn.execute("SELECT n.payload,m.version FROM missions m JOIN graph_nodes n "
                               "ON n.workspace_id=m.workspace_id AND n.project_id=m.project_id AND n.id=m.id "
                               "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s AND m.state='APPROVED'",
                               (scope.workspace, project, mission_id)).fetchone()
            if row is None:
                raise StorageError("storage.capacity_mission_not_approved")
            engine, paths = capacity_rules.requirements(conn, scope, project, host, json.loads(bytes(row["payload"])), root=root)
            result = capacity_rules.assess(occupants(conn, scope), mission_id=mission_id, project=project, host=host,
                engine=engine, paths=paths, engine_cap=engine_cap, repository_cap=repository_cap)
            return {**result, "workflow_version": row["version"]}

    def _live(self, conn, reservation_id, token):
        if not isinstance(token, UUID):
            raise ValueError("storage.capacity_token_required")
        scope, project = self.graph.scope, self.graph.project
        row = conn.execute("SELECT c.* FROM capacity_claims c JOIN launch_reservations r ON r.workspace_id=c.workspace_id "
                           "AND r.reservation_id=c.reservation_id WHERE c.workspace_id=%s AND c.project_id=%s AND c.reservation_id=%s "
                           "AND c.token=%s AND c.principal_id=%s AND r.host_id=%s AND c.epoch=%s "
                           "AND c.lease_until>clock_timestamp() AND c.status IN ('reserved','dispatched')",
                           (scope.workspace, project, reservation_id, token, scope.principal, self.host, self.reservations.epoch)).fetchone()
        if row is None:
            raise StorageError("storage.capacity_claim_not_live")
        return row

    def begin(self, reservation_id, token):
        """Consume the one dispatch right. A repeated call is never success."""
        with self._access() as conn:
            row = self._live(conn, reservation_id, token)
            self._reservation(conn, reservation_id)
            if row["status"] != "reserved":
                raise StorageError("storage.capacity_dispatch_already_started")
            return self._change(conn, reservation_id, "dispatched", token=token)

    def renew(self, reservation_id, token, *, lease_seconds=60):
        self._duration(lease_seconds)
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            self._live(conn, reservation_id, token)
            row = conn.execute("UPDATE capacity_claims SET lease_until=clock_timestamp()+make_interval(secs=>%s),version=version+1 "
                               "WHERE workspace_id=%s AND reservation_id=%s AND lease_until>clock_timestamp() RETURNING *",
                               (lease_seconds, scope.workspace, reservation_id)).fetchone()
            if row is None:
                raise StorageError("storage.capacity_claim_not_live")
            return record(conn, scope, project, row)

    def release_unused(self, reservation_id, token):
        with self._access() as conn:
            if self._live(conn, reservation_id, token)["status"] != "reserved":
                raise StorageError("storage.capacity_external_outcome_unreconciled")
            return self._change(conn, reservation_id, "released", token=token)

    def reconcile_stopped(self, reservation_id, *, expected_version):
        from .capacity_recovery import reconcile_stopped
        return reconcile_stopped(self, reservation_id, expected_version=expected_version)

    def interrupt_dispatch(self, reservation_id, token, *, code):
        """Revoke this dispatcher's writes without assuming its external outcome."""
        from .graph import GraphStore
        if not isinstance(token, UUID) or not isinstance(code, str) or not 1 <= len(code) <= 160:
            raise ValueError("storage.capacity_interruption_invalid")
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            row = conn.execute("SELECT c.mission_id FROM capacity_claims c JOIN launch_reservations r "
                               "ON r.workspace_id=c.workspace_id AND r.reservation_id=c.reservation_id "
                               "WHERE c.workspace_id=%s AND c.project_id=%s AND c.reservation_id=%s AND c.token=%s "
                               "AND c.principal_id=%s AND r.host_id=%s AND c.epoch=%s "
                               "AND c.status='dispatched'", (scope.workspace, project, reservation_id, token,
                                scope.principal, self.host, self.reservations.epoch)).fetchone()
            if row is None:
                raise StorageError("storage.capacity_claim_not_owned")
            graph = GraphStore(conn, scope, project, project_only=True)
            event = graph.put_node("Event", {"kind": "launch.dispatch_interrupted", "reservation_id": reservation_id,
                "mission": row["mission_id"], "code": code}, {"creator": str(scope.principal)})
            graph.put_edge(row["mission_id"], event.id, "produced")
            return self._change(conn, reservation_id, "reconciliation_required")

    def transfer_to_run(self, reservation_id, token):
        """Transfer occupancy only to the exact recorded RUNNING mission on the claim's host."""
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            if self._live(conn, reservation_id, token)["status"] != "dispatched":
                raise StorageError("storage.capacity_dispatch_not_started")
            row = conn.execute("SELECT r.run_id FROM launch_reservations r JOIN missions m "
                               "ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id "
                               "JOIN capacity_claims c ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
                               "JOIN process_registry p ON p.workspace_id=r.workspace_id AND p.project_id=r.project_id AND p.run_node_id=r.run_id "
                               "LEFT JOIN process_registry_fences f ON f.workspace_id=p.workspace_id AND f.project_id=p.project_id "
                               "WHERE r.workspace_id=%s AND r.project_id=%s AND r.reservation_id=%s "
                               "AND m.state='RUNNING' AND m.run_id=r.run_id AND m.version>r.workflow_version "
                               "AND p.host_id=c.host_id AND p.status='running' AND p.epoch=COALESCE(f.epoch,0)",
                               (scope.workspace, project, reservation_id)).fetchone()
            if row is None:
                raise StorageError("storage.capacity_run_unavailable")
            self.reservations.resolve_recorded(conn, reservation_id, row["run_id"])
            return self._change(conn, reservation_id, "released", token=token)

    def dispatch_graph(self, reservation_id, token):
        """Fence a dispatcher's graph, workflow and registry transactions."""
        from .project_graph import ProjectGraph

        graph = self.graph
        def validate(conn):
            if epoch(conn, graph.scope, graph.project) != self.reservations.epoch:
                raise StorageError("storage.capacity_worker_fenced")
            if self._live(conn, reservation_id, token)["status"] != "dispatched":
                raise StorageError("storage.capacity_dispatch_not_started")
        database = FencedDatabase(graph.database, graph.scope, graph.project,
            identity=("capacity", reservation_id, str(token)), validate=validate, scope_error="storage.capacity_scope_mismatch", read_only_validation=True)
        with database.transaction(graph.scope):
            pass
        return ProjectGraph(database, graph.scope, graph.project)

    def _change(self, conn, identity, status, *, token=None):
        scope, project = self.graph.scope, self.graph.project
        row = conn.execute("UPDATE capacity_claims SET status=%s,version=version+1,"
                           "token=CASE WHEN %s='dispatched' THEN token ELSE NULL END,"
                           "lease_until=CASE WHEN %s='dispatched' THEN lease_until ELSE NULL END "
                           "WHERE workspace_id=%s AND reservation_id=%s "
                           "AND (%s::uuid IS NULL OR (token=%s AND lease_until>clock_timestamp())) RETURNING *",
                           (status, status, status, scope.workspace, identity, token, token)).fetchone()
        if row is None:
            raise StorageError("storage.capacity_claim_not_live")
        return record(conn, scope, project, row)

    def expire(self):
        """Fence every expired reserved or dispatched lease; the settlement sweep releases abandoned ones."""
        scope, project = self.graph.scope, self.graph.project
        with self._access() as conn:
            rows = conn.execute("SELECT reservation_id FROM capacity_claims WHERE workspace_id=%s AND project_id=%s "
                                "AND status IN ('reserved','dispatched') AND lease_until<=clock_timestamp()",
                                (scope.workspace, project)).fetchall()
            for row in rows:
                self._change(conn, row["reservation_id"], "reconciliation_required")
            return len(rows)
