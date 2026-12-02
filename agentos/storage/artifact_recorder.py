"""Asynchronous scoped prompt capture using native graph facts and private blobs."""

import hashlib
import json
import threading
from functools import partial

from agentos.flight_recorder import FlightRecorder
from agentos.ids import content_digest
from .database import StorageError, require_project

SCHEMA = "native-artifact-capture.v1"


class NativeArtifactRecorder(FlightRecorder):
    def __init__(self, graph, blobs):
        self.graph, self.blobs, self._closed = graph, blobs, False
        self._submission_lock = threading.Lock()
        # Reuse the bounded queue, redaction, counters and writer lifecycle.
        # The overridden writer and reader never open the SQLite index.
        super().__init__(blobs.root)

    def capture_for(self, run_id):
        return partial(self._capture, run_id)

    def _capture(self, run_id, _stream_dir, kind, prompt, meta=None):
        try:
            source = "sha256:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            with self._submission_lock:
                if self._closed:
                    with self._lock:
                        self._counters["dropped"] += 1
                    return
                self.record(kind, prompt, {"run_id": run_id, "source_digest": source,
                            "metadata": {key: value for key, value in (meta or {}).items()
                                         if key in {"head_commit", "template"}}})
        except Exception:
            with self._lock:
                self._counters["dropped"] += 1

    def _write(self, kind, digest, text, meta):
        if kind not in {"review.analysis", "review.gate", "review.checkpoint"}:
            raise ValueError("storage.artifact_kind_invalid")
        key = content_digest({"kind": kind, **meta})
        with self.graph.transaction() as transaction:
            run = transaction.require(meta["run_id"])
            if run.type != "Run":
                raise StorageError("storage.artifact_run_required")
            existing = transaction.produced_events(run.id, kind="artifact.captured")
            if any(node.payload.get("schema") == SCHEMA and node.payload.get("capture_key") == key for node in existing):
                return
            reference = self.blobs.put(text.encode("utf-8"))
            if reference["sha256"] != digest:
                raise StorageError("storage.artifact_digest_mismatch")
            event = transaction.put_node("Event", {
                "schema": SCHEMA, "kind": "artifact.captured", "artifact_kind": kind, "capture_key": key,
                **meta, "digest": "sha256:" + digest, "body_ref": reference,
                "redacted": meta["source_digest"] != "sha256:" + digest,
            }, {"creator": str(self.graph.scope.principal)})
            transaction.put_edge(run.id, event.id, "produced")

    def load(self, digest):
        self.blobs.path(digest.removeprefix("sha256:"))
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            row = conn.execute("SELECT payload FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
                               "AND convert_from(payload,'UTF8')::jsonb->>'schema'=%s "
                               "AND (convert_from(payload,'UTF8')::jsonb->>'digest'=%s "
                               "OR convert_from(payload,'UTF8')::jsonb->>'source_digest'=%s) LIMIT 1",
                               (self.graph.scope.workspace, self.graph.project, SCHEMA, digest, digest)).fetchone()
            if row is None:
                from .artifact_import import load
                return load(conn, self.graph.scope, self.graph.project, digest, self.blobs)
            try:
                return self.blobs.read(json.loads(bytes(row["payload"]))["body_ref"]).decode("utf-8")
            except StorageError as exc:
                if str(exc) != "storage.blob_unavailable":
                    raise
                return None

    def close(self):
        with self._submission_lock:
            if not self._closed:
                self._closed = True
                super().close()
        if self._writer.is_alive():
            raise StorageError("storage.artifact_writer_not_stopped")


def verify_artifacts(conn, workspace, blobs):
    verified = 0
    with conn.cursor(name="verify_native_captures") as cursor:
        cursor.execute("SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND type='Event' "
                       "AND convert_from(payload,'UTF8')::jsonb->>'schema'=%s", (workspace, SCHEMA))
        for (raw,) in cursor:
            body = json.loads(bytes(raw))
            reference = body["body_ref"]
            if body["digest"] != "sha256:" + reference["sha256"]:
                raise StorageError("storage.artifact_digest_mismatch")
            blobs.read(reference)
            verified += 1
    return verified
