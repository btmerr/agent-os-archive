"""Read-only system diagnostics: install, state root, processes, worktrees."""

from __future__ import annotations

import calendar
import os
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import time

from . import __version__
from .backup import (
    DRILL_FRESH_SECONDS,
    MirrorResolution,
    completed_backups,
    completed_mirrored,
    inspect_backup_set,
    last_drill,
    resolve_mirror,
)
from .graph import Graph
from .paths import (
    DIRECTORY_MODE,
    FILE_MODE,
    audit_state_permissions,
    state_root,
)
from .apns import configuration_health
from .landing import status as landing_status
from .phase_analytics import phase_dwell_section
from .push import read_push_health
from .runner.fly_exec import default_remote_transport
from .runner.remote import (
    HostConfigError,
    diagnose_hosts,
    hosts_registry_identity,
    load_hosts,
)
from .skillscan import scan
from .service import projection_drill_status
from .storage.database import StorageError
from .usage import burn_report, lifetime_usage
from . import policy as policy_mod
from .engine_health import (
    AUTH_STATUS_CODES,
    BOOTSTRAP_POSTURE_ENV_KEYS,
    POSTURE_PROVENANCE_LIVE_SERVICE,
    POSTURE_PROVENANCE_VALUES,
    absent_bootstrap_posture_keys,
    apply_posture_provenance,
    capabilities_with_recorded_canaries,
    present_bootstrap_posture_keys,
    refresh_stale_async,
)

_SKILL_CANDIDATE_LIMIT = 5
_DIAGNOSTIC_ROW_LIMIT = 20
GITHUB_QUOTA_FRESH_SECONDS = 900
ANALYTICS_FRESH_SECONDS = 14 * 24 * 60 * 60
_EXECUTABLE_CANDIDATES = {
    "codex": ("~/.local/bin/codex",),
    "claude": ("~/.local/bin/claude",),
    "opencode": (
        "~/.opencode/bin/opencode", "~/.local/bin/opencode",
        "/opt/homebrew/bin/opencode", "/usr/local/bin/opencode",
    ),
    "kimi": (
        "~/.kimi-code/bin/kimi", "~/.local/bin/kimi",
        "/opt/homebrew/bin/kimi", "/usr/local/bin/kimi",
    ),
    "muse": (
        "~/.local/bin/muse", "/opt/homebrew/bin/muse", "/usr/local/bin/muse",
    ),
    "gh": ("/opt/homebrew/bin/gh", "/usr/local/bin/gh"),
    "git": ("/usr/bin/git",),
}


def _legacy_engine_auth(capabilities: dict[str, dict]) -> dict[str, dict]:
    """Compatibility auth rows derived from the capability authority.

    ``ready`` used to be an independent authentication-probe boolean.  That
    could claim an owner-disabled or failed-canary engine was ready.  Keep the
    field for existing clients, but derive it from admission eligibility and
    carry the governing capability state/reason beside it.
    """
    out: dict[str, dict] = {}
    for engine, capability in capabilities.items():
        auth = dict(capability.get("auth") or {})
        auth_state = str(auth.get("state") or "unknown")
        compatibility_status = str(
            auth.get("status") or "").strip().lower()
        if compatibility_status not in AUTH_STATUS_CODES:
            compatibility_status = {
                "authenticated": "authenticated",
                "not_authenticated": "not_authenticated",
                "unobservable": "authentication_unobservable",
            }.get(auth_state, "unknown")
        out[str(engine)] = {
            "status": compatibility_status,
            "ready": bool(
                (capability.get("eligibility") or {}).get("admission")),
            "observed_at": auth.get("observed_at"),
            "stale": bool(auth.get("stale", True)),
            "capability_state": str(
                capability.get("state") or "unobserved"),
            "reason_code": str(
                capability.get("reason_code") or "capability_missing"),
        }
    return out


