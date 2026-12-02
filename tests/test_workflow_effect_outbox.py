"""Crash and replay proofs for committed workflow effects."""
from __future__ import annotations
import json
import math
from pathlib import Path
import threading
import time
import unittest

try:
    from support import load_scaled
except ImportError:  # imported as tests.test_workflow_effect_outbox
    from tests.support import load_scaled
from unittest import mock
from agentos import approval_binding
from agentos import service as service_mod
from agentos import transitions as tr
from agentos.attention import (
    EFFECT_NOTIFICATION_DIGEST, EFFECT_NOTIFICATION_DIGEST_ATTEMPT,
    EFFECT_STATE_NOTIFICATION, Notifier,
)
from agentos.bundles import collect_mission_bundle
from agentos.evidence import evidence_pack
from agentos.ids import utc_now
from agentos.mission import mission_digest
from agentos.replay import replay_mission
from agentos.runner.adapter import PreparedRun
from agentos.runner.process import (
    ProcessHandle, RunPaths, SupervisorAttachment,
)
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService, ServiceError, WorkflowEffectQueue
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.effect_queue import PostgresEffectQueue
from agentos.storage.notification_pending import pending
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import NativeGraphCase, make_service

#: Fixture paths from a created (SPEC_READY) mission to each starting state.
_PATHS = {
    tr.SPEC_READY: (),
    tr.APPROVED: ((tr.APPROVED, "approve"),),
    tr.RUNNING: ((tr.APPROVED, "approve"), (tr.RUNNING, "launch")),
    tr.WAITING: ((tr.APPROVED, "approve"), (tr.RUNNING, "launch"),
                 (tr.WAITING, "amendment_requested")),
    tr.FAILED: ((tr.APPROVED, "approve"), (tr.RUNNING, "launch"),
                (tr.FAILED, "provider_failed")),
    tr.CANCELLED: ((tr.CANCELLED, "cancel"),),
}
class PreparedAdapter:
    prompt_note = ""
    def prepare_run(self, _context):
        return PreparedRun(("/bin/true",), {"PATH": "/usr/bin:/bin"})
class RecordingChannel:
    channel_id = "test"
    def __init__(self) -> None:
        self.notifications: list[dict] = []
    def deliver_notification(self, notification: dict) -> dict:
        self.notifications.append(dict(notification))
        return {"ok": True}
class ResultChannel(RecordingChannel):
    def __init__(self, result: dict) -> None:
        super().__init__()
        self.result = result
    def deliver_notification(self, notification: dict) -> dict:
        self.notifications.append(dict(notification))
        return dict(self.result)
class AmbiguousChannel(RecordingChannel):
    def deliver_notification(self, notification: dict) -> dict:
        self.notifications.append(dict(notification))
        if len(self.notifications) == 1:
            raise KeyboardInterrupt("provider accepted before process stopped")
        return {"ok": True}
class WorkflowEffectOutboxTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
    def _peer(self, host=None) -> MissionService:
        """A second process: its own connections to the same project."""
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        return self._hosted(
            ProjectGraph(database, self.scope, self.project),
            host or self.identities.host(self.scope.workspace, "peer process"))
    def _launcher(self) -> MissionService:
        """A service on the one host whose checkout serves /proof/repo."""
        if not hasattr(self, "launch_host"):
            self.launch_host = self.identities.host(
                self.scope.workspace, "outbox launch host")
            self.identities.bind_checkout(
                self.scope.workspace, self.launch_host, "/proof/repo", self.project)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        return self._hosted(self.graph, self.launch_host)
    def _hosted(self, graph, host) -> MissionService:
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(self.root / "blobs"), host=host,
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(graph, self.root / "state", persistence=persistence)
    def _mission(self, state: str, *, goal: str = "outbox proof") -> str:
        serial = len(self.graph.nodes_of_type("Mission", limit=1000))
        node = self.mission(f"mission-{serial}", goal=goal, payload={
            "engine": "stub",
            "repository": {"root": "/proof/repo", "slug": "proof/repo",
                           "base_branch": "main", "base_commit": "a" * 40},
            "writable_paths": ["agentos/service.py"],
        })
        for to_state, trigger in _PATHS[state]:
            self.transition_event_row(node.id, to_state, trigger)
        if state == tr.APPROVED:
            self._approve(node)
        return node.id
    def _approve(self, node) -> None:
        # Launch consumes the approval Answer that binds this exact mission
        # (approval_binding.require_launch), so an APPROVED fixture carries
        # the same bound card and answer a real approve() records.
        digest = mission_digest(dict(node.payload))
        base_commit = node.payload["repository"]["base_commit"]
        card = self.graph.put_node("Decision", {
            "kind": "mission_approval", "mission_digest": digest,
            "base_commit": base_commit,
            approval_binding.BINDING_FIELD: approval_binding.issue(digest),
        }, {"creator": "agentos"})
        self.graph.put_edge(card.id, node.id, "decides")
        answer = self.graph.put_node("Answer", {
            "choice": "approve", "approver": "test", "digest": digest,
            "base_commit": base_commit,
            approval_binding.BINDING_FIELD: approval_binding.issue(digest),
        }, {"creator": "test"})
        self.graph.put_edge(answer.id, card.id, "answers")
    def _restart(self) -> MissionService:
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.service = self.make_service()
        return self.service
    def _outbox(self, event_id: str | None = None) -> list[dict]:
        with self.database.read_snapshot(self.scope) as conn:
            rows = conn.execute(
                "SELECT e.*,convert_from(j.body,'UTF8')::jsonb->'payload' AS transition"
                " FROM agentos.effects e JOIN agentos.journal j ON j.workspace_id=e.workspace_id"
                " AND j.position=e.source_position"
                " WHERE e.workspace_id=%s AND e.project_id=%s"
                " ORDER BY e.source_position,e.ordinal",
                (self.scope.workspace, self.project)).fetchall()
        return [
            {**row, "effect_id": str(row["id"]),
             "transition_event_id": row["transition"]["event_id"],
             "workflow_version": row["transition"]["version"]}
            for row in rows
            if event_id is None or row["transition"]["event_id"] == event_id
        ]
    def _expire(self, effect_id: str) -> None:
        """The claim holder stopped: its lease ran out on the server clock."""
        self.admin.execute(
            "UPDATE agentos.effects SET lease_until=clock_timestamp()-interval '1 second'"
            " WHERE workspace_id=%s AND id=%s",
            (self.scope.workspace, effect_id))
    def _receipts(self, effect: str) -> list:
        return [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == effect
        ]
    def _pending(self, channel_id: str) -> list[dict]:
        """Queued digest members the channel has not attempted yet."""
        with self.graph.transaction() as tx:
            return pending(tx, channel_id)
    def test_decision_routing_counts_the_same_from_documents_and_payloads(self) -> None:
        import time
        from agentos.storage import notification_decisions, notification_pending
        put = lambda kind, payload: self.graph.put_node(kind, payload, {"creator": "test"})
        earlier, card = (put("Decision", {"kind": "notice", "title": "same title"}) for _ in range(2))
        self.graph.put_edge(put("Answer", {"choice": "acknowledge"}).id, earlier.id, "answers")
        now = time.time()
        for decision, effect in (("one", "notification"), ("two", "decision_push_suppressed"), ("three", "other")):
            put("Receipt", {"effect": effect, "channel": "apns", "decision": decision, "attempted_at": now})
        put("Receipt", {"effect": "approval_batch", "channel": "apns", "flushed_at": now,
                        "members": [{"decision": "four"}]})
        put("Receipt", {"effect": "notification", "channel": "elsewhere", "decision": "five", "attempted_at": now})
        seen = []
        for available in (None, False):
            patches = [] if available is None else [
                mock.patch.object(module, "available", return_value=available)
                for module in (notification_decisions, notification_pending)]
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            with self.graph.transaction() as tx:
                if available is None:  # The fixture stores documents, so this pass reads them.
                    self.assertTrue(all(notification_decisions.available(tx.conn, tx.scope, tx.project, kind)
                                        for kind in ("Decision", "Answer", "Receipt")))
                seen.append((notification_decisions.recent_ack(tx, card, now + 60, 3600),
                             notification_decisions.recent_ack(tx, card, now + 7200, 3600),
                             notification_decisions.attempt_count(tx, "apns", now + 60, 3600)))
        self.assertEqual(seen, [(True, False, 3)] * 2)
    def _transitions(self, mission_id: str) -> list:
        return [
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="produced", direction="out")
            if node.payload.get("kind") == "workflow.transition"
        ]
    def _commit_then_crash(
        self, mission_id: str, state: str, trigger: str,
        *, blocked: str | None = None,
    ):
        with mock.patch.object(
                self.service, "_run_effects",
                side_effect=RuntimeError("process stopped after commit")):
            with self.assertRaisesRegex(RuntimeError, "after commit"):
                self.service._observe(
                    mission_id, state, trigger=trigger, blocked=blocked)
        return max(self._transitions(mission_id),
                   key=lambda node: node.payload["version"])
    def test_state_event_and_every_effect_intent_commit_atomically(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="engine exited")
        self.assertEqual(self.service._mission_row(mission_id)["state"], tr.FAILED)
        rows = self._outbox(event.id)
        self.assertEqual(
            [row["effect"] for row in rows],
            list(event.payload["effects"]),
        )
        self.assertEqual([row["ordinal"] for row in rows], [0, 1, 2, 3])
        self.assertEqual(
            {row["workflow_version"] for row in rows},
            {event.payload["version"]},
        )
        self.assertTrue(all(row["state"] == "pending" for row in rows))
        self.assertTrue(all(row["receipt_id"] is None for row in rows))
    def test_outbox_insert_failure_rolls_back_the_whole_transition(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        before = self.service.reducer.current(mission_id)
        events = self._transitions(mission_id)
        self.admin.execute(
            "CREATE FUNCTION public.outbox_unavailable() RETURNS trigger LANGUAGE plpgsql"
            " AS $$BEGIN RAISE EXCEPTION 'outbox unavailable'; END$$;"
            "CREATE TRIGGER outbox_unavailable BEFORE INSERT ON agentos.effects"
            " FOR EACH ROW EXECUTE FUNCTION public.outbox_unavailable()")
        self.addCleanup(
            self.admin.execute,
            "DROP TRIGGER outbox_unavailable ON agentos.effects;"
            "DROP FUNCTION public.outbox_unavailable()")
        with self.assertRaisesRegex(Exception, "outbox unavailable"):
            self.service._observe(
                mission_id, tr.FAILED, trigger="provider_failed")
        self.assertEqual(self.service.reducer.current(mission_id), before)
        self.assertEqual(
            self.service._mission_row(mission_id)["state"], tr.RUNNING)
        self.assertEqual(self._outbox(), [])
        self.assertEqual(
            [node.id for node in self._transitions(mission_id)],
            [node.id for node in events])
    def test_restart_replays_all_four_effects_once_and_receipts_them(self) -> None:
        failed = self._mission(tr.RUNNING, goal="failure source")
        queued = self._mission(tr.APPROVED, goal="waiting creator")
        self._mission(tr.CANCELLED, goal="related mission")
        event = self._commit_then_crash(
            failed, tr.FAILED, "provider_failed", blocked="provider exited 9")
        channel = RecordingChannel()
        recovered = self._restart()
        recovered.notifier.channels = [channel]
        starts: list[str] = []
        def start_run(*, mission_id: str) -> dict:
            starts.append(mission_id)
            row = recovered._mission_row(mission_id)
            recovered._observe(
                mission_id, tr.RUNNING, trigger="launch",
                cursor=recovered._cursor_for(mission_id, row),
            )
            return {"state": tr.RUNNING}
        with mock.patch.object(recovered, "start_run", side_effect=start_run), \
                mock.patch(
                    "agentos.service.policy_mod.fast_path_enabled",
                    return_value=False), \
                mock.patch(
                    "agentos.service.schedule_rebuild",
                    wraps=service_mod.schedule_rebuild,
                ) as rebuild:
            recovered.reconcile()
            recovered.reconcile()
        self.assertEqual(starts, [queued])
        # The cancelled fixture's own transition carries a rebuild intent too;
        # the failed transition's rebuild runs exactly once.
        self.assertEqual(
            [call.args[1] for call in rebuild.call_args_list].count(failed), 1)
        self.assertEqual(
            len([
                node for node in self.graph.nodes_of_type("Memory", limit=100)
                if node.payload["source"]["node_id"] == failed
            ]),
            1,
        )
        rows = self._outbox(event.id)
        notifications = self._receipts(EFFECT_STATE_NOTIFICATION)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(
            notifications[0].payload["workflow_effect_id"],
            rows[1]["effect_id"],
        )
        deliveries = self._receipts(WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY)
        event_deliveries = [
            receipt for receipt in deliveries
            if receipt.payload.get("transition_event") == event.id
        ]
        self.assertEqual(
            {receipt.payload["intent"] for receipt in event_deliveries},
            set(event.payload["effects"]),
        )
        self.assertEqual(len(event_deliveries), 4)
        memory_delivery = next(
            receipt for receipt in event_deliveries
            if receipt.payload["intent"] == "failure_memory")
        self.assertIsNotNone(memory_delivery.payload["result"]["memory_id"])
        notify_delivery = next(
            receipt for receipt in event_deliveries
            if receipt.payload["intent"] == "notify_terminal")
        self.assertEqual(
            notify_delivery.payload["result"]["provider_delivery_semantics"],
            "single_attempt",
        )
        for receipt in event_deliveries:
            links = self.graph.neighbors(
                receipt.id, edge_type="receipt_of", direction="out")
            self.assertEqual(
                sorted(node.id for _, node in links), sorted([event.id, failed]))
        self.assertTrue(all(row["state"] == "delivered" for row in rows))
        self.assertEqual(
            {row["receipt_id"] for row in rows},
            {receipt.id for receipt in event_deliveries},
        )
        recovered.notifier.flush_due_digests(now=time.time() + 3600)
        recovered.notifier.flush_due_digests(now=time.time() + 7200)
        self.assertEqual(len(channel.notifications), 1)
        derived = [
            edge for edge, _ in self.graph.neighbors(
                failed, direction="both", kind="derived")
            if edge.method == "cooccurrence"
        ]
        self.assertTrue(derived)
        self.assertTrue(
            self.graph.verify_integrity()["payload_chain"]["healthy"])
    def test_notification_action_before_receipt_is_never_replayed(self) -> None:
        mission_id = self._mission(tr.WAITING)
        event = self._commit_then_crash(
            mission_id, tr.DRAFT_READY, "delivered")
        recovered = self._restart()
        recovered.notifier.channels = [RecordingChannel()]
        first = recovered._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        self.assertEqual(first["effect"], "notify_terminal")
        recovered._execute_workflow_effect(first, now=100.0)
        self.assertEqual(len(self._receipts(EFFECT_STATE_NOTIFICATION)), 1)
        # The process stops before the receipt; its lease runs out.
        self._expire(first["effect_id"])
        recovered = self._restart()
        recovered.notifier.channels = [RecordingChannel()]
        outcome = recovered.drive_workflow_effects(
            transition_event_id=event.id, limit=1)
        self.assertEqual(outcome, [])
        self.assertEqual(len(self._receipts(EFFECT_STATE_NOTIFICATION)), 1)
        self.assertEqual(self._outbox(event.id)[0]["state"], "ambiguous")
        self.assertEqual(
            [
                receipt for receipt in self._receipts(WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY)
                if receipt.payload.get("effect_id") == first["effect_id"]
            ],
            [],
        )
    def test_expired_lease_is_authoritative_over_its_former_holder(self) -> None:
        mission_id = self._mission(tr.FAILED)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="still failed")
        first = self.service._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        other = self._peer()
        self.assertIsNone(other._claim_workflow_effect(
            transition_event_id=event.id, now=399.0))
        self._expire(first["effect_id"])
        # The expired claim is never handed to another owner: delivery is
        # uncertain, so nothing claims the effect again.
        self.assertIsNone(other._claim_workflow_effect(
            transition_event_id=event.id, now=401.0))
        self.assertEqual(self._outbox(event.id)[0]["state"], "ambiguous")
        with mock.patch.object(self.service, "_record_failure_memory") as memory:
            with self.assertRaisesRegex(ServiceError, "claim_lost"):
                self.service._execute_workflow_effect(first, now=401.0)
        memory.assert_not_called()
        with self.assertRaisesRegex(StorageError, "effect_lease_lost"):
            self.service._complete_workflow_effect(first, {"stale": True})
        self.assertEqual(self._receipts(WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY), [])
    def test_separate_connections_preserve_transition_effect_order(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="ordered")
        other = self._peer()
        first = self.service._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        self.assertEqual(first["ordinal"], 0)
        self.assertIsNone(other._claim_workflow_effect(
            transition_event_id=event.id, now=100.0))
        self.service._complete_workflow_effect(first, {"ordered": 0})
        second = other._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        self.assertEqual(second["ordinal"], 1)
    def test_long_effect_renews_lease_and_cannot_be_reclaimed(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="slow dispatch")
        entered = threading.Event()
        release = threading.Event()
        outcomes: list[dict] = []
        def slow_dispatch() -> list[str]:
            entered.set()
            # Held longer than the renewal-observation sleep below; the
            # test releases it explicitly after the reclaim check. The
            # bound must SCALE like everything it races: a fixed 5s hold
            # under post-reboot load lost to lease_ttl*(4/3) stretching
            # past it — the effect completed, cleared its lease, and the
            # renewal sample read None (red on f062888, 2026-08-11).
            release.wait(load_scaled(30))
            return []
        def drive() -> None:
            outcomes.extend(self.service.drive_workflow_effects(
                transition_event_id=event.id, limit=1))
        # The native lease is whole server-clock seconds.
        lease_ttl = math.ceil(load_scaled(2))
        with mock.patch.object(
                self.service, "dispatch_queued", side_effect=slow_dispatch), \
                mock.patch.object(
                    # 0.12s lost the race to scheduler jitter on contended
                    # hosts (candidate-gate flake 2026-07-27): the renewal
                    # heartbeat must outpace the lease by a wide margin;
                    # the TTL itself now scales with host load.
                    PostgresEffectQueue, "_WORKFLOW_EFFECT_LEASE_SECONDS",
                    lease_ttl):
            thread = threading.Thread(target=drive)
            thread.start()
            # release ALWAYS fires, pass or fail: a failing assertion in
            # this block used to leave the non-daemon drive thread parked
            # for the full hold bound (and, after teardown, driving into a
            # closed graph) — a wedge that censors the real assertion.
            try:
                self.assertTrue(entered.wait(load_scaled(10)))
                initial = self._outbox(event.id)[0]["lease_until"]
                # Sleep past one renewal interval, scaled with host load: a
                # 1.2s fixed TTL let gate load starve the renewal thread
                # past expiry and a rival claim succeeded (red on 556c1e2,
                # 2026-08-11). The ratio (sleep = 4/3 TTL) is what the test
                # pins, not the absolute wall time.
                time.sleep(lease_ttl * (4 / 3))
                renewed = self._outbox(event.id)[0]["lease_until"]
                self.assertGreater(renewed, initial)
                other = self._peer()
                self.assertIsNone(other._claim_workflow_effect(
                    transition_event_id=event.id, now=time.time()))
            finally:
                release.set()
            thread.join(load_scaled(5))
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcomes[0]["delivered"])
    def _notification_claim(self) -> tuple[str, dict]:
        """A mission and the live claim on its terminal-notification effect;
        a native notification enqueues only under one."""
        mission_id = self._mission(tr.WAITING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed")
        claim = self.service._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        self.assertEqual(claim["effect"], "notify_terminal")
        return mission_id, claim
    def test_provider_false_result_is_single_attempt_and_not_false_green(self) -> None:
        mission_id, claim = self._notification_claim()
        mission = self.graph.require(mission_id)
        channel = ResultChannel({"ok": False, "failed": 1})
        notifier = Notifier(self.graph, channels=[channel])
        self.addCleanup(notifier.close)
        notifier.notify_state(mission, {
            "state": tr.FAILED, "transition": claim["effect_id"],
            "title": "Failed", "body": "Inspect",
            "workflow_effect_id": claim["effect_id"],
            "_workflow_claim": claim,
        })
        outcome = notifier.flush_due_digests(now=time.time() + 3600)
        self.assertFalse(outcome[0]["ok"])
        self.assertEqual(len(self._pending(channel.channel_id)), 0)
        digest = self._receipts(EFFECT_NOTIFICATION_DIGEST)[-1]
        self.assertIs(digest.payload["ok"], False)
        self.assertEqual(
            digest.payload["delivery_semantics"], "single_attempt")
        self.assertEqual(len(self._receipts(
            EFFECT_NOTIFICATION_DIGEST_ATTEMPT)), 1)
        channel.result = {"ok": True}
        self.assertEqual(
            notifier.flush_due_digests(now=time.time() + 7200), [])
        self.assertEqual(len(channel.notifications), 1)
        self.assertEqual(len(self._pending(channel.channel_id)), 0)
    def test_provider_acceptance_crash_is_never_replayed(self) -> None:
        mission_id, claim = self._notification_claim()
        mission = self.graph.require(mission_id)
        channel = AmbiguousChannel()
        notifier = Notifier(self.graph, channels=[channel])
        self.addCleanup(notifier.close)
        notifier.notify_state(mission, {
            "state": tr.FAILED, "transition": claim["effect_id"],
            "title": "Failed", "body": "Inspect",
            "workflow_effect_id": claim["effect_id"],
            "_workflow_claim": claim,
        })
        with self.assertRaises(KeyboardInterrupt):
            notifier.flush_due_digests(now=time.time() + 3600)
        self.assertEqual(len(self._receipts(EFFECT_NOTIFICATION_DIGEST)), 1)
        self.assertEqual(len(self._receipts(
            EFFECT_NOTIFICATION_DIGEST_ATTEMPT)), 1)
        self.assertEqual(len(self._pending(channel.channel_id)), 0)
        outcome = notifier.flush_due_digests(now=time.time() + 7200)
        self.assertEqual(outcome, [])
        self.assertEqual(len(channel.notifications), 1)
        digest = self._receipts(EFFECT_NOTIFICATION_DIGEST)[0]
        self.assertFalse(digest.payload["ok"])
        self.assertEqual(digest.payload["delivery_semantics"], "single_attempt")
    def test_cooccurrence_effect_executes_once_on_normal_transition(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        self.service.notifier.channels = []
        original = service_mod.schedule_rebuild
        with mock.patch(
                "agentos.service.policy_mod.fast_path_enabled",
                return_value=False), mock.patch(
                    "agentos.service.schedule_rebuild", wraps=original) as rebuild:
            result = self.service._observe(
                mission_id, tr.FAILED, trigger="provider_failed",
                blocked="cooccurrence proof")
            self.assertEqual(rebuild.call_count, 1)
            self.assertEqual(self.service.drive_workflow_effects(
                transition_event_id=result.event_id), [])
        rebuild_row = next(
            row for row in self._outbox(result.event_id)
            if row["effect"] == "cooccurrence_rebuild")
        self.assertEqual(rebuild_row["state"], "delivered")
        receipt = self.graph.require(rebuild_row["receipt_id"])
        self.assertEqual(receipt.payload["intent"], "cooccurrence_rebuild")
    def test_fast_mode_receipts_cooccurrence_effect_without_rebuild(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        self.service.notifier.channels = []
        with mock.patch(
                "agentos.service.policy_mod.fast_path_enabled",
                return_value=True), mock.patch(
                    "agentos.service.schedule_rebuild") as rebuild:
            result = self.service._observe(
                mission_id, tr.FAILED, trigger="provider_failed",
                blocked="fast-path proof")
        rebuild.assert_not_called()
        row = next(
            row for row in self._outbox(result.event_id)
            if row["effect"] == "cooccurrence_rebuild")
        self.assertEqual(row["state"], "delivered")
        receipt = self.graph.require(row["receipt_id"])
        self.assertEqual(receipt.payload["result"], {
            "skipped": True,
            "reason": "workflow.mode=fast",
        })
    def test_interrupted_memory_effect_keeps_its_one_artifact(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="memory crash")
        self.service.notifier.channels = []
        with mock.patch.object(self.service, "dispatch_queued", return_value=[]):
            self.service.drive_workflow_effects(
                transition_event_id=event.id, now=10.0, limit=2)
        claimed = self.service._claim_workflow_effect(
            transition_event_id=event.id, now=100.0)
        self.assertEqual(claimed["effect"], "failure_memory")
        first_result = self.service._execute_workflow_effect(
            claimed, now=100.0)
        self.assertIsNotNone(first_result["memory_id"])
        self._expire(claimed["effect_id"])
        recovered = self._restart()
        recovered.notifier.channels = []
        outcome = recovered.drive_workflow_effects(
            transition_event_id=event.id, now=401.0, limit=1)
        self.assertEqual(outcome, [])
        self.assertEqual(
            [
                node.id for node in self.graph.nodes_of_type("Memory", limit=100)
                if node.payload["source"]["node_id"] == mission_id
            ],
            [first_result["memory_id"]],
        )
        self.assertEqual(self._outbox(event.id)[2]["state"], "ambiguous")
    def test_first_failure_dead_letters_without_automatic_retry(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        event = self._commit_then_crash(
            mission_id, tr.FAILED, "provider_failed", blocked="permanent")
        self.service.notifier.channels = []
        failure = ServiceError("dispatch.permanent", "proof")
        with mock.patch.object(
                self.service, "dispatch_queued", side_effect=failure):
            first = self.service.drive_workflow_effects(
                transition_event_id=event.id, now=100.0, limit=1)
        self.assertTrue(first[0]["dead_lettered"])
        row = self._outbox(event.id)[0]
        self.assertEqual(row["state"], "ambiguous")
        failures = self._receipts(WorkflowEffectQueue.WORKFLOW_EFFECT_FAILURE)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].payload["attempt_count"], 1)
        self.assertIsNotNone(failures[0].payload["failed_at"])
        self.assertIn("operator_action", failures[0].payload)
        self.assertNotIn(
            "retry", failures[0].payload["operator_action"].casefold())
        links = self.graph.neighbors(
            failures[0].id, edge_type="receipt_of", direction="out")
        self.assertIn(mission_id, {node.id for _, node in links})
        alerts = self._receipts(EFFECT_STATE_NOTIFICATION)
        alert = alerts[-1]
        self.assertEqual(alert.payload["channel"], "in_app")
        self.assertEqual(alert.payload["action"], "Review")
        self.assertIn(failures[0].id, alert.payload["body"])
        story = self.service.show(mission_id)["story"]
        self.assertIn(failures[0].id, story[-1]["text"])
        bundle = collect_mission_bundle(self.graph, mission_id)
        self.assertIn(failures[0].id, {node.id for node in bundle.receipts})
        pack = evidence_pack(self.graph, mission_id)
        self.assertIn(
            failures[0].id, {node["id"] for node in pack["receipts"]})
        replay = replay_mission(self.graph, mission_id)
        self.assertIn(
            failures[0].id, {node["id"] for node in replay["timeline"]})
        # The uncertain effect holds its transition's later effects until an
        # operator reconciles it; nothing retries it automatically.
        self.assertIsNone(self.service._claim_workflow_effect(
            transition_event_id=event.id, now=102.0))
        self.assertEqual(self._outbox(event.id)[0]["attempts"], 1)
    def _crashed_launch(self, launch) -> dict:
        """Run ``launch`` on the checkout's host; its launcher dies at spawn.

        The launch reservation and its dispatched capacity claim stay held;
        the claim's lease then runs out on the server clock, as it does once
        the launching process is gone. Returns the reservation row."""
        self.service = self._launcher()
        self.service.engines["stub"] = PreparedAdapter()
        self.service.executor = mock.Mock()
        self.service.executor.launch.side_effect = KeyboardInterrupt(
            "died after spawn")
        manager = mock.Mock()
        manager.allocate.return_value = self._allocation("allocation", self.root)
        with mock.patch.object(
                MissionService, "_admission_blocker", return_value=None), \
                mock.patch.object(
                    MissionService, "_worktree_manager", return_value=manager):
            with self.assertRaises(KeyboardInterrupt):
                launch(self.service)
        self.service.executor.launch.assert_called_once()
        with self.database.read_snapshot(self.scope) as conn:
            reservation = conn.execute(
                "SELECT * FROM agentos.launch_reservations WHERE workspace_id=%s",
                (self.scope.workspace,)).fetchone()
        self.admin.execute(
            "UPDATE agentos.capacity_claims SET lease_until=clock_timestamp()-interval '1 second'"
            " WHERE workspace_id=%s AND reservation_id=%s",
            (self.scope.workspace, reservation["reservation_id"]))
        return reservation
    def _recover(self, *supervisors: SupervisorAttachment):
        """Restart on the same host and reconcile; returns (service, findings)."""
        recovered = self._launcher()
        recovered.engines["stub"] = PreparedAdapter()
        recovered.executor = mock.Mock()
        recovered.executor.matching_supervisors.return_value = list(supervisors)
        with mock.patch.object(
                MissionService, "_admission_blocker", return_value=None):
            findings = recovered.reconcile()
        recovered.executor.launch.assert_not_called()
        return recovered, findings
    def test_interrupted_dispatch_effect_launch_never_spawns_twice(self) -> None:
        source = self._mission(tr.RUNNING)
        queued = self._mission(tr.APPROVED)
        event = self._commit_then_crash(
            source, tr.FAILED, "provider_failed", blocked="slot opened")
        claims: list[dict] = []
        def dispatch(service):
            claims.append(service._claim_workflow_effect(
                transition_event_id=event.id, now=100.0))
            self.assertEqual(claims[0]["effect"], "dispatch_queued")
            service._execute_workflow_effect(claims[0], now=100.0)
        reservation = self._crashed_launch(dispatch)
        self.assertEqual(reservation["mission_id"], queued)
        self._expire(claims[0]["effect_id"])
        recovered, findings = self._recover()
        # The dispatch effect's delivery is uncertain, so it is never
        # replayed; the launch it started goes to the operator.
        self.assertEqual(self._outbox(event.id)[0]["state"], "ambiguous")
        self.assertIn(
            ("reconciliation_required", "exact live supervisor unavailable"),
            {(item.get("action"), item.get("reason"))
             for item in findings if item.get("mission") == queued})
        self.assertNotEqual(recovered.show(queued)["state"], tr.RUNNING)

    @staticmethod
    def _allocation(run_id: str, root: Path) -> WorktreeAllocation:
        return WorktreeAllocation(
            run_id=run_id,
            repository_root=root.as_posix(),
            base_commit="a" * 40,
            branch_name=f"agentos/{run_id[:16]}",
            worktree_path=root.as_posix(),
            created_at=utc_now(),
        )

    def _attachment(
        self, *, mission_id: str, reservation: dict, pid: int,
    ) -> SupervisorAttachment:
        run_id = str(reservation["run_id"])
        run_dir = (self.root / "state" / "runs" / run_id).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        allocation = self._allocation(run_id, self.root)
        handle = ProcessHandle(run_id, pid, RunPaths(run_dir))
        return SupervisorAttachment(
            mission_id=mission_id,
            reservation_id=str(reservation["reservation_id"]),
            run_node_id=run_id,
            handle=handle,
            run_payload={
                "engine": "stub",
                "verification_receipt_schema": "verification-receipt.v3",
                "allocation": allocation.to_dict(),
                "run_dir": run_dir.as_posix(),
                "supervisor_pid": pid,
                "started_at": utc_now(),
                "spawn_gate_wait_seconds": 0.0,
                "prompt": "approved prompt",
            },
        )

    def test_interrupted_launcher_is_adopted_and_poll_observes_outcome(self) -> None:
        mission_id = self._mission(tr.APPROVED)
        reservation = self._crashed_launch(
            lambda service: service.start_run(mission_id=mission_id))
        attachment = self._attachment(
            mission_id=mission_id, reservation=reservation, pid=4123)
        recovered, findings = self._recover(attachment)
        self.assertIn("launch_supervisor_adopted",
                      {item.get("action") for item in findings})
        view = recovered.show(mission_id)
        self.assertEqual(view["state"], tr.RUNNING)
        self.assertEqual(view["run_id"], reservation["run_id"])
        registered = recovered.registry.get(str(reservation["run_id"]))
        self.assertEqual(registered.supervisor_pid, 4123)

        attachment.handle.paths.outcome.write_text(json.dumps({
            "status": "provider_failed", "provider_exit_code": 9,
            "provider_group_dead": True,
        }), encoding="utf-8")
        with mock.patch.object(MissionService, "_worktree_manager"):
            view = recovered.poll(mission_id=mission_id)
        self.assertEqual(view["state"], tr.FAILED)
        self.assertEqual(view["blocked_reason"], "run.provider_failed")

    def test_duplicate_live_supervisors_require_recovery(self) -> None:
        mission_id = self._mission(tr.APPROVED)
        reservation = self._crashed_launch(
            lambda service: service.start_run(mission_id=mission_id))
        recovered, findings = self._recover(
            self._attachment(
                mission_id=mission_id, reservation=reservation, pid=5001),
            self._attachment(
                mission_id=mission_id, reservation=reservation, pid=5002),
        )
        self.assertIn(
            ("reconciliation_required", "exact live supervisor unavailable"),
            {(item.get("action"), item.get("reason"))
             for item in findings if item.get("mission") == mission_id})
        self.assertNotEqual(recovered.show(mission_id)["state"], tr.RUNNING)
        self.assertIsNone(recovered.graph.get(str(reservation["run_id"])))

    def test_ended_launch_without_supervisor_requires_recovery(self) -> None:
        mission_id = self._mission(tr.APPROVED)
        reservation = self._crashed_launch(
            lambda service: service.start_run(mission_id=mission_id))
        recovered, findings = self._recover()
        self.assertIn(
            ("reconciliation_required", "exact live supervisor unavailable"),
            {(item.get("action"), item.get("reason"))
             for item in findings if item.get("mission") == mission_id})
        self.assertNotEqual(recovered.show(mission_id)["state"], tr.RUNNING)
        self.assertIsNone(recovered.graph.get(str(reservation["run_id"])))


    def test_explicit_kick_and_worker_dispatch_converge_on_one_launch(self) -> None:
        mission_id = self._mission(tr.APPROVED)
        self.service = self._launcher()
        peer = self._peer(self.launch_host)

        class BlockingExecutor:
            def __init__(self):
                self.launches = 0
                self.started = threading.Event()
                self.release = threading.Event()
            def launch(inner, **kwargs):
                inner.launches += 1
                inner.started.set()
                inner.release.wait(5)
                return ProcessHandle(
                    str(kwargs["run_node_id"]), 6100,
                    RunPaths(Path(kwargs["run_dir"])),
                )
            def matching_supervisors(inner, **kwargs):
                return []
            def supervisor_alive(inner, handle):
                return True
            def cancel(inner, handle, *, force=False):
                return None

        executor = BlockingExecutor()
        self.service.engines["stub"] = PreparedAdapter()
        peer.engines["stub"] = PreparedAdapter()
        self.service.executor = executor
        peer.executor = executor
        allocation = self._allocation("allocation", self.root)
        manager = mock.Mock()
        manager.allocate.return_value = allocation
        results: dict[str, dict] = {}
        failures: list[BaseException] = []
        def invoke(name, service):
            try:
                results[name] = service.start_run(mission_id=mission_id)
            except BaseException as exc:
                failures.append(exc)
        with mock.patch.object(
                MissionService, "_admission_blocker", return_value=None), \
                mock.patch.object(
                    MissionService, "_worktree_manager", return_value=manager):
            winner = threading.Thread(
                target=invoke, args=("winner", self.service))
            winner.start()
            # release ALWAYS fires so a failed check cannot park the winner.
            try:
                self.assertTrue(executor.started.wait(10))
                # The worker's dispatch finds the kick's launch claim held and
                # leaves the mission to it rather than spawning again.
                observer = threading.Thread(
                    target=invoke, args=("observer", peer))
                observer.start()
                observer.join(load_scaled(10))
                self.assertFalse(observer.is_alive())
            finally:
                executor.release.set()
            winner.join(load_scaled(5))
        self.assertFalse(winner.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(executor.launches, 1)
        self.assertEqual(results["winner"]["state"], tr.RUNNING)
        self.assertEqual(results["observer"]["state"], tr.APPROVED)
        self.assertEqual(self.service.show(mission_id)["state"], tr.RUNNING)
        runs = [
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="executed_as", direction="out")
        ]
        self.assertEqual(len(runs), 1)

    def test_periodic_maintenance_retries_due_rows_after_startup(self) -> None:
        with mock.patch.object(
                self.service, "drive_workflow_effects") as drive, \
                mock.patch.object(self.service, "watchdog"):
            self.service.delivery.drive_github_deferrals(now=100)
        drive.assert_called_once_with()
if __name__ == "__main__":
    unittest.main()
