"""The operator rails tool must make the correct procedure the only one.

Fully hermetic: no serve, no network. Git operations run against small
temp repositories; subprocess seams (run_unittest, run_landclean,
run_mcpcall) are monkeypatched exactly like tools/fastlane.py's seams in
tests/test_fastlane_tool.py.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agentos import policy as policy_mod

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "operator_tool", ROOT / "tools/operator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True)


def git_out(cwd: Path, *args: str) -> str:
    return git(cwd, *args).stdout.strip()


class OperatorTestCase(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def run_capture(self, fn, *args, **kwargs):
        output = io.StringIO()
        with redirect_stdout(output):
            code = fn(*args, **kwargs)
        return code, output.getvalue()

    def make_clone(self, baselines: dict) -> Path:
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "-b", "main", "--bare", "origin.git")
        seed = self.base / "seed"
        (seed / "tools").mkdir(parents=True)
        (seed / "tools" / "slopcheck_baselines.json").write_text(
            json.dumps(baselines, indent=1) + "\n")
        (seed / "work.txt").write_text("v1\n")
        git(seed, "init", "-q", "-b", "main")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "remote", "add", "origin", str(origin))
        git(seed, "push", "-q", "origin", "main")
        clone = self.base / "clone"
        git(self.base, "clone", "-q", str(origin), "clone")
        (clone / "work.txt").write_text("v2\n")
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "work")
        return clone


class ProveTest(OperatorTestCase):
    def make_worktree(self):
        worktree = self.base / "wt"
        (worktree / "tests").mkdir(parents=True)
        return worktree

    def write_module(self, worktree, name, body):
        (worktree / "tests" / f"{name}.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            f"    def test_it(self):\n        {body}\n")

    def test_real_exit_code_propagates_from_passing_module(self):
        worktree = self.make_worktree()
        self.write_module(worktree, "test_fake_pass",
                          "import subprocess; self.assertEqual(subprocess.check_output("
                          "['python3', '-c', 'print(42)'], text=True).strip(), '42')")
        code, out = self.run_capture(
            self.tool.prove, str(worktree), ["test_fake_pass"])
        self.assertEqual(code, 0)
        self.assertIn("REAL_EXIT=0", out)

    def test_real_exit_code_propagates_from_failing_module(self):
        worktree = self.make_worktree()
        self.write_module(worktree, "test_fake_fail", "self.fail('red')")
        code, out = self.run_capture(
            self.tool.prove, str(worktree), ["test_fake_fail"])
        self.assertEqual(code, 1)
        self.assertIn("REAL_EXIT=1", out)
        # The failure this kills: the tool's exit IS the child's exit,
        # never a pipe tail's.
        self.assertEqual(out.rstrip().splitlines()[-1], "REAL_EXIT=1")

    def test_child_env_is_exactly_the_allowlist(self):
        worktree = self.make_worktree()
        seen = {}

        def capture(argv, *, cwd, env):
            seen["argv"], seen["cwd"], seen["env"] = argv, cwd, env
            return subprocess.CompletedProcess(argv, 0, "ok\n", None)

        with mock.patch.object(self.tool, "run_unittest", capture):
            code, _ = self.run_capture(
                self.tool.prove, str(worktree), ["test_x", "test_y"])
        self.assertEqual(code, 0)
        env = seen["env"]
        self.assertEqual(
            set(env),
            {"HOME", "PATH", "PYTHONPATH", "PYTHONFAULTHANDLER",
             "AGENTOS_STATE_ROOT", "AGENTOS_DISK_FLOOR_BYTES"})
        self.assertEqual(env["AGENTOS_DISK_FLOOR_BYTES"], "0")
        self.assertEqual(env["HOME"], os.environ.get("HOME", ""))
        self.assertEqual(env["PATH"], self.tool.PROVE_PATH)
        self.assertEqual(env["PYTHONPATH"], f"{worktree}:{worktree}/tests")
        self.assertEqual(env["PYTHONFAULTHANDLER"], "1")
        state_root = Path(env["AGENTOS_STATE_ROOT"])
        self.assertTrue(state_root.is_dir())
        self.assertTrue(state_root.name.startswith("operator-prove-"))
        self.assertEqual(seen["cwd"], str(worktree))
        self.assertEqual(
            seen["argv"],
            [self.tool.PROVE_PYTHON, "-B", "-m", "unittest", "test_x", "test_y"])

    def test_output_tail_has_a_complete_private_artifact(self):
        worktree = self.make_worktree()
        body = ''.join(f'line {number}\n' for number in range(100))
        with mock.patch.object(self.tool, 'run_unittest', return_value=subprocess.CompletedProcess([], 1, body)):
            code, output = self.run_capture(self.tool.prove, str(worktree), ['test_fixture'])
        artifact = Path(next(line.split('=', 1)[1] for line in output.splitlines() if line.startswith('FULL_OUTPUT=')))
        self.assertEqual(code, 1)
        self.assertEqual(artifact.read_text(), body)
        self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('line 0\n', output)
        self.assertIn('line 99\n', output)

    def test_refuses_the_shared_checkout_itself(self):
        shared = self.base / "shared"
        inside = shared / "agentos"
        inside.mkdir(parents=True)
        runner = mock.Mock()
        with mock.patch.object(self.tool, "SHARED_CHECKOUT", str(shared)), \
                mock.patch.object(self.tool, "run_unittest", runner):
            code, out = self.run_capture(
                self.tool.prove, str(inside), ["test_x"])
        self.assertEqual(code, 2)
        self.assertIn("refusing", out)
        runner.assert_not_called()

    def test_allows_worktrees_under_the_shared_checkout(self):
        shared = self.base / "shared"
        worktree = shared / ".claude" / "worktrees" / "wt"
        worktree.mkdir(parents=True)
        completed = subprocess.CompletedProcess([], 0, "ok\n", None)
        with mock.patch.object(self.tool, "SHARED_CHECKOUT", str(shared)), \
                mock.patch.object(self.tool, "run_unittest",
                                  return_value=completed):
            code, _ = self.run_capture(
                self.tool.prove, str(worktree), ["test_x"])
        self.assertEqual(code, 0)


class LandTest(OperatorTestCase):
    def setUp(self):
        super().setUp()
        # The pre-landing pass spawns the worktree's release gate; the
        # landing tests below fake it as green unless they test it.
        self.prelanding = mock.Mock(return_value=0)
        patcher = mock.patch.object(self.tool, "run_prelanding", self.prelanding)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_landing_preserves_baselines_and_creates_no_extra_commit(self):
        clone = self.make_clone(
            {"hotspots": {"agentos/hot.py": {"loc": 100}},
             "near_clone_lines": 7})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        landed = {}

        def fake_landclean(worktree, shas, serial=False):
            landed["worktree"], landed["shas"] = worktree, shas
            landed["serial"] = serial
            return 0

        with mock.patch.object(self.tool, "run_landclean", fake_landclean):
            code, out = self.run_capture(self.tool.land, str(clone))
        self.assertEqual(code, 0)
        self.assertEqual(
            git_out(clone, "log", "-1", "--format=%s"),
            "work")
        self.assertEqual(git_out(clone, "status", "--porcelain"), "")
        recorded = json.loads(
            (clone / "tools" / "slopcheck_baselines.json").read_text())
        self.assertEqual(recorded["hotspots"]["agentos/hot.py"]["loc"], 100)
        self.assertEqual(git_out(clone, "rev-parse", "HEAD"), work_sha)
        self.assertEqual(landed["shas"], [work_sha])
        self.assertEqual(Path(landed["worktree"]), clone)
        self.assertFalse(landed["serial"])

    def test_serial_flag_reaches_landclean(self):
        clone = self.make_clone({})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        landed = {}

        def fake_landclean(worktree, shas, serial=False):
            landed["shas"], landed["serial"] = shas, serial
            return 0

        with mock.patch.object(self.tool, "run_landclean", fake_landclean), \
                mock.patch.object(self.tool, "run_prelanding", return_value=0):
            code, out = self.run_capture(
                self.tool.main, ["land", str(clone), "--expect", "1", "--serial", "--foreground"])
        self.assertEqual(code, 0)
        self.assertEqual(landed, {"shas": [work_sha], "serial": True})
        self.assertIn("--serial", out)

    def test_run_landclean_forwards_the_serial_flag(self):
        with mock.patch.object(self.tool.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0)) as run:
            self.tool.run_landclean(Path("/worktree"), ["a" * 40], True)
            self.tool.run_landclean(Path("/worktree"), ["a" * 40])
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["--serial", "a" * 40])

    def test_observed_landing_contains_only_the_requested_commit(self):
        clone = self.make_clone({})
        base = git_out(clone, "rev-parse", "origin/main")
        head = git_out(clone, "rev-parse", "HEAD")
        git(clone, "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.tool._observe_landed_commits(clone, base, [head]), [head])

    def test_landclean_failure_propagates_without_mutating_worktree(self):
        clone = self.make_clone(
            {"hotspots": {"agentos/hot.py": {"loc": 111}},
             "near_clone_lines": 7})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        landed = {}

        def fake_landclean(worktree, shas, serial=False):
            landed["shas"] = shas
            return 7

        with mock.patch.object(self.tool, "run_landclean", fake_landclean):
            code, out = self.run_capture(self.tool.land, str(clone))
        self.assertEqual(code, 7)
        self.assertEqual(git_out(clone, "rev-parse", "HEAD"), work_sha)
        self.assertEqual(
            git_out(clone, "log", "-1", "--format=%s"), "work")
        self.assertEqual(landed["shas"], [work_sha])
        self.prelanding.assert_not_called()

    def test_expect_mismatch_refuses_before_landing(self):
        clone = self.make_clone(
            {"hotspots": {"agentos/hot.py": {"loc": 100}},
             "near_clone_lines": 7})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        landclean = mock.Mock()
        with mock.patch.object(self.tool, "run_landclean", landclean):
            code, out = self.run_capture(
                self.tool.land, str(clone), expect=5)
        self.assertEqual(code, 2)
        self.assertIn("refusing", out)
        landclean.assert_not_called()
        self.assertEqual(git_out(clone, "rev-parse", "HEAD"), work_sha)

    def test_failed_prelanding_refuses_before_any_compose_when_strict(self):
        clone = self.make_clone({})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        self.prelanding.return_value = 2
        landclean = mock.Mock(return_value=0)
        with mock.patch.object(self.tool, "run_landclean", landclean):
            code, out = self.run_capture(self.tool.land, str(clone), expect=1, strict_prelanding=True)
        self.assertEqual(code, 2)
        self.assertIn("refusing: pre-landing check failed", out)
        landclean.assert_not_called()
        self.prelanding.assert_called_once_with(
            clone, git_out(clone, "rev-parse", "origin/main"))
        self.assertEqual(git_out(clone, "rev-parse", "HEAD"), work_sha)

    def test_default_landing_omits_duplicate_prelanding(self):
        clone = self.make_clone({})
        self.prelanding.side_effect = AssertionError("optional pre-landing pass ran")
        landclean = mock.Mock(return_value=0)
        with mock.patch.object(self.tool, "run_landclean", landclean):
            code, out = self.run_capture(self.tool.land, str(clone), expect=1)
        self.assertEqual(code, 0)
        self.prelanding.assert_not_called()
        landclean.assert_called_once()

    def test_passing_prelanding_proceeds_to_landclean(self):
        clone = self.make_clone({})
        order = []
        self.prelanding.side_effect = lambda *_: order.append("prelanding") or 0
        with mock.patch.object(self.tool, "run_landclean",
                               lambda *_: order.append("landclean") or 0):
            code, _ = self.run_capture(
                self.tool.main, ["land", str(clone), "--strict-prelanding", "--foreground"])
        self.assertEqual(code, 0)
        self.assertEqual(order, ["prelanding", "landclean"])

    def test_skip_prelanding_bypasses_loudly(self):
        clone = self.make_clone({})
        landclean = mock.Mock(return_value=0)
        with mock.patch.object(self.tool, "run_landclean", landclean):
            code, out = self.run_capture(
                self.tool.main, ["land", str(clone), "--skip-prelanding", "--foreground"])
        self.assertEqual(code, 0)
        self.assertIn("PRE-LANDING CHECK SKIPPED (--skip-prelanding)", out)
        self.prelanding.assert_not_called()
        landclean.assert_called_once()


class RunPrelandingTest(OperatorTestCase):
    """The pre-landing pass runs with the deploy job's environment, like landclean."""

    def write_plist(self, variables):
        import plistlib
        path = self.base / "deploy.plist"
        path.write_bytes(plistlib.dumps({"EnvironmentVariables": variables}))
        return path

    def test_prelanding_gets_the_deploy_job_environment(self):
        plist = self.write_plist({"DEVELOPER_DIR": "/Library/Developer/CommandLineTools",
                                  "AGENTOS_POSTGRES_CONFIG": "/secret/config"})
        ran = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with mock.patch("tools.fastlane.DEPLOY_JOB_PLIST", plist), \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(self.tool.subprocess, "run", ran):
            os.environ.pop("DEVELOPER_DIR", None)
            self.assertEqual(self.tool.run_prelanding(self.base, "a" * 40), 0)
        env = ran.call_args.kwargs["env"]
        self.assertEqual(env["DEVELOPER_DIR"], "/Library/Developer/CommandLineTools")
        self.assertNotEqual(env.get("AGENTOS_POSTGRES_CONFIG"), "/secret/config")

    def test_unreadable_deploy_job_environment_refuses_prelanding(self):
        ran = mock.Mock()
        with mock.patch("tools.fastlane.DEPLOY_JOB_PLIST", self.base / "missing.plist"), \
                mock.patch.object(self.tool.subprocess, "run", ran):
            code, out = self.run_capture(self.tool.run_prelanding, self.base, "a" * 40)
        self.assertEqual(code, 2)
        self.assertIn("LANDING_ENV_UNAVAILABLE", out)
        ran.assert_not_called()


