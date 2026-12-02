"""Reapprove a completed Run without deleting its retained worktree.

The Run may be local, placed on another host (SSH or Fly), or an adopted
remote candidate; each binds its ended supervisor its own way.
"""

from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import re
import sys

from agentos.errors import ServiceError
from agentos.ids import utc_now
from agentos.mission import check_approval
from agentos.runner.worktrees import WorktreeAllocation
from agentos.workflow import WorkflowCommand
from .capacity_recovery import release_mission_no_run
from .capacity_rules import requirements
from .database import StorageError
from .delivery_settlement import related
from .pipeline_restart import require_settled
from .service_launch import bound_service, close_bound_service
from .startup_reconcile import bound_run, epoch_graph, require_epoch, unheld, verified_handle


def binding(tx, service, expected):
    require_epoch(tx.conn, service)
    row = tx.conn.execute("SELECT * FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
        (tx.scope.workspace, tx.project, expected["mission_id"])).fetchone()
    if (row is None or row["state"] not in {"FAILED", "RECOVERY_REQUIRED"}
            or row["state"] != expected["state"] or row["version"] != expected["workflow_version"]
            or row["run_id"] != expected["run_id"] or row["blocked_reason"] != expected["blocked_reason"]):
        raise StorageError("storage.run_retry_workflow_changed")
    origin = tx.conn.execute("SELECT convert_from(body,'UTF8')::jsonb #>> '{payload,navigation,decision_id}' AS decision_id "
        "FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
        "AND kind IN ('mission.created','mission.baseline') ORDER BY version LIMIT 1",
        (tx.scope.workspace, tx.project, 'mission:' + expected["mission_id"])).fetchone()
    if origin is None or origin["decision_id"] != expected["decision_id"]:
        raise StorageError("storage.run_retry_approval_binding_required")
    mission = tx.require(expected["mission_id"])
    requirements(tx.conn, tx.scope, tx.project, service.registry.host, mission.payload)
    run = tx.get(row["run_id"]) if row["run_id"] else None
    if row["run_id"] is None:
        from .dispatch_failure import require_retry
        require_retry(tx, service, expected)
    elif (run is None or run.type != "Run" or run.provenance.get("mission") != mission.id
            or not tx.has_asserted_edge(mission.id, run.id, "executed_as")):
        raise StorageError("storage.run_retry_run_binding_required")
    held = tx.conn.execute("SELECT 1 FROM launch_reservations r JOIN capacity_claims c "
        "ON c.workspace_id=r.workspace_id AND c.project_id=r.project_id AND c.reservation_id=r.reservation_id "
        "WHERE r.workspace_id=%s AND r.project_id=%s AND r.mission_id=%s AND c.status<>'released' LIMIT 1",
        (tx.scope.workspace, tx.project, mission.id)).fetchone()
    if held:
        raise StorageError("storage.run_retry_launch_ownership_unresolved")
    decision = tx.get(origin["decision_id"]) if origin["decision_id"] else None
    answers = related(tx, decision.id, "answers", "in") if decision else []
    if (decision is None or decision.type != "Decision" or len(answers) != 1
            or answers[0].type != "Answer" or answers[0].payload.get("choice") != "approve"
            or [node.id for node in related(tx, decision.id, "decides")] != [mission.id]
            or [node.id for node in related(tx, answers[0].id, "answers")] != [decision.id]):
        raise StorageError("storage.run_retry_approval_binding_required")
    check_approval(dict(mission.payload), approved_digest=str(answers[0].payload.get("digest")),
                   approved_base_commit=str(answers[0].payload.get("base_commit")))
    require_settled(tx, row["run_id"], mission_id=mission.id)
    return mission, run, answers[0]


