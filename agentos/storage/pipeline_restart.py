"""One restart-correlated pipeline attempt; unknown outcomes cannot be replayed."""

from .query_pages import complete_rows
from contextlib import contextmanager
import json
import math
import sys
import threading
import time
from pathlib import Path

from agentos.errors import ServiceError
from agentos.ids import content_digest
from .database import StorageError
from .delivery_decisions import mission_row
from .delivery_settlement import related
from .service_launch import bound_service, close_bound_service
from .startup_reconcile import epoch_graph, pipeline_owner, require_epoch


def prior_claims(tx, run_id, *, mission_id=None):
    if run_id is None and mission_id is None:
        raise ValueError("storage.pipeline_restart_mission_required")
    predicate = "convert_from(payload,'UTF8')::jsonb->>'run'=%s" if run_id is not None else (
        "convert_from(payload,'UTF8')::jsonb->>'run' IS NULL AND convert_from(payload,'UTF8')::jsonb->>'mission'=%s")
    from .query_documents import literal_clause
    rows = list(complete_rows(tx.conn, "SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Receipt' " + literal_clause(tx.conn, tx.scope, tx.project, 'Receipt', 'effect', 'restart_recovery')
        + "AND convert_from(payload,'UTF8')::jsonb->>'effect'='restart_recovery' "
        "AND " + predicate + " ORDER BY source_order",
        (tx.scope.workspace, tx.project, run_id if run_id is not None else mission_id)))

    return [tx.require(row["id"]) for row in rows]


#: The old worker lists its live pipelines in its heartbeat once per tick
#: (15 s) and dies on SIGTERM without a final write, so a pipeline that began
#: in the last tick before a restart is not listed. On 2026-10-28 a candidate
#: entered verification at 02:57:29, the core's own release replaced the
#: Machine at 02:57:33, and the next worker parked the pipeline on an owner
#: card instead of resuming it once. The slack covers the list query running
#: before the beat's own timestamp.
BEAT_SLACK_SECONDS = 15.0


