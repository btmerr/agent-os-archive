"""Deterministic infrastructure watchdog, independent of the serve process.

Runs one observation tick per invocation (LaunchAgent StartInterval), checks
fixed thresholds, and pages the owner through the Agent OS attention API (a native APNs card) when a condition trips. It
never changes mission or deploy state and never turns elapsed time into a
mission/gate verdict — it reports liveness facts the owner would act on.
The ONE process it may ever terminate is a provably-wedged deploy-once,
and that door SHIPS DISABLED: it arms only while the owner keeps the word
"enabled" in <state-root>/watchdog-kill-authority (motivated by the red
gate that parked ~20h with ~15 merges undeployed, 2026-08-21). Until the
owner writes that file, a fully-quiet wedge logs its evidence line and
pages; everything else stays read-only observation. The in-product
probe (recovery plan P1.C) remains the rich product-level layer; this
watchdog exists so a dead or wedged serve process cannot silence its own
alarm.

Conditions:
  serve_readiness   /api/v1/readiness does not answer 200 within 10s on
                    2 consecutive ticks; latency-only 503 answers must
                    persist for 15 minutes over the 100 ms latency budget
  serve_hung        the :4747 owner is alive but readiness has produced NO
                    HTTP answer at all (timeout or closed connection, never
                    a 503) for SERVE_HUNG_MIN_AGE; a 503 means alive and
                    starting. With the kill door armed the watchdog
                    SIGTERMs (then SIGKILLs) that one pid, recorded to the
                    actions log BEFORE acting; the deploy driver respawns
                    the service on its next unchanged cycle (the GC-storm
                    freezes of 2026-10-06 18:57 and 2026-10-07 11:25)
  front_door       / or /work HTML references an asset that 404s or has a
                    wrong MIME type (the green-but-dead class)
  worker_heartbeat  worker-heartbeat.json older than 300s
  main_red_parked   failed deploy candidate sitting red > 30 min; the page
                    names the failed_modules when the verdict recorded them
  e2e_check         the hourly end-to-end check (tools/e2e_check.py) failed
                    its last two runs; each page names both reasons
  silent_park       origin/main tip is neither deployed nor marked red,
                    no gate process is running, and no core release is in
                    its window, pending, or just activated (2 consecutive
                    ticks); a live holder of continuous-deploy.lock or
                    candidate-gate.lock (shared or exclusive, read from
                    /proc/locks) explains the wait for 2 hours at most
  release_blocked   the core release has been deferred by one holder for
                    15 minutes (a process holding a release lock or a merge
                    gate, named by pid and role) or 60 minutes (the running
                    work of the idle hold, named by id); both limits are
                    policy keys; pages once and clears when the release
                    goes live or the holder changes
  incident.<fingerprint>  agentos/incidents.py recorded a silent failure in
                    the last hour (driver advance, its recovery, a remedy,
                    a corrective re-plan, the memory guard or the heap
                    ceiling); the page names the cause, the counts and the
                    last mission
  deploy_lag        more than 5 commits undeployed AND the oldest undeployed
                    commit older than 2h; a git fetch failure pages
                    lag-unknown instead of staying silent; the page names
                    failed_modules when the latest deploy-log verdict is red
  wedged_deploy_once  a deploy-once process alive > 3h pages; if the SAME
                    pid is still alive a full 6h after first detection and
                    the continuous-deploy log has not grown at all since
                    detection, the watchdog SIGTERMs (then SIGKILLs) its
                    process group — the ONE kill authority, recorded to
                    <state-root>/infra-watchdog-actions.log BEFORE acting
  undeployed_selfheal  more than 10 undeployed commits whose range touches
                    agentos/deploy.py (self-healing stranded behind the red
                    it would mitigate) — informational, pages once
  wedged_gate       a gate shard shows zero output and near-zero CPU across
                    its last 2 watchdog reports
  orphan_tests      a unittest/test-gate process reparented to launchd and
                    older than 6h (the pid-671 class)
  orphaned_workers  an `agentos worker` process reparented to launchd (ppid 1)
                    and older than ORPHANED_WORKER_MIN_AGE — the worker's own
                    parent-loss shutdown (agentos/worker.py) should already
                    have exited it; a surviving one means that path failed
                    or its serve never told it who launched it
  low_disk          state root filesystem below execution floor + 2 GiB
                    (5 GiB fallback when the floor is disabled or unreadable)
  stale_runs        run artifact folders older than 14 days were pruned
                    (only when watchdog-runs-retention reads "enabled";
                    otherwise counted and printed, never removed; runs of
                    unsettled missions are never touched)
  empty_runway      actionable queued work and fresh passing engine capacity,
                    but no mission progressing for more than 60 min
  worker_loop_stalled  a fresh worker heartbeat whose driver_last_tick_at is
                    more than 10 min old while active_build_count is above
                    zero; the first tick of an episode sends ONE SIGUSR1 to
                    the heartbeat pid (only when its command is the worker)
                    so its thread stacks land in logs/thread-dumps.log,
                    recorded to the actions log BEFORE sending; it never
                    stops or restarts the worker
  verification_overrun.<mission>  a VERIFYING/REVIEWING mission's current
                    verification has run past its limits.timeout_seconds;
                    pages once per mission, names the elapsed time, and
                    kills nothing; the core release still waits for the
                    Build until the stall sweep moves it to
                    RECOVERY_REQUIRED or the 6-hour idle-hold cap passes
  stalled_build     active runway Builds continuously in REVIEWING >25 min
                    or another active state >75 min, including owner waits
  driver_failure    every failed driver advance, with sanitized incident
                    evidence retained until established recovery
  owner_wait        current unanswered owner Decisions >10 min after creation,
                    independently of Build state
  queued_planning   existing planning job kinds queued >25 min without starting
                    in their current queued interval
  These four findings always remain readable; only existing owner action or
  recorded parked-for-owner or recovery-exhaustion evidence pages once per entity episode.
  failed_planning_job  a planning job (reply, plan_queued_idea, new_idea,
                    planning) ended in error within 24h, the transient retry
                    sweep will not retry it, and no later job for its
                    association finished done, read from /api/v1/jobs; a
                    plan_queued_idea job refused queued_idea.already_planned
                    is skipped when the read-only snapshot shows its idea has
                    a Mission not CANCELLED; one card names every such job
                    and acts on none of them
  stranded_planning  an Idea has stayed in planning for over an hour with
                    no queued or running planning job, no live Build and no
                    newer Conversation or Mission for half an hour, read from
                    the graph snapshot and /api/v1/jobs; one card names every
                    such Idea and re-queues or retires none of them
  log_signal.<class>  the core supervisor's process log monitor
                    (agentos/log_signals.py) saw a class fire: repeated
                    tracebacks, a child failing to stay up, a kernel OOM
                    kill, or floods of auth refusals, database timeouts or
                    allocation failures; the page names the count, the first
                    and last time and one redacted sample line, re-pages at
                    most hourly, and clears after an hour without a firing;
                    log_signal.monitor_silent pages when that monitor stops
                    writing core/log-signals.json (core only; pages only)

Each condition pages at most once per 6h while it persists and clears its
dedupe stamp on recovery; second and later pages of a persisting condition
mark the page urgent. Every tick appends one summary line
to <state-root>/infra-watchdog/watchdog.log.
"""

import contextlib
from datetime import datetime, timezone
import hashlib
import html.parser
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:4747"
PRODUCT_READING_SCHEMA = "agentos.product-reading.v1"
FRONT_DOOR_DEFINITION = {
    "id": "front_door", "version": 1,
    "digest": "sha256:" + hashlib.sha256(
        b"front_door.v1: GET /,/work; nonempty HTTP200; same-origin script[src],link[href] paths; "
        b"strip query; nonempty HTTP200 assets; .js javascript MIME; .css css MIME").hexdigest(),
}
PRODUCT_READING_MAX_AGE = 120.0
STATE_ROOT = os.path.expanduser("~/.local/state/agent-os-v1")
CANONICAL_REPO = os.path.expanduser(
    "~/Agent OS Repositories/btmerr/agent-os-v1")
HTTP_TIMEOUT = 10
READINESS_SLOW_MIN_AGE = 900
SERVE_HUNG_MIN_AGE = 180
HEARTBEAT_MAX_AGE = 300
RED_PARK_MAX_AGE = 1800
ORPHAN_MAX_AGE = 6 * 3600
# A worker's own parent-loss shutdown polls every ~1s and does no real work
# before exiting (agentos/worker.py PARENT_POLL_SECONDS); this is a generous
# multiple of that so a worker still mid-shutdown never false-positives.
ORPHANED_WORKER_MIN_AGE = 30
LOW_DISK_BYTES = 5 * 1024 ** 3
LOW_DISK_MARGIN_BYTES = 2 * 1024 ** 3
PAGE_DEDUPE_SECONDS = 6 * 3600
DEPLOY_LAG_COMMITS = 5
DEPLOY_LAG_MIN_AGE = 2 * 3600
UNDEPLOYED_SELFHEAL_COMMITS = 10
WEDGED_DEPLOY_ONCE_AGE = 3 * 3600
WEDGED_DEPLOY_ONCE_KILL_QUIET = 6 * 3600
DEPLOY_ONCE_COMMAND = "python3 -B -m agentos deploy-once"
WEDGE_CPU_DELTA = 0.5
LOG_KEEP_LINES = 1000
EMPTY_RUNWAY_MIN_AGE = 60 * 60
WORKER_LOOP_STALL_SECONDS = 600
ACTIVE_RUNWAY_STATES = ("APPROVED", "RUNNING", "VERIFYING", "REVIEWING")
CANARY_MAX_AGE_SECONDS = 24 * 3600
CANARY_HYDRATION_LIMIT = 500
CANARY_ENGINE_IDS = frozenset(
    {"codex", "claude", "grok", "kimi", "opencode", "muse"})

_ETIME = re.compile(r"^(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)$")


def parse_etime(text):
    """ps etime ([[dd-]hh:]mm:ss) to seconds; None when unparseable."""
    match = _ETIME.match(text.strip())
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    return (int(days or 0) * 86400 + int(hours or 0) * 3600
            + int(minutes) * 60 + int(seconds))


def evaluate_heartbeat(heartbeat, now):
    age = now - heartbeat.get("at", 0)
    if age > HEARTBEAT_MAX_AGE:
        return f"worker heartbeat stale {int(age)}s (pid {heartbeat.get('pid')})"
    return None


def evaluate_red_park(deploy_state, now, failed_modules=None):
    failed = deploy_state.get("failed_candidate") or {}
    commit = failed.get("commit")
    if not commit or commit == deploy_state.get("deployed_commit"):
        return None
    age = now - failed.get("failed_at", now)
    if age > RED_PARK_MAX_AGE:
        finding = (f"main parked red {int(age / 60)} min on {commit[:9]}: "
                   f"{failed.get('detail', 'no detail')}")
        modules = failed.get("failed_modules")
        if not (isinstance(modules, list) and modules):
            modules = failed_modules
        if isinstance(modules, list) and modules:
            finding += "; failed modules: " + ", ".join(
                str(module) for module in modules)
        return finding
    return None


_GATE_RECEIPT = re.compile(r"[0-9a-f]{40}\.json")


def superseded_red(state_root, deploy_state):
    """Whether a release gate passed after the recorded red.

    The failed record stays until a release replaces it, and the release
    waits for idle work (up to six hours), so the red page and its card,
    which blocks Brain approvals, outlived the fix (2026-10-31: 953ae439
    passed at 14:25 under a red record for 53e8abd6). Every candidate is
    main's tip, so a green gate receipt written after the failure belongs to
    a descendant that passed. Merges that move main on do not hide it.
    """
    failed = deploy_state.get("failed_candidate") or {}
    failed_at = failed.get("failed_at")
    if not failed.get("commit") or not isinstance(failed_at, (int, float)):
        return False
    folder = os.path.join(state_root, "verification-evidence", "deploy")
    try:
        names = [name for name in os.listdir(folder) if _GATE_RECEIPT.fullmatch(name)]
    except OSError:
        return False
    for name in names:
        path = os.path.join(folder, name)
        try:
            if os.path.getmtime(path) <= failed_at:
                continue
            with open(path, encoding="utf-8") as stream:
                receipt = json.load(stream)
        except (OSError, ValueError):
            continue
        if isinstance(receipt, dict) and (receipt.get("result") or {}).get("passed") is True:
            return True
    return False


def latest_gate_failed_modules(log_text):
    """failed_modules from the newest candidate_gate_failed record in the
    continuous-deploy log, but only while that red is still the newest
    verdict — a later green record means the red is history, not news.
    The log is concatenated JSON records interleaved with plain output
    lines, so decode forward (a brace inside a quoted detail string is not
    a record boundary — same discipline as tools/fastlane.py)."""
    decoder = json.JSONDecoder()
    index, record = 0, None
    while index < len(log_text):
        if log_text[index] != "{":
            index += 1
            continue
        try:
            candidate, end = decoder.raw_decode(log_text, index)
        except ValueError:
            index += 1
            continue
        if isinstance(candidate, dict) and "status" in candidate:
            record = candidate
        index = end if isinstance(candidate, dict) else index + 1
    if not isinstance(record, dict):
        return None
    if record.get("reason") != "candidate_gate_failed":
        return None
    modules = record.get("failed_modules")
    if isinstance(modules, list) and all(
            isinstance(module, str) for module in modules) and modules:
        return modules
    return None


