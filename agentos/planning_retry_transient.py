"""Automatic retry of planning jobs that failed for transient infrastructure reasons.

A planning job whose worker could not reach its engine (a Fly worker still
booting, a transport that was not available for a moment) failed with
``worker_outcome_unknown`` and then waited for a human: three times on
2026-10-13 the coordinator reconciled and retried by hand. This housekeeping
step does that for the small closed set of transient codes, up to a bounded
attempt count, and never for a planner refusal (beyond one retry of a reply
with no valid kind, and one of a recent readiness refusal) or a permanently
invalid request. Retries are queued without launching; the resident job loop picks
them up like any queued job.
"""

from __future__ import annotations

from collections.abc import Mapping

TRANSIENT_CODES = frozenset({
    "oracle.transport_unavailable",
    "fly_exec.api_failed",
    "fly_exec.start_timeout",
    "remote.host_unreachable",
    # A turn fenced by a service restart mid-plan (today's releases cut three
    # of them); the request is intact and nothing was proposed.
    "planning.reconciled_without_proposal",
    # The provider replied with JSON lacking a valid kind and nothing was
    # published; one fresh turn usually answers in shape, a second miss is
    # left for a human (see ATTEMPT_LIMITS).
    "oracle.turn_shape_invalid",
    # A readiness refusal depends on the model's draft: a correction that adds or
    # rewords one clause is refused (2026-11-01: three of four plans within ten
    # minutes; 68 refusals in two weeks, none retried). One fresh attempt; a
    # second refusal is left for a person, whom failed_planning_job pages.
    "oracle.spec_readiness_blocked",
})
#: Only a recent readiness refusal is retried: older ones predate the rule, and
#: their ideas or Builds may have moved on since.
READINESS_REFUSAL = "oracle.spec_readiness_blocked"
READINESS_RETRY_WINDOW_SECONDS = 6 * 3600
#: A worker outcome that is unknown with no cause behind it: the job's worker
#: was fenced by a core restart (a self-release mid-plan) and nothing was
#: proposed, so the intact request is retried like any other transient loss
#: (2026-10-27: two rebase replans died this way and waited for a human).
RESTART_FENCED = "worker_outcome_unknown"
#: The planning claim lost a race for the journal head before any planner code
#: ran; nothing was proposed. Storage reports it as a StorageError whose detail
#: is this text (2026-11-10: a plan job failed this way, was never retried, and
#: its Idea then refused every new plan as needing reconciliation).
STORAGE_RACE = "storage.fenced_snapshot_changed"
#: A database wait that ran out: a lock or statement timeout, a full pool or a
#: lost serialization race, named by the psycopg exception class. The turn
#: is fenced and reconciled before the retry, so a partial publication is
#: recovered or rolled back first (2026-11-14: an owner's reply hit a 29 s
#: journal-head lock, LockNotAvailable, and paged failed_planning_job and
#: stranded_planning for 12 hours with nothing retrying it).
DATABASE_WAITS = frozenset({"LockNotAvailable", "QueryCanceled", "PoolTimeout",
                            "SerializationFailure", "DeadlockDetected", "TransactionTimeout"})
