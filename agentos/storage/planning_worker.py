"""Run one accepted native planning job under a renewable attempt fence.

Handlers are explicit trusted service callbacks. This driver does not enable a
server backend, discover queued work, retry a failed handler (it only queues a
capacity deferral again), or infer that an external call did not happen when
its response was lost. A commit-order lock
wait on the final renewal or finish is retried within half the lease. The
database still checks the claim token and the expiry on every attempt.
"""

import json
import logging
import os
from pathlib import Path
import stat
import time
from types import SimpleNamespace

from agentos.ids import ulid
from .database import StorageError, budgeted, require_project
from .job_details import JobDetails, require_running
from .job_history import record
from .jobs import JobStore
from .planning_attempt import PlanningAttempt
from .worker_lease import WorkerLease, commit_order_lock_wait as _lease_lock_wait

_log = logging.getLogger(__name__)

# One pause between retries of a commit-order lock wait. The retry stops at
# half a lease, so the pause stays short.
_LOCK_WAIT_BACKOFF_SECONDS = 0.25

# Remote capacity and the local Linux identity lock both wait boundedly before
# refusing without launching an engine. With no Conversation or Mission
# published, queue another attempt for the resident loop's next claim. Never
# replay the handler inside this worker, however often capacity stays busy.
CAPACITY_CODE = "oracle.capacity_unavailable"
_IDENTITY_BUSY_CODE = "egress.linux_identity_busy"
_DEFERRABLE_KINDS = frozenset({"plan_queued_idea", "new_idea", "planning", "reply"})

# The dispatch boundary of a planning attempt. Its claim records, in the
# claim's own transaction, that the handler was not entered yet; the worker
# records that it is entering, under the live claim, before any handler code
# runs. Only an attempt fenced between the two facts provably called no
# provider and launched no work. Any other history is an unknown outcome.
DISPATCH_KINDS = frozenset({"plan_queued_idea", "new_idea", "planning", "reply"})
DISPATCH_GUARDED = "job.dispatch_guarded"
DISPATCHED = "job.dispatched"
DISPATCH_BOUNDARY = "planning_worker.handler"


def guard_dispatch(conn, scope, project, job_id, claimed):
    """Record, inside the claim's transaction, that its handler is not entered."""
    row = conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s AND project_id=%s AND id=%s "
        "AND claim_token=%s AND current_attempt=%s RETURNING version",
        (scope.workspace, project, job_id, claimed["token"], claimed["attempt"])).fetchone()
    if row is None:
        raise StorageError("storage.job_claim_refused")
    record(conn, scope, project, job_id, DISPATCH_GUARDED,
           {"boundary": DISPATCH_BOUNDARY, "attempt": claimed["attempt"]})
    return {**claimed, "version": row["version"], "dispatch_guarded": True}


def _capacity_code(exc):
    code = getattr(exc, "code", None)
    if code in (CAPACITY_CODE, _IDENTITY_BUSY_CODE):
        return code
    # remote_turn.worker_turn records LinuxSandboxError as a status string;
    # FlyOracleTransport._run_leased wraps it in OracleError, without a cause.
    # Match that producer's fields and exact code, never arbitrary prose or
    # structured transport evidence that merely mentions identity contention.
    detail = getattr(exc, "detail", None)
    if code == "oracle.transport_unavailable" and isinstance(detail, str):
        fields = detail.split(": ", 3)
        if fields[:3] == ["containment or worker unavailable", "LinuxSandboxError", _IDENTITY_BUSY_CODE]:
            return _IDENTITY_BUSY_CODE
    return None


def _failure_detail(exc):
    """The failure's structured evidence when it carries one, else its text.

    A string here hid the provider's own error (2026-10-30): readers such as
    transient_code look inside a dict, never inside a repr string."""
    failure = getattr(exc, "failure", None)
    if failure is not None and hasattr(failure, "to_evidence"):
        return failure.to_evidence()
    raw = getattr(exc, "detail", None)
    if isinstance(raw, dict):
        try:
            json.dumps(raw)
        except (TypeError, ValueError):
            return str(exc)
        return raw
    return str(exc)


def _published(attempt, job_id):
    """Whether this job wrote a Conversation or a Mission; unreadable counts as written.

    Only reconciliation decides what a retry of a published job would repeat.
    """
    from .node_reads import select
    try:
        graph = attempt.graph()
        return bool(graph.planning_job_nodes("Conversation", job_id)
                    or select(graph, "Mission", provenance={"planning_job": job_id}, limit=1))
    except Exception:
        return True


