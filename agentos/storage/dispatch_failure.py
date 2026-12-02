"""Record a trusted dispatcher's pre-executor failure without erasing identity.

A launch whose Run node was written but whose process row never was (the
registry write failed after the executor started) leaves the Mission
RECOVERY_REQUIRED with no Run named and its claim held. Once no supervisor is
live for that Run, settle_orphan releases it so retry_run can dispatch again.
"""

import json
from pathlib import Path

from agentos.workflow import ObservedEvent
from .database import StorageError
from .graph import GraphStore
from .launch_reservations import record

ORPHAN_SETTLED = "launch_orphan_settled"


def bound_runs(tx, mission_id):
    """Up to two Run ids bound to the Mission by provenance or an asserted executed_as edge."""
    return [row["id"] for row in tx.conn.execute("SELECT id FROM graph_nodes n WHERE workspace_id=%s AND project_id=%s "
        "AND type='Run' AND (convert_from(provenance,'UTF8')::jsonb->>'mission'=%s OR EXISTS "
        "(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id "
        "AND e.dst=n.id AND e.src=%s AND e.type='executed_as' AND e.kind='asserted')) ORDER BY id LIMIT 2",
        (tx.scope.workspace, tx.project, mission_id, mission_id)).fetchall()]


def require_no_run(tx, mission_id):
    if bound_runs(tx, mission_id):
        raise StorageError("storage.dispatch_retry_run_present")


def not_started(store, guarded, reservation, *, code, cause=None, detail=None):
    """Only the service callback before executor entry may call this settlement.

    A transport refusal that proves nothing started (a Fly host_busy lease
    refusal) is the one settlement after entry; ``cause`` and ``detail`` carry
    its streak evidence."""
    identity = reservation["reservation_id"]
    with store._access() as conn:
        # Validate this callback's exact token without reusing its transaction:
        # settling the claim intentionally revokes that graph's exit guard.
        guarded.database.validate(conn)
        current = store._reservation(conn, identity)
        token = conn.execute("SELECT token FROM capacity_claims WHERE workspace_id=%s AND reservation_id=%s",
            (guarded.scope.workspace, identity)).fetchone()["token"]
        if current["run_id"] != reservation["run_id"] or current["version"] != reservation["version"]:
            raise StorageError("storage.capacity_reservation_changed")
        row = conn.execute("SELECT run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
            (guarded.scope.workspace, guarded.project, current["mission_id"])).fetchone()
        tx = GraphStore(conn, guarded.scope, guarded.project, project_only=True)
        require_no_run(tx, current["mission_id"])
        if row["run_id"] is not None or tx.get(current["run_id"]) is not None or conn.execute(
                "SELECT 1 FROM process_registry WHERE workspace_id=%s AND project_id=%s AND run_node_id=%s",
                (tx.scope.workspace, tx.project, current["run_id"])).fetchone():
            raise StorageError("storage.dispatch_retry_run_present")
        receipt = tx.put_node("Receipt", {"effect": "launch_not_started", "mission": current["mission_id"],
            "reservation_id": identity, "run": current["run_id"], "host": str(store.host),
            "epoch": store.reservations.epoch, "workflow_version": current["workflow_version"],
            "executor_entered": False, "code": code}, {"creator": str(tx.scope.principal)})
        tx.put_edge(receipt.id, current["mission_id"], "receipt_of")
        updated = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 "
            "WHERE workspace_id=%s AND reservation_id=%s RETURNING *", (tx.scope.workspace, identity)).fetchone()
        record(conn, tx.scope, tx.project, updated, "launch.aborted")
        result = tx.apply_workflow(ObservedEvent(mission_id=current["mission_id"], to_state="RECOVERY_REQUIRED",
            trigger="launch_failed", expected_version=current["workflow_version"], blocked=f"launch failed: {cause or code}"[:400],
            detail={**(detail or {}), "launch_not_started_receipt_id": receipt.id}))
        settle_retry(tx, current, receipt)
        store._change(conn, identity, "released", token=token)
        return result


def transition(tx, mission_id, version):
    recorded = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
        "AND version=%s AND kind='mission.transitioned'", (tx.scope.workspace, tx.project,
        "mission:" + mission_id, version)).fetchone()
    return json.loads(bytes(recorded["body"]))["payload"] if recorded else {}


