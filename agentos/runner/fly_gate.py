"""Fail-closed orchestration for offloading deploy-gate shards to Fly.

The coordinator is deliberately transport-agnostic.  The production transport
may use Fly's API or CLI, while unit proof supplies an in-memory fake.  A Fly
credential is owned by the transport and is never part of a dispatch, Machine
configuration, verdict, receipt, or command assembled here.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import hashlib
import base64
import fcntl
import http.server
import json
import math
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol


TIMING_SCHEMA = "agentos.gate-timing.v1"
TIMING_MAX_BYTES = 12_000
FLY_REPORT_MAX_BYTES = 16_000
CENSUS_SCHEMA = "agentos.fly-gate-census.v1"
# Every gate Machine name starts with this prefix; pooled members carry the
# metadata flag too so a census can tell a resting pool member from a leak.
GATE_MACHINE_PREFIX = "agentos-gate-"
POOL_MACHINE_PREFIX = "agentos-gate-pool-"
POOL_METADATA_KEY = "gate_pool"
# A Machine is settled when it is destroyed, or when it is a pool member
# resting in the stopped state for the next candidate.
TERMINAL_CLEANUP_RESULTS = frozenset({"destroyed", "pooled_stopped"})
SWEEP_LIMIT = 16
RUNNING_STATES = frozenset({"created", "starting", "started", "stopping", "replacing"})
# States the deploy driver may destroy a recorded, interrupted gate Machine
# from while reconciling its own hold; never a started one.
SWEEPABLE_STATES = frozenset({"stopped", "created", "failed"})
# A shard's complete unittest output travels back over the Fly private
# network, bounded to this many bytes (the worker keeps the tail).  The
# Machine log stays the fallback channel when no upload arrives.
SHARD_OUTPUT_MAX_BYTES = 2 * 1024 * 1024
SHARD_OUTPUT_URL_VAR = "AGENTOS_FLY_OUTPUT_URL"
OUTPUT_CHANNEL_UPLOAD = "shard_upload"
OUTPUT_CHANNEL_LOG = "machine_log"
#: A freshly pushed image can reach the Machines API before the registry
#: serves its manifest; create then fails 400 MANIFEST_UNKNOWN.  Such a
#: create is retried, CREATE_MANIFEST_ATTEMPTS in all, this far apart.
CREATE_MANIFEST_ATTEMPTS = 3
CREATE_MANIFEST_RETRY_SECONDS = 5.0


def parse_machine_time(value) -> float | None:
    """RFC 3339 Machine timestamp to epoch seconds; None when unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def record_machine_in_hold(path, machine_id: str) -> bool:
    """Append one created Machine id to the pending reconciliation hold.

    The deploy driver writes the hold before dispatch; the gate process
    records each id the moment create returns so a gate killed mid-run
    leaves exact, reconcilable evidence instead of an id-less hold.
    """
    hold = Path(path)
    # Concurrent gate passes of one landing share this hold; the lock keeps
    # one pass's read-modify-write from dropping the other's ids. No hold, no
    # lock file: only the driver that wrote the hold leaves its lock behind.
    if not hold.is_file():
        return False
    try:
        with open(hold.with_suffix(".lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _append_machine(hold, machine_id)
    except OSError:
        return False


def _append_machine(hold: Path, machine_id: str) -> bool:
    try:
        data = json.loads(hold.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    pending = data.get("pending") if isinstance(data, dict) else None
    if not isinstance(pending, dict):
        return False
    recorded = pending.setdefault("machine_ids", [])
    if not isinstance(recorded, list):
        return False
    if machine_id not in recorded:
        recorded.append(machine_id)
    temporary = hold.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, hold)
    except OSError:
        return False
    return True


def unknown_timing(reason="missing"):
    return {"schema": TIMING_SCHEMA, "complete": False, "reason": reason,
            "identity": None, "elapsed_seconds": None, "modules": None,
            "overhead_seconds": None}


def validate_timing(value, *, modules, source, candidate=None, tree=None,
                    manifest_digest=None):
    """Timing is additive evidence: rejection never changes correctness."""
    try:
        if len(json.dumps(value, allow_nan=False).encode()) > TIMING_MAX_BYTES:
            return unknown_timing("oversized")
        if not isinstance(value, dict) or value.get("schema") != TIMING_SCHEMA:
            return unknown_timing("missing_or_unsupported")
        if value == unknown_timing():
            return value
        if type(value.get("complete")) is not bool:
            return unknown_timing("invalid_completeness")
        if ((value["complete"] and value.get("reason") is not None)
                or (not value["complete"] and not isinstance(value.get("reason"), str))):
            return unknown_timing("invalid_completeness")
        identity = value["identity"]
        if not isinstance(identity, dict):
            return unknown_timing("missing_identity")
        for key, length in (("candidate", 40), ("tree", 40), ("manifest_digest", 64)):
            if not re.fullmatch("[0-9a-f]{%d}" % length, identity.get(key) or ""):
                return unknown_timing("missing_identity")
        expected = {"requested_modules": list(modules), "source": source}
        expected.update({key: val for key, val in (
            ("candidate", candidate), ("tree", tree),
            ("manifest_digest", manifest_digest)) if val is not None})
        if any(identity.get(key) != val for key, val in expected.items()):
            return unknown_timing("identity_mismatch")
        if identity.get("platform") not in ("darwin", "linux", "win32"):
            return unknown_timing("invalid_platform")
        if source == "fly" and identity["platform"] != "linux":
            return unknown_timing("invalid_platform")
        if source in ("local_macos", "remote_macos") and identity["platform"] != "darwin":
            return unknown_timing("invalid_platform")
        if source not in ("fly", "local", "local_macos", "remote_macos", "local_fallback"):
            return unknown_timing("invalid_source")
        runtime, hardware = identity["python"], identity["hardware"]
        if not all(isinstance(runtime.get(k), str) and runtime[k]
                   for k in ("implementation", "version")):
            return unknown_timing("invalid_runtime")
        if (hardware["machine"] is not None
                and not isinstance(hardware["machine"], str)):
            return unknown_timing("invalid_hardware")
        cpus = hardware["cpu_count"]
        if cpus is not None and (type(cpus) is not int or cpus < 1):
            return unknown_timing("invalid_hardware")
        rows = value["modules"]
        if not isinstance(rows, list) or len(rows) > 512:
            return unknown_timing("invalid_modules")
        names = [row["module"] for row in rows]
        if len(set(names)) != len(names):
            return unknown_timing("duplicate_module_measurement")
        if value["complete"] and any("tests." + module not in names for module in modules):
            return unknown_timing("missing_loading_measurement")
        durations = [value["elapsed_seconds"], value["overhead_seconds"]]
        for row in rows:
            if not isinstance(row["module"], str) or not row["module"]:
                return unknown_timing("invalid_module")
            durations.extend((row["loading_seconds"], row["execution_seconds"]))
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
               for v in durations):
            return unknown_timing("invalid_duration")
        if not math.isclose(durations[0], sum(durations[1:]), abs_tol=1e-6):
            return unknown_timing("nonexclusive_accounting")
        return value
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return unknown_timing("malformed")


FLY_REPORT_PREFIX = "AGENTOS_FLY_SHARD_REPORT="
FLY_EVIDENCE_PREFIX = "AGENTOS_FLY_EVIDENCE_CHUNK="


def serialize_shard_report(report):
    """Bound wire bytes, retaining every ID even across UTF-8/JSON boundaries."""
    report = dict(report)
    def line():
        return FLY_REPORT_PREFIX + json.dumps(report, sort_keys=True)
    if len(line().encode()) + 1 > FLY_REPORT_MAX_BYTES:
        report["timing"] = unknown_timing("transport_budget")
    if len(line().encode()) + 1 <= FLY_REPORT_MAX_BYTES:
        return [line()]
    raw = json.dumps(report["evidence"], ensure_ascii=True).encode("ascii")
    digest = hashlib.sha256(raw).hexdigest()
    data = base64.b64encode(raw).decode("ascii")
    pieces = [data[i:i + 10000] for i in range(0, len(data), 10000)]
    lines = [FLY_EVIDENCE_PREFIX + json.dumps({
        "sha256": digest, "index": index, "data": piece})
        for index, piece in enumerate(pieces)]
    # A legacy parser rejects this non-list; it cannot accept absent IDs.
    report["evidence"] = {"encoding": "base64-json-v1", "sha256": digest,
        "chunks": len(pieces), "bytes": len(raw)}
    return [*lines, line()]


#: A command proof's structured worker result rides in its shard report, so
#: it stays well inside FLY_REPORT_MAX_BYTES. Failure details keep their tail
#: (the assertion); the complete output remains the shard's output artifact.
PROOF_RESULT_MAX_BYTES = 8_000
PROOF_FAILURE_LIMIT = 5


def _tail(text: object, limit: int) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    marker = f"[... {len(text) - limit} leading characters omitted ...]\n"
    return marker + text[len(text) - limit:] if limit else marker


def proof_results(rows) -> list[dict[str, object]]:
    """Bounded, JSON-safe command proof results from release worker rows."""
    rows = [row for row in rows or () if isinstance(row, dict)]
    def bounded(limit):
        results = []
        for row in rows:
            failures = [item for item in row.get("failures") or () if isinstance(item, dict)]
            blockers = [item for item in row.get("infrastructure_blockers") or () if isinstance(item, dict)]
            result = {
                "checks": [str(name) for name in row.get("checks") or ()],
                "exit_code": row.get("exit_code"),
                "budget_seconds": row.get("budget_seconds"),
                "duration_seconds": row.get("duration_seconds"),
                "classification": row.get("classification"),
                "incomplete": row.get("incomplete") is True,
                "tests_run": row.get("tests_run"),
                "failures": [{"test": str(item.get("test")), "detail": _tail(item.get("detail", ""), limit),
                              "classification": str(item.get("classification") or "unknown")}
                             for item in failures[:PROOF_FAILURE_LIMIT]],
                "omitted_failures": max(0, len(failures) - PROOF_FAILURE_LIMIT),
                "infrastructure_blockers": json.loads(json.dumps(blockers[:PROOF_FAILURE_LIMIT], default=str)),
                "cleanup_errors": [_tail(item, limit)
                                   for item in (row.get("cleanup_errors") or ())[:PROOF_FAILURE_LIMIT]],
            }
            if row.get("detail") is not None:
                result["detail"] = _tail(row["detail"], limit)
            results.append(result)
        return results
    for limit in (4000, 1000, 200):
        results = bounded(limit)
        if len(json.dumps(results).encode()) <= PROOF_RESULT_MAX_BYTES:
            return results
    return bounded(0)


def validate_proof_results(value, *, modules, budget_seconds, passed):
    """Exactly one well-formed result per dispatched proof, at its own budget."""
    budgets = (tuple(budget_seconds) if isinstance(budget_seconds, (tuple, list))
               else (budget_seconds,) * len(modules))
    try:
        if not isinstance(value, list) or len(value) != len(modules) or len(budgets) != len(modules):
            raise ValueError("proof results do not cover the dispatched proofs")
        if len(json.dumps(value).encode()) > PROOF_RESULT_MAX_BYTES:
            raise ValueError("oversized proof results")
        for row, module, budget in zip(value, modules, budgets):
            if not isinstance(row, dict) or row.get("checks") != [module]:
                raise ValueError("proof result names a different proof")
            if type(row.get("exit_code")) is not int or row.get("budget_seconds") != budget:
                raise ValueError("proof result lacks its exit status or dispatched budget")
            failures = row.get("failures")
            if not isinstance(failures, list) or not all(
                    isinstance(item, dict) and isinstance(item.get("test"), str)
                    and isinstance(item.get("detail"), str) for item in failures):
                raise ValueError("proof failures are malformed")
            if not isinstance(row.get("infrastructure_blockers"), list):
                raise ValueError("proof blockers are malformed")
        if passed != all(row["exit_code"] == 0 for row in value):
            raise ValueError("proof results contradict the shard verdict")
    except (TypeError, ValueError) as exc:
        raise InfrastructureFailure("report", f"command proof result missing or malformed: {exc}") from exc
    return value


def restore_report_evidence(payload, output):
    descriptor = payload.get("evidence")
    if isinstance(descriptor, list) or descriptor is None:
        return payload
    try:
        if descriptor["encoding"] != "base64-json-v1":
            raise ValueError("unsupported evidence encoding")
        count, size = descriptor["chunks"], descriptor["bytes"]
        digest = descriptor["sha256"]
        if (type(count) is not int or count < 1 or type(size) is not int or size < 1
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("invalid evidence descriptor")
        pieces = {}
        for line in output.splitlines():
            if FLY_EVIDENCE_PREFIX not in line:
                continue
            raw = line.split(FLY_EVIDENCE_PREFIX, 1)[1]
            if len((FLY_EVIDENCE_PREFIX + raw).encode()) + 1 > FLY_REPORT_MAX_BYTES:
                raise ValueError("oversized evidence chunk")
            chunk = json.loads(raw)
            if chunk.get("sha256") != digest:
                continue
            index, data = chunk["index"], chunk["data"]
            if type(index) is not int or not 0 <= index < count or not isinstance(data, str):
                raise ValueError("invalid evidence chunk")
            if index in pieces and pieces[index] != data:
                raise ValueError("conflicting evidence chunks")
            pieces[index] = data
        if len(pieces) != count:
            raise ValueError("incomplete evidence chunks")
        raw = base64.b64decode("".join(pieces[i] for i in range(count)), validate=True)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("evidence digest mismatch")
        evidence = json.loads(raw)
        if not isinstance(evidence, list) or not all(isinstance(v, str) for v in evidence):
            raise ValueError("invalid evidence IDs")
        return {**payload, "evidence": evidence}
    except (KeyError, TypeError, ValueError) as exc:
        raise InfrastructureFailure("report", "incomplete or malformed failure evidence") from exc


MACOS_PINNED_MODULES = frozenset({
    "test_dependency_runtime",
    "test_protected_acceptance",
    "test_containment_parity",
    "test_sandbox",
    "test_verification_lifecycle",
    "test_verification_policy_bridge",
    "test_verification_seam_traces",
    # Measured Linux-red in the gate image (2026-08-29 full-module census).
    # docs/OPERATIONS.md "Mac-pinned modules" records why each module is
    # pinned and whether it needs a Mac.  Moving one off this list requires
    # porting the failing behavior, then a green run in the gate image.
    "test_ios_theme",
    "test_planning_interview_host",
    "test_remote_canary",
    "test_service_loop_macos",
    "test_supervisor",
    "test_workflow_profiles_macos",
})

#: Owner ruling 2026-11-17: Mac Builds stay supported, so a red or
#: unavailable macOS result blocks the verdict again (the 2026-11-16
#: advisory mode let a Mac regression merge). Set this to True to record
#: macOS results as advisory and let the Linux shards decide the verdict.
MACOS_RESULTS_ADVISORY = False
MACOS_SOURCES = frozenset({"local_macos", "remote_macos"})


def macos_advisory(verdict: "ShardVerdict") -> bool:
    """Whether this red result is an advisory macOS-only result."""
    return MACOS_RESULTS_ADVISORY and not verdict.passed and verdict.source in MACOS_SOURCES


_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_IMAGE_RE = re.compile(r"^\S+@sha256:[0-9a-f]{64}$")


class ShardOutputReceiver:
    """Collect each shard's complete unittest output over the Fly private network.

    The worker uploads its output once, just before it prints the terminal
    report, to one unguessable route that names its shard.  The receiver
    keeps at most ``max_bytes`` per shard and refuses a wrong route, an
    unknown shard, or an oversized body.  Output is diagnostics only: the
    verdict still comes from the report line and the Machine exit code.
    """

    def __init__(self, address: str, *, max_bytes: int = SHARD_OUTPUT_MAX_BYTES) -> None:
        if not address:
            raise ValueError("shard output receiver needs a listening address")
        self.address = address
        self._max_bytes = max_bytes
        self._route = "/" + secrets.token_hex(16)
        self._outputs: dict[int, bytes] = {}
        self._lock = threading.Lock()
        self._server = None
        self._thread = None

    def __enter__(self) -> "ShardOutputReceiver":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def start(self) -> None:
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                receiver._receive(self)

            do_POST = do_PUT

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in receiver.address else socket.AF_INET
            daemon_threads = True

        self._server = Server((self.address, 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="fly-gate-shard-output", daemon=True)
        self._thread.start()

    def url_for(self, shard: int) -> str:
        if self._server is None:
            raise RuntimeError("shard output receiver is not listening")
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"http://{host}:{self._server.server_address[1]}{self._route}/{int(shard)}"

    def _receive(self, request) -> None:
        prefix = self._route + "/"
        shard = request.path[len(prefix):] if request.path.startswith(prefix) else ""
        if not shard.isdigit():
            request.send_error(404)
            return
        try:
            length = int(request.headers.get("Content-Length", ""))
        except ValueError:
            request.send_error(411)
            return
        if length < 0 or length > self._max_bytes:
            request.send_error(413)
            return
        data = request.rfile.read(length)
        if len(data) != length:
            request.send_error(400)
            return
        with self._lock:
            self._outputs[int(shard)] = data
        request.send_response(204)
        request.end_headers()

    def output(self, shard: int) -> str | None:
        with self._lock:
            data = self._outputs.get(int(shard))
        return None if data is None else data.decode("utf-8", "replace")

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None


class InfrastructureFailure(RuntimeError):
    """Remote evidence is unavailable; unresolved live work must not be replayed."""

    def __init__(self, stage: str, detail: str, *, machine_id: str | None = None,
                 retain_machine: bool = False):
        self.stage = stage
        self.detail = detail
        self.machine_id = machine_id
        self.retain_machine = retain_machine
        super().__init__(f"{stage}: {detail}")


@dataclass(frozen=True)
class FlyGateConfig:
    candidate: str
    image: str
    app: str
    region: str
    tree: str | None = None
    manifest_digest: str | None = None
    allow_local_fallback: bool = False
    pool_size: int = 0
    sweep_stale_hours: int = 24
    # Estimated seconds per module on a gate Machine (see pack_shards).
    module_weights: Mapping[str, float] = field(default_factory=dict)
    native_modules: frozenset[str] = frozenset()
    # Command proof -> its item budget in seconds. Each such proof runs alone
    # on its own Machine, which enforces the budget and reports the result.
    proof_budgets: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _COMMIT_RE.fullmatch(self.candidate):
            raise ValueError("candidate must be a full lowercase Git commit")
        if not _DIGEST_IMAGE_RE.fullmatch(self.image):
            raise ValueError("Fly gate image must be pinned by sha256 digest")
        if not self.app or not self.region:
            raise ValueError("Fly app and region are required")
        if type(self.pool_size) is not int or self.pool_size < 0:
            raise ValueError("Fly Machine pool size must be a non-negative integer")
        if type(self.sweep_stale_hours) is not int or self.sweep_stale_hours < 1:
            raise ValueError("Fly sweep age must be a positive integer of hours")
        if any(type(seconds) is not int or seconds < 1 for seconds in self.proof_budgets.values()):
            raise ValueError("command proof budgets must be positive integers of seconds")


@dataclass(frozen=True)
class ShardDispatch:
    shard: int
    modules: tuple[str, ...]
    candidate: str
    image: str
    machine_name: str
    machine_config: dict[str, object]
    tree: str | None = None
    manifest_digest: str | None = None
    #: A command proof's budget; for several proofs packed on one Machine,
    #: one budget per module in order.
    budget_seconds: int | tuple[int, ...] | None = None


@dataclass(frozen=True)
class LocalExecutionRequest:
    shard: int
    modules: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class ShardVerdict:
    shard: int
    modules: tuple[str, ...]
    passed: bool
    source: str
    output: str = ""
    evidence: tuple[str, ...] = ()
    timing: dict[str, object] = field(default_factory=unknown_timing)
    group_id: str | None = None
    attempt: int = 1
    exit_code: int | None = None
    output_channel: str = OUTPUT_CHANNEL_LOG
    proofs: tuple[dict[str, object], ...] = ()


@dataclass
class ReconciliationRecord:
    shard: int
    machine_id: str
    cleanup_result: str = "pending"
    cleanup_detail: str = ""


@dataclass
class FlyGateResult:
    passed: bool
    verdicts: list[ShardVerdict] = field(default_factory=list)
    fallbacks: list[LocalExecutionRequest] = field(default_factory=list)
    reconciliations: list[ReconciliationRecord] = field(default_factory=list)
    attempts: list[dict[str, object]] = field(default_factory=list)
    infrastructure_blockers: list[dict[str, object]] = field(default_factory=list)
    census: dict[str, object] | None = None

    def receipt(self, candidate: str) -> dict[str, object]:
        """Return durable, credential-free aggregate evidence."""
        return {
            "schema": "agentos.fly-gate-receipt.v1",
            "candidate": candidate,
            "passed": self.passed,
            "timing_schema": "agentos.gate-timing.v1",
            "timing_complete": bool(self.attempts) and all(
                item["timing"].get("complete") is True for item in self.attempts),
            "relationship": "concurrent_groups_do_not_sum",
            "attempts": self.attempts,
            "infrastructure_blockers": self.infrastructure_blockers,
            "macos_advisory": [{"shard": item.shard, "modules": list(item.modules),
                                "source": item.source} for item in self.verdicts
                               if macos_advisory(item)],
            "census": self.census,
            "verdicts": [
                {
                    "shard": item.shard,
                    "modules": list(item.modules),
                    "passed": item.passed,
                    "source": item.source,
                    "output": item.output,
                    "evidence": list(item.evidence),
                    "timing": item.timing,
                    "group_id": item.group_id, "attempt": item.attempt,
                    "exit_code": item.exit_code,
                    "output_channel": item.output_channel,
                    **({"proofs": list(item.proofs)} if item.proofs else {}),
                }
                for item in self.verdicts
            ],
            "fallbacks": [
                {
                    "shard": item.shard,
                    "modules": list(item.modules),
                    "reason": item.reason,
                }
                for item in self.fallbacks
            ],
            "reconciliation": [
                {
                    "shard": item.shard,
                    "machine_id": item.machine_id,
                    "cleanup_result": item.cleanup_result,
                    "cleanup_detail": item.cleanup_detail,
                }
                for item in self.reconciliations
            ],
        }


class FlyTransport(Protocol):
    """Credential-owning boundary used by :func:`run_fly_gate`."""

    def create(self, dispatch: ShardDispatch) -> str: ...
    def boot(self, machine_id: str) -> None: ...
    def stream(self, machine_id: str) -> str: ...
    def observe(self, machine_id: str) -> None: ...
    def report(self, machine_id: str) -> dict[str, object]: ...
    def cleanup(self, machine_id: str) -> str | None: ...
    def census_after_run(self) -> dict[str, object]: ...


MACHINES_API_ROOT = "https://api.machines.dev/v1"
#: Largest Machines API response body the default HTTP seam reads.  A larger
#: body is refused rather than truncated into a misleading parse.
MACHINES_API_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def machines_http(
    method: str, url: str, body: bytes | None, headers: dict[str, str],
) -> tuple[int, str]:
    """Default HTTP seam for the Machines API (urllib, 60 s, bounded read)."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status, data = response.status, response.read(MACHINES_API_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status, data = exc.code, exc.read(MACHINES_API_MAX_RESPONSE_BYTES + 1)
    if len(data) > MACHINES_API_MAX_RESPONSE_BYTES:
        raise RuntimeError("Machines API response exceeds the read limit")
    return status, data.decode("utf-8", "replace")


class MachinesApi:
    """Token-owning Machines REST client for one Fly app.

    Shared by the gate transport and the mission execution transport.  The
    token is only an Authorization header; every error text is redacted
    before it leaves this object, and nothing here builds an argv.
    """

    def __init__(self, *, app: str, token: str,
                 http: Callable[..., tuple[int, str]] | None = None) -> None:
        if not token:
            raise ValueError("Fly API token is required")
        self.app = app
        self.__token = token
        self._http = http or machines_http

    def redact(self, text: object) -> str:
        return str(text).replace(self.__token, "[REDACTED]")

    def raw(self, method: str, path: str) -> tuple[int, str]:
        """One unparsed call (status, body) for read-only probes."""
        return self._http(method, f"{MACHINES_API_ROOT}/apps/{self.app}{path}", None,
                          {"Authorization": f"Bearer {self.__token}"})

    def call(
        self, method: str, path: str, payload: dict | None = None, *,
        allowed_statuses: frozenset[int] = frozenset(),
    ):
        body = None
        headers = {"Authorization": f"Bearer {self.__token}"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, text = self._http(
                method, f"{MACHINES_API_ROOT}/apps/{self.app}{path}", body, headers)
        except Exception as exc:
            raise RuntimeError(self.redact(exc)) from exc
        if status >= 300 and status not in allowed_statuses:
            raise RuntimeError(f"Machines API {status}: " + self.redact(text[:500]))
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {}


class FlyCliTransport:
    """Production adapter: Machines REST API for lifecycle, flyctl for logs.

    Machine create/status/destroy go straight to api.machines.dev, which
    accepts the digest-pinned image and the exact Machine configuration as
    JSON (flyctl's `machine run` rejects digest references and has no
    machine-readable output).  Log capture stays on `fly logs`, the one
    stable CLI surface this adapter needs.  The token is an Authorization
    header or child-process environment value and is never appended to an
    argv or Machine configuration.
    """

    _REPORT_PREFIX = "AGENTOS_FLY_SHARD_REPORT="
    _API_ROOT = MACHINES_API_ROOT

    def __init__(
        self, *, app: str, region: str, token: str,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        http: Callable[..., tuple[int, str]] | None = None,
        poll_seconds: float = 2.0, max_observations: int = 900,
        pool_size: int = 0, sweep_stale_hours: int = 24,
        clock: Callable[[], float] = time.time, stop_polls: int = 30,
        output_receiver: ShardOutputReceiver | None = None,
    ) -> None:
        if not token:
            raise ValueError("Fly API token is required")
        self.app = app
        self.region = region
        self.__token = token
        self._run = run
        self._http = http or machines_http
        self._machines_api = MachinesApi(app=app, token=token, http=self._http)
        self._poll_seconds = poll_seconds
        self._max_observations = max_observations
        if type(max_observations) is not int or max_observations < 1:
            raise ValueError("Fly observation window must be a positive integer")
        self._pool_size = pool_size
        self._sweep_stale_hours = sweep_stale_hours
        self._clock = clock
        self._stop_polls = stop_polls
        self._output: dict[str, str] = {}
        self._owned: dict[str, dict] = {}
        self._retained: set[str] = set()
        self._terminal: set[str] = set()
        self._identity_lost: set[str] = set()
        self._cancelled: set[str] = set()
        self._pooled: set[str] = set()
        self._claimed: set[str] = set()
        self._receiver = output_receiver
        self._shards: dict[str, int] = {}

    def _call(self, argv: list[str], *, check: bool = True):
        env = dict(os.environ)
        env["FLY_API_TOKEN"] = self.__token
        completed = self._run(
            argv, text=True, capture_output=True, check=False, env=env, timeout=60)
        if check and completed.returncode:
            detail = (completed.stderr or completed.stdout or "flyctl failed")
            raise RuntimeError(detail.replace(self.__token, "[REDACTED]"))
        return completed

    def _api(
        self, method: str, path: str, payload: dict | None = None, *,
        allowed_statuses: frozenset[int] = frozenset(),
    ):
        return self._machines_api.call(
            method, path, payload, allowed_statuses=allowed_statuses)

    def create(self, dispatch: ShardDispatch) -> str:
        if self._receiver is not None:
            # The upload URL is a one-run route on the private network, not
            # a credential; it rides in the Machine environment like the
            # candidate identity does.
            env = {**dispatch.machine_config["env"],
                   SHARD_OUTPUT_URL_VAR: self._receiver.url_for(dispatch.shard)}
            dispatch = replace(dispatch, machine_config={**dispatch.machine_config, "env": env})
        machine_id = self._acquire_pooled(dispatch) if self._pool_size > 0 else None
        if machine_id is None:
            request = {"name": dispatch.machine_name, "region": self.region,
                       "config": dispatch.machine_config}
            try:
                payload = self._api("POST", "/machines", request)
            except RuntimeError as exc:
                # A name is a hash of candidate, shard and modules, so a rerun
                # of the same candidate meets the shard an earlier, interrupted
                # run left stopped. Destroy that resting twin and create again;
                # a running twin is left alone and the create fails as before.
                if not self._cleared_resting_twin(str(exc), dispatch.machine_name):
                    raise
                payload = self._api("POST", "/machines", request)
            machine_id = self._created_id(payload)
            self._register(machine_id, dispatch.machine_name, dispatch.machine_config)
        self._shards[machine_id] = dispatch.shard
        return machine_id

    def full_output(self, machine_id: str) -> str | None:
        """The shard's uploaded complete output, or None when none arrived."""
        shard = self._shards.get(machine_id)
        if self._receiver is None or shard is None:
            return None
        text = self._receiver.output(shard)
        return None if text is None else text.replace(self.__token, "[REDACTED]")

    def _cleared_resting_twin(self, error: str, name: str) -> bool:
        """Destroy the resting Machine a name-clash 409 names; True when gone."""
        match = re.search(r"already_exists.*machine ID ([A-Za-z0-9_-]+)", error)
        if not error.startswith("Machines API 409") or match is None:
            return False
        result = self.destroy_recorded(match.group(1))
        return bool(result.get("destroyed")) and result.get("name") == name

    @staticmethod
    def _created_id(payload) -> str:
        machine_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(machine_id, str) or not machine_id:
            raise InfrastructureFailure(
                "create", "Machines API returned no Machine id")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", machine_id):
            raise InfrastructureFailure(
                "create", "Machines API returned invalid Machine id")
        return machine_id

    def _register(self, machine_id: str, name: str, config: dict, *, pooled: bool = False) -> None:
        self._owned[machine_id] = json.loads(json.dumps({"name": name, "config": config}))
        if pooled:
            self._pooled.add(machine_id)
            self._claimed.add(machine_id)

    def _machines(self) -> list[dict]:
        """Census rows for every Machine in the app (destroyed ones excluded)."""
        payload = self._api("GET", "/machines")
        if not isinstance(payload, list):
            raise RuntimeError("Machines API census is not a list")
        rows = []
        for item in payload:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            config = item.get("config") if isinstance(item.get("config"), dict) else {}
            metadata = config.get("metadata") if isinstance(config.get("metadata"), dict) else {}
            name = str(item.get("name") or "")
            state = str(item.get("state") or "")
            if state == "destroyed":
                continue
            rows.append({
                "id": item["id"], "name": name, "state": state,
                "created_at": parse_machine_time(item.get("created_at")),
                "gate": name.startswith(GATE_MACHINE_PREFIX) or "gate_shard" in metadata,
                "pooled": metadata.get(POOL_METADATA_KEY) == "1",
                "candidate": metadata.get("candidate") if isinstance(metadata.get("candidate"), str) else None,
            })
        return rows

    def _acquire_pooled(self, dispatch: ShardDispatch) -> str | None:
        """Reuse a resting pool member, or grow the pool within its bound.

        Returns None when the pool is exhausted or its census is unavailable;
        the caller then creates an ordinary per-shard Machine.
        """
        metadata = dict(dispatch.machine_config["metadata"])
        metadata[POOL_METADATA_KEY] = "1"
        config = {**dispatch.machine_config, "metadata": metadata}
        try:
            rows = self._machines()
        except (RuntimeError, OSError):
            return None
        members = [row for row in rows if row["pooled"]]
        # Newest member first: the sweep retires the oldest beyond the bound.
        idle = sorted((row for row in members
                       if row["state"] == "stopped" and row["id"] not in self._claimed),
                      key=lambda row: -(row["created_at"] or 0.0))
        if idle:
            member = idle[0]
            self._register(member["id"], member["name"], config, pooled=True)
            try:
                # Updating a stopped Machine's config launches it with the
                # candidate's exact image, command, and environment.
                payload = self._api("POST", f"/machines/{member['id']}", {"config": config})
            except RuntimeError as exc:
                raise InfrastructureFailure("create", str(exc), machine_id=member["id"]) from exc
            name = payload.get("name") if isinstance(payload, dict) else None
            if isinstance(name, str) and name:
                self._owned[member["id"]]["name"] = name
            return member["id"]
        if len(members) >= self._pool_size:
            return None
        name = POOL_MACHINE_PREFIX + uuid.uuid4().hex[:12]
        payload = self._api("POST", "/machines", {
            "name": name, "region": self.region, "config": config})
        machine_id = self._created_id(payload)
        self._register(machine_id, name, config, pooled=True)
        return machine_id

    def _read_poll(self, operation):
        for attempt in range(3):
            try:
                return operation()
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                if attempt == 2:
                    raise
                time.sleep(self._poll_seconds)

    def _unobservable(self, machine_id: str, detail: str) -> InfrastructureFailure:
        self._retained.add(machine_id)
        return InfrastructureFailure("observation", detail, machine_id=machine_id,
                                     retain_machine=True)

    def _machine(self, machine_id: str) -> dict:
        try:
            payload = self._read_poll(lambda: self._api("GET", f"/machines/{machine_id}"))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            raise self._unobservable(machine_id, "Machine status could not be observed") from exc
        expected = self._owned.get(machine_id)
        if expected is not None:
            config = payload.get("config") if isinstance(payload, dict) else None
            valid = isinstance(config, dict) and payload.get("id") == machine_id and payload.get("name") == expected["name"]
            wanted = expected["config"]
            valid = valid and all(config.get(key) == wanted[key] for key in ("image", "init", "restart"))
            valid = valid and all(isinstance(config.get(key), dict) and all(
                config[key].get(name) == value for name, value in wanted[key].items())
                for key in ("env", "metadata"))
            if not valid:
                self._identity_lost.add(machine_id)
        if machine_id in self._identity_lost:
            raise self._unobservable(machine_id, "Machine dispatch identity changed; cleanup withheld")
        if not isinstance(payload, dict):
            raise self._unobservable(machine_id, "Machine state is unknown")
        return payload

    def _status(self, machine_id: str) -> str:
        state = self._machine(machine_id).get("state")
        if not isinstance(state, str) or state not in {"created", "starting", "started", "stopping", "stopped", "destroyed"}:
            raise self._unobservable(machine_id, "Machine state is unknown")
        if state in {"stopped", "destroyed"}:
            self._terminal.add(machine_id)
        return state

    def _exit_code(self, machine_id: str) -> int | None:
        """The init process's recorded exit code, or None before exit."""
        payload = self._machine(machine_id)
        if payload.get("state") not in {"stopped", "destroyed"}:
            raise self._unobservable(machine_id, "Machine has no terminal state")
        events = payload.get("events") if isinstance(payload, dict) else None
        for event in events or ():
            if isinstance(event, dict) and event.get("type") == "exit":
                exit_event = (event.get("request") or {}).get("exit_event")
                code = (exit_event or {}).get("exit_code")
                if isinstance(code, int):
                    return code
        return None

    def boot(self, machine_id: str) -> None:
        # Creation launches immediately.  A status read is the explicit boot
        # observation and fails closed when Fly did not accept the boot.
        self._status(machine_id)

    def stream(self, machine_id: str) -> str:
        try:
            return self._stream(machine_id)
        except (KeyboardInterrupt, SystemExit):
            self._cancelled.add(machine_id)
            raise
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            if machine_id not in self._terminal or machine_id in self._retained:
                raise self._unobservable(machine_id, "Machine outcome remains unobservable") from exc
            raise

    def _logs(self, machine_id: str) -> str:
        logs = self._read_poll(lambda: self._call([
            "fly", "logs", "--app", self.app, "--machine", machine_id, "--no-tail"]))
        return ((logs.stdout or "") + (logs.stderr or "")).replace(self.__token, "[REDACTED]")

    def _stream(self, machine_id: str) -> str:
        chunks: list[str] = []
        observations = 0
        while True:
            state = self._status(machine_id)
            text = self._logs(machine_id)
            if text and (not chunks or chunks[-1] != text):
                chunks.append(text)
            if self._REPORT_PREFIX in text:
                output = "".join(chunks)
                self._output[machine_id] = output
                return output
            if state in {"stopped", "destroyed"}:
                # The report is printed immediately before exit, so the
                # Machine usually stops between two polls with the final log
                # lines still in flight.  Keep fetching until the log buffer
                # catches up before declaring the report unobservable.
                for _ in range(15):
                    time.sleep(self._poll_seconds)
                    text = self._logs(machine_id)
                    if text and (not chunks or chunks[-1] != text):
                        chunks.append(text)
                    if self._REPORT_PREFIX in text:
                        break
                break
            observations += 1
            if observations >= self._max_observations:
                state = self._status(machine_id)
                if state in {"stopped", "destroyed"}:
                    break
                if state != "started" or machine_id not in self._owned:
                    raise self._unobservable(machine_id, "Running owned Machine could not be confirmed")
                observations = 0  # Observation window, never a worker deadline.
            time.sleep(self._poll_seconds)
        output = "".join(chunks)
        if self._REPORT_PREFIX not in output:
            # Fly's log buffer is a lossy ring: a long shard can push its
            # final report line out before a poll lands.  The Machines API's
            # recorded init exit code is the durable verdict channel; logs
            # remain best-effort diagnostics.
            code = self._exit_code(machine_id)
            if code is None:
                self._output[machine_id] = output
                raise InfrastructureFailure(
                    "stream", "shard report was not observable")
            report = {
                "schema": "agentos.fly-shard-report.v1",
                "passed": code == 0,
                "evidence": [] if code == 0 else [
                    f"machine exit code {code}; log evidence unavailable"],
            }
            output += ("\n" + self._REPORT_PREFIX
                       + json.dumps(report, sort_keys=True) + "\n")
        self._output[machine_id] = output
        return output

    def observe(self, machine_id: str) -> None:
        if machine_id not in self._output:
            raise InfrastructureFailure("observation", "Machine output is absent")

    def report(self, machine_id: str) -> dict[str, object]:
        try:
            return self._report(machine_id)
        except InfrastructureFailure as exc:
            if machine_id in self._owned and machine_id not in self._terminal:
                raise self._unobservable(machine_id, "Machine report remains unobservable") from exc
            raise

    def _report(self, machine_id: str) -> dict[str, object]:
        output = self._output.get(machine_id, "")
        reports = [
            line.split(self._REPORT_PREFIX, 1)[1]
            for line in output.splitlines() if self._REPORT_PREFIX in line
        ]
        if not reports:
            raise InfrastructureFailure("report", "Machine emitted no shard report")
        if len((self._REPORT_PREFIX + reports[-1]).encode()) + 1 > FLY_REPORT_MAX_BYTES:
            raise InfrastructureFailure("report", "oversized shard report")
        try:
            payload = json.loads(reports[-1])
        except json.JSONDecodeError as exc:
            raise InfrastructureFailure(
                "report", "Machine emitted malformed shard report") from exc
        if not isinstance(payload, dict):
            raise InfrastructureFailure("report", "Machine report is not an object")
        if payload.get("schema") != "agentos.fly-shard-report.v1" or type(payload.get("passed")) is not bool:
            raise InfrastructureFailure("report", "Machine report has no valid terminal verdict")
        payload = restore_report_evidence(payload, output)
        evidence = payload.get("evidence", [])
        if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
            raise InfrastructureFailure("report", "shard report evidence is invalid")
        self._terminal.add(machine_id)
        return payload

    def cleanup_observed(self, machine_id: str) -> bool:
        """Read-only proof that an exact previously recorded Machine is settled.

        Settled means destroyed (or gone), or a pool member resting stopped.
        """
        if not re.fullmatch(r"[A-Za-z0-9_-]+", machine_id):
            return False
        try:
            status, body = self._machines_api.raw("GET", f"/machines/{machine_id}")
            if status == 404:
                return True
            if status != 200:
                return False
            payload = json.loads(body)
            if payload.get("state") == "destroyed":
                return True
            metadata = (payload.get("config") or {}).get("metadata") or {}
            return payload.get("state") == "stopped" and metadata.get(POOL_METADATA_KEY) == "1"
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def destroy_recorded(self, machine_id: str) -> dict[str, object]:
        """Bounded destroy of one gate Machine a hold recorded and left behind.

        Destroys the exact Machine only when the API shows it carrying the
        gate's own name prefix and resting in ``stopped``, ``created`` or
        ``failed``. A running Machine (another gate's shard, perhaps) and
        anything the API cannot show are left alone. The result carries the
        observed state and name, ``destroyed``, and any API error.
        """
        result: dict[str, object] = {"machine_id": machine_id, "destroyed": False}
        if not re.fullmatch(r"[A-Za-z0-9_-]+", machine_id):
            result["error"] = "Machine id is not well formed"
            return result
        try:
            status, body = self._machines_api.raw("GET", f"/machines/{machine_id}")
            if status != 200:
                result["error"] = f"Machines API {status}"
                return result
            payload = json.loads(body)
            name, state = str(payload.get("name") or ""), str(payload.get("state") or "")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            result["error"] = self._machines_api.redact(exc)[:200]
            return result
        result.update(name=name, state=state)
        if not name.startswith(GATE_MACHINE_PREFIX):
            result["error"] = "Machine is not a gate Machine"
        elif state not in SWEEPABLE_STATES:
            result["error"] = f"Machine is {state}, not at rest"
        else:
            try:
                self._destroy(machine_id)
            except (RuntimeError, OSError) as exc:
                result["error"] = self._machines_api.redact(exc)[:200]
            else:
                result["destroyed"] = True
        return result

    def census_since(self, written_at: float, *, candidate: str | None = None,
                     names: Iterable[str] = ()) -> dict[str, object] | None:
        """Read-only census for reconciling a hold that recorded no Machine id.

        A gate Machine created after the hold was written, one whose creation
        time is unreadable, or one still running keeps the hold. A pool member
        resting stopped is at rest by design and does not. With the hold's
        ``candidate``, a Machine whose metadata names a different candidate
        belongs to another gate run (an operator landing sharing the app) and
        is listed under ``foreign`` instead; one with no candidate still
        counts. Non-pool Machines carrying one of ``names`` are listed under
        ``named`` so the caller can sweep its own resting shard.
        """
        try:
            rows = [row for row in self._machines() if row["gate"]]
        except (RuntimeError, OSError):
            return None
        def describe(row):
            return {key: row[key] for key in ("id", "name", "state", "created_at")}
        foreign = [row for row in rows if candidate and row["candidate"]
                   and row["candidate"] != candidate]
        own = [row for row in rows if row not in foreign]
        wanted = set(names)
        return {
            "schema": CENSUS_SCHEMA, "observed_at": self._clock(), "since": written_at,
            "gate_machines": len(rows),
            "names": sorted(row["name"] for row in rows),
            "created_after_hold": [describe(row) for row in own
                                   if not (row["pooled"] and row["state"] == "stopped")
                                   and (row["created_at"] is None or row["created_at"] > written_at)],
            "running": [describe(row) for row in own if row["state"] in RUNNING_STATES],
            "foreign": [{**describe(row), "candidate": row["candidate"]} for row in foreign],
            "named": [describe(row) for row in own if row["name"] in wanted and not row["pooled"]],
        }

    def census_after_run(self) -> dict[str, object]:
        """Post-run census: report running gate Machines, sweep stale stopped ones.

        The sweep keeps the newest ``pool_size`` pool members and destroys at
        most ``SWEEP_LIMIT`` other stopped gate Machines older than the
        configured age. Retained Machines are never swept.
        """
        rows = self._machines()
        now = self._clock()
        members = sorted((row for row in rows if row["pooled"]),
                         key=lambda row: -(row["created_at"] or 0.0))
        keep = {row["id"] for row in members[:self._pool_size]}
        stale_before = now - self._sweep_stale_hours * 3600
        stale = sorted((row for row in rows
                        if row["gate"] and row["state"] == "stopped"
                        and row["id"] not in keep and row["id"] not in self._retained
                        and row["created_at"] is not None and row["created_at"] < stale_before),
                       key=lambda row: row["created_at"])
        swept, sweep_failed = [], []
        for row in stale[:SWEEP_LIMIT]:
            try:
                self._destroy(row["id"])
            except RuntimeError as exc:
                sweep_failed.append({"id": row["id"], "detail": str(exc)[:200]})
            else:
                swept.append({"id": row["id"], "name": row["name"], "created_at": row["created_at"]})
        # Concurrent gates (a landing and the deploy driver) share the app, so
        # only Machines this gate dispatched or acquired can prove it leaked;
        # another gate's running Machines are reported, never blocking.
        running = [{"id": row["id"], "name": row["name"], "state": row["state"]}
                   for row in rows if row["gate"] and row["state"] in RUNNING_STATES]
        mine = set(self._owned) | self._pooled
        return {
            "schema": CENSUS_SCHEMA, "observed_at": now, "machines": len(rows),
            "running": [row for row in running if row["id"] in mine],
            "foreign_running": [row for row in running if row["id"] not in mine],
            "pool": {"size": self._pool_size, "members": len(members)},
            "swept": swept, "sweep_failed": sweep_failed,
            "sweep_limit": SWEEP_LIMIT, "stale_hours": self._sweep_stale_hours,
        }

    def cleanup(self, machine_id: str) -> str:
        if machine_id in self._pooled:
            return self._release_pooled(machine_id)
        if machine_id in self._cancelled:
            self._status(machine_id)  # Cancellation still requires the current dispatch identity.
        if (machine_id in self._owned and machine_id not in self._terminal
                and machine_id not in self._cancelled):
            self._retained.add(machine_id)
        if machine_id in self._retained:
            raise InfrastructureFailure("cleanup", "Machine retained for unresolved ownership or outcome",
                                        machine_id=machine_id, retain_machine=True)
        self._destroy(machine_id)
        return "destroyed"

    def _release_pooled(self, machine_id: str) -> str:
        """Leave a healthy pool member stopped; destroy one that failed health."""
        healthy = (machine_id in self._terminal and machine_id not in self._retained
                   and machine_id not in self._cancelled)
        if healthy:
            stop_requested = False
            try:
                for _ in range(self._stop_polls):
                    state = self._status(machine_id)
                    if state == "stopped":
                        return "pooled_stopped"
                    if state in RUNNING_STATES and not stop_requested:
                        self._api("POST", f"/machines/{machine_id}/stop", {})
                        stop_requested = True
                    time.sleep(self._poll_seconds)
            except (InfrastructureFailure, RuntimeError, OSError):
                pass
        if machine_id in self._identity_lost:
            raise InfrastructureFailure("cleanup", "pooled Machine identity changed; cleanup withheld",
                                        machine_id=machine_id, retain_machine=True)
        self._destroy(machine_id)
        return "destroyed"

    def _destroy(self, machine_id: str) -> None:
        last_error: RuntimeError | None = None
        for attempt in range(3):
            try:
                # DELETE is idempotent for this exact gate Machine.  A 404
                # means an earlier request reached Fly even if its response
                # was lost, so the required terminal state already holds.
                self._api(
                    "DELETE", f"/machines/{machine_id}?force=true",
                    allowed_statuses=frozenset({404}),
                )
                return
            except RuntimeError as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(self._poll_seconds)
        assert last_error is not None
        raise last_error


def _module_name(module: str) -> str:
    return module.rsplit(".", 1)[-1]


# Native browser suites are declared in the lane map so the coverage contract
# names them, but a shard cannot run them: they need a headless browser and a
# disposable cluster, and the deploy-context browser proof
# (tools/release_browser_proof.qualified_selection -> SESSIONS_CHECK) runs
# them instead. Partitioning drops them from every shard.
BROWSER_PROOF_MODULES = frozenset({"test_brain_browser_native", "test_browser_sessions_native"})


# Estimated seconds for one module on a gate Machine. They only balance the
# shards; they never select or skip a module. tests/gate_manifest.json key
# "fly_module_weights_seconds" lists the heavy modules, seeded from the gate's
# own Fly timing reports (2026-09 to 2026-10). An unlisted module that starts
# private PostgreSQL clusters (a tests/native_case.py NativeCase user)
# defaults much heavier: on the shared-CPU gate Machine such modules measured
# up to twenty times slower than on the Mac.
DEFAULT_MODULE_WEIGHT_SECONDS = 5.0
NATIVE_MODULE_WEIGHT_SECONDS = 200.0
# Each Machine adds create and boot overhead, so a partial gate gets an extra
# Machine only when that moves at least this much estimated work off a shard.
MIN_SHARD_SECONDS = 300.0


def module_weight(
    module: str, weights: Mapping[str, float], native_modules: frozenset[str],
) -> float:
    name = _module_name(module)
    if name in weights:
        return float(weights[name])
    if name in native_modules or name.endswith("_native"):
        return NATIVE_MODULE_WEIGHT_SECONDS
    return DEFAULT_MODULE_WEIGHT_SECONDS


def pack_shards(
    modules: Iterable[str],
    labels: Iterable[int],
    *,
    weights: Mapping[str, float],
    native_modules: frozenset[str] = frozenset(),
) -> list[tuple[int, tuple[str, ...]]]:
    """Longest-processing-time-first packing of modules onto shard labels.

    Each module, heaviest first, goes to the shard with the least estimated
    load. Ties break on module name and on the lower label, so one module
    set and one weight table always give the same shards. A label that
    receives no module is dropped, so no shard is empty.
    """
    labels = sorted(set(labels))
    loads = {label: 0.0 for label in labels}
    members: dict[int, list[str]] = {label: [] for label in labels}
    weighted = sorted(
        ((module_weight(module, weights, native_modules), module) for module in modules),
        key=lambda item: (-item[0], item[1]))
    for weight, module in weighted:
        label = min(labels, key=lambda candidate: (loads[candidate], candidate))
        members[label].append(module)
        loads[label] += weight
    return [(label, tuple(members[label])) for label in labels if members[label]]


def partition_for_fly(
    shards: Iterable[Iterable[str]],
    *,
    pinned_modules: frozenset[str] = MACOS_PINNED_MODULES,
    proof_modules: frozenset[str] = BROWSER_PROOF_MODULES,
    weights: Mapping[str, float] | None = None,
    native_modules: frozenset[str] = frozenset(),
) -> tuple[list[tuple[int, tuple[str, ...]]], list[LocalExecutionRequest]]:
    """Keep macOS-pinned modules in their lane; balance the rest by weight.

    Every calibrated lane with a Linux-eligible module yields one Machine, and
    the eligible modules of all lanes are packed across those Machines by
    estimated seconds, so two heavy modules from one calibrated lane do not
    hold up the whole gate on one Machine. When the estimated work is more
    than those Machines can share evenly (a partial gate that touches few
    lanes), unused lane numbers add Machines, never more than the lane count,
    until no shard needs to carry more than the heaviest single module.
    """
    weights = weights or {}
    labels: list[int] = []
    eligible: list[str] = []
    local: list[LocalExecutionRequest] = []
    lane_count = 0
    for index, raw_modules in enumerate(shards, start=1):
        lane_count = index
        modules = tuple(module for module in raw_modules if _module_name(module) not in proof_modules)
        pinned = tuple(
            module for module in modules if _module_name(module) in pinned_modules)
        lane_eligible = tuple(module for module in modules if module not in pinned)
        if lane_eligible:
            labels.append(index)
            eligible.extend(lane_eligible)
        if pinned:
            local.append(LocalExecutionRequest(
                index, pinned, "macos_parity_module"))
    if eligible:
        estimates = [module_weight(module, weights, native_modules) for module in eligible]
        wanted = math.ceil(sum(estimates) / max(max(estimates), MIN_SHARD_SECONDS) - 1e-9)
        spare = [index for index in range(1, lane_count + 1) if index not in labels]
        labels.extend(spare[:max(0, wanted - len(labels))])
    remote = pack_shards(
        eligible, labels, weights=weights, native_modules=native_modules)
    return remote, local


def placement(
    shards: Iterable[Iterable[str]],
    *,
    weights: Mapping[str, float] | None = None,
    native_modules: frozenset[str] = frozenset(),
) -> list[tuple[int, str, tuple[str, ...]]]:
    """Each shard's label, platform and modules as dispatch_plan places them.

    ``linux`` shards are the gate Machines; ``macos`` shards are the parity
    groups the gate runs on a Mac. Browser proof modules leave every shard.
    """
    remote, local = partition_for_fly(
        shards, weights=weights, native_modules=native_modules)
    return sorted([(shard, "linux", modules) for shard, modules in remote]
                  + [(request.shard, "macos", request.modules) for request in local])


# The gate image's ENTRYPOINT (tools/fly-gate/Dockerfile); Fly appends init.cmd
# to it. -P keeps tools/operator.py from shadowing the standard operator
# module when the test-impact fallback runs this command directly.
GATE_ENTRYPOINT = ("python3", "-B", "-P", "tools/test_gate.py")


def shard_worker_args(shard: int, modules: Iterable[str]) -> list[str]:
    """The gate entrypoint arguments that run one shard's modules."""
    return ["--fly-worker", "--fly-shard", str(shard), "--fly-modules", *modules]


def describe_dispatch(
    config: FlyGateConfig, shard: int, modules: Iterable[str],
) -> ShardDispatch:
    """Build the exact, token-free Machine description for one shard."""
    module_tuple = tuple(modules)
    if not module_tuple:
        raise ValueError("cannot dispatch an empty Fly shard")
    identity = hashlib.sha256(
        f"{config.candidate}:{shard}:{','.join(module_tuple)}".encode()
    ).hexdigest()[:12]
    name = f"agentos-gate-{shard}-{identity}"
    # Fly appends init.cmd to GATE_ENTRYPOINT, so cmd carries arguments only.
    command = shard_worker_args(shard, module_tuple)
    # Command proofs carry one budget each; several may share one Machine
    # and run there one after another (agentos-gate boot is about 22 s each).
    budgets = (tuple(config.proof_budgets[name] for name in module_tuple)
               if all(name in config.proof_budgets for name in module_tuple) else None)
    budget = (budgets[0] if len(budgets) == 1 else budgets) if budgets else None
    if budgets:
        command += ["--release-budget", ",".join(str(seconds) for seconds in budgets)]
    machine_config: dict[str, object] = {
        "image": config.image,
        "auto_destroy": False,
        "restart": {"policy": "no"},
        # Performance CPUs (owner, 2026-10-08): on shared CPUs the native
        # PostgreSQL suites ran 13-20x slower than on a Mac once the burst
        # budget ran out, and one shard set the whole gate's wall clock.
        "guest": {"cpu_kind": "performance", "cpus": 2, "memory_mb": 4096},
        "init": {"cmd": command},
        "env": {
            "AGENTOS_CANDIDATE_COMMIT": config.candidate,
            **({"AGENTOS_CANDIDATE_TREE": config.tree} if config.tree else {}),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AGENTOS_DISK_FLOOR_BYTES": "0",
        },
        "metadata": {
            "candidate": config.candidate,
            "gate_shard": str(shard),
        },
    }
    return ShardDispatch(
        shard, module_tuple, config.candidate, config.image, name,
        machine_config, config.tree, config.manifest_digest, budget)


def dispatch_plan(
    config: FlyGateConfig, shards: Iterable[Iterable[str]],
) -> tuple[list[ShardDispatch], list[LocalExecutionRequest]]:
    """Place module shards by weight; a budgeted command proof keeps its own Machine."""
    shards = [tuple(modules) for modules in shards]
    proofs = [modules for modules in shards
              if modules and all(name in config.proof_budgets for name in modules)]
    others = [modules for modules in shards if modules not in proofs]
    remote, local = partition_for_fly(
        others, weights=config.module_weights, native_modules=config.native_modules)
    # Proof labels follow every module lane, so packing never shares them.
    remote += [(len(others) + index, modules) for index, modules in enumerate(proofs, 1)]
    return (
        [describe_dispatch(config, shard, modules) for shard, modules in remote],
        local,
    )


def _redact(value: object, secret: str) -> object:
    """Recursively redact the transport secret from retained evidence."""
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]") if secret else value
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact(item, secret) for item in value)
    if isinstance(value, dict):
        return {str(key): _redact(item, secret) for key, item in value.items()}
    return value


def _remote_verdict(
    dispatch: ShardDispatch, report: dict[str, object], output: str, secret: str,
) -> ShardVerdict:
    if report.get("schema") != "agentos.fly-shard-report.v1":
        raise InfrastructureFailure("report", "missing or invalid shard report")
    passed = report.get("passed")
    if not isinstance(passed, bool):
        raise InfrastructureFailure("report", "shard report lacks boolean verdict")
    evidence = report.get("evidence", [])
    if not isinstance(evidence, list) or not all(
            isinstance(item, str) for item in evidence):
        raise InfrastructureFailure("report", "shard report evidence is invalid")
    timing = validate_timing(report.get("timing"), modules=dispatch.modules,
        source="fly", candidate=dispatch.candidate, tree=dispatch.tree,
        manifest_digest=dispatch.manifest_digest)
    if dispatch.tree is None or dispatch.manifest_digest is None:
        timing = unknown_timing("missing_expected_identity")
    proofs = () if dispatch.budget_seconds is None else tuple(_redact(validate_proof_results(
        report.get("proofs"), modules=dispatch.modules, budget_seconds=dispatch.budget_seconds,
        passed=passed), secret))
    return ShardVerdict(
        dispatch.shard, dispatch.modules, passed, "fly",
        str(_redact(output, secret)),
        tuple(_redact(evidence, secret)), timing=timing, proofs=proofs,
    )


def _uploaded_output(transport, machine_id: str) -> str | None:
    """The shard's uploaded output when the transport collected one; else None.

    A missing, failed, or malformed upload never changes the verdict: the
    Machine log output already in hand stays the evidence.
    """
    fetch = getattr(transport, "full_output", None)
    if fetch is None:
        return None
    try:
        complete = fetch(machine_id)
    except Exception:
        return None
    return complete if isinstance(complete, str) and complete else None


def run_fly_gate(
    config: FlyGateConfig,
    shards: Iterable[Iterable[str]],
    *,
    transport: FlyTransport,
    local_execute: Callable[[LocalExecutionRequest], ShardVerdict],
    secret: str = "",
    monotonic: Callable[[], float] = time.monotonic,
    on_machine: Callable[[str], object] | None = None,
    sleep: Callable[[float], object] = time.sleep,
    max_machines: int | None = None,
) -> FlyGateResult:
    """Run local parity plus required remote shards.

    Remote assertion failures remain remote failures. Infrastructure failures
    block unless the owner explicitly permits a complete local rerun.
    Every Machine ID observed from create is registered before the next remote
    operation, handed to ``on_machine`` (the durable hold ledger) at once, and
    receives a terminal cleanup result in ``finally``. A post-run census
    fails the gate while any gate Machine is still running. ``max_machines``
    bounds how many Machines run at once; None launches every shard.
    """
    dispatches, local_requests = dispatch_plan(config, shards)
    result = FlyGateResult(passed=False)
    launched: list[dict[str, object]] = []
    run_id = uuid.uuid4().hex

    def register(entry, machine_id):
        record = ReconciliationRecord(entry["dispatch"].shard, str(machine_id))
        result.reconciliations.append(record)
        entry["machine_id"] = str(machine_id)
        entry["record"] = record
        if on_machine is not None:
            try:
                on_machine(str(machine_id))
            except OSError:
                pass  # The hold itself still parks the candidate until reconciled.

    def group_id(shard, modules, platform):
        digest = hashlib.sha256(json.dumps(list(modules)).encode()).hexdigest()[:12]
        return f"{run_id}:{platform}:{shard}:{digest}"

    def create(entry):
        # Only a create that left no Machine behind is safe to repeat.
        for attempt in range(1, CREATE_MANIFEST_ATTEMPTS + 1):
            entry["create_attempts"] = attempt
            try:
                return transport.create(entry["dispatch"])
            except RuntimeError as exc:
                if (attempt == CREATE_MANIFEST_ATTEMPTS
                        or "MANIFEST_UNKNOWN" not in str(exc)
                        or getattr(exc, "machine_id", None)):
                    raise
                sleep(CREATE_MANIFEST_RETRY_SECONDS)

    @contextmanager
    def interval(record, key):
        started = monotonic()
        try:
            yield
        finally:
            record[key] = monotonic() - started

    def execute_local(request, queued_at, attempt=1):
        source = ("local_macos" if request.reason == "macos_parity_module"
                  else "local_fallback")
        scheduling = monotonic() - queued_at
        verdict = local_execute(request)
        if verdict.source == "remote_macos":
            source = "remote_macos"
        identifier = group_id(request.shard, request.modules,
                              "macos" if source in ("local_macos", "remote_macos") else "linux")
        verdict = replace(verdict, group_id=identifier, attempt=attempt)
        return verdict, {"group_id": identifier, "attempt": attempt,
            "shard": request.shard, "modules": list(request.modules),
            "candidate": config.candidate, "tree": config.tree,
            "manifest_digest": config.manifest_digest,
            "source": source, "timing": verdict.timing,
            "local_scheduling_wait_seconds": scheduling,
            "outcome": "passed" if verdict.passed else "failed"}

    def launch(dispatch):
        entry: dict[str, object] = {
            "dispatch": dispatch, "machine_id": None, "record": None,
            "failure": None,
        }
        attempt_record = {"group_id": group_id(dispatch.shard, dispatch.modules, "linux"),
            "shard": dispatch.shard, "modules": list(dispatch.modules),
            "candidate": config.candidate, "tree": config.tree,
            "manifest_digest": config.manifest_digest,
            "attempt": 1, "source": "fly", "outcome": "unobservable",
            "requested_guest": dispatch.machine_config["guest"],
            "timing": ShardVerdict(0, (), False, "fly").timing,
            "coordinator": {"create_seconds": None, "boot_observation_seconds": None,
                "collection_seconds": None, "cleanup_seconds": None,
                "relationship": "observation_intervals_overlap_worker_execution"}}
        if dispatch.budget_seconds is not None:
            attempt_record["budget_seconds"] = (list(dispatch.budget_seconds)
                if isinstance(dispatch.budget_seconds, tuple) else dispatch.budget_seconds)
        entry["attempt"] = attempt_record
        result.attempts.append(attempt_record)
        coordinator = attempt_record["coordinator"]
        try:
            try:
                with interval(coordinator, "create_seconds"):
                    machine_id = create(entry)
            except InfrastructureFailure as exc:
                machine_id = exc.machine_id
                raise
            if not isinstance(machine_id, str) or not machine_id:
                raise InfrastructureFailure(
                    "create", "Fly returned no Machine id")
            register(entry, machine_id)
            try:
                with interval(coordinator, "boot_observation_seconds"):
                    transport.boot(machine_id)
            except InfrastructureFailure:
                raise
            except Exception as exc:
                raise InfrastructureFailure("boot", str(exc)) from exc
        except Exception as raw_exc:
            exc = raw_exc if isinstance(raw_exc, InfrastructureFailure) else (
                InfrastructureFailure("create", str(raw_exc)))
            machine_id = entry["machine_id"] or exc.machine_id
            if entry["record"] is None and machine_id:
                register(entry, machine_id)
            entry["failure"] = exc
        return entry

    def collect(entry):
        dispatch = entry["dispatch"]
        machine_id = entry["machine_id"]
        record = entry["record"]
        attempt_record = entry["attempt"]
        coordinator = attempt_record["coordinator"]
        collection_started = None
        try:
            failure = entry["failure"]
            if failure is not None:
                raise failure
            # Collection can wait for a running worker. It is NOT exclusive
            # work to add to worker duration or to concurrent candidate latency.
            collection_started = monotonic()
            try:
                output = transport.stream(machine_id)
            except InfrastructureFailure:
                raise
            except Exception as exc:
                raise InfrastructureFailure("stream", str(exc)) from exc
            try:
                transport.observe(machine_id)
            except Exception as exc:
                raise InfrastructureFailure("observation", str(exc)) from exc
            try:
                report = transport.report(machine_id)
                verdict = _remote_verdict(dispatch, report, output, secret)
            except InfrastructureFailure:
                raise
            except Exception as exc:
                raise InfrastructureFailure("report", str(exc)) from exc
            verdict = replace(verdict, group_id=attempt_record["group_id"])
            complete = _uploaded_output(transport, machine_id)
            if complete:
                verdict = replace(verdict, output=str(_redact(complete, secret)),
                                  output_channel=OUTPUT_CHANNEL_UPLOAD)
            attempt_record.update(timing=verdict.timing,
                outcome="passed" if verdict.passed else "failed",
                output_channel=verdict.output_channel)
            result.verdicts.append(verdict)
        except Exception as raw_exc:
            exc = raw_exc if isinstance(raw_exc, InfrastructureFailure) else (
                InfrastructureFailure("create", str(raw_exc)))
            reason = str(_redact(f"{exc.stage}: {exc.detail}", secret))
            fallback = LocalExecutionRequest(
                dispatch.shard, dispatch.modules, reason)
            if collection_started is not None:
                coordinator["collection_seconds"] = monotonic() - collection_started
                collection_started = None
            if config.allow_local_fallback and machine_id and not exc.retain_machine:
                result.fallbacks.append(fallback)
                verdict, local_attempt = execute_local(fallback, monotonic(), attempt=2)
                result.verdicts.append(verdict)
                result.attempts.append(local_attempt)
            else:
                blocker = {
                    "shard": dispatch.shard, "modules": list(dispatch.modules),
                    "reason": "fly_shard_unavailable", "app": config.app,
                    "machine_name": dispatch.machine_name,
                    "machine_id": machine_id, "stage": exc.stage, "retryable": False}
                if exc.stage == "create" and "MANIFEST_UNKNOWN" in reason:
                    blocker["detail"] = (
                        f"MANIFEST_UNKNOWN after {entry.get('create_attempts', 1)} "
                        f"create attempts: {reason}")[:300]
                result.infrastructure_blockers.append(blocker)
                result.verdicts.append(ShardVerdict(
                    dispatch.shard, dispatch.modules, False, "fly", reason,
                    group_id=attempt_record["group_id"]))
        finally:
            if collection_started is not None:
                coordinator["collection_seconds"] = monotonic() - collection_started
            if machine_id and record is not None:
                try:
                    with interval(coordinator, "cleanup_seconds"):
                        cleanup_result = transport.cleanup(machine_id)
                except Exception as exc:
                    record.cleanup_result = "cleanup_failed"
                    record.cleanup_detail = str(_redact(str(exc), secret))
                    result.infrastructure_blockers.append({"shard": dispatch.shard,
                        "modules": [], "reason": "fly_cleanup_unavailable",
                        "app": config.app, "machine_name": dispatch.machine_name,
                        "machine_id": machine_id, "retryable": False})
                else:
                    record.cleanup_result = (cleanup_result if cleanup_result in TERMINAL_CLEANUP_RESULTS
                                             else "destroyed")
                    for blocker in result.infrastructure_blockers:
                        if blocker["shard"] == dispatch.shard:
                            blocker["retryable"] = True

    # Launch every eligible shard (within the Machine window) before waiting
    # on local parity or any remote observation. The Machines therefore
    # execute concurrently while the Mac runs its pinned modules and remains
    # available for mission work. A bounded window launches the next shard
    # only after an earlier Machine reached its terminal cleanup.
    pending = list(dispatches)
    window = max_machines or len(pending)
    launched = [launch(pending.pop(0)) for _ in range(min(window, len(pending)))]

    if local_requests:
        # These groups use separate state and tmp roots. Run them with the
        # same parallelism as the canonical ten-shard local gate instead of
        # serializing the Mac-only portion of an offloaded gate.
        with ThreadPoolExecutor(
            max_workers=len(local_requests),
            thread_name_prefix="agentos-mac-gate",
        ) as executor:
            queued_at = monotonic()
            futures = [executor.submit(execute_local, request, queued_at)
                       for request in local_requests]
            for future in futures:
                verdict, attempt_record = future.result()
                result.verdicts.append(verdict)
                result.attempts.append(attempt_record)

    while launched:
        collect(launched.pop(0))
        if pending:
            launched.append(launch(pending.pop(0)))

    # The census is the gate's own proof that it left nothing running. An
    # unreadable census or a running gate Machine parks the candidate until
    # the deploy driver reconciles the app by exact id or a later census.
    try:
        census = transport.census_after_run()
    except Exception as exc:
        result.infrastructure_blockers.append({
            "shard": 0, "modules": [], "reason": "fly_census_unavailable",
            "app": config.app, "machine_name": None, "machine_id": None,
            "detail": str(_redact(str(exc), secret))[:200], "retryable": False})
        census_clean = False
    else:
        result.census = census
        known = {blocker.get("machine_id") for blocker in result.infrastructure_blockers}
        for row in census.get("running") or []:
            if row.get("id") in known:
                continue
            result.infrastructure_blockers.append({
                "shard": 0, "modules": [], "reason": "fly_running_machine_after_gate",
                "app": config.app, "machine_name": row.get("name"),
                "machine_id": row.get("id"), "retryable": False})
        census_clean = not census.get("running")

    result.passed = bool(result.verdicts) and census_clean and all(
        verdict.passed or macos_advisory(verdict) for verdict in result.verdicts) and all(
            record.cleanup_result in TERMINAL_CLEANUP_RESULTS
            for record in result.reconciliations)
    # The transport secret is not serialized, but a malicious/failed transport
    # may echo it.  Normalize all retained fields before the result escapes.
    if secret:
        clean = _redact(result.receipt(config.candidate), secret)
        result.verdicts = [
            ShardVerdict(
                item["shard"], tuple(item["modules"]), item["passed"],
                item["source"], item["output"], tuple(item["evidence"]),
                item["timing"], item["group_id"], item["attempt"], item["exit_code"],
                item["output_channel"], tuple(item.get("proofs", ())))
            for item in clean["verdicts"]
        ]
        result.attempts = clean["attempts"]
        result.infrastructure_blockers = clean["infrastructure_blockers"]
        result.census = clean["census"]
        result.fallbacks = [
            LocalExecutionRequest(
                item["shard"], tuple(item["modules"]), item["reason"])
            for item in clean["fallbacks"]
        ]
        for record, clean_record in zip(
                result.reconciliations, clean["reconciliation"]):
            record.machine_id = clean_record["machine_id"]
            record.cleanup_detail = clean_record["cleanup_detail"]
    return result


def receipt_json(result: FlyGateResult, candidate: str) -> str:
    return json.dumps(result.receipt(candidate), sort_keys=True)
