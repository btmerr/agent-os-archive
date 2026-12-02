"""Claude permission requests stay held until a person answers the exact call."""

from copy import deepcopy
import json
import os
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import effect_gateway, tool_interrupts
from agentos.runner.claude import (
    PERMISSION_OPERATION, REPLY_EVENT, ClaudePermissionBridge, ClaudePermissionError, LocalClaudeTools,
)
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())

RUN, SESSION = "run-claude", "session-1"


class ReplyTransport:
    """Records control responses; can fail a send after the bytes may have left."""

    def __init__(self, graph, *, fail=False):
        self.graph, self.fail = graph, fail
        self.sent = []
        self.intents_at_send = []

    def send(self, message):
        request_id = message["response"]["request_id"]
        self.intents_at_send.append([node.payload for node in select(
            self.graph, "Event", payload={"request_id": request_id}, kinds=(REPLY_EVENT,))])
        self.sent.append(deepcopy(message))
        if self.fail:
            raise BrokenPipeError("claude stdin closed")

    def behaviors(self):
        return [message["response"]["response"]["behavior"] for message in self.sent]


def control_request(request_id="req-1", command="git status", tool_use_id="toolu-1"):
    return {"type": "control_request", "request_id": request_id, "request": {
        "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": command},
        "permission_suggestions": [{"type": "addRules", "behavior": "allow", "destination": "session",
                                    "rules": [{"toolName": "Bash"}]}],
        "tool_use_id": tool_use_id}}


class ClaudeToolInterruptTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.transport = ReplyTransport(self.graph)

    def bridge(self, transport=None, *, session_id=SESSION, run_id=RUN):
        return ClaudePermissionBridge(self.graph, transport or self.transport, run_id=run_id, session_id=session_id)

    def answer(self, held, choice, answer_id=None, **kwargs):
        if choice in ("approve", "resume"):
            kwargs.setdefault("digest", held["digest"])
        return tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id=answer_id or f"answer-{choice}",
                                      choice=choice, actor="owner", **kwargs)

    def test_request_stays_held_and_paused_without_an_allow(self):
        bridge = self.bridge()
        held = bridge.receive(json.dumps(control_request()) + "\n")
        self.assertEqual(held["status"], "held")
        self.assertEqual(held["run"], RUN)
        self.assertEqual(held["arguments"], {"session_id": SESSION, "request_id": "req-1", "tool_name": "Bash",
                                             "input": {"command": "git status"}, "tool_use_id": "toolu-1"})
        self.assertEqual((bridge.settle(), self.transport.sent), ([], []))
        self.assertEqual(self.answer(held, "approve", digest="sha256:other")["refused"],
                         "tool_interrupt.digest_mismatch")
        self.assertEqual((bridge.settle(), self.transport.sent), ([], []))
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual((bridge.settle(), self.transport.sent), ([], []))
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "paused")
        self.answer(held, "resume")
        self.assertEqual(bridge.settle(), ["req-1"])
        self.assertEqual(self.transport.behaviors(), ["allow"])

    def test_matching_approval_sends_one_exact_single_use_allow(self):
        bridge = self.bridge()
        held = bridge.receive(control_request())
        self.answer(held, "approve")
        self.assertEqual(bridge.settle(), ["req-1"])
        self.assertEqual(self.transport.sent, [{"type": "control_response", "response": {
            "subtype": "success", "request_id": "req-1",
            "response": {"behavior": "allow", "updatedInput": {"command": "git status"}}}}])
        self.assertNotIn("updatedPermissions", self.transport.sent[0]["response"]["response"])
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "executed")
        # A duplicate delivery and a reconstructed bridge both see the settled call.
        self.assertEqual(bridge.receive(control_request())["status"], "executed")
        self.assertEqual(bridge.settle(), [])
        self.assertEqual(self.bridge().settle(), [])
        self.assertEqual(self.answer(held, "approve", answer_id="again")["refused"], "tool_interrupt.not_held")
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.bridge().requests(), [{"request_id": "req-1", "interrupt_id": held["interrupt_id"],
                                                     "status": "executed", "replied": True}])

    def test_duplicate_delivery_and_reconstruction_keep_one_interrupt_and_one_allow(self):
        first = self.bridge().receive(control_request())
        again = self.bridge().receive(json.dumps(control_request()))
        self.assertEqual(again["interrupt_id"], first["interrupt_id"])
        self.assertEqual(len(self.bridge().requests()), 1)
        self.answer(first, "approve")
        self.answer(first, "approve")  # a duplicated mobile answer
        replies = [self.bridge().settle() for _ in range(3)]
        self.assertEqual(replies, [["req-1"], [], []])
        self.assertEqual(self.transport.behaviors(), ["allow"])

    def test_rejected_cancelled_expired_and_superseded_calls_never_allow(self):
        for choice in ("reject", "cancel", "expire", "edit"):
            with self.subTest(choice=choice):
                transport = ReplyTransport(self.graph)
                bridge = self.bridge(transport, run_id=f"{RUN}-{choice}")
                held = bridge.request_permission("req-1", control_request()["request"], ttl_seconds=60, now=1000.0)
                if choice == "expire":
                    self.assertEqual(bridge.settle(now=1030.0), [])
                    self.assertEqual(bridge.settle(now=1061.0), ["req-1"])
                else:
                    kwargs = {"arguments": {**held["arguments"], "input": {"command": "git status --short"}}} \
                        if choice == "edit" else {}
                    settled = self.answer(held, choice, now=1001.0, **kwargs)
                    if choice == "edit":
                        successor = tool_interrupts.state(self.graph, settled["successor"])
                        # Same request id in the edited arguments, yet the successor binds nothing.
                        self.answer(successor, "approve", now=1002.0)
                        self.assertEqual(tool_interrupts.state(self.graph, successor["interrupt_id"])["status"],
                                         "approved")
                    self.assertEqual(bridge.settle(now=1003.0), ["req-1"])
                status = {"reject": "rejected", "cancel": "cancelled", "expire": "expired",
                          "edit": "superseded"}[choice]
                self.assertEqual(transport.sent[0]["response"]["response"],
                                 {"behavior": "deny", "message": f"Agent OS did not allow this call: {status}"})
                late = self.answer(held, "approve", answer_id="late", now=1004.0)
                self.assertIn("refused", late)
                self.assertEqual(self.bridge(transport, run_id=f"{RUN}-{choice}").settle(now=1005.0), [])
                self.assertEqual(transport.behaviors(), ["deny"])
                self.assertEqual([row["interrupt_id"] for row in bridge.requests()], [held["interrupt_id"]])

    def test_reused_request_id_with_changed_arguments_is_refused(self):
        held = self.bridge().receive(control_request())
        changed = self.bridge().receive(control_request(command="git push --force"))
        self.assertEqual(changed["refused"], "claude.permission.arguments_changed")
        self.assertEqual(changed["interrupt_id"], held["interrupt_id"])
        self.assertEqual(changed["status"], "cancelled")
        self.assertEqual(self.bridge().receive(control_request(command="git push --force"))["refused"],
                         "claude.permission.arguments_changed")
        self.assertEqual(self.answer(held, "approve")["refused"], "tool_interrupt.not_held")
        self.assertEqual(len(self.bridge().requests()), 1)
        self.assertEqual(self.bridge().settle(), ["req-1"])
        self.assertEqual(self.transport.behaviors(), ["deny"])
        # A changed tool_use_id under the same request id is a different call too.
        self.assertEqual(self.bridge().receive(control_request(tool_use_id="toolu-2"))["refused"],
                         "claude.permission.arguments_changed")
        self.assertEqual(self.transport.behaviors(), ["deny"])

    def test_requests_bind_run_and_session(self):
        other_session = ReplyTransport(self.graph)
        other_run = ReplyTransport(self.graph)
        mine = self.bridge().receive(control_request())
        theirs = self.bridge(other_session, session_id="session-2").receive(control_request())
        foreign = self.bridge(other_run, run_id="run-other").receive(control_request())
        self.assertEqual(len({mine["interrupt_id"], theirs["interrupt_id"], foreign["interrupt_id"]}), 3)
        self.assertEqual(len({mine["digest"], theirs["digest"]}), 2)
        self.answer(mine, "approve")
        self.assertEqual(self.bridge(other_session, session_id="session-2").settle(), [])
        self.assertEqual(self.bridge(other_run, run_id="run-other").settle(), [])
        self.assertEqual(self.bridge().settle(), ["req-1"])
        self.assertEqual((other_session.sent, other_run.sent, self.transport.behaviors()), ([], [], ["allow"]))

    def test_reply_intent_precedes_every_send(self):
        bridge = self.bridge()
        approved = bridge.receive(control_request("req-1"))
        rejected = bridge.receive(control_request("req-2", command="rm -rf build"))
        self.answer(approved, "approve")
        self.answer(rejected, "reject")
        self.assertEqual(bridge.settle(), ["req-1", "req-2"])
        intents = self.transport.intents_at_send
        self.assertEqual([[(row["interrupt_id"], row["behavior"]) for row in rows] for rows in intents],
                         [[(approved["interrupt_id"], "allow")], [(rejected["interrupt_id"], "deny")]])
        self.assertEqual({row["run"] for rows in intents for row in rows}, {RUN})

    def test_ambiguous_allow_stays_in_doubt_and_is_never_replayed(self):
        failing = ReplyTransport(self.graph, fail=True)
        held = self.bridge(failing).receive(control_request())
        self.answer(held, "approve")
        with self.assertRaises(ClaudePermissionError) as raised:
            self.bridge(failing).settle()
        self.assertEqual(raised.exception.code, "claude.permission.reply_in_doubt")
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "in_doubt")
        self.assertEqual(failing.behaviors(), ["allow"])
        healthy = ReplyTransport(self.graph)
        self.assertEqual(self.bridge(healthy).receive(control_request())["status"], "in_doubt")
        self.assertEqual(self.bridge(healthy).settle(), [])
        self.assertEqual(self.bridge(healthy).requests()[0]["replied"], True)
        tool_interrupts.reconcile(self.graph, held["interrupt_id"], happened=False, observation={"tool": "absent"})
        self.assertEqual(self.bridge(healthy).settle(), [])
        self.assertEqual(healthy.sent, [])

    def test_ambiguous_deny_is_never_resent(self):
        failing = ReplyTransport(self.graph, fail=True)
        held = self.bridge(failing).receive(control_request())
        self.answer(held, "reject")
        with self.assertRaises(ClaudePermissionError) as raised:
            self.bridge(failing).settle()
        self.assertEqual(raised.exception.code, "claude.permission.reply_in_doubt")
        healthy = ReplyTransport(self.graph)
        self.assertEqual(self.bridge(healthy).settle(), [])
        self.assertEqual(healthy.sent, [])

    def test_intent_without_a_reply_is_never_completed_after_reconstruction(self):
        held = self.bridge().receive(control_request())
        self.answer(held, "approve")

        def crash(_arguments):
            raise KeyboardInterrupt  # the process died between execute's intent and the reply
        with self.assertRaises(KeyboardInterrupt):
            tool_interrupts.execute(self.graph, held["interrupt_id"], crash)
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "executing")
        self.assertEqual(self.bridge().settle(), [])
        self.assertEqual(self.transport.sent, [])

    def test_unrelated_and_malformed_requests(self):
        bridge = self.bridge()
        self.assertIsNone(bridge.receive({"type": "assistant", "message": {}}))
        self.assertIsNone(bridge.receive({"type": "control_request", "request_id": "r",
                                          "request": {"subtype": "hook_callback"}}))
        for message in ({**control_request(), "request_id": ""},
                        {**control_request(), "request": {"subtype": "can_use_tool", "tool_name": "Bash",
                                                          "input": "ls"}}):
            with self.assertRaises(ClaudePermissionError) as raised:
                bridge.receive(message)
            self.assertEqual(raised.exception.code, "claude.permission.invalid_request")
        with self.assertRaises(ClaudePermissionError):
            ClaudePermissionBridge(self.graph, self.transport, run_id=RUN, session_id=None)
        self.assertEqual((bridge.requests(), self.transport.sent), ([], []))

    def test_effect_inventory_declares_the_exact_call_single_use_boundary(self):
        operation = next(op for op in effect_gateway.OPERATIONS if op.id == PERMISSION_OPERATION)
        self.assertEqual((operation.provider, operation.gateway, operation.call_site),
                         ("claude", effect_gateway.BOUND, "agentos/runner/claude.py:request_permission"))
        self.assertIn("exact tool name and input", operation.binds)
        self.assertIn("reused request id", operation.binds)
        self.assertIn("one allow for this exact call", operation.approval)
        self.assertIn("never updatedPermissions", operation.approval)
        self.assertIn("never replayed", operation.reconciliation)
        self.assertIn(PERMISSION_OPERATION, effect_gateway.coverage()["not_yet_brokered"])


