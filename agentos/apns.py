"""Secret-contained Apple Push Notification service delivery."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
import time
from typing import Protocol

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
import httpx

from .push import (CurrentDevice, current_devices, prune_unregistered_device,
                   record_send_summary)

_APNS_REASONS = frozenset({
    "BadCollapseId", "BadDeviceToken", "BadExpirationDate", "BadMessageId",
    "BadPriority", "BadTopic", "DeviceTokenNotForTopic", "DuplicateHeaders",
    "ExpiredProviderToken", "Forbidden", "IdleTimeout", "InvalidProviderToken",
    "InvalidPushType", "MethodNotAllowed", "MissingDeviceToken", "MissingTopic",
    "PayloadEmpty", "PayloadTooLarge", "Shutdown", "TooManyProviderTokenUpdates",
    "TooManyRequests", "TopicDisallowed", "Unregistered",
})

_CATEGORY_BY_CONTROL = {
    "Review": "AGENTOS_REVIEW",
    "Revise": "AGENTOS_REVISE",
    "Defer": "AGENTOS_DEFER",
    "Resume": "AGENTOS_RESUME",
    "View result": "AGENTOS_VIEW_RESULT",
}

_PROVIDER_TOKEN_REUSE_SECONDS = 30 * 60
_provider_token_cache: dict[tuple[str, str], tuple[float, str]] = {}
_provider_token_lock = threading.Lock()

# Apple's hard ceiling on the whole encoded remote-notification payload.
_APNS_PAYLOAD_LIMIT = 4096
# Conservative per-field cap on the five free-form semantic strings: five
# fields at this bound, plus aps/target metadata, always stay well inside
# the payload limit even for a worst-case multi-paragraph decision reason.
_SEMANTIC_FIELD_LIMIT = 400
# Full versioned notification contract copied into userInfo, bounded by
# _bounded_text. Present only when the source semantic dict carries the key
# (decisions and digests populate different subsets of target identifiers).
_CONTRACT_USERINFO_KEYS = (
    "contract_version", "tier", "action", "reason", "consequence",
    "recommendation", "affected_goal", "decision", "mission_id",
    "digest", "count", "delivery_id", "review_batch",
)


def _bounded_text(value: object, limit: int = _SEMANTIC_FIELD_LIMIT) -> str:
    """Truncate free-form contract text to a safe APNs payload budget."""
    text = str(value or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", "ignore").rstrip() + "…"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class APNSConfig:
    key_id: str
    team_id: str
    private_key: ec.EllipticCurvePrivateKey

    @classmethod
    def from_environment(cls) -> "APNSConfig | None":
        values = [os.environ.get(name, "").strip() for name in (
            "AGENTOS_APNS_KEY_PATH", "AGENTOS_APNS_KEY_ID", "AGENTOS_APNS_TEAM_ID")]
        if not all(values):
            return None
        try:
            key = serialization.load_pem_private_key(Path(values[0]).read_bytes(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
                    key.curve, ec.SECP256R1):
                return None
        except (OSError, ValueError, TypeError):
            return None
        return cls(values[1], values[2], key)

    def provider_token(self, *, issued_at: int | None = None) -> str:
        header = _b64(json.dumps({"alg": "ES256", "kid": self.key_id},
                                 separators=(",", ":")).encode())
        claims = _b64(json.dumps({"iss": self.team_id,
                                  "iat": int(time.time() if issued_at is None else issued_at)},
                                 separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode("ascii")
        der = self.private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        signature = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"{header}.{claims}.{signature}"


def _cached_provider_token(config: APNSConfig) -> str:
    """Reuse Apple's provider JWT within a short, process-local window."""
    now = time.time()
    cache_key = (config.team_id, config.key_id)
    with _provider_token_lock:
        cached = _provider_token_cache.get(cache_key)
        if cached is not None and 0 <= now - cached[0] < _PROVIDER_TOKEN_REUSE_SECONDS:
            return cached[1]
        token = config.provider_token(issued_at=int(now))
        _provider_token_cache[cache_key] = (now, token)
        expired = [
            key for key, (issued_at, _) in _provider_token_cache.items()
            if now - issued_at >= _PROVIDER_TOKEN_REUSE_SECONDS
        ]
        for key in expired:
            if key != cache_key:
                del _provider_token_cache[key]
        return token


def configuration_health() -> dict:
    """Credential readiness with variable names only, never secret values."""
    names = ("AGENTOS_APNS_KEY_PATH", "AGENTOS_APNS_KEY_ID", "AGENTOS_APNS_TEAM_ID")
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        return {"status": "not_configured", "missing": missing,
                "detail": "set all required APNs environment variables"}
    if APNSConfig.from_environment() is None:
        return {"status": "not_configured", "missing": [],
                "detail": "APNs signing key is unreadable or is not a P-256 private key"}
    return {"status": "configured", "missing": [], "detail": None}


