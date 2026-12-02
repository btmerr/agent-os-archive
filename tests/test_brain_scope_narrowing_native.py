"""Real Goal grants, leased Jobs and draft publication; no model providers."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest import mock

from agentos import brain_delegation, brain_scope_narrowing as narrowing
from agentos.brain import OperatorBrain
from agentos.oracle.planner import Planner
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tests.native_case import NativeCase
from tests.support import wait_until
from tests.support_brain import ScriptedTransport, proposal
from tests.test_submit_spec import _git, _spec


class ScopeNarrowingNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='native-scope-narrowing-')))
        self.repo = self.root / 'repo'; self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Disposable scope fixture\n')
        _git(self.repo, 'add', '.'); _git(self.repo, 'commit', '-m', 'Initial')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=BlobStore(self.root / 'blobs'))
        host = self.identities.host(self.scope.workspace, 'scope fixture')
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        persistence = PostgresServicePersistence(self.graph, host=host, blobs=self.graph.blobs, notification_channels=[])
        self.provider = ScriptedTransport()
        self.service = MissionService(self.graph, state_root=self.root / 'state', persistence=persistence,
            engines={'claude': object(), 'codex': object()}, oracle_transports={'claude': self.provider, 'codex': ScriptedTransport()})
        self.addCleanup(self.service.notifier.close)
        self.jobs = ServiceJobs(self.service); self.addCleanup(self.jobs.close)
        self.completed = Event()
        original = self.jobs._run
        def observed(*args):
            try:
                return original(*args)
            finally:
                self.completed.set()
        self.jobs._run = observed
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.view = self.service.submit_spec(spec=_spec(
            writable_paths=['docs/widget.md', 'docs/optional.md']), repo_root=str(self.repo),
            execution_engine='claude', review_engine='codex')
        from agentos.intent_trace import resolve_origin_idea
        self.idea = resolve_origin_idea(self.graph, self.graph.require(self.view['mission_id']))
        self.goal = self.brain.nudge('Complete Idea ' + self.idea.id + ' and Mission ' + self.view['mission_id'])
        self.target = {'conversation_id': self.view['conversation_id'],
            'expected_conversation_id': self.view['conversation_id'],
            'message': 'Keep every criterion and check; narrow the draft to its original one-file task.',
            'amendments': {'scope': {'writable_paths': ['docs/widget.md'], 'limits': {'max_files': 1}}}}
        self.enterContext(mock.patch.object(Planner, '_turn', side_effect=AssertionError('a typed scope amendment called a provider')))

    def grant(self, *, planning=True):
        decision = self.graph.require(self.brain.conversational_intent('/delegate-approvals')['decision_id'])
        if not planning:
            payload = deepcopy(decision.payload)
            payload['action_classes'].remove('plan_queued')
            decision = self.graph.put_node('Decision', payload, {'creator': self.brain.actor})
            self.graph.put_edge(decision.id, self.goal['id'], 'decides')
        self.service.answer_decision(decision_id=decision.id, choice='authorize',
            approver=str(self.scope.principal), channel='browser')
        return decision

    def choose(self, target=None):
        self.provider.responses.append({**proposal('reply', target or self.target), 'bind_mission': self.view['mission_id']})
        return self.brain.step()

    def finished(self, result):
        identity = result['result']['job_id']
        wait_until(self.completed.is_set, describe='Native narrowing worker did not finish',
            evidence=lambda: self.jobs.get(identity))
        view = self.jobs.get(identity)
        self.assertIn(view['status'], {'done', 'error'}, view)
        return view

    def test_existing_pending_card_resumes_as_one_exact_narrowing_job_without_owner_answer(self):
        self.grant()
        with mock.patch.object(narrowing, 'active', return_value=None):
            pending = self.choose()
        self.assertEqual(pending['status'], 'awaiting_human', pending)
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        job = self.finished(result)
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result']['state'], 'SPEC_READY', job)
        revised = job['result']['mission']
        self.assertEqual(revised['writable_paths'], ['docs/widget.md'])
        self.assertEqual(revised['limits']['max_files'], 1)
        for field in ('goal', 'outcome', 'success_criteria', 'verification_commands', 'excluded_scope',
                      'engine', 'engine_mix', 'model', 'execution_effort'):
            self.assertEqual(revised[field], self.view['mission'][field], field)
        self.assertEqual(self.service._mission_row(job['result']['mission_id'])['state'], 'SPEC_READY')
        self.assertEqual(self.graph.nodes_of_type('Run'), [])
        answers = self.graph.neighbors(pending['decision_id'], edge_type='answers', direction='in')
        self.assertEqual([node.payload['choice'] for _, node in answers], ['withdrawn'])
        self.assertEqual(len(self.provider.calls), 1, 'Continuing the covered card must not ask a model or owner again')
        event = self.graph.require(result['event_id'])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        self.assertEqual(narrowing.result_mission_id(self.graph, event), job['result']['mission_id'])
        with self.assertRaisesRegex(Exception, 'digest_mismatch'):
            self.service.approve(mission_id=job['result']['mission_id'], digest=self.view['mission_digest'],
                base_commit=self.view['mission']['repository']['base_commit'])

    def test_grant_without_planning_permission_and_non_narrowing_controls_stay_uncovered(self):
        self.grant(planning=False)
        _classification, trust = self.brain._trust_provenance(proposal('reply', self.target))
        self.assertNotEqual(trust['authorization_mode'], 'goal_delegated')
        self.grant()
        for amendments in ({'scope': {'limits': {'max_files': 3}}},
                {'scope': {'included_scope': ['Rewrite the task']}},
                {**self.target['amendments'], 'phase_controls': {'review_engine': 'auto'}}):
            target = {**self.target, 'amendments': amendments}
            with self.subTest(amendments=amendments):
                _classification, trust = self.brain._trust_provenance(proposal('reply', target))
                self.assertNotEqual(trust['authorization_mode'], 'goal_delegated')
        self.assertEqual(self.jobs.snapshot(), [])

    def test_named_mission_alone_does_not_expand_the_grants_idea_planning_scope(self):
        self.goal = self.brain.nudge('Complete Mission ' + self.view['mission_id'])
        self.grant()
        _classification, trust = self.brain._trust_provenance(proposal('reply', self.target))
        self.assertNotEqual(trust['authorization_mode'], 'goal_delegated')
        self.assertEqual(self.jobs.snapshot(), [])

    def test_pause_after_job_admission_refuses_publication_without_poisoning_goal_batch(self):
        self.grant()
        with mock.patch.object(self.jobs, 'launch'):
            result = self.choose()
        self.assertEqual(result['status'], 'acted', result)
        event = self.graph.require(result['event_id'])
        self.brain.conversational_intent('/pause')
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Mission')}
        self.jobs.launch(result['result']['job_id'])
        job = self.finished(result)
        self.assertEqual(job['status'], 'error', job)
        self.assertEqual(job['error']['code'], narrowing.REFUSAL)
        self.assertEqual(before, {kind: len(self.graph.nodes_of_type(kind)) for kind in before})
        self.assertTrue(narrowing.non_effect_admission(self.graph, event))
        self.assertIsNone(narrowing.result_mission_id(self.graph, event))
        batch = brain_delegation.goal_ratification_batch(self.graph, goal=self.graph.require(self.goal['id']),
            brain_epoch=2, actor=self.brain.actor, owner_actors={str(self.scope.principal)})
        self.assertEqual(batch['effects'], [])

    def test_composed_proof_change_rolls_back_instead_of_narrowing_away_obligations(self):
        from agentos import planning_amendments
        self.grant()
        original = planning_amendments._payload
        def changed(*args):
            value = original(*args)
            value['verification_commands'] = []
            return value
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Mission')}
        with mock.patch.object(planning_amendments, '_payload', side_effect=changed):
            result = self.choose()
            job = self.finished(result)
        self.assertEqual(job['status'], 'error', job)
        self.assertEqual(job['error']['code'], narrowing.REFUSAL)
        self.assertEqual(before, {kind: len(self.graph.nodes_of_type(kind)) for kind in before})

    def test_current_head_body_scope_and_native_attempt_are_required(self):
        self.grant()
        _classification, trust = self.brain._trust_provenance(proposal('reply', self.target))
        binding = trust['goal_delegation']
        with self.assertRaises(Exception):
            narrowing.require(self.service, binding, {**self.target, 'message': 'An unbound message'})
        with mock.patch.object(self.jobs, 'launch'):
            result = self.choose()
        with self.assertRaisesRegex(Exception, narrowing.REFUSAL):
            self.service.reply(**self.target, planning_job_id=result['result']['job_id'])
        self.brain.nudge('A different Goal')
        with self.assertRaises(Exception):
            narrowing.require(self.service, binding, self.target)
        self.assertEqual(self.jobs.get(result['result']['job_id'])['status'], 'queued')

    def bound_service(self, graph):
        from agentos.storage.service_launch import bound_service, close_bound_service
        value = bound_service(self.service, self.service._native_reconcile.__self__, graph, executor=self.service.executor)
        self.addCleanup(close_bound_service, value)
        return value

    def test_foreign_project_and_nonowner_cannot_rebuild_a_valid_grant_binding(self):
        self.grant()
        _classification, trust = self.brain._trust_provenance(proposal('reply', self.target))
        for graph in (self.reader_graph(), ProjectGraph(self.database, self.scope, self.private, blobs=self.graph.blobs)):
            with self.subTest(project=graph.project, principal=graph.scope.principal), self.assertRaises(Exception):
                narrowing.require(self.bound_service(graph), trust['goal_delegation'], self.target)
        self.assertEqual(self.jobs.snapshot(), [])

    def test_expired_native_job_lease_cannot_publish_a_narrowed_draft(self):
        from agentos.storage.planning_attempt import PlanningAttempt
        from agentos.storage.database import StorageError
        self.grant()
        with mock.patch.object(self.jobs, 'launch'):
            result = self.choose()
        identity = result['result']['job_id']
        queued = self.jobs.get(identity)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=queued['version'], lease_seconds=1)
        attempt = PlanningAttempt(self.database, self.graph.blobs, self.scope, self.project, identity, claim['token'])
        service = self.bound_service(attempt.graph())
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Mission')}
        time.sleep(1.05)
        with self.assertRaises(StorageError):
            service.reply(**self.target, planning_job_id=identity)
        self.assertEqual(before, {kind: len(self.graph.nodes_of_type(kind)) for kind in before})

    def test_owner_approval_and_narrowing_cannot_both_change_the_same_draft(self):
        self.grant()
        with mock.patch.object(self.jobs, 'launch'):
            result = self.choose()
        def approve():
            try:
                return self.service.approve(mission_id=self.view['mission_id'], digest=self.view['mission_digest'],
                    base_commit=self.view['mission']['repository']['base_commit'], approver=str(self.scope.principal))
            except Exception as error:
                return {'refused': str(error)}
        with mock.patch.object(MissionService, '_run_effects'), ThreadPoolExecutor(max_workers=2) as pool:
            approval = pool.submit(approve)
            self.jobs.launch(result['result']['job_id'])
            job = self.finished(result)
            approved = approval.result(timeout=30)
        source = self.service._mission_row(self.view['mission_id'])
        if job['status'] == 'done':
            self.assertEqual(job['result']['state'], 'SPEC_READY', job)
            self.assertEqual(source['state'], 'CANCELLED')
            self.assertIn('refused', approved)
        else:
            self.assertEqual(source['state'], 'APPROVED', (job, approved))
            self.assertEqual(job['error']['code'], 'planning.amendment_mission_active', job)
            self.assertEqual(self.graph.planning_job_nodes('Conversation', result['result']['job_id']), [])
