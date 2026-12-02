"""A native rejected candidate informs model choice without starting a replan.

Graph, workflow, Brain authorization, and planning Jobs are real disposable
PostgreSQL collaborators. Only model responses and the fixture's initial
execution side effects are replaced; no provider or live state is used.
"""

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import mock

from agentos.brain import OperatorBrain
from agentos.brain_senses import SenseError
from agentos.ids import utc_now
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import ScriptedOracleTransport
from tests.native_case import NativeCase
from tests.support import load_scaled, wait_until
from tests.support_brain import proposal
from tests.test_brain_tools import ContextSessionTransport
from tests.test_submit_spec import _git, _spec


UUID_FINDING = 'Native receipt serialization raises TypeError: Object of type UUID is not JSON serializable.'
GUARD_FINDING = 'The native pipeline proof mocks the authorization guards instead of proving the real rejection path.'


class BrainSemanticRecoveryNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='native-semantic-recovery-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'agentos').mkdir()
        (self.repo / 'agentos/service.py').write_text('# Disposable candidate fixture\n')
        (self.repo / 'agentos/mission.py').write_text('# Disposable protected validator fixture\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'Fixture candidate')
        self.head = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.head)
        blobs = BlobStore(self.root / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        host = self.identities.host(self.scope.workspace, 'disposable semantic recovery host')
        self.provider = ContextSessionTransport(engine_id='brain-fixture')
        self.planner = ScriptedOracleTransport([])
        self.service = MissionService(self.graph, state_root=self.root / 'state',
            oracle_transports={'brain-fixture':self.provider, 'claude':self.planner, 'codex':self.planner},
            engines={'claude':object(), 'codex':object()},
            persistence=PostgresServicePersistence(self.graph, host=host, notification_channels=[], blobs=blobs))
        self.addCleanup(self.service.notifier.close)
        self.jobs = Jobs().bind(self.service)
        self.addCleanup(self.jobs.close)
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        self.view = self.spec('Repair native receipt handling')
        self.mission = self.graph.require(self.view['mission_id'])
        self.brain.nudge('Complete the existing repair Mission ' + self.mission.id
            + '\n## Budget\nderived_ideas 6\n## Derivation paths\nagentos/service.py')
        grant = self.brain.conversational_intent('/delegate-maintenance ' + self.mission.id)
        self.grant_id = grant['decision_id']
        self.service.answer_decision(decision_id=self.grant_id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        self.failed_candidate()

    def body(self, goal):
        return _spec(goal=goal, outcome='Native receipt recovery preserves authority checks',
            included_scope=['Repair the native receipt boundary'], excluded_scope=['No new authority'],
            success_criteria=['Native receipt metadata can be serialized', 'Real guards reject unauthorized recovery'],
            writable_paths=['agentos/service.py', 'agentos/mission.py'])

    def spec(self, goal):
        return self.service.submit_spec(spec=self.body(goal), repo_root=str(self.repo),
                                        execution_engine='claude', review_engine='codex')

    def failed_candidate(self):
        with mock.patch.object(self.service, '_run_effects'):
            self.service.approve(mission_id=self.mission.id, digest=self.view['mission_digest'],
                base_commit=self.head, approver=str(self.scope.principal))
        run_id = self.mission.id + '-run'
        run_dir = self.root / 'state' / 'runs' / run_id
        run_dir.mkdir(parents=True)
        (run_dir / 'outcome.json').write_text(json.dumps({'status':'succeeded', 'exit_code':0, 'reasons':[]}))
        self.run = self.graph.put_node('Run', {'engine':'claude', 'run_dir':str(run_dir),
            'allocation':{'run_id':run_id, 'repository_root':str(self.repo), 'base_commit':self.head,
                'branch_name':'fixture/retained', 'worktree_path':str(self.repo), 'created_at':utc_now()}},
            {'creator':'fixture', 'mission':self.mission.id}, node_id=run_id)
        self.graph.put_edge(self.mission.id, self.run.id, 'executed_as')
        evidence = self.graph.put_node('Evidence', {'head_commit':self.head, 'base_commit':self.head,
            'manifest_digest':'sha256:' + 'a'*64, 'verification':{'passed':True}}, {'creator':'fixture'})
        self.graph.put_edge(self.run.id, evidence.id, 'produced')
        self.review = self.graph.put_node('Review', {
            'approve':False, 'head_commit':self.head, 'base_commit':self.head,
            'effective_mission_digest':self.view['mission_digest'], 'manifest_digest':'sha256:' + 'a'*64,
            'reviewer_engine':'codex', 'blockers':['criterion:1','criterion:2'], 'notes':'Two substantive defects remain.',
            'analysis':UUID_FINDING + '\n' + GUARD_FINDING,
            'findings':[UUID_FINDING, GUARD_FINDING],
            'drift_reasons':[]}, {'creator':'fixture-reviewer'})
        self.graph.put_edge(self.run.id, self.review.id, 'reviewed_by')
        self.advance(self.mission.id, ('RUNNING','launch'), ('VERIFYING','verify_begin'),
            ('REVIEWING','review_begin'), ('FAILED','overseer_blocked','Binding review rejected criterion:1 and criterion:2'),
            run_id=self.run.id)

    def selected_reply(self, conversation_id=None):
        message = ('REVISED: correct UUID serialization in the native receipt and replace mocked authorization '
                   'guards in the proof with the actual rejection path. Preserve the retained candidate '
                   + self.head + ' and the current writable paths and runtime authority.')
        return {**proposal('reply', {'conversation_id':conversation_id or self.view['conversation_id'],
                                    'message':message}), 'bind_mission':self.mission.id}

    def no_operational_jobs(self):
        self.assertEqual(self.jobs.snapshot(), [], 'A generic replan ran before model choice')
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.service._mission_row(self.mission.id)['state'], 'FAILED')
        self.assertFalse(self.graph.events_matching(kind='operator_brain.effect_claimed'),
                         'A read-only report consumed the operational action claim')

    def test_rejected_review_reaches_model_and_report_only_starts_no_job(self):
        self.provider.responses.append(proposal('report_only', {'message':'The UUID serializer and native guard proof need correction.'}))
        result = self.brain.step()
        self.assertEqual(result['status'], 'reported', result)
        self.assertEqual(len(self.provider.calls), 1, 'Diagnosis bypassed the Brain provider')
        self.assertIn(UUID_FINDING, self.provider.calls[0]['prompt'])
        self.assertIn(GUARD_FINDING, self.provider.calls[0]['prompt'])
        context = next(json.loads(line) for line in self.provider.calls[0]['prompt'].splitlines()
                       if line.startswith('{') and '"state_digest"' in line and '"state"' in line)
        diagnosis = next(row for row in context['state']['recovery_diagnoses'] if row['mission_id'] == self.mission.id)
        evidence = diagnosis['evidence']
        self.assertEqual(evidence['review_id'], self.review.id)
        self.assertEqual(evidence['review_digest'], self.review.digest)
        self.assertEqual(evidence['run_id'], self.run.id)
        for key in ('head_commit', 'base_commit', 'effective_mission_digest', 'manifest_digest'):
            self.assertEqual(evidence[key], self.review.payload[key], key)
        self.assertIsNone(diagnosis['proposed_action'])
        self.no_operational_jobs()
        self.assertFalse(self.brain._pending_authorizations())

    def inspect_review(self):
        self.provider.responses.extend([
            {'action':'sense', 'target':{'sense':'node_detail', 'args':{'node_id':self.review.id}}},
            proposal('report_only', {'message':'I inspected the retained review before choosing a correction.'})])
        return self.brain.step()

    def test_model_can_inspect_exact_review_then_report_without_replanning(self):
        result = self.inspect_review()
        recorded = self.graph.get(str(result.get('event_id') or ''))
        self.assertEqual(result['status'], 'reported', {'result':result,
            'recorded':dict(recorded.payload) if recorded else None,
            'provider_calls':[{'thread_id':call.get('thread_id'),
                'full_state':'"state_digest"' in call['prompt']} for call in self.provider.calls]})
        self.assertEqual(len(self.provider.calls), 2)
        self.assertIn('"state_digest"', self.provider.calls[0]['prompt'])
        self.assertNotIn('"state_digest"', self.provider.calls[1]['prompt'])
        self.assertEqual(self.provider.calls[1]['thread_id'], 'brain-thread')
        self.assertIn(self.review.id, self.provider.calls[-1]['prompt'])
        self.assertIn(UUID_FINDING, self.provider.calls[-1]['prompt'])
        self.no_operational_jobs()

    def test_model_review_inspection_reconstructs_full_context_after_session_loss(self):
        self.provider.failures.add(1)
        result = self.inspect_review()
        self.assertEqual(result['status'], 'reported', result)
        self.assertEqual(len(self.provider.calls), 3)
        self.assertNotIn('"state_digest"', self.provider.calls[1]['prompt'])
        rebuilt = self.provider.calls[2]
        self.assertIsNone(rebuilt.get('thread_id'))
        self.assertIn('"state_digest"', rebuilt['prompt'])
        self.assertIn(self.review.id, rebuilt['prompt'])
        self.assertIn(UUID_FINDING, rebuilt['prompt'])
        self.no_operational_jobs()

    def test_model_selected_specific_reply_starts_real_scoped_native_job_without_another_ask(self):
        self.provider.responses.append(proposal('report_only', {'message':'I inspected the defects and will choose a focused correction next.'}))
        first = self.brain.step()
        self.assertEqual(first['status'], 'reported', first)
        self.no_operational_jobs()
        chosen = self.selected_reply()
        self.provider.responses.append(chosen)
        self.planner.turns.append({'kind':'proposal', 'text':'Correct the two recorded review defects',
                                   'mission':self.body('Correct UUID serialization and prove real guards')})
        self.assertEqual(self.jobs.snapshot(), [])
        result = self.brain.step()
        self.assertEqual(result['status'], 'acted', result)
        self.assertEqual(len(self.provider.calls), 2, 'No model selected the corrective content after the report')
        identity = result['result']['job_id']
        self.assertFalse(self.brain._pending_authorizations())
        self.assertTrue(wait_until(lambda: self.jobs.get(identity)['status'] in {'done','error'}, timeout=30))
        job = self.jobs.get(identity)
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['kind'], 'reply')
        self.assertEqual(job['request']['message'], chosen['target']['message'])
        self.assertEqual(job['request']['conversation_id'], self.view['conversation_id'])
        self.assertEqual(job['request']['actor'], str(self.scope.principal))
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(job['result']['state'], 'SPEC_READY')
        successor = self.graph.require(job['result']['mission_id'])
        self.assertEqual(successor.payload['writable_paths'], self.mission.payload['writable_paths'])
        self.assertIn(self.mission.id, {node.id for _, node in self.graph.neighbors(successor.id, edge_type='supersedes')})
        action = self.graph.require(result['event_id'])
        self.assertEqual(action.payload['goal_delegation']['decision_id'], self.grant_id)

    def test_owner_invalid_reply_corrects_into_native_successor_under_existing_grant(self):
        chosen = self.selected_reply()
        chosen.pop('bind_mission')  # Conversation proposals have no board-only binding marker.
        invalid = {**chosen, 'target': {**chosen['target'], 'message': ''}}
        self.provider.responses.extend([invalid, chosen])
        turn = self.brain.conversational_intent('Correct the retained work', mode='follow_up')
        first = self.brain.run_progress_turn()
        self.assertEqual(first['status'], 'correctable', first)
        self.no_operational_jobs()
        self.assertEqual(self.brain._pending_conversation().id, turn['turn_id'])
        self.planner.turns.append({'kind':'proposal', 'text':'Correct the retained defects',
                                  'mission':self.body('Correct native receipt handling')})
        result = self.brain.run_progress_turn()
        self.assertEqual(result['status'], 'acted', result)
        identity = result['result']['job_id']
        self.assertTrue(wait_until(lambda: self.jobs.get(identity)['status'] in {'done','error'}, timeout=30))
        job = self.jobs.get(identity)
        self.assertEqual(job['status'], 'done', job)
        successor = self.graph.require(job['result']['mission_id'])
        self.assertEqual(successor.payload['writable_paths'], self.mission.payload['writable_paths'])
        self.assertEqual(successor.payload['limits'], self.mission.payload['limits'])
        self.assertIn(self.mission.id, {n.id for _, n in self.graph.neighbors(successor.id, edge_type='supersedes')})
        self.assertEqual(len(self.jobs.snapshot()), 1)
        self.assertFalse(self.brain._pending_authorizations())

    def test_revocation_between_invalid_owner_reply_and_correction_still_blocks(self):
        chosen = self.selected_reply()
        chosen.pop('bind_mission')  # Conversation proposals have no board-only binding marker.
        invalid = {**chosen, 'target': {**chosen['target'], 'message': ''}}
        self.provider.responses.extend([invalid, chosen])
        self.brain.conversational_intent('Correct the retained work', mode='follow_up')
        self.assertEqual(self.brain.step()['status'], 'correctable')
        self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        result = self.brain.step()
        self.assertEqual(result['status'], 'awaiting_human', result)
        self.assertTrue(self.brain._pending_authorizations())
        self.no_operational_jobs()

    def test_foreign_conversation_choice_cannot_start_a_job(self):
        foreign = self.spec('An unrelated project task')
        self.provider.responses.append(self.selected_reply(foreign['conversation_id']))
        result = self.brain.step()
        self.assertEqual(result['status'], 'correctable', result)
        self.assertEqual(len(self.provider.calls), 1)
        self.no_operational_jobs()

    def test_revoked_maintenance_grant_cannot_authorize_model_correction(self):
        self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        self.provider.responses.append(self.selected_reply())
        result = self.brain.step()
        self.assertEqual(result['status'], 'denied', result)
        self.assertEqual(len(self.provider.calls), 1)
        self.no_operational_jobs()

    def legacy_claim(self, action):
        state, digest = self.brain.sense()
        row = next(item for item in state['missions'] if item['mission_id'] == self.mission.id)
        return self.service.claim_operator_brain_action(mission_id=self.mission.id,
            mission_version=row['version'], world_digest=digest, action=action, actor=self.brain.actor)

    def test_legacy_report_claim_does_not_block_repair_or_allow_duplicate_operational_reply(self):
        legacy = self.legacy_claim('report_only')
        self.assertEqual(legacy['status'], 'claimed')
        self.provider.responses.append(self.selected_reply())
        self.planner.turns.append({'kind':'proposal', 'text':'Correct the actual native defects',
                                  'mission':self.body('Fix native receipt and guard proof')})
        entered, release = Event(), Event()
        run_turn = self.planner.run_turn
        def held_turn(**kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError('Fixture planner was not released')
            return run_turn(**kwargs)
        with mock.patch.object(self.planner, 'run_turn', side_effect=held_turn):
            try:
                result = self.brain.step()
                self.assertEqual(result['status'], 'acted', result)
                self.assertEqual(len(self.provider.calls), 1)
                self.assertTrue(entered.wait(5), 'The real native reply job did not reach its planner')
                event = self.graph.require(result['event_id'])
                repeat = self.service.claim_operator_brain_action(mission_id=self.mission.id,
                    mission_version=event.payload['mission_version'], world_digest=event.payload['world_digest'],
                    action='reply', actor=self.brain.actor, goal_delegation=event.payload['goal_delegation'])
                self.assertEqual(repeat['status'], 'duplicate')
                self.assertNotEqual(repeat['claim_id'], legacy['claim_id'])
                claimed = self.graph.require(repeat['claim_id'])
                self.assertEqual(claimed.payload['action'], 'reply')
                self.assertEqual(len(self.jobs.snapshot()), 1)
                self.assertEqual(self.graph.require(legacy['claim_id']).payload['action'], 'report_only')
            finally:
                release.set()
            identity = result['result']['job_id']
            self.assertTrue(wait_until(lambda: self.jobs.get(identity)['status'] in {'done','error'}, timeout=30))
        self.assertEqual(self.jobs.get(identity)['status'], 'done', self.jobs.get(identity))
        self.assertEqual(len(self.planner.calls), 1)
        self.assertFalse(self.brain._pending_authorizations())

    def assert_prior_operation_refuses_reply(self, action):
        prior = self.legacy_claim(action)
        self.provider.responses.append(self.selected_reply())
        result = self.brain.step()
        self.assertEqual(result['status'], 'correctable', result)
        self.assertEqual(result['code'], 'brain.mission_action_duplicate')
        self.assertEqual(result['result']['claim_id'], prior['claim_id'])
        self.assertEqual(self.jobs.snapshot(), [])
        self.assertEqual(self.planner.calls, [])

    def test_legacy_operational_claim_still_refuses_a_second_operation(self):
        self.assert_prior_operation_refuses_reply('retry_pipeline')

    def test_unknown_legacy_claim_is_not_treated_as_a_report(self):
        self.assert_prior_operation_refuses_reply('unknown_legacy_action')

    @staticmethod
    def observation(prompt):
        start = prompt.index('\n[', prompt.index('OBSERVATIONS')) + 1
        rows, _ = json.JSONDecoder().raw_decode(prompt[start:])
        return rows[-1]['output']

    def test_model_discovers_native_failure_evidence_and_chooses_report_without_effects(self):
        command = ['python3', '-m', 'unittest', 'tests.test_engine_mixer', '-v']
        error = 'test_defaulted_consumers_reach_opus_five_five: claude OAuth credential is not safely readable: Operation not permitted'
        evidence = self.graph.put_node('Evidence', {'passed': False, 'head_commit': self.head,
            'observations': [{'argv': command, 'exit_code': 1, 'stderr_tail': error + '\napi_key=fixture-secret'}]},
            {'creator': 'fixture'})
        self.graph.put_edge(self.run.id, evidence.id, 'produced')
        self.provider.responses.append(proposal('sense', {'sense': 'mission_detail',
                                                          'args': {'mission_id': self.mission.id}}))
        def choose_from_observation(index):
            if index == 1:
                output = self.observation(self.provider.calls[index]['prompt'])
                self.assertIn(self.run.id, output)
                # Only the observed reference selects the next read; the provider
                # is never handed the fixture's hidden evidence ID.
                ref = re.search(r'\{"id": "([^"]+)", "type": "Evidence", "digest": "[^"]+", "passed": false', output)
                self.assertIsNotNone(ref, output)
                self.provider.responses.append(proposal('sense', {'sense': 'node_detail',
                    'args': {'node_id': ref.group(1), 'mission_id': self.mission.id}}))
            elif index == 2:
                detail = json.loads(self.observation(self.provider.calls[index]['prompt']).split('\n', 1)[1])
                actual = detail['payload']['observations'][0]
                self.assertEqual(actual['argv'], command)
                self.assertEqual(actual['exit_code'], 1)
                self.assertIn('test_defaulted_consumers_reach_opus_five_five', actual['stderr_tail'])
                self.assertIn('Operation not permitted', actual['stderr_tail'])
                self.assertNotIn('fixture-secret', actual['stderr_tail'])
                self.provider.responses.append(proposal('report_only', {
                    'message': 'The test reached credential access. I will preserve its boundary while choosing the fixture correction.'}))
        self.provider.on_call = choose_from_observation
        result = self.brain.step()
        self.assertEqual(result['status'], 'reported', result)
        self.assertEqual(len(self.provider.calls), 3)
        self.no_operational_jobs()
        self.assertFalse(self.brain._pending_authorizations())

    def test_native_detail_pages_ignore_sense_events_but_refuse_changed_mission_evidence(self):
        self.review = self.graph.put_node('Review', {**dict(self.review.payload),
            'analysis': 'Complete recorded review context.\n' * 1000}, {'creator': 'fixture-reviewer'})
        self.graph.put_edge(self.run.id, self.review.id, 'reviewed_by')
        senses = self.brain._senses()
        args = {'mission_id': self.mission.id}
        before = self.graph.project_mutation_token()
        first = senses.observe('mission_detail', args).output
        digest = re.search(r'"observation_digest": "([^"]+)"', first).group(1)
        end = int(first.split('next_offset=')[1].split(';')[0])
        continuation = {**args, 'offset': end, 'expected_digest': digest}
        second = senses.observe('mission_detail', continuation).output
        chunks, page = [first.split('\n', 1)[1]], second
        while True:
            chunks.append(page.split('\n', 1)[1])
            following = page.split('next_offset=')[1].split(';')[0]
            if following == 'None':
                break
            page = senses.observe('mission_detail', {**continuation, 'offset': int(following)}).output
        complete = json.loads(''.join(chunks))
        self.assertEqual(complete['detail']['mission']['goal'], self.mission.payload['goal'])
        self.assertNotIn('recorded_nodes', complete)
        self.assertTrue({self.run.id, self.review.id} <= {row['id'] for row in complete['artifact_refs']})
        self.assertEqual(self.graph.project_mutation_token(), before, 'Evidence inspection wrote graph state')
        self.graph.put_node('Event', {'kind': 'operator_brain.sense', 'output_chars': 42}, {'creator': 'fixture'})
        self.assertEqual(senses.observe('mission_detail', continuation).output, second)
        self.graph.put_edge(self.run.id, self.graph.put_node('Evidence', {'passed': False}, {'creator': 'fixture'}).id, 'produced')
        with self.assertRaisesRegex(SenseError, 'sense.mission_observation_stale'):
            senses.observe('mission_detail', continuation)
        with self.assertRaisesRegex(SenseError, 'sense.mission_observation_digest_required'):
            senses.observe('mission_detail', {**args, 'offset': end})
        self.no_operational_jobs()

    def test_native_artifact_reads_require_the_correct_mission_and_repository(self):
        senses = self.brain._senses()
        receipt = self.graph.put_node('Receipt', {'run': self.run.id, 'effect': 'merge', 'result': 'not landed'}, {'creator': 'fixture'})
        admission = self.graph.put_node('Evidence', {'kind': 'execution_admission', 'api_key': 'fixture-secret'}, {'creator': 'fixture'})
        self.graph.put_edge(self.mission.id, admission.id, 'produced')
        for node in (self.run, receipt, admission):
            response = senses.observe('node_detail', {'node_id': node.id, 'mission_id': self.mission.id}).output
            self.assertIn(node.id, response)
            self.assertNotIn('fixture-secret', response)
        for node in (self.run, receipt):
            with self.assertRaisesRegex(SenseError, 'sense.argument_required'):
                senses.observe('node_detail', {'node_id': node.id})
        unrelated = self.spec('Unrelated Mission')
        with self.assertRaisesRegex(SenseError, 'sense.artifact_outside_mission'):
            senses.observe('node_detail', {'node_id': receipt.id, 'mission_id': unrelated['mission_id']})
        foreign = NativeCase.mission(self, 'foreign-mission', payload={'repository': {'root': '/foreign-repository'}})
        with self.assertRaisesRegex(SenseError, 'sense.mission_outside_repository'):
            senses.observe('mission_detail', {'mission_id': foreign.id})
        private = ProjectGraph(self.database, self.scope, self.private)
        hidden = NativeCase.mission(self, 'private-mission', graph=private,
                                   payload={'repository': {'root': str(self.repo)}})
        with self.assertRaisesRegex(SenseError, 'sense.mission_unknown'):
            senses.observe('mission_detail', {'mission_id': hidden.id})
        read = senses.mission_reader
        senses.mission_reader = lambda identity: {**read(identity), 'run_id': 'lost-run'}
        self.assertIn('"current_run": {"id": "lost-run", "status": "missing"}',
                      senses.observe('mission_detail', {'mission_id': self.mission.id}).output)

    def unfinished_failure_inspection(self):
        """The model discovers its ninth read from native evidence, not fixture hints."""
        for index in range(7):
            fact = self.graph.put_node('Evidence', {'fact': f'Recorded diagnostic fact {index}'}, {'creator': 'fixture'})
            self.provider.responses.append(proposal('sense', {'sense': 'node_detail',
                'args': {'node_id': fact.id}}))
        failed = self.graph.put_node('Evidence', {'passed': False,
            'observations': [{'argv': ['python3', '-m', 'unittest', 'tests.test_engine_mixer', '-v'],
                              'exit_code': 1, 'stderr_tail': 'EXACT_DENIAL: Operation not permitted'}]}, {'creator': 'fixture'})
        self.graph.put_edge(self.run.id, failed.id, 'produced')
        self.provider.responses.append(proposal('sense', {'sense': 'mission_detail',
            'args': {'mission_id': self.mission.id}}))
        def choose(index):
            if index == 8:
                text = self.observation(self.provider.calls[index]['prompt'])
                match = re.search(r'\{"id": "([^"]+)", "type": "Evidence", "digest": "[^"]+", "passed": false', text)
                self.assertIsNotNone(match, text)
                self.provider.responses.append(proposal('sense', {'sense': 'node_detail',
                    'args': {'node_id': match.group(1), 'mission_id': self.mission.id}}))
            elif index == 9:
                text = self.observation(self.provider.calls[index]['prompt'])
                self.assertIn('EXACT_DENIAL: Operation not permitted', text)
                self.assertIn('tests.test_engine_mixer', text)
                self.provider.responses.append(self.selected_reply())
        self.provider.on_call = choose
        self.planner.turns.append({'kind': 'proposal', 'text': 'Correct the inspected native failure',
                                  'mission': self.body('Correct the exact recorded failure')})

    def restart_investigator(self):
        self.brain.retire_generation()
        self.brain = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)

    def test_more_than_eight_reads_survive_interruption_and_resident_driver_authorizes_one_job(self):
        from agentos.brain_driver import BrainDriver, prepare_operator_driver
        self.unfinished_failure_inspection()
        record = self.brain._record_continuation
        count = 0
        class StoppedAfterCheckpoint(BaseException):
            pass
        def interrupted(**kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise StoppedAfterCheckpoint()
            return record(**kwargs)
        with mock.patch.object(self.brain, '_record_continuation', side_effect=interrupted):
            with self.assertRaises(StoppedAfterCheckpoint):
                self.brain.run_progress_turn()
        self.assertEqual(self.brain.continuation()['status'], 'pending')
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), 8)
        self.no_operational_jobs()
        self.restart_investigator()
        driver = BrainDriver(self.brain, interval=3600, monitor=False,
            startup_check=lambda: prepare_operator_driver(self.brain, driver))
        finished, release = Event(), Event()
        save = driver._record
        def complete(value):
            save(value)
            if value.get('status') == 'acted':
                finished.set()
                # Hold the real completed turn while its admitted native Job
                # drains. Teardown cannot retire a still-working generation.
                if not release.wait(load_scaled(300)):
                    raise AssertionError('Fixture did not release the completed driver turn')
        with mock.patch.object(driver, '_record', side_effect=complete):
            driver.start()
            try:
                wait_until(finished.is_set, describe='Resident driver did not complete the resumed investigation',
                           evidence=driver.last)
                self.assertEqual(len(self.jobs.snapshot()), 1)
                job_id = self.jobs.snapshot()[0]['job_id']
                wait_until(lambda: self.jobs.get(job_id)['status'] in {'done', 'error'},
                           describe='Admitted correction did not reach a native terminal Job outcome',
                           evidence=lambda: self.jobs.get(job_id))
            finally:
                driver.stop()
                release.set()
                driver.join(timeout=load_scaled(5))
        self.assertFalse(driver.is_alive())
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), 9)
        self.assertEqual(len(self.jobs.snapshot()), 1)
        self.assertEqual(self.jobs.get(job_id)['status'], 'done', self.jobs.get(job_id))
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.effect_claimed')), 1)
        self.assertFalse(self.brain._pending_authorizations())

    def test_resumed_investigation_does_not_bypass_revoked_maintenance(self):
        self.unfinished_failure_inspection()
        self.assertEqual(self.brain.run_progress_turn()['status'], 'investigating')
        self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        self.restart_investigator()
        result = self.brain.run_progress_turn()
        self.assertEqual(result['status'], 'denied', result)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), 9)
        self.no_operational_jobs()

    def test_new_progress_reuses_native_review_context_without_duplicate_novelty(self):
        from agentos.brain_investigation import OBSERVATION
        target = {'sense': 'node_detail', 'args': {'node_id': self.review.id, 'mission_id': self.mission.id}}
        self.provider.responses.extend([proposal('continue_investigation', target), proposal()])
        self.assertEqual(self.brain.run_progress_turn()['status'], 'investigating')
        self.assertEqual(self.brain.run_progress_turn()['status'], 'reported')
        calls = len(self.provider.calls)
        before = len(self.graph.events_matching(kind=OBSERVATION))
        self.provider.responses.extend([proposal('sense', target), proposal()])
        with mock.patch.object(self.brain, 'progress_digest', return_value='another-observed-work-state'):
            self.assertEqual(self.brain.run_progress_turn()['status'], 'reported')
        self.assertIn(UUID_FINDING, self.provider.calls[calls]['prompt'])
        self.assertIn('possibly stale', self.provider.calls[calls]['prompt'])
        self.assertEqual(len(self.graph.events_matching(kind=OBSERVATION)), before)
        self.no_operational_jobs()

    def test_paused_goal_stops_pending_inspection_before_any_read_or_provider_call(self):
        self.unfinished_failure_inspection()
        self.brain.run_progress_turn()
        self.brain.conversational_intent('/pause')
        self.restart_investigator()
        count = len(self.provider.calls)
        self.brain.run_progress_turn()
        self.assertEqual(len(self.provider.calls), count)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), 8)
        self.no_operational_jobs()

    def test_restarted_page_continuation_refuses_lost_snapshot_then_model_requests_page_zero(self):
        self.provider.responses.append(proposal('sense', {'sense': 'mission_detail',
            'args': {'mission_id': self.mission.id}}))
        def choose(index):
            text = self.observation(self.provider.calls[index]['prompt']) if index else ''
            if index == 1:
                digest = re.search(r'"observation_digest": "([^"]+)"', text).group(1)
                offset = int(text.split('next_offset=')[1].split(';')[0])
                self.provider.responses.append(proposal('continue_investigation', {'sense': 'mission_detail',
                    'args': {'mission_id': self.mission.id, 'offset': offset, 'expected_digest': digest}}))
            elif index == 2:
                self.assertIn('sense.mission_observation_unavailable', text)
                self.provider.responses.append(proposal('sense', {'sense': 'mission_detail',
                    'args': {'mission_id': self.mission.id}}))
            elif index == 3:
                self.assertTrue(text.startswith('offset=0;'), text[:200])
                self.provider.responses.append(proposal())
        self.provider.on_call = choose
        self.assertEqual(self.brain.run_progress_turn()['status'], 'investigating')
        self.restart_investigator()
        self.assertEqual(self.brain.run_progress_turn()['status'], 'reported')
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.sense')), 3)
        self.no_operational_jobs()
