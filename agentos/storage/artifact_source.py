"""Read a closed legacy prompt index and validate its compressed evidence."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import zlib

from .database import StorageError

MAX_BYTES = 64 * 1024 * 1024
COLUMNS = ("digest", "kind", "size", "compressed_size", "meta")


def read_file(root, parts):
    """Bound each read and refuse symlinks, non-files and concurrent changes."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        with os.fdopen(child, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
                raise StorageError("storage.legacy_artifact_file_invalid")
            body = source.read(MAX_BYTES + 1)
            after = os.fstat(source.fileno())
            if (len(body) != before.st_size or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
                raise StorageError("storage.legacy_artifact_source_changed")
            return body
    finally:
        os.close(descriptor)


def validate_row(row):
    valid = set(row) == set(COLUMNS)
    if valid:
        valid = (isinstance(row["digest"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", row["digest"])
                 and isinstance(row["kind"], str) and isinstance(row["meta"], str)
                 and all(type(row[key]) is int and 0 <= row[key] <= MAX_BYTES for key in ("size", "compressed_size")))
    if not valid:
        raise StorageError("storage.legacy_artifact_row_invalid")
    try:
        if not isinstance(json.loads(row["meta"]), dict):
            raise ValueError()
    except ValueError as exc:
        raise StorageError("storage.legacy_artifact_metadata_invalid") from exc


def decode(row, compressed):
    validate_row(row)
    try:
        decoder = zlib.decompressobj()
        body = decoder.decompress(compressed, row["size"] + 1)
        if (len(compressed) != row["compressed_size"] or len(body) != row["size"]
                or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or "sha256:" + hashlib.sha256(body).hexdigest() != row["digest"]):
            raise ValueError()
        return body.decode("utf-8")
    except (ValueError, zlib.error) as exc:
        raise StorageError("storage.legacy_artifact_body_invalid") from exc


@contextmanager
def snapshot(root):
    """Caller supplies a quiescent snapshot, never an active recorder directory.

    The index and each body are bounded at 64 MiB; larger inputs refuse rather
    than truncate. Private index bytes retain SQLite row values without repair.
    """
    root = Path(root)
    for suffix in ("-wal", "-journal"):
        sidecar = root / ("artifacts.db" + suffix)
        if sidecar.is_symlink() or sidecar.exists() and sidecar.stat().st_size:
            raise StorageError("storage.legacy_artifact_source_not_closed")
    original = read_file(root, ("artifacts.db",))
    source = sqlite3.connect(":memory:")
    try:
        source.deserialize(original)
        source.execute("PRAGMA query_only=ON")
        if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise StorageError("storage.legacy_artifact_index_unhealthy")
        objects = source.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        columns = source.execute("PRAGMA table_info(artifacts)").fetchall()
        expected = [(0, "digest", "TEXT", 0, None, 1), (1, "kind", "TEXT", 1, None, 0),
                    (2, "size", "INTEGER", 1, None, 0), (3, "compressed_size", "INTEGER", 1, None, 0),
                    (4, "meta", "TEXT", 1, None, 0)]
        if objects != [("table", "artifacts")] or columns != expected:
            raise StorageError("storage.legacy_artifact_schema_mismatch")
        rows = [dict(zip(COLUMNS, row)) for row in source.execute("SELECT * FROM artifacts ORDER BY digest")]
        for row in rows:
            validate_row(row)
        yield original, rows
        if read_file(root, ("artifacts.db",)) != original:
            raise StorageError("storage.legacy_artifact_source_changed")
        for suffix in ("-wal", "-journal"):
            sidecar = root / ("artifacts.db" + suffix)
            if sidecar.is_symlink() or sidecar.exists() and sidecar.stat().st_size:
                raise StorageError("storage.legacy_artifact_source_not_closed")
    finally:
        source.close()
