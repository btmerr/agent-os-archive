"""MCP stdio transport: handshake, tool surface, and one-request forwarding."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agentos.mcp import TOOLS_BY_NAME, call_tool, handle
from tests.work_transport_edge_fixtures import edge_replay, work_transport_edge_fixtures

REPO_ROOT = Path(__file__).resolve().parent.parent
# A check cell starts `python -m agentos` many times slower than a developer
# machine. The wait only bounds a hang; it is not a speed requirement.
CHILD_WAIT_SECONDS = 120
TOOL_NAMES = [
    "library_sources", "capture_library_sources", "save_library_snapshot", "save_library_record",
    "remove_library_snapshot", "library_material_history", "library_import_status", "library_import",
    "library_materials", "library_material", "library_sections", "library_section", "attach_library_section",
    "library_review_job", "start_library_review", "cancel_library_review",
    "list_roles", "queue_idea", "list_queued_ideas", "plan_queued_idea", "retire_idea",
    "submit_idea", "submit_spec", "reply", "list_planning_jobs", "show_planning_job",
    "retry_planning_job", "reconcile_planning_job", "dismiss_planning_job", "list_missions", "accept_result", "show_mission", "mission_stream",
    "scoreboard", "evidence_pack", "mission_replay", "list_decisions",
    "approve_mission", "start_run", "answer_decision", "cancel_mission",
    "retry_run", "retry_pipeline", "retry_delivery", "poll_events",
    "list_memories", "record_memory", "doctor",
    "artifact_impact", "artifact_diff",
    "list_work", "show_work", "create_work", "revise_work", "handle_work",
    "list_builds", "show_build", "explain_build", "request_build_changes",
]


class McpSchemaContractTest(unittest.TestCase):
    def test_work_and_build_tools_forward_to_their_product_routes(self):
        from agentos.mcp import _request_for
        content = {"canvas": {"view": "canvas", "items": []}}
        cases = [
            ('create_work', dict(text='Add search', repo_root='r', tags=['p1']), 'POST', '/work',
                dict(text='Add search', repo_root='r', tags=['p1'])),
            ('revise_work', dict(work_id='w', base_revision_digest='d', content=content), 'POST',
                '/work/w/revisions', dict(base_revision_digest='d', content=content)),
            ('handle_work', dict(work_id='w', revision_digest='d'), 'POST', '/work/w/handle',
                dict(revision_digest='d')),
            ('show_build', dict(mission_id='m'), 'GET', '/builds/m', None),
            ('explain_build', dict(mission_id='m'), 'GET', '/builds/m/explanation', None),
            ('request_build_changes', dict(mission_id='m'), 'POST', '/builds/m/review-feedback', {}),
            ('answer_decision', dict(decision_id='d', choice='revise', note='Keep the old API'), 'POST',
                '/decisions/d/answer', dict(choice='revise', note='Keep the old API')),
        ]
        with unittest.mock.patch.dict(os.environ, {'AGENTOS_AGENT_TOKEN': 'fixture-token',
                                                  'AGENTOS_BASE_URL': 'http://127.0.0.1:4747'}):
            for name, arguments, method, path, body in cases:
                with self.subTest(tool=name):
                    request = _request_for(TOOLS_BY_NAME[name], arguments)
                    self.assertEqual((request.method, request.full_url),
                                     (method, 'http://127.0.0.1:4747/api/agent/v1' + path))
                    self.assertEqual(json.loads(request.data) if request.data is not None else None, body)

    def test_library_source_transport_preserves_project_and_explicit_bytes(self):
        from agentos.mcp import _request_for
        with unittest.mock.patch.dict(os.environ, {'AGENTOS_AGENT_TOKEN':'fixture-token',
                                                  'AGENTOS_BASE_URL':'http://127.0.0.1:4747'}):
            cases = [
                ('library_sources', {}, 'GET', '/library/sources', None),
                ('capture_library_sources', {}, 'POST', '/library/sources/refresh', {}),
                ('save_library_snapshot', dict(request_id='nonce', checkout='opaque', ref='feature/docs', name='Plan'),
                    'POST', '/library/sources/snapshot', dict(request_id='nonce', checkout='opaque', ref='feature/docs', name='Plan')),
                ('save_library_record', dict(request_id='nonce', record_id='record'), 'POST', '/library/sources/record',
                    dict(request_id='nonce', record_id='record')),
                ('remove_library_snapshot', dict(source_id='snapshot-1'), 'POST', '/library/sources/snapshot-1/remove', {}),
                ('library_material_history', dict(material_id='material'), 'GET', '/library/materials/material/history', None),
                ('library_import_status', dict(upload_id='upload'), 'GET', '/library/imports/upload', None),
                ('library_import', dict(action='chunk', upload_id='upload', index=0, data_base64='YWJj'),
                    'POST', '/library/imports/chunk', dict(upload_id='upload', index=0, data_base64='YWJj')),
            ]
            for name, arguments, method, path, body in cases:
                with self.subTest(tool=name):
                    request = _request_for(TOOLS_BY_NAME[name], {**arguments, 'project_id':'project'})
                    self.assertEqual(request.method, method)
                    self.assertEqual(request.full_url, 'http://127.0.0.1:4747/api/agent/v1'+path+'?project_id=project')
                    self.assertEqual(json.loads(request.data) if request.data is not None else None, body)
                    self.assertEqual(request.get_header('Authorization'), 'Bearer fixture-token')
                    self.assertIsNone(request.get_header('Idempotency-key'))
        schema = TOOLS_BY_NAME['library_import']['inputSchema']
        self.assertEqual(schema['properties']['action']['enum'], ['begin','chunk','complete','cancel'])
        self.assertNotIn('actor', schema['properties'])
        self.assertNotIn('path', schema['properties'])

    def test_cancel_transports_optional_supersession_reference(self):
        tool = TOOLS_BY_NAME["cancel_mission"]
        self.assertEqual(tool["body_params"], ["superseded_by"])
        self.assertIn("superseded_by", tool["inputSchema"]["properties"])
        self.assertNotIn("superseded_by", tool["inputSchema"]["required"])
        reason = tool["inputSchema"]["properties"]["reason"]
        self.assertEqual(reason["oneOf"][0], {"type": "string"})
        cause = reason["oneOf"][1]
        self.assertEqual(cause["required"], ["tag"])
        self.assertEqual(cause["properties"]["tag"]["enum"], [
            "spec_defect", "environment_defect", "base_moved",
            "owner_pivot", "policy_block", "other",
        ])

    def test_submit_spec_transports_optional_origin_idea(self):
        tool = TOOLS_BY_NAME["submit_spec"]
        self.assertIn("origin_idea", tool["body_params"])
        self.assertEqual(
            tool["inputSchema"]["properties"]["origin_idea"],
            {"type": "string"})
        self.assertNotIn("origin_idea", tool["inputSchema"]["required"])


ANNOTATION_KEYS = {"readOnlyHint", "destructiveHint", "openWorldHint"}
ROUTING_KEYS = {"method", "path", "path_params", "body_params", "query_params",
                "additional_body_params"}
DESTRUCTIVE_TOOLS = [
    "cancel_mission", "cancel_library_review", "retire_idea", "remove_library_snapshot",
    "dismiss_planning_job", "approve_mission", "accept_result", "answer_decision",
]
ADDITIVE_TOOLS = ["queue_idea", "submit_idea", "create_work", "reply", "record_memory",
                  "request_build_changes"]


class McpToolAnnotationTest(unittest.TestCase):
    def test_every_tool_has_an_explicit_annotation_set(self):
        from agentos.mcp import TOOLS
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                annotations = tool.get("annotations")
                self.assertIsInstance(annotations, dict)
                self.assertEqual(set(annotations), ANNOTATION_KEYS)
                for value in annotations.values():
                    self.assertIsInstance(value, bool)

    def test_get_tools_are_read_only_and_post_tools_state_destructiveness(self):
        from agentos.mcp import TOOLS
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                annotations = tool["annotations"]
                if tool["method"] == "GET":
                    self.assertIs(annotations["readOnlyHint"], True)
                    self.assertIs(annotations["destructiveHint"], False)
                else:
                    self.assertEqual(tool["method"], "POST")
                    self.assertIs(annotations["readOnlyHint"], False)
                    self.assertIn(annotations["destructiveHint"], (True, False))
                self.assertIs(annotations["openWorldHint"], False)

    def test_pinned_destructive_and_additive_tools(self):
        for name in DESTRUCTIVE_TOOLS + ["library_import"]:
            with self.subTest(tool=name):
                self.assertEqual(TOOLS_BY_NAME[name]["method"], "POST")
                self.assertIs(TOOLS_BY_NAME[name]["annotations"]["destructiveHint"], True)
        for name in ADDITIVE_TOOLS:
            with self.subTest(tool=name):
                self.assertEqual(TOOLS_BY_NAME[name]["method"], "POST")
                self.assertIs(TOOLS_BY_NAME[name]["annotations"]["destructiveHint"], False)

    def test_tools_list_publishes_annotations_without_routing_internals(self):
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tools = reply["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(set(tool), {"name", "description", "inputSchema", "annotations"})
                self.assertFalse(ROUTING_KEYS & set(tool))
                self.assertEqual(tool["annotations"], TOOLS_BY_NAME[tool["name"]]["annotations"])
                self.assertIs(tool["annotations"]["openWorldHint"], False)


def frame(message, *, headers=True):
    body = json.dumps(message).encode()
    if headers:
        return b"Content-Length: %d\r\n\r\n" % len(body) + body
    return body + b"\n"


def read_reply(stream):
    """Read one reply in whichever framing the server used."""
    while True:
        line = stream.readline()
        if not line:
            raise AssertionError("server closed stdout without replying")
        stripped = line.strip()
        if not stripped:
            continue
        if stripped[:15].lower() == b"content-length:":
            length = int(stripped[15:])
            while True:
                header = stream.readline()
                if not header or not header.strip():
                    break
            return json.loads(stream.read(length).decode())
        return json.loads(stripped.decode())


def make_stub_handler(state):
    class StubHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the test output quiet
            pass

        def _record(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            state["requests"].append({
                "method": method,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": self.rfile.read(length).decode() if length else "",
            })
            status, payload = state["response"]
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._record("GET")

        def do_POST(self):
            self._record("POST")

    return StubHandler


class McpStdioTest(unittest.TestCase):
    @classmethod
    def _start_proc(cls):
        return subprocess.Popen(
            [sys.executable, "-m", "agentos", "mcp"],
            cwd=REPO_ROOT, env=cls.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    @classmethod
    def setUpClass(cls):
        cls.state = {"requests": [], "response": (200, {"ok": True})}
        cls.stub = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_stub_handler(cls.state))
        cls.stub_thread = threading.Thread(
            target=cls.stub.serve_forever, kwargs={"poll_interval": 0.01},
            daemon=True)
        cls.stub_thread.start()
        cls.env = dict(os.environ)
        cls.env["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        cls.env["AGENTOS_BASE_URL"] = (
            f"http://127.0.0.1:{cls.stub.server_address[1]}")
        cls.proc = cls._start_proc()

    @classmethod
    def tearDownClass(cls):
        # Deterministic shutdown: closing stdin ends the read loop; kill if it
        # somehow lingers so the suite can never hang here.
        try:
            cls.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait(timeout=10)
        for stream in (cls.proc.stdout, cls.proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        cls.stub.shutdown()
        cls.stub.server_close()
        cls.stub_thread.join(timeout=10)

    def setUp(self):
        self.state["requests"].clear()
        self.state["response"] = (200, {"ok": True})

    def send(self, message, *, headers=True):
        self.proc.stdin.write(frame(message, headers=headers))
        self.proc.stdin.flush()

    def request(self, message, *, headers=True):
        self.send(message, headers=headers)
        return read_reply(self.proc.stdout)

    def _handed_over_client(self, marker):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "writer-handover.json").write_text(marker)
            # A transport must not open even a malformed local native config.
            (root / "postgres.json").write_text("not a database configuration")
            env = {**self.env, "AGENTOS_STATE_ROOT": str(root),
                   "AGENTOS_POSTGRES_CONFIG": str(root / "postgres.json")}
            message = {"jsonrpc": "2.0", "id": 21, "method": "tools/call",
                       "params": {"name": "list_queued_ideas", "arguments": {}}}
            done = subprocess.run([sys.executable, "-m", "agentos", "mcp"],
                input=frame(message), capture_output=True, cwd=REPO_ROOT, env=env,
                timeout=CHILD_WAIT_SECONDS)
            self.assertEqual(done.returncode, 0, done.stderr.decode())
            self.assertEqual({p.name for p in root.iterdir()}, {"writer-handover.json", "postgres.json"})
            self.assertEqual((root / "writer-handover.json").read_text(), marker)
            return read_reply(io.BytesIO(done.stdout))

    def test_handed_over_host_can_forward_without_opening_its_local_graph(self):
        marker = json.dumps({"schema": "agentos.writer-handover.v1",
                             "to": "https://must-not-receive-token.invalid", "journal_head": 1})
        reply = self._handed_over_client(marker)
        self.assertFalse(reply["result"].get("isError"))
        self.assertEqual(len(self.state["requests"]), 1)
        self.assertEqual(self.state["requests"][0]["path"], "/api/agent/v1/backlog")
        self.assertEqual(self.state["requests"][0]["authorization"], "Bearer test-agent-token")

    def test_handover_transport_still_obeys_remote_authorization(self):
        self.state["response"] = (403, {"error": "principal_forbidden", "detail": "fixture refusal"})
        reply = self._handed_over_client("unreadable fence marker")
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("principal_forbidden", reply["result"]["content"][0]["text"])

    def test_unreachable_default_api_names_the_handover_target_without_using_it(self):
        from agentos import mcp
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "writer-handover.json").write_text(json.dumps(
                {"schema": "agentos.writer-handover.v1", "to": "https://core.invalid"}))
            env = {"AGENTOS_STATE_ROOT": str(root), "AGENTOS_BASE_URL": ""}
            with unittest.mock.patch.dict(os.environ, env):
                hint = mcp._unreachable_hint()
                self.assertIn("https://core.invalid", hint)
                self.assertIn("set AGENTOS_BASE_URL", hint)
                self.assertEqual(mcp.base_url(), mcp.DEFAULT_BASE_URL, "the marker never redirects")
            with unittest.mock.patch.dict(os.environ, {**env, "AGENTOS_BASE_URL": "https://chosen.invalid"}):
                self.assertEqual(mcp._unreachable_hint(), "", "an explicit destination needs no hint")
            (root / "writer-handover.json").write_text("unreadable")
            with unittest.mock.patch.dict(os.environ, env):
                self.assertEqual(mcp._unreachable_hint(), "")

    def test_handover_still_refuses_local_service_worker_and_state_repair(self):
        for marker in (json.dumps({"schema": "agentos.writer-handover.v1", "to": "https://core.invalid"}), "unreadable"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "writer-handover.json").write_text(marker)
                env = {**self.env, "AGENTOS_STATE_ROOT": str(root)}
                env.pop("AGENTOS_POSTGRES_CONFIG", None)
                for command in (["serve"], ["worker"], ["state-permissions", "--repair"]):
                    with self.subTest(marker=marker, command=command):
                        done = subprocess.run([sys.executable, "-m", "agentos", *command],
                            capture_output=True, cwd=REPO_ROOT, env=env,
                timeout=CHILD_WAIT_SECONDS)
                        self.assertEqual(done.returncode, 2)
                        self.assertIn("storage.writer_handed_over", done.stderr.decode())
                        self.assertEqual({p.name for p in root.iterdir()}, {"writer-handover.json"})

    def test_initialize_handshake_shape(self):
        reply = self.request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "probe", "version": "0"}},
        })
        self.assertEqual(reply["id"], 1)
        result = reply["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "agent-os")
        self.assertIn("tools", result["capabilities"])

    def test_protocol_version_echoed_verbatim(self):
        reply = self.request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")

    def test_initialized_notification_gets_no_reply(self):
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized",
                   "params": {}})
        # Nothing may be written for a notification; the next request's reply
        # must therefore be the tools/list reply itself.
        reply = self.request({"jsonrpc": "2.0", "id": 7, "method": "tools/list",
                              "params": {}})
        self.assertEqual(reply["id"], 7)

    def test_tools_list_has_every_tool(self):
        reply = self.request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = reply["result"]["tools"]
        self.assertEqual(len(tools), len(TOOL_NAMES))
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("properties", schema)
            self.assertIsInstance(schema["required"], list)
            self.assertIs(tool["annotations"]["openWorldHint"], False)
            self.assertFalse(ROUTING_KEYS & set(tool))
        by_name = {tool["name"]: tool for tool in tools}
        self.assertEqual(
            by_name["submit_idea"]["inputSchema"]["required"],
            ["text", "repo_root", "engine"])
        self.assertEqual(
            by_name["approve_mission"]["inputSchema"]["required"],
            ["mission_id", "digest", "base_commit"])
        self.assertEqual(
            by_name["mission_stream"]["inputSchema"]["required"],
            ["mission_id"])
        self.assertEqual(
            by_name["retire_idea"]["inputSchema"]["required"],
            ["idea_id", "reason"])
        self.assertEqual(by_name["poll_events"]["inputSchema"]["required"], [])

    def test_tool_call_forwards_one_authenticated_request(self):
        self.state["response"] = (200, {"mission_id": "M1", "state": "READY"})
        reply = self.request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "approve_mission", "arguments": {
                "mission_id": "M1", "digest": "d1", "base_commit": "abc123",
                "actor": "brian@github"}},
        })
        self.assertEqual(len(self.state["requests"]), 1)
        sent = self.state["requests"][0]
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["path"], "/api/agent/v1/missions/M1/approve")
        self.assertEqual(sent["authorization"], "Bearer test-agent-token")
        self.assertEqual(json.loads(sent["body"]), {
            "digest": "d1", "base_commit": "abc123", "actor": "brian@github"})

        result = reply["result"]
        self.assertNotIn("isError", result)
        self.assertEqual(
            json.loads(result["content"][0]["text"]),
            {"mission_id": "M1", "state": "READY"})

    def test_backlog_tools_map_one_request_each(self):
        calls = [
            ("queue_idea", {"text": "later", "repo_root": "/repo",
                            "tags": ["docs"]}, "POST", "/api/agent/v1/backlog"),
            ("list_queued_ideas", {}, "GET", "/api/agent/v1/backlog"),
            ("plan_queued_idea", {"idea_id": "I 1", "engine": "codex"},
             "POST", "/api/agent/v1/backlog/I%201/plan"),
            ("retire_idea", {"idea_id": "I 1", "reason": "delivered",
                             "actor": "robot"},
             "POST", "/api/agent/v1/backlog/I%201/retire"),
        ]
        for index, (name, arguments, method, path) in enumerate(calls, 1):
            before = len(self.state["requests"])
            self.request({"jsonrpc": "2.0", "id": 30 + index,
                          "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})
            self.assertEqual(len(self.state["requests"]), before + 1)
            sent = self.state["requests"][-1]
            self.assertEqual((sent["method"], sent["path"]), (method, path))
        self.assertEqual(json.loads(self.state["requests"][0]["body"]), {
            "text": "later", "repo_root": "/repo", "tags": ["docs"]})

    def test_submit_spec_forwards_origin_idea_unchanged(self):
        self.request({
            "jsonrpc": "2.0", "id": 38, "method": "tools/call",
            "params": {"name": "submit_spec", "arguments": {
                "spec": {"goal": "ship it"}, "repo_root": "/repo",
                "origin_idea": "01IDEA"}},
        })
        sent = self.state["requests"][-1]
        self.assertEqual((sent["method"], sent["path"]),
                         ("POST", "/api/agent/v1/specs"))
        self.assertEqual(json.loads(sent["body"]), {
            "spec": {"goal": "ship it"}, "repo_root": "/repo",
            "origin_idea": "01IDEA",
        })

    def test_cancel_forwards_structured_respin_cause_unchanged(self):
        self.request({
            "jsonrpc": "2.0", "id": 381, "method": "tools/call",
            "params": {"name": "cancel_mission", "arguments": {
                "mission_id": "M1", "superseded_by": "M2",
                "reason": {"tag": "other", "note": "new condition"},
            }},
        })
        sent = self.state["requests"][-1]
        self.assertEqual((sent["method"], sent["path"]),
                         ("POST", "/api/agent/v1/missions/M1/cancel"))
        self.assertEqual(json.loads(sent["body"]), {
            "superseded_by": "M2",
            "reason": {"tag": "other", "note": "new condition"},
        })

    def test_dismiss_planning_job_forwards_one_request(self):
        self.request({"jsonrpc": "2.0", "id": 39, "method": "tools/call",
                      "params": {"name": "dismiss_planning_job",
                                 "arguments": {"job_id": "J 1"}}})
        sent = self.state["requests"][-1]
        self.assertEqual((sent["method"], sent["path"]),
                         ("POST", "/api/agent/v1/jobs/J%201/dismiss"))
        self.assertEqual(json.loads(sent["body"]), {})

    def test_graph_projection_tools_map_one_get_each(self):
        self.state["response"] = (200, {})
        calls = [
            ("scoreboard", {}, "GET", "/api/agent/v1/scoreboard"),
            ("show_mission", {"mission_id": "M 1"}, "GET",
             "/api/agent/v1/missions/M%201?view=summary"),
            ("show_mission", {"mission_id": "M 1", "view": "summary"}, "GET",
             "/api/agent/v1/missions/M%201?view=summary"),
            ("show_mission", {"mission_id": "M 1", "view": "full"}, "GET",
             "/api/agent/v1/missions/M%201?view=full"),
            ("mission_stream", {"mission_id": "M 1", "limit": "12"}, "GET",
             "/api/agent/v1/missions/M%201/stream?limit=12"),
            ("evidence_pack", {"mission_id": "M 1"}, "GET",
             "/api/agent/v1/missions/M%201/evidence-pack"),
            ("mission_replay", {"mission_id": "M 1"}, "GET",
             "/api/agent/v1/missions/M%201/replay"),
        ]
        for index, (name, arguments, method, path) in enumerate(calls, 1):
            before = len(self.state["requests"])
            self.request({"jsonrpc": "2.0", "id": 60 + index,
                          "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})
            self.assertEqual(len(self.state["requests"]), before + 1)
            sent = self.state["requests"][-1]
            self.assertEqual((sent["method"], sent["path"]), (method, path))
            self.assertEqual(sent["body"], "")

    def test_evidence_pack_returns_compact_projection_not_raw_pack(self):
        from agentos.tool_result import pack_digest_of
        pack = {
            "format": "agentos-evidence-pack",
            "format_version": 1,
            "generated_at": "2026-08-07T00:00:00+00:00",
            "mission": {
                "id": "M1",
                "state": "MERGED",
                "canonical_state": "MERGED",
                "displayed_state": "MERGED",
                "engine_mix": {"execution": "codex/gpt-5.6"},
                "payload": {"goal": "ship it", "why": "matters"},
            },
            "runs": [{
                "id": "R1",
                "payload": {"engine": "codex"},
                "usage": {"tokens": 10, "cost_usd": 0.01},
                "evidence": [{"payload": {"passed": True, "observations": [
                    {"argv": ["cmd", str(i)], "exit_code": 0}
                    for i in range(40)]}}],
                "reviews": [{"payload": {"approve": True,
                                         "reviewer_engine": "claude",
                                         "blockers": []}}],
                "pull_requests": [],
            }],
            "usage": {"observed_tokens": 10, "observed_cost_usd": 0.01,
                      "record_count": 1},
            "integrity": {"chain": {"healthy": True}},
        }
        pack["pack_digest"] = pack_digest_of(pack)
        self.state["response"] = (200, pack)
        reply = self.request({
            "jsonrpc": "2.0", "id": 70, "method": "tools/call",
            "params": {"name": "evidence_pack", "arguments": {"mission_id": "M1"}},
        })
        # The forwarded request still hits the unchanged rich HTTP route.
        sent = self.state["requests"][-1]
        self.assertEqual(sent["method"], "GET")
        self.assertEqual(sent["path"], "/api/agent/v1/missions/M1/evidence-pack")

        result = reply["result"]
        self.assertNotIn("isError", result)
        text = result["content"][0]["text"]
        compact = json.loads(text)
        self.assertEqual(compact["format"], "agentos-tool-result")
        self.assertEqual(compact["kind"], "evidence_pack")
        self.assertEqual(compact["mission_id"], "M1")
        self.assertEqual(compact["pack_digest"], pack["pack_digest"])
        self.assertEqual(compact["canonical_state"], "MERGED")
        self.assertEqual(compact["displayed_state"], "MERGED")
        self.assertEqual(compact["engine_mix"], {"execution": "codex/gpt-5.6"})
        self.assertEqual(compact["usage"]["observed_tokens"], 10)
        # Rich-only bulk stays on the HTTP channel; capped lists mark omissions.
        self.assertNotIn("integrity", compact)
        observations = compact["runs"]["items"][0]["observations"]
        self.assertEqual(observations["total"], 40)
        self.assertGreater(observations["omitted_count"], 0)
        # The compact result is strictly smaller than the raw pack text.
        self.assertLess(len(text), len(json.dumps(pack)))

    def test_actor_passes_through_unchanged_and_is_omitted_when_absent(self):
        self.request({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "answer_decision", "arguments": {
                "decision_id": "D1", "choice": "yes", "actor": " Odd Actor "}},
        })
        self.assertEqual(
            json.loads(self.state["requests"][0]["body"])["actor"],
            " Odd Actor ")
        self.request({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "answer_decision",
                       "arguments": {"decision_id": "D1", "choice": "yes"}},
        })
        self.assertNotIn("actor", json.loads(self.state["requests"][1]["body"]))

    def test_get_tools_and_query_parameters(self):
        self.state["response"] = (200, [])
        self.request({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "poll_events", "arguments": {"since": "E1"}},
        })
        sent = self.state["requests"][0]
        self.assertEqual(sent["method"], "GET")
        self.assertEqual(sent["path"], "/api/agent/v1/events?since=E1")
        self.assertEqual(sent["body"], "")

        self.request({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "list_missions", "arguments": {}},
        })
        self.assertEqual(
            self.state["requests"][1]["path"], "/api/agent/v1/missions")

    def test_list_missions_contract_names_the_paginated_envelope(self):
        # The tool passes the paginated summary envelope through; a
        # description claiming "every mission with full detail" is how the
        # shape change shipped with a lying contract.
        from agentos.mcp import TOOLS
        tool = next(t for t in TOOLS if t["name"] == "list_missions")
        for term in ("pagination", "summar"):
            self.assertIn(term, tool["description"].lower())
        self.assertIn("limit", tool["query_params"])
        self.assertIn("cursor", tool["query_params"])

    def test_http_error_becomes_tool_call_error_with_code_and_detail(self):
        self.state["response"] = (409, {
            "error": "service_conflict", "detail": "mission is not RUNNING",
            "service_code": "mission.bad_state"})
        reply = self.request({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "cancel_mission",
                       "arguments": {"mission_id": "M1"}},
        })
        result = reply["result"]
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("service_conflict", text)
        self.assertIn("mission is not RUNNING", text)
        self.assertNotIn("Traceback", text)

    def test_missing_required_argument_is_a_tool_call_error(self):
        reply = self.request({
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "show_mission", "arguments": {}},
        })
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("mission_id", reply["result"]["content"][0]["text"])
        self.assertEqual(self.state["requests"], [])

    def test_invalid_mission_view_never_sends_a_request(self):
        for view in ("", "invalid", None):
            with self.subTest(view=view):
                reply = self.request({
                    "jsonrpc": "2.0", "id": 91, "method": "tools/call",
                    "params": {"name": "show_mission", "arguments": {
                        "mission_id": "M1", "view": view}},
                })
                self.assertTrue(reply["result"]["isError"])
                self.assertIn("view must be summary or full",
                              reply["result"]["content"][0]["text"])
                self.assertEqual(self.state["requests"], [])

    def test_unknown_tool_is_a_tool_call_error(self):
        reply = self.request({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "delete_everything", "arguments": {}},
        })
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("unknown_tool", reply["result"]["content"][0]["text"])
        self.assertEqual(self.state["requests"], [])

    def test_unknown_method_returns_method_not_found(self):
        reply = self.request(
            {"jsonrpc": "2.0", "id": 11, "method": "no/such/method",
             "params": {}})
        self.assertEqual(reply["error"]["code"], -32601)
        self.assertNotIn("result", reply)

    def test_newline_framing_is_answered_with_newline_framing(self):
        self.proc.stdin.write(frame(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {}},
            headers=False))
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        self.assertFalse(line.lower().startswith(b"content-length"))
        self.assertEqual(json.loads(line.decode())["id"], 12)

    def test_stdout_carries_only_json_rpc(self):
        # One request and one notification in, exactly one framed reply out —
        # nothing else may reach the protocol channel.
        proc = self._start_proc()
        stdout, _ = proc.communicate(input=b"".join((
            frame({"jsonrpc": "2.0", "method": "notifications/initialized",
                   "params": {}}),
            frame({"jsonrpc": "2.0", "id": 13, "method": "tools/list",
                   "params": {}}),
        )), timeout=CHILD_WAIT_SECONDS)
        header, _, body = stdout.partition(b"\r\n\r\n")
        self.assertTrue(header.lower().startswith(b"content-length:"))
        self.assertEqual(len(body), int(header.split(b":")[1]))
        self.assertEqual(json.loads(body.decode())["id"], 13)


class McpLibraryReplayTest(unittest.TestCase):
    """Replay Library Agent API responses through call_tool without sockets."""

    def test_library_tools_send_one_authenticated_request_and_preserve_payloads(self):
        section = {
            "id": "a" * 32, "digest": "sha256:section", "material_digest": "sha256:source",
            "fetched": "2026-10-01", "reverify_due": "2026-11-01", "superseded": True,
            "verified": False, "text": "Untrusted evidence", "heading": "Policy",
        }
        search = {"sections": [section, {**section, "id": "b" * 32, "verified": True,
                  "superseded": False, "fetched": None, "reverify_due": None}],
                  "total": 2, "hidden_by_default": 1, "next_offset": None}
        attachment = {"attachment_id": "evidence-1", "already_attached": False}
        attach_args = {"request_id": "8f913a3a-aef6-43ca-83b8-3f51499e4c7b",
                       "section_id": section["id"], "digest": section["digest"], "target": "idea-1"}
        cases = [
            ("library_sections", {"q": "release policy", "include": "all", "offset": "0"},
             "GET", "/library/sections?q=release+policy&include=all&offset=0&project_id=project+1",
             None, search),
            ("library_section", {"section_id": section["id"]}, "GET",
             "/library/sections/" + section["id"] + "?project_id=project+1", None, section),
            ("attach_library_section", attach_args, "POST",
             "/library/sections/attach?project_id=project+1", attach_args, attachment),
            ("attach_library_section", {**attach_args, "note": " Exact citation. "}, "POST",
             "/library/sections/attach?project_id=project+1",
             {**attach_args, "note": " Exact citation. "}, {**attachment, "already_attached": True}),
        ]
        with unittest.mock.patch.dict(os.environ, {
                "AGENTOS_AGENT_TOKEN": "replay-token", "AGENTOS_BASE_URL": "http://agentos.invalid"}):
            for name, arguments, method, path, body, payload in cases:
                with self.subTest(tool=name, arguments=arguments):
                    raw = json.dumps(payload, ensure_ascii=False)
                    with unittest.mock.patch("urllib.request.urlopen", return_value=io.BytesIO(raw.encode())) as send:
                        result = call_tool(name, {**arguments, "project_id": "project 1"})
                    send.assert_called_once()
                    request = send.call_args.args[0]
                    self.assertEqual((request.get_method(), request.full_url),
                                     (method, "http://agentos.invalid/api/agent/v1" + path))
                    self.assertEqual(request.get_header("Authorization"), "Bearer replay-token")
                    self.assertEqual(json.loads(request.data) if request.data is not None else None, body)
                    self.assertEqual(result, raw)
                    self.assertEqual(json.loads(result), payload)


class McpDecisionAndChangesReplayTest(unittest.TestCase):
    """answer_decision's note and request_build_changes, replayed without a socket."""

    def call(self, name, arguments, payload):
        raw = json.dumps(payload)
        env = {"AGENTOS_AGENT_TOKEN": "replay-token", "AGENTOS_BASE_URL": "http://agentos.invalid"}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch(
                "urllib.request.urlopen", return_value=io.BytesIO(raw.encode())) as send:
            self.assertEqual(call_tool(name, arguments), raw)
        send.assert_called_once()
        return send.call_args.args[0]

    def test_answer_forwards_the_note_only_when_given(self):
        schema = TOOLS_BY_NAME["answer_decision"]["inputSchema"]
        self.assertEqual(schema["properties"]["note"], {"type": "string"})
        self.assertNotIn("note", schema["required"])
        for note in ("Keep the old API", None):
            with self.subTest(note=note):
                arguments = {"decision_id": "D1", "choice": "revise" if note else "approve"}
                if note:
                    arguments["note"] = note
                request = self.call("answer_decision", arguments, {"decision_id": "D1", "answered": True})
                self.assertEqual(request.full_url, "http://agentos.invalid/api/agent/v1/decisions/D1/answer")
                self.assertEqual(json.loads(request.data),
                                 {key: value for key, value in arguments.items() if key != "decision_id"})

    def test_request_build_changes_replays_first_and_already_sent_feedback(self):
        first = {"head": "c0ffee", "threads": ["t1"], "text": "a.py:1-2: rename", "already_sent": 0}
        for payload in (first, {**first, "threads": [], "text": "", "already_sent": 1}):
            with self.subTest(already_sent=payload["already_sent"]):
                request = self.call("request_build_changes", {"mission_id": "B 1"}, payload)
                self.assertEqual((request.get_method(), request.full_url),
                                 ("POST", "http://agentos.invalid/api/agent/v1/builds/B%201/review-feedback"))
                self.assertEqual(request.get_header("Authorization"), "Bearer replay-token")
                self.assertEqual(json.loads(request.data), {})


