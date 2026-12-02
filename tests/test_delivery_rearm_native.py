"""A red-gate-blocked automatic merge re-arms once per new main base, within the cap.

Owner ruling 2026-10-12. These tests drive the Driver's real observation
path (observe_draft_ready -> recovery card -> redrive -> merge_delivered)
against the disposable native delivery fixture of the Brain maintenance
suite; only the ``test_rearm_*`` cases of this module are collected.
"""

import unittest
from unittest import mock

from agentos import policy as policy_api
from agentos.ids import utc_now
from agentos.storage import delivery_request
from tests.test_brain_maintenance_native import MaintenanceNativeTest

REARM_LIMIT_KEY = "github.automerge_rearm_limit"


class RearmNativeTest(MaintenanceNativeTest):
    def observing(self, state):
        """Give the landing fixture's remote the read-only observation the Driver makes."""
        remote = self.service.remote_factory(None)
        remote.observe_pull_request = lambda record: {
            "state": "OPEN", "head_commit": record.head_commit, "closed_at": None, "merged_at": None,
            "mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "merge_commit": None}
        return mock.patch.object(self.service, "_delivery_poll_state", return_value=(None, None))

    def cards(self):
        return [node for _, node in self.graph.neighbors(self.core["mission_id"], edge_type="decides", direction="in")
                if node.type == "Decision" and node.payload.get("kind") == "delivery_recovery"]

    def run_events(self, kind):
        run_id = self.core["mission_id"] + "-run"
        return [node for _, node in self.graph.neighbors(run_id, edge_type="produced", direction="out")
                if node.type == "Event" and node.payload.get("kind") == kind]

    def settled_redrive(self):
        """Wait for the background re-drive; return its durable merge receipt and latest attempt."""
        self.assertTrue(delivery_request.settle_redrives(60))
        run_id = self.core["mission_id"] + "-run"
        return self.service._receipt_for(run_id, "merge"), self.attempt_history()[-1]

    def blocked_first_attempt(self, state):
        state["mode"] = "red"
        result = self.service.merge_delivered(self.core["mission_id"], automatic=True, delegated_by=self.owner)
        self.assertEqual(result["reason"], "delivery_attempt_recorded", result)
        self.assertEqual(self.attempt_history()[-1]["phase"], "aborted")
        self.assertEqual(state["calls"], ["gate"])
        self.assertEqual(len(self.cards()), 1)
        row = self.service._mission_row(self.core["mission_id"])
        self.assertEqual(row["state"], "DRAFT_READY")
        self.assertTrue(row["blocked_reason"], row)
        return self.cards()[0]

    def limit(self, value):
        original = policy_api.get_int
        return mock.patch.object(policy_api, "get_int",
                                 side_effect=lambda key: value if key == REARM_LIMIT_KEY else original(key))

    def assert_no_rearm_on_new_base(self, state, reason="delivery_recovery_already_recorded"):
        """Main moves and the gate would be green, yet no new card, gate run or merge happens."""
        with self.observing(state):
            state["mode"], state["base"] = "green", "d" * 40
            result = self.service.observe_draft_ready(self.core["mission_id"])
        self.assertEqual(result["reason"], reason, result)
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(state["calls"], ["gate"])

    def test_rearm_merges_on_new_base_with_full_trail(self):
        with self.landing_retries() as (state, _card):
            first = self.blocked_first_attempt(state)
            with self.observing(state):
                state["mode"], state["base"] = "green", "d" * 40
                result = self.service.observe_draft_ready(self.core["mission_id"])
                self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
                receipt, _attempt = self.settled_redrive()
            self.assertIsNotNone(receipt)
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "MERGED")
            self.assertEqual(state["calls"], ["gate", "gate", "push"])
            cards = self.cards()
            self.assertEqual(len(cards), 2)
            rearmed = next(card for card in cards if card.id != first.id)
            self.assertEqual(rearmed.payload["rearm"], {
                "base": "d" * 40, "count": 1, "limit": 3, "prior_card": first.id, "tried_bases": ["a" * 40]})
            self.assertIn("re-arms", rearmed.payload["why_now"])
            answers = self.graph.neighbors(rearmed.id, edge_type="answers", direction="in")
            self.assertEqual([node.payload["choice"] for _, node in answers], ["resume"])
            requested = [node for node in self.run_events("delivery.recovery_requested")
                         if node.payload.get("decision_id") == rearmed.id]
            self.assertEqual(len(requested), 1)
            self.assertIs(requested[0].payload["automatic_action"], True)
            self.assertEqual(requested[0].payload["rearm"]["count"], 1)
            markers = [node for node in self.run_events(delivery_request.REDRIVE)
                       if node.payload.get("decision_id") == rearmed.id]
            self.assertEqual(len(markers), 1)

    def test_rearm_waits_without_base_movement(self):
        with self.landing_retries() as (state, _card):
            self.blocked_first_attempt(state)
            with self.observing(state):
                state["mode"] = "green"
                result = self.service.observe_draft_ready(self.core["mission_id"])
            self.assertEqual(result["reason"], "delivery_recovery_already_recorded", result)
            self.assertEqual(len(self.cards()), 1)
            self.assertEqual(state["calls"], ["gate"])
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "DRAFT_READY")

    def test_rearm_stops_at_the_cap(self):
        with self.landing_retries() as (state, _card), self.limit(1):
            first = self.blocked_first_attempt(state)
            with self.observing(state):
                state["base"] = "d" * 40
                result = self.service.observe_draft_ready(self.core["mission_id"])
                self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
                receipt, attempt = self.settled_redrive()
                self.assertIsNone(receipt)
                self.assertEqual(attempt["phase"], "aborted")
                self.assertNotEqual(attempt["decision_id"], first.id)
                self.assertTrue(self.service._mission_row(self.core["mission_id"])["blocked_reason"])
                self.assertEqual(state["calls"], ["gate", "gate"])
                self.assertEqual(len(self.cards()), 2)
                state["mode"], state["base"] = "green", "e" * 40
                result = self.service.observe_draft_ready(self.core["mission_id"])
            self.assertEqual(result["reason"], "delivery_recovery_already_recorded", result)
            self.assertEqual(len(self.cards()), 2)
            self.assertEqual(state["calls"], ["gate", "gate"])
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "DRAFT_READY")

    def test_rearm_zero_limit_keeps_the_one_shot_rule(self):
        with self.landing_retries() as (state, _card), self.limit(0):
            self.blocked_first_attempt(state)
            self.assert_no_rearm_on_new_base(state)

    def test_rearm_spent_cap_queues_one_gate_reissue_on_own_conversation(self):
        from agentos import gate_reissue
        from agentos.storage.job_views import JobViews
        with self.landing_retries() as (state, _card), self.limit(1):
            first_card = self.blocked_first_attempt(state)
            with self.observing(state):
                state['base'] = 'd' * 40
                first = self.service.observe_draft_ready(self.core['mission_id'])
                self.assertEqual(first['reason'], 'delivery_automatic_redrive', first)
                receipt, attempt = self.settled_redrive()
                self.assertIsNone(receipt)
                self.assertEqual(attempt['phase'], 'aborted')
                self.assertNotEqual(attempt['decision_id'], first_card.id)
                self.assertTrue(self.service._mission_row(self.core['mission_id'])['blocked_reason'])
                state['base'] = 'e' * 40
                with mock.patch.object(self.service, 'submit_spec', side_effect=AssertionError('submit_spec')):
                    result = self.service.observe_draft_ready(self.core['mission_id'])
                    repeated = self.service.observe_draft_ready(self.core['mission_id'])
            self.assertIn('gate_reissue', result)
            self.assertNotIn('gate_reissue', repeated)
            markers = self.run_events(gate_reissue.REQUESTED)
            self.assertEqual(len(markers), 1)
            job_id = result['gate_reissue']['job_id']
            self.assertEqual(markers[0].payload['job_id'], job_id)
            job = JobViews(self.graph, self.graph.blobs).read(job_id)
            self.assertEqual((job['kind'], job['status']), ('reply', 'queued'))
            self.assertEqual(job['association'], {'type': 'conversation', 'id': self.core['conversation_id']})
            self.assertEqual(job['request'], {
                'conversation_id': self.core['conversation_id'], 'actor': 'agentos',
                'message': gate_reissue.reply_message(self.core['mission_id'], 'b' * 40)})
            self.assertEqual(state['calls'], ['gate', 'gate'])
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'DRAFT_READY')

    def test_rearm_never_for_a_red_lane_the_candidate_touches(self):
        with self.landing_retries() as (state, _card):
            self.blocked_first_attempt(state)
            run_id = self.core["mission_id"] + "-run"
            event = self.graph.put_node("Event", {"kind": "verification.test_impact_selected", "at": utc_now(),
                "covered_modules": ["fixture.test_failure"], "added_modules": [], "selected": []},
                {"creator": "fixture"})
            self.graph.put_edge(run_id, event.id, "produced")
            self.assert_no_rearm_on_new_base(state)
            self.assertEqual(self.run_events('delivery.gate_reissue_requested'), [])

    def hold(self):
        """Another mission's reserved attempt holds the project (delivery_attempt_heads.project_idle)."""
        from uuid import uuid4
        run_id = self.core["mission_id"] + "-run"
        pr = next(node for _, node in self.graph.neighbors(run_id, edge_type="delivered_as", direction="out"))
        self.admin.execute(
            "INSERT INTO agentos.delivery_attempt_heads(workspace_id,project_id,mission_id,run_id,pr_id,attempt_id,"
            "phase,version,source_position) SELECT %s,%s,%s,%s,%s,%s,'reserved',0,max(position) "
            "FROM agentos.journal WHERE workspace_id=%s",
            (self.scope.workspace, self.project, self.kimi["mission_id"], run_id, pr.id, str(uuid4()),
             self.scope.workspace))

    def release_hold(self):
        self.admin.execute("DELETE FROM agentos.delivery_attempt_heads WHERE workspace_id=%s AND mission_id=%s",
                           (self.scope.workspace, self.kimi["mission_id"]))

    def held_first_attempt(self, state):
        """The grant-path merge is refused by the project hold before any gate or Answer."""
        from agentos.storage.database import StorageError
        state["mode"] = "green"
        self.hold()
        with self.assertRaises(StorageError) as held:
            self.service.merge_delivered(self.core["mission_id"], automatic=True, delegated_by=self.owner)
        self.assertEqual(str(held.exception), delivery_request.HELD)
        self.assertEqual(state["calls"], [])
        self.assertEqual(len(self.cards()), 1)
        card = self.cards()[0]
        deferrals = self.run_events(delivery_request.DEFERRED)
        self.assertEqual([(node.payload["reason"], node.payload["decision_id"]) for node in deferrals],
                         [("repository_held", card.id)])
        return card

    def sweep(self, state):
        with self.observing(state):
            result = self.service.observe_draft_ready(self.core["mission_id"])
        self.assertTrue(delivery_request.settle_redrives(60))
        return result

    def assert_left_alone(self, state, card, calls=()):
        """No re-drive marker, no extra gate call, and the card is still unanswered."""
        self.assertEqual(self.run_events(delivery_request.REDRIVE), [])
        self.assertEqual(state["calls"], list(calls))
        self.assertEqual(len(self.graph.neighbors(card.id, edge_type="answers", direction="in")), 0)
        self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "DRAFT_READY")

    def test_rearm_deferred_merge_waits_while_the_project_stays_held(self):
        with self.landing_retries() as (state, _card):
            card = self.held_first_attempt(state)
            for _ in range(2):
                result = self.sweep(state)
                self.assertEqual(result["reason"], "delivery_recovery_already_recorded", result)
                self.assert_left_alone(state, card)

    def test_rearm_deferred_merge_redrives_once_the_hold_clears(self):
        with self.landing_retries() as (state, _card):
            card = self.held_first_attempt(state)
            self.assertEqual(self.sweep(state)["reason"], "delivery_recovery_already_recorded")
            self.release_hold()
            result = self.sweep(state)
            self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
            receipt, attempt = self.settled_redrive()
            self.assertIsNotNone(receipt)
            self.assertEqual(attempt["decision_id"], card.id)
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "MERGED")
            self.assertEqual(state["calls"], ["gate", "push"])
            markers = self.run_events(delivery_request.REDRIVE)
            self.assertEqual([(node.payload["decision_id"], node.payload["cause"]) for node in markers],
                             [(card.id, "repository_held")])
            # A second sweep finds nothing left to re-drive.
            self.assertEqual(self.sweep(state)["reason"], "state_ineligible")
            self.assertEqual(len(self.run_events(delivery_request.REDRIVE)), 1)
            self.assertEqual(state["calls"], ["gate", "push"])

    def test_rearm_deferred_merge_redrives_once_the_release_drain_ends(self):
        with self.landing_retries() as (state, _card):
            state["mode"] = "green"
            with mock.patch("agentos.core_release.release_draining", return_value=True):
                result = self.service.merge_delivered(self.core["mission_id"], automatic=True,
                                                      delegated_by=self.owner)
                self.assertEqual(result, {"merged": False, "reason": "merge_busy", "release_drain": True})
                self.assertEqual(self.cards(), [])
                deferrals = self.run_events(delivery_request.DEFERRED)
                self.assertEqual([node.payload["reason"] for node in deferrals], ["release_drain"])
                # The sweep during the drain offers the card but re-drives nothing.
                self.assertEqual(self.sweep(state)["reason"], "delivery_recovery_requested")
                card = self.cards()[0]
                self.assert_left_alone(state, card)
            result = self.sweep(state)
            self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
            receipt, attempt = self.settled_redrive()
            self.assertIsNotNone(receipt)
            self.assertEqual(attempt["decision_id"], card.id)
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "MERGED")
            self.assertEqual(state["calls"], ["gate", "push"])
            markers = self.run_events(delivery_request.REDRIVE)
            self.assertEqual([(node.payload["decision_id"], node.payload["cause"]) for node in markers],
                             [(card.id, "release_drain")])

    def test_rearm_deferral_never_redrives_a_card_with_no_deferral(self):
        with self.landing_retries() as (state, _card):
            state["mode"] = "green"
            self.assertEqual(self.sweep(state)["reason"], "delivery_recovery_requested")
            card = self.cards()[0]
            self.assertEqual(self.sweep(state)["reason"], "delivery_recovery_already_recorded")
            self.assertEqual(self.run_events(delivery_request.DEFERRED), [])
            self.assert_left_alone(state, card)

    def test_rearm_deferral_never_redrives_after_a_red_gate(self):
        with self.landing_retries() as (state, _card):
            with mock.patch("agentos.core_release.release_draining", return_value=True):
                self.service.merge_delivered(self.core["mission_id"], automatic=True, delegated_by=self.owner)
            first = self.blocked_first_attempt(state)
            result = self.sweep(state)
            self.assertEqual(result["reason"], "delivery_recovery_already_recorded", result)
            self.assertEqual(self.run_events(delivery_request.REDRIVE), [])
            self.assertEqual(state["calls"], ["gate"])
            self.assertEqual([card.id for card in self.cards()], [first.id])

    def test_rearm_deferred_redrive_happens_once_per_card(self):
        with self.landing_retries() as (state, _card):
            card = self.held_first_attempt(state)
            self.release_hold()
            original = self.service.merge_delivered

            def held_again(*args, **kwargs):
                # A rival attempt takes the project again before the re-drive reserves.
                self.hold()
                return original(*args, **kwargs)
            with mock.patch.object(self.service, "merge_delivered", side_effect=held_again), \
                    mock.patch.object(delivery_request.traceback, "print_exc"):
                self.assertEqual(self.sweep(state)["reason"], "delivery_automatic_redrive")
            self.assertEqual(len(self.run_events(delivery_request.DEFERRED)), 2)
            self.release_hold()
            result = self.sweep(state)
            self.assertEqual(result["reason"], "delivery_recovery_already_recorded", result)
            markers = self.run_events(delivery_request.REDRIVE)
            self.assertEqual([(node.payload["decision_id"], node.payload["cause"]) for node in markers],
                             [(card.id, "repository_held")])
            self.assertEqual(state["calls"], [])
            self.assertEqual(len(self.graph.neighbors(card.id, edge_type="answers", direction="in")), 0)
            self.assertEqual(self.service._mission_row(self.core["mission_id"])["state"], "DRAFT_READY")

    def test_rearm_never_after_the_mission_leaves_draft_ready(self):
        with self.landing_retries() as (state, _card):
            self.blocked_first_attempt(state)
            self.advance(self.core["mission_id"], ("RECOMPOSE_BLOCKED", "verification_failed"),
                         run_id=self.core["mission_id"] + "-run")
            self.assert_no_rearm_on_new_base(state, reason="state_ineligible")


def load_tests(loader, standard_tests, pattern):
    suite = unittest.TestSuite()
    for name in loader.getTestCaseNames(RearmNativeTest):
        if name.startswith("test_rearm_"):
            suite.addTest(RearmNativeTest(name))
    return suite
