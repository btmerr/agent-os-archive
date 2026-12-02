"""Caller-driven Claude JSONL streams backed by durable permission interrupts.

One controller owns a run/session at a time. The caller supplies a nonblocking
byte reader (``read(size)`` returns None or raises BlockingIOError while idle,
and b"" at EOF), a byte writer for Claude stdin, and a byte output sink. Writers
must report the number of bytes written and support flush. A short, blocked or
failed write is ambiguous: it is never retried. Streams remain caller-owned.

``start`` sends one user record, ``poll`` reads one bounded chunk and settles
answers even on idle reads, and ``run`` drives both until EOF. No process is
launched here. Prompt intent and session closure are append-only Events; reply
intent and single-use authorization belong to ClaudePermissionBridge. Reusing
a closed session is refused; reconnecting a live session never resends a prompt
or an attempted reply. An intent without a send is deliberately not replayed.
"""

from __future__ import annotations

import json
import time

from ..ids import content_digest, utc_now
from ..storage.node_reads import iter_select
from .claude import ClaudePermissionBridge, ClaudePermissionError

PROMPT_EVENT = "claude.transport.prompt"
CLOSED_EVENT = "claude.transport.closed"
MAX_FRAME_BYTES = 1024 * 1024


class ClaudeTransportError(ClaudePermissionError):
    """A framing, stream, or session failure; the session must stop."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"nonfinite JSON value: {value}")


class ClaudeStreamController:
    """Single-owner, bounded stream controller; see the module stream contract."""

    def __init__(self, graph, *, run_id, session_id, reader, writer, output,
                 max_frame_bytes=MAX_FRAME_BYTES):
        if not isinstance(max_frame_bytes, int) or max_frame_bytes < 1:
            raise ValueError("max_frame_bytes must be positive")
        self.graph, self.run_id, self.session_id = graph, run_id, session_id
        self.reader, self.writer, self.output = reader, writer, output
        self.max_frame_bytes = max_frame_bytes
        self.bridge = ClaudePermissionBridge(graph, self, run_id=run_id, session_id=session_id)
        self._buffer = bytearray()
        self._started = False
        self.closed = bool(self._events(CLOSED_EVENT))

    def _events(self, kind):
        return list(iter_select(self.graph, "Event", kinds=(kind,),
                                payload={"run": self.run_id, "session_id": self.session_id}))

    def _record(self, kind, **fields):
        with self.graph.transaction() as tx:
            tx.put_node("Event", {"kind": kind, "at": utc_now(), "run": self.run_id,
                                  "session_id": self.session_id, **fields},
                        {"creator": "agentos-claude"})

    def close(self, reason="caller_closed"):
        """Durably stop this session without closing the caller's streams."""
        if not self.closed:
            self.closed = True
            self._buffer.clear()
            self._record(CLOSED_EVENT, reason=reason)

    def _fail(self, code):
        self.close(code)
        raise ClaudeTransportError(f"claude.transport.{code}")

    def _write(self, stream, data):
        # Do not finish partial writes: a receiver may already have acted.
        if stream.write(data) != len(data):
            raise OSError("ambiguous short write")
        stream.flush()

    def _encode(self, message):
        data = json.dumps(message, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
        if len(data) > self.max_frame_bytes:
            self._fail("frame_too_large")
        return data + b"\n"

    def send(self, message):
        """Bridge reply transport. The bridge records intent before this call."""
        if self.closed or not self._started:
            raise ClaudeTransportError("claude.transport.not_connected")
        try:
            self._write(self.writer, self._encode(message))
        except Exception:
            self.close("reply_write_failed")
            raise

    def start(self, prompt):
        """Send the initial user message once per bound session, even after restart."""
        if self.closed:
            raise ClaudeTransportError("claude.transport.closed")
        if not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        data = self._encode({"type": "user", "session_id": self.session_id,
                             "message": {"role": "user", "content": prompt},
                             "parent_tool_use_id": None})
        digest = content_digest(prompt)
        prior = self._events(PROMPT_EVENT)
        if prior:
            if any(event.payload["digest"] != digest for event in prior):
                self._fail("prompt_changed")
        else:
            self._record(PROMPT_EVENT, digest=digest)
            try:
                self._write(self.writer, data)
            except Exception as exc:
                self.close("prompt_write_failed")
                raise ClaudeTransportError("claude.transport.prompt_in_doubt") from exc
        self._started = True

    def _frame(self, raw):
        # Non-JSON CLI diagnostics remain byte-for-byte output. JSON-looking
        # records must parse strictly; ambiguous permission data stops the session.
        stripped = raw.lstrip()
        if not stripped.startswith((b"{", b"[")):
            self._write(self.output, raw)
            return
        try:
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant)
            if not isinstance(message, dict):
                raise ValueError("expected a JSON object")
            if message.get("type") == "control_request":
                request = message.get("request")
                if not isinstance(request, dict) or request.get("subtype") != "can_use_tool":
                    self._fail("unsupported_control_request")
                self.bridge.receive(message)
                return
        except (ValueError, RecursionError) as exc:
            self.close("invalid_frame")
            raise ClaudeTransportError("claude.transport.invalid_frame") from exc
        self._write(self.output, raw)

    def _feed(self, chunk):
        for part in chunk.splitlines(keepends=True):
            # Only LF terminates JSONL, not arbitrary Unicode/ASCII line breaks.
            self._buffer.extend(part)
            if len(self._buffer.rstrip(b"\n")) > self.max_frame_bytes:
                self._fail("frame_too_large")
            if self._buffer.endswith(b"\n"):
                raw = bytes(self._buffer)
                self._buffer.clear()
                self._frame(raw)

    def poll(self):
        """Read once and settle durable answers; return False once disconnected.

        The reader must be nonblocking so a held tool call cannot prevent polling
        its approval. No reply is attempted after EOF or a framing/read failure.
        """
        if self.closed:
            return False
        if not self._started:
            raise ClaudeTransportError("claude.transport.not_started")
        try:
            try:
                chunk = self.reader.read(min(65536, self.max_frame_bytes + 1))
            except BlockingIOError:
                chunk = None
            if chunk == b"":
                if self._buffer:
                    if self._buffer.lstrip().startswith((b"{", b"[")):
                        self._fail("truncated_frame")
                    self._write(self.output, bytes(self._buffer))
                self.close("eof")
                return False
            if chunk is not None:
                if not isinstance(chunk, bytes):
                    self._fail("invalid_read")
                self._feed(chunk)
            self.bridge.settle()
        except Exception:
            self.close("stream_failed")
            raise
        return True

    def run(self, prompt, *, poll_interval=0.05):
        """Drive caller-supplied streams until disconnect; no background work."""
        if not 0 < poll_interval <= 1:
            raise ValueError("poll_interval must be in (0, 1]")
        self.start(prompt)
        while self.poll():
            time.sleep(poll_interval)
