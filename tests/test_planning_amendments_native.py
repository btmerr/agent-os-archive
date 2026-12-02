"""Release coverage for the amendment rehearsal, on disposable PostgreSQL."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentos import brain_delegation, planning_amendments, spec_gate
from agentos import policy as policy_mod
from agentos.errors import ServiceError
from agentos.oracle.planner import Planner
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase
from tests.test_planning_amendments import (
    after_prepare, gate_agent_os_readiness, include_origin_config, isolate_policy_store, move_origin_main,
    process_probe, write_transactions)
from tests.test_submit_spec import _git, _spec
from tools.postgres_planning_amendments_proof import exercise


class PlanningAmendmentsNativeTest(NativeCase):
    def test_native_amendments_keep_identity_atomicity_and_original_controls(self):
        host = self.identities.host(self.scope.workspace, 'disposable amendment release host')
        with TemporaryDirectory(prefix='amendment-release-') as directory, \
             patch.object(MissionService, 'check_engine_mix', return_value={}), \
             patch.object(MissionService, '_planning_execution_engines', return_value={'claude', 'codex'}):
            result = exercise(self.database, self.scope, self.reader, self.project, host, Path(directory))
        self.assertEqual(len(result), 10, result)
        self.assertTrue(all(value is True for value in result.values()), result)


class PreparedAmendmentNativeTest(NativeCase):
    """The amendment is prepared without the writer lock and rechecked at commit."""

    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix='prepared-amendment-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        blobs = BlobStore(root / 'blobs')
        graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        host = self.identities.host(self.scope.workspace, 'disposable prepared amendment host')
        self.service = MissionService(graph, state_root=root / 'state', oracle_transports={}, engines={},
            persistence=PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs))
        self.addCleanup(self.service.notifier.close)
        for name, value in (('check_engine_mix', {}), ('_planning_execution_engines', {'claude', 'codex'})):
            patcher = patch.object(MissionService, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.planner = Planner(graph, {}, {'claude', 'codex'})
        isolate_policy_store(self, root / 'state')
        self.repo = root / 'repository'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('Fixture only\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'Fixture')
        self.initial = self.service.submit_spec(spec=_spec(model='claude-opus-5-5',
            writable_paths=['docs/design/widget.md'], included_scope=['Document the widget design'],
            success_criteria=['The widget design is documented']), repo_root=str(self.repo),
            execution_engine='claude', review_engine='auto')
        self.request = dict(conversation_id=self.initial['conversation_id'], message='Retain scope and use Codex review.',
            expected_conversation_id=self.initial['conversation_id'],
            amendments={'phase_controls': {'review_engine': 'codex'}})

    def prepare(self):
        return planning_amendments.prepare(self.service, self.planner, actor=str(self.scope.principal), **self.request)

    def test_native_owner_settings_survive_import_and_authenticated_revision(self):
        from agentos.mission import mission_digest
        from agentos.oracle.planner import _evidence_pack
        initial = self.service.submit_spec(spec=_spec(model='claude-opus-5-5',
            execution_effort='low', execution_host='studio',
            delivery={'title': 'Document widget', 'integrate_upstream': False}),
            repo_root=str(self.repo), execution_engine='claude', actor=str(self.scope.principal))
        revised, _observed, violations = self.probed_reply(initial)
        self.assertEqual(violations, [])
        for view in (initial, revised):
            payload = view['mission']
            self.assertEqual((payload['model'], payload['execution_effort'], payload['execution_host']),
                             ('claude-opus-5-5', 'low', 'studio'))
            self.assertIs(payload['delivery']['integrate_upstream'], False)
            self.assertEqual(payload['routing_decision']['selected']['execution_effort'], 'low')
            self.assertEqual(payload['routing_decision']['reasons']['execution_effort'], 'owner-directive')
            self.assertEqual(view['mission_digest'], mission_digest(
                dict(self.service.graph.require(view['mission_id']).payload)))
            summary = _evidence_pack(payload, graph=self.service.graph)['executable_settings']
            self.assertEqual(summary['model'], {'requested': 'claude-opus-5-5',
                'configured': payload['model'], 'provider_reported': 'unknown'})
            self.assertEqual(summary['requested_host'], 'studio')
            self.assertEqual(summary['execution_effort'], payload['execution_effort'])
            self.assertIs(summary['delivery']['integrate_upstream'], False)

    def test_unsupported_owner_effort_is_rejected_before_native_publication(self):
        from agentos.oracle.planner import OracleError
        before = self.service.graph.mutation_token()
        with self.assertRaises(OracleError) as refused:
            self.service.submit_spec(spec=_spec(execution_effort='high'), repo_root=str(self.repo),
                                     execution_engine='grok', actor=str(self.scope.principal))
        self.assertEqual(refused.exception.code, 'routing.execution_effort_not_honored')
        self.assertEqual(refused.exception.detail['field'], 'execution_effort')
        self.assertEqual(self.service.graph.mutation_token(), before)

    def assert_refused_without_writes(self, prepared, code):
        token = self.service.graph.mutation_token()
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(refused.exception.code, code)
        self.assertEqual(self.service.graph.mutation_token(), token)

    def test_approval_answered_during_preparation_refuses_and_writes_nothing(self):
        prepared = self.prepare()
        self.service.approve(mission_id=self.initial['mission_id'], digest=self.initial['mission_digest'],
            base_commit=self.initial['mission']['repository']['base_commit'])
        approved = self.service._mission_row(self.initial['mission_id'])['state']
        self.assertNotIn(approved, planning_amendments.PRE_APPROVAL_STATES)
        self.assert_refused_without_writes(prepared, 'planning.amendment_mission_active')
        self.assertEqual(self.service._mission_row(self.initial['mission_id'])['state'], approved)
        self.assertEqual(self.service.graph.head_of(self.initial['conversation_id']).id, self.initial['conversation_id'])

    def test_head_change_during_preparation_refuses_and_writes_nothing(self):
        prepared = self.prepare()
        concurrent = self.service.reply(actor=str(self.scope.principal), **self.request)
        self.assertEqual(concurrent['state'], 'SPEC_READY')
        self.assert_refused_without_writes(prepared, 'planning.amendment_stale')
        self.assertEqual(self.service.graph.head_of(self.initial['conversation_id']).id, concurrent['conversation_id'])
        self.assertEqual(self.service._mission_row(concurrent['mission_id'])['state'], 'SPEC_READY')
        self.assertEqual(self.service._mission_row(self.initial['mission_id'])['state'], 'CANCELLED')

    def gate_agent_os_readiness(self, *, manifest=False):
        gate_agent_os_readiness(self.repo, manifest=manifest)

    def probed_reply(self, initial, *, fast=True, **extra):
        """Reply with the amendment while no process may start inside a transaction.

        ``fast`` selects the workflow mode: production runs the fast path for
        unguarded paths and the guarded path, which also builds the
        Decision's preflight, for workflow.guarded_paths.
        """
        observed, evaluate = [], spec_gate.evaluate

        def gate(*args, **kwargs):
            observed.append(self.database.transaction_active)
            return evaluate(*args, **kwargs)
        in_write, counter = write_transactions()
        violations, run_probe, popen_probe = process_probe(in_write)
        with patch('agentos.policy.fast_path_enabled', return_value=fast), patch.object(spec_gate, 'evaluate', gate), \
             counter, run_probe, popen_probe:
            revised = self.service.reply(actor=str(self.scope.principal), **{**self.request,
                'conversation_id': initial['conversation_id'], 'expected_conversation_id': initial['conversation_id'],
                **extra})
        return revised, observed, violations

    def test_cold_identity_cache_with_included_config_resolves_before_the_lock(self):
        self.gate_agent_os_readiness()
        include_origin_config(self.repo, 'https://github.com/btmerr/agent-os-v1.git')
        initial = self.service.submit_spec(spec=_spec(model='claude-opus-5-5'), repo_root=str(self.repo),
            execution_engine='claude', review_engine='auto')
        self.service._repository_identity_cache.clear()
        revised, _observed, violations = self.probed_reply(initial)
        self.assertEqual((revised['state'], violations), ('SPEC_READY', []))
        self.assertEqual(list(self.service._repository_identity_cache.values()), ['github.com/btmerr/agent-os-v1'])

    def assert_full_amendment_runs_no_process(self, *, fast):
        initial = self.service.submit_spec(spec=_spec(model='claude-opus-5-5'), repo_root=str(self.repo),
            execution_engine='claude', review_engine='auto')
        self.assertEqual(initial['mission']['repository']['slug'], 'btmerr/agent-os-v1')
        revised, observed, violations = self.probed_reply(initial, fast=fast)
        self.assertEqual(revised['state'], 'SPEC_READY', revised)
        self.assertEqual(observed, [False], 'the readiness gate must run once, outside any transaction')
        self.assertEqual(violations, [])
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'CANCELLED')
        self.assertEqual(self.service._mission_row(revised['mission_id'])['state'], 'SPEC_READY')
        return revised

    def test_full_amendment_runs_no_process_inside_a_transaction(self):
        self.gate_agent_os_readiness()
        self.assert_full_amendment_runs_no_process(fast=True)

    def test_full_amendment_runs_no_process_inside_a_transaction_in_guarded_mode(self):
        self.gate_agent_os_readiness()
        revised = self.assert_full_amendment_runs_no_process(fast=False)
        decision = self.service.graph.require(revised['decision_id'])
        self.assertIsInstance(decision.payload['verification_preflight'], list)

    def eligible_policy_store(self):
        """The store is pinned in setUp; the policy starts off there."""

    def enable_automatic_approval(self):
        policy_mod.set_value(brain_delegation.AUTO_APPROVAL_POLICY_KEY, True, 'test', graph=self.service.graph)

    def eligible_proposal(self):
        pending = self.service.submit_spec(spec=_spec(model='claude-opus-5-5', writable_paths=['src/widget.md'],
            verification_commands=[['python3', '-m', 'unittest', 'tests.test_alpha', '-v'], ['git', 'diff', '--check']]),
            repo_root=str(self.repo), execution_engine='claude', review_engine='auto')
        self.assertEqual(pending['state'], 'SPEC_READY', pending)
        return pending

    def approvals(self, decision_id):
        return [node.payload['approver'] for _, node in self.service.graph.neighbors(
            decision_id, edge_type='answers', direction='in') if node.payload.get('choice') == 'approve']

    def assert_eligible_amendment_approves(self, *, fast):
        # The policy is enabled only after the first proposal so that
        # proposal stays SPEC_READY and the amendment is what gets approved.
        self.gate_agent_os_readiness(manifest=True)
        self.eligible_policy_store()
        pending = self.eligible_proposal()
        self.enable_automatic_approval()
        revised, observed, violations = self.probed_reply(pending, fast=fast)
        self.assertEqual(revised['state'], 'APPROVED', revised)
        self.assertEqual(observed, [False])
        self.assertEqual(violations, [])
        self.assertEqual(self.approvals(revised['decision_id']), [brain_delegation.AUTO_APPROVAL_ACTOR])
        self.assertEqual(self.service._mission_row(pending['mission_id'])['state'], 'CANCELLED')

    def test_eligible_automatic_approval_runs_no_process_inside_a_transaction(self):
        self.assert_eligible_amendment_approves(fast=True)

    def test_eligible_automatic_approval_runs_no_process_inside_a_transaction_in_guarded_mode(self):
        self.assert_eligible_amendment_approves(fast=False)

    def test_preparation_error_refuses_before_the_lock_in_guarded_mode(self):
        self.gate_agent_os_readiness()
        initial = self.service.submit_spec(spec=_spec(model='claude-opus-5-5'), repo_root=str(self.repo),
            execution_engine='claude', review_engine='auto')
        token = self.service.graph.mutation_token()
        in_write, counter = write_transactions()
        violations, run_probe, popen_probe = process_probe(in_write)
        with patch('agentos.policy.fast_path_enabled', return_value=False), counter, run_probe, popen_probe, \
             patch.object(brain_delegation, 'preflight_verification', side_effect=RuntimeError('Fixture preflight failure')):
            with self.assertRaises(ServiceError) as refused:
                self.service.reply(actor=str(self.scope.principal), **{**self.request,
                    'conversation_id': initial['conversation_id'], 'expected_conversation_id': initial['conversation_id']})
        self.assertEqual(refused.exception.code, 'planning.amendment_preflight_failed')
        self.assertEqual((violations, self.service.graph.mutation_token()), ([], token))

    def test_replay_adoption_rechecks_the_prepared_evidence_before_approving(self):
        """A replayed, eligible amendment approves only when its evidence still holds.

        Each scenario changes one input after the replay's preparation and
        before its adoption: nothing (approves), the gate manifest, a test
        source, origin/main. The changed ones stay SPEC_READY with the owner
        card and no automatic Answer, and no process runs under the lock.
        """
        self.gate_agent_os_readiness(manifest=True)
        self.eligible_policy_store()
        replays = []
        for index in range(5):
            pending = self.eligible_proposal()
            first = self.service.reply(actor=str(self.scope.principal), planning_job_id=f'replay-{index}',
                **{**self.request, 'conversation_id': pending['conversation_id'],
                   'expected_conversation_id': pending['conversation_id']})
            self.assertEqual(first['state'], 'SPEC_READY', first)
            replays.append((pending, first))
        self.enable_automatic_approval()
        manifest = self.repo / 'tests' / 'gate_manifest.json'
        link, target = self.repo / 'tests' / 'test_alpha.py', self.repo / 'tests' / 'alpha_a.py'
        kept, source = manifest.read_text(), target.read_text()

        def retarget(name):
            link.unlink()
            link.symlink_to(name)
        scenarios = (
            ('unchanged', lambda: None, lambda: None),
            ('manifest', lambda: manifest.write_text(json.dumps({'canonical_lanes': [], 'hermetic_modules': []})),
             lambda: manifest.write_text(kept)),
            ('test source', lambda: target.write_text(source + 'CHANGED = True\n'), lambda: target.write_text(source)),
            ('symlink retarget', lambda: retarget('alpha_b.py'), lambda: retarget('alpha_a.py')),
            ('origin/main', lambda: move_origin_main(self.repo, 'after-replay'), lambda: None),
        )
        for index, (name, change, restore) in enumerate(scenarios):
            pending, first = replays[index]
            with self.subTest(name):
                with after_prepare(change), patch('agentos.attention.Notifier.notify') as notify:
                    replayed, observed, violations = self.probed_reply(pending, planning_job_id=f'replay-{index}')
                restore()
                self.assertEqual(replayed['mission_id'], first['mission_id'])
                self.assertEqual((observed, violations), ([], []))
                state = self.service._mission_row(first['mission_id'])['state']
                if name == 'unchanged':
                    self.assertEqual((state, self.approvals(first['decision_id'])),
                                     ('APPROVED', [brain_delegation.AUTO_APPROVAL_ACTOR]))
                    notify.assert_not_called()
                else:
                    self.assertEqual((state, self.approvals(first['decision_id'])), ('SPEC_READY', []))
                    self.assertEqual([call.args[0].id for call in notify.call_args_list], [first['decision_id']])
