"""Claude Code CLI engine adapter.

Isolation philosophy differs from codex deliberately: the worktree plus a
PATH-only environment is the containment, with tool policy narrowing what the
agent may do (auto-accepted edits, Bash allowed, web tools cut when the
mission's network posture is disabled). Do not over-engineer sandbox parity.

``ClaudePermissionBridge`` holds each ``can_use_tool`` control request as a
tool interrupt bound to the run, session, request id and exact tool input,
and answers it over an injected reply transport. ``permission_launch`` exposes
an opt-in JSONL launch and bound controller factory; ``prepare_permission_run``
wraps that exact launch in prepare_run's sandbox and environment. Process
ownership remains with the caller.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import stat
import time
from types import MappingProxyType
from uuid import UUID, uuid4

from .. import tool_interrupts
from ..ids import content_digest, utc_now
from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox, prepare_tool_environment, resolve_fixed,
)
from .engine_credentials import credential_path, read_credential, redact

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Verified against installed Claude Code 2.1.220 --help (2026-08-06):
#   --safe-mode  Start with all customizations (CLAUDE.md, skills, plugins,
#   hooks, MCP servers, custom commands and agents, ...) disabled. Sets
#   CLAUDE_CODE_SAFE_MODE=1. Admin-managed policy settings still apply.
CLAUDE_ISOLATION_ARGV = ("--safe-mode",)
# Installed Claude Code 2.1.280 --help; these are CLI levels, not Mission policy.
CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

_CANDIDATES = (
    Path("~/.local/bin/claude"),
    Path("/usr/local/bin/claude"),
    Path("/opt/homebrew/bin/claude"),
)

PERMISSION_OPERATION = "claude.permission.can_use_tool"
REPLY_EVENT = "claude.permission.reply"
_DENIED = ("rejected", "cancelled", "expired", "superseded")
# Tokens that would let Claude run tools without a per-call Agent OS answer.
_AUTO_APPROVAL_ARGV = frozenset({
    "acceptEdits", "bypassPermissions", "dontAsk", "--allowedTools", "--allowed-tools",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"})


@dataclass(frozen=True)
class ClaudePermissionLaunch:
    """Validated launch binding; argv and controller share one session identity.

    Obtain this from ClaudeAdapter.permission_launch, prepare it with
    ClaudeAdapter.prepare_permission_run, launch the prepared argv yourself,
    then attach caller-owned nonblocking byte streams with stream_controller.
    This object itself does not prepare an environment, sandbox or process.
    """

    argv: tuple[str, ...]
    run_id: str
    session_id: str

    def stream_controller(self, graph, *, reader, writer, output, **options):
        from .claude_transport import ClaudeStreamController
        return ClaudeStreamController(
            graph, run_id=self.run_id, session_id=self.session_id,
            reader=reader, writer=writer, output=output, **options)


class ClaudeAdapter:
    engine_id = "claude"
    accepts_effort = True
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    spawn_stagger_seconds = 3.0
    # acceptEdits + Bash makes tool policy a soft boundary; the harness wraps
    # this engine in an OS-enforced write sandbox (see runner/sandbox.py).
    needs_write_sandbox = True
    sandbox_extra_writable = (Path("~/.claude").expanduser(),)  # sessions/todos
    # Hosts the CLI reaches for its own operation (probed through a logging
    # proxy on 2026-09-07): the API, and the subscription OAuth endpoints.
    egress_hosts = ("api.anthropic.com:443", "platform.claude.com:443", "claude.ai:443")
    credential_environment_keys = ("CLAUDE_CODE_OAUTH_TOKEN",)

    def __init__(
        self, *, executable: Path | None = None, model: str | None = None,
        state_root_path: Path | None = None,
    ) -> None:
        self._executable = executable
        self._default_model = model
        self._state_root = Path(state_root_path) if state_root_path else None
        self._active_oauth_token: str | None = None

    def effective_model(self, model: str | None) -> str | None:
        return model or self._default_model

    def effective_effort(self, effort: str | None) -> str | None:
        if effort is not None and (
                not isinstance(effort, str) or effort not in CLAUDE_EFFORTS):
            raise AdapterError("claude.effort_invalid")
        return effort

    def resolve_executable(self) -> Path:
        if self._executable is not None:
            return self._executable.expanduser().resolve()
        return resolve_fixed(_CANDIDATES, name="claude")

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        """First-party repo-config isolation always applied by build_argv."""
        return CLAUDE_ISOLATION_ARGV, None

    def build_argv(
        self, *, worktree: Path, model: str | None = None, network: bool = False,
        prompt_path: Path | None = None,  # claude reads stdin; unused
        effort: str | None = None,
    ) -> list[str]:
        return self._build_argv(model=model, network=network, effort=effort,
                                permission_argv=("--permission-mode", "acceptEdits", "--allowedTools", "Bash"))

    def permission_launch(
        self, *, worktree: Path, run_id: str, session_id: str,
        model: str | None = None, network: bool = False, effort: str | None = None,
    ) -> ClaudePermissionLaunch:
        """Build a manual-permission JSONL launch without starting or writing streams.

        Run ids must be printable, nonempty strings without whitespace. Session
        ids must be canonical UUIDs as required by Claude's --session-id. No
        graph Run node is required; the supplied run id binds durable events.
        Existing prepare_run callers retain their original tool policy.
        """
        if (not isinstance(run_id, str) or not run_id or not run_id.isprintable()
                or any(char.isspace() for char in run_id)):
            raise AdapterError("claude.permission.run_id_invalid")
        try:
            if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
                raise ValueError("noncanonical UUID")
        except ValueError as exc:
            raise AdapterError("claude.permission.session_id_invalid") from exc
        argv = self._build_argv(model=model, network=network, effort=effort, permission_argv=(
            "--input-format", "stream-json", "--permission-prompt-tool", "stdio",
            "--permission-mode", "manual", "--session-id", session_id))
        return ClaudePermissionLaunch(tuple(argv), run_id, session_id)

    def _build_argv(self, *, model, network, effort, permission_argv) -> list[str]:
        effort = self.effective_effort(effort)
        # Isolation is unconditional: every call site inherits --safe-mode.
        argv = [
            self.resolve_executable().as_posix(),
            "-p",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--verbose",
            *CLAUDE_ISOLATION_ARGV,
            "--setting-sources", "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            *permission_argv,
        ]
        if not network:
            argv.extend(["--disallowedTools", "WebFetch,WebSearch"])
        chosen = model or self._default_model
        if chosen:
            argv.extend(["--model", chosen])
        if effort is not None:
            argv.extend(["--effort", effort])
        return argv

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Build argv/environment, applying the write-sandbox wrap and the
        OAuth-token environment injection that acceptEdits+Bash makes a hard
        requirement (see module docstring: tool policy is a soft boundary,
        the kernel-enforced Seatbelt wrap is the real one)."""
        return self._prepare(context, self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path,
            effort=context.effort,
        ))

    def prepare_permission_run(
        self, context: RunContext, launch: ClaudePermissionLaunch,
    ) -> PreparedRun:
        """Prepare a validated permission launch exactly as prepare_run prepares argv.

        The launch must equal what permission_launch builds for this context's
        model, effort and network posture (and its session id, when the
        context names one), so a missing, edited or mismatched launch fails
        before any sandbox profile, state root or process exists. The
        prepared argv keeps the sandbox wrap, environment cleaner, isolation
        flags, credentials and tool environment, and ends with launch.argv as
        run_claude_process requires. Tool approvals stay with the controller.
        """
        if not isinstance(context, RunContext):
            raise AdapterError("claude.permission.context_invalid")
        if not isinstance(launch, ClaudePermissionLaunch):
            raise AdapterError("claude.permission.launch_missing")
        if context.session_id is not None and context.session_id != launch.session_id:
            raise AdapterError("claude.permission.session_mismatch")
        expected = self.permission_launch(
            worktree=context.worktree, run_id=launch.run_id, session_id=launch.session_id,
            model=context.model, network=context.network, effort=context.effort)
        if launch != expected or not _AUTO_APPROVAL_ARGV.isdisjoint(launch.argv):
            raise AdapterError("claude.permission.launch_mismatch")
        prepared = self._prepare(context, list(launch.argv))
        if prepared.argv[-len(launch.argv):] != launch.argv:
            raise AdapterError("claude.permission.launch_not_suffix")
        return prepared

    def _prepare(self, context: RunContext, argv: list[str]) -> PreparedRun:
        argv = apply_write_sandbox(argv, adapter=self, context=context)
        environment = dict(self.environment())
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.update(prepare_tool_environment(context, tool_path=environment["PATH"]))
        return PreparedRun(
            argv=tuple(argv),
            environment=MappingProxyType(environment),
            setup_artifacts=("state-root",),
            stdin_mode="prompt",
            spawn_gap_seconds=self.spawn_stagger_seconds,
            effective_execution_effort=context.effort,
        )

    def environment(self) -> dict[str, str]:
        # claude needs HOME/USER to reach its keychain credentials; codex
        # resolves home via passwd and stays PATH-only.
        env = {"PATH": SAFE_TOOL_PATH, "HOME": Path.home().as_posix(),
               "USER": os.environ.get("USER", "")}
        token = self.oauth_token()
        self._active_oauth_token = token
        if token is not None:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        return env

    def oauth_token(self) -> str | None:
        """Read the optional owner-managed subscription credential safely.

        The state root's ``claude-oauth-token``; on a Fly worker, the run
        user's copy that the worker entrypoint stages from the app secret."""
        return read_credential(
            credential_path("claude-oauth-token", self._state_root),
            "claude OAuth credential")

    def redact_oauth_token(self, text: object) -> str:
        return redact(text, self._active_oauth_token)

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        """Tolerant JSONL scan of `claude -p --output-format stream-json`.

        A run event stream should close with a `result` record, but a
        backgrounded tool call (run_in_background) can leave a trailing
        `system`/`task_notification` record as the actual last line with no
        `result` ever emitted. final_message therefore also tracks the last
        text-bearing assistant message as a fallback so useful final prose
        survives that truncation; a later `result` event, when present, still
        wins.

        A run can also end mid-turn while depending on a still-running
        background task: the stream then trails off in a reap burst (some
        combination of `system`/`background_tasks_changed`, `system`/
        `task_updated` with the task's status turned `killed`, and `system`/
        `task_notification`) with no further content after it. That burst
        does not itself carry a final_message, but a `task_updated`
        (status=killed) frame appearing after the last content-bearing event
        sets background_task_killed_after_final so callers can distinguish a
        genuinely interrupted turn from harmless final-message formatting.

        Each `system`/`compact_boundary` event increments compactions; without
        one, compactions remains None.
        """
        summary = StreamSummary()
        last_content_index: int | None = None
        last_killed_task_index: int | None = None
        for line in stdout_text.splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            summary.event_count += 1
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                session = event.get("session_id")
                if isinstance(session, str):
                    summary.session_id = session
            elif kind == "system" and event.get("subtype") == "compact_boundary":
                summary.compactions = (summary.compactions or 0) + 1
            elif kind == "system" and event.get("subtype") == "task_updated":
                task = event.get("task")
                status = task.get("status") if isinstance(task, dict) else None
                if status == "killed":
                    last_killed_task_index = summary.event_count
            elif kind == "assistant":
                message = event.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list):
                    text = "".join(
                        block.get("text", "")
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "text"
                        and isinstance(block.get("text"), str)
                    )
                    if text:
                        summary.final_message = self.redact_oauth_token(text)
                        last_content_index = summary.event_count
            elif kind == "result":
                if isinstance(event.get("session_id"), str):
                    summary.session_id = event["session_id"]
                if isinstance(event.get("result"), str):
                    summary.final_message = self.redact_oauth_token(event["result"])
                    last_content_index = summary.event_count
                if isinstance(event.get("total_cost_usd"), (int, float)):
                    summary.cost_usd = float(event["total_cost_usd"])
                usage = event.get("usage")
                if isinstance(usage, dict):
                    tokens = sum(
                        int(usage.get(key, 0) or 0)
                        for key in ("input_tokens", "output_tokens",
                                    "cache_read_input_tokens",
                                    "cache_creation_input_tokens")
                    )
                    if tokens:
                        summary.tokens = tokens
                    input_tokens = usage.get("input_tokens")
                    if (isinstance(input_tokens, int)
                            and not isinstance(input_tokens, bool)
                            and input_tokens >= 0):
                        summary.input_tokens = input_tokens
                    output_tokens = usage.get("output_tokens")
                    if (isinstance(output_tokens, int)
                            and not isinstance(output_tokens, bool)
                            and output_tokens >= 0):
                        summary.output_tokens = output_tokens
                    cache_read = usage.get("cache_read_input_tokens")
                    if (isinstance(cache_read, int)
                            and not isinstance(cache_read, bool)
                            and cache_read >= 0):
                        summary.cached_input_tokens = cache_read
                    cache_write = usage.get("cache_creation_input_tokens")
                    if (isinstance(cache_write, int)
                            and not isinstance(cache_write, bool)
                            and cache_write >= 0):
                        summary.cache_creation_input_tokens = cache_write
                if event.get("is_error"):
                    summary.errors.append(
                        str(event.get("subtype") or "error")[:500]
                    )
        if last_killed_task_index is not None and (
                last_content_index is None
                or last_killed_task_index > last_content_index):
            summary.background_task_killed_after_final = True
        return summary


