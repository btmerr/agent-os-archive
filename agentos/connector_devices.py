"""Owner-approved registry for customer-owned model connector devices.

Only public device identity belongs here.  Immutable registration and owner
action provenance is appended to the artifact graph; current activation,
challenge consumption, revocation, and removal live in mutable operational
storage.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, padding, rsa

from .ids import canonical_json


REGISTRATION_KIND = "connector_device.registration"
PAIRING_KIND = "connector_device.pairing"
PAIRING_ATTEMPT_KIND = "connector_device.pairing_attempt"
REVOCATION_KIND = "connector_device.revocation"
REMOVAL_KIND = "connector_device.removal"

_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{2,127}$")
_SENSITIVE_KEY = re.compile(
    r"(?:private|secret|credential|password|token|api[_-]?key|access[_-]?key)", re.I)
_PRIVATE_MATERIAL = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----|(?:^|\s)(?:sk-|ghp_|Bearer\s+)", re.I)
_ALLOWED_REGISTRATION_KEYS = frozenset(
    {"identity", "device_id", "public_key", "metadata", "expires_at"})

_DDL = """
CREATE TABLE IF NOT EXISTS connector_devices (
  identity TEXT PRIMARY KEY,
  public_key TEXT NOT NULL,
  metadata TEXT NOT NULL,
  registration_evidence_id TEXT NOT NULL,
  registered_at TEXT NOT NULL,
  expires_at TEXT,
  paired_at TEXT,
  pairing_answer_id TEXT,
  revoked_at TEXT,
  revocation_evidence_id TEXT
);
CREATE TABLE IF NOT EXISTS connector_pairing_challenges (
  decision_id TEXT PRIMARY KEY,
  identity TEXT NOT NULL REFERENCES connector_devices(identity) ON DELETE CASCADE,
  challenge TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  consumed_at TEXT,
  result TEXT
);
CREATE INDEX IF NOT EXISTS connector_pairing_identity
  ON connector_pairing_challenges(identity, decision_id);
