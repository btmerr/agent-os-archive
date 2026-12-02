"""Brain plane: the resident Brain drivers in their own supervised child.

Until 2026-10-07 the two ``BrainDriver`` threads ran inside the serve
process. A Brain turn hydrates most of the graph, and a full garbage
collection over that heap held the GIL for every HTTP thread (two freezes in
17 hours). ``python -m agentos brain`` now runs the drivers in a child that
serve spawns and supervises next to the worker. Every Brain HTTP route stays
in serve: its ``BrainRuntime`` keeps both ``OperatorBrain`` roles for reads
and message recording, but starts no driver (``drive=False``).

The two processes share two small files under the state root:

* ``brain-heartbeat.json`` (written here every ``heartbeat_interval``):
  each role's last driver state, so the dashboard still reports Brain
  liveness from serve.
* ``brain-wake.json`` (written by serve): one wake generation per role and
  the current repository root, so an owner message or a ``/repo`` command
  still wakes or rebinds the drivers immediately.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import traceback
from pathlib import Path

HEARTBEAT_FILENAME = "brain-heartbeat.json"
HEARTBEAT_SCHEMA = "agentos.brain-heartbeat.v1"
HEARTBEAT_FRESH_SECONDS = 30.0
WAKE_FILENAME = "brain-wake.json"
WAKE_SCHEMA = "agentos.brain-wake.v1"
ROLES = ("assistant", "operator")
ORIGIN_ENV = "AGENTOS_SERVE_ORIGIN"

_WAKE_LOCK = threading.Lock()


def heartbeat_path(state_root) -> Path:
    return Path(state_root) / HEARTBEAT_FILENAME


def wake_path(state_root) -> Path:
    return Path(state_root) / WAKE_FILENAME


def _timestamp(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent.as_posix(), prefix="." + path.name + "-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_heartbeat(state_root, *, roles: dict, repo_root: str | None, error: str | None,
                    pid: int | None = None, now: float | None = None) -> dict:
    observed_at = float(time.time() if now is None else now)
    payload = {"schema": HEARTBEAT_SCHEMA, "pid": int(os.getpid() if pid is None else pid),
               "at": observed_at, "repo_root": repo_root, "error": error,
               "roles": {role: dict(value) for role, value in roles.items() if isinstance(value, dict)}}
    _write_json(heartbeat_path(state_root), payload)
    return payload


def read_heartbeat(state_root, *, now: float | None = None,
                   fresh_seconds: float = HEARTBEAT_FRESH_SECONDS) -> dict | None:
    """A fresh heartbeat, or None; stale and malformed both read as absent."""
    payload = _read_json(heartbeat_path(state_root))
    at = payload.get("at") if payload and payload.get("schema") == HEARTBEAT_SCHEMA else None
    clock = float(time.time() if now is None else now)
    fresh = isinstance(at, (int, float)) and clock - float(at) <= fresh_seconds
    return payload if fresh else None


def remote_last(state_root, role: str, *, now: float | None = None) -> dict:
    """The ``last`` driver state serve shows for a role driven in the child."""
    clock = float(time.time() if now is None else now)
    beat = read_heartbeat(state_root, now=clock)
    if beat is not None:
        last = (beat.get("roles") or {}).get(role)
        if isinstance(last, dict) and last:
            return dict(last)
        if beat.get("error"):
            return {"status": "error", "report": str(beat["error"])[:500], "at": _timestamp(clock)}
        return {"status": "starting", "report": "The Brain driver process is starting.",
                "at": _timestamp(clock)}
    stale = _read_json(heartbeat_path(state_root))
    if stale is None:
        return {"status": "starting", "report": "The Brain driver process has not reported yet.",
                "at": _timestamp(clock)}
    at = stale.get("at")
    age = int(clock - float(at)) if isinstance(at, (int, float)) else None
    return {"status": "error", "at": _timestamp(clock),
            "report": ("The Brain driver process is not reporting"
                       + (f" (last heartbeat {age} s ago)." if age is not None else "."))}


def request_wake(state_root, role: str | None, *, repo_root: str | None = None) -> dict:
    """Bump a role's wake generation and/or publish the repository root."""
    with _WAKE_LOCK:
        payload = _read_json(wake_path(state_root)) or {}
        if payload.get("schema") != WAKE_SCHEMA:
            payload = {"schema": WAKE_SCHEMA, "generations": {}, "repo_root": None}
        generations = dict(payload.get("generations") or {})
        if role in ROLES:
            generations[role] = int(generations.get(role, 0)) + 1
        payload = {"schema": WAKE_SCHEMA, "generations": generations,
                   "repo_root": repo_root if repo_root is not None else payload.get("repo_root"),
                   "at": time.time()}
        _write_json(wake_path(state_root), payload)
        return payload


def read_wake(state_root) -> dict | None:
    payload = _read_json(wake_path(state_root))
    return payload if payload is not None and payload.get("schema") == WAKE_SCHEMA else None


