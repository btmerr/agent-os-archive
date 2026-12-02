"""Content-addressed prompt/artifact capture (flight recorder M2).

A write-behind store for bulk trajectory text the append-only graph must
not carry. Payload refs already record `prompt_digest` (prompt_registry);
this store makes those digests dereferenceable: blobs live at
``<root>/artifacts/<hh>/<sha256hex>`` (zlib-compressed), indexed in a
separate, rebuildable SQLite file that is NOT the graph.

Contract:
- Capture NEVER blocks or fails the caller: hashing is inline
  (sub-millisecond), compression and IO happen on one background writer
  thread; a full queue or a dead writer increments a counter instead of
  raising. A missing blob is a visible degraded state, never an error.
- The store is derived evidence, never authority. It can be deleted and
  the system stays correct; only dereferencing digests degrades.
- Known secret shapes are redacted before bytes are queued.
"""

from __future__ import annotations

import hashlib
import json
import queue
import re
import sqlite3
import threading
import zlib
from pathlib import Path

QUEUE_LIMIT = 512
_REDACTIONS = (
    # GitHub token families, AWS access keys, bearer headers.
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[REDACTED]"),
)


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class FlightRecorder:
    """One per state root; all methods are thread-safe."""

    def __init__(self, state_root: Path):
        self.artifacts = Path(state_root) / "artifacts"
        self.index_path = Path(state_root) / "artifacts.db"
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_LIMIT)
        self._lock = threading.Lock()
        self._counters = {"recorded": 0, "written": 0, "dropped": 0}
        self._writer = threading.Thread(
            target=self._drain, name="flight-recorder", daemon=True)
        self._writer.start()

    # -- capture (hot path) --------------------------------------------------

    def record(self, kind: str, text: str, meta: dict | None = None) -> str:
        """Hash inline, hand off, return the sha256:<hex> digest."""
        clean = redact(text)
        digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        try:
            self._queue.put_nowait((kind, digest, clean, dict(meta or {})))
            with self._lock:
                self._counters["recorded"] += 1
        except queue.Full:
            with self._lock:
                self._counters["dropped"] += 1
        return f"sha256:{digest}"

    def counters(self) -> dict:
        with self._lock:
            return dict(self._counters)

    # -- writer thread -------------------------------------------------------

    def _drain(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                self._write(*item)
                with self._lock:
                    self._counters["written"] += 1
            except Exception:
                # Capture must never take the process down; the gap is
                # visible as recorded > written.
                with self._lock:
                    self._counters["dropped"] += 1

    def _write(self, kind: str, digest: str, text: str, meta: dict) -> None:
        blob = self.artifacts / digest[:2] / digest
        if not blob.exists():
            blob.parent.mkdir(parents=True, exist_ok=True)
            payload = zlib.compress(text.encode("utf-8"), 6)
            tmp = blob.with_suffix(".tmp")
            tmp.write_bytes(payload)
            tmp.replace(blob)
        else:
            payload = blob.read_bytes()
        with sqlite3.connect(self.index_path) as index:
            index.execute(
                "CREATE TABLE IF NOT EXISTS artifacts ("
                "digest TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                "size INTEGER NOT NULL, compressed_size INTEGER NOT NULL, "
                "meta TEXT NOT NULL)")
            index.execute(
                "INSERT OR IGNORE INTO artifacts VALUES (?,?,?,?,?)",
                (f"sha256:{digest}", kind, len(text.encode("utf-8")),
                 len(payload), json.dumps(meta, sort_keys=True)))

    # -- read side (audit/eval tooling) --------------------------------------

    def load(self, digest: str) -> str | None:
        """Dereference a payload digest; None is the visible degraded state."""
        hexpart = digest.removeprefix("sha256:")
        blob = self.artifacts / hexpart[:2] / hexpart
        if not blob.exists():
            return None
        return zlib.decompress(blob.read_bytes()).decode("utf-8")

    def close(self) -> None:
        self._queue.put(None)
        self._writer.join(timeout=5)


_RECORDERS: dict[str, FlightRecorder] = {}
_RECORDERS_LOCK = threading.Lock()
_DEFAULT_ROOT: Path | None = None


def set_default_root(state_root: Path | None) -> None:
    """Name the one state root every capture in this process records under.

    ``capture_prompt`` used to locate the recorder at ``stream_dir.parent``.
    Checkpoint and review streams live under ``<state-root>/runs/<run>/``,
    so every reviewed run minted its own recorder: a stray ``artifacts.db``
    beside each run and one more parked ``flight-recorder`` thread for the
    life of the process (44 such run directories, 4-5 live threads in the
    2026-10-06/07 serve freeze samples). The service entry points set the
    root once; tests that mint throwaway roots leave it unset.
    """
    global _DEFAULT_ROOT
    with _RECORDERS_LOCK:
        _DEFAULT_ROOT = Path(state_root) if state_root is not None else None


def default_root() -> Path | None:
    with _RECORDERS_LOCK:
        return _DEFAULT_ROOT


def recorder_for(state_root: Path) -> FlightRecorder:
    key = str(Path(state_root).resolve())
    with _RECORDERS_LOCK:
        found = _RECORDERS.get(key)
        if found is None:
            found = _RECORDERS[key] = FlightRecorder(Path(state_root))
        return found


def close_recorders() -> None:
    """Drain, stop, and forget every open recorder.

    Production keeps one recorder per state root for the life of the
    process, so nothing calls this on the serve path. Tests and embedders
    that mint throwaway state roots need it: each root otherwise pins a
    parked writer thread in this registry forever, and that accumulated
    population is what a cross-test deadlock hides inside (2026-08-10
    shard-5 gate wedge).
    """
    with _RECORDERS_LOCK:
        recorders = list(_RECORDERS.values())
        _RECORDERS.clear()
    for recorder in recorders:
        recorder.close()


def capture_prompt(stream_dir: Path | None, kind: str, prompt: str,
                   meta: dict | None = None) -> None:
    """Best-effort capture keyed off the caller's stream directory.

    The process default root (``set_default_root``) locates the recorder;
    without one, the stream_dir's parent does. No stream_dir (tests, ad-hoc
    calls) means no capture — never an error.
    """
    if stream_dir is None:
        return
    try:
        root = default_root()
        recorder_for(root if root is not None else Path(stream_dir).parent).record(kind, prompt, meta)
    except Exception:
        return