"""


class ConnectorDeviceError(ValueError):
    """Stable connector-device error that never echoes submitted material."""


class DeviceUnavailable(ConnectorDeviceError):
    """The device cannot be selected for connector work."""


class PairingRejected(ConnectorDeviceError):
    """A pairing answer did not activate the device."""


@dataclass(frozen=True)
class ConnectorDevice:
    identity: str
    public_key: str
    metadata: dict
    registration_evidence_id: str
    registered_at: str
    expires_at: str | None
    paired_at: str | None
    pairing_answer_id: str | None
    revoked_at: str | None
    revocation_evidence_id: str | None

    def eligible_at(self, now: datetime) -> bool:
        return (
            self.paired_at is not None
            and self.revoked_at is None
            and (self.expires_at is None or now < _parse_time(self.expires_at))
        )


@dataclass(frozen=True)
class PairingChallenge:
    decision_id: str
    identity: str
    challenge: str
    expires_at: str

    @property
    def message(self) -> bytes:
        return self.challenge.encode("utf-8")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime:
    current = value or _utc_now()
    if current.tzinfo is None:
        raise ConnectorDeviceError("time must include a timezone")
    return current.astimezone(timezone.utc)


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ConnectorDeviceError("expiry must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ConnectorDeviceError("expiry must include a timezone")
    return parsed.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _connect(operational_path: str | Path) -> sqlite3.Connection:
    path = Path(operational_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(_DDL)
    return connection


def _validate_metadata(metadata: object) -> dict:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise ConnectorDeviceError("metadata must be an object")

    def inspect(value: object, key: str | None = None) -> None:
        if key is not None and _SENSITIVE_KEY.search(key):
            raise ConnectorDeviceError("metadata must not contain credential fields")
        if isinstance(value, Mapping):
            for nested_key, nested_value in value.items():
                if not isinstance(nested_key, str):
                    raise ConnectorDeviceError("metadata keys must be strings")
                inspect(nested_value, nested_key)
        elif isinstance(value, list):
            for item in value:
                inspect(item)
        elif value is not None and not isinstance(value, (str, int, float, bool)):
            raise ConnectorDeviceError("metadata must be JSON-compatible")
        elif isinstance(value, str) and _PRIVATE_MATERIAL.search(value):
            raise ConnectorDeviceError("metadata must not contain credential material")

    copied = json.loads(json.dumps(dict(metadata), sort_keys=True))
    inspect(copied)
    if len(canonical_json(copied).encode("utf-8")) > 16_384:
        raise ConnectorDeviceError("metadata is too large")
    return copied


def _load_public_key(value: object):
    if not isinstance(value, str) or not value.strip():
        raise ConnectorDeviceError("public_key is required")
    public_key = value.strip()
    if _PRIVATE_MATERIAL.search(public_key):
        raise ConnectorDeviceError("public_key must contain public material only")
    try:
        if public_key.startswith("-----BEGIN PUBLIC KEY-----"):
            key = serialization.load_pem_public_key(public_key.encode("ascii"))
        else:
            raw = _decode_base64(public_key)
            if len(raw) != 32:
                raise ValueError
            key = ed25519.Ed25519PublicKey.from_public_bytes(raw)
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ConnectorDeviceError("public_key is invalid") from exc
    if not isinstance(key, (
            ed25519.Ed25519PublicKey, ed448.Ed448PublicKey,
            ec.EllipticCurvePublicKey, rsa.RSAPublicKey)):
        raise ConnectorDeviceError("public_key type is unsupported")
    return public_key, key


def _decode_base64(value: str) -> bytes:
    compact = value.strip()
    return base64.b64decode(
        compact + "=" * (-len(compact) % 4), altchars=b"-_", validate=True)


def _signature_bytes(signature: bytes | str | None) -> bytes:
    if isinstance(signature, bytes) and signature:
        return signature
    if isinstance(signature, str) and signature.strip():
        try:
            return _decode_base64(signature)
        except (ValueError, binascii.Error) as exc:
            raise PairingRejected("pairing signature is invalid") from exc
    raise PairingRejected("pairing signature is required")


def _verify_signature(public_key: str, signature: bytes | str | None,
                      message: bytes) -> None:
    _, key = _load_public_key(public_key)
    supplied = _signature_bytes(signature)
    try:
        if isinstance(key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
            key.verify(supplied, message)
        elif isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(supplied, message, ec.ECDSA(hashes.SHA256()))
        else:
            try:
                key.verify(supplied, message, padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.MAX_LENGTH), hashes.SHA256())
            except InvalidSignature:
                key.verify(supplied, message, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise PairingRejected("pairing signature is invalid") from exc


def _device(row: sqlite3.Row | None) -> ConnectorDevice | None:
    if row is None:
        return None
    values = dict(row)
    values["metadata"] = json.loads(values["metadata"])
    return ConnectorDevice(**values)


def current_device(operational_path: str | Path, identity: str) -> ConnectorDevice | None:
    connection = _connect(operational_path)
    try:
        return _device(connection.execute(
            "SELECT * FROM connector_devices WHERE identity = ?", (identity,)
        ).fetchone())
    finally:
        connection.close()


def current_devices(operational_path: str | Path) -> list[ConnectorDevice]:
    connection = _connect(operational_path)
    try:
        rows = connection.execute(
            "SELECT * FROM connector_devices ORDER BY registered_at, identity"
        ).fetchall()
        return [_device(row) for row in rows]
    finally:
        connection.close()


def register_device(
    graph,
    registration: Mapping[str, object] | None = None,
    *,
    operational_path: str | Path,
    identity: str | None = None,
    device_id: str | None = None,
    public_key: str | None = None,
    metadata: Mapping[str, object] | None = None,
    expires_at: str | datetime | None = None,
    actor: str = "connector-owner",
    now: datetime | None = None,
) -> ConnectorDevice:
    """Register public identity only; private/credential fields fail closed."""
    supplied_identity, normalized_key, safe_metadata, registered, expiry, creator = registration_values(
        registration, identity=identity, device_id=device_id, public_key=public_key,
        metadata=metadata, expires_at=expires_at, actor=actor, now=now)

    with graph.lock:
        operational = _connect(operational_path)
        try:
            existing = operational.execute(
                "SELECT * FROM connector_devices WHERE identity = ?",
                (supplied_identity,),
            ).fetchone()
            if existing is not None:
                same = (existing["public_key"] == normalized_key
                        and json.loads(existing["metadata"]) == safe_metadata
                        and existing["expires_at"] == expiry)
                if same:
                    return _device(existing)
                raise ConnectorDeviceError("device identity is already registered")
            payload = {
                "kind": REGISTRATION_KIND,
                "identity": supplied_identity,
                "public_key": normalized_key,
                "metadata": safe_metadata,
                "registered_at": _timestamp(registered),
                **({"expires_at": expiry} if expiry is not None else {}),
            }
            evidence = graph.put_node("Evidence", payload, {"creator": creator})
            with operational:
                operational.execute(
                    "INSERT INTO connector_devices "
                    "(identity,public_key,metadata,registration_evidence_id,registered_at,"
                    "expires_at) VALUES (?,?,?,?,?,?)",
                    (supplied_identity, normalized_key,
                     canonical_json(safe_metadata), evidence.id,
                     payload["registered_at"], expiry),
                )
            return current_device(operational_path, supplied_identity)
        finally:
            operational.close()


def registration_values(registration=None, *, identity=None, device_id=None,
                        public_key=None, metadata=None, expires_at=None,
                        actor="connector-owner", now=None):
    """Shared validation; only public device identity may enter either store."""
    body = dict(registration or {})
    if set(body) - _ALLOWED_REGISTRATION_KEYS:
        raise ConnectorDeviceError("registration contains unsupported fields")
    supplied_identity = identity or device_id or body.get("identity") or body.get("device_id")
    supplied_key = public_key if public_key is not None else body.get("public_key")
    supplied_metadata = metadata if metadata is not None else body.get("metadata")
    supplied_expiry = expires_at if expires_at is not None else body.get("expires_at")
    if not isinstance(supplied_identity, str) or not _IDENTITY.fullmatch(supplied_identity):
        raise ConnectorDeviceError("device identity is invalid")
    normalized_key, _ = _load_public_key(supplied_key)
    safe_metadata = _validate_metadata(supplied_metadata)
    registered = _as_utc(now)
    expiry = None
    if supplied_expiry is not None:
        expiry_dt = (_as_utc(supplied_expiry) if isinstance(supplied_expiry, datetime)
                     else _parse_time(supplied_expiry))
        if expiry_dt <= registered:
            raise ConnectorDeviceError("device expiry must be in the future")
        expiry = _timestamp(expiry_dt)
    creator = actor.strip()[:128] if isinstance(actor, str) else ""
    if not creator:
        raise ConnectorDeviceError("actor is required")

    return supplied_identity, normalized_key, safe_metadata, registered, expiry, creator


def issue_pairing_challenge(
    graph,
    identity: str,
    *,
    operational_path: str | Path,
    ttl_seconds: int = 300,
    actor: str = "agentos",
    now: datetime | None = None,
    nonce_factory: Callable[[int], str] | None = None,
) -> PairingChallenge:
    """Raise the owner Decision carrying a bounded, device-signable challenge."""
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
        raise ConnectorDeviceError("pairing challenge TTL must be 1 through 3600 seconds")
    current = _as_utc(now)
    operational = _connect(operational_path)
    try:
        row = operational.execute(
            "SELECT * FROM connector_devices WHERE identity = ?", (identity,)
        ).fetchone()
        device = _device(row)
        if device is None or device.revoked_at is not None:
            raise DeviceUnavailable("connector device is unavailable")
        if device.expires_at is not None and current >= _parse_time(device.expires_at):
            raise DeviceUnavailable("connector device is unavailable")
        if device.paired_at is not None:
            raise ConnectorDeviceError("connector device is already paired")
        if nonce_factory is None:
            from secrets import token_urlsafe
            nonce = token_urlsafe(32)
        else:
            nonce = nonce_factory(32)
        if not isinstance(nonce, str) or len(nonce) < 32:
            raise ConnectorDeviceError("pairing nonce source is invalid")
        expires = current + timedelta(seconds=ttl_seconds)
        if device.expires_at is not None:
            expires = min(expires, _parse_time(device.expires_at))
        expires_text = _timestamp(expires)
        challenge = canonical_json({
            "domain": "agentos.connector_device.pairing.v1",
            "identity": identity,
            "nonce": nonce,
            "expires_at": expires_text,
        })
        with graph.lock:
            decision = graph.put_node("Decision", {
                "kind": PAIRING_KIND,
                "identity": identity,
                "challenge": challenge,
                "expires_at": expires_text,
                "title": "Pair connector device?",
                "question": "Approve this customer-owned connector device after it proves possession of its private key?",
                "options": ["approve", "reject"],
                "owner_required": True,
            }, {"creator": actor})
            graph.put_edge(decision.id, device.registration_evidence_id, "decides")
            with operational:
                operational.execute(
                    "UPDATE connector_pairing_challenges SET consumed_at=?, result='superseded' "
                    "WHERE identity=? AND consumed_at IS NULL",
                    (_timestamp(current), identity),
                )
                operational.execute(
                    "INSERT INTO connector_pairing_challenges "
                    "(decision_id,identity,challenge,expires_at) VALUES (?,?,?,?)",
                    (decision.id, identity, challenge, expires_text),
                )
        return PairingChallenge(decision.id, identity, challenge, expires_text)
    finally:
        operational.close()


def _pairing_attempt(graph, decision_id: str, identity: str, reason: str,
                     attempted_choice: str) -> None:
    evidence = graph.put_node("Evidence", {
        "kind": PAIRING_ATTEMPT_KIND,
        "decision_id": decision_id,
        "identity": identity,
        "attempted_choice": attempted_choice,
        "result": "rejected",
        "reason": reason,
    }, {"creator": "agentos"})
    if graph.get(decision_id) is not None:
        graph.put_edge(evidence.id, decision_id, "derived_from")


def answer_pairing(
    graph,
    decision_id: str,
    *,
    choice: str,
    operational_path: str | Path,
    signature: bytes | str | None = None,
    owner: str = "owner",
    now: datetime | None = None,
) -> ConnectorDevice:
    """Record the owner's answer and activate only a valid, fresh proof."""
    if choice not in {"approve", "reject"}:
        raise ConnectorDeviceError("pairing choice must be approve or reject")
    approver = owner.strip()[:128] if isinstance(owner, str) else ""
    if not approver:
        raise ConnectorDeviceError("owner is required")
    current = _as_utc(now)
    with graph.lock:
        operational = _connect(operational_path)
        try:
            row = operational.execute(
                "SELECT c.*, d.public_key, d.expires_at AS device_expires_at, "
                "d.revoked_at, d.paired_at FROM connector_pairing_challenges c "
                "JOIN connector_devices d ON d.identity=c.identity WHERE c.decision_id=?",
                (decision_id,),
            ).fetchone()
            if row is None:
                raise PairingRejected("pairing challenge is unavailable")
            identity = row["identity"]
            if row["consumed_at"] is not None:
                _pairing_attempt(graph, decision_id, identity, "replayed", choice)
                raise PairingRejected("pairing challenge was already used")
            reason = None
            if current >= _parse_time(row["expires_at"]):
                reason = "expired"
            elif row["revoked_at"] is not None:
                reason = "revoked"
            elif (row["device_expires_at"] is not None
                  and current >= _parse_time(row["device_expires_at"])):
                reason = "device_expired"
            if reason is not None:
                with operational:
                    operational.execute(
                        "UPDATE connector_pairing_challenges SET consumed_at=?, result=? "
                        "WHERE decision_id=? AND consumed_at IS NULL",
                        (_timestamp(current), reason, decision_id),
                    )
                _pairing_attempt(graph, decision_id, identity, reason, choice)
                raise PairingRejected("pairing challenge is unavailable")

            if choice == "reject":
                answer = graph.put_node("Answer", {
                    "kind": PAIRING_KIND, "choice": "reject", "identity": identity,
                    "decision_id": decision_id,
                }, {"creator": approver})
                graph.put_edge(answer.id, decision_id, "answers")
                with operational:
                    operational.execute(
                        "UPDATE connector_pairing_challenges SET consumed_at=?, result='rejected' "
                        "WHERE decision_id=? AND consumed_at IS NULL",
                        (_timestamp(current), decision_id),
                    )
                return current_device(operational_path, identity)

            try:
                _verify_signature(row["public_key"], signature,
                                  row["challenge"].encode("utf-8"))
            except PairingRejected:
                with operational:
                    operational.execute(
                        "UPDATE connector_pairing_challenges SET consumed_at=?, "
                        "result='invalid_signature' WHERE decision_id=? AND consumed_at IS NULL",
                        (_timestamp(current), decision_id),
                    )
                _pairing_attempt(graph, decision_id, identity, "invalid_signature", choice)
                raise
            answer = graph.put_node("Answer", {
                "kind": PAIRING_KIND, "choice": "approve", "identity": identity,
                "decision_id": decision_id, "proof": "verified_public_key_signature",
            }, {"creator": approver})
            graph.put_edge(answer.id, decision_id, "answers")
            paired_at = _timestamp(current)
            with operational:
                operational.execute(
                    "UPDATE connector_pairing_challenges SET consumed_at=?, result='approved' "
                    "WHERE decision_id=? AND consumed_at IS NULL",
                    (paired_at, decision_id),
                )
                operational.execute(
                    "UPDATE connector_devices SET paired_at=?, pairing_answer_id=? "
                    "WHERE identity=?",
                    (paired_at, answer.id, identity),
                )
            return current_device(operational_path, identity)
        finally:
            operational.close()


