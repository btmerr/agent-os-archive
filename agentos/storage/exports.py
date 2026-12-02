"""Private, incremental Parquet summaries from a separate scoped read pool.

Exports contain identifiers and allowlisted analytical facts, not prompts,
request bodies, credential stores, or arbitrary SQL access. Files already
exported cannot be retracted by a later membership revocation.
"""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from agentos.ids import canonical_json
from agentos.usage import normalize_usage_observation, parse_timestamp
from .blobs import BlobStore
from .database import Database, StorageError, require_project


SCHEMA = "agentos.project-analytics.v1"
TABLES = {
    "nodes": {"id": "VARCHAR", "source_order": "BIGINT", "type": "VARCHAR", "created_at": "VARCHAR",
              "digest": "VARCHAR", "event_kind": "VARCHAR", "mission_id": "VARCHAR", "run_id": "VARCHAR",
              "state": "VARCHAR", "effect": "VARCHAR", "cost_usd": "DOUBLE", "tokens": "BIGINT"},
    "edges": {"id": "BIGINT", "src": "VARCHAR", "dst": "VARCHAR", "type": "VARCHAR", "kind": "VARCHAR"},
    "journal": {"position": "BIGINT", "id": "VARCHAR", "kind": "VARCHAR", "version": "BIGINT",
                "recorded_at": "VARCHAR", "hash": "VARCHAR", "mission_id": "VARCHAR", "state": "VARCHAR"},
}


def node_summary(row):
    payload = json.loads(bytes(row["payload"]))
    parsed = parse_timestamp(row["created_at"])
    kind = payload.get("kind") if row["type"] == "Event" else None
    usage = normalize_usage_observation(payload) if kind == "run.usage" else None
    return {"id": row["id"], "source_order": row["source_order"], "type": row["type"],
            "created_at": parsed.isoformat() if parsed else None, "digest": row["digest"],
            "event_kind": kind if kind in {"run.usage", "workflow.transition"} else None,
            "mission_id": payload.get("mission") if row["type"] in {"Event", "Receipt"} else None,
            "run_id": payload.get("run") or payload.get("run_id") if row["type"] in {"Event", "Receipt"} else None,
            "state": payload.get("state") if kind == "workflow.transition" else None,
            "effect": "merge" if row["type"] == "Receipt" and payload.get("effect") == "merge" else None,
            "cost_usd": usage.cost_usd if usage else None, "tokens": usage.tokens if usage else None}


def _journal_summary(row):
    payload = json.loads(bytes(row["body"]))["payload"]
    mission = row["kind"] in {"mission.created", "mission.transitioned", "mission.baseline"}
    return {"position": row["position"], "id": str(row["id"]), "kind": row["kind"], "version": row["version"],
            "recorded_at": row["recorded_at"].isoformat(), "hash": row["hash"],
            "mission_id": payload.get("mission_id") if mission else None, "state": payload.get("state") if mission else None}


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_manifest(directory):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise StorageError("storage.export_directory_not_private")
    manifest_path = directory / "manifest.json"
    if manifest_path.is_symlink():
        raise StorageError("storage.export_manifest_invalid")
    manifest = json.loads(manifest_path.read_bytes())
    if manifest.get("schema") != SCHEMA or set(manifest.get("files", {})) != set(TABLES):
        raise StorageError("storage.export_schema_mismatch")
    for table, entry in manifest["files"].items():
        path = directory / (table + ".parquet")
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or _digest(path) != entry["sha256"]:
            raise StorageError("storage.export_file_mismatch")
    return manifest


