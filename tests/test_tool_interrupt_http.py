"""Socket-free proof of the authenticated held-call route payloads and mutations,
the per-run AG-UI stream and review-message submission, and of the Held calls
screen that lists and answers them."""

from contextlib import nullcontext
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import review_surface, server, tool_interrupt_http, tool_interrupts
from agentos.agent_protocol import ACPClient, TOOL_OPERATION
from agentos.ids import content_digest
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.http_authority import ProjectPrincipals
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase
from tests.test_agent_protocol import ScriptedRuntime
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())

WEB = Path(__file__).resolve().parents[1] / "agentos/web"


class Request:
    route_deps = SimpleNamespace(ts_identity=None)

    def __init__(self, command, body, owner):
        self.command = command
        self._send_json = mock.Mock()
        self._send_blob = mock.Mock()
        self._native_browser_actor = "owner@example.com"
        self._native_browser_owner = owner
        self._post_ctx = SimpleNamespace(
            body=body, actor="owner-phone", principal=SimpleNamespace(owner=owner),
            bearer_actor=None, result=None, result_status=200)


class ToolInterruptHTTPTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = SimpleNamespace(graph=self.graph)
        clock = mock.patch("agentos.tool_interrupt_http.time.time", return_value=2000.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def held(self, **overrides):
        return tool_interrupts.hold(
            self.graph, run_id="run-http", operation="github.pull_request.ready",
            arguments={"pull_request": 7}, **overrides)

    def call(self, surface, *, interrupt=None, body=None, owner=True):
        agent = surface == "agent"
        auth = server._AUTH_AGENT if agent else server._AUTH_BROWSER
        path = ("/api/agent/v1" if agent else "/api/v1") + "/tool-interrupts"
        command = "GET" if interrupt is None else "POST"
        if interrupt is not None:
            path += f"/{interrupt}/answer"
        request = Request(command, body or {}, owner)
        dispatch = server._dispatch_get_route if command == "GET" else server._dispatch_post_route
        self.assertTrue(dispatch(request, self.service, urlsplit(path), auth))
        if agent and command == "POST":
            request._send_json.assert_not_called()
            return request._post_ctx.result_status, request._post_ctx.result
        response = request._send_json.call_args
        return response.kwargs["status"], response.args[0]

    def answer(self, surface, current, choice, answer_id, **fields):
        return self.call(surface, interrupt=current["interrupt_id"], body={
            "answer_id": answer_id, "choice": choice, "digest": current["digest"], **fields})

    def events(self):
        return list(self.graph.iter_type("Event"))

    def test_acp_permission_is_approved_once_through_each_http_surface(self):
        for surface, other, actor in (
            ("agent", "browser", "owner-phone"),
            ("browser", "agent", "owner@example.com"),
        ):
            with self.subTest(surface=surface):
                runtime = ScriptedRuntime(permission=True)
                client = ACPClient(self.graph, runtime, runtime_name=runtime.name,
                                   run_id=f"run-http-{surface}")
                client.initialize()
                client.new_session(cwd=self.root)
                turn = client.prompt(runtime.session_id, [{"type": "text", "text": "edit it"}])
                for _ in range(3):
                    client.receive()
                status, payload = self.call(surface)
                self.assertEqual(status, 200)
                self.assertEqual(len(payload["tool_interrupts"]), 1)
                current = payload["tool_interrupts"][0]
                self.assertEqual((current["status"], current["operation"], current["arguments"]),
                                 ("held", TOOL_OPERATION, runtime.tool_call))
                self.assertEqual(current["digest"], content_digest({
                    "operation": TOOL_OPERATION, "arguments": runtime.tool_call}))
                self.assertEqual(client.settle(), [])
                self.assertEqual(runtime.permission_replies(), [])
                body = {"answer_id": "http-approval", "choice": "approve",
                        "digest": current["digest"], "actor": "forged-owner"}
                for owner, fields, expected, code in (
                    (False, {}, 403, "owner_required"),
                    (True, {"digest": "sha256:wrong"}, 409, "digest_mismatch"),
                ):
                    before = self.events()
                    status, refused = self.call(surface, interrupt=current["interrupt_id"],
                                                body={**body, **fields}, owner=owner)
                    self.assertEqual((status, refused["error"]),
                                     (expected, f"tool_interrupt.{code}"))
                    self.assertEqual(self.events(), before)
                    self.assertEqual(self.call(surface), (200, payload))
                    self.assertEqual(client.settle(), [])
                    self.assertEqual(runtime.permission_replies(), [])
                    self.assertFalse(runtime.incoming)  # No prompt completion before approval.
                status, approved = self.call(surface, interrupt=current["interrupt_id"], body=body)
                self.assertEqual((status, approved["status"], approved["actor"]),
                                 (200, "approved", actor))
                approvals = [node.payload for node in self.events()
                             if node.payload.get("interrupt_id") == current["interrupt_id"]
                             and node.payload.get("answer_id") == body["answer_id"]]
                self.assertEqual([row["actor"] for row in approvals], [actor])
                self.assertEqual(client.settle(), ["permission-1"])
                self.assertEqual(client.wait(turn), {"stopReason": "end_turn"})
                before = self.events()
                status, replay = self.call(other, interrupt=current["interrupt_id"], body=body)
                self.assertEqual((status, replay["replayed"], replay["actor"]), (200, True, actor))
                self.assertEqual(self.events(), before)
                self.assertEqual(client.settle(), [])
                once = next(option["optionId"] for option in runtime.options
                            if option["kind"] == "allow_once")
                self.assertEqual(runtime.permission_replies(), [{
                    "jsonrpc": "2.0", "id": "permission-1",
                    "result": {"outcome": {"outcome": "selected", "optionId": once}}}])

    def test_both_lists_filter_status_and_expiry_without_writing_and_survive_reopen(self):
        self.assertEqual(self.call("agent"), (200, {"tool_interrupts": []}))
        held, approved, paused = self.held(), self.held(), self.held()
        self.answer("agent", approved, "approve", "approve")
        self.answer("browser", paused, "approve", "approve")
        self.answer("browser", paused, "pause", "pause")
        for choice in ("reject", "cancel", "edit"):
            self.answer("agent", self.held(), choice, choice)
        self.held(ttl_seconds=-1)
        before = self.events()
        status, result = self.call("agent")
        self.assertEqual(status, 200)
        self.assertEqual(self.call("browser"), (status, result))
        calls = {row["interrupt_id"]: row for row in result["tool_interrupts"]}
        # An edit leaves its new successor held and hides the superseded call.
        self.assertEqual(len(calls), 4)
        for current, expected in ((held, "held"), (approved, "approved"), (paused, "paused")):
            self.assertEqual(calls[current["interrupt_id"]], {
                **{key: current[key] for key in (
                    "interrupt_id", "operation", "arguments", "digest", "expires_at")},
                "status": expected,
                "review_surface": review_surface.project_a2ui(self.graph, current["interrupt_id"])})
        self.assertEqual([row["interrupt_id"] for row in result["tool_interrupts"]],
                         sorted(calls, reverse=True))
        for row in calls.values():
            self.assertEqual(row["review_surface"], review_surface.project_a2ui(self.graph, row["interrupt_id"]))
        self.assertEqual(self.events(), before)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.service.graph = self.graph
        self.assertEqual(self.call("agent"), (200, result))
        self.assertEqual(self.call("browser"), (200, result))

    def test_list_caps_open_calls_after_filtering_settled_and_expired_candidates(self):
        calls = [self.held() for _ in range(1002)]
        self.answer("agent", self.held(), "reject", "reject")
        self.held(ttl_seconds=-1)
        expected = sorted((row["interrupt_id"] for row in calls), reverse=True)[:1000]
        before = self.events()
        for surface in ("agent", "browser"):
            status, result = self.call(surface)
            self.assertEqual(status, 200)
            self.assertEqual([row["interrupt_id"] for row in result["tool_interrupts"]], expected)
        self.assertEqual(self.events(), before)

    def test_approve_and_reject_record_only_the_session_actor_on_both_surfaces(self):
        for surface, actor in (("agent", "owner-phone"), ("browser", "owner@example.com")):
            for choice, expected in (("approve", "approved"), ("reject", "rejected")):
                with self.subTest(surface=surface, choice=choice):
                    current = self.held()
                    before = len(self.events())
                    status, result = self.answer(surface, current, choice, "answer", actor="forged")
                    self.assertEqual((status, result["status"], result["actor"]), (200, expected, actor))
                    added = [node for node in self.events() if node.payload.get("answer_id") == "answer"
                             and node.payload["interrupt_id"] == current["interrupt_id"]]
                    self.assertEqual(len(self.events()), before + 1)
                    self.assertEqual([node.payload["actor"] for node in added], [actor])

    def test_wrong_digest_is_a_conflict_and_cross_surface_replay_appends_nothing(self):
        for surface, other in (("agent", "browser"), ("browser", "agent")):
            current = self.held()
            before = self.events()
            status, result = self.answer(surface, current, "approve", "answer", digest="sha256:wrong")
            self.assertEqual((status, result["error"]), (409, "tool_interrupt.digest_mismatch"))
            self.assertEqual(tool_interrupts.state(self.graph, current["interrupt_id"])["status"], "held")
            self.assertEqual(self.events(), before)
            status, first = self.answer(surface, current, "approve", "answer")
            self.assertEqual(status, 200)
            before = self.events()
            status, replay = self.answer(other, current, "approve", "answer")
            self.assertEqual((status, replay), (200, {**first, "replayed": True}))
            self.assertEqual(self.events(), before)

    def test_named_refusals_append_no_event(self):
        current = self.held()
        valid = {"answer_id": "answer", "choice": "approve", "digest": current["digest"]}
        cases = [
            (current["interrupt_id"], valid, False, 403, "owner_required"),
            (current["interrupt_id"], {"choice": "approve"}, True, 400, "answer_id_required"),
            ("missing", valid, True, 404, "unknown"),
            (current["interrupt_id"], {**valid, "choice": "execute"}, True, 400, "choice_unknown"),
            (current["interrupt_id"], {**valid, "choice": "edit", "arguments": []},
             True, 400, "arguments_invalid"),
        ]
        for answer_id in (None, "", "  ", 7, [], {}):
            cases.append((current["interrupt_id"], {**valid, "answer_id": answer_id},
                          True, 400, "answer_id_required"))
        for surface in ("agent", "browser"):
            for interrupt, body, owner, expected_status, code in cases:
                with self.subTest(surface=surface, body=body, owner=owner):
                    before = self.events()
                    status, result = self.call(surface, interrupt=interrupt, body=body, owner=owner)
                    self.assertEqual((status, result["error"]), (expected_status, f"tool_interrupt.{code}"))
                    self.assertEqual(self.events(), before)

    def test_other_answers_and_state_conflicts_delegate_to_shared_machine(self):
        current = self.held()
        for choice, expected, fields in (
            ("message", "held", {"message": "please check"}),
            ("approve", "approved", {}), ("pause", "paused", {}), ("resume", "approved", {}),
            ("reject", "rejected", {}),
        ):
            status, result = self.answer("browser", current, choice, choice, **fields)
            self.assertEqual((status, result["status"]), (200, expected))
        before = self.events()
        status, result = self.answer("agent", current, "approve", "too-late")
        self.assertEqual((status, result["error"]), (409, "tool_interrupt.not_held"))
        self.assertEqual(self.events(), before)
        status, expired = self.answer("agent", self.held(ttl_seconds=-1), "approve", "late")
        self.assertEqual((status, expired["error"]), (409, "tool_interrupt.expired"))

    def test_route_rows_do_not_dispatch_under_the_other_auth_class(self):
        for surface, auth in (("/api/agent/v1", server._AUTH_BROWSER), ("/api/v1", server._AUTH_AGENT)):
            request = Request("GET", {}, True)
            self.assertFalse(server._dispatch_get_route(
                request, self.service, urlsplit(surface + "/tool-interrupts"), auth))
            request.command = "POST"
            self.assertFalse(server._dispatch_post_route(
                request, self.service, urlsplit(surface + "/tool-interrupts/id/answer"), auth))
            request._send_json.assert_not_called()

    def stream(self, surface, run_id):
        """GET one run's stream; (status, content type, decoded AG-UI events)."""
        prefix = "/api/agent/v1" if surface == "agent" else "/api/v1"
        auth = server._AUTH_AGENT if surface == "agent" else server._AUTH_BROWSER
        request = Request("GET", {}, True)
        self.assertTrue(server._dispatch_get_route(
            request, self.service, urlsplit(f"{prefix}/runs/{run_id}/tool-interrupts/stream"), auth))
        request._send_json.assert_not_called()
        body, content_type = request._send_blob.call_args.args
        self.assertEqual(request._send_blob.call_args.kwargs, {"cache": "no-store"})
        return 200, content_type, sse_events(body)

    def submit(self, surface, interrupt, message, owner=True):
        agent = surface == "agent"
        path = ("/api/agent/v1" if agent else "/api/v1") + f"/tool-interrupts/{interrupt}/submit"
        request = Request("POST", message, owner)
        self.assertTrue(server._dispatch_post_route(
            request, self.service, urlsplit(path), server._AUTH_AGENT if agent else server._AUTH_BROWSER))
        if agent:
            request._send_json.assert_not_called()
            return request._post_ctx.result_status, request._post_ctx.result
        response = request._send_json.call_args
        return response.kwargs["status"], response.args[0]

    def offered(self, current, protocol="ag-ui", action="approve"):
        """The button message a client was offered, from the stream or the A2UI surface."""
        if protocol == "a2ui":
            surface = next(row["review_surface"] for row in self.call("browser")[1]["tool_interrupts"]
                           if row["interrupt_id"] == current["interrupt_id"])
        else:
            surface = next(event["value"] for event in self.stream("agent", current["run"])[2]
                           if event["type"] == "CUSTOM"
                           and event["value"]["interrupt_id"] == current["interrupt_id"])
        return next(component["message"] for component in surface["components"]
                    if component["id"] == action)

    def test_streams_frame_project_ag_ui_for_only_the_requested_runs_open_calls(self):
        for surface in ("agent", "browser"):
            self.assertEqual(self.stream(surface, "run-http"),
                             (200, "text/event-stream; charset=utf-8", []))
        held, approved, paused = self.held(), self.held(), self.held()
        self.answer("agent", approved, "approve", "approve")
        self.answer("browser", paused, "approve", "approve")
        self.answer("browser", paused, "pause", "pause")
        for choice in ("reject", "cancel"):
            self.answer("agent", self.held(), choice, choice)
        edited = self.answer("agent", self.held(), "edit", "edit", arguments={"pull_request": 8})[1]
        self.held(ttl_seconds=-1)
        other = tool_interrupts.hold(self.graph, run_id="run-other", operation="github.pull_request.ready",
                                     arguments={"pull_request": 9})
        before = self.events()
        status, content_type, events = self.stream("agent", "run-http")
        self.assertEqual(self.stream("browser", "run-http"), (status, content_type, events))
        ids = [row["interrupt_id"] for row in tool_interrupt_http.listing(self.graph, "run-http")["tool_interrupts"]]
        self.assertEqual(sorted(ids), sorted((held["interrupt_id"], approved["interrupt_id"],
                                              paused["interrupt_id"], edited["successor"])))
        self.assertEqual(ids, sorted(ids, reverse=True))  # Newest held call first.
        self.assertEqual(events, [event for interrupt_id in ids
                                  for event in review_surface.project_ag_ui(self.graph, interrupt_id)])
        self.assertEqual([event["type"] for event in events],
                         ["RUN_STARTED", "CUSTOM", "RUN_FINISHED"] * len(ids))
        self.assertEqual({event["value"]["status"] for event in events if event["type"] == "CUSTOM"},
                         {"held", "approved", "paused"})
        self.assertNotIn(other["interrupt_id"], {event.get("interrupt_id") for event in events})
        self.assertEqual(self.stream("agent", "run-unknown")[2], [])
        self.assertEqual(self.events(), before)

    def test_run_filter_applies_before_the_list_cap(self):
        target = [self.held() for _ in range(3)]
        for _ in range(1001):
            tool_interrupts.hold(self.graph, run_id="run-noise", operation="github.pull_request.ready",
                                 arguments={"pull_request": 1})
        unfiltered = {row["interrupt_id"] for row in self.call("agent")[1]["tool_interrupts"]}
        self.assertEqual(len(unfiltered), 1000)
        self.assertFalse(unfiltered & {row["interrupt_id"] for row in target})
        before = self.events()
        for surface in ("agent", "browser"):
            events = self.stream(surface, "run-http")[2]
            self.assertEqual([event["interrupt_id"] for event in events if event["type"] == "RUN_STARTED"],
                             sorted((row["interrupt_id"] for row in target), reverse=True))
        self.assertEqual(self.events(), before)

    def test_offered_messages_from_either_protocol_record_only_the_session_actor(self):
        for surface, actor in (("agent", "owner-phone"), ("browser", "owner@example.com")):
            for protocol in ("ag-ui", "a2ui"):
                with self.subTest(surface=surface, protocol=protocol):
                    current = self.held()
                    message = {**self.offered(current, protocol), "actor": "forged-owner"}
                    before = len(self.events())
                    with mock.patch.object(review_surface, "submit", wraps=review_surface.submit) as submit, \
                            mock.patch.object(tool_interrupts, "execute") as execute:
                        status, result = self.submit(surface, current["interrupt_id"], message)
                    self.assertEqual((status, result["status"], result["actor"]), (200, "approved", actor))
                    submit.assert_called_once_with(self.graph, message, actor=actor)
                    execute.assert_not_called()
                    self.assertEqual(len(self.events()), before + 1)
                    self.assertEqual(self.answers(current), [("approved", actor)])
                    custom = review_surface.project_ag_ui(self.graph, current["interrupt_id"])[1]["value"]
                    self.assertEqual((custom["status"], custom["actions"]), ("approved", ["reject", "cancel"]))

    def test_streamed_submission_leaves_execution_to_the_acp_consumer(self):
        for surface in ("agent", "browser"):
            with self.subTest(surface=surface):
                runtime = ScriptedRuntime(permission=True)
                client = ACPClient(self.graph, runtime, runtime_name=runtime.name,
                                   run_id=f"run-stream-{surface}")
                client.initialize()
                client.new_session(cwd=self.root)
                turn = client.prompt(runtime.session_id, [{"type": "text", "text": "edit it"}])
                for _ in range(3):
                    client.receive()
                [started, custom, finished] = self.stream(surface, f"run-stream-{surface}")[2]
                self.assertEqual((started["type"], finished["outcome"]), ("RUN_STARTED", "interrupt"))
                self.assertEqual(custom["value"]["arguments"], runtime.tool_call)
                message = next(component["message"] for component in custom["value"]["components"]
                               if component["id"] == "approve")
                self.assertEqual(client.settle(), [])
                status, result = self.submit(surface, message["interrupt_id"], message)
                self.assertEqual((status, result["status"]), (200, "approved"))
                self.assertEqual(runtime.permission_replies(), [])
                self.assertEqual(client.settle(), ["permission-1"])
                self.assertEqual(client.wait(turn), {"stopReason": "end_turn"})
                self.assertEqual(self.stream(surface, f"run-stream-{surface}")[2], [])

    def test_submission_refusals_are_named_append_nothing_and_execute_nothing(self):
        current, other = self.held(), self.held()
        message = self.offered(current, "a2ui")
        interrupt_id = current["interrupt_id"]
        cases = [
            (interrupt_id, message, False, 403, "tool_interrupt.owner_required"),
            (other["interrupt_id"], message, True, 400, "tool_interrupt.interrupt_mismatch"),
            (interrupt_id, {**message, "binding_token": "sha256:forged"}, True, 409,
             "review_surface.binding_mismatch"),
            (interrupt_id, {**message, "binding_token": self.offered(other)["binding_token"]}, True, 409,
             "review_surface.binding_mismatch"),
            (interrupt_id, {}, True, 400, "review_surface.invalid_keys"),
            (interrupt_id, {**message, "choice": "approve"}, True, 400, "review_surface.invalid_keys"),
            (interrupt_id, {**message, "action_id": 7}, True, 400, "review_surface.invalid_type"),
            (interrupt_id, {**message, "protocol": "unknown"}, True, 400, "review_surface.unknown_protocol"),
            (interrupt_id, {**message, "action_id": "execute"}, True, 400, "review_surface.unknown_action"),
            ("missing", {**message, "interrupt_id": "missing"}, True, 404, "review_surface.unknown_interrupt"),
        ]
        for surface in ("agent", "browser"):
            for interrupt, body, owner, expected, code in cases:
                with self.subTest(surface=surface, code=code, body=body):
                    self.assert_refused(surface, interrupt, body, expected, code, owner=owner)
        status, result = self.submit("agent", interrupt_id, message)
        self.assertEqual((status, result["status"]), (200, "approved"))
        for surface in ("agent", "browser"):
            replay = self.assert_refused(surface, interrupt_id, message, 409, "review_surface.replay")
            self.assertTrue(replay["replayed"])
            unoffered = {**self.offered(current, "a2ui", "reject"), "action_id": "approve"}
            self.assert_refused(surface, interrupt_id, unoffered, 409, "review_surface.action_not_offered")
        expiring = self.held(ttl_seconds=10)
        offered = self.offered(expiring, "a2ui", "cancel")
        self.clock.return_value = 2011.0
        for surface in ("agent", "browser"):
            self.assert_refused(surface, expiring["interrupt_id"], offered, 409, "review_surface.expired")
        self.assertEqual(tool_interrupts.state(self.graph, expiring["interrupt_id"])["status"], "held")

    def answers(self, current):
        return [(node.payload["status"], node.payload["actor"]) for node in self.events()
                if node.payload.get("interrupt_id") == current["interrupt_id"] and "actor" in node.payload]

    def assert_refused(self, surface, interrupt, body, expected, code, owner=True):
        before = self.events()
        with mock.patch.object(tool_interrupts, "answer") as answer, \
                mock.patch.object(tool_interrupts, "execute") as execute:
            status, result = self.submit(surface, interrupt, body, owner=owner)
        self.assertEqual((status, result["error"], result["detail"]), (expected, code, code))
        self.assertEqual(self.events(), before)
        answer.assert_not_called()
        execute.assert_not_called()
        return result

    def test_held_calls_screen_renders_and_answers_the_listed_calls(self):
        # The screen's node proof runs on payloads the real browser routes returned.
        first = self.held()
        tool_interrupts.hold(self.graph, run_id="run-http", operation="github.pull_request.ready",
                             arguments={"pull_request": 8, "title": "<b>Ship & \"go\"</b>"})
        status, listing = self.call("browser")
        self.assertEqual((status, len(listing["tool_interrupts"])), (200, 2))
        row = next(call for call in listing["tool_interrupts"]
                   if call["interrupt_id"] == first["interrupt_id"])
        body = next(component["message"] for component in row["review_surface"]["components"]
                    if component["id"] == "approve")
        refused = self.submit("browser", row["interrupt_id"], {**body, "binding_token": "sha256:wrong"})
        self.assertEqual(refused[0], 409)
        approved = self.submit("browser", row["interrupt_id"], body)
        replayed = self.submit("browser", row["interrupt_id"], body)
        self.assertEqual((approved[0], replayed[0], replayed[1]["replayed"]), (200, 409, True))
        self.assertEqual(approved[1]["actor"], "owner@example.com")
        _screen_proof(self, self.root, {
            "listing": listing, "refused": refused[1], "approved": approved[1],
            "replayed": replayed[1], "after": self.call("browser")[1]})


def sse_events(body):
    """Decode a finite SSE body in which every frame is one ``data:`` line."""
    frames = body.decode("utf-8").split("\n\n")
    if frames.pop() != "" or any(not frame.startswith("data: ") or "\n" in frame for frame in frames):
        raise AssertionError(f"not single-line SSE data frames: {body!r}")
    return [json.loads(frame.removeprefix("data: ")) for frame in frames]


class ToolInterruptEnvelopeTest(NativeGraphCase):
    """The real handler's session, owner and CSRF gates and SSE bytes, without sockets."""

    LOGIN = "owner@example.invalid"

    def setUp(self):
        super().setUp()
        # Native HTTP authority: each bearer token belongs to an enrolled
        # legacy-agent principal that owns the project; only the owner's
        # credential carries the owner flag. The browser login is the host's
        # one linked login, reached from loopback.
        workspace, credentials = self.scope.workspace, CredentialAdmin(self.admin, self.scope.workspace)
        tokens = {}
        for name in ("owner-phone", "member"):
            person = self.identities.person(workspace, name)
            principal = self.identities.principal(workspace, person, provider="legacy-agent-api", subject=name)
            self.identities.membership(workspace, self.project, principal, "owner")
            # Credential hashes are unique across the shared cluster.
            tokens[name] = f"tool-interrupt-{name}-{self.id()}"
            credentials.enroll(name, tokens[name])
        credentials.set_owner("owner-phone", True)
        self.owner_token, self.member_token = tokens["owner-phone"], tokens["member"]
        self.graph.runtime_config = {"browser_login": self.LOGIN}
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root, startup_canaries_ready=True)

        def compose(_base, scope, project):
            graph = ProjectGraph(self.database, scope, project)
            graph.runtime_config = self.graph.runtime_config
            service = SimpleNamespace(graph=graph, state_root=self.root,
                                      notifier=mock.Mock(**{"close.return_value": False}))
            return service, mock.Mock()

        self.enterContext(mock.patch("agentos.storage.http_contexts.compose", side_effect=compose))
        self.enterContext(mock.patch("agentos.server.GitHubWebhookReceiver"))
        self.enterContext(mock.patch("agentos.server.RepositoryRegistry"))
        self.handler = server.make_handler(self.service, mock.Mock(), ts_identity=self.LOGIN,
                                           _build_identity={}, **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)
        self.current = tool_interrupts.hold(self.graph, run_id="run-envelope",
                                            operation="github.pull_request.ready", arguments={"pull_request": 7})

    def send(self, method, path, *, token=None, body=None, login=LOGIN, csrf=True):
        request = object.__new__(self.handler)
        request.command, request.path = method, path
        request.request_version, request.requestline = "HTTP/1.1", f"{method} {path} HTTP/1.1"
        request.client_address = ("127.0.0.1", 12345)  # the linked browser login is loopback only
        raw = b"" if body is None else json.dumps(body).encode()
        request.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        if login:
            request.headers[server.TS_LOGIN_HEADER] = login
        if token:
            request.headers["Authorization"] = "Bearer " + token
        if csrf:
            request.headers.update({"Cookie": f"{server.CSRF_COOKIE}=token", server.CSRF_HEADER: "token"})
        request.rfile, request.wfile = io.BytesIO(raw), io.BytesIO()
        request.close_connection = True
        getattr(request, "do_" + method)()
        head, _, payload = request.wfile.getvalue().partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        return int(lines[0].split()[1]), dict(line.split(": ", 1) for line in lines[1:]), payload

    def submit(self, prefix, message, **options):
        status, _, payload = self.send(
            "POST", f"{prefix}/tool-interrupts/{self.current['interrupt_id']}/submit", body=message, **options)
        return status, json.loads(payload)

    def message(self):
        status, _, body = self.send("GET", "/api/v1/tool-interrupts", csrf=False)
        self.assertEqual(status, 200)
        row = next(row for row in json.loads(body)["tool_interrupts"]
                   if row["interrupt_id"] == self.current["interrupt_id"])
        return next(component["message"] for component in row["review_surface"]["components"]
                    if component["id"] == "approve")

    def events(self):
        return list(self.graph.iter_type("Event"))

    def test_authenticated_streams_send_finite_sse_and_unauthenticated_reads_are_refused(self):
        before = self.events()
        expected = review_surface.project_ag_ui(self.graph, self.current["interrupt_id"])
        for prefix, token in (("/api/agent/v1", self.member_token), ("/api/v1", None)):
            status, _, body = self.send("GET", f"{prefix}/tool-interrupts", token=token, csrf=False)
            self.assertEqual(status, 200)
            [row] = json.loads(body)["tool_interrupts"]
            self.assertEqual(row, {**{key: self.current[key] for key in (
                "interrupt_id", "operation", "arguments", "digest", "expires_at", "status")},
                "review_surface": review_surface.project_a2ui(self.graph, self.current["interrupt_id"])})
            status, headers, body = self.send("GET", f"{prefix}/runs/run-envelope/tool-interrupts/stream",
                                              token=token, csrf=False)
            self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"]),
                             (200, "text/event-stream; charset=utf-8", "no-store"))
            self.assertEqual(int(headers["Content-Length"]), len(body))
            self.assertEqual(sse_events(body), expected)
            status, headers, body = self.send("GET", f"{prefix}/runs/run-empty/tool-interrupts/stream",
                                              token=token, csrf=False)
            self.assertEqual((status, headers["Content-Length"], body), (200, "0", b""))
        for prefix, token, login, expected_status, code in (
            ("/api/agent/v1", None, self.LOGIN, 401, "unauthorized"),
            ("/api/agent/v1", "invalid", self.LOGIN, 401, "unauthorized"),
            ("/api/v1", None, None, 403, "identity_required"),
            ("/api/v1", None, "someone-else@example.invalid", 403, "identity_required"),
        ):
            status, _, body = self.send("GET", f"{prefix}/runs/run-envelope/tool-interrupts/stream",
                                        token=token, login=login, csrf=False)
            self.assertEqual((status, json.loads(body)["error"]), (expected_status, code))
            status, _, body = self.send("GET", f"{prefix}/tool-interrupts",
                                        token=token, login=login, csrf=False)
            self.assertEqual((status, json.loads(body)["error"]), (expected_status, code))
        self.assertEqual(self.events(), before)

    def test_session_owner_and_csrf_gates_refuse_before_submit(self):
        message = self.message()
        # The native browser session is the owner when the linked login's
        # membership is; this seam makes it a non-owner.
        browser_owner = mock.patch.object(ProjectPrincipals, "is_owner", return_value=False)
        cases = (
            ("/api/agent/v1", {"csrf": False}, None, 401, "unauthorized"),
            ("/api/agent/v1", {"token": "invalid"}, None, 401, "unauthorized"),
            ("/api/agent/v1", {"token": self.member_token}, None, 403, "tool_interrupt.owner_required"),
            ("/api/v1", {"login": None}, None, 403, "identity_required"),
            ("/api/v1", {"csrf": False}, None, 403, "csrf_required"),
            ("/api/v1", {}, browser_owner, 403, "tool_interrupt.owner_required"),
        )
        for prefix, options, seam, expected_status, code in cases:
            with self.subTest(prefix=prefix, code=code, options=options):
                before = self.events()
                with mock.patch.object(review_surface, "submit") as submit, \
                        mock.patch.object(tool_interrupts, "execute") as execute, \
                        (seam or nullcontext()):
                    status, result = self.submit(prefix, message, **options)
                self.assertEqual((status, result["error"]), (expected_status, code))
                self.assertEqual(self.events(), before)
                submit.assert_not_called()
                execute.assert_not_called()

    def test_each_surface_records_its_session_actor_over_a_forged_echo(self):
        for prefix, options, actor in (("/api/agent/v1", {"token": self.owner_token, "csrf": False}, "owner-phone"),
                                       ("/api/v1", {}, str(self.scope.principal))):
            with self.subTest(prefix=prefix):
                self.current = tool_interrupts.hold(self.graph, run_id="run-envelope",
                                                    operation="github.pull_request.ready",
                                                    arguments={"pull_request": 7})
                before = len(self.events())
                with mock.patch.object(tool_interrupts, "execute") as execute:
                    status, result = self.submit(prefix, {**self.message(), "actor": "forged-owner"}, **options)
                self.assertEqual((status, result["status"], result["actor"]), (200, "approved", actor))
                self.assertEqual(len(self.events()), before + 1)
                self.assertEqual([node.payload["actor"] for node in self.events()
                                  if node.payload["interrupt_id"] == self.current["interrupt_id"]
                                  and node.payload["status"] == "approved"], [actor])
                execute.assert_not_called()