PLANNING_KINDS = frozenset({"new_idea", "planning", "plan_queued_idea", "reply"})
MAX_AUTOMATIC_ATTEMPTS = 3
# Only affirmative pre-provider Fly failures get one final, delayed attempt.
FLY_PRE_PROVIDER_CODES = frozenset({"fly_exec.image_mismatch", "fly_exec.exec_timeout"})
# Per-code attempt ceilings tighter than MAX_AUTOMATIC_ATTEMPTS: attempt 2 is
# the single automatic retry.
ATTEMPT_LIMITS = {"oracle.turn_shape_invalid": 2, READINESS_REFUSAL: 2}
#: How long a failed job waits before its next automatic attempt, indexed by
#: the attempt that failed. While it waits it stays ``error``, which
#: deploy_state.busy() ignores (2026-10-30: jobs failing in seconds were
#: requeued at once and held the release that fixed their cause).
BACKOFF_SECONDS = (300.0, 900.0)
FLY_FINAL_BACKOFF_SECONDS = 600.0
#: Fly's exec endpoint losing its own child on a transfer leg. The Machines
#: API answers exactly this, and only this answer is recognized: any other
#: status, message or leg keeps the classification it had. It is retried as
#: the Fly code it carries, with the ordinary backoff and attempt limit,
#: after reconciliation settles what the turn published, whether or not the
#: provider had started (provider_started true or false, never unknown).
FLY_TRANSFER_412 = 'Machines API 412: {"error":"exec request failed: No child process (os error 10)"}'
#: The same answer as Fly's Machines API sends it today: a gRPC status prefix
#: inside the message and a trailing newline on the body. Every one of the
#: thirteen real events logged 2026-11-09 to 2026-11-25 had this form, so the
#: bare form alone never matched and each job waited for a person.
FLY_TRANSFER_412_FORMS = frozenset({
    FLY_TRANSFER_412,
    'Machines API 412: {"error":"failed_precondition: exec request failed: No child process (os error 10)"}',
})
FLY_TRANSFER_412_CODE = "fly_exec.api_failed"
#: The planning error wrappers the Fly evidence arrives inside: the remote
#: turn's OracleError, then the planning worker's unknown outcome.
FLY_TRANSFER_412_WRAPPERS = frozenset({RESTART_FENCED, "oracle.transport_unavailable"})
#: A provider turn refused with HTTP 429 Too Many Requests: a burst limit
#: that lifts within minutes, so the turn is reconciled and retried with the
#: ordinary backoff and attempt limit instead of waiting for a person. Only
#: engine_quota's http_429 family qualifies; usage-limit, quota-exhausted and
#: rate-limit text without a 429 status keep their failure.
RATE_LIMITED = "oracle.rate_limited"
TURN_FAILED = "oracle.turn_failed"
#: Reconciliation rolled the job's publication back: its request can never be
#: published again, so it is never retried and its owner may dismiss it.
ROLLED_BACK_DISPOSITIONS = frozenset({"refused_adoption_rolled_back", "partial_publication_rolled_back"})


def rolled_back(job) -> bool:
    """Whether this job's error records a rolled-back publication."""
    error = job.get("error") if isinstance(job, Mapping) else None
    detail = error.get("detail") if isinstance(error, Mapping) else None
    return isinstance(detail, Mapping) and detail.get("disposition") in ROLLED_BACK_DISPOSITIONS


def _transfer_412_text(detail) -> bool:
    """Whether ``detail`` is one known form of the transfer 412, allowing only one trailing newline."""
    if not isinstance(detail, str):
        return False
    return (detail[:-1] if detail.endswith("\n") else detail) in FLY_TRANSFER_412_FORMS


def _fly_transfer_412(error) -> bool:
    """Whether ``error`` is the exact Fly transfer 412, bare or inside planning wrappers."""
    cause = error
    for _ in range(4):
        if not isinstance(cause, Mapping):
            return False
        if (cause.get("code") == FLY_TRANSFER_412_CODE and cause.get("leg") == "transfer"
                and type(cause.get("provider_started")) is bool and _transfer_412_text(cause.get("detail"))):
            return True
        if cause.get("code") not in FLY_TRANSFER_412_WRAPPERS:
            return False
        cause = cause.get("detail")
    return False


def _rate_limited(error) -> bool:
    """Whether ``error`` is an oracle.turn_failed refused with HTTP 429, bare or
    inside the planning wrappers the Fly 412 arrives in."""
    from .engine_quota import classify_engine_quota
    cause = error
    for _ in range(3):
        if not isinstance(cause, Mapping):
            return False
        if cause.get("code") == TURN_FAILED:
            break
        if cause.get("code") not in FLY_TRANSFER_412_WRAPPERS:
            return False
        cause = cause.get("detail")
    else:
        return False
    detail = cause.get("detail")
    if isinstance(detail, Mapping):
        text = " ".join(value for value in (detail.get("stderr"), detail.get("stream")) if isinstance(value, str))
    else:
        text = detail if isinstance(detail, str) else ""
    observation = classify_engine_quota(
        "oracle", succeeded=False, exit_code=None, stderr_tail=text, source="execution") if text else None
    return observation is not None and observation["family"] == "http_429"


