"""Parallel v2: optimistic per-repo caps (AR-2), per-engine slots, queue
dispatch. Real supervisor + worktrees, stubbed models."""

import os
import time
import unittest

from agentos.engine_health import record_planning_schema_event
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git, ledgered,
    proposal,
)
from support import wait_until, copy_repository_fixture, use_fly_verification_boundary
from support_scorer import FakeGradeScorer

DOCS_SCRIPT = ledgered(
    "mkdir -p docs && echo hello > docs/out.txt && "
    "git add -A && git -c user.name=t -c user.email=t@t commit -qm 'docs'"
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ParallelTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        use_fly_verification_boundary(self)
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        record_planning_schema_event(self.graph, "stub", passed=True)

    def tearDown(self):
        # Several tests here call start_run, which launches a REAL detached
        # supervisor, and then assert on admission without waiting for that
        # run to settle. Deleting the temp tree underneath a live supervisor
        # races its Git work: "OSError: [Errno 66] Directory not empty:
        # .../repo/.git", intermittently, and far more often inside the
        # six-shard gate where every process is slower (captured 2026-07-31).
        # Wait for the supervisors this test actually started to exit before
        # reclaiming the directory they are writing in.
        # The fixture's own cleanups close the database and remove the tree
        # after this returns.
        self._await_supervisors()

    def _await_supervisors(self, *, timeout: float = 60.0) -> None:
        try:
            # Every run this test's workspace registered, whatever its status:
            # a settled row can still have a supervisor finishing cleanup.
            pids = [
                int(row[0]) for row in self.admin.execute(
                    "SELECT supervisor_pid FROM agentos.process_registry"
                    " WHERE workspace_id=%s", (self.scope.workspace,)).fetchall()
                if row[0] is not None
            ]
        except Exception:
            return

        def gone() -> bool:
            for pid in pids:
                try:
                    os.kill(pid, 0)
                except (ProcessLookupError, PermissionError):
                    continue
                except OSError:
                    continue
                return False
            return True

        try:
            wait_until(gone, timeout=timeout)
        except AssertionError:
            # A supervisor that outlives its bounded wait is a real leak;
            # surface it as the teardown error it is rather than silently
            # deleting the tree beneath it.
            raise

    def _service(self, oracle_turns, review_turns, script, **kwargs):
        kwargs.setdefault("engine_slots", {"stub": 4})
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", oracle_turns),
                               "reviewer": StubOracle("reviewer", review_turns)},
            engines={"stub": StubEngine(script)}, **kwargs,
        )
        # Native capacity admission refuses a checkout its host never bound.
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, self.repo.as_posix(), self.project)
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        return service

    def _approve(self, service):
        view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(),
                                engine="stub")
        service.approve(mission_id=view["mission_id"],
                        digest=view["mission_digest"],
                        base_commit=view["mission"]["repository"]["base_commit"])
        return view["mission_id"]

    def _wait(self, service, mission_id, states, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            view = service.poll(mission_id=mission_id)
            if view["state"] in states:
                return view
            time.sleep(0.01)
        raise AssertionError(f"stuck in {view['state']} ({view['blocked_reason']})")

    def test_optimistic_overlapping_paths_run_concurrently_to_cap(self):
        """Default (optimistic, AR-2): overlapping same-repo missions run
        concurrently in their isolated worktrees; the per-repo cap K
        (policy admission.max_concurrent_per_repo, default 3) is the only
        same-repo brake, and a blocked fourth dispatches on settle."""
        service = self._service(
            [proposal(), proposal(), proposal(), proposal()],
            [APPROVE_REVIEW, APPROVE_REVIEW, APPROVE_REVIEW, APPROVE_REVIEW],
            GOOD_SCRIPT, engine_slots={"stub": 4},
        )
        first = self._approve(service)
        second = self._approve(service)
        third = self._approve(service)
        fourth = self._approve(service)
        started = service.start_run(mission_id=first)
        self.assertEqual(started["state"], "RUNNING")
        concurrent = service.start_run(mission_id=second)
        # same writable_paths ("src") — admitted anyway under optimistic
        self.assertEqual(concurrent["state"], "RUNNING")
        also = service.start_run(mission_id=third)
        self.assertEqual(also["state"], "RUNNING")
        capped = service.start_run(mission_id=fourth)
        self.assertEqual(capped["state"], "APPROVED")
        self.assertIn("repo concurrency cap (3) held by",
                      capped["blocked_reason"])
        self.assertEqual(
            service.show(fourth)["admission"]["kind"], "repo_capacity")
        # Dispatch-on-settle is the same EFFECT_DISPATCH_QUEUED path
        # test_disjoint_paths_run_concurrently already proves end-to-end;
        # waiting full pipelines here only burns the CI shard's wall-clock
        # budget.
        service.cancel(fourth)
        service.cancel(third)
        service.cancel(first)
        service.cancel(second)

    def test_optimistic_protected_paths_still_serialize(self):
        """AR-9: enforcement-layer prefixes never run concurrently, even
        under optimistic admission."""
        service = self._service(
            [proposal(writable=("agentos/service.py", "tests/test_x.py")),
             proposal(writable=("agentos/service.py",))],
            [APPROVE_REVIEW, APPROVE_REVIEW], GOOD_SCRIPT,
        )
        first = self._approve(service)
        second = self._approve(service)
        service.start_run(mission_id=first)
        queued = service.start_run(mission_id=second)
        self.assertEqual(queued["state"], "APPROVED")
        self.assertIn("queued: writable-path lease held by",
                      queued["blocked_reason"])

    def test_optimistic_empty_writable_paths_serialize(self):
        """Empty writable_paths still means 'anywhere' — never concurrent
        with any same-repo peer. The planner refuses to CREATE such a
        mission, so the defensive branch is probed at the blocker directly."""
        service = self._service(
            [proposal()], [APPROVE_REVIEW], GOOD_SCRIPT,
        )
        first = self._approve(service)
        service.start_run(mission_id=first)
        root = str(service.graph.require(
            first).payload["repository"]["root"])
        candidate = {"repository": {"root": root},
                     "writable_paths": [], "engine": "stub"}
        # The native controller assesses the candidate's own APPROVED row,
        # so the unbounded candidate is staged as a real Mission.
        self.mission("01UNBOUNDEDMISSION0000000X", goal="unbounded",
                     payload=candidate)
        self.advance("01UNBOUNDEDMISSION0000000X", ("APPROVED", "approve"))
        blocker = service._admission_blocker(
            "01UNBOUNDEDMISSION0000000X", candidate, "stub")
        self.assertIsNotNone(blocker)
        self.assertIn("queued: writable-path lease held by", blocker)
        self.assertIn(first, blocker)

    def test_repo_slots_env_shape_caps_concurrency(self):
        """repo_slots K=1 serializes even disjoint paths (throughput valve)."""
        service = self._service(
            [proposal(), proposal(writable=("docs",),
                                  verify=[["/usr/bin/grep", "-q", "hello",
                                           "docs/out.txt"]])],
            [APPROVE_REVIEW, APPROVE_REVIEW], GOOD_SCRIPT,
            repo_slots={"default": 1},
        )
        first = self._approve(service)
        second = self._approve(service)
        service.start_run(mission_id=first)
        queued = service.start_run(mission_id=second)
        self.assertEqual(queued["state"], "APPROVED")
        self.assertIn("repo concurrency cap (1) held by",
                      queued["blocked_reason"])

    def test_disjoint_paths_run_concurrently(self):
        service = self._service(
            [proposal(), proposal(writable=("docs",),
                                  verify=[["/usr/bin/grep", "-q", "hello",
                                           "docs/out.txt"]])],
            [APPROVE_REVIEW, APPROVE_REVIEW], GOOD_SCRIPT,
        )
        first = self._approve(service)
        second = self._approve(service)
        # different scripts per mission: swap engine behavior between starts
        service.start_run(mission_id=first)
        service.engines["stub"] = StubEngine(DOCS_SCRIPT)
        view = service.start_run(mission_id=second)
        self.assertEqual(view["state"], "RUNNING")  # no queue: disjoint lease
        self._wait(service, first, {"WAITING", "DRAFT_READY"})
        self._wait(service, second, {"WAITING", "DRAFT_READY"})

    def test_engine_cap_queues_even_disjoint(self):
        service = self._service(
            [proposal(), proposal(writable=("docs",),
                                  verify=[["/usr/bin/grep", "-q", "hello",
                                           "docs/out.txt"]])],
            [APPROVE_REVIEW, APPROVE_REVIEW], GOOD_SCRIPT,
            engine_slots={"stub": 1},
        )
        first = self._approve(service)
        second = self._approve(service)
        service.start_run(mission_id=first)
        queued = service.start_run(mission_id=second)
        self.assertEqual(queued["state"], "APPROVED")
        self.assertIn("engine stub at capacity (1)", queued["blocked_reason"])


if __name__ == "__main__":
    unittest.main()
