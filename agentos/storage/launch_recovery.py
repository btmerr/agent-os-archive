"""Adopt an already launched supervisor across a restart; never spawn, signal or replay.

A local supervisor is adopted from its exact attachment. A placed supervisor
is adopted from the Run's embedded host facts once the SSH lane still
observes it (running or with an outcome); a lost one stays for the operator,
unless its Mission is still APPROVED and never named the Run. That launch
never did the Build's work, so its claim is released and the Mission
dispatches again (trial Build 01M6JF0M58, 2026-11-04).
A Mission still APPROVED whose version only moved after the dispatch (a queue
note such as "concurrent dispatch won") and that has no Run and no newer
reservation is adopted too: on 2026-11-03 a dispatch cut by a serialization
failure after its Fly supervisor started (Build 01M6HQKY4W) otherwise matched no
recovery path and its live run could never bind.
A terminal Mission's recorded Run settles through CapacityStore.reconcile_stopped.
An abandoned launch with no recorded process settles through capacity_recovery,
once its dispatch lease has expired: a dispatch the restart interrupted between
the claim and the Run record holds its engine slot only until the next sweep.
"""

from .query_pages import complete_rows
import json
from pathlib import Path
from uuid import UUID

from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.remote import RemoteError, RemoteHost
from agentos.workflow import ObservedEvent
from .database import StorageError
from .capacity_recovery import no_run_claims, release_no_run
from .graph import GraphStore
from .launch_reservations import record
from .process_registry import supervisor_identity


def candidates(store, conn, identity=None, *, remote=False):
    graph = store.graph
    rows = list(complete_rows(conn, """
        SELECT r.*,c.version AS claim_version,c.host_id AS claim_host,m.state,m.version AS current_version,
          m.run_id AS current_run,n.payload AS mission_payload
        FROM launch_reservations r JOIN capacity_claims c
          ON c.workspace_id=r.workspace_id AND c.project_id=r.project_id AND c.reservation_id=r.reservation_id
        JOIN missions m ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id
        JOIN graph_nodes n ON n.workspace_id=m.workspace_id AND n.project_id=m.project_id AND n.id=m.id
        WHERE r.workspace_id=%s AND r.project_id=%s AND r.host_id=%s AND r.epoch=%s
          AND r.status IN ('reserved','resolved') AND (c.host_id<>r.host_id)=%s AND c.epoch=r.epoch AND c.principal_id=%s
          AND (c.status='reconciliation_required' OR (c.status='dispatched' AND c.lease_until<=clock_timestamp()))
          AND ((m.state='APPROVED' AND (m.version=r.workflow_version
              OR (m.version>r.workflow_version AND m.run_id IS NULL AND NOT EXISTS (
                SELECT 1 FROM launch_reservations o WHERE o.workspace_id=r.workspace_id
                  AND o.project_id=r.project_id AND o.mission_id=r.mission_id AND o.created_at>r.created_at))))
            OR (m.state='RUNNING' AND m.run_id=r.run_id AND m.version>r.workflow_version))
          AND (%s::text IS NULL OR r.reservation_id=%s)
          AND EXISTS (SELECT 1 FROM journal j WHERE j.workspace_id=r.workspace_id AND j.project_id=r.project_id
            AND j.stream='capacity:'||r.reservation_id AND j.kind='capacity.changed'
            AND convert_from(j.body,'UTF8')::jsonb#>>'{payload,status}'='dispatched')
        ORDER BY r.reservation_id
        """, (graph.scope.workspace, graph.project, store.host, store.reservations.epoch, remote,
                graph.scope.principal, identity, identity)))
    return rows


def validate_attachment(service, reservation, attachment):
    mission_id, run_id = reservation["mission_id"], reservation["run_id"]
    payload = json.loads(bytes(reservation["mission_payload"]))
    run_payload, handle = dict(attachment.run_payload), attachment.handle
    expected_dir = (service.state_root / "runs" / run_id).resolve()
    if (attachment.mission_id != mission_id or attachment.reservation_id != reservation["reservation_id"]
            or attachment.run_node_id != run_id or handle.run_node_id != run_id
            or handle.paths.run_dir.resolve() != expected_dir or run_payload.get("run_dir") != expected_dir.as_posix()
            or type(handle.supervisor_pid) is not int or handle.supervisor_pid <= 1
            or run_payload.get("supervisor_pid") != handle.supervisor_pid
            or run_payload.get("engine") != str(payload.get("engine") or "codex")
            or run_payload.get("execution_host", "local") != "local" or run_payload.get("prepared_candidate")
            or not isinstance(run_payload.get("allocation"), dict)):
        raise StorageError("storage.launch_attachment_mismatch")
    return run_payload