class APNSTransport(Protocol):
    def post(self, url: str, *, headers: dict[str, str], content: bytes): ...


class HTTP2Transport:
    def __init__(self) -> None:
        # Provider I/O runs behind Notifier's non-blocking watchdog. Elapsed
        # time is never an APNs failure verdict.
        self.client = httpx.Client(http2=True, timeout=None)

    def post(self, url: str, *, headers: dict[str, str], content: bytes):
        return self.client.post(url, headers=headers, content=content)


_RECIPIENT_UNAVAILABLE = {"ok": False, "error": "recipient_unavailable", "attempted": 0,
                          "succeeded": 0, "failed": 0, "unregistered": 0, "failures": []}


class APNSChannel:
    channel_id = "apns"
    background_delivery = True
    # Read from the class by agentos.notification_decision.recipient_scoped.
    recipient_scoped = True

    def __init__(self, graph, operational_path: str | Path, config: APNSConfig,
                 transport: APNSTransport | None = None) -> None:
        self.graph = graph
        self.operational_path = Path(operational_path)
        self.config = config
        self.transport = transport or HTTP2Transport()
        from .storage.project_graph import ProjectGraph
        from .storage.push_registry import PushRegistry
        self.device_store = PushRegistry(graph) if isinstance(graph, ProjectGraph) else None

    def recipients(self) -> list[dict]:
        """This principal, then each saved-preferences person of the workspace
        who writes to the project and has a current device of their own.

        A person key that is not a canonical principal id, or whose principal
        lacks access or devices, is skipped. Without the native registry
        there is no per-recipient targeting at all.
        """
        if self.device_store is None:
            return []
        from .push import _connect
        workspace, owner = str(self.graph.scope.workspace), str(self.graph.scope.principal)
        connection = _connect(self.operational_path)
        try:
            saved = [row[0] for row in connection.execute(
                "SELECT person FROM notification_preferences WHERE workspace = ? ORDER BY person",
                (workspace,))]
        finally:
            connection.close()
        people = [owner]
        for person in saved:
            if person in people:
                continue
            registry = self._registry({"workspace": workspace, "person": person})
            if registry is not None and registry.current_devices():
                people.append(person)
        return [{"workspace": workspace, "person": person} for person in people]

    def _registry(self, recipient):
        """The recipient's own device registry, or None: never anyone else's."""
        from uuid import UUID
        from psycopg.errors import InsufficientPrivilege
        from .storage.database import Scope, StorageError
        from .storage.project_graph import ProjectGraph
        from .storage.push_registry import PushRegistry
        scope = self.graph.scope
        if (self.device_store is None or not isinstance(recipient, dict)
                or set(recipient) != {"workspace", "person"}
                or recipient["workspace"] != str(scope.workspace)):
            return None
        try:
            principal = UUID(recipient["person"])
        except (AttributeError, TypeError, ValueError):
            return None
        if str(principal) != recipient["person"]:
            return None
        if principal == scope.principal:
            return self.device_store
        graph = ProjectGraph(self.graph.database, Scope(scope.workspace, principal), self.graph.project)
        try:
            # Device registration needs writer or owner access; so does a send.
            with graph.database.transaction(graph.scope) as conn:
                conn.execute("SELECT agentos.require_access(%s,true)", (graph.project,))
            return PushRegistry(graph)
        except (InsufficientPrivilege, StorageError):
            return None

    def deliver(self, decision) -> dict:
        return self._deliver_decision(decision, self.device_store, actions=True)

    def deliver_to(self, decision, recipient) -> dict:
        """``deliver`` to one recipient's current devices only."""
        registry = self._registry(recipient)
        if registry is None:
            return dict(_RECIPIENT_UNAVAILABLE)
        # Action capabilities act as the owner, so only the owner gets them.
        return self._deliver_decision(decision, registry, actions=registry is self.device_store)

    def _deliver_decision(self, decision, registry, *, actions: bool) -> dict:
        from .attention import (
            build_decision_notification_payload, decision_action_capabilities,
            render_decision_alert,
        )
        semantic = build_decision_notification_payload(decision)
        title, body = render_decision_alert(decision)
        capability_urls = decision_action_capabilities(
            self.graph, self.operational_path, decision,
            channel_id=self.channel_id) if actions else {}
        return self._send(
            title, body, f"agentos://decision/{decision.id}",
            semantic=semantic,
            thread_id=f"decision-{decision.id}",
            capability_urls=capability_urls,
            registry=registry,
        )

    def deliver_notification_to(self, notification: dict, recipient) -> dict:
        """``deliver_notification`` to one recipient's current devices only."""
        registry = self._registry(recipient)
        if registry is None:
            return dict(_RECIPIENT_UNAVAILABLE)
        return self.deliver_notification(notification, registry=registry)

    def deliver_notification(self, notification: dict, *, registry=None) -> dict:
        mission_id = str(notification.get("mission") or "").strip()
        deep_link = f"agentos://mission/{mission_id}" if mission_id else "agentos://"
        delivery_id = notification.get("delivery_id")
        if notification.get("review_batch"):
            # One collapse identity per distinct (creator, channel,
            # members) review batch — never shared with a routine digest.
            thread_id = (
                f"approval-batch-{delivery_id}" if delivery_id
                else "approval-batch")
        elif notification.get("digest"):
            # Collapse identity derives from the digest's own semantic
            # delivery identity so unrelated digests never collapse
            # together; only the (should-never-happen) delivery_id-less
            # ad hoc call falls back to the legacy shared collapse id.
            thread_id = f"digest-{delivery_id}" if delivery_id else "digest"
        elif mission_id:
            thread_id = f"mission-{mission_id}"
        else:
            thread_id = None
        return self._send(
            str(notification.get("title") or "Agent OS"),
            str(notification.get("body") or ""),
            deep_link,
            semantic=notification,
            thread_id=thread_id,
            registry=registry,
        )

    def _send(self, title: str, body: str, deep_link: str, *,
              semantic: dict | None = None, thread_id: str | None = None,
              capability_urls: dict | None = None, registry=None) -> dict:
        """Send to ``registry``'s devices; None is this channel's own registry."""
        registry = self.device_store if registry is None else registry
        semantic = semantic or {}
        controls = semantic.get("controls") or ()
        devices = registry.current_devices() if registry is not None else current_devices(self.operational_path)
        summary = {"attempted": len(devices), "succeeded": 0, "failed": 0,
                   "unregistered": 0, "failures": []}
        bearer = _cached_provider_token(self.config)
        from .attention import tier_priority
        priority = tier_priority(self.channel_id, semantic.get("tier")) or "10"
        aps = {"alert": {"title": title, "body": body}}
        primary_control = next((str(value) for value in controls
                                if str(value) in _CATEGORY_BY_CONTROL), None)
        if primary_control:
            aps["category"] = _CATEGORY_BY_CONTROL[primary_control]
        if thread_id:
            aps["thread-id"] = f"agentos.{thread_id}"
        contract: dict = {}
        for key in _CONTRACT_USERINFO_KEYS:
            if key not in semantic:
                continue
            value = semantic[key]
            contract[key] = _bounded_text(value) if isinstance(value, str) else value
        payload = json.dumps({
            "aps": aps,
            "deep_link": deep_link,
            "controls": [str(value) for value in controls
                         if str(value) in _CATEGORY_BY_CONTROL],
            # Choice-specific single-use capability URLs (never a bearer
            # token or Agent API credential); deep_link remains the
            # authenticated product fallback regardless of this field.
            **({"act": capability_urls} if capability_urls else {}),
            **contract,
        }, separators=(",", ":")).encode()
        for device in devices:
            try:
                status, reason = self._send_device(
                    device, bearer, payload, collapse_id=thread_id, priority=priority, registry=registry)
                if 200 <= status < 300:
                    summary["succeeded"] += 1
                else:
                    summary["failed"] += 1
                    if status == 410 and reason == "Unregistered":
                        pruned = (registry.prune(device) if registry is not None
                                  else prune_unregistered_device(self.graph, self.operational_path, device))
                        if pruned:
                            summary["unregistered"] += 1
                    summary["failures"].append({"device": device.token_fingerprint,
                                                "status": status, "reason": reason})
            except Exception as exc:
                summary["failed"] += 1
                summary["failures"].append({"device": device.token_fingerprint,
                                            "error": type(exc).__name__})
        summary["ok"] = summary["failed"] == 0
        if registry is not None:
            registry.record_send_summary(summary)
        else:
            record_send_summary(self.operational_path, summary)
        return summary

    def _send_device(self, device: CurrentDevice, bearer: str,
                     payload: bytes, *, collapse_id: str | None = None,
                     priority: str = "10", registry=None) -> tuple[int, str | None]:
        host = ("api.sandbox.push.apple.com" if device.environment == "sandbox"
                else "api.push.apple.com")
        registry = self.device_store if registry is None else registry
        if registry is not None:
            registry.require_current(device)
        headers = {
            "authorization": f"bearer {bearer}", "apns-topic": device.bundle_id,
            "apns-push-type": "alert", "apns-priority": priority,
            "content-type": "application/json",
        }
        if collapse_id:
            headers["apns-collapse-id"] = collapse_id[:64]
        response = self.transport.post(
            f"https://{host}/3/device/{device.token}", headers=headers, content=payload)
        reason = None
        try:
            parsed = response.json()
            if isinstance(parsed, dict) and isinstance(parsed.get("reason"), str):
                candidate = parsed["reason"]
                reason = candidate if candidate in _APNS_REASONS else "Unknown"
        except Exception:
            pass
        return int(response.status_code), reason
