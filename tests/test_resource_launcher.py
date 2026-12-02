"""Contained proof surface for the trusted resource launcher.

The resource-limited launch wraps the provider in
``python3 -B -m agentos.runner.resource_exec``. The ``-B`` flag is
interpreter-local: it stops the trusted wrapper from writing ``.pyc``
bytecode into the harness package while it imports ``resource_exec``, without
injecting any bytecode environment variable into the provider. A concurrent
verifier hashing the package would otherwise see the file inventory change.

These tests mock process creation and the operating-system boundaries so the
real ``_start_provider`` and ``resource_exec.main`` run without spawning a
child, opening a socket, or applying resource limits.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agentos.runner import resource_exec
from agentos.runner import supervisor
from agentos.runner.resource_exec import (
    LIMITS_ENV,
    PROVIDER_PYTHONPATH_ENV,
    READY_FD_ENV,
)

APPLIED = {
    "schema": "agentos.runtime-resource-limits.v1",
    "hard_deadline_seconds": 5.0,
    "cpu_soft_seconds": 5,
    "cpu_hard_seconds": 6,
    "process_ceiling": 100,
    "process_allowance": 64,
    "open_files": 1024,
    "memory_bytes": None,
}

ACK = json.dumps(APPLIED, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _resource_limits():
    return {
        "schema": "agentos.runtime-resource-limits.v1",
        "hard_deadline_seconds": 5.0,
        "cpu_seconds": 5,
        "max_processes": 64,
        "max_open_files": 1024,
        "memory_bytes": None,
    }


class ResourceLauncherTest(unittest.TestCase):
    """The launcher (``supervisor._start_provider``) with mocked boundaries."""

    def _invoke(self):
        """Call ``_start_provider`` with the standard fixed arguments."""
        return supervisor._start_provider(
            ["/usr/bin/true"], cwd=Path("/tmp"),
            environment={"PATH": "/usr/bin:/bin"},
            stdin=None, stdout=None, stderr=None,
            requested_resources=_resource_limits(),
        )

    def _start(self, *, environment=None, requested_resources=_resource_limits()):
        """Run ``_start_provider`` with a mocked pipe, Popen, and ack read.

        Returns ``(result, popen_call)`` where ``popen_call`` is the
        ``subprocess.Popen`` call captured by the mock.
        """
        read_fd, write_fd = 10, 11
        provider = object()
        popen_calls = []

        def fake_popen(*args, **kwargs):
            popen_calls.append((args, kwargs))
            return provider

        with (
            patch.object(supervisor.os, "pipe", return_value=(read_fd, write_fd)),
            patch.object(supervisor.os, "close"),
            patch.object(supervisor.os, "read", return_value=ACK),
            patch.object(supervisor.select, "select", return_value=([read_fd], [], [])),
            patch.object(supervisor.subprocess, "Popen", side_effect=fake_popen),
            patch.object(supervisor.resources_mod, "validate", return_value=_resource_limits()),
            patch.object(supervisor.resources_mod, "applied_limits", return_value=APPLIED),
        ):
            result = supervisor._start_provider(
                ["/usr/bin/true"], cwd=Path("/tmp"),
                environment=environment or {"PATH": "/usr/bin:/bin"},
                stdin=None, stdout=None, stderr=None,
                requested_resources=requested_resources,
            )
        return result, popen_calls[0]

    def _assert_rejects(self, ack_bytes, select_result):
        """Run a launch whose acknowledgment is missing or mismatched.

        The child must be terminated and ``_start_provider`` must raise
        ``SupervisorError`` with the ``runtime.resources_not_applied`` code.
        """
        read_fd, write_fd = 10, 11
        provider = object()
        with (
            patch.object(supervisor.os, "pipe", return_value=(read_fd, write_fd)),
            patch.object(supervisor.os, "close"),
            patch.object(supervisor.os, "read", return_value=ack_bytes),
            patch.object(supervisor.select, "select", return_value=select_result),
            patch.object(supervisor.subprocess, "Popen", return_value=provider),
            patch.object(supervisor.resources_mod, "validate", return_value=_resource_limits()),
            patch.object(supervisor.resources_mod, "applied_limits", return_value=APPLIED),
            patch.object(supervisor, "_terminate_group") as terminate,
            self.assertRaisesRegex(
                supervisor.SupervisorError, "runtime.resources_not_applied"),
        ):
            self._invoke()
        terminate.assert_called_once_with(provider)

    def _assert_descriptors_closed(self, descriptors):
        for fd in descriptors:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def _close_descriptors(self, descriptors):
        for fd in descriptors:
            with self.assertRaises(OSError):
                os.close(fd)

    def test_wrapped_command_disables_bytecode_writes(self):
        result, (args, kwargs) = self._start()
        wrapped = args[0]
        self.assertEqual(wrapped[0], supervisor.sys.executable)
        self.assertEqual(wrapped[1], "-B")
        self.assertEqual(wrapped[2], "-m")
        self.assertEqual(wrapped[3], "agentos.runner.resource_exec")
        self.assertEqual(wrapped[4], "--")
        self.assertEqual(wrapped[5:], ["/usr/bin/true"])
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", kwargs["env"])
        self.assertIsNotNone(result[0])
        self.assertEqual(result[1]["applied"], APPLIED)

    def test_provider_bytecode_setting_is_preserved(self):
        result, (args, kwargs) = self._start(
            environment={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "0"},
        )
        wrapped = args[0]
        self.assertEqual(wrapped[1], "-B")
        self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "0")

    def test_provider_pythonpath_is_stashed_for_restoration(self):
        result, (args, kwargs) = self._start(
            environment={"PATH": "/usr/bin:/bin", "PYTHONPATH": "provider-value"},
        )
        env = kwargs["env"]
        self.assertEqual(
            env[PROVIDER_PYTHONPATH_ENV], json.dumps("provider-value"))
        self.assertEqual(env["PYTHONPATH"], os.environ.get("PYTHONPATH", ""))

    def test_acknowledgment_success_returns_provider_and_observation(self):
        result, _ = self._start()
        provider, observation = result
        self.assertIsNotNone(provider)
        self.assertEqual(observation["requested"], _resource_limits())
        self.assertEqual(observation["applied"], APPLIED)

    def test_missing_acknowledgment_rejects_and_terminates(self):
        self._assert_rejects(b"", ([], [], []))

    def test_mismatched_acknowledgment_rejects_and_terminates(self):
        self._assert_rejects(b"wrong", ([10], [], []))

    def test_spawn_failure_closes_pipe_descriptors(self):
        descriptors = os.pipe()
        try:
            with (
                patch.object(supervisor.os, "pipe", return_value=descriptors),
                patch.object(supervisor.resources_mod, "validate", return_value=_resource_limits()),
                patch.object(supervisor.resources_mod, "applied_limits", return_value=APPLIED),
                patch.object(
                    supervisor.subprocess, "Popen", side_effect=OSError("spawn failed")),
                self.assertRaisesRegex(OSError, "spawn failed"),
            ):
                self._invoke()
            self._assert_descriptors_closed(descriptors)
        finally:
            self._close_descriptors(descriptors)

    def test_descriptor_cleanup_on_success(self):
        descriptors = os.pipe()
        try:
            with (
                patch.object(supervisor.os, "pipe", return_value=descriptors),
                patch.object(supervisor.os, "read", return_value=ACK),
                patch.object(supervisor.select, "select", return_value=([descriptors[0]], [], [])),
                patch.object(supervisor.subprocess, "Popen", return_value=object()),
                patch.object(supervisor.resources_mod, "validate", return_value=_resource_limits()),
                patch.object(supervisor.resources_mod, "applied_limits", return_value=APPLIED),
            ):
                self._invoke()
            self._assert_descriptors_closed(descriptors)
        finally:
            self._close_descriptors(descriptors)

    def test_direct_launch_without_resource_limits(self):
        provider = object()
        with patch.object(supervisor.subprocess, "Popen", return_value=provider) as popen:
            result = supervisor._start_provider(
                ["/usr/bin/true"], cwd=Path("/tmp"),
                environment={"PATH": "/usr/bin:/bin"},
                stdin=None, stdout=None, stderr=None,
                requested_resources=None,
            )
        self.assertEqual(result, (provider, None))
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["/usr/bin/true"])
        self.assertNotIn("-B", args[0])
        self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin"})


class ResourceExecTest(unittest.TestCase):
    """The trusted wrapper (``resource_exec.main``) with mocked boundaries."""

    def _run(self, *, provider_pythonpath, provider_env=None):
        environment = {
            "PATH": "/usr/bin:/bin",
            LIMITS_ENV: json.dumps(APPLIED, sort_keys=True, separators=(",", ":")),
            READY_FD_ENV: "3",
            PROVIDER_PYTHONPATH_ENV: json.dumps(provider_pythonpath),
            "PYTHONPATH": "wrapper-value",
        }
        if provider_env:
            environment.update(provider_env)
        captured = {}

        def fake_execve(path, argv, env):
            captured["path"] = path
            captured["argv"] = argv
            captured["env"] = env

        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(resource_exec, "validate_applied", return_value=APPLIED),
            patch.object(resource_exec, "preexec", return_value=lambda: None),
            patch.object(resource_exec.os, "write"),
            patch.object(resource_exec.os, "close"),
            patch.object(resource_exec.os, "execve", side_effect=fake_execve),
        ):
            code = resource_exec.main(["--", "/usr/bin/true"])
        return code, captured

    def test_restores_provider_pythonpath(self):
        code, captured = self._run(provider_pythonpath="provider-value")
        self.assertEqual(code, 125)
        self.assertEqual(captured["env"]["PYTHONPATH"], "provider-value")
        self.assertEqual(captured["path"], "/usr/bin/true")
        self.assertEqual(captured["argv"], ["/usr/bin/true"])

    def test_absent_provider_pythonpath_is_removed(self):
        code, captured = self._run(provider_pythonpath=None)
        self.assertEqual(code, 125)
        self.assertNotIn("PYTHONPATH", captured["env"])

    def test_wrapper_control_variables_are_not_passed_to_provider(self):
        code, captured = self._run(provider_pythonpath="provider-value")
        for name in (LIMITS_ENV, READY_FD_ENV, PROVIDER_PYTHONPATH_ENV):
            self.assertNotIn(name, captured["env"])

    def test_absent_provider_bytecode_setting_is_not_injected(self):
        code, captured = self._run(provider_pythonpath="provider-value")
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", captured["env"])

    def test_explicit_provider_bytecode_setting_is_preserved(self):
        code, captured = self._run(
            provider_pythonpath="provider-value",
            provider_env={"PYTHONDONTWRITEBYTECODE": "0"},
        )
        self.assertEqual(captured["env"]["PYTHONDONTWRITEBYTECODE"], "0")


if __name__ == "__main__":
    unittest.main()
