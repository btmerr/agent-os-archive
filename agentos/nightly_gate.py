"""Full-suite diagnostics for first-parent main, newest commit first.

Housekeeping bootstraps at the fetched tip. Each tick runs at most one full
gate. Without a bisection in progress it gates the newest pending commit. A
green tip covers the commits it skipped. A red tip pages once and starts a
bisection over the skipped commits for the modules that newly fail; each
later tick gates one midpoint until the first bad commit is known. That
commit pages once and is recorded with its changed paths as a selection
miss. The historical hour policy remains the disable switch (-1). Complete
red tips advance the cursor; only complete green tips advance last_green.
Commit-bound receipts and module verdicts remain diagnostics, never release
proof. Interrupted runs recover from those durable artifacts. Before each
fresh gate, diagnostics yield to waiting merges and to a pending core
release, keeping the commit for a later tick.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

HOUR_KEY = "deploy.nightly_full_gate_utc_hour"
STATE_FILENAME = "nightly-full-gate.json"
EVENT_KIND = "deploy.nightly_full_gate"
CONDITION_PREFIX = "nightly_full_gate_red"
SOURCE = "nightly-gate"
OWN_SLUG = "btmerr/agent-os-v1"
#: Machine-minutes one full gate is budgeted at: the 2026-10-12 run took
#: 944 s of wall time across 10 Fly shards (about 160 Machine-minutes),
#: rounded up so a slower day still fits the ceiling it is checked against.
FULL_GATE_MACHINE_MINUTES = 200
#: Gating every commit oldest-first fell days behind: on 2026-11-26 the gate
#: still tested 2026-11-23 commits. One real gate per tick tests the tip or
#: one bisection midpoint. Recovered receipts cost no gate, so a tick may
#: settle up to this many of them before it stops.
MAX_STEPS_PER_TICK = 8
FIRST_BAD_EVENT_KIND = "deploy.nightly_first_bad"
FIRST_BAD_PREFIX = "nightly_full_gate_first_bad"
#: Bounds on the lists one Event or card carries.
MAX_LISTED = 50
MAX_LISTED_PATHS = 200
_log = logging.getLogger(__name__)
_lock = threading.Lock()
_inflight: set[str] = set()


def state_path(state_root) -> Path:
    return Path(state_root) / STATE_FILENAME


def verdict_path(state_root, commit: str) -> Path:
    return Path(state_root) / "verification-evidence" / "deploy" / "diagnostics" / f"{commit}.verdict.json"


def _load_state(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_state(path: Path, state: dict) -> None:
    # The last-run stamp the monitor registry audits: every decision is dated.
    state["at"] = time.time()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".nightly-full-gate-", dir=path.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(state, stream, sort_keys=True)
    os.replace(temporary, path)


def configured_hour(state_root) -> int:
    from . import policy
    return policy.PolicyStore(policy.policy_path(Path(state_root))).get_int(HOUR_KEY)


def own_clone_root(state_root) -> Path | None:
    """The registered managed clone of this repository, or None."""
    from .repositories import RepositoryRegistry
    try:
        rows = RepositoryRegistry(Path(state_root)).list()
    except Exception:
        return None
    for row in rows:
        if str(row.get("slug") or "").lower() == OWN_SLUG and row.get("root"):
            root = Path(str(row["root"]))
            if (root / ".git").exists():
                return root
    return None


def fetch_main_tip(root: Path) -> str:
    """Fetch main from origin and return the exact commit fetched."""
    subprocess.run(["git", "-C", str(root), "fetch", "--quiet", "origin", "main"],
                   check=True, capture_output=True, text=True, timeout=600)
    observed = subprocess.run(["git", "-C", str(root), "rev-parse", "FETCH_HEAD"],
                              check=True, capture_output=True, text=True, timeout=60)
    return observed.stdout.strip()


def budget_short(service, state_root) -> str | None:
    """Why the day's Fly Machine-minutes could not cover one full gate, or None."""
    from .runner.fly_exec import MINUTES_KEY
    from . import policy
    ceiling = policy.PolicyStore(policy.policy_path(Path(state_root))).get_int(MINUTES_KEY)
    fly = getattr(getattr(service, "remote_transport", None), "fly", None)
    ledger = getattr(fly, "ledger", None)
    if ledger is None:
        used = 0.0
    else:
        try:
            used = float(ledger.used_minutes())
        except (OSError, ValueError, TypeError, KeyError):
            return f"the Fly minutes ledger is unreadable, which counts as the {ceiling}-minute ceiling"
    if used + FULL_GATE_MACHINE_MINUTES > ceiling:
        return (f"{used:.0f} of {ceiling} Fly Machine-minutes are used today and a full gate "
                f"needs about {FULL_GATE_MACHINE_MINUTES}")
    return None


