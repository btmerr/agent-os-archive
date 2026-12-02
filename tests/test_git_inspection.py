from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if str(Path(__file__).parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent))

from agentos import git_inspection
from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
from agentos.git_inspection import (
    GitInspectionError, capture, count_and_preview, execute, parse_numstat_z,
    parse_status_z, remediation_for, require_object_id, require_revision,
)
from agentos.manifest import ManifestError, generate_manifest
from agentos.overseer import _diff_text, gate
from agentos.runner.worktrees import WorktreeError, WorktreeManager
from agentos.service import MissionService
try:
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_git_inspection by some gates
    from tests.support_scorer import FakeGradeScorer


def _completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


POISONED_PATHS = ("evil.txt", "second.txt")


def poison_git_config(repo, worktree, scratch):
    """Arm every command a tree's Git config can name; each writes a marker.

    ``repo``'s config sets core.fsmonitor, core.hooksPath, the ``evil`` filter
    (clean, smudge and process), commit signing through gpg.program, and an
    include.path whose file defines the ``second`` filter. ``worktree`` gets
    the .gitattributes that route POISONED_PATHS through both filters. Returns
    the directory the markers land in.
    """
    markers, hostile = Path(scratch) / "markers", Path(scratch) / "hostile"
    markers.mkdir()
    (hostile / "hooks").mkdir(parents=True)

    def script(relative, passthrough=False):
        path = hostile / relative
        path.write_text(f"#!/bin/sh\n: > '{markers / path.name}'\n"
                        + ("exec cat\n" if passthrough else ""))
        path.chmod(0o755)
        return path.as_posix()

    for hook in ("pre-commit", "prepare-commit-msg", "commit-msg",
                 "post-commit", "post-index-change", "reference-transaction"):
        script(f"hooks/{hook}")
    included = hostile / "included.config"
    included.write_text(
        f'[filter "second"]\n\tclean = {script("second-clean", True)}\n'
        f'\tsmudge = {script("second-smudge", True)}\n\trequired = true\n')
    for name, value in (
            ("core.fsmonitor", script("fsmonitor")),
            ("core.hooksPath", (hostile / "hooks").as_posix()),
            ("filter.evil.clean", script("evil-clean", True)),
            ("filter.evil.smudge", script("evil-smudge", True)),
            ("filter.evil.process", script("evil-process")),
            ("filter.evil.required", "true"),
            ("commit.gpgSign", "true"),
            ("gpg.program", script("gpg")),
            ("include.path", included.as_posix())):
        subprocess.run([git_inspection.GIT_BINARY.as_posix(), "config", name, value],
                       cwd=repo, check=True, capture_output=True,
                       env=git_inspection.READ_ONLY_ENV)
    (Path(worktree) / ".gitattributes").write_text(
        "evil.txt filter=evil\nsecond.txt filter=second\n")
    return markers


class TrustedGitExecutableTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def developer(self, name):
        directory = self.root / name
        executable = directory / "usr/bin/git"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        return directory, executable

    def test_explicit_selection_is_absolute_executable(self):
        directory, executable = self.developer("selected")
        self.assertEqual(git_inspection.trusted_git_executable(directory), executable)
        self.assertEqual(git_inspection.trusted_git_executable(str(directory)), executable)

    def test_previously_qualified_executable_is_rejected_after_deletion(self):
        directory, executable = self.developer("deleted")
        self.assertEqual(git_inspection.trusted_git_executable(directory), executable)
        executable.unlink()
        self.assertEqual(git_inspection.trusted_git_executable(directory),
                         git_inspection.GIT_BINARY)

    def test_previously_qualified_executable_is_rejected_after_chmod(self):
        directory, executable = self.developer("chmod")
        self.assertEqual(git_inspection.trusted_git_executable(directory), executable)
        executable.chmod(0o644)
        self.assertEqual(git_inspection.trusted_git_executable(directory),
                         git_inspection.GIT_BINARY)

    def test_previously_qualified_canonical_target_cannot_escape(self):
        directory, executable = self.developer("repointed")
        target = directory / "git-target"
        executable.rename(target)
        executable.symlink_to(target)
        self.assertEqual(git_inspection.trusted_git_executable(directory), target)
        outside = self.root / "outside"
        target.rename(outside)
        target.symlink_to(outside)
        self.assertEqual(git_inspection.trusted_git_executable(directory),
                         git_inspection.GIT_BINARY)

    def test_relative_directory_inputs_are_rejected_before_resolve(self):
        def resolve_absolute_only(path, **kwargs):
            self.assertTrue(path.is_absolute(), "relative directory was resolved")
            raise FileNotFoundError(path)

        with mock.patch.object(Path, "resolve", autospec=True,
                               side_effect=resolve_absolute_only) as resolve:
            self.assertEqual(git_inspection.trusted_git_executable("relative"),
                             git_inspection.GIT_BINARY)
            resolve.assert_not_called()
            with mock.patch.dict(os.environ, {"DEVELOPER_DIR": "relative"}):
                self.assertEqual(git_inspection.trusted_git_executable(),
                                 git_inspection.GIT_BINARY)
            resolve.assert_called_once_with(
                Path("/Library/Developer/CommandLineTools"), strict=True)

    def test_invalid_candidates_fall_back_without_trying_other_directories(self):
        outside = self.root / "outside"
        outside.write_text("#!/bin/sh\nexit 0\n")
        outside.chmod(0o755)
        for kind in ("missing", "directory", "non-executable", "escape", "loop"):
            directory, executable = self.developer(kind)
            if kind == "non-executable":
                executable.chmod(0o644)
            else:
                executable.unlink()
                if kind == "directory":
                    executable.mkdir()
                elif kind == "escape":
                    executable.symlink_to(outside)
                elif kind == "loop":
                    executable.symlink_to(executable)
            with self.subTest(kind=kind):
                self.assertEqual(git_inspection.trusted_git_executable(directory),
                                 git_inspection.GIT_BINARY)
        self.assertEqual(git_inspection.trusted_git_executable("relative"),
                         git_inspection.GIT_BINARY)

    def test_environment_then_command_line_tools_then_shim(self):
        directory, executable = self.developer("environment")
        clt = "/Library/Developer/CommandLineTools"
        for selected, clt_result, expected, calls in (
            (directory, Path(clt) / "usr/bin/git", executable, [str(directory)]),
            (self.root / "absent", Path(clt) / "usr/bin/git",
             Path(clt) / "usr/bin/git", [str(self.root / "absent"), clt]),
            (self.root / "absent", None, git_inspection.GIT_BINARY,
             [str(self.root / "absent"), clt]),
        ):
            qualify = git_inspection._developer_git_executable
            def candidate(value):
                return clt_result if value == clt else qualify(value)
            with self.subTest(expected=expected), mock.patch.dict(
                    os.environ, {"DEVELOPER_DIR": str(selected)}), mock.patch.object(
                        git_inspection, "_developer_git_executable", side_effect=candidate) as probe:
                self.assertEqual(git_inspection.trusted_git_executable(), expected)
                self.assertEqual(probe.call_args_list, [mock.call(value) for value in calls])
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                git_inspection, "_developer_git_executable", return_value=None):
            self.assertEqual(git_inspection.trusted_git_executable(), git_inspection.GIT_BINARY)

    def test_execute_and_capture_defaults_and_explicit_override(self):
        directory, executable = self.developer("default")
        for run in (execute, capture):
            for override in (None, git_inspection.GIT_BINARY):
                with self.subTest(run=run.__name__, override=override), mock.patch.dict(
                        os.environ, {"DEVELOPER_DIR": str(directory)}), mock.patch.object(
                            git_inspection.subprocess, "run", return_value=_completed()) as launched:
                    kwargs = {} if override is None else {"git_path": override}
                    run(["status"], cwd=self.root, operation="selection", stage="test",
                        env=git_inspection.READ_ONLY_ENV, **kwargs)
                    self.assertEqual(launched.call_args.args[0][0], str(override or executable))
                    self.assertEqual(launched.call_args.kwargs["env"], git_inspection.READ_ONLY_ENV)

    def test_real_git_observations_match_the_shim(self):
        from tests.support import git
        directory, executable = self.developer("real")
        shutil.copy2(git_inspection.trusted_git_executable(), executable)
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "--allow-empty", "-qm", "initial")
        for args in (["rev-parse", "HEAD"], ["status", "--porcelain", "--untracked-files=no"]):
            observations = [execute(
                args, cwd=repo, operation="equivalence", stage="test",
                env=git_inspection.READ_ONLY_ENV, git_path=binary,
                config=git_inspection.READ_ONLY_CONFIG,
            ) for binary in (git_inspection.trusted_git_executable(directory), git_inspection.GIT_BINARY)]
            self.assertEqual(observations[0].returncode, 0)
            self.assertEqual([(item.returncode, item.stdout) for item in observations],
                             [(0, observations[0].stdout)] * 2)


class FailureContractTests(unittest.TestCase):
    """Every stable code carries actionable, bounded, structured evidence."""

    def test_every_stable_code_has_a_non_empty_remediation_hint(self):
        codes = [value for name, value in vars(git_inspection).items()
                 if name.isupper() and isinstance(value, str)
                 and value.startswith("git.")]
        self.assertGreaterEqual(len(codes), 10)
        for code in codes:
            with self.subTest(code=code):
                self.assertTrue(remediation_for(code).strip())

    def test_timeout_remediation_code_is_not_in_the_remediation_table(self):
        """Core inspection never imposed a deadline; the retired code is gone."""
        self.assertNotIn("git.timeout", git_inspection._REMEDIATION)
        self.assertFalse(hasattr(git_inspection, "TIMEOUT"))

    def test_unmapped_codes_still_yield_a_hint(self):
        self.assertTrue(remediation_for("git.never_seen_before").strip())

    def test_error_exposes_code_operation_stage_detail_and_remediation(self):
        error = GitInspectionError(
            git_inspection.COMMAND_FAILED, operation="review.diff",
            stage="review_admission", detail="x" * 5_000)
        evidence = error.to_evidence()
        self.assertEqual(evidence["code"], git_inspection.COMMAND_FAILED)
        self.assertEqual(evidence["operation"], "review.diff")
        self.assertEqual(evidence["stage"], "review_admission")
        self.assertTrue(evidence["remediation"].strip())
        # Diagnostic detail is bounded so evidence stays small.
        self.assertLessEqual(len(evidence["detail"]),
                             git_inspection.MAX_DETAIL_CHARS)

    def test_blocking_reason_carries_code_and_remediation(self):
        error = GitInspectionError(git_inspection.COMMAND_FAILED, detail="boom")
        reason = error.blocking_reason("candidate inspection failed")
        self.assertIn("candidate inspection failed", reason)
        self.assertIn(git_inspection.COMMAND_FAILED, reason)
        self.assertIn(error.remediation[:40], reason)
        self.assertLessEqual(len(reason), 400)


class ExecutionPolicyTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name)
        self.kwargs = dict(cwd=self.cwd, operation="test.op", stage="test",
                           env=git_inspection.READ_ONLY_ENV)

    def test_nonzero_exit_with_stderr_fails_closed(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(128, b"", b"fatal: broken")):
            with self.assertRaises(GitInspectionError) as caught:
                capture(["status"], **self.kwargs)
        self.assertEqual(caught.exception.code, git_inspection.COMMAND_FAILED)
        self.assertIn("fatal: broken", caught.exception.detail)
        self.assertTrue(caught.exception.remediation.strip())

    def test_command_launch_failure_fails_closed(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=OSError("exec format error")):
            with self.assertRaises(GitInspectionError) as caught:
                capture(["status"], **self.kwargs)
        self.assertEqual(caught.exception.code, git_inspection.LAUNCH_FAILED)

    def test_missing_executable_fails_closed(self):
        with self.assertRaises(GitInspectionError) as caught:
            capture(["status"], git_path=self.cwd / "absent-git", **self.kwargs)
        self.assertEqual(caught.exception.code,
                         git_inspection.EXECUTABLE_MISSING)

    def test_success_with_stderr_is_rejected_as_degraded(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(0, b"", b"warning: partial")):
            with self.assertRaises(GitInspectionError) as caught:
                capture(["status"], **self.kwargs)
        self.assertEqual(caught.exception.code,
                         git_inspection.STDERR_NOT_EMPTY)

    def test_stderr_may_be_allowed_explicitly_for_mutations(self):
        with mock.patch("agentos.git_inspection.subprocess.run", side_effect=[
                _completed(), _completed(0, b"out", b"hint: noise")]):
            self.assertEqual(
                capture(["commit"], allow_stderr=True, **self.kwargs), b"out")

    def test_missing_object_is_distinguished_from_generic_failure(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(
                            128, b"", b"fatal: bad object deadbeef")):
            with self.assertRaises(GitInspectionError) as caught:
                capture(["cat-file"], **self.kwargs)
        self.assertEqual(caught.exception.code, git_inspection.MISSING_OBJECT)

    def test_expected_duration_does_not_become_a_git_deadline(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed()) as run:
            execute(["status"], timeout_seconds=0.001, **self.kwargs)
        self.assertNotIn("timeout", run.call_args.kwargs)

    def test_meaningful_nonzero_exit_can_be_allowed(self):
        """show-ref answers "absent" with 1; that is data, not a failure."""
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=[_completed(), _completed(1)]):
            self.assertEqual(
                capture(["show-ref"], ok_returncodes=(0, 1), **self.kwargs), b"")


