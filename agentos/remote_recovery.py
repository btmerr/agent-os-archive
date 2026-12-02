"""Restart-stable retries of observation and transfer, never of execution."""

import time

KIND = "remote.transport_observation"
WINDOW_SECONDS = 300
DELAYS = (2, 5, 10, 20, 30)
#: The core's own storage being briefly busy is not a lost run: on
#: 2026-10-14 a succeeded run (mission SNDP57) was marked supervisor_lost
#: because one post-run read hit a database PoolTimeout. A repeat poll is
#: idempotent (collect_candidate finds the collected commits in place).
_LOCAL_TRANSIENT = frozenset({"PoolTimeout", "LockNotAvailable", "QueryCanceled", "OperationalError"})
#: A Fly Machines API call that fails while only observing a run: the run keeps
#: going on the worker. On 2026-11-02 one fly_exec.api_failed status poll parked
#: Build 01M6CTJXCE as RECOVERY_REQUIRED while its run finished on the machine.
_FLY_OBSERVATION_TRANSIENT = frozenset({"fly_exec.api_failed", "fly_exec.start_timeout"})


def _retryable(exc, stage):
    return (getattr(exc, "code", None) == "remote.connection_unavailable"
            or stage == "poll" and getattr(exc, "code", None) == "remote.observation_invalid"
            or stage == "poll" and getattr(exc, "code", None) in _FLY_OBSERVATION_TRANSIENT
            or type(exc).__name__ in _LOCAL_TRANSIENT)


def latest(service, run):
    records = service.graph.produced_events(run.id, kind=KIND)
    return dict(records[-1].payload) if records else {}


def due(service, run):
    record = latest(service, run)
    return record.get("status") != "waiting" or time.time() >= record["next_at"]


def defer(service, run, exc, *, stage):
    """Retry transient observations, never execution, auth or Git rejection."""
    if not _retryable(exc, stage):
        return False
    code = getattr(exc, "code", None) or type(exc).__name__
    cause = ("Worker observation" if code == "remote.observation_invalid" else
             "Worker connection" if code == "remote.connection_unavailable"
             or code in _FLY_OBSERVATION_TRANSIENT else "Core storage")
    now = time.time()
    with service.graph.transaction():
        prior = latest(service, run)
        if prior.get("status") == "exhausted":
            return False
        waiting = prior.get("status") == "waiting"
        started = prior["started_at"] if waiting else now
        count = prior["attempt"] + 1 if waiting else 1
        exhausted = now - started >= WINDOW_SECONDS
        service._event(run.id, KIND, {
            "status": "exhausted" if exhausted else "waiting",
            "message": (f"{cause} unavailable; operator attention required." if exhausted else
                        f"{cause} unavailable. Retrying observation without restarting execution."),
            "stage": stage, "code": code, "started_at": started,
            "attempt": count, "next_at": min(started + WINDOW_SECONDS,
                now + DELAYS[min(count - 1, len(DELAYS) - 1)]),
        })
    return not exhausted


def recovered(service, run):
    if latest(service, run).get("status") in {"waiting", "exhausted"}:
        service._event(run.id, KIND, {"status": "recovered"})
