"""Prospective auto-merge gating against real temporary Git repositories."""

import copy
import inspect
import json
import os
import subprocess
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

from agentos.attention import (Notifier,
                               build_decision_notification_payload,
                               render_decision_alert)
from agentos.deploy import Deployer
from agentos.runner import verify
from agentos.runner.deliver import (
    DeliveryError, GitHubDraftRemote, PullRequestObservation,
    PullRequestOutcome, PullRequestRecord,
)
from agentos.runner.verify import (
    VerificationRunner, validate_verification_receipt,
)
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_auto_merge import (
    InstantVerificationRunner, StubRemote, recorded_blockages,
)
from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git, proposal,
)
from support import GREEN_TEST_COMMAND, use_fly_verification_boundary
from support_scorer import FakeGradeScorer

ROOT = Path(__file__).parents[1]


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def git(root, *args):
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class ProspectiveMergeGateTest(unittest.TestCase):
    def setUp(self):
        use_fly_verification_boundary(self)
        dependency_probe = mock.patch.object(
            verify, "_python_user_dependency", return_value=(None, ()))
        dependency_probe.start()
        self.dependency_probe = dependency_probe
        self.addCleanup(dependency_probe.stop)
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.origin = root / "origin.git"
        subprocess.run(["git", "init", "--bare", self.origin], check=True,
                       capture_output=True)
        self.repo = root / "repo"
        subprocess.run(["git", "clone", self.origin, self.repo], check=True,
                       capture_output=True)
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.test")
        git(self.repo, "switch", "-c", "main")
        (self.repo / "value.py").write_text("VALUE = 1\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_base.py").write_text(
            "import unittest\nfrom value import VALUE\n"
            "class T(unittest.TestCase):\n def test_value(self): self.assertGreater(VALUE, 0)\n"
        )
        (self.repo / "tools").mkdir()
        shutil.copyfile(
            ROOT / "tools" / "test_gate.py",
            self.repo / "tools" / "test_gate.py",
        )
        shutil.copyfile(
            ROOT / "tests" / "gate_manifest.json",
            self.repo / "tests" / "gate_manifest.json",
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        git(self.repo, "push", "-u", "origin", "main")
        git(self.repo, "switch", "-c", "candidate")
        (self.repo / "tests" / "test_candidate.py").write_text(
            "import unittest\nfrom value import VALUE\n"
            "class T(unittest.TestCase):\n def test_candidate(self): self.assertEqual(VALUE, 1)\n"
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "candidate")
        git(self.repo, "push", "-u", "origin", "candidate")
        self.candidate = git(self.repo, "rev-parse", "HEAD")
        self.record = PullRequestRecord(
            1, "https://example.test/1", "owner/repo", "main", "candidate",
            self.candidate, True,
        )
        self.remote = GitHubDraftRemote(self.repo)

    def tearDown(self):
        self.temp.cleanup()

    def _gate(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        before = git(self.repo, "worktree", "list", "--porcelain")
        head = git(self.repo, "rev-parse", "HEAD")
        status = git(self.repo, "status", "--porcelain")
        result = self.remote.prospective_merge_gate(self.record, **inputs)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), before)
        return result

    def test_green_gate_binds_exact_inputs_and_composition(self):
        result = self._gate()
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["candidate"], self.candidate)
        self.assertTrue(result["base"])
        self.assertTrue(result["prospective"])
        self.assertEqual(result["command"],
                         "prospective merge conflict and stale-input check")
        self.assertEqual(
            result["release_proof"], "continuous_deploy_exact_main")

    def _full_gate_receipt(self, commit, *, passed=True,
                           failed_modules=None, wedged_modules=None):
        tree = git(self.repo, "show", "-s", "--format=%T", commit)
        return {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {
                "head_commit": commit, "tree": tree,
                "command": [sys.executable, "-B", "tools/test_gate.py"],
            },
            "result": {
                "passed": passed, "exit_code": 0 if passed else 1,
                "duration_seconds": 1.25,
                "failed_modules": list(failed_modules or []),
                "wedged_modules": list(wedged_modules or []),
                "failing_tests": [],
                "shard_execution_sources": [
                    {"shard": 1, "source": "fly"},
                    {"shard": 2, "source": "mac_local"},
                    {"shard": 3, "source": "fallback"},
                ],
                "shard_counts": {"fly": 1, "mac_local": 1, "fallback": 1},
            },
        }

    def test_full_gate_binds_the_single_base_first_prospective_commit(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        gated = []

        def full_gate(commit):
            gated.append(commit)
            return self._full_gate_receipt(commit)

        result = self.remote.prospective_deploy_gate(
            self.record, **inputs, gate_candidate=full_gate)

        self.assertEqual(result["disposition"], "green")
        self.assertEqual(gated, [result["prospective"]])
        self.assertEqual(result["parents"][0], inputs["base"])
        self.assertEqual(result["tree"],
                         result["gate_receipt"]["binding"]["tree"])
        self.assertEqual(result["shard_counts"],
                         {"fly": 1, "mac_local": 1, "fallback": 1})

    def test_architecture_contract_red_never_updates_main(self):
        (self.repo / "agentos").mkdir()
        (self.repo / "agentos" / "unregistered_module.py").write_text(
            "VALUE = 'production'\n")
        git(self.repo, "add", "agentos/unregistered_module.py")
        git(self.repo, "commit", "-m", "add unregistered production module")
        git(self.repo, "push", "origin", "candidate")
        self.record = PullRequestRecord(
            self.record.number, self.record.url, self.record.repository,
            self.record.base_branch, self.record.head_branch,
            git(self.repo, "rev-parse", "HEAD"), True)
        inputs = self.remote.resolve_merge_inputs(self.record)
        before = git(self.repo, "ls-remote", "origin", "refs/heads/main")

        result = self.remote.prospective_deploy_gate(
            self.record, **inputs,
            gate_candidate=lambda commit: self._full_gate_receipt(
                commit, passed=False,
                failed_modules=["test_architecture_contract"]),
        )

        self.assertEqual(result["disposition"], "canonical_gate_failed")
        self.assertEqual(result["failed_modules"],
                         ["test_architecture_contract"])
        self.assertEqual(git(self.repo, "ls-remote", "origin",
                             "refs/heads/main"), before)

    def test_a_red_gate_only_for_environment_blockers_is_infrastructure_blocked(self):
        """2026-10-30: such reds spent the delivery attempt as a test verdict."""
        from agentos.storage.delivery_recovery_cards import operational
        inputs = self.remote.resolve_merge_inputs(self.record)
        shard = {"reason": "fly_shard_unavailable", "retryable": True}

        def gate(blockers, failed=(), wedged=()):
            def candidate(commit):
                receipt = self._full_gate_receipt(commit, passed=False, failed_modules=list(failed))
                receipt["result"].update(exit_code=75, infrastructure_blockers=blockers,
                                         wedged_modules=list(wedged))
                return receipt
            return self.remote.prospective_deploy_gate(self.record, **inputs, gate_candidate=candidate)

        blocked = gate([shard])
        self.assertEqual(blocked["disposition"], "infrastructure_blocked")
        self.assertEqual(blocked["exit_code"], 75)
        self.assertEqual(blocked["infrastructure_blockers"], [shard])
        self.assertTrue(operational(blocked))
        # 2026-11-13: a Mac outage wedges every parity module by name; the
        # gate is still environment-only, so the timed re-arm may retry it.
        mac = {"shard": 3, "modules": ["test_mac_a", "test_mac_b"], "reason": "mac_gate_unavailable",
               "retryable": True}
        outage = gate([mac], wedged=["test_mac_a", "test_mac_b"])
        self.assertEqual(outage["disposition"], "infrastructure_blocked")
        self.assertEqual(outage["wedged_modules"], ["test_mac_a", "test_mac_b"])
        self.assertTrue(operational(outage))
        for name, result in [
                ("not retryable", gate([{**shard, "retryable": False}])),
                ("candidate-caused", gate([{"reason": "native_shard_verdict_unconfirmed", "retryable": True}])),
                ("a module failed", gate([shard], failed=["test_architecture_contract"]))]:
            with self.subTest(name):
                self.assertEqual(result["disposition"], "canonical_gate_failed")
                self.assertFalse(operational(result))
        for name, result in [
                ("a wedge no blocker names", gate([mac], wedged=["test_mac_a", "test_hang"])),
                ("a Mac blocker not retryable", gate([{**mac, "retryable": False}], wedged=["test_mac_a"])),
                ("a wedge without blockers", gate([], wedged=["test_mac_a"]))]:
            with self.subTest(name):
                self.assertEqual(result["disposition"], "canonical_gate_wedged")
                self.assertFalse(operational(result))

    def test_second_delivery_resolves_first_landing_as_its_gate_base(self):
        first_inputs = self.remote.resolve_merge_inputs(self.record)
        first = self.remote.prospective_deploy_gate(
            self.record, **first_inputs,
            gate_candidate=lambda commit: self._full_gate_receipt(commit))
        landed = self.remote.push_gated_main(
            self.record, first["prospective"],
            expected_base=first_inputs["base"])
        self.assertEqual(landed["sha"], first["prospective"])

        git(self.repo, "switch", "-c", "candidate-two", first_inputs["base"])
        (self.repo / "second.py").write_text("SECOND = True\n")
        git(self.repo, "add", "second.py")
        git(self.repo, "commit", "-m", "second candidate")
        git(self.repo, "push", "-u", "origin", "candidate-two")
        second_head = git(self.repo, "rev-parse", "HEAD")
        second_record = PullRequestRecord(
            2, "https://example.test/2", "owner/repo", "main",
            "candidate-two", second_head, True)

        second_inputs = self.remote.resolve_merge_inputs(second_record)
        self.assertEqual(second_inputs["base"], landed["sha"])
        second = self.remote.prospective_deploy_gate(
            second_record, **second_inputs,
            gate_candidate=lambda commit: self._full_gate_receipt(commit))
        self.assertEqual(second["base"], landed["sha"])

    def test_verification_commands_run_against_composed_worktree_and_pass_green(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        result = self.remote.prospective_merge_gate(
            self.record, **inputs,
            verification_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]],
        )
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(result["exit_code"], 0)

    def test_verification_commands_sweep_pycache_from_composed_tree_first(self):
        """The composed scratch tree is swept of inherited tool-cache
        droppings before any lane runs, exactly like contained verification
        sweeps its own worktree — a stale __pycache__ must never be able to
        turn a green candidate into a false RECOMPOSE_BLOCKED red."""
        inputs = self.remote.resolve_merge_inputs(self.record)
        swept_existed_at_call_time = []
        real_sweep = verify.sweep_tool_cache_droppings

        def observing_sweep(worktree):
            swept_existed_at_call_time.append(worktree.is_dir())
            return real_sweep(worktree)

        with mock.patch.object(
            verify, "sweep_tool_cache_droppings", side_effect=observing_sweep,
        ) as sweep:
            result = self.remote.prospective_merge_gate(
                self.record, **inputs,
                verification_commands=[
                    [sys.executable, "-c", "import sys; sys.exit(0)"],
                ],
            )
        self.assertEqual(result["disposition"], "green")
        sweep.assert_called_once()
        swept = sweep.call_args.args[0]
        self.assertTrue(swept.as_posix().endswith("/worktree"))
        self.assertEqual(swept_existed_at_call_time, [True])

    def test_failing_verification_command_blocks_green_with_command_and_exit_code(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        failing = [sys.executable, "-c",
                   "import sys; sys.stderr.write('boom'); sys.exit(7)"]
        passing = [sys.executable, "-c", "import sys; sys.exit(0)"]
        result = self.remote.prospective_merge_gate(
            self.record, **inputs,
            verification_commands=[passing, failing],
        )
        self.assertEqual(result["disposition"], "verification_failed")
        self.assertEqual(result["verification_command"], failing)
        self.assertEqual(result["verification_exit_code"], 7)
        self.assertEqual(result["base"], inputs["base"])
        self.assertNotIn("release_proof", result)
        # Per-command observations record argv/exit_code/stdout_tail/
        # stderr_tail exactly as normal contained verification does, one
        # entry per command actually run — including the passing command
        # before the failure.
        self.assertIn("boom", result["verification_stderr_tail"])
        self.assertEqual(result["verification_stdout_tail"], "")
        self.assertEqual(result["verification_observations"], [
            {"argv": passing, "exit_code": 0,
             "stdout_tail": "", "stderr_tail": ""},
            {"argv": failing, "exit_code": 7,
             "stdout_tail": result["verification_stdout_tail"],
             "stderr_tail": result["verification_stderr_tail"]},
        ])

    def test_verification_commands_record_per_command_observations_on_green(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        ok = [sys.executable, "-c", "import sys; sys.exit(0)"]
        result = self.remote.prospective_merge_gate(
            self.record, **inputs, verification_commands=[ok],
        )
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(
            result["verification_observations"],
            [{"argv": ok, "exit_code": 0,
              "stdout_tail": "", "stderr_tail": ""}],
        )

    def test_multibyte_output_truncates_on_encoded_byte_bound(self):
        """A lane whose output is multibyte-heavy and larger than
        MAX_TAIL_BYTES must truncate on the ENCODED byte bound and decode
        with errors="replace" — never raise, and never slice the already-
        decoded text by character index — exactly matching contained
        verification's LaneObservation tail semantics."""
        inputs = self.remote.resolve_merge_inputs(self.record)
        count = verify.MAX_TAIL_BYTES  # each euro sign is 3 bytes when encoded
        script = (
            "import sys\n"
            "sys.stdout.write('\\u20ac' * " + str(count) + ")\n"
            "sys.exit(3)\n"
        )
        failing = [sys.executable, "-c", script]
        result = self.remote.prospective_merge_gate(
            self.record, **inputs, verification_commands=[failing],
        )
        self.assertEqual(result["disposition"], "verification_failed")
        full = ("€" * count).encode("utf-8")
        self.assertGreater(len(full), verify.MAX_TAIL_BYTES)
        expected = full[-verify.MAX_TAIL_BYTES:].decode("utf-8", errors="replace")
        self.assertEqual(result["verification_stdout_tail"], expected)
        self.assertEqual(
            result["verification_observations"][-1]["stdout_tail"], expected)

    def test_timeout_expired_leaves_actual_captured_output_on_tails(self):
        """A lane that emits output and then outlives its timeout must leave
        that ACTUAL captured output on the observation and on the failure
        evidence's tails — never an empty stdout with the exception string
        standing in for stderr. The bounded exception text still lands on
        the evidence 'output' field, unchanged."""
        inputs = self.remote.resolve_merge_inputs(self.record)
        script = (
            "import sys, time\n"
            "sys.stdout.write('stdout-before-timeout')\n"
            "sys.stdout.flush()\n"
            "sys.stderr.write('stderr-before-timeout')\n"
            "sys.stderr.flush()\n"
            "time.sleep(5)\n"
        )
        slow = [sys.executable, "-c", script]
        result = self.remote.prospective_merge_gate(
            self.record, **inputs, verification_commands=[slow], timeout=1,
        )
        self.assertEqual(result["disposition"], "verification_failed")
        self.assertIsNone(result["verification_exit_code"])
        self.assertIn("timed out", result["output"])
        self.assertIn("stdout-before-timeout", result["verification_stdout_tail"])
        self.assertIn("stderr-before-timeout", result["verification_stderr_tail"])
        self.assertNotIn(
            "stdout-before-timeout", result["verification_stderr_tail"])
        observation = result["verification_observations"][-1]
        self.assertIsNone(observation["exit_code"])
        self.assertEqual(
            observation["stdout_tail"], result["verification_stdout_tail"])
        self.assertEqual(
            observation["stderr_tail"], result["verification_stderr_tail"])

    def test_prospective_merge_gate_signature_is_pinned(self):
        """Existing keywords stay compatible; protected verification is opt-in."""
        parameters = inspect.signature(
            GitHubDraftRemote.prospective_merge_gate).parameters
        stripped = inspect.Signature([
            parameter.replace(annotation=inspect.Parameter.empty)
            for parameter in parameters.values()
        ])
        self.assertEqual(
            str(stripped),
            "(self, record, *, base, candidate, canonical_argv=None, "
            "verification_commands=None, timeout=300, protected_verifier=None, verified=None)",
        )

    def _reverify(self, *, facts_head, facts_base=None, command=None):
        inputs = self.remote.resolve_merge_inputs(self.record)
        facts = {"head_commit": facts_head, "base_commit": facts_base or inputs["base"],
                 "evidence_id": "evidence", "covered": []}
        command = command or ["python3", "-m", "unittest", "tests.test_candidate"]
        with mock.patch.object(self.remote, "_run_verification_commands",
                               return_value=(None, [])) as replay:
            result = self.remote.prospective_merge_gate(
                self.record, **inputs, verification_commands=[command],
                verified={"candidate": self.candidate, "facts": facts})
        return result, replay

    def test_a_replay_that_only_repeats_verification_is_skipped_and_recorded(self):
        result, replay = self._reverify(facts_head=self.candidate)
        replay.assert_not_called()
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(result["verdict_reuse"]["decision"], "reuse")
        self.assertEqual(result["verdict_reuse"]["reason"], "base_unchanged")

    def test_a_different_verified_tree_still_replays_the_commands(self):
        base = self.remote.resolve_merge_inputs(self.record)["base"]
        result, replay = self._reverify(facts_head=base)
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["reason"], "candidate_tree_changed")

    def test_a_base_move_with_unknown_reach_still_replays_the_commands(self):
        result, replay = self._reverify(facts_head=self.candidate, facts_base="0" * 40)
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["reason"], "base_move_selection_unavailable")

    UNCLASSIFIED = [sys.executable, "-c", "import sys; sys.exit(0)"]

    def test_an_unclassified_command_is_skipped_only_on_the_verified_tree_and_base(self):
        result, replay = self._reverify(facts_head=self.candidate, command=self.UNCLASSIFIED)
        replay.assert_not_called()
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(result["verdict_reuse"]["decision"], "reuse")
        self.assertEqual(result["verdict_reuse"]["reason"], "composed_tree_verified")
        self.assertEqual(result["verdict_reuse"]["run"], [])

    def test_an_unclassified_command_replays_when_the_base_moved(self):
        result, replay = self._reverify(facts_head=self.candidate, facts_base="0" * 40,
                                        command=self.UNCLASSIFIED)
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["decision"], "full_run")

    def test_an_unclassified_command_replays_on_a_different_verified_tree(self):
        base = self.remote.resolve_merge_inputs(self.record)["base"]
        result, replay = self._reverify(facts_head=base, command=self.UNCLASSIFIED)
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["reason"], "candidate_tree_changed")

    def test_an_unclassified_command_replays_when_the_composed_tree_differs(self):
        with mock.patch.object(self.remote, "_composed_tree", return_value="1" * 40):
            result, replay = self._reverify(facts_head=self.candidate, command=self.UNCLASSIFIED)
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["decision"], "full_run")

    def test_an_unclassified_command_replays_without_a_passed_verification(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        with mock.patch.object(self.remote, "_run_verification_commands",
                               return_value=(None, [])) as replay:
            result = self.remote.prospective_merge_gate(
                self.record, **inputs, verification_commands=[self.UNCLASSIFIED],
                verified={"candidate": self.candidate, "facts": None})
        replay.assert_called_once()
        self.assertEqual(result["verdict_reuse"]["reason"], "no_passed_verification")

    def test_protected_checks_gate_both_composition_paths(self):
        inputs=self.remote.resolve_merge_inputs(self.record)
        seen=[]
        def protected(root,head,gate_receipt=None):
            self.assertEqual(git(root,'rev-parse','HEAD'),head)
            seen.append((head,gate_receipt))
            return {'passed':False,'status':'failed','head_commit':head}
        result=self.remote.prospective_merge_gate(self.record,**inputs,protected_verifier=protected)
        self.assertEqual(result['disposition'],'protected_acceptance_failed')
        result=self.remote.prospective_deploy_gate(self.record,**inputs,
            gate_candidate=lambda commit:self._full_gate_receipt(commit),protected_verifier=protected)
        self.assertEqual(result['disposition'],'protected_acceptance_failed')
        self.assertEqual(len(seen),2)
        # Only the deploy gate has a canonical verdict to hand the host proof.
        self.assertIsNone(seen[0][1])
        self.assertEqual(seen[1][1],result['gate_receipt'])

    def test_verification_command_env_matches_contained_verification_contract(self):
        """The reverify child's env is assembled through the exact same
        scrub-and-passthrough contract contained verification uses: HOME
        bound to a throwaway scratch tree (never the operator's real home),
        DEVELOPER_DIR resolved through the CLT-preferring resolver, and
        PYTHONPATH resolved through the shared lane-env contract against
        the composed worktree."""
        inputs = self.remote.resolve_merge_inputs(self.record)
        probe = Path(self.temp.name) / "probe.json"
        keys = "('HOME', 'TMPDIR', 'DEVELOPER_DIR', 'PATH', 'PYTHONPATH')"
        dump = (
            "import json, os\n"
            "from pathlib import Path\n"
            "captured = {key: os.environ.get(key) for key in " + keys + "}\n"
            "captured['tools_test_gate_exists'] = ("
            "Path(os.environ['PYTHONPATH'].split(os.pathsep)[0])"
            " / 'tools' / 'test_gate.py').is_file()\n"
            "json.dump(captured, open(" + repr(probe.as_posix()) + ", 'w'))\n"
        )
        result = self.remote.prospective_merge_gate(
            self.record, **inputs,
            verification_commands=[[sys.executable, "-c", dump]],
        )
        self.assertEqual(result["disposition"], "green", result)
        observed = json.loads(probe.read_text())
        self.assertTrue(observed["HOME"])
        self.assertTrue(observed["HOME"].endswith("reverify-home"))
        self.assertEqual(observed["TMPDIR"], observed["HOME"])
        self.assertEqual(observed["PATH"], verify.SAFE_ENV["PATH"])
        developer = verify._nested_developer_directory()
        if developer is not None:
            self.assertEqual(observed["DEVELOPER_DIR"], developer.as_posix())
        else:
            self.assertIsNone(observed["DEVELOPER_DIR"])
        entries = observed["PYTHONPATH"].split(os.pathsep)
        # This fixture is not Agent OS; its test directory must not become
        # an application import root merely because a gate script exists.
        self.assertEqual(len(entries), 1)
        self.assertTrue(observed["tools_test_gate_exists"])

    def test_run_verification_commands_wires_worktree_into_scrub_and_passthrough_env(
        self,
    ):
        """The production reverify call site — GitHubDraftRemote.
        _run_verification_commands — must pass the composed tree it is
        about to run commands in as ``worktree`` to
        ``scrub_and_passthrough_env``, not just a throwaway ``home``. This
        is the wiring, not just the shared helper: a correct helper with a
        forgotten call-site kwarg would still silently drop PYTHONPATH."""
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary) / "scratch"
            scratch.mkdir()
            home = Path(temporary) / "home"
            home.mkdir()
            expected_env = verify.scrub_and_passthrough_env(
                home, worktree=scratch)
            with mock.patch.object(
                verify, "scrub_and_passthrough_env",
                wraps=verify.scrub_and_passthrough_env,
            ) as spy:
                failure, observations = self.remote._run_verification_commands(
                    scratch,
                    [[sys.executable, "-c", "import sys; sys.exit(0)"]],
                    base="deadbeef", timeout=30, home=home,
                )
        self.assertIsNone(failure)
        self.assertEqual(
            observations,
            [{"argv": [sys.executable, "-c", "import sys; sys.exit(0)"],
              "exit_code": 0, "stdout_tail": "", "stderr_tail": ""}],
        )
        spy.assert_called_once_with(home, worktree=scratch)
        self.assertEqual(
            expected_env["PYTHONPATH"],
            scratch.as_posix(),
        )

    def test_git_fixture_creating_lane_passes_reverify_like_verification(self):
        """A lane whose tests create real git commits in fixtures — the
        class of test that needs HOME and git identity available — passes
        recompose-reverify exactly when it passes contained verification."""
        # A real contained launch needs the real interpreter dependencies.
        self.dependency_probe.stop()
        lane_source = (
            "import pathlib, subprocess, sys, tempfile\n"
            "fixture = pathlib.Path(tempfile.mkdtemp()) / 'fixture'\n"
            "subprocess.run(['git', 'init', '-q', str(fixture)], check=True)\n"
            "subprocess.run(['git', '-C', str(fixture), 'config', "
            "'user.name', 't'], check=True)\n"
            "subprocess.run(['git', '-C', str(fixture), 'config', "
            "'user.email', 't@t'], check=True)\n"
            "(fixture / 'f.txt').write_text('x')\n"
            "subprocess.run(['git', '-C', str(fixture), 'add', '-A'], "
            "check=True)\n"
            "subprocess.run(['git', '-C', str(fixture), 'commit', '-qm', "
            "'x'], check=True)\n"
            "sys.exit(0)\n"
        )
        lane_command = [sys.executable, "-c", lane_source]

        contained = VerificationRunner(
            output_root=Path(self.temp.name) / "contained-evidence",
        ).run(
            argv=lane_command, cwd=self.repo,
            base_commit=self.candidate, head_commit=self.candidate,
            manifest_digest="generated:git-fixture-lane", manifest={},
            network=False,
        )
        if (contained.exit_code == 71
                and "sandbox_apply: Operation not permitted"
                in contained.stderr_tail):
            self.skipTest("outer sandbox forbids nested containment")
        self.assertTrue(contained.ok, contained.stderr_tail)

        inputs = self.remote.resolve_merge_inputs(self.record)
        result = self.remote.prospective_merge_gate(
            self.record, **inputs, verification_commands=[lane_command],
        )
        self.assertEqual(result["disposition"], "green", result)

    def test_behavioral_composition_is_left_to_exact_main_release_proof(self):
        git(self.repo, "switch", "main")
        (self.repo / "value.py").write_text("VALUE = 2\n")
        (self.repo / "tests" / "test_main.py").write_text(
            "import unittest\nfrom value import VALUE\n"
            "class T(unittest.TestCase):\n def test_main(self): self.assertEqual(VALUE, 2)\n"
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "advance main")
        git(self.repo, "push", "origin", "main")
        self.assertEqual(subprocess.run(
            ["python3", "tools/test_gate.py"],
            cwd=self.repo, capture_output=True,
        ).returncode, 0)
        result = self._gate()
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("exact merged main before deploy", result["output"])

    def test_green_result_is_invalidated_when_inputs_drift(self):
        original = self.remote.resolve_merge_inputs
        def drifting(record):
            value = original(record)
            value["base"] = "f" * 40
            return value

        inputs = original(self.record)
        self.remote.resolve_merge_inputs = drifting
        result = self.remote.prospective_merge_gate(self.record, **inputs)
        self.assertEqual(result["disposition"], "stale_inputs")
        self.assertEqual(result["exit_code"], 0)

    def test_canonical_suite_is_not_run_and_scratch_is_cleaned(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        before = git(self.repo, "worktree", "list", "--porcelain")
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if command == ["python3", "tools/test_gate.py"]:
                raise AssertionError("pre-merge canonical suite must not run")
            return real_run(command, *args, **kwargs)

        with mock.patch(
            "agentos.runner.deliver.subprocess.run", side_effect=run,
        ):
            result = self.remote.prospective_merge_gate(
                self.record, **inputs, timeout=1,
            )
        self.assertEqual(result["disposition"], "green")
        self.assertEqual(
            git(self.repo, "worktree", "list", "--porcelain"), before)

    def test_cleanup_failure_invalidates_an_otherwise_green_gate(self):
        inputs = self.remote.resolve_merge_inputs(self.record)
        real_git = self.remote._git

        def failing_remove(*args):
            if args[:3] == ("worktree", "remove", "--force"):
                raise DeliveryError("git.command_failed", "remove failed")
            return real_git(*args)

        with mock.patch.object(self.remote, "_git", side_effect=failing_remove):
            result = self.remote.prospective_merge_gate(self.record, **inputs)
        self.assertEqual(result["disposition"], "operational_failure")
        self.assertEqual(result["error_code"], "merge_gate.cleanup_failed")
        self.assertIn("remove failed", result["output"])

    def test_clean_reconciliation_pushes_scratch_commit_without_moving_checkout(self):
        original_head = git(self.repo, "rev-parse", "HEAD")
        original_status = git(self.repo, "status", "--porcelain")
        git(self.repo, "switch", "main")
        (self.repo / "main.txt").write_text("advanced\n")
        git(self.repo, "add", "main.txt")
        git(self.repo, "commit", "-m", "advance main cleanly")
        git(self.repo, "push", "origin", "main")
        git(self.repo, "switch", "candidate")

        reconciled = self.remote.merge_origin_main(original_head)

        self.assertTrue(reconciled["merged"])
        self.assertNotEqual(reconciled["head"], original_head)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), original_head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), original_status)
        self.remote.push_delivery_head(self.record, reconciled["head"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), original_head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), original_status)
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/candidate"),
                         reconciled["head"])

        with self.assertRaises(DeliveryError):
            self.remote.push_delivery_head(self.record, "0" * 40)
        with self.assertRaisesRegex(DeliveryError, "merge.invalid_delivery_head"):
            self.remote.push_delivery_head(self.record, "HEAD")