class WakeFollower:
    """Apply wake requests from serve to the drivers that run here."""

    def __init__(self) -> None:
        self.handled: dict[str, int] = {}
        self.primed = False

    def apply(self, runtime, wake: dict | None) -> list[str]:
        generations = (wake or {}).get("generations") or {}
        if not self.primed:
            # Requests older than this process already produced a turn or
            # were lost with the previous generation; the startup check
            # covers the backlog. Only new generations wake drivers.
            self.handled = {role: int(generations.get(role, 0)) for role in ROLES}
            self.primed = True
        if wake is None:
            return []
        applied: list[str] = []
        repo_root = wake.get("repo_root")
        if isinstance(repo_root, str) and repo_root and repo_root != runtime.repo_root:
            runtime.repo_root = repo_root
            runtime.reconfigure(force=True)
            applied.append("repo_root")
        for role in ROLES:
            generation = int(generations.get(role, 0))
            if generation > self.handled.get(role, 0):
                if runtime.wake_up(role):
                    self.handled[role] = generation
                    applied.append(role)
        return applied


def driver_states(runtime) -> dict:
    states = {}
    for role in ROLES:
        driver = getattr(runtime, f"{role}_driver", None)
        if driver is not None:
            try:
                states[role] = driver.last()
            except Exception as exc:
                states[role] = {"status": "error", "report": str(exc)[:500], "at": _timestamp()}
    return states


def build_runtime(service):
    """The driving BrainRuntime plus its own browser install; returns (runtime, close)."""
    from .oracle.jobs import Jobs
    from .server import BrainRuntime, make_handler
    jobs = Jobs(service)
    from .storage.brain_binding import resident_repo_root
    runtime = BrainRuntime(service, jobs, resident_repo_root(service), drive=True)
    origin = os.environ.get(ORIGIN_ENV)
    if origin:
        # Brain browser actions dispatch through a request handler in this
        # process; the headless browser itself talks to serve at ``origin``.
        # A failed install leaves the Brain running without browser tools
        # (they then report browser.runtime_unavailable) rather than idle.
        try:
            from .brain_browser import install_runtime
            from .storage.runtime import http_authority
            handler = make_handler(service, jobs, ts_identity=None, brain_runtime=runtime,
                                   _build_identity=runtime.served_build, **http_authority(service.graph))
            install_runtime(runtime, handler, origin)
        except Exception:
            traceback.print_exc()

    def close() -> None:
        try:
            runtime.close()
        finally:
            jobs.close()
    return runtime, close


def run_brain(service, *, stop_event: threading.Event | None = None, parent_watch: bool = True,
              heartbeat_interval: float = 2.5, poll_seconds: float = 1.0,
              parent_poll_seconds: float | None = None, runtime_factory=build_runtime) -> None:
    """Drive the resident Brain until stopped or until the launching serve dies."""
    from .engine_health import refresh_readiness_canaries
    from .heap_report import HeapMonitor, apply_gc_posture, known_cache_sizes
    from .worker import (PARENT_POLL_SECONDS, _launch_parent_pid, _parent_lost, heartbeat_ready,
                         read_heartbeat as read_worker_heartbeat)
    stop = stop_event or threading.Event()
    launch_parent = _launch_parent_pid()
    poll = min(poll_seconds, parent_poll_seconds or PARENT_POLL_SECONDS) if parent_watch else poll_seconds
    runtime, close, error = None, None, None
    try:
        runtime, close = runtime_factory(service)
    except Exception as exc:
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"[:500]
    apply_gc_posture()
    heap = HeapMonitor(service.state_root, getattr(service, "graph", None), role="brain",
                       caches=lambda: known_cache_sizes(service))
    heap.watch_ceiling(stop)
    follower = WakeFollower()
    next_beat = 0.0
    try:
        while not stop.is_set():
            if parent_watch and _parent_lost(launch_parent):
                return
            if runtime is not None:
                try:
                    follower.apply(runtime, read_wake(service.state_root))
                except Exception:
                    traceback.print_exc()
            now = time.monotonic()
            if now >= next_beat:
                next_beat = now + heartbeat_interval
                try:
                    # Brain effects admit work through this service, so it
                    # mirrors the worker heartbeat and canary cache exactly
                    # as serve's supervisor does; admission fails closed.
                    service.startup_canaries_ready = heartbeat_ready(read_worker_heartbeat(service.state_root))
                    refresh_readiness_canaries(service.graph)
                    if runtime is not None:
                        runtime.reconfigure()
                        error = runtime.error
                    write_heartbeat(service.state_root, roles=driver_states(runtime) if runtime else {},
                                    repo_root=getattr(runtime, "repo_root", None), error=error)
                    heap.tick()
                except Exception:
                    traceback.print_exc()
            stop.wait(poll)
    finally:
        stop.set()
        if close is not None:
            close()
