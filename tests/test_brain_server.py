"""HTTP + driver surface for the resident Operator Brain (Phase 1b).

The brain endpoints are cockpit web API (/api/v1/brain/*): GETs are pure
projections, the one POST is CSRF-protected and only records intent — every
actual action still flows through the brain's own graph-audited loop.
"""

import contextlib
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from support import load_scaled, wait_until
from types import SimpleNamespace
from unittest import mock

from agentos.brain import BRAIN_EPOCH, OperatorBrain, thread_view
from agentos.brain_driver import phase, prepare_operator_driver
from agentos.server import (
    TS_LOGIN_HEADER, BrainDriver, BrainRuntime, _post_agent_mission_approve,
    _post_browser_decision_answer, make_handler,
)
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph
from agentos.storage.runtime import http_authority
from agentos.storage.service_jobs import ServiceJobs

try:
    from tests.test_service_loop import (
        APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal)
except ModuleNotFoundError:
    from test_service_loop import APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal

LOGIN = "owner@example.invalid"
# Native browser authority: the host's one linked login, reached from loopback.
CSRF = {"Cookie": "agentos_csrf=brain1", "X-Agentos-Csrf": "brain1", TS_LOGIN_HEADER: LOGIN}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ServedProjectCase(NativeCase):
    """One served native project for the whole class. The class's tests share
    one server and its graph, as they shared one SQLite graph before."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._resources = contextlib.ExitStack()
        try:
            cls.serve_project()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def serve_project(cls):
        from tools.postgres_rehearsal import scoped_identity
        from agentos.storage.blobs import BlobStore
        from agentos.storage.database import Database
        from agentos.storage.identity import IdentityAdmin
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.service import PostgresServicePersistence

        cls.scope, _, cls.project, _ = scoped_identity(cls.admin, cls.__qualname__)
        cls.identities = IdentityAdmin(cls.admin)
        cls.database = Database(cls.runtime_dsn)
        cls._resources.callback(cls.database.close)
        cls.root = Path(cls._resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        blobs = BlobStore(cls.root / "blobs")
        cls.graph = ProjectGraph(cls.database, cls.scope, cls.project, blobs=blobs)
        cls.graph.runtime_config = {"browser_login": LOGIN}
        cls.persistence = PostgresServicePersistence(
            cls.graph, blobs=blobs, notification_channels=[],
            host=cls.identities.host(cls.scope.workspace, "brain server fixture"))

    @classmethod
    def serve(cls, **brain):
        handler = make_handler(cls.service, cls.jobs, ts_identity=LOGIN,
                               **brain, **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

        def stop():
            cls.server.shutdown()
            cls.server.server_close()
            cls.server_thread.join()
        cls._resources.callback(stop)

    @classmethod
    def tearDownClass(cls):
        try:
            cls._resources.close()
        finally:
            super().tearDownClass()

    def setUp(self):
        # The class-wide project above replaces NativeCase's per-test one.
        pass

    def _open(self, path):
        return urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", headers={TS_LOGIN_HEADER: LOGIN}))

    def _request(self, path, *, method="GET", body=None, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", TS_LOGIN_HEADER: LOGIN,
                     **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read() or b"{}")
            finally:
                error.close()


class FakeBrain:
    """Digest-driven double for the driver's when-to-run contract."""

    def __init__(self):
        self.digest = "d0"
        self.runs = 0

    def sense(self):
        return {}, self.digest

    def progress_digest(self, _state):
        return self.digest

    def run_progress_turn(self, *, observed_progress):
        self.runs += 1
        return {
            "status": "idle", "report": "ok", "turns": 1,
            "progress": {"after": observed_progress},
        }


