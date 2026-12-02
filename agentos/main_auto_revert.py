"""Automatic revert of the first bad main commit the nightly bisection finds.

The owner chose fully automatic reverts on 2026-11-27. When the nightly full
gate's bisection names the first main commit that fails, it records the
commit here as pending. The housekeeping tick then makes one attempt:

1. Refuse when automatic merging is off (``github.automerge`` or the repo's
   merge grant), when the revert does not apply cleanly, when the commit
   changes database schema or migration code (the live database cannot step
   back), when the commit is itself an automatic revert, or when the commit
   is no longer on main.
2. Hold the merge handoff lock that Build merges hold from gate to push.
3. Confirm the failure: gate main's tip with the failing modules added,
   scoped to the bad commit's parent. Every failing module must fail again.
   The full gate on main has modules that fail on one run and pass on the
   next (2026-11-27: four tips in a row each named a different "first bad"
   commit for a module the commit never touched); a failure that does not
   repeat withdraws the first-bad card and reverts nothing.
4. Write the revert onto main's fetched tip in a scratch worktree.
5. Run the focused merge gate on it, with the failing modules added, scoped
   to that tip.
6. Push only a green revert, with a lease on the tip it was built on, so a
   main that moved meanwhile refuses the push.

Every outcome is recorded as one Event and pages once. A commit gets one
attempt; a gate the Fly budget or a busy lock deferred, or a push refused
because main moved during the gate, is tried again on a
later tick, up to ``MAX_TRIES``. The nightly full gate then gates the new
tip and withdraws its red cards when it is green.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

from . import nightly_gate

STATE_FILENAME = "nightly-auto-revert.json"
EVENT_KIND = "deploy.auto_revert"
CONDITION_PREFIX = "nightly_auto_revert"
SOURCE = "nightly-gate"
TRAILER = "Agent-OS-Auto-Revert"
#: Deferred gates (Fly budget, a busy lock) are tried again up to this many times.
MAX_TRIES = 3
RETRY_SECONDS = 3600
#: The commit message carries no more than this many failing module names.
MAX_NAMED_MODULES = 10
#: The live database cannot follow a revert of these paths back.
_SCHEMA_PATH = re.compile(r"^agentos/storage/(?:[a-z_]*schema|migration[a-z_]*)\.py$")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_AUTHOR = {"GIT_AUTHOR_NAME": "Agent OS", "GIT_AUTHOR_EMAIL": "agentos@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "Agent OS", "GIT_COMMITTER_EMAIL": "agentos@users.noreply.github.com"}

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_inflight: set[str] = set()


def state_path(state_root) -> Path:
    return Path(state_root) / STATE_FILENAME


def _load(path: Path) -> dict:
    return nightly_gate._load_state(path)


def _save(path: Path, state: dict) -> None:
    state["at"] = time.time()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".nightly-auto-revert-", dir=path.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(state, stream, sort_keys=True)
    os.replace(temporary, path)


def schema_paths(paths) -> list[str]:
    return [path for path in paths if _SCHEMA_PATH.match(path)]


def request(state_root, commit: str, *, tip: str, failing_modules, changed_paths, revert_applies) -> bool:
    """Record one first bad commit for an attempt. False when it already has one."""
    if not _COMMIT.fullmatch(str(commit)):
        return False
    path = state_path(state_root)
    with _lock:
        state = _load(path)
        if commit in (state.get("attempted") or []) or (state.get("pending") or {}).get("commit") == commit:
            return False
        state["pending"] = {"commit": commit, "tip": tip, "failing_modules": list(failing_modules),
                            "changed_paths": list(changed_paths), "revert_applies": revert_applies,
                            "tries": 0, "requested_at": time.time()}
        _save(path, state)
    return True


def maybe_run(service, *, now=None, attempt=None, start=None):
    """From the housekeeping tick: start the pending attempt in the background."""
    state_root = getattr(service, "state_root", None)
    if not isinstance(state_root, (str, Path)) or nightly_gate.configured_hour(state_root) < 0:
        return None
    now = time.time() if now is None else now
    path, key = state_path(state_root), str(Path(state_root).resolve())
    with _lock:
        if key in _inflight:
            return {"status": "running"}
        pending = _load(path).get("pending")
        if not isinstance(pending, dict) or not _COMMIT.fullmatch(str(pending.get("commit") or "")):
            return None
        tried = pending.get("tried_at")
        if isinstance(tried, (int, float)) and now - tried < RETRY_SECONDS:
            return None
        _inflight.add(key)
    work = lambda: _work(service, path, key, dict(pending), attempt or attempt_revert, now)
    (start or _start_thread)(work)
    return {"status": "started", "commit": pending["commit"]}


def _start_thread(target) -> None:
    threading.Thread(target=target, daemon=True, name="nightly-auto-revert").start()


def _work(service, path, key, pending, attempt, now) -> None:
    try:
        try:
            outcome = attempt(service, pending)
        except Exception as exc:
            outcome = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        _settle(service, path, pending, outcome, now)
    except Exception:
        _log.exception("automatic revert outcome was not recorded")
    finally:
        with _lock:
            _inflight.discard(key)


def _settle(service, path, pending, outcome, now) -> None:
    commit = pending["commit"]
    tries = int(pending.get("tries") or 0) + 1
    with _lock:
        state = _load(path)
        if outcome.get("status") == "deferred" and tries < MAX_TRIES:
            state["pending"] = {**pending, "tries": tries, "tried_at": now,
                                "reason": outcome.get("reason")}
            _save(path, state)
            return
        state.pop("pending", None)
        state["attempted"] = ((state.get("attempted") or []) + [commit])[-50:]
        state["last"] = {"commit": commit, **outcome}
        _save(path, state)
    _record(service, pending, outcome)


def refusal(service, pending, *, root, base) -> str | None:
    """Why this commit must not be reverted automatically, or None."""
    commit = pending["commit"]
    grants = getattr(service, "merge_grants", None)
    if grants is None or grants.automatic(nightly_gate.OWN_SLUG) is None:
        return "automatic merging is off, and an automatic revert uses the same authority"
    touched = schema_paths(pending.get("changed_paths") or [])
    if touched:
        return (f"it changes database schema or migration code ({', '.join(touched[:3])}); "
                f"the live database cannot step back with it")
    message = _git(root, "log", "-1", "--format=%B", commit)
    if f"{TRAILER}:" in message:
        return "it is itself an automatic revert"
    if subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, base],
                      capture_output=True, timeout=60, check=False).returncode != 0:
        return f"it is no longer on main {base[:12]}"
    if nightly_gate._revert_applies(root, commit, base) is not True:
        return f"reverting it does not apply cleanly onto main {base[:12]}"
    return None


def attempt_revert(service, pending, *, gate=None, push=None, fetch=nightly_gate.fetch_main_tip) -> dict:
    """One gated, leased revert of the pending commit. Returns its outcome."""
    from .deploy import FlyGateUnavailable, merge_handoff
    from .storage.delivery_execution import MERGE_HANDOFF_WAIT_SECONDS
    state_root = Path(service.state_root)
    root = nightly_gate.own_clone_root(state_root)
    if root is None:
        return {"status": "deferred", "reason": "no managed clone of the repository"}
    short = nightly_gate.budget_short(service, state_root)
    if short:
        return {"status": "deferred", "reason": short}
    try:
        with merge_handoff(state_root, wait_seconds=MERGE_HANDOFF_WAIT_SECONDS):
            base = fetch(root)
            reason = refusal(service, pending, root=root, base=base)
            if reason:
                return {"status": "refused", "reason": reason, "base": base}
            failing = sorted({str(name).removeprefix("tests.") for name in pending.get("failing_modules") or []})
            parent = _git(root, "rev-parse", f"{pending['commit']}^1").strip()
            confirm = (gate or _gate)(state_root, root, base, parent, failing)
            confirm_result = (confirm or {}).get("result") or {}
            again = {str(name).removeprefix("tests.") for name in confirm_result.get("failed_modules") or []}
            if not failing or not set(failing) <= again:
                if confirm_result.get("passed") is not True and not again:
                    return {"status": "deferred", "base": base,
                            "reason": "the confirming gate did not run its modules: "
                                      + str(confirm_result.get("infrastructure_blockers") or "no modules failed")[:200]}
                return {"status": "not_reproduced", "base": base,
                        "reason": f"{', '.join(sorted(set(failing) - again)) or 'no module'} passed when run again "
                                  f"at main {base[:12]}, so the failure did not repeat"}
            revert = compose(root, pending, base)
            receipt = (gate or _gate)(state_root, root, revert, base, failing)
            result = (receipt or {}).get("result") or {}
            binding = (receipt or {}).get("binding") or {}
            if result.get("passed") is not True or binding.get("head_commit") not in (None, revert):
                return {"status": "gate_red", "revert": revert, "base": base,
                        "failed_modules": [str(item) for item in result.get("failed_modules") or []][:20]}
            try:
                (push or _push)(service, root, revert, base)
            except Exception as exc:
                # A main that moved during the gate refuses the lease: that is
                # ordinary traffic, so try again on a later tick from the new tip.
                moved = _main_moved(service, root, base)
                if moved:
                    return {"status": "deferred", "base": base, "revert": revert,
                            "reason": f"main moved to {moved[:12]} during the gate; the push was refused"}
                raise
            return {"status": "reverted", "revert": revert, "base": base}
    except FlyGateUnavailable as exc:
        return {"status": "deferred", "reason": str(exc)[:300]}


def compose(root: Path, pending, base: str) -> str:
    """The revert commit on ``base``, kept under a private ref until it lands."""
    commit = pending["commit"]
    parents = _git(root, "rev-list", "--parents", "-n", "1", commit).split()[1:]
    modules = list(pending.get("failing_modules") or [])
    named = ", ".join(modules[:MAX_NAMED_MODULES]) + (
        f", and {len(modules) - MAX_NAMED_MODULES} more" if len(modules) > MAX_NAMED_MODULES else "")
    subject = _git(root, "log", "-1", "--format=%s", commit).strip()[:120]
    message = (f"Revert {commit[:12]}: {subject}\n\n"
               f"The nightly full gate's bisection found this to be the first main commit that "
               f"fails {named or 'the full gate'}. Agent OS reverted it automatically after a "
               f"green merge gate on main {base[:12]}. Restore the change with its fix.\n\n"
               f"{TRAILER}: {commit}\n")
    with _scratch(root, base) as stage:
        git = ["git", "-C", str(stage), "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "revert", "--no-commit", *(["-m", "1"] if len(parents) > 1 else []), commit],
                       check=True, capture_output=True, text=True, timeout=300, env={**os.environ, **_AUTHOR})
        subprocess.run([*git, "commit", "--quiet", "--file", "-"], input=message, check=True,
                       capture_output=True, text=True, timeout=120, env={**os.environ, **_AUTHOR})
        revert = _git(stage, "rev-parse", "HEAD").strip()
    _git(root, "update-ref", f"refs/agentos/auto-revert/{commit[:12]}", revert)
    return revert


@contextmanager
def _scratch(root: Path, base: str):
    with tempfile.TemporaryDirectory(prefix="agentos-auto-revert-") as directory:
        stage = Path(directory) / "main"
        git = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "worktree", "add", "--quiet", "--detach", str(stage), base],
                       check=True, capture_output=True, text=True, timeout=600)
        try:
            yield stage
        finally:
            subprocess.run([*git, "worktree", "remove", "--force", str(stage)],
                           check=False, capture_output=True, text=True, timeout=600)


def _gate(state_root, root, revert, base, failing_modules):
    """The focused merge gate, scoped to the tip, with the failing modules added."""
    from .deploy import DeployConfig, Deployer, MERGE_GATE_LOCK_WAIT_SECONDS
    deployer = Deployer(DeployConfig(repo=root, python=Path(sys.executable), state_root=Path(state_root),
                                     remote="origin", branch="main"))
    return deployer.evaluate_candidate_gate(
        revert, lock_wait_seconds=MERGE_GATE_LOCK_WAIT_SECONDS, scope_base=base,
        extra_modules=sorted({str(name) for name in failing_modules}))


def _push(service, root, revert, base) -> None:
    """Lease-push the revert: a main that moved since ``base`` refuses it."""
    remote = service.remote_factory(Path(root))
    ref = "refs/heads/main"
    remote._git("push", "origin", f"--force-with-lease={ref}:{base}", f"{revert}:{ref}")
    observed = remote._remote_ref(ref, required=True)
    if observed != revert:
        raise RuntimeError(f"main is {observed[:12]} after the push, not the revert {revert[:12]}")


def _main_moved(service, root, base) -> str | None:
    """main's remote tip when it is no longer ``base``; None when unchanged or unknown."""
    try:
        observed = service.remote_factory(Path(root))._remote_ref("refs/heads/main", required=True)
    except Exception:
        return None
    return observed if observed != base else None


