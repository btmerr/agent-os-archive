"""Portable verification policy and candidate-identity contracts."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest import mock

from agentos import git_inspection
from agentos import spec_gate
from agentos.git_inspection import trusted_git_executable
from agentos.verification_preflight import (
    NON_HERMETIC_MODULES,
    _check_containment_hazards,
    hazardous_test_modules,
    preflight_verification,
)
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

class ReceiptGitBinaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.worktree = self.root / "candidate"
        self.worktree.mkdir()
        git(self.worktree, "init", "-b", "main")
        (self.worktree / "tracked").write_text("original\n")
        (self.worktree / ".gitignore").write_text("dist/\n")
        git(self.worktree, "add", ".")
        git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "candidate")
        self.head = git(self.worktree, "rev-parse", "HEAD")
        self.developer = self.root / "developer"
        self.binary = self.developer / "usr/bin/git"
        self.binary.parent.mkdir(parents=True)
        shutil.copy2(trusted_git_executable(), self.binary)

    def observations(self, expected_binary):
        (self.worktree / "dist").mkdir()
        (self.worktree / "dist/output").write_text("generated")
        real_run = subprocess.run
        with mock.patch.object(verify.subprocess, "run", wraps=real_run) as run:
            ignored = verify._declared_ignored(self.worktree, "dist")
            swept = verify.sweep_tool_cache_droppings(self.worktree)
            result = {
                "route": verify._git_route_identity(self.worktree),
                "reference": verify._git_reference_identity(self.worktree),
                "ignored": ignored, "swept": swept,
                "tracked": verify._tracked_worktree_identity(self.worktree, self.head),
                "head": verify._git_value(self.worktree, "rev-parse", "HEAD"),
            }
        self.assertTrue(run.call_args_list)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], expected_binary)
            self.assertEqual(call.args[0][1:1 + len(verify._GIT_CONFIG)],
                             list(verify._GIT_CONFIG))
            self.assertEqual(call.kwargs["env"], verify._trusted_git_env())
        self.assertTrue(result["ignored"])
        self.assertEqual(result["swept"], ["dist"])
        for name in ("route", "reference", "tracked"):
            self.assertTrue(result[name].startswith("sha256:"))
        self.assertEqual(result["head"], self.head)
        return result

    def test_five_receipt_probes_match_shim_and_detect_mutations(self):
        installed_developer = verify._nested_developer_directory()
        with mock.patch.object(verify, "_nested_developer_directory",
                               return_value=self.developer):
            self.assertEqual(verify._git_binary(), str(self.binary))
            self.assertEqual(verify._trusted_git_env()["DEVELOPER_DIR"], str(self.developer))
            selected = self.observations(str(self.binary))
            with mock.patch.object(verify, "_git_binary", return_value=verify._GIT), \
                    mock.patch.object(verify, "_nested_developer_directory",
                                      return_value=installed_developer):
                self.assertEqual(selected, self.observations(verify._GIT))
            for binary in (str(self.binary), verify._GIT):
                with self.subTest(binary=binary), mock.patch.object(
                        verify, "_git_binary", return_value=binary), mock.patch.object(
                            verify, "_nested_developer_directory",
                            return_value=(installed_developer if binary == verify._GIT
                                          else self.developer)):
                    tracked = self.worktree / "tracked"
                    tracked.write_text("changed\n")
                    with self.assertRaisesRegex(OSError, "tracked candidate bytes differ"):
                        verify._tracked_worktree_identity(self.worktree, self.head)
                    tracked.write_text("original\n")
                    marker = self.worktree / ".git/HEAD"
                    original = marker.read_bytes()
                    marker.write_text(self.head + "\n")
                    self.assertNotEqual(selected["route"], verify._git_route_identity(self.worktree))
                    self.assertNotEqual(selected["reference"], verify._git_reference_identity(self.worktree))
                    marker.write_bytes(original)

    def test_unqualified_selected_directory_and_no_selection_use_shim(self):
        selected = verify._nested_developer_directory()
        # Simulate a rejected executable in a real developer selection so the
        # macOS fallback shim can still resolve its installed helper tools.
        with mock.patch.object(git_inspection.os, "access", return_value=False):
            self.assertEqual(verify._git_binary(), verify._GIT)
            if selected is not None:
                self.assertEqual(verify._trusted_git_env()["DEVELOPER_DIR"], str(selected))
            self.observations(verify._GIT)
        missing = self.root / "no-git"
        missing.mkdir()
        for developer in (missing, None):
            with mock.patch.object(verify, "_nested_developer_directory", return_value=developer):
                self.assertEqual(verify._git_binary(), verify._GIT)


class VerificationPolicyBridgeTests(unittest.TestCase):
    def setUp(self):
        if sys.platform == "linux":
            self.assertTrue(Path("/.fly/api").exists(),
                            "verification integration requires a disposable Fly Machine")
            self.enterContext(mock.patch.dict(os.environ, {
                verify.VERIFICATION_CONTAINMENT_ENV: verify.MACHINE_CELL_PROVIDER,
            }))

    def test_darwin_ignores_machine_cell_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sandbox_exec = Path(temporary) / "sandbox-exec"
            sandbox_exec.write_text("seatbelt\n", encoding="utf-8")
            with mock.patch.object(verify.sys, "platform", "darwin"), \
                    mock.patch.object(
                        verify, "SANDBOX_EXEC", sandbox_exec.as_posix(),
                    ), mock.patch.dict(os.environ, {
                        verify.VERIFICATION_CONTAINMENT_ENV:
                            verify.MACHINE_CELL_PROVIDER,
                    }):
                self.assertEqual(
                    verify._containment_provider(), ("seatbelt", True),
                )

    def test_linux_refuses_without_exact_machine_cell_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "candidate").write_text("proof\n", encoding="utf-8")
            git(worktree, "add", "candidate")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            runner = VerificationRunner(output_root=root / "evidence")
            refused = (
                "verification containment unavailable; refusing to run "
                "candidate-controlled code without an OS-enforced boundary"
            )
            for value in (None, "", "machine-cell ", "MACHINE-CELL"):
                with self.subTest(value=value), mock.patch.object(
                        verify.sys, "platform", "linux"), mock.patch.dict(
                            os.environ, {}, clear=False,
                        ), mock.patch.object(
                            verify, "_compile_seatbelt_profile",
                            side_effect=AssertionError(
                                "Linux must not compile a Seatbelt profile",
                            ),
                        ):
                    if value is None:
                        os.environ.pop(
                            verify.VERIFICATION_CONTAINMENT_ENV, None,
                        )
                    else:
                        os.environ[
                            verify.VERIFICATION_CONTAINMENT_ENV
                        ] = value
                    observation = runner.run(
                        argv=["/bin/true"], cwd=worktree,
                        base_commit=head, head_commit=head,
                        manifest_digest="digest", manifest={},
                    )
                self.assertEqual(observation.exit_code, 126)
                self.assertEqual(observation.stderr_tail, refused)
                self.assertEqual(
                    observation.containment["provider"], "unavailable",
                )

    def test_direct_cellar_openssl_config_accepts_only_canonical_roots(
        self,
    ) -> None:
        self.assertEqual(
            verify._direct_homebrew_openssl_config(Path(
                "/opt/homebrew/Cellar/openssl@3/3.6.3/lib",
            )),
            Path("/opt/homebrew/etc/openssl@3/openssl.cnf"),
        )
        self.assertEqual(
            verify._direct_homebrew_openssl_config(Path(
                "/usr/local/Cellar/openssl/3.4.2/lib",
            )),
            Path("/usr/local/etc/openssl/openssl.cnf"),
        )
        rejected = (
            "/tmp/opt/homebrew/Cellar/openssl@3/3.6.3/lib",
            "/opt/homebrewish/Cellar/openssl@3/3.6.3/lib",
            "/opt/homebrew/Cellarish/openssl@3/3.6.3/lib",
            "/opt/homebrew/Cellar/openssl-evil/1.0/lib",
            "/opt/homebrew/Cellar/openssl@3/3.6.3/../../escape",
            "/usr/local/Cellar/openssl@/1.0/lib",
            "opt/homebrew/Cellar/openssl@3/3.6.3/lib",
        )
        for root in rejected:
            with self.subTest(root=root):
                self.assertIsNone(
                    verify._direct_homebrew_openssl_config(Path(root)),
                )



    def test_child_environment_routes_xcrun_cache_to_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            developer = verify._nested_developer_directory()
            child = verify._child_env(
                scratch, developer_directory=developer,
            )
            self.assertEqual(
                child["xcrun_db"],
                str(scratch / "xcrun_db"),
            )
            self.assertEqual(child["xcrun_nocache"], "1")
            self.assertEqual(
                child["PYTHONPYCACHEPREFIX"],
                str(scratch / "python-cache"),
            )
            if developer is not None:
                self.assertEqual(child["DEVELOPER_DIR"], str(developer))

    def test_explicit_py_compile_writes_only_to_verification_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = root / "candidate"
            scratch = root / "scratch"
            candidate.mkdir()
            scratch.mkdir()
            source = candidate / "check.py"
            source.write_text("value = 1\n", encoding="utf-8")

            result = subprocess.run(
                [sys.executable, "-m", "py_compile", str(source)],
                env=verify._child_env(scratch),
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((candidate / "__pycache__").exists())
            self.assertTrue(any(
                path.name.startswith("check.") and path.suffix == ".pyc"
                for path in (scratch / "python-cache").rglob("*.pyc")
            ))

    def test_git_environment_selects_receipt_bound_developer_tools(self) -> None:
        developer = Path("/Library/Developer/CommandLineTools")
        with (
            mock.patch.object(
                verify, "_nested_developer_directory", return_value=developer,
            ),
            mock.patch.dict(
                os.environ, {"DEVELOPER_DIR": "/tmp/untrusted-developer"},
            ),
        ):
            environment = verify._trusted_git_env()
        self.assertEqual(environment["DEVELOPER_DIR"], str(developer))
        self.assertEqual(environment["xcrun_nocache"], "1")
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], "/dev/null")

    def test_uv_dependencies_are_staged_in_scratch_and_bound_to_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            scratch = root / "scratch"
            state_root = root / "state"
            cache = state_root / "verification-dependencies" / "uv" / "cache"
            python = state_root / "verification-dependencies" / "uv" / "python"
            worktree.mkdir()
            scratch.mkdir()
            cache.mkdir(parents=True)
            python.mkdir(parents=True)
            (worktree / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            (cache / "locked-wheel").write_text("wheel\n", encoding="utf-8")
            (python / "installed-runtime").write_text(
                "python\n", encoding="utf-8",
            )

            with mock.patch.dict(
                os.environ, {"AGENTOS_STATE_ROOT": str(state_root)},
            ):
                additions, roots = verify._uv_dependency_context(
                    worktree, scratch, network=False, seed_cache=True,
                )

            self.assertEqual(
                additions["UV_PROJECT_ENVIRONMENT"],
                str(scratch / "uv-project"),
            )
            self.assertEqual(additions["UV_CACHE_DIR"], str(scratch / "uv-cache"))
            self.assertEqual(additions["UV_OFFLINE"], "1")
            self.assertEqual(additions["UV_PYTHON_DOWNLOADS"], "never")
            self.assertEqual(
                additions["UV_PYTHON_INSTALL_DIR"], str(python.resolve()),
            )
            self.assertEqual(roots, (cache.resolve(), python.resolve()))
            self.assertEqual(
                (scratch / "uv-cache" / "locked-wheel").read_text(),
                "wheel\n",
            )
            child = verify._child_env(scratch, additions=additions)
            self.assertEqual(child["RUFF_CACHE_DIR"], str(scratch / "ruff-cache"))
            self.assertEqual(child["PYTEST_ADDOPTS"], "-p no:cacheprovider")

    def test_shared_scrub_and_passthrough_helper_underlies_contained_env(
        self,
    ) -> None:
        """``_child_env`` layers sandbox-only containment facts on top of
        ``scrub_and_passthrough_env`` — the same base contract the
        prospective-merge-gate reverify child in deliver.py conforms to.
        Every key the reverify contract promises (HOME/TMPDIR bound to
        scratch so git-identity fixtures land in a throwaway tree, and
        DEVELOPER_DIR passthrough) must be byte-identical between the two,
        and the sandbox-only containment markers must stay absent from the
        shared base so an unsandboxed reverify child never claims to be
        contained."""
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            base = verify.scrub_and_passthrough_env(scratch)
            contained = verify._child_env(scratch)
        self.assertEqual(base["HOME"], scratch.as_posix())
        self.assertEqual(base["TMPDIR"], scratch.as_posix())
        for key in (
            "HOME", "TMPDIR", "PATH", "LC_ALL", "GIT_TERMINAL_PROMPT",
            "PYTHONDONTWRITEBYTECODE",
            "xcrun_db", "xcrun_nocache",
            "XDG_CACHE_HOME", "COVERAGE_FILE",
            "HYPOTHESIS_STORAGE_DIRECTORY", "MYPY_CACHE_DIR",
            "PYTHONPYCACHEPREFIX", "PYTEST_ADDOPTS", "RUFF_CACHE_DIR",
        ):
            self.assertEqual(base[key], contained[key], key)
        # PYTHONUSERBASE parity holds whenever the host python exposes a
        # user site.  Inside a sealed verification lane the scratch HOME
        # hides that site from the fresh probe while the contained child
        # inherits the outer runner's value, so the builders legitimately
        # diverge there and the parity assertion would be a false red.
        if base.get("PYTHONUSERBASE") is not None or contained.get("PYTHONUSERBASE") is None:
            self.assertEqual(
                base.get("PYTHONUSERBASE"),
                contained.get("PYTHONUSERBASE"),
                "PYTHONUSERBASE",
            )
        self.assertEqual(base.get("DEVELOPER_DIR"), contained.get("DEVELOPER_DIR"))
        for containment_only in (
            "AGENTOS_STATE_ROOT", "AGENTOS_GATE_LOAD_SCALING",
            verify.CONTAINMENT_MARKER_ENV, verify.CONTAINMENT_PROFILE_ENV,
        ):
            self.assertNotIn(containment_only, base)
            self.assertIn(containment_only, contained)


    def test_foreign_test_packages_do_not_shadow_application_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tree, scratch = root / "repo", root / "scratch"
            for directory in (tree / "src" / "strategy", tree / "tests" / "strategy", scratch):
                directory.mkdir(parents=True)
            (tree / "src" / "strategy" / "__init__.py").write_text("value = 'application'\n")
            (tree / "tests" / "strategy" / "__init__.py").write_text("value = 'test fixture'\n")
            script = "import sys; sys.path.append('src'); import strategy; print(strategy.value)"
            for builder in (verify.scrub_and_passthrough_env, verify._child_env):
                environment = builder(scratch, worktree=tree)
                result = subprocess.run([sys.executable, "-c", script], cwd=tree,
                                        env=environment, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "application")
                self.assertNotIn(str(tree / "tests"), environment["PYTHONPATH"])

    def test_gate_contained_and_reverify_pythonpath_are_identical(
        self,
    ) -> None:
        """The drift gate for the whole lane-env-contract class:
        tools/test_gate.py, contained verification's sealed child
        (``_child_env``), and the prospective-merge-gate reverify child
        (``scrub_and_passthrough_env``) must all resolve PYTHONPATH
        identically for the same tree under test, or a lane that passes
        one can silently stop passing another."""
        spec = importlib.util.spec_from_file_location(
            "test_gate_tool_bridge", ROOT / "tools" / "test_gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary)
            (tree / "agentos").mkdir()
            (tree / "agentos" / "__init__.py").touch()
            scratch = tree / "scratch"
            scratch.mkdir()
            home = tree / "home"
            home.mkdir()

            # Inspect the gate's REAL shard-env assembly (not the shared
            # helper both sides import): if tools/test_gate.py stops
            # consuming the contract or alters its final PYTHONPATH
            # assembly, these equalities go red.
            gate_env = gate.shard_environment({}, root=tree)
            contained = verify._child_env(scratch, worktree=tree)
            reverify = verify.scrub_and_passthrough_env(home, worktree=tree)

        self.assertEqual(contained["PYTHONPATH"], gate_env["PYTHONPATH"])
        self.assertEqual(reverify["PYTHONPATH"], gate_env["PYTHONPATH"])
        # Ambient PYTHONPATH may only ever APPEND after the contract:
        ambient = gate.shard_environment({"PYTHONPATH": "/ambient"}, root=tree)
        self.assertTrue(ambient["PYTHONPATH"].startswith(gate_env["PYTHONPATH"]))
        self.assertTrue(ambient["PYTHONPATH"].endswith("/ambient"))

    def test_candidate_executable_cannot_widen_ambient_read_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            executable = worktree / "candidate-tool"
            executable.write_bytes(b"candidate Mach-O placeholder")
            executable.chmod(0o755)
            with mock.patch.object(
                    verify, "_python_user_dependency",
                    return_value=(None, ())), mock.patch.object(
                        verify, "_dynamic_library_roots",
                        side_effect=AssertionError(
                            "candidate load commands must not be trusted")):
                self.assertEqual(
                    verify._command_dependencies(
                        executable.as_posix(), worktree),
                    (None, ()),
                )

    def test_tracked_identity_binds_head_and_detects_byte_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            tracked = worktree / "tracked.py"
            tracked.write_text("value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "init")
            head = git(worktree, "rev-parse", "HEAD")
            before = verify._tracked_worktree_identity(worktree, head)
            tracked.write_text("value = 2\n", encoding="utf-8")
            self.assertTrue(before.startswith("sha256:"))
            with self.assertRaisesRegex(OSError, "bytes differ"):
                verify._tracked_worktree_identity(worktree, head)
            with self.assertRaisesRegex(OSError, "does not match"):
                verify._tracked_worktree_identity(worktree, "0" * 40)

    def test_sibling_churn_and_branch_advance_are_identity_neutral(
        self,
    ) -> None:
        """Neither sibling index churn nor an advance of a DIFFERENT ref
        sharing this worktree's common dir (a sibling agentos/* worktree's
        branch, or origin/main moving underneath a fetch) can move this
        candidate's bound identity: none of those refs is one this run can
        itself affect."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            sibling = root / "sibling"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8",
            )
            (worktree / "existing.py").write_text(
                "value = 2\n", encoding="utf-8",
            )
            git(worktree, "add", "tracked.py", "existing.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            git(worktree, "worktree", "add", "-q", "-b", "sibling",
                str(sibling))
            alternate = git(worktree, "rev-parse", "HEAD:existing.py")

            before = verify._git_reference_identity(worktree)
            git(sibling, "update-index", "--cacheinfo",
                f"100644,{alternate},tracked.py")
            self.assertEqual(before, verify._git_reference_identity(worktree))

            (sibling / "extra.py").write_text(
                "value = 3\n", encoding="utf-8",
            )
            git(sibling, "add", "extra.py")
            git(sibling, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "sibling advance")
            self.assertEqual(
                before, verify._git_reference_identity(worktree),
            )

            origin_head = git(worktree, "rev-parse", "HEAD")
            git(worktree, "update-ref", "refs/remotes/origin/main",
                origin_head)
            self.assertEqual(
                before, verify._git_reference_identity(worktree),
            )
            git(worktree, "update-ref", "refs/remotes/origin/main",
                git(sibling, "rev-parse", "HEAD"))
            self.assertEqual(
                before, verify._git_reference_identity(worktree),
            )

    def test_candidate_own_branch_retarget_changes_reference_identity(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            tree = git(worktree, "rev-parse", "HEAD^{tree}")
            new_commit = git(
                worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit-tree", tree, "-p", head, "-m", "unrelated",
            )

            before_state = verify._git_reference_state(worktree)
            before = verify._hash_json(before_state)
            git(worktree, "update-ref", "refs/heads/main", new_commit)
            after_state = verify._git_reference_state(worktree)
            self.assertNotEqual(before, verify._hash_json(after_state))
            self.assertNotEqual(
                before, verify._git_reference_identity(worktree),
            )
            message = verify._describe_git_reference_change(
                before_state, after_state,
            )
            self.assertIn(head, message)
            self.assertIn(new_commit, message)
            self.assertIn("refs/heads/main", message)

    def test_active_index_size_churn_does_not_change_reference_identity(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            before = verify._git_reference_identity(worktree)
            tracked_before = verify._tracked_worktree_identity(worktree, head)
            index = verify._git_read_roots(worktree)[0] / "index"
            raw = index.read_bytes()
            body, checksum = raw[:-20], raw[-20:]
            self.assertEqual(hashlib.sha1(body).digest(), checksum)
            payload = b"semantically irrelevant optional extension"
            extension = b"ZZZZ" + struct.pack(">I", len(payload)) + payload
            enlarged = body + extension
            index.write_bytes(enlarged + hashlib.sha1(enlarged).digest())
            self.assertGreater(index.stat().st_size, len(raw))

            self.assertEqual(before, verify._git_reference_identity(worktree))
            self.assertEqual(
                tracked_before,
                verify._tracked_worktree_identity(worktree, head),
            )

    def test_active_index_semantic_change_is_rejected_before_containment(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8",
            )
            (worktree / "existing.py").write_text(
                "value = 2\n", encoding="utf-8",
            )
            git(worktree, "add", "tracked.py", "existing.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            alternate = git(worktree, "rev-parse", "HEAD:existing.py")
            # Retarget only the index entry (not the working-tree bytes) to
            # another blob. The tracked-candidate contract must still catch
            # this even though nothing Git considers "raw metadata" changed.
            git(worktree, "update-index", "--cacheinfo",
                f"100644,{alternate},tracked.py")
            with self.assertRaisesRegex(OSError, "bytes differ"):
                verify._tracked_worktree_identity(worktree, head)

            marker = root / "executed"
            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=["/usr/bin/touch", str(marker)], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            self.assertEqual(observation.exit_code, 126)
            self.assertIn(
                "cannot bind original candidate identity",
                observation.stderr_tail,
            )
            self.assertFalse(observation.containment["applied"])
            self.assertFalse(marker.exists())

    def test_candidate_hardlink_alias_is_rejected_before_secret_read(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / ".gitignore").write_text(
                "ignored/\n", encoding="utf-8",
            )
            secret = root / "ambient-secret"
            secret.write_text("MUST-NOT-LEAK\n", encoding="utf-8")
            ignored = worktree / "ignored"
            ignored.mkdir()
            alias = ignored / "alias"
            os.link(secret, alias)
            git(worktree, "add", ".gitignore")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            self.assertEqual(git(worktree, "status", "--porcelain"), "")
            head = git(worktree, "rev-parse", "HEAD")
            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=["/bin/cat", "ignored/alias"], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            self.assertEqual(observation.exit_code, 126)
            self.assertNotIn("MUST-NOT-LEAK", observation.stdout_tail)
            self.assertIn("hard-link alias", observation.stderr_tail)
            self.assertFalse(observation.containment["applied"])

    def test_git_metadata_hardlink_alias_in_scratch_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8",
            )
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            git_head_file = verify._git_read_roots(worktree)[0] / "HEAD"
            evidence = root / "evidence"
            evidence.mkdir()
            scratch = evidence / "scratch-preplanted"
            scratch.mkdir()
            os.link(git_head_file, scratch / "alias")
            with self.assertRaisesRegex(OSError, "hard-link alias"):
                verify._reject_git_metadata_hardlink_aliases(
                    worktree, writable_roots=(worktree, scratch),
                )
            # A fresh point-in-time scan, not a before/after comparison:
            # calling it again without any intervening change still refuses.
            with self.assertRaisesRegex(OSError, "hard-link alias"):
                verify._reject_git_metadata_hardlink_aliases(
                    worktree, writable_roots=(worktree, scratch),
                )
            self.assertTrue(
                verify._tracked_worktree_identity(worktree, head).startswith(
                    "sha256:",
                ),
            )

    def test_plain_commit_and_reset_churn_is_identity_neutral(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            tracked_before = verify._tracked_worktree_identity(worktree, head)
            reference_before = verify._git_reference_identity(worktree)
            self.assertTrue(verify._worktree_clean(worktree))
            objects_before = int(
                git(worktree, "count-objects", "-v").splitlines()[0].split()[1]
            )

            (worktree / "scratch.py").write_text(
                "value = 2\n", encoding="utf-8")
            git(worktree, "add", "scratch.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "throwaway")
            git(worktree, "reset", "--hard", head)

            objects_after = int(
                git(worktree, "count-objects", "-v").splitlines()[0].split()[1]
            )
            self.assertGreater(objects_after, objects_before)
            self.assertEqual(
                tracked_before,
                verify._tracked_worktree_identity(worktree, head),
            )
            self.assertEqual(
                reference_before, verify._git_reference_identity(worktree),
            )
            self.assertTrue(verify._worktree_clean(worktree))

    def test_ignored_candidate_input_is_rejected_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / ".gitignore").write_text(
                "ignored-config\n", encoding="utf-8",
            )
            marker = root / "executed"
            (worktree / "verify.py").write_text(
                "from pathlib import Path\n"
                f"Path({marker.as_posix()!r}).write_text("
                "Path('ignored-config').read_text())\n",
                encoding="utf-8",
            )
            git(worktree, "add", ".gitignore", "verify.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            (worktree / "ignored-config").write_text(
                "UNREVIEWED-INPUT\n", encoding="utf-8",
            )
            head = git(worktree, "rev-parse", "HEAD")
            observation = VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=[sys.executable, "verify.py"], cwd=worktree,
                base_commit=head, head_commit=head,
                manifest_digest="digest", manifest={},
            )
            self.assertEqual(observation.exit_code, 126)
            self.assertFalse(marker.exists())
            self.assertIn("outside exact HEAD", observation.stderr_tail)
            self.assertFalse(observation.containment["applied"])

    def test_ignored_python_bytecode_does_not_invalidate_exact_head(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / ".gitignore").write_text(
                "*.pyc\n*.pyo\n*.local\n", encoding="utf-8",
            )
            (worktree / "module.py").write_text("value = 1\n", encoding="utf-8")
            git(worktree, "add", ".gitignore", "module.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "init")
            head = git(worktree, "rev-parse", "HEAD")
            clean = verify._tracked_worktree_identity(worktree, head)
            self.assertTrue(clean.startswith("sha256:"))
            cache = worktree / "__pycache__"
            cache.mkdir()
            (cache / "module.cpython-313.pyc").write_bytes(b"\x42\x0d\x0d\x0a")
            (worktree / "legacy.pyo").write_bytes(b"legacy-bytecode")
            per_file = verify._tracked_worktree_identity(worktree, head)
            self.assertEqual(clean, per_file)
            (worktree / "settings.local").write_text(
                "UNREVIEWED\n", encoding="utf-8",
            )
            with self.assertRaisesRegex(OSError, "outside exact HEAD"):
                verify._tracked_worktree_identity(worktree, head)
            (worktree / "settings.local").unlink()
            (cache / "notes.txt").write_text("untracked\n", encoding="utf-8")
            with self.assertRaisesRegex(OSError, "outside exact HEAD"):
                verify._tracked_worktree_identity(worktree, head)
            (cache / "notes.txt").unlink()
            (worktree / "legacy.pyo").unlink()
            (cache / "module.cpython-313.pyc").unlink()
            (worktree / ".gitignore").write_text(
                "__pycache__/\n", encoding="utf-8",
            )
            git(worktree, "add", ".gitignore")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "ignore-cache-directory")
            collapsed_head = git(worktree, "rev-parse", "HEAD")
            collapsed_clean = verify._tracked_worktree_identity(
                worktree, collapsed_head)
            (cache / "module.cpython-313.pyc").write_bytes(b"\x42\x0d\x0d\x0a")
            collapsed = verify._tracked_worktree_identity(
                worktree, collapsed_head)
            self.assertEqual(collapsed_clean, collapsed)

    def test_worktree_content_refusal_names_offending_path_and_classification(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / "tracked.py").write_text(
                "value = 1\n", encoding="utf-8")
            git(worktree, "add", "tracked.py")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")

            (worktree / "stray.txt").write_text("oops\n", encoding="utf-8")
            with self.assertRaisesRegex(
                OSError,
                r"untracked content outside exact HEAD: stray\.txt",
            ):
                verify._tracked_worktree_identity(worktree, head)
            (worktree / "stray.txt").unlink()

            (worktree / ".gitignore").write_text(
                "ignored.txt\n", encoding="utf-8")
            git(worktree, "add", ".gitignore")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "ignore rule")
            head = git(worktree, "rev-parse", "HEAD")
            (worktree / "ignored.txt").write_text("oops\n", encoding="utf-8")
            with self.assertRaisesRegex(
                OSError,
                r"ignored content outside exact HEAD: ignored\.txt",
            ):
                verify._tracked_worktree_identity(worktree, head)
            (worktree / "ignored.txt").unlink()

            (worktree / "tracked.py").write_text(
                "value = 1\nplus a tracked edit\n", encoding="utf-8")
            with self.assertRaisesRegex(
                OSError,
                r"tracked candidate bytes differ from HEAD: tracked\.py",
            ):
                verify._tracked_worktree_identity(worktree, head)

    def test_generated_ios_artifacts_are_swept_and_bind_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary)
            git(worktree, "init", "-b", "main")
            (worktree / "apps" / "ios").mkdir(parents=True)
            (worktree / "apps" / "ios" / "README.md").write_text(
                "native\n", encoding="utf-8")
            git(worktree, "add", "apps/ios/README.md")
            git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "candidate")
            head = git(worktree, "rev-parse", "HEAD")
            clean = verify._tracked_worktree_identity(worktree, head)

            xcodeproj = worktree / "apps/ios/AgentOS.xcodeproj"
            xcodeproj.mkdir()
            (xcodeproj / "project.pbxproj").write_text(
                "generated\n", encoding="utf-8")
            build = worktree / "apps/ios/.build"
            (build / "artifacts").mkdir(parents=True)
            (build / "artifacts" / "output.o").write_bytes(b"\x00\x01")

            with self.assertRaisesRegex(OSError, "outside exact HEAD"):
                verify._tracked_worktree_identity(worktree, head)

            removed = verify.sweep_tool_cache_droppings(worktree)
            self.assertEqual(
                removed, ["apps/ios/.build", "apps/ios/AgentOS.xcodeproj"],
            )
            self.assertFalse(xcodeproj.exists())
            self.assertFalse(build.exists())
            self.assertEqual(
                verify._tracked_worktree_identity(worktree, head), clean,
            )

    def test_identical_concurrent_commands_have_disjoint_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(verify.sys, "platform", "linux"), \
                mock.patch.object(
                    verify, "_tracked_worktree_identity",
                    return_value="sha256:candidate",
                ):
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            runner = VerificationRunner(output_root=root / "evidence")
            kwargs = {
                "argv": [sys.executable, "-V"], "cwd": worktree,
                "base_commit": "base", "head_commit": "head",
                "manifest_digest": "digest", "manifest": {},
            }
            with ThreadPoolExecutor(max_workers=2) as pool:
                observations = list(pool.map(lambda _: runner.run(**kwargs), range(2)))
            self.assertNotEqual(observations[0].stdout_path,
                                observations[1].stdout_path)
            self.assertNotEqual(observations[0].containment["scratch_root"],
                                observations[1].containment["scratch_root"])

    def test_expected_duration_does_not_terminate_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = verify._run_contained_process(
                [sys.executable, "-c", "import time; time.sleep(.05)"],
                cwd=Path(temporary), env={"PATH": "/usr/bin:/bin"},
                timeout=0.001,
            )
            self.assertEqual((result[0], result[3]), (0, False))