class McpCancelMissionContractTest(unittest.TestCase):
    """Socket-free cancel_mission contract: schema plus mocked forwarding."""

    def test_schema_accepts_string_or_closed_set_structured_reason(self):
        tool = TOOLS_BY_NAME["cancel_mission"]
        reason = tool["inputSchema"]["properties"]["reason"]
        self.assertEqual(reason["oneOf"][0], {"type": "string"})
        cause = reason["oneOf"][1]
        self.assertEqual(cause["type"], "object")
        self.assertEqual(cause["required"], ["tag"])
        self.assertFalse(cause["additionalProperties"])
        self.assertEqual(cause["properties"]["tag"]["enum"], [
            "spec_defect", "environment_defect", "base_moved",
            "owner_pivot", "policy_block", "other",
        ])
        self.assertEqual(cause["properties"]["note"], {"type": "string"})
        self.assertNotIn("reason", tool["inputSchema"]["required"])
        self.assertNotIn("superseded_by", tool["inputSchema"]["required"])

    def test_structured_reason_is_forwarded_unchanged_without_a_socket(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"mission_id": "M1", "state": "CANCELLED"}'

        def fake_urlopen(request):
            captured["request"] = request
            return FakeResponse()

        with unittest.mock.patch.dict(os.environ, {
                "AGENTOS_AGENT_TOKEN": "test-agent-token",
                "AGENTOS_BASE_URL": "http://agentos.invalid"}), \
                unittest.mock.patch("urllib.request.urlopen", fake_urlopen):
            reply = handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "cancel_mission", "arguments": {
                    "mission_id": "M1", "superseded_by": "M2",
                    "reason": {"tag": "other", "note": "new condition"},
                }},
            })

        self.assertNotIn("isError", reply["result"])
        sent = captured["request"]
        self.assertEqual(sent.get_method(), "POST")
        self.assertEqual(
            sent.full_url,
            "http://agentos.invalid/api/agent/v1/missions/M1/cancel")
        self.assertEqual(sent.headers["Authorization"],
                         "Bearer test-agent-token")
        self.assertEqual(json.loads(sent.data.decode("utf-8")), {
            "superseded_by": "M2",
            "reason": {"tag": "other", "note": "new condition"},
        })


