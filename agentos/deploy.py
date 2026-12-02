"""Fail-closed continuous deployment for the canonical Agent OS checkout."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import shutil
import traceback
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Callable
from urllib.request import urlopen

from . import assurance_suite
from . import policy as policy_mod
from . import worker as worker_mod
from .runner.adapter import AdapterError
from .runner.grok import GrokAdapter
from .workflow_profiles import guarded as guarded_mode, selected_mode
from .brain_gate import receipt_diagnostics_binding
from .repo_identity import resolve_repository_identity

GATE = ("tools/release_gate.py",)
#: Where full-suite diagnostics gates stage their candidate worktree.
DIAGNOSTICS_STAGES = "diagnostics-candidates"
RELEASE_PLAN_SCHEMA = "agentos.release-plan.v1"
# Computing a candidate's release plan is a git diff plus a parse of its
# tests; the bound is a wedge detector for the candidate's own entry point.
RELEASE_PLAN_SECONDS = 300
# Below this much free space on the state root filesystem the driver
# defers instead of gating: on 2026-09-12 a full disk crash-looped the live
# PostgreSQL while the gate kept spawning shards that could not write.
DISK_FLOOR_BYTES = 10 * 1024 ** 3
#: Host-load deferral (Idea 01M2K2GQRM). A local gate started on a host that
#: is already saturated wedges its shards and spends the candidate's once-ever
#: flake re-gate on a run that never had a chance. When the 1-minute load
#: average exceeds HOST_LOAD_PER_CPU x cpu_count the driver defers the gate
#: and the re-gate, records the sampled load in the attestation, and
#: re-observes every cycle. After HOST_LOAD_DEFER_MAX_SECONDS of deferral
#: for the same candidate it gates anyway, so an overloaded host can delay
#: but never park a candidate; the gate verdict itself is never affected.
HOST_LOAD_PER_CPU = 1.5
HOST_LOAD_DEFER_MAX_SECONDS = 15 * 60
# A focused selection with at least this many whole test modules is a wide
# change (a docs move, a shared-helper edit). Its module part runs through
# the sharded gate, and locally that is 20 to 30 minutes with wedge kills
# under load (96 modules: 1499 s on 2026-09-12); with Fly offload the full
# 266-module gate ran in about seven minutes. Below this count the image
# build costs more than it saves and the shards stay local.
FLY_OFFLOAD_MODULES = 16
TS_IDENTITY = "owner@example.com"
GROK_BIN = Path.home() / ".grok" / "bin" / "grok"
DEPLOY_CHECKOUT_NAME = "deploy-checkout"
ATTESTATION_SCHEMA = 1
# Driver-owned contract for the candidate-side expectations entrypoint
# (agentos/deploy_expectations.py). The payload schema identifier is part of
# the invocation contract and stays driver-owned; the VALUES always come from
# the candidate subprocess, never from this process's imported modules.
EXPECTATIONS_SCHEMA = "agentos.deploy-expectations.v1"
HEALTH_WATCHDOG_REPORT_SECONDS = 60.0
# A serve mid-startup may legitimately be alive without a listener yet, so
# a portless observation opens a bounded settling window instead of acting
# immediately. A serve pid still portless past this window will never bind
# (2026-08-20 outage: an alive serve that never bound port 4747 kept the
# health check reporting "port owner None is not fresh process" for hours
# while nothing self-healed). Binding is early startup work; readiness
# after binding remains unbounded, and candidate GATE verdicts never
# depend on elapsed time.
PORTLESS_SETTLING_SECONDS = 180.0
# Comfortably above the gate's own ~60s watchdog report cadence plus a
# review-turn margin, and far below the retired 1800s missions-executing
# ceiling: a genuinely wedged VERIFYING/REVIEWING mission defers this one
# cycle rather than holding the deploy hostage indefinitely.
VERIFYING_REVIEWING_DRAIN_TIMEOUT_SECONDS = 300.0
VERIFYING_REVIEWING_DRAIN_POLL_SECONDS = 2.0
# Bounds the candidate's schema migration; install() holds one transaction,
# so a killed migration rolls back and the old serve keeps running.
SCHEMA_MIGRATION_TIMEOUT_SECONDS = 600.0
# Not a mission: the drain could not read durable mission or recovery state.
DRAIN_UNREADABLE = "mission-state-unreadable"

# service_environment() forwards this driver's own os.environ to the spawned
# serve unchanged except for these two named exceptions. Both sets name
# AGENTOS_* keys only; PYTHONDONTWRITEBYTECODE stays force-set outside this
# contract because it is not an AGENTOS_* key.
RECOMPUTED_SERVICE_ENV = frozenset({
    # This driver's config.state_root, never whatever root started `deploy`.
    "AGENTOS_STATE_ROOT",
    # The commit under proof in config.repo right now, not a stale value
    # carried over from the environment that launched this driver.
    "AGENTOS_BUILD_COMMIT",
    # Read fresh from token_file on every spawn so a rotated token takes
    # effect immediately instead of reusing whatever token started `deploy`.
    "AGENTOS_AGENT_TOKEN",
})
STRIPPED_SERVICE_ENV = frozenset({
    # Describes the policy this driver process loaded, not something the
    # spawned serve should inherit as if it verified that digest itself.
    "AGENTOS_POLICY_DIGEST",
})

# gate_environment() strips every ambient AGENTOS_* variable from the
# candidate-gate child unconditionally, except the names listed here. This is
# what makes the deploy gate and a clean-shell gate render identical
# verdicts regardless of what posture the launching shell happens to export.
# Empty: no AGENTOS_* ambient variable is currently required by the gate
# itself. PYTHONDONTWRITEBYTECODE is force-set below (not AGENTOS_*-named)
# and AGENTOS_STATE_ROOT is set per shard by tools/test_gate.py instead of
# being read from ambient, so neither needs a pin entry.
GATE_ENV_PIN = frozenset({
})

# Signals tools/test_gate.py's shard runner to apply its own defense-in-depth
# AGENTOS_* strip (--scrubbed-env's env-var default) rather than relying
# solely on this driver already having scrubbed its own subprocess env.
GATE_SCRUBBED_ENV_VAR = "AGENTOS_GATE_SCRUBBED_ENV"
FLY_GATE_IMAGE_VAR = "AGENTOS_FLY_GATE_IMAGE"
FLY_GATE_APP_VAR = "AGENTOS_FLY_GATE_APP"
FLY_GATE_REGION_VAR = "AGENTOS_FLY_GATE_REGION"
FLY_GATE_FALLBACK_VAR = "AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK"

# First matching class wins. Only these fixed labels may leave the classifier;
# build output can contain credentials and must never become diagnostic detail.
FLY_GATE_BUILD_FAILURE_PATTERNS = (
    ("builder_unavailable", ("builder unavailable", "builder is unavailable",
                             "remote builder unavailable", "failed to connect to builder",
                             "failed to get remote builder", "no builder available")),
    ("build_timeout", ("build timed out", "build timeout", "deadline exceeded")),
    ("push_rejected", ("push rejected", "push access denied", "denied: requested access",
                       "insufficient_scope")),
    ("registry_unavailable", ("registry unavailable", "registry is unavailable",
                              "service unavailable", "502 bad gateway", "503 service",
                              "504 gateway")),
    ("rate_limited", ("rate limit", "too many requests", "toomanyrequests", "429")),
    ("authentication_failed", ("authentication failed", "unauthorized",
                               "authentication required", "invalid token", "invalid credentials")),
    ("disk_full", ("no space left on device", "disk quota exceeded")),
    ("network_error", ("connection refused", "connection reset", "network is unreachable",
                        "no such host", "temporary failure in name resolution",
                        "i/o timeout", "tls handshake timeout")),
    ("dockerfile_error", ("dockerfile parse error", "dockerfile syntax error",
                           "unknown instruction", "failed to read dockerfile",
                           "failed to solve", "failed to compute cache key")),
)
#: "1" on a host that must never run gate shards itself (the hosted core,
#: beside the database and credentials): every focused gate offloads to
#: Fly, whatever its size, instead of the local shortcut below the threshold.
FLY_GATE_REQUIRED_VAR = "AGENTOS_FLY_GATE_REQUIRED"
#: A push can report success before registry.fly.io serves the manifest, and
#: a Machine created from it then fails 400 MANIFEST_UNKNOWN. The driver
#: polls for the exact pushed digest before any Machine is created.
FLY_REGISTRY = "https://registry.fly.io"
FLY_GATE_REGISTRY_WAIT_SECONDS = 120
FLY_GATE_REGISTRY_POLL_SECONDS = 2
FLY_REGISTRY_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)

# deploy.target=fly-core: the gate host releases the gated candidate to the
# one existing Machine of this app instead of its own deployment checkout.
FLY_CORE_TARGET = "fly-core"
FLY_CORE_APP = "agentos-core"
FLY_CORE_CONFIG = "fly.core.toml"
FLY_CORE_REVISION_LABEL = "org.opencontainers.image.revision"
# A restart brings PostgreSQL, serve and the tailnet back; fly.core.toml
# gives its own health check a 300s grace period.
FLY_CORE_READINESS_TIMEOUT_SECONDS = 600.0
FLY_CORE_READINESS_POLL_SECONDS = 5.0
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def fly_registry_status(url: str, headers: dict[str, str]) -> int:
    """Default registry seam: the HTTP status of one manifest GET, 0 if none."""
    import http.client
    from urllib.error import HTTPError
    from urllib.request import Request

    try:
        with urlopen(Request(url, headers=headers, method="GET"), timeout=10) as response:
            return response.status
    except HTTPError as exc:
        return exc.code
    except (OSError, ValueError, http.client.HTTPException):
        return 0


def fly_registry_serves(
    app: str, digest: str, token: str, *,
    http: Callable[[str, dict[str, str]], int] = fly_registry_status,
    sleep: Callable[[float], object] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[bool, dict]:
    """Poll until registry.fly.io serves ``digest``: (True, observation) on the first 200.

    (False, observation) once FLY_GATE_REGISTRY_WAIT_SECONDS pass without
    one; the poll count is bounded too, so a clock that never advances cannot
    spin. The token is only the basic-auth password header and never enters
    the observation, which records only what the wait saw: polls, elapsed
    seconds, and the last status or raised exception class.
    """
    import base64

    url = f"{FLY_REGISTRY}/v2/{app}/manifests/{digest}"
    credential = base64.b64encode(f"x:{token}".encode()).decode("ascii")
    headers = {"Authorization": "Basic " + credential,
               "Accept": ", ".join(FLY_REGISTRY_MANIFEST_TYPES)}
    started = monotonic()
    deadline = started + FLY_GATE_REGISTRY_WAIT_SECONDS
    observation = {"repository": f"registry.fly.io/{app}", "digest": digest, "polls": 0,
                   "elapsed_seconds": 0.0, "last_status": None, "last_error": None}
    for _ in range(FLY_GATE_REGISTRY_WAIT_SECONDS // FLY_GATE_REGISTRY_POLL_SECONDS + 1):
        observation["polls"] += 1
        try:
            status = http(url, headers)
        except Exception as exc:  # the seam's failure is an observation, not a crash
            observation["last_status"], observation["last_error"] = None, type(exc).__name__
        else:
            observation["last_status"], observation["last_error"] = status, None
            if status == 200:
                observation["elapsed_seconds"] = round(monotonic() - started, 3)
                return True, observation
        if monotonic() >= deadline:
            break
        sleep(FLY_GATE_REGISTRY_POLL_SECONDS)
    observation["elapsed_seconds"] = round(monotonic() - started, 3)
    return False, observation


class DeployError(RuntimeError):
    """An observation refused or failed deployment without accepting it."""

    def __init__(self, *args, deployment_timing=None):
        super().__init__(*args)
        self.deployment_timing = deployment_timing


class FlyGateUnavailable(DeployError):
    """Retryable infrastructure failure; the candidate has no test verdict."""


class FlyGateReconciliationRequired(DeployError):
    """A prior remote gate has not established terminal cleanup."""


class PortlessServeError(DeployError):
    """An alive serve held no listener on the service port past the settling
    window and its process group was terminated so a respawn can replace it."""

    def __init__(self, pid: int, portless_seconds: float) -> None:
        self.pid = pid
        self.portless_seconds = portless_seconds
        super().__init__(
            f"serve pid {pid} stayed portless for {portless_seconds:.0f}s "
            "and was killed for failing to bind the service port")


def await_verifying_reviewing_drain(
    state_root: Path, *, timeout_seconds: float,
    poll_interval_seconds: float = VERIFYING_REVIEWING_DRAIN_POLL_SECONDS,
) -> dict:
    """Wait for the worker's live VERIFYING/REVIEWING missions to clear.

    A free function — not a Deployer method — so it is constructible and
    testable without a full DeployConfig. The heartbeat supplies the worker's
    live observation and the operational mission projection closes its update
    cadence race; either source reporting work keeps activation out.
    An absent or stale heartbeat reads as nothing live to drain, matching
    read_heartbeat's own fail-closed-on-admission, fail-open-on-drain
    posture: there is no in-flight work to kill either way. Never kills
    in-flight work itself — it only observes and reports; the caller must
    defer the deploy cycle when this returns drained=False rather than
    force through a restart. A pipeline restart parked for its owner's
    recovery choice runs nothing, so it never holds activation, even while
    an older heartbeat still lists it; resuming it makes it live again.
    A pipeline whose current verification has run past its mission's
    limits.timeout_seconds is reported as "overrun" and no longer holds
    activation either. Nothing here kills it; the activation restart that
    may follow interrupts it the way any service restart does.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        heartbeat = worker_mod.read_heartbeat(state_root)
        mission_ids = set(
            list(heartbeat.get("verifying_reviewing") or [])
            if heartbeat else [])
        overrun: set[str] = set()
        from .storage.deploy_state import selected, draining
        if selected():
            # Only current evidence that positively parks a mission removes a
            # heartbeat ID; unreadable state parks nothing.
            observed = draining(state_root, now=time.time())
            mission_ids.difference_update(observed["parked"])
            overrun.update(observed["overrun"])
            mission_ids.update(observed["live"])
        # The heartbeat lists an overrun pipeline too; it stops holding here.
        mission_ids.difference_update(overrun)
        reported = {"overrun": sorted(overrun)} if overrun else {}
        if not mission_ids:
            return {"drained": True, "mission_ids": [], **reported}
        if time.monotonic() >= deadline:
            return {"drained": False, "mission_ids": sorted(mission_ids),
                    **reported}
        time.sleep(poll_interval_seconds)


def drain_deferral(drain: dict, candidate: str) -> dict:
    """Defer activation, naming how each awaited blocker was classified."""
    return {"status": "deferred", "reason": "verifying_reviewing_active",
            "mission_ids": drain["mission_ids"], "commit": candidate,
            "awaited": [{"mission_id": identity,
                         "classification": "unreadable"
                         if identity == DRAIN_UNREADABLE else "live"}
                        for identity in drain["mission_ids"]]
            + [{"mission_id": identity, "classification": "overrun"}
               for identity in drain.get("overrun", ())]}


#: How long a recorded GitHub delivery intent counts as in flight. The access
#: broker records its result seconds later (8 to 10 s on 2026-10-14).
DELIVERY_INTENT_WINDOW_SECONDS = 600.0
#: Written by the Fly core release before its last delivery check and removed
#: once the restarted core records the outcome (agentos/core_release.py).
CORE_RELEASE_PENDING_NAME = "fly-core-pending-release.json"
#: A delivery waits at most this long for a pending release; a stale marker
#: never stalls delivery, and the broker settles a call a restart cut off.
CORE_RELEASE_WAIT_SECONDS = 1200.0
#: A release waits this long, right before it changes the running core, for
#: retries that share the deploy lock to commit; then it defers, never swaps.
ACTIVATION_LOCK_WAIT_SECONDS = 900.0
#: deploy lock path -> its release driver's descriptor (deployment_transaction).
_driver_holds: dict[str, int] = {}


def await_core_release(state_root: Path, *, timeout_seconds: float = CORE_RELEASE_WAIT_SECONDS,
                       poll_seconds: float = 5.0, sleep=time.sleep, monotonic=time.monotonic) -> bool:
    """Hold a GitHub delivery while a core release is pending; True once clear.

    On 2026-10-15 a release restarted the core one minute after its delivery
    check passed, cutting off FW8Y2H's delivery that started in between.
    """
    marker = Path(state_root) / CORE_RELEASE_PENDING_NAME
    deadline = monotonic() + timeout_seconds
    while marker.exists():
        if monotonic() >= deadline:
            return False
        sleep(poll_seconds)
    return True


def delivery_deferral(state_root: Path, candidate: str) -> dict | None:
    """Hold a Fly core release only while a GitHub delivery is mid-call.

    Planning turns, executor runs and check cells run on Fly workers, and
    the restarted core re-attaches to them. An interrupted verification or
    review resumes once by itself when the restart correlates with it
    (storage.pipeline_restart); a second interruption, or one it cannot
    correlate, parks on a pipeline_recovery owner card. A delivery cannot wait either: its
    access grant expires five minutes after issue, sooner than the core
    comes back.
    """
    from .storage.deploy_state import delivering, selected
    if not selected():
        return None
    grants = delivering(state_root, time.time(), DELIVERY_INTENT_WINDOW_SECONDS)
    if not grants:
        return None
    return {"status": "deferred", "reason": "delivery_in_progress",
            "grants": grants, "commit": candidate}


FAILURE_OUTPUT_ROW_LIMIT = 2000
FAILURE_OUTPUT_LIMIT = 8000


def failure_output(verdict) -> list[dict[str, str]]:
    """Each failing test's newest evidence characters, bounded in total.

    Gate re-arm and correction read these rows to see whether a red names
    the Build's own files; a row whose evidence moved to the diagnostics
    artifact has nothing to show here.
    """
    rows, remaining = [], FAILURE_OUTPUT_LIMIT
    for failure in (verdict or {}).get("failures") or []:
        if remaining <= 0:
            break
        evidence = failure.get("evidence") if isinstance(failure, dict) else None
        if (not isinstance(evidence, str) or not evidence.strip()
                or evidence.strip() == "See diagnostics_artifact"):
            continue
        tail = evidence[-min(FAILURE_OUTPUT_ROW_LIMIT, remaining):]
        remaining -= len(tail)
        rows.append({"test": str(failure.get("test") or ""),
                     "module": str(failure.get("module") or ""), "output_tail": tail})
    return rows


