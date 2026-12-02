"""Merge memory: shipped work becomes a positive planning signal.

Hermetic counterpart to the merge-memory slice of test_memory.py. That module
imports agentos.runner.process (ProcessHandle/RunPaths), which spawns a real
supervisor and is preflight-banned from this verification lane. Nothing here
needs a live process or a real git repository: merge_finalized close-out and
the planner's memory read are graph-level behavior, driven directly.
"""

import unittest

from agentos.ids import ulid, utc_now
from agentos.oracle.planner import memory_context
from agentos.service import MEMORY_KINDS
from tests.factories import NativeGraphCase


class MergeMemoryFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        (self.root / "repo").mkdir()
        self.repo_root = (self.root / "repo").as_posix()
        self.state_root = self.root / "state"
        self.service = self.make_service(oracle_transports={}, engines={})

    def memories(self):
        return self.graph.nodes_of_type("Memory", limit=1000)

    def merge_memories(self):
        return [node for node in self.memories()
                if node.payload.get("kind") == "merge"]

    def run_for(self, mission_id):
        run_dir = self.state_root / "runs" / mission_id.lower()
        run_dir.mkdir(parents=True, exist_ok=True)
        run = self.graph.put_node(
            "Run",
            {"engine": "stub", "run_dir": run_dir.as_posix(),
             "supervisor_pid": 0, "started_at": utc_now(),
             "allocation": {
                 "run_id": mission_id.lower(),
                 "repository_root": self.repo_root, "base_commit": "abc123",
                 "branch_name": "agentos/x",
                 "worktree_path": (self.root / "wt").as_posix(),
                 "created_at": utc_now(), "status": "allocated"}},
            {"creator": "agentos", "mission": mission_id},
        )
        self.graph.put_edge(mission_id, run.id, "executed_as")
        self.advance(mission_id, ("APPROVED", "approve"),
                     ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"),
                     run_id=run.id)
        return run

    def merged_mission(
        self, *, goal="ship the merge memory kind",
        writable_paths=("agentos/service.py", "tests/test_merge_memory.py"),
        sha="f" * 40, url="https://example.test/pr/7", pr_number=7,
        idea=None, with_receipt=True,
    ):
        payload = {
            "goal": goal, "outcome": "it exists", "engine": "stub",
            "repository": {
                "root": self.repo_root, "base_branch": "main",
                "base_commit": "abc123", "slug": "btmerr/x"},
            "writable_paths": list(writable_paths),
            "verification_commands": [],
        }
        if idea is not None:
            payload["idea_id"] = idea.id
        mission = self.mission(ulid(), goal=goal, payload=payload)
        run = self.run_for(mission.id)
        pr = self.graph.put_node(
            "PullRequest",
            {"number": pr_number, "url": url, "repository": "btmerr/x",
             "head_commit": "d" * 40, "head_branch": "agentos/x",
             "is_draft": False},
            {"creator": "agentos", "mission": mission.id},
        )
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        if with_receipt:
            receipt = self.graph.put_node(
                "Receipt",
                {"effect": "merge", "run": run.id, "sha": sha, "url": url},
                {"creator": "agentos"},
            )
            self.graph.put_edge(receipt.id, pr.id, "receipt_of")
        return mission, run


class MergeMemoryKindTest(MergeMemoryFixture):
    def test_merge_is_a_recognized_memory_kind(self):
        self.assertIn("merge", MEMORY_KINDS)


