"""Terminal client for the Work and Build Agent API contract (PX03).

Every `agentos work` command mirrors one MCP tool in agentos.mcp.TOOLS and
becomes exactly one authenticated Agent API request, built by the same code
the MCP transport uses (base URL, bearer token, path and body shaping). Like
MCP, this module holds no authority: it never reads the graph, never decides
who the actor is and never validates a mission rule. Every outcome, including
a refusal, is the API's response, reported as stable JSON and a fixed exit
code. Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import textwrap
import time
import urllib.error
import urllib.request
import uuid

from . import mcp
from .ids import ulid

SCHEMA = "agent-os.work-cli.v1"
API_VERSION = mcp.AGENT_API_PREFIX.rsplit("/", 1)[-1]
EXIT_CODES = {
    "success": 0, "usage": 2, "unauthenticated": 3, "stale_revision": 4,
    "not_found": 5, "server_rejection": 6, "unreachable": 7,
}
_HTTP_CODES = {401: "unauthenticated", 403: "unauthenticated",
               404: "not_found", 409: "stale_revision"}
#: Build states after which nothing changes without a new owner command.
TERMINAL_STATES = frozenset({"finished", "couldnt_finish", "stopped"})
MIN_WIDTH = 40
_RAW_LIMIT = 2000
_ALIASES = {"mission_id": "build_id"}
_ID_LABEL = re.compile(r"(?:^|_)(?:id|digest|cursor|url)$")
#: The fields a reader needs from a Build; JSON output keeps everything.
_BUILD_SUMMARY = ("id", "title", "state", "state_detail", "result_action",
                  "cost", "outcome_receipt")
#: Response keys without which a read is an unsupported schema.
_EXPECTED_KEYS = {
    "find": ("work", "pagination"),
    "follow": ("id", "state"),
    "result": ("id", "state"),
    "proof": ("format", "pack_digest"),
    "library-search": ("sections", "total", "hidden_by_default", "next_offset"),
    "library-show": ("id", "digest", "material_digest"),
    "library-attach": ("attachment_id", "already_attached"),
    "request-changes": ("head", "threads", "already_sent"),
}
_PROOF_FORMAT = "agentos-evidence-pack"


def _mirror(tool_name: str, summary: str, example: list[str], *,
            revision: str | None = None) -> dict:
    """Copy one MCP tool's routing at import time; never a second API table."""
    tool = mcp.TOOLS_BY_NAME[tool_name]
    schema = tool["inputSchema"]
    if revision is not None and revision not in tool["body_params"]:
        raise RuntimeError(f"{tool_name} declares no {revision} body field")
    return {
        "tool": tool_name, "summary": summary, "method": tool["method"],
        "path": tool["path"], "path_params": list(tool["path_params"]),
        "body_params": list(tool["body_params"]),
        "query_params": list(tool["query_params"]),
        "properties": dict(schema["properties"]),
        "required": list(schema["required"]),
        "write": tool["method"] != "GET", "revision_field": revision,
        "example": example,
    }


_BUILD = "01M3TCDWT3J85P2TP87V578XFS"
_WORK = "idea-" + _BUILD
_DECISION = "01M3TCDWT3J85P2TP87V578XFD"
COMMANDS = {
    "find": _mirror("list_work", "List one page of Work, newest first.",
                    ["--limit", "20"]),
    "show": _mirror("show_work", "Show one Work item and its revision.",
                    [_WORK]),
    "create": _mirror("create_work", "Create Work from text for a repository.",
                      ["--text", "Add a dark mode toggle", "--repo-root", "/srv/app"]),
    "revise": _mirror("revise_work", "Append a Work revision.",
                      [_WORK, "--revision", "sha256:abc", "--content", '{"title":"Dark mode"}'],
                      revision="base_revision_digest"),
    "follow": _mirror("show_build", "Poll a Build until it settles.",
                      [_BUILD, "--once"]),
    "result": _mirror("show_build", "Show a Build's result.", [_BUILD]),
    "proof": _mirror("evidence_pack", "Show a Build's evidence pack.", [_BUILD]),
    "decide": _mirror("handle_work", "Hand this exact Work revision to a Build.",
                      [_WORK, "--revision", "sha256:abc"], revision="revision_digest"),
    "answer": _mirror("answer_decision", "Answer an open Decision, optionally with a note.",
                      [_DECISION, "--choice", "revise", "--note", "Keep the old API"]),
    "request-changes": _mirror("request_build_changes",
                               "Send a Build's open review threads back as change requests.",
                               [_BUILD]),
    "reply": _mirror("reply", "Reply in a planning conversation.",
                     ["conversation-" + _BUILD, "--message", "Keep the old API"]),
    "recover": _mirror("retry_pipeline", "Resume verification of a stopped Build.",
                       [_BUILD]),
    "library-search": _mirror("library_sections", "Search authorized Library sections.",
                              ["--q", "release policy"]),
    "library-show": _mirror("library_section", "Show one exact Library section.",
                            ["a" * 32]),
    "library-attach": _mirror("attach_library_section", "Attach an exact Library section to Work.",
                              ["--section-id", "a" * 32, "--digest", "sha256:abc", "--target", _WORK]),
}


