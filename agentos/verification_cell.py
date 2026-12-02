"""Clean-machine verification over an :class:`CandidateBundle`.

The cell is intentionally transport-neutral.  A transport implementation is
the enforcement boundary which places the worker on a separate filesystem and
applies the requested network/write profile.  This module supplies the
fail-closed protocol around that boundary: exact candidate reconstruction,
capability approval, a sealed child environment, outcome classification,
cleanup, and portable Evidence-node payloads.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Mapping, Protocol, Sequence

from .execution_contract import (
    CandidateBundle,
    ProtocolError,
    canonical_json_bytes,
    decode_record,
    domain_digest,
    manifest_for_checkout,
    reconstruct_candidate,
    verify_checkout,
)


VERIFIED = "verified"
REFUSED = "refused"
UNAVAILABLE = "unavailable"
UNRESOLVED_INFRASTRUCTURE = "unresolved-infrastructure"

CAPABILITY_SCHEMA = "verification-capability-manifest.v1"
EVIDENCE_SCHEMA = "verification-cell-evidence.v1"
_CAPABILITY_DOMAIN = "agentos.verification-capability-manifest.v1"
_EVIDENCE_DOMAIN = "agentos.verification-cell-evidence.v1"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SENSITIVE_ENVIRONMENT = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_KEY|PRIVATE_KEY|COOKIE)",
    re.IGNORECASE,
)
_FIXED_ENVIRONMENT = frozenset({
    "HOME", "TMPDIR", "XDG_CACHE_HOME", "AGENTOS_DEPENDENCY_CACHE",
    "__CF_USER_TEXT_ENCODING",
})


class CapabilityManifestError(ValueError):
    """A malformed or non-canonical verification authority manifest."""


class EvidenceValidationError(ValueError):
    """A verification-cell Evidence payload failed its integrity checks."""


class BundleUnavailableError(OSError):
    """The artifact relay could not provide readable candidate bytes."""


class CellDeadlineExceeded(TimeoutError):
    """The cell's own end-to-end deadline elapsed between transport calls."""


@dataclass(frozen=True)
class NetworkProfile:
    """Network confinement a transport must apply to one child."""

    mode: str
    allowed_destinations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "allowed_destinations": list(self.allowed_destinations),
        }


@dataclass(frozen=True)
class CommandRequest:
    """One already-approved command presented to the cell transport."""

    cell_id: str
    argv: tuple[str, ...]
    cwd: Path
    environment: Mapping[str, str]
    scratch_root: Path
    dependency_cache_root: Path
    network_profile: NetworkProfile


@dataclass(frozen=True)
class CommandOutput:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False


class VerificationTransport(Protocol):
    """Enforcement seam implemented by a clean worker transport.

    ``execute`` must confine writes to ``request.scratch_root``, apply the
    network profile, and make ``cleanup`` reap the complete descendant process
    group.  The cell calls cleanup after every path which creates a scratch.
    """

    def fetch_bundle(
        self, candidate: CandidateBundle, timeout_seconds: float | None,
    ) -> bytes:
        ...

    def execute(
        self, request: CommandRequest, timeout_seconds: float | None,
    ) -> CommandOutput:
        ...

    def cleanup(self, cell_id: str) -> None:
        ...


@dataclass(frozen=True)
class VerificationResult:
    outcome: str
    reason: str
    verification_verdict: str | None
    evidence_payload: dict[str, object]

    @property
    def passed(self) -> bool | None:
        if self.verification_verdict is None:
            return None
        return self.verification_verdict == "passed"


