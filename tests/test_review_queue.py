"""Open decision cards ordered by consequence and unblock value.

The service cases run ``review_queue.order`` over the rows
``MissionService.open_decisions`` returns; the page cases run its
set-based reads and pin their cost per page. Every case runs on a
disposable PostgreSQL project. The review-load
cases read GET /api/v1/review-load through the route table and render its
section with node. The decision-group cases read GET /api/v1/decision-groups
and answer through POST /api/v1/decision-groups/answer. No model, git or
network.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import unittest
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlparse

from agentos import review_metrics, review_queue
from agentos.attention import decision_content_digest
from agentos.intent_trace import resolve_origin_idea
from agentos.storage.read_batch import batch
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph

CREATOR = {"creator": "fixture"}
ROOT = Path(__file__).resolve().parents[1]
WORK_JS = ROOT / "agentos" / "web" / "work.js"
REVIEW_LOAD_JS = ROOT / "agentos" / "web" / "work-review-load.js"
DECISION_GROUPS_JS = ROOT / "agentos" / "web" / "work-decision-groups.js"
NOW = 1_800_000_000
HOUR, DAY = 3600, 86400


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ServiceCase(NativeGraphCase):
    """A MissionService on a disposable PostgreSQL project; Missions through the workflow store."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.addCleanup(self.service.notifier.close)
        self.missions = 0

    def build(self, goal="ship the thing", **payload):
        """A Mission at SPEC_READY carrying ``payload``."""
        self.missions += 1
        return NativeCase.mission(self, f"mission-{self.missions:03d}", goal=goal, payload=payload)


def dependent_text(*entries):
    return "Follow-up work\n\nDependencies: " + ", ".join(entries)


class ReviewQueueOrderTest(ServiceCase):
    def mission(self, goal="ship the thing", **payload):
        return self.build(goal, engine="stub", repository={"root": "/repo"}, **payload)

    def card(self, mission=None, *, kind="review_question", risk=None, title="Question"):
        payload = {"kind": kind, "title": title, "options": ["yes", "no"]}
        if risk is not None:
            payload["evidence_pack"] = {"risk_tier": risk}
        decision = self.graph.put_node("Decision", payload, {"creator": "agentos"})
        if mission is not None:
            self.graph.put_edge(decision.id, mission.id, "decides")
        return decision

    def idea(self, text, status="queued"):
        return self.graph.put_node("Idea", {"text": text, "status": status,
                                            "repository_root": "/repo", "tags": []}, CREATOR)

    def ordered(self):
        return review_queue.order(self.service, self.service.open_decisions())

    def test_blocked_then_high_risk_with_dependents_then_newer_low_risk(self):
        origin = self.idea("The origin of the high-risk mission", status="planning")
        high_mission = self.mission(goal="risky", source_work_id=origin.id)
        high = self.card(high_mission, risk="high", title="older high risk")
        self.idea(dependent_text(high_mission.id))
        self.idea(dependent_text(origin.id))
        low = self.card(self.mission(goal="safe"), risk="low", title="newer low risk")
        blocked = self.card(kind="deploy_gate_red", title="deploy gate red")

        rows = self.ordered()

        self.assertEqual([row["decision_id"] for row in rows], [blocked.id, high.id, low.id])
        by_id = {row["decision_id"]: row for row in rows}
        self.assertEqual(
            {key: by_id[high.id][key] for key in ("consequence", "risk", "waiting_dependents")},
            {"consequence": "NEEDS-YOU", "risk": "high", "waiting_dependents": 2})
        self.assertEqual(
            {key: by_id[low.id][key] for key in ("consequence", "risk", "waiting_dependents")},
            {"consequence": "NEEDS-YOU", "risk": "low", "waiting_dependents": 0})
        # The tier comes from the Decision node: this card's row carries no kind.
        self.assertNotIn("kind", by_id[blocked.id])
        self.assertEqual((by_id[blocked.id]["consequence"], by_id[blocked.id]["risk"]),
                         ("BLOCKED", "unknown"))

    def test_every_row_is_ranked_and_repeat_calls_return_the_same_order(self):
        missions = [self.mission(goal=f"goal {number}") for number in range(4)]
        self.card(missions[0], risk="medium")
        self.card(missions[1], risk="HIGH")
        self.card(missions[2], kind="queue_groom_retirement")
        self.card(missions[3], kind="pipeline_recovery", risk="low")
        self.card(risk="sideways")
        self.idea(dependent_text(missions[0].id, missions[1].id))

        first = self.ordered()
        second = self.ordered()
        reversed_input = review_queue.order(self.service, list(reversed(self.service.open_decisions())))

        self.assertEqual(len(first), 5)
        for row in first:
            self.assertIn(row["consequence"], ("BLOCKED", "NEEDS-YOU", "FYI"))
            self.assertIn(row["risk"], ("high", "medium", "low", "unknown"))
            self.assertIsInstance(row["waiting_dependents"], int)
        self.assertEqual(first, second)
        self.assertEqual([row["decision_id"] for row in first],
                         [row["decision_id"] for row in reversed_input])
        self.assertEqual([(row["consequence"], row["risk"], row["waiting_dependents"]) for row in first], [
            ("BLOCKED", "low", 0), ("NEEDS-YOU", "high", 1), ("NEEDS-YOU", "medium", 1),
            ("NEEDS-YOU", "unknown", 0), ("FYI", "unknown", 0)])

    def test_dependents_then_age_then_decision_id_break_ties(self):
        older = self.card(self.mission(goal="older"), risk="medium")
        waited_on = self.mission(goal="waited on")
        newer = self.card(waited_on, risk="medium")
        newest = self.card(self.mission(goal="newest"), risk="medium")
        self.idea(dependent_text(waited_on.id))

        self.assertEqual([row["decision_id"] for row in self.ordered()], [newer.id, older.id, newest.id])

        rows = [{"decision_id": "b", "created_at": "2026-01-01T00:00:00Z"},
                {"decision_id": "a", "created_at": "2026-01-01T00:00:00Z"},
                {"decision_id": "c", "created_at": "2025-12-31T00:00:00Z"}]
        self.assertEqual([row["decision_id"] for row in review_queue.order(self.service, rows)], ["c", "a", "b"])

    def test_only_queued_unmet_dependency_heads_count(self):
        mission = self.mission()
        card = self.card(mission)
        self.idea(dependent_text(mission.id), status="retired")
        stale = self.idea(dependent_text(mission.id))
        head = self.idea("Revised without the dependency")
        self.graph.put_edge(head.id, stale.id, "supersedes")
        self.idea(f"Mentions {mission.id} but declares no Dependencies section")

        (row,) = self.ordered()
        self.assertEqual((row["decision_id"], row["waiting_dependents"]), (card.id, 0))
        self.idea(dependent_text(mission.id))
        (row,) = self.ordered()
        self.assertEqual(row["waiting_dependents"], 1)

    def test_the_browser_listing_is_ordered(self):
        from agentos.server import _get_browser_decisions
        low = self.card(self.mission(), risk="low")
        blocked = self.card(kind="worker_heartbeat_stale")
        sent = []
        _get_browser_decisions(SimpleNamespace(_send_json=sent.append), self.service, None, None)
        (rows,) = sent
        self.assertEqual([(row["decision_id"], row["consequence"], row["risk"], row["waiting_dependents"])
                          for row in rows], [(blocked.id, "BLOCKED", "unknown", 0), (low.id, "NEEDS-YOU", "low", 0)])

    def test_rows_are_copies(self):
        self.card(self.mission(), risk="low")
        rows = self.service.open_decisions()
        ranked = review_queue.order(self.service, rows)
        self.assertNotIn("consequence", rows[0])
        self.assertEqual(ranked[0]["waiting_dependents"], 0)


