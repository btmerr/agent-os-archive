"""Watched engine authentication probes, CLI canaries, and durable health.

Auth probes remain output-free diagnostics. CLI canaries are the primary
engine-health signal: each attempt is a real headless one-prompt invocation
through the configured adapter's argv/env/parser/stdin contract, recorded as
an append-only Event, and cached so admission and fleet projections never
rescan Event history on every request.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import (
    ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed,
)
from pathlib import Path
from typing import Callable, Mapping

from .engine_quota import (
    CANARY_PROBE_VERSION, ENGINE_SIGNAL_SCHEMA_VERSION, FAILURE_AUTH, CODEX_AUTH_ERRORS,
    FAILURE_CANDIDATE, FAILURE_EXECUTABLE_MISSING, FAILURE_QUOTA,
    FAILURE_SCHEMA, FAILURE_TRANSPORT, FAILURE_UNKNOWN, QUOTA_FAMILIES,
    QUOTA_MAX_AGE_SECONDS, QUOTA_SOURCES, QUOTA_STATES, QUOTA_TEXT_TAIL_CHARS,
    SIGNAL_CLASS_CANARY, SIGNAL_CLASS_QUOTA, SIGNAL_CLASSES,
    SIGNAL_FAILURE_TAXONOMY, SIGNAL_OUTCOME_ADVERSE, SIGNAL_OUTCOME_NOMINAL,
    SIGNAL_OUTCOME_NOT_OBSERVED, SIGNAL_PLACEMENT_LOCAL, SIGNAL_PLACEMENTS,
    build_engine_signal, classify_engine_quota, validate_engine_signal,
)
from .ids import content_digest
from .mission import PLANNING_INELIGIBLE_ENGINES
from . import policy as policy_mod
from .runner import egress as egress_mod
from .runner.adapter import RunContext, is_remote_only
from .tool_result import (
    MAX_TEXT_CHARS, OBSERVATION_RECEIPT_SCHEMA_VERSION,
    create_observation_receipt, sanitized_evidence_reference,
    select_observation_receipts, validate_observation_receipt,
)


ENGINE_IDS = ("codex", "claude", "grok", "kimi", "opencode", "hermes", "muse")
CAPABILITY_SCHEMA_VERSION = "engine-capability.v1"
# Hermes is intentionally excluded: its CLI contract is not part of the
# canary set, and unconfigured engines are never invoked.
CANARY_ENGINE_IDS = frozenset(
    {"codex", "claude", "grok", "kimi", "opencode", "muse"})
ENGINE_FAILURE_STATUSES = frozenset({
    "failed", "provider_failed", "provider_error", "transport_failed",
    "transport_error", "not_authenticated", "authentication_failed",
    "supervisor_lost", "supervisor_failed", "spawn_failed", "launch_failed", "timed_out",
    "timeout",
})
ENGINE_FIX_COMMANDS = {
    "codex": "run codex login in the serve tmux session",
    "claude": "run claude login in the serve tmux session",
    "grok": "run grok login in the serve tmux session",
    "kimi": "run kimi login in the serve tmux session",
    "opencode": "authenticate an OpenCode provider in the serve tmux session",
    "hermes": "verify Hermes authentication in the serve tmux session",
    "muse": "sign in with `muse login` (browser) or set META_API_KEY; "
            "stored session lives in ~/.config/muse/auth.json; a canary that "
            "says a model 'does not exist or you lack access' means the Meta "
            "account lacks that model (muse-wonder): request access at Meta "
            "or pin MUSE_FALLBACK_MODEL explicitly",
}

_COMMANDS = {
    "codex": ("codex", "login", "status"),
    "claude": ("claude", "auth", "status"),
    "grok": ("grok", "models"),
    "kimi": ("kimi", "provider", "list"),
    "opencode": ("opencode", "auth", "list"),
    "hermes": ("hermes", "auth", "status"),
    # An offline, no-auth, no-network canary (verified 2026-08-06 against
    # Muse Code 0.1.0): the "echo" provider needs no credentials and exits 0
    # when the CLI itself is healthy, independent of the owner's muse login.
    "muse": ("muse", "exec", "--provider", "echo", "--json",
             "--no-session-log", "ping"),
}
_MARKERS = {
    "codex": ("logged in using chatgpt", "logged in using an api key",
              "chatgpt authentication", "api key authentication"),
    "claude": ("logged in", "authenticated", "claude.ai"),
    "grok": ("logged in",),
    "kimi": ("kimi oauth", "provider: kimi", "provider kimi",
             "managed:kimi-code", "source=oauth"),
    "opencode": ("authenticated provider", "authenticated:"),
    # muse's echo-provider canary reports success via a JSONL
    # run.terminal.completed line rather than an authentication marker.
    "muse": ("run.terminal.completed",),
}
PROBE_TIMEOUT_SECONDS = 5.0
AUTH_CACHE_TTL_SECONDS = 300.0
AUTH_CLOCK_SKEW_SECONDS = 5.0
AUTH_MAX_RECEIPTS = 8
AUTH_STATUS_CODES = frozenset({
    "authenticated",
    "not_authenticated",
    "authentication_unobservable",
    "timed_out",
    "unavailable",
    "unknown",
})

CANARY_EVENT_KIND = "engine.canary"
REMOTE_PAIR_SOURCE = "remote_pool_health"
CANARY_PROMPT = (
    "Agent OS health canary. Reply with exactly this token and nothing else:\n"
    "AGENTOS_CANARY_OK"
)
CANARY_ACK = "AGENTOS_CANARY_OK"
# Compatibility expected durations used only in watchdog reports.
CANARY_TIMEOUT_SECONDS = 45.0
CANARY_GIT_BOOTSTRAP_TIMEOUT_SECONDS = 10.0
CANARY_WATCHDOG_REPORT_SECONDS = 60.0
CANARY_MAX_AGE_SECONDS = 24 * 3600
# Bound on how long the in-memory latest-canary cache is trusted before a
# read re-derives it from the graph. A worker process can record a passing
# or failing canary Event through its own connection without ever touching
# this process's cache directly (a resident serve process, for one) — the
# durable graph, not serve-construction-time state, is the single authority
# doctor and review-transport eligibility must agree with.
CANARY_CACHE_REFRESH_SECONDS = 5.0
CANARY_ERROR_MAX_LEN = 240
CANARY_FAILURE_KINDS = frozenset({
    "timeout", "spawn", "authentication", "nonzero_exit", "parser",
    "unexpected_response",
})
CLAUDE_EXPIRED_OAUTH_ERROR = (
    "Failed to authenticate: OAuth session expired and could not be refreshed"
)
# Muse Code 1.4.6 (observed 2026-10-12) refuses a model the account cannot
# use with exit 1 and this reason in run.terminal.failed and on stderr.
MUSE_MODEL_ACCESS_ERROR = "does not exist or you lack access"
# A refusal the account must fix on the vendor's side (an expired login, a
# model the account lacks access to) is an authentication failure with its
# reason carried in the canary error, never a crash or an unknown exit.
ENGINE_ACCESS_DENIED_MARKERS = {
    "codex": CODEX_AUTH_ERRORS,
    "claude": (CLAUDE_EXPIRED_OAUTH_ERROR,),
    "muse": (MUSE_MODEL_ACCESS_ERROR,),
}

# One canary failure kind maps to exactly one taxonomy value, so an adverse
# total always decomposes into visible, mutually exclusive categories.
CANARY_FAILURE_TAXONOMY = {
    "authentication": FAILURE_AUTH,
    "timeout": FAILURE_TRANSPORT,
    "spawn": FAILURE_TRANSPORT,
    "parser": FAILURE_SCHEMA,
    "unexpected_response": FAILURE_CANDIDATE,
    "nonzero_exit": FAILURE_UNKNOWN,
}
# A spawn failure that names a missing executable is an environment fact, not
# a transport fault; the adapter contract states it as `executable.missing`.
_EXECUTABLE_MISSING_MARKERS = (
    "executable.missing", "no such file or directory",
    "filenotfounderror", "executable not found",
)

# Capture multi-token header values such as "Authorization: Bearer sk-live"
# (a naive "keyword + next token" scrub leaves the credential after Bearer).
_SECRET_FRAGMENT = re.compile(
    r"(?i)\b(token|password|secret|api[_-]?key|authorization|bearer|"
    r"credential|private[_-]?key)\b"
    r"(?:\s*[:=]\s*|\s+)(?:bearer\s+)?\S+"
)
_ENV_SECRET = re.compile(
    r"(?i)\b([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|KEY|CREDENTIAL)"
    r"[A-Z0-9_]*)\s*=\s*\S+"
)
# Standalone credential forms that appear without a keyword prefix in CLI
# stderr (provider API keys, GitHub PATs, Slack bot tokens, xAI keys).
_STANDALONE_SECRET = re.compile(
    r"(?i)\b("
    r"sk-[A-Za-z0-9_\-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|xai-[A-Za-z0-9_\-]{16,}"
    r")\b"
)

_cache_lock = threading.Lock()
_cache: dict[str, dict[str, dict]] = {}
_refreshing: set[str] = set()
_last_refresh_started: dict[str, float] = {}
#: One background auth refresh per cache key at most this often. A receipt
#: the selector can never accept (a truncated probe transcript, for one)
#: stays stale for good; without this floor every watchdog tick re-probed
#: every engine in every project (2026-09-15: 16 grok and 12 opencode CLI
#: launches in 20 s on the worker).
AUTH_REFRESH_MIN_INTERVAL_SECONDS = 60.0

# Latest canary result per graph key / engine. Hydrated from Events, then
# updated on every new attempt this process records; re-hydrated from the
# graph whenever a read finds the cache older than CANARY_CACHE_REFRESH_SECONDS.
_canary_lock = threading.Lock()
_canary_cache: dict[str, dict[str, dict]] = {}
_canary_hydrated: set[str] = set()
_canary_hydrated_at: dict[str, float] = {}
_canary_inflight: dict[str, set[str]] = {}

QUOTA_EVENT_KIND = "engine.quota"
_quota_lock = threading.Lock()
_quota_cache: dict[str, dict[str, dict]] = {}
_quota_hydrated: set[str] = set()

# Durable per-engine planning-turn reply-schema outcome. Two consecutive
# recorded failures make an engine learned-ineligible for planning; any
# recorded pass resets the streak. The streak itself is folded into the
# recorded payload at write time (mirroring quota's pre-classified state),
# so a read never needs to replay an engine's whole history.
PLANNING_SCHEMA_EVENT_KIND = "engine.planning_schema"
_planning_schema_lock = threading.Lock()
_planning_schema_cache: dict[str, dict[str, dict]] = {}
_planning_schema_hydrated: set[str] = set()
PLANNING_INELIGIBLE_STREAK = 2


class EngineCapabilityError(ValueError):
    """Stable startup/configuration error for engine capability facts."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


# Doctor posture provenance for engine/admission bootstrap facts.
# Derives from construction-time context only — never ambient mid-flight
# re-reads of AGENTOS_DISABLED_ENGINES / AGENTOS_ENGINE_SLOTS /
# AGENTOS_REPO_SLOTS (ARCH-1 S1).
POSTURE_PROVENANCE_LIVE_SERVICE = "live-service"
POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP = "process-local-bootstrap"
POSTURE_PROVENANCE_REGISTERED_DEFAULT = "registered-default"
POSTURE_PROVENANCE_VALUES = frozenset({
    POSTURE_PROVENANCE_LIVE_SERVICE,
    POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP,
    POSTURE_PROVENANCE_REGISTERED_DEFAULT,
})
BOOTSTRAP_POSTURE_ENV_KEYS = (
    "AGENTOS_DISABLED_ENGINES",
    "AGENTOS_ENGINE_SLOTS",
    "AGENTOS_REPO_SLOTS",
)