class CliFailure(Exception):
    """One reportable failure: a stable code, never a traceback."""

    def __init__(self, code: str, message: str, status: int | None = None,
                 payload: object = None) -> None:
        super().__init__(message)
        self.code, self.status, self.payload = code, status, payload


def _failure_document(command: str, failure: CliFailure) -> dict:
    document = {"schema": SCHEMA, "ok": False, "command": command,
                "code": failure.code, "status": failure.status,
                "message": str(failure), "payload": failure.payload}
    if failure.code == "stale_revision":
        document["current_revision"] = _current_revision(failure.payload)
    return document


def _current_revision(payload: object) -> object:
    """The server's current revision, when its conflict body names one."""
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    for source in (payload, detail if isinstance(detail, dict) else {}):
        for key in ("current_revision", "revision_digest", "revision"):
            if source.get(key) is not None:
                return source[key]
    return None


def _fail(stream, command: str, failure: CliFailure) -> int:
    _write(stream, json.dumps(_failure_document(command, failure), ensure_ascii=False))
    return EXIT_CODES[failure.code]


class _UsageParser(argparse.ArgumentParser):
    """Usage errors leave as one stable JSON line too, with exit code 2."""

    def error(self, message):
        _fail(sys.stderr, self.prog.rsplit(" ", 1)[-1], CliFailure("usage", message))
        raise SystemExit(EXIT_CODES["usage"])


