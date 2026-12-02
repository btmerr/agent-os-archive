"""Which Work and Build operations each client supports, read from code.

A row is one Work or Build operation: a route whose first segment after the
API version is ``work``, ``builds`` or ``missions`` (a Build is a Mission
record). Support comes from each client's own contract source and is never
typed here:

- authenticated HTTP: the agent rows of ``agentos/server.py`` ``_GET_ROUTES``
  and ``_POST_ROUTES``;
- MCP: the method and path of each ``agentos/mcp.py`` tool;
- terminal: ``agentos/work_cli.py`` ``capabilities()`` (``agentos work``);
- web: the ``/api/v1`` requests in ``agentos/web/work*.js``;
- iOS: the ``APIClient`` get and post calls under ``apps/ios/AgentOS``.

Every client request must name a route the server dispatches; otherwise the
matrix refuses to render. Each client must support at least one operation.

``python3 -m agentos.work_contract_matrix --write`` renders
``docs/WORK_BUILD_CAPABILITIES.md``; ``--check`` exits 1 when the committed
page differs. Both read files only: no network and no running service.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import json
from pathlib import Path
import re
import shlex
import sys
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = "docs/WORK_BUILD_CAPABILITIES.md"
WRITE_COMMAND = "python3 -m agentos.work_contract_matrix --write"
CLIENTS = ("http", "mcp", "terminal", "web", "ios")
CLIENT_TITLES = {"http": "Authenticated HTTP", "mcp": "MCP", "terminal": "Terminal",
                 "web": "Web", "ios": "iOS"}
RESOURCES = frozenset({"work", "builds", "missions"})
WEB_SOURCES = "agentos/web/work*.js"
IOS_SOURCES = "apps/ios/AgentOS"
IOS_CLIENT = "apps/ios/AgentOS/API/APIClient.swift"

_PREFIX = re.compile(r"/api/(agent/)?(v\d+)(/[^?#]*)?")
_CLEAN_PATH = re.compile(r"(?:/[A-Za-z0-9_.*-]+)+")
_ALTERNATION = re.compile(r"\(([^()]*\|[^()]*)\)")
_GROUP = re.compile(r"\((?!\?)[^()]*\)")
_PLACEHOLDER = re.compile(r"\{[^}]+\}")


class MatrixError(AssertionError):
    """The client evidence cannot yield a truthful matrix."""


@dataclass(frozen=True, order=True)
class Call:
    """One client's request for one route, and where the evidence lives."""

    method: str
    path: str
    client: str
    prefix: str
    name: str
    source: str
    example: str


@dataclass(frozen=True)
class Evidence:
    """Everything the page is rendered from."""

    served: frozenset[tuple[str, str, str]]
    calls: tuple[Call, ...]
    versions: tuple[tuple[str, str, str], ...]


def api_label(prefix: str) -> str:
    """``/api/agent/v1`` -> ``Agent API v1``; ``/api/v1`` -> ``Product API v1``."""
    match = _PREFIX.fullmatch(prefix)
    if match is None:
        raise MatrixError(f"not an API prefix: {prefix}")
    return f"{'Agent' if match.group(1) else 'Product'} API {match.group(2)}"


def split_route(route: str) -> tuple[str, str] | None:
    """``/api/v1/work/*?limit=1`` -> (``/api/v1``, ``/work/*``) for a Work or Build route."""
    match = _PREFIX.match(route)
    if match is None or not match.group(3):
        return None
    path = match.group(3)
    if path.strip("/").split("/")[0] not in RESOURCES:
        return None
    if not _CLEAN_PATH.fullmatch(path):
        raise MatrixError(f"unrecognized Work or Build route shape: {route}")
    return route[:match.start(3)], path


def display(path: str) -> str:
    """Name each ``*`` segment after the segment before it: ``/work/*`` -> ``/work/{work_id}``."""
    segments = path.split("/")
    for index, segment in enumerate(segments):
        if segment == "*":
            noun = segments[index - 1].replace("-", "_")
            segments[index] = "{" + (noun[:-1] if noun.endswith("s") else noun) + "_id}"
    return "/".join(segments)