class DependencyTreeIdentityTest(unittest.TestCase):
    def test_cached_content_rechecks_bytes_mode_and_membership(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "package"
            package.mkdir()
            source = package / "source.py"
            source.write_text("VALUE = 1\n")
            original = verify._tree_identity(root)
            self.assertEqual(verify._tree_identity(root), original)
            before = source.stat()
            source.write_text("VALUE = 2\n")
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            changed = verify._tree_identity(root)
            self.assertNotEqual(changed, original)
            source.chmod(0o700)
            self.assertNotEqual(verify._tree_identity(root), changed)
            membership = verify._tree_identity(root)
            (package / "new.py").write_text("VALUE = 3\n")
            self.assertNotEqual(verify._tree_identity(root), membership)

    def test_mid_hash_content_and_symlink_replacement_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.py"
            original_digest = verify._file_digest
            for replacement in ("bytes", "symlink"):
                with self.subTest(replacement=replacement):
                    source.unlink(missing_ok=True)
                    source.write_text("VALUE = 1\n")
                    verify._tree_identity(root)  # Populate the digest cache.
                    before = source.stat()
                    def mutate(name, *metadata):
                        digest = original_digest(name, *metadata)
                        if replacement == "bytes":
                            source.write_text("VALUE = 2\n")
                            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
                        else:
                            source.unlink()
                            source.symlink_to(root / "absent")
                        return digest
                    with mock.patch.object(verify, "_file_digest", side_effect=mutate):
                        with self.assertRaises(OSError):
                            verify._tree_identity(root)


class ExactHeadReceiptAdversarialTest(unittest.TestCase):
    def setUp(self):
        use_fly_verification_boundary(self)

    def test_receipt_rejects_candidate_dependency_cwd_output_and_shape_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, evidence, dependencies = (
                root / "repo", root / "evidence", root / "dependencies")
            repo.mkdir()
            dependencies.mkdir()
            tool_bin = root / "bin"
            tool_bin.mkdir()
            compiler = tool_bin / "custom-compiler"
            compiler.write_text("#!/bin/sh\nexit 0\n")
            compiler.chmod(0o755)
            ambient_config = tool_bin / "runtime.conf"
            ambient_config.write_text("MODE=one\n")
            dependency = dependencies / "package.py"
            dependency.write_text("VALUE = 1\n")
            git(repo, "init", "-b", "main")
            tracked = repo / "tracked.txt"
            tracked.write_text("candidate\n")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c",
                "user.email=test@example.test", "commit", "-m", "candidate")
            head = git(repo, "rev-parse", "HEAD")
            argv = [sys.executable, "-c", "print('receipt proof')"]
            tool_path = f"{tool_bin}:{verify.SAFE_ENV['PATH']}"
            python_user_base, python_dependencies = (
                verify._python_user_dependency(sys.executable))
            with mock.patch.object(
                    verify, "_python_user_dependency",
                    return_value=(
                        python_user_base,
                        (*python_dependencies, dependencies),
                    )), \
                    mock.patch.object(
                        verify, "_MUTABLE_TOOL_ROOTS",
                        (*verify._MUTABLE_TOOL_ROOTS, tool_bin.as_posix()),
                    ), \
                    mock.patch.dict(
                        verify.SAFE_ENV, {"PATH": tool_path}):
                observation = VerificationRunner(output_root=evidence).run(
                    argv=argv, cwd=repo, base_commit=head,
                    head_commit=head, manifest_digest="generated:tracked",
                    manifest={}, timeout_seconds=20, network=False,
                )
            if (observation.exit_code == 71
                    and "sandbox_apply: Operation not permitted"
                    in observation.stderr_tail):
                self.skipTest("outer sandbox forbids nested containment")
            self.assertTrue(observation.ok, observation.stderr_tail)
            def validate(receipt, *, cwd=repo, base=head, timeout=20):
                print("receipt validation started", flush=True)
                with mock.patch.object(
                        verify, "_MUTABLE_TOOL_ROOTS",
                        (*verify._MUTABLE_TOOL_ROOTS, tool_bin.as_posix()),
                    ), mock.patch.dict(
                        verify.SAFE_ENV, {"PATH": tool_path}):
                    result = validate_verification_receipt(
                        receipt, cwd=cwd, argv=argv, base_commit=base,
                        head_commit=head, evidence_root=evidence,
                        network=False, timeout_seconds=timeout)
                print("receipt validation finished", flush=True)
                return result
            self.assertTrue(validate(observation.receipt))
            self.assertFalse(validate(observation.receipt, timeout=21))
            self.assertFalse(validate(
                observation.receipt, base="0" * 40))
            self.assertEqual(
                observation.receipt["binding"]["candidate_before"],
                observation.receipt["binding"]["candidate_after"])
            self.assertTrue(observation.receipt["binding"]["dependencies"])

            dependency.write_text("VALUE = 2\n")
            self.assertFalse(validate(observation.receipt))
            dependency.write_text("VALUE = 1\n")
            compiler.write_text("#!/bin/sh\nexit 1\n")
            self.assertFalse(validate(observation.receipt))
            compiler.write_text("#!/bin/sh\nexit 0\n")
            ambient_config.write_text("MODE=two\n")
            self.assertFalse(validate(observation.receipt))
            ambient_config.write_text("MODE=one\n")
            unrelated_ref = repo / ".git/refs/heads/unrelated"
            unrelated_ref.write_text(head + "\n")
            self.assertTrue(validate(observation.receipt))
            unrelated_ref.unlink()
            git_changed_during_verification = copy.deepcopy(
                observation.receipt)
            git_changed_during_verification["binding"]["git_after"] = (
                "sha256:changed")
            git_changed_during_verification["binding_digest"] = (
                verify._receipt_digest(
                    git_changed_during_verification["binding"]))
            self.assertFalse(validate(git_changed_during_verification))
            git_route_changed = copy.deepcopy(observation.receipt)
            git_route_changed["binding"]["git_route"] = {
                "digest": "sha256:changed",
            }
            git_route_changed["binding_digest"] = verify._receipt_digest(
                git_route_changed["binding"])
            self.assertFalse(validate(git_route_changed))
            redirected = root / "redirected-worktree"
            redirected.mkdir()
            (redirected / tracked.name).write_text("candidate\n")
            _git(repo, "config", "core.worktree", redirected.as_posix())
            untracked = repo / "redirected-untracked"
            untracked.write_text("dirty")
            self.assertFalse(validate(observation.receipt))
            untracked.unlink()
            _git(repo, "config", "--unset", "core.worktree")
            with mock.patch.object(
                    verify, "_system_runtime_identity",
                    return_value={"digest": "sha256:changed"}), \
                    self.assertLogs(verify.__name__, level="WARNING") as diagnostic:
                self.assertFalse(validate(observation.receipt))
            self.assertIn("binding.runtime_after differs", diagnostic.output[0])
            with mock.patch.object(verify, "_child_env", return_value={"SECRET": "do-not-log"}), \
                    self.assertLogs(verify.__name__, level="WARNING") as diagnostic:
                self.assertFalse(validate(observation.receipt))
            self.assertIn("binding.environment differs", diagnostic.output[0])
            self.assertNotIn("do-not-log", str(diagnostic.output))
            original_definition = verify._definition_identity(repo, argv)
            with mock.patch.object(
                    verify, "_definition_identity",
                    return_value={**original_definition, "digest": "changed"}):
                self.assertFalse(validate(observation.receipt))
            with mock.patch.object(verify, "_definition_identity", side_effect=OSError("do-not-log")), \
                    self.assertLogs(verify.__name__, level="WARNING") as diagnostic:
                self.assertFalse(validate(observation.receipt))
            self.assertIn("definition unavailable (OSError)", diagnostic.output[0])
            self.assertNotIn("do-not-log", str(diagnostic.output))
            untracked = repo / "untracked"
            untracked.write_text("dirty")
            with self.assertLogs(verify.__name__, level="WARNING") as diagnostic:
                self.assertFalse(validate(observation.receipt))
            self.assertIn("candidate.clean differs", diagnostic.output[0])
            untracked.unlink()
            tracked.write_text("changed\n")
            self.assertFalse(validate(observation.receipt))
            tracked.write_text("candidate\n")
            self.assertFalse(validate(observation.receipt, cwd=root))
            malformed = copy.deepcopy(observation.receipt)
            malformed.pop("binding_digest")
            self.assertFalse(validate(malformed))
            numeric_clean = copy.deepcopy(observation.receipt)
            numeric_clean["binding"]["clean_after"] = 1
            numeric_clean["binding_digest"] = verify._receipt_digest(numeric_clean["binding"])
            self.assertFalse(validate(numeric_clean))
            collision = copy.deepcopy(observation.receipt)
            collision["output"]["stderr"] = collision["output"]["stdout"]
            collision["result"]["output_digest"] = verify._receipt_digest(
                collision["output"])
            self.assertFalse(validate(collision))
            stdout = Path(observation.stdout_path)
            stdout.write_bytes(stdout.read_bytes() + b"collision")
            self.assertFalse(validate(observation.receipt))

    def test_any_run_without_receipts_fails_closed(self):
        service = SimpleNamespace(
            graph=SimpleNamespace(neighbors=mock.Mock(return_value=[])))
        allocation = SimpleNamespace(
            worktree_path="/unused", base_commit="a" * 40)
        for payload in (
            {"run_dir": "/unused"},
            {
                "verification_receipt_schema":
                    verify.VERIFICATION_RECEIPT_SCHEMA,
                "run_dir": "/unused",
            },
        ):
            run = SimpleNamespace(id="run", payload=payload)
            self.assertFalse(MissionService._verification_receipts_valid(
                service, run, allocation,
                {"verification_commands": [["python3", "test.py"]]},
                "b" * 40, narrower=lambda _allocation, _head, commands: commands,
            ))


