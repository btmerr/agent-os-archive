"""Native owner instructions survive authorization barriers and restart.

Every graph, journal, job, and authorization lives in disposable PostgreSQL.
Only the Brain and Oracle providers are scripted; no real model is invoked.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from agentos.brain import OperatorBrain
from agentos.brain_driver import BrainDriver, prepare_operator_driver
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import ScriptedOracleTransport
from tests.native_case import NativeCase
from tests.support import load_scaled, wait_until
from tests.support_brain import ScriptedTransport, proposal
from tests.test_submit_spec import _git, _spec


class BrainContinuationNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='native-brain-continuation-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Disposable operator fixture\n')
        _git(self.repo, 'add', 'README.md')
        _git(self.repo, 'commit', '-m', 'Fixture')
        self.host = self.identities.host(self.scope.workspace, 'disposable continuation host')
        self.blobs = BlobStore(self.root / 'blobs')
        self.provider = ScriptedTransport(engine_id='brain-fixture')
        self.planner = ScriptedOracleTransport([{'kind': 'proposal', 'text': 'Ready',
                                                'mission': _spec()}])
        self._runtime()
        self.first = self.service.queue_idea('Document the first fixture', str(self.repo), 'brian')['id']
        self.second = self.service.queue_idea('Document the independent fixture', str(self.repo), 'brian')['id']
        self.brain.nudge(f'Plan the existing Ideas {self.first} and {self.second}.')

    def _runtime(self):
        graph = ProjectGraph(self.database, self.scope, self.project, blobs=self.blobs)
        self.service = MissionService(graph, state_root=self.root / 'state',
            oracle_transports={'brain-fixture': self.provider, 'stub': self.planner},
            engines={'stub': object()}, persistence=PostgresServicePersistence(
                graph, host=self.host, notification_channels=[], blobs=self.blobs))
        self.addCleanup(self.service.notifier.close)
        self.jobs = Jobs().bind(self.service)
        self.addCleanup(self.jobs.close)
        self.graph = graph
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)

    def _restart(self):
        self.brain.retire_generation()
        self.jobs.close()
        self.service.notifier.close()
        self._runtime()

    def _request(self, idea):
        return proposal('plan_queued', {'idea_id': idea, 'engine': 'stub'}, ask_first=True)

    def _authorization(self):
        self.provider.responses.append(self._request(self.first))
        self.brain.conversational_intent('Plan the first scoped Idea.', mode='follow_up')
        waiting = self.brain.run_progress_turn()
        self.assertEqual(waiting['status'], 'awaiting_human', waiting)
        self.assertEqual(self.jobs.snapshot(), [])
        return waiting['decision_id']

    def _answer(self, decision_id, choice):
        return self.service.answer_decision(decision_id=decision_id, choice=choice,
            approver=str(self.scope.principal), channel='browser')

    def _children(self, turn_id):
        return [node for _, node in self.graph.neighbors(turn_id, edge_type='derived_from', direction='in')]

    def _finish_job(self):
        self.assertTrue(wait_until(lambda: any(row['status'] in {'done', 'error'} for row in self.jobs.snapshot()), timeout=30))
        jobs = self.jobs.snapshot()
        self.assertEqual(len(jobs), 1, jobs)
        job = self.jobs.get(jobs[0]['job_id'])
        self.assertEqual(job['status'], 'done', job)
        self.assertIsNotNone(job['started_at'])
        self.assertEqual(job['request']['actor'], str(self.scope.principal))
        self.assertEqual(job['request']['idea_id'], self.first)
        self.assertEqual(job['result']['state'], 'SPEC_READY')
        self.assertEqual(len(self.planner.calls), 1)
        return job

    def test_answered_authorization_starts_real_job_before_later_instruction_after_restart(self):
        decision = self._authorization()
        later = self.brain.conversational_intent('Then inspect the independent Idea.', mode='follow_up')['turn_id']
        self.provider.responses.append(proposal('report_only', {'message': 'The independent Idea is still queued.'}))
        self._answer(decision, 'authorize')
        self._restart()
        self.assertTrue(prepare_operator_driver(self.brain, Mock()))
        calls = len(self.provider.calls)
        resumed = self.brain.run_progress_turn()
        self.assertEqual(resumed['status'], 'acted', resumed)
        self.assertEqual(len(self.provider.calls), calls, 'Authorization settlement must precede another model turn')
        self.assertEqual(self.brain._pending_conversation().id, later)
        self.assertFalse(self._children(later), 'The pending instruction was consumed before its action could run')
        self.assertTrue(resumed.get('_continue'), resumed)
        self._finish_job()
        continued = self.brain.run_progress_turn()
        self.assertEqual(continued['status'], 'reported', continued)
        self.assertIn('independent Idea', self.provider.calls[-1]['prompt'])
        self.assertIsNone(self.brain._pending_conversation())

    def test_unanswered_barrier_defers_once_and_releases_independent_instruction_after_rejection(self):
        decision = self._authorization()
        later = self.brain.conversational_intent('Plan the second Idea after this decision is resolved.', mode='follow_up')['turn_id']
        self.provider.responses.append(self._request(self.second))
        held = self.brain.run_progress_turn()
        self.assertFalse(held.get('_continue'), held)
        calls = len(self.provider.calls)
        children = self._children(later)
        self.assertTrue(children, 'The hold must be durable')
        self.assertFalse(any(node.payload.get('status') == 'success' for node in children), children)
        deferred = [node for node in children if node.payload.get('kind') == 'operator_brain.chat_reply']
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0].payload['status'], 'deferred')
        self.assertFalse(deferred[0].payload['effect'])
        self.assertEqual(deferred[0].payload['blocked_by_authorizations'], [decision])
        self._restart()
        self.assertIsNone(self.brain._pending_conversation(), 'An unchanged unresolved barrier must suppress retries')
        repeated = self.brain.run_progress_turn()
        self.assertEqual(len(self.provider.calls), calls, 'An unchanged barrier caused a provider busy loop')
        self.assertFalse(repeated.get('_continue'), repeated)
        self.assertEqual(self.jobs.snapshot(), [])
        self._answer(decision, 'reject')
        self.provider.responses.append(self._request(self.second))
        settled = self.brain.run_progress_turn()
        self.assertEqual(settled['status'], 'rejected', settled)
        self.assertTrue(settled.get('_continue'), settled)
        self.assertEqual(self.brain._pending_conversation().id, later)
        resumed = self.brain.run_progress_turn()
        self.assertEqual(resumed['status'], 'awaiting_human', resumed)
        new_decision = self.graph.require(resumed['decision_id'])
        self.assertEqual(new_decision.payload['target']['idea_id'], self.second)
        self.assertNotEqual(new_decision.id, decision)
        self.assertEqual(len(self.provider.calls), calls + 1)
        self.assertEqual(self.jobs.snapshot(), [], 'Rejecting the first authorization must not authorize the second')

    def test_resident_driver_starts_authorized_job_and_resumes_follow_up_without_another_wake(self):
        decision = self._authorization()
        later = self.brain.conversational_intent('Inspect the remaining independent Idea.', mode='follow_up')['turn_id']
        self.provider.responses.extend([
            proposal('report_only', {'message': 'The independent Idea remains queued.'}) for _ in range(5)])
        self._answer(decision, 'authorize')
        self._restart()
        # Startup and the durable continuation must drive both turns. A
        # short monitor interval could mask a missing continuation wake.
        driver = BrainDriver(self.brain, interval=3600, monitor=False,
            startup_check=lambda: prepare_operator_driver(self.brain, driver))
        finished, release = Event(), Event()
        record = driver._record

        def record_finished_turn(value):
            record(value)
            if value.get('status') == 'reported' and value.get('conversation_id') == later:
                # The chat Event precedes post-action sensing and checkpoint
                # publication. Stop only after that entire turn has drained,
                # before the driver can start another observation.
                finished.set()
                if not release.wait(load_scaled(300)):
                    raise AssertionError('Fixture did not release the completed driver turn')

        with patch.object(driver, '_record', side_effect=record_finished_turn):
            driver.start()
            try:
                wait_until(finished.is_set,
                    describe='Resident driver did not finish the authorized follow-up turn',
                    evidence=driver.last)
                self._finish_job()
            finally:
                driver.stop()
                release.set()
                driver.join(timeout=load_scaled(5))
        self.assertFalse(driver.is_alive())
        self.assertEqual(len([node for node in self._children(later)
                              if node.payload.get('status') == 'success']), 1)
        self.assertGreaterEqual(len(self.provider.calls), 2)

    def test_paused_goal_still_fences_answered_authorization_and_pending_instruction(self):
        decision = self._authorization()
        self.brain.conversational_intent('Continue with the other Idea.', mode='follow_up')
        self._answer(decision, 'authorize')
        self.brain.conversational_intent('/pause')
        self._restart()
        calls = len(self.provider.calls)
        self.assertFalse(prepare_operator_driver(self.brain, Mock()))
        result = self.brain.run_progress_turn()
        self.assertEqual(result['status'], 'idle', result)
        self.assertEqual(result['goal_status'], 'paused')
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(len(self.provider.calls), calls)
