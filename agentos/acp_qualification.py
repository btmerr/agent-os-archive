"""Record a qualification run of any stdio ACP runtime, and replay it.

``record --runtime-name NAME [--cwd DIR] [--out DIR] [--prompt TEXT] -- ARGV``
starts ARGV as an ACP v1 runtime, then drives one ``ACPClient`` over its
stdio. It negotiates (the runtime must advertise ``loadSession``), opens a
session and runs one prompt turn. The first permission request is held as a
tool interrupt and its digest is printed; it is approved only when the next
stdin line equals that digest, and the reply is then ``allow_once``. Any
other line, and every later request, is rejected, so the reply is
``reject_once`` or ``cancelled``. Nothing ever answers ``allow_always``.
After ``end_turn`` the runtime is stopped, started again, and the client
reconnects with ``session/load``.

Every client message, runtime line and operator line goes to
``transcript.jsonl``; the outcome goes to ``qualification.json``. The exit
status is 0 only when every step succeeded; otherwise ``failure`` names the
code. The interrupt history lives in an in-process graph that ends with the
run; nothing is written to disk. Without ``--out`` the recording goes to a new temporary directory, and
without ``--cwd`` the runtime works in that directory's ``workspace``.

``replay DIR`` re-drives a fresh client from ``transcript.jsonl`` alone. Each
client message must equal the recorded one and the rebuilt outcome must
equal ``qualification.json``; otherwise it exits 1 with
``acp.qualification.replay_diverged``. A faithful replay of a failed
qualification also exits 1, with the recorded failure code.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile

from . import tool_interrupts
from .agent_protocol import ACPClient, ACPError
from .runner.acp import UNEXPECTED_STOP, _StdioTransport

SCHEMA = "agentos.acp-qualification.v1"
TRANSCRIPT = "transcript.jsonl"
QUALIFICATION = "qualification.json"
RUN_ID = "acp-qualification"
OPERATOR = "operator"
DEFAULT_PROMPT = ("Create a file named acp-qualification.txt containing the word "
                  "qualified in the working directory, then finish.")

NOT_REQUESTED = "acp.qualification.permission_not_requested"
NOT_APPROVED = "acp.qualification.permission_not_approved"
NO_ALLOW_ONCE = "acp.qualification.allow_once_unavailable"
NOT_STREAMED = "acp.qualification.turn_not_streamed"
LOAD_UNSUPPORTED = "acp.load_session_unsupported"
DIVERGED = "acp.qualification.replay_diverged"
UPDATE = "acp.session.update"


class ReplayDiverged(Exception):
    """The client did something the recording does not show."""


def _plain(value):
    """The JSON form of ``value``, so a record compares equal after a round trip."""
    return json.loads(json.dumps(value, default=str))


class _QualifyingClient(ACPClient):
    """Asks the operator about the first permission; refuses every later one."""

    def __init__(self, graph, *, runtime_name, operator, announce):
        super().__init__(graph, None, runtime_name=runtime_name, run_id=RUN_ID)
        self.operator, self.announce = operator, announce
        self.phase = "setup"
        self.events = {}
        self.permissions = []

    def _event(self, session_id, kind, **fields):
        super()._event(session_id, kind, **fields)
        seen = {"kind": kind}
        update = fields.get("update")
        if kind == UPDATE and isinstance(update, dict):
            seen["update"] = update.get("sessionUpdate")
        if kind == "acp.permission.outcome":
            seen["request_id"] = fields["request_id"]
            for permission in self.permissions:
                if permission["request_id"] == fields["request_id"]:
                    permission["outcome"] = deepcopy(fields["outcome"])
        self.events.setdefault(self.phase, []).append(seen)

    def request_permission(self, request_id, params, *, ttl_seconds=86400, now=None):
        if request_id in self._permissions:
            return super().request_permission(request_id, params, ttl_seconds=ttl_seconds, now=now)
        held = super().request_permission(request_id, params, ttl_seconds=ttl_seconds, now=now)
        permission = {"request_id": request_id, "phase": self.phase,
                      "tool_call": deepcopy(params.get("toolCall")), "digest": held["digest"],
                      "options": deepcopy(params.get("options")), "decision": None,
                      "outcome": None, "interrupt_status": None}
        approve = False
        if not self.permissions:
            self.announce(permission)
            approve = self.operator() == held["digest"]
        self.permissions.append(permission)
        answered = tool_interrupts.answer(
            self.graph, held["interrupt_id"], answer_id=f"{RUN_ID}:{request_id}",
            choice="approve" if approve else "reject", actor=OPERATOR,
            digest=held["digest"] if approve else None)
        if answered.get("refused"):
            # Every held request gets exactly one reply, so a refused answer rejects.
            answered = tool_interrupts.answer(
                self.graph, held["interrupt_id"], answer_id=f"{RUN_ID}:{request_id}:reject",
                choice="reject", actor=OPERATOR)
        permission["decision"] = answered["status"]
        self.settle()
        permission["interrupt_status"] = tool_interrupts.state(
            self.graph, held["interrupt_id"])["status"]
        return held


def _check_turn(record):
    """Raise the first reason the prompt turn does not qualify."""
    if not any(event["kind"] == UPDATE for event in record["events"].get("turn", ())):
        raise ACPError(NOT_STREAMED)
    if not record["permissions"]:
        raise ACPError(NOT_REQUESTED)
    first = record["permissions"][0]
    if first["decision"] != "approved":
        raise ACPError(NOT_APPROVED, first["outcome"])
    kinds = {option.get("optionId"): option.get("kind")
             for option in first["options"] or () if isinstance(option, dict)}
    outcome = first["outcome"] or {}
    if outcome.get("outcome") != "selected" or kinds.get(outcome.get("optionId")) != "allow_once":
        raise ACPError(NO_ALLOW_ONCE, outcome)
    if record["stop_reason"] != "end_turn":
        raise ACPError(UNEXPECTED_STOP, record["stop_reason"])


def qualify(graph, header, connect, operator, announce=lambda permission: None) -> dict:
    """Run every qualification step; ``connect(n)`` starts connection n.

    Returns the plain record. Its ``failure`` names the first step that did
    not succeed, and ``passed`` is true only when none failed.
    """
    record = {"schema": SCHEMA, **{key: header[key] for key in
                                   ("runtime_name", "argv", "cwd", "prompt")},
              "agent_info": None, "agent_capabilities": None, "session_id": None,
              "stop_reason": None, "completed_steps": [], "permissions": [], "events": {},
              "passed": False, "failure": None}
    client = _QualifyingClient(graph, runtime_name=header["runtime_name"],
                               operator=operator, announce=announce)
    record["permissions"], record["events"] = client.permissions, client.events
    steps = record["completed_steps"]
    try:
        client.transport = connect(1)
        client.initialize()
        record["agent_info"] = client.agent_info
        record["agent_capabilities"] = client.capabilities
        if client.capabilities.get("loadSession") is not True:
            raise ACPError(LOAD_UNSUPPORTED)
        steps.append("initialize")
        session_id = client.new_session(cwd=header["cwd"]).get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise ACPError("acp.invalid_message", "session/new returned no sessionId")
        record["session_id"] = session_id
        steps.append("session/new")
        client.phase = "turn"
        turn = client.prompt(session_id, [{"type": "text", "text": header["prompt"]}])
        record["stop_reason"] = client.wait(turn).get("stopReason")
        _check_turn(record)
        steps.extend(("session/prompt", "permission", "end_turn"))
        client.transport.close()
        client.phase = "load"
        client.transport = None
        replacement = connect(2)
        client.reconnect(replacement, session_id, cwd=header["cwd"])
        steps.append("session/load")
        record["passed"] = True
    except ACPError as exc:
        record["failure"] = {"code": exc.code, "detail": exc.detail}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        record["failure"] = {"code": "acp.invalid_message",
                             "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        if client.transport is not None:
            client.transport.close()
    return _plain(record)


class _RecordingTransport:
    """A runtime process whose traffic is appended to the transcript."""

    def __init__(self, entries, connection, *, argv, cwd):
        self.entries, self.connection = entries, connection
        self.entries.append({"kind": "start", "connection": connection})
        try:
            self.inner = _StdioTransport(argv, cwd=Path(cwd), environment=dict(os.environ))
        except ACPError as exc:
            self.entries[-1]["error"] = exc.detail
            raise

    def send(self, message):
        entry = {"kind": "send", "connection": self.connection, "message": _plain(message)}
        self.entries.append(entry)
        try:
            self.inner.send(message)
        except ACPError as exc:
            entry["error"] = exc.detail
            raise

    def receive(self):
        line = self.inner.receive()
        entry = {"kind": "receive", "connection": self.connection}
        if not line:
            entry["eof"] = True
        else:
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if isinstance(message, dict):
                entry["message"] = message
            else:
                entry["line"] = line.rstrip("\r\n")
        self.entries.append(entry)
        return line

    def close(self):
        self.inner.close()


class _Replay:
    """Serves the recorded side of a transcript and checks the client's side."""

    def __init__(self, entries):
        self.entries = entries
        self.position = 0
        self.divergence = None

    def take(self, kind, connection=None):
        if self.divergence is not None:
            raise ReplayDiverged(self.divergence)
        entry = self.entries[self.position] if self.position < len(self.entries) else None
        if (not isinstance(entry, dict) or entry.get("kind") != kind
                or connection is not None and entry.get("connection") != connection):
            # Line 1 of the transcript is the header.
            self.diverge(f"line {self.position + 2}: expected {kind} on connection "
                         f"{connection}, recorded {json.dumps(entry)[:300]}")
        self.position += 1
        return entry

    def diverge(self, detail):
        self.divergence = self.divergence or detail
        raise ReplayDiverged(self.divergence)

    def connect(self, connection):
        entry = self.take("start", connection)
        if "error" in entry:
            raise ACPError("acp.runtime_unavailable", entry["error"])
        return _ReplayTransport(self, connection)

    def operator(self):
        return self.take("operator").get("line")


