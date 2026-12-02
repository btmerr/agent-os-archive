"""Hermes engine adapter — programmatic `--oneshot` only.

Contract source: historical reconstruction in
`/Users/owner/agent-os/docs/AGENT_RUNTIME_CONTRACTS.md` (Hermes section,
"Programmatic prompt-proxy launch contract"). That document is the sole
recovered end-to-end adapter contract for Hermes.

## Implemented

- Executable discovery via fixed host candidates (see `_CANDIDATES`).
- Hermes argv: ``[<hermes>, "--oneshot", <prompt text>]``, launched through
  the shared cleaner inside the Seatbelt or bubblewrap write sandbox.
- The launch cleaner strips GIT_*, PYTHON*, LD_* and DYLD_* variables and
  replaces PATH with the guarded tool path; ``NO_COLOR=1`` is set if unset.
- Writes are limited to the worktree, run directory, temporary roots and
  ``~/.hermes``. Launch fails closed without a host write sandbox. Reads and
  network egress remain uncontained.
- No MCP servers: ``HERMES_HOME`` selects a run-local home whose
  ``config.yaml`` declares ``mcp_servers: {}`` (see
  ``isolated_hermes_home``). Inherited home, profile and config selectors are
  dropped; launch fails closed when the isolation cannot be established.
- Unstructured stdout capture: final message is the stripped log tail.

## Explicitly excluded modes (not implemented)

- Interactive CLI (`hermes` with no flags)
- Direct skill / `-z` mode (`hermes --skills … -z "…"`)
- Resident watcher (`hermes_chat_watcher` / `-z` helper cues)
- Cron / scheduled Hermes jobs (`hermes cron create …`)

Do not treat `-z` as an alias for `--oneshot`; the contract records them as
contradictory spellings in separate evidence classes.

## Seam limitations vs the historical proxy

- The agent-os-v1 supervisor always opens the child's stdin to the prompt
  file. Historical Hermes used ``stdin=None`` (no pipe). This seam cannot
  suppress that attachment; Hermes still receives the prompt as argv.
- Stream capture is unstructured byte/text log, not a JSONL event schema.
- There is no ``last-message.txt`` path on this seam; final output is the
  stripped tail of the captured log (historical fallback when that file
  was empty).
- ``model`` and ``network`` flags are ignored — no recovered Hermes flags
  for either.
- No provider auth check (historical readiness was executable discovery
  only).
- Discovery uses fixed host candidates via ``resolve_fixed``, not
  historical ``shutil.which("hermes")``.
- The prompt is exposed as an argv element (process inspection
  confidentiality limit); the historical proxy redacted it for display
  only.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    prepare_state_root, prepare_tool_environment, resolve_fixed,
)
from .credentials import shaped_environment_keys

_CANDIDATES = (
    Path("~/.local/bin/hermes"),
    Path("/usr/local/bin/hermes"),
    Path("/opt/homebrew/bin/hermes"),
)

_FINAL_MESSAGE_CAP = 4000

# Hermes reads config.yaml (and its ``mcp_servers``), ``.env`` and the sticky
# ``active_profile`` from HERMES_HOME, defaulting to ~/.hermes; profiles are
# homes under ``profiles/``. Variables naming a Hermes home, profile or config
# are selectors: inherited ones are dropped, and the run pins home and config.
_NATIVE_HOME = Path("~/.hermes")
_SELECTOR = re.compile(r"HERMES_\w*(?:HOME|PROFILE|CONFIG)")
_DOTENV_SELECTOR = re.compile(
    r"^[ \t]*(?:export[ \t]+)?['\"]?(?:HERMES_\w*|HOME|XDG_CONFIG_HOME)\b",
    re.MULTILINE)
_ISOLATED_CONFIG = {"mcp_servers": {}}
# OAuth state remains linked; dotenv is validated and snapshotted before use.
_CREDENTIAL_FILES = (".env", "auth.json")


def _isolation_error(detail: str) -> AdapterError:
    return AdapterError("hermes.mcp_isolation", detail)


def isolated_hermes_home(context: RunContext) -> Path:
    """Create the run-local HERMES_HOME whose config names no MCP servers.

    The home lives in the run's state root, outside ~/.hermes and the
    worktree. HOME and HERMES_CONFIG are also pinned at launch; profile
    selectors are removed. The repository remains the working directory,
    so selector-bearing dotenv files there or in its ancestors are refused.
    ``config.yaml`` is JSON (valid YAML), read back before launch. Provider
    dotenv values are snapshotted, and auth.json is linked from ~/.hermes.
    Every failure raises before launch without changing source configuration.
    """
    native = _NATIVE_HOME.expanduser()
    try:
        home = Path(prepare_state_root(context)) / "hermes-home"
        config = home / "config.yaml"
        if home.is_symlink():
            raise _isolation_error("run-local home is a symlink")
        home.mkdir(mode=0o700, exist_ok=True)
        resolved = home.resolve()
        for outside in (native, context.worktree):
            if resolved.is_relative_to(outside.resolve()):
                raise _isolation_error(f"run-local home is inside {outside}")
        # Preserve the worktree cwd, but never allow its dotenv search to
        # reintroduce a home/config/profile selector after environment cleanup.
        for directory in (context.worktree.resolve(), *context.worktree.resolve().parents):
            dotenv = directory / ".env"
            if dotenv.exists() and _DOTENV_SELECTOR.search(dotenv.read_text(encoding="utf-8")):
                raise _isolation_error(f"{dotenv} assigns a configuration selector")
        for name in ("profiles", "active_profile", ".hermes"):
            entry = home / name
            if entry.exists() or entry.is_symlink():
                if entry.is_dir() and not entry.is_symlink():
                    raise _isolation_error(f"unexpected run-local {name} directory")
                entry.unlink()
        # Native-home fallback resolves to the same empty config even if a
        # loader consults HOME instead of HERMES_HOME.
        (home / ".hermes").symlink_to(home.resolve(), target_is_directory=True)
        # Unlink entries, never their targets, so a planted link cannot redirect.
        for name in ("config.yaml", "active_profile", *_CREDENTIAL_FILES):
            (home / name).unlink(missing_ok=True)
        with config.open("x", encoding="utf-8") as handle:
            json.dump(_ISOLATED_CONFIG, handle)
        for name in _CREDENTIAL_FILES:
            source = native / name
            if not source.is_file():
                continue
            if name == ".env":
                content = source.read_text(encoding="utf-8")
                if _DOTENV_SELECTOR.search(content):
                    raise _isolation_error(f"{source} assigns a configuration selector")
                (home / name).write_text(content, encoding="utf-8")
                (home / name).chmod(0o600)
            else:
                (home / name).symlink_to(source)
        loaded = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _isolation_error(str(exc)) from exc
    if config.is_symlink() or loaded != _ISOLATED_CONFIG:
        raise _isolation_error("run-local config does not load with no MCP servers")
    return home


class HermesAdapter:
    engine_id = "hermes"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    needs_write_sandbox = True
    sandbox_extra_writable = (Path("~/.hermes").expanduser(),)

    def __init__(self, *, executable: Path | None = None,
                 model: str | None = None) -> None:
        self._executable = executable
        self._default_model = model

    def effective_model(self, model: str | None) -> str | None:
        return model or self._default_model

    def resolve_executable(self) -> Path:
        if self._executable is not None:
            return self._executable.expanduser().resolve()
        return resolve_fixed(_CANDIDATES, name="hermes")

    def build_argv(
        self, *, worktree: Path, model: str | None = None, network: bool = False,
        prompt_path: Path | None = None,
    ) -> list[str]:
        # model/network intentionally ignored — no recovered Hermes flags.
        del worktree, model, network
        prompt_text = ""
        if prompt_path is not None and prompt_path.is_file():
            prompt_text = prompt_path.read_text(encoding="utf-8")
        return [
            self.resolve_executable().as_posix(),
            "--oneshot",
            prompt_text,
        ]

    def environment(self) -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("NO_COLOR", "1")
        return env

    @staticmethod
    def credential_environment_keys(
        environment: Mapping[str, str],
    ) -> tuple[str, ...]:
        return shaped_environment_keys(environment)

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Build the write-contained launch through the shared cleaner, with
        the run-local Hermes home as the only configuration selector."""
        argv = self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path,
        )
        home = isolated_hermes_home(context)
        argv = apply_write_sandbox(argv, adapter=self, context=context)
        environment = {key: value for key, value in self.environment().items()
                       if not _SELECTOR.match(key)}
        environment.update(HOME=home.as_posix(), HERMES_HOME=home.as_posix(),
                           HERMES_CONFIG=(home / "config.yaml").as_posix(),
                           XDG_CONFIG_HOME=home.as_posix(), PWD=context.worktree.resolve().as_posix())
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.update(prepare_tool_environment(context, tool_path=environment["PATH"]))
        return PreparedRun(
            argv=tuple(argv),
            environment=MappingProxyType(environment),
            setup_artifacts=("state-root",),
            stdin_mode="prompt",
        )

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        """Unstructured log capture — no JSON event schema.

        ``final_message`` is the stripped text tail (capped) when nonempty.
        ``event_count`` is the count of nonempty lines. session_id / tokens /
        cost stay unset; no invented error taxonomy beyond empty vs nonempty.
        """
        summary = StreamSummary()
        lines = stdout_text.splitlines()
        summary.event_count = sum(1 for line in lines if line.strip())
        stripped = stdout_text.strip()
        if stripped:
            summary.final_message = stripped[-_FINAL_MESSAGE_CAP:]
        return summary
