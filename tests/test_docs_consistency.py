"""Mechanical docs gate: four doc surfaces must match the code they describe.

Pure file and source reads — no subprocess, no network, no server start. When a
check fails the doc is what changes; the code is the source of truth.

Route-extractor coupling: agent-scoped routes are derived entirely from
server.py's declarative `_GET_ROUTES` and `_POST_ROUTES` tables. Source-mining
of do_GET / do_POST is retired; adding a route is one table row plus one docs
paragraph.
"""

import contextlib
import dataclasses
import importlib
import re
import socket
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent

AGENT_API_PREFIX = "/api/agent/v1"
PLACEHOLDER = "*"

_ONES = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
_TEENS = ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
          "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
# Every count word from one to ninety-nine. A hand list missed "fifty-nine"
# and failed a Build that added one MCP tool (2026-11-14).
NUMBER_WORDS = {
    **{word: index + 1 for index, word in enumerate(_ONES)},
    **{word: index + 10 for index, word in enumerate(_TEENS)},
    **{tens: 20 + 10 * index for index, tens in enumerate(_TENS)},
    **{f"{tens}-{one}": 20 + 10 * index + ones + 1
       for index, tens in enumerate(_TENS) for ones, one in enumerate(_ONES)},
}

CAPTURE_GROUP = re.compile(r"\(\[\^/\]\+\)")
ALTERNATION_GROUP = re.compile(r"\(([^()]*\|[^()]*)\)")
BACKTICK_SPAN = re.compile(r"`([^`]+)`", re.DOTALL)
DOC_ROUTE = re.compile(r"\b(GET|POST)\s+(/api/agent/v1\S*)")
DOC_PLACEHOLDER = re.compile(r"\{[^}]+\}")

PATH_TOKEN = re.compile(r"^(?:[\w./-]+\.(?:md|py|sh|toml|json)|(?:\.claude|docs)/[\w./-]+)$")

ENGINES = ("codex", "claude", "grok", "kimi", "muse")

# Synthetic path used only by the undocumented-entry proof — never a live route.
_SYNTHETIC_UNDOCUMENTED_PATH = (
    AGENT_API_PREFIX + "/__docs_consistency_synthetic_undocumented__"
)


def read(*parts: str) -> str:
    return REPO_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def without_fences(text: str) -> str:
    """Drop ``` fenced blocks; their backticks would unbalance inline spans."""
    kept, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            kept.append(line)
    return "\n".join(kept)


def section(text: str, heading: str) -> str:
    """The body of one `## heading`, up to the next same-level heading."""
    match = re.search(rf"^## {re.escape(heading)}$(.*?)(?=^## |\Z)",
                      text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"expected a '## {heading}' section")
    return match.group(1)


def expand_alternations(pattern: str) -> list[str]:
    """`/missions/x/(run|cancel)` -> one route per alternative."""
    match = ALTERNATION_GROUP.search(pattern)
    if not match:
        return [pattern]
    expanded = []
    for alternative in match.group(1).split("|"):
        rest = pattern[:match.start()] + alternative + pattern[match.end():]
        expanded.extend(expand_alternations(rest))
    return expanded


def _pattern_text(pattern) -> str:
    """Normalize a registry pattern to a path-shaped string for docs diffing."""
    if isinstance(pattern, re.Pattern):
        return pattern.pattern
    if isinstance(pattern, str):
        return pattern
    raise AssertionError(
        f"agent-scoped registry entry has unsupported pattern type: "
        f"{type(pattern).__name__}"
    )


def routes_from_registry(tables, *, auth) -> set[str]:
    """Agent-API-shaped `METHOD path` strings from one or more route tables.

    Capture groups become `*`; alternation groups expand to one route each.
    Only entries whose auth class equals ``auth`` participate — browser,
    webhook, and push rows are out of scope for AGENT_API.md.
    """
    routes = set()
    for table in tables:
        for method, pattern, _handler, route_auth in table:
            if route_auth != auth:
                continue
            for expanded in expand_alternations(_pattern_text(pattern)):
                path = CAPTURE_GROUP.sub(PLACEHOLDER, expanded)
                routes.add(f"{method} {path}")
    return routes


def code_routes() -> set[str]:
    """Agent-scoped routes from the server's declarative registry tables."""
    server = importlib.import_module("agentos.server")
    return routes_from_registry(
        (server._GET_ROUTES, server._POST_ROUTES),
        auth=server._AUTH_AGENT,
    )


