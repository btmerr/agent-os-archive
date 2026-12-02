"""Regression coverage for executor scratch-state creation across every adapter.

Every EngineAdapter.prepare_run exports AGENTOS_STATE_ROOT through
prepare_state_root (agentos/runner/adapter.py) and declares a "state-root"
setup artifact; agentos.paths.ensure_state_root is the real implementation
that resolves it. This module exercises that per-run contract end to end --
creation, reuse, separate-run isolation, cleanup, and candidate exclusion --
with synthetic executables and disposable RunContext fixtures only, never a
real provider, socket, or production state read.

tests/test_adapters.py's ScratchStateRootPrepareRunTest already covers the
broader prepare_run table (argv, environment, sandbox wrap) this module does
not repeat; this one is scoped to the scratch-state contract itself, plus a
grounded check that the tests.test_test_impact non-hermetic restriction
(agentos/verification_preflight.py's NON_HERMETIC_MODULES) stays in place --
proof of scratch-root plumbing is not proof that module is eligible to run.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import unittest
from pathlib import Path
from unittest import mock

from agentos import verification_preflight
from agentos.manifest import generate_manifest
from agentos.paths import ensure_state_root
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.kimi import KimiAdapter
from agentos.runner.muse import MuseAdapter
from agentos.runner.opencode import OpenCodeAdapter
from tests import support
# The disposable worktree/run_dir/RunContext scaffold, and its fake-sandbox
# patch, are the same shape tests/test_adapters.py's prepare_run table
# already established; reused here rather than re-declared.
from tests.test_adapters import _PrepareRunFixture

ROOT = Path(__file__).resolve().parents[1]


def _make_executable(path: Path) -> Path:
    """A synthetic, real, non-invoked executable -- resolve_executable only
    needs a real file on disk; prepare_run never actually spawns it here."""
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _adapters(root: Path) -> tuple:
    """One instance of every current executor adapter, synthetic-executable only."""
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    return (
        CodexAdapter(executable=_make_executable(bin_dir / "codex")),
        ClaudeAdapter(executable=_make_executable(bin_dir / "claude"), state_root_path=root),
        GrokAdapter(executable=_make_executable(bin_dir / "grok")),
        KimiAdapter(executable=_make_executable(bin_dir / "kimi")),
        MuseAdapter(executable=_make_executable(bin_dir / "muse"), state_root_path=root),
        HermesAdapter(executable=_make_executable(bin_dir / "hermes")),
        OpenCodeAdapter(executable=_make_executable(bin_dir / "opencode")),
    )


class EveryAdapterExportsScratchStateTest(_PrepareRunFixture):
    """Every current executor adapter's prepare_run exports AGENTOS_STATE_ROOT
    for its own run and declares the "state-root" setup artifact; the real
    ensure_state_root resolves it under the run directory, outside the
    candidate worktree, and distinct from a disposable live-state stand-in
    the ambient environment happens to name."""

    def test_prepared_environment_creates_a_missing_state_root(self):
        live_standin = self.root / "live-state-standin"
        for adapter in _adapters(self.root):
            with self.subTest(engine=adapter.engine_id):
                run_dir = self.run_dir / adapter.engine_id
                run_dir.mkdir()
                context = self.context(
                    run_dir=run_dir, prompt_path=run_dir / "prompt")
                capability_patch, exec_patch = self.available_sandbox()
                with capability_patch, exec_patch, mock.patch.dict(
                    os.environ, {"AGENTOS_STATE_ROOT": str(live_standin)},
                ):
                    prepared = adapter.prepare_run(context)
                    self.assertIn("AGENTOS_STATE_ROOT", prepared.environment)
                    self.assertIn("state-root", prepared.setup_artifacts)
                    declared = Path(prepared.environment["AGENTOS_STATE_ROOT"])
                    self.assertEqual(declared, run_dir / "state-root")
                    # Preparation creates this empty directory. Remove it so
                    # the real helper must create it, rather than reuse it.
                    for key in ('npm_config_store_dir', 'UV_CACHE_DIR', 'UV_PROJECT_ENVIRONMENT', 'npm_config_cache'):
                        self.assertTrue(Path(prepared.environment[key]).is_relative_to(run_dir))
                    shutil.rmtree(declared)
                    self.assertFalse(declared.exists())
                    with mock.patch.dict(
                        os.environ, prepared.environment,
                    ):
                        resolved = ensure_state_root()
                self.assertEqual(resolved, declared)
                self.assertTrue(resolved.is_dir())
                self.assertEqual(stat.S_IMODE(resolved.stat().st_mode), 0o700)
                self.assertTrue(resolved.is_relative_to(run_dir))
                self.assertFalse(resolved.is_relative_to(self.worktree))
                self.assertNotEqual(resolved, live_standin)
                self.assertFalse(resolved.is_relative_to(live_standin))
                # prepare_state_root never touches the ambient env value.
                self.assertFalse(live_standin.exists())


class SeparateRunsAndExistingScratchTest(_PrepareRunFixture):
    """Separate runs get separate state directories; re-preparing an existing
    scratch directory normalizes its mode without disturbing its contents."""

    def setUp(self):
        super().setUp()
        self.adapter = ClaudeAdapter(
            executable=_make_executable(self.root / "claude"),
            state_root_path=self.root)

    def _prepare(self, run_dir: Path):
        run_dir.mkdir(exist_ok=True)
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            return self.adapter.prepare_run(self.context(
                run_dir=run_dir, prompt_path=run_dir / "prompt"))

    def test_separate_runs_receive_separate_state_directories(self):
        first = Path(self._prepare(
            self.run_dir / "run-a").environment["AGENTOS_STATE_ROOT"])
        (first / "only-in-first").write_text("x")
        second = Path(self._prepare(
            self.run_dir / "run-b").environment["AGENTOS_STATE_ROOT"])
        self.assertNotEqual(first, second)
        self.assertFalse((second / 'only-in-first').exists())
        self.assertTrue((first / "only-in-first").is_file())

    def test_preparing_an_existing_scratch_directory_preserves_its_contents(self):
        run_dir = self.run_dir / "run-a"
        prepared = self._prepare(run_dir)
        scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
        (scratch / "durable-file").write_text("keep me")
        scratch.chmod(0o755)

        reprepared = self._prepare(run_dir)

        rescratch = Path(reprepared.environment["AGENTOS_STATE_ROOT"])
        self.assertEqual(scratch, rescratch)
        self.assertEqual(stat.S_IMODE(rescratch.stat().st_mode), 0o700)
        self.assertEqual((rescratch / "durable-file").read_text(), "keep me")


class DisposableCleanupTest(_PrepareRunFixture):
    """Removing a run's own directory removes only its scratch state -- the
    candidate worktree and a disposable live-state stand-in stay intact."""

    def test_cleanup_removes_run_owned_scratch_without_touching_candidate_or_live_state(self):
        adapter = HermesAdapter(executable=_make_executable(self.root / "hermes"))
        run_dir = self.run_dir / "run-a"
        run_dir.mkdir()
        prepared = adapter.prepare_run(self.context(
            run_dir=run_dir, prompt_path=run_dir / "prompt"))
        scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
        (scratch / "ephemeral").write_text("gone after cleanup")
        (self.worktree / "candidate-file.txt").write_text("keep")
        live_standin = self.root / "live-state-standin"
        live_standin.mkdir()
        (live_standin / "durable").write_text("keep too")

        shutil.rmtree(run_dir)

        self.assertFalse(scratch.exists())
        self.assertFalse(run_dir.exists())
        self.assertTrue((self.worktree / "candidate-file.txt").is_file())
        self.assertTrue((live_standin / "durable").is_file())


class ScratchExcludedFromCandidateTest(_PrepareRunFixture):
    """Scratch-state writes never reach the candidate's Git changes or a
    generated candidate manifest: prepare_state_root writes under run_dir,
    which sits outside the worktree Git tracks as the candidate."""

    def test_scratch_writes_stay_out_of_git_status_and_generated_manifest(self):
        support.git(self.worktree, "init", "-b", "main")
        (self.worktree / "README.md").write_text("hi\n")
        support.git(self.worktree, "add", "-A")
        support.git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init")
        base = support.git(self.worktree, "rev-parse", "HEAD")

        adapter = ClaudeAdapter(
            executable=_make_executable(self.root / "claude"),
            state_root_path=self.root)
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = adapter.prepare_run(self.context())
        scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
        (scratch / "scratch.json").write_text("{}")

        self.assertEqual(support.git(self.worktree, "status", "--porcelain"), "")

        (self.worktree / "README.md").write_text("hi, changed\n")
        support.git(self.worktree, "add", "-A")
        support.git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "candidate change")
        head = support.git(self.worktree, "rev-parse", "HEAD")

        manifest = generate_manifest(self.worktree, base, head)
        changed_paths = {
            str(entry.get("new_path") or entry.get("old_path"))
            for entry in manifest.entries
        }
        self.assertEqual(changed_paths, {"README.md"})
        self.assertFalse(any("state-root" in path for path in changed_paths))


class TestImpactNonHermeticClassificationTest(_PrepareRunFixture):
    """The tests.test_test_impact classification comment's concrete
    dependency, and the rejection it justifies, both stay grounded in real
    behavior -- never inferred from this module's own scratch-root proofs
    above, which exercise a different seam (EngineAdapter.prepare_run) than
    the one that makes test_test_impact non-hermetic (a bare
    build_repository_index() call with no state_root override)."""

    def test_build_repository_index_defaults_to_the_ambient_state_root(self):
        # Grounds the classification comment: unlike an adapter's prepare_run
        # (which always targets run_dir/state-root regardless of the ambient
        # environment, proven above), build_repository_index falls back to
        # whatever AGENTOS_STATE_ROOT happens to be set to when it is not
        # given an explicit state_root -- exactly how tests/test_test_impact.py
        # calls it via plan_test_impact.
        from agentos.repository_index import build_repository_index

        support.git(self.worktree, "init", "-b", "main")
        (self.worktree / "a.py").write_text("x = 1\n")
        support.git(self.worktree, "add", "-A")
        support.git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init")
        head = support.git(self.worktree, "rev-parse", "HEAD")

        ambient = self.root / "ambient-state-root"
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(ambient)}):
            build_repository_index(self.worktree, head)
        self.assertTrue(
            list((ambient / "repository-index" / "snapshots").glob("*.json")))

    def test_preflight_still_blocks_test_test_impact_in_contained_verification(self):
        for command in (
            ["python3", "-m", "unittest", "tests.test_test_impact"],
            ["sh", "-c", "python3 -m unittest tests.test_test_impact -v"],
        ):
            with self.subTest(command=command):
                findings = verification_preflight.preflight_verification(
                    [command], repo_root=str(ROOT))
                blocked = next(
                    f for f in findings if f["code"] == "non_hermetic_module")
                self.assertEqual(blocked["severity"], "blocking")
                self.assertIn("test_test_impact", blocked["message"])

    def test_classification_is_not_widened_by_scratch_root_coverage(self):
        self.assertIn(
            "test_test_impact", verification_preflight.NON_HERMETIC_MODULES)
        self.assertIn(
            "test_test_impact",
            verification_preflight.hazardous_test_modules(str(ROOT)))
        manifest = json.loads((ROOT / "tests/gate_manifest.json").read_text())
        self.assertNotIn(
            "test_test_impact", manifest.get("hermetic_modules", []))


if __name__ == "__main__":
    unittest.main()