def _github_quota(graph: Graph, now: float) -> dict:
    from .storage.github_cache import quota_status
    return quota_status(graph, now)


def _sensitive_permissions(root: Path) -> dict:
    """Constant-cost check of the objects whose exposure actually matters.

    The shallow projection cannot afford a full-tree scan, but silence would
    be worse than a bounded answer: these four paths are the ones that carry
    operational state, the raw APNs tokens, the agent token, and policy.
    """
    targets = [
        (".", root, DIRECTORY_MODE),
        ("operational.db", root / "operational.db", FILE_MODE),
        ("agent-token", root / "agent-token", FILE_MODE),
        ("policy.json", root / "policy.json", FILE_MODE),
    ]
    findings: list[dict[str, object]] = []
    checked = 0
    for label, path, required in targets:
        try:
            observed = stat.S_IMODE(path.lstat().st_mode)
        except OSError:
            continue
        checked += 1
        if observed & ~required:
            findings.append({
                "path": label,
                "mode": f"{observed:04o}",
                "required_mode": f"{required:04o}",
            })
    return {
        "root": root.as_posix(),
        "action": "sensitive-only",
        "exists": root.is_dir(),
        "ok": not findings,
        "checked": checked,
        "findings": findings,
        "full_audit_command": "agentos state-permissions --audit",
    }


def _compact_permission_audit(report: dict) -> dict:
    """Keep deep doctor useful when the state root contains many symlinks.

    The dedicated state-permissions command retains the complete audit. The
    doctor needs a bounded diagnostic projection with exact totals and a
    representative prefix, not megabytes of healthy checkout symlinks.
    """
    compact = dict(report)
    for name in (
        "observed", "changed", "findings", "refused", "skipped_symlinks",
    ):
        rows = list(report.get(name) or [])
        compact[f"{name}_count"] = len(rows)
        compact[f"{name}_truncated_count"] = max(
            0, len(rows) - _DIAGNOSTIC_ROW_LIMIT)
        compact[name] = rows[:_DIAGNOSTIC_ROW_LIMIT]
    return compact


def _cached_github_quota(graph: Graph, now: float) -> dict:
    """Return only the singleton quota observation, never deferral aggregates."""
    from .storage.github_cache import quota_status
    return quota_status(graph, now)


def _executables() -> dict[str, str | None]:
    search_path = (
        "/usr/local/bin:/opt/homebrew/bin:" + os.environ.get("PATH", "")
    )
    return {
        name: (
            _first_existing(candidates) if name in ("opencode", "muse") else
            shutil.which(name, path=search_path) or _first_existing(candidates)
        )
        for name, candidates in _EXECUTABLE_CANDIDATES.items()
    }


def _deferred(detail: str) -> dict:
    return {"status": "deferred", "complete": False, "detail": detail}


def process_local_posture_warning(
    absent_keys: tuple[str, ...] | list[str] | frozenset[str] | set[str],
) -> str | None:
    """Bounded warning when process-local doctor lacks bootstrap-only keys.

    Does not affect exit codes. Live truth remains MCP doctor /
    GET /api/agent/v1/doctor.
    """
    missing = tuple(
        key for key in BOOTSTRAP_POSTURE_ENV_KEYS if key in set(absent_keys)
    )
    if not missing:
        return None
    named = ", ".join(missing)
    return (
        "warning: process-local doctor lacks bootstrap-only env keys "
        f"({named}); live-service engine/admission posture may differ. "
        "MCP doctor / GET /api/agent/v1/doctor is live truth."
    )


