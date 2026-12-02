"""ACP engine: any ACP v1 runtime, driven from inside the host write sandbox.

``AGENTOS_ACP_RUNTIME`` names the runtime as a JSON argv list, for example
``["/usr/local/bin/my-agent", "--acp"]``. The adapter never launches that
runtime itself. ``prepare_run`` wraps this module's driver, followed by the
runtime argv, in the same ``apply_write_sandbox`` launch as every other
sandboxed engine, so the runtime starts as a child of the contained driver.

The driver (``main``) is an ``ACPClient`` over the runtime's stdio. It runs
``initialize``, ``session/new`` and one ``session/prompt`` turn whose text is
read from stdin, and writes one JSON line per event to stdout. It answers
every permission request at once with ``reject_once`` (``cancelled`` when the
runtime offers no such option) and never selects an allow option. Filesystem
and terminal requests get method-not-found, as the client advertises neither.
The exit status is 0 only when the turn stopped with ``end_turn``; otherwise
the ACPError code is the last event and is also written to stderr.

The runtime chooses its own model; the mission's model and the network flag
do not reach it. No API hosts are declared, so the scoped egress cell refuses
this engine instead of starting it without a network path.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from types import MappingProxyType

from ..agent_protocol import ACPClient, ACPError
from ..ids import utc_now
from .adapter import (
    AdapterError, PreparedRun, RunContext, StreamSummary, apply_write_sandbox,
    default_isolation_flags, prepare_tool_environment,
)

RUNTIME_ENV = "AGENTOS_ACP_RUNTIME"
DRIVER_MODULE = "agentos.runner.acp"
# The checkout holding this package; the driver runs from the run directory.
PACKAGE_ROOT = Path(__file__).resolve().parents[2].as_posix()
# The isolated interpreter (-I) ignores PYTHONPATH, so the driver program
# puts the checkout on sys.path itself before running this module.
DRIVER_PROGRAM = (f"import runpy,sys;sys.path.insert(0,{PACKAGE_ROOT!r});"
                  f"runpy.run_module({DRIVER_MODULE!r},run_name='__main__',alter_sys=True)")
_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

UPDATE_EVENT = "acp.session.update"
REFUSED_EVENT = "acp.permission.refused"
STOP_EVENT = "acp.prompt.stopped"
ERROR_EVENT = "acp.error"
UNEXPECTED_STOP = "acp.stop_reason_unexpected"
_FINAL_MESSAGE_CAP = 4000


def runtime_argv(raw: str | None) -> list[str]:
    """Decode the runtime JSON argv; its program must be an existing file."""
    try:
        argv = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        argv = None
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(item, str) and item for item in argv)):
        raise AdapterError("executable.missing", f"acp: {RUNTIME_ENV} is not a JSON argv list")
    program = Path(argv[0]).expanduser()
    if not program.is_file():
        raise AdapterError("executable.missing", f"acp: {argv[0]}")
    # Not resolved: a virtualenv interpreter is a symlink that must stay one.
    return [program.absolute().as_posix(), *argv[1:]]


class ACPAdapter:
    engine_id = "acp"
    claim_write = "write-contained"
    claim_read = "uncontained"
    claim_egress_network_false = "uncontained"
    needs_write_sandbox = True
    egress_hosts: tuple[str, ...] = ()

    def runtime(self) -> list[str]:
        return runtime_argv(os.environ.get(RUNTIME_ENV))

    def resolve_executable(self) -> Path:
        return Path(self.runtime()[0])

    def effective_model(self, model: str | None) -> None:
        # The runtime picks its model; nothing here can attest which one.
        del model
        return None

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        return default_isolation_flags()

    def build_argv(self, *, worktree: Path, model: str | None = None,
                   network: bool = False, prompt_path: Path | None = None) -> list[str]:
        # The prompt reaches the driver on stdin; model and network have no
        # ACP v1 session parameter.
        del model, network, prompt_path
        driver = [sys.executable, "-I", "-B", "-c", DRIVER_PROGRAM,
                  "--cwd", worktree.resolve().as_posix()]
        return [*driver, "--", *self.runtime()]

    def environment(self) -> dict[str, str]:
        return {"PATH": _TOOL_PATH, "HOME": Path.home().as_posix(),
                "USER": os.environ.get("USER", "")}

    def prepare_run(self, context: RunContext) -> PreparedRun:
        """Wrap driver and runtime in the write sandbox before any setup."""
        contained = apply_write_sandbox(
            self.build_argv(worktree=context.worktree), adapter=self, context=context)
        environment = self.environment()
        environment.update(prepare_tool_environment(context, tool_path=_TOOL_PATH))
        return PreparedRun(argv=tuple(contained), environment=MappingProxyType(environment),
                           stdin_mode="prompt", setup_artifacts=("state-root",))

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        """Read the driver's event lines.

        The final message joins the agent's text chunks. Each refused
        permission and each failed turn (an ACPError, including a stop
        reason other than end_turn) adds one error.
        """
        summary = StreamSummary()
        chunks: list[str] = []
        for line in stdout_text.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or not str(event.get("kind", "")).startswith("acp."):
                continue
            summary.event_count += 1
            if isinstance(event.get("session_id"), str):
                summary.session_id = event["session_id"]
            kind = event["kind"]
            if kind == UPDATE_EVENT:
                chunks.extend(_message_text(event.get("update")))
            elif kind == REFUSED_EVENT:
                tool_call = event["tool_call"] if isinstance(event.get("tool_call"), dict) else {}
                subject = tool_call.get("title") or event.get("request_id")
                summary.errors.append(f"{REFUSED_EVENT}: {subject}"[:500])
            elif kind == ERROR_EVENT:
                detail = event.get("detail")
                suffix = "" if detail is None else f": {json.dumps(detail, default=str)}"
                summary.errors.append(f"{event.get('code')}{suffix}"[:500])
        text = "".join(chunks).strip()
        if text:
            summary.final_message = text[-_FINAL_MESSAGE_CAP:]
        return summary


def _message_text(update: object) -> list[str]:
    if not isinstance(update, dict) or update.get("sessionUpdate") != "agent_message_chunk":
        return []
    content = update.get("content")
    if isinstance(content, dict) and content.get("type") == "text" \
            and isinstance(content.get("text"), str):
        return [content["text"]]
    return []


class _StdioTransport:
    """JSON lines over the runtime's stdin/stdout; EOF reads as disconnect."""

    def __init__(self, argv: list[str], *, cwd: Path, environment: dict[str, str]) -> None:
        try:
            self.process = subprocess.Popen(
                argv, cwd=cwd, env=environment, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True, encoding="utf-8")
        except OSError as exc:
            raise ACPError("acp.runtime_unavailable", str(exc)) from exc

    def send(self, message: dict) -> None:
        try:
            self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise ACPError("acp.disconnected", str(exc)) from exc

    def receive(self) -> str:
        line = self.process.stdout.readline()
        while line and not line.strip():
            line = self.process.stdout.readline()
        return line

    def close(self) -> None:
        try:
            self.process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class _DriverClient(ACPClient):
    """Records events as stdout JSON lines and refuses every permission."""

    sequence = 0
    session_id: str | None = None

    def _event(self, session_id, kind, **fields):
        self.sequence += 1
        if session_id is not None:
            self.session_id = session_id
        record = {**fields, "kind": kind, "at": utc_now(), "runtime": self.runtime_name,
                  "session_id": session_id, "sequence": self.sequence}
        sys.stdout.write(json.dumps(record, default=str) + "\n")
        sys.stdout.flush()

    def request_permission(self, request_id, params, *, ttl_seconds=86400, now=None):
        """Reply once with reject_once, or cancelled when it is not offered."""
        del ttl_seconds, now
        if request_id in self._permissions:
            return self._permissions[request_id]
        option = next((item for item in params.get("options") or ()
                       if isinstance(item, dict) and item.get("kind") == "reject_once"), None)
        outcome = ({"outcome": "selected", "optionId": option["optionId"]}
                   if option is not None else {"outcome": "cancelled"})
        # Recorded before the send, so a failed send is never answered twice.
        self._permissions[request_id] = outcome
        self._event(params.get("sessionId"), REFUSED_EVENT, request_id=request_id,
                    tool_call=deepcopy(params.get("toolCall")), outcome=outcome)
        self.transport.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome}})
        return outcome


