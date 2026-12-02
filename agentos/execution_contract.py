"""Pure, closed wire records for handing one approved Mission to a worker.

The module deliberately has no runner, transport, placement, or authority
compiler dependencies.  It validates and identifies facts which those systems
may exchange; recording a :class:`LaunchIntent` does not perform a launch.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Mapping


class ProtocolError(ValueError):
    """A fail-closed execution-contract decoding error."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


MAX_RECORD_BYTES = 1_000_000
MAX_IDENTIFIER = 200
MAX_SUBJECT = 240
MAX_MANIFEST_ENTRIES = 10_000
MAX_MANIFEST_PATH = 500
MAX_SYMLINK_TARGET = 1_000
MAX_ARTIFACT_BYTES = 2_000_000_000
MAX_AUTHORITY_BYTES = 200_000
MAX_INPUT_ARTIFACTS = 256
MAX_CAPABILITIES = 64
MAX_DESTINATIONS = 64
MAX_OBLIGATIONS = 256
MAX_OBLIGATION_STATEMENT = 1000

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_GIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*\Z")
_FORBIDDEN_KEYS = {
    "credential", "credentials", "credential_value", "secret", "secrets",
    "secret_value", "environment", "ambient_environment", "env", "prompt",
    "prompt_body", "log", "logs", "raw_log", "raw_logs", "raw_log_body",
}


def canonical_json_bytes(value: object) -> bytes:
    """Return the single v1 UTF-8 JSON encoding, rejecting non-JSON values."""
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError("invalid_json_value") from exc


def canonical_json(value: object) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def domain_digest(domain: str, value: object) -> str:
    material = domain.encode("ascii") + b"\x00" + canonical_json_bytes(value)
    return "sha256:" + hashlib.sha256(material).hexdigest()


def bytes_digest(domain: str, value: bytes) -> str:
    return "sha256:" + hashlib.sha256(
        domain.encode("ascii") + b"\x00" + value).hexdigest()


def _object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate_json_field")
        result[key] = value
    return result


def decode_json(data: str | bytes) -> dict[str, object]:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if len(raw) > MAX_RECORD_BYTES:
        raise ProtocolError("record_too_large")
    try:
        value = json.loads(raw, object_pairs_hook=_object_pairs,
                           parse_constant=lambda _v: (_ for _ in ()).throw(
                               ProtocolError("invalid_json_value")))
    except ProtocolError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("invalid_json") from exc
    if not isinstance(value, dict):
        raise ProtocolError("record_not_object")
    return value


