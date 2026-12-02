"""The query cost guard, once a UTC day, on one Fly gate Machine.

The guard (tools/query_cost_guard.py) records every SQL statement the
native tests run and plans each one as the runtime role against a database
seeded at half of three times production size. A full capture takes about
half an hour on a fast Mac, too long for every landing, so it runs here: from
the housekeeping tick, after RUN_HOUR_UTC, for main's tip, on one Machine
built from main's gate image. A statement the allowlist does not name that
would walk a large table pages once; a later clean run withdraws the page.
An allowlist entry that no longer offends is recorded so the list can shrink,
and never pages. The owner approved the Machine cost on 2026-11-27; each run
records its Machine time and an estimate.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from . import nightly_gate

STATE_FILENAME = "nightly-cost-guard.json"
EVENT_KIND = "deploy.nightly_cost_guard"
CONDITION = "nightly_cost_guard_new_offender"
SOURCE = "nightly-cost-guard"
#: After the nightly full gate's usual hour, so the two rarely overlap.
RUN_HOUR_UTC = 11
GUEST = {"cpu_kind": "performance", "cpus": 4, "memory_mb": 8192}
#: Capture stops starting modules after this; the check then needs about ten minutes.
DEADLINE_SECONDS = 5400
#: Fly's listed price for a performance-4x Machine with 8 GB, per hour
#: (fly.io/pricing, checked 2026-11-27).
HOURLY_USD = 0.1833
#: Machine-minutes one run is budgeted at against the daily Fly ceiling.
MACHINE_MINUTES = 120
RETRY_SECONDS = 3600
#: Plans are estimates over a seeded fixture, so a statement near a limit can
#: cross it on one night and not the next (maintenance.py:221 at 120k against a
#: 100k budget, 2026-11-27). A new offender pages once it is new on two runs in
#: a row, or at once when it is at least this many times over a limit.
PAGE_AT_ONCE_PEAK = 2.0

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_inflight: set[str] = set()


def state_path(state_root) -> Path:
    return Path(state_root) / STATE_FILENAME


def _save(path: Path, state: dict) -> None:
    state["at"] = time.time()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".nightly-cost-guard-", dir=path.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(state, stream, sort_keys=True)
    os.replace(temporary, path)


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def due(state: dict, now: float) -> bool:
    """Today's run has not started, the hour has come, and no recent attempt waits."""
    if time.gmtime(now).tm_hour < RUN_HOUR_UTC or state.get("day") == _day(now):
        return False
    tried = state.get("tried_at")
    return not isinstance(tried, (int, float)) or now - tried >= RETRY_SECONDS


def maybe_run(service, *, now=None, run=None, fetch=nightly_gate.fetch_main_tip, start=None):
    """Start today's run in the background when it is due; never block the tick."""
    state_root = getattr(service, "state_root", None)
    if not isinstance(state_root, (str, Path)) or nightly_gate.configured_hour(state_root) < 0:
        return None
    now = time.time() if now is None else now
    path, key = state_path(state_root), str(Path(state_root).resolve())
    with _lock:
        if key in _inflight:
            return {"status": "running"}
        state = nightly_gate._load_state(path)
        if not due(state, now):
            return None
        _inflight.add(key)
    try:
        short = _budget_short(service, state_root)
        root = nightly_gate.own_clone_root(state_root)
        if short or root is None:
            state.update(tried_at=now, status="skipped",
                         reason=short or "no managed clone of the repository")
            _save(path, state)
            _release(key)
            return {"status": "skipped", "reason": state["reason"]}
        commit = fetch(root)
        # The previous run's new offenders carry over: two runs in a row confirm one.
        state = {"day": _day(now), "commit": commit, "status": "running", "started_at": now,
                 "new_digests": state.get("new_digests") or []}
        _save(path, state)
    except Exception as exc:
        state.update(tried_at=now, status="fetch_failed", reason=f"{type(exc).__name__}: {exc}"[:300])
        _save(path, state)
        _release(key)
        return {"status": "fetch_failed"}
    work = lambda: _work(service, path, key, root, commit, run or run_on_fly)
    (start or _start_thread)(work)
    return {"status": "started", "commit": commit}


def _budget_short(service, state_root) -> str | None:
    from .runner.fly_exec import MINUTES_KEY
    from . import policy
    ceiling = policy.PolicyStore(policy.policy_path(Path(state_root))).get_int(MINUTES_KEY)
    ledger = getattr(getattr(getattr(service, "remote_transport", None), "fly", None), "ledger", None)
    try:
        used = float(ledger.used_minutes()) if ledger is not None else 0.0
    except (OSError, ValueError, TypeError, KeyError):
        return "the Fly minutes ledger is unreadable"
    if used + MACHINE_MINUTES > ceiling:
        return f"{used:.0f} of {ceiling} Fly Machine-minutes are used today; a run needs about {MACHINE_MINUTES}"
    return None


def _start_thread(target) -> None:
    threading.Thread(target=target, daemon=True, name="nightly-cost-guard").start()


def _release(key: str) -> None:
    with _lock:
        _inflight.discard(key)


def _work(service, path, key, root, commit, run) -> None:
    try:
        try:
            result = run(service.state_root, root, commit)
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        record(service, path, commit, result)
    except Exception:
        _log.exception("nightly cost guard result was not recorded")
    finally:
        _release(key)


