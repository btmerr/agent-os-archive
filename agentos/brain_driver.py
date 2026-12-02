"""Progress-driven resident scheduling for Operator Brain."""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager

from .storage.database import budgeted


@contextmanager
def phase(brain, name):
    """Observe only this resident driver's thread; diagnostics cannot stop work."""
    driver = threading.current_thread()
    if not isinstance(driver, BrainDriver) or driver.brain is not brain:
        yield
        return
    token, completed = None, False
    try:
        token = driver._phase_start(name)
    except Exception:
        driver._phase_fault()
    try:
        yield
        completed = True
    finally:
        if token is not None:
            try:
                driver._phase_finish(token, completed)
            except Exception:
                driver._phase_fault()


def turn_phase_timing(brain):
    """Snapshot finished phases only on this Brain's resident driver thread."""
    driver = threading.current_thread()
    if not isinstance(driver, BrainDriver) or driver.brain is not brain:
        return None
    with driver._lock:
        return {name: dict(row) for name, row in driver._turn_phase_timing.items()}


def prepare_operator_driver(operator, driver) -> bool:
    """Restore durable progress and report whether startup must run now."""
    try:
        checkpoint = operator.continuation()
        if (checkpoint is not None
                and checkpoint.get("status") == "settled"
                and checkpoint.get("to_progress_digest")):
            driver.prime_progress(str(checkpoint["to_progress_digest"]))
        goal = operator.standing_intent()
        if goal is None or goal.get("status") != "active":
            return False
        from .brain_tools import answered_authorizations
        if answered_authorizations(operator, operator._pending_authorizations()):
            return True
        if operator._pending_conversation() is not None:
            return True
        state, _world_digest = operator.sense()
        current = operator.progress_digest(state)
        # A settled failure is worth one fresh look per generation: a
        # restart usually means new code (the deploy that fixed the
        # failure), and a failed effect changes no progress key, so
        # without this the Brain idled on a queued owner idea after the
        # repair went live (chain test, 2026-09-07).
        return bool(
            checkpoint is None
            or checkpoint.get("status") == "pending"
            or checkpoint.get("result_status") == "failure"
            or checkpoint.get("to_progress_digest") != current)
    except Exception:
        # Keep both roles available.  The immediate normal turn records the
        # projection fault instead of taking the whole Brain runtime offline.
        return True


def after_owner_message(runtime, driver, role: str, recorded: dict) -> dict:
    """Wake the addressed role's driver or, after a /repo command that moved
    the Brain, rebuild both roles at the new root. Returns the accepted
    message response. A /repo that names the current root changes nothing
    and must not drop the running generation."""
    # A runtime that does not drive (serve since 2026-10-07) relays wakes
    # and repository moves to the ``agentos brain`` child through the
    # state root; see agentos/brain_plane.py.
    relay = not getattr(runtime, "drive", True)
    if (recorded.get("classification") == "repository_assignment"
            and recorded.get("changed")):
        runtime.repo_root = recorded["repo_root"]
        runtime.reconfigure(force=True)
        if relay:
            from .brain_plane import request_wake
            request_wake(runtime.service.state_root, role, repo_root=runtime.repo_root)
    elif driver is not None:
        driver.wake_up()
    elif relay:
        from .brain_plane import request_wake
        request_wake(runtime.service.state_root, role)
    return {"status": "accepted", "agent_role": role, **recorded}


def close_runtime(runtime):
    """Drain generation workers before releasing project-scoped services."""
    with runtime._lock:
        drivers = [driver for driver in (runtime.assistant_driver,
            runtime.operator_driver, *runtime._retiring_drivers) if driver is not None]
        for driver in drivers:
            driver.stop()
        deadline = time.monotonic() + 5.0
        for driver in drivers:
            if driver.ident is not None:
                driver.join(timeout=max(0.0, deadline - time.monotonic()))
        if any(driver.is_alive() for driver in drivers):
            from .errors import ServiceError
            raise ServiceError('brain.shutdown_in_flight')
        runtime.assistant_driver = runtime.operator_driver = None
        runtime._retiring_drivers = []
        from .brain_browser import retire
        for brain in (runtime.assistant, runtime.operator):
            if brain is not None:
                retire(brain)
        from .storage.brain_binding import close
        close(runtime)