class GatedStubRemote(StubRemote):
    def __init__(self, root, disposition="green", **kwargs):
        super().__init__(root, **kwargs)
        self.disposition = disposition
        self.gate_calls = 0
        self.canonical_argv_calls = []
        self.verification_commands_calls = []

    def resolve_merge_inputs(self, record):
        return {"base": "b" * 40, "candidate": record.head_commit}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None, verification_commands=None, **_options):
        self.gate_calls += 1
        self.canonical_argv_calls.append(canonical_argv)
        self.verification_commands_calls.append(verification_commands)
        return {"command": " ".join(canonical_argv or []),
                "base": base, "candidate": candidate, "prospective": "c" * 40,
                "exit_code": 0 if self.disposition == "green" else 1,
                "output": "gate diagnostic", "disposition": self.disposition}

    def merge_exact_head(self, record, *, expected_base=None):
        return super().merge_exact_head(record)


class MechanicalGateStubRemote(GatedStubRemote):
    """Full-gate/main-push seam for service-level merge authority tests."""

    def __init__(self, root, disposition="green"):
        super().__init__(root, disposition=disposition)
        self.prospective = "c" * 40
        self.gated_bases = []
        self.main = "b" * 40

    def resolve_merge_inputs(self, record):
        return {"base": self.main, "candidate": record.head_commit}

    def prospective_deploy_gate(self, record, *, base, candidate,
                                gate_candidate, protected_verifier=None):
        self.gate_calls += 1
        self.gated_bases.append(base)
        self.prospective = f"{self.gate_calls:040x}"
        receipt = gate_candidate(self.prospective)
        result = receipt["result"]
        gate = {
            "command": " ".join(receipt["binding"]["command"]),
            "base": base, "candidate": candidate,
            "prospective": self.prospective,
            "tree": receipt["binding"]["tree"],
            "parents": [base, candidate],
            "exit_code": result["exit_code"],
            "elapsed_seconds": result["duration_seconds"],
            "failed_modules": result["failed_modules"],
            "wedged_modules": result["wedged_modules"],
            "shard_execution_sources": result["shard_execution_sources"],
            "shard_counts": result["shard_counts"],
            "gate_receipt": receipt,
            "disposition": self.disposition,
        }
        if protected_verifier is not None:
            checked = protected_verifier(self.repository_root, self.prospective)
            gate['protected_acceptance'] = checked
            if not checked['passed']:
                gate['disposition'] = 'protected_acceptance_failed'
        return gate

    def push_gated_main(self, record, prospective, *, expected_base):
        self.push_calls += 1
        if self.main != expected_base:
            raise DeliveryError("merge.base_changed")
        self.main = prospective
        return {"merged": True, "reason": "ok", "sha": prospective,
                "base": expected_base, "mechanical": True}