def _closed(value: object, fields: set[str], where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProtocolError(f"{where}.not_object")
    missing = fields - set(value)
    unknown = set(value) - fields
    if missing:
        raise ProtocolError(f"{where}.missing_field:{sorted(missing)[0]}")
    if unknown:
        raise ProtocolError(f"{where}.unknown_field:{sorted(unknown)[0]}")
    return value


def _identifier(value: object, where: str, *, maximum: int = MAX_IDENTIFIER) -> str:
    if (not isinstance(value, str) or len(value) > maximum
            or _IDENTIFIER.fullmatch(value) is None):
        raise ProtocolError(f"{where}.invalid_identifier")
    return value


def _text(value: object, where: str, maximum: int) -> str:
    if (not isinstance(value, str) or not value or len(value) > maximum
            or "\x00" in value):
        raise ProtocolError(f"{where}.invalid_text")
    return value


def _digest(value: object, where: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ProtocolError(f"{where}.invalid_digest")
    return value


def _git_id(value: object, where: str) -> str:
    if not isinstance(value, str) or _GIT_ID.fullmatch(value) is None:
        raise ProtocolError(f"{where}.invalid_git_identity")
    return value


def _uint(value: object, where: str, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or value < 0 or value > maximum:
        raise ProtocolError(f"{where}.invalid_unsigned_integer")
    return value


def _optional_digest(value: object, where: str) -> str | None:
    if value is None:
        return None
    return _digest(value, where)


def _safe_path(value: object, where: str) -> str:
    path = _text(value, where, MAX_MANIFEST_PATH)
    pure = PurePosixPath(path)
    if (pure.is_absolute() or path.startswith("~") or "\\" in path
            or pure.as_posix() != path
            or any(part in ("", ".", "..") for part in pure.parts)):
        raise ProtocolError(f"{where}.unsafe_path")
    return path


def _git_branch(value: object, where: str) -> str:
    branch = _identifier(value, where)
    if (branch.startswith(("-", ".", "/"))
            or branch.endswith((".", "/", ".lock"))
            or ".." in branch or "//" in branch or "@{" in branch):
        raise ProtocolError(f"{where}.invalid_git_branch")
    return branch


def _bounded_json(value: object, where: str) -> None:
    if len(canonical_json_bytes(value)) > MAX_AUTHORITY_BYTES:
        raise ProtocolError(f"{where}.too_large")
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, child in current.items():
                if not isinstance(key, str) or not key or len(key) > 100:
                    raise ProtocolError(f"{where}.invalid_field")
                if key.lower() in _FORBIDDEN_KEYS:
                    raise ProtocolError(f"{where}.forbidden_field:{key}")
                stack.append(child)
        elif isinstance(current, list):
            if len(current) > MAX_MANIFEST_ENTRIES:
                raise ProtocolError(f"{where}.too_many_values")
            stack.extend(current)
        elif current is None or type(current) in (bool, int, float):
            canonical_json_bytes(current)
        elif isinstance(current, str):
            if len(current) > 10_000 or "\x00" in current:
                raise ProtocolError(f"{where}.invalid_text")
        else:
            raise ProtocolError(f"{where}.invalid_json_value")


def authority_digest(payload: object) -> str:
    _bounded_json(payload, "authority.payload")
    return domain_digest("agentos.authority-envelope.v1", payload)


def approved_mission_identity(mission: Mapping[str, object]) -> str:
    body = dict(mission)
    body.pop("identity", None)
    return domain_digest("agentos.approved-mission.v1", body)


class _Record:
    SCHEMA: ClassVar[str]
    DOMAIN: ClassVar[str]
    FIELDS: ClassVar[set[str]]

    def __init__(self, payload: Mapping[str, object]) -> None:
        self._payload = dict(payload)

    @property
    def identity(self) -> str:
        return str(self._payload["identity"])

    @property
    def digest(self) -> str:
        """Alias used by callers which name content identities digests."""
        return self.identity

    def __getattr__(self, name: str) -> Any:
        try:
            return self._payload[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def to_dict(self) -> dict[str, object]:
        # A JSON round trip is an inexpensive defensive deep copy.
        return json.loads(canonical_json(self._payload))

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self._payload)

    def canonical_json(self) -> str:
        return self.canonical_bytes().decode("utf-8")

    @classmethod
    def from_json(cls, data: str | bytes) -> "_Record":
        raw = data.encode("utf-8") if isinstance(data, str) else data
        record = cls.from_dict(decode_json(raw))
        if raw != record.canonical_bytes():
            raise ProtocolError(f"{cls.SCHEMA}.noncanonical_json")
        return record

    @classmethod
    def _finish(cls, body: dict[str, object]) -> "_Record":
        payload = dict(body)
        payload["identity"] = domain_digest(cls.DOMAIN, body)
        return cls.from_dict(payload)

    @classmethod
    def _start(cls, value: Mapping[str, object]) -> dict[str, object]:
        payload = _closed(dict(value), cls.FIELDS, cls.SCHEMA)
        if payload["schema_version"] != cls.SCHEMA:
            raise ProtocolError(f"{cls.SCHEMA}.unsupported_schema_version")
        _digest(payload["identity"], f"{cls.SCHEMA}.identity")
        body = dict(payload)
        claimed = body.pop("identity")
        if domain_digest(cls.DOMAIN, body) != claimed:
            raise ProtocolError(f"{cls.SCHEMA}.identity_mismatch")
        return payload


_PLATFORM_FIELDS = {"os", "architecture", "minimum_version", "capabilities"}
_PLACEMENT_FIELDS = {"kind", "target_id", "region"}
_NETWORK_FIELDS = {"network_enabled", "allowed_destinations"}
_LIMIT_FIELDS = {"cpu_millis", "memory_bytes", "disk_bytes", "network_egress_bytes"}
_MISSION_FIELDS = {"id", "revision_digest", "approval_digest", "platform_requirement", "identity"}


def _platform(value: object) -> dict[str, object]:
    result = _closed(value, _PLATFORM_FIELDS, "platform_requirement")
    _identifier(result["os"], "platform_requirement.os", maximum=40)
    _identifier(result["architecture"], "platform_requirement.architecture", maximum=40)
    if result["minimum_version"] is not None:
        _text(result["minimum_version"], "platform_requirement.minimum_version", 40)
    caps = result["capabilities"]
    if not isinstance(caps, list) or len(caps) > MAX_CAPABILITIES:
        raise ProtocolError("platform_requirement.invalid_capabilities")
    if len(set(caps)) != len(caps):
        raise ProtocolError("platform_requirement.duplicate_capability")
    for cap in caps:
        _identifier(cap, "platform_requirement.capability", maximum=80)
    return result


def _placement(value: object, where: str = "dispatch_placement") -> dict[str, object]:
    result = _closed(value, _PLACEMENT_FIELDS, where)
    if result["kind"] not in ("local", "ssh", "machine"):
        raise ProtocolError(f"{where}.invalid_kind")
    _identifier(result["target_id"], f"{where}.target_id")
    if result["region"] is not None:
        _identifier(result["region"], f"{where}.region", maximum=80)
    return result


def _network(value: object) -> dict[str, object]:
    result = _closed(value, _NETWORK_FIELDS, "network_profile")
    if type(result["network_enabled"]) is not bool:
        raise ProtocolError("network_profile.invalid_enabled")
    destinations = result["allowed_destinations"]
    if not isinstance(destinations, list) or len(destinations) > MAX_DESTINATIONS:
        raise ProtocolError("network_profile.invalid_destinations")
    if not result["network_enabled"] and destinations:
        raise ProtocolError("network_profile.destinations_without_network")
    if len(set(destinations)) != len(destinations):
        raise ProtocolError("network_profile.duplicate_destination")
    for item in destinations:
        _text(item, "network_profile.destination", 253)
    return result


def _limits(value: object) -> dict[str, object]:
    result = _closed(value, _LIMIT_FIELDS, "resource_limits")
    for key in _LIMIT_FIELDS:
        _uint(result[key], f"resource_limits.{key}")
    return result


class JobEnvelope(_Record):
    SCHEMA = "job-envelope.v1"
    DOMAIN = "agentos.job-envelope.v1"
    FIELDS = {
        "schema_version", "identity", "tenant_id", "workspace_id",
        "repository_identity", "base_snapshot", "approved_mission", "run_id",
        "job_id", "attempt_id", "engine_id", "role_id", "dispatch_placement",
        "image_digest", "network_profile", "deadline", "recovery_epoch",
        "authority", "resource_limits", "prompt_digest", "input_artifact_digests",
        "idempotency_key",
    }

    @classmethod
    def create(cls, **values: object) -> "JobEnvelope":
        mission = dict(values.pop("approved_mission"))  # type: ignore[arg-type]
        mission.setdefault("identity", approved_mission_identity(mission))
        authority = dict(values.pop("authority"))  # type: ignore[arg-type]
        authority.setdefault("digest", authority_digest(authority.get("payload")))
        return cls._finish({"schema_version": cls.SCHEMA,
                            "approved_mission": mission, "authority": authority,
                            **values})  # type: ignore[return-value]

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "JobEnvelope":
        payload = cls._start(value)
        for key in ("tenant_id", "workspace_id", "repository_identity", "run_id",
                    "job_id", "attempt_id", "engine_id", "role_id", "idempotency_key"):
            _identifier(payload[key], f"{cls.SCHEMA}.{key}")
        _git_id(payload["base_snapshot"], f"{cls.SCHEMA}.base_snapshot")
        _placement(payload["dispatch_placement"])
        _digest(payload["image_digest"], f"{cls.SCHEMA}.image_digest")
        _network(payload["network_profile"])
        _text(payload["deadline"], f"{cls.SCHEMA}.deadline", 40)
        _uint(payload["recovery_epoch"], f"{cls.SCHEMA}.recovery_epoch")
        _limits(payload["resource_limits"])
        _digest(payload["prompt_digest"], f"{cls.SCHEMA}.prompt_digest")
        inputs = payload["input_artifact_digests"]
        if (not isinstance(inputs, list) or len(inputs) > MAX_INPUT_ARTIFACTS
                or len(set(inputs)) != len(inputs)):
            raise ProtocolError(f"{cls.SCHEMA}.invalid_input_artifacts")
        for item in inputs:
            _digest(item, f"{cls.SCHEMA}.input_artifact_digest")
        mission = _closed(payload["approved_mission"], _MISSION_FIELDS,
                          "approved_mission")
        _identifier(mission["id"], "approved_mission.id")
        _digest(mission["revision_digest"], "approved_mission.revision_digest")
        _digest(mission["approval_digest"], "approved_mission.approval_digest")
        _platform(mission["platform_requirement"])
        _digest(mission["identity"], "approved_mission.identity")
        if approved_mission_identity(mission) != mission["identity"]:
            raise ProtocolError("approved_mission.identity_mismatch")
        authority = _closed(payload["authority"], {"payload", "digest"}, "authority")
        _digest(authority["digest"], "authority.digest")
        if authority_digest(authority["payload"]) != authority["digest"]:
            raise ProtocolError("authority.digest_mismatch")
        return cls(payload)


class LaunchIntent(_Record):
    SCHEMA = "launch-intent.v1"
    DOMAIN = "agentos.launch-intent.v1"
    FIELDS = {
        "schema_version", "identity", "job_envelope_identity", "target_placement",
        "job_id", "attempt_id", "image_digest", "resource_class",
        "creation_status", "created_at",
    }

    @classmethod
    def create(cls, *, job_envelope: JobEnvelope | None = None,
               **values: object) -> "LaunchIntent":
        if job_envelope is not None:
            values.setdefault("job_envelope_identity", job_envelope.identity)
            values.setdefault("target_placement", job_envelope.dispatch_placement)
            values.setdefault("job_id", job_envelope.job_id)
            values.setdefault("attempt_id", job_envelope.attempt_id)
            values.setdefault("image_digest", job_envelope.image_digest)
        return cls._finish({"schema_version": cls.SCHEMA, **values})  # type: ignore[return-value]

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "LaunchIntent":
        payload = cls._start(value)
        _digest(payload["job_envelope_identity"], "launch.job_envelope_identity")
        _placement(payload["target_placement"], "target_placement")
        _identifier(payload["job_id"], "launch.job_id")
        _identifier(payload["attempt_id"], "launch.attempt_id")
        _digest(payload["image_digest"], "launch.image_digest")
        _identifier(payload["resource_class"], "launch.resource_class", maximum=80)
        if payload["creation_status"] not in (
                "not_started", "pending", "created", "failed", "cancelled"):
            raise ProtocolError("launch.invalid_creation_status")
        _text(payload["created_at"], "launch.created_at", 40)
        return cls(payload)

    def verify_job(self, job: JobEnvelope) -> None:
        checks = (
            self.job_envelope_identity == job.identity,
            self.target_placement == job.dispatch_placement,
            self.job_id == job.job_id,
            self.attempt_id == job.attempt_id,
            self.image_digest == job.image_digest,
        )
        if not all(checks):
            raise ProtocolError("launch.job_identity_disagreement")


_MANIFEST_FIELDS = {"path", "mode", "content_digest", "symlink_target"}
_LOCAL_HANDOFF_FIELDS = {"kind", "artifact_digest", "artifact_size", "format"}
_SSH_HANDOFF_FIELDS = {"kind", "base_commit", "branch", "head_commit"}


def file_content_digest(value: bytes) -> str:
    return bytes_digest("agentos.candidate-file.v1", value)


def artifact_digest(value: bytes) -> str:
    return bytes_digest("agentos.candidate-artifact.v1", value)


def _manifest(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list) or len(value) > MAX_MANIFEST_ENTRIES:
        raise ProtocolError("candidate.invalid_manifest")
    seen: set[str] = set()
    last = ""
    for index, raw in enumerate(value):
        item = _closed(raw, _MANIFEST_FIELDS, f"manifest[{index}]")
        path = _safe_path(item["path"], f"manifest[{index}].path")
        if path in seen:
            raise ProtocolError("candidate.duplicate_manifest_path")
        if last and path < last:
            raise ProtocolError("candidate.manifest_not_canonical")
        seen.add(path)
        last = path
        if item["mode"] not in ("100644", "100755", "120000"):
            raise ProtocolError(f"manifest[{index}].invalid_mode")
        _digest(item["content_digest"], f"manifest[{index}].content_digest")
        target = item["symlink_target"]
        if item["mode"] == "120000":
            _text(target, f"manifest[{index}].symlink_target", MAX_SYMLINK_TARGET)
        elif target is not None:
            raise ProtocolError(f"manifest[{index}].unexpected_symlink_target")
    return value


class CandidateBundle(_Record):
    SCHEMA = "candidate-bundle.v1"
    DOMAIN = "agentos.candidate-bundle.v1"
    FIELDS = {
        "schema_version", "identity", "repository_identity", "base_commit",
        "head_commit", "tree_identity", "handoff", "manifest", "commit_subject",
    }

    @classmethod
    def create_local(cls, *, artifact_bytes: bytes, artifact_format: str = "git_bundle",
                     **values: object) -> "CandidateBundle":
        if len(artifact_bytes) > MAX_ARTIFACT_BYTES:
            raise ProtocolError("candidate.artifact_too_large")
        handoff = {"kind": "local", "artifact_digest": artifact_digest(artifact_bytes),
                   "artifact_size": len(artifact_bytes), "format": artifact_format}
        return cls._finish({"schema_version": cls.SCHEMA, "handoff": handoff,
                            **values})  # type: ignore[return-value]

    @classmethod
    def create_ssh(cls, *, base_commit: str, branch: str, head_commit: str,
                   **values: object) -> "CandidateBundle":
        handoff = {"kind": "ssh_exact_head", "base_commit": base_commit,
                   "branch": branch, "head_commit": head_commit}
        return cls._finish({"schema_version": cls.SCHEMA, "base_commit": base_commit,
                            "head_commit": head_commit, "handoff": handoff,
                            **values})  # type: ignore[return-value]

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "CandidateBundle":
        payload = cls._start(value)
        _identifier(payload["repository_identity"], "candidate.repository_identity")
        _git_id(payload["base_commit"], "candidate.base_commit")
        _git_id(payload["head_commit"], "candidate.head_commit")
        _git_id(payload["tree_identity"], "candidate.tree_identity")
        _text(payload["commit_subject"], "candidate.commit_subject", MAX_SUBJECT)
        if "\n" in str(payload["commit_subject"]) or "\r" in str(payload["commit_subject"]):
            raise ProtocolError("candidate.invalid_commit_subject")
        _manifest(payload["manifest"])
        handoff = payload["handoff"]
        if not isinstance(handoff, dict):
            raise ProtocolError("candidate.handoff.not_object")
        if handoff.get("kind") == "local":
            local = _closed(handoff, _LOCAL_HANDOFF_FIELDS, "candidate.handoff")
            _digest(local["artifact_digest"], "candidate.handoff.artifact_digest")
            _uint(local["artifact_size"], "candidate.handoff.artifact_size",
                  MAX_ARTIFACT_BYTES)
            if local["format"] not in ("git_bundle", "archive"):
                raise ProtocolError("candidate.handoff.invalid_format")
        elif handoff.get("kind") == "ssh_exact_head":
            ssh = _closed(handoff, _SSH_HANDOFF_FIELDS, "candidate.handoff")
            _git_id(ssh["base_commit"], "candidate.handoff.base_commit")
            _git_branch(ssh["branch"], "candidate.handoff.branch")
            _git_id(ssh["head_commit"], "candidate.handoff.head_commit")
            if (ssh["base_commit"] != payload["base_commit"]
                    or ssh["head_commit"] != payload["head_commit"]):
                raise ProtocolError("candidate.handoff.git_identity_disagreement")
        else:
            raise ProtocolError("candidate.handoff.invalid_kind")
        return cls(payload)

    def verify_artifact(self, artifact_bytes: bytes) -> None:
        if self.handoff["kind"] != "local":
            raise ProtocolError("candidate.artifact_not_local")
        if (len(artifact_bytes) != self.handoff["artifact_size"]
                or artifact_digest(artifact_bytes) != self.handoff["artifact_digest"]):
            raise ProtocolError("candidate.artifact_identity_mismatch")


_OBSERVED_LIMIT_FIELDS = {
    "cpu_millis", "memory_peak_bytes", "disk_peak_bytes",
    "network_egress_bytes", "wall_time_ms",
}
_COST_FIELDS = {"currency", "amount_micros"}
_RESULT_FIELDS = {"kind", "reason"}
_CLEANUP_FIELDS = {"status", "detail_digest"}


class ExecutionReceipt(_Record):
    SCHEMA = "execution-receipt.v1"
    DOMAIN = "agentos.execution-receipt.v1"
    FIELDS = {
        "schema_version", "identity", "job_envelope_identity",
        "launch_intent_identity", "candidate_bundle_identity", "worker_image_digest",
        "input_identities", "output_identities", "placement", "attempt_id",
        "authority_digest", "fencing_value", "observed_limits", "observed_cost",
        "terminal_result", "cancellation_fence", "cleanup_status", "finished_at",
    }

    @classmethod
    def create(cls, *, job_envelope: JobEnvelope | None = None,
               launch_intent: LaunchIntent | None = None,
               candidate_bundle: CandidateBundle | None = None,
               **values: object) -> "ExecutionReceipt":
        if job_envelope is not None:
            values.setdefault("job_envelope_identity", job_envelope.identity)
            values.setdefault("worker_image_digest", job_envelope.image_digest)
            values.setdefault("input_identities", job_envelope.input_artifact_digests)
            values.setdefault("placement", job_envelope.dispatch_placement)
            values.setdefault("attempt_id", job_envelope.attempt_id)
            values.setdefault("authority_digest", job_envelope.authority["digest"])
        if launch_intent is not None:
            values.setdefault("launch_intent_identity", launch_intent.identity)
        if candidate_bundle is not None:
            values.setdefault("candidate_bundle_identity", candidate_bundle.identity)
            values.setdefault("output_identities", [candidate_bundle.identity])
        else:
            values.setdefault("candidate_bundle_identity", None)
        return cls._finish({"schema_version": cls.SCHEMA, **values})  # type: ignore[return-value]

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "ExecutionReceipt":
        payload = cls._start(value)
        for key in ("job_envelope_identity", "launch_intent_identity",
                    "worker_image_digest", "authority_digest"):
            _digest(payload[key], f"receipt.{key}")
        _optional_digest(payload["candidate_bundle_identity"],
                         "receipt.candidate_bundle_identity")
        for name in ("input_identities", "output_identities"):
            identities = payload[name]
            if (not isinstance(identities, list) or len(identities) > MAX_INPUT_ARTIFACTS
                    or len(set(identities)) != len(identities)):
                raise ProtocolError(f"receipt.invalid_{name}")
            for item in identities:
                _digest(item, f"receipt.{name}")
        _placement(payload["placement"], "receipt.placement")
        _identifier(payload["attempt_id"], "receipt.attempt_id")
        _uint(payload["fencing_value"], "receipt.fencing_value")
        if payload["cancellation_fence"] is not None:
            _uint(payload["cancellation_fence"], "receipt.cancellation_fence")
        observed = _closed(payload["observed_limits"], _OBSERVED_LIMIT_FIELDS,
                           "receipt.observed_limits")
        for key in _OBSERVED_LIMIT_FIELDS:
            _uint(observed[key], f"receipt.observed_limits.{key}")
        cost = _closed(payload["observed_cost"], _COST_FIELDS,
                       "receipt.observed_cost")
        _identifier(cost["currency"], "receipt.observed_cost.currency", maximum=8)
        _uint(cost["amount_micros"], "receipt.observed_cost.amount_micros")
        result = _closed(payload["terminal_result"], _RESULT_FIELDS,
                         "receipt.terminal_result")
        kinds = {"succeeded", "candidate_failed", "cancelled",
                 "infrastructure_failed", "unresolved"}
        if result["kind"] not in kinds:
            raise ProtocolError("receipt.invalid_terminal_result")
        if result["reason"] is not None:
            _identifier(result["reason"], "receipt.terminal_result.reason", maximum=100)
        expiry = {"deadline_expired", "lease_expired", "transport_expired"}
        if result["reason"] in expiry and result["kind"] not in (
                "infrastructure_failed", "unresolved"):
            raise ProtocolError("receipt.expiry_is_not_infrastructure")
        if result["kind"] == "succeeded" and payload["candidate_bundle_identity"] is None:
            raise ProtocolError("receipt.success_without_candidate")
        cleanup = _closed(payload["cleanup_status"], _CLEANUP_FIELDS,
                          "receipt.cleanup_status")
        if cleanup["status"] not in ("complete", "partial", "failed", "not_required"):
            raise ProtocolError("receipt.invalid_cleanup_status")
        _optional_digest(cleanup["detail_digest"], "receipt.cleanup_status.detail_digest")
        _text(payload["finished_at"], "receipt.finished_at", 40)
        return cls(payload)

    def verify_links(self, job: JobEnvelope, launch: LaunchIntent,
                     candidate: CandidateBundle | None) -> None:
        launch.verify_job(job)
        candidate_identity = candidate.identity if candidate is not None else None
        candidate_output_bound = (candidate is None
                                  or candidate.identity in self.output_identities)
        checks = (
            self.job_envelope_identity == job.identity,
            self.launch_intent_identity == launch.identity,
            self.candidate_bundle_identity == candidate_identity,
            self.worker_image_digest == job.image_digest,
            self.input_identities == job.input_artifact_digests,
            candidate_output_bound,
            self.placement == job.dispatch_placement,
            self.attempt_id == job.attempt_id,
            self.authority_digest == job.authority["digest"],
        )
        if not all(checks):
            raise ProtocolError("receipt.linked_identity_disagreement")


_OBLIGATION_FIELDS = {"id", "digest", "statement", "mechanically_testable",
                      "scopes"}
_OBLIGATION_STATES = frozenset({"satisfied", "violated", "unknown"})
_OBLIGATION_BLOCK_SCHEMA = "active-obligation-block.v1"
_OBLIGATION_BLOCK_DOMAIN = "agentos.active-obligation-block.v1"
_MISSION_OBLIGATION_SCHEMA = "mission-obligations.v1"
_MISSION_OBLIGATION_FIELDS = {
    "id", "source_text", "source_digest", "source_class", "scope",
    "enforcement_class", "required_evidence_shape", "status",
    "structured_reference", "override_rationale",
}
_EXECUTION_OBLIGATION_SCOPES = frozenset({
    "outcome", "included", "excluded", "authority", "repository",
})
_OBLIGATION_BLOCK_START = "ACTIVE OBLIGATION BLOCK"
_OBLIGATION_BLOCK_END = "END OBLIGATION BLOCK"


def _obligations(value: object, where: str) -> list[dict[str, object]]:
    if not isinstance(value, list) or len(value) > MAX_OBLIGATIONS:
        raise ProtocolError(f"{where}.invalid_obligations")
    seen_ids: set[str] = set()
    seen_digests: set[str] = set()
    for index, raw in enumerate(value):
        entry = _closed(raw, _OBLIGATION_FIELDS, f"{where}[{index}]")
        _identifier(entry["id"], f"{where}[{index}].id")
        _digest(entry["digest"], f"{where}[{index}].digest")
        _text(entry["statement"], f"{where}[{index}].statement",
              MAX_OBLIGATION_STATEMENT)
        if type(entry["mechanically_testable"]) is not bool:
            raise ProtocolError(f"{where}[{index}].invalid_mechanical")
        scopes = entry["scopes"]
        if not isinstance(scopes, list) or len(scopes) > MAX_CAPABILITIES:
            raise ProtocolError(f"{where}[{index}].invalid_scopes")
        if len(set(scopes)) != len(scopes):
            raise ProtocolError(f"{where}[{index}].duplicate_scope")
        for scope in scopes:
            _identifier(scope, f"{where}[{index}].scope")
        if entry["id"] in seen_ids:
            raise ProtocolError(f"{where}.duplicate_obligation_id")
        if entry["digest"] in seen_digests:
            raise ProtocolError(f"{where}.duplicate_obligation_digest")
        seen_ids.add(entry["id"])
        seen_digests.add(entry["digest"])
    return value


class ObligationContract(_Record):
    """The approved obligation contract for one execution scope.

    Delivered by the obligation-contract authority; consumed here as a
    closed, digest-bound record. It binds a set of obligations to a
    ``mission_scope``, the ``goal_digest`` it governs, and an optional
    ``dependency_digest`` naming the dependencies in force. Recording or
    reading this contract never launches, completes, or cancels a run.
    """

    SCHEMA = "obligation-contract.v1"
    DOMAIN = "agentos.obligation-contract.v1"
    FIELDS = {
        "schema_version", "identity", "mission_scope", "goal_digest",
        "dependency_digest", "obligations",
    }

    @classmethod
    def create(cls, *, mission_scope: str, goal_digest: str,
               obligations: list[dict[str, object]],
               dependency_digest: str | None = None) -> "ObligationContract":
        return cls._finish({
            "schema_version": cls.SCHEMA, "mission_scope": mission_scope,
            "goal_digest": goal_digest, "dependency_digest": dependency_digest,
            "obligations": obligations,
        })

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "ObligationContract":
        payload = cls._start(value)
        _identifier(payload["mission_scope"], "contract.mission_scope")
        _digest(payload["goal_digest"], "contract.goal_digest")
        _optional_digest(payload["dependency_digest"],
                         "contract.dependency_digest")
        _obligations(payload["obligations"], "contract.obligations")
        return cls(payload)

    def active_obligations(self, scope: str | None = None) -> list[dict[str, object]]:
        """Obligations active for ``scope`` (default: this contract's scope)."""
        target = self.mission_scope if scope is None else str(scope)
        active = [ob for ob in self.obligations
                  if target in ob["scopes"]]
        active.sort(key=lambda item: str(item["id"]))
        return active


def execution_obligation_contract(
    mission_contract: Mapping[str, object], *, goal_digest: str,
    dependency_digest: str | None = None,
) -> ObligationContract:
    """Adapt the approved ``mission-obligations.v1`` authority for execution.

    The Mission contract remains the sole authority.  This function only
    projects its execution-active entries into the closed wire shape used at
    the launch seam.  An obligation's projection digest covers the complete
    approved entry, so revising one entry invalidates only that entry's prior
    checkpoint status.
    """
    if (not isinstance(mission_contract, Mapping)
            or set(mission_contract) != {"version", "obligations", "digest"}
            or mission_contract.get("version") != _MISSION_OBLIGATION_SCHEMA):
        raise ProtocolError("mission-obligations.invalid_contract")
    raw_obligations = mission_contract.get("obligations")
    if not isinstance(raw_obligations, list):
        raise ProtocolError("mission-obligations.invalid_obligations")
    bound = {"version": _MISSION_OBLIGATION_SCHEMA,
             "obligations": raw_obligations}
    approved_digest = "sha256:" + hashlib.sha256(
        canonical_json_bytes(bound)).hexdigest()
    if mission_contract.get("digest") != approved_digest:
        raise ProtocolError("mission-obligations.digest_mismatch")

    projected: list[dict[str, object]] = []
    for index, raw in enumerate(raw_obligations):
        if not isinstance(raw, Mapping) or set(raw) != _MISSION_OBLIGATION_FIELDS:
            raise ProtocolError(
                f"mission-obligations.obligations[{index}].invalid_fields")
        if raw.get("scope") not in _EXECUTION_OBLIGATION_SCOPES:
            continue
        source_text = raw.get("source_text")
        if not isinstance(source_text, str):
            raise ProtocolError(
                f"mission-obligations.obligations[{index}].invalid_source_text")
        # The approved Mission schema permits longer source prose.  The
        # execution projection is deliberately bounded without changing the
        # digest of the complete approved entry.
        statement = source_text[:MAX_OBLIGATION_STATEMENT]
        projected.append({
            "id": raw.get("id"),
            "digest": "sha256:" + hashlib.sha256(
                canonical_json_bytes(dict(raw))).hexdigest(),
            "statement": statement,
            "mechanically_testable": raw.get("enforcement_class") in (
                "mechanical", "verification"),
            "scopes": ["execution"],
        })
    if len(projected) > MAX_OBLIGATIONS:
        raise ProtocolError("mission-obligations.too_many_execution_obligations")
    return ObligationContract.create(
        mission_scope="execution", goal_digest=goal_digest,
        dependency_digest=dependency_digest, obligations=projected)


class ObligationStatus(_Record):
    """One obligation result observed at an execution checkpoint.

    A result is bound to the five execution inputs — the candidate head, the
    base commit, the goal digest, the dependency digest, and the obligation
    digest it refers to. Recording one never completes or cancels the run:
    the hard boundaries and owner recovery authority remain the only
    terminal authorities.
    """

    SCHEMA = "obligation-status.v1"
    DOMAIN = "agentos.obligation-status.v1"
    FIELDS = {
        "schema_version", "identity", "obligation_digest", "status",
        "mechanical", "candidate_head", "base_commit", "goal_digest",
        "dependency_digest", "evidence_id",
    }

    @classmethod
    def create(cls, *, obligation_digest: str, status: str, mechanical: bool,
               candidate_head: str, base_commit: str, goal_digest: str,
               dependency_digest: str | None = None,
               evidence_id: str | None = None) -> "ObligationStatus":
        return cls._finish({
            "schema_version": cls.SCHEMA,
            "obligation_digest": obligation_digest, "status": status,
            "mechanical": mechanical, "candidate_head": candidate_head,
            "base_commit": base_commit, "goal_digest": goal_digest,
            "dependency_digest": dependency_digest, "evidence_id": evidence_id,
        })

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "ObligationStatus":
        payload = cls._start(value)
        _digest(payload["obligation_digest"],
                "obligation-status.obligation_digest")
        if payload["status"] not in _OBLIGATION_STATES:
            raise ProtocolError("obligation-status.invalid_status")
        if type(payload["mechanical"]) is not bool:
            raise ProtocolError("obligation-status.invalid_mechanical")
        _git_id(payload["candidate_head"], "obligation-status.candidate_head")
        _git_id(payload["base_commit"], "obligation-status.base_commit")
        _digest(payload["goal_digest"], "obligation-status.goal_digest")
        _optional_digest(payload["dependency_digest"],
                         "obligation-status.dependency_digest")
        evidence_id = payload["evidence_id"]
        if evidence_id is not None:
            _identifier(evidence_id, "obligation-status.evidence_id")
        if payload["status"] in ("satisfied", "violated") and evidence_id is None:
            raise ProtocolError("obligation-status.missing_evidence")
        if payload["status"] == "unknown" and evidence_id is not None:
            raise ProtocolError("obligation-status.unknown_with_evidence")
        return cls(payload)


def _status_still_bound(status: ObligationStatus, *, candidate_head: str,
                        base_commit: str, goal_digest: str,
                        dependency_digest: str | None) -> bool:
    """Whether a status's bound inputs still match the approved inputs."""
    return (
        status.candidate_head == candidate_head
        and status.base_commit == base_commit
        and status.goal_digest == goal_digest
        and status.dependency_digest == dependency_digest
    )


def build_active_obligation_block(
    contract: ObligationContract | Mapping[str, object],
    statuses: object = (),
    *, scope: str | None = None, candidate_head: str, base_commit: str,
    goal_digest: str, dependency_digest: str | None = None,
) -> dict:
    """Project one deterministic active-obligation block for one scope.

    Only obligations active for ``scope`` (default: the contract's own
    ``mission_scope``) appear. Each entry carries a ``satisfied``,
    ``violated``, or ``unknown`` status. A prior result survives only when
    its bound inputs still match the supplied approved inputs; when the
    candidate head, base commit, goal digest, dependency digest, or the
    obligation's own digest has moved, the result is unknown until matching
    mechanical evidence exists again. A model assertion (``mechanical``
    False) never satisfies or violates a mechanically-testable obligation.
    """
    parsed = (contract if isinstance(contract, ObligationContract)
              else ObligationContract.from_dict(contract))
    execution_scope = parsed.mission_scope if scope is None else str(scope)

    available: dict[str, list[ObligationStatus]] = {}
    for raw in (statuses or ()):
        status = (raw if isinstance(raw, ObligationStatus)
                  else ObligationStatus.from_dict(raw))
        available.setdefault(status.obligation_digest, []).append(status)

    entries: list[dict[str, object]] = []
    for obligation in parsed.active_obligations(execution_scope):
        entry: dict[str, object] = {
            "id": obligation["id"], "digest": obligation["digest"],
            "statement": obligation["statement"],
            "status": "unknown", "candidate_head": None, "evidence_id": None,
        }
        matching = [status for status in available.get(obligation["digest"], [])
                    if _status_still_bound(
                        status, candidate_head=candidate_head,
                        base_commit=base_commit, goal_digest=goal_digest,
                        dependency_digest=dependency_digest)]
        if obligation["mechanically_testable"]:
            matching = [status for status in matching if status.mechanical]
        status = matching[-1] if matching else None
        if status is not None and status.status != "unknown":
            entry["status"] = status.status
            entry["candidate_head"] = status.candidate_head
            entry["evidence_id"] = status.evidence_id
        entries.append(entry)

    content = {
        "schema_version": _OBLIGATION_BLOCK_SCHEMA,
        "mission_scope": execution_scope,
        "candidate_head": candidate_head,
        "base_commit": base_commit,
        "goal_digest": goal_digest,
        "dependency_digest": dependency_digest,
        "obligations": entries,
    }
    return {**content, "identity": domain_digest(_OBLIGATION_BLOCK_DOMAIN,
                                                 content)}


def render_active_obligation_block(block: Mapping[str, object]) -> str:
    """Render one obligation block as bounded, deterministic prompt text."""
    lines = [
        f"{_OBLIGATION_BLOCK_START} (scope {block['mission_scope']})",
        f"Bindings: candidate {block['candidate_head']}; "
        f"base {block['base_commit']}; goal {block['goal_digest']}; "
        f"dependency {block['dependency_digest'] or 'none'}",
    ]
    for entry in block["obligations"]:  # type: ignore[union-attr]
        statement = json.dumps(
            entry.get("statement", ""), ensure_ascii=False, separators=(",", ":"))
        if entry["status"] == "unknown":
            lines.append(
                f"- {entry['id']}: unknown [{entry['digest']}] — {statement}")
        else:
            lines.append(
                f"- {entry['id']}: {entry['status']} [{entry['digest']}] "
                f"(candidate {entry['candidate_head']}, "
                f"evidence {entry['evidence_id']}) — {statement}")
    lines.append(_OBLIGATION_BLOCK_END)
    return "\n".join(lines)


def inject_active_obligation_block(prompt: str | None,
                                   block: Mapping[str, object]) -> str:
    """Place exactly one current active-obligation block in a prompt."""
    prompt_text = "" if prompt is None else str(prompt)
    block_text = render_active_obligation_block(block)
    start = prompt_text.find(_OBLIGATION_BLOCK_START)
    while start >= 0:
        end = prompt_text.find(_OBLIGATION_BLOCK_END, start)
        if end < 0:
            prompt_text = prompt_text[:start].rstrip()
            break
        end += len(_OBLIGATION_BLOCK_END)
        prompt_text = (prompt_text[:start].rstrip() + "\n\n"
                       + prompt_text[end:].lstrip()).strip()
        start = prompt_text.find(_OBLIGATION_BLOCK_START)
    return f"{prompt_text}\n\n{block_text}" if prompt_text else block_text


RECORD_TYPES = {
    JobEnvelope.SCHEMA: JobEnvelope,
    LaunchIntent.SCHEMA: LaunchIntent,
    CandidateBundle.SCHEMA: CandidateBundle,
    ExecutionReceipt.SCHEMA: ExecutionReceipt,
    ObligationContract.SCHEMA: ObligationContract,
    ObligationStatus.SCHEMA: ObligationStatus,
}


def decode_record(value: Mapping[str, object] | str | bytes) -> _Record:
    raw = (value.encode("utf-8") if isinstance(value, str) else value
           if isinstance(value, bytes) else None)
    payload = decode_json(raw) if raw is not None else dict(value)
    schema = payload.get("schema_version")
    record_type = RECORD_TYPES.get(schema) if isinstance(schema, str) else None
    if record_type is None:
        raise ProtocolError("unsupported_schema_version")
    record = record_type.from_dict(payload)
    if raw is not None and raw != record.canonical_bytes():
        raise ProtocolError(f"{record_type.SCHEMA}.noncanonical_json")
    return record


def manifest_for_checkout(root: Path) -> list[dict[str, object]]:
    """Describe the tracked files in ``HEAD`` using Git's canonical modes."""
    rows = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-rz", "--full-tree", "HEAD"],
        check=True, capture_output=True).stdout.split(b"\0")
    manifest: list[dict[str, object]] = []
    for row in rows:
        if not row:
            continue
        meta, raw_path = row.split(b"\t", 1)
        mode, kind, _object_id = meta.decode("ascii").split(" ")
        if kind != "blob":
            continue
        path = raw_path.decode("utf-8")
        data = subprocess.run(
            ["git", "-C", str(root), "show", f"HEAD:{path}"], check=True,
            capture_output=True).stdout
        target = data.decode("utf-8") if mode == "120000" else None
        manifest.append({"path": path, "mode": mode,
                         "content_digest": file_content_digest(data),
                         "symlink_target": target})
    manifest.sort(key=lambda item: str(item["path"]))
    _manifest(manifest)
    return manifest


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def verify_checkout(candidate: CandidateBundle, root: Path) -> None:
    if _git(root, "rev-parse", "HEAD") != candidate.head_commit:
        raise ProtocolError("candidate.reconstructed_head_mismatch")
    if _git(root, "rev-parse", "HEAD^{tree}") != candidate.tree_identity:
        raise ProtocolError("candidate.reconstructed_tree_mismatch")
    if subprocess.run(["git", "-C", str(root), "cat-file", "-e",
                       f"{candidate.base_commit}^{{commit}}"], capture_output=True).returncode:
        raise ProtocolError("candidate.reconstructed_base_missing")
    if subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor",
                       candidate.base_commit, candidate.head_commit],
                      capture_output=True).returncode:
        raise ProtocolError("candidate.reconstructed_base_not_ancestor")
    if manifest_for_checkout(root) != candidate.manifest:
        raise ProtocolError("candidate.reconstructed_manifest_mismatch")
    subject = _git(root, "show", "-s", "--format=%s", "HEAD")
    if subject != candidate.commit_subject:
        raise ProtocolError("candidate.reconstructed_subject_mismatch")


