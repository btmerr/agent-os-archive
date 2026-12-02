"""Settle native claims from durable launch facts; never inspect or signal PIDs."""

from .database import StorageError
from .graph import GraphStore
from .launch_reservations import record
from .query_pages import complete_rows


def no_run_claims(store, conn, *, reservation_id=None, expected_version=None, mission_id=None):
    """Read abandoned launch claims; any process row excludes a reservation.

    A RECOVERY_REQUIRED Mission still names its earlier Run after a retried
    launch was interrupted before recording its own, so that launch's claim is
    abandoned only while its Run has no graph node either.
    """
    graph = store.graph
    return list(complete_rows(conn, """
        SELECT r.reservation_id,c.version AS claim_version,r.mission_id,r.run_id,r.workflow_version,r.host_id,r.epoch,
          m.state,m.run_id AS mission_run_id,m.version AS mission_version
        FROM capacity_claims c JOIN launch_reservations r
          ON r.workspace_id=c.workspace_id AND r.project_id=c.project_id AND r.reservation_id=c.reservation_id
        JOIN missions m ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id
        WHERE c.workspace_id=%s AND c.project_id=%s AND r.host_id=%s AND c.principal_id=%s
          AND c.epoch=%s AND r.epoch=c.epoch AND c.status='reconciliation_required' AND r.status IN ('reserved','resolved')
          AND (m.run_id IS NULL OR m.run_id<>r.run_id)
          AND (m.state IN ('CANCELLED','FAILED','MERGED','ALREADY_SATISFIED')
            OR (m.state='APPROVED' AND (m.run_id IS NULL OR m.version>r.workflow_version))
            OR (m.state='RECOVERY_REQUIRED' AND m.run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM graph_nodes n
              WHERE n.workspace_id=r.workspace_id AND n.id=r.run_id)))
          AND NOT EXISTS (SELECT 1 FROM process_registry p WHERE p.workspace_id=r.workspace_id
            AND p.project_id=r.project_id AND p.run_node_id=r.run_id)
          AND (%s::text IS NULL OR r.reservation_id=%s) AND (%s::bigint IS NULL OR c.version=%s)
          AND (%s::text IS NULL OR r.mission_id=%s)
        ORDER BY r.reservation_id
        """, (graph.scope.workspace, graph.project, store.host, graph.scope.principal, store.reservations.epoch,
                reservation_id, reservation_id, expected_version, expected_version, mission_id, mission_id)))


def release_mission_no_run(store, mission_id):
    """Release one Mission's abandoned launch claims; return those it found.

    Each release rechecks its claim under the writer lock, so a claim a
    concurrent sweep already released, or one whose launch recorded a Run
    meanwhile, is left for the caller's own binding to judge.
    """
    with store._access() as conn:
        found = no_run_claims(store, conn, mission_id=mission_id)
    for row in found:
        try:
            release_no_run(store, row["reservation_id"], expected_version=row["claim_version"])
        except StorageError as exc:
            if str(exc) != "storage.capacity_no_run_unavailable":
                raise
    return found


def release_no_run(store, reservation_id, *, expected_version):
    """Recheck the exact claim under the writer lock before journaling its release."""
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("storage.capacity_version_required")
    with store._access() as conn:
        found = no_run_claims(store, conn, reservation_id=reservation_id, expected_version=expected_version)
        if not found:
            raise StorageError("storage.capacity_no_run_unavailable")
        row = found[0]
        graph = store.graph
        # The unlaunched identity is settled with its slot, so a later workflow
        # version can reserve again; a resolved one keeps its Run binding.
        aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 WHERE workspace_id=%s "
                               "AND reservation_id=%s AND status='reserved' RETURNING *",
                               (graph.scope.workspace, reservation_id)).fetchone()
        if aborted:
            record(conn, graph.scope, graph.project, aborted, "launch.aborted")
        transaction = GraphStore(conn, graph.scope, graph.project, project_only=True)
        event = transaction.put_node("Event", {"kind": "capacity.no_run_released", "reservation_id": reservation_id,
            "mission": row["mission_id"], "run": row["run_id"], "reason": "no_run_recorded"},
            {"creator": str(graph.scope.principal)})
        transaction.put_edge(row["mission_id"], event.id, "produced")
        if row["state"] == "RECOVERY_REQUIRED":
            settle_retry_claim(transaction, row, event)
        return {**store._change(conn, reservation_id, "released"), "event_id": event.id,
                "reservation_aborted": aborted is not None}


