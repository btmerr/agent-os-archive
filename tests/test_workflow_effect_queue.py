"""Hermetic characterization of the workflow-effect queue's contract.

No runner.process, no subprocess: every effect here is the committed outbox
row of a fixture transition applied directly through the workflow store, so
nothing drives it until a test does, and it is driven through
MissionService's stable claim/renew/execute/complete/release/drive method
names on the native PostgreSQL queue.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock

from agentos import service as service_mod
from agentos.service import MissionService, ServiceError, WorkflowEffectQueue
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import NativeGraphCase, make_service
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


#: Fixture paths from a created (SPEC_READY) mission to a transition whose
#: committed effects are exactly the named intents. The path's last step
#: leaves the mission ineligible for dispatch, so a real dispatch effect
#: starts nothing, as the SQLite fixture's bare Mission node did.
_PATHS = {
    (service_mod.EFFECT_DISPATCH_QUEUED,): (
        ("APPROVED", "approve"), ("RUNNING", "launch"), ("APPROVED", "retry_run"),
        ("RUNNING", "launch")),
    (service_mod.EFFECT_DISPATCH_QUEUED, service_mod.EFFECT_COOCCURRENCE_REBUILD): (
        ("APPROVED", "approve"), ("RUNNING", "launch"), ("WAITING", "amendment_requested")),
}


class WorkflowEffectQueueTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()

    def _peer(self) -> MissionService:
        """A second owner: its own native Database connection to the same project."""
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        graph = ProjectGraph(database, self.scope, self.project)
        persistence = PostgresServicePersistence(
            graph,
            blobs=BlobStore(self.root / "blobs"),
            host=self.identities.host(self.scope.workspace, "peer process"),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(graph, self.root / "state", persistence=persistence)

    def _install_effect(
        self, *, effects: tuple[str, ...] = (service_mod.EFFECT_DISPATCH_QUEUED,),
    ):
        serial = len(self.graph.nodes_of_type("Mission", limit=1000))
        mission = self.mission(f"queue-{serial}", goal="queue characterization fixture", payload={
            "engine": "stub",
            "repository": {
                "root": "/proof/repo", "slug": "proof/repo",
                "base_branch": "main", "base_commit": "a" * 40,
            },
            "writable_paths": ["agentos/service.py"],
        })
        transitions = [self.transition_event_row(mission.id, state, trigger)
                       for state, trigger in _PATHS[effects]]
        event = next(event for event in (
            self.graph.require(transition["event_id"]) for transition in reversed(transitions))
            if event.payload["effects"])
        # Native: agentos/workflow.py effect_intents derives a committed
        # transition's effects from its states, so the fixture path is checked
        # to commit exactly the requested intents.
        self.assertEqual(tuple(event.payload["effects"]), effects)
        rows = self._outbox_rows(event.id)
        return event, rows[0]["effect_id"]

    def _outbox_rows(self, event_id: str) -> list[dict]:
        with self.database.read_snapshot(self.scope) as conn:
            rows = conn.execute(
                "SELECT e.*,convert_from(j.body,'UTF8')::jsonb #>> '{payload,event_id}' AS event_id"
                " FROM agentos.effects e JOIN agentos.journal j ON j.workspace_id=e.workspace_id"
                " AND j.position=e.source_position"
                " WHERE e.workspace_id=%s AND e.project_id=%s ORDER BY e.ordinal",
                (self.scope.workspace, self.project)).fetchall()
        return [{**row, "effect_id": str(row["id"])} for row in rows if row["event_id"] == event_id]

    def _outbox_row(self, effect_id: str) -> dict:
        with self.database.read_snapshot(self.scope) as conn:
            return dict(conn.execute(
                "SELECT * FROM agentos.effects WHERE workspace_id=%s AND id=%s",
                (self.scope.workspace, effect_id)).fetchone())

    def _assert_claim_released(self, claimed: dict) -> None:
        """The claim no longer holds the row: its holder cannot renew it."""
        # Native: agentos/storage/effects.py EffectStore.renew refuses a settled claim;
        # agentos/storage/effect_queue.py PostgresEffectQueue.renew wraps it as workflow_effect.claim_lost.
        with self.assertRaises(ServiceError) as caught:
            self.service._renew_workflow_effect(claimed, now=0.0)
        # Native: agentos/storage/effects.py EffectStore._settle leaves the
        # settled row's claim_token and lease_until set; EffectStore.renew
        # refuses it because its state is no longer 'claimed'.
        self.assertEqual(caught.exception.code, "workflow_effect.claim_lost")

    # -- claim/renew/execute/complete lifecycle -----------------------------

    def test_a_start_and_a_dispatch_effect_take_the_locks_in_one_order(self) -> None:
        # 2026-10-31: the Driver's dispatch held the admission lock and waited
        # for the drive lock while a pipeline thread's dispatch effect held the
        # drive lock and waited for the admission lock, for an hour.
        import threading
        from types import SimpleNamespace
        service = MissionService.__new__(MissionService)
        drive = threading.RLock()
        service._workflow_effect_queue = SimpleNamespace(_drive_lock=drive)
        inside, go = threading.Event(), threading.Event()
        started = []

        def admitted(*, mission_id):
            if mission_id == "driver":
                inside.set()
                go.wait(5)
            with drive:  # the start's own transition drives effects
                started.append(mission_id)
            return {"mission_id": mission_id, "state": "RUNNING"}

        service._start_run_admitted = admitted

        def effect():  # a driven dispatch effect starts a run
            go.set()
            with drive:
                service.start_run(mission_id="effect")

        driver = threading.Thread(target=service.start_run, kwargs={"mission_id": "driver"}, daemon=True)
        driver.start()
        self.assertTrue(inside.wait(5))
        pipeline = threading.Thread(target=effect, daemon=True)
        pipeline.start()
        driver.join(10)
        pipeline.join(10)
        self.assertFalse(driver.is_alive() or pipeline.is_alive(), "start_run and the effect drive deadlocked")
        self.assertEqual(sorted(started), ["driver", "effect"])

    def test_claim_marks_row_with_owner_and_claim_version(self) -> None:
        _, effect_id = self._install_effect()
        before = datetime.now(timezone.utc)
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        after = datetime.now(timezone.utc)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["effect_id"], effect_id)
        # Native: agentos/storage/effect_queue.py PostgresEffectQueue.claim
        # reports the claim's fencing token as claim_owner, not the service's
        # owner name.
        self.assertEqual(claimed["claim_owner"], str(claimed["claim_token"]))
        self.assertEqual(claimed["claim_version"], 1)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore.claim records the
        # holder on the row as claim_token; there is no claim_owner column.
        self.assertEqual(str(row["claim_token"]), claimed["claim_owner"])
        lease = timedelta(seconds=WorkflowEffectQueue._WORKFLOW_EFFECT_LEASE_SECONDS)
        slack = timedelta(seconds=1)
        # Native: agentos/storage/effects.py EffectStore.claim sets
        # lease_until from the server's clock_timestamp(), and
        # agentos/storage/effect_queue.py PostgresEffectQueue.claim ignores now.
        self.assertGreaterEqual(row["lease_until"], before + lease - slack)
        # Native: agentos/storage/effects.py EffectStore.claim sets
        # lease_until from the server's clock_timestamp().
        self.assertLessEqual(row["lease_until"], after + lease + slack)

    def test_renew_extends_lease_and_claim_lost_after_stolen_claim(self) -> None:
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        initial = claimed["lease_until"]
        self.service._renew_workflow_effect(claimed, now=150.0)
        # Native: agentos/storage/effects.py EffectStore.renew extends the
        # lease from the server's clock_timestamp(), and
        # agentos/storage/effect_queue.py PostgresEffectQueue.renew ignores now.
        self.assertGreater(claimed["lease_until"], initial)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore.renew returns the
        # server-set lease_until it wrote to the row.
        self.assertEqual(row["lease_until"], claimed["lease_until"])
        # Stealing the claim underneath the held row makes any further renew
        # on the stale copy a claim_lost error.
        self.admin.execute(
            "UPDATE agentos.effects SET claim_token=gen_random_uuid()"
            " WHERE workspace_id=%s AND id=%s", (self.scope.workspace, effect_id))
        with self.assertRaises(ServiceError) as caught:
            self.service._renew_workflow_effect(claimed, now=200.0)
        self.assertEqual(caught.exception.code, "workflow_effect.claim_lost")
        # The queue raises exactly the error_type MissionService injected at
        # construction (ServiceError), not some hardcoded exception of its own.
        self.assertIs(type(caught.exception), ServiceError)

    def test_execute_validates_intent_then_dispatches_via_injected_callback(
        self,
    ) -> None:
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        with mock.patch.object(
                self.service, "dispatch_queued",
                return_value=["mission-a"]) as dispatch:
            result = self.service._execute_workflow_effect(
                claimed, now=100.0)
        dispatch.assert_called_once_with()
        self.assertEqual(
            result, {"started_count": 1, "started": ["mission-a"]})

    def test_execute_rejects_a_row_whose_intent_no_longer_matches_the_event(
        self,
    ) -> None:
        event, effect_id = self._install_effect(
            effects=(service_mod.EFFECT_DISPATCH_QUEUED,
                     service_mod.EFFECT_COOCCURRENCE_REBUILD))
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        # Mutate the recorded intent under the row so it disagrees with the
        # committed event's effects list at this ordinal.
        claimed["effect"] = service_mod.EFFECT_MERGE_MEMORY
        with self.assertRaises(ServiceError) as caught:
            self.service._execute_workflow_effect(claimed, now=100.0)
        self.assertEqual(caught.exception.code, "workflow_effect.intent_mismatch")

    def test_complete_writes_delivery_receipt_and_clears_claim(self) -> None:
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        result = self.service._execute_workflow_effect(claimed, now=100.0)
        receipt = self.service._complete_workflow_effect(claimed, result)
        self.assertEqual(
            receipt.payload["effect"], WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY)
        self.assertEqual(receipt.payload["effect_id"], effect_id)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore._settle records
        # delivery as the row's state; there is no delivered_at column.
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["receipt_id"], receipt.id)
        # Native: agentos/storage/effects.py EffectStore._settle keeps
        # claim_token and lease_until on the settled row, so the release is
        # observed as the stale claim no longer renewing.
        self._assert_claim_released(claimed)

    def test_complete_is_not_reapplied_against_a_stale_claim(self) -> None:
        """Idempotent completion: a second completion attempt against the
        same (now-delivered) claim raises rather than minting a duplicate
        delivery receipt."""
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        result = self.service._execute_workflow_effect(claimed, now=100.0)
        self.service._complete_workflow_effect(claimed, result)
        # Native: agentos/storage/effect_queue.py PostgresEffectQueue.complete
        # passes on EffectStore._settle StorageError unwrapped.
        with self.assertRaises(StorageError) as caught:
            self.service._complete_workflow_effect(claimed, result)
        # Native: agentos/storage/effect_queue.py PostgresEffectQueue.complete
        # passes on EffectStore._settle StorageError unwrapped.
        self.assertEqual(str(caught.exception), "storage.effect_lease_lost")
        receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY
            and node.payload.get("effect_id") == effect_id
        ]
        self.assertEqual(len(receipts), 1)

    def test_release_writes_failure_receipt_and_clears_claim(self) -> None:
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        receipt = self.service._release_workflow_effect(
            claimed, RuntimeError("boom"), now=100.0)
        self.assertIsNotNone(receipt)
        self.assertEqual(
            receipt.payload["effect"], WorkflowEffectQueue.WORKFLOW_EFFECT_FAILURE)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore._settle records the
        # failure time on the failure receipt; there is no failed_at column.
        self.assertIsNotNone(receipt.payload["failed_at"])
        # Native: agentos/storage/effects.py EffectStore._settle stores the
        # failure receipt in receipt_id; there is no failure_receipt_id column.
        self.assertEqual(row["receipt_id"], receipt.id)
        # Native: agentos/storage/effects.py EffectStore._settle keeps
        # claim_token and lease_until on the settled row, so the release is
        # observed as the stale claim no longer renewing.
        self._assert_claim_released(claimed)
        # Native: agentos/storage/effects.py EffectStore.interrupted settles a
        # released effect as ambiguous, never delivered; there is no
        # delivered_at column.
        self.assertEqual(row["state"], "ambiguous")

    def test_release_against_a_stale_claim_is_a_silent_no_op(self) -> None:
        _, effect_id = self._install_effect()
        claimed = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        result = self.service._execute_workflow_effect(claimed, now=100.0)
        self.service._complete_workflow_effect(claimed, result)
        receipt = self.service._release_workflow_effect(
            claimed, RuntimeError("too late"), now=200.0)
        self.assertIsNone(receipt)

    # -- lease expiry ---------------------------------------------------------

    def test_lease_expiry_makes_the_claim_ambiguous_and_unclaimable(self) -> None:
        """A native expired claim is never handed to another owner.

        The SQLite queue let a different owner reclaim the effect once the
        lease ran out. A native claim's holder may already have run the
        effect's callback before its lease expired, so delivery is uncertain:
        claim() marks the row ambiguous instead, no owner can claim it again,
        and only reconciliation can settle it.
        """
        _, effect_id = self._install_effect()
        other = self._peer()
        first = self.service._claim_workflow_effect(
            transition_event_id=None, now=0.0)
        self.assertIsNotNone(first)
        # Still within the lease window: the other owner cannot claim.
        self.assertIsNone(other._claim_workflow_effect(
            transition_event_id=None,
            now=WorkflowEffectQueue._WORKFLOW_EFFECT_LEASE_SECONDS - 1))
        # The server clock sets the lease and ignores now, so the lease runs
        # out by backdating it on the server.
        with self.database.transaction(self.scope) as conn:
            conn.execute(
                "UPDATE agentos.effects SET lease_until=clock_timestamp()-interval '1 second'"
                " WHERE workspace_id=%s AND id=%s", (self.scope.workspace, effect_id))
        # Native: agentos/storage/effects.py EffectStore.claim marks an
        # expired claim ambiguous and never hands it to a second owner.
        self.assertIsNone(other._claim_workflow_effect(
            transition_event_id=None,
            now=WorkflowEffectQueue._WORKFLOW_EFFECT_LEASE_SECONDS + 1))
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore.claim marks an
        # expired claim ambiguous instead of re-claiming it.
        self.assertEqual(row["state"], "ambiguous")
        # Native: agentos/storage/effects.py EffectStore.claim advances the
        # expired row's version once, for the ambiguous settlement.
        self.assertEqual(row["version"], first["claim_version"] + 1)
        with self.database.read_snapshot(self.scope) as conn:
            events = conn.execute(
                "SELECT kind,version FROM agentos.journal WHERE workspace_id=%s AND stream=%s"
                " ORDER BY position", (self.scope.workspace, f"effect:{effect_id}")).fetchall()
        # Native: agentos/storage/effects.py EffectStore.claim journals
        # effect.ambiguous for the expired claim.
        self.assertIn(("effect.ambiguous", row["version"]),
                      [(event["kind"], event["version"]) for event in events])
        # Native: agentos/storage/effects.py EffectStore.renew refuses an expired or settled claim;
        # agentos/storage/effect_queue.py PostgresEffectQueue.renew wraps it as workflow_effect.claim_lost.
        with self.assertRaises(ServiceError) as caught:
            self.service._renew_workflow_effect(
                first, now=WorkflowEffectQueue._WORKFLOW_EFFECT_LEASE_SECONDS + 1)
        # Native: agentos/storage/effects.py EffectStore.renew never
        # resurrects an expired claim, even for its former owner.
        self.assertEqual(caught.exception.code, "workflow_effect.claim_lost")

    # -- execution-callback error handling -----------------------------------

    def test_execution_callback_error_is_dead_lettered_by_drive(self) -> None:
        _, effect_id = self._install_effect()
        with mock.patch.object(
                self.service, "dispatch_queued",
                side_effect=RuntimeError("callback exploded")):
            outcomes = self.service.drive_workflow_effects(now=100.0)
        self.assertEqual(len(outcomes), 1)
        self.assertFalse(outcomes[0]["delivered"])
        self.assertTrue(outcomes[0]["dead_lettered"])
        self.assertEqual(outcomes[0]["effect_id"], effect_id)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore.interrupted settles a
        # dead-lettered effect as ambiguous, which is neither delivered nor
        # claimed; there are no failed_at, delivered_at or claim_owner columns.
        self.assertEqual(row["state"], "ambiguous")
        failure_receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == WorkflowEffectQueue.WORKFLOW_EFFECT_FAILURE
        ]
        self.assertEqual(len(failure_receipts), 1)

    def test_drive_delivers_a_fixture_effect_end_to_end(self) -> None:
        _, effect_id = self._install_effect()
        with mock.patch.object(
                self.service, "dispatch_queued", return_value=[]):
            outcomes = self.service.drive_workflow_effects(now=100.0)
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0]["delivered"])
        self.assertEqual(outcomes[0]["effect_id"], effect_id)
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore._settle records
        # delivery as the row's state, which is no longer claimed; there are
        # no delivered_at or claim_owner columns.
        self.assertEqual(row["state"], "delivered")
        # A second pass finds nothing left to claim.
        self.assertEqual(self.service.drive_workflow_effects(now=101.0), [])

    # -- concurrent-claim exclusion (two queue instances, one effect) -------

    def test_concurrent_claim_excludes_the_second_owner(self) -> None:
        _, effect_id = self._install_effect()
        other = self._peer()
        first = self.service._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        second = other._claim_workflow_effect(
            transition_event_id=None, now=100.0)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertNotEqual(
            self.service._workflow_effect_owner,
            other._workflow_effect_owner,
        )
        row = self._outbox_row(effect_id)
        # Native: agentos/storage/effects.py EffectStore.claim records the
        # holder on the row as claim_token, which
        # agentos/storage/effect_queue.py PostgresEffectQueue.claim reports as
        # claim_owner.
        self.assertEqual(str(row["claim_token"]), first["claim_owner"])


if __name__ == "__main__":
    unittest.main()
