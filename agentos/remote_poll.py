"""Observe remote execution and recover transport without replaying work."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time

from . import overseer as overseer_mod
from .prepared_candidate import PreparedCandidateError, PreparedCandidateMixin
from .runner.process import ProcessHandle, RunPaths
from .runner.remote import RemoteError, TransportFailure, fetch_candidate, replayed_outcome
from .runner.worktrees import WorktreeAllocation

#: The Event a run produces once its candidate is in the core's repository:
#: the identity the collected ref must still match for a later re-adoption.
COLLECTED_KIND = "candidate.collected"


def collect_candidate(service, mission_id, run, handoff, outcome=None):
    """Bring a succeeded run's candidate commits into the core's repository
    before any later step can fail. The worker's copy is ephemeral: a Fly
    Machine's root filesystem does not survive a stop or an image repin, so
    a candidate left on the worker until adoption was lost with it. The
    commits land under ``refs/agentos/incoming/<run id>``, where adoption
    and every later resume read them; a repeat poll finds them in place.

    The run records what was collected (``candidate.collected``) and keeps
    the observed outcome beside its local run directory, so a resume after
    a later failure needs nothing from the worker."""
    allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
    base, branch, head = (str(handoff.get(key) or "")
                          for key in ("base_commit", "branch", "head_commit"))
    if (base != allocation.base_commit or branch != allocation.branch_name
            or not re.fullmatch(r"[0-9a-f]{40}", head)):
        raise PreparedCandidateError("remote.candidate_identity_invalid")
    destination = str(service.graph.require(mission_id).payload["repository"]["root"])
    reference = f"refs/agentos/incoming/{run.id}"
    if PreparedCandidateMixin._ref_head(destination, reference) != head:
        if head == base:
            # A no-changes handoff names the base commit the core already
            # holds; there is nothing to bundle (git refuses an empty bundle,
            # which read as remote.ssh_failed on 2026-10-13). Record the ref
            # from the local object so every later reader finds it in place.
            result = subprocess.run(
                ["/usr/bin/git", "-C", destination, "update-ref", reference, head],
                capture_output=True, text=True, check=False)
            if result.returncode:
                raise PreparedCandidateError("remote.candidate_identity_invalid")
        else:
            try:
                fetch_candidate(service.remote_transport, service._remote_host_for_run(run),
                                allocation.repository_root, branch, base, head, destination, reference)
            except ValueError as exc:
                raise PreparedCandidateError(str(exc)) from exc
    if isinstance(outcome, dict):
        _preserve_outcome(run, outcome)
    identity = {"base_commit": base, "branch": branch, "head_commit": head,
                "reference": reference}
    if not any(dict(event.payload) == identity
               for event in service.graph.produced_events(run.id, kind=COLLECTED_KIND)):
        service._event(run.id, COLLECTED_KIND, identity)
    return head


def _preserve_outcome(run, outcome):
    """Keep the outcome the poll read, as the run directory's own outcome
    file, unless the artifact sync already brought the worker's copy."""
    paths = RunPaths(Path(str(run.payload["run_dir"])))
    if paths.outcome.is_file():
        return
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    tmp = paths.outcome.with_name("outcome.collected.tmp")
    tmp.write_text(json.dumps(outcome, sort_keys=True), encoding="utf-8")
    os.replace(tmp, paths.outcome)