def present_bootstrap_posture_keys(
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Which bootstrap-only posture keys are present in the given environ.

    Capture once at process construction. Presence (not value) decides
    process-local-bootstrap vs registered-default for doctor projections.
    """
    env = os.environ if environ is None else environ
    return frozenset(
        key for key in BOOTSTRAP_POSTURE_ENV_KEYS if key in env
    )


def absent_bootstrap_posture_keys(
    present: frozenset[str] | set[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Bootstrap-only keys missing from a construction-time present set."""
    present_keys = (
        frozenset(present) if present is not None
        else present_bootstrap_posture_keys(environ)
    )
    return tuple(
        key for key in BOOTSTRAP_POSTURE_ENV_KEYS if key not in present_keys
    )


def resolve_posture_provenance(
    *,
    live_service: bool = False,
    present_bootstrap_keys: frozenset[str] | set[str] | None = None,
) -> str:
    """Derive doctor posture provenance from construction-time facts.

    - live-service: projection produced inside the serve/worker process that
      owns the bootstrap posture.
    - process-local-bootstrap: fresh process that itself carried at least one
      bootstrap-only key at spawn.
    - registered-default: bootstrap-only keys absent; values fall back to
      registry defaults.
    """
    if live_service:
        return POSTURE_PROVENANCE_LIVE_SERVICE
    if present_bootstrap_keys:
        return POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP
    return POSTURE_PROVENANCE_REGISTERED_DEFAULT


def apply_posture_provenance(
    capabilities: dict[str, dict],
    provenance: str,
) -> dict[str, dict]:
    """Stamp every engine posture row with an explicit provenance value."""
    if provenance not in POSTURE_PROVENANCE_VALUES:
        raise EngineCapabilityError(
            "engine.posture_provenance.invalid", provenance)
    return {
        str(engine): {**dict(row), "provenance": provenance}
        for engine, row in capabilities.items()
    }


def parse_disabled_engines(raw: str | None) -> frozenset[str]:
    """Parse the owner startup policy without silently accepting typos."""
    value = str(raw or "").strip()
    if value.lower() in ("", "none"):
        return frozenset()
    disabled = frozenset(
        item.strip().lower() for item in value.split(",") if item.strip())
    unknown = sorted(disabled - set(ENGINE_IDS))
    if unknown:
        raise EngineCapabilityError(
            "engine.disabled.unknown", ",".join(unknown))
    return disabled


def _safe_environment() -> dict[str, str]:
    """Minimal environment: enough for CLI config discovery, no secrets."""
    # DEVELOPER_DIR keeps nested /usr/bin/git shims on the harness's
    # receipt-bound toolchain selection (sandboxed suites deny Xcode.app).
    allowed = ("HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "DEVELOPER_DIR")
    env = {key: os.environ[key] for key in allowed if os.environ.get(key)}
    env.update({"CI": "1", "NO_COLOR": "1", "TERM": "dumb"})
    return env


def _probe_command(engine_id: str) -> tuple[str, ...]:
    """Prefer fixed user-local CLI paths when status commands need them."""
    command = _COMMANDS[engine_id]
    candidates: tuple[Path, ...] = ()
    if engine_id == "grok":
        from .runner.adapter import worker_pinned_executable
        configured = os.environ.get("AGENTOS_GROK_BIN")
        candidates = tuple(
            path for path in (
                Path(configured).expanduser() if configured else None,
                worker_pinned_executable("grok"),
                Path("~/.grok/bin/grok").expanduser(),
            ) if path is not None
        )
    elif engine_id == "kimi":
        from .runner.adapter import worker_pinned_executable
        pinned = worker_pinned_executable("kimi")
        candidates = (pinned,) if pinned is not None else (
            Path("~/.kimi-code/bin/kimi").expanduser(),
            Path("~/.local/bin/kimi").expanduser(),
            Path("/opt/homebrew/bin/kimi"),
            Path("/usr/local/bin/kimi"),
        )
    for candidate in candidates:
        if candidate.is_file():
            return (candidate.resolve().as_posix(), *command[1:])
    return command


def _observed_canary_call(
    call: Callable, *, label: str, expected_seconds: float,
):
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(call)
        while True:
            try:
                return pending.result(timeout=CANARY_WATCHDOG_REPORT_SECONDS)
            except FutureTimeout:
                print(
                    "engine watchdog: effort_alive=true "
                    f"stage={label} expected_duration_seconds="
                    f"{expected_seconds:g} verdict=unchanged",
                    flush=True,
                )


def _repository_context() -> dict:
    """Digest-bound local repository context without exposing path contents."""
    root = Path.cwd().resolve()
    identity = content_digest({"repository_root": root.as_posix()})
    try:
        completed = subprocess.run(
            ["/usr/bin/git", "rev-parse", "HEAD"], cwd=root,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, check=False, timeout=2,
        )
        head = completed.stdout.strip() if completed.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        head = ""
    observed_head = head or content_digest({"unversioned_repository": identity})
    return {
        "identity": identity, "base": observed_head,
        "observed_head": observed_head,
    }


def engine_probe_candidate(engine_id: str) -> dict:
    """Current digest-bound candidate context for an authentication probe."""
    command = _probe_command(engine_id)
    repository = _repository_context()
    source_digest = content_digest({
        "source": "agentos.engine_health.probe_engine",
        "schema_version": OBSERVATION_RECEIPT_SCHEMA_VERSION,
    })
    operation_digest = content_digest({
        "operation": "engine_authentication_status", "argv": command,
    })
    containment_digest = content_digest({
        "environment_keys": sorted(_safe_environment()),
        "stdin": "devnull", "capture": ["stdout", "stderr"],
        "output_returned": False,
    })
    capability_digest = content_digest({
        "engine": engine_id, "command": command,
        "semantic_markers": _MARKERS.get(engine_id, ()),
    })
    candidate_digest = content_digest({
        "candidate": engine_id, "source_digest": source_digest,
        "operation_digest": operation_digest,
        "repository_identity": repository["identity"],
        "containment_digest": containment_digest,
        "capability_digest": capability_digest,
    })
    return {
        "candidate": engine_id, "candidate_digest": candidate_digest,
        "source_digest": source_digest,
        "operation_digest": operation_digest,
        "repository": repository,
        "containment_digest": containment_digest,
        "capability_digest": capability_digest,
    }


def _probe_receipt(
    engine_id: str, *, context: Mapping, started_at: float, ended_at: float,
    exit_status: int | None, transport_status: str, semantic_status: str,
    source_available: bool, evidence,
) -> dict:
    evidence_reference = sanitized_evidence_reference(
        evidence, label=f"{engine_id} authentication probe evidence")
    receipt = create_observation_receipt(
        source_digest=context["source_digest"],
        operation_digest=context["operation_digest"],
        candidate=engine_id, candidate_digest=context["candidate_digest"],
        actor="agentos.engine_health", placement="local_process",
        repository_identity=context["repository"]["identity"],
        base=context["repository"]["base"],
        observed_head=context["repository"]["observed_head"],
        containment_digest=context["containment_digest"],
        capability_digest=context["capability_digest"],
        started_at=started_at, ended_at=ended_at, exit_status=exit_status,
        transport_status=transport_status, semantic_status=semantic_status,
        complete=len(str(evidence or "")) <= MAX_TEXT_CHARS,
        truncated=len(str(evidence or "")) > MAX_TEXT_CHARS,
        omitted_count=max(0, len(str(evidence or "")) - MAX_TEXT_CHARS),
        max_age_seconds=AUTH_CACHE_TTL_SECONDS,
        max_clock_skew_seconds=AUTH_CLOCK_SKEW_SECONDS,
        evidence_reference=evidence_reference,
        source_available=source_available,
    )
    status = semantic_status
    if transport_status == "unavailable":
        status = "unavailable"
    elif transport_status == "failed":
        status = "timed_out" if exit_status is None else "not_authenticated"
    receipt.update({
        "status": status,
        "ready": status == "authenticated" and transport_status == "succeeded",
        "observed_at": ended_at,
    })
    return receipt


def probe_engine(engine_id: str, *, run: Callable = subprocess.run) -> dict:
    """Return one output-free, digest-bound authentication observation."""
    if engine_id not in ENGINE_IDS:
        raise ValueError(f"unknown engine: {engine_id}")
    context = engine_probe_candidate(engine_id)
    started_at = time.time()
    if engine_id == "hermes":
        receipt = _probe_receipt(
            engine_id, context=context, started_at=started_at,
            ended_at=time.time(), exit_status=None,
            transport_status="unavailable",
            semantic_status="authentication_unobservable",
            source_available=False, evidence="source unavailable",
        )
        receipt["status"] = "authentication_unobservable"
        return receipt
    try:
        completed = _observed_canary_call(
            lambda: run(
                _probe_command(engine_id), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                check=False, env=_safe_environment(),
            ),
            label=f"{engine_id}_auth",
            expected_seconds=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return _probe_receipt(
            engine_id, context=context, started_at=started_at,
            ended_at=time.time(), exit_status=None,
            transport_status="unavailable",
            semantic_status="authentication_unobservable",
            source_available=False, evidence="source unavailable",
        )
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}".lower()
    authenticated = (completed.returncode == 0 and
                     any(marker in output for marker in _MARKERS[engine_id]))
    return _probe_receipt(
        engine_id, context=context, started_at=started_at,
        ended_at=time.time(), exit_status=completed.returncode,
        transport_status=(
            "succeeded" if completed.returncode == 0 else "failed"),
        semantic_status=(
            "authenticated" if authenticated else "not_authenticated"),
        source_available=True, evidence=output,
    )


def _cache_key(graph=None) -> str:
    return str(getattr(graph, "cache_identity", "default"))


def _receipt_rows(value) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, Mapping)]
    return [dict(value)] if isinstance(value, Mapping) else []


def _coerce_auth_receipt(engine_id: str, observation: Mapping) -> dict:
    """Convert only the established three-field internal seam to v1."""
    row = dict(observation)
    if "schema_version" in row or "receipt_digest" in row:
        return row
    status = str(row.get("status") or "unknown").strip().lower()
    observed = row.get("observed_at")
    try:
        at = float(observed)
    except (TypeError, ValueError):
        return row
    if not math.isfinite(at) or status not in AUTH_STATUS_CODES:
        return row
    context = engine_probe_candidate(engine_id)
    unavailable = status in {"unavailable", "timed_out", "unknown"}
    semantic = status if status in {
        "authenticated", "not_authenticated", "authentication_unobservable",
    } else "authentication_unobservable"
    receipt = _probe_receipt(
        engine_id, context=context, started_at=at, ended_at=at,
        exit_status=(0 if not unavailable else None),
        transport_status=("succeeded" if not unavailable else "unavailable"),
        semantic_status=semantic, source_available=not unavailable,
        evidence="legacy bounded authentication observation",
    )
    receipt["status"] = status
    return receipt


def _auth_receipt_assessment(
    value, *, engine_id: str, now: float,
) -> dict:
    raw_rows = _receipt_rows(value)
    if not raw_rows:
        return {
            "status": "unknown", "ready": False, "observed_at": None,
            "stale": True, "selection": "unavailable",
        }
    rows = [_coerce_auth_receipt(engine_id, row) for row in raw_rows]
    candidate = engine_probe_candidate(engine_id)
    selection = select_observation_receipts(
        rows, candidate=candidate, now=now)
    valid_rows = [
        row for row in rows if validate_observation_receipt(row)["valid"]
        and row.get("candidate") == engine_id
    ]
    observed_at = max(
        (float(row["ended_at"]) for row in valid_rows), default=None)
    status = "unknown"
    if selection in {"current", "stale"} and valid_rows:
        claims = {row["semantic_status"] for row in valid_rows}
        if len(claims) == 1:
            status = next(iter(claims))
    elif selection == "unavailable":
        bounded = {
            str(row.get("status") or "").strip().lower()
            for row in valid_rows
            if str(row.get("status") or "").strip().lower()
            in AUTH_STATUS_CODES
        }
        status = next(iter(bounded)) if len(bounded) == 1 else "unavailable"
    return {
        "status": status,
        "ready": selection == "current" and status == "authenticated",
        "observed_at": observed_at,
        "stale": selection in {"stale", "invalid", "conflicting"},
        "selection": selection,
    }


def cached_auth_table(graph=None, *, now: float | None = None) -> dict[str, dict]:
    """Public, output-free cached table. Missing entries start as unknown."""
    clock = time.time() if now is None else float(now)
    key = _cache_key(graph)
    with _cache_lock:
        table = _cache.get(key, {})
        return {
            engine: _auth_receipt_assessment(
                table.get(engine), engine_id=engine, now=clock)
            for engine in ENGINE_IDS
        }