def documented_routes() -> set[str]:
    text = without_fences(read("docs", "AGENT_API.md"))
    routes = set()
    for span in BACKTICK_SPAN.findall(text):
        # Backticked route mentions wrap across lines in the prose.
        flat = " ".join(span.split())
        for method, path in DOC_ROUTE.findall(flat):
            path = path.split("?", 1)[0].rstrip(".,;`")
            routes.add(f"{method} {DOC_PLACEHOLDER.sub(PLACEHOLDER, path)}")
    return routes


def doc_table_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(set(cell) <= set("- :") for cell in cells if cell):
            continue  # markdown alignment separator
        rows.append(cells)
    return rows


class AgentApiRoutesTest(unittest.TestCase):
    """docs/AGENT_API.md must describe exactly the routes server.py dispatches."""

    def test_documented_routes_match_server_dispatch(self):
        code = code_routes()
        documented = documented_routes()
        self.assertTrue(code, "no Agent API routes found in agentos/server.py")
        undocumented = sorted(code - documented)
        self.assertFalse(
            undocumented,
            "routes dispatched by agentos/server.py but missing from "
            f"docs/AGENT_API.md: {undocumented}",
        )
        stale = sorted(documented - code)
        self.assertFalse(
            stale,
            "routes documented in docs/AGENT_API.md that agentos/server.py no "
            f"longer dispatches: {stale}",
        )

    def test_undocumented_registry_entry_fails_the_gate(self):
        """A registry row without a docs paragraph must fail the docs diff.

        Injects a synthetic agent-scoped entry that is never registered on the
        live server; the uniform registry→docs diff must report it. Removing
        the synthetic entry restores green (the live registry test above).
        """
        server = importlib.import_module("agentos.server")
        synthetic = (
            "GET",
            _SYNTHETIC_UNDOCUMENTED_PATH,
            lambda *_args, **_kwargs: None,
            server._AUTH_AGENT,
        )
        code = routes_from_registry(
            (tuple(server._GET_ROUTES) + (synthetic,), server._POST_ROUTES),
            auth=server._AUTH_AGENT,
        )
        documented = documented_routes()
        expected = f"GET {_SYNTHETIC_UNDOCUMENTED_PATH}"
        self.assertIn(
            expected,
            code - documented,
            "synthetic undocumented registry entry must fail the docs gate",
        )
        # The live registry (no synthetic) remains fully documented.
        self.assertNotIn(expected, code_routes())
        self.assertFalse(sorted(code_routes() - documented))

    def test_browser_and_agent_doctor_share_the_bounded_contract(self):
        api = read("docs", "AGENT_API.md")
        self.assertIn(
            "`GET /api/agent/v1/doctor` and browser `GET /api/v1/doctor` "
            "return the same\nbounded shallow health projection",
            api,
        )
        self.assertIn("projection: \"shallow\"", api)
        self.assertIn("deferrals_status: \"deferred\"", api)
        self.assertIn("The explicit local `agentos doctor` CLI remains", api)
        server = importlib.import_module("agentos.server")
        doctor_handlers = {
            path: handler
            for _method, path, handler, _auth in server._GET_ROUTES
            if path in (AGENT_API_PREFIX + "/doctor", "/api/v1/doctor")
        }
        self.assertEqual(
            set(doctor_handlers), {AGENT_API_PREFIX + "/doctor", "/api/v1/doctor"}
        )
        self.assertEqual(
            len({id(handler) for handler in doctor_handlers.values()}), 1,
            "agent and browser doctor routes must dispatch to the same handler",
        )