class BrainServerTest(ServedProjectCase):
    @classmethod
    def serve_project(cls):
        super().serve_project()
        root = cls.root
        cls.repo = root / "repo"
        cls.repo.mkdir()
        _git(cls.repo, "init", "-b", "main")
        (cls.repo / "README.md").write_text("hi\n")
        _git(cls.repo, "add", "-A")
        _git(cls.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        cls.service = MissionService(
            cls.graph, state_root=root / "state",
            oracle_transports={"stub": StubOracle(
                "stub", [proposal() for _ in range(4)]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": StubEngine("true")}, persistence=cls.persistence,
        )
        cls._resources.callback(cls.service.notifier.close)
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        cls.runtime = BrainRuntime.__new__(BrainRuntime)
        cls.runtime.service, cls.runtime.jobs = cls.service, cls.jobs
        cls.runtime.repo_root = str(cls.repo.resolve())
        cls.runtime._lock = threading.RLock()
        cls.runtime._signature = ("test",)
        cls.runtime._retiring_drivers = []
        cls.runtime.error = None
        cls.runtime.assistant = OperatorBrain(
            cls.service, cls.repo, transport="stub", role="assistant")
        cls.runtime.operator = OperatorBrain(
            cls.service, cls.repo, transport="stub", role="operator")
        cls.runtime.assistant_driver = BrainDriver(
            cls.runtime.assistant, interval=3600.0, monitor=False)
        cls.runtime.operator_driver = BrainDriver(
            cls.runtime.operator, interval=3600.0, monitor=False)
        cls.runtime.reconfigure = mock.Mock()
        cls._resources.callback(cls.runtime.close)
        cls.brain = cls.runtime.operator
        cls.driver = cls.runtime.operator_driver
        cls.serve(brain_runtime=cls.runtime)

    def test_status_reports_enabled_brain(self):
        status, payload = self._request("/api/v1/brain/status")
        self.assertEqual(status, 200)
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["roles"]["assistant"]["transport"], "stub")
        self.assertEqual(payload["roles"]["operator"]["transport"], "stub")
        self.assertEqual(payload["repo_root"], str(self.repo.resolve()))
        operator = payload["roles"]["operator"]
        self.assertIsInstance(operator["has_active_mission"], bool)
        self.assertIsInstance(operator["queued_follow_up_count"], int)
        self.assertIsInstance(operator["queued_steer_count"], int)
        self.assertIn("active_branch", operator)
        self.assertIn("last", operator)
        self.assertEqual(operator["dashboard"]["contract_version"], 2)
        self.assertIn(operator["dashboard"]["now"]["state"], {
            "ready", "caught_up", "paused", "completed", "working",
            "watching", "waiting", "needs_you", "problem",
        })
        self.assertIsInstance(operator["dashboard"]["next"], list)
        self.assertIsInstance(operator["dashboard"]["recent"], list)

    def test_scope_is_identical_in_status_and_thread(self):
        idea = self.graph.put_node("Idea", {
            "text": "Scoped server proof", "status": "queued",
            "repository_root": str(self.repo.resolve()),
        }, {"creator": "test"})
        self.brain.nudge(f"Handle only {idea.id}")

        status_code, status = self._request("/api/v1/brain/status")
        thread_code, thread = self._request("/api/v1/brain/thread")

        self.assertEqual((status_code, thread_code), (200, 200))
        status_scope = status["roles"]["operator"]["standing_intent"]["scope"]
        thread_scope = thread["roles"]["operator"]["goal"]["scope"]
        self.assertEqual(status_scope, thread_scope)
        self.assertTrue(status_scope["bounded"])
        self.assertEqual(status_scope["target_count"], 1)
        self.assertEqual(status_scope["targets"][0]["id"], idea.id)

    def test_brain_page_served_with_csrf_cookie(self):
        with self._open("/brain") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("agentos_csrf=", response.headers.get("Set-Cookie", ""))
            body = response.read().upper()
            self.assertIn(b"ASSISTANT", body)
            self.assertIn(b"OPERATOR", body)
            self.assertIn(b"SET ASSIGNMENT", body)

    def test_shared_browser_runtime_is_served(self):
        expected = {"shared.js": b"csrfToken",
                    "brain.js": b"BrainDashboardUI"}
        for asset, marker in expected.items():
            with self.subTest(asset=asset):
                with self._open(f"/{asset}") as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("javascript", response.headers["Content-Type"])
                    self.assertIn(marker, response.read())

    def test_brain_page_separates_messages_from_goal_changes(self):
        with self._open("/brain") as response:
            body = response.read().decode()
        self.assertIn('data-brain-role="assistant"', body)
        self.assertIn('data-brain-role="operator"', body)
        self.assertIn('for="brain-message">Ask Assistant', body)
        self.assertIn('id="brain-goal-dialog"', body)
        self.assertIn('id="brain-goal-save"', body)
        self.assertIn('id="brain-message-mode"', body)
        self.assertIn('After current Build', body)
        self.assertIn('Change approach after Build', body)
        self.assertIn('id="brain-branch-origin"', body)
        self.assertNotIn('placeholder="Ask anything, or /goal', body)

        with self._open("/app.js") as response:
            script = response.read().decode()
        with self._open("/brain.js") as response:
            dashboard_script = response.read().decode()
        self.assertIn('function openBrainGoal()', script)
        self.assertIn('message: `/goal ${goal}`, agent_role: "operator"', script)
        self.assertIn('goalButton.textContent = goal ? "Change assignment" : "Set assignment"', script)
        self.assertIn('data-brain-goal-action="${goalStatus === "active" ? "pause" : "resume"}"', dashboard_script)
        self.assertIn("window.BrainDashboardUI.renderRole", script)
        self.assertIn('function updateBrainGoal(action)', script)
        self.assertIn('message: `/${action}`, agent_role: "operator"', script)
        self.assertIn('status.roles?.assistant', script)
        self.assertIn('status.roles?.operator', script)
        self.assertIn('thread.roles?.assistant', script)
        self.assertIn('thread.roles?.operator', script)
        self.assertIn('agent_role: sentRole', script)
        self.assertIn('entry.in_reply_to === pendingAssistantTurnId', script)
        self.assertIn('goal && goal.status === "active"', script)
        self.assertIn('!operatorHasActiveGoal', script)
        self.assertIn('{ parent_turn_id: parentTurnId }', script)
        self.assertIn('data-brain-branch-from', script)
        self.assertIn('Change approach from here', script)
        self.assertIn('Branch details', script)
        self.assertIn('entry.proposal_digest', script)
        # Receipt phrasing lives in brain.js's sendReceipt since #1139.
        self.assertIn('Follow-up queued until the current Build finishes.', dashboard_script)
        self.assertIn('Approach change queued until the current Build finishes.', dashboard_script)
        self.assertIn('Operator received your message.', dashboard_script)

    def test_brain_page_uses_shared_structured_turn_contract(self):
        with self._open("/app.js") as response:
            body = response.read().decode()
        self.assertIn("function renderDirectorTurn(entry)", body)
        self.assertIn("entry.summary || entry.text", body)
        self.assertIn("entry.action_label", body)
        self.assertIn("function hasDistinctTurnAction(entry)", body)
        self.assertIn("hasDistinctTurnAction(entry)", body)
        self.assertIn("function hasDistinctTurnState(entry)", body)
        self.assertIn("hasDistinctTurnState(entry) ? entry.state_label", body)
        self.assertIn('class="director-turn-result"', body)
        self.assertNotIn('`Result: ${entry.result}`', body)
        self.assertIn("entry.state_label", body)
        self.assertIn(
            'entry.kind === "authorization" && entry.answered === false', body)
        self.assertIn("Full details", body)
        self.assertIn("directorThread.scrollTop = directorThread.scrollHeight", body)
        self.assertNotIn("function humanAction", body)
        renderer = body.split("function renderDirectorTurn(entry)", 1)[1]
        renderer = renderer.split(
            "\n}\n\nfunction renderBrainBranchOrigin", 1)[0]
        self.assertNotIn("replace", renderer)

    def test_message_requires_csrf(self):
        status, _ = self._request(
            "/api/v1/brain/message", method="POST", body={"message": "x"})
        self.assertEqual(status, 403)

    def test_message_requires_explicit_agent_role(self):
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "x"}, headers=CSRF)
        self.assertEqual(status, 400)
        self.assertEqual(payload["detail"],
                         "agent_role must be assistant or operator")

    def test_casual_message_is_chat_and_preserves_intent(self):
        existing = self.brain.nudge("Keep the existing mission.")
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "hi", "agent_role": "assistant"}, headers=CSRF)
        self.assertEqual(status, 202)
        self.assertEqual(payload["status"], "accepted")
        self.assertEqual(payload["classification"], "conversation")
        self.assertEqual(payload["standing_intent"]["id"], existing["id"])
        self.assertEqual(payload["previous_standing_intent"]["id"], existing["id"])
        self.assertTrue(self.runtime.assistant_driver._wake.is_set())

        status, snapshot = self._request("/api/v1/brain/status")
        self.assertEqual(snapshot["roles"]["operator"]["standing_intent"]["statement"],
                         "Keep the existing mission.")

        status, thread = self._request("/api/v1/brain/thread")
        self.assertEqual(status, 200)
        owner = [e for e in thread["roles"]["assistant"]["entries"]
                 if e["role"] == "owner"]
        self.assertTrue(owner)
        self.assertEqual(owner[-1]["text"], "hi")
        self.assertEqual(owner[-1]["kind"], "chat")

    def test_operator_casual_chat_is_a_bounded_client_error(self):
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "hi", "agent_role": "operator"}, headers=CSRF)

        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "brain.assistant_role_required")

    def test_explicit_message_replaces_intent_and_acknowledges_both(self):
        previous = self.brain.standing_intent()
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "replace standing intent: Ship the operator brain.",
                  "agent_role": "operator"},
            headers=CSRF)
        self.assertEqual(status, 202)
        self.assertEqual(payload["classification"], "intent_replacement")
        self.assertEqual(payload["previous_standing_intent"], previous)
        self.assertEqual(payload["standing_intent"]["statement"],
                         "Ship the operator brain.")
        _, thread = self._request("/api/v1/brain/thread")
        ack = [entry for entry in thread["roles"]["operator"]["entries"]
               if entry["kind"] == "intent_replacement"][-1]
        self.assertIn(previous["statement"], ack["text"])
        self.assertIn("Ship the operator brain.", ack["text"])

    def test_message_rejects_empty_body(self):
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "   ", "agent_role": "assistant"}, headers=CSRF)
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_request")

    def test_explicit_follow_up_mode_reaches_durable_thread(self):
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "Recheck the compact layout.",
                  "mode": "follow_up", "agent_role": "operator"}, headers=CSRF)
        self.assertEqual(status, 202)
        self.assertEqual(payload["classification"], "follow_up")
        self.assertIn(payload["queue_state"], {"queued", "ready"})
        _, thread = self._request("/api/v1/brain/thread")
        follow_up = next(
            entry for entry in thread["roles"]["operator"]["entries"]
            if entry["id"] == payload["turn_id"])
        self.assertEqual(follow_up["kind"], "follow_up")
        self.assertEqual(
            follow_up["state_label"],
            "Queued" if payload["queue_state"] == "queued" else "Ready")

        status, steered = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "Use the smaller approach.", "mode": "steer",
                  "agent_role": "operator",
                  "parent_turn_id": payload["turn_id"]},
            headers=CSRF)
        self.assertEqual(status, 202)
        self.assertEqual(steered["classification"], "steer")
        _, thread = self._request("/api/v1/brain/thread")
        steer = next(
            entry for entry in thread["roles"]["operator"]["entries"]
            if entry["id"] == steered["turn_id"])
        self.assertEqual(steer["kind"], "steer")
        self.assertEqual(steered["branch_id"], steered["turn_id"])
        self.assertEqual(steered["branch_origin_id"], payload["turn_id"])
        self.assertEqual(steer["branch_origin_id"], payload["turn_id"])
        self.assertEqual(steer["branch_origin_summary"],
                         "Recheck the compact layout.")

    def test_get_thread_never_mutates(self):
        # The native graph's mutation token moves on any graph write.
        before = self.graph.mutation_token()
        self._request("/api/v1/brain/thread")
        self._request("/api/v1/brain/status")
        self.assertEqual(self.graph.mutation_token(), before)