def _remove_python_cache_artifacts(repo: Path) -> None:
    """Remove only regenerable Python cache artifacts below *repo*."""
    try:
        for root, directories, files in os.walk(repo, topdown=True,
                                                followlinks=False):
            root_path = Path(root)
            for name in tuple(directories):
                if name != "__pycache__":
                    continue
                directories.remove(name)
                cache = root_path / name
                if cache.is_symlink():
                    cache.unlink()
                else:
                    shutil.rmtree(cache)
            for name in files:
                if name.endswith(".pyc"):
                    (root_path / name).unlink()
    except OSError as exc:
        raise DeployError(
            f"could not remove Python cache from deployment checkout: {exc}"
        ) from exc


@dataclass(frozen=True)
class DeployConfig:
    repo: Path
    python: Path
    state_root: Path
    remote: str = "origin"
    branch: str = "main"
    port: int = 4747

    @property
    def token_file(self) -> Path:
        return self.state_root / "agent-token"

    @property
    def deployment_file(self) -> Path:
        return self.state_root / "continuous-deploy.json"

    @property
    def service_log(self) -> Path:
        return self.state_root / "logs" / "agentos-serve.log"

    @property
    def fly_api_token_file(self) -> Path:
        return self.state_root / "fly-api-token"

    @property
    def transaction_lock(self) -> Path:
        return self.state_root / "continuous-deploy.lock"

    @property
    def expected_repo(self) -> Path:
        return self.state_root / DEPLOY_CHECKOUT_NAME


class DeploymentTiming:
    """One process, exclusive driver phases; workers are nested evidence only.

    Admission starts after the current cycle's planning-job check. The earlier
    queue boundary is unavailable, so pre-admission wait is explicitly unknown.
    Healthy activation is finalized only after all rollback-capable work. No worker
    timestamps or sums of concurrent shard durations enter this clock.
    """

    def __init__(self, candidate, clock, *, admitted=True):
        self.candidate, self.clock, self.admitted = candidate, clock, admitted
        self.started = self.last = clock()
        self.phase = "unattributed_driver_overhead"
        self.phases = {}
        self.ended = None
        self.healthy = False
        self.reused = False
        self.preparation_outcome = None
        self.preparation_detail = None
        self.failed_phase = None

    def charge(self):
        if self.ended is None:
            now = self.clock()
            self.phases[self.phase] = self.phases.get(self.phase, 0.0) + now - self.last
            self.last = now

    @contextmanager
    def interval(self, phase):
        self.charge()
        previous, self.phase = self.phase, phase
        try:
            yield
        except BaseException:
            self.failed_phase = phase
            raise
        finally:
            self.charge()
            self.phase = previous

    def finish(self, *, healthy=False):
        self.charge()
        self.ended = self.last
        self.healthy = healthy

    def snapshot(self, outcome):
        self.charge()
        elapsed = self.last - self.started
        return {"schema": "agentos.deploy-timing.v1", "candidate": self.candidate,
            "complete": self.healthy, "outcome": outcome,
            "boundary": "admission" if self.admitted else "gate_evaluation",
            "observed_elapsed_seconds": elapsed,
            "admission_to_healthy_activation_seconds": (
                elapsed if self.healthy and self.admitted else None),
            "pre_admission_queue_wait_seconds": None,
            "phases_seconds": dict(self.phases),
            "preparation_outcome": self.preparation_outcome,
            **({"preparation_detail": self.preparation_detail}
               if self.preparation_detail is not None else {}),
            "failed_phase": self.failed_phase,
            "gate_execution": ("historical_receipt" if self.reused else
                "fresh" if "gate_execution" in self.phases else "not_observed"),
            "worker_relationship": ("historical_execution_outside_current_elapsed"
                if self.reused else "nested_in_gate_execution_do_not_sum")}



def _retryable_outage(failure: dict) -> bool:
    """A red with only wedged modules, each blocker a retryable outage."""
    blockers = failure.get("infrastructure_blockers")
    return (bool(failure.get("wedged_modules")) and isinstance(blockers, list) and bool(blockers)
            and all(isinstance(item, dict) and item.get("retryable") is True for item in blockers))