class HeldCallsScreenWiringTest(unittest.TestCase):
    def test_catalog_markup_and_interactions_without_sockets(self):
        # Real catalog projections with only the graph read replaced. The native
        # test above repeats this same Node proof with authenticated route bodies.
        first = _preview_fixture()[0]
        second = {**first, "interrupt_id": "01SECONDHELDCALL", "arguments": {"title": '<b>Ship & "go"</b>'}}
        second["review_surface"] = _fixture_surface(second)
        approved = {**first, "status": "approved", "actor": "owner@example.com"}
        approved["review_surface"] = _fixture_surface(approved)
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")) as directory:
            _screen_proof(self, Path(directory), {
                "listing": {"tool_interrupts": [second, first]},
                "after": {"tool_interrupts": [second, approved]}, "approved": approved,
                "refused": {"error": "review_surface.binding_mismatch", "detail": "review_surface.binding_mismatch"},
                "replayed": {"error": "review_surface.replay", "detail": "review_surface.replay", "replayed": True}})

    def test_both_work_navigations_link_and_work_js_routes_with_csrf(self):
        html = (WEB / "work.html").read_text()
        navs = re.findall(r'<nav class="(wide|compact)-nav"[^>]*>(.*?)</nav>', html, re.S)
        self.assertEqual([name for name, _ in navs], ["wide", "compact"])
        for name, nav in navs:
            self.assertRegex(nav, r'<a data-settings-nav="tool-calls" href="#/tool-calls">\s*'
                                  r'(?:<span>)?Held calls', name)
        work = (WEB / "work.js").read_text()
        self.assertIn('import { loadToolInterrupts } from "./work-tool-interrupts.js";', work)
        branch = work[work.index('location.hash === "#/tool-calls"'):]
        branch = branch[:branch.index("} else if")]
        self.assertIn('setActiveNav("tool-calls")', branch)
        self.assertIn("loadToolInterrupts(main, () => expectedRouteVersion === routeVersion", branch)
        self.assertIn("csrf: csrfToken", branch)
        self.assertIn("announce: (message) =>", branch)
        self.assertNotIn("fetch(", work)

    def test_preview_fixture_is_one_held_call_in_the_listing_shape(self):
        [call] = _preview_fixture()
        self.assertEqual(set(call), {"interrupt_id", "operation", "arguments", "digest", "status", "expires_at", "review_surface"})
        self.assertEqual(call["status"], "held")
        self.assertEqual(call["review_surface"]["actions"], ["approve", "reject", "cancel"])