def collected(service, row):
    """The remote Run whose collected candidate a RECOVERY_REQUIRED mission
    can resume from, with the run the row names and the recorded handoff;
    None when there is nothing collected or the ref no longer matches the
    recorded head (then recovery stays what it is today)."""
    if row.get("state") != "RECOVERY_REQUIRED" or not row.get("run_id"):
        return None
    get = getattr(service.graph, "get", None)
    run = get(str(row["run_id"])) if get is not None else service.graph.require(str(row["run_id"]))
    if run is None or run.type != "Run":
        return None
    prepared = run.payload.get("prepared_candidate")
    remote = run
    if isinstance(prepared, dict):
        remote = get(str(prepared.get("remote_run_id") or "")) if get is not None else None
        if remote is None or remote.type != "Run":
            return None
    if remote.payload.get("execution_host", "local") == "local":
        return None
    events = service.graph.produced_events(remote.id, kind=COLLECTED_KIND)
    if not events:
        return None
    recorded = dict(events[-1].payload)
    try:
        allocation = WorktreeAllocation.from_dict(dict(remote.payload["allocation"]))
    except (KeyError, TypeError, ValueError):
        return None
    handoff = {key: str(recorded.get(key) or "")
               for key in ("base_commit", "branch", "head_commit")}
    if (handoff["base_commit"] != allocation.base_commit
            or handoff["branch"] != allocation.branch_name
            or not re.fullmatch(r"[0-9a-f]{40}", handoff["head_commit"])):
        return None
    root = str(service.graph.require(row["mission_id"]).payload["repository"]["root"])
    reference = f"refs/agentos/incoming/{remote.id}"
    if PreparedCandidateMixin._ref_head(root, reference) != handoff["head_commit"]:
        return None
    return run, remote, handoff


def readopt(service, mission_id, run, remote, handoff, cursor):
    """Continue a succeeded remote run from its collected candidate; the
    engine never runs again. The mission is RUNNING on ``run`` (the remote
    Run, or the local candidate already adopted from it). The worker's
    artifacts are synced when it still answers; the outcome kept at
    collection stands in when it does not."""
    if run.id != remote.id:
        service._poll_running(service._mission_row(mission_id))
        return
    host = service._remote_host_for_run(remote)
    local_dir = Path(str(remote.payload["run_dir"]))
    try:
        service.remote_transport.sync_artifacts(
            host, str(remote.payload["remote_run_dir"]), local_dir)
    except RemoteError as exc:
        service._event(remote.id, "artifacts.sync_skipped", {
            "host": host.name, "code": exc.code, "reason": "collected_candidate_resume"})
    outcome = ProcessHandle(remote.id, 0, RunPaths(local_dir)).outcome()
    failure = None
    if not isinstance(outcome, dict) or outcome.get("status") != "succeeded":
        failure = "outcome_unavailable"
    else:
        from .storage.remote_return import validate_outcome
        try:
            _validate_attempt(remote, outcome, host)
            validate_outcome(remote, outcome)
            if {key: str((outcome.get("handoff") or {}).get(key) or "")
                    for key in handoff} != handoff:
                failure = "outcome_unavailable"
        except Exception as exc:
            failure = str(getattr(exc, "code", type(exc).__name__))
    if failure is not None:
        service._observe(mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost",
            cursor=cursor, blocked=(f"collected candidate resume failed on {host.name} "
                                    f"after run.succeeded: {failure}")[:400])
        return
    adopt_succeeded(service, mission_id, remote, outcome, host, local_dir, cursor,
                    _attempt_checked=True)


def resume_collected(service, mission_id, row):
    """``retry_pipeline`` on the legacy graph, before today's eligibility
    check: the unpark card when the mission is parked, the mission view
    after re-adopting the collected candidate when there is one, or None
    to leave today's path to run."""
    gate = service._recovery_unpark_gate(mission_id, row, "retry_pipeline")
    if gate is not None:
        return gate
    found = collected(service, row)
    if found is None:
        return None
    # A fresh run would be authorized here; resuming the approved run's own
    # collected candidate is the cheaper form of the same recovery.
    service._require_recovery_eligibility(
        service._recovery_eligibility(mission_id, row=row), "retry_run")
    cursor = service._cursor_for(mission_id, row)
    service._command(mission_id, "RUNNING", trigger="retry_pipeline", cursor=cursor,
                     run_id=row["run_id"], detail={"source": "collected_candidate"})
    readopt(service, mission_id, *found, cursor)
    return service.show(mission_id)