class ToolchainIdentitySizeTest(unittest.TestCase):
    """The toolchain snapshot is recorded twice per observation and ten
    observations land in one Evidence node. Inlining the full executable
    listing put 229 MB into 536 Evidence nodes — the largest single cause of
    a 528 MB graph — while nothing read it and the digest already bound it."""

    def test_snapshot_is_a_digest_not_an_inlined_listing(self):
        identity = verify._toolchain_identity()
        self.assertNotIn("executables", identity)
        self.assertIn("digest", identity)
        self.assertIsInstance(identity["executable_count"], int)
        self.assertGreater(identity["executable_count"], 0)
        # Two of these are embedded per observation; keep the snapshot small
        # enough that an Evidence node cannot balloon again.
        self.assertLess(len(json.dumps(identity)), 32_000)

    def test_digest_still_changes_when_an_executable_changes(self):
        first = verify._toolchain_identity()
        with tempfile.TemporaryDirectory() as extra:
            tool = Path(extra) / "agentos-probe-tool"
            tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool.chmod(0o755)
            with mock.patch.object(
                    verify, "_child_path",
                    return_value=f"{verify._child_path()}:{extra}"):
                second = verify._toolchain_identity()
        self.assertNotEqual(first["digest"], second["digest"])
        self.assertEqual(
            second["executable_count"], first["executable_count"] + 1)


