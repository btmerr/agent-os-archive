"""Owner-managed SSH runner lane.

The core remains authoritative. This module moves bounded execution requests
and immutable candidate/evidence bytes to and from configured clones. Claude
missions attach a core-owned approval relay; workers never open the graph.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
from dataclasses import dataclass
import hashlib
import json
import functools
import os
from pathlib import Path, PurePosixPath
import platform as _platform
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Mapping, Protocol, Sequence

from ..ids import canonical_json, content_digest
from .adapter import RunContext
from .sandbox import build_profile


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DESTINATION = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._:-]*$")
_ENGINE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_PLATFORM_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_PLATFORM_VERSION = re.compile(r"^\d+(?:\.\d+)*$")
_BRANCH = re.compile(r"^agentos/[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
_OID = re.compile(r"^[0-9a-f]{40}$")
_PROFILE_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_CANARY_OUTCOME = re.compile(r"^\d+$")
SAFE_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
MAX_SYNC_BYTES = 256 * 1024 * 1024
MAX_CLOCK_SKEW_SECONDS = 120
CONTAINMENT_UNPROVEN = "remote.containment_unproven"
EXECUTION_EFFORT_SCHEMA = 'agentos.remote-execution-effort.v1'
CONFIGURATION_SNAPSHOT_SCHEMA = "agentos.configuration-snapshot.v1"
#: Repository directories engine CLIs load skills from (Codex, Claude Code,
#: OpenCode). Skills under an engine's own home directory are ambient
#: configuration Agent OS cannot observe; no snapshot claims them.
SKILL_ROOTS = (".agents/skills", ".claude/skills", ".codex/skills",
               ".opencode/skill", ".opencode/skills")
SNAPSHOT_MIXED = "configuration_snapshot.mixed"
SNAPSHOT_MISSING = "configuration_snapshot.missing"
SNAPSHOT_UNVERIFIABLE = "configuration_snapshot.unverifiable"
_SNAPSHOT_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_BINDING_KEYS = frozenset({"schema", "skills", "tool_descriptions", "digest"})
#: Launcher contract version this core expects on a remote checkout. A host
#: whose checkout predates the constant reports none and is refused placement.
LAUNCHER_PROTOCOL_VERSION = 1

DARWIN_ONLY_CAPABILITIES = frozenset({
    "ios-simulator", "macos", "sandbox-exec", "seatbelt", "simctl",
    "simulator", "xcode", "xcodebuild",
})


def _normalized_platform_identifier(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise HostConfigError(f"hosts.{field}_invalid", str(value))
    normalized = value.strip().lower()
    aliases = (
        {"macos": "darwin", "osx": "darwin"}
        if field == "os" else
        {"aarch64": "arm64", "amd64": "x86_64", "x64": "x86_64"}
        if field == "architecture" else {}
    )
    normalized = aliases.get(normalized, normalized)
    if not _PLATFORM_IDENTIFIER.fullmatch(normalized):
        raise HostConfigError(f"hosts.{field}_invalid", str(value))
    return normalized


def normalized_platform_requirement(raw: object) -> dict | None:
    """Canonical approved platform requirement, or ``None`` for legacy jobs."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) != {
            "os", "architecture", "minimum_version", "capabilities"}:
        return None
    try:
        os_name = _normalized_platform_identifier(raw["os"], field="os")
        architecture = _normalized_platform_identifier(
            raw["architecture"], field="architecture")
        minimum = raw["minimum_version"]
        if minimum is not None:
            if not isinstance(minimum, str) or not _PLATFORM_VERSION.fullmatch(
                    minimum.strip()):
                return None
            minimum = minimum.strip()
        capabilities_raw = raw["capabilities"]
        if (not isinstance(capabilities_raw, (list, tuple))
                or not all(isinstance(item, str)
                           for item in capabilities_raw)):
            return None
        capabilities = tuple(sorted({
            _normalized_platform_identifier(item, field="capabilities")
            for item in capabilities_raw
        }))
    except HostConfigError:
        return None
    return {
        "os": os_name, "architecture": architecture,
        "minimum_version": minimum, "capabilities": capabilities,
    }


def requirement_needs_darwin(raw: object) -> bool:
    requirement = normalized_platform_requirement(raw)
    if requirement is None:
        return False
    return (requirement["os"] == "darwin"
            or bool(set(requirement["capabilities"])
                    & DARWIN_ONLY_CAPABILITIES))


def describe_platform_requirement(raw: object) -> str:
    requirement = normalized_platform_requirement(raw)
    if requirement is None:
        return "platform requirement unavailable"
    minimum = requirement["minimum_version"] or "any"
    capabilities = ",".join(requirement["capabilities"]) or "none"
    return (
        f"os={requirement['os']} architecture={requirement['architecture']} "
        f"minimum_version={minimum} capabilities={capabilities}"
    )


def leased_reason(engine_id: str, host_name: str) -> str:
    """Why a declared Fly host cannot take another run yet."""
    return f"queued: engine {engine_id} host {host_name} leased by a running turn or run"


def unplaced_reason(engine_id: str, raw_requirement: object, *, remote_only: bool,
                    prefix: str = "queued: no host advertises ") -> str:
    """Why no host takes a run; a remote-only engine names its Fly host."""
    if remote_only:
        return (f"queued: no host advertises engine {engine_id} "
                "(no local CLI and no Fly host is available)")
    return prefix + describe_platform_requirement(raw_requirement)


#: The launch-path legs a structured transport failure is attributed to.
#: ``transfer`` covers every ssh/rsync/scp byte movement (payload, branch,
#: control file); ``supervisor_boot`` covers observing the remote
#: supervisor's liveness/outcome channel; the rest name themselves.
REMOTE_LEGS = (
    "transfer",
    "containment_establishment",
    "supervisor_boot",
    "engine_initialization",
    "engine_execution",
    "artifact_handshake",
)

# Secret shapes redacted from every persisted argv/stderr fragment. The
# labeled and bearer forms catch credential material engines echo on
# failure; the token-prefix form catches bare provider keys.
_SECRET_LABEL = (r"(?i)\b(token|password|secret|api[_-]?key|authorization|credential"
                 r"|private[_-]?key)\b")
_SECRET_VALUE = r"(?:\"[^\s\"]*\"|'[^\s']*'|[^\s,;]+)"
_SECRET_LABELED = re.compile(_SECRET_LABEL + r"(\s*[=:]\s*|\s+)" + _SECRET_VALUE)
#: In a model's reply the word after a label is ordinary prose; only an
#: assignment is credential-shaped there.
_SECRET_ASSIGNED = re.compile(_SECRET_LABEL + r"(\s*=\s*)" + _SECRET_VALUE)
_SECRET_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{6,}")
_SECRET_TOKEN = re.compile(
    r"\b(?:sk|ghp|gho|ghu|ghs|ghr|xox[bap])-[A-Za-z0-9_-]{8,}\b"
    r"|github_pat_[A-Za-z0-9_]{10,}")


def redact_secret_material(text: object, *, prose: bool = False) -> str:
    """Strip credential/secret material from evidence before it persists.

    ``prose`` is for a model's reply that Agent OS parses and acts on. There
    "authorization check." must survive: 2026-11-10 a planner's restated
    requirement lost that word and its valid split was refused twice.
    """
    redacted = _SECRET_BEARER.sub("Bearer <redacted>", str(text))
    redacted = _SECRET_TOKEN.sub("<redacted>", redacted)
    return (_SECRET_ASSIGNED if prose else _SECRET_LABELED).sub(
        lambda match: match.group(1) + match.group(2) + "<redacted>", redacted)


#: Bounded operator-visible terminal engine frame (JSONL result/error class).
_PROVIDER_FRAME_LIMIT = 400
#: Markers for the observed authentication-death class (claude
#: ``Not logged in - Please run /login`` and siblings). Kept narrow so an
#: SSH ``permission denied`` never durable-parks an engine pair.
_AUTH_FAILURE_MARKERS = (
    "not logged in",
    "please run /login",
    "run /login",
    "authentication_failed",
    "not authenticated",
    "unauthenticated",
    "unauthorized",
    "oauth session",
    "credential",
)