class BrainDisabledTest(ServedProjectCase):
    @classmethod
    def serve_project(cls):
        super().serve_project()
        cls.service = MissionService(
            cls.graph, state_root=cls.root / "state",
            oracle_transports={"stub": StubOracle("stub", [])},
            engines={"stub": StubEngine("true")}, persistence=cls.persistence,
        )
        cls._resources.callback(cls.service.notifier.close)
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        cls.serve()

    def test_disabled_surface_is_honest(self):
        status, payload = self._request("/api/v1/brain/status")
        self.assertEqual(status, 200)
        self.assertFalse(payload["enabled"])
        self.assertEqual(
            payload["roles"]["operator"]["dashboard"]["now"]["state"],
            "off")
        self.assertEqual(
            payload["roles"]["operator"]["dashboard"]["now"]
            ["primary_action"]["kind"],
            "open_settings")
        self.assertEqual(payload["roles"]["assistant"]["role"], "assistant")
        status, payload = self._request("/api/v1/brain/thread")
        self.assertEqual(status, 200)
        self.assertFalse(payload["enabled"])
        self.assertEqual(payload["roles"]["assistant"]["entries"], [])
        self.assertEqual(payload["roles"]["operator"]["entries"], [])
        self.assertEqual(payload["previous"]["count"], 0)
        self.assertEqual(payload["previous"]["entries"], [])
        status, payload = self._request(
            "/api/v1/brain/message", method="POST",
            body={"message": "hello"},
            headers={"Cookie": "agentos_csrf=x", "X-Agentos-Csrf": "x", TS_LOGIN_HEADER: LOGIN})
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "brain_disabled")


class BrainEffortTest(NativeGraphCase):
    """The owner's chosen reasoning effort must reach the model turn."""

    def test_effort_reaches_transport_and_decision_event(self):
        try:
            from tests.test_brain import (
                Service as ServiceDouble, ScriptedTransport,
                proposal as brain_proposal)
        except ModuleNotFoundError:
            from test_brain import (
                Service as ServiceDouble, ScriptedTransport,
                proposal as brain_proposal)
        repo = self.root / "repo"
        repo.mkdir()
        graph = self.graph
        transport = ScriptedTransport(brain_proposal())
        service = ServiceDouble(graph, {"scripted": transport})
        brain = OperatorBrain(service, repo, transport="scripted",
                              effort="high")
        brain.nudge("Report status.")
        brain.step()
        self.assertEqual(transport.calls[0]["reasoning_effort"], "high")
        decisions = [n for n in graph.nodes_of_type("Event", limit=100)
                     if n.payload.get("kind") == "operator_brain.decision"]
        self.assertEqual(decisions[0].payload.get("effort"), "high")

    def test_claude_transport_passes_effort_flag(self):
        from agentos.oracle import transport as transport_module
        recorded = {}

        def fake_run_streaming(argv, **kwargs):
            recorded["argv"] = argv
            return ('{"type":"result","result":"ok","session_id":"s"}', 0, "")

        claude = transport_module.ClaudeOracleTransport(
            executable=Path("/fake/claude"))
        original = transport_module._run_streaming
        transport_module._run_streaming = fake_run_streaming
        try:
            claude.run_turn(prompt="p", workdir=Path("/tmp"),
                            reasoning_effort="high")
            argv = recorded["argv"]
            self.assertIn("--effort", argv)
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            claude.run_turn(prompt="p", workdir=Path("/tmp"))
            self.assertNotIn("--effort", recorded["argv"])
        finally:
            transport_module._run_streaming = original

    def test_oracle_expected_duration_reports_without_ending_turn(self):
        from agentos.oracle import transport as transport_module
        class Process:
            returncode = 0

            @staticmethod
            def communicate(*, input):
                return b"done", b""

        lifecycle = []

        def popen(*_args, **_kwargs):
            lifecycle.append("spawned")
            return Process()

        class WatchdogFuture:
            def __init__(self, call):
                self.call = call
                self.observations = 0

            def result(self, *, timeout):
                self.observations += 1
                if self.observations == 1:
                    raise transport_module.FutureTimeout
                return self.call()

        class WatchdogPool:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def submit(self, call):
                return WatchdogFuture(call)

        with mock.patch.object(
                transport_module, "ThreadPoolExecutor", WatchdogPool), \
                mock.patch.object(
                    transport_module.subprocess, "Popen",
                    side_effect=popen,
                ), \
                mock.patch("builtins.print") as report:
            stdout, code, stderr = transport_module._run_streaming(
                ["provider"], workdir=Path("/tmp"), prompt="plan",
                timeout_seconds=0.001, stream_path=None,
                on_launch=lambda: lifecycle.append("admitted"),
            )
        self.assertEqual((stdout, code, stderr), ("done", 0, ""))
        self.assertEqual(lifecycle, ["spawned", "admitted"])
        report.assert_any_call(
            "oracle watchdog: turn_alive=true output_bytes=0 "
            "expected_duration_seconds=0.001 verdict=unchanged",
            flush=True,
        )


class TurnStallCeilingTest(unittest.TestCase):
    """A turn that runs past its expected duration and writes nothing new
    for another expected duration is ended by the watchdog; a turn that
    keeps streaming is not."""

    def test_silent_turn_is_terminated_with_a_named_stderr_note(self):
        from agentos.oracle import transport as transport_module
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(transport_module,
                                  "TURN_WATCHDOG_REPORT_SECONDS", 0.1), \
                mock.patch("builtins.print") as report:
            started = time.monotonic()
            stdout, code, stderr = transport_module._run_streaming(
                ["/bin/sleep", "30"], workdir=Path(tmp), prompt="",
                timeout_seconds=0.3, stream_path=Path(tmp) / "stream")
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(stdout, "")
            self.assertNotEqual(code, 0)
            self.assertIn("oracle watchdog: turn stalled: terminated after",
                          stderr)
            printed = " ".join(str(c.args[0]) for c in report.call_args_list)
            self.assertIn("verdict=stalled", printed)
            self.assertIn("action=terminate", printed)
            started = time.monotonic()
            stdout, code, stderr = transport_module._run_streaming(
                ["/bin/sleep", "30"], workdir=Path(tmp), prompt="",
                timeout_seconds=0.3, stream_path=None)
            self.assertLess(time.monotonic() - started, 10,
                            "without a stream the ceiling is twice expected")
            self.assertIn("turn stalled", stderr)

    def test_streaming_turn_is_left_alone(self):
        from agentos.oracle import transport as transport_module
        script = ("for i in 1 2 3 4 5 6 7 8; do echo tick; sleep 0.15; done; "
                  "echo done")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(transport_module,
                                  "TURN_WATCHDOG_REPORT_SECONDS", 0.1), \
                mock.patch("builtins.print"):
            stdout, code, stderr = transport_module._run_streaming(
                ["/bin/sh", "-c", script], workdir=Path(tmp), prompt="",
                timeout_seconds=0.3, stream_path=Path(tmp) / "stream")
        self.assertEqual(code, 0)
        self.assertIn("done", stdout)
        self.assertNotIn("stalled", stderr)


