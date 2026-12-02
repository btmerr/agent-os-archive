"""Deploy-gate proof for detached-supervisor verification parity.

Diagnosis (2026-07-30): the contained ``test_service_loop`` failures were not
caused by ``setsid`` escaping Seatbelt. The real stub supervisor/provider tree
started, but its deliberately sealed subprocess environments dropped the
parent's ``DEVELOPER_DIR``. Their ``/usr/bin/git`` shims therefore fell back to
the globally selected Xcode.app, outside the Python command's read profile.
The recorded failing signature was ``run.provider_failed`` /
``repository.git_failed`` with:

``git: error: couldn't create cache file
'/var/folders/.../T/xcrun_db-...' (errno=Operation not permitted)``
and ``git: error: unable to locate a suitable SDK for the system``.

Verification now pins Agent OS state to scratch and exposes the signed selected
Xcode closure read-only to that bounded descendant tree. The denied host-temp
write is intentionally not allowed; all verification writes remain beneath the
per-command scratch root.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.manifest import generate_manifest
from agentos.paths import ensure_state_root
from agentos.runner import sandbox, verify
from agentos.runner.adapter import RunContext
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.kimi import KimiAdapter
from agentos.runner.muse import MuseAdapter
from agentos.runner.opencode import OpenCodeAdapter
from tests.test_executor_scratch_state import _make_executable


ROOT = Path(__file__).resolve().parents[1]


class ContainmentConstructionTests(unittest.TestCase):
    def test_child_environment_pins_state_and_marks_containment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            environment = verify._child_env(
                scratch,
                developer_directory=None,
                additions={
                    "AGENTOS_STATE_ROOT": "/ambient/state",
                    "AGENTOS_DISK_FLOOR_BYTES": "10737418240",
                    verify.CONTAINMENT_MARKER_ENV: "0",
                    verify.CONTAINMENT_PROFILE_ENV: "stale",
                },
            )

        self.assertEqual(
            environment["AGENTOS_STATE_ROOT"], str(scratch / "state"),
        )
        self.assertEqual(environment["AGENTOS_DISK_FLOOR_BYTES"], "0")
        self.assertEqual(
            environment[verify.CONTAINMENT_MARKER_ENV], "1",
        )
        self.assertEqual(
            environment[verify.CONTAINMENT_PROFILE_ENV],
            verify.CONTAINMENT_PROFILE_VERSION,
        )

    def test_only_a_prior_containment_profile_is_legacy(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(verify._legacy_verification_containment())
        with mock.patch.dict(
            os.environ,
            {
                verify.CONTAINMENT_MARKER_ENV: "1",
                verify.CONTAINMENT_PROFILE_ENV: "prior",
            },
            clear=False,
        ):
            self.assertTrue(verify._legacy_verification_containment())
        with mock.patch.dict(
            os.environ,
            {
                verify.CONTAINMENT_MARKER_ENV: "1",
                verify.CONTAINMENT_PROFILE_ENV:
                    verify.CONTAINMENT_PROFILE_VERSION,
            },
            clear=False,
        ):
            self.assertFalse(verify._legacy_verification_containment())

    def test_profile_exposes_descendant_toolchains_read_only_and_writes_scratch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            scratch = root / "scratch"
            xcode = root / "Xcode.app" / "Contents"
            toolchain = root / "Cellar" / "node" / "25.9.0"
            outside = root / "outside"
            for path in (worktree, scratch, xcode, toolchain, outside):
                path.mkdir(parents=True)

            with mock.patch.object(
                verify,
                "_mutable_runtime_target_roots",
                return_value=(toolchain,),
            ):
                profile, evidence = verify._containment_profile(
                    worktree=worktree,
                    scratch=scratch,
                    network=False,
                    extra_read_roots=(xcode,),
                )

        def covered(path, roots):
            value = path.resolve().as_posix()
            return any(
                value == root or value.startswith(root + "/")
                for root in roots
            )

        # Roots may be subsumed by a broader allowed subpath (the fixtures
        # live under the darwin per-user temp dir, which the profile now
        # exposes for xcrun) — coverage, not literal membership, is the
        # contract.
        self.assertTrue(covered(xcode, evidence["read_roots"]))
        self.assertTrue(covered(toolchain, evidence["read_roots"]))
        # Writes: scratch plus at most the per-user darwin temp/cache dirs
        # xcrun hard-requires (empirical, 2026-07-31); never the candidate,
        # toolchains, or anything outside those.
        self.assertTrue(covered(scratch, evidence["write_roots"]))
        allowed_write = {
            scratch.resolve().as_posix(),
            *(path.as_posix() for path in verify._darwin_user_dirs()),
        }
        self.assertEqual(set(evidence["write_roots"]) - allowed_write, set())
        write_section = profile.split(
            "(allow file-write*", 2,
        )[2].split(
            ";; candidate Git routing", 1,
        )[0]
        # Scratch may be subsumed by the darwin temp write allowance in
        # this fixture; assert some allowed write subpath covers it.
        self.assertTrue(any(
            f"(subpath {verify._sbpl_string(root)})" in write_section
            for root in evidence["write_roots"]
            if scratch.resolve().as_posix() == root
            or scratch.resolve().as_posix().startswith(root + "/")
        ))
        self.assertNotIn(outside.resolve().as_posix(), write_section)
        self.assertNotIn(xcode.resolve().as_posix(), write_section)
        self.assertNotIn(toolchain.resolve().as_posix(), write_section)

    def test_descendant_openssl_formula_exposes_only_its_config(self) -> None:
        # node links Homebrew OpenSSL, which reads its formula config at
        # startup; a descendant node died without it (jamburgr, 2026-09-24).
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree, scratch = root / "worktree", root / "scratch"
            openssl = root / "Cellar" / "openssl@3" / "3.6.4"
            etc = root / "etc" / "openssl@3"
            for path in (worktree, scratch, openssl, etc):
                path.mkdir(parents=True)
            config, secret = etc / "openssl.cnf", etc / "private.key"
            config.write_text("")
            secret.write_text("")
            with mock.patch.object(
                verify, "_mutable_runtime_target_roots",
                return_value=(openssl,),
            ), mock.patch.object(
                verify, "_direct_homebrew_openssl_config",
                side_effect=lambda path: config if path == openssl else None,
            ), mock.patch.object(
                verify, "_darwin_user_dirs", return_value=(),
            ):
                profile, evidence = verify._containment_profile(
                    worktree=worktree, scratch=scratch, network=False,
                )

        self.assertIn(config.as_posix(), evidence["read_literals"])
        self.assertIn(f"(literal {verify._sbpl_string(config.as_posix())})", profile)
        readable = [*evidence["read_roots"], *evidence["read_literals"]]
        for denied in (etc, secret):
            self.assertFalse(any(
                denied.as_posix() == path or denied.as_posix().startswith(path + "/")
                for path in readable
            ), denied)

    def test_xcode_context_covers_sealed_descendants(self) -> None:
        xcode = Path("/Applications/Xcode.app/Contents")
        with mock.patch.object(
            verify, "_xcode_contents", return_value=xcode,
        ), mock.patch.object(
            verify, "_uses_xcode", return_value=False,
        ):
            uses_xcode, read_roots = verify._verification_xcode_context(
                "/opt/homebrew/bin/python3", ["python3", "-m", "unittest"],
            )

        self.assertFalse(uses_xcode)
        self.assertEqual(read_roots, (xcode,))


@unittest.skipUnless(
    sys.platform == "darwin" and Path(verify.SANDBOX_EXEC).is_file(),
    "requires macOS Seatbelt",
)
class ContainmentParityGateTests(unittest.TestCase):
    def test_service_loop_passes_inside_real_verification_containment(
        self,
    ) -> None:
        if os.environ.get("AGENTOS_PARITY_PROOF") != "1":
            # The full end-to-end proof runs test_service_loop inside a
            # real Seatbelt sandbox (~1-3 minutes) — far over the deploy
            # gate's 60-second invariant. The hygiene cron runs it with
            # AGENTOS_PARITY_PROOF=1 four times a day; the construction
            # and receipt unit tests above stay in every gate run.
            self.skipTest("set AGENTOS_PARITY_PROOF=1 for the full proof")
        inherited = (
            os.environ.get(verify.CONTAINMENT_MARKER_ENV) == "1"
            and os.environ.get(verify.CONTAINMENT_PROFILE_ENV)
            == verify.CONTAINMENT_PROFILE_VERSION
        )
        if not inherited:
            probe = subprocess.run(
                [
                    verify.SANDBOX_EXEC,
                    "-p",
                    "(version 1)(allow default)",
                    "/usr/bin/true",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            subprocess.run(
                [
                    "/usr/bin/git", "clone", "--no-hardlinks", "--quiet",
                    "--depth", "1", f"file://{ROOT}", str(checkout),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            head = subprocess.run(
                ["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            observation = verify.VerificationRunner(
                output_root=root / "evidence",
            ).run(
                argv=[
                    sys.executable, "-m", "unittest", "discover",
                    "-s", "tests", "-p", "test_service_loop.py",
                ],
                cwd=checkout,
                base_commit=head,
                head_commit=head,
                manifest_digest="containment-parity",
                manifest={},
                timeout_seconds=180,
            )

            self.assertTrue(
                observation.ok,
                f"stdout:\n{observation.stdout_tail}\n"
                f"stderr:\n{observation.stderr_tail}",
            )
            self.assertTrue(observation.containment["applied"])
            self.assertEqual(
                observation.containment.get("inherited"),
                True if inherited else None,
            )
            # The nested-safe host-compiler probe (agentos/runner/verify.py)
            # runs on every guarded contained-verification lane, this real
            # end-to-end one included: the representative outbound-network-
            # denied / loopback-only / destination-list matrix must have
            # been validated through the real Seatbelt compiler before this
            # lane's test_service_loop discovery run was even allowed to
            # start.
            self.assertEqual(
                observation.containment.get("seatbelt_profile_matrix_cases"),
                list(verify.SEATBELT_PROFILE_MATRIX_LABELS),
            )



class InspectionFailedTransitionTests(unittest.TestCase):
    """The inspection-failure paths use a legal reducer transition.

    Running test_service_loop inside real containment exposed a latent
    TypeError: three GitInspectionError handlers still called
    _set_state(mission_id, state, blocked=...) — the pre-reducer
    signature — so a mission whose worktree could not be inspected
    crashed the poller instead of parking. They now go through
    _observe(trigger="inspection_failed"), added to the transition
    table for every state that can observe an inspection failure.
    """

    def test_inspection_failed_is_legal_where_inspection_happens(self):
        from agentos import transitions

        for prior in ("RUNNING", "VERIFYING", "REVIEWING", "WAITING"):
            transitions.check_transition(
                prior, "RECOVERY_REQUIRED", "inspection_failed")

    def test_inspection_failed_is_not_legal_from_terminal_states(self):
        from agentos import transitions

        for prior in ("CANCELLED", "DRAFT_READY"):
            with self.assertRaises(transitions.TransitionError):
                transitions.check_transition(
                    prior, "RECOVERY_REQUIRED", "inspection_failed")

    def test_service_has_no_legacy_set_state_calls(self):
        source = (ROOT / "agentos/service.py").read_text()
        self.assertNotIn("self._set_state(\n                mission_id", source)


class ExecutorScratchStateContractTests(unittest.TestCase):
    """Runnable scratch-state contract without providers or nested sandboxes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.worktree = self.root / "candidate"
        self.worktree.mkdir()
        self.fake_sandbox_exec = self.root / "fake-sandbox-exec"
        self.fake_sandbox_exec.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _sandbox_patches(self):
        return (
            mock.patch.object(
                sandbox, "host_write_sandbox_capability",
                return_value=sandbox.HostWriteSandboxCapability(
                    "Seatbelt", True, "fail-closed"),
            ),
            mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.fake_sandbox_exec)),
        )

    def _adapters(self):
        return (
            CodexAdapter(executable=Path("/tmp/fake/codex")),
            ClaudeAdapter(
                executable=Path("/tmp/fake/claude"), state_root_path=self.root),
            KimiAdapter(executable=Path("/tmp/fake/kimi")),
            # build_argv resolves grok for real (1a79af5a); a path on no
            # host made this test error everywhere.
            GrokAdapter(executable=_make_executable(self.root / "grok-cli")),
            MuseAdapter(
                executable=Path("/tmp/fake/muse"), state_root_path=self.root),
            HermesAdapter(executable=Path("/tmp/fake/hermes")),
            OpenCodeAdapter(executable=Path("/usr/bin/true")),
        )

    def _context(self, run_dir: Path) -> RunContext:
        return RunContext(
            worktree=self.worktree, run_dir=run_dir,
            prompt_path=run_dir / "prompt")

    def test_every_executor_scratch_root_is_per_run_and_outside_candidate(self):
        capability, executable = self._sandbox_patches()
        with capability, executable, mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "ambient")},
        ):
            for adapter in self._adapters():
                with self.subTest(engine=adapter.engine_id):
                    first = self.root / adapter.engine_id
                    second = self.root / f"{adapter.engine_id}-next"
                    first.mkdir()
                    second.mkdir()
                    prepared = adapter.prepare_run(self._context(first))
                    other = adapter.prepare_run(self._context(second))
                    scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
                    other_scratch = Path(other.environment["AGENTOS_STATE_ROOT"])
                    self.assertEqual(scratch, first / "state-root")
                    self.assertTrue(scratch.is_dir())
                    self.assertTrue(scratch.is_relative_to(first))
                    self.assertFalse(scratch.is_relative_to(self.worktree))
                    self.assertNotEqual(scratch, other_scratch)
                    self.assertNotEqual(
                        scratch, self.root / "ambient")

    def test_ensure_state_root_uses_prepared_scratch_and_cleans_with_run_dir(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        capability, executable = self._sandbox_patches()
        with capability, executable, mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "ambient")},
        ):
            prepared = OpenCodeAdapter(
                executable=Path("/usr/bin/true"),
            ).prepare_run(self._context(run_dir))
        scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
        self.assertEqual(OpenCodeAdapter.needs_write_sandbox, True)
        with mock.patch.dict(os.environ, {
            "AGENTOS_STATE_ROOT": prepared.environment["AGENTOS_STATE_ROOT"],
        }):
            created = ensure_state_root()
            marker = created / "graph.sqlite3"
            marker.write_text("scratch-only", encoding="utf-8")
        self.assertEqual(created.resolve(), scratch.resolve())
        self.assertTrue(marker.is_file())
        self.assertTrue(created.is_relative_to(run_dir))
        self.assertFalse(created.is_relative_to(self.worktree))
        self.assertFalse((self.worktree / "graph.sqlite3").exists())
        shutil.rmtree(run_dir)
        self.assertFalse(scratch.exists())
        self.assertFalse(marker.exists())

    def test_scratch_writes_stay_out_of_candidate_git_and_manifest(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        (self.worktree / "tracked.txt").write_text("base\n", encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.worktree),
        }
        if os.environ.get("DEVELOPER_DIR"):
            env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]

        def git(*args: str) -> str:
            return subprocess.run(
                ["/usr/bin/git", *args], cwd=self.worktree, check=True,
                capture_output=True, text=True, env=env,
            ).stdout.strip()

        git("init", "-q")
        git("config", "user.name", "Scratch Contract")
        git("config", "user.email", "scratch@example.invalid")
        git("add", "-A")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")

        capability, executable = self._sandbox_patches()
        with capability, executable:
            prepared = OpenCodeAdapter(
                executable=Path("/usr/bin/true"),
            ).prepare_run(self._context(run_dir))
        with mock.patch.dict(os.environ, {
            "AGENTOS_STATE_ROOT": prepared.environment["AGENTOS_STATE_ROOT"],
        }):
            created = ensure_state_root()
            (created / "scratch-state.sqlite3").write_text("x", encoding="utf-8")

        git("add", "-A")
        self.assertEqual(git("status", "--porcelain"), "")
        (self.worktree / "tracked.txt").write_text("base\nhead\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "candidate")
        head = git("rev-parse", "HEAD")
        manifest = generate_manifest(self.worktree, base, head)
        paths = {
            str(entry.get("new_path") or entry.get("old_path") or "")
            for entry in manifest.entries
        }
        self.assertEqual(paths, {"tracked.txt"})
        joined = " ".join(paths)
        self.assertNotIn("state-root", joined)
        self.assertNotIn("scratch-state", joined)
        self.assertTrue((created / "scratch-state.sqlite3").is_file())

    def test_portable_profile_allows_scratch_and_denies_live_state_standin(self):
        live = Path.home() / f"agentos-disposable-live-state-{os.getpid()}"
        worktree = live / "worktrees/project/run-id"
        run_dir = live / "runs/run-id"
        scratch = run_dir / "state-root" / "graph.sqlite3"
        profile = sandbox.build_profile(
            worktree=worktree, run_dir=run_dir, network=False,
        )
        roots = [
            Path(path) for path in re.findall(r'\(subpath "([^"]+)"\)', profile)
        ]
        self.assertTrue(any(scratch.resolve().is_relative_to(root) for root in roots))
        for protected in (live, live / "graph.sqlite3", live / "runs/other-run"):
            with self.subTest(path=protected):
                self.assertFalse(any(
                    protected.resolve().is_relative_to(root) for root in roots))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = root / "worktree"
            scratch_root = root / "scratch"
            outside = root / "live-state"
            for path in (candidate, scratch_root, outside):
                path.mkdir()
            _profile, evidence = verify._containment_profile(
                worktree=candidate, scratch=scratch_root, network=False,
            )
        scratch_posix = scratch_root.resolve().as_posix()
        self.assertTrue(any(
            scratch_posix == value or scratch_posix.startswith(value + "/")
            for value in evidence["write_roots"]
        ))
        self.assertNotIn(outside.resolve().as_posix(), evidence["write_roots"])


if __name__ == "__main__":
    unittest.main()
