"""Two socket-free ACP runtimes exercise one capability-bound client."""

from collections import deque
from copy import deepcopy
from datetime import datetime
import json
import unittest
from unittest.mock import patch

from agentos import codex_app_server, effect_gateway, tool_interrupts
from agentos.access_broker import AccessBroker, AccessGrant, Observation
from agentos.agent_protocol import ACPClient, ACPError, TOOL_OPERATION
from agentos.codex_app_server import CodexAppServerClient, CodexAppServerError
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ScriptedRuntime:
    """A JSON line peer which waits for permission before finishing a tool turn."""

    name = "scripted"
    capabilities = {}

    def __init__(self, *, permission=False, pause_turn=False):
        self.sent = []
        self.incoming = deque()
        self.permission = permission
        self.pause_turn = pause_turn
        self.turn_id = None
        self.session_id = f"{self.name}-session"
        self.version = 1
        self.options = [
            {"optionId": "always", "name": "Always", "kind": "allow_always"},
            {"optionId": "once", "name": "Once", "kind": "allow_once"},
            {"optionId": "no", "name": "Reject", "kind": "reject_once"},
        ]
        self.tool_call = {"toolCallId": "tool-1", "title": "Change a file", "kind": "edit",
                          "rawInput": {"path": "example.txt", "content": "hello"}}

    def response(self, request_id, result):
        self.incoming.append({"jsonrpc": "2.0", "id": request_id, "result": result})

    def update(self, update):
        self.incoming.append({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": self.session_id, "update": update}})

    def permission_request(self):
        return {"jsonrpc": "2.0", "id": "permission-1", "method": "session/request_permission",
                "params": {"sessionId": self.session_id, "toolCall": deepcopy(self.tool_call),
                           "options": deepcopy(self.options)}}

    def send(self, message):
        self.sent.append(deepcopy(message))
        method = message.get("method")
        if method == "initialize":
            self.response(message["id"], {"protocolVersion": self.version,
                          "agentCapabilities": deepcopy(self.capabilities),
                          "agentInfo": {"name": self.name, "version": "scripted"}})
        elif method == "session/new":
            self.response(message["id"], {"sessionId": self.session_id})
        elif method == "session/load":
            if not self.capabilities.get("loadSession"):
                raise AssertionError("session/load was not advertised")
            if message["params"]["sessionId"] != self.session_id:
                raise AssertionError("client changed session identity")
            self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "replay"}})
            self.response(message["id"], {})
        elif method == "session/prompt":
            self.turn_id = message["id"]
            self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello"}})
            self.update({"sessionUpdate": "tool_call", **deepcopy(self.tool_call)})
            if self.permission:
                self.incoming.append(self.permission_request())
            elif not self.pause_turn:
                self.response(self.turn_id, {"stopReason": "end_turn"})
        elif method == "session/cancel":
            if "id" in message:
                raise AssertionError("cancel must be a notification")
            self.response(self.turn_id, {"stopReason": "cancelled"})
        elif message.get("id") == "permission-1" and "result" in message:
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "tool-1", "status": "completed"})
            self.response(self.turn_id, {"stopReason": "end_turn"})

    def receive(self):
        return json.dumps(self.incoming.popleft()) + "\n" if self.incoming else None

    def methods(self):
        return [message["method"] for message in self.sent if "method" in message]

    def permission_replies(self):
        return [message for message in self.sent if message.get("id") == "permission-1" and "result" in message]


class OpencodeRuntime(ScriptedRuntime):
    name = "opencode"
    capabilities = {"loadSession": True, "promptCapabilities": {"image": True, "embeddedContext": True}}


class KimiRuntime(ScriptedRuntime):
    name = "kimi"
    capabilities = {"promptCapabilities": {"audio": True}}