def refresh_auth_cache(
    graph=None, *, probe: Callable = probe_engine,
    engine_ids=None,
) -> dict[str, dict]:
    key = _cache_key(graph)
    if engine_ids is None:
        engine_ids = getattr(graph, "_engine_auth_probe_ids", set(ENGINE_IDS) - parse_disabled_engines(os.environ.get("AGENTOS_DISABLED_ENGINES", "claude")))
    targets = tuple(
        engine for engine in ENGINE_IDS
        if engine in set(ENGINE_IDS if engine_ids is None else engine_ids))
    observations = {engine: probe(engine) for engine in targets}
    with _cache_lock:
        table = _cache.setdefault(key, {})
        for engine, value in observations.items():
            rows = _receipt_rows(table.get(engine))
            rows.append(dict(value))
            table[engine] = rows[-AUTH_MAX_RECEIPTS:]
    return cached_auth_table(graph)


def refresh_stale_async(graph=None, *, engine_ids=None) -> None:
    """Start at most one daemon refresh per graph and return immediately."""
    key = _cache_key(graph)
    if engine_ids is None:
        engine_ids = getattr(graph, "_engine_auth_probe_ids", set(ENGINE_IDS) - parse_disabled_engines(os.environ.get("AGENTOS_DISABLED_ENGINES", "claude")))
    targets = tuple(
        engine for engine in ENGINE_IDS
        if engine in set(ENGINE_IDS if engine_ids is None else engine_ids))
    auth = cached_auth_table(graph)
    stale = tuple(engine for engine in targets if auth[engine]["stale"])
    if not stale:
        return
    with _cache_lock:
        if key in _refreshing:
            return
        started = _last_refresh_started.get(key)
        if (started is not None
                and time.time() - started < AUTH_REFRESH_MIN_INTERVAL_SECONDS):
            return
        _refreshing.add(key)
        _last_refresh_started[key] = time.time()

    def worker() -> None:
        try:
            try:
                refresh_auth_cache(graph, engine_ids=stale)
            except Exception:
                # Diagnostics and service ticks must remain available even if
                # every CLI probe (or a concurrently closing graph) fails.
                pass
        finally:
            with _cache_lock:
                _refreshing.discard(key)

    threading.Thread(target=worker, name="agentos-engine-auth", daemon=True).start()


def set_cached_observation(graph, engine_id: str, observation: dict) -> None:
    """Small explicit seam used by service recovery and deterministic tests."""
    key = _cache_key(graph)
    with _cache_lock:
        table = _cache.setdefault(key, {})
        rows = _receipt_rows(table.get(engine_id))
        rows.append(_coerce_auth_receipt(engine_id, observation))
        table[engine_id] = rows[-AUTH_MAX_RECEIPTS:]


# ---------------------------------------------------------------------------
# CLI canaries
# ---------------------------------------------------------------------------


def configured_canary_engines(engines: dict | None) -> list[str]:
    """Configured canary-eligible engines with a local CLI (never Hermes /
    unconfigured / remote-only: their Fly host has its own launch canary)."""
    engines = dict(engines or {})
    return sorted(name for name, adapter in engines.items()
                  if name in CANARY_ENGINE_IDS and not is_remote_only(adapter))


def sanitize_canary_error(
    text: object, *, max_len: int = CANARY_ERROR_MAX_LEN,
    exact_secrets: tuple[str, ...] = (),
) -> str:
    """Bound and secret-scrub a failure detail; never persist raw stdout/env."""
    cleaned = " ".join(str(text or "").split())
    for secret in exact_secrets:
        if secret:
            cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = _SECRET_FRAGMENT.sub(
        lambda m: f"{m.group(1)}=<redacted>", cleaned)
    cleaned = _ENV_SECRET.sub(lambda m: f"{m.group(1)}=<redacted>", cleaned)
    cleaned = _STANDALONE_SECRET.sub("<redacted>", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _bounded_text_tail(path: Path, limit: int) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - limit))
            return stream.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def canary_failure_category(failure_kind: object, error: object = "") -> str:
    """The one taxonomy value for a canary failure kind and its detail."""
    kind = str(failure_kind or "").strip().lower()
    category = CANARY_FAILURE_TAXONOMY.get(kind, FAILURE_UNKNOWN)
    if category != FAILURE_TRANSPORT or kind != "spawn":
        return category
    detail = str(error or "").lower()
    return (
        FAILURE_EXECUTABLE_MISSING
        if any(marker in detail for marker in _EXECUTABLE_MISSING_MARKERS)
        else FAILURE_TRANSPORT
    )


def canary_signal(
    *, engine: str, passed: bool, observed_at: float,
    failure_kind: object = None, error: object = "",
    quota_limited: bool = False,
    placement: str = SIGNAL_PLACEMENT_LOCAL,
    eligible: bool = True, eligibility_reason: str = "canary_eligible",
) -> dict:
    """The signal envelope for one canary attempt, local or remote.

    A capacity refusal is recorded as a quota failure rather than engine
    deterioration, so a provider limit never reads as a broken engine.
    """
    if passed:
        return build_engine_signal(
            signal_class=SIGNAL_CLASS_CANARY, engine=engine,
            probe_version=CANARY_PROBE_VERSION, placement=placement,
            observed_at=observed_at, outcome=SIGNAL_OUTCOME_NOMINAL,
            eligible=eligible, eligibility_reason=eligibility_reason)
    category = (
        FAILURE_QUOTA if quota_limited
        else canary_failure_category(failure_kind, error))
    return build_engine_signal(
        signal_class=SIGNAL_CLASS_CANARY, engine=engine,
        probe_version=CANARY_PROBE_VERSION, placement=placement,
        observed_at=observed_at, outcome=SIGNAL_OUTCOME_ADVERSE,
        failure_category=category, eligible=eligible,
        eligibility_reason=eligibility_reason)


def _carried_signal(row: Mapping) -> dict | None:
    """A stored envelope, validated. Never invents one that was not recorded."""
    carried = row.get("signal")
    if carried is None:
        return None
    try:
        return validate_engine_signal(carried)
    except ValueError:
        return None


def derived_canary_signal(result: Mapping) -> dict | None:
    """Envelope for a live canary result recorded by the current probe path.

    Write-side only. Reads never derive: an Event stored without an envelope
    stays without one, so reports can name the missing metadata instead of
    assuming this probe version, placement, and eligibility applied to it.
    """
    engine = str(result.get("engine") or "")
    observed = result.get("observed_at")
    carried = _carried_signal(result)
    if (carried is not None and carried["engine"] == engine.lower()
            and carried["observed_at"] == observed):
        return carried
    if engine not in CANARY_ENGINE_IDS or type(observed) not in (int, float):
        return None
    quota = result.get("quota_observation")
    quota_limited = bool(
        isinstance(quota, Mapping)
        and str(quota.get("state") or "") in {"exhausted", "cooldown"})
    return canary_signal(
        engine=engine, passed=bool(result.get("passed")),
        observed_at=float(observed),
        failure_kind=result.get("failure_kind"), error=result.get("error"),
        quota_limited=quota_limited,
        placement=str(result.get("placement") or SIGNAL_PLACEMENT_LOCAL))


def _public_canary_result(result: dict) -> dict:
    """Projection-safe view: no argv, env, stdout, or credentials."""
    out = {
        "engine": str(result.get("engine") or ""),
        "passed": bool(result.get("passed")),
        "latency_ms": max(0, int(result.get("latency_ms") or 0)),
        "observed_at": result.get("observed_at"),
    }
    signal = _carried_signal(result)
    if signal is not None:
        out["signal"] = signal
    if result.get("event_id"):
        out["event_id"] = result["event_id"]
    if not out["passed"]:
        error = result.get("error")
        if error:
            out["error"] = sanitize_canary_error(error)
        kind = result.get("failure_kind")
        if kind in CANARY_FAILURE_KINDS:
            out["failure_kind"] = kind
    return out


def _result_from_event(event) -> dict | None:
    """Decode one current-shape canary Event, failing closed otherwise."""
    payload = dict(event.payload or {})
    engine = payload.get("engine")
    passed = payload.get("passed")
    observed = payload.get("observed_at")
    latency = payload.get("latency_ms")
    current_shape = (
        engine in CANARY_ENGINE_IDS,
        type(passed) is bool,
        type(observed) in (int, float),
        type(latency) is int,
    )
    if not all(current_shape):
        return None
    if not math.isfinite(float(observed)):
        return None
    if latency < 0:
        return None
    result = {
        "engine": engine,
        "passed": passed,
        "latency_ms": latency,
        "observed_at": float(observed),
        "event_id": event.id,
    }
    # A legacy Event without an envelope stays legible, but never gains
    # invented signal semantics: reports exclude it by explicit reason.
    if isinstance(payload.get("signal"), Mapping):
        result["signal"] = payload["signal"]
    if not result["passed"]:
        if payload.get("error"):
            result["error"] = sanitize_canary_error(payload.get("error"))
        kind = payload.get("failure_kind")
        if kind in CANARY_FAILURE_KINDS:
            result["failure_kind"] = kind
    return result


def _bootstrap_canary_git_repository(worktree: Path) -> None:
    """Make a canary-owned temporary worktree a real, empty Git work tree.

    Codex refuses to run outside a Git repository, so a bare temp directory
    made the canary fail for a reason that says nothing about engine health.
    The canary owns this directory, so initializing it is the honest fix:
    adapter argv/env/trust contracts stay untouched. Host git configuration
    is kept out with the same minimal-environment practice as the probes.

    Raises on any failure; callers report that as a spawn failure.
    """
    env = _safe_environment()
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    })
    completed = _observed_canary_call(
        lambda: subprocess.run(
            ["git", "init", "--quiet", str(worktree)],
            cwd=str(worktree), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            check=False,
        ),
        label="git_bootstrap",
        expected_seconds=CANARY_GIT_BOOTSTRAP_TIMEOUT_SECONDS,
    )
    if int(getattr(completed, "returncode", 1) or 0) != 0:
        detail = (getattr(completed, "stderr", "") or
                  getattr(completed, "stdout", "") or "").strip()
        raise RuntimeError(
            f"git init exited {completed.returncode}: {detail or 'no output'}")