def _read(root: Path, overrides: Mapping[str, str], relative: str) -> str:
    if relative in overrides:
        return overrides[relative]
    return (root / relative).read_text(encoding="utf-8")


def _string_end(text: str, start: int) -> int:
    """Index just past the quoted text that opens at ``text[start]``."""
    quote, index = text[start], start + 1
    while index < len(text) and text[index] != quote:
        index += 2 if text[index] == "\\" else 1
    return index + 1


def _closing(text: str, opening: int) -> int:
    """Index just past the parenthesis that closes ``text[opening]``; skips quoted text."""
    depth, index = 0, opening
    while index < len(text):
        char = text[index]
        if char in "'\"`":
            index = _string_end(text, index)
            continue
        depth += (char == "(") - (char == ")")
        index += 1
        if depth == 0:
            return index
    raise MatrixError(f"unbalanced parenthesis at offset {opening}")


# -- server -----------------------------------------------------------------

def _expand(pattern: str) -> list[str]:
    match = _ALTERNATION.search(pattern)
    if match is None:
        return [_GROUP.sub("*", pattern)]
    return [route for choice in match.group(1).split("|")
            for route in _expand(pattern[:match.start()] + choice + pattern[match.end():])]


def _pattern_text(pattern: object) -> str:
    if isinstance(pattern, re.Pattern):
        return pattern.pattern
    if isinstance(pattern, str):
        return pattern
    suffix, contains = getattr(pattern, "suffix", None), getattr(pattern, "contains", None)
    if not isinstance(suffix, str) or not isinstance(contains, str):
        raise MatrixError(f"unsupported route pattern: {pattern!r}")
    return (contains if contains.startswith("/api/") else "/api/v1" + contains) + "*" + suffix


def served_routes() -> frozenset[tuple[str, str, str]]:
    """(prefix, method, path) for every Work or Build route the server dispatches."""
    server = importlib.import_module("agentos.server")
    served = set()
    for method, pattern, _handler, _auth in (*server._GET_ROUTES, *server._POST_ROUTES):
        for route in _expand(_pattern_text(pattern)):
            parts = split_route(route)
            if parts is not None:
                served.add((parts[0], method, parts[1]))
    return frozenset(served)


def _mcp_body(method: str, path: str) -> str:
    from . import mcp
    for tool in mcp.TOOLS:
        if (tool["method"], _PLACEHOLDER.sub("*", tool["path"])) == (method, path):
            required = tool["inputSchema"]["required"]
            return json.dumps({field: f"<{field}>" for field in tool["body_params"]
                               if field in required}, ensure_ascii=False)
    return ""


def http_calls(served: frozenset[tuple[str, str, str]]) -> list[Call]:
    """The bearer-authenticated Agent API routes, with a curl example each."""
    from . import mcp
    calls = []
    for prefix, method, path in sorted(served):
        if prefix != mcp.AGENT_API_PREFIX:
            continue
        command = 'curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN"'
        if method == "POST":
            body = _mcp_body(method, path)
            command += (' -X POST -H "Content-Type: application/json" -d '
                        + (f"'{body}'" if body else "@request.json"))
        calls.append(Call(method, path, "http", prefix, f"{method} {prefix}{display(path)}",
                          "agentos/server.py", f'`{command} "$AGENTOS_URL{prefix}{display(path)}"`'))
    return calls


# -- MCP and terminal ---------------------------------------------------------

def mcp_calls() -> list[Call]:
    """One call per MCP tool whose route is a Work or Build route."""
    from . import mcp
    calls = []
    for tool in mcp.TOOLS:
        parts = split_route(mcp.AGENT_API_PREFIX + _PLACEHOLDER.sub("*", tool["path"]))
        if parts is None:
            continue
        arguments = {field: f"<{field}>" for field in tool["inputSchema"]["required"]}
        example = "`" + json.dumps({"name": tool["name"], "arguments": arguments}, ensure_ascii=False) + "`"
        calls.append(Call(tool["method"], parts[1], "mcp", parts[0], tool["name"],
                          "agentos/mcp.py", example))
    return calls