def _frame_from_jsonl(text: str) -> str:
    """Last JSONL result/error object, preferring a string ``result``."""
    for line in reversed(str(text or "").splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        result = event.get("result")
        if event.get("type") == "result" or event.get("is_error"):
            if isinstance(result, str) and result.strip():
                return result.strip()
            return json.dumps(event, separators=(",", ":"), ensure_ascii=True)
        error = event.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
        if isinstance(error, dict):
            message = error.get("message") or error.get("msg")
            if isinstance(message, str) and message.strip():
                return message.strip()
    return ""


def _frame_from_tail(text: str) -> str:
    for line in reversed(str(text or "").splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def extract_terminal_provider_frame(stdout: object = "",
                                    stderr: object = "") -> str:
    """Bounded, redacting terminal provider frame from engine stdio.

    Prefers the last JSONL result/error object (the observed claude
    ``Not logged in - Please run /login`` stdout class) and falls back to
    the last non-empty stdio line. Secret material is redacted. Empty
    stderr / launcher.log does not hide a stdout frame.
    """
    for text in (str(stdout or ""), str(stderr or "")):
        frame = _frame_from_jsonl(text) or _frame_from_tail(text)
        if frame:
            return redact_secret_material(frame)[:_PROVIDER_FRAME_LIMIT]
    return ""


def is_authentication_failure_frame(text: object) -> bool:
    """True for the authentication-death class the remote canary parks on."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _AUTH_FAILURE_MARKERS)


def _read_engine_stdio(engine_dir: Path) -> tuple[str, str]:
    stdout = stderr = ""
    try:
        stdout = (engine_dir / "stdout").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        pass
    try:
        stderr = (engine_dir / "stderr").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        pass
    return stdout, stderr


def provider_failed_reason(
    outcome: Mapping[str, object], *, stdio_dir: Path | None = None,
    host_name: str | None = None,
) -> str:
    """Compose a failed-run blocked_reason, shared by the local and remote
    observation paths.

    Prefers the sanitized ``provider_frame`` stamped on the outcome, then
    falls back to the persisted stdout/stderr in ``stdio_dir`` so an
    operator can diagnose a one-second quota or auth death instead of a
    bare ``run.provider_failed``.
    """
    status = str(outcome.get("status") or "provider_failed")
    prefix = f"run.{status} on {host_name}" if host_name else f"run.{status}"
    frame = str(outcome.get("provider_frame") or "").strip()
    if not frame and stdio_dir is not None:
        frame = extract_terminal_provider_frame(*_read_engine_stdio(stdio_dir))
    if frame:
        return redact_secret_material(f"{prefix}: {frame}")[:400]
    return prefix[:400]


def _stamp_provider_frame(outcome: dict, engine_dir: Path) -> dict:
    """Copy a sanitized terminal frame onto a failed engine outcome."""
    final = dict(outcome)
    if str(final.get("status") or "") == "succeeded":
        return final
    existing = str(final.get("provider_frame") or "").strip()
    if existing:
        final["provider_frame"] = redact_secret_material(
            existing)[:_PROVIDER_FRAME_LIMIT]
        return final
    stdout, stderr = _read_engine_stdio(engine_dir)
    frame = extract_terminal_provider_frame(stdout, stderr)
    if frame:
        final["provider_frame"] = frame
    return final


_CANARY_RUN_SUFFIX = re.compile(r"(canary-[A-Za-z0-9_.-]*?)[0-9a-f]{12}\b")


def _argv_shape(argv: Sequence[object]) -> tuple[str, ...]:
    """A sanitized argv shape: redacted, with overlong arguments (embedded
    profiles, prompts, payloads) abbreviated to head + length so persisted
    evidence shows the command's shape, never its secrets."""
    shape = []
    for value in argv:
        text = redact_secret_material(value)
        if '/.agentos-remote/canaries/' in text:
            text = _CANARY_RUN_SUFFIX.sub(r'\1<run>', text)
        if len(text) > 120:
            text = f"{text[:80]}...<{len(text)} chars>"
        shape.append(text)
    return tuple(shape)


def _stderr_tail(stderr: object, *, limit: int = 1000) -> str:
    return redact_secret_material(" ".join(str(stderr or "").split()))[-limit:]


@dataclass(frozen=True)
class TransportFailure:
    """Structured, leg-attributed remote transport failure evidence.

    Follows the GateVerdict pattern: one frozen value type, constructed via
    the named constructors below, validated at construction. ``argv_shape``,
    ``stderr_tail`` and ``stdout_tail`` are redacted in ``__post_init__`` so
    no construction path can persist raw credential material.
    """
    code: str
    host: str
    leg: str
    engine: str | None = None
    exit_code: int | None = None
    argv_shape: tuple[str, ...] = ()
    stderr_tail: str = ""
    detail: str = ""
    provider_frame: str = ""
    stdout_tail: str = ""

    def __post_init__(self) -> None:
        if self.leg not in REMOTE_LEGS:
            raise ValueError(f"remote.leg_invalid: {self.leg!r}")
        object.__setattr__(self, "argv_shape", _argv_shape(self.argv_shape))
        object.__setattr__(self, "stderr_tail", _stderr_tail(self.stderr_tail))
        object.__setattr__(self, "stdout_tail", _stderr_tail(self.stdout_tail))
        object.__setattr__(
            self, "detail", redact_secret_material(self.detail)[:400])
        object.__setattr__(
            self, "provider_frame",
            redact_secret_material(self.provider_frame)[:_PROVIDER_FRAME_LIMIT])

    @classmethod
    def process_exit(
        cls, *, code: str, host: str, leg: str, engine: str | None = None,
        argv: Sequence[object] = (), exit_code: int | None = None,
        stderr: object = "", detail: str = "", provider_frame: str = "",
        stdout: object = "",
    ) -> "TransportFailure":
        """A transport subprocess exited nonzero (or a remote step reported
        one): carries the command shape, exit code, and stdio tails."""
        return cls(code=code, host=host, leg=leg, engine=engine,
                   exit_code=exit_code, argv_shape=tuple(argv),
                   stderr_tail=str(stderr or ""), detail=detail,
                   provider_frame=provider_frame, stdout_tail=str(stdout or ""))

    @classmethod
    def refused(
        cls, *, code: str, host: str, leg: str, engine: str | None = None,
        detail: str = "", provider_frame: str = "",
    ) -> "TransportFailure":
        """A leg refused without a process exit: validation, attestation
        disagreement, missing or ambiguous remote evidence."""
        return cls(code=code, host=host, leg=leg, engine=engine,
                   detail=detail, provider_frame=provider_frame)

    def to_evidence(self) -> dict:
        """The JSON-safe, redacted evidence record for durable persistence."""
        return {
            "code": self.code, "host": self.host, "leg": self.leg,
            "engine": self.engine, "exit_code": self.exit_code,
            "argv_shape": list(self.argv_shape),
            "stderr_tail": self.stderr_tail, "detail": self.detail,
            "provider_frame": self.provider_frame,
            "stdout_tail": self.stdout_tail,
        }


class RemoteError(RuntimeError):
    """A host-scoped infrastructure failure safe for free retry.

    Carries one structured ``TransportFailure``; the leg-attributed fields
    are mirrored as attributes for the existing catch sites that read
    ``code``/``host``/``detail``.
    """

    infrastructure = True

    def __init__(self, failure: TransportFailure) -> None:
        self.failure = failure
        self.code = failure.code
        self.host = failure.host
        self.leg = failure.leg
        self.engine = failure.engine
        self.exit_code = failure.exit_code
        self.argv_shape = failure.argv_shape
        self.stderr_tail = failure.stderr_tail
        self.stdout_tail = failure.stdout_tail
        self.detail = failure.detail
        self.provider_frame = failure.provider_frame
        # The tail carries the real error (2026-10-30: parks and job errors
        # read "remote.command_failed" with no cause). It is redacted and
        # bounded already; it is untrusted process output, never instructions.
        tail = failure.stderr_tail or failure.stdout_tail
        super().__init__(
            f"{failure.code} on {failure.host} [{failure.leg}]"
            + (f" engine={failure.engine}" if failure.engine else "")
            + (f": {failure.detail}" if failure.detail else "")
            + (f" (output: {tail[-300:]})" if tail else ""))


def _engine_attributed(exc: RemoteError, engine: str) -> RemoteError:
    """Re-raise ``exc``'s evidence with the engine identity attached when
    the failing layer did not know it; never rewrites attributed evidence."""
    failure = getattr(exc, "failure", None)
    if failure is None or failure.engine:
        return exc
    return RemoteError(dataclasses.replace(failure, engine=engine))


#: The roles a hosts.json entry may declare.
HOST_ROLES = frozenset({"oracle"})


class HostConfigError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class RemoteHost:
    name: str
    destination: str
    repository_path: str
    engines: tuple[str, ...]
    #: Declared per-engine concurrent-run capacity, e.g. ``(("codex", 2),)``.
    #: Keys are always a subset of ``engines`` (validated in ``from_dict``);
    #: an engine present in ``engines`` but absent here has no declared
    #: capacity and defaults to one slot (see ``engine_slot_cap``).
    engine_slots: tuple[tuple[str, int], ...] = ()
    os: str = "darwin"
    architecture: str = "arm64"
    version: str = "0"
    capabilities: tuple[str, ...] = ()
    #: ``ssh`` (the owner-managed SSH lane) or ``fly`` (one Fly app per
    #: engine, driven through the Machines API by ``runner.fly_exec``).
    kind: str = "ssh"
    #: The ``fly_exec.FlyMachineSpec`` for a ``fly`` host; ``None`` for ssh.
    fly: object = None
    #: Declared host roles. ``oracle`` reserves the host for Oracle turns:
    #: ``select_cli_transport`` sends them here first and Build placement
    #: skips it while another declared host advertises the engine.
    roles: tuple[str, ...] = ()

    def engine_slot_cap(self, engine_id: str, *, default: int = 1) -> int:
        return dict(self.engine_slots).get(engine_id, default)

    def supports(self, raw_requirement: object) -> bool:
        """Whether every approval-bound platform fact is declared here."""
        requirement = normalized_platform_requirement(raw_requirement)
        if requirement is None:
            # A Fly worker takes only missions that declared a Linux platform.
            return raw_requirement is None and self.kind != "fly"
        if requirement_needs_darwin(requirement) and self.os != "darwin":
            return False
        if (self.os != requirement["os"]
                or self.architecture != requirement["architecture"]):
            return False
        minimum = requirement["minimum_version"]
        if minimum is not None:
            current = tuple(int(part) for part in self.version.split("."))
            required = tuple(int(part) for part in minimum.split("."))
            width = max(len(current), len(required))
            padded_current = current + (0,) * (width - len(current))
            padded_required = required + (0,) * (width - len(required))
            if padded_current < padded_required:
                return False
        return set(requirement["capabilities"]).issubset(self.capabilities)

    def to_dict(self) -> dict:
        """The normalized, credential-free registry shape for this host."""
        return {
            "name": self.name,
            "destination": self.destination,
            "repository_path": self.repository_path,
            "engines": sorted(self.engines),
            "engine_slots": dict(self.engine_slots),
            "os": self.os,
            "architecture": self.architecture,
            "version": self.version,
            "capabilities": sorted(self.capabilities),
            # SSH entries keep their historical shape, so their registry
            # identity does not change when this field exists.
            **({"kind": "fly", "fly": self.fly.to_dict()} if self.kind == "fly" else {}),
            # Likewise, hosts without declared roles keep their identity.
            **({"roles": list(self.roles)} if self.roles else {}),
        }

    @classmethod
    def from_dict(cls, raw: object) -> "RemoteHost":
        if not isinstance(raw, dict):
            raise HostConfigError("hosts.entry_not_object")
        allowed = {
            "name", "destination", "repository_path", "engines",
            "engine_slots", "os", "architecture", "version", "capabilities",
            "kind", "fly", "roles",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise HostConfigError("hosts.unknown_field", ",".join(unknown))
        name, destination, repository_path = (
            raw.get("name"), raw.get("destination"), raw.get("repository_path"))
        engines = raw.get("engines")
        os_name = _normalized_platform_identifier(raw.get("os"), field="os")
        architecture = _normalized_platform_identifier(
            raw.get("architecture"), field="architecture")
        version_raw = raw.get("version")
        if (not isinstance(version_raw, str)
                or not _PLATFORM_VERSION.fullmatch(version_raw.strip())):
            raise HostConfigError("hosts.version_invalid", str(version_raw))
        version = version_raw.strip()
        capabilities_raw = raw.get("capabilities")
        if (not isinstance(capabilities_raw, list)
                or not all(isinstance(item, str)
                           for item in capabilities_raw)):
            raise HostConfigError(
                "hosts.capabilities_invalid", str(capabilities_raw))
        capabilities = tuple(sorted(
            _normalized_platform_identifier(item, field="capabilities")
            for item in capabilities_raw))
        if len(set(capabilities)) != len(capabilities):
            raise HostConfigError("hosts.capabilities_duplicate")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise HostConfigError("hosts.name_invalid", str(name))
        roles = raw.get("roles", [])
        if (not isinstance(roles, list)
                or not all(isinstance(role, str) and role in HOST_ROLES
                           for role in roles)
                or len(set(roles)) != len(roles)):
            raise HostConfigError("hosts.roles_invalid", str(roles))
        kind, fly = raw.get("kind", "ssh"), None
        if kind == "fly":
            from .fly_exec import fly_host_facts
            destination, fly = fly_host_facts(
                raw, os_name=os_name, capabilities=capabilities)
        elif kind != "ssh" or "fly" in raw:
            raise HostConfigError("hosts.kind_invalid", str(kind))
        if (not isinstance(destination, str)
                or not _DESTINATION.fullmatch(destination)
                or destination.startswith("-")):
            raise HostConfigError("hosts.destination_invalid", str(destination))
        if (not isinstance(repository_path, str)
                or not PurePosixPath(repository_path).is_absolute()
                or ".." in PurePosixPath(repository_path).parts):
            raise HostConfigError("hosts.repository_path_invalid", str(repository_path))
        if (not isinstance(engines, list) or not engines
                or not all(isinstance(e, str) and _ENGINE.fullmatch(e) for e in engines)
                or len(set(engines)) != len(engines)):
            raise HostConfigError("hosts.engines_invalid", str(engines))
        engine_slots_raw = raw.get("engine_slots", {})
        if engine_slots_raw is None:
            engine_slots_raw = {}
        if not isinstance(engine_slots_raw, dict):
            raise HostConfigError("hosts.engine_slots_invalid", str(engine_slots_raw))
        for slot_engine, slot_value in engine_slots_raw.items():
            if slot_engine not in engines:
                raise HostConfigError(
                    "hosts.engine_slots_engine_unknown", str(slot_engine))
            if (isinstance(slot_value, bool)
                    or not isinstance(slot_value, int) or slot_value <= 0):
                raise HostConfigError(
                    "hosts.engine_slots_value_invalid",
                    f"{slot_engine}={slot_value!r}")
        # Configuration is intentionally incapable of carrying credentials.
        serialized = json.dumps(raw).lower()
        if any(word in serialized for word in ("token", "password", "secret", "private_key", "credential")):
            raise HostConfigError("hosts.credentials_forbidden")
        return cls(name, destination, repository_path, tuple(engines),
                   tuple(sorted(engine_slots_raw.items())), os_name,
                   architecture, version, capabilities, kind, fly,
                   tuple(roles))


def oracle_role_first(hosts) -> list:
    """``hosts`` with those declaring the ``oracle`` role first (stable)."""
    return sorted(hosts, key=lambda host: "oracle" not in getattr(host, "roles", ()))


@functools.lru_cache(maxsize=1)
def local_platform() -> RemoteHost:
    """The platform facts this process's own host advertises for placement.

    Capabilities are observed, never declared: ``macos`` on Darwin, ``sandbox-exec``
    when the binary exists, and the Xcode family when ``xcodebuild`` is on PATH.
    """
    system = _platform.system().lower()
    capabilities: list[str] = []
    if system == "darwin":
        capabilities.append("macos")
        if Path("/usr/bin/sandbox-exec").is_file():
            capabilities.append("sandbox-exec")
        if shutil.which("xcodebuild"):
            capabilities.extend(("xcode", "xcodebuild", "simctl"))
    raw = _platform.mac_ver()[0] if system == "darwin" else _platform.release()
    numeric = re.match(r"\d+(\.\d+)*", raw or "")
    return RemoteHost(name="local", destination="", repository_path="", engines=(), os=system,
                      architecture=_platform.machine(), version=numeric.group(0) if numeric else "0",
                      capabilities=tuple(capabilities))


def load_hosts(state_root: Path | str) -> tuple[RemoteHost, ...]:
    """Strictly load ``state-root/hosts.json``; absence means local-only."""
    path = Path(state_root) / "hosts.json"
    if not path.exists():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HostConfigError("hosts.json_invalid", type(exc).__name__) from exc
    entries = raw.get("hosts") if isinstance(raw, dict) and set(raw) == {"hosts"} else raw
    if not isinstance(entries, list):
        raise HostConfigError("hosts.root_invalid")
    hosts = tuple(RemoteHost.from_dict(entry) for entry in entries)
    names = [host.name for host in hosts]
    if len(set(names)) != len(names):
        raise HostConfigError("hosts.name_duplicate")
    # One Fly app is one credential isolation unit (owner ruling 2026-10-07):
    # every host in an app serves that app's one engine. Several Machines may
    # share the app (owner ruling 2026-10-27: more claude and codex capacity),
    # each as its own host with its own Machine and volume, and at most one
    # host per app may leave its Machine to be created on first use.
    by_app: dict[str, list[RemoteHost]] = {}
    for host in hosts:
        if host.kind == "fly":
            by_app.setdefault(host.fly.app, []).append(host)
    for app, group in by_app.items():
        if len({tuple(host.engines) for host in group}) != 1:
            raise HostConfigError("hosts.fly_app_engine_mismatch", app)
        machines = [host.fly.machine for host in group]
        if len(set(machines)) != len(machines):
            raise HostConfigError("hosts.fly_app_machine_duplicate", app)
        volumes = [host.fly.volume for host in group]
        if len(set(volumes)) != len(volumes):
            raise HostConfigError("hosts.fly_app_volume_duplicate", app)
    return hosts


def hosts_registry_identity(hosts: Sequence[RemoteHost]) -> str:
    """Digest the normalized registry, not its incidental JSON formatting."""
    normalized = json.dumps(
        [host.to_dict() for host in hosts],
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


class RemoteTransport(Protocol):
    def probe(self, host: RemoteHost) -> dict: ...
    def run(self, host: RemoteHost, argv: Sequence[str], *, timeout: float = 30) -> dict: ...
    def launch(self, host: RemoteHost, request: dict) -> dict: ...
    def poll(self, host: RemoteHost, location: dict) -> dict: ...
    def cancel(self, host: RemoteHost, location: dict) -> dict: ...
    def observe_candidate(self, host: RemoteHost, worktree: str,
                          base_commit: str, *, max_diff_bytes: int = 131072) -> dict: ...
    def sync_artifacts(self, host: RemoteHost, remote_dir: str, local_dir: Path,
                       *, max_bytes: int = MAX_SYNC_BYTES) -> dict: ...
    def transfer_branch(self, host: RemoteHost, repository: str, branch: str,
                        head: str) -> dict: ...
    def reclaim(self, host: RemoteHost, worktree: str, run_dir: str) -> dict: ...


def quote_remote(argv: Sequence[str]) -> str:
    """Encode argv as one POSIX command without interpolation ambiguity."""
    if not argv or not all(isinstance(value, str) and "\x00" not in value for value in argv):
        raise ValueError("remote argv must be non-empty NUL-free strings")
    return " ".join(shlex.quote(value) for value in argv)


def _containment_probe(
    transport: "RemoteTransport", host: RemoteHost, argv: list[str], *,
    step: str, timeout: float, engine: str | None = None,
) -> dict:
    """Run one containment probe over the transport seam; fail closed."""
    try:
        result = transport.run(host, argv, timeout=timeout,
                               leg="containment_establishment")
    except RemoteError as exc:
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail=f"{step}:{exc.code}")) from exc
    except TimeoutError as exc:
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail=f"{step}:timeout")) from exc
    if not isinstance(result, dict) or not isinstance(result.get("stdout"), str):
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail=f"{step}:ambiguous_response"))
    return result


def establish_remote_containment(
    transport: "RemoteTransport", host: RemoteHost, *, profile: str,
    timeout: float = 15, engine: str | None = None,
) -> dict:
    """Prove write containment on ``host`` before any mission payload reaches it.

    Three probes run over the existing ``transport.run`` seam, in order:
    Seatbelt (``sandbox-exec``) availability, content-digest agreement on the
    exact profile that will govern this run, and a canary write outside the
    granted roots that must be denied by the host's kernel enforcement. Any
    probe failure, timeout, version disagreement, or ambiguous response
    refuses with ``remote.containment_unproven`` naming the failing probe --
    this never falls back to an uncontained dispatch. On success it returns
    the attestation facts (host identity, profile digest, containment mode)
    the caller composes into the run binding.
    """
    capability = _containment_probe(transport, host, [
        "/bin/sh", "-lc",
        "printf '%s\\n' \"$(hostname)\" "
        "\"$(command -v /usr/bin/sandbox-exec || printf MISSING)\"",
    ], step="sandbox_profile_unsupported", timeout=timeout, engine=engine)
    lines = capability["stdout"].splitlines()
    if (len(lines) != 2 or not lines[0].strip()
            or lines[1].strip() in ("", "MISSING")):
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail="sandbox_profile_unsupported"))
    host_identity = lines[0].strip()

    local_digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()
    digest_probe = _containment_probe(transport, host, [
        "/bin/sh", "-lc",
        f"printf '%s' {shlex.quote(profile)} | shasum -a 256 | cut -d' ' -f1",
    ], step="profile_digest_mismatch", timeout=timeout, engine=engine)
    remote_digest = digest_probe["stdout"].strip()
    if (not _PROFILE_DIGEST.fullmatch(remote_digest)
            or remote_digest != local_digest):
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail="profile_digest_mismatch"))

    canary_path = str(PurePosixPath(host.repository_path)
                      / ".agentos-remote-containment-canary")
    canary_write = (
        f"echo canary > {shlex.quote(canary_path)} 2>/dev/null; "
        f"code=$?; rm -f {shlex.quote(canary_path)} 2>/dev/null; echo $code"
    )
    canary_probe = _containment_probe(transport, host, [
        "/bin/sh", "-lc",
        "sandbox-exec -p " + shlex.quote(profile)
        + " /bin/sh -c " + shlex.quote(canary_write),
    ], step="writable_root_confinement_failed", timeout=timeout, engine=engine)
    outcome = canary_probe["stdout"].strip()
    if not _CANARY_OUTCOME.fullmatch(outcome) or int(outcome) == 0:
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name,
            leg="containment_establishment", engine=engine,
            detail="writable_root_confinement_failed"))

    return {
        "mode": "remote",
        "host_identity": host_identity,
        "profile_digest": "sha256:" + local_digest,
    }


def _adapter_registry() -> dict:
    """Engine id -> adapter class, imported lazily so this module stays
    importable on a bare remote host before any engine CLI exists."""
    from .codex import CodexAdapter
    from .claude import ClaudeAdapter
    from .grok import GrokAdapter
    from .kimi import KimiAdapter
    from .hermes import HermesAdapter
    from .muse import MuseAdapter
    from .opencode import OpenCodeAdapter
    return {"codex": CodexAdapter, "claude": ClaudeAdapter,
            "grok": GrokAdapter, "kimi": KimiAdapter,
            "hermes": HermesAdapter, "muse": MuseAdapter,
            "opencode": OpenCodeAdapter}


def remote_run_tmpdir(run_dir: str) -> str:
    """The run-owned TMPDIR every remote launch grants and sets."""
    return str(PurePosixPath(str(run_dir)) / "tmp")


#: Run-relative directories that are executor scratch, not evidence. Both
#: transports prune exactly these before walking, measuring or packaging a run
#: directory, so they add no bytes and no diagnostics; a same-named directory
#: anywhere else in the run still travels.
#: - ``tmp``: the run's private TMPDIR (remote_run_tmpdir). On 2026-10-14 a
#:   passing GBD9QF run held 235 MB of test fixture repositories there.
#: - ``engine/state-root``: the executor's disposable AGENTOS_STATE_ROOT and
#:   engine homes (adapter.prepare_state_root). On 2026-11-03 Build 01M6G2PHS0's
#:   tests built a 373 MB repository-index there and a succeeded run's sync
#:   was refused as remote.artifacts_too_large.
#: - ``engine/codex-home/cache``: the Codex session home's plugin catalog
#:   cache (34 MB in the GBD9QF run); the home's sessions still travel.
#: Everything else (outcome, engine stdout/stderr, launch, verification and
#: manifest records) is delivery evidence and travels byte-for-byte.
RUN_SCRATCH_DIRS = ("tmp", "engine/state-root", "engine/codex-home/cache")
#: Oversized-evidence diagnostics name at most this many largest retained
#: files, each path shortened so the detail fits TransportFailure's bound.
ARTIFACT_LARGEST_COUNT = 5
_ARTIFACT_PATH_CHARS = 48

#: ``retained(src)``: sorted (run-relative path, bytes) of every regular file
#: (never a link) outside RUN_SCRATCH_DIRS; pruned directories are never
#: walked. Shared by the SSH measurement and Fly tar programs.
ARTIFACT_SELECTION_SOURCE = (
    "import os\n"
    f"SCRATCH=frozenset({list(RUN_SCRATCH_DIRS)!r})\n"
    "def retained(src):\n"
    "    files=[]\n"
    "    for root,dirs,names in os.walk(src):\n"
    "        rel=os.path.relpath(root,src)\n"
    "        dirs[:]=sorted(name for name in dirs if os.path.normpath(os.path.join(rel,name)) not in SCRATCH)\n"
    "        for name in sorted(names):\n"
    "            path=os.path.join(root,name)\n"
    "            if not os.path.islink(path) and os.path.isfile(path):\n"
    "                files.append((os.path.normpath(os.path.join(rel,name)),os.path.getsize(path)))\n"
    "    return files\n"
    "def largest(files):\n"
    f"    return sorted(files,key=lambda item:(-item[1],item[0]))[:{ARTIFACT_LARGEST_COUNT}]\n"
)

