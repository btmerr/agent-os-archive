"""Bounded exact snapshots of legacy principal credentials; no authentication."""

import json
import re

from .database import StorageError

TABLE = "agent_principals"
COLUMNS = {"principal_id", "token_hash", "scope", "expires_at", "created_at", "rotated_at", "revoked_at"}


def validate(row):
    if (not isinstance(row, dict) or set(row) not in (COLUMNS, COLUMNS | {"owner"})
            or not isinstance(row["principal_id"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", row["principal_id"]) is None
            or not isinstance(row["token_hash"], str) or re.fullmatch(r"[0-9a-f]{64}", row["token_hash"]) is None
            or not isinstance(row["scope"], str) or row["scope"] not in {"full", "read-only"}
            or any(not isinstance(row[key], str) for key in ("created_at", "rotated_at"))
            or any(row[key] is not None and not isinstance(row[key], str) for key in ("expires_at", "revoked_at"))
            or "owner" in row and (type(row["owner"]) is not int or row["owner"] not in {0, 1})):
        raise StorageError("storage.credential_source_row_invalid")


def rows(source):
    entry = source.execute("SELECT type FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()
    if entry is None:
        return []
    columns = {row["name"] for row in source.execute("PRAGMA table_info(agent_principals)")}
    if entry[0] != "table" or columns not in (COLUMNS, COLUMNS | {"owner"}):
        raise StorageError("storage.credential_source_schema_mismatch")
    captured = [dict(row) for row in source.execute("SELECT * FROM agent_principals ORDER BY principal_id LIMIT 10001")]
    if len(captured) > 10000:
        raise StorageError("storage.credential_source_too_large")
    size, identities, hashes = 0, set(), set()
    for row in captured:
        validate(row)
        if row["principal_id"] in identities or row["token_hash"] in hashes:
            raise StorageError("storage.credential_source_duplicate")
        identities.add(row["principal_id"])
        hashes.add(row["token_hash"])
        size += len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode())
        if size > 64 * 1024 * 1024:
            raise StorageError("storage.credential_source_too_large")
    return captured