def _json_value(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected JSON") from None


def _interval(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not 0 < value <= 3600:
        raise argparse.ArgumentTypeError("expected seconds in (0, 3600]")
    return value


_ARGUMENT_KINDS = {
    "string": {}, "integer": {"type": int}, "array": {"nargs": "+"},
    "boolean": {"action": "store_const", "const": True},
}


def _fields(spec: dict) -> list[str]:
    return spec["path_params"] + spec["body_params"] + spec["query_params"]


def _flag(spec: dict, field: str) -> str:
    return "--revision" if field == spec["revision_field"] else "--" + field.replace("_", "-")


def _add_command(commands, name: str, spec: dict) -> None:
    parser = commands.add_parser(name, help=f"{spec['summary']} (MCP {spec['tool']})")
    parser.add_argument("--json", action="store_true", dest="json_output")
    for field in spec["path_params"]:
        parser.add_argument(field, metavar=_ALIASES.get(field, field))
    for field in spec["body_params"] + spec["query_params"]:
        kind = spec["properties"][field].get("type")
        parser.add_argument(_flag(spec, field), dest=field, default=None,
                            required=field in spec["required"] and field != "request_id",
                            **_ARGUMENT_KINDS.get(kind, {"type": _json_value}))
    if spec["write"] and "request_id" not in _fields(spec):
        parser.add_argument("--request-id", dest="request_id", default=None,
                            help="reuse an id so a repeat replays instead of duplicating")
    if name == "follow":
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=_interval, default=2.0)


def add_cli(subparsers):
    work = subparsers.add_parser(
        "work", help="Work and Build commands over the Agent API (mirrors MCP)")
    commands = work.add_subparsers(dest="work_command", required=True,
                                   parser_class=_UsageParser)
    offline = commands.add_parser("capabilities", help="print the command matrix; no server")
    offline.add_argument("--json", action="store_true", dest="json_output")
    for name, spec in COMMANDS.items():
        _add_command(commands, name, spec)
    return work


def _capability(name: str, spec: dict) -> dict:
    fields = _fields(spec)
    required = [field for field in spec["required"] if field != "request_id"]
    optional = [field for field in fields if field not in required]
    optional += ["request_id"] if spec["write"] and "request_id" not in fields else []
    optional += ["once", "interval"] if name == "follow" else []
    return {
        "command": name, "method": spec["method"],
        "route": mcp.AGENT_API_PREFIX + spec["path"], "api_version": API_VERSION,
        "mcp_tool": spec["tool"], "offline": False, "summary": spec["summary"],
        "required_fields": [field for field in fields if field in required],
        "optional_fields": optional + ["json"],
        "revision_field": spec["revision_field"],
        "example_argv": ["agentos", "work", name, *spec["example"], "--json"],
    }


def capabilities() -> dict:
    rows = [{
        "command": "capabilities", "method": None, "route": None,
        "api_version": API_VERSION, "mcp_tool": None, "offline": True,
        "summary": "Print this command matrix without contacting a server.",
        "required_fields": [], "optional_fields": ["json"], "revision_field": None,
        "example_argv": ["agentos", "work", "capabilities", "--json"],
    }]
    rows += [_capability(name, spec) for name, spec in COMMANDS.items()]
    return {"schema": SCHEMA, "api_version": API_VERSION,
            "exit_codes": dict(EXIT_CODES), "commands": rows}


def build_request(name: str, values: dict) -> urllib.request.Request:
    """The one request for a command, shaped by mcp's own request builder."""
    spec = COMMANDS[name]
    arguments = {field: values[field] for field in _fields(spec)
                 if values[field] is not None}
    body_params, properties = spec["body_params"], spec["properties"]
    if spec["write"]:
        arguments["request_id"] = values["request_id"] or (
            str(uuid.uuid4()) if name == "library-attach" else ulid())
        body_params = list(dict.fromkeys([*body_params, "request_id"]))
        properties = {**properties, "request_id": mcp.STRING}
    tool = {"method": spec["method"], "path": spec["path"],
            "path_params": spec["path_params"], "body_params": body_params,
            "query_params": spec["query_params"],
            "inputSchema": {"properties": properties, "required": spec["required"]}}
    try:
        request = mcp._request_for(tool, arguments)
    except mcp.ToolCallError as exc:
        code = "unauthenticated" if "AGENTOS_AGENT_TOKEN" in str(exc) else "usage"
        raise CliFailure(code, str(exc)) from None
    if spec["write"]:
        # The Agent API replays a repeated key instead of applying it twice.
        request.add_header("Idempotency-Key", arguments["request_id"])
    return request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request):
    # Following a redirect would be a second request, possibly elsewhere.
    return urllib.request.build_opener(_NoRedirect()).open(request)


def _decoded(raw: bytes, status: int | None) -> object:
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        text = raw.decode("utf-8", errors="replace")[:_RAW_LIMIT]
        raise CliFailure("server_rejection", "Agent API response was not JSON",
                         status, {"raw": text}) from None


def _http_failure(exc: urllib.error.HTTPError) -> CliFailure:
    status, raw = exc.code, exc.read()
    exc.close()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        payload = {"raw": raw.decode("utf-8", errors="replace")[:_RAW_LIMIT]}
    error = payload.get("error") if isinstance(payload, dict) else None
    # A request id reused for a different body is a refusal, not a stale revision.
    code = ("server_rejection" if error == "idempotency_key_conflict"
            else _HTTP_CODES.get(status, "server_rejection"))
    return CliFailure(code, f"Agent API HTTP {status}: {error or 'error'}", status, payload)