def bind(service, persistence, observed, *, handle, host, run_payload):
    """Bind the observed supervisor on ``host`` to the reserved Run and release the claim."""
    store, registry = persistence.capacity_store, persistence.registry
    with store._access() as conn:
        found = candidates(store, conn, observed["reservation_id"], remote=host != store.host)
        if not found or any(found[0][field] != observed[field] for field in (
                "version", "claim_version", "current_version", "state", "run_id", "current_run")):
            raise StorageError("storage.launch_recovery_changed")
        row = found[0]
        graph = store.graph
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        run = tx.get(row["run_id"])
        if run is None:
            run = tx.put_node("Run", run_payload, {"creator": "agentos", "mission": row["mission_id"]}, node_id=row["run_id"])
        if run.type != "Run" or run.provenance.get("mission") != row["mission_id"] or dict(run.payload) != run_payload:
            raise StorageError("storage.launch_recorded_run_mismatch")
        if not tx.has_asserted_edge(row["mission_id"], run.id, "executed_as"):
            tx.put_edge(row["mission_id"], run.id, "executed_as")
        registry.record_locked(conn, handle, host=host)
        if row["state"] == "APPROVED":
            tx.apply_workflow(ObservedEvent(mission_id=row["mission_id"], to_state="RUNNING", trigger="launch",
                expected_version=row["current_version"], run_id=run.id, detail={"source": "startup_reconcile"}))
        store.reservations.resolve_recorded(conn, row["reservation_id"], run.id)
        receipt = tx.put_node("Receipt", {"effect": "launch_supervisor_adopted", "run": run.id,
            "reservation_id": row["reservation_id"], "claim_version": row["claim_version"],
            "workflow_version": row["current_version"], "host_id": str(host), "epoch": registry.epoch},
            {"creator": str(graph.scope.principal), "mission": row["mission_id"]})
        tx.put_edge(receipt.id, run.id, "receipt_of")
        store._change(conn, row["reservation_id"], "released")
        return {"run": run.id, "mission": row["mission_id"], "state": "RUNNING",
                "action": "launch_supervisor_adopted", "receipt_id": receipt.id}


def adopt(service, persistence, observed, attachment):
    """Adopt a local supervisor from its exact attachment."""
    return bind(service, persistence, observed, handle=attachment.handle, host=persistence.capacity_store.host,
                 run_payload=validate_attachment(service, observed, attachment))


def adopt_remote(service, persistence, observed):
    """Adopt a placed run whose supervisor the SSH lane still observes on the claim's host."""
    run = persistence.capacity_store.graph.get(observed["run_id"])
    if run is None or run.type != "Run" or run.payload.get("execution_host", "local") == "local":
        raise StorageError("storage.launch_remote_run_unavailable")
    placement = run.payload.get("placement") or {}
    if placement.get("host_id") != str(observed["claim_host"]):
        raise StorageError("storage.launch_recorded_run_mismatch")
    host = RemoteHost.from_dict(run.payload["remote_host"])
    status = service.remote_transport.poll(host, dict(run.payload["remote_location"])).get("status")
    if status in ABANDONED_REMOTE and observed["state"] == "APPROVED" and observed["current_run"] is None:
        return release_abandoned(persistence, observed, status)
    if status in (None, "lost"):
        raise StorageError("storage.launch_remote_supervisor_lost")
    pid, directory = supervisor_identity(run, remote=True)
    return bind(service, persistence, observed, handle=ProcessHandle(run.id, pid, RunPaths(Path(str(directory)))),
                 host=UUID(placement["host_id"]), run_payload=dict(run.payload))