def _git(root, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, timeout=120).stdout


def _record(service, pending, outcome) -> None:
    commit, short = pending["commit"], pending["commit"][:12]
    status = outcome.get("status")
    try:
        service.graph.put_node("Event", {
            "kind": EVENT_KIND, "at": time.time(), "commit": commit, "status": status,
            "reason": outcome.get("reason"), "revert": outcome.get("revert"), "base": outcome.get("base"),
            "failing_modules": pending.get("failing_modules"), "gate_failed_modules": outcome.get("failed_modules"),
        }, {"creator": "agentos"})
    except Exception:
        _log.exception("automatic revert event was not recorded")
    from .system_health import page_condition
    if status == "not_reproduced":
        # A false alarm: the nightly first-bad card goes, and nothing new is raised.
        try:
            page_condition(service, f"{nightly_gate.FIRST_BAD_PREFIX}.{short}", cleared=True)
        except Exception:
            _log.exception("first bad commit card was not withdrawn")
        return
    revert = str(outcome.get("revert") or "")[:12]
    title, message = {
        "reverted": (f"Main commit {short} was reverted automatically",
                     f"The nightly bisection found {short} to be the first bad main commit. Agent OS "
                     f"pushed its revert {revert} onto main {str(outcome.get('base') or '')[:12]} after a "
                     f"green merge gate. Land the change again with its fix."),
        "refused": (f"Main commit {short} was not reverted automatically",
                    f"Agent OS did not revert the first bad main commit {short}: {outcome.get('reason')}. "
                    f"Main stays red until a fix lands."),
        "gate_red": (f"The automatic revert of {short} failed its gate",
                     f"The revert {revert} of the first bad main commit {short} did not pass the merge "
                     f"gate (failing: {', '.join(outcome.get('failed_modules') or []) or 'none listed'}). "
                     f"Nothing was pushed. Main stays red until a fix lands."),
    }.get(status, (f"The automatic revert of {short} did not finish",
                   f"Agent OS could not complete the revert of the first bad main commit {short}: "
                   f"{outcome.get('reason') or status}. Nothing is retried."))
    try:
        page_condition(service, f"{CONDITION_PREFIX}.{short}", source=SOURCE, title=title,
                       message=f"{message} The {EVENT_KIND} Event holds the record.",
                       no_action_reason="each first bad commit gets one automatic attempt")
    except Exception:
        _log.exception("automatic revert page was not raised")
