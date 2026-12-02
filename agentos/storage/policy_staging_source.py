"""Snapshot policy markers and stage bytes without running policy recovery."""

import base64
import json
from collections import defaultdict
from pathlib import Path, PurePosixPath

from agentos.policy import STAGE_PREFIX, STAGE_SUFFIX, EVENT_KIND
from .artifact_source import read_file, MAX_BYTES
from .database import StorageError


def markers(source):
    kind = source.execute("SELECT type FROM sqlite_master WHERE name='policy_change_staging'").fetchone()
    if kind is None:
        return []
    if kind[0] != "table":
        raise StorageError("storage.policy_staging_schema_mismatch")
    columns = source.execute("PRAGMA table_info(policy_change_staging)").fetchall()
    fields = {"event_id", "policy_path", "stage_path", "created_at"}
    if {row["name"] for row in columns} != fields:
        raise StorageError("storage.policy_staging_schema_mismatch")
    rows = [dict(row) for row in source.execute("SELECT * FROM policy_change_staging ORDER BY event_id LIMIT 10001")]
    if len(rows) > 10000 or len(json.dumps(rows).encode()) > MAX_BYTES:
        raise StorageError("storage.policy_staging_source_limit")
    if any(any(not isinstance(row[key], str) or not row[key] for key in fields) for row in rows):
        raise StorageError("storage.policy_staging_marker_invalid")
    return rows


def files(root):
    if Path(root).is_symlink() or not Path(root).is_dir():
        raise StorageError("storage.policy_staging_directory_required")
    paths = sorted(Path(root).glob(f"{STAGE_PREFIX}*{STAGE_SUFFIX}"))
    if len(paths) > 10000:
        raise StorageError("storage.policy_staging_source_limit")
    captured, size = {}, 0
    for path in paths:
        content = read_file(root, (path.name,))
        size += len(content)
        if size > MAX_BYTES:
            raise StorageError("storage.policy_staging_source_limit")
        captured[path.name] = content
    return captured


def document(body):
    try:
        value = json.loads(body)
        if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
                or any(not isinstance(value.get(field), str) or not value[field] for field in ("event_id", "policy_path", "key", "actor"))
                or type(value.get("before_exists")) is not bool or not isinstance(value.get("after"), dict)
                or value["after"].get("event_id") != value["event_id"]
                or type(value["after"].get("version")) is not int or value["after"]["version"] != 1
                or not isinstance(value["after"].get("values"), dict)):
            return None
        base64.b64decode(value["before_base64"], validate=True)
        return value
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def records(manifest, blobs, event_lookup):
    """Keep rows and files as separate evidence so neither orphan is lost."""
    declared = manifest["policy_path"]
    paths = {str(PurePosixPath(manifest["legacy_stage_root"]) / name): name for name in manifest["files"]}
    rows = defaultdict(list)
    for row in manifest["markers"]:
        rows[row["stage_path"]].append(row)
    sources = [("row:" + row["event_id"], row["stage_path"], row) for row in manifest["markers"]]
    sources += [("file:" + name, path, None) for path, name in paths.items()]
    for key, path, row in sorted(sources):
        reference = manifest["files"].get(paths.get(path))
        stage = document(blobs.read(reference)) if reference else None
        matches = rows[path]
        marker = row if row is not None else matches[0] if len(matches) == 1 else None
        event_id = row["event_id"] if row else stage["event_id"] if stage else None
        event = event_lookup(event_id) if event_id else None
        flags = []
        if len(matches) > 1:
            flags.append("marker_ambiguous")
        if not matches:
            flags.append("row_missing")
        if reference is None:
            flags.append("file_missing")
        elif stage is None:
            flags.append("file_invalid")
        if (row and row["policy_path"] != declared) or (stage and stage["policy_path"] != declared):
            flags.append("foreign_path")
        if PurePosixPath(path).parent != PurePosixPath(declared).parent:
            flags.append("foreign_stage_directory")
        if stage and marker and marker["event_id"] != stage["event_id"]:
            flags.append("event_id_mismatch")
        if event is None:
            flags.append("event_missing")
        elif event["type"] != "Event" or event["payload"].get("kind") != EVENT_KIND:
            flags.append("event_mismatch")
        elif stage:
            payload = event["payload"]
            flags.append("committed" if event_id == stage["event_id"] and payload.get("key") == stage["key"] else "event_mismatch")
            if (stage["key"] not in stage["after"]["values"] or payload.get("actor") != stage["actor"]
                    or payload.get("new") != stage["after"]["values"].get(stage["key"])):
                flags.append("content_binding_mismatch")
        else:
            flags.append("event_present")
        yield {"source_key": key, "event_id": event_id,
               "graph_event_id": event_id if event and event["type"] == "Event" else None,
               "legacy_row": row, "stage_path": path, "file_ref": reference,
               "captured_file_binding": "exact_legacy_path" if reference else "not_captured",
               "classification": flags, "binding_status": "legacy_host_path_unvalidated",
               "status": "reconciliation_required"}, event
