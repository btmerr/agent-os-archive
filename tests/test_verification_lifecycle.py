"""Adversarial verification process-lifecycle non-regression tests."""

from __future__ import annotations

import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agentos.policy import ERR_UNKNOWN_KEY, PolicyError, PolicyStore, REGISTRY, _coerce as policy_coerce
from agentos.runner import verify
from agentos.runner.verify import VerificationRunner
from agentos.test_impact import run_verification_commands
from tests.support import git


DARWIN_CONTAINMENT = (
    sys.platform == "darwin" and Path(verify.SANDBOX_EXEC).is_file()
)


def lifecycle(**overrides: int | float) -> dict[str, int | float]:
    values: dict[str, int | float] = {
        "capture_limit_bytes": 32_768,
        "rlimit_cpu_seconds": 0,
        "rlimit_address_bytes": 1_099_511_627_776,
        "rlimit_nproc": 1024,
        "term_grace_seconds": 0.1,
        "post_kill_reap_seconds": 0.1,
    }
    values.update(overrides)
    return values


def lifecycle_candidate(root: Path) -> tuple[Path, str]:
    worktree = root / "worktree"
    worktree.mkdir()
    git(worktree, "init", "-b", "main")
    (worktree / "candidate").write_text("proof\n", encoding="utf-8")
    git(worktree, "add", "candidate")
    git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
        "commit", "-qm", "candidate")
    head = git(worktree, "rev-parse", "HEAD")
    return worktree, head


def contained_observation(
    root: Path, argv: list[str], *, timeout: float,
    policy: dict[str, int | float],
):
    worktree, head = lifecycle_candidate(root)
    with mock.patch.object(
        verify, "_verification_lifecycle_policy", return_value=policy,
    ):
        observation = VerificationRunner(output_root=root / "evidence").run(
            argv=argv, cwd=worktree, base_commit=head, head_commit=head,
            manifest_digest="lifecycle-test", manifest={},
            timeout_seconds=timeout,
        )
    if (observation.exit_code == 71
            and "sandbox_apply: Operation not permitted"
            in observation.stderr_tail):
        raise unittest.SkipTest("outer sandbox forbids nested Seatbelt")
    return observation


class CaptureDrainTests(unittest.TestCase):
    def test_stop_before_pump_runs_preserves_buffered_child_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            capture = verify._CappedCapture(path, limit=1024)
            os.write(capture.write_fd, b"machine-cell-ok")
            capture.close_parent_writer()
            # A completed child can outpace scheduling of the drain thread.
            capture.force_close()
            capture._pump()
            self.assertEqual(path.read_bytes(), b"machine-cell-ok")

    def test_stopped_capture_does_not_wait_for_an_idle_descendant_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            capture = verify._CappedCapture(path, limit=1024)
            try:
                capture.force_close()
                capture._pump()
                self.assertEqual(path.read_bytes(), b"")
                self.assertTrue(capture._read_closed)
            finally:
                capture.close_parent_writer()

    def test_stopped_capture_retains_its_size_bound_and_truncation_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            capture = verify._CappedCapture(path, limit=32)
            os.write(capture.write_fd, b"x" * 128)
            capture.close_parent_writer()
            capture.force_close()
            capture._pump()
            self.assertEqual(len(path.read_bytes()), 32)
            self.assertTrue(capture.truncated)


