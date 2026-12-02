"""Bounded exact values from the two legacy graph-wide bookkeeping tables."""

import json

from .database import StorageError

TABLES = {"counter": "service_counters", "queue_groom": "queue_groom_state"}
COLUMNS = {"counter": {"name", "value"},
           "queue_groom": {"singleton", "heartbeat_at", "observation_json", "accepted_fingerprint"}}


def _invalid_constant(_value):
    raise ValueError("non-finite JSON")


def retained(kind, row):
    if kind not in COLUMNS or set(row) != COLUMNS[kind]:
        raise StorageError("storage.bookkeeping_row_invalid")
    if kind == "counter":
        if (not isinstance(row["name"], str) or not 1 <= len(row["name"]) <= 4096
                or type(row["value"]) is not int or not -(2**63) <= row["value"] < 2**63):
            raise StorageError("storage.bookkeeping_row_invalid")
        key, parsed = row["name"], None
    else:
        if (type(row["singleton"]) is not int or row["singleton"] != 1
                or not isinstance(row["heartbeat_at"], str) or not isinstance(row["observation_json"], str)
                or row["accepted_fingerprint"] is not None and not isinstance(row["accepted_fingerprint"], str)):
            raise StorageError("storage.bookkeeping_row_invalid")
        try:
            json.loads(row["observation_json"], parse_constant=_invalid_constant)
            parsed = True
        except (ValueError, RecursionError):
            parsed = False
        key = "singleton"
    return {"kind": kind, "source_key": key, "recorded": row, "observation_json_valid": parsed}


def rows(source):
    result, size = {}, 0
    for kind, table in TABLES.items():
        schema = source.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
        if schema is None:
            result[kind] = []
            continue
        if schema[0] != "table" or {row["name"] for row in source.execute(f"PRAGMA table_info({table})")} != COLUMNS[kind]:
            raise StorageError("storage.bookkeeping_schema_mismatch")
        result[kind] = [dict(row) for row in source.execute(f"SELECT * FROM {table} ORDER BY 1 LIMIT 10001")]
        if len(result[kind]) > 10000:
            raise StorageError("storage.bookkeeping_source_too_large")
        for row in result[kind]:
            retained(kind, row)
            size += len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            if size > 64 * 1024 * 1024:
                raise StorageError("storage.bookkeeping_source_too_large")
    return result