def run_engine_canary(
    engine_id: str,
    adapter,
    *,
    run: Callable = subprocess.run,
    timeout_seconds: float = CANARY_TIMEOUT_SECONDS,
    worktree: Path | None = None,
    placement: str = SIGNAL_PLACEMENT_LOCAL,
) -> dict:
    """One watched headless canary through an engine adapter's real contract.

    Pass requires exit code 0 AND the expected acknowledgement in the parsed
    response. Elapsed time only reports watchdog liveness; spawn failures,
    nonzero exits, parser errors, and unexpected responses decide the result.

    Every attempt carries a versioned signal envelope naming its probe
    version, placement, eligibility, opportunity, outcome, and failure
    category. The envelope is reporting metadata only; it never changes
    routing, admission, or quarantine.
    """
    if engine_id not in CANARY_ENGINE_IDS:
        raise ValueError(f"engine not canary-eligible: {engine_id}")
    if placement not in SIGNAL_PLACEMENTS:
        raise ValueError(f"unknown canary placement: {placement}")
    started = time.monotonic()
    observed_at = time.time()
    exact_secrets: tuple[str, ...] = ()

    def _fail(
        kind: str, error: str, *, exit_code: int | None = None,
        stderr: object = "", error_fields=(),
    ) -> dict:
        latency = max(0, int((time.monotonic() - started) * 1000))
        result = {
            "engine": engine_id,
            "passed": False,
            "latency_ms": latency,
            "observed_at": observed_at,
            "failure_kind": kind,
            "error": sanitize_canary_error(error, exact_secrets=exact_secrets),
        }
        quota = classify_engine_quota(
            engine_id, succeeded=False, exit_code=exit_code,
            stderr_tail=stderr, error_fields=error_fields,
            observed_at=observed_at, source="canary", placement=placement,
        )
        if quota is not None:
            result["quota_observation"] = quota
        result["signal"] = canary_signal(
            engine=engine_id, passed=False, observed_at=observed_at,
            failure_kind=kind, error=error, quota_limited=quota is not None,
            placement=placement)
        return result

    temp_root = None
    try:
        if worktree is None:
            temp_root = tempfile.TemporaryDirectory(prefix="agentos-canary-")
            root = Path(temp_root.name)
            worktree = root / "worktree"
            worktree.mkdir()
            # Sibling, never inside the worktree: prompt/stdout/stderr
            # artifacts must not show up as untracked files in the tree the
            # adapter sandboxes.
            run_dir = root / "run"
            run_dir.mkdir()
            try:
                _bootstrap_canary_git_repository(worktree)
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                return _fail("spawn", f"git bootstrap failed: {exc}")
        else:
            worktree = Path(worktree)
            worktree.mkdir(parents=True, exist_ok=True)
            run_dir = worktree / ".agentos-canary-run"
            run_dir.mkdir(parents=True, exist_ok=True)

        prompt_path = run_dir / "prompt"
        prompt_path.write_text(CANARY_PROMPT, encoding="utf-8")
        try:
            # The canary launches under the same egress cell a mission
            # would, so a wrong engine host list fails here, loudly and
            # cheaply, before it strands a real run.
            prepared = adapter.prepare_run(RunContext(
                worktree=worktree, run_dir=run_dir,
                prompt_path=prompt_path, network=False,
                egress=egress_mod.mission_egress(
                    {"network": False},
                    mode=policy_mod.get_enum("scope.executor_egress")),
            ))
            env = {str(k): str(v) for k, v in prepared.environment.items()}
            configured_secret = env.get("CLAUDE_CODE_OAUTH_TOKEN")
            if engine_id == "claude" and configured_secret:
                exact_secrets = (configured_secret,)
            argv = list(prepared.argv)
        except Exception as exc:
            return _fail("spawn", f"launch preparation failed: {exc}")

        try:
            # Same lifecycle as a mission run: the cell's proxy is up for
            # exactly this launch and its environment reaches the engine.
            with egress_mod.run_cell(run_dir) as cell_environment:
                env = {**env, **cell_environment}
                if prepared.stdin_mode == "devnull":
                    completed = _observed_canary_call(
                        lambda: run(
                            list(argv), cwd=str(worktree), env=env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, check=False,
                        ),
                        label=f"{engine_id}_canary",
                        expected_seconds=float(timeout_seconds),
                    )
                else:
                    completed = _observed_canary_call(
                        lambda: run(
                            list(argv), cwd=str(worktree), env=env,
                            input=CANARY_PROMPT,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, check=False,
                        ),
                        label=f"{engine_id}_canary",
                        expected_seconds=float(timeout_seconds),
                    )
        except egress_mod.EgressError as exc:
            return _fail("spawn", f"egress cell failed: {exc}")
        except (OSError, subprocess.SubprocessError) as exc:
            return _fail("spawn", f"launch failed: {exc}")

        # Materialize the supervisor stream artifact, then parse that file's
        # text — the same contract as service run-usage enrichment. Real
        # adapters consume JSONL stream content (not an ad-hoc PIPE string
        # treated as a final message by test doubles).
        stdout_path = run_dir / "stdout"
        stderr_path = run_dir / "stderr"
        if getattr(completed, "stdout", None) is not None:
            stdout_path.write_text(
                completed.stdout or "", encoding="utf-8", errors="replace")
        elif not stdout_path.is_file():
            stdout_path.write_text("", encoding="utf-8")
        if getattr(completed, "stderr", None) is not None:
            stderr_path.write_text(
                completed.stderr or "", encoding="utf-8", errors="replace")
        elif not stderr_path.is_file():
            stderr_path.write_text("", encoding="utf-8")
        stderr = _bounded_text_tail(stderr_path, QUOTA_TEXT_TAIL_CHARS)
        if not stderr:
            stderr = str(getattr(completed, "stderr", None) or "")[
                -QUOTA_TEXT_TAIL_CHARS:]

        try:
            stream_text = stdout_path.read_text(
                encoding="utf-8", errors="replace")
            summary = adapter.parse_stream(stream_text)
            response = getattr(summary, "final_message", None) or ""
        except Exception as exc:
            return _fail(
                "parser", f"parse failed: {exc}",
                exit_code=getattr(completed, "returncode", None),
                stderr=stderr,
            )

        if int(getattr(completed, "returncode", 1) or 0) != 0:
            errors = [str(item) for item in getattr(summary, "errors", ()) or ()]
            detail = (stderr or response or f"exit {completed.returncode}").strip()
            markers = ENGINE_ACCESS_DENIED_MARKERS.get(engine_id, ())
            denied = next(
                (text for text in (*errors, detail)
                 if any(marker in text for marker in markers)), None)
            kind = "nonzero_exit"
            if denied is not None:
                # The parsed stream reason is the precise detail; the stderr
                # tail may bury it under unrelated banners.
                kind, detail = "authentication", denied.strip()
            return _fail(
                kind,
                f"exit {completed.returncode}: {detail or 'nonzero exit'}",
                exit_code=completed.returncode,
                stderr=stderr,
                error_fields=errors,
            )

        if CANARY_ACK not in str(response):
            return _fail(
                "unexpected_response",
                "canary response missing expected acknowledgement",
                exit_code=completed.returncode,
                stderr=stderr,
                error_fields=getattr(summary, "errors", ()) or (),
            )

        latency = max(0, int((time.monotonic() - started) * 1000))
        result = {
            "engine": engine_id,
            "passed": True,
            "latency_ms": latency,
            "observed_at": observed_at,
        }
        result["quota_observation"] = classify_engine_quota(
            engine_id, succeeded=True, exit_code=0,
            observed_at=observed_at, source="canary", placement=placement,
        )
        result["signal"] = canary_signal(
            engine=engine_id, passed=True, observed_at=observed_at,
            placement=placement)
        return result
    finally:
        if temp_root is not None:
            temp_root.cleanup()


def record_canary_event(graph, result: dict):
    """Append one Event for a canary attempt and refresh the latest-result cache."""
    payload = {
        "kind": CANARY_EVENT_KIND,
        "engine": str(result["engine"]),
        "passed": bool(result.get("passed")),
        "latency_ms": max(0, int(result.get("latency_ms") or 0)),
        "observed_at": float(result.get("observed_at") or time.time()),
    }
    quota = result.get("quota_observation")
    if quota is None and payload["passed"]:
        quota = classify_engine_quota(
            payload["engine"], succeeded=True, exit_code=0,
            observed_at=payload["observed_at"], source="canary",
        )
    elif quota is None and result.get("error"):
        quota = classify_engine_quota(
            payload["engine"], succeeded=False, exit_code=None,
            error_fields=(result.get("error"),),
            observed_at=payload["observed_at"], source="canary",
        )
    if not payload["passed"]:
        if result.get("error"):
            payload["error"] = (
                "engine capacity temporarily unavailable"
                if quota is not None
                else sanitize_canary_error(result["error"])
            )
        kind = result.get("failure_kind")
        if kind in CANARY_FAILURE_KINDS:
            payload["failure_kind"] = kind
    signal = derived_canary_signal({
        **result, "quota_observation": quota,
        "observed_at": payload["observed_at"],
    })
    if signal is not None:
        payload["signal"] = signal
    event = graph.put_node("Event", payload, {"creator": "agentos"})
    public = _public_canary_result({
        **result, "event_id": event.id, **(
            {"signal": payload["signal"]} if "signal" in payload else {}),
    })
    if quota is not None:
        record_quota_event(graph, quota)
        if not payload["passed"]:
            public["error"] = "engine capacity temporarily unavailable"
    set_cached_canary(graph, public["engine"], public)
    return event, public


def set_cached_canary(graph, engine_id: str, result: dict) -> None:
    key = _cache_key(graph)
    with _canary_lock:
        _canary_cache.setdefault(key, {})[engine_id] = _public_canary_result(result)
        _canary_hydrated.add(key)
        # This process just durably wrote the result it is caching, so the
        # cache is maximally fresh — no need to force the next read to
        # re-scan the graph before CANARY_CACHE_REFRESH_SECONDS elapses.
        _canary_hydrated_at[key] = time.time()


def clear_canary_cache(graph=None) -> None:
    """Test / recovery seam: drop hydrated canary state for a graph."""
    key = _cache_key(graph)
    with _canary_lock:
        _canary_cache.pop(key, None)
        _canary_hydrated.discard(key)
        _canary_hydrated_at.pop(key, None)
        _canary_inflight.pop(key, None)


def _canary_cache_fresh(key: str, clock: float) -> bool:
    hydrated_at = _canary_hydrated_at.get(key)
    return (
        key in _canary_hydrated and hydrated_at is not None
        and clock - hydrated_at < CANARY_CACHE_REFRESH_SECONDS
    )


def hydrate_canary_cache(graph, *, now: float | None = None,
                         force: bool = False) -> dict[str, dict]:
    """Load each engine's newest canary Event, re-deriving from the durable
    graph whenever the cache is older than CANARY_CACHE_REFRESH_SECONDS.

    A worker process can append a passing or failing canary Event through
    its own connection without ever calling into this process's cache — the
    graph is the single authority, this is only a short-lived read-side
    optimization over it, never a serve-construction-time snapshot.
    """
    key = _cache_key(graph)
    clock = time.time() if now is None else float(now)
    with _canary_lock:
        if not force and _canary_cache_fresh(key, clock):
            return {
                engine: dict(row)
                for engine, row in (_canary_cache.get(key) or {}).items()
            }
    found: dict[str, dict] = {}
    # Bounded, indexed read: the newest engine.canary Event per engine,
    # never the full unbounded Event history.
    from .storage.node_reads import latest_canaries
    events = latest_canaries(graph)
    for event in events:
        engine = str(event.payload.get("engine") or "")
        if not engine or engine in found:
            continue
        result = _result_from_event(event)
        if result is not None:
            found[engine] = result
    with _canary_lock:
        _canary_cache[key] = {
            engine: _public_canary_result(row) for engine, row in found.items()
        }
        _canary_hydrated.add(key)
        _canary_hydrated_at[key] = clock
        return {
            engine: dict(row) for engine, row in _canary_cache[key].items()
        }


def latest_canary_result(graph, engine_id: str, *, now: float | None = None) -> dict | None:
    """Cached latest canary for one engine; re-hydrates when stale."""
    key = _cache_key(graph)
    clock = time.time() if now is None else float(now)
    with _canary_lock:
        if _canary_cache_fresh(key, clock):
            row = (_canary_cache.get(key) or {}).get(engine_id)
            return dict(row) if row else None
    hydrate_canary_cache(graph, now=clock)
    with _canary_lock:
        row = (_canary_cache.get(key) or {}).get(engine_id)
        return dict(row) if row else None


def cached_canary_table(graph, *, now: float | None = None) -> dict[str, dict]:
    """All known latest canaries for a graph (re-hydrates when stale)."""
    return hydrate_canary_cache(graph, now=now)


def readiness_canary_table(graph, *, now: float | None = None) -> dict[str, dict]:
    """Read the cache or bounded latest durable observations, never history.

    Computing the graph key still checks the caller's current access. Durable
    fallback does not refresh the cache or extend observation freshness.
    """
    key = _cache_key(graph)
    clock = time.time() if now is None else float(now)
    with _canary_lock:
        if _canary_cache_fresh(key, clock) and _canary_cache.get(key):
            return {engine: dict(row) for engine, row in _canary_cache[key].items()}
    from .storage.node_reads import latest_canaries
    events = latest_canaries(graph)
    found = {}
    for event in events:
        row = _result_from_event(event)
        if row is not None and not canary_is_stale(row, now=clock):
            found[row["engine"]] = {**_public_canary_result(row), "cache_state": "stale"}
    return found


def fly_hosted_available(service, engine: str) -> bool:
    """A Fly-hosted engine has no local canary; its host registry state is the readiness fact (2026-10-13)."""
    try:
        from .runner.fly_exec import remote_only_states
        states = remote_only_states(getattr(service, "engines", {}) or {}, service.state_root, service.graph)
    except Exception:
        return False
    return (states.get(engine) or (None,))[0] == "available"