def began_after_beat(service, mission_id, previous):
    """The previous heartbeat missed this pipeline only because it began after that beat.

    True for a VERIFYING or REVIEWING mission, not parked for its owner,
    that entered that state after the previous worker's last beat (less the
    slack) and before this worker started. Anything else fails closed to the
    owner card, exactly as an unlisted pipeline did before.
    """
    from datetime import datetime
    from .worker_projects import RECOVERY_PENDING, entered_since, parked
    started, beat = getattr(service, "worker_started_at", None), previous.get("at")
    if not all(type(value) in (int, float) and math.isfinite(value) for value in (started, beat)):
        return False
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        row = conn.execute(
            "SELECT m.state,m.blocked_reason," + RECOVERY_PENDING + " AS recovery_pending,"
            + entered_since("m.state") + " AS since FROM missions m "
            "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s",
            (graph.scope.workspace, graph.project, mission_id)).fetchone()
    if row is None or row["state"] not in {"VERIFYING", "REVIEWING"} or parked(row) or not row["since"]:
        return False
    try:
        since = datetime.fromisoformat(str(row["since"]).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return beat - BEAT_SLACK_SECONDS <= since <= started


def require_candidate(service, row, expected):
    if any(row[key] != expected[key] for key in ("mission_id", "state", "workflow_version", "run_id")):
        raise StorageError("storage.pipeline_restart_workflow_changed")
    if not service._pipeline_candidate_matches(row):
        raise StorageError("storage.pipeline_restart_candidate_changed")


def unsettled(tx, run_id, *, mission_id=None):
    """The prior claims on this Run that have no recorded result."""
    return [prior for prior in prior_claims(tx, run_id, mission_id=mission_id)
            if not any(node.type == "Receipt" and node.payload.get("effect") == "restart_recovery_result"
                       and node.payload.get("claim_id") == prior.id
                       for node in related(tx, prior.id, "receipt_of", "in"))]


def require_settled(tx, run_id, *, mission_id=None):
    if unsettled(tx, run_id, mission_id=mission_id):
        raise StorageError("storage.pipeline_restart_outcome_unknown")


#: The reason the stall sweep parks a pipeline with
#: (``MissionService._observe_stalled_verification``).
STALLED = "verification stalled: no live operation"
DEAD_ADVANCE_QUIET_SECONDS = 900

_advances = {}
_advances_lock = threading.Lock()


@contextmanager
def advancing(run_id):
    """Keep this process's Run live through nested or concurrent advances."""
    with _advances_lock:
        _advances[run_id] = _advances.get(run_id, 0) + 1
    try:
        yield
    finally:
        with _advances_lock:
            remaining = _advances[run_id] - 1
            if remaining:
                _advances[run_id] = remaining
            else:
                del _advances[run_id]


def advance_live(run_id):
    with _advances_lock:
        return run_id in _advances


def _dead_advance_started(service, mission_id, state, events):
    """Attempt start when no verification Event has been written in it."""
    from agentos.usage import parse_timestamp
    starts = [service._entered_state_at(mission_id, state)]
    starts.extend(parse_timestamp(node.created_at) for node in events
                  if node.payload.get("kind") == "recovery.pipeline_resumed")
    started = max((stamp for stamp in starts if stamp is not None), default=None)
    if started is None or any(
            str(node.payload.get("kind", "")).startswith("verification.")
            and (stamp := parse_timestamp(node.created_at)) is not None and stamp >= started
            for node in events):
        return None
    return started


def parked_row(tx, mission_id):
    return tx.conn.execute("SELECT state,version,run_id,blocked_reason FROM missions "
        "WHERE workspace_id=%s AND project_id=%s AND id=%s", (tx.scope.workspace, tx.project, mission_id)).fetchone()


def _recorded_review_at(service, run_id):
    """Completion of a binding review of this Run's latest recorded candidate.

    Use journal identities, as the sweep observes abandonment rather than
    admitting delivery. An older candidate's review, a checkpoint, or a
    shadow verdict cannot shorten a still-running review's quiet period.
    """
    from agentos.bundles import is_binding_review
    from agentos.usage import parse_timestamp
    candidates = [node for _, node in service.graph.neighbors(run_id, edge_type="produced", direction="out")
                  if (node.type == "Evidence" or (node.type == "Event"
                      and node.payload.get("kind") == "manifest.observed"))
                  and node.payload.get("head_commit") and node.payload.get("manifest_digest")]
    if not candidates:
        return None
    candidate = candidates[-1]
    stamps = [parse_timestamp(node.created_at)
              for _, node in service.graph.neighbors(run_id, edge_type="reviewed_by", direction="out")
              if node.type == "Review" and is_binding_review(node.payload)
              and all(node.payload.get(key) == candidate.payload.get(key)
                      for key in ("head_commit", "manifest_digest"))]
    return max((stamp for stamp in stamps if stamp is not None), default=None)


def claimed_at(service, run_id):
    """When the newest claim on this Run with no result was written, or None.

    A claim starts a new attempt, so the stall sweep counts idle time from
    it. On 2026-11-10 two retries were claimed at 11:20 and the sweep parked
    both Builds eight minutes later, on idle time measured from the attempt
    before: the worker had not yet taken either hand-off, and the claims
    stayed open with no way to retry again.
    """
    from agentos.usage import parse_timestamp
    with service.graph.transaction() as tx:
        stamps = [parse_timestamp(prior.created_at) for prior in unsettled(tx, run_id)]
    return max((stamp.timestamp() for stamp in stamps if stamp is not None), default=None)


def stalled(service, mission, row, now):
    """(idle seconds, waiter deadline, quiet period) of a pipeline with no live writer, or None.

    A VERIFYING or REVIEWING pipeline is stalled once it has no live
    supervisor and has shown no sign of life for the quiet period: the
    Mission timeout or a waiter's longer deadline, plus five minutes. A
    dead advance with no verification Event in its attempt needs at most
    900 seconds, counted from state entry or its latest resume. A
    recorded review of the current candidate also needs only 900 quiet
    seconds, counted from completion or later progress or resume. A live
    advance in this process protects the Run throughout verification and review.
    A parked Build is visited only while a claim on its Run is still open, to
    close that claim under the same rule. The reason it parked does not
    matter: on 2026-11-10 a retried Build lost its check Machine nine
    minutes after the claim, parked on that, and refused every later retry.
    """
    from agentos.mission_contract import mission_contract
    from .pipeline_choice_service import _supervisor_live
    parked = bool(row) and row["state"] == "RECOVERY_REQUIRED"
    if not row or not (parked or row["state"] in ("VERIFYING", "REVIEWING")):
        return None
    run_id = row.get("run_id")
    if not run_id or advance_live(run_id) or _supervisor_live(service, run_id):
        return None
    claimed = claimed_at(service, run_id) if parked else None
    if parked and claimed is None:
        return None
    events = service._verification_events(run_id)
    idle_from = service._verification_idle_from(mission.id, row["state"], events)
    if idle_from is None:
        return None
    wait, last_at = idle_from
    timeout = mission_contract(mission.payload).limits.timeout_seconds
    quiet = max(timeout if timeout is not None else 3600, wait) + 300
    if not parked:
        reviewed = _recorded_review_at(service, run_id) if row["state"] == "REVIEWING" else None
        if reviewed is not None:
            last_at = max(last_at, reviewed)
            quiet = max(DEAD_ADVANCE_QUIET_SECONDS, wait + 300 if wait else 0)
        elif wait == 0:
            started = _dead_advance_started(service, mission.id, row["state"], events)
            if started is not None:
                last_at = started
                quiet = min(DEAD_ADVANCE_QUIET_SECONDS, quiet)
    idle = int(now - last_at.timestamp())
    if idle <= quiet:
        return None
    # A retry or restart claim starts a new attempt: idle time counts from it too.
    claimed = claimed if parked else claimed_at(service, run_id)
    if claimed is not None and now - claimed <= quiet:
        return None
    return idle, wait, quiet


def settle_stalled(service, mission_id, run_id, *, quiet_seconds, now):
    """Record the result of each claim whose attempt the stall sweep proved dead.

    The sweep visits a parked pipeline only with no live supervisor and no
    sign of life past every waiter's deadline. A claim on that Run then has a
    known outcome: its attempt ended with the Build parked, and nothing can
    still write for it. Without this result every later retry refuses as
    unknown.

    Each claim is settled only by its own host and epoch, only while the
    Build is still parked, for any reason, at a version after the claim, and
    only once the claim itself is older than the quiet period. Any other
    claim keeps its unknown outcome.
    """
    from agentos.usage import parse_timestamp
    from .pipeline_choice_service import _supervisor_live
    if _supervisor_live(service, run_id):
        return []
    settled = []
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
        row = parked_row(tx, mission_id)
        if row is None or row["run_id"] != run_id or row["state"] != "RECOVERY_REQUIRED":
            return settled
        for prior in unsettled(tx, run_id):
            written, version = parse_timestamp(prior.created_at), prior.payload.get("workflow_version")
            if (prior.payload.get("mission") != mission_id or prior.payload.get("run") != run_id
                    or prior.payload.get("host") != str(service.registry.host)
                    or prior.payload.get("epoch") != service.registry.epoch
                    or type(version) is not int or row["version"] <= version
                    or written is None or now - written.timestamp() <= quiet_seconds):
                continue
            receipt = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": prior.id,
                "mission": mission_id, "run": run_id, "state": row["state"],
                "workflow_version": row["version"], "epoch": service.registry.epoch,
                "settled_by": "stalled_verification"}, {"creator": "agentos"})
            tx.put_edge(receipt.id, prior.id, "receipt_of")
            settled.append(prior.id)
    return settled