#: Measure a run directory's retained evidence against a cap. The first field
#: of line one is the retained byte count (where ``du -sk`` once answered); a
#: JSON line follows naming the largest files when over the cap, or, given a
#: staging directory, the hardlinked tree of retained files scp copies.
ARTIFACT_MEASURE_PROGRAM = ARTIFACT_SELECTION_SOURCE + (
    "import json,shutil,sys,tempfile\n"
    "src,cap=sys.argv[1],int(sys.argv[2])\n"
    "files=retained(src)\n"
    "total=sum(size for _,size in files)\n"
    "print('%d\\t%d'%(total,len(files)))\n"
    "if total>cap: print(json.dumps({'largest':largest(files)}))\n"
    "elif len(sys.argv)>3:\n"
    "    os.makedirs(sys.argv[3],mode=0o700,exist_ok=True)\n"
    "    tree=tempfile.mkdtemp(prefix='artifacts-',dir=sys.argv[3])\n"
    "    for rel,_ in files:\n"
    "        target=os.path.join(tree,rel)\n"
    "        os.makedirs(os.path.dirname(target),exist_ok=True)\n"
    "        try: os.link(os.path.join(src,rel),target)\n"
    "        except OSError: shutil.copyfile(os.path.join(src,rel),target)\n"
    "    print(json.dumps({'staged':tree}))\n"
)


def retained_artifacts(root: Path) -> list[tuple[str, int]]:
    """Local twin of ``retained``: regular files outside RUN_SCRATCH_DIRS."""
    files = []
    for directory, dirs, names in os.walk(root):
        relative = PurePosixPath(Path(directory).relative_to(root).as_posix())
        dirs[:] = sorted(name for name in dirs if str(relative / name) not in RUN_SCRATCH_DIRS)
        for name in sorted(names):
            path = Path(directory) / name
            if not path.is_symlink() and path.is_file():
                files.append((str(relative / name), path.stat().st_size))
    return files


def artifact_size_detail(total: int, max_bytes: int, largest: object) -> str:
    """Bounded, deterministic remote.artifacts_too_large detail: the retained
    byte count and the largest retained files, biggest first, ties by path."""
    entries = [tuple(item) for item in (largest if isinstance(largest, list) else ())
               if isinstance(item, (list, tuple)) and len(item) == 2
               and isinstance(item[0], str) and type(item[1]) is int]
    named = [f"{path if len(path) <= _ARTIFACT_PATH_CHARS else path[:22] + '...' + path[-23:]}={size}"
             for path, size in sorted(entries, key=lambda entry: (-entry[1], entry[0]))
             [:ARTIFACT_LARGEST_COUNT]]
    return f"{total} retained bytes > {max_bytes}" + (
        "; largest: " + ", ".join(named) if named else "")


def remote_launch_profile(request: dict) -> str:
    """The single ``build_profile`` derivation for remote launches.

    Both the real launch and the disposable launch canary build their
    Seatbelt profile through here, so the grant a canary proves is exactly
    the grant a real run gets: the worktree, the run directory, a run-owned
    TMPDIR, and the engine's declared session/auth paths
    (``sandbox_extra_writable``) -- never broader ambient credential roots.
    """
    engine = str(request.get("engine") or "")
    adapter = _adapter_registry().get(engine)
    extra = (tuple(getattr(adapter, "sandbox_extra_writable", ()))
             if adapter is not None else ())
    return build_profile(
        worktree=Path(str(request["worktree_path"])),
        run_dir=Path(str(request["run_dir"])),
        network=bool(request.get("network")),
        tmpdir=remote_run_tmpdir(str(request["run_dir"])),
        extra_writable=extra,
    )


def fly_launch_profile(request: dict) -> str:
    """The Linux counterpart of ``remote_launch_profile`` for a Fly worker.

    The same grants (worktree, run directory, run-owned TMPDIR, the engine's
    declared session/auth paths), with those paths rebased from this
    process's HOME onto the worker run user's HOME, plus the engine's API
    hosts for the run's allow-list proxy. The Linux launcher refuses any
    profile that is not this canonical text for the request it runs.
    """
    from .egress import normalize_target
    from .linux_sandbox import launch_profile, rebase_home
    adapter = _adapter_registry().get(str(request.get("engine") or ""))
    run_dir = str(request["run_dir"])
    return launch_profile(
        worktree=str(request["worktree_path"]), run_dir=run_dir,
        tmpdir=remote_run_tmpdir(run_dir),
        extra_writable=[rebase_home(path) for path in getattr(adapter, "sandbox_extra_writable", ())],
        allowlist=[normalize_target(host) for host in getattr(adapter, "egress_hosts", ())])


def launch_profile_for(host: "RemoteHost", request: dict) -> str:
    """The profile a real launch on ``host`` derives: Linux on Fly, else Seatbelt."""
    return fly_launch_profile(request) if host.kind == "fly" else remote_launch_profile(request)


def profile_binding_digest(profile: str, *, run_dir: str,
                           worktree_path: str) -> str:
    """Digest of a launch profile with its run-specific roots normalized out.

    Binds the GRANTS (engine session/auth paths, tmp policy, containment
    shape) rather than one run's paths, so a successful canary's digest can
    be checked for equality against the digest a later real launch derives
    for the same (host, engine) pair.
    """
    normalized = profile
    for placeholder, raw in (("<RUN_DIR>", str(run_dir)),
                             ("<WORKTREE>", str(worktree_path))):
        forms = {raw, Path(raw).resolve().as_posix()}
        for form in sorted(forms, key=len, reverse=True):
            normalized = normalized.replace(form, placeholder)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


MAX_BUNDLE_BYTES = 64 * 1024 * 1024