class McpDegradedEnvironmentTest(unittest.TestCase):
    """No server, no token: still a clean tool-call error, never a traceback."""

    def _one_shot(self, env_overrides, message):
        env = dict(os.environ)
        env.pop("AGENTOS_AGENT_TOKEN", None)
        env.update(env_overrides)
        proc = subprocess.Popen(
            [sys.executable, "-m", "agentos", "mcp"],
            cwd=REPO_ROOT, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, _ = proc.communicate(input=frame(message), timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover - safety net
            proc.kill()
            proc.communicate()
            raise
        self.assertNotIn("Traceback", stdout.decode())
        return read_reply(io.BytesIO(stdout))

    def test_missing_token_reports_a_tool_call_error(self):
        reply = self._one_shot(
            {"AGENTOS_BASE_URL": "http://127.0.0.1:1"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "doctor", "arguments": {}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn(
            "AGENTOS_AGENT_TOKEN", reply["result"]["content"][0]["text"])

    def test_unreachable_server_reports_a_tool_call_error(self):
        reply = self._one_shot(
            {"AGENTOS_BASE_URL": "http://127.0.0.1:1",
             "AGENTOS_AGENT_TOKEN": "test-agent-token"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "doctor", "arguments": {}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn(
            "cannot reach the Agent API",
            reply["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()


class McpTransportEdgeReplayTest(unittest.TestCase):
    """Every edge crosses stdio framing, tool dispatch and injected HTTP I/O."""

    def replay_scenario(self, name):
        from agentos.mcp import DEFAULT_PROTOCOL_VERSION, serve_stdio

        steps = work_transport_edge_fixtures()[name]
        replay = edge_replay(steps)
        messages = []
        for index, step in enumerate(steps):
            if name == "reconnect" and index == 2:
                # A reconnected MCP session initializes before its fresh read.
                messages.append({"jsonrpc": "2.0", "id": "reconnected", "method": "initialize",
                                 "params": {"protocolVersion": DEFAULT_PROTOCOL_VERSION}})
            messages.append({"jsonrpc": "2.0", "id": index,
                             "method": step.get("rpc_method", "tools/call"),
                             "params": step.get("params", {
                                 "name": step.get("tool"), "arguments": step.get("arguments")})})
        output = io.BytesIO()
        with unittest.mock.patch.dict(os.environ, {
                "AGENTOS_AGENT_TOKEN": "edge-token", "AGENTOS_BASE_URL": "http://agent.test"}), \
                unittest.mock.patch("urllib.request.urlopen", side_effect=replay):
            code = serve_stdio(io.BytesIO(b"".join(frame(message) for message in messages)), output)
        self.assertEqual(code, 0)
        output.seek(0)
        replies = [read_reply(output) for _ in messages]
        self.assertEqual(output.read(), b"", "only the expected framed replies reach stdout")
        self.assertEqual([reply["id"] for reply in replies], [message["id"] for message in messages])
        by_id = {reply["id"]: reply for reply in replies}
        if name == "reconnect":
            self.assertEqual(by_id["reconnected"]["result"]["protocolVersion"], DEFAULT_PROTOCOL_VERSION)
        self.assertEqual(replay.outcomes, [])
        requests = iter(replay.requests)
        for index, step in enumerate(steps):
            reply = by_id[index]
            if "rpc_method" in step:
                self.assertEqual(reply["error"]["code"], step["error_code"])
                self.assertIn("unsupported_protocol_version", reply["error"]["message"])
                self.assertIn(step["params"]["protocolVersion"], reply["error"]["message"])
                self.assertNotIn("result", reply)
                continue
            request = next(requests)
            self.assertEqual((request.get_method(), request.full_url),
                             (step["method"], "http://agent.test" + step["route"]))
            self.assertEqual(request.get_header("Authorization"), "Bearer edge-token")
            self.assertEqual(json.loads(request.data) if request.data is not None else None,
                             step.get("request"))
            result = reply["result"]
            self.assertEqual([item["type"] for item in result["content"]], ["text"])
            text = result["content"][0]["text"]
            if "read_error" in step:
                self.assertTrue(result["isError"])
                self.assertIn("cannot reach the Agent API", text)
                self.assertIn(str(step["read_error"]), text)
            elif step["status"] >= 400:
                self.assertTrue(result["isError"])
                self.assertIn(f"HTTP {step['status']} {step['body']['error']}:", text)
                self.assertEqual(json.loads(text.split("\n", 1)[1]), step["body"])
            else:
                self.assertFalse(result.get("isError", False))
                self.assertEqual(json.loads(text), step["body"])
        self.assertIsNone(next(requests, None), "no retries or extra requests")
        return steps, replay, by_id

    def test_stale_revision_preserves_current_revision_details(self):
        self.replay_scenario("stale_revision")

    def test_revoked_permission_preserves_the_server_refusal(self):
        self.replay_scenario("revoked_permission")

    def test_reconnect_performs_a_fresh_read_and_exposes_latest_build(self):
        steps, replay, replies = self.replay_scenario("reconnect")
        self.assertEqual([request.get_method() for request in replay.requests], ["GET"] * 3)
        self.assertIsNot(replay.requests[1], replay.requests[2])
        latest = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(latest, steps[-1]["body"])
        self.assertEqual((latest["state"], latest["revision"]), ("Finished", 9))

    def test_missed_events_exposes_only_returned_snapshots(self):
        steps, replay, replies = self.replay_scenario("missed_events")
        snapshots = [json.loads(replies[index]["result"]["content"][0]["text"])
                     for index in range(len(steps))]
        self.assertEqual([item["revision"] for item in snapshots], [1, 9])
        self.assertEqual([item["state"] for item in snapshots], ["Building", "Finished"])
        self.assertTrue(all(request.data is None for request in replay.requests))

    def test_duplicate_requests_preserve_body_and_identity_and_expose_conflict(self):
        steps, replay, replies = self.replay_scenario("duplicate_requests")
        first, repeated, conflicting = replay.requests
        self.assertEqual(first.data, repeated.data, "repeat preserves the exact serialized body")
        self.assertEqual(first.header_items(), repeated.header_items())
        self.assertNotEqual(first.data, conflicting.data)
        self.assertEqual([json.loads(request.data)["request_id"] for request in replay.requests],
                         [steps[0]["request"]["request_id"]] * 3)
        self.assertTrue(json.loads(replies[1]["result"]["content"][0]["text"])["already_attached"])
        self.assertTrue(replies[2]["result"]["isError"])

    def test_unavailable_proof_stays_an_error(self):
        self.replay_scenario("unavailable_proof")

    def test_unknown_cost_stays_unknown(self):
        _steps, _replay, replies = self.replay_scenario("unknown_cost")
        self.assertIsNone(json.loads(replies[0]["result"]["content"][0]["text"])["cost"])

    def test_unsupported_protocol_version_fails_explicitly_without_http(self):
        _steps, replay, _replies = self.replay_scenario("unsupported_protocol_version")
        self.assertEqual(replay.requests, [])


class McpSharedWorkContractTest(unittest.TestCase):
    def check_case(self, case):
        from agentos.mcp import ToolCallError
        from tests.test_work_cli import Replay
        from tests.test_work_product_api import assert_work_contract

        replay = Replay((case["status"], case["body"]))
        with unittest.mock.patch.dict(os.environ, {
                "AGENTOS_AGENT_TOKEN": "contract-token",
                "AGENTOS_BASE_URL": "http://agent.test"}), \
                unittest.mock.patch("urllib.request.urlopen", side_effect=replay):
            if case["status"] < 400:
                result = call_tool(case["tool"], case["arguments"])
                self.assertEqual(result, json.dumps(case["body"]))
                payload = json.loads(result)
            else:
                with self.assertRaises(ToolCallError) as caught:
                    call_tool(case["tool"], case["arguments"])
                payload = json.loads(str(caught.exception).split("\n", 1)[1])
                self.assertIn(f"HTTP {case['status']} {payload['error']}:", str(caught.exception))
        self.assertEqual(len(replay.requests), 1)
        request = replay.requests[0]
        self.assertEqual(request.get_method(), case["method"])
        self.assertEqual(request.full_url, "http://agent.test" + case["route"])
        self.assertEqual(request.get_header("Authorization"), "Bearer contract-token")
        self.assertEqual(json.loads(request.data) if request.data is not None else None,
                         case.get("request"))
        assert_work_contract(self, case, case["status"], payload)

    def test_every_shared_case_through_call_tool(self):
        from tests.test_work_product_api import work_contract_cases
        for case in work_contract_cases():
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_shared_contract_rejects_renamed_field(self):
        from tests.test_work_product_api import renamed_work_contract_case
        with self.assertRaises(AssertionError):
            self.check_case(renamed_work_contract_case())