def run_turn(client: ACPClient, *, cwd: Path, prompt: str) -> str:
    """Negotiate, open one session and run one prompt turn to its stop."""
    client.initialize()
    session_id = client.new_session(cwd=cwd).get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ACPError("acp.invalid_message", "session/new returned no sessionId")
    result = client.wait(client.prompt(session_id, [{"type": "text", "text": prompt}]))
    stop_reason = result.get("stopReason")
    client._event(session_id, STOP_EVENT, stop_reason=stop_reason)
    if stop_reason != "end_turn":
        raise ACPError(UNEXPECTED_STOP, stop_reason)
    return stop_reason


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if "--" not in values or values.index("--") == len(values) - 1:
        print("usage: python -m agentos.runner.acp --cwd DIR -- RUNTIME [ARG ...]",
              file=sys.stderr)
        return 64
    split = values.index("--")
    parser = argparse.ArgumentParser(prog=f"python -m {DRIVER_MODULE}")
    parser.add_argument("--cwd", required=True)
    options = parser.parse_args(values[:split])
    runtime = values[split + 1:]
    cwd = Path(options.cwd).resolve()
    prompt = sys.stdin.read()
    environment = dict(os.environ)
    client = _DriverClient(None, None, runtime_name=Path(runtime[0]).name, run_id=None)
    try:
        client.transport = _StdioTransport(runtime, cwd=cwd, environment=environment)
        run_turn(client, cwd=cwd, prompt=prompt)
        return 0
    except ACPError as exc:
        code, detail = exc.code, exc.detail
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        code, detail = "acp.invalid_message", f"{type(exc).__name__}: {exc}"
    finally:
        if client.transport is not None:
            client.transport.close()
    client._event(client.session_id, ERROR_EVENT, code=code, detail=detail)
    print(code, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
