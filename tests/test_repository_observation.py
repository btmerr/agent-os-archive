"""Hermetic repository-observation coverage for attached and detached HEADs."""

import ast
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos import repositories

from agentos.oracle.planner import observe_repository
from agentos.oracle.transport import OracleError
from agentos.repository import AGENT_OS_CANONICAL_ARGV, canonical_verification
from agentos.repositories import RepositoryError, RepositoryRegistry


def git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=check, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                          "HOME": cwd.as_posix(),
                          **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                             if os.environ.get("DEVELOPER_DIR") else {})},
    )
    return result.stdout.strip()


class RepositoryObservationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-b", "main")
        (cls.repo / "tracked.txt").write_text("first\n")
        git(cls.repo, "add", "tracked.txt")
        git(cls.repo, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "first")
        cls.first_commit = git(cls.repo, "rev-parse", "HEAD")
        (cls.repo / "tracked.txt").write_text("second\n")
        git(cls.repo, "add", "tracked.txt")
        git(cls.repo, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "second")
        git(cls.repo, "remote", "add", "origin",
            "https://github.com/example/project.git")
        cls.worktree = cls.root / "candidate"
        git(cls.repo, "worktree", "add", "--detach", cls.worktree.as_posix(),
            cls.first_commit)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_attached_branch_is_observed(self):
        observed = observe_repository(self.repo)
        self.assertEqual(observed["base_branch"], "main")
        self.assertEqual(observed["base_commit"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(observed["slug"], "example/project")

    def test_detached_worktree_reports_exact_commit_without_branch(self):
        observed = observe_repository(self.worktree)
        self.assertIsNone(observed["base_branch"])
        self.assertEqual(observed["base_commit"], self.first_commit)

    def test_unborn_head_fails_explicitly(self):
        unborn = self.root / "unborn"
        unborn.mkdir()
        git(unborn, "init", "-b", "main")
        with self.assertRaises(OracleError) as caught:
            observe_repository(unborn)
        self.assertEqual(caught.exception.code, "repository.git_failed")

    def test_corrupt_head_fails_explicitly(self):
        corrupt = self.root / "corrupt"
        corrupt.mkdir()
        git(corrupt, "init", "-b", "main")
        (corrupt / ".git" / "HEAD").write_text("not a git head\n")
        with self.assertRaises(OracleError) as caught:
            observe_repository(corrupt)
        self.assertEqual(caught.exception.code, "repository.git_failed")

    def test_non_repository_fails_explicitly(self):
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(OracleError) as caught:
            observe_repository(plain)
        self.assertEqual(caught.exception.code, "repository.not_git")

    def test_foreign_makefile_command_and_provenance_are_observed(self):
        repo = self.root / "make-repo"
        repo.mkdir()
        git(repo, "init", "-b", "main")
        (repo / "Makefile").write_text("verify-fast:\n\t@true\n")
        git(repo, "add", "Makefile")
        git(repo, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "policy")
        observed = observe_repository(repo)
        policy = observed["canonical_verification"]
        self.assertEqual(policy["argv"], ["make", "verify-fast"])
        self.assertIn("Makefile:verify-fast@", policy["source"])

    def test_package_manager_command_and_provenance_are_observed(self):
        cases = (
            ("pnpm-field", "pnpm@9", (), "pnpm"),
            ("yarn-lock", None, ("yarn.lock",), "yarn"),
            ("pnpm-lock", None, ("pnpm-lock.yaml",), "pnpm"),
            ("default", None, (), "npm"),
            ("unknown", "bun@1", (), "npm"),
            ("untracked-lock", None, (), "npm"),
            ("yarn-field", "yarn@4", ("pnpm-lock.yaml",), "yarn"),
            ("npm-field", "npm@10", ("pnpm-lock.yaml", "yarn.lock"), "npm"),
            ("lock-priority", "bun@1", ("pnpm-lock.yaml", "yarn.lock"), "pnpm"),
        )
        for name, manager, locks, runner in cases:
            with self.subTest(name=name):
                repo = self.root / name
                repo.mkdir()
                git(repo, "init", "-b", "main")
                manifest = {"scripts": {"test": "echo test"}}
                if manager is not None:
                    manifest["packageManager"] = manager
                (repo / "package.json").write_text(json.dumps(manifest))
                for lock in locks:
                    (repo / lock).write_text("")
                git(repo, "add", "package.json", *locks)
                git(repo, "-c", "user.name=test", "-c", "user.email=test@test",
                    "commit", "-qm", "package policy")
                base = git(repo, "rev-parse", "HEAD")
                if name == "untracked-lock":
                    (repo / "pnpm-lock.yaml").write_text("")
                expected = {"argv": [runner, "test"],
                            "source": f"package.json:scripts.test@{base}"}
                self.assertEqual(observe_repository(repo)["canonical_verification"],
                                 expected)
                # Dirty manifests and newer commits cannot change the bound policy.
                manifest["packageManager"] = "yarn@4" if runner != "yarn" else "npm@10"
                (repo / "package.json").write_text(json.dumps(manifest))
                self.assertEqual(canonical_verification(repo, base, None), expected)
                git(repo, "add", ".")
                git(repo, "-c", "user.name=test", "-c", "user.email=test@test",
                    "commit", "-qm", "newer package policy")
                self.assertEqual(canonical_verification(repo, base, None), expected)

    def test_foreign_repository_without_policy_has_explicit_absence(self):
        observed = observe_repository(self.repo)
        self.assertEqual(observed["canonical_verification"],
                         {"argv": None, "source": None})

    def test_agent_os_canonical_gate_is_the_fixed_runner(self):
        self.assertEqual(
            AGENT_OS_CANONICAL_ARGV,
            ["python3", "tools/release_gate.py", "--focused"],
        )
        repo = self.root / "agent-os-repo"
        repo.mkdir()
        git(repo, "init", "-b", "main")
        (repo / "AGENTS.md").write_text(
            "Canonical verification command: `python3 tools/test_gate.py`\n"
        )
        git(repo, "add", "AGENTS.md")
        git(repo, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "fixed proof")
        git(repo, "remote", "add", "origin",
            "https://github.com/btmerr/agent-os-v1.git")

        observed = observe_repository(repo)
        self.assertEqual(
            observed["canonical_verification"]["argv"],
            ["python3", "tools/test_gate.py"],
        )
        self.assertIn("AGENTS.md@", observed["canonical_verification"]["source"])

        # Observation is digest-bound and cannot be altered by dirty prose.
        (repo / "AGENTS.md").write_text(
            "Canonical verification command: `python3 -c pass`\n"
        )
        observed_dirty = observe_repository(repo)
        self.assertEqual(
            observed_dirty["canonical_verification"]["argv"],
            ["python3", "tools/test_gate.py"],
        )


class RegisteredSubmissionObservationTest(unittest.TestCase):
    """Submission-time refresh of the registered canonical clone."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_root = self.root / "state"
        self.registry = RepositoryRegistry(self.state_root)

    def tearDown(self):
        self.temp.cleanup()

    def _register(self, slug: str, root: Path) -> None:
        self.registry._save({
            slug: {"slug": slug, "root": str(root),
                   "source": "github", "status": "linked"},
        })

    def _bare_origin_with_clone(self) -> tuple[Path, Path, Path]:
        origin = self.root / "origin.git"
        publisher = self.root / "publisher"
        checkout = self.root / "checkout"
        git(self.root, "init", "--bare", "-q", origin.as_posix())
        publisher.mkdir()
        git(publisher, "init", "-q", "-b", "main")
        git(publisher, "remote", "add", "origin", origin.as_posix())
        (publisher / "tracked.txt").write_text("first\n")
        git(publisher, "add", "tracked.txt")
        git(publisher, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "first")
        git(publisher, "push", "-q", "origin", "HEAD:refs/heads/main")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.root, "clone", "-q", origin.as_posix(), checkout.as_posix())
        return origin, publisher, checkout

    def _push_new_commit(self, publisher: Path, message: str) -> str:
        (publisher / "tracked.txt").write_text(f"{message}\n")
        git(publisher, "add", "tracked.txt")
        git(publisher, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", message)
        git(publisher, "push", "-q", "origin", "HEAD:refs/heads/main")
        return git(publisher, "rev-parse", "HEAD")

    def test_clone_behind_origin_observes_refreshed_head(self):
        _, publisher, checkout = self._bare_origin_with_clone()
        newer = self._push_new_commit(publisher, "second")
        self._register("acme/behind", checkout)

        observation = self.registry.observe_submission_base(checkout)

        self.assertEqual(observation, {
            "refreshed": True, "staleness_unknown": False, "head": newer,
        })
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), newer)

    def test_already_current_clone_takes_fast_path(self):
        _, _publisher, checkout = self._bare_origin_with_clone()
        current = git(checkout, "rev-parse", "HEAD")
        self._register("acme/current", checkout)

        observation = self.registry.observe_submission_base(checkout)

        self.assertEqual(observation, {
            "refreshed": False, "staleness_unknown": False, "head": current,
        })
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), current)

    def test_unreachable_origin_proceeds_and_records_staleness_unknown(self):
        origin, _publisher, checkout = self._bare_origin_with_clone()
        current = git(checkout, "rev-parse", "HEAD")
        shutil.rmtree(origin)
        self._register("acme/unreachable", checkout)

        observation = self.registry.observe_submission_base(checkout)

        self.assertEqual(
            observation, {"refreshed": False, "staleness_unknown": True})
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), current)

    def test_clone_ahead_of_origin_observes_local_head_without_refusal(self):
        _, _publisher, checkout = self._bare_origin_with_clone()
        (checkout / "unpushed.txt").write_text("ahead\n")
        git(checkout, "add", "unpushed.txt")
        git(checkout, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "unpushed local work")
        ahead_head = git(checkout, "rev-parse", "HEAD")
        self._register("acme/ahead", checkout)

        observation = self.registry.observe_submission_base(checkout)

        self.assertEqual(observation, {
            "refreshed": False, "staleness_unknown": False,
            "head": ahead_head, "ahead_of_origin": True,
        })
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), ahead_head)

    def test_diverged_clone_raises_typed_refusal_naming_both_heads(self):
        _, publisher, checkout = self._bare_origin_with_clone()
        (checkout / "local-only.txt").write_text("local\n")
        git(checkout, "add", "local-only.txt")
        git(checkout, "-c", "user.name=test", "-c", "user.email=test@test",
            "commit", "-qm", "local divergence")
        diverged_local_head = git(checkout, "rev-parse", "HEAD")
        origin_head = self._push_new_commit(publisher, "origin divergence")
        self._register("acme/diverged", checkout)

        with self.assertRaises(RepositoryError) as caught:
            self.registry.observe_submission_base(checkout)

        self.assertEqual(
            caught.exception.code, "repository.submission_base_diverged")
        self.assertIn(str(checkout), caught.exception.detail)
        self.assertIn(diverged_local_head, caught.exception.detail)
        self.assertIn(origin_head, caught.exception.detail)
        self.assertEqual(
            git(checkout, "rev-parse", "HEAD"), diverged_local_head)

    def test_a_concurrent_refresh_that_already_landed_origin_head_is_not_divergence(self):
        # Two planning jobs refresh the same checkout at once; the loser's
        # merge fails on the winner's index lock (2026-10-27).
        _, publisher, checkout = self._bare_origin_with_clone()
        origin_head = self._push_new_commit(publisher, "second")
        self._register("acme/raced", checkout)
        real_run = subprocess.run

        def racing_run(argv, *args, **kwargs):
            if "merge" in argv and "--ff-only" in argv:
                real_run([*argv[:argv.index("merge")], "merge", "--ff-only", "--quiet", origin_head],
                         capture_output=True, text=True, check=False)
                return subprocess.CompletedProcess(
                    argv, 128, "", "fatal: Unable to create '.git/index.lock': File exists.")
            return real_run(argv, *args, **kwargs)

        with mock.patch("agentos.repositories.subprocess.run", side_effect=racing_run):
            observation = self.registry.observe_submission_base(checkout)
        self.assertEqual(observation["head"], origin_head)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), origin_head)

        def losing_run(argv, *args, **kwargs):
            if "merge" in argv and "--ff-only" in argv:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: lock")
            return real_run(argv, *args, **kwargs)

        self._push_new_commit(publisher, "third")
        with mock.patch("agentos.repositories.subprocess.run", side_effect=losing_run):
            with self.assertRaises(RepositoryError) as caught:
                self.registry.observe_submission_base(checkout)
        self.assertEqual(caught.exception.code, "repository.submission_base_diverged")

    def test_allow_stale_bypasses_refresh(self):
        _, publisher, checkout = self._bare_origin_with_clone()
        current = git(checkout, "rev-parse", "HEAD")
        self._push_new_commit(publisher, "second")
        self._register("acme/pinned", checkout)

        observation = self.registry.observe_submission_base(
            checkout, allow_stale=True)

        self.assertEqual(
            observation, {"refreshed": False, "staleness_unknown": False})
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), current)

    def test_unregistered_root_is_never_refreshed(self):
        _, publisher, checkout = self._bare_origin_with_clone()
        current = git(checkout, "rev-parse", "HEAD")
        self._push_new_commit(publisher, "second")

        observation = self.registry.observe_submission_base(checkout)

        self.assertEqual(
            observation, {"refreshed": False, "staleness_unknown": False})
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), current)


class SubmissionProbeFailureTests(unittest.TestCase):
    def setUp(self):
        self.checkout = Path("/canonical/checkout")
        self.registry = RepositoryRegistry(Path(
            os.environ.get("AGENTOS_STATE_ROOT", tempfile.gettempdir())))
        self.enterContext(mock.patch.object(self.registry, "_load", return_value={
            "acme/repo": {"root": str(self.checkout)},
        }))
        self.binary = "/receipt/developer/usr/bin/git"
        self.enterContext(mock.patch.object(repositories, "trusted_git_executable",
                                           return_value=Path(self.binary)))
        self.local, self.origin = "a" * 40, "b" * 40
        self.probes = [
            ("rev-parse", "--verify", "HEAD^{commit}"),
            ("status", "--porcelain", "--untracked-files=no"),
            ("symbolic-ref", "--short", "-q", "HEAD"),
            ("ls-remote", "--symref", "origin", "HEAD"),
            ("fetch", "--quiet", "origin", "refs/heads/main"),
            ("rev-parse", "--verify", "FETCH_HEAD^{commit}"),
            ("merge-base", "--is-ancestor", self.local, self.origin),
            ("merge-base", "--is-ancestor", self.origin, self.local),
            ("merge", "--ff-only", "--quiet", self.origin),
        ]

    def run_probe(self, argv, **kwargs):
        self.assertEqual(argv[:3], [self.binary, "-C", str(self.checkout)])
        probe = tuple(argv[3:])
        if probe[0] == "merge":
            self.assertNotIn("timeout", kwargs)
        else:
            self.assertEqual(kwargs["timeout"], 8)
        if probe == self.failed_probe:
            if isinstance(self.failure, Exception):
                raise self.failure
            return subprocess.CompletedProcess(argv, self.failure, "", "unreadable")
        outputs = {0: self.local, 2: "main", 3: "ref: refs/heads/main\tHEAD\n"
                   + self.origin + "\tHEAD\n", 5: self.origin}
        index = self.probes.index(probe)
        # Visit the reverse ancestry probe only when testing that probe.
        code = 1 if index == 6 and self.failed_probe == self.probes[7] else 0
        return subprocess.CompletedProcess(argv, code, outputs.get(index, ""), "")

    def test_local_probe_launch_timeouts_and_bad_exits_refuse_typed(self):
        for index in (0, 1, 2, 5, 6, 7, 8):
            failures = [OSError("denied")]
            if index != 8:
                failures += [subprocess.TimeoutExpired("git", 8), 128]
            for failure in failures:
                self.failed_probe, self.failure = self.probes[index], failure
                with self.subTest(probe=self.failed_probe, failure=failure), mock.patch.object(
                        repositories.subprocess, "run", side_effect=self.run_probe) as run:
                    with self.assertRaises(RepositoryError) as caught:
                        self.registry.observe_submission_base(self.checkout)
                    error = caught.exception
                    self.assertEqual(error.code, "repository.staleness_unverifiable")
                    self.assertIn(str(self.checkout), error.detail)
                    self.assertIn(" ".join(self.failed_probe[:2]), error.detail)
                    self.assertIn("retry submission", error.detail)
                    self.assertEqual(tuple(run.call_args.args[0][3:]), self.failed_probe)

    def test_origin_failures_keep_unknown_result_and_eight_second_bound(self):
        for index in (3, 4):
            for failure in (OSError("offline"), subprocess.TimeoutExpired("git", 8), 128):
                self.failed_probe, self.failure = self.probes[index], failure
                with self.subTest(probe=self.failed_probe, failure=failure), mock.patch.object(
                        repositories.subprocess, "run", side_effect=self.run_probe):
                    self.assertEqual(self.registry.observe_submission_base(self.checkout),
                                     {"refreshed": False, "staleness_unknown": True})

    def test_detached_head_is_still_a_valid_observation(self):
        self.failed_probe, self.failure = self.probes[2], 1
        with mock.patch.object(repositories.subprocess, "run", side_effect=self.run_probe):
            self.assertEqual(self.registry.observe_submission_base(self.checkout),
                             {"refreshed": True, "staleness_unknown": False,
                              "head": self.origin})

    def test_every_registry_git_launch_uses_shared_resolver(self):
        source = Path(repositories.__file__).read_text()
        self.assertNotIn('"/usr/bin/git"', source)
        launches = [node for node in ast.walk(ast.parse(source))
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func) == "subprocess.run"]
        self.assertTrue(launches)
        for launch in launches:
            if ast.unparse(launch.args[0].elts[0]) == "'gh'":
                continue
            self.assertEqual(ast.unparse(launch.args[0].elts[0]),
                             "str(trusted_git_executable())")