def export_project(dsn, scope, project, root, *, previous=None, seconds=60):
    """Publish one immutable delta; partial work never advances the checkpoint."""
    if type(seconds) is not int or not 1 <= seconds <= 300:
        raise ValueError("storage.invalid_export_deadline")
    root = BlobStore(Path(root)).root  # same private-directory contract, no blob writes
    if previous and (Path(previous).name != previous or not previous.startswith("export-")):
        raise ValueError("storage.invalid_export_parent")
    prior = read_manifest(root / previous) if previous else None
    binding = {"workspace": str(scope.workspace), "principal": str(scope.principal), "project": str(project)}
    if prior and any(prior.get(key) != value for key, value in binding.items()):
        raise StorageError("storage.export_scope_changed")
    started = time.monotonic()
    database = Database(dsn, max_connections=1)
    try:
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=root) as temporary:
            stage = Path(temporary)
            with database.transaction(scope, snapshot=True) as conn:
                require_project(conn, scope, project)
                permissions = [(str(row["project_id"]), row["role"]) for row in conn.execute(
                    "SELECT project_id,role FROM memberships WHERE workspace_id=%s ORDER BY project_id", (scope.workspace,))]
                permission_hash = hashlib.sha256(canonical_json(permissions).encode()).hexdigest()
                if prior and prior["permissions"] != permission_hash:
                    raise StorageError("storage.export_permissions_changed_full_refresh_required")
                if prior and prior["journal_tail"]:
                    old = conn.execute("SELECT hash FROM journal WHERE workspace_id=%s AND project_id=%s AND position=%s "
                                       "AND kind NOT LIKE 'credential.%%'",
                                       (scope.workspace, project, prior["journal_tail"]["position"])).fetchone()
                    if old is None or old["hash"] != prior["journal_tail"]["hash"]:
                        raise StorageError("storage.export_history_changed")
                cursors, counts = {}, {}
                for table, source, position, transform in (
                    ("nodes", "graph_nodes", "source_order", node_summary),
                    ("edges", "graph_edges", "id", lambda row: {key: row[key] for key in TABLES["edges"]}),
                    ("journal", "journal", "position", _journal_summary),
                ):
                    start = prior["cursors"][table] if prior else 0
                    cursors[table], counts[table] = _stream(conn, scope, project, source, position,
                                                         start, stage / (table + ".jsonl"), transform,
                                                         started + seconds)
                tail = conn.execute("SELECT position,hash FROM journal WHERE workspace_id=%s AND project_id=%s "
                                    "AND kind NOT LIKE 'credential.%%' ORDER BY position DESC LIMIT 1", (scope.workspace, project)).fetchone()
                observed = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].isoformat()
            # The source transaction and its connection are released before
            # Parquet conversion. Analytical queries never use this pool.
            database.close()
            files = _parquet(stage, counts)
            manifest = {"schema": SCHEMA, **binding, "permissions": permission_hash,
                        "previous": previous, "previous_sha256": _digest(root / previous / "manifest.json") if previous else None,
                        "cursors": cursors, "journal_tail": tail, "observed_at": observed, "files": files,
                        "metric_version": 1, "raw_bodies_exported": False}
            with (stage / "manifest.json").open("x", encoding="utf-8") as stream:
                os.chmod(stream.name, 0o600)
                stream.write(canonical_json(manifest))
                stream.flush()
                os.fsync(stream.fileno())
            directory = os.open(stage, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            destination = root / ("export-" + uuid4().hex)
            stage.rename(destination)
            descriptor = os.open(root, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return destination
    finally:
        database.close()


def _stream(conn, scope, project, source, position, start, path, transform, deadline):
    last, count = start, 0
    with path.open("x", encoding="utf-8") as output, conn.cursor(name="export_" + source) as cursor:
        os.chmod(path, 0o600)
        visible = " AND kind NOT LIKE 'credential.%%'" if source == "journal" else ""
        cursor.execute(f"SELECT * FROM {source} WHERE workspace_id=%s AND project_id=%s AND {position}>%s{visible} ORDER BY {position}",
                       (scope.workspace, project, start))
        while rows := cursor.fetchmany(100):
            if time.monotonic() > deadline:
                raise StorageError("storage.export_deadline")
            for row in rows:
                output.write(canonical_json(transform(row)) + "\n")
                last, count = row[position], count + 1
    return last, count


def _parquet(stage, counts):
    import duckdb

    files = {}
    with duckdb.connect(config={"threads": 1, "memory_limit": "256MB", "temp_directory": str(stage),
                                "autoload_known_extensions": False, "autoinstall_known_extensions": False}) as conn:
        for table, columns in TABLES.items():
            source, target = stage / (table + ".jsonl"), stage / (table + ".parquet")
            types = "{" + ",".join(f"'{name}':'{type}'" for name, type in columns.items()) + "}"
            conn.execute(f"COPY (SELECT * FROM read_json($source,format='newline_delimited',columns={types})) "
                         "TO $target (FORMAT PARQUET, COMPRESSION ZSTD)", {"source": str(source), "target": str(target)})
            target.chmod(0o600)
            with target.open("rb") as stream:
                os.fsync(stream.fileno())
            files[table] = {"sha256": _digest(target), "rows": counts[table]}
            source.unlink()  # only this call's private staging file
    return files