def fetch_candidate(transport, host, repository, branch, base, head, destination, reference):
    import base64
    from .worktrees import WorktreeManager
    _absolute_remote(repository, "remote.repository_invalid")
    if (not _BRANCH.fullmatch(branch) or not _OID.fullmatch(base)
            or not _OID.fullmatch(head)
            or not re.fullmatch(r"refs/agentos/incoming/[a-zA-Z0-9-]+", reference)):
        raise ValueError("remote.candidate_identity_invalid")
    program = (
        "import base64,pathlib,subprocess,sys,tempfile; "
        "repo,branch,base,head=sys.argv[1:]; "
        "git=lambda *a: subprocess.check_output(['git','-C',repo,*a]); "
        "assert git('rev-parse','refs/heads/'+branch).decode().strip()==head; "
        "git('merge-base','--is-ancestor',base,head); "
        "tmp=tempfile.TemporaryDirectory(prefix='agentos-return-'); "
        "bundle=pathlib.Path(tmp.name)/'candidate.bundle'; "
        "git('bundle','create',str(bundle),'refs/heads/'+branch,'^'+base); "
        f"assert bundle.stat().st_size<={MAX_BUNDLE_BYTES}; "
        "print(base64.b64encode(bundle.read_bytes()).decode()); tmp.cleanup()"
    )
    # A transport with its own digest-verified bundle channel (Fly) returns
    # the bytes; ``None`` keeps the inline base64 path of the SSH lane.
    reader = getattr(transport, "read_candidate_bundle", None)
    data = reader(host, repository, branch, base, head) if reader is not None else None
    if data is None:
        result = transport.run(host, ["python3", "-c", program, repository, branch, base, head])
        encoded = result["stdout"].strip()
        if len(encoded) > 4 * ((MAX_BUNDLE_BYTES + 2) // 3):
            raise ValueError("remote.candidate_bundle_too_large")
        data = base64.b64decode(encoded, validate=True)
    with tempfile.TemporaryDirectory(prefix="agentos-return-") as directory:
        bundle = Path(directory) / "candidate.bundle"
        bundle.write_bytes(data)
        def git(*args):
            result = WorktreeManager._run_git(Path(destination), "-c", "protocol.file.allow=always", *args)
            result.check_returncode()
            return result
        advertised = git("bundle", "list-heads", str(bundle)).stdout.splitlines()
        if advertised != [f"{head} refs/heads/{branch}"]:
            raise RemoteError(TransportFailure.refused(
                code="remote.candidate_head_altered", host=host.name, leg="transfer"))
        git("bundle", "verify", str(bundle))
        git("fetch", "--no-tags", str(bundle), f"refs/heads/{branch}:{reference}")
        if git("rev-parse", reference).stdout.strip() != head:
            raise ValueError("remote.candidate_head_altered")
        git("merge-base", "--is-ancestor", base, head)
    return head


#: Remote program behind ``observe_candidate`` (SSH and Fly lanes). JSON is
#: produced remotely from argv-only git calls. Full numeric counts drive
#: enforcement; only presentation diff text is truncated.
OBSERVE_CANDIDATE_PROGRAM = (
    "import json,subprocess,sys,pathlib; w,b,cap=sys.argv[1],sys.argv[2],int(sys.argv[3]);"
    "run=lambda a:subprocess.run(a,cwd=w,capture_output=True,text=True,check=True).stdout;"
    "status=run(['git','status','--porcelain','--untracked-files=all']);"
    "tracked=run(['git','diff','--numstat',b]); add=rem=0; files=[];"
    "\nfor line in tracked.splitlines():\n p=line.split('\\t'); add+=int(p[0]) if p[0].isdigit() else 0; rem+=int(p[1]) if p[1].isdigit() else 0; files.append(p[-1])"
    "\nfor line in status.splitlines():\n p=line[3:];\n if line.startswith('?? '):\n  files.append(p); add+=sum(1 for _ in open(pathlib.Path(w)/p,'rb'))"
    "\ndiff=run(['git','diff','--no-ext-diff',b]); print(json.dumps({'files':sorted(set(files)),'lines_added':add,'lines_removed':rem,'line_delta':add+rem,'diff_text':diff[:cap]}))")


def transport_failure_code(exit_code, stderr, *, copying=False):
    text = str(stderr).lower()
    if any(marker in text for marker in (
            "permission denied", "host key verification failed", "identification has changed",
            "too many authentication failures", "no supported authentication methods", "no such identity")):
        return "remote.authentication_failed"
    if exit_code == 255 or copying and any(marker in text for marker in (
            "connection refused", "connection reset", "connection unexpectedly closed",
            "connection timed out", "no route to host", "lost connection")):
        return "remote.connection_unavailable"
    if any(marker in text for marker in ("pre-receive hook", "non-fast-forward", "[rejected]")):
        return "remote.git_rejected"
    return "remote.artifact_sync_failed" if copying else "remote.command_failed"


def probe_command(host: RemoteHost) -> list[str]:
    """The /bin/sh argv SSHTransport.probe sends in its single ssh command.

    It prints four positional lines: epoch, git version, the checkout's HEAD
    and the launcher protocol. The protocol is matched as text in the host
    checkout's own remote.py, so nothing is imported or run with python3 on
    the host; an absent file, repository or constant yields an empty line.
    """
    repository = shlex.quote(host.repository_path)
    launcher = shlex.quote(f"{host.repository_path}/agentos/runner/remote.py")
    pattern = shlex.quote(
        r"s/^LAUNCHER_PROTOCOL_VERSION *= *\([0-9][0-9]*\).*/\1/p")
    return ["/bin/sh", "-lc",
            "printf '%s\\n' \"$(date +%s)\" \"$(git --version)\" "
            f"\"$(git -C {repository} rev-parse HEAD 2>/dev/null)\" "
            f"\"$(sed -n {pattern} {launcher} 2>/dev/null | head -n 1)\""]


def parse_probe_output(stdout: str) -> dict:
    """Read probe_command's four positional lines into the probe result."""
    lines = [line.strip() for line in stdout.splitlines()]
    lines += [""] * (4 - len(lines))
    checkout_commit = lines[2] if _OID.fullmatch(lines[2]) else None
    launcher_protocol = (int(lines[3]) if re.fullmatch(r"[0-9]+", lines[3])
                         else None)
    return {"reachable": True, "remote_epoch": int(lines[0]),
            "git_version": lines[1] or "unknown",
            "checkout_commit": checkout_commit,
            "launcher_protocol": launcher_protocol}


class SSHTransport:
    """Injectable argv-only ssh/rsync/scp transport.

    ``runner`` has subprocess.run's signature, which keeps all tests hermetic.
    No ambient environment is serialized into remote requests.
    """

    def __init__(self, runner=subprocess.run, *, ssh: str | None = None,
                 rsync: str | None = None, scp: str | None = None) -> None:
        self.runner = runner
        self.ssh = ssh or shutil.which("ssh") or "/usr/bin/ssh"
        self.rsync = rsync if rsync is not None else shutil.which("rsync")
        self.scp = scp or shutil.which("scp") or "/usr/bin/scp"

    def _local(self, argv: list[str], *, timeout: float = 30,
               input_text: str | None = None) -> subprocess.CompletedProcess:
        # ``timeout`` is expected-duration compatibility only. Remote jobs stay
        # observable and wait for their actual transport exit.
        try:
            return self.runner(argv, input=input_text, text=True, capture_output=True,
                               check=False,
                               env={"PATH": SAFE_PATH, "LC_ALL": "C"})
        except OSError as exc:
            raise RemoteError(TransportFailure.refused(
                code="remote.transport_failed", host="unknown", leg="transfer",
                detail=type(exc).__name__)) from exc

    def run(self, host: RemoteHost, argv: Sequence[str], *, timeout: float = 30,
            leg: str = "transfer") -> dict:
        ssh_argv = [self.ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "--", host.destination,
                    quote_remote(argv)]
        result = self._local(ssh_argv, timeout=timeout)
        if result.returncode:
            raise RemoteError(TransportFailure.process_exit(
                code=transport_failure_code(result.returncode, result.stderr), host=host.name, leg=leg,
                argv=ssh_argv, exit_code=result.returncode,
                stderr=result.stderr))
        return {"exit_code": 0, "stdout": result.stdout, "stderr": result.stderr}

    def probe(self, host: RemoteHost) -> dict:
        result = self.run(host, probe_command(host), timeout=15)
        probe = parse_probe_output(result["stdout"])
        launcher_protocol = probe["launcher_protocol"]
        if launcher_protocol is None or launcher_protocol < LAUNCHER_PROTOCOL_VERSION:
            reported = "missing" if launcher_protocol is None else launcher_protocol
            raise RemoteError(TransportFailure.refused(
                code="remote.launcher_outdated", host=host.name,
                leg="transfer",
                detail=(f"host {host.name} launcher protocol {reported} "
                        f"is older than core {LAUNCHER_PROTOCOL_VERSION}")))
        return probe

    def launch(self, host: RemoteHost, request: dict) -> dict:
        validate_launch_request(request)
        engine = str(request.get("engine") or "")
        payload = _claude_launch_payload(host, request)
        profile = remote_launch_profile(request)
        # Containment must be proven BEFORE any mission payload reaches the
        # host; a probe failure raises remote.containment_unproven and the
        # dispatch below never runs.
        attestation = establish_remote_containment(
            self, host, profile=profile, engine=engine)
        if request.get('execution_effort') is not None:
            self._require_execution_effort(host, request)
        remote_request = f"{request['run_dir']}/launch.json"
        preflight = ("python3 -I -B -c " + shlex.quote(
            "import json,sys;from agentos.runner.remote import validate_launch_request;"
            "validate_launch_request(json.load(open(sys.argv[1])))") + " " + shlex.quote(remote_request)
            + " || exit $?; " if request.get('execution_effort') is not None
            or "configuration_snapshot" in request else '')
        command = ["/bin/sh", "-c",
            f"umask 077; mkdir -p {shlex.quote(str(request['run_dir']))}; "
            f"python3 -c {shlex.quote('import sys;open(sys.argv[1],\"w\").write(sys.stdin.read())')} "
            f"{shlex.quote(remote_request)}; "
            f"cd {shlex.quote(host.repository_path)} || exit; "
            f"{preflight}"
            # The trusted controller applies this exact profile to the engine
            # supervisor, then stages its result after the contained tree exits.
            f"nohup python3 -I -B -m agentos.runner.remote launch {shlex.quote(remote_request)} "
            f"--profile {shlex.quote(profile)} "
            f">{shlex.quote(str(request['run_dir']) + '/launcher.log')} 2>&1 </dev/null & echo $!"]
        if "claude_permission" in request:
            command = ["python3", "-I", "-B", "-c", CLAUDE_LAUNCH_PROGRAM,
                       str(request["run_dir"]), remote_request, host.repository_path, profile,
                       hashlib.sha256(payload.encode("ascii")).hexdigest()]
        ssh_argv = [self.ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "--", host.destination,
                    quote_remote(command)]
        result = self._local(ssh_argv, timeout=30, input_text=payload)
        if result.returncode or not result.stdout.strip().isdigit():
            raise RemoteError(TransportFailure.process_exit(
                code="remote.launch_failed", host=host.name, leg="transfer",
                engine=engine, argv=ssh_argv, exit_code=result.returncode,
                stderr=result.stderr or result.stdout))
        return {"supervisor_pid": int(result.stdout.strip()), "run_dir": request["run_dir"],
                "request_digest": request_digest(request),
                "containment": attestation,
                "profile_binding": profile_binding_digest(
                    profile, run_dir=str(request["run_dir"]),
                    worktree_path=str(request["worktree_path"]))}

    def _require_execution_effort(self, host, request):
        # No prompt, credential or provider call: the selected host must know
        # this contract before it receives an explicit-effort launch packet.
        probe = ("import json,sys;from agentos.runner import remote;"
                 "check=getattr(remote,'execution_effort_capability',None);"
                 "print(json.dumps(check(sys.argv[1],sys.argv[2]) if check else None))")
        try:
            result = self.run(host, ['/bin/sh', '-c',
                'cd "$1" && exec python3 -I -B -c "$2" "$3" "$4"', '--',
                host.repository_path, probe, request['engine'], request['execution_effort']], leg='engine_initialization')
            supported = json.loads(result['stdout'])
        except (RemoteError, ValueError, KeyError) as error:
            raise RemoteError(TransportFailure.refused(code='remote.execution_effort_unproven', host=host.name,
                engine=request['engine'], leg='engine_initialization', detail='Host effort validation failed.')) from error
        expected = execution_effort_capability(request['engine'], request['execution_effort'])
        if supported != expected:
            raise RemoteError(TransportFailure.refused(code='remote.execution_effort_unsupported', host=host.name,
                engine=request['engine'], leg='engine_initialization', detail='Update the selected host before this explicit-effort launch.'))

    def poll(self, host: RemoteHost, location: dict) -> dict:
        run_dir = _absolute_remote(location.get("run_dir"), "remote.run_dir_invalid")
        # Poll is the supervisor liveness/outcome observation channel; its
        # failures are attributed to the supervisor_boot leg.
        result = self.run(host, ["/bin/sh", "-lc",
            f"if test -f {shlex.quote(run_dir + '/outcome')}; then cat {shlex.quote(run_dir + '/outcome')}; "
            f"elif kill -0 {int(location['supervisor_pid'])} 2>/dev/null; then printf '{{\"status\":\"running\"}}'; "
            "else printf '{\"status\":\"lost\"}'; fi"], leg="supervisor_boot")
        try: return json.loads(result["stdout"])
        except json.JSONDecodeError as exc:
            raise RemoteError(TransportFailure.refused(
                code="remote.poll_invalid", host=host.name,
                leg="supervisor_boot")) from exc

    def cancel(self, host: RemoteHost, location: dict) -> dict:
        run_dir = _absolute_remote(location.get("run_dir"), "remote.run_dir_invalid")
        return self.run(host, ["/bin/sh", "-lc",
            f"umask 077; printf '%s' '{{\"action\":\"cancel\"}}' > {shlex.quote(run_dir + '/control')}"])

    def observe_candidate(self, host: RemoteHost, worktree: str,
                          base_commit: str, *, max_diff_bytes: int = 131072) -> dict:
        worktree = _absolute_remote(worktree, "remote.worktree_invalid")
        if not _OID.fullmatch(base_commit):
            raise RemoteError(TransportFailure.refused(
                code="remote.base_invalid", host=host.name,
                leg="artifact_handshake"))
        result = self.run(host, ["python3", "-c", OBSERVE_CANDIDATE_PROGRAM, worktree,
                                 base_commit, str(max_diff_bytes)], timeout=30,
                          leg="artifact_handshake")
        try: return json.loads(result["stdout"])
        except json.JSONDecodeError as exc:
            raise RemoteError(TransportFailure.refused(
                code="remote.observation_invalid", host=host.name,
                leg="artifact_handshake")) from exc

    def sync_artifacts(self, host: RemoteHost, remote_dir: str, local_dir: Path,
                       *, max_bytes: int = MAX_SYNC_BYTES) -> dict:
        remote_dir = _absolute_remote(remote_dir, "remote.run_dir_invalid")
        # RUN_SCRATCH_DIRS are pruned remotely before measuring; rsync skips
        # them with root-anchored excludes, and scp copies a staged hardlink
        # tree of only the retained files.
        stage = None if self.rsync else f"{host.repository_path}/.agentos-remote/transfer"
        lines = self.run(host, ["python3", "-c", ARTIFACT_MEASURE_PROGRAM, remote_dir,
                                str(max_bytes), *([stage] if stage else [])],
                         leg="artifact_handshake")["stdout"].splitlines()
        try:
            size = int(lines[0].split()[0])
        except (IndexError, ValueError):
            raise RemoteError(TransportFailure.refused(
                code="remote.artifact_sync_failed", host=host.name,
                leg="artifact_handshake", detail="measurement unreadable")) from None
        try:
            announced = json.loads(lines[1]) if len(lines) > 1 else {}
        except json.JSONDecodeError:
            announced = {}
        announced = announced if isinstance(announced, dict) else {}
        if size > max_bytes:
            raise RemoteError(TransportFailure.refused(
                code="remote.artifacts_too_large", host=host.name, leg="artifact_handshake",
                detail=artifact_size_detail(size, max_bytes, announced.get("largest"))))
        local_dir.mkdir(parents=True, exist_ok=True)
        if self.rsync:
            argv = [self.rsync, "-a", "--safe-links", "--max-size", str(max_bytes),
                    *(f"--exclude=/{path}/" for path in RUN_SCRATCH_DIRS),
                    "--", f"{host.destination}:{remote_dir}/", local_dir.as_posix() + "/"]
        else:
            tree = announced.get("staged")
            if (not isinstance(tree, str) or not tree.startswith(stage + "/")
                    or ".." in PurePosixPath(tree).parts):
                raise RemoteError(TransportFailure.refused(
                    code="remote.artifact_sync_failed", host=host.name,
                    leg="artifact_handshake", detail="staged tree absent"))
            argv = [self.scp, "-r", "--", f"{host.destination}:{tree}/.",
                    local_dir.as_posix()]
        try:
            result = self._local(argv, timeout=120)
        finally:
            if not self.rsync:
                try:  # Staging cleanup is best effort; it never masks the verdict.
                    self.run(host, ["rm", "-rf", "--", tree], leg="artifact_handshake")
                except RemoteError:
                    pass
        if result.returncode:
            raise RemoteError(TransportFailure.process_exit(
                code=transport_failure_code(result.returncode, result.stderr, copying=True), host=host.name,
                leg="artifact_handshake", argv=argv,
                exit_code=result.returncode, stderr=result.stderr))
        files = retained_artifacts(local_dir)
        actual = sum(size for _, size in files)
        if actual > max_bytes:
            raise RemoteError(TransportFailure.refused(
                code="remote.artifacts_too_large", host=host.name, leg="artifact_handshake",
                detail=artifact_size_detail(actual, max_bytes, files)))
        return {"bytes": actual, "method": "rsync" if self.rsync else "scp"}

    def transfer_branch(self, host: RemoteHost, repository: str, branch: str,
                        head: str) -> dict:
        _absolute_remote(repository, "remote.repository_invalid")
        if not _BRANCH.fullmatch(branch) or not _OID.fullmatch(head):
            raise RemoteError(TransportFailure.refused(
                code="remote.branch_identity_invalid", host=host.name,
                leg="transfer"))
        result = self.run(host, ["git", "-C", repository, "push", "origin",
                                f"{head}:refs/heads/{branch}"], timeout=120)
        return {"branch": branch, "head": head, "stdout": result["stdout"]}

    def reclaim(self, host: RemoteHost, worktree: str, run_dir: str) -> dict:
        """Remove a settled run's remote worktree and run directory.

        Only called after the mission holding this run reaches a terminal
        state the laptop already recorded (e.g. CANCELLED); the exact
        absolute paths this run was launched with are the sole targets, so a
        malformed location refuses rather than guessing a path to remove.
        """
        worktree = _absolute_remote(worktree, "remote.worktree_invalid")
        run_dir = _absolute_remote(run_dir, "remote.run_dir_invalid")
        self.run(host, ["/bin/sh", "-lc",
            f"rm -rf -- {shlex.quote(worktree)} {shlex.quote(run_dir)}"], timeout=60)
        return {"reclaimed": [worktree, run_dir]}


def _absolute_remote(value: object, code: str) -> str:
    if not isinstance(value, str) or not PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts:
        raise ValueError(code)
    return value


_REQUEST_KEYS = frozenset({"run_id", "run_dir", "repository_path", "worktree_path",
    "branch", "base_branch", "base_commit", "origin", "engine", "model", "network",
    "prompt", "writable_paths", "limits", "timeout_seconds", "canary", "dependency_projects", "execution_effort",
    "configuration_snapshot", "start_commit", "claude_permission"})


class _ClaudeMissionRequest(dict):
    """In-process control capability; JSON serialization drops the authority."""

    def __init__(self, request, authority):
        super().__init__(request)
        self.authority = authority


def _checked_claude_authority(request, authority, host_id=None):
    from .claude_remote import ClaudeRemoteAuthority
    binding = request.get("claude_permission")
    if (not isinstance(authority, ClaudeRemoteAuthority) or not isinstance(binding, dict)
            or binding != {"host_id": authority.host_id, "run_id": authority.run_id,
                           "session_id": authority.session_id, "expires_at": authority.expires_at}
            or authority.run_id != request["run_id"] or request["engine"] != "claude"
            or host_id is not None and authority.host_id != host_id
            or time.time() >= authority.expires_at):
        raise ValueError("claude.remote.authority_unavailable_or_mismatched")
    from .claude_remote_process import _exposes
    if _exposes(authority.secret, [canonical_json(dict(request)), str(request.get("prompt", ""))]):
        raise ValueError("claude.remote.authority_unavailable_or_mismatched")
    return authority


def _claude_launch_payload(host, request):
    if "claude_permission" not in request:
        return json.dumps(request, separators=(",", ":"), ensure_ascii=True)
    authority = _checked_claude_authority(request, getattr(request, "authority", None), host.name)
    return json.dumps({"request": dict(request), "authority": {
        **request["claude_permission"], "secret": authority.secret.hex()}},
        separators=(",", ":"), ensure_ascii=True)


def _core_claude_authority(service, mission_id, binding, *, create=False):
    """Verify native authority; retain a random session key only in private core storage."""
    from .claude_process import _storage_authority, _open_authority_storage
    from .claude_remote import ClaudeRemoteAuthority
    try:
        graph = service.graph
        storage = _storage_authority(service.state_root)
        if any(storage[key] != str(value) for key, value in (
                ("workspace", graph.scope.workspace), ("principal", graph.scope.principal),
                ("project", graph.project), ("host", graph.runtime_config["host"]))):
            raise ValueError("scope mismatch")
        mission = graph.require(mission_id)
        native = _open_authority_storage(storage)
        try:
            actual = native.require(mission_id)
            if mission.type != "Mission" or (actual.digest, dict(actual.provenance)) != (
                    mission.digest, dict(mission.provenance)):
                raise ValueError("mission mismatch")
        finally:
            native.close()
        if str(uuid.UUID(binding["session_id"])) != binding["session_id"]:
            raise ValueError("session mismatch")
        root = Path(service.state_root) / "claude-relays"
        root.mkdir(mode=0o700, exist_ok=True)
        if create:
            packet = {"binding": binding, "secret": os.urandom(32).hex(), "mission": mission_id}
            if not _exclusive_bytes(root / binding["session_id"], json.dumps(packet).encode()):
                raise ValueError("session already bound")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            packet = json.loads(_read_control_file(directory, binding["session_id"]))
        finally:
            os.close(directory)
        if packet["binding"] != binding or packet["mission"] != mission_id:
            raise ValueError("binding mismatch")
        return ClaudeRemoteAuthority(**binding, secret=bytes.fromhex(packet["secret"]))
    except Exception:
        raise ValueError("claude.remote.authority_unavailable_or_mismatched") from None


def launch_remote_mission(service, host, request, mission_id):
    """The mission policy boundary, shared by native dispatch and legacy SSH dispatch."""
    from .. import policy
    if request["engine"] != "claude":
        return service.remote_transport.launch(host, request), {}
    mode = policy.get_enum("claude.tool_interrupt_mode")
    fields = {} if mode == "off" else {"claude_tool_interrupt_mode": mode}
    if mode == "shadow":
        fields["claude_shadow_run_id"] = request["run_id"]
    if mode == "enforce":
        binding = {"host_id": host.name, "run_id": request["run_id"],
                   "session_id": str(uuid.uuid4()),
                   "expires_at": time.time() + float(request["timeout_seconds"]) + 60}
        authority = _core_claude_authority(service, mission_id, binding, create=True)
        request = _ClaudeMissionRequest({**request, "claude_permission": binding}, authority)
        # Unique launch intent survives a lost launch response. Never retry a
        # session whose child might already have received a prompt.
        with service.graph.transaction() as tx:
            identity = "claude-mission:" + request["run_id"]
            if tx.get(identity) is not None or tx.get(request["run_id"]) is not None:
                raise ValueError("claude.remote.run_already_bound")
            tx.put_node("Event", {"kind": "claude.remote.mission.bound", "run": request["run_id"],
                "binding": binding, "request_digest": request_digest(request)},
                {"creator": "agentos", "mission": mission_id}, node_id=identity)
        fields.update(claude_permission=binding, claude_permission_run_id=request["run_id"],
                      claude_session_id=binding["session_id"])
    return service.remote_transport.launch(host, request), fields


class _RelayMailbox:
    """Core-owned byte channel over the existing authenticated host control transport."""

    def __init__(self, service, host, binding):
        self.service, self.host, self.binding = service, host, binding
        self.pending, self.received, self.queried = bytearray(), [], False

    def exchange(self, data=b"", acknowledgements=()):
        program = ("from agentos.runner.remote import claude_mailbox_exchange;"
                   "import sys;claude_mailbox_exchange(*sys.argv[1:])")
        result = self.service.remote_transport.run(self.host, [
            "python3", "-I", "-B", "-c", program, self.host.repository_path,
            self.binding["session_id"], base64.b64encode(data).decode(), json.dumps(list(acknowledgements))])
        if result.get("exit_code", 0):
            raise ValueError("claude.remote.control_unavailable")
        return base64.b64decode(result["stdout"], validate=True)

    def read(self, size):
        if not self.queried:
            data = self.exchange()
            self.queried = True
            if data:
                self.received.append(hashlib.sha256(data).hexdigest())
                self.pending.extend(data)
        chunk = bytes(self.pending[:size])
        del self.pending[:size]
        return chunk or None

    def write(self, data):
        self.exchange(data)
        return len(data)

    def flush(self):
        pass


def poll_remote_claude(service, run):
    from .claude_remote import ClaudeRemoteRelay
    binding = run.payload.get("claude_permission")
    if binding is None:
        return
    host = service._remote_host_for_run(run)
    try:
        authority = _core_claude_authority(service, run.provenance["mission"], binding)
        intent = service.graph.require("claude-mission:" + run.id)
        if intent.payload["binding"] != binding or intent.provenance["mission"] != run.provenance["mission"]:
            raise ValueError("claude.remote.authority_unavailable_or_mismatched")
        _checked_claude_authority({"claude_permission": binding, "run_id": run.id,
                                   "engine": run.payload["engine"]}, authority, host.name)
        channel = _RelayMailbox(service, host, binding)
        relay = ClaudeRemoteRelay(service.graph, authority=authority, reader=channel, writer=channel)
        if not relay.poll():
            raise ValueError("claude.remote.control_closed")
        while channel.pending:
            relay.poll()
        if channel.received:
            channel.exchange(acknowledgements=channel.received)
    except Exception:
        # An unavailable control plane can never turn into an ordinary launch.
        service.remote_transport.cancel(host, dict(run.payload["remote_location"]))
        # Normal remote observation must still run so cancellation and verified
        # provider-group death are collected, even while authority stays absent.


def _claude_control_root(repository, session):
    if str(uuid.UUID(session)) != session:
        raise ValueError("claude.remote.session_invalid")
    return Path(repository) / ".agentos-remote" / "claude-control" / session


def _exclusive_bytes(path, data):
    """Publish complete bytes once, fsyncing both content and the durable claim."""
    temporary = path.parent / (".pending-" + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            return False
    finally:
        temporary.unlink()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def claude_mailbox_exchange(repository, session, outgoing, acknowledgements="[]"):
    """Trusted host RPC. No secret, storage configuration or provider input is persisted."""
    root = _claude_control_root(repository, session)
    data = base64.b64decode(outgoing, validate=True)
    if len(data) > 65537:
        raise ValueError("claude.remote.control_too_large")
    if data:
        _exclusive_bytes(root / ("reply-" + hashlib.sha256(data).hexdigest()), data)
    for digest in json.loads(acknowledgements):
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("claude.remote.control_invalid")
        source = root / ("request-" + digest)
        if source.exists():
            os.replace(source, root / ("received-" + digest))
    frames = []
    for path in sorted(root.glob("request-*"))[:1]:
        frames.append(path.read_bytes())
    sys.stdout.write(base64.b64encode(b"".join(frames)).decode())


class _ClaudeWorkerControl:
    """Private launcher pipes; provider children receive their own stdin/stdout only."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.pending = bytearray()

    def call(self, operation, **fields):
        self.writer.write(json.dumps({"operation": operation, **fields}).encode() + b"\n")
        self.writer.flush()
        raw = self.reader.readline(100000)
        if not raw or not raw.endswith(b"\n"):
            raise ValueError("claude.remote.control_disconnected")
        return json.loads(raw)

    def consume(self, identity, digest):
        return self.call("claim", identity=identity, digest=digest)["claimed"]

    def write(self, data):
        self.call("request", data=base64.b64encode(data).decode())
        return len(data)

    def flush(self):
        pass

    def read(self, size):
        if not self.pending:
            data = base64.b64decode(self.call("poll")["data"], validate=True)
            if len(data) > 65537:
                raise ValueError("claude.remote.control_too_large")
            self.pending.extend(data)
        data = bytes(self.pending[:size])
        del self.pending[:size]
        return data or None


def _read_claude_authority(request, reader):
    from .claude_remote import ClaudeRemoteAuthority
    try:
        raw = reader.readline(16384)
        fields = json.loads(raw)
        fields["secret"] = bytes.fromhex(fields["secret"])
        return _checked_claude_authority(request, ClaudeRemoteAuthority(**fields))
    except Exception:
        raise ValueError("claude.remote.authority_unavailable_or_mismatched") from None


def _claude_broker_runner(request, authority):
    """Attach pipes to the contained supervisor; own claims outside its write grants."""
    root = _claude_control_root(request["repository_path"], authority.session_id)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)

    def runner(argv, **options):
        options.pop("check", None)
        child = subprocess.Popen(argv, **options, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            child.stdin.write(json.dumps({**request["claude_permission"],
                                          "secret": authority.secret.hex()}).encode() + b"\n")
            child.stdin.flush()
            sent = set()
            # All RPCs are initiated by the trusted supervisor. Its runner
            # continues polling cancellation and its hard deadline while idle.
            while raw := child.stdout.readline(100000):
                if len(raw) >= 100000 or not raw.endswith(b"\n"):
                    raise ValueError("claude.remote.control_too_large")
                message = json.loads(raw)
                operation = message["operation"]
                if operation == "claim":
                    identity = hashlib.sha256(message["identity"].encode()).hexdigest()
                    response = {"claimed": _exclusive_bytes(root / ("claim-" + identity),
                                                           message["digest"].encode())}
                elif operation == "request":
                    data = base64.b64decode(message["data"], validate=True)
                    digest = hashlib.sha256(data).hexdigest()
                    if not (root / ("received-" + digest)).exists():
                        _exclusive_bytes(root / ("request-" + digest), data)
                    response = {}
                elif operation == "poll":
                    paths = sorted(set(root.glob("reply-*")) - sent)
                    paths = paths[:1]
                    response = {"data": base64.b64encode(b"".join(p.read_bytes() for p in paths)).decode()}
                    sent.update(paths)
                else:
                    raise ValueError("claude.remote.control_invalid")
                child.stdin.write(json.dumps(response).encode() + b"\n")
                child.stdin.flush()
            return subprocess.CompletedProcess(argv, child.wait())
        finally:
            child.stdin.close()
            child.stdout.close()
            if child.poll() is None:
                child.terminate()
                child.wait()
    return runner


# Existing transport launch programs import this function through their private
# stdin. Only the ordinary request is written to launch.json; authority stays in
# a pipe owned by the trusted controller, then in the contained supervisor.
def start_remote_launch(run_dir, request_path, repository, profile, payload):
    packet = json.loads(payload)
    authority = packet.get("authority") if "request" in packet else None
    request = packet["request"] if authority is not None else packet
    validate_launch_request(request)
    if (str(request["run_dir"]) != run_dir or str(Path(request_path).parent) != run_dir
            or request["repository_path"] != repository):
        raise ValueError("claude.remote.launch_mismatched")
    if "claude_permission" in request:
        from .claude_remote import ClaudeRemoteAuthority
        _checked_claude_authority(request, ClaudeRemoteAuthority(
            **{**authority, "secret": bytes.fromhex(authority["secret"])}))
    os.umask(0o077)
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    _exclusive_bytes(Path(request_path), json.dumps(request).encode()) or _launch_already_used()
    with (Path(run_dir) / "launcher.log").open("wb") as log:
        child = subprocess.Popen(["python3", "-I", "-B", "-m", "agentos.runner.remote", "launch",
            request_path, "--profile", profile], cwd=repository, stdin=subprocess.PIPE if authority else subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        if authority:
            child.stdin.write(json.dumps(authority).encode() + b"\n")
            child.stdin.close()
    (Path(run_dir) / "supervisor.pid").write_text(str(child.pid))
    print(child.pid)


def _launch_already_used():
    raise ValueError("claude.remote.launch_already_used")


CLAUDE_LAUNCH_PROGRAM = (
    "import hashlib,sys;from agentos.runner.remote import start_remote_launch;"
    "data=sys.stdin.buffer.read();"
    "digest=sys.argv[5];"
    "sys.exit(65) if hashlib.sha256(data).hexdigest()!=digest else None;"
    "start_remote_launch(*sys.argv[1:5],data)"
)


def execution_effort_capability(engine, effort):
    """Validate a CLI setting without preparing state or calling a provider."""
    adapter_class = _adapter_registry().get(engine) if isinstance(engine, str) else None
    if not isinstance(effort, str) or not re.fullmatch('[a-z_]{1,32}', effort) or adapter_class is None:
        raise HostConfigError('remote.execution_effort_invalid')
    checker = getattr(adapter_class(), 'effective_effort', None)
    if checker is None or checker(effort) != effort:
        raise HostConfigError('remote.execution_effort_unsupported')
    return {'schema': EXECUTION_EFFORT_SCHEMA, 'engine': engine, 'effort': effort}


def request_digest(request):
    """Bind the complete parsed request, independently of its wire encoding."""
    return hashlib.sha256(json.dumps(
        request, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def replayed_outcome(attempt, outcome):
    """First stale attempt field, or None; head is the allocated starting commit.

    The trusted launcher supplies outcome['attempt']; its handoff binds the
    starting head separately from the candidate commit produced by execution.
    """
    stamp = outcome.get('attempt')
    stamp = stamp if isinstance(stamp, dict) else {}
    if outcome.get('run_id') != attempt.get('run_id'):
        return 'run_id'
    for field in ('run_id', 'request_digest', 'profile_binding'):
        if not attempt.get(field) or stamp.get(field) != attempt[field]:
            return field
    handoff = outcome.get('handoff')
    if not attempt.get('head') or not isinstance(handoff, dict) or handoff.get('base_commit') != attempt['head']:
        return 'head'
    return None


def execution_effort_binding(request):
    if request.get('execution_effort') is None:
        return None
    execution_effort_capability(request['engine'], request['execution_effort'])
    return {'schema': EXECUTION_EFFORT_SCHEMA, 'run_id': request['run_id'], 'engine': request['engine'],
            'requested': request['execution_effort'], 'request_digest': request_digest(request)}


def execution_effort_request(payload):
    """Omit absent controls so legacy host request readers remain compatible."""
    effort = payload.get('execution_effort')
    return {'execution_effort': effort} if effort is not None else {}


def execution_effort_run_fields(request):
    binding = execution_effort_binding(request)
    return {'remote_execution_effort': binding} if binding is not None else {}


def validate_execution_effort_evidence(binding, evidence):
    """Configured CLI evidence, never a claim about internal model reasoning."""
    if binding is None:
        return None
    if (not isinstance(binding, dict) or set(binding) != {'schema', 'run_id', 'engine', 'requested', 'request_digest'}
            or binding.get('schema') != EXECUTION_EFFORT_SCHEMA
            or any(not isinstance(binding.get(key), str) or not binding[key] for key in binding)
            or not re.fullmatch('[0-9a-f]{64}', binding['request_digest'])
            or evidence != {**binding, 'configured': binding['requested'], 'basis': 'adapter_argument'}):
        raise HostConfigError('remote.execution_effort_unproven')
    return binding['requested']


def _configured_effort(request, prepared):
    binding = execution_effort_binding(request)
    if binding is None:
        return None
    evidence = {**binding, 'configured': prepared.effective_execution_effort, 'basis': 'adapter_argument'}
    validate_execution_effort_evidence(binding, evidence)
    return evidence


class ConfigurationSnapshotError(ValueError):
    """A launch's skills and tool descriptions are not one bound snapshot."""

    def __init__(self, code: str, detail: Mapping | None = None) -> None:
        self.code, self.detail = code, dict(detail or {})
        super().__init__(code + (": " + canonical_json(self.detail) if self.detail else ""))


def _skill_link(path: str, target: str) -> str:
    """A skill symlink binds by its text when it resolves inside the skill roots."""
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    if target.startswith("/") or not any(
            resolved == root or resolved.startswith(root + "/") for root in SKILL_ROOTS):
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"path": path})
    return "link:" + target