class AgentProtocolTest(NativeGraphCase):
    def client(self, runtime, *, initialize=True):
        client = ACPClient(self.graph, runtime, runtime_name=runtime.name, run_id=f"run-{runtime.name}")
        if initialize:
            client.initialize()
        return client

    def events(self, runtime, session_id=None):
        return [node.payload for node in select(
            self.graph, "Event", kind_prefix="acp.",
            payload={"runtime": runtime.name, "session_id": session_id or runtime.session_id},
            limit=100, newest_first=False, insertion_order=True)]

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(ACPError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def start_permission(self, runtime):
        client = self.client(runtime)
        client.new_session(cwd=self.root)
        turn = client.prompt(runtime.session_id, [{"type": "text", "text": "edit it"}])
        for _ in range(3):
            client.receive()
        held_event = self.events(runtime)[-1]
        held = tool_interrupts.state(self.graph, held_event["interrupt_id"])
        return client, turn, held

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(
            self.graph, held["interrupt_id"], answer_id=f"human-{choice}",
            choice=choice, actor="person", digest=held["digest"], **extra)

    def access_receipts(self):
        return [node.payload for node in select(
            self.graph, "Receipt", payload={"operation": TOOL_OPERATION}, limit=100,
            newest_first=False, insertion_order=True)]

    def test_both_runtimes_initialize_create_and_stream_a_turn(self):
        for runtime in (OpencodeRuntime(), KimiRuntime()):
            with self.subTest(runtime=runtime.name):
                client = self.client(runtime)
                self.assertEqual(client.capabilities, runtime.capabilities)
                self.assertEqual(client.agent_info["name"], runtime.name)
                self.assertEqual(runtime.sent[0]["params"]["protocolVersion"], 1)
                self.assertEqual(runtime.sent[0]["params"]["clientCapabilities"], {
                    "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
                session = client.new_session(cwd=self.root)
                self.assertEqual(session["sessionId"], runtime.session_id)
                turn = client.prompt(session["sessionId"], [{"type": "text", "text": "hello"}])
                self.assertEqual(client.wait(turn), {"stopReason": "end_turn"})
                events = self.events(runtime)
                self.assertEqual([event["sequence"] for event in events], [1, 2])
                self.assertEqual([event["kind"] for event in events], ["acp.session.update"] * 2)
                self.assertEqual([event["update"]["sessionUpdate"] for event in events],
                                 ["agent_message_chunk", "tool_call"])
                self.assertTrue(all(event["runtime"] == runtime.name and
                                    event["session_id"] == runtime.session_id for event in events))
                self.assertEqual(runtime.methods(), ["initialize", "session/new", "session/prompt"])

    def test_reconnect_loads_only_when_advertised_and_continues_durable_sequence(self):
        original = OpencodeRuntime()
        client = self.client(original)
        client.new_session(cwd=self.root)
        client.wait(client.prompt(original.session_id, [{"type": "text", "text": "first"}]))
        replacement = OpencodeRuntime()
        client.reconnect(replacement, original.session_id, cwd=self.root)
        self.assertEqual(replacement.methods(), ["initialize", "session/load"])
        restarted_peer = OpencodeRuntime()
        restarted = self.client(restarted_peer)
        restarted.load_session(original.session_id, cwd=self.root)
        restarted.wait(restarted.prompt(original.session_id, [{"type": "text", "text": "next"}]))
        self.assertEqual([event["sequence"] for event in self.events(original)], list(range(1, 7)))

        no_load = KimiRuntime()
        self.assert_code("acp.load_session_unsupported", client.reconnect,
                         no_load, no_load.session_id, cwd=self.root)
        self.assertEqual(no_load.methods(), ["initialize"])
        self.assertNotIn("loadSession", client.capabilities)

    def test_version_refusal_and_use_before_initialize_have_stable_codes(self):
        runtime = OpencodeRuntime()
        runtime.version = 2
        client = self.client(runtime, initialize=False)
        self.assert_code("acp.not_initialized", client.new_session, cwd=self.root)
        self.assert_code("acp.protocol_version_unsupported", client.initialize)
        self.assertFalse(client.initialized)
        self.assertEqual(client.capabilities, {})
        self.assert_code("acp.not_initialized", client.prompt, runtime.session_id, [])

    def test_prompt_content_is_bound_to_each_runtime_advertisement(self):
        blocks = {"image": {"type": "image", "data": "YQ==", "mimeType": "image/png"},
                  "audio": {"type": "audio", "data": "YQ==", "mimeType": "audio/wav"},
                  "resource": {"type": "resource", "resource": {"uri": "file:///example", "text": "a"}},
                  "resource_link": {"type": "resource_link", "uri": "file:///example", "name": "example"}}
        for runtime, supported in ((OpencodeRuntime(), {"image", "resource", "resource_link"}),
                                   (KimiRuntime(), {"audio", "resource_link"})):
            client = self.client(runtime)
            for kind, block in {**blocks, "unknown": {"type": "future"}}.items():
                with self.subTest(runtime=runtime.name, kind=kind):
                    before = len(runtime.sent)
                    if kind in supported:
                        client.wait(client.prompt(runtime.session_id, [block]))
                    else:
                        self.assert_code("acp.prompt_content_unsupported", client.prompt,
                                         runtime.session_id, [{"type": "text", "text": "ok"}, block])
                        self.assertEqual(len(runtime.sent), before)

    def test_cancellation_is_a_notification_during_a_streaming_turn(self):
        runtime = KimiRuntime(pause_turn=True)
        client = self.client(runtime)
        client.new_session(cwd=self.root)
        turn = client.prompt(runtime.session_id, [{"type": "text", "text": "work"}])
        client.receive()
        client.cancel(runtime.session_id)
        self.assertEqual(client.wait(turn), {"stopReason": "cancelled"})
        self.assertNotIn("id", runtime.sent[-1])
        self.assertEqual(len(self.events(runtime)), 2)

    def test_permission_waits_for_a_person_with_matching_digest_and_replies_once(self):
        runtime = OpencodeRuntime(permission=True)
        client, turn, held = self.start_permission(runtime)
        self.assertEqual((held["status"], held["operation"], held["arguments"]),
                         ("held", TOOL_OPERATION, runtime.tool_call))
        self.assertEqual(client.settle(), [])
        self.assertEqual(runtime.permission_replies(), [])
        wrong = tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id="wrong",
                                       choice="approve", actor="person", digest="wrong")
        self.assertEqual(wrong["refused"], "tool_interrupt.digest_mismatch")
        self.assertEqual(client.settle(), [])
        self.answer(held, "message", message="checking this")
        self.assertEqual(client.settle(), [])
        self.answer(held, "approve")
        execute = AccessBroker.execute
        calls = []

        def brokered_send(broker, **kwargs):
            calls.append(kwargs)
            self.assertEqual(kwargs["observe"](), (Observation.ABSENT, None))
            result = execute(broker, **kwargs)
            self.assertEqual(kwargs["observe"](), (Observation.INCONCLUSIVE, None))
            return result

        original_send = runtime.send

        def send_after_intents(message):
            self.assertEqual(self.access_receipts()[-1]["access_status"], "intent")
            self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "executing")
            original_send(message)

        with patch.object(AccessBroker, "execute", autospec=True, side_effect=brokered_send), \
                patch.object(runtime, "send", side_effect=send_after_intents):
            self.assertEqual(client.settle(), ["permission-1"])
        self.assertEqual(len(calls), 1)
        grant = calls[0]["grant"]
        self.assertEqual((grant.run_id, grant.operation, grant.use_limit, grant.approving_answer_id),
                         ("run-opencode", TOOL_OPERATION, 1, "human-approve"))
        self.assertEqual(grant.target, {"runtime": runtime.name, "session_id": runtime.session_id,
                                      "request_id": "permission-1", "interrupt_id": held["interrupt_id"],
                                      "option_id": "once"})
        self.assertEqual(grant.destination, {"runtime": runtime.name, "session_id": runtime.session_id})
        self.assertEqual(grant.reviewed_candidate_digest, held["digest"])
        self.assertAlmostEqual(datetime.fromisoformat(grant.expires_at).timestamp(), held["expires_at"], delta=0.000001)
        self.assertEqual([item["access_status"] for item in self.access_receipts()], ["intent", "success"])
        self.assertEqual(AccessGrant.from_payload(self.access_receipts()[0]["grant"]), grant)
        self.assertEqual(runtime.permission_replies()[0]["result"], {
            "outcome": {"outcome": "selected", "optionId": "once"}})
        self.assertTrue(self.answer(held, "approve")["replayed"])
        self.assertEqual(client.settle(), [])
        self.assertEqual(len(runtime.permission_replies()), 1)
        self.assertEqual(len(self.access_receipts()), 2)
        self.assertEqual(client.wait(turn), {"stopReason": "end_turn"})
        events = self.events(runtime)
        self.assertEqual([event["sequence"] for event in events], list(range(1, 6)))
        self.assertEqual(events[-2]["kind"], "acp.permission.outcome")
        self.assertEqual(events[-2]["status"], "approved")

    def test_rejection_cancellation_and_expiry_use_reject_once_or_cancelled(self):
        for choice in ("reject", "cancel", "expire"):
            for reject_option in (True, False):
                with self.subTest(choice=choice, reject_option=reject_option):
                    runtime = KimiRuntime(permission=True)
                    if not reject_option:
                        runtime.options = runtime.options[:2]
                    client, turn, held = self.start_permission(runtime)
                    if choice == "expire":
                        now = held["expires_at"] + 1
                    else:
                        self.answer(held, choice)
                        now = None
                    self.assertEqual(client.settle(now=now), ["permission-1"])
                    outcome = runtime.permission_replies()[0]["result"]["outcome"]
                    self.assertEqual(outcome, {"outcome": "selected", "optionId": "no"}
                                     if reject_option else {"outcome": "cancelled"})
                    self.assertEqual(client.settle(now=now), [])
                    client.wait(turn)
                    event = [e for e in self.events(runtime) if e["kind"] == "acp.permission.outcome"][-1]
                    self.assertEqual(event["status"], {"reject": "rejected", "cancel": "cancelled",
                                                      "expire": "expired"}[choice])
        self.assertEqual(self.access_receipts(), [])

    def test_revoked_approving_answer_refuses_before_send_even_after_broker_intent(self):
        journal = AccessBroker._journal
        for stage in ("before", "after_intent"):
            with self.subTest(stage=stage):
                runtime = KimiRuntime(permission=True)
                client, _, held = self.start_permission(runtime)
                answer_id = f"approve-{stage}"
                tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id=answer_id,
                                       choice="approve", actor="person", digest=held["digest"])

                def revoke():
                    self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": answer_id}, {"creator": "person"})

                def journal_then_revoke(broker, grant, status, code, *args, **kwargs):
                    result = journal(broker, grant, status, code, *args, **kwargs)
                    if status == "intent":
                        revoke()
                    return result

                if stage == "before":
                    revoke()
                with patch.object(AccessBroker, "_journal", autospec=True, side_effect=journal_then_revoke):
                    self.assertEqual(client.settle(), [])
                self.assertEqual(client.settle(), [])
                self.assertEqual(runtime.permission_replies(), [])
                self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "approved")
                event = self.events(runtime)[-1]
                self.assertEqual((event["kind"], event["code"], event["request_id"], event["interrupt_id"]),
                                 ("acp.permission.refused", "access.grant_revoked", "permission-1", held["interrupt_id"]))

    def test_other_answer_revocation_does_not_revoke_approval(self):
        runtime = KimiRuntime(permission=True)
        client, _, held = self.start_permission(runtime)
        self.answer(held, "message", message="reviewing")
        self.answer(held, "approve")
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                            "approving_answer_id": "human-message"}, {"creator": "person"})
        self.assertEqual(client.settle(), ["permission-1"])
        self.assertEqual(len(runtime.permission_replies()), 1)

    def test_late_approval_is_expired_and_allow_always_is_never_a_fallback(self):
        for expiry in (True, False):
            runtime = OpencodeRuntime(permission=True)
            runtime.options = runtime.options[:1]
            client, turn, held = self.start_permission(runtime)
            if expiry:
                result = self.answer(held, "approve", now=held["expires_at"] + 1)
                self.assertEqual(result["status"], "expired")
            else:
                self.answer(held, "approve")
            client.settle()
            self.assertEqual(runtime.permission_replies()[0]["result"]["outcome"], {"outcome": "cancelled"})
            client.wait(turn)

    def test_pause_and_edited_arguments_cannot_release_the_original_tool(self):
        runtime = OpencodeRuntime(permission=True)
        client, turn, held = self.start_permission(runtime)
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual(client.settle(), [])
        edited = self.answer(held, "edit", arguments={"rawInput": {"path": "different"}})
        successor = tool_interrupts.state(self.graph, edited["successor"])
        self.answer(successor, "approve")
        client.settle()
        self.assertEqual(runtime.permission_replies()[0]["result"]["outcome"]["optionId"], "no")
        client.wait(turn)

    def test_duplicate_permission_request_does_not_create_another_interrupt(self):
        runtime = KimiRuntime(permission=True)
        client, _, held = self.start_permission(runtime)
        duplicate = runtime.permission_request()
        runtime.incoming.append(duplicate)
        client.receive()
        self.assertEqual(len([event for event in self.events(runtime) if event["kind"] == "acp.permission.held"]), 1)
        self.assertEqual(client.request_permission(duplicate["id"], duplicate["params"])["interrupt_id"],
                         held["interrupt_id"])

    def test_fs_and_terminal_requests_are_refused_and_recorded(self):
        runtime = KimiRuntime()
        client = self.client(runtime)
        for number, method in enumerate(("fs/read_text_file", "fs/write_text_file", "terminal/create",
                                         "terminal/output", "terminal/kill", "terminal/release")):
            runtime.incoming.append({"jsonrpc": "2.0", "id": f"agent-{number}", "method": method,
                                     "params": {"sessionId": runtime.session_id}})
            client.receive()
            reply = runtime.sent[-1]
            self.assertEqual(reply, {"jsonrpc": "2.0", "id": f"agent-{number}",
                                     "error": {"code": -32601, "message": "Method not found"}})
            event = self.events(runtime)[-1]
            self.assertEqual((event["kind"], event["method"], event["sequence"]),
                             ("acp.method_not_found", method, number + 1))

    def test_disconnect_and_rpc_errors_do_not_succeed(self):
        runtime = KimiRuntime(pause_turn=True)
        client = self.client(runtime)
        self.assert_code("acp.disconnected", client.receive)
        turn = client.prompt(runtime.session_id, [{"type": "text", "text": "fail"}])
        runtime.incoming.append({"jsonrpc": "2.0", "id": turn, "error": {"code": -32000, "message": "failed"}})
        self.assert_code("acp.rpc_error", client.wait, turn)

    def test_ambiguous_permission_send_is_not_repeated(self):
        runtime = OpencodeRuntime(permission=True)
        client, _, held = self.start_permission(runtime)
        self.answer(held, "approve")
        original_send = runtime.send

        def fail_after_send(message):
            original_send(message)
            raise OSError("disconnected after write")

        runtime.send = fail_after_send
        self.assert_code("acp.permission_reply_in_doubt", client.settle)
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "in_doubt")
        self.assertEqual(client.settle(), [])
        self.assertEqual(len(runtime.permission_replies()), 1)
        self.assertEqual([item["access_status"] for item in self.access_receipts()], ["intent", "unresolved"])
        self.assertEqual(self.access_receipts()[-1]["code"], "access.reconciliation_unresolved")

    def test_tool_operation_is_brokered_at_the_permission_entry_point(self):
        operation = next(row for row in effect_gateway.OPERATIONS if row.id == TOOL_OPERATION)
        self.assertEqual((operation.gateway, operation.call_site),
                         (effect_gateway.BROKERED, "agentos/agent_protocol.py:request_permission"))
        self.assertEqual(effect_gateway.coverage()["brokered"], 6)