class ReviewCapacityTest(ServiceCase):
    """launch_blocker over open cards, admission.review_capacity and the Mission's review need."""

    def setUp(self):
        # Policy writes open the state root's graph: it resolves to this project.
        NativeGraphCase.setUp(self)
        from agentos import policy
        self.policy = policy
        self.configure_native_state(self.root / "state")
        policy.reset_store()
        self.addCleanup(policy.reset_store)
        self.service = self.make_service()
        self.addCleanup(self.service.notifier.close)
        self.missions = 0

    def mission(self):
        return self.build(engine="stub", repository={"root": "/repo", "slug": "owner/repo"})

    def cards(self, count, kind="review_question"):
        for _ in range(count):
            self.graph.put_node("Decision", {"kind": kind, "title": kind, "options": ["yes", "no"]},
                                {"creator": "agentos"})

    def capacity(self, value):
        self.policy.set_value("admission.review_capacity", value, "test")

    def test_off_by_default(self):
        entry = self.policy.REGISTRY["admission.review_capacity"]
        self.assertEqual((entry.type, entry.default, entry.bounds, entry.category),
                         ("int", 0, (0, 500), "admission"))
        self.assertEqual(self.policy.get_int("admission.review_capacity"), 0)
        mission = self.mission()
        self.cards(10)
        self.assertIsNone(review_queue.launch_blocker(self.service, mission.id))

    def test_holds_only_when_non_fyi_cards_exceed_capacity(self):
        self.capacity(2)
        mission = self.mission()
        self.cards(2)
        self.cards(5, kind="queue_groom_retirement")
        self.assertIsNone(review_queue.launch_blocker(self.service, mission.id))
        self.cards(1, kind="deploy_gate_red")
        self.assertEqual(review_queue.launch_blocker(self.service, mission.id),
                         "queued: review capacity full (3 open, capacity 2)")

    def test_an_automatic_merge_grant_launches_unless_high_assurance(self):
        self.capacity(2)
        mission = self.mission()
        self.cards(3)
        self.service.merge_grants.set(active=True, scope="owner repos", granted_by="owner",
                                      repos=["owner/repo"])
        self.assertEqual(self.policy.workflow_mode(), "guarded")
        self.assertIsNone(review_queue.launch_blocker(self.service, mission.id))
        self.policy.set_value("workflow.mode", "high_assurance", "test")
        self.assertEqual(review_queue.launch_blocker(self.service, mission.id),
                         "queued: review capacity full (3 open, capacity 2)")

    def test_a_mission_a_queued_idea_waits_on_launches(self):
        self.capacity(2)
        mission = self.mission()
        self.cards(3)
        self.assertIsNotNone(review_queue.launch_blocker(self.service, mission.id))
        self.graph.put_node("Idea", {"text": dependent_text(mission.id), "status": "queued",
                                     "repository_root": "/repo", "tags": []}, CREATOR)
        self.assertIsNone(review_queue.launch_blocker(self.service, mission.id))


class _GroupRequest:
    """A browser request through the route table: its body and what it sent."""

    route_deps = SimpleNamespace(ts_identity="brian", brain_runtime=None)

    def __init__(self, command, body=None):
        self.command, self._post_ctx, self.sent = command, SimpleNamespace(body=body or {}), []

    def _send_json(self, payload, status=200):
        self.sent.append((status, json.loads(json.dumps(payload))))


