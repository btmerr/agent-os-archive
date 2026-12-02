"""Restart-survival and recovery: the service dies mid-run, a NEW service
instance reconciles from durable state and the run still completes. Cancel
kills the real process group. Retry never duplicates."""

import json
import subprocess
import time
import unittest

from agentos.flight_recorder import close_recorders
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.service import MissionService

from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git, proposal,
)
from support import copy_repository_fixture, use_fly_verification_boundary, wait_until
from support_scorer import FakeGradeScorer
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class RecoveryTest(NativeGraphCase):
    def setUp(self):
        use_fly_verification_boundary(self)
        super().setUp()
        # A Build records its checkout by resolved path; a macOS temporary
        # directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = self.root / "state"
        # One host for every service: a restarted service adopts the Runs
        # its predecessor launched on this host.
        self.host = self.identities.host(self.scope.workspace, "recovery fixture")
        # Native capacity admission launches only in a checkout bound to the project.
        self.identities.bind_checkout(self.scope.workspace, self.host, self.repo.as_posix(), self.project)

    def tearDown(self):
        close_recorders()
        super().tearDown()

    def _restarted_graph(self):
        """The same project on a new connection pool, as a new process opens it."""
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        return ProjectGraph(database, self.scope, self.project)

    def _service(self, graph, script=GOOD_SCRIPT, oracle=None, review=None):
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(self.root / "blobs"), host=self.host, notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        service = MissionService(
            graph,
            state_root=self.state_root,
            persistence=persistence,
            oracle_transports={
                "stub": StubOracle("stub", oracle or [proposal()]),
                "reviewer": StubOracle("reviewer", review or [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine(script)},
            engine_slots={"stub": 1},
        )
        # The native run recorder keeps a writer thread of its own until closed.
        self.addCleanup(service._native_reconcile.__self__.artifact_recorder.close)
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        return service

    def _approved_running_mission(self, service, script_delay=""):
        view = service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=mission_id)
        return mission_id

    def test_service_restart_during_execution(self):
        slow_script = "sleep 2 && " + GOOD_SCRIPT
        service1 = self._service(self.graph, script=slow_script)
        mission_id = self._approved_running_mission(service1)
        self.assertEqual(service1.show(mission_id)["state"], "RUNNING")
        service1.notifier.close()
        del service1  # the "restart": old service gone, supervisor detached

        graph2 = self._restarted_graph()
        service2 = self._service(graph2, review=[APPROVE_REVIEW])
        findings = service2.reconcile()
        self.assertTrue(findings)
        polled = []

        def settled():
            polled.append(service2.poll(mission_id=mission_id))
            return polled[-1]["state"] in ("WAITING", "FAILED", "DRAFT_READY")

        # A bounded wait: a run stuck short of these states (for example in
        # RECOVERY_REQUIRED) fails by name instead of hanging the module.
        wait_until(settled, describe=lambda: f"mission stuck in {polled[-1]['state']} "
                                             f"({polled[-1].get('blocked_reason')})")
        view = polled[-1]
        self.assertEqual(view["state"], "WAITING")  # completed after restart
        self.assertTrue(view["evidence"]["passed"])

    def test_cancel_running_mission_kills_group(self):
        service = self._service(self.graph, script="sleep 120")
        mission_id = self._approved_running_mission(service)
        time.sleep(0.6)  # let the provider start
        view = service.cancel(mission_id)
        self.assertEqual(view["state"], "CANCELLED")
        handle = service.registry.get(view["run_id"])
        outcome = json.loads(handle.paths.outcome.read_text())
        self.assertEqual(outcome["status"], "cancelled", outcome)
        self.assertTrue(outcome["provider_group_dead"])

    def test_dead_supervisor_without_outcome_needs_recovery(self):
        service = self._service(self.graph, script="sleep 120")
        mission_id = self._approved_running_mission(service)
        view = service.show(mission_id)
        handle = service.registry.get(view["run_id"])
        # simulate a hard host crash of the supervisor tree
        time.sleep(0.4)
        handle.kill_supervisor()
        subprocess.run(["/bin/sleep", "0.3"])
        polled = service.poll(mission_id=mission_id)
        self.assertEqual(polled["state"], "RECOVERY_REQUIRED")
        self.assertIn("supervisor died", polled["blocked_reason"])


if __name__ == "__main__":
    unittest.main()