def settle_retry(tx, reservation, evidence, *, field="launch_not_started_receipt_id"):
    """A confirmed pre-executor failure is a known retry result, not a timeout.
    So is a settled orphan launch: its supervisor ended before doing any work."""
    event = transition(tx, reservation["mission_id"], reservation["workflow_version"])
    claim_id = event.get("detail", {}).get("recovery_receipt_id")
    if claim_id is None:
        return
    claim = tx.require(claim_id)
    expected = {"effect": "restart_recovery", "action": "retry_run", "mission": reservation["mission_id"],
        "run": None, "host": str(reservation["host_id"]), "epoch": reservation["epoch"],
        "workflow_version": reservation["workflow_version"] - 1}
    if claim.type != "Receipt" or any(claim.payload.get(k) != v for k, v in expected.items()):
        raise StorageError("storage.dispatch_retry_result_binding_mismatch")
    result = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": claim.id,
        "mission": reservation["mission_id"], "run": None, "current_run": None, "state": "RECOVERY_REQUIRED",
        "workflow_version": reservation["workflow_version"] + 1, "epoch": reservation["epoch"],
        field: evidence.id}, {"creator": "agentos"})
    tx.put_edge(result.id, claim.id, "receipt_of")


def require_retry(tx, service, row):
    """A no-Run retry needs the launch_not_started receipt, or the settlement
    receipt of the one orphan Run the latest reservation named."""
    runs = bound_runs(tx, row["mission_id"])
    orphan_receipt = settled_orphan(tx, row["mission_id"], runs[0]) if len(runs) == 1 else None
    if orphan_receipt is None:
        require_no_run(tx, row["mission_id"])
    held = tx.conn.execute("SELECT 1 FROM admission_holds WHERE workspace_id=%s AND project_id=%s AND mission_id=%s LIMIT 1",
        (tx.scope.workspace, tx.project, row["mission_id"])).fetchone()
    event = transition(tx, row["mission_id"], row["workflow_version"])
    receipt_id = event.get("detail", {}).get("launch_not_started_receipt_id")
    receipt = orphan_receipt or (tx.get(receipt_id) if receipt_id else None)
    if (held or row["run_id"] is not None or event.get("trigger") != "launch_failed"
            or event.get("state") != row["state"] or event.get("run_id") is not None
            or receipt is None or receipt.type != "Receipt"):
        raise StorageError("storage.dispatch_retry_absent_execution_evidence_required")
    reservations = tx.conn.execute("SELECT r.*,c.status AS claim_status FROM launch_reservations r "
        "LEFT JOIN capacity_claims c ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
        "WHERE r.workspace_id=%s AND r.project_id=%s AND r.mission_id=%s ORDER BY r.workflow_version LIMIT 1001",
        (tx.scope.workspace, tx.project, row["mission_id"])).fetchall()
    # An aborted reservation with no claim (reserve settles a superseded one) never held capacity.
    if not reservations or len(reservations) > 1000 or any(r["status"] != "aborted" or r["claim_status"] not in {"released", None}
            or r["epoch"] != service.registry.epoch or r["host_id"] != service.registry.host for r in reservations):
        raise StorageError("storage.dispatch_retry_launch_ownership_unresolved")
    latest = reservations[-1]
    expected = {"effect": ORPHAN_SETTLED if orphan_receipt else "launch_not_started", "mission": row["mission_id"],
        "reservation_id": latest["reservation_id"], "run": latest["run_id"], "host": str(service.registry.host),
        "epoch": service.registry.epoch, "workflow_version": row["workflow_version"] - 1,
        "executor_entered": orphan_receipt is not None}
    if (latest["workflow_version"] != expected["workflow_version"]
            or any(receipt.payload.get(k) != v for k, v in expected.items())
            or not tx.has_asserted_edge(receipt.id, row["mission_id"], "receipt_of")):
        raise StorageError("storage.dispatch_retry_absent_execution_evidence_required")


def settled_orphan(tx, mission_id, run_id):
    """The one launch_orphan_settled Receipt of this Mission naming this Run, or None."""
    found = tx.conn.execute("SELECT n.id FROM graph_nodes n JOIN graph_edges e ON e.workspace_id=n.workspace_id "
        "AND e.project_id=n.project_id AND e.src=n.id WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Receipt' "
        "AND e.dst=%s AND e.type='receipt_of' AND e.kind='asserted' "
        "AND convert_from(n.payload,'UTF8')::jsonb->>'effect'=%s AND convert_from(n.payload,'UTF8')::jsonb->>'run'=%s "
        "ORDER BY n.id LIMIT 2", (tx.scope.workspace, tx.project, mission_id, ORPHAN_SETTLED, run_id)).fetchall()
    return tx.require(found[0]["id"]) if len(found) == 1 else None