class MachineCellVerificationLifecycleTests(unittest.TestCase):
    def test_machine_cell_runs_directly_with_shared_sealed_environment(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            argv = ["/bin/sh", "-c", "printf machine-cell-ok"]
            policy = lifecycle()
            built_environments: list[dict[str, str]] = []
            launched_environments: list[dict[str, str]] = []
            launched_argv: list[list[str]] = []
            build_child_env = verify._child_env
            run_process = verify._run_contained_process

            def recording_child_env(*args, **kwargs):
                environment = build_child_env(*args, **kwargs)
                built_environments.append(environment.copy())
                return environment

            def recording_run_process(command, **kwargs):
                launched_argv.append(list(command))
                launched_environments.append(kwargs["env"].copy())
                return run_process(command, **kwargs)

            with mock.patch.object(verify.sys, "platform", "linux"), \
                    mock.patch.dict(os.environ, {
                        verify.VERIFICATION_CONTAINMENT_ENV:
                            verify.MACHINE_CELL_PROVIDER,
                    }), mock.patch.object(
                        verify, "_child_env", side_effect=recording_child_env,
                    ), mock.patch.object(
                        verify, "_run_contained_process",
                        side_effect=recording_run_process,
                    ):
                observation = contained_observation(
                    root, argv, timeout=5, policy=policy,
                )
                self.assertTrue(observation.ok, observation.stderr_tail)
                self.assertEqual(observation.stdout_tail, "machine-cell-ok")
                self.assertEqual(
                    observation.containment["provider"], "machine-cell",
                )
                self.assertIs(observation.containment["os_enforced"], True)
                self.assertEqual(observation.containment["boundary"], "machine")
                # The launch names the resolved executable: /bin/sh is dash
                # on Debian check cells, a plain file on macOS.
                self.assertEqual(launched_argv, [[os.path.realpath(argv[0]), *argv[1:]]])
                self.assertEqual(launched_environments, built_environments)
                with mock.patch.object(
                    verify, "_verification_lifecycle_policy",
                    return_value=policy,
                ):
                    self.assertTrue(verify.validate_verification_receipt(
                        observation.receipt,
                        cwd=root / "worktree", argv=argv,
                        base_commit=observation.base_commit,
                        head_commit=observation.head_commit,
                        evidence_root=root / "evidence", timeout_seconds=5,
                    ))

                mismatched = copy.deepcopy(observation.receipt)
                receipt_containment = mismatched["binding"]["containment"]
                receipt_containment["provider"] = "seatbelt"
                receipt_containment.pop("os_enforced")
                receipt_containment.pop("boundary")
                mismatched["binding_digest"] = verify._receipt_digest(
                    mismatched["binding"],
                )
                with mock.patch.object(
                    verify, "_verification_lifecycle_policy",
                    return_value=policy,
                ):
                    self.assertFalse(verify.validate_verification_receipt(
                        mismatched,
                        cwd=root / "worktree", argv=argv,
                        base_commit=observation.base_commit,
                        head_commit=observation.head_commit,
                        evidence_root=root / "evidence", timeout_seconds=5,
                    ))


class VerificationOutcomeTests(unittest.TestCase):
    """Launch evidence, rather than diagnostic strings, decides the outcome."""

    def setUp(self):
        self.patch(verify.sys, "platform", new="linux")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree, self.head = lifecycle_candidate(self.root)
        self.runner = VerificationRunner(output_root=self.root / "evidence")
        defaults = {
            "_containment_provider": (verify.MACHINE_CELL_PROVIDER, True),
            "_verification_lifecycle_policy": lifecycle(),
            "_uv_dependency_context": ({}, ()),
            "_command_dependencies": (None, ()),
            "_host_python_runtime_dependency": (),
            "_sealed_descendant_toolchain": ((), ()),
            "_nested_developer_tool_resources": ((), (), ()),
            "_runtime_identity": {"dependencies": []},
            "_compile_seatbelt_profile": None,
            "_require_host_seatbelt_compile": None,
            "_validate_seatbelt_profile_matrix": None,
            "_configured_wrapper": "/bin/sh",
        }
        self.patches = {}
        for name, value in defaults.items():
            patcher = mock.patch.object(verify, name, return_value=value)
            self.patches[name] = patcher.start()
            self.addCleanup(patcher.stop)
        from agentos.runner import sandbox
        self.dependency_check = self.patch(sandbox, "check", return_value=None)
        self.patch(sandbox, "prepare", return_value=None)
        self.process = self.patch(verify, "_run_contained_process")
        self.process.return_value = self.result(0)
        self.patch(verify, "_legacy_verification_containment", return_value=False)
        environment = mock.patch.dict(os.environ, {
            verify.CONTAINMENT_MARKER_ENV: "",
            verify.CONTAINMENT_PROFILE_ENV: "",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    @staticmethod
    def result(status, *, stderr=b"", timed_out=False):
        return verify._ContainedProcessResult(
            status, b"", stderr, timed_out, False, False, 0, False,
        )

    def observe(self):
        return self.runner.run(
            argv=["/bin/sh", "-c", "exit 0"], cwd=self.worktree,
            base_commit=self.head, head_commit=self.head,
            manifest_digest="outcome-test", manifest={},
        )

    def assert_infrastructure(self, observation):
        self.assertFalse(observation.ok)
        self.assertEqual(observation.outcome, "infrastructure")
        self.assertIsNone(observation.child_exit_status)
        self.assertEqual(observation.to_dict()["outcome"], "infrastructure")
        self.assertIsNone(observation.to_dict()["child_exit_status"])

    def test_unavailable_containment_never_launches(self):
        self.patches["_containment_provider"].return_value = ("unavailable", False)
        self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_launch_oserror_has_no_child_status(self):
        self.process.side_effect = OSError("launch refused")
        self.assert_infrastructure(self.observe())
        self.process.assert_called_once()

    def test_original_identity_binding_failure_never_launches(self):
        self.patch(verify, "_tracked_worktree_identity", side_effect=OSError("unreadable"))
        self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_profile_compilation_failure_never_launches(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        self.patches["_compile_seatbelt_profile"].side_effect = verify.ProfileCompilationError("invalid")
        self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_dependency_profile_compilation_failure_never_launches(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        self.patches["_command_dependencies"].return_value = (None, (self.worktree,))
        self.patches["_compile_seatbelt_profile"].side_effect = [None, verify.ProfileCompilationError("invalid")]
        self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_legacy_nested_sandbox_refusal_never_launches(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        with mock.patch.object(verify, "_legacy_verification_containment", return_value=True):
            self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_prelaunch_attestation_failure_never_launches(self):
        self.patches["_runtime_identity"].side_effect = OSError("attestation refused")
        self.assert_infrastructure(self.observe())
        self.process.assert_not_called()

    def test_seatbelt_wrapper_apply_refusal_has_no_child_status(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        self.process.return_value = self.result(71, stderr=b"sandbox-exec: sandbox_apply: Operation not permitted")
        self.assert_infrastructure(self.observe())
        self.assertIn("-f", self.process.call_args.args[0])

    def test_child_exit_status_decides_pass_or_fail(self):
        for status in (0, 1, 71, 126, 127, -9):
            with self.subTest(status=status):
                self.process.return_value = self.result(status, stderr=b"verification containment unavailable; sandbox_apply")
                observation = self.observe()
                self.assertEqual(observation.child_exit_status, status)
                self.assertEqual(observation.outcome, "pass" if status == 0 else "fail")
                self.assertEqual(observation.ok, status == 0)

    def test_passing_machine_cell_receipt_keeps_its_result_schema(self):
        observation = self.observe()
        self.assertTrue(observation.ok)
        self.assertEqual(observation.to_dict()["outcome"], "pass")
        self.assertEqual(observation.to_dict()["child_exit_status"], 0)
        self.assertEqual(set(observation.receipt["result"]), {
            "passed", "exit_code", "timed_out", "duration_ms",
            "stdout_truncated", "stderr_truncated",
            "descendant_survivors_reaped", "reap_forced", "output_digest",
        })
        self.assertTrue(verify.validate_verification_receipt(
            observation.receipt, cwd=self.worktree, argv=list(observation.argv),
            base_commit=self.head, head_commit=self.head,
            evidence_root=self.root / "evidence", timeout_seconds=600,
        ))

    def test_seatbelt_child_exit_codes_are_not_launch_refusals(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        for status in (0, 1, 71, 126, 127):
            with self.subTest(status=status):
                self.process.return_value = self.result(status)
                observation = self.observe()
                self.assertEqual(observation.child_exit_status, status)
                self.assertEqual(observation.outcome, "pass" if status == 0 else "fail")

    def test_inherited_child_cannot_impersonate_seatbelt_wrapper(self):
        self.patches["_containment_provider"].return_value = ("seatbelt", True)
        self.process.return_value = self.result(71, stderr=b"sandbox_apply: Operation not permitted")
        with mock.patch.dict(os.environ, {
            verify.CONTAINMENT_MARKER_ENV: "1",
            verify.CONTAINMENT_PROFILE_ENV: verify.CONTAINMENT_PROFILE_VERSION,
        }):
            observation = self.observe()
        self.assertEqual((observation.outcome, observation.child_exit_status), ("fail", 71))
        self.assertNotIn("-f", self.process.call_args.args[0])

    def test_timeout_is_failure_even_with_zero_child_exit(self):
        self.process.return_value = self.result(0, timed_out=True)
        observation = self.observe()
        self.assertEqual((observation.outcome, observation.child_exit_status), ("fail", 0))
        self.assertFalse(observation.ok)

    def test_runtime_attestation_refusal_preserves_real_child_exit(self):
        self.patches["_runtime_identity"].side_effect = [
            {"dependencies": []}, OSError("runtime attestation refused"),
        ]
        self.assert_postrun_failure()

    def test_runtime_change_names_each_part_that_changed(self):
        before = {"dependencies": [{"path": "/lib/a", "sha256": "1"}, {"path": "/lib/b", "sha256": "1"}],
                  "system": {"digest": "1"}, "toolchain": {"digest": "1"}}
        after = {"dependencies": [{"path": "/lib/a", "sha256": "1"}, {"path": "/lib/b", "sha256": "2"}],
                 "system": {"digest": "1"}, "toolchain": {"digest": "2"}}
        self.patches["_runtime_identity"].side_effect = [before, after]
        observation = self.observe()
        self.assertEqual((observation.outcome, observation.child_exit_status), ("fail", 0))
        self.assertIn(
            "verification runtime changed during execution: dependencies, toolchain (/lib/b)",
            observation.stderr_tail)
        self.assertNotIn("system", observation.stderr_tail)

    def test_runtime_that_cannot_be_read_again_names_the_error(self):
        self.patches["_runtime_identity"].side_effect = [
            {"dependencies": []}, FileNotFoundError("file changed while hashing: /lib/a"),
        ]
        observation = self.observe()
        self.assertFalse(observation.ok)
        self.assertIn(
            "verification runtime changed during execution: could not be read again "
            "(FileNotFoundError: file changed while hashing: /lib/a)", observation.stderr_tail)

    def test_unchanged_runtime_adds_no_refusal(self):
        observation = self.observe()
        self.assertTrue(observation.ok, observation.stderr_tail)
        self.assertNotIn("runtime changed", observation.stderr_tail)

    def assert_postrun_failure(self):
        observation = self.observe()
        self.assertEqual((observation.outcome, observation.child_exit_status), ("fail", 0))
        self.assertFalse(observation.ok)

    def test_candidate_change_preserves_real_child_exit(self):
        self.patch(verify, "_tracked_worktree_identity", side_effect=["before", "after"])
        self.assert_postrun_failure()

    def test_dependency_refusal_preserves_real_child_exit(self):
        def refuse_dependency_copy(guard):
            if guard is None:  # The dependency copy; the sealed history copy passes its guard.
                raise OSError("dependency changed")
        self.dependency_check.side_effect = refuse_dependency_copy
        self.assert_postrun_failure()

    def test_receipt_failure_preserves_real_child_exit(self):
        self.patch(verify, "_compact_verification_binding", side_effect=OSError("receipt refused"))
        observation = self.observe()
        self.assertEqual(observation.child_exit_status, 0)
        self.assertIs(observation.receipt["result"]["passed"], False)
        self.assertEqual(observation.receipt["result"]["receipt_error"], "receipt refused")
        self.assertEqual(observation.outcome, "pass")
        self.assertTrue(observation.ok)


class VerificationSealTests(unittest.TestCase):
    """Each recorded observation says whether its run was sealed."""

    setUp = VerificationOutcomeTests.setUp
    patch = VerificationOutcomeTests.patch
    result = staticmethod(VerificationOutcomeTests.result)

    def record(self, *, network=False):
        records = run_verification_commands(
            self.runner, [["/bin/sh", "-c", "exit 0"]], cwd=self.worktree,
            base_commit=self.head, head_commit=self.head,
            manifest_digest="seal-test", manifest={}, network=network,
        )
        self.assertEqual(len(records), 1)
        return records[0]

    def test_single_commit_worktree_with_network_denied_records_sealed_true(self):
        record = self.record(network=False)
        self.assertEqual(record["seal"], {
            "network_denied": True, "refs_past_base_visible": False,
            "sealed": True,
        })

    def test_network_true_records_network_denied_false_and_sealed_false(self):
        record = self.record(network=True)
        self.assertIs(record["seal"]["network_denied"], False)
        self.assertIs(record["seal"]["sealed"], False)

    def test_branch_at_non_ancestor_commit_records_refs_past_base_visible_true_and_sealed_false(self):
        git(self.worktree, "checkout", "-q", "-b", "side")
        (self.worktree / "side").write_text("side\n", encoding="utf-8")
        git(self.worktree, "add", "side")
        git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "side")
        git(self.worktree, "checkout", "-q", "main")
        record = self.record(network=False)
        self.assertIs(record["seal"]["refs_past_base_visible"], True)
        self.assertIs(record["seal"]["sealed"], False)

    def test_never_launched_infrastructure_run_records_seal_and_seal_never_changes_outcome_or_ok(self):
        self.patches["_containment_provider"].return_value = ("unavailable", False)
        infrastructure = self.record(network=False)
        self.assertEqual(infrastructure["outcome"], "infrastructure")
        # ok is an observation property, not a serialized field. For these
        # explicit outcomes it is exactly whether outcome is "pass".
        self.assertFalse(infrastructure["outcome"] == "pass")
        self.assertIsInstance(infrastructure["seal"], dict)
        self.assertEqual(set(infrastructure["seal"]), {
            "network_denied", "refs_past_base_visible", "sealed",
        })
        self.process.assert_not_called()

        for outcome, status, provider in (
            ("pass", 0, (verify.MACHINE_CELL_PROVIDER, True)),
            ("fail", 1, (verify.MACHINE_CELL_PROVIDER, True)),
            ("infrastructure", 0, ("unavailable", False)),
        ):
            with self.subTest(outcome=outcome):
                self.patches["_containment_provider"].return_value = provider
                self.process.return_value = self.result(status)
                record = (infrastructure if outcome == "infrastructure"
                          else self.record(network=False))
                observation = self.runner.run(
                    argv=["/bin/sh", "-c", "exit 0"], cwd=self.worktree,
                    base_commit=self.head, head_commit=self.head,
                    manifest_digest="seal-test", manifest={}, network=False,
                    destinations=None,
                )
                unsealed = observation.to_dict()
                self.assertEqual(record["outcome"], outcome)
                self.assertEqual(record["outcome"], unsealed["outcome"])
                self.assertEqual(record["outcome"] == "pass", observation.ok)
                without_seal = {key: value for key, value in record.items()
                                if key != "seal"}
                self.assertEqual(without_seal.keys(), unsealed.keys())
                self.assertEqual(
                    (without_seal["outcome"], without_seal["outcome"] == "pass"),
                    (unsealed["outcome"], observation.ok),
                )


@unittest.skipUnless(DARWIN_CONTAINMENT, "requires macOS Seatbelt")
class VerificationLifecycleTests(unittest.TestCase):
    def test_resource_policy_keeps_cpu_deadline_disabled(
        self,
    ) -> None:
        """No CPU deadline is configured or applied anywhere: the
        deprecated pinned-to-zero verify.rlimit_cpu_seconds key was retired
        outright (agentos/policy.py), and the runner never calls
        resource.setrlimit(RLIMIT_CPU, ...) (agentos/runner/verify.py)."""
        with tempfile.TemporaryDirectory() as temporary:
            store = PolicyStore(Path(temporary) / "policy.json")
            self.assertNotIn("verify.rlimit_cpu_seconds", REGISTRY)
            with self.assertRaises(PolicyError) as ctx:
                store.set_value(
                    "verify.rlimit_cpu_seconds", 10, "lifecycle-test",
                )
            self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
            expected_floors = {
                "verify.rlimit_address_bytes": 1_099_511_627_776,
                "verify.rlimit_nproc": 64,
            }
            for key, floor in expected_floors.items():
                with self.subTest(key=key):
                    self.assertFalse(REGISTRY[key].safety_floor)
                    # The registry clamps a value under the floor up to it.
                    self.assertEqual(policy_coerce(REGISTRY[key], 0), floor)

    def test_runaway_output_streams_to_a_capped_receipt_artifact(self) -> None:
        """Before: yes filled PIPE memory; after: disk and receipt cap at 32 KiB."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            policy = lifecycle()
            argv = [
                "/bin/sh", "-c",
                "/usr/bin/yes | /usr/bin/head -c 131072",
            ]
            direct_stdout = root / "direct.stdout"
            direct_stderr = root / "direct.stderr"
            direct = verify._run_contained_process(
                argv, cwd=root, env={"PATH": "/usr/bin:/bin"}, timeout=5,
                stdout_path=direct_stdout, stderr_path=direct_stderr,
                lifecycle=policy,
            )
            stdout = direct_stdout.read_bytes()
            self.assertEqual(direct.exit_code, 0)
            self.assertFalse(direct.timed_out)
            self.assertEqual(len(stdout), policy["capture_limit_bytes"])
            self.assertTrue(stdout.endswith(verify._truncation_marker(len(stdout))))
            self.assertTrue(direct.stdout_truncated)

            def recorded_result(*args, stdout_path, stderr_path, **kwargs):
                stdout_path.write_bytes(direct.stdout)
                stderr_path.write_bytes(direct.stderr)
                return direct

            with mock.patch.object(
                verify, "_run_contained_process", side_effect=recorded_result,
            ):
                observation = contained_observation(
                    root, argv, timeout=5, policy=policy,
                )
            self.assertEqual(
                observation.containment["lifecycle"], policy,
            )
            self.assertTrue(observation.containment["capture"]["stdout_truncated"])
            self.assertTrue(observation.receipt["result"]["stdout_truncated"])
            with mock.patch.object(
                verify, "_verification_lifecycle_policy", return_value=policy,
            ):
                self.assertTrue(verify.validate_verification_receipt(
                    observation.receipt,
                    cwd=Path(temporary) / "worktree", argv=argv,
                    base_commit=observation.base_commit,
                    head_commit=observation.head_commit,
                    evidence_root=Path(temporary) / "evidence",
                    timeout_seconds=5,
                ))

    def test_preexec_does_not_install_a_cpu_deadline(self) -> None:
        applied = []
        with mock.patch.object(verify, "_uid_process_count", return_value=1), \
                mock.patch.object(
                    verify.resource, "setrlimit",
                    side_effect=lambda kind, value: applied.append(kind),
                ):
            verify._rlimit_preexec(lifecycle())()
        self.assertNotIn(verify.resource.RLIMIT_CPU, applied)
        self.assertIn(verify.resource.RLIMIT_AS, applied)
        self.assertIn(verify.resource.RLIMIT_NPROC, applied)

    def test_address_space_hog_is_stopped_by_the_address_rlimit(self) -> None:
        """Before: mappings grew to timeout; after: RLIMIT_AS returns ENOMEM."""
        code = (
            "import mmap\n"
            "blocks = []\n"
            "while True:\n"
            "    blocks.append(mmap.mmap(-1, 137438953472))\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            result = verify._run_contained_process(
                [sys.executable, "-c", code], cwd=Path(temporary),
                env={"PATH": "/usr/bin:/bin"}, timeout=5,
                lifecycle=lifecycle(),
            )
            self.assertFalse(result.timed_out)
            self.assertNotEqual(result.exit_code, 0)
            # ENOMEM normally surfaces as a Python traceback naming the
            # allocation failure; under host memory pressure the kernel can
            # kill the hog before Python writes anything (empty stderr,
            # gate red on aaa7f44, 2026-08-10). Either way the rlimit
            # stopped the hog without a timeout; when the child DID get to
            # explain itself, the explanation must be the allocation.
            if result.stderr.strip():
                self.assertRegex(
                    result.stderr,
                    rb"Cannot allocate memory|MemoryError")
            entry = REGISTRY["verify.rlimit_address_bytes"]
            self.assertEqual(entry.bounds[0], 1_099_511_627_776)
            self.assertIn("1 TiB floor", entry.description)

    def test_fork_storm_cannot_cross_the_nproc_rlimit(self) -> None:
        """Before: 128 forks succeeded; after: RLIMIT_NPROC rejects the storm."""
        if os.geteuid() == 0:
            self.skipTest("RLIMIT_NPROC is not enforced for root")
        code = """\
import os, time
children = []
try:
    for _ in range(128):
        pid = os.fork()
        if pid == 0:
            time.sleep(2)
            os._exit(0)
        children.append(pid)
except OSError:
    print(f"limited {len(children)}", flush=True)
finally:
    for pid in children:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
    for pid in children:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
"""
        with tempfile.TemporaryDirectory() as temporary:
            result = verify._run_contained_process(
                [sys.executable, "-c", code], cwd=Path(temporary),
                env={"PATH": "/usr/bin:/bin"}, timeout=5,
                lifecycle=lifecycle(rlimit_nproc=64),
            )
            self.assertEqual(result.exit_code, 0, result.stderr.decode())
            self.assertRegex(result.stdout.decode(), r"^limited \d+\n$")
            spawned = int(result.stdout.split()[1])
            # RLIMIT_NPROC is a per-UID total, so the configured value
            # is this run's ALLOWANCE above current host usage: a fixed
            # cap bricks verification on any workstation already above it
            # (observed at 1193 host processes vs a 1024 cap,
            # 2026-07-31). The storm must therefore be bounded NEAR the
            # allowance rather than at an exact number — the baseline
            # drifts as unrelated host processes come and go between the
            # snapshot and the forks.
            self.assertLess(spawned, 128)
            self.assertLess(spawned, 64 + 32)
            self.assertEqual(REGISTRY["verify.rlimit_nproc"].bounds[0], 64)

    def test_expected_duration_never_kills_verification(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = verify._run_contained_process(
                [sys.executable, "-c", "import time; time.sleep(.05)"],
                cwd=Path(temporary), env={"PATH": "/usr/bin:/bin"},
                timeout=0.001, lifecycle=lifecycle(),
            )
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.reap_forced)



class XcodeSealCacheTests(unittest.TestCase):
    """codesign runs once per bundle state, not once per verification run.

    A --deep verify of Xcode.app costs ~13s of CPU; verification called it
    twice per run (before/after identity) and parallel gate shards
    multiplied that into a load storm that reddened the deploy gate and
    killed two automerges (2026-07-31). The cache key is the bundle's own
    stat identity, so a changed bundle still re-verifies.
    """

    def setUp(self) -> None:
        verify._XCODE_SEAL_CACHE.clear()
        self.addCleanup(verify._XCODE_SEAL_CACHE.clear)
        self.calls: list[list[str]] = []

        def fake_run(argv, *args, **kwargs):
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "sig-details")

        self.patcher = mock.patch.object(verify.subprocess, "run", fake_run)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_repeated_seals_reuse_one_codesign_pair(self) -> None:
        application = Path("/Applications/Xcode.app")
        if not application.exists():
            self.skipTest("no selected Xcode bundle on this host")
        first = verify._xcode_seal(application, deep=False)
        after_first = len(self.calls)
        for _ in range(5):
            self.assertEqual(verify._xcode_seal(application, deep=False), first)
        self.assertEqual(len(self.calls), after_first)
        self.assertEqual(after_first, 2)  # inspect + verify, once

    def test_deep_and_shallow_are_separate_cache_entries(self) -> None:
        application = Path("/Applications/Xcode.app")
        if not application.exists():
            self.skipTest("no selected Xcode bundle on this host")
        verify._xcode_seal(application, deep=False)
        shallow_calls = len(self.calls)
        verify._xcode_seal(application, deep=True)
        self.assertGreater(len(self.calls), shallow_calls)
        self.assertTrue(any("--deep" in call for call in self.calls))

    def test_changed_bundle_identity_reverifies(self) -> None:
        application = Path("/Applications/Xcode.app")
        if not application.exists():
            self.skipTest("no selected Xcode bundle on this host")
        verify._xcode_seal(application, deep=False)
        baseline = len(self.calls)
        # Simulate a bundle that changed on disk: the stat-derived key no
        # longer matches, so the seal must be re-established.
        verify._XCODE_SEAL_CACHE.clear()
        verify._xcode_seal(application, deep=False)
        self.assertGreater(len(self.calls), baseline)


if __name__ == "__main__":
    unittest.main()
