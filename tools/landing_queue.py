#!/usr/bin/env python3
"""Host-local operator continuation; native Jobs own the Brain/Mission path.

One drainer attempts due requests through the existing landing gates. Busy locks
return to waiting without sleeping. Interrupted effects require reconciliation.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from tools import landing_candidate as candidate

ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIRNAME = "landing-queue"
TAIL_LINES = 60
_PUSHED = re.compile(r"^PUSHED ([0-9a-f]{7,40})\b", re.MULTILINE)
BUSY_MARKER = "LANDING-LOCK BUSY"


def default_root() -> Path:
    state = os.environ.get("AGENTOS_STATE_ROOT") or "~/.local/state/agent-os-v1"
    return Path(state).expanduser() / QUEUE_DIRNAME


def _dirs(root: Path) -> dict[str, Path]:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    layout = {name: root / name for name in ("requests", "active", "done", "results", "candidates")}
    for path in layout.values():
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return layout


@contextmanager
def locked(root: Path, name="lock", *, blocking=True):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(root / name, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
            return
        try:
            yield handle.fileno()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _write_json(path: Path, body: object) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as handle:
        json.dump(body, handle, indent=1, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def submit(root: Path, *, worktree: Path, head: str, shas: list[str],
           expect: int | None, serial=False, delivers=None,
           deadline: float | None = None, max_attempts=100) -> dict:
    """Retain the admitted candidate before acknowledging the landing request."""
    if max_attempts < 1 or deadline is not None and (not math.isfinite(deadline) or deadline <= time.time()):
        raise ValueError("landing_limits_invalid")
    with locked(root):
        layout = _dirs(root)
        counter = root / "sequence"
        number = int(counter.read_text().strip() or 0) + 1 if counter.exists() else 1
        _write_json(counter, number)
        identity = f"{number:06d}"
        retained = candidate.retain(worktree, layout["candidates"] / identity, head, shas)
        request = {"id": identity, "worktree": str(worktree), "head": head,
                   "shas": list(shas), "expect": expect, "submitted_at": time.time(),
                   "deadline": deadline or time.time() + 86400, "max_attempts": max_attempts,
                   "attempts": 0, "due_at": time.time(), "serial": serial,
                   "delivers": delivers, "cancelled": False, **retained}
        _write_json(layout["requests"] / f"{identity}.json", request)
    return request


def pending(root: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted(_dirs(root)["requests"].glob("*.json"))]


def status(root: Path, identity: str | None = None) -> list[dict]:
    """Bounded read-only own-host projection. Never claims native Goal completion."""
    if identity is not None and not re.fullmatch(r"[0-9]{6,}", identity):
        raise ValueError("landing_request_id_invalid")
    rows = []
    seen = set()
    worker_available = supervisor_available(root)
    for location in ("active", "requests", "done"):
        paths = [root / location / f"{identity}.json"] if identity else sorted((root / location).glob("*.json"))
        for path in paths[:100]:
            if not path.exists() or path.stem in seen:
                continue
            request = json.loads(path.read_text())
            if request.get("host") is not None and request["host"] != candidate.host():
                continue
            legacy = not {"host", "candidate", "base", "origin"}.issubset(request)
            seen.add(path.stem)
            result_path = root / "results" / path.name
            result = json.loads(result_path.read_text()) if result_path.exists() else {}
            state = ("running" if location == "active" else
                     "waiting" if location == "requests" else
                     "complete" if result.get("status") == "pushed" else "blocked")
            reason = (result.get("reason") if location == "done" else
                      "cancelled" if request.get("cancelled") else
                      result.get("reason") if location == "requests" else None)
            if reason == "cancelled":
                state = "cancelled"
            elif legacy:
                state, reason = "blocked", "legacy_request_requires_readmission"
            elif location in ("requests", "active") and not worker_available:
                state, reason = "waiting_for_worker", "submission_host_worker_unavailable"
            next_action = (None if state == "complete" or reason == "cancelled" else
                           "readmit_exact_candidate" if reason == "legacy_request_requires_readmission" else
                           "reconcile" if reason == "worker_outcome_unknown" else
                           "owner_decision" if state == "blocked" else
                           "start_submission_host_worker" if state == "waiting_for_worker" else "land")
            rows.append({"id": request["id"], "state": state, "reason": reason,
                         "execution_pending": location in ("requests", "active"),
                         "worker_available": worker_available,
                         "recovery_required": (not legacy and location == "active" and not worker_available)
                                              or reason == "worker_outcome_unknown",
                         "outcome": {"required": "pushed", "satisfied": state == "complete"},
                         "next_action": next_action, "retry_at": request.get("due_at") if location == "requests" else None,
                         "deadline": request.get("deadline"), "attempts": request.get("attempts"),
                         "attempt_limit": request.get("max_attempts"), "pushed": result.get("pushed") if state == "complete" else None})
            if len(rows) == 100:
                return rows
    return rows


def supervisor_available(root: Path) -> bool:
    try:
        marker = json.loads((root / "supervisor.json").read_text())
        age = time.time() - marker["observed_at"]
        return marker.get("host") == candidate.host() and 0 <= age <= 60
    except (KeyError, OSError, TypeError, ValueError):
        return False


def cancel(root: Path, identity: str) -> bool:
    """Cancel a not-yet-issued request; active effects cannot be interrupted."""
    if not re.fullmatch(r"[0-9]{6,}", identity):
        raise ValueError("landing_request_id_invalid")
    with locked(root):
        path = _dirs(root)["requests"] / f"{identity}.json"
        if not path.exists():
            return False
        request = json.loads(path.read_text())
        request["cancelled"] = True
        request["due_at"] = time.time()
        _write_json(path, request)
        return True


def take(root: Path) -> dict | None:
    with locked(root):
        layout = _dirs(root)
        for path in sorted(layout["requests"].glob("*.json")):
            request = json.loads(path.read_text())
            if (not {"host", "candidate", "base", "origin"}.issubset(request)
                    or request.get("host") != candidate.host() or request.get("due_at", 0) > time.time()):
                continue
            request["attempts"] = request.get("attempts", 0) + 1
            _write_json(path, request)
            os.replace(path, layout["active"] / path.name)
            return request
    return None


def run_land(request: dict) -> subprocess.CompletedProcess:
    """Invoke only the existing exact-SHA operator/landclean gate path."""
    argv = [sys.executable, str(ROOT / "tools" / "operator.py"), "land",
            request["candidate"], "--foreground", "--deadline", str(request["deadline"])]
    for sha in request["shas"]:
        argv.extend(["--commit", sha])
    if request.get("serial"):
        argv.append("--serial")
    if request.get("delivers"):
        argv.extend(["--delivers", request["delivers"]])
    descriptor = request.get("_drainer_fd")
    child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, pass_fds=(() if descriptor is None else (descriptor,)))
    lines = []
    assert child.stdout is not None
    with child.stdout:
        for line in child.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            lines.append(line)
    return subprocess.CompletedProcess(argv, child.wait(), "".join(lines), "")


def land_request(request: dict, *, wait=30.0, state_root: Path | None = None) -> dict:
    result = {"id": request["id"], "worktree": request["worktree"], "shas": request["shas"],
              "status": "refused", "exit_code": None, "pushed": None, "reason": None,
              "output_tail": "", "finished_at": time.time(), "attempt": request["attempts"]}
    reason = candidate.validate(request)
    if reason is None and request.get("cancelled"):
        reason = "cancelled"
    if reason is None and request["deadline"] <= time.time():
        reason = "deadline_exhausted"
    if reason is None and request["attempts"] > request["max_attempts"]:
        reason = "attempt_budget_exhausted"
    if reason:
        result["reason"] = reason
        return result
    done = run_land(request)
    result["finished_at"] = time.time()
    result["exit_code"] = done.returncode
    result["output_tail"] = "\n".join(done.stdout.splitlines()[-TAIL_LINES:])
    match = _PUSHED.search(done.stdout)
    if done.returncode == 0 and match:
        result.update(status="pushed", pushed=match.group(1))
    elif match:
        pushed = candidate.observed_push(request, state_root or default_root().parent)
        if pushed and pushed.startswith(match.group(1)):
            result.update(status="pushed", pushed=pushed, reason="post_push_handoff_failed")
        else:
            result["reason"] = "worker_outcome_unknown"
    elif BUSY_MARKER in done.stdout and match is None:
        result.update(status="waiting", reason="landing_lock_busy", due_at=time.time() + max(1, wait))
    else:
        result["reason"] = f"land exited {done.returncode}"
    return result


def _settle(root: Path, request: dict, result: dict) -> None:
    with locked(root):
        layout = _dirs(root)
        _write_json(layout["results"] / f"{request['id']}.json", result)
        target = "requests" if result["status"] == "waiting" else "done"
        if target == "requests":
            request["due_at"] = result["due_at"]
            request.pop("_drainer_fd", None)
            _write_json(layout["active"] / f"{request['id']}.json", request)
        os.replace(layout["active"] / f"{request['id']}.json", layout[target] / f"{request['id']}.json")
        if target == "done" and result.get("reason") != "worker_outcome_unknown":
            # A settled request never reads its candidate again; only an
            # unknown outcome is reconciled against it later. Each candidate is
            # a full clone, and 273 of them filled the disk (2026-11-14).
            retained = layout["candidates"] / request["id"]
            if Path(request.get("candidate", "")).resolve() == retained.resolve():
                shutil.rmtree(retained, ignore_errors=True)


def _recover(root: Path) -> None:
    for path in sorted(_dirs(root)["active"].glob("*.json")):
        request = json.loads(path.read_text())
        if not {"host", "candidate", "base", "origin"}.issubset(request) or request.get("host") != candidate.host():
            continue
        result_path = root / "results" / path.name
        previous = json.loads(result_path.read_text()) if result_path.exists() else {}
        if (previous.get("attempt") == request["attempts"] and previous.get("status") == "waiting"
                and previous.get("shas") == request["shas"] and previous.get("reason") == "landing_lock_busy"):
            _settle(root, request, previous)
            continue
        pushed = candidate.observed_push(request, root.parent) if not candidate.validate(request) else None
        result = {"id": request["id"], "shas": request["shas"], "worktree": request["worktree"],
                  "status": "pushed" if pushed else "refused", "pushed": pushed,
                  "reason": None if pushed else "worker_outcome_unknown", "finished_at": time.time()}
        _settle(root, request, result)


def drain(root: Path, *, once=True, wait=30.0, poll_seconds=15.0, sleep=None) -> int:
    """A nonblocking tick processes due work; long-lived callers poll between ticks."""
    sleep = sleep or time.sleep
    failures = 0
    with locked(root, "drainer", blocking=False) as descriptor:
        if descriptor is None:
            return 0
        _recover(root)
        while True:
            request = take(root)
            if request is None:
                if once:
                    break
                sleep(poll_seconds)
                continue
            request["_drainer_fd"] = descriptor
            result = land_request(request, wait=wait, state_root=root.parent)
            _settle(root, request, result)
            failures += result["status"] == "refused"
            print(f"{request['id']} {result['status'].upper()}: {result.get('pushed') or result.get('reason')}")
            if result.get("output_tail"):
                print(result["output_tail"])
    return 1 if failures else 0