def settle_retry_claim(transaction, row, event):
    """Give the retry_run claim that dispatched this launch its result.

    Its launch ended before recording a Run, so the Mission stays
    RECOVERY_REQUIRED on its earlier Run; without a result, the next retry_run
    of that Run would refuse the claim as an unknown outcome.
    """
    from .dispatch_failure import transition
    claim_id = transition(transaction, row["mission_id"], row["workflow_version"]).get("detail", {}).get(
        "recovery_receipt_id")
    if claim_id is None:
        return None
    claim = transaction.require(claim_id)
    expected = {"effect": "restart_recovery", "action": "retry_run", "mission": row["mission_id"],
        "run": row["mission_run_id"], "host": str(row["host_id"]), "epoch": row["epoch"],
        "workflow_version": row["workflow_version"] - 1}
    if claim.type != "Receipt" or any(claim.payload.get(key) != value for key, value in expected.items()):
        raise StorageError("storage.capacity_no_run_retry_binding_mismatch")
    result = transaction.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": claim.id,
        "mission": row["mission_id"], "run": row["mission_run_id"], "current_run": row["mission_run_id"],
        "state": "RECOVERY_REQUIRED", "workflow_version": row["mission_version"], "epoch": row["epoch"],
        "capacity_no_run_event_id": event.id}, {"creator": "agentos"})
    transaction.put_edge(result.id, claim.id, "receipt_of")
    return result


def reconcile_stopped(store, reservation_id, *, expected_version):
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("storage.capacity_version_required")
    graph = store.graph
    scope, project = graph.scope, graph.project
    with store._access() as conn:
        claim = conn.execute("SELECT c.* FROM capacity_claims c JOIN launch_reservations r ON r.workspace_id=c.workspace_id "
                             "AND r.reservation_id=c.reservation_id WHERE c.workspace_id=%s AND c.project_id=%s "
                             "AND c.reservation_id=%s AND r.host_id=%s AND c.principal_id=%s AND c.epoch=%s "
                             "AND c.status='reconciliation_required' AND c.version=%s",
                             (scope.workspace, project, reservation_id, store.host, scope.principal,
                              store.reservations.epoch, expected_version)).fetchone()
        if claim is None:
            raise StorageError("storage.capacity_reconciliation_changed")
        # A stopped/finished registry observation is stronger than an expired
        # lease, missing PID, lost/orphaned status or old restored process row.
        observed = conn.execute("SELECT r.run_id,m.version AS workflow_version,p.version AS process_version,p.status "
            "FROM launch_reservations r JOIN missions m "
            "ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id "
            "JOIN process_registry p ON p.workspace_id=r.workspace_id AND p.project_id=r.project_id AND p.run_node_id=r.run_id "
            "LEFT JOIN process_registry_fences f ON f.workspace_id=p.workspace_id AND f.project_id=p.project_id "
            "WHERE r.workspace_id=%s AND r.project_id=%s AND r.reservation_id=%s "
            "AND p.host_id=%s AND r.host_id=%s AND r.epoch=%s AND r.status IN ('reserved','resolved') "
            "AND m.run_id=r.run_id AND m.version>r.workflow_version "
            "AND m.state NOT IN ('RUNNING','APPROVED','DRAFT','PLANNING','SPEC_READY') "
            "AND p.status IN ('stopped','finished') AND p.epoch=COALESCE(f.epoch,0)",
            (scope.workspace, project, reservation_id, claim["host_id"], store.host, store.reservations.epoch)).fetchone()
        if observed is None:
            raise StorageError("storage.capacity_stopped_run_unavailable")
        # This also checks the immutable Run's Mission provenance and exact
        # asserted executed_as edge before changing the reservation.
        store.reservations.resolve_recorded(conn, reservation_id, observed["run_id"])
        transaction = GraphStore(conn, scope, project, project_only=True)
        receipt = transaction.put_node("Receipt", {"effect": "capacity_reconciled", "reservation_id": reservation_id,
            "run": observed["run_id"], "claim_version": expected_version,
            "workflow_version": observed["workflow_version"], "process_version": observed["process_version"],
            "observed_status": observed["status"]}, {"creator": str(scope.principal), "mission": claim["mission_id"]})
        transaction.put_edge(receipt.id, observed["run_id"], "receipt_of")
        transaction.put_edge(claim["mission_id"], receipt.id, "produced")
        return {**store._change(conn, reservation_id, "released"), "receipt_id": receipt.id}
