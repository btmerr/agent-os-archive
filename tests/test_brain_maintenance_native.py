"""Real native owner identity, immutable grant, claim, and approval boundaries."""

from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agentos import brain_maintenance as maintenance
from agentos.ids import utc_now
from agentos.runner.deliver import PullRequestObservation, PullRequestOutcome
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase
from tests.test_brain_maintenance import MaintenanceAssertions
from tests.test_submit_spec import _git


class MaintenanceNativeTest(MaintenanceAssertions, NativeCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='native-maintenance-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / 'repository'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Disposable maintenance fixture\n')
        _git(self.repo, 'add', 'README.md')
        _git(self.repo, 'commit', '-m', 'Fixture')
        host = self.identities.host(self.scope.workspace, 'disposable maintenance host')
        blobs = BlobStore(root / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        self.service = MissionService(self.graph, state_root=root / 'state', engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(self.graph, host=host, notification_channels=[], blobs=blobs))
        self.addCleanup(self.service.notifier.close)
        self.owner = str(self.scope.principal)
        self.prepare()

    def delivered(self, *, reviewed=True):
        from agentos.runner.deliver import PullRequestRecord
        mission = self.graph.require(self.core['mission_id'])
        self.identities.bind_checkout(self.scope.workspace, self.service.registry.host,
                                      str(self.repo), self.project)
        # Set the already-created disposable catalog identity, never a live project.
        self.admin.execute('UPDATE agentos.projects SET provider=%s,provider_repository_id=%s '
            'WHERE workspace_id=%s AND id=%s', ('github', '123', self.scope.workspace, self.project))
        card = self.grant()
        with mock.patch.object(self.service, '_run_effects'):
            self.service.approve(mission_id=mission.id, digest=self.core['mission_digest'],
                base_commit=self.core['mission']['repository']['base_commit'], approver='operator-brain',
                goal_delegation=self.bind(card))
        run_id = mission.id + '-run'
        allocation = {'run_id':run_id, 'repository_root':str(self.repo),
            'base_commit':self.core['mission']['repository']['base_commit'], 'branch_name':'fixture/repair',
            'worktree_path':str(self.repo), 'created_at':utc_now()}
        run = self.graph.put_node('Run', {'engine':'claude', 'allocation':allocation},
                                  {'creator':'fixture', 'mission':mission.id}, node_id=run_id)
        self.graph.put_edge(mission.id, run.id, 'executed_as')
        record = PullRequestRecord(number=1, url='https://github.com/fixture/repo/pull/1',
            repository='fixture/repo', base_branch='main', head_branch='fixture/repair',
            head_commit='b'*40, is_draft=True)
        pr = self.graph.put_node('PullRequest', {key:getattr(record,key) for key in
            ('number','url','repository','head_branch','head_commit')}, {'creator':'fixture'})
        self.graph.put_edge(run.id, pr.id, 'delivered_as')
        if reviewed:
            review = self.graph.put_node('Review', {'approve':True, 'head_commit':record.head_commit,
                'reviewer_engine':'codex'}, {'creator':'fixture'})
            self.graph.put_edge(run.id, review.id, 'reviewed_by')
        self.advance(mission.id, ('RUNNING','launch'), ('VERIFYING','verify_begin'),
                     ('REVIEWING','review_begin'), ('DRAFT_READY','delivered'), run_id=run.id)
        return card, record

    def landing_fixture(self, *, reviewed=True):
        # Catalog/PR slugs are part of real native delivery binding. The fixture
        # repository has a normal origin; no fetch or provider call is performed.
        _git(self.repo, 'remote', 'add', 'origin', 'https://github.com/fixture/repo.git')
        # Recreate the fixture specs after observing their canonical repository.
        self.core = self.spec(self.core['mission']['writable_paths'], 'core recovery')
        self.kimi = self.spec(self.kimi['mission']['writable_paths'], 'Kimi settings repair')
        self.brain.nudge('Complete Mission ' + self.core['mission_id'] + ' and Mission ' + self.kimi['mission_id'])
        return self.delivered(reviewed=reviewed)

    def test_completed_corrective_reply_retains_grant_without_cancelling_delivered_parent(self):
        self._completed_corrective_reply(action_first=True)

    def test_fast_reply_published_before_action_retains_exact_maintenance_ancestry(self):
        self._completed_corrective_reply(action_first=False)

    def _completed_corrective_reply(self, *, action_first):
        from copy import deepcopy
        from threading import Event
        from agentos import brain_autopilot
        from agentos.oracle.jobs import Jobs
        from tests.factories import ScriptedOracleTransport
        from tests.support import wait_until
        from tests.support_brain import proposal
        card, _ = self.landing_fixture()
        prior = self.core['mission_id']
        unrelated = self.graph.put_node('Conversation', {'messages':[]}, {'creator':'fixture'})
        payload = {key: deepcopy(value) for key, value in self.core['mission'].items() if key in {
            'goal', 'outcome', 'why', 'included_scope', 'excluded_scope', 'success_criteria',
            'writable_paths', 'verification_commands', 'limits', 'network', 'delivery'}}
        payload.update(size_judgment='small', planning_effort='low', reviewer_tier='standard', executor='claude')
        ready = Event()
        class Provider(ScriptedOracleTransport):
            def run_turn(inner, **kwargs):
                if not ready.wait(15):
                    raise AssertionError('The fixture did not finish recording reply admission')
                return super().run_turn(**kwargs)
        self.service.transports['codex'] = Provider([{'kind':'proposal', 'text':'Preserve the bounded repair', 'mission':payload}])
        jobs = Jobs().bind(self.service)
        self.addCleanup(jobs.close)
        self.addCleanup(ready.set)
        self.brain.jobs = jobs
        target = {'conversation_id':self.core['conversation_id'], 'message':'Correct only the retained repair proof; preserve all bounds.'}
        item = proposal('reply', target)
        _, trust = self.observe_trust(item)
        self.assertEqual(trust['authorization_mode'], 'goal_delegated')
        goal = self.brain._active_intent_node()
        source = self.brain._event('operator_brain.decision', {'standing_intent_id':goal.id,
            'repo_root':str(self.repo), 'action':'reply', 'target':target})
        reply = brain_autopilot.reply_effect
        def ordered_reply(*args):
            result = reply(*args)
            if not action_first:
                ready.set()
                self.assertTrue(wait_until(lambda: jobs.get(result['job_id'])['status'] in {'done','error'}, timeout=60))
            return result
        with mock.patch.object(MissionService, '_planning_execution_engines', return_value={'claude','codex'}), \
                mock.patch.object(brain_autopilot, 'reply_effect', side_effect=ordered_reply):
            result = self.brain._execute(item, source=source.id, trust_provenance=trust)
            identity = result['result']['job_id']
            ready.set()
            self.assertTrue(wait_until(lambda: jobs.get(identity)['status'] in {'done','error'}, timeout=60))
        job = jobs.get(identity)
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(job['result']['state'], 'SPEC_READY', job['result'])
        successor = self.graph.require(job['result']['mission_id'])
        self.assertEqual(self.service._mission_row(prior)['state'], 'DRAFT_READY')
        supersedes = self.graph.neighbors(successor.id, edge_type='supersedes')
        self.assertEqual(len(supersedes), 1)
        self.assertEqual(supersedes[0][1].id, prior)
        event = self.graph.require(result['event_id'])
        from agentos.storage.node_reads import publication_positions
        positions = publication_positions(self.graph, [event.id, successor.id])
        self.assertEqual(positions[event.id] < positions[successor.id], action_first)
        self.assertTrue(maintenance.audit(self.graph, event))
        token = self.graph.mutation_token()
        self.assertEqual(maintenance._covered(self.graph, card, successor), prior)
        self.assertEqual(maintenance.reply_result_mission_id(self.graph, event), successor.id)
        self.assertEqual(self.graph.mutation_token(), token, 'Discovering ancestry must not modify history')
        self.assertEqual(self.service._mission_row(prior)['state'], 'DRAFT_READY')
        from dataclasses import replace
        changed = replace(event, payload={**event.payload, 'target':{**target, 'message':'A different reply'}})
        self.assertIsNone(maintenance.reply_result_mission_id(self.graph, changed))
        self.assertIsNone(maintenance.reply_result_mission_id(self.graph,
            replace(event, payload={**event.payload, 'result':'malformed'})))
        expanded = replace(successor, payload={**successor.payload,
            'writable_paths': [*successor.payload['writable_paths'], 'outside.py']})
        with self.assertRaisesRegex(maintenance.delegation.DelegationError, 'paths_exceed_grant'):
            maintenance._covered(self.graph, card, expanded)
        forged = self.graph.put_node('Mission', dict(successor.payload),
            {'creator':'oracle', 'planning_job':identity})
        with self.assertRaisesRegex(maintenance.delegation.DelegationError, 'mission_out_of_scope'):
            maintenance._covered(self.graph, card, forged)
        private = ProjectGraph(self.database, self.scope, self.private, blobs=self.graph.blobs)
        foreign = private.put_node('Mission', dict(successor.payload),
            {'creator':'oracle', 'planning_job':identity})
        self.assertEqual(maintenance._ancestors(private, foreign), {foreign.id})
        if not action_first:
            # A Conversation created before admission cannot be attached to
            # the authorized lineage afterward to manufacture reply authority.
            from agentos.graph import content_digest
            from agentos.brain_maintenance_lineage import _admitted_before_publication
            self.graph.put_edge(unrelated.id, self.core['conversation_id'], 'supersedes')
            late_target = {**target, 'conversation_id':unrelated.id}
            late_link_binding = {**event.payload['goal_delegation'],
                'conversation_id':unrelated.id, 'target_digest':content_digest(late_target)}
            late_link_action = self.graph.put_node('Event', {**event.payload,
                'target':late_target, 'goal_delegation':late_link_binding}, {'creator':'operator-brain'})
            self.assertTrue(maintenance.audit(self.graph, late_link_action))
            self.assertEqual(maintenance._published_reply_mission_id(self.graph, late_link_action), successor.id)
            self.assertFalse(_admitted_before_publication(self.graph, identity, successor,
                self.graph.require(prior), late_link_action, late_link_binding))
            # A later valid grant cannot authorize a Job that was already
            # admitted, even if the ordinary historical action audit passes.
            from agentos.brain_maintenance_lineage import _admitted_before_publication
            late = self.brain.conversational_intent('/delegate-maintenance ' + prior)
            self.service.answer_decision(decision_id=late['decision_id'], choice='authorize',
                approver=self.owner, channel='browser')
            late_card = self.graph.require(late['decision_id'])
            parent = self.graph.require(prior)
            late_binding = maintenance.binding(self.service, late_card, parent, 'reply', {},
                world_digest='observed-later', target=target)
            forged_action = self.graph.put_node('Event', {**event.payload, 'goal_delegation':late_binding},
                                               {'creator':'operator-brain'})
            self.assertTrue(maintenance.audit(self.graph, forged_action))
            self.assertFalse(_admitted_before_publication(self.graph, identity,
                successor, parent, forged_action, late_binding))
            self.assertFalse(_admitted_before_publication(self.graph, identity,
                successor, parent, forged_action, {**late_binding, 'goal_id':{}}))
        self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        with self.assertRaisesRegex(maintenance.delegation.DelegationError, 'grant_invalid'):
            self.bind(card, job['result'])

    def release(self, *, changed=None, reviewed=True, prospective=False):
        card, record = self.landing_fixture(reviewed=reviewed)
        calls = []
        binding = self.bind(card, action='land')
        before = binding['mission_version']
        identity = {'provider':'github','provider_repository_id':'123','repository':'fixture/repo'}
        def gate(*args, **kwargs):
            calls.append('gate')
            self.assertEqual(self.service.operator_mission_version(self.core['mission_id']), before,
                             'Creating a delivery card/claim invalidated its own grant')
            if changed == 'pause':
                self.brain.conversational_intent('/pause')
            elif changed == 'revoke':
                self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            return {'disposition':'green','base':'a'*40,'candidate':record.head_commit,
                    'prospective':'c'*40, 'command':'fixture gate', 'failed_modules':[]}
        def mutate(*args, **kwargs):
            calls.append('provider_mutation')
            return {'merged':True, 'sha':'c'*40}
        def ready(*args):
            calls.append('ready')
            if changed == 'revoke_after_ready':
                self.brain.conversational_intent('/revoke-maintenance ' + card.id)
        remote = SimpleNamespace(
            observe_repository_identity=lambda record:identity,
            resolve_merge_inputs=lambda record:{'base':'a'*40,'candidate':record.head_commit},
            observe_pull_request_completion=lambda record:PullRequestObservation(repository=record.repository,
                number=record.number, reviewed_head=record.head_commit, outcome=PullRequestOutcome.OPEN,
                state='OPEN', head_commit=record.head_commit, closed_at=None, merged_at=None,
                mergeable='MERGEABLE', merge_state_status='CLEAN', merge_commit=None, base_branch='main'),
            prospective_merge_gate=gate, prospective_deploy_gate=gate,
            merge_exact_head_once=mutate, push_gated_main=mutate)
        merge_grant = {'active':True,'granted_by':self.owner,'scope':'fixture','repos':['fixture/repo']} if prospective else None
        from agentos.storage import delivery_attempts
        issue = delivery_attempts.issue
        def issue_then_revoke(*args, **kwargs):
            value = issue(*args, **kwargs)
            if changed == 'revoke_after_issue':
                self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            return value
        with mock.patch.object(self.service, 'remote_factory', return_value=remote), \
                mock.patch.object(self.service, '_gh_ready', side_effect=ready), \
                mock.patch.object(self.service.merge_grants, 'automatic', return_value=merge_grant), \
                mock.patch.object(delivery_attempts, 'issue', side_effect=issue_then_revoke), \
                mock.patch('agentos.storage.delivery_execution.prospective_merge_authority', return_value=prospective):
            try:
                result = self.service.merge_delivered(self.core['mission_id'], delegated_by='operator-brain',
                                                      goal_delegation=binding)
            except Exception as error:
                if reviewed and not changed:
                    raise
                result = {'merged':False,'error':str(error)}
        self.assertEqual(calls.count('provider_mutation'), 0 if changed or not reviewed else 1, (calls,result))
        self.assertEqual(result.get('merged'), not changed and reviewed, result)
        if reviewed and not changed:
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED')
            self.assertTrue(calls.index('gate') < calls.index('provider_mutation'))
        if changed:
            with self.graph.transaction() as tx:
                self.assertEqual(delivery_attempts.latest(tx, self.core['mission_id'])['payload']['phase'], 'aborted')
        return calls, result

    def test_native_reviewed_landing_keeps_scope_binding_through_its_own_effects(self):
        self.release()

    def test_native_prospective_landing_uses_existing_gate_and_single_push(self):
        self.release(prospective=True)

    def test_native_landing_rechecks_pause_after_gate_before_provider(self):
        calls, result = self.release(changed='pause')
        self.assertIn('gate', calls, result)

    def test_native_prospective_landing_rechecks_revocation_after_gate(self):
        calls, result = self.release(changed='revoke', prospective=True)
        self.assertIn('gate', calls, result)

    def test_native_landing_without_binding_review_never_reaches_provider(self):
        calls, _ = self.release(reviewed=False)
        self.assertNotIn('gate', calls)

    def test_native_final_pre_provider_refusal_settles_issued_attempt(self):
        calls, _ = self.release(changed='revoke_after_issue', prospective=True)
        self.assertNotIn('provider_mutation', calls)

    def test_native_pre_ready_refusal_settles_issued_attempt(self):
        calls, _ = self.release(changed='revoke_after_issue')
        self.assertNotIn('ready', calls)

    def test_revocation_after_ready_settles_merge_not_called_and_never_claims_zero_provider_effect(self):
        calls, _ = self.release(changed='revoke_after_ready')
        self.assertEqual(calls.count('ready'), 1)
        self.assertNotIn('provider_mutation', calls)
        from agentos.storage import delivery_attempts
        from agentos.storage.node_reads import select
        self.assertFalse(select(self.graph, 'Receipt', payload={'provider_mutation_invoked':False}, limit=100))
        attempt = self.attempt_history()[-1]
        self.assertEqual((attempt['phase'], attempt['abandoned'], attempt['observation_id']),
                         ('aborted', delivery_attempts.MERGE_NOT_CALLED, None))
        with self.admin.transaction():
            verified = delivery_attempts.verify(self.admin, self.scope.workspace)
        self.assertTrue(verified['equal'], verified)
        self.assertEqual(verified['unsettled'], 0)
        self.assertNotIn('not confirmed', str(self.service._mission_row(self.core['mission_id'])['blocked_reason'] or ''))

    def test_pending_or_clarifying_reply_cannot_inherit_merged_predecessor(self):
        from agentos.oracle.jobs import Jobs
        from tests.factories import ScriptedOracleTransport
        from tests.support import wait_until
        from tests.support_brain import proposal
        self.release()
        self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED')
        target = {'conversation_id':self.core['conversation_id'], 'message':'Inspect the remaining repair question.'}
        _, trust = self.observe_trust(proposal('reply', target))
        jobs = Jobs().bind(self.service)
        self.addCleanup(jobs.close)
        identity = jobs.submit(kind='reply', request={**target, 'actor':self.owner}, launch=False)
        event = SimpleNamespace(payload={'action':'reply', 'target':target,
            'goal_delegation':trust['goal_delegation'], 'result':{'job_id':identity,'status':'queued'}})
        self.assertIsNone(maintenance.reply_result_mission_id(self.graph, event))
        self.service.transports['codex'] = ScriptedOracleTransport([{'kind':'message','text':'Which remaining case matters?'}])
        with mock.patch.object(MissionService, '_planning_execution_engines', return_value={'claude','codex'}):
            jobs.launch(identity)
            self.assertTrue(wait_until(lambda: jobs.get(identity)['status'] in {'done','error'}, timeout=30))
        self.assertEqual(jobs.get(identity)['status'], 'done', jobs.get(identity))
        self.assertEqual(jobs.get(identity)['result']['state'], 'PLANNING')
        self.assertIsNone(maintenance.reply_result_mission_id(self.graph, event))

    @contextmanager
    def landing_retries(self):
        from agentos.oracle.transport import OracleTurn
        from tests.support_brain import proposal
        card, record = self.landing_fixture()
        test = self
        state = {'mode': 'busy', 'base': 'a' * 40, 'calls': [], 'turns': 0}
        class BrainTransport:
            engine_id = 'claude'
            def run_turn(self, **request):
                request['on_launch']()
                context = next(json.loads(line) for line in request['prompt'].splitlines()
                    if line.startswith('{') and '"state_digest"' in line and '"state"' in line)
                state['turns'] += 1
                actions = []
                for row in context['state']['missions']:
                    if row.get('attention_worthy'):
                        chosen = (proposal('reply', {'conversation_id': state.get('conversation_id') or row['conversation_id'],
                            'message': 'Prepare a narrowly corrected successor for the recorded failed native proof; preserve scope.'})
                            if row['mission_id'] == test.core['mission_id'] and state.get('action') == 'reply' else
                            proposal('land', {'mission_id': row['mission_id']}) if row['mission_id'] == test.core['mission_id']
                            else proposal())
                        actions.append({**chosen, 'mission_id': row['mission_id'], 'mission_version': row['version']})
                return OracleTurn('claude', 'fixture-land', json.dumps({'world_digest': context['state_digest'],
                    'mission_actions': actions, 'actions': []}), 1, '')
        self.service.transports['claude'] = BrainTransport()
        def gate(record, **options):
            state['calls'].append('gate')
            state.setdefault('gated', []).append(record.head_commit)
            if state.get('moves'):
                # Main moves while this gate runs.
                state['moves'] -= 1
                state['base'] = str(state['moves']) * 40
                return {'disposition': 'stale_inputs', 'base': options['base'], 'candidate': record.head_commit,
                    'prospective': 'c' * 40, 'exit_code': 0, 'command': 'fixture canonical gate',
                    'failed_modules': [], 'wedged_modules': [], 'live': {'base': state['base'], 'candidate': record.head_commit}}
            return {'disposition': {'busy': 'operational_failure', 'red': state.get('red_disposition', 'canonical_gate_failed')}.get(state['mode'], 'green'),
                'base': state['base'], 'candidate': record.head_commit, 'prospective': 'c' * 40,
                'exit_code': None if state['mode'] == 'busy' else 1 if state['mode'] == 'red' else 0,
                'command': 'fixture canonical gate', 'output': 'fixture deploy lock busy',
                'failed_modules': ['fixture.test_failure'] if state['mode'] == 'red' else [], 'wedged_modules': []}
        def push(record, *_args, **_kwargs):
            state['calls'].append('push')
            state.setdefault('pushed', []).append(record.head_commit)
            if state['mode'] == 'unknown':
                raise TimeoutError('fixture lost provider response')
            return {'merged': True, 'sha': 'c' * 40}
        remote = SimpleNamespace(
            observe_repository_identity=lambda record: {'provider': 'github', 'provider_repository_id': '123', 'repository': 'fixture/repo'},
            resolve_merge_inputs=lambda record: {'base': state['base'], 'candidate': record.head_commit},
            # ``head`` is the head GitHub reports once something re-pointed the PR.
            observe_pull_request_completion=lambda record: PullRequestObservation(repository=record.repository,
                number=record.number, reviewed_head=record.head_commit, outcome=PullRequestOutcome.OPEN,
                state='OPEN', head_commit=state.get('head') or record.head_commit, closed_at=None, merged_at=None,
                mergeable='MERGEABLE', merge_state_status='CLEAN', merge_commit=None, base_branch='main'),
            prospective_deploy_gate=gate, push_gated_main=push)
        grant = {'active': True, 'granted_by': self.owner, 'scope': 'fixture', 'repos': ['fixture/repo']}
        with mock.patch.object(self.service, 'remote_factory', return_value=remote), \
                mock.patch.object(self.service.merge_grants, 'automatic', return_value=grant), \
                mock.patch('agentos.storage.delivery_execution.prospective_merge_authority', return_value=True):
            yield state, card

    def attempt_history(self):
        from agentos.storage import delivery_attempts
        with self.graph.transaction() as tx:
            return delivery_attempts.history(tx, self.core['mission_id'])

    def test_brain_retries_same_base_only_after_recorded_preflight_no_effect(self):
        with self.landing_retries() as (state, _card):
            first = self.brain.step()
            self.assertIn('delivery_attempt_recorded', str(first), first)
            history = self.attempt_history()
            old_attempt = history[-1]['attempt_id']
            self.assertEqual(history[-1]['phase'], 'aborted')
            self.assertNotIn('issued', [item['phase'] for item in history])
            self.assertEqual(state['calls'], ['gate'])
            state['mode'] = 'green'
            result = self.brain.step()
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED', result)
            self.assertEqual(state['calls'], ['gate', 'gate', 'push'])
            self.assertEqual(state['turns'], 2)
            self.assertNotEqual(self.attempt_history()[-1]['attempt_id'], old_attempt)
            self.assertEqual(len({row['attempt_id'] for row in self.attempt_history()}), 2)

    def test_main_moving_during_the_gate_regates_the_newest_main_once(self):
        with self.landing_retries() as (state, _card):
            state['mode'], state['moves'] = 'green', 1
            result = self.brain.step()
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED', result)
            self.assertEqual(state['calls'], ['gate', 'gate', 'push'])
            self.assertEqual(len({row['attempt_id'] for row in self.attempt_history()}), 1)

    def test_main_moving_during_both_gates_still_blocks(self):
        with self.landing_retries() as (state, _card):
            state['mode'], state['moves'] = 'green', 2
            self.brain.step()
            self.assertEqual(state['calls'], ['gate', 'gate'])
            self.assertEqual(self.attempt_history()[-1]['phase'], 'aborted')

    def test_legacy_recorded_refusal_does_not_poison_goal_granted_land(self):
        from agentos.storage import delivery_request
        with self.landing_retries() as (state, _card):
            self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            offer = delivery_request.offer
            def original_offer(*args, **kwargs):
                return offer(*args, **{**kwargs, 'retry_preflight': False})
            # Preserve the old controller's recorded no-effect outcome, then
            # restore the repaired path. No authority check is bypassed.
            with mock.patch.object(delivery_request, 'offer', side_effect=original_offer):
                first = self.brain.step()
            self.assertIn('delivery_attempt_already_recorded', str(first), first)
            state['mode'], state['base'] = 'green', 'd' * 40
            result = self.brain.step()
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED', result)
            self.assertEqual(state['calls'], ['gate', 'gate', 'push'])

    def assert_no_retry(self, mode):
        with self.landing_retries() as (state, _card):
            state['mode'] = mode
            self.brain.step()
            before = list(state['calls'])
            self.brain.step()
            self.assertEqual(state['calls'], before)
            self.assertEqual(len({row['attempt_id'] for row in self.attempt_history()}), 1)
            self.assertEqual(self.attempt_history()[-1]['phase'], 'aborted' if mode == 'red' else 'issued')

    def test_completed_red_gate_remains_single_use(self):
        self.assert_no_retry('red')

    def test_unknown_provider_effect_remains_single_use(self):
        self.assert_no_retry('unknown')

    def test_automatic_request_does_not_retry_aborted_preflight(self):
        with self.landing_retries() as (state, _card):
            self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            result = self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            self.assertEqual(result['reason'], 'delivery_attempt_already_recorded')
            self.assertEqual(state['calls'], ['gate'])

    def test_revoked_maintenance_cannot_reopen_aborted_preflight(self):
        with self.landing_retries() as (state, card):
            self.brain.step()
            self.brain.conversational_intent('/revoke-maintenance ' + card.id)
            state['mode'] = 'green'
            self.brain.step()
            self.assertEqual(state['calls'], ['gate'])
            self.assertEqual(len({row['attempt_id'] for row in self.attempt_history()}), 1)

    def assert_prior_claim_blocks_land(self, action):
        with self.landing_retries() as (state, _card):
            self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            claim = self.service.claim_operator_brain_action(mission_id=self.core['mission_id'],
                mission_version=self.service.operator_mission_version(self.core['mission_id']),
                world_digest='prior-effect', action=action, actor='operator-brain')
            state['mode'] = 'green'
            self.brain.step()
            self.assertEqual(state['calls'], ['gate'])
            duplicate = self.service.claim_operator_brain_action(mission_id=self.core['mission_id'],
                mission_version=self.service.operator_mission_version(self.core['mission_id']),
                world_digest='prior-effect', action='land', actor='operator-brain')
            self.assertEqual(duplicate['inspection'], {'sense': 'node_detail', 'args': {'node_id': claim['claim_id']}})

    def test_prior_reply_claim_still_blocks_landing(self):
        self.assert_prior_claim_blocks_land('reply')

    def test_prior_approval_claim_still_blocks_landing(self):
        self.assert_prior_claim_blocks_land('approve')

    def test_land_claim_without_recorded_outcome_still_blocks_landing(self):
        self.assert_prior_claim_blocks_land('land')

    def unanswered_retry(self, state):
        # Retain the original automatic episode so redrive would otherwise
        # consider the later unanswered card eligible.
        self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
        self.brain.step()
        state['mode'] = 'green'
        lock = mock.Mock(acquire=mock.Mock(return_value=False))
        with mock.patch.object(self.service, '_repo_merge_lock', return_value=lock):
            result = self.brain.step()
        self.assertIn('merge_busy', str(result), result)
        cards = [node for _, node in self.graph.neighbors(self.core['mission_id'], edge_type='decides', direction='in')
                 if node.type == 'Decision' and node.payload.get('preflight_retry') is not None
                 and not self.graph.neighbors(node.id, edge_type='answers', direction='in')]
        self.assertEqual(len(cards), 1)
        self.assertEqual(self.graph.neighbors(cards[0].id, edge_type='answers', direction='in'), [])
        return cards[0]

    def assert_automatic_cannot_adopt_retry(self, change):
        from agentos.storage import delivery_execution, delivery_request
        from agentos.storage.database import StorageError
        with self.landing_retries() as (state, grant):
            card = self.unanswered_retry(state)
            # Reach the automatic redrive's card check without an unrelated
            # stale blocker short-circuiting this disposable fixture.
            self.service._set_blocked(self.core['mission_id'], None)
            self.brain.conversational_intent('/pause' if change == 'pause' else '/revoke-maintenance ' + grant.id)
            before = self.graph.mutation_token()
            history = self.attempt_history()
            calls = list(state['calls'])
            result = self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            self.assertEqual(result['reason'], 'delivery_explicit_retry_required')
            initial = {'reason': 'observed', 'read_only': True}
            self.assertEqual(delivery_request.redrive(self.service, self.core['mission_id'], card, initial), initial)
            with self.assertRaisesRegex(StorageError, 'delivery_explicit_retry_required'):
                delivery_execution.resume(self.service, card, self.core['mission_id'], approver=self.owner, automatic=True)
            self.assertEqual(self.graph.mutation_token(), before)
            self.assertEqual(self.attempt_history(), history)
            self.assertEqual(state['calls'], calls)
            self.assertEqual(self.graph.neighbors(card.id, edge_type='answers', direction='in'), [])

    def test_paused_goal_retry_card_cannot_be_consumed_automatically(self):
        self.assert_automatic_cannot_adopt_retry('pause')

    def test_revoked_goal_retry_card_cannot_be_consumed_automatically(self):
        self.assert_automatic_cannot_adopt_retry('revoke')

    def test_unanswered_retry_card_waits_for_an_explicit_authorized_land(self):
        with self.landing_retries() as (state, _grant):
            card = self.unanswered_retry(state)
            result = self.brain.step()
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED', result)
            self.assertEqual(state['calls'], ['gate', 'gate', 'gate', 'push'])
            self.assertEqual(len(self.graph.neighbors(card.id, edge_type='answers', direction='in')), 1)
            self.assertEqual(len({row['attempt_id'] for row in self.attempt_history()}), 3)

    def busy_then_red(self, state):
        self.brain.step()
        state['mode'] = 'red'
        self.brain.step()
        self.assertEqual(state['calls'], ['gate', 'gate'])
        claims = [node for node in self.graph.events_matching(kind='operator_brain.effect_claimed')
                  if node.payload.get('mission_id') == self.core['mission_id']]
        claims.sort(key=lambda node: node.id)
        self.assertEqual(len(claims), 2)
        return claims

    def assert_historical_correction(self, disposition):
        from agentos.oracle.jobs import Jobs
        from tests.factories import ScriptedOracleTransport
        from tests.support import wait_until
        from tests.test_submit_spec import _spec
        from agentos.storage.delivery_request import non_effect_land_claim
        with self.landing_retries() as (state, _grant):
            state['red_disposition'] = disposition
            claims = self.busy_then_red(state)
            with self.graph.transaction() as tx:
                self.assertTrue(non_effect_land_claim(self.graph, tx, claims[0]))
                self.assertFalse(non_effect_land_claim(self.graph, tx, claims[1]))
                self.assertTrue(all(non_effect_land_claim(self.graph, tx, claim, correction=True) for claim in claims))
            # The completed red still refuses another land, with no new gate.
            refused = self.brain.step()
            self.assertNotEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED', refused)
            self.assertEqual(state['calls'], ['gate', 'gate'])
            planner = ScriptedOracleTransport([{'kind': 'proposal', 'text': 'Correct the failing native proof',
                'mission': _spec(goal='Correct retained native proof', writable_paths=self.core['mission']['writable_paths'],
                                 limits=self.core['mission']['limits'])}])
            self.service.transports['codex'] = planner
            self.brain.jobs = jobs = Jobs().bind(self.service)
            self.addCleanup(jobs.close)
            state['action'] = 'reply'
            with mock.patch.object(MissionService, '_planning_execution_engines', return_value={'claude', 'codex'}):
                result = self.brain.step()
                snapshot = jobs.snapshot()
                self.assertEqual(len(snapshot), 1, result)
                identity = snapshot[0]['job_id']
                self.assertTrue(wait_until(lambda: jobs.get(identity)['status'] in {'done', 'error'}, timeout=30))
            job = jobs.get(identity)
            self.assertEqual(job['status'], 'done', job)
            self.assertEqual(job['result']['state'], 'SPEC_READY')
            self.assertNotEqual(job['result']['mission_id'], self.core['mission_id'])
            self.assertEqual(job['request']['actor'], str(self.scope.principal))
            self.assertEqual(len(planner.calls), 1)
            self.assertEqual(state['calls'], ['gate', 'gate'])
            self.assertTrue(all(self.graph.require(claim.id).digest == claim.digest for claim in claims))

    def test_historical_no_effect_claims_allow_distinct_native_planning_correction(self):
        self.assert_historical_correction('canonical_gate_failed')

    def test_ordinary_completed_gate_failure_allows_only_planning_correction(self):
        self.assert_historical_correction('verification_failed')

    def test_foreign_conversation_is_not_a_settled_land_correction(self):
        with self.landing_retries() as (state, _grant):
            self.busy_then_red(state)
            state.update(action='reply', conversation_id=self.kimi['conversation_id'])
            result = self.brain.step()
            self.assertEqual(result['status'], 'correctable', result)
            self.assertEqual(state['calls'], ['gate', 'gate'])

    def assert_unproven_land_does_not_release_correction(self, mode):
        from agentos.storage.delivery_request import non_effect_land_claim
        with self.landing_retries() as (state, _grant):
            original = self.brain._event
            def record(kind, payload, source=None):
                if kind == 'operator_brain.action' and payload.get('action') == 'land' and payload.get('status') == 'success':
                    if mode == 'missing':
                        raise RuntimeError('Fixture stopped before recording the landing outcome')
                    payload = {**payload, 'goal_delegation': {**payload['goal_delegation'], 'answer_id': 'mismatched-answer'}}
                return original(kind, payload, source)
            with mock.patch.object(self.brain, '_event', side_effect=record):
                self.brain.step()
            claim = next(node for node in self.graph.events_matching(kind='operator_brain.effect_claimed')
                         if node.payload.get('mission_id') == self.core['mission_id'])
            with self.graph.transaction() as tx:
                self.assertFalse(non_effect_land_claim(self.graph, tx, claim, correction=True))
            state['action'] = 'reply'
            self.brain.step()
            self.assertEqual(state['calls'], ['gate'])
            self.assertEqual(len([node for node in self.graph.events_matching(kind='operator_brain.effect_claimed')
                                  if node.payload.get('mission_id') == self.core['mission_id']]), 1)

    def test_missing_landing_outcome_keeps_correction_fenced(self):
        self.assert_unproven_land_does_not_release_correction('missing')

    def test_mismatched_landing_outcome_keeps_correction_fenced(self):
        self.assert_unproven_land_does_not_release_correction('mismatch')

    def test_issued_unknown_landing_keeps_correction_fenced(self):
        with self.landing_retries() as (state, _grant):
            state['mode'] = 'unknown'
            self.brain.step()
            self.assertEqual(self.attempt_history()[-1]['phase'], 'issued')
            state['action'] = 'reply'
            self.brain.step()
            self.assertEqual(state['calls'], ['gate', 'push'])

    RECONCILED = 'e' * 40

    def resolution(self, *, target=None, **overrides):
        """A merge_reconciliation Receipt shaped like the baselines conflict resolution's."""
        run = self.graph.require(self.core['mission_id'] + '-run')
        pr = self.graph.neighbors(run.id, edge_type='delivered_as')[0][1]
        payload = {'effect': 'merge_reconciliation', 'run': run.id, 'url': pr.payload['url'],
            'delivered_head': pr.payload['head_commit'], 'delegated_by': self.owner, 'main_merge': 'clean',
            'conflicts': ['tools/slopcheck_baselines.json'], 'reconciled_head': self.RECONCILED,
            'base': 'a' * 40, 'push': 'ok', 'provenance': 'baselines_conflict_resolution',
            'prospective_merge_gate': {'disposition': 'green', 'prospective': self.RECONCILED}, **overrides}
        receipt = self.graph.put_node('Receipt', payload, {'creator': 'agentos'})
        self.graph.put_edge(receipt.id, (target or pr).id, 'receipt_of')
        return run, pr, receipt

    def test_baselines_conflict_resolution_lands_the_pushed_head_on_automatic_redrive(self):
        from agentos import protected_acceptance
        from agentos.storage import delivery_attempts, delivery_request
        from agentos.storage.database import StorageError
        from agentos.storage.delivery_recovery_cards import latest
        reviewed_head = 'b' * 40
        with self.landing_retries() as (state, _card):
            state['mode'], state['head'] = 'green', self.RECONCILED
            # Before the resolution is recorded, the re-pointed PR refuses
            # and leaves the automatic episode's card unanswered.
            with self.assertRaisesRegex(StorageError, 'delivery_observation_binding_mismatch'):
                self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            self.assertEqual(state['calls'], [])
            run, pr, _resolution = self.resolution()
            with self.graph.transaction() as tx:
                card = latest(tx, f'{run.id}:{reviewed_head}')
            verified = []
            verifier = protected_acceptance.composition_verifier
            def record_verifier(*args, **kwargs):
                verified.append(kwargs['reviewed_head'])
                return verifier(*args, **kwargs)
            with mock.patch.object(protected_acceptance, 'composition_verifier', side_effect=record_verifier):
                result = delivery_request.redrive(self.service, self.core['mission_id'], card, {})
                self.assertEqual(result['reason'], 'delivery_automatic_redrive', result)
                self.assertTrue(delivery_request.settle_redrives(timeout=120))
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED')
            self.assertEqual(state['calls'], ['gate', 'push'])
            self.assertEqual((state['gated'], state['pushed']), ([self.RECONCILED], [self.RECONCILED]))
            self.assertEqual(verified, [reviewed_head])
            merge = self.service._receipt_for(run.id, 'merge')
            self.assertEqual((merge.payload['head_commit'], merge.payload['sha']), (reviewed_head, 'c' * 40))
            self.assertEqual(merge.payload['composition_gate']['candidate'], self.RECONCILED)
            history = self.attempt_history()
            self.assertEqual({(row['reviewed_head'], row['reconciled_head']) for row in history},
                             {(reviewed_head, self.RECONCILED)})
            self.assertEqual([row['phase'] for row in history][-2:], ['issued', 'merged'])
            with self.admin.transaction():
                checked = delivery_attempts.verify(self.admin, self.scope.workspace)
            self.assertTrue(checked['equal'], checked)
            # The fence still binds the merge receipt to the reviewed head.
            pushed = self.graph.put_node('Receipt', {'effect': 'merge', 'run': run.id, 'sha': 'c' * 40,
                'url': pr.payload['url'], 'head_commit': self.RECONCILED}, {'creator': 'agentos'})
            self.graph.put_edge(pushed.id, pr.id, 'receipt_of')
            with self.assertRaisesRegex(StorageError, 'delivery_receipt_binding_mismatch'):
                delivery_attempts.reconcile(self.graph, self.core['mission_id'], pushed)

    def test_reviewed_head_landing_records_no_reconciled_head(self):
        with self.landing_retries() as (state, _card):
            state['mode'] = 'green'
            self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'MERGED')
            self.assertEqual(state['pushed'], ['b' * 40])
            self.assertEqual({(row['reviewed_head'], row['reconciled_head']) for row in self.attempt_history()},
                             {('b' * 40, None)})

    def assert_head_change_refused(self, *, other_pull=False, **resolution):
        from agentos.storage.database import StorageError
        with self.landing_retries() as (state, _card):
            state['mode'], state['head'] = 'green', self.RECONCILED
            target = self.graph.put_node('PullRequest', {'number': 2, 'url': 'https://github.com/fixture/repo/pull/2',
                'repository': 'fixture/repo', 'head_branch': 'fixture/other', 'head_commit': 'b' * 40},
                {'creator': 'fixture'}) if other_pull else None
            if resolution or other_pull:
                self.resolution(target=target, **resolution)
            with self.assertRaisesRegex(StorageError, 'delivery_observation_binding_mismatch'):
                self.service.merge_delivered(self.core['mission_id'], automatic=True, delegated_by=self.owner)
            self.assertEqual(state['calls'], [])
            self.assertEqual(self.service._mission_row(self.core['mission_id'])['state'], 'DRAFT_READY')
            self.assertEqual(self.attempt_history(), [])

    def test_head_change_without_resolution_receipt_is_refused(self):
        self.assert_head_change_refused()

    def test_resolution_receipt_for_another_run_is_refused(self):
        self.assert_head_change_refused(run=self.core['mission_id'] + '-other-run')

    def test_resolution_receipt_for_another_pull_request_is_refused(self):
        self.assert_head_change_refused(other_pull=True)

    def test_resolution_receipt_for_another_delivered_head_is_refused(self):
        self.assert_head_change_refused(delivered_head='d' * 40)

    def test_structure_ratchet_reconciliation_is_refused(self):
        self.assert_head_change_refused(provenance='structure_ratchet_merge_reconciliation')

    def test_failed_resolution_push_is_refused(self):
        self.assert_head_change_refused(push='failed')
