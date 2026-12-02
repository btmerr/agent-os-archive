"""Fly Machines execution lane for Linux-clean missions (plan 5b, step 3).

A ``fly`` host in ``hosts.json`` is one Machine of the engine's Fly app
(owner ruling 2026-10-07, one app per engine; several Machines per app since
the 2026-10-27 ruling): a Machine plus a small volume at ``/data`` that holds that
engine's login and, for a row whose ``repository_path`` is under ``/data``,
the repository mirror with its runs and worktrees, so they survive a
restart or an image repin (the root filesystem is fresh after every
start). Placement is refused while the filesystem holding the repository
has less than ``VOLUME_FLOOR_BYTES`` free. The core starts the Machine
when work is queued and stops it when idle. Agent OS code never handles an engine credential: the
login lives in the app's secrets or on its volume. The only credential this
module touches is the Fly API token, through ``fly_gate.MachinesApi``: an
Authorization header only, redacted in every error, never in an argv.

``FlyExecTransport`` implements the ``RemoteTransport`` protocol of
``runner.remote`` with the Machines API instead of SSH:

- lifecycle: ``GET /apps/{app}/machines[/{id}]``, ``POST /apps/{app}/machines``
  (create on first use), ``POST .../machines/{id}/start`` and ``/stop``;
- commands: ``POST .../machines/{id}/exec`` with ``{"command": [...],
  "timeout": s}``, answered by ``{"exit_code", "stdout", "stderr"}``. The
  API ignores a ``stdin`` field and refuses a body over about 16 KiB, so
  input travels in argv, and larger input is staged first (``push_bytes``).
  The remote side runs the same ``python3 -m agentos.runner.remote`` entry
  points as the SSH lane;
- data: the candidate returns as a git bundle and artifacts as a tar
  stream. Each is staged on the Machine, announced with its size and
  SHA-256, read back in bounded base64 chunks over exec, and refused when
  the digest of the received bytes differs from the announced one.

Every limit below fails closed: an oversized payload, response, bundle or
artifact set is refused, never truncated. The kind is disabled by default
(``fly_exec.enabled``) and a daily Machine-minutes ceiling
(``fly_exec.daily_machine_minutes``) refuses new placement with a typed
reason.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import http.server
import importlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Callable, Mapping, Sequence
import weakref

from .fly_gate import MachinesApi
from .host_lease import LAUNCH_LEASE_WAIT_SECONDS, TURN_LEASE_WAIT_SECONDS, HostLease
from .remote import (
    ARTIFACT_SELECTION_SOURCE, DARWIN_ONLY_CAPABILITIES, HostConfigError, MAX_BUNDLE_BYTES,
    MAX_SYNC_BYTES, OBSERVE_CANDIDATE_PROGRAM, RemoteError, RemoteHost, TransportFailure,
    artifact_size_detail, load_hosts, redact_secret_material, request_digest,
    validate_launch_request,
)

ENABLED_KEY = "fly_exec.enabled"
MINUTES_KEY = "fly_exec.daily_machine_minutes"
TOKEN_FILENAME = "fly-api-token"
USAGE_FILENAME = "fly-exec-minutes.json"
USAGE_SCHEMA = "agentos.fly-exec-minutes.v1"
DATA_MOUNT_PATH = "/data"
#: Free space the filesystem holding the worker's repository must keep for a
#: new placement; the mirror, a worktree and a run's artifacts need it.
VOLUME_FLOOR_BYTES = 1024 ** 3
MACHINE_NAME_PREFIX = "agentos-exec-"
METADATA_HOST_KEY = "agentos_exec_host"

#: Channel limits. Fly does not document a response-size cap for exec, so
#: these are this module's own conservative bounds; every one fails closed.
EXEC_TIMEOUT_MAX_SECONDS = 60
EXEC_STDIN_MAX_BYTES = 1024 * 1024
#: The exec API refuses a request body over about 16 KiB (measured
#: 2026-10-10: 15 KB accepted, 17 KB refused), and reports the refusal as
#: exit code 0 with empty output. No request is sent over this bound.
EXEC_BODY_MAX_BYTES = 14 * 1024
#: Base64 characters per exec call when input travels in pieces.
EXEC_ARG_CHUNK_BYTES = 10 * 1024
#: Largest file ``push_bytes`` stages on a Machine (a repository bundle).
PUSH_MAX_BYTES = 1024 * 1024 * 1024
#: Without the private network, a file travels in exec-sized pieces: about
#: 7.5 KB a call, so only small files go that way.
PIECEWISE_PUSH_MAX_BYTES = 8 * 1024 * 1024
EXEC_STDOUT_MAX_BYTES = 4 * 1024 * 1024
TRANSFER_CHUNK_BYTES = 2 * 1024 * 1024
#: The repository fetch runs detached on the Machine and is watched in
#: bounded exec calls, so no single call exceeds the exec limit.
FETCH_WAIT_SECONDS = 45
FETCH_TIMEOUT_SECONDS = 900
#: A volume under the floor is housekept before the placement is refused:
#: settled run worktrees are reclaimed and the packs one fetch per run left
#: behind are repacked, detached and watched like the fetch. A run directory
#: without an outcome older than this is treated as abandoned.
HOUSEKEEPING_TIMEOUT_SECONDS = 600
STALE_RUN_SECONDS = 48 * 3600
#: Canary refusals that describe capacity, not a dead (host, engine) pair;
#: they park the pair only until the next successful probe.
TRANSIENT_CANARY_CODES = frozenset({
    "fly_exec.volume_below_floor", "fly_exec.host_busy", "fly_exec.housekeeping_timeout"})
#: The worktree belongs to the run user after a launch, and exec runs as
#: root; Git refuses that without a command-scope owner exemption. The
#: shared observation program is unchanged, so it goes in the environment.
ROOT_GIT_OWNER_ENV = ("env", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=safe.directory",
                      "GIT_CONFIG_VALUE_0=*")
#: The only repository permission a worker ever receives.
_GITHUB_ORIGIN = re.compile(
    r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
#: A started Machine with no live supervisor and no uncollected candidate
#: stops once the core has not touched it for this long.
IDLE_GRACE_SECONDS = 600
#: Process table scanned by the worker's idle probe; injectable for hermetic proof.
PROC_ROOT = "/proc"
#: Each planning turn runs in a directory named this prefix plus a 32-digit
#: hex id (the session cache shares the prefix and never counts). One with
#: no ``status.json``, changed within ``TURN_LIVE_SECONDS``, is live.
ORACLE_TURN_PREFIX = "/var/tmp/agentos-oracle-"
TURN_LIVE_SECONDS = 3600
#: A finished turn keeps its Machine up this long: the planner's next hop
#: resumes the CLI session the turn left in the session cache, and that
#: cache is on the Machine's root disk, so a stop between two hops of one
#: planning reply lost it (every multi-hop reply failed "No conversation
#: found with session ID", 2026-10-27). The core's job processes do not
#: share the serve process's activity clock, so only this file-level
#: signal sees a conversation in progress.
TURN_RESUME_SECONDS = 15 * 60

#: A succeeded run's uncollected candidate keeps its Machine up at most this
#: long; the daily cost ceiling still bounds the spend.
UNCOLLECTED_MAX_SECONDS = 24 * 3600

#: The Linux sandbox seam: ``establish_fly_containment(transport, host,
#: request)`` returns ``{"profile": str, "attestation": dict,
#: "profile_binding": str}``. It is resolved at call time; an installation
#: without it refuses every Fly launch with ``fly_exec.containment_unavailable``.
CONTAINMENT_SEAM = ("agentos.runner.linux_sandbox", "establish_fly_containment")

_APP = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
_MACHINE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_VOLUME = re.compile(r"^vol_[A-Za-z0-9]{4,64}$")
_REGION = re.compile(r"^[a-z]{3}$")
_IMAGE = re.compile(r"^\S+@sha256:[0-9a-f]{64}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_CPUS = frozenset({1, 2, 4, 8, 16})


def machine_image(row: dict) -> str:
    """The image reference a Machine runs, pinned by digest when Fly reports one.

    `fly deploy --image name:tag@sha256:...` stores only `name:tag` in
    config.image and keeps the digest in image_ref, so a pinned deploy is
    rebuilt from image_ref; a config.image that already carries the digest
    must agree with image_ref's digest, or the result is the bare config.
    """
    config = row.get("config") if isinstance(row.get("config"), dict) else {}
    image = str(config.get("image") or "")
    ref = row.get("image_ref") if isinstance(row.get("image_ref"), dict) else {}
    digest = str(ref.get("digest") or "")
    if not digest.startswith("sha256:"):
        return image
    if "@" in image:
        return image if image.rsplit("@", 1)[1] == digest else image + "!digest-mismatch"
    return f"{image}@{digest}"


@dataclass(frozen=True)
class FlyMachineSpec:
    """The credential-free facts of one Fly execution app."""
    app: str
    machine: str  # "" means create on first use ("auto" in hosts.json)
    volume: str
    region: str
    image: str
    cpu_kind: str
    cpus: int
    memory_mb: int

    def to_dict(self) -> dict:
        return {"app": self.app, "machine": self.machine or "auto",
                "volume": self.volume, "region": self.region, "image": self.image,
                "size": {"cpu_kind": self.cpu_kind, "cpus": self.cpus,
                         "memory_mb": self.memory_mb}}

    def guest(self) -> dict:
        return {"cpu_kind": self.cpu_kind, "cpus": self.cpus, "memory_mb": self.memory_mb}


def _fly_spec(raw: object) -> FlyMachineSpec:
    if not isinstance(raw, dict) or set(raw) != {
            "app", "machine", "volume", "region", "image", "size"}:
        raise HostConfigError("hosts.fly_invalid")
    app, machine, volume = raw["app"], raw["machine"], raw["volume"]
    region, image, size = raw["region"], raw["image"], raw["size"]
    if not isinstance(app, str) or not _APP.fullmatch(app):
        raise HostConfigError("hosts.fly_app_invalid", str(app))
    if not isinstance(machine, str) or not (machine == "auto" or _MACHINE_ID.fullmatch(machine)):
        raise HostConfigError("hosts.fly_machine_invalid", str(machine))
    if not isinstance(volume, str) or not _VOLUME.fullmatch(volume):
        raise HostConfigError("hosts.fly_volume_invalid", str(volume))
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise HostConfigError("hosts.fly_region_invalid", str(region))
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise HostConfigError("hosts.fly_image_unpinned", str(image))
    if (not isinstance(size, dict) or set(size) != {"cpu_kind", "cpus", "memory_mb"}
            or size["cpu_kind"] not in ("shared", "performance")
            or type(size["cpus"]) is not int or size["cpus"] not in _CPUS
            or type(size["memory_mb"]) is not int
            or not 256 <= size["memory_mb"] <= 65536 or size["memory_mb"] % 256):
        raise HostConfigError("hosts.fly_size_invalid", json.dumps(size)[:120])
    return FlyMachineSpec(app, "" if machine == "auto" else machine, volume, region,
                          image, size["cpu_kind"], size["cpus"], size["memory_mb"])


def fly_host_facts(raw: dict, *, os_name: str,
                   capabilities: tuple[str, ...]) -> tuple[str, FlyMachineSpec]:
    """Validate the fly-only rules of one hosts.json entry.

    Returns the derived destination (the app name) and the Machine spec. A
    Fly worker is Linux, advertises no Darwin capability, and serves exactly
    one engine, because one app is one credential isolation unit (every host
    of an app serves that same engine; load_hosts checks the group).
    """
    spec = _fly_spec(raw.get("fly"))
    if os_name != "linux":
        raise HostConfigError("hosts.fly_os_invalid", os_name)
    if set(capabilities) & DARWIN_ONLY_CAPABILITIES:
        raise HostConfigError("hosts.fly_capability_invalid", ",".join(capabilities))
    engines = raw.get("engines")
    if not isinstance(engines, list) or len(engines) != 1:
        raise HostConfigError("hosts.fly_engines_invalid", str(engines))
    destination = raw.get("destination", spec.app)
    if destination != spec.app:
        raise HostConfigError("hosts.fly_destination_invalid", str(destination))
    return spec.app, spec


def core_repository_access() -> str | None:
    """``None``: the core sends each Machine its repository as a Git bundle,
    so a Fly host needs no GitHub credential to be placeable."""
    return None


def github_fetch_url(origin: str, *, host: str = "fly") -> tuple[str, str]:
    """``(owner/name, https URL)`` for a GitHub origin, with any userinfo dropped.

    The worker's clone records this credential-free URL as its origin
    whatever form the core's origin takes (HTTPS or SSH); a non-GitHub
    origin is refused.
    """
    match = _GITHUB_ORIGIN.fullmatch(str(origin))
    if match is None:
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.repository_not_github", host=host, leg="transfer",
            detail=redact_secret_material(origin)[:120]))
    return match.group(1), f"https://github.com/{match.group(1)}.git"


#: Recent commits a worker reports it holds (its newest fetched tips); a
#: bundle leaves out everything they reach.
HELD_TIPS = 16
_COMMIT = re.compile(r"[0-9a-f]{40}")


def repository_bundle(root: str, base_commit: str, *, host: str = "fly",
                      exclude: Sequence[str] = ()) -> bytes:
    """A Git bundle of every ref in the core's checkout of the mission's repository.

    The core already holds the repository; the Machine fetches the base
    commit and its history from this bundle, so no Git credential ever
    reaches a worker. ``exclude`` names commits the worker already holds:
    the bundle then carries only what they do not reach. Every run used to
    send the whole history, and each fetch left a full pack on the volume
    (2026-10-26: 31 packs, 4.5 GB). Unknown or unusable exclusions fall
    back to the full bundle.
    """
    def git(*args, timeout=60):
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              timeout=timeout, check=False)
    present = git("cat-file", "-e", f"{base_commit}^{{commit}}")
    if present.returncode:
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.base_commit_missing", host=host, leg="transfer",
            detail=f"{base_commit} is not in {root}"))
    held = [commit for commit in exclude if _COMMIT.fullmatch(str(commit))
            and not git("cat-file", "-e", f"{commit}^{{commit}}").returncode]
    bundle = git("bundle", "create", "-", "--all", "--not", *held, timeout=600) if held else None
    if bundle is None or bundle.returncode or not bundle.stdout:
        bundle = git("bundle", "create", "-", "--all", timeout=600)
    if bundle.returncode or not bundle.stdout:
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.bundle_failed", host=host, leg="transfer",
            detail=redact_secret_material(bundle.stderr.decode(errors="replace"))[-200:]))
    return bundle.stdout


def _policy_value(key: str):
    from .. import policy
    return policy.get_bool(key) if key == ENABLED_KEY else policy.get_int(key)


def _absolute(value: object, code: str) -> str:
    if (not isinstance(value, str) or not PurePosixPath(value).is_absolute()
            or ".." in PurePosixPath(value).parts):
        raise ValueError(code)
    return value


def default_containment(transport, host: RemoteHost, request: dict) -> dict:
    """Resolve the Linux sandbox seam at call time; refuse while it is absent."""
    module_name, function_name = CONTAINMENT_SEAM
    try:
        establish = getattr(importlib.import_module(module_name), function_name)
    except (ImportError, AttributeError):
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.containment_unavailable", host=host.name,
            leg="containment_establishment", engine=str(request.get("engine") or ""),
            detail=f"{module_name}.{function_name} is not installed")) from None
    return establish(transport, host, request)


#: Engine state a CLI's self-update writes on the login volume.
VOLUME_ENGINE_COPIES = {"grok": ".grok/bin/grok", "kimi": ".kimi-code/bin/kimi",
                        "opencode": ".opencode/bin/opencode"}


def version_canary(transport: "FlyExecTransport", host: RemoteHost, machine_id: str) -> dict:
    """Credential-free engine check of the image's pinned CLI.

    The pinned binary must answer ``--version`` with exactly the line the
    image recorded at build time. A self-updated copy on the login volume is
    never run; when its bytes differ from the pinned binary the result says
    so (``volume_copy``). The exact-path launch canary
    (``remote.run_launch_canary``) still runs through ``launch``.
    """
    from .adapter import WORKER_BIN, WORKER_PIN_RECORD
    from .linux_sandbox import WORKER_HOME
    engine = host.engines[0]
    copy = VOLUME_ENGINE_COPIES.get(engine, "")
    # -B: -I ignores PYTHONDONTWRITEBYTECODE, and this root run left private
    # stdlib bytecode that sandboxed processes could not read (2026-11-06).
    argv = ["python3", "-I", "-B", "-c", _PIN_PROGRAM, engine, WORKER_BIN.as_posix(),
            WORKER_PIN_RECORD.as_posix(), f"{WORKER_HOME}/{copy}" if copy else ""]
    result = transport._exec(host, machine_id, argv, timeout=20,
                             leg="engine_initialization", activity=False)
    try:
        facts = json.loads(result["stdout"]) if not result["exit_code"] else None
    except ValueError:
        facts = None
    if not isinstance(facts, dict) or facts.get("exit_code") != 0:
        raise RemoteError(TransportFailure.process_exit(
            code="fly_exec.engine_canary_failed", host=host.name, leg="engine_initialization",
            engine=engine, argv=[engine, "--version"], exit_code=result["exit_code"] or 1,
            stderr=result["stderr"] or result["stdout"]))
    if facts.get("version") != facts.get("record"):
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.engine_version_mismatch", host=host.name, leg="engine_initialization",
            engine=engine, detail=f"{facts.get('version')!r} is not the pinned {facts.get('record')!r}"))
    report = {"engine": engine, "status": "healthy", "version": str(facts["version"])[:120]}
    if facts.get("volume_copy") == "differs":
        report["volume_copy"] = {"path": f"{WORKER_HOME}/{copy}", "matches_pin": False,
                                 "used": False, "reason": "fly_exec.engine_volume_copy_ignored"}
    return report


class MachineMinutesLedger:
    """Durable per-day Machine-minutes record under the state root.

    An interval opens when this core starts (or first observes) a running
    Machine and closes when it observes the Machine stopped. An open
    interval counts up to now, so a crash over-counts rather than hides
    spend. An unreadable ledger counts as the ceiling reached.
    """

    def __init__(self, path: Path, clock: Callable[[], float]) -> None:
        self.path, self._clock = path, clock
        self._lock = threading.Lock()

    def _read(self) -> list[dict]:
        if not self.path.exists():
            return []
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != USAGE_SCHEMA:
            raise ValueError("ledger schema")
        rows = payload.get("intervals")
        if not isinstance(rows, list) or not all(
                isinstance(row, dict) and isinstance(row.get("machine"), str)
                and type(row.get("start")) in (int, float)
                and (row.get("end") is None or type(row.get("end")) in (int, float))
                for row in rows):
            raise ValueError("ledger rows")
        return rows

    def _write(self, rows: list[dict]) -> None:
        horizon = self._clock() - 2 * 86400
        kept = [row for row in rows if row["end"] is None or row["end"] >= horizon]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".fly-exec-minutes-", dir=self.path.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"schema": USAGE_SCHEMA, "intervals": kept}, stream, sort_keys=True)
        os.replace(temporary, self.path)

    def opened(self, app: str, machine: str) -> None:
        # An unreadable ledger is left for the owner; placement_guard refuses.
        with self._lock:
            try:
                rows = self._read()
            except (OSError, ValueError):
                return
            if not any(row["machine"] == machine and row["end"] is None for row in rows):
                rows.append({"app": app, "machine": machine, "start": self._clock(), "end": None})
                self._write(rows)

    def closed(self, machine: str) -> None:
        with self._lock:
            try:
                rows = self._read()
            except (OSError, ValueError):
                return
            now = self._clock()
            changed = [row for row in rows if row["machine"] == machine and row["end"] is None]
            for row in changed:
                row["end"] = now
            if changed:
                self._write(rows)

    def used_minutes(self) -> float:
        now = self._clock()
        day_start = now - now % 86400
        with self._lock:
            rows = self._read()
        seconds = sum(max(0.0, min(now, row["end"] if row["end"] is not None else now)
                          - max(day_start, row["start"])) for row in rows)
        return seconds / 60.0


# Every Fly transport in this process: a turn waits through its own, while
# the run that holds its host may have been launched through another.
_TRANSPORTS: "weakref.WeakSet[FlyExecTransport]" = weakref.WeakSet()


class FlyExecTransport:
    """``RemoteTransport`` for ``fly`` hosts over the Machines API."""

    def __init__(
        self, *, state_root: Path | str, token: str | None = None,
        http: Callable[..., tuple[int, str]] | None = None,
        policy: Callable[[str], object] = _policy_value,
        containment: Callable[..., dict] = default_containment,
        repository_access: Callable[[], str | None] = core_repository_access,
        engine_canary: Callable[..., dict] | None = version_canary,
        clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        start_timeout: float = 60.0,
        poll_seconds: float = 1.0, state_polls: int = 60,
        idle_grace_seconds: float = IDLE_GRACE_SECONDS,
        private_address: str | None = None,
        volume_floor_bytes: int = VOLUME_FLOOR_BYTES,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.state_root = Path(state_root)
        # This host's Fly private-network address; '' turns the download path off.
        self._private_address = (os.environ.get("FLY_PRIVATE_IP", "")
                                 if private_address is None else private_address)
        self.__token = token
        self._http, self._policy = http, policy
        self._containment, self._engine_canary = containment, engine_canary
        self._repository_access = repository_access
        self._clock, self._sleep = clock, sleep
        self._log = log if log is not None else lambda line: print(line, file=sys.stderr, flush=True)
        self._monotonic, self._start_timeout = monotonic, start_timeout
        self._budgets = threading.local()
        self._poll_seconds, self._state_polls = poll_seconds, state_polls
        self._idle_grace = idle_grace_seconds
        self._volume_floor = int(volume_floor_bytes)
        self._apis: dict[tuple[str, str], MachinesApi] = {}
        self._machine_ids: dict[str, str] = {}
        self._started_at = clock()
        self._activity: dict[str, float] = {}
        self._run_leases: dict[str, HostLease] = {}
        self._run_lease_pids: dict[str, int] = {}
        self._leases_lock = threading.Lock()
        self.ledger = MachineMinutesLedger(self.state_root / USAGE_FILENAME, clock)
        _TRANSPORTS.add(self)

    # -- Machines API ------------------------------------------------------

    @contextmanager
    def deadline(self, host, seconds, code="fly_exec.exec_timeout", leg="transfer"):
        """Nested operations share the earliest elapsed-time deadline."""
        previous = getattr(self._budgets, "current", None)
        current = (self._monotonic() + seconds, code, host, leg)
        self._budgets.current = min(previous, current, key=lambda item: item[0]) if previous else current
        try:
            self.remaining()
            yield
            self.remaining()
        finally:
            self._budgets.current = previous

    def remaining(self, maximum=EXEC_TIMEOUT_MAX_SECONDS):
        current = getattr(self._budgets, "current", None)
        if current is None:
            return maximum
        end, code, host, leg = current
        left = end - self._monotonic()
        if left <= 0:
            raise self._refused(code, host, leg=leg, detail="elapsed deadline expired")
        return min(maximum, left)

    def _http_call(self, method, url, body, headers):
        # Injected HTTP must obey this timeout too; fake calls advance the clock.
        timeout = self.remaining()
        if self._http is not None:
            try:
                return self._http(method, url, body, headers, timeout=timeout)
            except (TimeoutError, subprocess.TimeoutExpired):
                current = self._budgets.current
                raise self._refused(current[1], current[2], leg=current[3]) from None
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-c", _HTTP_PROGRAM],
                input=json.dumps([method, url, base64.b64encode(body).decode() if body else None,
                                  headers, timeout]), capture_output=True, text=True,
                timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            current = self._budgets.current
            raise self._refused(current[1], current[2], leg=current[3]) from None
        if result.returncode:
            if result.returncode == 124:
                current = self._budgets.current
                raise self._refused(current[1], current[2], leg=current[3])
            raise RuntimeError("Machines HTTP request failed")
        return tuple(json.loads(result.stdout))

    @staticmethod
    def _refused(code: str, host: RemoteHost, *, leg: str = "transfer",
                 detail: str = "", engine: str | None = None) -> RemoteError:
        return RemoteError(TransportFailure.refused(
            code=code, host=host.name, leg=leg, engine=engine, detail=detail))

    def _api(self, host: RemoteHost) -> MachinesApi:
        # The token file is read on every call, so a rotated token takes
        # effect without a core restart.
        token = self.__token
        if token is None:
            try:
                token = (self.state_root / TOKEN_FILENAME).read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
        if not token:
            raise self._refused("fly_exec.token_unavailable", host,
                                detail=f"no Fly API token at {TOKEN_FILENAME}")
        key = (host.fly.app, token)
        if key not in self._apis:
            self._apis[key] = MachinesApi(app=host.fly.app, token=token, http=self._http_call)
        return self._apis[key]

    def _call(self, host: RemoteHost, method: str, path: str, payload: dict | None = None, *,
              allowed: frozenset[int] = frozenset(), leg: str = "transfer"):
        api = self._api(host)
        try:
            with self.deadline(host, EXEC_TIMEOUT_MAX_SECONDS, leg=leg):
                return api.call(method, path, payload, allowed_statuses=allowed)
        except RuntimeError as exc:
            if isinstance(exc.__cause__, RemoteError):
                raise exc.__cause__ from None
            if isinstance(exc.__cause__, (TimeoutError, subprocess.TimeoutExpired)):
                raise self._refused("fly_exec.exec_timeout", host, leg=leg) from None
            if isinstance(exc, RemoteError):
                raise
            if str(exc).startswith(("Machines API 408:", "Machines API 504:")):
                # Keep Fly's answer: it tells its own exec timer from a proxy's.
                raise self._refused("fly_exec.exec_timeout", host, leg=leg,
                                    detail=api.redact(exc)[:200]) from None
            self.remaining()
            raise self._refused("fly_exec.api_failed", host, leg=leg,
                                detail=api.redact(exc)) from None

    def _find_machine(self, host: RemoteHost) -> dict | None:
        """The host's Machine row, or None when create-on-first-use has not run."""
        spec = host.fly
        machine_id = spec.machine or self._machine_ids.get(host.name)
        if machine_id:
            row = self._call(host, "GET", f"/machines/{machine_id}", allowed=frozenset({404}))
            if not isinstance(row, dict) or row.get("id") != machine_id:
                if spec.machine:
                    raise self._refused("fly_exec.machine_missing", host, detail=machine_id)
                self._machine_ids.pop(host.name, None)
                return self._find_machine(host)
            if row.get("state") == "destroyed":
                raise self._refused("fly_exec.machine_state_invalid", host, detail="destroyed")
            return row
        rows = self._call(host, "GET", "/machines")
        if not isinstance(rows, list):
            raise self._refused("fly_exec.api_failed", host, detail="Machine list is not a list")
        mine = [row for row in rows if isinstance(row, dict) and row.get("state") != "destroyed"
                and ((row.get("config") or {}).get("metadata") or {}).get(METADATA_HOST_KEY) == host.name]
        if len(mine) > 1:
            raise self._refused("fly_exec.machine_ambiguous", host,
                                detail=",".join(sorted(str(row.get("id")) for row in mine)))
        if not mine:
            return None
        if not _MACHINE_ID.fullmatch(str(mine[0].get("id"))):
            raise self._refused("fly_exec.api_failed", host, detail="invalid Machine id")
        self._machine_ids[host.name] = str(mine[0]["id"])
        return mine[0]

    def _check_image(self, host: RemoteHost, row: dict) -> dict:
        declared = host.fly.image
        observed = machine_image(row)
        machine_id = row["id"]
        # Fly can briefly omit the image while a Machine is changing state.
        # Only absence merits rereading; a different image is a hard refusal.
        for _ in range(3):
            if observed:
                break
            self._sleep(min(1.0, self.remaining(1.0)))
            row = self._call(host, "GET", f"/machines/{machine_id}")
            if not isinstance(row, dict) or row.get("id") != machine_id:
                raise self._refused("fly_exec.machine_missing", host, detail=str(machine_id))
            if row.get("state") == "destroyed":
                raise self._refused("fly_exec.machine_state_invalid", host, detail="destroyed")
            observed = machine_image(row)
        if observed != declared:
            raise self._refused("fly_exec.image_mismatch", host,
                                detail=f"Machine runs {observed!r}; hosts.json pins {declared!r}")
        return row

    def _create(self, host: RemoteHost) -> dict:
        spec = host.fly
        row = self._call(host, "POST", "/machines", {
            "name": MACHINE_NAME_PREFIX + host.name, "region": spec.region,
            "config": {
                "image": spec.image, "guest": spec.guest(), "auto_destroy": False,
                "restart": {"policy": "no"},
                "mounts": [{"volume": spec.volume, "path": DATA_MOUNT_PATH}],
                # The image's entrypoint refuses to start without its engine.
                "env": {"AGENTOS_EXEC_ENGINE": host.engines[0]},
                "metadata": {METADATA_HOST_KEY: host.name, "agentos_exec_engine": host.engines[0]},
            },
        }, leg="supervisor_boot")
        machine_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(machine_id, str) or not _MACHINE_ID.fullmatch(machine_id):
            raise self._refused("fly_exec.api_failed", host, leg="supervisor_boot",
                                detail="create returned no valid Machine id")
        self._machine_ids[host.name] = machine_id
        return row

    def _wait_state(self, host: RemoteHost, machine_id: str, wanted: str) -> dict:
        code = "fly_exec.start_timeout" if wanted == "started" else "fly_exec.stop_timeout"
        with self.deadline(host, self._start_timeout, code, "supervisor_boot"):
            return self._wait_state_bounded(host, machine_id, wanted)

    def _wait_state_bounded(self, host, machine_id, wanted):
        for _ in range(max(1, self._state_polls)):
            row = self._call(host, "GET", f"/machines/{machine_id}", leg="supervisor_boot")
            if isinstance(row, dict) and row.get("state") == wanted:
                return row
            self._sleep(min(self._poll_seconds, self.remaining()))
        code = "fly_exec.start_timeout" if wanted == "started" else "fly_exec.stop_timeout"
        raise self._refused(code, host, leg="supervisor_boot", detail=f"{machine_id} not {wanted}")

    # -- Policy guards -----------------------------------------------------

    def placement_guard(self, host: RemoteHost, *, repository_required=True) -> dict:
        """Refuse new Fly placement while disabled, without a way to give the
        worker repository access, or at the cost ceiling."""
        if not self._policy(ENABLED_KEY):
            raise self._refused("fly_exec.disabled", host, detail=f"{ENABLED_KEY} is false")
        unavailable = self._repository_access() if repository_required else None
        if unavailable is not None:
            raise self._refused("fly_exec.github_app_unconfigured", host, detail=unavailable)
        ceiling = int(self._policy(MINUTES_KEY))
        try:
            used = self.ledger.used_minutes()
        except (OSError, ValueError, TypeError, KeyError):
            raise self._refused("fly_exec.cost_ledger_unreadable", host,
                                detail=USAGE_FILENAME) from None
        if used >= ceiling:
            raise self._refused("fly_exec.cost_ceiling", host,
                                detail=f"{used:.1f} of {ceiling} Machine-minutes used today")
        return {"machine_minutes_today": round(used, 1), "machine_minutes_ceiling": ceiling}

    # -- Lifecycle ---------------------------------------------------------

    def planning_host_lease(self, host: RemoteHost) -> HostLease:
        return HostLease(self.state_root, host.name, monotonic=self._monotonic, sleep=self._sleep)

    def ensure_started(self, host: RemoteHost, *, create=True, repository_required=True) -> str:
        """Start the host's Machine when needed (guarded) and return its id."""
        with self.deadline(host, self._start_timeout, "fly_exec.start_timeout", "supervisor_boot"):
            return self._ensure_started(host, create=create, repository_required=repository_required)

    def _ensure_started(self, host: RemoteHost, *, create, repository_required) -> str:
        row = self._find_machine(host)
        if row is None:
            if not create:
                raise self._refused("fly_exec.machine_missing", host)
            self.placement_guard(host, repository_required=repository_required)
            row = self._create(host)
        row = self._check_image(host, row)
        machine_id, state = str(row["id"]), row.get("state")
        if state in ("stopped", "created", "suspended"):
            self.placement_guard(host, repository_required=repository_required)
            self._start_once(host, machine_id)
            state = None
        if state != "started":
            if state not in (None, "starting"):
                raise self._refused("fly_exec.machine_state_invalid", host,
                                    leg="supervisor_boot", detail=str(state))
            self._wait_state(host, machine_id, "started")
            self._wait_exec_ready(host, machine_id)
        self.ledger.opened(host.fly.app, machine_id)
        return machine_id

    def _start_once(self, host: RemoteHost, machine_id: str) -> None:
        """Issue start; a 409 "still attempting to start" means another caller
        already did (two planning jobs raced for one worker, 2026-10-13), so
        fall through to the started wait instead of failing the job."""
        try:
            self._call(host, "POST", f"/machines/{machine_id}/start", {}, leg="supervisor_boot")
        except RemoteError as exc:
            detail = str(getattr(getattr(exc, "failure", None), "detail", "") or exc)
            if "attempting to start" not in detail:
                raise

    def _wait_exec_ready(self, host: RemoteHost, machine_id: str) -> None:
        """A Machine reports ``started`` a few seconds before exec works; the
        API answers 409 "still attempting to start" (or 412 "not running")
        meanwhile. Wait for the first exec to succeed within the start budget."""
        for _ in range(max(1, self._state_polls)):
            try:
                self._exec(host, machine_id, ["true"], leg="supervisor_boot", activity=False)
                return
            except RemoteError as exc:
                detail = str(getattr(getattr(exc, "failure", None), "detail", "") or exc)
                if "attempting to start" not in detail and "not running" not in detail:
                    raise
            self._sleep(min(self._poll_seconds, self.remaining()))
        raise self._refused("fly_exec.start_timeout", host, leg="supervisor_boot",
                            detail=f"{machine_id} started but exec not ready")

    def _started_machine(self, host: RemoteHost) -> str | None:
        """The running Machine's id, or None; never starts a Machine."""
        row = self._find_machine(host)
        if row is None or row.get("state") != "started":
            return None
        self.ledger.opened(host.fly.app, str(row["id"]))
        return str(row["id"])

    def _require_started(self, host: RemoteHost, leg: str) -> str:
        machine_id = self._started_machine(host)
        if machine_id is None:
            raise self._refused("fly_exec.machine_not_started", host, leg=leg)
        return machine_id

    def stop(self, host: RemoteHost) -> dict:
        row = self._find_machine(host)
        if row is None:
            return {"host": host.name, "action": "absent"}
        machine_id = str(row["id"])
        if row.get("state") == "started":
            self._call(host, "POST", f"/machines/{machine_id}/stop", {}, leg="supervisor_boot")
            self._wait_state(host, machine_id, "stopped")
        self.ledger.closed(machine_id)
        return {"host": host.name, "machine_id": machine_id, "action": "stopped"}

    def stop_idle(self, hosts: Sequence[RemoteHost]) -> list[dict]:
        """Stop each started Machine with no live run and no uncollected candidate."""
        report = []
        for host in hosts:
            if host.kind != "fly":
                continue
            decision = {"host": host.name, "machine_id": host.fly.machine or self._machine_ids.get(host.name),
                        "action": "absent", "reason": "machine_absent", "active": None, "uncollected": None}
            try:
                self._reconcile_run_leases(host)
                row = self._find_machine(host)
                if row is None:
                    continue
                decision.update(machine_id=str(row["id"]), action="kept", reason="not_started")
                if row.get("state") != "started":
                    self.ledger.closed(str(row["id"]))
                    continue
                self.ledger.opened(host.fly.app, str(row["id"]))
                last = self._activity.get(host.name, self._started_at)
                if self._clock() - last < self._idle_grace:
                    decision.update(reason="recent_activity")
                    report.append({"host": host.name, "action": "kept", "reason": "recent_activity"})
                    continue
                # Held from the probe through the stop, so a launch waits for
                # the stop to finish and then starts the Machine again.
                lease = HostLease(self.state_root, host.name, monotonic=self._monotonic, sleep=self._sleep)
                if not lease.acquire(0):
                    decision.update(reason="lease_held")
                    report.append({"host": host.name, "action": "kept", "reason": "busy"})
                    continue
                try:
                    result = self._exec(host, str(row["id"]), [
                        "python3", "-c", _IDLE_PROGRAM, _remote_state(host), str(UNCOLLECTED_MAX_SECONDS),
                        ORACLE_TURN_PREFIX, str(TURN_LIVE_SECONDS), str(TURN_RESUME_SECONDS), PROC_ROOT], activity=False)
                    busy = json.loads(result["stdout"]) if not result["exit_code"] else None
                    decision.update(reason="unobservable")
                    if isinstance(busy, dict):
                        decision.update(active=busy.get("active"), uncollected=busy.get("uncollected"), reason="probe_busy")
                    if not isinstance(busy, dict) or busy.get("active") or busy.get("uncollected"):
                        report.append({"host": host.name, "action": "kept",
                                       "reason": "busy" if isinstance(busy, dict) else "unobservable"})
                        continue
                    housekept = self._housekeep_idle(host, str(row["id"]), busy)
                    report.append({**self.stop(host), **({"housekept": housekept} if housekept else {})})
                    decision.update(action=report[-1]["action"], reason="idle")
                finally:
                    lease.release()
            except (RemoteError, ValueError) as exc:
                report.append({"host": host.name, "action": "error",
                               "reason": str(getattr(exc, "code", type(exc).__name__))})
                decision.update(action="error", reason=report[-1]["reason"])
            finally:
                self._log("fly_exec.stop_idle " + json.dumps(decision, separators=(",", ":")))
        return report

    # -- Exec channel ------------------------------------------------------

    def _housekeep_idle(self, host: RemoteHost, machine_id: str, observed: dict) -> dict | None:
        """Housekeep an idle Machine whose volume is filling; never block the stop."""
        free, total = observed.get("free"), observed.get("total")
        if not (type(free) is int and type(total) is int and total > 0):
            return None
        threshold = max(self._volume_floor * IDLE_HOUSEKEEPING_FLOOR_MULTIPLE,
                        int(total * IDLE_HOUSEKEEPING_FREE_FRACTION))
        if free >= threshold:
            return None
        try:
            after = self._housekeep(host, machine_id, free)
        except RemoteError as exc:
            return {"free_before": free, "error": str(getattr(exc, "code", type(exc).__name__))}
        return {"free_before": free, "free_after": after}

    def _exec(self, host: RemoteHost, machine_id: str, command: Sequence[str], *,
              stdin: str | None = None, secret: bool = False, timeout: float = 30,
              leg: str = "transfer", activity: bool = True) -> dict:
        with self.deadline(host, timeout, leg=leg):
            if stdin is not None:
                command = self._carry_stdin(host, machine_id, command, stdin,
                                            secret=secret, leg=leg)
            return self._exec_bounded(host, machine_id, command,
                                      timeout=self.remaining(timeout), leg=leg, activity=activity)

    def _carry_stdin(self, host, machine_id, command, stdin, *, secret, leg):
        """Wrap ``command`` so ``stdin`` reaches it without the stdin field.

        Small input travels base64-encoded in the same call's argv, and a
        small program pipes it in. Larger input is staged on the Machine
        first. A secret never appears in argv as itself: a first call makes
        a one-time pad in a root-only file, and argv carries only the input
        XOR that pad. The wrapper reads and deletes the pad.
        """
        data = stdin.encode("utf-8")
        if len(data) > EXEC_STDIN_MAX_BYTES:
            raise self._refused("fly_exec.payload_too_large", host, leg=leg,
                                detail=f"stdin over {EXEC_STDIN_MAX_BYTES} bytes")
        pad = ""
        if secret:
            made = self._exec_bounded(host, machine_id, ["python3", "-c", _PAD_PROGRAM, str(len(data))],
                                      timeout=self.remaining(30), leg=leg, activity=False)
            try:
                pad, key = made["stdout"].split()
                key = bytes.fromhex(key)
            except ValueError:
                key = b""
            if made["exit_code"] or len(key) != len(data) or not pad.startswith("/"):
                raise self._refused("fly_exec.exec_invalid_response", host, leg=leg,
                                    detail="one-time pad unavailable")
            data = bytes(a ^ b for a, b in zip(data, key))
        inline = ["python3", "-c", _STDIN_PROGRAM, "", pad,
                  base64.b64encode(data).decode("ascii"), *command]
        if _body_bytes(inline) <= EXEC_BODY_MAX_BYTES:
            return inline
        if secret:
            raise self._refused("fly_exec.payload_too_large", host, leg=leg,
                                detail="secret input over one exec request")
        staged = self._push(host, machine_id, data, None, leg)
        return ["python3", "-c", _STDIN_PROGRAM, staged, "", "", *command]

    def push_bytes(self, host: RemoteHost, machine_id: str, data: bytes, *,
                   path: str | None = None, timeout: float = 600, leg: str = "transfer") -> str:
        """Stage ``data`` in a new root-only file on the Machine; return its path.

        ``path`` names a file that must not exist yet; without it a temporary
        file is made. With a private address (``FLY_PRIVATE_IP`` on a Fly host) the Machine
        downloads the bytes once from a one-route server on the private
        network. Elsewhere they travel in exec-sized pieces. Either way the
        Machine checks the size and SHA-256 and deletes a file that differs.
        """
        if len(data) > PUSH_MAX_BYTES:
            raise self._refused("fly_exec.payload_too_large", host, leg=leg,
                                detail=f"staged file over {PUSH_MAX_BYTES} bytes")
        with self.deadline(host, timeout, leg=leg):
            return self._push(host, machine_id, data, path, leg)

    def _push(self, host, machine_id, data, path, leg):
        def run(command, seconds=30):
            return self._exec_bounded(host, machine_id, command,
                                      timeout=self.remaining(seconds), leg=leg, activity=True)
        made = run(["python3", "-c", _STAGE_PROGRAM, *([path] if path else [])])
        staged = made["stdout"].strip()
        if made["exit_code"] or not staged.startswith("/"):
            raise RemoteError(TransportFailure.process_exit(
                code="remote.command_failed", host=host.name, leg=leg,
                argv=["python3", "-c", "<stage>"], exit_code=made["exit_code"] or 1,
                stderr=made["stderr"] or made["stdout"]))
        digest, size = hashlib.sha256(data).hexdigest(), str(len(data))
        address = self._private_address
        if not address and len(data) > PIECEWISE_PUSH_MAX_BYTES:
            raise self._refused("fly_exec.private_network_required", host, leg=leg,
                                detail=f"{len(data)} bytes need the Fly private network")
        if address:
            with _serve_once(address, data) as url:
                result = run(["python3", "-c", _DOWNLOAD_PROGRAM, url, staged, digest, size], 60)
        else:
            encoded = base64.b64encode(data).decode("ascii")
            for offset in range(0, len(encoded), EXEC_ARG_CHUNK_BYTES):
                result = run(["python3", "-c", _APPEND_PROGRAM, staged,
                              encoded[offset:offset + EXEC_ARG_CHUNK_BYTES]])
                if result["exit_code"]:
                    break
            else:
                result = run(["python3", "-c", _CHECK_PROGRAM, staged, digest, size])
        if result["exit_code"]:
            raise RemoteError(TransportFailure.process_exit(
                code=("fly_exec.transfer_digest_mismatch" if result["exit_code"] == 65
                      else "remote.command_failed"),
                host=host.name, leg=leg, argv=["python3", "-c", "<push>"],
                exit_code=result["exit_code"], stderr=result["stderr"]))
        return staged

    def _exec_bounded(self, host, machine_id, command, *, timeout, leg, activity):
        if not command or not all(isinstance(item, str) and "\x00" not in item for item in command):
            raise ValueError("fly_exec.command_invalid")
        body: dict = {"command": list(command),
                      "timeout": max(1, min(int(timeout), EXEC_TIMEOUT_MAX_SECONDS))}
        # The API accepts integer seconds. The owning HTTP helper still has
        # the precise remaining deadline, including a final fractional second.
        if _body_bytes(body["command"]) > EXEC_BODY_MAX_BYTES:
            raise self._refused("fly_exec.payload_too_large", host, leg=leg,
                                detail=f"exec request over {EXEC_BODY_MAX_BYTES} bytes")
        if activity:
            self._activity[host.name] = self._clock()
        result = self._call(host, "POST", f"/machines/{machine_id}/exec", body, leg=leg)
        if (not isinstance(result, dict) or type(result.get("exit_code")) is not int
                or not isinstance(result.get("stdout", ""), str)
                or not isinstance(result.get("stderr", ""), str)):
            raise self._refused("fly_exec.exec_invalid_response", host, leg=leg)
        stdout, stderr = result.get("stdout", ""), result.get("stderr", "")
        if stderr.startswith("Unhandled rejection"):
            # The exec endpoint's own refusal, reported as a successful run.
            raise self._refused("fly_exec.exec_rejected", host, leg=leg, detail=stderr[:200])
        if len(stdout.encode("utf-8")) > EXEC_STDOUT_MAX_BYTES:
            raise self._refused("fly_exec.response_too_large", host, leg=leg,
                                detail=f"stdout over {EXEC_STDOUT_MAX_BYTES} bytes")
        return {"exit_code": result["exit_code"], "stdout": stdout, "stderr": stderr}

    def _checked(self, host: RemoteHost, machine_id: str, command: Sequence[str], *,
                 code: str = "remote.command_failed", leg: str = "transfer", **kwargs) -> dict:
        result = self._exec(host, machine_id, command, leg=leg, **kwargs)
        if result["exit_code"]:
            raise RemoteError(TransportFailure.process_exit(
                code=code, host=host.name, leg=leg, argv=command,
                exit_code=result["exit_code"], stderr=result["stderr"],
                stdout=result["stdout"]))
        return result

    # -- RemoteTransport protocol ------------------------------------------

    def probe(self, host: RemoteHost) -> dict:
        """Placement probe: policy, Machine state and image, engine canary.

        Never starts a Machine. A disabled kind, the cost ceiling, a missing
        token, an ambiguous or replaced Machine, or an image other than the
        pinned one each raise a typed ``RemoteError``.
        """
        facts = self.placement_guard(host)
        row = self._find_machine(host)
        if row is None:
            return {"reachable": True, "kind": "fly", "app": host.fly.app,
                    "machine_state": "absent", "create_on_first_use": True, **facts}
        row = self._check_image(host, row)
        state, machine_id = row.get("state"), str(row["id"])
        canary = {"status": "not_run", "reason": f"machine_{state}"}
        if state == "started":
            self.ledger.opened(host.fly.app, machine_id)
            if self._engine_canary is not None:
                canary = self._engine_canary(self, host, machine_id)
        return {"reachable": True, "kind": "fly", "app": host.fly.app,
                "machine_id": machine_id, "machine_state": state,
                "image": host.fly.image, "engine_canary": canary, **facts}

    def diagnose(self, host: RemoteHost) -> dict:
        """Doctor's report for one fly host, from the Machines API only.

        Unlike ``probe`` it reports the Machine even while placement is
        refused (disabled, cost ceiling, no repository access). It never
        starts a Machine; the engine canary runs only on a started one.
        """
        report = {"name": host.name, "kind": "fly", "app": host.fly.app,
                  "image": host.fly.image}
        refusal = None
        try:
            report.update(self.placement_guard(host))
        except RemoteError as exc:
            refusal = exc.code
        try:
            row = self._find_machine(host)
            if row is not None:
                row = self._check_image(host, row)
            state = row.get("state") if row is not None else "absent"
            canary = {"status": "not_run", "reason": f"machine_{state}"}
            if state == "started" and self._engine_canary is not None:
                canary = self._engine_canary(self, host, str(row["id"]))
        except RemoteError as exc:
            return {**report, "status": "unreachable", "reachable": False, "error": exc.code,
                    "engines": [{"engine": e, "status": "unreachable"} for e in host.engines]}
        status = {None: "healthy", "fly_exec.disabled": "disabled",
                  "fly_exec.cost_ceiling": "cost_ceiling"}.get(refusal, "placement_refused")
        return {**report, "status": status, "reachable": True, "machine_state": state,
                **({"machine_id": str(row["id"])} if row is not None else {}),
                **({"error": refusal} if refusal else {}),
                "engines": [{"engine": host.engines[0], **canary}]}

    def run(self, host: RemoteHost, argv: Sequence[str], *, timeout: float = 30,
            leg: str = "transfer") -> dict:
        with self.deadline(host, timeout, leg=leg):
            return self._checked(host, self.ensure_started(host), list(argv),
                                 timeout=self.remaining(timeout), leg=leg)

    def launch(self, host: RemoteHost, request: dict) -> dict:
        validate_launch_request(request)
        from .remote import _claude_launch_payload
        _claude_launch_payload(host, request)  # Refuse before Machine or provider work.
        engine = str(request.get("engine") or "")
        if engine not in host.engines:
            raise self._refused("remote.engine_unsupported", host,
                                leg="engine_initialization", engine=engine)
        self.placement_guard(host)
        lease = HostLease(self.state_root, host.name, monotonic=self._monotonic, sleep=self._sleep)
        if not lease.acquire(LAUNCH_LEASE_WAIT_SECONDS):
            raise self._refused("fly_exec.host_busy", host, leg="supervisor_boot", engine=engine,
                                detail="an Oracle turn or run holds this Machine's one sandbox identity")
        try:
            return self._launch_leased(host, request, engine, lease)
        except BaseException:
            lease.release()
            raise

    def _launch_leased(self, host: RemoteHost, request: dict, engine: str, lease: "HostLease") -> dict:
        machine_id = self.ensure_started(host)
        self._ensure_repository(host, machine_id)
        contained = self._containment(self, host, request)
        if (not isinstance(contained, dict) or not isinstance(contained.get("profile"), str)
                or not isinstance(contained.get("attestation"), dict)
                or not isinstance(contained.get("profile_binding"), str)):
            raise self._refused("fly_exec.containment_unavailable", host,
                                leg="containment_establishment", engine=engine,
                                detail="containment seam returned an invalid attestation")
        from .remote import _claude_launch_payload, CLAUDE_LAUNCH_PROGRAM
        payload = _claude_launch_payload(host, request)
        program = CLAUDE_LAUNCH_PROGRAM if "claude_permission" in request else _LAUNCH_PROGRAM
        run_dir = str(request["run_dir"])
        result = self._exec(host, machine_id, [
            "python3", "-I", "-B", "-c", program, run_dir, run_dir + "/launch.json",
            host.repository_path, contained["profile"],
            hashlib.sha256(payload.encode("ascii")).hexdigest()], stdin=payload,
            **({"secret": True} if "claude_permission" in request else {}))
        pid = result["stdout"].strip()
        if result["exit_code"] or not pid.isdigit():
            raise RemoteError(TransportFailure.process_exit(
                code=("fly_exec.transfer_digest_mismatch" if result["exit_code"] == 65
                      else "remote.launch_failed"),
                host=host.name, leg="transfer", engine=engine, argv=["python3", "-c", "<launch>"],
                exit_code=result["exit_code"], stderr=result["stderr"] or result["stdout"]))
        with self._leases_lock:
            self._run_leases[run_dir] = lease
            self._run_lease_pids[run_dir] = int(pid)
        return {"supervisor_pid": int(pid), "run_dir": run_dir, "machine_id": machine_id,
                "request_digest": request_digest(request),
                "containment": contained["attestation"],
                "profile_binding": contained["profile_binding"]}

    def _settle_run_lease(self, host: RemoteHost, run_dir: str, outcome: dict) -> None:
        """Let the host go once its run is no longer running on the Machine;
        while it still runs, re-take the lease a core restart dropped."""
        if isinstance(outcome, dict) and outcome.get("status") == "running":
            with self._leases_lock:
                if run_dir in self._run_leases:
                    return
                lease = HostLease(self.state_root, host.name,
                                  monotonic=self._monotonic, sleep=self._sleep)
                if lease.acquire(0.0):
                    self._run_leases[run_dir] = lease
            return
        with self._leases_lock:
            lease = self._run_leases.pop(run_dir, None)
            self._run_lease_pids.pop(run_dir, None)
        if lease is not None:
            lease.release()

    def reconcile_run_leases(self, hosts: Sequence[RemoteHost]) -> None:
        """Release the run leases this process holds for runs that left
        their Machine. Only the process that launched a run holds its lease,
        but only the worker's housekeeping reconciled, and only its own: a
        run the Brain process launched kept fly-claude locked after it ended
        (2026-10-30)."""
        for host in hosts:
            if host.kind != "fly":
                continue
            try:
                self._reconcile_run_leases(host)
            except RemoteError:
                continue  # unobservable: keep the lease until the next tick

    def _reconcile_run_leases(self, host: RemoteHost) -> None:
        """Release run leases whose run no longer lives on the Machine.

        A run that fails before the service polls it again (2026-10-25:
        a command failure right after launch) never reaches the poll that
        would let the host go; the lease then blocks every turn and keeps
        the Machine up. The housekeeping tick asks the Machine instead.
        """
        with self._leases_lock:
            held = [(run_dir, pid) for run_dir, pid in self._run_lease_pids.items()
                    if run_dir in self._run_leases
                    and self._run_leases[run_dir].path.name == f"{host.name}.lock"]
        if not held:
            return
        machine_id = self._started_machine(host)
        for run_dir, pid in held:
            if machine_id is None:
                self._settle_run_lease(host, run_dir, {"status": "lost"})
                continue
            try:
                result = self._exec(host, machine_id, [
                    "python3", "-c", _POLL_PROGRAM, run_dir, str(pid)], activity=False)
                outcome = json.loads(result["stdout"]) if not result["exit_code"] else None
            except (RemoteError, ValueError):
                continue  # unobservable: keep the lease until the next tick
            if isinstance(outcome, dict):
                self._settle_run_lease(host, run_dir, outcome)

    # -- Repository access -------------------------------------------------

    def _ensure_repository(self, host: RemoteHost, machine_id: str, origin: str = "") -> None:
        """Create ``repository_path`` as an empty Git repository when absent
        (on the root filesystem it is gone after every start; under ``/data``
        it persists on the volume) and, with ``origin``, bind its origin: the
        credential-free HTTPS URL of the core's GitHub origin. A clone naming
        another origin is refused, and so is a filesystem with less than the
        floor free: a placement there would fail later with a full disk."""
        result = self._exec(host, machine_id, [
            "python3", "-c", _REPOSITORY_PROGRAM, host.repository_path, origin])
        if result["exit_code"] == 67:
            raise self._refused("fly_exec.repository_origin_mismatch", host,
                                detail=redact_secret_material(result["stdout"])[:200])
        if result["exit_code"]:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.command_failed", host=host.name, leg="transfer",
                argv=["python3", "-c", "<repository>"], exit_code=result["exit_code"],
                stderr=result["stderr"]))
        try:
            free = int(json.loads(result["stdout"])["free_bytes"])
        except (ValueError, TypeError, KeyError):
            raise self._refused("fly_exec.volume_unobservable", host,
                                detail=host.repository_path) from None
        if free < self._volume_floor:
            free = self._housekeep(host, machine_id, free)
        if free < self._volume_floor:
            raise self._refused("fly_exec.volume_below_floor", host,
                                detail=f"{free} bytes free under {host.repository_path}; "
                                       f"floor {self._volume_floor}")

    def _housekeep(self, host: RemoteHost, machine_id: str, free: int) -> int:
        """Reclaim settled run worktrees and repack the mirror, detached on
        the Machine and watched in bounded calls; returns the free bytes
        measured afterwards (the given value when nothing was learned)."""
        remote_state = _remote_state(host)
        directory = f"{remote_state}/housekeeping"
        with self.deadline(host, HOUSEKEEPING_TIMEOUT_SECONDS, "fly_exec.housekeeping_timeout"):
            started = self._exec(host, machine_id, [
                "python3", "-c", _HOUSEKEEPING_START_PROGRAM, host.repository_path,
                remote_state, directory, str(STALE_RUN_SECONDS)], timeout=30)
            if started["exit_code"]:
                return free
            while True:
                waited = self._exec(host, machine_id, [
                    "python3", "-c", _FETCH_WAIT_PROGRAM, directory, str(self.remaining(FETCH_WAIT_SECONDS))],
                    timeout=self.remaining(FETCH_WAIT_SECONDS + 10))
                try:
                    status = json.loads(waited["stdout"])
                except ValueError:
                    return free
                if not isinstance(status, dict):
                    return free
                if not status.get("running"):
                    break
                self._sleep(min(self._poll_seconds, self.remaining()))
        measured = status.get("free_bytes")
        return int(measured) if isinstance(measured, int) else free

    def prepare_checkout(self, host: RemoteHost, *, origin: str, base_commit: str,
                         branch: str, worktree: str, remote_state: str,
                         bundle: bytes, required: Sequence[str] = ()) -> dict:
        """The Fly form of the service's prep step, in bounded exec calls.

        ``bundle`` is a Git bundle of the core's checkout (``repository_bundle``),
        or a callable that builds one leaving out the commits it is given. A
        callable first asks the worker what it holds: nothing is sent when it
        already has the base commit, otherwise only what its newest tips do
        not reach, and a failed incremental fetch retries once in full.
        ``required`` names more commits the run needs, such as a retained
        candidate another worker made: a worker holding the base but not one
        of them still gets the incremental bundle. The
        bundle is staged on the Machine (``push_bytes``), fetched by a
        detached process watched in bounded exec calls, then deleted. The
        fetch as a whole is bounded by ``FETCH_TIMEOUT_SECONDS``.
        """
        lease = HostLease(self.state_root, host.name, monotonic=self._monotonic, sleep=self._sleep)
        if not lease.acquire(LAUNCH_LEASE_WAIT_SECONDS):
            raise self._refused("fly_exec.host_busy", host, leg="transfer",
                                detail="another holder is preparing or using this Machine")
        try:
            with self.deadline(host, FETCH_TIMEOUT_SECONDS, "fly_exec.fetch_timeout"):
                return self._prepare_checkout(host, origin=origin, base_commit=base_commit,
                    branch=branch, worktree=worktree, remote_state=remote_state, bundle=bundle,
                    required=required)
        finally:
            lease.release()

    def _prepare_checkout(self, host, *, origin, base_commit, branch,
                          worktree, remote_state, bundle, required=()):
        _full_name, fetch_url = github_fetch_url(origin, host=host.name)
        machine_id = self.ensure_started(host)
        self._ensure_repository(host, machine_id, fetch_url)
        fetch_dir = f"{remote_state}/fetch/{hashlib.sha256(branch.encode()).hexdigest()[:16]}"
        if not callable(bundle):
            self._fetch_bundle(host, machine_id, bundle, fetch_dir)
        else:
            held = self._held_tips(host, machine_id, base_commit, required)
            if held is not None:
                try:
                    self._fetch_bundle(host, machine_id, bundle(held), fetch_dir)
                except RemoteError:
                    if not held:
                        raise
                    self._fetch_bundle(host, machine_id, bundle(()), fetch_dir)
        return self._checked(host, machine_id, [
            "/bin/sh", "-c",
            "set -eu; cd \"$1\"; git cat-file -e \"$2^{commit}\"; "
            "mkdir -p \"$4/worktrees\" \"$4/runs\"; "
            "git worktree add -b \"$3\" \"$5\" \"$2\"; "
            "test \"$(git -C \"$5\" rev-parse HEAD)\" = \"$2\"", "--",
            host.repository_path, base_commit, branch, remote_state, worktree],
            timeout=EXEC_TIMEOUT_MAX_SECONDS)

    def _held_tips(self, host, machine_id, base_commit, required=()):
        """None when the worker already has ``base_commit`` and every
        ``required`` commit, else its newest fetched tips."""
        result = self._checked(host, machine_id, [
            "/bin/sh", "-c",
            "cd \"$1\" || exit 1; count=\"$2\"; shift 2; for commit in \"$@\"; do "
            "git cat-file -e \"$commit^{commit}\" 2>/dev/null || { "
            "git for-each-ref --sort=-committerdate --count=\"$count\" "
            "--format='%(objectname)' refs/agentos/core/; exit 0; }; done; echo held", "--",
            host.repository_path, str(HELD_TIPS), base_commit, *required], timeout=30)
        lines = str(result["stdout"]).split()
        if lines == ["held"]:
            return None
        return [line for line in dict.fromkeys(lines) if _COMMIT.fullmatch(line)][:HELD_TIPS]

    def _fetch_bundle(self, host, machine_id, bundle, fetch_dir):
        def scrub(text: str) -> str:
            return redact_secret_material(str(text))[-400:]
        staged = self._push(host, machine_id, bundle, None, "transfer")
        started = self._exec(host, machine_id, [
            "python3", "-c", _FETCH_START_PROGRAM, host.repository_path, staged, fetch_dir,
            str(self.remaining(FETCH_TIMEOUT_SECONDS))], timeout=30)
        if started["exit_code"]:
            raise self._refused("fly_exec.fetch_failed", host,
                                detail=scrub(started["stderr"] or started["stdout"]))
        while True:
            waited = self._exec(host, machine_id, [
                "python3", "-c", _FETCH_WAIT_PROGRAM, fetch_dir, str(self.remaining(FETCH_WAIT_SECONDS))],
                timeout=self.remaining(FETCH_WAIT_SECONDS + 10))
            try:
                status = json.loads(waited["stdout"])
            except ValueError:
                status = None
            if not isinstance(status, dict):
                raise self._refused("fly_exec.fetch_failed", host, detail="unreadable fetch status")
            if not status.get("running"):
                break
            self._sleep(min(self._poll_seconds, self.remaining()))
        if status.get("exit_code") != 0:
            raise self._refused("fly_exec.fetch_failed", host,
                                detail=scrub(status.get("stderr_tail", "")))

    def poll(self, host: RemoteHost, location: dict) -> dict:
        run_dir = _absolute(location.get("run_dir"), "remote.run_dir_invalid")
        machine_id = self._started_machine(host)
        if machine_id is None or machine_id != location.get("machine_id", machine_id):
            # A stopped Machine cannot be observed without starting it, and a
            # replaced one is another Machine. A Machine restarted in place
            # keeps its id: with the run directory on the volume it reports
            # the recorded outcome; on the root filesystem the poll program
            # finds nothing and reports the run lost.
            outcome = {"status": "lost", "reason": "fly_exec.machine_not_started"}
            self._settle_run_lease(host, run_dir, outcome)
            return outcome
        result = self._checked(host, machine_id, [
            "python3", "-c", _POLL_PROGRAM, run_dir, str(int(location["supervisor_pid"]))],
            leg="supervisor_boot")
        try:
            outcome = json.loads(result["stdout"])
        except json.JSONDecodeError:
            raise self._refused("remote.poll_invalid", host, leg="supervisor_boot") from None
        self._settle_run_lease(host, run_dir, outcome)
        return outcome

    def cancel(self, host: RemoteHost, location: dict) -> dict:
        run_dir = _absolute(location.get("run_dir"), "remote.run_dir_invalid")
        self._settle_run_lease(host, run_dir, {"status": "cancelled"})
        machine_id = self._started_machine(host)
        if machine_id is None:
            return {"exit_code": 0, "stdout": "", "stderr": "", "machine_state": "not_started"}
        return self._checked(host, machine_id, ["python3", "-c", _CANCEL_PROGRAM, run_dir])

    def observe_candidate(self, host: RemoteHost, worktree: str, base_commit: str, *,
                          max_diff_bytes: int = 131072) -> dict:
        worktree = _absolute(worktree, "remote.worktree_invalid")
        if not re.fullmatch(r"[0-9a-f]{40}", base_commit):
            raise self._refused("remote.base_invalid", host, leg="artifact_handshake")
        machine_id = self._require_started(host, "artifact_handshake")
        result = self._checked(host, machine_id, [
            *ROOT_GIT_OWNER_ENV, "python3", "-c", OBSERVE_CANDIDATE_PROGRAM, worktree,
            base_commit, str(max_diff_bytes)], leg="artifact_handshake")
        try:
            return json.loads(result["stdout"])
        except json.JSONDecodeError:
            raise self._refused("remote.observation_invalid", host, leg="artifact_handshake") from None

    def _pull(self, host: RemoteHost, machine_id: str, announced: dict, *, limit: int,
              too_large: str, marker: str = "") -> bytes:
        """Read one staged file in bounded chunks; verify size and digest."""
        stage_root = _remote_state(host) + "/transfer"
        path, size, digest = announced.get("path"), announced.get("bytes"), announced.get("sha256")
        if (not isinstance(path, str) or not path.startswith(stage_root + "/")
                or ".." in PurePosixPath(path).parts or type(size) is not int or size < 0
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise self._refused("fly_exec.transfer_invalid", host, leg="artifact_handshake")
        verified = False
        try:
            if size > limit:
                raise self._refused(too_large, host, leg="artifact_handshake", detail=str(size))
            chunks = []
            for offset in range(0, size, TRANSFER_CHUNK_BYTES):
                length = min(TRANSFER_CHUNK_BYTES, size - offset)
                result = self._checked(host, machine_id, [
                    "python3", "-c", _READ_PROGRAM, path, str(offset), str(length)],
                    code="remote.artifact_sync_failed", leg="artifact_handshake")
                try:
                    chunk = base64.b64decode(result["stdout"].strip(), validate=True)
                except ValueError:
                    chunk = b""
                if len(chunk) != length:
                    raise self._refused("fly_exec.transfer_digest_mismatch", host,
                                        leg="artifact_handshake", detail=f"chunk at {offset}")
                chunks.append(chunk)
            data = b"".join(chunks)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise self._refused("fly_exec.transfer_digest_mismatch", host,
                                    leg="artifact_handshake", detail="received bytes differ")
            verified = True
            return data
        finally:
            try:  # Staging cleanup is best effort; it never masks the verdict.
                self._exec(host, machine_id, [
                    "python3", "-c", _FINISH_PROGRAM, os.path.dirname(path),
                    marker if verified else ""])
            except RemoteError:
                pass

    def read_candidate_bundle(self, host: RemoteHost, repository: str, branch: str, base: str,
                              head: str, *, limit: int = MAX_BUNDLE_BYTES) -> bytes:
        """The candidate branch as git bundle bytes, digest-verified on arrival."""
        _absolute(repository, "remote.repository_invalid")
        machine_id = self._require_started(host, "artifact_handshake")
        result = self._checked(host, machine_id, [
            "python3", "-c", _BUNDLE_PROGRAM, repository, branch, base, head,
            _remote_state(host) + "/transfer"], code="remote.candidate_bundle_failed",
            leg="artifact_handshake", timeout=EXEC_TIMEOUT_MAX_SECONDS)
        marker = (_remote_state(host) + "/collected/"
                  + hashlib.sha256(branch.encode("utf-8")).hexdigest())
        return self._pull(host, machine_id, _announcement(host, result),
                          limit=limit, too_large="remote.candidate_bundle_too_large",
                          marker=marker)

    def sync_artifacts(self, host: RemoteHost, remote_dir: str, local_dir: Path, *,
                       max_bytes: int = MAX_SYNC_BYTES) -> dict:
        remote_dir = _absolute(remote_dir, "remote.run_dir_invalid")
        machine_id = self._require_started(host, "artifact_handshake")
        result = self._checked(host, machine_id, [
            "python3", "-c", _TAR_PROGRAM, remote_dir, _remote_state(host) + "/transfer",
            str(max_bytes)], code="remote.artifact_sync_failed", leg="artifact_handshake",
            timeout=EXEC_TIMEOUT_MAX_SECONDS)
        announced = _announcement(host, result)
        if announced.get("refused"):
            raise self._refused("remote.artifacts_too_large", host, leg="artifact_handshake",
                                detail=artifact_size_detail(announced.get("content_bytes"),
                                                            max_bytes, announced.get("largest")))
        data = self._pull(host, machine_id, announced, limit=max_bytes,
                          too_large="remote.artifacts_too_large")
        local_dir.mkdir(parents=True, exist_ok=True)
        actual = _extract_tar(host, data, local_dir, max_bytes)
        return {"bytes": actual, "method": "fly-exec-tar", "sha256": announced["sha256"]}

    def transfer_branch(self, host: RemoteHost, repository: str, branch: str, head: str) -> dict:
        # A Fly worker holds no Git push credential; candidates return as bundles.
        raise self._refused("fly_exec.branch_transfer_unsupported", host)

    def reclaim(self, host: RemoteHost, worktree: str, run_dir: str) -> dict:
        worktree = _absolute(worktree, "remote.worktree_invalid")
        run_dir = _absolute(run_dir, "remote.run_dir_invalid")
        machine_id = self._started_machine(host)
        if machine_id is None:
            return {"reclaimed": [], "machine_state": "not_started"}
        self._checked(host, machine_id, ["python3", "-c", _RECLAIM_PROGRAM, worktree, run_dir])
        return {"reclaimed": [worktree, run_dir]}


def _remote_state(host: RemoteHost) -> str:
    return f"{host.repository_path}/.agentos-remote"


def _announcement(host: RemoteHost, result: dict) -> dict:
    try:
        announced = json.loads(result["stdout"])
    except json.JSONDecodeError:
        announced = None
    if not isinstance(announced, dict):
        raise RemoteError(TransportFailure.refused(
            code="fly_exec.transfer_invalid", host=host.name, leg="artifact_handshake"))
    return announced


def _extract_tar(host: RemoteHost, data: bytes, local_dir: Path, max_bytes: int) -> int:
    """Extract regular files only, inside ``local_dir``, within ``max_bytes``."""
    def refuse(detail: str) -> RemoteError:
        return RemoteError(TransportFailure.refused(
            code="fly_exec.transfer_invalid", host=host.name, leg="artifact_handshake",
            detail=detail))
    with tempfile.TemporaryDirectory(prefix="agentos-fly-artifacts-") as scratch:
        archive = Path(scratch) / "artifacts.tar"
        archive.write_bytes(data)
        try:
            with tarfile.open(archive, "r:") as tar:
                members = tar.getmembers()
                total = 0
                for member in members:
                    parts = PurePosixPath(member.name).parts
                    if (not member.isreg() or not parts or PurePosixPath(member.name).is_absolute()
                            or ".." in parts):
                        raise refuse(f"member {member.name[:80]!r}")
                    total += member.size
                if total > max_bytes:
                    raise RemoteError(TransportFailure.refused(
                        code="remote.artifacts_too_large", host=host.name,
                        leg="artifact_handshake", detail=artifact_size_detail(
                            total, max_bytes, [(member.name, member.size) for member in members])))
                tar.extractall(local_dir, members=members, filter="data")
        except tarfile.TarError as exc:
            raise refuse(type(exc).__name__) from None
    return total


PLANNING_TURN_SCHEMA = "agentos.fly-planning-turn.v1"
PLANNING_OUTPUT_MAX_BYTES = 64 * 1024 * 1024
_PLANNING_LAUNCH = (
    "from agentos.runner.fly_exec import _launch_planning_turn; import json,sys; "
    "_launch_planning_turn(sys.argv[1],json.load(sys.stdin))")
_PLANNING_POLL = (
    "from agentos.runner.fly_exec import _poll_planning_turn; import json,sys; "
    "print(json.dumps(_poll_planning_turn(sys.argv[1],json.load(sys.stdin),sys.argv[2])))")


def _atomic_turn_json(path: Path, value: dict) -> None:
    """Publish one durable document, including its directory entry."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(16))
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _planning_outcome(status: object) -> dict:
    if not isinstance(status, dict):
        raise ValueError("invalid planning outcome")
    if isinstance(status.get("error"), str) and status["error"]:
        return {"status": "failed", "error": status["error"]}
    code = status.get("exit_code")
    if type(code) is not int or not 0 <= code <= 255 or "error" in status:
        raise ValueError("incomplete planning outcome")
    return {"status": "succeeded" if code == 0 else "failed", "exit_code": code}


class FlyPlanningTurns:
    """Durable, opt-in Oracle process boundary; no planning job dispatch.

    Call launch with a stable request_id and the Oracle request fields
    (engine, argv, prompt, files, session_key). Poll and collect need only
    that id and the same registered host. Records must survive the caller.
    Once reserved, an id is never launched again, even if staging or the
    launch response is lost. Unknown launches require polling, not retrying.
    """

    def __init__(self, fly: FlyExecTransport, records: Path | None = None):
        self.fly = fly
        self.records = Path(records) if records is not None else fly.state_root / "planning-turns"

    def _path(self, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
            raise ValueError("invalid planning request identity")
        return self.records / (hashlib.sha256(request_id.encode()).hexdigest() + ".json")

    @contextmanager
    def _locked(self, host, request_id, seconds):
        lease = HostLease(self.records, self._path(request_id).stem,
                          monotonic=self.fly._monotonic, sleep=self.fly._sleep)
        if not lease.acquire(min(seconds, EXEC_TIMEOUT_MAX_SECONDS)):
            raise self.fly._refused("fly_exec.turn_busy", host)
        try:
            yield self._path(request_id)
        finally:
            lease.release()

    def _read(self, host, path):
        record = json.loads(path.read_text())
        binding = record["binding"]
        if (binding["schema"] != PLANNING_TURN_SCHEMA or binding["host"] != host.name
                or binding["app"] != host.fly.app or binding["repository"] != host.repository_path
                or binding["engine"] not in host.engines):
            raise self.fly._refused("fly_exec.turn_binding_conflict", host)
        return record

    def launch(self, host, request_id, request, snapshot: bytes, *, timeout_seconds=900) -> dict:
        """Reserve identity before remote effects; launch at most once."""
        from ..oracle.remote_turn import SNAPSHOT_LIMIT, TURN_INPUT_LIMIT, turn_key
        if host.kind != "fly" or request.get("engine") not in host.engines:
            raise self.fly._refused("remote.engine_unsupported", host)
        if (set(request) != {"engine", "argv", "prompt", "files", "session_key"}
                or not isinstance(request["argv"], list) or not request["argv"]
                or not all(isinstance(arg, str) for arg in request["argv"])
                or request["argv"][0] not in (request["engine"], f"/usr/local/bin/{request['engine']}")
                or not isinstance(request["prompt"], str) or not isinstance(request["files"], dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in request["files"].items())
                or not (request["session_key"] is None or isinstance(request["session_key"], str))):
            raise ValueError("invalid planning request")
        if (not isinstance(snapshot, bytes) or len(snapshot) > SNAPSHOT_LIMIT
                or not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= TURN_LIVE_SECONDS):
            raise ValueError("invalid planning turn bounds")
        request = {**request, "argv": [f"/usr/local/bin/{request['engine']}", *request["argv"][1:]]}
        binding = {"schema": PLANNING_TURN_SCHEMA, "request_id": request_id,
                   "request_sha256": turn_key(request, snapshot), "engine": request["engine"],
                   "snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
                   "host": host.name, "app": host.fly.app, "repository": host.repository_path,
                   "seconds": timeout_seconds}
        with self.fly.deadline(host, EXEC_TIMEOUT_MAX_SECONDS):
            with self._locked(host, request_id, EXEC_TIMEOUT_MAX_SECONDS) as path:
                if path.exists():
                    record = self._read(host, path)
                    if any(record["binding"].get(k) != v for k, v in binding.items()):
                        raise self.fly._refused("fly_exec.turn_binding_conflict", host)
                    return record
                self.fly.placement_guard(host, repository_required=False)
                lease = self.fly.planning_host_lease(host)
                if not lease.acquire(self.fly.remaining(LAUNCH_LEASE_WAIT_SECONDS)):
                    raise self.fly._refused("fly_exec.host_busy", host)
                try:
                    machine = self.fly.ensure_started(host, create=False, repository_required=False)
                    root = _remote_state(host) + "/planning-turns/" + secrets.token_hex(16)
                    payload = {**request, "repository_path": host.repository_path, "seconds": timeout_seconds}
                    payload["argv"] = [arg.replace("@@turn-root@@", root) for arg in payload["argv"]]
                    data = json.dumps(payload).encode()
                    if len(data) > TURN_INPUT_LIMIT:
                        raise ValueError("planning inputs too large")
                    binding.update(machine=machine, root=root,
                                   payload_sha256=hashlib.sha256(data).hexdigest())
                    record = {"binding": binding, "phase": "launch_unknown"}
                    _atomic_turn_json(path, record)
                    self.fly.push_bytes(host, machine, snapshot, path=root + "/snapshot.tar.gz",
                                        timeout=self.fly.remaining())
                    self.fly.push_bytes(host, machine, data, path=root + "/request.bytes",
                                        timeout=self.fly.remaining())
                    self.fly._checked(host, machine, ["python3", "-c", _PLANNING_LAUNCH, root],
                                      stdin=json.dumps(binding), timeout=self.fly.remaining())
                    record["phase"] = "launched"
                    _atomic_turn_json(path, record)
                    return record
                finally:
                    lease.release()

    def poll(self, host, request_id, *, timeout_seconds=30) -> dict:
        """One bounded observation; terminal output is committed with outcome."""
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= EXEC_TIMEOUT_MAX_SECONDS:
            raise ValueError("invalid planning poll bounds")
        with self.fly.deadline(host, timeout_seconds):
            with self._locked(host, request_id, timeout_seconds) as path:
                record = self._read(host, path)
                if record.get("phase") == "collected":
                    return record
                binding = record["binding"]
                machine = self.fly._started_machine(host)
                if machine != binding["machine"]:
                    raise self.fly._refused("fly_exec.turn_unobservable", host)
                result = self.fly._checked(host, machine, [
                    "python3", "-c", _PLANNING_POLL, binding["root"], _remote_state(host) + "/transfer"],
                    stdin=json.dumps(binding), timeout=self.fly.remaining())
                announced = _announcement(host, result)
                if announced.get("running") is True:
                    return record
                data = self.fly._pull(host, machine, announced, limit=PLANNING_OUTPUT_MAX_BYTES,
                                      too_large="fly_exec.turn_output_too_large")
                try:
                    collected = json.loads(data)
                    if (collected["binding"] != binding
                            or collected["outcome"] != _planning_outcome(collected["status"])
                            or not isinstance(collected["stdout"], str)
                            or not isinstance(collected["stderr"], str)):
                        raise ValueError("invalid planning result")
                except (ValueError, KeyError, TypeError):
                    raise self.fly._refused("fly_exec.turn_result_invalid", host) from None
                record = {"binding": binding, "phase": "collected", "result": collected}
                _atomic_turn_json(path, record)
                try:
                    self.fly._checked(host, machine, ["python3", "-c",
                        "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                        binding["root"] + "/collected"], timeout=self.fly.remaining())
                except RemoteError:
                    pass  # The durable local result is already committed.
                return record

    def collect(self, host, request_id, *, timeout_seconds=30) -> dict | None:
        """Return the complete terminal result, or None while unobserved/running."""
        return self.poll(host, request_id, timeout_seconds=timeout_seconds).get("result")


def _planning_start_waiter(root, seconds):
    from ..oracle.remote_turn import _WAITER
    subprocess.Popen(["python3", "-c", _WAITER, str(root), str(seconds)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def _launch_planning_turn(root, binding):
    """Worker-side launch fence survives a lost Machines API response."""
    root = Path(root)
    data = (root / "request.bytes").read_bytes()
    snapshot = (root / "snapshot.tar.gz").read_bytes()
    if (hashlib.sha256(data).hexdigest() != binding["payload_sha256"]
            or hashlib.sha256(snapshot).hexdigest() != binding["snapshot_sha256"]):
        raise ValueError("planning input digest mismatch")
    request = json.loads(data)
    if request["engine"] != binding["engine"]:
        raise ValueError("planning engine mismatch")
    claim = root / "launch-claim"
    try:
        claim.mkdir(mode=0o700)
    except FileExistsError:
        if json.loads((root / "binding.json").read_text()) != binding:
            raise ValueError("planning binding mismatch")
        return
    _atomic_turn_json(root / "binding.json", binding)
    _atomic_turn_json(root / "request.json", request)
    _planning_start_waiter(root, request["seconds"])


def _poll_planning_turn(root, binding, stage):
    """Freeze terminal output and outcome together, then use bounded transfer."""
    root = Path(root)
    if json.loads((root / "binding.json").read_text()) != binding:
        raise ValueError("planning binding mismatch")
    frozen = root / "result.json"
    if not frozen.exists():
        status_path = root / "status.json"
        if not status_path.exists():
            return {"running": True}
        status = json.loads(status_path.read_text())
        outcome = _planning_outcome(status)
        output = {}
        for name in ("stdout", "stderr"):
            path = root / name
            # A provider exit requires both final streams. Worker errors can
            # occur before either stream exists and are always failed.
            if not path.exists() and "error" in outcome:
                output[name] = ""
                continue
            with path.open("rb") as stream:
                data = stream.read(PLANNING_OUTPUT_MAX_BYTES + 1)
            if len(data) > PLANNING_OUTPUT_MAX_BYTES:
                raise ValueError("planning output too large")
            output[name] = data.decode("utf-8")
        _atomic_turn_json(frozen, {"binding": binding, "status": status, "outcome": outcome, **output})
    data = frozen.read_bytes()
    if len(data) > PLANNING_OUTPUT_MAX_BYTES:
        raise ValueError("planning result too large")
    Path(stage).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="planning-", dir=stage)) / "result.json"
    path.write_bytes(data)
    return {"path": str(path), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


class HostRoutingTransport:
    """One ``RemoteTransport`` for the service: ssh hosts keep the SSH lane,
    fly hosts use ``FlyExecTransport`` (built on first use)."""

    def __init__(self, ssh, fly_factory: Callable[[], FlyExecTransport]) -> None:
        self.ssh, self._fly_factory, self._fly = ssh, fly_factory, None

    @property
    def fly(self) -> FlyExecTransport:
        if self._fly is None:
            self._fly = self._fly_factory()
        return self._fly

    def _for(self, host: RemoteHost):
        return self.fly if host.kind == "fly" else self.ssh

    def probe(self, host):
        return self._for(host).probe(host)

    def run(self, host, argv, *, timeout=30, leg="transfer"):
        return self._for(host).run(host, argv, timeout=timeout, leg=leg)

    def launch(self, host, request):
        return self._for(host).launch(host, request)

    def poll(self, host, location):
        return self._for(host).poll(host, location)

    def cancel(self, host, location):
        return self._for(host).cancel(host, location)

    def observe_candidate(self, host, worktree, base_commit, *, max_diff_bytes=131072):
        return self._for(host).observe_candidate(
            host, worktree, base_commit, max_diff_bytes=max_diff_bytes)

    def sync_artifacts(self, host, remote_dir, local_dir, *, max_bytes=MAX_SYNC_BYTES):
        return self._for(host).sync_artifacts(host, remote_dir, local_dir, max_bytes=max_bytes)

    def transfer_branch(self, host, repository, branch, head):
        return self._for(host).transfer_branch(host, repository, branch, head)

    def reclaim(self, host, worktree, run_dir):
        return self._for(host).reclaim(host, worktree, run_dir)

    def prepare_checkout(self, host, **facts):
        return self.fly.prepare_checkout(host, **facts)

    def diagnose_fly(self, host):
        return self.fly.diagnose(host)

    def read_candidate_bundle(self, host, repository, branch, base, head):
        if host.kind != "fly":
            return None
        return self.fly.read_candidate_bundle(host, repository, branch, base, head)

    def stop_idle(self, hosts: Sequence[RemoteHost]) -> list[dict]:
        fly_hosts = [host for host in hosts if host.kind == "fly"]
        return self.fly.stop_idle(fly_hosts) if fly_hosts else []

    def reconcile_run_leases(self, hosts: Sequence[RemoteHost]) -> None:
        # A process that never built its Fly lane launched no run there.
        if self._fly is not None:
            self._fly.reconcile_run_leases(hosts)


#: A full commit hash in a mission's text.
_NAMED_COMMIT = re.compile(r"\b[0-9a-f]{40}\b")


def named_commits(root: str, mission, base_commit: str) -> tuple[str, ...]:
    """Commits the mission's text names that the core's checkout holds.

    A corrective re-plan starts from a retained candidate that another
    worker made; only the core carries it (``refs/agentos/incoming``). A
    worker that already held the base got no bundle and could not find it
    (01M67W003Y, 2026-10-31).
    """
    if not isinstance(mission, Mapping):
        return ()
    text = json.dumps([mission[key] for key in ("goal", "outcome", "included_scope", "success_criteria")
                       if key in mission])
    found = [commit for commit in dict.fromkeys(_NAMED_COMMIT.findall(text))
             if commit != base_commit and subprocess.run(
                 ["git", "-C", str(root), "cat-file", "-e", f"{commit}^{{commit}}"],
                 capture_output=True, timeout=30, check=False).returncode == 0]
    return tuple(found[:8])


def prepare_remote_checkout(service, host: RemoteHost, prep: list[str], *, origin: str,
                            repository: dict, branch: str, worktree: str,
                            remote_state: str, mission=None, start_commit: str | None = None) -> dict:
    """The service's prep step: the SSH lane runs ``prep`` as before; a Fly
    worker fetches from a bundle of the core's own checkout, which also
    carries any commit ``mission`` names (``named_commits``). A pinned
    re-issue start must descend from the base before either lane resets."""
    if host.kind != "fly":
        prepared = service.remote_transport.run(host, prep, timeout=120)
    else:
        fly = getattr(service.remote_transport, "fly", None)
        if fly is None:
            raise RemoteError(TransportFailure.refused(
                code="fly_exec.transport_unavailable", host=host.name, leg="transfer"))
        base_commit = str(repository["base_commit"])
        required = named_commits(repository["root"], mission, base_commit)
        if start_commit is not None:
            required = (*required, start_commit)
        prepared = fly.prepare_checkout(
            host, origin=origin, base_commit=base_commit, branch=branch, worktree=worktree,
            remote_state=remote_state, required=required,
            bundle=lambda held: repository_bundle(str(repository["root"]), base_commit,
                                                  host=host.name, exclude=held))
    if start_commit is not None:
        from .worktrees import WorktreeError
        try:
            return service.remote_transport.run(host, [
                "/bin/sh", "-c", "set -eu; cd \"$1\"; "
                "git cat-file -e \"$3^{commit}\"; "
                "git merge-base --is-ancestor \"$2\" \"$3\"; "
                "git reset --hard \"$3\"", "--",
                worktree, str(repository["base_commit"]), start_commit], timeout=120)
        except RemoteError as exc:
            raise WorktreeError("gate_reissue.textual_conflicts", str(exc)) from exc
    return prepared


def default_remote_transport(state_root: Path | str):
    """The service's transport: the SSH lane plus the Fly lane by host kind."""
    from .remote import SSHTransport
    return HostRoutingTransport(SSHTransport(), lambda: FlyExecTransport(state_root=state_root))


def remote_only_states(engines, state_root: Path | str, graph) -> dict[str, tuple[str, str]]:
    """Capability evidence for engines with no local CLI, from their Fly hosts.

    A host parked by the placement launch canary (``remote_pool_health``)
    counts as unhealthy; ``graph`` None skips that read.
    """
    from ..remote_pool_health import parked
    from .adapter import is_remote_only
    from .remote import hosts_registry_identity
    names = sorted(name for name, adapter in engines.items() if is_remote_only(adapter))
    if not names or not _policy_value(ENABLED_KEY):
        return dict.fromkeys(names, ("unavailable", "fly_exec_disabled"))
    try:
        hosts = load_hosts(state_root)
    except HostConfigError:
        hosts = ()
    identity = hosts_registry_identity(hosts)
    states = {}
    for name in names:
        offering = [host.name for host in hosts if host.kind == "fly" and name in host.engines]
        if not offering:
            states[name] = ("unavailable", "fly_host_missing")
        elif graph is not None and all(parked(graph, host, name, identity) for host in offering):
            states[name] = ("unhealthy", "fly_host_parked")
        else:
            states[name] = ("available", "fly_host_available")
    return states


def stop_idle_hosts(service) -> list[dict]:
    """Housekeeping tick: stop idle Fly Machines of the live registry."""
    stopper = getattr(getattr(service, "remote_transport", None), "stop_idle", None)
    if stopper is None or getattr(service, "state_root", None) is None:
        return []
    try:
        hosts = load_hosts(service.state_root)
    except HostConfigError:
        return []
    return stopper(hosts)


def release_finished_runs(state_root: Path | str, hosts: Sequence[RemoteHost]) -> None:
    """Release this process's leases on ``hosts`` for runs that left their Machine.

    On 2026-11-06 the Brain approved two Builds, launched their runs, then
    waited 15 minutes for the hosts their finished runs still held: its
    driver reconciles only between turns, so a turn never saw them end.
    """
    root = Path(state_root)
    for transport in list(_TRANSPORTS):
        if transport.state_root == root:
            transport.reconcile_run_leases(hosts)


def reconcile_run_leases(service) -> None:
    """Release the leases of runs this process launched once they leave
    their Machine. The Brain process launches runs from its progress pass
    and runs no housekeeping tick, so its driver calls this."""
    reconcile = getattr(getattr(service, "remote_transport", None), "reconcile_run_leases", None)
    if reconcile is None or getattr(service, "state_root", None) is None:
        return
    try:
        hosts = load_hosts(service.state_root)
    except HostConfigError:
        return
    reconcile(hosts)


def cost_ceiling_card(service, hosts: Sequence[RemoteHost]) -> dict | None:
    """Page the owner once per UTC day when the Machine-minutes ceiling is hit.

    Plan 5b step 5. Reuses the operator-attention card path
    (``system_health.page_condition``): the card's episode names the UTC
    day, so a whole day at the ceiling keeps one card, and the next day at
    the ceiling raises a new one. An unreadable ledger counts as the
    ceiling, as it does for placement.
    """
    fly = getattr(getattr(service, "remote_transport", None), "fly", None)
    if fly is None or not any(host.kind == "fly" for host in hosts):
        return None
    ceiling = int(fly._policy(MINUTES_KEY))
    try:
        used = fly.ledger.used_minutes()
        detail = f"{used:.0f} of {ceiling} Fly Machine-minutes are used today"
    except (OSError, ValueError, TypeError, KeyError):
        used, detail = float(ceiling), f"The ledger {USAGE_FILENAME} is unreadable, which counts as the ceiling"
    if used < ceiling:
        return None
    day = time.strftime("%Y-%m-%d", time.gmtime(fly._clock()))
    from ..system_health import page_condition
    return page_condition(
        service, f"fly_exec.cost_ceiling.{day}", source="fly-exec",
        title=f"Fly workers reached the daily cost ceiling ({day} UTC)",
        message=(f"{detail} ({MINUTES_KEY}). New Fly placement is refused until 00:00 UTC. "
                 "Running work continues and idle Machines still stop. To allow more today, "
                 f"raise {MINUTES_KEY}."))


def fly_housekeeping(service) -> dict:
    """Server housekeeping tick: stop idle Fly Machines, then the cost card,
    then check cells a dead verification left running."""
    from .fly_verify import sweep_orphan_cells
    stopped = stop_idle_hosts(service)
    try:
        hosts = load_hosts(service.state_root) if getattr(service, "state_root", None) else ()
    except HostConfigError:
        hosts = ()
    report = {"stopped": stopped, "cost_ceiling": cost_ceiling_card(service, hosts)}
    try:
        report["check_cells"] = sweep_orphan_cells(service)
    except Exception as exc:
        report["check_cells"] = {"status": "error", "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return report


# -- Remote programs (run on the Machine through exec) -------------------

#: Exec input arrives in argv: a staged file ('' for none), a pad file ('' for
#: none), inline base64, then the real command, which gets the input on stdin.
_STDIN_PROGRAM = (
    "import base64,os,subprocess,sys\n"
    "staged,pad=sys.argv[1],sys.argv[2]\n"
    "data=base64.b64decode(sys.argv[3])\n"
    "if staged:\n"
    "    data=open(staged,'rb').read(); os.unlink(staged)\n"
    "if pad:\n"
    "    key=open(pad,'rb').read(); os.unlink(pad)\n"
    "    if len(key)!=len(data): sys.exit(66)\n"
    "    data=bytes(a^b for a,b in zip(data,key))\n"
    "code=subprocess.run(sys.argv[4:],input=data).returncode\n"
    "sys.exit(code if code>=0 else 128-code)\n"
)
#: A one-time pad in a root-only file; prints its path and hex value.
_PAD_PROGRAM = (
    "import os,sys,tempfile\n"
    "fd,path=tempfile.mkstemp(prefix='agentos-pad-')\n"
    "key=os.urandom(int(sys.argv[1])); os.write(fd,key); os.close(fd)\n"
    "print(path,key.hex())\n"
)
#: An empty root-only file at the named new path, or a temporary one.
_STAGE_PROGRAM = (
    "import os,sys,tempfile\n"
    "if len(sys.argv)>1:\n"
    "    path=sys.argv[1]; fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)\n"
    "else:\n"
    "    fd,path=tempfile.mkstemp(prefix='agentos-stage-')\n"
    "os.close(fd); print(path)\n"
)
_APPEND_PROGRAM = "import base64,sys; open(sys.argv[1],'ab').write(base64.b64decode(sys.argv[2]))"
#: Exit 65 (and the file is deleted) when the size or SHA-256 differs.
_CHECK_PROGRAM = (
    "import hashlib,os,sys\n"
    "path,digest,size=sys.argv[1],sys.argv[2],int(sys.argv[3])\n"
    "data=open(path,'rb').read()\n"
    "if len(data)!=size or hashlib.sha256(data).hexdigest()!=digest:\n"
    "    os.unlink(path); sys.exit(65)\n"
)
_DOWNLOAD_PROGRAM = (
    "import hashlib,os,sys,urllib.request\n"
    "url,path,digest,size=sys.argv[1],sys.argv[2],sys.argv[3],int(sys.argv[4])\n"
    "opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "data=opener.open(url,timeout=50).read(size+1)\n"
    "if len(data)!=size or hashlib.sha256(data).hexdigest()!=digest:\n"
    "    os.unlink(path); sys.exit(65)\n"
    "open(path,'wb').write(data)\n"
)


def _body_bytes(command) -> int:
    return len(json.dumps({"command": list(command), "timeout": EXEC_TIMEOUT_MAX_SECONDS}).encode("utf-8"))


@contextmanager
def _serve_once(address: str, data: bytes):
    """Serve ``data`` at one unguessable URL on ``address`` until the block exits."""
    route = "/" + secrets.token_hex(16)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != route:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
        daemon_threads = True

    server = Server((address, 0), Handler)
    thread = threading.Thread(target=server.serve_forever, name="fly-exec-push", daemon=True)
    thread.start()
    try:
        host = f"[{address}]" if ":" in address else address
        yield f"http://{host}:{server.server_address[1]}{route}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


#: Write the digest-checked launch request, then start the same remote
#: launcher the SSH lane uses in its own session. Exit 65: digest mismatch.
_LAUNCH_PROGRAM = (
    "import hashlib,os,subprocess,sys\n"
    "run_dir,request,repo,profile,digest=sys.argv[1:6]\n"
    "data=sys.stdin.buffer.read()\n"
    "if hashlib.sha256(data).hexdigest()!=digest: sys.exit(65)\n"
    "os.umask(0o077)\n"
    "os.makedirs(run_dir,exist_ok=True)\n"
    "fd=os.open(request,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)\n"
    "with os.fdopen(fd,'wb') as stream: stream.write(data)\n"
    "log=open(os.path.join(run_dir,'launcher.log'),'wb')\n"
    "child=subprocess.Popen(['python3','-I','-B','-m','agentos.runner.remote','launch',request,"
    "'--profile',profile],cwd=repo,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,"
    "start_new_session=True)\n"
    "open(os.path.join(run_dir,'supervisor.pid'),'w').write(str(child.pid))\n"
    "print(child.pid)\n"
)

_POLL_PROGRAM = (
    "import json,os,stat,sys,time\n"
    "run_dir,pid=sys.argv[1],int(sys.argv[2])\n"
    "path=os.path.join(run_dir,'outcome')\n"
    "if os.path.isfile(path):\n"
    "    sys.stdout.write(open(path).read()); sys.exit(0)\n"
    "try:\n"
    "    os.kill(pid,0); alive=True\n"
    "except PermissionError:\n"
    "    alive=True\n"
    "except OSError:\n"
    "    alive=False\n"
    "if alive and os.path.isdir('/proc'):\n"
    "    try:\n"
    "        with open('/proc/%d/cmdline'%pid,'rb') as stream: argv=stream.read().split(b'\\0')\n"
    "        alive=b'agentos.runner.remote' in argv and os.fsencode(os.path.join(run_dir,'launch.json')) in argv\n"
    "    except OSError: alive=False\n"
    "result={'status':'running' if alive else 'lost'}\n"
    "preview={'observed_at':time.time(),'bytes':None,'last_output_at':None,'stdout_tail':None}\n"
    "try:\n"
    "    root=os.open(run_dir,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)\n"
    "    try:\n"
    "        engine=os.open('engine',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=root)\n"
    "        try: fd=os.open('stdout',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=engine)\n"
    "        finally: os.close(engine)\n"
    "    finally: os.close(root)\n"
    "    with os.fdopen(fd,'rb') as stream:\n"
    "        info=os.fstat(stream.fileno())\n"
    "        if stat.S_ISREG(info.st_mode):\n"
    "            offset=max(0,info.st_size-96000);stream.seek(offset);tail=stream.read(96000)\n"
    "            if offset: tail=tail.partition(b'\\n')[2]\n"
    "            preview.update(bytes=info.st_size,last_output_at=info.st_mtime,stdout_tail=tail.decode('utf-8',errors='replace'))\n"
    "except OSError: pass\n"
    "result['stream_preview']=preview\n"
    "print(json.dumps(result))\n"
)

#: The contained supervisor runs as the run directory's owner. A control file
#: left owned by root with mode 0600 was unreadable to it, so a cancel never
#: stopped the engine (2026-11-11): the file takes the directory's owner.
_CANCEL_PROGRAM = (
    "import os,sys\n"
    "os.umask(0o077)\n"
    "path=os.path.join(sys.argv[1],'control')\n"
    "open(path+'.tmp','w').write('{\"action\":\"cancel\"}')\n"
    "owner=os.stat(sys.argv[1])\n"
    "os.chown(path+'.tmp',owner.st_uid,owner.st_gid)\n"
    "os.replace(path+'.tmp',path)\n"
)

_RECLAIM_PROGRAM = (
    "import shutil,sys\n"
    "for path in sys.argv[1:3]: shutil.rmtree(path,ignore_errors=True)\n"
)

#: Stage the candidate as a bundle; announce its path, size and SHA-256.
_BUNDLE_PROGRAM = (
    "import hashlib,json,os,subprocess,sys,tempfile\n"
    "repo,branch,base,head,stage=sys.argv[1:6]\n"
    "git=lambda *a: subprocess.check_output(['git','-C',repo,*a]).decode().strip()\n"
    "if git('rev-parse','refs/heads/'+branch)!=head: sys.exit(66)\n"
    "subprocess.check_call(['git','-C',repo,'merge-base','--is-ancestor',base,head])\n"
    "os.makedirs(stage,mode=0o700,exist_ok=True)\n"
    "path=os.path.join(tempfile.mkdtemp(prefix='bundle-',dir=stage),'candidate.bundle')\n"
    "subprocess.check_call(['git','-C',repo,'bundle','create','-q',path,'refs/heads/'+branch,'^'+base])\n"
    "data=open(path,'rb').read()\n"
    "print(json.dumps({'path':path,'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}))\n"
)

#: Stage a run directory as a tar of its regular files (no links); refuse
#: above the cap, naming the largest retained files, before writing anything.
#: The run's executor scratch (RUN_SCRATCH_DIRS in remote.py, which records
#: each exact run-relative exclusion and the incident behind it) is pruned
#: before the walk: it is neither counted, named, nor packaged.
_TAR_PROGRAM = ARTIFACT_SELECTION_SOURCE + (
    "import hashlib,json,sys,tarfile,tempfile\n"
    "src,stage,cap=sys.argv[1],sys.argv[2],int(sys.argv[3])\n"
    "files=retained(src)\n"
    "total=sum(size for _,size in files)\n"
    "if total>cap:\n"
    "    print(json.dumps({'refused':True,'content_bytes':total,'largest':largest(files)})); sys.exit(0)\n"
    "os.makedirs(stage,mode=0o700,exist_ok=True)\n"
    "path=os.path.join(tempfile.mkdtemp(prefix='artifacts-',dir=stage),'artifacts.tar')\n"
    "with tarfile.open(path,'w') as tar:\n"
    "    for rel,_ in files: tar.add(os.path.join(src,rel),arcname=rel,recursive=False)\n"
    "data=open(path,'rb').read()\n"
    "print(json.dumps({'path':path,'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),"
    "'content_bytes':total,'files':len(files)}))\n"
)

_READ_PROGRAM = (
    "import base64,sys\n"
    "path,offset,length=sys.argv[1],int(sys.argv[2]),int(sys.argv[3])\n"
    "with open(path,'rb') as stream:\n"
    "    stream.seek(offset); sys.stdout.write(base64.b64encode(stream.read(length)).decode())\n"
)

#: Remove one staging directory; record a collected candidate when named.
_FINISH_PROGRAM = (
    "import os,shutil,sys\n"
    "shutil.rmtree(sys.argv[1],ignore_errors=True)\n"
    "if sys.argv[2]:\n"
    "    os.makedirs(os.path.dirname(sys.argv[2]),exist_ok=True); open(sys.argv[2],'w').close()\n"
)

#: The pinned CLI's first ``--version`` line, the image's record of it, and
#: whether a volume copy (never run) differs from the pinned bytes.
_PIN_PROGRAM = (
    "import hashlib,json,os,subprocess,sys\n"
    "engine,bin_dir,record_path,copy=sys.argv[1:5]\n"
    "pinned=os.path.join(bin_dir,engine)\n"
    "out=subprocess.run([pinned,'--version'],capture_output=True,text=True,timeout=15)\n"
    "lines=out.stdout.strip().splitlines()\n"
    "prefix='engine-version '+engine+': '\n"
    "record=next((line[len(prefix):].rstrip('\\n') for line in open(record_path) "
    "if line.startswith(prefix)),None)\n"
    "digest=lambda path: hashlib.sha256(open(path,'rb').read()).hexdigest()\n"
    "state=None\n"
    "if copy and os.path.isfile(copy):\n"
    "    state='same' if digest(copy)==digest(pinned) else 'differs'\n"
    "print(json.dumps({'exit_code':out.returncode,'version':lines[0] if lines else '',"
    "'record':record,'volume_copy':state}))\n"
)

#: Count live supervisors and succeeded-but-uncollected candidates.
_IDLE_PROGRAM = (
    "import glob,hashlib,json,os,sys,time\n"
    "root,limit,turns,live,resume=sys.argv[1],float(sys.argv[2]),sys.argv[3],float(sys.argv[4]),float(sys.argv[5])\n"
    "def alive(pid):\n"
    "    try:\n"
    "        if pid<=0: return False\n"
    "        os.kill(pid,0); return True\n"
    "    except PermissionError: return True\n"
    "    except OSError: return False\n"
    "remote_args=set()\n"
    "for cmdline in glob.glob(os.path.join(sys.argv[6],'[0-9]*','cmdline')):\n"
    "    try:\n"
    "        args=open(cmdline,'rb').read().split(b'\\0')\n"
    "        if b'agentos.runner.remote' in args and alive(int(os.path.basename(os.path.dirname(cmdline)))):\n"
    "            remote_args.update(args)\n"
    "    except (OSError,ValueError): pass\n"
    "active=uncollected=0\n"
    "for turn in glob.glob(glob.escape(turns)+'[0-9a-f]'*32):\n"
    "    try:\n"
    "        status=os.path.join(turn,'status.json')\n"
    "        if not os.path.isfile(status):\n"
    "            if time.time()-os.path.getmtime(turn)<live: active+=1\n"
    "        elif time.time()-os.path.getmtime(status)<resume: active+=1\n"
    "    except OSError:\n"
    "        pass\n"
    # Every repository the worker serves keeps its own state root: the declared
    # one and each enrolled <parent>/repositories/<owner>/<name> (2026-11-07: runs
    # under a per-repository root were invisible, so busy Machines were stopped).
    "roots=[root]+sorted(glob.glob(os.path.join(os.path.dirname(os.path.dirname(root)),"
    "'repositories','*','*','.agentos-remote')))\n"
    "for root in roots:\n"
    "    for turn in glob.glob(os.path.join(root,'planning-turns','[0-9a-f]'*32)):\n"
    "        try:\n"
    "            status=os.path.join(turn,'status.json')\n"
    "            if not os.path.isfile(status):\n"
    "                if time.time()-os.path.getmtime(turn)<live: active+=1\n"
    "            elif not os.path.isfile(os.path.join(turn,'collected')):\n"
    "                if time.time()-os.path.getmtime(status)<limit: uncollected+=1\n"
    "            elif time.time()-os.path.getmtime(status)<resume: active+=1\n"
    "        except OSError:\n"
    "            pass\n"
    "    for group in ('runs','canaries'):\n"
    "        base=os.path.join(root,group)\n"
    "        names=sorted(os.listdir(base)) if os.path.isdir(base) else []\n"
    "        for name in names:\n"
    "            run=os.path.join(base,name,'run') if group=='canaries' else os.path.join(base,name)\n"
    "            outcome=os.path.join(run,'outcome')\n"
    "            if not os.path.isfile(outcome):\n"
    "                running=False\n"
    "                try:\n"
    "                    running=alive(int(open(os.path.join(run,'supervisor.pid')).read().strip()))\n"
    "                except (OSError,ValueError):\n"
    "                    pass\n"
    "                if running or os.fsencode(os.path.join(run,'launch.json')) in remote_args: active+=1\n"
    "                continue\n"
    "            try:\n"
    "                status=json.load(open(outcome)).get('status')\n"
    "                branch=str(json.load(open(os.path.join(run,'launch.json'))).get('branch',''))\n"
    "            except (OSError,ValueError,AttributeError):\n"
    "                continue\n"
    "            if status!='succeeded' or time.time()-os.path.getmtime(outcome)>limit: continue\n"
    "            marker=os.path.join(root,'collected',hashlib.sha256(branch.encode()).hexdigest())\n"
    "            if not os.path.exists(marker): uncollected+=1\n"
    "try:\n"
    "    fs=os.statvfs(roots[0]); free,total=fs.f_bavail*fs.f_frsize,fs.f_blocks*fs.f_frsize\n"
    "except OSError:\n"
    "    free=total=None\n"
    "print(json.dumps({'active':active,'uncollected':uncollected,'free':free,'total':total}))\n"
)

#: An idle Machine whose volume is this full (or within four floors of the
#: placement floor) is housekept before it stops: stale run worktrees are
#: reclaimed and the mirror repacked while nothing runs, instead of only
#: when a placement is already refused (2026-10-26: the Brain's worker was
#: parked at 909 MB free with 8.4 GB of packs and leftover worktrees).
IDLE_HOUSEKEEPING_FREE_FRACTION = 0.5
IDLE_HOUSEKEEPING_FLOOR_MULTIPLE = 4

#: Create the repository when absent; bind or check its origin; report the
#: free bytes of the filesystem holding it. Exit 67: the existing clone
#: names another origin.
#: The repository and every directory above it stay readable and searchable
#: for the run user: the exec session's umask made a fresh ``/data/agentos``
#: 0700 (2026-10-13) and bubblewrap could not reach any run directory under
#: it ("Can't find source path .../run/tmp: Permission denied"), so every
#: launch canary failed and nothing placed. ``hand_over`` opens the
#: directories between the repository and the run roots; this opens the
#: repository and its parents, owner bits untouched.
#: Git metadata is repository input for the run user. Give objects and refs
#: read permission, without opening launch/control files or adding write bits.
#: core.sharedRepository keeps later fetches readable despite the private umask.
_REPOSITORY_PROGRAM = (
    "import json,os,stat,subprocess,sys\n"
    "repo,origin=sys.argv[1],sys.argv[2]\n"
    "git_dir=os.path.join(repo,'.git')\n"
    "if os.path.lexists(git_dir) and (os.path.islink(git_dir) or not os.path.isdir(git_dir)):\n"
    "    raise RuntimeError('Git metadata is not a regular repository directory')\n"
    "if not os.path.isdir(os.path.join(repo,'.git')):\n"
    "    os.makedirs(repo,exist_ok=True)\n"
    "    subprocess.check_call(['git','init','-q','--shared=0644',repo])\n"
    "p=os.path.abspath(repo)\n"
    "while p not in ('/',''):\n"
    "    try: os.chmod(p,os.stat(p).st_mode|0o055)\n"
    "    except OSError: break\n"
    "    p=os.path.dirname(p)\n"
    "if origin:\n"
    "    current=subprocess.run(['git','-C',repo,'config','--get','remote.origin.url'],"
    "capture_output=True,text=True)\n"
    "    if current.returncode:\n"
    "        subprocess.check_call(['git','-C',repo,'remote','add','origin',origin])\n"
    "    elif current.stdout.strip()!=origin:\n"
    "        print(current.stdout.strip()); sys.exit(67)\n"
    "if os.path.islink(os.path.join(git_dir,'config')):\n"
    "    raise RuntimeError('Git configuration is a symlink')\n"
    "subprocess.check_call(['git','-C',repo,'config','core.sharedRepository','0644'])\n"
    "def readable(path):\n"
    "    mode=os.lstat(path).st_mode\n"
    "    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):\n"
    "        raise RuntimeError('Git metadata contains a link or special file')\n"
    "    os.chmod(path,stat.S_IMODE(mode)|(0o055 if stat.S_ISDIR(mode) else 0o044))\n"
    "readable(git_dir)\n"
    "worktrees=os.path.join(git_dir,'worktrees')\n"
    "if os.path.lexists(worktrees): readable(worktrees)\n"
    "for name in ('objects','refs'):\n"
    "    root=os.path.join(git_dir,name)\n"
    "    readable(root)\n"
    "    for parent,directories,files in os.walk(root,followlinks=False):\n"
    "        for name in directories+files: readable(os.path.join(parent,name))\n"
    "packed=os.path.join(git_dir,'packed-refs')\n"
    "if os.path.lexists(packed): readable(packed)\n"
    "disk=os.statvfs(repo)\n"
    "print(json.dumps({'free_bytes':disk.f_bavail*disk.f_frsize}))\n"
)

#: Housekeeping body: reclaim the worktree of every run that has settled (an
#: outcome exists, or its run directory is older than the stale bound), then
#: prune, repack and prune-packed the mirror; record the free bytes after.
_HOUSEKEEPING_PROGRAM = (
    "import json,os,shutil,subprocess,sys,time\n"
    "repo,state,directory=sys.argv[1:4]\n"
    "stale=float(sys.argv[4])\n"
    "os.makedirs(directory,exist_ok=True)\n"
    "runs,trees=os.path.join(state,'runs'),os.path.join(state,'worktrees')\n"
    "def newest(path):\n"
    "    times=[os.lstat(path).st_mtime]\n"
    "    for parent,_dirs,files in os.walk(path):\n"
    "        times.extend(os.lstat(os.path.join(parent,name)).st_mtime for name in files)\n"
    "    return max(times)\n"
    "def settled(name):\n"
    "    run=os.path.join(runs,name)\n"
    "    if not os.path.isdir(run): return time.time()-newest(os.path.join(trees,name))>stale\n"
    "    return os.path.isfile(os.path.join(run,'outcome')) or time.time()-newest(run)>stale\n"
    "removed=[]\n"
    "for name in (sorted(os.listdir(trees)) if os.path.isdir(trees) else []):\n"
    "    if os.path.isdir(os.path.join(trees,name)) and settled(name):\n"
    "        shutil.rmtree(os.path.join(trees,name),ignore_errors=True); removed.append(name)\n"
    "        run=os.path.join(runs,name)\n"
    "        if os.path.isdir(run) and time.time()-newest(run)>stale: shutil.rmtree(run,ignore_errors=True)\n"
    "steps=[]\n"
    "for argv in (['worktree','prune'],['-c','gc.auto=0','repack','-a','-d','-q'],['prune-packed']):\n"
    "    done=subprocess.run(['git','-C',repo,*argv],stdin=subprocess.DEVNULL,capture_output=True,text=True)\n"
    "    steps.append({'argv':argv,'exit_code':done.returncode,'stderr_tail':done.stderr[-200:]})\n"
    "disk=os.statvfs(repo)\n"
    "status={'exit_code':max(step['exit_code'] for step in steps),'removed':removed,'steps':steps,"
    "'free_bytes':disk.f_bavail*disk.f_frsize}\n"
    "tmp=os.path.join(directory,'.status.tmp')\n"
    "json.dump(status,open(tmp,'w'))\n"
    "os.replace(tmp,os.path.join(directory,'status.json'))\n"
)

#: Start the housekeeping body detached, like the fetch; its status.json is
#: read with the fetch wait program.
#: Its child, like the fetch waiter, runs as root after os.umask(0o077). -I
#: ignores PYTHONDONTWRITEBYTECODE, so -B keeps both from leaving stdlib .pyc
#: files only root can read; a run's checks then failed (2026-11-07).
_HOUSEKEEPING_START_PROGRAM = (
    "import os,subprocess,sys\n"
    "repo,state,directory,stale=sys.argv[1:5]\n"
    "os.umask(0o077)\n"
    "os.makedirs(directory,exist_ok=True)\n"
    "for name in ('status.json','pid'):\n"
    "    path=os.path.join(directory,name)\n"
    "    if os.path.exists(path): os.unlink(path)\n"
    "env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/nonexistent','GIT_TERMINAL_PROMPT':'0',"
    "'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}\n"
    "child=subprocess.Popen(['python3','-I','-B','-c'," + repr(_HOUSEKEEPING_PROGRAM) + ",repo,state,directory,stale],"
    "env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
    "start_new_session=True)\n"
    "open(os.path.join(directory,'pid'),'w').write(str(child.pid))\n"
)

#: Start the fetch from a staged bundle, detached; the waiter fetches every
#: bundled ref under refs/agentos/core/, deletes the bundle, and records the
#: exit code and a stderr tail.
_FETCH_START_PROGRAM = (
    "import os,subprocess,sys\n"
    "repo,bundle,fetch_dir=sys.argv[1:4]\n"
    "seconds=sys.argv[4]\n"
    "os.umask(0o077)\n"
    "os.makedirs(fetch_dir,exist_ok=True)\n"
    "for name in ('status.json','pid'):\n"
    "    path=os.path.join(fetch_dir,name)\n"
    "    if os.path.exists(path): os.unlink(path)\n"
    "env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/nonexistent','GIT_TERMINAL_PROMPT':'0',"
    "'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}\n"
    "waiter=('import json,os,subprocess,sys\\n'\n"
    "  'repo,bundle,fetch_dir=sys.argv[1:4]\\n'\n"
    "  'seconds=float(sys.argv[4])\\n'\n"
    "  'try:\\n'\n"
    "  '    r=subprocess.run([\"git\",\"-C\",repo,\"fetch\",\"--no-tags\",\"-q\",bundle,\"+refs/*:refs/agentos/core/*\"],'\n"
    "  'stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=seconds)\\n'\n"
    "  '    status={\"exit_code\":r.returncode,\"stderr_tail\":r.stderr[-400:]}\\n'\n"
    "  'except subprocess.TimeoutExpired:\\n'\n"
    "  '    status={\"exit_code\":124,\"stderr_tail\":\"fetch timed out\"}\\n'\n"
    "  'os.unlink(bundle)\\n'\n"
    "  'tmp=os.path.join(fetch_dir,\".status.tmp\")\\n'\n"
    "  'json.dump(status,open(tmp,\"w\"))\\n'\n"
    "  'os.replace(tmp,os.path.join(fetch_dir,\"status.json\"))\\n')\n"
    "child=subprocess.Popen(['python3','-I','-B','-c',waiter,repo,bundle,fetch_dir,seconds],env=env,"
    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
    "start_new_session=True)\n"
    "open(os.path.join(fetch_dir,'pid'),'w').write(str(child.pid))\n"
)

#: Wait up to the given seconds for the fetch status; report running or done.
_FETCH_WAIT_PROGRAM = (
    "import json,os,sys,time\n"
    "fetch_dir,limit=sys.argv[1],float(sys.argv[2])\n"
    "path=os.path.join(fetch_dir,'status.json')\n"
    "deadline=time.monotonic()+limit\n"
    "while not os.path.isfile(path) and time.monotonic()<deadline: time.sleep(min(0.5,max(0,deadline-time.monotonic())))\n"
    "print(open(path).read() if os.path.isfile(path) else json.dumps({'running':True}))\n"
)

_FETCH_STOP_PROGRAM = (
    "import os,signal,sys\n"
    "try:\n"
    "    os.killpg(int(open(os.path.join(sys.argv[1],'pid')).read()),signal.SIGKILL)\n"
    "except (OSError,ValueError):\n"
    "    pass\n"
)


# The parent owns this helper and subprocess.run kills and reaps it on expiry.
# Secrets travel on stdin; even urllib diagnostics stay in the helper.
_HTTP_PROGRAM = """
import base64,json,sys,urllib.request,urllib.error
method,url,body,headers,timeout=json.load(sys.stdin)
request=urllib.request.Request(url,data=base64.b64decode(body) if body else None,headers=headers,method=method)
try:
    response=urllib.request.urlopen(request,timeout=timeout)
except urllib.error.HTTPError as error:
    response=error
except TimeoutError:
    sys.exit(124)
except urllib.error.URLError as error:
    if isinstance(error.reason,TimeoutError): sys.exit(124)
    sys.exit(1)
try:
    with response:
        data=response.read(16*1024*1024+1)
        if len(data)>16*1024*1024: sys.exit(65)
        print(json.dumps([response.code,data.decode('utf-8','replace')]))
except TimeoutError:
    sys.exit(124)
"""
