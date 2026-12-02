"""Worker plane: dispatch, execution driving, and pipeline recovery.

RUNTIME-1 (2026-07-29). One Python process used to carry the HTTP API,
synchronous planning turns, the Driver loop, interrupted-pipeline observation,
and every in-band verification and review thread. Any busy subsystem starved
all the others through the shared GIL and shared cores: a hot projection
loop or a fat JSON response took the phone API down, and a retry blocked
HTTP threads for minutes. Splitting the planes makes that starvation
class structurally impossible instead of merely tuned away.

The split is deliberately conservative:

- The worker owns what ``serve()`` used to start as background threads:
  startup engine canaries, reconcile, queued dispatch, interrupted-pipeline
  observation, and the Driver poll loop. Nothing here is new authority —
  the graph, workflow reducer, and workflow-effect outbox already
  serialize multi-process writers (owner fences, leases, versioned
  transitions), so a worker beside a serve is safe by construction.
- serve keeps HTTP, planning Jobs, the brain, and backups, and it
  supervises the worker as a child process. Deploys keep restarting one
  thing: serve; the worker's lifecycle rides on it.
- Admission stays fail-closed: serve only reports engines admissible
  after this worker's durable heartbeat says the startup canary cycle
  finished. A missing or stale heartbeat reads as "not ready", never as
  "assume healthy".

The worker plane is unconditional: serve() always spawns the supervised
worker child, and the retired single-process path no longer exists.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import signal
import tempfile
import threading
import time
from pathlib import Path

LOG = logging.getLogger(__name__)

HEARTBEAT_FILENAME = "worker-heartbeat.json"
# A worker heartbeat older than this is treated as absent. The worker
# refreshes every heartbeat_interval (default 15s), so three missed
# beats mean the process is gone or wedged — fail closed either way.
HEARTBEAT_FRESH_SECONDS = 90.0


def heartbeat_path(state_root: Path) -> Path:
    return Path(state_root) / HEARTBEAT_FILENAME


def write_heartbeat(
    state_root: Path, *, canaries_ready: bool,
    verifying_reviewing: list[str] | tuple[str, ...] = (),
    pid: int | None = None, now: float | None = None,
    worker_started_at: float | None = None,
    projects: list[str] | None = None,
    startup_complete: bool | None = None, startup: dict | None = None,
    pipeline_recovery: dict | None = None,
    follow_through: dict | None = None,
    driver_last_tick_at: float | None = None, active_build_count: int | None = None,
) -> dict:
    """Atomically publish this worker's liveness and canary barrier state."""
    observed_at = float(time.time() if now is None else now)
    payload = {
        "schema": "agentos.worker-heartbeat.v1",
        "pid": int(os.getpid() if pid is None else pid),
        "at": observed_at,
        "worker_started_at": float(
            observed_at if worker_started_at is None else worker_started_at),
        "canaries_ready": bool(canaries_ready),
        "verifying_reviewing": list(verifying_reviewing),
        "driver_last_tick_at": driver_last_tick_at,
        "active_build_count": active_build_count,
    }
    if projects is not None:
        payload['projects'] = projects
    if startup_complete is not None:
        payload['startup_complete'] = startup_complete is True
    if startup is not None:
        payload['startup'] = startup
    if pipeline_recovery is not None:
        payload['pipeline_recovery'] = pipeline_recovery
    if follow_through is not None:
        payload['follow_through'] = follow_through
    target = heartbeat_path(state_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(
        dir=target.parent.as_posix(), prefix=".worker-heartbeat-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return payload


def read_heartbeat(
    state_root: Path, *, now: float | None = None,
    fresh_seconds: float = HEARTBEAT_FRESH_SECONDS,
) -> dict | None:
    """Return a fresh heartbeat or None; malformed and stale both read as
    absent because admission must fail closed on them."""
    target = heartbeat_path(state_root)
    try:
        payload = json.loads(target.read_text())
    except (OSError, ValueError):
        return None
    if payload.get("schema") != "agentos.worker-heartbeat.v1":
        return None
    at = payload.get("at")
    if not isinstance(at, (int, float)):
        return None
    clock = float(time.time() if now is None else now)
    if clock - float(at) > fresh_seconds:
        return None
    return payload


def heartbeat_ready(payload) -> bool:
    """Legacy canary-only records cannot prove the new startup barrier."""
    return bool(isinstance(payload, dict) and payload.get('canaries_ready') is True
                and payload.get('startup_complete') is True)


def startup_in_progress(state_root, *, now: float | None = None) -> dict | None:
    """The live worker's startup state while its barrier is still closed.

    ``None`` once startup is complete, when no fresh heartbeat exists, or for
    a legacy record that never reports the barrier: a caller must not wait
    on a worker that is absent or cannot say.
    """
    beat = read_heartbeat(state_root, now=now)
    if beat is None or beat.get('startup_complete') is not False:
        return None
    startup = beat.get('startup')
    return dict(startup) if isinstance(startup, dict) else {}


def machine_started_at() -> float | None:
    """Kernel boot time: on a Fly Machine, when the Machine started."""
    try:
        for line in Path('/proc/stat').read_text().splitlines():
            if line.startswith('btime '):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _phase_states(record) -> list[dict]:
    if not isinstance(record, dict):
        return []
    projects = record.get('projects')
    rows = projects.values() if isinstance(projects, dict) else [record]
    return [row for row in rows if isinstance(row, dict)]


def _longest(states) -> dict:
    longest = {}
    for state in states:
        for phase, seconds in (state.get('durations') or {}).items():
            if isinstance(seconds, (int, float)):
                longest[phase] = max(seconds, longest.get(phase, 0.0))
    return longest


def worker_startup_report(service) -> dict | None:
    """The live worker's last startup barrier, for the readiness answer."""
    state_root = getattr(service, "state_root", None)
    if not isinstance(state_root, (str, os.PathLike)):
        return None
    return startup_report(read_heartbeat(state_root))


def startup_report(beat) -> dict | None:
    """Per-phase startup durations from a heartbeat; the slowest project wins."""
    if not isinstance(beat, dict):
        return None
    states = _phase_states(beat.get('startup'))
    complete = beat.get('startup_complete') is True
    finished = [state.get('completed_at') for state in states]
    completed_at = (max(finished) if complete and states
                    and all(isinstance(value, (int, float)) for value in finished) else None)
    booted = [state['machine_started_at'] for state in states
              if isinstance(state.get('machine_started_at'), (int, float))]
    machine = min(booted) if booted else None
    worker = beat.get('worker_started_at')

    def since(start):
        return round(completed_at - start, 3) if completed_at is not None and isinstance(start, (int, float)) else None
    background = _phase_states(beat.get('pipeline_recovery'))
    return {"complete": complete, "worker_started_at": worker, "machine_started_at": machine,
            "completed_at": completed_at, "barrier_seconds": since(worker),
            "seconds_from_machine_start": since(machine), "phases": _longest(states),
            "background_complete": bool(background) and all(state.get('complete') is True for state in background),
            "background_phases": _longest(background)}


#: Worker parent-loss polling cadence, decoupled from heartbeat_interval so
#: promptness never trades against how often admission state is republished.
PARENT_POLL_SECONDS = 1.0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _launch_parent_pid() -> int:
    """The pid this worker should treat as its launching serve process.

    Ordinarily this is just the immediate parent (os.getppid()). But
    importing the full agentos package takes real wall-clock time, and if
    serve dies during that window this process is reparented (typically to
    pid 1) before a single line of run_worker() executes — self-observing
    getppid() at that point would silently adopt the reaper as "the
    parent" and never notice it is orphaned. The worker supervisor
    (server.py's _WorkerSupervisor) launches this process as a plain
    child of serve with no new session, and serve itself always runs as
    its own process-group leader (deploy.py starts it with
    start_new_session=True) — so this process's group id equals serve's
    pid for the whole life of the group, immune to reparenting. That
    fallback triggers only when getppid() already reads 1, so a worker
    launched by hand in an interactive shell — whose job control gives it
    a fresh, self-owned process group even though its real parent is very
    much alive — is unaffected.
    """
    ppid = os.getppid()
    if ppid != 1:
        return ppid
    group_pid = os.getpgrp()
    return group_pid if group_pid != 1 else ppid


def _parent_lost(expected_parent: int) -> bool:
    """True once the process that launched this worker is gone: either our
    immediate parent has moved off it (reparenting) or the expected pid
    itself is no longer alive."""
    return os.getppid() != expected_parent or not _pid_alive(expected_parent)


def _register_thread_dump(state_root):
    """Use serve's append-only SIGUSR1 log, only for a real state root."""
    dump_file = None
    try:
        root = Path(state_root)
        if root.is_absolute():
            log = root / "logs" / "thread-dumps.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            dump_file = log.open("a")
            faulthandler.register(signal.SIGUSR1, file=dump_file, all_threads=True, chain=False)
            return dump_file
    except (OSError, ValueError, AttributeError, TypeError):
        if dump_file is not None:
            dump_file.close()
    return None


def run_worker(
    service, *, heartbeat_interval: float = 15.0,
    stop_event: threading.Event | None = None,
    parent_watch: bool = True,
    parent_poll_seconds: float = PARENT_POLL_SECONDS,
) -> None:
    from .storage.worker_projects import run_projects
    dump_file = _register_thread_dump(service.state_root)
    try:
        return run_projects(service, _run_worker, heartbeat_interval=heartbeat_interval,
            stop_event=stop_event, parent_watch=parent_watch, parent_poll_seconds=parent_poll_seconds)
    finally:
        if dump_file is not None:
            faulthandler.unregister(signal.SIGUSR1)
            dump_file.close()


class _StartupStopped(Exception):
    """The owner stop or parent-loss fence interrupted startup."""


class _Startup:
    """Retry only the current idempotent phase, with independent liveness."""

    def __init__(self, publish, stop, interval):
        self.publish, self.stop, self.interval = publish, stop, interval
        self.lock, self.finished = threading.Lock(), threading.Event()
        self.canaries_ready, self.complete, self.error = False, False, None
        self.started = time.monotonic()
        # Wall-clock phase durations stay in the heartbeat after completion,
        # so each release's barrier can be read back (hot-restart step 5).
        self.state = {"phase": "canaries", "status": "running", "attempt": 0,
                      "completed_phases": [], "started_at": time.time(),
                      "machine_started_at": machine_started_at(), "durations": {}}
        self.thread = threading.Thread(target=self._observe, name="startup-heartbeat", daemon=True)

    def snapshot(self):
        with self.lock:
            return {**self.state, "completed_phases": list(self.state["completed_phases"]),
                    "durations": dict(self.state["durations"])}

    def pulse(self):
        with self.lock:
            state = {**self.state, "completed_phases": list(self.state["completed_phases"]),
                     "durations": dict(self.state["durations"])}
            ready, complete = self.canaries_ready, self.complete
            self.publish(canaries_ready=ready, startup_complete=complete, startup=state)

    def _observe(self):
        while not self.finished.wait(self.interval):
            if self.stop.is_set():
                return
            try:
                self.pulse()
            except BaseException as exc:
                self.error = exc
                self.stop.set()
                return

    def _check(self):
        if self.error is not None:
            raise self.error
        if self.stop.is_set():
            raise _StartupStopped()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.finished.set()
        self.thread.join()
        if self.error is not None:
            raise self.error

    def call(self, phase, operation, *, retry=True):
        from .storage.database import commit_order_busy
        began = time.monotonic()
        with self.lock:
            self.state.update(phase=phase, status="running", attempt=0)
        while True:
            self._check()
            with self.lock:
                self.state["attempt"] += 1
                attempt = self.state["attempt"]
                self.state["status"] = "running"
            self.pulse()
            try:
                result = operation()
            except Exception as exc:
                allowed = retry(exc) if callable(retry) else retry
                read_timeout = (phase == "reconcile" and getattr(
                    exc, "agentos_launch_reconciliation_read_timeout", False) is True)
                # Background pipeline recovery waits out a core release; a
                # deferred attempt committed no claim, so a retry replays nothing.
                release = (phase == "pipelines" and getattr(
                    exc, "code", None) == "retry_pipeline.core_release_pending")
                if not allowed or not (commit_order_busy(exc) or read_timeout or release):
                    raise
                with self.lock:
                    self.state["status"] = "waiting_for_core_release" if release else "waiting_for_database"
                self.pulse()
                self.stop.wait(min(5.0, self.interval * attempt))
                continue
            with self.lock:
                self.state["completed_phases"].append(phase)
                self.state["durations"][phase] = round(time.monotonic() - began, 3)
            self._check()
            return result

    def finish(self):
        self._check()
        with self.lock:
            self.complete = True
            self.state.update(phase="complete", status="complete", completed_at=time.time(),
                              total_seconds=round(time.monotonic() - self.started, 3))
        self.pulse()


def _cohort_watchdog(service, findings, stop, interval):
    if not isinstance(findings, list) or not any(
            item.get("action") == "best_of_n_cohort_owner_alive" for item in findings):
        return None

    def reconcile_deferred_cohorts():
        while not stop.wait(interval):
            try:
                remaining = service._reconcile_orphaned_cohorts()
            except Exception:
                continue
            if not any(item.get("action") == "best_of_n_cohort_owner_alive" for item in remaining):
                return

    thread = threading.Thread(target=reconcile_deferred_cohorts,
                              daemon=True, name="best-of-n-handoff-watchdog")
    thread.start()
    return thread


def _pipeline_watchdog(service, stop, interval, observed, errors):
    """Recovery may run long verification; it stays outside startup readiness.

    Historical Idea settlement runs here too. It repairs Idea lifecycles and
    gates no dispatch, but on the core it took 7-9 minutes of every startup
    barrier (2026-10-15 measurement, hot-restart plan step 5).
    """
    def publish(**fields):
        observed[0] = {**fields['startup'], 'complete': fields['startup_complete']}

    def drive():
        recovery = _Startup(publish, stop, interval)
        try:
            recovery.call('pipelines', service.observe_orphaned_pipelines)
            recovery.call('idea_settlements', service._reconcile_idea_settlements)
            recovery.finish()
        except _StartupStopped:
            return
        except BaseException as exc:
            observed[0] = {**observed[0], 'status': 'failed', 'complete': False}
            errors.append(exc)
            stop.set()

    thread = threading.Thread(target=drive, daemon=True, name='pipeline-watchdog')
    thread.start()
    return thread


def _driver_health(service, driver) -> dict:
    """A stand-in Driver without a numeric tick publishes none."""
    from .storage.worker_projects import active_build_count
    tick = driver.driver_tick_at()
    if isinstance(tick, bool) or not isinstance(tick, (int, float)):
        return {}
    return {'driver_last_tick_at': float(tick), 'active_build_count': active_build_count(service)}


def _tick_activity(activity, label="activity") -> None:
    """One activity-log pass per heartbeat; a failure is logged, never fatal.

    The log is a projection: a missed pass is read again from the stored
    position on the next heartbeat, so nothing here may stop the worker.
    """
    if activity is None:
        return
    try:
        activity.tick()
    except Exception:
        LOG.exception('Progress %s tick failed; the next heartbeat resumes from the stored position', label)


def _run_worker(
    service, *, heartbeat_interval=15.0, stop_event=None,
    parent_watch=True, parent_poll_seconds=PARENT_POLL_SECONDS,
    heartbeat=None, canaries=None, incarnation=None,
) -> None:
    """Complete startup in order; only commit-order contention retries a phase."""
    from .server import Driver

    stop = stop_event or threading.Event()
    heartbeat_lock = threading.Lock()
    pipeline_state, pipeline_errors = [{'status': 'not_started', 'complete': False}], []
    worker_started_at, previous_worker_heartbeat = incarnation or (
        time.time(), read_heartbeat(service.state_root))
    service.worker_started_at = worker_started_at
    service.previous_worker_heartbeat = previous_worker_heartbeat
    # Startup reconcile leaves interrupted pipelines to _pipeline_watchdog,
    # outside the readiness barrier, where a core release can defer them.
    service.background_pipeline_recovery = True

    def publish_heartbeat(**kwargs) -> dict:
        from .storage.performance import schedule as schedule_performance
        schedule_performance(getattr(service, 'graph', None), 'worker')
        # Parent loss cannot race a partially published heartbeat.
        with heartbeat_lock:
            if stop.is_set():
                return {}
            kwargs['pipeline_recovery'] = pipeline_state[0]
            if driver is not None:
                kwargs.update(_driver_health(service, driver))
            if continuation is not None:
                kwargs['follow_through'] = continuation.status()
            if heartbeat is not None:
                return heartbeat(**kwargs)
            return write_heartbeat(service.state_root, worker_started_at=worker_started_at, **kwargs)

    launch_parent = _launch_parent_pid()
    parent_watcher = cohort_watchdog = pipeline_watchdog = driver = continuation = activity = summaries = None
    if parent_watch:
        def watch_parent() -> None:
            while not stop.wait(parent_poll_seconds):
                if _parent_lost(launch_parent):
                    with heartbeat_lock:
                        stop.set()
                    return

        parent_watcher = threading.Thread(target=watch_parent, daemon=True, name="parent-watchdog")
        parent_watcher.start()

    service.startup_canaries_ready = False
    try:
        with _Startup(publish_heartbeat, stop, heartbeat_interval) as startup:
            startup.call("canaries", (lambda: canaries(service)) if canaries is not None
                         else service.run_startup_canaries,
                         retry=lambda exc: getattr(exc, 'agentos_canary_sync_busy', False) is True)
            startup.canaries_ready = bool(service.startup_canaries_ready)
            findings = startup.call("reconcile", service.reconcile)
            cohort_watchdog = _cohort_watchdog(service, findings, stop, heartbeat_interval)
            startup.call("dispatch", service.dispatch_queued)
            startup.call("recover_failures", service.recover_restart_failures)
            pipeline_watchdog = startup.call("pipeline_recovery_started", lambda:
                _pipeline_watchdog(service, stop, heartbeat_interval, pipeline_state, pipeline_errors))
            startup.call("retire_recovery", service.retire_stale_recovery_decisions)
            starting_driver = Driver(service)
            starting_driver.record_driver_thread_start()
            starting_driver.start()
            driver = starting_driver
            startup.finish()
        from .follow_through import start as start_follow_through
        continuation = start_follow_through(service)
        from .heap_report import apply_gc_posture
        apply_gc_posture()
        from .progress_activity import ActivityTailer
        activity = ActivityTailer.for_service(service)
        from .project_plan import SummaryTailer
        summaries = SummaryTailer.for_service(service)
        from .storage.worker_projects import pipeline_rows
        in_flight = []
        while not stop.wait(heartbeat_interval):
            if continuation is not None:
                continuation.tick()
            _tick_activity(activity)
            _tick_activity(summaries, "project summaries")
            try:
                in_flight = pipeline_rows(service)
            except Exception:
                # Only the heartbeat's in-flight list reads this. A statement
                # timeout here once stopped the whole worker (2026-11-14).
                LOG.exception("In-flight pipeline read failed; the heartbeat keeps the last list")
            publish_heartbeat(canaries_ready=startup.canaries_ready, startup_complete=True,
                startup=startup.snapshot(), verifying_reviewing=[row["mission_id"] for row in in_flight])
        if pipeline_errors:
            raise pipeline_errors[0]
    except _StartupStopped:
        if pipeline_errors:
            raise pipeline_errors[0]
        return
    finally:
        stop.set()
        if continuation is not None:
            continuation.close()
        if activity is not None:
            activity.close()
        if summaries is not None:
            summaries.close()
        if driver is not None:
            driver.stop()
            driver.join()
        if parent_watcher is not None:
            parent_watcher.join(timeout=parent_poll_seconds + 1.0)
        if cohort_watchdog is not None:
            cohort_watchdog.join(timeout=heartbeat_interval + 1.0)
        if heartbeat is not None and pipeline_watchdog is not None:
            pipeline_watchdog.join()