class ScriptedAppServer:
    """A JSON line Codex app-server peer which waits for an approval before finishing a turn."""

    name = "codex"

    def __init__(self, *, approval=None, jsonrpc=False):
        self.sent = []
        self.incoming = deque()
        self.approval = approval
        self.jsonrpc = jsonrpc
        self.thread_id = "thread-1"
        self.turn_id = "turn-1"
        self.approval_params = {"threadId": self.thread_id, "turnId": self.turn_id, "itemId": "item-1",
                                "reason": "needs a write"}
        if approval == "item/commandExecution/requestApproval":
            self.approval_params.update(command=["touch", "example.txt"], cwd="/work")

    def push(self, message):
        self.incoming.append({"jsonrpc": "2.0", **message} if self.jsonrpc else message)

    def notify(self, method, **params):
        self.push({"method": method, "params": params})

    def finish_turn(self, status="completed"):
        self.notify("thread/tokenUsage/updated", threadId=self.thread_id, turnId=self.turn_id,
                    tokenUsage={"last": {"inputTokens": 10, "outputTokens": 4, "totalTokens": 14}})
        self.notify("turn/completed", threadId=self.thread_id, turn={"id": self.turn_id, "status": status})

    def send(self, message):
        self.sent.append(deepcopy(message))
        method = message.get("method")
        if method == "initialize":
            self.push({"id": message["id"], "result": {"userAgent": "codex/scripted"}})
        elif method == "thread/start":
            self.notify("thread/started", thread={"id": self.thread_id})
            self.push({"id": message["id"], "result": {"thread": {"id": self.thread_id}, **message["params"]}})
        elif method == "turn/start":
            self.push({"id": message["id"], "result": {"turn": {"id": self.turn_id, "status": "inProgress"}}})
            self.notify("turn/started", threadId=self.thread_id, turn={"id": self.turn_id})
            self.notify("item/agentMessage/delta", threadId=self.thread_id, turnId=self.turn_id, delta="hi")
            if self.approval:
                self.push({"id": "approval-1", "method": self.approval, "params": deepcopy(self.approval_params)})
            else:
                self.finish_turn()
        elif method == "turn/interrupt":
            self.push({"id": message["id"], "result": {}})
            self.finish_turn("interrupted")
        elif message.get("id") == "approval-1" and "result" in message:
            self.finish_turn()

    def receive(self):
        return json.dumps(self.incoming.popleft()) + "\n" if self.incoming else None

    def methods(self):
        return [message["method"] for message in self.sent if "method" in message]

    def decisions(self):
        return [message["result"]["decision"] for message in self.sent
                if message.get("id") == "approval-1" and "result" in message]