@dataclass(frozen=True)
class VerificationCapabilityManifest:
    """Exact argv authority plus a separate destination authority."""

    identity: str
    commands: tuple[tuple[str, ...], ...]
    inherited_environment: tuple[str, ...]
    network_destinations: tuple[str, ...]

    @classmethod
    def create(
        cls, *, commands: Sequence[Sequence[str]],
        inherited_environment: Sequence[str] = (),
        network_destinations: Sequence[str] = (),
    ) -> "VerificationCapabilityManifest":
        body = {
            "schema_version": CAPABILITY_SCHEMA,
            "commands": [list(command) for command in commands],
            "inherited_environment": list(inherited_environment),
            "network_destinations": list(network_destinations),
        }
        return cls.from_dict({
            **body,
            "identity": domain_digest(_CAPABILITY_DOMAIN, body),
        })

    @classmethod
    def decode(
        cls, value: Mapping[str, object] | str | bytes,
    ) -> "VerificationCapabilityManifest":
        raw = value.encode("utf-8") if isinstance(value, str) else value
        if isinstance(raw, bytes):
            try:
                payload = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CapabilityManifestError("capability.invalid_json") from exc
            manifest = cls.from_dict(payload)
            if raw != manifest.canonical_bytes():
                raise CapabilityManifestError("capability.noncanonical_json")
            return manifest
        return cls.from_dict(value)

    @classmethod
    def from_dict(
        cls, value: Mapping[str, object],
    ) -> "VerificationCapabilityManifest":
        required = {
            "schema_version", "identity", "commands",
            "inherited_environment", "network_destinations",
        }
        if not isinstance(value, Mapping) or set(value) != required:
            raise CapabilityManifestError("capability.invalid_fields")
        if value["schema_version"] != CAPABILITY_SCHEMA:
            raise CapabilityManifestError("capability.invalid_schema")
        identity = value["identity"]
        if not isinstance(identity, str) or _DIGEST.fullmatch(identity) is None:
            raise CapabilityManifestError("capability.invalid_identity")
        commands = _decode_commands(value["commands"])
        environment = _decode_environment(value["inherited_environment"])
        destinations = _decode_destinations(value["network_destinations"])
        body = {key: value[key] for key in required if key != "identity"}
        if domain_digest(_CAPABILITY_DOMAIN, body) != identity:
            raise CapabilityManifestError("capability.identity_mismatch")
        return cls(identity, commands, environment, destinations)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": CAPABILITY_SCHEMA,
            "identity": self.identity,
            "commands": [list(command) for command in self.commands],
            "inherited_environment": list(self.inherited_environment),
            "network_destinations": list(self.network_destinations),
        }

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_dict())


def _decode_commands(value: object) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, list) or not value or len(value) > 128:
        raise CapabilityManifestError("capability.invalid_commands")
    commands: list[tuple[str, ...]] = []
    for raw in value:
        if (not isinstance(raw, list) or not raw or len(raw) > 128
                or any(not isinstance(arg, str) or not arg or "\x00" in arg
                       for arg in raw)):
            raise CapabilityManifestError("capability.invalid_argv")
        command = tuple(raw)
        if command in commands:
            raise CapabilityManifestError("capability.duplicate_argv")
        commands.append(command)
    return tuple(commands)


