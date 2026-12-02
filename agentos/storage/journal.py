"""Commit-ordered journal. The workspace head lock lives until transaction commit."""

import hashlib
import json
from datetime import timezone
from uuid import uuid4

from agentos.ids import canonical_json, without_nul
from .database import StorageError, require_project


def append(conn, scope, project, *, stream: str, version: int, kind: str, payload: dict):
    if type(version) is not int or version < 0:
        raise ValueError("storage.invalid_stream_version")
    require_project(conn, scope, project, write=True)
    return _append(conn, scope.workspace, project, scope.principal,
                   stream=stream, version=version, kind=kind, payload=payload)


def _append(conn, workspace, project, principal, *, stream, version, kind, payload):
    """Caller owns authorization and transaction; catalog calls need the admin role."""
    head = conn.execute(
        "SELECT position,hash FROM journal_heads WHERE workspace_id=%s FOR UPDATE",
        (workspace,)).fetchone()
    if head is None:
        raise StorageError("storage.workspace_unavailable")
    position, identity = head["position"] + 1, uuid4()
    recorded_at = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    envelope = {"workspace": str(workspace), "project": str(project) if project else None,
                "principal": str(principal) if principal else None, "position": position,
                "id": str(identity), "stream": stream, "version": version,
                "kind": kind, "payload": payload,
                "recorded_at": recorded_at.astimezone(timezone.utc).isoformat()}
    body = canonical_json(envelope)
    if "\\u0000" in body:  # PostgreSQL JSON cannot read a NUL character back
        body = canonical_json(without_nul(envelope))
    body = body.encode("utf-8")
    digest = hashlib.sha256(head["hash"].encode("ascii") + body).hexdigest()
    conn.execute("INSERT INTO journal(workspace_id,position,id,project_id,principal_id,"
                 "stream,version,kind,body,hash,recorded_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (workspace, position, identity, project, principal,
                  stream, version, kind, body, digest, recorded_at))
    conn.execute("UPDATE journal_heads SET position=%s,hash=%s WHERE workspace_id=%s",
                 (position, digest, workspace))
    return position


def verified_envelope(workspace, row, expected, previous):
    """Validate typed columns against the exact, hash-bound journal envelope."""
    position, identity, project, principal, stream, version, kind, body, digest, recorded_at = row
    envelope = json.loads(bytes(body))
    expected_fields = {"workspace": str(workspace), "position": position,
                       "id": str(identity), "project": str(project) if project else None,
                       "principal": str(principal) if principal else None, "stream": stream,
                       "version": version, "kind": kind,
                       "recorded_at": recorded_at.astimezone(timezone.utc).isoformat()}
    if position != expected or any(envelope.get(k) != v for k, v in expected_fields.items()):
        raise StorageError("storage.journal_envelope_mismatch")
    computed = hashlib.sha256(previous.encode("ascii") + bytes(body)).hexdigest()
    if computed != digest:
        raise StorageError("storage.journal_hash_mismatch")
    return envelope


def verify(conn, workspace):
    """Administration-only full workspace verification, never a request-path scan."""
    previous, expected = "", 1
    with conn.cursor(name="verify_journal") as cursor:
        cursor.execute("SELECT position,id,project_id,principal_id,stream,version,kind,body,hash,recorded_at "
                       "FROM agentos.journal WHERE workspace_id=%s ORDER BY position", (workspace,))
        for row in cursor:
            verified_envelope(workspace, row, expected, previous)
            previous, expected = row[8], expected + 1
    head = conn.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s",
                        (workspace,)).fetchone()
    if head != (expected - 1, previous):
        raise StorageError("storage.journal_head_mismatch")
    return {"entries": expected - 1, "hash": previous, "healthy": True}


def envelopes(conn, workspace, kind):
    """Stream one fact kind in a caller-owned cold snapshot; verify integrity separately."""
    with conn.cursor(name=f"journal_kind_{uuid4().hex}") as cursor:
        cursor.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind=%s ORDER BY position",
                       (workspace, kind))
        for (raw,) in cursor:
            yield json.loads(bytes(raw))