class BrainThreadPagingTest(unittest.TestCase):
    """Cockpit polling reads a bounded thread and a cached status (idea 01M5X3E008)."""

    def runtime(self):
        from agentos.server import BrainRuntime
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime._signature = ("fixture",)
        runtime._lock = threading.RLock()
        runtime.service = SimpleNamespace(graph=SimpleNamespace(mutation_token=lambda: self.token))
        self.token = 1
        return runtime

    def test_query_bounds_are_validated(self):
        from urllib.parse import urlsplit
        from agentos.server import BRAIN_THREAD_PAGE, brain_thread_query
        self.assertEqual(brain_thread_query(urlsplit("/api/v1/brain/thread")),
                         {"limit": BRAIN_THREAD_PAGE, "before": None, "role": None})
        self.assertEqual(brain_thread_query(urlsplit("/t?limit=5&before=01ABC&role=operator")),
                         {"limit": 5, "before": "01ABC", "role": "operator"})
        for bad in ("/t?limit=0", "/t?limit=501", "/t?role=root", "/t?before=..%2Fx", "/t?limit=x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                brain_thread_query(urlsplit(bad))

    def test_older_pages_come_from_before_and_newest_from_the_bounded_read(self):
        runtime = self.runtime()
        entries = [{"id": f"0{i:03d}"} for i in range(10)]
        calls = []

        def read(*, role=None, previous_only=False, limit=200):
            calls.append((role, previous_only, limit))
            return (entries if limit is None else entries[-limit:]), None
        runtime._thread_entries = read
        self.assertEqual(runtime._role_page("operator", 3, None), (entries[-3:], None))
        self.assertEqual(runtime._role_page("operator", 3, "0005"), (entries[2:5], None))
        self.assertEqual(calls, [("operator", False, 3), ("operator", False, None)])

    def test_previous_history_is_read_once_per_configuration(self):
        runtime = self.runtime()
        reads = []
        runtime._thread_entries = lambda **kwargs: reads.append(kwargs) or ([{"id": "old"}], None)
        runtime._previous_entries(); runtime._previous_entries()
        self.assertEqual(len(reads), 1)
        runtime._signature = ("changed",)
        runtime._previous_entries()
        self.assertEqual(len(reads), 2)

    def test_status_is_reused_only_while_the_graph_is_unchanged(self):
        runtime = self.runtime()
        runtime.reconfigure = lambda: None
        built = []
        runtime._status_uncached = lambda: built.append(1) or {"n": len(built)}
        self.assertEqual(runtime.status(), {"n": 1})
        self.assertEqual(runtime.status(), {"n": 1}, "unchanged graph: the cached projection")
        self.token = 2
        self.assertEqual(runtime.status(), {"n": 2}, "a graph write recomputes at once")


class ThreadViewTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def _memory(self, statement, supersedes=None):
        node = self.graph.put_node("Memory", {
            "scope": {"repo_root": str(self.repo.resolve()), "slug": None},
            "kind": "constraint", "statement": statement, "detail": "",
            "tags": ["operator-brain", "standing-intent"],
        }, {"creator": "brian"})
        if supersedes:
            self.graph.put_edge(node.id, supersedes, "supersedes")
        return node

    def test_current_role_view_bounds_event_history_before_projection(self):
        node = self.graph.put_node('Event', {'kind': 'operator_brain.action',
            'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator',
            'repo_root': str(self.repo.resolve()), 'status': 'success'}, {'creator': 'test'})
        consumed = []
        def reader(**filters):
            for _ in range(400):
                consumed.append(node.id)
                yield node
            raise AssertionError('current-role view consumed more than its event window')
        with mock.patch.object(
                self.graph, "iter_events_with_kind_prefix",
                side_effect=reader) as events:
            thread_view(
                self.graph, self.repo, limit=40,
                brain_epoch=BRAIN_EPOCH, agent_role="operator")

        self.assertEqual(len(consumed), 400)
        self.assertEqual(events.call_args.kwargs["payload_equals"], {
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
        })

    def test_projection_orders_and_classifies_turns(self):
        first = self._memory("Do A")
        self.graph.put_node("Event", {
            "kind": "operator_brain.decision", "action": "report_only",
            "target": {"message": "Quiet."}, "rationale": "Nothing to do.",
            "ask_first": False, "model": "m"}, {"creator": "operator-brain"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "report_only",
            "target": {"message": "Quiet."}, "status": "success",
            "report": "All quiet."}, {"creator": "operator-brain"})
        self._memory("Do B instead", supersedes=first.id)
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "repo_root": str(self.repo.resolve()),
            "title": "Allow?", "question": "Approve mission M?",
            "options": ["authorize", "reject"], "action": "approve"},
            {"creator": "operator-brain"})

        entries = thread_view(self.graph, self.repo)
        self.assertEqual([e["kind"] for e in entries],
                         ["intent", "decision", "action", "intent",
                          "authorization"])
        self.assertTrue(entries[0]["superseded"])
        self.assertEqual(entries[0]["state_label"], "Superseded")
        self.assertFalse(entries[3]["superseded"])
        self.assertEqual(entries[1]["text"], "Nothing to do.")
        self.assertEqual(entries[1]["summary"], "Nothing to do.")
        self.assertNotIn("action_label", entries[1])
        self.assertEqual(entries[2]["text"], "All quiet.")
        self.assertEqual(entries[2]["summary"], "All quiet.")
        self.assertFalse(entries[4]["answered"])
        self.assertEqual(entries[4]["summary"], "Review Build")
        self.assertEqual(entries[4]["action_label"], "Review Build")
        self.assertEqual(entries[4]["action"], "approve")
        self.assertEqual(entries[4]["state_label"], "Waiting for you")
        self.assertIn("wait", entries[4]["consequence"].lower())
        self.assertEqual(entries[4]["text"], "Approve mission M?")
        self.assertTrue(all(entry.get("created_at") for entry in entries))

        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "codex"},
            {"creator": "codex"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        entries = thread_view(self.graph, self.repo)
        self.assertTrue(entries[4]["answered"])
        self.assertEqual(entries[4]["choice"], "authorize")
        self.assertEqual(entries[4]["state_label"], "Authorized")
        self.assertIn("not completed", entries[4]["consequence"])
        self.assertEqual(entries[4]["receipt"]["status"], "accepted")
        self.assertEqual(entries[4]["receipt"]["actor"], "codex")
        self.assertEqual(entries[4]["receipt"]["answer_id"], answer.id)

        completed = self.graph.put_node("Event", {
            "kind": "operator_brain.action",
            "repo_root": str(self.repo.resolve()),
            "authorization_id": decision.id,
            "action": "approve", "status": "success",
            "report": "Approve completed successfully.",
            "result": {"state": "APPROVED"},
        }, {"creator": "operator-brain"})
        finished = next(
            entry for entry in thread_view(self.graph, self.repo)
            if entry["id"] == decision.id)
        self.assertEqual(finished["state_label"], "Completed")
        self.assertNotIn("consequence", finished)
        self.assertEqual(finished["receipt"]["status"], "succeeded")
        self.assertTrue(finished["receipt"]["effect"])
        self.assertEqual(finished["receipt"]["result_event_id"], completed.id)
        self.assertEqual(finished["receipt"]["resulting_state"], "APPROVED")

    def test_follow_up_projection_shows_queue_then_delivery(self):
        follow_up = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_follow_up",
            "repo_root": str(self.repo.resolve()),
            "message": "Check the compact layout after this Build.",
            "queue_state": "queued",
        }, {"creator": "brian"})
        queued = thread_view(self.graph, self.repo)[-1]
        self.assertEqual(queued["kind"], "follow_up")
        self.assertEqual(queued["summary"],
                         "Check the compact layout after this Build.")
        self.assertEqual(queued["state_label"], "Queued")
        self.assertIn("after the current Build settles", queued["consequence"])

        processing = self.graph.put_node("Event", {
            "kind": "operator_brain.chat_processing",
            "repo_root": str(self.repo.resolve()),
        }, {"creator": "operator-brain"})
        self.graph.put_edge(processing.id, follow_up.id, "derived_from")
        delivered = next(
            entry for entry in thread_view(self.graph, self.repo)
            if entry["id"] == follow_up.id)
        self.assertEqual(delivered["state_label"], "Delivered")

    def test_steer_projection_names_safe_boundary_consequence(self):
        steer = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_steer",
            "repo_root": str(self.repo.resolve()),
            "message": "Use the simpler approach.",
            "queue_state": "queued",
        }, {"creator": "brian"})
        entry = next(
            row for row in thread_view(self.graph, self.repo)
            if row["id"] == steer.id)
        self.assertEqual(entry["kind"], "steer")
        self.assertEqual(entry["state_label"], "Queued")
        self.assertIn("consider this change", entry["consequence"])

    def test_projection_handles_long_failure_and_sparse_turns(self):
        rationale = (
            "This request should become a clear piece of Work before anything "
            "else happens. The internal action submit_idea and its complete "
            "operator narration remain available in disclosed detail. "
            + "Additional context " * 30
        )
        self.graph.put_node("Event", {
            "kind": "operator_brain.decision", "action": "submit_idea",
            "target": {"text": "Improve the mobile flow", "engine": "codex"},
            "rationale": rationale, "ask_first": True,
        }, {"creator": "operator-brain"})
        failure = "submit_idea failed because the repository could not be observed."
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "status": "failure", "report": failure,
        }, {"creator": "operator-brain"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.observation",
        }, {"creator": "operator-brain"})

        entries = thread_view(self.graph, self.repo)
        proposal = next(entry for entry in entries
                        if entry["kind"] == "decision")
        failed = next(entry for entry in entries
                      if entry.get("status") == "failure")
        sparse = next(entry for entry in entries
                      if entry["kind"] == "observation")

        self.assertEqual(proposal["summary"], "Proposed action: Add Work")
        self.assertEqual(proposal["action_label"], "Add Work")
        self.assertLessEqual(len(proposal["reason"]), 160)
        self.assertTrue(proposal["reason"].endswith("happens"))
        self.assertEqual(proposal["detail"], rationale.rstrip())
        self.assertEqual(failed["summary"], "Add Work couldn’t finish")
        self.assertEqual(failed["state_label"], "Couldn’t finish")
        self.assertEqual(
            failed["result"],
            "Add Work failed because the repository could not be observed.")
        self.assertEqual(failed["detail"], failure)
        self.assertEqual(sparse["summary"], "Update recorded")
        for entry in (proposal, failed):
            primary = " ".join(str(entry.get(key, "")) for key in (
                "summary", "reason", "action_label", "result",
                "state_label", "consequence"))
            self.assertNotIn("submit_idea", primary)

    def test_other_repo_intents_excluded(self):
        self._memory("Mine")
        self.graph.put_node("Memory", {
            "scope": {"repo_root": "/elsewhere", "slug": None},
            "kind": "constraint", "statement": "Not mine", "detail": "",
            "tags": ["operator-brain", "standing-intent"],
        }, {"creator": "brian"})
        entries = thread_view(self.graph, self.repo)
        self.assertEqual([e["text"] for e in entries], ["Mine"])

    def test_other_repo_authorizations_are_excluded(self):
        mine = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "repo_root": str(self.repo.resolve()),
            "question": "Mine?", "action": "approve",
        }, {"creator": "operator-brain"})
        self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "repo_root": "/elsewhere",
            "question": "Foreign?", "action": "approve",
        }, {"creator": "operator-brain"})
        authorizations = [
            entry for entry in thread_view(self.graph, self.repo)
            if entry["kind"] == "authorization"
        ]
        self.assertEqual([entry["id"] for entry in authorizations], [mine.id])

    def test_disabled_runtime_keeps_previous_epoch_history_read_only(self):
        old = self.graph.put_node("Event", {
            "kind": "operator_brain.observation",
            "repo_root": str(self.repo.resolve()),
            "report": "Historical Brain update",
        }, {"creator": "operator-brain"})
        service = mock.Mock()
        service.graph = self.graph
        service._same_repository.side_effect = lambda left, right: (
            Path(str(left)).resolve() == Path(str(right)).resolve())
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.service = service
        runtime.jobs = mock.Mock()
        runtime.repo_root = str(self.repo.resolve())
        runtime._lock = threading.RLock()
        runtime._signature = ("disabled",)
        runtime.assistant = runtime.operator = None
        runtime.assistant_driver = runtime.operator_driver = None
        runtime._retiring_drivers = []
        runtime.error = None
        runtime.reconfigure = mock.Mock()

        projected = runtime.thread()

        self.assertFalse(projected["enabled"])
        self.assertEqual(projected["previous"]["count"], 1)
        self.assertEqual(projected["previous"]["entries"][0]["id"], old.id)
        self.assertEqual(
            projected["roles"]["assistant"]["entries"], [])
        self.assertEqual(
            projected["roles"]["operator"]["entries"], [])