def _validate_attempt(run, outcome, host):
    location = run.payload.get("remote_location") or {}
    if "request_digest" not in location:
        return  # Runs launched before attempt stamps retain their existing checks.
    field = replayed_outcome({"run_id": run.id, "request_digest": location["request_digest"],
        "profile_binding": location.get("profile_binding"),
        "head": (run.payload.get("allocation") or {}).get("base_commit")}, outcome)
    if field is not None:
        raise RemoteError(TransportFailure.refused(
            code="remote.outcome_replayed", host=host.name, leg="artifact_handshake", detail=field))


def _expired_budget(service, mission_id, run):
    created_at = getattr(run, "created_at", None)
    if not isinstance(created_at, str):
        return None
    payload = service.graph.require(mission_id).payload
    budget = float((payload.get("limits") or {}).get("timeout_seconds", 3600))
    deadline = datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp() + budget + 600
    return budget if time.time() > deadline else None


def _deadline_recovery(service, mission_id, run, cursor, host, budget):
    try:
        service.remote_transport.cancel(host, dict(run.payload["remote_location"]))
    except Exception as exc:
        service._event(run.id, "remote.cancel_failed", {
            "host": host.name, "code": str(getattr(exc, "code", type(exc).__name__))})
    service._mark_remote_supervisor(run, "lost")
    service._remote_parking[(host.name, str(run.payload["engine"]))] = "remote.run_deadline_exceeded"
    service._observe(mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost", cursor=cursor,
        blocked=f"remote.run_deadline_exceeded on {host.name}: budget {budget:g}s + 600s grace")


def poll(service, row, run, cursor):
    from . import remote_recovery
    mission_id = row["mission_id"]
    expired_budget = _expired_budget(service, mission_id, run)
    if expired_budget is None and not remote_recovery.due(service, run):
        return
    host_name = str(run.payload["execution_host"])
    host = service._remote_host_for_run(run)
    # `stage`/`outcome_status` turn a caught failure's blocked message
    # into evidence of exactly what was learned before it happened,
    # rather than a generic "infrastructure failure" that would erase a
    # run outcome (e.g. succeeded) the poll already observed.
    stage = "poll"
    outcome_status = None
    try:
        outcome = service.remote_transport.poll(host, dict(run.payload["remote_location"]))
        outcome_status = outcome.get("status")
        if outcome_status == "running":
            if expired_budget is not None:
                _deadline_recovery(service, mission_id, run, cursor, host, expired_budget)
                return
            if host.kind == 'fly':
                from .streamview import preserve_remote_preview
                preserve_remote_preview(Path(run.payload['run_dir']), outcome['stream_preview'], engine=run.payload['engine'])
            observer = getattr(service.remote_transport, "observe_candidate", None)
            if observer is not None:
                allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
                stats = observer(host, allocation.worktree_path, allocation.base_commit)
                payload = dict(service.graph.require(mission_id).payload)
                live = overseer_mod.check_live(mission=payload, stats=stats)
                if live.hard_violation:
                    service._event(run.id, "overseer.hard_violation", {
                        "reasons": live.reasons, "host": host.name})
                    service.remote_transport.cancel(host, dict(run.payload["remote_location"]))
                    wrote_outside = any(r.startswith("writable_paths.violation")
                                        for r in live.reasons)
                    service._observe(mission_id, "RECOVERY_REQUIRED",
                        trigger="path_violation" if wrote_outside else "hard_violation",
                        cursor=cursor, blocked=("writable-path violation on " if wrote_outside
                        else "hard size violation on ") + host.name + ": "
                        + ";".join(live.reasons)[:260])
            remote_recovery.recovered(service, run)
            return
        if outcome_status in ("lost", None):
            stage = "lost"
            raise RemoteError(TransportFailure.refused(
                code="remote.supervisor_lost", host=host.name,
                leg="supervisor_boot",
                engine=str(run.payload["engine"])))
        if outcome_status == "succeeded":
            stage = "outcome_attempt"
            _validate_attempt(run, outcome, host)
            stage = "candidate_collection"
            collect_candidate(service, mission_id, run, outcome.get("handoff") or {}, outcome)
        stage = "sync_artifacts"
        local_dir = Path(str(run.payload["run_dir"]))
        service.remote_transport.sync_artifacts(
            host, str(run.payload["remote_run_dir"]), local_dir)
        if outcome_status == 'succeeded':
            from .storage.remote_return import validate_outcome
            stage = 'execution_configuration'
            validate_outcome(run, outcome)
        remote_recovery.recovered(service, run)
    except Exception as exc:
        if (expired_budget is not None and stage == "poll"
                and remote_recovery._retryable(exc, stage)):
            _deadline_recovery(service, mission_id, run, cursor, host, expired_budget)
            return
        if remote_recovery.defer(service, run, exc, stage=stage):
            return
        service._mark_remote_supervisor(run, outcome_status)
        service._remote_parking[(host.name, str(run.payload["engine"]))] = str(
            getattr(exc, "code", type(exc).__name__))
        detail = str(getattr(exc, "code", type(exc).__name__))
        evidence = (f"{stage} failed on {host.name} after run.{outcome_status}: {detail}"
                    if outcome_status else f"{stage} failed on {host.name}: {detail}")
        service._observe(mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost",
            cursor=cursor, blocked=evidence[:400])
        return
    service._mark_remote_supervisor(run, outcome_status)
    if outcome_status == "cancelled":
        # Observed, not commanded: the supervisor reports the run was
        # cancelled out of band; `cancel` is the operator's verb. Mirrors
        # the local-run branch in `_poll_running`.
        service._observe(mission_id, "CANCELLED", trigger="run_cancelled", cursor=cursor,
                      blocked=f"run.{outcome_status}")
        return
    if outcome_status != "succeeded":
        service._record_remote_pool_outcome(run, outcome)
        service._observe(
            mission_id, "FAILED", trigger="provider_failed", cursor=cursor,
            blocked=service._remote_provider_failed_reason(
                host.name, outcome, local_dir))
        return
    adopt_succeeded(service, mission_id, run, outcome, host, local_dir, cursor,
                    _attempt_checked=True)