class DecisionGroupsTest(ServiceCase):
    """GET /api/v1/decision-groups and POST /api/v1/decision-groups/answer."""

    def mission(self, slug=None, origin=None):
        repository = {"root": "/repo", **({"slug": slug} if slug else {})}
        return self.build(engine="stub", repository=repository,
                          **({"source_work_id": origin.id} if origin else {}))

    def origin(self, program=None):
        return self.graph.put_node("Idea", {"text": "origin", "status": "planning", "repository_root": "/repo",
                                            "tags": [], **({"parent_project": program} if program else {})}, CREATOR)

    def card(self, mission=None, *, goal=None, kind="review_question", options=("yes", "no"), risk=None):
        payload = {"kind": kind, "title": kind, "options": list(options)}
        if goal:
            payload["goal_id"] = goal
        if risk:
            payload["evidence_pack"] = {"risk_tier": risk}
        decision = self.graph.put_node("Decision", payload, {"creator": "agentos"})
        if mission is not None:
            self.graph.put_edge(decision.id, mission.id, "decides")
        return decision

    def route(self, command, path, body=None, auth=None):
        from agentos import server
        request = _GroupRequest(command, body)
        dispatch = server._dispatch_get_route if command == "GET" else server._dispatch_post_route
        handled = dispatch(request, self.service, urlparse(path), auth or server._AUTH_BROWSER)
        return handled, request.sent

    def groups(self):
        from agentos import server
        handled, sent = self.route("GET", "/api/v1/decision-groups")
        self.assertTrue(handled)
        self.assertEqual(self.route("GET", "/api/v1/decision-groups", auth=server._AUTH_AGENT), (False, []))
        ((status, groups),) = sent
        self.assertEqual(status, 200)
        return groups

    def answer(self, group_id, answers):
        handled, sent = self.route("POST", "/api/v1/decision-groups/answer",
                                   {"group_id": group_id, "answers": answers})
        self.assertTrue(handled)
        (response,) = sent
        return response

    def answers_to(self, decision):
        return [node.payload["choice"] for _, node in
                self.graph.neighbors(decision.id, edge_type="answers", direction="in")]

    def test_each_open_decision_lands_in_one_group_by_program_then_goal_then_repository(self):
        program = self.origin().id
        # The Program wins over the card's goal and its Mission's repository.
        in_program = [self.card(self.mission("owner/a", self.origin(program)), goal="goal-1"),
                      self.card(self.mission("owner/b", self.origin(program)))]
        # The goal wins over the repository; an origin without a Program falls through.
        in_goal = [self.card(goal="goal-1"), self.card(self.mission("owner/a", self.origin()), goal="goal-1")]
        in_repository = [self.card(self.mission("owner/a", self.origin())), self.card(self.mission("owner/a"))]
        alone = [self.card(), self.card(self.mission())]

        groups = self.groups()

        by_group = {group["group_id"]: {member["decision_id"] for member in group["members"]}
                    for group in groups}
        self.assertEqual(by_group, {
            f"project:{program}": {card.id for card in in_program},
            "goal:goal-1": {card.id for card in in_goal},
            "repository:owner/a": {card.id for card in in_repository},
            **{f"decision:{card.id}": {card.id} for card in alone}})
        self.assertEqual({(group["kind"], group["key"]) for group in groups}, {
            ("project", program), ("goal", "goal-1"), ("repository", "owner/a"),
            *(("decision", card.id) for card in alone)})
        members = [member["decision_id"] for group in groups for member in group["members"]]
        self.assertEqual(sorted(members), sorted(row["decision_id"] for row in self.service.open_decisions()))
        self.assertEqual(len(members), len(set(members)))

    def test_members_keep_their_ordered_rows_and_a_blocked_group_lists_first(self):
        needs_you = self.mission("owner/x")
        first = [self.card(needs_you, risk="high"), self.card(needs_you, risk="medium")]
        blocked = self.mission("owner/y")
        later = [self.card(blocked, risk="low"), self.card(blocked, kind="deploy_gate_red")]

        groups = self.groups()

        self.assertEqual([(group["group_id"], group["consequence"]) for group in groups],
                         [("repository:owner/y", "BLOCKED"), ("repository:owner/x", "NEEDS-YOU")])
        self.assertEqual([[member["decision_id"] for member in group["members"]] for group in groups],
                         [[later[1].id, later[0].id], [first[0].id, first[1].id]])
        # Over one ordered page, every member is its row unchanged plus the digest.
        ordered = review_queue.order(self.service, self.service.open_decisions())
        members = [member for group in review_queue.groups(self.service, ordered) for member in group["members"]]
        self.assertEqual({member["decision_id"]: {key: value for key, value in member.items()
                                                  if key != "decision_digest"} for member in members},
                         {row["decision_id"]: row for row in ordered})
        for member in members:
            self.assertEqual(member["decision_digest"],
                             decision_content_digest(self.graph.require(member["decision_id"])))

    def test_a_group_answer_records_one_answer_per_member_with_its_own_choice(self):
        cards = [self.card(goal="goal-1", options=("yes", "no")),
                 self.card(goal="goal-1", options=("keep", "drop")),
                 self.card(self.mission("owner/a"), goal="goal-1", options=("ship", "hold"))]
        other = self.card(goal="goal-2")
        (group,) = [group for group in self.groups() if group["group_id"] == "goal:goal-1"]
        choices = {cards[0].id: "no", cards[1].id: "keep", cards[2].id: "ship"}

        status, response = self.answer("goal:goal-1", [
            {"decision_id": member["decision_id"], "choice": choices[member["decision_id"]],
             "decision_digest": member["decision_digest"]} for member in group["members"]])

        self.assertEqual(status, 200)
        self.assertEqual({item["decision_id"]: item["choice"] for item in response["answered"]}, choices)
        for card in cards:
            self.assertEqual(self.answers_to(card), [choices[card.id]])
        self.assertEqual(self.answers_to(other), [])
        self.assertEqual(len(list(self.graph.nodes_of_type("Answer"))), 3)
        self.assertEqual([group["group_id"] for group in self.groups()], ["goal:goal-2"])

    def test_any_refused_member_refuses_the_group_and_records_nothing(self):
        cards = [self.card(goal="goal-1"), self.card(goal="goal-1"), self.card(goal="goal-1")]
        outsider = self.card(goal="goal-2")
        digests = {member["decision_id"]: member["decision_digest"]
                   for group in self.groups() for member in group["members"]}

        def entry(card, choice="yes", digest=None):
            return {"decision_id": card.id, "choice": choice, "decision_digest": digest or digests[card.id]}

        valid = [entry(card) for card in cards]
        cases = {
            "stale_digest": ([entry(cards[0], digest="0" * 64), *valid[1:]], {cards[0].id: ["stale_digest"]}),
            "illegal_choice": ([valid[0], entry(cards[1], "maybe"), valid[2]], {cards[1].id: ["illegal_choice"]}),
            "duplicate": ([*valid, valid[2]], {cards[2].id: ["duplicate"]}),
            "non_member": ([*valid, entry(outsider)], {outsider.id: ["not_a_member"]}),
            "unanswered": (valid[:2], {cards[2].id: ["unanswered"]}),
            "every_refusal": (
                [entry(cards[0], digest="0" * 64), entry(cards[1], "maybe"), valid[2], valid[2],
                 entry(outsider)],
                {cards[0].id: ["stale_digest"], cards[1].id: ["illegal_choice"],
                 cards[2].id: ["duplicate"], outsider.id: ["not_a_member"]}),
        }
        for name, (answers, refused) in cases.items():
            with self.subTest(name):
                status, response = self.answer("goal:goal-1", answers)
                self.assertEqual(status, 409)
                self.assertEqual(response["error"], "decision_group.refused")
                self.assertEqual({item["decision_id"]: item["reasons"] for item in response["refused"]}, refused)
                self.assertEqual(list(self.graph.nodes_of_type("Answer")), [])
        status, response = self.answer("goal:missing", valid)
        self.assertEqual(status, 409)
        self.assertEqual({item["decision_id"]: item["reasons"] for item in response["refused"]},
                         {card.id: ["not_a_member"] for card in cards})
        self.assertEqual(self.answer("goal:goal-1", []),
                         (400, {"error": "decision_group.answers_required",
                                "detail": "answers is a list of {decision_id, choice, decision_digest}"}))
        self.assertEqual(list(self.graph.nodes_of_type("Answer")), [])
        self.assertEqual(self.answer("goal:goal-1", valid)[0], 200)


