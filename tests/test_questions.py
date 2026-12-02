"""Every open owner question is one bounded, ordered list.

GET /api/v1/questions and GET /api/agent/v1/questions serve Decision cards
(kind ``choice``) and planning conversations waiting on a planner question
batch (kind ``text``) together: BLOCKED, then NEEDS-YOU, then FYI, oldest
first within a tier, at most 50 items with the full total and a truncated
flag. Exercised over a real graph and service, dispatched without sockets.

Every item also says whether its viewer may answer it, and that verdict is
checked against what the viewer's own answer route does with the card.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, patch
from urllib.parse import urlsplit

from agentos import attention, questions, server
from agentos.brain_trust import GOAL_RATIFICATION_KIND, OWNER_ONLY_DECISION_KINDS
from agentos.principals import FULL_SCOPE, READ_ONLY_SCOPE, Principal
from agentos.progress_activity import ActivityTailer
from agentos.decision_packet import (
    DECISION_NOTE_MAX_CHARS, _DEDICATED_ANSWER_CHOICES, _DEDICATED_ANSWER_KINDS,
)
from agentos.service import ServiceError
from agentos.storage.conversations import ConversationStore
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROUTES = (("/api/v1/questions", server._AUTH_BROWSER),
          ("/api/agent/v1/questions", server._AUTH_AGENT))
ITEM_FIELDS = {"id", "kind", "tier", "title", "why_now", "blocks", "options",
               "suggested", "consequence_if_ignored", "created_at",
               "can_answer", "can_answer_reason", "answer_at"}
CHANNEL_REFUSALS = {"decision.owner_channel_required", "decision.browser_only"}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def principal(*, scope=FULL_SCOPE, owner=False) -> Principal:
    return Principal(principal_id="device", scope=scope, expires_at=None,
                     created_at="2026-11-07T00:00:00Z",
                     rotated_at="2026-11-07T00:00:00Z", revoked_at=None, owner=owner)


# The viewers whose answer routes differ: (route auth, browser owner mark
# or the Agent API principal).
VIEWERS = {
    "owner browser": (server._AUTH_BROWSER, True),
    "owner-marked device token": (server._AUTH_AGENT, principal(owner=True)),
    "unmarked full-scope token": (server._AUTH_AGENT, principal()),
    "the Brain's browser identity": (server._AUTH_BROWSER, False),
}
# One viewer per answer route, both allowed to answer an ordinary card.
NOTE_VIEWERS = ("owner browser", "unmarked full-scope token")


class AnswerRequest(SimpleNamespace):
    """A recorded answer wakes the Brain; there is none to wake here."""
    route_deps = SimpleNamespace(brain_runtime=None)


class QuestionsTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # Each write gets its own strictly later timestamp so "oldest first"
        # is decided by created_at, never by insertion accident.
        ticks = itertools.count(1)

        def now() -> str:
            tick = next(ticks)
            return f"2026-11-07T10:{tick // 60:02d}:{tick % 60:02d}.000Z"

        self.enterContext(patch("agentos.storage.graph.utc_now", side_effect=now))
        self.service = self.make_service()
        self.conversations = ConversationStore(self.database)

    # -- fixtures ------------------------------------------------------------
    def decision(self, title: str, **payload):
        body = {"title": title, "question": f"{title}?",
                "why_now": f"{title} is waiting.",
                "options": ["approve", "discard"],
                "consequence_if_ignored": f"{title} stays parked.", **payload}
        return self.graph.put_node("Decision", body, {"creator": "test"})

    def answer(self, decision, choice: str) -> None:
        answer = self.graph.put_node("Answer", {"choice": choice}, {"creator": "test"})
        self.graph.put_edge(answer.id, decision.id, "answers")

    def idea(self, text: str):
        return self.graph.put_node("Idea", {
            "text": text, "repository_root": "/repos/widget", "status": "planning",
        }, {"creator": "test"})

    def conversation(self, idea, *, turns, interview=None, mission_id=None):
        payload = {"turns": turns, "engine": "stub",
                   "work_binding": {"revision_id": idea.id}}
        if interview is not None:
            payload["planning_interview"] = interview
        node = self.graph.put_node("Conversation", payload, {"creator": "test"})
        if mission_id is not None:
            # The native binding records only a Mission the conversation proposed.
            self.graph.put_edge(node.id, mission_id, "proposes")
        self.conversations.bind(self.scope, self.project, node.id, mission_id,
                                expected_version=-1, key=f"bind:{node.id}")
        return node

    def waiting_conversation(self, idea, batch="1. Which database?"):
        return self.conversation(idea, turns=[
            {"role": "owner", "text": idea.payload["text"]},
            {"role": "oracle", "kind": "message", "text": batch},
        ], interview={"question_batch": batch, "owner_answer": None})

    def get(self, path: str, auth: str, viewer=None) -> dict:
        captured = []
        request = SimpleNamespace(
            command="GET", headers={},
            _agent_principal=viewer if auth == server._AUTH_AGENT else None,
            _send_json=lambda payload, status=200: captured.append((status, payload)))
        if auth == server._AUTH_BROWSER and viewer is not None:
            request._native_browser_owner = viewer
        handled = server._dispatch_get_route(request, self.service, urlsplit(path), auth)
        self.assertTrue(handled, path)
        status, payload = captured[0]
        self.assertEqual(status, 200)
        json.dumps(payload)
        return payload

    def both_routes(self):
        for path, auth in ROUTES:
            with self.subTest(path=path):
                yield self.get(path, auth, principal())

    def listed(self, viewer: str) -> dict:
        auth, mark = VIEWERS[viewer]
        path = dict((auth, path) for path, auth in ROUTES)[auth]
        return {item["id"]: item for item in self.get(path, auth, mark)["questions"]}

    def post(self, viewer: str, decision_id: str, body: dict) -> tuple:
        """``(status, response payload)`` from the viewer's answer route."""
        auth, mark = VIEWERS[viewer]
        agent = auth == server._AUTH_AGENT
        path = (f"/api/agent/v1/decisions/{decision_id}/answer" if agent
                else f"/api/v1/decisions/{decision_id}/answer")
        ctx = SimpleNamespace(body=body, actor="device",
                              principal=mark if agent else None, bearer_actor=None,
                              result=None, result_status=200)
        sent = []
        request = AnswerRequest(
            command="POST", path=path, _post_ctx=ctx, _native_browser_actor="brian",
            _send_json=lambda payload, status=200: sent.append((status, payload)))
        if not agent:
            request._native_browser_owner = mark
        try:
            handled = server._dispatch_post_route(request, self.service, urlsplit(path), auth)
        except ServiceError as exc:
            return 409, {"error": exc.code}
        self.assertTrue(handled, path)
        return (ctx.result_status, ctx.result) if agent else sent[0]

    def post_answer(self, viewer: str, decision_id: str, choice: str) -> tuple:
        """``(status, refusal code or None)`` from the viewer's answer route."""
        status, payload = self.post(viewer, decision_id, {"choice": choice})
        return status, (payload or {}).get("error")

    def answers(self, decision) -> int:
        return len(self.graph.neighbors(decision.id, edge_type="answers", direction="in"))

    # -- raised owner questions ----------------------------------------------
    def question_body(self, *, count=2, suggested=None, blocks=None):
        if blocks is None:
            blocks = {"idea_id": self.idea("Choose widget storage").id}
        return {"title": "Which storage?", "context": "The export needs durable storage.",
                "blocks": blocks,
                "options": [{"label": f"Storage {index}",
                             "effect": f"Use storage {index} to retain all exported widgets.",
                             "suggested": index == suggested}
                            for index in range(1, count + 1)]}

    def raise_via_api(self, body):
        path = "/api/agent/v1/questions"
        ctx = SimpleNamespace(body=body, actor="operator-brain", result=None, result_status=200)
        request = SimpleNamespace(command="POST", _post_ctx=ctx)
        self.assertTrue(server._dispatch_post_route(
            request, self.service, urlsplit(path), server._AUTH_AGENT))
        return ctx.result_status, ctx.result

    def test_raise_lists_labels_effects_suggestion_and_named_blocks_on_both_routes(self):
        origin = self.idea("Original build idea")
        named = self.idea("Choose widget storage")
        mission = self.graph.put_node("Mission", {
            "goal": "Export widgets", "repository": {"root": "/repos/widget"},
            "work_binding": {"work_id": origin.id},
        }, {"creator": "test"})
        for count, suggestion in ((2, None), (3, 2), (4, 4)):
            with self.subTest(count=count, suggestion=suggestion):
                body = self.question_body(count=count, suggested=suggestion,
                                          blocks={"mission_id": mission.id, "idea_id": named.id})
                with patch.object(self.service, "notifier") as notifier:
                    status, result = self.raise_via_api(body)
                    self.assertEqual(status, 201)
                    node = self.graph.require(result["decision_id"])
                    notifier.notify.assert_called_once_with(node)
                ids = [f"option_{index}" for index in range(1, count + 1)]
                self.assertEqual(result["options"], ids)
                self.assertEqual(node.payload["kind"], "owner_question")
                self.assertEqual(node.payload["idea_id"], named.id)
                self.assertEqual(node.payload["question"], body["context"])
                self.assertEqual(node.provenance["creator"], "operator-brain")
                self.assertEqual({target.id for _, target in self.graph.neighbors(
                    node.id, edge_type="decides")}, {mission.id, named.id})
                for payload in self.both_routes():
                    item = next(row for row in payload["questions"] if row["id"] == node.id)
                    self.assertEqual(item["kind"], "choice")
                    self.assertEqual(item["tier"], "NEEDS-YOU")
                    self.assertEqual(item["title"], body["title"])
                    self.assertEqual(item["question"], body["context"])
                    self.assertEqual(item["suggested"], f"option_{suggestion}" if suggestion else None)
                    self.assertEqual(item["options"], [
                        {"id": key, "label": option["label"], "effect": option["effect"]}
                        for key, option in zip(ids, body["options"])])
                    refs = {ref["id"]: ref for ref in item["blocks"]}
                    self.assertEqual(set(refs), {mission.id, "widget", named.id})
                    self.assertEqual(refs[mission.id]["type"], "Build")
                    self.assertEqual(refs[named.id]["type"], "Idea")

    def test_raise_can_block_only_an_idea_or_only_a_build(self):
        idea = self.idea("Choose widget storage")
        mission = self.graph.put_node("Mission", {"goal": "Export widgets"}, {"creator": "test"})
        for blocks, expected in (({"idea_id": idea.id}, {idea.id}),
                                 ({"mission_id": mission.id}, {mission.id})):
            with self.subTest(blocks=blocks):
                status, result = self.raise_via_api(self.question_body(blocks=blocks))
                self.assertEqual(status, 201)
                for payload in self.both_routes():
                    item = next(row for row in payload["questions"] if row["id"] == result["decision_id"])
                    self.assertEqual({ref["id"] for ref in item["blocks"]}, expected)

    def test_raised_question_answer_note_read_back_and_answer_refusals(self):
        _, result = self.raise_via_api(self.question_body())
        identity = result["decision_id"]
        detail_path = f"/api/agent/v1/decisions/{identity}"
        before = self.get(detail_path, server._AUTH_AGENT, principal())
        self.assertTrue(before["open"])
        self.assertEqual(before["options"], result["options"])
        node = self.graph.require(identity)
        self.assertEqual(self.post_answer("unmarked full-scope token", identity, "option_4"),
                         (409, "decision.choice_invalid"))
        self.assertEqual(self.answers(node), 0)
        note = "Use the existing storage so exports stay together."
        status, answered = self.post("unmarked full-scope token", identity,
                                     {"choice": "option_2", "note": note})
        self.assertEqual(status, 200)
        self.assertEqual(answered["choice"], "option_2")
        self.assertEqual(self.answers(node), 1)
        answer = self.graph.neighbors(identity, edge_type="answers", direction="in")[0][1]
        self.assertEqual(answer.payload["choice"], "option_2")
        self.assertEqual(answer.payload["note"], note)
        detail = self.get(detail_path, server._AUTH_AGENT, principal())
        self.assertFalse(detail["open"])
        self.assertEqual(detail["settlement"]["choice"], "option_2")
        self.assertEqual(detail["settlement"]["note"], note)
        self.assertEqual(self.post_answer("unmarked full-scope token", identity, "option_1"),
                         (409, "decision.already_answered"))
        self.assertEqual(self.answers(node), 1)
        for payload in self.both_routes():
            self.assertNotIn(identity, {row["id"] for row in payload["questions"]})

    def test_invalid_raise_bodies_write_nothing_and_do_not_notify(self):
        valid = self.question_body()
        wrong_type = self.graph.put_node("Event", {}, {"creator": "test"})
        invalid = [None, [], "question", {},
                   *({**valid, key: value} for key in ("title", "context")
                     for value in (None, "", "  ", 7, [])),
                   *({**valid, "options": value} for value in (
                       None, {}, [], valid["options"][:1], valid["options"] * 3,
                       [None, None], [{"label": "One"}, {"effect": "Two"}],
                       [{**option, "suggested": True} for option in valid["options"]],
                       [{**option, "suggested": "yes"} for option in valid["options"]],
                       [{**option, "effect": " "} for option in valid["options"]])),
                   *({**valid, "blocks": value} for value in (
                       None, [], {}, {"mission_id": "missing"}, {"idea_id": "missing"},
                       {"mission_id": wrong_type.id}, {"idea_id": wrong_type.id},
                       {"mission_id": valid["blocks"]["idea_id"]}, {"idea_id": []},
                       {"idea_id": valid["blocks"]["idea_id"], "mission_id": "missing"},
                       {"build": "missing"}))]
        for body in invalid:
            with self.subTest(body=body), patch.object(self.service, "notifier") as notifier, \
                    patch.object(self.graph, "put_node", side_effect=AssertionError("invalid raise wrote a node")), \
                    patch.object(self.graph, "put_edge", side_effect=AssertionError("invalid raise wrote an edge")):
                status, result = self.raise_via_api(body)
                self.assertEqual(status, 400)
                self.assertEqual(result["error"], "owner_question.invalid")
                notifier.notify.assert_not_called()
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

    # -- bound ---------------------------------------------------------------
    def test_routes_are_registered_for_browser_and_agent(self):
        registered = {(pattern, auth) for method, pattern, _handler, auth
                      in server._GET_ROUTES if method == "GET"}
        for route in ROUTES:
            self.assertIn(route, registered)

    def test_sixty_open_questions_return_fifty_with_total_and_truncated(self):
        for index in range(57):
            self.decision(f"Decision {index}")
        for index in range(3):
            self.waiting_conversation(self.idea(f"Idea {index}"))
        for payload in self.both_routes():
            self.assertEqual(set(payload), {"questions", "total", "truncated"})
            self.assertEqual(len(payload["questions"]), 50)
            self.assertEqual(payload["total"], 60)
            self.assertIs(payload["truncated"], True)

    def test_three_open_questions_are_all_returned_untruncated(self):
        self.decision("First")
        self.decision("Second")
        self.waiting_conversation(self.idea("Third"))
        for payload in self.both_routes():
            self.assertEqual(len(payload["questions"]), 3)
            self.assertEqual(payload["total"], 3)
            self.assertIs(payload["truncated"], False)

    # -- shape ---------------------------------------------------------------
    def test_both_kinds_carry_every_card_field(self):
        idea = self.idea("Add a widget export")
        mission = self.graph.put_node("Mission", {
            "goal": "Export widgets as CSV",
            "repository": {"root": "/repos/widget", "slug": "widget"},
            "work_binding": {"work_id": idea.id},
        }, {"creator": "test"})
        card = self.decision(
            "Resume the build?", kind="pipeline_recovery",
            options=["resume", "defer"], default="resume",
            option_labels={"resume": "Resume now"},
            option_effects={"defer": "Leaves the build paused."})
        self.graph.put_edge(card.id, mission.id, "decides")
        planning_idea = self.idea("Plan a reporting page")
        waiting = self.waiting_conversation(planning_idea, "1. Which charts?")

        for payload in self.both_routes():
            items = {item["id"]: item for item in payload["questions"]}
            self.assertEqual(set(items), {card.id, waiting.id})
            for item in items.values():
                self.assertLessEqual(ITEM_FIELDS, set(item))
                for option in item["options"]:
                    self.assertEqual(set(option), {"id", "label", "effect"})

            choice = items[card.id]
            self.assertEqual(choice["kind"], "choice")
            self.assertEqual(choice["tier"], "BLOCKED")
            self.assertEqual(choice["title"], "Resume the build?")
            self.assertEqual(choice["why_now"], "Resume the build? is waiting.")
            self.assertEqual(choice["suggested"], "resume")
            self.assertEqual(choice["consequence_if_ignored"],
                             "Resume the build? stays parked.")
            self.assertEqual(choice["created_at"], card.created_at)
            self.assertEqual([option["id"] for option in choice["options"]],
                             ["resume", "defer"])
            self.assertEqual(choice["options"][0]["label"], "Resume now")
            self.assertEqual(choice["options"][1]["label"], "defer")
            self.assertEqual(choice["options"][1]["effect"], "Leaves the build paused.")
            self.assertTrue(choice["options"][0]["effect"])
            self.assertEqual(
                [(ref["type"], ref["id"]) for ref in choice["blocks"]],
                [("Build", mission.id), ("project", "widget"), ("Idea", idea.id)])

            text = items[waiting.id]
            self.assertEqual(text["kind"], "text")
            self.assertEqual(text["tier"], "NEEDS-YOU")
            self.assertEqual(text["title"], "Plan a reporting page")
            self.assertEqual(text["question"], "1. Which charts?")
            self.assertTrue(text["why_now"])
            self.assertTrue(text["consequence_if_ignored"])
            self.assertEqual(text["options"], [])
            self.assertIsNone(text["suggested"])
            self.assertEqual(text["created_at"], waiting.created_at)
            self.assertEqual(
                [(ref["type"], ref["id"]) for ref in text["blocks"]],
                [("project", "widget"), ("Idea", planning_idea.id)])

    # -- order ---------------------------------------------------------------
    def test_tiers_then_oldest_first_with_the_attention_tier(self):
        fyi_old = self.decision("Routine old", kind="queue_groom_retirement")
        needs_old = self.decision("Needs old")
        blocked_old = self.decision("Blocked old", kind="deploy_gate_red",
                                    options=["acknowledge"])
        waiting = self.waiting_conversation(self.idea("Planning middle"))
        fyi_new = self.decision("Routine new", kind="queue_groom_retirement")
        blocked_new = self.decision("Blocked new", kind="worker_heartbeat_stale",
                                    options=["acknowledge"])
        needs_new = self.decision("Needs new")

        expected = [blocked_old.id, blocked_new.id, needs_old.id, waiting.id,
                    needs_new.id, fyi_old.id, fyi_new.id]
        for payload in self.both_routes():
            items = payload["questions"]
            self.assertEqual([item["id"] for item in items], expected)
            self.assertEqual([item["tier"] for item in items],
                             ["BLOCKED"] * 2 + ["NEEDS-YOU"] * 3 + ["FYI"] * 2)
            for item in items:
                if item["kind"] == "choice":
                    self.assertEqual(item["tier"], attention.notification_tier_for_decision(
                        self.graph.require(item["id"])))

    # -- absence -------------------------------------------------------------
    def test_answered_withdrawn_and_proposed_questions_are_absent(self):
        kept = self.decision("Still open")
        answered = self.decision("Answered")
        self.answer(answered, "approve")
        withdrawn = self.decision("Withdrawn")
        self.answer(withdrawn, "withdrawn")
        waiting = self.waiting_conversation(self.idea("Waiting"))
        mission = self.graph.put_node("Mission", {"goal": "Proposed"}, {"creator": "test"})
        proposed_idea = self.idea("Proposed")
        proposed = self.conversation(proposed_idea, turns=[
            {"role": "owner", "text": "Proposed"},
            {"role": "oracle", "kind": "message", "text": "1. Scope?"},
        ], interview={"question_batch": "1. Scope?", "owner_answer": None},
            mission_id=mission.id)
        retired_idea = self.idea("Retired")
        retired = self.waiting_conversation(retired_idea)
        retirement = self.graph.put_node("Idea", {
            "text": "Retired", "repository_root": "/repos/widget", "status": "retired",
        }, {"creator": "test"})
        self.graph.put_edge(retirement.id, retired_idea.id, "supersedes")
        replied = self.conversation(self.idea("Owner replied"), turns=[
            {"role": "owner", "text": "Owner replied"},
            {"role": "oracle", "kind": "message", "text": "1. Scope?"},
            {"role": "owner", "text": "Just the export."},
        ], interview={"question_batch": "1. Scope?", "owner_answer": "Just the export."})

        for payload in self.both_routes():
            ids = [item["id"] for item in payload["questions"]]
            self.assertEqual(sorted(ids), sorted([kept.id, waiting.id]))
            for absent in (answered, withdrawn, proposed, replied, retired):
                self.assertNotIn(absent.id, ids)
            self.assertEqual(payload["total"], 2)


    # -- may this viewer answer ----------------------------------------------
    def cards(self) -> dict:
        """One open card of every kind whose answer routes differ."""
        mission = self.graph.put_node("Mission", {"goal": "Ship the export"},
                                      {"creator": "test"})
        build = self.decision("Resume the build?", kind="pipeline_recovery",
                              mission_id=mission.id)
        self.graph.put_edge(build.id, mission.id, "decides")
        cards = {"ordinary Build card": build}
        for kind in sorted(OWNER_ONLY_DECISION_KINDS):
            cards[kind] = self.decision(f"Owner card {kind}", kind=kind)
        return cards

    def test_each_viewer_may_answer_exactly_what_its_answer_route_accepts(self):
        cards = self.cards()
        waiting = self.waiting_conversation(self.idea("Plan a report"))
        self.assertIn(GOAL_RATIFICATION_KIND, cards)
        for viewer in VIEWERS:
            items = self.listed(viewer)
            self.assertTrue(items[waiting.id]["can_answer"], viewer)
            for name, card in cards.items():
                with self.subTest(viewer=viewer, card=name):
                    item = items[card.id]
                    # A choice no card offers: past every channel check the
                    # service refuses it before recording, so nothing is answered.
                    status, code = self.post_answer(viewer, card.id, "not-an-option")
                    self.assertEqual(self.answers(card), 0)
                    self.assertIs(item["can_answer"], code not in CHANNEL_REFUSALS,
                                  (status, code))
                    if item["can_answer"]:
                        self.assertEqual(code, "decision.choice_invalid")
                        self.assertIsNone(item["can_answer_reason"])
                        self.assertIsNone(item["answer_at"])
                    else:
                        self.assertTrue(item["can_answer_reason"])
                        self.assertTrue(item["answer_at"])
                        self.assertEqual(
                            questions.answer_refusal(card.payload["kind"],
                                                     *self.viewer_channel(viewer))["code"],
                            code)

        verdicts = {viewer: {name: self.listed(viewer)[card.id]["can_answer"]
                             for name, card in cards.items()} for viewer in VIEWERS}
        owner_only = sorted(OWNER_ONLY_DECISION_KINDS - {GOAL_RATIFICATION_KIND})
        self.assertTrue(all(verdicts["owner browser"].values()))
        self.assertEqual(verdicts["owner-marked device token"], {
            "ordinary Build card": True, GOAL_RATIFICATION_KIND: False,
            **{kind: True for kind in owner_only}})
        for viewer in ("unmarked full-scope token", "the Brain's browser identity"):
            self.assertEqual(verdicts[viewer], {
                "ordinary Build card": True, GOAL_RATIFICATION_KIND: False,
                **{kind: False for kind in owner_only}}, viewer)

    def viewer_channel(self, viewer: str) -> tuple:
        auth, mark = VIEWERS[viewer]
        if auth == server._AUTH_AGENT:
            return ("native" if mark.owner else None), True
        return ("browser" if mark else None), True

    def test_refused_answers_with_a_real_choice_record_nothing(self):
        cards = self.cards()
        for viewer, name, code in (
                ("unmarked full-scope token", "operator_brain.authorization",
                 "decision.owner_channel_required"),
                ("the Brain's browser identity", GOAL_RATIFICATION_KIND,
                 "decision.owner_channel_required"),
                ("owner-marked device token", GOAL_RATIFICATION_KIND,
                 "decision.browser_only")):
            with self.subTest(viewer=viewer, card=name):
                card = cards[name]
                self.assertEqual(self.post_answer(viewer, card.id, "approve")[1], code)
                self.assertEqual(self.answers(card), 0)
                self.assertFalse(self.listed(viewer)[card.id]["can_answer"])

    def test_owner_device_answering_goal_ratification_gets_403_browser_only(self):
        card = self.decision("Ratify the goal?", kind=GOAL_RATIFICATION_KIND,
                             options=["ratify", "reject"])
        status, code = self.post_answer("owner-marked device token", card.id, "ratify")
        self.assertEqual((status, code), (403, "decision.browser_only"))
        self.assertEqual(self.answers(card), 0)
        item = self.listed("owner-marked device token")[card.id]
        self.assertIs(item["can_answer"], False)
        self.assertEqual(item["answer_at"], questions.ANSWER_AT_BROWSER)
        self.assertIn("browser", item["can_answer_reason"])

    def test_a_read_only_token_may_answer_nothing(self):
        self.cards()
        self.waiting_conversation(self.idea("Plan a report"))
        payload = self.get("/api/agent/v1/questions", server._AUTH_AGENT,
                           principal(scope=READ_ONLY_SCOPE, owner=True))
        self.assertEqual(len(payload["questions"]), len(OWNER_ONLY_DECISION_KINDS) + 2)
        for item in payload["questions"]:
            self.assertIs(item["can_answer"], False)
            self.assertTrue(item["can_answer_reason"])
            self.assertTrue(item["answer_at"])

    def test_every_item_on_both_routes_carries_a_boolean_can_answer(self):
        self.cards()
        self.waiting_conversation(self.idea("Plan a report"))
        for viewer in VIEWERS:
            for item in self.listed(viewer).values():
                self.assertIsInstance(item["can_answer"], bool)
                self.assertNotIn("decision_kind", item)

    # -- an answer's optional note -------------------------------------------
    def stored_answer(self, decision):
        (_, answer), = self.graph.neighbors(decision.id, edge_type="answers", direction="in")
        return answer

    def settled(self, decision) -> dict:
        detail = self.get(f"/api/v1/decisions/{decision.id}", server._AUTH_BROWSER, True)
        self.assertIs(detail["open"], False)
        return detail["settlement"]

    def activity_text(self, answer) -> str:
        tailer = ActivityTailer(self.graph, self.root / "activity")
        self.addCleanup(tailer.close)
        tailer.tick()
        with sqlite3.connect(self.root / "activity" / "progress" / "activity.sqlite3") as conn:
            (text,), = conn.execute("SELECT text FROM activity WHERE id=?", (answer.id,))
        return text

    def assert_refused_and_still_open(self, card, viewer, body, code):
        self.assertEqual(self.post(viewer, card.id, body), (400, {"error": code, "detail": ANY}))
        self.assertEqual(self.answers(card), 0)
        self.assertIn(card.id, self.listed("unmarked full-scope token"))

    def test_both_routes_store_return_and_show_a_note(self):
        for viewer in NOTE_VIEWERS:
            with self.subTest(viewer=viewer):
                card = self.decision(f"Ship it from {viewer}")
                note = f"Hold the release notes until Friday ({viewer})."
                self.assertEqual(self.post(viewer, card.id, {"choice": "discard", "note": note}),
                                 (200, {"decision_id": card.id, "choice": "discard"}))
                answer = self.stored_answer(card)
                self.assertEqual(answer.payload["note"], note)
                self.assertEqual(self.settled(card)["note"], note)
                self.assertIn(f"Note: {note}", self.activity_text(answer))
                self.assertNotIn(card.id, self.listed("unmarked full-scope token"))

    def test_a_note_of_exactly_the_limit_is_stored(self):
        note = "n" * DECISION_NOTE_MAX_CHARS
        self.assertEqual(DECISION_NOTE_MAX_CHARS, 1000)
        for viewer in NOTE_VIEWERS:
            with self.subTest(viewer=viewer):
                card = self.decision(f"Longest note from {viewer}")
                status, _ = self.post(viewer, card.id, {"choice": "discard", "note": note})
                self.assertEqual(status, 200)
                self.assertEqual(self.stored_answer(card).payload["note"], note)
                self.assertEqual(self.settled(card)["note"], note)

    def test_a_long_or_non_string_note_is_refused_and_records_nothing(self):
        card = self.decision("Keep the card open")
        for viewer in NOTE_VIEWERS:
            for note in ("n" * (DECISION_NOTE_MAX_CHARS + 1), " " * (DECISION_NOTE_MAX_CHARS + 1),
                         42, True, ["a note"], {"text": "a note"}):
                with self.subTest(viewer=viewer, note=repr(note)[:20]):
                    self.assert_refused_and_still_open(
                        card, viewer, {"choice": "discard", "note": note}, "decision.note_invalid")

    def test_an_answer_without_a_note_is_unchanged(self):
        for viewer in NOTE_VIEWERS:
            for body in ({}, {"note": None}, {"note": "   "}):
                with self.subTest(viewer=viewer, body=body):
                    card = self.decision(f"No note {viewer} {sorted(body)}")
                    self.assertEqual(self.post(viewer, card.id, {"choice": "discard", **body}),
                                     (200, {"decision_id": card.id, "choice": "discard"}))
                    answer = self.stored_answer(card)
                    self.assertNotIn("note", answer.payload)
                    settlement = self.settled(card)
                    self.assertIn("note", settlement)
                    self.assertIsNone(settlement["note"])
                    self.assertEqual(set(settlement), {
                        "choice", "approver", "channel", "created_at", "note",
                        "mission_id", "mission_state", "delivery_label"})
                    self.assertNotIn("Note:", self.activity_text(answer))

    def test_a_note_on_approve_or_a_dedicated_answer_is_refused(self):
        build = self.cards()["ordinary Build card"]
        approve = self.decision("Approve the plan?")
        kinds = {kind: self.decision(f"Dedicated {kind}", kind=kind)
                 for kind in sorted(_DEDICATED_ANSWER_KINDS)}
        pairs = {(kind, choice): self.decision(f"Dedicated {kind} {choice}", kind=kind,
                                               options=[choice, "acknowledge"])
                 for kind, choice in sorted(_DEDICATED_ANSWER_CHOICES)}
        self.assertIn("pipeline_recovery", kinds)
        refused = [(build, "resume"), (approve, "approve"),
                   *((card, "discard") for card in kinds.values()),
                   *((card, choice) for (_, choice), card in pairs.items())]
        for viewer in ("owner browser", "owner-marked device token"):
            for card, choice in refused:
                with self.subTest(viewer=viewer, kind=card.payload.get("kind"), choice=choice):
                    self.assert_refused_and_still_open(
                        card, viewer, {"choice": choice, "note": "Please hold."},
                        "decision.note_unsupported")


if __name__ == "__main__":
    unittest.main()
