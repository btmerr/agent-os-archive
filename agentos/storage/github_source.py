"""Check closed GitHub ledgers against audit facts and the existing link reducer."""

from contextlib import closing
import json
import sqlite3

from agentos.github_app import GitHubAppError, _repository
from .database import StorageError
from .workflow_source import timestamp


COLUMNS = {
    "deliveries": "delivery_id event action installation_id repository_id repository_full_name payload_json graph_event_id received_at".split(),
    "repositories": "repository_id full_name installation_id active delivery_id".split(),
}
TABLES = {"deliveries": "github_webhook_deliveries", "repositories": "github_repository_links"}


def _ensure_tables(connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS github_webhook_deliveries (
            delivery_id TEXT PRIMARY KEY,
            event TEXT NOT NULL,
            action TEXT,
            installation_id INTEGER,
            repository_id INTEGER,
            repository_full_name TEXT,
            payload_json BLOB NOT NULL,
            graph_event_id TEXT NOT NULL,
            received_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS github_repository_links (
            repository_id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL,
            installation_id INTEGER NOT NULL,
            active INTEGER NOT NULL,
            delivery_id TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS github_repository_links_name
            ON github_repository_links(full_name, active);
    """)


def _apply_links(tx, delivery: str, event: str, payload: dict, normalized: dict) -> None:
    installation_id = normalized["installation_id"]
    if event == "installation" and normalized["action"] in ("deleted", "suspend"):
        tx.execute("UPDATE github_repository_links SET active = 0, delivery_id = ? "
                   "WHERE installation_id = ?", (delivery, installation_id))
        return
    if event not in ("installation", "installation_repositories"):
        return
    added = payload.get("repositories_added")
    removed = payload.get("repositories_removed")
    if event == "installation":
        added = payload.get("repositories", [])
        removed = []
    if not isinstance(added, list) or not isinstance(removed, list):
        raise GitHubAppError("github_webhook_payload_invalid")
    for repository in added:
        repository_id, full_name = _repository(repository)
        tx.execute(
            "INSERT INTO github_repository_links "
            "(repository_id,full_name,installation_id,active,delivery_id) VALUES(?,?,?,?,?) "
            "ON CONFLICT(repository_id) DO UPDATE SET full_name=excluded.full_name, "
            "installation_id=excluded.installation_id,active=1,delivery_id=excluded.delivery_id",
            (repository_id, full_name, installation_id, 1, delivery))
    for repository in removed:
        repository_id, _ = _repository(repository)
        tx.execute("UPDATE github_repository_links SET active = 0, delivery_id = ? "
                   "WHERE repository_id = ? AND installation_id = ?",
                   (delivery, repository_id, installation_id))


def current(ledger, row):
    if ledger == "deliveries":
        return {key: value for key, value in row.items() if key != "payload_json"}
    return {key: value for key, value in row.items() if key != "active"} | {
        "recorded_active": row["active"], "status": "reconciliation_required"}


def source_rows(source):
    """Replay only the local reducer; never verify signatures or contact GitHub."""
    from agentos.github_app import _normalize, _DELIVERY_RE, SUPPORTED_EVENTS

    for ledger, table in TABLES.items():
        if {row["name"] for row in source.execute(f"PRAGMA table_info({table})")} != set(COLUMNS[ledger]):
            raise StorageError("storage.github_ledger_schema_mismatch")
    deliveries = [dict(row) for row in source.execute("SELECT d.* FROM github_webhook_deliveries d "
        "LEFT JOIN nodes n ON n.id=d.graph_event_id ORDER BY n.rowid,d.delivery_id")]
    links = [dict(row) for row in source.execute("SELECT * FROM github_repository_links ORDER BY repository_id")]
    with closing(sqlite3.connect(":memory:")) as replay:
        replay.row_factory = sqlite3.Row
        _ensure_tables(replay)
        seen_events = set()
        for row in deliveries:
            if (not isinstance(row["delivery_id"], str) or not _DELIVERY_RE.fullmatch(row["delivery_id"])
                    or row["event"] not in SUPPORTED_EVENTS or not isinstance(row["payload_json"], bytes)
                    or row["graph_event_id"] in seen_events or timestamp(row["received_at"]) is None):
                raise StorageError("storage.github_delivery_invalid")
            seen_events.add(row["graph_event_id"])
            payload = json.loads(row["payload_json"])
            if not isinstance(payload, dict):
                raise StorageError("storage.github_delivery_invalid")
            normalized = _normalize(row["event"], payload)
            audit = source.execute("SELECT payload FROM nodes WHERE id=? AND type='Event'", (row["graph_event_id"],)).fetchone()
            expected = {"kind": "github.webhook", "delivery_id": row["delivery_id"], "event": row["event"],
                        "action": row["action"], "installation_id": row["installation_id"],
                        "repository_id": row["repository_id"], "repository": row["repository_full_name"],
                        "received_at": row["received_at"]}
            if any(row[key] != value for key, value in normalized.items()) or audit is None or json.loads(audit[0]) != expected:
                raise StorageError("storage.github_delivery_audit_mismatch")
            _apply_links(replay, row["delivery_id"], row["event"], payload, normalized)
        audited = {row[0] for row in source.execute("SELECT id FROM nodes WHERE type='Event' AND json_extract(payload,'$.kind')='github.webhook'")}
        if seen_events != audited:
            raise StorageError("storage.github_delivery_history_missing")
        replayed = [dict(row) for row in replay.execute("SELECT * FROM github_repository_links ORDER BY repository_id")]
        if replayed != links:
            raise StorageError("storage.github_repository_history_mismatch")
    return {"deliveries": deliveries, "repositories": links}
