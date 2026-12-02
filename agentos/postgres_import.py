"""Snapshot and row-digest helpers shared by the storage importers.

Readers take a closed SQLite source through a private verified copy, read its
graph tables in a stable order, and digest canonical rows without reparsing.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile

from .graph import Graph


_COLUMNS = {
    "nodes": (
        ("source_order", "bigint PRIMARY KEY"), ("id", "text UNIQUE NOT NULL"),
        ("type", "text NOT NULL"), ("schema_version", "integer NOT NULL"),
        ("payload", "bytea NOT NULL"), ("provenance", "bytea NOT NULL"),
        ("digest", "text NOT NULL"), ("chain_hash", "text"),
        ("envelope_commitment", "text"), ("envelope_chain_hash", "text"),
        ("created_at", "text NOT NULL")),
    "edges": (
        ("id", "bigint PRIMARY KEY"), ("src", "text NOT NULL REFERENCES nodes(id)"),
        ("dst", "text NOT NULL REFERENCES nodes(id)"), ("type", "text NOT NULL"),
        ("kind", "text NOT NULL"), ("weight", "double precision"),
        ("method", "text"), ("created_at", "text NOT NULL"),
        ("commitment", "text"), ("chain_hash", "text")),
    "meta": (("key", "text PRIMARY KEY"), ("value", "text NOT NULL")),
}
_BYTE_COLUMNS = {"payload", "provenance"}


@contextmanager
def _private_snapshot(path):
    # Verify and transfer the same private copy. Verification of a caller's
    # file followed by later reads of that file would leave a mutation race.
    with tempfile.TemporaryDirectory(prefix="aos-import-") as root:
        private = Path(root) / "graph.sqlite3"
        source = Graph.open_readonly(path)  # refuses live WAL sources
        try:
            target = sqlite3.connect(private)
            try:
                source.operational().backup(target)
            finally:
                target.close()
        finally:
            source.close()
        graph = Graph.open_readonly(private)
        try:
            yield graph
        finally:
            graph.close()


def _row_digest(digest, row):
    # Strings remain strings: don't parse and reserialize canonical payloads.
    encoded = json.dumps(list(row), ensure_ascii=True, allow_nan=False,
                         separators=(",", ":")).encode("utf-8")
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)


def _source_rows(conn, table):
    columns = [name for name, _ in _COLUMNS[table]]
    actual = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    expected = set(columns) - {"source_order"}
    if actual != expected:
        raise ValueError(f"postgres_import.unsupported_source_columns: {table}")
    selection = ["rowid AS source_order" if name == "source_order" else name
                 for name in columns]
    order = "rowid" if table == "nodes" else columns[0]
    return conn.execute(f"SELECT {','.join(selection)} FROM {table} ORDER BY {order}")