def terminal_calls() -> list[Call]:
    """One call per ``agentos work`` command whose route is a Work or Build route."""
    from . import work_cli
    calls = []
    for row in work_cli.capabilities()["commands"]:
        parts = split_route(_PLACEHOLDER.sub("*", row["route"] or ""))
        if parts is None:
            continue
        calls.append(Call(row["method"], parts[1], "terminal", parts[0],
                          f"agentos work {row['command']}", "agentos/work_cli.py",
                          f"`{shlex.join(row['example_argv'])}`"))
    return calls


# -- web ------------------------------------------------------------------------

_JS_CALL = re.compile(r"\b[\w.]+\(\s*([`'\"])/api/")
_JS_NAME = re.compile(r"function\s+(\w+)|(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^()]*\)|\w+)\s*=>")
_JS_INTERPOLATION = re.compile(r"\$\{([^{}]*)\}")
_JS_POST = re.compile(r"method:\s*['\"]POST['\"]")
# A module-local helper that prefixes one route and posts when given a body.
_JS_BASE_HELPER = re.compile(
    r"const\s+(?P<base>\w+)\s*=\s*`(?P<route>/api/[^`]*)`;\s*"
    r"const\s+(?P<helper>\w+)\s*=\s*async\s*\((?P<path>\w+),\s*(?P<body>\w+)\)\s*=>\s*\{\s*"
    r"const\s+\w+\s*=\s*await\s+fetch\((?P=base)\s*\+\s*(?P=path),\s*(?P=body)\s*===\s*undefined"
    r"\s*\?\s*\{\}\s*:\s*\{\s*method:\s*'POST'")


def _js_enclosing(text: str, position: int) -> tuple[str, int]:
    found = None
    for match in _JS_NAME.finditer(text, 0, position):
        found = match
    if found is None:
        return "(module)", 0
    return found.group(1) or found.group(2), found.start()


def _js_values(expression: str, scope: str, module: str) -> list[str] | None:
    """Expand ``${name}`` bound to a lookup in a module-level string table."""
    if not re.fullmatch(r"\w+", expression):
        return None
    binding = re.search(rf"const\s+{expression}\s*=\s*([^;]*);", scope)
    if binding is None:
        return None
    values = []
    for table in re.findall(r"\b([A-Z][A-Z0-9_]+)\s*\[", binding.group(1)):
        body = re.search(rf"const\s+{table}\s*=\s*\{{([^}}]*)\}}", module)
        if body:
            values += re.findall(r"\w+\s*:\s*['\"]([^'\"]+)['\"]", body.group(1))
    return sorted(set(values)) or None


def _js_routes(literal: str, scope: str, module: str) -> list[str]:
    """Route variants of one JS string or template literal; a query suffix is dropped."""
    routes = [""]
    for index, piece in enumerate(_JS_INTERPOLATION.split(literal)):
        if index % 2 == 0:
            routes = [route + piece for route in routes]
        elif routes[0].endswith("/"):
            values = _js_values(piece.strip(), scope, module) or ["*"]
            routes = [route + value for route in routes for value in values]
    return [route.split("?", 1)[0] for route in routes]


def _web(source: str, name: str, routes: list[str], method: str) -> list[Call]:
    calls = []
    for route in routes:
        parts = split_route(route)
        if parts is not None:
            calls.append(Call(method, parts[1], "web", parts[0], name, source, f"`{name}` in `{source}`"))
    return calls


def _js_direct_calls(source: str, text: str) -> list[Call]:
    """Calls whose first argument is an absolute ``/api/`` literal."""
    calls = []
    for match in _JS_CALL.finditer(text):
        quote = match.start(1)
        literal = text[quote + 1:_string_end(text, quote) - 1]
        opening = text.index("(", match.start())
        name, start = _js_enclosing(text, match.start())
        method = "POST" if _JS_POST.search(text[opening:_closing(text, opening)]) else "GET"
        calls += _web(source, name, _js_routes(literal, text[start:match.start()], text), method)
    return calls