def claim(service, *, row, action, failure_at):
    started = getattr(service, "worker_started_at", None)
    if (action != "retry_pipeline" or type(started) not in (int, float) or not math.isfinite(started)
            or type(failure_at) not in (int, float) or not math.isfinite(failure_at) or failure_at != started
            or not service._restart_correlates(mission_id=row["mission_id"], failure_at=failure_at,
                                             require_prior_pipeline=True)):
        raise StorageError("storage.pipeline_restart_correlation_required")
    # Refuse another host or restored attachment before any caller can retry.
    pipeline_owner(service, row)
    base = content_digest({"mission": row["mission_id"], "run": row["run_id"],
                           "action": action, "failure_at": failure_at})
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
        current = mission_row(tx, row["mission_id"], row["run_id"])
        if (current["state"] not in {"VERIFYING", "REVIEWING"} or current["state"] != row["state"]
                or current["version"] != row["workflow_version"]):
            raise StorageError("storage.pipeline_restart_workflow_changed")
        from .pipeline_choices import ensure_not_deferred
        ensure_not_deferred(tx, row)
        attempts = [prior for prior in prior_claims(tx, row["run_id"])
                    if base in (prior.payload.get("recovery_key"), prior.payload.get("restart_base_key"))]
        # Only an attempt this worker saw end on contention earns another one.
        if attempts and (len(attempts) >= RESUME_ATTEMPTS or _settled_by(tx, attempts[-1]) != INTERRUPTED):
            return None
        key = content_digest({"restart_base_key": base, "attempt": len(attempts) + 1}) if attempts else base
        _settle_replaced_worker(tx, service, row["mission_id"], current)
        require_settled(tx, row["run_id"])
        receipt = tx.put_node("Receipt", {
            "schema": "agentos.restart-recovery.v1", "effect": "restart_recovery", "recovery_key": key,
            "restart_base_key": base, "restart_attempt": len(attempts) + 1,
            "mission": row["mission_id"], "run": row["run_id"], "action": action, "budget_free": True,
            "worker_start_time": started, "worker_started_at": started,
            "failure_time": failure_at, "failure_at": failure_at, "correlation_result": "restart_correlated",
            "correlated": True, "automatic": True, "attribution": "agentos", "actor": "agentos",
            "host": str(service.registry.host), "epoch": service.registry.epoch,
            "workflow_version": current["version"], "source_position": current["source_position"],
        }, {"creator": "agentos", "mission": row["mission_id"]})
        tx.put_edge(receipt.id, row["run_id"], "receipt_of")
        _written.claim = receipt.id
        return receipt