class BrainDriver(threading.Thread):
    """Run one Brain turn for each new progress state that needs judgment.

    A wake, the first observation, a retry and any change that
    ``brain_progress.judgment_reasons`` names run a model turn. A routine
    change is settled in code: a settled continuation checkpoint and a status
    brief rendered from the sensed facts.
    """

    #: A failed turn is retried after this delay, doubled per consecutive
    #: failure up to the cap. A failure never marks its progress state as
    #: handled until the retry limit is reached; then the board shows a
    #: typed reason and the driver waits for new progress or a wake.
    RETRY_BASE_SECONDS = 30.0
    RETRY_CAP_SECONDS = 900.0
    RETRY_LIMIT = 5

    def __init__(self, brain, interval: float | None = None, *,
                 monitor: bool = True, startup_check=None) -> None:
        # Named so a thread dump reads brain-driver-operator, not Thread-3.
        super().__init__(daemon=True, name=f"brain-driver-{getattr(brain, 'role', 'brain')}")
        self.brain = brain
        #: Runs once on this thread before the loop; a true result wakes the
        #: driver. Serve start must not run the Brain's first sense on the
        #: main thread: with a standing Goal active that projection took
        #: longer than the deploy's 180 s port-bind deadline and the new
        #: service was killed and rolled back (2026-09-15).
        self.startup_check = startup_check
        if interval is None:
            from .policy import get_float
            interval = get_float("brain.driver_interval_seconds")
        self.interval = interval
        self.monitor = monitor
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._phase_stack = []
        self._phase_history = deque(maxlen=32)
        self._turn_phase_timing = {}
        self._phase_failed = False
        self._wake_generation = 0
        self._handled_wake_generation = 0
        self._last: dict = {
            "status": "starting" if monitor else "idle",
            "report": (
                "Waiting for first observation."
                if monitor else "Ready for a question."
            ),
            "at": self._timestamp(),
        }
        self._last_digest: str | None = None
        self.retry_base_seconds = self.RETRY_BASE_SECONDS
        self.retry_cap_seconds = self.RETRY_CAP_SECONDS
        self.retry_limit = self.RETRY_LIMIT
        self._failures = 0
        self._retry_at = 0.0
        self._last_pass: dict | None = None
        #: Goal status rendered from the latest sensed facts, and the facts
        #: of the last handled progress state for judging the next change.
        self._brief: dict | None = None
        self._baseline: dict | None = None
        self._pending_baseline: dict | None = None

    @staticmethod
    def _timestamp() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _record(self, value: dict) -> None:
        with self._lock:
            self._last = dict(value)

    def wake_up(self) -> None:
        now = self._timestamp()
        with self._lock:
            self._wake_generation += 1
            if self._last.get("status") not in {"sensing", "working"}:
                self._last = {
                    "status": "sensing",
                    "report": "A state change arrived. Checking what changed.",
                    "started_at": now, "at": now,
                }
        self._wake.set()

    def last(self) -> dict:
        with self._lock:
            result = dict(self._last)
            if self._last_pass is not None:
                result['progress_pass'] = dict(self._last_pass)
            if self._brief is not None:
                result['status_brief'] = dict(self._brief)
            if self._phase_stack or self._phase_history or self._phase_failed:
                result['phase_timing'] = {
                    'current': ({'phase': self._phase_stack[-1][0],
                        'elapsed_ms': round((time.monotonic() - self._phase_stack[-1][1]) * 1000, 3),
                        'path': [entry[0] for entry in self._phase_stack]}
                        if self._phase_stack else None),
                    'recent': [dict(row) for row in self._phase_history],
                    'error': 'phase_observation_failed' if self._phase_failed else None,
                }
            return result

    def _phase_start(self, name):
        with self._lock:
            if name == 'driver.turn':
                self._turn_phase_timing = {}
            token = (name, time.monotonic(), object())
            self._phase_stack.append(token)
            return token

    def _phase_finish(self, token, completed):
        with self._lock:
            self._phase_stack.remove(token)
            elapsed_ms = round((time.monotonic() - token[1]) * 1000, 3)
            self._phase_history.append({'phase': token[0],
                'elapsed_ms': elapsed_ms,
                'outcome': 'completed' if completed else 'raised'})
            self._accumulate_phase(token[0], elapsed_ms)

    def _accumulate_phase(self, name, elapsed_ms):
        if name not in self._turn_phase_timing and len(self._turn_phase_timing) >= 64:
            return
        row = self._turn_phase_timing.setdefault(name,
            {'count': 0, 'total_ms': 0, 'max_ms': 0})
        row['count'] += 1
        row['total_ms'] = round(row['total_ms'] + elapsed_ms, 3)
        row['max_ms'] = max(row['max_ms'], elapsed_ms)

    def _phase_fault(self):
        with self._lock:
            self._phase_stack.clear()
            self._phase_failed = True

    def prime_progress(self, digest: str) -> None:
        """Restore one settled durable progress checkpoint before start."""
        if not isinstance(digest, str) or not digest:
            raise ValueError("brain progress digest is required")
        with self._lock:
            if self.ident is not None:
                raise RuntimeError("brain driver already started")
            self._last_digest = digest
            self._last = {
                "status": "idle",
                "report": "The latest durable observation is current.",
                "at": self._timestamp(),
            }

    def _wait_for_wake(self) -> bool:
        with self._lock:
            woke = self._wake_generation != self._handled_wake_generation
        if not woke:
            self._wake.wait(self.interval)
        with self._lock:
            if self._wake_generation != self._handled_wake_generation:
                woke = True
                self._handled_wake_generation = self._wake_generation
        self._wake.clear()
        return woke

    def run(self) -> None:
        if self.startup_check is not None and not self._stop_event.is_set():
            try:
                with phase(self.brain, 'driver.startup'):
                    wake = bool(self.startup_check())
            except Exception as exc:
                from .brain_progress import _log_failure
                _log_failure("brain.driver_startup_failed", exc)
                wake = True
            if wake:
                self.wake_up()
        while not self._stop_event.is_set():
            woke = self._wait_for_wake()
            if self._stop_event.is_set():
                return
            if not woke and not self.monitor:
                continue
            self._tick(woke)

    def _tick(self, woke: bool) -> None:
        """Sense, run the mechanical pass, and run a model turn only for judgment."""
        digest = None
        try:
            # A Brain turn is a job, not a request: its native
            # transactions may wait for the commit-order lock.
            with budgeted("job"):
                self._reconcile_run_leases()
                with phase(self.brain, 'driver.sense'):
                    state, world_digest = self.brain.sense()
                with phase(self.brain, 'driver.progress'):
                    digest = self.brain.progress_digest(state)
                # Mechanical progress runs before the model turn and on
                # ticks the turn is suppressed or backing off.
                with phase(self.brain, 'driver.progress_pass'):
                    summary = self._progress_pass(state, world_digest)
                if summary is not None and any(
                        row.get("status") not in {"skipped", None}
                        for row in summary.get("actions") or []):
                    with phase(self.brain, 'driver.sense'):
                        state, world_digest = self.brain.sense()
                    with phase(self.brain, 'driver.progress'):
                        digest = self.brain.progress_digest(state)
                self._observe_status(state, summary, digest)
                if not woke and self._failures:
                    if time.monotonic() < self._retry_at:
                        return
                elif not woke and digest == self._last_digest:
                    self._keep_baseline(state, summary, digest)
                    return
                reasons = (["wake"] if woke else ["turn_retry"] if self._failures
                           else self._judgment(state, summary, digest))
                if not reasons:
                    self._settle_routine(digest)
                    return
                started_at = self._timestamp()
                self._record({
                    "status": "working",
                    "report": "Working through the latest Agent OS state.",
                    "started_at": started_at, "at": started_at,
                })
                with phase(self.brain, 'driver.turn'):
                    result = self.brain.run_progress_turn(
                        observed_progress=digest)
            if self._stop_event.is_set():
                return
            continue_pending = bool(result.pop("_continue", False))
            retry_digest = result.pop("_retry_digest", digest)
            progress = result.get("progress") or {}
            self._last_digest = (
                retry_digest if retry_digest is None
                else str(progress.get("after") or retry_digest))
            self._failures = 0
            self._record({**result, "judgment": {"model_turn": True, "reasons": reasons},
                          "started_at": started_at, "at": self._timestamp()})
            if continue_pending:
                self.wake_up()
        except Exception as exc:
            self._record_failure(exc, digest)

    def _reconcile_run_leases(self) -> None:
        """Let a Fly host go once a run this process launched has left it."""
        try:
            from .runner.fly_exec import reconcile_run_leases
            with phase(self.brain, 'driver.run_leases'):
                reconcile_run_leases(self.brain.service)
        except Exception as exc:
            from .brain_progress import _log_failure
            _log_failure("brain.run_lease_reconcile_failed", exc)

    def _progress_pass(self, state, world_digest) -> dict | None:
        """Run the deterministic pass and keep its summary for status."""
        from .brain_progress import run_pass
        summary = run_pass(self.brain, state, world_digest)
        if summary is None:
            return None
        with self._lock:
            self._last_pass = {**summary, "at": self._timestamp()}
        return summary

    def _pass_ran(self, summary) -> bool:
        from .brain_progress import PASS_RAN
        return summary is not None and summary.get("status") in PASS_RAN

    def _observe_status(self, state, summary, digest) -> None:
        """Render goal status from the sensed facts; a fault never stops work."""
        if not self._pass_ran(summary):
            return
        from .brain_progress import _log_failure, status_brief
        try:
            brief = status_brief(state, summary, digest=digest, at=self._timestamp())
        except Exception as exc:
            _log_failure("brain.driver_status_failed", exc)
            return
        with self._lock:
            self._brief = brief

    def _keep_baseline(self, state, summary, digest) -> None:
        """Remember the facts of the handled progress state for one comparison."""
        if not self._pass_ran(summary) or (
                self._baseline is not None and self._baseline["digest"] == digest):
            return
        from .brain_progress import _log_failure, progress_facts
        try:
            self._baseline = {"digest": digest, "facts": progress_facts(self.brain, state)}
        except Exception as exc:
            _log_failure("brain.driver_baseline_failed", exc)

    def _judgment(self, state, summary, digest) -> list[str]:
        """Why this state change needs a model turn; empty when code settles it."""
        from .brain_progress import _log_failure, _safe_code, judgment_reasons, progress_facts
        if not self._pass_ran(summary):
            reason = (summary or {}).get("reason") or (summary or {}).get("status")
            return ["pass_" + (_safe_code(reason) or "not_run")]
        baseline = self._baseline
        if baseline is None or baseline["digest"] != self._last_digest:
            return ["no_prior_observation"]
        try:
            facts = progress_facts(self.brain, state)
            reasons = judgment_reasons(self.brain, baseline["facts"], facts, summary)
        except Exception as exc:
            _log_failure("brain.driver_judgment_failed", exc)
            return ["judgment_check_failed"]
        if not reasons:
            self._pending_baseline = {"digest": digest, "facts": facts}
        return reasons

    def _settle_routine(self, digest) -> None:
        """Settle a routine change in code: durable checkpoint, then status."""
        from .brain_progress import settle_routine
        before = self._last_digest
        settle_routine(self.brain, before=before, after=digest)
        self._last_digest = digest
        self._baseline, self._pending_baseline = self._pending_baseline, None
        with self._lock:
            report = (self._brief or {}).get("report") or "A routine state change was settled."
        self._record({
            "status": "idle", "report": report,
            "judgment": {"model_turn": False, "reasons": []},
            "progress": {"before": before, "after": digest, "changed": True,
                         "continuation": "settled", "reason": "routine_state_change"},
            "at": self._timestamp()})

    def _record_failure(self, exc: Exception, digest: str | None) -> None:
        """Back off a failed turn instead of treating its state as handled.

        The status and the log carry a stable code, the exception type and
        code locations; never the exception's message, which can hold SQL,
        paths or credentials.
        """
        from .brain_progress import _log_failure, failure_locations
        self._failures += 1
        failures = self._failures
        delay = min(self.retry_cap_seconds,
                    self.retry_base_seconds * 2 ** (failures - 1))
        exhausted = failures >= self.retry_limit
        if exhausted and digest is not None:
            # Stop retrying this exact state; new progress or a wake runs
            # the turn again.
            self._last_digest = digest
            self._failures = 0
        self._retry_at = time.monotonic() + delay
        code = "brain.driver_retry_exhausted" if exhausted else "brain.driver_turn_failed"
        _log_failure(code, exc)
        self._record({
            "status": "error", "code": code,
            "report": ("The Brain turn failed repeatedly; it waits for new progress or a wake."
                       if exhausted else "The Brain turn failed; it will be retried."),
            "error_type": type(exc).__name__,
            "location": failure_locations(exc, limit=1),
            "reason": "turn_retry_exhausted" if exhausted else "turn_retry_scheduled",
            "failures": failures,
            **({} if exhausted and digest is not None
               else {"retry_in_seconds": round(delay, 3)}),
            "at": self._timestamp()})

    def stop(self) -> None:
        retire_generation = getattr(self.brain, "retire_generation", None)
        if callable(retire_generation):
            retire_generation()
        self._stop_event.set()
        self._wake.set()
