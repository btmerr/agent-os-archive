"""Hashed bearer credentials for authenticated Agent API principals.

Principal credentials are mutable operational state, not graph artifacts.  The
raw token is returned only when it is created or rotated; ``operational.db``
stores only its SHA-256 digest.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Callable


FULL_SCOPE = "full"
READ_ONLY_SCOPE = "read-only"
SCOPES = frozenset({FULL_SCOPE, READ_ONLY_SCOPE})
LEGACY_PRINCIPAL_ID = "legacy-agent"
_PRINCIPAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PRESERVE_EXPIRY = object()

_DDL = """
CREATE TABLE IF NOT EXISTS agent_principals (
    principal_id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    rotated_at TEXT NOT NULL,
    revoked_at TEXT,
    owner INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS agent_principals_token_hash
    ON agent_principals(token_hash);
"""


class PrincipalError(RuntimeError):
    """Stable, secret-free principal storage or authentication failure."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code)


@dataclass(frozen=True)
class Principal:
    principal_id: str
    scope: str
    expires_at: str | None
    created_at: str
    rotated_at: str
    revoked_at: str | None
    #: The owner's own device holds this token (the iPhone app): its answers
    #: to owner cards count like the browser's. Set only from the host CLI.
    owner: bool = False

    def as_dict(self) -> dict[str, str | None]:
        return asdict(self)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace(
        "+00:00", "Z")


def _expiry(value: str | float | int | datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (float, int)) and not isinstance(value, bool):
        parsed = datetime.fromtimestamp(float(value), timezone.utc)
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PrincipalError(
                "principal_expiry_invalid", "expiry must be an ISO-8601 timestamp"
            ) from exc
    else:
        raise PrincipalError(
            "principal_expiry_invalid", "expiry must be an ISO-8601 timestamp"
        )
    if parsed.tzinfo is None:
        raise PrincipalError(
            "principal_expiry_invalid", "expiry must include a timezone"
        )
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class PrincipalStore:
    """Small SQLite-backed credential registry beside other operational data."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_DDL)
            columns = {row["name"] for row in connection.execute(
                "PRAGMA table_info(agent_principals)")}
            if "owner" not in columns:
                # A store from before the owner mark: add the column once.
                # Two openers racing on that first open both see it missing;
                # the loser's ALTER fails and the column is there anyway.
                try:
                    connection.execute(
                        "ALTER TABLE agent_principals "
                        "ADD COLUMN owner INTEGER NOT NULL DEFAULT 0")
                    connection.commit()
                except sqlite3.OperationalError:
                    if "owner" not in {row["name"] for row in connection.execute(
                            "PRAGMA table_info(agent_principals)")}:
                        raise

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @staticmethod
    def _validate(principal_id: str, token: str, scope: str) -> None:
        if not isinstance(principal_id, str) or not _PRINCIPAL_ID.fullmatch(
                principal_id):
            raise PrincipalError(
                "principal_id_invalid",
                "principal id must be 1-128 letters, numbers, '.', '_', ':', or '-'",
            )
        if scope not in SCOPES:
            raise PrincipalError(
                "principal_scope_invalid", "scope must be full or read-only"
            )
        # The retired token-file contract imposed no length floor; migration
        # must preserve every non-empty credential that it previously accepted.
        if (not isinstance(token, str) or not token
                or (len(token) < 16
                    and principal_id != LEGACY_PRINCIPAL_ID)
                or token != token.strip()):
            raise PrincipalError(
                "principal_token_invalid", "token must be at least 16 characters"
            )

    @staticmethod
    def _principal(row: sqlite3.Row) -> Principal:
        return Principal(**{
            key: row[key] for key in (
                "principal_id", "scope", "expires_at", "created_at",
                "rotated_at", "revoked_at")
        }, owner=bool(row["owner"]))

    def set_owner(self, principal_id: str, owner: bool) -> Principal:
        """Mark (or unmark) a principal as the owner's own device."""
        self.get(principal_id)
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE agent_principals SET owner=? WHERE principal_id=?",
                (1 if owner else 0, principal_id))
            connection.commit()
        return self.get(principal_id)

    def enroll(
        self, principal_id: str, token: str, *, scope: str = FULL_SCOPE,
        expires_at: str | float | int | datetime | None = None,
    ) -> Principal:
        """Enroll a caller-supplied high-entropy token without retaining it."""
        self._validate(principal_id, token, scope)
        expiry = _expiry(expires_at)
        now = _timestamp(self.clock())
        try:
            with closing(self._connect()) as connection:
                connection.execute(
                    "INSERT INTO agent_principals "
                    "(principal_id, token_hash, scope, expires_at, created_at, "
                    "rotated_at, revoked_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (principal_id, _token_hash(token), scope, expiry, now, now),
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise PrincipalError(
                "principal_exists", "principal id or credential already exists"
            ) from exc
        return self.get(principal_id)

    def create(
        self, principal_id: str, *, scope: str = FULL_SCOPE,
        expires_at: str | float | int | datetime | None = None,
    ) -> tuple[Principal, str]:
        token = secrets.token_urlsafe(32)
        return self.enroll(
            principal_id, token, scope=scope, expires_at=expires_at), token

    def get(self, principal_id: str) -> Principal:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM agent_principals WHERE principal_id=?",
                (principal_id,),
            ).fetchone()
        if row is None:
            raise PrincipalError("principal_not_found", principal_id)
        return self._principal(row)

    def list(self) -> list[Principal]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM agent_principals ORDER BY principal_id"
            ).fetchall()
        return [self._principal(row) for row in rows]

    def configured(self) -> bool:
        with closing(self._connect()) as connection:
            return connection.execute(
                "SELECT 1 FROM agent_principals LIMIT 1"
            ).fetchone() is not None

    def resolve(self, token: str, *, required_scope: str = READ_ONLY_SCOPE) -> Principal:
        """Resolve a bearer token or raise a stable authentication error."""
        if required_scope not in SCOPES:
            raise PrincipalError("principal_scope_invalid", required_scope)
        if not isinstance(token, str) or not token:
            raise PrincipalError("unauthorized", "A valid bearer token is required")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM agent_principals WHERE token_hash=?",
                (_token_hash(token),),
            ).fetchone()
        if row is None:
            raise PrincipalError("unauthorized", "Bearer token is unknown")
        principal = self._principal(row)
        if principal.revoked_at is not None:
            raise PrincipalError("credential_revoked", "Bearer token was revoked")
        if principal.expires_at is not None:
            expiry = datetime.fromisoformat(
                principal.expires_at.replace("Z", "+00:00")).timestamp()
            if expiry <= self.clock():
                raise PrincipalError("credential_expired", "Bearer token expired")
        if required_scope == FULL_SCOPE and principal.scope != FULL_SCOPE:
            raise PrincipalError(
                "insufficient_scope", "A full-scope principal is required"
            )
        return principal

    def rotate(
        self, principal_id: str, *, token: str | None = None,
        expires_at: str | float | int | datetime | None | object = _PRESERVE_EXPIRY,
    ) -> tuple[Principal, str]:
        """Replace one principal's token and invalidate the previous digest."""
        current = self.get(principal_id)
        if current.revoked_at is not None:
            raise PrincipalError("principal_revoked", principal_id)
        replacement = token or secrets.token_urlsafe(32)
        self._validate(principal_id, replacement, current.scope)
        expiry = (current.expires_at if expires_at is _PRESERVE_EXPIRY
                  else _expiry(expires_at))
        now = _timestamp(self.clock())
        try:
            with closing(self._connect()) as connection:
                connection.execute(
                    "UPDATE agent_principals SET token_hash=?, expires_at=?, "
                    "rotated_at=? WHERE principal_id=?",
                    (_token_hash(replacement), expiry, now, principal_id),
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise PrincipalError(
                "principal_token_exists", "credential already belongs to a principal"
            ) from exc
        return self.get(principal_id), replacement

    def revoke(self, principal_id: str) -> Principal:
        self.get(principal_id)
        now = _timestamp(self.clock())
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE agent_principals SET revoked_at=COALESCE(revoked_at, ?) "
                "WHERE principal_id=?", (now, principal_id)
            )
            connection.commit()
        return self.get(principal_id)

    def enroll_legacy(
        self, *, token_path: str | Path | None = None,
        token: str | None = None,
    ) -> Principal | None:
        """One-time migration of the state-root legacy bearer credential."""
        try:
            return self.get(LEGACY_PRINCIPAL_ID)
        except PrincipalError as exc:
            if exc.code != "principal_not_found":
                raise
        selected = ""
        if token_path is not None:
            try:
                selected = Path(token_path).read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                pass
        if not selected:
            selected = (token or "").strip()
        if not selected:
            return None
        try:
            return self.enroll(
                LEGACY_PRINCIPAL_ID, selected, scope=FULL_SCOPE)
        except PrincipalError as exc:
            # Two first requests in an env-only compatibility embedding may
            # race to perform the one-time enrollment. The committed winner
            # is authoritative; no credential is replaced.
            if exc.code == "principal_exists":
                return self.get(LEGACY_PRINCIPAL_ID)
            raise