def observe(service, row, *, unpark=False):
    # A placed run's registry row may be marked here, so this precedes the
    # evidence position every later step is compared against.
    placed = placed_outcome(service, row) if row.get("run_id") else None
    # Resolve scoped approval and checkout authority before any file or PID read.
    with service.graph.transaction() as tx:
        mission, run, _ = binding(tx, service, row)
        position = source_position(tx)
    if run is None:
        return position, service._recovery_eligibility(row["mission_id"], row=eligibility_row(row, unpark))
    if placed is None:
        handle = verified_handle(service, row)
        outcome = handle.outcome()
        if (not isinstance(outcome, dict) or outcome.get("provider_group_dead") is not True
                or handle.paths.request.exists()):
            raise StorageError("storage.run_retry_process_outcome_unresolved")
    try:
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise StorageError("storage.run_retry_allocation_invalid") from exc
    repository = mission.payload["repository"]
    if (allocation.base_commit != repository["base_commit"]
            or not worktree_bound(service, run, allocation, repository)):
        raise StorageError("storage.run_retry_allocation_binding_mismatch")
    eligibility = service._recovery_eligibility(row["mission_id"], row=eligibility_row(row, unpark))
    return position, eligibility


def eligibility_row(row, unpark):
    """The row eligibility is judged against: an unpark answer lifts the park
    blocker (a Run-less dispatch failure keeps its confirmed launch failure)."""
    if not unpark:
        return row
    return {**row, "blocked_reason": None if row["run_id"] else "launch failed: confirmed before executor entry"}


def worktree_bound(service, run, allocation, repository):
    """Whether the allocation is the one this Run recorded: a local worktree
    under the state root, a prepared candidate's local worktree, or the
    worktree on the execution host (never readable from the core)."""
    if run.payload.get("execution_host", "local") != "local":
        from agentos.runner.remote import RemoteError
        try:
            remote_root = service._remote_host_for_run(run).repository_path
        except RemoteError:
            return False
        return (allocation.run_id == run.id and allocation.repository_root == remote_root
                and PurePosixPath(allocation.worktree_path)
                == PurePosixPath(remote_root) / ".agentos-remote" / "worktrees" / run.id)
    prepared = run.payload.get("prepared_candidate")
    run_id = f"prepared-{prepared.get('remote_run_id')}" if isinstance(prepared, dict) else run.id
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(repository["root"]).name)
    root = (service.state_root / "worktrees" / name).resolve()
    expected = (root / run_id).resolve()
    return (allocation.run_id == run_id and allocation.repository_root == repository["root"]
            and expected.parent == root and Path(allocation.worktree_path).resolve() == expected)


def placed_outcome(service, row):
    """The Run whose supervisor ran on another host (the Run itself, or the
    remote origin of an adopted candidate) once that supervisor has ended;
    None for a local Run. The registry row is the core's record of the
    remote supervisor. A row still ``running`` is re-observed over the
    host's own lane, which starts nothing: a stopped or replaced Fly
    Machine reports the run lost."""
    with service.graph.transaction() as tx:
        run = bound_run(tx, service, row)
        prepared = run.payload.get("prepared_candidate")
        if run.payload.get("execution_host", "local") == "local" and not prepared:
            return None
        unheld(tx, service, run)
        remote = run
        if prepared:
            remote = tx.get(str((prepared if isinstance(prepared, dict) else {}).get("remote_run_id") or ""))
            if (remote is None or remote.type != "Run" or remote.payload.get("execution_host", "local") == "local"
                    or remote.provenance.get("mission") != row["mission_id"]):
                raise StorageError("storage.startup_placement_reconciliation_required")
        recorded = tx.conn.execute("SELECT status,epoch FROM process_registry WHERE workspace_id=%s AND project_id=%s "
                                   "AND run_node_id=%s", (tx.scope.workspace, tx.project, remote.id)).fetchone()
    if recorded is None:
        raise StorageError("storage.startup_process_unavailable")
    if recorded["epoch"] != service.registry.epoch or recorded["status"] == "reconciliation_required":
        raise StorageError("storage.startup_process_reconciliation_required")
    if recorded["status"] == "running":
        from agentos.runner.remote import RemoteError
        try:
            observed = service.remote_transport.poll(service._remote_host_for_run(remote),
                                                     dict(remote.payload["remote_location"]))
        except RemoteError as exc:
            raise StorageError("storage.run_retry_process_outcome_unresolved") from exc
        status = observed.get("status") if isinstance(observed, dict) else None
        if status in (None, "running"):
            raise StorageError("storage.run_retry_process_outcome_unresolved")
        service._mark_remote_supervisor(remote, status)
    return remote


