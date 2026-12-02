"""Closed credential-free wire contract for an inactive broker foundation."""

import json
import re
import socket
import struct
from collections.abc import Mapping

from .access_broker import AccessGrant, AccessRequest, CREATE_GITHUB_DRAFT
from .ids import content_digest

SCHEMA = "agentos.credential-broker.v1"
MAX_BYTES = 16384
BINDING_KEYS = frozenset({"workspace", "repository", "mission_id", "run_id",
                         "target", "reviewed_candidate_digest", "destination",
                         "approving_answer_id"})
TARGET_KEYS = frozenset({"repository", "base_branch", "base_commit", "head_branch",
                        "head_commit", "is_draft"})
DESTINATION_KEYS = frozenset({"provider", "repository", "base_branch", "head_branch"})
RESULT_KEYS = frozenset({"number", "url", "repository", "base_branch", "head_branch",
                        "head_commit", "is_draft"})
STATUSES = frozenset({"success", "failure", "refused", "unresolved", "interrupted"})
CODES = frozenset({
    "broker.invalid_request", "broker.peer_refused", "broker.authority_unavailable",
    "broker.busy", "broker.unavailable", "broker.result_invalid", "broker.effect_already_bound",
    "broker.scope_refused",
    "access.repository_mismatch", "access.reviewed_candidate_stale",
    "access.mission_id_mismatch", "access.run_id_mismatch", "access.principal_mismatch",
    "access.operation_mismatch", "access.approving_answer_id_mismatch",
    "access.target_mismatch", "access.destination_mismatch", "access.operation_unsupported",
    "access.use_exhausted", "access.use_limit_invalid", "access.expiry_invalid",
    "access.expired", "access.approval_revoked", "access.intent_missing",
    "access.intent_commit_uncertain", "access.intent_not_recorded",
    "access.result_not_recorded", "access.provider_timeout_unresolved",
    "access.reconciliation_unresolved", "access.provider_failure",
    "access.provider_target_mismatch", "access.recorded_success",
})
_SHA = re.compile(r"sha256:[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,254}")


class BrokerRefusal(ValueError):
    """Only fixed refusal codes cross the channel; never exception text."""


def require(condition):
    if not condition:
        raise BrokerRefusal("broker.invalid_request")


def encode(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     allow_nan=False).encode("utf-8")
    require(0 < len(raw) <= MAX_BYTES)
    return raw


def decode(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            require(key not in value)
            value[key] = item
        return value
    require(0 < len(raw) <= MAX_BYTES)
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: require(False))
    except (UnicodeError, ValueError, RecursionError):
        raise BrokerRefusal("broker.invalid_request") from None


def _text(value, limit=1024):
    require(isinstance(value, str) and 0 < len(value) <= limit
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _branch(value):
    require(isinstance(value, str) and _BRANCH.fullmatch(value)
            and ".." not in value and "//" not in value and "@{" not in value
            and not value.endswith(("/", ".", ".lock")))


def validate_binding(binding):
    require(isinstance(binding, dict) and set(binding) == BINDING_KEYS)
    for key in BINDING_KEYS - {"target", "destination"}:
        _text(binding[key])
    require(_SHA.fullmatch(binding["reviewed_candidate_digest"]))
    target, destination = binding["target"], binding["destination"]
    require(isinstance(target, dict) and set(target) == TARGET_KEYS)
    require(isinstance(destination, dict) and set(destination) == DESTINATION_KEYS)
    require(_REPO.fullmatch(binding["repository"]) and target["repository"] == binding["repository"])
    require(target["is_draft"] is True)
    for key in ("base_commit", "head_commit"):
        require(isinstance(target[key], str) and _COMMIT.fullmatch(target[key]))
    for key in ("base_branch", "head_branch"):
        _branch(target[key])
    require(destination == {"provider": "github", **{
        key: target[key] for key in ("repository", "base_branch", "head_branch")}})


def effect_id(grant):
    binding = grant.to_payload()
    binding.pop("id")
    binding.pop("expires_at")
    return "effect-" + content_digest([SCHEMA, binding])


def request_for(grant, *, action="execute"):
    binding = {key: getattr(grant, key) for key in BINDING_KEYS}
    return validate_request({"schema": SCHEMA, "action": action,
                             "operation": CREATE_GITHUB_DRAFT, "grant_id": grant.id,
                             "effect_id": effect_id(grant), "binding": binding})


def validate_effect_id(value):
    require(isinstance(value, str) and value.startswith("effect-")
            and _SHA.fullmatch(value[len("effect-"):]))


def validate_request(value):
    require(isinstance(value, dict) and set(value) == {
        "schema", "action", "operation", "grant_id", "effect_id", "binding"})
    require(value["schema"] == SCHEMA and value["operation"] == CREATE_GITHUB_DRAFT
            and isinstance(value["action"], str) and value["action"] in {"execute", "observe"})
    require(isinstance(value["grant_id"], str) and value["grant_id"].startswith("access-grant-")
            and _SHA.fullmatch(value["grant_id"][len("access-grant-"):]))
    validate_effect_id(value["effect_id"])
    validate_binding(value["binding"])
    encode(value)
    return value


def access_request(value, principal):
    return AccessRequest(**value["binding"], principal=principal, operation=CREATE_GITHUB_DRAFT)


def canonical_grant(grant):
    require(isinstance(grant, AccessGrant))
    fields = grant.to_payload()
    fields.pop("id")
    require(grant.id == AccessGrant.derive(**fields).id)
    request_for(grant)


def safe_result(value, grant):
    require(isinstance(value, Mapping))
    result = {key: value[key] for key in RESULT_KEYS if key in value}
    require(set(result) == RESULT_KEYS and type(result["number"]) is int and result["number"] > 0)
    require(result["url"] == f"https://github.com/{grant.repository}/pull/{result['number']}")
    require(all(result[key] == grant.target[key] for key in RESULT_KEYS - {"number", "url"}))
    encode(result)
    return result


def validate_response(value):
    require(isinstance(value, dict) and set(value) == {
        "schema", "status", "code", "grant_id", "effect_id", "run_id", "result"})
    require(value["schema"] == SCHEMA and isinstance(value["status"], str)
            and value["status"] in STATUSES and isinstance(value["code"], str)
            and value["code"] in CODES)
    for key in ("grant_id", "effect_id", "run_id"):
        if value[key] is not None:
            _text(value[key])
    require(value["result"] is None or (isinstance(value["result"], dict)
            and set(value["result"]) == RESULT_KEYS))
    require((value["result"] is not None and all(value[key] is not None
             for key in ("grant_id", "effect_id", "run_id"))) if value["status"] == "success"
            else value["result"] is None)
    encode(value)
    return value


def _receive(sock, count):
    value = bytearray()
    while len(value) < count:
        part = sock.recv(count - len(value))
        if not part:
            raise BrokerRefusal("broker.truncated_frame")
        value.extend(part)
    return bytes(value)


def receive(sock):
    length = struct.unpack("!I", _receive(sock, 4))[0]
    require(0 < length <= MAX_BYTES)
    value = decode(_receive(sock, length))
    require(sock.recv(1) == b"")
    return value


def send(sock, value):
    raw = encode(value)
    sock.sendall(struct.pack("!I", len(raw)) + raw)
    sock.shutdown(socket.SHUT_WR)