def worktree_skill_files(worktree: Path | str) -> dict[str, str]:
    """The engine-visible skill files a prepared worktree holds on disk."""
    root = Path(worktree)
    if not root.is_dir():
        raise ConfigurationSnapshotError(SNAPSHOT_MISSING, {"worktree": str(worktree)})
    entries: dict[str, str] = {}
    pending = [root / name for name in SKILL_ROOTS]
    try:
        for name in SKILL_ROOTS:
            if any((root / parent).is_symlink() for parent in PurePosixPath(name).parents[:-1]):
                raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"path": name})
        while pending:
            path = pending.pop()
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[name] = _skill_link(name, os.readlink(path))
            elif path.is_dir():
                pending.extend(path.iterdir())
            elif path.is_file():
                entries[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.exists():
                raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"path": name})
    except OSError as exc:
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"error": type(exc).__name__}) from exc
    return entries


def committed_skill_files(repository: Path | str, revision: str) -> dict[str, str]:
    """The engine-visible skill files ``revision`` records, read from Git objects."""
    from agentos.git_inspection import READ_ONLY_CONFIG, READ_ONLY_ENV

    def git(*arguments, data=None):
        return subprocess.run(["/usr/bin/git", *READ_ONLY_CONFIG, "-C", str(repository), *arguments],
                              env=READ_ONLY_ENV, input=data, capture_output=True, check=True).stdout
    try:
        listing = [row.split(b"\t", 1) for row in git(
            "ls-tree", "-r", "-z", "--full-tree", revision, "--", *SKILL_ROOTS).split(b"\0") if row]
        if any(meta.split()[1] != b"blob" for meta, _path in listing):
            raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"revision": revision})
        objects = git("cat-file", "--batch", data=b"".join(meta.split()[2] + b"\n" for meta, _path in listing))
        entries: dict[str, str] = {}
        for meta, path in listing:
            header, _, objects = objects.partition(b"\n")
            size = int(header.split()[2])
            content, objects = objects[:size], objects[size + 1:]
            name = os.fsdecode(path)
            entries[name] = (_skill_link(name, os.fsdecode(content)) if meta.startswith(b"120000 ")
                             else hashlib.sha256(content).hexdigest())
    except (OSError, IndexError, subprocess.CalledProcessError) as exc:
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"revision": revision}) from exc
    return entries


def prepared_tool_descriptions(prepared: object) -> list[dict]:
    """The tool descriptions a prepared launch configuration supplies its engine.

    An adapter supplies them on its prepared run's ``tool_descriptions``; a
    prepared run that supplies none binds the empty set. An engine's built-in
    tools are ambient configuration Agent OS cannot observe; no snapshot
    claims them, and this installation's MCP catalog is not a launch input.
    """
    tools = getattr(prepared, "tool_descriptions", ())
    if not isinstance(tools, (list, tuple)):
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"source": "tool_descriptions"})
    return [dict(tool) if isinstance(tool, Mapping) else tool for tool in tools]


def _source_snapshot(source: str, entries: Mapping[str, str]) -> dict:
    body = {"source": source, "entries": dict(sorted(entries.items()))}
    return {**body, "digest": content_digest(body)}


def skill_snapshot(files: Mapping[str, str]) -> dict:
    """The skill source snapshot: each skill file's content digest, by path."""
    return _source_snapshot("skills", files)


def tool_description_snapshot(tools: Sequence[Mapping]) -> dict:
    """The tool-description source snapshot: each described tool's digest, by name."""
    entries: dict[str, str] = {}
    for tool in tools:
        name = tool.get("name") if isinstance(tool, Mapping) else None
        if (not isinstance(name, str) or not name or name in entries
                or not isinstance(tool.get("description"), str)):
            raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"tool": str(name)})
        try:
            entries[name] = content_digest(dict(tool))
        except (TypeError, ValueError) as exc:
            raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"tool": name}) from exc
    return _source_snapshot("tool_descriptions", entries)


def _source_digest(source: str, snapshot: object) -> str:
    """The digest of a source binding whose content reproduces it."""
    if snapshot is None:
        raise ConfigurationSnapshotError(SNAPSHOT_MISSING, {"source": source})
    entries = snapshot.get("entries") if isinstance(snapshot, Mapping) else None
    if (not isinstance(entries, Mapping) or set(snapshot) != {"source", "entries", "digest"}
            or snapshot["source"] != source
            or not all(isinstance(key, str) and isinstance(value, str) for key, value in entries.items())
            or _source_snapshot(source, entries) != dict(snapshot)):
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"source": source})
    return snapshot["digest"]


def _configuration_binding(skills: str, tool_descriptions: str) -> dict:
    body = {"schema": CONFIGURATION_SNAPSHOT_SCHEMA, "skills": skills, "tool_descriptions": tool_descriptions}
    return {**body, "digest": content_digest(body)}


def _check_supplied(files: Mapping[str, str], tools: Sequence[Mapping],
                    bound: Mapping[str, str], **context: str) -> None:
    """Refuse unless the supplied skills and tool descriptions reproduce ``bound``.

    A source whose content differs from its binding came from another
    snapshot than its partner; the refusal names both supplied source
    digests beside the bound ones.
    """
    supplied = {"skills": skill_snapshot(files)["digest"],
                "tool_descriptions": tool_description_snapshot(tools)["digest"]}
    if supplied != {key: bound[key] for key in supplied}:
        raise ConfigurationSnapshotError(SNAPSHOT_MIXED, {**supplied, **context, "bound": {
            key: bound[key] for key in supplied}})


def bind_configuration_snapshot(skills: object, tool_descriptions: object) -> dict:
    """One combined digest over two source bindings, each verified by its own content.

    A source's identity is the digest of what it holds, never a label the
    caller assigns; a binding whose entries do not reproduce its digest, or
    that is absent, is refused rather than hashed.
    """
    return _configuration_binding(_source_digest("skills", skills),
                                  _source_digest("tool_descriptions", tool_descriptions))


def capture_configuration_snapshot(files: Mapping[str, str], tools: Sequence[Mapping], *,
                                   skills_binding: object, tool_descriptions_binding: object) -> dict:
    """Bind the supplied skill files and tool descriptions to their own source bindings.

    Each binding comes independently from its source (the skills a revision
    or prepared worktree held, the descriptions the prepared adapter
    supplied). Supplied content that does not reproduce its binding was
    mixed before capture and never yields a combined digest.
    """
    binding = bind_configuration_snapshot(skills_binding, tool_descriptions_binding)
    _check_supplied(files, tools, binding)
    return binding


def checked_configuration_binding(binding: object) -> dict:
    """``binding`` when it is a well-formed, self-consistent snapshot binding."""
    if (not isinstance(binding, Mapping) or set(binding) != _BINDING_KEYS
            or any(not isinstance(binding[key], str) or not _SNAPSHOT_DIGEST.fullmatch(binding[key])
                   for key in ("skills", "tool_descriptions", "digest"))
            or _configuration_binding(binding["skills"], binding["tool_descriptions"]) != dict(binding)):
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"source": "binding"})
    return dict(binding)


def verify_configuration_snapshot(binding: object, files: Mapping[str, str],
                                  tools: Sequence[Mapping]) -> dict:
    """Refuse unless the skills and tool descriptions an engine is about to get reproduce ``binding``."""
    bound = checked_configuration_binding(binding)
    _check_supplied(files, tools, bound, configuration=bound["digest"])
    return bound


def prepared_configuration_snapshot(worktree: Path | str, prepared: object, skills_binding: object) -> dict:
    """Bind a prepared worktree's skills and the prepared adapter's tool descriptions."""
    tools = prepared_tool_descriptions(prepared)
    return capture_configuration_snapshot(
        worktree_skill_files(worktree), tools, skills_binding=skills_binding,
        tool_descriptions_binding=tool_description_snapshot(tools))