def run_full_gate(state_root, root: Path, commit: str) -> dict:
    """The canonical full-suite diagnostics gate for one exact commit."""
    from .deploy import Deployer, DeployConfig
    config = DeployConfig(repo=root, python=Path(sys.executable), state_root=Path(state_root))
    return Deployer(config).evaluate_candidate_gate(commit, full_suite=True)


def _merges_waiting(service) -> bool:
    """A merge in this process holds or waits for its repository lock.

    Full-suite diagnostics hold the candidate-gate lock for about half an
    hour, and every merge gate needs that lock. Each merge also adds a main
    commit, so diagnostics that run while merges queue starve the merge
    queue (2026-11-24: six reviewed Builds waited behind one run per commit).
    Diagnostics are never release proof, so they yield and catch up later.
    """
    from . import service as service_module
    with service_module._CEREMONY_RESUME_LOCK:
        if service_module._CEREMONY_RESUMES_IN_FLIGHT:
            return True
    locks = getattr(service, "_merge_locks", None) or {}
    return any(getattr(lock, "_depth", 0) > 0 for lock in list(locks.values()))


def _release_pending(state_root, root: Path) -> bool:
    """A core release is pinned or gated and its commit is not deployed yet.

    The release waits for the candidate-gate lock before it restarts the
    core, so a half-hour diagnostics run started now holds a passed release
    back. The release state is the driver's own continuous-deploy.json: a
    live release_pin, or the idle hold's gated_commit. Either counts only
    while the deployed commit does not already contain it; an unreadable
    state never holds diagnostics.
    """
    from .core_release import IDLE_HOLD_KEY, IDLE_HOLD_MAX_SECONDS, RELEASE_PIN_KEY
    data = _load_state(Path(state_root) / "continuous-deploy.json")
    fly_core = data.get("fly_core")
    deployed = (fly_core.get("deployed_commit") if isinstance(fly_core, dict) else None) \
        or data.get("deployed_commit")
    waiting = []
    pin = data.get(RELEASE_PIN_KEY)
    # The driver drops a pin past the idle-hold cap (CoreReleaser._pin_holds).
    if (isinstance(pin, dict) and isinstance(pin.get("since"), (int, float))
            and 0 <= time.time() - pin["since"] < IDLE_HOLD_MAX_SECONDS):
        waiting.append(pin.get("commit"))
    hold = data.get(IDLE_HOLD_KEY)
    if isinstance(hold, dict):
        waiting.append(hold.get("gated_commit"))
    return any(_awaiting_deployment(root, commit, deployed) for commit in waiting)


def _awaiting_deployment(root: Path, commit, deployed) -> bool:
    """Whether ``deployed`` lacks ``commit``, judged by ancestry, never hash order."""
    if not _is_commit(commit):
        return False
    if not _is_commit(deployed):
        return True
    if commit == deployed:
        return False
    try:
        contained = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, deployed],
                                   capture_output=True, timeout=60).returncode
    except (OSError, subprocess.SubprocessError):
        return True
    # 1 is not an ancestor; anything else is unknown, and diagnostics yield.
    return contained != 0


