"""Import a closed request ledger without guessing ownership or replaying work."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

from agentos.postgres_import import _row_digest
from .database import StorageError


TABLES = ("agent_api_idempotency", "agent_api_scoped_idempotency")
COLUMNS = ("key", "route", "request_digest", "state", "owner_instance",
           "response_status", "response_json", "created_at", "updated_at")


@contextmanager
def snapshot(path):
    path = Path(path).resolve(strict=True)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm")):
        raise StorageError("storage.closed_replay_snapshot_required")
    with tempfile.TemporaryDirectory(prefix="aos-replay-import-") as root:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(Path(root) / "replay.sqlite3")) as copy:
            source.backup(copy)
            copy.row_factory = sqlite3.Row
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise StorageError("storage.replay_source_integrity_failed")
            actual = {r[0] for r in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not actual or actual - set(TABLES):
                raise StorageError("storage.replay_unknown_source_tables")
            for table in actual:
                expected = set(COLUMNS) | ({"principal_id"} if table == TABLES[1] else set())
                if {r[1] for r in copy.execute(f"PRAGMA table_info({table})")} != expected:
                    raise StorageError("storage.replay_unknown_source_columns")
            yield copy, actual


def import_replay(conn, workspace, path, principal_mapping):
    """Migration connection only; source copy and target commit are all-or-none.

    Bind every old principal to its exact pre-enrolled legacy-agent-api subject.
    Retain all source row bytes privately, including unowned responses. Pending
    reservations become ambiguous; neither this import nor a retry runs work.
    """
    with snapshot(path) as (source, tables), conn.transaction():
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("LOCK TABLE agentos.request_replay,agentos.replay_import_rows,agentos.replay_imports IN SHARE ROW EXCLUSIVE MODE")
        for table in ("request_replay", "replay_import_rows", "replay_imports"):
            if conn.execute(f"SELECT 1 FROM agentos.{table} WHERE workspace_id=%s LIMIT 1", (workspace,)).fetchone():
                raise StorageError("storage.replay_target_not_empty")
        ids = {row[0] for row in source.execute("SELECT DISTINCT principal_id FROM agent_api_scoped_idempotency")} if TABLES[1] in tables else set()
        if ids != set(principal_mapping) or len(set(principal_mapping.values())) != len(ids):
            raise StorageError("storage.replay_explicit_identity_mapping_required")
        for old, new in principal_mapping.items():
            binding = conn.execute("SELECT provider,subject FROM agentos.principals WHERE workspace_id=%s AND id=%s FOR SHARE",
                                   (workspace, new)).fetchone()
            if binding != ("legacy-agent-api", old):
                raise StorageError("storage.replay_identity_binding_mismatch")
        digest, count = hashlib.sha256(), 0
        for table in TABLES:
            if table not in tables:
                continue
            order = "principal_id,key" if table == TABLES[1] else "key"
            for source_row in source.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                row = dict(source_row)
                old = row.get("principal_id", "")
                mapped = principal_mapping.get(old) if table == TABLES[1] else None
                body = json.dumps(row, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
                checksum = hashlib.sha256(body).hexdigest()
                conn.execute("INSERT INTO agentos.replay_import_rows VALUES(%s,%s,%s,%s,%s,%s,%s)",
                             (workspace, table, old, row["key"], body, checksum, mapped))
                _row_digest(digest, (table, old, row["key"], checksum, str(mapped) if mapped else None))
                if mapped is not None:
                    values = _native(row)
                    conn.execute("INSERT INTO agentos.request_replay(workspace_id,principal_id," + ",".join(COLUMNS) + ") "
                                 "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (workspace, mapped, *values))
                count += 1
        conn.execute("INSERT INTO agentos.replay_imports VALUES(%s,%s,%s)", (workspace, count, digest.hexdigest()))
        report = verify(conn, workspace)
        if not report["healthy"]:
            raise StorageError("storage.replay_import_comparison_failed")
        return report


def _native(row):
    values = dict(row)
    if values["state"] == "pending":
        values["state"] = "ambiguous"
    return tuple(values[column] for column in COLUMNS)


def verify(conn, workspace):
    """Check private source bytes and mapped rows; never return response bodies."""
    manifest = conn.execute("SELECT row_count,digest FROM agentos.replay_imports WHERE workspace_id=%s", (workspace,)).fetchone()
    digest, count, equal = hashlib.sha256(), 0, True
    with conn.cursor(name="verify_replay_import") as cursor:
        cursor.execute("SELECT source_table,principal_id,key,body,digest,mapped_principal FROM agentos.replay_import_rows "
                       'WHERE workspace_id=%s ORDER BY source_table COLLATE "C",principal_id COLLATE "C",key COLLATE "C"', (workspace,))
        for table, old, key, raw, checksum, mapped in cursor:
            body = bytes(raw)
            row = json.loads(body)
            equal &= hashlib.sha256(body).hexdigest() == checksum
            equal &= row["key"] == key and row.get("principal_id", "") == old
            _row_digest(digest, (table, old, key, checksum, str(mapped) if mapped else None))
            if table == TABLES[1]:
                actual = conn.execute("SELECT " + ",".join(COLUMNS) + " FROM agentos.request_replay "
                                      "WHERE workspace_id=%s AND principal_id=%s AND key=%s", (workspace, mapped, key)).fetchone()
                equal &= actual == _native(row)
            else:
                equal &= mapped is None
            count += 1
    equal &= (manifest == (count, digest.hexdigest())) if manifest else count == 0
    return {"healthy": bool(equal), "imported_rows": count, "source_rows_sha256": digest.hexdigest(),
            "uncertain_requests_reexecuted": False}
