"""Socket-free proof of the read-only handoff summary on both API surfaces."""

from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import approval_binding, handoff_summary, server, tool_interrupts
from agentos.graph import NODE_TYPES
from tests import factories
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())

OPERATION = "github.pull_request.ready"


class Request:
    route_deps = SimpleNamespace(brain_runtime=None)

    def __init__(self, command, actor="operator-a", body=None):
        self.command = command
        self._send_json = mock.Mock()
        self._post_ctx = SimpleNamespace(
            body=body or {}, actor=actor, principal=SimpleNamespace(owner=True),
            bearer_actor=None, result=None, result_status=200)


class HandoffSummaryTest(factories.NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def get(self, surface):
        agent = surface == "agent"
        path = ("/api/agent/v1" if agent else "/api/v1") + "/handoff"
        request = Request("GET")
        self.assertTrue(server._dispatch_get_route(
            request, self.service, urlsplit(path), server._AUTH_AGENT if agent else server._AUTH_BROWSER))
        response = request._send_json.call_args
        return response.kwargs["status"], response.args[0]

    def summary(self):
        """Both routes return the same body and building it appends nothing."""
        before = self.nodes()
        status, agent = self.get("agent")
        self.assertEqual(status, 200)
        self.assertEqual(self.get("browser"), (200, agent))
        self.assertEqual(self.nodes(), before)
        self.assertEqual(agent, handoff_summary.summary(self.service))
        return agent

    def nodes(self):
        return [node.id for kind in sorted(NODE_TYPES) for node in self.graph.iter_type(kind)]

    def decision(self, title="Ship the widget?", **payload):
        return self.graph.put_node("Decision", {
            "title": title, "options": ["acknowledge", "dismiss"],
            approval_binding.BINDING_FIELD: approval_binding.issue("sha256:handoff"), **payload},
            {"creator": "fixture"})

    def call(self):
        return tool_interrupts.hold(self.graph, run_id="run-handoff", operation=OPERATION,
                                    arguments={"pull_request": 7})

    def raised(self):
        current = self.call()
        tool_interrupts.answer(self.graph, current["interrupt_id"], answer_id="approve",
                               choice="approve", actor="owner", digest=current["digest"])

        def perform(_arguments):
            raise RuntimeError("provider timed out")

        return tool_interrupts.execute(self.graph, current["interrupt_id"], perform)

    def answer(self, decision_id, actor):
        request = Request("POST", actor=actor, body={"choice": "acknowledge"})
        path = f"/api/agent/v1/decisions/{decision_id}/answer"
        self.assertTrue(server._dispatch_post_route(
            request, self.service, urlsplit(path), server._AUTH_AGENT))
        return request._post_ctx.result_status, request._post_ctx.result

    def test_empty_graph_says_nothing_is_waiting(self):
        value = self.summary()
        empty = {"items": [], "total": 0, "truncated": False}
        self.assertEqual(value["happened"], {"answers": empty, "tool_calls": empty})
        self.assertEqual(value["held"], {"decisions": empty, "tool_calls": empty})
        self.assertEqual(value["in_doubt"], {"tool_calls": empty})
        self.assertEqual(value["next_action"], {"kind": "none", "route": None, "summary": "Nothing is waiting."})

    def test_open_tool_calls_are_named_without_inventing_an_action(self):
        for status in ("held", "approved", "paused"):
            with self.subTest(status=status):
                current = self.call()
                for choice in ([] if status == "held" else ["approve"] if status == "approved" else ["approve", "pause"]):
                    tool_interrupts.answer(self.graph, current["interrupt_id"], answer_id=choice,
                                           choice=choice, actor="owner", digest=current["digest"])
                value = self.summary()
                self.assertEqual([row["status"] for row in value["held"]["tool_calls"]["items"]], [status])
                self.assertEqual((value["next_action"]["kind"], value["next_action"]["route"]), ("none", None))
                self.assertIn("Open tool calls remain", value["next_action"]["summary"])
                self.assertIn("held.tool_calls", value["next_action"]["summary"])
                tool_interrupts.answer(self.graph, current["interrupt_id"], answer_id="cancel",
                                       choice="cancel", actor="owner")
                self.assertEqual(self.summary()["next_action"]["summary"], "Nothing is waiting.")

    def test_open_decision_is_held_and_raised_call_is_in_doubt_and_named_next(self):
        decision = self.decision()
        doubted = self.raised()
        self.assertEqual(doubted["status"], "in_doubt")
        value = self.summary()
        [held] = value["held"]["decisions"]["items"]
        self.assertEqual(held["decision_id"], decision.id)
        self.assertEqual(held["title"], "Ship the widget?")
        self.assertEqual(held["expires_at"], decision.payload[approval_binding.BINDING_FIELD]["expires_at"])
        self.assertEqual(held["answer_route"], {
            "method": "POST", "agent": f"/api/agent/v1/decisions/{decision.id}/answer",
            "browser": f"/api/v1/decisions/{decision.id}/answer"})
        self.assertEqual(value["in_doubt"]["tool_calls"]["items"], [{
            "interrupt_id": doubted["interrupt_id"], "operation": OPERATION, "run": "run-handoff",
            "status": "in_doubt", "error": "RuntimeError: provider timed out"}])
        self.assertEqual(value["held"]["tool_calls"]["total"], 0)
        action = value["next_action"]
        self.assertEqual((action["kind"], action["interrupt_id"], action["operation"]),
                         ("reconcile_tool_call", doubted["interrupt_id"], OPERATION))
        tool_interrupts.reconcile(self.graph, doubted["interrupt_id"], happened=True, observation={"pr": 7})
        value = self.summary()
        self.assertEqual(value["in_doubt"]["tool_calls"]["total"], 0)
        [settled] = value["happened"]["tool_calls"]["items"]
        self.assertEqual((settled["interrupt_id"], settled["status"]), (doubted["interrupt_id"], "executed"))
        self.assertEqual(value["next_action"], {
            "kind": "answer_decision", "decision_id": decision.id, "title": "Ship the widget?",
            "route": held["answer_route"], "summary": "Answer the oldest held Decision: Ship the widget?."})

    def test_next_action_prefers_the_oldest_held_decision_and_lists_open_calls(self):
        oldest, newer = self.decision("First"), self.decision("Second")
        current = self.call()
        value = self.summary()
        self.assertEqual([row["decision_id"] for row in value["held"]["decisions"]["items"]],
                         [oldest.id, newer.id])
        self.assertEqual(value["next_action"]["decision_id"], oldest.id)
        [call] = value["held"]["tool_calls"]["items"]
        self.assertEqual((call["interrupt_id"], call["status"], call["digest"]),
                         (current["interrupt_id"], "held", current["digest"]))
        self.assertEqual(call["answer_route"]["agent"],
                         f"/api/agent/v1/tool-interrupts/{current['interrupt_id']}/answer")

    def test_second_agent_session_answers_the_held_decision_and_summary_shows_it(self):
        decision = self.decision()
        self.assertEqual(self.summary()["next_action"]["decision_id"], decision.id)
        status, result = self.answer(decision.id, "operator-b")
        self.assertEqual((status, result), (200, {"decision_id": decision.id, "choice": "acknowledge"}))
        value = self.summary()
        self.assertEqual(value["held"]["decisions"]["total"], 0)
        [answered] = value["happened"]["answers"]["items"]
        answer = next(node for node in self.graph.iter_type("Answer"))
        self.assertEqual(answered, {
            "decision_id": decision.id, "title": "Ship the widget?", "choice": "acknowledge",
            "approver": "operator-b", "channel": "native", "at": answer.created_at})
        self.assertEqual(value["next_action"]["kind"], "none")

    def test_second_operator_takes_over_with_a_held_decision_and_in_doubt_call(self):
        decision = self.decision()
        doubted = self.raised()
        before = self.summary()
        self.assertEqual(before["held"]["decisions"]["total"], 1)
        [held] = before["held"]["decisions"]["items"]
        self.assertEqual((held["decision_id"], held["title"]), (decision.id, "Ship the widget?"))
        self.assertEqual(held["answer_route"], {
            "method": "POST", "agent": f"/api/agent/v1/decisions/{decision.id}/answer",
            "browser": f"/api/v1/decisions/{decision.id}/answer"})
        self.assertEqual(before["held"]["tool_calls"]["total"], 0)
        self.assertEqual(before["in_doubt"]["tool_calls"], {
            "items": [{"interrupt_id": doubted["interrupt_id"], "operation": OPERATION,
                       "run": "run-handoff", "status": "in_doubt",
                       "error": "RuntimeError: provider timed out"}],
            "total": 1, "truncated": False})
        self.assertEqual((before["next_action"]["kind"], before["next_action"]["interrupt_id"]),
                         ("reconcile_tool_call", doubted["interrupt_id"]))

        request = Request(held["answer_route"]["method"], actor="operator-b",
                          body={"choice": "acknowledge"})
        self.assertTrue(server._dispatch_post_route(
            request, self.service, urlsplit(held["answer_route"]["agent"]), server._AUTH_AGENT))
        self.assertEqual(request._post_ctx.result_status, 200)
        self.assertEqual(request._post_ctx.result,
                         {"decision_id": decision.id, "choice": "acknowledge"})

        after = self.summary()
        self.assertEqual(after["held"]["decisions"], {"items": [], "total": 0, "truncated": False})
        self.assertEqual(after["happened"]["answers"]["total"], 1)
        [answered] = after["happened"]["answers"]["items"]
        self.assertEqual((answered["decision_id"], answered["choice"], answered["approver"]),
                         (decision.id, "acknowledge", "operator-b"))
        self.assertEqual(after["in_doubt"], before["in_doubt"])
        self.assertEqual(after["next_action"], before["next_action"])

    def test_each_list_caps_at_fifty_with_total_and_truncated(self):
        for index in range(51):
            self.decision(f"Held {index}")
            answered = self.decision(f"Answered {index}")
            self.graph.put_edge(self.graph.put_node(
                "Answer", {"choice": "dismiss", "approver": "owner"}, {"creator": "owner"}).id,
                answered.id, "answers")
            self.call()
            self.raised()
            rejected = self.call()
            tool_interrupts.answer(self.graph, rejected["interrupt_id"], answer_id="no",
                                   choice="reject", actor="owner")
        value = self.summary()
        lists = [value["happened"]["answers"], value["happened"]["tool_calls"], value["held"]["decisions"],
                 value["held"]["tool_calls"], value["in_doubt"]["tool_calls"]]
        for listed in lists:
            self.assertEqual((len(listed["items"]), listed["total"], listed["truncated"]), (50, 51, True))

    def test_answered_withdrawn_optionless_and_expired_rows_are_not_held(self):
        answered = self.decision()
        self.graph.put_edge(self.graph.put_node(
            "Answer", {"choice": "withdrawn", "approver": "agentos"}, {"creator": "agentos"}).id,
            answered.id, "answers")
        self.graph.put_node("Decision", {"title": "History"}, {"creator": "fixture"})
        self.decision(kind="ceiling_amendment")
        expired = tool_interrupts.hold(self.graph, run_id="run-handoff", operation=OPERATION,
                                       arguments={}, ttl_seconds=-1)
        value = self.summary()
        self.assertEqual(value["held"]["decisions"]["total"], 0)
        self.assertEqual(value["held"]["tool_calls"]["total"], 0)
        self.assertEqual([(row["interrupt_id"], row["status"]) for row in value["happened"]["tool_calls"]["items"]],
                         [(expired["interrupt_id"], "expired")])
        self.assertEqual(value["next_action"]["summary"], "Nothing is waiting.")
        self.assertEqual(value["happened"]["answers"]["items"][0]["choice"], "withdrawn")

    def test_routes_do_not_dispatch_under_the_other_auth_class(self):
        for path, auth in (("/api/agent/v1/handoff", server._AUTH_BROWSER),
                           ("/api/v1/handoff", server._AUTH_AGENT)):
            request = Request("GET")
            self.assertFalse(server._dispatch_get_route(request, self.service, urlsplit(path), auth))
            request._send_json.assert_not_called()