def _js_helper_calls(source: str, text: str) -> list[Call]:
    """Calls through a local helper that prefixes a route and posts when given a body."""
    calls = []
    for helper in _JS_BASE_HELPER.finditer(text):
        name = _js_enclosing(text, helper.start())[0]
        call = re.compile(rf"\b{helper.group('helper')}\(\s*([`'\"])/")
        for match in call.finditer(text, helper.end()):
            end = _string_end(text, match.start(1))
            rest = text[end:_closing(text, text.index("(", match.start())) - 1]
            method = "POST" if rest.strip().startswith(",") else "GET"
            route = helper.group("route") + text[match.start(1) + 1:end - 1]
            calls += _web(source, name, _js_routes(route, "", text), method)
    return calls


def web_calls(root: Path, overrides: Mapping[str, str]) -> list[Call]:
    """Work and Build requests in the consumer web modules."""
    calls = []
    for path in sorted(root.glob(WEB_SOURCES)):
        source = path.relative_to(root).as_posix()
        text = _read(root, overrides, source)
        calls += _js_direct_calls(source, text) + _js_helper_calls(source, text)
    return calls


# -- iOS ------------------------------------------------------------------------

_SWIFT_CALL = re.compile(r"(?:\bclient\.|(?<![\w.]))(get|getList|post)\(\s*\"")
_SWIFT_FUNC = re.compile(r"\bfunc\s+(\w+)\s*(?:<[^>]*>)?\(")
_SWIFT_NAMESPACE = re.compile(r"case\s+\.(agent|product):\s*\"(/api/[^\"]*?)/?\"")


def ios_namespaces(text: str) -> dict[str, str]:
    """``APIClient.Namespace`` prefixes, read from the client source."""
    found = dict(_SWIFT_NAMESPACE.findall(text))
    if set(found) != {"agent", "product"}:
        raise MatrixError(f"{IOS_CLIENT}: Namespace prefixes not found")
    return found


def _swift_literal(text: str, start: int) -> list[tuple[bool, str]]:
    """Pieces of the Swift string literal at ``text[start]``: (is_interpolation, text)."""
    pieces, index, chunk = [], start + 1, ""
    while text[index] != '"':
        if text.startswith("\\(", index):
            end = _closing(text, index + 1)
            pieces += [(False, chunk), (True, text[index + 2:end - 1])]
            chunk, index = "", end
            continue
        chunk += text[index]
        index += 1
    return pieces + [(False, chunk)]


def _swift_enum_values(type_name: str, swift: str) -> list[str]:
    body = re.search(rf"enum\s+{type_name}\s*:\s*String\s*\{{(.*?)\n\s*\}}", swift, re.DOTALL)
    values = []
    for line in re.findall(r"\bcase\s+([^\n]+)", body.group(1) if body else ""):
        for item in line.split(","):
            raw = re.fullmatch(r"\s*(\w+)\s*(?:=\s*\"([^\"]*)\")?\s*", item)
            if raw:
                values.append(raw.group(2) or raw.group(1))
    return values


def _swift_values(expression: str, signature: str, swift: str) -> list[str]:
    """Expand ``\\(name.rawValue)`` over the String enum the parameter is typed as."""
    match = re.fullmatch(r"(\w+)\.rawValue", expression.strip())
    typed = match and re.search(rf"\b{match.group(1)}\s*:\s*(\w+)", signature)
    return (typed and _swift_enum_values(typed.group(1), swift)) or ["*"]


def _swift_enclosing(text: str, position: int) -> tuple[str, str]:
    found = None
    for match in _SWIFT_FUNC.finditer(text, 0, position):
        found = match
    if found is None:
        return "(file)", ""
    opening = found.end() - 1
    return found.group(1), text[opening:_closing(text, opening)]


def _swift_paths(pieces: list[tuple[bool, str]], signature: str, swift: str) -> list[str]:
    paths = [""]
    for interpolated, piece in pieces:
        values = _swift_values(piece, signature, swift) if interpolated else [piece]
        paths = [path + value for path in paths for value in values]
    return paths