class LoopbackProfileShapeTest(unittest.TestCase):
    def test_denied_network_profile_allows_loopback_only(self):
        from agentos.runner.verify import _seatbelt_profile
        profile = _seatbelt_profile([], [], ["/scratch"], [], False)
        self.assertIn("(deny network*)", profile)
        self.assertIn('(allow network-bind (local ip "localhost:*"))', profile)
        self.assertIn('(allow network-inbound (local ip "localhost:*"))', profile)
        self.assertIn(
            '(allow network-outbound (remote ip "localhost:*"))', profile)
        self.assertIn(
            '(allow network-bind (local unix-socket (subpath "/scratch")))',
            profile,
        )
        self.assertIn(
            '(allow network-outbound (remote unix-socket '
            '(subpath "/scratch")))',
            profile,
        )
        approved = _seatbelt_profile([], [], [], [], True)
        self.assertNotIn("(deny network*)", approved)


class PredeclaredHostModuleHazardTest(unittest.TestCase):
    """The host-only planning interview module is classified by name,
    present or absent: containment rejects it in a disposable fixture
    without the file, in one with the file, and in the real checkout where
    the relocated module now exists. The original module stays out of
    that inventory."""

    HOST = "test_planning_interview_host"
    # Any ordinary contained module. tests.test_planning_interview served
    # until it moved onto the PostgreSQL fixture (2026-11-14), then
    # tests.test_spec_gate until the scan followed its NativeGraphCase import
    # through tests/factories.py (2026-11-20); a PostgreSQL-backed module is
    # a hazard off a PostgreSQL check cell.
    ORIGINAL = "test_gate_contracts"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        (self.base / "tests").mkdir()
        self.host_file = self.base / "tests" / f"{self.HOST}.py"
        self.original_file = self.base / "tests" / f"{self.ORIGINAL}.py"
        self.assertFalse(self.host_file.is_file())
        self.assertFalse(self.original_file.is_file())

    def test_inventory_names_the_future_host_module_only(self):
        self.assertIn(self.HOST, NON_HERMETIC_MODULES)
        self.assertNotIn(self.ORIGINAL, NON_HERMETIC_MODULES)
        classified = hazardous_test_modules(self.base.as_posix())
        self.assertIn(self.HOST, classified)
        self.assertNotIn(self.ORIGINAL, classified)

    def test_explicit_host_command_is_rejected_while_the_file_is_absent(self):
        command = ["python3", "-m", "unittest", f"tests.{self.HOST}", "-v"]
        hazards = _check_containment_hazards([command], self.base.as_posix())
        self.assertEqual([item["code"] for item in hazards],
                         ["non_hermetic_module"])
        self.assertEqual(hazards[0]["severity"], "blocking")
        self.assertIn(self.HOST, hazards[0]["message"])
        self.assertIn("cannot run inside contained verification",
                      hazards[0]["message"])
        self.assertNotIn(f"{self.ORIGINAL},", hazards[0]["message"])
        gated = preflight_verification(
            [command], repo_root=self.base.as_posix(),
            writable_paths=[f"tests/{self.HOST}.py"])
        blocking = [item for item in gated if item["severity"] == "blocking"]
        self.assertEqual([item["code"] for item in blocking],
                         ["non_hermetic_module"])

    def test_original_planning_interview_command_is_not_host_only(self):
        command = ["python3", "-m", "unittest", f"tests.{self.ORIGINAL}", "-v"]
        hazards = _check_containment_hazards([command], self.base.as_posix())
        self.assertEqual(hazards, [])
        gated = preflight_verification(
            [command], repo_root=self.base.as_posix())
        self.assertFalse(
            any(item["code"] == "non_hermetic_module" for item in gated))

    def test_existing_non_hermetic_rejection_still_fires_for_an_absent_file(self):
        command = ["python3", "-m", "unittest", "tests.test_apns", "-v"]
        self.assertFalse((self.base / "tests" / "test_apns.py").is_file())
        hazards = _check_containment_hazards([command], self.base.as_posix())
        self.assertEqual(
            [(item["code"], item["severity"]) for item in hazards],
            [("non_hermetic_module", "blocking")])
        self.assertIn("test_apns", hazards[0]["message"])

    def test_present_host_module_in_a_fixture_is_still_rejected(self):
        self.host_file.write_text("import unittest\n")
        self.assertTrue(self.host_file.is_file())
        classified = hazardous_test_modules(self.base.as_posix())
        self.assertIn(self.HOST, classified)
        self.assertNotIn(self.ORIGINAL, classified)
        command = ["python3", "-m", "unittest", f"tests.{self.HOST}", "-v"]
        hazards = _check_containment_hazards([command], self.base.as_posix())
        self.assertEqual(
            [(item["code"], item["severity"]) for item in hazards],
            [("non_hermetic_module", "blocking")])

    def test_host_module_exists_in_the_real_checkout_and_stays_rejected(self):
        """The relocated module is present in the real checkout now; the
        same classifier still keeps it out of contained verification."""
        self.assertTrue((ROOT / "tests" / f"{self.HOST}.py").is_file())
        classified = hazardous_test_modules(ROOT.as_posix())
        self.assertIn(self.HOST, classified)
        self.assertNotIn(self.ORIGINAL, classified)
        command = ["python3", "-m", "unittest", f"tests.{self.HOST}", "-v"]
        hazards = _check_containment_hazards([command], ROOT.as_posix())
        self.assertEqual(
            [(item["code"], item["severity"]) for item in hazards],
            [("non_hermetic_module", "blocking")])

    def test_host_defers_and_ordinary_module_still_needs_contained_proof(self):
        """With the host file present in the real checkout, readiness
        defers it to the deploy gate while an ordinary named writable
        module must still be run by a contained verification command."""
        payload = {
            "goal": "separate the host-only planning proof",
            "writable_paths": ["agentos/oracle/planner.py",
                               f"tests/{self.HOST}.py"],
            "verification_commands": [],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": str(ROOT), "base_commit": ""},
            "success_criteria": [
                f"The host-only planning interview proof is "
                f"tests.{self.HOST} and is not contained."],
        }
        coverage = spec_gate._criteria_test_coverage(payload, str(ROOT))
        self.assertEqual(coverage["status"], "passed", coverage)
        self.assertEqual(coverage["evidence"]["deferred_to_deploy_gate"],
                         [f"tests.{self.HOST}"])
        self.assertEqual(coverage["evidence"]["uncovered"], [])
        ordinary = {
            **payload,
            "writable_paths": ["agentos/oracle/planner.py",
                               f"tests/{self.ORIGINAL}.py"],
            "success_criteria": [
                f"The portable planning proof stays in "
                f"tests.{self.ORIGINAL}."],
        }
        blocked = spec_gate._criteria_test_coverage(ordinary, str(ROOT))
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["severity"], "blocking")
        self.assertEqual(blocked["evidence"]["uncovered"],
                         [f"tests.{self.ORIGINAL}"])
        self.assertEqual(blocked["evidence"]["deferred_to_deploy_gate"], [])