def _stream_body(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 64 * 1024 * 1024:
            raise StorageError("storage.planning_stream_invalid")
        body = stream.read(64 * 1024 * 1024 + 1)
        if len(body) > 64 * 1024 * 1024:
            raise StorageError("storage.planning_stream_invalid")
        return body


class PlanningWorker:
    def __init__(self, database, blobs, scope, project, *, handlers, stream_root, lease_seconds=300,
                 on_failure=None):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("storage.invalid_job_claim")
        self.database, self.blobs, self.scope, self.project = database, blobs, scope, project
        self.handlers, self.lease_seconds = dict(handlers), lease_seconds
        # Called with (job, claimed, exc) before a failed turn's outcome is stored.
        self.on_failure = on_failure
        self.stream_root = Path(stream_root).absolute()
        if self.stream_root.is_symlink():
            raise StorageError("storage.planning_stream_root_invalid")
        self.stream_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.stream_root.stat().st_mode & 0o077:
            raise StorageError("storage.planning_stream_root_invalid")
        self.jobs = JobStore(database, blobs)

    def run(self, job_id, *, expected_version):
        job = self.jobs.get(self.scope, self.project, job_id)
        if job is None or job["kind"] not in self.handlers:
            raise StorageError("storage.planning_handler_unavailable")
        claimed = self.jobs.claim(self.scope, self.project, job_id, expected_version=expected_version,
                                  lease_seconds=self.lease_seconds)
        return self.run_claimed(job_id, claimed)

    def run_claimed(self, job_id, claimed):
        """Run a claim atomically acquired with its service admission decision."""
        # A planning job may wait in the queue of short writers on the
        # workspace commit-order lock: every transaction of the turn, its
        # lease and its outcome uses the job budget.
        with budgeted("job"):
            return self._run_claimed(job_id, claimed)

    def _run_claimed(self, job_id, claimed):
        job = self.jobs.get(self.scope, self.project, job_id)
        if job is None or job["kind"] not in self.handlers:
            raise StorageError("storage.planning_handler_unavailable")
        attempt = PlanningAttempt(self.database, self.blobs, self.scope, self.project, job_id, claimed["token"])
        stream = self.stream_root / f"{job_id}-{claimed['attempt']}.jsonl"
        lease = _WorkerLease(attempt, stream, self.lease_seconds)
        try:
            lease.start()
            if claimed.get("dispatch_guarded"):
                self._dispatch(job_id, claimed)
            result = self.handlers[job["kind"]](attempt.graph(), dict(claimed["request"]), job_id, stream)
            if not isinstance(result, dict):
                raise StorageError("storage.planning_result_invalid")
            lease.stop()
            lease.check()
            self._finish_result(attempt, job_id, claimed["token"], result, stream)
            return result
        except Exception as exc:
            # Even a locally failed turn can have reached a provider. Preserve
            # uncertainty unless the trusted preflight proves no handler ran.
            lease.stop()
            if not hasattr(exc, "code"):
                # An uncoded failure is a defect in the handler. The stored
                # outcome keeps only its text, so the traceback goes here.
                _log.exception("planning job %s crashed in its handler", job_id)
            detail = {"code": str(getattr(exc, "code", type(exc).__name__)), "detail": _failure_detail(exc)}
            from .planning_failures import evidence, CODE, REFUSAL_CODES
            safe = evidence(exc, job, claimed, self.scope, self.project)
            code = CODE if safe else (
                detail["code"] if detail["code"] in REFUSAL_CODES else "worker_outcome_unknown")
            deferred = False
            capacity_code = _capacity_code(exc)
            if not safe and capacity_code:
                deferred = job["kind"] in _DEFERRABLE_KINDS and not _published(attempt, job_id)
                if deferred:
                    code = capacity_code
                else:
                    # Reconciliation settles what this attempt published; the
                    # transient sweep then retries it as before.
                    detail = {**detail, "code": "oracle.transport_unavailable", "cause": capacity_code}
            if self.on_failure is not None:
                # A reader that sees the failed job also sees what the hook recorded.
                try:
                    self.on_failure(job, claimed, exc)
                except Exception:
                    _log.exception("planning job %s failure hook failed", job_id)
            try:
                self.jobs.finish(self.scope, self.project, job_id, claimed["token"],
                    error_code=code, error_detail=safe or detail, stream=_stream_body(stream))
            except StorageError:
                # A stale worker cannot replace a restored or settled outcome.
                deferred = False
            if deferred:
                self._requeue(job_id, capacity_code)
            raise
        finally:
            lease.stop()

    def _dispatch(self, job_id, claimed):
        """Record that the handler is entered, under the live claim, before it runs.

        Any failure but a commit-order lock wait propagates, and then the
        handler is never entered.
        """
        def enter():
            with self.database.transaction(self.scope) as conn:
                require_project(conn, self.scope, self.project, write=True)
                require_running(conn, self.scope, self.project, job_id, claimed["token"])
                entered = conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s "
                    "AND project_id=%s AND id=%s AND claim_token=%s AND current_attempt=%s "
                    "AND lease_until>clock_timestamp() RETURNING version",
                    (self.scope.workspace, self.project, job_id, claimed["token"], claimed["attempt"])).fetchone()
                if entered is None:
                    raise StorageError("storage.job_lease_lost")
                record(conn, self.scope, self.project, job_id, DISPATCHED,
                       {"boundary": DISPATCH_BOUNDARY, "attempt": claimed["attempt"]})
        self._through_lock_waits(enter)

    def _requeue(self, job_id, capacity_code):
        """Queue the next automatic attempt of a job deferred for capacity.

        The retry is accepted the way ServiceJobs.retry accepts one: the same
        retired-association check and attribution, at the version the deferral
        left. A refusal leaves the deferred attempt for the owner to retry.
        """
        from .database import FencedDatabase
        from .job_service import retry_allowed
        from .service_jobs import retry_attempt
        owner = SimpleNamespace(scope=self.scope, project=self.project)
        guarded = FencedDatabase(self.database, self.scope, self.project, identity=("planning-retry", job_id),
            validate=lambda conn: retry_allowed(conn, owner, job_id),
            scope_error="storage.planning_retry_scope_mismatch")
        started = time.monotonic()
        while True:
            try:
                job = self.jobs.get(self.scope, self.project, job_id, attempt_limit=1)
                if job is None or job["status"] != "error":
                    return
                with guarded.transaction(self.scope) as conn:
                    retry_attempt(conn, self.scope, self.project, job_id, expected_version=job["version"],
                        retry_kind="auto", reason="capacity: " + capacity_code, retry_actor=str(self.scope.principal))
                return
            except Exception as exc:
                if _lease_lock_wait(exc) and time.monotonic() - started < self.lease_seconds / 2:
                    time.sleep(_LOCK_WAIT_BACKOFF_SECONDS)
                    continue
                _log.exception("planning job %s deferred for capacity was not queued again", job_id)
                return

    def _finish_result(self, attempt, job_id, token, result, stream):
        """Renew the claim and store the handler result.

        A commit-order lock wait is retried, with a short pause, for at most
        half the lease. Each attempt calls the same renewal and finish, so
        the database checks the token and the expiry again. A lost claim and
        every other storage error propagate on the first failure.
        """
        def finish():
            attempt.renew(lease_seconds=self.lease_seconds)
            self.jobs.finish(self.scope, self.project, job_id, token,
                             result=result, stream=_stream_body(stream))
        self._through_lock_waits(finish)

    def _through_lock_waits(self, operation):
        """Run ``operation``, retrying a commit-order lock wait for at most half the lease."""
        started = time.monotonic()
        while True:
            try:
                return operation()
            except Exception as exc:
                if not _lease_lock_wait(exc) or time.monotonic() - started >= self.lease_seconds / 2:
                    raise
                time.sleep(_LOCK_WAIT_BACKOFF_SECONDS)


