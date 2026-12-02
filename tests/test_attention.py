from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from agentos import attention as attention_module
from agentos.attention import (
    CONTRACT_VERSION,
    DECISION_PUSH_BUDGET,
    DECISION_PUSH_BUDGET_WINDOW_SECONDS,
    DECISION_RERAISE_WINDOW_SECONDS,
    DIGEST_MAX_AGE_SECONDS,
    EFFECT_APPROVAL_BATCH,
    EFFECT_APPROVAL_BATCH_ATTEMPT,
    EFFECT_DECISION_NOTIFICATION,
    EFFECT_DECISION_PUSH_SCHEDULED,
    EFFECT_DECISION_PUSH_SUPPRESSED,
    EFFECT_DIGEST_BACKOFF,
    EFFECT_NOTIFICATION_ACTION_CONSUMED,
    EFFECT_NOTIFICATION_ACTION_ISSUED,
    EFFECT_NOTIFICATION_ATTEMPT,
    EFFECT_NOTIFICATION_DIGEST,
    EFFECT_NOTIFICATION_DIGEST_ATTEMPT,
    EFFECT_STATE_NOTIFICATION,
    LEGAL_NOTIFICATION_VERBS,
    LEGAL_TIERS,
    NEEDS_YOU_HOLD_DOWN_SECONDS,
    PUSH_TITLE_LIMIT,
    TIER_BLOCKED,
    TIER_FYI,
    TIER_NEEDS_YOU,
    TIER_PRIORITY,
    Notifier,
    build_decision_notification_payload,
    build_notification_payload,
    consume_notification_action,
    decision_action_capabilities,
    mint_notification_action_capability,
    project_push_alert,
    render_approval_batch,
    render_decision_alert,
    render_digest,
    notification_tier_for_decision,
    safe_notification_action_choices,
    tier_priority,
)
from agentos.apns import APNSChannel, APNSConfig
from agentos.cooccurrence import SettleResult
from agentos.storage.notification_pending import pending as native_pending
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from cryptography.hazmat.primitives.asymmetric import ec


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class Clock:
    def __init__(self) -> None:
        self.value = time.time() + 1

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Channel:
    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self.decisions = []
        self.digests = []

    def deliver(self, decision):
        self.decisions.append(decision.id)
        return {"ok": True}

    def deliver_notification(self, notification):
        self.digests.append(dict(notification))
        return {"ok": True}


class ScriptedChannel:
    """A fake local channel whose next delivery outcome is scripted.

    Each scripted entry is either an exception (raised by the channel, as a
    real provider rejection or connection failure would be) or a result dict
    returned as-is (letting a fake channel report an explicit, ambiguous
    ``{"ok": None}`` outcome the way a real provider's inconclusive response
    would). Every entry is consumed at most once; unscripted calls succeed.
    """

    def __init__(self, channel_id: str, *, background: bool = False) -> None:
        self.channel_id = channel_id
        if background:
            self.background_delivery = True
        self.decisions: list[str] = []
        self.digests: list[dict] = []
        self._script: list[object] = []

    def script(self, *outcomes: object) -> None:
        self._script.extend(outcomes)

    def _next(self) -> dict:
        if self._script:
            outcome = self._script.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return {"ok": True}

    def deliver(self, decision):
        self.decisions.append(decision.id)
        return self._next()

    def deliver_notification(self, notification):
        self.digests.append(dict(notification))
        return self._next()


class NativeNotifierCase(NativeGraphCase):
    """A Notifier on the PostgreSQL project graph.

    Routine state notifications enter the digest only through a live workflow
    claim, so a state member here is a Mission the reducer drove to FAILED:
    its notify_terminal effect calls the service's Notifier.
    """

    def setUp(self) -> None:
        super().setUp()
        self.clock = Clock()
        self._service = None
        self._missions = 0

    def _pending(self, channel_id: str) -> list[dict]:
        """The channel's pending digest members, read natively."""
        with self.graph.transaction() as tx:
            return native_pending(tx, channel_id)

    def _state_notifier(self, notifier: Notifier) -> Notifier:
        """Route the service's terminal-state effects to ``notifier``."""
        if self._service is None:
            # These tests specify notifications, not the cooccurrence cache.
            self.enterContext(patch(
                "agentos.service.schedule_rebuild", return_value=SettleResult(0, 0)))
            self._service = self.make_service()
        self._service.notifier = notifier
        return notifier

    def _terminal(self, goal: str, *, twice: bool = False):
        """Drive a new Mission to FAILED. Its digest title names ``goal``.

        With ``twice``, the Notifier receives the same terminal notification a
        second time, which must not queue a second member.
        """
        self._missions += 1
        mission = self.mission(f"mission-{self._missions}", goal=goal,
                               payload={"engine": "stub", "repository": {}})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        notifier = self._service.notifier
        notify_state = notifier.notify_state

        def deliver(target, notification):
            notify_state(target, notification)
            if twice:
                notify_state(target, notification)

        with patch.object(notifier, "notify_state", side_effect=deliver):
            self._service._observe(mission.id, "FAILED", trigger="provider_failed", blocked=goal)
        return self.graph.require(mission.id)


