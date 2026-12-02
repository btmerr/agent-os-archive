"""Product timeline contract, derived from the frozen September 5 trial.

The trial copies stay frozen; this suite reports from native project data
and verifies that reporting leaves its nodes and edges unchanged.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "mission_timeline.py"
PROV = {"creator": "timeline-acceptance"}


def at(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"2026-09-01T00:{minutes:02d}:{seconds:02d}.000Z"


class MissionTimelineAcceptance(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.configure_native_state(self.root / "state")
        self.db = self.state_root / "graph.sqlite3"
        self.version = 0
        self.state = "SPEC_READY"
        self.conversation = self.node("Conversation", 0, {"engine": "codex", "turns": []})
        self.mission = self.node("Mission", 10, {
            "goal": "Fixture mission",
            "engine": "codex", "repository": {},
        }, provenance={**PROV, "conversation": self.conversation.id})
        self.graph.put_edge(self.conversation.id, self.mission.id, "proposes")

    def node(self, kind, second, payload, *, provenance=None):
        # Preserve real hashing/edge semantics; do not rewrite database rows.
        with patch("agentos.graph.utc_now", return_value=at(second)), patch(
                "agentos.storage.graph.utc_now", return_value=at(second)):
            return self.graph.put_node(kind, payload, provenance or PROV)

    def event(self, owner, second, kind, **payload):
        result = self.node("Event", second, {"kind": kind, "at": at(second), **payload})
        self.graph.put_edge(owner.id, result.id, "produced")
        return result

    def transition(self, second, state, trigger, *, run=None, blocked=None):
        prior = self.state
        self.version += 1
        self.state = state
        return self.event(self.mission, second, "workflow.transition",
                          mission=self.mission.id, prior_state=prior, state=state,
                          prior_version=self.version - 1, version=self.version,
                          trigger=trigger, actor="agentos", input_kind="observation",
                          run_id=run.id if run else None, blocked=blocked,
                          effects=[], detail={})

    def execution(self, start, finish=None, status="succeeded", *, emit_start=True):
        run = self.node("Run", start, {"engine": "codex", "execution_host": "local"})
        self.graph.put_edge(self.mission.id, run.id, "executed_as")
        if emit_start:
            self.event(run, start, "run.started", engine="codex", host="local")
        if finish is not None:
            self.event(run, finish, "run.finished", status=status,
                       exit_code=0 if status == "succeeded" else 1)
        return run

    def snapshot(self):
        """Read all project nodes and edges in one native snapshot."""
        with self.database.read_snapshot(self.scope) as connection:
            return tuple(connection.execute(
                f"SELECT * FROM {table} WHERE workspace_id=%s AND project_id=%s ORDER BY id",
                (self.scope.workspace, self.project),
            ).fetchall() for table in ("graph_nodes", "graph_edges"))

    def invoke(self, now=230, mission_id=None, db=None):
        self.assertTrue(CLI.is_file(), "candidate CLI is absent")
        before = self.snapshot()
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, str(CLI), mission_id or self.mission.id,
             "--graph", str(db or self.db), "--json", "--now", at(now)],
            cwd=ROOT, env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(self.snapshot(), before, "CLI mutated native project nodes or edges")
        return result

    def report(self, now=230):
        result = self.invoke(now)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema"], "mission-timeline.v1")
        self.assertEqual(report["mission_id"], self.mission.id)
        self.assertEqual(report["as_of"], at(now))
        for interval in report["intervals"]:
            self.assertIn(interval["status"], {"closed", "open", "unknown"})
            self.assertIsInstance(interval["source_ids"], list)
            if interval["phase"] != "unknown":
                self.assertTrue(interval["source_ids"], "Observed phases need source IDs")
        return report

    def phases(self, report, phase):
        return [item for item in report["intervals"] if item["phase"] == phase]

    def test_complete_retry_overlap_and_unattributed_gaps(self):
        self.transition(20, "APPROVED", "approve")
        queued = self.transition(30, "APPROVED", "admission",
                                 blocked="queued: engine codex at capacity (1)")
        first = self.execution(50, 80, "provider_failed")
        self.transition(50, "RUNNING", "launch", run=first)
        self.transition(80, "FAILED", "provider_failed")
        self.transition(90, "APPROVED", "retry_run")
        second = self.execution(100, 160)
        self.transition(100, "RUNNING", "launch", run=second)
        third = self.execution(110, 150)
        verify = self.transition(160, "VERIFYING", "verify_begin")
        reviewing = self.transition(180, "REVIEWING", "review_begin")
        review = self.node("Review", 210, {"outcome": "approved", "head_commit": "fixture-head"})
        self.graph.put_edge(second.id, review.id, "reviewed_by")
        self.event(second, 220, "delivery.draft_pr", url="https://example.invalid/pull/1")
        self.transition(220, "DRAFT_READY", "delivered")
        self.transition(230, "MERGED", "merge_finalized")
        # A foreign run and an unlinked lookalike must never leak into the report.
        foreign = self.node("Run", 1, {"engine": "codex"})
        self.event(foreign, 1, "run.started")
        self.event(foreign, 229, "run.finished", status="succeeded")
        self.node("Event", 2, {"kind": "run.started", "at": at(2)})

        report = self.report()
        self.assertEqual(report["state"], "MERGED")
        self.assertEqual(report["wall_elapsed_seconds"], 230)
        self.assertEqual(report["summary"], {
            "active_union_seconds": 150, "active_sum_seconds": 190,
            "planning_seconds": 10, "capacity_wait_seconds": 20,
            "unknown_seconds": 10, "retry_count": 1, "recorded_wait_union_seconds": 60,
        })
        execution = self.phases(report, "execution")
        self.assertEqual({item["run_id"] for item in execution}, {first.id, second.id, third.id})
        self.assertEqual(sorted(item["duration_seconds"] for item in execution), [30, 40, 60])
        waiting = self.phases(report, "capacity_wait")
        self.assertEqual([(i["start_at"], i["end_at"]) for i in waiting], [(at(30), at(50))])
        self.assertIn(queued.id, waiting[0]["source_ids"])
        for phase, duration, source in (("verification", 20, verify),
                                        ("review", 30, reviewing), ("delivery", 10, review)):
            intervals = self.phases(report, phase)
            self.assertEqual(len(intervals), 1)
            self.assertEqual(intervals[0]["duration_seconds"], duration)
            self.assertIn(source.id, intervals[0]["source_ids"])
        self.assertEqual(sorted(i["duration_seconds"] for i in self.phases(report, "unknown")),
                         [10])
        self.assertEqual(sum(i["duration_seconds"] for i in self.phases(report, "dispatch_wait")), 40)
        self.assertEqual(self.phases(report, "recovery_wait")[0]["duration_seconds"], 10)
        self.assertEqual(self.phases(report, "merge_wait")[0]["duration_seconds"], 10)

    def test_open_execution_is_elapsed_not_finished(self):
        self.transition(20, "APPROVED", "approve")
        run = self.execution(40)
        self.transition(40, "RUNNING", "launch", run=run)
        report = self.report(now=100)
        execution, = self.phases(report, "execution")
        self.assertEqual((execution["status"], execution["start_at"], execution["end_at"],
                          execution["duration_seconds"]), ("open", at(40), None, 60))
        self.assertEqual(report["wall_elapsed_seconds"], 100)
        self.assertEqual(report["summary"]["active_union_seconds"], 60)
        self.assertEqual(report["summary"]["capacity_wait_seconds"], 0)
        self.assertEqual(report["summary"]["unknown_seconds"], 10)
        self.assertEqual(report["summary"]["recorded_wait_union_seconds"], 20)

    def test_missing_execution_start_is_not_reconstructed_from_run_creation(self):
        run = self.execution(40, 60, "provider_failed", emit_start=False)
        self.transition(60, "FAILED", "provider_failed", run=run)
        report = self.report(now=100)
        execution, = self.phases(report, "execution")
        self.assertEqual((execution["status"], execution["start_at"], execution["end_at"],
                          execution["duration_seconds"]), ("unknown", None, at(60), None))
        self.assertEqual(report["summary"]["active_union_seconds"], 0)
        self.assertEqual(report["summary"]["unknown_seconds"], 50)
        self.assertEqual(report["summary"]["recorded_wait_union_seconds"], 40)
        self.assertEqual(report["wall_elapsed_seconds"], 100, "FAILED is recoverable, not final")

    def test_missing_mission_fails_without_creating_state(self):
        result = self.invoke(mission_id="missing-mission")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mission_not_found", result.stderr)

    def test_missing_database_is_not_created(self):
        missing = self.root / "missing.sqlite3"
        result = self.invoke(db=missing)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