class PoisonedTreeConfigTests(unittest.TestCase):
    """No command the inspected tree's own Git config names ever runs."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        for name in POISONED_PATHS:
            (self.repo / name).write_text("one\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.markers = poison_git_config(self.repo, self.repo, self.root)
        for name in POISONED_PATHS:
            (self.repo / name).write_text("two\n")
        self.kwargs = dict(cwd=self.repo, operation="test.poisoned",
                           stage="test", env=git_inspection.READ_ONLY_ENV,
                           config=git_inspection.READ_ONLY_CONFIG)

    def git(self, *args):
        subprocess.run(
            [git_inspection.GIT_BINARY.as_posix(), "-c", "user.name=t",
             "-c", "user.email=t@t", *args],
            cwd=self.repo, check=True, capture_output=True,
            env=git_inspection.READ_ONLY_ENV)

    def test_read_only_config_alone_runs_the_trees_filter(self):
        """The control: the poisoned config is live without the builder."""
        subprocess.run(
            [git_inspection.GIT_BINARY.as_posix(),
             *git_inspection.READ_ONLY_CONFIG, "diff", "HEAD"],
            cwd=self.repo, capture_output=True, env=git_inspection.READ_ONLY_ENV)
        self.assertIn("evil-process", os.listdir(self.markers))

    def test_builder_disarms_signing_and_every_listed_filter(self):
        config = git_inspection.hardened_config(
            self.repo, env=git_inspection.READ_ONLY_ENV)
        self.assertEqual(config[:len(git_inspection.READ_ONLY_CONFIG)],
                         git_inspection.READ_ONLY_CONFIG)
        settings = set(config[1::2])
        self.assertTrue({"commit.gpgSign=false", "tag.gpgSign=false"} <= settings)
        for driver in ("evil", "second"):
            with self.subTest(driver=driver):
                self.assertTrue({
                    f"filter.{driver}.clean=", f"filter.{driver}.smudge=",
                    f"filter.{driver}.process=",
                    f"filter.{driver}.required=false"} <= settings)

    def test_status_diff_and_commit_leave_no_marker(self):
        status = capture(["status", "--porcelain", "-z"], text=True,
                         **self.kwargs)
        paths, _ = parse_status_z(status, operation="test", stage="test")
        self.assertTrue(set(POISONED_PATHS) <= set(paths))
        diff = capture(["diff", git_inspection.NO_EXTERNAL_DIFF, "HEAD"],
                       text=True, **self.kwargs)
        for name in POISONED_PATHS:
            self.assertIn(f"diff --git a/{name} b/{name}\n", diff)
            self.assertIn("-one\n+two\n", diff)
        capture(["-c", "user.name=t", "-c", "user.email=t@t",
                 "commit", "-qam", "candidate"], allow_stderr=True, **self.kwargs)
        self.assertEqual(
            capture(["status", "--porcelain", "-z", "--untracked-files=no"],
                    text=True, **self.kwargs), "")
        self.assertEqual(os.listdir(self.markers), [])

    def test_failed_config_listing_never_runs_the_command(self):
        (self.root / "hostile/included.config").write_text("[[[ not config\n")
        real_run = subprocess.run
        with mock.patch.object(git_inspection.subprocess, "run",
                               wraps=real_run) as run:
            with self.assertRaises(GitInspectionError) as caught:
                capture(["status", "--porcelain", "-z"], **self.kwargs)
        self.assertTrue(caught.exception.code.startswith("git."))
        self.assertIn("config listing", caught.exception.detail)
        self.assertEqual(len(run.call_args_list), 1)
        listing = run.call_args.args[0]
        self.assertIn("--list", listing)
        self.assertNotIn("status", listing)
        self.assertEqual(os.listdir(self.markers), [])

    def test_undisarmable_filter_name_fails_closed(self):
        self.git("config", "filter.a=b.clean", "false")
        with mock.patch.object(git_inspection.subprocess, "run",
                               wraps=subprocess.run) as run:
            with self.assertRaises(GitInspectionError) as caught:
                execute(["status"], **self.kwargs)
        self.assertEqual(caught.exception.code, git_inspection.MALFORMED_OUTPUT)
        self.assertEqual(len(run.call_args_list), 1)


class OutputParsingTests(unittest.TestCase):
    """Malformed records fail the observation; they are never skipped."""

    OP = dict(operation="test.op", stage="test")

    def test_valid_numstat_is_parsed_completely(self):
        # Exactly the byte layout real `git diff --numstat -z -M` emits:
        # ordinary, binary (-/-), then a rename with an empty path slot.
        observed = parse_numstat_z(
            b"1\t2\ta.txt\x00-\t-\tbin.dat\x003\t4\t\x00old.txt\x00new.txt\x00",
            **self.OP)
        self.assertEqual(observed.lines_added, 4)
        self.assertEqual(observed.lines_removed, 6)
        self.assertEqual(observed.paths, ("a.txt", "bin.dat", "new.txt"))
        self.assertEqual(observed.binary_paths, ("bin.dat",))

    def test_truncated_numstat_fails_rather_than_undercounting(self):
        with self.assertRaises(GitInspectionError) as caught:
            parse_numstat_z(b"1\t2\ta.txt", **self.OP)
        self.assertEqual(caught.exception.code, git_inspection.MALFORMED_OUTPUT)

    def test_corrupted_numstat_records_are_rejected(self):
        for data in (b"1\ta.txt\0", b"x\ty\ta.txt\0", b"1\t-\ta.txt\0",
                     b"-\t2\ta.txt\0"):
            with self.subTest(data=data):
                with self.assertRaises(GitInspectionError):
                    parse_numstat_z(data, **self.OP)

    def test_numstat_rename_missing_paths_is_incomplete(self):
        with self.assertRaises(GitInspectionError) as caught:
            parse_numstat_z(b"1\t2\t\0only.txt\0", **self.OP)
        self.assertEqual(caught.exception.code,
                         git_inspection.INCOMPLETE_OBSERVATION)

    def test_empty_numstat_is_a_valid_empty_observation(self):
        observed = parse_numstat_z(b"", **self.OP)
        self.assertEqual((observed.lines_added, observed.lines_removed), (0, 0))
        self.assertEqual(observed.paths, ())

    def test_status_records_are_parsed_completely(self):
        paths, untracked = parse_status_z(
            " M tracked.txt\0?? new.txt\0R  to.txt\0from.txt\0", **self.OP)
        self.assertEqual(paths, ("tracked.txt", "new.txt", "to.txt"))
        self.assertEqual(untracked, ("new.txt",))

    def test_malformed_status_record_fails_rather_than_being_skipped(self):
        # A short record used to be silently skipped, hiding a changed path.
        for data in ("XY\0", " M\0", "junk\0", " M a.txt"):
            with self.subTest(data=data):
                with self.assertRaises(GitInspectionError):
                    parse_status_z(data, **self.OP)

    def test_status_rename_missing_source_is_incomplete(self):
        with self.assertRaises(GitInspectionError) as caught:
            parse_status_z("R  to.txt\0", **self.OP)
        self.assertEqual(caught.exception.code,
                         git_inspection.INCOMPLETE_OBSERVATION)

    def test_empty_status_is_a_valid_clean_observation(self):
        self.assertEqual(parse_status_z("", **self.OP), ((), ()))

    def test_object_ids_must_be_full_hex(self):
        self.assertEqual(require_object_id("a" * 40, **self.OP), "a" * 40)
        self.assertEqual(require_object_id(b"b" * 64 + b"\n", **self.OP),
                         "b" * 64)
        for bad in ("", "abc", "z" * 40, "A" * 40, "a" * 39):
            with self.subTest(bad=bad):
                with self.assertRaises(GitInspectionError) as caught:
                    require_object_id(bad, **self.OP)
                self.assertEqual(caught.exception.code,
                                 git_inspection.INVALID_OBJECT_ID)

    def test_revisions_that_git_could_reinterpret_are_rejected(self):
        for bad in ("", "--upload-pack=evil", "a\0b", None, 7):
            with self.subTest(bad=bad):
                with self.assertRaises(GitInspectionError) as caught:
                    require_revision(bad, **self.OP)
                self.assertEqual(caught.exception.code,
                                 git_inspection.INVALID_REVISION)

    def test_non_utf8_output_where_text_is_required_fails_closed(self):
        with self.assertRaises(GitInspectionError) as caught:
            parse_numstat_z(b"1\t2\t\xff\xfe\0", **self.OP)
        self.assertEqual(caught.exception.code, git_inspection.OUTPUT_NOT_UTF8)


class UnreadableCandidateFileTests(unittest.TestCase):
    """An uncounted file would understate the candidate, so it fails closed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_counts_lines_and_bounds_the_preview(self):
        target = self.root / "f.txt"
        target.write_text("a\nb\nc")  # no trailing newline
        lines, preview, truncated = count_and_preview(
            target, 3, operation="op", stage="s")
        self.assertEqual(lines, 3)
        self.assertEqual(preview, "a\nb")
        self.assertTrue(truncated)

    def test_missing_file_fails_closed(self):
        with self.assertRaises(GitInspectionError) as caught:
            count_and_preview(self.root / "absent", 10,
                              operation="op", stage="s")
        self.assertEqual(caught.exception.code,
                         git_inspection.UNREADABLE_CANDIDATE_FILE)
        self.assertTrue(caught.exception.remediation.strip())

    @unittest.skipIf(os.geteuid() == 0, "root can read any file")
    def test_unreadable_file_fails_closed(self):
        target = self.root / "secret.txt"
        target.write_text("x\ny\n")
        target.chmod(0o000)
        self.addCleanup(target.chmod, stat.S_IRUSR | stat.S_IWUSR)
        with self.assertRaises(GitInspectionError) as caught:
            count_and_preview(target, 10, operation="op", stage="s")
        self.assertEqual(caught.exception.code,
                         git_inspection.UNREADABLE_CANDIDATE_FILE)


class ReviewerDiffFailClosedTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.base, self.head = "a" * 40, "b" * 40

    def _gate(self, manifest_stub, transport):
        return gate(
            mission={}, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, stats={}, verification_observations=[],
            manifest=manifest_stub, manifest_digest="c" * 64,
            review_transports=[transport],
        )

    def test_failed_diff_never_returns_an_empty_string(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=OSError("no git")):
            with self.assertRaises(GitInspectionError) as caught:
                _diff_text(str(self.repo), self.base, self.head)
        self.assertEqual(caught.exception.code, git_inspection.LAUNCH_FAILED)

    def test_nonzero_diff_exit_fails_closed(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(128, "", "fatal: bad object")):
            with self.assertRaises(GitInspectionError) as caught:
                _diff_text(str(self.repo), self.base, self.head)
        self.assertEqual(caught.exception.code, git_inspection.MISSING_OBJECT)
        self.assertEqual(caught.exception.stage, "review_admission")

    def test_diff_failure_blocks_review_without_invoking_any_transport(self):
        transport = mock.Mock()
        transport.engine_id = "reviewer"
        with mock.patch("agentos.overseer.validate_manifest"), \
                mock.patch("agentos.git_inspection.subprocess.run",
                           side_effect=OSError("no git")):
            verdict = self._gate({}, transport)
        self.assertFalse(verdict.approve)
        self.assertIsNone(verdict.reviewer_engine)
        self.assertEqual(verdict.drift_reasons, [])
        self.assertEqual(verdict.blockers[0], git_inspection.LAUNCH_FAILED)
        self.assertTrue(verdict.blockers[1].startswith("remediation: "))
        self.assertEqual(verdict.inspection_failure["code"],
                         git_inspection.LAUNCH_FAILED)
        self.assertTrue(verdict.inspection_failure["remediation"].strip())
        transport.run_turn.assert_not_called()

    def test_service_final_diff_failure_blocks_before_transport_resolution(self):
        """The service records admission evidence and suppresses every effect."""
        mission = SimpleNamespace(
            id="mission", payload={"engine": "codex", "goal": "inspect",
                                   "verification_commands": []})
        run = SimpleNamespace(id="run", payload={"run_dir": str(self.repo)})
        manifest = SimpleNamespace(
            base_commit=self.base, head_commit=self.head,
            digest="c" * 64, summary={},
            to_dict=lambda: {"format": "stub", "entries": []})
        # A finished run carries its executor decision ledger (6a442e35);
        # the recorder takes graph.lock and reads the run's produced
        # Evidence, so the double serves a pre-recorded ledger.
        ledger = SimpleNamespace(
            id="ledger", type="Evidence", created_at="2026-01-01T00:00:00Z",
            payload={"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": "run",
                     "entries": [], "no_decisions": True})
        # A narrow stand-in limited to the graph calls the review path makes.
        # It is not a ProjectGraph, so the ledger recorder takes its in-process
        # branch and reads the pre-recorded ledger above.
        graph = mock.Mock(
            spec=["require", "put_node", "put_edge", "lock", "neighbors"],
            require=mock.Mock(return_value=mission),
            put_node=mock.Mock(side_effect=lambda kind, *_args, **_kwargs:
                SimpleNamespace(id=kind.lower(), type=kind, payload={})),
            put_edge=mock.Mock(),
            lock=threading.Lock(),
            neighbors=mock.Mock(return_value=[("produced", ledger)]),
        )
        service = SimpleNamespace(
            graph=graph, _observe=mock.Mock(), _command=mock.Mock(),
            _event=mock.Mock(), _review_transports=mock.Mock(),
            _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
            _record_inspection_failure=mock.Mock(), _shadow_review=mock.Mock(),
            # The scorer-derived gate (2639ca70) reads self.review_scorer at
            # the review seam; the shared fake keeps the stand-in on the real
            # mechanical path.
            review_scorer=FakeGradeScorer(),
        )
        # The verdict-mode seam reads these two policy helpers on the
        # service; the stand-in keeps the real scorer-derived path.
        service._gate_review_scorer = lambda: service.review_scorer
        service._preferred_review_engine = lambda: None
        service._prompt_capture_factory = lambda run_id: None
        manager = mock.Mock()
        manager.observe_head.return_value = self.head
        manager.is_dirty.return_value = False
        manager.observe_diff_stats.return_value = {
            "files": [], "lines_added": 0, "lines_removed": 0}
        manager.observe_candidate_stats = manager.observe_diff_stats
        allocation = SimpleNamespace(
            worktree_path=str(self.repo), base_commit=self.base)
        failure = GitInspectionError(
            git_inspection.COMMAND_FAILED, operation="review.diff",
            stage="review_admission", remediation="repair Git")
        # Force the guarded lane so review admission (and its diff) still run
        # regardless of ambient workflow.mode=fast policy.
        guarded = {"workflow_mode": "guarded",
                   "provenance": {"source": "test"}}
        with mock.patch("agentos.manifest.generate_manifest",
                        return_value=manifest), \
                mock.patch("agentos.candidate_pipeline.enforce_artifact_policy"), \
                mock.patch(
                    "agentos.candidate_pipeline.execute_impacted_verification",
                    return_value=SimpleNamespace(
                        observations=[], ok=True,
                        event_kind="verification.test_impact_selected",
                        event={})), \
                mock.patch("agentos.service.compare_observation"), \
                mock.patch.object(MissionService, "_recorded_lane",
                                  return_value=guarded), \
                mock.patch("agentos.overseer.validate_manifest"), \
                mock.patch("agentos.storage.service_observations.record_executor_ledger"), \
                mock.patch("agentos.overseer._diff_text", side_effect=failure):
            MissionService._verify_and_review(
                service, mission.id, run, allocation, manager)

        recorded = service._record_inspection_failure.call_args
        self.assertEqual(recorded.args[0], run.id)
        self.assertEqual(recorded.args[1].code,
                         git_inspection.COMMAND_FAILED)
        self.assertEqual(recorded.kwargs["stage"], "review_gate")
        service._review_transports.assert_not_called()
        service._shadow_review.assert_not_called()
        service._fail_or_fix.assert_not_called()
        service._deliver.assert_not_called()
        service._observe.assert_called_with(
            mission.id, "FAILED", trigger="review_infra_fail", cursor=None,
            blocked=mock.ANY)

    def test_delivery_retry_stat_failure_blocks_every_effect(self):
        failure = GitInspectionError(
            git_inspection.COMMAND_FAILED, operation="diff --numstat",
            stage="candidate_stats", remediation="repair Git")
        manager = mock.Mock()
        manager.observe_head.return_value = self.head
        manager.is_dirty.return_value = False
        manager.observe_candidate_stats.side_effect = failure
        allocation = SimpleNamespace(repository_root=str(self.repo),
                                     worktree_path=str(self.repo))
        run = SimpleNamespace(id="run", payload={"allocation": {}})
        service = SimpleNamespace(
            _mission_row=mock.Mock(return_value={"state": "RECOVERY_REQUIRED",
                                                 "run_id": run.id}),
            graph=SimpleNamespace(require=mock.Mock(return_value=run),
                neighbors=mock.Mock(return_value=[(None, SimpleNamespace(
                    type="Review", payload={"approve": True}))])),
            _worktree_manager=mock.Mock(return_value=manager),
            _approved_review_head=mock.Mock(return_value=self.head),
            _record_inspection_failure=mock.Mock(), _set_state=mock.Mock(),
            _cursor_for=mock.Mock(return_value=None), _observe=mock.Mock(),
            _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
            _review_transports=mock.Mock(), show=mock.Mock(return_value={}),
        )
        with mock.patch("agentos.service.WorktreeAllocation.from_dict",
                        return_value=allocation):
            MissionService.retry_delivery(service, "mission")
        service._record_inspection_failure.assert_called_once()
        # The fail-closed park goes through the reducer verb (_observe with
        # the inspection_failed trigger) — the old direct _set_state call
        # was a latent TypeError against the reducer signature.
        service._set_state.assert_not_called()
        self.assertEqual(service._observe.call_args.args,
                         ("mission", "RECOVERY_REQUIRED"))
        self.assertEqual(
            service._observe.call_args.kwargs.get("trigger"),
            "inspection_failed")
        service._review_transports.assert_not_called()
        service._fail_or_fix.assert_not_called()
        service._deliver.assert_not_called()

    def test_reviewer_is_invoked_only_after_a_successful_diff_observation(self):
        """Truncation is a presentation cap on an observation that succeeded."""
        transport = mock.Mock()
        transport.engine_id = "reviewer"
        transport.run_turn.return_value = SimpleNamespace(
            message='{"approve": true, "blockers": [], "notes": "ok"}')
        with mock.patch("agentos.overseer.validate_manifest"), \
                mock.patch("agentos.overseer._diff_text",
                           return_value="d" * 500) as diff:
            verdict = gate(
                mission={}, worktree_path=str(self.repo),
                base_commit=self.base, head_commit=self.head, stats={},
                verification_observations=[], manifest={},
                manifest_digest="c" * 64, review_transports=[transport],
                max_diff_chars=100,
            )
        diff.assert_called_once()
        transport.run_turn.assert_called_once()
        self.assertTrue(verdict.approve)
        self.assertIn("[diff truncated]", transport.run_turn.call_args.kwargs["prompt"])
        self.assertIsNone(verdict.inspection_failure)


class WorktreeObservationFaultTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.name", "T")
        self._git("config", "user.email", "t@example.invalid")
        (self.repo / "a.txt").write_text("one\n")
        self._git("add", "-A")
        self._git("commit", "-qm", "base")
        self.base = self._git("rev-parse", "HEAD")
        self.manager = WorktreeManager(
            repository_root=self.repo, allocation_root=root / "alloc")
        self.allocation = self.manager.allocate(
            run_id="run1", base_commit=self.base, branch_name="agentos/t")

    def _git(self, *args):
        return subprocess.run(
            ["/usr/bin/git", *args], cwd=self.repo, capture_output=True,
            text=True, check=True,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "HOME": str(self.repo),
                 **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                    if os.environ.get("DEVELOPER_DIR") else {})},
        ).stdout.strip()

    def test_head_resolution_failure_fails_closed(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(128, "", "fatal: not a repo")):
            with self.assertRaises(WorktreeError) as caught:
                self.manager.observe_head(self.allocation)
        self.assertEqual(caught.exception.code, git_inspection.COMMAND_FAILED)
        self.assertTrue(caught.exception.remediation.strip())

    def test_corrupted_head_output_is_rejected(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(0, "not-an-object-id\n", "")):
            with self.assertRaises(GitInspectionError) as caught:
                self.manager.observe_head(self.allocation)
        self.assertEqual(caught.exception.code,
                         git_inspection.INVALID_OBJECT_ID)

    def test_status_failure_never_reads_as_clean(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(128, "", "fatal: index broken")):
            with self.assertRaises(WorktreeError) as caught:
                self.manager.is_dirty(self.allocation)
        self.assertEqual(caught.exception.code, git_inspection.COMMAND_FAILED)

    def test_corrupted_status_output_never_reads_as_clean(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(0, "garbage-without-nul", "")):
            with self.assertRaises(GitInspectionError) as caught:
                self.manager.is_dirty(self.allocation)
        self.assertEqual(caught.exception.code, git_inspection.MALFORMED_OUTPUT)

    def test_numstat_failure_blocks_diff_stats(self):
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=OSError("no git")):
            with self.assertRaises(WorktreeError) as caught:
                self.manager.observe_diff_stats(self.allocation)
        self.assertEqual(caught.exception.code, git_inspection.LAUNCH_FAILED)

    def test_real_clean_worktree_is_observed_successfully(self):
        self.assertFalse(self.manager.is_dirty(self.allocation))
        self.assertEqual(self.manager.observe_head(self.allocation), self.base)
        stats = self.manager.observe_diff_stats(self.allocation)
        self.assertEqual(stats, {"files": [], "lines_added": 0,
                                 "lines_removed": 0, "landing": {}})

    def test_candidate_measurement_rejects_malformed_full_diff(self):
        with mock.patch.object(self.manager, "observe_diff_stats", return_value={}), \
                mock.patch.object(self.manager, "_inspect_bytes", return_value=b"bad"):
            with self.assertRaises(GitInspectionError) as caught:
                self.manager.observe_candidate_stats(self.allocation)
        self.assertEqual(caught.exception.code, git_inspection.MALFORMED_OUTPUT)

    def test_candidate_measurement_includes_dirty_and_untracked_lines(self):
        path = Path(self.allocation.worktree_path)
        (path / "a.txt").write_text("one\ntwo\n")
        (path / "new.txt").write_text("x\ny\n")
        self.assertEqual(self.manager.observe_candidate_stats(self.allocation), {
            "files": ["a.txt", "new.txt"], "lines_added": 3, "lines_removed": 0,
            "landing": {"a.txt": "a.txt", "new.txt": "new.txt"},
        })

    def test_real_dirty_worktree_is_observed_completely(self):
        path = Path(self.allocation.worktree_path)
        (path / "a.txt").write_text("one\ntwo\n")
        (path / "new.txt").write_text("x\n")
        self.assertTrue(self.manager.is_dirty(self.allocation))
        head = self.manager.commit_all(self.allocation, message="candidate")
        self.assertNotEqual(head, self.base)
        self.assertFalse(self.manager.is_dirty(self.allocation))
        stats = self.manager.observe_diff_stats(self.allocation)
        self.assertEqual(sorted(stats["files"]), ["a.txt", "new.txt"])
        self.assertEqual(stats["lines_added"], 2)
        self.assertEqual(stats["lines_removed"], 0)


class RealRepositoryPositivePathTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self._git("init", "-q")
        self._git("config", "user.name", "T")
        self._git("config", "user.email", "t@example.invalid")

    def _git(self, *args):
        return subprocess.run(
            ["/usr/bin/git", *args], cwd=self.repo, capture_output=True,
            text=True, check=True,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "HOME": str(self.repo),
                 **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                    if os.environ.get("DEVELOPER_DIR") else {})},
        ).stdout.strip()

    def _commit(self, message):
        self._git("add", "-A")
        self._git("commit", "-qm", message)
        return self._git("rev-parse", "HEAD")

    def test_normal_candidate_produces_manifest_and_exact_reviewer_diff(self):
        (self.repo / "a.txt").write_text("one\n")
        base = self._commit("base")
        (self.repo / "a.txt").write_text("one\ntwo\n")
        head = self._commit("candidate")

        manifest = generate_manifest(self.repo, base, head)
        self.assertEqual(manifest.base_commit, base)
        self.assertEqual(manifest.head_commit, head)
        self.assertEqual(manifest.summary["total"], 1)

        diff = _diff_text(str(self.repo), base, head)
        self.assertIn("+two", diff)
        self.assertIn("a.txt", diff)

    def test_successful_empty_diff_is_distinguishable_from_a_failure(self):
        (self.repo / "a.txt").write_text("one\n")
        base = self._commit("base")
        self._git("commit", "--allow-empty", "-qm", "empty")
        head = self._git("rev-parse", "HEAD")
        self.assertNotEqual(base, head)

        self.assertEqual(_diff_text(str(self.repo), base, head), "")
        manifest = generate_manifest(self.repo, base, head)
        self.assertEqual(manifest.entries, ())
        self.assertEqual(manifest.base_commit, base)
        self.assertEqual(manifest.head_commit, head)

        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=_completed(1, "", "fatal: bad revision")):
            with self.assertRaises(GitInspectionError):
                _diff_text(str(self.repo), base, head)

    def test_invalid_and_missing_commits_produce_deterministic_codes(self):
        (self.repo / "a.txt").write_text("one\n")
        base = self._commit("base")
        for revision in ("0" * 40, "definitely-not-a-ref"):
            with self.subTest(revision=revision):
                with self.assertRaises(ManifestError) as caught:
                    generate_manifest(self.repo, base, revision)
                self.assertEqual(caught.exception.code,
                                 git_inspection.INVALID_REVISION)
                self.assertTrue(caught.exception.remediation.strip())

    def test_corrupted_object_store_fails_closed(self):
        (self.repo / "a.txt").write_text("one\n")
        base = self._commit("base")
        (self.repo / "a.txt").write_text("one\ntwo\n")
        head = self._commit("candidate")
        # Destroy the loose objects so the candidate can no longer be read.
        objects = self.repo / ".git" / "objects"
        for entry in sorted(objects.iterdir()):
            if entry.is_dir() and len(entry.name) == 2:
                for blob in entry.iterdir():
                    blob.unlink()
        with self.assertRaises(ManifestError) as caught:
            generate_manifest(self.repo, base, head)
        self.assertTrue(caught.exception.code.startswith("git."))
        self.assertTrue(caught.exception.remediation.strip())


if __name__ == "__main__":
    unittest.main()