class DecisionAttentionTest(NativeNotifierCase):
    def setUp(self) -> None:
        super().setUp()
        self.apns = Channel("apns")

    def decision(self, title: str, **payload):
        body = {"title": title, "options": ["acknowledge"]}
        body.update(payload)
        return self.graph.put_node("Decision", body, {"creator": "test"})

    def _fire_due(self, notifier: Notifier, hold_down: float | None = None) -> None:
        if hold_down is None:
            hold_down = NEEDS_YOU_HOLD_DOWN_SECONDS
        if hold_down:
            self.clock.advance(hold_down)
        notifier.flush_due_digests()

    def test_semantic_contract_and_decision_projection(self) -> None:
        mission_id = "01TESTMISSIONDEFAULT"
        decision = self.graph.put_node(
            "Decision", {
                "title": "Choose recovery",
                "mission_goal": "restore delivery",
                "mission_id": mission_id,
                "why_now": "Delivery is blocked.",
                "options": ["approve", "deny"],
            }, {"creator": "test", "mission": mission_id},
        )
        payload = build_decision_notification_payload(decision)
        self.assertEqual(payload["contract_version"], CONTRACT_VERSION)
        self.assertEqual(CONTRACT_VERSION, 2)
        self.assertEqual(payload["tier"], TIER_NEEDS_YOU)
        self.assertIn(payload["tier"], LEGAL_TIERS)
        self.assertEqual(payload["decision"], decision.id)
        self.assertEqual(payload["mission_id"], mission_id)
        self.assertEqual(payload["surface"], "builds")
        for field in (
            "action", "reason", "consequence", "recommendation",
            "affected_goal",
        ):
            self.assertTrue(payload[field])
        self.assertLessEqual(set(payload["controls"]), set(LEGAL_NOTIFICATION_VERBS))
        # Full five-field document stays on the payload (in-app card).
        for field in (
            "action", "reason", "consequence", "recommendation", "affected_goal",
        ):
            self.assertIn(field, payload)
        title, body = render_decision_alert(decision)
        self.assertEqual(title, project_push_alert(payload)[0])
        self.assertLessEqual(len(title), PUSH_TITLE_LIMIT)
        self.assertLessEqual(len(body.splitlines()), 2)
        self.assertIn(payload["consequence"].split()[0], body)

    def test_pipeline_recovery_notification_names_pause_and_exact_choice(self) -> None:
        mission_id = "01TESTMISSIONRECOVERY"
        decision = self.graph.put_node(
            "Decision", {
                "kind": "pipeline_recovery",
                "title": "Build verification was interrupted",
                "mission_goal": "Improve the iPhone Builds screen",
                "mission_id": mission_id,
                "why_now": (
                    "Agent OS restarted before this Build finished verification. "
                    "Nothing was replayed."
                ),
                "consequence_if_ignored": (
                    "The Build remains paused; verification and review do not "
                    "restart automatically."
                ),
                "options": ["resume", "defer"],
            }, {"creator": "test", "mission": mission_id},
        )
        payload = build_decision_notification_payload(decision)
        self.assertEqual(payload["tier"], TIER_BLOCKED)
        self.assertEqual(payload["controls"], ["Resume", "Defer"])
        self.assertIn("Nothing was replayed", payload["reason"])
        self.assertIn("remains paused", payload["consequence"])
        self.assertEqual(
            payload["affected_goal"], "Improve the iPhone Builds screen")
        # Recovery branch also carries flat deep-link context.
        self.assertEqual(payload["decision"], decision.id)
        self.assertEqual(payload["mission_id"], mission_id)
        self.assertEqual(payload["surface"], "builds")

    def test_engine_reroute_notification_names_engine_and_owner_choices(self) -> None:
        decision = self.graph.put_node(
            "Decision", {
                "kind": "engine_reroute",
                "title": "Re-route this Build to claude?",
                "mission_goal": "Ship the unchanged approved work",
                "mission_id": "01TESTMISSIONREROUTE",
                "offered_engine": "claude",
                "why_now": "Codex has remained unhealthy for one full window.",
                "options": ["reroute", "keep_waiting"],
                "option_labels": {
                    "reroute": "Re-route to claude",
                    "keep_waiting": "Keep waiting",
                },
            }, {"creator": "test"},
        )
        payload = build_decision_notification_payload(decision)
        self.assertEqual(payload["tier"], TIER_BLOCKED)
        self.assertEqual(payload["controls"], ["Review", "Defer"])
        self.assertIn("claude", payload["action"])
        self.assertIn("re-route to claude", payload["recommendation"])
        self.assertEqual(safe_notification_action_choices(decision), frozenset())

    def test_delivery_watchdog_notification_names_one_attempt_and_no_replay(self) -> None:
        mission_id = "01TESTMISSIONDELIVERY"
        decision = self.graph.put_node(
            "Decision", {
                "kind": "delivery_recovery",
                "delivery_mode": "recover",
                "title": "Reviewed delivery needs recovery",
                "mission_goal": "Improve the iPhone Builds screen",
                "mission_id": mission_id,
                "why_now": (
                    "A watchdog found the reviewed pull request behind. "
                    "Agent OS has not retried it."
                ),
                "consequence_if_ignored": (
                    "The pull request stays open and unchanged; Agent OS does "
                    "not make another attempt."
                ),
                "options": ["resume", "defer"],
            }, {"creator": "test", "mission": mission_id},
        )

        payload = build_decision_notification_payload(decision)

        self.assertEqual(payload["tier"], TIER_BLOCKED)
        self.assertEqual(payload["action"],
                         "Choose whether to recover once")
        self.assertEqual(payload["controls"], ["Resume", "Defer"])
        self.assertIn("has not retried", payload["reason"])
        self.assertIn("does not make another attempt", payload["consequence"])
        self.assertIn("recover once", payload["recommendation"])
        self.assertEqual(payload["mission_id"], mission_id)
        self.assertEqual(payload["surface"], "builds")

    def test_decision_payload_mission_id_from_provenance_when_absent(self) -> None:
        mission_id = "01TESTMISSIONPROV"
        decision = self.graph.put_node(
            "Decision", {
                "title": "Approve scope",
                "options": ["approve", "deny"],
                "why_now": "Scope needs a choice.",
            }, {"creator": "test", "mission": mission_id},
        )
        payload = build_decision_notification_payload(decision)
        self.assertEqual(payload["mission_id"], mission_id)
        self.assertEqual(payload["surface"], "builds")
        self.assertEqual(payload["decision"], decision.id)

    def test_contract_rejects_illegal_control_verbs(self) -> None:
        with self.assertRaises(ValueError):
            build_notification_payload(
                action="Act", reason="Why", consequence="Then",
                recommendation="Do", affected_goal="Goal",
                controls=("Approve",),
            )

    def test_contract_rejects_illegal_tier(self) -> None:
        with self.assertRaises(ValueError):
            build_notification_payload(
                action="Act", reason="Why", consequence="Then",
                recommendation="Do", affected_goal="Goal",
                tier="URGENT",
            )

    def test_routine_payload_defaults_to_fyi_tier(self) -> None:
        payload = build_notification_payload(
            action="Review the update", reason="Done", consequence="Pending",
            recommendation="Check", affected_goal="Goal",
        )
        self.assertEqual(payload["contract_version"], 2)
        self.assertEqual(payload["tier"], TIER_FYI)

    def test_tier_priority_table_for_apns(self) -> None:
        self.assertEqual(tier_priority("apns", TIER_BLOCKED), "10")
        self.assertEqual(tier_priority("apns", TIER_NEEDS_YOU), "10")
        self.assertEqual(tier_priority("apns", TIER_FYI), "5")
        self.assertEqual(set(TIER_PRIORITY), {"apns"})
        self.assertIsNone(tier_priority("ntfy", TIER_BLOCKED))

    def test_push_brevity_budgets(self) -> None:
        payload = build_notification_payload(
            action="Review the decision about a very long scope change",
            reason="long " * 40,
            consequence="Work remains blocked until someone resolves this decision.",
            recommendation="Review evidence",
            affected_goal="Ship the attention hold-down so approvals stop flooding",
            tier=TIER_NEEDS_YOU,
        )
        title, body = project_push_alert(payload)
        self.assertLessEqual(len(title), PUSH_TITLE_LIMIT)
        self.assertLessEqual(len(body.splitlines()), 2)
        self.assertTrue(body.splitlines()[0])

    def test_branch_decision_notification_preserves_lineage_without_raw_copy(self) -> None:
        decision = self.graph.put_node("Decision", {
            "title": "Review the new approach",
            "why_now": "The safer approach is ready for review.",
            "options": ["authorize", "reject"],
            "branch_id": "01KZBRANCH",
            "branch_origin_id": "01KZORIGIN",
            "proposal_digest": "sha256:" + "a" * 64,
        }, {"creator": "test"})

        payload = build_decision_notification_payload(decision)

        self.assertEqual(payload["branch"], {
            "id": "01KZBRANCH", "origin_id": "01KZORIGIN",
            "proposal_digest": "sha256:" + "a" * 64,
        })
        self.assertIn("branched Goal Thread approach", payload["reason"])

    def test_notification_goal_uses_the_shared_concise_projection(self) -> None:
        idea_id = "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        payload = build_notification_payload(
            action="Review", reason="Why", consequence="Then",
            recommendation="Do",
            affected_goal=(
                "P1 shared consumer-title projection. Direct evidence "
                f"(kernel idea {idea_id})."
            ),
            title=f"Choose scope (kernel idea {idea_id})",
        )
        self.assertEqual(
            payload["affected_goal"], "P1 shared consumer-title projection")
        self.assertEqual(payload["title"], "Choose scope")

    def test_answered_and_superseded_decisions_leave_pending_set(self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        answered = self.decision("Answered")
        superseded = self.decision("Superseded")
        notifier.notify(answered)
        notifier.notify(superseded)
        answer = self.graph.put_node(
            "Answer", {"choice": "revise"}, {"creator": "test"},
        )
        replacement = self.decision("Replacement")
        self.graph.put_edge(answer.id, answered.id, "answers")
        self.graph.put_edge(replacement.id, superseded.id, "supersedes")
        self.assertEqual(self._pending("apns"), [])

    def test_new_decision_is_apns_only_and_deduplicated(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        decision = self.decision("New question")
        notifier.notify(decision)
        # Hold-down: not synchronous inside notify().
        self.assertEqual(self.apns.decisions, [])
        scheduled = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SCHEDULED
        ]
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0].payload["tier"], TIER_NEEDS_YOU)

        self._fire_due(notifier)
        notifier.notify(decision)
        self.assertEqual(self.apns.decisions, [decision.id])

    def test_queue_retirement_is_fyi_digest_not_an_immediate_push(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        decision = self.decision(
            "Retire queued idea? old work", kind="queue_groom_retirement",
            options=["retire", "keep"],
        )

        self.assertEqual(notification_tier_for_decision(decision), TIER_FYI)
        notifier.notify(decision)

        self.assertEqual(self.apns.decisions, [])
        self.assertEqual([
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SCHEDULED
        ], [])
        queued = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_STATE_NOTIFICATION
            and node.payload.get("decision") == decision.id
        ]
        self.assertEqual(len(queued), 1)
        self.assertEqual(
            queued[0].payload["notification_payload"]["tier"], TIER_FYI)

    def test_blocked_recovery_fires_effectively_immediately(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        decision = self.decision(
            "Resume the interrupted build", kind="pipeline_recovery",
            options=["resume", "defer"],
        )
        notifier.notify(decision)
        self.assertEqual(self.apns.decisions, [])
        # BLOCKED hold-down is zero: flush without advancing the clock.
        notifier.flush_due_digests()
        self.assertEqual(self.apns.decisions, [decision.id])

    def test_answered_during_hold_down_produces_no_push_receipt(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        decision = self.decision("Approve the mission")
        notifier.notify(decision)
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "test"},
        )
        self.graph.put_edge(answer.id, decision.id, "answers")
        self._fire_due(notifier)
        self.assertEqual(self.apns.decisions, [])
        push_receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
            and node.payload.get("decision") == decision.id
        ]
        self.assertEqual(push_receipts, [])
        suppressed = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SUPPRESSED
            and node.payload.get("decision") == decision.id
        ]
        self.assertEqual(len(suppressed), 1)

    def test_acknowledged_title_is_suppressed_then_expires(self) -> None:
        prior = self.decision("Same exact title")
        answer = self.graph.put_node(
            "Answer", {"choice": "acknowledge"}, {"creator": "test"},
        )
        self.graph.put_edge(answer.id, prior.id, "answers")
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        suppressed = self.decision("Same exact title")
        notifier.notify(suppressed)
        self.assertEqual(self.apns.decisions, [])
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        notifier.flush_due_digests()
        body = self.apns.digests[0]["body"]
        self.assertIn("• Same exact title", body)
        bullets = [ln for ln in body.splitlines() if ln.startswith("• ")]
        self.assertTrue(any("Same exact title" in ln for ln in bullets))

        # The window compares the fake clock with the Answer's database
        # time, which is later than the clock's start by the time the test
        # took to get here. The margin covers slow check machines.
        self.clock.advance(
            DECISION_RERAISE_WINDOW_SECONDS - DIGEST_MAX_AGE_SECONDS + 60,
        )
        eligible = self.decision("Same exact title")
        notifier.notify(eligible)
        self._fire_due(notifier)
        self.assertEqual(self.apns.decisions, [eligible.id])

    def test_budget_and_pending_digest_survive_restart(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        for index in range(DECISION_PUSH_BUDGET + 1):
            notifier.notify(self.decision(f"Decision {index}"))
        self.assertEqual(len(self.apns.decisions), 0)
        self._fire_due(notifier)
        self.assertEqual(len(self.apns.decisions), DECISION_PUSH_BUDGET)

        apns2 = Channel("apns")
        restarted = Notifier(
            self.graph, channels=[apns2], now=self.clock,
        )
        restarted.notify(self.decision("Still over budget"))
        self.assertEqual(apns2.decisions, [])
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        restarted.flush_due_digests()
        body = apns2.digests[0]["body"]
        self.assertIn("• Still over budget", body)
        restarted.flush_due_digests()
        self.assertEqual(len(apns2.digests), 1)

        self.clock.advance(
            DECISION_PUSH_BUDGET_WINDOW_SECONDS - DIGEST_MAX_AGE_SECONDS + 1,
        )
        rollover = self.decision("After rollover")
        restarted.notify(rollover)
        self._fire_due(restarted)
        self.assertEqual(apns2.decisions, [rollover.id])

    def test_events_neither_consume_budget_nor_join_decision_summary(self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock,
        )
        events = [
            self.graph.put_node(
                "Event", {"kind": "engine_unhealthy", "index": index},
                {"creator": "test"},
            )
            for index in range(DECISION_PUSH_BUDGET)
        ]
        for event in events:
            notifier.notify(event)
        first_decision = self.decision("Still pages after Event traffic")
        notifier.notify(first_decision)
        self._fire_due(notifier)
        self.assertIn(first_decision.id, self.apns.decisions)

        for index in range(DECISION_PUSH_BUDGET - 1):
            notifier.notify(self.decision(f"Decision budget {index}"))
        suppressed = self.decision("Suppressed Decision")
        notifier.notify(suppressed)
        after_budget = self.graph.put_node(
            "Event", {"kind": "continuation_escalated"}, {"creator": "test"},
        )
        notifier.notify(after_budget)
        self.assertIn(after_budget.id, self.apns.decisions)
        self.assertIn(after_budget.id, self.apns.decisions)

        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        notifier.flush_due_digests()
        body = self.apns.digests[0]["body"]
        self.assertIn("• Suppressed Decision", body)
        self.assertNotIn("continuation_escalated", body)

    def test_render_digest_lists_decisions_first(self) -> None:
        members = [
            {"title": "Mission failed: a", "state": "FAILED",
             "mission": "m1", "event_class": "FAILED"},
            {"title": "Approve mission X", "state": "DECISION",
             "event_class": "decision"},
            {"title": "Draft ready: b", "state": "DRAFT_READY",
             "mission": "m2", "event_class": "DRAFT_READY"},
            {"title": "Approve mission Y", "state": "DECISION",
             "event_class": "decision"},
        ]
        out = render_digest(members)
        bullets = [ln for ln in out["body"].splitlines() if ln.startswith("• ")]
        self.assertEqual(bullets[0], "• Approve mission X")
        self.assertEqual(bullets[1], "• Approve mission Y")
        self.assertEqual(out["tier"], TIER_FYI)
        self.assertEqual(out["contract_version"], 2)

    def test_digest_product_counts_keep_raw_state_keys(self) -> None:
        members = [{"state": state} for state in (
            "FAILED", "RECOVERY_REQUIRED", "DRAFT_READY", "DECISION", "FUTURE_STATE")]
        out = render_digest(members)
        self.assertEqual(out["counts_by_state"], {
            "FAILED": 1, "RECOVERY_REQUIRED": 1, "DRAFT_READY": 1,
            "DECISION": 1, "FUTURE_STATE": 1})
        self.assertIn(
            "Couldn’t finish: 2 · Decision: 1 · FUTURE_STATE: 1 · Ready to review: 1",
            out["body"])
        decision = render_digest([{"event_class": "decision"}])
        self.assertEqual(decision["counts_by_state"], {"decision": 1})
        self.assertIn("Decision: 1", decision["body"])

    # -- Episode continuity and replay safety (durable Receipt lineage) ----

    def _attempts(self, decision_id: str) -> list:
        return [
            node for node in self.graph.nodes_of_type("Receipt", limit=200)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_ATTEMPT
            and node.payload.get("decision") == decision_id
        ]

    def _outcomes(self, decision_id: str) -> list:
        return [
            node for node in self.graph.nodes_of_type("Receipt", limit=200)
            if node.payload.get("effect") == EFFECT_DECISION_NOTIFICATION
            and node.payload.get("decision") == decision_id
        ]

    def test_success_carries_schedule_and_attempt_lineage_to_the_outcome(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        decision = self.decision("Approve success path")
        notifier.notify(decision)
        schedule = next(
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SCHEDULED
        )
        self._fire_due(notifier)

        attempts = self._attempts(decision.id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].payload["schedule_receipt_id"], schedule.id)
        self.assertEqual(attempts[0].payload["channel"], "apns")

        outcomes = self._outcomes(decision.id)
        self.assertEqual(len(outcomes), 1)
        self.assertIs(outcomes[0].payload["ok"], True)
        self.assertEqual(outcomes[0].payload["attempt_receipt_id"], attempts[0].id)
        self.assertEqual(outcomes[0].payload["schedule_receipt_id"], schedule.id)
        self.assertEqual(outcomes[0].payload["channel"], "apns")
        self.assertEqual(self.apns.decisions, [decision.id])

    def test_synchronous_fake_channel_writes_attempt_before_invoking_it(
            self) -> None:
        # The sync/local channel path used by fakes and tests must cross the
        # durable attempt boundary before the channel is ever called, the
        # same as the background provider-worker path.
        channel = ScriptedChannel("apns")
        notifier = Notifier(self.graph, channels=[channel], now=self.clock)
        decision = self.decision("Approve boundary ordering")
        notifier.notify(decision)
        self._fire_due(notifier)
        attempts = self._attempts(decision.id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(channel.decisions, [decision.id])

    def test_failure_records_a_definite_verdict_and_is_never_replayed(
            self) -> None:
        channel = ScriptedChannel("apns")
        channel.script(RuntimeError("provider rejected the request"))
        notifier = Notifier(self.graph, channels=[channel], now=self.clock)
        decision = self.decision("Approve failure path")
        notifier.notify(decision)
        self._fire_due(notifier)

        self.assertEqual(channel.decisions, [decision.id])
        outcomes = self._outcomes(decision.id)
        self.assertEqual(len(outcomes), 1)
        self.assertIs(outcomes[0].payload["ok"], False)

        # A fresh Notifier over the same graph (restart) never replays a
        # settled failure.
        restarted = Notifier(self.graph, channels=[channel], now=self.clock)
        restarted.notify(decision)
        restarted.flush_due_digests()
        self.assertEqual(channel.decisions, [decision.id])

    def test_ambiguous_completion_is_attempted_without_inventing_a_verdict(
            self) -> None:
        channel = ScriptedChannel("apns")
        channel.script({
            "ok": None,
            "detail": "provider accepted the call; confirmation timed out",
        })
        notifier = Notifier(self.graph, channels=[channel], now=self.clock)
        decision = self.decision("Approve ambiguous path")
        notifier.notify(decision)
        self._fire_due(notifier)

        self.assertEqual(channel.decisions, [decision.id])
        outcomes = self._outcomes(decision.id)
        self.assertEqual(len(outcomes), 1)
        self.assertIsNone(outcomes[0].payload["ok"])

        # Ambiguous is still an attempted episode: a fresh Notifier (restart)
        # must not call the channel again or invent a success/failure.
        restarted = Notifier(self.graph, channels=[channel], now=self.clock)
        restarted.notify(decision)
        restarted.flush_due_digests()
        self.assertEqual(channel.decisions, [decision.id])
        self.assertEqual(len(self._outcomes(decision.id)), 1)

    def test_restart_reconstructs_an_in_flight_attempt_without_a_fabricated_outcome(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        decision = self.decision("Approve in-flight path")
        notifier.notify(decision)
        self.clock.advance(NEEDS_YOU_HOLD_DOWN_SECONDS)
        schedule = next(
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SCHEDULED
        )
        # Durable state left behind by a process killed after crossing the
        # attempt boundary but before the provider call returned: an
        # attempt Receipt with no outcome ever recorded.
        attempt = self.graph.put_node(
            "Receipt", {
                "effect": EFFECT_NOTIFICATION_ATTEMPT,
                "channel": self.apns.channel_id,
                "attempted_at": self.clock.value,
                "decision": decision.id,
                "schedule_receipt_id": schedule.id,
            }, {"creator": "agentos"},
        )
        self.graph.put_edge(attempt.id, decision.id, "receipt_of")

        restarted = Notifier(self.graph, channels=[self.apns], now=self.clock)
        restarted.flush_due_digests()
        self.assertEqual(self.apns.decisions, [])
        self.assertEqual(self._outcomes(decision.id), [])

    def test_repeated_and_out_of_order_completion_never_replays_or_doubles(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        decision = self.decision("Approve idempotent completion")
        notifier.notify(decision)
        self._fire_due(notifier)
        attempt = self._attempts(decision.id)[0]

        # A late duplicate and an out-of-order repeat of the same
        # attempt's completion must settle on one semantic outcome.
        for result in ({"ok": True}, {"ok": False}):
            notifier._record_notification_outcome(
                channel=self.apns, target=decision, result=result, error=None,
                attempt_receipt_id=attempt.id, decision_id=decision.id,
            )
        outcomes = self._outcomes(decision.id)
        self.assertEqual(len(outcomes), 1)
        self.assertIs(outcomes[0].payload["ok"], True)
        self.assertEqual(self.apns.decisions, [decision.id])

    def test_repeated_digest_completion_never_replays_or_doubles(self) -> None:
        notifier = self._state_notifier(
            Notifier(self.graph, channels=[self.apns], now=self.clock))
        self._terminal("idempotent digest")
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcome = notifier.flush_due_digests()[0]

        digest_before = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST
        ][0]
        repeated = notifier._record_digest_outcome(
            channel=self.apns,
            attempt_receipt_id=outcome["attempt_receipt_id"],
            delivery_id=outcome["delivery_id"],
            digest={"title": "Mission update", "body": "details"},
            member_entries=digest_before.payload["members"],
            flushed_at=self.clock.value,
            result={"ok": False}, error=None,
        )
        self.assertEqual(repeated["receipt_id"], digest_before.id)
        self.assertIs(repeated["ok"], True)
        digests = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST
        ]
        self.assertEqual(len(digests), 1)
        self.assertEqual(len(self.apns.digests), 1)

    def test_digest_enqueue_attempt_and_outcome_share_member_and_delivery_identity(
            self) -> None:
        notifier = self._state_notifier(
            Notifier(self.graph, channels=[self.apns], now=self.clock))
        self._terminal("one")
        self._terminal("two")
        enqueue_receipt_id_by_member = {
            node.payload["member_id"]: node.id
            for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_STATE_NOTIFICATION
        }
        self.assertEqual(len(enqueue_receipt_id_by_member), 2)

        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcome = notifier.flush_due_digests()[0]
        attempt = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST_ATTEMPT
        ][0]
        digest = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST
        ][0]

        # The same delivery id and the same member identities travel
        # byte-for-byte from attempt through the returned result to the
        # durable outcome evidence.
        self.assertEqual(outcome["delivery_id"], attempt.payload["delivery_id"])
        self.assertEqual(outcome["delivery_id"], digest.payload["delivery_id"])
        self.assertEqual(attempt.payload["members"], digest.payload["members"])
        self.assertEqual(attempt.payload["members"], outcome["members"])
        self.assertEqual(len(attempt.payload["members"]), 2)
        for member in attempt.payload["members"]:
            self.assertEqual(
                enqueue_receipt_id_by_member[member["member_id"]],
                member["receipt_id"])

    def test_digest_ambiguous_completion_is_attempted_without_a_verdict(
            self) -> None:
        channel = ScriptedChannel("ntfy")
        channel.script({
            "ok": None,
            "detail": "provider accepted; confirmation unavailable",
        })
        notifier = self._state_notifier(
            Notifier(self.graph, channels=[channel], now=self.clock))
        self._terminal("ambiguous digest")
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcome = notifier.flush_due_digests()[0]
        self.assertIsNone(outcome["ok"])
        self.assertEqual(len(channel.digests), 1)

        # Never resent, and no verdict is invented on the next tick.
        self.assertEqual(notifier.flush_due_digests(), [])
        self.assertEqual(len(channel.digests), 1)

    def test_decisions_with_identical_rendered_text_remain_distinct(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        first = self.decision("Same rendered text", why_now="Ready for review.")
        second = self.decision("Same rendered text", why_now="Ready for review.")
        self.assertEqual(
            build_decision_notification_payload(first)["title"],
            build_decision_notification_payload(second)["title"])
        self.assertEqual(
            build_decision_notification_payload(first)["reason"],
            build_decision_notification_payload(second)["reason"])

        notifier.notify(first)
        notifier.notify(second)
        self._fire_due(notifier)

        self.assertEqual(sorted(self.apns.decisions), sorted([first.id, second.id]))
        first_outcomes = self._outcomes(first.id)
        second_outcomes = self._outcomes(second.id)
        self.assertEqual(len(first_outcomes), 1)
        self.assertEqual(len(second_outcomes), 1)
        self.assertNotEqual(
            first_outcomes[0].payload["attempt_receipt_id"],
            second_outcomes[0].payload["attempt_receipt_id"])

    def test_legacy_receipt_without_lineage_fields_stays_readable_and_unreplayed(
            self) -> None:
        decision = self.decision("Legacy already delivered")
        legacy = self.graph.put_node(
            "Receipt", {
                "effect": EFFECT_DECISION_NOTIFICATION,
                "channel": self.apns.channel_id,
                "ok": True,
                "decision": decision.id,
                "result": {"status": 200},
            }, {"creator": "agentos"},
        )
        self.graph.put_edge(legacy.id, decision.id, "receipt_of")

        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        notifier.notify(decision)
        self._fire_due(notifier)

        # Legacy evidence is neither backfilled nor classified...
        reloaded = self.graph.get(legacy.id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.payload, legacy.payload)
        self.assertNotIn("attempt_receipt_id", reloaded.payload)
        self.assertNotIn("schedule_receipt_id", reloaded.payload)
        # ...but it still counts as delivered: no replay against it.
        self.assertEqual(self.apns.decisions, [])

    # -- Restart and pending-ledger reconstruction (PR642 WP 5.6) ----------

    def test_pending_member_excluded_when_mission_state_has_moved_on(self) -> None:
        self._state_notifier(
            Notifier(self.graph, channels=[self.apns], now=self.clock))
        mission = self._terminal("moved on")
        self.assertEqual(
            [m["mission"] for m in self._pending(self.apns.channel_id)],
            [mission.id])
        self._service._command(mission.id, "CANCELLED", trigger="cancel")
        self.assertEqual(self._pending(self.apns.channel_id), [])

    def test_restart_reconstructs_full_ledger_state_across_many_members_and_legacy_backoff(
            self) -> None:
        self._state_notifier(
            Notifier(self.graph, channels=[self.apns], now=self.clock))
        # Below the count threshold: the service flushes due digests after
        # each terminal notification, and the legacy members must stay queued.
        legacy_missions = [self._terminal(f"legacy {index}") for index in range(4)]
        # A pre-upgrade 429 backoff receipt: every queued member at or
        # before it counts as attempted even though it names no members.
        backoff = self.graph.put_node(
            "Receipt", {
                "effect": EFFECT_DIGEST_BACKOFF,
                "channel": self.apns.channel_id,
            }, {"creator": "agentos"},
        )
        fresh_missions = [self._terminal(f"fresh {index}") for index in range(4)]

        restarted = Notifier(self.graph, channels=[self.apns], now=self.clock)
        pending = self._pending(self.apns.channel_id)
        self.assertEqual(
            sorted(m["mission"] for m in pending),
            sorted(m.id for m in fresh_missions))
        # Oldest-first: the fresh members flush in enqueue order.
        self.assertEqual(
            [m["mission"] for m in pending],
            [m.id for m in fresh_missions])

        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcome = restarted.flush_due_digests()[0]
        self.assertEqual(outcome["member_count"], 4)
        self.assertEqual(
            sorted(m["mission"] for m in outcome["members"]),
            sorted(m.id for m in fresh_missions))
        body = self.apns.digests[0]["body"]
        for mission in legacy_missions:
            self.assertNotIn(mission.payload["goal"], body)
        self.assertIsNotNone(self.graph.get(backoff.id))

    def test_pending_members_reflects_flush_written_in_the_same_operation(
            self) -> None:
        notifier = self._state_notifier(
            Notifier(self.graph, channels=[self.apns], now=self.clock))
        self._terminal("same operation")
        self.assertEqual(len(self._pending(self.apns.channel_id)), 1)
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        notifier.flush_due_digests()
        # The member the flush just attempted is immediately gone from
        # pending: the attempt and the pending read share one ledger.
        self.assertEqual(self._pending(self.apns.channel_id), [])
        self.assertEqual(len(self.apns.digests), 1)

    def test_flush_serves_multiple_channels_independently_from_one_view(
            self) -> None:
        alpha = Channel("alpha")
        beta = Channel("beta")
        notifier = self._state_notifier(
            Notifier(self.graph, channels=[alpha, beta], now=self.clock))
        self._terminal("Update A")
        self._terminal("Update B")
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        notifier.flush_due_digests()

        self.assertEqual(len(alpha.digests), 1)
        self.assertEqual(len(beta.digests), 1)
        for digests in (alpha.digests, beta.digests):
            body = digests[0]["body"]
            self.assertIn("Update A", body)
            self.assertIn("Update B", body)

    # -- Mission-approval review batching -----------------------------------
    def _idea(self, creator: str, text: str = "idea"):
        return self.graph.put_node(
            "Idea", {"text": text, "status": "queued"}, {"creator": creator})

    def _mission(self, idea, goal: str = "Ship it"):
        return self.graph.put_node(
            "Mission", {"goal": goal, "idea_id": idea.id}, {"creator": "agentos"})

    def _approval(self, mission, title: str, *, options=None):
        decision = self.graph.put_node("Decision", {
            "title": title,
            "options": list(options) if options is not None
                       else ["approve", "revise", "discard"],
            "mission_id": mission.id,
        }, {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(decision.id, mission.id, "decides")
        return decision

    def test_mission_approval_target_requires_approve_option(self) -> None:
        idea = self._idea("alice")
        mission = self._mission(idea)
        decision = self._approval(mission, "Acknowledge", options=["acknowledge"])
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, decision))

    def test_mission_approval_target_requires_exactly_one_mission_binding(
            self) -> None:
        unbound = self.graph.put_node(
            "Decision", {"title": "Approve", "options": ["approve"]},
            {"creator": "agentos"})
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, unbound))

        mission_one = self._mission(self._idea("alice"), goal="one")
        mission_two = self._mission(self._idea("bob"), goal="two")
        double_bound = self.graph.put_node(
            "Decision", {"title": "Approve", "options": ["approve"]},
            {"creator": "agentos"})
        self.graph.put_edge(double_bound.id, mission_one.id, "decides")
        self.graph.put_edge(double_bound.id, mission_two.id, "decides")
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, double_bound))

    def test_mission_approval_target_resolves_creator_from_origin_idea(
            self) -> None:
        idea = self._idea("alice")
        mission = self._mission(idea)
        decision = self._approval(mission, "Approve mission")
        target = attention_module.mission_approval_target(self.graph, decision)
        self.assertIsNotNone(target)
        resolved_mission, creator = target
        self.assertEqual(resolved_mission.id, mission.id)
        self.assertEqual(creator, "alice")

    def test_mission_approval_target_fails_closed_with_no_origin_idea(
            self) -> None:
        mission = self.graph.put_node(
            "Mission", {"goal": "no lineage"}, {"creator": "agentos"})
        decision = self._approval(mission, "Approve")
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, decision))

    def test_mission_approval_target_excludes_answered_and_superseded(
            self) -> None:
        answered_mission = self._mission(self._idea("alice"), goal="answered")
        answered = self._approval(answered_mission, "Answered")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "alice"})
        self.graph.put_edge(answer.id, answered.id, "answers")
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, answered))

        superseded_mission = self._mission(self._idea("carol"), goal="chain")
        superseded = self._approval(superseded_mission, "Superseded")
        replacement = self._approval(superseded_mission, "Replacement")
        self.graph.put_edge(replacement.id, superseded.id, "supersedes")
        self.assertIsNone(
            attention_module.mission_approval_target(self.graph, superseded))
        target = attention_module.mission_approval_target(
            self.graph, replacement)
        self.assertIsNotNone(target)
        self.assertEqual(target[1], "carol")

    def test_mission_approval_target_ambiguous_when_two_open_approvals(
            self) -> None:
        mission = self._mission(self._idea("dave"))
        first = self._approval(mission, "First approval")
        second = self._approval(mission, "Second approval")
        self.assertIsNone(attention_module.mission_approval_target(
            self.graph, first))
        self.assertIsNone(attention_module.mission_approval_target(
            self.graph, second))

    def test_group_approval_members_is_pure_deterministic_and_orders_members(
            self) -> None:
        members = [
            {"creator": "alice", "channel_id": "apns", "decision_id": "d2",
             "fire_at": 20.0, "schedule_receipt_id": "s2"},
            {"creator": "alice", "channel_id": "apns", "decision_id": "d1",
             "fire_at": 10.0, "schedule_receipt_id": "s1"},
            {"creator": "bob", "channel_id": "apns", "decision_id": "d3",
             "fire_at": 5.0, "schedule_receipt_id": "s3"},
            {"creator": "alice", "channel_id": "ntfy", "decision_id": "d4",
             "fire_at": 1.0, "schedule_receipt_id": "s4"},
        ]
        groups = attention_module._group_approval_members(members)
        self.assertEqual(
            set(groups), {("alice", "apns"), ("bob", "apns"), ("alice", "ntfy")})
        self.assertEqual(
            [m["decision_id"] for m in groups[("alice", "apns")]], ["d1", "d2"])
        self.assertEqual(len(groups[("bob", "apns")]), 1)
        self.assertEqual(len(groups[("alice", "ntfy")]), 1)
        # Pure: the identical input always produces the identical shape.
        self.assertEqual(attention_module._group_approval_members(members), groups)

    def test_two_eligible_approvals_same_creator_coalesce_into_one_batch(
            self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock)
        idea = self._idea("alice")
        mission1 = self._mission(idea, goal="First mission")
        mission2 = self._mission(idea, goal="Second mission")
        decision1 = self._approval(mission1, "Approve mission one")
        decision2 = self._approval(mission2, "Approve mission two")
        notifier.notify(decision1)
        notifier.notify(decision2)
        self._fire_due(notifier)

        self.assertEqual(self.apns.decisions, [])
        self.assertEqual(len(self.apns.digests), 1)
        batch = self.apns.digests[0]
        self.assertTrue(batch.get("review_batch"))
        self.assertEqual(batch.get("count"), 2)
        self.assertIn("2", batch["title"])
        self.assertEqual(batch.get("controls"), ["Review"])
        self.assertEqual(batch.get("tier"), TIER_NEEDS_YOU)

        attempts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH_ATTEMPT
        ]
        outcomes = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH
        ]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(outcomes), 1)
        members = attempts[0].payload["members"]
        self.assertEqual(
            [m["decision"] for m in members], [decision1.id, decision2.id])
        for member, mission in zip(members, (mission1, mission2)):
            self.assertEqual(member["mission"], mission.id)
            self.assertIn("schedule_receipt_id", member)
            self.assertEqual(
                member["episode_id"],
                attention_module.approval_member_identity(
                    mission.id, member["decision"]))
        self.assertEqual(
            outcomes[0].payload["attempt_receipt_id"], attempts[0].id)
        self.assertIs(outcomes[0].payload["ok"], True)
        self.assertEqual(
            outcomes[0].payload["provider_item_id"],
            attempts[0].payload["provider_item_id"])

        # No Answer is ever created by review-batch delivery.
        self.assertEqual(self.graph.nodes_of_type("Answer", limit=100), [])

        # Re-flush must not re-fire either Decision individually, nor
        # create a second batch.
        notifier.flush_due_digests()
        self.assertEqual(self.apns.decisions, [])
        self.assertEqual(len(self.apns.digests), 1)

    def test_single_eligible_approval_falls_back_to_existing_single_path(
            self) -> None:
        notifier = Notifier(
            self.graph, channels=[self.apns], now=self.clock)
        mission = self._mission(self._idea("frank"))
        decision = self._approval(mission, "Approve solo mission")
        notifier.notify(decision)
        self._fire_due(notifier)
        self.assertEqual(self.apns.decisions, [decision.id])
        self.assertEqual(self.apns.digests, [])
        batches = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH_ATTEMPT
        ]
        self.assertEqual(batches, [])

    def test_different_creators_never_share_a_batch(self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        alice_mission = self._mission(self._idea("alice"), goal="alice mission")
        bob_mission = self._mission(self._idea("bob"), goal="bob mission")
        alice_decision = self._approval(alice_mission, "Approve alice")
        bob_decision = self._approval(bob_mission, "Approve bob")
        notifier.notify(alice_decision)
        notifier.notify(bob_decision)
        self._fire_due(notifier)
        self.assertEqual(
            sorted(self.apns.decisions), sorted([alice_decision.id, bob_decision.id]))
        self.assertEqual(self.apns.digests, [])

    def test_blocked_tier_decisions_never_batch(self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        idea = self._idea("gale")
        mission1 = self._mission(idea, goal="blocked one")
        mission2 = self._mission(idea, goal="blocked two")

        def blocked(mission, title):
            decision = self.graph.put_node("Decision", {
                "kind": "pipeline_recovery", "title": title,
                "options": ["approve", "resume", "defer"],
                "mission_id": mission.id,
            }, {"creator": "agentos", "mission": mission.id})
            self.graph.put_edge(decision.id, mission.id, "decides")
            return decision

        blocked1 = blocked(mission1, "Blocked one")
        blocked2 = blocked(mission2, "Blocked two")
        notifier.notify(blocked1)
        notifier.notify(blocked2)
        notifier.flush_due_digests()  # BLOCKED hold-down is zero
        self.assertEqual(
            sorted(self.apns.decisions), sorted([blocked1.id, blocked2.id]))
        self.assertEqual(self.apns.digests, [])

    def test_fire_time_revalidation_drops_answered_member_to_singleton(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        idea = self._idea("hana")
        mission1 = self._mission(idea, goal="one")
        mission2 = self._mission(idea, goal="two")
        decision1 = self._approval(mission1, "Approve one")
        decision2 = self._approval(mission2, "Approve two")
        notifier.notify(decision1)
        notifier.notify(decision2)
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "hana"})
        self.graph.put_edge(answer.id, decision1.id, "answers")
        self._fire_due(notifier)

        self.assertEqual(self.apns.digests, [])
        self.assertEqual(self.apns.decisions, [decision2.id])
        suppressed = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SUPPRESSED
            and node.payload.get("decision") == decision1.id
        ]
        self.assertEqual(len(suppressed), 1)
        self.assertEqual(suppressed[0].payload["reason"], "answered_or_superseded")

    def test_fire_time_revalidation_to_zero_sends_nothing(self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        idea = self._idea("ivy")
        mission1 = self._mission(idea, goal="a")
        mission2 = self._mission(idea, goal="b")
        decision1 = self._approval(mission1, "A")
        decision2 = self._approval(mission2, "B")
        notifier.notify(decision1)
        notifier.notify(decision2)
        for decision in (decision1, decision2):
            answer = self.graph.put_node(
                "Answer", {"choice": "discard"}, {"creator": "ivy"})
            self.graph.put_edge(answer.id, decision.id, "answers")
        self._fire_due(notifier)
        self.assertEqual(self.apns.decisions, [])
        self.assertEqual(self.apns.digests, [])

    def test_ambiguous_batch_outcome_is_recorded_without_a_verdict_and_never_replayed(
            self) -> None:
        channel = ScriptedChannel("apns")
        channel.script({"ok": None})
        notifier = Notifier(self.graph, channels=[channel], now=self.clock)
        idea = self._idea("jill")
        mission1 = self._mission(idea, goal="a")
        mission2 = self._mission(idea, goal="b")
        notifier.notify(self._approval(mission1, "A"))
        notifier.notify(self._approval(mission2, "B"))
        self._fire_due(notifier)

        self.assertEqual(len(channel.digests), 1)
        outcomes = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH
        ]
        self.assertEqual(len(outcomes), 1)
        self.assertIsNone(outcomes[0].payload["ok"])

        restarted = Notifier(self.graph, channels=[channel], now=self.clock)
        restarted.flush_due_digests()
        self.assertEqual(len(channel.digests), 1)
        outcomes_after = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH
        ]
        self.assertEqual(len(outcomes_after), 1)

    def test_restart_reconstructs_an_in_flight_batch_attempt_without_replay(
            self) -> None:
        notifier = Notifier(self.graph, channels=[self.apns], now=self.clock)
        idea = self._idea("liam")
        mission1 = self._mission(idea, goal="a")
        mission2 = self._mission(idea, goal="b")
        decision1 = self._approval(mission1, "A")
        decision2 = self._approval(mission2, "B")
        notifier.notify(decision1)
        notifier.notify(decision2)
        self.clock.advance(NEEDS_YOU_HOLD_DOWN_SECONDS)
        schedules = {
            node.payload["decision"]: node
            for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == EFFECT_DECISION_PUSH_SCHEDULED
        }
        member_entries = [
            {
                "decision": decision.id, "mission": mission.id,
                "schedule_receipt_id": schedules[decision.id].id,
                "episode_id": attention_module.approval_member_identity(
                    mission.id, decision.id),
                "title": decision.payload["title"],
            }
            for decision, mission in (
                (decision1, mission1), (decision2, mission2))
        ]
        # Durable state left behind by a process killed after crossing the
        # attempt boundary but before the provider call returned.
        attempt = self.graph.put_node(
            "Receipt", {
                "effect": EFFECT_APPROVAL_BATCH_ATTEMPT,
                "channel": self.apns.channel_id, "creator": "liam",
                "episode_id": "episode-x", "provider_item_id": "episode-x",
                "count": 2, "members": member_entries,
                "attempted_at": self.clock.value,
            }, {"creator": "agentos"},
        )
        for entry in member_entries:
            self.graph.put_edge(attempt.id, entry["decision"], "receipt_of")

        restarted = Notifier(self.graph, channels=[self.apns], now=self.clock)
        restarted.flush_due_digests()
        self.assertEqual(self.apns.decisions, [])
        self.assertEqual(self.apns.digests, [])
        outcomes = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == EFFECT_APPROVAL_BATCH
        ]
        self.assertEqual(outcomes, [])


