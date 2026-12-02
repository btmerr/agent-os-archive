"""xAI grok CLI engine adapter (grok-4.7 via Brian's grok.com login).

Stream format (observed live, grok 0.2.103 `--output-format streaming-json`):
token-level {"type":"thought","data":..}, {"type":"text","data":..} chunks,
{"type":"error","message":..}, and a final {"type":"end","sessionId":..,
"usage":{"total_tokens":..}}. Prompt goes in via --prompt-file (grok's -p
takes the prompt as an argument, not stdin).

Containment posture matches the claude adapter: tool policy plus a macOS write
sandbox and harness drift enforcement; web tools are cut when the mission's
network is off.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import MappingProxyType

from .usage import int_or_none as _int_or_none
from .usage import cache_read_tokens as _cache_read_tokens
from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    default_isolation_flags, prepare_tool_environment, resolve_fixed,
    worker_pinned_executable,
)
from .engine_credentials import credential_path, read_credential, redact

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

_CANDIDATES = (
    Path("~/.grok/bin/grok"),
    Path("~/.local/bin/grok"),
    Path("/opt/homebrew/bin/grok"),
)

# One value with agentos/routing_ledger.py GROK_DEFAULT_MODEL (2026-10-07):
# grok-4.7 is the requested model the 2026-10-01 refresh probed; the live CLI
# reports no resolved model identity, so none is inferred from it.
GROK_DEFAULT_MODEL = "grok-4.7"

# Stable, non-empty run.usage reasons for unparseable grok token usage: no
# usage-bearing "end" event ever appeared in the stream, versus one appeared
# but carried no numeric field this parser recognizes.
GROK_USAGE_ABSENT = "grok_usage_absent"
GROK_USAGE_UNPARSEABLE = "grok_usage_fields_unparseable"


class GrokAdapter:
    engine_id = "grok"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    # grok headless CANCELS the whole session when its Bash tool touches the
    # repo git dir (a linked worktree's .git lives OUTSIDE --cwd), killing
    # `git commit` even with --always-approve (0.2.93 & 0.2.103, probed
    # 2026-07-18). The harness host-commits dirty worktrees before
    # verification, so instruct grok not to commit at all.
    prompt_note = (
        "Do NOT run `git commit` or any other git command that writes to the "
        "repository's .git directory — your CLI cancels the session on it. "
        "Leave your changes uncommitted in the working tree; the harness "
        "commits them for you after the run."
    )
    stdin_mode = "devnull"  # TUI-first CLI: prompt via --prompt-file; stdin
                            # EOF reads as user disconnect and cancels the run
    sandbox_extra_writable = (Path("~/.grok").expanduser(),)  # sessions/logs
    # permission-mode auto + Bash makes tool policy a soft boundary; the
    # harness wraps this engine in an OS-enforced write sandbox.
    needs_write_sandbox = True
    # Probed 2026-09-07: the subscription chat proxy; API and auth hosts
    # for the API-key and token-refresh paths.
    egress_hosts = ("cli-chat-proxy.grok.com:443", "api.x.ai:443",
                    "auth.x.ai:443", "accounts.x.ai:443")
    # The optional xAI key file (a Fly worker's only grok login) travels to
    # the run through the one-run credential pipe, never request.json.
    credential_environment_keys = ("XAI_API_KEY",)

    def __init__(self, *, executable: Path | None = None, model: str | None = None,
                 state_root_path: Path | None = None) -> None:
        self._executable = executable
        self._default_model = model or GROK_DEFAULT_MODEL
        self._state_root = Path(state_root_path) if state_root_path else None
        self._active_api_key: str | None = None

    def resolve_executable(self) -> Path:
        # Historical July rollback: grok 0.2.103 (auto-updated
        # 2026-07-17) cancels ANY headless file mutation after one turn —
        # stopReason Cancelled, no tool call, even with --always-approve.
        # 0.2.93 stable edited fine, so deployment pinned the downloads binary.
        # That unsupported rollback is no longer an automatic fallback;
        # AGENTOS_GROK_BIN remains an authoritative owner choice.
        pinned = os.environ.get("AGENTOS_GROK_BIN")
        explicit = self._executable if self._executable is not None else (
            Path(pinned) if pinned else None)
        # On a Fly worker the image's pinned binary wins over any copy a
        # self-update left under HOME on the login volume.
        worker_pin = worker_pinned_executable("grok") if explicit is None else None
        candidates = ((explicit,) if explicit is not None
                      else (worker_pin,) if worker_pin is not None else _CANDIDATES)
        path = resolve_fixed(candidates, name=f"grok ({explicit})" if explicit is not None else "grok")
        if not os.access(path, os.X_OK):
            raise AdapterError("executable.not_executable", str(path))
        return path

    def effective_model(self, model: str | None) -> str:
        """The model this run actually launches with: override, else default."""
        return model or self._default_model

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        # grok 1.0.0 --help has no first-party repo-config isolation flag
        # (checked 2026-08-12). Containment remains worktree + write sandbox.
        return default_isolation_flags()

    def build_argv(
        self, *, worktree: Path, model: str | None = None, network: bool = False,
        prompt_path: Path | None = None,
    ) -> list[str]:
        # No first-party isolation argv: isolation_flags() is empty-with-reason.
        argv = [
            self.resolve_executable().as_posix(),
            "--output-format", "streaming-json",
            "--permission-mode", "auto",  # acceptEdits cancels headless (observed)
            "--allow", "Bash",
            "--max-turns", "500",  # headless default is tiny (observed: 5)
            "--cwd", worktree.as_posix(),
            "--model", model or self._default_model,
        ]
        if not network:
            argv.append("--disable-web-search")
        if prompt_path is not None:
            argv.extend(["--prompt-file", prompt_path.as_posix()])
        else:
            argv.extend(["-p", "-"])  # placeholder; prompt_path is the real path
        return argv

    def environment(self) -> dict[str, str]:
        # grok stores auth under ~/.grok — needs HOME like claude.
        env = {"PATH": SAFE_TOOL_PATH, "HOME": Path.home().as_posix(),
               "USER": os.environ.get("USER", "")}
        key = self.api_key()
        self._active_api_key = key
        if key is not None:
            env["XAI_API_KEY"] = key
        return env

    def api_key(self) -> str | None:
        """The optional owner-managed xAI key file (``xai-api-key``); on a
        Fly worker, the run user's copy staged from the app secret."""
        return read_credential(credential_path("xai-api-key", self._state_root), "grok API key")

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

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        summary = StreamSummary()
        text_parts: list[str] = []
        usage_event_seen = False
        terminal_seen = False
        for line in stdout_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            summary.event_count += 1
            kind = event.get("type")
            if kind == "text" and isinstance(event.get("data"), str):
                text_parts.append(event["data"])
                terminal_seen = False
            elif kind == "thought":
                terminal_seen = False
            elif kind == "error":
                summary.errors.append(str(event.get("message") or "error")[:500])
            elif kind == "end":
                terminal_seen = True
                # Text and a zero exit code do not prove completion. Only
                # the observed EndTurn terminal reason does; unknown or
                # missing reasons fail closed until qualified on the host.
                if event.get("stopReason") != "EndTurn":
                    summary.errors.append(
                        f"grok.end: {event.get('stopReason') or 'missing stopReason'}"[:500])
                if isinstance(event.get("sessionId"), str):
                    summary.session_id = event["sessionId"]
                usage = event.get("usage")
                if isinstance(usage, dict):
                    usage_event_seen = True
                else:
                    usage = {}
                total = _int_or_none(usage.get("total_tokens"))
                if total is not None:
                    summary.tokens = total
                input_tokens = _int_or_none(usage.get("input_tokens"))
                if input_tokens is not None:
                    summary.input_tokens = input_tokens
                output_tokens = _int_or_none(usage.get("output_tokens"))
                if output_tokens is not None:
                    summary.output_tokens = output_tokens
                cache_read = _cache_read_tokens(usage)
                if cache_read is not None:
                    summary.cached_input_tokens = cache_read
                total_cost = event.get("total_cost_usd")
                if (isinstance(total_cost, (int, float))
                        and not isinstance(total_cost, bool)):
                    summary.cost_usd = float(total_cost)
                elif "total_cost_usd" not in event:
                    model_usage = event.get("modelUsage")
                    if isinstance(model_usage, dict):
                        costs = [
                            model.get("costUSD")
                            for model in model_usage.values()
                            if isinstance(model, dict)
                            and isinstance(model.get("costUSD"), (int, float))
                            and not isinstance(model.get("costUSD"), bool)
                        ]
                        if costs:
                            summary.cost_usd = float(sum(costs))
        if text_parts:
            summary.final_message = "".join(text_parts)[-4000:]
        if not terminal_seen:
            summary.errors.append("grok.incomplete: missing terminal end event")
        if summary.tokens is None:
            summary.usage_unparsed = (
                GROK_USAGE_UNPARSEABLE if usage_event_seen else GROK_USAGE_ABSENT)
        if self._active_api_key and summary.final_message is not None:
            summary.final_message = redact(summary.final_message, self._active_api_key)
        summary.errors = [redact(error, self._active_api_key) for error in summary.errors]
        return summary