class DecisionGroupsWebTest(unittest.TestCase):
    """Socket-free rendering and group submission through the web controller."""

    def setUp(self):
        self.groups = [
            {"group_id": "project:program-1", "kind": "project", "key": "program-1", "consequence": "BLOCKED",
             "members": [
                 {"decision_id": "d-1", "title": "Release <one>", "question": "Ship one & two?",
                  "options": ["ship", "hold", "revise"], "decision_digest": "a" * 64},
                 {"decision_id": "d-2", "title": "Keep two", "question": "Keep this change?",
                  "options": ["keep", "drop"], "decision_digest": "b" * 64}]},
            {"group_id": "repository:owner/repo", "kind": "repository", "key": "owner/repo",
             "consequence": "NEEDS-YOU", "members": [
                 {"decision_id": "d-3", "title": "Third decision", "question": "Allow this action?",
                  "options": ["yes", "no", "revise"], "decision_digest": "c" * 64}]}]

    def node(self, source):
        script = """
const module = await import(process.argv[1]);
const groups = JSON.parse(process.argv[2]);
const choices = {'d-2': 'drop', 'd-1': 'ship', 'd-3': 'no'};
const calls = [];
const response = (status, payload) => ({ok: status === 200, status, json: async () => payload});
""" + source
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, DECISION_GROUPS_JS.as_uri(), json.dumps(self.groups)],
            text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def member_rows(self, markup):
        return dict(re.findall(r'<li class="notify-tier" data-decision-id="([^"]+)">(.*?)</li>', markup, re.S))

    def assert_existing_classes(self, markup):
        css = (ROOT / "agentos" / "web" / "work.css").read_text(encoding="utf-8")
        for classes in re.findall(r'class="([^"]+)"', markup):
            for name in classes.split():
                self.assertIn(f".{name}", css)

    def test_two_groups_keep_each_members_question_and_offered_radio_options(self):
        markup = self.node("process.stdout.write(JSON.stringify(module.decisionGroupsMarkup(groups)));")
        forms = re.findall(r'<form .*?</form>', markup, re.S)
        self.assertEqual(len(forms), 2)
        names = []
        for group, form in zip(self.groups, forms):
            for field in ("kind", "key", "consequence"):
                self.assertIn(escape(group[field]), form)
            rows = self.member_rows(form)
            self.assertEqual(list(rows), [member["decision_id"] for member in group["members"]])
            for member in group["members"]:
                row = rows[member["decision_id"]]
                self.assertIn(escape(member["title"]), row)
                self.assertIn(escape(member["question"]), row)
                radios = re.findall(r'<input type="radio" name="([^"]+)"[^>]* value="([^"]+)"', row)
                self.assertEqual([value for _, value in radios],
                                 [option for option in member["options"] if option != "revise"])
                self.assertEqual(len({name for name, _ in radios}), 1)
                names.append(radios[0][0])
                self.assertNotIn(" checked", row)
        self.assertEqual(len(set(names)), 3)
        self.assertNotIn('value="revise"', markup)
        self.assert_existing_classes(markup)

    def test_answer_posts_once_with_each_members_choice_and_digest_in_member_order(self):
        result = self.node("""
const outcome = await module.answerDecisionGroup(groups[0], choices, 'csrf-token', async (path, init) => {
  calls.push({path, ...init, body: JSON.parse(init.body)});
  return response(200, {answered: ['d-1', 'd-2']});
});
process.stdout.write(JSON.stringify({calls, outcome}));
""")
        self.assertEqual(len(result["calls"]), 1)
        request = result["calls"][0]
        self.assertEqual((request["path"], request["method"]), ("/api/v1/decision-groups/answer", "POST"))
        self.assertEqual(request["headers"]["X-Agentos-Csrf"], "csrf-token")
        self.assertEqual(request["headers"]["Content-Type"], "application/json")
        self.assertEqual(request["body"], {"group_id": self.groups[0]["group_id"], "answers": [
            {"decision_id": "d-1", "choice": "ship", "decision_digest": "a" * 64},
            {"decision_id": "d-2", "choice": "drop", "decision_digest": "b" * 64}]})
        self.assertEqual(result["outcome"], {"result": {"answered": ["d-1", "d-2"]}})

    def test_missing_or_revise_choice_sends_nothing_and_names_the_member(self):
        result = self.node("""
const outcomes = [];
for (const choice of [undefined, 'revise']) {
  const outcome = await module.answerDecisionGroup(groups[0], {'d-1': 'ship', 'd-2': choice}, 'csrf',
    async () => { calls.push('unexpected'); });
  outcomes.push({outcome, markup: module.decisionGroupsMarkup(groups, {notes: {[groups[0].group_id]: outcome}})});
}
process.stdout.write(JSON.stringify({calls, outcomes}));
""")
        self.assertEqual(result["calls"], [])
        for entry in result["outcomes"]:
            self.assertIn("Keep two", entry["outcome"]["refused"][0]["reasons"][0])
            rows = self.member_rows(entry["markup"])
            self.assertIn("Choose an answer for Keep two.", rows["d-2"])
            self.assertNotIn("notify-refusal", rows["d-1"])

    DOM = r"""
const main = {
  html: '', forms: [], retry: {},
  set innerHTML(value) {
    this.html = value;
    this.forms = [...value.matchAll(/<form[^>]*data-group-index="(\d+)"/g)].map((match) => ({
      dataset: {groupIndex: match[1]}, handlers: {}, controls: [{disabled: false}],
      addEventListener(type, handler) { this.handlers[type] = handler; },
      querySelectorAll() { return this.controls; },
    }));
  },
  get innerHTML() { return this.html; },
  querySelectorAll() { return this.forms; },
  querySelector() { return {addEventListener: (type, handler) => { this.retry[type] = handler; }}; },
};
const announced = [];
const options = {csrf: () => 'csrf-from-route', announce: (message) => announced.push(message)};
const change = (form, decisionId, value) => form.handlers.change({target: {type: 'radio', dataset: {decisionId}, value}});
const submit = (form) => form.handlers.submit({currentTarget: form, preventDefault() {}});
"""

    def test_controller_shows_409_reasons_in_own_rows_retains_choices_and_reloads_on_200(self):
        result = self.node(self.DOM + """
let reads = 0, posts = 0, finish;
globalThis.fetch = async (path, init = {}) => {
  calls.push({path, ...init});
  if (init.method !== 'POST') return response(200, ++reads === 1 ? groups : []);
  if (++posts === 1) return await new Promise((resolve) => { finish = resolve; });
  return response(200, {answered: []});
};
await module.loadDecisionGroups(main, () => true, options);
const form = main.forms[0];
change(form, 'd-1', 'ship');
change(form, 'd-2', 'drop');
const waiting = submit(form);
const disabled = form.controls.every((control) => control.disabled);
await submit(form); // A repeated submit while pending must not send twice.
finish(response(409, {error: 'decision_group.refused', refused: [
  {decision_id: 'd-1', reasons: ['stale_digest', 'duplicate']},
  {decision_id: 'd-2', reasons: ['illegal_choice']},
]}));
await waiting;
const refusedMarkup = main.html;
await submit(main.forms[0]);
process.stdout.write(JSON.stringify({calls, reads, posts, disabled, refusedMarkup, final: main.html, announced}));
""")
        rows = self.member_rows(result["refusedMarkup"])
        self.assertIn("stale_digest", rows["d-1"])
        self.assertIn("duplicate", rows["d-1"])
        self.assertNotIn("illegal_choice", rows["d-1"])
        self.assertIn("illegal_choice", rows["d-2"])
        self.assertNotIn("stale_digest", rows["d-2"])
        self.assertNotIn("notify-refusal", rows["d-3"])
        self.assertIn('value="ship" checked', rows["d-1"])
        self.assertIn('value="drop" checked', rows["d-2"])
        self.assertTrue(result["disabled"])
        self.assertEqual((result["reads"], result["posts"]), (2, 2))
        self.assertEqual([call["path"] for call in result["calls"]], [
            "/api/v1/decision-groups", "/api/v1/decision-groups/answer",
            "/api/v1/decision-groups/answer", "/api/v1/decision-groups"])
        self.assertEqual(result["calls"][1]["headers"]["X-Agentos-Csrf"], "csrf-from-route")
        self.assertIn("No open decisions", result["final"])
        self.assertIn("stale_digest", result["announced"][0])
        self.assertEqual(result["announced"][-1], "Group answers sent.")
        self.assert_existing_classes(result["refusedMarkup"])

    def test_empty_failed_reads_retry_and_stale_route(self):
        result = self.node(self.DOM + """
const states = [];
for (const read of [async () => response(200, []), async () => response(503, {}),
                    async () => { throw new Error('offline'); }]) {
  globalThis.fetch = read;
  await module.loadDecisionGroups(main, () => true, options);
  states.push(main.html);
}
globalThis.fetch = async () => response(200, []);
await main.retry.click();
const retried = main.html;
let finish;
globalThis.fetch = () => new Promise((resolve) => { finish = resolve; });
const loading = module.loadDecisionGroups(main, () => false, options);
main.html = 'Another route';
finish(response(200, groups));
await loading;
process.stdout.write(JSON.stringify({states, retried, stale: main.html}));
""")
        for markup in [*result["states"], result["retried"]]:
            self.assertEqual(len(re.findall(r'class="work-state(?: work-state-error)?"', markup)), 1)
            self.assertEqual(len(re.findall(r'role="(?:status|alert)"', markup)), 1)
            self.assert_existing_classes(markup)
        self.assertIn("No open decisions", result["states"][0])
        self.assertIn("could not be loaded", result["states"][1])
        self.assertIn("could not be loaded", result["states"][2])
        self.assertIn("No open decisions", result["retried"])
        self.assertEqual(result["stale"], "Another route")

    def test_route_and_both_navigation_links(self):
        js = WORK_JS.read_text(encoding="utf-8")
        self.assertIn('import { loadDecisionGroups } from "./work-decision-groups.js";', js)
        route = js.split('location.hash === "#/decision-groups"', 1)[1].split('} else if', 1)[0]
        self.assertIn('setActiveNav("decision-groups")', route)
        self.assertIn('await loadDecisionGroups(main, () => expectedRouteVersion === routeVersion', route)
        self.assertIn('csrf: csrfToken', route)
        self.assertIn('announcement.textContent = message', route)
        html = (ROOT / "agentos" / "web" / "work.html").read_text(encoding="utf-8")
        for name in ("wide-nav", "compact-nav"):
            nav = html.split(f'<nav class="{name}"', 1)[1].split('</nav>', 1)[0]
            links = re.findall(r'<a data-settings-nav="decision-groups" href="#/decision-groups">(.*?)</a>', nav, re.S)
            self.assertEqual(len(links), 1)
            self.assertIn("Review together", links[0])