#: Placed-run outcomes that never did a never-bound launch's work, with the
#: process status each records: the run was cancelled by its own dispatcher,
#: or it is gone (no supervisor, or its Machine is stopped and runs nothing).
ABANDONED_REMOTE = {"lost": "lost", "cancelled": "stopped"}


def release_abandoned(persistence, observed, status):
    """Release a never-bound placed launch whose run ended without doing the Build's work.

    On 2026-11-04 a queue note made the winning dispatch's RUNNING transition
    stale after its Fly run was recorded. The dispatch cancelled its own run, so
    the Mission stayed APPROVED with no Run while its claim, reservation and
    process row stayed held: adoption refused the lost run, and the no-run and
    stopped-run settlements both exclude it. Nothing depends on a Run the
    Mission never named, so all three settle here and the next dispatch starts
    a fresh run.
    """
    store, registry = persistence.capacity_store, persistence.registry
    with store._access() as conn:
        found = candidates(store, conn, observed["reservation_id"], remote=True)
        if not found or any(found[0][field] != observed[field] for field in (
                "version", "claim_version", "current_version", "state", "run_id", "current_run")):
            raise StorageError("storage.launch_recovery_changed")
        graph = store.graph
        registry.mark_locked(conn, observed["run_id"], ABANDONED_REMOTE[status])
        aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 WHERE workspace_id=%s "
                               "AND reservation_id=%s AND status='reserved' RETURNING *",
                               (graph.scope.workspace, observed["reservation_id"])).fetchone()
        if aborted:
            record(conn, graph.scope, graph.project, aborted, "launch.aborted")
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        event = tx.put_node("Event", {"kind": "capacity.abandoned_launch_released",
            "reservation_id": observed["reservation_id"], "mission": observed["mission_id"],
            "run": observed["run_id"], "observed_status": status}, {"creator": str(graph.scope.principal)})
        tx.put_edge(observed["mission_id"], event.id, "produced")
        store._change(conn, observed["reservation_id"], "released")
    return {"run": observed["run_id"], "mission": observed["mission_id"], "reservation_id": observed["reservation_id"],
            "action": "capacity_abandoned_launch_released", "reason": status, "event_id": event.id}


def recover(service, persistence, row, *, remote):
    try:
        if remote:
            return adopt_remote(service, persistence, row)
        matches = service.executor.matching_supervisors(run_dir=service.state_root / "runs" / row["run_id"],
            mission_id=row["mission_id"], reservation_id=row["reservation_id"], run_node_id=row["run_id"])
        if len(matches) != 1:
            raise StorageError("exact live supervisor unavailable")
        return adopt(service, persistence, row, matches[0])
    except (StorageError, RemoteError) as exc:
        return {"run": row["run_id"], "mission": row["mission_id"],
                "action": "reconciliation_required", "reason": str(exc)}


def reconcile(service, persistence):
    from agentos.errors import ServiceError
    from psycopg.errors import QueryCanceled
    from .database import writer_snapshot
    from .launch_reservations import epoch
    if not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    # Refuse stale/reader services before touching any host filesystem or PID.
    with persistence.registry._access(write=True):
        pass
    store = persistence.capacity_store
    graph = store.graph
    try:
        with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
            if epoch(conn, graph.scope, graph.project) != store.reservations.epoch:
                raise StorageError("storage.capacity_worker_fenced")
            pending = candidates(store, conn)
            placed = candidates(store, conn, remote=True)
    except QueryCanceled as exc:
        # Only this read has no effects. Startup may repeat it after a timeout;
        # adoption still rechecks the exact reservation under the write lock.
        exc.agentos_launch_reconciliation_read_timeout = True
        raise
    findings = [recover(service, persistence, row, remote=False) for row in pending]
    findings.extend(recover(service, persistence, row, remote=True) for row in placed)
    findings.extend(settle_stopped(persistence))
    return findings