def readiness_targets(service) -> dict[str, str | None]:
    """Readiness engines: a local canary engine maps to None, a Fly-hosted one to its host state.

    The core has no local canaries; without its Fly-hosted engines readiness
    counted 0 healthy engines while its workers ran missions (2026-10-14).
    The host states are read once per call.
    """
    engines = getattr(service, "engines", {}) or {}
    targets: dict[str, str | None] = dict.fromkeys(configured_canary_engines(engines))
    try:
        from .runner.fly_exec import remote_only_states
        targets.update({name: state for name, (state, _reason) in remote_only_states(
            engines, service.state_root, service.graph).items() if name in CANARY_ENGINE_IDS})
    except Exception:
        pass  # no host registry: only local canaries count
    return dict(sorted(targets.items()))


def startup_gated(service, targets: dict[str, str | None]) -> bool:
    """Whether readiness waits on the worker startup barrier: only for local
    canary engines (None). A Fly-hosted engine's host state does not wait, or
    the release watcher sees the core not ready and restores the image."""
    return None in targets.values() and not bool(getattr(service, "startup_canaries_ready", False))


def canary_passed(service, engine: str, canary: dict, host_state: str | None = None) -> bool:
    """Readiness verdict for one engine: a fresh passing canary, or a Fly host that can run it."""
    if host_state is not None:
        return host_state == "available"
    return (bool(canary.get("passed")) and not canary_is_stale(canary)) or fly_hosted_available(service, engine)


def refresh_readiness_canaries(graph) -> None:
    """Background refresh; failure leaves the existing expiry unchanged."""
    try:
        hydrate_canary_cache(graph, force=True)
    except Exception:
        import traceback
        traceback.print_exc()


def _public_quota_observation(observation: dict) -> dict:
    """Validate and copy the closed, output-free quota payload."""
    row = dict(observation or {})
    engine = str(row.get("engine") or "").strip().lower()
    state = str(row.get("state") or "").strip().lower()
    source = str(row.get("source") or "").strip().lower()
    family = str(row.get("family") or "").strip().lower()
    if not engine or state not in QUOTA_STATES:
        raise EngineCapabilityError("engine.quota.invalid_observation")
    if source not in QUOTA_SOURCES or family not in QUOTA_FAMILIES:
        raise EngineCapabilityError("engine.quota.invalid_code")
    try:
        observed = float(row["observed_at"])
        expires = float(row["expires_at"])
        maximum = int(row.get("max_age_seconds") or QUOTA_MAX_AGE_SECONDS)
    except (KeyError, TypeError, ValueError) as exc:
        raise EngineCapabilityError(
            "engine.quota.invalid_timing") from exc
    if (observed != observed or expires != expires or observed < 0
            or expires < observed or maximum != QUOTA_MAX_AGE_SECONDS
            or expires > observed + maximum):
        raise EngineCapabilityError("engine.quota.invalid_timing")
    out = {
        "engine": engine, "state": state, "observed_at": observed,
        "source": source, "family": family, "expires_at": expires,
        "max_age_seconds": maximum,
    }
    carried = row.get("signal")
    if carried is not None:
        try:
            signal = validate_engine_signal(carried)
        except ValueError as exc:
            raise EngineCapabilityError("engine.quota.invalid_signal") from exc
        if (signal["signal_class"] != SIGNAL_CLASS_QUOTA
                or signal["engine"] != engine
                or signal["observed_at"] != observed):
            raise EngineCapabilityError("engine.quota.signal_mismatch")
        out["signal"] = signal
    cooldown = row.get("cooldown_until")
    if state in {"exhausted", "cooldown"}:
        try:
            cooldown = float(cooldown)
        except (TypeError, ValueError) as exc:
            raise EngineCapabilityError(
                "engine.quota.cooldown_required", state) from exc
        if (cooldown != cooldown or cooldown < observed
                or cooldown > observed + QUOTA_MAX_AGE_SECONDS):
            raise EngineCapabilityError("engine.quota.invalid_timing")
        out["cooldown_until"] = cooldown
    elif cooldown is not None:
        raise EngineCapabilityError("engine.quota.unexpected_cooldown")
    event_id = row.get("event_id")
    if isinstance(event_id, str) and event_id:
        out["event_id"] = event_id
    return out


def _quota_order(row: dict) -> tuple[float, str]:
    return (float(row.get("observed_at") or 0), str(row.get("event_id") or ""))


def set_cached_quota(graph, engine_id: str, observation: dict) -> bool:
    """Publish only if this observation is not older than resident evidence."""
    key = _cache_key(graph)
    public = _public_quota_observation({
        **observation, "engine": engine_id,
    })
    with _quota_lock:
        table = _quota_cache.setdefault(key, {})
        current = table.get(public["engine"])
        if current is not None and _quota_order(public) < _quota_order(current):
            _quota_hydrated.add(key)
            return False
        table[public["engine"]] = public
        _quota_hydrated.add(key)
        return True


def record_quota_event(graph, observation: dict, *, run_id: str | None = None,
                       once_per_execution: bool = False):
    """Append sanitized capacity evidence and optionally attach it to a Run."""
    public = _public_quota_observation(observation)
    if once_per_execution and (run_id is None or not public["source"].startswith("execution.")):
        raise ValueError("engine.quota.execution_binding_required")
    payload = {
        "kind": QUOTA_EVENT_KIND,
        **{key: public[key] for key in (
            "engine", "state", "observed_at", "source", "family",
            "expires_at", "max_age_seconds",
        )},
    }
    if "cooldown_until" in public:
        payload["cooldown_until"] = public["cooldown_until"]
    if "signal" in public:
        payload["signal"] = public["signal"]
    with graph.transaction() as tx:
        if once_per_execution and any(
            str(event.payload.get("source") or "").startswith("execution.")
            for event in tx.produced_events(run_id, kind=QUOTA_EVENT_KIND)
        ):
            return None
        event = tx.put_node("Event", payload, {"creator": "agentos"})
        if run_id is not None:
            tx.put_edge(str(run_id), event.id, "produced")
    public = {**public, "event_id": event.id}
    set_cached_quota(graph, public["engine"], public)
    return event, dict(public)


def _quota_from_event(event) -> dict:
    return _public_quota_observation({
        **dict(event.payload or {}), "event_id": event.id,
    })


def clear_quota_cache(graph=None) -> None:
    """Test/recovery seam: force the next quota read to rehydrate Events."""
    key = _cache_key(graph)
    with _quota_lock:
        _quota_cache.pop(key, None)
        _quota_hydrated.discard(key)


def hydrate_quota_cache(graph) -> dict[str, dict]:
    """Hydrate each engine's newest observed fact, not latest-written Event."""
    key = _cache_key(graph)
    with _quota_lock:
        if key in _quota_hydrated:
            return {
                engine: dict(row)
                for engine, row in (_quota_cache.get(key) or {}).items()
            }
    found: dict[str, dict] = {}
    for event in graph.iter_events(kind=QUOTA_EVENT_KIND):
        try:
            row = _quota_from_event(event)
        except EngineCapabilityError:
            # Legacy or malformed graph data cannot become admission evidence.
            continue
        current = found.get(row["engine"])
        if current is None or _quota_order(row) > _quota_order(current):
            found[row["engine"]] = row
    with _quota_lock:
        # A recorder may have committed while this snapshot was hydrating.
        # Keep the newer observed fact rather than overwrite it with the snapshot.
        for engine, row in (_quota_cache.get(key) or {}).items():
            if engine not in found or _quota_order(row) > _quota_order(found[engine]):
                found[engine] = row
        _quota_cache[key] = found
        _quota_hydrated.add(key)
        return {engine: dict(row) for engine, row in found.items()}


def latest_quota_observation(graph, engine_id: str) -> dict | None:
    row = hydrate_quota_cache(graph).get(str(engine_id).lower())
    return dict(row) if row is not None else None


def cached_quota_table(graph) -> dict[str, dict]:
    return hydrate_quota_cache(graph)


# Explicit names used by callers that prefer the full engine-capacity wording.
record_engine_quota_event = record_quota_event
latest_engine_quota_observation = latest_quota_observation
hydrate_engine_quota_cache = hydrate_quota_cache
clear_engine_quota_cache = clear_quota_cache


def _public_planning_schema_observation(row: dict) -> dict:
    """Validate and copy one closed planning-schema outcome record."""
    engine = str(row.get("engine") or "").strip().lower()
    passed = row.get("passed")
    if not engine or type(passed) is not bool:
        raise EngineCapabilityError("engine.planning_schema.invalid_observation")
    try:
        observed_at = float(row["observed_at"])
        consecutive_failures = int(row.get("consecutive_failures") or 0)
    except (KeyError, TypeError, ValueError) as exc:
        raise EngineCapabilityError(
            "engine.planning_schema.invalid_timing") from exc
    if not math.isfinite(observed_at) or consecutive_failures < 0:
        raise EngineCapabilityError("engine.planning_schema.invalid_timing")
    out = {
        "engine": engine, "passed": passed, "observed_at": observed_at,
        "consecutive_failures": consecutive_failures,
    }
    event_id = row.get("event_id")
    if isinstance(event_id, str) and event_id:
        out["event_id"] = event_id
    return out


def _planning_schema_order(row: dict) -> tuple[float, str]:
    return (float(row.get("observed_at") or 0), str(row.get("event_id") or ""))


def set_cached_planning_schema(graph, engine_id: str, observation: dict) -> bool:
    """Publish only if this observation is not older than resident evidence."""
    key = _cache_key(graph)
    public = _public_planning_schema_observation({
        **observation, "engine": engine_id,
    })
    with _planning_schema_lock:
        table = _planning_schema_cache.setdefault(key, {})
        current = table.get(public["engine"])
        if current is not None and _planning_schema_order(public) < _planning_schema_order(current):
            _planning_schema_hydrated.add(key)
            return False
        table[public["engine"]] = public
        _planning_schema_hydrated.add(key)
        return True


def clear_planning_schema_cache(graph=None) -> None:
    """Test / recovery seam: force the next planning-schema read to rehydrate."""
    key = _cache_key(graph)
    with _planning_schema_lock:
        _planning_schema_cache.pop(key, None)
        _planning_schema_hydrated.discard(key)


def _planning_schema_from_event(event) -> dict:
    return _public_planning_schema_observation({
        **dict(event.payload or {}), "event_id": event.id,
    })


def hydrate_planning_schema_cache(graph) -> dict[str, dict]:
    """Hydrate each engine's newest recorded planning-schema outcome."""
    key = _cache_key(graph)
    with _planning_schema_lock:
        if key in _planning_schema_hydrated:
            return {
                engine: dict(row)
                for engine, row in (_planning_schema_cache.get(key) or {}).items()
            }
    found = _planning_schema_latest(graph.iter_events(kind=PLANNING_SCHEMA_EVENT_KIND))
    with _planning_schema_lock:
        _planning_schema_cache[key] = found
        _planning_schema_hydrated.add(key)
        return {engine: dict(row) for engine, row in found.items()}


def _planning_schema_latest(events):
    found = {}
    for event in events:
        try:
            row = _planning_schema_from_event(event)
        except EngineCapabilityError:
            # Legacy or malformed graph data cannot become admission evidence.
            continue
        current = found.get(row["engine"])
        if current is None or _planning_schema_order(row) > _planning_schema_order(current):
            found[row["engine"]] = row
    return found


def cached_planning_schema_table(graph) -> dict[str, dict]:
    return hydrate_planning_schema_cache(graph)


def record_planning_schema_event(
    graph, engine_id: str, *, passed: bool, observed_at: float | None = None,
):
    """Append one durable planning-turn reply-schema outcome.

    The consecutive-failure streak is computed against this engine's prior
    recorded outcome and folded into the payload: any recorded pass resets
    it to zero, a recorded failure extends it. Callers derive learned
    planning-ineligibility from the streak alone, never by replaying history.
    """
    engine_id = str(engine_id).strip().lower()
    cached_planning_schema_table(graph)
    with graph.transaction() as tx:
        prior = _planning_schema_latest(tx.iter_events(kind=PLANNING_SCHEMA_EVENT_KIND)).get(engine_id)
        prior_streak = int(prior.get("consecutive_failures") or 0) if prior else 0
        payload = {"kind": PLANNING_SCHEMA_EVENT_KIND, "engine": engine_id,
                   "passed": bool(passed), "consecutive_failures": 0 if passed else prior_streak + 1,
                   "observed_at": float(observed_at) if observed_at is not None else time.time()}
        _public_planning_schema_observation(payload)
        event = tx.put_node("Event", payload, {"creator": "agentos"})
    public = {**payload, "event_id": event.id}
    set_cached_planning_schema(graph, engine_id, public)
    return event, dict(public)


