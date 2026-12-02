"""Hermetic Git-history isolation proofs; no host containment service needed."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.runner import sandbox, verify
from tests.support import git


PROBE = r'''
import json, pathlib, subprocess
def git(*args):
    result = subprocess.run(['/usr/bin/git', *args], capture_output=True, text=True)
    return [result.returncode, result.stdout.strip()]
metadata = pathlib.Path(git('rev-parse', '--absolute-git-dir')[1])
print(json.dumps({
    'candidate': pathlib.Path('candidate').read_bytes().hex(),
    'added': pathlib.Path('added').read_bytes().hex(),
    'removed': pathlib.Path('removed').exists(),
    'mode': pathlib.Path('added').stat().st_mode & 0o777,
    'link': pathlib.Path('alias').read_bytes().hex(),
    'log': git('log', '--all', '--format=%H'),
    'head': git('rev-parse', 'HEAD'),
    'index': git('ls-files'),
    'refs': git('for-each-ref', '--format=%(objectname) %(refname)'),
    'reflogs': git('reflog', '--all', '--format=%H'),
    'objects': git('cat-file', '--batch-all-objects', '--batch-check=%(objectname) %(objecttype)'),
    'forbidden': [git('cat-file', '-e', commit + '^{commit}')[0] for commit in FORBIDDEN],
    'routes': [name for name in ('commondir', 'objects/info/alternates',
        'objects/info/http-alternates', 'shallow', 'logs', 'config.worktree')
        if (metadata / name).exists()],
    'config': git('config', '--local', '--list'),
}))
'''


def snapshot(root):
    return {
        str(path.relative_to(root)): (
            os.readlink(path) if path.is_symlink()
            else hashlib.sha256(path.read_bytes()).hexdigest()
        )
        for path in root.rglob('*') if path.is_symlink() or path.is_file()
    }


class VerificationBaseHistoryTests(unittest.TestCase):
    def setUp(self):
        state = os.environ.get('AGENTOS_STATE_ROOT')
        if state:
            Path(state).mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=state)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Only host/toolchain attestation is substituted. Git, files, candidate
        # identity, receipt construction and the command payload are real.
        for name, value in {
            '_containment_provider': (verify.MACHINE_CELL_PROVIDER, True),
            '_uv_dependency_context': ({}, ()),
            '_command_dependencies': (None, ()),
            '_host_python_runtime_dependency': (),
            '_sealed_descendant_toolchain': ((), ()),
            '_nested_developer_tool_resources': ((), (), ()),
            '_loadable_runtime_resources': ((), (), ()),
            '_runtime_identity': {'dependencies': []},
            '_definition_identity': {'test': 'base-history'},
        }.items():
            self.enterContext(mock.patch.object(verify, name, return_value=value))
        self.enterContext(mock.patch.object(sandbox, 'prepare', return_value=None))
        self.launch = self.enterContext(mock.patch.object(
            verify, '_run_contained_process', side_effect=self.execute))

    @staticmethod
    def execute(argv, *, cwd, env, **kwargs):
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True)
        return verify._ContainedProcessResult(
            result.returncode, result.stdout, result.stderr,
            False, False, False, 0, False)

    def fixture(self, *, shared=False):
        donor = self.root / 'donor'
        donor.mkdir()
        git(donor, 'init', '-b', 'main')
        git(donor, 'config', 'user.name', 'fixture')
        git(donor, 'config', 'user.email', 'fixture@example.invalid')
        (donor / 'candidate').write_bytes(b'ancestor\n')
        self.commit(donor, 'ancestor')
        ancestor = git(donor, 'rev-parse', 'HEAD')
        (donor / 'candidate').write_bytes(b'base\n')
        (donor / 'removed').write_text('base only')
        self.commit(donor, 'approved base')
        base = git(donor, 'rev-parse', 'HEAD')
        git(donor, 'checkout', '-b', 'candidate')
        (donor / 'candidate').write_bytes(b'candidate\x00bytes\n')
        (donor / 'added').write_bytes(b'new candidate file\n')
        (donor / 'added').chmod(0o755)
        (donor / 'removed').unlink()
        (donor / 'alias').symlink_to('candidate')
        self.commit(donor, 'candidate')
        candidate = git(donor, 'rev-parse', 'HEAD')
        git(donor, 'tag', '-a', 'candidate-tag', '-m', 'candidate')
        git(donor, 'checkout', 'main')
        (donor / 'candidate').write_bytes(b'subsequent main secret\n')
        self.commit(donor, 'subsequent main')
        later = git(donor, 'rev-parse', 'HEAD')
        git(donor, 'tag', 'later-tag')
        git(donor, 'checkout', 'candidate')
        # An unreachable commit is also forbidden, even without any ref.
        (donor / 'candidate').write_bytes(b'reflog-only secret\n')
        self.commit(donor, 'reflog-only')
        dangling = git(donor, 'rev-parse', 'HEAD')
        git(donor, 'reset', '--hard', candidate)
        source = donor
        if shared:
            clone = self.root / 'shared'
            git(self.root, 'clone', '--shared', '--no-checkout', str(donor), str(clone))
            git(clone, 'checkout', '--detach', candidate)
            source = self.root / 'linked'
            git(clone, 'worktree', 'add', '-b', 'verification', str(source), candidate)
            self.assertTrue((clone / '.git/objects/info/alternates').is_file())
        return source, base, candidate, {base, ancestor}, [candidate, later, dangling]

    @staticmethod
    def commit(root, message):
        git(root, 'add', '-A')
        git(root, 'commit', '-qm', message)

    def observe(self, source, base, candidate, *, code=None, head=None):
        argv = [sys.executable, '-c', code or 'print("executed")']
        options = dict(argv=argv, cwd=source, base_commit=base,
                       head_commit=head or candidate, manifest_digest='fixture', manifest={})
        observation = verify.VerificationRunner(output_root=self.root / 'evidence').run(**options)
        return observation, options

    def test_candidate_bytes_and_only_approved_ancestry_are_visible(self):
        source, base, candidate, allowed, forbidden = self.fixture()
        self.assert_history(source, base, candidate, allowed, forbidden)

    def test_linked_checkout_with_shared_object_store_does_not_leak(self):
        source, base, candidate, allowed, forbidden = self.fixture(shared=True)
        self.assert_history(source, base, candidate, allowed, forbidden)

    def assert_history(self, source, base, candidate, allowed, forbidden):
        before = {path: snapshot(self.root / path) for path in ('donor', 'shared', 'linked')}
        code = 'FORBIDDEN = ' + repr(forbidden) + '\n' + PROBE
        observation, options = self.observe(source, base, candidate, code=code)
        self.assertTrue(observation.ok, observation.stderr_tail)
        payload = json.loads(Path(observation.stdout_path).read_text())
        self.assertEqual(payload['candidate'], b'candidate\x00bytes\n'.hex())
        self.assertEqual(payload['added'], b'new candidate file\n'.hex())
        self.assertFalse(payload['removed'])
        self.assertEqual(payload['mode'], (source / 'added').stat().st_mode & 0o777)
        self.assertEqual(payload['link'], payload['candidate'])
        self.assertEqual(payload['log'][0], 0)
        self.assertEqual(set(payload['log'][1].splitlines()), allowed)
        self.assertEqual(payload['head'], [0, base])
        self.assertEqual(set(payload['index'][1].splitlines()), {'candidate', 'added', 'alias'})
        self.assertEqual(payload['refs'], [0, ''])
        self.assertEqual(payload['reflogs'], [0, ''])
        self.assertTrue(all(code != 0 for code in payload['forbidden']))
        self.assertEqual(payload['objects'][0], 0)
        self.assertEqual({line.split()[0] for line in payload['objects'][1].splitlines()
                          if line.endswith(' commit')}, allowed)
        self.assertEqual(payload['routes'], [])
        self.assertNotIn('remote.', payload['config'][1])
        self.assertEqual(observation.containment['history_seal'], {
            'network_denied': True, 'refs_past_base_visible': False, 'sealed': True})
        self.assertTrue(observation.containment['candidate_unchanged'])
        self.assertTrue(observation.containment['git_metadata_unchanged'])
        binding = observation.receipt['binding']
        self.assertEqual(binding['head_commit'], candidate)
        self.assertEqual(binding['candidate_before'], binding['candidate_after'])
        self.assertEqual(binding['git_before'], binding['git_after'])
        self.assertTrue(verify.validate_verification_receipt(
            observation.receipt, cwd=source, argv=options['argv'], base_commit=base,
            head_commit=candidate, evidence_root=self.root / 'evidence'), observation.receipt)
        for path, contents in before.items():
            self.assertEqual(snapshot(self.root / path), contents, path)
        profile = (self.root / 'evidence').glob('scratch-*')
        scratch = next(profile)
        rules, _ = verify._containment_profile(worktree=source, scratch=scratch, network=False)
        for path in verify._git_immutable_roots(source):
            self.assertIn(f'(deny file-read* (subpath {verify._sbpl_string(path)}))', rules)

    def test_only_the_history_view_adds_read_only_git_environment(self):
        source, base, candidate, _, _ = self.fixture()
        capture = self.enterContext(mock.patch.object(
            verify, 'git_capture', wraps=verify.git_capture))
        observation, _ = self.observe(source, base, candidate)
        self.assertTrue(observation.ok, observation.stderr_tail)
        sealed = {**verify.READ_ONLY_ENV, **verify._trusted_git_env()}
        self.assertEqual(sealed['GIT_NO_REPLACE_OBJECTS'], '1')
        self.assertNotIn('GIT_NO_REPLACE_OBJECTS', verify._trusted_git_env())
        steps = [call.args[0][0] for call in capture.call_args_list]
        for step in ('rev-parse', 'pack-objects', 'init', 'index-pack', 'read-tree'):
            self.assertIn(step, steps)
        for call in capture.call_args_list:
            self.assertEqual(call.kwargs['env'], sealed)

    def test_each_command_removes_its_history_copy(self):
        # A check cell runs about 30 commands on one disk, and each copy holds
        # the whole candidate: kept copies filled the disk (2026-11-17). This
        # fixture runs as a check cell; a Seatbelt receipt rereads the copy.
        source, base, candidate, _, _ = self.fixture()
        seen, execute = [], self.execute

        def record(argv, *, cwd, env, **kwargs):
            seen.append(Path(cwd))
            return execute(argv, cwd=cwd, env=env, **kwargs)

        self.launch.side_effect = record
        observation, _ = self.observe(source, base, candidate)
        self.assertTrue(observation.ok, observation.stderr_tail)
        self.assertEqual(seen[0].name, 'history')
        self.assertFalse(seen[0].exists())
        self.launch.side_effect = OSError('launch refused')
        observation, _ = self.observe(source, base, candidate)
        self.assertFalse(observation.ok)
        self.assertEqual(list((self.root / 'evidence').glob('scratch-*/history')), [])

    def test_isolation_failure_never_launches_a_command(self):
        source, base, candidate, _, _ = self.fixture()
        before = snapshot(source)
        with mock.patch.object(verify, '_isolate_verification_history',
                               side_effect=OSError('isolation refused')):
            observation, _ = self.observe(source, base, candidate)
        self.assertFalse(observation.ok)
        self.assertEqual(observation.outcome, 'infrastructure')
        self.assertIsNone(observation.child_exit_status)
        self.assertIn('isolation refused', observation.stderr_tail)
        self.launch.assert_not_called()
        self.assertEqual(snapshot(source), before)

    def test_invalid_base_fails_closed(self):
        source, _, candidate, _, _ = self.fixture()
        observation, _ = self.observe(source, '0' * 40, candidate)
        self.assertEqual(observation.outcome, 'infrastructure')
        self.assertIn('verification Git inspection failed', observation.stderr_tail)
        self.launch.assert_not_called()

    def test_wrong_candidate_identity_still_prevents_execution(self):
        source, base, candidate, _, _ = self.fixture()
        observation, _ = self.observe(source, base, candidate, head=base)
        self.assertEqual(observation.outcome, 'infrastructure')
        self.assertIn('HEAD does not match', observation.stderr_tail)
        self.launch.assert_not_called()

    def test_trusted_original_identity_is_checked_after_execution(self):
        source, base, candidate, _, _ = self.fixture()
        execute = self.execute

        def mutate(*args, **kwargs):
            result = execute(*args, **kwargs)
            (source / 'candidate').write_bytes(b'tampered\n')
            return result

        self.launch.side_effect = mutate
        observation, _ = self.observe(source, base, candidate)
        self.assertFalse(observation.ok)
        self.assertFalse(observation.containment['candidate_unchanged'])
        self.assertIn('candidate bytes differ from HEAD', observation.stderr_tail)


if __name__ == '__main__':
    unittest.main()