def _screen_proof(case, root, recorded):
    payload = root / "tool-interrupts-screen.json"
    payload.write_text(json.dumps({**recorded, "catalog": [spec._asdict() for spec in review_surface.CATALOG]}))
    node = shutil.which("node")
    case.assertIsNotNone(node, "Node.js is required for the Held calls screen proof")
    proof = subprocess.run([node, "--test", str(Path(__file__).with_suffix(".mjs"))],
                           capture_output=True, text=True, timeout=60,
                           env={**os.environ, "TOOL_INTERRUPTS_SCREEN_PAYLOAD": str(payload)})
    case.assertEqual(proof.returncode, 0, proof.stdout + proof.stderr)


def _fixture_surface(call):
    review = {**{key: call[key] for key in (
        "interrupt_id", "operation", "arguments", "digest", "status", "expires_at")},
        "binding_token": f"sha256:fixture-{call['status']}",
        "actions": ["approve", "reject", "cancel"] if call["status"] == "held" else ["reject", "cancel"]}
    with mock.patch.object(review_surface, "_review", return_value=review):
        return review_surface.project_a2ui(None, call["interrupt_id"])


def _preview_fixture():
    arguments = {"pull_request": 7, "repository": "owner/repo"}
    call = {"interrupt_id": "01PREVIEWHELDCALL", "operation": "github.pull_request.ready",
             "arguments": arguments,
             "digest": content_digest({"operation": "github.pull_request.ready", "arguments": arguments}),
             "status": "held", "expires_at": 1795000000.0}
    return [{**call, "review_surface": _fixture_surface(call)}]