def _is_commit(value) -> bool:
    return isinstance(value, str) and len(value) == 40 and all(c in "0123456789abcdef" for c in value)


def _start_thread(target) -> None:
    threading.Thread(target=target, name="agentos-nightly-full-gate", daemon=True).start()


def _git(root: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True, timeout=60).stdout.strip()


def first_parent_advances(root: Path, anchor: str, tip: str) -> list[str]:
    """Enumerate main in order, refusing a rewrite or a second-parent anchor."""
    if anchor == tip:
        return []
    commits = _git(root, "rev-list", "--first-parent", "--reverse", f"{anchor}..{tip}").splitlines()
    if not commits or _git(root, "rev-parse", f"{commits[0]}^1") != anchor:
        raise ValueError("main no longer descends from the diagnostics cursor on its first-parent chain")
    return commits


def _complete_result(commit: str, receipt: dict, verdict: dict) -> bool:
    """Require a bound, terminal full-suite result, including module evidence."""
    try:
        from .ids import content_digest
        binding = receipt.get("binding") or {}
        diagnostics = receipt.get("diagnostics_binding") or {}
        result = receipt.get("result") or {}
        rows = verdict.get("shard_status") or []
        return bool(
            binding.get("head_commit") == commit
            and diagnostics.get("candidate") == commit
            and diagnostics.get("verdict_digest") == content_digest(verdict)
            and (result.get("gate_scope") or {}).get("kind") == "full"
            and verdict.get("complete") is True
            and isinstance(result.get("passed"), bool)
            and result["passed"] == verdict.get("passed")
            and result.get("exit_code") == (0 if result["passed"] else 1)
            and not result.get("infrastructure_blockers")
            and not verdict.get("infrastructure_blockers")
            and verdict.get("fly_reconciliation_complete") is not False
            and not result.get("wedged_modules") and not verdict.get("wedged_modules")
            and (not result["passed"] or not verdict.get("failed_modules"))
            and rows and all(isinstance(row, dict) and row.get("modules")
                            and str(row.get("status")).split(":")[0] in
                            ({"PASS", "ADVISORY_FAIL"} if result["passed"] else {"PASS", "FAIL", "ADVISORY_FAIL"})
                            for row in rows))
    except (AttributeError, TypeError, ValueError, KeyError):
        return False


def _completed_receipt(state_root, commit: str) -> dict | None:
    verdict = verdict_path(state_root, commit)
    receipt = _load_state(verdict.with_name(f"{commit}.json"))
    return receipt if _complete_result(commit, receipt, _load_state(verdict)) else None


def maybe_run(service, *, now=None, gate=run_full_gate, fetch=fetch_main_tip, start=_start_thread):
    """Schedule bounded catch-up off the housekeeping tick; retry on every tick."""
    state_root = getattr(service, "state_root", None)
    if not isinstance(state_root, (str, Path)) or configured_hour(state_root) < 0:
        return None
    path = state_path(state_root)
    key = str(Path(state_root).resolve())
    with _lock:
        if key in _inflight:
            return {"status": "running", "commit": _load_state(path).get("commit")}
        _inflight.add(key)
    lease = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lease = path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lease.close()
            _release(key)
            return {"status": "running", "commit": _load_state(path).get("commit")}
        return _decide(service, state_root, path, _load_state(path), now, gate, fetch, start, key, lease)
    except BaseException:
        if lease is not None:
            lease.close()
        _release(key)
        raise


def _release(key: str) -> None:
    with _lock:
        _inflight.discard(key)


def _status(path, state, status, **facts):
    state.update({"status": status, **facts})
    _save_state(path, state)
    return {"status": status, **facts}


