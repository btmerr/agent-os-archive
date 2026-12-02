"""Exact-path remote launch canary + leg-attributed transport failures.

Hermetic throughout: every transport is an in-process fake and every
supervisor run uses mocked adapters -- no ssh, no network, no engine CLI,
no ``agentos.runner.process`` import (that import would make this module
containment-hazardous and defer it out of contained mission verification).
Engine-spawn proofs patch ``agentos.runner.remote._launch_prepared_engine``.

Covers, for the currently provisioned remote engines (codex, grok, kimi):

* the structured TransportFailure contract: leg attribution, sanitized
  argv shape, exit code, redacted stderr tail;
* the least-privilege launch grant: exactly the engine's declared
  session/auth paths plus a run-owned TMPDIR, with no securityd,
  mach-lookup, or user-keychain grants;
* the disposable exact-path canary through transport.launch -> supervise,
  including probe-success-then-launch-leg-failure for every leg;
* canary-mode supervise starting the prepared engine under the same
  argv/environment/cwd as a real run, never git-adding/committing/pushing;
* frame extraction/redaction and remote provider_failed blocked_reason;
* placement wiring: an authentication-shaped canary failure durably parks
  only that (host, engine) pair for the current hosts.json identity, a
  sibling engine on the same host stays selectable, and a successful SSH
  probe does not unpark the pair;
* the build_profile grant-digest binding between a successful canary and
  the subsequent real launch (a mismatch is a hard failure);
* local (non-remote) execution is untouched by the canary gate.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

from agentos.oracle.transport import OracleTurn
from agentos.runner.remote import (
    CONTAINMENT_UNPROVEN,
    REMOTE_LEGS,
    CanaryResult,
    RemoteError,
    RemoteHost,
    SSHTransport,
    TransportFailure,
    extract_terminal_provider_frame,
    is_authentication_failure_frame,
    profile_binding_digest,
    redact_secret_material,
    remote_launch_profile,
    run_launch_canary,
    supervise,
)
from agentos.runner.adapter import PreparedRun
from agentos.service import MissionService

try:
    from support import copy_repository_fixture, git as _git
except ImportError:  # imported as tests.test_remote_canary by gate lanes
    from tests.support import copy_repository_fixture, git as _git
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def bind_native_hosts(case, service, repo, hosts, engines):
    """What a native dispatch needs: a passing planning-schema check per
    engine, the core's checkout of ``repo`` and each remote host's declared
    checkout bound to the test project."""
    from agentos.engine_health import record_planning_schema_event

    for engine in engines:
        record_planning_schema_event(case.graph, engine, passed=True)
    case.identities.bind_checkout(
        case.scope.workspace, service.registry.host, repo.as_posix(), case.project)
    for host in hosts:
        case.identities.bind_checkout(
            case.scope.workspace, case.identities.host(case.scope.workspace, host.name),
            host.repository_path, case.project)


HOST = RemoteHost("studio", "studio.local", "/srv/agent-os",
                  ("codex", "grok", "kimi"))
BASE_COMMIT = "a" * 40
ENGINES = ("codex", "grok", "kimi")


def _request(engine: str, run_id: str = "r1") -> dict:
    return {
        "run_id": run_id,
        "run_dir": f"/srv/agent-os/.agentos-remote/runs/{run_id}",
        "repository_path": "/srv/agent-os",
        "worktree_path": f"/srv/agent-os/.agentos-remote/worktrees/{run_id}",
        "branch": f"agentos/remote-{run_id}", "base_branch": "main",
        "base_commit": BASE_COMMIT, "origin": "git@example/repo.git",
        "engine": engine, "model": None, "network": False,
        "prompt": "do it", "writable_paths": ["agentos/"], "limits": {},
        "timeout_seconds": 30,
    }


# ---------------------------------------------------------------------------
# The structured, leg-attributed transport failure contract.
# ---------------------------------------------------------------------------

class TransportFailureContractTest(unittest.TestCase):
    def test_leg_must_be_a_known_launch_leg(self):
        for leg in REMOTE_LEGS:
            TransportFailure.refused(code="c", host="h", leg=leg)
        with self.assertRaises(ValueError):
            TransportFailure.refused(code="c", host="h", leg="bogus")

    def test_process_exit_carries_structured_evidence(self):
        failure = TransportFailure.process_exit(
            code="remote.ssh_failed", host="studio",
            leg="containment_establishment", engine="grok",
            argv=["/usr/bin/ssh", "--", "studio.local", "sh -lc true"],
            exit_code=255, stderr="permission denied")
        self.assertEqual(failure.leg, "containment_establishment")
        self.assertEqual(failure.engine, "grok")
        self.assertEqual(failure.exit_code, 255)
        self.assertEqual(failure.argv_shape,
                         ("/usr/bin/ssh", "--", "studio.local", "sh -lc true"))
        self.assertEqual(failure.stderr_tail, "permission denied")

    def test_overlong_argv_entries_are_abbreviated_to_a_shape(self):
        failure = TransportFailure.process_exit(
            code="c", host="h", leg="transfer",
            argv=["ssh", "x" * 500], exit_code=1, stderr="")
        self.assertEqual(len(failure.argv_shape), 2)
        self.assertTrue(failure.argv_shape[1].endswith("<500 chars>"))
        self.assertNotIn("x" * 200, failure.argv_shape[1])

    def test_secret_material_is_redacted_before_persistence(self):
        stderr = (
            "fatal: Authorization: Bearer sk-live123456789 failed; "
            "token=hunter2secret and password: opensesame99 rejected")
        failure = TransportFailure.process_exit(
            code="remote.ssh_failed", host="studio", leg="transfer",
            argv=["ssh", "studio.local", "echo sk-live123456789"],
            exit_code=255, stderr=stderr,
            detail="api_key=sk-live123456789")
        evidence = json.dumps(failure.to_evidence())
        for secret in ("sk-live123456789", "hunter2secret", "opensesame99"):
            self.assertNotIn(secret, evidence)
            self.assertNotIn(secret, str(RemoteError(failure)))
        self.assertIn("<redacted>", evidence)

    def test_remote_error_mirrors_the_failure_fields(self):
        failure = TransportFailure.refused(
            code="remote.poll_invalid", host="studio",
            leg="supervisor_boot", engine="kimi", detail="garbled")
        exc = RemoteError(failure)
        self.assertIs(exc.failure, failure)
        self.assertEqual(exc.code, "remote.poll_invalid")
        self.assertEqual(exc.leg, "supervisor_boot")
        self.assertEqual(exc.engine, "kimi")
        self.assertTrue(exc.infrastructure)
        self.assertIn("[supervisor_boot]", str(exc))


# ---------------------------------------------------------------------------
# Least-privilege launch grants shared by the canary and the real launch.
# ---------------------------------------------------------------------------

class RemoteLaunchGrantTest(unittest.TestCase):
    def test_profile_grants_only_engine_session_paths_and_run_tmpdir(self):
        grok_home = Path("~/.grok").expanduser().resolve().as_posix()
        kimi_home = Path("~/.kimi-code").expanduser().resolve().as_posix()
        for engine in ENGINES:
            with self.subTest(engine=engine):
                profile = remote_launch_profile(_request(engine))
                self.assertIn("/srv/agent-os/.agentos-remote/worktrees/r1",
                              profile)
                self.assertIn("/srv/agent-os/.agentos-remote/runs/r1",
                              profile)
                # A run-owned TMPDIR is part of every grant.
                self.assertIn("/srv/agent-os/.agentos-remote/runs/r1/tmp",
                              profile)
                if engine == "grok":
                    self.assertIn(grok_home, profile)
                    self.assertNotIn(kimi_home, profile)
                elif engine == "kimi":
                    self.assertIn(kimi_home, profile)
                    self.assertNotIn(grok_home, profile)
                else:  # codex carries no ambient session-path grant
                    self.assertNotIn(grok_home, profile)
                    self.assertNotIn(kimi_home, profile)

    def test_profile_grants_no_securityd_mach_lookup_or_keychain(self):
        for engine in (*ENGINES, "claude"):
            with self.subTest(engine=engine):
                profile = remote_launch_profile(_request(engine)).lower()
                self.assertNotIn("mach-lookup", profile)
                self.assertNotIn("securityd", profile)
                self.assertNotIn("keychains", profile)
                self.assertNotIn("(allow mach-", profile)

    def test_binding_digest_is_run_path_independent_but_grant_sensitive(self):
        first = remote_launch_profile(_request("grok", run_id="ra"))
        second = remote_launch_profile(_request("grok", run_id="rb"))
        self.assertNotEqual(first, second)  # run paths differ
        binding_a = profile_binding_digest(
            first, run_dir="/srv/agent-os/.agentos-remote/runs/ra",
            worktree_path="/srv/agent-os/.agentos-remote/worktrees/ra")
        binding_b = profile_binding_digest(
            second, run_dir="/srv/agent-os/.agentos-remote/runs/rb",
            worktree_path="/srv/agent-os/.agentos-remote/worktrees/rb")
        self.assertEqual(binding_a, binding_b)
        kimi_profile = remote_launch_profile(_request("kimi", run_id="ra"))
        binding_kimi = profile_binding_digest(
            kimi_profile, run_dir="/srv/agent-os/.agentos-remote/runs/ra",
            worktree_path="/srv/agent-os/.agentos-remote/worktrees/ra")
        self.assertNotEqual(binding_a, binding_kimi)


# ---------------------------------------------------------------------------
# The fake transport emulating the remote half of the canary protocol.
# ---------------------------------------------------------------------------

class FakeCanaryTransport:
    """Scripted ``RemoteTransport`` for canary tests.

    ``launch`` computes the profile binding exactly like
    ``SSHTransport.launch`` (through the same ``remote_launch_profile``
    derivation); ``poll``/``sync_artifacts`` deliver the scripted supervisor
    outcome; failures are scripted per (engine, leg). No subprocess.
    """

    def __init__(self, *, fail=(), stderr="", binding_overrides=None):
        self.fail = set(fail)
        self.stderr = stderr
        self.binding_overrides = dict(binding_overrides or {})
        self.calls: list[tuple] = []
        self.requests: dict[str, list[dict]] = {}
        self.reclaimed: list[tuple] = []

    @staticmethod
    def _run_id(run_dir: str) -> str:
        return PurePosixPath(run_dir).parent.name

    def _engine(self, run_dir: str) -> str:
        return self._run_id(run_dir).split("-")[1]

    def _fails(self, engine: str, leg: str) -> bool:
        return (engine, leg) in self.fail or ("*", leg) in self.fail

    def probe(self, host):
        self.calls.append(("probe", host.name))
        return {"reachable": True, "remote_epoch": 0,
                "git_version": "git 2.40"}

    def run(self, host, argv, *, timeout=30, leg="transfer"):
        self.calls.append(("run", host.name, leg))
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    def launch(self, host, request):
        engine = str(request["engine"])
        self.calls.append(("launch", engine, bool(request.get("canary"))))
        self.requests.setdefault(engine, []).append(request)
        for leg in ("transfer", "containment_establishment"):
            if self._fails(engine, leg):
                raise RemoteError(TransportFailure.process_exit(
                    code=("remote.ssh_failed" if leg == "transfer"
                          else CONTAINMENT_UNPROVEN),
                    host=host.name, leg=leg, engine=engine,
                    argv=["/usr/bin/ssh", "-o", "BatchMode=yes", "--",
                          host.destination, "sh -lc <command>"],
                    exit_code=255, stderr=self.stderr))
        profile = remote_launch_profile(request)
        binding = profile_binding_digest(
            profile, run_dir=request["run_dir"],
            worktree_path=request["worktree_path"])
        return {
            "supervisor_pid": 4321, "run_dir": request["run_dir"],
            "profile_binding": self.binding_overrides.get(engine, binding),
            "containment": {
                "mode": "remote", "host_identity": host.name,
                "profile_digest": "sha256:" + hashlib.sha256(
                    profile.encode("utf-8")).hexdigest(),
            },
        }

    def _outcome(self, engine: str, run_dir: str) -> dict:
        if self._fails(engine, "engine_initialization"):
            return {
                "status": "canary_failed",
                "run_id": self._run_id(run_dir), "engine": engine,
                "legs": ["supervisor_boot"],
                "failure": {
                    "leg": "engine_initialization",
                    "error": "FileNotFoundError",
                    "detail": f"engine executable missing: {self.stderr}",
                },
            }
        if self._fails(engine, "engine_execution"):
            frame = (self.stderr
                     or "Not logged in - Please run /login")
            return {
                "status": "canary_failed",
                "run_id": self._run_id(run_dir), "engine": engine,
                "legs": ["supervisor_boot", "engine_initialization"],
                "failure": {
                    "leg": "engine_execution",
                    "error": "remote.canary_auth_failed",
                    "detail": frame,
                },
                "provider_frame": frame,
            }
        return {
            "status": "canary_succeeded",
            "run_id": self._run_id(run_dir), "engine": engine,
            "legs": ["supervisor_boot", "engine_initialization",
                     "engine_execution"],
            "argv_shape": ["/fake/engine", "exec"],
            "environment_keys": ["HOME", "PATH",
                                 "PYTHONDONTWRITEBYTECODE", "TMPDIR"],
        }

    def poll(self, host, location):
        run_dir = location["run_dir"]
        engine = self._engine(run_dir)
        self.calls.append(("poll", engine))
        if self._fails(engine, "supervisor_boot"):
            return {"status": "lost"}
        return self._outcome(engine, run_dir)

    def sync_artifacts(self, host, remote_dir, local_dir, *, max_bytes=None):
        engine = self._engine(remote_dir)
        self.calls.append(("sync_artifacts", engine))
        if self._fails(engine, "artifact_handshake"):
            raise RemoteError(TransportFailure.process_exit(
                code="remote.artifact_sync_failed", host=host.name,
                leg="artifact_handshake", engine=engine,
                argv=["/usr/bin/rsync", "-a", "--",
                      f"{host.destination}:{remote_dir}/"],
                exit_code=23, stderr=self.stderr))
        local_dir.mkdir(parents=True, exist_ok=True)
        if (engine, "artifact_mismatch") not in self.fail:
            outcome = self._outcome(engine, remote_dir)
            (local_dir / "outcome").write_text(
                json.dumps(outcome), encoding="utf-8")
        return {"bytes": 16, "method": "fake"}

    def reclaim(self, host, worktree, run_dir):
        self.calls.append(("reclaim", run_dir))
        self.reclaimed.append((worktree, run_dir))
        return {"reclaimed": [worktree, run_dir]}

    def cancel(self, host, location):
        self.calls.append(("cancel", location["run_dir"]))
        return {"exit_code": 0}


# ---------------------------------------------------------------------------
# The disposable exact-path canary, per engine and per leg.
# ---------------------------------------------------------------------------

class RunLaunchCanaryTest(unittest.TestCase):
    def test_canary_exercises_every_leg_of_the_real_launch_path(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                transport = FakeCanaryTransport()
                result = run_launch_canary(
                    transport, HOST, engine, base_commit=BASE_COMMIT,
                    poll_interval=0)
                self.assertIsInstance(result, CanaryResult)
                self.assertEqual(result.host, HOST.name)
                self.assertEqual(result.engine, engine)
                self.assertEqual(result.legs, (
                    "transfer", "containment_establishment",
                    "supervisor_boot", "engine_initialization",
                    "engine_execution", "artifact_handshake"))
                # Disposable: remote scratch is reclaimed after the run.
                self.assertEqual(len(transport.reclaimed), 1)
                # The launch used the canary-marked exact request shape.
                request = transport.requests[engine][0]
                self.assertTrue(request["canary"])
                self.assertEqual(request["engine"], engine)
                # The recorded binding is the one the real launch derives.
                profile = remote_launch_profile(request)
                self.assertEqual(result.profile_binding,
                                 profile_binding_digest(
                                     profile, run_dir=request["run_dir"],
                                     worktree_path=request["worktree_path"]))

    def test_probe_succeeds_then_each_launch_leg_failure_is_attributed(self):
        expected = {
            "transfer": "remote.ssh_failed",
            "containment_establishment": CONTAINMENT_UNPROVEN,
            "supervisor_boot": "remote.canary_supervisor_lost",
            "engine_initialization": "FileNotFoundError",
            "engine_execution": "remote.canary_auth_failed",
            "artifact_handshake": "remote.artifact_sync_failed",
        }
        for engine in ENGINES:
            for leg, code in expected.items():
                with self.subTest(engine=engine, leg=leg):
                    transport = FakeCanaryTransport(
                        fail={(engine, leg)},
                        stderr="ssh error token=sk-secret999999999")
                    # The probe itself succeeds; a LATER leg fails.
                    transport.probe(HOST)
                    with self.assertRaises(RemoteError) as ctx:
                        run_launch_canary(
                            transport, HOST, engine,
                            base_commit=BASE_COMMIT, poll_interval=0)
                    exc = ctx.exception
                    self.assertEqual(exc.host, HOST.name)
                    self.assertEqual(exc.engine, engine)
                    self.assertEqual(exc.leg, leg)
                    self.assertEqual(exc.code, code)
                    evidence = json.dumps(exc.failure.to_evidence())
                    self.assertNotIn("sk-secret999999999", evidence)
                    if leg in ("transfer", "containment_establishment",
                               "artifact_handshake"):
                        self.assertEqual(exc.exit_code,
                                         255 if leg != "artifact_handshake"
                                         else 23)
                        self.assertTrue(exc.argv_shape)
                        self.assertIn("<redacted>", exc.stderr_tail)

    def test_outcome_never_arriving_is_a_supervisor_boot_failure(self):
        transport = FakeCanaryTransport()
        transport.poll = lambda host, location: {"status": "running"}
        with self.assertRaises(RemoteError) as ctx:
            run_launch_canary(transport, HOST, "codex",
                              base_commit=BASE_COMMIT, poll_attempts=3,
                              poll_interval=0)
        self.assertEqual(ctx.exception.leg, "supervisor_boot")
        self.assertEqual(ctx.exception.code, "remote.canary_outcome_absent")
        self.assertEqual(sum(call[0] == "cancel" for call in transport.calls), 1)
        self.assertEqual(transport.reclaimed, [], "an unconfirmed supervisor still needs its files")

    def test_slow_canary_is_cancelled_and_observed_before_reclaim(self):
        transport = FakeCanaryTransport()
        def poll(host, location):
            cancelled = any(call[0] == "cancel" for call in transport.calls)
            transport.calls.append(("terminal" if cancelled else "running", location["run_dir"]))
            return {"status": "canary_failed" if cancelled else "running",
                    "run_id": transport._run_id(location["run_dir"])}
        transport.poll = poll
        with self.assertRaisesRegex(RemoteError, "remote.canary_outcome_absent"):
            run_launch_canary(transport, HOST, "codex", base_commit=BASE_COMMIT,
                              poll_attempts=1, poll_interval=0)
        self.assertEqual([call[0] for call in transport.calls[-3:]], ["cancel", "terminal", "reclaim"])

    def test_cancel_refusal_keeps_canary_scratch_and_original_failure(self):
        transport = FakeCanaryTransport()
        transport.poll = lambda host, location: {"status": "running"}
        with mock.patch.object(transport, "cancel", side_effect=OSError("unreachable")), \
                self.assertRaisesRegex(RemoteError, "remote.canary_outcome_absent"):
            run_launch_canary(transport, HOST, "codex", base_commit=BASE_COMMIT,
                              poll_attempts=1, poll_interval=0)
        self.assertEqual(transport.reclaimed, [])

    def test_another_canarys_terminal_does_not_authorize_cleanup(self):
        transport = FakeCanaryTransport()
        transport.poll = lambda host, location: {"status": "canary_failed", "run_id": "another-canary"}
        with self.assertRaises(RemoteError):
            run_launch_canary(transport, HOST, "codex", base_commit=BASE_COMMIT,
                              poll_attempts=1, poll_interval=0)
        self.assertEqual(transport.reclaimed, [])

    def test_synced_outcome_mismatch_is_an_artifact_handshake_failure(self):
        transport = FakeCanaryTransport(fail={("grok", "artifact_mismatch")})
        with self.assertRaises(RemoteError) as ctx:
            run_launch_canary(transport, HOST, "grok",
                              base_commit=BASE_COMMIT, poll_interval=0)
        self.assertEqual(ctx.exception.leg, "artifact_handshake")
        self.assertEqual(ctx.exception.code, "remote.canary_artifact_mismatch")

    def test_launch_binding_divergence_is_a_hard_failure(self):
        transport = FakeCanaryTransport(
            binding_overrides={"kimi": "0" * 64})
        with self.assertRaises(RemoteError) as ctx:
            run_launch_canary(transport, HOST, "kimi",
                              base_commit=BASE_COMMIT, poll_interval=0)
        self.assertEqual(ctx.exception.code,
                         "remote.profile_binding_mismatch")
        self.assertEqual(ctx.exception.leg, "containment_establishment")

    def test_unsupported_engine_fails_before_any_transport_call(self):
        transport = FakeCanaryTransport()
        with self.assertRaises(RemoteError) as ctx:
            run_launch_canary(transport, HOST, "notanengine",
                              base_commit=BASE_COMMIT, poll_interval=0)
        self.assertEqual(ctx.exception.leg, "engine_initialization")
        self.assertEqual(transport.calls, [])


# ---------------------------------------------------------------------------
# supervise()'s canary mode: same engine launch path as a real run;
# never git-add, commit, or push. Tests patch remote.py's launch helper
# so this module never imports agentos.runner.process.
# ---------------------------------------------------------------------------

_AUTH_STDOUT = (
    '{"type":"system","subtype":"init"}\n'
    '{"type":"result","is_error":true,'
    '"result":"Not logged in - Please run /login"}\n'
)
_AUTH_STDOUT_WITH_SECRET = (
    '{"type":"result","is_error":true,'
    '"result":"Not logged in - Please run /login token=sk-live123456789"}\n'
)


class SuperviseCanaryModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.launch_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_launch(self, *, outcome, stdout="", stderr=""):
        def launcher(request, engine_dir, worktree, prepared, environment):
            self.launch_calls.append({
                "request": request, "engine_dir": engine_dir,
                "worktree": worktree, "argv": tuple(prepared.argv),
                "environment": dict(environment),
                "cwd": worktree,
            })
            engine_dir.mkdir(parents=True, exist_ok=True)
            (engine_dir / "stdout").write_text(stdout, encoding="utf-8")
            (engine_dir / "stderr").write_text(stderr, encoding="utf-8")
            handle = mock.Mock()
            handle.outcome.return_value = outcome
            return handle
        return launcher

    def _run_canary(self, engine: str, adapter, *, launch=None):
        run_dir = self.root / engine / "run"
        worktree = self.root / engine / "worktree"
        request = _request(engine)
        request.update({
            "run_dir": run_dir.as_posix(),
            "repository_path": self.root.as_posix(),
            "worktree_path": worktree.as_posix(),
            "canary": True,
        })
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        adapter_class = {
            "codex": "agentos.runner.codex.CodexAdapter",
            "grok": "agentos.runner.grok.GrokAdapter",
            "kimi": "agentos.runner.kimi.KimiAdapter",
        }[engine]
        if launch is None:
            launch = self._fake_launch(
                outcome={"status": "succeeded", "provider_exit_code": 0})
        with mock.patch(adapter_class, return_value=adapter), \
                mock.patch("agentos.runner.remote._launch_prepared_engine",
                           side_effect=launch):
            self.assertEqual(supervise(request_path), 0)
        outcome = json.loads((run_dir / "outcome").read_text())
        return outcome, run_dir, worktree

    @staticmethod
    def _adapter():
        adapter = mock.Mock()
        adapter.prepare_run.return_value = PreparedRun(
            ("/fake/engine", "--output-format", "json"),
            {"PATH": "/usr/bin:/bin", "HOME": "/home/engine"}, "devnull")
        return adapter

    def test_canary_supervise_starts_prepared_engine_without_git(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                self.launch_calls.clear()
                adapter = self._adapter()
                outcome, run_dir, worktree = self._run_canary(
                    engine, adapter)
                self.assertEqual(outcome["status"], "canary_succeeded")
                self.assertEqual(outcome["engine"], engine)
                self.assertEqual(outcome["legs"], [
                    "supervisor_boot", "engine_initialization",
                    "engine_execution"])
                self.assertEqual(outcome["argv_shape"],
                                 ["/fake/engine", "--output-format",
                                  "json"])
                self.assertEqual(len(self.launch_calls), 1)
                launched = self.launch_calls[0]
                self.assertEqual(launched["argv"],
                                 ("/fake/engine", "--output-format", "json"))
                self.assertEqual(launched["cwd"], worktree)
                self.assertEqual(launched["environment"]["TMPDIR"],
                                 (run_dir / "tmp").as_posix())
                self.assertEqual(
                    launched["environment"]["PYTHONDONTWRITEBYTECODE"], "1")
                # Canary never git-adds, commits, or pushes.
                self.assertNotIn("handoff", outcome)
                self.assertFalse((worktree / ".git").exists())
                self.assertIn("TMPDIR", outcome["environment_keys"])
                self.assertTrue((run_dir / "tmp").is_dir())

    def test_codex_canary_uses_the_isolated_execution_home(self):
        adapter = self._adapter()
        adapter.prepare_run.return_value = PreparedRun(
            ("/fake/engine",),
            {"PATH": "/usr/bin:/bin", "CODEX_HOME": "session-home"})
        outcome, run_dir, _ = self._run_canary("codex", adapter)
        context = adapter.prepare_run.call_args.args[0]
        self.assertEqual(
            context.codex_session_home, run_dir / "engine" / "codex-home")
        self.assertEqual(outcome["status"], "canary_succeeded")
        self.assertIn("CODEX_HOME", outcome["environment_keys"])

    def test_engine_init_failure_is_structured_and_redacted(self):
        adapter = self._adapter()
        adapter.prepare_run.side_effect = FileNotFoundError(
            "engine missing; auth header sk-canary000000000")
        outcome, run_dir, _ = self._run_canary("grok", adapter)
        self.assertEqual(outcome["status"], "canary_failed")
        self.assertEqual(outcome["legs"], ["supervisor_boot"])
        failure = outcome["failure"]
        self.assertEqual(failure["leg"], "engine_initialization")
        self.assertEqual(failure["error"], "FileNotFoundError")
        self.assertNotIn("sk-canary000000000", json.dumps(outcome))
        self.assertEqual(self.launch_calls, [])

    def test_auth_failure_is_engine_execution_with_provider_frame(self):
        adapter = self._adapter()
        launch = self._fake_launch(
            outcome={"status": "provider_failed", "provider_exit_code": 1},
            stdout=_AUTH_STDOUT, stderr="")
        outcome, run_dir, _ = self._run_canary("grok", adapter, launch=launch)
        self.assertEqual(outcome["status"], "canary_failed")
        self.assertEqual(outcome["failure"]["leg"], "engine_execution")
        self.assertEqual(outcome["failure"]["error"],
                         "remote.canary_auth_failed")
        self.assertIn("Not logged in", outcome["provider_frame"])
        self.assertIn("Please run /login", outcome["provider_frame"])
        self.assertNotIn("handoff", outcome)
        # Empty stderr does not hide the stdout JSONL frame.
        self.assertEqual((run_dir / "engine" / "stderr").read_text(), "")

    def test_auth_failure_redacts_secret_material_in_the_frame(self):
        adapter = self._adapter()
        launch = self._fake_launch(
            outcome={"status": "provider_failed", "provider_exit_code": 1},
            stdout=_AUTH_STDOUT_WITH_SECRET, stderr="")
        outcome, _, _ = self._run_canary("kimi", adapter, launch=launch)
        dumped = json.dumps(outcome)
        self.assertNotIn("sk-live123456789", dumped)
        self.assertIn("<redacted>", outcome["provider_frame"])
        self.assertIn("Not logged in", outcome["provider_frame"])


# ---------------------------------------------------------------------------
# Terminal provider-frame extraction, redaction, and blocked_reason.
# ---------------------------------------------------------------------------

class ProviderFrameTest(unittest.TestCase):
    def test_extracts_claude_jsonl_result_even_when_stderr_empty(self):
        frame = extract_terminal_provider_frame(_AUTH_STDOUT, "")
        self.assertEqual(frame, "Not logged in - Please run /login")
        self.assertTrue(is_authentication_failure_frame(frame))

    def test_redacts_secret_material_from_the_frame(self):
        frame = extract_terminal_provider_frame(_AUTH_STDOUT_WITH_SECRET, "")
        self.assertNotIn("sk-live123456789", frame)
        self.assertIn("<redacted>", frame)
        self.assertIn("Not logged in", frame)

    def test_falls_back_to_synced_stdio_for_blocked_reason(self):
        with tempfile.TemporaryDirectory() as raw:
            local_dir = Path(raw)
            (local_dir / "engine").mkdir()
            (local_dir / "engine" / "stdout").write_text(
                _AUTH_STDOUT, encoding="utf-8")
            (local_dir / "engine" / "stderr").write_text("", encoding="utf-8")
            reason = MissionService._remote_provider_failed_reason(
                "studio", {"status": "provider_failed"}, local_dir)
        self.assertIn("run.provider_failed on studio", reason)
        self.assertIn("Not logged in", reason)
        self.assertIn("Please run /login", reason)

    def test_outcome_provider_frame_wins_over_synced_stdio(self):
        with tempfile.TemporaryDirectory() as raw:
            local_dir = Path(raw)
            (local_dir / "engine").mkdir()
            (local_dir / "engine" / "stdout").write_text(
                "stale leftover\n", encoding="utf-8")
            reason = MissionService._remote_provider_failed_reason(
                "studio", {
                    "status": "provider_failed",
                    "provider_frame": "Not logged in - Please run /login",
                }, local_dir)
        self.assertIn("Not logged in - Please run /login", reason)
        self.assertNotIn("stale leftover", reason)

    def test_blocked_reason_redacts_secrets(self):
        reason = MissionService._remote_provider_failed_reason(
            "studio", {
                "status": "provider_failed",
                "provider_frame": (
                    "Not logged in token=sk-live123456789"),
            }, None)
        self.assertNotIn("sk-live123456789", reason)
        self.assertIn("<redacted>", reason)

    def test_ssh_permission_denied_is_not_an_auth_frame(self):
        self.assertFalse(is_authentication_failure_frame(
            "ssh error: permission denied"))

    def test_local_reason_reads_run_dir_stdio(self):
        with tempfile.TemporaryDirectory() as raw:
            run_dir = Path(raw)
            (run_dir / "stdout").write_text("", encoding="utf-8")
            (run_dir / "stderr").write_text(
                "error: failed to run prompt: provider.api_error: 403 "
                "You've reached your usage limit for this billing cycle.\n",
                encoding="utf-8")
            reason = MissionService._local_provider_failed_reason(
                {"status": "provider_failed"}, run_dir)
        self.assertTrue(reason.startswith("run.provider_failed: "))
        self.assertIn("usage limit", reason)

    def test_local_reason_without_stdio_stays_bare(self):
        with tempfile.TemporaryDirectory() as raw:
            reason = MissionService._local_provider_failed_reason(
                {"status": "provider_failed"}, Path(raw))
        self.assertEqual(reason, "run.provider_failed")

    def test_local_reason_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as raw:
            run_dir = Path(raw)
            (run_dir / "stderr").write_text(
                "auth failed token=sk-live123456789\n", encoding="utf-8")
            reason = MissionService._local_provider_failed_reason(
                {"status": "provider_failed"}, run_dir)
        self.assertNotIn("sk-live123456789", reason)
        self.assertIn("<redacted>", reason)


# ---------------------------------------------------------------------------
# SSHTransport leg attribution with an argv-only scripted runner.
# ---------------------------------------------------------------------------

def _fake_runner(responses):
    class _Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = \
                returncode, stdout, stderr

    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(list(argv))
        index = len(calls) - 1
        if index >= len(responses):
            raise AssertionError(f"unexpected transport call: {argv}")
        returncode, stdout, stderr = responses[index]
        return _Result(returncode, stdout, stderr)

    runner.calls = calls
    return runner


class SSHTransportLegAttributionTest(unittest.TestCase):
    def _containment_ok_responses(self, request):
        profile = remote_launch_profile(request)
        digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()
        return [
            (0, "studio-host\n/usr/bin/sandbox-exec\n", ""),
            (0, digest + "\n", ""),
            (0, "1\n", ""),
        ]

    def test_ssh_failure_names_transfer_leg_engine_and_redacted_tail(self):
        request = _request("grok")
        responses = self._containment_ok_responses(request)
        responses.append(
            (255, "", "fatal: password=sk-transport0000000 denied"))
        transport = SSHTransport(runner=_fake_runner(responses))
        with self.assertRaises(RemoteError) as ctx:
            transport.launch(HOST, request)
        exc = ctx.exception
        self.assertEqual(exc.code, "remote.launch_failed")
        self.assertEqual(exc.leg, "transfer")
        self.assertEqual(exc.engine, "grok")
        self.assertEqual(exc.host, HOST.name)
        self.assertEqual(exc.exit_code, 255)
        self.assertTrue(exc.argv_shape)
        self.assertIn("studio.local", exc.argv_shape)
        self.assertNotIn("sk-transport0000000", exc.stderr_tail)
        self.assertIn("<redacted>", exc.stderr_tail)

    def test_containment_probe_failure_names_containment_leg_and_engine(self):
        request = _request("kimi")
        runner = _fake_runner([(255, "", "permission denied")])
        transport = SSHTransport(runner=runner)
        with self.assertRaises(RemoteError) as ctx:
            transport.launch(HOST, request)
        exc = ctx.exception
        self.assertEqual(exc.code, CONTAINMENT_UNPROVEN)
        self.assertEqual(exc.leg, "containment_establishment")
        self.assertEqual(exc.engine, "kimi")
        self.assertIn("sandbox_profile_unsupported", exc.detail)

    def test_sync_failure_names_artifact_handshake_leg(self):
        runner = _fake_runner([
            (0, "1\t/srv/agent-os/.agentos-remote/runs/r1\n", ""),
            (23, "", "rsync error"),
        ])
        transport = SSHTransport(runner=runner)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RemoteError) as ctx:
                transport.sync_artifacts(
                    HOST, "/srv/agent-os/.agentos-remote/runs/r1",
                    Path(tmp) / "local")
        exc = ctx.exception
        self.assertEqual(exc.code, "remote.artifact_sync_failed")
        self.assertEqual(exc.leg, "artifact_handshake")
        self.assertEqual(exc.exit_code, 23)
        self.assertTrue(any("rsync" in arg for arg in exc.argv_shape))


# ---------------------------------------------------------------------------
# Placement wiring: canary gate, per-(host, engine) parking, digest binding.
# ---------------------------------------------------------------------------

class StubOracle:
    def __init__(self, engine_id, turns):
        self.engine_id = engine_id
        self.turns = list(turns)

    def run_turn(self, *, prompt, workdir, thread_id=None, schema=None,
                 model=None, timeout_seconds=900, reasoning_effort=None,
                 stream_path=None):
        message = self.turns.pop(0)
        return OracleTurn(engine_id=self.engine_id, thread_id="thread-1",
                          message=json.dumps(message), tokens=10,
                          raw_stdout="")


def _proposal(engine: str):
    return {
        "kind": "proposal", "text": "I recommend adding the greeting file.",
        "mission": {
            "goal": "add greeting file",
            "outcome": "src/out.txt exists and contains hello",
            "why": "test", "included_scope": ["create src/out.txt"],
            "excluded_scope": ["anything else"], "writable_paths": ["src"],
            "verification_commands": [["/usr/bin/grep", "-q", "hello",
                                       "src/out.txt"]],
            "network": False, "engine": engine,
            "limits": {"timeout_seconds": 120, "max_files": 4,
                       "max_diff_lines": 200},
            "delivery": {"title": "Add greeting"},
            "success_criteria": ["grep finds hello in src/out.txt"],
            "risks": [],
        },
    }


class PlacementCanaryGateTest(NativeGraphCase):
    """Service-level wiring against a real MissionService and graph."""

    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.origin = root / "origin.git"
        _git(root, "init", "--bare", "-b", "main", self.origin.as_posix())
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)
        _git(self.repo, "remote", "add", "origin", self.origin.as_posix())
        _git(self.repo, "push", "origin", "main")
        self.remote_clone = root / "remote-clone"
        _git(root, "clone", self.origin.as_posix(),
             self.remote_clone.as_posix())
        self.state_root = self.root / "state"
        self.transport = FakeCanaryTransport()
        self.host = RemoteHost(
            "studio", "studio.local", self.remote_clone.as_posix(),
            ENGINES, tuple((engine, 2) for engine in ENGINES),
            "darwin", "arm64", "15.6",
            ("git", "simulator", "xcode"))
        self.state_root.mkdir(parents=True)
        (self.state_root / "hosts.json").write_text(
            json.dumps({"hosts": [self.host.to_dict()]}), encoding="utf-8")
        self.service = self.make_service(
            oracle_transports={
                engine: StubOracle(engine, [_proposal(engine)
                                            for _ in range(3)])
                for engine in ENGINES
            } | {"reviewer": StubOracle("reviewer", [
                {"approve": True, "blockers": [], "notes": "n/a"}
                for _ in range(9)])},
            engines={engine: object() for engine in ENGINES},
            remote_transport=self.transport,
        )
        bind_native_hosts(self, self.service, self.repo, [self.host], ENGINES)
        # Routing eligibility (engine health/inventory) is orthogonal to
        # the placement canary gate under test; pin it open so new_idea
        # accepts the provisioned engine ids regardless of local CLI state.
        self.service._planning_execution_engines = (
            lambda explicit=None: {explicit} if explicit else set(ENGINES))

    def _mission(self, engine: str):
        view = self.service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine=engine, execution_engine=engine)
        mission_id = view["mission_id"]
        self.service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        payload = dict(self.graph.require(mission_id).payload)
        return mission_id, payload

    def test_canary_failure_parks_only_that_host_engine_pair(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                sibling = next(e for e in ENGINES if e != engine)
                # Fresh placement state per engine: each subtest proves its
                # own park, so prior subtests' parking/binding records are
                # cleared rather than rebuilt around.
                self.service._remote_parking.clear()
                self.service._remote_canary_bindings.clear()
                self.transport.fail = {(engine,
                                        "containment_establishment")}
                self.transport.calls.clear()
                mission_id, payload = self._mission(engine)
                with mock.patch.object(self.service, "_event",
                                       wraps=self.service._event) as events:
                    chosen = self.service._select_remote_with_canary(
                        mission_id, engine, payload, {"local": 1})
                # The pair is parked; placement falls back (no other remote
                # candidate beats local here, so local wins).
                self.assertIsNone(chosen)
                self.assertIn(("studio", engine),
                              self.service._remote_parking)
                self.assertNotIn(("studio", sibling),
                                 self.service._remote_parking)
                # Durable, redacted, leg-attributed evidence was recorded.
                recorded = [c.args for c in events.call_args_list
                            if c.args[1] == "remote.canary_failed"]
                self.assertEqual(len(recorded), 1)
                _, _, evidence = recorded[0]
                self.assertEqual(evidence["host"], "studio")
                self.assertEqual(evidence["engine"], engine)
                self.assertEqual(evidence["leg"],
                                 "containment_establishment")
                self.assertEqual(evidence["exit_code"], 255)
                self.assertTrue(evidence["argv_shape"])
                # The sibling engine on the same host remains selectable.
                chosen = self.service._select_remote_with_canary(
                    mission_id, sibling, payload, {"local": 1})
                self.assertEqual(chosen, self.host)
                _, identity = self.service._load_remote_offerings()
                self.assertIn(("studio", sibling, identity),
                              self.service._remote_canary_bindings)

    def test_successful_canary_binds_the_digest_the_real_launch_uses(self):
        mission_id, payload = self._mission("kimi")
        chosen = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {"local": 1})
        self.assertEqual(chosen, self.host)
        _, identity = self.service._load_remote_offerings()
        binding = self.service._remote_canary_bindings[
            ("studio", "kimi", identity)]
        # The binding equals what a real launch derives through the same
        # shared profile derivation for a DIFFERENT run id (run-path
        # normalization is what makes canary and real launch comparable).
        real_request = _request("kimi", run_id="real1")
        expected = profile_binding_digest(
            remote_launch_profile(real_request),
            run_dir=real_request["run_dir"],
            worktree_path=real_request["worktree_path"])
        self.assertEqual(binding, expected)
        # The real launch for the pair proceeds under the bound digest.
        row = self.service._mission_row(mission_id)
        cursor = self.service._cursor_for(mission_id, row)
        run = self.service._launch_remote_engine(
            mission_id=mission_id, payload=payload, host=self.host,
            branch="agentos/real-launch", prompt="do it", cursor=cursor)
        self.assertEqual(self.service.show(mission_id)["state"], "RUNNING")
        self.assertEqual(
            run.payload["remote_location"]["profile_binding"], binding)

    def test_new_router_default_omits_unsupported_effort_from_remote_request(self):
        for engine in ('grok', 'kimi'):
            with self.subTest(engine=engine):
                mission_id, payload = self._mission(engine)
                self.assertIsNone(payload['execution_effort'])
                self.assertEqual(payload['routing_decision']['evidence']['execution_effort_default']['engine'], engine)
                row = self.service._mission_row(mission_id)
                run = self.service._launch_remote_engine(mission_id=mission_id, payload=payload, host=self.host,
                    branch='agentos/effort-' + engine, prompt='fixture', cursor=self.service._cursor_for(mission_id, row))
                request = self.transport.requests[engine][-1]
                self.assertEqual(request['engine'], engine)
                self.assertNotIn('execution_effort', request)
                self.assertNotIn('remote_execution_effort', run.payload)

    def test_successful_canary_binding_is_reused_until_registry_changes(self):
        mission_id, payload = self._mission("kimi")
        chosen = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {"local": 1})
        self.assertEqual(chosen, self.host)
        canary_launches = [
            call for call in self.transport.calls
            if call == ("launch", "kimi", True)]

        chosen_again = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {"local": 1})

        self.assertEqual(chosen_again, self.host)
        self.assertEqual([
            call for call in self.transport.calls
            if call == ("launch", "kimi", True)], canary_launches)

        replacement = RemoteHost(
            "studio", "studio.local", self.remote_clone.as_posix(),
            ENGINES, tuple((engine, 3) for engine in ENGINES))
        (self.state_root / "hosts.json").write_text(json.dumps({
            "hosts": [replacement.to_dict()],
        }), encoding="utf-8")
        chosen_after_change = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {"local": 1})

        self.assertEqual(chosen_after_change, replacement)
        self.assertEqual(len([
            call for call in self.transport.calls
            if call == ("launch", "kimi", True)]), 2)

    def test_digest_mismatch_between_canary_and_real_launch_fails_hard(self):
        mission_id, payload = self._mission("grok")
        chosen = self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        self.assertEqual(chosen, self.host)
        # A tampered/divergent digest is a hard failure, never a silent
        # pass.
        _, identity = self.service._load_remote_offerings()
        self.service._remote_canary_bindings[
            ("studio", "grok", identity)] = "0" * 64
        row = self.service._mission_row(mission_id)
        cursor = self.service._cursor_for(mission_id, row)
        with self.assertRaises(RemoteError) as ctx:
            self.service._launch_remote_engine(
                mission_id=mission_id, payload=payload, host=self.host,
                branch="agentos/real-launch", prompt="do it", cursor=cursor)
        self.assertEqual(ctx.exception.code,
                         "remote.profile_binding_mismatch")
        self.assertEqual(ctx.exception.engine, "grok")

    def test_local_only_placement_never_runs_a_canary(self):
        (self.state_root / "hosts.json").write_text(
            json.dumps({"hosts": []}), encoding="utf-8")
        mission_id, payload = self._mission("codex")
        chosen = self.service._select_remote_with_canary(
            mission_id, "codex", payload, {})
        self.assertIsNone(chosen)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.service._remote_canary_bindings, {})

    def test_incompatible_darwin_registry_never_runs_a_canary(self):
        mission_id, payload = self._mission("codex")
        payload["platform_requirement"] = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": "16.0", "capabilities": ["xcode"],
        }
        self.transport.calls.clear()

        chosen = self.service._select_remote_with_canary(
            mission_id, "codex", payload, {})

        self.assertIsNone(chosen)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.service._remote_canary_bindings, {})

    def test_platform_fact_change_invalidates_binding_and_eligibility(self):
        mission_id, payload = self._mission("kimi")
        payload["platform_requirement"] = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": "15.0",
            "capabilities": ["simulator", "xcode"],
        }
        chosen = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {})
        self.assertEqual(chosen, self.host)
        _, old_identity = self.service._load_remote_offerings()
        launch_count = len([
            call for call in self.transport.calls if call[0] == "launch"])

        older = RemoteHost(
            "studio", "studio.local", self.remote_clone.as_posix(),
            ENGINES, tuple((engine, 2) for engine in ENGINES),
            "darwin", "arm64", "14.7",
            ("git", "simulator", "xcode"))
        (self.state_root / "hosts.json").write_text(json.dumps({
            "hosts": [older.to_dict()],
        }), encoding="utf-8")
        chosen_after_change = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {})
        _, new_identity = self.service._load_remote_offerings()

        self.assertIsNone(chosen_after_change)
        self.assertNotEqual(old_identity, new_identity)
        self.assertEqual(len([
            call for call in self.transport.calls if call[0] == "launch"]),
            launch_count)
        self.assertFalse(any(
            key[2] == new_identity
            for key in self.service._remote_canary_bindings))

    def test_auth_canary_failure_durable_parks_only_that_pair(self):
        self.transport.fail = {("grok", "engine_execution")}
        self.transport.stderr = "Not logged in - Please run /login"
        mission_id, payload = self._mission("grok")
        chosen = self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        self.assertIsNone(chosen)
        _, identity = self.service._load_remote_offerings()
        self.assertTrue(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "kimi", identity))
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "codex", identity))
        # A later placement does not dispatch a real mission to the dead pair.
        launches_after_park = [
            call for call in self.transport.calls if call[0] == "launch"]
        chosen_again = self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        self.assertIsNone(chosen_again)
        self.assertEqual(
            [call for call in self.transport.calls if call[0] == "launch"],
            launches_after_park)
        # Sibling engines on the same host remain selectable.
        chosen_sibling = self.service._select_remote_with_canary(
            mission_id, "kimi", payload, {"local": 1})
        self.assertEqual(chosen_sibling, self.host)
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "kimi", identity))

    def test_capacity_canary_refusal_parks_only_until_the_next_probe(self):
        """A full volume or a busy host is capacity, not a dead pair: it
        never counts toward the durable park, however often it repeats."""
        mission_id, _payload = self._mission("grok")
        _, identity = self.service._load_remote_offerings()
        no_room = RemoteError(TransportFailure.refused(
            code="fly_exec.volume_below_floor", host="studio", leg="transfer",
            engine="grok", detail="1 bytes free under /data; floor 1073741824"))
        for _ in range(3):
            self.service._park_remote_canary_failure(
                mission_id, ("studio", "grok"), no_room, identity)
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        self.assertEqual(self.service._remote_parking[("studio", "grok")],
                         "fly_exec.volume_below_floor")
        self.service._release_transient_remote_park("studio", "grok", identity)
        self.assertNotIn(("studio", "grok"), self.service._remote_parking)

    def test_requalify_route_releases_one_durable_park(self):
        from types import SimpleNamespace
        from agentos import server
        from agentos.service import ServiceError
        mission_id, _payload = self._mission("grok")
        _, identity = self.service._load_remote_offerings()
        auth = RemoteError(TransportFailure.refused(
            code="remote.canary_auth_failed", host="studio",
            leg="engine_execution", engine="grok",
            provider_frame="Not logged in - Please run /login"))
        self.service._park_remote_canary_failure(
            mission_id, ("studio", "grok"), auth, identity)
        self.assertTrue(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        pattern = next(pattern for _method, pattern, handler, _auth in server._POST_ROUTES
                       if handler is server._post_agent_host_requalify)
        match = pattern.fullmatch("/api/agent/v1/hosts/studio/engines/grok/requalify")
        request = SimpleNamespace(_post_ctx=SimpleNamespace(body={}, actor="agent", result=None))
        server._post_agent_host_requalify(request, self.service, None, match)
        self.assertEqual(request._post_ctx.result, {
            "host": "studio", "engine": "grok", "registry_identity": identity,
            "released": True})
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        self.assertNotIn(("studio", "grok"), self.service._remote_parking)
        with self.assertRaises(ServiceError) as caught:
            self.service.requalify_remote_pool("studio", "nope")
        self.assertEqual(caught.exception.code, "remote.engine_unknown")

    def test_auth_canary_failure_cannot_park_replacement_registry(self):
        mission_id, payload = self._mission("grok")
        _, old_identity = self.service._load_remote_offerings()
        replacement = RemoteHost(
            "studio", "studio.local", self.remote_clone.as_posix(),
            ENGINES, tuple((engine, 3) for engine in ENGINES))

        def fail_after_registry_change(*_args):
            (self.state_root / "hosts.json").write_text(json.dumps({
                "hosts": [replacement.to_dict()],
            }), encoding="utf-8")
            raise RemoteError(TransportFailure.refused(
                code="remote.canary_auth_failed", host="studio",
                leg="engine_execution", engine="grok",
                provider_frame="Not logged in - Please run /login"))

        with mock.patch.object(
                self.service, "_remote_launch_canary",
                side_effect=fail_after_registry_change):
            chosen = self.service._select_remote_with_canary(
                mission_id, "grok", payload, {"local": 1})

        self.assertIsNone(chosen)
        _, new_identity = self.service._load_remote_offerings()
        self.assertNotEqual(old_identity, new_identity)
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "grok", new_identity))
        self.assertNotIn(("studio", "grok"), self.service._remote_parking)

    def test_successful_ssh_probe_does_not_unpark_auth_canary(self):
        self.transport.fail = {("grok", "engine_execution")}
        self.transport.stderr = "Not logged in - Please run /login"
        mission_id, payload = self._mission("grok")
        self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        _, identity = self.service._load_remote_offerings()
        self.assertTrue(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        # Host SSH still answers; that must not revive the dead engine pair.
        self.transport.probe(self.host)
        self.service._release_transient_remote_park(
            "studio", "grok", identity)
        self.assertTrue(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        self.assertIn(("studio", "grok"), self.service._remote_parking)
        chosen = self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        self.assertIsNone(chosen)

    def test_hosts_json_identity_change_clears_the_auth_park(self):
        self.transport.fail = {("grok", "engine_execution")}
        self.transport.stderr = "Not logged in - Please run /login"
        mission_id, payload = self._mission("grok")
        self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        _, identity = self.service._load_remote_offerings()
        self.assertTrue(self.service._remote_pool_is_parked(
            "studio", "grok", identity))
        # A hosts.json identity change (capacity here) is the unpark door,
        # not a hand-edit of an engine allowlist as an auth-failure control.
        (self.state_root / "hosts.json").write_text(json.dumps({
            "hosts": [RemoteHost(
                "studio", "studio.local", self.remote_clone.as_posix(),
                ENGINES, tuple((engine, 3) for engine in ENGINES),
            ).to_dict()],
        }), encoding="utf-8")
        self.transport.fail = set()
        chosen = self.service._select_remote_with_canary(
            mission_id, "grok", payload, {"local": 1})
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.name, "studio")
        _, new_identity = self.service._load_remote_offerings()
        self.assertNotEqual(identity, new_identity)
        self.assertFalse(self.service._remote_pool_is_parked(
            "studio", "grok", new_identity))


@unittest.skipUnless(sys.platform == "darwin", "controller proof requires real Seatbelt")
class RemoteControllerTests(unittest.TestCase):
    """Real Git and kernel containment; the worker uses a harmless local script."""

    def setUp(self):
        from agentos.runner import remote
        self.remote = remote
        self.tmp = tempfile.TemporaryDirectory(prefix=".aos-remote-controller-", dir=pwd.getpwuid(os.getuid()).pw_dir)
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.repo, self.worktree, self.run_dir = [self.root / name for name in ("repo", "worktree", "run")]
        self.repo.mkdir()
        self.run_dir.mkdir(mode=0o700)
        _git(self.repo, "init", "-b", "main")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/result.md").write_text("before\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=fixture", "-c", "user.email=fixture@test", "commit", "-m", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "worktree", "add", "-b", "agentos/remote-proof", str(self.worktree), self.base)
        self.request = {"run_id": "remote-proof", "run_dir": str(self.run_dir),
            "repository_path": str(self.repo), "worktree_path": str(self.worktree),
            "branch": "agentos/remote-proof", "base_branch": "main", "base_commit": self.base,
            "origin": "https://example.test/fixture.git", "engine": "codex", "model": None,
            "network": False, "prompt": "fixture", "writable_paths": ["docs"], "limits": {}, "timeout_seconds": 30}
        self.request_path = self.run_dir / "launch.json"
        self.request_path.write_text(json.dumps(self.request))
        self.request_path.chmod(0o600)
        self.profile = remote_launch_profile(self.request)
        self.real_run = subprocess.run

    def finish_worker(self, **outcome):
        self.remote._write_outcome_atomic(self.run_dir / "execution-outcome",
            {"status": "succeeded", "provider_group_dead": True, **outcome})

    def run_controller(self, worker):
        def run(argv, **kwargs):
            if argv[0] == "/usr/bin/sandbox-exec":
                self.assertEqual(argv[1:3], ["-p", self.profile])
                self.assertIn("--contained", argv)
                self.assertIn("-I", argv)
                self.assertIn("--defer-outcome", argv)
                return worker(argv, kwargs)
            return self.real_run(argv, **kwargs)
        with mock.patch.object(self.remote.subprocess, "run", side_effect=run):
            self.assertEqual(self.remote.launch(self.request_path, self.profile), 0)
        return json.loads((self.run_dir / "outcome").read_text())

    def test_real_cell_denies_outside_and_git_writes_then_controller_commits(self):
        outside = self.root / "outside"
        metadata = Path(_git(self.worktree, "rev-parse", "--absolute-git-dir"))
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {self.root / 'hook-ran'}\n")
        hook.chmod(0o700)
        script = ("import os,json\nfrom pathlib import Path\n"
            f"Path({str(self.worktree / 'docs/result.md')!r}).write_text('after\\n')\n"
            f"for name in {[str(outside), str(metadata / 'forbidden')]!r}:\n"
            " try: Path(name).write_text('forbidden')\n"
            " except PermissionError: pass\n"
            " else: raise AssertionError('outside write was allowed')\n"
            f"p=Path({str(self.run_dir / 'execution-outcome')!r})\n"
            "p.write_text(json.dumps({'status':'succeeded','provider_group_dead':True}))\np.chmod(0o600)\n")
        def worker(argv, kwargs):
            return self.real_run([*argv[:3], sys.executable, "-B", "-c", script], **kwargs)
        result = self.run_controller(worker)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertNotEqual(result["handoff"]["head_commit"], self.base)
        self.assertEqual(_git(self.worktree, "show", "HEAD:docs/result.md"), "after")
        self.assertFalse(outside.exists())
        self.assertFalse((metadata / "forbidden").exists())
        self.assertFalse((self.root / "hook-ran").exists())

    def test_changed_request_cannot_redirect_privileged_git(self):
        def worker(argv, kwargs):
            self.request_path.write_text(json.dumps({**self.request, "worktree_path": str(self.repo)}))
            self.finish_worker()
            return subprocess.CompletedProcess(argv, 0)
        result = self.run_controller(worker)
        self.assertEqual(result["status"], "supervisor_failed")
        self.assertIn("remote.request_changed", result["failure"]["detail"])
        self.assertEqual(_git(self.worktree, "rev-parse", "HEAD"), self.base)

    def test_changed_git_router_and_out_of_scope_paths_are_refused(self):
        for change in ("router", "scope"):
            with self.subTest(change=change):
                router = self.worktree / ".git"
                original = router.read_text()
                def worker(argv, kwargs):
                    if change == "router":
                        router.write_text("gitdir: " + str(self.repo / ".git") + "\n")
                    else:
                        (self.worktree / "outside.txt").write_text("outside scope")
                    self.finish_worker()
                    return subprocess.CompletedProcess(argv, 0)
                result = self.run_controller(worker)
                self.assertEqual(result["status"], "supervisor_failed")
                self.assertIn("remote.candidate_", result["failure"]["detail"])
                router.write_text(original)
                self.assertEqual(_git(self.worktree, "rev-parse", "HEAD"), self.base)

    def test_symlinked_worker_outcome_is_not_read_or_forwarded(self):
        secret = self.root / "private.json"
        secret.write_text(json.dumps({"status": "succeeded", "secret": "fixture-only-secret"}))
        secret.chmod(0o600)
        def worker(argv, kwargs):
            (self.run_dir / "execution-outcome").symlink_to(secret)
            return subprocess.CompletedProcess(argv, 0)
        result = self.run_controller(worker)
        self.assertEqual(result["status"], "lost")
        self.assertNotIn("fixture-only-secret", json.dumps(result))

    def test_missing_worker_outcome_keeps_process_death_unknown(self):
        result = self.run_controller(lambda argv, kwargs: subprocess.CompletedProcess(argv, 71))
        self.assertEqual(result["status"], "lost")
        self.assertIsNot(result.get("provider_group_dead"), True)
        self.assertIn("remote.contained_supervisor_exit:71", result["failure"]["detail"])

    def test_pinned_run_directory_does_not_follow_a_replacement_symlink(self):
        retained = self.root / "retained-run"
        outside = self.root / "outside-directory"
        outside.mkdir()
        def worker(argv, kwargs):
            self.finish_worker(status="provider_failed")
            self.run_dir.rename(retained)
            self.run_dir.symlink_to(outside, target_is_directory=True)
            return subprocess.CompletedProcess(argv, 0)
        def run(argv, **kwargs):
            return worker(argv, kwargs) if argv[0] == "/usr/bin/sandbox-exec" else self.real_run(argv, **kwargs)
        with mock.patch.object(self.remote.subprocess, "run", side_effect=run):
            self.remote.launch(self.request_path, self.profile)
        self.assertFalse((outside / "outcome").exists())
        self.assertEqual(json.loads((retained / "outcome").read_text())["status"], "provider_failed")

    def test_atomic_outcome_does_not_follow_worker_created_links(self):
        outside = self.root / "outside"
        outside.write_text("preserved")
        (self.run_dir / "outcome").symlink_to(outside)
        (self.run_dir / "outcome.tmp").symlink_to(outside)
        self.remote._write_outcome_atomic(self.run_dir / "outcome", {"status": "provider_failed"})
        self.assertEqual(outside.read_text(), "preserved")
        self.assertFalse((self.run_dir / "outcome").is_symlink())

    def test_inherited_codex_cell_uses_one_os_boundary(self):
        from agentos.runner import sandbox
        from agentos.runner.adapter import RunContext, apply_write_sandbox
        from agentos.runner.codex import CodexAdapter
        adapter = CodexAdapter(executable=Path("/usr/bin/true"))
        for inherited, expected in ((False, "workspace-write"), (True, "danger-full-access")):
            context = RunContext(worktree=self.worktree, run_dir=self.run_dir, prompt_path=self.request_path,
                                 inherited_write_containment=inherited)
            with mock.patch.object(adapter, "environment_for_execution", return_value={"PATH": "/usr/bin:/bin"}):
                prepared = adapter.prepare_run(context)
            self.assertEqual(prepared.argv[prepared.argv.index("--sandbox") + 1], expected)
            if inherited:
                # No second write wrapper; only the environment cleaner, which every launch takes.
                self.assertEqual(apply_write_sandbox(["/bin/true"], adapter=adapter, context=context),
                                 [*sandbox.cleaner_argv(), "/bin/true"])


class FlyCanaryTransport(FakeCanaryTransport):
    """The scripted transport with the Linux profile a Fly launch binds."""

    @property
    def fly(self):
        return self

    def prepare_checkout(self, host, **facts):
        self.calls.append(("prepare_checkout", host.name))
        return {}

    def launch(self, host, request):
        from agentos.runner.remote import launch_profile_for
        location = super().launch(host, request)
        location["profile_binding"] = profile_binding_digest(
            launch_profile_for(host, request), run_dir=request["run_dir"],
            worktree_path=request["worktree_path"])
        return location


class RemoteOnlyEnginePlacementTest(NativeGraphCase):
    """An engine with no local CLI routes automatically and runs only on
    the Fly host that provides it; it never falls back to a local launch."""

    def setUp(self):
        from agentos.runner.claude import ClaudeAdapter
        from tests.test_fly_exec import fly_entry
        super().setUp()
        # Resolved: a Build records its repository by resolved path.
        root = self.root.resolve()
        origin = root / "origin.git"
        _git(root, "init", "--bare", "-b", "main", origin.as_posix())
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)
        _git(self.repo, "remote", "add", "origin", origin.as_posix())
        _git(self.repo, "push", "origin", "main")
        clone = root / "remote-clone"
        _git(root, "clone", origin.as_posix(), clone.as_posix())
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.host = RemoteHost.from_dict(fly_entry(clone))
        (self.state_root / "hosts.json").write_text(
            json.dumps({"hosts": [self.host.to_dict()]}), encoding="utf-8")
        self.enabled = True
        from agentos import policy
        real_get_bool = policy.get_bool
        self.enterContext(mock.patch.object(policy, "get_bool", side_effect=lambda key: (
            self.enabled if key == "fly_exec.enabled" else real_get_bool(key))))
        self.enterContext(mock.patch("agentos.runner.fly_exec.repository_bundle",
                                     return_value=b"repository-bundle-fixture"))
        adapter = ClaudeAdapter()
        adapter.remote_only = True
        self.transport = FlyCanaryTransport()
        self.service = self.make_service(
            oracle_transports={"claude": StubOracle("claude", [_proposal("claude")])},
            engines={"claude": adapter}, remote_transport=self.transport,
            local_platform=RemoteHost("local", "", "", (), os="linux",
                                      architecture="x86_64", version="6.1"))
        bind_native_hosts(self, self.service, self.repo, [self.host], ("claude",))
        self.enterContext(mock.patch.object(
            self.service, "_spawn_local_candidate",
            side_effect=AssertionError("a remote-only engine was launched locally")))

    def _approved(self):
        view = self.service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine="claude", execution_engine="claude")
        self.service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        return view["mission_id"]

    def test_automatic_routing_places_the_run_on_the_fly_host(self):
        self.assertEqual(self.service._planning_execution_engines(), {"claude"})
        mission_id = self._approved()
        view = self.service.start_run(mission_id=mission_id)
        self.assertEqual(view["state"], "RUNNING")
        run = self.graph.require(self.service._mission_row(mission_id)["run_id"])
        self.assertEqual(run.payload["execution_host"], self.host.name)
        self.assertIn(("launch", "claude", False), self.transport.calls)

    def test_unavailable_fly_host_queues_with_a_typed_reason(self):
        from agentos.runner.remote import unplaced_reason
        self.transport.fail = {("claude", "containment_establishment")}
        mission_id = self._approved()
        view = self.service.start_run(mission_id=mission_id)
        self.assertEqual(view["state"], "APPROVED")
        self.assertEqual(self.service._mission_row(mission_id)["blocked_reason"],
                         unplaced_reason("claude", None, remote_only=True))
        self.assertNotIn(("launch", "claude", False), self.transport.calls)
        self.service._spawn_local_candidate.assert_not_called()

    def test_local_spawn_of_a_remote_only_engine_is_refused(self):
        from agentos.service import ServiceError
        mission_id = self._approved()
        with self.assertRaises(ServiceError) as caught:
            MissionService._spawn_local_candidate(
                self.service, mission_id=mission_id,
                payload=dict(self.graph.require(mission_id).payload),
                allocation=None, prompt="", run_id="r")
        self.assertEqual(caught.exception.code, "run.remote_only_engine")

    def test_disabled_fly_exec_or_no_fly_host_leaves_no_automatic_engine(self):
        from agentos.service import ServiceError
        self.enabled = False
        with self.assertRaises(ServiceError) as caught:
            self.service._planning_execution_engines()
        self.assertEqual(caught.exception.code, "routing.auto_engine_unavailable")
        self.enabled = True
        (self.state_root / "hosts.json").write_text('{"hosts": []}', encoding="utf-8")
        with self.assertRaises(ServiceError) as caught:
            self.service._planning_execution_engines()
        self.assertEqual(caught.exception.code, "routing.auto_engine_unavailable")


if __name__ == "__main__":
    unittest.main()