def approve_pairing(graph, decision_id: str, signature: bytes | str, *,
                    operational_path: str | Path, owner: str = "owner",
                    now: datetime | None = None) -> ConnectorDevice:
    return answer_pairing(
        graph, decision_id, choice="approve", signature=signature,
        operational_path=operational_path, owner=owner, now=now)


def reject_pairing(graph, decision_id: str, *, operational_path: str | Path,
                   owner: str = "owner", now: datetime | None = None) -> ConnectorDevice:
    return answer_pairing(
        graph, decision_id, choice="reject", operational_path=operational_path,
        owner=owner, now=now)


def revoke_device(graph, identity: str, *, operational_path: str | Path,
                  owner: str = "owner", reason: str = "owner_revoked",
                  now: datetime | None = None) -> ConnectorDevice:
    current = _as_utc(now)
    creator = owner.strip()[:128] if isinstance(owner, str) else ""
    if not creator:
        raise ConnectorDeviceError("owner is required")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 256:
        raise ConnectorDeviceError("revocation reason is invalid")
    with graph.lock:
        operational = _connect(operational_path)
        try:
            row = operational.execute(
                "SELECT * FROM connector_devices WHERE identity=?", (identity,)
            ).fetchone()
            if row is None:
                raise DeviceUnavailable("connector device is unavailable")
            if row["revoked_at"] is not None:
                return _device(row)
            revoked_at = _timestamp(current)
            evidence = graph.put_node("Evidence", {
                "kind": REVOCATION_KIND,
                "identity": identity,
                "reason": reason.strip(),
                "revoked_at": revoked_at,
                "registration_evidence_id": row["registration_evidence_id"],
            }, {"creator": creator})
            graph.put_edge(evidence.id, row["registration_evidence_id"], "derived_from")
            with operational:
                operational.execute(
                    "UPDATE connector_devices SET revoked_at=?, revocation_evidence_id=? "
                    "WHERE identity=?", (revoked_at, evidence.id, identity))
                operational.execute(
                    "UPDATE connector_pairing_challenges SET consumed_at=?, result='revoked' "
                    "WHERE identity=? AND consumed_at IS NULL",
                    (revoked_at, identity),
                )
            return current_device(operational_path, identity)
        finally:
            operational.close()


