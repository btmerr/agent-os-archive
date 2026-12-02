from contextlib import contextmanager, suppress
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agentos.runner import supervisor
from agentos.runner import resources as runtime_resources
from agentos.runner.resource_exec import (
    LIMITS_ENV,
    PROVIDER_PYTHONPATH_ENV,
    READY_FD_ENV,
)
from agentos.runner.process import (
    ProcessError, ProcessHandle, RunPaths,
    WedgedIdleSample, executor_cpu_sample, is_wedged_idle, launch,
    matching_supervisors,
)
from agentos.runner.supervisor import (
    SupervisorError,
    _validate_provider_group,
)
from agentos.storage.process_registry import PostgresProcessRegistry
from tests.factories import NativeGraphCase
from tests.support import wait_until

LEGACY_PATH_FIELDS = (
    "prompt_path", "stdout_path", "stderr_path",
    "exit_path", "outcome_path", "control_path",
)


def _base_request(*, cwd, argv=("/bin/sh", "-c", "true")):
    return {
        "argv": list(argv),
        "cwd": str(cwd),
        "environment": {"PATH": "/bin"},
        "timeout_seconds": 30,
        "poll_interval_seconds": 0.01,
        "stdin_mode": "prompt",
    }


def _resource_limits(*, deadline=5.0, cpu=4, processes=64, open_files=1024):
    return {
        "schema": runtime_resources.SCHEMA,
        "hard_deadline_seconds": deadline,
        "cpu_seconds": cpu,
        "max_processes": processes,
        "max_open_files": open_files,
        "memory_bytes": None,
    }


def wait_for(predicate, timeout=10.0, describe=None, evidence=None):
    return wait_until(
        predicate, timeout=timeout,
        describe=describe or (lambda: "condition not reached in time"),
        evidence=evidence)


