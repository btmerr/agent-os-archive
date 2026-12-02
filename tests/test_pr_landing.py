"""Exact-candidate landing against disposable Git repos, with no GitHub writes."""

import json
import os
import io
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tools.pr_landing import gate_transport, image_stage, merge, merge_train


class GateTransportTests(unittest.TestCase):
    def test_small_or_blocked_selection_does_not_prepare_remote_workers(self):
        for scope in ({'kind': 'focused', 'modules': ['test_one']}, {'kind': 'blocked'}):
            with self.subTest(scope=scope), patch('agentos.release_checks.candidate_scope', return_value=scope), \
                    patch('agentos.deploy.Deployer') as deployer:
                self.assertEqual(gate_transport('/candidate', 'base', 'head', python='/python', state='/state'), ([], None))
            deployer.assert_not_called()

    def test_wide_selection_binds_image_and_keeps_token_out_of_arguments(self):
        options = ['--fly-candidate', 'head', '--fly-image', 'registry.example/app@sha256:fixture']
        fake = Mock()
        fake.gate_environment.return_value = {'PATH': '/fixture/bin'}
        def prepare(head, root):
            self.assertEqual((head, root), ('head', Path('/candidate')))
            self.assertEqual(os.environ['AGENTOS_FLY_GATE_REGION'], 'sea')
            self.assertEqual(os.environ['AGENTOS_FLY_GATE_APP'], 'fixture')
            self.assertNotIn('FLY_API_TOKEN', os.environ)
            return options, 'private-fixture-token'
        fake._prepare_fly_gate.side_effect = prepare
        defaults = {'AGENTOS_FLY_GATE_IMAGE': 'registry.fly.io/fixture',
                    'AGENTOS_FLY_GATE_APP': 'fixture', 'AGENTOS_FLY_GATE_REGION': 'lax'}
        with patch.dict(os.environ, {'AGENTOS_FLY_GATE_REGION': 'sea'}, clear=True), \
                patch('agentos.release_checks.candidate_scope', return_value={
                    'kind': 'focused', 'modules': [f'test_{number}' for number in range(14)]}), \
                patch('tools.pr_landing.runpy.run_path', return_value={'resolved_deploy_posture': lambda source: defaults}), \
                patch('tools.pr_landing.image_stage', return_value=nullcontext(Path('/candidate'))), \
                patch('agentos.deploy.Deployer', return_value=fake):
            argv, environment = gate_transport('/candidate', 'base', 'head', python='/python', state='/state')
            self.assertEqual(dict(os.environ), {'AGENTOS_FLY_GATE_REGION': 'sea'})
        self.assertEqual(argv, options)
        self.assertNotIn('private-fixture-token', str(argv))
        self.assertEqual(environment['FLY_API_TOKEN'], 'private-fixture-token')


class _RepositoryFixture(unittest.TestCase):
    """Disposable origin + working clone with PR #7 pushed as a pull ref."""
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.origin, self.repo = self.root / 'remote.git', self.root / 'repo'
        self.git('init', '--bare', str(self.origin), cwd=self.root)
        self.git('init', '-b', 'main', str(self.repo), cwd=self.root)
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('remote', 'add', 'origin', str(self.origin))
        (self.repo / 'app.txt').write_text('base\n')
        self.git('add', 'app.txt'); self.git('commit', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'topic')
        (self.repo / 'app.txt').write_text('fixed\n')
        self.git('commit', '-am', 'repair')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'HEAD:refs/pull/7/head', 'HEAD:refs/heads/topic')
        self.observations = 0

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', *args], cwd=cwd or self.repo, text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def run_command(self, argv, **kwargs):
        if argv[0] == 'gh':
            self.observations += 1
            return subprocess.CompletedProcess(argv, 0, json.dumps({'state': 'OPEN', 'title': 'Repair',
                'headRefOid': self.head, 'headRefName': 'topic', 'baseRefName': 'main',
                'isCrossRepository': False}), '')
        return subprocess.run(argv, **kwargs)

    def remote_head(self):
        return self.git('rev-parse', 'refs/heads/main', cwd=self.origin)


