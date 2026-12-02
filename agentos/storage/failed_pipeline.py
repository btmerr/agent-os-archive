"""Claim a failed candidate's pipeline reentry before executing its stages.

The retry-pipeline routes commit the claim and hand the stages to the
worker's Driver (``route``, then ``pending_handoff``/``take_handoff``/
``run_handoff``): verification and review held the serve request thread for
their whole run.
"""

from contextlib import contextmanager

from agentos.workflow import WorkflowCommand
from agentos.errors import ServiceError
from agentos.ids import utc_now
from .database import StorageError
from .delivery_settlement import related
from .graph import GraphStore
from .pipeline_choices import ensure_not_deferred
from .pipeline_restart import finish, prior_claims, require_settled
from .project_graph import ProjectGraph
from .run_retry import binding, record_claim, release_excluded, settle_evidence
from .service_launch import bound_service, close_bound_service
from .startup_reconcile import epoch_graph, pipeline_owner, require_epoch

#: Written with a route's claim: the worker's Driver runs its stages.
HANDOFF = "retry_pipeline_handoff"
#: Written once, by the Driver that takes a hand-off; a taken hand-off never
#: starts again, and its claim stays unsettled until its result commits.
TAKEN = "retry_pipeline_handoff_taken"


def retry(service, row):
    if not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    if row["state"] in {"FAILED", "RECOVERY_REQUIRED"}:
        from .run_retry import retry as retry_failed
        return retry_failed(service, row["mission_id"], pipeline_row=row)
    if row["state"] in {"VERIFYING", "REVIEWING"}:
        from .pipeline_choices import offer
        from .pipeline_choice_service import answer
        card, _ = offer(service.graph, row, expected_epoch=service.registry.epoch, observed_at=utc_now())
        return answer(service, decision=card, mission_id=row["mission_id"], choice="resume",
                      approver=str(service.graph.scope.principal))
    if row["state"] != "RECOMPOSE_BLOCKED":
        raise ServiceError("retry.state_invalid", row["state"])
    with service.graph.transaction() as tx:
        require_settled(tx, row["run_id"])
    pipeline_owner(service, row)
    bound = bound_service(service, service._native_reconcile.__self__, epoch_graph(service), executor=service.executor)
    try:
        return bound.retry_pipeline(row["mission_id"], _expected_row=row)
    finally:
        close_bound_service(bound)


def route(service, mission_id):
    """The retry-pipeline HTTP routes: a FAILED or RECOVERY_REQUIRED Build's
    claim and VERIFYING transition commit here and its stages go to the
    worker's Driver; every other state keeps ``service.retry_pipeline``."""
    if isinstance(service.graph, ProjectGraph):
        row = service._mission_row(mission_id)
        if row["state"] in {"FAILED", "RECOVERY_REQUIRED"}:
            from .run_retry import retry as retry_failed
            return retry_failed(service, mission_id, pipeline_row=row, handoff=True)
    return service.retry_pipeline(mission_id)


def claim(service, row, observation, *, automatic, unpark=None, handoff=False):
    _, eligibility = observation
    service._require_recovery_eligibility(eligibility, "retry_pipeline")
    if not service._pipeline_candidate_matches(row):
        raise StorageError("storage.pipeline_restart_candidate_changed")
    try:
        return _claim(service, row, observation, automatic=automatic, unpark=unpark, handoff=handoff)
    except ServiceError as exc:
        if exc.code != "verification.operation_previous_unknown":
            raise
    # The earlier check's cell may have reported since, or be confirmed
    # deleted: collect that once, then claim or refuse for good.
    from agentos.runner.fly_verify import reconcile_verifications
    reconcile_verifications(service, run_id=row["run_id"])
    return _claim(service, row, observation, automatic=automatic, unpark=unpark, handoff=handoff)


