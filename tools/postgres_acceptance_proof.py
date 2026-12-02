"""Native Goal acceptance jobs on disposable Git/PostgreSQL with a fake runner."""

from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.brain import OperatorBrain
from agentos.ids import ulid
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_launch import close_bound_service
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent, trigger_kind, COMMAND
from tests.test_goal_acceptance import GoalAcceptanceTest
from tests.support import git
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli
from tools.postgres_service_jobs_proof import seed


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    from agentos import goal_acceptance as acceptance

    with native_fixture(binaries) as (dsn, admin):
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        class NativeAcceptance(GoalAcceptanceTest):
            def setUp(self):
                self.root = Path(self.enterContext(TemporaryDirectory(prefix='aos-acceptance-')))
                self.repo = seed(self.root)
                self.commit = git(self.repo, 'rev-parse', 'HEAD')
                scope, _, project, _ = scoped_identity(admin, 'acceptance fixture')
                catalog = IdentityAdmin(admin)
                host = catalog.host(scope.workspace, 'fixture host')
                catalog.bind_checkout(scope.workspace, host, str(self.repo), project)
                self.graph = ProjectGraph(database, scope, project)
                persistence = PostgresServicePersistence(self.graph, host=host, notification_channels=[],
                                                        blobs=BlobStore(self.root / 'blobs'))
                self.service = MissionService(self.graph, state_root=self.root / 'state', engines={},
                                              oracle_transports={'stub': object()}, persistence=persistence)
                self.addCleanup(close_bound_service, self.service)
                store = WorkflowStore(database)
                identity = ulid()
                store.create(scope, project, mission_id=identity, goal='fixture', key='create',
                    mission_payload={'goal': 'fixture', 'repository': {'root': str(self.repo), 'base_commit': self.commit}})
                self.mission = self.graph.require(identity)
                run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
                self.graph.put_edge(identity, run.id, 'executed_as')
                self.graph.put_node('Receipt', {'effect': 'merge', 'run': run.id, 'sha': self.commit}, {'creator': 'agentos'})
                for version, (state, trigger) in enumerate((('APPROVED', 'approve'), ('RUNNING', 'launch'),
                        ('VERIFYING', 'verify_begin'), ('REVIEWING', 'review_begin'),
                        ('DRAFT_READY', 'delivered'), ('MERGED', 'merge_finalized'))):
                    event = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
                    store.apply(scope, project, event(identity, state, trigger, expected_version=version, run_id=run.id), key=trigger)
                self.jobs = Jobs(self.service)
                self.addCleanup(self.jobs.close)
                self.brain = OperatorBrain(self.service, self.repo, transport='stub', jobs=self.jobs)
                self.brain.nudge(f'Check {identity}\n## Acceptance\n["python3", "-c", "assert 1 == 1"]')
                self.goal = self.brain._active_intent_node()
                self.request = dict(goal_id=self.goal.id, goal_digest=self.goal.digest, mission_id=identity,
                    merge_commit=self.commit, repo_root=str(self.repo), actor=self.brain.actor)

            def tearDown(self):
                pass  # addCleanup closes only this fixture's jobs and files.

            def test_concurrent_queue_and_changed_authority(self):
                with patch.object(self.jobs, 'launch'), ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(lambda _: acceptance.enqueue(self.brain), range(4)))
                jobs = self.jobs.snapshot()
                self.assertEqual(len(jobs), 1)
                self.assertEqual(acceptance.latest(self.brain, self.goal)['unsettled_jobs'][0]['job_id'], jobs[0]['job_id'])
                self.assertEqual(self.jobs.get(jobs[0]['job_id'])['request']['actor'], self.brain.actor)
                with patch.object(self.jobs, 'launch') as launch:
                    self.assertEqual(self.jobs.submit(kind='goal_acceptance', request=self.request), jobs[0]['job_id'])
                    launch.assert_called_once_with(jobs[0]['job_id'])
                rejected(ValueError, lambda: self.jobs.submit(kind='goal_acceptance', launch=False,
                    request={**self.request, 'merge_commit': 'b' * 40}))
                self.brain.nudge('Withdraw the previous assignment')
                rejected(ValueError, lambda: self.jobs.submit(kind='goal_acceptance', request=self.request, launch=False))
                factory, runner = self.runner()
                with patch('agentos.oracle.jobs.run_goal_acceptance', side_effect=lambda service, **request:
                           acceptance.run_goal_acceptance(service, **request, runner_factory=factory)):
                    self.jobs.worker.run(jobs[0]['job_id'], expected_version=0)
                self.assertEqual(self.jobs.get(jobs[0]['job_id'])['result']['signal'], 'unavailable')
                runner.run.assert_not_called()

            def test_uncertain_restart_requires_reconciliation(self):
                import time
                from agentos.storage.acceptance_jobs import matching
                from agentos.storage.database import Scope
                import psycopg

                with patch.object(self.jobs, 'launch'):
                    acceptance.enqueue(self.brain)
                identity = self.jobs.snapshot()[0]['job_id']
                scope, project = self.graph.scope, self.graph.project
                self.jobs.store.claim(scope, project, identity, expected_version=0, lease_seconds=1)
                time.sleep(1.05)
                self.jobs.close()
                self.jobs = Jobs(self.service)
                self.addCleanup(self.jobs.close)
                self.brain.jobs = self.jobs
                self.jobs.reconcile()
                acceptance.enqueue(self.brain)
                self.assertEqual(len(self.jobs.snapshot()), 1)
                self.assertEqual(acceptance.latest(self.brain, self.goal)['unsettled_jobs'][0]['error_code'],
                                 'worker_outcome_unknown')
                rejected(StorageError, lambda: self.jobs.retry(identity))
                self.assertEqual(self.jobs.get(identity)['request'], self.request)
                catalog = IdentityAdmin(admin)
                private = catalog.project(scope.workspace, 'private acceptance')
                catalog.membership(scope.workspace, private, scope.principal, 'owner')
                hidden = ProjectGraph(database, scope, private, blobs=self.graph.blobs)
                self.assertFalse(matching(hidden, self.goal.digest))
                person = catalog.person(scope.workspace, 'unlinked reader')
                principal = catalog.principal(scope.workspace, person, provider='fixture', subject='unlinked')
                denied = ProjectGraph(database, Scope(scope.workspace, principal), project, blobs=self.graph.blobs)
                rejected(psycopg.errors.InsufficientPrivilege, lambda: matching(denied, self.goal.digest))

            def test_real_contained_verification(self):
                self.brain.nudge(f'Check {self.mission.id}\n## Acceptance\n'
                                 '["python3", "-m", "unittest", "tests.test_admin"]')
                with patch.object(self.jobs, 'launch') as launch:
                    acceptance.enqueue(self.brain)
                    identity = self.jobs.snapshot()[0]['job_id']
                    launch.assert_called_once_with(identity)
                # Run the actual native worker and contained verifier to
                # completion. Cold toolchain signature verification can take
                # longer than the old polling deadline; it is required proof.
                self.jobs.worker.run(identity, expected_version=0)
                job = self.jobs.get(identity)
                self.assertEqual(job['status'], 'done', job)
                event = self.graph.require(job['result']['event_id'])
                self.assertEqual(event.payload['signal'], 'passed', dict(event.payload))
                self.assertEqual(event.payload['observations'][0]['exit_code'], 0)
                self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), self.commit)

        names = [name for name in GoalAcceptanceTest.__dict__ if name.startswith('test_')
                 and name != 'test_restart_preserves_queued_work_and_requires_retry_for_uncertain_attempt']
        names.append('test_concurrent_queue_and_changed_authority')
        names.append('test_uncertain_restart_requires_reconciliation')
        names.append('test_real_contained_verification')
        try:
            result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(NativeAcceptance(name) for name in names))
            assert result.wasSuccessful(), 'native acceptance proof failed'
            return dict(schema='agentos.acceptance-proof.v1', native_cases=result.testsRun,
                        exact_merge_binding=True, concurrent_job_deduplication=True,
                        withdrawn_goal_cannot_execute=True, uncertain_restart_inert=True,
                        project_scope_denials=True, real_contained_verification=True,
                        providers_invoked=False, production_connected=False)
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
