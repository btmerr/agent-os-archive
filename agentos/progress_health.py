"""Progress health: the core's health summary, read from files only.

R11 of corpus/plans/2026-11-06-operator-status-surface.md. :func:`read_health`
returns one JSON-compatible value for the Progress snapshot carrying what
``/status`` shows today: every open watchdog finding in plain words, the
deployed commit and its age, the failed release candidate, the worker
heartbeat, the latest end-to-end check result, ``origin/main``'s tip, the
deploy gate and the Builds the worker is verifying or reviewing.

The verdict is computed here, from the watchdog's ``status.json``:

* ``unknown``: the status is missing, unreadable, malformed, undated, dated in
  the future or older than :data:`WATCHDOG_MAX_AGE_SECONDS`. Never healthy.
* ``down``: a fresh status has an open serving or front-door finding.
* ``degraded``: a fresh status has any other open finding.
* ``healthy``: a fresh status whose findings are all clear.

Each source file fails alone: a missing or malformed deployment attestation or
heartbeat leaves the other facts intact. A fact that cannot be read is null,
and its name is listed in ``unknown``. Nothing here opens a database or a
socket, and every age uses the one injected clock reading.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import time

SCHEMA = "agentos.progress-health.v1"
WATCHDOG_STATUS = Path("infra-watchdog") / "status.json"
WATCHDOG_SCHEMA = "agentos.infra-watchdog-status.v1"
DEPLOY_ATTESTATION = Path("continuous-deploy.json")
WORKER_HEARTBEAT = Path("worker-heartbeat.json")
HEARTBEAT_SCHEMA = "agentos.worker-heartbeat.v1"
E2E_STATE = Path("e2e-check.json")
#: A watchdog status older than this reads as unknown; the watchdog ticks every two minutes.
WATCHDOG_MAX_AGE_SECONDS = 300
#: A status dated further ahead than this is not trusted as fresh.
FUTURE_SKEW_SECONDS = 5
READ_LIMIT = 1 << 20
RECENT_E2E_RESULTS = 2

HEALTHY, DEGRADED, DOWN, UNKNOWN = "healthy", "degraded", "down", "unknown"
VERDICTS = (HEALTHY, DEGRADED, DOWN, UNKNOWN)
#: Findings that mean the core is not serving people.
DOWN_CONDITIONS = frozenset({"serve_readiness", "serve_hung", "front_door"})

#: Plain names for the watchdog's findings. A key not named here still shows,
#: under its own words; a suffixed key (``incident.<fingerprint>``) keeps its suffix.
LABELS = {
    "graph_observation": "Graph observation",
    "serve_readiness": "Web and API serving",
    "serve_hung": "Core responsiveness",
    "front_door": "Web front door",
    "worker_heartbeat": "Worker heartbeat",
    "worker_loop_stalled": "Worker loop",
    "main_red_parked": "Release candidate",
    "silent_park": "Deploy pickup",
    "deploy_lag": "Deploy lag",
    "undeployed_selfheal": "Undeployed self-heal",
    "release_blocked": "Blocked release",
    "wedged_deploy_once": "Stuck deploy run",
    "wedged_gate": "Test-gate liveness",
    "orphan_tests": "Stray test processes",
    "orphaned_workers": "Orphaned workers",
    "low_disk": "Disk space",
    "stale_temp": "Old temporary files",
    "stale_runs": "Old run directories",
    "stale_worktrees": "Old execution worktrees",
    "stale_planning_snapshots": "Old planning snapshots",
    "legacy_backups": "Legacy backups",
    "flaky_modules": "Repeat-offender flaky tests",
    "empty_runway": "Empty work runway",
    "factory_report": "Daily factory report",
    "verification_overrun": "Build verification time",
    "stalled_build": "Stalled Build",
    "owner_wait": "Waiting on the owner",
    "failed_planning_job": "Failed planning job",
    "stranded_planning": "Stranded planning",
    "e2e_check": "End-to-end check",
    "log_signal": "Core log signal",
    "incident": "Incident",
}

_WATCHDOG_PROBLEMS = {
    "missing": "The watchdog has not written a status yet.",
    "unreadable": "The watchdog status could not be read.",
    "malformed": "The watchdog status is not in the expected format.",
    "undated": "The watchdog status does not say when it was written.",
    "future": "The watchdog status is dated in the future.",
}


def _load(path):
    """``(object, None)``, or ``(None, problem)`` for a missing, unreadable or malformed file."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(READ_LIMIT + 1)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        document = json.loads(raw) if len(raw) <= READ_LIMIT else None
    except ValueError:
        document = None
    return (document, None) if isinstance(document, dict) else (None, "malformed")