def _launch(test, **kwargs):
    handle = launch(**kwargs)
    # Cleanups run in reverse order, before the temporary directory is removed.
    test.addCleanup(wait_for, lambda: not handle.supervisor_alive())
    test.addCleanup(handle.wait)
    test.addCleanup(handle.cancel)
    return handle


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_resource_launcher_closes_pipe_on_spawn_failure_or_rejection(self):
        for error in (OSError("spawn failed"), None):
            with self.subTest(spawn_error=error):
                descriptors = os.pipe()
                try:
                    with (
                        patch.object(
                            supervisor.os, "pipe", return_value=descriptors),
                        patch.object(
                            runtime_resources, "validate", return_value={}),
                        patch.object(
                            runtime_resources, "applied_limits", return_value={}),
                        patch.object(
                            supervisor.subprocess, "Popen", side_effect=error) as popen,
                        patch.object(supervisor, "_terminate_group") as terminate,
                        self.assertRaisesRegex(
                            OSError if error else SupervisorError,
                            "spawn failed" if error else "runtime.resources_not_applied"),
                    ):
                        supervisor._start_provider(
                            ["/bin/true"], cwd=self.root, environment={},
                            stdin=None, stdout=None, stderr=None,
                            requested_resources=_resource_limits())
                    for fd in descriptors:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                    if error:
                        terminate.assert_not_called()
                    else:
                        terminate.assert_called_once_with(popen.return_value)
                finally:
                    for fd in descriptors:
                        with suppress(OSError):
                            os.close(fd)

    def test_detached_run_succeeds_and_leaves_outcome(self):
        handle = _launch(self,
            run_node_id="run1", run_dir=self.root / "run1",
            argv=["/bin/sh", "-c", "cat; echo done"], cwd=self.root,
            prompt="hello prompt", timeout_seconds=30, poll_interval_seconds=0.01,
        )
        outcome = handle.wait()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["provider_exit_code"], 0)
        self.assertEqual(outcome["reasons"], [])
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), 0)
        self.assertIn("done", handle.paths.stdout.read_text())
        self.assertIn("hello prompt", handle.paths.stdout.read_text())
        self.assertFalse(handle.paths.request.exists())
        self.assertFalse(handle.paths.prompt.exists())

    def _assert_leftover_reaped(self, *, ignore_term=False, exit_code=0):
        pgid_path = self.root / "provider-pgid"
        child_path = self.root / "child-pid"

        def teardown_group():
            if pgid_path.exists():
                pgid = int(pgid_path.read_text())
                with suppress(ProcessLookupError):
                    os.killpg(pgid, signal.SIGKILL)
                wait_for(lambda: not supervisor._group_alive(pgid))

        # Registered before launch cleanup, so cancellation/wait happens first.
        # Even a failed assertion or supervisor failure cannot leave the child.
        self.addCleanup(teardown_group)
        script = (
            "import os,signal,sys\n"
            "from pathlib import Path\n"
            f"Path({str(pgid_path)!r}).write_text(str(os.getpgrp()))\n"
            "reader,writer=os.pipe()\n"
            "child=os.fork()\n"
            "if child == 0:\n"
            " os.close(reader)\n"
            f" if {ignore_term!r}: signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            " os.write(writer,b'ready'); os.close(writer)\n"
            " os.execl('/bin/sleep','sleep','60')\n"
            "os.close(writer)\n"
            # The provider cannot exit before SIGTERM-ignore is installed.
            "assert os.read(reader,5) == b'ready'\n"
            "os.close(reader)\n"
            f"Path({str(child_path)!r}).write_text(str(child))\n"
            f"sys.exit({exit_code})\n"
        )
        started = time.monotonic()
        handle = _launch(self, run_node_id="leftover", run_dir=self.root / "leftover",
                         argv=[sys.executable, "-c", script], cwd=self.root,
                         prompt="", timeout_seconds=30, poll_interval_seconds=0.01)
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "provider_failed" if exit_code else "succeeded", outcome)
        self.assertEqual(outcome["provider_exit_code"], exit_code)
        self.assertEqual(handle.exit_code(), exit_code)
        self.assertEqual(outcome["reasons"],
                         (["adapter.exit_nonzero"] if exit_code else []) + ["runtime.provider_group_reaped"])
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(outcome["provider_pgid"], int(pgid_path.read_text()))
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_path.read_text()), 0)
        with self.assertRaises(ProcessLookupError):
            os.killpg(outcome["provider_pgid"], 0)
        if ignore_term:
            self.assertGreaterEqual(time.monotonic() - started, 2)

    def test_completed_provider_reaps_background_sleep(self):
        self._assert_leftover_reaped()

    def test_completed_provider_escalates_for_term_ignoring_child(self):
        self._assert_leftover_reaped(ignore_term=True)

    def test_failed_provider_keeps_nonzero_result_after_cleanup(self):
        self._assert_leftover_reaped(exit_code=3)

    @contextmanager
    def _completed_provider(self, status="succeeded", code=0, reasons=()):
        run_dir = self.root / status
        run_dir.mkdir()
        paths = RunPaths(run_dir)
        paths.prompt.write_text("")
        paths.request.write_text(json.dumps(_base_request(cwd=self.root)))
        provider = Mock(pid=424242)
        provider.wait.return_value = provider.poll.return_value = code
        with (
            patch.object(supervisor, "_start_cell", return_value=None),
            patch.object(supervisor, "_start_provider", return_value=(provider, None)),
            patch.object(supervisor, "_validate_provider_group"),
            patch.object(supervisor, "_wait_provider", return_value=(status, list(reasons), code)),
        ):
            yield provider, paths

    def test_cleanup_preserves_captured_results_and_publication_order(self):
        cases = (
            ("succeeded", 0, [], 0),
            ("provider_failed", -signal.SIGXCPU, ["runtime.cpu_limit_exceeded"], -signal.SIGXCPU),
            ("cancelled", -signal.SIGTERM, ["runtime.cancelled"], 130),
            ("timed_out", -signal.SIGKILL, ["runtime.deadline_exceeded"], 124),
        )
        for status, code, reasons, logical in cases:
            with self.subTest(status=status), self._completed_provider(status, code, reasons) as (provider, paths):
                def publish(path, **payload):
                    self.assertEqual(paths.exit.read_text(), str(logical))
                    self.assertFalse(paths.outcome.exists())
                    self.assertEqual(alive.call_count, 2)
                    supervisor._write_atomic(path, json.dumps(payload).encode())

                with (
                    patch.object(supervisor, "_group_alive", side_effect=[True, False]) as alive,
                    patch.object(supervisor, "_terminate_group", return_value=99) as terminate,
                    patch.object(supervisor, "_write_outcome", side_effect=publish),
                ):
                    self.assertEqual(supervisor.main([str(paths.request)]), 0)
                terminate.assert_called_once_with(provider)
                outcome = json.loads(paths.outcome.read_text())
                self.assertEqual((outcome["status"], outcome["provider_exit_code"]), (status, code))
                self.assertEqual(outcome["reasons"], reasons + ["runtime.provider_group_reaped"])
                self.assertTrue(outcome["provider_group_dead"])

    def test_group_surviving_sigkill_fails_closed(self):
        with (
            self._completed_provider() as (provider, paths),
            patch.object(supervisor, "_group_alive", return_value=True),
            patch.object(supervisor.os, "killpg") as killpg,
            patch.object(supervisor.time, "monotonic", side_effect=iter(range(100))),
            patch.object(supervisor.time, "sleep"),
        ):
            self.assertEqual(supervisor.main([str(paths.request)]), 0)
        killpg.assert_has_calls([call(provider.pid, signal.SIGTERM), call(provider.pid, signal.SIGKILL)])
        outcome = json.loads(paths.outcome.read_text())
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["runtime.provider_group_survived"])
        self.assertEqual(outcome["provider_exit_code"], 0)
        self.assertFalse(outcome["provider_group_dead"])
        self.assertEqual(paths.exit.read_text(), "125")

    def test_nonzero_exit_reported_as_provider_failed(self):
        handle = _launch(self,
            run_node_id="run2", run_dir=self.root / "run2",
            argv=["/bin/sh", "-c", "exit 3"], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
        )
        outcome = wait_for(handle.outcome)
        self.assertEqual(outcome["status"], "provider_failed")
        self.assertEqual(outcome["provider_exit_code"], 3)
        self.assertEqual(handle.exit_code(), 3)

    def test_declared_credential_uses_pipe_not_request_file(self):
        secret = "provider-secret-value"
        handle = _launch(self,
            run_node_id="run-credential-pipe",
            run_dir=self.root / "run-credential-pipe",
            argv=["/bin/sh", "-c", 'test -n "$PROVIDER_TOKEN"; sleep .2'],
            cwd=self.root, prompt="",
            environment={"PATH": "/usr/bin:/bin", "PROVIDER_TOKEN": secret},
            credential_environment_keys=("PROVIDER_TOKEN",),
            timeout_seconds=30, poll_interval_seconds=0.01,
        )
        request = handle.paths.request.read_text(encoding="utf-8")
        self.assertNotIn(secret, request)
        self.assertEqual(
            json.loads(request)["credential_environment_keys"],
            ["PROVIDER_TOKEN"])
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn(secret, handle.paths.stdout.read_text())
        self.assertNotIn(secret, handle.paths.stderr.read_text())

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_credential_pipe_composes_with_resource_launcher(self):
        secret = "combined-provider-secret"
        handle = _launch(self,
            run_node_id="run-credential-resources",
            run_dir=self.root / "run-credential-resources",
            argv=["/bin/sh", "-c", 'test -n "$PROVIDER_TOKEN"'],
            cwd=self.root, prompt="",
            environment={"PATH": "/usr/bin:/bin", "PROVIDER_TOKEN": secret},
            credential_environment_keys=("PROVIDER_TOKEN",),
            timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(),
        )
        request = handle.paths.request.read_text(encoding="utf-8")
        self.assertNotIn(secret, request)
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "succeeded", outcome)
        self.assertEqual(
            outcome["resource_limits"]["applied"]["process_allowance"], 64)

    def test_undeclared_credential_refuses_before_supervisor_spawn(self):
        sentinel = self.root / "provider-started"
        with self.assertRaises(ProcessError) as caught:
            launch(
                run_node_id="run-undeclared-credential",
                run_dir=self.root / "run-undeclared-credential",
                argv=["/usr/bin/touch", sentinel.as_posix()], cwd=self.root,
                prompt="", environment={
                    "PATH": "/usr/bin:/bin", "SURPRISE_API_KEY": "secret"},
                timeout_seconds=30, poll_interval_seconds=0.01,
            )
        self.assertEqual(
            caught.exception.code, "credentials.environment_undeclared")
        self.assertFalse(sentinel.exists())

    def test_supervisor_refuses_declared_credential_without_pipe(self):
        run_dir = self.root / "run-missing-credential-pipe"
        run_dir.mkdir()
        paths = RunPaths(run_dir)
        paths.prompt.write_text("")
        paths.stdout.touch()
        paths.stderr.touch()
        request = _base_request(cwd=self.root)
        request["credential_environment_keys"] = ["PROVIDER_TOKEN"]
        paths.request.write_text(json.dumps(request))
        self.assertEqual(supervisor.main([str(paths.request)]), 0)
        outcome = json.loads(paths.outcome.read_text())
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["credentials.pipe_missing"])
        self.assertEqual(paths.exit.read_text(), "125")

    def test_cancel_kills_process_group(self):
        handle = _launch(self,
            run_node_id="run3", run_dir=self.root / "run3",
            argv=["/bin/sh", "-c", "sleep 60 & sleep 120"], cwd=self.root,
            prompt="", timeout_seconds=300, poll_interval_seconds=0.01,
        )
        wait_for(
            lambda: handle.paths.stdout.exists() and handle.supervisor_alive(),
            describe=lambda: "supervisor never became alive with stdout",
            evidence=lambda: {
                "supervisor_pid": handle.supervisor_pid,
                "supervisor_alive": handle.supervisor_alive(),
                "stdout_exists": handle.paths.stdout.exists(),
            })
        outcome = handle.cancel()
        self.assertEqual(outcome["status"], "cancelled")
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), 130)

    def test_elapsed_time_never_terminates_or_fails_a_run(self):
        handle = _launch(self,
            run_node_id="run4", run_dir=self.root / "run4",
            argv=["/bin/sh", "-c", "sleep 60"], cwd=self.root,
            prompt="", timeout_seconds=0.05, poll_interval_seconds=0.01,
        )
        # Duration-policy: timeout_seconds is a watchdog expectation only.
        # Crossing 0.05s (observed at 0.2s) must not terminate or fail the run.
        time.sleep(0.2)
        self.assertIsNone(handle.outcome())
        self.assertTrue(handle.supervisor_alive())
        outcome = handle.cancel()
        self.assertEqual(outcome["status"], "cancelled")
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), 130)

    def test_invalid_resource_plan_fails_before_provider_command(self):
        sentinel = self.root / "provider-started"
        invalid = _resource_limits()
        invalid["memory_bytes"] = 1024
        handle = _launch(self,
            run_node_id="run-invalid-resources",
            run_dir=self.root / "run-invalid-resources",
            argv=["/usr/bin/touch", sentinel.as_posix()], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=invalid,
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["runtime.resources_invalid"])
        self.assertFalse(sentinel.exists())
        self.assertEqual(handle.exit_code(), 125)

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_hard_deadline_kills_the_complete_provider_group(self):
        handle = _launch(self,
            run_node_id="run-hard-deadline",
            run_dir=self.root / "run-hard-deadline",
            argv=["/bin/sh", "-c", "sleep 60 & sleep 120"], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(deadline=0.1),
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "timed_out")
        self.assertEqual(outcome["reasons"], ["runtime.deadline_exceeded"])
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), 124)
        self.assertEqual(
            outcome["resource_limits"]["requested"]["hard_deadline_seconds"],
            0.1,
        )

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_open_file_limit_is_applied_before_provider_exec(self):
        script = (
            "files=[]\n"
            "try:\n"
            "  while True: files.append(open('/dev/null','rb'))\n"
            "except OSError:\n"
            "  print(len(files), flush=True)\n"
        )
        handle = _launch(self,
            run_node_id="run-open-files", run_dir=self.root / "run-open-files",
            argv=["/usr/bin/python3", "-c", script], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(open_files=32),
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "succeeded", outcome)
        opened = int(handle.paths.stdout.read_text().strip())
        self.assertLess(opened, 32)
        self.assertEqual(
            outcome["resource_limits"]["applied"]["open_files"], 32)

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_resource_launcher_restores_provider_environment(self):
        script = (
            "import json,os\n"
            "print(json.dumps({k:v for k,v in os.environ.items() "
            "if k == 'PYTHONPATH' or k.startswith('AGENTOS_RESOURCE_')}))\n"
        )
        handle = _launch(self,
            run_node_id="run-resource-env",
            run_dir=self.root / "run-resource-env",
            argv=["/usr/bin/python3", "-c", script], cwd=self.root,
            prompt="", environment={
                "PATH": "/usr/bin:/bin", "PYTHONPATH": "provider-value"},
            timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(),
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(
            json.loads(handle.paths.stdout.read_text()),
            {"PYTHONPATH": "provider-value"})

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_cpu_limit_terminates_a_busy_provider(self):
        handle = _launch(self,
            run_node_id="run-cpu-limit", run_dir=self.root / "run-cpu-limit",
            argv=["/usr/bin/python3", "-c", "while True: pass"], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(deadline=5, cpu=1),
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "provider_failed")
        self.assertEqual(outcome["reasons"], ["runtime.cpu_limit_exceeded"])
        self.assertTrue(outcome["provider_group_dead"])

    @unittest.skipUnless(
        runtime_resources.host_supported() and os.geteuid() != 0,
        "requires Darwin non-root process limits")
    def test_process_allowance_blocks_a_fork_storm(self):
        # RLIMIT_NPROC counts every process of the user, so the ceiling is the
        # user's process count at launch plus the allowance. How many children
        # fit depends on how many of the user's other processes exit meanwhile
        # (25 fit on a busy Mac, 2026-11-27), so the exact ceiling is checked
        # against the applied record, and the storm only has to be stopped.
        script = """\
import resource
import subprocess
print(resource.getrlimit(resource.RLIMIT_NPROC)[0], flush=True)
children = []
try:
    for _ in range(64):
        children.append(subprocess.Popen(['/bin/sleep', '2']))
except OSError:
    print(len(children), flush=True)
finally:
    for child in children:
        child.kill()
    for child in children:
        child.wait()
"""
        handle = _launch(self,
            run_node_id="run-process-limit",
            run_dir=self.root / "run-process-limit",
            argv=["/usr/bin/python3", "-c", script], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
            resource_limits=_resource_limits(processes=8),
        )
        outcome = handle.wait(timeout_seconds=10)
        self.assertEqual(outcome["status"], "succeeded", outcome)
        ceiling, spawned = (int(line) for line in handle.paths.stdout.read_text().split())
        applied = outcome["resource_limits"]["applied"]
        self.assertEqual((applied["process_allowance"], ceiling), (8, applied["process_ceiling"]))
        self.assertLess(spawned, 64)

    def test_live_supervisor_attachment_round_trip(self):
        run_dir = self.root / "attached"
        attachment = {
            "mission_id": "mission-one",
            "reservation_id": "reservation-one",
            "run_node_id": "run-attached",
            "run_payload": {
                "engine": "test",
                "allocation": {"run_id": "allocation"},
                "run_dir": run_dir.resolve().as_posix(),
            },
        }
        handle = _launch(self,
            run_node_id="run-attached", run_dir=run_dir,
            argv=["/bin/sh", "-c", "sleep 60"], cwd=self.root, prompt="",
            timeout_seconds=120, poll_interval_seconds=0.01,
            attachment=attachment,
        )
        try:
            matches = matching_supervisors(
                run_dir=run_dir, mission_id="mission-one",
                reservation_id="reservation-one",
                run_node_id="run-attached",
            )
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].handle.supervisor_pid, handle.supervisor_pid)
            self.assertEqual(
                matches[0].run_payload["supervisor_pid"],
                handle.supervisor_pid,
            )
            self.assertEqual(
                matching_supervisors(
                    run_dir=run_dir, mission_id="mission-one",
                    reservation_id="wrong-reservation",
                    run_node_id="run-attached",
                ),
                [],
            )
            self.assertEqual(
                matching_supervisors(
                    run_dir=run_dir, mission_id="mission-one",
                    reservation_id="reservation-one",
                    run_node_id="wrong-run",
                ),
                [],
            )
        finally:
            handle.cancel()

    def test_attachment_survives_exec_changing_the_executable(self):
        """The recorded identity is captured right after Popen, often before
        the child execs, so the recorded executable can be the pre-exec image
        while a later observation sees the final binary. Whole-dict equality
        rejected genuinely live supervisors under load (blocked the deploy of
        #303's own candidate); only exec-stable facts may decide identity."""
        run_dir = self.root / "exec-race"
        attachment = {
            "mission_id": "mission-exec",
            "reservation_id": "reservation-exec",
            "run_node_id": "run-exec",
            "run_payload": {
                "engine": "test",
                "allocation": {"run_id": "allocation"},
                "run_dir": run_dir.resolve().as_posix(),
            },
        }
        handle = _launch(self,
            run_node_id="run-exec", run_dir=run_dir,
            argv=["/bin/sh", "-c", "sleep 60"], cwd=self.root, prompt="",
            timeout_seconds=120, poll_interval_seconds=0.01,
            attachment=attachment,
        )
        try:
            token_files = list(run_dir.glob(".supervisor-attachment-*.json"))
            self.assertEqual(len(token_files), 1)
            raw = json.loads(token_files[0].read_text(encoding="utf-8"))
            # Simulate the pre-exec capture: the recorded executable names an
            # image the process no longer runs. Identity must still match on
            # the exec-stable facts.
            raw["process_identity"]["executable"] = "/bin/pre-exec-image"
            token_files[0].write_text(json.dumps(raw, sort_keys=True),
                                      encoding="utf-8")
            matches = matching_supervisors(
                run_dir=run_dir, mission_id="mission-exec",
                reservation_id="reservation-exec", run_node_id="run-exec",
            )
            self.assertEqual(len(matches), 1)
            self.assertEqual(
                matches[0].handle.supervisor_pid, handle.supervisor_pid)
            # A different start time is a recycled pid and must still refuse.
            raw["process_identity"]["executable"] = ""
            raw["process_identity"]["started_at"] = "0.000000"
            token_files[0].write_text(json.dumps(raw, sort_keys=True),
                                      encoding="utf-8")
            self.assertEqual(matching_supervisors(
                run_dir=run_dir, mission_id="mission-exec",
                reservation_id="reservation-exec", run_node_id="run-exec",
            ), [])
        finally:
            handle.cancel()

    def test_attachment_rejects_stale_malformed_and_mismatched_identity(self):
        run_dir = self.root / "identity"
        handle = _launch(self,
            run_node_id="run-identity", run_dir=run_dir,
            argv=["/bin/sh", "-c", "sleep 60"], cwd=self.root, prompt="",
            timeout_seconds=120, poll_interval_seconds=0.01,
            attachment={
                "mission_id": "mission",
                "reservation_id": "reservation",
                "run_node_id": "run-identity",
                "run_payload": {
                    "engine": "test", "allocation": {},
                    "run_dir": run_dir.resolve().as_posix(),
                },
            },
        )
        attachment_path = next(run_dir.glob(".supervisor-attachment-*.json"))
        original = json.loads(attachment_path.read_text(encoding="utf-8"))
        expected = {
            "run_dir": run_dir, "mission_id": "mission",
            "reservation_id": "reservation", "run_node_id": "run-identity",
        }
        try:
            malformed = dict(original)
            malformed["supervisor_pid"] = "not-a-pid"
            attachment_path.write_text(json.dumps(malformed), encoding="utf-8")
            self.assertEqual(matching_supervisors(**expected), [])

            mismatched_dir = dict(original)
            mismatched_dir["run_dir"] = (self.root / "other").as_posix()
            attachment_path.write_text(
                json.dumps(mismatched_dir), encoding="utf-8")
            self.assertEqual(matching_supervisors(**expected), [])

            attachment_path.write_text(json.dumps(original), encoding="utf-8")
            recycled = dict(original["process_identity"])
            recycled["started_at"] = "Mon Jan 1 00:00:00 1990"
            with patch(
                "agentos.runner.process._process_identity",
                return_value=recycled,
            ):
                self.assertEqual(matching_supervisors(**expected), [])
        finally:
            attachment_path.write_text(json.dumps(original), encoding="utf-8")
            handle.cancel()

    def test_declared_setup_artifact_is_accepted(self):
        run_dir = self.root / "configured"
        (run_dir / "adapter-config").mkdir(parents=True)
        handle = _launch(self,
            run_node_id="configured", run_dir=run_dir,
            argv=["/bin/sh", "-c", "true"], cwd=self.root, prompt="",
            timeout_seconds=30, poll_interval_seconds=0.01,
            setup_artifacts=("adapter-config",),
        )
        self.assertEqual(wait_for(handle.outcome)["status"], "succeeded")

    def test_supervisor_artifacts_are_rejected_even_if_declared(self):
        for artifact in ("request.json", "stdout"):
            with self.subTest(artifact=artifact):
                run_dir = self.root / artifact.replace(".", "-")
                run_dir.mkdir()
                (run_dir / artifact).touch()
                with patch("agentos.runner.process.subprocess.Popen") as popen:
                    with self.assertRaisesRegex(ProcessError, "run_dir.already_used"):
                        launch(
                            run_node_id=artifact, run_dir=run_dir,
                            argv=["/bin/sh", "-c", "true"], cwd=self.root,
                            prompt="", timeout_seconds=30,
                            setup_artifacts=(artifact,),
                        )
                popen.assert_not_called()

    def test_launch_request_omits_legacy_path_fields(self):
        run_dir = self.root / "no-legacy-fields"
        with patch("agentos.runner.process.subprocess.Popen") as popen:
            popen.return_value = SimpleNamespace(
                pid=999999, wait=lambda *a, **k: 0)
            handle = launch(
                run_node_id="no-legacy", run_dir=run_dir,
                argv=["/bin/sh", "-c", "true"], cwd=self.root,
                prompt="hi", timeout_seconds=30, poll_interval_seconds=0.01,
            )
        request = json.loads(handle.paths.request.read_text(encoding="utf-8"))
        for field in LEGACY_PATH_FIELDS:
            self.assertNotIn(field, request)

    def test_legacy_path_field_mismatch_is_rejected(self):
        run_dir = self.root / "legacy-mismatch"
        run_dir.mkdir()
        request_path = run_dir / "request.json"
        request = _base_request(cwd=self.root)
        request["prompt_path"] = (run_dir / "wrong-prompt").as_posix()
        request_path.write_text(json.dumps(request), encoding="utf-8")

        exit_code = supervisor.main([str(request_path)])

        self.assertEqual(exit_code, 0)
        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertIn("runtime.process_path_invalid", outcome["reasons"])
        self.assertEqual(int((run_dir / "exit").read_text(encoding="ascii")), 125)
        self.assertFalse(request_path.exists())

    def test_matching_legacy_path_fields_are_accepted(self):
        run_dir = self.root / "legacy-match"
        run_dir.mkdir()
        (run_dir / "prompt").write_text("hello", encoding="utf-8")
        (run_dir / "stdout").touch()
        (run_dir / "stderr").touch()
        request_path = run_dir / "request.json"
        request = _base_request(
            cwd=self.root, argv=("/bin/sh", "-c", "cat; echo done"),
        )
        request.update({
            "prompt_path": (run_dir / "prompt").as_posix(),
            "stdout_path": (run_dir / "stdout").as_posix(),
            "stderr_path": (run_dir / "stderr").as_posix(),
            "exit_path": (run_dir / "exit").as_posix(),
            "outcome_path": (run_dir / "outcome").as_posix(),
            "control_path": (run_dir / "control").as_posix(),
        })
        request_path.write_text(json.dumps(request), encoding="utf-8")

        exit_code = supervisor.main([str(request_path)])

        self.assertEqual(exit_code, 0)
        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIn("done", (run_dir / "stdout").read_text(encoding="utf-8"))
        self.assertFalse(request_path.exists())

    def test_wrong_basename_request_path_fails_before_any_artifact_exists(self):
        run_dir = self.root / "wrong-basename"
        run_dir.mkdir()
        request_path = run_dir / "not-request.json"
        request_path.write_text(
            json.dumps(_base_request(cwd=self.root)),
            encoding="utf-8",
        )

        exit_code = supervisor.main([str(request_path)])

        self.assertEqual(exit_code, 64)
        self.assertFalse((run_dir / "exit").exists())
        self.assertFalse((run_dir / "outcome").exists())
        self.assertFalse((run_dir / "prompt").exists())
        # No artifact was touched at all -- the malformed-name request file
        # itself is left exactly as the caller passed it.
        self.assertTrue(request_path.exists())

    def test_symlinked_canonical_artifact_is_refused(self):
        run_dir = self.root / "symlink-artifact"
        run_dir.mkdir()
        decoy = self.root / "decoy-target"
        decoy.write_text("not the real prompt", encoding="utf-8")
        (run_dir / "prompt").symlink_to(decoy)
        request_path = run_dir / "request.json"
        request_path.write_text(
            json.dumps(_base_request(cwd=self.root)),
            encoding="utf-8",
        )

        exit_code = supervisor.main([str(request_path)])

        self.assertEqual(exit_code, 0)
        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertIn("runtime.process_path_invalid", outcome["reasons"])
        self.assertEqual(int((run_dir / "exit").read_text(encoding="ascii")), 125)
        self.assertEqual(decoy.read_text(encoding="utf-8"), "not the real prompt")

    def test_malformed_json_content_fails_closed(self):
        run_dir = self.root / "malformed-json"
        run_dir.mkdir()
        request_path = run_dir / "request.json"
        request_path.write_text("{not valid json", encoding="utf-8")

        exit_code = supervisor.main([str(request_path)])

        self.assertEqual(exit_code, 0)
        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(int((run_dir / "exit").read_text(encoding="ascii")), 125)
        self.assertFalse(request_path.exists())

    def test_immediate_exit_during_group_observation_is_not_supervisor_failure(self):
        completed = SimpleNamespace(pid=123, poll=lambda: 0)
        with patch(
            "agentos.runner.supervisor.os.getpgid",
            side_effect=ProcessLookupError,
        ):
            _validate_provider_group(completed)

    def test_missing_group_for_live_provider_fails_closed(self):
        running = SimpleNamespace(pid=123, poll=lambda: None)
        with patch(
            "agentos.runner.supervisor.os.getpgid",
            side_effect=ProcessLookupError,
        ):
            with self.assertRaisesRegex(
                SupervisorError,
                "runtime.provider_group_invalid",
            ):
                _validate_provider_group(running)