def _posture_section(
    *,
    provenance: str,
    present_bootstrap_keys: frozenset[str] | set[str] | None = None,
    inventory_bootstrap_keys: bool = True,
) -> dict:
    """Construction-time posture provenance for engine and admission rows."""
    if provenance not in POSTURE_PROVENANCE_VALUES:
        raise ValueError(f"invalid posture provenance: {provenance}")
    process_local = provenance != POSTURE_PROVENANCE_LIVE_SERVICE
    if not inventory_bootstrap_keys:
        # Live-service owns construction-time posture; ARCH-1 S1 forbids
        # re-reading bootstrap env mid-flight, so key inventory is omitted.
        present: frozenset[str] = frozenset()
        absent: tuple[str, ...] = ()
    else:
        present = frozenset(present_bootstrap_keys or ())
        absent = absent_bootstrap_posture_keys(present)
    warning = (
        process_local_posture_warning(absent) if process_local else None
    )
    return {
        "provenance": provenance,
        "context": (
            "live-service" if provenance == POSTURE_PROVENANCE_LIVE_SERVICE
            else "process-local"
        ),
        "bootstrap_keys_present": sorted(present),
        "bootstrap_keys_absent": list(absent),
        "warning": warning,
    }


def _bootstrap_engine_slots(
    bootstrap_engine_slots: dict[str, int] | None = None,
) -> dict[str, int]:
    """Local-capacity overrides captured at process construction.

    When the caller supplies construction-time slots, use those. Otherwise
    fall back to the historical parse of AGENTOS_ENGINE_SLOTS for library
    diagnose() call sites that predate explicit capture — not a mid-flight
    re-read by MissionService admission (ARCH-1 S1).
    """
    if bootstrap_engine_slots is not None:
        return {
            str(engine).strip().lower(): int(count)
            for engine, count in bootstrap_engine_slots.items()
        }
    slots: dict[str, int] = {}
    for pair in os.environ.get("AGENTOS_ENGINE_SLOTS", "").split(","):
        if "=" not in pair:
            continue
        engine, _, count = pair.partition("=")
        try:
            slots[engine.strip().lower()] = int(count)
        except ValueError:
            continue
    return slots


def _host_utilization(
    root: Path,
    engine_capabilities: dict[str, dict] | None,
    *,
    posture_provenance: str = POSTURE_PROVENANCE_LIVE_SERVICE,
    bootstrap_engine_slots: dict[str, int] | None = None,
) -> dict:
    """Deep, fail-soft view of the capacity facts used by placement."""
    try:
        remote_hosts = load_hosts(root)
        configuration = "configured" if remote_hosts else "not_configured"
    except (HostConfigError, OSError, ValueError):
        remote_hosts = ()
        configuration = "invalid_local_only"

    try:
        store = policy_mod.PolicyStore(policy_mod.policy_path(root))
        policy_slots = policy_mod.parse_engine_slots(
            store.get_string("engine.slots"))
    except Exception:
        policy_slots = policy_mod.parse_engine_slots(
            str(policy_mod.registry()["engine.slots"].default))
    bootstrap_slots = _bootstrap_engine_slots(bootstrap_engine_slots)
    local_slots = {**policy_slots, **bootstrap_slots}
    if engine_capabilities is not None:
        configured = {
            str(engine) for engine, capability in engine_capabilities.items()
            if str(capability.get("state") or "") != "disabled"
        }
        default_counts = set(policy_mod.parse_engine_slots(
            str(policy_mod.registry()["engine.slots"].default)).values())
        default_capacity = (
            next(iter(default_counts)) if len(default_counts) == 1
            else policy_mod.ENGINE_SLOTS_DEGRADED_FALLBACK
        )
        for engine in configured:
            local_slots.setdefault(engine, default_capacity)
        local_slots = {
            engine: capacity for engine, capacity in local_slots.items()
            if engine in configured
        }

    # Without a graph no Build is known to be running.
    running: dict[tuple[str, str], int] = {}
    capacities: list[tuple[str, dict[str, int]]] = [("local", local_slots)]
    capacities.extend((
        host.name,
        {engine: host.engine_slot_cap(engine) for engine in host.engines},
    ) for host in remote_hosts)
    hosts = {}
    for host, engines in capacities:
        hosts[host] = {
            "engines": {
                engine: {
                    "declared_capacity": capacity,
                    "running": running.get((host, engine), 0),
                    "utilization": (
                        running.get((host, engine), 0) / capacity
                        if capacity > 0 else 1.0
                    ),
                }
                for engine, capacity in sorted(engines.items())
            }
        }
    # Provenance labels the admission-capacity projection as a whole. Per-
    # engine capacity dicts keep their established three-key shape so existing
    # equality proofs remain stable.
    return {
        "configuration": configuration,
        "running_state": "RUNNING",
        "provenance": posture_provenance,
        "hosts": hosts,
    }