class QuietHoursTest(NativeNotifierCase):
    def setUp(self):
        from agentos.policy import PolicyStore
        super().setUp()
        # A private store: only the keys a test saves differ from defaults.
        self.store = PolicyStore(self.root / "policy.json", graph=self.graph)
        store_patch = patch("agentos.policy._store", return_value=self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.channel = Channel("apns")
        self.notifier = Notifier(self.graph, channels=[self.channel], now=self.clock)

    @staticmethod
    def epoch(value):
        return datetime.fromisoformat(value).timestamp()

    def configure(self, window="22:00-07:00", timezone="UTC"):
        self.store.set_value("notify.quiet_hours", window, "test")
        self.store.set_value("notify.quiet_hours_timezone", timezone, "test")

    def decision(self, **payload):
        return self.graph.put_node("Decision", {
            "title": "Choose", "options": ["acknowledge"], **payload,
        }, {"creator": "test"})

    def receipts(self, effect):
        return [node for node in self.graph.nodes_of_type("Receipt")
                if node.payload.get("effect") == effect]

    def test_policy_registry_and_rejected_values_never_write_an_override(self):
        from agentos.policy import REGISTRY, PolicyError
        for key, default in (("notify.quiet_hours", ""), ("notify.quiet_hours_timezone", "UTC")):
            entry = REGISTRY[key]
            self.assertEqual((entry.type, entry.default, entry.category),
                             ("string", default, "delivery"))
        invalid = [("notify.quiet_hours", value) for value in
                   ("25:00-07:00", "2200", "22:00-07:60", "07:00-07:00")]
        invalid.append(("notify.quiet_hours_timezone", "Unknown/Nowhere"))
        for key, value in invalid:
            with self.subTest(key=key, value=value), self.assertRaises(PolicyError):
                self.store.set_value(key, value, "test")
            self.assertFalse(self.store.path.exists())
        self.configure()
        saved = self.store.path.read_bytes()
        with self.assertRaises(PolicyError):
            self.store.set_value("notify.quiet_hours", "2200", "test")
        self.assertEqual(self.store.path.read_bytes(), saved)
        self.assertEqual(self.store.get_string("notify.quiet_hours"), "22:00-07:00")

    def test_window_parsing_and_exact_overnight_and_daytime_boundaries(self):
        from agentos.notification_decision import parse_quiet_hours, quiet_hours_status
        self.assertIsNone(parse_quiet_hours(""))
        self.assertEqual(parse_quiet_hours("22:00-07:00"), (1320, 420))
        for value in (None, "2200", "24:00-07:00", "7:00-08:00", "22:00-07:00\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_quiet_hours(value)
        for now, active, boundary in (
                ("2026-07-01T21:59:59+00:00", False, "2026-07-01T22:00:00+00:00"),
                ("2026-07-01T22:00:00+00:00", True, "2026-07-02T07:00:00+00:00"),
                ("2026-07-02T06:59:59+00:00", True, "2026-07-02T07:00:00+00:00"),
                ("2026-07-02T07:00:00+00:00", False, "2026-07-02T22:00:00+00:00")):
            self.assertEqual(quiet_hours_status(self.epoch(now), "22:00-07:00", "UTC"),
                             (active, self.epoch(boundary)))
        self.assertEqual(quiet_hours_status(self.epoch("2026-07-02T12:00:00+00:00"),
                                            "09:00-17:00", "UTC"),
                         (True, self.epoch("2026-07-02T17:00:00+00:00")))
        self.assertEqual(quiet_hours_status(self.clock(), "", "UTC"), (False, None))

    def test_dst_gap_and_repeated_hour_boundaries(self):
        from agentos.notification_decision import quiet_hours_status
        for now, window, end in (
                ("2026-03-08T01:59:00-05:00", "22:00-07:00", "2026-03-08T07:00:00-04:00"),
                ("2026-03-08T03:00:00-04:00", "22:00-02:30", "2026-03-08T03:30:00-04:00"),
                ("2026-11-01T01:45:00-04:00", "00:30-01:30", "2026-11-01T01:30:00-05:00"),
                ("2026-11-01T01:15:00-05:00", "00:30-01:30", "2026-11-01T01:30:00-05:00")):
            with self.subTest(now=now, window=window):
                self.assertEqual(quiet_hours_status(self.epoch(now), window, "America/New_York"),
                                 (True, self.epoch(end)))
                self.assertFalse(quiet_hours_status(self.epoch(end), window, "America/New_York")[0])

    def assert_deferral(self, start, end, timezone="UTC"):
        self.configure(timezone=timezone)
        self.clock.value = self.epoch(start)
        decision = self.decision()
        self.notifier.notify(decision)
        self.notifier.notify(decision)
        receipts = self.receipts(EFFECT_DECISION_PUSH_SCHEDULED)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].payload["fire_at"], self.epoch(end))
        self.assertEqual(receipts[0].payload["deferred_until"], self.epoch(end))
        self.assertIs(receipts[0].payload["quiet_hours"], True)
        self.clock.value = self.epoch(end) - 1
        self.assertEqual(self.notifier.flush_due_digests(), [])
        # Reconstruct the notifier to prove the receipt carries the deferral.
        restarted = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.clock.advance(1)
        restarted.flush_due_digests()
        restarted.notify(decision)
        restarted.flush_due_digests()
        self.assertEqual(self.channel.decisions, [decision.id])
        self.assertEqual(len(self.receipts(EFFECT_NOTIFICATION_ATTEMPT)), 1)

    def test_needs_you_overnight_deferral_and_duplicate_suppression(self):
        self.assert_deferral("2026-07-01T23:00:00+00:00", "2026-07-02T07:00:00+00:00")

    def test_needs_you_at_0659_ends_before_ordinary_hold_down(self):
        self.assert_deferral("2026-07-02T06:59:00+00:00", "2026-07-02T07:00:00+00:00")

    def test_needs_you_deferral_on_spring_dst_day(self):
        self.assert_deferral("2026-03-08T01:59:00-05:00", "2026-03-08T07:00:00-04:00",
                             "America/New_York")

    def test_needs_you_deferral_on_fall_dst_day(self):
        self.assert_deferral("2026-11-01T00:30:00-04:00", "2026-11-01T07:00:00-05:00",
                             "America/New_York")

    def test_blocked_and_owner_required_keep_existing_schedule(self):
        self.configure()
        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        blocked = self.decision(kind="pipeline_recovery")
        owner = self.decision(owner_required=True)
        self.notifier.notify(blocked)
        self.notifier.notify(owner)
        schedules = {node.payload["decision"]: node.payload
                     for node in self.receipts(EFFECT_DECISION_PUSH_SCHEDULED)}
        self.assertEqual(schedules[blocked.id]["fire_at"], self.clock())
        self.assertEqual(schedules[owner.id]["fire_at"], self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)
        for payload in schedules.values():
            self.assertNotIn("quiet_hours", payload)
        self.notifier.flush_due_digests()
        self.assertEqual(self.channel.decisions, [blocked.id])
        self.clock.advance(NEEDS_YOU_HOLD_DOWN_SECONDS)
        self.notifier.flush_due_digests()
        self.assertEqual(self.channel.decisions, [blocked.id, owner.id])

    def test_saved_policy_changes_do_not_move_existing_schedule(self):
        self.clock.value = self.epoch("2026-07-01T23:00:00+00:00")
        decision = self.decision()
        self.notifier.notify(decision)
        self.configure()
        self.clock.advance(NEEDS_YOU_HOLD_DOWN_SECONDS)
        self.notifier.flush_due_digests()
        self.assertEqual(self.channel.decisions, [decision.id])

    def prefer(self, person, workspace="local", **body):
        """Save a disposable per-person override in this test's operational.db."""
        from agentos.push import save_notification_preferences
        save_notification_preferences(self.root / "operational.db", workspace, person, body)

    def recipient_schedule(self, decision, person, workspace="local"):
        from agentos.notification_decision import scheduled
        tier = notification_tier_for_decision(decision)
        return scheduled(decision, self.channel, self.clock(), tier,
                         self.notifier._hold_down_seconds(tier),
                         operational_path=self.root / "operational.db",
                         workspace=workspace, person=person)

    def test_recipients_with_distinct_quiet_windows_get_their_own_fire_at(self):
        from agentos.notification_decision import scheduled
        self.clock.value = self.epoch("2026-07-02T06:30:00+00:00")
        self.prefer("alex", quiet_hours="22:00-07:00", quiet_hours_timezone="UTC")
        self.prefer("sam", quiet_hours="23:00-08:00", quiet_hours_timezone="America/New_York")
        decision = self.decision()
        self.assertEqual(notification_tier_for_decision(decision), TIER_NEEDS_YOU)
        alex = self.recipient_schedule(decision, "alex")
        sam = self.recipient_schedule(decision, "sam")
        for payload, person, end in ((alex, "alex", "2026-07-02T07:00:00+00:00"),
                                     (sam, "sam", "2026-07-02T08:00:00-04:00")):
            self.assertEqual(payload["recipient"], {"workspace": "local", "person": person})
            self.assertEqual((payload["fire_at"], payload["deferred_until"]),
                             (self.epoch(end), self.epoch(end)))
            self.assertIs(payload["quiet_hours"], True)
            self.assertEqual(payload["decision"], decision.id)
        self.assertNotEqual(alex["fire_at"], sam["fire_at"])
        # Turning sam's quiet hours off moves only sam's calculation.
        self.prefer("sam", quiet_hours="")
        self.assertEqual(self.recipient_schedule(decision, "alex"), alex)
        sam_after = self.recipient_schedule(decision, "sam")
        self.assertEqual(sam_after["fire_at"], self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)
        self.assertNotIn("quiet_hours", sam_after)
        # The installation-only builder keeps its unscoped receipt shape.
        unscoped = scheduled(decision, self.channel, self.clock(), TIER_NEEDS_YOU,
                             NEEDS_YOU_HOLD_DOWN_SECONDS)
        self.assertNotIn("recipient", unscoped)
        self.assertEqual(unscoped["fire_at"], self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)

    def test_recipient_scope_inherits_fields_isolates_workspaces_and_needs_identity(self):
        from agentos.notification_decision import scheduled
        self.configure("22:00-07:00", "America/New_York")
        self.clock.value = self.epoch("2026-07-02T10:30:00+00:00")  # 06:30 in New York
        self.prefer("alex", quiet_hours="05:00-11:00")
        self.prefer("sam", quiet_hours_timezone="America/Los_Angeles")
        self.prefer("alex", workspace="elsewhere", quiet_hours="")
        decision = self.decision()
        held = self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS
        for person, workspace, fire_at in (
                ("alex", "local", self.epoch("2026-07-02T11:00:00-04:00")),
                ("sam", "local", self.epoch("2026-07-02T07:00:00-07:00")),
                ("pat", "local", self.epoch("2026-07-02T07:00:00-04:00")),
                ("alex", "elsewhere", held),
                ("pat", "elsewhere", self.epoch("2026-07-02T07:00:00-04:00"))):
            with self.subTest(person=person, workspace=workspace):
                payload = self.recipient_schedule(decision, person, workspace)
                self.assertEqual(payload["fire_at"], fire_at)
                self.assertEqual(payload["recipient"], {"workspace": workspace, "person": person})
        refused = self.root / "refused.db"
        for identity in ({"workspace": "local"}, {"person": "alex"},
                         {"workspace": "local", "person": "alex"},
                         {"operational_path": refused, "workspace": "local"},
                         {"operational_path": refused, "person": "alex"},
                         {"operational_path": refused, "workspace": "", "person": "alex"},
                         {"operational_path": refused, "workspace": "local", "person": " "},
                         {"operational_path": refused, "workspace": "local", "person": 7}):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                scheduled(decision, self.channel, self.clock(), TIER_NEEDS_YOU,
                          NEEDS_YOU_HOLD_DOWN_SECONDS, **identity)
        self.assertFalse(refused.exists())

    def test_recipient_scope_keeps_hold_down_boundaries_and_dst(self):
        self.prefer("alex", quiet_hours="22:00-07:00", quiet_hours_timezone="UTC")
        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        blocked = self.recipient_schedule(self.decision(kind="pipeline_recovery"), "alex")
        owner = self.recipient_schedule(self.decision(owner_required=True), "alex")
        self.assertEqual(blocked["fire_at"], self.clock())
        self.assertEqual(owner["fire_at"], self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)
        for payload in (blocked, owner):
            self.assertNotIn("quiet_hours", payload)
            self.assertEqual(payload["recipient"], {"workspace": "local", "person": "alex"})
        self.prefer("sam", quiet_hours_timezone="America/New_York", quiet_hours="22:00-07:00")
        decision = self.decision()
        for person, now, fire_at in (
                ("alex", "2026-07-02T06:59:59+00:00", "2026-07-02T07:00:00+00:00"),
                ("alex", "2026-07-02T07:00:00+00:00", None),
                ("alex", "2026-07-01T22:00:00+00:00", "2026-07-02T07:00:00+00:00"),
                ("sam", "2026-03-08T01:59:00-05:00", "2026-03-08T07:00:00-04:00"),
                ("sam", "2026-11-01T00:30:00-04:00", "2026-11-01T07:00:00-05:00")):
            with self.subTest(person=person, now=now):
                self.clock.value = self.epoch(now)
                expected = (self.epoch(fire_at) if fire_at
                            else self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)
                self.assertEqual(self.recipient_schedule(decision, person)["fire_at"], expected)

    def enqueue_state(self, label):
        self._state_notifier(self.notifier)
        self._terminal(label, twice=True)

    def test_digest_age_is_held_then_all_members_flush_once_after_restart(self):
        self.configure()
        self.clock.value = self.epoch("2026-07-01T23:00:00+00:00")
        self.enqueue_state("older member")
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        self.enqueue_state("late member")
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(len(self.receipts(EFFECT_STATE_NOTIFICATION)), 2)
        self.assertEqual(self.receipts(EFFECT_NOTIFICATION_DIGEST_ATTEMPT), [])
        self.notifier = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.clock.advance(60)
        outcomes = self.notifier.flush_due_digests()
        self.assertEqual(outcomes[0]["member_count"], 2)
        self.assertEqual(len(self.channel.digests), 1)
        for title in ("older member", "late member"):
            self.assertIn(title, self.channel.digests[0]["body"])
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(len(self.receipts(EFFECT_NOTIFICATION_DIGEST_ATTEMPT)), 1)

    def test_lone_0659_digest_member_flushes_at_0700_below_age_and_count(self):
        self.configure()
        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        self.enqueue_state("late lone member")
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.clock.advance(60)
        self.assertEqual(self.notifier.flush_due_digests()[0]["member_count"], 1)
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(len(self.channel.digests), 1)

    def test_member_queued_before_quiet_hours_releases_below_maximum_age(self):
        self.configure()
        self.store.set_value("notify.digest_max_age_seconds", 86400, "test")
        self.clock.value = self.epoch("2026-07-01T21:59:00+00:00")
        self.enqueue_state("waiting before quiet hours")
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.clock.advance(60)
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.clock.value = self.epoch("2026-07-02T07:00:00+00:00")
        self.assertEqual(self.notifier.flush_due_digests()[0]["member_count"], 1)
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(len(self.channel.digests), 1)

    def test_count_threshold_holds_state_and_fyi_decision_paths(self):
        self.configure()
        self.store.set_value("notify.digest_max_count", 1, "test")
        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        self.enqueue_state("state at count threshold")
        decision = self.decision(kind="queue_groom_retirement")
        self.notifier.notify(decision)
        self.notifier.notify(decision)
        self.assertEqual(len(self.receipts(EFFECT_STATE_NOTIFICATION)), 2)
        self.assertEqual(self.channel.digests, [])
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(self.receipts(EFFECT_NOTIFICATION_DIGEST_ATTEMPT), [])
        self.clock.advance(60)
        self.assertEqual(self.notifier.flush_due_digests()[0]["member_count"], 2)
        self.assertEqual(self.notifier.flush_due_digests(), [])
        self.assertEqual(len(self.channel.digests), 1)