class LocalClaudeLaunchAuthorityTest(NativeGraphCase):
    """Enforce-mode launches bind only through the native storage authority."""

    def setUp(self):
        super().setUp()
        self.state = self.configure_native_state(self.root / "state")
        config = json.loads((self.state / "postgres.json").read_text(encoding="utf-8"))
        self.graph.runtime_config = {"host": config["host"]}
        self.mission_id = self.mission("mission-claude").id
        # Read the mode through the policy, never by changing installed policy.
        self.enterContext(mock.patch("agentos.policy.get_enum", return_value="enforce"))

    def tools(self, state_root, *, launch_run=None, launch_session=None):
        tools = LocalClaudeTools(self.graph, state_root, self.mission_id, RUN, adapter=None)
        self.assertEqual(tools.mode, "enforce")
        tools.launch = SimpleNamespace(run_id=launch_run or RUN, session_id=launch_session or tools.session_id,
                                       argv=["claude", "--permission-prompt-tool", "stdio"])
        payload = {"engine": "claude", "run_dir": str((tools.state_root / "runs" / RUN).resolve()),
                   **tools.run_fields()}
        return tools, payload

    def bound_events(self):
        return select(self.graph, "Event", kinds=("claude.run.bound",))

    def assert_refused(self, tools, payload):
        with self.assertRaises(ClaudePermissionError) as raised:
            tools.launch_options(payload)
        self.assertEqual(raised.exception.code, "claude.process.authority_unavailable_or_mismatched")
        self.assertEqual(self.bound_events(), [])

    def test_missing_native_storage_authority_refuses_without_binding(self):
        unconfigured = self.root / "unconfigured"
        unconfigured.mkdir()
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            self.assert_refused(*self.tools(unconfigured))

    def test_launch_for_another_run_or_session_refuses_without_binding(self):
        for overrides in ({"launch_run": "run-other"}, {"launch_session": "session-other"}):
            with self.subTest(**overrides):
                self.assert_refused(*self.tools(self.state, **overrides))
        # The same native authority binds the matching launch exactly once.
        tools, payload = self.tools(self.state)
        options = tools.launch_options(payload)
        self.assertIs(options["claude_launch"], tools.launch)
        self.assertEqual([event.payload["session_id"] for event in self.bound_events()], [tools.session_id])


if __name__ == "__main__":
    unittest.main()
