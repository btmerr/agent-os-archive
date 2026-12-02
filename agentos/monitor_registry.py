"""The monitor registry: four answers for every Agent OS monitor, and a live audit.

A supervision layer fails quietly when a monitor watches a proxy instead of
the outcome, when nothing proves it ran, when a missing result reads as
green, or when its authority has no bound ("A Case Study in Assuring
AI-Written Software", arXiv 2610.08651; the Agent OS scoreboard was blind to
product death in 2026-08). Every monitor registered here answers:

1. ``observes``  what it actually reads, and whether that is only a proxy;
2. ``run_proof`` where its last-run stamp lives;
3. ``missing_reads_as`` how a missing or stale result shows elsewhere in
   the product: ``failure``, ``blank`` or ``green``;
4. ``authority`` observe, page, block or act, and what bounds it.

``audit`` reads each monitor's last-run stamp and latest result from a state
root (and a graph when one is given) and raises four flags per monitor:
``proxy_only``, ``no_run_proof`` (no stamp, or older than ``stale_after``),
``missing_invisible`` (a missing result would not show as a failure) and
``unbounded_authority``. A stale or missing monitor never renders green.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import time

WATCHDOG_STATUS = Path("infra-watchdog") / "status.json"
SYSTEM_HEALTH_SWEEP = "system-health-sweep.json"
WATCHDOG_STALE_SECONDS = 15 * 60
DAILY_STALE_SECONDS = 36 * 3600
HEARTBEAT_STALE_SECONDS = 5 * 60
BRAIN_HEARTBEAT_STALE_SECONDS = 2 * 60
SWEEP_STALE_SECONDS = 5 * 60
CANARY_STALE_SECONDS = 24 * 3600
LOG_SIGNALS_STALE_SECONDS = 5 * 60
AUTHORITIES = ("observe", "page", "block", "act")
MISSING = ("failure", "blank", "green")
VERIFICATION_OVERRUN = "verification_overrun"
INCIDENT = "incident"
#: Watchdog finding families: one monitor reads every "<family>.<id>" key.
WATCHDOG_FAMILIES = (VERIFICATION_OVERRUN, INCIDENT)
_FINDING_KEY = re.compile(r'findings\["([a-z_]+)"\]\s*(?:,\s*\w+\s*)?=')


@dataclass(frozen=True)
class Monitor:
    id: str
    group: str
    title: str
    observes: str
    proxy_only: bool
    run_proof: str
    missing_reads_as: str
    authority: str
    authority_bound: str
    unbounded_authority: bool
    stale_after: float | None
    reader: str


def _read_json(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _mtime(path: Path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


# -- readers ------------------------------------------------------------------
# Each reader takes (state_root, graph, now, monitor id) and returns
# {"last_run_at", "result_present", "result", "applies"}.

def _reading(last_run_at=None, result_present=False, result=None, applies=True):
    return {"last_run_at": last_run_at, "result_present": bool(result_present),
            "result": result, "applies": applies}


def _watchdog(state_root, graph, now, key):
    status = _read_json(state_root / WATCHDOG_STATUS)
    if status is None:
        return _reading(result="no watchdog status.json")
    findings = status.get("findings") if isinstance(status.get("findings"), dict) else {}
    if key in WATCHDOG_FAMILIES:
        hits = {k: v for k, v in findings.items() if k.startswith(key + ".") and v}
        return _reading(_number(status.get("at")), True,
                        "; ".join(f"{k}: {v}" for k, v in sorted(hits.items())) or "ok")
    present = key in findings
    finding = findings.get(key)
    return _reading(_number(status.get("at")), present,
                    (str(finding) if finding else "ok") if present else "finding absent from status.json")


def _watchdog_context(state_root, graph, now, key):
    status = _read_json(state_root / WATCHDOG_STATUS)
    if status is None:
        return _reading(result="no watchdog status.json")
    context = status.get("context") if isinstance(status.get("context"), dict) else {}
    value = context.get(key)
    return _reading(_number(status.get("at")), value is not None,
                    json.dumps(value, sort_keys=True)[:300] if value is not None
                    else f"{key} absent from the watchdog context")


def _nightly_gate(state_root, graph, now, key):
    state = _read_json(state_root / "nightly-full-gate.json")
    if state is None:
        return _reading(result="nightly-full-gate.json absent: the nightly gate has never decided a day here")
    stamp = _number(state.get("at")) or _number(state.get("started_at")) or _mtime(state_root / "nightly-full-gate.json")
    status = state.get("status")
    text = f"{status} on {str(state.get('commit') or '')[:12]}".strip() if status else "no status recorded"
    if state.get("reason"):
        text += f": {state['reason']}"
    return _reading(stamp, bool(status), text)


def _db_cost(state_root, graph, now, key):
    path = state_root / "db-cost.json"
    state = _read_json(path)
    if state is None:
        return _reading(result="db-cost.json absent: the daily database cost check has never run here")
    stamp = _number(state.get("checked_at")) or _mtime(path)
    last = state.get("last_result")
    if isinstance(last, dict) and last.get("status"):
        text = str(last["status"])
        extra = last.get("reason") or last.get("error")
        if extra:
            text += f": {extra}"
        return _reading(stamp, True, text)
    return _reading(stamp, False, f"day marker {state.get('checked_day')} without a recorded result")


def _stamp_file(filename, at_key, describe):
    def reader(state_root, graph, now, key):
        path = state_root / filename
        state = _read_json(path)
        if state is None:
            return _reading(result=f"{filename} absent")
        stamp = _number(at_key(state)) if callable(at_key) else _number(state.get(at_key))
        return _reading(stamp if stamp is not None else _mtime(path), True, describe(state))
    return reader


def _attestation_text(state):
    failed = state.get("failed_candidate") or {}
    deployed = str(state.get("deployed_commit") or "")[:12] or "no deployed commit"
    return f"deployed {deployed}" + (f"; red candidate {str(failed.get('commit') or '')[:12]}" if failed else "")


def _reconciliation_stamp(state):
    pending = state.get("pending") or {}
    history = [row for row in state.get("history") or [] if isinstance(row, dict)]
    stamps = [_number(pending.get("written_at"))] + [_number(row.get("observed_at")) for row in history]
    stamps = [stamp for stamp in stamps if stamp is not None]
    return max(stamps) if stamps else None


def _reconciliation_text(state):
    pending = state.get("pending") or {}
    if pending:
        return f"hold pending on {str(pending.get('commit') or '')[:12]}: {len(pending.get('machine_ids') or [])} Machine ids"
    return f"no hold; {len(state.get('history') or [])} reconciled candidates in history"


def _minutes_stamp(state):
    ends = [_number(row.get("end")) for row in state.get("intervals") or [] if isinstance(row, dict)]
    ends = [end for end in ends if end is not None]
    return max(ends) if ends else None


def _minutes_text(state):
    rows = [row for row in state.get("intervals") or [] if isinstance(row, dict)]
    minutes = sum(max(0.0, (_number(row.get("end")) or 0) - (_number(row.get("start")) or 0)) for row in rows) / 60
    return f"{len(rows)} intervals, {minutes:.0f} Machine-minutes recorded"


def _core_tick(filename):
    def reader(state_root, graph, now, key):
        control = state_root / "core"
        if not control.is_dir():
            return _reading(result="not a core host (no core/ control directory)", applies=False)
        path = control / filename
        state = _read_json(path)
        if state is None:
            return _reading(result=f"core/{filename} absent")
        return _reading(_mtime(path), True, f"pid {state.get('pid')}")
    return reader


def _log_signals(state_root, graph, now, key):
    if not (state_root / "core").is_dir():
        return _reading(result="not a core host (no core/ control directory)", applies=False)
    from .log_signals import active_signals, read_state
    state = read_state(state_root)
    if state is None:
        return _reading(result="core/log-signals.json absent: the process log monitor has not run here")
    active = active_signals(state, now)
    return _reading(_number(state.get("at")), True, "; ".join(
        f"{name}: {episode.get('count')} lines" for name, episode in sorted(active.items())) or "ok")


def _engine_canaries(state_root, graph, now, key):
    if graph is None:
        return _reading(result="no graph given: engine.canary Events were not read")
    try:
        from .engine_health import readiness_canary_table
        table = readiness_canary_table(graph, now=now)
    except Exception as exc:
        return _reading(result=f"canary table unreadable: {type(exc).__name__}")
    rows = {engine: row for engine, row in (table or {}).items() if isinstance(row, dict)}
    stamps = [_number(row.get("observed_at")) for row in rows.values()]
    stamps = [stamp for stamp in stamps if stamp is not None]
    passing = sorted(engine for engine, row in rows.items() if row.get("passed") is True)
    if not rows:
        return _reading(result="no engine.canary Event recorded")
    return _reading(max(stamps) if stamps else None, True,
                    f"{len(passing)}/{len(rows)} engines passing" + (f": {', '.join(passing)}" if passing else ""))


def _remote_pool_health(state_root, graph, now, key):
    if graph is None:
        return _reading(result="no graph given: remote_pool_health was not read")
    try:
        if not hasattr(graph, "operational"):
            # The native store keeps pool health in its journal, not a table.
            from .storage.remote_health import pool_summary
            total, parked, updated = pool_summary(graph)
        else:
            with graph.lock:
                conn = graph.operational()
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_pool_health'").fetchone()
                if exists is None:
                    return _reading(result="remote_pool_health table absent: no placement was ever observed")
                total, parked, updated = conn.execute(
                    "SELECT count(*), coalesce(sum(parked),0), max(updated_at) FROM remote_pool_health").fetchone()
    except Exception as exc:
        return _reading(result=f"remote_pool_health unreadable: {type(exc).__name__}")
    if not total:
        return _reading(result="remote_pool_health empty: no placement was ever observed")
    return _reading(_number(updated), True, f"{parked} of {total} host/engine pools parked")


def _readiness_relay(state_root, graph, now, key):
    applies = (state_root / "core").is_dir()
    return _reading(result="in-memory probe record only; nothing durable proves the relay ran"
                    if applies else "not a core host", applies=applies)


def _on_demand(text):
    def reader(state_root, graph, now, key):
        return _reading(result=text)
    return reader


READERS = {
    "watchdog": _watchdog,
    "watchdog_context": _watchdog_context,
    "nightly_gate": _nightly_gate,
    "nightly_cost_guard": _stamp_file(
        "nightly-cost-guard.json", "at",
        lambda s: f"{s.get('status')} on {str(s.get('commit') or '')[:12]}"
                  + (f": {s['new']} new, {s.get('fixed')} fixed" if s.get('new') is not None else "")
                  + (f", {s['reason']}" if s.get('reason') else "")),
    "db_cost": _db_cost,
    "worker_heartbeat": _stamp_file(
        "worker-heartbeat.json", "at",
        lambda s: f"pid {s.get('pid')}, canaries_ready={s.get('canaries_ready')}, "
                  f"{len(s.get('verifying_reviewing') or [])} verifying/reviewing"),
    "brain_heartbeat": _stamp_file(
        "brain-heartbeat.json", "at",
        lambda s: f"pid {s.get('pid')}, roles {', '.join(sorted(s.get('roles') or {})) or 'none'}"
                  + (f", error {s['error']}" if s.get("error") else "")),
    "deploy_attestation": _stamp_file("continuous-deploy.json", "proved_at", _attestation_text),
    "system_health_sweep": _stamp_file(
        SYSTEM_HEALTH_SWEEP, "at",
        lambda s: ", ".join(f"{k}={v.get('status') if isinstance(v, dict) else v}"
                            for k, v in sorted((s.get("summary") or {}).items())) or "no summary"),
    "fly_gate_reconciliation": _stamp_file(
        "fly-gate-reconciliation.json", _reconciliation_stamp, _reconciliation_text),
    "fly_exec_minutes": _stamp_file("fly-exec-minutes.json", _minutes_stamp, _minutes_text),
    "core_deploy_tick": _core_tick("deploy-ready.json"),
    "core_watchdog_tick": _core_tick("watchdog-ready.json"),
    "log_signals": _log_signals,
    "engine_canaries": _engine_canaries,
    "remote_pool_health": _remote_pool_health,
    "readiness_relay": _readiness_relay,
    "integrity_walker": _on_demand(
        "runs only inside deep doctor, evidence export and backup restore; no scheduled run, no stamp"),
    "scoreboard": _on_demand("computed on each request from the graph; no run record"),
}


# -- inventory ----------------------------------------------------------------

def _watchdog_monitor(key, title, observes, *, proxy_only=False, missing="green",
                      authority="page", bound="pages once per 6 h while the condition persists; clears on recovery",
                      unbounded=False):
    return Monitor(
        id=key, group="watchdog", title=title, observes=observes, proxy_only=proxy_only,
        run_proof="infra-watchdog/status.json 'at' (every tick; 60 s on the core)",
        missing_reads_as=missing, authority=authority, authority_bound=bound,
        unbounded_authority=unbounded, stale_after=WATCHDOG_STALE_SECONDS, reader="watchdog")


KILL_BOUND = ("SIGTERM then SIGKILL of that one process group only while the owner keeps 'enabled' in "
              "watchdog-kill-authority; recorded to infra-watchdog-actions.log before acting; otherwise reports only")
PRUNE_BOUND = ("deletes only while watchdog-runs-retention reads 'enabled'; settled missions only, older than 14 days; "
               "every prune is recorded to infra-watchdog-actions.log; otherwise counts only")

WATCHDOG_MONITORS = (
    _watchdog_monitor("graph_observation", "Graph snapshot",
                      "whether a canonical graph snapshot opened for this tick", missing="failure"),
    _watchdog_monitor("serve_readiness", "Serve readiness",
                      "the HTTP answer of /api/v1/readiness over loopback within 10 s", proxy_only=True,
                      missing="failure"),
    _watchdog_monitor("front_door", "Front door",
                      "/ and /work HTML and the status and MIME type of every asset they reference"),
    _watchdog_monitor("worker_heartbeat", "Worker heartbeat",
                      "age of worker-heartbeat.json (a file the worker writes, not work progressing)",
                      proxy_only=True, missing="failure"),
    _watchdog_monitor("main_red_parked", "Main parked red",
                      "failed_candidate in continuous-deploy.json older than 30 min"),
    _watchdog_monitor("silent_park", "Silent park",
                      "origin/main tip against the deployed commit, the red commit and a running gate process; "
                      "an empty tip (fetch failure) is silent"),
    _watchdog_monitor("release_blocked", "Release blocked",
                      "the undeployed origin/main tip, holders of continuous-deploy.lock and candidate-gate.lock in "
                      "/proc/locks (pid and role from /proc/<pid>/cmdline) and the idle hold's running work; one "
                      "lock holder deferring the core release for 15 min, or the same Build work for 60 min",
                      bound="pages once per holder; clears when the release goes live or the holder changes; "
                            "never stops a holder or forces a release"),
    _watchdog_monitor("deploy_lag", "Deploy lag",
                      "git log between the deployed commit and origin/main in deploy-checkout; a fetch error pages "
                      "lag-unknown, a missing deployed commit is silent"),
    _watchdog_monitor("undeployed_selfheal", "Undeployed self-healing",
                      "whether more than 10 undeployed commits touch agentos/deploy.py",
                      bound="informational; pages once per episode at default priority"),
    _watchdog_monitor("wedged_deploy_once", "Wedged deploy-once",
                      "a deploy-once process alive more than 3 h and the continuous-deploy log size",
                      authority="act", bound=KILL_BOUND),
    _watchdog_monitor("serve_hung", "Serve hung",
                      "readiness produced no HTTP answer at all while the :4747 owner stays alive",
                      authority="act", bound=KILL_BOUND),
    _watchdog_monitor("wedged_gate", "Wedged gate shard",
                      "shard CPU and output deltas in the continuous-deploy log while a gate runs"),
    _watchdog_monitor("orphan_tests", "Orphaned test processes",
                      "unittest or test-gate processes reparented to launchd older than 6 h"),
    _watchdog_monitor("orphaned_workers", "Orphaned workers",
                      "agentos worker processes reparented to launchd older than 30 s"),
    _watchdog_monitor("factory_report", "Factory report",
                      "age of the newest <state-root>/analytics/factory-*.json behind /pulse (stale after 36 h); "
                      "silent while the reports plane's factory walk runs and on a legacy store"),
    _watchdog_monitor("low_disk", "Low disk",
                      "free bytes of the state root filesystem (below 5 GiB)",
                      missing="failure"),
    _watchdog_monitor("stale_temp", "Stale temp sweep",
                      "leak-prefixed temp entries older than their age limit; sweeps them and pages when a sweep "
                      "frees 5 GiB or more", authority="act",
                      bound="scope-bounded to fixed prefixes and ages under the temp roots; no owner arm file; "
                            "every sweep is recorded to infra-watchdog-actions.log"),
    _watchdog_monitor("stale_runs", "Stale run folders",
                      "run folders of settled missions older than 14 days", authority="act", bound=PRUNE_BOUND),
    _watchdog_monitor("stale_worktrees", "Stale execution worktrees",
                      "execution worktrees of settled missions older than 14 days", authority="act",
                      bound=PRUNE_BOUND),
    _watchdog_monitor("stale_planning_snapshots", "Stale planning snapshots",
                      "planning snapshots without a live job older than 14 days", authority="act",
                      bound=PRUNE_BOUND),
    _watchdog_monitor("legacy_backups", "Legacy backup sets",
                      "legacy backup sets beyond the retain count", authority="act", bound=PRUNE_BOUND),
    _watchdog_monitor("flaky_modules", "Flaky modules",
                      "flake-rescues.json rescue history"),
    _watchdog_monitor("empty_runway", "Empty runway",
                      "active missions, eligible Ideas and healthy engines from the graph snapshot; zero healthy "
                      "engines reads as no runway, not as a fault", proxy_only=True),
    _watchdog_monitor("worker_loop_stalled", "Worker loop stalled",
                      "driver_last_tick_at and active_build_count in a fresh worker-heartbeat.json; a Driver tick "
                      "older than 10 min while Builds are active", authority="act",
                      bound="one SIGUSR1 per stalled episode to a verified worker pid, recorded to "
                            "infra-watchdog-actions.log before sending; never stops or restarts the worker"),
    _watchdog_monitor("stalled_build", "Stalled Build",
                      "active runway Builds continuously in REVIEWING over 25 min or other active states over 75 min; "
                      "transition evidence in the graph snapshot, including owner waits",
                      bound="observation only unless an owner card or explicit personal recovery is present; "
                            "one accepted push per entity episode across overlapping findings; no Build mutation"),
    _watchdog_monitor("owner_wait", "Owner wait",
                      "current unanswered owner Decisions over 10 min after card creation, independently of Build state",
                      bound="one accepted push per entity episode, preferring its actionable owner card; never answers a card"),
    _watchdog_monitor("driver_failure", "Driver failure",
                      "every driver_advance incident, including all driver_advance_failed log records; "
                      "Build identity and redacted evidence retained until established transition recovery",
                      bound="observe all occurrences; page only an existing owner decision or personal recovery requirement; "
                            "share entity episode dedupe; never retries or changes state"),
    _watchdog_monitor("queued_planning", "Queued planning job",
                      "existing planning job kinds queued without starting over 25 min in their current attempt interval",
                      bound="observe elapsed queue time; only evidence of a personal action authorizes an entity episode push; "
                            "never starts, requeues or settles a job"),
    _watchdog_monitor("failed_planning_job", "Failed planning job",
                      "/api/v1/jobs rows: planning jobs that ended in error within 24 h, that the transient retry "
                      "sweep will not retry and that no later job for their association finished done",
                      bound="one card naming every such job; pages once per 6 h while any stays failed; "
                            "never retries, cancels or dismisses a job"),
    _watchdog_monitor("stranded_planning", "Stranded planning",
                      "Idea heads with their Conversations and Missions in the graph snapshot, and the "
                      "/api/v1/jobs rows; an Idea in planning for over 1 h with no queued or running job, no "
                      "live Build and no family change for 30 min",
                      bound="one card naming every such Idea; pages once per 6 h while any stays stuck; "
                            "never re-queues or retires an Idea"),
    Monitor(
        id=VERIFICATION_OVERRUN, group="watchdog", title="Verification overrun",
        observes="VERIFYING/REVIEWING missions whose verification outlived limits.timeout_seconds",
        proxy_only=False, run_proof="infra-watchdog/status.json 'at'", missing_reads_as="green",
        authority="page", authority_bound="pages once per mission; kills nothing",
        unbounded_authority=False, stale_after=WATCHDOG_STALE_SECONDS, reader="watchdog"),
    Monitor(
        id=INCIDENT, group="watchdog", title="Silent-failure incidents",
        observes="the incident spool (agentos/incidents.py open_incidents, last hour) for driver advance, its "
                 "recovery, remedies, corrective re-plans, the memory guard and the heap ceiling; one "
                 "incident.<fingerprint> finding per component and cause",
        proxy_only=False, run_proof="infra-watchdog/status.json 'at'", missing_reads_as="green",
        authority="page", authority_bound="pages once per 6 h per fingerprint; clears an hour after its last "
                                          "occurrence; repairs nothing",
        unbounded_authority=False, stale_after=WATCHDOG_STALE_SECONDS, reader="watchdog"),
)

OTHER_MONITORS = (
    Monitor(
        id="live_proof", group="watchdog", title="Live proof probes",
        observes="registered live probes against the running service and the deployed commit",
        proxy_only=False, run_proof="infra-watchdog/status.json context 'live_proof' (runs inside the tick)",
        missing_reads_as="green", authority="page",
        authority_bound="notifies once per open regression episode", unbounded_authority=False,
        stale_after=WATCHDOG_STALE_SECONDS, reader="watchdog_context"),
    Monitor(
        id="nightly_full_gate", group="housekeeping", title="Nightly full gate",
        observes="the whole test gate on main: the newest commit first, then one bisection midpoint per tick while a red tip is searched",
        proxy_only=False, run_proof="nightly-full-gate.json 'at' (saved on every decision)",
        missing_reads_as="green", authority="page",
        authority_bound="one card per red tip and one per first bad commit, withdrawn by a later green tip; never release proof", unbounded_authority=False,
        stale_after=DAILY_STALE_SECONDS, reader="nightly_gate"),
    Monitor(
        id="nightly_cost_guard", group="housekeeping", title="Nightly query cost guard",
        observes="every SQL statement the native tests run, planned at production scale on one Fly Machine for main",
        proxy_only=False, run_proof="nightly-cost-guard.json 'at' (saved on every decision)",
        missing_reads_as="green", authority="page",
        authority_bound="one card per commit with a new offender, withdrawn by a later clean run", unbounded_authority=False,
        stale_after=DAILY_STALE_SECONDS, reader="nightly_cost_guard"),
    Monitor(
        id="db_cost_check", group="housekeeping", title="Database cost check",
        observes="pg_stat_statements per-hour call, execution and lock rates against policy thresholds",
        proxy_only=False, run_proof="db-cost.json 'checked_at' and 'last_result'",
        missing_reads_as="green", authority="page",
        authority_bound="one open card at a time, named by UTC day", unbounded_authority=False,
        stale_after=DAILY_STALE_SECONDS, reader="db_cost"),
    Monitor(
        id="system_health_deploy_gate_red", group="serve", title="Deploy gate red card",
        observes="failed_candidate in continuous-deploy.json, swept from serve every 30 s",
        proxy_only=True, run_proof="system-health-sweep.json 'at'", missing_reads_as="green",
        authority="page", authority_bound="one BLOCKED-tier card per candidate commit; acknowledging never re-gates",
        unbounded_authority=False, stale_after=SWEEP_STALE_SECONDS, reader="system_health_sweep"),
    Monitor(
        id="system_health_worker_heartbeat_stale", group="serve", title="Worker heartbeat card",
        observes="worker-heartbeat.json age on two sweeps in a row",
        proxy_only=True, run_proof="system-health-sweep.json 'at'", missing_reads_as="failure",
        authority="page", authority_bound="one card per episode (the last beat)", unbounded_authority=False,
        stale_after=SWEEP_STALE_SECONDS, reader="system_health_sweep"),
    Monitor(
        id="worker_heartbeat_file", group="worker", title="Worker heartbeat file",
        observes="the worker's own liveness and canary barrier record",
        proxy_only=True, run_proof="worker-heartbeat.json 'at' (every 15 s)", missing_reads_as="failure",
        authority="block", authority_bound="a missing or stale beat fails admission closed",
        unbounded_authority=False, stale_after=HEARTBEAT_STALE_SECONDS, reader="worker_heartbeat"),
    Monitor(
        id="engine_canaries", group="worker", title="Engine canaries",
        observes="each configured engine answering a fixed token prompt",
        proxy_only=False, run_proof="engine.canary Event 'observed_at' per engine",
        missing_reads_as="failure", authority="block",
        authority_bound="the readiness barrier only; unconfigured engines are never invoked",
        unbounded_authority=False, stale_after=CANARY_STALE_SECONDS, reader="engine_canaries"),
    Monitor(
        id="remote_pool_health", group="worker", title="Placement canary",
        observes="failed placements per host/engine; only placements that happen are observed",
        proxy_only=False, run_proof="remote_pool_health 'updated_at' in the operational store",
        missing_reads_as="green", authority="block",
        authority_bound="parks one host/engine after the failure limit; activate resets it",
        unbounded_authority=False, stale_after=None, reader="remote_pool_health"),
    Monitor(
        id="deploy_attestation", group="deploy", title="Deploy attestation",
        observes="the commit the deploy checkout is at; the served commit is proved separately by readiness",
        proxy_only=True, run_proof="continuous-deploy.json 'proved_at'", missing_reads_as="green",
        authority="block", authority_bound="the deployer refuses a checkout, remote or commit that does not match",
        unbounded_authority=False, stale_after=None, reader="deploy_attestation"),
    Monitor(
        id="fly_gate_reconciliation", group="deploy", title="Fly gate reconciliation",
        observes="gate Machines still alive per the Machines API after a candidate gate",
        proxy_only=False, run_proof="fly-gate-reconciliation.json 'written_at' / 'observed_at'",
        missing_reads_as="green", authority="block",
        authority_bound="holds deploys only on named Machine ids; releases on exact API evidence",
        unbounded_authority=False, stale_after=None, reader="fly_gate_reconciliation"),
    Monitor(
        id="fly_exec_minutes", group="deploy", title="Fly minutes ledger",
        observes="recorded Machine-minute intervals against fly_exec.daily_machine_minutes",
        proxy_only=False, run_proof="fly-exec-minutes.json last interval 'end'", missing_reads_as="green",
        authority="block", authority_bound="refuses new spend above the policy ceiling",
        unbounded_authority=False, stale_after=None, reader="fly_exec_minutes"),
    Monitor(
        id="brain_heartbeat", group="serve", title="Brain plane heartbeat",
        observes="the Brain driver child's last state per role",
        proxy_only=False, run_proof="brain-heartbeat.json 'at'", missing_reads_as="blank",
        authority="observe", authority_bound="dashboard liveness only", unbounded_authority=False,
        stale_after=BRAIN_HEARTBEAT_STALE_SECONDS, reader="brain_heartbeat"),
    Monitor(
        id="readiness_relay", group="core", title="Readiness relay",
        observes="serve's loopback /api/v1/readiness status, relayed to the Fly health check",
        proxy_only=True, run_proof="none durable (in-memory probe record)", missing_reads_as="failure",
        authority="block", authority_bound="Fly marks the Machine unhealthy after 45 s without a 200",
        unbounded_authority=False, stale_after=None, reader="readiness_relay"),
    Monitor(
        id="core_deploy_tick", group="core", title="Core deploy tick",
        observes="that the supervisor's deploy child completed a tick",
        proxy_only=True, run_proof="core/deploy-ready.json mtime (every 60 s)", missing_reads_as="blank",
        authority="observe", authority_bound="a stamp only", unbounded_authority=False,
        stale_after=WATCHDOG_STALE_SECONDS, reader="core_deploy_tick"),
    Monitor(
        id="core_watchdog_tick", group="core", title="Core watchdog tick",
        observes="that the supervisor's watchdog child completed a tick",
        proxy_only=True, run_proof="core/watchdog-ready.json mtime (every 60 s)", missing_reads_as="blank",
        authority="observe", authority_bound="a stamp only", unbounded_authority=False,
        stale_after=WATCHDOG_STALE_SECONDS, reader="core_watchdog_tick"),
    Monitor(
        id="log_signals", group="core", title="Process log signals",
        observes="the merged stdout and stderr of the core supervisor's children and the kernel OOM-kill "
                 "counter, classified into closed classes (tracebacks, failing children, OOM kills, auth "
                 "refusals, database timeouts, allocation failures) against rate thresholds",
        proxy_only=False, run_proof="core/log-signals.json 'at' (the supervisor writes it at least every 60 s)",
        missing_reads_as="failure", authority="page",
        authority_bound="one operator_attention card per active class through the watchdog pager, re-paged at "
                        "most hourly and withdrawn after an hour without a firing; a stale file pages "
                        "log_signal.monitor_silent; never kills, restarts or changes authorization",
        unbounded_authority=False, stale_after=LOG_SIGNALS_STALE_SECONDS, reader="log_signals"),
    Monitor(
        id="integrity_walker", group="graph", title="Integrity walker",
        observes="the graph payload hash chain end to end",
        proxy_only=False, run_proof="none scheduled; only deep doctor, evidence export and restore run it",
        missing_reads_as="blank", authority="observe", authority_bound="reports only", unbounded_authority=False,
        stale_after=None, reader="integrity_walker"),
    Monitor(
        id="scoreboard", group="graph", title="Scoreboard rows",
        observes="mission settlement buckets, engine signals and Brain autonomy counts from graph state; "
                 "not whether the product serves anyone",
        proxy_only=True, run_proof="none; computed on request", missing_reads_as="blank",
        authority="observe", authority_bound="reports only", unbounded_authority=False,
        stale_after=None, reader="scoreboard"),
)

MONITORS: tuple[Monitor, ...] = WATCHDOG_MONITORS + OTHER_MONITORS


def monitor_ids() -> list[str]:
    return [monitor.id for monitor in MONITORS]


def watchdog_finding_keys(source: str) -> set[str]:
    """The finding keys tools/infra_watchdog.py assigns, read from its source."""
    return set(_FINDING_KEY.findall(source))


def _age_text(age):
    if age is None:
        return "never"
    age = int(age)
    if age < 90:
        return f"{age} s ago"
    if age < 5400:
        return f"{age // 60} min ago"
    if age < 48 * 3600:
        return f"{age // 3600} h ago"
    return f"{age // 86400} d ago"


def audit_monitor(monitor: Monitor, state_root, *, graph=None, now=None) -> dict:
    now = time.time() if now is None else float(now)
    try:
        reading = READERS[monitor.reader](Path(state_root), graph, now, monitor.id)
    except Exception as exc:  # a reader fault is itself a missing result
        reading = _reading(result=f"reader failed: {type(exc).__name__}")
    last = reading["last_run_at"]
    age = None if last is None else max(0.0, now - last)
    applies = reading["applies"]
    stale = (monitor.stale_after is not None and (age is None or age > monitor.stale_after))
    flags = {
        "proxy_only": monitor.proxy_only,
        "no_run_proof": applies and (last is None or stale),
        "missing_invisible": monitor.missing_reads_as != "failure",
        "unbounded_authority": monitor.unbounded_authority,
    }
    failing = bool(monitor.reader in ("watchdog", "log_signals") and reading["result_present"]
                   and reading["result"] not in (None, "ok"))
    if not applies:
        tone = "neutral"
    elif flags["no_run_proof"] or not reading["result_present"] or failing:
        tone = "danger"
    elif flags["proxy_only"] or flags["missing_invisible"] or flags["unbounded_authority"]:
        tone = "attention"
    else:
        tone = "positive"
    return {
        **asdict(monitor),
        "last_run_at": last,
        "age_seconds": None if age is None else round(age),
        "age_label": _age_text(age),
        "stale": stale,
        "applies": applies,
        "result_present": reading["result_present"],
        "result": reading["result"],
        "flags": flags,
        "tone": tone,
    }


def audit(state_root, *, graph=None, now=None) -> dict:
    """Live four-question answers for every registered monitor."""
    now = time.time() if now is None else float(now)
    rows = [audit_monitor(monitor, state_root, graph=graph, now=now) for monitor in MONITORS]
    counts = {name: sum(1 for row in rows if row["flags"][name] and row["applies"])
              for name in ("proxy_only", "no_run_proof", "missing_invisible", "unbounded_authority")}
    return {
        "schema": "agentos.monitor-audit.v1",
        "at": now,
        "monitors": rows,
        "summary": {
            "count": len(rows),
            "red": sum(1 for row in rows if row["tone"] == "danger"),
            "not_applicable": sum(1 for row in rows if not row["applies"]),
            **counts,
        },
    }


__all__ = ["Monitor", "MONITORS", "READERS", "audit", "audit_monitor", "monitor_ids",
           "watchdog_finding_keys"]
