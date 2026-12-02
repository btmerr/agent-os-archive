"""Contained recovery effects proof: no provider writes, sockets or database."""

from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agentos import recovery_effects as recovery
from agentos.cli import main
from agentos.runner.deliver import PullRequestObservation, PullRequestOutcome


def merged_observation(record):
    return PullRequestObservation(repository=record.repository, number=record.number,
        reviewed_head=record.head_commit, outcome=PullRequestOutcome.MERGED, state='MERGED',
        head_commit=record.head_commit, closed_at=None, merged_at='2026-11-01T00:00:00Z',
        mergeable=None, merge_state_status=None, merge_commit='c' * 40, base_branch='main')


class RecoveryEffectsTest(unittest.TestCase):
    def setUp(self):
        self.fact = {'version': 1, 'position': 10, 'payload': {'attempt_id': 'merge-attempt',
            'mission_id': 'mission', 'run_id': 'run', 'pr_id': 'pr', 'pr_digest': 'digest',
            'reviewed_head': 'b' * 40, 'phase': 'issued'}}
        self.effects = [dict(id='ambiguous', mission_id='mission', effect='notify', state='ambiguous'),
                        dict(id='expired', mission_id='other-mission', effect='project', state='claimed')]
        self.graph = SimpleNamespace(scope=SimpleNamespace(workspace='workspace', principal='owner'),
                                     project='project')
        self.conn = object()

        @contextmanager
        def snapshot(*args):
            yield self.conn

        @contextmanager
        def transaction():
            yield SimpleNamespace(conn=self.conn, scope=self.graph.scope, project=self.graph.project)

        self.graph.database = SimpleNamespace(read_snapshot=snapshot)
        self.graph.transaction = transaction
        self.latest = self.enterContext(patch.object(recovery.delivery_attempts, 'latest',
                                                   side_effect=lambda *args: deepcopy(self.fact)))
        self.enterContext(patch.object(recovery, 'require_project'))
        self.enterContext(patch.object(recovery, 'complete_rows', side_effect=self.rows))
        self.unresolved = self.enterContext(patch.object(recovery.cooccurrence_recovery, 'unresolved',
                                                        side_effect=lambda *args: self.effects[:100]))
        self.resolved = self.enterContext(patch.object(recovery.cooccurrence_recovery, 'resolved', return_value=None))
        self.mission = SimpleNamespace(id='mission', payload={'repository': {'base_branch': 'main'}})
        self.pr = SimpleNamespace(id='pr', digest='digest', payload={'number': 42,
            'url': 'https://github.com/fixture/repo/pull/42', 'repository': 'fixture/repo',
            'head_branch': 'fixture/work', 'head_commit': 'b' * 40})
        self.enterContext(patch.object(recovery.delivery_settlement, 'binding',
                                      return_value=(self.mission, SimpleNamespace(id='run'), self.pr)))
        self.completion = self.enterContext(patch.object(recovery.delivery_settlement, 'record_completion',
                                                         side_effect=self.complete))
        self.provider = Mock()
        self.provider.observe.side_effect = merged_observation

    def rows(self, conn, sql, params):
        self.assertEqual(params, ('workspace', 'project'))
        if 'delivery_attempt_heads' in sql:
            self.assertIn("phase='issued'", sql)
            return [{'mission_id': 'mission'}] if self.fact['payload']['phase'] == 'issued' else []
        self.assertIn("state='ambiguous' OR state='claimed' AND lease_until<=clock_timestamp()", sql)
        return self.effects

    def complete(self, graph, run_id, record, payload, *, event):
        self.assertEqual(run_id, 'run')
        self.assertEqual(payload['effect'], 'merge')
        self.assertEqual(payload['head_commit'], 'b' * 40)
        self.assertEqual(payload['sha'], 'c' * 40)
        self.assertIs(payload['read_only'], True)
        self.assertEqual(event[0], 'delivery.merge_observed')
        self.fact['payload']['phase'] = 'merged'

    def assert_no_provider_writes(self):
        self.assertTrue(all(call[0] == 'observe' for call in self.provider.mock_calls), self.provider.mock_calls)
        self.provider.merge.assert_not_called()
        self.provider.push.assert_not_called()
        self.provider.notify.assert_not_called()

    def test_lists_all_uncertain_effects_without_observing_or_writing(self):
        before = deepcopy((self.fact, self.effects))
        result = recovery.inspect(self.graph, observer=self.provider.observe)
        self.assertEqual(result['uncertain'], [
            dict(id='merge-attempt', kind='merge', mission='mission', reason='merge_issued'),
            dict(id='ambiguous', kind='notify', mission='mission', reason='workflow_ambiguous'),
            dict(id='expired', kind='project', mission='other-mission', reason='workflow_lease_expired')])
        self.assertEqual(result['settled'], [])
        self.assertEqual((self.fact, self.effects), before)
        self.provider.observe.assert_not_called()
        self.completion.assert_not_called()

    def test_matching_merged_observation_settles_once_without_provider_mutations(self):
        result = recovery.inspect(self.graph, settle=True, observer=self.provider.observe)
        self.assertEqual([row['id'] for row in result['uncertain']], ['ambiguous', 'expired'])
        self.assertEqual(result['settled'], [dict(id='merge-attempt', kind='merge', mission='mission')])
        self.assertEqual(self.fact['payload']['phase'], 'merged')
        recovery.inspect(self.graph, settle=True, observer=self.provider.observe)
        self.completion.assert_called_once()
        self.provider.observe.assert_called_once()
        self.assert_no_provider_writes()

    def test_unobservable_merges_keep_exact_state_and_named_reason(self):
        cases = [(None, 'observer_unavailable'), (RuntimeError('private token'), 'observation_failed'),
                 ({'state': 'UNKNOWN'}, 'observation_unknown'), ({'state': 'OPEN'}, 'observation_open'),
                 ({'state': 'CLOSED'}, 'observation_closed'),
                 ({'outcome': PullRequestOutcome.AMBIGUOUS}, 'observation_unknown'),
                 ({'head_commit': 'd' * 40}, 'observation_head_mismatch'),
                 ({'repository': 'foreign/repo'}, 'observation_binding_mismatch'),
                 ({'number': 43}, 'observation_binding_mismatch'),
                 ({'base_branch': 'other'}, 'observation_binding_mismatch'),
                 ({'reviewed_head': 'd' * 40}, 'observation_binding_mismatch')]
        for changes, reason in cases:
            with self.subTest(reason=reason, changes=changes):
                before = deepcopy((self.fact, self.effects))
                def observe(record):
                    if isinstance(changes, Exception):
                        raise changes
                    return replace(merged_observation(record), **changes)
                self.provider.observe.side_effect = observe
                result = recovery.inspect(self.graph, settle=True,
                                          observer=None if changes is None else self.provider.observe)
                self.assertEqual(result['uncertain'][0]['reason'], reason)
                self.assertEqual(result['settled'], [])
                self.assertEqual((self.fact, self.effects), before)
                self.completion.assert_not_called()
        self.assert_no_provider_writes()

    def test_bad_binding_or_changed_attempt_never_publishes(self):
        self.pr.digest = 'moved'
        result = recovery.inspect(self.graph, settle=True, observer=self.provider.observe)
        self.assertEqual(result['uncertain'][0]['reason'], 'binding_invalid')
        self.provider.observe.assert_not_called()
        self.pr.digest = 'digest'
        def changed(record):
            self.fact['version'] += 1
            return merged_observation(record)
        self.provider.observe.side_effect = changed
        result = recovery.inspect(self.graph, settle=True, observer=self.provider.observe)
        self.assertEqual(result['uncertain'][0]['reason'], 'attempt_changed')
        self.completion.assert_not_called()
        self.assert_no_provider_writes()

    def test_all_workflow_effects_beyond_shared_display_cap_are_listed(self):
        self.effects = [dict(id=str(index), mission_id='mission', effect='notify', state='ambiguous')
                        for index in range(205)]
        result = recovery.inspect(self.graph, settle=True)
        self.assertEqual(len(result['uncertain']), 206)
        self.unresolved.assert_called_once()
        self.assertEqual(self.resolved.call_count, 105)
        self.assertEqual(result['uncertain'][-1]['id'], '204')

    def test_cli_outputs_json_and_forwards_settle(self):
        for settle in (False, True):
            with self.subTest(settle=settle), patch.object(recovery, 'recover',
                    side_effect=lambda root, **kw: recovery.inspect(self.graph,
                        observer=self.provider.observe, **kw)) as recover:
                output = io.StringIO()
                argv = ['recover', 'effects', '--state-root', '/fixture/root'] + (['--settle'] if settle else [])
                with redirect_stdout(output):
                    status = main(argv)
                self.assertEqual(status, 0)
                result = json.loads(output.getvalue())
                self.assertTrue(result['ok'])
                self.assertEqual(len(result['uncertain']), 2 if settle else 3)
                recover.assert_called_once_with(Path('/fixture/root'), settle=settle)
        self.assert_no_provider_writes()