def ios_calls(root: Path, overrides: Mapping[str, str]) -> list[Call]:
    """Work and Build requests the native app sends through ``APIClient``."""
    texts = {path.relative_to(root).as_posix(): "" for path in sorted((root / IOS_SOURCES).rglob("*.swift"))}
    texts = {source: _read(root, overrides, source) for source in texts}
    namespaces, swift, calls = ios_namespaces(texts[IOS_CLIENT]), "\n".join(texts.values()), []
    for source, text in texts.items():
        for match in _SWIFT_CALL.finditer(text):
            opening = text.index("(", match.start())
            product = re.search(r"namespace:\s*\.product|agent:\s*false", text[opening:_closing(text, opening)])
            prefix = namespaces["product" if product else "agent"]
            name, signature = _swift_enclosing(text, match.start())
            method = "POST" if match.group(1) == "post" else "GET"
            for path in _swift_paths(_swift_literal(text, match.end() - 1), signature, swift):
                parts = split_route(f"{prefix}/{path}")
                if parts is not None:
                    calls.append(Call(method, parts[1], "ios", parts[0], name, source, f"`{name}` in `{source}`"))
    return calls


# -- evidence and page ------------------------------------------------------------

def _versions(calls: Sequence[Call], ios_prefixes: Mapping[str, str]) -> tuple[tuple[str, str, str], ...]:
    from . import mcp, work_cli
    server = importlib.import_module("agentos.server")
    web = sorted({f"{api_label(call.prefix)} (`{call.prefix}`)" for call in calls if call.client == "web"})
    exits = ", ".join(f"{name} {code}" for name, code in work_cli.EXIT_CODES.items())
    protocols = ", ".join(sorted(mcp.SUPPORTED_PROTOCOL_VERSIONS))
    return (
        ("http", "`agentos/server.py` `_GET_ROUTES`, `_POST_ROUTES` (agent rows)",
         f"{api_label(server.AGENT_API_PREFIX)} (`{server.AGENT_API_PREFIX}`), bearer token"),
        ("mcp", "`agentos/mcp.py` `TOOLS`",
         f"server version {mcp.SERVER_VERSION}; protocol {protocols} (default "
         f"{mcp.DEFAULT_PROTOCOL_VERSION}); calls {api_label(mcp.AGENT_API_PREFIX)}"),
        ("terminal", "`agentos/work_cli.py` `capabilities()`",
         f"output schema `{work_cli.SCHEMA}`; calls Agent API {work_cli.API_VERSION}; exit codes {exits}"),
        ("web", f"`{WEB_SOURCES}` requests", "; ".join(web)),
        ("ios", f"`{IOS_SOURCES}` `APIClient` get and post calls",
         "; ".join(f"{name} namespace {api_label(prefix)} (`{prefix}`)"
                   for name, prefix in sorted(ios_prefixes.items()))),
    )


def collect(root: Path = REPO_ROOT, overrides: Mapping[str, str] | None = None) -> Evidence:
    """Read every client's contract source; ``overrides`` replaces file text (tests)."""
    overrides = overrides or {}
    served = served_routes()
    calls = (http_calls(served) + mcp_calls() + terminal_calls()
             + web_calls(root, overrides) + ios_calls(root, overrides))
    ios_prefixes = ios_namespaces(_read(root, overrides, IOS_CLIENT))
    return Evidence(served, tuple(sorted(set(calls))), _versions(calls, ios_prefixes))


def verify(evidence: Evidence) -> None:
    """Every request names a served route and every client supports something."""
    for call in evidence.calls:
        if (call.prefix, call.method, call.path) not in evidence.served:
            raise MatrixError(
                f"{CLIENT_TITLES[call.client]} {call.name} in {call.source} calls "
                f"{call.method} {call.prefix}{call.path}, which agentos/server.py does not dispatch")
    missing = [client for client in CLIENTS if not any(call.client == client for call in evidence.calls)]
    if missing:
        raise MatrixError("missing client coverage: " + ", ".join(missing))