def orphan(store, conn, mission_id):
    """The unsettled launch whose Run was written but whose process row never was.

    None when the Mission is not such a launch failure (no Run, a confirmed
    pre-executor failure, or an orphan already settled); binding then decides
    as before. Refuses a Run the latest reservation did not name, a
    reservation or claim not left held by this host's interrupted dispatch,
    and a Run with any process row.
    """
    scope, project = store.graph.scope, store.graph.project
    tx = GraphStore(conn, scope, project, project_only=True)
    runs = bound_runs(tx, mission_id)
    row = conn.execute("SELECT state,version,run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
        (scope.workspace, project, mission_id)).fetchone()
    event = transition(tx, mission_id, row["version"]) if row else {}
    if (not runs or row["state"] != "RECOVERY_REQUIRED" or row["run_id"] is not None
            or event.get("trigger") != "launch_failed" or event.get("state") != row["state"]
            or event.get("run_id") is not None or "launch_not_started_receipt_id" in event.get("detail", {})
            or settled_orphan(tx, mission_id, runs[0]) is not None):
        return None
    latest = conn.execute("SELECT r.*,c.status AS claim_status,c.version AS claim_version FROM launch_reservations r "
        "LEFT JOIN capacity_claims c ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
        "AND c.principal_id=%s AND c.epoch=r.epoch WHERE r.workspace_id=%s AND r.project_id=%s AND r.mission_id=%s "
        "ORDER BY r.workflow_version DESC LIMIT 1", (scope.principal, scope.workspace, project, mission_id)).fetchone()
    if latest is None or runs != [latest["run_id"]]:
        raise StorageError("storage.dispatch_retry_run_present")
    if (latest["status"] != "reserved" or latest["host_id"] != store.host
            or latest["epoch"] != store.reservations.epoch or latest["claim_status"] != "reconciliation_required"
            or latest["workflow_version"] != row["version"] - 1):
        raise StorageError("storage.dispatch_retry_launch_ownership_unresolved")
    if conn.execute("SELECT 1 FROM process_registry WHERE workspace_id=%s AND run_node_id=%s",
            (scope.workspace, latest["run_id"])).fetchone():
        raise StorageError("storage.dispatch_retry_orphan_process_recorded")
    return {"reservation": latest, "run": tx.require(latest["run_id"]), "workflow_version": row["version"]}


def supervisor_ended(service, found):
    """How the orphan Run's supervisor is known to be gone; refuses while one may be live.

    A local Run has no live supervisor whose attachment matches it. A placed
    Run's host reports it lost or cancelled, as launch recovery requires
    before releasing a never-bound placed launch.
    """
    from agentos.runner.remote import RemoteError, RemoteHost
    from .launch_recovery import ABANDONED_REMOTE
    run, reservation = found["run"], found["reservation"]
    if run.payload.get("execution_host", "local") == "local":
        if not service.executor.matching_supervisors(run_dir=Path(service.state_root) / "runs" / run.id,
                mission_id=reservation["mission_id"], reservation_id=reservation["reservation_id"],
                run_node_id=run.id):
            return "no_matching_supervisor"
    else:
        try:
            observed = service.remote_transport.poll(RemoteHost.from_dict(run.payload["remote_host"]),
                                                     dict(run.payload["remote_location"]))
        except (RemoteError, KeyError, TypeError, ValueError):
            observed = None
        status = observed.get("status") if isinstance(observed, dict) else None
        if status in ABANDONED_REMOTE:
            return status
    raise StorageError("storage.dispatch_retry_orphan_supervisor_live")


def settle_orphan(service, mission_id):
    """Settle an orphan launch in one writer transaction once no supervisor is live.

    The Receipt names the Run and reservation; the reservation is aborted and
    its claim released, and a retry claim that dispatched it gets its result.
    The Mission stays RECOVERY_REQUIRED for retry_run's binding. Returns the
    Receipt, or None when there is no unsettled orphan launch.
    """
    store = service._native_reconcile.__self__.capacity_store
    graph = store.graph
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        found = orphan(store, conn, mission_id)
    if found is None:
        return None
    observed = supervisor_ended(service, found)
    with store._access() as conn:
        current = orphan(store, conn, mission_id)
        if current is None or current["workflow_version"] != found["workflow_version"] or any(
                current["reservation"][key] != found["reservation"][key] for key in ("version", "claim_version")):
            raise StorageError("storage.dispatch_retry_orphan_changed")
        reservation = current["reservation"]
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        receipt = tx.put_node("Receipt", {"effect": ORPHAN_SETTLED, "mission": mission_id,
            "reservation_id": reservation["reservation_id"], "run": reservation["run_id"], "host": str(store.host),
            "epoch": store.reservations.epoch, "workflow_version": reservation["workflow_version"],
            "executor_entered": True, "supervisor": observed}, {"creator": str(graph.scope.principal)})
        tx.put_edge(receipt.id, mission_id, "receipt_of")
        aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 WHERE workspace_id=%s "
            "AND reservation_id=%s AND status='reserved' RETURNING *",
            (graph.scope.workspace, reservation["reservation_id"])).fetchone()
        record(conn, graph.scope, graph.project, aborted, "launch.aborted")
        settle_retry(tx, reservation, receipt, field="launch_orphan_settled_receipt_id")
        store._change(conn, reservation["reservation_id"], "released")
        return receipt