def _claim(service, row, observation, *, automatic, unpark, handoff):
    from .pipeline_choice_service import require_resumable_verification
    with service.graph.transaction() as tx:
        _, _, approval = binding(tx, service, row)
        # The stages refuse an unknown earlier check; refuse here instead,
        # before the Build moves to VERIFYING with nothing able to run.
        require_resumable_verification(service, tx, row["run_id"])
        evidence = settle_evidence(tx, service, row, observation, unpark=unpark)
        receipt = record_claim(tx, service, row, approval, action="retry_pipeline", automatic=automatic,
                               evidence=evidence, unpark=unpark)
        result = tx.apply_workflow(WorkflowCommand(mission_id=row["mission_id"], to_state="VERIFYING",
            trigger="retry_pipeline", expected_version=row["workflow_version"], run_id=row["run_id"],
            detail={"recovery_receipt_id": receipt.id, "prior_state": row["state"]}))
        if handoff:
            note = tx.put_node("Receipt", {"effect": HANDOFF, "claim_id": receipt.id, "mission": row["mission_id"],
                "run": row["run_id"], "workflow_version": result.version, "host": str(service.registry.host),
                "epoch": service.registry.epoch}, {"creator": "agentos"})
            tx.put_edge(note.id, receipt.id, "receipt_of")
    return receipt, result


def resume_collected(service, row, observation):
    """Resume a RECOVERY_REQUIRED mission from the candidate its succeeded
    remote run already collected (``remote_poll.collected``): the claim
    moves it to RUNNING on the same run, and the candidate is re-adopted
    without the engine. None when nothing collected matches."""
    from agentos.remote_poll import collected, readopt
    found = collected(service, row)
    if found is None:
        return None
    _, eligibility = observation
    # A fresh run would be authorized here; resuming the approved run's own
    # collected candidate is the cheaper form of the same recovery.
    service._require_recovery_eligibility(eligibility, "retry_run")
    mission_id = row["mission_id"]
    with service.graph.transaction() as tx:
        _, _, approval = binding(tx, service, row)
        evidence = settle_evidence(tx, service, row, observation)
        receipt = record_claim(tx, service, row, approval, action="retry_pipeline", automatic=False, evidence=evidence)
        transition = tx.apply_workflow(WorkflowCommand(mission_id=mission_id, to_state="RUNNING",
            trigger="retry_pipeline", expected_version=row["workflow_version"], run_id=row["run_id"],
            detail={"recovery_receipt_id": receipt.id, "prior_state": row["state"],
                    "source": "collected_candidate"}))
    bound = bound_service(service, service._native_reconcile.__self__, epoch_graph(service),
                          executor=service.executor)
    bound.startup_canaries_ready = service.startup_canaries_ready
    try:
        bound._run_effects(transition)
        readopt(bound, mission_id, *found, bound._cursor(mission_id))
        view = bound.show(mission_id)
        # The adoption moves the mission onto the local candidate Run, so the
        # result binds the claim to the row as it stands now (like
        # run_retry.finish), not to the run the claim named.
        with bound.graph.transaction() as tx:
            require_epoch(tx.conn, bound)
            current = tx.conn.execute(
                "SELECT state,version,run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                (tx.scope.workspace, tx.project, mission_id)).fetchone()
            if current is None or current["version"] < transition.version:
                raise StorageError("storage.run_retry_result_binding_mismatch")
            result = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": receipt.id,
                "mission": mission_id, "run": row["run_id"], "current_run": current["run_id"],
                "state": current["state"], "workflow_version": current["version"],
                "epoch": bound.registry.epoch}, {"creator": "agentos"})
            tx.put_edge(result.id, receipt.id, "receipt_of")
        return view
    finally:
        close_bound_service(bound)


def resume(service, row, observation, *, automatic, unpark=None, handoff=False):
    # Re-adopting a collected candidate moves the mission back to RUNNING, so
    # it needs retry_run; when only retry_pipeline is eligible (the executor
    # succeeded) the claim below still resumes verification. Taking the
    # collected path regardless refused the very retry the hint recommended
    # (browser-proof Build 01M65KS0AQ, 2026-10-30).
    if not automatic and unpark is None and getattr(observation[1], "retry_run", None) == "eligible":
        view = resume_collected(service, row, observation)
        if view is not None:
            return view
    handoff = handoff and not automatic
    receipt, transition = claim(service, row, observation, automatic=automatic, unpark=unpark, handoff=handoff)
    expected = {**row, "state": "VERIFYING", "workflow_version": transition.version, "blocked_reason": None}
    bound = guarded(service, expected)
    try:
        bound._run_effects(transition)
        if handoff:
            # The worker's Driver runs the stages (run_handoff).
            return {**bound.show(row["mission_id"]), "claim_id": receipt.id}
        view, result = stages(bound, expected, receipt.id)
        return result if automatic else view
    finally:
        close_bound_service(bound)


