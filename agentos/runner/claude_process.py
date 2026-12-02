"""Claude child ownership and private detached launch bindings; no dispatch policy.

The trusted caller validates policy, supplies authority for this run/session,
and prepares argv (including any sandbox wrapper), environment and credentials.
This module never prepares or weakens those settings. One owner drives a fresh
child and its durable controller until exit; a closed session cannot reconnect.
Output sinks must be synchronous counted byte writers with flush. Stdout keeps
the complete provider byte stream, including permission requests, for auditing.
No credential values or prepared settings are recorded in the graph.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Callable

from .adapter import PreparedRun
from .claude import ClaudePermissionLaunch
from .claude_transport import CLOSED_EVENT, PROMPT_EVENT, MAX_FRAME_BYTES
from . import credentials
from .supervisor import (
    _group_alive, _start_provider, _terminate_group, _validate_provider_group,
)
from ..storage.node_reads import iter_select


@dataclass(frozen=True)
class ClaudeProcessAuthority:
    """Trusted caller's assertion of launch authority, never child-supplied.

    This is a binding, not a grant issuer or authorization lookup. The caller
    must obtain authority before constructing it and own the session exclusively.
    Tool-call approvals still belong entirely to the durable controller.
    """

    run_id: str
    session_id: str
    # Detached launches require private native storage configuration selected
    # by the trusted caller, independently of the provider's disposable root.
    state_root: Path | None = None


AUTHORITY_KEY = "AGENTOS_CLAUDE_AUTHORITY_SECRET"


def _storage_authority(root):
    from ..storage.runtime import handover_record, selected_config, read_config, private_text
    if root is None or handover_record(root) is not None:
        raise ClaudeProcessError("claude.process.authority_unavailable")
    selected = selected_config(root)
    if selected is None:
        raise ClaudeProcessError("claude.process.authority_unavailable")
    config = read_config(selected)
    return {**{key: str(config[key]) for key in ("workspace", "principal", "project", "host")},
            "dsn": private_text(config["dsn_file"]).strip()}


def detached_authority(launch, authority, *, run_node_id, command, cwd, stdin_mode):
    """Encode a trusted assertion only into the existing private launch pipe.

    Request identifiers and the provider environment never select storage.
    No fallback to ambient supervisor configuration or a legacy graph exists.
    """
    if launch is None and authority is None and "--permission-prompt-tool" not in command:
        return None
    _validate_binding(launch, command, authority)
    if launch.run_id != run_node_id or stdin_mode != "prompt":
        raise ClaudeProcessError("claude.process.authority_missing_or_mismatched")
    return json.dumps({"run_id": launch.run_id, "session_id": launch.session_id,
                       "argv": launch.argv, "command": command,
                       "cwd": str(Path(cwd).resolve()),
                       "storage": _storage_authority(authority.state_root)})


def _open_authority_storage(storage):
    from uuid import UUID
    from ..storage.database import Database, Scope, require_project
    from ..storage.project_graph import ProjectGraph
    database = Database(storage["dsn"])
    try:
        scope = Scope(UUID(storage["workspace"]), UUID(storage["principal"]))
        project, host = UUID(storage["project"]), UUID(storage["host"])
        with database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            if conn.execute("SELECT 1 FROM hosts WHERE workspace_id=%s AND id=%s",
                            (scope.workspace, host)).fetchone() is None:
                raise ClaudeProcessError("claude.process.authority_unavailable")
        graph = ProjectGraph(database, scope, project)
        graph.owns_database = True
        return graph
    except BaseException:
        database.close()
        raise


def run_detached_claude(payload, *, command, cwd, environment, **options):
    """Reconstruct only pipe-attested settings, then use the existing owner."""
    try:
        bound = json.loads(payload)
        launch = ClaudePermissionLaunch(tuple(bound["argv"]), bound["run_id"], bound["session_id"])
        authority = ClaudeProcessAuthority(launch.run_id, launch.session_id)
        if bound["command"] != command or bound["cwd"] != str(cwd):
            raise ValueError("binding mismatch")
        _validate_binding(launch, command, authority)
        graph = _open_authority_storage(bound["storage"])
    except Exception:
        raise ClaudeProcessError("claude.process.authority_unavailable_or_mismatched") from None
    try:
        return run_claude_process(
            graph, launch=launch, authority=authority,
            prepared=PreparedRun(tuple(command), environment), cwd=cwd, **options)
    finally:
        graph.close()


@dataclass(frozen=True)
class ClaudeProcessResult:
    pid: int
    exit_code: int
    status: str
    provider_group_dead: bool


class ClaudeProcessError(RuntimeError):
    """Launch refused or process/transport cleanup failed."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _write(sink, data):
    if sink.write(data) != len(data):
        raise OSError("ambiguous output write")
    sink.flush()


class _PipeReader:
    def __init__(self, stream, output):
        self.stream, self.output = stream, output

    def read(self, size):
        data = os.read(self.stream.fileno(), size)
        if data:
            _write(self.output, data)
        return data


class _PipeWriter:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        # A blocked or short write is ambiguous and MUST NOT be retried.
        return os.write(self.stream.fileno(), data)

    def flush(self):
        pass


class _Discard:
    def write(self, data):
        return len(data)

    def flush(self):
        pass


def _positive(value, name, maximum=None):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
            or (maximum is not None and value > maximum)):
        raise ValueError(f"{name} must be finite and positive within its bound")


