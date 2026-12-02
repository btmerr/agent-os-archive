"""Brokered real HTTP handlers over disposable PostgreSQL; no real providers."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from agentos import brain_delegation
from agentos.brain import BRAIN_EPOCH, OperatorBrain
from agentos.browser_http import BrowserHTTPBroker, BrowserRequestRefused, BrowserRequestUnknown
from agentos.ids import ulid
from agentos.server import make_handler
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from agentos.storage import pipeline_choice_service as pipeline_recovery
from tests.native_case import NativeCase, refuse_sqlite_graph
from tests.support_brain import ScriptedTransport, proposal
from tests.test_submit_spec import _git, _spec


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrowserHTTPNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='native-browser-http-'))).resolve()
        self.repo = self.root / 'repo'; self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Native browser fixture\n')
        _git(self.repo, 'add', '.'); _git(self.repo, 'commit', '-m', 'Fixture')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        host = self.identities.host(self.scope.workspace, 'native browser fixture')
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        blobs = BlobStore(self.root / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        persistence = PostgresServicePersistence(self.graph, host=host, blobs=blobs, notification_channels=[])
        self.service = MissionService(self.graph, state_root=self.root / 'state',
            engines={'claude': object(), 'codex': object()},
            oracle_transports={'claude': ScriptedTransport(), 'codex': ScriptedTransport()}, persistence=persistence)
        self.addCleanup(self.service.notifier.close)
        self.jobs = ServiceJobs(self.service); self.addCleanup(self.jobs.close)
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.view = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
            execution_engine='claude', review_engine='codex')
        self.goal = self.brain.nudge('Complete Mission ' + self.view['mission_id'])
        self.handler = make_handler(self.service, self.jobs, ts_identity=None,
            _build_identity={'exact': True, 'commit': 'a' * 40}, **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)
        self.broker = BrowserHTTPBroker(self.brain, self.handler, canonical_origin='https://fixture.invalid')
        self.binding = self.bound()

    def bound(self):
        goal = self.brain._active_intent_node()
        return {'goal_id': goal.id, 'goal_digest': goal.digest,
            'project_id': str(self.project), 'principal_id': str(self.scope.principal),
            'work_id': 'build-' + self.view['mission_id'], 'mission_id': self.view['mission_id'],
            'canonical_origin': 'https://fixture.invalid', 'serving_commit': 'a' * 40}

    def grant_maintenance(self):
        result = self.brain.conversational_intent('/delegate-maintenance ' + self.view['mission_id'])
        self.service.answer_decision(decision_id=result['decision_id'], choice='authorize',
            approver=str(self.scope.principal), channel='browser')
        return result['decision_id']

    def admitted(self, intent, authorization_id=None):
        authorization = self.broker.prepare_intent(self.binding, intent, authorization_id)
        identity = ulid()
        return self.brain.graph.put_node('Event', {'kind': 'operator_brain.browser_action',
            'phase': 'admitted', 'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator',
            'standing_intent_id': self.binding['goal_id'], 'goal_digest': self.binding['goal_digest'],
            'repo_root': self.brain.repo_root, 'binding': deepcopy(self.binding),
            'session_id': 'fixture-session', 'observation_id': 'fixture-observation',
            'observation_digest': 'sha256:' + 'b' * 64, 'action_id': identity,
            'browser_action': {'action': 'click', 'target': 'observed-button'},
            'native_intent': intent, 'authorization': authorization},
            {'creator': 'operator-brain'}, node_id=identity)

    def request(self, path, body=None, *, action=None, request_id='fixture-request', binding=None, headers=None):
        return self.broker.request_authorizer(binding or self.binding, action.id if action else None,
            request_id, 'GET' if body is None else 'POST', 'https://fixture.invalid' + path,
            headers or {'Content-Type': 'application/json'}, b'' if body is None else json.dumps(body).encode())

    def test_original_work_asset_and_native_detail_are_read_without_owner_credentials(self):
        before = self.graph.mutation_token()
        result = self.request('/work')
        self.assertEqual(result['status'], 200)
        self.assertIn(b'id="work-main"', result['body'])
        self.assertEqual(result['headers']['X-AgentOS-Commit'], 'a' * 40)
        self.assertFalse(any(name.lower() == 'set-cookie' for name in result['headers']))
        detail = self.request('/api/v1/missions/' + self.view['mission_id'])
        self.assertEqual(detail['status'], 200, detail['body'])
        self.assertEqual(json.loads(detail['body'])['mission_id'], self.view['mission_id'])
        self.assertEqual(before, self.graph.mutation_token())

    def test_registered_assets_keep_real_bytes_without_constructing_bound_service(self):
        from agentos.server import WEB_ROOT
        from agentos.storage.service_launch import bound_service
        before = self.graph.mutation_token()
        with mock.patch('agentos.storage.service_launch.bound_service', wraps=bound_service) as construct:
            for route in ('/work.js?v=fixture', '/shared.js', '/work.css', '/work-api.js'):
                result = self.request(route)
                self.assertEqual(result['status'], 200)
                self.assertEqual(result['body'], (WEB_ROOT / route.split('?', 1)[0].lstrip('/')).read_bytes())
                self.assertEqual(result['headers']['X-AgentOS-Commit'], 'a' * 40)
            construct.assert_not_called()
            self.assertEqual(self.request('/work.js?project_id=' + str(self.private))['status'], 403)
            construct.assert_not_called()
            for route, status in (('/work', 200), ('/api/v1/missions/' + self.view['mission_id'], 200),
                                  ('/unknown.js', 404), ('/work%2ejs', 404), ('/work/../work.js', 404)):
                count = construct.call_count
                self.assertEqual(self.request(route)['status'], status)
                self.assertEqual(construct.call_count, count + 1)
            count = construct.call_count
            with self.assertRaises(BrowserRequestRefused):
                self.request('/work.js', {})
            self.assertEqual(construct.call_count, count)
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertFalse(self.jobs._closed)

    def static_response_refused(self, change):
        from psycopg.errors import InsufficientPrivilege
        from agentos.storage.database import StorageError
        dispatch = self.broker._dispatch
        def changed_after_buffer(*args):
            result = dispatch(*args)
            self.assertEqual(result['status'], 200)
            change()
            return result
        with mock.patch.object(self.broker, '_dispatch', side_effect=changed_after_buffer):
            with self.assertRaises((BrowserRequestRefused, InsufficientPrivilege, StorageError)):
                self.request('/work.js')

    def test_static_response_rechecks_current_goal_membership_build_and_generation(self):
        self.static_response_refused(lambda: self.brain.conversational_intent('/pause'))
        self.brain.conversational_intent('/resume')
        self.static_response_refused(lambda: self.brain.nudge('Complete Mission ' + self.view['mission_id'] + ' with current proof'))
        self.binding = self.bound()
        self.static_response_refused(lambda: self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'reader'))
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'owner')
        self.static_response_refused(lambda: self.identities.remove_membership(self.scope.workspace, self.project, self.scope.principal))
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'owner')
        self.static_response_refused(lambda: self.handler.route_deps.served_build.update(commit='b' * 40))
        self.handler.route_deps.served_build.update(commit='a' * 40)
        self.static_response_refused(self.brain.retire_generation)
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.broker = BrowserHTTPBroker(self.brain, self.handler, canonical_origin='https://fixture.invalid')
        self.static_response_refused(lambda: self.identities.revoke(self.scope.workspace, self.scope.principal))

    def test_static_reads_do_not_cache_time_dependent_authority_between_boundaries(self):
        expired = [False]
        original = self.brain._authority_refusal
        def current_authority(goal_id):
            return {'code': 'fixture.authority_expired'} if expired[0] else original(goal_id)
        with mock.patch.object(self.brain, '_authority_refusal', side_effect=current_authority):
            self.static_response_refused(lambda: expired.__setitem__(0, True))
            with self.assertRaises(BrowserRequestRefused):
                self.request('/work.js')
            expired[0] = False
            self.assertEqual(self.request('/work.js')['status'], 200)

    def test_binding_reads_one_fresh_scope_for_identical_and_distinct_work_targets(self):
        from agentos.intent_trace import resolve_origin_idea
        self.ordinary_work_goal()
        mission = self.graph.require(self.view['mission_id'])
        idea = resolve_origin_idea(self.graph, mission)
        self.assertIsNotNone(idea)
        original_scope = self.brain._goal_scope
        original_check = self.brain._node_in_goal_scope
        def observed_scope(goal):
            self.assertTrue(self.database.transaction_active, 'Scope must share the authority snapshot')
            with self.database.read_snapshot(self.scope) as conn:
                self.assertTrue(conn._agentos_read_snapshot)
            return original_scope(goal)
        for work_id, checks in (('build-' + mission.id, 1), ('idea-' + idea.id, 2)):
            binding = {**self.binding, 'work_id': work_id}
            with self.subTest(work_id=work_id), \
                    mock.patch.object(self.brain, '_goal_scope', side_effect=observed_scope) as scope, \
                    mock.patch.object(self.brain, '_node_in_goal_scope', wraps=original_check) as check:
                self.assertEqual(self.broker.current_binding(binding), binding)
                scope.assert_called_once()
                self.assertEqual(check.call_count, checks)
                self.assertTrue(all(call.args[2] is check.call_args.args[2] for call in check.call_args_list))
        private = ProjectGraph(self.database, self.scope, self.private).put_node('Idea',
            dict(idea.payload), dict(idea.provenance))
        with self.assertRaisesRegex(BrowserRequestRefused, 'target_outside_goal'):
            self.broker.current_binding({**self.binding, 'work_id': 'idea-' + private.id})

    @contextmanager
    def held_work_list(self):
        from threading import Event
        from agentos.storage import work_reads
        from tests.support import wait_until
        self.ordinary_work_goal()
        observer = self.database.work_observations
        with observer.lock:
            observer.entries.clear()
        entered, release = Event(), Event()
        original = work_reads.complete_rows
        def held(conn, sql, *args, **kwargs):
            for row in original(conn, sql, *args, **kwargs):
                if "type IN ('Idea','Conversation','Mission')" in sql and not entered.is_set():
                    entered.set()
                    if not release.wait(10):
                        raise AssertionError('Fixture did not release Work materialization')
                yield row
        with mock.patch.object(work_reads, 'complete_rows', side_effect=held), ThreadPoolExecutor(max_workers=1) as pool:
            try:
                cold = self.request('/api/v1/work?limit=3')
                self.assertEqual(cold['status'], 503, cold['body'])
                wait_until(entered.is_set, describe='Work snapshot did not reach native materialization')
                yield observer, pool
            finally:
                release.set()
            observer.thread.join(10)
            self.assertFalse(observer.thread.is_alive())

    def test_work_list_materialization_allows_concurrent_publication_and_returns_current_scope(self):
        with self.held_work_list() as (observer, pool):
            published = pool.submit(self.graph.put_node, 'Event',
                {'kind': 'fixture.concurrent_publication'}, {'creator': 'fixture'}).result(timeout=3)
            self.assertIsNotNone(published)
            self.assertTrue(observer.thread.is_alive(), 'Writer waited until materialization finished')
        result = self.request('/api/v1/work?limit=3')
        self.assertEqual(result['status'], 200, result['body'])
        works = json.loads(result['body'])['work']
        self.assertTrue(any(row['title'] == 'Document this fixture.' for row in works))
        self.assertTrue(all(self.graph.get(row['source_ref']['id']) is not None for row in works))

    def test_goal_pause_during_work_read_refuses_cache_publication(self):
        with self.held_work_list() as (observer, pool):
            pool.submit(self.brain.conversational_intent, '/pause').result(timeout=3)
        self.assertNotIn((self.scope, self.project), observer.entries)
        with self.assertRaisesRegex(BrowserRequestRefused, 'goal_inactive'):
            self.request('/api/v1/work?limit=3')

    def delayed_read(self, label, change):
        """Actual native response is held until its gesture lease has ended."""
        from contextvars import copy_context
        from threading import Event
        from agentos.brain_browser import BrowserRuntime
        from agentos.storage.planning_attempt import PlanningAttempt
        from tests.support import wait_until
        runtime = BrowserRuntime(self.brain, self.handler, 'https://fixture.invalid')
        self.addCleanup(runtime.close)
        identity = 'read-lifetime-' + label
        self.jobs.store.accept(self.scope, self.project, job_id=identity, kind='fixture', request={})
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=0)
        attempt = PlanningAttempt(self.database, self.jobs.blobs, self.scope, self.project, identity, claim['token'])
        entered, release = Event(), Event()
        packets, records, admissions = [], [], []
        callback = runtime.host.request_authorizer
        def held(binding, action_id, *args):
            admissions.append(action_id)
            result = callback(binding, action_id, *args)
            self.assertEqual(result['status'], 200)
            entered.set()
            if not release.wait(10):
                raise AssertionError('Fixture did not release read response')
            return result
        session = {'closed': False, 'binding': self.bound()}
        packet = {'request_id': 'fixture-read', 'request': {'method': 'GET',
            'url': 'https://fixture.invalid/api/v1/repos', 'headers': {}, 'body': '', 'document': False}}
        with mock.patch.object(runtime.host, '_write', side_effect=lambda _session, value: packets.append(value)), \
                mock.patch.object(runtime.host, 'request_authorizer', side_effect=held), \
                runtime.job_broker(attempt.graph()), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(copy_context().run, runtime.host._request, session, packet, 'gesture-admission', records)
            try:
                wait_until(entered.is_set, describe='Native read response did not reach the boundary')
                self.jobs.store.finish(self.scope, self.project, identity, claim['token'], result={'fixture': 'done'})
                change()
            finally:
                release.set()
            future.result(timeout=10)
            # Even after a successful delayed read, an expired gesture may
            # never reuse its lease for a write or enter the native handler.
            calls = len(admissions)
            late = {'request_id': 'late-write', 'request': {**packet['request'], 'method': 'POST'}}
            runtime.host._request(session, late, 'gesture-admission', records)
            self.assertEqual(len(admissions), calls)
        self.assertEqual(admissions, [None], 'A GET must have no native action admission')
        self.assertEqual(records[-1]['outcome'], 'refused')
        return packets[0]

    def test_delayed_read_survives_job_completion_but_current_authority_still_controls_response(self):
        from agentos.brain import OperatorBrain
        import base64
        for label, change in (
                ('complete', lambda: None),
                ('pause', lambda: self.brain.conversational_intent('/pause')),
                ('build', lambda: self.handler.route_deps.served_build.update(commit='b' * 40)),
                ('retire', lambda: self.brain.retire_generation()),
                ('revoke', lambda: self.identities.revoke(self.scope.workspace, self.scope.principal))):
            with self.subTest(label=label):
                response = self.delayed_read(label, change)
                self.assertEqual(response['status'], 200 if label == 'complete' else 503)
                if label != 'complete':
                    self.assertEqual(json.loads(base64.b64decode(response['body'])), {'error': 'browser.read_unavailable'})
                if label == 'pause':
                    self.brain.conversational_intent('/resume')
                elif label == 'build':
                    self.handler.route_deps.served_build.update(commit='a' * 40)
                elif label == 'retire':
                    self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)

    def test_native_reply_admission_is_one_job_and_one_claim_then_exact_replay(self):
        self.grant_maintenance()
        target = {'conversation_id': self.view['conversation_id'], 'message': 'Clarify the existing criteria.'}
        action = self.admitted({'action': 'reply', 'target': target})
        path = '/api/v1/conversations/' + target['conversation_id'] + '/reply'
        with mock.patch.object(self.jobs, 'launch') as launch:
            first = self.request(path, {'message': target['message']}, action=action)
            second = self.request(path, {'message': target['message']}, action=action, request_id='second-request')
        self.assertEqual(first['status'], 202, first['body'])
        self.assertEqual(first, second)
        self.assertEqual(launch.call_count, 1)
        rows = self.jobs.snapshot()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'queued')
        self.assertEqual(rows[0]['kind'], 'reply')
        with self.graph.database.read_snapshot(self.scope) as conn:
            accepted = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND kind='job.accepted'", (self.scope.workspace, self.project)).fetchall()
        self.assertEqual([row['principal_id'] for row in accepted], [self.scope.principal])
        evidence = self.broker.effect_projection(self.binding, action.id)
        self.brain.conversational_intent('/pause')
        self.handler.route_deps.served_build['commit'] = 'c' * 40
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'reader')
        with self.assertRaises(BrowserRequestRefused):
            self.broker.effect_projection(self.binding, action.id)
        self.assertEqual(self.broker.effect_projection(self.binding, action.id, historical=True), evidence)
        self.assertEqual(evidence['result']['status'], 'queued', 'Admission is not a completed planning outcome')

    def test_mutation_needs_exact_existing_authority_and_frontend_body(self):
        target = {'conversation_id': self.view['conversation_id'], 'message': 'Clarify the existing criteria.'}
        with self.assertRaises(BrowserRequestRefused):
            self.admitted({'action': 'reply', 'target': target})
        self.grant_maintenance()
        action = self.admitted({'action': 'reply', 'target': target})
        path = '/api/v1/conversations/' + target['conversation_id'] + '/reply'
        before = self.graph.mutation_token()
        for body in ({'message': 'Different authority'}, {'message': target['message'], 'override_preflight': True}):
            with self.assertRaises(BrowserRequestRefused):
                self.request(path, body, action=action)
        for path in ('/api/v1/policy/mode', '/api/v1/brain/message', '/api/v1/settings/merge-delegation'):
            with self.assertRaises(BrowserRequestRefused):
                self.request(path, {}, action=action)
        self.assertEqual(before, self.graph.mutation_token())
        self.assertEqual(self.jobs.snapshot(), [])

    def reply_action(self):
        self.grant_maintenance()
        target = {'conversation_id': self.view['conversation_id'], 'message': 'Clarify the existing criteria.'}
        return self.admitted({'action': 'reply', 'target': target}), target

    def delegate_goal(self):
        decision = self.brain.conversational_intent('/delegate-approvals')['decision_id']
        self.service.answer_decision(decision_id=decision, choice='authorize',
            approver=str(self.scope.principal), channel='browser')

    def test_browser_scope_reduction_uses_the_same_native_admission_and_publication(self):
        from threading import Event
        from agentos import brain_scope_narrowing
        from agentos.intent_trace import resolve_origin_idea
        from agentos.oracle.planner import Planner
        from tests.support import wait_until
        idea = resolve_origin_idea(self.graph, self.graph.require(self.view['mission_id']))
        self.brain.nudge('Complete Idea ' + idea.id + ' and Mission ' + self.view['mission_id'])
        self.delegate_goal()
        self.binding = self.bound()
        target = {'conversation_id': self.view['conversation_id'],
            'expected_conversation_id': self.view['conversation_id'], 'message': 'Keep every check; reduce the file limit.',
            'amendments': {'scope': {'limits': {'max_files': 1}}}}
        action = self.admitted({'action': 'reply', 'target': target})
        settled = Event()
        run = self.jobs._run
        def observed(*args):
            try:
                return run(*args)
            finally:
                settled.set()
        with mock.patch.object(Planner, '_turn', side_effect=AssertionError('A scope reduction called a provider')), \
                mock.patch.object(self.jobs, '_run', side_effect=observed):
            response = self.request('/api/v1/conversations/' + target['conversation_id'] + '/reply',
                {key: value for key, value in target.items() if key != 'conversation_id'}, action=action)
            self.assertEqual(response['status'], 202, response['body'])
            identity = json.loads(response['body'])['job_id']
            self.assertTrue(wait_until(settled.is_set, describe='Broker scope reduction did not settle'))
        job = self.jobs.get(identity)
        self.assertEqual(job['status'], 'done', job)
        stored = self.jobs.store.get(self.scope, self.project, identity)
        self.assertIn(brain_scope_narrowing.META_KEY, stored['meta'])
        self.assertEqual(job['result']['mission']['limits']['max_files'], 1)
        effects = self.graph.events_matching(kind='operator_brain.action')
        self.assertEqual(len(effects), 1)
        self.assertTrue(brain_scope_narrowing.audit(self.graph, effects[0]))
        self.assertEqual(brain_scope_narrowing.result_mission_id(self.graph, effects[0]), job['result']['mission_id'])

    def test_real_work_handle_uses_the_exact_saved_revision_and_native_planning_job(self):
        idea = self.service.queue_idea('Document the fixture', str(self.repo), str(self.scope.principal))['id']
        self.brain.nudge('Plan Idea ' + idea)
        self.delegate_goal()
        goal = self.brain._active_intent_node()
        self.binding.update(goal_id=goal.id, goal_digest=goal.digest, work_id='idea-' + idea, mission_id=None)
        action = self.admitted({'action': 'plan_queued', 'target': {'idea_id': idea, 'engine': 'codex'}})
        body = {'revision_digest': self.graph.require(idea).digest, 'engine': 'codex'}
        with mock.patch.object(self.jobs, 'launch') as launch:
            result = self.request('/api/v1/work/idea-' + idea + '/handle', body, action=action)
        self.assertEqual(result['status'], 202, result['body'])
        queued = self.jobs.snapshot()
        self.assertEqual([(row['kind'], row['status'], row['association']['id']) for row in queued],
                         [('plan_queued_idea', 'queued', idea)])
        launch.assert_called_once_with(json.loads(result['body'])['job_id'])

    def ordinary_work_goal(self):
        from tests.factories import ScriptedOracleTransport
        self.brain.nudge('Complete the documentation requests I submit under this Goal.')
        self.delegate_goal()
        self.service.transports['codex'] = ScriptedOracleTransport([
            {'kind': 'proposal', 'text': 'Document this fixture.', 'mission': _spec()}])
        seed = proposal('submit_idea', {'text': 'Document this fixture.', 'engine': 'codex'})
        _classification, trust = self.brain._trust_provenance(seed)
        source = self.brain._event('operator_brain.decision', {**seed, **trust,
            'standing_intent_id': self.brain._active_intent_node().id})
        with mock.patch.object(self.service, '_planning_execution_engines', return_value={'claude', 'codex'}):
            created = self.brain._execute(seed, source=source.id, trust_provenance=trust)
        self.assertEqual(created['status'], 'acted', created)
        self.view = self.service.show(created['result']['mission_id'])
        self.binding = self.bound()

    def test_real_work_creation_keeps_original_handler_text_transformation_and_response(self):
        self.ordinary_work_goal()
        target = {'text': 'A second documentation request.', 'engine': 'codex'}
        action = self.admitted({'action': 'create_work', 'target': target})
        result = self.request('/api/v1/work', {'text': target['text'], 'repo_root': str(self.repo)}, action=action)
        self.assertEqual(result['status'], 201, result['body'])
        work = json.loads(result['body'])
        node = self.graph.require(work['work_id'].removeprefix('idea-'))
        self.assertEqual(node.provenance['creator'], 'operator-brain')
        self.assertIn(target['text'], node.payload['text'])
        self.assertIn('What we’re working on', node.payload['text'])
        self.assertNotEqual(node.payload['text'], target['text'])
        self.assertEqual(self.jobs.snapshot(), [])
        effect = self.broker.effect_projection(self.binding, action.id)
        self.assertEqual(effect['native_intent']['target']['text'], node.payload['text'])
        self.assertEqual(effect['result']['idea_digest'], node.digest)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(effect['event_id'])))
        self.assertTrue(self.brain._node_in_goal_scope(node.id, self.brain._active_intent_node()))
        self.binding.update(work_id=work['work_id'], mission_id=None)
        plan = self.admitted({'action': 'plan_queued', 'target': {'idea_id': node.id, 'engine': 'codex'}})
        with mock.patch.object(self.jobs, 'launch'):
            planned = self.request('/api/v1/work/' + work['work_id'] + '/handle',
                {'revision_digest': node.digest, 'engine': 'codex'}, action=plan)
        self.assertEqual(planned['status'], 202, planned['body'])
        self.assertEqual(len(self.jobs.snapshot()), 1)

    def test_stale_commit_scope_and_credential_headers_refuse_without_a_handler(self):
        changed = ({'serving_commit': 'c' * 40}, {'goal_digest': 'sha256:stale'},
                   {'project_id': str(self.private)}, {'principal_id': str(self.reader)},
                   {'canonical_origin': 'https://fixture.invalid@foreign.invalid'})
        with mock.patch.object(self.broker, '_dispatch') as dispatch:
            for fields in changed:
                with self.subTest(fields=fields), self.assertRaises(BrowserRequestRefused):
                    self.request('/work', binding={**self.binding, **fields})
            for key in ('Authorization', 'Proxy-Authorization', 'Cookie', 'Tailscale-User-Login'):
                with self.subTest(header=key), self.assertRaises(BrowserRequestRefused):
                    self.request('/work', headers={key: 'never forwarded'})
            dispatch.assert_not_called()
        result = self.request('/work?project_id=' + str(self.private))
        self.assertEqual(result['status'], 403)

    def test_pause_revocation_and_principal_downgrade_refuse_existing_intent(self):
        action, target = self.reply_action()
        path = '/api/v1/conversations/' + target['conversation_id'] + '/reply'
        self.brain.conversational_intent('/pause')
        with self.assertRaises(BrowserRequestRefused):
            self.request(path, {'message': target['message']}, action=action)
        self.brain.conversational_intent('/resume')
        self.brain.conversational_intent('/revoke-maintenance ' + action.payload['authorization']['goal_delegation']['decision_id'])
        with self.assertRaises(Exception):
            self.request(path, {'message': target['message']}, action=action)
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'reader')
        with self.assertRaises(BrowserRequestRefused):
            self.request('/work')
        self.assertEqual(self.jobs.snapshot(), [])

    def test_handler_failure_rolls_back_job_and_mission_claim(self):
        from agentos.errors import ServiceError
        action, target = self.reply_action()
        original = ServiceJobs.submit
        def fail_after_accept(jobs, **kwargs):
            original(jobs, **kwargs)
            raise ServiceError('fixture.after_accept')
        with mock.patch.object(ServiceJobs, 'submit', fail_after_accept), mock.patch.object(self.jobs, 'launch') as launch:
            result = self.request('/api/v1/conversations/' + target['conversation_id'] + '/reply',
                {'message': target['message']}, action=action)
        self.assertEqual(result['status'], 409, result['body'])
        self.assertEqual(self.jobs.snapshot(), [])
        launch.assert_not_called()
        claims = self.graph.events_matching(kind='operator_brain.effect_claimed', limit=10)
        self.assertEqual(claims, [])

    def test_lost_response_remains_unknown_and_never_replays_native_admission(self):
        action, target = self.reply_action()
        original = self.broker._dispatch
        def lose_response(*args):
            original(*args)
            raise RuntimeError('fixture response interrupted')
        path = '/api/v1/conversations/' + target['conversation_id'] + '/reply'
        with mock.patch.object(self.broker, '_dispatch', side_effect=lose_response) as dispatch:
            for request_id in ('initial', 'after-loss'):
                with self.assertRaises(BrowserRequestUnknown):
                    self.request(path, {'message': target['message']}, action=action, request_id=request_id)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(len(self.jobs.snapshot()), 1)

    def test_native_and_browser_reply_share_one_mission_claim(self):
        action, target = self.reply_action()
        observed = action.payload['authorization']['mission_binding']
        def native():
            with self.graph.transaction():
                claim = self.service.claim_operator_brain_action(**observed, action='reply', actor=self.brain.actor,
                    goal_delegation=action.payload['authorization']['goal_delegation'])
                if claim.get('effect'):
                    self.jobs.submit(kind='reply', request={**target, 'actor': self.brain.actor}, launch=False)
                return claim['status']
        def browser():
            try:
                return self.request('/api/v1/conversations/' + target['conversation_id'] + '/reply',
                    {'message': target['message']}, action=action)['status']
            except (BrowserRequestRefused, BrowserRequestUnknown) as error:
                return error.code
        with mock.patch.object(self.jobs, 'launch'), ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [future.result() for future in (pool.submit(native), pool.submit(browser))]
        self.assertEqual(len(self.jobs.snapshot()), 1, outcomes)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.effect_claimed', limit=10)), 1)

    def test_forged_other_principal_admission_cannot_use_owner_grant(self):
        action, target = self.reply_action()
        self.identities.membership(self.scope.workspace, self.project, self.reader, 'writer')
        identity = ulid()
        forged = self.reader_graph().put_node('Event', {**action.payload, 'action_id': identity},
            {'creator': 'operator-brain'}, node_id=identity)
        with self.assertRaisesRegex(BrowserRequestRefused, 'action_principal_invalid'):
            self.request('/api/v1/conversations/' + target['conversation_id'] + '/reply',
                {'message': target['message']}, action=forged)
        self.assertEqual(self.jobs.snapshot(), [])

    def derived_creation(self):
        self.brain.nudge('Complete Mission ' + self.view['mission_id'] +
            '\n## Budget\nderived_ideas 1\n## Derivation paths\nREADME.md')
        self.delegate_goal()
        self.binding = self.bound()
        evidence = self.brain._event('operator_brain.goal_acceptance', {'signal': 'failed',
            'standing_intent_id': self.binding['goal_id'], 'repo_root': self.brain.repo_root})
        text = ('Document the controlled offline result in README.md. ' * 4 +
            '\n## Evidence\n' + evidence.id + '\n## Writable paths\nREADME.md')
        intent = {'action': 'create_work', 'target': {'text': text, 'engine': 'codex', 'evidence_id': evidence.id}}
        return self.admitted(intent), {'text': text, 'repo_root': str(self.repo)}

    def test_derived_work_creation_consumes_existing_budget_and_remains_plannable(self):
        action, body = self.derived_creation()
        result = self.request('/api/v1/work', body, action=action)
        self.assertEqual(result['status'], 201, result['body'])
        effect = self.broker.effect_projection(self.binding, action.id)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(effect['event_id'])))
        self.assertEqual(brain_delegation._derived_consumed(self.graph, self.binding['goal_id'],
            brain_epoch=BRAIN_EPOCH, actor=self.brain.actor), 1)
        self.binding.update(work_id=effect['result']['work_id'], mission_id=None)
        identity = effect['result']['idea_id']
        self.assertTrue(self.brain._node_in_goal_scope(identity, self.brain._active_intent_node()))
        planned = self.admitted({'action': 'plan_queued', 'target': {'idea_id': identity, 'engine': 'codex'}})
        with mock.patch.object(self.jobs, 'launch'):
            outcome = self.request('/api/v1/work/' + self.binding['work_id'] + '/handle',
                {'engine': 'codex', 'revision_digest': self.graph.require(identity).digest}, action=planned)
        self.assertEqual(outcome['status'], 202, outcome['body'])
        with self.assertRaises(BrowserRequestRefused):
            self.broker.prepare_intent(self.binding, action.payload['native_intent'])

    def test_changed_formatter_body_or_private_result_cannot_expand_creation_authority(self):
        from agentos.work_product import WorkProduct
        action, body = self.derived_creation()
        before = self.graph.mutation_token()
        with mock.patch.object(WorkProduct, '_planning_text', return_value='Different submitted work'):
            with self.assertRaises(BrowserRequestRefused):
                self.request('/api/v1/work', body, action=action)
        with self.assertRaises(BrowserRequestRefused):
            self.request('/api/v1/work', {**body, 'text': 'Different body'}, action=action)
        self.assertEqual(before, self.graph.mutation_token())
        private = ProjectGraph(self.database, self.scope, self.private)
        hidden = private.put_node('Idea', {'text': self.broker.normalized_intent(action.payload['native_intent'])['target']['text']},
            {'creator': 'operator-brain'})
        original = WorkProduct.create
        def wrong_result(product, **kwargs):
            result = original(product, **kwargs)
            return {**result, 'work_id': 'idea-' + hidden.id}
        before = self.graph.mutation_token()
        with mock.patch.object(WorkProduct, 'create', wrong_result), self.assertRaises(BrowserRequestRefused):
            self.request('/api/v1/work', body, action=action)
        self.assertEqual(before, self.graph.mutation_token())
        self.assertEqual(brain_delegation._derived_consumed(self.graph, self.binding['goal_id'],
            brain_epoch=BRAIN_EPOCH, actor=self.brain.actor), 0)

    def owner_authorization(self, intent):
        proposal = self.broker._proposal(self.binding, intent)
        _classification, trust = self.brain._trust_provenance(proposal,
            observed_world_digest=proposal.get('world_digest'))
        event = self.brain._event('operator_brain.decision', {**proposal, **trust,
            'standing_intent_id': self.binding['goal_id'], 'state_digest': proposal.get('world_digest', 'fixture')})
        result = self.brain._escalate(proposal, event)
        self.service.answer_decision(decision_id=result['decision_id'], choice='authorize',
            approver=str(self.scope.principal), channel='browser')
        return result['decision_id']

    @contextmanager
    def recovery(self, choice):
        from tools.postgres_pipeline_recovery_browser_proof import interrupted_candidate
        from tools.postgres_startup_checks import IDENTITY
        self.service.startup_canaries_ready = True
        if not (self.repo / 'app.py').exists():
            (self.repo / 'app.py').write_text('print("offline fixture")\n')
            _git(self.repo, 'add', '.'); _git(self.repo, 'commit', '-m', 'Offline recovery fixture')
            _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        view = self.service.submit_spec(spec=_spec(writable_paths=['app.py'],
            excluded_scope=['No provider or network'], verification_commands=[['python3', 'app.py']]),
            repo_root=str(self.repo), execution_engine='claude', review_engine='codex')
        with mock.patch('agentos.storage.startup_reconcile.load_recorded_identity', return_value=IDENTITY), \
                interrupted_candidate(self.service, self.root, view['mission'], ulid()) as (card, row):
            self.view = {'mission_id': row['mission_id']}
            self.brain.nudge('Complete Mission ' + row['mission_id'])
            self.binding = self.bound()
            intent = {'action': 'answer_decision', 'target': {'decision_id': card.id, 'choice': choice}}
            with self.assertRaises(BrowserRequestRefused):
                self.broker.prepare_intent(self.binding, intent)
            yield self.admitted(intent, self.owner_authorization(intent)), card, row

    @staticmethod
    def terminal_retry(calls):
        from agentos.workflow import ObservedEvent
        def verify_once(bound, mission_id, **_kwargs):
            calls.append(mission_id)
            row = bound._mission_row(mission_id)
            with bound.graph.transaction() as tx:
                tx.apply_workflow(ObservedEvent(mission_id=mission_id, to_state='FAILED',
                    trigger='verification_failed', expected_version=row['workflow_version'], run_id=row['run_id']))
        return mock.patch.object(MissionService, 'retry_pipeline', verify_once)

    def test_actual_pipeline_recovery_answers_need_exact_owner_authority(self):
        calls = []
        for choice in ('defer', 'abandon', 'resume'):
            with self.subTest(choice=choice), self.recovery(choice) as (action, card, _row):
                with self.terminal_retry(calls):
                    result = self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': choice}, action=action)
                    self.assertTrue(pipeline_recovery.settle_resumes(timeout=30))
                self.assertEqual(result['status'], 200, result['body'])
                answers = self.graph.neighbors(card.id, edge_type='answers', direction='in')
                self.assertEqual([node.payload['choice'] for _, node in answers], [choice])
                self.assertEqual(answers[0][1].provenance['creator'], 'operator-brain')
                effect = self.broker.effect_projection(self.binding, action.id, historical=True)
                self.assertEqual(effect['result']['answer_id'], answers[0][1].id)
                self.assertFalse(effect['result']['pipeline_complete'])
        self.assertEqual(len(calls), 1)

    def test_browser_resume_and_native_decision_share_the_same_operational_claim(self):
        calls = []
        with self.recovery('resume') as (action, card, row), self.terminal_retry(calls):
            intent = action.payload['native_intent']
            observed = action.payload['authorization']['mission_binding']
            proposal = {**intent, **observed, 'ask_first': True, 'rationale': 'Resume the authorized candidate.'}
            _classification, trust = self.brain._trust_provenance(proposal, observed_world_digest=observed['world_digest'])
            def native():
                return self.brain._execute(proposal, source=action.id,
                    authorization_id=action.payload['authorization']['authorization_id'], trust_provenance=trust)
            def browser():
                try:
                    return self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': 'resume'}, action=action)
                except (BrowserRequestRefused, BrowserRequestUnknown) as error:
                    return {'error': error.code}
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = [future.result() for future in (pool.submit(native), pool.submit(browser))]
            self.assertTrue(pipeline_recovery.settle_resumes(timeout=30))
            self.assertEqual(calls, [row['mission_id']], outcomes)
            self.assertEqual(len(self.graph.neighbors(card.id, edge_type='answers', direction='in')), 1)

    def claim_outcomes(self, run_id):
        from agentos.storage import pipeline_restart
        with self.graph.transaction() as tx:
            return [len(pipeline_restart.related(tx, claim.id, 'receipt_of', 'in'))
                    for claim in pipeline_restart.prior_claims(tx, run_id)]

    def test_browser_resume_answer_returns_before_the_resume_work_finishes(self):
        calls, entered, release = [], threading.Event(), threading.Event()
        with self.recovery('resume') as (action, card, row), self.terminal_retry(calls):
            terminal = MissionService.retry_pipeline
            def held(bound, mission_id, **kwargs):
                entered.set()
                if not release.wait(10):
                    raise AssertionError('the answer waited for the resume work')
                return terminal(bound, mission_id, **kwargs)
            with mock.patch.object(MissionService, 'retry_pipeline', held):
                result = self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': 'resume'}, action=action)
                self.assertTrue(entered.wait(10))
                # The answer and its one claim are recorded; the resume is still running.
                self.assertEqual(result['status'], 200, result['body'])
                self.assertEqual(json.loads(result['body'])['state'], 'VERIFYING')
                self.assertEqual((calls, self.claim_outcomes(row['run_id'])), ([], [0]))
                release.set()
                self.assertTrue(pipeline_recovery.settle_resumes(timeout=30))
            # The finished resume records the same outcome the synchronous answer did.
            self.assertEqual(calls, [row['mission_id']])
            self.assertEqual(self.service._mission_row(row['mission_id'])['state'], 'FAILED')
            self.assertEqual(self.claim_outcomes(row['run_id']), [1])
            answers = self.graph.neighbors(card.id, edge_type='answers', direction='in')
            self.assertEqual([node.payload['choice'] for _, node in answers], ['resume'])
            effect = self.broker.effect_projection(self.binding, action.id, historical=True)
            self.assertEqual(effect['result']['answer_id'], answers[0][1].id)

    def test_failed_background_resume_shows_and_logs_no_exception_text(self):
        import contextlib
        import io
        secret, sql = 'password=fixture-password-sentinel', 'SELECT blocked_reason FROM missions'
        def failing(_bound, _mission_id, **_kwargs):
            raise RuntimeError(sql + ' WHERE ' + secret)
        captured = io.StringIO()
        with self.recovery('resume') as (action, card, row), \
                mock.patch.object(MissionService, 'retry_pipeline', failing):
            with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(captured):
                result = self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': 'resume'}, action=action)
                self.assertTrue(pipeline_recovery.settle_resumes(timeout=30))
            self.assertEqual(result['status'], 200, result['body'])
            mission = self.service._mission_row(row['mission_id'])
            self.assertEqual((mission['state'], mission['blocked_reason']), ('VERIFYING', pipeline_recovery.RESUME_FAILED))
            detail = self.request('/api/v1/missions/' + row['mission_id'])
            self.assertEqual(detail['status'], 200, detail['body'])
            self.assertIn(pipeline_recovery.RESUME_FAILED, json.loads(detail['body'])['blocked_reason'])
        log = captured.getvalue()
        [line] = [json.loads(text) for text in log.splitlines() if 'pipeline_resume_failed' in text]
        self.assertEqual((line['pipeline_resume_failed'], line['code'], line['exception']),
                         (row['mission_id'], None, 'RuntimeError'))
        self.assertRegex(line['at'], r'^test_browser_http_native\.py:\d+$')
        for text in (mission['blocked_reason'], detail['body'].decode(), log):
            self.assertNotIn('fixture-password-sentinel', text)
            self.assertNotIn(sql, text)

    def test_restart_between_resume_answer_and_resume_work_neither_loses_nor_replays_it(self):
        import time
        from agentos.storage.service_launch import close_bound_service
        def process_stopped(bound, *_claimed):
            close_bound_service(bound)  # The process ended before the resume work began.
        with self.recovery('resume') as (action, card, row), \
                mock.patch.object(pipeline_recovery, '_resume_later', process_stopped):
            result = self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': 'resume'}, action=action)
            self.assertEqual(result['status'], 200, result['body'])
            self.assertTrue(pipeline_recovery.settle_resumes(timeout=30))
            started = time.time()
            self.service.worker_started_at = started
            self.service.previous_worker_heartbeat = {'at': started - 10, 'worker_started_at': started - 1,
                                                      'verifying_reviewing': [row['mission_id']]}
            with mock.patch.object(MissionService, 'retry_pipeline',
                                   side_effect=AssertionError('the unresolved resume was replayed')):
                findings = self.service.observe_orphaned_pipelines()
            [finding] = [item for item in findings if item['mission'] == row['mission_id']]
            self.assertEqual(finding['reason'], 'storage.pipeline_restart_outcome_unknown', findings)
            # The owner's answer and its one claim stay recorded, still without an outcome.
            answers = self.graph.neighbors(card.id, edge_type='answers', direction='in')
            self.assertEqual([node.payload['choice'] for _, node in answers], ['resume'])
            self.assertEqual(self.claim_outcomes(row['run_id']), [0])
            self.assertEqual(self.service._mission_row(row['mission_id'])['state'], 'VERIFYING')

    def test_lost_recovery_response_is_observable_from_exact_recorded_choice_without_replay(self):
        with self.recovery('defer') as (action, card, _row):
            dispatch = self.broker._dispatch
            def lose_response(*args):
                dispatch(*args)
                raise RuntimeError('fixture response loss after committed Answer')
            with mock.patch.object(self.broker, '_dispatch', side_effect=lose_response), self.assertRaises(BrowserRequestUnknown):
                self.request('/api/v1/decisions/' + card.id + '/answer', {'choice': 'defer'}, action=action)
            self.brain.conversational_intent('/pause')
            proof = self.broker.effect_projection(self.binding, action.id, historical=True)
            self.assertEqual(proof['result']['choice'], 'defer')
            self.assertEqual(proof['result']['status'], 'recorded')
            self.assertEqual(len(self.graph.neighbors(card.id, edge_type='answers', direction='in')), 1)