def learned_planning_ineligible_engines(graph) -> frozenset[str]:
    """Engines whose most recently recorded outcomes are two-plus fails."""
    table = cached_planning_schema_table(graph)
    return frozenset(
        engine for engine, row in table.items()
        if int(row.get("consecutive_failures") or 0) >= PLANNING_INELIGIBLE_STREAK
    )


def run_canary_cycle(
    engines: dict,
    graph,
    *,
    run: Callable = subprocess.run,
    timeout_seconds: float = CANARY_TIMEOUT_SECONDS,
    concurrent: bool = True,
    invoke: Callable | None = None,
    record: bool = True,
) -> dict[str, dict]:
    """Run one canary for every configured canary-eligible engine.

    Concurrent by default so startup latency is the slowest engine, not the
    sum. Results are recorded as Events and written into the latest-result
    cache before returning.
    """
    invoke = invoke or (
        lambda engine_id, adapter, **kwargs: run_engine_canary(
            engine_id, adapter, run=run, timeout_seconds=timeout_seconds,
        )
    )
    targets = configured_canary_engines(engines)
    results: dict[str, dict] = {}
    if not targets:
        return results

    def _one(engine_id: str) -> dict:
        adapter = engines[engine_id]
        try:
            return invoke(engine_id, adapter)
        except Exception as exc:
            observed_at = time.time()
            error = sanitize_canary_error(f"canary raised: {exc}")
            return {
                "engine": engine_id,
                "passed": False,
                "latency_ms": 0,
                "observed_at": observed_at,
                "failure_kind": "spawn",
                "error": error,
                "signal": canary_signal(
                    engine=engine_id, passed=False, observed_at=observed_at,
                    failure_kind="spawn", error=error),
            }

    if concurrent and len(targets) > 1:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futures = {pool.submit(_one, engine_id): engine_id for engine_id in targets}
            for future in as_completed(futures):
                engine_id = futures[future]
                results[engine_id] = future.result()
    else:
        for engine_id in targets:
            results[engine_id] = _one(engine_id)

    public: dict[str, dict] = {}
    for engine_id, result in results.items():
        if record and graph is not None:
            _, public[engine_id] = record_canary_event(graph, result)
        else:
            row = _public_canary_result(result)
            if graph is not None:
                set_cached_canary(graph, engine_id, row)
            public[engine_id] = row
    return public


def canary_is_stale(result: dict | None, *, now: float | None = None,
                    max_age: float = CANARY_MAX_AGE_SECONDS) -> bool:
    if result is None:
        return True
    clock = time.time() if now is None else float(now)
    observed = result.get("observed_at")
    if observed is None:
        return True
    age = clock - float(observed)
    return age != age or age < 0 or age >= float(max_age)


def _auth_capability(observation: dict | None, *, now: float) -> dict:
    row = dict(observation or {})
    if "schema_version" in row or "receipt_digest" in row:
        engine_id = str(row.get("candidate") or "")
        if engine_id in ENGINE_IDS:
            row = _auth_receipt_assessment(
                row, engine_id=engine_id, now=now)
    observed_status = str(row.get("status") or "unknown").strip().lower()
    # Status is produced by our bounded probe, not provider prose.  Still
    # fail closed at the record boundary so injected/legacy observations
    # cannot turn arbitrary text (or secrets) into public doctor output.
    status = (
        observed_status
        if observed_status in AUTH_STATUS_CODES
        else "unknown"
    )
    selection = str(row.get("selection") or "current")
    state = {
        "authenticated": "authenticated",
        "not_authenticated": "not_authenticated",
        "authentication_unobservable": "unobservable",
    }.get(status, "unknown")
    observed = row.get("observed_at")
    try:
        age = now - float(observed)
        stale = (
            not math.isfinite(age) or age < -AUTH_CLOCK_SKEW_SECONDS
            or age > AUTH_CACHE_TTL_SECONDS
        )
    except (TypeError, ValueError):
        stale = True
    if selection != "current":
        state = "unknown"
        stale = stale or selection in {"stale", "invalid", "conflicting"}
    return {
        "state": state,
        "status": status,
        "reason_code": status,
        "observed_at": float(observed) if observed is not None else None,
        "stale": stale,
        "source": "cli_auth_probe" if observed is not None else "none",
        "selection": selection if selection in {
            "current", "stale", "conflicting", "unavailable", "invalid",
        } else "invalid",
    }


def _canary_capability(
    engine_id: str, observation: dict | None, *, now: float,
) -> dict:
    if engine_id not in CANARY_ENGINE_IDS:
        return {
            "state": "not_applicable", "observed_at": None,
            "stale": False, "source": "none",
        }
    row = dict(observation or {})
    if not row:
        return {
            "state": "unobserved", "observed_at": None,
            "stale": True, "source": "none",
        }
    observed = row.get("observed_at")
    out = {
        "state": "passed" if row.get("passed") else "failed",
        "observed_at": float(observed) if observed is not None else None,
        "stale": canary_is_stale(row, now=now),
        "source": CANARY_EVENT_KIND,
    }
    for key in ("event_id", "latency_ms", "failure_kind", "error"):
        if row.get(key) is not None:
            out[key] = row[key]
    return out


def _canary_outcome(canary: dict) -> tuple[str, str]:
    if canary["state"] == "passed" and not canary["stale"]:
        return "available", "canary_passed"
    if canary["state"] == "failed" and not canary["stale"]:
        return "unhealthy", "canary_failed"
    if canary["state"] == "unobserved":
        return "unobserved", "canary_missing"
    return "unobserved", "canary_stale"


def _remote_canary_capability(pairs: list[Mapping]) -> dict:
    """Canary dimension of a remote-only engine from its Fly pair records."""
    out = {
        "state": "unobserved", "observed_at": None, "stale": False,
        "source": REMOTE_PAIR_SOURCE, "pairs": len(pairs),
    }
    if not pairs:
        return out
    healthy = [row for row in pairs if not row.get("parked")]
    observed = [
        float(row["observed_at"]) for row in pairs
        if row.get("observed_at") is not None]
    out["observed_at"] = max(observed) if observed else None
    if healthy:
        out["state"] = "passed"
        return out
    out["state"] = "failed"
    first = pairs[0]
    out["host"] = str(first.get("host") or "")
    out["error"] = sanitize_canary_error(first.get("error") or "parked")
    return out


#: Capability reasons meaning no host can run the engine until the host
#: catalog, a host's park, or the owner's setting changes: every Fly host
#: parked, none serving it, or disabled. A quota cooldown or a stale canary
#: clears on its own and is not one of them.
NO_HEALTHY_HOST_REASONS = frozenset({
    "fly_host_parked", "fly_host_missing", "remote_canary_failed", "owner_disabled"})
#: Admission wording for an unhealthy reason whose canary row has no error.
UNHEALTHY_DETAIL = {"fly_host_parked": "every Fly host that serves it is parked"}


def no_healthy_host(capability) -> bool:
    return bool(capability) and capability.get("reason_code") in NO_HEALTHY_HOST_REASONS


def _remote_canary_outcome(canary: dict) -> tuple[str, str]:
    if canary["state"] == "passed":
        return "available", "remote_canary_passed"
    if canary["state"] == "failed":
        return "unhealthy", "remote_canary_failed"
    return "unobserved", "remote_canary_missing"


def _default_pair_reader(graph, host: str, engine: str, identity):
    """The durable remote_pool_health record for one pair, or None."""
    from .storage import remote_health
    if identity is None:
        return None
    row = remote_health.read(graph, host, engine, identity)
    if not row or row["registry_identity"] != identity:
        return None
    return {"parked": bool(row["parked"]),
            "error": str(row["reason"] or "") or None}


def remote_pair_records(
    engines, state_root, graph, *, read_pair: Callable | None = None,
    hosts=None,
) -> dict[str, list[dict]]:
    """Fly (host, engine) launch-canary records per remote-only engine.

    Reads the same durable ``remote_pool_health`` rows the service's
    placement canary parks and passes. ``read_pair(graph, host, engine,
    identity)`` and ``hosts`` are injectable so callers and tests need no
    live service; a pair with no record has never been tried.
    """
    names = sorted(
        name for name, adapter in (engines or {}).items()
        if is_remote_only(adapter))
    if not names or graph is None:
        return {}
    from .runner.remote import hosts_registry_identity
    if hosts is None:
        from .runner.fly_exec import HostConfigError, load_hosts
        try:
            hosts = load_hosts(state_root)
        except HostConfigError:
            hosts = ()
    identity = hosts_registry_identity(hosts)
    reader = read_pair or _default_pair_reader
    records: dict[str, list[dict]] = {}
    for name in names:
        rows = []
        for host in hosts:
            if host.kind != "fly" or name not in host.engines:
                continue
            row = reader(graph, host.name, name, identity)
            if row:
                rows.append({**dict(row), "host": host.name})
        records[name] = rows
    return records


def _needs_recorded_canary(capability: dict) -> bool:
    return all((
        capability.get("schema_version") == CAPABILITY_SCHEMA_VERSION,
        capability.get("reason_code") in {
            "canary_missing", "canary_stale",
        },
    ))


