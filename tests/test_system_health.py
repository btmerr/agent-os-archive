"""A red deploy gate and a dead worker heartbeat page once per episode.

Hermetic: a disposable state root, the native graph fixture and a recording
channel. Recovery withdraws the open card without a second push.
"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from agentos.attention import (
    Notifier, TIER_BLOCKED, SYSTEM_HEALTH_DECISION_KINDS, notification_tier_for_decision,
)
from agentos.errors import ServiceError
from agentos.system_health import (
    ACTION_APPLIED_EVENT, ACTION_APPROVED_EVENT, DEPLOY_GATE_RED, KINDS, OPERATOR_ATTENTION,
    RECOVERY_ACTIONS, WORKER_HEARTBEAT_STALE, SystemHealthPager, approve_action, cards,
    http_post, normalize_action, page_condition,
)
from agentos.worker import write_heartbeat
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from agentos import system_health
from tests.test_infra_watchdog import front_door_fixture, wd

RED = "a" * 40
GREEN = "b" * 40


class Channel:
    channel_id = "test"

    def __init__(self):
        self.immediate, self.routine = [], []

    def deliver(self, node):
        self.immediate.append(dict(node.payload))
        return {"ok": True}

    def deliver_notification(self, notification):
        self.routine.append(notification)
        return {"ok": True}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class SystemHealthPagerTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.state = self.service.state_root
        self.state.mkdir(parents=True, exist_ok=True)
        self.channel = Channel()
        self.service.notifier = Notifier(self.graph, channels=[self.channel])
        self.now = time.time()
        write_heartbeat(self.state, canaries_ready=True, pid=4000, now=self.now)
        self.pager = SystemHealthPager(self.service, started_at=self.now - 1000, interval=30)

    def attest(self, *, failed=None, deployed=GREEN):
        data = {"deployed_commit": deployed, "proved_at": self.now - 3600}
        if failed:
            data["failed_candidate"] = failed
        (self.state / "continuous-deploy.json").write_text(json.dumps(data))

    def red(self, commit=RED, **extra):
        self.attest(failed={"commit": commit, "detail": "test_release_gate failed: 2 errors",
                            "failed_at": self.now - 60, "failed_modules": ["test_release_gate"],
                            "wedged_modules": [], **extra})

    def sweep(self, at):
        summary = self.pager.sweep(at)
        self.service.notifier.flush_due_digests()
        return summary

    def answers(self, decision):
        return [node.payload for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]

    def test_red_gate_pages_once_and_names_modules_commit_and_log(self):
        self.red()
        first = self.sweep(self.now)
        self.assertEqual(first[DEPLOY_GATE_RED]["status"], "paged")
        self.assertEqual(first[WORKER_HEARTBEAT_STALE], {"status": "clear", "withdrawn": 0})
        for offset in (30, 60, 600):
            self.assertEqual(self.sweep(self.now + offset)[DEPLOY_GATE_RED]["decision"],
                             first[DEPLOY_GATE_RED]["decision"])
        self.assertEqual(len(self.channel.immediate), 1)
        card = self.graph.require(first[DEPLOY_GATE_RED]["decision"])
        self.assertEqual(card.payload["kind"], DEPLOY_GATE_RED)
        self.assertEqual(card.payload["episode"], RED)
        self.assertEqual(card.payload["options"], ["acknowledge"])
        self.assertEqual(card.payload["failed_modules"], ["test_release_gate"])
        self.assertEqual(card.payload["commit"], RED)
        for needle in ("test_release_gate", RED[:12], "continuous-deploy.log", "acknowledging never re-gates",
                       "2 errors"):
            self.assertIn(needle, card.payload["why_now"])
        self.assertEqual(notification_tier_for_decision(card), TIER_BLOCKED)
        self.assertEqual([item["decision_id"] for item in self.service.open_decisions()], [card.id])
        self.assertEqual(self.channel.immediate[0]["title"], card.payload["title"])

    def test_product_evidence_requires_native_scope_and_cannot_come_from_attention(self):
        reading = wd.observe_front_door(lambda path: front_door_fixture(self.now)[path], self.now)['reading']
        folder = self.state / 'infra-watchdog'
        folder.mkdir()
        wd.write_status(str(folder), {}, {'product_readings': {'front_door': reading}}, self.now)
        with mock.patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/agent-os-v1'}):
            retained = system_health.retain_product_readings(self.service, now=self.now)
        self.assertEqual(retained['status'], reading['status'])
        card = page_condition(self.service, 'front_door', message='a caller says broken',
                              source=system_health.PRODUCT_READING_PRODUCER)
        self.assertIsNone(system_health.trusted_product_reading(self.graph, card['decision'],
            project='fixture', repository_identity='github.com/btmerr/agent-os-v1', now=self.now))
        # Only the watchdog's own reading is retained; the attention card adds none.
        self.assertEqual([node.id for node in self.graph.events_with_kind_prefix(
            kind_prefix=system_health.PRODUCT_READING_KIND)], [retained['event_id']])

    def test_acknowledged_red_card_is_not_raised_again(self):
        self.red()
        decision_id = self.sweep(self.now)[DEPLOY_GATE_RED]["decision"]
        self.assertEqual(self.service.answer_decision(decision_id=decision_id, choice="acknowledge"),
                         {"decision_id": decision_id, "choice": "acknowledge"})
        later = self.sweep(self.now + 30)[DEPLOY_GATE_RED]
        self.assertEqual(later["decision"], decision_id)
        self.assertEqual(len(cards(self.graph, DEPLOY_GATE_RED)), 1)
        self.assertEqual(len(self.channel.immediate), 1)
        self.assertEqual(self.service.open_decisions(), [])

    def test_green_deploy_withdraws_the_open_card_silently(self):
        self.red()
        decision_id = self.sweep(self.now)[DEPLOY_GATE_RED]["decision"]
        self.attest(deployed="c" * 40)
        self.assertEqual(self.sweep(self.now + 30)[DEPLOY_GATE_RED], {"status": "clear", "withdrawn": 1})
        answers = self.answers(self.graph.require(decision_id))
        self.assertEqual([item["choice"] for item in answers], ["withdrawn"])
        self.assertIn("recovered", answers[0]["reason"])
        self.assertEqual(len(self.channel.immediate), 1)
        self.assertEqual(self.service.open_decisions(), [])
        self.assertEqual(self.sweep(self.now + 60)[DEPLOY_GATE_RED], {"status": "clear", "withdrawn": 0})

    def test_a_sweep_reads_every_card_answer_in_one_statement(self):
        from unittest import mock
        from agentos.storage import project_graph
        decisions = []
        for index in range(12):
            self.red(commit=f"{index:x}" * 40)
            decisions.append(self.sweep(self.now + 30 * index)[DEPLOY_GATE_RED]["decision"])
        self.attest(deployed="c" * 40)
        # A fresh heartbeat keeps the other kind clear, so only the card loop reads answers.
        write_heartbeat(self.state, canaries_ready=True, pid=4000, now=self.now + 30 * 13)
        with mock.patch.object(project_graph, "project_neighbors", wraps=project_graph.project_neighbors) as single:
            result = self.sweep(self.now + 30 * 13)[DEPLOY_GATE_RED]
        # Eleven cards were superseded earlier; only the newest is still open.
        self.assertEqual(result, {"status": "clear", "withdrawn": 1})
        self.assertEqual(single.call_count, 0, "answers came from one batched read")
        self.assertEqual([item["choice"] for item in self.answers(self.graph.require(decisions[-1]))], ["withdrawn"])

    def test_open_decisions_reads_only_unanswered_cards_of_the_kinds(self):
        from agentos.storage.system_health_cards import open_decisions
        put = lambda kind: self.graph.put_node("Decision", {"kind": kind, "title": kind, "options": ["resume"]},
                                               {"creator": "fixture"})
        open_card, answered_card, other = put("delivery_recovery"), put("delivery_recovery"), put("other_kind")
        answer = self.graph.put_node("Answer", {"choice": "resume"}, {"creator": "fixture"})
        self.graph.put_edge(answer.id, answered_card.id, "answers")
        self.assertEqual([node.id for node in open_decisions(self.graph, {"delivery_recovery", "auto_merge_blocked"})],
                         [open_card.id])
        self.assertEqual(open_decisions(self.graph, {"auto_merge_blocked"}), [])
        self.assertIn(other.id, [node.id for node in open_decisions(self.graph, {"other_kind"})])

    def test_replacement_candidate_supersedes_the_card(self):
        self.red()
        first = self.sweep(self.now)[DEPLOY_GATE_RED]["decision"]
        other = "d" * 40
        self.red(commit=other, failed_modules=[], wedged_modules=["test_gate"], flake_rerun={"at": self.now})
        second = self.sweep(self.now + 30)[DEPLOY_GATE_RED]
        self.assertEqual(second["status"], "paged")
        self.assertEqual(second["withdrawn"], 1)
        self.assertNotEqual(second["decision"], first)
        self.assertIn(f"superseded by episode {other}", self.answers(self.graph.require(first))[0]["reason"])
        card = self.graph.require(second["decision"])
        self.assertIn("wedged in test_gate", card.payload["why_now"])
        self.assertIn("flake re-gate", card.payload["why_now"])
        self.assertEqual(len(self.channel.immediate), 2)

    def test_stale_heartbeat_pages_after_two_sweeps_and_recovers(self):
        write_heartbeat(self.state, canaries_ready=True, pid=4242, now=self.now - 200)
        self.assertEqual(self.sweep(self.now)[WORKER_HEARTBEAT_STALE], {"status": "clear", "withdrawn": 0})
        paged = self.sweep(self.now + 30)[WORKER_HEARTBEAT_STALE]
        self.assertEqual(paged["status"], "paged")
        self.assertEqual(paged["episode"], str(int(self.now - 200)))
        card = self.graph.require(paged["decision"])
        self.assertEqual(card.payload["title"], "Worker heartbeat dead")
        self.assertEqual(card.payload["pid"], 4242)
        self.assertEqual(card.payload["age_seconds"], 230)
        for needle in ("3m 50s ago", "pid 4242", "fail-closed", "agentos-serve.log", "agent-os doctor"):
            self.assertIn(needle, card.payload["why_now"])
        self.assertEqual(notification_tier_for_decision(card), TIER_BLOCKED)
        self.assertEqual(self.sweep(self.now + 60)[WORKER_HEARTBEAT_STALE]["decision"], card.id)
        self.assertEqual(len(self.channel.immediate), 1)

        write_heartbeat(self.state, canaries_ready=True, pid=4243, now=self.now + 80)
        self.assertEqual(self.sweep(self.now + 90)[WORKER_HEARTBEAT_STALE], {"status": "clear", "withdrawn": 1})
        self.assertEqual([item["choice"] for item in self.answers(card)], ["withdrawn"])
        self.assertEqual(len(self.channel.immediate), 1)

        self.assertEqual(self.sweep(self.now + 200)[WORKER_HEARTBEAT_STALE]["status"], "clear")
        again = self.sweep(self.now + 230)[WORKER_HEARTBEAT_STALE]
        self.assertEqual(again["status"], "paged")
        self.assertEqual(again["episode"], str(int(self.now + 80)))
        self.assertNotEqual(again["decision"], card.id)
        self.assertEqual(len(self.channel.immediate), 2)

    def test_fresh_serve_and_single_stale_sighting_do_not_page(self):
        write_heartbeat(self.state, canaries_ready=True, pid=1, now=self.now - 500)
        young = SystemHealthPager(self.service, started_at=self.now, interval=30)
        for offset in (0, 30, 60):
            self.assertEqual(young.sweep(self.now + offset)[WORKER_HEARTBEAT_STALE]["status"], "clear")
        # A machine waking from sleep sees one stale beat; the worker beats again before the next sweep.
        self.assertEqual(self.sweep(self.now)[WORKER_HEARTBEAT_STALE]["status"], "clear")
        write_heartbeat(self.state, canaries_ready=True, pid=1, now=self.now + 20)
        self.assertEqual(self.sweep(self.now + 30)[WORKER_HEARTBEAT_STALE]["status"], "clear")
        self.assertEqual(self.channel.immediate, [])
        self.assertEqual(cards(self.graph, WORKER_HEARTBEAT_STALE), [])

    def test_missing_heartbeat_file_pages_as_absent(self):
        (self.state / "worker-heartbeat.json").unlink()
        self.sweep(self.now)
        paged = self.sweep(self.now + 30)[WORKER_HEARTBEAT_STALE]
        self.assertEqual((paged["status"], paged["episode"]), ("paged", "absent"))
        self.assertIn("no worker heartbeat has ever been written",
                      self.graph.require(paged["decision"]).payload["why_now"])

    def test_sweep_is_throttled_and_survives_storage_errors(self):
        self.red()
        self.assertIsNotNone(self.pager.sweep(self.now))
        self.assertIsNone(self.pager.sweep(self.now + 5))
        self.service.notifier = None
        degraded = self.pager.sweep(self.now + 30)[DEPLOY_GATE_RED]
        self.assertEqual(degraded["status"], "degraded")
        self.assertIn("AttributeError", degraded["error"])

    def test_operator_attention_pages_once_per_condition_and_withdraws_on_clear(self):
        first = page_condition(self.service, "low_disk", message="[low_disk] 3 GiB free", source="infra-watchdog")
        self.service.notifier.flush_due_digests()
        again = page_condition(self.service, "low_disk", message="[low_disk] 2 GiB free (urgent)",
                               title="Infra watchdog: low disk (urgent)", source="infra-watchdog")
        self.service.notifier.flush_due_digests()
        self.assertEqual((first["status"], again["status"]), ("paged", "paged"))
        self.assertEqual(first["decision"], again["decision"])
        card = self.graph.require(first["decision"])
        self.assertEqual(card.payload["kind"], OPERATOR_ATTENTION)
        self.assertEqual(card.payload["episode"], "low_disk")
        self.assertEqual(card.payload["title"], "infra-watchdog: low_disk")
        self.assertEqual(card.payload["why_now"], "[low_disk] 3 GiB free")
        self.assertEqual(notification_tier_for_decision(card), TIER_BLOCKED)
        self.assertEqual(len(self.channel.immediate), 1)
        self.assertEqual([item["decision_id"] for item in self.service.open_decisions()], [card.id])
        cleared = page_condition(self.service, "low_disk", cleared=True)
        self.assertEqual(cleared, {"status": "clear", "condition": "low_disk", "withdrawn": 1})
        self.assertEqual([item["choice"] for item in self.answers(card)], ["withdrawn"])
        self.assertEqual(page_condition(self.service, "low_disk", cleared=True)["withdrawn"], 0)
        self.assertEqual(len(self.channel.immediate), 1)
        with self.assertRaises(ValueError):
            page_condition(self.service, "bad condition!", message="x")

    def test_each_episode_gets_one_card_and_a_retrip_after_clear_pages_again(self):
        class Ctx:
            def __init__(self, body): self.body, self.actor, self.result = body, "watchdog-token", None
        class Request:
            def __init__(self, body): self._post_ctx = Ctx(body)
        request = Request({"condition": "serve_readiness", "message": "[serve_readiness] down", "episode": "100-ab"})
        http_post(request, self.service, None, None)
        first = request._post_ctx.result["decision"]
        again = page_condition(self.service, "serve_readiness", episode="100-ab", message="[serve_readiness] down")
        self.service.notifier.flush_due_digests()
        self.assertEqual(again["decision"], first)
        self.assertEqual(self.graph.require(first).payload["episode"], "serve_readiness@100-ab")
        self.assertEqual(page_condition(self.service, "serve_readiness", cleared=True)["withdrawn"], 1)
        retrip = page_condition(self.service, "serve_readiness", episode="200-cd", message="[serve_readiness] down")
        self.service.notifier.flush_due_digests()
        self.assertNotEqual(retrip["decision"], first)
        self.assertEqual(len(self.channel.immediate), 2)
        with self.assertRaises(ValueError):
            page_condition(self.service, "serve_readiness", episode="bad episode", message="x")

    def test_http_post_validates_and_pages(self):
        class Ctx:
            def __init__(self, body): self.body, self.actor, self.result = body, "watchdog-token", None
        class Request:
            def __init__(self, body): self._post_ctx = Ctx(body)
        request = Request({"condition": "wedged_gate", "message": "[wedged_gate] shard 3 flat for 20 minutes"})
        http_post(request, self.service, None, None)
        self.assertEqual(request._post_ctx.result["status"], "paged")
        card = self.graph.require(request._post_ctx.result["decision"])
        self.assertEqual(card.payload["source"], "watchdog-token")
        for body in ({"condition": "no message"}, {"condition": "bad/one", "message": "x"},
                     {"condition": "wedged_gate", "state": "later"}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                http_post(Request(body), self.service, None, None)
        request = Request({"condition": "wedged_gate", "state": "cleared"})
        http_post(request, self.service, None, None)
        self.assertEqual(request._post_ctx.result["withdrawn"], 1)

    def test_kinds_are_the_blocked_tier_set(self):
        self.assertEqual(frozenset(KINDS), SYSTEM_HEALTH_DECISION_KINDS)

    def test_built_in_cards_say_why_no_automatic_action_is_safe(self):
        self.red()
        self.pager.sweep(self.now)
        (gate,) = cards(self.graph, DEPLOY_GATE_RED)
        self.assertIsNone(gate.payload["recovery_action"])
        self.assertIn("code fix", gate.payload["no_action_reason"])
        self.assertEqual(gate.payload["options"], ["acknowledge"])
        paged = page_condition(self.service, "low_disk", message="[low_disk] 3 GiB free", source="infra-watchdog",
                               no_action_reason="deleting data is destructive; a person chooses")
        card = self.graph.require(paged["decision"])
        self.assertEqual(card.payload["options"], ["acknowledge"])
        self.assertIsNone(card.payload["recovery_action"])
        self.assertIn("No automatic action: deleting data is destructive", card.payload["why_now"])
        with self.assertRaises(ServiceError) as refused:
            self.service.answer_decision(decision_id=card.id, choice="approve_action", approver="brian")
        self.assertEqual(refused.exception.code, "decision.choice_invalid")

    def test_a_condition_with_an_action_offers_approval_and_runs_it_once(self):
        ran = []
        action = {"name": "nightly_gate.rerun", "summary": "Run the gate again.", "args": {"commit": "c" * 40}}
        paged = page_condition(self.service, "gate_error", message="[gate_error] did not complete",
                               source="nightly-gate", recovery_action=action)
        card = self.graph.require(paged["decision"])
        self.assertEqual(card.payload["options"], ["acknowledge", "approve_action"])
        recorded = card.payload["recovery_action"]
        self.assertEqual(recorded["digest"], normalize_action(action)["digest"])
        self.assertIn("Recovery action on approval: Run the gate again.", card.payload["why_now"])
        with mock.patch.dict(RECOVERY_ACTIONS, {"nightly_gate.rerun": f"{__name__}:_fake_action"}):
            _FAKE_RUNS.clear()
            result = self.service.answer_decision(decision_id=card.id, choice="approve_action", approver="brian")
            self.assertEqual(_FAKE_RUNS, [{"commit": "c" * 40}])
            self.assertEqual(result["effect"], {"ok": True})
            with self.assertRaises(ServiceError) as refused:
                self.service.answer_decision(decision_id=card.id, choice="approve_action", approver="brian")
            self.assertEqual(refused.exception.code, "decision.already_answered")
            self.assertEqual(len(_FAKE_RUNS), 1)
        events = [node.payload for _, node in self.graph.neighbors(card.id, edge_type="produced", direction="out")]
        self.assertEqual([event["kind"] for event in events], [ACTION_APPROVED_EVENT, ACTION_APPLIED_EVENT])
        self.assertEqual((events[0]["approver"], events[1]["outcome"]), ("brian", "applied"))
        self.assertEqual([item["choice"] for item in self.answers(card)], ["approve_action"])

    def test_a_tampered_action_or_unknown_action_name_is_refused(self):
        action = {"name": "nightly_gate.rerun", "summary": "Run the gate again.", "args": {"commit": "c" * 40}}
        paged = page_condition(self.service, "gate_error", message="x", source="nightly-gate", recovery_action=action)
        card = self.graph.require(paged["decision"])
        tampered = {**card.payload, "recovery_action": {**card.payload["recovery_action"], "args": {"commit": "d" * 40}}}
        with self.assertRaises(ServiceError) as refused:
            approve_action(self.service, decision=mock.Mock(id=card.id, payload=tampered),
                           choice="approve_action", approver="brian")
        self.assertEqual(refused.exception.code, "system_health.action_digest_mismatch")
        self.assertEqual(self.answers(card), [])
        with self.assertRaises(ValueError):
            page_condition(self.service, "other", message="x", source="watchdog",
                           recovery_action={"name": "rm -rf", "summary": "no", "args": {}})

    def test_http_post_carries_the_recovery_action_and_the_reason(self):
        class Ctx:
            def __init__(self, body): self.body, self.actor, self.result = body, "watchdog-token", None
        class Request:
            def __init__(self, body): self._post_ctx = Ctx(body)
        request = Request({"condition": "serve_hung", "message": "[serve_hung] killed pid 4", "recovery_action": None,
                           "no_action_reason": "the watchdog already killed it"})
        http_post(request, self.service, None, None)
        card = self.graph.require(request._post_ctx.result["decision"])
        self.assertEqual(card.payload["no_action_reason"], "the watchdog already killed it")
        with self.assertRaises(ValueError):
            http_post(Request({"condition": "x", "message": "m", "recovery_action": {"name": "nope"}}),
                      self.service, None, None)


_FAKE_RUNS: list = []


def _fake_action(service, args):
    _FAKE_RUNS.append(dict(args))
    return {"ok": True}


if __name__ == "__main__":
    unittest.main()