class LoadScaledBoundTest(unittest.TestCase):
    """Pins tests.support.load_scaled: the one home for wall bounds that
    must tolerate a loaded gate host without disabling the backstop."""

    def test_quiet_host_keeps_the_tight_bound(self):
        with mock.patch("tests.support.os.getloadavg",
                        return_value=(0.5, 0.5, 0.5)), \
                mock.patch("tests.support.os.cpu_count", return_value=10):
            self.assertEqual(support_load_scaled(30), 30.0)

    def test_loaded_host_scales_proportionally(self):
        with mock.patch("tests.support.os.getloadavg",
                        return_value=(10.0, 0.0, 0.0)), \
                mock.patch("tests.support.os.cpu_count", return_value=10):
            self.assertEqual(support_load_scaled(30), 30 * 4.0)

    def test_runaway_load_hits_the_ceiling(self):
        with mock.patch("tests.support.os.getloadavg",
                        return_value=(1000.0, 0.0, 0.0)), \
                mock.patch("tests.support.os.cpu_count", return_value=4):
            self.assertEqual(support_load_scaled(30), 300.0)

    def test_unreadable_load_falls_back_to_the_base(self):
        with mock.patch("tests.support.os.getloadavg",
                        side_effect=OSError("no loadavg")):
            self.assertEqual(support_load_scaled(30), 30.0)


if __name__ == "__main__":
    unittest.main()