def transient_code(error: object) -> str | None:
    """The transient cause, preserving pre-provider Fly evidence through wrappers."""
    if not isinstance(error, Mapping):
        return None
    cause = error
    for _ in range(4):
        fly_code = str(cause.get("code") or "")
        if fly_code in FLY_PRE_PROVIDER_CODES:
            if cause.get("leg") != "transfer" or cause.get("provider_started") is not False:
                return None
            if fly_code == "fly_exec.image_mismatch" and not str(cause.get("detail") or "").startswith(
                    "Machine runs ''; hosts.json pins "):
                return None
            return fly_code
        cause = cause.get("detail")
        if not isinstance(cause, Mapping):
            break
    if _fly_transfer_412(error):
        return FLY_TRANSFER_412_CODE
    if _rate_limited(error):
        return RATE_LIMITED
    code = str(error.get("code") or "")
    if code in TRANSIENT_CODES:
        return code
    detail = error.get("detail")
    if code == RESTART_FENCED and not detail:
        return RESTART_FENCED
    if isinstance(detail, Mapping):
        inner = str(detail.get("code") or "")
        if inner in TRANSIENT_CODES:
            return inner
        if inner == "StorageError" and detail.get("detail") == STORAGE_RACE:
            return STORAGE_RACE
        if code == RESTART_FENCED and inner in DATABASE_WAITS:
            return inner
        nested = detail.get("detail")
        if isinstance(nested, Mapping) and str(nested.get("code") or "") in TRANSIENT_CODES:
            return str(nested["code"])
    return None


def _too_old(job, code: str | None, now: float) -> bool:
    """A readiness refusal finished outside READINESS_RETRY_WINDOW_SECONDS."""
    if code != READINESS_REFUSAL:
        return False
    try:
        return now - float(job.get("finished_at")) > READINESS_RETRY_WINDOW_SECONDS
    except (TypeError, ValueError):
        return True


def _retry_budget(job, code, limit):
    attempt = int(job.get("attempt") or 0)
    if code in FLY_PRE_PROVIDER_CODES:
        return attempt, 4 if limit >= MAX_AUTOMATIC_ATTEMPTS else limit
    if str(job.get("retry_reason") or "").startswith("owner"):
        attempt = min(attempt, 1)
    return attempt, min(limit, ATTEMPT_LIMITS.get(code, limit))


def will_retry(job, now: float) -> bool:
    """Whether retry_transient would still retry this failed job, now or after its backoff."""
    code = transient_code(job.get("error"))
    if code is None or _too_old(job, code, now) or rolled_back(job):
        return False
    try:
        attempt, ceiling = _retry_budget(job, code, MAX_AUTOMATIC_ATTEMPTS)
    except (TypeError, ValueError):
        return code not in FLY_PRE_PROVIDER_CODES
    return attempt < ceiling


def _waiting(job, attempt: int, now: float, *, code: str) -> float:
    """Seconds left before this failed job may be retried; 0 when due."""
    wait = BACKOFF_SECONDS[min(max(attempt, 1), len(BACKOFF_SECONDS)) - 1]
    if code in FLY_PRE_PROVIDER_CODES and attempt == 3:
        wait = FLY_FINAL_BACKOFF_SECONDS
    try:
        finished = float(job.get("finished_at"))
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, finished + wait - now)


def _association(job):
    value = job.get("association")
    return (str(value.get("type")), str(value.get("id"))) if isinstance(value, Mapping) and value.get("id") else None


def _superseded(job, snapshot) -> bool:
    """A later job for the same conversation or Idea already finished done: the
    refusal was answered by hand (2026-11-02: a corrective reply replaced at 20:51
    was retried at 00:14 for a Build that had merged at 22:07)."""
    association = _association(job)
    try:
        # First acceptance, not the latest finish: a retry moves finished_at.
        finished = float(job.get("accepted_at") or job.get("finished_at"))
    except (TypeError, ValueError):
        return False
    for other in snapshot if association else ():
        try:
            later = float(other.get("finished_at")) > finished
        except (TypeError, ValueError):
            continue
        if later and other.get("status") == "done" and _association(other) == association:
            return True
    return False