class _ReplayTransport:
    def __init__(self, replay, connection):
        self.replay, self.connection = replay, connection

    def send(self, message):
        entry = self.replay.take("send", self.connection)
        if entry.get("message") != _plain(message):
            self.replay.diverge(f"line {self.replay.position + 1}: client sent "
                                f"{json.dumps(_plain(message))[:300]}")
        if "error" in entry:
            raise ACPError("acp.disconnected", entry["error"])

    def receive(self):
        entry = self.replay.take("receive", self.connection)
        if entry.get("eof"):
            return ""
        return deepcopy(entry["message"]) if "message" in entry else entry.get("line", "")

    def close(self):
        pass


def _run(header, connect, operator, announce=lambda permission: None):
    from .memory_graph import MemoryGraph
    return qualify(MemoryGraph(), header, connect, operator, announce)


def _write_json_lines(path, rows):
    path.write_text("".join(json.dumps(row, sort_keys=True, default=str) + "\n" for row in rows),
                    encoding="utf-8")


def _announce(permission):
    tool_call = permission["tool_call"] or {}
    print(f"acp-qualification: permission requested for {json.dumps(tool_call.get('title'))}",
          flush=True)
    print(f"acp-qualification: tool call {json.dumps(tool_call, sort_keys=True)}", flush=True)
    print(f"acp-qualification: digest {permission['digest']}", flush=True)
    print("acp-qualification: enter the digest to allow this call once; "
          "any other line rejects it", flush=True)


