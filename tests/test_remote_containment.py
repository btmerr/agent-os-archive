"""Fail-closed remote-execution containment (QJ4AJX4P).

Hermetic: every transport is an in-process fake. No SSH, no
``agentos.runner.process`` import -- this module tests the dispatch-time
containment gate in isolation from the engine-execution machinery.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.runner.remote import (
    CONTAINMENT_UNPROVEN,
    RemoteError,
    RemoteHost,
    SSHTransport,
    TransportFailure,
    establish_remote_containment,
    remote_launch_profile,
)
from agentos.runner import verify as verify_module
from agentos.runner.verify import (
    EXPANDED_VERIFICATION_RECEIPT_SCHEMA,
    VERIFICATION_RECEIPT_SCHEMA,
    _receipt_digest,
    validate_verification_receipt,
)

HOST = RemoteHost("studio", "studio.local", "/srv/agent-os", ("codex",))
PROFILE = "(version 1)\n(deny file-write*)\n"
PROFILE_DIGEST = hashlib.sha256(PROFILE.encode("utf-8")).hexdigest()


class ScriptedTransport:
    """A ``RemoteTransport`` whose ``run`` returns/raises one scripted step
    per call, in order -- no subprocess, no network."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[list[str]] = []

    def run(self, host, argv, *, timeout=30, leg="transfer"):
        self.calls.append(list(argv))
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def _ok(stdout: str) -> dict:
    return {"exit_code": 0, "stdout": stdout, "stderr": ""}


