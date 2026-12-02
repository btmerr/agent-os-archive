"""Native startup reconciliation under host and recovery-epoch fencing.

A local run resumes from its verified supervisor; a placed run resumes from
its registry row on the execution host and is re-observed over the SSH lane;
an adopted remote candidate resumes from its recorded remote Run.
"""

from contextlib import contextmanager
from uuid import UUID

from agentos.runner.process import ProcessHandle, RunPaths, load_recorded_identity, identity_still_matches
from agentos.workflow import ObservedEvent, WorkflowError, STALE_CODES
from agentos.errors import ServiceError
from .database import StorageError, FencedDatabase
from .delivery_attempts import epoch
from .graph import GraphStore
from .process_registry import supervisor_identity
from .project_graph import ProjectGraph
from .service_launch import bound_service, close_bound_service


def require_epoch(conn, service):
    graph = service.graph
    if epoch(GraphStore(conn, graph.scope, graph.project, project_only=True))["epoch"] != service.registry.epoch:
        raise StorageError("storage.startup_worker_fenced")


def pending(service, *, pipelines_only=False):
    states = ("VERIFYING", "REVIEWING") if pipelines_only else ("RUNNING",) if (
        getattr(service, "background_pipeline_recovery", False)) else ("RUNNING", "VERIFYING", "REVIEWING")
    from .mission_rows import PostgresMissionRows
    graph = service.graph
    return PostgresMissionRows(graph.database, graph.scope, graph.project).all_current(states=states)


def bound_run(tx, service, row):
    """The mission's exact recorded Run, under the epoch fence."""
    require_epoch(tx.conn, service)
    run = tx.get(row["run_id"]) if row.get("run_id") else None
    if (run is None or run.type != "Run" or run.provenance.get("mission") != row["mission_id"]
            or not tx.has_asserted_edge(row["mission_id"], run.id, "executed_as")):
        raise StorageError("storage.startup_run_binding_unavailable")
    return run


def unheld(tx, service, run):
    graph = service.graph
    if tx.conn.execute("SELECT 1 FROM launch_reservations r JOIN capacity_claims c ON c.workspace_id=r.workspace_id "
            "AND c.project_id=r.project_id AND c.reservation_id=r.reservation_id WHERE r.workspace_id=%s AND r.project_id=%s "
            "AND r.run_id=%s AND c.status<>'released' LIMIT 1", (graph.scope.workspace, graph.project, run.id)).fetchone():
        raise StorageError("storage.startup_launch_ownership_unresolved")


def registered(tx, service, run, host):
    """The Run's registry row on ``host``, in this epoch, with no unresolved launch ownership."""
    graph, registry = service.graph, service.registry
    recorded = tx.conn.execute("SELECT * FROM process_registry WHERE workspace_id=%s AND project_id=%s AND run_node_id=%s",
                              (graph.scope.workspace, graph.project, run.id)).fetchone()
    if recorded is None:
        raise StorageError("storage.startup_process_unavailable")
    if recorded["host_id"] != host:
        raise StorageError("storage.startup_other_host")
    if recorded["epoch"] != registry.epoch or recorded["status"] not in {"running", "finished", "stopped"}:
        raise StorageError("storage.startup_process_reconciliation_required")
    unheld(tx, service, run)
    return recorded


@contextmanager
def _within(service, tx):
    """The caller's open transaction, or one of this call's own."""
    if tx is not None:
        yield tx
        return
    with service.graph.transaction() as own:
        yield own


def local_handle(service, row, tx=None):
    registry = service.registry
    with _within(service, tx) as tx:
        run = bound_run(tx, service, row)
        if (run.payload.get("execution_host", "local") != "local" or run.payload.get("prepared_candidate")
                or run.payload.get("best_of_n_cohort")):
            raise StorageError("storage.startup_placement_reconciliation_required")
        recorded = registered(tx, service, run, registry.host)
        root = (service.state_root / "runs").resolve()
        directory = (root / run.id).resolve()
        if (directory.parent != root or recorded["run_dir"] != str(directory) or run.payload.get("run_dir") != str(directory)
                or type(recorded["supervisor_pid"]) is not int or recorded["supervisor_pid"] <= 1
                or run.payload.get("supervisor_pid") != recorded["supervisor_pid"]):
            raise StorageError("storage.startup_process_binding_mismatch")
        return ProcessHandle(run.id, recorded["supervisor_pid"], RunPaths(directory))


def placed_run(service, row, tx=None):
    """A Run on another host, or an adopted remote candidate, that a restart re-observes; None when local."""
    with _within(service, tx) as tx:
        run = bound_run(tx, service, row)
        prepared = run.payload.get("prepared_candidate")
        if run.payload.get("execution_host", "local") == "local" and not prepared:
            return None
        if prepared:
            remote = tx.get(str((prepared or {}).get("remote_run_id") or ""))
            if remote is None or remote.type != "Run" or remote.payload.get("execution_host", "local") == "local":
                raise StorageError("storage.startup_placement_reconciliation_required")
            unheld(tx, service, run)
            return run
        try:
            host = UUID(str((run.payload.get("placement") or {}).get("host_id")))
        except ValueError:
            raise StorageError("storage.startup_placement_reconciliation_required") from None
        recorded = registered(tx, service, run, host)
        if supervisor_identity(run, remote=True) != (recorded["supervisor_pid"], recorded["run_dir"]):
            raise StorageError("storage.startup_process_binding_mismatch")
        return run