class MainMovesDuringGateRemote(MechanicalGateStubRemote):
    """Main moves while each of the first ``moves`` gates runs."""

    def __init__(self, root, *, moves):
        super().__init__(root)
        self.moves = moves

    def prospective_deploy_gate(self, record, **options):
        gate = super().prospective_deploy_gate(record, **options)
        if self.moves:
            self.moves -= 1
            self.main = f"{self.moves:x}" * 40
            gate.update(disposition="stale_inputs",
                        live=self.resolve_merge_inputs(record))
        return gate


class CompletionGatedRemote(GatedStubRemote):
    def __init__(self, root, outcomes, **kwargs):
        super().__init__(root, **kwargs)
        self.outcomes = list(outcomes)
        self.observation_calls = 0
        self.resolve_calls = 0

    def observe_pull_request_completion(self, record):
        index = min(self.observation_calls, len(self.outcomes) - 1)
        outcome = self.outcomes[index]
        self.observation_calls += 1
        state = {
            PullRequestOutcome.OPEN: "OPEN",
            PullRequestOutcome.CLOSED_UNMERGED: "CLOSED",
            PullRequestOutcome.MERGED: "MERGED",
            PullRequestOutcome.AMBIGUOUS: "CLOSED",
        }[outcome]
        return PullRequestObservation(
            repository=record.repository, number=record.number,
            reviewed_head=record.head_commit, outcome=outcome, state=state,
            head_commit=record.head_commit,
            closed_at=("2026-08-13T12:00:00Z"
                       if outcome is PullRequestOutcome.CLOSED_UNMERGED else None),
            merged_at=("2026-08-13T12:00:00Z"
                       if outcome is PullRequestOutcome.MERGED else None),
            mergeable="MERGEABLE", merge_state_status="CLEAN",
            merge_commit=("f" * 40
                          if outcome is PullRequestOutcome.MERGED else None),
            base_branch=record.base_branch,
        )

    def resolve_merge_inputs(self, record):
        self.resolve_calls += 1
        return super().resolve_merge_inputs(record)


