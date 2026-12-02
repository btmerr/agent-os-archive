"""Kimi Code K3 execution adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import MappingProxyType

from .usage import int_or_none as _int_or_none
from .usage import cache_read_tokens as _cache_read_tokens
from .usage import usage_totals as _usage_totals
from .adapter import (
    PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    default_isolation_flags, prepare_tool_environment, resolve_fixed,
    worker_pinned_executable,
)

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_CANDIDATES = (
    Path("~/.kimi-code/bin/kimi"),
    Path("~/.local/bin/kimi"),
    Path("/opt/homebrew/bin/kimi"),
    Path("/usr/local/bin/kimi"),
)

# Stable, non-empty run.usage reasons for unparseable Kimi token usage: no
# usage-bearing event ever appeared in the stream, versus one appeared but
# carried no numeric field this parser recognizes.
KIMI_USAGE_ABSENT = "kimi_usage_absent"
KIMI_USAGE_UNPARSEABLE = "kimi_usage_fields_unparseable"


class KimiAdapter:
    engine_id = "kimi"
    needs_write_sandbox = True
    # Probed 2026-09-07: the coding endpoint and the OAuth token refresh.
    egress_hosts = ("code.kimi.com:443", "auth.kimi.com:443", "api.kimi.com:443")
    sandbox_extra_writable = (Path("~/.kimi-code").expanduser(),)
    stdin_mode = "devnull"

    def __init__(self, *, executable: Path | None = None, model: str = "kimi-code/k3") -> None:
        self._executable = executable
        self._default_model = model

    def resolve_executable(self) -> Path:
        if self._executable is not None:
            return self._executable.expanduser().resolve()
        pinned = worker_pinned_executable("kimi")
        return resolve_fixed((pinned,) if pinned is not None else _CANDIDATES, name="kimi")

    def effective_model(self, model: str | None) -> str:
        """The model this run actually launches with: override, else default."""
        return model or self._default_model

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        # kimi 0.27.0 --help has no first-party repo-config isolation flag
        # (checked 2026-08-06). Containment remains worktree + write sandbox.
        return default_isolation_flags()

    def build_argv(self, *, worktree: Path, model: str | None = None,
                   network: bool = False, prompt_path: Path | None = None) -> list[str]:
        # No first-party isolation argv: isolation_flags() is empty-with-reason.
        del network
        if prompt_path is None or not prompt_path.is_file():
            prompt = ""
        else:
            prompt = prompt_path.read_text(encoding="utf-8")
        return [
            self.resolve_executable().as_posix(), "-p", prompt,
            "--output-format", "stream-json",
            "--add-dir", worktree.resolve().as_posix(),
            "-m", model or self._default_model,
        ]

    def environment(self) -> dict[str, str]:
        return {"PATH": SAFE_TOOL_PATH, "HOME": Path.home().as_posix(),
                "USER": os.environ.get("USER", "")}

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Build argv/environment and apply the write-sandbox wrap."""
        argv = self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path,
        )
        argv = apply_write_sandbox(argv, adapter=self, context=context)
        environment = dict(self.environment())
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.update(prepare_tool_environment(context, tool_path=environment["PATH"]))
        return PreparedRun(
            argv=tuple(argv),
            environment=MappingProxyType(environment),
            setup_artifacts=("state-root",),
            stdin_mode=self.stdin_mode,
        )

    def parse_stream(
        self, stdout_text: str, *, preserve_final_message: bool = False,
    ) -> StreamSummary:
        summary = StreamSummary()
        text_parts: list[str] = []
        tokens = 0
        observed_usage = False
        usage_event_seen = False
        for raw in stdout_text.splitlines():
            raw = raw.strip()
            if not raw.startswith("{"):
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            summary.event_count += 1
            kind = str(event.get("type") or event.get("event") or "")
            role = str(event.get("role") or "")
            session = event.get("session_id") or event.get("sessionId")
            if isinstance(session, str):
                summary.session_id = session
            if kind in ("assistant", "message", "text") or role == "assistant":
                message = event.get("message")
                if isinstance(message, str):
                    text_parts.append(message)
                elif isinstance(event.get("text"), str):
                    text_parts.append(event["text"])
                elif isinstance(event.get("content"), str):
                    text_parts.append(event["content"])
                elif isinstance(message, dict):
                    for block in message.get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "text" \
                                and isinstance(block.get("text"), str):
                            text_parts.append(block["text"])
            if kind in ("result", "finish", "end"):
                result = event.get("result") or event.get("text")
                if isinstance(result, str):
                    summary.final_message = result
            if kind in ("error", "failed") or event.get("is_error"):
                detail = event.get("error") or event.get("message") or event.get("subtype") or kind
                if isinstance(detail, dict):
                    detail = detail.get("message") or detail.get("type") or "error"
                summary.errors.append(str(detail)[:500])
            usage = event.get("usage")
            if isinstance(usage, dict):
                usage_event_seen = True
                event_tokens, input_tokens, output_tokens = _usage_totals(usage)
                if event_tokens is not None:
                    tokens += event_tokens
                    observed_usage = True
                if input_tokens is not None:
                    summary.input_tokens = (summary.input_tokens or 0) + input_tokens
                if output_tokens is not None:
                    summary.output_tokens = (summary.output_tokens or 0) + output_tokens
                cache_read = _cache_read_tokens(usage)
                if cache_read is not None:
                    summary.cached_input_tokens = (
                        (summary.cached_input_tokens or 0) + cache_read)
        if summary.final_message is None and text_parts:
            final_message = "".join(text_parts).strip()
            summary.final_message = (
                final_message if preserve_final_message else final_message[-4000:])
        summary.tokens = tokens if observed_usage else None
        if not observed_usage:
            summary.usage_unparsed = (
                KIMI_USAGE_UNPARSEABLE if usage_event_seen else KIMI_USAGE_ABSENT)
        # Kimi Code 0.27.0 does not report a monetary field; the dataclass
        # default deliberately preserves unknown rather than inventing zero.
        return summary