def source_position(tx):
    return tx.conn.execute("SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s",
                           (tx.scope.workspace, tx.project)).fetchone()["position"]


def settle_evidence(tx, service, row, observation, *, unpark=None):
    """Eligibility includes park/supersession facts beyond the workflow row.
    An unrelated mission's write also moves the journal position, so a moved
    position re-observes eligibility inside this transaction (at most three
    times) and refuses only when it differs or the position will not settle."""
    observed, eligibility = observation
    position = source_position(tx)
    if position == observed:
        return {"evidence_check": "position_unchanged", "reobservations": 0,
                "observed_position": observed, "committed_position": position}
    for attempt in range(1, 4):
        before = source_position(tx)
        again = service._recovery_eligibility(row["mission_id"], row=eligibility_row(row, unpark is not None))
        after = source_position(tx)
        if again != eligibility:
            raise StorageError("storage.run_retry_evidence_changed")
        if before == after:
            return {"evidence_check": "reobserved", "reobservations": attempt,
                    "observed_position": observed, "committed_position": after}
    raise StorageError("storage.run_retry_evidence_changed")


def record_claim(tx, service, row, approval, *, action, automatic, evidence, unpark=None):
    from .failed_recovery import context
    restart = context(tx, service, row, action=action) if automatic else {}
    if row.get('run_id'):
        from agentos.dependency_recovery import proof
        repair = proof(tx.require(row['run_id']).payload, tx.require(row['mission_id']).payload, row.get('blocked_reason'))
        if str(row.get('blocked_reason')).startswith('writable-path violation: writable_paths.violation:.pnpm-store/') and not repair:
            raise StorageError('storage.dependency_recovery_evidence_changed')
        if repair:
            restart['dependency_recovery'] = repair
    if unpark is not None:
        if automatic:
            raise StorageError("storage.unpark_owner_answer_required")
        from .unpark import consume
        answer = consume(tx, service, row, *unpark, action=action)
        restart.update(unpark_decision_id=unpark[0].id, unpark_answer_id=answer.id)
    receipt = tx.put_node("Receipt", {"schema": "agentos.restart-recovery.v1",
        "effect": "restart_recovery", "action": action, "mission": row["mission_id"], "run": row["run_id"],
        "automatic": automatic, "budget_free": automatic, "host": str(service.registry.host),
        "epoch": service.registry.epoch, "workflow_version": row["workflow_version"],
        "approval_id": approval.id, "retained_worktree": row["run_id"] is not None, **evidence, **restart}, {"creator": "agentos", "mission": row["mission_id"]})
    tx.put_edge(receipt.id, row["run_id"] or row["mission_id"], "receipt_of")
    return receipt


def reapprove(service, row, observation, *, automatic=False, unpark=None):
    _, eligibility = observation
    reason = "" if unpark is not None else str(row.get("blocked_reason") or "")
    fresh_lineage = eligibility.retry_pipeline == "eligible" and any(
        marker in reason for marker in ("auto-fix exhausted", "automatic correction limit reached"))
    if automatic or not fresh_lineage:
        service._require_recovery_eligibility(eligibility, "retry_run")
    with service.graph.transaction() as tx:
        mission, run, approval = binding(tx, service, row)
        evidence = settle_evidence(tx, service, row, observation, unpark=unpark)
        receipt = record_claim(tx, service, row, approval, action="retry_run", automatic=automatic,
                               evidence=evidence, unpark=unpark)
        event = tx.put_node("Event", {"kind": "recovery.rerun", "at": utc_now(),
            "receipt_id": receipt.id, "retained_worktree": run is not None}, {"creator": "agentos"})
        tx.put_edge(run.id if run else mission.id, event.id, "produced")
        result = tx.apply_workflow(WorkflowCommand(mission_id=mission.id, to_state="APPROVED",
            trigger="retry_run", expected_version=row["workflow_version"],
            detail={"recovery_receipt_id": receipt.id, "prior_run_id": row["run_id"]}))
    return receipt, result