class ClaudePermissionError(ValueError):
    """A stable bridge refusal code, optionally carrying the failure detail."""

    def __init__(self, code, detail=None):
        self.code, self.detail = code, detail
        super().__init__(code)


class LocalClaudeTools:
    """Local mission caller policy; health checks and remote launches never enter here."""

    def __init__(self, graph, state_root, mission_id, run_id, adapter):
        from .. import policy
        self.mode = policy.get_enum("claude.tool_interrupt_mode")
        self.graph, self.state_root = graph, Path(state_root)
        self.mission_id, self.run_id, self.adapter = mission_id, run_id, adapter
        self.session_id = str(uuid4()) if self.mode == "enforce" else None
        self.launch = None

    def prepare(self, context):
        if self.mode != "enforce":
            return self.adapter.prepare_run(context)
        self.launch = self.adapter.permission_launch(
            worktree=context.worktree, run_id=self.run_id, session_id=self.session_id,
            model=context.model, network=context.network, effort=context.effort)
        return self.adapter.prepare_permission_run(
            replace(context, session_id=self.session_id), self.launch)

    def run_fields(self):
        if self.mode == "off":
            return {}
        fields = {"claude_tool_interrupt_mode": self.mode}
        if self.mode == "enforce":
            fields.update(claude_permission_run_id=self.run_id, claude_session_id=self.session_id)
        elif self.mode == "shadow":
            fields["claude_shadow_run_id"] = self.run_id
        return fields

    def launch_options(self, payload):
        """Bind the actual caller Run identity and launch payload before spawning.

        Read storage only from the service root. Verify the binding through the
        same native opener the detached executor uses, so a different database
        with superficially identical scope identifiers cannot authorize a spawn.
        Session ownership is a unique append, never a recoverable permission.
        The immutable Run node is recorded by normal registration after the
        supervisor assigns its PID; this intent binds that exact reserved id.
        """
        if self.mode != "enforce":
            return {}
        from .claude_process import ClaudeProcessAuthority, _storage_authority, _open_authority_storage
        try:
            graph = self.graph
            storage = _storage_authority(self.state_root)
            if (self.launch is None
                    or (self.launch.run_id, self.launch.session_id) != (self.run_id, self.session_id)
                    or any(storage[key] != str(value) for key, value in (
                        ("workspace", graph.scope.workspace), ("principal", graph.scope.principal),
                        ("project", graph.project), ("host", graph.runtime_config["host"])))
                    or payload.get("run_dir") != str((self.state_root / "runs" / self.run_id).resolve())
                    or any(payload.get(key) != value for key, value in self.run_fields().items())):
                raise ValueError("authority mismatch")
            mission = graph.require(self.mission_id)
            if mission.type != "Mission" or payload.get("engine") != "claude":
                raise ValueError("mission mismatch")
            with graph.transaction() as tx:
                if graph.get(self.run_id) is not None:
                    raise ValueError("run already bound")
                binding = tx.put_node("Event", {"kind": "claude.run.bound", "run": self.run_id,
                                               "session_id": self.session_id, "run_payload": payload,
                                               "launch_argv_digest": content_digest(self.launch.argv)},
                                      {"creator": "agentos", "mission": self.mission_id},
                                      node_id=f"claude-run:{self.run_id}")
                ownership = tx.put_node("Event", {"kind": "claude.session.owned", "run": self.run_id,
                                     "session_id": self.session_id, "mission": self.mission_id},
                            {"creator": "agentos"}, node_id=f"claude-session:{self.session_id}")
                tx.put_edge(self.mission_id, binding.id, "produced")
            native = _open_authority_storage(storage)
            try:
                for expected in (binding, ownership):
                    bound = native.require(expected.id)
                    if (bound.type, bound.digest, dict(bound.provenance)) != (
                            expected.type, expected.digest, dict(expected.provenance)):
                        raise ValueError("native run/session mismatch")
            finally:
                native.close()
        except Exception:
            # Configuration, including a DSN or credential file path, is private.
            raise ClaudePermissionError("claude.process.authority_unavailable_or_mismatched") from None
        return {"claude_launch": self.launch,
                "claude_authority": ClaudeProcessAuthority(self.run_id, self.session_id, self.state_root)}


