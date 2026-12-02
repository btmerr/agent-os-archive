"""Hermetic proof that mechanical-redelivery observations stop flooding.

Pure observation-path fixtures against a graph: no nested verification
spawns, no runner.process, no deliver/worktree subprocess seams. Both
scenarios exercised here (``attempts_exhausted`` and a persistent
``resolve_merge_inputs`` failure) return from ``_mechanical_redelivery``
before it ever touches a worktree, so a bare stub remote and manually
seeded graph nodes are enough.
"""

from __future__ import annotations

import threading
import unittest

from agentos.access_broker import AccessBroker
from agentos.runner.deliver import PullRequestRecord
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase


class FailingResolve(Exception):
    code = "fixture.merge_inputs_unavailable"


class ExhaustedRemote:
    """Resolves inputs; the graph is pre-seeded past the attempt cap so
    ``_mechanical_redelivery`` never reaches worktree/manager code."""

    def __init__(self, base: str) -> None:
        self.base = base

    def resolve_merge_inputs(self, record):
        return {"base": self.base, "head": record.head_commit}


class AlwaysFailingRemote:
    """Every resolve attempt fails the same way — the blocked-observation
    path, also entirely before any worktree touch."""

    def resolve_merge_inputs(self, record):
        raise FailingResolve("merge inputs unavailable")


class RedeliveryIdempotencyTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission = NativeCase.mission(
            self, "mission-redelivery-idempotency",
            goal="redelivery idempotency fixture")
        self.run = self.graph.put_node(
            "Run", {"mission": self.mission.id},
            {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.advance(self.mission.id, ("APPROVED", "approve"),
                     ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"),
                     run_id=self.run.id)
        self.pr = self.graph.put_node(
            "PullRequest",
            {"number": 9, "url": "https://example.test/pr/9",
             "repository": "t/t", "head_commit": "a" * 40,
             "head_branch": "agentos/x", "is_draft": True},
            {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.run.id, self.pr.id, "delivered_as")
        self.record = PullRequestRecord(
            number=9, url="https://example.test/pr/9", repository="t/t",
            base_branch="main", head_branch="agentos/x",
            head_commit="a" * 40, is_draft=True)

    def _service(self) -> MissionService:
        service = self.make_service()
        self.assertIsInstance(service.access_broker, AccessBroker)
        self.assertIs(service.access_broker.graph, self.graph)
        return service

    def _exhausted_receipts(self, service, base):
        return [
            n for n in service.graph.nodes_of_type("Receipt", limit=1000)
            if n.payload.get("effect") == "mechanical_redelivery"
            and n.payload.get("run") == self.run.id
            and n.payload.get("reviewed_head") == self.record.head_commit
            and n.payload.get("new_base") == base
        ]

    def _seed_exhausted(self, service, base):
        """Two prior terminal receipts trip the attempt cap immediately,
        so every call below goes straight to the exhausted branch."""
        if len(self._exhausted_receipts(service, base)) >= 2:
            return
        for attempt in (1, 2):
            service.graph.put_node(
                "Receipt", {
                    "effect": "mechanical_redelivery", "run": self.run.id,
                    "attempt": attempt, "reviewed_head": self.record.head_commit,
                    "new_base": base,
                }, {"creator": "test"})

    def _exhausted_events(self, service):
        return [
            n for n in service.graph.nodes_of_type("Event", limit=1000)
            if n.payload.get("kind") == "mechanical_redelivery.exhausted"]

    def _blocked_receipts(self, service):
        return [
            n for n in service.graph.nodes_of_type("Receipt", limit=1000)
            if n.payload.get("effect") == "prospective_merge_gate"
            and n.payload.get("run") == self.run.id]

    def test_exhausted_observation_is_idempotent_then_reacts_to_change(self):
        service = self._service()
        remote = ExhaustedRemote(base="b" * 40)
        self._seed_exhausted(service, remote.base)
        trigger = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN"}

        for _ in range(300):
            result = service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=trigger, automatic=True)
            self.assertEqual(result["reason"], "attempts_exhausted")

        events = self._exhausted_events(service)
        self.assertEqual(len(events), 1)
        decisions = [d for d in service.open_decisions()
                     if d.get("kind") == "auto_merge_blocked"]
        self.assertEqual(len(decisions), 1)

        # A base movement is a materially different tuple: seed its own
        # attempt cap and expect exactly one more observation.
        remote.base = "c" * 40
        self._seed_exhausted(service, remote.base)
        for _ in range(50):
            service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=trigger, automatic=True)
        events = self._exhausted_events(service)
        self.assertEqual(len(events), 2)
        self.assertEqual(
            {e.payload["new_base"] for e in events}, {"b" * 40, "c" * 40})

        # Same base, but the live PR mergeable/state changed underneath —
        # also a material change, also exactly one more observation.
        changed_trigger = {"mergeable": "CONFLICTING",
                           "merge_state_status": "DIRTY"}
        for _ in range(50):
            service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)
        events = self._exhausted_events(service)
        self.assertEqual(len(events), 3)

        # Restart: a fresh service instance over the same durable graph
        # must not re-observe the unchanged tuple.
        restarted = self._service()
        for _ in range(50):
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)
        self.assertEqual(len(self._exhausted_events(restarted)), 3)

        # Two concurrent observers of the identical, unchanged tuple must
        # still record once between them.
        barrier = threading.Barrier(2)

        def observe():
            barrier.wait(timeout=5)
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)

        threads = [threading.Thread(target=observe) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(self._exhausted_events(restarted)), 3)

    def test_blocked_observation_is_idempotent_then_reacts_to_change(self):
        service = self._service()
        remote = AlwaysFailingRemote()
        trigger = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN"}

        for _ in range(300):
            result = service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=trigger, automatic=True)
            self.assertEqual(
                result["reason"], "fixture.merge_inputs_unavailable")

        receipts = self._blocked_receipts(service)
        self.assertEqual(len(receipts), 1)
        decisions = [d for d in service.open_decisions()
                     if d.get("kind") == "auto_merge_blocked"]
        self.assertEqual(len(decisions), 1)

        # The live PR mergeable/state changed underneath the still-failing
        # resolve call: a material change, exactly one more observation.
        changed_trigger = {"mergeable": "CONFLICTING",
                           "merge_state_status": "DIRTY"}
        for _ in range(50):
            service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)
        self.assertEqual(len(self._blocked_receipts(service)), 2)

        # Restart: unchanged tuple, no new receipt.
        restarted = self._service()
        for _ in range(50):
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)
        self.assertEqual(len(self._blocked_receipts(restarted)), 2)

        # Two concurrent observers of the identical, unchanged tuple must
        # still record once between them.
        barrier = threading.Barrier(2)

        def observe():
            barrier.wait(timeout=5)
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, self.record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=True)

        threads = [threading.Thread(target=observe) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(self._blocked_receipts(restarted)), 2)


if __name__ == "__main__":
    unittest.main()
