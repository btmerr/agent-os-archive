"""Real native planning/retry jobs under scoped Operator grants; scripted providers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from agentos import approval_binding, brain_delegation, brain_planning, brain_trust
from agentos.brain import BrainError, OperatorBrain
from agentos.ids import content_digest
from agentos.oracle.jobs import Jobs
from agentos.oracle.transport import OracleError
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import ScriptedOracleTransport
from tests.native_case import NativeCase
from tests.support import wait_until
from tests.support_brain import ScriptedTransport, proposal
from tests.test_planning_amendments import after_prepare, include_origin_config, process_probe, write_transactions
from tests.test_submit_spec import _git, _spec


def ready():
    return {'kind': 'proposal', 'text': 'Ready to document', 'mission': _spec()}


class PlanningCapabilitiesNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='native-planning-controls-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Disposable fixture\n')
        _git(self.repo, 'add', 'README.md')
        _git(self.repo, 'commit', '-m', 'Fixture')
        self.blobs = BlobStore(self.root / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=self.blobs)
        host = self.identities.host(self.scope.workspace, 'disposable planning host')
        self.brain_provider = ScriptedTransport(engine_id='brain-fixture')
        self.planner = ScriptedOracleTransport([])
        self.service = MissionService(self.graph, state_root=self.root / 'state',
            oracle_transports={'brain-fixture': self.brain_provider, 'stub': self.planner,
                               'claude': self.planner, 'codex': self.planner},
            engines={'claude': object(), 'codex': object()},
            persistence=PostgresServicePersistence(self.graph, host=host, notification_channels=[], blobs=self.blobs))
        self.addCleanup(self.service.notifier.close)
        self.jobs = Jobs().bind(self.service)
        self.addCleanup(self.jobs.close)
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        self.idea = self.service.queue_idea('Document the fixture', str(self.repo), 'brian')['id']
        self.goal = self.brain.nudge('Plan ' + self.idea)

    def grant(self, *, old=False):
        decision, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
            idea_ids=[self.idea], repo_root=self.brain.repo_root, repository_identity=self.brain._repository_identity(),
            brain_epoch=2, actor=self.brain.actor)
        if old:
            # An old grant predates both planning retries and card bindings.
            payload = {key: value for key, value in decision.payload.items()
                       if key not in ('planning_retry_limit', 'approval_binding')}
            payload['action_classes'] = [value for value in payload['action_classes'] if value != 'planning_retry']
            decision = self.graph.put_node('Decision', payload, {'creator': self.brain.actor})
            self.graph.put_edge(decision.id, self.goal['id'], 'decides')
        self.service.answer_decision(decision_id=decision.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        return decision

    def test_publication_failure_rolls_back_native_mission_and_decision_atomically(self):
        put = self.graph.put_node
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Mission', 'Decision')}
        def fail_card(kind, *args, **kwargs):
            if kind == 'Decision':
                raise RuntimeError('fixture card append failure')
            return put(kind, *args, **kwargs)
        with patch.object(self.graph, 'put_node', side_effect=fail_card):
            with self.assertRaisesRegex(RuntimeError, 'fixture card append failure'):
                self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                         execution_engine='codex', review_engine='claude')
        self.assertEqual({kind: len(self.graph.nodes_of_type(kind)) for kind in before}, before)
        self.assertEqual(self.graph.mission_rows(limit=100), [])

    def sibling_reply_publications(self, *, uncertain=False):
        from agentos.oracle.planner import Planner
        from agentos.storage.planning_attempt import PlanningAttempt
        initial = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                           execution_engine='codex', review_engine='claude')
        parent = self.graph.require(initial['conversation_id'])
        identities, graphs = ['first-sibling', 'second-sibling'], [self.graph, self.graph]
        if uncertain:
            identities[1] = self.jobs.submit(kind='reply', request={
                'conversation_id': parent.id, 'message': 'Use the second wording.'}, launch=False)
            claim = self.jobs.store.claim(self.scope, self.project, identities[1], expected_version=0)
            graphs[1] = PlanningAttempt(self.database, self.blobs, self.scope, self.project,
                                       identities[1], claim['token']).graph()
        def publish(index):
            graph, job = graphs[index], identities[index]
            provenance = {'creator': str(self.scope.principal), 'planning_job': job}
            conversation = graph.put_node('Conversation', dict(parent.payload), provenance)
            graph.put_edge(conversation.id, parent.id, 'supersedes')
            graph.put_edge(conversation.id, self.idea, 'derived_from')
            mission = graph.put_node('Mission', dict(initial['mission']), provenance)
            graph.put_edge(conversation.id, mission.id, 'proposes')
            return Planner(graph, {}, {'codex', 'claude'}).completed_job(job)

        first, second = publish(0), publish(1)
        for view in (first, second):
            self.assertEqual([node.id for _, node in self.graph.neighbors(
                view['conversation_id'], edge_type='supersedes')], [parent.id])
        self.service._absorb_planner_view(first)
        if uncertain:
            self.jobs.store.finish(self.scope, self.project, identities[1], claim['token'],
                error_code='worker_outcome_unknown', error_detail={'code': 'fixture.response_lost'})
        return first, second, identities[1]

    def assert_refused_publication(self, view, code):
        answers = self.graph.neighbors(view['decision_id'], edge_type='answers', direction='in')
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload['choice'], 'withdrawn')
        self.assertIn(code, answers[0][1].payload['reason'])
        revision = self.graph.require(view['conversation_id'])
        failed = self.graph.head_of(revision.id)
        self.assertNotEqual(failed.id, revision.id)
        self.assertEqual(dict(failed.payload), {**dict(revision.payload), 'status': 'failed',
            'planning_failure': {'code': code, 'detail': revision.id}})
        self.assertEqual(self.graph.mission_rows(mission_id=view['mission_id'], tolerate_missing=True), [])

    def test_stale_sibling_adoption_rolls_back_and_third_reply_adopts(self):
        from agentos.storage.conversations import ConversationStore
        first, second, _ = self.sibling_reply_publications()
        with self.assertRaisesRegex(StorageError, '^storage.planning_view_stale$'):
            self.service._absorb_planner_view(second)
        self.assert_refused_publication(second, 'storage.planning_view_stale')
        self.assertEqual(self.graph.head_of(first['conversation_id']).id, first['conversation_id'])
        store = ConversationStore(self.database)
        root = self.graph.conversation_root(first['conversation_id'])
        binding = store.get(self.scope, self.project, root)
        self.assertEqual((binding['revision_id'], binding['mission_id']),
                         (first['conversation_id'], first['mission_id']))
        self.assertEqual(self.graph.neighbors(first['decision_id'], edge_type='answers', direction='in'), [])
        self.planner.turns.append(ready())
        third = self.service.reply(conversation_id=first['conversation_id'], message='Use a third wording.')
        self.assertEqual(third['state'], 'SPEC_READY')
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            third['conversation_id'], edge_type='supersedes')], [first['conversation_id']])
        binding = store.get(self.scope, self.project, root)
        self.assertEqual((binding['revision_id'], binding['mission_id']),
                         (third['conversation_id'], third['mission_id']))
        self.assertEqual(self.service._mission_row(third['mission_id'])['state'], 'SPEC_READY')

    def test_reconciliation_settles_refused_recovered_sibling_idempotently(self):
        _, second, identity = self.sibling_reply_publications(uncertain=True)
        failed = self.jobs.get(identity)
        self.assertEqual(failed['error']['code'], 'worker_outcome_unknown')
        with patch.object(self.planner, 'run_turn', side_effect=AssertionError('No inference replay')):
            settled = self.jobs.reconcile_job(identity, expected_version=failed['version'])
        self.assertIsNone(settled['result'])
        self.assertEqual(settled['disposition'], 'refused_adoption_rolled_back')
        self.assertEqual(settled['rolled_back_conversation_ids'], [second['conversation_id']])
        self.assertEqual(settled['rolled_back_mission_ids'], [second['mission_id']])
        current = self.jobs.get(identity)
        self.assertEqual((current['status'], current['attempt']), ('error', 2))
        self.assertEqual(current['error']['code'], 'storage.planning_view_stale')
        self.assertFalse(current['reconciliation_required'])
        self.assertEqual(current['attempts'][0], failed['attempts'][0])
        self.assert_refused_publication(second, 'storage.planning_view_stale')
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Answer')}
        self.assertEqual(self.jobs.reconcile_job(identity, expected_version=failed['version']), settled)
        self.assertEqual({kind: len(self.graph.nodes_of_type(kind)) for kind in before}, before)

    def test_other_adoption_refusal_propagates_without_rollback(self):
        from agentos.storage.planning_reconciliation import settle
        _, second, identity = self.sibling_reply_publications()
        refusal = StorageError('storage.planning_binding_reconciliation_required')
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Answer')}
        with patch.object(self.graph, 'absorb_planner_view', side_effect=refusal):
            for adopt in (lambda: self.service._absorb_planner_view(second),
                          lambda: settle(self.service, {'id': identity}, actor='agentos')):
                with self.assertRaises(StorageError) as caught:
                    adopt()
                self.assertIs(caught.exception, refusal)
        self.assertEqual({kind: len(self.graph.nodes_of_type(kind)) for kind in before}, before)
        self.assertEqual(self.graph.head_of(second['conversation_id']).id, second['conversation_id'])
        self.assertEqual(self.graph.neighbors(second['decision_id'], edge_type='answers', direction='in'), [])

    def test_refused_reabsorb_of_the_adopted_head_leaves_it_adopted(self):
        # 2026-11-02: tools/postgres_service_proof.py's stale re-absorb of an adopted
        # revision retired that revision through the refused-adoption rollback.
        from agentos.storage.conversations import ConversationStore
        from agentos.storage.planning_reconciliation import roll_back_refused_adoption
        first, _, _ = self.sibling_reply_publications()
        store = ConversationStore(self.database)
        root = self.graph.conversation_root(first['conversation_id'])
        binding = store.get(self.scope, self.project, root)
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Answer')}
        with self.assertRaises(StorageError):
            self.service._absorb_planner_view({'conversation_id': first['conversation_id']})
        evidence = roll_back_refused_adoption(
            self.graph, {'conversation_id': first['conversation_id']}, 'storage.planning_view_stale', actor='agentos')
        self.assertEqual(evidence['rolled_back_conversation_ids'], [])
        self.assertEqual({kind: len(self.graph.nodes_of_type(kind)) for kind in before}, before)
        self.assertEqual(self.graph.head_of(first['conversation_id']).id, first['conversation_id'])
        self.assertEqual(store.get(self.scope, self.project, root), binding)
        self.assertEqual(self.service._mission_row(first['mission_id'])['state'], 'SPEC_READY')

    def test_unanswered_scan_reads_stored_documents_and_matches_the_payload_decode(self):
        import psycopg
        from threading import get_ident
        from agentos.storage import brain_planning as storage_planning
        batch = {'questions': [{'id': 'q1', 'text': 'Which branch?'}]}
        shapes = (
            ('unanswered', {'question_batch': batch}),
            ('answered', {'question_batch': batch, 'owner_answer': {'text': 'main'}}),
            ('unanswered', {'question_batch': batch, 'owner_answer': None}),
            ('none', None),
            ('answered', {'question_batch': batch, 'owner_answer': ''}),
            ('none', {'owner_answer': {'text': 'unasked'}}),
        )
        seeded = {}
        for index in range(30):
            expected, interview = shapes[index % len(shapes)]
            payload = {'transcript': f'{index:04d}' + 'x' * 102_400}
            if interview is not None:
                payload['planning_interview'] = interview
            node = self.graph.put_node('Conversation', payload, {'creator': 'fixture'})
            seeded[node.id] = expected
        sizes = self.admin.execute('SELECT min(octet_length(payload)) FROM agentos.graph_nodes '
            'WHERE workspace_id=%s AND id=ANY(%s)', (self.scope.workspace, list(seeded))).fetchone()[0]
        self.assertGreaterEqual(sizes, 100 * 1024)
        legacy = [row[0] for row in self.admin.execute(
            "SELECT id FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Conversation' "
            "AND convert_from(payload,'UTF8')::json #>> '{planning_interview,question_batch}' IS NOT NULL "
            "AND convert_from(payload,'UTF8')::json #>> '{planning_interview,owner_answer}' IS NULL ORDER BY id",
            (self.scope.workspace, self.project)).fetchall()]
        statements, owner = [], get_ident()
        originals = {cls: cls.execute for cls in (psycopg.Cursor, psycopg.ServerCursor)}

        def recorded(cls):
            def execute(cursor, query, *args, **kwargs):
                if get_ident() == owner:
                    statements.append(str(query))
                return originals[cls](cursor, query, *args, **kwargs)
            return execute
        with ExitStack() as stack:
            for cls in originals:
                stack.enter_context(patch.object(cls, 'execute', recorded(cls)))
            found = [node.id for node in storage_planning.unanswered_conversations(self.graph)]
        self.assertEqual(found, legacy)
        self.assertEqual([identity for identity in found if identity in seeded],
                         sorted(identity for identity, expected in seeded.items() if expected == 'unanswered'))
        self.assertEqual(len([identity for identity in found if identity in seeded]), 10)
        self.assertTrue(any("query_payload #>> '{planning_interview,question_batch}'" in sql for sql in statements))
        self.assertFalse([sql for sql in statements if 'convert_from' in sql])

    def test_native_recovered_question_is_unique_exact_and_requires_explicit_approval(self):
        from agentos.oracle.planner import Planner
        from agentos.mission import mission_digest
        initial = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                           execution_engine='codex', review_engine='claude')
        source = self.graph.require(initial['conversation_id'])
        job = 'native-partial-question'
        conversation = self.graph.put_node('Conversation', dict(source.payload),
            {'creator': str(self.scope.principal), 'planning_job': job})
        self.graph.put_edge(conversation.id, self.idea, 'derived_from')
        mission = self.graph.put_node('Mission', dict(initial['mission']),
            {'creator': str(self.scope.principal), 'planning_job': job})
        self.graph.put_edge(conversation.id, mission.id, 'proposes')
        planner = Planner(self.graph, {}, {'codex', 'claude'})
        in_transaction, count_transactions = write_transactions()
        violations, probe_run, probe_popen = process_probe(in_transaction)
        ready_to_publish, issue = Barrier(2), approval_binding.issue
        def issue_together(*args, **kwargs):
            binding = issue(*args, **kwargs)
            ready_to_publish.wait(timeout=20)
            return binding
        with count_transactions, probe_run, probe_popen, patch.object(approval_binding, 'issue', side_effect=issue_together):
            with ThreadPoolExecutor(max_workers=2) as pool:
                views = list(pool.map(lambda _: planner.completed_job(job), range(2)))
        self.assertEqual(views[0]['decision_id'], views[1]['decision_id'])
        view = views[0]
        self.assertEqual(violations, [])
        self.service._absorb_planner_view(view)
        again = planner.completed_job(job)
        self.assertEqual(again['decision_id'], view['decision_id'])
        self.assertEqual(self.service._mission_row(mission.id)['decision_id'], view['decision_id'])
        cards = [node for _, node in self.graph.neighbors(mission.id, edge_type='decides', direction='in')]
        self.assertEqual([card.id for card in cards], [view['decision_id']])
        self.assertEqual(cards[0].payload['mission_digest'], mission_digest(dict(mission.payload)))
        self.assertEqual(self.graph.nodes_of_type('Answer'), [])

    def test_native_recovery_inside_reconciliation_lock_runs_no_repository_process(self):
        from agentos.oracle.planner import Planner
        initial = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                           execution_engine='codex', review_engine='claude')
        job = 'native-locked-question'
        conversation = self.graph.put_node('Conversation', dict(self.graph.require(initial['conversation_id']).payload),
            {'creator': str(self.scope.principal), 'planning_job': job})
        self.graph.put_edge(conversation.id, self.idea, 'derived_from')
        mission = self.graph.put_node('Mission', dict(initial['mission']),
            {'creator': str(self.scope.principal), 'planning_job': job})
        self.graph.put_edge(conversation.id, mission.id, 'proposes')
        in_transaction, count_transactions = write_transactions()
        violations, probe_run, probe_popen = process_probe(in_transaction)
        with count_transactions, probe_run, probe_popen, self.graph.transaction():
            view = Planner(self.graph, {}, {'codex', 'claude'}).completed_job(job)
        self.assertEqual(violations, [])
        self.assertEqual(view['mission_id'], mission.id)
        self.assertEqual(self.graph.require(view['decision_id']).payload['base_commit'],
                         mission.payload['repository']['base_commit'])

    def test_native_question_recovery_never_refreshes_approved_authority(self):
        from agentos.oracle.planner import Planner
        initial = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                           execution_engine='codex', review_engine='claude')
        job = 'native-approved-without-question'
        conversation = self.graph.put_node('Conversation', dict(self.graph.require(initial['conversation_id']).payload),
            {'creator': str(self.scope.principal), 'planning_job': job})
        self.graph.put_edge(conversation.id, self.idea, 'derived_from')
        mission = self.mission('approved-without-question', goal=initial['mission']['goal'],
                               payload=dict(initial['mission']))
        self.graph.put_edge(conversation.id, mission.id, 'proposes')
        self.advance(mission.id, ('APPROVED', 'approve'))
        before = len(self.graph.nodes_of_type('Decision'))
        with self.assertRaises(OracleError) as caught:
            Planner(self.graph, {}, {'codex', 'claude'}).completed_job(job)
        self.assertEqual(caught.exception.code, 'oracle.approval_decision_active')
        self.assertEqual(len(self.graph.nodes_of_type('Decision')), before)
        self.assertEqual(self.service._mission_row(mission.id)['state'], 'APPROVED')
        self.assertEqual(self.graph.nodes_of_type('Answer'), [])

    def test_native_card_settled_after_preflight_refuses_inside_approval_commit(self):
        from agentos.service import ServiceError
        from agentos.approval_persistence import commit
        view = self.service.submit_spec(spec=_spec(verification_commands=[
            ['python3', '-c', "from pathlib import Path; assert Path('README.md').is_file()"]]),
            repo_root=str(self.repo), execution_engine='codex', review_engine='claude')
        def settle_then_commit(*args, **kwargs):
            answer = self.graph.put_node('Answer', {'choice': 'discard'}, {'creator': str(self.scope.principal)})
            self.graph.put_edge(answer.id, view['decision_id'], 'answers')
            return commit(*args, **kwargs)
        with patch('agentos.brain_delegation.commit_approval', side_effect=settle_then_commit):
            with self.assertRaises(ServiceError) as caught:
                self.service.approve(mission_id=view['mission_id'], digest=view['mission_digest'],
                                     base_commit=view['mission']['repository']['base_commit'])
        self.assertEqual(caught.exception.code, 'decision.already_answered')
        self.assertEqual(self.service._mission_row(view['mission_id'])['state'], 'SPEC_READY')
        self.assertEqual([node.payload['choice'] for node in self.graph.nodes_of_type('Answer')], ['discard'])

    def test_foreign_native_card_cannot_bind_local_approval(self):
        from agentos.service import ServiceError
        view = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                       execution_engine='codex', review_engine='claude')
        private = ProjectGraph(self.database, self.scope, self.private, blobs=self.blobs)
        foreign = private.put_node('Decision', dict(self.graph.require(view['decision_id']).payload),
                                   {'creator': str(self.scope.principal)})
        with self.assertRaises(ServiceError) as caught:
            approval_binding.require_mission_decision(self.graph, view['mission_id'], view['mission'], foreign.id)
        self.assertEqual(caught.exception.code, 'approve.decision_missing')

    def settle(self, identity):
        self.assertTrue(wait_until(lambda: self.jobs.get(identity)['status'] in ('done', 'error'), timeout=30))
        return self.jobs.get(identity)

    def start(self, *turns, old=False):
        self.grant(old=old)
        self.planner.turns.extend(turns)
        self.brain_provider.responses.append(proposal('plan_queued', {'idea_id': self.idea, 'engine': 'stub',
            'execution_engine': 'claude', 'review_engine': 'codex'}))
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(result['event_id'])))
        return self.settle(result['result']['job_id'])

    def test_queued_planner_receives_recorded_goal_without_changing_idea(self):
        original = self.graph.require(self.idea)
        statement = 'Plan ' + self.idea + '. At most two files. No new CLI.'
        self.goal = self.brain.nudge(statement)
        job = self.start({'kind': 'message', 'text': '1. Should the repair use the existing helper or its caller?'})
        self.assertEqual(job['status'], 'done', job)
        goal_context = '\n\nOwner Goal recorded when planning was requested:\n' + statement
        self.assertEqual(job['request']['planning_goal'], goal_context)
        recorded = original.payload['text'] + goal_context
        self.assertIn(recorded, self.planner.prompts[0])
        conversation = self.graph.require(job['result']['conversation_id'])
        self.assertEqual(conversation.payload['turns'][0]['text'], recorded)
        self.assertEqual(conversation.payload['work_binding']['revision_digest'], original.digest)
        self.assertEqual(self.graph.require(self.idea).payload, original.payload)

    def test_ordinary_queued_job_keeps_original_idea_input(self):
        original = self.graph.require(self.idea)
        self.planner.turns.append({'kind': 'message', 'text': '1. Should the repair use the existing helper or its caller?'})
        identity = self.jobs.submit(kind='plan_queued_idea', request={
            'idea_id': self.idea, 'engine': 'stub',
            'execution_engine': 'claude', 'review_engine': 'codex'})
        job = self.settle(identity)
        self.assertEqual(job['status'], 'done', job)
        self.assertNotIn('planning_goal', job['request'])
        self.assertNotIn('Owner Goal recorded', self.planner.prompts[0])
        conversation = self.graph.require(job['result']['conversation_id'])
        self.assertEqual(conversation.payload['turns'][0]['text'], original.payload['text'])

    def retry(self, job):
        self.brain_provider.responses.append(proposal('retry_planning', {
            'job_id': job['job_id'], 'expected_version': job['version']}))
        return self.brain.step()

    def clarified_mission(self):
        """An actual old-style claimed reply settles without proposing a Mission."""
        self.retained_spec = _spec(goal='Pin the independent reviewer',
            included_scope=['Preserve the existing behavior while setting the review control'],
            success_criteria=['The existing behavior remains covered by its verification'],
            writable_paths=['agentos/service.py'])
        view = self.service.submit_spec(spec=self.retained_spec, repo_root=str(self.repo),
            execution_engine='claude', review_engine='auto')
        self.retained = self.graph.require(view['mission_id'])
        self.goal = self.brain.nudge('Complete Mission ' + self.retained.id)
        card = self.brain.conversational_intent('/delegate-maintenance ' + self.retained.id)
        self.service.answer_decision(decision_id=card['decision_id'], choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        state, digest = self.brain.sense()
        row = next(row for row in state['missions'] if row['mission_id'] == self.retained.id)
        self.legacy_claim = self.service.claim_operator_brain_action(mission_id=self.retained.id,
            mission_version=row['version'], world_digest=digest, action='reply', actor=self.brain.actor)
        self.clarification = 'Set review_engine to codex through the structured control; prose cannot change it.'
        self.planner.turns.append({'kind':'message', 'text':self.clarification})
        result = self.service.reply(conversation_id=view['conversation_id'],
            message='Preserve the Mission and set independent Codex review.', actor=str(self.scope.principal))
        self.assertEqual(result['state'], 'PLANNING')
        self.current_conversation = result['conversation_id']
        self.assertNotIn('planning_interview', self.graph.require(self.current_conversation).payload)
        # A real overlapping base movement makes readiness block approval.
        target = self.repo / 'agentos/service.py'
        target.parent.mkdir(exist_ok=True)
        target.write_text('# Current main changed the same path\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'Move the observed base')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        return view

    def correction(self, conversation_id, *, accepted, reply='Restore the writable path.'):
        return self.graph.put_node('Event', {'kind': 'oracle.readiness_correction', 'engine': 'stub',
            'conversation_id': conversation_id, 'blocking_check_ids': ['scope.base_overlap'],
            'corrective_reply': reply, 'accepted': accepted,
            'outcome': 'accepted' if accepted else 'still_blocked'}, {'creator': 'oracle'})

    def projection(self, view, conversation_id):
        return brain_planning.conversation_projection(self.graph,
            {'mission_id': view['mission_id'], 'conversation_id': conversation_id})

    def test_still_blocked_correction_on_the_head_is_projected(self):
        view = self.clarified_mission()
        self.correction(self.current_conversation, accepted=True)
        event = self.correction(self.current_conversation, accepted=False, reply='x' * 4500)
        # The row already names the head, so the planner response itself returns early.
        projected = self.projection(view, self.current_conversation)['readiness_correction']
        self.assertEqual(projected['event_id'], event.id)
        self.assertEqual(projected['outcome'], 'still_blocked')
        self.assertEqual(projected['blocking_check_ids'], ['scope.base_overlap'])
        self.assertEqual(projected['corrective_reply'], 'x' * 4000)
        self.assertTrue(projected['corrective_reply_truncated'])
        self.assertIn('still blocked', projected['next_action'])
        self.assertIn('corrective_reply', projected['next_action'])
        self.assertIn('readiness_correction', self.projection(view, view['conversation_id']))

    def test_accepted_newest_correction_or_superseded_head_is_not_projected(self):
        view = self.clarified_mission()
        self.correction(view['conversation_id'], accepted=False)
        self.assertNotIn('readiness_correction', self.projection(view, view['conversation_id']))
        self.correction(self.current_conversation, accepted=False)
        self.correction(self.current_conversation, accepted=True)
        self.assertNotIn('readiness_correction', self.projection(view, self.current_conversation))

    def amendment(self, **target):
        return {**proposal('reply', {'conversation_id':self.current_conversation,
            'expected_conversation_id':self.current_conversation,
            'message':'Set the explicit Codex reviewer and preserve every other approved field.',
            'amendments':{'phase_controls':{'review_engine':'codex'}}, **target}),
            'bind_mission':self.retained.id}

    def test_completed_control_clarification_is_visible_and_model_amendment_keeps_authority(self):
        original = self.clarified_mission()
        state, _ = self.brain.sense()
        row = next(row for row in state['missions'] if row['mission_id'] == self.retained.id)
        self.assertFalse(row['spec_readiness']['ready'])
        self.assertEqual(row['conversation_id'], self.current_conversation)
        continuation = row['planning_continuation']
        self.assertEqual(continuation['message'], self.clarification)
        self.assertEqual(continuation['conversation_digest'], self.graph.require(self.current_conversation).digest)
        self.assertEqual(state['planning_questions'], [])
        self.brain_provider.responses.append(proposal('report_only', {'message':'The planner needs a structured control.'}))
        self.assertEqual(self.brain.step()['status'], 'reported')
        self.assertEqual(self.jobs.snapshot(), [])
        self.brain_provider.responses.append(self.amendment())
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        job = self.settle(result['result']['job_id'])
        self.assertEqual(job['status'], 'done', job)
        revised = self.graph.require(job['result']['mission_id'])
        self.assertEqual(revised.payload['engine_mix']['review'], 'codex')
        self.assertEqual(revised.payload['engine_mix']['review_mode'], 'explicit')
        for field in ('model', 'execution_effort', 'writable_paths', 'limits', 'success_criteria', 'authority_envelope'):
            self.assertEqual(revised.payload[field], self.retained.payload[field], field)
        self.assertEqual(len(self.planner.calls), 1, 'A structured amendment must not spend another model turn')
        effect = self.graph.require(result['event_id'])
        self.assertEqual(effect.payload['mission_version'], row['version'])
        self.assertEqual(effect.payload['goal_delegation']['mission_version'], row['version'])
        self.assertEqual(self.graph.require(self.legacy_claim['claim_id']).payload['action'], 'reply')
        self.assertNotEqual(job['result']['conversation_id'], original['conversation_id'])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, effect))

    def test_amendment_stale_head_and_foreign_family_cannot_publish(self):
        original = self.clarified_mission()
        for changed in ({'expected_conversation_id':original['conversation_id']},
                        {'conversation_id':self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                            execution_engine='claude', review_engine='codex')['conversation_id']}):
            with self.subTest(changed=changed):
                self.brain_provider.responses.append(self.amendment(**changed))
                result = self.brain.step()
                if result['status'] == 'acted':
                    job = self.settle(result['result']['job_id'])
                    self.assertEqual(job['status'], 'error', job)
                    self.assertEqual(job['error']['code'], 'planning.amendment_stale')
                else:
                    self.assertEqual(result['code'], 'brain.mission_binding_mismatch', result)
                self.assertEqual(self.graph.head_of(self.current_conversation).id, self.current_conversation)
                self.assertEqual(self.service._mission_row(self.retained.id)['state'], 'SPEC_READY')

    def test_concurrent_same_head_amendments_publish_at_most_one_successor(self):
        self.clarified_mission()
        request = {**self.amendment()['target'], 'actor':str(self.scope.principal)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            identities = list(pool.map(lambda _: self.jobs.submit(kind='reply', request=request), range(2)))
        jobs = [self.settle(identity) for identity in identities]
        self.assertEqual(sorted(job['status'] for job in jobs), ['done', 'error'])
        # The loser may observe either the advanced head or the winner's active Mission.
        self.assertIn(next(job for job in jobs if job['status'] == 'error')['error']['code'],
                      {'planning.amendment_stale', 'planning.amendment_mission_active'})
        successor = next(job['result']['mission_id'] for job in jobs if job['status'] == 'done')
        linked = [node.id for _, node in self.graph.neighbors(self.retained.id,
            edge_type='supersedes', direction='in') if node.type == 'Mission']
        self.assertEqual(linked, [successor])
        conversations = [node.id for _, node in self.graph.neighbors(self.current_conversation,
            edge_type='supersedes', direction='in') if node.type == 'Conversation']
        self.assertEqual(len(conversations), 1)
        self.assertEqual(len(self.planner.calls), 1)

    def test_changed_mission_version_refuses_amendment_before_job_submission(self):
        self.clarified_mission()
        self.brain_provider.responses.append(self.amendment())
        execute = self.brain._execute
        def move_then_execute(item, **kwargs):
            self.advance(self.retained.id, ('CANCELLED', 'cancel'))
            return execute(item, **kwargs)
        with patch.object(self.brain, '_execute', side_effect=move_then_execute):
            result = self.brain.step()
        self.assertEqual(result['status'], 'failure', result)
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.graph.head_of(self.current_conversation).id, self.current_conversation)

    def test_plain_reply_still_meets_the_original_operational_claim(self):
        self.clarified_mission()
        self.brain_provider.responses.append({**proposal('reply', {
            'conversation_id':self.current_conversation, 'message':'Retry the old prose correction.'}),
            'bind_mission':self.retained.id})
        result = self.brain.step()
        self.assertEqual(result['code'], 'brain.mission_action_duplicate', result)
        self.assertEqual(result['result']['claim_id'], self.legacy_claim['claim_id'])
        self.assertEqual(self.jobs.snapshot(), [])

    def test_stale_agent_os_spec_records_controls_without_publishing_a_ready_mission(self):
        _git(self.repo, 'remote', 'add', 'origin', 'https://github.com/btmerr/agent-os-v1.git')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.clarified_mission()
        self.assertEqual(self.retained.payload['repository']['slug'], 'btmerr/agent-os-v1')
        before = {row['mission_id'] for row in self.graph.mission_rows(limit=100)}
        self.brain_provider.responses.append(self.amendment())
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        job = self.settle(result['result']['job_id'])
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result']['state'], 'PLANNING')
        self.assertNotIn('mission_id', job['result'])
        current = self.graph.head_of(self.current_conversation)
        self.assertEqual(current.payload['engine_mix']['review'], 'codex')
        self.assertEqual({row['mission_id'] for row in self.graph.mission_rows(limit=100)}, before)
        self.assertEqual(self.service._mission_row(self.retained.id)['state'], 'SPEC_READY')
        state, _ = self.brain.sense()
        row = next(row for row in state['missions'] if row['mission_id'] == self.retained.id)
        self.assertEqual(row['conversation_id'], current.id)
        blockers = row['planning_continuation']['readiness']['first_blocking_checks']
        self.assertIn('base_freshness', {item['id'] for item in blockers})
        self.assertFalse(row['spec_readiness']['ready'])
        self.assertEqual(len(self.planner.calls), 1)
        from agentos.oracle.planner import Planner
        recovered = Planner(self.graph, {}, {'codex', 'claude'}).completed_job(job['job_id'])
        self.assertEqual(recovered['state'], 'PLANNING')
        self.assertNotIn('mission_id', recovered)
        # Continue the new Conversation through its ordinary action path.
        # The old Mission-version claim remains a real completed operation.
        self.planner.turns.append({'kind':'proposal', 'text':'Replanned against the observed current base.',
                                  'mission':self.retained_spec})
        state, digest = self.brain.sense()
        row = next(row for row in state['missions'] if row['mission_id'] == self.retained.id)
        self.brain_provider.responses.append({'world_digest':digest,
            'mission_actions':[{**proposal('report_only', {'message':'Continuing the corrected planning controls.'}),
                'mission_id':self.retained.id, 'mission_version':row['version']}],
            'actions':[proposal('reply', {'conversation_id':current.id,
                'message':'Replan against current main. Preserve the explicit reviewer, model, scope and criteria.'})]})
        resumed = self.brain.step()
        reply = next(item for item in resumed['results'] if item.get('action') == 'reply')
        self.assertEqual(reply['status'], 'acted', reply)
        settled = self.settle(reply['result']['job_id'])
        self.assertEqual(settled['status'], 'done', settled)
        fresh = self.graph.require(settled['result']['mission_id'])
        self.assertEqual(fresh.payload['repository']['slug'], 'btmerr/agent-os-v1')
        self.assertEqual(fresh.payload['repository']['base_commit'], _git(self.repo, 'rev-parse', 'HEAD'))
        self.assertEqual(fresh.payload['engine_mix']['review'], 'codex')
        self.assertEqual(fresh.payload['engine_mix']['review_mode'], 'explicit')
        self.assertEqual(self.service._mission_row(self.retained.id)['state'], 'CANCELLED')
        self.assertIn(self.retained.id, {node.id for _, node in self.graph.neighbors(fresh.id, edge_type='supersedes')})
        self.assertEqual(self.graph.require(self.legacy_claim['claim_id']).payload['action'], 'reply')

    def assert_goal_retry_outcome(self, result, mission_id):
        batch = brain_delegation.goal_ratification_batch(self.graph,
            goal=self.graph.require(self.goal['id']), brain_epoch=2,
            actor=self.brain.actor, owner_actors={str(self.scope.principal)})
        effect = next(row for row in batch['effects'] if row['action_event_id'] == result['event_id'])
        self.assertTrue(effect['audit'])
        self.assertEqual(effect['mission_id'], mission_id)
        self.assertEqual(effect['terminal_state'], 'SPEC_READY')
        self.assertEqual(effect['acceptance_signal'], 'not_recorded')

    def test_phase_controls_and_same_job_retry_keep_model_scope_and_authority(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        self.assertEqual(first['error']['code'], 'oracle.proposal_incomplete', first)
        request = first['request']
        result = self.retry(first)
        self.assertEqual(result['status'], 'acted', result)
        self.assertEqual(result['result']['job_id'], first['job_id'])
        second = self.settle(first['job_id'])
        self.assertEqual(second['status'], 'done', second)
        self.assertEqual(second['request'], request)
        self.assertEqual(second['attempt'], 2)
        self.assertEqual(second['request']['actor'], str(self.scope.principal))
        mission = second['result']['mission']
        self.assertEqual(mission['engine_mix']['execution'], 'claude')
        self.assertEqual(mission['engine_mix']['review'], 'codex')
        self.assertEqual(mission['engine_mix']['review_mode'], 'explicit')
        self.assertEqual(mission['model'], 'claude-opus-5-5')
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(result['event_id'])))
        self.assert_goal_retry_outcome(result, second['result']['mission_id'])
        self.assertEqual(len(self.jobs.snapshot()), 1)
        self.assertEqual(len(self.planner.calls), 2)
        with self.assertRaisesRegex(BrainError, 'planning_job_stale'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': {
                'job_id': first['job_id'], 'expected_version': first['version']}})

    def test_resumed_observations_still_produce_one_authorized_native_planning_job(self):
        from tests.test_brain_tools import ContextSessionTransport
        self.grant()
        self.planner.turns.append(ready())
        provider = ContextSessionTransport(
            proposal('sense', {'sense':'read_file', 'args':{'path':'README.md'}}),
            proposal('sense', {'sense':'node_detail', 'args':{'node_id':self.idea}}),
            proposal('plan_queued', {'idea_id':self.idea, 'engine':'stub',
                'execution_engine':'claude', 'review_engine':'codex'}), engine_id='brain-fixture')
        self.service.transports['brain-fixture'] = provider
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        self.assertEqual(len(provider.calls), 3)
        self.assertIn('standing_intent', provider.calls[0]['prompt'])
        self.assertNotIn('standing_intent', provider.calls[1]['prompt'])
        self.assertNotIn('Disposable fixture', provider.calls[2]['prompt'])
        self.assertIn(self.idea, provider.calls[2]['prompt'])
        self.assertIn('used 2 of', provider.calls[2]['prompt'])
        job = self.settle(result['result']['job_id'])
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['request']['idea_id'], self.idea)
        self.assertEqual(job['request']['actor'], str(self.scope.principal))
        self.assertEqual(job['result']['mission']['engine_mix']['review'], 'codex')
        self.assertEqual(len(self.jobs.snapshot()), 1)
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense', limit=10)), 2)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(result['event_id'])))

    def test_mixed_core_approval_and_overlapping_ready_spec_deferral_remain_independent(self):
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        views = [self.service.submit_spec(spec=_spec(goal=label,
            included_scope=['Repair the shared implementation path '
                            + 'so every recovery step keeps its observable behavior ' * 40],
            writable_paths=['agentos/service.py']),
            repo_root=str(self.repo), execution_engine='claude', review_engine='codex')
            for label in ('Core recovery', 'Kimi owner settings')]
        core, kimi = [view['mission_id'] for view in views]
        self.brain.nudge('Complete the existing Missions ' + core + ' and ' + kimi)
        grant = self.brain.conversational_intent('/delegate-maintenance ' + core + ' ' + kimi)
        self.service.answer_decision(decision_id=grant['decision_id'], choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        state, digest = self.brain.sense()
        rows = {row['mission_id']:row for row in state['missions']}
        from agentos.brain import _low_success_shape
        self.assertTrue(all(row['spec_readiness']['ready'] for row in rows.values()))
        self.assertTrue(_low_success_shape(rows[kimi]['spec_readiness']))
        reason = 'Keep the core repair together because its long scope covers the same changed path.'
        defer = 'Defer Kimi until the overlapping core implementation is finished.'
        self.brain_provider.responses.append({'world_digest':digest, 'actions':[], 'mission_actions':[
            {**proposal('approve', {'mission_id':core}, message=reason),
             'mission_id':core, 'mission_version':rows[core]['version']},
            {**proposal('report_only', {'message':defer}),
             'mission_id':kimi, 'mission_version':rows[kimi]['version']}]})
        # Native approval, grants, claims and workflow commit are real.
        # Execution after approval is external to this controller regression.
        with patch.object(self.service, '_run_effects'), \
             patch.object(self.service, 'start_run', return_value={'state':'RUNNING'}) as start:
            result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        actions = {row['mission_id']:row for row in result['results']}
        self.assertEqual(actions[core]['action'], 'approve')
        self.assertEqual(actions[kimi]['action'], 'report_only')
        self.assertEqual(actions[kimi]['report'], defer)
        start.assert_called_once_with(mission_id=core)
        self.assertEqual(self.service._mission_row(core)['state'], 'APPROVED')
        self.assertEqual(self.service._mission_row(kimi)['state'], 'SPEC_READY')
        self.assertEqual(self.graph.neighbors(views[1]['decision_id'], edge_type='answers', direction='in'), [])
        approval = self.graph.require(actions[core]['event_id'])
        self.assertEqual(approval.payload['spec_shape_rationale'], reason)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, approval))
        claims = self.graph.events_with_kind_prefix(kind_prefix='operator_brain.effect_claimed',
            payload_equals={'mission_id':kimi}, limit=10)
        self.assertEqual(claims, [])
        self.assertEqual(self.jobs.snapshot(), [])

    def uncertain_continuation(self, *, corrupt=None):
        from agentos.storage.job_service import invoke
        from agentos.storage.planning_attempt import PlanningAttempt
        head = self.graph.head_of(self.current_conversation)
        request = {**self.amendment()['target'], 'conversation_id':head.id, 'expected_conversation_id':head.id}
        identity = self.jobs.submit(kind='reply', request=request, launch=False)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=0)
        attempt = PlanningAttempt(self.database, self.blobs, self.scope, self.project, identity, claim['token'])
        bound = attempt.graph()
        if corrupt is None:
            result = invoke(self.service, 'reply', bound, dict(claim['request']), identity,
                            self.root / 'uncertain-continuation.jsonl')
        else:
            result = self.partial_continuation(bound, identity, claim['request'], head, corrupt)
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
            error_code='worker_outcome_unknown', error_detail={'code':'fixture.response_lost'})
        late = result.pop('_late_event', None)
        if late is not None:
            event = self.graph.put_node('Event', late, {'creator':str(self.scope.principal)})
            self.graph.put_edge(result['conversation_id'], event.id, 'produced')
        return self.jobs.get(identity), result, attempt

    def partial_continuation(self, graph, identity, request, parent, corrupt):
        from agentos.planning_amendments import CONTINUATION_KIND
        actor = str(self.scope.principal)
        payload = deepcopy(dict(parent.payload))
        payload['engine_mix']['review'] = 'auto' if corrupt == 'controls' else 'codex'
        turn = {'role':actor, 'kind':'planning_amendment', 'text':request['message'],
                'amendments':request['amendments']}
        if corrupt == 'changes':
            turn['amendments'] = {'phase_controls':{'review_engine':'auto'}}
        payload['turns'].append(turn)
        # An inherited interview must not excuse a missing typed amendment publication.
        payload['planning_interview'] = {'question_batch':'Old question', 'owner_answer':'Already answered'}
        head = graph.put_node('Conversation', payload,
            {'creator':actor, 'planning_job':identity, 'amendment_of':parent.id})
        graph.put_edge(head.id, parent.id, 'supersedes')
        result = {'state':'PLANNING', 'conversation_id':head.id}
        if corrupt != 'missing':
            writer = graph
            if corrupt in {'publisher', 'edge_publisher'}:
                from agentos.storage.database import Scope
                self.identities.membership(self.scope.workspace, self.project, self.reader, 'owner')
                writer = ProjectGraph(self.database, Scope(self.scope.workspace, self.reader), self.project, blobs=self.blobs)
            checks = [{'id':'base_freshness', 'severity':'blocking', 'status':'stale-with-writable-path-overlap'}]
            evidence = {'kind':CONTINUATION_KIND,
                'conversation_id':parent.id if corrupt == 'head' else head.id,
                'source_mission_id':'another-mission' if corrupt == 'source' else self.retained.id,
                'readiness':{} if corrupt == 'malformed' else {
                    'first_blocking_checks':checks, 'post_correction_blocking_checks':checks},
                'message':'Controls recorded; replan the stale base.'}
            if corrupt == 'late':
                result['_late_event'] = evidence
            else:
                event = (writer if corrupt == 'publisher' else graph).put_node('Event', evidence, {'creator':actor})
                (writer if corrupt == 'edge_publisher' else graph).put_edge(head.id, event.id, 'produced')
        return result

    def test_reconciliation_recovers_committed_readiness_continuation_without_replay(self):
        _git(self.repo, 'remote', 'add', 'origin', 'https://github.com/btmerr/agent-os-v1.git')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.clarified_mission()
        failed, published, attempt = self.uncertain_continuation()
        self.assertEqual(published['state'], 'PLANNING')
        self.assertIn('planning_continuation', published)
        calls = len(self.planner.calls)
        with patch.object(self.planner, 'run_turn', side_effect=AssertionError('No inference replay')), \
             patch.object(self.service, 'start_run', side_effect=AssertionError('No work launch')):
            recovered = self.jobs.reconcile_job(failed['job_id'], expected_version=failed['version'])
        self.assertEqual(recovered['disposition'], 'publication_recovered')
        self.assertEqual(recovered['result'], published)
        self.assertFalse(recovered['provider_called'] or recovered['work_launched'])
        self.assertEqual(recovered['provider_outcome'], 'not_inferred')
        current = self.jobs.get(failed['job_id'])
        self.assertEqual((current['status'], current['attempt']), ('done', 2))
        self.assertEqual(current['attempts'][0], failed['attempts'][0])
        self.assertEqual(len(self.planner.calls), calls)
        self.assertEqual(self.graph.neighbors(published['conversation_id'], edge_type='proposes'), [])
        self.assertEqual(self.service._mission_row(self.retained.id)['state'], 'SPEC_READY')
        self.assertEqual(self.jobs.reconcile_job(failed['job_id'], expected_version=failed['version']), recovered)
        with self.assertRaises(StorageError):
            attempt.graph().put_node('Event', {'kind':'late-worker-write'}, {'creator':'fixture'})

    def test_reconciliation_refuses_missing_mismatched_or_foreign_continuation(self):
        self.clarified_mission()
        for corrupt in ('malformed', 'head', 'source', 'changes', 'controls',
                        'publisher', 'edge_publisher', 'late'):
            with self.subTest(corrupt=corrupt):
                failed, _, _ = self.uncertain_continuation(corrupt=corrupt)
                expected = 'publication_principal_mismatch' if corrupt == 'publisher' else 'partial_publication'
                with self.assertRaisesRegex(StorageError, expected):
                    self.jobs.reconcile_job(failed['job_id'], expected_version=failed['version'])
                retained = self.jobs.get(failed['job_id'])
                self.assertEqual(retained['version'], failed['version'])
                self.assertEqual(retained['attempt'], 1)
                self.assertTrue(retained['reconciliation_required'])

    def test_reconciliation_settles_continuation_missing_its_publication(self):
        self.clarified_mission()
        failed, published, _ = self.uncertain_continuation(corrupt='missing')
        with patch.object(self.planner, 'run_turn', side_effect=AssertionError('No inference replay')), \
             patch.object(self.service, 'start_run', side_effect=AssertionError('No work launch')):
            settled = self.jobs.reconcile_job(failed['job_id'], expected_version=failed['version'])
        self.assertEqual(settled['disposition'], 'partial_publication_rolled_back')
        self.assertEqual(settled['rolled_back_conversation_ids'], [published['conversation_id']])
        self.assertIsNone(settled['result'])
        current = self.jobs.get(failed['job_id'])
        self.assertFalse(current['reconciliation_required'])
        self.assertEqual((current['status'], current['attempt']), ('error', 2))
        self.assertFalse(settled['provider_called'] or settled['work_launched'])
        self.assertEqual(self.jobs.reconcile_job(failed['job_id'], expected_version=failed['version']), settled)

    def test_reconciliation_settles_a_system_reply_only_for_its_accepting_principal(self):
        from types import SimpleNamespace
        from agentos import gate_reissue
        from agentos.storage.database import Scope
        from agentos.storage.planning_reconciliation import SETTLED_WITHOUT_PROPOSAL
        self.identities.membership(self.scope.workspace, self.project, self.reader, 'owner')
        other = ProjectGraph(self.database, Scope(self.scope.workspace, self.reader), self.project, blobs=self.blobs)
        for name, graph in (('service', self.graph), ('other principal', other)):
            with self.subTest(accepted_by=name):
                identity = 'system-reply-' + name.replace(' ', '-')
                request = {'conversation_id': 'conversation-fixture', 'message': 'Correct the red module.',
                           'actor': gate_reissue.ACTOR}
                gate_reissue._accept_reply(SimpleNamespace(graph=graph), identity, request,
                                           {'actor': gate_reissue.ACTOR, 'source_kind': 'gate_corrective'})
                claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=0)
                # A release fences the worker before it publishes anything.
                self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
                                       error_code='worker_outcome_unknown')
                failed = self.jobs.get(identity)
                if graph is other:
                    with self.assertRaisesRegex(StorageError, 'identity_unproven'):
                        self.jobs.reconcile_job(identity, expected_version=failed['version'])
                    self.assertTrue(self.jobs.get(identity)['reconciliation_required'])
                    continue
                with patch.object(self.planner, 'run_turn', side_effect=AssertionError('No inference replay')):
                    settled = self.jobs.reconcile_job(identity, expected_version=failed['version'])
                self.assertEqual(settled['job_owner'], str(self.scope.principal))
                current = self.jobs.get(identity)
                self.assertFalse(current['reconciliation_required'])
                self.assertEqual(current['error']['code'], SETTLED_WITHOUT_PROPOSAL)

    def test_reconciliation_still_recovers_an_ordinary_planning_interview(self):
        from agentos.storage.job_service import invoke
        from agentos.storage.planning_attempt import PlanningAttempt
        question = '1. Should the documentation show a short example or a detailed walkthrough?'
        self.planner.turns.append({'kind':'message', 'text':question})
        identity = self.jobs.submit(kind='plan_queued_idea', request={'idea_id':self.idea, 'engine':'stub',
            'execution_engine':'claude', 'review_engine':'codex'}, launch=False)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=0)
        attempt = PlanningAttempt(self.database, self.blobs, self.scope, self.project, identity, claim['token'])
        published = invoke(self.service, 'plan_queued_idea', attempt.graph(), dict(claim['request']), identity,
                           self.root / 'uncertain-interview.jsonl')
        self.assertEqual(published['state'], 'PLANNING')
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
            error_code='worker_outcome_unknown', error_detail={'code':'fixture.response_lost'})
        failed = self.jobs.get(identity)
        recovered = self.jobs.reconcile_job(identity, expected_version=failed['version'])
        self.assertEqual(recovered['result']['state'], 'PLANNING')
        self.assertEqual(recovered['result']['conversation_id'], published['conversation_id'])
        self.assertEqual(recovered['result']['message'], question)
        self.assertEqual(len(self.planner.calls), 1)

    def submit_direct(self, text, *turns):
        self.planner.turns.extend(turns)
        return self.jobs.submit(kind='new_idea', request={'idea_text': text, 'repo_root': str(self.repo),
            'engine': 'stub', 'execution_engine': 'claude', 'review_engine': 'codex'}, launch=True)

    def direct_lifecycle(self, identity):
        written = self.graph.planning_job_nodes('Idea', identity)
        roots = [node for node in written if not self.graph.neighbors(node.id, edge_type='supersedes')]
        self.assertEqual(len(roots), 1, written)
        return roots[0], self.graph.head_of(roots[0].id)

    def queued_ids(self):
        return {item['idea_id'] for item in self.service.idea_queue.actionable()}

    def test_direct_submission_is_a_claimed_queue_idea(self):
        question = '1. Should the direct fixture show a short example or a walkthrough?'
        job = self.settle(self.submit_direct('Document the direct fixture', {'kind': 'message', 'text': question}))
        self.assertEqual(job['status'], 'done', job)
        root, head = self.direct_lifecycle(job['job_id'])
        self.assertEqual(root.payload, {'text': 'Document the direct fixture', 'repository_root': str(self.repo),
                                        'tags': [], 'status': 'queued'})
        self.assertEqual(head.payload, {**root.payload, 'status': 'planning'})
        self.assertEqual(head.provenance['planning_job'], job['job_id'])
        conversation = self.graph.require(job['result']['conversation_id'])
        self.assertEqual([node.id for _, node in self.graph.neighbors(conversation.id, edge_type='derived_from')],
                         [root.id])
        self.assertEqual(conversation.payload['work_binding'],
                         {'work_id': f'idea-{root.id}', 'revision_id': root.id, 'revision_digest': root.digest})
        # Claimed by its own job, it is not offered to another planner.
        self.assertNotIn(head.id, self.queued_ids())

    def test_failed_direct_submission_returns_to_the_queue_and_retry_reclaims_it(self):
        job = self.settle(self.submit_direct('Document the failed direct fixture',
                                             OracleError('oracle.proposal_incomplete', 'fixture')))
        self.assertEqual(job['status'], 'error', job)
        root, head = self.direct_lifecycle(job['job_id'])
        self.assertEqual(head.payload['status'], 'queued')
        self.assertEqual(head.payload['repository_root'], str(self.repo))
        self.assertIn(head.id, self.queued_ids())
        self.planner.turns.append({'kind': 'message', 'text': '1. Should the fixture name the helper?'})
        self.jobs.retry(job['job_id'])
        retried = self.settle(job['job_id'])
        self.assertEqual(retried['status'], 'done', retried)
        same_root, claimed = self.direct_lifecycle(job['job_id'])
        self.assertEqual(same_root.id, root.id)
        self.assertEqual(claimed.payload['status'], 'planning')
        self.assertNotIn(claimed.id, self.queued_ids())

    def test_reconciliation_requeues_a_fenced_direct_submission(self):
        from agentos.storage.idea_planning_claims import claim_submitted
        from agentos.storage.planning_attempt import PlanningAttempt
        identity = self.jobs.submit(kind='new_idea', request={'idea_text': 'Fenced direct fixture',
            'repo_root': str(self.repo), 'engine': 'stub'}, launch=False)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=0)
        attempt = PlanningAttempt(self.database, self.blobs, self.scope, self.project, identity, claim['token'])
        # The worker claimed the Idea, then its outcome was lost before any publication.
        claim_submitted(attempt.graph(), 'Fenced direct fixture', str(self.repo), identity)
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
            error_code='worker_outcome_unknown', error_detail={'code': 'fixture.response_lost'})
        failed = self.jobs.get(identity)
        settled = self.jobs.reconcile_job(identity, expected_version=failed['version'])
        self.assertEqual(settled['disposition'], 'fenced_without_proposal')
        self.assertTrue(settled['idea_requeued'])
        _, head = self.direct_lifecycle(identity)
        self.assertEqual(head.payload['status'], 'queued')
        self.assertIn(head.id, self.queued_ids())
        self.assertEqual(self.planner.calls, [])

    # 2026-11-09: 26 Ideas stayed claimed in planning with nothing to move them.
    def test_already_satisfied_direct_submission_retires_its_idea(self):
        evidence = 'Already on main in commit abc1234; nothing to build.'
        job = self.settle(self.submit_direct('Document the delivered fixture',
                                             {'kind': 'already_satisfied', 'text': evidence, 'mission': None}))
        self.assertEqual((job['status'], job['result']['state']), ('done', 'ALREADY_SATISFIED'), job)
        _, head = self.direct_lifecycle(job['job_id'])
        self.assertEqual((head.payload['status'], head.payload['retirement_reason']), ('retired', evidence))

    def asked(self, text):
        job = self.settle(self.submit_direct(text, {'kind': 'message', 'text': '1. Should the fixture show an example?'}))
        self.assertEqual(job['status'], 'done', job)
        return job

    def reply_with(self, job, *turns):
        self.planner.turns.extend(turns)
        return self.settle(self.jobs.submit(kind='reply', request={
            'conversation_id': job['result']['conversation_id'], 'message': '1. Yes, one example.'}))

    def head_status(self, job):
        return self.direct_lifecycle(job['job_id'])[1].payload['status']

    def test_a_refused_reply_returns_its_idea_to_the_queue(self):
        job = self.asked('Document the refused reply fixture')
        replied = self.reply_with(job, OracleError('oracle.proposal_incomplete', 'fixture'))
        self.assertEqual((replied['status'], replied['error']['code']), ('error', 'oracle.proposal_incomplete'))
        _, head = self.direct_lifecycle(job['job_id'])
        self.assertEqual(head.payload['status'], 'queued')
        self.assertIn(head.id, self.queued_ids())

    def test_an_uncertain_reply_failure_keeps_the_claim_for_reconciliation(self):
        job = self.asked('Document the uncertain reply fixture')
        replied = self.reply_with(job, RuntimeError('fixture uncertain response'))
        self.assertEqual(replied['status'], 'error', replied)
        self.assertEqual(self.head_status(job), 'planning')

    def test_a_refused_reply_never_requeues_an_idea_a_live_build_holds(self):
        job = self.settle(self.submit_direct('Document the held fixture', ready()))
        self.assertEqual(job['result']['state'], 'SPEC_READY', job)
        replied = self.reply_with(job, OracleError('oracle.proposal_incomplete', 'fixture'))
        self.assertEqual(replied['status'], 'error', replied)
        self.assertEqual(self.head_status(job), 'planning')

    def test_the_settlement_pass_settles_ideas_stranded_before_the_rules(self):
        from agentos.storage import queued_planning
        with patch.object(queued_planning, 'settle_satisfied'):
            satisfied = self.settle(self.submit_direct('Document the stranded satisfied fixture',
                {'kind': 'already_satisfied', 'text': 'Already on main.', 'mission': None}))
        refused = self.asked('Document the stranded refused fixture')
        with patch.object(queued_planning, 'release_conversation'):
            self.reply_with(refused, OracleError('oracle.spec_readiness_blocked', 'fixture'))
        question = self.asked('Document the open question fixture')
        self.assertEqual([self.head_status(job) for job in (satisfied, refused, question)], ['planning'] * 3)

        settled = queued_planning.settle_stranded(self.graph, self.blobs)

        self.assertEqual([self.head_status(job) for job in (satisfied, refused, question)],
                         ['retired', 'queued', 'planning'])
        self.assertEqual(len(settled), 2)
        self.assertIn(self.direct_lifecycle(refused['job_id'])[1].id, self.queued_ids(), 'plannable again')
        self.assertEqual(queued_planning.settle_stranded(self.graph, self.blobs), [], 'a second pass changes nothing')

    # 2026-11-10: three Ideas stayed in planning for days behind a reply that read done.
    def test_the_settlement_pass_requeues_a_retry_that_handed_back_the_refused_proposal(self):
        from agentos.storage import queued_planning
        asked = self.asked('Document the refused proposal fixture')
        source = asked['result']['conversation_id']
        identity = self.jobs.submit(kind='reply', request={'conversation_id': source, 'message': '1. Yes.'}, launch=False)
        job = self.jobs.get(identity)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=job['version'])
        # The refused attempt had already written its proposal turn.
        refused = self.graph.put_node('Conversation', {**dict(self.graph.require(source).payload), 'turns': [
            {'kind': 'proposal', 'text': 'A plan the readiness gate refused.'}]},
            {'creator': 'oracle', 'planning_job': identity})
        self.graph.put_edge(refused.id, source, 'supersedes')
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'], error_code='oracle.spec_readiness_blocked')
        failed = self.jobs.get(identity)
        self.jobs.retry(identity, expected_version=failed['version'], launch=False)
        queued = self.jobs.get(identity)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=queued['version'])
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
            result={'state': 'PLANNING', 'conversation_id': refused.id, 'message': 'A plan the readiness gate refused.'})
        question = self.asked('Document the answered question fixture')
        self.reply_with(question, {'kind': 'message', 'text': '1. Which example?'})
        self.assertEqual([self.head_status(job) for job in (asked, question)], ['planning'] * 2)

        settled = queued_planning.settle_stranded(self.graph, self.blobs)

        self.assertEqual([self.head_status(job) for job in (asked, question)], ['queued', 'planning'])
        self.assertEqual(len(settled), 1)
        self.assertIn(self.direct_lifecycle(asked['job_id'])[1].id, self.queued_ids(), 'plannable again')
        self.assertEqual(queued_planning.settle_stranded(self.graph, self.blobs), [], 'a second pass changes nothing')

    # 2026-11-10: the planner answered a Brain reply with a statement, not a
    # question batch. Four replies failed as an unknown outcome and the Idea
    # stayed in planning for 23 h; no tool could retry or dismiss the jobs.
    def test_a_reply_the_planner_answered_with_no_question_batch_returns_its_idea_to_the_queue(self):
        job = self.asked('Document the malformed answer fixture')
        replied = self.reply_with(job, {'kind': 'message', 'text': 'This Idea is parked, as you asked.'})
        self.assertEqual((replied['status'], replied['error']['code']), ('error', 'oracle.interview_invalid'))
        self.assertEqual(self.head_status(job), 'queued')
        self.assertIn(self.direct_lifecycle(job['job_id'])[1].id, self.queued_ids())

    def test_the_settlement_pass_requeues_a_refusal_stored_as_an_unknown_outcome(self):
        from agentos.storage import queued_planning

        def failed_as_unknown(text, detail):
            asked = self.asked(text)
            identity = self.jobs.submit(kind='reply', request={
                'conversation_id': asked['result']['conversation_id'], 'message': '1. Yes.'}, launch=False)
            claim = self.jobs.store.claim(self.scope, self.project, identity,
                                          expected_version=self.jobs.get(identity)['version'])
            self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
                                   error_code='worker_outcome_unknown', error_detail=detail)
            return asked
        refused = failed_as_unknown('Document the stored refusal fixture',
                                    {'code': 'oracle.interview_invalid', 'detail': 'oracle.interview_invalid'})
        uncertain = failed_as_unknown('Document the stored uncertain fixture',
                                      {'code': 'RuntimeError', 'detail': 'fixture uncertain response'})
        bare = failed_as_unknown('Document the fenced restart fixture', None)
        self.assertEqual([self.head_status(job) for job in (refused, uncertain, bare)], ['planning'] * 3)

        settled = queued_planning.settle_stranded(self.graph, self.blobs)

        self.assertEqual([self.head_status(job) for job in (refused, uncertain, bare)],
                         ['queued', 'planning', 'planning'])
        self.assertEqual(len(settled), 1)
        self.assertEqual(queued_planning.settle_stranded(self.graph, self.blobs), [], 'a second pass changes nothing')

    def test_the_settlement_pass_keeps_an_idea_with_an_unnamed_open_requirement(self):
        from agentos.storage import queued_planning
        with patch.object(queued_planning, 'settle_satisfied'):
            satisfied = self.settle(self.submit_direct('Document the partly satisfied fixture',
                {'kind': 'already_satisfied', 'text': 'R1 is already on main.', 'mission': None}))
        head = self.direct_lifecycle(satisfied['job_id'])[1]
        ledgered = self.graph.put_node('Idea', {**dict(head.payload), 'requirements': [
            {'id': 'R1', 'text': 'first'}, {'id': 'R2', 'text': 'second'}]}, {'creator': 'owner'})
        self.graph.put_edge(ledgered.id, head.id, 'supersedes')

        self.assertEqual(queued_planning.settle_stranded(self.graph, self.blobs), [])

        self.assertEqual(self.head_status(satisfied), 'planning', 'R2 is still open')

    def test_the_settlement_pass_reaches_a_head_older_than_many_planning_revisions(self):
        from agentos.storage import queued_planning
        with patch.object(queued_planning, 'settle_satisfied'):
            satisfied = self.settle(self.submit_direct('Document the old stranded fixture',
                {'kind': 'already_satisfied', 'text': 'Already on main.', 'mission': None}))
        # Superseded revisions keep their planning status; more than one page of them is newer.
        previous = None
        for index in range(102):
            revision = self.graph.put_node('Idea', {'text': 'Later fixture', 'status': 'retired' if index == 101 else 'planning'},
                                           {'creator': 'owner'})
            if previous is not None:
                self.graph.put_edge(revision.id, previous.id, 'supersedes')
            previous = revision
        self.assertEqual(self.head_status(satisfied), 'planning')

        settled = queued_planning.settle_stranded(self.graph, self.blobs)

        self.assertEqual(self.head_status(satisfied), 'retired')
        self.assertEqual(len(settled), 1)

    def test_unknown_outcome_cannot_retry_until_native_reconciliation(self):
        first = self.start(RuntimeError('fixture uncertain response'), ready())
        self.assertTrue(first['reconciliation_required'])
        with self.assertRaisesRegex(BrainError, 'unsettled_or_ineligible'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': {
                'job_id': first['job_id'], 'expected_version': first['version']}})
        self.jobs.reconcile_job(first['job_id'], expected_version=first['version'])
        settled = self.jobs.get(first['job_id'])
        self.assertEqual(settled['error']['code'], 'planning.reconciled_without_proposal')
        result = self.retry(settled)
        self.assertEqual(result['status'], 'acted', result)
        self.assertEqual(self.settle(first['job_id'])['status'], 'done')

    def test_old_grant_does_not_acquire_planning_retry_authority(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready(), old=True)
        result = self.retry(first)
        self.assertEqual(result['status'], 'awaiting_human', result)
        self.assertEqual(self.jobs.get(first['job_id'])['attempt'], 1)
        self.assertEqual(len(self.planner.calls), 1)

    def test_phase_tampering_after_classification_refuses_before_job_submission(self):
        self.grant()
        request = OperatorBrain._validate(proposal('plan_queued', {'idea_id': self.idea, 'engine': 'stub',
            'execution_engine': 'claude', 'review_engine': 'codex'}))
        self.brain._validate_semantics(request)
        _classification, trust = self.brain._trust_provenance(request)
        self.assertEqual(trust['authorization_mode'], 'goal_delegated')
        request['target'].update(execution_engine='codex', review_engine='claude')
        result = self.brain._execute(request, source=trust['goal_delegation']['decision_id'], trust_provenance=trust)
        self.assertEqual(result['status'], 'failure', result)
        self.assertEqual(result['error'], 'brain.delegation.binding_stale')
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.planner.calls, [])

    def test_goal_pause_after_retry_classification_fences_actual_effect(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        self.brain._validate_semantics(request)
        _classification, trust = self.brain._trust_provenance(request)
        self.assertEqual(trust['authorization_mode'], 'goal_delegated')
        self.brain.conversational_intent('/pause')
        result = self.brain._execute(request, source=trust['goal_delegation']['decision_id'], trust_provenance=trust)
        self.assertFalse(result.get('effect'), result)
        self.assertEqual(result['code'], 'brain.goal_authority_moved')
        self.assertEqual(self.jobs.get(first['job_id'])['attempt'], 1)
        self.assertEqual(len(self.planner.calls), 1)

    def test_retry_accounting_failure_rolls_back_native_attempt(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        _classification, trust = self.brain._trust_provenance(request)
        with patch.object(self.brain, '_event', side_effect=RuntimeError('Fixture retry journal failure')):
            with self.assertRaisesRegex(RuntimeError, 'Fixture retry journal failure'):
                brain_planning.retry(self.brain, request['target'], trust['goal_delegation'])
        current = self.jobs.get(first['job_id'])
        self.assertEqual((current['attempt'], current['version']), (first['attempt'], first['version']))
        self.assertEqual(len(self.planner.calls), 1)

    def test_retry_refuses_when_the_job_version_changed_during_preparation(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        _classification, trust = self.brain._trust_provenance(request)
        context, moved = brain_planning.retry_context, []

        def read_then_move_job(*args, **kwargs):
            evidence = context(*args, **kwargs)
            if not moved:
                # Another writer retries the same job after this retry read
                # it. The writer needs the workspace lock, so it completes
                # only while preparation holds no write transaction; a held
                # lock would fail it with a lock timeout instead.
                moved.append(True)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(self.jobs.retry, first['job_id'], expected_version=first['version'], launch=False).result()
            return evidence
        with patch.object(brain_planning, 'retry_context', side_effect=read_then_move_job):
            with self.assertRaisesRegex(BrainError, 'brain.planning_job_stale'):
                brain_planning.retry(self.brain, request['target'], trust['goal_delegation'])
        current = self.jobs.get(first['job_id'])
        self.assertEqual((current['attempt'], current['version']), (first['attempt'] + 1, first['version'] + 1))
        self.assertEqual(brain_planning._retry_count(self.graph, self.goal['id'], first['job_id'], self.brain.actor), 0)
        self.assertEqual(len(self.planner.calls), 1)

    def test_retry_refuses_when_the_grant_is_invalidated_during_preparation(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        _classification, trust = self.brain._trust_provenance(request)
        decision_id = trust['goal_delegation']['decision_id']
        principal = str(self.scope.principal)

        def revoke():
            # A second Answer on the grant Decision: the grant no longer has
            # exactly one owner answer, so it no longer authorizes anything.
            answer = self.graph.put_node('Answer', {'choice': 'revoke', 'approver': principal,
                'decision_id': decision_id}, {'creator': principal, 'channel': 'browser'})
            self.graph.put_edge(answer.id, decision_id, 'answers')
        database = self.brain.graph.database
        open_transaction, context = database.transaction, brain_planning.retry_context
        phase = {'prepared': False, 'revoked': False}

        def prepared_context(*args, **kwargs):
            evidence = context(*args, **kwargs)
            phase['prepared'] = True
            return evidence

        @contextmanager
        def transaction(scope, **kwargs):
            # The first outermost transaction after preparation is the
            # write transaction. Revoke just before it opens, from another
            # connection, while this thread holds no transaction.
            if phase['prepared'] and not phase['revoked'] and not database.transaction_active:
                phase['revoked'] = True
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(revoke).result()
            with open_transaction(scope, **kwargs) as conn:
                yield conn
        with patch.object(brain_planning, 'retry_context', side_effect=prepared_context), \
             patch.object(database, 'transaction', transaction):
            with self.assertRaises(brain_delegation.DelegationError) as refused:
                brain_planning.retry(self.brain, request['target'], trust['goal_delegation'])
        self.assertEqual(refused.exception.code, 'brain.delegation.not_authorized')
        self.assertTrue(phase['revoked'])
        current = self.jobs.get(first['job_id'])
        self.assertEqual((current['status'], current['attempt'], current['version']),
                         ('error', first['attempt'], first['version']))
        self.assertEqual(brain_planning._retry_count(self.graph, self.goal['id'], first['job_id'], self.brain.actor), 0)
        self.assertEqual(len(self.planner.calls), 1)

    def cross_thread_probe(self):
        """Patches that fail any process from any thread while a write transaction is open."""
        in_write, counter = write_transactions()
        violations, run_probe, popen_probe = process_probe(in_write)
        return violations, (counter, run_probe, popen_probe)

    def test_retry_resolves_repository_identity_before_the_lock(self):
        # The origin lives only in an included git config, so a cold cache
        # resolves it through git on the identity thread.
        include_origin_config(self.repo, 'https://example.com/btmerr/fixture.git')
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        _classification, trust = self.brain._trust_provenance(request)
        self.assertEqual(trust['goal_delegation']['repository_identity'], 'example.com/btmerr/fixture')
        self.service._repository_identity_cache.clear()
        violations, patches = self.cross_thread_probe()
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(self.jobs, 'launch'))
            result = brain_planning.retry(self.brain, request['target'], trust['goal_delegation'])
        self.assertEqual((result['status'], result['attempt'], violations), ('queued', 2, []))
        self.assertEqual(brain_planning._retry_count(self.graph, self.goal['id'], first['job_id'], self.brain.actor), 1)

    def assert_retry_refuses_when_the_included_origin_changes_after_capture(self, chain):
        """The last file of ``chain`` changes after the identity was captured and
        resolved, before the write transaction opens: the retry refuses."""
        include_origin_config(self.repo, 'https://example.com/btmerr/fixture.git', chain=chain)
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'), ready())
        request = proposal('retry_planning', {'job_id': first['job_id'], 'expected_version': first['version']})
        _classification, trust = self.brain._trust_provenance(request)
        capture = brain_delegation.captured_repository_identity

        def capture_then_change_config(*args, **kwargs):
            captured = capture(*args, **kwargs)
            self.assertIn(str(self.repo.resolve() / '.git' / chain[-1]), captured['inputs'])
            include_origin_config(self.repo, 'https://example.com/btmerr/other.git', chain=chain)
            return captured
        with patch.object(brain_delegation, 'captured_repository_identity', side_effect=capture_then_change_config):
            with self.assertRaises(brain_delegation.DelegationError) as refused:
                brain_planning.retry(self.brain, request['target'], trust['goal_delegation'])
        self.assertEqual(refused.exception.code, 'brain.delegation.repository_identity_moved')
        current = self.jobs.get(first['job_id'])
        self.assertEqual((current['status'], current['attempt']), ('error', first['attempt']))
        self.assertEqual(brain_planning._retry_count(self.graph, self.goal['id'], first['job_id'], self.brain.actor), 0)
        self.assertEqual(len(self.planner.calls), 1)

    def test_retry_refuses_when_the_git_config_changes_during_preparation(self):
        self.assert_retry_refuses_when_the_included_origin_changes_after_capture(('included.gitconfig',))

    def test_retry_refuses_when_a_nested_include_leaf_changes_after_capture(self):
        self.assert_retry_refuses_when_the_included_origin_changes_after_capture(('outer.gitconfig', 'leaf.gitconfig'))

    def test_admitted_amendment_resolves_repository_identity_before_the_lock(self):
        """A goal-delegated scope narrowing is the admitted amendment whose fence
        compares the repository identity inside the write transaction.

        The origin lives only in an included git config, and the service's
        identity cache is emptied as soon as the amendment is prepared, so
        the fence can only avoid git under the lock by using the identity
        that preparation resolved and kept.
        """
        include_origin_config(self.repo, 'https://example.com/btmerr/fixture.git')
        self.assertEqual(self.brain._repository_identity(), 'example.com/btmerr/fixture')
        violations, patches = self.cross_thread_probe()
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(after_prepare(self.service._repository_identity_cache.clear))
            self.narrow_derived_plan('goal_delegated')
        self.assertEqual(violations, [])

    def test_retry_budget_is_durable_and_goal_pause_blocks_effect(self):
        first = self.start(*[OracleError('oracle.proposal_incomplete', 'fixture') for _ in range(3)])
        for _ in range(2):
            result = self.retry(first)
            self.assertEqual(result['status'], 'acted', result)
            first = self.settle(first['job_id'])
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        target = {'job_id': first['job_id'], 'expected_version': first['version']}
        with self.assertRaisesRegex(BrainError, 'budget_exhausted'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': target})
        self.assertEqual(first['attempt'], 3)
        self.assertEqual(len(self.planner.calls), 3)
        self.brain.conversational_intent('/pause')
        with self.assertRaises(BrainError):
            brain_planning.retry(self.brain, target, None)
        self.assertEqual(self.jobs.get(first['job_id'])['attempt'], 3)

    def test_native_compare_and_swap_refuses_two_retries_and_outside_goal(self):
        first = self.start(OracleError('oracle.proposal_incomplete', 'fixture'))
        def retry_once(_):
            try:
                self.jobs.retry(first['job_id'], expected_version=first['version'], launch=False)
                return 'queued'
            except StorageError:
                return 'refused'
        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(retry_once, range(2)))
        self.assertEqual(sorted(outcomes), ['queued', 'refused'])
        self.assertEqual(self.jobs.get(first['job_id'])['attempt'], 2)
        self.assertEqual(len(self.planner.calls), 1)
        queued = self.jobs.get(first['job_id'])
        with self.assertRaisesRegex(BrainError, 'unsettled_or_ineligible'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': {
                'job_id': queued['job_id'], 'expected_version': queued['version']}})
        outside = self.service.queue_idea('Other scoped work', str(self.repo), 'brian')['id']
        job_id = self.jobs.submit(kind='plan_queued_idea', request={'idea_id': outside, 'engine': 'stub'}, launch=False)
        view = self.jobs.get(job_id)
        with self.assertRaisesRegex(BrainError, 'outside_goal'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': {
                'job_id': job_id, 'expected_version': view['version']}})

    def test_conversation_retry_is_covered_by_its_named_mission_grant(self):
        first = self.start(ready())
        mission = first['result']['mission_id']
        self.service.cancel(mission)
        self.goal = self.brain.nudge('Repair the existing Mission ' + mission)
        decision, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
            idea_ids=[], mission_ids=[mission], repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=decision.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        self.planner.turns.extend([OracleError('oracle.proposal_incomplete', 'fixture'), ready()])
        identity = self.jobs.submit(kind='reply', request={'conversation_id': first['result']['conversation_id'],
                                   'message': 'Keep the complete scope and correct the plan.'})
        failed = self.settle(identity)
        self.assertEqual(failed['status'], 'error', failed)
        result = self.retry(failed)
        self.assertEqual(result['status'], 'acted', result)
        settled = self.settle(identity)
        self.assertEqual(settled['status'], 'done')
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.graph.require(result['event_id'])))
        self.assert_goal_retry_outcome(result, settled['result']['mission_id'])

    def test_permanent_failure_and_reader_principal_cannot_retry(self):
        import psycopg
        first = self.start(OracleError('planning.amendment_stale', 'fixture'))
        with self.assertRaisesRegex(BrainError, 'unsettled_or_ineligible'):
            brain_planning.retry_context(self.brain, {'action': 'retry_planning', 'target': {
                'job_id': first['job_id'], 'expected_version': first['version']}})
        other = self.service.queue_idea('Reader authority fixture', str(self.repo), 'brian')['id']
        identity = self.jobs.submit(kind='plan_queued_idea', request={'idea_id': other, 'engine': 'stub'}, launch=False)
        queued = self.jobs.store.get(self.scope, self.project, identity)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=queued['version'])
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'], error_code='oracle.proposal_incomplete')
        settled = self.jobs.get(identity)
        reading = self.reader_graph()
        reading.blobs = self.blobs
        service = MissionService(reading, state_root=self.root / 'reader-state', engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(reading, host=self.service.registry.host,
                                                   notification_channels=[], blobs=self.blobs))
        self.addCleanup(service.notifier.close)
        jobs = Jobs().bind(service)
        self.addCleanup(jobs.close)
        with self.assertRaises((psycopg.errors.InsufficientPrivilege, StorageError)):
            jobs.retry(identity, expected_version=settled['version'], launch=False)
        self.assertEqual(self.jobs.get(first['job_id'])['attempt'], 1)
        self.assertEqual(self.jobs.get(identity)['attempt'], 1)

    def test_pending_failed_or_clarifying_reply_never_inherits_merged_predecessor(self):
        initial = self.start(ready())
        mission = initial['result']['mission_id']
        run = self.graph.put_node('Run', {'engine': 'claude'}, {'creator': 'fixture', 'mission': mission})
        self.graph.put_edge(mission, run.id, 'executed_as')
        self.advance(mission, ('APPROVED', 'approve'), ('RUNNING', 'launch'),
            ('VERIFYING', 'verify_begin'), ('REVIEWING', 'review_begin'),
            ('DRAFT_READY', 'delivered'), ('MERGED', 'merge_finalized'), run_id=run.id)
        self.assertEqual(self.service._mission_row(mission)['state'], 'MERGED')
        source = initial['result']['conversation_id']
        identity = self.jobs.submit(kind='reply', request={'conversation_id': source,
            'message': 'Clarify the remaining repair'}, launch=False)
        job = self.jobs.get(identity)
        event = self.graph.put_node('Event', {'action': 'retry_planning',
            'result': {'job_id': identity}, 'goal_delegation': {
                'job_id': identity, 'request_digest': content_digest(job['request'])}},
            {'creator': self.brain.actor})
        self.assertIsNone(brain_delegation._effect_mission(self.graph, event), 'Pending reply inherited prior merge')
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=job['version'])
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'], error_code='oracle.proposal_incomplete')
        self.assertIsNone(brain_delegation._effect_mission(self.graph, event), 'Failed reply inherited prior merge')
        failed = self.jobs.get(identity)
        self.jobs.retry(identity, expected_version=failed['version'], launch=False)
        queued = self.jobs.get(identity)
        claim = self.jobs.store.claim(self.scope, self.project, identity, expected_version=queued['version'])
        revised = self.graph.put_node('Conversation', {'engine': 'stub', 'turns': []}, {'creator': 'oracle'})
        self.graph.put_edge(revised.id, source, 'supersedes')
        self.jobs.store.finish(self.scope, self.project, identity, claim['token'],
            result={'state': 'PLANNING', 'conversation_id': revised.id, 'message': 'Which example should be added?'})
        self.assertIsNone(brain_delegation._effect_mission(self.graph, event), 'Clarification inherited prior merge')

    def derived_fixture(self, *, paths='README.md', writable='README.md', evidence_kind='operator_brain.goal_acceptance'):
        prior_jobs = self.jobs.snapshot()
        self.goal = self.brain.nudge('Plan ' + self.idea + ' and repair its observed failures in ' + writable + '.\n'
            '## Budget\nderived_ideas 2\n## Derivation paths\n' + paths)
        self.derived_card = self.grant()
        self.derived_evidence = self.graph.put_node('Event', {'kind': evidence_kind,
            'signal': 'failed', 'standing_intent_id': self.goal['id']}, {'creator': self.brain.actor})
        self.unrelated = self.service.queue_idea('Unrelated owner request', str(self.repo), 'brian')['id']
        self.brain_provider.responses.append(proposal())
        self.brain.run_progress_turn()
        self.assertEqual(self.brain.continuation()['status'], 'settled')
        before, _ = self.brain.sense()
        self.before_derived_progress = self.brain.progress_digest(before)
        self.derived_text = ('Repair the recorded documentation failure\n## Evidence\n' + self.derived_evidence.id
            + '\n## Writable paths\n' + writable)
        self.brain_provider.responses.append(proposal('submit_idea', {'text': self.derived_text,
            'evidence_id': self.derived_evidence.id, 'engine': 'stub'}))
        result = self.brain.run_progress_turn()
        self.assertEqual(result['status'], 'acted', result)
        self.derived_action = self.graph.require(result['event_id'])
        self.derived = self.graph.require(result['result']['idea_id'])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.derived_action))
        self.assertEqual(self.jobs.snapshot(), prior_jobs)
        return result

    def assert_nonmonitor_derivation_does_not_approve(self, evidence_kind):
        self.derived_fixture(paths='docs/widget.md', writable='docs/widget.md', evidence_kind=evidence_kind)
        self.assertNotIn('repair_monitors', self.derived_card.payload)
        self.planner.turns.append(ready())
        request = proposal('plan_queued', {'idea_id': self.derived.id, 'engine': 'stub',
                           'execution_engine': 'codex', 'review_engine': 'claude'})
        _, trust = self.brain._trust_provenance(request, prefer_grant=True)
        accepted = self.brain._execute(request, source=self.derived_action.id, trust_provenance=trust)
        self.assertEqual(accepted['status'], 'acted', accepted)
        completed = self.settle(accepted['result']['job_id'])
        self.assertEqual(completed['status'], 'done', completed)
        view = completed['result']
        mission = self.graph.require(view['mission_id'])
        self.assertFalse(brain_delegation._mission_covered(self.graph, self.derived_card.payload, mission,
            goal_id=self.goal['id'], actor=self.brain.actor, brain_epoch=2, owner=str(self.scope.principal)))
        self.assertIsNone(brain_delegation.active_mission_approval(self.graph, mission_id=mission.id,
            mission_version=self.service.operator_mission_version(mission.id), world_digest=self.brain.sense()[1],
            mission_digest=view['mission_digest'], base_commit=mission.payload['repository']['base_commit'],
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor))
        self.assertEqual(self.service._mission_row(mission.id)['state'], 'SPEC_READY')

    def test_native_old_acceptance_derived_grant_still_cannot_approve_unnamed_mission(self):
        self.assert_nonmonitor_derivation_does_not_approve('operator_brain.goal_acceptance')

    def test_native_old_recovery_derived_grant_still_cannot_approve_unnamed_mission(self):
        self.assert_nonmonitor_derivation_does_not_approve('operator_brain.recovery_diagnosis')

    def test_native_legacy_goal_findings_do_not_change_uncited_submission_authority(self):
        from agentos.goal_contract import current_use_findings, parse_goal_contract
        for statement in ('Legacy ordinary work\n## Budget\nderived_ideas invalid',
                          'Legacy ordinary work\n## Acceptance\n["true"]'):
            previous = self.brain._active_intent_node()
            goal = self.graph.put_node('Memory', {**previous.payload, 'statement': statement}, previous.provenance)
            self.graph.put_edge(goal.id, previous.id, 'supersedes')
            self.assertTrue(current_use_findings(parse_goal_contract(statement)))
            grant, _ = brain_delegation.create_decision(self.graph, goal=goal, idea_ids=[],
                scope_kind=brain_delegation.SCOPE_GOAL_BOUND, repo_root=self.brain.repo_root,
                repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
            self.service.answer_decision(decision_id=grant.id, choice='authorize',
                                        approver=str(self.scope.principal), channel='browser')
            target = {'text': 'Document the ordinary fixture', 'engine': 'stub'}
            binding = brain_delegation.active_submit_idea_grant(self.graph, **target,
                repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
            self.assertIsNotNone(binding)
            self.assertEqual(binding['decision_id'], grant.id)
            # Native grant validation above is real; observe this helper's unchanged dispatch seam.
            with patch.object(self.service, 'new_idea', return_value={'state': 'PLANNING'}) as submit:
                self.assertEqual(brain_delegation.submit_idea(self.brain, target, binding), {'state': 'PLANNING'})
            submit.assert_called_once_with(idea_text=target['text'], repo_root=self.brain.repo_root,
                                           engine=target['engine'], actor=self.brain.actor)

    def monitor_fixture(self, *, selected=True):
        import os
        import time
        from agentos import system_health
        from tests.test_infra_watchdog import front_door_fixture, wd
        include_origin_config(self.repo, 'https://github.com/btmerr/fixture.git')
        self.goal = self.brain.nudge('Plan ' + self.idea + ' and repair the observed missing JavaScript.\n'
            '## Budget\nderived_ideas 1\n## Derivation paths\nweb/index.html, web/work.js'
            + ('\n## Repair monitors\nfront_door' if selected else ''))
        self.monitor_grant = self.grant()
        now = time.time()
        pages = front_door_fixture(now)
        pages['/'] = (200, 'text/html', b'<script src="/work.js"></script>')
        pages['/work.js'] = pages.pop('/app.js')
        reading = wd.observe_front_door(lambda path: pages[path], now)['reading']
        directory = self.service.state_root / 'infra-watchdog'
        directory.mkdir(parents=True)
        wd.write_status(str(directory), {}, {'product_readings': {'front_door': reading}}, now)
        with patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
            retained = system_health.retain_product_readings(self.service, now=now)
        self.assertEqual(retained['status'], 'failed')
        self.monitor_source = self.graph.require(retained['event_id'])
        return self.monitor_source

    def monitor_episode(self, source=None, *, link=True, **overrides):
        source = source or self.monitor_source
        bound = brain_delegation.monitor_episode_binding(self.graph, self.graph.require(self.goal['id']),
            source.id, repository_identity=self.brain._repository_identity(), brain_epoch=2)
        node = self.graph.put_node('Event', {'kind': 'operator_brain.monitor_episode', **bound, **overrides},
                                   {'creator': self.brain.actor})
        if link:
            self.graph.put_edge(node.id, source.id, 'derived_from')
        return node

    def monitor_binding(self, episode):
        from agentos.goal_contract import parse_goal_contract
        return brain_delegation.require_derived_idea(self.graph,
            delegation={'decision_id': self.monitor_grant.id}, evidence_id=episode.id,
            text='Repair the missing JavaScript\n## Evidence\n' + episode.id
                 + '\n## Writable paths\nweb/index.html, web/work.js',
            contract=parse_goal_contract(self.graph.require(self.goal['id']).payload['statement']),
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)

    def test_native_monitor_evidence_derives_once_and_historical_audit_keeps_its_budget(self):
        from agentos.goal_contract import parse_goal_contract
        source = self.monitor_fixture()
        episode = self.monitor_episode()
        target = {'text': 'Repair the missing JavaScript\n## Evidence\n' + episode.id
                  + '\n## Writable paths\nweb/index.html, web/work.js',
                  'evidence_id': episode.id, 'engine': 'stub'}
        proposed = proposal('submit_idea', target)
        before = self.graph.mutation_token()
        _, trust = self.brain._trust_provenance(proposed, prefer_grant=True)
        self.assertEqual(trust['authorization_mode'], 'goal_delegated')
        self.assertEqual(trust['goal_delegation']['budget_limit'], 1)
        self.assertEqual(self.graph.mutation_token(), before)
        result = self.brain._execute(proposed, source=episode.id, trust_provenance=trust)
        self.assertEqual(result['status'], 'acted', result)
        event = self.graph.require(result['event_id'])
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.brain_provider.calls, [])
        with patch('agentos.system_health.time.time', return_value=source.payload['reading']['observed_at'] + 600):
            self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
            self.assertEqual(brain_delegation._derived_consumed(self.graph, self.goal['id'],
                            brain_epoch=2, actor=self.brain.actor), 1)
            self.assertIsNone(brain_delegation.active_derived_idea_grant(self.graph,
                evidence_id=episode.id, text=target['text'],
                contract=parse_goal_contract(self.graph.require(self.goal['id']).payload['statement']),
                repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor))

    def test_native_monitor_evidence_rejects_forged_source_and_changed_episode_binding(self):
        source = self.monitor_fixture()
        for field, value in (('source_digest', 'sha256:wrong'), ('episode_id', 'sha256:wrong'),
                             ('target_version', 'sha256:wrong'), ('brain_epoch', 1),
                             ('repo_root', '/other'), ('goal_digest', 'sha256:wrong')):
            with self.subTest(field=field):
                episode = self.monitor_episode(**{field: value})
                with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_episode_mismatch'):
                    self.monitor_binding(episode)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_episode_mismatch'):
            self.monitor_binding(self.monitor_episode(link=False))
        for anchor in ('missing', []):
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_anchor_invalid'):
                self.monitor_binding(self.monitor_episode(first_observation_id=anchor))
        for field, value in (('workspace', 'other'), ('project', str(self.private)),
                             ('repository_identity', 'github.com/other/repo')):
            with self.subTest(field=field):
                bad = self.graph.put_node('Event', {**source.payload, field: value}, source.provenance)
                with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_source_invalid'):
                    self.monitor_episode(bad)
        forged = self.graph.put_node('Event', dict(source.payload), {'creator': self.brain.actor})
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_source_invalid'):
            self.monitor_episode(forged)
        for field, value in (('status', 'healthy'), ('condition', 'other'), ('definition', {'id': 'front_door'})):
            reading = {**source.payload['reading'], field: value}
            bad = self.graph.put_node('Event', {**source.payload, 'reading': reading,
                'reading_digest': content_digest(reading)}, source.provenance)
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_source_invalid'):
                self.monitor_episode(bad)
        private = ProjectGraph(self.database, self.scope, self.private)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_source_invalid'):
            brain_delegation.monitor_episode_binding(private, self.graph.require(self.goal['id']), source.id,
                repository_identity=self.brain._repository_identity(), brain_epoch=2)

    def test_native_monitor_evidence_cannot_expand_old_goal_or_survive_goal_revocation(self):
        self.monitor_fixture(selected=False)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_not_selected'):
            self.monitor_episode()
        self.goal = self.brain.nudge(self.graph.require(self.goal['id']).payload['statement']
                                    + '\n## Repair monitors\nfront_door')
        self.monitor_grant = self.grant()
        episode = self.monitor_episode()
        self.brain.conversational_intent('/pause')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'goal_inactive'):
            self.monitor_binding(episode)

    def test_native_monitor_refresh_keeps_anchor_across_restart_and_owner_context(self):
        import os
        from agentos import system_health
        from tests.test_infra_watchdog import wd
        source = self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        identity = self.brain._repository_identity()
        original = brain_delegation.monitor_episode_binding(self.graph, goal, source.id,
            repository_identity=identity, brain_epoch=2)
        later = source.payload['reading']['observed_at'] + 180
        reading = deepcopy(source.payload['reading'])
        reading.update(started_at=later, observed_at=later)
        reading['target'].update(machine_id='replacement-machine', instance_id='restarted-serve')
        def retain():
            wd.write_status(str(self.service.state_root / 'infra-watchdog'), {},
                            {'product_readings': {'front_door': reading}}, later)
            with patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
                return system_health.retain_product_readings(self.service, now=later)['event_id']
        refreshed_id = retain()
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_source_invalid'):
            brain_delegation.monitor_episode_binding(self.graph, goal, source.id,
                repository_identity=identity, brain_epoch=2, now=later)
        refreshed = brain_delegation.monitor_episode_binding(self.graph, goal, refreshed_id,
            repository_identity=identity, brain_epoch=2, first_observation_id=source.id, now=later)
        for key in ('monitor_key', 'episode_id', 'target_version', 'first_observation_id', 'first_observation_digest'):
            self.assertEqual(refreshed[key], original[key], key)
        self.assertNotEqual(refreshed['source_digest'], original['source_digest'])
        replacement = self.brain.nudge(goal.payload['statement'] + '\n## Context\nOwner clarified the same repair.')
        rebound = brain_delegation.monitor_episode_binding(self.graph, self.graph.require(replacement['id']),
            refreshed_id, repository_identity=identity, brain_epoch=2, first_observation_id=source.id, now=later)
        self.assertEqual(rebound['episode_id'], original['episode_id'])
        self.assertNotEqual(rebound['goal_digest'], original['goal_digest'])
        reading['target']['commit'] = 'd' * 40
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_anchor_invalid'):
            brain_delegation.monitor_episode_binding(self.graph, goal, retain(),
                repository_identity=identity, brain_epoch=2, first_observation_id=source.id, now=later)

    def repair_launch_fixture(self, *, approve=True, reserve=True, planned=False):
        """Actual native Goal, source, derived Idea, approved Mission and dispatch reservation; no process."""
        import os
        import json
        from agentos import policy
        self.enterContext(patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(self.root / 'repair-policy')}))
        policy.reset_store()
        self.addCleanup(policy.reset_store)
        policy.set_value('brain.enabled', True, 'fixture-owner', graph=self.graph)
        (self.repo / 'web').mkdir()
        (self.repo / 'web/index.html').write_text('<script src="/missing.js"></script>')
        (self.repo / 'web/work.js').write_text('window.work = true;\n')
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/__init__.py').write_text('')
        (self.repo / 'tests/test_front_door.py').write_text(
            'from pathlib import Path\nimport unittest\nclass FrontDoorTest(unittest.TestCase):\n'
            ' def test_referenced_script_exists(self):\n'
            '  root = Path(__file__).resolve().parents[1]\n'
            '  self.assertIn("/work.js", (root / "web/index.html").read_text())\n'
            '  self.assertTrue((root / "web/work.js").read_text().strip())\n')
        (self.repo / 'tests/gate_manifest.json').write_text(json.dumps({
            'canonical_lanes': [['test_front_door']], 'hermetic_modules': ['test_front_door']}))
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'Fixture front door and registered narrow proof')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.monitor_fixture()
        episode = self.monitor_episode()
        target = {'text': 'Repair missing JavaScript\n## Evidence\n' + episode.id
                  + '\n## Writable paths\nweb/index.html, web/work.js', 'evidence_id': episode.id, 'engine': 'stub'}
        request = proposal('submit_idea', target)
        _, trust = self.brain._trust_provenance(request, prefer_grant=True)
        result = self.brain._execute(request, source=episode.id, trust_provenance=trust)
        self.assertEqual(result['status'], 'acted', result)
        derived = result['result']['idea_id']
        if planned:
            self.planner.turns.append({'kind': 'proposal', 'text': 'Correct the front door JavaScript reference.',
                                      'mission': self.repair_spec('web/index.html')})
            planning = proposal('plan_queued', {'idea_id': derived, 'engine': 'stub',
                                'execution_engine': 'codex', 'review_engine': 'claude'})
            _, planning_trust = self.brain._trust_provenance(planning, prefer_grant=True)
            accepted = self.brain._execute(planning, source=episode.id, trust_provenance=planning_trust)
            self.assertEqual(accepted['status'], 'acted', accepted)
            settled = self.settle(accepted['result']['job_id'])
            self.assertEqual(settled['status'], 'done', settled)
            view = settled['result']
        else:
            view = self.service.submit_spec(spec=self.repair_spec('web/index.html'), repo_root=str(self.repo), origin_idea=derived,
                execution_engine='codex', review_engine='claude')
        mission = self.graph.require(view['mission_id'])
        decision = self.monitor_grant
        if not planned:
            decision, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
                idea_ids=[self.idea], mission_ids=[mission.id], repo_root=self.brain.repo_root,
                repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
            self.service.answer_decision(decision_id=decision.id, choice='authorize',
                                        approver=str(self.scope.principal), channel='browser')
        fixture = {'goal': self.graph.require(self.goal['id']), 'episode': episode, 'mission': mission,
            'derived_action': self.graph.require(result['event_id']), 'grant': decision, 'view': view}
        self.identities.bind_checkout(self.scope.workspace, self.service.registry.host,
                                      mission.payload['repository']['root'], self.project)
        self.addCleanup(self.service._native_reconcile.__self__.artifact_recorder.close)
        if not approve:
            return fixture
        self.service.approve(mission_id=mission.id, digest=view['mission_digest'],
            base_commit=mission.payload['repository']['base_commit'], approver=str(self.scope.principal))
        return self.reserve_repair_mission(fixture) if reserve else fixture

    def reserve_repair_mission(self, fixture):
        from uuid import UUID
        from agentos import brain_progress
        mission = fixture['mission']
        store = self.service._native_launch_reconcile.__self__.capacity_store
        reservation, _ = store.reservations.reserve(mission.id,
            self.service._mission_row(mission.id)['workflow_version'], owner='fixture-dispatch')
        claim = store.claim(reservation['reservation_id'], engine_cap=10, repository_cap=10, lease_seconds=300)
        token = UUID(claim['token'])
        store.begin(reservation['reservation_id'], token)
        guarded = store.dispatch_graph(reservation['reservation_id'], token)
        guarded.blobs = self.blobs  # bound_service installs the same existing store before the real callback.
        return {**fixture, 'reservation': reservation, 'store': store, 'token': token, 'guarded': guarded,
            'admit': lambda: brain_progress.admit_repair_launch(self.service, guarded, reservation,
                repository_identity=self.brain._repository_identity())}

    def repair_successor(self, fixture, *, path='web/work.js'):
        view = self.service.submit_spec(spec=self.repair_spec(path),
            repo_root=str(self.repo), execution_engine='codex', review_engine='claude')
        mission = self.graph.require(view['mission_id'])
        self.graph.put_edge(mission.id, fixture['mission'].id, 'supersedes')
        self.service.approve(mission_id=mission.id, digest=view['mission_digest'],
            base_commit=mission.payload['repository']['base_commit'], approver=str(self.scope.principal))
        return self.reserve_repair_mission({**fixture, 'mission': mission, 'view': view})

    def repair_after_goal_change(self, first):
        """A separately derived/planned Mission under G2; its grant does not cover G1's Mission."""
        self.goal = self.brain.nudge(first['goal'].payload['statement'] + '\n## Context\nOwner clarified the repair.')
        self.monitor_grant = self.grant()
        episode = self.monitor_episode(first_observation_id=first['episode'].payload['first_observation_id'])
        request = proposal('submit_idea', {'text': 'Correct the retained failure\n## Evidence\n' + episode.id
            + '\n## Writable paths\nweb/index.html', 'evidence_id': episode.id, 'engine': 'stub'})
        _, trust = self.brain._trust_provenance(request, prefer_grant=True)
        effect = self.brain._execute(request, source=episode.id, trust_provenance=trust)
        self.assertEqual(effect['status'], 'acted', effect)
        self.planner.turns.append({'kind': 'proposal', 'text': 'Correct the front door reference.',
                                  'mission': self.repair_spec('web/index.html')})
        planning = proposal('plan_queued', {'idea_id': effect['result']['idea_id'], 'engine': 'stub',
                            'execution_engine': 'codex', 'review_engine': 'claude'})
        _, trust = self.brain._trust_provenance(planning, prefer_grant=True)
        accepted = self.brain._execute(planning, source=episode.id, trust_provenance=trust)
        self.assertEqual(accepted['status'], 'acted', accepted)
        settled = self.settle(accepted['result']['job_id'])
        self.assertEqual(settled['status'], 'done', settled)
        view = settled['result']
        mission = self.graph.require(view['mission_id'])
        binding = brain_delegation.active_mission_approval(self.graph, mission_id=mission.id,
            mission_version=self.service.operator_mission_version(mission.id), world_digest=self.brain.sense()[1],
            mission_digest=view['mission_digest'], base_commit=mission.payload['repository']['base_commit'],
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.assertIsNotNone(binding)
        self.service.approve(mission_id=mission.id, digest=view['mission_digest'],
            base_commit=mission.payload['repository']['base_commit'], approver=self.brain.actor, goal_delegation=binding)
        return self.reserve_repair_mission({'goal': self.graph.require(self.goal['id']), 'episode': episode,
            'mission': mission, 'derived_action': self.graph.require(effect['event_id']),
            'grant': self.monitor_grant, 'view': view})

    def repair_spec(self, path):
        return _spec(goal='Repair the front door JavaScript reference',
            outcome='The front door references the readable work JavaScript file.',
            included_scope=['Correct ' + path + ' for the front door JavaScript reference.'],
            excluded_scope=['No other conditions, files, or deployment changes.'],
            success_criteria=['tests.test_front_door verifies the referenced JavaScript file.', 'git diff --check passes.'],
            writable_paths=[path], verification_commands=[['git', 'diff', '--check'],
                ['python3', '-m', 'unittest', 'tests.test_front_door']])

    def finish_repair_run(self, fixture):
        from agentos.runner.process import ProcessHandle, RunPaths
        reservation, mission = fixture['reservation'], fixture['mission']
        paths = RunPaths((self.root / 'fixture-runs' / reservation['run_id']).resolve())
        self.graph.put_node('Run', {'engine': 'codex', 'supervisor_pid': 4242, 'run_dir': str(paths.run_dir)},
            {'creator': 'fixture', 'mission': mission.id}, node_id=reservation['run_id'])
        self.graph.put_edge(mission.id, reservation['run_id'], 'executed_as')
        self.service.registry.record(ProcessHandle(reservation['run_id'], 4242, paths))
        self.advance(mission.id, ('RUNNING', 'launch'), run_id=reservation['run_id'])
        fixture['store'].transfer_to_run(reservation['reservation_id'], fixture['token'])
        self.service.registry.mark(reservation['run_id'], 'finished')
        self.advance(mission.id, ('FAILED', 'provider_failed'), run_id=reservation['run_id'])

    def test_native_repair_launch_admission_is_owned_once_and_retains_unknown(self):
        from agentos import brain_progress
        fixture = self.repair_launch_fixture()
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: fixture['admit'](), range(2)))
        self.assertEqual(sum(owned for _, owned in results), 1)
        self.assertEqual(len({node.id for node, _ in results}), 1)
        node = results[0][0]
        self.assertEqual(node.payload['run_id'], fixture['reservation']['run_id'])
        lineage = brain_progress.repair_episode_lineage(self.graph, goal=fixture['goal'],
            episode_id=fixture['episode'].payload['episode_id'], repository_identity=self.brain._repository_identity(),
            brain_epoch=2)
        self.assertEqual(lineage['mission_ids'], [fixture['mission'].id])
        self.assertEqual([item.id for item in lineage['admissions']], [node.id])
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.brain_provider.calls, [])

    def test_native_monitor_plan_approves_under_original_derived_idea_grant(self):
        fixture = self.repair_launch_fixture(planned=True, approve=False)
        mission, view = fixture['mission'], fixture['view']
        self.assertNotIn(mission.id, fixture['grant'].payload['mission_ids'])
        binding = brain_delegation.active_mission_approval(self.graph, mission_id=mission.id,
            mission_version=self.service.operator_mission_version(mission.id), world_digest=self.brain.sense()[1],
            mission_digest=view['mission_digest'], base_commit=mission.payload['repository']['base_commit'],
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['decision_id'], fixture['grant'].id)
        result = self.service.approve(mission_id=mission.id, digest=view['mission_digest'],
            base_commit=mission.payload['repository']['base_commit'], approver=self.brain.actor, goal_delegation=binding)
        self.assertEqual(result['state'], 'APPROVED')
        admitted = self.reserve_repair_mission(fixture)['admit']()
        self.assertTrue(admitted[1])
        self.assertEqual(admitted[0].payload['grant']['decision_id'], fixture['grant'].id)
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(self.brain_provider.calls, [])

    def test_native_monitor_heading_does_not_expand_a_preexisting_grant(self):
        self.monitor_fixture()
        old = self.graph.put_node('Decision', {key: value for key, value in self.monitor_grant.payload.items()
            if key not in ('repair_monitors', approval_binding.BINDING_FIELD)}, {'creator': self.brain.actor})
        self.graph.put_edge(old.id, self.goal['id'], 'decides')
        self.service.answer_decision(decision_id=old.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        current = self.monitor_grant
        self.monitor_grant = old
        episode = self.monitor_episode()
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_not_authorized'):
            self.monitor_binding(episode)
        self.monitor_grant = current
        self.assertEqual(current.payload['repair_monitors'], ['front_door'])
        self.assertIn('requires trusted monitor evidence for: front_door', current.payload['question'])
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'binding_stale'):
            self.monitor_binding(episode)  # It passed authority; only the deliberately partial binding differs.

    def test_native_monitor_goal_bound_grant_requires_typed_evidence_at_submission(self):
        from agentos.goal_contract import parse_goal_contract
        self.monitor_fixture()
        self.goal = self.brain.nudge('Repair the selected monitor failure.\n## Budget\nderived_ideas 1\n'
            '## Derivation paths\nweb/index.html, web/work.js\n## Repair monitors\nfront_door')
        grant, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
            idea_ids=[], scope_kind=brain_delegation.SCOPE_GOAL_BOUND, repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=grant.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        plain = {'text': 'Repair without a typed observation', 'engine': 'stub'}
        before = self.graph.mutation_token()
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_evidence_required'):
            brain_delegation.require_submit_idea(self.graph, delegation={'decision_id': grant.id}, **plain,
                repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_evidence_required'):
            brain_delegation.submit_idea(self.brain, plain, {'decision_id': grant.id})
        self.assertEqual(self.graph.mutation_token(), before)
        contract = parse_goal_contract(self.graph.require(self.goal['id']).payload['statement'])
        for kind in ('operator_brain.goal_acceptance', 'operator_brain.recovery_diagnosis'):
            evidence = self.graph.put_node('Event', {'kind': kind, 'signal': 'failed',
                'standing_intent_id': self.goal['id']}, {'creator': self.brain.actor})
            target = {'text': 'Repair\n## Evidence\n' + evidence.id + '\n## Writable paths\nweb/index.html',
                      'evidence_id': evidence.id, 'engine': 'stub'}
            before = self.graph.mutation_token()
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_evidence_required'):
                brain_delegation.require_derived_idea(self.graph, delegation={'decision_id': grant.id},
                    evidence_id=evidence.id, text=target['text'], contract=contract,
                    repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
            with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_evidence_required'):
                brain_delegation.submit_idea(self.brain, target, {'decision_id': grant.id})
            self.assertEqual(self.graph.mutation_token(), before)
        episode = self.monitor_episode()
        binding = brain_delegation.active_derived_idea_grant(self.graph, evidence_id=episode.id,
            text='Repair\n## Evidence\n' + episode.id + '\n## Writable paths\nweb/index.html',
            contract=parse_goal_contract(self.graph.require(self.goal['id']).payload['statement']),
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['decision_id'], grant.id)

    def test_native_repair_admission_rechecks_pause_writer_and_commit_boundary(self):
        import psycopg
        from agentos import brain_progress
        fixture = self.repair_launch_fixture()
        with self.graph.transaction():
            with self.assertRaisesRegex(StorageError, 'repair_outer_transaction'):
                fixture['admit']()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            brain_progress.admit_repair_launch(self.service, self.reader_graph(), fixture['reservation'],
                repository_identity=self.brain._repository_identity())
        self.brain.conversational_intent('/pause')
        with self.assertRaisesRegex(StorageError, 'repair_authority_unavailable'):
            fixture['admit']()
        self.assertEqual(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND), [])
        self.brain.conversational_intent('/resume')
        real = fixture['guarded'].transaction
        @contextmanager
        def lost_ack():
            with real() as tx:
                yield tx
            raise RuntimeError('fixture lost commit acknowledgement')
        with patch.object(fixture['guarded'], 'transaction', lost_ack):
            with self.assertRaisesRegex(RuntimeError, 'lost commit acknowledgement'):
                fixture['admit']()
        node, owned = fixture['admit']()
        self.assertFalse(owned)
        self.assertEqual(len(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND)), 1)
        self.assertIsNone(self.graph.get(node.payload['run_id']))

    def test_native_repair_launch_refuses_a_restored_epoch_before_admission(self):
        from agentos import brain_progress
        from agentos.storage import recovery
        fixture = self.repair_launch_fixture()
        recovery.fence_project(self.database, self.scope, self.project, reason='fixture restored project')
        with self.assertRaisesRegex(StorageError, 'fenced'):
            fixture['admit']()
        self.assertEqual(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND), [])

    def test_native_repair_attempts_span_successors_diagnoses_and_new_owner_grant(self):
        from agentos import brain_progress
        first = self.repair_launch_fixture()
        first['admit']()
        second = self.repair_successor(first)
        with self.assertRaisesRegex(StorageError, 'repair_episode_active'):
            second['admit']()
        self.finish_repair_run(first)
        self.assertTrue(second['admit']()[1])
        self.finish_repair_run(second)
        third = self.repair_successor(second, path='web/index.html')
        self.graph.put_node('Event', {'kind': 'operator_brain.recovery_diagnosis',
            'mission_id': third['mission'].id, 'disposition': 'retry_run'}, {'creator': self.brain.actor})
        self.goal = self.brain.nudge(first['goal'].payload['statement'] + '\n## Context\nNew corrective diagnosis.')
        decision, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
            idea_ids=[], mission_ids=[third['mission'].id], repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=decision.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        with self.assertRaisesRegex(StorageError, 'repair_attempts_exhausted'):
            third['admit']()
        self.assertEqual(len(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND)), 2)

    def test_native_repair_known_executor_exit_cannot_settle_unknown_pipeline_claim(self):
        first = self.repair_launch_fixture()
        first['admit']()
        self.finish_repair_run(first)
        unknown = self.graph.put_node('Receipt', {'effect': 'restart_recovery',
            'run': first['reservation']['run_id'], 'mission': first['mission'].id}, {'creator': 'fixture'})
        self.graph.put_edge(unknown.id, first['reservation']['run_id'], 'receipt_of')
        second = self.repair_successor(first)
        with self.assertRaisesRegex(StorageError, 'pipeline_restart_outcome_unknown'):
            second['admit']()
        self.assertEqual(self.graph.neighbors(unknown.id, edge_type='receipt_of', direction='in'), [])

    def test_native_repair_lineage_keeps_prior_goal_admission_under_its_own_grant(self):
        from agentos import brain_progress
        first = self.repair_launch_fixture()
        first['admit']()
        self.finish_repair_run(first)
        second = self.repair_after_goal_change(first)
        self.assertFalse(brain_delegation._mission_covered(self.graph, second['grant'].payload, first['mission'],
            goal_id=second['goal'].id, actor=self.brain.actor, brain_epoch=2, owner=str(self.scope.principal)))
        self.assertTrue(second['admit']()[1])
        self.assertEqual(second['episode'].payload['episode_id'], first['episode'].payload['episode_id'])
        lineage = brain_progress.repair_episode_lineage(self.graph, goal=second['goal'],
            episode_id=second['episode'].payload['episode_id'], repository_identity=self.brain._repository_identity(),
            brain_epoch=2)
        self.assertEqual(lineage['mission_ids'], sorted([first['mission'].id, second['mission'].id]))
        self.assertEqual({node.payload['grant']['goal_id'] for node in lineage['admissions']},
                         {first['goal'].id, second['goal'].id})

    def test_native_repair_active_slot_spans_changed_deployment_and_new_goal(self):
        import os
        import time
        from agentos import brain_progress, system_health
        from tests.test_infra_watchdog import wd
        first = self.repair_launch_fixture()
        first['admit']()
        reading = deepcopy(self.monitor_source.payload['reading'])
        now = time.time()
        reading.update(started_at=now, observed_at=now)
        reading['target']['commit'] = 'e' * 40
        wd.write_status(str(self.service.state_root / 'infra-watchdog'), {},
                        {'product_readings': {'front_door': reading}}, now)
        with patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
            observed = system_health.retain_product_readings(self.service, now=now)
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'monitor_anchor_invalid'):
            first['admit']()
        self.monitor_source = self.graph.require(observed['event_id'])
        self.goal = self.brain.nudge(first['goal'].payload['statement'] + '\n## Context\nNew deployment observation.')
        self.monitor_grant = self.grant()
        episode = self.monitor_episode()
        request = proposal('submit_idea', {'text': 'Correct the new observed failure\n## Evidence\n' + episode.id
            + '\n## Writable paths\nweb/work.js', 'evidence_id': episode.id, 'engine': 'stub'})
        _, trust = self.brain._trust_provenance(request, prefer_grant=True)
        effect = self.brain._execute(request, source=episode.id, trust_provenance=trust)
        self.assertEqual(effect['status'], 'acted', effect)
        view = self.service.submit_spec(spec=self.repair_spec('web/work.js'), repo_root=str(self.repo),
            origin_idea=effect['result']['idea_id'], execution_engine='codex', review_engine='claude')
        mission = self.graph.require(view['mission_id'])
        grant, _ = brain_delegation.create_decision(self.graph, goal=self.graph.require(self.goal['id']),
            idea_ids=[], mission_ids=[mission.id], repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=grant.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        self.service.approve(mission_id=mission.id, digest=view['mission_digest'],
            base_commit=mission.payload['repository']['base_commit'], approver=str(self.scope.principal))
        second = self.reserve_repair_mission({'mission': mission})
        with self.assertRaisesRegex(StorageError, 'repair_episode_active'):
            second['admit']()
        self.assertEqual(len(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND)), 1)

    def test_native_service_launch_records_repair_admission_immediately_before_executor(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from agentos import brain_progress
        from agentos.storage import service_launch
        fixture = self.repair_launch_fixture(reserve=False)
        reached = []
        def execute(**kwargs):
            rows = self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND)
            self.assertEqual(len(rows), 1)
            self.assertFalse(self.database.transaction_active)
            reached.append(rows[0].payload['reservation_id'])
            raise RuntimeError('fixture executor entered')
        self.service.executor = SimpleNamespace(launch=execute, cancel=Mock())
        def prepared(bound, **kwargs):
            return bound.executor.launch()
        with patch.object(MissionService, '_launch_engine', prepared), \
                patch.object(self.service, '_engine_health_reason', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'fixture executor entered'):
                service_launch.start(self.service, self.service._native_reconcile.__self__,
                    mission_id=fixture['mission'].id, payload=dict(fixture['mission'].payload),
                    cursor=self.service._cursor(fixture['mission'].id),
                    assessment=SimpleNamespace(fingerprint='fixture', running_by_host={}))
        self.assertEqual(len(reached), 1)

    def test_audited_derived_idea_changes_progress_and_resident_model_plans_without_owner_prompt(self):
        self.derived_fixture()
        self.assert_resident_plans_derived()

    def test_audited_derived_plan_can_reduce_its_draft_under_the_existing_planning_grant(self):
        self.narrow_derived_plan('goal_delegated')

    def test_graduated_native_planning_source_can_narrow_under_the_current_goal_grant(self):
        for index in range(3):
            idea = self.service.queue_idea(f'Document owner example {index}', str(self.repo), 'brian')['id']
            self.brain.nudge('Plan ' + idea)
            self.planner.turns.append(ready())
            self.brain_provider.responses.append(proposal('plan_queued', {'idea_id': idea, 'engine': 'stub',
                'execution_engine': 'claude', 'review_engine': 'codex'}))
            pending = self.brain.step()
            self.assertEqual(pending['status'], 'awaiting_human', pending)
            self.service.answer_decision(decision_id=pending['decision_id'], choice='authorize',
                approver=str(self.scope.principal), channel='browser')
            acted = self.brain._resume_authorization(self.graph.require(pending['decision_id']))
            self.assertEqual(acted['status'], 'acted', acted)
            self.assertEqual(self.settle(acted['result']['job_id'])['status'], 'done')
        self.assertTrue(brain_trust.trust_snapshot(self.graph, self.brain._repository_identity(), 'plan_queued')['graduated'])
        plan_event, effect = self.narrow_derived_plan('do_and_report')
        card = next(node for node in brain_trust._nodes(self.graph, 'Decision', brain_trust.RATIFICATION_KIND)
                    if node.payload.get('action_event_id') == plan_event.id)
        self.service.answer_decision(decision_id=card.id, choice='reverse',
            approver=str(self.scope.principal), channel='browser')
        self.assertFalse(brain_trust.trust_snapshot(self.graph, self.brain._repository_identity(), 'plan_queued')['graduated'])
        from agentos import brain_scope_narrowing
        self.assertTrue(brain_scope_narrowing.audit(self.graph, effect), 'later reversal cannot rewrite past authority')

    def test_native_graduation_uses_actual_authority_link_and_judgment_publication(self):
        from agentos import brain_scope_narrowing
        trust = {'trust_contract_version': 1, 'repository_identity': self.brain._repository_identity(),
            'action_class': 'plan_queued', 'trust_band': 'graduating', 'eligibility': {'eligible': True},
            'authorization_mode': 'ask_first', 'ask_first': True, 'trust_snapshot': {'required_ratifications': 3},
            'action': 'plan_queued', 'target': {'idea_id': self.idea, 'engine': 'stub'}}
        decision = self.graph.put_node('Decision', {'kind': brain_trust.AUTHORIZATION_KIND, **trust}, {'creator': self.brain.actor})
        answer = self.graph.put_node('Answer', {'choice': 'authorize'}, {'creator': str(self.scope.principal), 'channel': 'browser'})
        self.graph.put_node('Event', {'kind': brain_trust.ACTION_EVENT_KIND, 'status': 'success',
            'authorization_id': decision.id, **trust}, {'creator': self.brain.actor})
        cutoff = self.graph.put_node('Event', {'kind': 'fixture.cutoff'}, {'creator': 'fixture'})
        self.graph.put_edge(answer.id, decision.id, 'answers')
        self.assertEqual(brain_trust.trust_snapshot(self.graph, trust['repository_identity'], 'plan_queued')['consecutive_ratifications'], 1)
        self.assertEqual(brain_trust.trust_snapshot(self.graph, trust['repository_identity'], 'plan_queued',
                                                  before_id=cutoff.id)['consecutive_ratifications'], 0)
        reversed_answer = self.graph.put_node('Answer', {'choice': 'reject'},
            {'creator': str(self.scope.principal), 'channel': 'browser'})
        self.graph.put_edge(reversed_answer.id, decision.id, 'answers')
        after = self.graph.put_node('Event', {'kind': 'fixture.after'}, {'creator': 'fixture'})
        with self.database.read_snapshot(self.scope) as conn:
            positions = {row['stream']: row['position'] for row in conn.execute(
                'SELECT stream,position FROM journal WHERE workspace_id=%s AND project_id=%s AND version=0 AND stream=ANY(%s)',
                (self.scope.workspace, self.project, ['node:' + cutoff.id, 'node:' + after.id]))}
        self.assertTrue(brain_scope_narrowing._intervening_plan_change(self.graph, trust,
            positions['node:' + cutoff.id], positions['node:' + after.id]))

    def narrow_derived_plan(self, planning_mode):
        from agentos import brain_scope_narrowing as narrowing
        from agentos.oracle.planner import Planner
        self.derived_fixture(paths='docs/widget.md', writable='docs/widget.md')
        self.planner.turns.append({'kind': 'proposal', 'text': 'A draft with an unnecessary extra path.',
            'mission': _spec(writable_paths=['docs/widget.md', 'docs/optional.md'])})
        self.brain_provider.responses.append(proposal('plan_queued', {'idea_id': self.derived.id,
            'engine': 'stub', 'execution_engine': 'claude', 'review_engine': 'codex'}))
        with ExitStack() as historical:
            if planning_mode == 'do_and_report':
                # Retain the pre-grant-precedence history that recovery must still audit.
                historical.enter_context(patch.object(brain_delegation, 'active_plan_grant', return_value=None))
            planned = self.brain.step()
        self.assertEqual(planned['status'], 'acted', planned)
        plan_event = self.graph.require(planned['event_id'])
        self.assertEqual(plan_event.payload['authorization_mode'], planning_mode)
        if planning_mode == 'do_and_report':
            self.assertNotIn('goal_delegation', plan_event.payload)
            self.assertIn('ratification_evidence_id', plan_event.payload)
        original = self.settle(planned['result']['job_id'])
        self.assertEqual(original['status'], 'done', original)
        source = original['result']['mission_id']
        conversation = original['result']['conversation_id']
        self.assertNotIn(self.derived.id, self.derived_card.payload['idea_ids'])
        self.assertNotIn(source, self.derived_card.payload['mission_ids'])
        target = {'conversation_id': conversation, 'expected_conversation_id': conversation,
            'message': 'Remove the extra path; retain all outcomes, checks and runtime controls.',
            'amendments': {'scope': {'writable_paths': ['docs/widget.md'], 'limits': {'max_files': 1}}}}
        _classification, trust = self.brain._trust_provenance(proposal('reply', target))
        value = trust['goal_delegation']
        self.brain.conversational_intent('/pause')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'goal_inactive'):
            narrowing.require(self.service, value, target)
        self.brain.conversational_intent('/resume')
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'reader')
        with self.assertRaisesRegex(brain_delegation.DelegationError, 'native_owner_required'):
            narrowing.require(self.service, value, target)
        self.identities.membership(self.scope.workspace, self.project, self.scope.principal, 'owner')
        private = ProjectGraph(self.database, self.scope, self.private, blobs=self.blobs)
        with self.assertRaises(brain_delegation.DelegationError):
            narrowing._binding(private, value, target, repository_identity=self.brain._repository_identity(),
                               epoch=2, actor=self.brain.actor)
        self.brain_provider.responses.append({**proposal('reply', target), 'bind_mission': source})
        with patch.object(Planner, '_turn', side_effect=AssertionError('A scope reduction called a provider')):
            result = self.brain.step()
            self.assertEqual(result['status'], 'acted', result)
            revised = self.settle(result['result']['job_id'])
        self.assertEqual(revised['status'], 'done', revised)
        mission = revised['result']['mission']
        self.assertEqual(mission['writable_paths'], ['docs/widget.md'])
        self.assertEqual(mission['limits']['max_files'], 1)
        for field in ('outcome', 'success_criteria', 'verification_commands', 'engine_mix', 'network'):
            self.assertEqual(mission[field], original['result']['mission'][field], field)
        effect = self.graph.require(result['event_id'])
        self.assertTrue(narrowing.audit(self.graph, effect))
        self.assertEqual(narrowing.result_mission_id(self.graph, effect), revised['result']['mission_id'])
        self.assertEqual(effect.payload['goal_delegation']['decision_id'], self.derived_card.id)
        self.assertEqual(len(brain_delegation._audited_derivations(self.graph, self.goal['id'],
            brain_epoch=2, actor=self.brain.actor)), 1)
        self.brain.conversational_intent('/pause')
        self.assertTrue(narrowing.audit(self.graph, effect), 'later pause preserves truthful history')
        self.assertFalse(narrowing.audit(private, effect))
        read_json = self.graph.blobs.read_json
        def altered_goal(ref):
            body = read_json(ref)
            if body == original['request']:
                return {**body, 'planning_goal': body['planning_goal'] + ' altered'}
            return body
        with patch.object(self.graph.blobs, 'read_json', side_effect=altered_goal):
            self.assertFalse(narrowing.audit(self.graph, effect), 'changed Goal context is not authority')
        return plan_event, effect

    def test_derived_draft_without_recorded_goal_planning_cannot_claim_narrowing_authority(self):
        from agentos.ids import ulid
        def check_case(self, case):
            with self.subTest(case=case):
                path = 'docs/' + case + '.md'
                self.derived_fixture(paths=path, writable=path)
                planning = proposal('plan_queued', {'idea_id': self.derived.id, 'engine': 'stub',
                    'execution_engine': 'claude', 'review_engine': 'codex'})
                _classification, trust = self.brain._trust_provenance(planning)
                fields = {'action': 'plan_queued', 'target': planning['target'], **trust,
                    'repo_root': self.brain.repo_root, 'standing_intent_id': self.goal['id']}
                if case == 'unproven_graduation':
                    fields.pop('goal_delegation')
                    fields.update(authorization_mode='do_and_report', ask_first=False,
                        trust_snapshot={'required_ratifications': 3, 'graduated': True, 'consecutive_ratifications': 63,
                                        'ratification_ids': ['unproven-credit'], 'last_reversal_id': None})
                    fields = brain_trust.bind_ratification_evidence(self.brain, planning,
                        {'idea_id': self.derived.id, 'idea_status': 'queued', 'idea_in_repository': True}, [], fields)
                decision_id, answer_id = ulid(), ulid()
                def record_grant():
                    self.graph.put_node('Decision', dict(self.derived_card.payload),
                        {'creator': self.brain.actor}, node_id=decision_id)
                    self.graph.put_node('Answer', {'choice': 'authorize', 'approver': str(self.scope.principal)},
                        {'creator': str(self.scope.principal), 'channel': 'browser'}, node_id=answer_id)
                if case in {'late_grant', 'late_links'}:
                    fields['goal_delegation'] = {**fields['goal_delegation'],
                        'decision_id': decision_id, 'answer_id': answer_id}
                    if case == 'late_links':
                        record_grant()
                source = (self.brain._event('operator_brain.decision', fields, self.goal['id'])
                          if case in {'late_grant', 'late_links', 'unproven_graduation'} else None)
                if case == 'unproven_graduation':
                    fields, _binding = brain_trust.effect_provenance(self.brain, fields)
                self.planner.turns.append({'kind': 'proposal', 'text': 'An owner-planned draft.',
                    'mission': _spec(writable_paths=[path, 'docs/optional.md'])})
                identity = self.jobs.submit(kind='plan_queued_idea', request={**planning['target'], 'role': None},
                    meta={'source_kind': 'operator_brain'})
                job = self.settle(identity)
                self.assertEqual(job['status'], 'done', job)
                conversation = job['result']['conversation_id']
                target = {'conversation_id': conversation, 'expected_conversation_id': conversation,
                    'message': 'Narrow this draft.', 'amendments': {'scope': {'limits': {'max_files': 1}}}}
                _classification, uncovered = self.brain._trust_provenance(proposal('reply', target))
                self.assertNotEqual(uncovered['authorization_mode'], 'goal_delegated')
                if case == 'late_grant':
                    record_grant()
                if case in {'late_grant', 'late_links'}:
                    self.graph.put_edge(decision_id, self.goal['id'], 'decides')
                    self.graph.put_edge(answer_id, decision_id, 'answers')
                if source is None:
                    source = self.brain._event('operator_brain.decision', fields, self.goal['id'])
                result = ({'mission_id': job['result']['mission_id']} if case == 'direct_result'
                          else {'job_id': identity, 'status': 'queued'})
                claimed = self.brain._event('operator_brain.action', {**fields, 'status': 'success',
                    'result': result}, source.id)
                self.assertEqual(brain_delegation.audit_delegated_effect(self.graph, claimed), case != 'unproven_graduation')
                self.assertTrue(brain_delegation._planned_under_goal(self.graph,
                    mission_id=job['result']['mission_id'], goal_id=self.goal['id'],
                    allowed_ideas={self.derived.id}, actor=self.brain.actor, brain_epoch=2))
                _classification, denied = self.brain._trust_provenance(proposal('reply', target))
                self.assertNotEqual(denied['authorization_mode'], 'goal_delegated')
                self.assertEqual(len(self.jobs.snapshot()), 1)
        for case in ('direct_result', 'late_decision', 'late_grant', 'late_links', 'unproven_graduation'):
            with self.subTest(case=case):
                fixture = type(self)(self._testMethodName)
                try:
                    fixture.setUp()
                    check_case(fixture, case)
                finally:
                    fixture.doCleanups()

    def added_derivation_floor(self, path='maintenance/guard.py'):
        return patch.object(brain_trust, 'FLOOR_MODULES', (*brain_trust.FLOOR_MODULES, path))

    def test_later_unrelated_protection_preserves_history_and_native_planning_but_creation_stays_strict(self):
        from agentos.goal_contract import parse_goal_contract
        self.derived_fixture(paths='README.md\nmaintenance')
        with self.added_derivation_floor():
            contract = parse_goal_contract(self.graph.require(self.goal['id']).payload['statement'])
            self.assertEqual([item['code'] for item in contract.findings], ['goal_contract.enforcement_path'])
            self.assertEqual(contract.derivation_paths, ('README.md',))
            self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.derived_action))
            with self.assertRaises(BrainError) as caught:
                self.brain.nudge(self.graph.require(self.goal['id']).payload['statement'])
            self.assertEqual(caught.exception.code, 'brain.goal_contract_invalid')
            self.assert_resident_plans_derived()

    def next_derived_proposal(self):
        evidence = self.graph.put_node('Event', {'kind': 'operator_brain.goal_acceptance',
            'signal': 'failed', 'standing_intent_id': self.goal['id']}, {'creator': self.brain.actor})
        return proposal('submit_idea', {'text': self.derived_text.replace(self.derived_evidence.id, evidence.id),
            'evidence_id': evidence.id, 'engine': 'stub'})

    def test_same_native_goal_and_grant_allow_remaining_paths_without_refunding_budget(self):
        self.derived_fixture(paths='README.md\nmaintenance')
        goal = self.graph.require(self.goal['id'])
        original_binding = self.derived_action.payload['goal_delegation']
        with self.added_derivation_floor():
            from agentos.goal_contract import parse_goal_contract
            for path, code in (('maintenance/guard.py', 'enforcement_path'),
                               ('maintenance/ordinary.py', 'derivation_path_out_of_scope')):
                with self.assertRaises(brain_delegation.DelegationError) as caught:
                    brain_delegation.require_derived_idea(self.graph, delegation=original_binding,
                        evidence_id=self.derived_evidence.id, text=self.derived_text.replace('README.md', path),
                        contract=parse_goal_contract(goal.payload['statement']),
                        repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
                self.assertEqual(caught.exception.code, 'brain.delegation.' + code)
            self.brain_provider.responses.append(self.next_derived_proposal())
            result = self.brain.run_progress_turn()
            self.assertEqual(result['status'], 'acted', result)
            action = self.graph.require(result['event_id'])
            binding = action.payload['goal_delegation']
            for key in ('goal_id', 'goal_digest', 'decision_id', 'answer_id', 'budget_limit'):
                self.assertEqual(binding[key], original_binding[key], key)
            self.assertEqual(binding['derived_consumed'], 1)
            self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, action))
            state, _ = self.brain.sense()
            self.assertEqual(state['derived_budget'], {'limit': 2, 'consumed': 2, 'remaining': 0})
            self.assertEqual(self.brain._active_intent_node().digest, goal.digest)
            self.brain_provider.responses.append(self.next_derived_proposal())
            self.assertNotEqual(self.brain.run_progress_turn()['status'], 'acted')
            self.assertEqual(len(brain_delegation._audited_derivations(self.graph, goal.id,
                brain_epoch=2, actor=self.brain.actor)), 2)

    def test_new_derivation_refuses_unaccountable_prior_success_without_refund(self):
        self.derived_fixture(paths='README.md\nmaintenance', writable='maintenance/ordinary.py')
        with self.added_derivation_floor():
            item = self.next_derived_proposal()
            item['target']['text'] = item['target']['text'].replace('maintenance/ordinary.py', 'README.md')
            state, _ = self.brain.sense()
            self.assertEqual(state['derived_budget']['remaining'], 0)
            self.assertEqual(state['derived_budget']['unaccounted_actions'], [self.derived_action.id])
            self.brain_provider.responses.append(item)
            self.assertNotEqual(self.brain.run_progress_turn()['status'], 'acted')
            self.assertEqual(self.jobs.snapshot(), [])
            self.assertEqual(len(self.graph.nodes_of_type('Idea')), 3)

    def test_goal_delegated_ordinary_submission_does_not_consume_or_block_derivation(self):
        from dataclasses import replace
        self.goal = self.brain.nudge('Repair documentation failures.\n## Budget\nderived_ideas 2\n'
            '## Derivation paths\nREADME.md\nmaintenance')
        card = self.brain.conversational_intent('/delegate-approvals')
        self.service.answer_decision(decision_id=card['decision_id'], choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        private = ProjectGraph(self.database, self.scope, self.private, blobs=self.blobs)
        hidden_idea = private.put_node('Idea', {'text': 'Document the fixture'}, {'creator': self.brain.actor})
        hidden_conversation = private.put_node('Conversation', {'turns': []}, {'creator': 'oracle'})
        private.put_edge(hidden_conversation.id, hidden_idea.id, 'derived_from')
        self.planner.turns.append(ready())
        self.brain_provider.responses.append(proposal('submit_idea', {'text': 'Document the fixture', 'engine': 'stub'}))
        # Only scripted provider routing is qualified; native authority and
        # ordinary planning/publication still run through their real paths.
        with patch.object(self.service, '_planning_execution_engines', return_value={'claude', 'codex'}):
            ordinary = self.brain.step()
        self.assertEqual(ordinary['status'], 'acted', ordinary)
        event = self.graph.require(ordinary['event_id'])
        self.assertEqual(event.payload['action_class'], 'submit_idea')
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        foreign_result = replace(event, payload={**event.payload,
            'result': {'conversation_id': hidden_conversation.id}})
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, foreign_result))
        with self.added_derivation_floor():
            evidence = self.graph.put_node('Event', {'kind': 'operator_brain.goal_acceptance',
                'signal': 'failed', 'standing_intent_id': self.goal['id']}, {'creator': self.brain.actor})
            next_action = proposal('submit_idea', {'engine': 'stub',
                'text': 'Repair documentation\n## Evidence\n' + evidence.id + '\n## Writable paths\nREADME.md',
                'evidence_id': evidence.id})
            state, digest = self.brain.sense()
            self.brain_provider.responses.append({'world_digest': digest, 'actions': [next_action],
                'mission_actions': [{**proposal('report_only', {'message': 'Hold this separate plan.'}),
                    'mission_id': row['mission_id'], 'mission_version': row['version']} for row in state['missions']]})
            derived = self.brain.step()
            result = next(row for row in derived['results'] if row.get('action') == 'submit_idea')
            self.assertEqual(result['status'], 'acted', derived)
            binding = self.graph.require(result['event_id']).payload['goal_delegation']
            self.assertEqual(binding['derived_consumed'], 0)
            self.assertEqual(binding['decision_id'], card['decision_id'])
            self.assertEqual(brain_delegation._derived_consumed(self.graph, self.goal['id'],
                brain_epoch=2, actor=self.brain.actor), 1)

    def test_historical_protected_or_no_longer_covered_idea_cannot_reenter_scope(self):
        for floor, writable, refusal in (
                ('README.md', 'README.md', 'enforcement_path'),
                ('maintenance/guard.py', 'maintenance/ordinary.py', 'derivation_path_out_of_scope')):
            with self.subTest(floor=floor):
                self.derived_fixture(paths='README.md\nmaintenance', writable=writable)
                with self.added_derivation_floor(floor):
                    self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, self.derived_action))
                    self.assertNotIn(self.derived.id,
                        self.brain._goal_scope(self.graph.require(self.goal['id']))['ideas'])
                    binding = self.derived_action.payload['goal_delegation']
                    with self.assertRaises(brain_delegation.DelegationError) as caught:
                        brain_delegation._derived_binding(self.graph, self.derived_card,
                            self.graph.require(binding['answer_id']), evidence_id=self.derived_evidence.id,
                            text=self.derived_text, repository_identity=self.brain._repository_identity(),
                            brain_epoch=2, actor=self.brain.actor, consumed=0, before_id=self.derived_action.id)
                    self.assertEqual(caught.exception.code, 'brain.delegation.' + refusal)
                    self.brain_provider.responses.append(proposal('plan_queued',
                        {'idea_id': self.derived.id, 'engine': 'stub'}))
                    self.assertNotEqual(self.brain.step()['status'], 'acted')
                    self.assertEqual(self.jobs.snapshot(), [])

    def assert_resident_plans_derived(self):
        import json
        from threading import Event
        from agentos.brain_driver import BrainDriver, prepare_operator_driver
        from tests.support import load_scaled
        after, _ = self.brain.sense()
        targets = {row['id']: row for row in after['assignment_targets']}
        self.assertEqual(set(targets), {self.idea, self.derived.id})
        self.assertEqual(targets[self.derived.id]['status'], 'queued')
        self.assertEqual(after['queued_idea_depth'], 2)
        self.assertNotEqual(self.brain.progress_digest(after), self.before_derived_progress)
        self.assertEqual(self.brain.continuation()['status'], 'pending')
        test = self
        class ChooseDerived(ScriptedTransport):
            def run_turn(self, **request):
                context = next(json.loads(line) for line in request['prompt'].splitlines()
                    if line.startswith('{') and '"state_digest"' in line and '"state"' in line)
                choices = [row for row in context['state']['assignment_targets']
                           if row['type'] == 'Idea' and row['status'] == 'queued' and row['id'] != test.idea]
                test.assertEqual([row['id'] for row in choices], [test.derived.id])
                self.responses.append(proposal('plan_queued', {'idea_id': choices[0]['id'], 'engine': 'stub',
                    'execution_engine': 'claude', 'review_engine': 'codex'}))
                return super().run_turn(**request)
        model = ChooseDerived(engine_id='brain-fixture')
        self.service.transports['brain-fixture'] = model
        self.planner.turns.append(ready())
        self.brain.retire_generation()
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        driver = BrainDriver(self.brain, interval=3600, monitor=False,
                             startup_check=lambda: prepare_operator_driver(self.brain, driver))
        finished, release = Event(), Event()
        record = driver._record
        def completed(value):
            record(value)
            if value.get('action') == 'plan_queued' and value.get('status') == 'acted':
                finished.set()
                if not release.wait(load_scaled(300)):
                    raise AssertionError('Fixture did not release the completed planning turn')
        with patch.object(driver, '_record', side_effect=completed):
            driver.start()
            try:
                wait_until(finished.is_set, describe='Audited derived work did not reach native planning', evidence=driver.last)
                self.assertEqual(len(self.jobs.snapshot()), 1)
                job = self.settle(self.jobs.snapshot()[0]['job_id'])
            finally:
                driver.stop(); release.set(); driver.join(timeout=load_scaled(5))
        self.assertFalse(driver.is_alive())
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['request']['idea_id'], self.derived.id)
        self.assertEqual(len(model.calls), 1)
        actions = self.graph.events_with_kind_prefix(kind_prefix='operator_brain.action',
            payload_equals={'action': 'plan_queued', 'standing_intent_id': self.goal['id'], 'status': 'success'},
            creator=self.brain.actor, limit=5)
        self.assertEqual(len(actions), 1)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, actions[0]))

    def test_tags_and_target_added_events_cannot_expand_the_closed_goal(self):
        self.derived_fixture()
        forged = self.service.queue_idea(self.derived_text, str(self.repo), self.brain.actor,
                                        tags=['brain-derived', self.goal['id']])['id']
        self.brain._record_goal_target(self.goal['id'], forged, reason='created_by_submit_idea')
        state, _ = self.brain.sense()
        self.assertEqual({row['id'] for row in state['assignment_targets']}, {self.idea, self.derived.id})
        self.assertNotIn(forged, self.brain._goal_scope(self.graph.require(self.goal['id']))['ideas'])
        self.brain_provider.responses.append(proposal('plan_queued', {'idea_id': forged, 'engine': 'stub'}))
        result = self.brain.step()
        self.assertNotEqual(result['status'], 'acted', result)
        self.assertEqual(self.jobs.snapshot(), [])

    def prepared_derived_plan(self):
        item = proposal('plan_queued', {'idea_id': self.derived.id, 'engine': 'stub'})
        _, trust = self.brain._trust_provenance(item)
        self.assertIn('goal_delegation', trust)
        source = self.brain._event('operator_brain.decision', {**item, **trust,
            'standing_intent_id': self.goal['id']}, self.goal['id'])
        return item, trust, source

    def test_other_goal_and_stale_binding_cannot_adopt_a_derived_idea(self):
        self.derived_fixture()
        item, trust, source = self.prepared_derived_plan()
        old_goal = self.goal['id']
        self.goal = self.brain.nudge('Plan only ' + self.idea)
        self.grant()
        # A copied target event in the new Goal is still not derivation authority.
        self.brain._record_goal_target(self.goal['id'], self.derived.id, reason='created_by_submit_idea')
        state, _ = self.brain.sense()
        self.assertEqual({row['id'] for row in state['assignment_targets']}, {self.idea})
        result = self.brain._execute(item, source=source.id, trust_provenance=trust)
        self.assertEqual(result['status'], 'stale', result)
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.derived_action.payload['standing_intent_id'], old_goal)

    def test_paused_goal_retains_derived_history_but_refuses_planning_authority(self):
        self.derived_fixture(paths='README.md\nmaintenance')
        self.enterContext(self.added_derivation_floor())
        item, trust, source = self.prepared_derived_plan()
        self.brain.conversational_intent('/pause')
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self.derived_action))
        self.assertIn(self.derived.id, self.brain._goal_scope(self.graph.require(self.goal['id']))['ideas'])
        result = self.brain._execute(item, source=source.id, trust_provenance=trust)
        self.assertEqual(result['status'], 'stale', result)
        self.assertEqual(self.jobs.snapshot(), [])

    def test_stale_derived_binding_cannot_enter_current_goal_targets(self):
        self.derived_fixture()
        forged = self.service.queue_idea(self.derived_text, str(self.repo), self.brain.actor,
                                        tags=['brain-derived', self.goal['id']])['id']
        payload = dict(self.derived_action.payload)
        payload.update(result={'idea_id': forged}, goal_delegation={**payload['goal_delegation'],
            'derived_consumed': 1, 'goal_digest': 'sha256:stale-goal'})
        copied = self.graph.put_node('Event', payload, {'creator': self.brain.actor})
        self.brain._record_goal_target(self.goal['id'], forged, reason='created_by_submit_idea')
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, copied))
        state, _ = self.brain.sense()
        self.assertEqual({row['id'] for row in state['assignment_targets']}, {self.idea, self.derived.id})
        self.assertEqual(state['derived_budget']['consumed'], 1)
        self.assertEqual(self.jobs.snapshot(), [])

    def test_revoked_native_principal_cannot_plan_historically_visible_derived_work(self):
        from psycopg.errors import InsufficientPrivilege
        self.derived_fixture(paths='README.md\nmaintenance')
        self.enterContext(self.added_derivation_floor())
        item, trust, source = self.prepared_derived_plan()
        self.assertIn(self.derived.id, self.brain._goal_scope(self.graph.require(self.goal['id']))['ideas'])
        self.identities.revoke(self.scope.workspace, self.scope.principal)
        with self.assertRaises((StorageError, InsufficientPrivilege)):
            self.brain._execute(item, source=source.id, trust_provenance=trust)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.jobs WHERE workspace_id=%s AND project_id=%s',
            (self.scope.workspace, self.project)).fetchone()[0], 0)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND id=ANY(%s)',
            (self.scope.workspace, [self.derived.id, self.derived_action.id])).fetchone()[0], 2)

    def test_derived_cohort_excludes_foreign_repository_and_private_project_records(self):
        self.derived_fixture()
        private = ProjectGraph(self.database, self.scope, self.private, blobs=self.blobs)
        hidden = []
        for graph, repo in ((self.graph, str(self.root / 'foreign-repository')), (private, str(self.repo))):
            idea = graph.put_node('Idea', {'text': self.derived_text, 'status': 'queued', 'repository_root': repo},
                                  {'creator': self.brain.actor})
            event = graph.put_node('Event', {**dict(self.derived_action.payload), 'result': {'idea_id': idea.id},
                'goal_delegation': {**self.derived_action.payload['goal_delegation'], 'derived_consumed': 1}},
                {'creator': self.brain.actor})
            if graph is self.graph:
                self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
            hidden.append(idea.id)
        state, _ = self.brain.sense()
        visible = {row['id'] for row in state['assignment_targets']}
        self.assertEqual(visible, {self.idea, self.derived.id})
        self.assertFalse(visible.intersection(hidden))
        self.assertEqual(self.jobs.snapshot(), [])