class BrainRuntimeStartupTest(unittest.TestCase):
    def test_only_a_brain_setting_write_reloads_the_resident(self):
        from agentos.storage.http_contexts import brain_setting_change
        self.assertTrue(brain_setting_change('POST', '/api/agent/v1/policy/brain.enabled'))
        self.assertTrue(brain_setting_change('POST', '/api/v1/policy/brain%2Emode'))
        self.assertFalse(brain_setting_change('GET', '/api/agent/v1/policy/brain.enabled'))
        self.assertFalse(brain_setting_change('POST', '/api/agent/v1/policy/workflow.mode'))
        self.assertFalse(brain_setting_change('POST', '/api/v1/brain/message'))

    def test_startup_line_reads_configuration_without_a_status_walk(self):
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.repo_root = "/repo"
        runtime.operator, runtime.error = None, 'brain.transport_unavailable'
        runtime.status = mock.Mock(side_effect=AssertionError('status walked'))
        self.assertEqual(runtime.startup_line(), 'off (brain.transport_unavailable)')
        runtime.error = None
        self.assertEqual(runtime.startup_line(), 'off (setting disabled)')
        runtime.operator = mock.Mock(transport_name='claude')
        with mock.patch('agentos.server.policy_api.get_enum', return_value='autonomous'):
            self.assertEqual(runtime.startup_line(), 'on (claude, autonomous, repo /repo)')

    def test_project_binding_waits_for_retiring_generation(self):
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime._lock = threading.RLock()
        runtime._configuration = mock.Mock(return_value=('changed',))
        driver = mock.Mock(is_alive=mock.Mock(return_value=True))
        runtime._retiring_drivers = [driver]
        with mock.patch('agentos.storage.brain_binding.bind') as bind:
            runtime.reconfigure(force=True)
        bind.assert_not_called()
        self.assertEqual(runtime.error, 'brain.reconfigure_in_flight')

    def test_shutdown_keeps_project_services_while_driver_is_alive(self):
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime._lock = threading.RLock()
        runtime.assistant_driver = None
        runtime.operator_driver = mock.Mock(ident=1, is_alive=mock.Mock(return_value=True))
        runtime._retiring_drivers = []
        with mock.patch('agentos.storage.brain_binding.close') as close:
            with self.assertRaisesRegex(Exception, 'brain.shutdown_in_flight'):
                runtime.close()
        close.assert_not_called()
        self.assertIsNotNone(runtime.operator_driver)

    def test_enabled_runtime_wakes_operator_generation_immediately(self):
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.service = mock.Mock()
        runtime.served_build = {'commit': 'a' * 40, 'tree': 'b' * 40, 'exact': True}
        runtime.jobs = mock.Mock()
        runtime.repo_root = "/repo"
        runtime._lock = threading.RLock()
        runtime._signature = None
        runtime._browser_install = None
        runtime._retiring_drivers = []
        runtime.assistant = runtime.operator = None
        runtime.assistant_driver = runtime.operator_driver = None
        runtime.error = None
        runtime._configuration = mock.Mock(return_value=(
            True, "monitor", "codex", "", "", "", "high", 300.0))
        assistant_driver, operator_driver = mock.Mock(), mock.Mock()
        assistant, operator = mock.Mock(), mock.Mock()
        operator.continuation.return_value = None
        operator.standing_intent.return_value = {"status": "active"}
        operator._pending_authorizations.return_value = []
        operator._pending_conversation.return_value = None
        operator.sense.return_value = ({}, "world")
        operator.progress_digest.return_value = "progress"

        with mock.patch(
                "agentos.brain.OperatorBrain",
                side_effect=[assistant, operator]) as make_brain, mock.patch(
                "agentos.server.BrainDriver",
                side_effect=[assistant_driver, operator_driver]), mock.patch(
                "agentos.storage.brain_binding.bind"):
            runtime.reconfigure(force=True)

        assistant_driver.start.assert_called_once_with()
        operator_driver.start.assert_called_once_with()
        self.assertEqual([call.kwargs['runtime_build'] for call in make_brain.call_args_list],
                         [runtime.served_build, runtime.served_build])
        # The durable-progress restore and first sense run on the driver's
        # thread (serve start must bind its port without waiting on a board
        # projection); the runtime hands the driver the check and never
        # senses on the caller's thread.
        operator.sense.assert_not_called()
        operator_driver.wake_up.assert_not_called()
        self.assertTrue(operator_driver.startup_check())
        operator.sense.assert_called_once_with()
        assistant_driver.wake_up.assert_not_called()
        self.assertIsNone(getattr(assistant_driver, "startup_check", None)
                          if not isinstance(assistant_driver.startup_check, mock.Mock) else None)

    def test_runtime_follows_a_repository_assignment(self):
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.service, runtime.jobs = mock.Mock(), mock.Mock()
        runtime.repo_root = "/repo"
        runtime._lock = threading.RLock()
        runtime._retiring_drivers, runtime.error = [], None
        runtime.assistant = runtime.operator = mock.Mock()
        runtime.assistant_driver = runtime.operator_driver = mock.Mock()
        runtime.reconfigure = mock.Mock()
        runtime.operator.conversational_intent.return_value = {
            "classification": "repository_assignment", "repo_root": "/repo",
            "changed": False}
        runtime.message("/repo here", agent_role="operator")
        self.assertEqual(runtime.repo_root, "/repo")
        self.assertNotIn(mock.call(force=True), runtime.reconfigure.mock_calls,
                         "naming the current root keeps the generation")
        runtime.operator_driver.wake_up.assert_called_once_with()
        runtime.operator_driver.wake_up.reset_mock()
        runtime.operator.conversational_intent.return_value = {
            "classification": "repository_assignment", "repo_root": "/other",
            "changed": True}

        result = runtime.message("/repo other", agent_role="operator")

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(runtime.repo_root, "/other")
        runtime.reconfigure.assert_called_with(force=True)
        runtime.operator_driver.wake_up.assert_not_called()
        runtime.reconfigure.reset_mock()
        runtime.operator.conversational_intent.return_value = {
            "classification": "goal_lifecycle", "action": "pause"}
        runtime.message("/pause", agent_role="operator")
        self.assertEqual(runtime.repo_root, "/other")
        self.assertNotIn(mock.call(force=True),
                         runtime.reconfigure.mock_calls,
                         "an ordinary command never rebuilds the roles")
        runtime.operator_driver.wake_up.assert_called_once_with()

    def test_startup_observation_failure_requests_immediate_turn(self):
        operator = mock.Mock()
        operator.continuation.side_effect = RuntimeError(
            "graph temporarily unreadable")

        self.assertTrue(prepare_operator_driver(operator, mock.Mock()))

    def test_startup_check_runs_on_the_driver_thread_and_wakes_it(self):
        import threading
        from agentos.brain_driver import BrainDriver
        seen = {}
        done = threading.Event()

        def check():
            seen["thread"] = threading.current_thread().name
            done.set()
            return True

        brain = mock.Mock()
        brain.sense.return_value = ({}, "digest")
        brain.progress_digest.return_value = "digest"
        brain.run_progress_turn.return_value = {"status": "success", "report": "ok"}
        driver = BrainDriver(brain, interval=0.05, monitor=False, startup_check=check)
        self.assertNotIn("thread", seen)  # construction never runs it
        driver.start()
        self.assertTrue(done.wait(5))
        try:
            wait_until(lambda: brain.run_progress_turn.called, timeout=5,
                       describe=lambda: 'startup check did not wake the driver')
            self.assertEqual(seen["thread"], driver.name)
            self.assertNotEqual(seen["thread"], threading.current_thread().name)
            self.assertTrue(brain.run_progress_turn.called)  # the true result woke it
        finally:
            driver.stop()
            driver.join(timeout=5)

    def test_settled_failure_gets_one_fresh_look_after_restart(self):
        def operator_with(result_status):
            operator = mock.Mock()
            operator.continuation.return_value = {
                "status": "settled", "to_progress_digest": "sha256:same",
                "result_status": result_status}
            operator.standing_intent.return_value = {"status": "active"}
            operator._pending_authorizations.return_value = []
            operator._pending_conversation.return_value = None
            operator.sense.return_value = ({}, "world")
            operator.progress_digest.return_value = "sha256:same"
            return operator

        driver = mock.Mock()
        self.assertTrue(prepare_operator_driver(operator_with("failure"), driver),
                        "a failed effect changed no progress key; the new "
                        "generation still takes one look")
        driver.prime_progress.assert_called_with("sha256:same")
        self.assertFalse(prepare_operator_driver(operator_with("success"), mock.Mock()),
                         "an unchanged, successful board stays idle")

    def test_thread_dump_signal_does_not_chain_to_default_termination(self):
        source = Path(__file__).resolve().parents[1] / "agentos" / "server.py"
        handler = source.read_text(encoding="utf-8").split(
            "faulthandler.register(", 1)[1].split(
                "except (OSError", 1)[0]
        self.assertIn("chain=False", handler)
        self.assertNotIn("chain=True", handler)