class AuditTest(OperatorTestCase):
    def make_repos(self):
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "-b", "main", "--bare", "origin.git")
        seed = self.base / "seed"
        seed.mkdir()
        content = "def special_symbol_xyz():\n    return 1\n"
        (seed / "keepme.py").write_text(content)
        git(seed, "init", "-q", "-b", "main")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "remote", "add", "origin", str(origin))
        git(seed, "push", "-q", "origin", "main")
        checkout = self.base / "checkout"
        git(self.base, "clone", "-q", str(origin), "checkout")
        # origin/main advances after the clone: the checkout is stale.
        (seed / "other.txt").write_text("advance\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "advance")
        git(seed, "push", "-q", "origin", "main")
        return checkout, len(content)

    def test_origin_main_is_the_authority_not_the_working_tree(self):
        checkout, size = self.make_repos()
        stale_head = git_out(checkout, "rev-parse", "HEAD")
        # Deleted in the working tree, but present on origin/main: the
        # audit must still say EXISTS — the working tree is never truth.
        (checkout / "keepme.py").unlink()
        code, out = self.run_capture(
            self.tool.audit,
            ["keepme.py", "special_symbol_xyz", "missing/nope.py"],
            repo=str(checkout))
        self.assertEqual(code, 0)
        tip = git_out(checkout, "rev-parse", "origin/main")
        self.assertIn(f"AUTHORITY: origin/main @ {tip}", out)
        self.assertNotEqual(stale_head, tip)
        self.assertIn(f"keepme.py: EXISTS on origin/main ({size} bytes)",
                      out)
        self.assertIn("missing/nope.py: MISSING on origin/main", out)
        hit_lines = [line for line in out.splitlines()
                     if "special_symbol_xyz" in line and "keepme.py" in line]
        self.assertTrue(hit_lines, out)

    def test_stale_head_warning_names_both_shas(self):
        checkout, _ = self.make_repos()
        stale_head = git_out(checkout, "rev-parse", "HEAD")
        code, out = self.run_capture(
            self.tool.audit, ["keepme.py"], repo=str(checkout))
        self.assertEqual(code, 0)
        tip = git_out(checkout, "rev-parse", "origin/main")
        warnings = [line for line in out.splitlines()
                    if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn(stale_head, warnings[0])
        self.assertIn(tip, warnings[0])

    def test_current_head_gets_no_warning(self):
        checkout, _ = self.make_repos()
        git(checkout, "fetch", "-q", "origin")
        git(checkout, "merge", "-q", "--ff-only", "origin/main")
        code, out = self.run_capture(
            self.tool.audit, ["keepme.py"], repo=str(checkout))
        self.assertEqual(code, 0)
        self.assertNotIn("WARNING", out)


class AnswerTest(OperatorTestCase):
    def setUp(self):
        super().setUp()
        self.sleeps = []
        self.stub_time = types.SimpleNamespace(
            sleep=self.sleeps.append)

    def completed(self, returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def test_retries_connection_refused_then_succeeds(self):
        calls = []

        def route(arguments):
            calls.append(arguments)
            if len(calls) < 3:
                return self.completed(
                    1, stderr="ConnectionRefusedError: connection refused")
            return self.completed(0, stdout='{"ok": true}')

        with mock.patch.object(self.tool, "run_mcpcall", route), \
                mock.patch.object(self.tool, "time", self.stub_time):
            code, out = self.run_capture(
                self.tool.answer, "01ABC", "resume", retries=4)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps,
                         [self.tool.RETRY_DELAY_SECONDS] * 2)
        self.assertEqual(
            calls[0], {"decision_id": "01ABC", "choice": "resume"})
        self.assertIn("attempt 3: answered", out)

    def test_already_answered_is_success(self):
        route = mock.Mock(return_value=self.completed(
            1, stderr='tool error: {"error": "decision.already_answered"}'))
        with mock.patch.object(self.tool, "run_mcpcall", route), \
                mock.patch.object(self.tool, "time", self.stub_time):
            code, out = self.run_capture(
                self.tool.answer, "01ABC", "resume")
        self.assertEqual(code, 0)
        self.assertEqual(route.call_count, 1)
        self.assertEqual(self.sleeps, [])
        self.assertIn("already_answered", out)

    def test_retries_exhausted_is_a_real_failure(self):
        route = mock.Mock(return_value=self.completed(1, stdout=""))
        with mock.patch.object(self.tool, "run_mcpcall", route), \
                mock.patch.object(self.tool, "time", self.stub_time):
            code, out = self.run_capture(
                self.tool.answer, "01ABC", "resume", retries=3)
        self.assertEqual(code, 1)
        self.assertEqual(route.call_count, 3)
        self.assertEqual(len(self.sleeps), 2)
        self.assertIn("giving up after 3 attempt(s)", out)

    def test_non_retryable_error_fails_immediately(self):
        route = mock.Mock(return_value=self.completed(
            1, stderr="tool error: decision.not_found"))
        with mock.patch.object(self.tool, "run_mcpcall", route), \
                mock.patch.object(self.tool, "time", self.stub_time):
            code, out = self.run_capture(
                self.tool.answer, "01ABC", "resume", retries=4)
        self.assertEqual(code, 1)
        self.assertEqual(route.call_count, 1)
        self.assertEqual(self.sleeps, [])
        self.assertIn("non-retryable", out)


class InspectTest(OperatorTestCase):
    """The diagnosis bundle is read-only and separates FLAG from failure."""

    def make_checkout(self):
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "-b", "main", "--bare", "origin.git")
        seed = self.base / "seed"
        seed.mkdir()
        (seed / "a.txt").write_text("a\n")
        git(seed, "init", "-q", "-b", "main")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "remote", "add", "origin", str(origin))
        git(seed, "push", "-q", "origin", "main")
        checkout = self.base / "checkout"
        git(self.base, "clone", "-q", str(origin), "checkout")
        return checkout

    def state_dir(self, attestation: dict | None) -> Path:
        state = self.base / "state"
        state.mkdir(exist_ok=True)
        if attestation is not None:
            (state / "continuous-deploy.json").write_text(
                json.dumps(attestation))
        else:
            (state / "continuous-deploy.json").unlink(missing_ok=True)
        return state

    def api(self, overrides: dict | None = None):
        routes = {
            "/api/v1/readiness": {
                "status": "ready", "build": {"commit": "abcd1234"}},
            "/api/agent/v1/decisions": [],
            "/api/agent/v1/missions?limit=100": {"missions": []},
        }
        routes.update(overrides or {})
        self.fetches = []

        def fetch(route, **kwargs):
            self.fetches.append((route, kwargs))
            value = routes[route]
            if isinstance(value, Exception):
                raise value
            return value
        return fetch

    def test_healthy_bundle_reports_every_surface_and_exits_zero(self):
        checkout = self.make_checkout()
        tip = git_out(checkout, "rev-parse", "origin/main")
        # The served build is the deployed truth: a stale local attestation
        # loses, and the core has no local attestation at all.
        for attestation in ({"deployed_commit": "0" * 40}, None):
            state = self.state_dir(attestation)
            api = self.api({"/api/v1/readiness": {"status": "ready", "build": {"commit": tip}}})
            with mock.patch.object(self.tool, "STATE_DIR", state), \
                    mock.patch.object(self.tool, "fetch_api", api):
                code, out = self.run_capture(
                    self.tool.inspect, repo=str(checkout))
            self.assertEqual(code, 0, attestation)
        self.assertIn(f"AUTHORITY: origin/main @ {tip}", out)
        self.assertIn(f"DEPLOYED: {tip}", out)
        self.assertIn("LAG: 0 commit(s) undeployed", out)
        self.assertIn(f"READINESS: ready (build {tip})", out)
        self.assertIn("OPEN DECISIONS: 0", out)
        self.assertIn("ACTIVE MISSIONS: 0", out)
        self.assertIn("CHECKOUT: 0 dirty path(s)", out)
        self.assertNotIn("FLAG:", out)

    def test_parked_red_and_lag_are_flags_not_failures(self):
        checkout = self.make_checkout()
        deployed = git_out(checkout, "rev-parse", "origin/main")
        (checkout / "b.txt").write_text("b\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-q", "-m", "ahead")
        git(checkout, "push", "-q", "origin", "main")
        state = self.state_dir({
            "deployed_commit": deployed,
            "failed_candidate": {"commit": "badc0ffe",
                                 "detail": "tests.test_x red"},
        })
        import urllib.error
        body = io.BytesIO(json.dumps({
            "status": "degraded",
            "build": {"commit": deployed[:8]}}).encode())
        api = self.api({"/api/v1/readiness": urllib.error.HTTPError(
            "http://x/api/v1/readiness", 503, "unavailable", {}, body)})
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", api):
            code, out = self.run_capture(
                self.tool.inspect, repo=str(checkout))
        self.assertEqual(code, 0)
        self.assertIn("FLAG: deploy gate parked red on badc0ffe: "
                      "tests.test_x red", out)
        self.assertIn("LAG: 1 commit(s) undeployed", out)
        self.assertIn("FLAG: deployed build is 1 commit(s) behind", out)
        self.assertIn("FLAG: readiness is 'degraded', not 'ready'", out)

    def test_unavailable_observations_exit_nonzero(self):
        checkout = self.make_checkout()
        state = self.state_dir(None)  # no attestation file

        def down(route, **kwargs):
            raise OSError("connection refused")
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", down):
            code, out = self.run_capture(
                self.tool.inspect, repo=str(checkout))
        self.assertEqual(code, 1)
        self.assertIn("DEPLOYED: unavailable", out)
        self.assertIn("READINESS: unavailable", out)
        self.assertIn("OPEN DECISIONS: unavailable", out)

    def test_active_missions_are_named_and_terminal_ones_excluded(self):
        checkout = self.make_checkout()
        tip = git_out(checkout, "rev-parse", "origin/main")
        state = self.state_dir({"deployed_commit": tip})
        api = self.api({"/api/agent/v1/missions?limit=100": {
            "missions": [
                {"mission_id": "01RUN", "state": "RUNNING", "goal": "fix x"},
                {"mission_id": "01OLD", "state": "MERGED", "goal": "done"},
            ]}})
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", api):
            code, out = self.run_capture(
                self.tool.inspect, repo=str(checkout))
        self.assertEqual(code, 0)
        self.assertIn("ACTIVE MISSIONS: 1", out)
        self.assertIn("01RUN RUNNING fix x", out)
        self.assertNotIn("01OLD", out)


