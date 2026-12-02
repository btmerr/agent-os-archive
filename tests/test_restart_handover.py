"""Interrupted pipelines carry on across a core restart, on PostgreSQL.

A core restart cuts the Driver thread that was running a Build's
verification or review. The worker that starts next resumes it once, under a
restart claim. These cases prove the two hand-overs added on 2026-11-25: a
resume cut by database contention is resumed again, and a second restart
settles the first worker's unfinished resume instead of refusing it as
unknown. Any other end is still never replayed.
"""

import time
from unittest.mock import patch

from tests.factories import NativeGraphCase

from agentos.service import MissionService
from agentos.storage import pipeline_restart
from agentos.storage.database import StorageError


def contention():
    return StorageError("storage.fenced_snapshot_changed")


class RestartHandoverTest(NativeGraphCase):
    """Each Build is a Run this host launched and adopted, then left VERIFYING
    (tools/postgres_pipeline_restart_proof.create)."""

    def setUp(self):
        from agentos.runner.process import ProcessHandle
        from agentos.storage import startup_reconcile
        from tools.postgres_startup_checks import IDENTITY
        super().setUp()
        self.service = self.make_service()
        self.identities.bind_checkout(self.scope.workspace, self.service.registry.host,
                                      f"/fixture/{self.project}", self.project)
        self.enterContext(patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY))
        self.enterContext(patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}))
        self.enterContext(patch.object(MissionService, "_pipeline_candidate_matches", return_value=True))
        self.sleeps = []
        self.enterContext(patch.object(pipeline_restart, "_sleep", self.sleeps.append))

    def interrupted(self, label):
        from tools.postgres_pipeline_restart_proof import create
        row = create(self.service, label)
        self.restarted(self.service, previous=time.time() - 100, mission=row["mission_id"])
        return row

    @staticmethod
    def restarted(service, *, previous, mission):
        started = time.time()
        service.worker_started_at = started
        service.previous_worker_heartbeat = {"at": started - 1, "worker_started_at": previous,
                                             "verifying_reviewing": [mission]}
        return started

    @staticmethod
    def resume(outcomes):
        """Stand in for the pipeline stages: each call takes the next outcome,
        an exception to raise or a state the Build settles in."""
        calls = []

        def retry(service, mission_id, **_kwargs):
            calls.append(mission_id)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            service._observe(mission_id, outcome, trigger="verification_failed",
                             cursor=service._cursor(mission_id))
            return {"state": outcome}
        return patch.object(MissionService, "retry_pipeline", retry), calls

    def claims(self, run_id):
        with self.graph.transaction() as tx:
            return [(claim.payload.get("restart_attempt"), pipeline_restart._settled_by(tx, claim))
                    for claim in pipeline_restart.prior_claims(tx, run_id)]

    def test_resume_cut_by_contention_is_resumed_again_and_settles_once(self):
        row = self.interrupted("contended")
        stages, calls = self.resume([contention(), "FAILED"])
        with stages:
            findings = self.service.observe_orphaned_pipelines()
        self.assertEqual(calls, [row["mission_id"]] * 2)
        self.assertEqual(findings[0]["action"], "retry_pipeline")
        self.assertEqual(self.sleeps, [pipeline_restart.RESUME_DELAYS[0]])
        self.assertEqual(self.claims(row["run_id"]),
                         [(1, pipeline_restart.INTERRUPTED), (2, "finished")])
        self.assertEqual(self.service._mission_row(row["mission_id"])["state"], "FAILED")
        with self.graph.transaction() as tx:
            pipeline_restart.require_settled(tx, row["run_id"])
        # The Build left the pipeline: a later pass has nothing to resume.
        with stages:
            self.assertEqual(self.service.observe_orphaned_pipelines(), [])
        self.assertEqual(len(calls), 2)

    def test_resume_cut_by_contention_every_time_stops_at_the_bound(self):
        row = self.interrupted("always-contended")
        stages, calls = self.resume([contention()] * 4)
        with stages:
            finding = self.service.observe_orphaned_pipelines()[0]
            again = self.service.observe_orphaned_pipelines()[0]
        self.assertEqual(len(calls), pipeline_restart.RESUME_ATTEMPTS)
        self.assertEqual(finding["action"], "decision_requested")
        self.assertEqual(again["action"], "automatic_recovery_already_recorded")
        # Every try ended here on contention, so none is left unknown.
        self.assertEqual(self.claims(row["run_id"]), [(attempt, pipeline_restart.INTERRUPTED)
                                                      for attempt in (1, 2, 3)])
        self.assertEqual(self.service._mission_row(row["mission_id"])["state"], "VERIFYING")

    def test_resume_that_really_failed_is_not_replayed(self):
        row = self.interrupted("lost-cell")
        stages, calls = self.resume([RuntimeError("check_cell.machine_lost"), "FAILED"])
        with stages:
            with self.assertRaisesRegex(RuntimeError, "machine_lost"):
                self.service.observe_orphaned_pipelines()
            self.assertEqual(self.service.observe_orphaned_pipelines()[0]["action"],
                             "automatic_recovery_already_recorded")
        self.assertEqual(calls, [row["mission_id"]])
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.claims(row["run_id"]), [(1, None)])

    def test_second_restart_settles_the_first_workers_resume_and_resumes(self):
        row = self.interrupted("restarted-twice")
        first_start = self.service.worker_started_at
        stages, calls = self.resume([RuntimeError("worker stopped mid-verification"), "FAILED"])
        with stages:
            with self.assertRaisesRegex(RuntimeError, "worker stopped"):
                self.service.observe_orphaned_pipelines()
            # The core dies; a new worker starts from the same database and state root.
            with patch.object(self.identities, "host", return_value=self.service.registry.host):
                fresh = self.make_service()
            fresh.startup_canaries_ready = True
            fresh.drive_workflow_effects = self.service.drive_workflow_effects
            self.restarted(fresh, previous=first_start, mission=row["mission_id"])
            findings = fresh.observe_orphaned_pipelines()
        self.assertEqual(findings[0]["action"], "retry_pipeline", findings)
        self.assertEqual(calls, [row["mission_id"]] * 2)
        self.assertEqual(self.claims(row["run_id"]), [(1, pipeline_restart.REPLACED), (1, "finished")])
        self.assertEqual(fresh._mission_row(row["mission_id"])["state"], "FAILED")

    def test_restart_after_an_unrelated_worker_keeps_the_unknown_resume_refused(self):
        row = self.interrupted("unknown-owner")
        stages, calls = self.resume([RuntimeError("fixture interruption"), "FAILED"])
        with stages:
            with self.assertRaises(RuntimeError):
                self.service.observe_orphaned_pipelines()
            # The previous heartbeat names some other worker start, so nothing
            # proves the claiming worker is gone.
            self.restarted(self.service, previous=time.time() - 50, mission=row["mission_id"])
            finding = self.service.observe_orphaned_pipelines()[0]
        self.assertEqual(finding["reason"], "storage.pipeline_restart_outcome_unknown")
        self.assertEqual(calls, [row["mission_id"]])
        self.assertEqual(self.claims(row["run_id"]), [(1, None)])