def record(service, path, commit, result) -> str:
    """Save the day's outcome, record one Event, and page only on a new offender."""
    summary = result.get("cost_guard") if isinstance(result.get("cost_guard"), dict) else {}
    found = summary.get("new") or []
    earlier = set(nightly_gate._load_state(path).get("new_digests") or ())
    new = [item for item in found if item.get("digest") in earlier
           or (item.get("peak") or 0) >= PAGE_AT_ONCE_PEAK]
    seconds = result.get("machine_seconds")
    cost = round(seconds / 3600 * HOURLY_USD, 2) if isinstance(seconds, (int, float)) else None
    status = ("new_offender" if new else "unconfirmed_offender" if found
              else "clean" if result.get("passed") is True and summary else "failed")
    state = nightly_gate._load_state(path)
    state.update(commit=commit, status=status, finished_at=time.time(), machine_seconds=seconds,
                 estimated_usd=cost, new=len(found), paged=len(new),
                 new_digests=sorted(str(item.get("digest")) for item in found),
                 fixed=len(summary.get("fixed") or []),
                 missing=summary.get("missing"), error=result.get("error"))
    _save(path, state)
    try:
        service.graph.put_node("Event", {
            "kind": EVENT_KIND, "at": time.time(), "commit": commit, "status": status,
            "summary": summary, "error": result.get("error"), "evidence": result.get("evidence"),
            "machine_seconds": seconds, "estimated_usd": cost, "guest": GUEST,
        }, {"creator": "agentos"})
    except Exception:
        _log.exception("nightly cost guard event was not recorded")
    from .system_health import page_condition
    if new:
        shown = "; ".join(f"{item.get('site')} ({', '.join(item.get('rules') or [])})" for item in new[:5])
        page_condition(
            service, CONDITION, source=SOURCE, episode=f"{CONDITION}.{commit[:12]}",
            title=f"{len(new)} new expensive quer{'y' if len(new) == 1 else 'ies'} on main",
            message=(f"The nightly cost guard on {commit[:12]} found SQL the allowlist does not "
                     f"name that would walk a large table at production scale: {shown}. The "
                     f"{EVENT_KIND} Event holds the plans' sites and costs. Fix the statement; "
                     f"the allowlist only shrinks."),
            no_action_reason="nothing changes code automatically; the fix is a Build or a direct change")
    elif status == "clean":
        page_condition(service, CONDITION, cleared=True)
    return status


@contextmanager
def _stage(root: Path, commit: str):
    """A detached worktree of ``commit``, removed afterwards."""
    with tempfile.TemporaryDirectory(prefix="agentos-cost-guard-") as directory:
        stage = Path(directory) / "candidate"
        git = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "worktree", "add", "--quiet", "--detach", str(stage), commit],
                       check=True, capture_output=True, text=True, timeout=600)
        try:
            yield stage
        finally:
            subprocess.run([*git, "worktree", "remove", "--force", str(stage)],
                           check=False, capture_output=True, text=True, timeout=600)


def dispatch_for(commit: str, image: str):
    """The one Machine: the gate image, a larger guest, the guard as its program."""
    from .runner.fly_gate import ShardDispatch
    config = {
        "image": image, "auto_destroy": False, "restart": {"policy": "no"}, "guest": dict(GUEST),
        "init": {"entrypoint": ["python3", "-B", "-P", "tools/query_cost_guard.py"],
                 "cmd": ["nightly", "--jobs", str(GUEST["cpus"]), "--deadline", str(DEADLINE_SECONDS)]},
        "env": {"AGENTOS_CANDIDATE_COMMIT": commit, "PYTHONDONTWRITEBYTECODE": "1",
                "AGENTOS_DISK_FLOOR_BYTES": "0"},
        "metadata": {"candidate": commit, "gate_shard": "cost-guard"},
    }
    return ShardDispatch(1, ("tools/query_cost_guard.py",), commit, image,
                         f"agentos-gate-cost-guard-{commit[:12]}", config)


def run_on_fly(state_root, root: Path, commit: str, *, transport_factory=None) -> dict:
    """Build main's gate image, run the guard on one Machine, and always destroy it."""
    from .deploy import Deployer, DeployConfig
    from .runner.fly_gate import FlyCliTransport
    deployer = Deployer(DeployConfig(repo=root, python=Path(sys.executable), state_root=Path(state_root)))
    with _stage(root, commit) as stage:
        options, token = deployer._prepare_fly_gate(commit, stage)
    values = dict(zip(options[::2], options[1::2])) if options else {}
    if not {"--fly-image", "--fly-app", "--fly-region"} <= set(values) or not token:
        return {"error": "the Fly gate image or configuration is unavailable"}
    transport = (transport_factory or FlyCliTransport)(
        app=values["--fly-app"], region=values["--fly-region"], token=token, poll_seconds=20.0)
    started = time.monotonic()
    machine_id = transport.create(dispatch_for(commit, values["--fly-image"]))
    try:
        transport.boot(machine_id)
        transport.stream(machine_id)
        transport.observe(machine_id)
        report = transport.report(machine_id)
    finally:
        try:
            transport.cleanup(machine_id)
        except Exception:
            # An unfinished run is still this job's Machine: destroy it rather
            # than leave a performance Machine running.
            transport._destroy(machine_id)
    return {**report, "machine_seconds": round(time.monotonic() - started)}