def _decode_environment(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 64:
        raise CapabilityManifestError("capability.invalid_environment")
    if len(set(value)) != len(value):
        raise CapabilityManifestError("capability.duplicate_environment")
    for name in value:
        if (not isinstance(name, str)
                or _ENVIRONMENT_NAME.fullmatch(name) is None
                or name in _FIXED_ENVIRONMENT
                or _SENSITIVE_ENVIRONMENT.search(name)):
            raise CapabilityManifestError("capability.unsafe_environment")
    return tuple(value)


def _decode_destinations(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 64:
        raise CapabilityManifestError("capability.invalid_destinations")
    if len(set(value)) != len(value):
        raise CapabilityManifestError("capability.duplicate_destination")
    for destination in value:
        if (not isinstance(destination, str) or not destination
                or len(destination) > 253 or any(character.isspace()
                                                  for character in destination)
                or "/" in destination or "@" in destination):
            raise CapabilityManifestError("capability.invalid_destination")
    return tuple(value)


class VerificationCell:
    """Run one approved proof in a disposable worker scratch."""

    def __init__(
        self, *, worker_root: Path, worker_image_digest: str,
        transport: VerificationTransport,
        inherited_environment: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if _DIGEST.fullmatch(worker_image_digest) is None:
            raise ValueError("invalid_worker_image_digest")
        self.worker_root = Path(worker_root)
        self.worker_image_digest = worker_image_digest
        self.transport = transport
        self.inherited_environment = dict(
            os.environ if inherited_environment is None
            else inherited_environment)
        self.clock = clock

    def run(
        self, *, candidate: Mapping[str, object] | str | bytes,
        capability_manifest: Mapping[str, object] | str | bytes,
        argv: Sequence[str], requested_destinations: Sequence[str] = (),
        deadline_seconds: float | None = None,
    ) -> VerificationResult:
        """Reconstruct, re-observe, run, clean, and return portable evidence."""
        started = self.clock()
        candidate_record, candidate_identity, refusal = _decode_candidate(candidate)
        try:
            capability = VerificationCapabilityManifest.decode(capability_manifest)
        except (CapabilityManifestError, TypeError, ValueError):
            return self._result(
                REFUSED, "capability_manifest_invalid", None,
                candidate_identity, None, None, [], None)
        command = tuple(argv)
        if command not in capability.commands:
            return self._result(
                REFUSED, "command_not_approved", None, candidate_identity,
                candidate_record, capability, [], None)
        try:
            destinations = _decode_destinations(list(requested_destinations))
        except CapabilityManifestError:
            return self._result(
                REFUSED, "network_destination_invalid", None,
                candidate_identity, candidate_record, capability, [], None)
        if any(item not in capability.network_destinations
               for item in destinations):
            return self._result(
                REFUSED, "network_destination_not_approved", None,
                candidate_identity, candidate_record, capability, [], None)
        if refusal is not None or candidate_record is None:
            return self._result(
                REFUSED, refusal or "candidate_record_invalid", None,
                candidate_identity, candidate_record, capability, [], None)

        self.worker_root.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="verification-cell-",
                                       dir=self.worker_root))
        cell_id = scratch.name
        network = NetworkProfile(
            "destination-scoped" if destinations else "loopback-only",
            destinations,
        )
        observed: dict[str, object] | None = None
        outputs: list[dict[str, object]] = []
        outcome, reason, verdict = VERIFIED, "command_completed", None
        cleanup_error = False
        try:
            outcome, reason, verdict, observed, outputs = self._execute(
                candidate_record, capability, command, network, scratch,
                cell_id, started, deadline_seconds)
        finally:
            try:
                self.transport.cleanup(cell_id)
            except Exception:
                cleanup_error = True
            shutil.rmtree(scratch, ignore_errors=True)
        if cleanup_error:
            outcome, reason, verdict = (
                UNRESOLVED_INFRASTRUCTURE, "cleanup_failed", None)
        return self._result(
            outcome, reason, verdict, candidate_record.identity,
            candidate_record, capability, outputs, observed, network)

    verify = run

    def _execute(
        self, candidate: CandidateBundle,
        capability: VerificationCapabilityManifest,
        argv: tuple[str, ...], network: NetworkProfile, scratch: Path,
        cell_id: str, started: float, deadline_seconds: float | None,
    ) -> tuple[str, str, str | None, dict[str, object] | None,
               list[dict[str, object]]]:
        checkout = scratch / "checkout"
        try:
            artifact = self.transport.fetch_bundle(
                candidate, _remaining(self.clock, started, deadline_seconds))
        except CellDeadlineExceeded:
            return UNRESOLVED_INFRASTRUCTURE, "cell_deadline_exceeded", None, None, []
        except TimeoutError:
            return UNRESOLVED_INFRASTRUCTURE, "artifact_transport_timeout", None, None, []
        except (BundleUnavailableError, FileNotFoundError, PermissionError, OSError):
            return UNAVAILABLE, "candidate_bundle_unavailable", None, None, []
        if not isinstance(artifact, bytes):
            return UNAVAILABLE, "candidate_bundle_unavailable", None, None, []
        try:
            candidate.verify_artifact(artifact)
        except ProtocolError:
            return REFUSED, "candidate_tamper", None, None, []
        bundle_state = _inspect_local_artifact(candidate, artifact, scratch)
        if bundle_state == "unreadable":
            return UNAVAILABLE, "candidate_bundle_unreadable", None, None, []
        if bundle_state == "head-missing":
            return REFUSED, "candidate_tamper", None, None, []
        try:
            reconstruct_candidate(candidate, checkout, artifact_bytes=artifact)
        except ProtocolError:
            return REFUSED, "candidate_tamper", None, None, []
        except (subprocess.SubprocessError, OSError):
            return UNAVAILABLE, "candidate_bundle_unreadable", None, None, []
        try:
            verify_checkout(candidate, checkout)
            observed = _observe_candidate(candidate, checkout)
        except (ProtocolError, subprocess.SubprocessError, OSError):
            return REFUSED, "candidate_tamper", None, None, []

        environment = _child_environment(
            scratch, capability.inherited_environment,
            self.inherited_environment)
        request = CommandRequest(
            cell_id=cell_id, argv=argv, cwd=checkout,
            environment=environment, scratch_root=scratch,
            dependency_cache_root=scratch / "dependency-cache",
            network_profile=network,
        )
        try:
            output = self.transport.execute(
                request, _remaining(self.clock, started, deadline_seconds))
        except CellDeadlineExceeded:
            return (UNRESOLVED_INFRASTRUCTURE, "cell_deadline_exceeded",
                    None, observed, [])
        except TimeoutError:
            return (UNRESOLVED_INFRASTRUCTURE, "command_transport_timeout",
                    None, observed, [])
        except (OSError, subprocess.SubprocessError):
            return (UNRESOLVED_INFRASTRUCTURE, "command_transport_error",
                    None, observed, [])
        if not isinstance(output, CommandOutput):
            return (UNRESOLVED_INFRASTRUCTURE, "invalid_transport_output",
                    None, observed, [])
        portable_output = {
            "argv": list(argv),
            "exit_code": output.exit_code,
            "stdout": output.stdout,
            "stderr": output.stderr,
            "duration_ms": output.duration_ms,
            "timed_out": output.timed_out,
        }
        if output.timed_out:
            return (UNRESOLVED_INFRASTRUCTURE, "command_deadline_exceeded",
                    None, observed, [portable_output])
        verdict = "passed" if output.exit_code == 0 else "failed"
        return VERIFIED, "command_completed", verdict, observed, [portable_output]

    def _result(
        self, outcome: str, reason: str, verdict: str | None,
        candidate_identity: str, candidate: CandidateBundle | None,
        capability: VerificationCapabilityManifest | None,
        outputs: list[dict[str, object]], observed: dict[str, object] | None,
        network: NetworkProfile | None = None,
    ) -> VerificationResult:
        network = network or NetworkProfile("loopback-only")
        candidate_description = _candidate_description(candidate)
        environment = {
            "isolation": "clean-machine",
            "scratch_lifecycle": "deleted-after-cell",
            "allowed_environment": sorted(
                _FIXED_ENVIRONMENT | set(
                    capability.inherited_environment if capability else ())),
            "home": "cell://scratch/home",
            "temporary_directory": "cell://scratch/tmp",
            "write_root": "cell://scratch",
            "dependency_cache": "cell://scratch/dependency-cache",
            "network": network.to_dict(),
        }
        body: dict[str, object] = {
            "schema_version": EVIDENCE_SCHEMA,
            "kind": "verification",
            "outcome": outcome,
            "reason": reason,
            "passed": None if verdict is None else verdict == "passed",
            "verification_verdict": verdict,
            "worker_image_digest": self.worker_image_digest,
            "candidate_bundle_identity": candidate_identity,
            "candidate": candidate_description,
            "capability_manifest_identity": (
                capability.identity if capability else None),
            "environment": environment,
            "observed_candidate": observed,
            "observations": outputs,
        }
        payload = {
            **body,
            "identity": domain_digest(_EVIDENCE_DOMAIN, body),
        }
        validate_evidence_payload(payload)
        return VerificationResult(outcome, reason, verdict, payload)


def _remaining(
    clock: Callable[[], float], started: float, deadline: float | None,
) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - (clock() - started)
    if remaining <= 0:
        raise CellDeadlineExceeded("verification_cell_deadline")
    return remaining


def _decode_candidate(
    value: Mapping[str, object] | str | bytes,
) -> tuple[CandidateBundle | None, str, str | None]:
    claimed = "sha256:" + "0" * 64
    try:
        if isinstance(value, Mapping) and isinstance(value.get("identity"), str):
            claimed = str(value["identity"])
        elif isinstance(value, (str, bytes)):
            parsed = json.loads(value)
            if isinstance(parsed, dict) and isinstance(parsed.get("identity"), str):
                claimed = parsed["identity"]
        record = decode_record(value)
        if not isinstance(record, CandidateBundle):
            return None, claimed, "candidate_record_wrong_type"
        return record, record.identity, None
    except (ProtocolError, TypeError, ValueError, json.JSONDecodeError):
        if _DIGEST.fullmatch(claimed) is None:
            claimed = domain_digest(
                "agentos.unreadable-candidate-reference.v1", {"present": True})
        return None, claimed, "candidate_record_tamper"


def _inspect_local_artifact(
    candidate: CandidateBundle, artifact: bytes, scratch: Path,
) -> str:
    """Separate an unavailable bundle encoding from identity tamper."""
    if candidate.handoff["format"] != "git_bundle":
        return "readable"
    path = scratch / "artifact-inspection.bundle"
    path.write_bytes(artifact)
    try:
        result = subprocess.run(
            ["git", "bundle", "list-heads", str(path)],
            capture_output=True, text=True)
    finally:
        path.unlink(missing_ok=True)
    if result.returncode:
        return "unreadable"
    heads = {line.split()[0] for line in result.stdout.splitlines() if line.split()}
    return "readable" if candidate.head_commit in heads else "head-missing"


def _child_environment(
    scratch: Path, inherited_names: Sequence[str],
    inherited: Mapping[str, str],
) -> dict[str, str]:
    home = scratch / "home"
    temporary = scratch / "tmp"
    cache = scratch / "dependency-cache"
    for path in (home, temporary, cache):
        path.mkdir(parents=True, exist_ok=True)
    environment = {
        name: inherited[name] for name in inherited_names if name in inherited
    }
    environment.update({
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "XDG_CACHE_HOME": str(cache),
        "AGENTOS_DEPENDENCY_CACHE": str(cache),
        # macOS inserts this process-locale variable when it is absent.  Pin it
        # so the observed environment is still exactly cell-authored.
        "__CF_USER_TEXT_ENCODING": "0x0:0:0",
    })
    return environment


def _observe_candidate(
    candidate: CandidateBundle, checkout: Path,
) -> dict[str, object]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(checkout), *args], check=True,
            capture_output=True, text=True).stdout.strip()

    base_present = subprocess.run(
        ["git", "-C", str(checkout), "cat-file", "-e",
         f"{candidate.base_commit}^{{commit}}"], capture_output=True).returncode == 0
    base_ancestor = subprocess.run(
        ["git", "-C", str(checkout), "merge-base", "--is-ancestor",
         candidate.base_commit, candidate.head_commit],
        capture_output=True).returncode == 0
    return {
        "head_commit": git("rev-parse", "HEAD"),
        "tree_identity": git("rev-parse", "HEAD^{tree}"),
        "base_commit": candidate.base_commit,
        "base_present": base_present,
        "base_ancestor": base_ancestor,
        "manifest": manifest_for_checkout(checkout),
        "manifest_identity": domain_digest(
            "agentos.candidate-manifest.v1", manifest_for_checkout(checkout)),
    }


