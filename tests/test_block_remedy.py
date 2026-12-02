"""A review block arrives with a drafted remedy; approving runs it once.

Hermetic: a disposable PostgreSQL project, a recording notification channel, and
a recorded ``reply`` in place of the planner. No model, git or network.
"""
from __future__ import annotations

import unittest
from unittest import mock

from agentos import block_remedy, brain_trust, incidents
from agentos.attention import Notifier
from agentos.errors import ServiceError
from agentos.ids import content_digest
from agentos.system_health import OPERATOR_ATTENTION, cards as health_cards
from agentos.workflow import COMMAND_TRIGGERS
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())

BLOCKED = "overseer blocked: criterion_unverified.1: tests/test_x.py was never run;drift: README unchanged"


class Channel:
    channel_id = "test"

    def __init__(self):
        self.decisions, self.notifications = [], []

    def deliver(self, node):
        self.decisions.append(dict(node.payload))
        return {"ok": True}

    def deliver_notification(self, notification):
        self.notifications.append(dict(notification))
        return {"ok": True}


class BlockRemedyTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.channel = Channel()
        self.service.notifier = Notifier(self.graph, channels=[self.channel])
        self.replies = []
        self.service.reply = self._reply
        self.addCleanup(lambda: self.service.notifier.close())

    def _reply(self, *, conversation_id, message, actor="brian", **_):
        self.replies.append({"conversation_id": conversation_id, "message": message, "actor": actor})
        return {"state": "SPEC_READY", "conversation_id": conversation_id + "-next", "mission_id": "m-next"}

    def mission(self, *, with_review=True, conversation="conv-1"):
        if conversation is not None and self.graph.get(conversation) is None:
            self.graph.put_node("Conversation", {"engine": "stub", "turns": []}, {"creator": "oracle"},
                                node_id=conversation)
        mission_id = f"mission-{len(self.graph.nodes_of_type('Mission', limit=1000))}"
        self.workflow.create(self.graph.scope, self.graph.project, mission_id=mission_id, goal="ship the thing",
                             key=mission_id, conversation_id=conversation, mission_payload={
                                 "goal": "ship the thing", "engine": "stub", "repository": {"root": "/repo"}})
        mission = self.graph.require(mission_id)
        run = self.graph.put_node("Run", {"engine": "stub"}, {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        if with_review:
            review = self.graph.put_node("Review", {"approve": False, "reviewer_engine": "codex",
                "blockers": ["criterion_unverified.1: tests/test_x.py was never run"],
                "drift_reasons": ["README unchanged"]}, {"creator": "overseer"})
            self.graph.put_edge(run.id, review.id, "reviewed_by")
        self.advance(mission.id, ("APPROVED", "approve"))
        self.advance(mission.id, ("RUNNING", "launch"), run_id=run.id)
        return mission.id, run.id

    def block(self, mission_id, *, state="FAILED"):
        steps = [("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin")]
        steps.append((state, "overseer_blocked" if state == "FAILED" else "fix_exhausted"))
        for target, trigger in steps:
            apply = self.service._command if trigger in COMMAND_TRIGGERS else self.service._observe
            apply(mission_id, target, trigger=trigger, blocked=BLOCKED if target == state else None)

    def card(self, mission_id):
        return block_remedy.open_card(self.graph, mission_id)

    def flush(self):
        import time
        return self.service.notifier.flush_due_digests(now=time.time() + 3600)

    def events(self, run_id, kind):
        return [node.payload for _, node in self.graph.neighbors(run_id, edge_type="produced", direction="out")
                if node.payload.get("kind") == kind]

    def test_a_review_block_offers_one_card_with_the_drafted_remedy(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        self.assertIsNotNone(card)
        self.assertEqual(card.payload["options"], ["approve_remedy", "reject", "escalate"])
        remedy = card.payload["remedy"]
        self.assertEqual(remedy["action"], "reply")
        self.assertEqual(remedy["conversation_id"], "conv-1")
        self.assertEqual(remedy["findings"], ["README unchanged",
                                              "criterion_unverified.1: tests/test_x.py was never run"])
        self.assertIn("1. README unchanged", remedy["message"])
        self.assertEqual(card.payload["remedy_digest"], block_remedy.remedy_digest(remedy))
        (proposed,) = self.events(run_id, block_remedy.EVENT_PROPOSED)
        self.assertEqual(card.payload["draft_id"], self.graph.require(card.payload["draft_id"]).id)
        self.assertEqual(proposed["remedy_digest"], card.payload["remedy_digest"])
        self.assertIn("Approving runs one corrective replan", card.payload["why_now"])
        # The queued state notification names the draft; the card itself is pushed once.
        (receipt,) = [node for node in self.graph.nodes_of_type("Receipt", limit=50)
                      if node.payload.get("effect") == "state_notification"]
        self.assertIn(f"Remedy drafted ({card.payload['draft_id']})", receipt.payload["body"])
        self.flush()
        self.assertEqual([item["kind"] for item in self.channel.decisions], [block_remedy.KIND])
        # Offering again for the same block returns the same card.
        self.assertEqual(block_remedy.offer(self.service, mission_id).id, card.id)
        self.assertEqual(len(block_remedy.cards(self.graph, mission_id)), 1)

    def test_a_review_infrastructure_block_gets_no_replan_card(self):
        """2026-10-30: a stale transport pin drew a corrective re-plan card."""
        from agentos.overseer import GateOutcome
        mission_id, run_id = self.mission(with_review=False)
        review = self.graph.put_node("Review", {"approve": False, "reviewer_engine": "claude",
            "outcome": GateOutcome.TRANSPORT_UNAVAILABLE.value,
            "blockers": ["overseer.review_failed:all_reviewers_failed"]}, {"creator": "overseer"})
        self.graph.put_edge(run_id, review.id, "reviewed_by")
        self.block(mission_id)
        self.assertIsNone(self.card(mission_id))
        self.assertIsNone(block_remedy.offer(self.service, mission_id))

    def draft_review(self, criteria, blockers, findings, drift=()):
        mission = self.graph.put_node("Mission", {"success_criteria": criteria}, {"creator": "oracle"})
        run = self.graph.put_node("Run", {}, {"creator": "agentos"})
        review = self.graph.put_node("Review", {"approve": False, "reviewer_engine": "codex",
            "blockers": blockers, "drift_reasons": list(drift), "findings": findings},
            {"creator": "overseer"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return block_remedy.draft(self.graph, mission.id,
            {"run_id": run.id, "conversation_id": "conv-1", "state": "FAILED"})

    def test_criterion_block_quotes_the_named_criterion_and_review_finding(self):
        criteria = ["Keep existing behavior", "Show the exact corrective action"]
        remedy = self.draft_review(criteria, ["criterion_unverified.2"], ["The action is missing"])
        self.assertEqual(remedy["findings"],
                         [f'criterion_unverified.2: "{criteria[1]}"', "The action is missing"])
        self.assertIn(f'"{criteria[1]}"', remedy["message"])
        self.assertIn("The action is missing", remedy["message"])

    def test_out_of_range_criterion_labels_stay_unchanged(self):
        remedy = self.draft_review(["One criterion"], ["criterion_unverified.2"], [])
        self.assertEqual(remedy["findings"], ["criterion_unverified.2"])
        self.assertIn("1. criterion_unverified.2\n", remedy["message"])

    def test_review_findings_are_deduplicated_and_bounded_after_blockers(self):
        long_finding = "x" * 450
        remedy = self.draft_review([], ["blocker"],
            ["", None, "blocker", long_finding, long_finding] + [f"finding {i}" for i in range(15)],
            drift=["drift"])
        self.assertEqual(remedy["findings"][:3], ["drift", "blocker", long_finding[:400]])
        self.assertEqual(len(remedy["findings"]), 12)
        self.assertTrue(all(len(item) <= 400 for item in remedy["findings"]))
        self.assertEqual(len(set(remedy["findings"])), len(remedy["findings"]))

    def test_criterion_drift_quotes_and_bounds_the_criterion(self):
        remedy = self.draft_review(["a" * 450], [], [], drift=["criterion_unverified.1: missing proof"])
        self.assertEqual(remedy["findings"],
                         [('criterion_unverified.1: missing proof: "' + "a" * 450 + '"')[:400]])

    def test_a_failure_that_is_not_a_block_gets_no_card(self):
        mission_id, _ = self.mission()
        self.service._observe(mission_id, "FAILED", trigger="provider_failed", blocked="engine died")
        self.assertIsNone(self.card(mission_id))
        self.assertEqual(self.channel.decisions, [])

    def test_approve_runs_the_corrective_reply_once_as_the_approver(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        view = self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(self.replies, [{"conversation_id": "conv-1", "actor": "brian",
                                         "message": card.payload["remedy"]["message"]}])
        (answered,) = self.events(run_id, block_remedy.EVENT_ANSWERED)
        (applied,) = self.events(run_id, block_remedy.EVENT_APPLIED)
        self.assertEqual((answered["choice"], answered["approver"]), ("approve_remedy", "brian"))
        self.assertEqual((applied["outcome"], applied["result_state"]), ("replanned", "SPEC_READY"))
        self.assertIsNone(self.card(mission_id))
        with self.assertRaises(ServiceError) as refused:
            self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
        self.assertEqual(refused.exception.code, "decision.already_answered")
        self.assertEqual(len(self.replies), 1)

    def test_a_statement_timeout_is_retried_before_the_replan_counts_as_failed(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        canceled = type("QueryCanceled", (Exception,), {"sqlstate": "57014"})
        attempts = []

        def flaky(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise canceled("canceling statement due to statement timeout")
            return self._reply(**kwargs)
        self.service.reply = flaky
        with mock.patch.object(block_remedy, "_sleep") as slept:
            view = self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(len(attempts), 2)
        slept.assert_called_once_with(block_remedy.RETRY_DELAYS[0])
        (applied,) = self.events(run_id, block_remedy.EVENT_APPLIED)
        self.assertEqual(applied["outcome"], "replanned")

    def test_a_failed_replan_offers_a_fresh_card_that_never_auto_approves(self):
        # 2026-11-14: a statement timeout spent the approved card and the
        # mission sat blocked with no next step for two hours.
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)

        def broken(**_):
            raise RuntimeError("planner unavailable")
        self.service.reply = broken
        with mock.patch.object(block_remedy, "grant_covering") as covering, \
                self.assertRaises(RuntimeError):
            self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
        covering.assert_not_called()
        (applied,) = self.events(run_id, block_remedy.EVENT_APPLIED)
        self.assertEqual(applied["outcome"], "failed")
        fresh = self.card(mission_id)
        self.assertIsNotNone(fresh)
        self.assertNotEqual(fresh.id, card.id)
        self.assertEqual(fresh.payload["remedy_digest"], card.payload["remedy_digest"])

    def test_a_failed_replan_spools_an_incident_even_when_the_event_write_fails(self):
        # 2026-11-14: a remedy write failed on a statement timeout and was only
        # logged; the spool needs no database, so it records the failure first.
        canceled = type("QueryCanceled", (Exception,), {})
        original = block_remedy._event

        def event(service, row, kind, detail):
            if kind == block_remedy.EVENT_APPLIED:
                raise canceled("canceling statement due to statement timeout")
            return original(service, row, kind, detail)
        for event_fails in (False, True):
            with self.subTest(event_fails=event_fails):
                mission_id, _ = self.mission()
                self.block(mission_id)
                card = self.card(mission_id)
                self.service.reply = mock.Mock(side_effect=RuntimeError("planner unavailable"))
                expected = canceled if event_fails else RuntimeError
                with mock.patch.object(block_remedy, "_event", side_effect=event if event_fails else original), \
                        self.assertRaises(expected):
                    self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
                (row,) = [row for row in incidents.ledger(self.service.state_root)
                          if row["last_mission_id"] == mission_id]
                self.assertEqual((row["component"], row["cause"]), ("remedy_apply", "RuntimeError"))
                self.assertIn("planner unavailable", row["last_detail"])

    def test_a_changed_draft_is_refused_before_anything_runs(self):
        mission_id, _ = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        tampered = {**card.payload, "remedy": {**card.payload["remedy"], "message": "do something else"}}
        fake = mock.Mock(id=card.id, payload=tampered)
        with self.assertRaises(ServiceError) as refused:
            block_remedy.answer(self.service, decision=fake, mission_id=mission_id,
                                choice="approve_remedy", approver="brian")
        self.assertEqual(refused.exception.code, "block_remedy.digest_mismatch")
        self.assertEqual(self.replies, [])
        self.assertIsNotNone(self.card(mission_id))

    def test_reject_records_the_choice_and_changes_nothing(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        self.service.answer_decision(decision_id=card.id, choice="reject", approver="brian")
        self.assertEqual(self.replies, [])
        self.assertEqual(self.service._mission_row(mission_id)["state"], "FAILED")
        (answered,) = self.events(run_id, block_remedy.EVENT_ANSWERED)
        self.assertEqual(answered["choice"], "reject")
        self.assertEqual(self.events(run_id, block_remedy.EVENT_APPLIED), [])
        self.assertIsNone(self.card(mission_id))

    def test_withdraw_closes_the_open_card_once_without_sending_a_reply(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        answer = block_remedy.withdraw(self.service, mission_id, corrective_reply="reply-job-123")
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertIn("reply-job-123", answer.payload["reason"])
        self.assertIsNone(self.card(mission_id))
        self.assertIsNone(block_remedy.withdraw(self.service, mission_id, corrective_reply="reply-job-123"))
        answers = self.graph.neighbors(card.id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertEqual(len(self.events(run_id, block_remedy.EVENT_ANSWERED)), 1)
        self.assertEqual(self.replies, [])
        self.assertEqual(self.service._mission_row(mission_id)["state"], "FAILED")

    def test_withdraw_without_an_open_card_writes_nothing(self):
        mission_id, run_id = self.mission()
        self.assertIsNone(block_remedy.withdraw(self.service, mission_id, corrective_reply="reply-job-123"))
        self.assertEqual(self.events(run_id, block_remedy.EVENT_ANSWERED), [])
        self.assertEqual(self.replies, [])

    def test_escalate_pages_the_owner_with_the_draft_and_offers_it_again_on_approval(self):
        mission_id, run_id = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        self.flush()  # the remedy card reaches the device before the owner answers it
        result = self.service.answer_decision(decision_id=card.id, choice="escalate", approver="brian")
        self.assertEqual(result["paged"]["status"], "paged")
        page = self.graph.require(result["paged"]["decision"])
        self.assertEqual(page.payload["kind"], OPERATOR_ATTENTION)
        self.assertEqual(page.payload["source"], block_remedy.KIND)
        self.assertIn(card.payload["draft_id"], page.payload["why_now"])
        self.assertEqual(page.payload["options"], ["acknowledge", "approve_action"])
        self.assertEqual(page.payload["recovery_action"]["name"], block_remedy.REOFFER_ACTION)
        (escalated,) = self.events(run_id, block_remedy.EVENT_ESCALATED)
        self.assertEqual(escalated["page"], page.id)
        self.assertEqual(self.replies, [])
        self.assertIsNone(self.card(mission_id))
        self.flush()
        self.assertEqual([item["kind"] for item in self.channel.decisions],
                         [block_remedy.KIND, OPERATOR_ATTENTION])  # the remedy card, then the page
        # Approving the page's action offers a fresh remedy card for the same block.
        reoffer = self.service.answer_decision(decision_id=page.id, choice="approve_action", approver="brian")
        self.assertEqual(reoffer["effect"]["status"], "offered")
        fresh = self.card(mission_id)
        self.assertIsNotNone(fresh)
        self.assertNotEqual(fresh.id, card.id)
        self.assertEqual(fresh.payload["remedy_digest"], card.payload["remedy_digest"])

    def test_a_mission_that_moved_on_refuses_the_stale_approval(self):
        mission_id, _ = self.mission()
        self.block(mission_id)
        card = self.card(mission_id)
        self.service._set_blocked(mission_id, "overseer blocked: a different finding")
        with self.assertRaises(ServiceError) as refused:
            self.service.answer_decision(decision_id=card.id, choice="approve_remedy", approver="brian")
        self.assertEqual(refused.exception.code, "block_remedy.episode_changed")
        self.assertEqual(self.replies, [])

    def test_a_new_block_withdraws_the_old_card_and_offers_a_new_one(self):
        mission_id, _ = self.mission()
        self.block(mission_id)
        first = self.card(mission_id)
        self.service._set_blocked(mission_id, "overseer blocked: a different finding")
        second = block_remedy.offer(self.service, mission_id)
        self.assertNotEqual(first.id, second.id)
        answers = [node.payload["choice"] for _, node in
                   self.graph.neighbors(first.id, edge_type="answers", direction="in")]
        self.assertEqual(answers, ["withdrawn"])
        self.assertNotEqual(second.payload["episode"], first.payload["episode"])
        # The recorded binding review stays the evidence; the reason only keys the episode.
        self.assertEqual(second.payload["findings"], first.payload["findings"])

    def test_without_a_conversation_there_is_no_corrective_path_and_no_card(self):
        mission_id, _ = self.mission(conversation=None)
        self.block(mission_id)
        self.assertIsNone(self.card(mission_id))

    def _grant(self, *, repo_root="/repo", use_limit=1):
        grant = self.graph.put_node("Decision", {"kind": brain_trust.RATIFICATION_GRANT_KIND,
            "scope": {"action_class": brain_trust.CLASS_CORRECTIVE_REPLY, "repo_root": repo_root},
            "use_limit": use_limit}, {"creator": "brian"})
        answer = self.graph.put_node("Answer", {"choice": "grant", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(answer.id, grant.id, "answers")
        return grant

    def test_a_standing_corrective_reply_grant_auto_approves_within_its_use_limit(self):
        grant = self._grant(use_limit=1)
        with mock.patch.object(brain_trust, "grant_active", return_value=True), \
                mock.patch.object(block_remedy, "_start_thread", new=lambda target: target()):
            mission_id, run_id = self.mission()
            self.block(mission_id)
            card = block_remedy.cards(self.graph, mission_id)[0]
            answers = [node.payload for _, node in
                       self.graph.neighbors(card.id, edge_type="answers", direction="in")]
            self.assertEqual([(a["choice"], a["approver"], a["grant_id"]) for a in answers],
                             [("approve_remedy", block_remedy.GRANT_APPROVER, grant.id)])
            self.assertEqual(len(self.replies), 1)
            self.assertEqual(self.replies[0]["actor"], block_remedy.GRANT_APPROVER)
            uses = [node.payload for _, node in
                    self.graph.neighbors(grant.id, edge_type="receipt_of", direction="in")]
            self.assertEqual([(u["effect"], u["decision"]) for u in uses],
                             [(block_remedy.GRANT_USE_EFFECT, card.id)])
            self.assertEqual(self.channel.decisions, [])  # answered: never pushed as a question
            # The one use is spent: the next block asks the owner.
            other, _ = self.mission()
            self.block(other)
            self.assertIsNotNone(self.card(other))
            self.assertEqual(len(self.replies), 1)

    def test_a_grant_for_another_repository_or_class_does_not_cover_the_remedy(self):
        self._grant(repo_root="/elsewhere")
        retry = self.graph.put_node("Decision", {"kind": brain_trust.RATIFICATION_GRANT_KIND,
            "scope": {"action_class": "retry", "repo_root": "/repo"}, "use_limit": 5}, {"creator": "brian"})
        answer = self.graph.put_node("Answer", {"choice": "grant", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(answer.id, retry.id, "answers")
        with mock.patch.object(brain_trust, "grant_active", return_value=True):
            mission_id, _ = self.mission()
            self.block(mission_id)
        self.assertIsNotNone(self.card(mission_id))
        self.assertEqual(self.replies, [])

    def test_an_inactive_exact_scope_grant_does_not_cover_the_remedy(self):
        self._grant()
        with mock.patch.object(brain_trust, "grant_active", return_value=False):
            mission_id, _ = self.mission()
            self.block(mission_id)
        self.assertIsNotNone(self.card(mission_id))
        self.assertEqual(self.replies, [])

    def test_digest_binds_exactly_the_drafted_action(self):
        remedy = {"action": "reply", "mission_id": "m", "conversation_id": "c", "message": "fix it",
                  "findings": ["x"], "summary": "ignored by the digest"}
        self.assertEqual(block_remedy.remedy_digest(remedy), content_digest(
            {"action": "reply", "mission_id": "m", "conversation_id": "c", "message": "fix it"}))
        self.assertNotEqual(block_remedy.remedy_digest(remedy),
                            block_remedy.remedy_digest({**remedy, "message": "fix it differently"}))


if __name__ == "__main__":
    unittest.main()
