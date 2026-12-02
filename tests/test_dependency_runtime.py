"""Real package-manager preparation with disposable repositories and caches."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.runner import executor as dependencies
from agentos.runner.process import SAFE_PATH


class DependencyRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='aos-deps-', dir='/private/tmp' if sys.platform == 'darwin' else None)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo, self.run = self.root / 'repo', self.root / 'run'
        self.repo.mkdir(); self.run.mkdir()
        self.env = {'PATH': SAFE_PATH, 'HOME': str(self.root / 'home'), 'CI': 'true',
                    **dependencies.environment(self.run / 'state-root/dependencies')}
        self.call(['git', 'init', '-q', '-b', 'main'])
        self.call(['git', 'config', 'user.name', 'Fixture'])
        self.call(['git', 'config', 'user.email', 'fixture@example.invalid'])

    def call(self, argv):
        return subprocess.run(argv, cwd=self.repo, env=self.env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout

    def commit(self):
        self.call(['git', 'add', '.']); self.call(['git', 'commit', '-qm', 'fixture'])

    def context(self, projects):
        return SimpleNamespace(worktree=self.repo, run_dir=self.run, dependency_projects=projects,
                               network=False, inherited_write_containment=False)

    def test_a_temporary_or_unsafe_folder_names_no_project(self):
        # 2026-11-04: `cd "$d" && python3 -m mdlinkcheck` carried ('uv', '$d') and
        # every remote launch failed remote.request.dependency_projects_invalid.
        commands = [['sh', '-c', 'd=$(mktemp -d) && root=$(pwd) && cd "$d" && python3 -m tool'],
                    ['sh', '-c', 'cd /tmp && python3 -m tool'], ['sh', '-c', 'cd ../x && pnpm build'],
                    ['python3', '-m', 'unittest']]
        projects = dependencies.requested_projects(commands)
        self.assertEqual(projects, (('uv', '.'),))
        from agentos.runner.remote import validate_launch_request
        with self.assertRaises(ValueError) as raised:
            validate_launch_request({'dependency_projects': [list(p) for p in projects]})
        self.assertNotIn('dependency_projects_invalid', str(raised.exception))

    def test_projects_follow_commands_not_unrelated_fixture_locks(self):
        commands = [['sh', '-c', 'pnpm --dir apps/ui install --frozen-lockfile && pnpm --dir apps/ui build'],
                    ['make', 'verify-fast']]
        self.assertEqual(dependencies.requested_projects(commands), (('pnpm', 'apps/ui'), ('uv', '.')))
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/uv.lock').write_text('not a real project')
        (self.repo / 'README.md').write_text('fixture')
        self.commit()
        self.assertEqual(dependencies.plan(self.repo, (('uv', '.'),)), [])
        with self.assertRaisesRegex(ValueError, 'project_invalid'):
            dependencies.plan(self.repo, (('pnpm', '../outside'),))

    def test_symlink_cache_is_not_followed(self):
        cache = self.run / 'state-root/dependencies/pnpm-store'
        cache.rmdir(); cache.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'scratch_symlink'):
            dependencies.environment(cache.parent)

    def test_pnpm_store_uses_current_and_legacy_settings(self):
        env = dependencies.environment(self.run / 'scratch')
        store = str(self.run / 'scratch' / 'pnpm-store')
        self.assertEqual(env['pnpm_config_store_dir'], store)
        self.assertEqual(env['npm_config_store_dir'], store)
        self.assertEqual(env['pnpm_config_package_import_method'], 'clone-or-copy')


    def test_pnpm_lock_rule_allows_only_an_owned_real_folder(self):
        tmp = self.run / 'tmp'
        tmp.mkdir()
        folder = tmp / f'pnpm-store-operation-locks-{os.geteuid()}'
        with mock.patch.object(dependencies.os.path, 'realpath', return_value=str(tmp)):
            rule = dependencies.pnpm_lock_rule()
            self.assertEqual(rule.strip(), f'(allow file-write* (subpath {json.dumps(str(folder))}))')
            self.assertTrue(folder.is_dir() and not folder.is_symlink())
            folder.rmdir()
            (tmp / 'elsewhere').mkdir()
            folder.symlink_to(tmp / 'elsewhere')
            with self.assertRaisesRegex(ValueError, 'pnpm_lock_folder_unsafe'):
                dependencies.pnpm_lock_rule()
            folder.unlink()
            folder.write_text('')
            with self.assertRaisesRegex(ValueError, 'pnpm_lock_folder_unsafe'):
                dependencies.pnpm_lock_rule()

    def test_git_inspection_uses_the_existing_sealed_environment(self):
        (self.repo / 'source').write_text('fixture')
        self.commit()
        with mock.patch.dict(os.environ, {'GIT_DIR': '/does-not-exist', 'GIT_WORK_TREE': '/does-not-exist'}):
            self.assertIn(b'source', dependencies.git(self.repo, 'ls-files', '-z'))

    def test_remote_cleanup_preserves_evidence_and_rejects_aliases(self):
        cache = self.run / 'engine/state-root/dependencies'
        cache.mkdir(parents=True)
        (cache / 'disposable').write_text('cache')
        evidence = self.run / 'engine/dependency-control'; evidence.mkdir()
        (evidence / 'preparation.json').write_text('{"status":"ready"}')
        dependencies.discard_remote_cache(self.run)
        self.assertFalse(cache.exists())
        self.assertTrue((evidence / 'preparation.json').exists())
        cache.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(OSError, 'remote_cache_alias'):
            dependencies.discard_remote_cache(self.run)
        self.assertTrue(self.repo.is_dir())

    @unittest.skipUnless(sys.platform == 'darwin', 'real Seatbelt proof')
    def test_real_pnpm_install_uses_run_cache_with_empty_inherited_environment(self):
        self.assertIsNotNone(shutil.which('pnpm', path=SAFE_PATH), 'pnpm is required for this proof')
        (self.repo / 'package.json').write_text(json.dumps({'name': 'fixture', 'version': '1.0.0',
            'dependencies': {'fixture-dep': 'file:dependency'}}))
        dep = self.repo / 'dependency'; dep.mkdir()
        (dep / 'package.json').write_text('{"name":"fixture-dep","version":"1.0.0"}')
        (dep / 'index.js').write_text('module.exports = 42;')
        (self.repo / '.gitignore').write_text('node_modules/\n')
        self.call(['pnpm', 'install', '--lockfile-only', '--offline'])
        self.commit()
        before = dependencies.source_state(self.repo)
        dependencies.prepare(self.context((('pnpm', '.'),)), self.env)
        self.assertEqual(dependencies.source_state(self.repo), before)
        self.assertFalse((self.repo / '.pnpm-store').exists())
        report = json.loads((self.run / 'dependency-control/preparation.json').read_text())
        self.assertEqual(report['status'], 'ready')
        self.assertTrue(report['steps'][0]['source_unchanged'])
        store = self.call(['pnpm', 'store', 'path']).strip()
        self.assertTrue(Path(store).is_relative_to(self.run))

    @unittest.skipUnless(sys.platform == 'darwin', 'real Seatbelt proof')
    def test_real_uv_setup_keeps_environment_outside_candidate(self):
        self.assertIsNotNone(shutil.which('uv', path=SAFE_PATH), 'uv is required for this proof')
        (self.repo / 'pyproject.toml').write_text('[project]\nname="fixture"\nversion="1.0.0"\nrequires-python=">=3.11"\n')
        self.call(['uv', 'lock', '--offline'])
        self.commit()
        before = dependencies.source_state(self.repo)
        dependencies.prepare(self.context((('uv', '.'),)), self.env)
        self.assertEqual(dependencies.source_state(self.repo), before)
        self.assertFalse((self.repo / '.venv').exists())
        self.assertTrue((Path(self.env['UV_PROJECT_ENVIRONMENT']) / 'pyvenv.cfg').is_file())
        from agentos.runner import verify
        head = self.call(['git', 'rev-parse', 'HEAD']).strip()
        command = ['uv', 'run', 'python', '-c', 'print("fixture dependency ready")']
        result = verify.VerificationRunner(output_root=self.run / 'verification').run(
            argv=command, cwd=self.repo, base_commit=head, head_commit=head,
            manifest_digest='fixture', manifest={}, timeout_seconds=30)
        self.assertTrue(result.ok, result.stdout_tail + result.stderr_tail)
        self.assertTrue(verify.validate_verification_receipt(result.receipt,
            cwd=self.repo, argv=command, base_commit=head, head_commit=head,
            evidence_root=self.run / 'verification', timeout_seconds=30))

    def test_cache_recovery_rejects_source_changes_and_unchanged_runtime(self):
        from agentos.dependency_recovery import proof
        (self.repo / 'source').write_text('original')
        self.commit()
        base = self.call(['git', 'rev-parse', 'HEAD']).strip()
        run = {'allocation': {'worktree_path': str(self.repo),
            'repository_root': str(self.repo), 'base_commit': base}}
        mission = {'repository': {'root': str(self.repo), 'base_commit': base},
                   'writable_paths': ['allowed/']}
        reason = 'writable-path violation: writable_paths.violation:.pnpm-store/item'
        cache = self.repo / '.pnpm-store'; cache.mkdir()
        (cache / 'item').write_text('cache')
        self.assertEqual(proof(run, mission, reason)['cache_file_count'], 1)
        self.assertIsNone(proof({**run, 'dependency_runtime_version': 1}, mission, reason))
        (self.repo / 'source').write_text('unauthorized')
        self.assertIsNone(proof(run, mission, reason))
        (self.repo / 'source').write_text('original')
        (cache / 'item').unlink(); (cache / 'item').symlink_to(self.repo / 'source')
        self.assertIsNone(proof(run, mission, reason))

    def test_repaired_runtime_does_not_override_owner_or_finality(self):
        from agentos.recovery_policy import recovery_eligibility
        run = (True, 'cancelled', True, False, True, False)
        for state, approved, final, disposition, action in [
                ('RECOVERY_REQUIRED', True, False, (None, False, None), 'retry_run'),
                ('RECOVERY_REQUIRED', False, False, (None, False, None), None),
                ('CANCELLED', True, True, (None, False, None), None),
                ('RECOVERY_REQUIRED', True, False, (None, True, None), None),
                ('RECOVERY_REQUIRED', True, False, ('replan', False, None), 'replan')]:
            result = recovery_eligibility((state, approved, final), run,
                (False, False), disposition, dependency_repaired=True)
            self.assertEqual(result.recommended_action, action)

    def test_unchanged_preparation_failure_is_not_retried(self):
        from agentos.dependency_recovery import restrict_unchanged
        from agentos.recovery_policy import RecoveryEligibility
        control = self.run / 'dependency-control'; control.mkdir()
        (control / 'preparation.json').write_text('{"status":"failed"}')
        result = restrict_unchanged(RecoveryEligibility('retry_run', 'infrastructure', retry_run='eligible'),
            {'run_dir': str(self.run), 'dependency_runtime_version': 1}, SimpleNamespace(state_root=self.root))
        self.assertEqual(result.retry_run, 'ineligible')

    @unittest.skipUnless(sys.platform == 'darwin', 'real Seatbelt proof')
    def test_preparation_failure_never_starts_provider(self):
        (self.repo / 'package.json').write_text(json.dumps({'name': 'fixture', 'version': '1.0.0',
            'scripts': {'postinstall': 'echo changed > source'}}))
        (self.repo / 'source').write_text('original')
        (self.repo / '.gitignore').write_text('node_modules/\n')
        self.call(['pnpm', 'install', '--lockfile-only', '--offline', '--ignore-scripts'])
        self.commit()
        env = {**self.env, 'AGENTOS_DEPENDENCY_PREPARATION': json.dumps({
            'projects': [['pnpm', '.']], 'network': False, 'contained': False})}
        marker = self.run / 'provider-started'
        argv = dependencies.bootstrap_argv(['/usr/bin/touch', str(marker)], self.repo, self.run, env)
        result = subprocess.run(argv, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertIn('preparation_changed_source', result.stderr)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'real Seatbelt proof')
    def test_supervisor_prepares_before_provider_and_preserves_prompt(self):
        from agentos.runner.process import launch
        (self.repo / 'package.json').write_text('{"name":"fixture","version":"1.0.0"}')
        (self.repo / '.gitignore').write_text('node_modules/\n')
        self.call(['pnpm', 'install', '--lockfile-only', '--offline'])
        self.commit()
        env = {**self.env, 'AGENTOS_DEPENDENCY_PREPARATION': json.dumps({
            'projects': [['pnpm', '.']], 'network': False, 'contained': False})}
        handle = launch(run_node_id='fixture', run_dir=self.run,
            argv=['/bin/sh', '-c', 'cat'], cwd=self.repo,
            prompt='fixture prompt', environment=env, timeout_seconds=30,
            setup_artifacts=('state-root',))
        outcome = handle.wait(timeout_seconds=35)
        self.assertEqual(outcome['status'], 'succeeded', outcome)
        self.assertIn('fixture prompt', handle.paths.stdout.read_text())
        self.assertEqual(json.loads((self.run / 'dependency-control/preparation.json').read_text())['status'], 'ready')

    @unittest.skipUnless(sys.platform == 'darwin', 'real Seatbelt proof')
    def test_verification_builds_copy_and_refuses_source_write(self):
        from agentos.runner import verify
        (self.repo / 'package.json').write_text(json.dumps({'name': 'fixture', 'version': '1.0.0',
            'scripts': {'build': 'mkdir -p dist && echo built > dist/result',
                        'preview': 'mkdir -p dist-preview && echo built > dist-preview/result',
                        'bad': 'echo corrupted > source'}}))
        (self.repo / 'source').write_text('original')
        (self.repo / '.gitignore').write_text('node_modules/\ndist/\n')
        self.call(['pnpm', 'install', '--lockfile-only', '--offline'])
        self.commit()
        head = self.call(['git', 'rev-parse', 'HEAD']).strip()
        for task, succeeds in [('build', True), ('preview', True), ('bad', False)]:
            result = verify.VerificationRunner(output_root=self.run / 'verification').run(
                argv=['pnpm', task], cwd=self.repo, base_commit=head, head_commit=head,
                manifest_digest='fixture', manifest={}, timeout_seconds=30)
            self.assertEqual(result.ok, succeeds, result.stdout_tail + result.stderr_tail)
            if succeeds:
                self.assertTrue(verify.validate_verification_receipt(result.receipt,
                    cwd=self.repo, argv=['pnpm', task], base_commit=head, head_commit=head,
                    evidence_root=self.run / 'verification', timeout_seconds=30))
                copy = Path(result.containment['command_worktree'])
                (copy / 'source').write_text('changed after verification')
                self.assertFalse(verify.validate_verification_receipt(result.receipt,
                    cwd=self.repo, argv=['pnpm', task], base_commit=head, head_commit=head,
                    evidence_root=self.run / 'verification', timeout_seconds=30))
        self.assertEqual((self.repo / 'source').read_text(), 'original')
        self.assertFalse((self.repo / 'dist').exists())
        self.assertFalse((self.repo / 'dist-preview').exists())
