"""Disposable checks of approval-time runtime inspection, without test imports."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import verification_readiness as readiness
from agentos.verification_preflight import _check_containment_hazards
from tests.support import git, write_gate_registry_fixture


class SystemPythonReadinessTest(unittest.TestCase):
    def test_trusted_system_packages_do_not_require_user_site_or_venv(self):
        from types import SimpleNamespace
        from agentos.runner import sandbox
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            prefix = root / 'system'
            binary = prefix / 'bin/python3'
            binary.parent.mkdir(parents=True)
            binary.touch()
            packages = prefix / 'lib/python3.14/site-packages'
            packages.mkdir(parents=True)
            (packages / 'httpx').mkdir()
            (root / 'tests').mkdir()
            (root / 'tests/test_check.py').write_text('import httpx\n')
            base = root / 'absent-user-base'
            probe = SimpleNamespace(returncode=0, stdout=f'{prefix}\n{base}\n{base}/site-packages\n', stderr='')
            with mock.patch.object(readiness.verify, '_resolve_executable', return_value=str(binary)), \
                    mock.patch.object(readiness.verify, '_SYSTEM_READ_ROOTS', (str(binary.parent),)), \
                    mock.patch.object(readiness.verify, '_MUTABLE_TOOL_ROOTS', ()), \
                    mock.patch.object(sandbox, '_run_probe', return_value=probe) as run:
                command = [['python3', '-m', 'unittest', 'tests.test_check']]
                self.assertEqual(readiness.command_findings(command, str(root)), [])
                self.assertEqual(run.call_args.args[0][:3], [str(binary), '-I', '-S'])
                (packages / 'httpx').rmdir()
                self.assertIn('httpx', readiness.command_findings(command, str(root))[0]['message'])
                with mock.patch.object(readiness.verify, '_SYSTEM_READ_ROOTS', ()):
                    run.reset_mock()
                    self.assertTrue(readiness.command_findings(command, str(root)))
                    run.assert_not_called()


class RuntimeReadinessTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'tests').mkdir()
        self.packages = self.root / 'installed'
        self.packages.mkdir()
        self.executable = str(self.root / 'python3')
        self.enterContext(mock.patch.object(readiness.verify, '_resolve_executable',
                                           return_value=self.executable))
        self.probe = self.enterContext(mock.patch.object(readiness.verify, '_python_user_dependency',
                                    return_value=(None, (self.packages,))))

    def inspect(self, *args):
        return readiness.command_findings([['python3', *args]], str(self.root))

    def test_selected_runtime_must_provide_test_framework(self):
        findings = self.inspect('-m', 'pytest', 'tests/test_future.py')
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertIn('pytest', findings[0]['message'])
        self.probe.assert_called_once_with(self.executable)
        (self.packages / 'pytest').mkdir()
        self.assertEqual(self.inspect('-m', 'pytest', 'tests/test_future.py'), [])

    def test_existing_check_dependencies_are_inspected_without_import(self):
        marker = self.root / 'must-not-exist'
        (self.root / 'tests/test_check.py').write_text(
            'import required_dependency\nfrom pathlib import Path\n'
            f'Path({str(marker)!r}).touch()\n')
        findings = self.inspect('-m', 'unittest', 'tests.test_check.Check.test_one')
        self.assertIn('required_dependency', findings[0]['message'])
        self.assertFalse(marker.exists())
        (self.packages / 'required_dependency.py').touch()
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_check'), [])
        self.assertFalse(marker.exists())

    def test_future_tests_and_optional_imports_are_not_missing_runtime(self):
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_future'), [])
        (self.root / 'tests/test_optional.py').write_text(
            'import unittest\ntry:\n import optional_missing\nexcept ImportError:\n pass\n')
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_optional'), [])

    def test_dot_path_arguments_are_not_module_names(self):
        (self.root / 'application').mkdir()
        (self.root / 'application/__init__.py').touch()
        self.assertEqual(self.inspect('-m', 'application', '--repo', '.', '--from', '..'), [])

    def test_repository_package_is_not_required_in_host_site_packages(self):
        (self.root / 'application').mkdir()
        (self.root / 'application/__init__.py').touch()
        (self.root / 'tests/test_application.py').write_text('from application import feature\n')
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_application'), [])

    def test_namespace_package_import_is_first_party(self):
        # tests/ has no __init__.py; ``from tests import x`` refused 16 modules (2026-10-30).
        (self.root / 'tests/helper.py').touch()
        (self.root / 'tests/test_shared.py').write_text('from tests import helper\n')
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_shared'), [])
        (self.root / 'requests').mkdir()
        (self.root / 'tests/test_vendor.py').write_text('import requests\n')
        self.assertIn('requests', self.inspect('-m', 'unittest', 'tests.test_vendor')[0]['message'],
                      'a directory without Python files is not a package')

    def test_foreign_test_helper_does_not_satisfy_an_application_dependency(self):
        (self.root / 'tests/required_dependency.py').touch()
        (self.root / 'tests/test_check.py').write_text('import required_dependency\n')
        findings = self.inspect('-m', 'unittest', 'tests.test_check')
        self.assertIn('required_dependency', findings[0]['message'])
        self.assertEqual(self.inspect('tests/test_check.py'), [])

    def test_module_in_a_directory_the_check_adds_to_sys_path_is_first_party(self):
        (self.root / 'tools').mkdir()
        (self.root / 'tools/slopcheck.py').touch()
        (self.root / 'tests/test_lane.py').write_text(
            'from pathlib import Path\nimport sys\nROOT = Path(__file__).resolve().parents[1]\n'
            'if str(ROOT / "tools") not in sys.path:\n    sys.path.insert(0, str(ROOT / "tools"))\n'
            'import slopcheck\nimport missing_third_party\n')
        findings = self.inspect('-m', 'unittest', 'tests.test_lane')
        self.assertEqual(len(findings), 1)
        self.assertIn('missing_third_party', findings[0]['message'])
        self.assertNotIn('slopcheck', findings[0]['message'])
        (self.root / 'tests/test_plain.py').write_text('import slopcheck\n')
        self.assertIn('slopcheck', self.inspect('-m', 'unittest', 'tests.test_plain')[0]['message'])

    def test_candidate_writing_baseline_command_is_refused(self):
        findings = self.inspect('tools/slopcheck.py', 'ratchet-baselines', '--write')
        self.assertEqual(len(findings), 1)
        self.assertIn('read-only', findings[0]['message'])
        self.assertEqual(self.inspect('tools/slopcheck.py', 'ratchet'), [])

    def test_structure_ratchet_alias_does_not_need_a_pythonpath_workaround(self):
        # The live C02 plan failed before execution because the scanner missed
        # TOOLS = ROOT / 'tools'; both real ratchet modules already set sys.path.
        (self.root / 'tools').mkdir()
        (self.root / 'tools/slopcheck.py').touch()
        source = self.root / 'tests/test_structure_ratchet.py'
        source.write_text('from pathlib import Path\nimport sys\n'
            'ROOT = Path(__file__).resolve().parents[1]\nTOOLS = ROOT / "tools"\n'
            'if str(TOOLS) not in sys.path:\n    sys.path.insert(0, str(TOOLS))\n'
            'import slopcheck\n')
        self.assertEqual(self.inspect('-m', 'unittest', 'tests.test_structure_ratchet'), [])

    def test_unexecuted_dynamic_or_external_path_additions_do_not_hide_missing_packages(self):
        (self.root / 'tools').mkdir()
        (self.root / 'tools/slopcheck.py').touch()
        header = 'from pathlib import Path\nimport sys\nROOT = Path(__file__).resolve().parents[1]\n'
        for addition in ('TOOLS = get_path("tools")\nsys.path.insert(0, str(TOOLS))\n',
                         'def unused():\n    sys.path.insert(0, str(ROOT / "tools"))\n',
                         'if False:\n    sys.path.insert(0, str(ROOT / "tools"))\n',
                         'TOOLS = ROOT / "tools"\nTOOLS = get_path()\nsys.path.append(str(TOOLS))\n',
                         'sys.path.append(str(ROOT / ".."))\n'):
            with self.subTest(addition=addition):
                (self.root / 'tests/test_path.py').write_text(header + addition + 'import slopcheck\n')
                self.assertIn('slopcheck', self.inspect('-m', 'unittest', 'tests.test_path')[0]['message'])

    def test_shell_mktemp_blocks_once_per_command(self):
        for shell in ('sh', 'bash', 'zsh'):
            for script in ('mktemp -d', 'directory="$(mktemp -d)"; mktemp -d'):
                with self.subTest(shell=shell, script=script):
                    findings = readiness.command_findings([[shell, '-c', script]], str(self.root))
                    self.assertEqual(len(findings), 1)
                    self.assertEqual(findings[0]['code'], 'mktemp_ignores_tmpdir')
                    self.assertEqual(findings[0]['severity'], 'blocking')
                    self.assertEqual(findings[0]['command_index'], 0)
                    self.assertEqual(findings[0]['message'],
                        'mktemp ignores TMPDIR on macOS and writes outside the verification sandbox; '
                        'create temporary paths with python3 -c "import tempfile; print(tempfile.mkdtemp())" instead.')

    def test_bare_mktemp_blocks_even_when_runtime_inspection_is_skipped(self):
        findings = readiness.command_findings([[], ['mktemp', '-d']], str(self.root), skip={1})
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['code'], 'mktemp_ignores_tmpdir')
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertEqual(findings[0]['command_index'], 1)

    def test_python_tempfile_does_not_block(self):
        self.assertEqual(self.inspect('-c', 'import tempfile; print(tempfile.mkdtemp())'), [])
        self.assertEqual(readiness.command_findings([['sh', '-c',
            'python3 -c "import tempfile; print(tempfile.mkdtemp())"']], str(self.root)), [])

    def test_preflight_reports_mktemp_as_blocking(self):
        from agentos.verification_preflight import preflight_verification
        write_gate_registry_fixture(self.root)
        commands = [['sh', '-c', 'mktemp -d'], ['mktemp', '-d'],
                    ['python3', '-c', 'import tempfile; print(tempfile.mkdtemp())']]
        with mock.patch.object(readiness.executor, 'plan', return_value=[]), mock.patch(
                'agentos.verification_preflight.resolve_binary', return_value=self.executable):
            findings = preflight_verification(commands, repo_root=str(self.root))
        self.assertEqual([(f['code'], f['severity'], f['command_index']) for f in findings],
                         [('mktemp_ignores_tmpdir', 'blocking', 0),
                          ('mktemp_ignores_tmpdir', 'blocking', 1)])

    def test_failed_runtime_dependency_requires_current_installation(self):
        from types import SimpleNamespace
        from agentos.failure_cause import diagnose_verification_retry
        from agentos.service import RecoveryEligibility
        candidate = 'a' * 40
        evidence = SimpleNamespace(type='Evidence', id='proof', created_at='now', payload={
            'passed': False, 'head_commit': candidate, 'observations': [{
                'argv': ['python3', '-m', 'unittest'], 'exit_code': 1,
                'stderr_tail': "ModuleNotFoundError: No module named 'RequiredPackage'"}]})
        eligible = RecoveryEligibility('retry_pipeline', 'retained candidate', retry_pipeline='eligible')
        def diagnosis():
            return diagnose_verification_retry(eligible, [(None, evidence)], head=candidate,
                                                dirty=False, repo_root=str(self.root))
        self.assertEqual(diagnosis().retry_pipeline, 'ineligible')
        (self.packages / 'RequiredPackage').mkdir()
        self.assertEqual(diagnosis().retry_pipeline, 'eligible')
        self.assertIn('now resolves', diagnosis().reason)
        evidence.payload['observations'].append({'argv': ['python3', '-m', 'unittest'],
            'exit_code': 1, 'stderr_tail': 'AssertionError: separate candidate defect'})
        self.assertEqual(diagnosis().retry_pipeline, 'ineligible')

    def test_missing_test_module_recommends_a_replan_not_a_retry(self):
        """A command that names an absent test module fails the same way on
        every retry of the unchanged candidate, so the hint is a re-plan."""
        from types import SimpleNamespace
        from agentos.failure_cause import diagnose_verification_retry
        from agentos.service import RecoveryEligibility
        (self.root / 'tests/__init__.py').touch()
        candidate = 'a' * 40
        unittest_missing = ("ImportError: Failed to import test module: test_absent\n"
                            "Traceback (most recent call last):\n"
                            "ModuleNotFoundError: No module named 'tests.test_absent'\n"
                            "FAILED (errors=1)")
        eligible = RecoveryEligibility('retry_pipeline', 'retained candidate', retry_pipeline='eligible')
        def diagnosis(stderr):
            evidence = SimpleNamespace(type='Evidence', id='proof', created_at='now', payload={
                'passed': False, 'head_commit': candidate, 'observations': [{
                    'argv': ['python3', '-m', 'unittest', 'tests.test_absent'],
                    'exit_code': 1, 'stderr_tail': stderr}]})
            return diagnose_verification_retry(eligible, [(None, evidence)], head=candidate,
                                               dirty=False, repo_root=str(self.root))
        missing = diagnosis(unittest_missing)
        self.assertEqual((missing.recommended_action, missing.retry_pipeline), ('replan', 'ineligible'))
        self.assertIn('test module that does not exist', missing.reason)
        ordinary = diagnosis('AssertionError: expected result missing\nFAILED (failures=1)')
        self.assertEqual((ordinary.recommended_action, ordinary.retry_pipeline), ('replan', 'ineligible'))
        self.assertIn('already failed its verification commands', ordinary.reason)

    def test_one_impact_added_failure_earns_exactly_one_rerun(self):
        """2026-10-30: a timing check on a busy cell could never be re-run."""
        from types import SimpleNamespace
        from agentos.failure_cause import diagnose_verification_retry
        from agentos.service import RecoveryEligibility
        candidate, added = 'a' * 40, ['python3', '-B', '-m', 'unittest', 'tests.test_history_scale']
        def evidence(name, argv):
            return SimpleNamespace(type='Evidence', id=name, created_at=name, payload={
                'passed': False, 'head_commit': candidate, 'observations': [{
                    'argv': argv, 'exit_code': 1,
                    'stderr_tail': 'AssertionError: 4.16 not less than 3.0'}]})
        impact = SimpleNamespace(type='Event', id='impact', created_at='0', payload={
            'kind': 'verification.test_impact_selected', 'added_commands': [added]})
        eligible = RecoveryEligibility('retry_pipeline', 'retained candidate', retry_pipeline='eligible')
        def diagnosis(*nodes):
            return diagnose_verification_retry(eligible, [(None, node) for node in nodes], head=candidate,
                                               dirty=False, repo_root=str(self.root))
        self.assertEqual(diagnosis(impact, evidence('1', added)).retry_pipeline, 'eligible')
        self.assertEqual(diagnosis(impact, evidence('1', added), evidence('2', added)).rejection_code,
                         'retry.verification_unchanged')
        spec_own = ['python3', '-m', 'unittest', 'tests.test_brain']
        self.assertEqual(diagnosis(impact, evidence('1', spec_own)).rejection_code,
                         'retry.verification_unchanged')
        self.assertEqual(diagnosis(evidence('1', added)).rejection_code, 'retry.verification_unchanged')

    def test_indirect_python_runtime_cannot_claim_a_dependency_was_repaired(self):
        (self.packages / 'RequiredPackage').mkdir()
        findings = readiness.command_findings([['make', 'verify']], str(self.root),
                                              required_packages=['RequiredPackage'])
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertIn('has not been rechecked', findings[0]['message'])

    def test_unavailable_or_untrusted_interpreter_is_blocking(self):
        with mock.patch.object(readiness.verify, '_resolve_executable', side_effect=OSError('untrusted')):
            findings = self.inspect('-m', 'unittest', 'tests.test_future')
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertIn('untrusted', findings[0]['message'])

    def test_native_fixture_requires_release_context(self):
        (self.root / 'tests/test_native.py').write_text('from tests.native_case import NativeCase\n')
        findings = _check_containment_hazards(
            [['python3', '-m', 'unittest', 'tests.test_native']], str(self.root))
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertIn('uncontained', findings[0]['message'])


class RedundantInstallTest(unittest.TestCase):
    """Verification must not repeat the locked, offline dependency preparation."""

    OTHER_REPO = ['sh', '-c', 'cd apps/control-center && pnpm install --frozen-lockfile '
              '--store-dir "$TMPDIR/other-repo-pnpm-store" && pnpm test']

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'apps/control-center').mkdir(parents=True)
        (self.root / 'apps/control-center/pnpm-lock.yaml').write_text('lockfileVersion: 9\n')
        (self.root / 'apps/unlocked').mkdir()
        git(self.root, 'init', '-q')
        git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'base')

    def inspect(self, *commands):
        return readiness.install_findings([list(command) for command in commands], str(self.root))

    def test_other_repository_install_with_its_own_store_blocks(self):
        findings = self.inspect(self.OTHER_REPO)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['code'], 'redundant_dependency_install')
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertIn('Remove the install step', findings[0]['message'])
        self.assertIn('fails offline', findings[0]['message'])
        from agentos.verification_preflight import preflight_verification
        codes = [f['code'] for f in preflight_verification([self.OTHER_REPO], repo_root=str(self.root))
                 if f['severity'] == 'blocking']
        self.assertIn('redundant_dependency_install', codes)

    def test_cache_variable_override_blocks(self):
        findings = self.inspect(['sh', '-c', 'cd apps/control-center && '
                                 'npm_config_store_dir=$TMPDIR/s pnpm i && pnpm test'])
        self.assertEqual(findings[0]['severity'], 'blocking')

    def test_plain_install_of_a_prepared_project_warns(self):
        findings = self.inspect(['sh', '-c', 'cd apps/control-center && pnpm install --frozen-lockfile && pnpm test'],
                                ['pnpm', '--dir', 'apps/control-center', 'install'])
        self.assertEqual([f['severity'] for f in findings], ['warning', 'warning'])
        self.assertEqual([f['command_index'] for f in findings], [0, 1])

    def test_plain_test_command_is_fine(self):
        self.assertEqual(self.inspect(['sh', '-c', 'cd apps/control-center && pnpm test'],
                                      ['pnpm', '--dir', 'apps/control-center', 'test']), [])

    def test_install_for_an_unprepared_project_is_not_flagged(self):
        self.assertEqual(self.inspect(
            ['sh', '-c', 'cd apps/unlocked && pnpm install --store-dir $TMPDIR/s && pnpm test'],
            ['sh', '-c', 'pip install --cache-dir $TMPDIR/c requests && python3 check.py']), [])

    def test_offline_declaration_for_a_prepared_project_blocks(self):
        findings = readiness.install_findings(
            [['sh', '-c', 'cd apps/control-center && pnpm test']], str(self.root), network=False)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['code'], 'dependency_preparation_needs_network')
        self.assertEqual(findings[0]['severity'], 'blocking')
        self.assertEqual(findings[0]['command_index'], 0)
        self.assertIn('network: true', findings[0]['message'])

    def test_network_true_for_a_prepared_project_is_not_flagged(self):
        findings = readiness.install_findings(
            [['sh', '-c', 'cd apps/control-center && pnpm test']], str(self.root), network=True)
        self.assertEqual(findings, [])

    def test_unneeded_network_warns_without_a_prepared_command(self):
        for commands in ([], [['python3', '-m', 'unittest']],
                         [['sh', '-c', 'cd apps/unlocked && pnpm test']]):
            with self.subTest(commands=commands):
                findings = readiness.install_findings(commands, str(self.root), network=True)
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]['code'], 'network_not_needed')
                self.assertEqual(findings[0]['severity'], 'warning')
                self.assertIn('network access no verification command needs',
                              findings[0]['message'])

    def test_network_needed_by_a_later_command_does_not_warn(self):
        findings = readiness.install_findings(
            [['python3', '-m', 'unittest'],
             ['pnpm', '--dir', 'apps/control-center', 'test']],
            str(self.root), network=True)
        self.assertEqual(findings, [])

    def test_network_false_never_reports_unneeded_network(self):
        for command in (['python3', '-m', 'unittest'],
                        ['pnpm', '--dir', 'apps/control-center', 'test']):
            with self.subTest(command=command):
                findings = readiness.install_findings([command], str(self.root), network=False)
                self.assertNotIn('network_not_needed', [item['code'] for item in findings])

    def test_network_unset_for_a_prepared_project_is_not_flagged(self):
        findings = readiness.install_findings(
            [['sh', '-c', 'cd apps/control-center && pnpm test']], str(self.root))
        self.assertEqual(findings, [])
        self.assertEqual(readiness.install_findings(
            [['sh', '-c', 'cd apps/control-center && pnpm test']], str(self.root), network=None), [])

    def test_offline_declaration_for_an_unprepared_project_is_not_flagged(self):
        findings = readiness.install_findings(
            [['sh', '-c', 'cd apps/unlocked && pnpm test']], str(self.root), network=False)
        self.assertEqual(findings, [])

    def test_preflight_reports_network_requirement_from_payload(self):
        from agentos.verification_preflight import preflight_verification
        command = ['sh', '-c', 'cd apps/control-center && pnpm test']
        blocking = [f['code'] for f in preflight_verification(
            [command], repo_root=str(self.root), payload={'network': False})
            if f['severity'] == 'blocking']
        self.assertIn('dependency_preparation_needs_network', blocking)
        allowed = [f['code'] for f in preflight_verification(
            [command], repo_root=str(self.root), payload={'network': True})
            if f['severity'] == 'blocking']
        self.assertNotIn('dependency_preparation_needs_network', allowed)


if __name__ == '__main__':
    unittest.main()


class NamingOnlyCommandTest(unittest.TestCase):
    """A read-only command may name hazardous test files without being refused."""

    def test_git_and_grep_naming_hazardous_modules_are_not_refused_but_runners_are(self):
        from agentos import verification_preflight as vp
        module = sorted(vp.NON_HERMETIC_MODULES)[0]
        path = f"tests/{module}.py"
        naming = [["git", "ls-tree", "-r", "--name-only", "a" * 40, "--", path],
                  ["grep", "-n", "def test_", path]]
        running = [["python3", "-m", "unittest", f"tests.{module}"]]
        codes = lambda commands: [row["code"] for row in vp._check_containment_hazards(commands, ".")
                                  if row.get("severity") == "blocking"]
        self.assertEqual(codes(naming), [])
        self.assertIn("non_hermetic_module", codes(running))


class DeadCheckOperationTest(unittest.TestCase):
    """A check cell that refused a finished command needs a fresh run (2026-11-04)."""

    def test_a_dead_check_points_at_retry_run_and_a_lost_machine_stays_resumable(self):
        from agentos.failure_cause import fresh_run_for_dead_check
        from agentos.service import RecoveryEligibility
        eligible = RecoveryEligibility('retry_pipeline', 'retained candidate', retry_pipeline='eligible')
        dead = fresh_run_for_dead_check(
            eligible, 'verification.check_cell_unavailable: check_cell.run_user_unenforced')
        self.assertEqual((dead.recommended_action, dead.retry_run, dead.retry_pipeline),
                         ('retry_run', 'eligible', 'ineligible'))
        self.assertEqual(dead.rejection_code, 'retry.check_operation_replays')
        for blocked in ('verification.check_cell_unavailable: check_cell.machine_lost',
                        'command_failed: AssertionError', None):
            with self.subTest(blocked=blocked):
                self.assertIs(fresh_run_for_dead_check(eligible, blocked), eligible)
        ineligible = RecoveryEligibility(None, 'parked')
        self.assertIs(fresh_run_for_dead_check(
            ineligible, 'verification.check_cell_unavailable: check_cell.run_user_unenforced'), ineligible)