#: The contained supervisor (``remote supervise``) with a stub adapter whose
#: executor is ``sys.argv[2]``; it starts the real detached engine supervisor.
_CONTAINED_SUPERVISE = (
    "import sys\n"
    "from pathlib import Path\n"
    "from unittest import mock\n"
    "from agentos.runner import remote\n"
    "from agentos.runner.adapter import PreparedRun\n"
    "class Adapter:\n"
    "    def prepare_run(self, context):\n"
    "        return PreparedRun((sys.executable, '-c', sys.argv[2]), {'PATH': '/usr/bin:/bin'})\n"
    "with mock.patch.object(remote, '_adapter_registry', return_value={'codex': Adapter}):\n"
    "    sys.exit(remote.supervise(Path(sys.argv[1]), outcome_name='outcome'))\n"
)
#: An executor tool child that SIGKILLs its own process group, as a test
#: module that manages process groups can (run 01m7tekzet04k9qtey1508dtzv).
_GROUP_KILLER = (
    "import subprocess, sys\n"
    "subprocess.run([sys.executable, '-c',"
    " 'import os, signal; os.killpg(os.getpgrp(), signal.SIGKILL)'])\n"
)


class ContainedSupervisorGroupKillTest(unittest.TestCase):
    """A kill of the executor's process group never reaches the supervisors."""

    def test_executor_group_sigkill_leaves_the_supervisor_recording_the_outcome(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        worktree, run_dir = root / "worktree", root / "run"
        worktree.mkdir()
        request_path = root / "launch.json"
        request_path.write_text(json.dumps({
            "run_id": "group-kill", "run_dir": run_dir.as_posix(),
            "repository_path": root.as_posix(), "worktree_path": worktree.as_posix(),
            "branch": "agentos/remote-group-kill", "base_branch": "main",
            "base_commit": "a" * 40, "origin": "unused", "engine": "codex",
            "model": None, "network": False, "prompt": "run the tests",
            "writable_paths": ["src/"], "limits": {}, "timeout_seconds": 60,
        }), encoding="utf-8")
        package_root = Path(supervisor.__file__).resolve().parents[2]
        # Its own session, as bubblewrap's --new-session gives the real one.
        contained = subprocess.Popen(
            [sys.executable, "-c", _CONTAINED_SUPERVISE, request_path.as_posix(), _GROUP_KILLER],
            cwd=root, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": package_root.as_posix()},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            output, _ = contained.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(contained.pid, signal.SIGKILL)
            contained.communicate()
            self.fail("the contained supervisor never recorded an outcome")
        self.assertEqual(contained.returncode, 0, output.decode(errors="replace"))
        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "provider_failed", outcome)
        self.assertEqual(outcome["provider_exit_code"], -signal.SIGKILL, outcome)
        self.assertTrue(outcome["provider_group_dead"], outcome)
        self.assertNotIn(outcome["provider_pgid"], {contained.pid, os.getpgrp()})


class NativeRegistryCase(NativeGraphCase):
    """A native process registry on a disposable project and registered host.

    The native registry records only a Run node whose payload names the same
    supervisor pid and run directory, so each test writes that Run first.
    """

    def setUp(self):
        super().setUp()
        self.host = self.identities.host(self.scope.workspace, f"registry-host-{self.id()}")
        self.registry = self.open_registry()

    def open_registry(self):
        return PostgresProcessRegistry(self.database, self.scope, self.project, host=self.host)

    def record_run(self, handle):
        self.graph.put_node(
            "Run", {"supervisor_pid": handle.supervisor_pid,
                    "run_dir": handle.paths.run_dir.as_posix()},
            {"creator": "test"}, node_id=handle.run_node_id)
        self.registry.record(handle)
        return handle


class NativeRegistryRoundTripTest(NativeRegistryCase):
    def test_registry_round_trip(self):
        handle = _launch(self,
            run_node_id="run5", run_dir=self.root / "run5",
            argv=["/bin/sh", "-c", "true"], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
        )
        self.record_run(handle)
        loaded = self.registry.get("run5")
        self.assertEqual(loaded.supervisor_pid, handle.supervisor_pid)
        self.assertEqual(len(self.registry.active()), 1)
        self.registry.mark("run5", "finished")
        self.assertEqual(self.registry.active(), [])
        wait_for(handle.outcome)


class WedgedIdleRegistryTest(NativeRegistryCase):
    """`sample_wedged_idle` persistence and flat-window accounting on the
    native registry -- unit-level, against explicit output/CPU readings (no
    real `ps`/subprocess needed for these; the real-process integration
    lives in `WedgedIdleLiveProcessTest` below)."""

    def _seed(self, run_node_id, pid=4242):
        return self.record_run(ProcessHandle(
            run_node_id=run_node_id, supervisor_pid=pid,
            paths=RunPaths(self.root)))

    def test_first_sample_records_baseline_with_no_delta(self):
        self._seed("wedge-1")
        sample = self.registry.sample_wedged_idle(
            "wedge-1", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        self.assertEqual(sample, WedgedIdleSample(window_deltas=[], wedged=False))

    def test_flat_windows_accumulate_to_wedged_at_the_default_threshold(self):
        self._seed("wedge-2")
        samples = [
            self.registry.sample_wedged_idle(
                "wedge-2", output_bytes=0, cpu_seconds=1.0,
                min_interval_seconds=0)
            for _ in range(4)
        ]
        self.assertEqual([s.wedged for s in samples], [False, False, False, True])
        self.assertEqual(samples[-1].window_deltas, [(0, 0.0), (0, 0.0), (0, 0.0)])
        # the registry's own classification always agrees with the pure
        # function applied to the same history it just persisted
        self.assertEqual(
            samples[-1].wedged,
            is_wedged_idle(samples[-1].window_deltas, threshold=3))

    def test_a_single_nonzero_delta_defers_wedged_until_the_streak_clears(self):
        self._seed("wedge-3")
        readings = [(0, 1.0), (0, 1.0), (5, 1.0), (5, 1.0), (5, 1.0), (5, 1.0)]
        samples = [
            self.registry.sample_wedged_idle(
                "wedge-3", output_bytes=o, cpu_seconds=c, min_interval_seconds=0)
            for o, c in readings
        ]
        # a real output byte lands at index 2 (delta 0->5); the trailing
        # 3-window classifier only clears it once index 2's delta has aged
        # out of the window, at index 5 -- one nonzero delta costs three
        # samples of deferred detection, not just one.
        self.assertEqual(
            [s.wedged for s in samples],
            [False, False, False, False, False, True])

    def test_unobservable_reading_is_skipped_not_recorded_as_a_fabricated_zero(self):
        self._seed("wedge-4")
        self.registry.sample_wedged_idle(
            "wedge-4", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        skipped = self.registry.sample_wedged_idle(
            "wedge-4", output_bytes=None, cpu_seconds=None,
            min_interval_seconds=0)
        self.assertEqual(skipped.window_deltas, [])
        # the next real sample still compares against the ORIGINAL baseline,
        # not a fabricated zero-delta from the skipped poll
        resumed = self.registry.sample_wedged_idle(
            "wedge-4", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        self.assertEqual(resumed.window_deltas, [(0, 0.0)])

    def test_min_interval_gates_recording_not_just_the_read(self):
        self._seed("wedge-5")
        self.registry.sample_wedged_idle(
            "wedge-5", output_bytes=0, cpu_seconds=0.0,
            min_interval_seconds=1000)
        gated = self.registry.sample_wedged_idle(
            "wedge-5", output_bytes=999, cpu_seconds=999.0,
            min_interval_seconds=1000)
        self.assertEqual(gated.window_deltas, [])

    def test_sample_history_persists_across_registry_reopen(self):
        self._seed("wedge-6")
        self.registry.sample_wedged_idle(
            "wedge-6", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        self.registry.sample_wedged_idle(
            "wedge-6", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        reopened = self.open_registry()
        sample = reopened.sample_wedged_idle(
            "wedge-6", output_bytes=0, cpu_seconds=1.0, min_interval_seconds=0)
        self.assertEqual(sample.window_deltas, [(0, 0.0), (0, 0.0)])

    def test_unknown_run_node_id_returns_empty_not_wedged(self):
        sample = self.registry.sample_wedged_idle(
            "no-such-run", output_bytes=0, cpu_seconds=0.0,
            min_interval_seconds=0)
        self.assertEqual(sample, WedgedIdleSample(window_deltas=[], wedged=False))


class WedgedIdleLiveProcessTest(NativeRegistryCase):
    """`executor_cpu_sample` and `sample_wedged_idle` against a REAL
    detached supervisor + provider process -- the real `ps` read this
    mission's contained verification cannot exercise (a Seatbelt-sandboxed
    `ps` denies exec entirely there); the deploy gate runs this uncontained.
    """

    def test_executor_cpu_sample_finds_the_supervisors_live_child(self):
        handle = _launch(self,
            run_node_id="wedge-live-1", run_dir=self.root / "wedge-live-1",
            argv=["/bin/sh", "-c", "sleep 5"], cwd=self.root,
            prompt="", timeout_seconds=30, poll_interval_seconds=0.01,
        )
        try:
            sample = wait_for(
                lambda: executor_cpu_sample(handle.supervisor_pid))
            executor_pid, cpu_seconds = sample
            self.assertNotEqual(executor_pid, handle.supervisor_pid)
            self.assertGreaterEqual(cpu_seconds, 0.0)
        finally:
            handle.cancel(timeout_seconds=5)

    def test_a_real_idle_provider_is_eventually_classified_wedged(self):
        """No mocking anywhere: a real `sleep`-only provider produces no
        stdout and (genuinely) no process-group CPU time, so repeated real
        `ps` samples fed straight into the registry converge on wedged."""
        registry = self.registry
        handle = _launch(self,
            run_node_id="wedge-live-2", run_dir=self.root / "wedge-live-2",
            argv=["/bin/sh", "-c", "sleep 30"], cwd=self.root,
            prompt="", timeout_seconds=60, poll_interval_seconds=0.01,
        )
        self.record_run(handle)
        try:
            def poll_once():
                try:
                    output_bytes = handle.paths.stdout.stat().st_size
                except OSError:
                    output_bytes = None
                cpu_sample = executor_cpu_sample(handle.supervisor_pid)
                cpu_seconds = cpu_sample[1] if cpu_sample is not None else None
                return registry.sample_wedged_idle(
                    "wedge-live-2", output_bytes=output_bytes,
                    cpu_seconds=cpu_seconds, min_interval_seconds=0.05)

            wait_for(lambda: (poll_once().wedged or None), timeout=20.0)
        finally:
            handle.cancel(timeout_seconds=5)


HARNESS_PACKAGE = Path(__file__).resolve().parents[1] / "agentos"

_APPLIED_LIMITS = {
    "schema": "agentos.runtime-resource-limits.v1",
    "hard_deadline_seconds": 5.0,
    "cpu_soft_seconds": 5,
    "cpu_hard_seconds": 6,
    "process_ceiling": 1000,
    "process_allowance": 64,
    "open_files": 1024,
    "memory_bytes": None,
}


def _copy_harness_package(parent: Path) -> Path:
    """Copy the ``agentos`` package under ``parent`` and return its path."""
    package = parent / "agentos"
    shutil.copytree(
        HARNESS_PACKAGE, package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return package


def _inventory(package_dir: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(package_dir.rglob("*")):
        if path.is_file():
            rel = path.relative_to(package_dir).as_posix()
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _wrapper_env(package_parent: Path, write_fd: int) -> dict:
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(package_parent),
        LIMITS_ENV: json.dumps(
            _APPLIED_LIMITS, sort_keys=True, separators=(",", ":")),
        READY_FD_ENV: str(write_fd),
        PROVIDER_PYTHONPATH_ENV: "null",
    }


def _run_wrapper(package_parent: Path, wrapped_argv: list[str], *, cwd: Path):
    read_fd, write_fd = os.pipe()
    try:
        env = _wrapper_env(package_parent, write_fd)
        return subprocess.run(
            wrapped_argv, cwd=cwd, env=env, pass_fds=(write_fd,),
            capture_output=True, timeout=30,
        )
    finally:
        os.close(write_fd)
        os.close(read_fd)


class ResourceLauncherBytecodeRegressionTest(unittest.TestCase):
    """Disposable-copy process regression for the trusted wrapper's bytecode.

    The original wrapper invocation (``python3 -m agentos.runner.resource_exec``)
    writes ``.pyc`` bytecode into the harness package it imports from, changing
    the file inventory a concurrent verifier hashes. The repaired invocation
    (``python3 -B -m ...``) must leave the copied package byte-for-byte
    unchanged, including under overlapping launches. These spawn real
    processes, so they run in the deploy gate, not contained verification.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _original(self):
        return [sys.executable, "-m", "agentos.runner.resource_exec",
                "--", "/usr/bin/true"]

    def _repaired(self):
        return [sys.executable, "-B", "-m", "agentos.runner.resource_exec",
                "--", "/usr/bin/true"]

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_original_wrapper_writes_bytecode(self):
        parent = self.root / "original"
        package = _copy_harness_package(parent)
        before = _inventory(package)
        result = _run_wrapper(parent, self._original(), cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        after = _inventory(package)
        self.assertNotEqual(before, after)
        self.assertTrue(any(
            name.endswith(".pyc") for name in after if name not in before))

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_repaired_wrapper_preserves_inventory_and_hashes(self):
        parent = self.root / "repaired"
        package = _copy_harness_package(parent)
        before = _inventory(package)
        result = _run_wrapper(parent, self._repaired(), cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        after = _inventory(package)
        self.assertEqual(before, after)

    @unittest.skipUnless(
        runtime_resources.host_supported(), "requires Darwin resource limits")
    def test_overlapping_repaired_launches_preserve_inventory(self):
        parent = self.root / "overlap"
        package = _copy_harness_package(parent)
        before = _inventory(package)
        read_fd, write_fd = os.pipe()
        env = _wrapper_env(parent, write_fd)
        try:
            children = [
                subprocess.Popen(
                    self._repaired(), cwd=self.root, env=env,
                    pass_fds=(write_fd,),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                for _ in range(4)
            ]
            for child in children:
                self.assertEqual(child.wait(timeout=30), 0)
        finally:
            os.close(write_fd)
            os.close(read_fd)
        after = _inventory(package)
        self.assertEqual(before, after)


from dataclasses import replace
from agentos.runner.executor import LocalExecutor
from agentos.runner.claude_process import AUTHORITY_KEY, ClaudeProcessError
from agentos.storage.node_reads import select
from agentos import tool_interrupts
from tests.test_claude_process import ClaudeProcessFixture


class DetachedClaudeTest(ClaudeProcessFixture):
    """Real LocalExecutor, credential pipe, detached supervisor and child group."""

    def storage_binding(self):
        """What _storage_authority reads from a native state root: this project on a registered host."""
        host = self.identities.host(self.scope.workspace, f"fixture-host-{self.id()}")
        return {"workspace": str(self.scope.workspace), "principal": str(self.scope.principal),
                "project": str(self.project), "host": str(host), "dsn": self.runtime_dsn}

    def launch_child(self, mode="normal", *, timeout=5, resources=None, storage=None,
                     cell=False, request_edit=None, supervisor_setup=""):
        prepared = replace(self.prepared, environment={
            **self.prepared.environment, "FIXTURE_MODE": mode, "TMPDIR": str(self.root)})
        original_popen = subprocess.Popen
        # The supervisor opens the disposable native project through the real
        # authority opener. All process, credential, approval, transport and
        # artifact code runs across the real boundary.
        code = "from agentos.runner import supervisor; "
        if cell:
            code += ("from types import SimpleNamespace; "
                     "supervisor._start_cell = lambda paths: SimpleNamespace("
                     "environment={'EGRESS_FIXTURE': 'enforced'}, stop=lambda: "
                     "paths.run_dir.joinpath('cell-stopped').touch()); ")
        code += f"exec({supervisor_setup!r}); import sys; sys.exit(supervisor.main(sys.argv[1:]))"

        def spawn(command, **kwargs):
            self.assertEqual(command[1:3], ["-m", "agentos.runner.supervisor"])
            if request_edit is not None:
                path = Path(command[-1])
                request = json.loads(path.read_text())
                request_edit(request)
                path.write_text(json.dumps(request))
            return original_popen([command[0], "-B", "-c", code, command[-1]], **kwargs)

        binding = storage or self.storage_binding()
        with patch("agentos.runner.claude_process._storage_authority", return_value=binding), \
                patch("agentos.runner.process.subprocess.Popen", side_effect=spawn):
            handle = LocalExecutor().launch(
                run_node_id=self.launch.run_id, run_dir=self.context.run_dir,
                argv=list(prepared.argv), environment=dict(prepared.environment),
                cwd=self.root, prompt="Inspect λ", timeout_seconds=timeout,
                poll_interval_seconds=0.005, setup_artifacts=prepared.setup_artifacts,
                credential_environment_keys=self.adapter.credential_environment_keys,
                claude_launch=self.launch, claude_authority=self.authority,
                resource_limits=resources)
        self.addCleanup(handle.wait)
        self.addCleanup(handle.cancel)
        return handle

    def finish(self, handle, owner=lambda: None):
        def tick():
            owner()
            return handle.outcome()
        outcome = wait_for(tick, timeout=12)
        self.assertEqual(handle.wait(), outcome)
        self.stdout.write(handle.paths.stdout.read_bytes())
        self.stderr.write(handle.paths.stderr.read_bytes())
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), {"cancelled": 130, "timed_out": 124,
                         "supervisor_failed": 125}.get(outcome["status"], outcome["provider_exit_code"]))
        if outcome["provider_pid"] is not None and (self.root / "identity").exists():
            identity = json.loads((self.root / "identity").read_text())
            self.assertEqual(outcome["provider_pid"], identity["pid"])
            self.assert_reaped()
        return outcome

    def test_held_and_paused_wait_until_resumed_then_execute_once(self):
        # Instrument only this supervisor; acknowledge a completed held poll
        # before blocking the sole approval consumer between owner writes.
        setup = f"""
from pathlib import Path
from agentos.runner.claude import ClaudePermissionBridge
from tests.support import wait_until
sync_root = Path({str(self.root)!r})
original_settle = ClaudePermissionBridge.settle
paused_polls = 0
def synchronized_settle(bridge, **kwargs):
    global paused_polls
    result = original_settle(bridge, **kwargs)
    states = [row['status'] for row in bridge.requests()]
    if 'held' in states and not (sync_root / 'poll-held').exists():
        (sync_root / 'poll-held').touch()
        wait_until(lambda: (sync_root / 'poll-release').exists(), timeout=5,
                   describe='owner did not release held-call polling',
                   evidence=lambda: bridge.requests())
    if 'paused' in states:
        paused_polls += 1
        (sync_root / ('poll-paused-' + str(paused_polls))).touch()
    return result
ClaudePermissionBridge.settle = synchronized_settle
"""
        handle = self.launch_child(supervisor_setup=setup)
        release = self.root / "poll-release"
        # Registered after launch: release runs before cancel/wait even when
        # an assertion fails while the supervisor is inside the barrier.
        self.addCleanup(release.touch)

        def await_poll(marker):
            wait_for(lambda: (self.root / marker).exists(), timeout=5,
                     describe=f"supervisor did not acknowledge {marker}",
                     evidence=lambda: {"held": self.held(), "outcome": handle.outcome(),
                                       "stderr": handle.paths.stderr.read_text()})

        await_poll("poll-held")
        held = self.held()[0]
        self.assertEqual(held["status"], "held")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(self.lines("responses"), [])
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual(self.held()[0]["status"], "paused")
        release.touch()
        # These acknowledgements follow real settle calls with polling active.
        await_poll("poll-paused-3")
        self.assertEqual(self.held()[0]["status"], "paused")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(self.lines("responses"), [])
        self.answer(held, "resume")
        outcome = self.finish(handle)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual(len(self.lines("responses")), 1)
        self.assertEqual(self.held()[0]["status"], "executed")
        identity = json.loads((self.root / "identity").read_text())
        self.assertEqual(identity["credential"], "disposable-fixture-token")
        self.assertIsNone(identity["graph_authority"])
        self.assertIsNone(identity["credential_fd"])
        self.assertEqual((self.root / "sandbox-ran").read_text(), str(self.context.run_dir / "sandbox.sbpl"))
        self.assertEqual(self.lines("prompt.json")[0]["message"]["content"], "Inspect λ")
        events = select(self.graph, "Event")
        self.assertTrue(all(row.payload["run"] == self.launch.run_id for row in events if "run" in row.payload))
        self.assertEqual(self.held()[0]["arguments"]["session_id"], self.launch.session_id)
        self.assertNotIn("disposable-fixture-token", str([row.payload for row in events]))

    def test_rejection_never_executes(self):
        handle = self.launch_child()

        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")

        self.assertEqual(self.finish(handle, reject)["status"], "succeeded")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(len(self.lines("responses")), 1)

    def test_edit_requires_fresh_approval(self):
        handle = self.launch_child("edit")
        waits = []

        def edit():
            for held in self.held():
                if held["status"] != "held":
                    continue
                args = held["arguments"]
                if args["request_id"] == "req-1":
                    successor = self.answer(held, "edit", arguments={**args, "input": {"command": "edited"}})
                    self.answer(tool_interrupts.state(self.graph, successor["successor"]), "approve")
                elif args["request_id"] == "req-2":
                    self.assertEqual(self.lines("executions"), [])
                    waits.append(held["interrupt_id"])
                    if len(waits) == 4:
                        self.answer(held, "approve")

        self.assertEqual(self.finish(handle, edit)["status"], "succeeded")
        self.assertEqual(len(waits), 4)
        self.assertEqual(self.lines("executions"), [{"command": "edited"}])

    def test_duplicate_delivery_and_closed_session_never_replay(self):
        handle = self.launch_child("duplicate")
        self.assertEqual(self.finish(handle, self.approve)["status"], "succeeded")
        self.assertEqual(len(self.lines("responses")), 1)
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.context = replace(self.context, run_dir=self.root / "second")
        self.context.run_dir.mkdir()
        handle = self.launch_child()
        self.assertEqual(self.finish(handle)["status"], "supervisor_failed")
        self.assertIn("session_already_used", str(handle.outcome()["reasons"]))
        self.assertIsNone(handle.outcome()["provider_pid"])
        self.assertEqual(len(self.lines("executions")), 1)

    def test_cancel_reaps_provider_and_descendant(self):
        handle = self.launch_child("descendant")
        wait_for(lambda: self.held())
        handle.cancel()
        self.assertEqual(self.finish(handle)["status"], "cancelled")
        self.assertEqual(self.lines("executions"), [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "descendant").read_text()), 0)

    def test_hard_deadline_reaps_paused_term_ignoring_provider(self):
        handle = self.launch_child("ignore_term", timeout=0.5)

        def pause():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "pause")

        self.assertEqual(self.finish(handle, pause)["status"], "timed_out")
        self.assertEqual(self.lines("executions"), [])

    def test_transport_failures_reap_and_disconnect_never_replays(self):
        handle = self.launch_child("disconnect")
        outcome = self.finish(handle)
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["claude.process.disconnected"])
        self.assertEqual(self.lines("executions"), [])
        self.approve()
        self.assertEqual(self.lines("responses"), [])

    def test_broken_reply_is_in_doubt_and_never_replayed(self):
        from agentos.runner.claude import REPLY_EVENT, ClaudePermissionBridge
        from unittest.mock import Mock
        handle = self.launch_child("broken_stdin")
        self.assertEqual(self.finish(handle, self.approve)["status"], "supervisor_failed")
        self.assertEqual(self.held()[0]["status"], "in_doubt")
        self.assertEqual(len(select(self.graph, "Event", kinds=(REPLY_EVENT,))), 1)
        transport = Mock()
        bridge = ClaudePermissionBridge(self.graph, transport, run_id=self.launch.run_id,
                                        session_id=self.launch.session_id)
        self.assertEqual(bridge.settle(), [])
        transport.send.assert_not_called()
        self.assertEqual(self.lines("executions"), [])

    def test_permission_egress_cell_is_owned_until_cleanup(self):
        handle = self.launch_child(cell=True)
        self.assertEqual(self.finish(handle, self.approve)["status"], "succeeded")
        self.assertTrue((handle.paths.run_dir / "cell-stopped").exists())
        self.assertEqual(json.loads((self.root / "identity").read_text())["egress"], "enforced")

    def test_invalid_egress_manifest_refuses_permission_provider(self):
        (self.context.run_dir / "egress.json").write_text("{}")
        handle = self.launch_child()
        self.assertEqual(self.finish(handle)["status"], "supervisor_failed")
        self.assertFalse((self.root / "identity").exists())

    def test_malformed_transport_is_a_terminal_supervisor_failure(self):
        handle = self.launch_child("malformed")
        self.assertEqual(self.finish(handle)["status"], "supervisor_failed")
        self.assertEqual(self.lines("executions"), [])

    def test_missing_or_mismatched_authority_fails_before_supervisor_spawn(self):
        base = dict(run_node_id=self.launch.run_id, run_dir=self.root / "refused",
                    argv=list(self.prepared.argv), environment=dict(self.prepared.environment),
                    cwd=self.root, prompt="", timeout_seconds=1,
                    credential_environment_keys=self.adapter.credential_environment_keys,
                    claude_launch=self.launch, claude_authority=self.authority)
        for changes in (dict(claude_authority=None), dict(claude_launch=None),
                        dict(claude_authority=replace(self.authority, run_id="foreign")),
                        dict(claude_authority=replace(self.authority, session_id="foreign")),
                        dict(claude_launch=None, claude_authority=None),
                        dict(run_node_id="foreign"), dict(stdin_mode="devnull"),
                        dict(claude_authority=replace(self.authority, state_root=self.root / "missing-storage"))):
            with self.subTest(changes=changes), patch("agentos.runner.process._spawn_supervisor") as spawn:
                with self.assertRaises(ClaudeProcessError):
                    LocalExecutor().launch(**{**base, **changes})
                spawn.assert_not_called()
            shutil.rmtree(base["run_dir"])

    def test_provider_environment_cannot_supply_authority(self):
        with patch("agentos.runner.process._spawn_supervisor") as spawn:
            with self.assertRaisesRegex(ProcessError, "authority_reserved"):
                LocalExecutor().launch(
                    run_node_id=self.launch.run_id, run_dir=self.root / "reserved",
                    argv=list(self.prepared.argv), cwd=self.root, prompt="", timeout_seconds=1,
                    environment={"PATH": "/bin", AUTHORITY_KEY: "provider-selected-storage"},
                    credential_environment_keys=(AUTHORITY_KEY,), claude_launch=self.launch,
                    claude_authority=self.authority)
            spawn.assert_not_called()

    def test_unavailable_authority_fails_without_provider_execution(self):
        handle = self.launch_child(storage={"principal": "foreign", "dsn": "not-a-credential"})
        outcome = self.finish(handle)
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertIsNone(outcome["provider_pid"])
        self.assertFalse((self.root / "identity").exists())

    def test_permission_request_requires_the_private_authority_pipe(self):
        handle = self.launch_child(request_edit=lambda request: request.update(credential_environment_keys=[]))
        outcome = self.finish(handle)
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertIsNone(outcome["provider_pid"])
        self.assertFalse((self.root / "identity").exists())

    def test_request_cannot_replace_pipe_attested_command(self):
        handle = self.launch_child(request_edit=lambda request: request.update(argv=["/bin/false"]))
        self.assertEqual(self.finish(handle)["status"], "supervisor_failed")
        self.assertFalse((self.root / "identity").exists())

    def test_authority_and_provider_token_are_absent_from_request_artifacts(self):
        binding = self.storage_binding()
        handle = self.launch_child(storage=binding)
        wait_for(lambda: self.held())
        request = handle.paths.request.read_text()
        self.assertNotIn(binding["principal"], request)
        self.assertNotIn(binding["dsn"], request)
        self.assertNotIn("disposable-fixture-token", request)
        self.assertEqual(self.finish(handle, self.approve)["status"], "succeeded")
        log = handle.paths.supervisor_log.read_text()
        self.assertNotIn(binding["principal"], log)
        self.assertNotIn(binding["dsn"], log)

    @unittest.skipUnless(runtime_resources.host_supported(), "requires host resource limits")
    def test_permission_resources_and_egress_cell_keep_lifecycle(self):
        handle = self.launch_child("ignore_term", timeout=10,
                                   resources=_resource_limits(deadline=0.5), cell=True)
        outcome = self.finish(handle)
        self.assertEqual(outcome["status"], "timed_out")
        self.assertEqual(outcome["resource_limits"]["requested"]["hard_deadline_seconds"], 0.5)
        self.assertTrue((handle.paths.run_dir / "cell-stopped").exists())


if __name__ == "__main__":
    unittest.main()