def record(*, runtime_name, argv, out=None, cwd=None, prompt=DEFAULT_PROMPT,
           stdin=None) -> tuple[int, Path, dict]:
    """Record one qualification run into ``out``; returns (status, out, record)."""
    stdin = sys.stdin if stdin is None else stdin
    out_dir = (Path(out) if out else Path(tempfile.mkdtemp(prefix="acp-qualification-"))).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if (out_dir / TRANSCRIPT).exists() or (out_dir / QUALIFICATION).exists():
        raise FileExistsError(f"{out_dir} already holds a recording")
    if cwd is None:
        cwd = out_dir / "workspace"
        cwd.mkdir(exist_ok=True)
    header = {"kind": "header", "schema": SCHEMA, "runtime_name": runtime_name,
              "argv": list(argv), "cwd": Path(cwd).resolve().as_posix(), "prompt": prompt}
    entries = []

    def connect(connection):
        return _RecordingTransport(entries, connection, argv=header["argv"], cwd=header["cwd"])

    def operator():
        line = stdin.readline()
        line = line[:-2] if line.endswith("\r\n") else line.removesuffix("\n")
        entries.append({"kind": "operator", "line": line})
        return line

    try:
        result = _run(header, connect, operator, _announce)
    finally:
        _write_json_lines(out_dir / TRANSCRIPT, [header, *entries])
    (out_dir / QUALIFICATION).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n",
                                         encoding="utf-8")
    return (0 if result["passed"] else 1), out_dir, result


