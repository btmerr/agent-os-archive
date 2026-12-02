"""Remote worker owner for one Claude child behind the authenticated relay.

The trusted caller supplies the validated permission launch, the prepared
argv (including any sandbox wrapper) and exact environment, a
ClaudeRemoteAuthority, a nonblocking byte channel to the core relay and a
durable consume claim. Remote data never supplies authority or storage.

Each ``can_use_tool`` request the child writes is sent to the core as an
authenticated envelope; the child then waits. Only an authenticated reply for
that exact request, durably claimed once through ClaudeRemoteReplyConsumer,
reaches the child's stdin, so held, paused, duplicated or reconstructed
deliveries never execute a call twice. The session launch itself is a durable
single-use claim. Bindings, expiry and secret placement are validated before
spawn; relay secrets never enter argv, environment, prompt or provider stdin.
Cancellation, the hard deadline and transport failure reap the child's process
group. Caller-owned channel, claim store and output sinks stay open.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Callable

from ..ids import content_digest
from .adapter import PreparedRun
from .claude import _AUTO_APPROVAL_ARGV, ClaudePermissionError, ClaudePermissionLaunch
from .claude_process import (
    ClaudeProcessError, ClaudeProcessResult, _drain, _positive, _write,
)
from .claude_remote import ClaudeRemoteAuthority, ClaudeRemoteEnvelope, ClaudeRemoteReplyConsumer
from .claude_transport import MAX_FRAME_BYTES, _invalid_constant, _unique_object
from . import credentials
from .supervisor import (
    _group_alive, _start_provider, _terminate_group, _validate_provider_group,
)

LAUNCH_SCOPE = "claude.remote.process.launch"


class ClaudeRemoteProcessError(ClaudeProcessError):
    """Stable worker refusal or transport failure; never carries relay content."""


def _refuse(code):
    raise ClaudeRemoteProcessError(f"claude.remote_process.{code}")


@dataclass(frozen=True)
class ClaudeRemoteProcessBinding:
    """Trusted caller's relay attachment for one remote run/session.

    ``reader`` yields authenticated reply envelopes from the core relay
    (None or BlockingIOError while idle, b"" at EOF); ``writer`` takes
    authenticated request envelopes with counted writes and flush.
    ``consume(identity, digest)`` is the atomic durable claim described by
    ClaudeRemoteReplyConsumer, retained across reconstruction.
    """

    launch: ClaudePermissionLaunch
    authority: ClaudeRemoteAuthority
    reader: object
    writer: object
    consume: Callable[[str, str], bool]


def _pair(argv, flag, value):
    return any(argv[index:index + 2] == (flag, value) for index in range(len(argv) - 1))


def _secret_forms(secret):
    encoded = (base64.b64encode(secret), base64.urlsafe_b64encode(secret))
    return {secret, secret.hex().encode(), *encoded, *(form.rstrip(b"=") for form in encoded)}


def _exposes(secret, values):
    forms = _secret_forms(secret)
    for value in values:
        data = value.encode("utf-8", "surrogateescape") if isinstance(value, str) else bytes(value)
        if any(form in data for form in forms):
            return True
    return False


def validate_binding(binding, *, run_id, prepared, prompt, clock=time.time):
    """Refuse missing, expired or mismatched authority and leaked secrets before spawn."""
    if (not isinstance(binding, ClaudeRemoteProcessBinding)
            or not isinstance(binding.authority, ClaudeRemoteAuthority)):
        _refuse("authority_missing")
    launch, authority = binding.launch, binding.authority
    if not isinstance(launch, ClaudePermissionLaunch):
        _refuse("launch_missing")
    now = clock()
    if (isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)
            or now >= authority.expires_at):
        _refuse("authority_expired")
    if ((authority.run_id, authority.session_id) != (launch.run_id, launch.session_id)
            or launch.run_id != run_id):
        _refuse("authority_mismatched")
    argv = tuple(launch.argv)
    if (not _pair(argv, "--permission-prompt-tool", "stdio")
            or not _pair(argv, "--permission-mode", "manual")
            or not _pair(argv, "--session-id", launch.session_id)):
        _refuse("launch_not_permission")
    if (not isinstance(prepared, PreparedRun) or tuple(prepared.argv[-len(argv):]) != argv
            or not _AUTO_APPROVAL_ARGV.isdisjoint(prepared.argv)):
        _refuse("launch_not_prepared")
    if (not callable(getattr(binding.reader, "read", None))
            or not callable(getattr(binding.writer, "write", None))
            or not callable(getattr(binding.writer, "flush", None))
            or not callable(binding.consume)):
        _refuse("transport_invalid")
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    environment = dict(prepared.environment)
    if _exposes(authority.secret, [*prepared.argv, *environment, *environment.values(), prompt]):
        _refuse("secret_in_provider_input")


class _RelayChannel:
    """Worker half of the relay: child requests out, verified replies in."""

    def __init__(self, binding, provider, clock):
        self.binding, self.clock = binding, clock
        self.codec = ClaudeRemoteEnvelope(binding.authority)
        self.consumer = ClaudeRemoteReplyConsumer(
            authority=binding.authority, consume=binding.consume,
            writer=_ChildStdin(provider.stdin), clock=clock)
        self.pending, self._frames, self._replies = {}, bytearray(), bytearray()

    def close(self):
        # Forbid any reply forward during and after teardown.
        self.consumer.closed = True

    def frames(self, chunk, limit):
        """Relay every complete child control request; other records are only audited."""
        for part in chunk.splitlines(keepends=True):
            self._frames.extend(part)
            if len(self._frames.rstrip(b"\n")) > limit:
                _refuse("frame_too_large")
            if self._frames.endswith(b"\n"):
                raw = bytes(self._frames)
                self._frames.clear()
                self._frame(raw)

    def finish(self):
        if self._frames.lstrip().startswith((b"{", b"[")):
            _refuse("truncated_frame")
        self._frames.clear()

    def _frame(self, raw):
        if not raw.lstrip().startswith((b"{", b"[")):
            return
        try:
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            _refuse("invalid_frame")
        if not isinstance(message, dict) or message.get("type") != "control_request":
            return
        request = message.get("request")
        if not isinstance(request, dict) or request.get("subtype") != "can_use_tool":
            _refuse("unsupported_control_request")
        # Provider-selected outer fields (run, session, storage) never travel.
        bound = {"type": "control_request", "request_id": message.get("request_id"), "request": request}
        raw = self.codec.request(bound, now=self.clock()) + b"\n"
        prior = self.pending.setdefault(bound["request_id"], bound)
        writer = self.binding.writer
        if writer.write(raw) != len(raw):
            raise OSError("ambiguous short write")
        writer.flush()
        if content_digest(prior) != content_digest(bound):
            # The core has now durably cancelled the original; never answer either.
            _refuse("arguments_changed")

    def replies(self):
        """Forward authenticated, durably claimed replies; duplicates are dropped."""
        limit = self.codec.max_envelope_bytes
        try:
            chunk = self.binding.reader.read(min(65536, limit + 1))
        except BlockingIOError:
            chunk = None
        if chunk is None:
            return
        if chunk == b"":
            _refuse("relay_disconnected")
        if not isinstance(chunk, bytes) or len(chunk) > min(65536, limit + 1):
            _refuse("invalid_read")
        for part in chunk.split(b"\n")[:-1]:
            self._replies.extend(part)
            raw = bytes(self._replies)
            self._replies.clear()
            request_id = self.codec.decode(raw, kind="reply", now=self.clock())["request_id"]
            if request_id not in self.pending:
                _refuse("reply_unknown_request")
            self.consumer.forward(raw, request=self.pending[request_id])
        self._replies.extend(chunk.rsplit(b"\n", 1)[-1])
        if len(self._replies) > limit:
            _refuse("envelope_too_large")


class _ChildStdin:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        # A blocked or short write is ambiguous and MUST NOT be retried.
        return os.write(self.stream.fileno(), data)

    def flush(self):
        pass


def _claim_launch(binding, prepared, prompt):
    authority = binding.authority
    identity = content_digest([LAUNCH_SCOPE, authority.host_id, authority.run_id,
                               authority.session_id, content_digest(list(binding.launch.argv))])
    try:
        claimed = binding.consume(identity, content_digest(
            {"argv": list(prepared.argv), "prompt": content_digest(prompt)}))
    except Exception:
        claimed = None
    if claimed is False:
        _refuse("session_already_used")
    if claimed is not True:
        _refuse("launch_claim_in_doubt")


def run_claude_remote_process(
    binding: ClaudeRemoteProcessBinding, *, run_id: str, prepared: PreparedRun, cwd: Path,
    prompt: str, stdout, stderr, hard_deadline_seconds: float,
    cancelled: Callable[[], bool] = lambda: False, poll_interval: float = 0.05,
    credential_environment_keys: tuple[str, ...] = (), resource_limits=None,
    max_frame_bytes: int = MAX_FRAME_BYTES, clock: Callable[[], float] = time.time,
    provider_started: Callable = lambda provider, observation: None,
) -> ClaudeProcessResult:
    """Own one relayed child group; poll relay replies, cancellation and a hard deadline.

    Environment is passed exactly, without inheriting the runner's
    environment; declared credentials use the existing validators. The prompt
    is written once per durably claimed session. Cancellation/deadline return
    a verified terminal result; transport failures propagate as stable codes
    after the group is reaped. Stdout sinks retain the complete provider
    stream, including permission requests; relay envelopes never reach them.
    """
    validate_binding(binding, run_id=run_id, prepared=prepared, prompt=prompt, clock=clock)
    _positive(poll_interval, "poll_interval", 1)
    _positive(hard_deadline_seconds, "hard_deadline_seconds")
    if isinstance(max_frame_bytes, bool) or not isinstance(max_frame_bytes, int) or max_frame_bytes < 1:
        raise ValueError("max_frame_bytes must be positive")
    environment = dict(prepared.environment)
    manifest = credentials.inspect_environment(environment, credential_environment_keys)
    credentials.reject_values_in_argv(
        prepared.argv, environment, manifest["transported_environment_keys"])
    deadline = time.monotonic() + hard_deadline_seconds
    if cancelled():
        raise ClaudeRemoteProcessError("claude.remote_process.cancelled_before_launch")
    _claim_launch(binding, prepared, prompt)
    provider, resource_observation = _start_provider(
        list(prepared.argv), cwd=Path(cwd), environment=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        requested_resources=resource_limits)
    channel = None
    status = "provider_failed"
    try:
        provider_started(provider, resource_observation)
        if resource_observation is not None:
            deadline = min(deadline, time.monotonic() +
                           resource_observation["requested"]["hard_deadline_seconds"])
        for pipe in (provider.stdin, provider.stdout, provider.stderr):
            os.set_blocking(pipe.fileno(), False)
        _validate_provider_group(provider)
        channel = _RelayChannel(binding, provider, clock)
        try:
            record = json.dumps({"type": "user", "session_id": binding.launch.session_id,
                                 "message": {"role": "user", "content": prompt},
                                 "parent_tool_use_id": None},
                                ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode() + b"\n"
            if len(record) > max_frame_bytes + 1:
                _refuse("frame_too_large")
            try:
                _write(channel.consumer.writer, record)
            except OSError:
                _refuse("prompt_in_doubt")
            connected, disconnected_at = True, None
            while True:
                if cancelled():
                    status = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    status = "timed_out"
                    break
                _drain(provider.stderr, stderr)
                if connected:
                    try:
                        chunk = os.read(provider.stdout.fileno(), 65536)
                    except BlockingIOError:
                        chunk = None
                    if chunk == b"":
                        connected = False
                        channel.close()
                        channel.finish()
                    elif chunk is not None:
                        _write(stdout, chunk)
                        channel.frames(chunk, max_frame_bytes)
                if connected:
                    channel.replies()
                code = provider.poll()
                if not connected:
                    if code is not None:
                        status = "succeeded" if code == 0 else "provider_failed"
                        break
                    # EOF can precede waitpid readiness during an ordinary exit;
                    # allow only a short, bounded grace before failing.
                    if disconnected_at is None:
                        disconnected_at = time.monotonic()
                    if time.monotonic() - disconnected_at >= 0.1:
                        _refuse("disconnected")
                time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
        except (ClaudeProcessError, ClaudePermissionError):
            raise
        except Exception:
            # Writer and decoder failures may describe relay data; keep codes stable.
            raise ClaudeRemoteProcessError("claude.remote_process.transport_failed") from None
    finally:
        try:
            if channel is not None:
                channel.close()
        finally:
            try:
                if _group_alive(provider.pid):
                    _terminate_group(provider)
                provider.wait(timeout=2)
                if _group_alive(provider.pid):
                    raise ClaudeRemoteProcessError("claude.remote_process.provider_group_survived")
                # Preserve buffered ordinary output; never relay or forward again.
                _drain(provider.stdout, stdout)
                _drain(provider.stderr, stderr)
            finally:
                for pipe in (provider.stdin, provider.stdout, provider.stderr):
                    pipe.close()
    return ClaudeProcessResult(provider.pid, int(provider.returncode), status, True)