def verify_prepared_configuration(binding: object, worktree: Path | str, prepared: object) -> dict:
    """``binding`` when the worktree and prepared run an engine is about to get still reproduce it."""
    return verify_configuration_snapshot(
        binding, worktree_skill_files(worktree), prepared_tool_descriptions(prepared))


def checked_snapshot_request(value: object) -> dict:
    """A remote request's skills source binding, read from the launch revision's Git objects."""
    if value is None:
        raise ConfigurationSnapshotError(SNAPSHOT_MISSING, {"source": "request"})
    if not isinstance(value, Mapping) or set(value) != {"skills"}:
        raise ConfigurationSnapshotError(SNAPSHOT_UNVERIFIABLE, {"source": "request"})
    _source_digest("skills", value["skills"])
    return {"skills": dict(value["skills"])}


def configuration_snapshot_receipt(request: Mapping, worktree: Path | str, prepared: object) -> dict | None:
    """The remote host's binding of its prepared skills and tool descriptions.

    The worktree's skills must reproduce the revision binding the request
    carries; the tool descriptions are those the host's prepared adapter
    supplies. Raised before the engine starts, so a mixed pair never runs.
    """
    if "configuration_snapshot" not in request:
        return None
    sources = checked_snapshot_request(request["configuration_snapshot"])
    return {**prepared_configuration_snapshot(worktree, prepared, sources["skills"]), "basis": "prepared_inputs"}


def validate_configuration_snapshot_receipt(sources: object, receipt: object) -> None:
    """Refuse a remote success whose receipt does not bind the requested skills."""
    if sources is None:
        return
    skills = checked_snapshot_request(sources)["skills"]["digest"]
    try:
        bound = checked_configuration_binding(
            {key: value for key, value in receipt.items() if key != "basis"}
            if isinstance(receipt, Mapping) and receipt.get("basis") == "prepared_inputs" else None)
    except ConfigurationSnapshotError:
        bound = None
    if bound is None or bound["skills"] != skills:
        raise ConfigurationSnapshotError("remote.configuration_snapshot_unproven")


def validate_launch_request(request: object) -> None:
    if not isinstance(request, dict) or set(request) - _REQUEST_KEYS:
        raise ValueError("remote.request.invalid_fields")
    if "claude_permission" in request:
        binding = request["claude_permission"]
        if (request.get("engine") != "claude" or not isinstance(binding, dict)
                or set(binding) != {"host_id", "run_id", "session_id", "expires_at"}
                or binding["run_id"] != request.get("run_id")
                or not _NAME.fullmatch(str(binding["host_id"]))
                or str(uuid.UUID(binding["session_id"])) != binding["session_id"]
                or not isinstance(binding["expires_at"], (int, float))):
            raise ValueError("claude.remote.binding_invalid")
    projects = request.get('dependency_projects', [])
    if not isinstance(projects, list) or any(not isinstance(p, (list, tuple)) or len(p) != 2
            or p[0] not in ('pnpm', 'npm', 'yarn', 'uv') or not isinstance(p[1], str)
            or PurePosixPath(p[1]).is_absolute() or '..' in PurePosixPath(p[1]).parts
            or any(c in p[1] for c in '$`\x00') for p in projects):
        raise ValueError('remote.request.dependency_projects_invalid')
    forbidden = {"agent_api_token", "github_token", "environment", "credential_file",
                 "private_key", "password", "secret", "token", "credentials"}
    if any(str(key).lower() in forbidden for key in request):
        raise ValueError("remote.request.credentials_forbidden")
    for key in ("run_dir", "repository_path", "worktree_path"):
        _absolute_remote(request.get(key), f"remote.request.{key}_invalid")
    if not _OID.fullmatch(str(request.get("base_commit", ""))):
        raise ValueError("remote.request.base_commit_invalid")
    if "start_commit" in request and not _OID.fullmatch(str(request["start_commit"])):
        raise ValueError("remote.request.start_commit_invalid")
    if not _BRANCH.fullmatch(str(request.get("branch", ""))):
        raise ValueError("remote.request.branch_invalid")
    if request.get('execution_effort') is not None:
        execution_effort_capability(request.get('engine'), request['execution_effort'])
    if "configuration_snapshot" in request:
        checked_snapshot_request(request["configuration_snapshot"])
def _diagnostic_park_reason(graph, host, engine, identity):
    from agentos.remote_pool_health import park_reason

    if graph is None:
        return None
    return park_reason(graph, host, engine, identity)


def _diagnostic_execution(host, engine, identity, graph, bindings, parking):
    """Observe existing pair evidence; diagnosis never runs a canary."""
    reason = _diagnostic_park_reason(graph, host, engine, identity)
    state, profile_binding = "unobserved", None
    if reason is not None:
        state = "parked"
    elif (host, engine) in parking:
        state, reason = "failed", parking[(host, engine)]
    elif (host, engine, identity) in bindings:
        state, profile_binding = "passed", bindings[(host, engine, identity)]
    return {"state": state,
            "reason": redact_secret_material(reason)[:300] if reason is not None else None,
            "profile_binding": profile_binding}


def _diagnostic_engine(host, engine, execution, transport=None):
    executable = None
    status = {"passed": "execution_ready", "parked": "execution_failed",
              "failed": "execution_failed", "unobserved": "not_probed"}[execution["state"]]
    if transport is not None:
        try:
            result = transport.run(host, [engine, "--version"], timeout=10)
            executable = result.get("exit_code", 0) == 0
        except RemoteError:
            executable = False
        if not executable:
            status = "executable_missing"
        elif status == "not_probed":
            status = "executable_ready"
    return {"engine": engine, "status": status, "executable_ready": executable,
            "execution_ready": status == "execution_ready", "execution": execution}


def _diagnostic_host_status(engines):
    statuses = {row["status"] for row in engines}
    if statuses == {"execution_ready"}:
        return "healthy"
    if statuses & {"executable_missing", "execution_failed"}:
        return "degraded"
    if all(row["executable_ready"] is True for row in engines):
        return "executable_only"
    return "not_probed"


# Runs in the check host's login environment, independently of engine CLI
# homes. Only trusted scanner names travel here; no candidate code is imported.
SCANNER_PROBE_PROGRAM = """import json,os,selectors,shutil,signal,subprocess,sys,time
rows = []
for tool in json.loads(sys.argv[1]):
    row = dict(scanner=tool, installed=None, version=None, status='failed')
    process = None
    try:
        executable = shutil.which(tool)
        row['installed'] = executable is not None
        if executable is None:
            row['status'] = 'missing'
        else:
            process = subprocess.Popen([executable, '--version'], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            deadline, output = time.monotonic() + 3, b''
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError('version probe timed out')
                    chunk = os.read(process.stdout.fileno(), 4097 - len(output))
                    if not chunk:
                        selector.unregister(process.stdout)
                    output += chunk
                    if len(output) > 4096:
                        raise ValueError('version output too large')
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            version = output.decode('utf-8', errors='replace').strip()
            if code == 0 and version:
                row.update(status='ready', version=version[:200])
            else:
                row['reason'] = 'version probe failed or returned no version'
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        row['reason'] = type(exc).__name__
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()
    rows.append(row)
print(json.dumps(rows))
"""


def required_security_scanners(build=None, *, changed_files=None):
    """Reuse blocking-check input predicates; broad/unknown scope needs all tools.

    Exact changed files can narrow an approved Build's writable scope. A
    directory or glob cannot prove an area unaffected before execution.
    """
    from ..security_scanners import ADAPTERS, AREA_INPUTS
    paths = changed_files
    if paths is None and build is not None and 'writable_paths' in build and build['writable_paths'] is not None:
        from ..mission_contract import mission_contract
        paths = mission_contract(dict(build)).writable_paths
    broad = paths is None or (changed_files is None and any(
        p.endswith('/') or any(c in p for c in '*?[') or (not PurePosixPath(p).suffix and
        not any(wants(p) for area, (wants, _) in AREA_INPUTS.items() if area != 'licenses')) for p in paths))
    return sorted({adapter.tool for area, adapters in ADAPTERS.items() for adapter in adapters
                   if broad or any(AREA_INPUTS[area][0](p) and adapter.wants(p) for p in paths)})


def _scanner_evidence(raw=None, *, reason='observation unavailable'):
    """Unavailable evidence is never turned into a confirmed missing binary."""
    try:
        rows = json.loads(raw) if isinstance(raw, str) else raw
        by_tool = {row['scanner']: row for row in rows} if isinstance(rows, list) else {}
    except (ValueError, TypeError, KeyError):
        by_tool = {}
    evidence = []
    for tool in required_security_scanners():
        row = by_tool.get(tool, {})
        status, installed, version = row.get('status'), row.get('installed'), row.get('version')
        valid = ((status == 'ready' and installed is True and isinstance(version, str) and bool(version.strip()))
                 or (status == 'missing' and installed is False and version is None)
                 or (status == 'failed' and (installed is None or type(installed) is bool) and version is None))
        evidence.append({'scanner': tool, 'installed': installed if valid else None,
            'version': redact_secret_material(version)[:200] if valid and version else None,
            'status': status if valid else 'unavailable',
            'reason': redact_secret_material(row.get('reason', ''))[:200] if valid else reason})
    return evidence


def qualify_host(host: RemoteHost, build: Mapping, observation: Mapping, *, changed_files=None) -> dict:
    """Fail closed on the observed host, engine and this Build's scanner needs."""
    reasons = []
    engine = build.get('engine', 'codex')
    if observation.get('name') != host.name or observation.get('reachable') is not True:
        reasons.append(f'host {host.name}: observation unavailable')
    if observation.get('status') != 'healthy':
        reasons.append(f'host {host.name}: execution readiness unproven')
    if engine not in host.engines or not any(row.get('engine') == engine and
            (row.get('execution_ready') is True or row.get('status') in ('passed', 'healthy'))
            for row in observation.get('engines', [])):
        reasons.append(f'host {host.name}: engine {engine} execution readiness unproven')
    if not host.supports(build.get('platform_requirement')):
        reasons.append(f'host {host.name}: platform requirement not satisfied')
    if build.get('execution_host') not in (None, '', host.name):
        reasons.append(f'host {host.name}: Build selects another execution host')
    required = required_security_scanners(build, changed_files=changed_files)
    scanners = {row['scanner']: row for row in _scanner_evidence(observation.get('scanners'))}
    for tool in required:
        row = scanners[tool]
        if row['status'] != 'ready':
            reasons.append(f"host {host.name}: scanner {tool} {row['status']}")
    return {'ready': not reasons, 'required_scanners': required, 'reasons': reasons}


def _diagnose_ssh(host, transport, identity, graph, bindings, parking, now):
    engines = [_diagnostic_engine(host, engine, _diagnostic_execution(
        host.name, engine, identity, graph, bindings, parking)) for engine in host.engines]
    if transport is None:
        return {"name": host.name, "status": _diagnostic_host_status(engines), "engines": engines,
                "scanners": _scanner_evidence()}
    try:
        probe = transport.probe(host)
        skew = abs((now or time.time()) - float(probe.get("remote_epoch", 0)))
        checks = transport.run(host, ["/bin/sh", "-lc",
            f"cd {shlex.quote(host.repository_path)} && "
            "printf '%s\\n' \"$(git remote get-url origin)\" \"$(git rev-parse HEAD)\" \"$(python3 -m agentos --version 2>/dev/null || true)\"; "
            + quote_remote(['python3', '-c', SCANNER_PROBE_PROGRAM, json.dumps(required_security_scanners())])])
        clone = checks["stdout"].splitlines()
        engines = [_diagnostic_engine(host, row["engine"], row["execution"], transport)
                   for row in engines]
        status = (_diagnostic_host_status(engines)
                  if skew <= MAX_CLOCK_SKEW_SECONDS and len(clone) >= 2 else "stale_clone")
        return {"name": host.name, "status": status, "reachable": True,
            "clock_skew_seconds": skew, "clock_skew_ok": skew <= MAX_CLOCK_SKEW_SECONDS,
            "origin": clone[0] if clone else None, "head": clone[1] if len(clone)>1 else None,
            "runner_version": clone[2] if len(clone)>2 else None,
            "clone_ready": len(clone) >= 2, "branch_transfer_ready": len(clone) >= 2,
            "engines": engines, "scanners": _scanner_evidence(clone[3] if len(clone) > 3 else None)}
    except (RemoteError, ValueError, TypeError) as exc:
        for row in engines:
            row.update(status="unreachable", execution_ready=False)
        return {"name": host.name, "status": "unreachable", "reachable": False,
                "error": getattr(exc, "code", type(exc).__name__), "engines": engines,
                "scanners": _scanner_evidence(reason='host observation failed')}


def diagnose_hosts(state_root: Path | str, transport: RemoteTransport | None = None,
                   *, now: float | None = None, graph=None, bindings=None, parking=None,
                   build: Mapping | None = None, changed_files=None) -> dict:
    path = Path(state_root) / "hosts.json"
    if not path.exists():
        return {"configured": False, "valid": True, "status": "not_configured", "hosts": []}
    try: hosts = load_hosts(state_root)
    except HostConfigError as exc:
        return {"configured": True, "valid": False, "status": "configuration_invalid",
                "error": exc.code, "hosts": []}
    identity = hosts_registry_identity(hosts)
    reports = []
    for host in hosts:
        if host.kind == "fly":
            if transport is None:
                reports.append({"name": host.name, "status": "not_probed",
                    "engines": [{"engine": e, "status": "not_probed"} for e in host.engines]})
            else:
                reports.append(_diagnose_fly(transport, host))
            continue
        reports.append(_diagnose_ssh(host, transport, identity, graph,
                                     bindings or {}, parking or {}, now))
    for host, report in zip(hosts, reports):
        report.setdefault('scanners', _scanner_evidence())
        if build is not None:
            report['build_readiness'] = qualify_host(host, build, report, changed_files=changed_files)
    status = "healthy" if all(h["status"] == "healthy" for h in reports) else "degraded"
    if build is not None and not all(h['build_readiness']['ready'] for h in reports):
        status = 'degraded'
    if transport is None and all(h["status"] == "not_probed" for h in reports):
        status = "not_probed"
    return {"configured": True, "valid": True,
            "status": status, "hosts": reports}


def _diagnose_fly(transport, host: RemoteHost) -> dict:
    """A fly host is observed through the Machines API, never over SSH, and
    diagnosis never starts its Machine."""
    diagnose = getattr(transport, "diagnose_fly", None)
    if diagnose is None:
        return {"name": host.name, "kind": "fly", "status": "not_probed",
                "error": "fly_exec.transport_unavailable",
                "engines": [{"engine": e, "status": "not_probed"} for e in host.engines]}
    report = diagnose(host)
    # Like Fly's version canary, address the observed Machine directly. The
    # generic run() path could start it again if it stopped after diagnosis.
    fly = getattr(transport, 'fly', None)
    if (report.get('status') == 'healthy' and report.get('machine_state') == 'started'
            and report.get('machine_id') and fly is not None):
        try:
            result = fly._exec(host, report['machine_id'], ['python3', '-c', SCANNER_PROBE_PROGRAM,
                json.dumps(required_security_scanners())], timeout=30, leg='transfer', activity=False)
            report['scanners'] = _scanner_evidence(result['stdout'] if result.get('exit_code') == 0 else None)
        except (RemoteError, OSError, ValueError, TypeError, subprocess.SubprocessError):
            report['scanners'] = _scanner_evidence(reason='scanner observation failed')
    return report


def _cancel_requested(control_path: Path) -> bool:
    """Read the outer control-file contract ``SSHTransport.cancel`` writes.

    This is a distinct file from the inner engine process's own control file
    (see ``supervise`` below) -- the outer one is the laptop-visible cancel
    signal; honoring it means relaying into the inner one.
    """
    if not control_path.is_file():
        return False
    try:
        control = json.loads(control_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(control, dict) and control.get("action") == "cancel"


def _write_outcome_atomic(path: Path, payload: dict, *, directory_fd=None) -> None:
    # Pin the directory and create a fresh file without following worker links.
    owned = directory_fd is None
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) if owned else directory_fd
    temporary = ".outcome-" + uuid.uuid4().hex
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
        os.replace(temporary, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        if owned:
            os.close(directory_fd)


def _read_control_file(directory_fd, name, *, max_bytes=65536, owner=None):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    owner = os.getuid() if owner is None else owner
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or metadata.st_mode & 0o077 or metadata.st_uid != owner or metadata.st_size > max_bytes):
            raise ValueError("remote.control_file_invalid")
        value = stream.read(max_bytes + 1)
        if len(value) > max_bytes:
            raise ValueError("remote.control_file_invalid")
        return value.decode("utf-8")


def _engine_leg_failure(request: dict, legs: list[str], exc: Exception,
                        *, leg: str) -> dict:
    """Structured engine-leg failure both supervise modes write when adapter
    resolution, argv construction, environment preparation, or engine
    launch/wait fails on the remote host."""
    return {
        "run_id": str(request["run_id"]), "engine": str(request["engine"]),
        "legs": list(legs),
        "failure": {
            "leg": leg,
            "error": type(exc).__name__,
            "detail": redact_secret_material(str(exc))[:400],
        },
    }


