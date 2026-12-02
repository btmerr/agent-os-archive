"""Native bearer resolution; issuance belongs to a separate administration role."""

from contextlib import contextmanager
import secrets
import time
from uuid import UUID

from agentos.principals import PrincipalStore, PrincipalError, FULL_SCOPE, READ_ONLY_SCOPE, _token_hash, _expiry, _timestamp, _PRESERVE_EXPIRY
from .bearer_history import current, record, principal
from .database import StorageError


class PostgresPrincipalStore:
    def __init__(self, database, workspace):
        if not isinstance(workspace, UUID):
            raise ValueError("storage.bearer_workspace_required")
        self.database, self.workspace = database, workspace

    def configured(self):
        with self.database.pool.connection() as conn:
            return conn.execute("SELECT agentos.bearer_configured(%s) AS configured",
                (self.workspace,)).fetchone()["configured"]

    def resolve(self, token, *, required_scope=READ_ONLY_SCOPE):
        if not isinstance(token, str) or not token:
            raise PrincipalError("unauthorized", "A valid bearer token is required")
        with self.database.pool.connection() as conn:
            result = conn.execute("SELECT agentos.resolve_bearer(%s,%s,%s) AS result",
                (self.workspace, _token_hash(token), required_scope)).fetchone()["result"]
        if "error" in result:
            raise PrincipalError(result["error"])
        return principal(result)


class CredentialAdmin:
    """Explicit pre-enrolled identities only. Never reads a legacy token file."""

    def __init__(self, conn, workspace):
        if not isinstance(workspace, UUID):
            raise ValueError("storage.bearer_workspace_required")
        self.conn, self.workspace = conn, workspace

    @contextmanager
    def transaction(self):
        from psycopg.rows import dict_row
        with self.conn.transaction(), self.conn.cursor(row_factory=dict_row) as cursor:
            if not cursor.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS allowed "
                    "FROM pg_namespace WHERE nspname='agentos'").fetchone()["allowed"]:
                raise StorageError("storage.bearer_administration_required")
            cursor.execute("SET LOCAL search_path TO agentos,pg_catalog")
            if cursor.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE",
                    (self.workspace,)).fetchone() is None:
                raise StorageError("storage.workspace_unavailable")
            yield cursor

    def identity(self, cursor, subject):
        row = cursor.execute("SELECT id,revoked FROM principals WHERE workspace_id=%s "
            "AND provider='legacy-agent-api' AND subject=%s", (self.workspace, subject)).fetchone()
        if row is None:
            raise StorageError("storage.bearer_explicit_identity_required")
        return row

    def enroll(self, subject, token, *, scope=FULL_SCOPE, expires_at=None):
        from psycopg.errors import UniqueViolation
        PrincipalStore._validate(subject, token, scope)
        expiry, now = _expiry(expires_at), _timestamp(time.time())
        try:
            with self.transaction() as cursor:
                identity = self.identity(cursor, subject)
                if identity["revoked"]:
                    raise PrincipalError("principal_revoked")
                if current(cursor, self.workspace, identity["id"]):
                    raise PrincipalError("principal_exists")
                return record(cursor, self.workspace, identity["id"], None, _token_hash(token),
                    {"principal_id": subject, "scope": scope, "expires_at": expiry, "created_at": now,
                     "rotated_at": now, "revoked_at": None, "owner": False, "epoch": 0, "fenced": False}, "enroll")
        except UniqueViolation as exc:
            raise PrincipalError("principal_exists") from exc

    def create(self, subject, **options):
        token = secrets.token_urlsafe(32)
        return self.enroll(subject, token, **options), token

    def get(self, subject):
        with self.transaction() as cursor:
            row = current(cursor, self.workspace, self.identity(cursor, subject)["id"])
            if row is None:
                raise PrincipalError("principal_not_found")
            return principal(row["metadata"])

    def list(self):
        with self.transaction() as cursor:
            rows = cursor.execute("SELECT metadata FROM bearer_credentials WHERE workspace_id=%s "
                "ORDER BY metadata->>'principal_id'", (self.workspace,)).fetchall()
            return [principal(row['metadata']) for row in rows]

    def change(self, subject, operation, transform):
        from psycopg.errors import UniqueViolation
        try:
            with self.transaction() as cursor:
                identity = self.identity(cursor, subject)
                row = current(cursor, self.workspace, identity["id"])
                if row is None:
                    raise PrincipalError("principal_not_found")
                if operation != "revoke" and (identity["revoked"] or row["metadata"]["revoked_at"] is not None):
                    raise PrincipalError("principal_revoked")
                metadata, token_hash = transform(dict(row["metadata"]), row["token_hash"])
                return record(cursor, self.workspace, identity["id"], row, token_hash, metadata, operation)
        except UniqueViolation as exc:
            raise PrincipalError("principal_token_exists") from exc

    def rotate(self, subject, *, token=None, expires_at=_PRESERVE_EXPIRY):
        replacement = token or secrets.token_urlsafe(32)
        def transform(metadata, _hash):
            PrincipalStore._validate(subject, replacement, metadata["scope"])
            if _token_hash(replacement) == _hash:
                raise PrincipalError("principal_replacement_required")
            expiry = metadata["expires_at"] if expires_at is _PRESERVE_EXPIRY else _expiry(expires_at)
            return {**metadata, "expires_at": expiry, "rotated_at": _timestamp(time.time()), "fenced": False}, _token_hash(replacement)
        return self.change(subject, "rotate", transform), replacement

    def revoke(self, subject):
        return self.change(subject, "revoke", lambda meta, hashed:
            ({**meta, "revoked_at": meta["revoked_at"] or _timestamp(time.time())}, hashed))

    def set_owner(self, subject, owner):
        if type(owner) is not bool:
            raise ValueError("storage.bearer_owner_boolean_required")
        return self.change(subject, "owner", lambda meta, hashed: ({**meta, "owner": owner}, hashed))

    def fence(self):
        """Administrative restore step; every credential needs explicit rotation."""
        with self.transaction() as cursor:
            rows = cursor.execute("SELECT * FROM bearer_credentials WHERE workspace_id=%s ORDER BY principal_id",
                (self.workspace,)).fetchall()
            for row in rows:
                metadata = {**row["metadata"], "epoch": row["metadata"]["epoch"] + 1, "fenced": True}
                record(cursor, self.workspace, row["principal_id"], row, row["token_hash"], metadata, "fence")
            return {"fenced_credentials": len(rows)}