def _observed_tools(message):
    """Classify the calls represented by ordinary Claude JSONL and control records.

    Manual permission holds every can_use_tool request. Partial and complete
    assistant records identify the same tool use and are deduplicated by id.
    Only names and identities are retained; tool arguments may contain secrets.
    """
    if message.get("type") == "control_request":
        request = message.get("request", {})
        if request.get("subtype") == "can_use_tool":
            yield request.get("tool_use_id") or message.get("request_id"), request.get("tool_name")
    content = message.get("message", {}).get("content", [])
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block.get("id"), block.get("name")
    event = message.get("event", {})
    block = event.get("content_block", {})
    if event.get("type") == "content_block_start" and block.get("type") == "tool_use":
        yield block.get("id"), block.get("name")


def observe_local_claude(graph, mission_id, run_id, payload):
    """Best-effort shadow evidence with bounded frames and a durable byte cursor.

    No authority lookup, interrupt, answer or process operation is possible here.
    Transactions keep evidence and cursor advancement together across restarts.
    Failure simply retries observation on a later poll, never gates execution.
    """
    if (payload.get("engine") != "claude" or payload.get("execution_host", "local") != "local"
            or payload.get("claude_tool_interrupt_mode") != "shadow"):
        return
    try:
        from ..storage.node_reads import iter_select
        from .claude_transport import MAX_FRAME_BYTES
        run_id = payload.get("claude_shadow_run_id", run_id)
        with graph.lock:
            checkpoints = iter_select(graph, "Event", kinds=("claude.shadow.cursor",), payload={"run": run_id})
            prior = next(iter(checkpoints), None)
            offset = prior.payload["offset"] if prior else 0
            descriptor = os.open(Path(payload["run_dir"]) / "stdout", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    return
                end = metadata.st_size
                stream.seek(offset)
                while stream.tell() < end:
                    start = stream.tell()
                    raw = stream.readline(min(MAX_FRAME_BYTES + 1, end - stream.tell()))
                    if not raw:
                        break
                    if not raw.endswith(b"\n") and len(raw) <= MAX_FRAME_BYTES:
                        try:
                            json.loads(raw)
                        except (ValueError, RecursionError):
                            break  # leave an incomplete frame for the next poll
                    oversized = len(raw) > MAX_FRAME_BYTES
                    while oversized and raw and not raw.endswith(b"\n"):
                        raw = stream.readline(min(MAX_FRAME_BYTES + 1, end - stream.tell()))
                    if not raw:
                        break
                    try:
                        tools = list(_observed_tools(json.loads(raw))) if not oversized else []
                    except (ValueError, TypeError, AttributeError, RecursionError):
                        tools = []
                    with graph.transaction() as tx:
                        for identity, tool in tools:
                            if not isinstance(tool, str) or not tool:
                                continue
                            key = content_digest([run_id, identity or start, tool])
                            evidence_id = f"claude-shadow:{key}"
                            if graph.get(evidence_id) is None:
                                evidence = tx.put_node("Evidence", {
                                    "kind": "claude.tool_interrupt.shadow", "mission": mission_id,
                                    "run": run_id, "tool": tool[:200],
                                    "reason": "manual_permission_required"},
                                    {"creator": "agentos", "mission": mission_id}, node_id=evidence_id)
                                tx.put_edge(mission_id, evidence.id, "produced")
                        tx.put_node("Event", {"kind": "claude.shadow.cursor", "run": run_id,
                                              "offset": stream.tell()}, {"creator": "agentos"})
    except Exception:
        pass  # observation failure must never become an execution refusal


class ClaudePermissionBridge:
    """Hold Claude ``can_use_tool`` control requests until a person answers.

    Each request becomes a tool interrupt whose arguments are the session,
    the control request id and the exact tool name and input, so the run is
    bound by the interrupt and the rest by its digest. The association lives
    in that interrupt's own held Event: a reconstructed bridge recovers it
    from the graph, and an edited successor (which supersedes the original)
    is never bound to a Claude request. One caller drives ``receive`` and
    ``settle``. Every reply appends a ``claude.permission.reply`` Event
    before it is sent; a request with that intent is never answered again,
    so an ambiguous send stays in doubt instead of being replayed.
    """

    def __init__(self, graph, transport, *, run_id, session_id):
        if not run_id or not session_id:
            raise ClaudePermissionError("claude.permission.unbound")
        self.graph, self.transport = graph, transport
        self.run_id, self.session_id = run_id, session_id

    def _originals(self):
        """This session's held requests, oldest first, without edited successors."""
        from ..storage.node_reads import iter_select
        held = iter_select(self.graph, "Event", payload={"run": self.run_id},
                           kinds=(f"{tool_interrupts.KIND}.held",), newest_first=False, insertion_order=True)
        return [event.payload for event in held
                if event.payload["operation"] == PERMISSION_OPERATION and not event.payload.get("supersedes")
                and event.payload["arguments"].get("session_id") == self.session_id]

    def _replied(self, interrupt_id):
        from ..storage.node_reads import iter_select
        return next(iter(iter_select(self.graph, "Event", payload={"interrupt_id": interrupt_id},
                                     kinds=(REPLY_EVENT,))), None) is not None

    def receive(self, message):
        """Hold one ``can_use_tool`` control request; other stream records are not handled here."""
        if isinstance(message, (str, bytes)):
            message = json.loads(message)
        if not isinstance(message, dict) or message.get("type") != "control_request":
            return None
        request = message.get("request")
        if not isinstance(request, dict) or request.get("subtype") != "can_use_tool":
            return None
        return self.request_permission(message.get("request_id"), request)

    def request_permission(self, request_id, request, *, ttl_seconds=86400, now=None):
        """Hold the exact call once; a reused request id must carry the same call.

        A redelivery returns the held state. Changed arguments under a reused
        id are refused, and the original is cancelled so that no approval of
        it can answer a request id that now names another call.
        """
        if (not isinstance(request_id, str) or not request_id or not isinstance(request.get("tool_name"), str)
                or not isinstance(request.get("input"), dict)):
            raise ClaudePermissionError("claude.permission.invalid_request")
        arguments = {"session_id": self.session_id, "request_id": request_id, "tool_name": request["tool_name"],
                     "input": deepcopy(request["input"]), "tool_use_id": request.get("tool_use_id")}
        prior = next((held for held in self._originals() if held["arguments"]["request_id"] == request_id), None)
        if prior is None:
            return tool_interrupts.hold(self.graph, run_id=self.run_id, operation=PERMISSION_OPERATION,
                                        arguments=arguments, ttl_seconds=ttl_seconds, now=now)
        if content_digest(prior["arguments"]) == content_digest(arguments):
            return tool_interrupts.state(self.graph, prior["interrupt_id"])
        current = tool_interrupts.answer(
            self.graph, prior["interrupt_id"], answer_id=f"claude-reused:{request_id}:{content_digest(arguments)}",
            choice="cancel", actor="agentos-claude", now=now)
        return {**current, "refused": "claude.permission.arguments_changed"}

    def _reply(self, held, status, response):
        """Append the reply intent, then send once; a failed send is reported, never repeated."""
        request_id = held["arguments"]["request_id"]
        with self.graph.transaction() as tx:
            tx.put_node("Event", {"kind": REPLY_EVENT, "at": utc_now(), "run": self.run_id,
                                  "session_id": self.session_id, "request_id": request_id,
                                  "interrupt_id": held["interrupt_id"], "status": status,
                                  "behavior": response["behavior"]}, {"creator": "agentos-claude"})
        try:
            self.transport.send({"type": "control_response", "response": {
                "subtype": "success", "request_id": request_id, "response": response}})
        except Exception as exc:  # the reply may have reached the CLI; observe, never resend
            raise ClaudePermissionError("claude.permission.reply_in_doubt", f"{type(exc).__name__}: {exc}"[:300]) from exc
        return response

    def settle(self, *, now=None):
        """Reply once per settled request: allow the approved exact call, otherwise deny.

        Held and paused requests wait. Expiry is materialized through the
        interrupt API. The allow carries the approved input and never
        ``updatedPermissions``, so it permits this one call and no later one.
        Approved replies run through execute, whose intent precedes the send.
        """
        moment = time.time() if now is None else now
        replied = []
        for held in self._originals():
            request_id, interrupt_id = held["arguments"]["request_id"], held["interrupt_id"]
            if self._replied(interrupt_id):
                continue
            status = tool_interrupts.state(self.graph, interrupt_id)["status"]
            if status in tool_interrupts.OPEN and moment > held["expires_at"]:
                status = tool_interrupts.answer(self.graph, interrupt_id, answer_id=f"claude-expiry:{request_id}",
                                                choice="cancel", actor="agentos-claude", now=moment)["status"]
            if status == "approved":
                result = tool_interrupts.execute(self.graph, interrupt_id, lambda arguments: self._reply(
                    held, "approved", {"behavior": "allow", "updatedInput": deepcopy(arguments["input"])}), now=moment)
                if result["status"] == "in_doubt":
                    raise ClaudePermissionError("claude.permission.reply_in_doubt", result.get("error"))
                status = result["status"]
                if status == "executed":
                    replied.append(request_id)
                    continue
            if status in _DENIED:
                self._reply(held, status, {"behavior": "deny", "message": f"Agent OS did not allow this call: {status}"})
                replied.append(request_id)
        return replied

    def requests(self):
        """Each bound request with its interrupt status and whether a reply was attempted."""
        return [{"request_id": held["arguments"]["request_id"], "interrupt_id": held["interrupt_id"],
                 "status": tool_interrupts.state(self.graph, held["interrupt_id"])["status"],
                 "replied": self._replied(held["interrupt_id"])} for held in self._originals()]
