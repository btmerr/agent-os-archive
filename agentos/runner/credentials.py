"""Secret-free credential transport for one supervised executor run."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
import re


SCHEMA = "agentos.credential-transport.v1"
FD_ENV = "AGENTOS_CREDENTIAL_FD"
_MAX_PAYLOAD = 64 * 1024
_MAX_VALUE = 16 * 1024
_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:TOKEN|API_KEY|SECRET|PASSWORD|PRIVATE_KEY|ACCESS_KEY|"
    r"CREDENTIAL|BEARER|COOKIE)(?:_|$)",
    re.IGNORECASE,
)


class CredentialTransportError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def shaped_environment_keys(environment: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(sorted(
        key for key in environment if _CREDENTIAL_NAME.search(key)))


def inspect_environment(
    environment: Mapping[str, str], declared_keys: Sequence[str],
) -> dict[str, object]:
    _, _, manifest = split_environment(environment, declared_keys)
    return manifest


def reject_values_in_argv(
    argv: Sequence[str], environment: Mapping[str, str],
    transported_keys: Sequence[str],
) -> None:
    for key in transported_keys:
        value = environment.get(key)
        if value and any(value in argument for argument in argv):
            raise CredentialTransportError("credentials.value_in_argv")


def split_environment(
    environment: Mapping[str, str], declared_keys: Sequence[str],
) -> tuple[dict[str, str], bytes, dict[str, object]]:
    """Remove declared credentials and return a bounded one-run pipe payload."""
    declared = _declared(declared_keys)
    unexpected = sorted(
        key for key in environment
        if _CREDENTIAL_NAME.search(key) and key not in declared)
    if unexpected:
        raise CredentialTransportError(
            "credentials.environment_undeclared")
    secrets: dict[str, str] = {}
    public: dict[str, str] = {}
    for key, value in environment.items():
        if key in declared:
            _validate_value(value)
            secrets[key] = value
        else:
            public[key] = value
    payload = json.dumps(
        {"schema": SCHEMA, "values": secrets},
        sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_PAYLOAD:
        raise CredentialTransportError("credentials.payload_too_large")
    manifest = {
        "schema": SCHEMA,
        "transport": "one_run_pipe",
        "declared_environment_keys": list(declared),
        "transported_environment_keys": sorted(secrets),
        "provider_process_can_read": bool(secrets),
        "provider_descendants_can_inherit": bool(secrets),
    }
    return public, payload, manifest


def read_pipe(
    descriptor: int, expected_keys: Sequence[str],
) -> dict[str, str]:
    return _decode_payload(_read_payload(descriptor), expected_keys)


def _read_payload(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = os.read(descriptor, min(4096, _MAX_PAYLOAD + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > _MAX_PAYLOAD:
            raise CredentialTransportError("credentials.payload_too_large")
    return b"".join(chunks)


def _decode_payload(
    payload: bytes, expected_keys: Sequence[str],
) -> dict[str, str]:
    expected = set(_declared(expected_keys))
    try:
        raw = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CredentialTransportError("credentials.payload_invalid") from exc
    if (not isinstance(raw, dict) or raw.get("schema") != SCHEMA
            or not isinstance(raw.get("values"), dict)):
        raise CredentialTransportError("credentials.payload_invalid")
    values = raw["values"]
    if set(values) != expected:
        raise CredentialTransportError("credentials.payload_keys_mismatch")
    result: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise CredentialTransportError("credentials.payload_invalid")
        _validate_value(value)
        result[key] = value
    return result


def _declared(values: Sequence[str]) -> tuple[str, ...]:
    declared = tuple(sorted(set(values)))
    if any(not isinstance(value, str) or not _KEY.fullmatch(value)
           or not _CREDENTIAL_NAME.search(value) for value in declared):
        raise CredentialTransportError("credentials.declaration_invalid")
    return declared


def _validate_value(value: object) -> None:
    if (not isinstance(value, str) or not value or "\0" in value
            or len(value.encode("utf-8")) > _MAX_VALUE):
        raise CredentialTransportError("credentials.value_invalid")
