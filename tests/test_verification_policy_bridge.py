"""Verification children run under an evidence-bearing kernel boundary."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.policy import (
    ERR_SAFETY_FLOOR,
    ERR_UNKNOWN_KEY,
    REGISTRY,
    PolicyError,
    PolicyStore,
    get_bool,
    get_float,
    reset_store,
)
from agentos.runner import verify
from agentos.runner.verify import SAFE_ENV, VerificationRunner
from agentos.service import MissionService
from tests.support import git, load_scaled, wait_until
from tests.support import load_scaled as support_load_scaled


ROOT = Path(__file__).resolve().parents[1]
REQUIRE_REAL_CONTAINMENT = (
    os.environ.get("AGENTOS_REQUIRE_REAL_CONTAINMENT") == "1"
)

if REQUIRE_REAL_CONTAINMENT and (
    sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file()
):
    raise RuntimeError("required macOS Seatbelt containment is unavailable")


class DeveloperOtoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.developer = self.root / 'Developer'
        self.tool = self.developer / 'usr/bin/otool'
        self.tool.parent.mkdir(parents=True)
        self.tool.write_text('selected tool')
        self.tool.chmod(0o700)
        self.enterContext(mock.patch.object(verify.sys, 'platform', 'darwin'))
        self.enterContext(mock.patch.dict(os.environ, {'DEVELOPER_DIR': str(self.developer)}))

    def test_explicit_selection_is_checked_on_every_call(self):
        with mock.patch.object(verify, '_selected_developer_directory') as selection:
            self.assertEqual(verify._otool_binary(), str(self.tool))
            self.tool.unlink()
            self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
            selection.assert_not_called()

    def test_absent_override_uses_existing_selected_directory(self):
        with mock.patch.dict(os.environ, {'DEVELOPER_DIR': ''}), mock.patch.object(
                verify, '_selected_developer_directory', return_value=self.developer) as selection:
            self.assertEqual(verify._otool_binary(), str(self.tool))
            selection.return_value = None
            self.assertEqual(verify._otool_binary(), '/usr/bin/otool')

    def test_toolchain_and_sdk_overrides_keep_shim_selection(self):
        for key, value in (('TOOLCHAINS', 'custom'), ('TOOLCHAINS', 'default'), ('SDKROOT', '/chosen-sdk')):
            with self.subTest(key=key, value=value), mock.patch.dict(
                    os.environ, {key: value}), mock.patch.object(
                        verify, '_selected_developer_directory') as selection:
                self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
                selection.assert_not_called()

    def test_unqualified_tools_keep_shim_fallback(self):
        self.tool.chmod(0o600)
        self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
        self.tool.unlink(); self.tool.mkdir()
        self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
        self.tool.rmdir()
        outside = self.root / 'outside'; outside.write_text('outside tool'); outside.chmod(0o700)
        self.tool.symlink_to(outside)
        self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
        with mock.patch.dict(os.environ, {'DEVELOPER_DIR': 'relative/Developer'}):
            self.assertEqual(verify._otool_binary(), '/usr/bin/otool')
        with mock.patch.object(verify.sys, 'platform', 'linux'):
            self.assertEqual(verify._otool_binary(), '/usr/bin/otool')

    def test_all_dependency_probes_retain_arguments_and_failure_semantics(self):
        binary = self.root / 'binary'; binary.write_bytes(b'fixture')
        dependency = self.root / 'Cellar/formula/1/lib'; dependency.mkdir(parents=True)
        library = dependency / 'libfixture.dylib'; library.write_bytes(b'fixture')
        extensions = self.root / 'python/lib/python3.14/lib-dynload'; extensions.mkdir(parents=True)
        module = extensions / '_fixture.so'; module.write_bytes(b'fixture')
        output = f'{binary}:\n\t{library} (compatibility version 1.0.0)\n'
        with mock.patch.object(verify.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, output, '')) as run, mock.patch.dict(verify._LINKED_FORMULA_CACHE, clear=True), \
                mock.patch.object(verify, '_xcode_contents', return_value=None):
            self.assertEqual(verify._linked_formula_roots(binary, (self.root / 'Cellar',)),
                             (self.root / 'Cellar/formula/1',))
            self.assertEqual(verify._dynamic_library_roots(str(binary)), (dependency,))
            verify._loadable_runtime_resources((self.root / 'python',))
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                [str(self.tool), '-L', str(path)] for path in (binary, binary, library, module)])
            run.return_value = subprocess.CompletedProcess([], 1, '', 'existing refusal')
            self.assertEqual(verify._dynamic_library_roots(str(binary)), ())
            run.side_effect = OSError('unavailable tool')
            verify._LINKED_FORMULA_CACHE.clear()
            self.assertEqual(verify._linked_formula_roots(binary, (self.root / 'Cellar',)), ())
            with self.assertRaisesRegex(OSError, 'unavailable tool'):
                verify._dynamic_library_roots(str(binary))
            with self.assertRaisesRegex(OSError, 'unavailable tool'):
                verify._loadable_runtime_resources((self.root / 'python',))


class VerificationPolicyBridgeTests(unittest.TestCase):

    def test_venv_dependency_probe_never_runs_environment_startup_hooks(self):
        import venv
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = root / 'venv'
            venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
            packages = next((environment / 'lib').glob('python*/site-packages'))
            escaped = root / 'escaped'
            (packages / 'probe.pth').write_text(
                f'import pathlib; pathlib.Path({str(escaped)!r}).write_text("escaped")\n')
            executable = verify._resolve_executable(str(environment / 'bin/python'), ROOT)
            _, roots = verify._python_user_dependency(executable)
            self.assertEqual(executable, str(environment.resolve() / 'bin/python'))
            self.assertIn(environment.resolve(), roots)
            self.assertFalse(escaped.exists(), 'dependency discovery executed a venv startup hook')
            with self.assertRaisesRegex(OSError, 'candidate_python_environment_untrusted'):
                verify._resolve_executable(str(environment / 'bin/python'), root)

    def test_real_runner_preserves_venv_packages_and_denies_ambient_reads(self):
        import venv
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = root / 'venv'
            venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
            packages = next((environment / 'lib').glob('python*/site-packages'))
            (packages / 'agentos_venv_only_probe.py').write_text('VALUE = "venv-package-ok"\n')
            secret = root / 'outside-secret'
            secret.write_text('must remain outside the verification cell')
            source = ('import sys,pathlib,agentos_venv_only_probe as p\n'
                      'assert sys.prefix != sys.base_prefix\n'
                      f'try: pathlib.Path({str(secret)!r}).read_text()\n'
                      'except PermissionError: pass\n'
                      'else: raise AssertionError("ambient read allowed")\n'
                      'print(p.VALUE)\n')
            def check_receipt(observation, worktree, head, evidence_root, argv):
                options = dict(cwd=worktree, argv=argv, base_commit=head,
                               head_commit=head, evidence_root=evidence_root)
                self.assertTrue(verify.validate_verification_receipt(observation.receipt, **options))
                config = environment / 'pyvenv.cfg'
                config.write_text(config.read_text() + '\n# changed environment configuration\n')
                self.assertFalse(verify.validate_verification_receipt(observation.receipt, **options))
            self._assert_real_runtime_commands([
                ([str(environment / 'bin/python'), '-c', source], 'venv-package-ok')], after=check_receipt)

    def test_file_dependency_identity_binds_bytes_not_only_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            dependency = Path(temporary) / "openssl.cnf"
            dependency.write_text("one\n", encoding="utf-8")
            first = verify._dependency_identity(dependency)
            metadata = dependency.stat()
            dependency.write_text("two\n", encoding="utf-8")
            os.utime(
                dependency,
                ns=(metadata.st_atime_ns, metadata.st_mtime_ns),
            )
            second = verify._dependency_identity(dependency)
        self.assertNotEqual(first["sha256"], second["sha256"])


    def test_tree_dependency_identity_walks_again_after_a_concurrent_change(self) -> None:
        # 2026-10-29: a __pycache__ created mid-walk failed a gate check as
        # environment_missing_tool. The identity still comes from one clean walk.
        from unittest import mock
        changed = OSError("dependency directory changed while hashing: /lib/__pycache__")
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary)
            (tree / "module.py").write_text("x = 1\n", encoding="utf-8")
            clean = verify._tree_identity(tree.resolve())
            with mock.patch.object(verify, "_tree_identity", side_effect=[changed, clean]) as walk:
                self.assertEqual(verify._dependency_identity(tree), clean)
            self.assertEqual(walk.call_count, 2)
            with mock.patch.object(verify, "_tree_identity", side_effect=changed) as walk:
                with self.assertRaisesRegex(OSError, "changed while hashing"):
                    verify._dependency_identity(tree)
            self.assertEqual(walk.call_count, verify.TREE_IDENTITY_ATTEMPTS)
            with mock.patch.object(verify, "_tree_identity", side_effect=OSError("permission denied")) as walk:
                with self.assertRaisesRegex(OSError, "permission denied"):
                    verify._dependency_identity(tree)
            self.assertEqual(walk.call_count, 1)

    def test_child_environment_prefers_command_line_tools_closure(self) -> None:
        """When no explicit developer dir is passed, _child_env must use the
        CLT-preferring resolver, never the raw xcode-select choice: an
        Xcode.app DEVELOPER_DIR makes every git the verified tests spawn
        fail dlopen(libxcrun) inside the sandbox (2026-07-28: five missions
        failed verification this way)."""
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            sentinel = Path("/Library/Developer/CommandLineTools")
            with mock.patch.object(
                    verify, "_nested_developer_directory",
                    return_value=sentinel) as nested, \
                    mock.patch.object(
                        verify, "_selected_developer_directory") as raw:
                child = verify._child_env(scratch)
            nested.assert_called_once_with()
            raw.assert_not_called()
            self.assertEqual(child["DEVELOPER_DIR"], sentinel.as_posix())


    def test_reverify_scrub_preserves_python_user_dependencies(self) -> None:
        """Scratch HOME must not hide the trusted Python user site.

        The prospective merge gate is intentionally uncontained, so unlike
        VerificationRunner it has no per-command dependency probe to restore
        PYTHONUSERBASE after HOME is rebound.  This is the exact environment
        that previously made ``import cryptography`` fail only during final
        recompose-and-reverify.
        """
        verify._host_python_user_base.cache_clear()
        try:
            expected = verify._python_user_dependency(
                verify._resolve_executable("python3", ROOT),
            )[0]
            if expected is None:
                self.skipTest(
                    "host python exposes no user site (sealed verification "
                    "lane hides it behind a scratch HOME)"
                )
            with tempfile.TemporaryDirectory() as temporary:
                environment = verify.scrub_and_passthrough_env(
                    Path(temporary), worktree=ROOT,
                )
                result = subprocess.run(
                    ["python3", "-c", "import cryptography"],
                    env=environment, capture_output=True, text=True,
                    check=False,
                )
            self.assertEqual(environment.get("PYTHONUSERBASE"), expected)
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            verify._host_python_user_base.cache_clear()



    def test_bare_sibling_test_import_passes_contained_verification(
        self,
    ) -> None:
        """A lane that bare-imports a sibling test module (the
        test_service_loop-importing family: tests/test_auto_merge.py and
        nine others) must resolve exactly as tools/test_gate.py resolves
        it: PYTHONPATH carries both the worktree root and its tests/
        directory. Before the shared lane-env contract, contained
        verification's sealed child never added tests/ to PYTHONPATH, so a
        lane that passed the gate could still fail contained verification
        on this bare import alone."""
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            tests_dir = worktree / "tests"
            tests_dir.mkdir(parents=True)
            (worktree / "agentos").mkdir()
            (worktree / "agentos" / "__init__.py").touch()
            git(worktree, "init", "-b", "main")
            (tests_dir / "test_sibling_leaf.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (tests_dir / "test_bare_importer.py").write_text(
                "import unittest\n"
                "import test_sibling_leaf\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(test_sibling_leaf)\n",
                encoding="utf-8",
            )
            git(worktree, "add", "tests", "agentos")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "lane")
            head = git(worktree, "rev-parse", "HEAD")
            runner = VerificationRunner(output_root=root / "evidence")
            observation = runner.run(
                argv=[sys.executable, "-m", "unittest",
                      "tests.test_bare_importer"],
                cwd=worktree, base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                self.skipTest("outer sandbox forbids nested Seatbelt")
            self.assertTrue(observation.ok, observation.stderr_tail)


    def _assert_real_runtime_commands(
        self, commands: list[tuple[list[str], str | None]],
        *, after=None,
    ) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "candidate").write_text("proof\n", encoding="utf-8")
            (worktree / "check.js").write_text(
                "const runtimeClosure = true;\n", encoding="utf-8",
            )
            git(worktree, "add", "candidate", "check.js")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            runner = VerificationRunner(output_root=root / "evidence")
            for argv, expected in commands:
                with self.subTest(command=argv[0]):
                    observation = runner.run(
                        argv=argv, cwd=worktree, base_commit=head,
                        head_commit=head, manifest_digest="digest",
                        manifest={},
                    )
                    if (observation.exit_code == 71
                            and "sandbox_apply: Operation not permitted"
                            in observation.stderr_tail):
                        self.skipTest("outer sandbox forbids nested Seatbelt")
                    self.assertTrue(observation.ok, observation.stderr_tail)
                    if expected is not None:
                        self.assertIn(expected, observation.stdout_tail)
                    self.assertEqual(
                        observation.containment["write_roots"],
                        [observation.containment["scratch_root"]],
                    )
                    self.assertEqual(observation.containment["network"], "denied")
                    if after is not None:
                        after(observation, worktree, head, root / 'evidence', argv)
                    if expected == "python-runtime-ok":
                        read_roots = observation.containment["read_roots"]
                        read_literals = observation.containment["read_literals"]
                        sqlite = Path("/opt/homebrew/opt/sqlite")
                        if sqlite.is_dir():
                            self.assertIn(sqlite.as_posix(), read_roots)
                            self.assertNotIn("/opt/homebrew/opt", read_roots)
                        openssl_config = Path(
                            "/opt/homebrew/etc/openssl@3/openssl.cnf",
                        )
                        if openssl_config.is_file():
                            self.assertIn(
                                openssl_config.as_posix(), read_literals,
                            )
                            self.assertNotIn(
                                "/opt/homebrew/etc", read_roots,
                            )
                        developer = verify._nested_developer_directory()
                        if developer is not None:
                            self.assertIn(
                                developer.as_posix(), read_literals,
                            )
                            selected_git = developer / "usr/bin/git"
                            if selected_git.is_file():
                                self.assertIn(
                                    selected_git.as_posix(), read_literals,
                                )
                            # The WHOLE selected developer tree is the
                            # read closure: a git-core-only scope left
                            # xcrun unable to locate SDKs and the license
                            # check reading as unagreed (2026-07-31).
                            self.assertIn(
                                developer.as_posix(), read_roots,
                            )

    def test_real_runner_supports_python_and_node_runtime_closures(
        self,
    ) -> None:
        commands = [
            ([
                "python3", "-c",
                "import sqlite3, ssl, subprocess; from pathlib import Path; "
                "p=Path('/opt/homebrew/etc/openssl@3/openssl.cnf'); "
                "c=p.read_text() if p.is_file() else ''; "
                "subprocess.run(['/usr/bin/git', '--version'], check=True); "
                "print('python-runtime-ok', sqlite3.sqlite_version, "
                "ssl.OPENSSL_VERSION, len(c))",
            ], "python-runtime-ok"),
        ]
        if shutil.which("node", path=verify._child_path()):
            commands.append((["node", "--check", "check.js"], None))
        self._assert_real_runtime_commands(commands)

    def test_real_runner_runs_python_below_a_shell_wrapper(self) -> None:
        if shutil.which("python3", path=verify._child_path()) is None:
            self.skipTest("fixed child PATH provides no python3")
        self._assert_real_runtime_commands([
            (
                [
                    "/bin/sh", "-c",
                    "python3 -c 'import sqlite3, ssl; "
                    "print(\"python-runtime-ok\", sqlite3.sqlite_version, "
                    "ssl.OPENSSL_VERSION)'",
                ],
                "python-runtime-ok",
            ),
        ])

    @unittest.skipUnless(
        os.environ.get("AGENTOS_REQUIRE_XCODE_RECEIPT") == "1",
        "conditional native-surface receipt proof",
    )
    def test_real_runner_supports_xcode_runtime_closure(self) -> None:
        if not shutil.which("xcodebuild", path=verify._child_path()):
            self.skipTest("xcodebuild unavailable")
        self._assert_real_runtime_commands([
            (["xcodebuild", "-version"], "Xcode"),
        ])


    def test_first_git_diff_check_tolerates_active_index_stat_refresh(
        self,
    ) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            tracked = worktree / "tracked.py"
            tracked.write_text("value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            past = tracked.stat().st_mtime - 3600
            os.utime(tracked, (past, past))
            index = verify._git_read_roots(worktree)[0] / "index"
            index_before = (index.stat().st_ino, index.read_bytes())

            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=["/bin/sh", "-c", "git diff --check"], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                if REQUIRE_REAL_CONTAINMENT:
                    self.fail("required macOS Seatbelt profile was not applied")
                self.skipTest("outer sandbox forbids nested Seatbelt")
            self.assertTrue(observation.ok, observation.stderr_tail)
            self.assertTrue(observation.containment["applied"])
            self.assertEqual(
                observation.receipt["binding"]["git_before"],
                observation.receipt["binding"]["git_after"],
            )
            if (os.environ.get(verify.CONTAINMENT_MARKER_ENV) == "1"
                    and os.environ.get(verify.CONTAINMENT_PROFILE_ENV)
                    == verify.CONTAINMENT_PROFILE_VERSION):
                self.assertNotEqual(
                    index_before, (index.stat().st_ino, index.read_bytes()),
                )
                self.assertTrue(observation.containment["inherited"])
            else:
                self.assertNotIn("inherited", observation.containment)


    def _run_with_mid_run_handshake(self, worktree, head, evidence_root,
                                     mutate):
        """Run a verified child under real containment, waiting for it to
        signal readiness before ``mutate`` runs, and letting it exit only
        afterward. Deterministic throughout: no fixed sleep stands in for
        the wait, so there is no window for a mutation to race identity
        capture (which happens before the child is even spawned)."""
        runner = VerificationRunner(output_root=evidence_root)
        with ThreadPoolExecutor(max_workers=1) as pool:
            # The helper must be UNABLE to outlive this test: it fails fast
            # (exit 97) when TMPDIR is broken instead of touching paths that
            # can never be seen, and its wait self-expires (exit 96) after
            # ~180s. Without both, a lost handshake left the child spinning
            # forever and the pool's shutdown hung the whole gate shard
            # behind an already-raised 30s timeout (wedged shard 3, gate on
            # 5eae48a, 2026-08-10 — the trickle-CPU wedge class).
            future = pool.submit(
                runner.run,
                argv=[
                    "/bin/sh", "-c",
                    '[ -n "$TMPDIR" ] && [ -d "$TMPDIR" ] || exit 97; '
                    'touch "$TMPDIR/started" || exit 97; '
                    'n=0; while [ ! -f "$TMPDIR/proceed" ]; do '
                    '[ "$n" -ge 9000 ] && exit 96; '
                    'sleep 0.02; n=$((n+1)); done; '
                    'exit 0',
                ],
                cwd=worktree, base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            scratch = None
            try:
                # Contained-child startup is not instant: the runner
                # walks dependency closures and compiles the Seatbelt
                # profile BEFORE spawning, and on a loaded gate host that
                # setup alone crossed 30s (red on ee89087, 2026-08-10 —
                # the same wall-clock-under-load class as the day's other
                # flakes). The bound only backstops a genuinely stuck
                # runner, so give it real headroom.
                scratch = wait_until(
                    lambda: next(iter(evidence_root.glob("scratch-*")), None),
                    timeout=load_scaled(180),
                    describe=lambda: (
                        "verification scratch directory never appeared"),
                )
                started = scratch / "started"
                wait_until(
                    lambda: started.exists() or future.done(),
                    timeout=load_scaled(180),
                    describe=lambda: "verified child never signaled readiness",
                )
                # The cell points AGENTOS_STATE_ROOT at scratch/state; the
                # directory exists once the child runs (2026-09-16: a test
                # that built mkdtemp(dir=AGENTOS_STATE_ROOT) errored 27 times
                # inside mission 01M2P4G8DVPW because it was never created).
                if started.exists():
                    self.assertTrue((scratch / "state").is_dir())
                    self.assertTrue((scratch / "cache").is_dir())
                if not started.exists():
                    observation = future.result()
                    if (observation.exit_code == 71
                            and "sandbox_apply: Operation not permitted"
                            in observation.stderr_tail):
                        if REQUIRE_REAL_CONTAINMENT:
                            self.fail(
                                "required macOS Seatbelt profile was not "
                                "applied",
                            )
                        self.skipTest("outer sandbox forbids nested Seatbelt")
                    raise AssertionError(
                        "verified child exited before signaling readiness: "
                        f"{observation.stderr_tail!r}"
                    )
                mutate()
                (scratch / "proceed").touch()
                return future.result()
            finally:
                # Best-effort release on every exit path so pool shutdown
                # never waits on a child that missed its cue.
                if scratch is not None:
                    try:
                        (scratch / "proceed").touch()
                    except OSError:
                        pass


    def test_tracked_byte_tamper_mid_run_refuses_result(self) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            tracked = worktree / "tracked.py"
            tracked.write_text("value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")

            def mutate():
                tracked.write_text("value = TAMPERED\n", encoding="utf-8")

            observation = self._run_with_mid_run_handshake(
                worktree, head, root / "evidence", mutate,
            )
            self.assertEqual(observation.exit_code, 126)
            self.assertIn("bytes differ", observation.stderr_tail)

    def test_unrelated_ref_retarget_mid_run_is_identity_neutral(self) -> None:
        """A ref this candidate run cannot itself affect — here, a
        different branch sharing this repository's refs, standing in for a
        sibling agentos/* worktree or an origin/main fetch — moving mid-lane
        must not refuse an otherwise green result."""
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            tree = git(worktree, "rev-parse", "HEAD^{tree}")
            git(worktree, "branch", "other")
            new_commit = git(
                worktree, "commit-tree", tree, "-p", head, "-m", "unrelated",
            )

            def mutate():
                git(worktree, "update-ref", "refs/heads/other", new_commit)
                git(worktree, "update-ref", "refs/remotes/origin/main",
                    new_commit)

            observation = self._run_with_mid_run_handshake(
                worktree, head, root / "evidence", mutate,
            )
            self.assertEqual(observation.exit_code, 0, observation.stderr_tail)
            self.assertTrue(observation.ok)
            self.assertEqual(
                observation.receipt["binding"]["git_before"],
                observation.receipt["binding"]["git_after"],
            )

    def test_candidate_own_branch_retarget_mid_run_refuses_result(
        self,
    ) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            tree = git(worktree, "rev-parse", "HEAD^{tree}")
            new_commit = git(
                worktree, "commit-tree", tree, "-p", head, "-m", "retarget",
            )

            def mutate():
                git(worktree, "update-ref", "refs/heads/main", new_commit)

            observation = self._run_with_mid_run_handshake(
                worktree, head, root / "evidence", mutate,
            )
            self.assertEqual(observation.exit_code, 126)
            # Retargeting the checked-out candidate branch moves HEAD
            # resolution, so the earlier HEAD-identity refusal fires with
            # its own evidence message; a non-checked-out own-ref retarget
            # surfaces through the reference-identity message instead.
            # Either way the refusal names the reference or the exact head.
            self.assertTrue(
                "candidate git reference changed" in observation.stderr_tail
                or "does not match requested verification head"
                in observation.stderr_tail,
                observation.stderr_tail)
            self.assertIn(head, observation.stderr_tail)
            self.assertIn(new_commit, observation.stderr_tail)

    def test_end_to_end_plain_commit_and_reset_churn_during_run_passes(
        self,
    ) -> None:
        """Mirrors the live false positive from run 01kzkwx8z44064509g40v2ng6c
        (Evidence ...19575NRQ): a verification suite that only committed and
        reset during its run was refused 126 after "Ran 61 tests OK" because
        the retired raw .git byte hash saw the resulting churn. Semantic
        ref-value identity must not."""
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            objects_before = git(worktree, "count-objects", "-v")

            def mutate():
                (worktree / "scratch.py").write_text(
                    "value = 2\n", encoding="utf-8")
                git(worktree, "add", "scratch.py")
                git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "throwaway")
                git(worktree, "reset", "--hard", head)

            observation = self._run_with_mid_run_handshake(
                worktree, head, root / "evidence", mutate,
            )
            self.assertNotEqual(
                objects_before, git(worktree, "count-objects", "-v"),
            )
            self.assertEqual(observation.exit_code, 0, observation.stderr_tail)
            self.assertEqual(
                observation.receipt["binding"]["git_before"],
                observation.receipt["binding"]["git_after"],
            )


    def test_real_runner_sweeps_ignored_bytecode_from_candidate(self) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / ".gitignore").write_text(
                "__pycache__/\n*.pyc\n*.pyo\n", encoding="utf-8",
            )
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8",
            )
            git(worktree, "add", ".gitignore", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            cache = worktree / "__pycache__"
            cache.mkdir()
            (cache / "tracked.cpython-313.pyc").write_bytes(
                b"\x42\x0d\x0d\x0aignored-bytecode",
            )
            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=["/bin/sh", "-c", "true"], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                self.skipTest("outer sandbox forbids nested Seatbelt")
            self.assertTrue(observation.ok, observation.stderr_tail)
            self.assertTrue(observation.containment["applied"])
            self.assertTrue(observation.containment["candidate_unchanged"])
            self.assertTrue(
                observation.receipt["binding"]["clean_after"],
            )
            self.assertEqual(git(worktree, "status", "--porcelain"), "")
            self.assertFalse(cache.exists())
            self.assertEqual(
                observation.containment["tool_cache_sweep"]["removed"],
                ["__pycache__"],
            )


    def test_real_runner_binds_cleanly_after_sweeping_generated_ios_artifacts(
        self,
    ) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "apps" / "ios").mkdir(parents=True)
            (worktree / "apps" / "ios" / "README.md").write_text(
                "native\n", encoding="utf-8")
            git(worktree, "add", "apps/ios/README.md")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            xcodeproj = worktree / "apps/ios/AgentOS.xcodeproj"
            xcodeproj.mkdir()
            (xcodeproj / "project.pbxproj").write_text(
                "generated\n", encoding="utf-8")
            build = worktree / "apps/ios/.build"
            (build / "artifacts").mkdir(parents=True)
            (build / "artifacts" / "output.o").write_bytes(b"\x00\x01")

            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=["/bin/sh", "-c", "true"], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                self.skipTest("outer sandbox forbids nested Seatbelt")
            self.assertTrue(observation.ok, observation.stderr_tail)
            self.assertTrue(observation.containment["candidate_unchanged"])
            self.assertFalse(xcodeproj.exists())
            self.assertFalse(build.exists())
            self.assertEqual(
                sorted(observation.containment["tool_cache_sweep"]["removed"]),
                ["apps/ios/.build", "apps/ios/AgentOS.xcodeproj"],
            )

    def test_real_child_cannot_receive_a_gate_deadline(self) -> None:
        if sys.platform != "darwin" or not Path(verify.SANDBOX_EXEC).is_file():
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt containment is unavailable")
            self.skipTest("requires macOS Seatbelt")
        with tempfile.TemporaryDirectory() as temporary:
            state_root = Path(temporary) / "state"
            runner = VerificationRunner(
                output_root=Path(temporary) / "evidence",
            )
            # The child must run in a checkout nothing else touches: the
            # runner's git-metadata identity check compares .git before and
            # after the probe, and concurrent gate shards running git in the
            # shared ROOT rewrite .git/index mid-probe (flaked the deploy
            # gate on 3467e49). file:// forces a fresh pack, so the clone
            # also carries no hard-link aliases for the runner to reject.
            probe_root = Path(temporary) / "probe-repo"
            subprocess.run(
                ["git", "clone", "--no-hardlinks", "--quiet", "--depth", "1",
                 f"file://{ROOT}", str(probe_root)],
                check=True, capture_output=True, timeout=120,
            )
            with mock.patch.dict(os.environ, {
                "AGENTOS_STATE_ROOT": str(state_root),
                "AGENTOS_UNRELATED_SECRET": "must-not-reach-child",
            }, clear=False):
                reset_store()
                # No CPU/wall-clock gate deadline is configured anywhere:
                # the deprecated pinned-to-zero key was retired outright
                # (agentos/policy.py), so the invariant survives as an
                # absence, not a pinned-zero read.
                self.assertNotIn("gate.wall_clock_seconds", REGISTRY)
                with self.assertRaises(PolicyError) as unknown_key:
                    get_float("gate.wall_clock_seconds")
                self.assertEqual(unknown_key.exception.code, ERR_UNKNOWN_KEY)
                self.assertIs(get_bool("gate.load_scaling"), False)
                store = PolicyStore(state_root / "policy.json")
                with self.assertRaises(PolicyError) as deadline_write:
                    store.set_value(
                        "gate.wall_clock_seconds", 37.5, "test")
                self.assertEqual(
                    deadline_write.exception.code, ERR_UNKNOWN_KEY)
                with self.assertRaises(PolicyError) as raised:
                    store.set_value("gate.load_scaling", True, "test")
                self.assertEqual(raised.exception.code, ERR_SAFETY_FLOOR)
                probe = """
import json, os, runpy
gate = runpy.run_path('tools/test_gate.py', run_name='gate_probe')
print(json.dumps({
    'base_timeout': gate['base_timeout'](),
    'load_scaling': gate['load_scaling_enabled'](),
    'path': os.environ.get('PATH'),
    'locale': os.environ.get('LC_ALL'),
    'git_prompt': os.environ.get('GIT_TERMINAL_PROMPT'),
    'unrelated': os.environ.get('AGENTOS_UNRELATED_SECRET'),
}))
"""
                with mock.patch.object(
                    verify, "_tracked_worktree_identity",
                    return_value="sha256:candidate",
                ):
                    observation = runner.run(
                        argv=[sys.executable, "-c", probe], cwd=probe_root,
                        base_commit=git(probe_root, "rev-parse", "HEAD"),
                        head_commit=git(probe_root, "rev-parse", "HEAD"),
                        manifest_digest="digest", manifest={},
                    )
            reset_store()
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                if REQUIRE_REAL_CONTAINMENT:
                    self.fail("required macOS Seatbelt profile was not applied")
                self.skipTest("outer sandbox forbids nested Seatbelt")
            self.assertTrue(observation.ok, observation.stderr_tail)
            observed = json.loads(observation.stdout_tail)
            self.assertEqual(observed["base_timeout"], 0.0)
            self.assertIs(observed["load_scaling"], False)
            self.assertEqual(observed["path"], verify._child_path())
            self.assertEqual(observed["locale"], SAFE_ENV["LC_ALL"])
            self.assertEqual(
                observed["git_prompt"], SAFE_ENV["GIT_TERMINAL_PROMPT"])
            self.assertIsNone(observed["unrelated"])
@unittest.skipUnless(
    sys.platform == "darwin" and Path(verify.SANDBOX_EXEC).is_file(),
    "requires macOS Seatbelt",
)
class VerificationContainmentIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        probe = subprocess.run(
            [
                verify.SANDBOX_EXEC,
                "-p",
                "(version 1)(allow default)",
                "/usr/bin/true",
            ],
            capture_output=True,
            text=True,
        )
        if (probe.returncode == 71
                and "sandbox_apply: Operation not permitted" in probe.stderr):
            if REQUIRE_REAL_CONTAINMENT:
                self.fail("required macOS Seatbelt profile was not applied")
            self.skipTest("outer sandbox forbids nested Seatbelt")
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.worktree, self.scratch = root / "worktree", root / "scratch"
        self.outside = root / "outside"
        self.git_dir = root / "linked-git"
        self.worktree.mkdir()
        self.scratch.mkdir()
        self.outside.mkdir()
        self.git_dir.mkdir()
        self.git_marker = self.worktree / ".git"
        self.git_marker.write_text(
            f"gitdir: {self.git_dir}\n", encoding="utf-8",
        )
        self.profile = root / "verification.sbpl"
        xcode = verify._xcode_contents()
        # Match the runner's content-bound target, not a launcher venv symlink.
        self.python = verify._resolve_executable(sys.executable, self.worktree)
        _, dependency_roots = verify._python_user_dependency(self.python)
        runtime_files, runtime_roots, runtime_literals = (
            verify._loadable_runtime_resources(dependency_roots)
        )
        dependency_roots = tuple(dict.fromkeys((
            *dependency_roots, *runtime_files,
        )))
        profile, _ = verify._containment_profile(
            worktree=self.worktree,
            scratch=self.scratch,
            network=False,
            dependency_roots=dependency_roots,
            extra_read_roots=(xcode,) if xcode is not None else (),
            runtime_read_roots=runtime_roots,
            runtime_read_literals=runtime_literals,
        )
        self.profile.write_text(profile, encoding="utf-8")
    def tearDown(self) -> None:
        if hasattr(self, "temporary"):
            self.temporary.cleanup()
    def run_contained(self, argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [verify.SANDBOX_EXEC, "-f", str(self.profile), *argv],
            cwd=self.worktree,
            env=verify._child_env(self.scratch),
            capture_output=True,
            text=True,
        )
    def test_real_profile_allows_candidate_and_denies_outside_and_socket(self) -> None:
        source = self.worktree / "source"
        source.write_text("candidate", encoding="utf-8")
        allowed = self.run_contained([
            "/bin/sh",
            "-c",
            f"/bin/cat {source} > {self.scratch / 'copy'}",
        ])
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual((self.scratch / "copy").read_text(), "candidate")
        candidate_write = self.run_contained([
            "/usr/bin/touch", str(self.worktree / "generated"),
        ])
        self.assertNotEqual(candidate_write.returncode, 0)
        self.assertFalse((self.worktree / "generated").exists())
        developer = verify._selected_developer_directory()
        git_executable = (
            developer / "usr/bin/git"
            if developer is not None else Path("/usr/bin/git")
        )
        git_probe = self.run_contained(
            [git_executable.as_posix(), "--version"])
        self.assertEqual(git_probe.returncode, 0, git_probe.stderr)
        # xcrun hard-requires writing xcrun_db-* files to the per-user
        # darwin temp dir (empirical 2026-07-31: without it every git shim
        # call spews "couldn't create cache file" stderr, which the strict
        # worktree inspector turns into a dead mission). The profile
        # allows exactly that anchored pattern; the property that matters
        # — candidate code cannot touch ambient host-user temp files —
        # is asserted with a non-cache name, which stays denied.
        darwin_dirs = verify._darwin_user_dirs()
        self.assertTrue(darwin_dirs)
        cache_name = darwin_dirs[0] / "xcrun_db-AgentOSProof"
        self.addCleanup(cache_name.unlink, missing_ok=True)
        cache_write = self.run_contained([
            "/bin/sh", "-c", f"echo cache > {cache_name}",
        ])
        self.assertEqual(cache_write.returncode, 0, cache_write.stderr)
        forged_ambient = darwin_dirs[0] / "agentos-forged-proof"
        self.addCleanup(forged_ambient.unlink, missing_ok=True)
        ambient_write = self.run_contained([
            "/bin/sh", "-c", f"echo attacker > {forged_ambient}",
        ])
        self.assertNotEqual(ambient_write.returncode, 0)
        self.assertFalse(forged_ambient.exists())
        git_ambient_write = self.run_contained([
            "/usr/bin/git", "config", "--file", str(forged_ambient),
            "attacker.value", "true",
        ])
        self.assertNotEqual(git_ambient_write.returncode, 0)
        secret = self.outside / "secret"
        secret.write_text("ambient", encoding="utf-8")
        read = self.run_contained(["/bin/cat", str(secret)])
        self.assertNotEqual(read.returncode, 0)
        self.assertNotIn("ambient", read.stdout)
        escaped = self.outside / "escaped"
        write = self.run_contained(["/usr/bin/touch", str(escaped)])
        self.assertNotEqual(write.returncode, 0)
        self.assertFalse(escaped.exists())
        original_marker = self.git_marker.read_bytes()
        git_marker_write = self.run_contained([
            "/bin/sh", "-c", "echo attacker > .git || true",
        ])
        self.assertEqual(git_marker_write.returncode, 0, git_marker_write.stderr)
        self.assertEqual(self.git_marker.read_bytes(), original_marker)
        git_dir_write = self.run_contained([
            "/bin/sh", "-c",
            f"/usr/bin/touch {self.git_dir / 'attacker'} || true",
        ])
        self.assertEqual(git_dir_write.returncode, 0, git_dir_write.stderr)
        self.assertFalse((self.git_dir / "attacker").exists())
        protected = self.git_dir / "HEAD"
        protected.write_text("protected\n", encoding="utf-8")
        alias_write = self.run_contained([
            "/bin/sh", "-c",
            f"/bin/ln {protected} {self.scratch / 'alias'} 2>/dev/null && "
            f"echo attacker > {self.scratch / 'alias'} || true",
        ])
        self.assertEqual(alias_write.returncode, 0, alias_write.stderr)
        self.assertEqual(protected.read_text(), "protected\n")
        socket_probe = (
            # External egress must die at the syscall (EPERM/EACCES); the
            # TEST-NET address never routes, so success here means the deny
            # rule is gone. Loopback is deliberately allowed so verification
            # can exercise the repository's own HTTP servers.
            "import socket,sys\n"
            "srv=socket.socket(); srv.bind(('127.0.0.1',0)); srv.listen(1)\n"
            "c=socket.socket(); c.connect(srv.getsockname())\n"
            "accepted,_=srv.accept(); c.sendall(b'ping')\n"
            "assert accepted.recv(4)==b'ping'; accepted.sendall(b'pong')\n"
            "assert c.recv(4)==b'pong'\n"
            "import http.server,threading,urllib.request\n"
            "httpd=http.server.ThreadingHTTPServer(('127.0.0.1',0),"
            "http.server.SimpleHTTPRequestHandler)\n"
            "thread=threading.Thread(target=httpd.serve_forever,daemon=True)\n"
            "thread.start()\n"
            "try:\n"
            " response=urllib.request.urlopen('http://127.0.0.1:'"
            "+str(httpd.server_port)+'/source',timeout=2)\n"
            " assert response.read()==b'candidate'\n"
            "finally:\n"
            " httpd.shutdown();httpd.server_close();thread.join(timeout=2)\n"
            f"unix_path={str(self.scratch / 'ipc.sock')!r}\n"
            "unix_server=socket.socket(socket.AF_UNIX)\n"
            "unix_server.bind(unix_path);unix_server.listen(1)\n"
            "unix_client=socket.socket(socket.AF_UNIX)\n"
            "unix_client.connect(unix_path)\n"
            "unix_accepted,_=unix_server.accept()\n"
            "unix_client.sendall(b'local')\n"
            "assert unix_accepted.recv(5)==b'local'\n"
            "unix_accepted.close();unix_client.close();unix_server.close()\n"
            "s=socket.socket()\n"
            "try: s.connect(('192.0.2.1', 9))\n"
            "except OSError as e: sys.exit(0 if e.errno in (1,13) else 2)\n"
            "sys.exit(3)\n"
        )
        network = self.run_contained([
            self.python, "-c", socket_probe,
        ])
        self.assertEqual(network.returncode, 0, network.stderr)

    def test_detached_session_inherits_filesystem_and_network_denial(self) -> None:
        escaped = self.outside / "detached-escape"
        result = self.scratch / "detached-result.json"
        probe = (
            "import json,os,socket\n"
            "if os.fork(): os._exit(0)\n"
            "os.setsid()\n"
            "write_denied=False\n"
            "try:\n"
            f" open({escaped.as_posix()!r},'w').write('escaped')\n"
            "except OSError:\n"
            " write_denied=True\n"
            "network_denied=False\n"
            "try:\n"
            " s=socket.socket();s.connect(('192.0.2.1',9))\n"
            "except OSError as exc:\n"
            " network_denied=exc.errno in (1,13)\n"
            f"open({result.as_posix()!r},'w').write(json.dumps({{"
            "'write_denied':write_denied,'network_denied':network_denied}))\n"
        )
        launched = self.run_contained([self.python, "-c", probe])
        self.assertEqual(launched.returncode, 0, launched.stderr)
        observed = json.loads(result.read_text())
        self.assertEqual(observed, {
            "write_denied": True,
            "network_denied": True,
        })
        self.assertFalse(escaped.exists())


@unittest.skipUnless(
    sys.platform == "darwin" and Path(verify.SANDBOX_EXEC).is_file(),
    "requires macOS Seatbelt",
)
class SeatbeltHostCompilationProbeTests(unittest.TestCase):
    """The host-compiler probe (agentos/runner/verify.py) validates every
    Seatbelt profile guarded contained verification could emit through the
    REAL macOS Seatbelt compiler (libsandbox's sandbox_compile_string, the
    exact entry point /usr/bin/sandbox-exec itself uses) before any lane
    command starts — not just this module's hand-rolled Python parser
    (``_compile_seatbelt_profile``), which a profile-generation defect could
    slip past undetected.
    """

    def _rig_defective_destination_list(self):
        """Reproduce the historical v2-rollback defect shape: a raw hostname
        (not "*" or "localhost") inside a ``(remote ip ...)`` clause. Rigged
        only for the destination-list matrix case's first address so the
        loopback-only case still compiles normally with the real rule."""
        real_rule = verify._seatbelt_network_rule

        def rigged(destination):
            if destination == "198.51.100.7:443":
                return (
                    '(allow network-outbound '
                    '(remote ip "api.example.test:443"))'
                )
            return real_rule(destination)

        return mock.patch.object(
            verify, "_seatbelt_network_rule", side_effect=rigged,
        )

    def _git_candidate_worktree(self, root: Path) -> tuple[Path, str]:
        worktree = root / "worktree"
        worktree.mkdir()
        git(worktree, "init", "-b", "main")
        (worktree / "tracked.py").write_text("value = 1\n", encoding="utf-8")
        git(worktree, "add", "tracked.py")
        git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "candidate")
        return worktree, git(worktree, "rev-parse", "HEAD")

    def test_valid_production_matrix_compiles_under_the_host_compiler(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            scratch = root / "scratch"
            worktree.mkdir()
            scratch.mkdir()
            matrix = verify._seatbelt_profile_matrix(worktree, scratch)
            self.assertEqual(
                set(matrix),
                {"outbound-network-denied", "loopback-only",
                 "destination-list"},
            )
            for label, profile in matrix.items():
                with self.subTest(case=label):
                    self.assertIsNone(
                        verify._host_seatbelt_compile_error(profile))
            # No exception: every representative case is accepted.
            verify._validate_seatbelt_profile_matrix(worktree, scratch)

    def test_host_compiler_rejects_prior_hostname_and_port_defect_shape(
        self,
    ) -> None:
        defect = (
            '(version 1)\n(import "system.sb")\n(allow default)\n'
            '(allow network-outbound (remote ip "api.example.test:443"))\n'
        )
        error = verify._host_seatbelt_compile_error(defect)
        self.assertIsInstance(error, str)
        self.assertTrue(error.strip())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            scratch = root / "scratch"
            worktree.mkdir()
            scratch.mkdir()
            with self._rig_defective_destination_list():
                with self.assertRaises(
                    verify.ProfileCompilationError,
                ) as raised:
                    verify._validate_seatbelt_profile_matrix(
                        worktree, scratch)
        message = str(raised.exception)
        prefix = (
            "host Seatbelt compiler rejected the "
            "'destination-list' matrix profile: "
        )
        self.assertTrue(message.startswith(prefix), message)
        self.assertTrue(message.removeprefix(prefix).strip())

    def test_matrix_defect_blocks_run_before_any_lane_command_starts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree, head = self._git_candidate_worktree(root)
            marker = root / "executed"
            with self._rig_defective_destination_list(), \
                    mock.patch.object(
                        verify, "_run_contained_process") as launch:
                observation = VerificationRunner(
                    output_root=root / "evidence",
                ).run(
                    argv=["/usr/bin/touch", str(marker)], cwd=worktree,
                    base_commit=head, head_commit=head,
                    manifest_digest="digest", manifest={},
                )
            launch.assert_not_called()
            self.assertEqual(observation.exit_code, 126)
            prefix = (
                "host Seatbelt compiler rejected the "
                "'destination-list' matrix profile: "
            )
            self.assertIn(prefix, observation.stderr_tail)
            self.assertTrue(
                observation.stderr_tail.split(prefix, 1)[1].strip())
            self.assertFalse(marker.exists())
            self.assertFalse(observation.containment["applied"])

    def test_matrix_probe_still_blocks_under_inherited_containment(
        self,
    ) -> None:
        """Even when this process already runs under a matching outer
        supervisor-tree profile (inherited containment — the nested-apply
        shortcut that skips wrapping the launch in a fresh ``sandbox-exec
        -f``), the compilation probe must still run and still block a
        defective profile: it needs no apply privilege, so nesting is never
        a reason to skip it."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree, head = self._git_candidate_worktree(root)
            with mock.patch.dict(os.environ, {
                        verify.CONTAINMENT_MARKER_ENV: "1",
                        verify.CONTAINMENT_PROFILE_ENV:
                            verify.CONTAINMENT_PROFILE_VERSION,
                    }, clear=False), \
                    self._rig_defective_destination_list(), \
                    mock.patch.object(
                        verify, "_run_contained_process") as launch:
                observation = VerificationRunner(
                    output_root=root / "evidence",
                ).run(
                    argv=["/usr/bin/true"], cwd=worktree,
                    base_commit=head, head_commit=head,
                    manifest_digest="digest", manifest={},
                )
            launch.assert_not_called()
            self.assertEqual(observation.exit_code, 126)
            self.assertIn("destination-list", observation.stderr_tail)

    def test_inherited_containment_run_still_records_matrix_evidence(
        self,
    ) -> None:
        """A valid, unrigged run under inherited containment still executes
        the probe (recorded in containment evidence) and still succeeds —
        the probe adds a fail-closed gate, not a new failure mode for
        legitimate nested verification."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree, head = self._git_candidate_worktree(root)
            with mock.patch.dict(os.environ, {
                        verify.CONTAINMENT_MARKER_ENV: "1",
                        verify.CONTAINMENT_PROFILE_ENV:
                            verify.CONTAINMENT_PROFILE_VERSION,
                    }, clear=False):
                observation = VerificationRunner(
                    output_root=root / "evidence",
                ).run(
                    argv=["/usr/bin/true"], cwd=worktree,
                    base_commit=head, head_commit=head,
                    manifest_digest="digest", manifest={},
                )
            self.assertTrue(observation.ok, observation.stderr_tail)
            self.assertTrue(observation.containment.get("inherited"))
            self.assertEqual(
                observation.containment.get("seatbelt_profile_matrix_cases"),
                ["outbound-network-denied", "loopback-only",
                 "destination-list"],
            )


class DirectoryRenumberingTest(unittest.TestCase):
    """2026-11-11: the core's overlay root renumbers directories at any time.

    104 of 457 directories under /usr/local got new inode numbers within three
    minutes with no change, and about 4% of merge gates failed on the
    before/after runtime comparison.
    """

    @staticmethod
    @contextlib.contextmanager
    def renumbered(offset):
        """Every directory answers stat with another inode number."""
        real_stat, real_lstat = Path.stat, Path.lstat

        def moved(metadata):
            if not stat.S_ISDIR(metadata.st_mode):
                return metadata
            return SimpleNamespace(**{name: getattr(metadata, name) for name in dir(metadata)
                                      if name.startswith("st_")} | {"st_ino": metadata.st_ino + offset})
        with mock.patch.object(Path, "stat", lambda self, **kw: moved(real_stat(self, **kw))), \
                mock.patch.object(Path, "lstat", lambda self: moved(real_lstat(self))):
            yield

    def tree(self, root):
        package = root / "package"
        package.mkdir()
        (package / "source.py").write_text("VALUE = 1\n")
        tool = root / "bin"
        tool.mkdir()
        (tool / "tool").write_text("#!/bin/sh\n")
        (tool / "tool").chmod(0o755)
        return package, tool

    def test_renumbered_directories_keep_every_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            package, tool = self.tree(root)
            with mock.patch.object(verify, "_child_path", return_value=tool.as_posix()):
                before = (verify._tree_identity(root), verify._path_metadata_identity(package),
                          verify._toolchain_identity())
                with self.renumbered(1000):
                    self.assertNotEqual(package.stat().st_ino, os.stat(package).st_ino)
                    after = (verify._tree_identity(root), verify._path_metadata_identity(package),
                             verify._toolchain_identity())
            self.assertEqual(after, before)
            self.assertNotIn("inode", before[1])
            self.assertIn("inode", verify._path_metadata_identity(package / "source.py"))

    def test_a_changed_or_replaced_directory_still_changes_each_identity(self):
        def identities(root, package, tool):
            with mock.patch.object(verify, "_child_path", return_value=tool.as_posix()):
                return (verify._tree_identity(root)["sha256"], verify._path_metadata_identity(package),
                        verify._toolchain_identity())
        changes = {
            "entry added": lambda package, tool: [(d / "new").write_text("x") for d in (package, tool)],
            "mode changed": lambda package, tool: [d.chmod(0o700) for d in (package, tool)],
            "replaced by an equal copy": lambda package, tool: [
                (shutil.copytree(d, d.with_name(d.name + ".copy"), copy_function=shutil.copy2),
                 shutil.copystat(d, d.with_name(d.name + ".copy")),
                 d.rename(d.with_name(d.name + ".old")),
                 d.with_name(d.name + ".copy").rename(d)) for d in (package, tool)],
        }
        for name, change in changes.items():
            with self.subTest(change=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                package, tool = self.tree(root)
                before = identities(root, package, tool)
                time.sleep(0.02)
                change(package, tool)
                after = identities(root, package, tool)
                for label, old, new in zip(("tree", "path", "toolchain"), before, after):
                    self.assertNotEqual(old, new, label)

    def test_a_directory_changed_during_the_walk_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            package, _ = self.tree(root)
            original = verify._file_digest

            def mutate(name, *metadata):
                if name.endswith("source.py"):
                    (package / "late.py").write_text("x")
                return original(name, *metadata)
            with mock.patch.object(verify, "_file_digest", side_effect=mutate), \
                    self.assertRaisesRegex(OSError, "dependency directory changed while hashing"):
                verify._tree_identity(root)


if __name__ == "__main__":
    unittest.main()