class BrainRuntimeAssignmentTest(NativeGraphCase):
    def test_runtime_starts_at_the_assigned_repository(self):
        tmp = str(self.root)
        graph = self.graph
        other = self.root / "other"
        other.mkdir()
        graph.put_node("Event", {
            "kind": "operator_brain.repository_assignment",
            "repo_root": str(other.resolve())},
            {"creator": "operator-brain"})
        service = mock.Mock()
        service.graph = graph
        build = {'commit': 'a' * 40, 'tree': 'b' * 40, 'exact': True}
        with mock.patch.object(BrainRuntime, "reconfigure"), \
                mock.patch('agentos.server._served_build', return_value=build) as identify:
            runtime = BrainRuntime(service, mock.Mock(), tmp)
        self.assertEqual(runtime.repo_root, str(other.resolve()))
        self.assertEqual(runtime.served_build, build)
        identify.assert_called_once_with()


class BrainMutationWakeTest(unittest.TestCase):
    class Request:
        def __init__(self, body, *, actor=None, path="/"):
            self.path = path
            self._post_ctx = SimpleNamespace(
                body=body, actor=actor, result=None)
            self.sent = None

        def _send_json(self, value, status=200):
            self.sent = (status, value)

    def setUp(self):
        self.runtime = mock.Mock()
        self.Request.route_deps = SimpleNamespace(
            brain_runtime=self.runtime, ts_identity="brian@github")
        self.service = mock.Mock()

    def test_agent_approval_wakes_after_successful_mutation(self):
        self.service.approve.return_value = {"state": "APPROVED"}
        request = self.Request(
            {"digest": "digest", "base_commit": "base"}, actor="codex")
        match = mock.Mock()
        match.group.return_value = "mission-1"

        _post_agent_mission_approve(request, self.service, None, match)

        self.assertEqual(request._post_ctx.result, {"state": "APPROVED"})
        self.assertEqual(
            self.service.approve.call_args.kwargs["approver"], "codex")
        self.runtime.wake_up.assert_called_once_with()

    def test_browser_decision_answer_wakes_after_receipt_is_recorded(self):
        self.service.answer_decision.return_value = {"choice": "authorize"}
        request = self.Request(
            {"choice": "authorize", "actor": "mallory"},
            path="/api/v1/decisions/decision-1/answer")

        _post_browser_decision_answer(request, self.service, None, None)

        self.assertEqual(request.sent, (200, {"choice": "authorize"}))
        self.assertEqual(
            self.service.answer_decision.call_args.kwargs["approver"],
            "brian@github", "the approver is the authenticated person")
        self.runtime.wake_up.assert_called_once_with()

    def test_wake_failure_does_not_recast_recorded_approval_as_failed(self):
        self.service.approve.return_value = {"state": "APPROVED"}
        self.runtime.wake_up.side_effect = RuntimeError("wake unavailable")
        request = self.Request(
            {"digest": "digest", "base_commit": "base"}, actor="codex")
        match = mock.Mock()
        match.group.return_value = "mission-1"

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _post_agent_mission_approve(request, self.service, None, match)

        self.assertEqual(request._post_ctx.result, {"state": "APPROVED"})
        self.assertIn("RuntimeError: wake unavailable", stderr.getvalue())