class PreflightTest(OperatorTestCase):
    """The verdict names the rule, the enforcement, and the way out."""

    def policy_api(self, patterns, attestation: dict | None = None):
        state = self.base / "state"
        state.mkdir(exist_ok=True)
        if attestation is not None:
            (state / "continuous-deploy.json").write_text(
                json.dumps(attestation))

        def fetch(route, **kwargs):
            assert route == "/api/agent/v1/policy"
            return {"workflow.guarded_paths": {"value": patterns}}
        return state, fetch

    def test_unguarded_paths_allow_direct_repair(self):
        state, fetch = self.policy_api(["agentos/service.py"])
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", fetch):
            code, out = self.run_capture(
                self.tool.preflight, ["docs/OPERATIONS.md", "tools/x.py"])
        self.assertEqual(code, 0)
        self.assertIn("DIRECT_REPAIR_ALLOWED", out)

    def test_governance_floor_remains_protected_with_empty_live_patterns(self):
        state, fetch = self.policy_api([])
        for path in ("agentos/governance_contracts.py", "agentos/", "."):
            with self.subTest(path=path), mock.patch.object(self.tool, "STATE_DIR", state), \
                    mock.patch.object(self.tool, "fetch_api", fetch):
                code, out = self.run_capture(self.tool.preflight, [path])
                self.assertEqual(code, 2)
                self.assertIn("governance floor matches", out)

    def test_guarded_overlap_names_rule_enforcement_and_step(self):
        state, fetch = self.policy_api(
            ["agentos/web/*", "agentos/service.py"])
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", fetch):
            code, out = self.run_capture(
                self.tool.preflight,
                ["agentos/web/fonts/deep/file.css", "docs/x.md"])
        self.assertEqual(code, 2)
        self.assertIn("PROTECTED_BOUNDARY", out)
        self.assertIn("workflow.guarded_paths matches "
                      "agentos/web/fonts/deep/file.css "
                      "(pattern agentos/web/*)", out)
        self.assertIn("enforcement:", out)
        self.assertIn("smallest step:", out)

    def test_routing_authority_surfaces_report_protected_boundary(self):
        """An operator asking about either routing authority surface —
        Mission validation or routing resolution — is told PROTECTED_BOUNDARY
        before editing, under the live registry default rather than a
        hand-written pattern list."""
        patterns = list(
            policy_mod.REGISTRY["workflow.guarded_paths"].default)
        for path in ("agentos/mission.py", "agentos/routing_ledger.py"):
            with self.subTest(path=path):
                state, fetch = self.policy_api(patterns)
                with mock.patch.object(self.tool, "STATE_DIR", state), \
                        mock.patch.object(self.tool, "fetch_api", fetch):
                    code, out = self.run_capture(self.tool.preflight, [path])
                self.assertEqual(code, 2)
                self.assertIn("PROTECTED_BOUNDARY", out)
                self.assertIn(
                    f"workflow.guarded_paths matches {path} (pattern {path})",
                    out)
                self.assertIn("enforcement: guarded lane", out)

    def test_unrelated_path_stays_direct_repair_under_live_defaults(self):
        """The same live defaults that protect the authority surfaces leave
        an unrelated path directly repairable, so the verdict stays a signal
        rather than a blanket refusal."""
        patterns = list(
            policy_mod.REGISTRY["workflow.guarded_paths"].default)
        state, fetch = self.policy_api(patterns)
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", fetch):
            code, out = self.run_capture(
                self.tool.preflight,
                ["docs/OPERATIONS.md", "agentos/mission_pages.py"])
        self.assertEqual(code, 0)
        self.assertIn("DIRECT_REPAIR_ALLOWED", out)

    def test_local_failed_candidate_is_diagnostic_not_target_authority(self):
        state, fetch = self.policy_api(["agentos/service.py"], attestation={
            "target": "https://old-host.invalid",
            "failed_candidate": {"commit": "badc0ffe", "detail": "red"}})
        for target in ("https://core.example.invalid", "http://127.0.0.1:8080"):
            for path, expected in (("docs/x.md", 0), ("agentos/service.py", 2)):
                with self.subTest(target=target, path=path), \
                        mock.patch.object(self.tool, "STATE_DIR", state), \
                        mock.patch.object(self.tool, "SERVE_BASE", target), \
                        mock.patch.object(self.tool, "fetch_api", fetch):
                    code, out = self.run_capture(self.tool.preflight, [path])
                self.assertEqual(code, expected)
                self.assertIn("local diagnostic:", out)
                self.assertIn("failed candidate badc0ffe", out)
                self.assertIn(f"not bound to selected target {target}", out)
                self.assertNotIn("POLICY_CONFLICT", out)
                self.assertNotIn("main is parked", out)
                if expected == 2:
                    self.assertIn("workflow.guarded_paths matches agentos/service.py", out)

    def test_bad_local_attestation_does_not_change_policy_classification(self):
        state, fetch = self.policy_api([])
        path = state / "continuous-deploy.json"
        for body in ("{broken", "[]", '{"failed_candidate": "bad"}', None):
            if body is None:
                path.unlink(missing_ok=True)
                path.mkdir()
            else:
                path.write_text(body)
            with self.subTest(body=body), mock.patch.object(self.tool, "STATE_DIR", state), \
                    mock.patch.object(self.tool, "fetch_api", fetch):
                code, out = self.run_capture(self.tool.preflight, ["docs/x.md"])
            self.assertEqual(code, 0)
            self.assertNotIn("local diagnostic:", out)

    def test_unobservable_policy_refuses_rather_than_guessing(self):
        def down(route, **kwargs):
            raise OSError("connection refused")
        state, _ = self.policy_api([], attestation={
            "failed_candidate": {"commit": "local-red"}})
        with mock.patch.object(self.tool, "STATE_DIR", state), \
                mock.patch.object(self.tool, "fetch_api", down):
            code, out = self.run_capture(
                self.tool.preflight, ["docs/x.md"])
        self.assertEqual(code, 1)
        self.assertIn("POLICY: unavailable", out)