class Deployer:
    """Perform one idempotent observation of origin/main."""

    #: How long a release waits for the gate lock. A merge gate waits up to
    #: MERGE_GATE_LOCK_WAIT_SECONDS for it; a release that refuses at once
    #: loses every race against a steady run of merges.
    gate_lock_wait_seconds = 0.0

    def __init__(self, config: DeployConfig, *, run=subprocess.run,
                 popen=subprocess.Popen, opener=urlopen,
                 sleep=time.sleep, monotonic=time.monotonic,
                 registry_http=fly_registry_status) -> None:
        self.config = config
        self._run = run
        self._popen = popen
        self._opener = opener
        self._registry_http = registry_http
        self._sleep = sleep
        self._monotonic = monotonic
        self._deployment_timing = None
        self._migrated_schema_versions: list[int] = []
        self._fly_gate_digest_lines = []
        self._pending_flake_rerun = None
        self._ssh_transport = None

    @contextmanager
    def _timed_phase(self, name):
        if self._deployment_timing is None:
            yield
        else:
            with self._deployment_timing.interval(name):
                yield

    def _retain_timing(self, timing, *, full_suite=False):
        """Retain partial evidence without changing any release decision."""
        root = self.config.state_root / "verification-evidence" / "deploy"
        if full_suite:
            root = root / "diagnostics"
        try:
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"{timing['candidate']}.timing.json"
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(timing, sort_keys=True) + "\n")
            os.replace(temporary, path)
            receipt_path = root / f"{timing['candidate']}.json"
            if receipt_path.exists():
                receipt = json.loads(receipt_path.read_text())
                receipt["deployment_timing"] = timing
                temporary = receipt_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(receipt, sort_keys=True) + "\n")
                os.replace(temporary, receipt_path)
        except (OSError, ValueError, TypeError):
            pass

    def evaluate_candidate_gate(self, candidate, *, full_suite=False, lock_wait_seconds=0.0,
                                extra_modules=(), scope_base=None, verified=None):
        """``scope_base``: a merge gate passes the main it composes onto, so its
        focused scope is the change against main rather than everything since
        the deployed checkout. A release passes none and keeps that base.
        ``verified``: a merge gate passes ``{"candidate", "facts"}`` and then runs
        only what the passed verification did not prove (agentos.verdict_reuse)."""
        with deployment_transaction(self.config, gate=True, wait_seconds=lock_wait_seconds):
            return self._evaluate_candidate_gate_locked(
                candidate, full_suite=full_suite, extra_modules=extra_modules, scope_base=scope_base,
                verified=verified)

    def _evaluate_candidate_gate_locked(self, candidate, *, full_suite=False, extra_modules=(),
                                        scope_base=None, verified=None):
        owned = self._deployment_timing is None
        if owned:
            self._deployment_timing = DeploymentTiming(candidate, self._monotonic, admitted=False)
        outcome = "gate_exception"
        receipt = None
        try:
            _, blockers = self._reconcile_fly_blockers()
            if blockers:
                raise FlyGateReconciliationRequired("fly_reconciliation_required")
            receipt = self._evaluate_candidate_gate(
                candidate, full_suite=full_suite, extra_modules=extra_modules, scope_base=scope_base,
                verified=verified)
            outcome = "gate_passed" if receipt["result"]["passed"] else "gate_failed"
            return receipt
        finally:
            timing = self._deployment_timing.snapshot(outcome)
            if receipt is not None:
                receipt["deployment_timing"] = timing
            self._retain_timing(timing, full_suite=full_suite)
            if owned:
                self._deployment_timing = None

    def git(self, *args: str, cwd: Path | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
        try:
            return self._run(["git", *args], cwd=str(cwd or self.config.repo),
                             text=True, capture_output=True, check=check)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            raise DeployError(f"git {' '.join(args)} failed: {detail}") from exc

    def _output(self, *args: str, cwd: Path | None = None) -> str:
        return self.git(*args, cwd=cwd).stdout.strip()

    def _attestation(self) -> dict[str, object]:
        try:
            data = json.loads(self.config.deployment_file.read_text())
        except (OSError, ValueError) as exc:
            raise DeployError(
                f"deployment attestation is unreadable: {exc}") from exc
        required = {
            "schema", "deployed_commit", "checkout", "source_repository",
            "git_common_dir", "remote",
        }
        if not isinstance(data, dict) or not required.issubset(data):
            raise DeployError("deployment attestation is incomplete; reinstall")
        commit = data["deployed_commit"]
        remote = data["remote"]
        if data["schema"] != ATTESTATION_SCHEMA:
            raise DeployError("deployment attestation schema is unsupported")
        if (not isinstance(commit, str)
                or len(commit) != 40
                or any(character not in "0123456789abcdef" for character in commit)):
            raise DeployError("deployment attestation commit is invalid")
        if not isinstance(remote, dict) or set(remote) != {"name", "url"}:
            raise DeployError("deployment remote attestation is invalid")
        return data

    def validate_checkout(self) -> str:
        repo = self.config.repo
        if not repo.is_absolute() or not self.config.python.is_absolute():
            raise DeployError("repository and Python paths must be absolute")
        if repo != self.config.expected_repo:
            raise DeployError(
                "deployment repository is not the dedicated state-root checkout")
        attestation = self._attestation()
        if attestation["checkout"] != str(repo):
            raise DeployError("deployment checkout path does not match attestation")
        try:
            top = Path(self._output("rev-parse", "--show-toplevel")).resolve()
            common = Path(self._output(
                "rev-parse", "--path-format=absolute",
                "--git-common-dir")).resolve()
        except (OSError, RuntimeError) as exc:
            raise DeployError(f"deployment checkout is unreadable: {exc}") from exc
        if top != repo:
            raise DeployError("deployment checkout has an unexpected Git root")
        if str(common) != attestation["git_common_dir"]:
            raise DeployError("deployment checkout Git identity changed")
        source = Path(str(attestation["source_repository"]))
        if not source.is_absolute():
            raise DeployError("source repository attestation is not absolute")
        if Path(self._output(
                "rev-parse", "--show-toplevel", cwd=source)).resolve() != source:
            raise DeployError("source repository identity changed")
        if Path(self._output(
                "rev-parse", "--path-format=absolute", "--git-common-dir",
                cwd=source)).resolve() != common:
            raise DeployError("source repository Git identity changed")
        remote = attestation["remote"]
        if remote["name"] != self.config.remote:
            raise DeployError("configured remote does not match attestation")
        if (self._output("remote", "get-url", self.config.remote)
                != remote["url"]
                or self._output(
                    "remote", "get-url", self.config.remote, cwd=source)
                != remote["url"]):
            raise DeployError("deployment remote identity changed")
        symbolic = self.git("symbolic-ref", "--quiet", "HEAD", check=False)
        if symbolic.returncode == 0:
            raise DeployError("deployment checkout must remain detached")
        head = self._output("rev-parse", "HEAD")
        if head != attestation["deployed_commit"]:
            raise DeployError(
                f"deployment checkout is {head}, attestation says "
                f"{attestation['deployed_commit']}")
        _remove_python_cache_artifacts(repo)
        if self._output(
                "status", "--porcelain", "--untracked-files=all",
                "--ignored=matching"):
            raise DeployError("dedicated deployment checkout is dirty")
        return head

    def fetch_candidate(self) -> str:
        self.git("fetch", "--quiet", self.config.remote, self.config.branch)
        # Never FETCH_HEAD: it is one shared mutable file in the common git
        # dir, clobbered by ANY concurrent fetch in the parent checkout or a
        # sibling worktree (observed 2026-07-27: the driver reported
        # "unchanged" on a stale commit for hours while origin/main moved).
        # The remote-tracking ref is namespaced and converges instead.
        candidate = self._output(
            "rev-parse",
            f"refs/remotes/{self.config.remote}/{self.config.branch}")
        current = self._output("rev-parse", "HEAD")
        ancestry = self.git("merge-base", "--is-ancestor", current, candidate,
                            check=False)
        if ancestry.returncode != 0:
            raise DeployError("origin/main does not fast-forward canonical main")
        return candidate

    @staticmethod
    def _gate_verdict(path: Path) -> dict[str, object] | None:
        try:
            verdict = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(verdict, dict)
                or verdict.get("schema") != "agentos.gate-verdict.v1"
                or not isinstance(verdict.get("passed"), bool)
                or any(not isinstance(verdict.get(key), list)
                       for key in ("failed_modules", "wedged_modules",
                                   "shard_status"))):
            return None
        return verdict

    @staticmethod
    def _gate_execution_summary(
        verdict: dict[str, object] | None,
    ) -> tuple[list[dict[str, object]], dict[str, int]]:
        statuses = list((verdict or {}).get("shard_status") or [])
        sources: list[dict[str, object]] = []
        counts = {"fly": 0, "mac_local": 0, "fallback": 0}
        for item in statuses:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "")
            if ":fly" in status:
                source = "fly"
            elif ":local_macos" in status:
                source = "mac_local"
            elif ":remote_macos" in status:
                source = "mac_remote"
                counts.setdefault(source, 0)
            elif ":local_fallback" in status or ":fallback=" in status:
                source = "fallback"
            else:
                # With no Fly offload armed, tools/test_gate.py executes all
                # manifest shards locally.  This is the driver's established
                # complete-local fallback, not an unobservable fourth source.
                source = "fallback"
            counts[source] += 1
            sources.append({"shard": item.get("shard"), "source": source})
        return sources, counts

    def _candidate_gate_scope(
        self, worktree: Path, base_commit: str, candidate: str, head: str | None = None,
    ) -> dict[str, object]:
        """The release plan judged by the candidate's own declarations.

        The plan runs as a subprocess inside the prepared candidate worktree
        (its ``tools/release_gate.py --plan``), never as an import of this
        driver's ``agentos.release_checks``: a candidate that declares proof
        for a file it adds is judged by that declaration. Fail closed: a
        missing entry point, a non-zero exit, malformed output or a plan
        bound to another commit blocks with ``candidate_release_plan_unreadable``.
        ``declarations_commit`` names whose declarations judged the candidate;
        the gate receipt records it with the scope. ``head`` plans another
        commit (main's own move) with the same candidate's declarations.
        """
        argv = [str(self.config.python), "-B", *GATE, "--plan", "--base", base_commit,
                *(["--head", head] if head else [])]
        try:
            completed = self._run(argv, cwd=str(worktree), text=True, capture_output=True,
                                  check=False, env=self.gate_environment(),
                                  timeout=RELEASE_PLAN_SECONDS)
            if completed.returncode != 0:
                raise ValueError(f"exit {completed.returncode}: "
                                 f"{(completed.stderr or '').strip()[-500:]}")
            plan = json.loads((completed.stdout or "").strip().splitlines()[-1])
            if not isinstance(plan, dict) or plan.get("schema") != RELEASE_PLAN_SCHEMA:
                raise ValueError("not a release plan")
            if plan.get("commit") != (head or candidate) or plan.get("declarations_commit") != candidate:
                raise ValueError("release plan does not bind the candidate")
            scope = plan.get("scope")
            kind = scope.get("kind") if isinstance(scope, dict) else None
            if kind not in ("focused", "blocked"):
                raise ValueError("release plan scope kind is unknown")
            modules = scope.get("modules")
            if kind == "focused" and (
                    not isinstance(modules, list) or not modules
                    or any(not isinstance(name, str) or not name for name in modules)
                    or len(modules) != len(set(modules))):
                raise ValueError("release plan modules are malformed")
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, AttributeError) as exc:
            return {"kind": "blocked", "reason": "candidate_release_plan_unreadable",
                    "detail": f"{type(exc).__name__}: {exc}"[:800],
                    "declarations_commit": candidate, "base_commit": base_commit,
                    "remedy": "The candidate's tools/release_gate.py --plan must print its "
                              "release plan; there is no driver-side fallback."}
        return {**scope, "declarations_commit": candidate}

    def _verdict_reuse(self, worktree, scope, verified, required):
        """Decide what this merge gate still owes after a passed verification."""
        from .verdict_reuse import decide
        facts = verified.get("facts")
        current = str(scope.get("base_commit") or "")

        def tree(commit):
            try:
                return self._output("rev-parse", f"{commit}^{{tree}}")
            except DeployError:
                return None
        candidate_tree = tree(verified["candidate"])
        verified_tree = tree(facts["head_commit"]) if facts else None
        base_checks = None
        if facts and candidate_tree and candidate_tree == verified_tree:
            base_checks = self._base_move_checks(worktree, str(facts["base_commit"]), current)
        return decide(candidate=verified["candidate"], candidate_tree=candidate_tree, verified=facts,
                      verified_tree=verified_tree, current_base=current,
                      change_checks=scope["modules"], base_checks=base_checks, required=required)

    @staticmethod
    def _merge_mac_gate(scope, extra_modules):
        """Whether this merge gate's Mac groups block: only for Apple-native code.

        A Build whose own host proofs name modules for the gate keeps them
        blocking, so its protected verifier can find them executed.
        """
        from .proof_stages import apple_native
        if extra_modules:
            return {"blocking": True, "reason": "host_proof_modules"}
        if apple_native(scope.get("paths")):
            return {"blocking": True, "reason": "apple_native_change"}
        return {"blocking": False, "reason": "not_apple_native",
                "covered_by": "nightly full gate on main (agentos/nightly_gate.py)"}

    def _base_move_checks(self, worktree, base, current):
        """The checks main's own move from ``base`` to ``current`` selects; None when unknown."""
        if base == current:
            return []
        try:
            self._output("merge-base", "--is-ancestor", base, current)
            candidate = self._output("rev-parse", "HEAD", cwd=worktree)
        except DeployError:
            return None
        plan = self._candidate_gate_scope(worktree, base, candidate, head=current)
        return list(plan["modules"]) if plan.get("kind") == "focused" else None

    def _evaluate_candidate_gate(self, candidate: str, *, full_suite=False,
                                 extra_modules=(), scope_base=None, verified=None) -> dict[str, object]:
        """Run and persist the canonical gate verdict for one exact commit.

        Unlike ``gate_candidate``, this evidence API returns red verdicts to
        merge control so they can be attached to a delivery blockage.  The
        deployment path keeps its historical exception contract through the
        small wrapper below.
        """
        from .release_checks import environment_identity
        environment = environment_identity(self.config.python)
        # A full-suite diagnostics gate holds only the candidate-gate lock, so
        # the release tick runs beside it and discards every deploy-candidates
        # stage of the commit it already serves. Staging diagnostics apart keeps
        # the nightly run's worktree out of that discard and the retention sweep.
        parent = self.config.state_root / (DIAGNOSTICS_STAGES if full_suite else "deploy-candidates")
        parent.mkdir(parents=True, exist_ok=True)
        if full_suite:  # the held candidate-gate lock makes any older stage here a leftover
            for leftover in [entry for entry in parent.iterdir() if entry.is_dir()]:
                self._reclaim_worktree(leftover, added=True)
        worktree = Path(tempfile.mkdtemp(
            prefix=f"{candidate[:12]}-", dir=parent))
        worktree.rmdir()
        evidence_root = (
            self.config.state_root / "verification-evidence" / "deploy")
        if full_suite:
            evidence_root = evidence_root / "diagnostics"
        receipt_path = evidence_root / f"{candidate}.json"
        verdict_path = evidence_root / f"{candidate}.verdict.json"
        added = False
        try:
            command = [str(self.config.python), "-B", *(('tools/test_gate.py',) if full_suite else GATE)]
            self.git(
                "worktree", "add", "--quiet", "--detach", str(worktree),
                candidate)
            added = True
            head_before = self._output("rev-parse", "HEAD", cwd=worktree)
            tree_before = self._output(
                "show", "-s", "--format=%T", "HEAD", cwd=worktree)
            status_before = self._output(
                "status", "--porcelain", "--untracked-files=all",
                cwd=worktree)
            if head_before != candidate:
                raise DeployError(
                    "candidate worktree does not bind requested commit")
            if status_before:
                raise DeployError("candidate worktree is dirty before gate")

            base_commit = self._output("rev-parse", "HEAD")
            if scope_base is not None and not full_suite:
                # Only a base the candidate descends from narrows the scope;
                # anything else keeps the broader deployed-checkout base.
                try:
                    if re.fullmatch(r"[0-9a-f]{40}", str(scope_base)):
                        self._output("merge-base", "--is-ancestor", str(scope_base), candidate)
                        base_commit = str(scope_base)
                except DeployError:
                    pass
            with self._timed_phase("scope_selection"):
                scope = ({"kind": "full", "reason": "explicit_operator_request", "base_commit": base_commit}
                         if full_suite else self._candidate_gate_scope(worktree, base_commit, candidate))
            if scope["kind"] == "blocked":
                raise DeployError("required release proof missing: " + json.dumps(scope, sort_keys=True))
            if scope["kind"] == "focused" and extra_modules:
                # Modules a pre-landing host proof needs the gate to execute
                # (Mac-only checks a Linux host cannot run, 2026-10-30).
                scope = {**scope, "modules": list(dict.fromkeys([*scope["modules"], *extra_modules])),
                         "host_proof_modules": list(extra_modules)}
            scope_options = []
            landing = None
            reuse = mac_gate = None
            if scope["kind"] == "focused":
                if verified is not None:
                    reuse = self._verdict_reuse(worktree, scope, verified, extra_modules)
                    executed = reuse["run"]
                else:
                    landing = self._landing_coverage(candidate, tree_before, receipt_path, scope["modules"], worktree)
                    executed = scope["modules"] if landing is None else landing["executed_checks"]
                for module in executed:
                    scope_options.extend(["--gate-module", str(module)])
                if verified is not None:
                    mac_gate = self._merge_mac_gate(scope, extra_modules)
                    if not mac_gate["blocking"]:
                        scope_options.append("--skip-macos")
                whole_modules = [module for module in executed
                                 if "." not in str(module) and not str(module).startswith("tools/")]
                if (reuse is None or executed) and (len(whole_modules) >= FLY_OFFLOAD_MODULES
                                                    or os.environ.get(FLY_GATE_REQUIRED_VAR) == "1"):
                    fly_options, fly_token = self._prepare_fly_gate(candidate, worktree)
                else:
                    fly_options, fly_token = [], ""
                    self._deployment_timing.preparation_outcome = "not_requested_focused"
            elif full_suite:
                fly_options, fly_token = self._prepare_fly_gate(candidate, worktree)
            else:
                raise DeployError("unsupported release proof scope")
            argv = [
                *command, *scope_options,
                "--verdict-path", str(verdict_path), *fly_options]
            try:
                verdict_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise DeployError(
                    f"prior candidate verdict cannot be cleared: {exc}") from exc
            gate_env = self.gate_environment()
            if fly_token:
                # Environment-only transport credential: never argv, image
                # config, output, verdict, or deploy receipt material.
                gate_env["FLY_API_TOKEN"] = fly_token
            started = self._monotonic()
            if fly_options:
                self._write_fly_gate_hold({"commit": candidate, "infrastructure_blockers": [{
                    "reason": "fly_gate_outcome_unobserved", "retryable": False,
                    "app": fly_options[fly_options.index("--fly-app") + 1]}]})
            if not full_suite:
                self._begin_gate_execution(candidate)
            verdict = None
            if reuse is not None and not executed:
                # Verification already proved every check, and main's move
                # reaches none of them: nothing is left to run here.
                print(f"merge gate: verdict reused ({reuse['reason']}); no checks run", flush=True)
                verdict = {"schema": "agentos.gate-verdict.v1", "passed": True, "complete": True,
                           "failed_modules": [], "wedged_modules": [], "shard_status": [],
                           "executed_checks": [], "deferred_checks": []}
                completed = subprocess.CompletedProcess(argv, 0)
            else:
                with self._timed_phase("gate_execution"):
                    completed = self._run(
                        argv, cwd=str(worktree), text=True,
                        capture_output=False, check=False,
                        env=gate_env,
                    )
            duration = self._monotonic() - started

            head_after = self._output("rev-parse", "HEAD", cwd=worktree)
            tree_after = self._output(
                "show", "-s", "--format=%T", "HEAD", cwd=worktree)
            status_after = self._output(
                "status", "--porcelain", "--untracked-files=all",
                cwd=worktree)
            if head_after != head_before or tree_after != tree_before:
                raise DeployError("candidate changed during gate")
            if status_after:
                raise DeployError("candidate worktree is dirty after gate")
            if verdict is None:
                verdict = self._gate_verdict(verdict_path)
            passed = (
                completed.returncode == 0
                and verdict is not None
                and verdict.get("passed") is True)
            blockers = list((verdict or {}).get("infrastructure_blockers") or [])
            if fly_options:
                terminal = (verdict is not None and verdict.get("complete") is True
                            and verdict["passed"] == (completed.returncode == 0))
                settled = terminal and verdict.get("fly_reconciliation_complete") is True
                if not terminal or (not settled and not any(item.get("retryable") is not True for item in blockers)):
                    blockers.extend(self._fly_gate_hold()["pending"]["infrastructure_blockers"])
                passed = passed and settled and not blockers
            sources, source_counts = self._gate_execution_summary(verdict)

            receipt: dict[str, object] = {
                "schema": "agentos.deploy-gate-receipt.v1",
                "binding": {
                    "head_commit": candidate,
                    "tree": tree_before,
                    "command": [*command, *scope_options],
                    "environment": environment,
                },
                "result": {
                    "passed": passed,
                    "exit_code": completed.returncode,
                    "duration_seconds": round(duration, 3),
                    "failed_modules": list(
                        (verdict or {}).get("failed_modules") or []),
                    "wedged_modules": list(
                        (verdict or {}).get("wedged_modules") or []),
                    "failing_tests": list(
                        (verdict or {}).get("failing_tests") or []),
                    "failure_output": failure_output(verdict),
                    "shard_execution_sources": sources,
                    "shard_counts": source_counts,
                    "infrastructure_blockers": blockers,
                    # Which checks this run executed and deferred: a Mac-only
                    # host proof on the Linux core counts only an executed one.
                    "executed_checks": list(
                        (verdict or {}).get("executed_checks") or []),
                    "deferred_checks": list(
                        (verdict or {}).get("deferred_checks") or []),
                    # Red or unreachable macOS results that did not block.
                    **({"macos_advisory": verdict["macos_advisory"]}
                       if (verdict or {}).get("macos_advisory") else {}),
                },
            }
            receipt["result"]["gate_scope"] = scope
            if landing is not None:
                receipt["landing_coverage"] = landing
            if reuse is not None:
                receipt["verdict_reuse"] = reuse
            if mac_gate is not None:
                receipt["mac_gate"] = mac_gate
            receipt["worker_timing"] = (verdict or {}).get("timing")
            receipt["diagnostics_binding"] = receipt_diagnostics_binding(
                resolve_repository_identity(self.config.repo), candidate, verdict)
            evidence_root.mkdir(parents=True, exist_ok=True)
            temporary = receipt_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(receipt, sort_keys=True) + "\n")
            os.replace(temporary, receipt_path)
            if fly_options:
                self._write_fly_gate_hold({"commit": candidate, "infrastructure_blockers": blockers}
                    if any(item.get("retryable") is not True for item in blockers) else None)
            from .verdict_reuse import releasable
            if passed and not full_suite and releasable(receipt):
                index = evidence_root / f"tree-{tree_before}.json"
                temporary = index.with_suffix(".tmp")
                temporary.write_text(json.dumps(receipt, sort_keys=True) + "\n")
                os.replace(temporary, index)
            return receipt
        finally:
            with self._timed_phase("gate_cleanup"):
                self._reclaim_worktree(worktree, added=added)

    def _landing_coverage(self, candidate, tree, receipt_path, selected, contract_root=None):
        """Narrow the selection to what no green landing receipt already proved.

        The deploy gate's own red for this candidate stands: landing coverage
        never erases it, so the once-ever flake re-gate still runs the whole
        selection on the identical tree.
        """
        from .release_checks import SMOKE_CHECKS, landing_coverage, landing_receipt_path
        try:
            prior = json.loads(receipt_path.read_text())
        except (OSError, ValueError):
            prior = None
        if isinstance(prior, dict) and (prior.get("result") or {}).get("passed") is not True:
            return None
        covered = landing_coverage(self.config.state_root, candidate=candidate, tree=tree,
                                  **({"contract_root": contract_root} if contract_root else {}))
        if covered is None:
            return None
        # Deployment-transition checks always observe the post-merge context.
        covered = [name for name in covered if not any(
            name == smoke or name.startswith(smoke + ".") for smoke in SMOKE_CHECKS)]
        executed = [module for module in selected if module not in covered]
        return {"receipt": str(landing_receipt_path(self.config.state_root, candidate)),
                "covered_checks": covered, "executed_checks": executed,
                "complete": False}

    @staticmethod
    def _executed_modules(receipt, modules):
        """Modules the recorded command ran itself; the rest were landing-proved."""
        landing = receipt.get("landing_coverage")
        if landing is None:
            return modules
        covered = landing.get("covered_checks") if isinstance(landing, dict) else None
        executed = landing.get("executed_checks") if isinstance(landing, dict) else None
        if (not isinstance(covered, list) or not isinstance(executed, list)
                or any(not isinstance(name, str) for name in [*covered, *executed])
                or not set(executed) <= set(modules)
                or not set(modules) <= set(executed) | set(covered)):
            raise DeployError("cached candidate gate receipt is invalid")
        return executed

    def gate_candidate(self, candidate: str) -> dict[str, object]:
        receipt = self.evaluate_candidate_gate(
            candidate, lock_wait_seconds=self.gate_lock_wait_seconds)
        if (receipt.get("result") or {}).get("passed") is not True:
            result = receipt.get("result") or {}
            blockers = result.get("infrastructure_blockers") or []
            infra_only = blockers and not result.get("failed_modules") and not result.get("wedged_modules")
            error_type = (FlyGateUnavailable if result.get("exit_code") == 75
                          and all(item.get("retryable") is True for item in blockers)
                          else FlyGateReconciliationRequired) if infra_only else DeployError
            error = error_type(
                "candidate gate exited "
                f"{result.get('exit_code')}; see continuous-deploy.error.log")
            error.gate_receipt = receipt
            raise error
        return receipt


    def _fly_gate_hold(self):
        path = self.config.state_root / "fly-gate-reconciliation.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return {"pending": None, "history": []}
        except (OSError, ValueError) as exc:
            raise DeployError("Fly reconciliation evidence is unreadable") from exc
        if not isinstance(data, dict) or not isinstance(data.get("history"), list):
            raise DeployError("Fly reconciliation evidence is invalid")
        return data

    def _begin_gate_execution(self, candidate):
        pending = self._pending_flake_rerun
        if pending is not None and pending[0] == candidate:
            self._record_flake_rerun(candidate, pending[1])
            self._pending_flake_rerun = None

    def _write_fly_gate_hold(self, pending, *, observed=()):
        data = self._fly_gate_hold()
        previous = data.get("pending")
        if previous:
            data["history"].append({**previous, "observed_at": time.time(),
                                    "terminal_cleanup_observed": list(observed)})
        if pending is not None:
            # written_at bounds the census that may clear an id-less hold;
            # a re-write for the same candidate keeps the original dispatch
            # time and every Machine id the gate recorded meanwhile.
            carried = previous if previous and previous.get("commit") == pending.get("commit") else {}
            pending.setdefault("written_at", carried.get("written_at", time.time()))
            pending.setdefault("machine_ids", list(carried.get("machine_ids") or []))
        data["pending"] = pending
        path = self.config.state_root / "fly-gate-reconciliation.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, sort_keys=True) + "\n")
        os.replace(temporary, path)

    def _reconcile_fly_blockers(self):
        """Release the Fly hold only on exact evidence from the Machines API.

        A blocker naming a Machine id clears when that Machine is destroyed
        (or is a pool member resting stopped). Ids the gate recorded into the
        hold before it was interrupted are checked the same way; one the API
        shows resting under the gate's own name is destroyed here and the
        destruction kept as evidence, a running one still blocks. A blocker
        with no id clears only when a census of the app finds no gate
        Machine of this gate run created after the hold was written, none
        running, and none carrying the blocker's Machine name; the census is
        kept as evidence. Machines another gate run (an operator landing on
        the same app) created are ignored by their candidate metadata. The
        blocker's own shard, found by exact name and at rest, is destroyed
        like a recorded id.
        """
        from .runner.fly_gate import FlyCliTransport
        prior = self._fly_gate_hold().get("pending") or {}
        if not isinstance(prior, dict):
            raise DeployError("Fly reconciliation evidence is invalid")
        recorded = prior.setdefault("infrastructure_blockers", [])
        app = next((item.get("app") for item in recorded if item.get("app")), None)
        known_ids = {item.get("machine_id") for item in recorded}
        # Ids the gate recorded become blockers of their own, persisted with
        # the hold so partial settlement survives between cycles.
        for machine_id in prior.get("machine_ids") or []:
            if machine_id not in known_ids:
                recorded.append({"reason": "fly_gate_machine_recorded", "app": app,
                                 "machine_id": machine_id, "retryable": False})
        blockers = [item for item in recorded if item.get("retryable") is not True]
        if not blockers:
            return prior, []
        try:
            token = self.config.fly_api_token_file.read_text().strip()
        except OSError:
            token = ""
        observed = []
        censuses = {}
        for item in blockers:
            if not token or not item.get("app"):
                continue
            transport = FlyCliTransport(app=item["app"], region="", token=token)
            if item.get("machine_id"):
                if transport.cleanup_observed(item["machine_id"]):
                    item["retryable"] = True
                    observed.append({"app": item["app"], "machine_id": item["machine_id"]})
                    continue
                # The driver's own interrupted gate (a core restart mid-gate)
                # leaves recorded shards stopped but never destroyed; sweep
                # exactly those recorded ids. A running one still blocks.
                swept = transport.destroy_recorded(item["machine_id"])
                if swept.get("destroyed"):
                    item["retryable"] = True
                    observed.append({"app": item["app"], **swept})
                else:
                    item["sweep"] = swept
                continue
            written_at = prior.get("written_at")
            if type(written_at) not in (int, float):
                continue  # A hold without a dispatch time is operator territory.
            if item["app"] not in censuses:
                names = sorted({other["machine_name"] for other in blockers
                                if other.get("app") == item["app"] and not other.get("machine_id")
                                and isinstance(other.get("machine_name"), str)})
                censuses[item["app"]] = self._census_and_sweep(transport, prior, written_at, names)
                observed.extend({"app": item["app"], **result}
                                for result in censuses[item["app"]][2].values() if result.get("destroyed"))
            census, swept, sweeps = censuses[item["app"]]
            name = item.get("machine_name")
            if name in sweeps and not sweeps[name].get("destroyed"):
                item["sweep"] = sweeps[name]
            if (census is not None
                    and all(row["id"] in swept for row in census["created_after_hold"])
                    and not census["running"]
                    and (name not in census["names"] or name in swept.values())):
                item["retryable"] = True
                observed.append({"app": item["app"], "reason": item.get("reason"),
                                 "census": census})
        remaining = [item for item in blockers if item.get("retryable") is not True]
        if observed:
            self._write_fly_gate_hold(prior if remaining else None, observed=observed)
        return prior, remaining

    @staticmethod
    def _census_and_sweep(transport, prior, written_at, names):
        """Census the gate app and destroy each named shard found at rest.

        A name the census shows on exactly one Machine of this gate run,
        stopped or failed, is destroyed like a recorded id. A running one, or
        a name on several Machines, is left alone and keeps the hold.
        Returns the census (None when unreadable), the destroyed ids mapped
        to their names, and each destroy result by name.
        """
        candidate = prior.get("commit") if isinstance(prior.get("commit"), str) else None
        census = transport.census_since(written_at, candidate=candidate, names=names)
        swept, sweeps = {}, {}
        for name in names if census is not None else ():
            rows = [row for row in census.get("named") or [] if row.get("name") == name]
            if len(rows) == 1 and rows[0]["state"] in ("stopped", "failed"):
                sweeps[name] = transport.destroy_recorded(rows[0]["id"])
                if sweeps[name].get("destroyed"):
                    swept[rows[0]["id"]] = name
        return census, swept, sweeps

    def sweep_fly_machines(self) -> dict[str, object]:
        """Operator census and bounded sweep of the configured Fly gate app.

        Destroys at most SWEEP_LIMIT stopped gate Machines older than the
        configured age beyond the pool bound, and reports running ones.
        """
        from .runner.fly_gate import FlyCliTransport
        app = os.environ.get(FLY_GATE_APP_VAR, "").strip()
        if not app:
            raise DeployError("Fly gate app is not configured")
        try:
            token = self.config.fly_api_token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise DeployError("Fly API token is unreadable") from exc
        if not token:
            raise DeployError("Fly API token is empty")
        transport = FlyCliTransport(
            app=app, region=os.environ.get(FLY_GATE_REGION_VAR, "").strip(), token=token,
            pool_size=policy_mod.get_int("fly_gate.pool_size"),
            sweep_stale_hours=policy_mod.get_int("fly_gate.sweep_stale_hours"))
        try:
            return transport.census_after_run()
        except RuntimeError as exc:
            raise DeployError("Fly census failed: " + str(exc)) from exc

    def _fly_gate_fallback(self, reason: str, detail=None) -> tuple[list[str], str]:
        if self._deployment_timing is not None:
            self._deployment_timing.preparation_outcome = reason
            if detail is not None:
                self._deployment_timing.preparation_detail = detail
        if os.environ.get(FLY_GATE_FALLBACK_VAR) != "1":
            raise FlyGateUnavailable("fly_gate_unavailable: " + reason)
        # Closed-set reasons only: subprocess output can contain credentials.
        print(f"deploy: Fly offload unavailable ({reason}); running complete local gate",
              file=sys.stderr, flush=True)
        return [], ""

    @staticmethod
    def _classify_fly_gate_build_failure(built) -> str:
        """Classify combined build output without retaining or returning any of it."""
        output = ((built.stdout or "") + "\n" + (built.stderr or "")).lower()
        for cause, patterns in FLY_GATE_BUILD_FAILURE_PATTERNS:
            if any(pattern in output for pattern in patterns):
                return cause
        return "unknown"

    def _prepare_fly_gate(
        self, candidate: str, worktree: Path,
    ) -> tuple[list[str], str]:
        """Build an exact candidate image; configured Fly failures defer.

        An explicitly empty posture value disarms Fly. Otherwise incomplete
        configuration or preparation failure needs explicit fallback permission.
        """
        repository = os.environ.get(FLY_GATE_IMAGE_VAR, "").strip()
        app = os.environ.get(FLY_GATE_APP_VAR, "").strip()
        region = os.environ.get(FLY_GATE_REGION_VAR, "").strip()
        if (not any((repository, app, region)) or any(
                name in os.environ and not os.environ[name].strip() for name in
                (FLY_GATE_IMAGE_VAR, FLY_GATE_APP_VAR, FLY_GATE_REGION_VAR))):
            if self._deployment_timing is not None:
                self._deployment_timing.preparation_outcome = "not_configured_or_disarmed"
            return [], ""
        if (not all((repository, app, region))
                or repository != f"registry.fly.io/{app}"):
            return self._fly_gate_fallback("configuration_incomplete_or_mismatched")
        try:
            token = self.config.fly_api_token_file.read_text(
                encoding="utf-8").strip()
        except OSError:
            return self._fly_gate_fallback("token_unreadable")
        if not token:
            return self._fly_gate_fallback("token_empty")

        self._fly_gate_digest_lines = []
        image = f"{repository}:gate-{candidate[:12]}"
        metadata_path = self.config.state_root / f"fly-gate-build-metadata-{candidate}.json"
        subprocess_env = self.gate_environment()
        if shutil.which("docker") is None and shutil.which("flyctl") is not None:
            image = self._build_fly_gate_image_remotely(
                worktree, app=app, repository=repository, candidate=candidate, token=token,
                env=subprocess_env)
            if isinstance(image, str):
                image = self._published_fly_gate_image(image, app, token)
            if not isinstance(image, str):
                return image
            return self._fly_gate_options(candidate, image, app, region), token
        self._sweep_fly_gate_images(repository, candidate, subprocess_env)
        try:
            authenticated = self._run(
                ["docker", "login", "registry.fly.io", "--username", "x",
                 "--password-stdin"],
                cwd=str(worktree), text=True, input=token + "\n",
                capture_output=True, check=False, env=subprocess_env,
            )
            if authenticated.returncode != 0:
                return self._fly_gate_fallback("registry_login_failed")
            with self._timed_phase("image_build_push"):
                built = self._run(
                    [
                        "docker", "buildx", "build",
                        "--platform", "linux/amd64",
                        "--file", "tools/fly-gate/Dockerfile",
                        "--build-arg", f"CANDIDATE_COMMIT={candidate}",
                        "--tag", image,
                        "--metadata-file", str(metadata_path),
                        "--push", ".",
                    ],
                    cwd=str(worktree), text=True, capture_output=True,
                    check=False, env=subprocess_env,
                )
        except (OSError, subprocess.SubprocessError):
            return self._fly_gate_fallback("build_tool_unavailable")
        if built.returncode != 0:
            output = (built.stderr or "") + (built.stdout or "")
            return self._fly_gate_fallback(
                "docker_storage_full" if "no space left on device" in output.lower()
                else "image_build_failed",
                {"cause": self._classify_fly_gate_build_failure(built)})
        self._fly_gate_digest_lines = self._digest_lines(built, token)
        # The runner refuses tag references: bind the exact pushed bytes.
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            digest = str(metadata["containerimage.digest"])
        except (OSError, ValueError, KeyError):
            return self._fly_gate_fallback("image_digest_unavailable")
        if not digest.startswith("sha256:"):
            return self._fly_gate_fallback("image_digest_invalid")
        image = self._published_fly_gate_image(f"{repository}@{digest}", app, token)
        if not isinstance(image, str):
            return image
        return self._fly_gate_options(candidate, image, app, region), token

    def _published_fly_gate_image(self, image, app, token):
        """The pushed digest-bound image once the registry serves it, or the fallback."""
        served, observation = fly_registry_serves(
            app, image.rpartition("@")[2], token,
            http=self._registry_http, sleep=self._sleep, monotonic=self._monotonic)
        if not served:
            return self._fly_gate_fallback("image_unpublished", {
                **observation,
                "build_output_digest_lines": list(self._fly_gate_digest_lines)})
        return image

    @staticmethod
    def _digest_lines(built, token):
        """At most five redacted, clipped build-output lines that mention a digest."""
        lines = []
        for line in ((built.stdout or "") + "\n" + (built.stderr or "")).splitlines():
            if "sha256:" not in line and "digest" not in line.lower():
                continue
            if token:
                line = line.replace(token, "[REDACTED]")
            lines.append(line.strip()[:300])
            if len(lines) == 5:
                break
        return lines

    #: What flyctl prints for a pushed build: the label tag plus the digest.
    _FLY_BUILT_IMAGE = re.compile(
        r"registry\.fly\.io/[A-Za-z0-9._/-]+:gate-[0-9a-f]{12}@(sha256:[0-9a-f]{64})")

    def _build_fly_gate_image_remotely(self, worktree, *, app, repository, candidate, token, env):
        """Build and push the candidate's gate image with Fly's remote builder.

        For hosts without Docker, such as the hosted core. The token reaches
        flyctl only through its environment. Returns the digest-bound image,
        or the fallback result.
        """
        # flyctl keeps its config under HOME; the core's processes inherit
        # root's unwritable home, so it gets one of its own in the state root.
        home = self.config.state_root / "fly-home"
        home.mkdir(mode=0o700, exist_ok=True)
        try:
            with self._timed_phase("image_build_push"):
                built = self._run(
                    # fly.gate.toml names the gate Dockerfile: a config's [build]
                    # section outranks --dockerfile, and fly.exec.toml would
                    # rebuild the worker image under the gate label.
                    ["flyctl", "deploy", "--app", app, "--config", "fly.gate.toml",
                     "--build-only", "--push", "--yes",
                     "--image-label", f"gate-{candidate[:12]}",
                     "--build-arg", f"CANDIDATE_COMMIT={candidate}"],
                    cwd=str(worktree), text=True, capture_output=True, check=False,
                    env={**env, "FLY_API_TOKEN": token, "HOME": str(home)})
        except (OSError, subprocess.SubprocessError):
            return self._fly_gate_fallback("build_tool_unavailable")
        if built.returncode != 0:
            return self._fly_gate_fallback(
                "image_build_failed", {"cause": self._classify_fly_gate_build_failure(built)})
        self._fly_gate_digest_lines = self._digest_lines(built, token)
        match = self._FLY_BUILT_IMAGE.search((built.stdout or "") + (built.stderr or ""))
        if match is None:
            return self._fly_gate_fallback("image_digest_unavailable")
        # The runner refuses tag references: bind the exact pushed bytes.
        return f"{repository}@{match.group(1)}"

    def _fly_gate_options(self, candidate, image, app, region):
        if self._deployment_timing is not None:
            self._deployment_timing.preparation_outcome = "image_ready"
        options = [
            "--fly-candidate", candidate,
            "--fly-image", image,
            "--fly-app", app,
            "--fly-region", region,
            "--fly-pool-size", str(policy_mod.get_int("fly_gate.pool_size")),
            "--fly-sweep-stale-hours", str(policy_mod.get_int("fly_gate.sweep_stale_hours")),
            "--fly-hold-path", str(self.config.state_root / "fly-gate-reconciliation.json"),
        ]
        if os.environ.get(FLY_GATE_FALLBACK_VAR) == "1":
            options.append("--fly-allow-local-fallback")
        return options

    #: Local per-candidate gate images kept in the Fly gate repository.
    #: Fly pulls the pushed digest, so local copies are only build cache;
    #: 73 of them plus 46 GB of build cache filled the builder VM and
    #: raised docker_storage_full (2026-10-08).
    FLY_GATE_IMAGE_RETENTION = 5
    #: Build cache older than this is pruned before each gate image build.
    FLY_GATE_BUILD_CACHE_MAX_AGE = "24h"
    _FLY_GATE_TAG = re.compile(r"gate-[0-9a-f]{12}")

    def _sweep_fly_gate_images(
        self, repository: str, candidate: str, env: dict[str, str],
    ) -> list[str]:
        """Best-effort bound on local gate images and old build cache.

        Removes only `<repository>:gate-<12 hex>` tags beyond the newest
        FLY_GATE_IMAGE_RETENTION, and never the candidate's or the deployed
        commit's tag. Other repositories and tags are never touched. A
        failure is logged and never fails the gate. Returns removed refs.
        """
        removed: list[str] = []
        try:
            protected = {f"gate-{candidate[:12]}"}
            try:
                deployed = str(self._attestation()["deployed_commit"])
            except DeployError:
                deployed = ""
            listed = self._run(
                ["docker", "image", "ls", "--format",
                 "{{.Repository}}\t{{.Tag}}\t{{.CreatedAt}}", repository],
                text=True, capture_output=True, check=False, env=env)
            if not deployed:
                print("deploy: gate image sweep skipped image removal "
                      "(deployed commit unknown)", file=sys.stderr, flush=True)
            elif listed.returncode != 0:
                print(f"deploy: gate image list failed (exit {listed.returncode})",
                      file=sys.stderr, flush=True)
            else:
                protected.add(f"gate-{deployed[:12]}")
                images = []
                for line in (listed.stdout or "").splitlines():
                    fields = line.split("\t")
                    if (len(fields) != 3 or fields[0] != repository
                            or not self._FLY_GATE_TAG.fullmatch(fields[1])):
                        continue
                    try:
                        created = datetime.strptime(
                            fields[2][:25], "%Y-%m-%d %H:%M:%S %z")
                    except ValueError:
                        continue  # Unorderable rows are kept.
                    images.append((created, fields[1]))
                images.sort(reverse=True)
                for _created, tag in images[self.FLY_GATE_IMAGE_RETENTION:]:
                    if tag in protected:
                        continue
                    reference = f"{repository}:{tag}"
                    deleted = self._run(
                        ["docker", "image", "rm", reference],
                        text=True, capture_output=True, check=False, env=env)
                    if deleted.returncode == 0:
                        removed.append(reference)
                    else:
                        print(f"deploy: gate image removal failed for {reference} "
                              f"(exit {deleted.returncode})", file=sys.stderr, flush=True)
            pruned = self._run(
                ["docker", "buildx", "prune", "--force",
                 "--filter", f"until={self.FLY_GATE_BUILD_CACHE_MAX_AGE}"],
                text=True, capture_output=True, check=False, env=env)
            if pruned.returncode != 0:
                print(f"deploy: gate build cache prune failed (exit {pruned.returncode})",
                      file=sys.stderr, flush=True)
        except Exception as exc:  # Housekeeping must never fail the gate.
            print(f"deploy: gate image sweep failed ({type(exc).__name__})",
                  file=sys.stderr, flush=True)
        if removed:
            print("deploy: swept local gate images: " + ", ".join(removed),
                  file=sys.stderr, flush=True)
        return removed

    def _reclaim_worktree(self, worktree: Path, *, added: bool) -> None:
        """Remove a temporary candidate worktree stage.

        rmtree unconditionally: a failed `git worktree remove`
        (check=False swallowed it) was the accumulation source the
        retention sweep only bounds — remove the leftover here too."""
        if added:
            self.git(
                "worktree", "remove", "--force", str(worktree),
                check=False)
        shutil.rmtree(worktree, ignore_errors=True)
        self.git("worktree", "prune", check=False)

    def _cached_gate_receipt(
        self, candidate: str,
    ) -> dict[str, object] | None:
        """Return one exact green candidate proof without rerunning its gate."""
        path = (
            self.config.state_root / "verification-evidence" / "deploy"
            / f"{candidate}.json"
        )
        from .release_checks import environment_identity
        if not path.is_file() and not any(path.parent.glob("tree-*.json")):
            return None
        try:
            expected_tree = self._output("show", "-s", "--format=%T", candidate)
        except DeployError as exc:
            raise DeployError("cached candidate gate receipt is invalid") from exc
        reused_tree = not path.is_file()
        if reused_tree:
            path = path.parent / f"tree-{expected_tree}.json"
            if not path.is_file():
                return None
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise DeployError(
                f"cached candidate gate receipt is unreadable: {exc}") from exc
        if not isinstance(receipt, dict):
            raise DeployError("cached candidate gate receipt is invalid")
        binding = receipt.get("binding")
        result = receipt.get("result")
        expected_command = [str(self.config.python), "-B", *GATE]
        if (
            receipt.get("schema") != "agentos.deploy-gate-receipt.v1"
            or not isinstance(binding, dict)
            or (not reused_tree and binding.get("head_commit") != candidate)
            or binding.get("tree") != expected_tree
            or not isinstance(result, dict)
        ):
            raise DeployError("cached candidate gate receipt is invalid")
        from .verdict_reuse import releasable
        if not releasable(receipt):
            return None  # a narrowed merge gate leans on verification; a release runs its own
        if result.get("passed") is not True or result.get("exit_code") != 0:
            # A red receipt is the gate's own record of a failure, not proof
            # of anything: treat it as no cached receipt so the cycle that
            # holds the recorded flake rerun can still re-gate the candidate.
            return None
        scope = result.get("gate_scope")
        if (isinstance(scope, dict) and scope.get("kind") == "full"
                and binding.get("command") == [str(self.config.python), "-B", "tools/test_gate.py"]):
            return None  # explicit diagnostics are not routine release authority
        if scope is not None:
            if not isinstance(scope, dict):
                raise DeployError("cached candidate gate receipt is invalid")
            kind = scope.get("kind")
            if kind == "focused":
                current = self._output("rev-parse", "HEAD")
                modules = scope.get("modules")
                if (not isinstance(modules, list)
                        or any(not isinstance(module, str)
                               for module in modules)
                        or len(modules) != len(set(modules))):
                    raise DeployError("cached candidate gate receipt is invalid")
                if scope.get("base_commit") != current:
                    return None
                executed = self._executed_modules(receipt, modules)
                landing = receipt.get("landing_coverage")
                if landing is not None:
                    from .release_checks import landing_coverage
                    covered = landing_coverage(self.config.state_root, candidate=candidate,
                        tree=expected_tree, contract_root=self.config.repo, contract_commit=candidate)
                    if (binding.get("head_commit") != candidate or landing.get("complete") is not False
                            or covered is None or not set(modules) - set(executed) <= set(covered)):
                        return None
                for module in executed:
                    expected_command.extend(["--gate-module", module])
            else:
                raise DeployError("cached candidate gate receipt is invalid")
        command = binding.get("command")
        if isinstance(command, list) and command[1:] == ["-B", "tools/test_gate.py"]:
            return None  # old policy proof cannot satisfy the new smoke obligation
        if command != expected_command:
            try:
                same_command = (
                    isinstance(command, list)
                    and len(command) == len(expected_command)
                    and command[1:] == expected_command[1:]
                    and isinstance(command[0], str)
                    and Path(command[0]).is_absolute()
                    and self.config.python.is_absolute()
                    and os.path.samefile(command[0], self.config.python)
                )
            except (OSError, ValueError):
                same_command = False
            if not same_command:
                raise DeployError("cached candidate gate receipt is invalid")
        if binding.get("environment") != environment_identity(self.config.python):
            return None
        if receipt.get("landing_coverage") is not None and binding.get("head_commit") != candidate:
            return None  # Identical content cannot certify another commit's release record.
        if reused_tree and receipt.get("landing_coverage") is None:
            receipt["reused_from_commit"] = binding["head_commit"]
            receipt["binding"] = {**binding, "head_commit": candidate}
        return receipt

    def discard_candidate_stage(self, candidate: str) -> None:
        parent = self.config.state_root / "deploy-candidates"
        # gate_candidate stages the worktree as <sha12>-<mkdtemp suffix>;
        # the original full-sha path here never matched anything it
        # created, so this discard was a silent no-op and candidates
        # accumulated (12 dirs / 522 MB found 2026-08-11). Match both the
        # current shape and the legacy bare-sha shape.  The candidate-bound
        # gate receipt is durable verification evidence, not stage material:
        # unchanged deploy cycles and successful activation must retain it.
        stale = list(parent.glob(f"{candidate[:12]}-*"))
        legacy = parent / candidate
        if legacy.is_dir():
            stale.append(legacy)
        for worktree in stale:
            self.git(
                "worktree", "remove", "--force", str(worktree), check=False)
            shutil.rmtree(worktree, ignore_errors=True)
        self.git("worktree", "prune", check=False)

    #: Newest candidate stages kept by the retention sweep: the current
    #: cycle's plus one predecessor for post-mortems. Everything older is
    #: reclaimable — the graph and evidence receipts stay authoritative.
    CANDIDATE_RETENTION = 2

    def sweep_stale_candidates(self) -> list[str]:
        """Bound the deploy-candidates directory to the newest few stages.

        Every gated candidate leaves a 36-100 MB worktree; nothing bounded
        them before this sweep, so failed cycles accumulated indefinitely.
        Runs after each cycle; never touches the newest CANDIDATE_RETENTION
        entries so an in-flight gate's worktree is never swept.
        """
        parent = self.config.state_root / "deploy-candidates"
        if not parent.is_dir():
            return []
        entries = sorted(
            (entry for entry in parent.iterdir() if entry.is_dir()),
            key=lambda entry: entry.stat().st_mtime, reverse=True)
        removed: list[str] = []
        for worktree in entries[self.CANDIDATE_RETENTION:]:
            self.git(
                "worktree", "remove", "--force", str(worktree), check=False)
            shutil.rmtree(worktree, ignore_errors=True)
            removed.append(worktree.name)
        if removed:
            self.git("worktree", "prune", check=False)
        return removed

    def active_planning_jobs(self) -> int:
        from .storage.deploy_state import planning
        return len(planning(self.config.state_root))

    def planning_job_detail(self) -> list[dict]:
        """Bounded ids+ages of the deferring jobs, so a wedge is visible in
        one glance at the deploy log instead of a bare count."""
        from .storage.deploy_state import planning
        now = time.time()
        return [{'job_id': identity, 'status': status, 'age_seconds': int(now - accepted)}
                for identity, status, accepted in planning(self.config.state_root)[:5]]

    def port_owner(self) -> int | None:
        # Absolute fallback: /usr/sbin is absent from minimal launchd PATHs
        # (an uncaught FileNotFoundError here crashed driver cycles on
        # 2026-07-27). A truly missing lsof is an explicit deploy error —
        # never a silent "no owner", which would trigger phantom respawns.
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        try:
            result = self._run([lsof, "-nP", f"-iTCP:{self.config.port}",
                                "-sTCP:LISTEN", "-t"], text=True,
                               capture_output=True, check=False)
        except OSError as exc:
            raise DeployError(f"lsof unavailable for port proof: {exc}") from exc
        values = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not values:
            return None
        try:
            return int(values[0])
        except ValueError as exc:
            raise DeployError("could not identify current port owner") from exc

    def gate_environment(self) -> dict[str, str]:
        """Environment for the candidate-gate subprocess: every ambient
        AGENTOS_* key is stripped except GATE_ENV_PIN, then gate-owned keys
        are force-set. Non-AGENTOS_* passthroughs (PATH, HOME,
        DEVELOPER_DIR, ...) are untouched by this filter."""
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("AGENTOS_") or name in GATE_ENV_PIN
        }
        # An ambient Fly token must never reach a normal local gate or its
        # shard children.  gate_candidate injects the configured file value
        # only when exact-candidate offload is fully armed.
        env.pop("FLY_API_TOKEN", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env[GATE_SCRUBBED_ENV_VAR] = "1"
        return env

    def service_environment(self) -> dict[str, str]:
        try:
            token = self.config.token_file.read_text().strip()
        except OSError as exc:
            raise DeployError(f"agent token is unreadable: {exc}") from exc
        if not token:
            raise DeployError("agent token is empty")
        env = {
            name: value for name, value in os.environ.items()
            if name not in STRIPPED_SERVICE_ENV
        }
        env.setdefault("AGENTOS_TS_IDENTITY", TS_IDENTITY)
        if "AGENTOS_GROK_BIN" not in env:
            try:
                env["AGENTOS_GROK_BIN"] = str(GrokAdapter().resolve_executable())
            except AdapterError:
                # Hosts without Grok can still serve other engines. Launch
                # and health qualification will reject this missing default.
                env["AGENTOS_GROK_BIN"] = str(GROK_BIN)
        env.update({
            "AGENTOS_STATE_ROOT": str(self.config.state_root),
            "AGENTOS_BUILD_COMMIT": self._output("rev-parse", "HEAD"),
            "AGENTOS_AGENT_TOKEN": token,
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        return env

    def migrate_candidate_schema(self, candidate: str) -> dict | None:
        """Apply the candidate's pending native schema versions, or defer.

        The candidate's own code installs its versions from a short-lived
        worktree, because its serve refuses any schema but its exact one
        (2026-10-10: version 30 rolled back every automatic deploy). The old
        serve keeps running across this step. That is safe only because
        migrations are additive: its open connections and queries keep
        working beside new tables and columns. Destructive migrations are
        out of scope. Legacy SQLite deployments have no schema step.
        """
        from .storage.deploy_state import MIGRATION_SCHEMA, selected
        self._migrated_schema_versions = []
        if not selected():
            return None
        parent = self.config.state_root / "deploy-candidates"
        parent.mkdir(parents=True, exist_ok=True)
        worktree = Path(tempfile.mkdtemp(prefix=f"{candidate[:12]}-", dir=parent))
        worktree.rmdir()
        added, detail = False, None
        env = {name: value for name, value in os.environ.items() if not name.startswith("AGENTOS_")}
        env.update(PYTHONDONTWRITEBYTECODE="1", AGENTOS_POSTGRES_CONFIG=os.environ["AGENTOS_POSTGRES_CONFIG"])
        try:
            self.git("worktree", "add", "--quiet", "--detach", str(worktree), candidate)
            added = True
            with self._timed_phase("schema_migration"):
                completed = self._run(
                    [str(self.config.python), "-B", "-m", "agentos.storage.deploy_state",
                     "--state-root", str(self.config.state_root)],
                    cwd=str(worktree), text=True, capture_output=True, check=False, env=env,
                    timeout=SCHEMA_MIGRATION_TIMEOUT_SECONDS)
            # Only the entry point's own JSON line is reported; stderr could
            # carry connection text, so it never reaches the result.
            try:
                report = json.loads(completed.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                report = {}
            if completed.returncode or report.get("schema") != MIGRATION_SCHEMA or "versions" not in report:
                detail = {"exit_code": completed.returncode, "error": report.get("error"),
                          "sqlstate": report.get("sqlstate")}
            else:
                self._migrated_schema_versions = list(report["versions"])
        except (OSError, subprocess.SubprocessError, DeployError) as exc:
            detail = {"error": type(exc).__name__}
        finally:
            self._reclaim_worktree(worktree, added=added)
        if detail is None:
            return None
        return {"status": "deferred", "reason": "schema_migration_failed",
                "commit": candidate, "detail": detail, "retry": "next_cycle"}

    def stop_owner(self, pid: int | None) -> None:
        if pid is None:
            return
        os.kill(pid, signal.SIGTERM)
        deadline = self._monotonic() + 5
        while self._monotonic() < deadline:
            if self.port_owner() != pid:
                return
            self._sleep(0.2)
        raise DeployError(f"old port owner {pid} did not stop")

    def start_service(self):
        self.config.service_log.parent.mkdir(parents=True, exist_ok=True)
        log = self.config.service_log.open("ab", buffering=0)
        try:
            process = self._popen(
                [str(self.config.python), "-B", "-m", "agentos", "serve"],
                cwd=str(self.config.repo), env=self.service_environment(),
                stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            log.close()
        return process

    def terminate_candidate(self, process) -> None:
        """Reap a failed candidate and prove it released the service port."""
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        deadline = self._monotonic() + 5
        while self.port_owner() == process.pid:
            if self._monotonic() >= deadline:
                raise DeployError(
                    f"failed candidate {process.pid} retained service port")
            self._sleep(0.2)

    def terminate_portless_serve(self, process) -> None:
        """Reap a serve that outlived the settling window without binding.
        start_service puts serve in its own session, so the whole process
        group goes: a wedged serve's children must not outlive it."""
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)

    def _candidate_expectations(self) -> dict[str, object]:
        """Attestation facts computed by the CANDIDATE checkout, not by this
        driver's imported modules: the checkout at ``config.repo`` holds
        exactly the commit being proved when ``prove()`` runs (and the
        restored previous commit on the rollback path), so executing the
        candidate's own entrypoint there lets self-referential candidates —
        a policy-registry addition, a graph schema bump — prove against
        their own values. Every acquisition failure raises DeployError so
        the deploy fails closed into rollback-and-do-not-record."""
        argv = [
            str(self.config.python), "-B", "-m", "agentos.deploy_expectations",
            "--state-root", str(self.config.state_root),
        ]
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("AGENTOS_")
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                if 'AGENTOS_POSTGRES_CONFIG' in os.environ:
                    env['AGENTOS_POSTGRES_CONFIG'] = os.environ['AGENTOS_POSTGRES_CONFIG']
                pending = pool.submit(
                    self._run, argv, cwd=str(self.config.repo), text=True,
                    capture_output=True, check=False, env=env,
                )
                print(
                    "deploy watchdog: candidate_expectations_alive=true "
                    "verdict=unchanged",
                    flush=True,
                )
                while True:
                    try:
                        completed = pending.result(
                            timeout=HEALTH_WATCHDOG_REPORT_SECONDS)
                        break
                    except FutureTimeout:
                        print(
                            "deploy watchdog: candidate_expectations_alive=true "
                            "verdict=unchanged",
                            flush=True,
                        )
        except OSError as exc:
            raise DeployError(
                f"candidate expectations could not be executed: {exc}"
            ) from exc
        if completed.returncode != 0:
            detail = (
                completed.stderr or completed.stdout
                or "no output").strip()[-500:]
            raise DeployError(
                "candidate expectations exited "
                f"{completed.returncode}: {detail}")
        try:
            data = json.loads(completed.stdout)
        except ValueError as exc:
            raise DeployError(
                f"candidate expectations are not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DeployError("candidate expectations are not a JSON object")
        if data.get("schema") != EXPECTATIONS_SCHEMA:
            raise DeployError(
                "candidate expectations schema is unsupported: "
                f"{data.get('schema')!r}")
        policy_digest = data.get("policy_digest")
        if not isinstance(policy_digest, str) or not policy_digest:
            raise DeployError(
                "candidate expectations policy_digest is missing or invalid")
        version = data.get("graph_schema_version")
        if (not isinstance(version, int) or isinstance(version, bool)
                or version <= 0):
            raise DeployError(
                "candidate expectations graph_schema_version is missing or "
                "invalid")
        max_age = data.get("canary_max_age_seconds")
        if (not isinstance(max_age, (int, float))
                or isinstance(max_age, bool) or max_age <= 0):
            raise DeployError(
                "candidate expectations canary_max_age_seconds is missing or "
                "invalid")
        assertions = data.get("required_readiness", [])
        if not isinstance(assertions, list) or not all(
                isinstance(item, list) and len(item) == 2
                and isinstance(item[0], str) and item[0]
                for item in assertions):
            raise DeployError(
                "candidate expectations required_readiness is invalid")
        return {
            "policy_digest": policy_digest,
            "graph_schema_version": version,
            "canary_max_age_seconds": float(max_age),
            "required_readiness": assertions,
        }

    @staticmethod
    def _readiness_lookup(readiness: dict[str, object],
                          path: str) -> tuple[bool, object]:
        """Resolve a dotted dict path inside a readiness payload."""
        current: object = readiness
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return False, None
            current = current[part]
        return True, current

    def prove(self, process) -> dict[str, object]:
        last = "service did not become healthy"
        last_report = self._monotonic()
        portless_since = None  # first observation of an unbound service port
        expected_commit = self._output("rev-parse", "HEAD")
        expected_tree = self._output("show", "-s", "--format=%T", "HEAD")
        # Once per proof, never per poll: expectations come from the
        # candidate checkout's own code (see _candidate_expectations).
        expectations = self._candidate_expectations()
        expected_policy = expectations["policy_digest"]
        expected_version = expectations["graph_schema_version"]
        canary_max_age = expectations["canary_max_age_seconds"]
        extra_assertions = expectations["required_readiness"]
        while True:
            if process.poll() is not None:
                raise DeployError(f"new service exited with {process.returncode}")
            owner = None
            owner_known = False
            try:
                owner = self.port_owner()
                owner_known = True
                if owner != process.pid:
                    last = f"port owner {owner!r} is not fresh process {process.pid}"
                else:
                    with self._opener(
                        f"http://127.0.0.1:{self.config.port}/api/v1/readiness",
                        timeout=2) as response:
                        readiness = json.load(response)
                    build = readiness.get("build") or {}
                    policy = readiness.get("policy") or {}
                    state = readiness.get("state") or {}
                    dependencies = readiness.get("critical_dependencies") or {}
                    engine_rows = readiness.get("engine_canaries")
                    healthy_capacity = readiness.get(
                        "healthy_execution_engines")
                    capacity_observed_at = time.time()
                    capacity_valid = (
                        isinstance(engine_rows, list)
                        and isinstance(healthy_capacity, int)
                        and not isinstance(healthy_capacity, bool)
                        and healthy_capacity > 0
                        and healthy_capacity == sum(
                            1 for row in engine_rows
                            if isinstance(row, dict)
                            and row.get("state") == "healthy"
                            and row.get("passed") is True
                            and isinstance(row.get("engine"), str)
                            and isinstance(row.get("observed_at"), (int, float))
                        )
                        and all(
                            isinstance(row, dict)
                            and isinstance(row.get("engine"), str)
                            and row.get("readiness_source", "engine_canary") == "engine_canary"
                            and row.get("state") in {"healthy", "unhealthy"}
                            and isinstance(row.get("passed"), bool)
                            and isinstance(row.get("observed_at"), (int, float))
                            and float(row["observed_at"]) > 0
                            and 0 <= (
                                capacity_observed_at
                                - float(row["observed_at"])
                            ) < canary_max_age
                            for row in engine_rows
                        )
                    )
                    # Candidate-supplied assertions may only ADD requirements
                    # on top of the driver-owned floor below.
                    extras_met = all(
                        found and actual == expected
                        for path, expected in extra_assertions
                        for found, actual in (
                            self._readiness_lookup(readiness, path),)
                    )
                    if (
                        readiness.get("status") == "ready"
                        and build.get("exact") is True
                        and build.get("expected_match") is True
                        and build.get("commit") == expected_commit
                        and build.get("tree") == expected_tree
                        and policy.get("status") == "ready"
                        and policy.get("digest") == expected_policy
                        and state.get("status") == "ready"
                        and state.get("compatible") is True
                        and state.get("schema_version") == expected_version
                        and state.get("expected_schema_version")
                            == expected_version
                        and dependencies.get("graph") == "ready"
                        and dependencies.get("policy") == "ready"
                        and dependencies.get("startup_canaries") == "complete"
                        and dependencies.get("engine_canaries")
                            in {"healthy", "degraded"}
                        and capacity_valid
                        and readiness.get("latency_slo") == "met"
                        and float(readiness.get("elapsed_ms", 101)) <= 100
                        and extras_met
                    ):
                        return {
                            "commit": expected_commit,
                            "tree": expected_tree,
                            "policy_digest": expected_policy,
                            "graph_schema_version": expected_version,
                            "healthy_execution_engines": healthy_capacity,
                            "latency_slo": readiness.get("latency_slo"),
                            "elapsed_ms": readiness.get("elapsed_ms"),
                            "observed_at": capacity_observed_at,
                        }
                    last = (
                        "readiness did not attest the expected build, policy, "
                        "and compatible state"
                    )
            except Exception as exc:  # transient connection/startup failures
                last = str(exc)
            now = self._monotonic()
            if owner_known and owner is None:
                # Alive but unbound: open (or continue) the settling window
                # instead of acting on one observation — a serve mid-startup
                # must not be killed. Past the window the same alive pid has
                # proven it will never bind (2026-08-20 outage: this loop
                # reported an unbound port for hours without healing it), so
                # its process group is reaped and the caller respawns.
                if portless_since is None:
                    portless_since = now
                elif now - portless_since >= PORTLESS_SETTLING_SECONDS:
                    self.terminate_portless_serve(process)
                    raise PortlessServeError(process.pid, now - portless_since)
            elif owner_known:
                # Any bound listener ends the window; a serve that owns the
                # port resets the settling state outright.
                portless_since = None
            if now - last_report >= HEALTH_WATCHDOG_REPORT_SECONDS:
                print(
                    "deploy watchdog: service_alive=true "
                    f"pid={process.pid} observation={last!r} "
                    "verdict=unchanged",
                    flush=True,
                )
                last_report = now
            self._sleep(0.25)

    def _write_attestation(self, data: dict) -> None:
        path = self.config.deployment_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)

    def record(self, commit: str) -> None:
        if self._output("rev-parse", "HEAD") != commit:
            raise DeployError("cannot record a commit not active in checkout")
        if self._output(
                "status", "--porcelain", "--untracked-files=all",
                "--ignored=matching"):
            raise DeployError("cannot record a dirty deployment checkout")
        data = self._attestation()
        data.update({
            "deployed_commit": commit,
            "proved_at": time.time(),
        })
        data.pop("failed_candidate", None)
        self._write_attestation(data)

    def _deployed_range_commits(self, previous: str, candidate: str) -> list[str]:
        """Every commit newly live on main this cycle, oldest first."""
        output = self._output(
            "log", "--reverse", "--format=%H", f"{previous}..{candidate}")
        return [line for line in output.splitlines() if line]

    def record_deploy_receipts(
        self, previous: str, candidate: str, health: dict[str, object] | None,
    ) -> dict[str, object]:
        """Attribute each merge landed this cycle to its mission and append
        one Receipt each, via the existing merge Receipts (the delivery
        records that already map a commit sha to a run). Never fatal: any
        commit that cannot be attributed is skipped and noted rather than
        failing the deploy that already succeeded. Idempotent per
        (run, deployed_commit) — the run is a mission's one merged delivery,
        so re-running the same deployed range appends nothing twice."""
        recorded: list[dict[str, object]] = []
        skipped: list[dict[str, object]] = []
        try:
            commits = self._deployed_range_commits(previous, candidate)
        except Exception as exc:
            return {"recorded": recorded,
                    "skipped": [{"commit": None, "reason": str(exc)}]}
        if not commits:
            return {"recorded": recorded, "skipped": skipped}
        try:
            from .storage.runtime import open_graph
            graph = open_graph(self.config.state_root)
        except Exception as exc:
            return {"recorded": recorded,
                    "skipped": [{"commit": None, "reason": str(exc)}]}
        try:
            from .storage.deploy_state import record_receipts
            return record_receipts(graph, commits, candidate, health)
        finally:
            graph.close()

    def _remote_transport(self):
        """The SSH transport for the remote checkout sync, built lazily
        (matching the fly_gate import pattern) so cycles that never deploy
        never touch the remote lane."""
        if self._ssh_transport is None:
            from .runner.remote import SSHTransport
            self._ssh_transport = SSHTransport()
        return self._ssh_transport

    def sync_remote_checkouts(self, commit: str) -> list[dict[str, object]]:
        """Fast-forward every SSH host's checkout to the deployed commit.

        Runs once per deployed cycle, after the deploy is recorded. Each
        SSH host gets a tracked-only status check, a fetch, and a
        fast-forward-only merge over the remote transport; dirty, diverged,
        or unreachable checkouts are parked and recorded, never modified.
        Fly hosts and the local checkout are never contacted, and a
        per-host failure is recorded in its entry rather than failing the
        cycle that already deployed."""
        from .runner.remote import HostConfigError, load_hosts
        try:
            hosts = load_hosts(self.config.state_root)
        except HostConfigError:
            hosts = ()
        entries: list[dict[str, object]] = []
        for host in hosts:
            if host.kind != "ssh":
                continue
            entries.append(
                self._sync_remote_checkout(self._remote_transport(), host,
                                           commit))
        return entries

    def _sync_remote_checkout(self, transport, host,
                              commit: str) -> dict[str, object]:
        from .runner.remote import RemoteError
        entry: dict[str, object] = {
            "host": host.name, "status": "parked", "reason": None,
            "commit": None}
        try:
            dirty = transport.run(host, [
                "git", "-C", host.repository_path,
                "status", "--porcelain", "--untracked-files=no"])
            if dirty["stdout"].strip():
                entry["reason"] = "checkout_dirty"
                return entry
            transport.run(host, [
                "git", "-C", host.repository_path,
                "fetch", "--quiet", "origin"])
            try:
                merge = transport.run(host, [
                    "git", "-C", host.repository_path,
                    "merge", "--ff-only", commit])
            except RemoteError as exc:
                # Only a merge that ran on the host and exited non-zero is
                # a divergence; any other transport code is kept verbatim.
                if exc.code in ("remote.git_rejected",
                                "remote.command_failed"):
                    entry["reason"] = "checkout_diverged"
                    return entry
                raise
            head = transport.run(host, [
                "git", "-C", host.repository_path,
                "rev-parse", "HEAD"])["stdout"].strip()
        except RemoteError as exc:
            entry["reason"] = exc.code
            return entry
        except TimeoutError:
            entry["reason"] = "remote.timeout"
            return entry
        if head != commit:
            # A successful fast-forward-only merge always lands HEAD on the
            # commit; anything else means the verification read disagrees.
            entry["reason"] = "checkout_unverified"
            return entry
        entry["status"] = (
            "current" if "Already up to date." in merge["stdout"]
            else "fast_forwarded")
        entry["commit"] = commit
        return entry

    def _candidate_failure(self, candidate: str) -> dict[str, object] | None:
        failure = self._attestation().get("failed_candidate")
        if failure is None:
            return None
        if (not isinstance(failure, dict)
                or not isinstance(failure.get("commit"), str)
                or not isinstance(failure.get("detail"), str)
                or not isinstance(failure.get("failed_at"), (int, float))):
            raise DeployError("failed-candidate attestation is invalid")
        return failure if failure["commit"] == candidate else None

    def _record_candidate_failure(self, candidate: str,
                                  error: Exception) -> None:
        data = self._attestation()
        failure = {
            "commit": candidate,
            "detail": str(error)[-1000:],
            "failed_at": time.time(),
        }
        # A candidate gets at most ONE flake re-gate ever: if this red is
        # the rerun's own outcome, the marker must survive so the next
        # observe defers instead of rerunning forever.
        prior = data.get("failed_candidate")
        if (isinstance(prior, dict) and prior.get("commit") == candidate
                and isinstance(prior.get("flake_rerun"), dict)):
            failure["flake_rerun"] = prior["flake_rerun"]
        verdict_path = (
            self.config.state_root / "verification-evidence" / "deploy"
            / f"{candidate}.verdict.json"
        )
        try:
            verdict = json.loads(verdict_path.read_text())
        except (OSError, ValueError):
            verdict = None
        if (isinstance(verdict, dict)
                and verdict.get("schema") == "agentos.gate-verdict.v1"
                and verdict.get("passed") is False
                and all(
                    isinstance(verdict.get(key), list)
                    and all(isinstance(item, str) for item in verdict[key])
                    for key in ("failed_modules", "wedged_modules"))):
            failure["failed_modules"] = verdict["failed_modules"]
            failure["wedged_modules"] = verdict["wedged_modules"]
            failure["infrastructure_blockers"] = verdict.get("infrastructure_blockers") or []
        data["failed_candidate"] = failure
        self._write_attestation(data)

    # -- P1.D-lite: one evidence-based re-gate for a bounded red shape --
    # Owner decision #1 answered YES 2026-08-10. A red whose failed modules
    # are provably unrelated to what changed earns ONE re-gate of the
    # IDENTICAL tree. The red verdict is never overridden: deploy happens
    # only if the rerun itself completes green. Anything unmappable fails
    # closed to the old behavior (park until a new commit). A verdict whose
    # failed modules are exactly its non-empty wedged-module set is an
    # infrastructure outcome, not a candidate assertion; it receives the
    # same once-ever identical-tree re-gate without a path-disjointness test.

    #: Fail-closed literal implication map for non-test files. A changed
    #: path implicates the listed gate modules; a path matching NO entry
    #: (and not tests/test_*.py) makes the whole change unmappable and
    #: denies the rerun. Deliberately conservative: source and web changes
    #: are unmappable in v1 — extend via the impact closure later.
    _FLAKE_PATH_IMPLICATIONS = (
        ("tools/slopcheck_baselines.json", ("test_structure_ratchet",)),
        ("AGENTS.md", ("test_posture_consistency", "test_docs_consistency")),
        ("docs/design/ios-proof/", ("test_ios_theme",)),
        ("docs/", ()),
        ("corpus/", ()),
        ("README", ()),
    )

    def _changed_paths(self, previous: str, candidate: str) -> list[str] | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(self.config.repo), "diff", "--name-only",
                 f"{previous}..{candidate}"],
                capture_output=True, text=True, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError):
            return None
        return [line for line in result.stdout.splitlines() if line.strip()]

    @classmethod
    def _implicated_modules(cls, paths: list[str]) -> set[str] | None:
        """Modules a change provably implicates; None = unmappable
        (fail closed, no rerun)."""
        implicated: set[str] = set()
        for path in paths:
            if path.startswith("tests/test_") and path.endswith(".py"):
                implicated.add(Path(path).stem)
                continue
            for prefix, modules in cls._FLAKE_PATH_IMPLICATIONS:
                if path.startswith(prefix):
                    implicated.update(modules)
                    break
            else:
                return None
        return implicated

    def _host_load_deferral(self, candidate: str) -> dict | None:
        """A deferral result while the host is overloaded, else None.

        Bounded per candidate: the first overloaded observation is recorded
        in the attestation and, once HOST_LOAD_DEFER_MAX_SECONDS have passed
        for the same candidate, the gate runs regardless. A host whose load
        cannot be read never defers.
        """
        try:
            load = float(os.getloadavg()[0])
        except (OSError, AttributeError, TypeError, ValueError):
            return None
        cpus = os.cpu_count() or 1
        ceiling = HOST_LOAD_PER_CPU * cpus
        data = self._attestation()
        record = data.get("host_load_deferral")
        if load <= ceiling:
            if record is not None:
                data.pop("host_load_deferral", None)
                self._write_attestation(data)
            return None
        now = time.time()
        if (not isinstance(record, dict) or record.get("commit") != candidate
                or not isinstance(record.get("first_at"), (int, float))):
            record = {"commit": candidate, "first_at": now, "samples": 0}
        record["samples"] = int(record.get("samples") or 0) + 1
        record["last_load_1m"] = round(load, 2)
        record["last_at"] = now
        data["host_load_deferral"] = record
        self._write_attestation(data)
        if now - float(record["first_at"]) >= HOST_LOAD_DEFER_MAX_SECONDS:
            return None
        return {"status": "deferred", "reason": "host_load_above_ceiling",
                "commit": candidate, "load_1m": round(load, 2), "ceiling": ceiling,
                "cpu_count": cpus, "deferred_since": record["first_at"],
                "samples": record["samples"],
                "bound_seconds": HOST_LOAD_DEFER_MAX_SECONDS, "retry": "load_below_ceiling"}

    def _flake_rerun_rescues(self, previous: str, candidate: str,
                             failure: dict) -> list[str] | None:
        """The failed modules this candidate may re-gate once for, or None."""
        failed = failure.get("failed_modules")
        # An outage-only red (2026-11-17: the Mac gate host fell off the
        # tailnet) asserts nothing about the candidate: re-gate it once.
        if failed == [] and _retryable_outage(failure):
            failed = failure["wedged_modules"]
        if not isinstance(failed, list) or not failed:
            return None
        if isinstance(failure.get("flake_rerun"), dict):
            return None  # one rerun per candidate, ever
        wedged = failure.get("wedged_modules")
        if wedged:
            if (not isinstance(wedged, list)
                    or not all(isinstance(item, str) for item in wedged)
                    or set(failed) != set(wedged)):
                return None  # mixed assertion+wedge or malformed evidence
            return sorted(set(wedged))
        changed = self._changed_paths(previous, candidate)
        if changed is None:
            return None
        implicated = self._implicated_modules(changed)
        if implicated is None:
            return None
        if set(failed) & implicated:
            return None
        return sorted(set(failed))

    def _record_flake_rerun(self, candidate: str,
                            rescued: list[str]) -> None:
        """Record the rerun BEFORE it runs: attestation marker (the
        once-ever guard), append-only rescue history (the watchdog's
        3-in-14d paging source), and a graph Receipt."""
        now = time.time()
        data = self._attestation()
        failure = data.get("failed_candidate")
        if isinstance(failure, dict) and failure.get("commit") == candidate:
            failure["flake_rerun"] = {"at": now, "rescued_modules": rescued}
            self._write_attestation(data)
        history_path = self.config.state_root / "flake-rescues.json"
        try:
            history = json.loads(history_path.read_text())
            if not isinstance(history, list):
                history = []
        except (OSError, ValueError):
            history = []
        history.append({"at": now, "candidate": candidate,
                        "rescued_modules": rescued})
        tmp = history_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(history[-200:], indent=1) + "\n")
        os.replace(tmp, history_path)
        try:
            from .storage.runtime import open_graph
            graph = open_graph(self.config.state_root)
            try:
                graph.put_node(
                    "Receipt",
                    {"effect": "gate_flake_rerun", "candidate": candidate,
                     "rescued_modules": rescued, "at": now},
                    {"creator": "agentos"},
                )
            finally:
                graph.close()
        except Exception:
            # The rescue history file already carries the record; a graph
            # hiccup must not park an otherwise-eligible rerun.
            pass

    @contextmanager
    def _activation(self, candidate, wait_seconds):
        """None under the exclusive deploy lock, once every in-flight retry has
        committed and let go of it; the deferral at the bound. The driver's own
        shared hold (deployment_transaction) converts in place for the rest of its tick."""
        held, deferred = _driver_holds.get(str(self.config.transaction_lock)), None
        with ExitStack() as stack:
            with self._timed_phase("retry_wait"):
                try:
                    if held is None:
                        held = stack.enter_context(_flocked(
                            self.config.transaction_lock, fcntl.LOCK_SH, 0.0, BlockingIOError))
                    _flock_within(held, fcntl.LOCK_EX, wait_seconds)
                except BlockingIOError:
                    deferred = {"status": "deferred", "reason": "pipeline_retry_running", "commit": candidate}
            yield deferred

    def _respawn_serve(self, candidate: str) -> dict[str, object]:
        """Heal an unchanged cycle whose port has no listener: spawn a fresh
        serve and prove it. A spawn that stays alive without binding past the
        settling window is reaped by prove (PortlessServeError) and gets
        exactly one replacement spawn, with the kill recorded as the result's
        reason; a second portless timeout fails closed like any other
        unproven respawn instead of looping."""
        with self._activation(candidate, 0.0) as deferred:  # busy: the next tick, as before
            if deferred is not None:
                return deferred
            reason = None
            for final_attempt in (False, True):
                process = self.start_service()
                try:
                    self.prove(process)
                except PortlessServeError as exc:
                    # prove already terminated the portless process group.
                    if final_attempt:
                        raise DeployError(f"serve respawn failed: {exc}") from exc
                    reason = str(exc)
                    continue
                except Exception as exc:
                    try:
                        self.terminate_candidate(process)
                    except Exception as terminate_exc:
                        raise DeployError(
                            "serve respawn failed and the candidate could "
                            f"not be reaped: {terminate_exc}: {exc}") from exc
                    raise DeployError(f"serve respawn failed: {exc}") from exc
                result = {"status": "respawned", "commit": candidate,
                          "checkout": str(self.config.repo),
                          "pid": process.pid}
                if reason is not None:
                    result["reason"] = reason
                return result

    @staticmethod
    def _deployed_result(facts, gate_receipt, fast_path, drain, deploy_receipts,
                         remote_checkouts) -> dict[str, object]:
        """A deployed cycle: the target's facts, then the shared release record."""
        gate_result = (
            gate_receipt.get("result")
            if isinstance(gate_receipt, dict) else {"passed": True}
        )
        return {"status": "deployed", **facts,
                "workflow_mode": selected_mode(
                    policy_mod.workflow_mode(), fast_path=fast_path),
                "gate": gate_result, "deploy_receipts": deploy_receipts,
                "remote_checkouts": remote_checkouts,
                **({"drain_overrun": drain["overrun"]}
                   if drain.get("overrun") else {})}

    def _deploy_target(self) -> str:
        """deploy.target from this driver's own state root, never ambient."""
        return policy_mod.PolicyStore(policy_mod.policy_path(
            self.config.state_root)).get_enum("deploy.target")

    def _fly_core_release(self) -> dict[str, object]:
        """The Fly core's last successful release; empty before the first."""
        release = self._attestation().get("fly_core")
        if release is None:
            return {}
        if (not isinstance(release, dict)
                or not re.fullmatch(r"[0-9a-f]{40}", str(release.get("deployed_commit")))
                or not _IMAGE_DIGEST.fullmatch(str(release.get("image_digest")))
                or not isinstance(release.get("machine_id"), str)):
            raise DeployError("fly-core deployment attestation is invalid")
        return release

    def _release_fly_core(self, previous, candidate, released, gate_receipt, fast_path):
        """Release the gated candidate to the one existing Fly core Machine.

        Runs after the gate and checkout revalidation. The image is built
        from a clean snapshot of exactly the gated commit; the Machine
        changes only when no delivery is mid-call (delivery_deferral); success is recorded only after tailnet readiness and an
        observation that the Machine runs the requested digest. Any failure
        once the Machine may have changed restores its previous image and
        configuration on the same Machine and volume.
        """
        token = self._fly_core_token()
        stage, tree = self._fly_core_snapshot(candidate)
        try:
            settings = self._fly_core_settings(stage)
            machine = self._fly_core_machine(token, settings["app"])
            digest, image = self._fly_core_image(stage, candidate, tree, settings, token)
            # The build and push are long: a delivery that started meanwhile
            # must not be cut by the restart.
            with self._timed_phase("drain_wait"):
                deferred = delivery_deferral(self.config.state_root, candidate)
            if deferred is not None:
                return deferred
            try:
                with self._timed_phase("activation"):
                    self._fly_core_run(
                        ["fly", "deploy", "--config", FLY_CORE_CONFIG, "--app", settings["app"],
                         "--image", image, "--strategy", "immediate", "--ha=false", "--yes"],
                        step="machine_update", token=token, cwd=stage)
                    health = self._fly_core_ready(settings["readiness_url"], candidate, tree)
                    self._fly_core_confirm(token, settings["app"], machine, digest)
                health.update(target=FLY_CORE_TARGET, image_digest=digest,
                              machine_id=machine["id"])
                self._record_fly_core({
                    "deployed_commit": candidate, "image_digest": digest, "image": image,
                    "machine_id": machine["id"], "volume": machine["volume"],
                    "proved_at": time.time()})
                self.discard_candidate_stage(candidate)
                deploy_receipts = self.record_deploy_receipts(
                    released.get("deployed_commit") or previous, candidate, health)
                remote_checkouts = self.sync_remote_checkouts(candidate)
                return self._deployed_result(
                    {"target": FLY_CORE_TARGET, "commit": candidate, "image_digest": digest,
                     "machine_id": machine["id"], "volume": machine["volume"]},
                    gate_receipt, fast_path, {"drained": True}, deploy_receipts,
                    remote_checkouts)
            except Exception as exc:
                raise self._fly_core_rollback(token, settings, machine, released, exc) from exc
        finally:
            self._reclaim_worktree(stage, added=True)

    def _fly_core_token(self) -> str:
        try:
            token = self.config.fly_api_token_file.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if not token:
            raise DeployError("fly-core release token is unavailable")
        return token

    def _fly_core_run(self, argv, *, step, token=None, cwd=None):
        """One release subprocess; diagnostics are closed-set, never output.

        Only a `fly` child receives the token, and only in its environment:
        never an argv, a docker or gate child, a file, or an error message.
        """
        env = {name: value for name, value in os.environ.items()
               if not name.startswith("AGENTOS_") and name != "FLY_API_TOKEN"}
        if token is not None:
            env.update(FLY_API_TOKEN=token, FLY_NO_UPDATE_CHECK="1")
        try:
            completed = self._run(
                argv, cwd=str(cwd or self.config.state_root), text=True,
                capture_output=True, check=False, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError(
                f"fly-core {step} could not run: {type(exc).__name__}") from None
        if completed.returncode != 0:
            raise DeployError(f"fly-core {step} exited {completed.returncode}")
        return completed

    def _fly_core_snapshot(self, candidate: str) -> tuple[Path, str]:
        """A clean detached worktree of exactly the gated candidate."""
        parent = self.config.state_root / "deploy-candidates"
        parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=f"{candidate[:12]}-", dir=parent))
        stage.rmdir()
        added = False
        try:
            self.git("worktree", "add", "--quiet", "--detach", str(stage), candidate)
            added = True
            self._require_clean_snapshot(stage, candidate)
            return stage, self._output("show", "-s", "--format=%T", "HEAD", cwd=stage)
        except BaseException:
            self._reclaim_worktree(stage, added=added)
            raise

    def _require_clean_snapshot(self, stage: Path, candidate: str) -> None:
        if (self._output("rev-parse", "HEAD", cwd=stage) != candidate
                or self._output("status", "--porcelain", "--untracked-files=all",
                                "--ignored=matching", cwd=stage)):
            raise DeployError("fly-core build snapshot is not the clean candidate")

    @staticmethod
    def _fly_core_settings(stage: Path) -> dict[str, str]:
        """The candidate's own Fly configuration: app, Dockerfile, readiness."""
        try:
            config = tomllib.loads((stage / FLY_CORE_CONFIG).read_text(encoding="utf-8"))
            app, dockerfile = config["app"], config["build"]["dockerfile"]
            url = config["env"]["AGENTOS_PUBLIC_URL"]
        except (OSError, ValueError, KeyError, TypeError):
            raise DeployError("fly-core configuration is unreadable") from None
        if (app != FLY_CORE_APP or not isinstance(dockerfile, str)
                or Path(dockerfile).is_absolute() or ".." in Path(dockerfile).parts
                or not isinstance(url, str) or not url.startswith("https://")):
            raise DeployError("fly-core configuration is invalid")
        return {"app": app, "dockerfile": dockerfile,
                "readiness_url": url.rstrip("/") + "/api/v1/readiness"}

    def _fly_core_machines(self, token: str, app: str) -> list[dict]:
        listed = self._fly_core_run(["fly", "machines", "list", "--app", app, "--json"],
                                    step="machine_inventory", token=token)
        try:
            machines = json.loads(listed.stdout)
        except (TypeError, ValueError):
            machines = None
        if not isinstance(machines, list) or not all(isinstance(item, dict) for item in machines):
            raise DeployError("fly-core Machine inventory is unreadable")
        return [self._fly_core_facts(item) for item in machines]

    @staticmethod
    def _fly_core_facts(machine: dict) -> dict[str, object]:
        reference = machine.get("image_ref")
        reference = reference if isinstance(reference, dict) else {}
        config = machine.get("config")
        config = config if isinstance(config, dict) else {}
        mounts = config.get("mounts") if isinstance(config.get("mounts"), list) else []
        digest = reference.get("digest")
        known = (isinstance(digest, str) and _IMAGE_DIGEST.fullmatch(digest)
                 and all(isinstance(reference.get(key), str) and reference[key]
                         for key in ("registry", "repository")))
        volume = mounts[0].get("volume") if len(mounts) == 1 and isinstance(mounts[0], dict) else None
        return {"id": machine.get("id"), "state": machine.get("state"),
                "digest": digest if known else None,
                "image": f"{reference['registry']}/{reference['repository']}@{digest}"
                if known else None,
                "volume": volume if isinstance(volume, str) and volume else None,
                "config": config}

    def _fly_core_machine(self, token: str, app: str) -> dict[str, object]:
        """The one Machine to update, with everything a rollback needs."""
        machines = self._fly_core_machines(token, app)
        if len(machines) != 1:
            raise DeployError(
                f"fly-core activation refused: {len(machines)} Machines, expected exactly one")
        machine = machines[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(machine["id"])):
            raise DeployError("fly-core activation refused: Machine id is unknown")
        if machine["image"] is None:
            raise DeployError("fly-core activation refused: rollback image digest is unknown")
        if machine["volume"] is None:
            raise DeployError("fly-core activation refused: Machine volume is unknown")
        # Persisted before activation, so the restore stays possible by hand
        # even if this driver dies mid-release. Machine secrets are app-level
        # and never part of this configuration.
        path = self.config.state_root / "fly-core-rollback-config.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(
            {**machine["config"], "image": machine["image"]}, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, path)
        return {**machine, "rollback_config": path}

    def _fly_core_image(self, stage, candidate, tree, settings, token):
        """Build and push the snapshot; return its immutable digest and ref."""
        repository = f"registry.fly.io/{settings['app']}"
        metadata = self.config.state_root / f"fly-core-build-metadata-{candidate}.json"
        metadata.unlink(missing_ok=True)
        self._fly_core_run(["fly", "auth", "docker"], step="registry_login", token=token)
        with self._timed_phase("image_build_push"):
            self._fly_core_run(
                ["docker", "buildx", "build", "--platform", "linux/amd64",
                 "--provenance=false", "--file", settings["dockerfile"],
                 "--build-arg", f"AGENTOS_BUILD_COMMIT={candidate}",
                 "--build-arg", f"AGENTOS_BUILD_TREE={tree}",
                 "--label", f"{FLY_CORE_REVISION_LABEL}={candidate}",
                 "--tag", f"{repository}:deploy-{candidate[:12]}",
                 "--metadata-file", str(metadata), "--push", "."],
                step="image_build", cwd=stage)
        self._require_clean_snapshot(stage, candidate)
        try:
            digest = json.loads(metadata.read_text(encoding="utf-8"))["containerimage.digest"]
        except (OSError, ValueError, KeyError, TypeError):
            digest = None
        if not isinstance(digest, str) or not _IMAGE_DIGEST.fullmatch(digest):
            raise DeployError("fly-core image digest is unavailable")
        image = f"{repository}@{digest}"
        inspected = self._fly_core_run(
            ["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"],
            step="image_inspect")
        try:
            revision = json.loads(inspected.stdout)["config"]["Labels"][FLY_CORE_REVISION_LABEL]
        except (TypeError, ValueError, KeyError):
            revision = None
        if revision != candidate:
            raise DeployError("fly-core image does not identify the candidate commit")
        return digest, image

    def _fly_core_ready(self, url, commit=None, tree=None) -> dict[str, object]:
        """Poll tailnet readiness until it attests ``commit`` or the deadline."""
        deadline = self._monotonic() + FLY_CORE_READINESS_TIMEOUT_SECONDS
        last = "no readiness observation"
        while True:
            try:
                with self._opener(url, timeout=10) as response:
                    readiness = json.load(response)
                build = readiness.get("build") or {}
                if readiness.get("status") == "ready" and (commit is None or (
                        build.get("commit") == commit and build.get("exact") is True
                        and tree in (None, build.get("tree")))):
                    return {"commit": build.get("commit"), "tree": build.get("tree"),
                            "status": "ready", "observed_at": time.time()}
                last = "readiness did not attest the expected build"
            except Exception as exc:  # transient tailnet and startup failures
                last = type(exc).__name__
            if self._monotonic() >= deadline:
                raise DeployError(f"fly-core readiness failed: {last}")
            self._sleep(FLY_CORE_READINESS_POLL_SECONDS)

    def _fly_core_confirm(self, token, app, machine, digest) -> None:
        current = self._fly_core_machines(token, app)
        if (len(current) != 1 or current[0]["id"] != machine["id"]
                or current[0]["digest"] != digest or current[0]["volume"] != machine["volume"]
                or current[0]["state"] != "started"):
            raise DeployError("fly-core Machine does not run the requested image on its volume")

    def _record_fly_core(self, release: dict[str, object]) -> None:
        """Atomically replace the fly_core section; jammy's fields stay."""
        data = self._attestation()
        data["fly_core"] = release
        failure = data.get("failed_candidate")
        if isinstance(failure, dict) and failure.get("commit") == release["deployed_commit"]:
            data.pop("failed_candidate")
        self._write_attestation(data)

    def _fly_core_rollback(self, token, settings, machine, released, cause) -> DeployError:
        """Restore the previous image and configuration on the same Machine."""
        try:
            self._fly_core_run(
                ["fly", "machine", "update", str(machine["id"]), "--app", settings["app"],
                 "--machine-config", str(machine["rollback_config"]), "--yes"],
                step="rollback", token=token)
            restored = (released.get("deployed_commit")
                        if released.get("image_digest") == machine["digest"] else None)
            self._fly_core_ready(settings["readiness_url"], restored)
            self._fly_core_confirm(token, settings["app"], machine, machine["digest"])
            status, detail = "restored", f"rollback restored {machine['image']}"
        except Exception as exc:
            status, detail = "failed", f"rollback failed: {exc}"
        error = DeployError(
            f"fly-core deployment failed; {detail}: {cause}".replace(token, "[REDACTED]"))
        error.fly_core_rollback = {"status": status, "machine_id": machine["id"],
                                   "image_digest": machine["digest"]}
        return error


    def observe(self) -> dict[str, object]:
        self._deployment_timing = None
        outcome, timing = "failed", None
        try:
            fly_core = self._deploy_target() == FLY_CORE_TARGET
            # The Fly core never touches this host's serve: no stop, restart,
            # or heal of it, whatever the cycle's outcome.
            result = self._observe(fly_core=True) if fly_core else self._observe()
            if (not fly_core and result.get("status") == "deferred"
                    and self.port_owner() is None):
                # A deferred candidate leaves the proven checkout in place, so a
                # dead serve must be healed on it now: otherwise a pending
                # commit keeps the service down until the deferral clears, and
                # a VERIFYING mission stranded by the dead serve never clears
                # it (2026-10-09 outage, 30 minutes).
                result["serve_respawn"] = self._respawn_serve(self.validate_checkout())
            outcome = str(result.get("reason") or result["status"])
            if self._deployment_timing is not None:
                # _observe has left the entire rollback region, including
                # record(), stage removal and receipt bookkeeping. A probe
                # alone cannot latch success if any of that work rolls back.
                self._deployment_timing.finish(healthy=result["status"] == "deployed")
                timing = self._deployment_timing.snapshot(outcome)
                result["deployment_timing"] = timing
            return result
        except BaseException as exc:
            if self._deployment_timing is not None:
                self._deployment_timing.finish()
                timing = self._deployment_timing.snapshot(outcome)
                if isinstance(exc, DeployError):
                    exc.deployment_timing = timing
            # Arbitrary exceptions (including immutable foreign exceptions)
            # retain their original type and cause. The sidecar retains timing.
            raise
        finally:
            if timing is not None:
                self._retain_timing(timing)
            self._deployment_timing = None

    def _release_interval_deferral(self, candidate: str, released: dict) -> dict | None:
        """Hold a new candidate while the last release is younger than the
        policy window. Only the Fly core batches (agentos/core_release.py)."""
        return None

    def _planning_deferral(self, previous, candidate, fly_core, phase):
        """Hold this host's release while a planning job runs on it.

        Unbounded: a wedged serve holding jobs in status running blocked the
        very deploy/respawn that would have reconciled them (2026-07-30
        deadlock, broken by hand twice). A restart is SAFE for planning jobs
        by design: JobQueue.reconcile() marks running jobs
        planning.interrupted_restart and their claimed ideas re-queue. The
        Fly core never holds: it re-attaches to the turn on its worker.
        """
        active = 0 if fly_core else self.active_planning_jobs()
        if not active:
            return None
        if self.validate_checkout() != previous:
            raise DeployError(f"deployment checkout changed {phase} candidate gate")
        detail = {"jobs": self.planning_job_detail()} if phase == "before" else {}
        return {"status": "deferred", "reason": "planning_jobs_active",
                "active_jobs": active, **detail, "commit": candidate}

    def _unchanged_fly_reconciliation(self):
        """Settle a pending gate hold even when there is nothing to release."""
        if not self._fly_gate_hold().get("pending"):
            return {}
        try:
            with deployment_transaction(self.config, gate=True):
                prior, blockers = self._reconcile_fly_blockers()
        except FlyGateUnavailable as exc:
            return {"fly_reconciliation": {"status": "busy", "detail": str(exc)}}
        return {"fly_reconciliation": {
            "status": "pending" if blockers else "cleared",
            "blocked_candidate": prior.get("commit"), "infrastructure_blockers": blockers}}

    def _accepted_floor_drops(self, candidate: str) -> list[str]:
        """Only state-root acceptance bound to this exact commit can waive drops."""
        try:
            acceptance = json.loads((self.config.state_root /
                                     "assurance-floor-acceptance.json").read_text())
        except (OSError, ValueError):
            return []
        if not isinstance(acceptance, dict) or acceptance.get("commit") != candidate:
            return []
        classes = acceptance.get("classes")
        return classes if isinstance(classes, list) and all(isinstance(c, str) for c in classes) else []

    def _assurance_floor(self, previous: str, candidate: str) -> tuple[dict, dict | None]:
        """Hold a floor regression without recording a failed candidate gate."""
        try:
            report = assurance_suite.check_floor(
                self.config.repo, previous, candidate_commit=candidate,
                accept_floor_drops=self._accepted_floor_drops(candidate))
        except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            return {}, {"status": "deferred", "reason": "assurance_floor_unreadable",
                        "commit": candidate, "detail": str(detail).strip()}
        if report["ok"]:
            return report, None
        return report, {"status": "deferred", "reason": "assurance_floor_lowered",
                        "commit": candidate, "floor_drops": report["baseline"]["floor_drops"],
                        "assurance": report}

    def _release_candidate(self, tip: str) -> str:
        """The commit this cycle releases; the tip of main unless a target pins one."""
        return tip

    def _fly_reconciliation_deferral(self, candidate: str) -> dict | None:
        """Settle gate leftovers under the gate lock, waiting for a running gate."""
        held = ExitStack()
        try:
            held.enter_context(deployment_transaction(
                self.config, gate=True, wait_seconds=self.gate_lock_wait_seconds))
        except FlyGateUnavailable:
            if not self.gate_lock_wait_seconds:
                raise
            return {"status": "deferred", "reason": "merge_gate_running", "commit": candidate}
        with held:
            prior, blockers = self._reconcile_fly_blockers()
        if blockers:
            return {"status": "deferred", "reason": "fly_reconciliation_required",
                    "commit": candidate, "blocked_candidate": prior.get("commit"),
                    "infrastructure_blockers": blockers, "retry": "reconcile_fly_resources"}
        return None

    def _observe(self, *, fly_core: bool = False) -> dict[str, object]:
        previous = self.validate_checkout()
        candidate = self._release_candidate(self.fetch_candidate())
        # Each target compares against what IT runs: this checkout's commit
        # says nothing about which commit the Fly Machine serves.
        released = self._fly_core_release() if fly_core else None
        if candidate == (released.get("deployed_commit") if fly_core else previous):
            if self.validate_checkout() != previous:
                raise DeployError(
                    "deployment checkout changed after candidate fetch")
            self.discard_candidate_stage(candidate)
            if fly_core:
                return {"status": "unchanged", "target": FLY_CORE_TARGET,
                        "commit": candidate, "image_digest": released["image_digest"],
                        "machine_id": released["machine_id"], **self._unchanged_fly_reconciliation()}
            if self.port_owner() is None:
                # The deployed commit is current but nothing owns the service
                # port: the serve process died or lost its listener. An
                # unchanged cycle must heal this, or the pipeline stays down
                # until an unrelated commit lands (2026-07-28 outage).
                return self._respawn_serve(candidate)
            return {"status": "unchanged", "commit": candidate,
                    "checkout": str(self.config.repo), **self._unchanged_fly_reconciliation()}
        if fly_core:
            waiting = self._release_interval_deferral(candidate, released)
            if waiting is not None:
                return waiting
        assurance, deferred = self._assurance_floor(
            (released.get("deployed_commit") or previous) if fly_core else previous, candidate)
        if deferred is not None:
            return deferred
        deferred = self._fly_reconciliation_deferral(candidate)
        if deferred is not None:
            return deferred
        failure = self._candidate_failure(candidate)
        rescued = None
        if failure is not None:
            rescued = self._flake_rerun_rescues(previous, candidate, failure)
            if rescued is None:
                result = {
                    "status": "deferred",
                    "reason": "candidate_gate_failed",
                    "commit": candidate,
                    "failed_at": failure["failed_at"],
                    "detail": failure["detail"],
                    "retry": "new_commit",
                }
                if isinstance(failure.get("failed_modules"), list):
                    result["failed_modules"] = failure["failed_modules"]
                if isinstance(failure.get("flake_rerun"), dict):
                    result["flake_rerun"] = failure["flake_rerun"]
                return result
        overloaded = self._host_load_deferral(candidate)
        if overloaded is not None:
            return overloaded
        if failure is not None:
            # Reserve the identical-tree rerun. Consume it only immediately
            # before invoking release tests, after preparation and admission.
            self._pending_flake_rerun = (candidate, rescued)
        deferred = self._planning_deferral(previous, candidate, fly_core, "before")
        if deferred is not None:
            return deferred
        free_bytes = shutil.disk_usage(self.config.state_root).free
        if free_bytes < DISK_FLOOR_BYTES:
            # Not bound to the candidate: it retries as soon as space returns.
            return {"status": "deferred", "reason": "disk_space_below_floor",
                    "commit": candidate, "free_bytes": free_bytes,
                    "floor_bytes": DISK_FLOOR_BYTES, "retry": "free_space"}
        self._deployment_timing = DeploymentTiming(candidate, self._monotonic)
        fast_path = policy_mod.fast_path_enabled()
        # Review policy does not select release tests. Every candidate needs
        # product smoke and its focused obligations, or matching cached proof.
        gate_receipt = self._cached_gate_receipt(candidate)
        self._deployment_timing.reused = gate_receipt is not None
        if gate_receipt is None:
            try:
                gate_receipt = self.gate_candidate(candidate)
            except FlyGateUnavailable as exc:
                return {"status": "deferred", "reason": "fly_gate_unavailable",
                        "commit": candidate, "detail": str(exc),
                        "retry": "infrastructure_recovery"}
            except FlyGateReconciliationRequired as exc:
                return {"status": "deferred", "reason": "fly_reconciliation_required",
                        "commit": candidate, "detail": str(exc), "retry": "reconcile_fly_resources"}
            except DeployError as exc:
                self._record_candidate_failure(candidate, exc)
                raise
        # Production gate_candidate returns a proof consumed here. Test
        # subclasses may override the whole gate, but the real method can
        # never silently return a receipt for another candidate.
        if (type(self).gate_candidate is Deployer.gate_candidate
                and ((gate_receipt.get("binding") or {}).get("head_commit")
                     != candidate
                     or (gate_receipt.get("result") or {}).get("passed")
                     is not True)):
            raise DeployError("candidate gate receipt does not bind candidate")
        gate_receipt = {**(gate_receipt or {}),
                        "result": {**((gate_receipt or {}).get("result") or {"passed": True}),
                                   "assurance": assurance}}
        # Close the race where work becomes active during the release proof.
        deferred = self._planning_deferral(previous, candidate, fly_core, "during")
        if deferred is not None:
            return deferred
        # Revalidate immediately before changing the machine-owned checkout.
        if self.validate_checkout() != previous:
            raise DeployError("deployment checkout changed during candidate gate")
        if fly_core:
            # Work on the Fly workers survives the core's restart: the release
            # waits only for a delivery, right before it (delivery_deferral).
            return self._release_fly_core(
                previous, candidate, released, gate_receipt, fast_path)
        # Retries ran beside the gate; the restart waits for each to commit.
        with self._activation(candidate, ACTIVATION_LOCK_WAIT_SECONDS) as deferred:
            if deferred is not None:
                return deferred
            # A restart mid-run orphans supervisors (interrupted_restart /
            # supervisor_lost — infra RECOVERY). RUNNING missions are
            # restart-safe by design (M1), so this only ever waits on a
            # synchronous VERIFYING/REVIEWING pipeline — bounded, and reported
            # rather than force-killed if the bound elapses.
            with self._timed_phase("drain_wait"):
                drain = await_verifying_reviewing_drain(
                    self.config.state_root,
                    timeout_seconds=VERIFYING_REVIEWING_DRAIN_TIMEOUT_SECONDS)
            if not drain["drained"]:
                return drain_deferral(drain, candidate)
            old_owner = self.port_owner()
            env = self.service_environment()  # fail before stopping a proven server
            del env
            # Migrate last, so the old serve runs on the newer schema only
            # across the final drain check below. A failed migration defers.
            migration = self.migrate_candidate_schema(candidate)
            if migration is not None:
                return migration
            # Nothing fallible remains before stop_owner. Re-observe both the
            # worker heartbeat and durable mission projection here so work that
            # entered VERIFYING/REVIEWING after the bounded drain cannot be cut.
            with self._timed_phase("drain_wait"):
                drain = await_verifying_reviewing_drain(
                    self.config.state_root, timeout_seconds=0.0)
            if not drain["drained"]:
                return drain_deferral(drain, candidate)
            process = None
            try:
                with self._timed_phase("activation"):
                    self.stop_owner(old_owner)
                    self.git("reset", "--hard", candidate)
                    if self._output("rev-parse", "HEAD") != candidate:
                        raise DeployError("candidate reset did not activate exact commit")
                    process = self.start_service()
                    health = self.prove(process)
                self.record(candidate)
                self.discard_candidate_stage(candidate)
                deploy_receipts = self.record_deploy_receipts(
                    previous, candidate, health)
                remote_checkouts = self.sync_remote_checkouts(candidate)
                return self._deployed_result(
                    {"commit": candidate, "checkout": str(self.config.repo), "pid": process.pid},
                    gate_receipt, fast_path, drain, deploy_receipts, remote_checkouts)
            except Exception as exc:
                termination_error = None
                if process is not None:
                    try:
                        self.terminate_candidate(process)
                    except Exception as terminate_exc:
                        termination_error = terminate_exc
                if termination_error is not None:
                    raise DeployError(
                        "deployment failed; candidate could not be reaped, so "
                        f"checkout rollback was refused: {termination_error}: "
                        f"{exc}") from exc
                try:
                    # Only the dedicated machine-owned checkout is mutated.
                    self.git("reset", "--hard", previous)
                    restored = self._output("rev-parse", "HEAD")
                    if restored != previous:
                        raise DeployError(
                            f"rollback restored {restored}, expected {previous}")
                    if self._output(
                            "status", "--porcelain", "--untracked-files=all",
                            "--ignored=matching"):
                        raise DeployError("rollback checkout is not clean")
                    from .storage.deploy_state import require_native_release
                    require_native_release(self, previous)
                    rollback = self.start_service()
                    self.prove(rollback)
                    rollback_detail = f"rollback restored {previous}"
                except Exception as rollback_exc:
                    rollback_detail = f"rollback failed: {rollback_exc}"
                raise DeployError(
                    f"deployment failed; {rollback_detail}: {exc}") from exc


