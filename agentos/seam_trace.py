"""Bounded seam-trace helper for contained verification lanes.

Call sites emit one of three categories (agent API, graph write, or engine
invocation) into a verification-owned sink. Capture is a no-op outside an
active sink, never raises, and never carries bodies, prompts, raw arguments,
or environment values. Redaction and the event cap come from the flight
recorder; this module does not change that store.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
from typing import NamedTuple

from .flight_recorder import QUEUE_LIMIT, redact
from .ids import utc_now

SINK_ENV = "AGENTOS_SEAM_TRACE_SINK"
TRACE_SCHEMA = "verification-seam-trace.v1"

AGENT_API = "agent_api"
GRAPH_WRITE = "graph_write"
ENGINE_INVOCATION = "engine_invocation"
CATEGORIES = frozenset({AGENT_API, GRAPH_WRITE, ENGINE_INVOCATION})

# Allowed locator/status fields only. Bodies, prompts, argv, env, and
# credentials are dropped by name, never stored, even if a caller passes them.
ALLOWED_KEYS = frozenset({
    "target", "method", "operation", "engine", "status", "at",
})
MAX_EVENTS = QUEUE_LIMIT
MAX_FIELD_CHARS = 160
# POSIX PIPE_BUF minimum so concurrent descendant appends stay atomic.
MAX_LINE_BYTES = 512
MAX_TRACE_BYTES = QUEUE_LIMIT * 256
MAX_SINK_READ_BYTES = QUEUE_LIMIT * 4096


class CollectedSink(NamedTuple):
    events: tuple[dict, ...]
    truncated: bool
    omitted_count: int | None
    malformed_count: int


def trace_context_active() -> bool:
    return bool(os.environ.get(SINK_ENV))


def emit(category: str, **fields: object) -> None:
    """Append one sanitized event to the active sink. Never raises."""
    try:
        sink = os.environ.get(SINK_ENV) or ""
        if not sink:
            return
        event = sanitize_event(category, fields)
        if event is None:
            return
        event.setdefault("at", utc_now())
        encoded = _encode_line(event)
        if encoded is None:
            return
        fd = os.open(sink, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
    except Exception:
        return


def lane_trace_payload(
    *,
    lane: str,
    events: tuple | list = (),
    truncated: bool = False,
    omitted_count: int | None = 0,
    malformed_count: int = 0,
) -> dict | None:
    """Bounded optional trace for one verification lane.

    None means the Evidence observation keeps its prior shape: no synthetic
    events, and no optional field.
    """
    trusted = [dict(event) for event in events if isinstance(event, dict)]
    if not trusted and not truncated and malformed_count <= 0:
        return None
    payload: dict[str, object] = {
        "schema": TRACE_SCHEMA,
        "lane": str(lane),
        "events": trusted,
        "truncated": bool(truncated),
    }
    if omitted_count is not None:
        payload["omitted_count"] = int(omitted_count)
    if malformed_count:
        payload["malformed_count"] = int(malformed_count)
    return payload


def collect_sink(path: Path | str) -> CollectedSink:
    """Read a sink in file order. Malformed lines are classified, not trusted."""
    empty = CollectedSink((), False, 0, 0)
    sink = Path(path)
    try:
        size = sink.stat().st_size
    except OSError:
        return empty
    if size <= 0:
        return empty
    read_capped = size > MAX_SINK_READ_BYTES
    try:
        with sink.open("rb") as stream:
            data = stream.read(MAX_SINK_READ_BYTES + 1)
    except OSError:
        return empty
    read_capped = read_capped or len(data) > MAX_SINK_READ_BYTES
    data = data[:MAX_SINK_READ_BYTES]
    text = data.decode("utf-8", errors="replace")
    valid: list[dict] = []
    malformed = 0
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        event = _parse_line(raw)
        if event is None:
            malformed += 1
            continue
        valid.append(event)
    truncated = read_capped
    omitted = 0
    stored = valid
    if len(stored) > MAX_EVENTS:
        omitted = len(stored) - MAX_EVENTS
        stored = stored[:MAX_EVENTS]
        truncated = True
    stored, extra = _fit_aggregate(stored)
    if extra:
        omitted += extra
        truncated = True
    omitted_count = None if read_capped else omitted
    return CollectedSink(tuple(stored), truncated, omitted_count, malformed)


def sanitize_event(category: object, fields: object) -> dict | None:
    if category not in CATEGORIES:
        return None
    if not isinstance(fields, Mapping):
        return None
    event: dict[str, object] = {"category": category}
    for key, value in fields.items():
        if key == "category" or key not in ALLOWED_KEYS:
            continue
        cleaned = _clean_value(value)
        if cleaned is None:
            continue
        event[str(key)] = cleaned
    return event


def _clean_value(value: object) -> str | int | float | bool | None:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, str):
        return redact(value)[:MAX_FIELD_CHARS]
    return None


def _parse_line(raw: str) -> dict | None:
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    return sanitize_event(value.get("category"), value)


def _encode_line(event: dict) -> bytes | None:
    payload = dict(event)
    while True:
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        encoded = (line + "\n").encode("utf-8")
        if len(encoded) <= MAX_LINE_BYTES:
            return encoded
        longest = ""
        longest_len = MAX_FIELD_CHARS
        for key, value in payload.items():
            if key == "category" or not isinstance(value, str):
                continue
            if len(value) >= longest_len:
                longest = key
                longest_len = len(value)
        if not longest or longest_len <= 8:
            return None
        payload[longest] = payload[longest][: longest_len // 2]


def _fit_aggregate(events: list[dict]) -> tuple[list[dict], int]:
    stored = list(events)
    omitted = 0
    while stored and _encoded_size(stored) > MAX_TRACE_BYTES:
        stored.pop()
        omitted += 1
    return stored, omitted


def _encoded_size(events: list[dict]) -> int:
    return len(json.dumps(events, separators=(",", ":"), ensure_ascii=False).encode())