class RecoveryRootTest(unittest.TestCase):
    def test_unconfigured_root_cli_exits_one_without_environment_fallback(self):
        # The environment-selected configuration is faked in-process: it
        # names an unrelated config that recovery must neither consult nor read.
        with TemporaryDirectory() as directory:
            output = io.StringIO()
            with (patch('agentos.storage.runtime.selected_config',
                        return_value='/unrelated/postgres.json') as selected,
                  patch.object(recovery, 'read_config') as read, redirect_stdout(output)):
                status = main(['recover', 'effects', '--state-root', directory])
            self.assertEqual(status, 1)
            self.assertEqual(json.loads(output.getvalue()),
                             {'ok': False, 'error': 'recovery_effects.root_unconfigured'})
            selected.assert_not_called()
            read.assert_not_called()

    def test_root_opens_its_own_config_and_closes_database(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'postgres.json').write_text('{}')
            config = dict(dsn_file='/fixture/dsn', workspace=uuid4(), principal=uuid4(), project=uuid4())
            with (patch.object(recovery, 'read_config', return_value=config) as read,
                  patch.object(recovery, 'private_text', return_value='fixture-dsn'),
                  patch.object(recovery, 'Database') as database,
                  patch.object(recovery, 'ProjectGraph') as graph,
                  patch.object(recovery, 'inspect', return_value={'ok': True}) as inspect,
                  patch.object(recovery, 'GitHubDraftRemote') as remote):
                self.assertEqual(recovery.recover(root), {'ok': True})
                read.assert_called_once_with(root / 'postgres.json')
                inspect.assert_called_once_with(graph.return_value, settle=False, observer=None)
                remote.assert_not_called()
                recovery.recover(root, settle=True)
                inspect.assert_called_with(graph.return_value, settle=True,
                                           observer=remote.return_value.observe_pull_request_completion)
                remote.assert_called_once_with(root)
                inspect.side_effect = RuntimeError('fixture')
                with self.assertRaises(RuntimeError):
                    recovery.recover(root)
                self.assertEqual(database.return_value.close.call_count, 3)