def prospective_merge_authority(
    *, verification: object, base_branch: str, grant: object, remote: object,
) -> bool:
    """Whether this delivery has the exact authority this merge lane needs."""
    argv = verification.get("argv") if isinstance(verification, dict) else None
    return (
        base_branch == "main"
        and isinstance(verification, dict)
        and bool(verification.get("source"))
        and isinstance(argv, list)
        and len(argv) in {2, 3}
        and Path(str(argv[0])).name in {"python", "python3"}
        and argv[1:] in (["tools/test_gate.py"], ["tools/release_gate.py", "--focused"])
        and grant is not None
        and hasattr(remote, "prospective_deploy_gate")
        and hasattr(remote, "push_gated_main")
    )


def reconciled_delivery_record(graph, run_id: str, record):
    reconciliation = next((node for node in graph.nodes_of_type(
        "Receipt", limit=200)
        if node.payload.get("effect") == "merge_reconciliation"
        and node.payload.get("run") == run_id
        and node.payload.get("push") == "ok"
        and node.payload.get("reconciled_head")), None)
    if reconciliation is None:
        return record
    return record.__class__(
        number=record.number, url=record.url, repository=record.repository,
        base_branch=record.base_branch, head_branch=record.head_branch,
        head_commit=str(reconciliation.payload["reconciled_head"]),
        is_draft=record.is_draft)


