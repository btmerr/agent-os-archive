"""Bounded raw security/device history. Reading it never grants authority."""

import json

from .database import StorageError

FIELDS = {
    "notification_action_capabilities": "nonce_digest decision_id decision_digest choice channel actor issued_at expires_at state consumed_at outcome",
    "connector_devices": "identity public_key metadata registration_evidence_id registered_at expires_at paired_at pairing_answer_id revoked_at revocation_evidence_id",
    "connector_pairing_challenges": "decision_id identity challenge expires_at consumed_at result",
    "push_devices": "token_fingerprint token device_id bundle_id environment platform graph_event_id registered_at",
    "push_send_state": "channel summary recorded_at",
}


def validate(table, row):
    if not isinstance(table, str) or table not in FIELDS or not isinstance(row, dict) or set(row) != set(FIELDS[table].split()):
        raise StorageError("storage.security_source_row_invalid")
    key = row[FIELDS[table].split()[0]]
    if not isinstance(key, str) or not 1 <= len(key) <= 4096:
        raise StorageError("storage.security_source_key_invalid")
    if any(value is not None and type(value) not in (str, int, float) for value in row.values()):
        raise StorageError("storage.security_source_value_invalid")
    try:
        encoded = json.dumps(row, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, UnicodeError):
        raise StorageError("storage.security_source_value_invalid") from None
    return key, len(encoded)


def rows(source):
    captured, inventory, size = {}, {}, 0
    for table in FIELDS:
        entry = source.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
        captured[table] = []
        if entry is not None:
            if entry[0] != "table" or {row["name"] for row in source.execute(f"PRAGMA table_info({table})")} != set(FIELDS[table].split()):
                raise StorageError("storage.security_source_schema_mismatch")
            captured[table] = [dict(row) for row in source.execute(f"SELECT * FROM {table} ORDER BY 1 LIMIT 10001")]
        if len(captured[table]) > 10000:
            raise StorageError("storage.security_source_too_large")
        seen = set()
        for row in captured[table]:
            key, length = validate(table, row)
            if key in seen:
                raise StorageError("storage.security_source_duplicate")
            seen.add(key)
            size += length
            if size > 64 * 1024 * 1024:
                raise StorageError("storage.security_source_too_large")
        inventory[table] = {"present": entry is not None, "rows": len(captured[table])}
    return captured, inventory