def reconstruct_candidate(candidate: CandidateBundle, destination: Path, *,
                          artifact_bytes: bytes | None = None,
                          exact_head_repository: Path | None = None) -> Path:
    """Materialize and verify a candidate after its worker checkout is gone."""
    if destination.exists():
        raise ProtocolError("candidate.destination_exists")
    handoff = candidate.handoff
    if handoff["kind"] == "local":
        if artifact_bytes is None:
            raise ProtocolError("candidate.artifact_required")
        candidate.verify_artifact(artifact_bytes)
        artifact_path = destination.parent / (destination.name + ".artifact")
        artifact_path.write_bytes(artifact_bytes)
        try:
            if handoff["format"] == "git_bundle":
                subprocess.run(["git", "clone", "-q", str(artifact_path),
                                str(destination)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(destination), "checkout", "-q",
                                candidate.head_commit], check=True, capture_output=True)
            else:
                destination.mkdir()
                with tarfile.open(artifact_path, mode="r:*") as archive:
                    base = destination.resolve()
                    for member in archive.getmembers():
                        target = (destination / member.name).resolve()
                        if os.path.commonpath((base, target)) != str(base):
                            raise ProtocolError("candidate.archive_path_traversal")
                    archive.extractall(destination, filter="data")
        finally:
            artifact_path.unlink(missing_ok=True)
    else:
        if exact_head_repository is None:
            raise ProtocolError("candidate.exact_head_repository_required")
        branch_head = subprocess.run(
            ["git", "-C", str(exact_head_repository), "rev-parse",
             f"refs/heads/{handoff['branch']}"], capture_output=True, text=True)
        if (branch_head.returncode or branch_head.stdout.strip()
                != handoff["head_commit"]):
            raise ProtocolError("candidate.exact_head_identity_mismatch")
        subprocess.run(["git", "clone", "-q", "--no-checkout",
                        str(exact_head_repository), str(destination)], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(destination), "checkout", "-q",
                        handoff["head_commit"]], check=True, capture_output=True)
    try:
        verify_checkout(candidate, destination)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return destination
