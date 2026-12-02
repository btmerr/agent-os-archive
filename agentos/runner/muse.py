"""Meta Muse Code CLI execution adapter (`muse exec` headless runs).

Containment rationale (pinned 2026-08-06): muse verifies its own macOS
Seatbelt for shell commands, so the inner sandbox + approval must be
disabled via ``--disable-sandbox`` and ``--disable-approval``. Containment
relies on the harness's outer Seatbelt + worktree bounds (verified
empirically: ``muse exec`` exits 0 under an outer sandbox-exec profile with
these flags). ``--no-session-log`` keeps runs hermetic (no writes to XDG
data dirs). Personal settings/skills isolation is via
``XDG_CONFIG_HOME=<state-root>/muse-home`` so engine runs do not load the
owner's ``~/.config/muse`` settings, personal skills, or observer agents.

Default model is ``muse-wonder-contributor`` (owner ruling 2026-10-12: Agent
OS uses Muse Wonder at the contributor data-use tier and Muse joins the engine
rotation). Under the 2026-08-28 owner ruling, Agent OS pipeline prompts and
outputs may be used by Meta for product improvement. Explicit per-run model
overrides remain available; ``MUSE_FALLBACK_MODEL`` (``muse-spark-1.3-contributor``)
is the documented override while the Meta account lacks Wonder access (a
Wonder run then fails with "model `muse-wonder` does not exist or you lack
access", which the engine canary reports as an authentication failure).

Exit-code semantics (Muse Code ``muse exec``, observed 0.1.0):

- ``0`` — turn completed. Does **not** imply mission correctness; harness
  verification decides that.
- ``1`` — failed/cancelled (including ``--max-model-steps``).
- ``2`` — usage error.
- ``130`` / ``143`` — signals (SIGINT / SIGTERM).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import MappingProxyType

from ..paths import state_root
from .usage import int_or_none as _int_or_none
from .usage import cache_read_tokens as _cache_read_tokens
from .usage import usage_totals as _usage_totals
from .adapter import (
    PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    default_isolation_flags, prepare_tool_environment, resolve_fixed,
)

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Contributor data-use tier, approved for Agent OS pipeline runs on 2026-08-28;
# Muse Wonder at that tier is the default by owner ruling 2026-10-12.
MUSE_DEFAULT_MODEL = "muse-wonder-contributor"
# Explicit override while the account lacks Wonder access (never applied
# automatically: a missing-access run fails, and the owner picks this model).
MUSE_FALLBACK_MODEL = "muse-spark-1.3-contributor"

# Always applied by build_argv: disable muse's nested sandbox/approval so the
# harness outer Seatbelt owns containment; keep session logs off for hermetic
# runs. See module docstring for the 2026-08-06 empirical note.
MUSE_CONTAINMENT_ARGV = (
    "--no-session-log",
    "--disable-approval",
    "--disable-sandbox",
)

_CANDIDATES = (
    Path("~/.local/bin/muse"),
    Path("/opt/homebrew/bin/muse"),
    Path("/usr/local/bin/muse"),
)

_FINAL_MESSAGE_CAP = 4000

# Stable, non-empty run.usage reasons for unparseable Muse token usage: no
# usage-bearing payload ever appeared in the stream, versus one appeared but
# carried no numeric field this parser recognizes.
MUSE_USAGE_ABSENT = "muse_usage_absent"
MUSE_USAGE_UNPARSEABLE = "muse_usage_fields_unparseable"


class MuseAdapter:
    engine_id = "muse"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    # Prompt via --prompt-file; TUI-first CLIs cancel on stdin EOF.
    stdin_mode = "devnull"
    # Outer harness Seatbelt is the write boundary (inner muse sandbox is off).
    needs_write_sandbox = True
    # From the CLI binary's embedded endpoints (no live probe: the muse
    # home carried no credentials on 2026-09-07).
    egress_hosts = ("api.meta.ai:443", "auth.meta.com:443")

    def __init__(
        self,
        *,
        executable: Path | None = None,
        model: str | None = None,
        state_root_path: Path | None = None,
    ) -> None:
        self._executable = executable
        self._default_model = model or MUSE_DEFAULT_MODEL
        self._state_root = Path(state_root_path) if state_root_path else None
        # Lock files under the hermetic XDG home need a sandbox write allowance.
        self.sandbox_extra_writable = (self._muse_home(),)

    def _resolved_state_root(self) -> Path:
        return self._state_root if self._state_root is not None else state_root()

    def _muse_home(self) -> Path:
        return self._resolved_state_root() / "muse-home"

    def resolve_executable(self) -> Path:
        if self._executable is not None:
            return self._executable.expanduser().resolve()
        return resolve_fixed(_CANDIDATES, name="muse")

    def effective_model(self, model: str | None) -> str:
        """The model this run actually launches with: override, else default."""
        return model or self._default_model

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        # No first-party "ignore host repo config" flag (unlike Claude
        # --safe-mode). Personal-config isolation is XDG_CONFIG_HOME in
        # environment_for_run. The always-on containment argv lives in
        # build_argv (see MUSE_CONTAINMENT_ARGV + module docstring).
        return default_isolation_flags()

    def build_argv(
        self,
        *,
        worktree: Path,
        model: str | None = None,
        network: bool = False,
        prompt_path: Path | None = None,
    ) -> list[str]:
        # Process cwd is the worktree (supervisor sets cwd=worktree); muse
        # treats cwd as the workspace root. network is unused — no matching
        # muse exec flag is required by the approved contract.
        del worktree, network
        argv = [
            self.resolve_executable().as_posix(),
            "exec",
            "--json",
            *MUSE_CONTAINMENT_ARGV,
            "--model",
            model or self._default_model,
        ]
        if prompt_path is not None:
            argv.extend(["--prompt-file", prompt_path.as_posix()])
        return argv

    def environment(self) -> dict[str, str]:
        # Compatibility for direct adapter callers. Service uses environment_for_run.
        return {
            "PATH": SAFE_TOOL_PATH,
            "HOME": Path.home().as_posix(),
            "USER": os.environ.get("USER", ""),
        }

    def environment_for_run(self, *, run_dir: Path, network: bool) -> dict[str, str]:
        del run_dir, network
        env = self.environment()
        muse_home = self._bootstrap_muse_home()
        env["XDG_CONFIG_HOME"] = muse_home.as_posix()
        return env

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Build argv/environment, apply the write-sandbox wrap, and keep
        environment_for_run's _bootstrap_muse_home side effect."""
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
            setup_artifacts=("state-root",),
            stdin_mode=self.stdin_mode,
        )

    def _bootstrap_muse_home(self) -> Path:
        """Best-effort hermetic muse config under state-root/muse-home.

        Creates ``muse/settings.json`` with the pipeline's contributor-tier
        default model when absent. Symlinks the owner's ``auth.json`` (never
        copies the credential) so login works without personal settings.
        """
        muse_home = self._muse_home()
        muse_dir = muse_home / "muse"
        try:
            muse_dir.mkdir(parents=True, exist_ok=True)
            settings = muse_dir / "settings.json"
            if not settings.exists():
                settings.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "provider": "meta",
                            "model": MUSE_DEFAULT_MODEL,
                        },
                        separators=(",", ":"),
                    ),
                    encoding="utf-8",
                )
            engine_auth = muse_dir / "auth.json"
            owner_auth = Path("~/.config/muse/auth.json").expanduser()
            if not engine_auth.exists() and owner_auth.is_file():
                engine_auth.symlink_to(owner_auth)
        except OSError:
            pass
        return muse_home

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        """Parse muse JSONL events (one object per line; keys payload_type, payload).

        Non-JSON lines (``muse:`` banners) are skipped. ``final_message`` is
        the last ``run.terminal.*`` event's ``payload.text``. Errors collect
        ``task.lifecycle.failed`` ``payload.event.reason`` values and failed
        ``run.terminal.*`` reasons. ``session_id`` comes from ``stream.id``
        when ``stream.kind == "session"``. Token usage is summed from any
        payload ``usage`` dicts when present, preferring an input/output
        split when exposed (see ``_usage_totals``); otherwise ``tokens`` is
        None and ``usage_unparsed`` names why (absent vs unparseable).
        """
        summary = StreamSummary()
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
            if not isinstance(event, dict):
                continue
            summary.event_count += 1

            stream = event.get("stream")
            if isinstance(stream, dict) and stream.get("kind") == "session":
                session_id = stream.get("id")
                if isinstance(session_id, str):
                    summary.session_id = session_id

            payload_type = str(event.get("payload_type") or "")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                payload = {}

            if payload_type.startswith("run.terminal."):
                text = payload.get("text")
                if isinstance(text, str):
                    summary.final_message = text.strip()[-_FINAL_MESSAGE_CAP:]
                terminal = str(payload.get("terminal") or "")
                reason = payload.get("reason")
                if terminal == "failed" or payload_type.endswith(".failed"):
                    if isinstance(reason, str) and reason:
                        summary.errors.append(reason[:500])
                    elif reason is not None and not isinstance(reason, bool):
                        summary.errors.append(str(reason)[:500])

            if payload_type == "task.lifecycle.failed":
                nested = payload.get("event")
                reason = None
                if isinstance(nested, dict):
                    reason = nested.get("reason")
                if reason is None:
                    reason = payload.get("reason")
                if isinstance(reason, str) and reason:
                    summary.errors.append(reason[:500])
                elif reason is not None and not isinstance(reason, bool):
                    summary.errors.append(str(reason)[:500])

            usage = payload.get("usage")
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

        summary.tokens = tokens if observed_usage else None
        if not observed_usage:
            summary.usage_unparsed = (
                MUSE_USAGE_UNPARSEABLE if usage_event_seen else MUSE_USAGE_ABSENT)
        return summary