# Startup resume adopts a finished remote candidate and leaves its
# verification, review and delivery to the next driver tick.
_DEFER_ADOPTED_POLL = ContextVar("agentos_defer_adopted_poll", default=False)


@contextmanager
def defer_adopted_poll():
    token = _DEFER_ADOPTED_POLL.set(True)
    try:
        yield
    finally:
        _DEFER_ADOPTED_POLL.reset(token)


def adopt_succeeded(service, mission_id, run, outcome, host, local_dir, cursor, *,
                    _attempt_checked=False):
    """Record a succeeded remote run's return and adopt its candidate into
    the local pipeline: the end of a successful poll, and of a resume from
    the collected candidate. Poll and readopt check the remote attempt before
    proceeding here; direct adoption checks the original remote Run here.
    The adopted local Run has a different identity and is never checked here."""
    service._mark_remote_supervisor(run, "succeeded")
    service._record_remote_pool_outcome(run, outcome)
    service._record_terminal_engine_quota(run, outcome)
    # The remote supervisor owns execution only. The laptop adopts this
    # exact identity before it transfers or judges any candidate bytes.
    handoff = outcome.get("handoff") or {}
    from .storage.remote_return import record as record_remote_return
    try:
        if not _attempt_checked:
            _validate_attempt(run, outcome, host)
        record_remote_return(service, run, handoff, local_dir)
        service._record_run_usage(run)
        service._event(run.id, "run.finished", {
            "status": "succeeded",
            "exit_code": outcome.get("provider_exit_code"),
            "host": host.name,
        })
        local_run = service._adopt_remote_candidate(
            mission_id, run, dict(handoff), cursor)
    except Exception as exc:
        service._observe(mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost",
            cursor=cursor, blocked=f"remote candidate handoff failure on {host.name}: "
            f"{getattr(exc, 'code', type(exc).__name__)}"[:400])
        return
    if _DEFER_ADOPTED_POLL.get():
        return
    service._poll_running(service._mission_row(mission_id))