def _decide(service, state_root, path, state, now, gate, fetch, start, key, lease):
    def finish(status, **facts):
        result = _status(path, state, status, **facts)
        lease.close()
        _release(key)
        return result

    root = own_clone_root(state_root)
    if root is None:
        return finish("no_clone", reason=f"no registered clone of {OWN_SLUG}")
    try:
        tip = fetch(root)
        # A legacy daily stamp is not a cursor: start at the tip, not all history.
        if not state.get("bootstrap_commit"):
            state["bootstrap_commit"] = tip
            _save_state(path, state)
        anchor = state.get("cursor") or state["bootstrap_commit"]
        commits = ([] if state.get("cursor") else [anchor]) + first_parent_advances(root, anchor, tip)
    except Exception as exc:
        return finish("fetch_failed", reason=f"{type(exc).__name__}: {exc}"[:200])
    bisect = _bisect_state(state)
    if bisect is None and state.pop("bisect", None) is not None:
        _log.warning("nightly full gate dropped a malformed bisection state")
        _save_state(path, state)
    # A bisection finishes before newer commits are gated; they wait for it.
    target = _midpoint(bisect) if bisect else (commits[-1] if commits else None)
    if target is None:
        lease.close()
        _release(key)
        return None
    state.update({"status": "started", "commit": target,
                  "started_at": time.time() if now is None else float(now)})
    _save_state(path, state)

    def work():
        try:
            _work(service, state_root, path, root, gate, target, commits)
        finally:
            lease.close()
            _release(key)

    start(work)
    return {"status": "started", "commit": target}


def _work(service, state_root, path, root, gate, commit, pending) -> None:
    """Gate and settle one commit. A recovered receipt lets the tick go on; a real gate ends it."""
    for _ in range(MAX_STEPS_PER_TICK):
        if configured_hour(state_root) < 0:
            _status(path, _load_state(path), "disabled", commit=commit)
            return
        bisecting = _bisect_state(_load_state(path)) is not None
        # A process may have died after the gate persisted its receipt but
        # before settling it. Recover without executing it twice.
        receipt = _completed_receipt(state_root, commit)
        ran = receipt is None
        if ran:
            held = _held(service, state_root, root)
            if held is not None:
                _status(path, _load_state(path), held[0], commit=commit, reason=held[1])
                return
            _status(path, _load_state(path), "started", commit=commit)
            receipt = _run_and_report(service, state_root, path, root, commit, gate,
                                      None if bisecting else pending[:-1])
            if receipt is None:
                return
        if bisecting:
            commit = _settle_midpoint(service, path, root, commit, receipt)
        else:
            commit = _settle_tip(service, state_root, path, root, commit, receipt)
        if ran or commit is None:
            return


def _held(service, state_root, root) -> tuple[str, str] | None:
    """Why a fresh gate must wait for a later tick, or None."""
    if _merges_waiting(service):
        return "deferred", "merges_waiting"
    if _release_pending(state_root, root):
        return "deferred", "release_pending"
    reason = budget_short(service, state_root)
    return None if reason is None else ("budget_short", reason)


def _failed(result: dict) -> set[str]:
    return {str(item).removeprefix("tests.") for item in result.get("failed_modules") or []}


def _bisect_state(state: dict) -> dict | None:
    """The saved bisection, or None when there is none or it is malformed."""
    bisect = state.get("bisect")
    if not isinstance(bisect, dict):
        return None
    candidates, modules = bisect.get("candidates"), bisect.get("failing_modules")
    valid = (_listed(candidates, _is_commit, 2) and bisect.get("bad") == candidates[-1]
             and _listed([bisect.get("good"), bisect.get("tip")], _is_commit, 2)
             and _listed(modules, lambda item: isinstance(item, str), 1))
    return bisect if valid else None


def _listed(value, check, least: int) -> bool:
    return isinstance(value, list) and len(value) >= least and all(check(item) for item in value)