class CodexAppServerTest(NativeGraphCase):
    def client(self, peer, *, initialize=True):
        client = CodexAppServerClient(self.graph, peer, runtime_name=peer.name, run_id="run-codex")
        if initialize:
            client.initialize()
        return client

    def events(self, thread_id="thread-1"):
        return [node.payload for node in select(
            self.graph, "Event", kind_prefix="codex.", payload={"runtime": "codex", "thread_id": thread_id},
            limit=100, newest_first=False, insertion_order=True)]

    def drain(self, client, peer):
        while peer.incoming:
            client.receive()

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(CodexAppServerError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def start(self, peer):
        client = self.client(peer)
        client.start_thread(model="gpt-5-codex", cwd=self.root, sandbox="workspace-write",
                            approval_policy="on-request")
        client.start_turn(peer.thread_id, "edit it")
        self.drain(client, peer)
        return client

    def held(self):
        event = [e for e in self.events() if e["kind"] == "codex.approval.held"][-1]
        return tool_interrupts.state(self.graph, event["interrupt_id"])

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id=f"human-{choice}",
                                      choice=choice, actor="person", digest=held["digest"], **extra)

    def test_handshake_thread_turn_and_interrupt_run_in_order_with_or_without_jsonrpc(self):
        for jsonrpc in (False, True):
            with self.subTest(jsonrpc=jsonrpc):
                peer = ScriptedAppServer(jsonrpc=jsonrpc)
                client = self.client(peer)
                thread = client.start_thread(model="gpt-5-codex", cwd=self.root, sandbox="read-only",
                                             approval_policy="untrusted")
                self.assertEqual(thread["thread"]["id"], peer.thread_id)
                turn = client.start_turn(peer.thread_id, "hello")
                self.assertEqual(client.interrupt(peer.thread_id, turn["turn"]["id"]), {})
                self.drain(client, peer)
                self.assertEqual(peer.methods(), ["initialize", "initialized", "thread/start", "turn/start",
                                                  "turn/interrupt"])
                self.assertNotIn("id", peer.sent[1])
                self.assertEqual(peer.sent[2]["params"], {"model": "gpt-5-codex", "cwd": str(self.root),
                                                          "sandbox": "read-only", "approvalPolicy": "untrusted"})
                self.assertEqual(peer.sent[3]["params"], {"threadId": peer.thread_id,
                                                          "input": [{"type": "text", "text": "hello"}]})
                self.assertEqual(peer.sent[4]["params"], {"threadId": peer.thread_id, "turnId": peer.turn_id})
                self.assertEqual(self.events()[-1]["params"]["turn"]["status"], "interrupted")

    def test_initialize_records_why_codex_speaks_app_server(self):
        self.client(ScriptedAppServer())
        [selection] = self.events(None)
        self.assertEqual((selection["kind"], selection["engine"], selection["protocol"]),
                         ("codex.selection", "codex", "app-server"))
        self.assertEqual(selection["reason"], codex_app_server.SELECTION_REASON)
        self.assertIn("per-turn usage counts", selection["reason"])
        self.assertIn(codex_app_server.SELECTION_REASON, " ".join(codex_app_server.__doc__.split()))

    def test_every_notification_is_an_event_whose_sequence_continues_from_the_graph(self):
        peer = ScriptedAppServer()
        self.start(peer)
        kinds = ["codex.thread/started", "codex.turn/started", "codex.item/agentMessage/delta",
                 "codex.thread/tokenUsage/updated", "codex.turn/completed"]
        events = self.events()
        self.assertEqual([event["kind"] for event in events], kinds)
        self.assertEqual([event["sequence"] for event in events], list(range(1, 6)))
        self.assertTrue(all(event["runtime"] == "codex" and event["thread_id"] == peer.thread_id
                            for event in events))
        usage = events[3]
        self.assertEqual((usage["turn_id"], usage["params"]["tokenUsage"]["last"]["totalTokens"]),
                         (peer.turn_id, 14))
        restarted = ScriptedAppServer()
        client = self.client(restarted)
        client.start_turn(restarted.thread_id, "next")
        self.drain(client, restarted)
        self.assertEqual([event["sequence"] for event in self.events()], list(range(1, 10)))

    def test_unsafe_thread_settings_are_refused_before_any_message(self):
        for sandbox, policy, code in (
                ("danger-full-access", "on-request", "codex.sandbox_unsupported"),
                ("workspace-write", "never", "codex.approval_policy_unsupported"),
                ("workspace-write", "on-failure", "codex.approval_policy_unsupported"),
                (None, "untrusted", "codex.sandbox_unsupported")):
            for initialize in (False, True):
                with self.subTest(sandbox=sandbox, policy=policy, initialize=initialize):
                    peer = ScriptedAppServer()
                    client = self.client(peer, initialize=initialize)
                    before = len(peer.sent)
                    self.assert_code(code, client.start_thread, model="gpt-5-codex", cwd=self.root,
                                     sandbox=sandbox, approval_policy=policy)
                    self.assertEqual(len(peer.sent), before)
        self.assert_code("codex.not_initialized", self.client(ScriptedAppServer(), initialize=False).start_thread,
                         model="m", cwd=self.root, sandbox="read-only", approval_policy="untrusted")

    def test_approval_waits_for_a_person_and_accepts_exactly_once(self):
        for method in codex_app_server.APPROVAL_METHODS:
            with self.subTest(method=method):
                peer = ScriptedAppServer(approval=method)
                client = self.start(peer)
                held = self.held()
                self.assertEqual((held["status"], held["operation"], held["arguments"]),
                                 ("held", "codex.app_server.approval",
                                  {"method": method, "params": peer.approval_params}))
                self.assertEqual(client.settle(), [])
                self.answer(held, "message", message="checking this")
                self.assertEqual(client.settle(), [])
                self.assertEqual(peer.decisions(), [])
                self.answer(held, "approve")
                self.assertEqual(client.settle(), ["approval-1"])
                self.assertTrue(self.answer(held, "approve")["replayed"])
                self.assertEqual(client.settle(), [])
                self.assertEqual(peer.decisions(), ["accept"])
                self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "executed")
                self.drain(client, peer)
                outcome = [e for e in self.events() if e["kind"] == "codex.approval.outcome"][-1]
                self.assertEqual((outcome["status"], outcome["decision"]), ("approved", "accept"))
                self.assertEqual(self.events()[-1]["kind"], "codex.turn/completed")

    def test_rejection_cancellation_expiry_and_supersession_decline(self):
        for choice in ("reject", "cancel", "expire", "edit", "late-approve"):
            with self.subTest(choice=choice):
                peer = ScriptedAppServer(approval="item/fileChange/requestApproval")
                client = self.start(peer)
                held = self.held()
                now = None
                if choice == "expire":
                    now = held["expires_at"] + 1
                elif choice == "late-approve":
                    self.assertEqual(self.answer(held, "approve", now=held["expires_at"] + 1)["status"], "expired")
                elif choice == "edit":
                    successor = self.answer(held, "edit", arguments={"method": "different"})["successor"]
                    self.answer(tool_interrupts.state(self.graph, successor), "approve")
                else:
                    self.answer(held, choice)
                self.assertEqual(client.settle(now=now), ["approval-1"])
                self.assertEqual(client.settle(now=now), [])
                self.assertEqual(peer.decisions(), ["decline"])
                outcome = [e for e in self.events() if e["kind"] == "codex.approval.outcome"][-1]
                self.assertEqual(outcome["status"], {"reject": "rejected", "cancel": "cancelled", "expire": "expired",
                                                     "edit": "superseded", "late-approve": "expired"}[choice])
        self.assertNotIn("acceptForSession", json.dumps([e for e in self.events()]))

    def test_paused_approval_is_not_answered(self):
        peer = ScriptedAppServer(approval="item/commandExecution/requestApproval")
        client = self.start(peer)
        held = self.held()
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual(client.settle(), [])
        self.assertEqual(peer.decisions(), [])

    def test_unsupported_server_requests_are_refused_and_recorded(self):
        peer = ScriptedAppServer()
        client = self.client(peer)
        for number, method in enumerate(("item/tool/requestUserInput", "execCommandApproval",
                                         "applyPatchApproval", "account/chatgptAuthTokens/refresh")):
            peer.push({"id": f"server-{number}", "method": method, "params": {"threadId": peer.thread_id}})
            client.receive()
            self.assertEqual(peer.sent[-1], {"id": f"server-{number}",
                                             "error": {"code": -32601, "message": "Method not found"}})
            event = self.events()[-1]
            self.assertEqual((event["kind"], event["method"], event["sequence"], event["error"]["code"]),
                             ("codex.request.refused", method, number + 1, -32601))
        self.assertEqual(tool_interrupts.cancel_run(self.graph, "run-codex", answer_id="none",
                                                    actor="person")["cancelled"], [])

    def test_disconnect_invalid_and_in_doubt_replies_do_not_succeed(self):
        peer = ScriptedAppServer(approval="item/commandExecution/requestApproval")
        client = self.start(peer)
        self.assert_code("codex.disconnected", client.receive)
        peer.incoming.append({"jsonrpc": "1.0", "method": "turn/started", "params": {}})
        self.assert_code("codex.invalid_message", client.receive)
        held = self.held()
        self.answer(held, "approve")
        original_send = peer.send

        def fail_after_send(message):
            original_send(message)
            raise OSError("disconnected after write")

        peer.send = fail_after_send
        self.assert_code("codex.approval_reply_in_doubt", client.settle)
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "in_doubt")
        self.assertEqual(client.settle(), [])
        self.assertEqual(peer.decisions(), ["accept"])

    def test_approval_operation_is_bound_at_the_approval_entry_point(self):
        operation = next(row for row in effect_gateway.OPERATIONS if row.id == codex_app_server.APPROVAL_OPERATION)
        self.assertEqual((operation.gateway, operation.call_site),
                         (effect_gateway.BOUND, "agentos/codex_app_server.py:request_approval"))


if __name__ == "__main__":
    unittest.main()