def gate_newest_main(remote, record, inputs, *, gate_once, prove, settled):
    """Gate one composition, and gate it once more if main moved meanwhile.

    The full gate takes minutes, so main can move before it ends
    (``stale_inputs``). That used to spend the grant path's one delivery
    attempt and leave the Build waiting for a re-arm (PR #1334,
    2026-10-30). A fresh gate on the newest main is more proof, not less,
    so it runs at once; a second move still blocks. ``settled`` returns a
    result when the pull request closed during the first gate, and that
    result stands instead. Returns ``(gate, proof, settled)``.
    """
    gate = gate_once(inputs)
    proof = prove(gate, 1)
    if gate.get("disposition") != "stale_inputs":
        return gate, proof, None
    outcome = settled()
    if outcome is not None:
        return gate, proof, outcome
    gate = gate_once(remote.resolve_merge_inputs(record))
    return gate, prove(gate, 2), None


def merge_grant_delivery(
    service, *, mission_id: str, run, mission, pr, record, remote, allocation,
    delegated_by: str, automatic: bool, composition_kwargs: dict | None = None,
) -> dict:
    """Gate and lease-land one grant-covered delivery's prospective commit."""
    def delivery_failure(exc: Exception, gate: dict | None = None) -> dict:
        deferred = service.delivery._defer_github(
            mission_id, run, exc,
            stage="automatic_merge" if automatic else "operator_merge",
            delegated_by=delegated_by)
        if deferred is not None:
            return {"merged": False,
                    "reason": "github.graphql_quota_exhausted",
                    "blocker": "github_quota", **deferred}
        result = {
            "merged": False,
            "reason": getattr(exc, "code", type(exc).__name__),
            "blocker": "composition_delivery_error",
            "detail": str(exc)[:1000],
        }
        if gate is not None:
            result["evidence"] = gate
        return service._record_merge_blockage(
            mission_id, run, pr, record, result, delegated_by,
            create_receipt=gate is None)

    guarded = guarded_mode(str(service._recorded_lane(
        mission_id, payload=mission.payload)["workflow_mode"]))
    if guarded and service._approved_review_head(run.id) != record.head_commit:
        return service._record_merge_blockage(
            mission_id, run, pr, record,
            {"merged": False, "reason": "review_required",
             "blocker": "composition_gate",
             "evidence": {"disposition": "review_required",
                          "candidate": record.head_commit}},
            delegated_by)
    try:
        inputs = remote.resolve_merge_inputs(record)
    except Exception as exc:
        return delivery_failure(exc)
    prior = service._prior_blocked_composition(run, pr, inputs)
    if prior is not None:
        return {"merged": False, "reason": "composition_gate_already_blocked",
                "blocker": "composition_gate", "evidence": dict(prior.payload)}
    deployer = Deployer(DeployConfig(
        repo=Path(allocation.repository_root), python=Path(sys.executable),
        state_root=service.state_root, remote="origin", branch="main"))
    from .host_proof import gate_modules
    extra = gate_modules(mission.payload)
    gate, gate_receipt, settled = gate_newest_main(
        remote, record, inputs,
        gate_once=lambda current: remote.prospective_deploy_gate(
            record, base=current["base"], candidate=current["candidate"],
            gate_candidate=lambda commit: deployer.evaluate_candidate_gate(
                commit, **({"extra_modules": extra} if extra else {})),
            **(composition_kwargs or {})),
        prove=lambda gate, attempt: service._record_prospective_merge_gate(
            run, pr, {"effect": "prospective_merge_gate", "run": run.id,
                      "url": record.url, "delegated_by": delegated_by,
                      "attempt": attempt, **gate}),
        settled=lambda: service._closed_pull_request_short_circuit(
            mission_id, run, pr, record, remote, delegated_by=delegated_by,
            stage="automatic_merge" if automatic else "operator_merge"))
    if settled is not None:
        return settled
    if gate.get("disposition") != "green":
        service._bump_counter("prospective_merge_gate_not_green")
        from .main_red import start_triage
        start_triage(service, gate, run_id=run.id, repository_root=allocation.repository_root)
        return service._record_merge_blockage(
            mission_id, run, pr, record,
            {"merged": False, "reason": gate.get("disposition"),
             "blocker": "composition_gate", "evidence": gate},
            delegated_by, create_receipt=False)
    slug = mission.payload["repository"].get("slug")
    grant = service.merge_grants.automatic(slug)
    if grant is None:
        return service._record_merge_blockage(
            mission_id, run, pr, record,
            {"merged": False, "reason": "merge_grant_stale",
             "blocker": "composition_delivery_error", "evidence": gate},
            delegated_by, create_receipt=False)
    delegated_by = service.merge_grants.attribution(grant)
    try:
        from .runner.deliver import brokered_push_gated_main
        _, result = brokered_push_gated_main(
            remote, record, gate, broker=service.access_broker,
            workspace=getattr(remote, "repository_root", allocation.worktree_path),
            mission_id=mission_id, run_id=run.id,
            merge_grants=service.merge_grants, merge_grant=grant)
    except Exception as exc:
        return delivery_failure(exc, gate)
    receipt = service.graph.put_node(
        "Receipt",
        {"effect": "merge", "run": run.id, "sha": result.get("sha"),
         "url": record.url, "delegated_by": delegated_by,
         "composition_gate_receipt": gate_receipt.id,
         "composition_gate": dict(gate_receipt.payload)},
        {"creator": "agentos"})
    service.graph.put_edge(receipt.id, pr.id, "receipt_of")
    service._event(run.id, "delivery.merged",
                   {"sha": result.get("sha"), "delegated_by": delegated_by})
    service._finalize_merged(mission_id)
    return result