def _engine_initialization_failure(run_dir: Path, request: dict,
                                   legs: list[str], exc: Exception) -> dict:
    """Compat wrapper: engine_initialization is the prepare-time leg."""
    _ = run_dir
    return _engine_leg_failure(
        request, legs, exc, leg="engine_initialization")


def _prepare_engine(request: dict, run_dir: Path, worktree: Path,
                    legs: list[str], *, contained=False, claude_authority=None):
    """The engine_initialization leg, shared by the disposable canary and
    the real run so both prove the identical path: adapter resolution, argv
    construction, and least-privilege environment preparation."""
    adapter_class = _adapter_registry().get(str(request["engine"]))
    if adapter_class is None:
        raise ValueError("remote.engine_unsupported")
    adapter = adapter_class()
    engine_dir = run_dir / "engine"
    engine_dir.mkdir(parents=True, exist_ok=False)
    prompt_path = engine_dir / "prompt"
    prompt_path.write_text(str(request["prompt"]), encoding="utf-8")
    context = RunContext(
        worktree=worktree, run_dir=engine_dir, prompt_path=prompt_path,
        model=request.get("model"), network=bool(request.get("network")),
        effort=request.get('execution_effort'),
        codex_session_home=engine_dir / "codex-home",
        inherited_write_containment=contained,
        dependency_projects=tuple(tuple(p) for p in request.get('dependency_projects', [])),
    )
    if "claude_permission" in request:
        authority = _checked_claude_authority(request, claude_authority)
        permission = adapter.permission_launch(worktree=worktree, run_id=authority.run_id,
            session_id=authority.session_id, model=context.model, network=context.network, effort=context.effort)
        prepared = adapter.prepare_permission_run(dataclasses.replace(context, session_id=authority.session_id), permission)
    else:
        prepared = adapter.prepare_run(context)
    _configured_effort(request, prepared)  # Refuse an unsupported adapter before provider launch.
    environment = dict(prepared.environment)
    tmpdir = Path(remote_run_tmpdir(str(request["run_dir"])))
    tmpdir.mkdir(parents=True, exist_ok=True)
    environment["TMPDIR"] = tmpdir.as_posix()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if contained:  # The Linux launcher's allow-list proxy; empty elsewhere.
        from .linux_sandbox import cell_environment
        environment.update(cell_environment())
    legs.append("engine_initialization")
    return adapter, engine_dir, prepared, environment


def _launch_prepared_engine(request: dict, engine_dir: Path, worktree: Path,
                            prepared, environment: dict, *, claude_relay=None):
    """The one engine-process launch used by both real and canary supervise.

    Tests patch this helper so they never import ``agentos.runner.process``.
    The adapter's declared credential keys (a Fly worker's staged key or
    token) reach the engine through the one-run pipe, never the run's
    request file. A trusted caller's ``claude_relay`` binding instead owns
    the Claude permission child in this process (see
    ``_launch_relayed_claude``); without one, nothing changes.
    """
    from .process import launch
    adapter_class = _adapter_registry().get(str(request["engine"]))
    if "claude_permission" in request:
        _checked_claude_authority(request, getattr(claude_relay, "authority", None))
    if claude_relay is not None:
        return _launch_relayed_claude(request, engine_dir, worktree, prepared,
                                      environment, claude_relay, adapter_class)
    return launch(
        run_node_id=str(request["run_id"]), run_dir=engine_dir,
        argv=list(prepared.argv), cwd=worktree,
        prompt=str(request["prompt"]), environment=environment,
        timeout_seconds=float(request["timeout_seconds"]),
        stdin_mode=prepared.stdin_mode,
        setup_artifacts=prepared.setup_artifacts,
        credential_environment_keys=tuple(
            getattr(adapter_class, "credential_environment_keys", ())))


class _SettledEngine:
    """A relayed child already reaped in this process; cancel reports it."""

    def __init__(self, outcome: dict) -> None:
        self._outcome = dict(outcome)

    def outcome(self) -> dict:
        return dict(self._outcome)

    def cancel(self) -> dict:
        return dict(self._outcome)


def _launch_relayed_claude(request: dict, engine_dir: Path, worktree: Path,
                           prepared, environment: dict, binding, adapter_class):
    """Own a relayed Claude permission child with the supervisor's preparation.

    The binding (launch, authority, relay byte channel, durable claim) is the
    trusted launcher's; provider inputs cannot provision it. Bindings are validated
    before the egress cell or child starts. The prepared sandbox argv, exact
    environment, dependency bootstrap, egress cell and declared credentials
    are kept; the outer control file cancels. Stdio lands in the engine
    directory as for a supervised launch.
    """
    from .claude_process import AUTHORITY_KEY
    from .claude_remote_process import run_claude_remote_process, validate_binding
    from .egress import EgressError, start_cell
    from .executor import bootstrap_argv
    from .supervisor import _result_reasons, _group_alive
    provider = None
    def started(child, observation):
        nonlocal provider
        provider = child
    if str(request["engine"]) != "claude":
        raise ValueError("remote.claude_relay_engine_mismatch")
    keys = tuple(getattr(adapter_class, "credential_environment_keys", ()))
    if AUTHORITY_KEY in environment or AUTHORITY_KEY in keys:
        raise ValueError("claude.process.authority_reserved")
    prompt = str(request["prompt"])
    environment = dict(environment)
    prepared = dataclasses.replace(prepared, environment=environment, argv=tuple(
        bootstrap_argv(list(prepared.argv), worktree, engine_dir, environment)))
    validate_binding(binding, run_id=str(request["run_id"]), prepared=prepared, prompt=prompt)
    try:
        cell = start_cell(engine_dir)
    except EgressError as exc:
        raise ValueError(exc.code) from exc
    try:
        if cell is not None:
            prepared = dataclasses.replace(prepared, environment={**environment, **cell.environment})
        with (engine_dir / "stdout").open("ab", buffering=0) as stdout, \
                (engine_dir / "stderr").open("ab", buffering=0) as stderr:
            result = run_claude_remote_process(
                binding, run_id=str(request["run_id"]), prepared=prepared, cwd=worktree,
                prompt=prompt, stdout=stdout, stderr=stderr,
                hard_deadline_seconds=float(request["timeout_seconds"]),
                cancelled=lambda: _cancel_requested(engine_dir.parent / "control"),
                credential_environment_keys=keys, provider_started=started)
    except Exception as exc:
        if provider is not None:
            exc.remote_lifecycle = {"provider_pid": provider.pid, "provider_pgid": provider.pid,
                "provider_exit_code": provider.returncode, "provider_group_dead": not _group_alive(provider.pid)}
        raise
    finally:
        if cell is not None:
            cell.stop()
    return _SettledEngine({
        "status": result.status, "reasons": _result_reasons(result.status, result.exit_code),
        "provider_pid": result.pid, "provider_pgid": result.pid, "provider_exit_code": result.exit_code,
        "provider_group_dead": result.provider_group_dead,
    })


def _wait_engine_outcome(handle, control_path: Path) -> dict:
    """Poll the launched engine until it records an outcome or cancel."""
    from .process import ProcessError
    while True:
        outcome = handle.outcome()
        if outcome is not None:
            return dict(outcome)
        if _cancel_requested(control_path):
            try:
                cancelled = handle.cancel()
            except ProcessError:
                cancelled = handle.outcome() or {
                    "status": "cancelled",
                    "reasons": ["runtime.cancel_unconfirmed"],
                    "provider_group_dead": False,
                }
            return dict(cancelled)
        time.sleep(.25)


def _without_prompt(text: object, prompt: str, environment=None) -> str:
    """Remove the canary prompt and prepared credentials before bounding text."""
    from .credentials import shaped_environment_keys
    from .engine_credentials import redact
    result = str(text).replace(prompt, "<prompt>") if prompt else str(text)
    environment = environment or {}
    for value in sorted((environment[key] for key in shaped_environment_keys(environment)),
                        key=len, reverse=True):
        result = redact(redact(result, value), json.dumps(value)[1:-1])
    return redact_secret_material(result)


def _canary_failure_fields(request: dict, adapter, prepared, environment: dict,
                           engine_dir: Path) -> dict:
    """Bounded, redacted launch evidence for a failed canary: the command
    shape, effective model, environment key names (never values) and the
    engine stdio tails. The canary prompt is never persisted."""
    prompt = str(request.get("prompt") or "")
    shape = list(_argv_shape([_without_prompt(a, prompt, environment) for a in prepared.argv]))
    stdout, stderr = _read_engine_stdio(engine_dir)
    stdout = _without_prompt(stdout, prompt, environment)
    stderr = _without_prompt(stderr, prompt, environment)
    model = adapter.effective_model(request.get("model"))
    return {
        "argv_shape": shape, "executable": shape[0] if shape else "",
        "model": _without_prompt(model, prompt, environment)[:200] if model else None,
        "environment_keys": sorted(environment),
        "stdout_tail": _stderr_tail(stdout), "stderr_tail": _stderr_tail(stderr),
        "provider_frame": extract_terminal_provider_frame(stdout, stderr),
    }


def _write_canary_outcome(
    request: dict, run_dir: Path, legs: list[str], prepared, environment: dict,
    outcome: dict, engine_dir: Path, *, adapter, outcome_name="outcome",
) -> int:
    """Canary settlement: same engine launch, never git add/commit/push."""
    engine = str(request["engine"])
    status = str(outcome.get("status") or "")
    if status == "succeeded":
        _write_outcome_atomic(run_dir / outcome_name, {
            "status": "canary_succeeded", "run_id": str(request["run_id"]),
            "engine": engine, "legs": list(legs) + ["engine_execution"],
            "argv_shape": list(_argv_shape([_without_prompt(a, str(request["prompt"]), environment)
                                             for a in prepared.argv])),
            "environment_keys": sorted(environment),
            **({'execution_effort': _configured_effort(request, prepared)}
               if request.get('execution_effort') is not None else {}),
        })
        return 0
    fields = _canary_failure_fields(request, adapter, prepared, environment, engine_dir)
    frame = _without_prompt(outcome.get("provider_frame") or fields["provider_frame"],
                            str(request["prompt"]), environment)[:_PROVIDER_FRAME_LIMIT]
    blob = " ".join((frame, status, str(outcome.get("reason") or ""),
                     str(outcome.get("error") or "")))
    auth = is_authentication_failure_frame(blob)
    exit_code = outcome.get("provider_exit_code")
    _write_outcome_atomic(run_dir / outcome_name, {
        "status": "canary_failed", "run_id": str(request["run_id"]),
        "engine": engine, "legs": list(legs),
        "failure": {
            "leg": "engine_execution",
            "error": ("remote.canary_auth_failed" if auth
                      else (status or "remote.canary_engine_failed")),
            "detail": redact_secret_material(
                frame or status or "engine failed")[:400],
        },
        **fields, "provider_frame": frame,
        "engine_status": status,
        "provider_exit_code": exit_code if type(exit_code) is int else None,
    })
    return 0


def _supervise_canary(request: dict, run_dir: Path, worktree: Path, *, contained=False, outcome_name="outcome") -> int:
    """Disposable launch-canary half of the remote supervisor.

    Starts the prepared engine through the same launch path a real
    ``supervise`` uses -- identical argv, environment, cwd, and the
    already-attested sandbox-exec profile wrapping this process -- then
    writes a structured outcome and exits. It never git-adds, commits, or
    pushes.
    """
    legs = ["supervisor_boot"]
    run_dir.mkdir(parents=True, exist_ok=True)
    worktree.mkdir(parents=True, exist_ok=True)
    try:
        adapter, engine_dir, prepared, environment = _prepare_engine(
            request, run_dir, worktree, legs, contained=contained)
    except Exception as exc:
        outcome = _engine_initialization_failure(run_dir, request, legs, exc)
        outcome["status"] = "canary_failed"
        outcome["failure"]["detail"] = _without_prompt(outcome["failure"]["detail"], str(request["prompt"]))
        _write_outcome_atomic(run_dir / outcome_name, outcome)
        return 0
    try:
        handle = _launch_prepared_engine(
            request, engine_dir, worktree, prepared, environment)
        outcome = _wait_engine_outcome(handle, run_dir / "control")
    except Exception as exc:
        failure = _engine_leg_failure(
            request, legs, exc, leg="engine_execution")
        failure["status"] = "canary_failed"
        failure["failure"]["detail"] = _without_prompt(exc, str(request["prompt"]), environment)[:400]
        failure.update(_canary_failure_fields(
            request, adapter, prepared, environment, engine_dir))
        _write_outcome_atomic(run_dir / outcome_name, failure)
        return 0
    return _write_canary_outcome(
        request, run_dir, legs, prepared, environment, outcome, engine_dir,
        outcome_name=outcome_name, adapter=adapter)


def supervise(request_path: Path, *, contained=False, outcome_name="outcome", claude_authority=None, claude_control=None) -> int:
    """Remote-host entry point: execute and prepare one exact candidate.

    This process owns only its worktree/run directory. Its handoff identifies
    candidate bytes for the laptop to transfer once. The laptop remains the
    sole manifest, verification, review, and delivery authority. Canary mode
    starts the same prepared engine and never records a git handoff.
    """
    request = json.loads(request_path.read_text(encoding="utf-8"))
    validate_launch_request(request)
    run_dir, worktree = Path(request["run_dir"]), Path(request["worktree_path"])
    if "claude_permission" in request:
        if claude_authority is None:
            claude_authority = _read_claude_authority(request, sys.stdin.buffer)
            claude_control = _ClaudeWorkerControl(sys.stdin.buffer, sys.stdout.buffer)
        _checked_claude_authority(request, claude_authority)
        if claude_control is None:
            raise ValueError("claude.remote.control_missing")
    if request.get("canary"):
        return _supervise_canary(request, run_dir, worktree, contained=contained, outcome_name=outcome_name)
    legs = ["supervisor_boot"]
    try:
        _adapter, engine_dir, prepared, environment = _prepare_engine(
            request, run_dir, worktree, legs, contained=contained,
            **({"claude_authority": claude_authority} if claude_authority else {}))
        # The prepared skills and tool descriptions must reproduce the bound
        # snapshot before the engine starts; a mixed pair never runs.
        receipt = configuration_snapshot_receipt(request, worktree, prepared)
    except Exception as exc:
        # A boot/engine-init failure on the remote host is durable,
        # structured evidence on the outcome channel -- never a bare process
        # exit the laptop can only report as "lost".
        outcome = _engine_initialization_failure(run_dir, request, legs, exc)
        outcome["status"] = "engine_initialization_failed"
        run_dir.mkdir(parents=True, exist_ok=True)
        _write_outcome_atomic(run_dir / outcome_name, outcome)
        return 0
    options = {}
    if claude_authority is not None:
        from .claude_remote_process import ClaudeRemoteProcessBinding
        permission = _adapter.permission_launch(worktree=worktree, run_id=claude_authority.run_id,
            session_id=claude_authority.session_id, model=request.get("model"),
            network=bool(request.get("network")), effort=request.get("execution_effort"))
        options["claude_relay"] = ClaudeRemoteProcessBinding(permission, claude_authority,
            claude_control, claude_control, claude_control.consume)
    try:
        handle = _launch_prepared_engine(request, engine_dir, worktree, prepared, environment, **options)
    except Exception as exc:
        final = _engine_leg_failure(request, legs, exc, leg="engine_execution")
        final.update(getattr(exc, "remote_lifecycle", {}))
        final["status"] = "engine_execution_failed"
        _write_outcome_atomic(run_dir / outcome_name, final)
        return 0
    # `run_dir/control` is the laptop-visible cancel signal (see
    # SSHTransport.cancel); `handle.cancel()` relays it into the inner
    # engine process's own control file and waits for verified group death.
    outcome = _wait_engine_outcome(handle, run_dir / "control")
    final = _stamp_provider_frame(outcome, engine_dir)
    if request.get('execution_effort') is not None:
        final['execution_effort'] = _configured_effort(request, prepared)
    if receipt is not None:
        final["configuration_snapshot"] = receipt
    _write_outcome_atomic(run_dir / outcome_name, final)
    return 0


#: On a Linux worker the root launcher reads and commits a worktree that the
#: run user owns; Git refuses that without this command-scope exemption.
#: Hooks, filters and fsmonitor stay disabled by READ_ONLY_CONFIG.
_ROOT_GIT_OWNER = ("-c", "safe.directory=*") if sys.platform.startswith("linux") else ()


def start_commit_request(start_commit):
    """The launch-request field naming a gate re-issue start, if any."""
    return {} if start_commit is None else {"start_commit": str(start_commit)}


def _prepared_start(request):
    """The commit the worktree was prepared at: a gate re-issue start (the
    retained reviewed changes squashed onto the base) or the base itself.
    The candidate diff still runs from the base, so the start's changes ship."""
    return request.get("start_commit") or request["base_commit"]