class HttpIngressDocsTest(unittest.TestCase):
    """Exceptional ingress routes must remain explicit on owner surfaces."""

    def test_webhook_ingress_and_foundation_fallback_are_documented(self):
        api = read("docs", "AGENT_API.md")
        operations = read("docs", "OPERATIONS.md")
        threat_model = read("docs", "SECURITY_THREAT_MODEL.md")
        server = read("agentos", "server.py")
        route = "POST /api/v1/github/webhook"
        self.assertIn(route, api)
        self.assertIn("AGENTOS_GITHUB_WEBHOOK_SECRET", api)
        self.assertIn("AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH", operations)
        self.assertIn("Driver polling", operations)
        self.assertIn("quota-aware delivery", operations)
        self.assertIn("RR-013", threat_model)
        self.assertIn("RR-016", threat_model)
        webhook_dispatch = server.index('route == "/api/v1/github/webhook"')
        identity_gate = server.index("if not self._identity_ok():", webhook_dispatch)
        self.assertLess(webhook_dispatch, identity_gate,
                        "public webhook HMAC dispatch must precede identity gate")

    def test_push_device_exception_is_dispatched_and_documented(self):
        server = read("agentos", "server.py")
        docs = read("docs", "AGENT_API.md")
        route = "/api/v1/push/devices"
        self.assertIn(f'route == "{route}"', server)
        self.assertIn(f"POST {route}", docs)
        self.assertIn("bearer-authenticated route outside", docs)


class McpToolsTest(unittest.TestCase):
    """docs/MCP.md's tools table must list exactly the tools agentos.mcp exports."""

    def setUp(self):
        self.tools = importlib.import_module("agentos.mcp").TOOLS
        self.doc = read("docs", "MCP.md")
        from agentos.test_impact import generated_document_dependencies
        [dependency] = [item for item in generated_document_dependencies(["agentos/mcp.py"])
                        if item.document_path == "docs/MCP.md"]
        self.remedy = f"; {dependency.regeneration_instruction}"

    def documented_tool_names(self, doc=None) -> set[str]:
        names = set()
        for cells in doc_table_rows(section(doc or self.doc, "Tools")):
            match = re.fullmatch(r"`(\w+)`", cells[0])
            if match:
                names.add(match.group(1))
        return names

    def test_documented_tools_match_tool_surface(self):
        code = {tool["name"] for tool in self.tools}
        documented = self.documented_tool_names()
        missing = sorted(code - documented)
        self.assertFalse(
            missing,
            f"tools exported by agentos.mcp but missing from the docs/MCP.md "
            f"tools table: {missing}{self.remedy}",
        )
        stale = sorted(documented - code)
        self.assertFalse(
            stale,
            "tools listed in the docs/MCP.md tools table that agentos.mcp does "
            f"not export: {stale}{self.remedy}",
        )
        self.assertEqual(
            len(documented), len(self.tools),
            f"docs/MCP.md tools table row count does not match len(TOOLS){self.remedy}",
        )

    def test_stated_tool_count_matches_tool_surface(self):
        match = re.search(r"^([A-Za-z-]+) tools,", self.doc, re.MULTILINE)
        self.assertIsNotNone(match, "docs/MCP.md lost its '<N> tools,' sentence")
        word = match.group(1).lower()
        self.assertIn(
            word, NUMBER_WORDS,
            f"docs/MCP.md states an unrecognized tool count word: {word!r}",
        )
        self.assertEqual(
            NUMBER_WORDS[word], len(self.tools),
            f"docs/MCP.md says '{match.group(1)} tools' but agentos.mcp exports "
            f"{len(self.tools)}{self.remedy}",
        )

    def test_regeneration_repairs_a_drifted_table_and_keeps_written_rows(self):
        from agentos import mcp
        self.assertEqual(mcp.render_doc(self.doc), self.doc)
        dropped = self.tools[-1]["name"]
        drifted = re.sub(r"^[A-Za-z-]+ tools,", "Two tools,", self.doc, count=1, flags=re.MULTILINE)
        drifted = "\n".join(line for line in drifted.split("\n")
                            if not line.startswith(f"| `{dropped}` |"))
        drifted = drifted.replace("| --- | --- | --- |\n", "| --- | --- | --- |\n| `retired_tool` | — | `GET /x` |\n", 1)
        repaired = mcp.render_doc(drifted)
        self.assertEqual(self.documented_tool_names(repaired), {tool["name"] for tool in self.tools})
        count = re.search(r"^([A-Za-z-]+) tools,", repaired, re.MULTILINE).group(1)
        self.assertEqual(NUMBER_WORDS[count.lower()], len(self.tools))
        self.assertEqual(mcp.render_doc(repaired), repaired)
        kept = [line for line in self.doc.split("\n") if line.startswith("| `")
                and not line.startswith(f"| `{dropped}` |")]
        self.assertTrue(all(line in repaired for line in kept))
        self.assertEqual(sorted(mcp._count_word(n) for n in range(1, 100)), sorted(NUMBER_WORDS))

    def test_submit_spec_origin_idea_schema_and_docs_stay_aligned(self):
        tool = next(tool for tool in self.tools
                    if tool["name"] == "submit_spec")
        self.assertIn("origin_idea", tool["body_params"])
        self.assertIn("origin_idea", tool["inputSchema"]["properties"])
        self.assertNotIn("origin_idea", tool["inputSchema"]["required"])

        mcp_rows = doc_table_rows(section(self.doc, "Tools"))
        mcp_row = next(row for row in mcp_rows
                       if row[0] == "`submit_spec`")
        self.assertIn("(`execution_engine`, `review_engine`, `actor`, `role`, "
                      "`origin_idea`)", mcp_row[1])

        api_rows = doc_table_rows(read("docs", "AGENT_API.md"))
        api_row = next(row for row in api_rows
                       if row[0] == "`POST /api/agent/v1/specs`")
        self.assertIn('"origin_idea":"optional Idea node ID"', api_row[1])
        self.assertIn(
            'origin_idea=body.get("origin_idea")',
            read("agentos", "server.py"),
        )