#: How many automatic resumes one worker start may make of one pipeline. A
#: resume cut by database contention gets another; any other end does not.
RESUME_ATTEMPTS = 3
RESUME_DELAYS = (5.0, 20.0)
#: ``settled_by`` of a restart claim whose attempt ended on contention in
#: this worker, and of one whose worker was replaced by a newer start.
INTERRUPTED = "restart_attempt_interrupted"
REPLACED = "restart_worker_replaced"
_written = threading.local()
_sleep = time.sleep


def _settled_by(tx, prior):
    results = [node for node in related(tx, prior.id, "receipt_of", "in") if node.type == "Receipt"
               and node.payload.get("effect") == "restart_recovery_result" and node.payload.get("claim_id") == prior.id]
    return results[-1].payload.get("settled_by", "finished") if results else None


def _result(tx, service, prior, row, settled_by, **extra):
    receipt = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": prior.id,
        "mission": prior.payload.get("mission"), "run": prior.payload.get("run"), "state": row["state"],
        "workflow_version": row["version"], "epoch": service.registry.epoch, "settled_by": settled_by, **extra},
        {"creator": "agentos"})
    tx.put_edge(receipt.id, prior.id, "receipt_of")


def _settle_replaced_worker(tx, service, mission_id, current):
    """Settle the automatic resume the previous worker start claimed and never finished.

    Only the worker runs automatic resumes, synchronously, in its own
    process. Once a newer worker starts on the same host and epoch, the
    process that held that claim is gone, so its attempt has ended. Without
    this, a second restart during one pipeline refused every resume as
    unknown and the Build waited for the stall sweep (2026-11-10).
    """
    previous = (getattr(service, "previous_worker_heartbeat", None) or {}).get("worker_started_at")
    started = getattr(service, "worker_started_at", None)
    if type(previous) not in (int, float) or type(started) not in (int, float) or not previous < started:
        return
    for prior in unsettled(tx, current["run_id"]):
        payload = prior.payload
        if (payload.get("automatic") is True and payload.get("action") == "retry_pipeline"
                and payload.get("mission") == mission_id and payload.get("worker_started_at") == previous
                and payload.get("host") == str(service.registry.host)
                and payload.get("epoch") == service.registry.epoch):
            _result(tx, service, prior, current, REPLACED, replaced_by=started)


def contended(exc):
    """A resume cut by database contention: its last write rolled back."""
    from .pipeline_choice_service import _TRANSIENT_SQLSTATES, transient
    return (transient(exc) or str(getattr(exc, "sqlstate", "") or "") in _TRANSIENT_SQLSTATES
            or (isinstance(exc, StorageError) and str(exc) == "storage.fenced_snapshot_changed"))


def settle_interrupted(service, claim_id, exc):
    """Record that this worker's own resume, claimed as ``claim_id``, ended on contention.

    The attempt ran in this thread and raised, and no advance of its Run is
    live in this process, so nothing of it still runs. Every remote step it
    started is bound to a durable operation id (check-cell dispatches and
    results), so the next attempt observes them instead of running them again.
    """
    from .pipeline_choice_service import retrying

    def write():
        with service.graph.transaction() as tx:
            require_epoch(tx.conn, service)
            prior = tx.require(claim_id)
            payload = prior.payload
            if (prior.type != "Receipt" or payload.get("effect") != "restart_recovery"
                    or payload.get("automatic") is not True or payload.get("host") != str(service.registry.host)
                    or payload.get("epoch") != service.registry.epoch
                    or payload.get("worker_started_at") != service.worker_started_at
                    or advance_live(payload.get("run")) or _settled_by(tx, prior) is not None):
                return False
            _result(tx, service, prior, parked_row(tx, payload["mission"]), INTERRUPTED,
                    error=str(getattr(exc, "code", None) or type(exc).__name__)[:120])
            return True
    return retrying(write)