def _remote_pool_health(root: Path) -> dict:
    """The live normalized registry; parks are recorded only in the native graph."""
    try:
        hosts = load_hosts(root)
        registry_identity = hosts_registry_identity(hosts)
        registry_status = "configured" if hosts else "not_configured"
    except (HostConfigError, OSError, ValueError):
        registry_identity = None
        registry_status = "invalid"
    return {
        "registry_status": registry_status,
        "registry_identity": registry_identity,
        "parked_pools": [],
        "parked_count": 0,
    }


def shallow_diagnose(
    graph: Graph,
    *,
    root: Path | None = None,
    engine_capabilities: dict[str, dict] | None = None,
    posture_provenance: str | None = None,
    present_bootstrap_keys: frozenset[str] | set[str] | None = None,
) -> dict:
    """Size-independent doctor projection for resident HTTP callers.

    Profiling the former ``deep=False`` route against a populated state root
    identified whole-chain verification, lifetime/burn/skill aggregation,
    node-wide counts, and backup/mirror/worktree enumeration as the dominant
    synchronous costs. Each grows with durable history or directory count.
    This boundary therefore permits only fixed filesystem metadata, a
    singleton GitHub observation, current push-channel rows, and a fixed-size
    resident engine projection.

    ``posture_provenance`` defaults to live-service: the resident HTTP path
    (``agent_doctor_projection``) runs inside the serve/worker process that
    owns bootstrap posture and does not pass an override. Process-local CLI
    callers must pass process-local-bootstrap or registered-default.
    """
    if not hasattr(graph, 'database'):
        raise StorageError('storage.native_runtime_unavailable')
    root = Path(root) if root is not None else graph.state_root
    from .storage import diagnostics
    from .storage.db_cost import top_statements
    from .storage.performance_history import long_holds_section
    storage = diagnostics.shallow(graph, root)
    storage['long_holds'] = long_holds_section(root)
    storage['top_statements'] = top_statements(graph)
    provenance = posture_provenance or POSTURE_PROVENANCE_LIVE_SERVICE
    if provenance not in POSTURE_PROVENANCE_VALUES:
        raise ValueError(f"invalid posture provenance: {provenance}")
    inventory = present_bootstrap_keys is not None or (
        provenance != POSTURE_PROVENANCE_LIVE_SERVICE)
    present_keys = (
        frozenset(present_bootstrap_keys)
        if present_bootstrap_keys is not None
        else (
            frozenset()
            if provenance == POSTURE_PROVENANCE_LIVE_SERVICE
            else present_bootstrap_posture_keys()
        )
    )
    posture = _posture_section(
        provenance=provenance,
        present_bootstrap_keys=present_keys,
        inventory_bootstrap_keys=inventory,
    )
    capabilities = (
        {
            str(engine): dict(row)
            for engine, row in engine_capabilities.items()
        }
        if engine_capabilities is not None else None
    )
    if capabilities is not None:
        capabilities = capabilities_with_recorded_canaries(
            graph, capabilities, now=time.time())
        capabilities = apply_posture_provenance(capabilities, provenance)
    heavy = (
        "hosts", "apns", "chain", "lifetime_usage", "usage", "node_counts",
        "processes", "orphans", "dispatch_failures", "skill_candidates",
        "backups", "worktrees_on_disk",
    )
    report = {
        "projection": "shallow",
        "complete": False,
        "version": __version__,
        "package_path": Path(__file__).resolve().parent.as_posix(),
        "state_root": root.as_posix(),
        "state_root_exists": root.is_dir(),
        "executables": _executables(),
        "posture": posture,
        "admission_posture": {
            "provenance": provenance,
            "context": posture["context"],
        },
        "engine_capabilities": capabilities,
        "engine_auth": (
            _legacy_engine_auth(capabilities)
            if capabilities is not None else {
                "status": "unknown",
                "detail": "cached engine capabilities were not supplied",
            }
        ),
        "hosts": {
            "configured": None,
            "valid": None,
            "status": "deferred",
            "hosts": None,
            "detail": "host configuration and reachability require deep doctor",
        },
        "apns": _deferred(
            "notification configuration and delivery health require deep doctor"
        ),
        "chain": {
            **_deferred("full integrity verification requires deep doctor"),
            "healthy": None,
        },
        "integrity_deferred": True,
        "lifetime_usage": _deferred(
            "lifetime usage aggregation requires deep doctor"
        ),
        "usage": _deferred("burn aggregation requires deep doctor"),
        "node_counts": _deferred("node-wide counts require deep doctor"),
        "processes": _deferred(
            "process and orphan enumeration requires deep doctor"
        ),
        "orphans": _deferred(
            "process and orphan enumeration requires deep doctor"
        ),
        "dispatch_failures": _deferred(
            "service-counter diagnostics require deep doctor"
        ),
        "skill_candidates": _deferred(
            "skill-candidate mining requires deep doctor"
        ),
        "backups": _deferred(
            "backup, mirror, and restore-drill enumeration requires deep doctor"
        ),
        "worktrees_on_disk": {
            **_deferred("worktree enumeration requires deep doctor"),
            "directories": None,
            "directory_count": None,
            "directories_truncated_count": None,
            "total_size_bytes": None,
        },
        "state_permissions": _sensitive_permissions(root),
        "landing": _landing_section(root),
        "deferred_sections": list(heavy),
        **storage,
    }
    return report