class _PreviewHandler(SimpleHTTPRequestHandler):
    """agentos/web plus one catalog fixture; an offered answer clears it."""

    calls = None
    answers = None

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/v1/tool-interrupts":
            self._json(200, {"tool_interrupts": self.calls})
        elif path.startswith("/api/"):
            self._json(404, {"error": "preview.unavailable"})
        else:
            super().do_GET()

    def do_POST(self):
        match = re.fullmatch(r"/api/v1/tool-interrupts/([^/]+)/submit", urlsplit(self.path).path)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if not match:
            return self._json(404, {"error": "preview.unavailable"})
        answer_key = json.dumps(body, sort_keys=True)
        if answer_key in self.answers:
            return self._json(409, {"error": "review_surface.replay", "detail": "review_surface.replay"})
        call = next((row for row in self.calls if row["interrupt_id"] == match.group(1)), None)
        if call is None:
            return self._json(404, {"error": "tool_interrupt.unknown", "detail": "tool_interrupt.unknown"})
        offered = [component["message"] for component in call["review_surface"]["components"]
                   if component["type"] == "button"]
        if body not in offered:
            return self._json(409, {"error": "review_surface.binding_mismatch", "detail": "review_surface.binding_mismatch"})
        status = {"approve": "approved", "reject": "rejected", "cancel": "cancelled"}[body["action_id"]]
        self.calls.remove(call)
        self.answers[answer_key] = {**call, "status": status, "actor": "preview-owner"}
        self._json(200, self.answers[answer_key])

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def preview(port: int) -> None:
    """Serve agentos/web at /work.html#/tool-calls with one fixture held call."""
    handler = type("Handler", (_PreviewHandler,), {"calls": _preview_fixture(), "answers": {}})
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(handler, directory=str(WEB)))
    with server:
        server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--preview":
        preview(int(sys.argv[2]))
    else:
        unittest.main()