def _observation_order(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("-inf")


def capabilities_with_recorded_canaries(
    graph, capabilities: dict[str, dict], *, now: float | None = None,
) -> dict[str, dict]:
    """Fill cold/stale capability rows from current durable canary Events.

    This is a read-only doctor seam. A usable in-process verdict remains
    authoritative; only rows whose governing canary is missing or stale
    consult the bounded graph-backed cache. Upstream configuration, owner
    policy, executable, and quota verdicts are never replaced by this
    fallback.
    """
    table = {
        str(engine): {
            **dict(capability),
            "canary": dict((capability.get("canary") or {})),
            "eligibility": dict((capability.get("eligibility") or {})),
        }
        for engine, capability in capabilities.items()
    }
    candidates = {
        engine for engine, capability in table.items()
        if _needs_recorded_canary(capability)
    }
    if graph is None or not candidates:
        return table

    clock = time.time() if now is None else float(now)
    recorded = cached_canary_table(graph, now=clock)
    for engine in candidates:
        observation = recorded.get(engine)
        if observation is None:
            continue
        current = table[engine]["canary"]
        if _observation_order(current.get("observed_at")) > _observation_order(
                observation.get("observed_at")):
            continue

        canary = _canary_capability(engine, observation, now=clock)
        state, reason = _canary_outcome(canary)
        ready = state == "available"
        table[engine].update({
            "state": state,
            "reason_code": reason,
            "observed_at": canary["observed_at"],
            "stale": bool(canary["stale"]),
            "source": canary["source"],
            "canary": canary,
            "eligibility": {
                **table[engine]["eligibility"],
                "automatic_routing": ready,
                "admission": ready,
            },
        })
    return table


def _quota_capability(observation: dict | None, *, now: float) -> dict:
    """Normalize typed evidence and age every state at a fixed upper bound."""
    if observation is None:
        return {
            "state": "unknown", "cooldown_until": None,
            "observed_at": None, "stale": True, "source": "unobserved",
        }
    row = dict(observation)
    state = str(row.get("state") or "")
    if state not in {"available", "exhausted", "cooldown"}:
        raise EngineCapabilityError("engine.quota.invalid_state", state)
    observed = row.get("observed_at")
    source = str(row.get("source") or "").strip()
    if (observed is None or not re.fullmatch(
            r"[a-z][a-z0-9_.-]{0,63}", source)
            or source == "unobserved"):
        raise EngineCapabilityError(
            "engine.quota.untrusted_observation", state)
    cooldown = row.get("cooldown_until")
    if state in {"exhausted", "cooldown"} and cooldown is None:
        raise EngineCapabilityError(
            "engine.quota.cooldown_required", state)
    try:
        observed_at = float(observed)
        maximum = int(row.get("max_age_seconds") or QUOTA_MAX_AGE_SECONDS)
        expires = row.get("expires_at")
        expires_at = (
            float(expires) if expires is not None
            else observed_at + maximum
        )
        cooldown_at = (
            float(cooldown) if cooldown is not None else None)
    except (TypeError, ValueError) as exc:
        raise EngineCapabilityError("engine.quota.invalid_timing") from exc
    if (maximum < 1 or maximum > QUOTA_MAX_AGE_SECONDS
            or not math.isfinite(observed_at)
            or not math.isfinite(expires_at)
            or (cooldown_at is not None and not math.isfinite(cooldown_at))):
        raise EngineCapabilityError("engine.quota.invalid_timing")
    if state in {"exhausted", "cooldown"}:
        expires_at = min(expires_at, cooldown_at)
    age = now - observed_at
    stale = bool(
        age != age or age < 0 or age >= maximum or now >= expires_at)
    out = {
        "state": state,
        "cooldown_until": cooldown_at,
        "observed_at": observed_at,
        "stale": stale,
        "source": source,
        "expires_at": expires_at,
        "max_age_seconds": maximum,
    }
    family = row.get("family")
    if family is not None:
        family = str(family).strip()
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", family):
            raise EngineCapabilityError("engine.quota.invalid_family")
        out["family"] = family
    return out


def build_engine_capability_table(
    *,
    configured_engines,
    discovered_engines,
    disabled_engines,
    startup_observed_at: float,
    auth_observations: dict | None = None,
    canary_observations: dict | None = None,
    quota_observations: dict | None = None,
    planning_schema_observations: dict | None = None,
    graph_observations_available: bool = True,
    now: float | None = None,
    posture_provenance: str | None = None,
    remote_only_states: Mapping[str, tuple[str, str]] | None = None,
    remote_pair_observations: Mapping[str, list[Mapping]] | None = None,
) -> dict[str, dict]:
    """Pure engine-capability.v1 projection over explicit observations.

    ``configured_engines`` covers any configured phase adapter/transport;
    individual consumers still intersect eligibility with their phase map.
    Quota has no implicit discovery path: absent typed evidence is ``unknown``
    and does not overrule a fresh real canary.

    ``planning_schema_observations`` is optional, per-engine latest
    ``record_planning_schema_event`` rows (as returned by
    ``cached_planning_schema_table``). Omitting it — every caller that
    predates this dimension — means no engine is learned planning-ineligible;
    the declared ``PLANNING_INELIGIBLE_ENGINES`` list still applies either way.

    ``posture_provenance`` is optional construction-time labeling for doctor
    projections (live-service / process-local-bootstrap / registered-default).
    Routing callers may omit it; doctor entrypoints stamp it explicitly.

    ``remote_only_states`` maps an engine with no local CLI to its
    ``(state, reason_code)`` from Fly host evidence. That replaces the
    local canary dimension; quota cooldown still applies first.

    ``remote_pair_observations`` maps a remote-only engine to its Fly
    (host, engine) pair records from :func:`remote_pair_records`. When given
    for an engine, those launch-canary records govern it: a local
    ``engine.canary`` row is ignored, any unparked pair is available, every
    pair parked is unhealthy with the pair's sanitized error, and no record
    at all is ``unobserved``/``remote_canary_missing``.

    ``graph_observations_available`` is false only for service-shaped stubs
    without a real Graph. Their missing quota evidence remains fail-open and
    is explicitly typed as degraded instead of impersonating a full read.
    """
    clock = time.time() if now is None else float(now)
    configured = set(configured_engines or ())
    discovered = set(discovered_engines or ())
    disabled = set(disabled_engines or ())
    auth_rows = dict(auth_observations or {})
    canary_rows = dict(canary_observations or {})
    quota_rows = dict(quota_observations or {})
    planning_schema_rows = dict(planning_schema_observations or {})
    remote_only = dict(remote_only_states or {})
    remote_pairs = {
        str(engine): list(rows or ())
        for engine, rows in (remote_pair_observations or {}).items()}
    names = sorted(
        set(ENGINE_IDS) | configured | discovered | disabled |
        set(auth_rows) | set(canary_rows) | set(quota_rows))
    if posture_provenance is not None and (
            posture_provenance not in POSTURE_PROVENANCE_VALUES):
        raise EngineCapabilityError(
            "engine.posture_provenance.invalid", str(posture_provenance))
    table = {}
    for engine_id in names:
        executable = {
            "state": "available" if engine_id in discovered else "missing",
            "observed_at": float(startup_observed_at),
            "stale": False,
            "source": "startup_adapter_resolution",
        }
        auth = _auth_capability(auth_rows.get(engine_id), now=clock)
        if engine_id in remote_pairs:
            canary = _remote_canary_capability(remote_pairs[engine_id])
        else:
            canary = _canary_capability(
                engine_id, canary_rows.get(engine_id), now=clock)
        quota = _quota_capability(quota_rows.get(engine_id), now=clock)
        if not graph_observations_available:
            quota["consultation"] = {
                "schema_version": "engine-capability-degradation.v1",
                "state": "degraded",
                "reason_code": "quota_graph_unavailable",
                "source": "service_without_graph",
            }

        if engine_id in disabled:
            state, reason = "disabled", "owner_disabled"
            observed_at, stale, source = (
                float(startup_observed_at), False, "owner_policy")
        elif engine_id not in discovered:
            state, reason = "unavailable", "executable_missing"
            observed_at, stale, source = (
                float(startup_observed_at), False,
                "startup_adapter_resolution")
        elif engine_id not in configured:
            state, reason = "unavailable", "adapter_unconfigured"
            observed_at, stale, source = (
                float(startup_observed_at), False,
                "startup_adapter_resolution")
        elif (quota["state"] in {"exhausted", "cooldown"}
              and not quota["stale"]):
            state = "cooldown"
            reason = (
                "quota_exhausted" if quota["state"] == "exhausted"
                else "quota_cooldown")
            observed_at, stale, source = (
                quota["observed_at"], False, quota["source"])
        elif engine_id in remote_pairs and (
                remote_only.get(engine_id, ("available",))[0] == "available"):
            state, reason = _remote_canary_outcome(canary)
            observed_at, stale, source = (
                canary["observed_at"], False, canary["source"])
        elif engine_id in remote_only:
            state, reason = remote_only[engine_id]
            observed_at, stale, source = clock, False, "fly_host_registry"
        elif engine_id in CANARY_ENGINE_IDS:
            observed_at = canary["observed_at"]
            stale, source = canary["stale"], canary["source"]
            state, reason = _canary_outcome(canary)
        else:
            state, reason = "available", "adapter_available"
            observed_at, stale, source = (
                float(startup_observed_at), False,
                "startup_adapter_resolution")

        selectable = (
            engine_id in configured and engine_id in discovered
            and engine_id not in disabled)
        ready = state == "available"
        planning_schema = planning_schema_rows.get(engine_id) or {}
        learned_planning_ineligible = (
            int(planning_schema.get("consecutive_failures") or 0)
            >= PLANNING_INELIGIBLE_STREAK)
        planning_eligible = (
            engine_id not in PLANNING_INELIGIBLE_ENGINES
            and not learned_planning_ineligible)
        row = {
            "schema_version": CAPABILITY_SCHEMA_VERSION,
            "engine": engine_id,
            "state": state,
            "reason_code": reason,
            "observed_at": observed_at,
            "stale": bool(stale),
            "source": source,
            "executable": executable,
            "auth": auth,
            "canary": canary,
            "quota": quota,
            "eligibility": {
                "selectable": selectable,
                "automatic_routing": ready,
                "admission": ready,
                "planning": planning_eligible,
            },
        }
        if posture_provenance is not None:
            row["provenance"] = posture_provenance
        table[engine_id] = row
    return table


def schedule_stale_canary_refresh(
    engines: dict,
    graph,
    *,
    now: float | None = None,
    run: Callable = subprocess.run,
    timeout_seconds: float = CANARY_TIMEOUT_SECONDS,
    invoke: Callable | None = None,
    max_age: float = CANARY_MAX_AGE_SECONDS,
) -> list[str]:
    """Start at most one non-overlapping daily refresh per stale engine.

    Returns immediately after launching background workers; never blocks the
    resident driver loop on CLI completion.
    """
    key = _cache_key(graph)
    clock = time.time() if now is None else float(now)
    launched: list[str] = []
    for engine_id in configured_canary_engines(engines):
        latest = latest_canary_result(graph, engine_id)
        if not canary_is_stale(latest, now=clock, max_age=max_age):
            continue
        with _canary_lock:
            inflight = _canary_inflight.setdefault(key, set())
            if engine_id in inflight:
                continue
            inflight.add(engine_id)
        launched.append(engine_id)

        def worker(engine: str = engine_id) -> None:
            try:
                run_canary_cycle(
                    {engine: engines[engine]}, graph, run=run,
                    timeout_seconds=timeout_seconds, concurrent=False,
                    invoke=invoke, record=True,
                )
            except Exception:
                pass
            finally:
                with _canary_lock:
                    _canary_inflight.get(key, set()).discard(engine)

        threading.Thread(
            target=worker, name=f"agentos-canary-{engine_id}", daemon=True,
        ).start()
    return launched


# ---------------------------------------------------------------------------
# Engine-signal window analytics
#
# Read-only, descriptive comparison of recorded probe observations. Nothing
# here selects an engine, changes weights, admits work, or quarantines
# anything: a window that cannot be compared honestly is reported as
# incomparable with a concrete reason instead of yielding a rate.
# ---------------------------------------------------------------------------

ENGINE_SIGNAL_WINDOW_SCHEMA_VERSION = "engine-signal-window.v1"
ENGINE_SIGNAL_COMPARISON_SCHEMA_VERSION = "engine-signal-comparison.v1"
ENGINE_SIGNAL_REPORT_SCHEMA_VERSION = "engine-signal-report.v1"
SIGNAL_CONFIDENCE_LEVEL = 0.95
_SIGNAL_CONFIDENCE_Z = 1.959963984540054
SIGNAL_WINDOW_NAMES = ("current", "previous")
SIGNAL_WINDOW_SECONDS = 7 * 24 * 3600.0
SIGNAL_PLACEMENT_UNATTRIBUTED = "unattributed"

INCOMPARABLE_METADATA_MISSING = "required_metadata_missing"
INCOMPARABLE_ZERO_OPPORTUNITY = "zero_eligible_opportunity"
INCOMPARABLE_PLACEMENT = "placement_mismatch"
INCOMPARABLE_SEMANTICS = "signal_semantics_changed"
INCOMPARABLE_PROBE_VERSION = "probe_version_changed"
INCOMPARABLE_WINDOW_DURATION = "window_duration_unequal"
INCOMPARABLE_OPPORTUNITY_INCOMPLETE = "observation_opportunity_incomplete"
INCOMPARABLE_RATE_UNDEFINED = "adverse_rate_undefined"
# Evaluated in this order; the first match is the reported reason and every
# match stays visible in the comparison's reasons list.
SIGNAL_INCOMPARABLE_REASONS = (
    INCOMPARABLE_METADATA_MISSING, INCOMPARABLE_ZERO_OPPORTUNITY,
    INCOMPARABLE_PLACEMENT, INCOMPARABLE_SEMANTICS,
    INCOMPARABLE_PROBE_VERSION, INCOMPARABLE_WINDOW_DURATION,
    INCOMPARABLE_OPPORTUNITY_INCOMPLETE, INCOMPARABLE_RATE_UNDEFINED,
)

EXCLUDED_METADATA_MISSING = "signal_metadata_missing"
EXCLUDED_INELIGIBLE = "ineligible_under_recorded_rules"
EXCLUDED_NOT_OBSERVED = "opportunity_not_observed"
_SIGNAL_SEMANTIC_FIELDS = (
    "signal_class", "eligibility_rules", "opportunity_contract")


def wilson_confidence_interval(
    successes: int, trials: int, *, z: float = _SIGNAL_CONFIDENCE_Z,
) -> dict | None:
    """Wilson score interval for a proportion, or None without trials."""
    if trials <= 0 or successes < 0 or successes > trials:
        return None
    proportion = successes / trials
    denominator = 1 + z * z / trials
    centre = (proportion + z * z / (2 * trials)) / denominator
    spread = z * math.sqrt(
        proportion * (1 - proportion) / trials
        + z * z / (4 * trials * trials)) / denominator
    return {
        "level": SIGNAL_CONFIDENCE_LEVEL,
        "method": "wilson_score",
        "low": round(max(0.0, centre - spread), 6),
        "high": round(min(1.0, centre + spread), 6),
    }


def _signal_source_payload(row: Mapping) -> Mapping:
    """The mapping that may carry an envelope: the row or its payload."""
    if row.get("schema_version") == ENGINE_SIGNAL_SCHEMA_VERSION:
        return {"signal": row}
    if isinstance(row.get("signal"), Mapping):
        return row
    payload = row.get("payload")
    if isinstance(payload, Mapping):
        return payload
    raw = row.get("payload_json")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _signal_envelope(row: Mapping) -> dict | None:
    return _carried_signal(_signal_source_payload(row))


def _signal_row_facts(row: Mapping) -> tuple[str, str, str]:
    """(engine, signal class, placement) for grouping, envelope or legacy."""
    envelope = _signal_envelope(row)
    if envelope is not None:
        return (envelope["engine"], envelope["signal_class"],
                envelope["placement"])
    payload = _signal_source_payload(row)
    engine = str(row.get("engine") or payload.get("engine") or "unknown")
    kind = str(row.get("event_kind") or row.get("signal_class")
               or payload.get("kind") or "")
    signal_class = {
        CANARY_EVENT_KIND: SIGNAL_CLASS_CANARY,
        QUOTA_EVENT_KIND: SIGNAL_CLASS_QUOTA,
    }.get(kind, kind if kind in SIGNAL_CLASSES else "unknown")
    return engine.strip().lower(), signal_class, SIGNAL_PLACEMENT_UNATTRIBUTED


def _row_window_seconds(row: Mapping) -> float | None:
    value = row.get("window_seconds")
    if value is None:
        value = _signal_source_payload(row).get("window_seconds")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _single_signal_value(values: set) -> tuple[object, bool]:
    """One agreed value, plus whether the rows conflicted."""
    if len(values) == 1:
        return next(iter(values)), False
    return None, len(values) > 1


def summarize_engine_signal_window(
    rows, *, window_seconds: float | None = None,
) -> dict:
    """Auditable counts for one window of recorded engine-signal rows.

    Adverse totals are the sum of their taxonomy counts by construction, and
    every row kept out of the rate stays visible with its reason. A window
    whose rows disagree about placement, probe version, or semantics reports
    no rate at all rather than averaging incompatible observations.
    """
    taxonomy = {category: 0 for category in SIGNAL_FAILURE_TAXONOMY}
    fields: dict[str, set] = {
        name: set() for name in
        ("signal_class", "probe_version", "placement", "eligibility_rules",
         "opportunity_contract")
    }
    durations: set[float] = set()
    excluded: dict[tuple[str, str], int] = {}
    expected = eligible = observed = metadata_missing = adverse_outcomes = 0
    complete = True
    row_count = 0

    def exclude(reason: str, detail: str) -> None:
        key = (reason, detail)
        excluded[key] = excluded.get(key, 0) + 1

    for row in rows:
        row_count += 1
        seconds = _row_window_seconds(row)
        if seconds is not None:
            durations.add(seconds)
        envelope = _signal_envelope(row)
        if envelope is None:
            metadata_missing += 1
            exclude(EXCLUDED_METADATA_MISSING,
                    "no versioned signal envelope recorded")
            continue
        eligibility = envelope["eligibility"]
        opportunity = envelope["opportunity"]
        fields["signal_class"].add(envelope["signal_class"])
        fields["probe_version"].add(envelope["probe_version"])
        fields["placement"].add(envelope["placement"])
        fields["eligibility_rules"].add(eligibility["rules"])
        fields["opportunity_contract"].add(opportunity["contract"])
        if not eligibility["eligible"]:
            exclude(EXCLUDED_INELIGIBLE, eligibility["reason"])
            continue
        eligible += 1
        expected += int(opportunity["expected_observations"])
        complete = complete and bool(opportunity["complete"])
        if envelope["outcome"] == SIGNAL_OUTCOME_NOT_OBSERVED:
            exclude(EXCLUDED_NOT_OBSERVED, eligibility["reason"])
            continue
        observed += 1
        if envelope["outcome"] == SIGNAL_OUTCOME_ADVERSE:
            adverse_outcomes += 1
            taxonomy[envelope["failure_category"]] += 1

    resolved: dict[str, object] = {}
    conflicts: list[str] = []
    for name, values in fields.items():
        value, conflicted = _single_signal_value(values)
        resolved[name] = value
        if conflicted:
            conflicts.append(name)
    duration, duration_conflict = _single_signal_value(durations)
    if window_seconds is not None:
        duration = float(window_seconds)
        duration_conflict = False
    elif duration_conflict:
        conflicts.append("window_seconds")
    # The reported total IS the taxonomy sum, reconciled against the
    # independently counted adverse outcomes so a report can prove it.
    adverse = sum(taxonomy.values())
    rate_defined = observed > 0 and not conflicts
    return {
        "schema_version": ENGINE_SIGNAL_WINDOW_SCHEMA_VERSION,
        "window_seconds": duration,
        "signal_class": resolved["signal_class"],
        "probe_version": resolved["probe_version"],
        "placement": resolved["placement"],
        "eligibility_rules": resolved["eligibility_rules"],
        "opportunity_contract": resolved["opportunity_contract"],
        "observation_count": row_count,
        "expected": expected,
        "eligible": eligible,
        "observed": observed,
        "adverse": adverse,
        "failures": taxonomy,
        "adverse_outcomes": adverse_outcomes,
        "adverse_total_matches_taxonomy": adverse == adverse_outcomes,
        "coverage": (
            round(observed / expected, 6) if expected > 0 else None),
        "opportunity_complete": bool(expected > 0 and complete
                                     and observed == expected),
        "adverse_rate": round(adverse / observed, 6) if rate_defined else None,
        "adverse_rate_confidence_interval": (
            wilson_confidence_interval(adverse, observed)
            if rate_defined else None),
        "confidence_level": SIGNAL_CONFIDENCE_LEVEL,
        "metadata_missing_count": metadata_missing,
        "metadata_conflicts": sorted(conflicts),
        "excluded_count": sum(excluded.values()),
        "excluded": [
            {"reason": reason, "detail": detail, "count": count}
            for (reason, detail), count in sorted(excluded.items())
        ],
    }


def _window_incomparable_reasons(current: Mapping, previous: Mapping) -> list[str]:
    windows = (current, previous)
    conflicts = {
        name for window in windows
        for name in (window.get("metadata_conflicts") or ())
    }
    found = set()
    if any(int(window.get("metadata_missing_count") or 0) for window in windows):
        found.add(INCOMPARABLE_METADATA_MISSING)
    if any(int(window.get("eligible") or 0) <= 0
           or int(window.get("expected") or 0) <= 0 for window in windows):
        found.add(INCOMPARABLE_ZERO_OPPORTUNITY)
    if INCOMPARABLE_ZERO_OPPORTUNITY not in found:
        if "placement" in conflicts or (
                current.get("placement") != previous.get("placement")):
            found.add(INCOMPARABLE_PLACEMENT)
        if conflicts & set(_SIGNAL_SEMANTIC_FIELDS) or any(
                current.get(name) != previous.get(name)
                for name in _SIGNAL_SEMANTIC_FIELDS):
            found.add(INCOMPARABLE_SEMANTICS)
        if "probe_version" in conflicts or (
                current.get("probe_version") != previous.get("probe_version")):
            found.add(INCOMPARABLE_PROBE_VERSION)
        if not all(window.get("opportunity_complete") for window in windows):
            found.add(INCOMPARABLE_OPPORTUNITY_INCOMPLETE)
        if any(window.get("adverse_rate") is None for window in windows):
            found.add(INCOMPARABLE_RATE_UNDEFINED)
    duration = current.get("window_seconds")
    if duration is None or duration != previous.get("window_seconds"):
        found.add(INCOMPARABLE_WINDOW_DURATION)
    return [reason for reason in SIGNAL_INCOMPARABLE_REASONS if reason in found]


def compare_engine_signal_windows(current: Mapping, previous: Mapping) -> dict:
    """Compare two equal-duration windows, or say exactly why we cannot."""
    reasons = _window_incomparable_reasons(current, previous)
    comparable = not reasons
    return {
        "schema_version": ENGINE_SIGNAL_COMPARISON_SCHEMA_VERSION,
        "comparable": comparable,
        "reason": None if comparable else reasons[0],
        "reasons": reasons,
        "adverse_rate_delta": (
            round(float(current["adverse_rate"])
                  - float(previous["adverse_rate"]), 6)
            if comparable else None),
        "current": dict(current),
        "previous": dict(previous),
        "routing_effect": "none",
        "interpretation": (
            "descriptive engine-signal change only; never a routing, "
            "admission, or quarantine verdict"),
    }


def engine_signal_window_report(
    rows, *, window_seconds: float | None = None,
) -> dict:
    """Group recorded rows by engine, signal class, and placement, then
    compare each group's current and previous window.

    Placement is part of the grouping key, so a local observation and a
    remote one can never land in the same rate or confidence interval.
    """
    grouped: dict[tuple[str, str, str], dict[str, list]] = {}
    ignored = 0
    for row in rows:
        window = str(row.get("window") or "").strip().lower()
        if window not in SIGNAL_WINDOW_NAMES:
            ignored += 1
            continue
        key = _signal_row_facts(row)
        grouped.setdefault(
            key, {name: [] for name in SIGNAL_WINDOW_NAMES},
        )[window].append(row)
    groups = []
    for (engine, signal_class, placement), windows in sorted(grouped.items()):
        summaries = {
            name: summarize_engine_signal_window(
                windows[name], window_seconds=window_seconds)
            for name in SIGNAL_WINDOW_NAMES
        }
        groups.append({
            "engine": engine,
            "signal_class": signal_class,
            "placement": placement,
            "current": summaries["current"],
            "previous": summaries["previous"],
            "comparison": compare_engine_signal_windows(
                summaries["current"], summaries["previous"]),
        })
    return {
        "schema_version": ENGINE_SIGNAL_REPORT_SCHEMA_VERSION,
        "signal_schema_version": ENGINE_SIGNAL_SCHEMA_VERSION,
        "advisory_only": True,
        "routing_effect": "none",
        "window_seconds": window_seconds,
        "failure_taxonomy": list(SIGNAL_FAILURE_TAXONOMY),
        "confidence_level": SIGNAL_CONFIDENCE_LEVEL,
        "groups": groups,
        "ignored_row_count": ignored,
        "interpretation": (
            "equal-window engine-signal comparison; incomparable windows "
            "report a reason instead of a rate"),
    }


def engine_signal_rows_from_events(
    events, *, now: float | None = None,
    window_seconds: float = SIGNAL_WINDOW_SECONDS,
) -> list[dict]:
    """Tag canary/quota Events into the current and preceding equal window."""
    clock = time.time() if now is None else float(now)
    duration = float(window_seconds)
    if not math.isfinite(duration) or duration <= 0:
        raise EngineCapabilityError("engine.signal.invalid_window")
    rows: list[dict] = []
    for event in events:
        payload = dict(getattr(event, "payload", None) or {})
        kind = payload.get("kind")
        if kind not in (CANARY_EVENT_KIND, QUOTA_EVENT_KIND):
            continue
        try:
            observed = float(payload.get("observed_at"))
        except (TypeError, ValueError):
            continue
        age = clock - observed
        if not math.isfinite(age) or age < 0 or age >= 2 * duration:
            continue
        rows.append({
            "window": "current" if age < duration else "previous",
            "window_seconds": duration,
            "event_kind": kind,
            "engine": payload.get("engine"),
            "event_id": getattr(event, "id", None),
            "payload": payload,
        })
    return rows


def fleet_health_for_engine(
    engine_id: str, *, engines: dict | None, canary: dict | None,
) -> str:
    """Truthful health label for the cockpit fleet projection."""
    if engine_id == "unknown":
        return "unknown"
    if engine_id not in CANARY_ENGINE_IDS or engine_id not in set(engines or {}):
        # Hermes and other non-canary engines keep the prior availability label.
        return "available"
    if canary is None:
        return "unobserved"
    return "available" if canary.get("passed") else "unhealthy"
