"""Administration-only catalog facts in the same commit-ordered workspace journal.

No credential material belongs in these tables. Facts identify the database
session actor, not an inferred human. Raw migration SQL remains trusted; cold
comparison detects catalog drift but cannot prevent administrator tampering.
"""

import hashlib
import json
from uuid import UUID

from agentos.ids import canonical_json
from .database import StorageError
from .journal import _append, verify as verify_journal


KEYS = {"workspaces": ("id",), "people": ("id",), "principals": ("id",),
        "projects": ("id",), "hosts": ("id",), "checkouts": ("host_id", "root"),
        "memberships": ("project_id", "principal_id")}


def _plain(row):
    return {key: str(value) if isinstance(value, UUID) else value for key, value in row.items()}


def _key(table, row):
    return {name: row[name] for name in KEYS[table]}


def _stream(table, key):
    return "catalog:" + table + ":" + hashlib.sha256(canonical_json(key).encode()).hexdigest()


def row(conn, workspace, table, **key):
    """Lock an exact catalog row before a supported administration mutation."""
    from psycopg import sql
    from psycopg.rows import dict_row

    if table not in KEYS or set(key) != set(KEYS[table]):
        raise ValueError("storage.invalid_catalog_key")
    scope_column = "id" if table == "workspaces" else "workspace_id"
    predicates = [sql.SQL("{}=%s").format(sql.Identifier(name)) for name in (scope_column, *key)]
    with conn.cursor(row_factory=dict_row) as cursor:
        value = cursor.execute(sql.SQL("SELECT * FROM {} WHERE {} FOR UPDATE").format(
            sql.Identifier("agentos", table), sql.SQL(" AND ").join(predicates)), (workspace, *key.values())).fetchone()
        return _plain(value) if value else None


def record(conn, workspace, table, prior, current):
    """Called in the catalog mutation transaction; a failed fact rolls it back."""
    from psycopg.rows import dict_row

    if table not in KEYS or (prior is None and current is None):
        raise ValueError("storage.invalid_catalog_fact")
    prior = _plain(prior) if prior is not None else None
    current = _plain(current) if current is not None else None
    key = _key(table, current if current is not None else prior)
    if prior is not None and _key(table, prior) != key:
        raise StorageError("storage.catalog_identity_changed")
    stream = _stream(table, key)
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET LOCAL search_path TO agentos,pg_catalog")
        cursor.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE", (workspace,))
        last = cursor.execute("SELECT version,body FROM journal WHERE workspace_id=%s AND stream=%s ORDER BY version DESC LIMIT 1",
                              (workspace, stream)).fetchone()
        if last and json.loads(bytes(last["body"]))["payload"]["current"] != prior:
            raise StorageError("storage.catalog_unrecorded_drift")
        if prior == current and last:
            return
        actor = cursor.execute("SELECT session_user AS actor").fetchone()["actor"]
        _append(cursor, workspace, None, None, stream=stream, version=last["version"] + 1 if last else 0,
                kind="catalog.changed", payload={"schema": "agentos.catalog-history.v1", "table": table,
                    "key": key, "prior": prior, "current": current, "database_actor": actor})


def _actual(conn, workspace):
    from psycopg import sql
    from psycopg.rows import dict_row

    actual = {}
    with conn.cursor(row_factory=dict_row) as cursor:
        for table in KEYS:
            query = sql.SQL("SELECT * FROM {} WHERE {}=%s").format(sql.Identifier("agentos", table),
                         sql.Identifier("id" if table == "workspaces" else "workspace_id"))
            for value in cursor.execute(query, (workspace,)):
                value = _plain(value)
                actual[_stream(table, _key(table, value))] = (table, value)
    return actual


def _replay(conn, workspace):
    states, versions = {}, {}
    with conn.cursor(name="catalog_replay") as cursor:
        cursor.execute("SELECT stream,version,body FROM agentos.journal WHERE workspace_id=%s AND kind='catalog.changed' ORDER BY position",
                       (workspace,))
        for stream, version, raw in cursor:
            body = json.loads(bytes(raw))["payload"]
            table, current, prior = body["table"], body["current"], body["prior"]
            if (body.get("schema") != "agentos.catalog-history.v1" or table not in KEYS
                    or version != versions.get(stream, -1) + 1
                    or _stream(table, body["key"]) != stream
                    or stream in states and states[stream] != prior):
                raise StorageError("storage.catalog_history_invalid")
            for value in (prior, current):
                if value is not None and _key(table, value) != body["key"]:
                    raise StorageError("storage.catalog_history_identity_mismatch")
            states[stream], versions[stream] = current, version
    return states


def comparison(conn, workspace):
    """Caller owns a stable administration snapshot. Never repairs or grants access."""
    states, actual = _replay(conn, workspace), _actual(conn, workspace)
    missing = sorted(actual.keys() - states.keys())
    drift = sorted(key for key, value in states.items() if value != (actual[key][1] if key in actual else None))
    return {"equal": not missing and not drift, "uncovered_rows": missing, "mismatched_rows": drift,
            "recorded_rows": len(states), "current_rows": len(actual)}


def baseline(conn, workspace):
    """Explicit adoption of catalog rows from older schema versions, never grants."""
    with conn.transaction():
        conn.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE", (workspace,))
        verify_journal(conn, workspace)
        state = comparison(conn, workspace)
        if state["mismatched_rows"]:
            raise StorageError("storage.catalog_unrecorded_drift")
        actual = _actual(conn, workspace)
        for key in state["uncovered_rows"]:
            table, value = actual[key]
            record(conn, workspace, table, None, value)
        return {"baselined_rows": len(state["uncovered_rows"]), **comparison(conn, workspace)}