def stranded(store, conn):
    """Read claims whose terminal Mission's exact Run is recorded stopped; never write."""
    graph = store.graph
    return [{key: row[key] for key in ("reservation_id", "claim_version", "mission_id", "run_id")}
            for row in complete_rows(conn, """
        SELECT r.reservation_id,c.version AS claim_version,r.mission_id,r.run_id
        FROM capacity_claims c JOIN launch_reservations r
          ON r.workspace_id=c.workspace_id AND r.project_id=c.project_id AND r.reservation_id=c.reservation_id
        JOIN missions m ON m.workspace_id=r.workspace_id AND m.project_id=r.project_id AND m.id=r.mission_id
        JOIN process_registry p ON p.workspace_id=r.workspace_id AND p.project_id=r.project_id AND p.run_node_id=r.run_id
        LEFT JOIN process_registry_fences f ON f.workspace_id=p.workspace_id AND f.project_id=p.project_id
        WHERE c.workspace_id=%s AND c.project_id=%s AND r.host_id=%s AND c.principal_id=%s
          AND c.epoch=%s AND r.epoch=c.epoch AND c.status='reconciliation_required' AND r.status IN ('reserved','resolved')
          AND m.state NOT IN ('RUNNING','APPROVED','DRAFT','PLANNING','SPEC_READY')
          AND m.run_id=r.run_id AND m.version>r.workflow_version
          AND p.host_id=c.host_id AND p.status IN ('stopped','finished') AND p.epoch=COALESCE(f.epoch,0)
        ORDER BY r.reservation_id
        """, (graph.scope.workspace, graph.project, store.host, graph.scope.principal, store.reservations.epoch))]


# Admission blockers that name held capacity a settlement sweep can free; an engine
# that is disabled or unavailable is a health blocker and never settles.
CAPACITY_BLOCKER_MARKERS = (" at capacity (", "repo concurrency cap", "writable-path lease held",
                            "native launch claim already held")
RELEASING_ACTIONS = frozenset({"capacity_reconciled", "capacity_no_run_released"})


def capacity_blocker(blocker) -> bool:
    """Whether an admission blocker is held capacity rather than engine health or placement."""
    text = str(blocker or "")
    return text.startswith("queued: ") and any(marker in text for marker in CAPACITY_BLOCKER_MARKERS)


def settle_for_dispatch(persistence) -> bool:
    """One settlement sweep for a dispatch refused on capacity; True when a claim was released.

    A fenced worker or a failed sweep frees nothing and leaves the refusal in place:
    the dispatch never retries on a guess (idea 01M5Z7PK0Z, the Kimi slot a cancelled,
    finished run held from 2026-09-30 until an operator called reconcile_stopped).
    """
    try:
        findings = settle_stopped(persistence)
    except StorageError:
        return False
    return any(item.get("action") in RELEASING_ACTIONS for item in findings)


def settle_stopped(persistence):
    """Settle recorded stopped Runs, then abandoned launches with no recorded process.

    An expired reserved or dispatched lease first becomes reconciliation_required:
    its dispatcher can no longer renew, write or record a Run, so a claim with no
    process row and an APPROVED Mission is an abandoned launch, not a live one.
    """
    from .database import writer_snapshot
    from .launch_reservations import epoch
    store = persistence.capacity_store
    graph = store.graph
    store.expire()
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        if epoch(conn, graph.scope, graph.project) != store.reservations.epoch:
            raise StorageError("storage.capacity_worker_fenced")
        found = stranded(store, conn)
        no_runs = no_run_claims(store, conn)
    findings = []
    for row in found:
        finding = {"run": row["run_id"], "mission": row["mission_id"], "reservation_id": row["reservation_id"]}
        try:
            # The exact read version: a concurrent settlement loses the race and is only reported.
            result = store.reconcile_stopped(row["reservation_id"], expected_version=row["claim_version"])
            findings.append({**finding, "action": "capacity_reconciled", "receipt_id": result["receipt_id"]})
        except StorageError as exc:
            findings.append({**finding, "action": "reconciliation_required", "reason": str(exc)})
    for row in no_runs:
        finding = {"run": row["run_id"], "mission": row["mission_id"], "reservation_id": row["reservation_id"]}
        try:
            result = release_no_run(store, row["reservation_id"], expected_version=row["claim_version"])
            findings.append({**finding, "action": "capacity_no_run_released", "reason": "no_run_recorded",
                             "event_id": result["event_id"]})
        except StorageError as exc:
            findings.append({**finding, "action": "reconciliation_required", "reason": str(exc)})
    return findings
