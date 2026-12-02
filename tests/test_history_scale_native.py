"""Ordinary reads cost the same with ten times the history (#1241).

On 2026-11-06 the Brain driver grew to 7.5 GB on every board read because
a read followed history hanging off each Build. This module builds a native
project with Builds in every board state, then adds Events, Memories and
Receipts produced by or derived from those Builds, plus unrelated Brain
history, and grows that history tenfold. The board, the Builds page, one
failed Build's detail, the backlog and the Brain status must fetch the same
rows and keep the same peak Python memory at both sizes.

Rows are counted by the store's own query metrics, so the proof does not
depend on timing. The fixture is never analyzed, so a plan that only works
with fresh planner statistics times out here. Run-scoped evidence (the
Events one run produced) is not grown: those reads are bounded by one run.

BrainStatusScaleNativeTest times the Brain status read on the graph of
tests/test_history_scale.py, under that module's budget and host factor.
"""

import json
from pathlib import Path
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest import mock

from agentos import brain_autopilot
from agentos.brain import BRAIN_EPOCH, OperatorBrain
from agentos.brain_product import brain_status
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.read_budget import request_read
from agentos.storage.report_walks import install
from agentos.storage.service import PostgresServicePersistence
from agentos.workflow import ObservedEvent, WorkflowCommand
from tests.native_case import NativeCase
from tests.test_history_scale import BUDGET_SCALE, EVENTS, IDEAS, MISSIONS, host_factor

STATES = ("FAILED", "RUNNING", "MERGED", "SPEC_READY", "APPROVED")
STEPS = {
    "SPEC_READY": (),
    "APPROVED": (("APPROVED", "approve"),),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
}
#: The Brain thread reads one page of at most 1,000 Events (node_scans.PAGE_SIZE),
#: so the smaller history already fills that page.
BUILDS, HISTORY, BRAIN_HISTORY = 10, 30, 1100
#: Peak Python memory may move this much for allocator noise, never with history.
MEMORY_SLACK_BYTES = 256 * 1024


class HistoryScaleNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=BlobStore(self.root / "blobs"))
        # As in the runtime planes: history walks belong to the reports plane.
        self.graph.state_root = self.root
        self.assertTrue(install(self.graph))
        persistence = PostgresServicePersistence(
            self.graph, notification_channels=[], blobs=self.graph.blobs,
            host=self.identities.host(self.scope.workspace, "history scale fixture"))
        self.service = MissionService(self.graph, state_root=self.root / "state", persistence=persistence,
                                      engines={}, oracle_transports={})
        self.addCleanup(self.service.notifier.close)
        self.service.transports["claude"] = object()
        self.brain = OperatorBrain(self.service, self.repo)
        self.graph.put_node("Memory", {
            "statement": "Drain the backlog", "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", f"brain-epoch-{BRAIN_EPOCH}"],
            "scope": {"repo_root": str(self.repo)}}, {"creator": "operator-brain"})
        self.builds = [self.build(number) for number in range(BUILDS)]

    def build(self, number):
        idea = self.graph.put_node("Idea", {"text": f"idea {number}", "status": "queued",
                                            "repository_root": str(self.repo)}, {"creator": "brian"})
        conversation = self.graph.put_node("Conversation", {
            "status": "planned", "repository_root": str(self.repo)}, {"creator": "oracle"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        identity, state = f"build-{number:03d}", STATES[number % len(STATES)]
        self.workflow.create(self.scope, self.project, mission_id=identity, goal=f"goal {number}",
                             key=identity, mission_payload={
                                 "goal": f"goal {number}", "engine": "codex",
                                 "repository": {"root": str(self.repo), "base_commit": "a" * 40}})
        self.graph.put_edge(conversation.id, identity, "proposes")
        run_id = None
        if state in ("FAILED", "RUNNING", "MERGED"):
            run = self.graph.put_node("Run", {"mission_id": identity, "engine": "codex"}, {"creator": "runner"})
            self.graph.put_edge(identity, run.id, "produced")
            run_id = run.id
            with self.graph.transaction() as tx:
                for index in range(8):
                    event = tx.put_node("Event", {"kind": "verification.command.intent", "run_id": run.id,
                                                  "index": index}, {"creator": "runner"})
                    tx.put_edge(run.id, event.id, "produced")
        for version, (target, trigger) in enumerate(STEPS[state]):
            request = WorkflowCommand if version == 0 else ObservedEvent
            self.workflow.apply(self.scope, self.project, request(
                mission_id=identity, to_state=target, trigger=trigger, expected_version=version,
                run_id=run_id if target == "RUNNING" else None), key=f"{identity}:{version}")
        return identity

    def grow(self, per_build, brain_events):
        """History that must not reach an ordinary read."""
        for identity in self.builds:
            with self.graph.transaction() as tx:
                for index in range(per_build):
                    event = tx.put_node("Event", {
                        "kind": ("queue.admission_wait", "capacity.wait", "operator_brain.grade")[index % 3],
                        "mission_id": identity, "detail": "x" * 400, "index": index}, {"creator": "agentos"})
                    tx.put_edge(identity, event.id, "produced")
                    if index % 3 == 0:
                        memory = tx.put_node("Memory", {"statement": f"lesson {index}", "kind": "lesson",
                                                        "scope": {"repo_root": str(self.repo)}},
                                             {"creator": "operator-brain"})
                        tx.put_edge(memory.id, identity, "derived_from")
                        tx.put_edge(event.id, identity, "derived_from")
                    if index % 5 == 0:
                        receipt = tx.put_node("Receipt", {"effect": "notification", "mission_id": identity,
                                                          "index": index}, {"creator": "agentos"})
                        tx.put_edge(identity, receipt.id, "produced")
        for start in range(0, brain_events, 500):
            with self.graph.transaction() as tx:
                for index in range(start, min(start + 500, brain_events)):
                    tx.put_node("Event", {"kind": "operator_brain.sense", "brain_epoch": BRAIN_EPOCH,
                                          "agent_role": "operator", "repo_root": str(self.repo),
                                          "detail": "y" * 400, "index": index}, {"creator": "operator-brain"})

    def reads(self):
        failed = self.builds[STATES.index("FAILED")]
        return {
            "operator_board": lambda: self.service.operator_board(repo_root=str(self.repo)),
            "builds_page": lambda: self.service.mission_summary_page(limit=50),
            "failed_build": lambda: self.service.mission_status(failed),
            "backlog": self.service.queued_ideas,
            "brain_status": lambda: brain_status(brain=self.brain, graph=self.graph, last=None, mode="monitor"),
        }

    def measure(self):
        costs = {}
        for name, read in self.reads().items():
            with request_read(), mock.patch("warnings.warn"):
                read()  # Warm process caches; the second read is the steady state.
                before = self.database.query_metrics.snapshot()["totals"]["fetched_rows"]
                tracemalloc.start()
                try:
                    result = read()
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                rows = self.database.query_metrics.snapshot()["totals"]["fetched_rows"] - before
            costs[name] = SimpleNamespace(rows=rows, peak=peak, result=result)
        return costs

    def test_ordinary_reads_do_not_grow_with_history(self):
        self.grow(HISTORY, BRAIN_HISTORY)
        small = self.measure()
        self.grow(9 * HISTORY, 9 * BRAIN_HISTORY)
        large = self.measure()
        report = {name: (small[name].rows, large[name].rows, small[name].peak, large[name].peak)
                  for name in small}
        print("HISTORY_SCALE_COSTS=" + json.dumps(
            {name: dict(zip(("rows_1x", "rows_10x", "peak_bytes_1x", "peak_bytes_10x"), value))
             for name, value in report.items()}, sort_keys=True), flush=True)
        for name in small:
            with self.subTest(read=name):
                self.assertEqual(large[name].rows, small[name].rows, f"rows grew with history: {report}")
                self.assertLessEqual(large[name].peak, small[name].peak * 1.25 + MEMORY_SLACK_BYTES,
                                     f"memory grew with history: {report}")
        board = large["operator_board"].result
        self.assertEqual({row["mission_id"] for row in board["missions"]} - set(self.builds), set())
        self.assertTrue(board["missions"], "the board still lists the active Builds")


#: Each Build's workflow steps, cycled over the time-budget fixture's Builds.
BUDGET_STATES = ("SPEC_READY", "APPROVED", "RUNNING", "FAILED", "DRAFT_READY", "MERGED")
BUDGET_STEPS = {**STEPS, "DRAFT_READY": STEPS["MERGED"][:-1]}


class BrainStatusScaleNativeTest(NativeCase):
    """The Brain status read at the core's history size, on PostgreSQL.

    The same graph as tests/test_history_scale.py, under the same budget.
    Without fresh planner statistics, the APPROVED-node read scanned every
    node in the project once per APPROVED Build, and each active Build's
    workflow-transition read decoded every Event payload in the project:
    11 to 14 s where SQLite took under a second.
    """

    def test_brain_status_under_two_seconds(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "repo"
        repo.mkdir()
        graph = ProjectGraph(self.database, self.scope, self.project, blobs=BlobStore(root / "blobs"))
        graph.state_root = root
        self.assertTrue(install(graph))
        persistence = PostgresServicePersistence(
            graph, notification_channels=[], blobs=graph.blobs,
            host=self.identities.host(self.scope.workspace, "brain status scale fixture"))
        service = MissionService(graph, state_root=root / "state", persistence=persistence,
                                 engines={}, oracle_transports={})
        self.addCleanup(service.notifier.close)
        roots = [str(repo)] + [str(root / f"other-{n}") for n in range(5)] + [
            "/srv/legacy-mac/Agent OS Repositories/btmerr/agent-os-v1", "/srv/legacy-mac/agent-os-v1"]
        for start in range(0, IDEAS, 1000):
            with graph.transaction() as tx:
                for n in range(start, min(start + 1000, IDEAS)):
                    tx.put_node("Idea", {"text": f"Idea {n}", "status": "queued" if n % 50 == 0 else "retired",
                                         "repository_root": roots[n % len(roots)]}, {"creator": "brian"})
        for start in range(0, EVENTS, 2000):
            with graph.transaction() as tx:
                for n in range(start, min(start + 2000, EVENTS)):
                    tx.put_node("Event", {"kind": "operator_brain.sense" if n % 4 else "run.usage",
                                          "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
                                          "repo_root": roots[0], "n": n}, {"creator": "operator-brain"})
        graph.put_node("Memory", {
            "statement": brain_autopilot.AUTOPILOT_STATEMENT, "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", f"brain-epoch-{BRAIN_EPOCH}", brain_autopilot.SCOPE_TAG],
            "scope": {"repo_root": roots[0]}}, {"creator": "operator-brain"})
        for n in range(MISSIONS):
            identity = f"build-{n:04d}"
            self.mission(identity, goal=f"Mission {n}", payload={"repository": {"root": roots[0]}})
            self.advance(identity, *BUDGET_STEPS[BUDGET_STATES[n % len(BUDGET_STATES)]])
        service.transports["claude"] = object()
        brain = OperatorBrain(service, repo)

        before = host_factor()
        started = time.perf_counter()
        status = brain_status(brain=brain, graph=graph, last=None, mode="monitor")
        elapsed = time.perf_counter() - started
        factor = max(before, host_factor())
        self.assertLess(elapsed, 2.0 * BUDGET_SCALE * factor,
                        f"{elapsed:.2f} s against 2.0 s x {BUDGET_SCALE} x host {factor:.1f} at {IDEAS} Ideas, "
                        f"{EVENTS} events, {MISSIONS} missions")
        self.assertIsNone(status["error"])
        print("BRAIN_STATUS_SCALE=" + json.dumps({"seconds": round(elapsed, 2), "host": round(factor, 2),
                                                  "active": status["active_build_count"]}), flush=True)
