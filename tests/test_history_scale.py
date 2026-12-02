"""Time budgets for the reads that broke at the core's real history size.

Every stall of 2026-10-25/26 was a path that scales with history, not with
current work: a per-Idea probe in the Brain status (3,514 Ideas, 20-27 s), a
mission page that took 10 s. The gate ran on tiny fixtures, so none of them
could fail a test first (idea 01M5X3CKJ2). This module builds a graph of the
core's size in a temporary directory and times those reads.

BUDGET_SCALE multiplies every budget once, so a slow gate host does not red
the lane for the wrong reason; raise it only with a measured reason, and
never to hide a regression (the measured numbers are printed on failure).

A budget is wall-clock time, so it also follows the host: ``host_factor``
times one fixed SQLite and JSON workload next to each read and scales the
budget by how much slower than the reference host it ran. The check cell's
shared CPUs ran these reads 5 to 12 times slower than the core, and this
module failed 4 of its 9 Build verifications from 2026-11-05 to 2026-11-11
on unrelated candidates. A read that scales with history is slower by the
same factor on every host, so it still fails.

The graph lives in a disposable PostgreSQL project (tests/native_case.py),
built once for the class: every test here only reads it.
"""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import brain_autopilot, brain_delegation
from agentos.brain import BRAIN_EPOCH, OperatorBrain
from agentos.brain_product import brain_status
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.workflow import ObservedEvent, WorkflowCommand
from agentos.storage.workflow import WorkflowStore
from tests.native_case import NativeCase, refuse_sqlite_graph

BUDGET_SCALE = 3.0
#: The fixed workload's time on the reference host (twice a 2026 developer Mac).
REFERENCE_SECONDS = 0.12


def host_factor():
    """How many times slower than the reference host this one is right now; never below 1."""
    started = time.perf_counter()
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE t (k INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO t (v) VALUES (?)",
                         ((json.dumps({"n": n, "kind": "event"}),) for n in range(40000)))
        sum(len(json.loads(value)) for (value,) in conn.execute("SELECT v FROM t ORDER BY k"))
    finally:
        conn.close()
    return max(1.0, (time.perf_counter() - started) / REFERENCE_SECONDS)