class QuietHoursPreferencesEndpointTest(NativeNotifierCase):
    """The preferences route through the real native handler. It reads the
    quiet-hours projection only; no Notifier delivery path runs here.

    The served project principal is the owner's Agent API principal, so the
    owner's browser login and the owner's bearer token reach one identity, as
    on the live core. Its push devices live in the native push registry.
    """

    def setUp(self):
        from agentos.policy import PolicyStore
        from agentos.storage.bearer import CredentialAdmin
        from agentos.storage.database import Scope
        from agentos.storage.project_graph import ProjectGraph
        super().setUp()
        workspace = self.scope.workspace
        owner = self.identities.principal(
            workspace, self.identities.person(workspace, "owner"),
            provider="legacy-agent-api", subject="preferences-owner")
        self.identities.membership(workspace, self.project, owner, "owner")
        CredentialAdmin(self.admin, workspace).enroll(
            "preferences-owner", "preferences-test-token")
        self.graph = ProjectGraph(self.database, Scope(workspace, owner), self.project)
        self.graph.runtime_config = {"browser_login": "brian@github"}
        self.store = PolicyStore(self.root / "policy.json", graph=self.graph)
        store_patch = patch("agentos.policy._store", return_value=self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)

    epoch = staticmethod(QuietHoursTest.epoch)
    configure = QuietHoursTest.configure

    def test_preferences_endpoint_json_and_auth_before_and_after_override(self):
        from agentos.push import register_device
        from agentos.server import Jobs, make_handler
        from agentos.storage.runtime import http_authority
        service = self.make_service()
        jobs = Jobs()
        self.addCleanup(jobs.close)
        with patch("agentos.server._served_build", return_value={
                "commit": "a" * 40, "tree": "b" * 40, "exact": True,
                "expected_match": True, "reason": None}):
            handler = make_handler(service, jobs, ts_identity="brian@github",
                                   **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)

        class BufferedRequest:
            def __init__(self, login, path, token):
                authorization = f"Authorization: Bearer {token}\r\n" if token else ""
                self.input = io.BytesIO((f"GET {path} HTTP/1.0\r\n"
                                        f"Tailscale-User-Login: {login}\r\n"
                                        f"{authorization}\r\n").encode())
                self.output = io.BytesIO()

            def makefile(self, *_args):
                return self.input

            def sendall(self, data):
                self.output.write(data)

        def get(login="brian@github", path="/api/v1/notifications/preferences", token=None):
            request = BufferedRequest(login, path, token)
            handler(request, ("127.0.0.1", 12345), None)
            headers, body = request.output.getvalue().split(b"\r\n\r\n", 1)
            self.assertIn(b"Content-Type: application/json", headers)
            return int(headers.split()[1]), json.loads(body)

        self.clock.value = self.epoch("2026-07-02T06:59:00+00:00")
        agent_path = "/api/agent/v1/notifications/preferences"
        with patch("agentos.server.time.time", self.clock):
            status, before = get()
            self.assertEqual(status, 200)
            self.assertEqual(get(path=agent_path, token="preferences-test-token"), (200, before))
            self.assertEqual(get(path=agent_path)[0], 401)
            self.assertEqual(get(path=agent_path, token="wrong-token")[0], 401)
            self.assertEqual(before["quiet_hours"], {
                "window": "", "timezone": "UTC", "active": False, "next_boundary_at": None})
            self.assertEqual(before["delivery"], {"web_queue": True, "push_devices": 0})
            register_device(self.graph, {"device_id": "quiet-test", "token": "a" * 64,
                "bundle_id": "com.btm.agentos", "environment": "sandbox"},
                operational_path=Path(service.state_root) / "operational.db")
            self.configure(timezone="America/New_York")
            status, after = get()
            self.assertEqual(status, 200)
            self.assertEqual(get(path=agent_path, token="preferences-test-token"), (200, after))
            self.assertEqual(after["quiet_hours"], {"window": "22:00-07:00",
                "timezone": "America/New_York", "active": True,
                "next_boundary_at": self.epoch("2026-07-02T07:00:00-04:00")})
            self.assertEqual(after["delivery"], {"web_queue": True, "push_devices": 1})
            self.assertEqual(after["summaries"], {"max_count": 5, "max_age_seconds": 600})
            self.assertEqual(after["events"][TIER_BLOCKED]["quiet_hours"], "bypass")
            self.assertIs(after["events"][TIER_BLOCKED]["interrupt"], True)
            needs = after["events"][TIER_NEEDS_YOU]
            self.assertIs(needs["interrupt"], True)
            self.assertEqual(needs["quiet_hours"], "defer")
            self.assertEqual(needs["hold_down_seconds"], NEEDS_YOU_HOLD_DOWN_SECONDS)
            self.assertIs(needs["owner_required_bypasses_quiet_hours"], True)
            self.assertIs(after["events"][TIER_FYI]["summarized"], True)
            self.assertIs(after["events"][TIER_FYI]["interrupt"], False)
            for path in ("/api/v1/notifications/preferences", "/api/v1/policy"):
                self.assertEqual(get("someone-else", path)[0], 403)
            self.clock.value = self.epoch("2026-07-02T07:00:00-04:00")
            self.assertFalse(get()[1]["quiet_hours"]["active"])


