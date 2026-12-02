"""Human-readable projections of engine JSONL streams — the 'watch it think'
layer. Read-only: parses tails of stream files the transports/supervisor
already write. Never authority, pure observation."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

TAIL_BYTES = 96_000

MAX_TAIL_BYTES = 128000


def preserve_remote_preview(run_dir: Path, preview: dict, *, engine: str) -> None:
    """A private observation cache, never a terminal or verification receipt."""
    from .runner.remote import _write_outcome_atomic, redact_secret_material
    tail = preview['stdout_tail']
    body = {key: preview[key] for key in ('observed_at', 'last_output_at', 'bytes')}
    body['events'] = ([redact_secret_material(line) for line in
                      render_events(tail[-TAIL_BYTES:], engine=engine)] if tail is not None else None)
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_outcome_atomic(run_dir / 'stream-preview.json', body)


def remote_preview_events(run_dir: Path, *, engine: str, limit: int) -> list[str]:
    """Render the last worker observation without making a remote call."""
    from .runner.remote import _read_control_file
    try:
        directory = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            preview = json.loads(_read_control_file(directory, 'stream-preview.json', max_bytes=600000))
        finally:
            os.close(directory)
    except (OSError, ValueError):
        return ['Remote output unavailable; no preview has been collected.']
    age = max(0, int(time.time() - preview['observed_at']))
    output_age = (max(0, int(time.time() - preview['last_output_at']))
                  if preview['last_output_at'] is not None else None)
    status = f'Remote output observed {age}s ago.'
    if preview['events'] is None:
        return [status + ' Output unavailable.']
    status += f' Last output change {output_age}s ago; {preview["bytes"]} bytes.'
    return [status, *preview['events'][-max(0, limit - 1):]][:limit]


def turn_open(path: Path, engine: str):
    """True/False only from recognized stream boundaries; otherwise unknown."""
    if engine not in {'codex', 'claude'}:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            offset = max(0, info.st_size - MAX_TAIL_BYTES)
            stream.seek(offset)
            data = stream.read(MAX_TAIL_BYTES)
            if offset:
                data = data.partition(b'\n')[2]
    except OSError:
        return None
    state = None
    tools = set()
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        if engine == 'codex':
            body = event.get('msg') if isinstance(event.get('msg'), dict) else event
            kind = body.get('type')
            if kind == 'turn.started':
                state = True
                tools.clear()
            elif kind in {'turn.completed', 'turn.failed', 'error'}:
                state = False
                tools.clear()
            elif kind in {'item.started', 'item.completed'} and isinstance(event.get('item'), dict):
                item = event['item']
                if item.get('type') in {'command_execution', 'mcp_tool_call', 'web_search'}:
                    identity = str(item.get('id') or 'tool')
                    if kind == 'item.started':
                        tools.add(identity)
                    else:
                        tools.discard(identity)
                    state = not tools
        elif event.get('type') == 'stream_event' and isinstance(event.get('event'), dict):
            kind = event['event'].get('type')
            if kind in {'message_start', 'content_block_start', 'content_block_delta', 'message_delta'}:
                state = True
            elif kind == 'message_stop':
                state = False
        elif event.get('type') in {'result', 'error'}:
            state = False
    return False if tools else state


def tail_events(path: Path, *, engine: str = "codex", limit: int = 40) -> list[str]:
    if not path.is_file():
        return []
    try:
        with path.open("rb") as source:
            source.seek(max(0, path.stat().st_size - TAIL_BYTES))
            text = source.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return render_events(text, engine=engine, limit=limit)


def render_events(text: str, *, engine: str = "codex", limit: int = 40) -> list[str]:
    """Project an already bounded transcript tail without a host file path."""
    lines: list[str] = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if engine == "codex":
            rendered = _codex_event(event)
        elif engine == "grok":
            rendered = _grok_event(event, lines)
        elif engine == "opencode":
            rendered = _opencode_event(event)
        elif engine == "kimi":
            rendered = _kimi_event(event)
        elif engine == "muse":
            rendered = _muse_event(event)
        else:
            rendered = _claude_event(event)
        if rendered:
            lines.append(rendered)
    return lines[-limit:]


def _codex_event(event: dict) -> str | None:
    kind = event.get("type") or ""
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    if kind == "thread.started":
        return "· thread started"
    if kind in ("item.completed", "item.started"):
        item_type = str(item.get("type") or "")
        if item_type == "agent_message" and kind == "item.completed":
            text = str(item.get("text") or "")
            return f"» {text[:220]}"
        if item_type == "reasoning":
            text = str(item.get("text") or item.get("summary") or "")
            return f"… {text[:180]}" if text else None
        if "web_search" in item_type:
            query = str(item.get("query") or item.get("text") or "")
            return f"◇ web {query[:140]}" if kind == "item.started" or query else None
        if item_type in ("command_execution", "local_shell_call"):
            command = str(item.get("command") or item.get("text") or "")
            if kind == "item.started":
                return f"$ {command[:180]}"
            exit_code = item.get("exit_code")
            return f"$ {command[:160]} → exit {exit_code}" if command else None
        if item_type in ("file_change", "patch_apply"):
            return f"✎ edit {str(item.get('path') or '')[:140]}"
    if kind == "turn.completed":
        usage = event.get("usage") or {}
        tokens = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        return f"✓ turn complete ({tokens} tokens)"
    if kind in ("turn.failed", "error"):
        return f"✗ {str(event.get('message') or kind)[:200]}"
    return None


def _grok_event(event: dict, lines: list[str]) -> str | None:
    """grok streams token-level chunks — coalesce them into running lines."""
    kind = event.get("type")
    data = event.get("data")
    if kind in ("thought", "text") and isinstance(data, str):
        prefix = "… " if kind == "thought" else "» "
        if lines and lines[-1].startswith(prefix) and len(lines[-1]) < 220:
            lines[-1] += data
            return None
        return prefix + data
    if kind == "error":
        return f"✗ {str(event.get('message') or 'error')[:200]}"
    if kind == "end":
        usage = event.get("usage") or {}
        return f"✓ turn complete ({usage.get('total_tokens', '?')} tokens)"
    if kind and kind not in ("thought", "text") and isinstance(event.get("name"), str):
        return f"tool {event['name']}"
    return None


def _claude_event(event: dict) -> str | None:
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        return "· session started"
    if kind == "assistant":
        message = event.get("message") or {}
        for block in message.get("content") or []:
            if block.get("type") == "text" and block.get("text"):
                return f"» {str(block['text'])[:220]}"
            if block.get("type") == "tool_use":
                return _humanize_tool(block.get("name", "tool"),
                                      block.get("input") or {})
    if kind == "result":
        if event.get("is_error"):
            return f"✗ {str(event.get('subtype') or 'error')[:120]}"
        return "✓ turn complete"
    return None


def _opencode_event(event: dict) -> str | None:
    kind = str(event.get("type") or "")
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    part_kind = str(part.get("type") or kind)
    if part_kind in ("step-start", "step_start"):
        return "· step started"
    if part_kind == "reasoning":
        text = str(part.get("text") or event.get("text") or "")
        return f"… {text[:180]}" if text else None
    if part_kind == "text":
        text = str(part.get("text") or event.get("text") or "")
        return f"» {text[:220]}" if text else None
    if part_kind in ("tool", "tool_use", "tool-call"):
        name = str(part.get("tool") or part.get("name") or "tool")
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        args = state.get("input") if isinstance(state.get("input"), dict) else {}
        return _humanize_tool(name, args)
    if part_kind in ("step-finish", "step_finish"):
        usage = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        def total(value):
            if isinstance(value, dict):
                return sum(total(item) for item in value.values())
            return value if isinstance(value, int) and not isinstance(value, bool) else 0
        return f"✓ step complete ({total(usage)} tokens)"
    if kind in ("error", "session.error"):
        error = event.get("error")
        data = error.get("data") if isinstance(error, dict) and isinstance(error.get("data"), dict) else {}
        message = data.get("message") or (error.get("message") if isinstance(error, dict) else error)
        return f"✗ {str(message or kind)[:200]}"
    return None


def _kimi_event(event: dict) -> str | None:
    kind = str(event.get("type") or event.get("event") or "")
    if kind in ("system", "init", "session"):
        return "· session started"
    if kind in ("assistant", "message", "text"):
        message = event.get("message")
        text = message if isinstance(message, str) else event.get("text")
        if isinstance(message, dict):
            blocks = message.get("content") or []
            text = next((block.get("text") for block in blocks
                         if isinstance(block, dict) and block.get("type") == "text"), text)
        return f"» {str(text)[:220]}" if text else None
    if kind in ("tool", "tool_use", "tool-call"):
        return _humanize_tool(str(event.get("name") or event.get("tool") or "tool"),
                              event.get("input") if isinstance(event.get("input"), dict) else {})
    if kind in ("error", "failed") or event.get("is_error"):
        error = event.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error.get("type")
        return f"✗ {str(error or event.get('message') or event.get('subtype') or kind)[:200]}"
    if kind in ("result", "finish", "end"):
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        return f"✓ turn complete ({usage.get('total_tokens', '?')} tokens)"
    return None


def _muse_event(event: dict) -> str | None:
    """muse streams one object per line: payload_type, payload, stream.

    See agentos/runner/muse.py's parse_stream docstring and
    corpus/clis/muse.md for the event shape."""
    payload_type = str(event.get("payload_type") or "")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    stream = event.get("stream") if isinstance(event.get("stream"), dict) else {}
    if stream.get("kind") == "session" and payload_type == "runtime.command.accepted":
        return "· session started"
    if payload_type.startswith("run.terminal."):
        terminal = str(payload.get("terminal") or "")
        if terminal == "failed" or payload_type.endswith(".failed"):
            reason = payload.get("reason")
            return f"✗ {str(reason)[:200]}" if isinstance(reason, str) and reason else f"✗ {payload_type}"
        text = payload.get("text")
        return f"» {str(text).strip()[:220]}" if isinstance(text, str) and text.strip() else "✓ turn complete"
    if payload_type == "task.lifecycle.failed":
        nested = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        reason = nested.get("reason") or payload.get("reason")
        return f"✗ {str(reason)[:200]}" if isinstance(reason, str) and reason else None
    if payload_type.startswith("task.lifecycle."):
        nested = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        kind = str(nested.get("kind") or payload_type.rsplit(".", 1)[-1])
        return f"· task {kind}"
    if "reasoning" in payload_type:
        text = str(payload.get("text") or "")
        return f"… {text[:180]}" if text else None
    if "tool" in payload_type:
        name = str(payload.get("name") or payload.get("tool") or "tool")
        args = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        return _humanize_tool(name, args)
    return None


def _humanize_tool(name: str, args: dict) -> str:
    """Machine payloads never reach the UI raw — render the product's
    language: what the agent is DOING, not the API call it made."""
    if name in ("Read", "NotebookRead"):
        loc = str(args.get("file_path") or "")
        window = ""
        if args.get("offset"):
            window = f" :{args['offset']}–{int(args.get('offset', 0)) + int(args.get('limit', 0) or 0) or ''}"
        return f"◇ read {_trim_path(loc)}{window}"
    if name in ("Edit", "Write", "NotebookEdit"):
        return f"✎ {'write' if name == 'Write' else 'edit'} {_trim_path(str(args.get('file_path') or ''))}"
    if name == "Bash":
        return f"$ {str(args.get('command') or '')[:160]}"
    if name in ("Grep", "Glob"):
        pattern = str(args.get('pattern') or '')[:60]
        return f"◇ {name.lower()} {pattern}"
    if name in ("WebSearch", "WebFetch"):
        return f"◇ web {str(args.get('query') or args.get('url') or '')[:80]}"
    if name == "TodoWrite":
        return "· planning steps"
    snippet = json.dumps(args)[:80]
    return f"◇ {name.lower()} {snippet}"


def _trim_path(path: str) -> str:
    for prefix in ("/Users/owner/", "/private/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
    parts = path.split("/")
    return "/".join(parts[-3:]) if len(parts) > 3 else path