IDEAS, EVENTS, MISSIONS = 4000, 20000, 200
STATES = ("SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "MERGED", "FAILED", "CANCELLED", "DRAFT_READY")
#: The legal workflow steps that reach each state from SPEC_READY.
STEPS = {
    "SPEC_READY": (),
    "APPROVED": (("APPROVED", "approve"),),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "VERIFYING": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
    "CANCELLED": (("CANCELLED", "cancel"),),
    "DRAFT_READY": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed"),
                    ("DRAFT_READY", "delivered")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
}


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class HistoryScaleTest(NativeCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls.build_history()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def build_history(cls):
        from tools.postgres_rehearsal import scoped_identity

        cls._directory = tempfile.TemporaryDirectory(prefix="aos-history-scale-")
        root = Path(cls._directory.name).resolve()
        cls.repo = root / "repo"
        cls.repo.mkdir()
        # One project for the class: the history is built once and only read.
        cls.scope, _, cls.project, _ = scoped_identity(cls.admin, cls.__name__)
        cls.database = Database(cls.runtime_dsn)
        cls.graph = ProjectGraph(cls.database, cls.scope, cls.project, blobs=BlobStore(root / "blobs"))
        cls.graph.state_root = root
        workflow = WorkflowStore(cls.database)
        # Eight recorded roots: the live one, five other checkouts, and two
        # legacy Mac paths that do not exist on this host.
        roots = [str(cls.repo)] + [str(root / f"other-{n}") for n in range(5)] + [
            "/srv/legacy-mac/Agent OS Repositories/btmerr/agent-os-v1", "/srv/legacy-mac/agent-os-v1"]
        # Short transactions: each one holds the workspace commit-order lock.
        for start in range(0, IDEAS, 500):
            with cls.graph.transaction() as tx:
                for n in range(start, min(start + 500, IDEAS)):
                    status = "queued" if n % 50 == 0 else "retired"
                    tx.put_node("Idea", {"text": f"Idea {n}", "status": status,
                                         "repository_root": roots[n % len(roots)]}, {"creator": "brian"})
        for start in range(0, EVENTS, 500):
            with cls.graph.transaction() as tx:
                for n in range(start, min(start + 500, EVENTS)):
                    tx.put_node("Event", {"kind": "operator_brain.sense" if n % 4 else "run.usage",
                                          "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
                                          "repo_root": roots[0], "n": n}, {"creator": "operator-brain"})
        cls.goal = cls.graph.put_node("Memory", {
            "statement": brain_autopilot.AUTOPILOT_STATEMENT, "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", f"brain-epoch-{BRAIN_EPOCH}",
                     brain_autopilot.SCOPE_TAG],
            "scope": {"repo_root": roots[0]}}, {"creator": "operator-brain"})
        persistence = PostgresServicePersistence(
            cls.graph, notification_channels=[], blobs=cls.graph.blobs,
            host=IdentityAdmin(cls.admin).host(cls.scope.workspace, "history scale fixture"))
        cls.service = MissionService(cls.graph, state_root=root / "state", persistence=persistence,
                                     engines={}, oracle_transports={})
        for n in range(MISSIONS):
            identity = f"mission-{n:04d}"
            workflow.create(cls.scope, cls.project, mission_id=identity, goal=f"Mission {n}", key=identity,
                            mission_payload={"goal": f"Mission {n}", "repository": {"root": roots[0]}})
            for version, (state, trigger) in enumerate(STEPS[STATES[n % len(STATES)]]):
                request = WorkflowCommand if version == 0 else ObservedEvent
                workflow.apply(cls.scope, cls.project, request(
                    mission_id=identity, to_state=state, trigger=trigger, expected_version=version),
                    key=f"{identity}:{version}")
        cls.service.transports["claude"] = object()
        cls.brain = OperatorBrain(cls.service, cls.repo)

    @classmethod
    def tearDownClass(cls):
        for name, close in (("service", lambda: cls.service.notifier.close()),
                            ("database", lambda: cls.database.close()),
                            ("_directory", lambda: cls._directory.cleanup())):
            if name in vars(cls):
                close()
        super().tearDownClass()

    def setUp(self):
        # Every test reads the class's project; NativeCase's per-test
        # project would be empty.
        pass

    def timed(self, budget, read):
        before = host_factor()
        started = time.perf_counter()
        result = read()
        elapsed = time.perf_counter() - started
        # The host may slow down during the read: take the slower measurement.
        factor = max(before, host_factor())
        self.assertLess(elapsed, budget * BUDGET_SCALE * factor,
                        f"{elapsed:.2f} s against {budget} s x {BUDGET_SCALE} x host {factor:.1f} at {IDEAS} Ideas, "
                        f"{EVENTS} events, {MISSIONS} missions")
        return result

    def test_budget_follows_the_host_and_still_fails_a_slow_read(self):
        def slow_read():
            time.sleep(0.06)
            return True
        with mock.patch(f"{__name__}.host_factor", return_value=1.0), self.assertRaises(AssertionError):
            self.timed(0.01, slow_read)
        with mock.patch(f"{__name__}.host_factor", return_value=10.0):
            self.assertTrue(self.timed(0.01, slow_read))
        self.assertGreaterEqual(host_factor(), 1.0)

    def test_standing_intent_under_two_seconds(self):
        self.timed(2.0, self.brain.standing_intent)

    def test_brain_status_under_two_seconds(self):
        self.timed(2.0, lambda: brain_status(brain=self.brain, graph=self.graph, last=None, mode="monitor"))

    def test_mission_summary_page_under_one_second(self):
        page = self.timed(1.0, lambda: self.service.mission_summary_page(limit=50))
        self.assertTrue(page)

    def test_owner_idea_heads_under_one_second(self):
        decision = SimpleNamespace(id="grant", payload={"scope_kind": brain_delegation.SCOPE_REPOSITORY_ALL})
        answer = SimpleNamespace(provenance={"creator": "brian"})
        with mock.patch.object(self.brain, "_active_intent_node", return_value=self.goal), \
                mock.patch.object(brain_autopilot, "_grant_status", return_value=(decision, "authorized")), \
                mock.patch.object(brain_delegation, "_owner_answer", return_value=answer):
            heads = self.timed(1.0, lambda: brain_autopilot.owner_idea_heads(self.brain))
        self.assertIsInstance(heads, list)


if __name__ == "__main__":
    unittest.main()