def finish(service, receipt):
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
        claim = tx.require(receipt.id)
        row = tx.conn.execute("SELECT state,version,run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
            (tx.scope.workspace, tx.project, claim.payload["mission"])).fetchone()
        if (claim.digest != receipt.digest or claim.payload["epoch"] != service.registry.epoch
                or claim.payload["host"] != str(service.registry.host)
                or row is None or row["version"] <= claim.payload["workflow_version"]):
            raise StorageError("storage.run_retry_result_binding_mismatch")
        if row["state"] not in {"APPROVED", "RUNNING"}:
            raise StorageError("storage.run_retry_outcome_unknown")
        result = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": claim.id,
            "mission": claim.payload["mission"], "run": claim.payload["run"], "current_run": row["run_id"],
            "state": row["state"], "workflow_version": row["version"], "epoch": service.registry.epoch},
            {"creator": "agentos"})
        tx.put_edge(result.id, claim.id, "receipt_of")


@contextmanager
def release_excluded(state_root, mission_id=None):
    """Share the deploy lock with other retries, excluding a release until the
    result commits; a core release already pending refuses, unless it is held
    for this very Build (core_release.release_waits_on)."""
    from agentos.core_release import release_waits_on
    from agentos.deploy import DeployConfig, await_core_release, deployment_transaction
    with deployment_transaction(DeployConfig(Path.cwd(), Path(sys.executable), state_root), shared=True):
        if not await_core_release(state_root, timeout_seconds=0) and not release_waits_on(state_root, mission_id):
            raise ServiceError("retry_pipeline.core_release_pending")
        yield


def retry(service, mission_id, *, restart_row=None, pipeline_row=None, unpark=None, handoff=False):
    """``handoff`` (the retry-pipeline routes) commits a pipeline claim for the
    worker's Driver to run instead of running its stages here."""
    if not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    expected = restart_row if restart_row is not None else pipeline_row
    if expected is not None and expected["mission_id"] != mission_id:
        raise StorageError("storage.run_retry_workflow_changed")
    persistence = service._native_reconcile.__self__
    bound = bound_service(service, persistence, epoch_graph(service), executor=service.executor)
    bound.startup_canaries_ready = service.startup_canaries_ready
    try:
        if restart_row is not None:
            bound.worker_started_at = getattr(service, "worker_started_at", None)
            bound.previous_worker_heartbeat = getattr(service, "previous_worker_heartbeat", None)
        row = bound._mission_row(mission_id) if expected is None else expected
        action = "retry_pipeline" if pipeline_row is not None else "retry_run"
        from .unpark import parked, request, validate
        if unpark is not None:
            with bound.graph.transaction() as tx:
                validate(tx, row, unpark[0], "unpark", bound.registry.epoch)
        elif restart_row is None and parked(row):
            return request(bound, row, action)
        if expected is None and row["run_id"] is None:
            # A launch that wrote its Run but no process row is settled first,
            # then binds like a confirmed pre-executor failure.
            from .dispatch_failure import settle_orphan
            settle_orphan(bound, mission_id)
        observed = {"unpark": True} if unpark is not None else {}
        try:
            observation = observe(bound, row, **observed)
        except StorageError as exc:
            # A retried launch interrupted before recording its Run left its
            # claim held; release it only when no process row or Run owns it.
            if (str(exc) != "storage.run_retry_launch_ownership_unresolved"
                    or not release_mission_no_run(persistence.capacity_store, mission_id)):
                raise
            observation = observe(bound, row, **observed)
        if restart_row is not None:
            action = observation[1].recommended_action
        if action == "retry_pipeline":
            from .failed_pipeline import resume
            with release_excluded(bound.state_root, mission_id):
                return resume(bound, row, observation, automatic=restart_row is not None, unpark=unpark,
                              handoff=handoff and restart_row is None)
        receipt, result = reapprove(bound, row, observation, automatic=restart_row is not None, unpark=unpark)
        bound._run_effects(result)
        bound._withdraw_advanced_pipeline_recovery_decisions(mission_id)
        view = bound.start_run(mission_id=mission_id)
        finish(bound, receipt)
        if restart_row is not None:
            return {"mission": mission_id, "run": row["run_id"], "action": "retry_run",
                    "receipt_id": receipt.id, "state": view["state"]}
        return view
    finally:
        close_bound_service(bound)