#: How long a merge's composition gate waits for the candidate-gate lock.
#: The core's own candidate gate holds it for five to nine minutes, and a
#: merge that met it failed at once as operational_failure and spent one of
#: its three re-arms (2026-10-27, PR #1300 twice). The deploy tick keeps its
#: immediate refusal: it defers to the next minute instead. On 2026-11-01,
#: PR #1417 failed after 303.8 s while #1416's candidate gate held the lock.
#: The resulting 660-second bound still expired for PR #1430 at 21:35 on
#: 2026-11-01: the b42df315 release gate held the lock from 21:23 to 21:36
#: (13 minutes), costing roughly 25 minutes through failure and re-arm.
#: Allow 45 minutes to outlast every release gate measured so far, with
#: margin for slower runs while keeping the wait bounded.
MERGE_GATE_LOCK_WAIT_SECONDS = 2700.0
GATE_LOCK_POLL_SECONDS = 1.0


def _flock_within(descriptor: int, operation: int, wait_seconds: float) -> None:
    """Take the lock now, or keep trying until ``wait_seconds`` have passed."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(GATE_LOCK_POLL_SECONDS)


@contextmanager
def _flocked(path: Path, operation: int, wait_seconds: float, refusal):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            _flock_within(descriptor, operation, wait_seconds)
        except BlockingIOError as exc:
            raise refusal() from exc
        yield descriptor
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


#: Held shared by each merge from its gate through its push, and taken
#: exclusive by the core release before it restarts the core. The gate lock
#: alone left a gap: a release waiting on it took it the moment a merge gate
#: passed and restarted the core before the merge pushed (PR 1917, twice on
#: 2026-11-22). Both sides take this lock before the gate lock, so they never
#: wait on each other in opposite orders.
MERGE_HANDOFF_LOCK_NAME = "merge-handoff.lock"


@contextmanager
def merge_handoff(state_root, *, exclusive=False, wait_seconds: float = 0.0):
    root = Path(state_root)
    root.mkdir(parents=True, exist_ok=True)

    def busy():
        return FlyGateUnavailable("a merge is between its gate and its push"
                                  if exclusive else "a core release is handing off")
    with _flocked(root / MERGE_HANDOFF_LOCK_NAME, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH,
                  wait_seconds, busy) as held:
        yield held


@contextmanager
def deployment_transaction(config: DeployConfig, *, gate=False, shared=False,
                           wait_seconds: float = 0.0):
    """Retries (shared) and the release driver share the deploy lock; the driver
    holds it exclusively only to change the running core (Deployer._activation)."""
    config.state_root.mkdir(parents=True, exist_ok=True)

    def busy():
        if shared:
            from .errors import ServiceError
            return ServiceError("retry_pipeline.core_release_pending")
        return (FlyGateUnavailable if gate else DeployError)(
            "another continuous-deploy transaction owns the deploy lock")
    driver = not (gate or shared)
    path = config.state_root / "candidate-gate.lock" if gate else config.transaction_lock
    # Inside the driver's tick, say when it queues for the gate lock: a release
    # behind a half-hour diagnostics gate otherwise looked stalled.
    announce = gate and str(config.transaction_lock) in _driver_holds
    with ExitStack() as stack:
        if driver:  # one release driver at a time; it holds the deploy lock only shared
            stack.enter_context(_flocked(config.state_root / "deploy-driver.lock",
                                         fcntl.LOCK_EX, wait_seconds, busy))
        if announce:
            print(f"deploy: waiting for the candidate-gate lock (up to {wait_seconds:.0f} s)", flush=True)
            started = time.monotonic()
        held = stack.enter_context(_flocked(path, fcntl.LOCK_EX if gate else fcntl.LOCK_SH, wait_seconds, busy))
        if announce:
            print(f"deploy: acquired the candidate-gate lock after {time.monotonic() - started:.0f} s", flush=True)
        if driver:
            _driver_holds[str(path)] = held
            stack.callback(_driver_holds.pop, str(path), None)
        yield


def deploy_once(config: DeployConfig) -> dict[str, object]:
    with deployment_transaction(config):
        deployer = Deployer(config)
        try:
            return deployer.observe()
        finally:
            # Retention is best-effort housekeeping: a sweep failure must
            # never mask or replace the cycle's real outcome.
            try:
                removed = deployer.sweep_stale_candidates()
                if removed:
                    print("deploy: swept stale candidate stages: "
                          + ", ".join(removed))
            except Exception:
                traceback.print_exc()
