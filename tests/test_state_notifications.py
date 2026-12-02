"""Terminal-state notifications: batched digests for routine events, with
immediate Decision pushes preserved.

The channel here is a non-network RecordingChannel injected into the service's
Notifier, so nothing leaves the process. Missions are driven through the
workflow reducer with real, legal causal transitions — the terminal-notify hook
is a post-commit effect intent, so exercising it means committing the
transitions that emit it, without a real run/subprocess.

Digest policy: routine notifications queue per channel and flush after five
events or 600 seconds (fake clock). Decisions remain immediate. Every digest
group crosses one durable attempt boundary before provider I/O and is never
resent after rejection, ambiguity, interruption, or restart.
"""

from __future__ import annotations

from email.message import Message
import threading
import unittest
from unittest import mock
import urllib.error

from agentos.attention import (
    CONTRACT_VERSION,
    DIGEST_MAX_AGE_SECONDS,
    DIGEST_MAX_COUNT,
    EFFECT_DIGEST_BACKOFF,
    EFFECT_NOTIFICATION_DIGEST,
    EFFECT_NOTIFICATION_DIGEST_ATTEMPT,
    EFFECT_STATE_NOTIFICATION,
    LEGAL_NOTIFICATION_VERBS,
    Notifier,
    member_identity,
    render_digest,
)
from agentos.cooccurrence import SettleResult
from agentos.storage.notification_pending import pending
from agentos.workflow import COMMAND_TRIGGERS
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

try:
    from support import install_thread_leak_check
except ImportError:  # imported as tests.test_state_notifications
    from tests.support import install_thread_leak_check


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class RecordingChannel:
    """A NotificationChannel that records deliveries instead of pushing."""

    channel_id = "recording"

    def __init__(self, channel_id: str = "recording") -> None:
        self.channel_id = channel_id
        self.decisions: list = []
        self.notifications: list[dict] = []
        self._fail_with: BaseException | None = None

    def deliver(self, decision) -> dict:
        self.decisions.append(decision)
        return {"status": "recorded"}

    def deliver_notification(self, notification: dict) -> dict:
        if self._fail_with is not None:
            exc = self._fail_with
            self._fail_with = None  # one-shot
            raise exc
        self.notifications.append(dict(notification))
        return {"status": "recorded"}

    def fail_next(self, exc: BaseException) -> None:
        self._fail_with = exc

    def clear_failure(self) -> None:
        self._fail_with = None


class BlockingBackgroundChannel(RecordingChannel):
    background_delivery = True

    def __init__(self, channel_id: str = "watched") -> None:
        super().__init__(channel_id)
        self.entered = threading.Event()
        self.release = threading.Event()

    def deliver_notification(self, notification: dict) -> dict:
        self.notifications.append(dict(notification))
        self.entered.set()
        self.release.wait()
        return {"status": "recorded"}


def _http_429(retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "https://ntfy.sh/test", 429, "Too Many Requests", headers, None,
    )


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


# Legal steps from SPEC_READY to each fixture start state.
_PATHS = {
    "SPEC_READY": (),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
}


class StateNotificationTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # This fixture specifies notifications, not the cooccurrence cache.
        # Keep the workflow effect boundary; native settlement is covered by
        # test_cooccurrence and test_workflow_effect_outbox.
        self.settle_cooccurrence = self.enterContext(mock.patch(
            "agentos.service.schedule_rebuild", return_value=SettleResult(0, 0)))
        self.service = self.make_service()
        # After the native service, whose artifact recorder writer lives for
        # the fixture; before the notifier, so the check still runs after
        # tearDown has stopped the delivery workers.
        install_thread_leak_check(self)
        self.clock = FakeClock()
        self.channel = RecordingChannel()
        self.service.notifier = Notifier(
            self.graph, channels=[self.channel], now=self.clock,
        )

    def tearDown(self) -> None:
        self.assertEqual(self.service.notifier.close(), [])

    # -- helpers -----------------------------------------------------------
    def _mission(self, *, state: str = "RUNNING", goal: str = "do the thing") -> str:
        serial = len(self.graph.nodes_of_type("Mission", limit=1000))
        mission = self.mission(f"mission-{serial}", goal=goal,
                               payload={"engine": "stub", "repository": {}})
        self.advance(mission.id, *_PATHS[state])
        return mission.id

    def _drive(self, mission_id: str, *steps, blocked: str | None = None) -> None:
        """Walk a mission through legal (state, trigger) steps.

        Commands and observations are routed by the reducer's own
        classification, so a test can never smuggle a verb in as a fact.
        """
        for state, trigger in steps:
            apply = (self.service._command if trigger in COMMAND_TRIGGERS
                     else self.service._observe)
            apply(mission_id, state, trigger=trigger, blocked=blocked)

    def _state_receipts(self, mission_id: str | None = None) -> list:
        """State receipts in the order they were recorded."""
        receipts = [
            node for node in self.graph.nodes_of_type(
                "Receipt", limit=500, newest_first=False)
            if node.payload.get("effect") == EFFECT_STATE_NOTIFICATION
        ]
        if mission_id is not None:
            receipts = [r for r in receipts if r.payload.get("mission") == mission_id]
        return receipts

    def _digest_receipts(self, channel_id: str | None = None) -> list:
        receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=500)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST
        ]
        if channel_id is not None:
            receipts = [r for r in receipts if r.payload.get("channel") == channel_id]
        return receipts

    def _backoff_receipts(self, channel_id: str | None = None) -> list:
        receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=500)
            if node.payload.get("effect") == EFFECT_DIGEST_BACKOFF
        ]
        if channel_id is not None:
            receipts = [r for r in receipts if r.payload.get("channel") == channel_id]
        return receipts

    def _attempt_receipts(self, channel_id: str | None = None) -> list:
        receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=500)
            if node.payload.get("effect") == EFFECT_NOTIFICATION_DIGEST_ATTEMPT
        ]
        if channel_id is not None:
            receipts = [r for r in receipts if r.payload.get("channel") == channel_id]
        return receipts

    def _receipt_edges_to(self, mission_id: str) -> list:
        return [
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="receipt_of", direction="in",
            )
            if node.payload.get("effect") == EFFECT_STATE_NOTIFICATION
        ]

    def _pending_members(self, channel_id: str) -> list[dict]:
        """The channel's pending digest members, read natively."""
        with self.graph.transaction() as tx:
            return pending(tx, channel_id)

    def _flush(self) -> list[dict]:
        return self.service.notifier.flush_due_digests(now=self.clock.now)

    def _force_age_flush(self) -> list[dict]:
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        return self._flush()

    def _terminal_fail(self, mission_id: str, blocked: str = "boom") -> None:
        self._drive(mission_id, ("FAILED", "provider_failed"), blocked=blocked)

    def _five_terminal_events(self) -> list[str]:
        """Produce five distinct routine notifications (count-threshold)."""
        ids = []
        for i in range(DIGEST_MAX_COUNT):
            mid = self._mission(state="RUNNING", goal=f"goal-{i}")
            self._terminal_fail(mid, blocked=f"fail-{i}")
            ids.append(mid)
        return ids

    # -- existing terminal behavior (dispatch timing adapted) --------------
    def test_workflow_effect_failure_still_emits_recovery_notification(self) -> None:
        self.settle_cooccurrence.side_effect = OSError("fixture cache failure")
        mission_id = self._mission()
        self._terminal_fail(mission_id)
        failures = [node for node in self.graph.nodes_of_type("Receipt", limit=500)
                    if node.payload.get("effect") == "workflow_effect_failure"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].payload["intent"], "cooccurrence_rebuild")
        self.assertEqual(failures[0].payload["error"], "OSError")
        recovery = [node for node in self._state_receipts(mission_id)
                    if node.payload.get("event_class") == "workflow_effect_failed"]
        self.assertEqual({node.payload["channel"] for node in recovery},
                         {"in_app", "recording"})
        in_app = next(node for node in recovery if node.payload["channel"] == "in_app")
        self.assertTrue(in_app.payload["requires_action"])
        self.assertIn(failures[0].id, in_app.payload["body"])

    def test_product_state_receipts_preserve_identity_and_build_message(self) -> None:
        cases = (
            ("FAILED", "Couldn’t finish", {"planning": "codex", "execution": "grok", "review": "opencode"}),
            ("RECOVERY_REQUIRED", "Couldn’t finish", {"planning": "muse", "execution": "claude", "review": None}),
            ("DRAFT_READY", "Ready to review", {"planning": "kimi", "execution": "codex", "review": "grok"}),
            ("DRAFT_READY", "Ready to review", {}),
        )
        routes = {"codex": "provider_allowance", "claude": "provider_allowance",
                  "kimi": "provider_allowance", "grok": "api_charges", "muse": "api_charges"}
        for state, label, mix in cases:
            with self.subTest(state=state, mix=mix):
                mid = self._mission(goal="ship the greeting")
                notify_state = self.service.notifier.notify_state

                def present(mission, notification):
                    # Keep the message fixture while the reducer supplies
                    # the real terminal effect identity and fenced claim.
                    notify_state(mission, {**notification, "event_class": "build_update",
                        "title": "Legacy title", "body": "Recorded reason", "engine_mix": mix})

                with mock.patch.object(self.service.notifier, "notify_state", side_effect=present) as notified:
                    if state == "DRAFT_READY":
                        self._drive(mid, ("VERIFYING", "verify_begin"),
                                    ("REVIEWING", "review_begin"), (state, "delivered"))
                    else:
                        trigger = "provider_failed" if state == "FAILED" else "supervisor_lost"
                        self._drive(mid, (state, trigger), blocked="Recorded reason")
                transition = notified.call_args.args[1]
                receipt = self._state_receipts(mid)[0].payload
                self.assertEqual(
                    {key: receipt[key] for key in ("effect", "state", "transition", "event_class", "member_id")},
                    {"effect": EFFECT_STATE_NOTIFICATION, "state": state, "transition": transition["transition"],
                     "event_class": "build_update", "member_id": member_identity(mid, state, transition["transition"])})
                self.assertEqual(receipt["workflow_effect_id"], transition["workflow_effect_id"])
                self.assertEqual(receipt["title"], f"{label}: ship the greeting")
                semantic = receipt["notification_payload"]
                self.assertEqual(semantic["title"], receipt["title"])
                self.assertEqual(semantic["reason"], "Recorded reason")
                self.assertTrue(semantic["consequence"])
                message = semantic["message"]
                self.assertEqual(set(message), {"consequence", "completion_level", "billed_party", "recovery"})
                self.assertTrue(message["consequence"])
                self.assertIsNone(message["completion_level"]["level"])
                self.assertEqual(message["billed_party"]["slots"], {
                    slot: routes.get(mix.get(slot), "unknown") for slot in ("planning", "execution", "review")})
                self.assertEqual(message["recovery"]["needed"], state in ("FAILED", "RECOVERY_REQUIRED"))
                if state == "DRAFT_READY":
                    self.assertIsNone(message["recovery"]["next_action"])
                else:
                    self.assertEqual(message["recovery"]["next_action"]["kind"], "review")

    def test_single_notification_per_terminal_transition(self) -> None:
        mission_id = self._mission(state="RUNNING", goal="ship the greeting")
        self._drive(mission_id, ("VERIFYING", "verify_begin"),
                    ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))

        # Queued, not pushed yet (<5 events, age <600s).
        self.assertEqual(self.channel.notifications, [])
        receipts = self._state_receipts(mission_id)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].payload["channel"], "recording")
        self.assertEqual(receipts[0].payload["state"], "DRAFT_READY")
        self.assertTrue(receipts[0].payload.get("queued"))
        semantic = receipts[0].payload["notification_payload"]
        self.assertEqual(semantic["contract_version"], CONTRACT_VERSION)
        self.assertLessEqual(
            set(semantic["controls"]), set(LEGAL_NOTIFICATION_VERBS),
        )
        self.assertEqual(len(self._receipt_edges_to(mission_id)), 1)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        note = self.channel.notifications[0]
        self.assertTrue(note.get("digest"))
        self.assertEqual(note["contract_version"], CONTRACT_VERSION)
        for field in (
            "action", "reason", "consequence", "recommendation",
            "affected_goal",
        ):
            self.assertTrue(note[field])
        self.assertEqual(note["count"], 1)
        self.assertIn("ship the greeting", note["body"])
        digests = self._digest_receipts("recording")
        self.assertEqual(len(digests), 1)
        self.assertTrue(digests[0].payload["ok"])
        self.assertEqual(len(digests[0].payload["members"]), 1)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

    def test_background_digest_does_not_block_driver_or_replay(self) -> None:
        channel = BlockingBackgroundChannel()
        # A failed assertion below must not strand the provider thread on
        # release.wait() — that leaked thread is how this module wedged a
        # later module's tests in the same gate shard.
        self.addCleanup(channel.release.set)
        self.channel = channel
        self.service.notifier = Notifier(
            self.graph, channels=[channel], now=self.clock)
        mission_id = self._mission(state="RUNNING", goal="watched push")
        self._terminal_fail(mission_id)
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)

        outcomes = self._flush()

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0]["pending"])
        self.assertIsNone(outcomes[0]["ok"])
        self.assertTrue(channel.entered.wait(1))
        self.assertEqual(self._flush(), [])
        self.assertEqual(len(channel.notifications), 1)
        self.assertEqual(len(self._attempt_receipts("watched")), 1)
        self.assertEqual(self._digest_receipts("watched"), [])

        channel.release.set()
        receipts = []
        for _ in range(100):
            receipts = self._digest_receipts("watched")
            if receipts:
                break
            threading.Event().wait(0.01)
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0].payload["ok"])
        self.assertEqual(len(channel.notifications), 1)

    def test_failed_carries_blocked_reason(self) -> None:
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("FAILED", "provider_failed"),
                    blocked="verification failed")
        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        note = self.channel.notifications[0]
        self.assertIn("Couldn’t finish: 1", note["body"])
        # Member receipt preserves the blocked reason for reconstruction;
        # digest summaries distinguish delivery/failure/recovery by class.
        self.assertIn(
            "verification failed",
            self._state_receipts(mission_id)[0].payload["body"],
        )
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

    def test_recovery_required_carries_blocked_reason(self) -> None:
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("RECOVERY_REQUIRED", "supervisor_lost"),
                    blocked="supervisor died")
        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        note = self.channel.notifications[0]
        self.assertIn("Couldn’t finish: 1", note["body"])
        self.assertIn(
            "supervisor died",
            self._state_receipts(mission_id)[0].payload["body"],
        )

    def test_repeated_set_same_state_does_not_renotify(self) -> None:
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("FAILED", "provider_failed"),
                    ("FAILED", "provider_failed"),
                    ("FAILED", "provider_failed"), blocked="boom")

        self.assertEqual(len(self._state_receipts(mission_id)), 1)
        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        # second flush is quiet
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(len(self._digest_receipts()), 1)

    def test_retry_reentry_produces_second_distinct_transition(self) -> None:
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("FAILED", "provider_failed"),
                    blocked="first failure")
        self._drive(mission_id, ("APPROVED", "retry_run"), ("RUNNING", "launch"))
        self._drive(mission_id, ("FAILED", "provider_failed"),
                    blocked="second failure")

        receipts = self._state_receipts(mission_id)
        self.assertEqual(len(receipts), 2)
        tokens = [r.payload["transition"] for r in receipts]
        self.assertEqual(len(set(tokens)), 2)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

        self._force_age_flush()
        # A later re-entry supersedes the stale member in this attention
        # episode, so only the current failure is delivered.
        self.assertEqual(len(self.channel.notifications), 1)
        digest = self._digest_receipts()[0]
        member_tokens = [
            m["transition"] for m in digest.payload["members"]
        ]
        self.assertEqual(member_tokens, [tokens[1]])
        body = self.channel.notifications[0]["body"]
        self.assertIn("Couldn’t finish: 1", body)

    def test_stale_member_is_withdrawn_before_digest_assembly(self) -> None:
        mission_id = self._mission(state="RUNNING", goal="recover cleanly")
        self._terminal_fail(mission_id)
        self._drive(mission_id, ("APPROVED", "retry_run"), ("RUNNING", "launch"))
        self._force_age_flush()
        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(self._digest_receipts(), [])

    def test_non_terminal_and_side_states_never_notify(self) -> None:
        chains = {
            "APPROVED": [("APPROVED", "approve")],
            "RUNNING": [("APPROVED", "approve"), ("RUNNING", "launch")],
            "VERIFYING": [("APPROVED", "approve"), ("RUNNING", "launch"),
                          ("VERIFYING", "verify_begin")],
            "REVIEWING": [("APPROVED", "approve"), ("RUNNING", "launch"),
                          ("VERIFYING", "verify_begin"),
                          ("REVIEWING", "review_begin")],
            "WAITING": [("APPROVED", "approve"), ("RUNNING", "launch"),
                        ("VERIFYING", "verify_begin"),
                        ("REVIEWING", "review_begin"),
                        ("WAITING", "deliver_wait")],
            "CANCELLED": [("CANCELLED", "cancel")],
        }
        for target, steps in chains.items():
            mission_id = self._mission(state="SPEC_READY")
            self._drive(mission_id, *steps)
            self.assertEqual(self.service.show(mission_id)["state"], target)

        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(self._state_receipts(), [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self._force_age_flush()
        self.assertEqual(self.channel.notifications, [])

    def test_no_channels_configured_delivers_nothing(self) -> None:
        self.service.notifier = Notifier(
            self.graph, channels=[], now=self.clock,
        )
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("VERIFYING", "verify_begin"),
                    ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))

        self.assertEqual(self._state_receipts(mission_id), [])
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self._force_age_flush()
        self.assertEqual(self._digest_receipts(), [])

    def test_no_decision_node_created_by_notification_path(self) -> None:
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("FAILED", "provider_failed"), blocked="x")
        self._drive(mission_id, ("APPROVED", "retry_run"), ("RUNNING", "launch"))
        self._drive(mission_id, ("FAILED", "provider_failed"), blocked="x")
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])

    def test_multiple_channels_each_get_one_receipt(self) -> None:
        chan_a = RecordingChannel("chan-a")
        chan_b = RecordingChannel("chan-b")
        self.service.notifier = Notifier(
            self.graph, channels=[chan_a, chan_b], now=self.clock,
        )
        mission_id = self._mission(state="RUNNING")
        self._drive(mission_id, ("FAILED", "provider_failed"))

        receipts = self._state_receipts(mission_id)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(
            {r.payload["channel"] for r in receipts}, {"chan-a", "chan-b"},
        )
        self.assertEqual(chan_a.notifications, [])
        self.assertEqual(chan_b.notifications, [])

        self._force_age_flush()
        self.assertEqual(len(chan_a.notifications), 1)
        self.assertEqual(len(chan_b.notifications), 1)
        self.assertEqual(len(self._digest_receipts("chan-a")), 1)
        self.assertEqual(len(self._digest_receipts("chan-b")), 1)

        # re-entry after a retry still yields exactly one member receipt per channel
        self._drive(mission_id, ("APPROVED", "retry_run"), ("RUNNING", "launch"),
                    ("FAILED", "provider_failed"))
        self.assertEqual(len(self._state_receipts(mission_id)), 4)
        self._force_age_flush()
        self.assertEqual(len(chan_a.notifications), 2)
        self.assertEqual(len(chan_b.notifications), 2)

    # -- digest policy -----------------------------------------------------
    def test_one_to_four_events_remain_quiet(self) -> None:
        for i in range(DIGEST_MAX_COUNT - 1):
            mid = self._mission(state="RUNNING", goal=f"quiet-{i}")
            self._terminal_fail(mid)
            self.assertEqual(
                self.channel.notifications, [],
                f"push leaked after {i + 1} events",
            )
            self._flush()
            self.assertEqual(
                self.channel.notifications, [],
                f"tick push leaked after {i + 1} events",
            )
            # Stay well under the age threshold across the whole batch.
            self.clock.advance(1)

        # Still under five and under 600s — quiet.
        self.clock.advance(DIGEST_MAX_AGE_SECONDS - 10)
        self._flush()
        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(len(self._state_receipts()), DIGEST_MAX_COUNT - 1)
        self.assertEqual(self._digest_receipts(), [])

    def test_count_triggered_flush_at_five(self) -> None:
        ids = self._five_terminal_events()
        self.assertEqual(len(self.channel.notifications), 1)
        note = self.channel.notifications[0]
        self.assertTrue(note.get("digest"))
        self.assertEqual(note["count"], 5)
        self.assertIn("Couldn’t finish: 5", note["body"])
        digest = self._digest_receipts()[0]
        self.assertTrue(digest.payload["ok"])
        self.assertEqual(len(digest.payload["members"]), 5)
        member_missions = [m["mission"] for m in digest.payload["members"]]
        self.assertEqual(member_missions, ids)
        # No second push on re-flush.
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)

    def test_time_triggered_flush_at_600s(self) -> None:
        mid = self._mission(state="RUNNING", goal="aged event")
        self._terminal_fail(mid)
        self.assertEqual(self.channel.notifications, [])
        self.clock.advance(DIGEST_MAX_AGE_SECONDS - 1)
        self._flush()
        self.assertEqual(self.channel.notifications, [])
        self.clock.advance(1)
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(self.channel.notifications[0]["count"], 1)
        # Repeated ticks stay quiet.
        self._flush()
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)

    def test_quiet_tick_creates_nothing(self) -> None:
        outcomes = self._flush()
        self.assertEqual(outcomes, [])
        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(
            [n for n in self.graph.nodes_of_type("Receipt", limit=50)
             if n.payload.get("effect") in (
                 EFFECT_NOTIFICATION_DIGEST,
                 EFFECT_NOTIFICATION_DIGEST_ATTEMPT,
                 EFFECT_DIGEST_BACKOFF)],
            [],
        )

    def test_digest_contents_top_three_and_overflow(self) -> None:
        for i in range(5):
            mid = self._mission(state="RUNNING", goal=f"event title {i}")
            self._terminal_fail(mid)
        note = self.channel.notifications[0]
        body = note["body"]
        self.assertIn("5 updates", body)
        self.assertIn("Couldn’t finish: 5", body)
        # Up to three bullet lines.
        bullets = [line for line in body.splitlines() if line.startswith("• ")]
        self.assertEqual(len(bullets), 3)
        self.assertIn("…and 2 more", body)
        self.assertTrue(note.get("digest"))
        self.assertEqual(note["title"], "Agent OS · 5 updates")

    def test_digest_membership_receipt_lists_all_members(self) -> None:
        ids = self._five_terminal_events()
        digest = self._digest_receipts()[0]
        members = digest.payload["members"]
        self.assertEqual(len(members), 5)
        for i, entry in enumerate(members):
            self.assertEqual(entry["mission"], ids[i])
            self.assertEqual(entry["state"], "FAILED")
            token = self._state_receipts(ids[i])[0].payload["transition"]
            self.assertEqual(entry["transition"], token)
            self.assertEqual(
                entry["member_id"],
                member_identity(ids[i], "FAILED", token),
            )
            self.assertTrue(entry["receipt_id"])

    def test_restart_safe_deduplication(self) -> None:
        mid = self._mission(state="RUNNING", goal="persist me")
        self._terminal_fail(mid)
        self.assertEqual(len(self._state_receipts(mid)), 1)

        # Reconstruct with a fresh Notifier (process restart).
        channel2 = RecordingChannel()
        notifier2 = Notifier(self.graph, channels=[channel2], now=self.clock)
        mission = self.graph.require(mid)
        token = self._state_receipts(mid)[0].payload["transition"]
        # A native enqueue names the workflow effect and the claim that
        # delivered it; the token is that effect's id.
        with self.database.read_snapshot(self.scope) as conn:
            claim = conn.execute(
                "SELECT claim_token,version FROM effects WHERE workspace_id=%s "
                "AND project_id=%s AND id=%s",
                (self.scope.workspace, self.project, token)).fetchone()
        with self.graph.lock:
            notifier2.notify_state(mission, {
                "title": "Mission failed: persist me",
                "body": "should not re-enqueue",
                "mission": mid,
                "state": "FAILED",
                "transition": token,
                "workflow_effect_id": token,
                "_workflow_claim": {"effect_id": token,
                                    "claim_owner": str(claim["claim_token"]),
                                    "claim_version": claim["version"]},
            })
        self.assertEqual(len(self._state_receipts(mid)), 1)

        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        notifier2.flush_due_digests(now=self.clock.now)
        self.assertEqual(len(channel2.notifications), 1)
        # Second reconstruction + flush does not redeliver.
        channel3 = RecordingChannel()
        notifier3 = Notifier(self.graph, channels=[channel3], now=self.clock)
        notifier3.flush_due_digests(now=self.clock.now)
        self.assertEqual(channel3.notifications, [])

    def test_non_429_failure_is_recorded_once_and_never_replayed(self) -> None:
        mid = self._mission(state="RUNNING", goal="transient fail")
        self._terminal_fail(mid)
        self.channel.fail_next(RuntimeError("ntfy unavailable"))
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcomes = self._flush()
        self.assertEqual(len(outcomes), 1)
        self.assertFalse(outcomes[0]["ok"])
        self.assertEqual(self.channel.notifications, [])

        # The pre-I/O attempt receipt consumes the group even though the
        # provider failed. The in-product FAILED state remains authoritative.
        failed_digests = [
            r for r in self._digest_receipts("recording")
            if r.payload.get("ok") is not True
        ]
        self.assertEqual(len(failed_digests), 1)
        self.assertEqual(len(self._attempt_receipts("recording")), 1)
        self.assertEqual(len(self._state_receipts(mid)), 1)
        self.assertEqual(self._pending_members("recording"), [])

        self.channel.clear_failure()
        outcomes = self._flush()
        self.assertEqual(outcomes, [])
        self.assertEqual(self.channel.notifications, [])

    def test_pending_members_not_discarded_by_receipt_volume(self) -> None:
        """Still-pending members survive unrelated Receipt volume.

        Reconstruction must not omit a pending member because the global
        Receipt count grew (durable, restart-safe flush requirement).
        """
        # Unrelated history before enqueue (would fill an oldest-first window).
        for i in range(15):
            self.graph.put_node(
                "Receipt",
                {"effect": "unrelated", "phase": "before", "n": i},
                {"creator": "test"},
            )

        mid = self._mission(state="RUNNING", goal="old pending survives")
        self._terminal_fail(mid)

        # Unrelated receipts after enqueue (would fill a newest-first window
        # and hide the still-pending member forever).
        for i in range(15):
            self.graph.put_node(
                "Receipt",
                {"effect": "unrelated", "phase": "after", "n": i},
                {"creator": "test"},
            )

        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        channel2 = RecordingChannel()
        notifier2 = Notifier(self.graph, channels=[channel2], now=self.clock)
        outcomes = notifier2.flush_due_digests(now=self.clock.now)
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0]["ok"])
        self.assertEqual(len(channel2.notifications), 1)
        self.assertEqual(channel2.notifications[0]["count"], 1)
        self.assertEqual(
            outcomes[0]["members"][0]["member_id"],
            member_identity(mid, "FAILED",
                            self._state_receipts(mid)[0].payload["transition"]),
        )

        # After success, restart must still see the digest amid volume and
        # must not re-deliver the consumed member.
        for i in range(15):
            self.graph.put_node(
                "Receipt",
                {"effect": "unrelated", "phase": "post-success", "n": i},
                {"creator": "test"},
            )
        channel3 = RecordingChannel()
        notifier3 = Notifier(self.graph, channels=[channel3], now=self.clock)
        notifier3.flush_due_digests(now=self.clock.now)
        self.assertEqual(channel3.notifications, [])

    def test_decision_push_is_scheduled_hold_down_and_deduped(self) -> None:
        from agentos.attention import NEEDS_YOU_HOLD_DOWN_SECONDS

        decision = self.graph.put_node(
            "Decision",
            {"title": "Approve mission: x", "options": ["approve", "deny"],
             "why_now": "gate"},
            {"creator": "agentos"},
        )
        with self.graph.lock:
            self.service.notifier.notify(decision)
        # Not synchronous inside notify(); hold-down schedules the push.
        self.assertEqual(len(self.channel.decisions), 0)
        self.clock.advance(NEEDS_YOU_HOLD_DOWN_SECONDS)
        self._flush()
        self.assertEqual(len(self.channel.decisions), 1)
        self.assertEqual(self.channel.decisions[0].id, decision.id)
        # Routine backlog does not block or re-order Decision delivery.
        for i in range(3):
            self._terminal_fail(
                self._mission(state="RUNNING", goal=f"bg-{i}"),
            )
        with self.graph.lock:
            self.service.notifier.notify(decision)
        # Deduped — still one Decision delivery.
        self.assertEqual(len(self.channel.decisions), 1)
        # Routine still quiet (only 3 events).
        self.assertEqual(self.channel.notifications, [])

    def test_mixed_states_distinguishable_in_digest(self) -> None:
        m1 = self._mission(state="RUNNING", goal="draft me")
        self._drive(m1, ("VERIFYING", "verify_begin"),
                    ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))
        m2 = self._mission(state="RUNNING", goal="fail me")
        self._terminal_fail(m2, blocked="verification failed")
        m3 = self._mission(state="RUNNING", goal="recover me")
        self._drive(m3, ("RECOVERY_REQUIRED", "supervisor_lost"),
                    blocked="supervisor died")
        self._force_age_flush()
        body = self.channel.notifications[0]["body"]
        self.assertIn("Ready to review: 1", body)
        self.assertIn("Couldn’t finish: 2", body)
        self.assertIn("• Ready to review: draft me", body)
        self.assertIn("• Couldn’t finish: fail me", body)
        self.assertIn("• Couldn’t finish: recover me", body)
        self.assertIn("draft me", body)
        self.assertIn("fail me", body)
        self.assertIn("recover me", body)

    # -- failed provider efforts ------------------------------------------
    def test_http_429_records_one_attempt_without_scheduling_resend(self) -> None:
        mid = self._mission(state="RUNNING", goal="rate limited")
        self._terminal_fail(mid)
        self.channel.fail_next(_http_429(retry_after="120"))
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        outcomes = self._flush()
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], 429)
        self.assertEqual(outcomes[0]["delivery_semantics"], "single_attempt")
        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(len(self._attempt_receipts("recording")), 1)
        failed = self._digest_receipts("recording")
        self.assertEqual(len(failed), 1)
        self.assertFalse(failed[0].payload["ok"])
        self.assertEqual(failed[0].payload["retry_after_observed"], "120")
        pending_member = member_identity(
            mid, "FAILED", self._state_receipts(mid)[0].payload["transition"])
        self.assertEqual(len(self._state_receipts(mid)), 1)
        self.assertEqual(
            self._state_receipts(mid)[0].payload["member_id"], pending_member,
        )
        self.channel.clear_failure()
        self.clock.advance(24 * 60 * 60)
        self.assertEqual(self._flush(), [])
        self.assertEqual(self.channel.notifications, [])

    def test_new_event_after_failed_attempt_gets_its_own_digest(self) -> None:
        old = self._mission(state="RUNNING", goal="old rejected event")
        self._terminal_fail(old)
        self.channel.fail_next(_http_429())
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self._flush()
        self.channel.clear_failure()

        m_new = self._mission(state="RUNNING", goal="fresh")
        self._terminal_fail(m_new)
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(self.channel.notifications[0]["count"], 1)
        successful = [r for r in self._digest_receipts("recording")
                      if r.payload.get("ok") is True][0]
        self.assertEqual(successful.payload["members"][0]["mission"], m_new)

    def test_failed_attempt_remains_settled_across_notifier_restart(self) -> None:
        mid = self._mission(state="RUNNING", goal="restart proof")
        self._terminal_fail(mid)
        self.channel.fail_next(_http_429(retry_after="300"))
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self._flush()

        channel2 = RecordingChannel()
        notifier2 = Notifier(self.graph, channels=[channel2], now=self.clock)
        self.clock.advance(24 * 60 * 60)
        self.assertEqual(notifier2.flush_due_digests(now=self.clock.now), [])
        self.assertEqual(channel2.notifications, [])

    def test_legacy_backoff_settles_old_group_but_not_new_events(self) -> None:
        old = self._mission(state="RUNNING", goal="legacy old")
        self._terminal_fail(old)
        self.graph.put_node(
            "Receipt", {
                "effect": EFFECT_DIGEST_BACKOFF,
                "channel": "recording",
                "attempt": 1,
                "not_before": self.clock.now + 60,
                "member_count": 1,
            }, {"creator": "agentos"},
        )
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self.assertEqual(self._flush(), [])

        new = self._mission(state="RUNNING", goal="legacy new")
        self._terminal_fail(new)
        self.clock.advance(DIGEST_MAX_AGE_SECONDS)
        self._flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(self.channel.notifications[0]["count"], 1)
        successful = [r for r in self._digest_receipts("recording")
                      if r.payload.get("ok") is True][0]
        self.assertEqual(successful.payload["members"][0]["mission"], new)

    # -- stale member withdrawal -------------------------------------------
    def _queue(self, member_id: str, **payload) -> object:
        return self.graph.put_node("Receipt", {
            "effect": EFFECT_STATE_NOTIFICATION, "channel": "recording", "member_id": member_id,
            "mission": None, "state": None, "transition": member_id, "title": member_id,
            "body": member_id, "enqueued_at": self.clock.now, **payload}, {"creator": "agentos"})

    def _unattempted(self, channel_id: str = "recording") -> list[str]:
        with self.database.read_snapshot(self.scope) as conn:
            return [row["member_id"] for row in conn.execute(
                "SELECT member_id FROM notification_unattempted WHERE workspace_id=%s "
                "AND project_id=%s AND channel=%s ORDER BY receipt_id",
                (self.scope.workspace, self.project, channel_id)).fetchall()]

    def _mission_row(self, mission_id: str) -> dict:
        with self.database.read_snapshot(self.scope) as conn:
            return conn.execute("SELECT state,run_id,updated_at FROM missions WHERE workspace_id=%s "
                "AND project_id=%s AND id=%s", (self.scope.workspace, self.project, mission_id)).fetchone()

    def _withdrawals(self) -> list:
        return [receipt for receipt in self._attempt_receipts("recording")
                if receipt.payload.get("delivery_semantics") == "withdrawn"]

    def _withdraw(self, notifier=None, **options):
        from agentos.storage.notification_delivery import withdraw
        return withdraw(notifier or self.service.notifier, self.channel, self.clock.now, **options)

    def _decision(self, title: str) -> object:
        return self.graph.put_node("Decision", {"title": title, "options": ["approve", "deny"],
                                                "why_now": "gate"}, {"creator": "agentos"})

    def _stale_fixture(self) -> dict[str, list[str]]:
        """Proven-stale members and members that must stay queued."""
        retried = self._mission(state="RUNNING", goal="retried")
        # A retry makes the FAILED members queued for it past transitions.
        self._drive(retried, ("FAILED", "provider_failed"), ("APPROVED", "retry_run"), ("RUNNING", "launch"))
        running = self._mission(state="RUNNING", goal="still running")
        bound = self._mission(state="RUNNING", goal="still bound")
        current, binding = ({"mission_state": "RUNNING", "run_id": row["run_id"], "updated_at": row["updated_at"].isoformat()}
                            for row in (self._mission_row(running), self._mission_row(bound)))
        answered, superseded, replacement, open_decision = (
            self._decision(title) for title in ("answered", "superseded", "replacement", "open"))
        answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "owner"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, answered.id, "answers")
        self.graph.put_edge(replacement.id, superseded.id, "supersedes")
        last_pass = self.graph.put_node("Event", {"kind": "live.probe", "mission_id": retried,
            "criterion": "home", "signal": "passed"}, {"creator": "agentos-live-proof"})
        self.graph.put_node("Event", {"kind": "live.probe", "mission_id": retried, "criterion": "home",
            "signal": "passed"}, {"creator": "agentos-live-proof"})
        regression = {"event_class": "live_regression", "mission": retried,
                      "warning_binding": {"mission_state": "MERGED", "last_pass": last_pass.id}}
        stale = [
            self._queue("left-state", mission=retried, state="FAILED"),
            self._queue("left-run", mission=running, state="OVERDUE_RUNNING",
                        warning_binding={**current, "run_id": "replaced-run"}),
            self._queue("left-update", mission=running, state="OVERDUE_RUNNING",
                        warning_binding={**current, "run_id": None, "updated_at": "2000-01-01T00:00:00+00:00"}),
            self._queue("answered", decision=answered.id),
            self._queue("superseded", decision=superseded.id),
            self._queue("cleared", **{**regression, "warning_binding": {
                **regression["warning_binding"], "criterion": "home"}}),
        ]
        kept = [
            self._queue("open", decision=open_decision.id),
            self._queue("bound-run", mission=bound, state="OVERDUE_RUNNING", warning_binding=binding),
            self._queue("regressed", **{**regression, "warning_binding": {
                **regression["warning_binding"], "criterion": "checkout"}}),
            # Missing evidence alone proves nothing.
            self._queue("no-decision", decision="01MISSINGDECISION"),
            self._queue("no-mission", mission="absent-mission", state="FAILED"),
            self._queue("no-binding-time", mission=running, state="OVERDUE_RUNNING",
                        warning_binding={**current, "run_id": None, "updated_at": None}),
            # Ranking suppression: the newer member outranks this one.
            self._queue("outranked", mission=running, state="RUNNING"),
            self._queue("current", mission=running, state="RUNNING"),
        ]
        return {"stale": [node.payload["member_id"] for node in stale],
                "kept": [node.payload["member_id"] for node in kept],
                "receipts": [node.id for node in stale]}

    def test_proven_stale_members_are_withdrawn_and_others_stay(self) -> None:
        fixture = self._stale_fixture()
        # The retry's own FAILED member is stale too; it is not this fixture's.
        terminal = [node.payload["member_id"] for node in self._state_receipts()
                    if node.payload["channel"] == "recording" and node.payload["member_id"] not in
                    fixture["stale"] + fixture["kept"]]
        before = {node.id for node in self.graph.nodes_of_type("Receipt", limit=500)}
        eligible = [member["member_id"] for member in self._pending_members("recording")]

        receipt = self._withdraw()

        withdrawn = receipt.payload["members"]
        self.assertEqual({member["member_id"] for member in withdrawn},
                         set(fixture["stale"]) | set(terminal))
        reasons = {member["member_id"]: member["reason"] for member in withdrawn}
        self.assertEqual([reasons[member] for member in fixture["stale"]],
                         ["mission_binding_stale"] * 3 + ["decision_resolved"] * 2 + ["live_regression_cleared"])
        self.assertEqual({key: receipt.payload[key] for key in ("effect", "channel", "delivery_semantics", "count")},
                         {"effect": EFFECT_NOTIFICATION_DIGEST_ATTEMPT, "channel": "recording",
                          "delivery_semantics": "withdrawn", "count": len(withdrawn)})
        self.assertEqual(receipt.payload["recovery_epoch"], self.service.notifier._notification_epoch)
        # Receipt coverage, not deletion: the record keeps only kept members,
        # every queued Receipt remains, and pending() is unchanged.
        self.assertEqual(self._unattempted(), fixture["kept"])
        self.assertLessEqual(before, {node.id for node in self.graph.nodes_of_type("Receipt", limit=500)})
        self.assertTrue(all(self.graph.get(receipt_id) for receipt_id in fixture["receipts"]))
        self.assertEqual([member["member_id"] for member in self._pending_members("recording")], eligible)
        self.assertEqual(sorted(eligible), sorted(["open", "bound-run", "regressed", "current"]))
        self.assertEqual(self.channel.notifications, [])
        self.assertIsNone(self._withdraw())
        self.assertEqual([node.id for node in self._withdrawals()], [receipt.id])

        # The digest after withdrawal carries the same members and count.
        self._force_age_flush()
        self.assertEqual(len(self.channel.notifications), 1)
        self.assertEqual(self.channel.notifications[0]["count"], len(eligible))
        digest = self._digest_receipts("recording")[0]
        self.assertEqual([member["member_id"] for member in digest.payload["members"]], eligible)
        self.assertEqual([node.id for node in self._withdrawals()], [receipt.id])

    def test_unqueued_and_retired_channel_members_leave_the_record(self) -> None:
        # A failed-effect review prompt is written unqueued on a channel no
        # digest delivers; it never enters the record of unattempted members.
        from agentos.storage import schema
        kept = self._queue("kept")
        prompt = self._queue("prompt", queued=False)
        self.assertEqual(self._unattempted(), ["kept"])
        # Rows the version 32 trigger recorded, and a retired ntfy member,
        # leave with the version 40 upgrade; a queued member stays.
        with self.admin.transaction():
            for channel, receipt, member in (("recording", prompt.id, "prompt"), ("ntfy", kept.id, "old")):
                self.admin.execute("INSERT INTO agentos.notification_unattempted(workspace_id,project_id,"
                                   "channel,receipt_id,member_id) VALUES(%s,%s,%s,%s,%s)",
                                   (self.scope.workspace, self.project, channel, receipt, member))
        self.assertEqual(self._unattempted(), ["kept", "prompt"])
        self.assertEqual(self._unattempted("ntfy"), ["old"])
        with self.admin.transaction():
            schema._upgrade_v40(self.admin)
        self.assertEqual((self._unattempted(), self._unattempted("ntfy")), (["kept"], []))

    def test_withdrawal_runs_before_digest_selection_without_provider_call(self) -> None:
        mission_id = self._mission(state="RUNNING", goal="withdraw quietly")
        self._terminal_fail(mission_id)
        self._drive(mission_id, ("APPROVED", "retry_run"), ("RUNNING", "launch"))
        self.assertEqual(len(self._unattempted()), 1)

        self._force_age_flush()

        [withdrawal] = self._withdrawals()
        self.assertEqual([member["mission"] for member in withdrawal.payload["members"]], [mission_id])
        self.assertEqual(self._unattempted(), [])
        self.assertEqual(self.channel.notifications, [])
        self.assertEqual(self._digest_receipts(), [])
        self._force_age_flush()
        self.assertEqual([node.id for node in self._withdrawals()], [withdrawal.id])

    def test_withdrawal_attempt_is_never_dispatched_or_settled(self) -> None:
        from agentos.storage.database import StorageError
        from agentos.storage.notification_delivery import invoke, outcome
        decision = self._decision("answered")
        self._queue("answered", decision=decision.id)
        answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "owner"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        receipt = self._withdraw()
        deliver = mock.Mock()
        with self.assertRaisesRegex(StorageError, "storage.notification_attempt_withdrawn"):
            invoke(self.graph, receipt, deliver)
        deliver.assert_not_called()
        with self.assertRaisesRegex(StorageError, "storage.notification_attempt_withdrawn"):
            outcome(self.graph, {**receipt.payload, "effect": EFFECT_NOTIFICATION_DIGEST,
                                 "attempt_receipt_id": receipt.id})
        self.assertEqual(self._digest_receipts(), [])
        self.assertEqual(self.channel.notifications, [])

    def test_withdrawal_batches_are_finite_and_restart_adds_none(self) -> None:
        answered = self._decision("answered")
        answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "owner"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, answered.id, "answers")
        members = [self._queue(f"stale-{number}", decision=answered.id).payload["member_id"] for number in range(5)]

        first = self._withdraw(limit=2)
        second = self._withdraw(limit=2)
        self.assertEqual([member["member_id"] for member in first.payload["members"]], members[:2])
        self.assertEqual([member["member_id"] for member in second.payload["members"]], members[2:4])
        self.assertEqual(self._unattempted(), members[4:])

        # A restarted process that crashed before commit retires the rest once.
        restarted = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.addCleanup(restarted.close)
        with mock.patch("agentos.storage.graph.GraphStore.put_node", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self._withdraw(restarted)
        self.assertEqual(self._unattempted(), members[4:])
        third = self._withdraw(restarted)
        self.assertEqual([member["member_id"] for member in third.payload["members"]], members[4:])
        again = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.addCleanup(again.close)
        self.assertIsNone(self._withdraw(again))
        self.assertIsNone(self._withdraw())
        self.assertEqual([node.id for node in self._withdrawals()], [third.id, second.id, first.id])
        self.assertEqual(self._unattempted(), [])
        self.assertEqual(self.channel.notifications, [])
        with self.assertRaises(ValueError):
            self._withdraw(limit=0)

    def test_concurrent_change_or_fence_discards_stale_selection(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from agentos.storage import notification_delivery, recovery
        from agentos.storage.database import StorageError
        answered = self._decision("answered")
        answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "owner"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, answered.id, "answers")
        self._queue("stale", decision=answered.id)
        select = notification_delivery.stale

        def racing(change):
            def selected(tx, *args):
                locked = tx.conn.execute("SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() "
                    "AND relation='agentos.journal_heads'::regclass AND mode='RowShareLock' AND granted").fetchone()
                self.assertIsNone(locked, "stale selection held the commit-order lock")
                result = select(tx, *args)
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(change).result(10)
                return result
            return mock.patch.object(notification_delivery, "stale", selected)

        with racing(lambda: self.graph.put_node("Event", {"kind": "fixture.race"}, {"creator": "fixture"})):
            self.assertIsNone(self._withdraw())
        self.assertEqual(self._withdrawals(), [])
        self.assertEqual(self._unattempted(), ["stale"])

        with racing(lambda: recovery.fence_project(self.database, self.scope, self.project, reason="fixture fence")):
            with self.assertRaisesRegex(StorageError, "storage.notification_worker_fenced"):
                self._withdraw()
        self.assertEqual(self._withdrawals(), [])
        with self.assertRaisesRegex(StorageError, "storage.notification_worker_fenced"):
            self._withdraw()
        # A worker started after the fence retires the member exactly once.
        fenced = Notifier(self.graph, channels=[self.channel], now=self.clock)
        self.addCleanup(fenced.close)
        receipt = self._withdraw(fenced)
        self.assertEqual(receipt.payload["recovery_epoch"], fenced._notification_epoch)
        self.assertIsNone(self._withdraw(fenced))
        self.assertEqual([node.id for node in self._withdrawals()], [receipt.id])
        self.assertEqual(self.channel.notifications, [])


class DigestRenderUnitTest(unittest.TestCase):
    def test_render_digest_overflow_and_counts(self) -> None:
        members = [
            {"title": f"Mission failed: g{i}", "state": "FAILED",
             "mission": f"m{i}"}
            for i in range(4)
        ]
        members.append({
            "title": "Draft ready: done", "state": "DRAFT_READY", "mission": "m4",
        })
        out = render_digest(members)
        self.assertEqual(out["count"], 5)
        self.assertTrue(out["digest"])
        self.assertEqual(out["title"], "Agent OS · 5 updates")
        self.assertIn("Ready to review: 1", out["body"])
        self.assertIn("Couldn’t finish: 4", out["body"])
        self.assertIn("…and 2 more", out["body"])
        bullets = [ln for ln in out["body"].splitlines() if ln.startswith("• ")]
        self.assertEqual(len(bullets), 3)

class DriverFlushHookTest(unittest.TestCase):
    """Driver tick always invokes digest flush (even with no missions)."""

    def test_driver_run_calls_flush_due_digests(self) -> None:
        from unittest import mock
        from agentos.server import Driver

        service = mock.Mock()
        service.list_missions.return_value = []
        service.notifier = mock.Mock()
        driver = Driver(service, interval=0.01)
        driver._stop_event.set()  # ensure loop body runs once then exits wait
        # run() checks _stop at top of wait; force one iteration manually
        # by calling the loop body pattern: stop is set, wait returns True
        # immediately, but the while condition fails on second check.
        # Instead invoke one tick of the work the Driver does.
        driver._stop_event = mock.Mock()
        # First is_set False (enter loop), then True (exit after wait).
        driver._stop_event.is_set.side_effect = [False, True]
        driver._stop_event.wait.return_value = True
        driver.run()
        service.notifier.flush_due_digests.assert_called_once_with()


class PendingRecordSchemaTest(unittest.TestCase):
    """Version 32 records unattempted queued members; the runtime only reads it."""

    def test_expected_versions_end_at_the_current_version(self) -> None:
        # No literal version here: a Build that adds a schema version may
        # write agentos/storage/schema.py and not this file (2026-11-11, Build
        # 01M74W2SJH added version 35 and stopped on the old literal 34).
        from agentos.storage import schema
        versions = schema.expected_versions()
        self.assertGreaterEqual(schema.VERSION, 34)
        self.assertEqual([version for version, _ in versions], list(range(1, schema.VERSION + 1)))
        self.assertEqual(versions[32:34], [(33, schema.V33_DIGEST), (34, schema.V34_DIGEST)])
        self.assertEqual(versions[-1], (schema.VERSION, getattr(schema, f"V{schema.VERSION}_DIGEST")))

    def test_version_34_waits_for_recorded_version_33(self) -> None:
        from unittest import mock
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {32}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v33") as previous, \
                mock.patch.object(schema, "_upgrade_v34") as upgrade:
            schema._upgrade_current(conn, "runtime", start=34)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(33)
            schema._upgrade_current(conn, "runtime", start=33)
            previous.assert_called_once_with(conn)
            upgrade.assert_called_once_with(conn)

    def test_version_34_flags_foreign_edges_with_rerun_safe_statements(self) -> None:
        import hashlib
        from unittest import mock
        from agentos.storage import query_schema, schema

        ddl = schema.V34_DDL
        self.assertIn("ADD COLUMN IF NOT EXISTS query_foreign boolean NOT NULL DEFAULT false", ddl)
        self.assertIn("CREATE OR REPLACE FUNCTION agentos.populate_work_edge()", ddl)
        self.assertIn("CREATE INDEX IF NOT EXISTS graph_foreign_edges ON agentos.graph_edges(workspace_id,type,id) "
                      "WHERE query_foreign", ddl)
        self.assertIn("CREATE OR REPLACE TRIGGER graph_refresh_foreign_edges AFTER UPDATE OF project_id "
                      "ON agentos.graph_nodes", ddl)
        self.assertIn("EXECUTE FUNCTION agentos.refresh_work_edges()", ddl)
        creates = [line for line in ddl.splitlines() if line.startswith("CREATE ")]
        self.assertTrue(all(line.startswith(("CREATE OR REPLACE", "CREATE INDEX IF NOT EXISTS"))
                            for line in creates), creates)
        # Version 29 keeps its own definition; version 34 replaces it in place.
        self.assertIn("CREATE FUNCTION agentos.populate_work_edge()", query_schema.DDL)
        self.assertNotIn("query_foreign", query_schema.DDL)
        self.assertIn("NEW.query_foreign := NEW.kind='asserted' AND coalesce(NEW.query_foreign,true);",
                      schema.V34_WORK_EDGE)
        self.assertTrue(schema.V34_BACKFILL.startswith("UPDATE agentos.graph_edges e"))
        self.assertIn("WHERE e.query_foreign IS DISTINCT FROM", schema.V34_BACKFILL)
        self.assertEqual(schema.V34_DIGEST,
                         hashlib.sha256((schema.V34_DDL + schema.V34_BACKFILL).encode()).hexdigest())
        conn = mock.Mock()
        schema._upgrade_v34(conn)
        statements = [call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(statements[:2], [schema.V34_DDL, schema.V34_BACKFILL])
        query, params = conn.execute.call_args.args
        self.assertIn("ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V34_DIGEST,))

    def test_missing_rerun_safe_record_reruns_from_that_version(self) -> None:
        from agentos.storage import schema
        versions = schema.expected_versions()
        without = lambda *missing: [row for row in versions if row[0] not in missing]
        self.assertEqual(schema._upgrade_start(versions[:33], versions), 34)
        self.assertEqual(schema._upgrade_start(without(33), versions), 33)
        self.assertEqual(schema._upgrade_start(without(32, 34), versions), 32)
        self.assertIsNone(schema._upgrade_start(without(31), versions))
        self.assertIsNone(schema._upgrade_start([], versions))
        self.assertIsNone(schema._upgrade_start(versions[:32] + [(34, "other")], versions))

    def test_version_33_waits_for_recorded_version_32(self) -> None:
        from unittest import mock
        from agentos.storage import schema

        conn = mock.Mock()
        recorded = {31}
        with mock.patch.object(schema, "_recorded", side_effect=lambda _, version: version in recorded), \
                mock.patch.object(schema, "_upgrade_v32") as previous, \
                mock.patch.object(schema, "_upgrade_v33") as upgrade:
            schema._upgrade_current(conn, "runtime", start=33)
            upgrade.assert_not_called()
            previous.side_effect = lambda *_: recorded.add(32)
            schema._upgrade_current(conn, "runtime", start=32)
            previous.assert_called_once_with(conn, "runtime")
            upgrade.assert_called_once_with(conn)

    def test_version_33_partial_index_and_rerun_safe_statements(self) -> None:
        import hashlib
        from unittest import mock
        from agentos.storage import schema

        self.assertIn("CREATE INDEX IF NOT EXISTS attempts_unknown_outcome", schema.V33_DDL)
        self.assertIn("ON agentos.job_attempts(workspace_id,project_id,job_id,attempt)", schema.V33_DDL)
        self.assertIn("WHERE status='error' AND error_code='worker_outcome_unknown'", schema.V33_DDL)
        self.assertEqual(schema.V33_DIGEST, hashlib.sha256(schema.V33_DDL.encode()).hexdigest())
        conn = mock.Mock()
        schema._upgrade_v33(conn)
        self.assertEqual(conn.execute.call_args_list[0], mock.call(schema.V33_DDL))
        query, params = conn.execute.call_args.args
        self.assertIn("ON CONFLICT (version) DO NOTHING", query)
        self.assertEqual(params, (schema.V33_DIGEST,))

    def test_version_32_forces_scoped_row_security_and_grants_select_only(self) -> None:
        from agentos.storage import schema
        self.assertEqual(schema.NOTIFICATION_TABLES, ("notification_attempted", "notification_unattempted"))
        statements = [statement.as_string(None) for statement in schema.v32_access("owner", "aos_runtime")]
        for table in schema.NOTIFICATION_TABLES:
            self.assertIn(f"ALTER TABLE agentos.{table} ENABLE ROW LEVEL SECURITY;", schema.V32_DDL)
            self.assertIn(f"ALTER TABLE agentos.{table} FORCE ROW LEVEL SECURITY;", schema.V32_DDL)
            self.assertIn(f"CREATE POLICY scope_read ON agentos.{table} FOR SELECT USING (", schema.V32_DDL)
            self.assertIn(f'GRANT SELECT ON "agentos"."{table}" TO "aos_runtime"', statements)
            self.assertIn(f'REVOKE ALL ON "agentos"."{table}" FROM "aos_runtime"', statements)
        grants = [statement for statement in statements + schema.V32_DDL.split(";") if "GRANT " in statement]
        self.assertEqual(len(grants), 2)
        self.assertTrue(all(grant.startswith("GRANT SELECT ON") for grant in grants), grants)
        self.assertEqual(sum("CREATE POLICY" in statement for statement in statements), 2)
        self.assertTrue(all('TO "owner"' in statement for statement in statements if "CREATE POLICY" in statement))

    def test_version_32_rerun_tolerates_existing_objects(self) -> None:
        from agentos.storage import schema
        creates = [line for line in schema.V32_DDL.splitlines() if line.startswith("CREATE ")]
        self.assertTrue(creates)
        for line in creates:
            self.assertTrue(line.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS",
                                             "CREATE OR REPLACE", "CREATE POLICY scope_read")), line)
        for table in schema.NOTIFICATION_TABLES:
            self.assertIn(f"DROP POLICY IF EXISTS scope_read ON agentos.{table};", schema.V32_DDL)
        self.assertTrue(schema.V32_BACKFILL.startswith("DELETE FROM agentos.notification_unattempted;\n"
                                                       "DELETE FROM agentos.notification_attempted;\n"))

    def test_version_32_trigger_fires_for_receipts_with_row_scope(self) -> None:
        from agentos.storage import schema
        self.assertIn("AFTER INSERT ON agentos.graph_nodes\n FOR EACH ROW WHEN (NEW.type='Receipt')", schema.V32_DDL)
        function = schema.V32_DDL[schema.V32_DDL.index("CREATE OR REPLACE FUNCTION"):
                                  schema.V32_DDL.index("REVOKE ALL ON FUNCTION")]
        self.assertNotIn("current_setting", function)
        self.assertIn("SECURITY DEFINER", function)
        self.assertIn("NEW.workspace_id", function)

    def test_pending_falls_back_to_the_full_history_query(self) -> None:
        from unittest import mock
        from agentos.storage import notification_pending

        class Tx:
            conn = None
            scope = mock.Mock(workspace="workspace")
            project = "project"

        ran = []
        for available in (True, False):
            with mock.patch.object(notification_pending, "require_project"), \
                    mock.patch.object(notification_pending, "available", return_value=available), \
                    mock.patch.object(notification_pending, "complete_rows",
                                      lambda conn, query, params: ran.append((query, params)) or []):
                self.assertEqual(notification_pending.pending(Tx(), "channel"), [])
        (recorded, recorded_params), (history, history_params) = ran
        scope = ("workspace", "project")
        self.assertTrue(recorded.startswith(notification_pending.UNATTEMPTED))
        self.assertNotIn("FROM attempted", recorded)
        self.assertEqual(recorded_params, (*scope, "channel", "channel", *scope * 4))
        self.assertEqual(history, notification_pending.RECEIPTS + notification_pending.HISTORY
                         + notification_pending.ELIGIBLE.replace("{live_pass}", notification_pending.LIVE_PASS[False]))
        self.assertEqual(history_params, (*scope, "channel", "channel", "channel", *scope * 4))
        # Eligibility, ranking and ordering are the same text in both queries,
        # except the live probe check, which reads stored documents when
        # every Event has one (mocked availability covers both here), and the
        # recorded path's fenced ids, which replace the same JSON reads.
        eligible = notification_pending.ELIGIBLE
        tail = eligible[eligible.index("(coalesce(q.p->>'decision'"):]
        fenced = notification_pending.ELIGIBLE_FENCED
        fenced_tail = fenced[fenced.index("(coalesce(q.p->>'decision'"):]
        self.assertEqual(fenced_tail.replace("f.decision", "q.p->>'decision'").replace("f.mission", "q.p->>'mission'"),
                         tail)
        self.assertIn("q.p->>'mission' AS mission OFFSET 0) f WHERE (coalesce", recorded)
        self.assertTrue(recorded.endswith(fenced_tail.replace("{live_pass}", notification_pending.LIVE_PASS[True])))
        self.assertTrue(history.endswith(tail.replace("{live_pass}", notification_pending.LIVE_PASS[False])))

    def test_stale_selection_reads_either_source_in_one_finite_batch(self) -> None:
        from unittest import mock
        from agentos.storage import notification_pending

        ran = []

        class Conn:
            def execute(self, query, params, prepare=None):
                # Never a server-side prepared statement: a generic plan
                # would ignore the project and channel values.
                self.prepare = prepare
                ran.append((query, params))
                return mock.Mock(fetchall=lambda: [])

        class Tx:
            conn = Conn()
            scope = mock.Mock(workspace="workspace")
            project = "project"

        for available in (True, False):
            with mock.patch.object(notification_pending, "require_project"), \
                    mock.patch.object(notification_pending, "available", return_value=available):
                self.assertEqual(notification_pending.stale(Tx(), "channel", 500), [])
                self.assertIs(Tx.conn.prepare, False)
        for limit in (0, notification_pending.STALE_BATCH_LIMIT + 1, 1.5, None):
            with self.assertRaises(ValueError):
                notification_pending.stale(Tx(), "channel", limit)
        (recorded, recorded_params), (history, history_params) = ran
        scope = ("workspace", "project")
        self.assertTrue(recorded.startswith(notification_pending.UNATTEMPTED))
        self.assertNotIn("FROM attempted", recorded)
        self.assertEqual(recorded_params, (*scope, "channel", "channel", *scope * 3, 500))
        self.assertTrue(history.startswith(notification_pending.RECEIPTS + notification_pending.HISTORY))
        self.assertIn("WHERE " + notification_pending.ATTEMPTED + "s.reason IS NOT NULL", history)
        self.assertEqual(history_params, (*scope, "channel", "channel", "channel", *scope * 3, 500))
        # Both sources share the proof predicates and the bounded ordering.
        predicates = notification_pending.STALE[:notification_pending.STALE.index("{live_pass}")]
        self.assertIn(predicates, recorded)
        self.assertIn(predicates, history)
        self.assertNotIn("{attempted}", recorded + history)
        self.assertNotIn("{live_pass}", recorded + history)
        # The reason is judged once per member, in record order, and the
        # limit ends the walk: the record's receipt_id is the ordered id.
        self.assertIn("SELECT u.receipt_id AS id,", recorded)
        self.assertIn("END AS reason OFFSET 0) s\n      WHERE s.reason IS NOT NULL ORDER BY q.id LIMIT %s\n", recorded)
        self.assertEqual(recorded.count("CASE"), 1)
        # Stored documents reach only live.probe Events through the index;
        # mocked availability is the same for Receipts and Events here.
        self.assertIn(notification_pending.LIVE_PASS[True], recorded)
        self.assertIn(notification_pending.LIVE_PASS[False], history)
        self.assertNotIn("convert_from(newer.", recorded)

    def test_live_pass_forms_compare_the_same_fields(self) -> None:
        from agentos.storage import notification_pending
        decoded, indexed = notification_pending.LIVE_PASS[False], notification_pending.LIVE_PASS[True]
        narrowing = " AND newer.query_kind=md5('live.probe')\n        AND newer.id>"
        self.assertIn(narrowing, indexed)
        self.assertEqual(indexed.replace(narrowing, " AND newer.id>", 1)
                         .replace("newer.query_payload", "convert_from(newer.payload,'UTF8')::jsonb")
                         .replace("newer.query_provenance", "convert_from(newer.provenance,'UTF8')::jsonb"),
                         decoded)

    def test_decision_routing_reads_stored_documents_and_falls_back_to_payloads(self) -> None:
        from unittest import mock
        from agentos.storage import notification_decisions, notification_pending

        ran = []

        class Conn:
            def execute(self, query, params):
                ran.append((query, params))
                return mock.Mock(fetchone=lambda: {"n": 0})

        class Tx:
            conn = Conn()
            scope = mock.Mock(workspace="workspace")
            project = "project"

        decision = mock.Mock(id="decision", payload={"title": "title"})
        for available in (True, False):
            with mock.patch.object(notification_pending, "available", return_value=available), \
                    mock.patch.object(notification_decisions, "available", return_value=available):
                self.assertTrue(notification_decisions.recent_ack(Tx(), decision, 10.0, 5))
                self.assertEqual(notification_decisions.attempt_count(Tx(), "channel", 10.0, 5), 0)
        (ack, ack_params), (count, count_params), (old_ack, old_ack_params), (old_count, old_count_params) = ran
        effects = ['decision_push_scheduled', 'notification', 'notification_attempt', 'decision_push_suppressed',
                   'approval_batch_attempt', 'approval_batch']
        self.assertIn("d.query_payload->>'title'=%s", ack)
        self.assertIn("a.query_payload->>'choice'='acknowledge'", ack)
        self.assertNotIn("convert_from", ack + count)
        self.assertIn("query_effect=ANY", count)
        self.assertEqual(count_params, ("workspace", "project", effects, ["channel"], "channel", "channel", 10.0, 10.0, 5))
        self.assertIn("convert_from(d.payload,'UTF8')::jsonb->>'title'=%s", old_ack)
        self.assertIn("convert_from(a.payload,'UTF8')::jsonb->>'choice'='acknowledge'", old_ack)
        self.assertTrue(old_count.startswith(notification_pending.RECEIPTS))
        self.assertEqual(old_count_params, ("workspace", "project", "channel", "channel", 10.0, 10.0, 5))
        # Stored documents also narrow by the version 37 title digest first.
        self.assertIn("AND d.query_title=md5(%s) AND d.query_payload->>'title'=%s", ack)
        self.assertNotIn("query_title", old_ack)
        self.assertEqual(ack_params, old_ack_params[:4] + ("title",) + old_ack_params[4:])
        # The counting predicates are the same text over either source.
        self.assertEqual(count[count.index("facts AS"):], old_count[old_count.index("facts AS"):])


if __name__ == "__main__":
    unittest.main()
