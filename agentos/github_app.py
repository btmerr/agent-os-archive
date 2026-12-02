"""Credential-contained GitHub App tokens and authenticated webhook ingress."""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Mapping, Protocol

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


GITHUB_API = "https://api.github.com"
WEBHOOK_SECRET_ENV = "AGENTOS_GITHUB_WEBHOOK_SECRET"
MAX_WEBHOOK_BYTES = 1_000_000
#: Most recent authentication refusals retained in memory per receiver.
WEBHOOK_REFUSAL_LIMIT = 128
SUPPORTED_EVENTS = frozenset({
    "check_suite", "pull_request", "installation", "installation_repositories",
})
_DELIVERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_EVENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SIGNATURE_RE = re.compile(r"^sha256=([0-9a-fA-F]{64})$")


class GitHubAppError(RuntimeError):
    """Stable, secret-free GitHub App failure."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RESTTransport(Protocol):
    def post(self, url: str, *, headers: dict[str, str], json: dict): ...


class HTTPTransport:
    def __init__(self) -> None:
        self.client = httpx.Client(timeout=10.0)

    def post(self, url: str, *, headers: dict[str, str], json: dict):
        return self.client.post(url, headers=headers, json=json)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@dataclass
class GitHubAppConfig:
    app_id: str
    private_key_path: Path
    _private_key: rsa.RSAPrivateKey | None = None

    @classmethod
    def from_environment(cls) -> "GitHubAppConfig":
        app_id = os.environ.get("AGENTOS_GITHUB_APP_ID", "").strip()
        key_path = os.environ.get("AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
        if not app_id or not app_id.isdigit() or not key_path:
            raise GitHubAppError("github_app_not_configured")
        return cls(app_id, Path(key_path))

    def private_key(self) -> rsa.RSAPrivateKey:
        """Load signing material only when a JWT is actually needed."""
        if self._private_key is None:
            try:
                loaded = serialization.load_pem_private_key(
                    self.private_key_path.read_bytes(), password=None)
            except (OSError, ValueError, TypeError) as exc:
                raise GitHubAppError("github_app_private_key_unavailable") from None
            if not isinstance(loaded, rsa.RSAPrivateKey):
                raise GitHubAppError("github_app_private_key_invalid")
            self._private_key = loaded
        return self._private_key

    def app_jwt(self, *, now: int | None = None) -> str:
        current = int(time.time() if now is None else now)
        header = _b64(json.dumps(
            {"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        claims = _b64(json.dumps({
            "iat": current - 60, "exp": current + 540, "iss": self.app_id,
        }, separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode("ascii")
        signature = self.private_key().sign(
            signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{claims}.{_b64(signature)}"


@dataclass(frozen=True)
class InstallationToken:
    token: str
    expires_at: float


class GitHubAppClient:
    """Mint one-repository installation tokens; never serializes its cache."""

    def __init__(self, graph, config: GitHubAppConfig, *,
                 transport: RESTTransport | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.graph = graph
        self.config = config
        self.transport = transport or HTTPTransport()
        self.clock = clock
        self._cache: dict[tuple[int, int, tuple[tuple[str, str], ...]], InstallationToken] = {}
        self._lock = threading.Lock()

    def _binding(self, repository):
        from .storage.github_runtime import binding
        return binding(self.graph, repository)

    def token_for_repository(self, repository: str | int,
                             permissions: Mapping[str, str]) -> str:
        if not permissions or any(
                not isinstance(name, str) or not name or
                level not in ("read", "write")
                for name, level in permissions.items()):
            raise GitHubAppError("github_app_permissions_invalid")
        bound = self._binding(repository)
        installation_id, repository_id = bound[:2]
        scope = tuple(sorted((str(k), str(v)) for k, v in permissions.items()))
        cache_key = (*bound, scope)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and cached.expires_at - self.clock() > 60:
                if self._binding(repository) != bound:
                    raise GitHubAppError('github_app_repository_binding_changed')
                return cached.token
            try:
                response = self.transport.post(
                    f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {self.config.app_jwt(now=int(self.clock()))}",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    json={"repository_ids": [repository_id],
                          "permissions": dict(permissions)},
                )
                if int(response.status_code) not in (200, 201):
                    raise GitHubAppError("github_app_token_exchange_failed")
                payload = response.json()
                token = payload.get("token") if isinstance(payload, dict) else None
                expires = payload.get("expires_at") if isinstance(payload, dict) else None
                if not isinstance(token, str) or not token or not isinstance(expires, str):
                    raise GitHubAppError("github_app_token_response_invalid")
                expires_at = datetime.fromisoformat(
                    expires.replace("Z", "+00:00")).timestamp()
            except GitHubAppError:
                raise
            except Exception:
                raise GitHubAppError("github_app_token_exchange_failed") from None
            if self._binding(repository) != bound:
                raise GitHubAppError('github_app_repository_binding_changed')
            self._cache[cache_key] = InstallationToken(token, expires_at)
            return token


def verify_webhook_signature(secret: str, raw: bytes, supplied: str | None) -> bool:
    match = _SIGNATURE_RE.fullmatch(supplied or "")
    if not secret or match is None:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, match.group(1).lower())


def webhook_header_refusal(secret: str, supplied: str | None) -> str | None:
    """Refusal reason decidable before the body is read, else None.

    An unavailable secret fails closed; a missing or malformed signature
    header can never verify, so neither needs the unauthenticated body.
    """
    if not secret:
        return "secret_unavailable"
    if not supplied:
        return "signature_missing"
    if _SIGNATURE_RE.fullmatch(supplied) is None:
        return "signature_malformed"
    return None


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


class GitHubWebhookReceiver:
    def __init__(self, graph, *, clock: Callable[[], float] = time.time) -> None:
        self.graph = graph
        self.clock = clock
        self._refusals: deque[dict] = deque(maxlen=WEBHOOK_REFUSAL_LIMIT)
        self._refusal_lock = threading.Lock()

    def refuse(self, reason: str, *, delivery: str | None, event: str | None) -> dict:
        """Record one authentication refusal before any event processing.

        The record is bounded: only the reason, well-formed delivery/event
        identifiers and a timestamp. Secret, signature and body never enter it.
        """
        record = {
            "reason": reason,
            "delivery": delivery if _DELIVERY_RE.fullmatch(delivery or "") else None,
            "event": event if _EVENT_RE.fullmatch(event or "") else None,
            "refused_at": _timestamp(self.clock()),
        }
        with self._refusal_lock:
            self._refusals.append(record)
        return dict(record)

    def refusals(self) -> list[dict]:
        with self._refusal_lock:
            return [dict(record) for record in self._refusals]

    def accept(self, *, delivery: str, event: str, raw: bytes) -> dict:
        if not _DELIVERY_RE.fullmatch(delivery or "") or not _EVENT_RE.fullmatch(event or ""):
            raise GitHubAppError("github_webhook_metadata_invalid")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GitHubAppError("github_webhook_json_invalid") from None
        if not isinstance(payload, dict):
            raise GitHubAppError("github_webhook_json_invalid")
        if event not in SUPPORTED_EVENTS:
            return {"accepted": True, "ignored": True, "duplicate": False}
        normalized = _normalize(event, payload)
        received_at = _timestamp(self.clock())
        from .storage.github_runtime import accept
        return accept(self.graph, delivery=delivery, event=event, raw=raw,
                      payload=payload, normalized=normalized, received_at=received_at)


def _integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GitHubAppError("github_webhook_payload_invalid")
    return value


def _repository(value: object) -> tuple[int, str]:
    if not isinstance(value, dict):
        raise GitHubAppError("github_webhook_payload_invalid")
    repository_id = _integer(value.get("id"), "repository.id")
    full_name = value.get("full_name")
    if not isinstance(full_name, str) or not full_name or len(full_name) > 255:
        raise GitHubAppError("github_webhook_payload_invalid")
    return repository_id, full_name


def _normalize(event: str, payload: dict) -> dict:
    action = payload.get("action")
    if action is not None and (not isinstance(action, str) or len(action) > 64):
        raise GitHubAppError("github_webhook_payload_invalid")
    installation = payload.get("installation")
    installation_id = (_integer(installation.get("id"), "installation.id")
                       if isinstance(installation, dict) else None)
    repository_id = repository_full_name = None
    if payload.get("repository") is not None:
        repository_id, repository_full_name = _repository(payload["repository"])
    if installation_id is None:
        raise GitHubAppError("github_webhook_payload_invalid")
    if event in ("pull_request", "check_suite") and repository_id is None:
        raise GitHubAppError("github_webhook_payload_invalid")
    return {"action": action, "installation_id": installation_id,
            "repository_id": repository_id,
            "repository_full_name": repository_full_name}