def _instant(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _age(at, now):
    return None if at is None else round(now - at)


def _words(value):
    return value.strip() or None if isinstance(value, str) else None


def finding_label(key):
    """A readable name for one watchdog finding key, familiar or not."""
    base, _, suffix = key.partition(".")
    words = LABELS.get(base) or base.replace("_", " ").strip().capitalize() or "Unnamed watchdog check"
    return f"{words} ({suffix})" if suffix else words


def open_findings(findings):
    """Every open finding (a truthy value), the serving ones first, then by key."""
    found = []
    for key, value in findings.items():
        if not value:
            continue
        label = finding_label(key)
        message = _words(value) if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
        found.append({"key": key, "label": label, "message": message or label,
                      "severity": DOWN if key.partition(".")[0] in DOWN_CONDITIONS else DEGRADED})
    return sorted(found, key=lambda item: (item["severity"] != DOWN, item["key"]))


def _watchdog(state_root, now):
    status, problem = _load(state_root / WATCHDOG_STATUS)
    if status is not None and (status.get("schema") != WATCHDOG_SCHEMA
                               or not isinstance(status.get("findings"), dict)):
        status, problem = None, "malformed"
    status = status or {}
    at = _instant(status.get("at"))
    if problem is None and at is None:
        problem = "undated"
    elif problem is None and now - at > WATCHDOG_MAX_AGE_SECONDS:
        problem = "stale"
    elif problem is None and at - now > FUTURE_SKEW_SECONDS:
        problem = "future"
    context = status.get("context") if isinstance(status.get("context"), dict) else {}
    summary = {"available": bool(status), "problem": problem, "fresh": problem is None, "at": at,
               "age_seconds": _age(at, now), "max_age_seconds": WATCHDOG_MAX_AGE_SECONDS}
    return summary, open_findings(status.get("findings") or {}), context


def _verdict(watchdog, findings):
    problem = watchdog["problem"]
    if problem == "stale":
        return UNKNOWN, (f"The watchdog's last status is {watchdog['age_seconds']} seconds old, "
                         f"older than {WATCHDOG_MAX_AGE_SECONDS} seconds.")
    if problem is not None:
        return UNKNOWN, _WATCHDOG_PROBLEMS[problem]
    if not findings:
        return HEALTHY, "Every watchdog check is clear."
    first = findings[0]
    return first["severity"], f"{first['label']}: {first['message']}"


def _failed_candidate(failure, now):
    if failure is None:
        return None
    failure = failure if isinstance(failure, dict) else {}
    failed_at = _instant(failure.get("failed_at"))
    modules = failure.get("failed_modules")
    return {"commit": _words(failure.get("commit")), "detail": _words(failure.get("detail")),
            "failed_at": failed_at, "age_seconds": _age(failed_at, now),
            "failed_modules": [item for item in modules if isinstance(item, str)]
            if isinstance(modules, list) else None}


def _deploy(state_root, now, context):
    attestation, problem = _load(state_root / DEPLOY_ATTESTATION)
    attestation = attestation or {}
    commit = _words(attestation.get("deployed_commit"))
    deployed_at = _instant(attestation.get("proved_at"))
    tip = _words(context.get("origin_main_tip"))
    gate = context.get("gate_running")
    return {"available": problem is None, "problem": problem,
            "deployed_commit": commit, "deployed_at": deployed_at,
            "deployed_age_seconds": _age(deployed_at, now),
            "failed_candidate": _failed_candidate(attestation.get("failed_candidate"), now),
            "main_tip": tip,
            "main_tip_deployed": commit.startswith(tip) if commit and tip else None,
            "gate": ("running" if gate else "idle") if isinstance(gate, bool) else None}


def _worker(state_root, now):
    beat, problem = _load(state_root / WORKER_HEARTBEAT)
    if beat is not None and beat.get("schema") != HEARTBEAT_SCHEMA:
        beat, problem = None, "malformed"
    beat = beat or {}
    pid = beat.get("pid")
    at = _instant(beat.get("at"))
    tick = _instant(beat.get("driver_last_tick_at"))
    builds = beat.get("verifying_reviewing")
    count = beat.get("active_build_count")
    return {"available": problem is None, "problem": problem,
            "pid": pid if type(pid) is int and pid > 0 else None,
            "heartbeat_at": at, "heartbeat_age_seconds": _age(at, now),
            "verifying_reviewing": [item for item in builds if isinstance(item, str)]
            if isinstance(builds, list) else None,
            "driver_tick_age_seconds": _age(tick, now),
            "active_build_count": count if type(count) is int and count >= 0 else None}


def _e2e_result(record):
    minutes = _instant(record.get("minutes"))
    return {"outcome": record["outcome"], "at": _instant(record.get("finished_at")),
            "reason": _words(record.get("reason")), "minutes": minutes}


def _end_to_end(state_root, context):
    """The latest finished check results, newest first. The check's own state file
    keeps their times; the watchdog's summary, used when it is absent, does not."""
    state, problem = _load(state_root / E2E_STATE)
    records, source = (state or {}).get("recent"), "e2e-check"
    if not isinstance(records, list):
        summary = context.get("e2e_check")
        records, source = (summary.get("recent") if isinstance(summary, dict) else None), "watchdog"
    if not isinstance(records, list):
        return {"available": False, "source": None, "problem": problem, "latest": None, "recent": []}
    finished = [record for record in records
                if isinstance(record, dict) and record.get("outcome") in ("passed", "failed")]
    recent = [_e2e_result(record) for record in reversed(finished[-RECENT_E2E_RESULTS:])]
    return {"available": True, "source": source, "problem": None,
            "latest": recent[0] if recent else None, "recent": recent}


def _unknown(watchdog, deploy, worker, end_to_end):
    latest = end_to_end["latest"] or {}
    facts = {
        "watchdog.age_seconds": watchdog["age_seconds"],
        "deploy.deployed_commit": deploy["deployed_commit"],
        "deploy.deployed_age_seconds": deploy["deployed_age_seconds"],
        "deploy.failed_candidate": True if deploy["available"] else None,
        "deploy.main_tip": deploy["main_tip"],
        "deploy.gate": deploy["gate"],
        "worker.pid": worker["pid"],
        "worker.heartbeat_age_seconds": worker["heartbeat_age_seconds"],
        "worker.verifying_reviewing": worker["verifying_reviewing"],
        "end_to_end.latest": end_to_end["latest"],
        "end_to_end.latest.at": latest.get("at"),
        "end_to_end.latest.reason": latest.get("reason"),
    }
    failed = deploy["failed_candidate"]
    if failed is not None:
        facts.update({"deploy.failed_candidate.commit": failed["commit"],
                      "deploy.failed_candidate.age_seconds": failed["age_seconds"],
                      "deploy.failed_candidate.detail": failed["detail"]})
    return sorted(name for name, value in facts.items() if value is None)


def read_health(state_root, *, clock=time.time):
    """The health value for the Progress snapshot, read from ``state_root`` at ``clock()``."""
    root, now = Path(state_root), float(clock())
    watchdog, findings, context = _watchdog(root, now)
    verdict, reason = _verdict(watchdog, findings)
    deploy, worker = _deploy(root, now, context), _worker(root, now)
    end_to_end = _end_to_end(root, context)
    return {"schema": SCHEMA, "observed_at": now, "verdict": verdict, "reason": reason,
            "findings": findings, "watchdog": watchdog, "deploy": deploy, "worker": worker,
            "end_to_end": end_to_end, "unknown": _unknown(watchdog, deploy, worker, end_to_end)}


__all__ = ["DOWN_CONDITIONS", "LABELS", "SCHEMA", "VERDICTS", "WATCHDOG_MAX_AGE_SECONDS",
           "finding_label", "open_findings", "read_health"]
