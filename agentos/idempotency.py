"""Crash-safe request replay for the authenticated Agent API.

The reservation is committed before a handler mutates authoritative state.
Completed responses are replayable across server restarts.  An interrupted
reservation is deliberately not retried: the mutation may already have
committed, so a later process receives an honest ambiguous result.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time


_REQUEST_COLUMNS = """
    route TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'completed', 'ambiguous')),
    owner_instance TEXT NOT NULL,
    response_status INTEGER,
    response_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS agent_api_idempotency (
    key TEXT PRIMARY KEY,
    {_REQUEST_COLUMNS}
);
CREATE TABLE IF NOT EXISTS agent_api_scoped_idempotency (
    principal_id TEXT NOT NULL,
    key TEXT NOT NULL,
    {_REQUEST_COLUMNS},
    PRIMARY KEY(principal_id,key)
);
"""


@dataclass(frozen=True)
class Decision:
    action: str
    status: int | None = None
    response_json: str | None = None


def canonical_request_digest(body: object) -> str:
    """Digest JSON values independent of object key order and whitespace."""
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class RequestIdempotency:
    """SQLite-backed leader/follower coordination for one server instance."""

    def __init__(self, path: Path, *, instance_id: str | None = None) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.instance_id = instance_id or secrets.token_hex(16)
        self._condition = threading.Condition()
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @staticmethod
    def validate_key(key: str) -> bool:
        return (
            1 <= len(key) <= 200
            and key.strip() == key
            and all(0x20 <= ord(character) < 0x7f for character in key)
        )

    def begin(self, principal_id: str, key: str, route: str, request_digest: str,
              *, follower_timeout: float = 30.0) -> Decision:
        """Reserve a request or return its exact prior outcome.

        A second thread in this process waits for its leader.  A pending row
        owned by another process is reported as ``ambiguous`` and never
        executed automatically. Old unscoped rows retain their evidence but
        cannot disclose a response or be claimed by the next caller.
        """
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("idempotency.authenticated_principal_required")
        if not self.validate_key(key):
            raise ValueError("idempotency.invalid_key")
        deadline = time.monotonic() + follower_timeout
        while True:
            with self._condition:
                with closing(self._connect()) as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(
                        "SELECT route, request_digest, state, owner_instance, "
                        "response_status, response_json "
                        "FROM agent_api_scoped_idempotency WHERE principal_id=? AND key=?",
                        (principal_id, key),
                    ).fetchone()
                    if row is None:
                        if db.execute("SELECT 1 FROM agent_api_idempotency WHERE key=?", (key,)).fetchone():
                            db.rollback()
                            return Decision("ambiguous")
                        now = time.time()
                        db.execute(
                            "INSERT INTO agent_api_scoped_idempotency "
                            "(principal_id, key, route, request_digest, state, owner_instance, "
                            "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
                            (principal_id, key, route, request_digest, self.instance_id, now, now),
                        )
                        db.commit()
                        return Decision("execute")
                    saved_route, saved_digest, state, owner, status, response = row
                    if saved_route != route or saved_digest != request_digest:
                        db.rollback()
                        return Decision("conflict")
                    if state == "completed":
                        db.rollback()
                        return Decision("replay", int(status), str(response))
                    if state == "ambiguous":
                        db.rollback()
                        return Decision("ambiguous")
                    if owner != self.instance_id:
                        # Do not rewrite the row: its original process could
                        # still be finishing during a handover.  That owner may
                        # complete, but this process must not execute.
                        db.rollback()
                        return Decision("ambiguous")
                    db.rollback()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Decision("ambiguous")
                self._condition.wait(remaining)

    def complete(self, principal_id: str, key: str, route: str, request_digest: str,
                 status: int, response_json: str) -> None:
        """Commit the exact response before it is written to the socket."""
        with self._condition:
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                cursor = db.execute(
                    "UPDATE agent_api_scoped_idempotency "
                    "SET state='completed', response_status=?, response_json=?, "
                    "updated_at=? WHERE principal_id=? AND key=? AND route=? AND request_digest=? "
                    "AND state='pending' AND owner_instance=?",
                    (status, response_json, time.time(), principal_id, key, route,
                     request_digest, self.instance_id),
                )
                if cursor.rowcount != 1:
                    db.rollback()
                    raise RuntimeError("idempotency reservation ownership was lost")
                db.commit()
            self._condition.notify_all()
