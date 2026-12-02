"""APNs device registration with mutable tokens outside the artifact graph.

The graph records immutable, fingerprint-only registration provenance. Raw
tokens live exclusively in ``operational.db`` where rotation and deletion are
ordinary mutable operational changes.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


DEVICE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
BUNDLE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{2,254}$")
APNS_TOKEN = re.compile(r"^[0-9a-fA-F]{64,512}$")
ENVIRONMENTS = frozenset({"sandbox", "production"})
EVENT_KIND = "push.device_registered"

_DDL = """
CREATE TABLE IF NOT EXISTS push_devices (
  token_fingerprint TEXT PRIMARY KEY,
  token TEXT NOT NULL,
  device_id TEXT NOT NULL,
  bundle_id TEXT NOT NULL,
  environment TEXT NOT NULL,
  platform TEXT NOT NULL,
  graph_event_id TEXT NOT NULL,
  registered_at TEXT NOT NULL,
  UNIQUE(device_id, bundle_id, environment)
);
CREATE TABLE IF NOT EXISTS push_send_state (
  channel TEXT PRIMARY KEY,
  summary TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_preferences (
  workspace TEXT NOT NULL,
  person TEXT NOT NULL,
  quiet_hours TEXT,
  quiet_hours_timezone TEXT,
  digest_max_count INTEGER,
  digest_max_age_seconds INTEGER,
  PRIMARY KEY (workspace, person)
);
"""

PREFERENCE_FIELDS = (
    "quiet_hours", "quiet_hours_timezone", "digest_max_count", "digest_max_age_seconds",
)
# The Agent API route prefix (agentos.server.AGENT_API_PREFIX); push never imports the server.
_AGENT_API_ROUTES = "/api/agent/v1/"


def save_notification_preferences(operational_path, workspace, person, body) -> None:
    """Atomically update supplied fields using the installation policy validators.

    Omitted fields keep their previous override, or inherit installation policy.
    Validation (including quiet-hours parsing, ZoneInfo and numeric bounds) runs
    before opening the database, so a refused update cannot partially persist.
    """
    from . import policy
    for field in body:
        if field not in PREFERENCE_FIELDS:
            raise policy.PolicyError(policy.ERR_UNKNOWN_KEY, field)
    values = {field: policy._coerce(policy.REGISTRY[f"notify.{field}"], value)
              for field, value in body.items()}
    columns = ", ".join(PREFERENCE_FIELDS)
    updates = ", ".join(f"{field} = COALESCE(excluded.{field}, notification_preferences.{field})"
                        for field in PREFERENCE_FIELDS)
    connection = _connect(operational_path)
    try:
        with connection:
            connection.execute(
                f"INSERT INTO notification_preferences (workspace, person, {columns}) "
                f"VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(workspace, person) DO UPDATE SET {updates}",
                (workspace, person, *(values.get(field) for field in PREFERENCE_FIELDS)),
            )
    finally:
        connection.close()


def effective_notification_preferences(operational_path, workspace, person) -> tuple[dict, dict]:
    """Read this person's overrides, falling back to notify.* field by field."""
    from . import policy
    connection = _connect(operational_path)
    try:
        row = connection.execute(
            "SELECT * FROM notification_preferences WHERE workspace = ? AND person = ?",
            (workspace, person),
        ).fetchone()
    finally:
        connection.close()
    overrides = dict(row) if row else {}
    sources = {field: "person" if overrides.get(field) is not None else "installation"
               for field in PREFERENCE_FIELDS}
    values = {field: overrides[field] if sources[field] == "person"
              else policy._store().get_raw(f"notify.{field}") for field in PREFERENCE_FIELDS}
    return values, sources


def notification_preferences_projection(notifier, operational_path, workspace, person, now) -> dict:
    """Overlay personal preferences on the shared delivery contract."""
    from .attention import notification_preferences_projection as installation_projection
    from .notification_decision import quiet_hours_status
    values, sources = effective_notification_preferences(operational_path, workspace, person)
    result = installation_projection(notifier, operational_path, now)
    active, boundary = quiet_hours_status(now, values["quiet_hours"], values["quiet_hours_timezone"])
    result["quiet_hours"].update(window=values["quiet_hours"], timezone=values["quiet_hours_timezone"],
                                 active=active, next_boundary_at=boundary)
    result["summaries"].update(max_count=values["digest_max_count"], max_age_seconds=values["digest_max_age_seconds"])
    return {**result, "sources": sources}


def _preferences_identity(request, service):
    """Return ((operational path, workspace, person), None) or (None, refusal).

    The person is the bearer principal when a credential is presented, else the
    browser actor; the workspace is the native request scope's, else ``local``.
    """
    from .principals import FULL_SCOPE, READ_ONLY_SCOPE
    principal = None
    if request.headers.get("Authorization"):
        principal, error = request._agent_auth(
            required_scope=FULL_SCOPE if request.command == "POST" else READ_ONLY_SCOPE)
        if error:
            return None, error
    person = (principal.principal_id if principal else getattr(request, "_native_browser_actor", None)
              or request.headers.get("Tailscale-User-Login") or "web")
    workspace = str(getattr(getattr(service.graph, "scope", None), "workspace", "local"))
    return (service.state_root / "operational.db", workspace, person), None


def _policy_refusal(exc) -> tuple[int, dict]:
    """Map a policy refusal to the status and body the policy write route uses."""
    from . import policy
    status = (500 if exc.code == policy.ERR_TRANSACTION_FAILED
              else 403 if exc.code in {policy.ERR_SAFETY_CEILING, policy.ERR_SAFETY_FLOOR} else 400)
    return status, {"error": exc.code, "detail": exc.detail or ""}


def preferences_response(request, service, body=None, *, owner_required=False) -> tuple[int, dict]:
    """The caller's own effective preferences, after saving ``body`` when given.

    Returns (status, payload). Browser writes pass ``owner_required`` so a
    non-owner browser actor is refused before anything is stored.
    """
    from .policy import PolicyError
    identity, refusal = _preferences_identity(request, service)
    if refusal:
        return refusal
    if owner_required and not getattr(request, "_native_browser_owner", True):
        return 403, {"error": "owner_required"}
    try:
        if body is not None:
            save_notification_preferences(*identity, body)
        return 200, notification_preferences_projection(service.notifier, *identity, time.time())
    except PolicyError as exc:
        return _policy_refusal(exc)


def get_preferences(request, service, _parsed, _match) -> None:
    """GET route handler shared by the browser and Agent API reads."""
    status, payload = preferences_response(request, service)
    request._send_json(payload, status=status)


def post_preferences(request, service, parsed, _match) -> None:
    """POST route handler shared by the browser and Agent API writes.

    The Agent API result goes through the idempotent POST context; browser
    writes reply directly and keep the owner check.
    """
    ctx = request._post_ctx
    agent_write = parsed.path.startswith(_AGENT_API_ROUTES)
    status, payload = preferences_response(request, service, ctx.body, owner_required=not agent_write)
    if agent_write:
        ctx.result, ctx.result_status = payload, status
    else:
        request._send_json(payload, status=status)


class PushRegistrationError(ValueError):
    """Stable validation error whose message never includes submitted data."""


@dataclass(frozen=True)
class Registration:
    device_id: str
    bundle_id: str
    environment: str
    token: str
    token_fingerprint: str

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.device_id, self.bundle_id, self.environment


@dataclass(frozen=True)
class CurrentDevice:
    """Delivery lookup whose secret value came only from operational storage."""

    token_fingerprint: str
    token: str
    device_id: str
    bundle_id: str
    environment: str
    platform: str
    graph_event_id: str
    registered_at: str


def validate_registration(body: dict) -> Registration:
    required = ("device_id", "token", "bundle_id", "environment")
    if any(not isinstance(body.get(key), str) for key in required):
        raise PushRegistrationError("device_id, token, bundle_id, and environment are required")
    device_id = body["device_id"].strip()
    token = body["token"].strip()
    bundle_id = body["bundle_id"].strip()
    environment = body["environment"].strip().lower()
    if not DEVICE_ID.fullmatch(device_id):
        raise PushRegistrationError("device_id is invalid")
    if not APNS_TOKEN.fullmatch(token) or len(token) % 2:
        raise PushRegistrationError("token is invalid")
    if not BUNDLE_ID.fullmatch(bundle_id) or ".." in bundle_id:
        raise PushRegistrationError("bundle_id is invalid")
    if environment not in ENVIRONMENTS:
        raise PushRegistrationError("environment must be sandbox or production")
    return Registration(device_id, bundle_id, environment, token.lower(),
                        hashlib.sha256(bytes.fromhex(token)).hexdigest())


def _connect(operational_path: str | Path) -> sqlite3.Connection:
    path = Path(operational_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(_DDL)
    return connection


def current_device(
    operational_path: str | Path,
    *,
    token_fingerprint: str | None = None,
    device_id: str | None = None,
    bundle_id: str | None = None,
    environment: str | None = None,
) -> CurrentDevice | None:
    """Resolve a current token from operational storage for a future sender."""
    if token_fingerprint is not None:
        where, params = "token_fingerprint = ?", (token_fingerprint,)
    elif None not in (device_id, bundle_id, environment):
        where = "device_id = ? AND bundle_id = ? AND environment = ?"
        params = (device_id, bundle_id, environment)
    else:
        raise ValueError("fingerprint or complete device identity is required")
    connection = _connect(operational_path)
    try:
        row = connection.execute(
            f"SELECT * FROM push_devices WHERE {where}", params).fetchone()
    finally:
        connection.close()
    return CurrentDevice(**dict(row)) if row else None


def current_devices(operational_path: str | Path) -> list[CurrentDevice]:
    """Enumerate current delivery targets without leaking them to the graph."""
    connection = _connect(operational_path)
    try:
        rows = connection.execute(
            "SELECT * FROM push_devices ORDER BY registered_at, token_fingerprint"
        ).fetchall()
    finally:
        connection.close()
    return [CurrentDevice(**dict(row)) for row in rows]


def device_count(graph, operational_path: str | Path) -> int:
    """How many devices this graph's notifier pushes to.

    register_device writes the native push registry, so the count comes from
    there; ``operational_path`` is not read.
    """
    from .storage.push_registry import PushRegistry
    return len(PushRegistry(graph).current_devices())


def record_send_summary(operational_path: str | Path, summary: dict) -> None:
    """Persist a caller-sanitized aggregate for operational diagnosis."""
    recorded_at = datetime.now(timezone.utc).isoformat()
    connection = _connect(operational_path)
    try:
        with connection:
            connection.execute(
                "INSERT OR REPLACE INTO push_send_state(channel, summary, recorded_at) "
                "VALUES ('apns', ?, ?)",
                (json.dumps(summary, sort_keys=True, separators=(",", ":")), recorded_at),
            )
    finally:
        connection.close()


def read_push_health(operational_path: str | Path) -> dict:
    """Read APNs routing/health without creating a missing operational DB."""
    path = Path(operational_path)
    if not path.is_file():
        return {"registered_device_count": 0, "environment": "none", "last_send": None}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "push_devices" not in tables:
            return {"registered_device_count": 0, "environment": "none", "last_send": None}
        rows = connection.execute("SELECT environment FROM push_devices").fetchall()
        environments = {row[0] for row in rows}
        routing = ("none" if not environments else next(iter(environments))
                   if len(environments) == 1 else "mixed")
        last = None
        if "push_send_state" in tables:
            row = connection.execute(
                "SELECT summary, recorded_at FROM push_send_state WHERE channel='apns'"
            ).fetchone()
            if row:
                last = {**json.loads(row[0]), "recorded_at": row[1]}
        return {"registered_device_count": len(rows), "environment": routing,
                "last_send": last}
    finally:
        connection.close()


def prune_unregistered_device(
    graph, operational_path: str | Path, device: CurrentDevice,
) -> bool:
    """Remove exactly a stale token and append fingerprint-only provenance."""
    with graph.lock:
        connection = _connect(operational_path)
        try:
            with connection:
                deleted = connection.execute(
                    "DELETE FROM push_devices WHERE token_fingerprint = ?",
                    (device.token_fingerprint,),
                ).rowcount
                if not deleted:
                    return False
                event = graph.put_node("Event", {
                    "kind": "push.device_unregistered",
                    "token_fingerprint": device.token_fingerprint,
                    "platform": device.platform,
                    "reason": "apns_unregistered",
                    "unregistered_at": datetime.now(timezone.utc).isoformat(),
                }, {"creator": "agentos"})
                graph.put_edge(event.id, device.graph_event_id, "derived_from")
                return True
        finally:
            connection.close()


def register_device(
    graph, body: dict, *, operational_path: str | Path, actor: str = "ios"
) -> dict:
    """Register a device in the native push registry; ``operational_path`` is not read."""
    from .storage.push_registry import PushRegistry
    return PushRegistry(graph).register(body)


def _response(
    event_id: str, registration: Registration, *, created: bool,
    supersedes: str | None = None,
) -> dict:
    response = {
        "registration_id": event_id,
        "device_id": registration.device_id,
        "bundle_id": registration.bundle_id,
        "environment": registration.environment,
        "created": created,
    }
    if supersedes:
        response["supersedes"] = supersedes
    return response
