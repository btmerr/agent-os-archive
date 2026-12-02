"""Retirement checks every Conversation branch without relaxing settlement."""

import unittest

from agentos.errors import ServiceError
from tests.factories import NativeGraphCase
from agentos.storage import ideas
from agentos.storage.blobs import BlobStore
from agentos.storage.jobs import JobStore


class BranchedRetirementTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission_rows = {}
        self.queue = self.make_idea_queue(mission_row=self.mission_rows.get,
                               recovery_check=lambda identity: True)
        self.jobs = JobStore(self.database, BlobStore(self.root / "blobs"))

    def _family(self, *, attach_to_branch=False):
        original = self.queue.queue("delivered work", "/repo", "owner")
        head = self.graph.put_node(
            "Idea", {**original["payload"], "status": "planning"}, {"creator": "test"})
        self.graph.put_edge(head.id, original["id"], "supersedes")
        conversations, missions = [], []
        for index, state in enumerate(("CANCELLED", "MERGED", "CANCELLED")):
            conversation = self.graph.put_node(
                "Conversation", {"status": "done", "revision": index}, {"creator": "test"})
            mission = self.graph.put_node(
                "Mission", {"idea_id": original["id"]}, {"creator": "test"})
            self.graph.put_edge(conversation.id, mission.id, "proposes")
            self.mission_rows[mission.id] = {"state": state}
            if conversations:
                self.graph.put_edge(conversation.id, conversations[0].id, "supersedes")
            conversations.append(conversation)
            missions.append(mission)
        anchor = conversations[1] if attach_to_branch else conversations[0]
        self.graph.put_edge(anchor.id, original["id"], "derived_from")
        return original["id"], head, conversations, missions

    def _job(self, association, identity, status):
        job_id = "job-" + identity
        kind, request = (("reply", {"conversation_id": identity}) if association == "conversation"
                         else ("land", {"binding": {"mission_id": identity}}))
        self.jobs.accept(self.scope, self.project, job_id=job_id, kind=kind, request=request)
        if status == "queued":
            return
        claim = self.jobs.claim(self.scope, self.project, job_id, expected_version=0)
        if status == "done":
            self.jobs.finish(self.scope, self.project, job_id, claim["token"], result={})
        elif status == "error":
            self.jobs.finish(self.scope, self.project, job_id, claim["token"],
                             error_code="planning_failed")

    def _retire(self, idea_id, native):
        if not native:
            return self.queue.retire(idea_id, "already delivered", actor="owner")
        with self.graph.transaction() as tx:
            return ideas.retire_current(tx, idea_id, "already delivered", actor="owner")

    def _assert_refused(self, operation, code):
        before = self.graph.mutation_token()
        with self.assertRaises(ServiceError) as raised:
            operation()
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(self.graph.mutation_token(), before)

    def test_terminal_branches_retire_by_superseding_current_idea_head(self):
        for native in (False, True):
            for attach_to_branch in (False, True):
                with self.subTest(native=native, attach_to_branch=attach_to_branch):
                    idea_id, previous, conversations, _ = self._family(attach_to_branch=attach_to_branch)
                    before = {node.id for node in self.graph.iter_type("Idea")}
                    retired = self._retire(idea_id, native)
                    head, ids = self.queue.resolve_lifecycle(idea_id)
                    self.assertEqual(head.id, retired["id"])
                    self.assertEqual(dict(head.payload), {
                        **previous.payload, "status": "retired", "retirement_reason": "already delivered"})
                    self.assertEqual(head.provenance["creator"], "owner")
                    self.assertEqual(ids, {idea_id, previous.id, head.id})
                    self.assertEqual({node.id for _, node in self.graph.neighbors(
                        head.id, edge_type="supersedes", direction="out")}, {previous.id})
                    self.assertEqual({node.id for node in self.graph.iter_type("Idea")} - before, {head.id})
                    self.assertEqual(self.graph.require(previous.id).digest, previous.digest)
                    self.assertEqual({node.id for node in self.queue._family_conversations(
                        ids, allow_branches=True)}, {node.id for node in conversations})
        self.assertTrue(self.graph.verify_integrity()["healthy"])

    def test_running_mission_on_either_branch_blocks_both_retirement_paths(self):
        for native in (False, True):
            for branch in (1, 2):
                with self.subTest(native=native, branch=branch):
                    idea_id, _, _, missions = self._family()
                    self.mission_rows[missions[branch].id] = {"state": "RUNNING"}
                    self._assert_refused(lambda: self._retire(idea_id, native), "idea.mission_active")

    def test_active_branch_planning_jobs_block_both_retirement_paths(self):
        for native in (False, True):
            for branch in (1, 2):
                for status in ("queued", "running"):
                    with self.subTest(native=native, branch=branch, status=status):
                        idea_id, _, conversations, _ = self._family()
                        self._job("conversation", conversations[branch].id, status)
                        self._assert_refused(lambda: self._retire(idea_id, native), "idea.planning_active")

    def test_branch_mission_planning_job_blocks_retirement(self):
        for native in (False, True):
            with self.subTest(native=native):
                idea_id, _, _, missions = self._family()
                self._job("mission", missions[2].id, "running")
                self._assert_refused(lambda: self._retire(idea_id, native), "idea.planning_active")

    def test_completed_branch_planning_jobs_allow_retirement(self):
        for native in (False, True):
            with self.subTest(native=native):
                idea_id, _, conversations, _ = self._family()
                self._job("conversation", conversations[1].id, "done")
                self._job("conversation", conversations[2].id, "error")
                self.assertEqual(self._retire(idea_id, native)["payload"]["status"], "retired")

    def test_live_transitive_mission_successor_on_branch_blocks_retirement(self):
        for native in (False, True):
            with self.subTest(native=native):
                idea_id, _, _, missions = self._family()
                successor = self.graph.put_node("Mission", {}, {"creator": "test"})
                live = self.graph.put_node("Mission", {}, {"creator": "test"})
                self.graph.put_edge(successor.id, missions[2].id, "supersedes")
                self.graph.put_edge(live.id, successor.id, "supersedes")
                self.mission_rows[successor.id] = {"state": "CANCELLED"}
                self.mission_rows[live.id] = {"state": "RUNNING"}
                self._assert_refused(lambda: self._retire(idea_id, native), "idea.mission_active")

    def test_default_family_walks_and_settlement_still_reject_branches(self):
        idea_id, _, _, missions = self._family()
        _, ids = self.queue.resolve_lifecycle(idea_id)
        for method in (self.queue._family_conversations, self.queue._family_missions,
                       self.queue._family_mission_states, self.queue.has_live_family_mission,
                       self.queue._settlement_active_job):
            with self.subTest(method=method.__name__):
                self._assert_refused(lambda: method(ids), "idea.lifecycle_conflict")
        self._assert_refused(lambda: self.queue.settle_terminal_mission(
            missions[2].id, expected_state="CANCELLED", blocked_reason="cancelled"),
            "idea.lifecycle_conflict")

    def test_retirement_still_rejects_branched_idea_lifecycle(self):
        for native in (False, True):
            with self.subTest(native=native):
                idea_id, previous, _, _ = self._family()
                fork = self.graph.put_node("Idea", dict(previous.payload), {"creator": "test"})
                self.graph.put_edge(fork.id, idea_id, "supersedes")
                self._assert_refused(lambda: self._retire(idea_id, native), "idea.lifecycle_conflict")


if __name__ == "__main__":
    unittest.main()
