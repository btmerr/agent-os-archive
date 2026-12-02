"""Recorded planning controls change atomically without another provider turn."""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
import re
import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pathlib import Path

from agentos import brain_autopilot, brain_delegation, brain_trust, mcp, planning_amendments, spec_gate
from agentos import policy as policy_mod
from agentos.brain import OperatorBrain
from agentos.errors import ServiceError
from agentos.mission import mission_digest, validate_mission_payload
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleError
from agentos.planning_amendments import validate_request
from tests.factories import NativeGraphCase
from tests.test_submit_spec import _git, _spec, set_up_submit_spec

NODE_KINDS = ('Conversation', 'Mission', 'Decision', 'Event')


def isolate_policy_store(test, state_root):
    """Point the process-default policy store at the test's own root, not the host's."""
    env = patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(state_root)})
    env.start()
    test.addCleanup(env.stop)
    policy_mod.reset_store()
    test.addCleanup(policy_mod.reset_store)


def write_transactions():
    """A process-wide count of open native write transactions, and the patch that keeps it.

    Every ``ProjectGraph.transaction`` on any thread is counted, so a probe
    sees a process started by the repository-identity thread while another
    thread holds the lock. Returns ``(in_write_transaction, patch)``.
    """
    from agentos.storage.project_graph import ProjectGraph
    depth, guard, original = [0], threading.Lock(), ProjectGraph.transaction

    @contextmanager
    def counted(graph):
        with guard:
            depth[0] += 1
        try:
            with original(graph) as store:
                yield store
        finally:
            with guard:
                depth[0] -= 1
    return (lambda: depth[0] > 0), patch.object(ProjectGraph, 'transaction', counted)


def include_origin_config(repo, url, *, chain=('included.gitconfig',)):
    """Keep the origin URL only at the end of a chain of included git config files.

    Identity resolution then cannot read it directly and falls back to git.
    ``chain`` names the files under ``.git``; each includes the next and
    the last holds the origin. Calling again rewrites the same chain.
    """
    config = repo / '.git' / 'config'
    original = config.read_text()
    text = re.sub(r'\[remote "origin"\]\n(?:[ \t].*\n)*', '', original)
    for name, following in zip(chain, (*chain[1:], None)):
        (repo / '.git' / name).write_text(
            f'[include]\n\tpath = {following}\n' if following else
            f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
    if '[include]' not in text:
        text += f'[include]\n\tpath = {chain[0]}\n'
    if text != original:
        # Only a changed main config is rewritten: its stat is the service
        # cache's key, and a rewrite would move it without any real change.
        config.write_text(text)
    assert _git(repo, 'remote', 'get-url', 'origin') == url


def gate_agent_os_readiness(repo, *, manifest=False):
    """The readiness gate, with its git observation, runs only for the Agent OS slug.

    With ``manifest`` the repository also registers ``test_alpha`` as a
    hermetic lane, which is what automatic approval's checks require.
    """
    if manifest:
        # tests/test_alpha.py is a symlink, so a retarget can be tested.
        registry = repo / 'tests' / 'gate_manifest.json'
        registry.parent.mkdir()
        registry.write_text(json.dumps({'canonical_lanes': [['test_alpha']], 'hermetic_modules': ['test_alpha']}))
        (repo / 'tests' / 'alpha_a.py').write_text('import unittest\n')
        (repo / 'tests' / 'alpha_b.py').write_text('import unittest\n\nSOURCE = "b"\n')
        (repo / 'tests' / 'test_alpha.py').symlink_to('alpha_a.py')
        _git(repo, 'add', 'tests')
        _git(repo, 'commit', '-m', 'Gate manifest and test source')
    _git(repo, 'remote', 'add', 'origin', 'https://github.com/btmerr/agent-os-v1.git')
    _git(repo, 'update-ref', 'refs/remotes/origin/main', _git(repo, 'rev-parse', 'HEAD'))


def move_origin_main(repo, name):
    """Commit a new docs file and point origin/main at it; returns the commit."""
    (repo / 'docs').mkdir(exist_ok=True)
    (repo / 'docs' / f'{name}.md').write_text(f'Main moved: {name}\n')
    _git(repo, 'add', f'docs/{name}.md')
    _git(repo, 'commit', '-m', f'Move main: {name}')
    moved = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'update-ref', 'refs/remotes/origin/main', moved)
    return moved


def after_prepare(change):
    """A patch for planning_amendments.prepare that applies ``change`` once prepared."""
    prepare = planning_amendments.prepare

    def change_after_prepare(*args, **kwargs):
        result = prepare(*args, **kwargs)
        change()
        return result
    return patch.object(planning_amendments, 'prepare', side_effect=change_after_prepare)