class LandingTests(_RepositoryFixture):
    def test_image_context_is_exact_worktree_and_cleans_its_registration(self):
        with image_stage(self.repo, self.head) as stage:
            self.assertTrue((stage / '.git').is_file())
            self.assertEqual((stage / 'app.txt').read_text(), 'fixed\n')
            self.assertEqual(self.git('rev-parse', 'HEAD', cwd=stage), self.head)
        self.assertFalse(stage.exists())
        self.assertNotIn(str(stage), self.git('worktree', 'list', '--porcelain'))

    def test_pushes_the_exact_gated_merge_and_preserves_the_working_checkout(self):
        observed = []
        def gate(clone, base, candidate):
            self.assertEqual(base, self.base)
            self.assertEqual((clone / 'app.txt').read_text(), 'fixed\n')
            observed.append(candidate)
            return 0
        self.assertEqual(merge(self.repo, '7', ['--merge'], gate=gate, run=self.run_command), 0)
        self.assertEqual(self.remote_head(), observed[0])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.head)

    def test_red_gate_and_bypass_arguments_cannot_push(self):
        self.assertEqual(merge(self.repo, '7', [], gate=lambda *a: 1, run=self.run_command), 3)
        for flag in ('--no-gate', '--admin', '--auto', '--squash', '--repo'):
            self.assertEqual(merge(self.repo, '7', [flag], gate=lambda *a: 0, run=self.run_command), 2)
        self.assertEqual(self.remote_head(), self.base)

    def test_invalid_number_never_queries_github(self):
        self.assertEqual(merge(self.repo, '../7', [], gate=lambda *a: 0, run=self.run_command), 2)
        self.assertEqual(self.observations, 0)

    def test_gate_cannot_launder_a_worktree_mutation(self):
        def gate(clone, *args):
            (clone / 'app.txt').write_text('unverified mutation\n')
            return 0
        self.assertEqual(merge(self.repo, '7', ['--merge'], gate=gate, run=self.run_command), 3)
        self.assertEqual(self.remote_head(), self.base)

    def test_main_race_refuses_without_recomposing_or_retesting(self):
        raced = []
        def gate(*args):
            self.git('checkout', 'main')
            (self.repo / 'other.txt').write_text('another landing\n')
            self.git('add', 'other.txt'); self.git('commit', '-m', 'concurrent landing')
            raced.append(self.git('rev-parse', 'HEAD'))
            self.git('push', 'origin', 'main')
            return 0
        self.assertEqual(merge(self.repo, '7', ['--merge'], gate=gate, run=self.run_command), 2)
        self.assertEqual(self.remote_head(), raced[0])

    def test_changed_push_destination_cannot_receive_the_verified_commit(self):
        def gate(clone, *args):
            self.git('config', 'remote.origin.pushurl', str(self.root / 'wrong.git'), cwd=clone)
            return 0
        self.assertEqual(merge(self.repo, '7', ['--merge'], gate=gate, run=self.run_command), 3)
        self.assertEqual(self.remote_head(), self.base)

    def test_new_pr_head_requires_a_new_verification_attempt(self):
        def gate(*args):
            self.head = 'a' * 40
            return 0
        self.assertEqual(merge(self.repo, '7', ['--merge'], gate=gate, run=self.run_command), 2)
        self.assertEqual(self.remote_head(), self.base)


class TrainLandingTests(_RepositoryFixture):
    """Several reviewed PRs compose in order as one gated candidate."""

    def setUp(self):
        super().setUp()
        self.git('checkout', '-q', '-b', 'second', self.base)
        (self.repo / 'other.txt').write_text('second\n')
        self.git('add', 'other.txt'); self.git('commit', '-q', '-m', 'second')
        self.heads = {'7': self.head, '8': self.git('rev-parse', 'HEAD')}
        self.git('push', 'origin', 'HEAD:refs/pull/8/head')
        self.states, self.pushes, self.output = {}, [], io.StringIO()

    def run_command(self, argv, **kwargs):
        if argv[0] == 'gh':
            number = argv[3]
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'state': self.states.get(number, 'OPEN'), 'title': f'Change {number}',
                'headRefOid': self.heads[number], 'headRefName': f'topic-{number}',
                'baseRefName': 'main', 'isCrossRepository': False}), '')
        if 'push' in argv:
            self.pushes.append(argv)
        return subprocess.run(argv, **kwargs)

    def land(self, numbers, gate, extra=('--merge',)):
        with redirect_stdout(self.output):
            return merge_train(self.repo, numbers, list(extra), gate=gate, run=self.run_command)

    def test_ordered_merge_commits_share_one_gate_and_one_push(self):
        gated = []
        def gate(clone, base, candidate):
            gated.append((base, candidate))
            # One range covers both PRs, so the gate's impacted lanes are their union.
            changed = self.git('diff', '--name-only', base, candidate, cwd=clone).split()
            self.assertEqual(sorted(changed), ['app.txt', 'other.txt'])
            return 0
        self.assertEqual(self.land(['7', '8'], gate), 0)
        self.assertEqual(gated, [(self.base, self.remote_head())])
        self.assertEqual(len(self.pushes), 1)
        subjects = self.git('log', '--first-parent', '--format=%s', f'{self.base}..main', cwd=self.origin)
        self.assertEqual(subjects.splitlines(), ['Merge PR #8: Change 8', 'Merge PR #7: Change 7'])
        self.assertEqual(self.git('rev-parse', 'main^2', cwd=self.origin), self.heads['8'])
        self.assertEqual(self.git('rev-parse', 'main^^2', cwd=self.origin), self.heads['7'])
        for number, merged in (('7', 'main^'), ('8', 'main')):
            self.assertIn(f'MERGED PR #{number} via {self.git("rev-parse", merged, cwd=self.origin)}',
                          self.output.getvalue())

    def test_conflicting_pr_aborts_the_whole_train_before_the_gate(self):
        self.git('checkout', '-q', '-b', 'third', self.base)
        (self.repo / 'app.txt').write_text('contested\n')
        self.git('commit', '-q', '-am', 'contested')
        self.heads['9'] = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'HEAD:refs/pull/9/head')
        gate = Mock(return_value=0)
        self.assertEqual(self.land(['7', '8', '9'], gate), 3)
        gate.assert_not_called()
        self.assertEqual((self.remote_head(), self.pushes), (self.base, []))
        self.assertIn('PR #9 does not compose onto the train after PR #8 (conflicts: app.txt)',
                      self.output.getvalue())

    def test_red_gate_merged_member_and_duplicate_land_nothing(self):
        self.assertEqual(self.land(['7', '8'], lambda *a: 1), 3)
        self.states['8'] = 'MERGED'
        self.assertEqual(self.land(['7', '8'], lambda *a: 0), 2)
        self.assertIn('PR #8 is MERGED', self.output.getvalue())
        self.assertEqual(self.land(['7', '7'], lambda *a: 0), 2)
        self.assertEqual((self.remote_head(), self.pushes), (self.base, []))