def _midpoint(bisect: dict) -> str:
    # The candidates are (good, bad]; the last one is the known bad end.
    candidates = bisect["candidates"]
    return candidates[(len(candidates) - 2) // 2]


def _bisect_range(state_root, root, previous, last_green, tip, failed) -> dict | None:
    """The bisection a red tip needs, or None.

    The good end is the previous cursor when its receipt is complete. The
    modules that it already failed are known, so the search skips them.
    Without that receipt the good end is last_green. With no good end or no
    newly failing module there is nothing to search."""
    prior = _completed_receipt(state_root, previous) if previous else None
    good, known = (previous, _failed(prior["result"])) if prior else (last_green, set())
    modules = sorted(failed - known)
    if not good or not modules:
        return None
    try:
        candidates = first_parent_advances(root, good, tip)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        _log.warning("nightly full gate cannot bisect %s..%s: %s", good, tip, exc)
        return None
    if not candidates:
        return None
    return {"good": good, "bad": tip, "tip": tip, "failing_modules": modules,
            "candidates": candidates, "steps": 0}


def _settle_tip(service, state_root, path, root, tip, receipt) -> str | None:
    """Move the cursor to a complete tip. Return the first midpoint to gate, if any.

    A green tip covers the commits it skipped and clears the open red cards.
    A red tip pages once and starts a bisection for its newly failing
    modules. When only the tip is in range, the tip is the first bad commit."""
    state = _load_state(path)
    previous, result = state.get("cursor"), receipt["result"]
    state["cursor"] = tip
    if result["passed"]:
        state["last_green"] = tip
        _withdraw_pages(service, state)
        _status(path, state, "passed", commit=tip)
        return None
    bisect = _bisect_range(state_root, root, previous, state.get("last_green"), tip, _failed(result))
    if bisect is not None and len(bisect["candidates"]) == 1:
        _report_first_bad(service, state, root, bisect)
        bisect = None
    else:
        _page_once(service, state, tip, str(verdict_path(state_root, tip)),
                   [str(item) for item in result.get("failed_modules") or []], [], None)
        if bisect is not None:
            state["bisect"] = bisect
    _status(path, state, "failed", commit=tip)
    return _midpoint(bisect) if bisect else None


def _settle_midpoint(service, path, root, commit, receipt) -> str | None:
    """Narrow the bisection by one complete midpoint. Return the next midpoint, if any.

    A midpoint is bad when any of the bisection's modules fail there. A red
    result for other modules only counts as good for this search."""
    state = _load_state(path)
    bisect = _bisect_state(state)
    if bisect is None or commit not in bisect["candidates"][:-1]:
        return None
    candidates = bisect["candidates"]
    index = candidates.index(commit)
    bad = bool(set(bisect["failing_modules"]) & _failed(receipt["result"]))
    if bad:
        bisect.update(bad=commit, candidates=candidates[:index + 1])
    else:
        bisect.update(good=commit, candidates=candidates[index + 1:])
    bisect["steps"] = int(bisect.get("steps") or 0) + 1
    if len(bisect["candidates"]) > 1:
        state["bisect"] = bisect
        _status(path, state, "bisect_bad" if bad else "bisect_good", commit=commit)
        return _midpoint(bisect)
    # The search is over: this closes the bisection state.
    del state["bisect"]
    _report_first_bad(service, state, root, bisect)
    _status(path, state, "first_bad_found", commit=bisect["candidates"][0])
    return None


def _changed_paths(root, commit) -> tuple[list[str], str | None]:
    """The paths a first-parent commit changed against its first parent."""
    try:
        listed = _git(root, "diff", "--name-only", f"{commit}^1", commit)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"{type(exc).__name__}: {exc}"[:200]
    return [line for line in listed.splitlines() if line], None


def _revert_applies(root, commit, onto) -> bool | None:
    """Whether undoing ``commit`` merges cleanly onto ``onto``; None when unknown.

    A revert is a merge of the commit's parent with the commit as the base.
    merge-tree computes it without a working tree or a ref change.
    """
    try:
        merged = subprocess.run(["git", "-C", str(root), "merge-tree", "--write-tree",
                                 f"--merge-base={commit}", onto, f"{commit}^1"],
                                capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(merged.returncode)


def _report_first_bad(service, state, root, bisect) -> None:
    """Record the selection miss as one Event and page once for the first bad commit.

    The record says whether reverting the commit applies cleanly onto the red
    tip, and the commit is handed to agentos.main_auto_revert, which tries one
    gated revert on a later housekeeping tick (owner ruling 2026-11-27).
    """
    commit = bisect["candidates"][0]
    paths, error = _changed_paths(root, commit)
    revert = _revert_applies(root, commit, bisect["tip"])
    try:
        service.graph.put_node("Event", {
            "kind": FIRST_BAD_EVENT_KIND, "at": time.time(), "commit": commit,
            "good": bisect["good"], "tip": bisect["tip"], "failing_modules": bisect["failing_modules"],
            "changed_paths": paths[:MAX_LISTED_PATHS], "changed_path_count": len(paths),
            "bisect_steps": bisect.get("steps", 0), "error": error, "revert_applies": revert,
        }, {"creator": "agentos"})
    except Exception:
        _log.exception("nightly first bad commit event was not recorded")
    from . import main_auto_revert
    try:
        main_auto_revert.request(service.state_root, commit, tip=bisect["tip"],
                                 failing_modules=bisect["failing_modules"], changed_paths=paths,
                                 revert_applies=revert)
    except Exception:
        _log.exception("nightly first bad commit was not handed to the automatic revert")
    paged = [item for item in state.get("paged_first_bad") or [] if isinstance(item, str)]
    if commit in paged:
        return
    from .system_health import page_condition
    short = commit[:12]
    shown = ", ".join(paths[:10]) + (f", and {len(paths) - 10} more" if len(paths) > 10 else "")
    undo = {True: f"Reverting it applies cleanly onto {bisect['tip'][:12]}; Agent OS will try one "
                  f"gated automatic revert and page the outcome. ",
            False: f"Reverting it conflicts with later commits up to {bisect['tip'][:12]}, so it is "
                   f"not reverted automatically. ",
            None: ""}[revert]
    try:
        page_condition(
            service, f"{FIRST_BAD_PREFIX}.{short}", source=SOURCE,
            title=f"First bad main commit {short}",
            message=(f"Bisection found the first main commit that fails "
                     f"{', '.join(bisect['failing_modules'])}: {short}. Changed paths: "
                     f"{shown or 'none listed'}. {undo}If a merge gate ran on it, that gate did not "
                     f"select these tests for these paths. The {FIRST_BAD_EVENT_KIND} Event "
                     f"holds the full record. This card is raised once per commit."),
            no_action_reason="the automatic revert, when it applies, is tried without an owner action")
    except Exception:
        _log.exception("nightly first bad commit page was not raised")
    state["paged_first_bad"] = (paged + [commit])[-20:]


def _page_once(service, state, commit, verdict, failed, wedged, error) -> None:
    paged = [item for item in state.get("paged_commits") or [] if isinstance(item, str)]
    if commit not in paged:
        _page(service, commit, verdict, failed, wedged, error)
        state["paged_commits"] = (paged + [commit])[-20:]


def _withdraw_pages(service, state) -> None:
    """A green tip clears the red, error and first-bad cards it supersedes.

    Each card says the pager withdraws it when the condition clears. Main is
    green again, so the cards and their once-only lists close here."""
    from .system_health import page_condition
    for key, prefix in (("paged_commits", CONDITION_PREFIX), ("paged_first_bad", FIRST_BAD_PREFIX)):
        for commit in state.get(key) or []:
            if not isinstance(commit, str):
                continue
            try:
                page_condition(service, f"{prefix}.{commit[:12]}", cleared=True)
            except Exception:
                _log.exception("nightly full gate card was not withdrawn")
        state[key] = []


def _run_and_report(service, state_root, path, root, commit, gate, skipped) -> dict | None:
    """Run one gate and record it. ``skipped`` lists the commits a tip run
    skipped; it is None for a bisection midpoint. Only an incomplete run
    pages here; the settle step pages red results."""
    from .deploy import FlyGateUnavailable
    started = time.monotonic()
    receipt, error = None, None
    try:
        receipt = gate(state_root, root, commit)
    except FlyGateUnavailable as exc:
        _status(path, _load_state(path), "deferred", commit=commit, reason=str(exc)[:200])
        return None
    except Exception as exc:  # the tick must outlive the gate; the owner hears about it
        error = f"{type(exc).__name__}: {exc}"[:300]
        _log.warning("nightly full gate did not complete for %s: %s", commit, error)
    complete = _complete_result(commit, receipt or {}, _load_state(verdict_path(state_root, commit)))
    if not complete and error is None:
        error = "full-suite diagnostics are incomplete or do not bind this commit"
    duration = round(time.monotonic() - started, 3)
    result = (receipt or {}).get("result") or {}
    passed = complete and result.get("passed") is True
    failed = [str(item) for item in result.get("failed_modules") or []]
    wedged = [str(item) for item in result.get("wedged_modules") or []]
    verdict = str(verdict_path(state_root, commit))
    outcome = "passed" if passed else ("error" if error else "failed")
    try:
        # A green tip covers its skipped commits; a red tip bisects them.
        service.graph.put_node("Event", {
            "kind": EVENT_KIND, "at": time.time(), "commit": commit, "passed": passed,
            "outcome": outcome, "verdict_path": verdict, "duration_seconds": duration,
            "failed_modules": failed, "wedged_modules": wedged, "error": error,
            "role": "bisect" if skipped is None else "tip",
            "skipped_count": len(skipped or []), "skipped_commits": (skipped or [])[-MAX_LISTED:],
        }, {"creator": "agentos"})
    except Exception:
        _log.exception("nightly full gate event was not recorded")
    state = _load_state(path)
    state.update({"status": outcome, "commit": commit, "duration_seconds": duration})
    if error:
        _page_once(service, state, commit, verdict, failed, wedged, error)
    _save_state(path, state)
    return receipt if complete else None


def _page(service, commit, verdict, failed, wedged, error) -> None:
    """Page once per commit. A gate that did not complete names the one safe
    recovery action (run it again); a red gate says why none is automatic."""
    from .system_health import page_condition
    short = commit[:12]
    if error:
        detail = f"The nightly full gate did not complete on main {short}: {error}."
        remedy = {"recovery_action": {
            "name": "nightly_gate.rerun", "args": {"commit": commit},
            "summary": f"Run the full gate again on main {short} at the next housekeeping tick."}}
    else:
        detail = (f"The nightly full gate is red on main {short}. Failing modules: "
                  f"{', '.join(failed) or 'none listed'}."
                  + (f" Wedged modules: {', '.join(wedged)}." if wedged else ""))
        remedy = {"no_action_reason": "a red module needs a code fix; running the same tree again proves nothing"}
    try:
        page_condition(
            service, f"{CONDITION_PREFIX}.{short}", source=SOURCE,
            title=f"Nightly full gate red on main {short}",
            message=f"{detail} Verdict: {verdict}. This card is raised once per commit.", **remedy)
    except Exception:
        _log.exception("nightly full gate page was not raised")


def rerun_action(service, args: dict) -> dict:
    """Acknowledge a pending incomplete check for retry on the next tick."""
    commit = str((args or {}).get("commit") or "")
    path = state_path(service.state_root)
    state = _load_state(path)
    if not commit or state.get("commit") != commit or state.get("cursor") == commit:
        raise ValueError(f"the nightly gate state is not at commit {commit[:12] or '?'}")
    state.update({"day": None, "status": "rerun_requested"})
    state["paged_commits"] = [item for item in state.get("paged_commits") or [] if item != commit]
    _save_state(path, state)
    return {"status": "rerun_scheduled", "commit": commit}