class RecipientDeliveryTest(NativeNotifierCase):
    """Per-recipient Decision pushes through the real APNs channel.

    The owner and a second writer each have a native push registration and
    their own saved quiet hours. A fake transport records which device each
    provider request targets; no request leaves the process.
    """

    OWNER_TOKEN, SAM_TOKEN = "a" * 64, "b" * 64

    def setUp(self):
        from agentos.policy import PolicyStore
        from agentos.push import register_device
        from agentos.storage.database import Scope
        from agentos.storage.project_graph import ProjectGraph
        super().setUp()
        self.store = PolicyStore(self.root / "policy.json", graph=self.graph)
        self.enterContext(patch("agentos.policy._store", return_value=self.store))
        workspace = self.scope.workspace
        self.sam_id = self.identities.principal(
            workspace, self.identities.person(workspace, "sam"), provider="test", subject=f"sam-{self.id()}")
        self.identities.membership(workspace, self.project, self.sam_id, "writer")
        self.operational = self.root / "operational.db"
        for graph, token in ((self.graph, self.OWNER_TOKEN),
                             (ProjectGraph(self.database, Scope(workspace, self.sam_id), self.project), self.SAM_TOKEN)):
            register_device(graph, {"device_id": f"device-{token[0]}-test", "token": token,
                                    "bundle_id": "com.btm.agentos", "environment": "sandbox"},
                            operational_path=self.operational)
        self.owner = {"workspace": str(workspace), "person": str(self.scope.principal)}
        self.sam = {"workspace": str(workspace), "person": str(self.sam_id)}
        self.prefer(self.owner, quiet_hours="22:00-07:00", quiet_hours_timezone="UTC")
        self.prefer(self.sam, quiet_hours="23:00-08:00", quiet_hours_timezone="America/New_York")
        self.calls, self.failing, self.before_send = [], set(), None
        self.channel = APNSChannel(self.graph, self.operational,
                                   APNSConfig("KEY1", "TEAM1", ec.generate_private_key(ec.SECP256R1())), self)
        self.channel.background_delivery = False
        self.notifier = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.clock.value = self.epoch("2026-07-02T06:30:00+00:00")  # 02:30 in New York

    epoch = staticmethod(QuietHoursTest.epoch)

    def post(self, url, *, headers, content):
        """The fake APNs transport: one recorded request per device."""
        token = url.rsplit("/", 1)[1]
        if self.before_send:
            self.before_send(token)
        self.calls.append((token, json.loads(content)))

        class Response:
            status_code = 500 if token in self.failing else 200

            def json(self):
                return {"reason": "InternalServerError"} if self.status_code == 500 else {}
        return Response()

    def prefer(self, recipient, **body):
        from agentos.push import save_notification_preferences
        save_notification_preferences(self.operational, recipient["workspace"], recipient["person"], body)

    def decision(self, title="Choose", **payload):
        return self.graph.put_node("Decision", {"title": title, "options": ["acknowledge"], **payload},
                                   {"creator": "test"})

    def receipts(self, effect, decision=None):
        return [node for node in self.graph.nodes_of_type("Receipt") if node.payload.get("effect") == effect
                and (decision is None or node.payload.get("decision") == decision.id)]

    def fire_at(self, decision):
        return {node.payload["recipient"]["person"]: node.payload["fire_at"]
                for node in self.receipts(EFFECT_DECISION_PUSH_SCHEDULED, decision)}

    def sent(self):
        return [token for token, _ in self.calls]

    def flush_at(self, when):
        self.clock.value = self.epoch(when)
        return self.notifier.flush_due_digests()

    def test_recipients_are_owner_and_authorized_people_with_devices(self):
        from uuid import uuid4
        workspace = self.scope.workspace
        quiet = self.identities.principal(workspace, self.identities.person(workspace, "quiet"),
                                          provider="test", subject=f"quiet-{self.id()}")
        self.identities.membership(workspace, self.project, quiet, "writer")
        for person in ("alex", str(self.reader), str(quiet), str(self.sam_id).upper(), str(uuid4())):
            self.prefer({"workspace": str(workspace), "person": person}, quiet_hours="")
        self.prefer({"workspace": "local", "person": str(self.sam_id)}, quiet_hours="")
        # Only the owner and the writer with a device; nobody without access or devices.
        self.assertEqual(self.channel.recipients(), [self.owner, self.sam])

    def test_saved_quiet_hours_give_each_recipient_a_separate_schedule(self):
        first = self.decision()
        self.assertEqual(notification_tier_for_decision(first), TIER_NEEDS_YOU)
        self.notifier.notify(first)
        self.notifier.notify(first)
        expected = {self.owner["person"]: self.epoch("2026-07-02T07:00:00+00:00"),
                    self.sam["person"]: self.epoch("2026-07-02T08:00:00-04:00")}
        self.assertEqual(self.fire_at(first), expected)
        self.assertEqual(len(self.receipts(EFFECT_DECISION_PUSH_SCHEDULED, first)), 2)
        # Turning off sam's quiet hours moves only sam's next schedule.
        self.prefer(self.sam, quiet_hours="")
        second = self.decision("Second")
        self.notifier.notify(second)
        self.assertEqual(self.fire_at(first), expected)
        self.assertEqual(self.fire_at(second), {
            self.owner["person"]: self.epoch("2026-07-02T07:00:00+00:00"),
            self.sam["person"]: self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS})
        # BLOCKED and owner-required Decisions keep their exemptions per recipient.
        self.prefer(self.sam, quiet_hours="23:00-08:00")
        blocked, owner_required = self.decision(kind="pipeline_recovery"), self.decision(owner_required=True)
        self.notifier.notify(blocked)
        self.notifier.notify(owner_required)
        for decision, fire_at in ((blocked, self.clock()), (owner_required, self.clock() + NEEDS_YOU_HOLD_DOWN_SECONDS)):
            schedules = self.receipts(EFFECT_DECISION_PUSH_SCHEDULED, decision)
            self.assertEqual({node.payload["fire_at"] for node in schedules}, {fire_at})
            self.assertEqual(sorted(node.payload["recipient"]["person"] for node in schedules),
                             sorted((self.owner["person"], self.sam["person"])))
            self.assertFalse(any("quiet_hours" in node.payload for node in schedules))

    def test_each_push_reaches_only_its_recipient_at_their_fire_at(self):
        decision = self.decision()
        self.notifier.notify(decision)
        self.assertEqual(self.flush_at("2026-07-02T06:59:59+00:00"), [])
        self.flush_at("2026-07-02T07:00:00+00:00")
        self.assertEqual(self.sent(), [self.OWNER_TOKEN])
        # The owner's completed delivery leaves sam's schedule pending.
        self.assertEqual(self.flush_at("2026-07-02T07:59:59-04:00"), [])
        outcomes = self.flush_at("2026-07-02T08:00:00-04:00")
        self.assertEqual([outcome.get("recipient") for outcome in outcomes], [self.sam])
        self.assertEqual(self.sent(), [self.OWNER_TOKEN, self.SAM_TOKEN])
        self.assertEqual([payload["decision"] for _, payload in self.calls], [decision.id] * 2)
        self.assertEqual(self.flush_at("2026-07-03T00:00:00+00:00"), [])
        self.assertEqual(len(self.calls), 2)
        recorded = {node.payload["recipient"]["person"]: node.payload["ok"]
                    for node in self.receipts(EFFECT_DECISION_NOTIFICATION, decision)}
        self.assertEqual(recorded, {self.owner["person"]: True, self.sam["person"]: True})

    def test_failures_duplicates_answers_and_fencing_never_resend(self):
        from concurrent.futures import ThreadPoolExecutor
        from agentos.storage import recovery
        from agentos.storage.database import StorageError
        decision = self.decision()
        self.notifier.notify(decision)
        self.failing.add(self.OWNER_TOKEN)

        def attempted(token):
            # Durable before provider I/O: the recipient's attempt is committed.
            person = self.owner["person"] if token == self.OWNER_TOKEN else self.sam["person"]
            self.assertIn(person, [node.payload["recipient"]["person"]
                                   for node in self.receipts(EFFECT_NOTIFICATION_ATTEMPT, decision)])
        self.before_send = attempted
        self.clock.value = self.epoch("2026-07-02T07:00:00+00:00")
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.notifier.flush_due_digests(), range(3)))
        self.assertEqual(self.sent(), [self.OWNER_TOKEN])
        [failed] = self.receipts(EFFECT_DECISION_NOTIFICATION, decision)
        self.assertEqual((failed.payload["ok"], failed.payload["recipient"]), (False, self.owner))
        self.flush_at("2026-07-02T07:30:00+00:00")
        self.assertEqual(self.sent(), [self.OWNER_TOKEN])
        # Answered before sam's fire_at: sam's push is suppressed, once.
        answer = self.graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "test"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        outcomes = self.flush_at("2026-07-02T08:00:00-04:00")
        self.assertEqual([(row["suppressed"], row["recipient"]) for row in outcomes], [(True, self.sam)])
        self.assertEqual(self.flush_at("2026-07-02T09:00:00-04:00"), [])
        self.assertEqual(len(self.receipts(EFFECT_DECISION_PUSH_SUPPRESSED, decision)), 1)
        self.assertEqual(self.sent(), [self.OWNER_TOKEN])
        # A fenced worker claims nothing and sends nothing.
        blocked = self.decision(kind="pipeline_recovery")
        self.notifier.notify(blocked)
        recovery.fence_project(self.graph.database, self.graph.scope, self.graph.project, reason="recipient test")
        with self.assertRaises(StorageError):
            self.notifier.flush_due_digests()
        self.assertEqual(self.receipts(EFFECT_NOTIFICATION_ATTEMPT, blocked), [])
        self.assertEqual(self.sent(), [self.OWNER_TOKEN])

    def test_native_claims_keep_recipients_and_decision_wide_receipts(self):
        from agentos.storage.notification_decisions import attempt_count
        from agentos.storage.notification_pending import scheduled as due
        from agentos.storage.notification_schedules import reserve
        blocked, legacy = self.decision("Blocked", kind="pipeline_recovery"), self.decision("Legacy")
        self.notifier.notify(blocked)

        def recipients():
            with self.graph.transaction() as tx:
                return sorted(node.payload.get("recipient", {}).get("person", "")
                              for node in due(tx, ["apns"], self.clock()))
        self.assertEqual(recipients(), sorted((self.owner["person"], self.sam["person"])))
        [(_, attempt, _)], _ = reserve(self.notifier, self.clock())
        self.assertIn(attempt.payload["recipient"], (self.owner, self.sam))
        claimed = attempt.payload["recipient"]["person"]
        self.assertEqual(recipients(), [person for person in (self.owner["person"], self.sam["person"])
                                        if person != claimed])
        with self.graph.transaction() as tx:
            self.assertEqual([attempt_count(tx, "apns", self.clock(), 3600, recipient)
                              for recipient in (None, self.owner, self.sam)], [1, 1, 1])
        # A Decision-wide receipt from before per-recipient delivery still
        # resolves every recipient's schedule for that Decision.
        for recipient in (self.owner, self.sam):
            self.graph.put_node("Receipt", {"effect": EFFECT_DECISION_PUSH_SCHEDULED, "channel": "apns",
                "decision": legacy.id, "tier": TIER_NEEDS_YOU, "scheduled_at": self.clock(),
                "fire_at": self.clock(), "recipient": recipient}, {"creator": "agentos"})
        self.graph.put_node("Receipt", {"effect": EFFECT_DECISION_NOTIFICATION, "channel": "apns",
                                        "decision": legacy.id, "ok": True}, {"creator": "agentos"})
        self.assertEqual(len(recipients()), 1)
        self.notifier.flush_due_digests()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.flush_at("2026-07-03T00:00:00+00:00"), [])
        self.assertEqual(self.receipts(EFFECT_NOTIFICATION_ATTEMPT, legacy), [])

    def test_approval_batches_group_per_recipient(self):
        def approval(label):
            decision = self.graph.put_node("Decision", {"title": label, "options": ["approve"]}, {"creator": "test"})
            idea = self.graph.put_node("Idea", {"statement": label}, {"creator": "owner"})
            mission = self.graph.put_node("Mission", {"goal": label, "idea_id": idea.id}, {"creator": "test"})
            self.graph.put_edge(decision.id, mission.id, "decides")
            self.notifier.notify(decision)
            return decision
        members = {approval("Approve one").id, approval("Approve two").id}
        self.flush_at("2026-07-03T00:00:00+00:00")
        self.assertEqual(sorted(self.sent()), [self.OWNER_TOKEN, self.SAM_TOKEN])
        self.assertTrue(all(payload.get("review_batch") and payload["count"] == 2 for _, payload in self.calls))
        batches = self.receipts(EFFECT_APPROVAL_BATCH)
        self.assertEqual(sorted(node.payload["recipient"]["person"] for node in batches),
                         sorted((self.owner["person"], self.sam["person"])))
        self.assertTrue(all({entry["decision"] for entry in node.payload["members"]} == members for node in batches))
        self.assertEqual(self.flush_at("2026-07-04T00:00:00+00:00"), [])

    def test_scoped_targeting_fails_closed(self):
        from uuid import uuid4
        decision = self.decision()
        workspace = self.owner["workspace"]
        refused = (None, {}, "owner", {"workspace": workspace}, {"workspace": workspace, "person": "alex"},
                   {"workspace": "local", "person": self.owner["person"]},
                   {"workspace": workspace, "person": self.owner["person"].upper()},
                   {"workspace": workspace, "person": str(self.reader)},
                   {"workspace": workspace, "person": str(uuid4())},
                   {**self.owner, "device": "all"})
        for recipient in refused:
            with self.subTest(recipient=recipient):
                for result in (self.channel.deliver_to(decision, recipient),
                               self.channel.deliver_notification_to(render_digest([]), recipient)):
                    self.assertEqual((result["ok"], result["error"], result["attempted"]),
                                     (False, "recipient_unavailable", 0))
        self.assertEqual(self.calls, [])
        # A recipient's schedule on a channel without recipient delivery fails
        # its one attempt instead of reaching every device.
        generic = Channel("apns")
        notifier = Notifier(self.graph, channels=[generic], now=self.clock)
        schedule = self.graph.put_node("Receipt", {"effect": EFFECT_DECISION_PUSH_SCHEDULED, "channel": "apns",
            "decision": decision.id, "tier": TIER_NEEDS_YOU, "scheduled_at": self.clock(),
            "fire_at": self.clock(), "recipient": self.sam}, {"creator": "agentos"})
        self.graph.put_edge(schedule.id, decision.id, "receipt_of")
        notifier.flush_due_digests()
        self.assertEqual(generic.decisions, [])
        [outcome] = self.receipts(EFFECT_DECISION_NOTIFICATION, decision)
        self.assertEqual((outcome.payload["ok"], outcome.payload["recipient"]), (False, self.sam))
        self.assertIn("recipient_delivery_unsupported", outcome.payload["result"]["error"])
        self.assertEqual(notifier.flush_due_digests(), [])

    def test_generic_channel_keeps_system_health_paging(self):
        from unittest.mock import Mock
        from agentos.notification_decision import recipient_scoped
        from agentos.system_health import DEPLOY_GATE_RED, SystemHealthPager
        from agentos.worker import write_heartbeat
        self.enterContext(patch("agentos.service.schedule_rebuild", return_value=SettleResult(0, 0)))
        service = self.make_service()
        state = Path(service.state_root)
        state.mkdir(parents=True, exist_ok=True)
        channel = Mock(channel_id="health-fixture", background_delivery=False)
        channel.deliver.return_value = {"ok": True}
        service.notifier = Notifier(self.graph, channels=[channel])
        now = time.time()
        write_heartbeat(state, canaries_ready=True, pid=1, now=now)
        attestation = state / "continuous-deploy.json"
        attestation.write_text(json.dumps({"deployed_commit": "e" * 40, "failed_candidate": {
            "commit": "f" * 40, "detail": "red", "failed_at": now - 60, "failed_modules": ["test_gate"]}}))
        pager = SystemHealthPager(service, started_at=now - 1000, interval=30)
        paged = pager.sweep(now)[DEPLOY_GATE_RED]
        self.assertEqual(paged["status"], "paged")
        service.notifier.flush_due_digests(now + 1)
        self.assertEqual(pager.sweep(now + 30)[DEPLOY_GATE_RED]["decision"], paged["decision"])
        service.notifier.flush_due_digests(now + 31)
        self.assertEqual(channel.deliver.call_count, 1)
        self.assertEqual(channel.deliver.call_args.args[0].id, paged["decision"])
        self.assertTrue(all("recipient" not in node.payload for node in self.graph.nodes_of_type("Receipt")))
        attestation.write_text(json.dumps({"deployed_commit": "f" * 40}))
        self.assertEqual(pager.sweep(now + 60)[DEPLOY_GATE_RED], {"status": "clear", "withdrawn": 1})
        service.notifier.flush_due_digests(now + 61)
        self.assertEqual(channel.deliver.call_count, 1)
        # A Mock answers every attribute, recipients() included (with a
        # non-iterable Mock); it is still a generic channel.
        self.assertFalse(recipient_scoped(channel))
        self.assertTrue(recipient_scoped(self.channel))


