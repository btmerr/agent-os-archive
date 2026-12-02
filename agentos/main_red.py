"""Best-effort, single-flight diagnosis of unrelated merge-gate failures."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable

from .test_impact import plan_release_impact

TRIAGE_BUDGET_SECONDS = 20 * 60
MAX_MODULE_RUNS = 8
HISTORY_LIMIT = 200
RECEIPT_NAME = re.compile(r"[0-9a-f]{40}\.json")
_TRIAGE_LOCK = threading.Lock()
#: The triage of one failed gate ended; ``main_red_modules`` fail on main too.
TRIAGE_COMPLETE = "main_red.triage_complete"
TRIAGE_SKIPPED = "main_red.skipped"


def normalize_module(name: str) -> str:
    return name.removeprefix("tests.")


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True, timeout=30).stdout.strip()


def _impact(root, base, candidate):
    merge_base = _git(root, "merge-base", base, candidate)
    return plan_release_impact(root, merge_base, candidate)


def _history(root):
    try:
        head = _git(root, "rev-parse", "refs/remotes/origin/main")
    except subprocess.CalledProcessError:
        head = _git(root, "rev-parse", "refs/heads/main")
    return _git(root, "rev-list", "--first-parent", f"--max-count={HISTORY_LIMIT + 1}", head).splitlines()


def _create_worktree(root, commit):
    parent = Path(tempfile.mkdtemp(prefix="agentos-main-red-"))
    path = parent / "worktree"
    try:
        _git(root, "worktree", "add", "--quiet", "--detach", str(path), commit)
        return path
    except Exception:
        _remove_worktree(root, path)
        raise


def _remove_worktree(root, path):
    try:
        _git(root, "worktree", "remove", "--force", str(path))
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


def _run_module(path, module, timeout):
    command = [sys.executable, "tools/test_gate.py", "--gate-module", module]
    process = subprocess.Popen(command, cwd=path, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        process.wait(timeout=timeout)
        return {"passed": process.returncode == 0, "exit_code": process.returncode}
    finally:
        # The gate starts children; reclaim the whole group even on timeout.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def _receipt_green(receipt, commit):
    return (receipt.get("schema") == "agentos.deploy-gate-receipt.v1"
            and receipt.get("result", {}).get("passed") is True
            and receipt.get("binding", {}).get("head_commit") == commit)


def _receipt_covers(receipt, module, commit):
    if not _receipt_green(receipt, commit):
        return False
    result = receipt["result"]
    scope = result.get("gate_scope") or {}
    modules = scope.get("modules") or []
    landing = receipt.get("landing_coverage")
    if landing is not None:
        modules = landing.get("executed_checks") or []
    if scope.get("kind") == "full" and landing is None:
        return True
    return module in {normalize_module(name) for name in modules}


def _last_green(state_root, module, commits):
    receipts = state_root / "verification-evidence" / "deploy"
    for commit in commits:
        try:
            receipt = json.loads((receipts / f"{commit}.json").read_text())
            if _receipt_covers(receipt, module, commit):
                return commit
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def _newest_receipt_files(receipts):
    found = []
    try:
        paths = [path for path in receipts.iterdir() if RECEIPT_NAME.fullmatch(path.name)]
    except OSError:
        return found
    for path in paths:
        try:
            found.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return sorted(found, reverse=True)[:HISTORY_LIMIT]


def green_deploys_after(state_root, modules, after):
    """Map each module to a green deploy receipt commit whose file was written after ``after``.

    ``after`` is a POSIX time. Only the newest 200 receipt files are read,
    newest first, so a module maps to its newest covering commit; a module
    with no covering receipt is absent. Unreadable receipts cover nothing.
    """
    wanted = {module: normalize_module(module) for module in modules}
    covering = {}
    for written, path in _newest_receipt_files(Path(state_root) / "verification-evidence" / "deploy"):
        if written <= after or len(covering) == len(wanted):
            break
        commit = path.name.removesuffix(".json")
        try:
            receipt = json.loads(path.read_text())
            for module, name in wanted.items():
                if module not in covering and _receipt_covers(receipt, name, commit):
                    covering[module] = commit
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return covering


def _lock_table_text():
    return Path("/proc/locks").read_text()


def _deploy_locked(state_root, *, lock_table_text=_lock_table_text):
    """Read Linux's lock table without opening or acquiring either lock.

    If the platform cannot expose lock ownership, defer diagnosis conservatively.
    Both the release transaction and its candidate gate exclude triage.
    """
    paths = [state_root / name for name in ("continuous-deploy.lock", "candidate-gate.lock")]
    identities = set()
    for path in paths:
        try:
            stat = path.stat()
            identities.add((os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino))
        except FileNotFoundError:
            continue
    if not identities:
        return False
    try:
        rows = lock_table_text().splitlines()
    except OSError:
        return True
    return any(_lock_identity(row) in identities for row in rows)


def _lock_identity(row):
    fields = row.replace("->", "").split()
    device = fields[5].split(":")
    return int(device[0], 16), int(device[1], 16), int(device[2])


@dataclass
class Seams:
    impact: Callable = _impact
    create_worktree: Callable = _create_worktree
    remove_worktree: Callable = _remove_worktree
    run_module: Callable = _run_module
    first_parent_history: Callable = _history
    last_green: Callable = _last_green
    deploy_locked: Callable = _deploy_locked
    clock: Callable = time.monotonic


class _BudgetExpired(Exception):
    pass


class _DeployLocked(Exception):
    pass


@dataclass
class _Triage:
    root: Path
    state_root: Path
    graph: object
    queue: object
    gate: dict
    run_id: str
    seams: Seams
    deadline: float


def _triage_event(triage, kind, **detail):
    event = triage.graph.put_node("Event", {"kind": kind, "run": triage.run_id,
        "candidate": triage.gate.get("candidate"), **detail}, {"creator": "agentos"})
    # The Build's own recovery reads these beside its run: a red that is also
    # red on main is not its own (gate_reissue).
    if triage.graph.get(triage.run_id) is not None:
        triage.graph.put_edge(triage.run_id, event.id, "produced")


def _triage_remaining(triage):
    remaining = triage.deadline - triage.seams.clock()
    if remaining <= 0:
        raise _BudgetExpired()
    return remaining


def _triage_check(triage):
    if triage.seams.deploy_locked(triage.state_root):
        raise _DeployLocked()
    return _triage_remaining(triage)


def _triage_probe(triage, commit, module, probes):
    _triage_check(triage)
    path = triage.seams.create_worktree(triage.root, commit)
    try:
        timeout = _triage_check(triage)
        try:
            result = triage.seams.run_module(path, module, timeout)
        except subprocess.TimeoutExpired:
            probes.append({"commit": commit, "status": "timeout", "timeout": timeout})
            raise _BudgetExpired() from None
        probes.append({"commit": commit, "timeout": timeout, **result})
        _triage_remaining(triage)
        return result["passed"]
    finally:
        triage.seams.remove_worktree(triage.root, path)


def _triage_already_queued(triage, module):
    tags = (tag for idea in triage.queue.actionable() for tag in idea.get("tags", []))
    return any(tag.startswith("main-red:") and
               normalize_module(tag.removeprefix("main-red:")) == module for tag in tags)


def _triage_bisect(triage, module, commits, green, probes):
    if green is None:
        return None, "No green deploy receipt within 200 first-parent commits; first_bad is null."
    low, high = 0, commits.index(green)
    while high - low > 1 and len(probes) < MAX_MODULE_RUNS:
        middle = (low + high) // 2
        if _triage_probe(triage, commits[middle], module, probes):
            high = middle
        else:
            low = middle
    if high - low > 1:
        return None, "Eight-run limit reached; first_bad is null."
    return commits[low], "First bad first-parent commit identified."


def _triage_module(triage, module, commits):
    if _triage_already_queued(triage, module):
        return
    probes = []
    green = triage.seams.last_green(triage.state_root, module, commits[1:])
    detail = {"module": module, "main_head": commits[0], "last_green": green,
              "first_bad": None, "probes": probes}
    try:
        if _triage_probe(triage, commits[0], module, probes):
            return
        first_bad, explanation = _triage_bisect(triage, module, commits, green, probes)
        _triage_check(triage)
    except _BudgetExpired:
        _triage_event(triage, "main.red", status="incomplete", **detail)
        raise
    detail["first_bad"] = first_bad
    return detail, explanation


def _triage_publish(triage, detail, explanation):
    module = detail["module"]
    _triage_event(triage, "main.red", status="complete", **detail)
    triage.queue.queue(
        f"Repair main: {module} fails on {detail['main_head']}. First bad commit: {detail['first_bad']}. "
        f"Last green deploy receipt: {detail['last_green']}. {explanation}",
        str(triage.root), "agentos", tags=["main-red", f"main-red:{module}"])


def _triage_run(triage):
    _triage_check(triage)
    plan = triage.seams.impact(triage.root, triage.gate["base"], triage.gate["candidate"])
    if plan.get("kind") != "focused":
        _triage_event(triage, TRIAGE_COMPLETE, failed_modules=[], main_red_modules=[])
        return
    impacted = {normalize_module(name) for name in plan["modules"]}
    failed = {normalize_module(name) for name in triage.gate.get("failed_modules", [])}
    commits = triage.seams.first_parent_history(triage.root)[:HISTORY_LIMIT + 1]
    findings, known = [], []
    # Unrelated modules first, then the candidate's own: a module the
    # candidate touches can be red on main too. On 2026-11-10 a Build was
    # asked to correct two modules that main had broken hours before.
    for module in [*sorted(failed - impacted), *sorted(failed & impacted)]:
        if _triage_already_queued(triage, module):
            known.append(module)
            continue
        finding = _triage_module(triage, module, commits)
        if finding is not None:
            findings.append(finding)
    _triage_publish_findings(triage, findings)
    _triage_event(triage, TRIAGE_COMPLETE, failed_modules=sorted(failed), main_red_modules=sorted(
        {*known, *(detail["module"] for detail, _ in findings)}))


def _triage_publish_findings(triage, findings):
    for detail, explanation in findings:
        try:
            _triage_check(triage)
        except _BudgetExpired:
            _triage_event(triage, "main.red", status="incomplete", **detail)
            raise
        _triage_publish(triage, detail, explanation)


def _triage_work(triage):
    try:
        _triage_run(triage)
    except _DeployLocked:
        _triage_event(triage, "main_red.skipped", reason="deploy_lock_held")
    except _BudgetExpired:
        pass


def start_triage(service, gate, *, run_id, repository_root, seams=None):
    """Start best-effort daemon triage, returning its joinable thread or None.

    The service supplies the graph and IdeaQueue; all repository, runner, receipt,
    lock-observation and time operations can be replaced by test seams.
    """
    if gate.get("disposition") != "canonical_gate_failed":
        return None
    acquired = False
    try:
        seams = seams or Seams()
        triage = _Triage(Path(repository_root), Path(service.state_root), service.graph,
                         service.idea_queue, dict(gate), run_id, seams,
                         seams.clock() + TRIAGE_BUDGET_SECONDS)
        acquired = _TRIAGE_LOCK.acquire(blocking=False)
        if not acquired:
            _triage_event(triage, "main_red.skipped", reason="triage_running")
            return None
        if seams.deploy_locked(triage.state_root):
            _triage_event(triage, "main_red.skipped", reason="deploy_lock_held")
            _TRIAGE_LOCK.release()
            return None

        def worker():
            try:
                _triage_work(triage)
            except Exception:
                pass
            finally:
                _TRIAGE_LOCK.release()

        thread = threading.Thread(target=worker, name="agentos-main-red-triage", daemon=True)
        thread.start()
        return thread
    except Exception:
        if acquired:
            _TRIAGE_LOCK.release()
        return None