def observe_deploy_lag(checkout, deployed):
    """Bounded read-only git observation of undeployed origin/main commits.
    A fetch (or any git) failure is reported as an explicit error so the
    evaluator can page lag-unknown rather than staying silent."""
    observation = {"deployed": deployed or "", "tip": "", "lag": None,
                   "oldest_commit_at": None, "error": None,
                   "touches_deploy_py": False}
    if not deployed:
        return observation

    def git(*args, timeout=30):
        result = subprocess.run(
            ["git", "-C", checkout, *args],
            capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(
                (result.stderr.strip() or f"git {args[0]} failed")[:200])
        return result.stdout.strip()

    try:
        git("fetch", "-q", "origin", timeout=60)
    except Exception as exc:
        observation["error"] = f"git fetch failed ({exc})"
        return observation
    try:
        observation["tip"] = git("rev-parse", "origin/main")
        span = f"{deployed}..origin/main"
        observation["lag"] = int(git("rev-list", "--count", span))
        if observation["lag"]:
            stamps = git("log", "--format=%ct", span).splitlines()
            observation["oldest_commit_at"] = float(stamps[-1])
            touched = git("diff", "--name-only", span).splitlines()
            observation["touches_deploy_py"] = "agentos/deploy.py" in touched
    except Exception as exc:
        observation["error"] = f"git observation failed ({exc})"
    return observation


def evaluate_deploy_lag(observation, failed_modules, now):
    """Page when > DEPLOY_LAG_COMMITS commits are undeployed AND the oldest
    undeployed commit is older than DEPLOY_LAG_MIN_AGE. Unknown lag (fetch
    failure) pages too — the motivating outage hid behind silence."""
    if not observation.get("deployed"):
        return None
    if observation.get("error"):
        return (f"deploy lag unknown: {observation['error']} "
                f"(deployed {observation['deployed'][:9]})")
    lag = observation.get("lag")
    oldest = observation.get("oldest_commit_at")
    if not isinstance(lag, int) or lag <= DEPLOY_LAG_COMMITS:
        return None
    if not isinstance(oldest, (int, float)) or now - oldest <= DEPLOY_LAG_MIN_AGE:
        return None
    finding = (f"deploy lag: {lag} commits undeployed, oldest "
               f"{int((now - oldest) / 3600)}h old "
               f"(deployed {observation['deployed'][:9]}, "
               f"tip {observation['tip'][:9]})")
    if failed_modules:
        finding += "; gate red on: " + ", ".join(failed_modules)
    return finding


def evaluate_selfheal(observation):
    """Informational: landed deploy.py self-healing sitting uselessly behind
    the very red it would mitigate. Paged once (no repeat) by run_tick."""
    if observation.get("error") or not observation.get("deployed"):
        return None
    lag = observation.get("lag")
    if (isinstance(lag, int) and lag > UNDEPLOYED_SELFHEAL_COMMITS
            and observation.get("touches_deploy_py")):
        return (f"self-healing changes are stranded undeployed: {lag} "
                f"commits behind include agentos/deploy.py "
                f"(deployed {observation['deployed'][:9]}, "
                f"tip {observation['tip'][:9]})")
    return None


def find_deploy_once(process_rows):
    """(pid, age_seconds) of the deploy-once process, else None. Matches
    the exact command shape only — serve, worker, and gate shards can
    never match."""
    for pid, _ppid, etime, command in process_rows:
        if etime is not None and DEPLOY_ONCE_COMMAND in command:
            return pid, etime
    return None


def _kill_authority_enabled(state_root):
    """True only when the owner has written "enabled" into the flag file."""
    try:
        with open(os.path.join(state_root, "watchdog-kill-authority")) as fh:
            return fh.read().strip() == "enabled"
    except OSError:
        return False


def _report_only_kill(pid):
    """Disabled-door stand-in: the evidence line and page still happen."""


def _terminate(send, authorized):
    """send(signal) a target, wait up to 30s for all of it to exit, then
    SIGKILL. authorized() is rechecked before each destructive signal.
    Returns the outcome; only "terminated" means the target was ended."""
    if not authorized():
        return "revoked_before_sigterm"
    try:
        send(signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return "not_signalled"
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            send(0)
        except ProcessLookupError:
            return "terminated"
        time.sleep(1)
    if not authorized():
        return "revoked_before_sigkill"
    try:
        send(signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return "terminated"


def _kill_process_group(pid, authorized):
    """SIGTERM the process group, wait up to 30s, SIGKILL if still alive."""
    try:
        group = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        return "not_signalled"
    return _terminate(lambda sig: os.killpg(group, sig), authorized)


def _serve_group(pid):
    """The serve's own process group, or None. start_service puts serve in
    its own session, so its pgid equals its pid. The watchdog's own group,
    launchd's, or any other shared group is refused."""
    try:
        group = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        return None
    if group != pid or group <= 1 or group == os.getpgrp():
        return None
    return group


def _kill_serve_group(pid, authorized):
    """SIGTERM the serve's whole group, SIGKILL after the grace: its worker
    child must not survive as an orphan that keeps a mission verifying."""
    group = _serve_group(pid)
    if group is None:
        return "refused"
    return _terminate(lambda sig: os.killpg(group, sig), authorized)


def _armed_kill(kill, state_root):
    """kill(pid) that rereads the owner's kill-authority flag before each
    destructive signal, so deleting the flag stops a kill in progress."""
    return lambda pid: kill(pid, lambda: _kill_authority_enabled(state_root))


def _kill_not_done(actions_log_path, condition, pid, outcome, now):
    """Record a kill that did not run to completion. True when it did not."""
    if outcome == "terminated":
        return False
    _append_action(actions_log_path, {
        "condition": condition, "pid": pid, "outcome": outcome, "at": now})
    return True


def _append_action(actions_log_path, record):
    """The evidence line is written BEFORE any kill (crash-safe)."""
    with open(actions_log_path, "a") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _port_owner(port=4747):
    """Pid listening on the service port, or None (lsof failure is None)."""
    try:
        output = subprocess.run(
            ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=15).stdout.split()
    except Exception:
        return None
    return int(output[0]) if output and output[0].isdigit() else None


def evaluate_serve_hung(state_dir, probe, owner_pid, now, kill_fn,
                        actions_log_path, armed=True, group_fn=_serve_group):
    """Alive-but-frozen serve. ``probe`` is "answered" (any HTTP status,
    including 503 while starting) or "no_answer" (timeout, refused, closed).
    Only no_answer with a live port owner counts; the same pid must stay
    unanswered for SERVE_HUNG_MIN_AGE before the kill. Returns (finding,
    acted); the evidence line is written before the kill."""
    path = os.path.join(state_dir, "episode-serve_hung.json")
    if probe != "no_answer" or owner_pid is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None, False
    episode = _read_json(path)
    if episode.get("pid") != owner_pid or not isinstance(
            episode.get("first_seen"), (int, float)):
        with open(path, "w") as fh:
            json.dump({"pid": owner_pid, "first_seen": now}, fh)
        return (f"serve pid {owner_pid} alive but readiness gives no "
                f"answer; observing"), False
    hung = now - episode["first_seen"]
    if hung < SERVE_HUNG_MIN_AGE:
        return (f"serve pid {owner_pid} unanswered {int(hung)}s; kill after "
                f"{SERVE_HUNG_MIN_AGE}s"), False
    group = group_fn(owner_pid) if armed else None
    record = {
        "condition": "serve_hung", "pid": owner_pid, "armed": armed,
        "hung_seconds": int(hung), "killed_at" if armed else "observed_at": now,
        "evidence": {"first_seen": episode["first_seen"]}}
    if armed:
        record["signalled"] = "process_group" if group else "refused"
        record["pgid"] = group
        record["outcome"] = "pending" if group else "refused"
    _append_action(actions_log_path, record)
    if not armed:
        return (f"serve pid {owner_pid} hung {int(hung)}s; termination door "
                f"is disabled (enable: write 'enabled' to "
                f"<state-root>/watchdog-kill-authority)"), True
    if not group:
        return (f"hung serve pid {owner_pid} not killed: it does not lead its "
                f"own process group"), True
    outcome = kill_fn(owner_pid)
    if _kill_not_done(actions_log_path, "serve_hung", owner_pid, outcome, now):
        return f"hung serve pid {owner_pid} not killed: {outcome}", True
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    return (f"killed hung serve pid {owner_pid} and its process group after "
            f"{int(hung)}s; the deploy driver respawns it on its next "
            f"cycle"), True


def evaluate_wedged_deploy_once(state_dir, hit, log_size, now,
                                kill_fn, actions_log_path, armed=True):
    """The ONE kill authority. First detection (deploy-once alive longer
    than WEDGED_DEPLOY_ONCE_AGE) pages only. The kill fires only when the
    SAME pid is still alive a full WEDGED_DEPLOY_ONCE_KILL_QUIET after
    detection AND the continuous-deploy log has not grown at all since
    detection — any growth (a new record, or gate-watchdog liveness output
    from the gate the deploy-once is running) means alive-but-slow and
    re-arms the quiet window instead of killing. The evidence line is
    appended to the actions log BEFORE the kill (crash-safe). Returns
    (finding, killed)."""
    path = os.path.join(state_dir, "episode-wedged_deploy_once.json")
    if hit is None or hit[1] <= WEDGED_DEPLOY_ONCE_AGE:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None, False
    pid, age = hit

    def arm(reason):
        with open(path, "w") as fh:
            json.dump({"pid": pid, "first_seen": now,
                       "log_size": log_size}, fh)
        return (f"deploy-once pid {pid} alive {age / 3600:.1f}h "
                f"(threshold {WEDGED_DEPLOY_ONCE_AGE // 3600}h); {reason}"), False

    episode = _read_json(path)
    if (episode.get("pid") != pid
            or not isinstance(episode.get("first_seen"), (int, float))):
        return arm("observing")
    if episode.get("log_size") != log_size:
        # The deploy log advanced since detection: the driver is
        # alive-but-slow, never a kill target. Re-arm the quiet window.
        return arm("deploy log advancing, observing only")
    quiet = now - episode["first_seen"]
    if quiet < WEDGED_DEPLOY_ONCE_KILL_QUIET:
        return (f"deploy-once pid {pid} alive {age / 3600:.1f}h, deploy log "
                f"quiet {int(quiet / 60)} min; kill only after a full "
                f"{WEDGED_DEPLOY_ONCE_KILL_QUIET // 3600}h quiet window"), False
    record = {
        "condition": "wedged_deploy_once",
        "pid": pid,
        "age_seconds": int(age),
        "armed": armed,
        "killed_at" if armed else "observed_at": now,
        "evidence": {
            "first_seen": episode["first_seen"],
            "quiet_seconds": int(quiet),
            "log_size": log_size,
        },
    }
    if armed:
        record["outcome"] = "pending"
    _append_action(actions_log_path, record)
    if not armed:
        # Door disabled: evidence is logged and the page always sends, but
        # the process is left for the owner. The episode file stays so an
        # owner enable acts on the very next tick.
        return (f"wedged deploy-once pid {pid} alive {age / 3600:.1f}h with "
                f"a fully quiet deploy log; termination door is disabled — "
                f"acting is the owner's call (enable: write 'enabled' to "
                f"<state-root>/watchdog-kill-authority)"), True
    outcome = kill_fn(pid)
    if _kill_not_done(actions_log_path, "wedged_deploy_once", pid, outcome,
                      now):
        return f"wedged deploy-once pid {pid} not killed: {outcome}", True
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    return (f"killed wedged deploy-once pid {pid} after {age / 3600:.1f}h; "
            f"next LaunchAgent cycle retries"), True


def release_window_hold(state_root, deploy_state, now):
    """Why an undeployed tip is waiting on purpose, or None.

    The core batches self-releases: a commit younger than
    ``deploy.core_auto_release_min_interval_seconds`` after the last release
    is deferred (reason ``release_interval``), not parked. The first window
    (2026-10-27, cb948c6c) raised a silent-park card for the design working.
    """
    release = deploy_state.get("fly_core") if isinstance(deploy_state, dict) else None
    proved = release.get("proved_at") if isinstance(release, dict) else None
    if not isinstance(proved, (int, float)) or isinstance(proved, bool):
        return None
    from agentos import policy as policy_mod
    interval = policy_mod.PolicyStore(policy_mod.policy_path(state_root)).get_int(
        "deploy.core_auto_release_min_interval_seconds")
    if interval > 0 and 0 <= now - proved < interval:
        return f"release window: the next self-release is due in {int(interval - (now - proved))} s"
    return None


def _hold_age(record, cap, now):
    """Seconds a bounded hold record has run, or None outside its cap."""
    since = record.get("since") if isinstance(record, dict) else None
    if isinstance(since, (int, float)) and 0 <= now - since <= cap + 600:
        return int(now - since)
    return None


def silent_park_hold(state_root, deploy_state, now):
    """Why an undeployed tip is not a silent park, or None.

    The release window, a pending release (the image is building or the
    Machine is being replaced) and a just-finalized activation all leave the
    tip undeployed with no gate running. On 2026-10-28 the build and swap
    of ff586f61 counted as silent-park ticks and the page fired five seconds
    after the activation record landed.
    """
    state = deploy_state if isinstance(deploy_state, dict) else {}
    # The release waits on purpose, bounded: for running work (core_release),
    # or for a worker image to build or busy worker hosts (worker_release).
    age = _hold_age(state.get("idle_hold"), IDLE_HOLD_MAX_SECONDS, now)
    if age is not None:
        return f"release waits for running work ({age} s)"
    age = _hold_age(state.get("worker_hold"), WORKER_HOLD_MAX_SECONDS, now)
    if age is not None:
        return f"release waits for the worker image ({age} s)"
    # The protected check runs in the deploy child before any gate process.
    age = _hold_age(state.get("assurance_hold"), ASSURANCE_HOLD_MAX_SECONDS, now)
    if age is not None:
        return f"release runs the protected assurance check ({age} s)"
    return (release_window_hold(state_root, deploy_state, now)
            or expected_core_restart(state_root, deploy_state, now))


def evaluate_silent_park(tip, deployed, red_commit, gate_running, held=None):
    """Tip exists, is neither deployed nor the recorded red, no gate process
    is working on it, and nothing holds it on purpose: nothing will ever
    deploy it."""
    if not tip or gate_running or held:
        return None
    if tip == (deployed or "")[:len(tip)] or tip == (red_commit or "")[:len(tip)]:
        return None
    return (f"silent park: origin/main {tip} is undeployed, not marked red, "
            f"and no gate is running")


#: The core release locks. A holder of either one defers the release.
RELEASE_LOCKS = ("continuous-deploy.lock", "candidate-gate.lock")
#: One lock holder or merge gate may defer the release this long before
#: release_blocked pages; the same running Build work may defer it longer,
#: since normal Builds run 20 to 40 minutes. Mirrors the defaults of
#: detectors.release_blocked_lock_seconds and _work_seconds in
#: agentos/limit_policy.py, which the tick reads.
RELEASE_BLOCKED_SECONDS = {"lock": 15 * 60, "work": 60 * 60}
#: A release lock holder explains an undeployed tip for this long. After it,
#: silent_park pages again: an explanation needs a deadline.
LOCK_HOLD_EXPLAINS_SECONDS = 2 * 3600
#: The process roles a lock holder's command line names, first match wins.
HOLDER_ROLES = (("--child deploy", "the core release"), ("release_gate.py", "the release gate"),
                ("test_gate.py", "a merge gate"), ("nightly_gate", "the nightly gate"),
                ("serve", "serve"), ("worker", "the worker"))


def _lock_table_text():
    with open("/proc/locks") as fh:
        return fh.read()


def _proc_cmdline(pid):
    with open(f"/proc/{pid}/cmdline", "rb") as fh:
        return fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()


def holder_role(command):
    """A plain name for the process behind a lock-holder command line."""
    for marker, role in HOLDER_ROLES:
        if marker in command:
            return role
    return command[:80] or "an unknown process"


def release_lock_holders(state_root, lock_table=None, cmdline=None):
    """Live holders of the release locks as dicts (lock, pid, mode, role).

    Reads Linux's lock table without opening either lock, the way
    agentos/main_red.py does. A shared holder counts: on 2026-11-14 a
    resumed pipeline held continuous-deploy.lock in shared mode for hours.
    Waiters ("->" rows) hold nothing. No /proc (macOS) reads as no holder.
    """
    lock_table, cmdline = lock_table or _lock_table_text, cmdline or _proc_cmdline
    files = {}
    for name in RELEASE_LOCKS:
        try:
            stat = os.stat(os.path.join(state_root, name))
        except OSError:
            continue
        files[f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"] = name
    try:
        rows = lock_table().splitlines() if files else []
    except OSError:
        rows = []
    holders = []
    for row in rows:
        fields = row.split()
        if len(fields) < 6 or "->" in fields or not fields[4].isdigit():
            continue
        device = fields[5].split(":")
        key = ":".join([f"{int(device[0], 16):02x}", f"{int(device[1], 16):02x}", device[2]]) \
            if len(device) == 3 else ""
        if key not in files:
            continue
        pid = int(fields[4])
        try:
            command = cmdline(pid)
        except OSError:
            command = ""
        holders.append({"lock": files[key], "pid": pid, "role": holder_role(command),
                        "mode": "shared" if fields[3] == "READ" else "exclusive"})
    return sorted(holders, key=lambda h: (h["lock"], h["pid"]))


def describe_holder(holder):
    return f"{holder['role']} (pid {holder['pid']}) holding {holder['lock']} {holder['mode']}"


def holder_age(state_dir, name, key, now):
    """Seconds one holder ``key`` has held ``name`` without a change; None
    when nothing holds it. A new or changed holder restarts the clock."""
    path = os.path.join(state_dir, f"holder-{name}.json")
    if not key:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        return None
    prior = _read_json(path)
    since = prior.get("since") if isinstance(prior, dict) and prior.get("key") == key else None
    if not isinstance(since, (int, float)) or isinstance(since, bool) or since > now:
        since = now
        os.makedirs(state_dir, exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w") as fh:
            json.dump({"key": key, "since": now}, fh)
        os.replace(temporary, path)
    return now - since


def lock_hold_explanation(state_dir, holders, now):
    """Why a release lock holder explains an undeployed tip, or None.

    The same holders past LOCK_HOLD_EXPLAINS_SECONDS explain nothing more."""
    key = "|".join(f"{h['lock']}:{h['pid']}" for h in holders)
    age = holder_age(state_dir, "release_locks", key, now)
    if age is None or age > LOCK_HOLD_EXPLAINS_SECONDS:
        return None
    return f"{'; '.join(describe_holder(h) for h in holders)} ({int(age)} s)"


def _busy_work(state_root):
    """The ids the core release waits for (agentos.storage.deploy_state.busy)."""
    from agentos.storage import deploy_state
    return deploy_state.busy(state_root) if deploy_state.selected() else []


def release_blocker(state_root, deploy_state, holders, now, busy=None):
    """(key, plain words) for what defers the core release now, or None.

    A release in its window, under its protected check or being swapped
    in is the release at work, not a blocker. Otherwise a lock held by any
    process but the release itself blocks it (a pipeline retry or a merge
    gate), then the running work of the idle hold."""
    state = deploy_state if isinstance(deploy_state, dict) else {}
    if (release_window_hold(state_root, state, now) or expected_core_restart(state_root, state, now)
            or _hold_age(state.get("assurance_hold"), ASSURANCE_HOLD_MAX_SECONDS, now) is not None):
        return None
    others = [h for h in holders if h["role"] != "the core release"]
    if others:
        return ("lock:" + "|".join(f"{h['lock']}:{h['pid']}" for h in others),
                "; ".join(describe_holder(h) for h in others))
    if _hold_age(state.get("idle_hold"), IDLE_HOLD_MAX_SECONDS, now) is None:
        return None
    try:
        work = sorted(str(item) for item in (busy or _busy_work)(state_root))
    except Exception as exc:
        work = [f"unreadable ({type(exc).__name__})"]
    named = ", ".join(work[:5]) + (f" and {len(work) - 5} more" if len(work) > 5 else "")
    return "work:" + ",".join(work), f"running work: {named or 'none named'}"


def release_blocked_limits(state_root):
    """Seconds each kind of holder may defer the release, from the policy."""
    try:
        from agentos import policy as policy_mod
        store = policy_mod.PolicyStore(policy_mod.policy_path(state_root))
        return {kind: store.get_int(f"detectors.release_blocked_{kind}_seconds")
                for kind in RELEASE_BLOCKED_SECONDS}
    except Exception:
        return dict(RELEASE_BLOCKED_SECONDS)


def evaluate_release_blocked(state_dir, tip, deployed, red_commit, blocker, now, limits=None):
    """A release held past its holder kind's limit by one holder, or None."""
    undeployed = bool(tip) and tip not in ((deployed or "")[:len(tip)], (red_commit or "")[:len(tip)])
    key, words = blocker if undeployed and blocker else (None, None)
    age = holder_age(state_dir, "release_blocked", key, now)
    limit = (limits or RELEASE_BLOCKED_SECONDS)["work" if key and key.startswith("work:") else "lock"]
    if age is None or age < limit:
        return None
    return (f"the core release has waited {int(age // 60)} min on {words}; origin/main {tip} "
            f"is not deployed (the core runs {(deployed or 'an unknown commit')[:12]})")


_SHARD_LINE = re.compile(
    r"gate watchdog: shard (\d+) cpu_time_delta=([\d.]+)s "
    r"output_delta_bytes=(\d+)")


WEDGE_FLAT_REPORTS = 5


def evaluate_wedge(watchdog_lines):
    """A shard flat (zero output, near-zero CPU) across its last
    WEDGE_FLAT_REPORTS reports is wedged. Two proven-live 2026-08-10
    calibration points: healthy git-heavy stretches run flat for 2-4
    reports with fresh subprocess churn, while the real deadlocked-shard
    case trickled CPU with zero output for 40+."""
    per_shard = {}
    for line in watchdog_lines:
        match = _SHARD_LINE.search(line)
        if match:
            shard, cpu, out = match.groups()
            per_shard.setdefault(shard, []).append((float(cpu), int(out)))
    for shard, reports in sorted(per_shard.items()):
        last = reports[-WEDGE_FLAT_REPORTS:]
        if len(last) == WEDGE_FLAT_REPORTS and all(
                out == 0 and cpu < WEDGE_CPU_DELTA for cpu, out in last):
            return (f"gate shard {shard} flat across last "
                    f"{WEDGE_FLAT_REPORTS} watchdog reports "
                    f"(zero output, cpu deltas "
                    f"{', '.join(f'{c:.2f}s' for c, _ in last)})")
    return None


def evaluate_orphans(process_rows, now):
    """process_rows: (pid, ppid, etime_seconds, command). Flags test
    processes reparented to launchd and older than ORPHAN_MAX_AGE."""
    hits = []
    for pid, ppid, etime, command in process_rows:
        if ppid != 1 or etime is None or etime <= ORPHAN_MAX_AGE:
            continue
        if "-m unittest" in command or "test_gate.py" in command:
            hits.append(f"pid {pid} ({int(etime / 3600)}h): {command[:80]}")
    if hits:
        return "orphaned test process(es): " + "; ".join(hits)
    return None


def evaluate_orphaned_workers(process_rows):
    """process_rows: (pid, ppid, etime_seconds, command). Flags `agentos
    worker` processes reparented to launchd (ppid 1) and old enough that
    the worker's own parent-loss shutdown should already have exited it.
    Read-only: this only reports the fact, it never touches the process."""
    hits = []
    for pid, ppid, etime, command in process_rows:
        if ppid != 1 or etime is None or etime <= ORPHANED_WORKER_MIN_AGE:
            continue
        if "-m agentos worker" not in command:
            continue
        hits.append(f"pid {pid} ({int(etime)}s): {command[:80]}")
    if hits:
        return "orphaned agentos worker process(es): " + "; ".join(hits)
    return None


def evaluate_disk(free_bytes):
    try:
        from agentos.storage.runtime_health import disk_floor_bytes
        floor = disk_floor_bytes()
    except Exception:
        floor = 0
    threshold = floor + LOW_DISK_MARGIN_BYTES if floor else LOW_DISK_BYTES
    if free_bytes < threshold:
        finding = f"state root low on disk: {free_bytes / 1024 ** 3:.1f} GiB free"
        if floor:
            finding += (f"; execution floor {floor / 1024 ** 3:.1f} GiB; "
                        "below the floor Builds stop dispatching and releases defer")
        return finding
    return None


# Only recognized temporary names in explicitly configured roots are eligible.
# Even crash leftovers stay for a full day; durable data never ages into trash.
STALE_LEFTOVER_SECONDS = 24 * 3600
STALE_TEMP_PREFIXES = ("xcrun_db-", "agentos-", "aos-", "ag-local-", "ag-")
STALE_TEMP_PAGE_BYTES = 5 * 1024 ** 3
STALE_LEFTOVER_PREFIXES = ("ag-mac-source-", "agentos-prospective-")
GRAPHMART_TEMP_NAME = re.compile(r"\.?graphmart\.sqlite3\..+\.tmp\Z")
# A live analytics build writes its temporary mart continuously and holds it
# open, so three quiet hours prove a killed build. Each build leaves about
# 8 GB; at the day-long wait, restarts that cut builds off left two of them
# at once and filled /data to 89% (2026-11-25).
GRAPHMART_LEFTOVER_SECONDS = 3 * 3600
SQLITE_COMPANION_SUFFIXES = ("-journal", "-wal", "-shm")


def stale_temp_roots():
    roots = [tempfile.gettempdir(), "/private/tmp"]
    try:
        darwin = os.confstr("CS_DARWIN_USER_TEMP_DIR")
    except (ValueError, OSError, AttributeError):
        darwin = None
    if darwin:
        roots.append(darwin.rstrip("/"))
    return sorted(set(roots))


def held_paths(proc_root, *, report=print):
    """Inspect an explicit process root; unavailable processes are skipped.
    An unlistable root or unreadable descriptor target refuses cleanup."""
    try:
        pids = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError as exc:
        report(f"stale_temp inspection failed {proc_root}: {exc}")
        return None
    held = set()
    for pid in pids:
        process = os.path.join(proc_root, pid)
        fd_dir = os.path.join(process, "fd")
        try:
            links = [os.path.join(fd_dir, fd) for fd in os.listdir(fd_dir)]
        except (PermissionError, ProcessLookupError, FileNotFoundError) as exc:
            report(f"stale_temp process skipped {fd_dir}: {exc}")
            continue
        except OSError as exc:
            report(f"stale_temp inspection failed {fd_dir}: {exc}")
            return None
        for link in links + [os.path.join(process, "cwd")]:
            try:
                held.add(os.path.normpath(os.readlink(link)))
            except PermissionError as exc:
                report(f"stale_temp inspection failed {link}: {exc}")
                return None
            except OSError:
                continue  # the descriptor closed or the process exited
    return held


def _temp_names(root, report):
    try:
        return set(os.listdir(root))
    except FileNotFoundError:
        return set()
    except OSError as exc:
        report(f"stale_temp discovery failed {root}: {exc}")
        return set()


def _leftover_groups(analytics_roots, temp_roots, report):
    """SQLite companions form one eligibility group, even without the base."""
    groups = []
    for root in analytics_roots:
        names = _temp_names(root, report)
        bases = {name.removesuffix(suffix) for name in names
                 for suffix in ("",) + SQLITE_COMPANION_SUFFIXES
                 if GRAPHMART_TEMP_NAME.fullmatch(name.removesuffix(suffix))}
        groups.extend([os.path.join(root, name) for name in sorted(names)
                       if name in {base + suffix for suffix in ("",) + SQLITE_COMPANION_SUFFIXES}]
                      for base in sorted(bases))
        groups.extend([os.path.join(root, name)] for name in sorted(names)
                      if name.startswith(".staging-"))
    for root in temp_roots:
        groups.extend([os.path.join(root, name)] for name in sorted(_temp_names(root, report))
                      if name.startswith(STALE_TEMP_PREFIXES + (".staging-",)))
    protected = {os.path.realpath(root) for root in (*analytics_roots, *temp_roots)}
    return [group for group in groups if not any(_is_held(path, protected) for path in group)]


def _leftover_age(group):
    """Graphmart temporary marts and their SQLite companions age faster."""
    names = [os.path.basename(path) for path in group]
    marts = [name for name in names for suffix in ("",) + SQLITE_COMPANION_SUFFIXES
             if name.endswith(suffix) and GRAPHMART_TEMP_NAME.fullmatch(name.removesuffix(suffix) if suffix else name)]
    return GRAPHMART_LEFTOVER_SECONDS if names and len(set(marts)) == len(names) else STALE_LEFTOVER_SECONDS


def _is_held(path, held):
    # Resolve only the containing directory, never a candidate symlink.
    real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    return any(item == real or item.startswith(real + os.sep) for item in held)


class _TempEntry(str):
    """Observed pathname plus the exact tree identity checked for deletion."""
    def __new__(cls, path, snapshot):
        entry = super().__new__(cls, path)
        entry.snapshot = snapshot
        entry.parent = os.path.realpath(os.path.dirname(path))
        return entry


def _temp_snapshot(path):
    info = os.lstat(path)
    snapshot = {path: (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                       info.st_mtime_ns, info.st_ctime_ns)}
    if os.path.isdir(path) and not os.path.islink(path):
        for name in os.listdir(path):
            snapshot.update(_temp_snapshot(os.path.join(path, name)))
    return snapshot


def _observe_temp(analytics_roots, temp_roots, now, inspector, report):
    groups = _leftover_groups(analytics_roots, temp_roots, report)
    if not groups:
        return []
    try:
        held = inspector()
    except OSError as exc:
        report(f"stale_temp inspection failed: {exc}")
        return []
    if held is None:
        report("stale_temp inspection unavailable; cleanup refused")
        return []
    entries = []
    for group in groups:
        try:
            observed = [_TempEntry(path, _temp_snapshot(path)) for path in group]
            newest = max(info[4] / 1e9 for entry in observed for info in entry.snapshot.values())
            if now - newest >= _leftover_age(group) and not any(_is_held(path, held) for path in group):
                entries.extend(observed)
        except OSError as exc:
            report(f"stale_temp inspection failed {group}: {exc}")
    return sorted(entries)


def observe_stale_temp(now, *, roots, inspector, report=print):
    return _observe_temp((), roots, now, inspector, report)


def observe_stale_leftovers(state_root, now, *, temp_root, inspector, report=print):
    return _observe_temp((os.path.join(state_root, "analytics"),) if state_root else (),
                         (temp_root,) if temp_root else (), now, inspector, report)


def _tree_bytes(path):
    total = 0
    try:
        if os.path.islink(path) or os.path.isfile(path):
            return os.lstat(path).st_size
        for directory, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _temp_record(actions_log, now, message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))
    try:
        with open(actions_log, "a") as fh:
            fh.write(f"{stamp} {message}\n")
    except OSError as exc:
        print(f"stale_temp recording failed {actions_log}: {exc}", file=sys.stderr)


def sweep_stale_temp(entries, actions_log, now, *, analytics_roots, temp_roots, inspector):
    """Recheck eligibility, held paths and tree identities before removing.
    Failed or changed targets never contribute to reclamation totals."""
    report = lambda message: _temp_record(actions_log, now, message)
    current = {str(entry): entry for entry in _observe_temp(
        analytics_roots, temp_roots, now, inspector, report)} if entries else {}
    count, freed = 0, 0
    for path in dict.fromkeys(entries):
        checked = current.get(str(path))
        if not isinstance(path, _TempEntry) or checked is None:
            continue
        try:
            if (path.parent != checked.parent or path.snapshot != checked.snapshot
                    or path.snapshot != _temp_snapshot(path)):
                report(f"stale_temp changed target skipped {path}")
                continue
            size = sum(info[3] for info in checked.snapshot.values()
                       if not stat.S_ISDIR(info[2]))
            if os.path.islink(path) or not os.path.isdir(path):
                os.unlink(path)
            else:
                shutil.rmtree(path)
        except OSError as exc:
            report(f"stale_temp removal failed {path}: {exc}")
            continue
        count += 1
        freed += size
        report("stale_temp removed=" + json.dumps(str(path)) + f" bytes={size}")
    if count:
        report(f"stale_temp swept={count} bytes={freed}")
    return count, freed


def cleanup_stale_temp(*, analytics_roots, temp_roots, now, inspector, actions_log):
    """Shared watchdog/release cleanup with no ambient discovery dependencies."""
    report = lambda message: _temp_record(actions_log, now, message)
    entries = _observe_temp(analytics_roots, temp_roots, now, inspector, report)
    return sweep_stale_temp(entries, actions_log, now, analytics_roots=analytics_roots,
                            temp_roots=temp_roots, inspector=inspector)


def evaluate_stale_temp(count, freed):
    """A page only when a sweep reclaims enough to indicate an active leak."""
    if freed >= STALE_TEMP_PAGE_BYTES:
        return (f"stale temp leak: swept {count} entries, "
                f"{freed / 1024 ** 3:.1f} GiB")
    return None


RUNS_RETENTION_DAYS = 14
PLANNING_SNAPSHOT_RETENTION_DAYS = 2
SETTLED_MISSION_STATES = ("MERGED", "ALREADY_SATISFIED", "CANCELLED")


def _runs_retention_enabled(state_root):
    """True only when the owner has written "enabled" into the flag file;
    without it stale run artifacts are counted and printed, never removed."""
    try:
        with open(os.path.join(state_root, "watchdog-runs-retention")) as fh:
            return fh.read().strip() == "enabled"
    except OSError:
        return False


def _unsettled_run_ids(graph_path):
    """Run ids of missions that have not settled, read from the native graph
    of the state root that holds ``graph_path``. None when that state root
    has no native graph or the read fails (then nothing is stale). The
    retired SQLite graph is never read."""
    try:
        from pathlib import Path
        from agentos.storage.runtime import selected_config
        root = Path(graph_path).parent
        if selected_config(root) is None:
            return None
        from agentos.storage.maintenance import protected_runs
        return protected_runs(root, SETTLED_MISSION_STATES)
    except Exception:
        return None


def _stale_directories(root, protected, now, keep_days, *, skip=()):
    """Direct child directories of ``root`` older than the retention window
    whose name is neither protected nor skipped: (paths, total bytes).
    Symlinks are never candidates."""
    cutoff = now - keep_days * 86400
    stale, total = [], 0
    if not os.path.isdir(root):
        return stale, total
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        try:
            if (name in skip or name in protected or os.path.islink(path)
                    or not os.path.isdir(path)
                    or os.stat(path).st_mtime >= cutoff):
                continue
        except OSError:
            continue
        total += _tree_bytes(path)
        stale.append(path)
    return stale, total


def observe_stale_runs(state_root, graph_path, now, keep_days=RUNS_RETENTION_DAYS):
    """Run artifact folders older than the retention window that belong to
    no unsettled mission: (paths, total bytes). Unreadable graph: nothing."""
    protected = _unsettled_run_ids(graph_path)
    if protected is None:
        return [], 0
    return _stale_directories(
        os.path.join(state_root, "runs"), protected, now, keep_days)


def observe_stale_worktrees(state_root, graph_path, now, keep_days=RUNS_RETENTION_DAYS):
    """Execution worktrees (<state-root>/worktrees/<repository>/<run-id>)
    older than the window whose run belongs to no unsettled mission. Live
    runs, retained recovery candidates and every allocation of an
    unsettled mission stay, including its prepared-<run-id> checkout; an
    unreadable graph protects everything."""
    protected = _unsettled_run_ids(graph_path)
    root = os.path.join(state_root, "worktrees")
    if protected is None or not os.path.isdir(root):
        return [], 0
    protected = set(protected) | {f"prepared-{run_id}" for run_id in protected}
    stale, total = [], 0
    for repository in sorted(os.listdir(root)):
        found, size = _stale_directories(
            os.path.join(root, repository), protected, now, keep_days)
        stale.extend(found)
        total += size
    return stale, total


def _planning_jobs():
    """The planning job rows /api/v1/jobs lists; None when it cannot answer."""
    try:
        _status, _kind, body = _http_fetch("/api/v1/jobs")
        rows = json.loads(body)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("status") == "queued" and row.get("attempt", 1) > 1:
            try:
                _, _, body = _http_fetch("/api/v1/jobs/" + urllib.parse.quote(str(row["job_id"]), safe=""))
                detail = json.loads(body)
                if isinstance(detail, dict) and detail.get("attempt") == row["attempt"]:
                    row = detail
            except Exception:
                pass  # no queue clock is safer than aging the original acceptance
        result.append(row)
    return result


def _planning_job_ids(rows):
    """Planning job ids the service still lists; None when it cannot answer
    (then every snapshot stays)."""
    if rows is None:
        return None
    return {str(row.get("job_id") or row.get("id"))
            for row in rows if row.get("job_id") or row.get("id")}


def observe_stale_planning_snapshots(state_root, job_ids, now,
                                     keep_days=PLANNING_SNAPSHOT_RETENTION_DAYS):
    """Planning snapshots (<state-root>/planning-snapshots/<job-id>) older
    than the window that no listed planning job references. An unknown job
    list protects everything; the lock directory is never a candidate."""
    if job_ids is None:
        return [], 0
    return _stale_directories(
        os.path.join(state_root, "planning-snapshots"), job_ids, now,
        keep_days, skip=(".locks",))


def _planning_snapshot_facts(state_root, names):
    """The native per-folder conversation facts; None when unavailable."""
    try:
        from pathlib import Path
        from agentos.storage.maintenance import planning_snapshot_facts
        return planning_snapshot_facts(Path(state_root), names)
    except Exception:
        return None


def _conversation_finished(fact):
    """A bound conversation with no queued or running job whose Mission
    settled or which has nothing open."""
    return (isinstance(fact, dict) and bool(fact.get("conversation_root"))
            and not fact.get("active_job")
            and (fact.get("mission_state") in SETTLED_MISSION_STATES
                 or not fact.get("open_decision")))


def observe_finished_planning_snapshots(state_root, read=None):
    """Planning snapshots of any age whose conversation is finished, from
    one native read over the direct child directories. Symlinks and the lock
    directory are never candidates; an unavailable read finds nothing."""
    root = os.path.join(state_root, "planning-snapshots")
    if not os.path.isdir(root):
        return []
    folders = {}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name != ".locks" and not os.path.islink(path) and os.path.isdir(path):
            folders[name] = path
    read = _planning_snapshot_facts if read is None else read
    facts = read(state_root, sorted(folders)) if folders else None
    if not isinstance(facts, dict):
        return []
    return [path for name, path in folders.items()
            if _conversation_finished(facts.get(name))]


def merge_finished_snapshots(stale, total_bytes, finished):
    """Two-day candidates plus finished ones: (paths, total bytes, window)."""
    extra = [path for path in finished if path not in stale]
    if not extra:
        return stale, total_bytes, None
    return (sorted(stale + extra), total_bytes + sum(_tree_bytes(p) for p in extra),
            f"older than {PLANNING_SNAPSHOT_RETENTION_DAYS} days or finished")


def _backup_retain():
    try:
        from agentos.backup import BACKUP_RETAIN
        return BACKUP_RETAIN
    except Exception:
        return 8


def observe_legacy_backups(state_root, retain):
    """Completed legacy backup sets under <state-root>/backups, and the
    oldest ones beyond the existing local retention rule. Automatic backups
    stay off; this only inventories what earlier releases left behind."""
    directory = os.path.join(state_root, "backups")
    sets = []
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if (name.startswith("postgres-") and os.path.isdir(path)
                    and not os.path.islink(path)
                    and os.path.isfile(os.path.join(path, "manifest.json"))):
                sets.append(path)
    beyond = sets[:-retain] if len(sets) > retain else []
    return {"count": len(sets), "bytes": sum(_tree_bytes(p) for p in sets),
            "retain": retain, "beyond_retention": beyond,
            "beyond_bytes": sum(_tree_bytes(p) for p in beyond)}


def _worktree_owner(path):
    """The repository whose ``.git/worktrees`` entry a checkout belongs to,
    read from its ``.git`` pointer before the checkout is removed."""
    for marker in (os.path.join(path, ".git"),
                   os.path.join(path, "worktree", ".git")):
        try:
            with open(marker) as fh:
                pointer = fh.read().strip()
        except OSError:
            continue
        if not pointer.startswith("gitdir: "):
            continue
        admin = pointer[len("gitdir: "):]
        if os.path.basename(os.path.dirname(admin)) != "worktrees":
            continue
        repository = os.path.dirname(os.path.dirname(os.path.dirname(admin)))
        if os.path.isdir(os.path.join(repository, ".git")):
            return repository
    return None


def prune_retained(paths, actions_log, now, label):
    """Remove stale retained directories and append one line per removal to
    the watchdog's actions log, so every deletion has a durable record. A
    removed git checkout's stale admin entry is pruned from its repository
    afterwards, best effort."""
    removed = []
    for path in paths:
        owner = _worktree_owner(path)
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
        with open(actions_log, "a") as fh:
            fh.write(f"{now:.0f} pruned {label} {os.path.basename(path)}\n")
        if owner:
            try:
                subprocess.run(["git", "-C", owner, "worktree", "prune"],
                               check=False, timeout=60, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                pass
    return removed


def prune_runs(paths, actions_log, now):
    return prune_retained(paths, actions_log, now, "run artifacts")


def evaluate_stale_retained(stale, total_bytes, *, label, armed, prune,
                            keep_days=RUNS_RETENTION_DAYS, window=None):
    """A finding only when retention is armed and stale items remain after
    pruning. A complete prune is printed for the log and pages nobody: a card
    for "pruned 1 of 1" asked the owner to acknowledge finished work
    (2026-11-04). When disarmed the count is printed and nobody is paged."""
    if not stale:
        return None
    window = f"older than {keep_days} days" if window is None else window
    summary = f"{len(stale)} {label} {window} ({total_bytes / 1024 ** 3:.1f} GiB)"
    if not armed:
        print(f"watchdog · stale {label}: {summary}; retention disabled "
              "(write \"enabled\" to watchdog-runs-retention to prune)")
        return None
    removed = prune(stale)
    remain = len(stale) - len(removed)
    if remain <= 0:
        print(f"watchdog · stale {label}: pruned {len(removed)} of {summary}")
        return None
    return f"pruned {len(removed)} of {summary}; {remain} remain"


def evaluate_stale_runs(stale, total_bytes, *, armed, prune, keep_days=RUNS_RETENTION_DAYS):
    return evaluate_stale_retained(
        stale, total_bytes, label="run artifact folders", armed=armed,
        prune=prune, keep_days=keep_days)


def evaluate_legacy_backups(inventory, *, armed, prune):
    """Inventory line whenever legacy sets exist; the existing retention
    rule is applied only when armed and only to the sets beyond it."""
    if inventory["count"]:
        print(f"watchdog · legacy backups: {inventory['count']} sets "
              f"({inventory['bytes'] / 1024 ** 3:.1f} GiB) on disk; "
              "automatic backups stay off")
    return evaluate_stale_retained(
        inventory["beyond_retention"], inventory["beyond_bytes"],
        label="legacy backup sets", armed=armed, prune=prune,
        window=f"beyond the retention rule of {inventory['retain']}")


RESCUE_WINDOW_SECONDS = 14 * 86400
RESCUE_PAGE_COUNT = 3


def evaluate_flaky_modules(rescue_history, now):
    """A module rescued by the deploy gate's one-shot flake re-gate 3+
    times inside 14 days has earned a page: fix it or quarantine it
    (P1.D-lite guardrail, owner decision #1)."""
    counts = {}
    for entry in rescue_history if isinstance(rescue_history, list) else []:
        if not isinstance(entry, dict):
            continue
        if now - entry.get("at", 0) > RESCUE_WINDOW_SECONDS:
            continue
        for module in entry.get("rescued_modules", []):
            counts[module] = counts.get(module, 0) + 1
    hot = sorted(m for m, c in counts.items() if c >= RESCUE_PAGE_COUNT)
    if hot:
        return ("flaky module(s) rescued 3+ times in 14 days — fix or "
                "quarantine: " + ", ".join(hot))
    return None


def _idea_lifecycle(conn, idea_id):
    """Return an Idea's supersession component (the backlog claim scope)."""
    rows = conn.execute(
        "WITH RECURSIVE lifecycle(id) AS (VALUES (?) UNION "
        " SELECT e.src FROM edges e JOIN lifecycle l ON e.dst=l.id "
        "  WHERE e.type='supersedes' AND e.kind='asserted' UNION "
        " SELECT e.dst FROM edges e JOIN lifecycle l ON e.src=l.id "
        "  WHERE e.type='supersedes' AND e.kind='asserted') "
        "SELECT id FROM lifecycle", (idea_id,)).fetchall()
    return {row[0] for row in rows}


def _has_live_idea_claim(conn, lifecycle_ids):
    """SQL-backed equivalent of idea_claims.has_live_mission_claim."""
    placeholders = ",".join("?" for _ in lifecycle_ids)
    conversations = conn.execute(
        "SELECT DISTINCT n.id FROM edges e JOIN nodes n ON n.id=e.src "
        f"WHERE e.dst IN ({placeholders}) AND e.type='derived_from' "
        "AND e.kind='asserted' AND n.type='Conversation'",
        tuple(lifecycle_ids)).fetchall()
    for (conversation_id,) in conversations:
        heads = conn.execute(
            "WITH RECURSIVE revisions(id) AS (VALUES (?) UNION "
            " SELECT e.src FROM edges e JOIN revisions r ON e.dst=r.id "
            " JOIN nodes n ON n.id=e.src AND n.type='Conversation' "
            " WHERE e.type='supersedes' AND e.kind='asserted') "
            "SELECT n.id, n.payload FROM revisions r JOIN nodes n ON n.id=r.id "
            "WHERE NOT EXISTS (SELECT 1 FROM edges e JOIN nodes newer "
            " ON newer.id=e.src AND newer.type='Conversation' "
            " WHERE e.dst=n.id AND e.type='supersedes' AND e.kind='asserted')",
            (conversation_id,)).fetchall()
        for head_id, payload_text in heads:
            try:
                if json.loads(payload_text).get("status") == "failed":
                    continue
            except Exception:
                pass
            mission_ids = [row[0] for row in conn.execute(
                "SELECT n.id FROM edges e JOIN nodes n ON n.id=e.dst "
                "WHERE e.src=? AND e.type='proposes' AND e.kind='asserted' "
                "AND n.type='Mission'", (head_id,)).fetchall()]
            if not mission_ids:
                return True
            for mission_id in mission_ids:
                row = conn.execute(
                    "SELECT state FROM missions WHERE mission_id=?",
                    (mission_id,)).fetchone()
                if row is None or row[0] not in {
                        "MERGED", "ALREADY_SATISFIED", "CANCELLED"}:
                    return True
    return False


#: Every Conversation revision derived from a JSON array of Idea ids (the one
#: parameter), as the backlog claim reads them.
_CONVERSATIONS_CTE = (
    "WITH RECURSIVE convs(id) AS ("
    "SELECT c.id FROM json_each(?) idea JOIN edges d ON d.dst=idea.value "
    "AND d.type='derived_from' AND d.kind='asserted' "
    "JOIN nodes c ON c.id=d.src AND c.type='Conversation' "
    "UNION SELECT s.src FROM convs JOIN edges s ON s.dst=convs.id "
    "AND s.type='supersedes' AND s.kind='asserted' "
    "JOIN nodes c ON c.id=s.src AND c.type='Conversation') ")


def _ideas_with_build(graph_path, idea_ids):
    """Of idea_ids, those whose lifecycle has a Mission with a missions row not
    CANCELLED, read only from the snapshot; empty when it is missing or unreadable.
    Walks Conversations as _has_live_idea_claim does."""
    if graph_path is None or not idea_ids:
        return set()
    try:
        conn = sqlite3.connect(
            f"file:{os.path.abspath(graph_path)}?mode=ro", uri=True, timeout=10)
    except Exception:
        return set()
    # The head Conversation revisions' proposed Missions and their missions rows.
    query = (
        _CONVERSATIONS_CTE +
        "SELECT 1 FROM convs JOIN edges p ON p.src=convs.id "
        "AND p.type='proposes' AND p.kind='asserted' "
        "JOIN nodes mission ON mission.id=p.dst AND mission.type='Mission' "
        "JOIN missions row ON row.mission_id=mission.id "
        "WHERE row.state<>'CANCELLED' AND NOT EXISTS ("
        "SELECT 1 FROM edges later JOIN nodes c ON c.id=later.src "
        "AND c.type='Conversation' WHERE later.dst=convs.id "
        "AND later.type='supersedes' AND later.kind='asserted') LIMIT 1")
    try:
        return {idea_id for idea_id in idea_ids if conn.execute(query, (
            json.dumps(sorted(_idea_lifecycle(conn, idea_id))),)).fetchone()}
    except Exception:
        return set()
    finally:
        conn.close()


def _canary_health(payload, now):
    """Return freshness/pass health, or None for an invalid observation."""
    engine = payload.get("engine")
    observed = payload.get("observed_at")
    latency = payload.get("latency_ms")
    if not all((
            engine in CANARY_ENGINE_IDS,
            type(payload.get("passed")) is bool,
            type(observed) in (int, float),
            type(latency) is int)):
        return None
    if not math.isfinite(float(observed)) or latency < 0:
        return None
    return (payload["passed"] is True
            and 0 <= now - float(observed) < CANARY_MAX_AGE_SECONDS)


def observe_native_runway(state_root, now):
    """Read the selected project graph, failing closed on unavailable storage."""
    try:
        from pathlib import Path
        from agentos.storage.runtime import open_graph
        from agentos.storage.idea_queue_reads import actionable_nodes
        from agentos.storage.node_reads import latest_canaries
        graph = open_graph(Path(state_root))
        try:
            return {
                "active_mission_count": len(graph.mission_rows(
                    states=ACTIVE_RUNWAY_STATES, limit=1000)),
                "eligible_idea_count": min(len(actionable_nodes(graph, ())), 100),
                "healthy_engine_count": sum(
                    _canary_health(node.payload, now) is True
                    for node in latest_canaries(graph)),
            }
        finally:
            graph.close()
    except Exception:
        return {"active_mission_count": 0, "eligible_idea_count": 0,
                "healthy_engine_count": 0}


def observe_runway(graph_path, now):
    """Read canonical graph projections without mutating graph state."""
    evidence = {
        "active_mission_count": 0,
        "eligible_idea_count": 0,
        "healthy_engine_count": 0,
    }
    try:
        conn = sqlite3.connect(
            f"file:{os.path.abspath(graph_path)}?mode=ro", uri=True, timeout=10)
    except Exception:
        return evidence
    try:
        placeholders = ",".join("?" for _ in ACTIVE_RUNWAY_STATES)
        evidence["active_mission_count"] = conn.execute(
            f"SELECT count(*) FROM missions WHERE state IN ({placeholders})",
            ACTIVE_RUNWAY_STATES).fetchone()[0]
        candidates = conn.execute(
            "SELECT n.id FROM nodes n WHERE n.type='Idea' "
            "AND json_extract(n.payload, '$.status')='queued' "
            "AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.dst=n.id "
            " AND e.type='supersedes' AND e.kind='asserted') "
            "AND NOT EXISTS (SELECT 1 FROM edges e JOIN nodes c ON c.id=e.src "
            " AND c.type='Conversation' WHERE e.dst=n.id "
            " AND e.type='derived_from' AND e.kind='asserted') "
            "ORDER BY n.id DESC LIMIT 1001").fetchall()
        for (idea_id,) in candidates:
            if not _has_live_idea_claim(conn, _idea_lifecycle(conn, idea_id)):
                evidence["eligible_idea_count"] += 1
                if evidence["eligible_idea_count"] == 100:
                    break
        latest = {}
        events = conn.execute(
            "SELECT id, payload FROM nodes WHERE type='Event' "
            "AND json_extract(payload, '$.kind')='engine.canary' "
            "ORDER BY id DESC LIMIT ?", (CANARY_HYDRATION_LIMIT,)).fetchall()
        for _, payload_text in events:
            try:
                payload = json.loads(payload_text)
            except Exception:
                continue
            engine = payload.get("engine")
            health = _canary_health(payload, now)
            if health is None:
                continue
            if engine not in latest:
                latest[engine] = health
        evidence["healthy_engine_count"] = sum(latest.values())
    except (sqlite3.Error, TypeError, ValueError):
        return evidence
    finally:
        conn.close()
    return evidence


VERIFICATION_OVERRUN = "verification_overrun."


def observe_verification_overrun(graph_path, now):
    """Overrun mission id -> elapsed seconds, or None when unreadable."""
    if graph_path is None:
        return None
    try:
        from agentos.storage.worker_projects import (
            legacy_pipeline_evidence, overrun_seconds, parked)
        conn = sqlite3.connect(
            f"file:{os.path.abspath(graph_path)}?mode=ro", uri=True, timeout=10)
        try:
            rows = legacy_pipeline_evidence(conn)
        finally:
            conn.close()
    except (ImportError, sqlite3.Error):
        return None
    return {row["mission_id"]: seconds for row in rows if not parked(row)
            and (seconds := overrun_seconds(row, now)) is not None}


def _snapshot_observed_at(graph_path, now):
    """When the graph facts were read. A reused hosted export is older than
    the tick; measuring its VERIFYING rows against the tick's clock reported
    a merged e2e Build as overrunning for half an hour (2026-10-30)."""
    held = _graph_snapshot
    if graph_path is not None and graph_path == held["path"] and held["taken_at"] is not None:
        return min(now, held["taken_at"])
    return now


def evaluate_verification_overrun(state_dir, overruns):
    """One finding per overrun mission; a recovered mission's page clears."""
    if overruns is None:
        return {}
    findings = {name[len("paged-"):]: None for name in os.listdir(state_dir)
                if name.startswith("paged-" + VERIFICATION_OVERRUN)}
    for mission_id, seconds in overruns.items():
        findings[VERIFICATION_OVERRUN + mission_id] = (
            f"mission {mission_id} has been verifying for "
            f"{seconds / 60:.0f} min, past its limits.timeout_seconds; "
            "nothing was killed and the core release still waits for the "
            "Build until the stall sweep moves it to RECOVERY_REQUIRED or "
            "the 6-hour idle-hold cap passes")
    return findings


INCIDENT = "incident."
#: Incident spool components whose failures are silent unless a person looks
#: (agentos/incidents.py). Other components are counted, not paged.
INCIDENT_COMPONENTS = ("driver_advance", "driver_advance_recovery", "remedy_apply",
                       "corrective_replan", "memory_guard", "heap_ceiling")
INCIDENT_WINDOW_SECONDS = 3600


def observe_incidents(state_root, now, read=None):
    """Incident spool rows seen within the last hour, or None when the spool
    cannot be read. Without agentos.incidents there are no incidents."""
    if read is None:
        try:
            from agentos.incidents import open_incidents as read
        except ImportError:
            return []
    try:
        return list(read(state_root, window_seconds=INCIDENT_WINDOW_SECONDS, now=now))
    except Exception:
        return None


def evaluate_incidents(state_dir, rows):
    """One finding per silent-failure fingerprint seen within the hour; a
    fingerprint that goes quiet for an hour clears its page."""
    if rows is None:
        return {}
    findings = {name[len("paged-"):]: None for name in os.listdir(state_dir)
                if name.startswith("paged-" + INCIDENT)}
    for row in rows:
        if not isinstance(row, dict) or row.get("component") not in INCIDENT_COMPONENTS:
            continue
        fingerprint = str(row.get("fingerprint") or "")
        if not re.fullmatch(r"[0-9a-f]{1,64}", fingerprint):
            continue
        last = row.get("last_at")
        when = (time.strftime("%H:%M UTC", time.gmtime(last))
                if isinstance(last, (int, float)) and not isinstance(last, bool) else "an unknown time")
        detail = str(row.get("last_detail") or "")[:200]
        findings[INCIDENT + fingerprint] = (
            f"{row['component']} failed: {row.get('cause') or 'unknown cause'}; "
            f"{row.get('count_24h', row.get('count'))} times in 24 h ({row.get('count')} in all), "
            f"last at {when} on mission {row.get('last_mission_id') or 'none recorded'}"
            + (f"; last detail: {detail}" if detail else ""))
    return findings


# The runway classification already defines which Builds are active.
STALLED_REVIEWING_SECONDS = 25 * 60
STALLED_APPROVED_SECONDS = STALLED_APPROVED_WAITING_SECONDS = 75 * 60
STALLED_RUNNING_SECONDS = STALLED_VERIFYING_SECONDS = STALLED_DRAFT_READY_SECONDS = 75 * 60
STALLED_BUILD_LIMITS = {state: STALLED_REVIEWING_SECONDS if state == "REVIEWING" else 75 * 60
                        for state in ACTIVE_RUNWAY_STATES}
OWNER_WAIT_SECONDS = 10 * 60
QUEUED_PLANNING_SECONDS = 25 * 60
FAILED_PLANNING_WINDOW_SECONDS = 24 * 3600
CORE_STALL_FAMILIES = ("stalled_build", "driver_failure", "owner_wait", "queued_planning")


def _epoch_seconds(text):
    if type(text) in (int, float):
        return float(text) if math.isfinite(text) else None
    try:
        stamp = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _stall_graph(graph_path):
    """Read current Build state, transition evidence and current owner cards together."""
    if graph_path is None:
        return None
    try:
        with contextlib.closing(sqlite3.connect(
                f"file:{os.path.abspath(graph_path)}?mode=ro", uri=True, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            # Only the rows this reads: workflow transitions among Events, and
            # the edge types below. Loading every Event and every edge took
            # the watchdog past its 3 GB memory limit in under a minute once
            # the workspace export started succeeding (2026-11-25).
            nodes = {row["id"]: dict(row) for row in conn.execute(
                "SELECT * FROM nodes WHERE type IN ('Mission','Decision','Answer') OR "
                "(type='Event' AND json_extract(payload,'$.kind')='workflow.transition')")}
            for node in nodes.values():
                node["payload"] = json.loads(node["payload"])
            edges = conn.execute("SELECT src,dst,type FROM edges WHERE kind='asserted' "
                                 "AND type IN ('answers','supersedes','produced','decides')").fetchall()
            closed = {e["dst"] for e in edges if e["type"] in ("answers", "supersedes")}
            transitions, targets = {}, {}
            for edge in edges:
                node = nodes.get(edge["dst"], {})
                payload = node.get("payload", {})
                if edge["type"] == "produced" and payload.get("kind") == "workflow.transition":
                    at = _epoch_seconds(payload.get("at"))
                    if at is not None:
                        transitions.setdefault(edge["src"], []).append((at, node["id"], payload.get("state")))
                if edge["type"] == "decides":
                    targets.setdefault(edge["src"], []).append(edge["dst"])
            builds = {}
            for row in conn.execute("SELECT * FROM missions"):
                build = dict(row)
                mission_id = build["mission_id"]
                previous, since, latest = None, None, None
                for at, _, state in sorted(transitions.get(mission_id, [])):
                    if state != previous:
                        since = at
                    previous, latest = state, at
                build["since"] = since if previous == build["state"] else None
                build["latest_transition"] = latest
                build["payload"] = nodes.get(mission_id, {}).get("payload", {})
                builds[mission_id] = build
            cards = []
            for identity, node in nodes.items():
                payload = node["payload"]
                if (node["type"] != "Decision" or identity in closed
                        or payload.get("kind") in ("operator_attention", "deploy_gate_red", "worker_heartbeat_stale")
                        or payload.get("withdrawn_at") or payload.get("superseded_by")
                        or not any(isinstance(option, str) and option.strip()
                                   for option in payload.get("options", []))):
                    continue
                created = _epoch_seconds(node.get("created_at")) or _ulid_seconds(identity)
                cards.append({"decision_id": identity, "created_at": created,
                              "mission_id": next((t for t in targets.get(identity, [])
                                                  if nodes.get(t, {}).get("type") == "Mission"), None),
                              "title": payload.get("title") or "owner decision"})
            return {"builds": builds, "cards": cards}
    except (sqlite3.Error, ValueError, TypeError):
        return None


def _waiting_build(mission_id, state, blocked_reason, project, elapsed):
    return {"mission_id": str(mission_id), "state": state,
            "project": os.path.basename(str(project).rstrip("/")) if project else "unknown project",
            "minutes": int(elapsed // 60), "blocked_reason": blocked_reason or "none recorded"}


def _stalled_builds(graph, now):
    result = []
    for identity, build in graph["builds"].items():
        since, state = build["since"], build["state"]
        if state not in STALLED_BUILD_LIMITS or since is None or now - since <= STALLED_BUILD_LIMITS[state]:
            continue
        payload = build["payload"]
        repository = payload.get("repository") or {}
        project = (repository.get("slug") or repository.get("root") if isinstance(repository, dict)
                   else repository) or payload.get("project_id")
        result.append({**_waiting_build(identity, state, build.get("blocked_reason"), project, now - since),
                       "since": since})
    return sorted(result, key=lambda row: row["mission_id"])


def observe_stalled_builds(graph_path, now):
    graph = _stall_graph(graph_path)
    return None if graph is None else _stalled_builds(graph, now)


def _owner_waits(graph, now):
    return [{**card, "minutes": int((now - card["created_at"]) // 60)} for card in graph["cards"]
            if card["created_at"] is not None and now - card["created_at"] > OWNER_WAIT_SECONDS]


def observe_owner_waits(graph_path, now):
    graph = _stall_graph(graph_path)
    return None if graph is None else _owner_waits(graph, now)


def evaluate_owner_wait(waiting):
    if not waiting:
        return None
    return (f"{len(waiting)} unanswered owner Decision(s); nothing was answered: "
            + "; ".join(f"{card['decision_id']} for {card.get('mission_id') or 'no Build'} "
                        f"for {card['minutes']} min" for card in waiting))


def evaluate_stalled_build(stalled):
    if not stalled:
        return None
    return (f"{len(stalled)} Build(s) past their state limit; nothing was retried or cancelled: "
            + "; ".join(f"{build['mission_id']} in {build['project']} {build['state']} "
                        f"for {build['minutes']} min (blocked: {build['blocked_reason']})"
                        for build in stalled))


def _queued_since(row):
    attempt = row.get("attempt", 1)
    if attempt == 1:
        return _epoch_seconds(row.get("accepted_at"))
    retries = [item.get("retried_at") for item in row.get("automatic_retries", [])
               if item.get("attempt") == attempt]
    return _epoch_seconds(row.get("queued_at")) or max(
        (at for value in retries if (at := _epoch_seconds(value)) is not None), default=None)


def observe_queued_planning_jobs(rows, now):
    if rows is None:
        return None
    from agentos.planning_retry_transient import PLANNING_KINDS
    return [{"job_id": row["job_id"], "since": since, "attempt": row.get("attempt", 1),
             "minutes": int((now - since) // 60)} for row in rows
            if row.get("kind") in PLANNING_KINDS and row.get("status") == "queued"
            and row.get("started_at") is None and (since := _queued_since(row)) is not None
            and now - since > QUEUED_PLANNING_SECONDS]


def _driver_failures(state_root, prior, graph):
    """Keep each incident until progress proves recovery; silence is not recovery."""
    from agentos.incidents import _entries
    from agentos.log_signals import redact_line
    failures = {row["id"]: row for row in prior}
    for name in ("spool.jsonl", "spool.1.jsonl"):
        try:
            with open(os.path.join(state_root, "incidents", name)):
                pass
        except FileNotFoundError:
            pass  # an unwritten spool is a healthy empty incident history
    occurrences = {}
    for _, at, entry in _entries(state_root):
        if entry.get("component") != "driver_advance":
            continue
        digest = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[:24]
        occurrences[digest] = occurrences.get(digest, 0) + 1
        identity = f"{digest}-{occurrences[digest]}"
        failures[identity] = {"id": identity, "at": at, "mission_id": entry.get("mission_id"),
                              "cause": redact_line(str(entry.get("cause") or "unknown")),
                              "detail": redact_line(str(entry.get("detail") or ""))[:500]}
    if graph is not None:
        for identity, failure in list(failures.items()):
            build = graph["builds"].get(failure.get("mission_id"))
            if (build and build["state"] not in ("FAILED", "RECOVERY_REQUIRED")
                    and (build["since"] or 0) > failure["at"]):
                del failures[identity]
    return list(failures.values())


def _queued_observations(jobs, previous, now):
    """A missing retry timestamp has a durable, attempt-scoped observed lower bound."""
    if jobs is None:
        return None, previous
    clocks, observed = {}, []
    for row in jobs:
        item = dict(row)
        if row.get("status") == "queued" and row.get("started_at") is None:
            key = str(row.get("job_id")) + ":" + str(row.get("attempt", 1))
            since = _queued_since(row)
            if since is None:
                since = previous.get(key, now)
                item["queue_clock_incomplete"] = now - since <= QUEUED_PLANNING_SECONDS
                item["queued_at"] = since
            clocks[key] = since
        observed.append(item)
    return observed, clocks


def _personal_recovery(build):
    if not build:
        return False
    from agentos.recovery_policy import _EXHAUSTED_MARKERS
    from agentos.storage.worker_projects import parked
    return parked(build) or any(marker in str(build.get("blocked_reason") or "") for marker in _EXHAUSTED_MARKERS)


def core_stall_findings(state_root, state_dir, graph_path, jobs, now, pager):
    """Observe all four families and page only evidence-backed personal actions."""
    from agentos.log_signals import redact_line
    from agentos.planning_retry_transient import PLANNING_KINDS
    observed_at = _snapshot_observed_at(graph_path, now)
    graph = _stall_graph(graph_path)
    fresh_graph = graph is not None and now - observed_at <= 5 * 60
    prior = _read_json(os.path.join(state_dir, "status.json")).get("context", {}).get("core_stalls", {})
    jobs, queue_clocks = _queued_observations(jobs, prior.get("queue_clocks", {}), now)
    try:
        failures = _driver_failures(state_root, prior.get("driver_failures", []), graph if fresh_graph else None)
        incident_available = True
    except (OSError, TypeError, ValueError):
        failures, incident_available = prior.get("driver_failures", []), False
    rows = {"stalled_build": _stalled_builds(graph, observed_at) if graph else [],
            "owner_wait": _owner_waits(graph, observed_at) if graph else [],
            "driver_failure": failures, "queued_planning": observe_queued_planning_jobs(jobs, now) or []}
    availability = {"stalled_build": fresh_graph, "owner_wait": fresh_graph,
                    "driver_failure": fresh_graph and incident_available, "queued_planning": jobs is not None}
    if graph:
        availability["stalled_build"] &= all(b["since"] is not None for b in graph["builds"].values()
                                                if b["state"] in STALLED_BUILD_LIMITS)
        availability["owner_wait"] &= all(c["created_at"] is not None for c in graph["cards"])
    if jobs is not None:
        availability["queued_planning"] &= all(_queued_since(j) is not None and not j.get("queue_clock_incomplete") for j in jobs
            if j.get("kind") in PLANNING_KINDS and j.get("status") == "queued" and j.get("started_at") is None)
    findings, observations, entities = {}, {}, {}
    for family, items in rows.items():
        observations[family] = {"status": "available" if availability[family] else "unavailable", "findings": items}
        message = "; ".join(redact_line(json.dumps(item, sort_keys=True)) for item in items)
        findings[family] = message or (None if availability[family] else "observation unavailable or stale")
        for item in items:
            entity = ("build:" + item["mission_id"] if item.get("mission_id") else
                      "decision:" + item["decision_id"] if family == "owner_wait" else
                      "job:" + item["job_id"] if family == "queued_planning" else "failure:" + item["id"])
            entities.setdefault(entity, []).append((family, item))
    # Existing pager stamps provide durable episode identity and accepted-delivery dedupe.
    # Retain stamps through unknown observations and through overlapping findings.
    episode_sources = dict(prior.get("episode_sources", {}))
    active = set()
    for entity, items in entities.items():
        key = "core_action." + hashlib.sha256(entity.encode()).hexdigest()[:32]
        active.add(key)
        episode_sources[key] = sorted(set(episode_sources.get(key, [])) | {family for family, _ in items})
        owner = next((item for family, item in items if family == "owner_wait"), None)
        build = graph["builds"].get(entity.removeprefix("build:")) if graph else None
        personal = owner or _personal_recovery(build)
        if personal and not owner and graph:
            owner = next((card for card in graph["cards"] if entity == "build:" + str(card.get("mission_id"))), None)
        if personal and fresh_graph:
            message = (f"Answer owner Decision {owner['decision_id']} for {entity}" if owner else
                       f"{entity} requires personal recovery: {build.get('blocked_reason') or 'RECOVERY_REQUIRED'}")
            pager.page(key, redact_line(message), once=True)
    # Replacing a card does not end an outstanding Build episode, even while
    # the new card is still below the owner-wait finding's age threshold.
    for card in graph["cards"] if graph else []:
        entity = "build:" + card["mission_id"] if card.get("mission_id") else "decision:" + card["decision_id"]
        active.add("core_action." + hashlib.sha256(entity.encode()).hexdigest()[:32])
    for name in os.listdir(state_dir):
        key = name[6:]
        sources = episode_sources.get(key, CORE_STALL_FAMILIES)
        if (name.startswith("paged-core_action.") and key not in active
                and all(availability[family] for family in sources) and pager.clear(key)):
            episode_sources.pop(key, None)
    return findings, {"observations": observations, "driver_failures": failures,
                      "episode_sources": episode_sources, "queue_clocks": queue_clocks}


def _finished_at(row):
    try:
        return float(row.get("finished_at"))
    except (TypeError, ValueError):
        return None


def _job_association(row):
    association = row.get("association")
    if not isinstance(association, dict) or not association.get("id"):
        return None
    return str(association.get("type") or "unknown"), str(association["id"])


def _retried_automatically(row, now):
    """Whether agentos.planning_retry_transient would still retry this error
    row; it owns the rule (codes, attempt ceilings, the readiness window)."""
    from agentos.planning_retry_transient import will_retry
    return will_retry(row, now)


def _submitted_at(row, finished):
    """When the job was first accepted; a retry moves finished_at but not this,
    so a success that answered the first failure still counts (2026-11-02)."""
    try:
        return float(row.get("accepted_at"))
    except (TypeError, ValueError):
        return finished


ALREADY_PLANNED = "queued_idea.already_planned"


def observe_failed_planning_jobs(rows, now, graph_path=None):
    """Planning jobs left waiting on a person, or None when the jobs list is
    unreadable.

    A row counts when its kind is a planning kind, it ended in error within
    FAILED_PLANNING_WINDOW_SECONDS, it was not dismissed, the transient retry
    sweep will not retry it, and no later job for the same association
    (type, id) finished done. A plan_queued_idea row refused with
    queued_idea.already_planned for an idea association is left out when the
    read-only graph snapshot at graph_path shows a Mission in that idea's
    lifecycle whose missions row is not CANCELLED; a missing or unreadable
    snapshot keeps it."""
    if rows is None:
        return None
    from agentos.planning_retry_transient import PLANNING_KINDS
    succeeded = {}
    for row in rows:
        association, finished = _job_association(row), _finished_at(row)
        if row.get("status") == "done" and association and finished is not None:
            succeeded[association] = max(finished, succeeded.get(association, finished))
    failed = []
    for row in rows:
        association, finished = _job_association(row), _finished_at(row)
        if (row.get("kind") not in PLANNING_KINDS or row.get("status") != "error"
                or row.get("dismissed_at") or finished is None
                or now - finished > FAILED_PLANNING_WINDOW_SECONDS
                or (association in succeeded and succeeded[association] > _submitted_at(row, finished))
                or _retried_automatically(row, now)):
            continue
        error = row.get("error") if isinstance(row.get("error"), dict) else {}
        code = str(error.get("code") or "unknown")
        planned_idea = (association[1] if row["kind"] == "plan_queued_idea"
                        and code == ALREADY_PLANNED and association
                        and association[0] == "idea" else None)
        failed.append((planned_idea, {
            "job_id": str(row.get("job_id") or row.get("id")), "kind": row["kind"],
            "association": " ".join(association) if association else "no association",
            "code": code}))
    built = _ideas_with_build(
        graph_path, {idea for idea, _ in failed if idea is not None})
    return [job for idea, job in failed if idea is None or idea not in built]


def evaluate_failed_planning_job(failed):
    """One message naming every failed planning job; None when none waits."""
    if not failed:
        return None
    return (f"{len(failed)} planning job(s) failed and will not be retried automatically; "
            "nothing was retried, cancelled or dismissed: "
            + "; ".join(f"{job['job_id']} {job['kind']} for {job['association']} ({job['code']})"
                        for job in failed))


STRANDED_PLANNING_SECONDS = 3600
#: A newer Conversation or Mission in the family means planning moved recently.
STRANDED_QUIET_SECONDS = 1800
STRANDED_PLANNING_LIMIT = 50


def _ulid_seconds(identity):
    """The creation time a ULID id carries in its first ten characters."""
    from agentos.ids import _CROCKFORD
    value = 0
    for char in str(identity)[:10].upper():
        if char not in _CROCKFORD:
            return None
        value = value * 32 + _CROCKFORD.index(char)
    return value / 1000


def _idea_family(conn, lifecycle_ids):
    """Every Conversation revision of an Idea lifecycle and the missions-row
    state of each Mission they proposed (None without a row)."""
    conversations = {row[0] for row in conn.execute(
        _CONVERSATIONS_CTE + "SELECT id FROM convs", (json.dumps(sorted(lifecycle_ids)),))}
    missions = dict(conn.execute(
        "SELECT p.dst, row.state FROM json_each(?) conv JOIN edges p ON p.src=conv.value "
        "AND p.type='proposes' AND p.kind='asserted' "
        "JOIN nodes m ON m.id=p.dst AND m.type='Mission' "
        "LEFT JOIN missions row ON row.mission_id=p.dst",
        (json.dumps(sorted(conversations)),)).fetchall())
    return conversations, missions


def _asks_owner(conn, conversations):
    """Whether the newest Conversation waits on the owner's answer to a
    planner question batch: an owner wait, not stranded planning."""
    if not conversations:
        return False
    return conn.execute(
        "SELECT 1 FROM nodes WHERE id=? AND type='Conversation' "
        "AND json_extract(payload,'$.planning_interview.question_batch') IS NOT NULL "
        "AND json_extract(payload,'$.planning_interview.owner_answer') IS NULL",
        (max(conversations),)).fetchone() is not None


def observe_stranded_planning(graph_path, job_rows, now):
    """Ideas left in planning that nothing will move, or None when the
    snapshot or the jobs list is unreadable.

    A head Idea counts when its planning revision is older than
    STRANDED_PLANNING_SECONDS, no queued or running job names its lifecycle,
    a Conversation of it or one of its Missions, every Mission it proposed has
    a final missions row, and nothing in its family is newer than
    STRANDED_QUIET_SECONDS. The Brain's plan_queued_idea is refused
    queued_idea.already_planned for such an Idea, so it waits on a person
    (E20 sat in planning for 6 h on 2026-11-08). Ages come from the ULID ids.
    An Idea whose newest Conversation waits on the owner's answer, or whose
    family a failed_planning_job finding already names, is left out
    (2026-11-14: one owner question batch read as stranded for 80 min)."""
    if graph_path is None or job_rows is None:
        return None
    from agentos.ids import ulid_time_prefix
    from agentos.transitions import FINAL_STATES
    active = {str(row["association"]["id"]) for row in job_rows
              if row.get("status") in ("queued", "running")
              and isinstance(row.get("association"), dict) and row["association"].get("id")}
    named = {job["association"].split(" ", 1)[-1]
             for job in observe_failed_planning_jobs(job_rows, now, graph_path) or ()}
    try:
        conn = sqlite3.connect(
            f"file:{os.path.abspath(graph_path)}?mode=ro", uri=True, timeout=10)
    except Exception:
        return None
    try:
        heads = conn.execute(
            "SELECT n.id FROM nodes n WHERE n.type='Idea' AND n.id < ? "
            "AND json_extract(n.payload,'$.status')='planning' AND NOT EXISTS ("
            " SELECT 1 FROM edges s JOIN nodes l ON l.id=s.src AND l.type='Idea' "
            " WHERE s.dst=n.id AND s.type='supersedes' AND s.kind='asserted') "
            "ORDER BY n.id LIMIT ?",
            (ulid_time_prefix(int((now - STRANDED_PLANNING_SECONDS) * 1000)),
             STRANDED_PLANNING_LIMIT)).fetchall()
        stranded = []
        for (idea_id,) in heads:
            lifecycle = _idea_lifecycle(conn, idea_id)
            conversations, missions = _idea_family(conn, lifecycle)
            family = lifecycle | conversations | set(missions)
            if ((active | named) & family or _asks_owner(conn, conversations)
                    or any(state not in FINAL_STATES for state in missions.values())
                    or any((_ulid_seconds(node) or now) > now - STRANDED_QUIET_SECONDS
                           for node in family)):
                continue
            stranded.append({"idea_id": idea_id,
                             "hours": int((now - _ulid_seconds(idea_id)) // 3600)})
        return stranded
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def evaluate_stranded_planning(stranded):
    """One message naming every stuck planning Idea; None when none is stuck."""
    if not stranded:
        return None
    return (f"{len(stranded)} Idea(s) stuck in planning with no planning job and no live Build; "
            "nothing was re-queued or retired: "
            + "; ".join(f"{idea['idea_id']} for {idea['hours']} h" for idea in stranded))


def evaluate_empty_runway(state_dir, evidence, now):
    """Age one continuous qualifying episode; elapsed time only pages."""
    path = os.path.join(state_dir, "episode-empty_runway.json")
    qualified = (
        evidence["active_mission_count"] == 0
        and evidence["eligible_idea_count"] > 0
        and evidence["healthy_engine_count"] > 0)
    if not qualified:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None, 0
    episode = _read_json(path)
    started_at = episode.get("started_at")
    if not isinstance(started_at, (int, float)) or started_at > now:
        started_at = now
        with open(path, "w") as fh:
            json.dump({"started_at": started_at}, fh)
    age = max(0, now - started_at)
    if age <= EMPTY_RUNWAY_MIN_AGE:
        return None, int(age)
    message = (
        f"empty execution runway for {int(age / 60)} min: "
        f"active_missions={evidence['active_mission_count']} "
        f"eligible_ideas={evidence['eligible_idea_count']} "
        f"healthy_engines={evidence['healthy_engine_count']}")
    return message, int(age)


def is_worker_command(command):
    """True only for the worker itself: `-m agentos worker`, or a
    core_supervisor child whose `--child` argument is exactly `worker`."""
    if "-m agentos worker" in command:
        return True
    if "-m agentos.core_supervisor" not in command:
        return False
    args = command.split()
    return any(flag == "--child" and value == "worker"
               for flag, value in zip(args, args[1:]))


def _stalled_tick(heartbeat, now):
    """(tick_age, build_count) of a fresh heartbeat whose Driver loop is
    stalled with Builds active, else None."""
    at, tick = heartbeat.get("at"), heartbeat.get("driver_last_tick_at")
    count = heartbeat.get("active_build_count")
    numbers = (at, tick, count)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in numbers):
        return None
    if now - at > HEARTBEAT_MAX_AGE or now - tick <= WORKER_LOOP_STALL_SECONDS or count <= 0:
        return None
    return now - tick, count


def evaluate_worker_loop_stalled(state_dir, heartbeat, process_rows, now,
                                 signal_fn, actions_log_path, dump_log_path):
    """A live worker whose Driver loop stopped ticking while Builds are
    active. The first tick of an episode sends one SIGUSR1 to a verified
    worker pid so faulthandler writes its thread stacks; nothing else is
    ever sent, and nothing more until the episode clears."""
    path = os.path.join(state_dir, "episode-worker_loop_stalled.json")
    stalled = _stalled_tick(heartbeat, now)
    if stalled is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return None
    age, count = stalled
    pid = heartbeat.get("pid")
    episode = _read_json(path)
    if not isinstance(episode.get("started_at"), (int, float)):
        episode = {"started_at": now, "pid": pid, "dump_sent": False}
        # Written before the signal so a crash mid-tick never sends twice.
        with open(path, "w") as fh:
            json.dump(episode, fh)
        commands = [command for row_pid, _ppid, _etime, command in process_rows
                    if row_pid == pid]
        if isinstance(pid, int) and commands and is_worker_command(commands[0]):
            _append_action(actions_log_path, {
                "condition": "worker_loop_stalled", "pid": pid,
                "action": "SIGUSR1", "at": now})
            try:
                signal_fn(pid, signal.SIGUSR1)
                episode["dump_sent"] = True
            except (ProcessLookupError, PermissionError):
                pass
            with open(path, "w") as fh:
                json.dump(episode, fh)
    if episode.get("dump_sent"):
        dump = (f"one SIGUSR1 was sent to pid {episode.get('pid')}; "
                f"its thread stacks are in {dump_log_path}")
    else:
        dump = (f"no thread dump was taken (pid {episode.get('pid')} was not "
                f"signalled); dumps would land in {dump_log_path}")
    return (f"worker Driver loop has not ticked for {int(age)}s with "
            f"{count} active Build(s); {dump}; restarting the worker is a "
            "person's decision")


class _AssetParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        wanted = {"script": "src", "link": "href"}.get(tag)
        if not wanted:
            return
        for name, value in attrs:
            if name == wanted and value and value.startswith("/"):
                self.assets.append(value.split("?")[0])


def extract_assets(html_text):
    parser = _AssetParser()
    parser.feed(html_text)
    return sorted(set(parser.assets))


def check_front_door(fetch):
    """fetch(path) -> (status, content_type, body_bytes). Returns the first
    broken page/asset finding, else None."""
    for page in ("/", "/work"):
        try:
            status, _, body = fetch(page)
        except Exception as exc:
            return f"front door dead: GET {page} failed ({exc})"
        if status != 200 or not body:
            return f"front door dead: GET {page} -> {status}"
        for asset in extract_assets(body.decode("utf-8", "replace")):
            try:
                a_status, a_type, a_body = fetch(asset)
            except Exception as exc:
                return f"front door broken: {page} references {asset} ({exc})"
            expected = {"js": "javascript", "css": "css"}.get(
                asset.rsplit(".", 1)[-1])
            if a_status != 200 or not a_body or (
                    expected and expected not in (a_type or "")):
                return (f"front door broken: {page} references {asset} "
                        f"-> {a_status} {a_type}")
    return None


def _product_deployment(response, now):
    """Identity from a fresh readiness response, never from a repository HEAD."""
    status, _, body = response
    if status != 200:
        raise ValueError("readiness_unavailable")
    payload = json.loads(body)
    identity = payload.get("deployment")
    if (payload.get("status") != "ready" or not isinstance(identity, dict)
            or set(identity) != {"commit", "tree", "image_digest", "machine_id", "instance_id"}
            or any(not isinstance(identity[key], str) or not re.fullmatch(r"[0-9a-f]{40}", identity[key])
                   for key in ("commit", "tree"))
            or not isinstance(identity["image_digest"], str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity["image_digest"])
            or any(not isinstance(identity[key], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity[key])
                   for key in ("machine_id", "instance_id"))):
        raise ValueError("deployment_identity_missing")
    try:
        observed = datetime.fromisoformat(str(payload["observed_at"]).replace("Z", "+00:00"))
        if observed.tzinfo is None or not -5 <= now - observed.timestamp() <= PRODUCT_READING_MAX_AGE:
            raise ValueError("readiness_stale")
    except (KeyError, TypeError, OverflowError):
        raise ValueError("readiness_stale") from None
    return identity


#: A readiness failure this soon after a core self-release handed its Machine
#: to the watcher, or this soon after the new core finalized, is the
#: restart itself: every merge on 2026-10-27 raised a "serve readiness"
#: card for an outage that was the release working as designed.
EXPECTED_RESTART_SECONDS = 15 * 60
#: Mirrors agentos.core_release.IDLE_HOLD_MAX_SECONDS (no import: the
#: watchdog must load when the package cannot).
IDLE_HOLD_MAX_SECONDS = 6 * 3600
#: Mirrors agentos.worker_release.HOLD_MAX_SECONDS.
WORKER_HOLD_MAX_SECONDS = 2 * 3600
#: Mirrors agentos.core_release.ASSURANCE_HOLD_MAX_SECONDS.
ASSURANCE_HOLD_MAX_SECONDS = 2 * 3600


def expected_core_restart(state_root, deploy_state, now):
    """Why a readiness failure is an expected self-release restart, or None."""
    if os.path.isfile(os.path.join(state_root, "fly-core-pending-release.json")):
        return "core release pending: the Machine is being replaced"
    release = deploy_state.get("fly_core") if isinstance(deploy_state, dict) else None
    proved = release.get("proved_at") if isinstance(release, dict) else None
    if isinstance(proved, (int, float)) and 0 <= now - proved <= EXPECTED_RESTART_SECONDS:
        return f"core release activated {int(now - proved)} s ago"
    return None


_e2e_module = None


def e2e_check_module():
    """tools/e2e_check.py, loaded once beside this file (the core loads the watchdog by path)."""
    global _e2e_module
    if _e2e_module is None:
        import importlib.util
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "e2e_check.py")
        spec = importlib.util.spec_from_file_location("core_e2e_check", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _e2e_module = module
    return _e2e_module


def observe_e2e_check(state_root, now):
    """Advance the hourly end-to-end check one step; never raises."""
    try:
        module = e2e_check_module()
        summary = module.tick(state_root, now)
        return summary, module.page(summary)
    except Exception as exc:
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:200]}, None


def observe_factory_report(state_root, now):
    """The /pulse report's freshness, and whether its daily refresh runs now; never raises."""
    try:
        from agentos.pulse import pulse_snapshot
        from agentos.storage.report_walks import DIRECTORY, TIME_LIMIT_SECONDS
        snapshot = pulse_snapshot(state_root, now=datetime.fromtimestamp(now, timezone.utc))
        directory = os.path.join(state_root, DIRECTORY)
        names = os.listdir(directory) if os.path.isdir(directory) else []
        statuses = [_read_json(os.path.join(directory, name)) for name in names
                    if name.startswith("factory-") and name.endswith(".status.json")]
        # A walk past its time limit was stopped, whatever its file still says.
        running = any(status.get("state") == "running"
                      and now - float(status.get("started") or 0) < TIME_LIMIT_SECONDS["factory"]
                      for status in statuses)
        return {"status": snapshot["status"], "reason": snapshot["reason"],
                "age_seconds": snapshot["age_seconds"], "running": running}
    except Exception as exc:
        print(f"factory report unobserved: {type(exc).__name__}", file=sys.stderr)
        return None


#: The factory_report finding when nothing observed proves a change either
#: way: the finding is left unset, so an open page neither repeats nor clears.
HOLD = object()


def factory_report_finding(observation):
    """The factory_report finding: a message, None (recovered) or HOLD.

    An unreadable report, or a refresh still running while the report is not
    ready, proves neither recovery nor a new failure. Recording None there
    cleared an open page with the report still stale (2026-11-08 review).
    """
    if observation is None or (observation["running"] and observation["status"] != "ready"):
        return HOLD
    return evaluate_factory_report(observation)


def evaluate_factory_report(observation):
    """Page when the daily factory report behind /pulse stops refreshing.

    The reports plane refreshes it every 24 h; Pulse calls it stale after 36 h.
    It stopped unnoticed for four weeks when the core moved to Fly (2026-10-09).
    """
    if observation["status"] == "ready":
        return None
    runbook = "see docs/runbooks/stale-factory-report.md"
    if observation["status"] == "stale":
        return (f"factory report is {int(observation['age_seconds'] or 0) // 3600} h old; the daily "
                f"refresh in the reports plane has not finished for 36 h; {runbook}")
    return (f"factory report unavailable ({observation['reason']}); the daily refresh in the reports "
            f"plane has not written one; {runbook}")


def readiness_finding_unless_expected(finding, expected):
    """An expected restart is not a page; the finding is kept only with no reason."""
    return None if finding and expected else finding


def _latency_only_readiness(status, body):
    if status != 503:
        return False
    try:
        payload = json.loads(body)
        build, dependencies = payload.get("build"), payload.get("critical_dependencies")
        return (payload.get("latency_slo") == "failed" and isinstance(build, dict)
                and build.get("exact") is True and isinstance(dependencies, dict)
                and all(value in ("ready", "complete", "healthy", "degraded", "fresh")
                        for value in dependencies.values()))
    except (ValueError, TypeError, AttributeError):
        return False


def observe_front_door(fetch, now):
    """Run the existing product check between two readings of the same instance."""
    started = time.monotonic()
    result = {"readiness_finding": None, "probe": "answered", "finding": None, "slow": False}
    reading = {"schema": PRODUCT_READING_SCHEMA, "condition": "front_door",
               "definition": dict(FRONT_DOOR_DEFINITION), "target": None,
               "status": "unavailable", "finding": None, "reason": "readiness_unavailable",
               "started_at": now, "observed_at": now}
    result["reading"] = reading
    try:
        before = fetch("/api/v1/readiness")
        if before[0] != 200:
            result["slow"] = _latency_only_readiness(before[0], before[2])
            raise ValueError(f"HTTP {before[0]}")
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            with contextlib.suppress(Exception):
                result["slow"] = _latency_only_readiness(exc.code, exc.read())
        result["readiness_finding"] = f"serve not ready: {exc}"
        return result
    except ValueError as exc:
        result["readiness_finding"] = f"serve not ready: {exc}"
        return result
    except Exception as exc:
        result["probe"] = "no_answer"
        result["readiness_finding"] = f"serve unreachable: {exc}"
        return result
    # Paging still uses the actual check even when an older Serve has no identity.
    result["finding"] = reading["finding"] = check_front_door(fetch)
    try:
        after = fetch("/api/v1/readiness")
        finished = now + time.monotonic() - started
        if finished - now > PRODUCT_READING_MAX_AGE:
            raise ValueError("readiness_stale")
        first, last = _product_deployment(before, now), _product_deployment(after, finished)
        if first != last:
            raise ValueError("deployment_changed")
        reading.update(target={"base_url": BASE_URL, **last},
                       status="failed" if reading["finding"] else "healthy", reason=None)
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        reading["reason"] = str(exc) if str(exc) in {
            "readiness_unavailable", "deployment_identity_missing", "readiness_stale", "deployment_changed"
        } else "deployment_identity_missing"
    except Exception:
        reading["reason"] = "readiness_unavailable"
    reading["observed_at"] = now + time.monotonic() - started
    return result


#: What the system does about each paged condition. The watchdog's own
#: kills and prunes are already taken by the time the page goes out, so no
#: condition here offers an action to approve; each card says why.
_ALREADY_AUTOMATIC = ("the watchdog already {did}; the card reports it and "
                      "nothing further is automatic")
CONDITION_RECOVERY = {
    "serve_hung": _ALREADY_AUTOMATIC.format(did="killed the hung serve owner so launchd respawns it"),
    "wedged_deploy_once": _ALREADY_AUTOMATIC.format(did="killed the wedged deploy-once process"),
    "serve_readiness": "a dead serve is respawned by launchd; a person reads the serve log first",
    "front_door": "a broken front door is a build defect; a fixing commit is the recovery",
    "worker_heartbeat": "the serve respawns an exited worker; a hung one needs a person",
    "main_red_parked": "a red main needs a code fix; re-gating the same tree is not a recovery",
    "silent_park": "the parked deploy needs a person to read the gate log",
    "e2e_check": "each failed run is a defect to fix by hand; the check retries every hour",
    "deploy_lag": "a deploy is a release decision, never an automatic recovery",
    "undeployed_selfheal": "a deploy is a release decision, never an automatic recovery",
    "wedged_gate": "killing a gate shard discards its evidence; a person decides",
    "orphan_tests": "an orphaned test process may belong to a live gate; a person decides",
    "orphaned_workers": "an orphaned worker may hold a lease; a person decides",
    "low_disk": "deleting data to free disk is destructive; a person chooses what goes",
    "stale_temp": "deleting data to free disk is destructive; a person chooses what goes",
    "stale_runs": "retention pruned what the policy allows; the rest is a person's call",
    "stale_worktrees": "retention pruned what the policy allows; the rest is a person's call",
    "stale_planning_snapshots": "retention pruned what the policy allows; the rest is a person's call",
    "legacy_backups": "retention pruned what the policy allows; the rest is a person's call",
    "flaky_modules": "a flaky module needs a code fix, not another rerun",
    "empty_runway": "queueing work is the owner's decision",
    "worker_loop_stalled": "the watchdog sent one SIGUSR1 thread dump at most; restarting the worker is a person's decision",
    "stalled_build": "retrying, cancelling or releasing a stalled Build is a person's decision; nothing is automatic",
    "core_action": "an existing owner Decision or recorded recovery exhaustion requires personal action; "
                   "the watchdog only observes and notifies",
    "owner_wait": "answering an owner card is the owner's decision; the watchdog answers nothing",
    "failed_planning_job": "retrying or dismissing a failed planning job is a person's decision; "
                           "the transient retry sweep already passed it by and nothing else is automatic",
    "stranded_planning": "re-queueing or retiring a stuck Idea is a person's decision; nothing is automatic",
    "log_signal": "the log monitor only pages; a person reads the sample lines and lands the fix",
    "release_blocked": "releasing over running work or a lock holder cuts it off; a person decides "
                       "whether to wait, finish or stop the holder",
    "incident": "the failure was recorded where it happened; a person reads the incident and lands the fix",
}


def recovery_for(condition):
    """The recovery action to offer for a condition (none today) and the
    reason no automatic action is safe when there is none."""
    reason = CONDITION_RECOVERY.get(condition)
    if reason is None:
        for prefix, text in CONDITION_RECOVERY.items():
            if condition.startswith(prefix + "."):
                reason = text
                break
    if reason is None and condition.startswith(VERIFICATION_OVERRUN):
        reason = "killing an overrunning verification discards its evidence; a person decides"
    return None, reason or "no safe automatic action is known for this condition"


class Pager:
    """Pages through the service's attention API (one native card per
    condition) with a per-condition dedupe stamp; recovery clears the stamp
    and withdraws the card so the next occurrence pages again. A condition
    persisting across the dedupe window escalates: the second and later
    pages of one continuous episode send with urgent priority. `once=True`
    conditions never re-page within an episode. Every page names the
    recovery action the system would take, or says that none is safe.
    A zero-count stamp retains an unconfirmed send for recovery clearing;
    only accepted sends start deduplication. Failed clears retain the stamp.
    The stamp also names the episode, so every send of one episode reaches
    the same card. When Serve does not accept a page or clear, ``outside``
    opens the scoped graph in this process: its durable card alone is not
    delivery, only an APNs-accepted push (or the owner's answer) is."""

    def __init__(self, state_dir, token, now_fn=time.time, send=None, recover=None, outside=None):
        self.state_dir = state_dir
        self.token = token
        self.now_fn = now_fn
        self.send = send if send is not None else self._send_native
        self.recover = recover if recover is not None else self._clear_native
        self.outside = outside
        self.deliveries = {}
        os.makedirs(state_dir, exist_ok=True)

    def _stamp(self, condition):
        return os.path.join(self.state_dir, f"paged-{condition}")

    def _read(self, condition):
        """(paged_at, count, episode); a stamp without an episode is legacy."""
        with open(self._stamp(condition)) as fh:
            parts = fh.read().split()
        paged_at = float(parts[0] or 0) if parts else 0.0
        count = int(parts[1]) if len(parts) > 1 else int(bool(parts))
        return paged_at, count, parts[2] if len(parts) > 2 else None

    def _write(self, condition, *parts):
        temporary = os.path.join(self.state_dir, f".paged-{condition}.tmp")
        with open(temporary, "w") as fh:
            fh.write(" ".join(str(part) for part in parts if part is not None))
        os.replace(temporary, self._stamp(condition))

    def page(self, condition, message, once=False, priority="high", dedupe=PAGE_DEDUPE_SECONDS):
        now = self.now_fn()
        count, episode = 0, None
        try:
            paged_at, count, episode = self._read(condition)
            if count and (once or now - paged_at < dedupe):
                return False
        except (FileNotFoundError, ValueError):
            pass
        if not count:
            episode = episode or f"{int(now)}-{os.urandom(3).hex()}"
            self._write(condition, 0, 0, episode)
        if not self.send(condition, message, priority if count == 0 else "urgent"):
            return False
        self._write(condition, now, count + 1, episode)
        return True

    def clear(self, condition):
        if not os.path.exists(self._stamp(condition)):
            return False
        if not condition.startswith("core_action."):
            self._write(condition, 0, 0)
        if not self.recover(condition):
            return False
        os.remove(self._stamp(condition))
        return True

    def _post_attention(self, body):
        if not self.token:
            return False
        request = urllib.request.Request(
            BASE_URL + "/api/agent/v1/attention", data=json.dumps(body).encode(),
            method="POST", headers={"Authorization": f"Bearer {self.token}",
                                    "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return 200 <= response.status < 300
        except Exception:
            return False

    def _send_native(self, condition, message, priority="high"):
        try:
            episode = self._read(condition)[2]
        except (OSError, ValueError):
            episode = None
        body = {**self.attention_body(condition, message, priority),
                **({"episode": episode} if episode else {})}
        # Core action episodes consume dedupe only after verified delivery,
        # using the existing scoped delivery helper rather than HTTP acceptance.
        if not condition.startswith("core_action.") and self._post_attention(body):
            return True
        if self.outside is None:
            return False
        try:
            from agentos.system_health import deliver_condition
            with self.outside() as service:
                result = deliver_condition(
                    service, condition, episode=episode, now=self.now_fn(), wait_seconds=HTTP_TIMEOUT,
                    **{key: body.get(key) for key in (
                        "message", "title", "source", "recovery_action", "no_action_reason")})
        except Exception as exc:
            result = {"card": None, "push": "unavailable",
                      "detail": f"scoped graph unavailable ({type(exc).__name__})"}
        self.deliveries[condition] = result
        return result["push"] in ("accepted", "answered", "recorded")

    @staticmethod
    def attention_body(condition, message, priority="high"):
        action, reason = recovery_for(condition)
        return {
            "condition": condition, "source": "infra-watchdog",
            "title": f"Infra watchdog: {condition.replace('_', ' ')}"
                     + (" (urgent)" if priority == "urgent" else ""),
            "message": f"[{condition}] {message}",
            "recovery_action": action,
            **({} if action else {"no_action_reason": reason})}

    def _clear_native(self, condition):
        if self._post_attention({"condition": condition, "source": "infra-watchdog", "state": "cleared"}):
            return True
        if self.outside is None:
            return False
        try:
            from agentos.system_health import page_condition
            with self.outside() as service:
                page_condition(service, condition, cleared=True)
        except Exception:
            return False
        return True


def page_findings(pager, findings):
    """Page every tripped finding and clear every recovered one."""
    from agentos.log_signals import CONDITION_PREFIX, REPAGE_SECONDS
    for condition, message in findings.items():
        if (condition in CORE_STALL_FAMILIES
                or (condition.startswith(INCIDENT) and message and message.startswith("driver_advance"))
):
            continue
        if not message:
            pager.clear(condition)
        elif condition == "undeployed_selfheal":
            pager.page(condition, message, once=True, priority="default")
        elif condition == "factory_report":
            pager.page(condition, message, priority="default")
        elif condition.startswith(VERIFICATION_OVERRUN) or condition == "release_blocked":
            pager.page(condition, message, once=True)
        elif condition.startswith(CONDITION_PREFIX):
            pager.page(condition, message, dedupe=REPAGE_SECONDS)
        else:
            pager.page(condition, message)


def confirm_twice(state_dir, condition, tripped, now):
    """True only when `tripped` has held across 2 consecutive ticks —
    suppresses one-tick races like the gap between gate cycles."""
    stamp = os.path.join(state_dir, f"pending-{condition}")
    if not tripped:
        try:
            os.remove(stamp)
        except FileNotFoundError:
            pass
        return False
    if os.path.exists(stamp):
        return True
    with open(stamp, "w") as fh:
        fh.write(str(now))
    return False


def evaluate_slow_readiness(state_dir, slow, now):
    """A latency-only answer pages only after a continuous 15-minute streak."""
    path = os.path.join(state_dir, "episode-serve_readiness-slow.json")
    if not slow:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        return None
    since = _read_json(path).get("since")
    if not isinstance(since, (int, float)) or since > now:
        with open(path, "w") as fh:
            json.dump({"since": now}, fh)
        return None
    if now - since >= READINESS_SLOW_MIN_AGE:
        return "serve is answering but over its 100 ms latency budget for at least 15 minutes"
    return None


def _page_credential(state_root=None):
    """The header a page probe carries: the linked browser login when the
    host configuration has one, else the host's agent token as a read-only
    bearer. The core links no browser login (its pages are not served
    through a Tailscale proxy), so without the bearer every page answered
    403 and the front door read as dead on every tick (2026-10-12)."""
    state_root = STATE_ROOT if state_root is None else state_root
    from agentos.storage.runtime import selected_config, read_config
    selected = selected_config(state_root)
    if selected is not None:
        login = read_config(selected).get('browser_login')
        if login:
            return 'Tailscale-User-Login', login
    token = _agent_token(state_root)
    return ('Authorization', f'Bearer {token}') if token else None


def _http_fetch(path):
    request = urllib.request.Request(BASE_URL + path)
    if path != '/api/v1/readiness':
        credential = _page_credential()
        if credential:
            request.add_header(*credential)
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as rsp:
        return rsp.status, rsp.headers.get("Content-Type", ""), rsp.read()


def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _agent_token(state_root=STATE_ROOT):
    """The bearer the watchdog pages with; an unreadable token pages nowhere."""
    try:
        with open(os.path.join(state_root, "agent-token")) as fh:
            return fh.read().strip()
    except OSError:
        return ""


@contextlib.contextmanager
def _outside_service(state_root):
    """The selected scoped project graph and its existing notifier, opened
    in this process without Serve, models or a worker. Refused unless the
    native runtime is selected and its principal may write the project."""
    from pathlib import Path
    from types import SimpleNamespace
    from agentos.attention import Notifier
    from agentos.storage.runtime import open_graph, selected_config
    if selected_config(state_root) is None:
        raise RuntimeError("native runtime not selected")
    graph = open_graph(Path(state_root))
    try:
        notifier = Notifier(graph, operational_path=Path(state_root) / "operational.db")
        try:
            yield SimpleNamespace(graph=graph, state_root=Path(state_root), notifier=notifier)
        finally:
            notifier.close(timeout_seconds=HTTP_TIMEOUT)
    finally:
        graph.close()


def _process_rows():
    rows = []
    try:
        output = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,etime=,command="],
            capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return rows
    for line in output.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]),
                         parse_etime(parts[2]), parts[3]))
    return rows


def _origin_main_tip():
    try:
        subprocess.run(
            ["git", "-C", CANONICAL_REPO, "fetch", "-q", "origin"],
            capture_output=True, timeout=60)
        return subprocess.run(
            ["git", "-C", CANONICAL_REPO, "rev-parse", "origin/main"],
            capture_output=True, text=True, timeout=10).stdout.strip()[:9]
    except Exception:
        return ""


def _gate_running():
    # [t]ools cannot match this script's own command line, and a leading
    # dash would be eaten by pgrep as an option (proven live 2026-08-10:
    # "-B tools/..." returned exit 2 and read the gate as never running).
    try:
        # The Fly core gates a release with tools/release_gate.py and builds
        # its image with flyctl; both counted as "no gate running", so every
        # release paged a silent park while it was gating (2026-10-28).
        return bool(subprocess.run(
            ["pgrep", "-f", r"[t]ools/(test|release)_gate\.py|[f]lyctl deploy --app"],
            capture_output=True, text=True, timeout=10).stdout.strip())
    except Exception:
        return False


def _deploy_log_tail(log_path, span=64000):
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - span))
            return fh.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _deploy_log_size(log_path):
    try:
        return os.stat(log_path).st_size
    except OSError:
        return None


def _watchdog_lines(log_path):
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 16000))
            tail = fh.read().decode("utf-8", "replace")
        return [l for l in tail.splitlines() if "gate watchdog" in l][-40:]
    except Exception:
        return []


def write_status(state_dir, findings, context, now):
    """Atomically persist the tick's structured result for the /status page."""
    payload = {
        "schema": "agentos.infra-watchdog-status.v1",
        "at": now,
        "findings": findings,
        "context": context,
    }
    path = os.path.join(state_dir, "status.json")
    tmp = path + ".tmp"
    descriptor = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w") as fh:
        json.dump(payload, fh, indent=1)
    os.replace(tmp, path)


#: A hosted workspace export is reused across ticks for this long. Each
#: export byte-copies the cached report (1.6 GB on 2026-10-26) because the
#: journal moves between ticks, and copying it every ~90 s saturated the
#: data volume and stalled every PostgreSQL commit. The retention checks it
#: feeds look for days-old leftovers and do not need minute-fresh rows.
GRAPH_SNAPSHOT_MAX_AGE_SECONDS = 30 * 60
OBSERVATION_DIRECTORY_MARK = "agentos-observation-"
_graph_snapshot = {"stack": None, "path": None, "taken_at": None, "root": None}


def _release_observation_snapshot():
    stack = _graph_snapshot.get("stack")
    _graph_snapshot.update(stack=None, path=None, taken_at=None, root=None)
    if stack is not None:
        try:
            stack.close()
        except Exception:
            pass


def _observation_snapshot(state_root, now):
    """The tick's graph snapshot: a disposable hosted export is kept and
    reused while it is younger than GRAPH_SNAPSHOT_MAX_AGE_SECONDS; any
    other snapshot (a local file, a test fixture) is taken fresh and
    released with the tick as before."""
    from contextlib import ExitStack
    from agentos.report_graph import current_graph_snapshot
    held = _graph_snapshot
    reusable = (held["stack"] is not None and held["root"] == state_root
                and held["path"] is not None and os.path.isfile(held["path"]))
    if reusable and now - held["taken_at"] < GRAPH_SNAPSHOT_MAX_AGE_SECONDS:
        return held["path"], None
    _tick_notes["write_budget"] = skipped = _write_budget_skip()
    if reusable and skipped:
        # Over budget: read the older snapshot rather than export another.
        return held["path"], None
    _release_observation_snapshot()
    stack = ExitStack()
    try:
        path = stack.enter_context(current_graph_snapshot(state_root))
    except BaseException:
        stack.close()
        raise
    if OBSERVATION_DIRECTORY_MARK in str(path):
        held.update(stack=stack, path=path, taken_at=now, root=state_root)
        return path, None
    return path, stack


#: Facts one tick reports in its status context (write budget, own writes).
_tick_notes = {}


def _tick_write_bytes():
    start, end = _tick_notes.get("write_bytes_at_start"), _process_write_bytes()
    return None if start is None or end is None else max(0, end - start)


def _write_budget_skip():
    """The background write budget's typed skip reason, or None (also when unmeasurable)."""
    try:
        from agentos.storage.write_budget import admit
        return admit()
    except Exception:
        return None


def _process_write_bytes():
    try:
        from agentos.storage.write_budget import process_write_bytes
        return process_write_bytes()
    except Exception:
        return None


_DUMP_FILE = []


def _install_thread_dump(state_root):
    """Let the core memory guard's SIGUSR1 write this process's stacks before it stops it."""
    if _DUMP_FILE or not hasattr(signal, "SIGUSR1"):
        return
    import faulthandler
    try:
        os.makedirs(os.path.join(state_root, "logs"), exist_ok=True)
        _DUMP_FILE.append(open(os.path.join(state_root, "logs", "thread-dumps.log"), "a"))
        faulthandler.register(signal.SIGUSR1, file=_DUMP_FILE[0], all_threads=True)
    except (OSError, RuntimeError, ValueError):
        pass


def run_tick(state_root=STATE_ROOT, now=None):
    _install_thread_dump(state_root)
    from pathlib import Path
    repository = str(Path(__file__).resolve().parents[1])
    if repository not in sys.path:
        sys.path.insert(0, repository)
    wall = time.time() if now is None else now
    _tick_notes.clear()
    _tick_notes["write_bytes_at_start"] = _process_write_bytes()
    try:
        graph_path, transient = _observation_snapshot(state_root, wall)
    except Exception:
        graph_path, transient = None, None
    try:
        return _run_tick(state_root, now, graph_path)
    finally:
        if transient is not None:
            transient.close()


def _run_tick(state_root, now, graph_path):
    now = time.time() if now is None else now
    state_dir = os.path.join(state_root, "infra-watchdog")
    pager = Pager(state_dir, _agent_token(state_root),
                  outside=lambda: _outside_service(state_root))
    deploy_state = _read_json(os.path.join(state_root, "continuous-deploy.json"))
    # Opt-in feature observations do not alter lifecycle state or page the owner.
    try:
        repository = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repository not in sys.path:
            sys.path.insert(0, repository)
        from agentos.live_proof import check_state
        live_proof = check_state(
            state_root, deploy_state.get("checkout") or CANONICAL_REPO)
    except Exception as exc:
        # Kept in the status context so a failed probe run is visible, not
        # only a stderr line nobody reads (monitor registry audit).
        live_proof = {"error": type(exc).__name__}
        print(f"live proof unavailable: {type(exc).__name__}", file=sys.stderr)
    heartbeat = _read_json(os.path.join(state_root, "worker-heartbeat.json"))
    gate_running = _gate_running()

    tip = _origin_main_tip()
    deploy_log = os.path.join(state_root, "logs", "continuous-deploy.log")
    failed_modules = latest_gate_failed_modules(_deploy_log_tail(deploy_log))
    lag_observation = observe_deploy_lag(
        os.path.join(state_root, "deploy-checkout"),
        deploy_state.get("deployed_commit"))
    process_rows = _process_rows()
    findings = {"graph_observation": "canonical graph observation unavailable; run cleanup refused"
                if graph_path is None else None}
    product = observe_front_door(_http_fetch, now)
    probe = product["probe"]
    expected = expected_core_restart(state_root, deploy_state, now)
    readiness = readiness_finding_unless_expected(
        product["readiness_finding"], expected)
    slow = evaluate_slow_readiness(state_dir, product["slow"], now)
    confirmed = confirm_twice(state_dir, "serve_readiness", bool(readiness) and not product["slow"], now)
    findings["serve_readiness"] = readiness_finding_unless_expected(
        slow or (readiness if confirmed else None), expected)
    findings["front_door"] = product["finding"]
    findings["worker_heartbeat"] = evaluate_heartbeat(heartbeat, now)
    findings["main_red_parked"] = None if superseded_red(state_root, deploy_state) else evaluate_red_park(
        deploy_state, now, failed_modules)
    lock_holders = release_lock_holders(state_root)
    silent = evaluate_silent_park(
        tip, deploy_state.get("deployed_commit"),
        (deploy_state.get("failed_candidate") or {}).get("commit"),
        gate_running, held=silent_park_hold(state_root, deploy_state, now)
        or lock_hold_explanation(state_dir, lock_holders, now))
    from agentos.detectors import confirm_silent_park
    findings["silent_park"] = silent if confirm_silent_park(
        state_dir, tip, bool(silent), now) else None
    # Batched daily releases and the idle hold leave commits undeployed on purpose.
    findings["deploy_lag"] = None if silent_park_hold(state_root, deploy_state, now) else evaluate_deploy_lag(
        lag_observation, failed_modules, now)
    findings["undeployed_selfheal"] = evaluate_selfheal(lag_observation)
    # An empty tip (fetch failure) neither pages nor restarts the holder clock.
    if tip:
        findings["release_blocked"] = evaluate_release_blocked(
            state_dir, tip, deploy_state.get("deployed_commit"),
            (deploy_state.get("failed_candidate") or {}).get("commit"),
            release_blocker(state_root, deploy_state, lock_holders, now), now,
            release_blocked_limits(state_root))
    # The termination door ships DISABLED. It arms only when the owner has
    # hand-written "enabled" into <state-root>/watchdog-kill-authority; until
    # then a fully-quiet wedged deploy-once logs its evidence line and pages
    # "would terminate", and the owner acts on the page. One flip of that
    # file is the entire enable step; deleting it disarms again.
    armed = _kill_authority_enabled(state_root)
    findings["wedged_deploy_once"], deploy_once_killed = \
        evaluate_wedged_deploy_once(
            state_dir, find_deploy_once(process_rows),
            _deploy_log_size(deploy_log), now,
            _armed_kill(_kill_process_group, state_root) if armed
            else _report_only_kill,
            os.path.join(state_root, "infra-watchdog-actions.log"),
            armed=armed)
    findings["serve_hung"], serve_killed = evaluate_serve_hung(
        state_dir, probe, _port_owner(), now,
        _armed_kill(_kill_serve_group, state_root) if armed
        else _report_only_kill,
        os.path.join(state_root, "infra-watchdog-actions.log"),
        armed=armed)
    wedge = evaluate_wedge(_watchdog_lines(deploy_log))
    findings["wedged_gate"] = (wedge if gate_running and confirm_twice(
        state_dir, "wedged_gate", bool(wedge), now) else None)
    findings["orphan_tests"] = evaluate_orphans(process_rows, now)
    findings["orphaned_workers"] = evaluate_orphaned_workers(process_rows)
    findings["low_disk"] = evaluate_disk(shutil.disk_usage(state_root).free)
    findings["stale_temp"] = evaluate_stale_temp(*cleanup_stale_temp(
        analytics_roots=[os.path.join(state_root, "analytics")], temp_roots=stale_temp_roots(),
        now=now, inspector=lambda: held_paths("/proc"),
        actions_log=os.path.join(state_root, "infra-watchdog-actions.log")))
    stale_runs, stale_bytes = (observe_stale_runs(
        state_root, os.path.join(state_root, "graph.sqlite3"), now)
        if graph_path is not None else ([], 0))
    findings["stale_runs"] = evaluate_stale_runs(
        stale_runs, stale_bytes, armed=_runs_retention_enabled(state_root),
        prune=lambda paths: prune_runs(
            paths, os.path.join(state_root, "infra-watchdog-actions.log"), now))
    # Retained-artifact cleanup shares the one retention flag and the one
    # actions log; nothing here is a second cleanup subsystem.
    retention_armed = _runs_retention_enabled(state_root)
    actions_log = os.path.join(state_root, "infra-watchdog-actions.log")
    stale_worktrees, worktree_bytes = (observe_stale_worktrees(
        state_root, os.path.join(state_root, "graph.sqlite3"), now)
        if graph_path is not None else ([], 0))
    findings["stale_worktrees"] = evaluate_stale_retained(
        stale_worktrees, worktree_bytes, label="execution worktrees",
        armed=retention_armed,
        prune=lambda paths: prune_retained(
            paths, actions_log, now, "execution worktree"))
    # One read of the jobs list serves snapshot retention and failed_planning_job.
    planning_jobs = _planning_jobs() if graph_path is not None else None
    snapshots, snapshot_bytes = observe_stale_planning_snapshots(
        state_root, _planning_job_ids(planning_jobs), now)
    # A finished conversation's snapshot goes at once, under the same flag.
    snapshots, snapshot_bytes, snapshot_window = merge_finished_snapshots(
        snapshots, snapshot_bytes,
        observe_finished_planning_snapshots(state_root)
        if retention_armed and graph_path is not None else [])
    findings["stale_planning_snapshots"] = evaluate_stale_retained(
        snapshots, snapshot_bytes, label="planning snapshots",
        armed=retention_armed, keep_days=PLANNING_SNAPSHOT_RETENTION_DAYS,
        window=snapshot_window,
        prune=lambda paths: prune_retained(
            paths, actions_log, now, "planning snapshot"))
    findings["legacy_backups"] = evaluate_legacy_backups(
        observe_legacy_backups(state_root, _backup_retain()),
        armed=retention_armed,
        prune=lambda paths: prune_retained(
            paths, actions_log, now, "legacy backup set"))
    findings["flaky_modules"] = evaluate_flaky_modules(
        _read_json(os.path.join(state_root, "flake-rescues.json")) or [],
        now)
    from agentos.storage.runtime import selected_config
    runway = (observe_native_runway(state_root, now)
              if selected_config(state_root) is not None
              else observe_runway(graph_path, now))
    findings["empty_runway"], runway_age = evaluate_empty_runway(
        state_dir, runway, now)
    # Only a native store runs the reports plane that writes the report.
    factory = (factory_report_finding(observe_factory_report(state_root, now))
               if selected_config(state_root) is not None else None)
    if factory is not HOLD:
        findings["factory_report"] = factory
    findings["worker_loop_stalled"] = evaluate_worker_loop_stalled(
        state_dir, heartbeat, process_rows, now, os.kill, actions_log,
        os.path.join(state_root, "logs", "thread-dumps.log"))
    findings.update(evaluate_verification_overrun(
        state_dir, observe_verification_overrun(
            graph_path, _snapshot_observed_at(graph_path, now))))
    core_findings, core_context = core_stall_findings(
        state_root, state_dir, graph_path, planning_jobs, now, pager)
    findings["stalled_build"] = core_findings["stalled_build"]
    findings["owner_wait"] = core_findings["owner_wait"]
    findings["driver_failure"] = core_findings["driver_failure"]
    findings["queued_planning"] = core_findings["queued_planning"]
    # Nor does an unreadable jobs list; nothing here retries or dismisses a job.
    failed_jobs = observe_failed_planning_jobs(planning_jobs, now, graph_path)
    if failed_jobs is not None:
        findings["failed_planning_job"] = evaluate_failed_planning_job(failed_jobs)
    stranded = observe_stranded_planning(
        graph_path, planning_jobs, _snapshot_observed_at(graph_path, now))
    if stranded is not None:
        findings["stranded_planning"] = evaluate_stranded_planning(stranded)
    e2e_summary, findings["e2e_check"] = observe_e2e_check(state_root, now)
    try:
        from agentos.log_signals import watchdog_findings
        log_findings, log_context = watchdog_findings(state_root, now)
    except Exception as exc:
        log_findings, log_context = {}, {"error": type(exc).__name__}
    findings.update(log_findings)
    findings.update(evaluate_incidents(state_dir, observe_incidents(state_root, now)))

    failed = sorted(k for k, v in findings.items() if v)
    if deploy_once_killed:
        # The kill notice must always reach the owner: a detection page
        # earlier in the window must not dedupe it away.
        pager.clear("wedged_deploy_once")
    if serve_killed:
        pager.clear("serve_hung")
    notifications = dict(findings)
    if log_context.get("driver_only_write_path"):
        # Driver failures use the entity episode above. Mixed remedy evidence
        # retains the existing generic signal page; all findings stay readable.
        notifications.pop("log_signal.write_path_timeout", None)
    page_findings(pager, notifications)
    write_status(state_dir, findings, {
        "gate_running": gate_running,
        "release_lock_holders": lock_holders,
        "origin_main_tip": tip,
        **runway,
        "empty_runway_episode_age_seconds": runway_age,
        "live_proof": live_proof,
        "page_delivery": pager.deliveries,
        "product_readings": {"front_door": product["reading"]},
        "e2e_check": e2e_summary,
        "log_signals": log_context,
        "core_stalls": core_context,
        "write_budget": _tick_notes.get("write_budget"),
        "write_bytes_last_tick": _tick_write_bytes(),
    }, now)

    log_path = os.path.join(state_dir, "watchdog.log")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))
    line = (f"{stamp} ok={len(findings) - len(failed)}/{len(findings)}"
            + (f" failed={','.join(failed)}" if failed else "")
            + f" runway={runway['active_mission_count']}/"
            f"{runway['eligible_idea_count']}/"
            f"{runway['healthy_engine_count']} age={runway_age}s")
    with open(log_path, "a") as fh:
        fh.write(line + "\n")
    try:
        with open(log_path) as fh:
            lines = fh.readlines()
        if len(lines) > LOG_KEEP_LINES:
            with open(log_path, "w") as fh:
                fh.writelines(lines[-LOG_KEEP_LINES:])
    except Exception:
        pass
    print(line)
    return findings


def main(argv):
    if "--tick" not in argv:
        print(__doc__)
        print("usage: python3 tools/infra_watchdog.py --tick")
        return 0
    try:
        run_tick()
    except Exception as exc:
        # The watchdog must never crashloop into launchd throttling.
        print(f"watchdog tick error: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