def exchange(name: str, request, send) -> dict:
    """Perform exactly one request and return its supported JSON object."""
    try:
        with send(request) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        raise _http_failure(exc) from None
    except urllib.error.URLError as exc:
        raise CliFailure("unreachable", f"cannot reach the Agent API at "
                         f"{mcp.base_url()}: {exc.reason}") from None
    except OSError as exc:
        raise CliFailure("unreachable", f"cannot reach the Agent API at "
                         f"{mcp.base_url()}: {exc}") from None
    payload = _decoded(raw, status)
    if not isinstance(payload, dict):
        raise CliFailure("server_rejection", "Agent API response was not an object",
                         status, payload)
    return _validated(name, payload, status)


def _validated(name: str, payload: dict, status: int) -> dict:
    missing = [key for key in _EXPECTED_KEYS.get(name, ()) if key not in payload]
    if missing or (name == "proof" and payload["format"] != _PROOF_FORMAT):
        raise CliFailure("server_rejection", "unsupported Agent API response schema"
                         + (f"; missing {', '.join(missing)}" if missing else ""),
                         status, payload)
    return payload


def _call(name: str, values: dict, send) -> dict:
    return exchange(name, build_request(name, values), send)


def _follow(values: dict, send, sleep, out) -> dict | None:
    """Poll the Build read route with GET only; an interrupt keeps the last state."""
    last, shown = None, None
    try:
        while True:
            last = _call("follow", values, send)
            if not values["json_output"] and last["state"] != shown:
                shown = last["state"]
                _write(out, f"state: {shown}")
            state = last["state"].casefold().replace(" ", "_").replace("’", "").replace("'", "")
            if values["once"] or state in TERMINAL_STATES:
                return last
            sleep(values["interval"])
    except (KeyboardInterrupt, BrokenPipeError):
        return last


def _scalar(value: object) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, str):
        return value
    return "none" if value in ([], {}) else json.dumps(value, ensure_ascii=False)


def _flatten(value: object, label: str = ""):
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _flatten(item, f"{label}.{key}" if label else str(key))
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from _flatten(item, f"{label}[{index}]")
    else:
        yield label, _scalar(value)


def _wrapped(label: str, text: str, width: int) -> list[str]:
    line = f"{label}: {text}" if label else text
    if len(line) <= width:
        return [line]
    is_id = bool(_ID_LABEL.search(label.rsplit(".", 1)[-1])) and " " not in text
    if is_id:
        # An id is never broken: it moves to a line of its own instead.
        return [*textwrap.wrap(f"{label}:", width), text] if label else [text]
    return textwrap.wrap(line, width, subsequent_indent="  ", break_on_hyphens=False)


def render_human(name: str, data: object) -> str:
    width = max(MIN_WIDTH, shutil.get_terminal_size().columns)
    if name in ("follow", "result") and isinstance(data, dict):
        data = {key: data[key] for key in _BUILD_SUMMARY if key in data} or data
    lines = []
    for label, text in _flatten(data):
        lines += _wrapped(label, text, width)
    return "\n".join(lines)


def _write(stream, text: str) -> None:
    if stream.closed:
        raise BrokenPipeError("output stream is closed")
    stream.write(text + "\n")
    stream.flush()


def _silence(stream) -> None:
    """Keep interpreter shutdown from failing again on a closed pipe."""
    try:
        descriptor = stream.fileno()
    except (OSError, ValueError):
        return
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, descriptor)
    os.close(sink)


def _emit(out, err, name: str, data: object, as_json: bool) -> int:
    document = {"schema": SCHEMA, "ok": True, "command": name, "data": data}
    try:
        _write(out, json.dumps(document, ensure_ascii=False) if as_json
               else render_human(name, data))
    except BrokenPipeError:
        # stdout is gone; the last observed state stays visible on stderr.
        _silence(out)
        _write(err, json.dumps(document, ensure_ascii=False))
    return EXIT_CODES["success"]


def cli(args, *, send=None, sleep=time.sleep, stdout=None, stderr=None) -> int:
    out, err = stdout or sys.stdout, stderr or sys.stderr
    name, values = args.work_command, vars(args)
    send = send or _open
    try:
        if name == "capabilities":
            data = capabilities()
        elif name == "follow":
            data = _follow(values, send, sleep, out)
        else:
            data = _call(name, values, send)
    except CliFailure as failure:
        return _fail(err, name, failure)
    return _emit(out, err, name, data, args.json_output)