class BrainDriverTest(unittest.TestCase):
    def test_real_sense_exposes_live_phase_without_status_reads_or_cross_thread_observation(self):
        entered, release = threading.Event(), threading.Event()
        clock = [10.0]
        brain = FakeBrain()
        # The sense reads inside the graph's database snapshot; this stub
        # snapshot holds nothing, so the patched board read stays in control.
        database = SimpleNamespace(transaction_active=False,
                                   read_snapshot=lambda _scope: contextlib.nullcontext())
        graph = SimpleNamespace(scope=object(), database=database)
        brain.role, brain.jobs, brain.graph = 'operator', None, graph
        brain._active_intent_node = lambda: None
        brain._engine_health_summary = lambda: {}
        brain._recovery_diagnoses = lambda _projection: []
        brain.sense = lambda: OperatorBrain.sense(brain)

        def read_board(*_args):
            entered.set()
            self.assertTrue(release.wait(load_scaled(2.0)))
            return {'private_model_content': 'not diagnostic data'}

        timer = SimpleNamespace(monotonic=lambda: clock[0], strftime=time.strftime, gmtime=time.gmtime)
        driver = BrainDriver(brain, interval=3600, monitor=False)
        # The landing claim assessment reads native storage this stub lacks;
        # since the Brain SQLite removal (PR 1905) it runs for every graph.
        with mock.patch('agentos.brain_tools.read_board', side_effect=read_board) as reader, \
                mock.patch('agentos.brain_landing.assess_claims'), \
                mock.patch('agentos.brain_driver.time', timer):
            driver.start()
            try:
                driver.wake_up()
                self.assertTrue(entered.wait(load_scaled(2.0)))
                first = driver.last()
                self.assertEqual(first['phase_timing']['current'], {
                    'phase': 'sense.read_board', 'elapsed_ms': 0.0,
                    'path': ['driver.sense', 'sense.read_board']})
                clock[0] = 17.5
                # The same Brain on another thread cannot replace its resident phase.
                with phase(brain, 'foreign_thread'):
                    current = driver.last()['phase_timing']['current']
                    self.assertEqual(current['phase'], 'sense.read_board')
                    self.assertEqual(current['elapsed_ms'], 7500.0)
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(first['phase_timing']['current']['elapsed_ms'], 0.0)
                self.assertNotIn('private_model_content', json.dumps(driver.last()['phase_timing']))
                release.set()
                self.assertTrue(wait_until(lambda: driver.last()['status'] == 'idle', timeout=load_scaled(2.0)))
                completed = driver.last()['phase_timing']
                self.assertIsNone(completed['current'])
                recorded = next(row for row in completed['recent'] if row['phase'] == 'sense.read_board')
                self.assertEqual(recorded, {'phase': 'sense.read_board', 'elapsed_ms': 7500.0, 'outcome': 'completed'})
                completed['recent'][0]['phase'] = 'changed by reader'
                self.assertNotIn('changed by reader', json.dumps(driver.last()))
                self.assertEqual(brain.runs, 1)
            finally:
                release.set()
                driver.stop()
                driver.join(timeout=load_scaled(2.0))

    def test_phase_history_is_bounded_and_preserves_work_exception(self):
        class ManyPhases(FakeBrain):
            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                for _ in range(40):
                    with phase(self, 'test.read'):
                        pass
                with phase(self, 'test.failure'):
                    raise ValueError('original work failure')

        driver = BrainDriver(ManyPhases(), interval=3600, monitor=False)
        with contextlib.redirect_stderr(io.StringIO()):
            driver.start()
            try:
                driver.wake_up()
                self.assertTrue(wait_until(lambda: driver.last()['status'] == 'error', timeout=load_scaled(2.0)))
                last = driver.last()
                # The status carries a stable code and location, never the message.
                self.assertEqual((last['code'], last['error_type']),
                                 ('brain.driver_turn_failed', 'ValueError'))
                self.assertNotIn('original work failure', json.dumps(last))
                timing = last['phase_timing']
                self.assertEqual(len(timing['recent']), 32)
                self.assertIsNone(timing['current'])
                self.assertIsNone(timing['error'])
                self.assertEqual([row['phase'] for row in timing['recent'][-2:]], ['test.failure', 'driver.turn'])
                self.assertTrue(all(row['outcome'] == 'raised' for row in timing['recent'][-2:]))
            finally:
                driver.stop()
                driver.join(timeout=load_scaled(2.0))

    def test_timing_callback_faults_do_not_stop_work_or_expose_exception_content(self):
        for callback in ('_phase_start', '_phase_finish'):
            with self.subTest(callback=callback):
                brain = FakeBrain()
                driver = BrainDriver(brain, interval=3600, monitor=False)
                with mock.patch.object(driver, callback, side_effect=RuntimeError('sensitive diagnostic error')):
                    driver.start()
                    try:
                        driver.wake_up()
                        self.assertTrue(wait_until(lambda: driver.last()['status'] == 'idle', timeout=load_scaled(2.0)))
                        self.assertEqual(brain.runs, 1)
                        last = driver.last()
                        self.assertEqual(last['phase_timing']['error'], 'phase_observation_failed')
                        self.assertIsNone(last['phase_timing']['current'])
                        self.assertNotIn('sensitive diagnostic error', json.dumps(last))
                    finally:
                        driver.stop()
                        driver.join(timeout=load_scaled(2.0))

    def test_settled_restart_checkpoint_suppresses_stable_replay(self):
        brain = FakeBrain()
        driver = BrainDriver(brain, interval=0.02)
        driver.prime_progress("d0")
        self.assertEqual(driver.last(), {
            "status": "idle",
            "report": "The latest durable observation is current.",
            "at": mock.ANY,
        })
        driver.start()
        try:
            time.sleep(0.12)
            self.assertEqual(brain.runs, 0)
            brain.digest = "d1"
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, 1)
        finally:
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_progress_chain_is_not_stopped_by_an_action_count(self):
        class TwelveActions(FakeBrain):
            def __init__(self):
                super().__init__()
                self.actions = 0

            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                if self.actions < 12:
                    self.actions += 1
                    self.digest = f"d{self.actions}"
                    return {
                        "status": "acted", "turns": 1, "_continue": True,
                        "progress": {"after": self.digest},
                    }
                return {
                    "status": "idle", "report": "complete", "turns": 1,
                    "progress": {"after": self.digest},
                }

        brain = TwelveActions()
        driver = BrainDriver(brain, interval=3600.0, monitor=False)
        driver.start()
        try:
            driver.wake_up()
            deadline = time.monotonic() + load_scaled(2.0)
            while (brain.actions < 12 or driver.last()["status"] != "idle") \
                    and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.actions, 12)
            self.assertEqual(brain.runs, 13)
            self.assertEqual(driver.last()["report"], "complete")
        finally:
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_wake_during_an_active_run_is_not_lost(self):
        class BlockingBrain(FakeBrain):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                if self.runs == 1:
                    self.entered.set()
                    self.release.wait(load_scaled(2.0))
                return {
                    "status": "idle", "report": "ok", "turns": 1,
                    "progress": {"after": observed_progress},
                }

        brain = BlockingBrain()
        driver = BrainDriver(
            brain, interval=3600.0, monitor=False)
        driver.start()
        try:
            driver.wake_up()
            self.assertTrue(brain.entered.wait(load_scaled(2.0)))
            driver.wake_up()
            brain.release.set()
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, 2)
        finally:
            brain.release.set()
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_runs_only_on_wake_or_digest_change(self):
        brain = FakeBrain()
        driver = BrainDriver(brain, interval=0.02)
        driver.start()
        try:
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, 1)  # first tick sees a new digest

            time.sleep(0.15)  # several quiet ticks, digest unchanged
            self.assertEqual(brain.runs, 1)

            brain.digest = "d1"
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, 2)

            runs_before = brain.runs
            driver.wake_up()  # wake forces a run even with a stable digest
            self.assertEqual(driver.last()["status"], "sensing")
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs == runs_before and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, runs_before + 1)
            self.assertEqual(driver.last()["status"], "idle")
        finally:
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_error_is_contained_and_reported(self):
        class Exploding(FakeBrain):
            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                raise RuntimeError("transport down")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            driver = BrainDriver(Exploding(), interval=0.02)
            driver.start()
            try:
                deadline = time.monotonic() + load_scaled(2.0)
                while driver.last()["status"] != "error" and \
                        time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(driver.last()["status"], "error")
                self.assertEqual(driver.last()["code"], "brain.driver_turn_failed")
                self.assertNotIn("transport down", json.dumps(driver.last()))
                self.assertTrue(driver.is_alive())
                runs = driver.brain.runs
                time.sleep(0.15)
                self.assertEqual(driver.brain.runs, runs)
                driver.wake_up()
                deadline = time.monotonic() + load_scaled(2.0)
                while driver.brain.runs == runs and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(driver.brain.runs, runs + 1)
            finally:
                driver.stop()
                driver.join(timeout=load_scaled(2.0))
        self.assertIn("brain.driver_turn_failed: RuntimeError at", stderr.getvalue())
        self.assertNotIn("transport down", stderr.getvalue())

    def test_retryable_turn_retries_without_an_external_wake(self):
        class RetryableOnce(FakeBrain):
            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                if self.runs == 1:
                    return {
                        "status": "retryable",
                        "code": "oracle.turn_failed",
                        "report": "Provider turn failed before any effect.",
                        "_retry_digest": None,
                    }
                return {
                    "status": "idle", "report": "recovered", "turns": 1,
                    "progress": {"after": observed_progress},
                }

        brain = RetryableOnce()
        driver = BrainDriver(brain, interval=0.02)
        driver.start()
        try:
            deadline = time.monotonic() + load_scaled(2.0)
            while brain.runs < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(brain.runs, 2)
            self.assertEqual(driver.last()["status"], "idle")
            self.assertEqual(driver.last()["report"], "recovered")
        finally:
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_rejected_response_failure_reaches_last_result(self):
        """The status endpoints serialize driver.last() verbatim, so the
        durable rejection fields the brain returns must survive intact."""
        failure = {
            "status": "failure", "code": "brain.response_invalid_json",
            "report": "The model's reply was not JSON, so Brain rejected "
                      "it; no action was taken.",
            "response_head": "sorry, no JSON today",
            "event_id": "01KTEST", "steps": 1,
        }

        class Rejecting(FakeBrain):
            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                return dict(failure)

        driver = BrainDriver(Rejecting(), interval=0.02)
        driver.start()
        try:
            deadline = time.monotonic() + load_scaled(2.0)
            while driver.last()["status"] != "failure" and \
                    time.monotonic() < deadline:
                time.sleep(0.01)
            last = driver.last()
            self.assertEqual(last["status"], "failure")
            self.assertEqual(last["code"], "brain.response_invalid_json")
            self.assertEqual(last["response_head"], "sorry, no JSON today")
            self.assertIn("no action was taken", last["report"])
        finally:
            driver.stop()
            driver.join(timeout=load_scaled(2.0))


if __name__ == "__main__":
    unittest.main()
