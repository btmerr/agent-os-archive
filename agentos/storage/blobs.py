"""Private content-addressed bodies. A committed reference requires durable bytes."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from agentos.ids import canonical_json
from .database import StorageError


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        if self.root.is_symlink():
            raise StorageError("storage.blob_root_symlink")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.stat().st_mode & 0o077:
            raise StorageError("storage.blob_root_not_private")

    def path(self, digest):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("storage.invalid_blob_digest")
        return self.root / digest

    def put(self, body: bytes):
        digest = hashlib.sha256(body).hexdigest()
        target = self.path(digest)
        reference = {"sha256": digest, "bytes": len(body)}
        if target.exists():
            self.read(reference)
            return reference
        descriptor, name = tempfile.mkstemp(prefix=".staged-", dir=self.root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, target)  # create-only; never replace existing evidence
            except FileExistsError:
                self.read(reference)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            os.unlink(name)
        return reference

    def read(self, reference):
        if not isinstance(reference, dict) or type(reference.get("bytes")) is not int or reference["bytes"] < 0:
            raise ValueError("storage.invalid_blob_reference")
        path = self.path(reference["sha256"])
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_size != reference["bytes"]:
                    raise StorageError("storage.blob_invalid")
                body = stream.read()
        except OSError as exc:
            raise StorageError("storage.blob_unavailable") from exc
        if hashlib.sha256(body).hexdigest() != reference["sha256"]:
            raise StorageError("storage.blob_digest_mismatch")
        return body

    def put_json(self, value):
        return self.put(canonical_json(value).encode("utf-8"))

    def read_json(self, reference):
        return json.loads(self.read(reference))