class ReviewBatchProviderPayloadTest(NativeNotifierCase):
    """ntfy/APNs semantic payload shape for the review-batch path — hermetic
    (patched urlopen / fake transport), never a real network call."""

    def test_payload_states_review_only_with_exact_count(self) -> None:
        members = [
            {"decision": "d1", "mission": "m1", "title": "Ship the widget"},
            {"decision": "d2", "mission": "m2", "title": "Ship the gadget"},
        ]
        payload = render_approval_batch(members)
        self.assertEqual(payload["count"], 2)
        self.assertIn("2", payload["title"])
        self.assertIn("2", payload["body"])
        self.assertEqual(payload["controls"], ["Review"])
        self.assertTrue(payload["review_batch"])
        self.assertEqual(payload["tier"], TIER_NEEDS_YOU)
        for verb in payload["controls"]:
            self.assertIn(verb, LEGAL_NOTIFICATION_VERBS)

    def test_apns_review_batch_uses_its_own_collapse_identity_with_no_action(
            self) -> None:
        from agentos.push import register_device

        class _Response:
            status_code = 200

            def json(self):
                return {}

        class _Transport:
            def __init__(self):
                self.calls = []

            def post(self, url, *, headers, content):
                self.calls.append((url, dict(headers), json.loads(content)))
                return _Response()

        operational = self.root / "operational.db"
        register_device(self.graph, {
            "device_id": "device-batch-test", "token": "b" * 64,
            "bundle_id": "com.btm.agentos", "environment": "sandbox",
        }, operational_path=operational)
        key = ec.generate_private_key(ec.SECP256R1())
        config = APNSConfig("KEY1", "TEAM1", key)
        transport = _Transport()
        channel = APNSChannel(self.graph, operational, config, transport)
        payload = render_approval_batch([
            {"decision": "d1", "mission": "m1", "title": "One"},
            {"decision": "d2", "mission": "m2", "title": "Two"},
        ])
        payload["delivery_id"] = "batch-identity-1"
        result = channel.deliver_notification(payload)
        self.assertTrue(result["ok"])
        self.assertEqual(len(transport.calls), 1)
        _, _headers, sent = transport.calls[0]
        self.assertEqual(
            sent["aps"]["thread-id"], "agentos.approval-batch-batch-identity-1")
        self.assertEqual(sent["aps"]["category"], "AGENTOS_REVIEW")
        self.assertNotIn("act", sent)
        self.assertEqual(sent.get("count"), 2)