def _candidate_git(request):
    """Capture trusted Git routing before the worker can modify its worktree."""
    from agentos.git_inspection import READ_ONLY_CONFIG, READ_ONLY_ENV
    worktree = Path(request["worktree_path"]).resolve(strict=True)
    inode = worktree.stat()
    router = worktree / ".git"
    if router.is_symlink() or not router.is_file():
        raise ValueError("remote.candidate_router_invalid")
    routing = router.read_bytes()
    def execute(arguments, *, metadata=None, input=None):
        selected = (["--git-dir=" + metadata, "--work-tree=" + str(worktree)]
                    if metadata else ["-C", str(worktree)])
        return subprocess.run(["/usr/bin/git", *READ_ONLY_CONFIG, *_ROOT_GIT_OWNER, "--literal-pathspecs", *selected, *arguments],
            cwd=worktree, env=READ_ONLY_ENV, input=input, text=True, capture_output=True, check=True).stdout
    metadata = execute(["rev-parse", "--absolute-git-dir"]).strip()
    def git(*arguments, input=None):
        return execute(list(arguments), metadata=metadata, input=input)
    def check():
        current = worktree.lstat()
        if (not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (inode.st_dev, inode.st_ino)
                or router.is_symlink() or router.read_bytes() != routing
                or git("rev-parse", "HEAD").strip() != _prepared_start(request)
                or git("symbolic-ref", "--short", "HEAD").strip() != request["branch"]):
            raise ValueError("remote.candidate_binding_changed")
    check()
    return git, check


def _finalize_candidate(request, git, check):
    """Trusted host commit, using pinned metadata and only observed allowed paths."""
    from agentos.git_inspection import NO_EXTERNAL_DIFF
    from agentos.overseer import path_allowed
    check()
    paths = set(filter(None, (git("diff", NO_EXTERNAL_DIFF, "--no-textconv", "--no-renames", "--name-only", "-z", "HEAD", "--")
                             + git("ls-files", "--others", "--exclude-standard", "-z")).split("\0")))
    if any(not path_allowed(path, request["writable_paths"]) for path in paths):
        raise ValueError("remote.candidate_scope_violation")
    if paths:
        git("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(sorted(paths)) + "\0")
        git("-c", "user.name=Agent OS", "-c", "user.email=agentos@local", "-c", "commit.gpgsign=false",
            "commit", "-m", "Agent OS remote candidate")
    if git("status", "--porcelain", "--untracked-files=all").strip():
        raise ValueError("remote.candidate_not_clean")
    return {"base_commit": request["base_commit"], "branch": request["branch"],
            "head_commit": git("rev-parse", "HEAD").strip()}


def _supervisor_argv(request_path) -> list[str]:
    return [sys.executable, "-I", "-B", "-m", "agentos.runner.remote", "supervise",
            str(request_path), "--contained", "--defer-outcome"]


def _contained_supervisor(request, request_path, profile, *, runner=None):
    """Run the engine supervisor in the attested cell: Seatbelt on macOS, the
    bubblewrap and egress cell on a Linux worker (``linux_sandbox``).
    Returns the exit code and the uid that owns the supervisor's outcome."""
    if sys.platform.startswith("linux"):
        from .linux_sandbox import run_contained
        return run_contained(_supervisor_argv, request=request, request_path=request_path,
                             profile=profile, engine=str(request["engine"]),
                             **({"runner": runner} if runner is not None else {}))
    child = (runner or subprocess.run)(["/usr/bin/sandbox-exec", "-p", profile, *_supervisor_argv(request_path)],
                           cwd=request["repository_path"], check=False)
    return child.returncode, os.getuid()


def launch(request_path: Path, profile: str) -> int:
    """Keep execution inside the attested cell; finalize with an immutable request."""
    directory_fd = os.open(request_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _launch_bound(request_path, profile, directory_fd)
    finally:
        os.close(directory_fd)


def _launch_bound(request_path, profile, directory_fd):
    raw = _read_control_file(directory_fd, request_path.name, max_bytes=64 * 1024 * 1024)
    request = json.loads(raw)
    validate_launch_request(request)
    run_dir = Path(request["run_dir"])
    if request_path.parent.resolve() != run_dir.resolve():
        raise ValueError("remote.request_location_invalid")
    stage = "supervisor_boot"
    observed = None
    try:
        git, check = (None, None) if request.get("canary") else _candidate_git(request)
        options = {}
        if "claude_permission" in request:
            authority = _read_claude_authority(request, sys.stdin.buffer)
            options["runner"] = _claude_broker_runner(request, authority)
        returncode, owner = _contained_supervisor(request, request_path, profile, **options)
        if returncode:
            raise ValueError(f"remote.contained_supervisor_exit:{returncode}")
        final = json.loads(_read_control_file(directory_fd, "execution-outcome", owner=owner))
        if not isinstance(final, dict) or not isinstance(final.get("status"), str):
            raise ValueError("remote.engine_outcome_invalid")
        observed = final
        final.pop("handoff", None)
        final["run_id"] = request["run_id"]
        if final['status'] in {'succeeded', 'canary_succeeded'}:
            validate_execution_effort_evidence(execution_effort_binding(request), final.get('execution_effort'))
            validate_configuration_snapshot_receipt(
                request.get("configuration_snapshot"), final.get("configuration_snapshot"))
        if final["status"] == "succeeded" and not request.get("canary"):
            stage = "artifact_handshake"
            # The worker owns its request file; the controller retains the
            # original parsed request and refuses a changed on-disk copy.
            if _read_control_file(directory_fd, request_path.name, max_bytes=64 * 1024 * 1024) != raw:
                raise ValueError("remote.request_changed")
            final["handoff"] = _finalize_candidate(request, git, check)
        if final.get('provider_group_dead') is True and request.get('dependency_projects'):
            from .executor import discard_remote_cache
            discard_remote_cache(run_dir)
    except Exception as exc:
        lifecycle = {key: observed[key] for key in ("provider_group_dead", "provider_pid", "provider_pgid",
            "provider_exit_code", "observed_at", "started_at") if isinstance(observed, dict) and key in observed}
        final = {**lifecycle,
                 "status": "canary_failed" if request.get("canary") else (
                     "supervisor_failed" if lifecycle.get("provider_group_dead") is True else "lost"),
                 "run_id": request["run_id"], "engine": request["engine"],
                 "failure": {"leg": stage, "error": "remote.controller_failed",
                             "detail": redact_secret_material(str(exc))[:400]}}
    final['attempt'] = {'run_id': request['run_id'], 'request_digest': request_digest(request),
                        'profile_binding': profile_binding_digest(
                            profile, run_dir=str(run_dir), worktree_path=str(request['worktree_path']))}
    _write_outcome_atomic(run_dir / "outcome", final, directory_fd=directory_fd)
    return 0


@dataclass(frozen=True)
class CanaryResult:
    """Durable evidence of one successful exact-path launch canary.

    ``profile_binding`` is the grant-normalized ``build_profile`` digest the
    subsequent real launch for the same (host, engine) pair must reproduce;
    ``legs`` names every launch-path leg the canary completed, in order.
    """
    host: str
    engine: str
    run_id: str
    profile_binding: str
    legs: tuple[str, ...]
    argv_shape: tuple[str, ...] = ()
    environment_keys: tuple[str, ...] = ()

    def to_evidence(self) -> dict:
        return {
            "host": self.host, "engine": self.engine, "run_id": self.run_id,
            "profile_binding": self.profile_binding, "legs": list(self.legs),
            "argv_shape": list(self.argv_shape),
            "environment_keys": list(self.environment_keys),
        }


#: Bound on the one best-effort evidence sync of a failed canary's run dir.
_CANARY_FAILURE_SYNC_BYTES = 4 * 1024 * 1024


def _canary_failure_error(
    transport: "RemoteTransport", host: RemoteHost, engine: str,
    run_dir: str, outcome: dict, *, prompt: str,
) -> RemoteError:
    """Sync once before scratch reclamation; use only scrubbed outcome tails.

    A failed sync never hides the failure. Raw synced stdio has no prepared
    credential values here, so it cannot safely fill absent outcome tails.
    """
    failure = outcome.get("failure")
    failure = failure if isinstance(failure, dict) else {}
    stdout = _without_prompt(outcome.get("stdout_tail") or "", prompt)
    stderr = _without_prompt(outcome.get("stderr_tail") or "", prompt)
    try:
        with tempfile.TemporaryDirectory(prefix="agentos-canary-failed-") as local:
            transport.sync_artifacts(host, run_dir, Path(local),
                                     max_bytes=_CANARY_FAILURE_SYNC_BYTES)
    except Exception:
        pass
    shape = outcome.get("argv_shape")
    exit_code = outcome.get("provider_exit_code")
    leg = str(failure.get("leg") or "")
    facts = " ".join(f"{key}={outcome[key]}" for key in (
        "engine_status", "executable", "model") if outcome.get(key))
    detail = _without_prompt(failure.get("detail") or "", prompt)
    return RemoteError(TransportFailure.process_exit(
        code=str(failure.get("error") or "remote.canary_engine_init_failed"),
        host=host.name,
        leg=leg if leg in REMOTE_LEGS else "engine_initialization",
        engine=engine,
        argv=[_without_prompt(a, prompt) for a in shape] if isinstance(shape, list) else (),
        exit_code=exit_code if type(exit_code) is int else None,
        stderr=stderr, stdout=stdout,
        detail=f"{facts}: {detail}" if facts and detail else facts or detail,
        provider_frame=_without_prompt(outcome.get("provider_frame")
            or extract_terminal_provider_frame(stdout, stderr), prompt)))


def canary_failure_signature(failure: "TransportFailure | None", *,
                             code: str) -> dict:
    """Redacted identity of one canary failure: code, leg, exit code, argv
    shape and a provider-frame digest, with the per-canary run suffix
    removed so an unchanged setup failing the same way repeats exactly."""
    evidence = failure.to_evidence() if failure is not None else {"code": code}

    def stable(text: object) -> str:
        return _CANARY_RUN_SUFFIX.sub(r"\1<run>", str(text))
    parts = {
        "code": evidence.get("code"), "leg": evidence.get("leg"),
        "exit_code": evidence.get("exit_code"),
        "argv_shape": [stable(arg) for arg in evidence.get("argv_shape") or ()],
        "provider_frame_digest": "sha256:" + hashlib.sha256(stable(
            evidence.get("provider_frame") or "").encode("utf-8")).hexdigest(),
    }
    digest = hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8"))
    return {**parts, "digest": "sha256:" + digest.hexdigest()}


def _canary_finished(outcome, run_id):
    return (isinstance(outcome, dict) and outcome.get("run_id") == run_id
            and outcome.get("status") in {"canary_succeeded", "canary_failed"})


def _cleanup_launch_canary(transport, host, location, worktree, run_dir, run_id,
                          outcome, poll_attempts, poll_interval, sleep):
    """Never remove the files an unfinished canary needs to record its exit."""
    try:
        if not _canary_finished(outcome, run_id):
            transport.cancel(host, location)
            for _ in range(max(1, int(poll_attempts))):
                outcome = transport.poll(host, location)
                if _canary_finished(outcome, run_id):
                    break
                if not isinstance(outcome, dict) or outcome.get("status") != "running":
                    return
                sleep(poll_interval)
        if _canary_finished(outcome, run_id):
            transport.reclaim(host, worktree, run_dir)
    except Exception:
        pass  # Keep scratch and the original failure if cancellation is unconfirmed.


def run_launch_canary(
    transport: "RemoteTransport", host: RemoteHost, engine: str, *,
    base_commit: str, network: bool = False,
    poll_attempts: int = 40, poll_interval: float = 0.5,
    sleep=time.sleep,
) -> CanaryResult:
    """Run one disposable job for (host, engine) through the EXACT
    launch path a real run uses -- payload transfer, containment
    establishment, supervisor boot, engine initialization, engine
    execution under the attested sandbox-exec profile, artifact
    handshake -- and bind the grant digest it proved.

    The canary goes through ``transport.launch`` with the same
    ``remote_launch_profile``-derived grants as a real launch; the remote
    supervisor's canary mode starts the prepared engine with that same
    argv, environment, and cwd, then never git-adds, commits, or pushes.
    Any leg failure raises ``RemoteError`` carrying a ``TransportFailure``
    that names the host, engine, failed leg, sanitized argv shape, exit
    code, a redacted stderr tail, and the sanitized terminal provider
    frame. A ``canary_failed`` outcome first syncs the run directory once,
    best-effort and bounded, for the engine stdio tails. Remote scratch
    is reclaimed only after this canary has a confirmed terminal outcome.
    """
    if not _OID.fullmatch(str(base_commit)):
        raise ValueError("remote.canary_base_invalid")
    if engine not in _adapter_registry():
        raise RemoteError(TransportFailure.refused(
            code="remote.engine_unsupported", host=host.name,
            leg="engine_initialization", engine=engine))
    suffix = uuid.uuid4().hex[:12]
    run_id = f"canary-{engine}-{suffix}"
    canary_root = f"{host.repository_path}/.agentos-remote/canaries/{run_id}"
    run_dir = f"{canary_root}/run"
    worktree = f"{canary_root}/worktree"
    request = {
        "run_id": run_id, "run_dir": run_dir,
        "repository_path": host.repository_path, "worktree_path": worktree,
        "branch": f"agentos/canary-{suffix}", "base_branch": "main",
        "base_commit": str(base_commit), "origin": host.repository_path,
        "engine": engine, "model": None, "network": bool(network),
        "prompt": ("Agent OS launch canary: reply 'canary' and exit. "
                   "Do not modify the repository."),
        "writable_paths": [], "limits": {},
        "timeout_seconds": 60, "canary": True,
    }
    validate_launch_request(request)
    profile = launch_profile_for(host, request)
    binding = profile_binding_digest(
        profile, run_dir=run_dir, worktree_path=worktree)
    location, outcome = None, None
    try:
        try:
            location = transport.launch(host, request)
        except RemoteError as exc:
            raise _engine_attributed(exc, engine) from exc
        observed_binding = (location.get("profile_binding")
                            if isinstance(location, dict) else None)
        if observed_binding is not None and observed_binding != binding:
            raise RemoteError(TransportFailure.refused(
                code="remote.profile_binding_mismatch", host=host.name,
                leg="containment_establishment", engine=engine,
                detail="launch profile grants diverged from the canary derivation"))
        attempts = max(1, int(poll_attempts))
        for _ in range(attempts):
            try:
                polled = transport.poll(host, location)
            except RemoteError as exc:
                raise _engine_attributed(exc, engine) from exc
            status = polled.get("status") if isinstance(polled, dict) else None
            if status == "running":
                sleep(poll_interval)
                continue
            if status in ("canary_succeeded", "canary_failed"):
                outcome = polled
            else:
                raise RemoteError(TransportFailure.refused(
                    code="remote.canary_supervisor_lost", host=host.name,
                    leg="supervisor_boot", engine=engine,
                    detail=f"status:{status}"))
            break
        if outcome is None:
            raise RemoteError(TransportFailure.refused(
                code="remote.canary_outcome_absent", host=host.name,
                leg="supervisor_boot", engine=engine,
                detail=f"no outcome after {attempts} polls"))
        if outcome.get("status") == "canary_failed":
            raise _canary_failure_error(
                transport, host, engine, run_dir, outcome,
                prompt=str(request["prompt"]))
        with tempfile.TemporaryDirectory(prefix="agentos-canary-") as local:
            local_dir = Path(local)
            try:
                transport.sync_artifacts(host, run_dir, local_dir)
            except RemoteError as exc:
                raise _engine_attributed(exc, engine) from exc
            synced = local_dir / "outcome"
            persisted: dict = {}
            if synced.is_file():
                try:
                    persisted = json.loads(synced.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    persisted = {}
            if (persisted.get("run_id") != run_id
                    or persisted.get("status") != "canary_succeeded"):
                raise RemoteError(TransportFailure.refused(
                    code="remote.canary_artifact_mismatch", host=host.name,
                    leg="artifact_handshake", engine=engine,
                    detail="synced outcome absent, unreadable, or not this "
                           "canary's success record"))
        remote_legs = tuple(str(leg) for leg in outcome.get("legs") or ())
        return CanaryResult(
            host=host.name, engine=engine, run_id=run_id,
            profile_binding=binding,
            legs=("transfer", "containment_establishment", *remote_legs,
                  "artifact_handshake"),
            argv_shape=tuple(str(a) for a in outcome.get("argv_shape") or ()),
            environment_keys=tuple(
                str(k) for k in outcome.get("environment_keys") or ()))
    finally:
        if location is not None:
            _cleanup_launch_canary(transport, host, location, worktree, run_dir, run_id,
                                  outcome, poll_attempts, poll_interval, sleep)
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("supervise", "launch"))
    parser.add_argument("request", type=Path)
    parser.add_argument("--profile")
    parser.add_argument("--contained", action="store_true")
    parser.add_argument("--defer-outcome", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "launch":
        if not args.profile or args.contained or args.defer_outcome:
            parser.error("launch requires the attested profile")
        return launch(args.request, args.profile)
    if args.profile:
        parser.error("only launch applies a profile")
    return supervise(args.request, contained=args.contained,
                     outcome_name="execution-outcome" if args.defer_outcome else "outcome")


if __name__ == "__main__":
    raise SystemExit(main())