class AgentsMapPathsTest(unittest.TestCase):
    """Every repo path AGENTS.md points at must still exist."""

    def test_backticked_repo_paths_exist(self):
        checked = 0
        for span in BACKTICK_SPAN.findall(without_fences(read("AGENTS.md"))):
            for token in span.split():
                token = token.strip("'\"(),;")
                if token.startswith("~") or token.startswith("http"):
                    continue
                if not PATH_TOKEN.fullmatch(token):
                    continue
                checked += 1
                self.assertTrue(
                    (REPO_ROOT / token).exists(),
                    f"AGENTS.md points at {token}, which does not exist",
                )
        self.assertGreater(checked, 0, "AGENTS.md path scan matched nothing")


class CostModelStreamTableTest(unittest.TestCase):
    """The COST_MODEL stream table must match what the run parsers extract.

    The declared `<engine> run stream` rows are gated; the Oracle
    conversation-turns row is prose-grade and deliberately not evaluated.
    """

    def parser_assigns(self, engine: str) -> tuple[bool, bool]:
        source = read("agentos", "runner", f"{engine}.py")
        assigns = lambda field: re.search(  # noqa: E731
            rf"^\s*summary\.{field}\s*=", source, re.MULTILINE) is not None
        return assigns("tokens"), assigns("cost_usd")

    def documented_row(self, engine: str) -> list[str]:
        prefix = f"| {engine} run stream"
        for line in read("docs", "COST_MODEL.md").splitlines():
            if line.startswith(prefix):
                return [cell.strip() for cell in line.strip("|").split("|")]
        self.fail(f"docs/COST_MODEL.md has no '{prefix} |' row")

    def test_stream_rows_match_runner_parsers(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                cells = self.documented_row(engine)
                self.assertEqual(
                    len(cells), 3,
                    f"expected 3 cells in the {engine} stream row, got {cells}",
                )
                tokens, cost = self.parser_assigns(engine)
                for column, documented, extracted in (
                    ("tokens", cells[1], tokens),
                    ("cost_usd", cells[2], cost),
                ):
                    self.assertIn(
                        documented, ("extracted", "not extracted"),
                        f"docs/COST_MODEL.md {engine} {column} cell must be "
                        f"'extracted' or 'not extracted', got {documented!r}",
                    )
                    self.assertEqual(
                        documented, "extracted" if extracted else "not extracted",
                        f"docs/COST_MODEL.md says {engine} {column} is "
                        f"{documented!r}, but agentos/runner/{engine}.py "
                        f"{'assigns' if extracted else 'never assigns'} "
                        f"summary.{column}",
                    )


class CostModelRoutingTableTest(unittest.TestCase):
    """The six documented routing rows are the six code-owned policy rows."""

    def test_routing_rows_match_code(self):
        from agentos.routing import ROUTING_POLICY

        rows = {}
        for line in read("docs", "COST_MODEL.md").splitlines():
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) == 6 and cells[0] in ("low", "high"):
                size = cells[1].replace(" ", "-")
                rows[(cells[0], size)] = {
                    "planning_effort": cells[2], "executor": cells[3],
                    "reviewer_tier": cells[4],
                }
        self.assertEqual(rows, ROUTING_POLICY)


