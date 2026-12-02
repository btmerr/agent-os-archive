"""Build a disposable compact read projection from an immutable graph snapshot.

The projection preserves graph identity and connectivity, but its payloads are
summaries. It is deliberately not compatible with the authoritative Graph
writer or integrity authority: source digests and chain hashes describe the
unchanged source payloads, not the compact summaries stored here.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Iterable

from .graph import Graph, GraphError
from .ids import canonical_json

PROJECTION_SCHEMA = "derived-graph-projection.v1"
_MAX_TEXT_BYTES = 512
_MAX_INLINE_BYTES = 2_048

_DDL = """
CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE nodes (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  schema_version INTEGER NOT NULL,
  payload TEXT NOT NULL,
  provenance TEXT NOT NULL,
  digest TEXT NOT NULL,
  chain_hash TEXT,
  created_at TEXT NOT NULL,
  source_payload_bytes INTEGER NOT NULL,
  projected_payload_bytes INTEGER NOT NULL
);
CREATE INDEX nodes_type_created ON nodes(type, created_at);
CREATE INDEX nodes_type_id ON nodes(type, id);
CREATE TABLE edges (
  id INTEGER PRIMARY KEY,
  src TEXT NOT NULL REFERENCES nodes(id),
  dst TEXT NOT NULL REFERENCES nodes(id),
  type TEXT NOT NULL,
  kind TEXT NOT NULL,
  weight REAL,
  method TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX edges_src ON edges(src, type);
CREATE INDEX edges_dst ON edges(dst, type);
CREATE TABLE payload_measurements (
  dimension TEXT NOT NULL,
  node_type TEXT NOT NULL,
  receipt_effect TEXT NOT NULL,
  node_count INTEGER NOT NULL,
  source_payload_bytes INTEGER NOT NULL,
  projected_payload_bytes INTEGER NOT NULL,
  saved_payload_bytes INTEGER NOT NULL,
  PRIMARY KEY (dimension, node_type, receipt_effect)
);
CREATE TABLE receipt_field_measurements (
  receipt_effect TEXT NOT NULL,
  field TEXT NOT NULL,
  node_count INTEGER NOT NULL,
  source_value_bytes INTEGER NOT NULL,
  projected_value_bytes INTEGER NOT NULL,
  PRIMARY KEY (receipt_effect, field)
);
"""


class ProjectionError(RuntimeError):
    """Stable command failure with an operator-facing code."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def _json_bytes(value: object) -> int:
    return len(canonical_json(value).encode("utf-8"))


def _digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(
        canonical_json(value).encode("utf-8")
    ).hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _descriptor(value: object) -> dict[str, object]:
    descriptor: dict[str, object] = {
        "compacted": True,
        "source_bytes": _json_bytes(value),
        "digest": _digest(value),
    }
    if isinstance(value, dict):
        descriptor["keys"] = sorted(str(key) for key in value)[:24]
        descriptor["field_count"] = len(value)
    elif isinstance(value, list):
        descriptor["item_count"] = len(value)
    elif isinstance(value, str):
        descriptor["preview"] = value.encode("utf-8")[:160].decode(
            "utf-8", errors="ignore")
    return descriptor


def _compact_value(value: object, *, depth: int = 0) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value.encode("utf-8")) <= _MAX_TEXT_BYTES else (
            _descriptor(value))
    encoded_bytes = _json_bytes(value)
    if isinstance(value, list):
        if depth >= 2 or len(value) > 12 or encoded_bytes > _MAX_INLINE_BYTES:
            return _descriptor(value)
        return [_compact_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if depth >= 2 or encoded_bytes > _MAX_INLINE_BYTES:
            return _descriptor(value)
        return {
            str(key): _compact_value(item, depth=depth + 1)
            for key, item in value.items()
        }
    return _descriptor(value)


def _binding_summary(binding: object) -> object:
    if not isinstance(binding, dict):
        return _compact_value(binding)
    direct = (
        "cwd", "argv", "base_commit", "head_commit", "tree",
        "manifest_digest", "candidate_before", "candidate_after",
        "git_before", "git_after", "git_route", "clean_before",
        "clean_after", "network", "timeout_seconds",
    )
    summary = {
        key: _compact_value(binding[key], depth=1)
        for key in direct if key in binding
    }
    for key in (
        "platform", "definition", "executable", "dependencies",
        "runtime_before", "runtime_after", "environment", "containment",
    ):
        if key not in binding:
            continue
        value = binding[key]
        # Current compact receipts already carry only digests and re-observation
        # paths. Historical expanded receipts are collapsed at this boundary.
        summary[key] = (
            _compact_value(value, depth=1)
            if _json_bytes(value) <= _MAX_INLINE_BYTES
            else _descriptor(value)
        )
    return summary


def _receipt_summary(
    payload: dict[str, object], *, source_digest: str,
    source_chain_hash: str | None, source_bytes: int,
) -> dict[str, object]:
    summary: dict[str, object] = {}
    for key, value in payload.items():
        if key == "binding":
            summary[key] = _binding_summary(value)
        elif key in ("output", "result"):
            summary[key] = _compact_value(value, depth=1)
        elif value is None or isinstance(value, (bool, int, float, str)):
            summary[key] = _compact_value(value)
        else:
            summary[key] = _descriptor(value)
    summary["_projection"] = {
        "authoritative": False,
        "source_digest": source_digest,
        "source_chain_hash": source_chain_hash,
        "source_payload_bytes": source_bytes,
    }
    return summary


def _evidence_summary(
    payload: dict[str, object], *, source_digest: str,
    source_chain_hash: str | None, source_bytes: int,
) -> dict[str, object]:
    useful = {
        "kind", "effect", "run", "mission", "command", "argv", "passed",
        "exit_code", "timed_out", "duration_ms", "status", "state", "code",
        "summary", "stdout_tail", "stderr_tail", "stdout_path", "stderr_path",
        "head_commit", "base_commit", "manifest_digest", "disposition",
    }
    summary = {
        key: _compact_value(value)
        for key, value in payload.items()
        if key in useful
    }
    omitted = {
        key: value for key, value in payload.items() if key not in useful
    }
    if omitted:
        summary["omitted"] = _descriptor(omitted)
    summary["_projection"] = {
        "authoritative": False,
        "source_digest": source_digest,
        "source_chain_hash": source_chain_hash,
        "source_payload_bytes": source_bytes,
    }
    return summary


def _generic_summary(
    payload: dict[str, object], *, source_digest: str,
    source_chain_hash: str | None, source_bytes: int,
) -> dict[str, object]:
    summary = {
        key: _compact_value(value)
        for key, value in payload.items()
    }
    summary["_projection"] = {
        "authoritative": False,
        "source_digest": source_digest,
        "source_chain_hash": source_chain_hash,
        "source_payload_bytes": source_bytes,
    }
    return summary


def _compact_payload(
    node_type: str, payload: dict[str, object], *, source_digest: str,
    source_chain_hash: str | None, source_bytes: int,
) -> dict[str, object]:
    if node_type == "Receipt":
        return _receipt_summary(
            payload, source_digest=source_digest,
            source_chain_hash=source_chain_hash, source_bytes=source_bytes,
        )
    if node_type == "Evidence":
        return _evidence_summary(
            payload, source_digest=source_digest,
            source_chain_hash=source_chain_hash, source_bytes=source_bytes,
        )
    return _generic_summary(
        payload, source_digest=source_digest,
        source_chain_hash=source_chain_hash, source_bytes=source_bytes,
    )


def _measurement(
    node_count: int, source_bytes: int, projected_bytes: int,
) -> dict[str, int | float]:
    saved = source_bytes - projected_bytes
    return {
        "node_count": node_count,
        "source_payload_bytes": source_bytes,
        "projected_payload_bytes": projected_bytes,
        "saved_payload_bytes": saved,
        "savings_percent": (
            round(saved * 100 / source_bytes, 2) if source_bytes else 0.0
        ),
    }


def _paths_conflict(source: Path, destination: Path) -> bool:
    try:
        if source.samefile(destination):
            return True
    except FileNotFoundError:
        pass
    return source.resolve() == destination.resolve()


def _require_snapshot(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise ProjectionError("projection.source_not_found", source.as_posix())
    if _paths_conflict(source, destination):
        raise ProjectionError(
            "projection.destination_is_source", destination.as_posix())
    wal = Path(str(source) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ProjectionError("projection.source_live_wal", wal.as_posix())


def _insert_measurements(
    destination: sqlite3.Connection,
    by_type: dict[str, list[int]],
    by_effect: dict[str, list[int]],
    by_field: dict[tuple[str, str], list[int]],
) -> None:
    for node_type, values in sorted(by_type.items()):
        count, source_bytes, projected_bytes = values
        destination.execute(
            "INSERT INTO payload_measurements VALUES(?,?,?,?,?,?,?)",
            (
                "node_type", node_type, "", count, source_bytes,
                projected_bytes, source_bytes - projected_bytes,
            ),
        )
    for effect, values in sorted(by_effect.items()):
        count, source_bytes, projected_bytes = values
        destination.execute(
            "INSERT INTO payload_measurements VALUES(?,?,?,?,?,?,?)",
            (
                "receipt_effect", "Receipt", effect, count, source_bytes,
                projected_bytes, source_bytes - projected_bytes,
            ),
        )
    for (effect, field), values in sorted(by_field.items()):
        count, source_bytes, projected_bytes = values
        destination.execute(
            "INSERT INTO receipt_field_measurements VALUES(?,?,?,?,?)",
            (effect, field, count, source_bytes, projected_bytes),
        )


def _rows(connection: sqlite3.Connection, query: str) -> Iterable[sqlite3.Row]:
    return connection.execute(query)


def build_projection(source: str | Path, destination: str | Path) -> dict:
    """Atomically build one non-authoritative projection and return its report."""
    source_path = Path(source).expanduser()
    destination_path = Path(destination).expanduser()
    _require_snapshot(source_path, destination_path)
    source_path = source_path.resolve(strict=True)
    destination_path = destination_path.absolute()
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_file_bytes = source_path.stat().st_size
    source_file_digest = _file_digest(source_path)

    graph: Graph | None = None
    temp_path: Path | None = None
    try:
        try:
            graph = Graph.open_readonly(source_path)
            integrity = [
                str(row[0]) for row in graph._conn.execute(  # noqa: SLF001
                    "PRAGMA integrity_check")
            ]
            if integrity != ["ok"]:
                raise ProjectionError(
                    "projection.sqlite_integrity_invalid", integrity[:10])
            chain = graph.verify_integrity()
        except GraphError as exc:
            raise ProjectionError("projection.source_invalid", {
                "code": exc.code, "detail": exc.detail,
            }) from exc
        except sqlite3.Error as exc:
            raise ProjectionError(
                "projection.source_invalid", str(exc)) from exc
        if not chain.get("healthy"):
            raise ProjectionError("projection.chain_invalid", chain)

        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{destination_path.name}.",
            suffix=".tmp",
            dir=destination_path.parent,
        )
        os.close(descriptor)
        temp_path = Path(temp_name)
        projected = sqlite3.connect(temp_path)
        projected.row_factory = sqlite3.Row
        by_type: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        by_effect: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        by_field: dict[tuple[str, str], list[int]] = defaultdict(
            lambda: [0, 0, 0])
        node_count = 0
        edge_count = 0
        try:
            projected.execute("PRAGMA journal_mode=DELETE")
            projected.execute("PRAGMA foreign_keys=ON")
            projected.executescript(_DDL)
            projected.execute("BEGIN")
            for row in _rows(
                graph._conn,  # noqa: SLF001
                "SELECT id,type,schema_version,payload,provenance,digest,"
                "chain_hash,created_at FROM nodes ORDER BY rowid",
            ):
                try:
                    payload = json.loads(row["payload"])
                except (json.JSONDecodeError, TypeError) as exc:
                    raise ProjectionError(
                        "projection.payload_invalid", row["id"]) from exc
                if not isinstance(payload, dict):
                    raise ProjectionError(
                        "projection.payload_invalid", row["id"])
                source_payload_bytes = len(row["payload"].encode("utf-8"))
                compact = _compact_payload(
                    row["type"], payload, source_digest=row["digest"],
                    source_chain_hash=row["chain_hash"],
                    source_bytes=source_payload_bytes,
                )
                compact_json = canonical_json(compact)
                projected_payload_bytes = len(compact_json.encode("utf-8"))
                projected.execute(
                    "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        row["id"], row["type"], row["schema_version"],
                        compact_json, row["provenance"], row["digest"],
                        row["chain_hash"], row["created_at"],
                        source_payload_bytes, projected_payload_bytes,
                    ),
                )
                values = by_type[row["type"]]
                values[0] += 1
                values[1] += source_payload_bytes
                values[2] += projected_payload_bytes
                node_count += 1
                if row["type"] == "Receipt":
                    effect = str(payload.get("effect") or "<missing>")
                    values = by_effect[effect]
                    values[0] += 1
                    values[1] += source_payload_bytes
                    values[2] += projected_payload_bytes
                    fields = set(payload) | set(compact)
                    for field in fields:
                        field_values = by_field[(effect, field)]
                        field_values[0] += 1
                        if field in payload:
                            field_values[1] += _json_bytes(payload[field])
                        if field in compact:
                            field_values[2] += _json_bytes(compact[field])

            for row in _rows(
                graph._conn,  # noqa: SLF001
                "SELECT id,src,dst,type,kind,weight,method,created_at "
                "FROM edges ORDER BY id",
            ):
                projected.execute(
                    "INSERT INTO edges VALUES(?,?,?,?,?,?,?,?)", tuple(row))
                edge_count += 1
            _insert_measurements(projected, by_type, by_effect, by_field)
            metadata = {
                "projection_schema": PROJECTION_SCHEMA,
                "authoritative": "false",
                "derived": "true",
                "disposable": "true",
                "source_path": source_path.as_posix(),
                "source_file_digest": source_file_digest,
                "source_file_bytes": str(source_file_bytes),
                "source_chain_report": canonical_json(chain),
                "node_count": str(node_count),
                "edge_count": str(edge_count),
            }
            projected.executemany(
                "INSERT INTO meta(key,value) VALUES(?,?)",
                sorted(metadata.items()),
            )
            projected.commit()
            projected.execute("PRAGMA optimize")
            projected.commit()
        except BaseException:
            projected.rollback()
            raise
        finally:
            projected.close()

        wal = Path(str(source_path) + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise ProjectionError("projection.source_live_wal", wal.as_posix())
        if (_file_digest(source_path) != source_file_digest
                or source_path.stat().st_size != source_file_bytes):
            raise ProjectionError("projection.source_changed")

        projected_file_bytes = temp_path.stat().st_size
        with temp_path.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temp_path, destination_path)
        temp_path = None
        directory_fd = os.open(destination_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

        payload_by_type = {
            key: _measurement(*values)
            for key, values in sorted(by_type.items())
        }
        payload_by_effect = {}
        for effect, values in sorted(by_effect.items()):
            payload_by_effect[effect] = {
                **_measurement(*values),
                "fields": {
                    field: {
                        "node_count": field_values[0],
                        "source_value_bytes": field_values[1],
                        "projected_value_bytes": field_values[2],
                        "saved_value_bytes":
                            field_values[1] - field_values[2],
                    }
                    for (field_effect, field), field_values
                    in sorted(by_field.items())
                    if field_effect == effect
                },
            }
        source_payload_total = sum(values[1] for values in by_type.values())
        projected_payload_total = sum(values[2] for values in by_type.values())
        file_saved_bytes = source_file_bytes - projected_file_bytes
        return {
            "ok": True,
            "projection_schema": PROJECTION_SCHEMA,
            "authoritative": False,
            "derived": True,
            "source": {
                "path": source_path.as_posix(),
                "file_digest": source_file_digest,
                "file_bytes": source_file_bytes,
                "payload_bytes": source_payload_total,
                "node_count": node_count,
                "edge_count": edge_count,
                "chain": chain,
            },
            "projection": {
                "path": destination_path.as_posix(),
                "file_bytes": projected_file_bytes,
                "payload_bytes": projected_payload_total,
                "node_count": node_count,
                "edge_count": edge_count,
            },
            "file_saved_bytes": file_saved_bytes,
            "file_savings_percent": (
                round(file_saved_bytes * 100 / source_file_bytes, 2)
                if source_file_bytes else 0.0
            ),
            "node_count_savings": 0,
            "payload_by_node_type": payload_by_type,
            "payload_by_receipt_effect": payload_by_effect,
        }
    finally:
        if graph is not None:
            graph.close()
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build a disposable compact read projection from an immutable "
            "Agent OS graph SQLite snapshot."
        ),
    )
    parser.add_argument("source", help="immutable authoritative SQLite snapshot")
    parser.add_argument("destination", help="derived SQLite projection path")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        report = build_projection(arguments.source, arguments.destination)
    except ProjectionError as exc:
        print(canonical_json({
            "ok": False, "error": exc.code, "detail": exc.detail,
        }), file=sys.stderr)
        return 1
    print(canonical_json(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