class ProspectiveServiceFixture:
    """The repository and Build helpers both service classes below share.
    A class supplies setUp (self.root, self.graph, self.state_root) and
    _service."""

    def _init_repository(self, repo):
        self.repo = repo
        self.repo.mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_green.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            " def test_green(self): self.assertTrue(True)\n")
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("hi\n")
        # No `make`: the Linux gate image does not install it.
        (self.repo / "AGENTS.md").write_text(
            f"Canonical verification command: `{GREEN_TEST_COMMAND}`\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        _git(self.repo, "remote", "add", "origin", "https://github.com/t/t.git")

    def _draft_ready(self, remote, *, grant=False, fast_lane=False):
        def factory(root):
            remote.repository_root = Path(root)
            return remote
        service = self._service(
            oracle_transports={"stub": StubOracle("stub", [proposal()]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": StubEngine(GOOD_SCRIPT)}, remote_factory=factory,
        )
        # These cases exercise composition/merge semantics. Exact receipt
        # creation and MissionService consumption have dedicated real tests in
        # this module, so keep repeated mission setup on the explicit fast seam.
        service._verification_receipts_valid = lambda *args, **kwargs: True
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        if grant:
            service.merge_grants.set(
                active=True, scope="prospective gate test",
                granted_by="brian", repos=["t/t"])
        return service, self._start_on_service(service, fast_lane=fast_lane)

    def _start_on_service(self, service, *, fast_lane):
        with mock.patch(
                "agentos.service.policy_mod.fast_path_enabled",
                return_value=fast_lane):
            view = service.new_idea(
                idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
            mission_id = view["mission_id"]
            service.approve(
                mission_id=mission_id, digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"])
            with mock.patch(
                    "agentos.runner.verify.VerificationRunner",
                    InstantVerificationRunner):
                service.start_run(mission_id=mission_id)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    view = service.poll(mission_id=mission_id)
                    if view["state"] in {"DRAFT_READY", "MERGED", "FAILED",
                                          "WAITING", "RECOVERY_REQUIRED"}:
                        return view
                    time.sleep(.1)
        self.fail("mission did not finish")

    def _gate_receipts(self):
        return [n for n in self.graph.nodes_of_type("Receipt", limit=100)
                if n.payload.get("effect") == "prospective_merge_gate"]

    @staticmethod
    def _stub_deploy_receipt(commit, *, passed=True, failed_modules=None):
        return {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {
                "head_commit": commit, "tree": "t" * 40,
                "command": [sys.executable, "-B", "tools/test_gate.py"],
            },
            "result": {
                "passed": passed, "exit_code": 0 if passed else 1,
                "duration_seconds": 2.5,
                "failed_modules": list(failed_modules or []),
                "wedged_modules": [], "failing_tests": [],
                "shard_execution_sources": [
                    {"shard": 1, "source": "fallback"}],
                "shard_counts": {"fly": 0, "mac_local": 0, "fallback": 1},
            },
        }

    def _gate_candidate(self, commit, **_options):
        # The native lane also passes the gate lock wait and extra modules.
        return self._stub_deploy_receipt(commit)

    def _declare_deploy_gate(self):
        (self.repo / "AGENTS.md").write_text(
            "Canonical verification command: `python3 tools/test_gate.py`\n")
        _git(self.repo, "add", "AGENTS.md")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "declare deploy gate")

class ProspectiveMergeServiceTest(ProspectiveServiceFixture, NativeGraphCase):
    def setUp(self):
        super().setUp()
        use_fly_verification_boundary(self)
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self._init_repository(self.root.resolve() / "repo")
        self.state_root = self.root / "state"

    def _service(self, **overrides):
        """A service on the native graph whose host may open this repository."""
        service = self.make_service(**overrides)
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host,
            self.repo.as_posix(), self.project)
        # Delivery binds the PR to the project's catalog repository identity;
        # set it on this disposable project only.
        self.admin.execute(
            "UPDATE agentos.projects SET provider=%s,provider_repository_id=%s"
            " WHERE workspace_id=%s AND id=%s",
            ("github", "123", self.scope.workspace, self.project))
        return service

    def test_fast_lane_mechanically_lands_without_review_or_merge_decision(self):
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)
        with mock.patch.object(
                Deployer, "evaluate_candidate_gate",
                side_effect=self._gate_candidate):
            service, view = self._draft_ready(
                remote, grant=True, fast_lane=True)
        self.assertEqual(view["state"], "MERGED", view)
        receipts = self._gate_receipts()
        self.assertEqual(len(receipts), 1)
        merge_receipt = service._receipt_for(view["run_id"], "merge")
        gated_sha = receipts[0].payload["prospective"]
        self.assertEqual(gated_sha, remote.main)
        self.assertEqual(gated_sha, merge_receipt.payload["sha"])
        reviews = self.graph.nodes_of_type("Review", limit=50)
        self.assertFalse(any(node.payload.get("approve") for node in reviews))
        # The native store carries the merge itself on a delivery card in
        # merge mode; a blockage or an owner recovery card must not appear.
        decisions = self.graph.nodes_of_type("Decision", limit=100)
        self.assertFalse(any(
            node.payload.get("kind") == "auto_merge_blocked"
            or (node.payload.get("kind") == "delivery_recovery"
                and node.payload.get("delivery_mode") != "merge")
            for node in decisions), [node.payload for node in decisions])

    def _land_while_main_moves(self, moves):
        self._declare_deploy_gate()
        remote = MainMovesDuringGateRemote(self.repo, moves=moves)
        with mock.patch.object(
                Deployer, "evaluate_candidate_gate",
                side_effect=self._gate_candidate):
            _service, view = self._draft_ready(
                remote, grant=True, fast_lane=True)
        receipts = sorted(self._gate_receipts(),
                          key=lambda node: node.payload["attempt"])
        return remote, view, receipts

    def test_main_moving_during_the_gate_regates_the_newest_main_once(self):
        remote, view, receipts = self._land_while_main_moves(1)
        self.assertEqual(view["state"], "MERGED", view)
        self.assertEqual([(node.payload["attempt"], node.payload["disposition"])
                          for node in receipts],
                         [(1, "stale_inputs"), (2, "green")])
        self.assertEqual(remote.gated_bases, ["b" * 40, "0" * 40])
        self.assertEqual(remote.main, receipts[1].payload["prospective"])

    def test_main_moving_during_both_gates_still_blocks(self):
        remote, view, receipts = self._land_while_main_moves(2)
        self.assertEqual(view["state"], "DRAFT_READY", view)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.gated_bases, ["b" * 40, "1" * 40])
        self.assertEqual([node.payload["disposition"] for node in receipts],
                         ["stale_inputs", "stale_inputs"])

    def test_a_core_release_cannot_hand_off_between_the_merge_gate_and_its_push(self):
        # PR 1917 (2026-11-22): a release waiting on the gate lock took it the
        # moment the merge gate passed and restarted the core before the push.
        from agentos import deploy
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)
        roots, seen = [], []

        def gate(commit, **_options):
            root = roots[0] if roots else None
            if root is None:
                seen.append("no service")
            else:
                try:
                    with deploy.merge_handoff(root, exclusive=True):
                        seen.append("free")
                except deploy.FlyGateUnavailable:
                    seen.append("held")
            return self._stub_deploy_receipt(commit)

        make = self.make_service

        def remembering(**overrides):
            service = make(**overrides)
            roots.append(service.state_root)
            return service
        with mock.patch.object(self, "make_service", side_effect=remembering), \
                mock.patch.object(Deployer, "evaluate_candidate_gate", side_effect=gate):
            _service, view = self._draft_ready(remote, grant=True, fast_lane=False)
        self.assertEqual(view["state"], "MERGED", view)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {"held"}, "the release waits while the merge gate runs")
        with deploy.merge_handoff(roots[0], exclusive=True):
            pass  # the push is done, so the release may hand off

    def test_the_merge_gate_scopes_its_plan_against_the_gated_main(self):
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)
        bases = []

        def gate(commit, **options):
            bases.append(options.get("scope_base"))
            return self._stub_deploy_receipt(commit)
        with mock.patch.object(Deployer, "evaluate_candidate_gate", side_effect=gate):
            _service, view = self._draft_ready(remote, grant=True, fast_lane=False)
        self.assertEqual(view["state"], "MERGED", view)
        self.assertTrue(bases)
        self.assertEqual(bases, remote.gated_bases[:len(bases)],
                         "each merge gate plans against the main it composes onto")

    def test_guarded_review_exists_before_full_gate_starts(self):
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)

        def gate_after_review(commit, **_options):
            reviews = self.graph.nodes_of_type("Review", limit=50)
            self.assertTrue(any(node.payload.get("approve") for node in reviews))
            return self._stub_deploy_receipt(commit)

        with mock.patch.object(
                Deployer, "evaluate_candidate_gate",
                side_effect=gate_after_review):
            _service, view = self._draft_ready(
                remote, grant=True, fast_lane=False)
        self.assertEqual(view["state"], "MERGED", view)

    def test_grant_covered_legacy_landing_runs_host_obligations_before_push(self):
        from agentos import host_proof

        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)
        proposed = proposal()
        criterion = 'Native recovery proof passes on the composed candidate'
        proposed['mission']['success_criteria'].append(criterion)
        proposed['mission']['criterion_obligations'] = [{
            'criterion': criterion, 'required_proof_type': 'command',
            'stage': 'pre_landing', 'environment': 'host',
            'command': ['python3', '-B', '-m', 'unittest', 'tests.test_native', '-v']}]
        # Required host proofs now run on the verified candidate before
        # review; this disposable repository has no gate manifest or module,
        # so that route is stubbed green and landing still checks the
        # composed commit itself.
        candidate_runner = mock.Mock(return_value={'passed': True, 'exit_code': 0, 'tests_run': 1})
        with mock.patch(__name__ + '.proposal', return_value=proposed), \
             mock.patch('agentos.host_proof.run_check', candidate_runner):
            service, view = self._draft_ready(remote)
        self.assertEqual(view['state'], 'DRAFT_READY', view)
        self.assertEqual({tuple(call.args[1]) for call in candidate_runner.call_args_list},
                         {('test_native',)})
        service.merge_grants.set(active=True, scope='host proof required',
                                 granted_by='brian', repos=['t/t'])
        run_id = view['run_id']
        reviewed = service._approved_review_head(run_id)
        host_runner = mock.Mock(return_value={'passed': False, 'exit_code': 1, 'tests_run': 1})
        compose = host_proof.composition_verifier
        with mock.patch.object(Deployer, 'evaluate_candidate_gate',
                side_effect=self._gate_candidate), \
             mock.patch('agentos.host_proof.composition_verifier',
                side_effect=lambda *args, **kwargs: compose(*args, **kwargs, runner=host_runner)), \
             mock.patch('agentos.host_proof.capture', side_effect=[
                 f'{1:040x}'.encode(), b'', f'{1:040x}'.encode(), b'']), \
             recorded_blockages(service) as recorded:
            result = service.merge_delivered(view['mission_id'], delegated_by='brian')
        # The native store reports the one recorded attempt; the reason it
        # settled on is the blockage it recorded.
        self.assertEqual(result, {'merged': False, 'reason': 'delivery_attempt_recorded'})
        self.assertEqual([row['reason'] for row in recorded], ['protected_acceptance_failed'])
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.main, 'b' * 40)
        host_runner.assert_called_once()
        receipt = self._gate_receipts()[-1]
        host = receipt.payload['protected_acceptance']['host_proofs']
        self.assertEqual(host['candidate_head'], reviewed)
        self.assertEqual(host['checked_head'], receipt.payload['prospective'])
        self.assertFalse(host['results'][0]['passed'])

    def test_architecture_contract_blockage_keeps_main_at_gated_base(self):
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(
            self.repo, disposition="canonical_gate_failed")
        with mock.patch.object(
                Deployer, "evaluate_candidate_gate",
                side_effect=lambda commit, **_options: self._stub_deploy_receipt(
                    commit, passed=False,
                    failed_modules=["test_architecture_contract"])):
            service, view = self._draft_ready(
                remote, grant=True, fast_lane=True)

        self.assertEqual(view["state"], "DRAFT_READY", view)
        self.assertEqual(remote.main, "b" * 40)
        self.assertEqual(remote.push_calls, 0)
        receipt = self._gate_receipts()[0]
        self.assertEqual(receipt.payload["failed_modules"],
                         ["test_architecture_contract"])
        blockage = [
            node for node in self.graph.nodes_of_type("Decision", limit=100)
            if node.payload.get("kind") == "auto_merge_blocked"]
        self.assertEqual(len(blockage), 1)

    def test_repository_lock_gates_second_delivery_on_first_landed_sha(self):
        self._declare_deploy_gate()
        remote = MechanicalGateStubRemote(self.repo)
        first_service, first = self._draft_ready(remote, fast_lane=True)
        second_service, second = self._draft_ready(remote, fast_lane=True)
        first_service.merge_grants.set(
            active=True, scope="concurrent prospective gate test",
            granted_by="brian", repos=["t/t"])
        results = []

        def land(service, view):
            results.append(service.merge_delivered(
                view["mission_id"], delegated_by="grant", automatic=True))

        with mock.patch.object(
                Deployer, "evaluate_candidate_gate",
                side_effect=self._gate_candidate):
            threads = [
                threading.Thread(target=land, args=(first_service, first)),
                threading.Thread(target=land, args=(second_service, second)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["merged"] for result in results), results)
        self.assertEqual(remote.gated_bases[0], "b" * 40)
        self.assertEqual(remote.gated_bases[1], results[0]["sha"])

    def test_service_persists_and_consumes_exact_verification_receipt(self):
        service = self._service()
        head = _git(self.repo, "rev-parse", "HEAD")
        command = ["/usr/bin/true"]
        mission = self.mission(
            "receipt-integration-mission", goal="prove receipt integration",
            payload={"verification_commands": [command], "network": False})
        run_id = "receipt-integration-run"
        allocation = WorktreeAllocation(
            run_id=run_id, repository_root=self.repo.as_posix(),
            base_commit=head, branch_name="main",
            worktree_path=self.repo.as_posix(), created_at="test",
        )
        run_dir = self.state_root / "runs" / run_id
        run = self.graph.put_node("Run", {
            "run_dir": run_dir.as_posix(),
            "allocation": allocation.to_dict(),
            "verification_receipt_schema":
                verify.VERIFICATION_RECEIPT_SCHEMA,
        }, {"creator": "test"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        observation = VerificationRunner(
            output_root=run_dir / "verification",
        ).run(
            argv=command, cwd=self.repo, base_commit=head,
            head_commit=head, manifest_digest="generated",
            manifest={}, network=False,
        )
        if (observation.exit_code == 71
                and "sandbox_apply: Operation not permitted"
                in observation.stderr_tail):
            self.skipTest("outer sandbox forbids nested containment")
        self.assertTrue(observation.ok, observation.stderr_tail)
        service._persist_verification_receipts(
            mission.id, run, [observation.to_dict()])
        receipts = [
            node for _, node in self.graph.neighbors(
                run.id, edge_type="receipt_of", direction="in")
            if node.type == "Receipt"
            and node.payload.get("effect") == "verification"
        ]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            receipts[0].payload["schema"],
            verify.VERIFICATION_RECEIPT_SCHEMA,
        )
        self.assertEqual(
            receipts[0].payload["binding"]["argv"],
            command,
        )
        self.assertEqual(
            receipts[0].payload["binding"]["network"], "denied")
        self.assertTrue(service._verification_receipts_valid(
            run, allocation, dict(mission.payload), head))
        _git(self.repo, "update-ref", "refs/heads/unrelated", head)
        self.assertTrue(service._verification_receipts_valid(
            run, allocation, dict(mission.payload), head))
        _git(self.repo, "update-ref", "-d", "refs/heads/unrelated")

    def test_green_merges_exactly_once_with_append_only_evidence(self):
        remote = GatedStubRemote(self.repo)
        service, view = self._draft_ready(remote)
        result = service.merge_delivered(view["mission_id"], delegated_by="brian")
        self.assertTrue(result["merged"])
        self.assertEqual((remote.gate_calls, remote.merge_calls), (1, 1))
        receipts = self._gate_receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].payload["base"], "b" * 40)
        self.assertEqual(service.merge_delivered(
            view["mission_id"], delegated_by="again")["reason"], "already_merged")
        self.assertEqual((remote.gate_calls, remote.merge_calls), (1, 1))
        self.assertEqual(len(self._gate_receipts()), 1)

    def test_closed_draft_short_circuits_before_any_prospective_gate(self):
        remote = CompletionGatedRemote(
            self.repo, [PullRequestOutcome.CLOSED_UNMERGED])
        service, view = self._draft_ready(remote)

        with recorded_blockages(service) as recorded:
            first = service.merge_delivered(
                view["mission_id"], delegated_by="brian")
            second = service.merge_delivered(
                view["mission_id"], delegated_by="again")

        # The native attempt reads the PR before it reserves anything; the
        # closed read records the close-out and reserves no attempt. The
        # first call reports that close-out, not lock contention
        # (merge_busy, 2026-11-20), and the retry answers from it.
        self.assertFalse(first["merged"], first)
        self.assertEqual(first["reason"], "observed_closed", first)
        self.assertEqual(recorded, [])
        self.assertEqual(second["reason"], "observed_closed")
        self.assertEqual(first["receipt_id"], second["receipt_id"])
        self.assertEqual(service.show(view["mission_id"])["state"], "CANCELLED")
        self.assertEqual((remote.resolve_calls, remote.gate_calls,
                          remote.merge_calls), (0, 0, 0))
        closed = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == "pull_request_closed"
        ]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].payload["repository"], "t/t")
        self.assertEqual(closed[0].payload["number"], 7)
        pulls = [
            node for node in self.graph.nodes_of_type("PullRequest", limit=20)
        ]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(closed[0].payload["head_commit"],
                         pulls[0].payload["head_commit"])

    def test_guarded_retry_reobserves_before_second_gate(self):
        remote = CompletionGatedRemote(
            self.repo,
            [PullRequestOutcome.OPEN, PullRequestOutcome.CLOSED_UNMERGED],
            disposition="verification_failed",
        )
        service, view = self._draft_ready(remote)

        with mock.patch.object(
                MissionService, "_recorded_lane",
                return_value={"workflow_mode": "guarded"}), \
                recorded_blockages(service) as recorded:
            result = service.merge_delivered(
                view["mission_id"], delegated_by="brian")

        # Native: open before the attempt, closed before the second gate,
        # and closed again when the attempt settles the close-out.
        self.assertEqual(result["reason"], "delivery_attempt_recorded")
        self.assertEqual(recorded, [])
        self.assertEqual(remote.observation_calls, 3)
        self.assertEqual(remote.gate_calls, 1)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(len(self._gate_receipts()), 1)
        self.assertEqual(service.show(view["mission_id"])["state"], "CANCELLED")

    def test_red_never_merges_and_unchanged_retry_reuses_blockage(self):
        remote = GatedStubRemote(self.repo, disposition="canonical_gate_failed")
        service, view = self._draft_ready(remote)
        with recorded_blockages(service) as recorded:
            first = service.merge_delivered(view["mission_id"], delegated_by="brian")
            second = service.merge_delivered(view["mission_id"], delegated_by="again")
        # The native store allows one attempt per reviewed head: the retry
        # finds it recorded and neither gates nor blocks again.
        self.assertEqual(first["reason"], "delivery_attempt_recorded")
        self.assertEqual([row["reason"] for row in recorded], ["canonical_gate_failed"])
        self.assertEqual(second["reason"], "delivery_attempt_already_recorded")
        self.assertEqual((remote.gate_calls, remote.merge_calls), (1, 0))
        self.assertEqual(len(self._gate_receipts()), 1)

    def test_foreign_repository_without_command_does_not_use_agentos_fallback(self):
        (self.repo / "AGENTS.md").unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "remove canonical declaration")
        remote = GatedStubRemote(
            self.repo, disposition="canonical_gate_unavailable")
        service, view = self._draft_ready(remote)
        class Recording:
            channel_id = "apns"
            def deliver(self, node): return {"ok": True}
            def deliver_notification(self, notification): return {"ok": True}
        service.notifier = Notifier(self.graph, channels=[Recording()])

        with mock.patch("urllib.request.urlopen") as urlopen, \
                recorded_blockages(service) as recorded:
            urlopen.return_value.__enter__.return_value.status = 200
            result = service.merge_delivered(
                view["mission_id"], delegated_by="brian")

        self.assertEqual(result["reason"], "delivery_attempt_recorded")
        self.assertEqual([row["reason"] for row in recorded],
                         ["canonical_gate_unavailable"])
        # The native composition gate names no command at all (the real
        # remote ignores one), so the AgentOS fallback never reaches it.
        self.assertEqual(remote.canonical_argv_calls, [None])
        self.assertEqual(remote.merge_calls, 0)
        receipt = self._gate_receipts()[0]
        self.assertIn("command", receipt.payload)
        self.assertEqual(receipt.payload["command"], "")
        decisions = [node for node in self.graph.nodes_of_type("Decision", limit=50)
                     if node.payload.get("kind") == "auto_merge_blocked"]
        self.assertEqual(len(decisions), 1)
        absent = "no canonical verification command observed for this repository"
        self.assertEqual(decisions[0].payload["gate_command"], absent)
        self.assertEqual(decisions[0].payload["diagnostic"], "gate diagnostic")
        self.assertIn(absent, decisions[0].payload["why_now"])
        urlopen.assert_not_called()
        queued = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == "decision_push_scheduled"
            and node.payload.get("decision") == decisions[0].id
            and node.payload.get("channel") == "apns"
        ]
        self.assertEqual(len(queued), 1)
        # Byte-exact channel copy is owned by tests/test_attention.py (the
        # semantic notification contract). This module asserts only that the
        # alert carries the gate blocker's substance.
        # contract_version 2 projects a BREVITY body for channels; the
        # blocker substance lives on the semantic payload's reason field.
        payload = build_decision_notification_payload(decisions[0])
        self.assertIn("add greeting file", payload["reason"])
        self.assertIn("https://example.test/pr/7", payload["reason"])
        self.assertIn(
            "canonical composition gate blocked auto-merge: "
            "canonical_gate_unavailable", payload["reason"])
        self.assertIn(absent, payload["reason"])
        self.assertIn("gate diagnostic", payload["reason"])


if __name__ == "__main__":
    unittest.main()