class DeploymentAuthorityDocsTest(unittest.TestCase):
    """Both operator guides must retain the one deployment-authority contract."""

    def test_manual_and_scheduled_paths_share_canonical_deploy_evidence(self):
        for relative in (
            "docs/OPERATIONS.md",
            ".claude/skills/agentos-deploy/SKILL.md",
        ):
            with self.subTest(document=relative):
                document = read(*relative.split("/"))
                for claim in (
                    "agentos deploy-once",
                    "SOLE authority",
                    "origin/main",
                    "fresh port owner",
                    "canonical",
                    "continuous-deploy.json",
                    "verification-evidence/deploy/",
                    "enters the attested",
                ):
                    self.assertIn(claim, document)


class WorkBuildCapabilityMatrixTest(unittest.TestCase):
    """docs/WORK_BUILD_CAPABILITIES.md is rendered from every client's contract source."""

    WEB = "agentos/web/work-api.js"
    IOS = "apps/ios/AgentOS/Screens/ConsumerViews.swift"

    @classmethod
    def setUpClass(cls):
        cls.matrix = importlib.import_module("agentos.work_contract_matrix")
        cls.evidence = cls.matrix.collect()
        cls.doc = read(*cls.matrix.DOC_PATH.split("/"))

    def test_planning_registry_names_every_file_the_matrix_reads(self):
        from agentos.test_impact import generated_document_dependencies
        [dependency] = generated_document_dependencies(["agentos/work_contract_matrix.py"])
        self.assertEqual(dependency.document_path, self.matrix.DOC_PATH)
        self.assertEqual(dependency.regeneration_instruction, f"regenerate: {self.matrix.WRITE_COMMAND}")
        self.assertEqual(dependency.source_paths[0], "agentos/work_contract_matrix.py")
        web = {path.relative_to(REPO_ROOT).as_posix() for path in REPO_ROOT.glob(self.matrix.WEB_SOURCES)}
        ios = {call.source for call in self.evidence.calls if call.client == "ios"} | {self.matrix.IOS_CLIENT}
        read_from = {"agentos/work_contract_matrix.py", "agentos/server.py", "agentos/mcp.py",
                     "agentos/work_cli.py", *web, *ios}
        self.assertEqual(set(dependency.source_paths), read_from,
                         "add each file to agentos/test_impact.py WORK_BUILD_MATRIX_SOURCES so planning "
                         "makes docs/WORK_BUILD_CAPABILITIES.md writable for changes to it")
        self.assertEqual(len(dependency.source_paths), len(read_from))

    def assert_stale(self, overrides=None):
        evidence = self.matrix.collect(overrides=overrides)
        self.assertNotEqual(self.matrix.render(evidence), self.doc)
        reason = self.matrix.stale_reason(self.doc, evidence)
        self.assertIn(self.matrix.WRITE_COMMAND, reason)

    def test_committed_matrix_is_rendered_byte_for_byte(self):
        self.assertIsNone(self.matrix.stale_reason(self.doc, self.evidence))
        self.assertEqual(self.matrix.main(["--check"]), 0)

    def test_rendering_needs_no_network(self):
        refuse = mock.Mock(side_effect=AssertionError("the matrix opened a socket"))
        with mock.patch.object(socket.socket, "connect", refuse), \
                mock.patch.object(socket, "create_connection", refuse):
            self.assertEqual(self.matrix.render(self.matrix.collect()), self.doc)
        refuse.assert_not_called()

    def test_every_client_has_a_column_versions_and_supported_operations(self):
        titles = [self.matrix.CLIENT_TITLES[client] for client in self.matrix.CLIENTS]
        self.assertEqual(titles, ["Authenticated HTTP", "MCP", "Terminal", "Web", "iOS"])
        rows = doc_table_rows(section(self.doc, "Support"))
        self.assertEqual(rows[0], ["Operation", *titles])
        for column, title in enumerate(titles, 1):
            with self.subTest(client=title):
                self.assertTrue(any(row[column] != "no" for row in rows[1:]))
        versions = doc_table_rows(section(self.doc, "Clients and contract versions"))[1:]
        self.assertEqual([row[0] for row in versions], titles)
        self.assertTrue(all(re.search(r"\bv\d+\b", row[2]) for row in versions))

    def test_missing_client_coverage_is_refused(self):
        for client in self.matrix.CLIENTS:
            with self.subTest(client=client):
                calls = tuple(call for call in self.evidence.calls if call.client != client)
                with self.assertRaisesRegex(self.matrix.MatrixError, f"missing client coverage: {client}"):
                    self.matrix.render(dataclasses.replace(self.evidence, calls=calls))

    def test_changed_capability_evidence_is_rejected(self):
        mcp = importlib.import_module("agentos.mcp")
        server = importlib.import_module("agentos.server")
        work_cli = importlib.import_module("agentos.work_cli")
        commands = {name: spec for name, spec in work_cli.COMMANDS.items() if name != "decide"}
        synthetic = ("GET", AGENT_API_PREFIX + "/work/synthetic", None, server._AUTH_AGENT)
        cases = {
            "server route added": (mock.patch.object(server, "_GET_ROUTES", (*server._GET_ROUTES, synthetic)), None),
            "MCP tool removed": (mock.patch.object(
                mcp, "TOOLS", [tool for tool in mcp.TOOLS if tool["name"] != "handle_work"]), None),
            "terminal command removed": (mock.patch.object(work_cli, "COMMANDS", commands), None),
            "web request removed": (contextlib.nullcontext(), {self.WEB: read(self.WEB).replace(
                "/api/v1/work/${encodeURIComponent(workId)}/undo", "/elsewhere")}),
            "iOS request removed": (contextlib.nullcontext(), {self.IOS: read(self.IOS).replace(
                '"work/\\(workID)/undo"', '"elsewhere"')}),
        }
        for name, (patch, overrides) in cases.items():
            with self.subTest(change=name), patch:
                for path, text in (overrides or {}).items():
                    self.assertNotEqual(text, read(path))
                self.assert_stale(overrides)

    def test_changed_version_evidence_is_rejected(self):
        mcp = importlib.import_module("agentos.mcp")
        server = importlib.import_module("agentos.server")
        work_cli = importlib.import_module("agentos.work_cli")
        cases = {
            "Agent API version": mock.patch.object(server, "AGENT_API_PREFIX", "/api/agent/v2"),
            "MCP protocol versions": mock.patch.object(
                mcp, "SUPPORTED_PROTOCOL_VERSIONS", mcp.SUPPORTED_PROTOCOL_VERSIONS | {"2026-01-01"}),
            "MCP server version": mock.patch.object(mcp, "SERVER_VERSION", "2"),
            "terminal schema": mock.patch.object(work_cli, "SCHEMA", "agent-os.work-cli.v2"),
            "terminal exit codes": mock.patch.dict(work_cli.EXIT_CODES, {"conflict": 8}),
        }
        for name, patch in cases.items():
            with self.subTest(change=name), patch:
                self.assert_stale()

    def test_client_request_to_an_undispatched_route_is_refused(self):
        client = "apps/ios/AgentOS/API/APIClient.swift"
        cases = {
            "iOS namespace version": {client: read(client).replace('case .product: "/api/v1/"',
                                                                   'case .product: "/api/v2/"')},
            "web route": {self.WEB: read(self.WEB).replace("/api/v1/work/${encodeURIComponent(workId)}/undo",
                                                           "/api/v1/work/${encodeURIComponent(workId)}/redo")},
        }
        for name, overrides in cases.items():
            with self.subTest(change=name):
                [(path, text)] = overrides.items()
                self.assertNotEqual(text, read(path))
                with self.assertRaisesRegex(self.matrix.MatrixError, "does not dispatch"):
                    self.matrix.render(self.matrix.collect(overrides=overrides))

    def test_stale_matrix_content_is_rejected(self):
        lines = self.doc.split("\n")
        row = next(index for index, line in enumerate(lines) if line.startswith("| `POST /work/{work_id}/handle`"))
        flipped = lines[row].replace("Product API v1", "no")
        cases = {
            "row dropped": "\n".join(lines[:row] + lines[row + 1:]),
            "support flipped": "\n".join(lines[:row] + [flipped] + lines[row + 1:]),
            "client column dropped": self.doc.replace(" | iOS |", " |", 1),
            "version edited": self.doc.replace("agent-os.work-cli.v1", "agent-os.work-cli.v0", 1),
            "truncated": self.doc[:len(self.doc) // 2],
        }
        for name, text in cases.items():
            with self.subTest(change=name):
                self.assertNotEqual(text, self.doc)
                self.assertIn(self.matrix.WRITE_COMMAND, self.matrix.stale_reason(text, self.evidence))


if __name__ == "__main__":
    unittest.main()