def stamp(age_seconds):
    """The created_at a node made ``age_seconds`` before NOW records."""
    return datetime.fromtimestamp(NOW - age_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class ReviewLoadRouteTest(ServiceCase):
    """GET /api/v1/review-load over Decisions recorded at known ages."""

    def card(self, age, *, kind="review_question", options=("yes", "no"), answered=False,
             assessment=None, mission=None):
        """A Decision created ``age`` seconds before NOW; create the oldest first."""
        with mock.patch("agentos.storage.graph.utc_now", return_value=stamp(age)):
            decision = self.graph.put_node("Decision", {"kind": kind, "title": kind, "options": list(options),
                                           "review_assessment": assessment},
                                           {"creator": "agentos"})
        if mission is not None:
            self.graph.put_edge(decision.id, mission.id, "decides")
        if answered:
            answer = self.graph.put_node("Answer", {"choice": options[0]}, CREATOR)
            self.graph.put_edge(answer.id, decision.id, "answers")
        return decision

    def get(self):
        from agentos import server
        sent = []
        request = SimpleNamespace(command="GET", _send_json=sent.append)
        with mock.patch.object(review_queue, "time", SimpleNamespace(time=lambda: NOW)):
            handled = server._dispatch_get_route(
                request, self.service, urlparse("/api/v1/review-load"), server._AUTH_BROWSER)
        self.assertTrue(handled)
        self.assertEqual(server._dispatch_get_route(
            SimpleNamespace(command="GET", _send_json=sent.append), self.service,
            urlparse("/api/v1/review-load"), server._AUTH_AGENT), False)
        (load,) = sent
        return json.loads(json.dumps(load))

    def test_open_decisions_per_tier_with_each_tiers_oldest_card(self):
        self.card(3 * DAY)
        self.card(5 * HOUR, kind="deploy_gate_red")
        self.card(2 * HOUR, kind="worker_heartbeat_stale")
        self.card(DAY)
        self.card(30 * 60)
        self.card(10 * 60, kind="queue_groom_retirement")

        load = self.get()

        self.assertEqual(load["open"], 6)
        self.assertEqual(load["by_consequence"], {
            "BLOCKED": {"count": 2, "oldest_age_seconds": 5 * HOUR},
            "NEEDS-YOU": {"count": 3, "oldest_age_seconds": 3 * DAY},
            "FYI": {"count": 1, "oldest_age_seconds": 10 * 60}})
        self.assertEqual(load["oldest_age_seconds"], 3 * DAY)
        self.assertEqual(load["answer_rate_7d"], {"window_days": 7, "raised": 6, "answered": 0, "rate": 0.0})

    def test_answer_rate_counts_cards_raised_in_the_last_seven_days(self):
        self.card(9 * DAY)
        self.card(8 * DAY, answered=True)
        self.card(6 * DAY, answered=True)
        self.card(5 * DAY)
        self.card(3 * DAY, kind="deploy_gate_red", answered=True)
        self.card(2 * DAY, kind="ceiling_amendment", answered=True)
        self.card(DAY, options=())
        self.card(DAY, options=("  ",), answered=True)
        self.card(HOUR, answered=True)
        self.card(60, kind="queue_groom_retirement")
        scanned = []
        iter_type = self.graph.iter_type

        def recording(node_type, **filters):
            for node in iter_type(node_type, **filters):
                scanned.append(node.created_at)
                yield node

        with mock.patch.object(self.graph, "iter_type", recording):
            load = self.get()

        self.assertEqual(load["answer_rate_7d"], {"window_days": 7, "raised": 5, "answered": 3, "rate": 0.6})
        self.assertEqual(load["open"], 3)
        # Newest first, stopping at the first Decision past the window edge.
        self.assertEqual(scanned[-1], stamp(8 * DAY))
        self.assertNotIn(stamp(9 * DAY), scanned)

    def test_an_empty_window_and_an_empty_tier(self):
        self.card(10 * DAY, answered=True)
        self.card(8 * DAY, kind="worker_heartbeat_stale")

        load = self.get()

        self.assertEqual(load["answer_rate_7d"], {"window_days": 7, "raised": 0, "answered": 0, "rate": None})
        self.assertEqual(load["open"], 1)
        self.assertEqual(load["by_consequence"]["BLOCKED"], {"count": 1, "oldest_age_seconds": 8 * DAY})
        self.assertEqual(load["by_consequence"]["NEEDS-YOU"], {"count": 0, "oldest_age_seconds": None})
        self.assertEqual(load["by_consequence"]["FYI"], {"count": 0, "oldest_age_seconds": None})
        self.assertEqual(load["oldest_age_seconds"], 8 * DAY)

    def test_nothing_open(self):
        load = self.get()
        metrics = load.pop("metrics")
        self.assertEqual(set(metrics), {"correct_decision_active_minutes", "missed_critical_items",
                                        "stale_approvals", "review_backlog"})
        for metric in metrics.values():
            self.assertEqual((metric["population"], metric["numerator"], metric["denominator"],
                              metric["unknown_count"]), (0, 0, 0, 0))
            self.assertIsNone(metric["rate"])
            self.assertIsNone(metric["coverage"])
            self.assertIn("definition", metric["window"])
        self.assertEqual(load, {
            "open": 0, "oldest_age_seconds": None,
            "by_consequence": {tier: {"count": 0, "oldest_age_seconds": None}
                               for tier in ("BLOCKED", "NEEDS-YOU", "FYI")},
            "answer_rate_7d": {"window_days": 7, "raised": 0, "answered": 0, "rate": None}})

    def assessed(self, **values):
        return {name: {"value": value, "evidence": f"fixture/{name}"} for name, value in values.items()}

    def effort(self, mission, minutes, category="review", age=HOUR, **changes):
        event = self.graph.put_node("Event", {"kind": "owner.effort", "mission_id": mission.id,
            "category": category, "minutes": minutes, "at": stamp(age), **changes}, CREATOR)
        self.graph.put_edge(event.id, mission.id, "derived_from")
        return event

    def test_metrics_known_evidence_and_mission_effort_once(self):
        mission = self.build("reviewed")
        incorrect = self.build("incorrect")
        self.card(3 * DAY, mission=mission, answered=True,
                  assessment=self.assessed(correct=True, critical=True, missed=True))
        self.card(2 * DAY, mission=mission, answered=True,
                  assessment=self.assessed(correct=True, critical=True, missed=False))
        self.card(DAY, mission=incorrect, answered=True, kind="mission_approval", options=("approve", "reject"),
                  assessment=self.assessed(correct=False, critical=False, stale=False))
        self.effort(mission, 8)
        self.effort(mission, 3, "approval")
        self.effort(mission, 100, "planning")
        self.effort(mission, 200, "waiting")
        self.effort(mission, 300, "notification")
        self.effort(incorrect, 9)
        metrics = self.get()["metrics"]

        effort = metrics["correct_decision_active_minutes"]
        self.assertEqual((effort["population"], effort["numerator"], effort["denominator"],
                          effort["unknown_count"], effort["excluded_count"], effort["rate"]),
                         (2, 11, 1, 0, 1, 11.0))
        self.assertEqual(effort["granularity"], "Mission")
        self.assertEqual(effort["categories"], ["review", "approval"])
        missed = metrics["missed_critical_items"]
        self.assertEqual((missed["population"], missed["numerator"], missed["denominator"],
                          missed["excluded_count"], missed["rate"], missed["coverage"]), (3, 1, 2, 1, .5, 1))
        self.assertEqual(metrics["stale_approvals"]["rate"], 0)
        self.assertEqual(metrics["stale_approvals"]["denominator"], 1)

    def test_metrics_missing_assessments_and_effort_are_unknown(self):
        missing_effort = self.build("no effort")
        missing_correctness = self.build("no outcome")
        self.card(3 * HOUR, mission=missing_effort,
                  assessment=self.assessed(correct=True, critical=True))
        self.card(2 * HOUR, mission=missing_correctness, kind="mission_approval", options=("approve",),
                  assessment={"critical": {"value": True, "evidence": ""},
                              "correct": {"value": "true", "evidence": "claim"},
                              "stale": {"value": False}})
        self.effort(missing_correctness, 10)
        # Notification tiers, risk and time spent waiting cannot supply assessments or labor.
        self.effort(missing_effort, 100, "notification")
        metrics = self.get()["metrics"]
        for name, count in (("correct_decision_active_minutes", 2),
                            ("missed_critical_items", 2), ("stale_approvals", 1)):
            metric = metrics[name]
            self.assertEqual((metric["population"], metric["denominator"], metric["unknown_count"]),
                             (count, 0, count))
            self.assertIsNone(metric["rate"])
            self.assertEqual(metric["coverage"], 0)

    def test_metrics_recorded_staleness_and_unresolved_human_backlog(self):
        self.card(10 * DAY, kind="deploy_gate_red")
        stale = self.card(2 * DAY, kind="mission_approval", options=("approve",))
        answer = self.graph.put_node("Answer", {"choice": "withdrawn", "approver": "agentos",
                                                "reason": "authority_replaced"}, CREATOR)
        self.graph.put_edge(answer.id, stale.id, "answers")
        self.card(DAY, kind="mission_approval", options=("approve",),
                  assessment=self.assessed(stale=False))
        self.card(HOUR, kind="queue_groom_retirement")
        self.card(60, answered=True)
        metrics = self.get()["metrics"]
        stale_metric, backlog = metrics["stale_approvals"], metrics["review_backlog"]
        self.assertEqual((stale_metric["population"], stale_metric["numerator"], stale_metric["denominator"],
                          stale_metric["unknown_count"], stale_metric["rate"]), (2, 1, 2, 0, .5))
        self.assertEqual((backlog["population"], backlog["numerator"], backlog["denominator"],
                          backlog["unknown_count"], backlog["rate"]), (3, 2, 3, 0, 2 / 3))
        self.assertEqual(backlog["window"]["kind"], "snapshot")
        # A known subset is still not a complete rate when an assessment is missing.
        self.card(30, kind="mission_approval", options=("approve",))
        partial = self.get()["metrics"]["stale_approvals"]
        self.assertEqual((partial["numerator"], partial["denominator"], partial["unknown_count"]), (1, 2, 1))
        self.assertIsNone(partial["rate"])
        self.assertEqual(partial["coverage"], 2 / 3)

    def test_metrics_duplicate_identities_and_read_only_calculation(self):
        mission = self.build("once")
        card = self.card(HOUR, mission=mission, assessment=self.assessed(correct=True, critical=True, missed=True))
        event = self.effort(mission, 7)
        rows = review_queue.order(self.service, self.service.open_decisions())
        neighbors = self.graph.neighbors

        def repeated(*args, **kwargs):
            found = neighbors(*args, **kwargs)
            return found + found

        before = json.dumps(rows, sort_keys=True)
        with mock.patch.object(self.graph, "neighbors", side_effect=repeated), \
                mock.patch.object(self.graph, "put_node", side_effect=AssertionError("write")), \
                mock.patch.object(self.graph, "put_edge", side_effect=AssertionError("write")):
            first = review_metrics.calculate(self.graph, [card, card], rows + rows, now=NOW)
            second = review_metrics.calculate(self.graph, [card], rows, now=NOW)
        self.assertEqual(first, second)
        self.assertEqual(json.dumps(rows, sort_keys=True), before)
        self.assertEqual(self.graph.get(event.id), event)
        self.assertEqual(first["correct_decision_active_minutes"]["numerator"], 7)
        self.assertEqual(first["missed_critical_items"]["population"], 1)
        self.assertEqual(first["review_backlog"]["population"], 1)

    def test_metrics_window_boundaries_for_cards_and_effort(self):
        mission = self.build("boundaries")
        assessment = self.assessed(correct=True, critical=True, missed=False)
        self.card(7 * DAY + 1, mission=mission, assessment=assessment)
        self.card(7 * DAY, mission=mission, assessment=assessment)
        self.card(0, mission=mission, assessment=assessment)
        self.card(-1, mission=mission, assessment=assessment)
        for age, minutes in ((7 * DAY + 1, 100), (7 * DAY, 5), (0, 2), (-1, 200)):
            self.effort(mission, minutes, age=age)
        metrics = self.get()["metrics"]
        self.assertEqual(metrics["missed_critical_items"]["population"], 2)
        effort = metrics["correct_decision_active_minutes"]
        self.assertEqual((effort["population"], effort["numerator"], effort["denominator"]), (1, 7, 1))
        self.assertEqual(effort["window"]["start"], NOW - 7 * DAY)
        self.assertEqual(effort["window"]["end"], NOW)
        self.assertEqual(effort["window"]["bounds"], "inclusive")

    def test_metrics_ambiguous_mission_effort_and_mixed_correctness(self):
        one = self.build("one")
        two = self.build("two")
        self.card(3 * HOUR, mission=one, assessment=self.assessed(correct=True))
        self.card(2 * HOUR, mission=one, assessment=self.assessed(correct=False))
        self.card(HOUR, mission=two, assessment=self.assessed(correct=True))
        self.effort(one, 5)
        shared = self.effort(two, 7)
        self.graph.put_edge(shared.id, one.id, "derived_from")
        effort = self.get()["metrics"]["correct_decision_active_minutes"]
        self.assertEqual((effort["population"], effort["denominator"], effort["unknown_count"]), (2, 0, 2))
        self.assertIsNone(effort["rate"])

    def test_metrics_unattributed_cards_undated_evidence_and_invalid_effort(self):
        one = self.build("one")
        two = self.build("two")
        card = self.card(HOUR, mission=one, assessment=self.assessed(correct=True, critical=True, missed=False))
        self.graph.put_edge(card.id, two.id, "decides")
        self.effort(one, 4)
        ambiguous = review_metrics.calculate(self.graph, [card], [], now=NOW)
        self.assertEqual(ambiguous["correct_decision_active_minutes"]["unknown_count"], 1)
        undated = SimpleNamespace(id=card.id, created_at=None, payload=card.payload)
        metric = review_metrics.calculate(self.graph, [undated], [], now=NOW)["missed_critical_items"]
        self.assertEqual((metric["population"], metric["unknown_count"], metric["rate"]), (1, 1, None))
        invalid = []
        for minutes, changes in ((True, {}), (5, {"at": "unknown"}), (5, {"mission_id": one.id})):
            mission = self.build("invalid effort")
            invalid.append(self.card(60, mission=mission, assessment=self.assessed(correct=True)))
            self.effort(mission, minutes, **changes)
        effort = review_metrics.calculate(self.graph, invalid, [], now=NOW)["correct_decision_active_minutes"]
        self.assertEqual((effort["denominator"], effort["unknown_count"], effort["rate"]), (0, 3, None))


class ReviewLoadMarkupTest(unittest.TestCase):
    """The review-load section rendered by node, and its place on #/builds."""

    HARNESS = """
const module = await import(process.argv[1]);
const loads = JSON.parse(process.argv[2]);
const failing = await module.loadReviewLoad(async () => { throw new Error("offline"); });
const refused = await module.loadReviewLoad(async () => ({ ok: false, status: 503, json: async () => ({}) }));
const served = await module.loadReviewLoad(async (path) => ({ ok: true, json: async () => ({ ...loads[0], path }) }));
process.stdout.write(JSON.stringify({
  markups: loads.map(module.reviewLoadMarkup), failing, refused, served,
  unavailable: module.REVIEW_LOAD_UNAVAILABLE, path: module.REVIEW_LOAD_PATH,
}));
"""

    def render(self, *loads):
        result = subprocess.run(
            ["node", "--input-type=module", "-e", self.HARNESS, REVIEW_LOAD_JS.as_uri(), json.dumps(loads)],
            text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_rows_per_tier_and_the_answer_rate_line(self):
        busy = {"open": 6, "oldest_age_seconds": 3 * DAY,
                "by_consequence": {"BLOCKED": {"count": 2, "oldest_age_seconds": 5 * HOUR},
                                   "NEEDS-YOU": {"count": 3, "oldest_age_seconds": 3 * DAY},
                                   "FYI": {"count": 1, "oldest_age_seconds": 600}},
                "answer_rate_7d": {"window_days": 7, "raised": 5, "answered": 3, "rate": 0.6}}
        quiet = {"open": 0, "oldest_age_seconds": None,
                 "by_consequence": {tier: {"count": 0, "oldest_age_seconds": None}
                                    for tier in ("BLOCKED", "NEEDS-YOU", "FYI")},
                 "answer_rate_7d": {"window_days": 7, "raised": 0, "answered": 0, "rate": None}}

        rendered = self.render(busy, quiet)
        markup, empty = rendered["markups"]

        rows = re.findall(r'<li class="notify-tier" data-tier="([^"]+)">.*?<span class="notify-mode">(\d+) open</span>'
                          r'.*?<dd>([^<]+)</dd>', markup, re.S)
        self.assertEqual(rows, [("BLOCKED", "2", "5 hours"), ("NEEDS-YOU", "3", "3 days"), ("FYI", "1", "10 minutes")])
        self.assertIn("6 open decisions, oldest waiting 3 days", markup)
        self.assertIn("Answered 3 of 5 decisions raised in the last 7 days", markup)
        self.assertIn('id="review-load"', markup)
        self.assertEqual(len(re.findall(r'<li class="notify-tier"', empty)), 3)
        self.assertIn("0 open decisions</p>", empty)
        self.assertIn("No decisions raised in the last 7 days", empty)
        self.assertNotIn("Answered", empty)
        # Only classes work.css already styles.
        css = (ROOT / "agentos" / "web" / "work.css").read_text(encoding="utf-8")
        for name in set(re.findall(r'class="([^"]+)"', markup + rendered["unavailable"])):
            for cls in name.split():
                self.assertIn(f".{cls}", css)
        # The loader: the served figures, or one unavailable line on any failure.
        self.assertEqual(rendered["path"], "/api/v1/review-load")
        self.assertEqual(rendered["served"], markup)
        self.assertEqual(rendered["failing"], rendered["unavailable"])
        self.assertEqual(rendered["refused"], rendered["unavailable"])
        self.assertEqual(rendered["unavailable"].count("<p "), 1)
        self.assertIn("Review load is unavailable", rendered["unavailable"])

    def test_the_builds_list_carries_the_section_above_its_rows(self):
        js = WORK_JS.read_text(encoding="utf-8")
        self.assertIn('import { loadReviewLoad, REVIEW_LOAD_LOADING } from "./work-review-load.js";', js)
        listing = js.split("function buildListMarkup", 1)[1].split("const BUILD_RECOVERY_ACTIONS", 1)[0]
        self.assertLess(listing.index("${reviewLoad ? reviewLoadSection : \"\"}"),
                        listing.index('<ul class="continue-list builds-list">'))
        builds = js.split("async function loadBuilds", 1)[1].split("async function loadOlderBuilds", 1)[0]
        self.assertIn("refreshReviewLoad(expectedRouteVersion);", builds)
        self.assertIn("const markup = await loadReviewLoad();", builds)
        self.assertIn('location.hash !== "#/builds") return;\n  reviewLoadSection = markup;', builds)
        blockers = js.split("async function loadBlockers", 1)[1].split("async function loadBuilds", 1)[0]
        self.assertIn("reviewLoad: false,", blockers)


class ReviewQueueNativeTest(NativeCase):
    """The queued-Idea and lineage reads on PostgreSQL, one each per page."""

    def put(self, node_type, payload):
        return self.graph.put_node(node_type, payload, CREATOR)

    def idea(self, text, status="queued"):
        return self.put("Idea", {"text": text, "status": status, "repository_root": "/repo", "tags": []})

    def page(self, size, program=None):
        """``size`` Missions with Decisions; their origins take every resolver path."""
        rows, nodes = [], []
        for number in range(size):
            mission_id = f"{self.id().rsplit('.', 1)[-1][:20]}-{size}-{number:02d}"
            origin = self.put("Idea", {"text": f"origin {number}", "status": "planning", "repository_root": "/repo",
                                       "tags": [], **({"parent_project": program} if program else {})})
            path = number % 3
            if path == 0:
                mission = self.mission(mission_id, payload={"source_work_id": origin.id})
            else:
                mission = self.mission(mission_id)
                # The head's work_binding names the origin; a legacy root its derived_from edge.
                root = self.put("Conversation", {"title": f"plan {number}"})
                if path == 2:
                    self.graph.put_edge(root.id, origin.id, "derived_from")
                head = self.put("Conversation", {"title": f"plan {number} revised",
                    **({"work_binding": {"revision_id": origin.id}} if path == 1 else {})})
                self.graph.put_edge(head.id, root.id, "supersedes")
                self.graph.put_edge(root.id, mission.id, "proposes")
            decision = self.put("Decision", {"kind": "review_question", "options": ["yes", "no"]})
            self.graph.put_edge(decision.id, mission.id, "decides")
            nodes += [mission, decision]
            rows.append({"decision_id": decision.id, "mission_id": mission.id,
                         "risk_tier": "medium", "created_at": decision.created_at, "origin": origin.id})
        return rows, nodes

    def ranked(self, rows, nodes):
        """order() over a page whose nodes the listing already read, and its statements."""
        from tests.test_route_statement_budget import StatementCounter
        service = SimpleNamespace(graph=self.graph)
        with StatementCounter().installed() as counter, review_queue.listing(service), \
                batch(self.graph) as facts:
            for node in nodes:
                facts.put("node", node.id, node)
            counter.active = True
            ranked = review_queue.order(service, rows)
            counter.active = False
        return ranked, sum(counter.counts.values())

    def test_origins_resolve_through_every_path(self):
        rows, nodes = self.page(6)
        for row in rows:
            self.idea(dependent_text(row["origin"]))
        self.idea(dependent_text(rows[0]["mission_id"]))
        self.idea(dependent_text(rows[1]["origin"]), status="retired")

        ranked, _ = self.ranked(rows, nodes)

        missions = {node.id: node for node in nodes if node.type == "Mission"}
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            self.assertEqual(review_queue._origins(self.graph, conn, missions), {
                mission_id: resolve_origin_idea(self.graph, mission).id
                for mission_id, mission in missions.items()})
        self.assertEqual(ranked[0]["decision_id"], rows[0]["decision_id"])
        self.assertEqual({row["decision_id"]: row["waiting_dependents"] for row in ranked},
                         {row["decision_id"]: 2 if row is rows[0] else 1 for row in rows})

    def test_cost_does_not_grow_with_the_page(self):
        costs = []
        for size in (3, 9):
            rows, nodes = self.page(size)
            # Two dependents on the first card: one names its Mission, one its origin Idea.
            self.idea(dependent_text(rows[0]["mission_id"]))
            self.idea(dependent_text(rows[0]["origin"]))
            ranked, cost = self.ranked(rows, nodes)
            self.assertEqual([row["waiting_dependents"] for row in ranked], [2] + [0] * (size - 1))
            costs.append(cost)
        self.assertEqual(costs[0], costs[1])

    def test_load_reads_the_window_and_its_answers(self):
        cards = [self.put("Decision", {"kind": "review_question", "options": ["yes", "no"]}) for _ in range(3)]
        self.put("Decision", {"kind": "ceiling_amendment", "options": ["yes"]})
        answer = self.put("Answer", {"choice": "yes"})
        self.graph.put_edge(answer.id, cards[0].id, "answers")
        service = SimpleNamespace(graph=self.graph)
        rows = [{"consequence": "NEEDS-YOU", "created_at": card.created_at} for card in cards[1:]]

        with review_queue.listing(service):
            load = review_queue.load(service, rows, now=time.time() + 60)
            later = review_queue.load(service, [], now=time.time() + 8 * DAY)

        self.assertEqual(load["answer_rate_7d"], {"window_days": 7, "raised": 3, "answered": 1, "rate": 1 / 3})
        self.assertEqual(load["by_consequence"]["NEEDS-YOU"]["count"], 2)
        self.assertGreaterEqual(load["oldest_age_seconds"], 60)
        self.assertEqual(later["answer_rate_7d"]["raised"], 0)
        self.assertIsNone(later["answer_rate_7d"]["rate"])

    def test_groups_read_origin_ideas_set_based(self):
        from tests.test_route_statement_budget import StatementCounter
        costs = []
        for size in (3, 9):
            rows, nodes = self.page(size, program=f"program-{size}")
            service = SimpleNamespace(graph=self.graph)
            with StatementCounter().installed() as counter, review_queue.listing(service), \
                    batch(self.graph) as facts:
                for node in nodes:
                    facts.put("node", node.id, node)
                counter.active = True
                groups = review_queue.groups(service, rows)
                counter.active = False
            (group,) = groups
            self.assertEqual((group["group_id"], [member["decision_id"] for member in group["members"]]),
                             (f"project:program-{size}", [row["decision_id"] for row in rows]))
            costs.append(sum(counter.counts.values()))
        self.assertEqual(costs[0], costs[1])

    def test_a_page_without_dependents_reads_the_queue_once(self):
        rows, nodes = self.page(4)
        self.idea("No dependencies here")
        ranked, cost = self.ranked(rows, nodes)
        self.assertEqual([row["waiting_dependents"] for row in ranked], [0, 0, 0, 0])
        self.assertEqual(cost, 1)
