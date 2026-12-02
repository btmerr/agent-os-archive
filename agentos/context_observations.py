"""Bounded metadata from tool-result frames already exposed by CLI streams.

These frames do not establish what the model consumed. Counts describe only
the observed serialized text, not hidden tools, schemas, or session history.
"""

from __future__ import annotations

from io import StringIO
import json

from .context_assembly import measured, unknown
from .prompt_registry import text_digest

MAX_RECORDS = 16
MAX_FRAME_CHARS = 1_048_576


def attach(payload: dict, *, engine: str, raw: str | None) -> dict:
    """Extend the existing usage Event, without a second event or store."""
    return {**payload, "context_observations": observe_stream(engine, raw)}


def _results(engine: str, event: dict):
    if engine == "claude" and event.get("type") == "user":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                value = block.get("content")
                if isinstance(value, str):
                    yield str(block.get("tool_use_id") or "unknown"), value
    if engine == "codex" and event.get("type") == "item.completed":
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "command_execution":
            value = item.get("aggregated_output")
            if isinstance(value, str):
                yield str(item.get("id") or "unknown"), value


def observe_stream(engine: str, raw: str) -> dict:
    records = []
    count = total = skipped = 0
    invalid_results = 0
    raw = raw if isinstance(raw, str) else ""
    for line in StringIO(raw):
        if len(line) > MAX_FRAME_CHARS:
            skipped += 1
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        for source, text in _results(engine, event):
            try:
                size = len(text.encode("utf-8"))
                digest = text_digest(text)
            except UnicodeError:
                invalid_results += 1
                continue
            count += 1
            total += size
            if len(records) < MAX_RECORDS:
                records.append({"source": source[:200], "digest": digest,
                                "returned_bytes": measured(size)})
    return {
        "schema": "agentos.context-observations.v1",
        "tool_results": {
            "status": "partial" if count else "unknown",
            "reason": "CLI stream frames cover only exposed tool-result text",
            "returned_bytes": measured(total) if count else unknown("no tool-result text exposed"),
            "model_visible_bytes": unknown("CLI does not expose the final model input"),
            "record_count": count, "sample": records,
            "sample_truncated": count > len(records), "oversized_frames_skipped": skipped,
            "unmeasured_results": invalid_results,
        },
        "repo_instructions": unknown("CLI-managed instruction loading is not exposed"),
        "skills_corpus": unknown("CLI-managed skill loading is not exposed"),
        "tool_schemas": unknown("complete tool schemas are not exposed"),
        "discarded_output": unknown("CLI compaction contents are not exposed"),
    }