def process_probe(in_transaction):
    """Record, and fail, any process started from any thread while ``in_transaction()``.

    ``in_transaction`` must answer for the whole process when it should
    cover other threads (see ``write_transactions``); a thread-local answer
    covers the calling thread only. Recorded as well as raised: the
    adoption path swallows evaluation errors, so a raise alone could pass
    unseen. Returns the record and the two patches to enter.
    """
    violations, run, popen = [], subprocess.run, subprocess.Popen

    def refuse(argv):
        if in_transaction():
            violations.append([threading.current_thread().name, list(argv)])
            raise AssertionError(f'process started inside a transaction: {argv}')

    def probed_run(*args, **kwargs):
        refuse(args[0] if args else kwargs.get('args'))
        return run(*args, **kwargs)

    class ProbedPopen(popen):
        def __init__(inner, *args, **kwargs):
            refuse(args[0] if args else kwargs.get('args'))
            super().__init__(*args, **kwargs)
    return violations, patch.object(subprocess, 'run', probed_run), patch.object(subprocess, 'Popen', ProbedPopen)


class PlanningAmendmentsTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        set_up_submit_spec(self)
        isolate_policy_store(self, Path(self.tmp.name) / 'state')

    def initial(self):
        return self.service.submit_spec(spec=_spec(model='claude-opus-5-5',
            writable_paths=['docs/design/widget.md'], included_scope=['Document the widget design'],
            success_criteria=['The widget design is documented']),
            repo_root=str(self.repo), execution_engine='claude', review_engine='auto')

    def amend(self, initial, changes=None, **kwargs):
        return self.service.reply(conversation_id=initial['conversation_id'], message='Keep this scope and use Codex review.',
            amendments=changes or {'phase_controls': {'review_engine': 'codex'}},
            expected_conversation_id=initial['conversation_id'], **kwargs)

    def prepare(self, initial):
        return planning_amendments.prepare(self.service, self.planner, conversation_id=initial['conversation_id'],
            message='Keep this scope and use Codex review.', actor='brian',
            amendments={'phase_controls': {'review_engine': 'codex'}},
            expected_conversation_id=initial['conversation_id'])

    def counts(self):
        return {kind: len(self.graph.nodes_of_type(kind)) for kind in NODE_KINDS}

    def gate_agent_os_readiness(self, *, manifest=False):
        gate_agent_os_readiness(self.repo, manifest=manifest)

    def probed_amend(self, initial, *, fast):
        """Amend while no process may start inside a write transaction, in one workflow mode."""
        violations, run_probe, popen_probe = process_probe(lambda: self.graph._tx_depth > 0)
        with patch('agentos.policy.fast_path_enabled', return_value=fast), run_probe, popen_probe:
            return self.amend(initial), violations

    def test_guarded_mode_amendment_runs_no_process_inside_a_write_transaction(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        revised, violations = self.probed_amend(initial, fast=False)
        self.assertEqual((revised['state'], violations), ('SPEC_READY', []))
        decision = self.graph.require(revised['decision_id'])
        self.assertIsInstance(decision.payload['verification_preflight'], list)

    def registered_initial(self):
        """A proposal whose verification names the registered test_alpha lane."""
        return self.service.submit_spec(spec=_spec(model='claude-opus-5-5', writable_paths=['src/widget.md', 'docs/widget.md'],
            verification_commands=[['python3', '-m', 'unittest', 'tests.test_alpha', '-v'], ['git', 'diff', '--check']]),
            repo_root=str(self.repo), execution_engine='claude', review_engine='auto')

    def assert_input_change_refuses(self, prepared, changed_path):
        before = self.counts()
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual((refused.exception.code, refused.exception.detail['reason']),
                         ('planning.amendment_stale', 'verification_inputs_changed'))
        self.assertEqual(refused.exception.detail['changed'], [str(changed_path)])
        self.assertEqual(self.counts(), before)

    def test_changed_verification_input_refuses_then_prepares_again(self):
        self.gate_agent_os_readiness(manifest=True)
        initial = self.registered_initial()
        prepared = self.prepare(initial)
        root = Path(prepared['revised']['repository']['root'])
        inputs = prepared['approval_observations']['inputs']
        manifest, source = root / 'tests' / 'gate_manifest.json', root / 'tests' / 'test_alpha.py'
        self.assertEqual(set(inputs) & {str(manifest), str(source), str(root / 'src' / 'widget.md')},
                         {str(manifest), str(source), str(root / 'src' / 'widget.md')})
        self.assertIn(str(root / '.git' / 'index'), inputs)
        self.assertEqual(inputs[str(source)], {'target': str(root / 'tests' / 'alpha_a.py'),
                                               'identity': brain_delegation.input_identity(str(source))})
        self.assertEqual(inputs[str(root / 'src' / 'widget.md')]['identity'], 'missing')
        self.assertTrue(brain_delegation.input_identity(str(root / 'tests')).startswith('dir:'))
        original = manifest.read_text()
        manifest.write_text(json.dumps({'canonical_lanes': [['test_beta']], 'hermetic_modules': ['test_beta']}))
        self.assert_input_change_refuses(prepared, manifest)
        # Through reply: one change during preparation is prepared again.
        prepared_count = []

        def restore_once():
            prepared_count.append(1)
            if len(prepared_count) == 1:
                manifest.write_text(original)
        with after_prepare(restore_once):
            revised = self.amend(initial)
        self.assertEqual((revised['state'], len(prepared_count)), ('SPEC_READY', 2))

    def test_changed_git_config_during_preparation_refuses_then_prepares_again(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        prepared = self.prepare(initial)
        captured = prepared['repository_identity']
        config = Path(captured['root']) / '.git' / 'config'
        self.assertEqual(captured['identity'], 'github.com/btmerr/agent-os-v1')
        self.assertIn(str(config), captured['inputs'])
        self.assertNotIn(str(Path(captured['root']) / '.git'), captured['inputs'])
        with config.open('a') as stream:
            stream.write('# touched during preparation\n')
        self.assert_identity_change_refuses(prepared, [str(config), 'repository_identity_version'])
        prepared_count = []

        def touch_once():
            prepared_count.append(1)
            if len(prepared_count) == 1:
                with config.open('a') as stream:
                    stream.write('# touched again\n')
        with after_prepare(touch_once):
            revised = self.amend(initial)
        self.assertEqual((revised['state'], len(prepared_count)), ('SPEC_READY', 2))

    def test_identity_is_resolved_fresh_past_a_stale_service_cache(self):
        self.gate_agent_os_readiness()
        include_origin_config(self.repo, 'https://github.com/btmerr/agent-os-v1.git')
        initial = self.initial()
        root = initial['mission']['repository']['root']
        self.assertEqual(self.service._canonical_repository_identity({'root': root}), 'github.com/btmerr/agent-os-v1')
        # Only the included file changes: the service cache, keyed by the
        # main config's stat, keeps answering with the old identity.
        include_origin_config(self.repo, 'https://github.com/btmerr/elsewhere.git')
        self.assertEqual(self.service._canonical_repository_identity({'root': root}), 'github.com/btmerr/agent-os-v1')
        captured = brain_delegation.captured_repository_identity(root, alias_map_path=self.service._repository_alias_map_path)
        self.assertEqual(captured['identity'], 'github.com/btmerr/elsewhere')
        self.assertEqual(self.prepare(initial)['repository_identity']['identity'], 'github.com/btmerr/elsewhere')

    def test_changed_nested_include_leaf_refuses_publication(self):
        self.gate_agent_os_readiness()
        include_origin_config(self.repo, 'https://github.com/btmerr/agent-os-v1.git',
                              chain=('outer.gitconfig', 'leaf.gitconfig'))
        initial = self.initial()
        prepared = self.prepare(initial)
        captured = prepared['repository_identity']
        root = Path(captured['root'])
        outer, leaf = root / '.git' / 'outer.gitconfig', root / '.git' / 'leaf.gitconfig'
        self.assertEqual(captured['identity'], 'github.com/btmerr/agent-os-v1')
        self.assertTrue({str(outer), str(leaf)} <= set(captured['inputs']))
        include_origin_config(self.repo, 'https://github.com/btmerr/elsewhere.git',
                              chain=('outer.gitconfig', 'leaf.gitconfig'))
        self.assert_identity_change_refuses(prepared, [str(leaf)])

    def assert_identity_change_refuses(self, prepared, changed):
        before = self.counts()
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual((refused.exception.code, refused.exception.detail['reason']),
                         ('planning.amendment_stale', 'repository_identity_moved'))
        self.assertEqual(refused.exception.detail['changed'], changed)
        self.assertEqual(self.counts(), before)

    def test_uncapturable_git_config_refuses_preparation(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        config = self.repo / '.git' / 'config'
        kept = config.read_text()
        cases = (('includeIf', kept + '[includeIf "gitdir:/elsewhere/"]\n\tpath = other.gitconfig\n'),
                 ('cycle', kept + '[include]\n\tpath = config\n'),
                 ('unreadable', kept + '[include]\n\tpath = secret.gitconfig\n'))
        secret = self.repo / '.git' / 'secret.gitconfig'
        secret.write_text('[remote "origin"]\n\turl = https://github.com/btmerr/agent-os-v1.git\n')
        secret.chmod(0)
        self.addCleanup(secret.chmod, 0o644)
        for name, text in cases:
            with self.subTest(name):
                config.write_text(text)
                with self.assertRaises(ServiceError) as refused:
                    self.prepare(initial)
                self.assertEqual(refused.exception.code, 'planning.amendment_repository_unobservable')
        config.write_text(kept)
        self.assertEqual(self.prepare(initial)['repository_identity']['identity'], 'github.com/btmerr/agent-os-v1')

    def test_retargeted_symlink_input_refuses_publication(self):
        self.gate_agent_os_readiness(manifest=True)
        initial = self.registered_initial()
        prepared = self.prepare(initial)
        source = Path(prepared['revised']['repository']['root']) / 'tests' / 'test_alpha.py'
        # The old target keeps its content; only the link moves.
        source.unlink()
        source.symlink_to('alpha_b.py')
        self.assertEqual((self.repo / 'tests' / 'alpha_a.py').read_text(), 'import unittest\n')
        self.assert_input_change_refuses(prepared, source)

    def test_preparation_error_refuses_before_the_lock_in_guarded_mode(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        before = self.counts()
        violations, run_probe, popen_probe = process_probe(lambda: self.graph._tx_depth > 0)
        with patch('agentos.policy.fast_path_enabled', return_value=False), run_probe, popen_probe, \
             patch.object(brain_delegation, 'preflight_verification', side_effect=RuntimeError('Fixture preflight failure')):
            with self.assertRaises(ServiceError) as refused:
                self.amend(initial)
        self.assertEqual(refused.exception.code, 'planning.amendment_preflight_failed')
        self.assertEqual(refused.exception.detail, {'error': 'Fixture preflight failure'})
        self.assertEqual((violations, self.counts()), ([], before))

    def edges(self, node_id, edge_type, direction='out'):
        return {node.id for _, node in self.graph.neighbors(node_id, edge_type=edge_type, direction=direction)}

    def delivered_predecessor(self):
        initial = self.initial()
        mission_id = initial['mission_id']
        with patch.object(self.service, '_run_effects'):
            self.service._command(mission_id, 'APPROVED', trigger='approve')
            for state, trigger in (('RUNNING', 'launch'), ('VERIFYING', 'verify_begin'),
                                   ('REVIEWING', 'review_begin'), ('DRAFT_READY', 'delivered')):
                self.service._observe(mission_id, state, trigger=trigger)
        return initial

    def planner_revision(self, initial):
        from tests.factories import ScriptedOracleTransport
        from tests.test_planning_interview import proposal
        parsed = proposal()
        parsed['mission'].update({field: deepcopy(initial['mission'][field]) for field in _spec()})
        self.service.transports['codex'] = ScriptedOracleTransport([parsed])
        return self.service.reply(conversation_id=initial['conversation_id'],
                                  message='Keep this scope and use Codex review.')

    def test_revision_links_delivered_predecessor_without_cancelling_or_withdrawing(self):
        spec_ready = self.initial()
        spec_revision = self.planner_revision(spec_ready)
        spec_edges = self.graph.neighbors(spec_revision['mission_id'], edge_type='supersedes')
        self.assertEqual(len(spec_edges), 1)
        self.assertEqual(spec_edges[0][1].id, spec_ready['mission_id'])
        self.assertEqual(self.service._mission_row(spec_ready['mission_id'])['state'], 'CANCELLED')

        initial = self.delivered_predecessor()
        decisions = self.edges(initial['mission_id'], 'decides', direction='in')
        self.assertTrue(decisions)
        for decision_id in decisions:
            self.assertFalse(self.edges(decision_id, 'answers', direction='in'))
        revised = self.planner_revision(initial)
        self.assertEqual(revised['state'], 'SPEC_READY')
        supersedes = self.graph.neighbors(revised['mission_id'], edge_type='supersedes')
        self.assertEqual(len(supersedes), 1)
        self.assertEqual(supersedes[0][1].id, initial['mission_id'])
        self.assertEqual(supersedes[0][0].method, spec_edges[0][0].method)
        self.assertEqual(supersedes[0][0].method, 'owner_pivot')
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'DRAFT_READY')
        for decision_id in decisions:
            self.assertFalse(self.edges(decision_id, 'answers', direction='in'))

    def test_revision_does_not_link_or_change_merged_predecessor(self):
        initial = self.delivered_predecessor()
        with patch.object(self.service, '_run_effects'):
            self.service._observe(initial['mission_id'], 'MERGED', trigger='merge_finalized')
        revised = self.planner_revision(initial)
        self.assertEqual(revised['state'], 'SPEC_READY')
        self.assertFalse(self.edges(revised['mission_id'], 'supersedes'))
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'MERGED')

    def test_happy_path_publishes_conversation_mission_and_decision(self):
        initial = self.initial()
        before = self.counts()
        revised = self.amend(initial)
        after = self.counts()
        self.assertEqual({kind: after[kind] - before[kind] for kind in ('Conversation', 'Mission', 'Decision')},
                         {'Conversation': 1, 'Mission': 1, 'Decision': 1})
        self.assertEqual(self.edges(revised['conversation_id'], 'supersedes'), {initial['conversation_id']})
        self.assertEqual(self.edges(revised['conversation_id'], 'proposes'), {revised['mission_id']})
        self.assertEqual(self.edges(revised['decision_id'], 'decides'), {revised['mission_id']})
        self.assertEqual(self.edges(revised['mission_id'], 'supersedes'), {initial['mission_id']})
        self.assertEqual(self.graph.require(revised['mission_id']).payload['planning_amendment']['source_mission_id'],
                         initial['mission_id'])
        self.assertEqual(self.graph.require(revised['decision_id']).payload['mission_digest'], revised['mission_digest'])
        self.assertEqual(self.service._mission_row(revised['mission_id'])['state'], 'SPEC_READY')

    def test_recovered_partial_publication_creates_one_question_and_absorbs_its_decision(self):
        initial = self.initial()
        original = self.graph.require(initial['conversation_id'])
        job_id = 'fixture-partial-publication'
        conversation = self.graph.put_node('Conversation', dict(original.payload),
                                          {'creator': 'fixture', 'planning_job': job_id})
        idea = self.graph.put_node('Idea', {'text': 'Recover exact question'}, {'creator': 'fixture'})
        self.graph.put_edge(conversation.id, idea.id, 'derived_from')
        mission = self.graph.put_node('Mission', dict(initial['mission']),
                                     {'creator': 'fixture', 'planning_job': job_id})
        self.graph.put_edge(conversation.id, mission.id, 'proposes')
        before = self.counts()
        prepared = planning_amendments.prepare(self.service, self.planner,
            conversation_id=conversation.id, expected_conversation_id=conversation.id, message='Recover question',
            actor='brian', amendments={'phase_controls': {'review_engine': 'codex'}}, planning_job_id=job_id)
        view = planning_amendments.publish(self.service, self.planner, prepared)
        self.service._absorb_planner_view(view)
        self.assertEqual(view['mission_id'], mission.id)
        self.assertEqual(self.graph.require(view['decision_id']).payload['mission_digest'], mission.digest)
        self.assertEqual(self.service._mission_row(mission.id)['decision_id'], view['decision_id'])
        recovered = self.planner.completed_job(job_id)
        self.assertEqual(recovered['decision_id'], view['decision_id'])
        after = self.counts()
        self.assertEqual({kind: after[kind] - before[kind] for kind in ('Conversation', 'Mission', 'Decision')},
                         {'Conversation': 0, 'Mission': 0, 'Decision': 1})
        self.assertEqual(self.graph.nodes_of_type('Answer'), [])

    def test_full_amendment_runs_no_process_inside_a_write_transaction(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        observed, evaluate = [], spec_gate.evaluate

        def gate(*args, **kwargs):
            observed.append(self.graph._tx_depth)
            return evaluate(*args, **kwargs)
        violations, run_probe, popen_probe = process_probe(lambda: self.graph._tx_depth > 0)
        # Production runs the fast path; the slow path also rehashes the
        # whole graph inside the lock and is not this change's subject.
        with patch('agentos.policy.fast_path_enabled', return_value=True), \
             patch.object(spec_gate, 'evaluate', gate), run_probe, popen_probe:
            revised = self.amend(initial)
        self.assertEqual(revised['state'], 'SPEC_READY')
        self.assertEqual(observed, [0], 'the readiness gate must run once, outside any transaction')
        self.assertEqual(violations, [])
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'CANCELLED')

    def test_prepared_approval_observations_are_used_only_for_their_mission(self):
        initial = self.initial()
        mission, decision = self.graph.require(initial['mission_id']), self.graph.require(initial['decision_id'])
        prepared = self.service.approval_observations(mission.payload)
        self.assertEqual(prepared['mission_digest'], initial['mission_digest'])
        marked = deepcopy(prepared)
        marked['base-freshness'] = {'passed': False, 'observed': {'status': 'marker'}}
        with patch.object(self.service, 'approval_observations', side_effect=AssertionError('recomputed')):
            evaluation = self.service.automatic_approval_evaluation(mission, decision, observations=marked)
            self.assertEqual(next(check for check in evaluation['checks'] if check['name'] == 'base-freshness')['observed'],
                             {'status': 'marker'})
            with brain_delegation.prepared_approval_observations(marked):
                threaded = self.service.automatic_approval_evaluation(mission, decision)
            self.assertEqual(threaded['checks'], evaluation['checks'])
        stale = {**marked, 'mission_digest': 'another-mission'}
        with patch.object(self.service, 'approval_observations', return_value=prepared) as recomputed:
            evaluation = self.service.automatic_approval_evaluation(mission, decision, observations=stale)
            with brain_delegation.prepared_approval_observations(stale):
                self.service.automatic_approval_evaluation(mission, decision)
            self.service.automatic_approval_evaluation(mission, decision)
        self.assertEqual(recomputed.call_count, 3)
        self.assertEqual(next(check for check in evaluation['checks'] if check['name'] == 'base-freshness')['observed'],
                         prepared['base-freshness']['observed'])

    def test_approval_answered_during_preparation_refuses_and_writes_nothing(self):
        initial = self.initial()
        prepared = self.prepare(initial)
        self.service.approve(mission_id=initial['mission_id'], digest=initial['mission_digest'], base_commit=self.head)
        approved = self.service._mission_row(initial['mission_id'])['state']
        self.assertNotIn(approved, planning_amendments.PRE_APPROVAL_STATES)
        before = self.counts()
        with self.assertRaisesRegex(ServiceError, 'planning.amendment_mission_active'):
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], approved)
        self.assertEqual(self.graph.head_of(initial['conversation_id']).id, initial['conversation_id'])

    def test_head_change_during_preparation_refuses_and_writes_nothing(self):
        initial = self.initial()
        prepared = self.prepare(initial)
        concurrent = self.amend(initial, {'scope': {'limits': {'max_files': 1}}})
        before = self.counts()
        with self.assertRaisesRegex(ServiceError, 'planning.amendment_stale'):
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.graph.head_of(initial['conversation_id']).id, concurrent['conversation_id'])
        self.assertEqual(self.service._mission_row(concurrent['mission_id'])['state'], 'SPEC_READY')

    def test_base_commit_change_during_preparation_refuses_and_writes_nothing(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        prepared = self.prepare(initial)
        self.assertEqual(prepared['observed_base'], self.head)
        (self.repo / 'docs').mkdir()
        (self.repo / 'docs' / 'notes.md').write_text('Main moved while the amendment was prepared\n')
        _git(self.repo, 'add', 'docs/notes.md')
        _git(self.repo, 'commit', '-m', 'Move main')
        moved = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', moved)
        before = self.counts()
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(refused.exception.code, 'planning.amendment_stale')
        self.assertEqual(refused.exception.detail, {'reason': 'base_commit_moved',
            'observed_commit': self.head, 'current_commit': moved})
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.graph.head_of(initial['conversation_id']).id, initial['conversation_id'])
        # The caller prepares again against the moved base and publishes.
        again = self.prepare(initial)
        self.assertEqual(again['observed_base'], moved)
        self.assertEqual(planning_amendments.publish(self.service, self.planner, again)['state'], 'SPEC_READY')

    def test_unreadable_base_ref_during_preparation_refuses_and_writes_nothing(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        prepared = self.prepare(initial)
        loose, packed = prepared['ref_paths']
        os.remove(loose)
        self.assertFalse(os.path.exists(packed))
        before = self.counts()
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(refused.exception.code, 'planning.amendment_stale')
        self.assertEqual(refused.exception.detail, {'reason': 'base_unobservable', 'observed_commit': self.head})
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.graph.head_of(initial['conversation_id']).id, initial['conversation_id'])

    def test_packed_base_ref_is_read_without_a_process_and_publishes(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        prepared = self.prepare(initial)
        _git(self.repo, 'pack-refs', '--all')
        loose, packed = prepared['ref_paths']
        self.assertFalse(os.path.exists(loose))
        self.assertEqual(planning_amendments.recorded_origin_main((loose, packed)), self.head)
        revised = planning_amendments.publish(self.service, self.planner, prepared)
        self.assertEqual(revised['state'], 'SPEC_READY')
        self.assertEqual(self.graph.require(revised['mission_id']).payload['repository']['base_commit'], self.head)

    def test_unreadable_or_undecodable_loose_ref_with_older_packed_value_refuses(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        _git(self.repo, 'pack-refs', '--all')
        prepared = self.prepare(initial)
        loose, packed = prepared['ref_paths']
        self.assertEqual((prepared['observed_base'], os.path.exists(loose)), (self.head, False))
        (self.repo / 'docs').mkdir()
        (self.repo / 'docs' / 'notes.md').write_text('Main moved after the observation\n')
        _git(self.repo, 'add', 'docs/notes.md')
        _git(self.repo, 'commit', '-m', 'Move main')
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        self.addCleanup(os.chmod, loose, 0o644)
        before = self.counts()
        for name, damage in (('unreadable', lambda: os.chmod(loose, 0)),
                             ('undecodable', lambda: (os.chmod(loose, 0o644), Path(loose).write_bytes(b'\xff\xfe\n')))):
            with self.subTest(name):
                damage()
                self.assertEqual(planning_amendments.recorded_origin_main((loose, packed)), '')
                with self.assertRaises(ServiceError) as refused:
                    planning_amendments.publish(self.service, self.planner, prepared)
                self.assertEqual(refused.exception.detail, {'reason': 'base_unobservable', 'observed_commit': self.head})
                self.assertEqual(self.counts(), before)
                self.assertEqual(self.graph.head_of(initial['conversation_id']).id, initial['conversation_id'])

    def test_ref_resolution_failures_are_typed_refusals(self):
        with self.assertRaises(ServiceError) as refused:
            planning_amendments.origin_main_ref_paths(str(self.repo / 'missing'))
        self.assertEqual(refused.exception.code, 'planning.amendment_stale')
        self.assertEqual(refused.exception.detail['reason'], 'base_unobservable')
        for failure in (subprocess.TimeoutExpired(['git'], 10), OSError('git cannot start')):
            with self.subTest(failure=failure), patch.object(planning_amendments.subprocess, 'run', side_effect=failure):
                with self.assertRaises(ServiceError) as refused:
                    planning_amendments.origin_main_ref_paths(str(self.repo))
                self.assertEqual(refused.exception.code, 'planning.amendment_stale')
                self.assertEqual(refused.exception.detail['reason'], 'base_unobservable')
        self.assertEqual(planning_amendments.recorded_origin_main((str(self.repo / 'none'), str(self.repo / 'none'))), '')
        packed = self.repo / 'packed-refs'
        packed.write_bytes(b'\xff\xfe ' + planning_amendments.ORIGIN_MAIN_REF.encode() + b'\n')
        self.assertEqual(planning_amendments.recorded_origin_main((str(self.repo / 'none'), str(packed))), '')

    def test_review_amendment_preserves_scope_model_effort_and_requires_new_digest(self):
        initial = self.initial()
        with patch.object(Planner, '_turn', side_effect=AssertionError('no provider call')):
            revised = self.amend(initial)
        self.assertEqual(revised['state'], 'SPEC_READY')
        mission = revised['mission']
        for field in ('goal', 'outcome', 'included_scope', 'excluded_scope', 'writable_paths',
                      'limits', 'verification_commands', 'success_criteria', 'model', 'execution_effort'):
            self.assertEqual(mission[field], initial['mission'][field], field)
        self.assertEqual(mission['model'], 'claude-opus-5-5')
        self.assertEqual(mission['execution_effort'], 'high')
        self.assertEqual(mission['engine_mix']['review'], 'codex')
        self.assertEqual(mission['engine_mix']['review_mode'], 'explicit')
        self.assertEqual(mission['routing_rationale']['reviewer_independence']['explicit_reviewer'], 'codex')
        self.assertEqual(validate_mission_payload(mission), [])
        self.assertNotEqual(revised['mission_digest'], initial['mission_digest'])
        self.assertEqual(len(self.graph.nodes_of_type('Idea')), 1)
        root = self.service._conversation_root(revised['conversation_id'])
        self.assertEqual(root, initial['conversation_id'])
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'CANCELLED')
        with self.assertRaisesRegex(Exception, 'digest'):
            self.service.approve(mission_id=revised['mission_id'], digest=initial['mission_digest'],
                base_commit=self.head)
        self.assertEqual(self.service._mission_row(revised['mission_id'])['state'], 'SPEC_READY')

    def test_scope_and_partial_limits_are_retained_against_later_model_prose(self):
        initial = self.initial()
        scope = {'writable_paths': ['docs/widget.md', 'docs/notes.md'],
                 'included_scope': ['Document both approved files'], 'excluded_scope': ['No runtime changes'],
                 'limits': {'max_files': 3}}
        revised = self.amend(initial, {'scope': scope, 'phase_controls': {'review_engine': 'codex'}})
        mission = revised['mission']
        self.assertEqual(mission['writable_paths'], scope['writable_paths'])
        self.assertEqual(mission['limits'], {**initial['mission']['limits'], 'max_files': 3})
        self.assertEqual(mission['model'], initial['mission']['model'])
        self.assertEqual(mission['execution_effort'], initial['mission']['execution_effort'])
        head = self.graph.require(revised['conversation_id'])
        untrusted = _spec(writable_paths=['secrets.txt'], included_scope=['different'],
                          excluded_scope=['different'], limits={'max_files': 999})
        canonical = self.planner._canonical_mission(head, {'kind': 'proposal', 'mission': untrusted})
        for field in scope:
            self.assertEqual(canonical[field], mission[field], field)

    def test_stale_amendment_does_not_append_or_call_provider(self):
        initial = self.initial()
        self.amend(initial)
        before = len(self.graph.nodes_of_type('Conversation'))
        with self.assertRaisesRegex(ServiceError, 'planning.amendment_stale'):
            self.amend(initial)
        self.assertEqual(len(self.graph.nodes_of_type('Conversation')), before)

    def test_same_job_replays_publication_without_second_successor(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        first = self.amend(initial, planning_job_id='fixture-amendment')
        before = len(self.graph.nodes_of_type('Mission'))
        violations, run_probe, popen_probe = process_probe(lambda: self.graph._tx_depth > 0)
        with patch('agentos.policy.fast_path_enabled', return_value=True), run_probe, popen_probe:
            second = self.amend(initial, planning_job_id='fixture-amendment')
        self.assertEqual(second['mission_id'], first['mission_id'])
        self.assertEqual(len(self.graph.nodes_of_type('Mission')), before)
        self.assertEqual(violations, [])

    def move_origin_main(self, name):
        return move_origin_main(self.repo, name)

    def test_one_base_move_during_preparation_is_prepared_again_and_publishes(self):
        self.gate_agent_os_readiness()
        initial = self.initial()
        judged, moved, readiness = [], [], Planner.amendment_readiness

        def move_after_readiness(planner, *args, **kwargs):
            verdict = readiness(planner, *args, **kwargs)
            if len(judged) < self.moves:
                moved.append(self.move_origin_main(f'move-{len(moved)}'))
            judged.append(len(moved))
            return verdict
        self.moves = 1
        with patch.object(Planner, 'amendment_readiness', move_after_readiness):
            revised = self.amend(initial)
        self.assertEqual((revised['state'], len(judged)), ('SPEC_READY', 2))
        self.assertEqual(self.service._mission_row(initial['mission_id'])['state'], 'CANCELLED')
        # A move during every preparation stays a refusal: one retry, no more.
        later = self.service.submit_spec(spec=_spec(model='claude-opus-5-5'), repo_root=str(self.repo),
                                         execution_engine='claude', review_engine='auto')
        judged.clear()
        self.moves, before = 9, self.counts()
        with patch.object(Planner, 'amendment_readiness', move_after_readiness):
            with self.assertRaises(ServiceError) as refused:
                self.amend(later)
        self.assertEqual((refused.exception.code, refused.exception.detail['reason'], len(judged)),
                         ('planning.amendment_stale', 'base_commit_moved', 2))
        self.assertEqual(self.counts(), before)

    def test_invalid_review_rolls_back_conversation_and_mission(self):
        initial = self.initial()
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Conversation', 'Mission', 'Decision')}
        with self.assertRaisesRegex(OracleError, 'review_matches_execution'):
            self.amend(initial, {'phase_controls': {'review_engine': 'claude'}})
        self.assertEqual(before, {kind: len(self.graph.nodes_of_type(kind)) for kind in before})

    def test_executor_change_uses_new_provider_model_and_preserves_scope(self):
        initial = self.initial()
        revised = self.amend(initial, {'phase_controls': {'execution_engine': 'codex', 'review_engine': 'claude'}})
        self.assertEqual(revised['mission']['engine'], 'codex')
        self.assertEqual(revised['mission']['model'], 'gpt-6.1-sol')
        self.assertEqual(revised['mission']['writable_paths'], initial['mission']['writable_paths'])

    def test_new_unsupported_default_survives_real_scope_amendment_without_provider(self):
        self.service._planning_execution_engines = lambda _engine: {'kimi', 'claude'}
        with patch.object(Planner, '_turn', side_effect=AssertionError('no provider call')):
            initial = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                               execution_engine='kimi', review_engine='claude')
            revised = self.amend(initial, {'scope': {'limits': {'max_files': 1}}})
        self.assertEqual(revised['state'], 'SPEC_READY')
        for view in (initial, revised):
            self.assertIsNone(view['mission']['execution_effort'])
            self.assertEqual(validate_mission_payload(view['mission']), [])
        self.assertEqual(revised['mission']['routing_decision']['reasons']['execution_effort'], 'mission-class-policy')
        self.assertEqual(self.graph.require(initial['mission_id']).payload, initial['mission'])

    def test_executor_change_cannot_erase_existing_nonnull_effort(self):
        self.service._planning_execution_engines = lambda _engine: {'kimi', 'claude'}
        initial = self.initial()
        before = {kind: len(self.graph.nodes_of_type(kind)) for kind in ('Mission', 'Conversation', 'Answer')}
        with self.assertRaisesRegex(ServiceError, 'planning.execution_effort_not_honored'):
            self.amend(initial, {'phase_controls': {'execution_engine': 'kimi'}})
        self.assertEqual(before, {kind: len(self.graph.nodes_of_type(kind)) for kind in before})

    def test_explicit_controls_cannot_change_credentials_or_authority(self):
        for changes in ({'phase_controls': {'model': 'weak'}},
                        {'scope': {'network': True}}, {'authority_envelope': {}},
                        {'scope': {'limits': {'max_files': True}}}):
            with self.subTest(changes=changes), self.assertRaises(ServiceError):
                validate_request(changes, 'current-head')
        with self.assertRaisesRegex(ServiceError, 'head_required'):
            validate_request({'phase_controls': {'review_engine': 'codex'}}, None)

    def test_operator_cannot_disguise_controls_as_graduated_correction(self):
        proposal = {'action': 'reply', 'target': {'conversation_id': 'head', 'message': 'Repair reviewer',
            'expected_conversation_id': 'head', 'amendments': {'phase_controls': {'review_engine': 'codex'}}},
            'rationale': 'Preserve scope', 'ask_first': False}
        parsed = OperatorBrain._validate(proposal)
        for flag in ('spec_correction', 'planning_answer'):
            classification = brain_trust.classify_action({**parsed, flag: True})
            self.assertEqual(classification.action_class, 'planning_amendment')
            self.assertEqual(classification.band, brain_trust.BAND_NEVER_GRADUATING)
            self.assertEqual(brain_trust.authorization_mode(classification,
                {'eligible': True}, {'graduated': True}), 'ask_first')

    def test_authorized_operator_keeps_controls_in_durable_job(self):
        initial = self.initial()
        jobs = SimpleNamespace(submit=Mock(return_value='job'))
        brain = SimpleNamespace(graph=self.graph, jobs=jobs, service=self.service, actor='operator-brain')
        target = {'conversation_id': initial['conversation_id'], 'expected_conversation_id': initial['conversation_id'],
                  'message': 'Repair reviewer', 'amendments': {'phase_controls': {'review_engine': 'codex'}}}
        result = brain_autopilot.reply_effect(brain, target, {'action_class': 'planning_amendment'})
        self.assertEqual(result, {'job_id': 'job', 'status': 'queued'})
        stored = jobs.submit.call_args.kwargs['request']
        self.assertEqual(stored['amendments'], target['amendments'])
        self.assertEqual(stored['expected_conversation_id'], initial['conversation_id'])

    def test_mcp_transports_exact_controls_and_head(self):
        arguments = {'conversation_id': 'head', 'expected_conversation_id': 'head', 'message': 'Repair reviewer',
                     'amendments': {'phase_controls': {'review_engine': 'codex'}}}
        with patch.dict(os.environ, {'AGENTOS_AGENT_TOKEN': 'fixture', 'AGENTOS_BASE_URL': 'http://127.0.0.1:4747'}):
            request = mcp._request_for(mcp.TOOLS_BY_NAME['reply'], arguments)
        self.assertEqual(json.loads(request.data), {key: value for key, value in arguments.items() if key != 'conversation_id'})