def verified_handle(service, row, tx=None):
    handle = local_handle(service, row, tx)
    identity = load_recorded_identity(handle.paths.run_dir, run_node_id=handle.run_node_id, pid=handle.supervisor_pid)
    if (not isinstance(identity, dict)
            or any(type(identity.get(key)) is not int or identity[key] != handle.supervisor_pid for key in ("pid", "pgid", "sid"))
            or not isinstance(identity.get("started_at"), str) or not identity["started_at"]):
        raise StorageError("storage.startup_process_identity_unavailable")
    if handle.outcome() is None and not identity_still_matches(handle.supervisor_pid, identity):
        raise StorageError("storage.startup_process_identity_changed")
    return handle


def pipeline_owner(service, row, tx=None):
    """Validate the run behind an interrupted pipeline before any resume.

    A run placed on another host (every run on the Fly core) is validated by
    its registry row on that host, as a RUNNING resume already is; only a
    local run has a supervisor here to check. Requiring the local handle
    sent every Fly-hosted verification or review interruption to an owner
    card that could not be resumed (hot-restart plan, step 3).
    """
    if placed_run(service, row, tx) is None:
        verified_handle(service, row, tx)


def epoch_graph(service, *, validate=None):
    # Revalidate the original service epoch on every transaction during poll,
    # including when poll completes a Run or enters verification/review.
    graph = service.graph
    def check(conn):
        require_epoch(conn, service)
        if validate is not None:
            validate(GraphStore(conn, graph.scope, graph.project, project_only=True))
    database = FencedDatabase(graph.database, graph.scope, graph.project,
        identity=("startup", str(service.registry.host), service.registry.epoch),
        validate=check, scope_error="storage.startup_scope_mismatch")
    return ProjectGraph(database, graph.scope, graph.project)


def resume(service, persistence, row):
    pipeline_owner(service, row)
    guarded = epoch_graph(service)
    with guarded.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=row["mission_id"], to_state="RUNNING", trigger="reconcile",
            expected_version=row["workflow_version"], run_id=row["run_id"], detail={"source": "startup_reconcile"}))
    bound = bound_service(service, persistence, guarded, executor=service.executor)
    bound.startup_canaries_ready = service.startup_canaries_ready
    try:
        from ..remote_poll import defer_adopted_poll
        with defer_adopted_poll():
            view = bound.poll(mission_id=row["mission_id"])
        return {"run": row["run_id"], "mission": row["mission_id"], "state": view["state"]}
    finally:
        close_bound_service(bound)


def _live_here(service, row):
    """This worker started the pipeline after it began: nothing was interrupted.

    Its advance is running in this process, or its retry hand-off waits for
    the Driver. The startup scan takes minutes on the core; on 2026-11-11 a
    retry made 90 seconds after a restart got an "interrupted" card and a
    blocked row while its checks were running.
    """
    from .failed_pipeline import pending_handoff
    from .pipeline_restart import advance_live
    return advance_live(row["run_id"]) or pending_handoff(service, row["mission_id"]) is not None


def run(service, persistence, *, pipelines_only=False):
    if not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
    pending(service, pipelines_only=pipelines_only)  # Refuse unbounded work before effects.
    findings = []
    if pipelines_only or not getattr(service, "background_pipeline_recovery", False):
        from agentos.runner.fly_verify import reconcile_verifications
        findings = reconcile_verifications(service)
    if not pipelines_only:
        service.drive_workflow_effects()
        findings.extend(service._reconcile_launch_reservations())
    for row in pending(service, pipelines_only=pipelines_only):
        if row["state"] != "RUNNING" and _live_here(service, row):
            continue
        try:
            if row["state"] == "RUNNING":
                findings.append(resume(service, persistence, row))
            else:
                from .pipeline_restart import resume_attempts
                findings.append(resume_attempts(service, persistence, row))
        except StorageError as exc:
            if row["state"] in {"VERIFYING", "REVIEWING"} and str(exc) != "storage.startup_worker_fenced":
                from .pipeline_choice_service import fallback
                try:
                    findings.append(fallback(service, row, str(exc)))
                    continue
                except StorageError:
                    pass  # Stale or fenced offers cannot create a new card.
            findings.append({"mission": row["mission_id"], "run": row["run_id"], "state": row["state"],
                "action": "reconciliation_required", "reason": str(exc)})
        except WorkflowError as exc:
            if exc.code not in STALE_CODES:
                raise
    return findings