class _WorkerLease(WorkerLease):
    def __init__(self, attempt, stream, seconds):
        self.attempt, self.stream, self.seconds = attempt, stream, seconds
        self.last_stream = None
        self.renewed_at = time.monotonic()
        super().__init__(pulse=self._pulse, seconds=seconds, name=f"planning-lease-{attempt.token}",
                         stop_error="storage.planning_lease_worker_not_stopped")

    def _pulse(self):
        with budgeted("job"):
            self._renew()

    def _renew(self):
        try:
            self.attempt.renew(lease_seconds=self.seconds)
            self.renewed_at = time.monotonic()
            body = _stream_body(self.stream)
            if body is not None and body != self.last_stream:
                attempt = self.attempt
                JobDetails(attempt.database, attempt.blobs).stream(attempt.scope, attempt.project,
                    attempt.job_id, attempt.token, body, key=ulid())
                self.last_stream = body
        except Exception as exc:
            # A short writer conflict retries on the next pulse, and only
            # within half the last lease interval. QueryCanceled retries only
            # when the database marked it as the journal_heads lock wait.
            # The database checks the token and the expiry on every renewal
            # and write. Lease loss, revocation, an unrelated cancel, and a
            # conflict that outlasts half the lease all propagate.
            if not _lease_lock_wait(exc) or time.monotonic() - self.renewed_at >= self.seconds / 2:
                raise