def retry_transient(jobs, *, limit: int = MAX_AUTOMATIC_ATTEMPTS, now: float | None = None) -> list[dict]:
    """Retry eligible jobs once each; return what was done, with reasons."""
    import time
    from .planning_breaker import engine_of, open_breakers
    now = time.time() if now is None else now
    report = []
    snapshot = jobs.snapshot()
    # An engine whose breaker is open gets one retry per sweep: the probe.
    breakers, probed = open_breakers(snapshot, now=now), set()
    for job in snapshot:
        if job.get("kind") not in PLANNING_KINDS or job.get("status") != "error" or not job.get("finished_at"):
            continue
        code = transient_code(job.get("error"))
        if (code is None or _too_old(job, code, now) or rolled_back(job)
                or (code == READINESS_REFUSAL and _superseded(job, snapshot))):
            continue
        # Only automatic retries spend the automatic budget: a job an owner
        # retried by hand (retry_reason "owner retry") starts the count again,
        # or one hand retry would leave the sweep unable to help it ever after
        # (2026-10-27: a replan killed by a restart, retried by hand twice,
        # then killed again and left for a human).
        # Pre-provider Fly failures instead have a hard total-attempt cap.
        attempt, ceiling = _retry_budget(job, code, limit)
        if attempt >= ceiling:
            report.append({"job_id": job["job_id"], "code": code, "action": "left", "reason": "attempts_exhausted"})
            continue
        left = _waiting(job, attempt, now, code=code)
        if left:
            report.append({"job_id": job["job_id"], "code": code, "action": "waiting",
                           "reason": f"backoff {int(left)}s"})
            continue
        if engine_of(job) in breakers:
            if engine_of(job) in probed:
                report.append({"job_id": job["job_id"], "code": code, "action": "waiting",
                               "reason": "breaker_open"})
                continue
            probed.add(engine_of(job))
        try:
            version = job["version"]
            if job.get("reconciliation_required"):
                settled = jobs.reconcile_job(job["job_id"], expected_version=version)
                if not isinstance(settled, Mapping) or settled.get("disposition") == "publication_recovered":
                    report.append({"job_id": job["job_id"], "code": code, "action": "reconciled", "reason": "published"})
                    continue
                if settled.get("disposition") in ROLLED_BACK_DISPOSITIONS:
                    report.append({"job_id": job["job_id"], "code": code, "action": "reconciled",
                                   "reason": "rolled_back"})
                    continue
                current = jobs.get(job["job_id"]) or {}
                version += 1
                if (current.get("version") != version or current.get("status") != "error"
                        or current.get("reconciliation_required")):
                    raise RuntimeError("storage.job_retry_version_conflict")
                if code in FLY_PRE_PROVIDER_CODES:
                    if settled.get("disposition") != "fenced_without_proposal":
                        raise RuntimeError("planning.reconciliation_outcome_unknown")
                    attempt = int(current.get("attempt") or 0)
                    if attempt >= ceiling:
                        report.append({"job_id": job["job_id"], "code": code, "action": "left",
                                       "reason": "attempts_exhausted"})
                        continue
            jobs.retry(job["job_id"], launch=False, expected_version=version,
                       retry_kind='auto', reason=f'transient:{code}')
        except Exception as exc:  # one job's refusal never stops the sweep
            report.append({"job_id": job["job_id"], "code": code, "action": "left",
                           "reason": f"{type(exc).__name__}: {exc}"[:160]})
            continue
        report.append({"job_id": job["job_id"], "code": code, "action": "retried", "attempt": attempt + 1})
    return report


TICK_SECONDS = 300.0


def retry_transient_tick(supervisor, *, jobs=None, clock=None) -> list[dict] | None:
    """Run one sweep every TICK_SECONDS from the worker's follow-through tick; never raise."""
    import time
    jobs = jobs if jobs is not None else getattr(supervisor, "jobs", None)
    if jobs is None:
        return None
    now = (clock or time.monotonic)()
    due_at = getattr(supervisor, "_retry_transient_due_at", 0.0)
    if now < due_at:
        return None
    supervisor._retry_transient_due_at = now + TICK_SECONDS
    try:
        report = retry_transient(jobs)
    except Exception:
        import traceback
        traceback.print_exc()
        return None
    # An exhausted job is left on every sweep; failed_planning_job pages it
    # once, so the log names only what changed (2026-11-14: one job was
    # printed "left" 117 times in a day).
    acted = [row for row in report if row["action"] != "waiting"
             and row.get("reason") != "attempts_exhausted"]
    if acted:
        print("planning retry_transient: " + ", ".join(
            f"{row['job_id']}={row['action']}" for row in acted), flush=True)
    return report