def replay(directory) -> tuple[int, dict]:
    """Re-drive a fresh client from a recording; returns (status, verdict)."""
    directory = Path(directory)
    try:
        recorded = json.loads((directory / QUALIFICATION).read_text(encoding="utf-8"))
        if not isinstance(recorded, dict):
            raise ValueError("qualification.json must hold a JSON object")
        rows = []
        for number, line in enumerate(
                (directory / TRANSCRIPT).read_text(encoding="utf-8").splitlines(), start=1):
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError(f"transcript.jsonl line {number} must hold a JSON object")
            rows.append(entry)
        header = rows[0]
        if not isinstance(header, dict) or header.get("kind") != "header" \
                or header.get("schema") != SCHEMA:
            raise ValueError("transcript has no header")
    except (OSError, ValueError, IndexError) as exc:
        return 1, {"code": DIVERGED, "detail": f"{type(exc).__name__}: {exc}"}
    source = _Replay(rows[1:])
    try:
        rebuilt = _run(header, source.connect, source.operator)
    except (ReplayDiverged, KeyError, TypeError) as exc:
        rebuilt = None
        source.divergence = source.divergence or f"{type(exc).__name__}: {exc}"
    detail = source.divergence
    if detail is None and source.position != len(source.entries):
        detail = f"line {source.position + 2}: recorded entries the client never reached"
    if detail is None and rebuilt != recorded:
        keys = sorted(key for key in set(rebuilt) | set(recorded)
                      if rebuilt.get(key) != recorded.get(key))
        detail = f"rebuilt record differs in {', '.join(keys)}"
    if detail is not None:
        return 1, {"code": DIVERGED, "detail": detail}
    failure = recorded.get("failure")
    return (0 if recorded.get("passed") else 1), {
        "code": "acp.qualification.replay_matched", "passed": recorded.get("passed"),
        "failure": failure}


def _parser():
    parser = argparse.ArgumentParser(prog="python3 -m agentos.acp_qualification")
    commands = parser.add_subparsers(dest="command", required=True)
    recorder = commands.add_parser("record", usage=(
        "%(prog)s --runtime-name NAME [--cwd DIR] [--out DIR] [--prompt TEXT] -- ARGV"))
    recorder.add_argument("--runtime-name", required=True)
    recorder.add_argument("--cwd")
    recorder.add_argument("--out")
    recorder.add_argument("--prompt", default=DEFAULT_PROMPT)
    replayer = commands.add_parser("replay")
    replayer.add_argument("directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    runtime = []
    if "--" in values:
        split = values.index("--")
        values, runtime = values[:split], values[split + 1:]
    options = _parser().parse_args(values)
    if options.command == "replay":
        status, verdict = replay(options.directory)
        print(json.dumps(verdict, sort_keys=True, default=str))
        if status:
            print((verdict.get("failure") or {}).get("code") or verdict["code"], file=sys.stderr)
        return status
    if not runtime:
        print("usage: python3 -m agentos.acp_qualification record --runtime-name NAME "
              "[--cwd DIR] [--out DIR] [--prompt TEXT] -- ARGV", file=sys.stderr)
        return 64
    try:
        status, out_dir, result = record(runtime_name=options.runtime_name, argv=runtime,
                                         out=options.out, cwd=options.cwd, prompt=options.prompt)
    except FileExistsError as exc:
        print(f"acp-qualification: {exc}", file=sys.stderr)
        return 64
    print(json.dumps({"out": out_dir.as_posix(), "passed": result["passed"],
                      "failure": result["failure"]}, sort_keys=True, default=str))
    if status:
        print(result["failure"]["code"], file=sys.stderr)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
