"""Durable Brain landing with real disposable Jobs, leases and delivery facts.

Only remote observations/gates/provider effects and model responses are stubs.
Native authorization, workflow, journal, claims, Jobs and delivery remain real.
"""

from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from unittest import mock

from agentos import brain_delegation
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage import landing_jobs
from tests.native_case import NativeCase
from tests.support import wait_until
from tests.support_brain import proposal
from tests import test_brain_maintenance as portable
from tests import test_brain_maintenance_native as native
from tests.test_submit_spec import _git


class BrainLandingNativeTest(NativeCase):
    prepare = portable.MaintenanceAssertions.prepare
    spec = portable.MaintenanceAssertions.spec
    grant = portable.MaintenanceAssertions.grant
    bind = portable.MaintenanceAssertions.bind
    delivered = native.MaintenanceNativeTest.delivered
    landing_fixture = native.MaintenanceNativeTest.landing_fixture
    landing_retries = native.MaintenanceNativeTest.landing_retries
    attempt_history = native.MaintenanceNativeTest.attempt_history

    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(TemporaryDirectory(prefix='async-landing-')))
        self.repo = root / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Async landing fixture\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'Initial')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=BlobStore(root / 'blobs'))
        persistence = PostgresServicePersistence(self.graph, notification_channels=[], blobs=self.graph.blobs,
            host=self.identities.host(self.scope.workspace, 'native async fixture'))
        self.service = MissionService(self.graph, state_root=root / 'state', persistence=persistence,
                                      engines={}, oracle_transports={})
        self.addCleanup(self.service.notifier.close)
        self.owner = str(self.scope.principal)
        self.prepare()
        self.completions, self.completion_lock = {}, Lock()
        self.jobs = self.bound_jobs()
        self.brain.jobs = self.jobs
        # New bound services reuse the real settings-backed merge grant. This
        # fixture replaces its remote authority lookup, never owner authority.
        self.enterContext(mock.patch('agentos.merge_grant.MergeGrantAuthority.automatic', return_value={
            'active': True, 'granted_by': self.owner, 'scope': 'fixture', 'repos': ['fixture/repo']}))

    def admitted(self, result):
        events = self.graph.events_with_kind_prefix(kind_prefix='operator_brain.action',
            payload_equals={'action': 'land', 'outcome': 'admitted'}, creator=self.brain.actor, limit=20)
        self.assertTrue(events, result)
        event = events[0]
        return event, self.jobs.get(event.payload['result']['job_id'])

    def finished(self, identity):
        wait_until(self.completion_event(identity).is_set,
            describe=f'Native Job {identity} worker did not complete',
            evidence=lambda: self.completion_evidence(identity))
        job = self.jobs.get(identity)
        self.assertIsNotNone(job, 'Completed worker has no durable native Job')
        if job['status'] == 'queued':
            from agentos.storage.landing_continuation import schedule
            self.assertIsNotNone(schedule(job['attempts'][-1]['retry_reason']),
                'Worker exited without a terminal native outcome or durable continuation: ' + str(job))
        else:
            self.assertIn(job['status'], {'done', 'error'}, 'Worker exited without a terminal native outcome: ' + str(job))
        return job

    def completion_event(self, identity):
        with self.completion_lock:
            return self.completions.setdefault(identity, Event())

    def bound_jobs(self):
        jobs = Jobs().bind(self.service)
        run = jobs._run
        def observed_run(identity, claim):
            finished = self.completion_event(identity)
            try:
                return run(identity, claim)
            finally:
                # Observe only: the real leased worker still owns all state,
                # failure recording and registry cleanup before this signal.
                finished.set()
        jobs._run = observed_run
        self.addCleanup(jobs.close)
        return jobs

    def completion_evidence(self, identity):
        from agentos.brain_gate import redact_diagnostics
        job = self.jobs.get(identity) or {}
        mission = (job.get('association') or {}).get('id')
        with self.graph.database.read_snapshot(self.scope) as conn:
            tx = landing_jobs.GraphStore(conn, self.scope, self.project, project_only=True)
            fact = landing_jobs.attempts.latest(tx, mission) if mission else None
        body = fact['payload'] if fact else {}
        workers = 'registry_busy'
        if self.jobs._launch_lock.acquire(blocking=False):
            try:
                workers = [worker.name for worker in self.jobs._workers if worker.is_alive()]
            finally:
                self.jobs._launch_lock.release()
        return redact_diagnostics({'job_id': identity,
            'job': {key: job.get(key) for key in ('kind', 'status', 'version', 'elapsed_seconds', 'error')},
            'delivery': {key: body.get(key) for key in ('phase', 'gate_id', 'receipt_id', 'observation_id')},
            'workers': workers})

    def queued(self):
        with mock.patch.object(self.jobs, 'launch'):
            return self.admitted(self.brain.step())

    def run_job(self, job):
        self.completion_event(job['job_id']).clear()
        self.jobs.launch(job['job_id'])
        return self.finished(job['job_id'])

    def test_authorization_status_uses_indexed_action_documents_with_legacy_fallback(self):
        provenance = {'creator': self.brain.actor}
        metrics = self.database.query_metrics
        for fallback in (False, True):
            with self.subTest(fallback=fallback), (
                mock.patch('agentos.storage.query_documents.available', return_value=False)
                if fallback else nullcontext()
            ), mock.patch.object(metrics, 'label', wraps=metrics.label) as captured:
                def lookup(identity):
                    return self.graph.authorization_status(identity,
                        authorization_kind='operator_brain.authorization',
                        action_kind='operator_brain.action', creator=self.brain.actor)

                self.assertIsNone(lookup('01MISSING00000000000000000'))
                decision = self.graph.put_node('Decision', {'kind': 'operator_brain.authorization'}, provenance)
                pending = lookup(decision.id)
                self.assertEqual(pending['status'], 'pending')
                self.assertEqual(pending['decision'].id, decision.id)
                self.assertIsNone(pending['answer'])
                self.assertIsNone(pending['action'])
                answer = self.graph.put_node('Answer', {'choice': 'withdrawn'}, provenance)
                self.graph.put_edge(answer.id, decision.id, 'answers')
                withdrawn = lookup(decision.id)
                self.assertEqual(withdrawn['status'], 'withdrawn')
                self.assertEqual(withdrawn['answer'].id, answer.id)

                second = self.graph.put_node('Decision', {'kind': 'operator_brain.authorization'}, provenance)
                payload = {'kind': 'operator_brain.action', 'authorization_id': second.id}
                self.graph.put_node('Event', payload, {'creator': 'another-creator'})
                foreign = lookup(second.id)
                self.assertEqual(foreign['status'], 'pending')
                self.assertIsNone(foreign['action'])
                action = self.graph.put_node('Event', payload, provenance)
                self.graph.put_node('Event', payload, provenance)
                executed = lookup(second.id)
                self.assertEqual(executed['status'], 'executed')
                self.assertEqual(executed['action'].id, action.id)
                self.assertEqual(lookup(decision.id)['status'], 'withdrawn')

                actions = [call.args[0].split("UNION ALL (SELECT 'action',n.*", 1)[1]
                           for call in captured.call_args_list
                           if "UNION ALL (SELECT 'action',n.*" in str(call.args[0])]
                self.assertTrue(actions)
                for sql in actions:
                    self.assertIn('n.source_order>d.source_order', sql)
                    if fallback:
                        self.assertNotIn('query_kind', sql)
                        self.assertIn("convert_from(n.payload,'UTF8')::jsonb->>'kind'=%s", sql)
                        self.assertIn("convert_from(n.payload,'UTF8')::jsonb->>'authorization_id'=d.id", sql)
                        self.assertIn("convert_from(n.provenance,'UTF8')::jsonb->>'creator'=%s", sql)
                    else:
                        self.assertIn('n.query_kind=md5(%s)', sql)
                        self.assertIn("n.query_payload->>'kind'=%s", sql)
                        self.assertIn("n.query_payload->>'authorization_id'=d.id", sql)
                        self.assertIn("n.query_provenance->>'creator'=%s", sql)
                        self.assertNotIn('convert_from', sql)

    def test_admission_returns_while_gate_waits_and_disjoint_report_runs(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            entered, release = Event(), Event()
            remote = self.service.remote_factory(self.repo)
            gate = remote.prospective_deploy_gate
            def held_gate(*args, **kwargs):
                entered.set()
                if not release.wait(15):
                    raise AssertionError('test failed to release gate')
                return gate(*args, **kwargs)
            remote.prospective_deploy_gate = held_gate
            self.addCleanup(release.set)
            event, job = self.admitted(self.brain.step())
            self.assertTrue(entered.wait(10), self.jobs.get(job['job_id']))
            self.assertEqual(job['request']['actor'], self.owner)
            self.assertEqual(job['request']['delegated_by'], 'operator-brain')
            self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
            batch = brain_delegation.goal_ratification_batch(self.graph, goal=self.brain._active_intent_node(),
                brain_epoch=2, actor=self.brain.actor, owner_actors={self.owner})
            self.assertEqual([item['action_event_id'] for item in batch['effects']], [event.id])
            self.assertIsNone(batch['effects'][0]['mission_id'])
            state_view, _ = self.brain.sense()
            self.assertEqual(state_view['landing_jobs'][0]['status'], 'running')
            self.assertFalse(any(j['kind'] == 'land' for j in state_view['planning_jobs']))
            second = self.brain.step()
            self.assertIn(job['job_id'], str(second), second)
            self.assertEqual(len(self.jobs.snapshot()), 1)
            report = self.brain._execute(proposal(), source=event.id)
            self.assertEqual(report['status'], 'reported', report)
            release.set()
            done = self.finished(job['job_id'])
            self.assertEqual(done['status'], 'done', done)
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(brain_delegation._effect_mission(self.graph, event).id, self.core['mission_id'])

    def test_queued_pause_is_settled_no_effect_and_resume_admits_fresh_request(self):
        with self.landing_retries() as (state, _card):
            event, job = self.queued()
            self.brain.conversational_intent('/pause')
            done = self.run_job(job)
            self.assertEqual(done['status'], 'done', done)
            self.assertTrue(done['result']['no_effect'], done)
            self.assertEqual(state['calls'], [])
            self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
            self.brain.conversational_intent('/resume')
            state['mode'] = 'green'
            _event, fresh = self.admitted(self.brain.step())
            self.assertNotEqual(fresh['job_id'], job['job_id'])
            self.assertTrue(self.finished(fresh['job_id'])['result']['merged'])
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
            batch = brain_delegation.goal_ratification_batch(self.graph, goal=self.brain._active_intent_node(),
                brain_epoch=2, actor=self.brain.actor, owner_actors={self.owner})
            self.assertEqual([item['action_event_id'] for item in batch['effects']], [_event.id])
            self.assertEqual(batch['effects'][0]['mission_id'], self.core['mission_id'])
            self.assertIsNotNone(self.graph.get(event.id), 'No-effect history is retained')

    def assert_refused_before_gate(self, change):
        with self.landing_retries() as (state, card):
            _event, job = self.queued()
            change(card, job)
            done = self.run_job(job)
            self.assertEqual(done['status'], 'done', done)
            self.assertTrue(done['result']['no_effect'], done)
            self.assertEqual(state['calls'], [])
            self.assertEqual(self.attempt_history(), [])
            self.assertFalse(any(n.payload.get('delivery_attempt') for n in self.graph.nodes_of_type('Answer')))

    def test_revoked_queued_grant_has_no_delivery_effect(self):
        self.assert_refused_before_gate(lambda card, _job:
            self.brain.conversational_intent('/revoke-maintenance ' + card.id))

    def test_superseded_goal_has_no_delivery_effect(self):
        self.assert_refused_before_gate(lambda _card, _job: self.brain.nudge('A separate owner assignment'))

    def test_changed_workflow_version_has_no_delivery_effect(self):
        self.assert_refused_before_gate(lambda _card, _job:
            self.advance(self.core['mission_id'], ('RECOMPOSE_BLOCKED', 'verification_failed', 'new independent finding'),
                         run_id=self.core['mission_id'] + '-run'))

    def test_changed_pull_request_binding_has_no_delivery_effect(self):
        def change(_card, job):
            run = job['request']['binding']['run_id']
            old = self.graph.require(job['request']['binding']['pr_id'])
            extra = self.graph.put_node('PullRequest', {**dict(old.payload), 'head_commit': 'e' * 40}, {'creator': 'fixture'})
            self.graph.put_edge(run, extra.id, 'delivered_as')
        self.assert_refused_before_gate(change)

    def test_failed_atomic_admission_leaves_no_claim_or_job(self):
        with self.landing_retries() as (state, _card):
            accept = self.jobs.store.accept_locked
            def crash(*args, **kwargs):
                accept(*args, **kwargs)
                raise RuntimeError('fixture admission stopped before commit')
            with mock.patch.object(self.jobs.store, 'accept_locked', side_effect=crash):
                result = self.brain.step()
            self.assertFalse(self.jobs.snapshot(), result)
            claims = self.graph.events_with_kind_prefix(kind_prefix='operator_brain.effect_claimed',
                payload_equals={'mission_id': self.core['mission_id']}, creator=self.brain.actor, limit=100)
            self.assertFalse(claims, claims)
            self.assertEqual(state['calls'], [])
            _event, job = self.queued()
            self.assertEqual(job['status'], 'queued')

    def test_duplicate_admission_after_registry_restart_launches_same_job(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            _event, first = self.queued()
            self.jobs.close()
            self.jobs = self.bound_jobs()
            self.brain.jobs = self.jobs
            _event, again = self.admitted(self.brain.step())
            self.assertEqual(first['job_id'], again['job_id'])
            self.assertTrue(self.finished(again['job_id'])['result']['merged'])
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(len(self.jobs.snapshot()), 1)

    def test_concurrent_duplicate_admission_has_one_claim_job_and_delivery(self):
        from agentos.brain import OperatorBrain
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            item = {**proposal('land', {'mission_id': self.core['mission_id']}),
                'mission_id': self.core['mission_id'], 'world_digest': 'fixture-observed',
                'mission_version': self.service.operator_mission_version(self.core['mission_id'])}
            _classification, trust = self.brain._trust_provenance(item, observed_world_digest='fixture-observed')
            source = self.brain._event('operator_brain.decision', {'standing_intent_id': self.brain._active_intent_node().id,
                'repo_root': self.brain.repo_root, **item, **trust}, self.brain._active_intent_node().id)
            other_jobs = self.bound_jobs()
            second = OperatorBrain(self.service, self.repo, jobs=other_jobs)
            results = []
            threads = [Thread(target=lambda brain=brain: results.append(brain._execute(item,
                source=source.id, trust_provenance=trust))) for brain in (self.brain, second)]
            with mock.patch.object(self.jobs, 'launch'), mock.patch.object(other_jobs, 'launch'):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
                    self.assertFalse(thread.is_alive())
            handles = [result['result']['job_id'] for result in results]
            self.assertEqual(len(handles), 2, results)
            self.assertEqual(handles[0], handles[1])
            done = self.run_job(self.jobs.get(handles[0]))
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_operational_wait_retains_request_but_completed_red_does_not_retry(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _first_event, first = self.admitted(self.brain.step())
            waiting = self.finished(first['job_id'])
            self.assertEqual(waiting['status'], 'queued', waiting)
            self.assertEqual(waiting['attempt'], 2)
            state['mode'] = 'red'
            self.completion_event(first['job_id']).clear()
            self.jobs.reconcile()
            stopped = self.finished(first['job_id'])
            self.assertEqual(stopped['status'], 'done', stopped)
            self.assertTrue(stopped['result']['no_effect'], stopped)
            self.assertEqual(stopped['view']['blocker']['reason'], 'canonical_gate_failed')
            self.assertEqual(stopped['view']['blocker']['failed_modules'], ['fixture.test_failure'])
            self.assertTrue(stopped['view']['blocker']['receipt_id'])
            before = len(self.jobs.snapshot())
            self.brain.step()
            self.assertEqual(len(self.jobs.snapshot()), before)
            self.assertEqual(state['calls'], ['gate', 'gate'])

    def test_unknown_issued_effect_cannot_reconcile_retry_or_readmit(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'unknown'
            event, job = self.admitted(self.brain.step())
            failed = self.finished(job['job_id'])
            self.assertEqual(failed['status'], 'error', failed)
            self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
            self.assertFalse(landing_jobs.non_effect_admission(self.graph, event))
            with self.assertRaisesRegex(Exception, 'landing_outcome_unsettled'):
                self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'])
            with self.assertRaisesRegex(Exception, 'landing_requires_fresh_request'):
                self.jobs.retry(job['job_id'], expected_version=failed['version'])
            self.brain.step()
            self.assertEqual(len(self.jobs.snapshot()), 1)
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_expired_job_before_handler_reconciles_without_replay_then_fresh_land(self):
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'], lease_seconds=1)
            self.assertTrue(wait_until(lambda: self.jobs.store.expire(self.scope, self.project), timeout=5))
            failed = self.jobs.get(job['job_id'])
            with self.assertRaisesRegex(Exception, 'reconciliation_ineligible'):
                self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'] - 1)
            observed = self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'])
            self.assertFalse(observed['work_launched'])
            self.assertTrue(observed['result']['no_effect'])
            self.assertEqual(state['calls'], [])
            self.assertEqual(self.jobs.reconcile_job(job['job_id'], expected_version=failed['version']), observed)
            state['mode'] = 'green'
            _event, next_job = self.admitted(self.brain.step())
            self.assertNotEqual(job['job_id'], next_job['job_id'])
            self.assertTrue(self.finished(next_job['job_id'])['result']['merged'])

    def test_owner_role_removed_while_queued_refuses_without_provider(self):
        def change(_card, _job):
            self.admin.execute('UPDATE agentos.memberships SET role=%s WHERE workspace_id=%s '
                'AND project_id=%s AND principal_id=%s', ('writer', self.scope.workspace, self.project, self.scope.principal))
        self.assert_refused_before_gate(change)

    def test_pause_during_gate_preserves_no_effect_but_never_pushes(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            remote = self.service.remote_factory(self.repo)
            gate = remote.prospective_deploy_gate
            def pause_after_gate(*args, **kwargs):
                verdict = gate(*args, **kwargs)
                self.brain.conversational_intent('/pause')
                return verdict
            remote.prospective_deploy_gate = pause_after_gate
            _event, job = self.admitted(self.brain.step())
            done = self.finished(job['job_id'])
            self.assertTrue(done['result']['no_effect'], done)
            self.assertEqual(state['calls'], ['gate'])
            self.assertNotIn('issued', [row['phase'] for row in self.attempt_history()])

    def test_restart_after_reserve_only_reconciles_then_new_request_uses_existing_fence(self):
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            claimed = self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'])
            reserve = landing_jobs.attempts.reserve
            def interrupted_reservation(*args, **kwargs):
                reserve(*args, **{**kwargs, 'lease_seconds': 1})
                # The native reservation and Answer committed. Stop before
                # later work can turn the expiry fixture into a speed test.
                raise SystemExit('fixture process stopped after reservation')
            with mock.patch.object(landing_jobs.attempts, 'reserve', side_effect=interrupted_reservation):
                with self.assertRaises(SystemExit):
                    self.jobs.worker.run_claimed(job['job_id'], claimed)
            # Its renewal thread has drained. Shorten only this interrupted
            # claim via the native lease API; the next worker keeps its normal lease.
            self.jobs.store.renew(self.scope, self.project, job['job_id'], claimed['token'], lease_seconds=1)
            self.assertEqual(self.attempt_history()[-1]['phase'], 'reserved')
            self.assertTrue(wait_until(lambda: self.jobs.store.expire(self.scope, self.project), timeout=5))
            failed = self.jobs.get(job['job_id'])
            self.assertTrue(wait_until(lambda: not self._delivery_lease_alive(), timeout=5))
            observed = self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'])
            self.assertTrue(observed['result']['no_effect'])
            self.assertEqual(state['calls'], [])
            state['mode'] = 'green'
            _event, fresh = self.admitted(self.brain.step())
            self.assertNotEqual(job['job_id'], fresh['job_id'])
            self.assertTrue(self.finished(fresh['job_id'])['result']['merged'])
            self.assertEqual(state['calls'], ['gate', 'push'])

    def _delivery_lease_alive(self):
        with self.graph.transaction() as tx:
            return landing_jobs.attempts.in_progress(tx, self.core['mission_id'])['lease_alive']

    def test_lost_job_lease_after_gate_never_reaches_provider(self):
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            state['mode'] = 'green'
            remote = self.service.remote_factory(self.repo)
            gate = remote.prospective_deploy_gate
            claimed = self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'])
            def fence_after_gate(*args, **kwargs):
                verdict = gate(*args, **kwargs)
                self.jobs.store.finish(self.scope, self.project, job['job_id'], claimed['token'],
                                       error_code='worker_outcome_unknown')
                return verdict
            remote.prospective_deploy_gate = fence_after_gate
            with self.assertRaises(Exception):
                self.jobs.worker.run_claimed(job['job_id'], claimed)
            self.assertEqual(state['calls'], ['gate'])
            self.assertEqual(self.jobs.get(job['job_id'])['status'], 'error')
            self.assertNotIn('issued', [row['phase'] for row in self.attempt_history()])

    @contextmanager
    def interrupted_job_finish(self):
        finish = self.jobs.worker.jobs.finish
        def stopped(*args, **kwargs):
            if kwargs.get('result') is not None:
                raise RuntimeError('fixture stopped after merge receipt before Job finish')
            return finish(*args, **kwargs)
        with mock.patch.object(self.jobs.worker.jobs, 'finish', side_effect=stopped):
            yield

    @contextmanager
    def recorded_merge_with_lost_job_result(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            event, job = self.queued()
            with self.interrupted_job_finish():
                failed = self.run_job(job)
            self.assertEqual(failed['status'], 'error', failed)
            yield state, event, job, failed

    def test_merge_recorded_before_job_finish_is_reconciled_without_second_push(self):
        with self.recorded_merge_with_lost_job_result() as (state, event, job, failed):
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED')
            self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
            evidence = self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'])
            self.assertTrue(evidence['result']['merged'])
            self.assertFalse(evidence['work_launched'])
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(brain_delegation._effect_mission(self.graph, event).id, self.core['mission_id'])

    def test_native_history_verifies_job_origin_and_rejects_malformed_foreign_or_lost_binding(self):
        from dataclasses import replace
        from agentos.storage import job_history, journal
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            _event, job = self.queued()
            # This case verifies durable history, not background scheduling.
            # Run the accepted request through the actual leased native worker.
            self.jobs.worker.run(job['job_id'], expected_version=job['version'])
            done = self.jobs.get(job['job_id'])
            self.assertTrue(done['result']['merged'], done)
            verified = journal.verified_envelope
            concurrent = []
            def publish_during_read(*args, **kwargs):
                if not concurrent:
                    concurrent.append(self.graph.put_node('Event', {'kind': 'fixture.concurrent_observation'},
                                                          {'creator': 'fixture'}).id)
                return verified(*args, **kwargs)
            with self.admin.transaction():
                self.admin.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                self.assertTrue(landing_jobs.attempts.verify(self.admin, self.scope.workspace)['equal'])
                self.assertTrue(job_history.comparison(self.admin, self.scope.workspace)['equal'])
                with mock.patch.object(journal, 'verified_envelope', side_effect=publish_during_read):
                    self.assertTrue(journal.verify(self.admin, self.scope.workspace)['healthy'])
                facts = list(journal.envelopes(self.admin, self.scope.workspace, landing_jobs.attempts.KIND))
            self.assertEqual(len(concurrent), 1)
            self.assertIsNotNone(self.graph.get(concurrent[0]))
            self.assertGreaterEqual(len(facts), 3)
            self.assertTrue(all('landing_job_id' not in fact['payload'] for fact in facts),
                            'Older delivery history readers must accept the unchanged payload shape')
            original = landing_jobs.related
            for label, value in [('malformed', 123), ('foreign', 'f' * 24), ('omitted', None)]:
                with self.subTest(label=label):
                    def changed_origin(tx, identity, relation, direction='out'):
                        nodes = original(tx, identity, relation, direction)
                        if relation == 'answers' and nodes:
                            payload = dict(nodes[0].payload)
                            payload.pop('landing_job_id', None)
                            if value is not None:
                                payload['landing_job_id'] = value
                            nodes = [replace(nodes[0], payload=payload), *nodes[1:]]
                        return nodes
                    with mock.patch.object(landing_jobs, 'related', side_effect=changed_origin):
                        with self.graph.database.read_snapshot(self.scope) as conn:
                            tx = landing_jobs.GraphStore(conn, self.scope, self.project, project_only=True)
                            with self.assertRaisesRegex(Exception, 'landing_completion_unproven'):
                                landing_jobs.completed(tx, done['request'])

    def test_conversation_landing_uses_observed_grant_without_changing_action_authorization_fields(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            item = proposal('land', {'mission_id': self.core['mission_id']})
            _classification, trust = self.brain._trust_provenance(item, observed_world_digest='observed-conversation')
            goal = self.brain._active_intent_node()
            source = self.brain._event('operator_brain.decision', {**item, **trust,
                'standing_intent_id': goal.id, 'state_digest': 'observed-conversation'}, goal.id)
            event, job = self.admitted(self.brain._execute(item, source=source.id, trust_provenance=trust))
            self.assertNotIn('mission_version', event.payload)
            self.assertEqual(event.payload['landing_binding']['world_digest'], 'observed-conversation')
            self.assertTrue(self.finished(job['job_id'])['result']['merged'])
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_exact_owner_answer_admits_without_a_maintenance_grant(self):
        with self.landing_retries() as (state, card):
            state['mode'] = 'green'
            self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            item = proposal('land', {'mission_id': self.core['mission_id']})
            item['ask_first'] = True
            _classification, trust = self.brain._trust_provenance(item, observed_world_digest='owner-observation')
            goal = self.brain._active_intent_node()
            source = self.brain._event('operator_brain.decision', {**item, **trust,
                'standing_intent_id': goal.id, 'state_digest': 'owner-observation'}, goal.id)
            pending = self.brain._escalate(item, source)
            decision = self.graph.require(pending['decision_id'])
            self.service.answer_decision(decision_id=decision.id, choice='authorize', approver=self.owner, channel='browser')
            _event, job = self.admitted(self.brain._resume_authorization(decision))
            self.assertTrue(self.finished(job['job_id'])['result']['merged'])
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_refused_owner_authorized_land_settles_the_authorization(self):
        # 2026-10-31: a land authorized at 18:47 was refused as stale after the
        # Build merged another way, and every later Brain step re-ran it.
        with self.landing_retries() as (state, card):
            state['mode'] = 'green'
            self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            item = proposal('land', {'mission_id': self.core['mission_id']})
            item['ask_first'] = True
            _classification, trust = self.brain._trust_provenance(item, observed_world_digest='owner-observation')
            goal = self.brain._active_intent_node()
            source = self.brain._event('operator_brain.decision', {**item, **trust,
                'standing_intent_id': goal.id, 'state_digest': 'owner-observation'}, goal.id)
            pending = self.brain._escalate(item, source)
            decision = self.graph.require(pending['decision_id'])
            self.service.answer_decision(decision_id=decision.id, choice='authorize', approver=self.owner, channel='browser')
            # The Build merged another way: the Mission claim refuses the land as stale.
            stale = {'effect': False, 'status': 'stale', 'mission_id': self.core['mission_id']}
            with mock.patch.object(self.service, 'claim_operator_brain_action', return_value=stale):
                refused = self.brain._resume_authorization(decision)
            self.assertEqual(refused['status'], 'stale', refused)
            event = self.graph.require(refused['event_id'])
            self.assertEqual(event.payload['report'], 'Landing admission was refused by the existing Mission claim.')
            self.assertEqual(event.payload['authorization_id'], decision.id)
            settled = self.graph.authorization_status(
                decision.id, authorization_kind='operator_brain.authorization',
                action_kind='operator_brain.action', creator=self.brain.actor)
            self.assertEqual(settled['status'], 'executed')
            again = self.brain._resume_authorization(decision)
            self.assertEqual(again['status'], 'idle', again)
            self.assertEqual(again['event_id'], event.id)
            self.assertEqual(state['calls'], [])

    def test_different_native_principal_cannot_run_another_owners_admission(self):
        from agentos.storage.database import Scope
        from agentos.storage.planning_worker import PlanningWorker
        from functools import partial
        from agentos.storage.job_service import invoke
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            owner = self.identities.principal(self.scope.workspace,
                self.identities.person(self.scope.workspace, 'another owner'), provider='fixture', subject='other owner')
            self.identities.membership(self.scope.workspace, self.project, owner, 'owner')
            scope = Scope(self.scope.workspace, owner)
            worker = PlanningWorker(self.database, self.graph.blobs, scope, self.project,
                handlers={'land': partial(invoke, self.service, 'land')},
                stream_root=self.service.state_root / 'foreign-streams')
            result = worker.run(job['job_id'], expected_version=job['version'])
            self.assertTrue(result['no_effect'])
            self.assertEqual(result['reason'], 'storage.landing_principal_changed')
            self.assertEqual(state['calls'], [])
            self.assertEqual(self.attempt_history(), [])

    def claim_assessment(self):
        from agentos.brain_landing import assess_claims
        from agentos.intent_trace import resolve_planning_conversation
        mission = self.graph.require(self.core['mission_id'])
        row = {'mission_id': mission.id, 'version': self.service.operator_mission_version(mission.id),
               'conversation_id': resolve_planning_conversation(self.graph, mission).id}
        board = {'missions': [row]}
        # A read snapshot rejects domain writes. Check the journal as well,
        # so accidental claim consumption cannot be hidden by the result.
        with self.graph.database.read_snapshot(self.scope) as conn:
            before = conn.execute('SELECT position FROM journal_heads WHERE workspace_id=%s',
                                  (self.scope.workspace,)).fetchone()['position']
            assess_claims(self.brain, board)
        with self.graph.database.read_snapshot(self.scope) as conn:
            after = conn.execute('SELECT position FROM journal_heads WHERE workspace_id=%s',
                                 (self.scope.workspace,)).fetchone()['position']
        self.assertEqual(before, after)
        return row['observed_claim_assessment']

    def test_historical_refusal_is_superseded_by_observed_claims_and_model_selects_scoped_reply(self):
        import json
        from agentos.oracle.transport import OracleTurn
        from tests.factories import ScriptedOracleTransport
        from tests.test_submit_spec import _spec
        with self.landing_retries() as (state, _card):
            self.brain.jobs = None  # Retain genuine legacy synchronous episodes.
            claims = native.MaintenanceNativeTest.busy_then_red(self, state)
            state['action'] = 'reply'
            with mock.patch.object(brain_delegation, 'settled_land_allows', return_value=False):
                refused = self.brain.step()
            self.assertIn('duplicate', str(refused))
            observed = self.claim_assessment()
            self.assertEqual(observed['reply']['status'], 'not_blocked_by_claims')
            self.assertEqual(observed['land']['blocking_claim_ids'], [claims[1].id])
            self.assertEqual([entry['claim_id'] for entry in observed['claims']], [c.id for c in claims])
            for entry in observed['claims']:
                evidence = entry['settlement']
                self.assertEqual(self.graph.require(evidence['outcome_event_id']).payload['action'], 'land')
                self.assertEqual(self.graph.require(evidence['gate_id']).type, 'Receipt')
                self.assertTrue(evidence['inspection'])
            test = self
            class Model:
                engine_id = 'claude'
                def run_turn(self, **request):
                    request['on_launch']()
                    context = next(json.loads(line) for line in request['prompt'].splitlines()
                                   if line.startswith('{') and '"state_digest"' in line and '"state"' in line)
                    actions = []
                    for row in context['state']['missions']:
                        if not row.get('attention_worthy'):
                            continue
                        chosen = proposal()
                        if row['mission_id'] == test.core['mission_id']:
                            assessment = row['observed_claim_assessment']
                            test.assertEqual(assessment['reply']['status'], 'not_blocked_by_claims')
                            test.assertEqual(assessment['land']['status'], 'blocked_by_claims')
                            chosen = proposal('reply', {'conversation_id': assessment['conversation_id'],
                                'message': 'Correct the recorded native proof defect within the accepted scope and retain the reviewed candidate.'})
                        actions.append({**chosen, 'mission_id': row['mission_id'], 'mission_version': row['version']})
                    return OracleTurn('claude', 'claim-observation', json.dumps({'world_digest': context['state_digest'],
                        'mission_actions': actions, 'actions': []}), 1, '')
            self.service.transports['claude'] = Model()
            planner = ScriptedOracleTransport([{'kind': 'proposal', 'text': 'Scoped correction',
                'mission': _spec(goal='Correct retained native proof', writable_paths=self.core['mission']['writable_paths'],
                                 limits=self.core['mission']['limits'])}])
            self.service.transports['codex'] = planner
            self.brain.jobs = self.jobs
            with mock.patch.object(MissionService, '_planning_execution_engines', return_value={'claude', 'codex'}), \
                    mock.patch.object(self.brain, '_observe_for_turn', side_effect=AssertionError('No source inspection needed')):
                result = self.brain.step()
                jobs = self.jobs.snapshot()
                self.assertEqual(len(jobs), 1, result)
                done = self.finished(jobs[0]['job_id'])
            self.assertEqual(done['status'], 'done', done)
            self.assertEqual(done['result']['state'], 'SPEC_READY')
            self.assertNotEqual(done['result']['mission_id'], self.core['mission_id'])
            self.assertEqual(state['calls'], ['gate', 'gate'])
            self.assertEqual(len(planner.calls), 1)

    def settled_no_effect(self):
        """Explicit native owner settlement remains available beside continuation."""
        from agentos.storage import landing_continuation
        with mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            event, job = self.admitted(self.brain.step())
            waiting = self.finished(job['job_id'])
        claim = self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=waiting['version'])
        self.jobs.store.finish(self.scope, self.project, job['job_id'], claim['token'], error_code='worker_outcome_unknown')
        failed = self.jobs.get(job['job_id'])
        evidence = self.jobs.reconcile_job(job['job_id'], expected_version=failed['version'])
        self.assertTrue(evidence['result']['no_effect'])
        return event, self.jobs.get(job['job_id'])

    def test_async_no_effect_claim_assessment_uses_native_job_settlement(self):
        with self.landing_retries() as (state, _card):
            _event, job = self.settled_no_effect()
            assessment = self.claim_assessment()
            self.assertEqual(assessment['reply']['status'], 'not_blocked_by_claims')
            self.assertEqual(assessment['land']['status'], 'not_blocked_by_claims')
            proof = assessment['claims'][0]['settlement']
            self.assertEqual(proof['job_id'], job['job_id'])
            self.assertEqual(proof['admission_event_id'], _event.id)
            self.assertNotIn('outcome_event_id', proof)
            self.assertIn({'sense': 'planning_job', 'args': {'job_id': job['job_id']}}, proof['inspection'])
            self.assertEqual(state['calls'], ['gate'])

    def test_issued_unknown_job_remains_blocking_in_claim_assessment(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'unknown'
            _event, job = self.admitted(self.brain.step())
            self.assertEqual(self.finished(job['job_id'])['status'], 'error')
            observed = self.claim_assessment()
            self.assertIs(observed['delivery_in_flight'], True)
            self.assertEqual(observed['delivery_in_flight_meaning'],
                             'Land is refused until the delivery attempt settles.')
            for action in ('reply', 'land'):
                self.assertEqual(observed[action]['status'], 'blocked_by_claims')
            self.assertNotIn('settlement', observed['claims'][0])
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_no_delivery_attempt_has_no_in_flight_assessment(self):
        with self.landing_retries():
            self.assertEqual(self.attempt_history(), [])
            observed = self.claim_assessment()
            self.assertNotIn('delivery_in_flight', observed)
            self.assertNotIn('delivery_in_flight_meaning', observed)

    def test_merged_delivery_attempt_has_no_in_flight_assessment(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            _event, job = self.admitted(self.brain.step())
            self.assertTrue(self.finished(job['job_id'])['result']['merged'])
            observed = self.claim_assessment()
            self.assertNotIn('delivery_in_flight', observed)
            self.assertNotIn('delivery_in_flight_meaning', observed)

    def test_prior_reply_stays_blocking_in_claim_assessment(self):
        with self.landing_retries() as (_state, _card):
            self.service.claim_operator_brain_action(mission_id=self.core['mission_id'], action='reply',
                actor=self.brain.actor, world_digest='prior-world',
                mission_version=self.service.operator_mission_version(self.core['mission_id']))
            observed = self.claim_assessment()
            self.assertEqual(observed['reply']['status'], 'blocked_by_claims')
            self.assertEqual(observed['land']['status'], 'blocked_by_claims')
            self.assertEqual(observed['claims'][0]['action'], 'reply')

    def test_refused_cancel_is_released_in_claim_assessment(self):
        with self.landing_retries() as (_state, _card):
            version = self.service.operator_mission_version(self.core['mission_id'])
            claim = self.service.claim_operator_brain_action(mission_id=self.core['mission_id'], action='cancel',
                actor=self.brain.actor, world_digest='prior-world', mission_version=version)
            self.assertEqual(self.claim_assessment()['reply']['status'], 'blocked_by_claims')
            self.graph.put_node('Event', {'kind': 'operator_brain.action', 'action': 'cancel', 'status': 'failure',
                'mission_id': self.core['mission_id'], 'mission_version': version}, {'creator': self.brain.actor})
            observed = self.claim_assessment()
            self.assertEqual(observed['reply']['status'], 'not_blocked_by_claims')
            self.assertEqual(observed['land']['status'], 'not_blocked_by_claims')
            self.assertEqual(observed['claims'][0]['claim_id'], claim['claim_id'])
            self.assertEqual(observed['claims'][0]['released'], 'refused_without_effect')

    def test_answered_reply_is_released_in_claim_assessment(self):
        from datetime import datetime, timezone
        from agentos.intent_trace import resolve_planning_conversation
        with self.landing_retries() as (_state, _card):
            mission = self.graph.require(self.core['mission_id'])
            version = self.service.operator_mission_version(mission.id)
            claim = self.service.claim_operator_brain_action(mission_id=mission.id, action='reply',
                actor=self.brain.actor, world_digest='prior-world', mission_version=version)
            self.assertEqual(self.claim_assessment()['reply']['status'], 'blocked_by_claims')
            head = resolve_planning_conversation(self.graph, mission)
            now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
            later = self.graph.put_node('Conversation', {**head.payload, 'turns': [
                *head.payload.get('turns', []),
                {'role': self.brain.actor, 'kind': 'message', 'at': now, 'text': 'Correct the failure.'},
                {'role': 'oracle', 'kind': 'message', 'at': now, 'text': 'The cause is on main.'}]},
                {'creator': 'oracle'})
            self.graph.put_edge(later.id, head.id, 'supersedes')
            observed = self.claim_assessment()
            self.assertEqual(observed['reply']['status'], 'not_blocked_by_claims')
            self.assertEqual(observed['land']['status'], 'blocked_by_claims')
            self.assertEqual(observed['claims'][0]['claim_id'], claim['claim_id'])
            self.assertEqual(observed['claims'][0]['released_for_reply'], 'planner_answered')

    def assert_observed_clearance_cannot_authorize_changed_reply(self, change):
        with self.landing_retries() as (state, card):
            _event, job = self.settled_no_effect()
            assessment = self.claim_assessment()
            self.assertEqual(assessment['reply']['status'], 'not_blocked_by_claims')
            item = {**proposal('reply', {'conversation_id': assessment['conversation_id'],
                'message': 'Correct the exact recorded failure within the retained scope.'}),
                'mission_id': self.core['mission_id'], 'mission_version': assessment['mission_version'],
                'world_digest': 'fresh-assessment'}
            _classification, trust = self.brain._trust_provenance(item, observed_world_digest='fresh-assessment')
            self.assertIn('goal_delegation', trust)
            goal = self.brain._active_intent_node()
            source = self.brain._event('operator_brain.decision', {**item, **trust,
                'standing_intent_id': goal.id, 'state_digest': 'fresh-assessment'}, goal.id)
            if change == 'revoke':
                self.brain.conversational_intent('/revoke-maintenance ' + card.id)
                expected = 'grant_invalid'
            elif change == 'head':
                prior = self.graph.require(assessment['conversation_id'])
                head = self.graph.put_node('Conversation', {**dict(prior.payload),
                    'turns': [*prior.payload['turns'], {'role': 'oracle', 'kind': 'message', 'text': 'New current planning head.'}]},
                    {'creator': 'fixture'})
                self.graph.put_edge(head.id, prior.id, 'supersedes')
                expected = 'duplicate'
            else:
                item['target'] = {**item['target'], 'conversation_id': self.kimi['conversation_id']}
                expected = 'target_changed'
            result = self.brain._execute(item, source=source.id, trust_provenance=trust)
            self.assertNotEqual(result['status'], 'acted', result)
            self.assertIn(expected, str(result), result)
            self.assertEqual(len(self.jobs.snapshot()), 1)
            self.assertEqual(state['calls'], ['gate'])

    def test_clear_assessment_does_not_authorize_reply_after_grant_revocation(self):
        self.assert_observed_clearance_cannot_authorize_changed_reply('revoke')

    def test_clear_assessment_does_not_authorize_reply_to_old_conversation_head(self):
        self.assert_observed_clearance_cannot_authorize_changed_reply('head')

    def test_clear_assessment_does_not_authorize_reply_to_foreign_conversation(self):
        self.assert_observed_clearance_cannot_authorize_changed_reply('foreign')

    def test_completion_wait_observes_the_worker_without_polling_native_job_details(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            _event, job = self.queued()
            with mock.patch.object(self.jobs, 'get', wraps=self.jobs.get) as reads:
                done = self.run_job(job)
            self.assertEqual(reads.call_count, 1, 'Completion waiting repeatedly read native Job details')
            self.assertTrue(self.completion_event(job['job_id']).is_set())
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(self.completion_evidence(job['job_id'])['delivery']['phase'], 'merged')

    def test_worker_exit_without_durable_outcome_is_not_accepted_as_completion(self):
        with self.landing_retries():
            _event, job = self.queued()
            # An exit signal is not success. A missing terminal native result
            # must fail immediately, without waiting for expiry or replaying it.
            self.completion_event(job['job_id']).set()
            with self.assertRaisesRegex(AssertionError, 'Worker exited without a terminal native outcome'):
                self.finished(job['job_id'])
            self.assertEqual(self.jobs.get(job['job_id'])['status'], 'queued')

    def _busy_lock_job(self):
        event, job = self.queued()
        lock = self.service._repo_merge_lock(dict(self.graph.require(self.core['mission_id']).payload['repository']))
        self.assertTrue(lock.acquire(blocking=False))
        try:
            self.jobs.worker.run(job['job_id'], expected_version=job['version'])
        finally:
            lock.release()
        waiting = self.jobs.get(job['job_id'])
        self.assertEqual(waiting['status'], 'queued', waiting)
        self.assertEqual(waiting['attempt'], 2)
        self.assertIsNone(waiting['result'])
        self.assertEqual(waiting['outcome'], {'required': 'merged', 'satisfied': False,
            'mission_id': self.core['mission_id']})
        self.assertEqual(waiting['follow_through']['state'], 'waiting')
        self.assertEqual(waiting['follow_through']['next_action'], 'land')
        self.assertTrue(waiting['follow_through']['not_before'])
        self.assertIsNone(brain_delegation._effect_mission(self.graph, event))
        return event, waiting

    def test_busy_lock_wait_has_due_time_and_claim_cannot_skip_it(self):
        from agentos.storage import landing_continuation, job_history
        with self.landing_retries() as (state, _card):
            _event, waiting = self._busy_lock_job()
            self.assertEqual(state['calls'], [])
            raw = self.jobs.store.get(self.scope, self.project, waiting['job_id'])
            value = landing_continuation.schedule(raw['attempts'][-1]['retry_reason'])
            self.assertEqual(value['next_action'], 'land')
            self.assertEqual(value['reason'], 'merge_busy')
            with self.assertRaisesRegex(Exception, 'job_not_due'):
                self.jobs.store.claim(self.scope, self.project, waiting['job_id'], expected_version=waiting['version'])
            self.jobs.reconcile()
            self.assertEqual(self.jobs.get(waiting['job_id'])['status'], 'queued')
            self.assertEqual(state['calls'], [])
            with self.admin.transaction():
                self.assertTrue(job_history.comparison(self.admin, self.scope.workspace)['equal'])

    def test_wait_survives_registry_restart_and_finishes_without_brain_turn(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            event, waiting = self._busy_lock_job()
            self.jobs.close()
            self.jobs = self.bound_jobs()
            self.brain.jobs = self.jobs
            state['mode'] = 'green'
            before = state['turns']
            self.jobs.reconcile()
            done = self.finished(waiting['job_id'])
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['turns'], before)
            self.assertTrue(done['outcome']['satisfied'])
            self.assertEqual(done['follow_through']['state'], 'complete')
            self.assertIsNone(done['follow_through']['next_action'])
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(brain_delegation._effect_mission(self.graph, event).id, self.core['mission_id'])

    def test_wait_rechecks_revoked_grant_without_replaying_provider(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            self.jobs.reconcile()
            done = self.finished(waiting['job_id'])
            self.assertEqual(done['status'], 'done', done)
            self.assertTrue(done['result']['no_effect'])
            self.assertFalse(done['outcome']['satisfied'])
            self.assertEqual(done['follow_through']['state'], 'blocked')
            self.assertEqual(state['calls'], [])

    def test_wait_rechecks_paused_goal(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            self.brain.conversational_intent('/pause')
            self.jobs.reconcile()
            done = self.finished(waiting['job_id'])
            self.assertIn('goal_inactive', done['result']['reason'])
            self.assertEqual(state['calls'], [])

    def test_wait_stops_at_bounded_attempt_budget(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'MAX_ATTEMPTS', 1):
            _event, job = self.queued()
            lock = self.service._repo_merge_lock(dict(self.graph.require(self.core['mission_id']).payload['repository']))
            self.assertTrue(lock.acquire(blocking=False))
            try:
                self.jobs.worker.run(job['job_id'], expected_version=job['version'])
            finally:
                lock.release()
            done = self.jobs.get(job['job_id'])
            self.assertEqual(done['status'], 'done')
            self.assertEqual(done['result']['continuation']['reason'], 'landing.continuation_budget_exhausted')
            self.assertFalse(done['outcome']['satisfied'])
            self.assertEqual(done['follow_through']['state'], 'blocked')
            self.assertEqual(self.claim_assessment()['land']['status'], 'blocked_by_claims')
            self.brain.step()
            self.assertEqual(len(self.jobs.snapshot()), 1, 'Exhausted continuation cannot reset its budget by readmission')
            self.assertEqual(state['calls'], [])

    def test_deadline_is_rechecked_before_provider(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            with mock.patch.object(landing_continuation, 'DEADLINE_SECONDS', -1):
                self.jobs.worker.run(job['job_id'], expected_version=job['version'])
            done = self.jobs.get(job['job_id'])
            self.assertIn('continuation_deadline', done['result']['reason'])
            self.assertFalse(done['outcome']['satisfied'])
            self.assertEqual(done['follow_through']['state'], 'blocked')
            self.assertEqual(self.claim_assessment()['land']['status'], 'blocked_by_claims')
            self.assertEqual(state['calls'], [])

    def test_lost_worker_with_no_issued_right_resumes_same_job(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, job = self.queued()
            self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'], lease_seconds=1)
            self.assertTrue(wait_until(lambda: self.jobs.store.expire(self.scope, self.project), timeout=5))
            state['mode'] = 'green'
            self.jobs.reconcile()
            done = self.finished(job['job_id'])
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(len(self.jobs.snapshot()), 1)

    def test_lost_issued_worker_is_never_automatically_replayed(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'unknown'
            _event, job = self.admitted(self.brain.step())
            failed = self.finished(job['job_id'])
            state['mode'] = 'green'
            self.jobs.reconcile()
            current = self.jobs.get(job['job_id'])
            self.assertEqual(current['status'], 'error', current)
            self.assertEqual(current['version'], failed['version'])
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_recorded_merge_is_recovered_automatically_without_second_push(self):
        with self.recorded_merge_with_lost_job_result() as (state, event, job, _failed):
            self.jobs.reconcile()
            done = self.jobs.get(job['job_id'])
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(brain_delegation._effect_mission(self.graph, event).id, self.core['mission_id'])

    def test_deadline_expiring_during_gate_refuses_push(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            remote = self.service.remote_factory(self.repo)
            gate = remote.prospective_deploy_gate
            def expire_after_gate(*args, **kwargs):
                result = gate(*args, **kwargs)
                self.enterContext(mock.patch.object(landing_continuation, 'DEADLINE_SECONDS', -1))
                return result
            remote.prospective_deploy_gate = expire_after_gate
            _event, job = self.queued()
            self.jobs.worker.run(job['job_id'], expected_version=job['version'])
            done = self.jobs.get(job['job_id'])
            self.assertTrue(done['result']['no_effect'], done)
            self.assertIn('continuation_deadline', done['result']['reason'])
            self.assertEqual(state['calls'], ['gate'])
            self.assertNotIn('issued', [row['phase'] for row in self.attempt_history()])

    def test_wait_rechecks_changed_candidate_before_gate(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            old = self.graph.require(waiting['request']['binding']['pr_id'])
            extra = self.graph.put_node('PullRequest', {**dict(old.payload), 'head_commit': 'e' * 40}, {'creator': 'fixture'})
            self.graph.put_edge(waiting['request']['binding']['run_id'], extra.id, 'delivered_as')
            self.jobs.reconcile()
            done = self.finished(waiting['job_id'])
            self.assertTrue(done['result']['no_effect'], done)
            self.assertEqual(state['calls'], [])

    def test_competing_registries_claim_due_wait_once(self):
        from agentos.storage import landing_continuation
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            state['mode'] = 'green'
            other = self.bound_jobs()
            threads = [Thread(target=jobs.reconcile) for jobs in (self.jobs, other)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
                self.assertFalse(thread.is_alive())
            done = self.finished(waiting['job_id'])
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(state['calls'], ['gate', 'push'])

    def test_resident_registry_with_different_principal_preserves_admitted_jobs(self):
        from agentos.storage.database import Scope
        from agentos.storage.service_jobs import ServiceJobs
        from agentos.storage.service_launch import bound_service, close_bound_service
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            planning = self.jobs.submit(kind='new_idea', request={'text': 'Keep this approved planning request'}, launch=False)
            owner = self.identities.principal(self.scope.workspace,
                self.identities.person(self.scope.workspace, 'resident owner'), provider='fixture', subject='resident owner')
            self.identities.membership(self.scope.workspace, self.project, owner, 'owner')
            graph = ProjectGraph(self.database, Scope(self.scope.workspace, owner), self.project, blobs=self.graph.blobs)
            bound = bound_service(self.service, self.service._native_reconcile.__self__, graph, executor=self.service.executor)
            self.addCleanup(close_bound_service, bound)
            jobs = ServiceJobs(bound)
            self.addCleanup(jobs.close)
            jobs.reconcile()
            current = self.jobs.get(job['job_id'])
            self.assertEqual(current['status'], 'queued')
            self.assertEqual(current['attempt'], 1)
            self.assertEqual(current['version'], job['version'])
            self.assertEqual(self.jobs.get(planning)['status'], 'queued')
            self.assertEqual(self.jobs.get(planning)['attempt'], 1)
            self.assertEqual(state['calls'], [])

    def test_bounded_terminal_finish_remains_idempotent(self):
        from agentos.storage import landing_continuation
        with self.landing_retries(), mock.patch.object(landing_continuation, 'MAX_ATTEMPTS', 1):
            _event, job = self.queued()
            claim = self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'])
            result = self.jobs.worker.run_claimed(job['job_id'], claim)
            before = self.jobs.get(job['job_id'])
            self.assertEqual(before['follow_through']['state'], 'blocked')
            self.jobs.store.finish(self.scope, self.project, job['job_id'], claim['token'], result=result)
            self.assertEqual(self.jobs.get(job['job_id'])['version'], before['version'])

    def test_forged_merged_result_cannot_satisfy_outcome_without_receipt(self):
        with self.landing_retries() as (state, _card):
            _event, job = self.queued()
            claim = self.jobs.store.claim(self.scope, self.project, job['job_id'], expected_version=job['version'])
            forged = {'status': 'merged', 'merged': True, 'sha': 'c' * 40, 'receipt_id': 'missing',
                'mission_id': self.core['mission_id'], 'binding': job['request']['binding']}
            with self.assertRaisesRegex(Exception, 'landing_completion_unproven'):
                self.jobs.store.finish(self.scope, self.project, job['job_id'], claim['token'], result=forged)
            current = self.jobs.get(job['job_id'])
            self.assertIsNone(current['result'])
            self.assertFalse(current['outcome']['satisfied'])
            self.assertEqual(state['calls'], [])
            self.jobs.store.finish(self.scope, self.project, job['job_id'], claim['token'], error_code='worker_outcome_unknown')

    def _resident_follow_through(self, role):
        from agentos.follow_through import FollowThrough
        from agentos.storage.database import Scope
        from agentos.storage.http_service import compose
        from agentos.storage.service_launch import close_bound_service
        from agentos.storage.service_jobs import ServiceJobs
        principal = self.identities.principal(self.scope.workspace,
            self.identities.person(self.scope.workspace, 'resident ' + role),
            provider='fixture', subject='resident ' + role)
        self.identities.membership(self.scope.workspace, self.project, principal, role)
        resident, registry = compose(self.service, Scope(self.scope.workspace, principal), self.project)
        self.addCleanup(resident.graph.close)
        self.addCleanup(close_bound_service, resident)
        self.addCleanup(registry.close)
        self.assertIsInstance(registry, ServiceJobs,
            'Scoped service composition retained a foreign or mocked Jobs constructor')
        owner = FollowThrough(resident)
        self.addCleanup(owner.close)
        return owner

    def test_resident_owner_resumes_foreign_acceptance_as_original_principal(self):
        from agentos.storage import landing_continuation
        from agentos.storage.service_jobs import ServiceJobs
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            owner = self._resident_follow_through('owner')
            state['mode'] = 'green'
            before = state['turns']
            finished, publishers = Event(), []
            run = ServiceJobs._run
            def observed(registry, identity, claimed):
                publishers.append(registry.graph.scope.principal)
                try:
                    return run(registry, identity, claimed)
                finally:
                    finished.set()
            from agentos.follow_through import _accepted_principals
            self.assertIn(self.scope.principal, _accepted_principals(owner.service),
                {'waiting': waiting, 'supervisor': owner.status()})
            with mock.patch.object(ServiceJobs, '_run', observed):
                owner.tick()
                self.assertIsInstance(owner.bindings[self.scope.principal][1], ServiceJobs)
                current = self.jobs.get(waiting['job_id'])
                self.assertIn(current['status'], {'running', 'done'}, current)
                self.assertTrue(finished.wait(15),
                    {'supervisor': owner.status(), 'job': self.jobs.get(waiting['job_id']), 'publishers': publishers})
            done = self.jobs.get(waiting['job_id'])
            self.assertTrue(done['outcome']['satisfied'], done)
            self.assertTrue(done['result']['merged'], done)
            self.assertEqual(publishers, [self.scope.principal])
            self.assertEqual(state['turns'], before)
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual(owner.errors, {})
            self.assertNotIn(self.scope.principal, _accepted_principals(owner.service))
            with self.graph.database.read_snapshot(self.scope) as conn:
                principals = {row['principal_id'] for row in conn.execute(
                    "SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                    "AND stream=%s AND kind='job.started'", (self.scope.workspace, self.project,
                    'job:' + waiting['job_id'])).fetchall()}
            self.assertEqual(principals, {self.scope.principal})

    def test_resident_writer_cannot_adopt_owner_landing(self):
        from agentos.storage import landing_continuation
        from agentos.storage.service_jobs import ServiceJobs
        with self.landing_retries() as (state, _card), mock.patch.object(landing_continuation, 'WAIT_SECONDS', 0):
            _event, waiting = self._busy_lock_job()
            owner = self._resident_follow_through('writer')
            with mock.patch.object(ServiceJobs, '_run', side_effect=AssertionError('Foreign worker must not launch')):
                owner.tick()
            current = self.jobs.get(waiting['job_id'])
            self.assertEqual(current['status'], 'queued', current)
            self.assertEqual(current['version'], waiting['version'])
            self.assertFalse(current['outcome']['satisfied'])
            self.assertEqual(owner.bindings, {})
            self.assertEqual(owner.errors, {})
            self.assertEqual(state['calls'], [])

    def test_the_hourly_settlement_pass_does_not_hold_reconcile(self):
        from agentos.storage import queued_planning
        entered, release, calls = Event(), Event(), []

        def slow(graph, blobs):
            calls.append(graph)
            entered.set()
            release.wait(10)
            return []
        self.addCleanup(release.set)
        with mock.patch.object(queued_planning, 'settle_stranded', slow):
            self.jobs._stranded_at = None
            self.jobs.reconcile()
            self.assertTrue(entered.wait(10), 'the pass started on its own thread')
            self.jobs._stranded_at = None
            self.jobs.reconcile()
            self.assertEqual(len(calls), 1, 'a running pass is not started twice')
            release.set()
            wait_until(lambda: not any(thread.name == 'planning-settlement' for thread in self.jobs._workers))
            self.jobs.reconcile()
            # Join any pass the reconcile started, so a second pass is seen
            # however fast its thread runs (it flaked 4 times before 2026-11-22).
            wait_until(lambda: not any(thread.name == 'planning-settlement' for thread in self.jobs._workers))
            self.assertEqual(len(calls), 1, 'the next pass waits an hour')


class AcceptedPrincipalsPlanNativeTest(NativeCase):
    """Under row security the follow-through read must find each active
    job's acceptance by its stream key, not walk the project journal
    (2026-11-13: ~46k buffers per call, statement timeouts every hour)."""

    def test_acceptance_lookup_uses_the_stream_key(self):
        from types import SimpleNamespace
        from agentos.follow_through import _accepted_principals
        from agentos.storage.jobs import JobStore
        with TemporaryDirectory() as root:
            jobs = JobStore(self.database, BlobStore(Path(root)))
            for index in range(400):
                jobs.accept(self.scope, self.project, job_id=f'done-{index}', kind='plan', request={'i': index})
            self.admin.execute("UPDATE agentos.job_attempts SET status='done' WHERE project_id=%s", (self.project,))
            jobs.accept(self.scope, self.project, job_id='live', kind='plan', request={'live': True})
        self.admin.execute('ANALYZE agentos.journal')
        reader = self.reader_graph()
        self.identities.membership(self.scope.workspace, self.project, self.reader, 'owner')
        service = SimpleNamespace(graph=reader)
        self.assertEqual(_accepted_principals(service), [self.scope.principal])
        from agentos import follow_through
        import inspect, re
        source = inspect.getsource(follow_through._accepted_principals)
        sql = ''.join(re.findall(r'"((?:[^"\\\\]|\\\\.)*)"', source.split('conn.execute(', 2)[2].split(', (graph.scope')[0]))
        with reader.database.read_snapshot(reader.scope) as conn:
            plan = '\n'.join(str(row['QUERY PLAN']) for row in conn.execute(
                'EXPLAIN (COSTS OFF) ' + sql, (reader.scope.workspace, reader.project, reader.scope.principal)).fetchall())
        # Either stream-ordered journal index serves this lookup; version 36's
        # (project, kind, stream, version) index is preferred once it exists.
        journal_scans = [line for line in plan.splitlines() if ' on journal' in line]
        self.assertTrue(any(index in line for line in journal_scans for index in (
            'journal_workspace_id_stream_version_key', 'journal_project_kind_stream')), plan)
        self.assertIn('stream = ', plan, plan)
        self.assertNotIn('Seq Scan on journal', plan, plan)