def _validate_binding(launch, command, authority):
    if (not isinstance(authority, ClaudeProcessAuthority)
            or not isinstance(launch, ClaudePermissionLaunch)
            or not authority.run_id or not authority.session_id
            or (authority.run_id, authority.session_id) != (launch.run_id, launch.session_id)):
        raise ClaudeProcessError("claude.process.authority_missing_or_mismatched")
    if not launch.argv or tuple(command[-len(launch.argv):]) != launch.argv:
        raise ClaudeProcessError("claude.process.launch_not_prepared")


def _validate(graph, launch, prepared, authority, prompt, interval, timeout, frame_limit):
    if not isinstance(prepared, PreparedRun):
        raise ClaudeProcessError("claude.process.prepared_invalid")
    _validate_binding(launch, prepared.argv, authority)
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    _positive(interval, "poll_interval", 1)
    _positive(timeout, "hard_deadline_seconds")
    if isinstance(frame_limit, bool) or not isinstance(frame_limit, int) or frame_limit < 1:
        raise ValueError("max_frame_bytes must be positive")
    # A new process cannot safely resume a stream whose prompt/reply may already
    # have executed in another child. Fail before spawn, even for an open intent.
    prior = iter_select(graph, "Event", kinds=(PROMPT_EVENT, CLOSED_EVENT),
                        payload={"run": launch.run_id, "session_id": launch.session_id})
    if next(iter(prior), None) is not None:
        raise ClaudeProcessError("claude.process.session_already_used")


def _drain(stream, sink):
    """Drain only bytes already available, with a finite budget per pipe."""
    for _ in range(32):
        try:
            data = os.read(stream.fileno(), 65536)
        except BlockingIOError:
            break
        if not data:
            break
        _write(sink, data)


def run_claude_process(
    graph, *, launch: ClaudePermissionLaunch, prepared: PreparedRun,
    authority: ClaudeProcessAuthority | None, cwd: Path, prompt: str,
    stdout, stderr, hard_deadline_seconds: float,
    cancelled: Callable[[], bool] = lambda: False, poll_interval: float = 0.05,
    credential_environment_keys: tuple[str, ...] = (), resource_limits=None,
    max_frame_bytes: int = MAX_FRAME_BYTES,
    provider_started: Callable = lambda provider, observation: None,
) -> ClaudeProcessResult:
    """Own one child group and poll approvals, cancellation and a hard deadline.

    Prepared argv must end in the validated permission launch argv. Environment
    is passed exactly, without inheriting the runner's environment. Credentials
    are validated using the existing declaration/argv checks and delivered only
    in the child environment (there is no detached request file here).

    Cancellation/deadline return a verified terminal result. Transport failures
    propagate after cleanup. Cleanup failures also propagate, never claiming a
    dead group without observing it. Caller-owned graph and sinks stay open.
    """
    _validate(graph, launch, prepared, authority, prompt, poll_interval,
              hard_deadline_seconds, max_frame_bytes)
    environment = dict(prepared.environment)
    manifest = credentials.inspect_environment(environment, credential_environment_keys)
    credentials.reject_values_in_argv(
        prepared.argv, environment, manifest["transported_environment_keys"])
    deadline = time.monotonic() + hard_deadline_seconds
    if cancelled():
        raise ClaudeProcessError("claude.process.cancelled_before_launch")
    provider, resource_observation = _start_provider(
        list(prepared.argv), cwd=Path(cwd), environment=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        requested_resources=resource_limits)
    controller = None
    status = "provider_failed"
    try:
        provider_started(provider, resource_observation)
        if resource_observation is not None:
            deadline = min(deadline, time.monotonic() +
                           resource_observation["requested"]["hard_deadline_seconds"])
        for pipe in (provider.stdin, provider.stdout, provider.stderr):
            os.set_blocking(pipe.fileno(), False)
        _validate_provider_group(provider)
        controller = launch.stream_controller(
            graph, reader=_PipeReader(provider.stdout, stdout),
            writer=_PipeWriter(provider.stdin), output=_Discard(),
            max_frame_bytes=max_frame_bytes)
        controller.start(prompt)
        disconnected_at = None
        while True:
            if cancelled():
                status = "cancelled"
                break
            if time.monotonic() >= deadline:
                status = "timed_out"
                break
            _drain(provider.stderr, stderr)
            connected = controller.poll()
            code = provider.poll()
            if not connected:
                if code is not None:
                    status = "succeeded" if code == 0 else "provider_failed"
                    break
                # EOF can precede waitpid readiness during an ordinary exit.
                # Stop all permission replies immediately, but allow that race
                # a short, bounded grace period before treating it as failure.
                if disconnected_at is None:
                    disconnected_at = time.monotonic()
                if time.monotonic() - disconnected_at >= 0.1:
                    raise ClaudeProcessError("claude.process.disconnected")
            time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
    finally:
        # Closing first forbids any approval send during teardown. Even an
        # already-exited leader may have surviving descendants in its group.
        try:
            if controller is not None:
                controller.close(status)
        finally:
            try:
                if _group_alive(provider.pid):
                    _terminate_group(provider)
                provider.wait(timeout=2)
                if _group_alive(provider.pid):
                    raise ClaudeProcessError("claude.process.provider_group_survived")
                # Preserve buffered ordinary output even after malformed input,
                # cancellation or a broken stdin; never parse or settle again.
                _drain(provider.stdout, stdout)
                _drain(provider.stderr, stderr)
            finally:
                for pipe in (provider.stdin, provider.stdout, provider.stderr):
                    pipe.close()
    return ClaudeProcessResult(provider.pid, int(provider.returncode), status, True)