HEADER = f"""# Work and Build capabilities

DO NOT HAND EDIT. `agentos/work_contract_matrix.py` renders this page from
each client's contract source, and `tests/test_docs_consistency.py` fails when
the page and the code differ. Regenerate with:

`{WRITE_COMMAND}`

`python3 -m agentos.work_contract_matrix --check` compares without writing.
Both commands read files only. They need no network and no running service.

A row is one Work or Build operation: a route under `work`, `builds` or
`missions` (a Build is a Mission record). A cell names the API version that
the client calls. "no" means the client's contract source has no request for
that route. Request and response bodies are in `docs/AGENT_API.md` and
`docs/MCP.md`.
"""


def _operations(evidence: Evidence) -> list[tuple[str, str, list[Call]]]:
    grouped: dict[tuple[str, str], list[Call]] = {}
    for call in evidence.calls:
        grouped.setdefault((call.path, call.method), []).append(call)
    return [(method, path, calls) for (path, method), calls in sorted(grouped.items())]


def _support_row(method: str, path: str, calls: Sequence[Call]) -> str:
    cells = [", ".join(sorted({api_label(call.prefix) for call in calls if call.client == client})) or "no"
             for client in CLIENTS]
    return f"| `{method} {display(path)}` | " + " | ".join(cells) + " |"


def render(evidence: Evidence) -> str:
    """The page, byte for byte, from the evidence."""
    verify(evidence)
    operations = _operations(evidence)
    lines = [HEADER, "## Clients and contract versions", "",
             "| Client | Contract source | Versions |", "| --- | --- | --- |"]
    lines += [f"| {CLIENT_TITLES[client]} | {source} | {text} |" for client, source, text in evidence.versions]
    lines += ["", "## Support", "", "| Operation | " + " | ".join(CLIENT_TITLES[c] for c in CLIENTS) + " |",
              "| --- |" + " --- |" * len(CLIENTS)]
    lines += [_support_row(method, path, calls) for method, path, calls in operations]
    counts = ", ".join(f"{CLIENT_TITLES[client]} {sum(any(c.client == client for c in calls) for *_, calls in operations)}"
                       for client in CLIENTS)
    lines += ["", f"{len(operations)} operations. Supported per client: {counts}.", "", "## Examples"]
    for method, path, calls in operations:
        lines += ["", f"### `{method} {display(path)}`", ""]
        lines += [f"- {CLIENT_TITLES[call.client]} ({api_label(call.prefix)}): {call.example}"
                  for call in sorted(calls, key=lambda c: (CLIENTS.index(c.client), c.name, c.source, c.example))]
    return "\n".join(lines) + "\n"


def stale_reason(committed: str, evidence: Evidence | None = None) -> str | None:
    """Why the committed page is not the rendered page, or None when it is."""
    expected = render(evidence or collect())
    if committed == expected:
        return None
    for number, (have, want) in enumerate(zip(committed.splitlines(), expected.splitlines()), 1):
        if have != want:
            return f"{DOC_PATH} line {number} differs from the code (expected {want!r}); {WRITE_COMMAND}"
    return (f"{DOC_PATH} has {len(committed.splitlines())} lines but the code renders "
            f"{len(expected.splitlines())}; {WRITE_COMMAND}")


def main(argv: Sequence[str] | None = None) -> int:
    """``--write`` renders the page; ``--check`` exits 1 when it is stale."""
    args = list(sys.argv[1:] if argv is None else argv)
    usage = "usage: python3 -m agentos.work_contract_matrix [--write | --check]"
    if args == ["--help"]:
        print(usage)
        return 0
    if args == ["--write"]:
        (REPO_ROOT / DOC_PATH).write_text(render(collect()), encoding="utf-8")
        return 0
    if args == ["--check"]:
        reason = stale_reason((REPO_ROOT / DOC_PATH).read_text(encoding="utf-8"))
        if reason:
            print(reason)
            return 1
        return 0
    print(usage)
    return 64


if __name__ == "__main__":
    raise SystemExit(main())