def remove_device(graph, identity: str, *, operational_path: str | Path,
                  owner: str = "owner", now: datetime | None = None) -> bool:
    removed_at = _timestamp(_as_utc(now))
    creator = owner.strip()[:128] if isinstance(owner, str) else ""
    if not creator:
        raise ConnectorDeviceError("owner is required")
    with graph.lock:
        operational = _connect(operational_path)
        try:
            row = operational.execute(
                "SELECT * FROM connector_devices WHERE identity=?", (identity,)
            ).fetchone()
            if row is None:
                return False
            evidence = graph.put_node("Evidence", {
                "kind": REMOVAL_KIND,
                "identity": identity,
                "removed_at": removed_at,
                "registration_evidence_id": row["registration_evidence_id"],
                "was_revoked": row["revoked_at"] is not None,
            }, {"creator": creator})
            graph.put_edge(evidence.id, row["registration_evidence_id"], "derived_from")
            with operational:
                operational.execute(
                    "DELETE FROM connector_devices WHERE identity=?", (identity,))
            return True
        finally:
            operational.close()


def is_device_eligible(operational_path: str | Path, identity: str, *,
                       now: datetime | None = None) -> bool:
    device = current_device(operational_path, identity)
    return device is not None and device.eligible_at(_as_utc(now))


