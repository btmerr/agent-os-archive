"""OpenCode non-interactive executor adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import MappingProxyType

from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    prepare_tool_environment, resolve_fixed, worker_pinned_executable,
)
from .engine_credentials import credential_path, read_credential, redact

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
OPENCODE_EXECUTABLE_CANDIDATES = (
    "~/.opencode/bin/opencode",
    "~/.local/bin/opencode",
    "/opt/homebrew/bin/opencode",
    "/usr/local/bin/opencode",
)

# Hang-proof executor pin.
OPENCODE_DEFAULT_MODEL = "opencode/deepseek-v4-pro"


def resolve_opencode_executable(executable: Path | None = None) -> Path:
    """Resolve OpenCode through the adapter's single candidate contract."""
    if executable is not None:
        expanded = executable.expanduser().resolve()
        if not expanded.is_file():
            raise AdapterError("executable.missing", "opencode")
        return expanded
    # On a Fly worker the image's pinned binary wins over any copy a
    # self-update left under HOME on the login volume.
    pinned = worker_pinned_executable("opencode")
    if pinned is not None:
        return resolve_fixed((pinned,), name="opencode")
    return resolve_fixed(
        tuple(Path(candidate) for candidate in OPENCODE_EXECUTABLE_CANDIDATES),
        name="opencode",
    )


def opencode_config(*, network: bool, planning: bool = False) -> dict:
    """A complete inline policy, independent of host/project configuration."""
    permission = {
        "external_directory": "deny",
        "task": "deny",
        "edit": "deny" if planning else "allow",
        "bash": "deny" if planning else "allow",
        "webfetch": "allow" if network else "deny",
        "websearch": "allow" if network else "deny",
        "codesearch": "allow" if network else "deny",
    }
    return {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "share": "disabled",
        "snapshot": False,
        "plugin": [],
        "mcp": {},
        "permission": permission,
    }


def opencode_environment(*, run_dir: Path, network: bool, planning: bool = False) -> dict[str, str]:
    config_dir = run_dir / "opencode-config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": SAFE_TOOL_PATH,
        "HOME": Path.home().as_posix(),
        "USER": os.environ.get("USER", ""),
        "OPENCODE_CONFIG_DIR": config_dir.as_posix(),
        "OPENCODE_CONFIG_CONTENT": json.dumps(
            opencode_config(network=network, planning=planning), separators=(",", ":")
        ),
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
        "OPENCODE_AUTO_SHARE": "false",
    }


class OpenCodeAdapter:
    engine_id = "opencode"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    setup_artifacts = ("opencode-config",)
    needs_write_sandbox = True
    # Probed 2026-09-07: the zen provider endpoint. Plugin fetches to the
    # npm registry are denied under the cell and the CLI proceeds.
    egress_hosts = ("opencode.ai:443",)
    # The optional OpenCode Zen key file (a Fly worker's only opencode login)
    # travels to the run through the one-run credential pipe.
    credential_environment_keys = ("OPENCODE_API_KEY",)
    # XDG data/cache are OpenCode's documented session/database and cache roots.
    sandbox_extra_writable = (
        Path("~/.local/share/opencode").expanduser(),
        Path("~/.cache/opencode").expanduser(),
        Path("~/.local/state/opencode").expanduser(),
    )

    def __init__(self, *, executable: Path | None = None, model: str | None = None,
                 state_root_path: Path | None = None) -> None:
        self._executable = executable
        self._default_model = model or OPENCODE_DEFAULT_MODEL
        self._state_root = Path(state_root_path) if state_root_path else None
        self._active_api_key: str | None = None

    def effective_model(self, model: str | None) -> str | None:
        return model or self._default_model

    def resolve_executable(self) -> Path:
        return resolve_opencode_executable(self._executable)

    def build_argv(self, *, worktree: Path, model: str | None = None,
                   network: bool = False, prompt_path: Path | None = None) -> list[str]:
        del network, prompt_path
        argv = [self.resolve_executable().as_posix(), "--pure", "run",
                "--format", "json", "--thinking", "--auto",
                "--agent", "build", "--dir", worktree.as_posix()]
        argv.extend(["--model", model or self._default_model])
        return argv

    def environment(self) -> dict[str, str]:
        # Compatibility for direct adapter callers. Service uses environment_for_run.
        return opencode_environment(run_dir=Path("/private/tmp"), network=False)

    def environment_for_run(self, *, run_dir: Path, network: bool) -> dict[str, str]:
        env = opencode_environment(run_dir=run_dir, network=network)
        key = self.api_key()
        self._active_api_key = key
        if key is not None:
            env["OPENCODE_API_KEY"] = key
        return env

    def api_key(self) -> str | None:
        """The optional owner-managed OpenCode Zen key file
        (``opencode-api-key``); on a Fly worker, the run user's copy staged
        from the app secret."""
        return read_credential(
            credential_path("opencode-api-key", self._state_root), "opencode API key")

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Build argv/environment, apply the write-sandbox wrap, and keep
        environment_for_run's opencode-config side effect."""
        argv = self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path,
        )
        argv = apply_write_sandbox(argv, adapter=self, context=context)
        environment = dict(self.environment_for_run(
            run_dir=context.run_dir, network=context.network))
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.update(prepare_tool_environment(context, tool_path=environment["PATH"]))
        return PreparedRun(
            argv=tuple(argv),
            environment=MappingProxyType(environment),
            stdin_mode="prompt",
            setup_artifacts=(*self.setup_artifacts, "state-root"),
        )

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        summary = StreamSummary()
        text_parts: list[str] = []
        tokens = 0
        cost = 0.0
        observed_usage = observed_cost = False
        for raw in stdout_text.splitlines():
            raw = raw.strip()
            if not raw.startswith("{"):
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            summary.event_count += 1
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            session = event.get("sessionID") or part.get("sessionID")
            if isinstance(session, str):
                summary.session_id = session
            kind = str(event.get("type") or part.get("type") or "")
            if kind == "text" and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            elif kind == "text" and isinstance(event.get("text"), str):
                text_parts.append(event["text"])
            if kind in ("error", "session.error"):
                error = event.get("error")
                if isinstance(error, dict):
                    data = error.get("data") if isinstance(error.get("data"), dict) else {}
                    message = data.get("message") or error.get("message") or error.get("name")
                else:
                    message = event.get("message") or error
                summary.errors.append(str(message or kind)[:500])
            usage = part.get("tokens") if isinstance(part.get("tokens"), dict) else event.get("tokens")
            if isinstance(usage, dict):
                def numbers(value):
                    if isinstance(value, dict):
                        return sum(numbers(v) for v in value.values())
                    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0
                tokens += numbers(usage)
                observed_usage = True
            value = part.get("cost", event.get("cost"))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cost += float(value)
                observed_cost = True
        if text_parts:
            summary.final_message = "".join(text_parts).strip()[-4000:]
        summary.tokens = tokens if observed_usage else None
        summary.cost_usd = cost if observed_cost else None
        if self._active_api_key and summary.final_message is not None:
            summary.final_message = redact(summary.final_message, self._active_api_key)
        summary.errors = [redact(error, self._active_api_key) for error in summary.errors]
        return summary