class LandingQueueTest(OperatorTestCase):
    """land --queue appends the exact commit set; drain lands each request
    through the ordinary land path and records what happened."""

    def setUp(self):
        super().setUp()
        from tools import landing_queue
        self.queue = landing_queue
        self.state = self.base / "state"
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}))
        self.root = landing_queue.default_root()
        self.sleeps: list[float] = []
        self.enterContext(mock.patch.object(landing_queue.time, "sleep", self.sleeps.append))
        self.enterContext(mock.patch.object(self.tool, "run_prelanding",
                                            mock.Mock(side_effect=AssertionError("queued, not landed"))))
        self.enterContext(mock.patch.object(self.tool, "run_landclean",
                                            mock.Mock(side_effect=AssertionError("queued, not landed"))))

    def pushed(self, sha="0123456789ab"):
        return subprocess.CompletedProcess([], 0, f"gate green\nPUSHED {sha}\n", "")

    def queued(self, clone: Path, expect: int = 1) -> dict:
        code, out = self.run_capture(self.tool.land, str(clone), expect=expect, queue=True)
        self.assertEqual(code, 0, out)
        [request] = self.queue.pending(self.root)
        return request

    def results(self) -> dict:
        return {path.stem: json.loads(path.read_text())
                for path in (self.root / "results").glob("*.json")}

    def test_queue_appends_the_commit_set_and_returns_at_once(self):
        clone = self.make_clone({"near_clone_lines": 7})
        work_sha = git_out(clone, "rev-parse", "HEAD")
        code, out = self.run_capture(self.tool.land, str(clone), expect=1, queue=True)
        self.assertEqual(code, 0)
        self.assertIn("queued 000001", out)
        [request] = self.queue.pending(self.root)
        self.assertEqual((request["worktree"], request["shas"], request["head"], request["expect"]),
                         (str(clone), [work_sha], work_sha, 1))
        # The expect guard still applies before anything is queued.
        code, out = self.run_capture(self.tool.land, str(clone), expect=2, queue=True)
        self.assertEqual(code, 2)
        self.assertEqual(len(self.queue.pending(self.root)), 1)

    def test_drain_lands_requests_in_order_and_records_the_pushed_commit(self):
        clone = self.make_clone({"near_clone_lines": 7})
        first = self.queued(clone)
        other = self.base / "other"
        git(self.base, "clone", "-q", str(self.base / "origin.git"), "other")
        git(other, "commit", "-q", "--allow-empty", "-m", "one")
        git(other, "commit", "-q", "--allow-empty", "-m", "two")
        code, _ = self.run_capture(self.tool.land, str(other), expect=2, queue=True)
        self.assertEqual(code, 0)
        landed: list[tuple] = []

        def fake_land(request):
            landed.append((Path(request["worktree"]), request["expect"]))
            return self.pushed(f"{len(landed):012x}")

        with mock.patch.object(self.queue, "run_land", fake_land):
            code, out = self.run_capture(self.queue.drain, self.root, once=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(landed, [(clone, 1), (other, 2)])
        results = self.results()
        self.assertEqual(results["000001"]["status"], "pushed")
        self.assertEqual(results["000001"]["pushed"], f"{1:012x}")
        self.assertEqual(results["000001"]["shas"], first["shas"])
        self.assertEqual(results["000002"]["pushed"], f"{2:012x}")
        self.assertEqual(self.queue.pending(self.root), [])
        self.assertEqual(sorted(p.stem for p in (self.root / "done").glob("*.json")),
                         ["000001", "000002"])
        self.assertIn("000001 PUSHED", out)

    def test_drain_refuses_a_moved_worktree_without_landing_it(self):
        clone = self.make_clone({"near_clone_lines": 7})
        request = self.queued(clone)
        git(Path(request["candidate"]), "commit", "-q", "--allow-empty", "-m", "moved after submission")
        with mock.patch.object(self.queue, "run_land",
                               side_effect=AssertionError("must not land")) as land:
            code, out = self.run_capture(self.queue.drain, self.root, once=True)
        self.assertEqual(code, 1)
        self.assertEqual(land.call_count, 0)
        result = self.results()["000001"]
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["reason"], "landing_candidate_changed")
        self.assertIn("REFUSED: landing_candidate_changed", out)

    def test_drain_records_a_refusal_with_the_red_lane(self):
        clone = self.make_clone({"near_clone_lines": 7})
        self.queued(clone)
        red = subprocess.CompletedProcess(
            [], 2, "composing\nRED: test_structure_ratchet_lane failed\nnot pushed\n", "")
        with mock.patch.object(self.queue, "run_land", return_value=red):
            code, out = self.run_capture(self.queue.drain, self.root, once=True)
        self.assertEqual(code, 1)
        result = self.results()["000001"]
        self.assertEqual((result["status"], result["exit_code"], result["pushed"]),
                         ("refused", 2, None))
        self.assertIn("test_structure_ratchet_lane", result["output_tail"])
        self.assertIn("test_structure_ratchet_lane", out)

    def test_drain_retries_a_busy_landing_lock(self):
        clone = self.make_clone({"near_clone_lines": 7})
        self.queued(clone)
        busy = subprocess.CompletedProcess(
            [], 2, "LANDING-LOCK BUSY (held by operator pid 7); not composed\n", "")
        with mock.patch.object(self.queue, "run_land", return_value=busy) as land:
            code, _ = self.run_capture(self.queue.drain, self.root, once=True, wait=5)
        self.assertEqual(code, 0)
        self.assertEqual(land.call_count, 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.results()["000001"]["status"], "waiting")
        [request] = self.queue.pending(self.root)
        self.assertGreater(request["due_at"], self.queue.time.time())
        with mock.patch.object(self.queue, "run_land", side_effect=AssertionError("not due")):
            self.queue.drain(self.root, once=True)
        request["due_at"] = 0
        self.queue._write_json(self.root / "requests" / "000001.json", request)
        with mock.patch.object(self.queue, "run_land", return_value=self.pushed()):
            self.assertEqual(self.queue.drain(self.root, once=True), 0)
        self.assertEqual(self.results()["000001"]["pushed"], "0123456789ab")

    def test_drain_route_reports_an_empty_queue(self):
        code, out = self.run_capture(self.tool.main, ["drain", "--once"])
        self.assertEqual(code, 0)
        self.assertEqual(self.queue.pending(self.root), [])


class MainDispatchTest(OperatorTestCase):
    def test_answer_route_parses_retries(self):
        route = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, '{"ok": true}', ""))
        with mock.patch.object(self.tool, "run_mcpcall", route):
            code, _ = self.run_capture(
                self.tool.main,
                ["answer", "01ABC", "resume", "--retries", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(route.call_count, 1)

    def test_prove_route_passes_modules_through(self):
        worktree = self.base / "wt"
        worktree.mkdir()
        completed = subprocess.CompletedProcess([], 3, "tail\n", None)
        with mock.patch.object(self.tool, "run_unittest",
                               return_value=completed) as runner:
            code, out = self.run_capture(
                self.tool.main, ["prove", str(worktree), "test_a", "test_b"])
        self.assertEqual(code, 3)
        self.assertIn("REAL_EXIT=3", out)
        self.assertEqual(
            runner.call_args.args[0][-2:], ["test_a", "test_b"])


if __name__ == "__main__":
    unittest.main()