def require_eligible_device(operational_path: str | Path, identity: str, *,
                            now: datetime | None = None) -> ConnectorDevice:
    device = current_device(operational_path, identity)
    if device is None or not device.eligible_at(_as_utc(now)):
        raise DeviceUnavailable("connector device is unavailable")
    return device


class ConnectorDeviceRegistry:
    """Small state-root-bound facade over the functional registry API."""

    def __new__(cls, graph, operational_path, *, clock=_utc_now):
        from .storage.project_graph import ProjectGraph
        if isinstance(graph, ProjectGraph):
            from .storage.connector_registry import PostgresConnectorRegistry
            return PostgresConnectorRegistry(graph, clock=clock)
        return super().__new__(cls)

    def __init__(self, graph, operational_path: str | Path,
                 *, clock: Callable[[], datetime] = _utc_now):
        self.graph = graph
        self.operational_path = Path(operational_path)
        self.clock = clock

    def register(self, identity: str, public_key: str, metadata: Mapping | None = None,
                 *, expires_at: str | datetime | None = None,
                 actor: str = "connector-owner") -> ConnectorDevice:
        return register_device(
            self.graph, operational_path=self.operational_path, identity=identity,
            public_key=public_key, metadata=metadata, expires_at=expires_at,
            actor=actor, now=self.clock())

    def issue_pairing_challenge(self, identity: str, *, ttl_seconds: int = 300,
                                actor: str = "agentos") -> PairingChallenge:
        return issue_pairing_challenge(
            self.graph, identity, operational_path=self.operational_path,
            ttl_seconds=ttl_seconds, actor=actor, now=self.clock())

    def answer_pairing(self, decision_id: str, *, choice: str,
                       signature: bytes | str | None = None,
                       owner: str = "owner") -> ConnectorDevice:
        return answer_pairing(
            self.graph, decision_id, choice=choice, signature=signature,
            operational_path=self.operational_path, owner=owner, now=self.clock())

    def revoke(self, identity: str, *, owner: str = "owner",
               reason: str = "owner_revoked") -> ConnectorDevice:
        return revoke_device(
            self.graph, identity, operational_path=self.operational_path,
            owner=owner, reason=reason, now=self.clock())

    def remove(self, identity: str, *, owner: str = "owner") -> bool:
        return remove_device(
            self.graph, identity, operational_path=self.operational_path,
            owner=owner, now=self.clock())

    def eligible(self, identity: str) -> bool:
        return is_device_eligible(
            self.operational_path, identity, now=self.clock())

    def require_eligible(self, identity: str) -> ConnectorDevice:
        return require_eligible_device(
            self.operational_path, identity, now=self.clock())