def _candidate_description(
    candidate: CandidateBundle | None,
) -> dict[str, object] | None:
    if candidate is None:
        return None
    return {
        "repository_identity": candidate.repository_identity,
        "base_commit": candidate.base_commit,
        "head_commit": candidate.head_commit,
        "tree_identity": candidate.tree_identity,
        "artifact_digest": candidate.handoff.get("artifact_digest"),
        "manifest_identity": domain_digest(
            "agentos.candidate-manifest.v1", candidate.manifest),
    }


def validate_evidence_payload(payload: Mapping[str, object]) -> bool:
    """Validate portable integrity and verdict semantics for Evidence data."""
    required = {
        "schema_version", "identity", "kind", "outcome", "reason", "passed",
        "verification_verdict", "worker_image_digest",
        "candidate_bundle_identity", "candidate",
        "capability_manifest_identity", "environment", "observed_candidate",
        "observations",
    }
    if not isinstance(payload, Mapping) or set(payload) != required:
        raise EvidenceValidationError("evidence.invalid_fields")
    if payload["schema_version"] != EVIDENCE_SCHEMA or payload["kind"] != "verification":
        raise EvidenceValidationError("evidence.invalid_schema")
    if payload["outcome"] not in {
            VERIFIED, REFUSED, UNAVAILABLE, UNRESOLVED_INFRASTRUCTURE}:
        raise EvidenceValidationError("evidence.invalid_outcome")
    verdict = payload["verification_verdict"]
    if verdict not in (None, "passed", "failed"):
        raise EvidenceValidationError("evidence.invalid_verdict")
    if payload["outcome"] == VERIFIED:
        if verdict is None or payload["passed"] != (verdict == "passed"):
            raise EvidenceValidationError("evidence.missing_verdict")
    elif verdict is not None or payload["passed"] is not None:
        raise EvidenceValidationError("evidence.unexpected_verdict")
    for field in ("identity", "worker_image_digest", "candidate_bundle_identity"):
        if not isinstance(payload[field], str) or _DIGEST.fullmatch(payload[field]) is None:
            raise EvidenceValidationError(f"evidence.invalid_{field}")
    capability = payload["capability_manifest_identity"]
    if capability is not None and (
            not isinstance(capability, str) or _DIGEST.fullmatch(capability) is None):
        raise EvidenceValidationError("evidence.invalid_capability_identity")
    body = dict(payload)
    claimed = body.pop("identity")
    if domain_digest(_EVIDENCE_DOMAIN, body) != claimed:
        raise EvidenceValidationError("evidence.identity_mismatch")
    canonical_json_bytes(payload)
    return True


__all__ = [
    "BundleUnavailableError", "CapabilityManifestError", "CellDeadlineExceeded",
    "CommandOutput",
    "CommandRequest", "EvidenceValidationError", "NetworkProfile", "REFUSED",
    "UNAVAILABLE", "UNRESOLVED_INFRASTRUCTURE", "VERIFIED",
    "VerificationCapabilityManifest", "VerificationCell", "VerificationResult",
    "VerificationTransport", "validate_evidence_payload",
]