def resume_attempts(service, persistence, row):
    """Resume an interrupted pipeline, again after an attempt cut by contention.

    On 2026-11-25 a release restarted the core ten seconds into an hourly
    end-to-end check. The resume ran every check-cell command, then stopped
    at its next write while the database reported serialization failures.
    Nothing resumed it again, and the stall sweep parked the Build 20
    minutes later. Each try re-reads the row; a Build that left the
    pipeline meanwhile needs no further try.
    """
    from .mission_rows import PostgresMissionRows
    for delay in (*RESUME_DELAYS, None):
        _written.claim = None
        try:
            return resume(service, persistence, row)
        except Exception as exc:
            claimed = _written.claim
            # The last try's claim is settled too, so a later owner retry is not refused as unknown.
            if not contended(exc) or (claimed and not settle_interrupted(service, claimed, exc)) or delay is None:
                raise
            print(json.dumps({"pipeline_restart": "attempt_interrupted", "mission": row["mission_id"],
                              "run": row["run_id"], "claim": claimed, "error": type(exc).__name__,
                              "retry_after_seconds": delay}), file=sys.stderr, flush=True)
            failure = exc
        _sleep(delay)
        graph = service.graph
        rows = PostgresMissionRows(graph.database, graph.scope, graph.project).all_current(
            states=("VERIFYING", "REVIEWING"))
        claimed_row, row = row, next((item for item in rows if item["mission_id"] == row["mission_id"]
                    and item["run_id"] == row["run_id"]), None)
        if row is None:
            return {"mission": claimed_row["mission_id"], "run": claimed_row["run_id"],
                    "action": "automatic_recovery_left_pipeline", "reason": type(failure).__name__}


def finish(service, result):
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
        claim = tx.require(result["receipt_id"])
        row = mission_row(tx, result["mission"], result["run"])
        if (claim.type != "Receipt" or claim.payload.get("effect") != "restart_recovery"
                or claim.payload.get("mission") != result["mission"] or claim.payload.get("run") != result["run"]
                or claim.payload.get("host") != str(service.registry.host)
                or claim.payload.get("epoch") != service.registry.epoch
                or row["version"] <= claim.payload["workflow_version"]):
            raise StorageError("storage.pipeline_restart_result_binding_mismatch")
        if row["state"] in {"VERIFYING", "REVIEWING"}:
            raise StorageError("storage.pipeline_restart_outcome_unknown")
        receipt = tx.put_node("Receipt", {"effect": "restart_recovery_result", "claim_id": claim.id,
            "mission": result["mission"], "run": result["run"], "state": row["state"],
            "workflow_version": row["version"], "epoch": service.registry.epoch}, {"creator": "agentos"})
        tx.put_edge(receipt.id, claim.id, "receipt_of")


def resume(service, persistence, row):
    from agentos.deploy import DeployConfig, await_core_release, deployment_transaction
    from .pipeline_choices import ensure_not_deferred
    if service._restart_window() is None:
        raise StorageError("storage.startup_pipeline_recovery_required")
    # A pending or handed-off core release defers this attempt before its
    # claim; the worker retries it once the release settles. Held shared, the
    # lock excludes a new release until the attempt's result commits.
    with deployment_transaction(DeployConfig(Path.cwd(), Path(sys.executable), service.state_root), shared=True):
        if not await_core_release(service.state_root, timeout_seconds=0):
            raise ServiceError("retry_pipeline.core_release_pending")
        pipeline_owner(service, row)
        guarded = epoch_graph(service, validate=lambda tx: ensure_not_deferred(tx, row))
        bound = bound_service(service, persistence, guarded, executor=service.executor)
        bound.worker_started_at = service.worker_started_at
        bound.previous_worker_heartbeat = getattr(service, "previous_worker_heartbeat", None)
        try:
            result = bound._automatic_pipeline_restart(row)
            if result is None:
                raise StorageError("storage.pipeline_restart_candidate_or_correlation_unavailable")
            if result["action"] == "retry_pipeline":
                finish(bound, result)
            return result
        finally:
            close_bound_service(bound)
