# vendored: agent-os agent_os/codex_adapter.py (argv/isolation contract) and
# local_process.resolve_codex_executable (fixed host policy) — the adapter
# class ceremony (artifact readers, digest bindings, capability schemas) is
# replaced by the slim EngineAdapter seam.
"""Codex CLI engine adapter."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
import re
from types import MappingProxyType

from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    executor_cell, prepare_tool_environment, resolve_fixed,
)
from . import sandbox
from .egress import NO_PROXY_VARIABLES, PROXY_VARIABLES


class LocalCodexTools:
    """Local mission approval policy and native run authority before spawn."""

    def __init__(self, graph, state_root, mission_id, run_id, adapter):
        from .. import policy
        self.mode = policy.get_enum("codex.tool_interrupt_mode")
        self.graph, self.state_root = graph, Path(state_root)
        self.mission_id, self.run_id, self.adapter = mission_id, run_id, adapter
        self.runtime_name = "codex-local"
        self.launch = None

    def prepare(self, context):
        if self.mode != "enforce":
            return self.adapter.prepare_run(context)
        self.launch = self.adapter.app_server_launch(
            worktree=context.worktree, run_id=self.run_id, model=context.model,
            effort=context.effort, network=context.network, approval_policy="on-request",
            host_contained=executor_cell(self.adapter, context) is not None
            or context.inherited_write_containment is True)
        return self.adapter.prepare_app_server_run(context, self.launch)

    def run_fields(self):
        if self.mode == "off":
            return {}
        fields = {"codex_tool_interrupt_mode": self.mode}
        if self.mode == "enforce":
            fields.update(codex_permission_run_id=self.run_id,
                          codex_runtime_name=self.runtime_name)
        return fields

    def launch_options(self, payload):
        """Commit a unique run binding and verify it using the detached native opener."""
        if self.mode != "enforce":
            return {}
        from ..ids import content_digest
        from .codex_process import CodexProcessAuthority, CodexProcessError, _storage_authority
        from .claude_process import _open_authority_storage
        try:
            graph = self.graph
            storage = _storage_authority(self.state_root)
            expected_scope = dict(workspace=graph.scope.workspace, principal=graph.scope.principal,
                                  project=graph.project, host=graph.runtime_config["host"])
            if (not isinstance(self.launch, CodexAppServerLaunch)
                    or self.launch.run_id != self.run_id
                    or any(storage[key] != str(value) for key, value in expected_scope.items())
                    or payload.get("engine") != "codex"
                    or payload.get("run_dir") != str((self.state_root / "runs" / self.run_id).resolve())
                    or any(payload.get(key) != value for key, value in self.run_fields().items())
                    or graph.database.transaction_active):
                raise ValueError("authority mismatch")
            mission = graph.require(self.mission_id)
            if mission.type != "Mission":
                raise ValueError("mission mismatch")
            native = _open_authority_storage(storage)
            try:
                # Prove storage availability and database identity before recording intent.
                self._verify_native_node(native, mission)
                binding_id = f"codex-run:{self.run_id}"
                with graph.transaction() as tx:
                    if tx.get(self.run_id) is not None or tx.get(binding_id) is not None:
                        raise ValueError("run already bound")
                    binding = tx.put_node("Event", {
                        "kind": "codex.run.bound", "run": self.run_id,
                        "runtime_name": self.runtime_name, "run_payload": payload,
                        "launch_argv_digest": content_digest(self.launch.argv),
                    }, {"creator": "agentos", "mission": self.mission_id}, node_id=binding_id)
                    tx.put_edge(self.mission_id, binding.id, "produced")
                self._verify_native_node(native, binding)
            finally:
                native.close()
        except Exception:
            # Storage configuration and credentials must never escape in errors.
            raise CodexProcessError("codex.process.authority_unavailable_or_mismatched") from None
        return {"codex_launch": self.launch,
                "codex_authority": CodexProcessAuthority(self.run_id, self.runtime_name, self.state_root)}

    @staticmethod
    def _verify_native_node(native, expected):
        actual = native.require(expected.id)
        if (actual.type, actual.digest, dict(actual.provenance)) != (
                expected.type, expected.digest, dict(expected.provenance)):
            raise ValueError("native binding mismatch")


SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Repo-config / approval-profile isolation tokens always present in build_argv
# (independent of network and ephemeral). Verified against codex-cli 0.153.4
# `codex exec --help` (2026-08-06): --ignore-user-config, --ignore-rules,
# --strict-config; approval_policy via -c override.
CODEX_REPO_CONFIG_ISOLATION = (
    "--ignore-user-config",
    "--ignore-rules",
    "--strict-config",
    "-c", 'approval_policy="never"',
)

_CANDIDATES = (
    Path("~/.codex/packages/standalone/current/bin/codex"),
    Path("~/.local/bin/codex"),
    Path("/usr/local/bin/codex"),
    Path("/opt/homebrew/bin/codex"),
)


def _numeric(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _token_total(*usage_shapes: object) -> int | None:
    """Read an authoritative total, or derive one from input and output."""
    usages = [usage for usage in usage_shapes if isinstance(usage, dict)]
    for usage in usages:
        total = usage.get("total_tokens")
        if isinstance(total, int) and not isinstance(total, bool):
            return total
    for usage in usages:
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if (isinstance(input_tokens, int) and not isinstance(input_tokens, bool)
                and isinstance(output_tokens, int) and not isinstance(output_tokens, bool)):
            return input_tokens + output_tokens
    return None


CODEX_EFFORTS = frozenset({"low", "medium", "high"})
CODEX_EXECUTION_MODES = frozenset({"fresh", "resumed"})
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_RESUME_REJECTION_MARKERS = (
    "failed to resume", "resume rejected", "session not found",
    # A CLI parse error on the resume argv is a resume-lane failure, not a
    # mission failure: fall back to fresh (the first production resume died
    # on `unexpected argument '--sandbox'` instead of falling back).
    "unexpected argument", "unrecognized subcommand",
    "unknown session", "invalid session", "conversation not found",
    "thread not found", "no rollout found",
)


# What a codex shell tool may inherit inside the executor egress cell: the
# proxy the supervisor handed the codex process, and nothing else beyond the
# fixed PATH. Without these the outer profile blocks a tool's direct sockets
# while the shell policy strips its only route through the proxy.
CELL_SHELL_ENVIRONMENT = (*PROXY_VARIABLES, *NO_PROXY_VARIABLES)


@dataclass(frozen=True)
class CodexAppServerLaunch:
    """Immutable command binding, validated again before preparation writes files.

    run_id is the run directory's basename, as in the local runner. This is
    a fresh-thread launch only; it conveys no process or approval authority.
    """

    argv: tuple[str, ...]
    worktree: Path
    run_id: str
    model: str | None
    effort: str | None
    network: bool
    approval_policy: str
    host_contained: bool


def codex_isolation_argv(
    *, sandbox: str, network: bool, ephemeral: bool = True,
    shell_environment: tuple[str, ...] = (),
    approval_policy: str = "never",
) -> tuple[str, ...]:
    """The ambient-free runtime contract (proven flag set from the old spine).

    ``shell_environment`` names variables shell tools may inherit from the
    codex process on top of the fixed set; empty keeps inherit=none.
    """
    if shell_environment:
        names = ("PATH", "PYTHONDONTWRITEBYTECODE", *shell_environment)
        inherit = (
            "-c", 'shell_environment_policy.inherit="all"',
            "-c", "shell_environment_policy.include_only=["
                  + ",".join(f'"{name}"' for name in names) + "]",
        )
    else:
        inherit = ("-c", "shell_environment_policy.inherit=none")
    return (
        "--ignore-user-config",
        "--ignore-rules",
        "--strict-config",
        *(("--ephemeral",) if ephemeral else ()),
        "--sandbox", sandbox,
        "-c", f'approval_policy="{approval_policy}"',
        "-c", "allow_login_shell=false",
        "-c", f"sandbox_workspace_write.network_access={'true' if network else 'false'}",
        *inherit,
        "-c", (
            "shell_environment_policy.set="
            f'{{PATH="{SAFE_TOOL_PATH}",PYTHONDONTWRITEBYTECODE="1"}}'
        ),
        # codex renamed the on-value: enabled -> live (unknown-variant error
        # killed every network:true mission until 2026-07-18)
        "-c", f'web_search="{"live" if network else "disabled"}"',
        "-c", "features.hooks=false",
        "-c", "features.apps=false",
        "-c", "features.multi_agent=false",
    )


class CodexAdapter:
    engine_id = "codex"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "egress-contained"
    # Optional capability seam, same shape as needs_write_sandbox: only
    # adapters that declare it receive the mission's effort in build_argv,
    # so the other engines keep their existing signatures.
    accepts_effort = True
    accepts_resume = True
    provider_id = "openai"
    setup_artifacts = ("codex-home",)
    # Under the executor egress cell codex runs inside the Agent OS profile
    # with its own sandbox off, so the profile must also admit the token
    # refresh codex writes through its auth.json symlink.
    sandbox_extra_writable = (Path("~/.codex").expanduser(),)
    # Probed 2026-09-07: the ChatGPT-subscription backend (websocket over
    # CONNECT), the API-key endpoint, and the OAuth refresh host.
    egress_hosts = ("chatgpt.com:443", "api.openai.com:443", "auth.openai.com:443")

    def __init__(self, *, executable: Path | None = None, model: str | None = None) -> None:
        self._executable = executable
        self._default_model = model

    def resolve_executable(self) -> Path:
        if self._executable is not None:
            return self._executable.expanduser().resolve()
        return resolve_fixed(_CANDIDATES, name="codex")

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        """First-party repo-config isolation always applied by build_argv."""
        return CODEX_REPO_CONFIG_ISOLATION, None

    def build_argv(
        self, *, worktree: Path, model: str | None = None, network: bool = False,
        prompt_path: Path | None = None,  # codex reads stdin; unused
        effort: str | None = None,
        execution_mode: str | None = None,
        session_id: str | None = None,
        host_contained: bool = False,
    ) -> list[str]:
        if execution_mode not in CODEX_EXECUTION_MODES | {None}:
            raise ValueError("codex.execution_mode_invalid")
        if execution_mode == "resumed" and not self.valid_session_id(session_id):
            raise ValueError("codex.session_id_invalid")
        trust_key = (
            f"projects={{{json.dumps(worktree.as_posix())}={{trust_level=\"untrusted\"}}}}"
        )
        # `codex exec resume` rejects exec-level flags placed after the
        # subcommand token (`--sandbox` errored on the first production
        # resume). clap accepts parent flags BEFORE the subcommand, so the
        # isolation contract goes first and `resume <id>` comes last.
        argv = [
            self.resolve_executable().as_posix(),
            "exec",
            # Inside the executor egress cell the Agent OS Seatbelt profile is
            # the boundary for writes and sockets alike; codex's own nested
            # sandbox is switched off so the two never fight.
            *codex_isolation_argv(
                sandbox="danger-full-access" if host_contained else "workspace-write",
                network=network, ephemeral=execution_mode is None,
                shell_environment=CELL_SHELL_ENVIRONMENT if host_contained else ()),
            "-c", trust_key,
            "--json",
            *(["resume", str(session_id)] if execution_mode == "resumed" else []),
        ]
        # Direct adapter callers retain the historical stateless behavior.
        # MissionService always supplies an explicit mode and a scoped
        # CODEX_HOME, which is the only persistent executor lane.
        chosen = model or self._default_model
        if chosen:
            argv.extend(["--model", chosen])
        # The digest-bound execution_effort was recorded but never reached the
        # engine, so every codex run used the provider default regardless of
        # what the approval bound. An unrecognized value is dropped rather
        # than passed: --strict-config turns an unknown variant into a dead
        # turn (the web_search=enabled lesson).
        if effort in CODEX_EFFORTS:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        argv.append("-")  # prompt on stdin
        return argv

    def environment(self) -> dict[str, str]:
        return {"PATH": SAFE_TOOL_PATH}

    def app_server_launch(
        self, *, worktree: Path, run_id: str, model: str | None = None,
        effort: str | None = None, network: bool = False,
        approval_policy: str = "on-request", host_contained: bool = False,
    ) -> CodexAppServerLaunch:
        """Build an isolated stdio app-server command without creating artifacts."""
        if approval_policy not in ("on-request", "untrusted"):
            raise AdapterError("codex.app_server.approval_policy_unsupported")
        if (not isinstance(run_id, str) or not run_id or run_id in (".", "..")
                or Path(run_id).name != run_id or not run_id.isprintable()
                or any(char.isspace() for char in run_id)):
            raise AdapterError("codex.app_server.run_id_invalid")
        isolation = list(codex_isolation_argv(
            sandbox="danger-full-access" if host_contained else "workspace-write",
            network=network, ephemeral=False, approval_policy=approval_policy,
            shell_environment=CELL_SHELL_ENVIRONMENT if host_contained else ()))
        # app-server takes the sandbox and model through config, rather than
        # exec's subcommand-specific --sandbox / --model flags.
        at = isolation.index("--sandbox")
        isolation[at:at + 2] = ["-c", f'sandbox_mode="{isolation[at + 1]}"']
        argv = [self.resolve_executable().as_posix(), *isolation,
                "-c", f"projects={{{json.dumps(worktree.as_posix())}={{trust_level=\"untrusted\"}}}}"]
        chosen = self.effective_model(model)
        if chosen:
            argv.extend(["-c", "model=" + json.dumps(chosen)])
        if effort in CODEX_EFFORTS:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        argv.append("app-server")
        return CodexAppServerLaunch(
            tuple(argv), worktree, run_id, model, effort, network,
            approval_policy, host_contained)

    def prepare_app_server_run(
        self, context: RunContext, launch: CodexAppServerLaunch,
    ) -> PreparedRun:
        """Refuse a missing, changed or stale binding before any setup side effects."""
        if not isinstance(context, RunContext):
            raise AdapterError("codex.app_server.context_invalid")
        if not isinstance(launch, CodexAppServerLaunch):
            raise AdapterError("codex.app_server.launch_missing")
        if context.execution_mode not in (None, "fresh") or context.session_id is not None:
            raise AdapterError("codex.app_server.resume_unsupported")
        cell = executor_cell(self, context)
        expected = self.app_server_launch(
            worktree=context.worktree, run_id=context.run_dir.name, model=context.model,
            effort=context.effort, network=context.network,
            approval_policy=launch.approval_policy,
            host_contained=cell is not None or context.inherited_write_containment is True)
        # Exact equality also refuses every extra override / approval bypass,
        # including alternate spellings and split config arguments.
        if launch != expected:
            raise AdapterError("codex.app_server.launch_mismatch")
        return self._prepare(context, list(expected.argv), cell=cell, app_server=True)

    def environment_for_execution(
        self, *, session_home: Path, ambient_home: Path | None = None,
    ) -> dict[str, str]:
        """Prepare one isolated Codex home without copying credentials.

        The only ambient bridge is a symlink to Codex's provider-auth file.
        Configuration, rules, history, memories, and prior sessions are never
        linked or copied, and the command independently ignores user config.
        """
        session_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(session_home, 0o700)
        source = (ambient_home or (Path.home() / ".codex")) / "auth.json"
        target = session_home / "auth.json"
        if source.is_file() and not target.exists():
            target.symlink_to(source)
        return {"PATH": SAFE_TOOL_PATH, "CODEX_HOME": session_home.as_posix()}

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Assemble argv/environment from an already-decided execution mode.

        The fresh-vs-resume POLICY (service.py's _codex_execution_plan) is
        out of scope: this method only ever consumes what it is handed. A
        resumed context with a missing or malformed session_id/session_home
        is rejected here, deterministically, instead of reaching the CLI and
        surfacing only as a late parse failure (the `--sandbox` lesson
        recorded in _RESUME_REJECTION_MARKERS above).
        """
        if context.execution_mode == "resumed":
            if not self.valid_session_id(context.session_id):
                raise AdapterError(
                    "codex.session_id_invalid", str(context.session_id))
            if not isinstance(context.codex_session_home, Path):
                raise AdapterError(
                    "codex.session_home_invalid", str(context.codex_session_home))
        cell = executor_cell(self, context)
        argv = self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path,
            effort=context.effort, execution_mode=context.execution_mode,
            session_id=context.session_id,
            host_contained=cell is not None or context.inherited_write_containment is True,
        )
        return self._prepare(context, argv, cell=cell)

    def _prepare(self, context: RunContext, argv: list[str], *, cell,
                 app_server: bool = False) -> PreparedRun:
        session_home = context.codex_session_home or (context.run_dir / "codex-home")
        # Persistent homes may carry MCP configuration from an earlier turn.
        # Unlink the entry itself so a symlink's target is never touched.
        config = session_home / "config.toml"
        try:
            config.unlink(missing_ok=True)
        except (IsADirectoryError, PermissionError) as exc:
            # Linux raises IsADirectoryError for a directory; macOS raises EPERM.
            if not config.is_dir():
                raise
            raise AdapterError(
                "codex.session_config_directory", "config.toml is a directory") from exc
        if cell is not None:
            # A resumed run's session home lives under the previous run
            # directory; the profile must let codex keep writing it.
            argv = apply_write_sandbox(
                argv, adapter=self, context=context, extra_writable=(session_home,))
        environment = dict(self.environment_for_execution(session_home=session_home))
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        # Codex and its shell tools reach git through the guard, so a nested
        # repository's config runs no fsmonitor, hook or filter (RR-021).
        guard = sandbox.write_git_guard(context.run_dir / "git-guard")
        git_environment = {"PATH": f"{guard.as_posix()}:{SAFE_TOOL_PATH}",
                           **sandbox.git_config_environment()}
        environment.update(git_environment)
        tools_environment = prepare_tool_environment(context, tool_path=environment["PATH"])
        environment.update(tools_environment)
        from .executor import environment as package_environment
        shell_environment = package_environment(context.run_dir / 'state-root' / 'dependencies')
        # Shell tools use an explicit environment; carry the scratch root
        # through it in both fresh and resumed runs. Parent flags must precede
        # the resume subcommand, including the native sandbox's run-dir grant.
        at = (argv.index("app-server") if app_server else
              argv.index("resume") if context.execution_mode == "resumed" else len(argv) - 1)
        # app-server uses config for exec's --add-dir option too.
        grants = (["-c", "sandbox_workspace_write.writable_roots="
                   + json.dumps([context.run_dir.as_posix()])] if app_server else
                  ["--add-dir", context.run_dir.as_posix()])
        argv[at:at] = [
            *grants,
            *[value for key, setting in {**tools_environment, **shell_environment,
                'HOME': str(context.run_dir / 'state-root' / 'dependencies' / 'home'),
                **git_environment}.items()
              for value in ('-c', 'shell_environment_policy.set.' + key + '=' + json.dumps(setting))],
        ]
        return PreparedRun(
            argv=tuple(argv),
            environment=MappingProxyType(environment),
            stdin_mode="devnull" if app_server else "prompt",
            setup_artifacts=(*self.setup_artifacts, "state-root", "git-guard"),
            effective_execution_effort=self.effective_effort(context.effort),
        )

    def effective_model(self, model: str | None) -> str | None:
        return model or self._default_model

    @staticmethod
    def effective_effort(effort: str | None) -> str | None:
        return effort if effort in CODEX_EFFORTS else None

    @staticmethod
    def valid_session_id(value: object) -> bool:
        return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None

    def validate_session_material(
        self, session_home: Path, session_id: str,
    ) -> tuple[str | None, str | None]:
        """Return (stable failure, relative rollout path), never file content."""
        if not self.valid_session_id(session_id):
            return "session_id_malformed", None
        sessions = session_home / "sessions"
        if sessions.is_symlink():
            return "session_path_escaped", None
        try:
            home = session_home.resolve(strict=True)
            sessions_resolved = sessions.resolve(strict=True)
            sessions_resolved.relative_to(home)
        except (OSError, RuntimeError, ValueError):
            return "session_material_missing", None
        matches: list[Path] = []
        try:
            for index, candidate in enumerate(sessions.rglob("*")):
                if index >= 10_000:
                    return "session_material_malformed", None
                if candidate.is_symlink():
                    return "session_path_escaped", None
                if (not candidate.is_file() or candidate.suffix != ".jsonl"
                        or not candidate.stem.endswith(session_id)):
                    continue
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(sessions_resolved)
                size = candidate.stat().st_size
                if not 0 < size <= 256 * 1024 * 1024:
                    return "session_material_malformed", None
                with candidate.open("r", encoding="utf-8") as source:
                    first_line = source.readline(1024 * 1024)
                if (not first_line.endswith("\n") and size > len(
                        first_line.encode("utf-8"))):
                    return "session_material_malformed", None
                if not isinstance(json.loads(first_line), dict):
                    return "session_material_malformed", None
                matches.append(candidate)
        except json.JSONDecodeError:
            return "session_material_malformed", None
        except (OSError, RuntimeError, UnicodeError, ValueError):
            return "session_path_escaped", None
        if len(matches) != 1:
            return ("session_material_missing" if not matches
                    else "session_material_malformed"), None
        return None, matches[0].relative_to(home).as_posix()

    @staticmethod
    def resume_rejected(stdout_text: str, stderr_text: str) -> bool:
        bounded = (stdout_text[-4000:] + "\n" + stderr_text[-4000:]).casefold()
        return any(marker in bounded for marker in _RESUME_REJECTION_MARKERS)

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        """Tolerant JSONL scan of `codex exec --json` output."""
        summary = StreamSummary()
        summary.corrective_turns = 0
        last_message: str | None = None
        for line in stdout_text.splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            summary.event_count += 1
            kind = event.get("type") or (event.get("msg") or {}).get("type") or ""
            body = event.get("msg") if isinstance(event.get("msg"), dict) else event
            if kind in ("session.created", "session_configured", "thread.started"):
                summary.session_id = (
                    body.get("session_id") or event.get("session_id")
                    or body.get("thread_id") or event.get("thread_id")
                    or summary.session_id
                )
            if kind in ("agent_message",):
                text = body.get("message") or body.get("text")
                if isinstance(text, str):
                    last_message = text
            if kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") in ("agent_message", "assistant_message"):
                    text = item.get("text") or item.get("message")
                    if isinstance(text, str):
                        last_message = text
            if kind in ("token_count", "turn.completed"):
                info = body.get("info") if isinstance(body.get("info"), dict) else None
                total = _token_total(
                    info.get("total_token_usage") if info else None,
                    info.get("token_usage") if info else None,
                    body.get("usage"), event.get("usage"),
                )
                if total is not None:
                    summary.tokens = total
                usage_shapes = [shape for shape in (
                    info.get("total_token_usage") if info else None,
                    info.get("token_usage") if info else None,
                    body.get("usage"), event.get("usage"),
                ) if isinstance(shape, dict)]
                for field in ("input_tokens", "cached_input_tokens",
                              "output_tokens", "reasoning_output_tokens"):
                    values = [shape.get(field) for shape in usage_shapes]
                    observed = next((value for value in values
                                     if isinstance(value, int)
                                     and not isinstance(value, bool)
                                     and value >= 0), None)
                    if observed is not None:
                        setattr(summary, field, observed)
                monetary_shapes = (body, event, body.get("usage"),
                                   event.get("usage"), info)
                for monetary in monetary_shapes:
                    if not isinstance(monetary, dict):
                        continue
                    for key in ("total_cost_usd", "cost_usd"):
                        value = monetary.get(key)
                        if _numeric(value):
                            summary.cost_usd = float(value)
                            break
                    else:
                        continue
                    break
            if kind in ("error", "stream_error", "turn.failed"):
                message = body.get("message") or body.get("error") or kind
                summary.errors.append(str(message)[:500])
            if kind in ("turn.completed", "turn.failed"):
                summary.corrective_turns = (summary.corrective_turns or 0) + 1
            if kind in ("context.compacted", "context_compacted", "compaction"):
                summary.compactions = (summary.compactions or 0) + 1
            if kind == "fixture.result" and type(event.get("correctness")) is bool:
                summary.correctness = event["correctness"]
        summary.final_message = last_message
        return summary