def guarded(service, expected):
    """A service bound to this epoch that refuses once the owner deferred ``expected``."""
    graph = epoch_graph(service, validate=lambda tx: ensure_not_deferred(tx, expected))
    bound = bound_service(service, service._native_reconcile.__self__, graph, executor=service.executor)
    bound.startup_canaries_ready = service.startup_canaries_ready
    return bound


def stages(bound, expected, claim_id):
    """Resume verification and review, then record the claim's result."""
    view = bound.retry_pipeline(expected["mission_id"], _expected_row=expected)
    result = {"mission": expected["mission_id"], "run": expected["run_id"], "action": "retry_pipeline",
              "receipt_id": claim_id, "state": view["state"]}
    finish(bound, result)
    return view, result


@contextmanager
def reading(service):
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        yield GraphStore(conn, graph.scope, graph.project, project_only=True)


def current(tx, mission_id):
    return tx.conn.execute("SELECT state,version,run_id,blocked_reason FROM missions "
        "WHERE workspace_id=%s AND project_id=%s AND id=%s", (tx.scope.workspace, tx.project, mission_id)).fetchone()


def receipts(tx, identity, effect):
    return [node for node in related(tx, identity, "receipt_of", "in")
            if node.type == "Receipt" and node.payload.get("effect") == effect]


def handoff_in(tx, service, mission_id):
    """(row, hand-off) while a VERIFYING row's latest claim waits for this
    worker: untaken, unsettled, at the row's version, epoch and host."""
    row = current(tx, mission_id)
    if row is None or row["state"] != "VERIFYING" or row["run_id"] is None or row["blocked_reason"]:
        return None
    claims = prior_claims(tx, row["run_id"])
    if not claims or claims[-1].payload.get("action") != "retry_pipeline":
        return None
    found = receipts(tx, claims[-1].id, HANDOFF)
    if len(found) != 1 or receipts(tx, claims[-1].id, "restart_recovery_result") or receipts(tx, found[0].id, TAKEN):
        return None
    expected = {"mission": mission_id, "run": row["run_id"], "workflow_version": row["version"],
                "claim_id": claims[-1].id, "epoch": service.registry.epoch, "host": str(service.registry.host)}
    if any(found[0].payload.get(key) != value for key, value in expected.items()):
        return None
    return row, found[0]


def pending_handoff(service, mission_id):
    """The hand-off a VERIFYING Build's retry-pipeline route left for this
    worker's Driver, or None."""
    if not isinstance(getattr(service, "graph", None), ProjectGraph):
        return None
    with reading(service) as tx:
        found = handoff_in(tx, service, mission_id)
    return None if found is None else found[1]


def take_handoff(service, handoff):
    """Mark ``handoff`` taken in a fenced, epoch-checked transaction, only
    while it is still pending (no taken marker yet); the expected row, or
    None when another Driver took it or the row moved."""
    mission_id = handoff.payload["mission"]
    with epoch_graph(service).transaction() as tx:
        found = handoff_in(tx, service, mission_id)
        if found is None or found[1].id != handoff.id:
            return None
        row = found[0]
        expected = {"mission_id": mission_id, "state": row["state"], "workflow_version": row["version"],
                    "run_id": row["run_id"]}
        ensure_not_deferred(tx, expected)
        taken = tx.put_node("Receipt", {"effect": TAKEN, "handoff_id": handoff.id,
            "claim_id": handoff.payload["claim_id"], "mission": mission_id, "run": row["run_id"],
            "workflow_version": row["version"], "host": str(service.registry.host),
            "epoch": service.registry.epoch, "at": utc_now()}, {"creator": "agentos"})
        tx.put_edge(taken.id, handoff.id, "receipt_of")
    return expected


def run_handoff(service, mission_id):
    """Run one handed-off pipeline on this worker's Driver thread.

    Under the shared deploy lock, a pending core release refuses before the
    hand-off is taken, so a later tick starts it. Once taken, the claim is
    settled only by its recorded result: a taken hand-off whose result never
    commits is not started again, and retries keep refusing as unknown.
    """
    from .pipeline_restart import advancing
    with release_excluded(service.state_root):
        handoff = pending_handoff(service, mission_id)
        if handoff is None:
            return None
        # Live from the take, so no scan sees a taken hand-off with no advance.
        with advancing(handoff.payload["run"]):
            expected = take_handoff(service, handoff)
            if expected is None:
                return None
            bound = guarded(service, expected)
            try:
                return stages(bound, expected, handoff.payload["claim_id"])[1]
            finally:
                close_bound_service(bound)