def _landing_section(root: Path) -> dict:
    """Who holds each landing lock, probed live; never fails doctor."""
    try:
        return {"locks": landing_status(root)}
    except Exception as exc:  # noqa: BLE001 — diagnostics never fail
        return {"error": str(exc)[:200]}


def _analytics_freshness(root: Path, *, now: float | None = None) -> dict:
    """Read generated timestamps without creating or modifying artifacts."""
    moment = time.time() if now is None else now
    baselines = root / "analytics" / "phase-dwell-baselines.json"
    failure_index = root / "analytics" / "failure-index.sqlite3"

    def baseline_generated_at() -> str:
        payload = json.loads(baselines.read_text(encoding="utf-8"))
        return payload["generated_at"]

    def failure_generated_at() -> str:
        connection = sqlite3.connect(
            f"file:{failure_index}?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT value FROM meta WHERE key='generated_at'"
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise ValueError("generated_at metadata is absent")
        return row[0]

    artifacts = {}
    warnings = []
    definitions = (
        ("phase_dwell_baselines", "phase-dwell baselines", baselines,
         baseline_generated_at),
        ("failure_index", "failure index", failure_index,
         failure_generated_at),
    )
    for key, label, path, read_generated_at in definitions:
        row = {
            "path": path.as_posix(),
            "generated_at": None,
            "age_seconds": None,
            "age_days": None,
            "status": "missing",
        }
        if not path.is_file():
            warnings.append(
                f"advisory: {label} freshness is stale because the artifact "
                "is missing; run the analytics refresh")
            artifacts[key] = row
            continue
        try:
            generated_at = read_generated_at()
            if not isinstance(generated_at, str):
                raise ValueError("generated_at is not a string")
            generated_epoch = calendar.timegm(time.strptime(
                generated_at, "%Y-%m-%dT%H:%M:%SZ"))
            age = max(0.0, moment - generated_epoch)
            row.update({
                "generated_at": generated_at,
                "age_seconds": age,
                "age_days": round(age / 86400, 1),
                "status": (
                    "stale" if age > ANALYTICS_FRESH_SECONDS else "fresh"),
            })
            if age > ANALYTICS_FRESH_SECONDS:
                warnings.append(
                    f"advisory: {label} freshness is stale "
                    f"({age / 86400:.1f} days old); run the analytics refresh")
        except Exception as exc:  # noqa: BLE001 — diagnostics never fail
            row["status"] = "unreadable"
            row["detail"] = str(exc)[:200]
            warnings.append(
                f"advisory: {label} freshness is stale because its timestamp "
                "is unavailable; "
                "run the analytics refresh")
        artifacts[key] = row
    return {
        "stale_after_seconds": ANALYTICS_FRESH_SECONDS,
        "artifacts": artifacts,
        "warnings": warnings,
    }


def diagnose(graph: Graph | None = None, *, probe_engine_auth: bool = False,
             probe_hosts: bool = False, mirror: MirrorResolution | None = None,
             host_transport=None,
             engine_capabilities: dict[str, dict] | None = None,
             deep: bool = True,
             posture_provenance: str | None = None,
             present_bootstrap_keys: frozenset[str] | set[str] | None = None,
             bootstrap_engine_slots: dict[str, int] | None = None) -> dict:
    if hasattr(graph, 'database'):
        from .storage.diagnostics import diagnose as native_diagnose
        return native_diagnose(graph, deep=deep, mirror=mirror, probe_hosts=probe_hosts,
            host_transport=host_transport, engine_capabilities=engine_capabilities,
            posture_provenance=posture_provenance, present_bootstrap_keys=present_bootstrap_keys,
            bootstrap_engine_slots=bootstrap_engine_slots)
    if graph is not None:
        raise StorageError('storage.native_runtime_unavailable')
    provenance = posture_provenance or POSTURE_PROVENANCE_LIVE_SERVICE
    if provenance not in POSTURE_PROVENANCE_VALUES:
        raise ValueError(f"invalid posture provenance: {provenance}")
    inventory = present_bootstrap_keys is not None or (
        provenance != POSTURE_PROVENANCE_LIVE_SERVICE)
    present_keys = (
        frozenset(present_bootstrap_keys)
        if present_bootstrap_keys is not None
        else (
            frozenset()
            if provenance == POSTURE_PROVENANCE_LIVE_SERVICE
            else present_bootstrap_posture_keys()
        )
    )
    posture = _posture_section(
        provenance=provenance,
        present_bootstrap_keys=present_keys,
        inventory_bootstrap_keys=inventory,
    )
    if not deep:
        raise ValueError("shallow doctor requires an attached graph")
    root = state_root()
    report: dict = {
        "version": __version__,
        "package_path": Path(__file__).resolve().parent.as_posix(),
        "state_root": root.as_posix(),
        "state_root_exists": root.is_dir(),
        "executables": _executables(),
        "usage": {},
        "posture": posture,
        "admission_posture": {
            "provenance": provenance,
            "context": posture["context"],
        },
    }
    # CLI callers may provide the same capability table used by routing and
    # admission. Without a graph there are no recorded canaries to consult and
    # no auth refresh to start.
    if engine_capabilities is not None:
        capabilities = {
            str(engine): dict(row)
            for engine, row in engine_capabilities.items()
        }
        capabilities = capabilities_with_recorded_canaries(
            None, capabilities, now=time.time())
        capabilities = apply_posture_provenance(capabilities, provenance)
        report["engine_capabilities"] = capabilities
        report["engine_auth"] = _legacy_engine_auth(capabilities)
    else:
        # The explicit local CLI probe stays available in the offline,
        # process-local diagnostic mode; otherwise nothing is probed.
        report["engine_auth"] = {"kimi": (
            _probe_kimi(report["executables"]["kimi"]) if probe_engine_auth
            else {"configured": False, "probe_ok": False,
                  "status": "not_probed", "configuration": None})}
        report["posture"] = {
            **posture,
            "context": "process-local",
            "diagnostic_mode": "offline",
        }
    report["hosts"] = diagnose_hosts(
        root, (host_transport or default_remote_transport(root))
        if probe_hosts else None)
    report["host_utilization"] = _host_utilization(
        root, engine_capabilities,
        posture_provenance=provenance,
        bootstrap_engine_slots=bootstrap_engine_slots,
    )
    report["remote_pool_health"] = _remote_pool_health(root)
    from .storage.host_inventory import reconcile
    report['recovery_inventory'] = reconcile(root)
    # A full audit stats every object under the state root; the shallow,
    # constant-cost projection lives in shallow_diagnose for resident callers.
    report["state_permissions"] = _compact_permission_audit(
        audit_state_permissions(root))
    report["epoch"] = {"epoch": None, "detail": "no graph attached"}
    report["projection_rebuild"] = projection_drill_status(root)
    try:
        push_health = read_push_health(root / "operational.db")
    except Exception:
        # A local, graph-less doctor invocation may point at a state directory
        # that has not been created yet. Diagnostics remain read-only.
        push_health = {}
    report["apns"] = {**configuration_health(), **push_health}
    backup_root = root / "backups"
    completed = completed_backups(root)
    newest = completed[-1] if completed else None
    resolution = resolve_mirror() if mirror is None else mirror
    mirrored = completed_mirrored(resolution.path)
    mirror_newest = mirrored[-1] if mirrored else None
    newest_set = (
        inspect_backup_set(newest, state_root=root, check_artifacts=True)
        if newest is not None else None
    )
    mirror_set = (
        inspect_backup_set(
            mirror_newest, state_root=root, check_artifacts=False)
        if mirror_newest is not None else None
    )
    drill = last_drill(root)
    now = time.time()
    drill_age = (
        max(0.0, now - float(drill["verified_at"])) if drill is not None else None
    )
    mirror_behind = (
        newest is not None
        and resolution.path is not None
        and (mirror_newest is None or mirror_newest.name < newest.name)
    )
    warnings = []
    if resolution.warning:
        warnings.append(resolution.warning)
    if mirror_behind:
        warnings.append(
            "mirror is behind the newest local snapshot; "
            "check the mirror destination before relying on it"
        )
    if newest_set is not None and not newest_set["complete"]:
        codes = ", ".join(
            str(row["code"]) for row in newest_set["findings"][:5])
        warnings.append(
            "newest local recovery backup set is incomplete: " + codes)
    mirror_has_local_companions = (
        mirror_newest is not None and newest is not None
        and mirror_newest.name == newest.name
        and newest_set is not None and newest_set["complete"]
    )
    if (mirror_set is not None and not mirror_set["complete"]
            and not mirror_has_local_companions):
        codes = ", ".join(
            str(row["code"]) for row in mirror_set["findings"][:5])
        warnings.append(
            "newest mirrored recovery backup set is incomplete: " + codes)
    if drill is None:
        warnings.append(
            "no successful restore drill recorded; "
            "run `agentos restore --verify`"
        )
    elif drill_age > DRILL_FRESH_SECONDS:
        warnings.append(
            f"last successful restore drill is {drill_age / 86400:.1f} days old; "
            "run `agentos restore --verify`"
        )
    report["backups"] = {
        "directory": backup_root.as_posix(),
        "completed_count": len(completed),
        "newest_path": newest.as_posix() if newest else None,
        "newest_age_seconds": max(0.0, now - newest.stat().st_mtime)
        if newest else None,
        "newest_set": newest_set,
        "mirror": {
            "path": resolution.path.as_posix() if resolution.path else None,
            "source": resolution.source,
            "coverage": "graph_only",
            "newest_path": mirror_newest.as_posix() if mirror_newest else None,
            "newest_age_seconds": max(0.0, now - mirror_newest.stat().st_mtime)
            if mirror_newest else None,
            "behind_local": mirror_behind,
            "newest_set": mirror_set,
            "uses_local_set_companions": mirror_has_local_companions,
            "effective_recovery_set_complete": bool(
                mirror_set is not None and (
                    mirror_set["complete"] or mirror_has_local_companions)),
            "companion_source": (
                "local_same_snapshot" if mirror_has_local_companions else None),
        },
        "last_restore_drill": (
            {**drill, "age_seconds": drill_age} if drill is not None else None
        ),
        "restore_drill_fresh": (
            drill_age is not None and drill_age <= DRILL_FRESH_SECONDS
        ),
        "warnings": warnings,
    }
    report["worktrees_on_disk"] = worktrees_on_disk_section(root)
    runs_root = root / "runs"
    run_directories = ([path for path in runs_root.iterdir() if path.is_dir()]
                       if runs_root.is_dir() else [])
    report["runs_on_disk"] = {
        "directory_count": len(run_directories),
        "total_size_bytes": sum(
            _directory_size_bytes(path) for path in run_directories),
        "retention": "append-only evidence corpus; pruning requires an "
                     "owner decision with archival (docs/OPERATIONS.md)",
    }
    report["phase_dwell"] = phase_dwell_section(root)
    report["analytics_freshness"] = _analytics_freshness(root)
    report["landing"] = _landing_section(root)
    return report


def worktrees_on_disk_section(root: Path) -> dict:
    """Worktree directories under ``root``; both backends' deep doctors share it."""
    worktrees_root = root / "worktrees"
    directories = []
    if worktrees_root.is_dir():
        for repo_dir in worktrees_root.iterdir():
            if repo_dir.is_dir():
                directories.extend(p for p in repo_dir.iterdir() if p.is_dir())
    directories.sort()
    return {
        "directories": [
            path.as_posix() for path in directories[:_DIAGNOSTIC_ROW_LIMIT]
        ],
        "directory_count": len(directories),
        "directories_truncated_count": max(
            0, len(directories) - _DIAGNOSTIC_ROW_LIMIT),
        "total_size_bytes": sum(
            _directory_size_bytes(path) for path in directories),
    }


def _directory_size_bytes(root: Path) -> int:
    """Best-effort logical size without following links outside a worktree."""
    total = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(metadata.st_mode):
                pending.append(entry)
            else:
                total += metadata.st_size
    return total


def _first_existing(candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return path.as_posix()
    return None


def _probe_kimi(executable: str | None) -> dict:
    """Probe provider configuration without reading or returning credentials."""
    if not executable:
        return {"configured": False, "probe_ok": False,
                "status": "executable_missing", "configuration": None}
    try:
        result = subprocess.run(
            [executable, "provider", "list"], capture_output=True, text=True,
            check=False,
            env={"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
                 "HOME": Path.home().as_posix(), "USER": os.environ.get("USER", "")},
        )
    except OSError as exc:
        return {"configured": False, "probe_ok": False,
                "status": "probe_failed", "configuration": None,
                "error": type(exc).__name__}
    if result.returncode:
        return {"configured": False, "probe_ok": False,
                "status": "probe_failed", "configuration": None,
                "exit_code": result.returncode}
    # Human output intentionally exposes only provider kind/source and model count.
    managed_oauth = any(
        "type=kimi" in line and "source=oauth" in line
        for line in result.stdout.splitlines()
    )
    configured = managed_oauth or any("models=" in line for line in result.stdout.splitlines())
    return {"configured": configured, "probe_ok": True,
            "status": "configured" if configured else "configuration_missing",
            "configuration": "managed_oauth" if managed_oauth else
                             ("provider_configured" if configured else None)}
