"""Mission approval cards that can no longer be answered are withdrawn.

Hermetic: the native graph fixture and a constructed MissionService. No
model, git or network.
"""
from __future__ import annotations

import unittest
from unittest import mock

from datetime import datetime, timedelta, timezone

from agentos import approval_binding, brain_trust, stale_owner_cards
from agentos.ids import ulid
from tests.factories import NativeGraphCase


class StaleOwnerCardsTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def mission(self, *, row=True, goal="ship the thing"):
        payload = {"goal": goal, "engine": "stub", "repository": {"root": "/repo"}}
        if row:
            return super().mission(ulid(), goal=goal, payload=payload)
        return self.graph.put_node("Mission", payload, {"creator": "oracle"})

    def card(self, *targets, kind="mission_approval", options=("approve", "reject")):
        payload = {"title": "Approve mission: ship the thing", "options": list(options)}
        if kind is not None:
            payload["kind"] = kind
        decision = self.graph.put_node("Decision", payload, {"creator": "agentos"})
        for target in targets:
            self.graph.put_edge(decision.id, target.id, "decides")
        return decision

    def answers(self, decision):
        return [node for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]

    def open_ids(self):
        return {entry["decision_id"] for entry in self.service.open_decisions()}

    def test_a_card_whose_mission_has_no_record_is_withdrawn_once(self):
        mission = self.mission(row=False)
        card = self.card(mission)
        legacy = self.card(mission, kind=None)
        before = self.graph.require(mission.id)
        self.assertLessEqual({card.id, legacy.id}, self.open_ids())
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [
            {"decision_id": legacy.id, "mission_id": mission.id, "reason": "mission_missing"},
            {"decision_id": card.id, "mission_id": mission.id, "reason": "mission_missing"},
        ])
        for decision in (card, legacy):
            (answer,) = self.answers(decision)
            self.assertEqual(answer.payload, {"choice": "withdrawn", "reason": "mission_missing",
                                              "approver": "agentos"})
            self.assertEqual(answer.provenance["creator"], "agentos")
        self.assertFalse({card.id, legacy.id} & self.open_ids())
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [])
        self.assertEqual([len(self.answers(card)), len(self.answers(legacy))], [1, 1])
        self.assertEqual(self.graph.require(mission.id), before)
        self.assertIsNone(self.service._maybe_mission_row(mission.id))

    def test_a_replaced_card_or_mission_is_withdrawn_as_authority_replaced(self):
        mission = self.mission()
        old_card = self.card(mission)
        new_card = self.card(mission)
        self.graph.put_edge(new_card.id, old_card.id, "supersedes")
        old_mission = self.mission(goal="first draft")
        new_mission = self.mission(goal="second draft")
        self.graph.put_edge(new_mission.id, old_mission.id, "supersedes")
        replaced_card = self.card(old_mission)
        rows = {node.id: self.service._maybe_mission_row(node.id)
                for node in (mission, old_mission, new_mission)}
        self.assertLessEqual({old_card.id, replaced_card.id}, self.open_ids())
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [
            {"decision_id": replaced_card.id, "mission_id": old_mission.id, "reason": "authority_replaced"},
            {"decision_id": old_card.id, "mission_id": mission.id, "reason": "authority_replaced"},
        ])
        open_ids = self.open_ids()
        self.assertNotIn(old_card.id, open_ids)
        self.assertNotIn(replaced_card.id, open_ids)
        self.assertIn(new_card.id, open_ids)
        self.assertEqual(self.answers(new_card), [])
        for decision in (old_card, replaced_card):
            (answer,) = self.answers(decision)
            self.assertEqual(answer.payload["choice"], "withdrawn")
            self.assertEqual(answer.payload["approver"], "agentos")
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [])
        self.assertEqual(rows, {node.id: self.service._maybe_mission_row(node.id)
                                for node in (mission, old_mission, new_mission)})

    def test_live_answered_unreadable_and_other_cards_stay_open(self):
        current = self.card(self.mission())
        unreadable_mission = self.mission(row=False)
        unreadable = self.card(unreadable_mission)
        missing = self.mission(row=False)
        answered = self.card(missing)
        owner = self.graph.put_node("Answer", {"choice": "reject", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(owner.id, answered.id, "answers")
        merge_blocked = self.card(missing, kind="auto_merge_blocked", options=("acknowledge",))
        authorization = self.card(missing, kind="operator_brain.authorization",
                                  options=("approve", "reject"))
        no_approve = self.card(missing, kind=None, options=("acknowledge",))
        untargeted = self.card()
        two_missions = self.card(missing, self.mission(row=False))
        kept = [current, unreadable, merge_blocked, authorization, no_approve, untargeted, two_missions]
        real = self.service._maybe_mission_row

        def lookup(mission_id):
            if mission_id == unreadable_mission.id:
                raise RuntimeError("fixture read failure")
            return real(mission_id)

        with mock.patch.object(self.service, "_maybe_mission_row", side_effect=lookup):
            self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [])
        self.assertEqual([self.answers(card) for card in kept], [[] for _ in kept])
        self.assertEqual([node.id for node in self.answers(answered)], [owner.id])
        self.assertLessEqual({card.id for card in kept if card is not untargeted}, self.open_ids())

    def test_a_card_answered_meanwhile_is_not_withdrawn(self):
        card = self.card(self.mission(row=False))
        owner = self.graph.put_node("Answer", {"choice": "approve", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(owner.id, card.id, "answers")
        self.assertFalse(stale_owner_cards._stale_approval_withdraw(self.graph, card, "mission_missing"))
        self.assertEqual([node.id for node in self.answers(card)], [owner.id])

    def test_a_service_without_a_graph_has_nothing_to_sweep(self):
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(object()), [])



class DeadBrainCardsTest(NativeGraphCase):
    """Owner-only Brain cards nobody can act on are withdrawn; live ones stay."""

    HOUR_LATER = datetime.now(timezone.utc) + timedelta(hours=2)
    LATER = datetime.now(timezone.utc) + timedelta(days=4)

    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def mission(self, state):
        mission = super().mission(ulid(), goal="ship", payload={"engine": "stub",
            "repository": {"root": "/repo"}})
        if state == "CANCELLED":
            self.advance(mission.id, ("CANCELLED", "cancel"))
        elif state in {"FAILED", "MERGED"}:
            self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                         ("FAILED", "provider_failed"))
            if state == "MERGED":
                self.advance(mission.id, ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"))
        return mission

    def card(self, kind, *, bound=True, options=("authorize", "reject"), **payload):
        body = {"kind": kind, "title": "Brain card", "options": list(options), **payload}
        if bound:
            body[approval_binding.BINDING_FIELD] = approval_binding.issue(
                approval_binding.action_digest({"kind": kind, **payload}))
        return self.graph.put_node("Decision", body, {"creator": brain_trust.OPERATOR_ACTOR})

    def review(self, action_class, **kwargs):
        return self.card(brain_trust.RATIFICATION_KIND, options=("ratify", "reverse"),
                         action_class=action_class, **kwargs)

    def answers(self, decision):
        return [node for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]

    def test_each_dead_card_is_withdrawn_once_with_its_reason(self):
        planning = self.review(brain_trust.CLASS_PLAN_QUEUED)
        cancelled = self.mission("CANCELLED")
        settled = self.card(brain_trust.AUTHORIZATION_KIND, action="retry_pipeline",
                            target={"mission_id": cancelled.id})
        expired = self.review(brain_trust.CLASS_RETRY)
        legacy = self.card(brain_trust.AUTHORIZATION_KIND, bound=False, action="reply",
                           target={"conversation_id": "conv-old"})
        autopilot = self.card("operator_brain.goal_delegation")
        mission_row = self.service._maybe_mission_row(cancelled.id)
        self.assertEqual(stale_owner_cards.withdraw_dead_brain_cards(self.service), [
            {"decision_id": settled.id, "mission_id": cancelled.id, "reason": "mission_settled"},
        ], "a fresh planning review stays open so the owner can reverse it")
        self.assertEqual(stale_owner_cards.withdraw_dead_brain_cards(self.service, now=self.HOUR_LATER), [
            {"decision_id": planning.id, "mission_id": None, "reason": "review_window_passed"},
        ])
        self.assertEqual(sorted(map(str, stale_owner_cards.withdraw_dead_brain_cards(
            self.service, now=self.LATER))), sorted(map(str, [
                {"decision_id": autopilot.id, "mission_id": None, "reason": "approval.expired"},
                {"decision_id": legacy.id, "mission_id": None, "reason": "card_lifetime_passed"},
                {"decision_id": expired.id, "mission_id": None, "reason": "approval.expired"},
            ])))
        for decision in (planning, settled, expired, legacy, autopilot):
            (answer,) = self.answers(decision)
            self.assertEqual((answer.payload["choice"], answer.payload["approver"],
                              answer.provenance["creator"]), ("withdrawn", "agentos", "agentos"))
        self.assertEqual(stale_owner_cards.withdraw_dead_brain_cards(self.service, now=self.LATER), [])
        self.assertEqual(self.service._maybe_mission_row(cancelled.id), mission_row)

    def test_live_and_unreadable_cards_stay_open(self):
        failed = self.mission("FAILED")
        ready = self.mission("SPEC_READY")
        unreadable = self.mission("CANCELLED")
        kept = [
            self.review(brain_trust.CLASS_RETRY),
            self.review(brain_trust.CLASS_PLAN_QUEUED),
            self.card(brain_trust.AUTHORIZATION_KIND, target={"mission_id": failed.id}),
            self.card(brain_trust.AUTHORIZATION_KIND, target={"mission_id": ready.id}),
            self.card(brain_trust.AUTHORIZATION_KIND, target={"mission_id": unreadable.id}),
            self.card("operator_brain.goal_delegation"),
            self.card(brain_trust.AUTHORIZATION_KIND, bound=False, action="reply"),
            self.card("operator_attention", bound=False, options=("acknowledge",)),
        ]
        real = self.service._maybe_mission_row

        def lookup(mission_id):
            if mission_id == unreadable.id:
                raise RuntimeError("fixture read failure")
            return real(mission_id)

        with mock.patch.object(self.service, "_maybe_mission_row", side_effect=lookup):
            self.assertEqual(stale_owner_cards.withdraw_dead_brain_cards(self.service), [],
                             "an unreadable Needs you withdraws nothing")
        unreadable_card = kept.pop(4)
        self.assertEqual(stale_owner_cards.withdraw_dead_brain_cards(self.service), [
            {"decision_id": unreadable_card.id, "mission_id": unreadable.id, "reason": "mission_settled"}],
            "once readable, only the settled Build's card goes")
        self.assertEqual([self.answers(card) for card in kept], [[] for _ in kept])

    def test_the_housekeeping_sweep_includes_dead_brain_cards(self):
        merged = self.mission("MERGED")
        card = self.card(brain_trust.AUTHORIZATION_KIND, target={"mission_id": merged.id})
        self.assertEqual(stale_owner_cards.withdraw_unanswerable(self.service), [
            {"decision_id": card.id, "mission_id": merged.id, "reason": "mission_settled"}])

class HousekeepingWiringTest(unittest.TestCase):
    def test_housekeeping_runs_the_sweep_and_survives_its_failure(self):
        from agentos import server
        service = object()
        with mock.patch.object(server, "database_cost_check"), \
                mock.patch.object(server, "nightly_full_gate"), \
                mock.patch.object(server, "reclaim_settled_redelivery_worktrees"), \
                mock.patch.object(server, "refresh_stale_specs"), \
                mock.patch.object(stale_owner_cards, "withdraw_unanswerable") as sweep, \
                mock.patch.object(server, "fly_housekeeping", return_value={"stopped": []}) as fly:
            self.assertEqual(server._housekeeping(service), {"stopped": []})
            sweep.assert_called_once_with(service)
            sweep.side_effect = RuntimeError("fixture failure")
            with mock.patch("traceback.print_exc") as printed:
                self.assertEqual(server._housekeeping(service), {"stopped": []})
            printed.assert_called_once_with()
            self.assertEqual(sweep.call_count, 2)
            self.assertEqual([call.args for call in fly.call_args_list], [(service,), (service,)])


if __name__ == "__main__":
    unittest.main()