class EstablishRemoteContainmentTests(unittest.TestCase):
    def test_probe_pass_returns_attestation(self):
        transport = ScriptedTransport([
            _ok("studio-host\n/usr/bin/sandbox-exec\n"),
            _ok(PROFILE_DIGEST + "\n"),
            _ok("1\n"),
        ])
        attestation = establish_remote_containment(
            transport, HOST, profile=PROFILE)
        self.assertEqual(attestation, {
            "mode": "remote", "host_identity": "studio-host",
            "profile_digest": "sha256:" + PROFILE_DIGEST,
        })
        self.assertEqual(len(transport.calls), 3)

    def test_sandbox_exec_unavailable_refuses(self):
        transport = ScriptedTransport([
            _ok("studio-host\nMISSING\n"),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertIn("sandbox_profile_unsupported", ctx.exception.detail)

    def test_profile_digest_mismatch_refuses(self):
        transport = ScriptedTransport([
            _ok("studio-host\n/usr/bin/sandbox-exec\n"),
            _ok("f" * 64 + "\n"),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertIn("profile_digest_mismatch", ctx.exception.detail)

    def test_canary_write_succeeded_refuses(self):
        transport = ScriptedTransport([
            _ok("studio-host\n/usr/bin/sandbox-exec\n"),
            _ok(PROFILE_DIGEST + "\n"),
            _ok("0\n"),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertIn("writable_root_confinement_failed", ctx.exception.detail)

    def test_probe_timeout_refuses(self):
        transport = ScriptedTransport([
            _ok("studio-host\n/usr/bin/sandbox-exec\n"),
            TimeoutError("ssh timed out"),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertIn("timeout", ctx.exception.detail)

    def test_garbled_response_refuses(self):
        transport = ScriptedTransport([
            _ok("studio-host\n/usr/bin/sandbox-exec\n"),
            _ok(PROFILE_DIGEST + "\n"),
            _ok("not-a-number\n"),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)

    def test_transport_failure_refuses(self):
        transport = ScriptedTransport([
            RemoteError(TransportFailure.process_exit(
                code="remote.ssh_failed", host=HOST.name, leg="transfer")),
        ])
        with self.assertRaises(RemoteError) as ctx:
            establish_remote_containment(transport, HOST, profile=PROFILE)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertIn("remote.ssh_failed", ctx.exception.detail)


def _fake_runner(responses):
    class _Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(list(argv))
        index = len(calls) - 1
        if index >= len(responses):
            raise AssertionError(f"unexpected transport call: {argv}")
        returncode, stdout = responses[index]
        return _Result(returncode, stdout)

    runner.calls = calls
    return runner


REQUEST = {
    "run_id": "r1", "run_dir": "/srv/agent-os/.agentos-remote/runs/r1",
    "repository_path": "/srv/agent-os",
    "worktree_path": "/srv/agent-os/.agentos-remote/worktrees/r1",
    "branch": "agentos/remote-r1", "base_branch": "main", "base_commit": "a" * 40,
    "origin": "git@example/repo.git", "engine": "codex", "model": None,
    "network": False, "prompt": "do it", "writable_paths": ["agentos/"],
    "limits": {}, "timeout_seconds": 30,
}


class SSHTransportLaunchDispatchTests(unittest.TestCase):
    """The dispatch method actually used by ``service.py``: no mission
    payload may reach the host without a prior attestation success."""

    def setUp(self):
        # The launch profile is the single shared derivation: run-owned
        # TMPDIR + the engine's declared session/auth paths, exactly what
        # SSHTransport.launch builds for this request.
        self.profile = remote_launch_profile(REQUEST)
        self.digest = hashlib.sha256(self.profile.encode("utf-8")).hexdigest()

    def test_launch_composes_attestation_into_run_binding(self):
        runner = _fake_runner([
            (0, "studio-host\n/usr/bin/sandbox-exec\n"),
            (0, self.digest + "\n"),
            (0, "1\n"),
            (0, "12345\n"),
        ])
        transport = SSHTransport(runner=runner)
        location = transport.launch(HOST, REQUEST)
        self.assertEqual(location["supervisor_pid"], 12345)
        self.assertEqual(location["containment"], {
            "mode": "remote", "host_identity": "studio-host",
            "profile_digest": "sha256:" + self.digest,
        })
        self.assertEqual(len(runner.calls), 4)

    def test_old_or_mismatched_host_effort_contract_refuses_before_payload_dispatch(self):
        from agentos.runner.remote import execution_effort_capability
        expected = execution_effort_capability('codex', 'high')
        for reply in (None, {**expected, 'effort': 'low'}, {**expected, 'schema': 'old'}):
            with self.subTest(reply=reply):
                runner = _fake_runner([(0, 'host\n/usr/bin/sandbox-exec\n'),
                    (0, self.digest + '\n'), (0, '1\n'), (0, json.dumps(reply))])
                with self.assertRaisesRegex(RemoteError, 'execution_effort_unsupported'):
                    SSHTransport(runner=runner).launch(HOST, {**REQUEST, 'execution_effort': 'high'})
                self.assertEqual(len(runner.calls), 4)
                self.assertFalse(any('nohup' in ' '.join(call) for call in runner.calls))

    def test_supported_effort_is_checked_in_foreground_before_exact_payload_launch(self):
        from agentos.runner.remote import execution_effort_capability
        request = {**REQUEST, 'execution_effort': 'high'}
        runner = _fake_runner([(0, 'host\n/usr/bin/sandbox-exec\n'), (0, self.digest + '\n'), (0, '1\n'),
            (0, json.dumps(execution_effort_capability('codex', 'high'))), (0, '123\n')])
        transport = SSHTransport(runner=runner)
        with mock.patch.object(transport, '_local', wraps=transport._local) as local:
            result = transport.launch(HOST, request)
        self.assertEqual(result['supervisor_pid'], 123)
        self.assertEqual(json.loads(local.call_args.kwargs['input_text']), request)
        command = ' '.join(runner.calls[-1])
        self.assertLess(command.index('validate_launch_request'), command.index('nohup'))
        self.assertIn('|| exit $?', command)

    def test_launch_passes_exact_attested_profile_to_the_controller(self):
        # The controller's separate real-Seatbelt proof checks that this exact
        # profile wraps its worker before any payload execution occurs.
        runner = _fake_runner([
            (0, "studio-host\n/usr/bin/sandbox-exec\n"),
            (0, self.digest + "\n"),
            (0, "1\n"),
            (0, "12345\n"),
        ])
        transport = SSHTransport(runner=runner)
        transport.launch(HOST, REQUEST)
        launch_command = " ".join(runner.calls[3])
        self.assertIn("agentos.runner.remote launch", launch_command)
        self.assertIn("python3 -I -B", launch_command)
        self.assertIn("--profile", launch_command)
        self.assertIn(shlex.quote(self.profile), launch_command)

    def test_launch_preserves_the_configured_python_environment(self):
        from tests.support import wait_until
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binaries, repo, worktree, run_dir = [root / name for name in ("bin", "repo", "worktree", "run")]
            for path in (binaries, repo, worktree, run_dir):
                path.mkdir()
            marker = root / "selected-runtime"
            runtime = binaries / "python3"
            runtime.write_text("#!/bin/sh\nif [ \"$1\" = '-c' ]; then exec "
                + shlex.quote(sys.executable) + " \"$@\"; fi\n"
                + "printf selected > " + shlex.quote(str(marker)) + "\n")
            runtime.chmod(0o700)
            request = {**REQUEST, "repository_path": str(repo), "worktree_path": str(worktree), "run_dir": str(run_dir)}
            environment = {**os.environ, "PATH": str(binaries) + ":/usr/bin:/bin"}
            def run(argv, **kwargs):
                return subprocess.run(shlex.split(argv[-1]), **{**kwargs, "env": environment})
            with mock.patch("agentos.runner.remote.establish_remote_containment", return_value={"mode": "fixture"}):
                host = RemoteHost("fixture", "fixture.invalid", str(repo), ("codex",))
                location = SSHTransport(runner=run).launch(host, request)
            wait_until(marker.exists, timeout=5, describe="the configured Python was not selected",
                       evidence=lambda: (run_dir / "launcher.log").read_text() if (run_dir / "launcher.log").exists() else "no launcher log")
            self.assertGreater(location["supervisor_pid"], 0)
            self.assertEqual(json.loads((run_dir / "launch.json").read_text()), request)

    def test_launch_refuses_before_any_dispatch_call_on_probe_failure(self):
        runner = _fake_runner([
            (0, "studio-host\nMISSING\n"),
        ])
        transport = SSHTransport(runner=runner)
        with self.assertRaises(RemoteError) as ctx:
            transport.launch(HOST, REQUEST)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertEqual(len(runner.calls), 1)
        self.assertNotIn("nohup", " ".join(runner.calls[0]))

    def test_launch_refuses_on_canary_write_success_before_dispatch(self):
        runner = _fake_runner([
            (0, "studio-host\n/usr/bin/sandbox-exec\n"),
            (0, self.digest + "\n"),
            (0, "0\n"),
        ])
        transport = SSHTransport(runner=runner)
        with self.assertRaises(RemoteError) as ctx:
            transport.launch(HOST, REQUEST)
        self.assertEqual(ctx.exception.code, CONTAINMENT_UNPROVEN)
        self.assertEqual(len(runner.calls), 3)


def _remote_binding(**containment_overrides):
    containment = {
        "mode": "remote", "host_identity": "studio-host",
        "profile_digest": "sha256:" + "a" * 64,
    }
    containment.update(containment_overrides)
    return {
        "cwd": "/srv/x", "argv": ["true"], "base_commit": "a" * 40,
        "head_commit": "b" * 40, "containment": containment,
    }


def _remote_receipt(binding):
    result = {"passed": True, "exit_code": 0, "timed_out": False,
              "duration_ms": 5, "output_digest": "sha256:" + "0" * 64}
    output = {"stdout": {}, "stderr": {}}
    return {
        "schema": VERIFICATION_RECEIPT_SCHEMA, "binding": binding,
        "binding_digest": _receipt_digest(binding), "result": result,
        "output": output,
    }


class RemoteReceiptValidatorTests(unittest.TestCase):
    def _validate(self, receipt):
        return validate_verification_receipt(
            receipt, cwd=Path("/srv/x"), argv=["true"], base_commit="a" * 40,
            head_commit="b" * 40, evidence_root=Path("/tmp"))

    def test_remote_receipt_with_attestation_validates(self):
        self.assertTrue(self._validate(_remote_receipt(_remote_binding())))

    def test_remote_receipt_missing_host_identity_rejected(self):
        binding = _remote_binding()
        del binding["containment"]["host_identity"]
        self.assertFalse(self._validate(_remote_receipt(binding)))

    def test_remote_receipt_missing_profile_digest_rejected(self):
        binding = _remote_binding()
        del binding["containment"]["profile_digest"]
        self.assertFalse(self._validate(_remote_receipt(binding)))

    def test_remote_receipt_malformed_profile_digest_rejected(self):
        binding = _remote_binding(profile_digest="not-a-digest")
        self.assertFalse(self._validate(_remote_receipt(binding)))

    def test_remote_receipt_empty_host_identity_rejected(self):
        binding = _remote_binding(host_identity="")
        self.assertFalse(self._validate(_remote_receipt(binding)))

    def test_remote_receipt_tampered_binding_digest_rejected(self):
        receipt = _remote_receipt(_remote_binding())
        receipt["binding"]["argv"] = ["something-else"]
        self.assertFalse(self._validate(receipt))

    def test_remote_receipt_failed_result_rejected(self):
        binding = _remote_binding()
        receipt = _remote_receipt(binding)
        receipt["result"]["passed"] = False
        receipt["binding_digest"] = _receipt_digest(binding)
        self.assertFalse(self._validate(receipt))

    def test_non_remote_mode_receipts_route_to_existing_local_validators(self):
        compact_receipt = {
            "schema": VERIFICATION_RECEIPT_SCHEMA, "binding": {},
            "binding_digest": "x", "result": {}, "output": {},
        }
        with mock.patch.object(
                verify_module, "_validate_compact_verification_receipt",
                return_value=True) as compact:
            self.assertTrue(self._validate(compact_receipt))
        compact.assert_called_once()

        expanded_receipt = {
            "schema": EXPANDED_VERIFICATION_RECEIPT_SCHEMA, "binding": {},
            "binding_digest": "x", "result": {}, "output": {},
        }
        with mock.patch.object(
                verify_module, "_validate_expanded_verification_receipt",
                return_value=True) as expanded:
            self.assertTrue(self._validate(expanded_receipt))
        expanded.assert_called_once()

    def test_unknown_schema_and_non_dict_receipts_rejected(self):
        self.assertFalse(self._validate(None))
        self.assertFalse(self._validate({"schema": "unknown"}))


if __name__ == "__main__":
    unittest.main()