class NotificationActionCapabilityTest(NativeGraphCase):
    """notify.safe_notification_actions: eligibility, minting, and consumption.

    Runs on the PostgreSQL capability store. Hermetic throughout: APNs
    capture uses a fake transport (agentos/apns.py's own seam), so no path
    ever contacts a real provider.
    """

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
        self.identities.bind_checkout(
            self.scope.workspace,
            self.service._native_launch_reconcile.__self__.capacity_store.host,
            f"/fixture/{self.project}", self.project)

    def _enable_switch(self) -> None:
        original = attention_module.policy_mod.get_bool
        patcher = patch(
            "agentos.attention.policy_mod.get_bool",
            side_effect=lambda key, *args, **kwargs: (
                True if key == "notify.safe_notification_actions"
                else original(key, *args, **kwargs)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _interrupted_pipeline_recovery(self, label="interrupted-build"):
        from tools.postgres_pipeline_restart_proof import create
        row = create(self.service, label)
        decision, _ = self.service.delivery._pipeline_recovery_decision(row, observed_at=0)
        return row["mission_id"], row["run_id"], decision

    def _mint(self, decision, choice="defer", now=1000.0):
        return mint_notification_action_capability(
            self.graph, None, decision=decision, choice=choice,
            channel="ntfy", actor="brian", now=now)

    def _consume(self, nonce, **kwargs):
        return consume_notification_action(
            self.graph, None, self.service, nonce=nonce, **kwargs)

    def _capability_rows(self) -> list[dict]:
        from psycopg.rows import dict_row
        with self.admin.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                "SELECT * FROM agentos.notification_actions WHERE workspace_id=%s",
                (self.scope.workspace,)).fetchall()

    def _receipts(self, effect) -> list:
        return [node for node in self.graph.nodes_of_type("Receipt", limit=1000)
                if node.payload.get("effect") == effect]

    def _answers(self, decision):
        return self.graph.neighbors(decision.id, edge_type="answers", direction="in")

    # -- eligibility: kind + option + effect, never the option string alone
    def test_pipeline_recovery_offers_resume_and_defer_never_abandon(self):
        decision = self.graph.put_node("Decision", {
            "kind": "pipeline_recovery", "options": ["resume", "defer", "abandon"],
        }, {"creator": "test"})
        self.assertEqual(
            safe_notification_action_choices(decision),
            frozenset({"resume", "defer"}))

    def test_delivery_recovery_is_never_eligible_despite_resume_or_defer_strings(self):
        decision = self.graph.put_node("Decision", {
            "kind": "delivery_recovery", "options": ["resume", "defer"],
        }, {"creator": "test"})
        self.assertEqual(safe_notification_action_choices(decision), frozenset())

    def test_github_quota_recovery_resume_eligible_only_for_observation_stage(self):
        observation = self.graph.put_node("Decision", {
            "kind": "github_quota_recovery", "quota_stage": "observation",
            "options": ["resume", "defer"],
        }, {"creator": "test"})
        self.assertEqual(
            safe_notification_action_choices(observation),
            frozenset({"resume", "defer"}))
        for stage in ("mechanical_redelivery", "automatic_redelivery",
                      "automatic_merge", "operator_merge"):
            gated = self.graph.put_node("Decision", {
                "kind": "github_quota_recovery", "quota_stage": stage,
                "options": ["resume", "defer"],
            }, {"creator": "test"})
            self.assertEqual(
                safe_notification_action_choices(gated), frozenset({"defer"}),
                f"resume must stay refused for quota_stage={stage}")

    def test_recovery_unpark_offers_keep_parked_never_unpark(self):
        decision = self.graph.put_node("Decision", {
            "kind": "recovery_unpark", "options": ["unpark", "keep_parked"],
        }, {"creator": "test"})
        self.assertEqual(
            safe_notification_action_choices(decision), frozenset({"keep_parked"}))

    def test_generic_and_unlisted_kinds_are_never_eligible(self):
        for payload in (
            {"options": ["approve", "discard", "abandon"]},
            {"kind": "merged_head_mismatch", "options": ["supersede"]},
            {"kind": "envelope_amendment",
             "options": ["approve_amendment", "reject_amendment"]},
        ):
            decision = self.graph.put_node("Decision", payload, {"creator": "test"})
            self.assertEqual(safe_notification_action_choices(decision), frozenset())

    def test_choice_offered_only_if_the_decision_actually_lists_it(self):
        decision = self.graph.put_node("Decision", {
            "kind": "pipeline_recovery", "options": ["defer"],
        }, {"creator": "test"})
        self.assertEqual(safe_notification_action_choices(decision), frozenset({"defer"}))

    # -- minting / the switch ----------------------------------------------
    def test_switch_off_mints_nothing(self):
        _, _, decision = self._interrupted_pipeline_recovery()
        urls = decision_action_capabilities(
            self.graph, self.root / "operational.db", decision, channel_id="ntfy")
        self.assertEqual(urls, {})
        self.assertEqual(self._capability_rows(), [])

    def test_mint_creates_pending_row_and_issuance_receipt_without_raw_nonce(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        urls = decision_action_capabilities(
            self.graph, self.root / "operational.db", decision, channel_id="ntfy", now=1000.0)
        self.assertEqual(set(urls), {"resume", "defer"})
        rows = {row["choice"]: row for row in self._capability_rows()}
        self.assertEqual(set(rows), {"resume", "defer"})
        for choice, url in urls.items():
            self.assertTrue(
                url.startswith("https://agentos-core.example.ts.net/act/"))
            nonce = url.rsplit("/", 1)[-1]
            row = rows[choice]
            self.assertEqual(row["decision_id"], decision.id)
            self.assertEqual(row["state"], "pending")
            self.assertEqual(row["channel"], "ntfy")
            self.assertEqual(row["principal_id"], self.scope.principal)
            self.assertEqual(row["issued_at"], 1000.0)
            self.assertEqual(row["expires_at"] - row["issued_at"], 15 * 60)
            self.assertEqual(
                row["nonce_digest"],
                hashlib.sha256(nonce.encode("ascii")).hexdigest())
            self.assertNotEqual(row["nonce_digest"], nonce)
        receipts = self._receipts(EFFECT_NOTIFICATION_ACTION_ISSUED)
        self.assertEqual(len(receipts), 2)
        blob = json.dumps([receipt.payload for receipt in receipts])
        for url in urls.values():
            self.assertNotIn(url.rsplit("/", 1)[-1], blob)
        self.assertNotIn("bearer", blob.lower())

    def test_ineligible_choice_mints_none(self):
        self._enable_switch()
        decision = self.graph.put_node("Decision", {
            "kind": "delivery_recovery", "options": ["resume", "defer"],
        }, {"creator": "test"})
        self.assertIsNone(self._mint(decision, choice="resume"))
        self.assertEqual(self._capability_rows(), [])

    # -- APNs provider capture (hermetic: no real network) -----------------
    def test_apns_deliver_includes_capability_urls_with_no_bearer_in_payload(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        from agentos.push import register_device
        operational = self.root / "operational.db"
        register_device(self.graph, {
            "device_id": "device-capability-test", "token": "a" * 64,
            "bundle_id": "com.btm.agentos", "environment": "sandbox",
        }, operational_path=operational)

        class _Response:
            status_code = 200

            def json(self):
                return {}

        class _Transport:
            def __init__(self):
                self.calls = []

            def post(self, url, *, headers, content):
                self.calls.append((url, dict(headers), json.loads(content)))
                return _Response()

        key = ec.generate_private_key(ec.SECP256R1())
        config = APNSConfig("KEY1", "TEAM1", key)
        transport = _Transport()
        channel = APNSChannel(self.graph, operational, config, transport)
        channel.deliver(decision)
        self.assertEqual(len(transport.calls), 1)
        _, headers, payload = transport.calls[0]
        self.assertEqual(set(payload.get("act") or {}), {"resume", "defer"})
        for url in payload["act"].values():
            self.assertTrue(url.startswith("https://agentos-core.example.ts.net/act/"))
        self.assertEqual(payload["deep_link"], f"agentos://decision/{decision.id}")
        body = json.dumps(payload)
        self.assertNotIn("bearer", body.lower())
        self.assertNotIn(headers["authorization"].split(" ")[-1], body)

    # -- consumption ---------------------------------------------------------
    def test_consume_disabled_switch_refuses(self):
        self.assertEqual(
            self._consume("whatever"),
            {"ok": False, "outcome": "disabled", "result": None})

    def test_consume_unknown_nonce_refuses(self):
        self._enable_switch()
        result = self._consume("does-not-exist")
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "unknown")

    def test_consume_success_creates_exactly_one_answer_with_provenance_receipt(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        result = self._consume(nonce, now=1001.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "consumed")
        answers = self._answers(decision)
        self.assertEqual(len(answers), 1)
        answer = answers[0][1]
        self.assertEqual(answer.payload["choice"], "defer")
        self.assertEqual(answer.payload["approver"], str(self.scope.principal))
        receipts = self._receipts(EFFECT_NOTIFICATION_ACTION_CONSUMED)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].payload["outcome"], "consumed")
        self.assertEqual(receipts[0].payload["channel"], "ntfy")
        self.assertEqual(receipts[0].payload["actor"], str(self.scope.principal))
        self.assertNotIn(nonce, json.dumps(receipts[0].payload))
        linked_ids = {
            node.id for _, node in self.graph.neighbors(
                receipts[0].id, edge_type="receipt_of", direction="out")
        }
        self.assertIn(decision.id, linked_ids)

    def test_consume_replay_returns_current_result_without_a_second_answer(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        first = self._consume(nonce, now=1001.0)
        self.assertTrue(first["ok"])
        second = self._consume(nonce, now=1002.0)
        self.assertTrue(second["ok"])
        self.assertEqual(second["outcome"], "replayed")
        self.assertIsNotNone(second["result"])
        self.assertEqual(len(self._answers(decision)), 1)

    def test_consume_expired_refuses_with_an_explicit_expiry_result(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        result = self._consume(nonce, now=1000.0 + 15 * 60 + 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "expired")
        self.assertEqual(len(self._answers(decision)), 0)
        again = self._consume(nonce, now=1000.0 + 15 * 60 + 2)
        self.assertEqual(again["outcome"], "expired")
        self.assertFalse(again["ok"])

    def test_consume_wrong_choice_refuses_and_burns_the_capability(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        result = self._consume(nonce, choice="resume", now=1001.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "wrong_choice")
        self.assertEqual(len(self._answers(decision)), 0)
        retry = self._consume(nonce, now=1002.0)
        self.assertFalse(retry["ok"])
        self.assertEqual(retry["outcome"], "wrong_choice")

    def test_consume_already_answered_through_the_app_refuses(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        self.service.answer_decision(
            decision_id=decision.id, choice="defer", approver="brian")
        result = self._consume(nonce, now=1001.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "already_answered")
        self.assertEqual(len(self._answers(decision)), 1)

    def test_consume_stale_digest_refuses_on_a_tampered_binding(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        self.admin.execute(
            "UPDATE agentos.notification_actions SET decision_digest=%s WHERE workspace_id=%s",
            (hashlib.sha256(b"tampered").hexdigest(), self.scope.workspace))
        result = self._consume(nonce, now=1001.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "stale_digest")
        self.assertEqual(len(self._answers(decision)), 0)

    def test_concurrent_double_tap_creates_only_one_answer(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        results: list[dict] = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def tap():
            barrier.wait(timeout=5)
            result = self._consume(nonce, now=1001.0)
            with results_lock:
                results.append(result)

        threads = [threading.Thread(target=tap) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), 2)
        outcomes = [result["outcome"] for result in results]
        self.assertEqual(outcomes.count("consumed"), 1, outcomes)
        # The other tap either replays the settled one or meets its
        # reservation still in flight. Neither runs the answer again.
        other = [outcome for outcome in outcomes if outcome != "consumed"]
        self.assertIn(other[0], {"replayed", "ambiguous"})
        self.assertEqual(len(self._answers(decision)), 1)


class NotificationScreenTest(NativeNotifierCase):
    """The /work Notifications screen, proven on real handler payloads.

    Saves go through the browser policy route of the real handler, socket
    free; tests/test_notification_screen.mjs renders what came back.
    """

    def setUp(self):
        from agentos.policy import PolicyStore
        from agentos.server import Jobs, make_handler
        super().setUp()
        store = PolicyStore(self.root / "policy.json", graph=self.graph)
        store_patch = patch("agentos.policy._store", return_value=store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        from agentos.storage.runtime import http_authority
        service = self.make_service()
        service.notifier = Notifier(self.graph, channels=[Channel("apns")], now=Clock())
        # The native host configuration links its one browser owner explicitly.
        self.graph.runtime_config = {"browser_login": "brian@github"}
        self.handler = make_handler(service, Jobs(), ts_identity="brian@github",
                                    **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        head = (f"{method} {path} HTTP/1.0\r\nTailscale-User-Login: brian@github\r\n"
                "Cookie: agentos_csrf=screen\r\nX-Agentos-Csrf: screen\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n")
        output = io.BytesIO()
        connection = type("Connection", (), {
            "makefile": lambda _self, *_args: io.BytesIO(head.encode() + data),
            "sendall": lambda _self, chunk: output.write(chunk)})()
        self.handler(connection, ("127.0.0.1", 12345), None)
        headers, payload = output.getvalue().split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(payload)

    def save(self, key, value):
        return self.call("POST", f"/api/v1/policy/{key}", {"value": value})

    def preferences(self):
        status, payload = self.call("GET", "/api/v1/notifications/preferences")
        self.assertEqual(status, 200)
        return payload

    def test_saved_values_and_refusal_render_on_the_screen(self):
        before = self.preferences()
        self.assertEqual(before["quiet_hours"]["window"], "")
        for key, value in (("notify.quiet_hours", "22:00-07:00"),
                           ("notify.quiet_hours_timezone", "America/New_York"),
                           ("notify.digest_max_count", 8),
                           ("notify.digest_max_age_seconds", 900)):
            status, saved = self.save(key, value)
            self.assertEqual((status, saved["value"]), (200, value), key)
        saved = self.preferences()
        self.assertEqual((saved["quiet_hours"]["window"], saved["quiet_hours"]["timezone"]),
                         ("22:00-07:00", "America/New_York"))
        self.assertEqual(saved["summaries"], {"max_count": 8, "max_age_seconds": 900})
        status, refusal = self.save("notify.quiet_hours", "25:00-07:00")
        self.assertEqual((status, refusal["error"]), (400, "policy.quiet_hours_value"))
        after = self.preferences()
        self.assertEqual(after["quiet_hours"]["window"], "22:00-07:00")
        payloads = Path(self.tmp.name) / "notification-screen-payloads.json"
        payloads.write_text(json.dumps({"before": before, "saved": after, "refusal": refusal,
                                        "refused_value": "25:00-07:00"}))
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for the Notifications screen proof")
        script = Path(__file__).with_name("test_notification_screen.mjs")
        result = subprocess.run([node, "--test", str(script)], capture_output=True, text=True,
                                timeout=60, env=dict(os.environ, NOTIFICATION_SCREEN_PAYLOADS=str(payloads)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_both_primary_navigations_link_the_screen(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "agentos/web/work.html").read_text()
        navs = re.findall(r'<nav class="(wide|compact)-nav"[^>]*>(.*?)</nav>', html, re.S)
        self.assertEqual([name for name, _ in navs], ["wide", "compact"])
        for name, nav in navs:
            self.assertIn('href="#/notifications"', nav, name)
        work = (root / "agentos/web/work.js").read_text()
        self.assertIn('location.hash === "#/notifications"', work)
        self.assertIn('from "./work-notifications.js"', work)


if __name__ == "__main__":
    unittest.main()
