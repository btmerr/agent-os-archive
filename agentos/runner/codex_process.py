"""Own one fresh Codex app-server child for a trusted synchronous caller.

The caller supplies authority, prepared sandbox argv and an exact environment.
Only CodexAppServerClient.settle sends approval decisions. A durable launch
record forbids reconnecting a run, including after an uncertain reply or spawn.
Caller-owned graph and counted, synchronous byte sinks remain open.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import select
import subprocess
import time
from typing import Callable

from .adapter import PreparedRun
from .codex import CodexAppServerLaunch
from . import credentials
from .supervisor import (
    _group_alive, _start_provider, _terminate_group, _validate_provider_group,
)
from ..codex_app_server import APPROVAL_POLICIES, CodexAppServerClient
from ..ids import content_digest, utc_now

STARTED = "runner.codex.started"
MAX_FRAME_BYTES = 1024 * 1024


@dataclass(frozen=True)
class CodexProcessAuthority:
    """Caller-attested run/runtime binding; never obtained from the child."""

    run_id: str
    runtime_name: str
    state_root: Path | None = None


AUTHORITY_KEY = "AGENTOS_CODEX_AUTHORITY_SECRET"


def _storage_authority(root):
    from ..storage.runtime import handover_record, read_config, private_text
    if root is None or handover_record(root) is not None:
        raise CodexProcessError("codex.process.authority_unavailable")
    # Only the caller's explicit root selects storage, never ambient settings
    # or the disposable state root in the provider environment.
    config = read_config(Path(root) / "postgres.json")
    return {**{key: str(config[key]) for key in ("workspace", "principal", "project", "host")},
            "dsn": private_text(config["dsn_file"]).strip()}


def _validate_binding(launch, authority, *, run_node_id, command, cwd, stdin_mode):
    if (not isinstance(launch, CodexAppServerLaunch)
            or not isinstance(authority, CodexProcessAuthority)
            or launch.run_id != run_node_id or stdin_mode not in ("prompt", "devnull")
            or Path(launch.worktree).resolve() != Path(cwd).resolve()):
        raise CodexProcessError("codex.process.authority_missing_or_mismatched")
    _validate(PreparedRun(tuple(command), {}), authority, launch.run_id,
              authority.runtime_name, "", launch.approval_policy, 0.05, 1, MAX_FRAME_BYTES)
    # Preparation inserts sandbox/tool settings just before app-server and
    # may prepend containment/bootstrap wrappers. Keep the launch core exact.
    core = launch.argv[:-1]
    if (not core or launch.argv[-1] != "app-server" or command[-1] != "app-server"
            or not any(tuple(command[at:at + len(core)]) == core
                       for at in range(len(command) - len(core)))):
        raise CodexProcessError("codex.process.launch_not_prepared")


def detached_authority(launch, authority, *, run_node_id, command, cwd, stdin_mode):
    """Bind the complete prepared command and native storage to the private pipe."""
    if launch is None and authority is None and "app-server" not in command:
        return None
    _validate_binding(launch, authority, run_node_id=run_node_id,
                      command=command, cwd=cwd, stdin_mode=stdin_mode)
    return json.dumps({"run_id": launch.run_id, "runtime_name": authority.runtime_name,
                       "argv": launch.argv, "command": command,
                       "cwd": str(Path(cwd).resolve()), "model": launch.model,
                       "approval_policy": launch.approval_policy,
                       "storage": _storage_authority(authority.state_root)})


def run_detached_codex(payload, *, command, cwd, environment, **options):
    """Reopen only pipe-attested native storage and drive a fresh app-server."""
    from .claude_process import _open_authority_storage
    try:
        bound = json.loads(payload)
        authority = CodexProcessAuthority(bound["run_id"], bound["runtime_name"])
        launch = CodexAppServerLaunch(tuple(bound["argv"]), Path(bound["cwd"]),
                                      bound["run_id"], bound["model"], None, False,
                                      bound["approval_policy"], False)
        if bound["command"] != command or bound["cwd"] != str(cwd):
            raise ValueError("binding mismatch")
        _validate_binding(launch, authority, run_node_id=bound["run_id"],
                          command=command, cwd=cwd, stdin_mode="devnull")
        graph = _open_authority_storage(bound["storage"])
    except Exception:
        raise CodexProcessError("codex.process.authority_unavailable_or_mismatched") from None
    try:
        return run_codex_process(
            graph, prepared=PreparedRun(tuple(command), environment), authority=authority,
            run_id=authority.run_id, runtime_name=authority.runtime_name, cwd=cwd,
            model=bound["model"], approval_policy=bound["approval_policy"], **options)
    finally:
        graph.close()


@dataclass(frozen=True)
class CodexProcessResult:
    pid: int
    exit_code: int
    status: str
    provider_group_dead: bool


class CodexProcessError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _Stopped(Exception):
    def __init__(self, status):
        self.status = status


def _write(sink, data):
    if sink.write(data) != len(data):
        raise OSError("ambiguous output write")
    sink.flush()


def _drain(stream, sink):
    # Called after the whole group is dead, so the pipe has a finite contents.
    while True:
        try:
            data = os.read(stream.fileno(), 65536)
        except BlockingIOError:
            return
        if not data:
            return
        _write(sink, data)


class _PipeTransport:
    """Bounded JSON lines over nonblocking pipes; writes are attempted once."""

    def __init__(self, provider, stdout, stderr, *, deadline, cancelled,
                 poll_interval, max_frame_bytes):
        self.provider, self.stdout, self.stderr = provider, stdout, stderr
        self.deadline, self.cancelled = deadline, cancelled
        self.poll_interval, self.max_frame_bytes = poll_interval, max_frame_bytes
        self.buffer = bytearray()
        self.eof = False
        self.stderr_eof = False
        self.closed = False
        self.completed = []

    def checkpoint(self):
        if self.cancelled():
            raise _Stopped("cancelled")
        if time.monotonic() >= self.deadline:
            raise _Stopped("timed_out")

    def close(self):
        self.closed = True  # Revoke sends before touching the child or pipes.

    def send(self, message):
        if self.closed:
            raise CodexProcessError("codex.process.transport_closed")
        self.checkpoint()
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > self.max_frame_bytes:
            raise CodexProcessError("codex.process.frame_too_large")
        # No buffering or retries: any failure or partial write is ambiguous.
        if os.write(self.provider.stdin.fileno(), data) != len(data):
            raise OSError("ambiguous reply write")

    def pump(self, timeout=0):
        streams = []
        if not self.eof:
            streams.append(self.provider.stdout)
        if not self.stderr_eof:
            streams.append(self.provider.stderr)
        ready, _, _ = select.select(streams, [], [], timeout)
        for stream in ready:
            data = os.read(stream.fileno(), 65536)
            if stream is self.provider.stderr:
                self.stderr_eof = not data
                if data:
                    _write(self.stderr, data)
            else:
                self.eof = not data
                if data:
                    _write(self.stdout, data)
                    self.buffer.extend(data)

    def line_ready(self):
        end = self.buffer.find(b"\n")
        size = end + 1 if end >= 0 else len(self.buffer)
        if size > self.max_frame_bytes:
            raise CodexProcessError("codex.process.frame_too_large")
        if self.eof and self.buffer and end < 0:
            raise CodexProcessError("codex.process.truncated_frame")
        return end >= 0

    def receive(self):
        while True:
            self.checkpoint()
            if self.line_ready():
                end = self.buffer.index(b"\n") + 1
                line = bytes(self.buffer[:end])
                del self.buffer[:end]
                message = json.loads(line)
                if isinstance(message, dict) and message.get("method") == "turn/completed" \
                        and "id" not in message:
                    self.completed.append(message.get("params") or {})
                return message
            if self.eof:
                return None
            self.pump(min(self.poll_interval, max(0, self.deadline - time.monotonic())))


def _positive(value, name, maximum=None):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
            or (maximum is not None and value > maximum)):
        raise ValueError(f"{name} must be finite and positive within its bound")


def _validate(prepared, authority, run_id, runtime_name, prompt, approval_policy,
              poll_interval, hard_deadline_seconds, max_frame_bytes):
    if (not isinstance(authority, CodexProcessAuthority)
            or not isinstance(run_id, str) or not run_id
            or not isinstance(runtime_name, str) or not runtime_name
            or (authority.run_id, authority.runtime_name) != (run_id, runtime_name)):
        raise CodexProcessError("codex.process.authority_missing_or_mismatched")
    if not isinstance(prepared, PreparedRun) or "app-server" not in prepared.argv:
        raise CodexProcessError("codex.process.launch_not_prepared")
    for argument in prepared.argv:
        if (argument.split("=", 1)[0] in (
                "--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--yolo")
                or re.search(r"approval[_-]?policy\s*=\s*[\"']?never\b",
                             argument, re.IGNORECASE)):
            raise CodexProcessError("codex.process.approval_bypass")
    if re.search(r"(?:approval[_-]?policy\s*=\s*[\"']?|--ask-for-approval[= ]+|-a[= ]+)never\b",
                 " ".join(prepared.argv), re.IGNORECASE):
        raise CodexProcessError("codex.process.approval_bypass")
    if approval_policy not in APPROVAL_POLICIES:
        raise CodexProcessError("codex.process.approval_policy_unsupported")
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    _positive(poll_interval, "poll_interval", 1)
    _positive(hard_deadline_seconds, "hard_deadline_seconds")
    if type(max_frame_bytes) is not int or max_frame_bytes < 1:
        raise ValueError("max_frame_bytes must be positive")


def _claim_run(graph, run_id, runtime_name):
    # A nested native transaction would commit only a savepoint before spawn.
    # Refuse it rather than letting an outer rollback erase launch ownership.
    database = getattr(graph, "database", None)
    if database is not None and database.transaction_active:
        raise CodexProcessError("codex.process.launch_requires_commit_boundary")
    # A deterministic id makes even racing launchers fail closed at insertion.
    # Commit before spawn: a failed launch consumes this run as well.
    node_id = "codex-process:" + content_digest({"run": run_id})
    with graph.transaction() as tx:
        if tx.get(node_id) is not None:
            raise CodexProcessError("codex.process.run_already_started")
        tx.put_node("Event", {"kind": STARTED, "at": utc_now(), "run": run_id,
                              "runtime": runtime_name},
                    {"creator": "agentos-codex-process"}, node_id=node_id)


def _drive(client, transport, *, cwd, model, approval_policy, prompt):
    client.initialize()
    thread = client.start_thread(model=model, cwd=cwd, sandbox="workspace-write",
                                 approval_policy=approval_policy)["thread"]["id"]
    turn = client.start_turn(thread, prompt)["turn"]["id"]
    completed = False
    while True:
        transport.checkpoint()
        transport.pump()
        if not completed:
            if transport.line_ready():
                client.receive()
            completed = any(
                params.get("threadId") == thread
                and (params.get("turn") or {}).get("id", params.get("turnId")) == turn
                for params in transport.completed)
            if completed:
                transport.close()
                transport.provider.stdin.close()
            elif transport.eof and not transport.line_ready():
                raise CodexProcessError("codex.process.disconnected")
            else:
                # Check cancellation/deadline again immediately before replies.
                transport.checkpoint()
                client.settle()
        else:
            # After completion, retain raw trailing output without parsing it.
            transport.buffer.clear()
        code = transport.provider.poll()
        if completed and code is not None:
            return "succeeded" if code == 0 else "provider_failed"
        time.sleep(min(transport.poll_interval, max(0, transport.deadline - time.monotonic())))


def run_codex_process(
    graph, *, prepared: PreparedRun, authority: CodexProcessAuthority | None,
    run_id: str, runtime_name: str, cwd: Path, prompt: str, stdout, stderr,
    hard_deadline_seconds: float, model: str | None = None,
    approval_policy: str = "on-request", cancelled: Callable[[], bool] = lambda: False,
    poll_interval: float = 0.05, credential_environment_keys: tuple[str, ...] = (),
    resource_limits=None, max_frame_bytes: int = MAX_FRAME_BYTES,
    provider_started: Callable = lambda provider, observation: None,
) -> CodexProcessResult:
    """Drive a fresh turn; propagate failures only after revoking sends and reaping.

    Cancellation and the hard deadline apply to handshake reads and held calls.
    A completed turn closes stdin, then waits for child exit within the deadline.
    Every exit path terminates surviving descendants and drains raw output.
    """
    _validate(prepared, authority, run_id, runtime_name, prompt, approval_policy,
              poll_interval, hard_deadline_seconds, max_frame_bytes)
    environment = dict(prepared.environment)
    manifest = credentials.inspect_environment(environment, credential_environment_keys)
    credentials.reject_values_in_argv(
        prepared.argv, environment, manifest["transported_environment_keys"])
    deadline = time.monotonic() + hard_deadline_seconds
    if cancelled():
        raise CodexProcessError("codex.process.cancelled_before_launch")
    _claim_run(graph, run_id, runtime_name)
    provider, observation = _start_provider(
        list(prepared.argv), cwd=Path(cwd), environment=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        requested_resources=resource_limits)
    transport = None
    try:
        for pipe in (provider.stdin, provider.stdout, provider.stderr):
            os.set_blocking(pipe.fileno(), False)
        _validate_provider_group(provider)
        provider_started(provider, observation)
        if observation is not None:
            deadline = min(deadline, time.monotonic() +
                           observation["requested"]["hard_deadline_seconds"])
        transport = _PipeTransport(provider, stdout, stderr, deadline=deadline,
                                   cancelled=cancelled, poll_interval=poll_interval,
                                   max_frame_bytes=max_frame_bytes)
        client = CodexAppServerClient(graph, transport, runtime_name=runtime_name, run_id=run_id)
        try:
            status = _drive(client, transport, cwd=cwd, model=model,
                            approval_policy=approval_policy, prompt=prompt)
        except _Stopped as stopped:
            status = stopped.status
    finally:
        if transport is not None:
            transport.close()
        try:
            # Reap an exited leader first: on macOS, signalling a process
            # group whose leader is an unreaped zombie fails with EPERM,
            # which reads as "alive" and then makes killpg raise.
            provider.poll()
            if _group_alive(provider.pid):
                _terminate_group(provider)
            provider.wait(timeout=2)
            if _group_alive(provider.pid):
                raise CodexProcessError("codex.process.provider_group_survived")
            try:
                _drain(provider.stdout, stdout)
            finally:
                _drain(provider.stderr, stderr)
        finally:
            for pipe in (provider.stdin, provider.stdout, provider.stderr):
                pipe.close()
    return CodexProcessResult(provider.pid, int(provider.returncode), status, True)