class MergeCloseOutRecordsMemoryTest(MergeMemoryFixture):
    def test_close_out_records_one_memory_with_goal_pr_and_surfaces(self):
        mission, _run = self.merged_mission(
            goal="ship the merge memory kind",
            writable_paths=("agentos/service.py", "tests/test_merge_memory.py"),
            sha="f" * 40, url="https://example.test/pr/7", pr_number=7,
            with_receipt=True,
        )

        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "f" * 40,
                    "url": "https://example.test/pr/7"},
        )

        merges = self.merge_memories()
        self.assertEqual(len(merges), 1)
        memory = merges[0]
        statement = memory.payload["statement"]
        detail = memory.payload["detail"]
        self.assertIn("ship the merge memory kind", statement)
        self.assertIn("PR #7", statement)
        self.assertIn("agentos/service.py", statement)
        self.assertIn("tests/test_merge_memory.py", statement)
        self.assertIn("surfaces=", detail)
        self.assertIn("agentos/service.py", detail)
        self.assertEqual(memory.payload["scope"]["repo_root"], self.repo_root)
        self.assertEqual(memory.payload["source"]["node_id"], mission.id)
        self.assertEqual(memory.payload["source"]["mission_id"], mission.id)
        self.assertLessEqual(len(statement), 400)
        self.assertIn("merge", memory.payload["tags"])
        # no diffs: nothing here resembles a raw patch/hunk marker
        self.assertNotIn("@@", detail)
        self.assertNotIn("@@", statement)

    def test_many_surfaces_stay_compact(self):
        paths = [f"src/module_{i}.py" for i in range(9)]
        mission, _run = self.merged_mission(
            goal="touch many files", writable_paths=paths,
            sha="e" * 40, url="https://example.test/pr/21", pr_number=21,
        )

        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "e" * 40},
        )

        memory = self.merge_memories()[0]
        self.assertIn("(+4 more)", memory.payload["statement"])
        self.assertLessEqual(len(memory.payload["statement"]), 400)


class MergeCloseOutIdempotencyTest(MergeMemoryFixture):
    def test_re_observation_is_idempotent(self):
        mission, _run = self.merged_mission(
            goal="idempotent merge memory",
            sha="b" * 40, url="https://example.test/pr/3", pr_number=3,
        )

        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "b" * 40},
        )
        self.assertEqual(len(self.merge_memories()), 1)

        # a direct re-drive of the writer over the same source (mirrors an
        # effect re-delivery) must still be a silent no-op
        second = self.service._record_merge_memory(
            mission.id, {"sha": "b" * 40, "url": "https://example.test/pr/3"})
        self.assertEqual(len(self.merge_memories()), 1)
        self.assertIsNotNone(second)

    def test_prior_failure_memory_does_not_suppress_merge_memory(self):
        mission, _run = self.merged_mission(
            goal="fail then ship",
            sha="c" * 40, url="https://example.test/pr/11", pr_number=11,
        )
        self.service._record_failure_memory(
            mission.id, "FAILED", "the suite went red")
        self.assertEqual(
            len([n for n in self.memories()
                 if n.payload.get("kind") == "failure"]), 1)

        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "c" * 40},
        )

        kinds = sorted(n.payload["kind"] for n in self.memories()
                       if n.payload["source"]["node_id"] == mission.id)
        self.assertEqual(kinds, ["failure", "merge"])


class MergeMemoryRecordingErrorTest(MergeMemoryFixture):
    def test_recording_error_leaves_a_degraded_note_and_a_green_close_out(self):
        mission, _run = self.merged_mission(
            goal="close out even when memory is down",
            sha="a" * 40, url="https://example.test/pr/9", pr_number=9,
        )

        def boom(*args, **kwargs):
            raise RuntimeError("memory backend down")

        self.service._record_merge_memory = boom
        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "a" * 40},
        )

        # green close-out: state landed, no exception escaped _observe
        self.assertEqual(self.service.show(mission.id)["state"], "MERGED")
        self.assertEqual(self.merge_memories(), [])
        # degraded note: a durable failure receipt records the swallowed error
        failure_receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=1000)
            if node.payload.get("effect") == "workflow_effect_failure"
            and node.payload.get("mission") == mission.id
            and node.payload.get("intent") == "merge_memory"
        ]
        self.assertEqual(len(failure_receipts), 1)
        self.assertEqual(failure_receipts[0].payload.get("error"),
                         "RuntimeError")


class PlannerMemoryReadIncludesMergeKindTest(MergeMemoryFixture):
    def test_planner_memory_read_includes_merge_kind(self):
        mission, _run = self.merged_mission(
            goal="ship the merge memory kind",
            sha="f" * 40, url="https://example.test/pr/7", pr_number=7,
        )
        self.service._observe(
            mission.id, "MERGED", trigger="merge_finalized",
            detail={"close_out": "merged", "sha": "f" * 40},
        )

        block = memory_context(
            self.graph, {"root": self.repo_root, "base_branch": "main",
                         "base_commit": "abc123", "slug": None})

        self.assertIn("[merge]", block)
        self.assertIn("ship the merge memory kind", block)


if __name__ == "__main__":
    unittest.main()
