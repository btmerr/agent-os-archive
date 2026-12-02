import json
import inspect
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from io import BytesIO, StringIO
from pathlib import Path
from types import MappingProxyType
from unittest import mock
from uuid import uuid4

from agentos.runner import sandbox
from agentos.runner.adapter import PreparedRun
from agentos import tool_interrupts
from agentos.ids import content_digest
from agentos.runner.claude import ClaudePermissionError, REPLY_EVENT
from agentos.runner.claude_remote import (
    CONSUMED_EVENT, ClaudeRemoteAuthority, ClaudeRemoteEnvelope, ClaudeRemoteError,
    ClaudeRemoteRelay, ClaudeRemoteReplyConsumer,
)
from agentos.runner.claude_process import AUTHORITY_KEY, ClaudeProcessError
from agentos.runner.claude_remote_process import (
    ClaudeRemoteProcessBinding, ClaudeRemoteProcessError,
)
from agentos.storage.node_reads import select
from tests.test_claude_process import ClaudeProcessFixture
from tests.test_claude_tool_interrupts import control_request
from tests.test_claude_transport import AmbiguousWriter, ByteReader
from agentos.runner.remote import (
    HostConfigError, LAUNCHER_PROTOCOL_VERSION, RemoteError, RemoteHost,
    SAFE_PATH, SSHTransport, TransportFailure,
    diagnose_hosts, hosts_registry_identity, load_hosts, parse_probe_output,
    probe_command, quote_remote, supervise, validate_launch_request,
)

#: Delivery evidence a synced run directory returns byte-for-byte. The
#: ``tmp``, ``state-root`` and ``cache`` names outside RUN_SCRATCH_DIRS prove
#: the exclusions are exact run-relative paths, not basenames.
RUN_EVIDENCE = {
    "outcome": b'{"status":"succeeded","stdout_tail":"done"}',
    "launch.json": b'{"run_id":"r1"}',
    "engine/stdout": b"tail of stdout\n",
    "engine/stderr": b"tail of stderr\n",
    "engine/verification/records.json": b'[{"check":"unit","exit_code":0}]',
    "engine/manifest.json": b'{"files":["a.py"]}',
    "engine/codex-home/sessions/s.jsonl": b"{}\n",
    "engine/tmp/kept": b"not the run TMPDIR\n",
    "engine/cache/kept": b"not the codex cache\n",
    "evidence/engine/state-root/kept": b"not the executor state root\n",
}
#: Executor scratch under every RUN_SCRATCH_DIRS entry; each file alone
#: exceeds SCRATCH_EXCEEDED_CAP, which the evidence fits within.
RUN_SCRATCH = ("tmp/fixture-repo/blob", "engine/state-root/repository-index/files/blob",
               "engine/state-root/dependencies/home/blob", "engine/codex-home/cache/catalog")
SCRATCH_EXCEEDED_CAP = 32 * 1024
#: Retained evidence above OVERSIZED_CAP, and the refusal detail it earns:
#: the five largest files, biggest first, a long path shortened.
OVERSIZED_EVIDENCE = {"engine/" + "deep/" * 20 + "trace.json": b"t" * 1500,
                      **{f"engine/verification/log-{index}": b"e" * (1000 + index)
                         for index in range(7)}}
OVERSIZED_CAP = 4096
OVERSIZED_DETAIL = ("8521 retained bytes > 4096; largest: "
                    "engine/deep/deep/deep/...ep/deep/deep/trace.json=1500, "
                    "engine/verification/log-6=1006, engine/verification/log-5=1005, "
                    "engine/verification/log-4=1004, engine/verification/log-3=1003")


def write_run_tree(root, evidence=RUN_EVIDENCE, scratch=RUN_SCRATCH):
    """A disposable remote run directory: evidence plus oversized scratch."""
    files = {**evidence, **{path: b"s" * 2 * SCRATCH_EXCEEDED_CAP for path in scratch}}
    for relative, data in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    return root


def tree_files(root):
    """Every regular file under ``root``: run-relative path -> bytes."""
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()}
try:
    from factories import InMemoryRemoteTransport, NativeGraphCase
    from native_case import refuse_sqlite_graph
except ModuleNotFoundError:
    from tests.factories import InMemoryRemoteTransport, NativeGraphCase
    from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def native_service(case, *, remote_hosts=(), remote_transport=None, **overrides):
    """A native MissionService whose state root holds ``remote_hosts``."""
    state = case.root / "state"
    state.mkdir(exist_ok=True)
    if remote_hosts:
        (state / "hosts.json").write_text(
            json.dumps({"hosts": [host.to_dict() for host in remote_hosts]}), encoding="utf-8")
    return case.make_service(
        remote_transport=remote_transport if remote_transport is not None else InMemoryRemoteTransport(),
        **overrides)


def append_raw_park_reason(graph, host, engine, reason):
    """Append a health record that carries an unsanitized reason, the way
    historical records may hold one, bypassing the writer's validation."""
    from agentos.storage import remote_health

    with graph.transaction() as tx:
        stream = remote_health._stream(tx.project, host, engine)
        latest = remote_health._latest(tx.conn, tx.scope, tx.project, stream)
        remote_health._record(tx, remote_health.HEALTH, stream, {**latest["payload"], "reason": reason})


class FakeTransport:
    def __init__(self, *, unreachable=(), missing=()):
        self.unreachable = set(unreachable)
        self.missing = set(missing)
        self.calls = []
    def probe(self, host):
        self.calls.append(("probe", host.name))
        if host.name in self.unreachable:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.ssh_failed", host=host.name, leg="transfer"))
        return {"reachable": True, "remote_epoch": 1000,
                "git_version": "git 2.50", "checkout_commit": "a" * 40,
                "launcher_protocol": LAUNCHER_PROTOCOL_VERSION}
    def run(self, host, argv, *, timeout=30, leg="transfer"):
        self.calls.append(("run", host.name, list(argv)))
        if (host.name, argv[0]) in self.missing:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.process_failed", host=host.name, leg=leg, exit_code=127))
        if len(argv) >= 2 and argv[0] == "/bin/sh":
            return {"exit_code": 0, "stdout": "git@example/repo.git\n" + "a"*40 + "\n1.0\n", "stderr": ""}
        return {"exit_code": 0, "stdout": "engine 1\n", "stderr": ""}


class RemoteEngineRegistryTest(unittest.TestCase):
    def test_every_fly_engine_has_a_remote_adapter(self):
        from agentos.runner.remote import _adapter_registry
        self.assertTrue({"claude", "codex", "grok", "kimi", "opencode", "muse"} <= set(_adapter_registry()))


class RemoteRunnerContractTest(unittest.TestCase):
    def setUp(self): self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()
    def write(self, value): (self.root / "hosts.json").write_text(json.dumps(value))

    @staticmethod
    def host(**overrides):
        value = {
            "name": "studio", "destination": "runner@studio",
            "repository_path": "/srv/agent-os", "engines": ["codex"],
            "os": "darwin", "architecture": "arm64", "version": "15.6",
            "capabilities": ["git", "simulator", "xcode"],
        }
        value.update(overrides)
        return value

    def test_absent_config_is_local_only(self):
        self.assertEqual(load_hosts(self.root), ())
        self.assertEqual(diagnose_hosts(self.root)["status"], "not_configured")

    def test_strict_config_and_no_credentials(self):
        self.write({"hosts": [self.host(engines=["codex", "claude"],
                                            os="macOS", architecture="AARCH64")]})
        loaded = load_hosts(self.root)[0]
        self.assertEqual(loaded.name, "studio")
        self.assertEqual((loaded.os, loaded.architecture), ("darwin", "arm64"))
        self.write({"hosts": [self.host(destination="studio",
                                             repository_path="relative")]})
        with self.assertRaises(HostConfigError): load_hosts(self.root)
        self.write({"hosts": [self.host(destination="studio",
                                             repository_path="/repo", token="x")]})
        with self.assertRaises(HostConfigError): load_hosts(self.root)

    def test_registry_identity_includes_normalized_platform_facts(self):
        first = RemoteHost.from_dict(self.host())
        formatting_only = RemoteHost.from_dict(self.host(
            os="MACOS", architecture="aarch64",
            capabilities=["xcode", "git", "simulator"]))
        changed = RemoteHost.from_dict(self.host(version="16.0"))
        self.assertEqual(hosts_registry_identity([first]),
                         hosts_registry_identity([formatting_only]))
        self.assertNotEqual(hosts_registry_identity([first]),
                            hosts_registry_identity([changed]))

    def test_roles_accept_oracle_and_keep_undeclared_identity(self):
        plain = RemoteHost.from_dict(self.host())
        self.assertEqual(plain.roles, ())
        self.assertNotIn("roles", plain.to_dict())
        self.assertEqual(RemoteHost.from_dict(self.host(roles=[])).to_dict(), plain.to_dict())
        oracle = RemoteHost.from_dict(self.host(roles=["oracle"]))
        self.assertEqual(oracle.roles, ("oracle",))
        self.assertEqual(oracle.to_dict()["roles"], ["oracle"])
        self.assertNotEqual(hosts_registry_identity([oracle]),
                            hosts_registry_identity([plain]))

    def test_roles_reject_unknown_non_list_and_duplicates(self):
        for roles in (["builder"], "oracle", {"oracle": True}, ["oracle", "oracle"], [["oracle"]]):
            with self.subTest(roles=roles), self.assertRaises(HostConfigError) as caught:
                RemoteHost.from_dict(self.host(roles=roles))
            self.assertEqual(caught.exception.code, "hosts.roles_invalid")

    def test_remote_quoting_is_single_command_safe(self):
        self.assertEqual(quote_remote(["printf", "%s", "a;$(touch nope)"]),
                         "printf %s 'a;$(touch nope)'")

    def test_launch_request_allowlist_blocks_environment_and_secrets(self):
        request = {"run_id":"r", "run_dir":"/state/r", "repository_path":"/repo",
            "worktree_path":"/work/r", "branch":"agentos/remote-r",
            "base_branch":"main", "base_commit":"a"*40, "origin":"git@example/repo.git",
            "engine":"codex", "model":None, "network":False, "prompt":"do it",
            "writable_paths":["agentos/"], "limits":{},
            "timeout_seconds":30}
        validate_launch_request(request)
        validate_launch_request({**request, 'dependency_projects': [['pnpm', 'apps/ui']]})
        for directory in ('../escape', '/home/user', '$(command)'):
            with self.assertRaisesRegex(ValueError, 'dependency_projects_invalid'):
                validate_launch_request({**request, 'dependency_projects': [['pnpm', directory]]})
        with self.assertRaisesRegex(ValueError, "invalid_fields"):
            validate_launch_request({**request, "environment":{"TOKEN":"secret"}})
        with self.assertRaisesRegex(ValueError, "invalid_fields"):
            validate_launch_request({
                **request, "verification_commands": [["/usr/bin/true"]]})

    def test_explicit_effort_is_validated_without_guessing_other_engine_controls(self):
        from agentos.runner.remote import execution_effort_capability
        for engine in ('codex', 'claude'):
            self.assertEqual(execution_effort_capability(engine, 'high')['effort'], 'high')
        for engine, effort in (('codex', 'ultra'), ('codex', False), ('codex', []),
                               ('grok', 'high'), ('kimi', 'high')):
            with self.subTest(engine=engine, effort=effort), self.assertRaises(ValueError):
                execution_effort_capability(engine, effort)

    def test_real_adapters_receive_remote_effort_and_return_bound_configuration(self):
        from agentos.runner import remote
        from agentos.runner.codex import CodexAdapter
        from agentos.runner.claude import ClaudeAdapter
        for engine, adapter in (('codex', CodexAdapter), ('claude', ClaudeAdapter)):
            with self.subTest(engine=engine):
                run_dir, worktree = self.root / (engine + '-run'), self.root / (engine + '-work')
                worktree.mkdir()
                request = {'run_id': engine + '-run', 'run_dir': str(run_dir), 'worktree_path': str(worktree),
                    'repository_path': str(self.root), 'branch': 'agentos/test', 'base_commit': 'a' * 40,
                    'engine': engine, 'execution_effort': 'high', 'model': 'exact-model', 'prompt': 'fixture',
                    'network': False, 'timeout_seconds': 30}
                path = self.root / (engine + '-request.json')
                path.write_text(json.dumps(request))
                context = mock.patch.object(CodexAdapter, 'environment_for_execution', return_value={'PATH': '/usr/bin'}) \
                    if engine == 'codex' else mock.patch.object(ClaudeAdapter, 'environment', return_value={'PATH': '/usr/bin'})
                with context, mock.patch.object(adapter, 'resolve_executable', return_value=Path('/fixture/' + engine)), \
                        mock.patch.object(remote, '_launch_prepared_engine', return_value=object()) as launch, \
                        mock.patch.object(remote, '_wait_engine_outcome', return_value={'status': 'succeeded'}):
                    self.assertEqual(supervise(path, contained=True), 0)
                prepared = launch.call_args.args[3]
                self.assertEqual(prepared.effective_execution_effort, 'high')
                self.assertIn('exact-model', prepared.argv)
                if engine == 'codex':
                    self.assertIn('model_reasoning_effort="high"', prepared.argv)
                else:
                    self.assertEqual(prepared.argv[-2:], ('--effort', 'high'))
                outcome = json.loads((run_dir / 'outcome').read_text())
                self.assertEqual(remote.validate_execution_effort_evidence(
                    remote.execution_effort_binding(request), outcome['execution_effort']), 'high')

    def test_adapter_that_drops_effort_never_starts_a_provider(self):
        from agentos.runner import remote
        from agentos.runner.codex import CodexAdapter
        worktree = self.root / 'work'; worktree.mkdir()
        request = {'run_id': 'r', 'run_dir': str(self.root / 'run'), 'worktree_path': str(worktree),
            'repository_path': str(self.root), 'branch': 'agentos/test', 'base_commit': 'a' * 40,
            'engine': 'codex', 'execution_effort': 'high', 'prompt': 'fixture'}
        path = self.root / 'request.json'; path.write_text(json.dumps(request))
        with mock.patch.object(CodexAdapter, 'prepare_run', return_value=PreparedRun(('/fixture/codex',), {})), \
                mock.patch.object(remote, '_launch_prepared_engine') as launch:
            self.assertEqual(supervise(path, contained=True), 0)
        launch.assert_not_called()
        outcome = json.loads((self.root / 'run' / 'outcome').read_text())
        self.assertEqual(outcome['status'], 'engine_initialization_failed')
        self.assertIn('remote.execution_effort_unproven', outcome['failure']['detail'])

    def test_supervisor_preserves_run_environment_and_disables_bytecode(self):
        run_dir = self.root / "run"
        worktree = self.root / "worktree"
        worktree.mkdir()
        request = {
            "run_id": "r", "run_dir": run_dir.as_posix(),
            "repository_path": self.root.as_posix(),
            "worktree_path": worktree.as_posix(),
            "branch": "agentos/remote-r", "base_branch": "main",
            "base_commit": "a" * 40, "origin": "git@example/repo.git",
            "engine": "codex", "model": None, "network": False,
            "prompt": "do it", "writable_paths": ["agentos/"], "limits": {},
            "timeout_seconds": 30,
        }
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(request))
        source_environment = {
            "PATH": "/usr/bin:/bin", "ADAPTER_SETTING": "preserved",
            "PYTHONDONTWRITEBYTECODE": "adapter-value",
        }
        adapter = mock.Mock()
        adapter.prepare_run.return_value = PreparedRun(
            ("/bin/true",), source_environment, "prompt")
        handle = mock.Mock()
        handle.outcome.return_value = {
            "status": "provider_failed", "provider_exit_code": 1,
        }
        with mock.patch(
                "agentos.runner.codex.CodexAdapter", return_value=adapter), \
                mock.patch("agentos.runner.process.launch",
                           return_value=handle) as launch:
            self.assertEqual(supervise(request_path), 0)
        context = adapter.prepare_run.call_args.args[0]
        self.assertEqual(context.run_dir, run_dir / "engine")
        self.assertEqual(context.worktree, worktree)
        self.assertFalse(context.network)
        self.assertEqual(launch.call_args.kwargs["environment"], {
            "PATH": "/usr/bin:/bin", "ADAPTER_SETTING": "preserved",
            # The engine's TMPDIR is always the run-owned directory the
            # launch profile grants.
            "TMPDIR": (run_dir / "tmp").as_posix(),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.assertEqual(
            source_environment["PYTHONDONTWRITEBYTECODE"], "adapter-value")

    def test_contained_supervisor_cannot_author_candidate_handoff(self):
        worktree = self.root / "worktree"
        subprocess.run(
            ["/usr/bin/git", "init", "-b", "main", worktree.as_posix()],
            check=True, capture_output=True)
        (worktree / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["/usr/bin/git", "-C", worktree.as_posix(), "add", "-A"],
                       check=True)
        subprocess.run([
            "/usr/bin/git", "-C", worktree.as_posix(),
            "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "base"], check=True)
        base = subprocess.run(
            ["/usr/bin/git", "-C", worktree.as_posix(), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()
        (worktree / "candidate.txt").write_text("candidate\n", encoding="utf-8")
        run_dir = self.root / "run"
        request = {
            "run_id": "r", "run_dir": run_dir.as_posix(),
            "repository_path": worktree.as_posix(),
            "worktree_path": worktree.as_posix(),
            "branch": "agentos/remote-r", "base_branch": "main",
            "base_commit": base, "origin": "unused",
            "engine": "codex", "model": None, "network": False,
            "prompt": "do it", "writable_paths": ["candidate.txt"],
            "limits": {}, "timeout_seconds": 30,
        }
        request_path = self.root / "request-success.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        adapter = mock.Mock()
        adapter.prepare_run.return_value = PreparedRun(
            ("/bin/true",), {"PATH": "/usr/bin:/bin"}, "prompt")
        handle = mock.Mock()
        handle.outcome.return_value = {
            "status": "succeeded", "provider_exit_code": 0}

        with mock.patch(
                "agentos.runner.codex.CodexAdapter", return_value=adapter), \
                mock.patch("agentos.runner.process.launch", return_value=handle):
            self.assertEqual(supervise(request_path), 0)

        outcome = json.loads((run_dir / "outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn("handoff", outcome)
        self.assertFalse((run_dir / "verification.json").exists())
        self.assertNotIn("VerificationRunner", inspect.getsource(supervise))
        self.assertNotIn("push", inspect.getsource(supervise))

    def test_doctor_is_structured_and_host_scoped(self):
        self.write({"hosts": [
            self.host(name="good", destination="good", repository_path="/repo"),
            self.host(name="off", destination="off", repository_path="/repo",
                      engines=["claude"]),
        ]})
        report = diagnose_hosts(self.root, FakeTransport(unreachable=("off",)), now=1000)
        self.assertEqual([h["status"] for h in report["hosts"]],
                         ["executable_only", "unreachable"])
        self.assertEqual(report["status"], "degraded")
        unreachable = report["hosts"][1]["engines"][0]
        self.assertEqual(unreachable["status"], "unreachable")
        self.assertIsNone(unreachable["executable_ready"])
        self.assertFalse(unreachable["execution_ready"])
        self.assertEqual(unreachable["execution"]["state"], "unobserved")
        self.assertNotIn("stdout", json.dumps(report).lower())
        self.assertNotIn("login_probe", json.dumps(report))

    def test_doctor_version_proves_only_executable_readiness(self):
        self.write({"hosts": [self.host(engines=["codex", "claude"])]})
        transport = FakeTransport()
        report = diagnose_hosts(self.root, transport, now=1000)
        self.assertEqual(report["status"], "degraded")
        host = report["hosts"][0]
        self.assertEqual(host["status"], "executable_only")
        for row in host["engines"]:
            self.assertEqual(row["status"], "executable_ready")
            self.assertIs(row["executable_ready"], True)
            self.assertIs(row["execution_ready"], False)
            self.assertEqual(row["execution"], {
                "state": "unobserved", "reason": None, "profile_binding": None})
            self.assertNotIn("login_probe", row)
        self.assertEqual(len(transport.calls), 4)  # probe, clone, two --version calls
        self.assertNotIn("engine 1", json.dumps(report))

    def test_doctor_binding_requires_exact_pair_and_current_registry(self):
        self.write({"hosts": [self.host()]})
        identity = hosts_registry_identity(load_hosts(self.root))
        for key, passed in ((('studio', 'codex', identity), True),
                            (('studio', 'codex', 'old-registry'), False),
                            (('other', 'codex', identity), False),
                            (('studio', 'claude', identity), False)):
            with self.subTest(key=key):
                report = diagnose_hosts(self.root, FakeTransport(), now=1000,
                                        bindings={key: "profile-digest"})
                host = report["hosts"][0]
                row = host["engines"][0]
                self.assertEqual(row["execution_ready"], passed)
                self.assertEqual(row["status"], "execution_ready" if passed else "executable_ready")
                self.assertEqual(row["execution"], {
                    "state": "passed" if passed else "unobserved", "reason": None,
                    "profile_binding": "profile-digest" if passed else None})
                self.assertEqual(host["status"], "healthy" if passed else "executable_only")
                self.assertEqual(report["status"], "healthy" if passed else "degraded")

    def test_doctor_parking_overrides_binding_only_for_its_pair(self):
        self.write({"hosts": [self.host(engines=["codex", "claude"]),
                              self.host(name="sibling")]})
        identity = hosts_registry_identity(load_hosts(self.root))
        bindings = {(h.name, e, identity): "digest" for h in load_hosts(self.root) for e in h.engines}
        reason = "secret sensitive-value " + "failure " * 100
        report = diagnose_hosts(self.root, FakeTransport(), now=1000, bindings=bindings,
                                parking={("studio", "codex"): reason})
        self.assertEqual(report["status"], "degraded")
        self.assertEqual([h["status"] for h in report["hosts"]], ["degraded", "healthy"])
        failed, passed = report["hosts"][0]["engines"]
        self.assertEqual(failed["status"], "execution_failed")
        self.assertTrue(failed["executable_ready"])
        self.assertFalse(failed["execution_ready"])
        self.assertEqual(failed["execution"], {
            "state": "failed", "reason": ("secret <redacted> " + "failure " * 100)[:300],
            "profile_binding": None})
        self.assertEqual(passed["status"], "execution_ready")
        self.assertNotIn("sensitive-value", json.dumps(report))

    def test_doctor_missing_executable_degrades_even_with_a_binding(self):
        self.write({"hosts": [self.host(engines=["codex", "claude"])]})
        identity = hosts_registry_identity(load_hosts(self.root))
        transport = FakeTransport(missing=[("studio", "codex")])
        report = diagnose_hosts(self.root, transport, now=1000,
                                bindings={("studio", "codex", identity): "digest"})
        host = report["hosts"][0]
        missing, present = host["engines"]
        self.assertEqual((report["status"], host["status"]), ("degraded", "degraded"))
        self.assertEqual(missing["status"], "executable_missing")
        self.assertFalse(missing["executable_ready"])
        self.assertFalse(missing["execution_ready"])
        self.assertEqual(missing["execution"]["state"], "passed")
        self.assertEqual(present["status"], "executable_ready")

    def test_doctor_without_transport_projects_evidence_without_executable_claims(self):
        self.write({"hosts": [self.host(engines=["codex", "claude", "grok"])]})
        identity = hosts_registry_identity(load_hosts(self.root))
        report = diagnose_hosts(self.root, bindings={("studio", "codex", identity): "digest"},
                                parking={("studio", "claude"): "secret sensitive-value " + "x" * 400})
        rows = report["hosts"][0]["engines"]
        self.assertEqual([r["status"] for r in rows],
                         ["execution_ready", "execution_failed", "not_probed"])
        self.assertEqual([r["execution_ready"] for r in rows], [True, False, False])
        self.assertEqual([r["execution"]["state"] for r in rows], ["passed", "failed", "unobserved"])
        self.assertTrue(all(r["executable_ready"] is None for r in rows))
        self.assertEqual(rows[0]["execution"]["profile_binding"], "digest")
        self.assertEqual(rows[1]["execution"]["reason"], ("secret <redacted> " + "x" * 400)[:300])
        self.assertEqual(report["hosts"][0]["status"], "degraded")
        for forbidden in ("stdout", "login_probe", "sensitive-value", "engine 1"):
            self.assertNotIn(forbidden, json.dumps(report))
        unobserved = diagnose_hosts(self.root)
        self.assertEqual(unobserved["status"], "not_probed")
        self.assertTrue(all(r["status"] == "not_probed" for r in unobserved["hosts"][0]["engines"]))

    def test_doctor_requires_every_engine_to_be_proven_and_preserves_stale_clone(self):
        self.write({"hosts": [self.host(engines=["codex", "claude"])]})
        identity = hosts_registry_identity(load_hosts(self.root))
        bindings = {("studio", "codex", identity): "digest"}
        mixed = diagnose_hosts(self.root, FakeTransport(), now=1000, bindings=bindings)
        self.assertEqual(mixed["hosts"][0]["status"], "executable_only")
        bindings[("studio", "claude", identity)] = "other-digest"
        for now, expected in ((1000, "healthy"), (2000, "stale_clone")):
            with self.subTest(now=now):
                report = diagnose_hosts(self.root, FakeTransport(), now=now, bindings=bindings)
                self.assertEqual(report["hosts"][0]["status"], expected)
                self.assertEqual(report["status"], "healthy" if expected == "healthy" else "degraded")
        offline = diagnose_hosts(self.root, bindings=bindings)
        self.assertEqual(offline["status"], "healthy")
        self.assertTrue(all(r["executable_ready"] is None for r in offline["hosts"][0]["engines"]))


# The _fake_runner pattern from tests/test_remote_canary.py, written locally
# so this module stays hermetic.
def _fake_runner(responses):
    """A scripted subprocess double: answers in order, records every argv."""
    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(list(argv))
        if len(calls) > len(responses):
            raise AssertionError(f"unexpected transport call: {argv}")
        returncode, stdout, stderr = responses[len(calls) - 1]
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    runner.calls = calls
    return runner


def _here_runner(calls):
    """A subprocess double for a host that is this machine: an ssh command
    runs here through /bin/sh, scp copies locally, and rsync is the real
    binary when installed, else a copy honouring its root-anchored excludes.
    No ssh, network or remote host is involved."""
    def runner(argv, **_kwargs):
        calls.append(list(argv))
        if argv[0] == "ssh":
            return subprocess.run(["/bin/sh", "-c", argv[-1]], capture_output=True, text=True)
        source, target = (value.split(":", 1)[-1] if value.startswith("runner@") else value
                          for value in argv[-2:])
        if argv[0] == "rsync" and shutil.which("rsync"):
            return subprocess.run([shutil.which("rsync"), *argv[1:-2], source, target],
                                  capture_output=True, text=True)
        source = Path(os.path.normpath(source))
        excluded = {arg[len("--exclude=/"):].rstrip("/") for arg in argv
                    if arg.startswith("--exclude=/")}
        shutil.copytree(source, target, dirs_exist_ok=True, ignore=lambda directory, names: [
            name for name in names
            if (Path(directory) / name).relative_to(source).as_posix() in excluded])
        return subprocess.CompletedProcess(argv, 0, "", "")
    return runner


class SSHArtifactSyncTest(unittest.TestCase):
    """SSH sync of disposable run trees; the remote measurement program runs here."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.host = RemoteHost("studio", "runner@studio", str(self.root / "repo"), ("codex",))
        self.run_dir = self.root / "repo" / ".agentos-remote" / "runs" / "r1"

    def transport(self, mode):
        calls = []
        return SSHTransport(_here_runner(calls), ssh="ssh", scp="scp",
                            rsync="rsync" if mode == "rsync" else ""), calls

    def test_evidence_syncs_byte_for_byte_whether_or_not_scratch_exceeds_the_limit(self):
        for scratch, cap in ((RUN_SCRATCH, SCRATCH_EXCEEDED_CAP), ((), None)):
            shutil.rmtree(self.run_dir, ignore_errors=True)
            write_run_tree(self.run_dir, scratch=scratch)
            for mode in ("rsync", "scp"):
                with self.subTest(scratch=bool(scratch), mode=mode):
                    transport, calls = self.transport(mode)
                    local = self.root / f"local-{mode}-{bool(scratch)}"
                    result = transport.sync_artifacts(self.host, str(self.run_dir), local,
                                                      **({"max_bytes": cap} if cap else {}))
                    self.assertEqual(tree_files(local), RUN_EVIDENCE)
                    self.assertEqual(result, {"bytes": sum(map(len, RUN_EVIDENCE.values())),
                                              "method": mode})
                    if mode == "rsync":
                        self.assertEqual([arg for arg in calls[1] if arg.startswith("--exclude")], [
                            "--exclude=/tmp/", "--exclude=/engine/state-root/",
                            "--exclude=/engine/codex-home/cache/"])
                    else:  # The staged hardlink tree is gone once copied.
                        self.assertEqual(os.listdir(Path(self.host.repository_path)
                                                    / ".agentos-remote" / "transfer"), [])

    def test_oversized_evidence_is_refused_naming_its_largest_files_and_no_scratch(self):
        write_run_tree(self.run_dir, OVERSIZED_EVIDENCE)
        for mode in ("rsync", "scp"):
            with self.subTest(mode=mode):
                transport, calls = self.transport(mode)
                local = self.root / f"local-{mode}"
                with self.assertRaises(RemoteError) as caught:
                    transport.sync_artifacts(self.host, str(self.run_dir), local,
                                             max_bytes=OVERSIZED_CAP)
                self.assertEqual(caught.exception.code, "remote.artifacts_too_large")
                self.assertEqual(caught.exception.detail, OVERSIZED_DETAIL)
                self.assertEqual(len(calls), 1, "only the measurement ran; nothing was copied")
                self.assertFalse(local.exists())
        self.assertFalse((Path(self.host.repository_path) / ".agentos-remote" / "transfer").exists())


class SSHProbeLauncherProtocolTest(unittest.TestCase):
    HOST = RemoteHost("studio", "runner@studio", "/srv/agent-os", ("codex",))

    def _checkout(self, root: Path, launcher_source: str) -> str:
        """A one-commit git repository holding agentos/runner/remote.py."""
        launcher = root / "agentos" / "runner" / "remote.py"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(launcher_source, encoding="utf-8")
        git = ["git", "-C", str(root), "-c", "user.name=probe",
               "-c", "user.email=probe@example.invalid",
               "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q", str(root)], check=True,
                       env=self._git_env())
        subprocess.run(git + ["add", "-A"], check=True, env=self._git_env())
        subprocess.run(git + ["commit", "-q", "-m", "checkout"], check=True,
                       env=self._git_env())
        return subprocess.run(git + ["rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True,
                              env=self._git_env()).stdout.strip()

    @staticmethod
    def _git_env() -> dict:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return env

    def _run_probe_command(self, root: Path) -> tuple[list[str], str]:
        host = RemoteHost("studio", "runner@studio", str(root), ("codex",))
        argv = probe_command(host)
        self.assertEqual(argv[0], "/bin/sh")
        self.assertNotIn("python3", " ".join(argv))
        # The environment SSHTransport._local hands its runner; no ssh.
        result = subprocess.run(argv, capture_output=True, text=True,
                                check=True, cwd=root,
                                env={"PATH": SAFE_PATH, "LC_ALL": "C"})
        return argv, result.stdout

    def test_probe_reports_checkout_commit_and_launcher_protocol(self):
        declared = LAUNCHER_PROTOCOL_VERSION + 6
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            head = self._checkout(
                root, f'"""Launcher."""\nLAUNCHER_PROTOCOL_VERSION = {declared}\n'
                      "OTHER_VERSION = 99\n")
            argv, stdout = self._run_probe_command(root)
        probe = parse_probe_output(stdout)
        self.assertEqual(probe["reachable"], True)
        self.assertIsInstance(probe["remote_epoch"], int)
        self.assertTrue(probe["git_version"].startswith("git version"))
        self.assertEqual(probe["checkout_commit"], head)
        self.assertEqual(probe["launcher_protocol"], declared)
        # SSHTransport.probe sends exactly this argv in its one ssh command.
        runner = _fake_runner([(0, stdout, "")])
        self.assertEqual(SSHTransport(runner=runner).probe(
            RemoteHost("studio", "runner@studio", str(root), ("codex",))),
            probe)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0][-1], quote_remote(argv))

    def test_probe_command_reports_no_protocol_without_the_constant(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            head = self._checkout(root, '"""Launcher before the protocol."""\n')
            _argv, stdout = self._run_probe_command(root)
        probe = parse_probe_output(stdout)
        self.assertEqual(probe["checkout_commit"], head)
        self.assertIsNone(probe["launcher_protocol"])
        transport = SSHTransport(runner=_fake_runner([(0, stdout, "")]))
        with self.assertRaises(RemoteError) as raised:
            transport.probe(self.HOST)
        self.assertEqual(raised.exception.code, "remote.launcher_outdated")

    def test_parse_probe_output_rejects_malformed_commit_and_protocol(self):
        probe = parse_probe_output("1700000000\ngit version 2.50\nnot-a-commit\n1a\n")
        self.assertIsNone(probe["checkout_commit"])
        self.assertIsNone(probe["launcher_protocol"])
        probe = parse_probe_output("1700000000\ngit version 2.50\n\n\n")
        self.assertIsNone(probe["checkout_commit"])
        self.assertIsNone(probe["launcher_protocol"])

    def test_probe_refuses_older_or_missing_launcher_protocol(self):
        commit = "b" * 40
        cases = {
            "older": f"1700000000\ngit version 2.50\n{commit}\n"
                     f"{LAUNCHER_PROTOCOL_VERSION - 1}\n",
            "no_value": f"1700000000\ngit version 2.50\n{commit}\n",
            "no_checkout": "1700000000\ngit version 2.50\n",
        }
        for label, stdout in cases.items():
            with self.subTest(case=label):
                transport = SSHTransport(runner=_fake_runner([(0, stdout, "")]))
                with self.assertRaises(RemoteError) as raised:
                    transport.probe(self.HOST)
                exc = raised.exception
                self.assertEqual(exc.code, "remote.launcher_outdated")
                self.assertEqual(exc.leg, "transfer")
                self.assertEqual(exc.host, "studio")
                self.assertIn(str(LAUNCHER_PROTOCOL_VERSION), exc.detail)


def local_host(os_name):
    """The local platform facts of a Linux or a darwin machine."""
    if os_name == "linux":
        return RemoteHost("local", "", "", (), os="linux", architecture="x86_64", version="6.8")
    return RemoteHost("local", "", "", (), os="darwin", architecture="arm64", version="15.6",
                      capabilities=("macos", "sandbox-exec"))


class DurableParkDoctorTest(NativeGraphCase):
    """The doctor reads durable park evidence from the native graph."""

    def write(self, value):
        self.state.mkdir(exist_ok=True)
        (self.state / "hosts.json").write_text(json.dumps(value))

    def setUp(self):
        super().setUp()
        self.state = self.root / "state"

    def test_doctor_accepts_graph_without_remote_health_evidence_without_creating_it(self):
        from agentos.storage import remote_health

        self.write({"hosts": [RemoteRunnerContractTest.host()]})
        identity = hosts_registry_identity(load_hosts(self.state))
        self.assertEqual(remote_health.status(self.graph)["status"], "unknown")
        report = diagnose_hosts(self.state, FakeTransport(), now=1000, graph=self.graph)
        self.assertEqual(report["hosts"][0]["engines"][0]["execution"]["state"], "unobserved")
        # Diagnosis reads only: it records no registry or pair evidence.
        self.assertEqual(remote_health.status(self.graph)["status"], "unknown")
        self.assertIsNone(remote_health.read(self.graph, "studio", "codex", identity))

    def test_doctor_park_lookup_goes_through_pool_health_only_with_a_graph(self):
        from agentos import remote_pool_health

        self.write({"hosts": [RemoteRunnerContractTest.host()]})
        identity = hosts_registry_identity(load_hosts(self.state))
        service = native_service(self)
        self.assertTrue(service._durable_park_canary_failure(
            ("studio", "codex"), "durable failure", identity, force=True))
        with mock.patch.object(remote_pool_health, "park_reason",
                               wraps=remote_pool_health.park_reason) as lookup:
            # Without a graph the durable park is invisible and nothing is read.
            report = diagnose_hosts(self.state, FakeTransport(), now=1000, graph=None)
            self.assertEqual(report["hosts"][0]["engines"][0]["execution"],
                             {"state": "unobserved", "reason": None, "profile_binding": None})
            lookup.assert_not_called()
            parked = diagnose_hosts(self.state, FakeTransport(), now=1000, graph=self.graph)
            lookup.assert_called_once_with(self.graph, "studio", "codex", identity)
        self.assertEqual(parked["hosts"][0]["engines"][0]["execution"],
                         {"state": "parked", "reason": "durable failure", "profile_binding": None})

    def test_doctor_durable_park_precedes_memory_evidence_and_expires_with_registry(self):
        host = RemoteRunnerContractTest.host
        self.write({"hosts": [host(engines=["codex", "claude"])]})
        graph = self.graph
        service = native_service(self)
        identity = hosts_registry_identity(load_hosts(self.state))
        reason = "secret sensitive-value " + "durable failure " * 100
        self.assertTrue(service._durable_park_canary_failure(
            ("studio", "codex"), reason, identity, force=True))
        # Project even historical unsanitized reasons safely, independently of the writer.
        append_raw_park_reason(graph, "studio", "codex", reason)
        bindings = {("studio", e, identity): "digest" for e in ("codex", "claude")}
        report = diagnose_hosts(self.state, FakeTransport(), now=1000, graph=graph,
                                bindings=bindings, parking={("studio", "codex"): "transient"})
        host_report = report["hosts"][0]
        row, sibling = host_report["engines"]
        self.assertEqual((report["status"], host_report["status"]), ("degraded", "degraded"))
        self.assertEqual(row["status"], "execution_failed")
        self.assertTrue(row["executable_ready"])
        self.assertFalse(row["execution_ready"])
        self.assertEqual(row["execution"], {
            "state": "parked", "reason": ("secret <redacted> " + "durable failure " * 100)[:300],
            "profile_binding": None})
        self.assertEqual(sibling["status"], "execution_ready")
        offline = diagnose_hosts(self.state, graph=graph, bindings=bindings)
        self.assertEqual(offline["hosts"][0]["engines"][0]["execution"], row["execution"])
        self.assertIsNone(offline["hosts"][0]["engines"][0]["executable_ready"])
        self.write({"hosts": [host(version="16.0", engines=["codex", "claude"])]})
        replaced = diagnose_hosts(self.state, FakeTransport(), now=1000, graph=graph, bindings=bindings)
        self.assertEqual(replaced["hosts"][0]["status"], "executable_only")
        self.assertTrue(all(r["execution"]["state"] == "unobserved"
                            for r in replaced["hosts"][0]["engines"]))


class LocalOsIndependentPlacementTest(NativeGraphCase):
    """Placement for an undeclared mission is the same on a Linux and a
    darwin machine: a Fly host takes it only for an engine with no local CLI."""

    def place(self, os_name, *, remote_only):
        from tests.test_fly_exec import fly_entry
        fly = RemoteHost.from_dict(fly_entry("/srv/agent-os"))
        adapter = mock.Mock(remote_only=remote_only)
        transport = FakeTransport()
        service = native_service(
            self, engines={"claude": adapter},
            engine_slots={"claude": 1}, remote_transport=transport,
            remote_hosts=(fly,), local_platform=local_host(os_name))
        busy = MappingProxyType({"local": 1})
        return (service._eligible_remote("claude", busy), transport.calls,
                service._runs_locally("claude", None))

    def test_the_local_os_never_changes_the_placement(self):
        for remote_only in (False, True):
            with self.subTest(remote_only=remote_only):
                linux = self.place("linux", remote_only=remote_only)
                darwin = self.place("darwin", remote_only=remote_only)
                self.assertEqual(linux, darwin)
                selected, calls, runs_locally = linux
                self.assertEqual(runs_locally, not remote_only)
                if remote_only:
                    self.assertEqual(selected.name, "fly-claude")
                else:
                    # A local CLI keeps the undeclared mission off the Fly host.
                    self.assertIsNone(selected)
                    self.assertEqual(calls, [])


class LauncherOutdatedPlacementTest(NativeGraphCase):
    """A host whose probe raises remote.launcher_outdated is excluded from
    remote placement, and the code is the recorded parking reason."""

    def test_outdated_host_is_not_selected_and_parked_with_the_code(self):
        host = RemoteHost("studio", "runner@studio", "/srv/agent-os",
                          ("stub",), (), "linux", "x86_64", "6.8", ("git",))

        class OutdatedTransport(FakeTransport):
            def probe(self, probed):
                self.calls.append(("probe", probed.name))
                raise RemoteError(TransportFailure.refused(
                    code="remote.launcher_outdated", host=probed.name,
                    leg="transfer",
                    detail="host studio launcher protocol 0 is older than core 1"))

        # Pin a darwin local host: a Linux test runner could otherwise run
        # the Linux mission locally and never probe the remote host.
        service = native_service(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=OutdatedTransport(),
            remote_hosts=(host,), local_platform=local_host("darwin"))
        requirement = {"os": "linux", "architecture": "x86_64",
                       "minimum_version": None, "capabilities": []}
        selected = service._eligible_remote(
            "stub", MappingProxyType({}), platform_requirement=requirement)
        self.assertIsNone(selected)
        self.assertEqual(service._remote_parking[("studio", "stub")],
                         "remote.launcher_outdated")




class FailureTextTest(unittest.TestCase):
    """2026-10-30: errors read "remote.command_failed" with no cause."""

    def test_a_remote_error_message_carries_the_redacted_output_tail(self):
        from agentos.runner.remote import RemoteError, TransportFailure
        failure = TransportFailure.process_exit(
            code="remote.command_failed", host="fly-codex", leg="transfer", exit_code=1,
            stderr="", stdout="AttributeError: module has no attribute 'placement_drill'")
        message = str(RemoteError(failure))
        self.assertIn("placement_drill", message)
        self.assertTrue(message.startswith("remote.command_failed on fly-codex [transfer]"))

    def test_the_planning_worker_keeps_structured_failure_evidence(self):
        from agentos.oracle.transport import OracleError
        from agentos.runner.remote import RemoteError, TransportFailure
        from agentos.storage.planning_worker import _failure_detail
        remote = RemoteError(TransportFailure.refused(
            code="fly_exec.image_mismatch", host="fly-claude-brain", leg="transfer",
            detail="Machine runs a; hosts.json pins b"))
        self.assertEqual(_failure_detail(remote)["code"], "fly_exec.image_mismatch")
        oracle = OracleError("oracle.turn_failed", {"exit": 1, "stream": "out of usage credits"})
        self.assertEqual(_failure_detail(oracle)["stream"], "out of usage credits")
        self.assertIsInstance(_failure_detail(ValueError("plain")), str)


class RemoteClaudeLaunchControlTest(unittest.TestCase):
    """Socket-free trusted transport and private launcher-pipe proofs."""

    def setUp(self):
        scratch = os.environ.get("AGENTOS_STATE_ROOT")
        if scratch:
            Path(scratch).mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.host = RemoteHost.from_dict(RemoteRunnerContractTest.host(
            name="host-r", repository_path=str(self.root), engines=["claude"]))
        self.authority = ClaudeRemoteAuthority("host-r", "mission-r", str(uuid4()),
                                               b"disposable-control-key" + b"s" * 16, time.time() + 60)
        self.request = {"run_id": "mission-r", "run_dir": str(self.root / "run"),
            "repository_path": str(self.root), "worktree_path": str(self.root / "worktree"),
            "branch": "agentos/mission-r", "base_branch": "main", "base_commit": "a" * 40,
            "origin": "fixture", "engine": "claude", "model": None, "network": False,
            "prompt": "inspect", "limits": {}, "writable_paths": [], "timeout_seconds": 30,
            "claude_permission": {key: getattr(self.authority, key) for key in (
                "host_id", "run_id", "session_id", "expires_at")}}

    def test_ssh_requires_out_of_band_matching_authority(self):
        from agentos.runner import remote
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "123", ""))
        transport = SSHTransport(runner=runner)
        with mock.patch.object(remote, "establish_remote_containment", return_value={}) as containment:
            invalid = [dict(self.request), remote._ClaudeMissionRequest(self.request,
                       replace(self.authority, host_id="foreign")),
                       remote._ClaudeMissionRequest(self.request, replace(self.authority, run_id="foreign")),
                       remote._ClaudeMissionRequest(self.request, replace(self.authority, session_id=str(uuid4()))),
                       remote._ClaudeMissionRequest({**self.request, "prompt": self.authority.secret.hex()}, self.authority)]
            for request in invalid:
                with self.subTest(request=type(request)), self.assertRaisesRegex(ValueError, "authority_unavailable"):
                    transport.launch(self.host, request)
            runner.assert_not_called()
            containment.assert_not_called()
            request = remote._ClaudeMissionRequest(self.request, self.authority)
            location = transport.launch(self.host, request)
        self.assertEqual(location["supervisor_pid"], 123)
        packet = json.loads(runner.call_args.kwargs["input"])
        self.assertEqual(packet["request"], self.request)
        self.assertEqual(packet["authority"]["secret"], self.authority.secret.hex())
        self.assertNotIn(self.authority.secret.hex(), repr(runner.call_args.args))
        self.assertIn("start_remote_launch", repr(runner.call_args.args))

    def test_launcher_pipes_keep_claims_across_reconstruction_without_secret_files(self):
        from agentos.runner import remote
        source = r"""
import json,sys
from pathlib import Path
from agentos.runner.remote import _read_claude_authority, _ClaudeWorkerControl
request=json.loads(sys.argv[1])
authority=_read_claude_authority(request,sys.stdin.buffer)
control=_ClaudeWorkerControl(sys.stdin.buffer,sys.stdout.buffer)
claims=[control.consume("delivery", "digest"),control.consume("delivery", "digest")]
control.write(b'authenticated-request\n')
assert control.read(65536) is None
Path(sys.argv[2]).write_text(json.dumps(claims))
"""
        output = self.root / "result"
        argv = [sys.executable, "-c", source, json.dumps(self.request), str(output)]
        for expected in ([True, False], [False, False]):
            result = remote._claude_broker_runner(self.request, self.authority)(argv, check=False)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(output.read_text()), expected)
        stored = b"".join(path.read_bytes() for path in self.root.rglob("*") if path.is_file())
        self.assertNotIn(self.authority.secret, stored)
        self.assertNotIn(self.authority.secret.hex().encode(), stored)

    def test_trusted_start_persists_only_request_and_pipes_authority(self):
        from types import SimpleNamespace
        from agentos.runner import remote
        request = remote._ClaudeMissionRequest(self.request, self.authority)
        payload = remote._claude_launch_payload(self.host, request)
        process = SimpleNamespace(pid=123, stdin=mock.Mock())
        with mock.patch.object(remote.subprocess, "Popen", return_value=process) as spawn, \
                redirect_stdout(StringIO()):
            remote.start_remote_launch(request["run_dir"], request["run_dir"] + "/launch.json",
                                       str(self.root), "profile", payload)
        self.assertEqual(json.loads((self.root / "run/launch.json").read_text()), dict(request))
        delivered = json.loads(process.stdin.write.call_args.args[0])
        self.assertEqual(delivered["secret"], self.authority.secret.hex())
        self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.PIPE)
        self.assertNotIn(self.authority.secret.hex(), repr(spawn.call_args))
        stored = b"".join(path.read_bytes() for path in (self.root / "run").iterdir() if path.is_file())
        self.assertNotIn(self.authority.secret.hex().encode(), stored)
        self.assertNotIn(self.authority.secret, stored)

    def test_supervise_permission_metadata_cannot_launch_without_authority(self):
        from agentos.runner import remote
        run_dir = Path(self.request["run_dir"])
        run_dir.mkdir()
        path = run_dir / "launch.json"
        path.write_text(json.dumps(self.request))
        with mock.patch.object(remote, "_read_claude_authority", side_effect=ValueError("authority_unavailable")), \
                mock.patch.object(remote, "_prepare_engine") as prepare:
            with self.assertRaisesRegex(ValueError, "authority_unavailable"):
                remote.supervise(path)
        prepare.assert_not_called()


class RemoteClaudeEnvelopeTest(unittest.TestCase):
    """The wire boundary is socket-free and never resolves storage or policy."""

    def setUp(self):
        self.authority = ClaudeRemoteAuthority("host-r", "run-r", "session-r", b"s" * 32, 2000)
        self.codec = ClaudeRemoteEnvelope(self.authority)
        self.request = control_request()

    def test_request_binds_identity_content_direction_and_lifetime(self):
        raw = self.codec.request(self.request, now=1000)
        self.assertEqual(self.codec.decode(raw, kind="request", now=1001)["content"], self.request)
        self.assertNotIn(self.authority.secret, raw)
        self.assertNotIn(self.authority.secret.decode(), repr(self.authority))
        for field, value in (("host_id", "other"), ("run_id", "other"),
                             ("session_id", "other"), ("secret", b"z" * 32)):
            with self.subTest(field=field):
                wrong = ClaudeRemoteEnvelope(replace(self.authority, **{field: value}))
                with self.assertRaises(ClaudeRemoteError):
                    wrong.decode(raw, kind="request", now=1001)
        for now in (999, 1060, 2001):
            with self.subTest(now=now), self.assertRaises(ClaudeRemoteError):
                self.codec.decode(raw, kind="request", now=now)
        with self.assertRaises(ClaudeRemoteError):
            self.codec.decode(raw, kind="reply", now=1001)
        changed = json.loads(raw)
        changed["content"]["request"]["input"]["command"] = "git push"
        with self.assertRaises(ClaudeRemoteError):
            self.codec.decode(json.dumps(changed).encode(), kind="request", now=1001)

    def test_strict_bounded_envelopes_and_caller_authority(self):
        raw = self.codec.request(self.request, now=1000)
        body = json.loads(raw)
        for bad in (b"{}", b"[]", b"null", b"\xff", raw[:-1],
                    raw[:-1] + b',"version":1}', raw.replace(b'"version":1', b'"version":NaN'),
                    json.dumps({key: value for key, value in body.items() if key != "mac"}).encode(),
                    b"x" * (64 * 1024 + 1)):
            with self.subTest(bad=bad[:60]), self.assertRaises(ClaudeRemoteError):
                self.codec.decode(bad, kind="request", now=1000)
        for extra in ({"storage": {"dsn": "remote-selected"}}, {"version": True},
                      {"issued_at": 900, "expires_at": 1301}, {"expires_at": 2001}):
            signed = {**body, **extra}
            signed.pop("mac")
            signed["mac"] = self.codec._mac(signed)
            with self.subTest(extra=extra), self.assertRaises(ClaudeRemoteError):
                self.codec.decode(json.dumps(signed).encode(), kind="request", now=1000)
        with self.assertRaises(ClaudeRemoteError):
            ClaudeRemoteEnvelope(None)
        with self.assertRaises(ClaudeRemoteError):
            replace(self.authority, secret=b"short")
        for limit in (True, 0, 1024 * 1024 + 1):
            with self.assertRaises(ValueError):
                ClaudeRemoteEnvelope(self.authority, max_envelope_bytes=limit)
        with self.assertRaises(ClaudeRemoteError):
            ClaudeRemoteEnvelope(self.authority, max_envelope_bytes=100).request(self.request, now=1000)

    def test_invalid_replies_are_refused_before_durable_consumption_or_provider_write(self):
        request = control_request()
        request["request"]["input"] = {"value": 1}
        message = {"type": "control_response", "response": {"subtype": "success", "request_id": "req-1",
                   "response": {"behavior": "allow", "updatedInput": {"value": 1}}}}
        content = {"request_digest": content_digest(request), "message": message}
        valid = self.codec.encode("reply", "req-1", content, now=1000)
        wrong_input = json.loads(json.dumps(message))
        wrong_input["response"]["response"]["updatedInput"] = {"value": True}
        broad_permission = json.loads(json.dumps(message))
        broad_permission["response"]["response"]["updatedPermissions"] = [{"behavior": "allow"}]
        for raw in (b"{}", valid.replace(b'"value":1', b'"value":2'), b"x" * (64 * 1024 + 1),
                    self.codec.encode("reply", "req-1", content, now=900),
                    self.codec.encode("reply", "other-id", content, now=1000),
                    self.codec.encode("reply", "req-1", {**content, "request_digest": "wrong"}, now=1000),
                    self.codec.encode("reply", "req-1", {**content, "message": wrong_input}, now=1000),
                    self.codec.encode("reply", "req-1", {**content, "message": broad_permission}, now=1000)):
            claim, provider = mock.Mock(return_value=True), BytesIO()
            consumer = ClaudeRemoteReplyConsumer(authority=self.authority, consume=claim,
                                                 writer=provider, clock=lambda: 1000)
            with self.subTest(raw=raw[:50]), self.assertRaises(ClaudeRemoteError):
                consumer.forward(raw, request=request)
            claim.assert_not_called()
            self.assertEqual(provider.getvalue(), b"")
        self.assertEqual(self.codec.reply(valid, request=request, now=1000), message)


class RemoteClaudeRelayTest(NativeGraphCase):
    """Real durable bridge, injected byte streams; no listener or provider process."""

    def setUp(self):
        super().setUp()
        self.moment = 1000
        self.authority = ClaudeRemoteAuthority("host-r", "run-r", "session-r", b"s" * 32, 2000)
        self.codec = ClaudeRemoteEnvelope(self.authority)
        self.reader, self.writer = ByteReader(), AmbiguousWriter()
        self.relay = self.make_relay()

    def make_relay(self, **changes):
        options = dict(authority=self.authority, reader=self.reader, writer=self.writer,
                       clock=lambda: self.moment)
        options.update(changes)
        return ClaudeRemoteRelay(self.graph, **options)

    def receive(self, request=None, *, relay=None):
        return (relay or self.relay).receive(self.codec.request(request or control_request(),
                                                               now=self.moment, ttl_seconds=120))

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(self.graph, held["interrupt_id"], choice=choice,
                    actor="owner", answer_id=f"{held['interrupt_id']}:{choice}", now=self.moment,
                    digest=extra.pop("digest", held["digest"]), **extra)

    def replies(self):
        return [self.codec.reply(raw, request=control_request(), now=self.moment)
                for raw in self.writer.getvalue().splitlines()]

    def test_hold_pause_matching_approval_and_duplicate_send_are_single_use(self):
        held = self.receive()
        self.assertEqual(self.receive()["interrupt_id"], held["interrupt_id"])
        self.assertEqual(self.relay.settle(), [])
        self.assertIn("refused", self.answer(held, "approve", digest="wrong"))
        self.assertEqual(self.relay.settle(), [])
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual(self.relay.settle(), [])
        self.assertEqual(self.writer.getvalue(), b"")
        self.answer(held, "resume")
        self.assertEqual(self.relay.settle(), ["req-1"])
        self.assertEqual(self.relay.settle(), [])
        [message] = self.replies()
        self.assertEqual(message["response"]["response"], {
            "behavior": "allow", "updatedInput": {"command": "git status"}})
        self.assertEqual(len(select(self.graph, "Event", kinds=(CONSUMED_EVENT,))), 1)
        self.assertNotIn(self.authority.secret, self.writer.getvalue())

    def test_rejection_and_edit_never_allow_the_original_request(self):
        for choice in ("reject", "edit"):
            request = control_request(f"req-{choice}")
            held = self.receive(request)
            extra = {"arguments": {**held["arguments"], "input": {"command": "git push"}}} if choice == "edit" else {}
            result = self.answer(held, choice, **extra)
            if choice == "edit":
                successor = tool_interrupts.state(self.graph, result["successor"])
                self.assertEqual(successor["status"], "held")
                self.assertNotEqual(successor["digest"], held["digest"])
                self.answer(successor, "approve")
            self.relay.settle()
            reply = self.codec.reply(self.writer.getvalue().splitlines()[-1], request=request, now=self.moment)
            self.assertEqual(reply["response"]["response"]["behavior"], "deny")
        fresh = self.receive(control_request("req-fresh", command="git push"))
        self.assertEqual(fresh["status"], "held")
        self.assertEqual(self.relay.settle(), [])
        self.answer(fresh, "approve")
        self.assertEqual(self.relay.settle(), ["req-fresh"])

    def test_authenticated_argument_change_cancels_previously_approved_call(self):
        held = self.receive()
        self.answer(held, "approve")
        with self.assertRaisesRegex(ClaudeRemoteError, "arguments_changed"):
            self.receive(control_request(command="git push --force"))
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "cancelled")
        self.assertEqual(self.make_relay().settle(), [])
        self.assertEqual(self.writer.getvalue(), b"")

    def test_reconstruction_reopens_durable_outcome_without_replaying_acceptance(self):
        held = self.receive()
        self.relay = self.make_relay()
        self.assertEqual(self.receive()["interrupt_id"], held["interrupt_id"])
        self.answer(held, "approve")
        self.relay.settle()
        self.database.close()
        from agentos.storage.database import Database
        from agentos.storage.project_graph import ProjectGraph
        self.database = Database(self.runtime_dsn)
        self.addCleanup(self.database.close)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.relay = self.make_relay()
        self.assertEqual(self.receive()["status"], "executed")
        self.assertEqual(self.relay.settle(), [])
        self.assertEqual(len(self.replies()), 1)
        for authority in (replace(self.authority, host_id="other-host"),
                          replace(self.authority, secret=b"x" * 32)):
            with self.assertRaisesRegex(ClaudeRemoteError, "authority_mismatch"):
                self.make_relay(authority=authority)

    def test_invalid_requests_never_hold_or_send_even_with_a_queued_approval(self):
        for index in range(7):
            authority = replace(self.authority, session_id=f"invalid-{index}")
            codec = ClaudeRemoteEnvelope(authority)
            valid = codec.request(control_request(), now=self.moment)
            raw = (b"{}", valid.replace(b"git status", b"git push!!"),
                   ClaudeRemoteEnvelope(replace(authority, run_id="other-run")).request(control_request(), now=self.moment),
                   codec.request(control_request(), now=900),
                   codec.encode("request", "req-1", {**control_request(), "storage": "untrusted"}, now=self.moment),
                   codec.encode("request", "different-id", control_request(), now=self.moment),
                   b"x" * (64 * 1024 + 1))[index]
            relay = self.make_relay(authority=authority)
            with self.assertRaises(ClaudeRemoteError):
                relay.receive(raw)
            self.assertEqual(relay.bridge.requests(), [])
        held = self.receive()
        self.answer(held, "approve")
        with self.assertRaises(ClaudeRemoteError):
            self.relay.receive(b"{}")
        self.assertEqual(self.relay.settle(), [])
        self.assertTrue(self.make_relay().closed)
        self.assertEqual(self.writer.getvalue(), b"")

    def test_expired_hold_never_accepts_and_authority_expiry_closes(self):
        held = self.receive()
        self.answer(held, "approve")
        self.moment += 121
        self.relay.settle()
        self.assertEqual(self.replies()[0]["response"]["response"]["behavior"], "deny")
        self.moment = self.authority.expires_at
        with self.assertRaises(ClaudeRemoteError):
            self.relay.settle()
        self.assertTrue(self.relay.closed)

    def test_fragmented_frames_idle_settlement_and_disconnect(self):
        frame = self.codec.request(control_request(), now=self.moment) + b"\n"
        self.reader.chunks.extend(bytes([byte]) for byte in frame)
        while self.reader.chunks:
            self.assertTrue(self.relay.poll())
        [row] = self.relay.bridge.requests()
        held = tool_interrupts.state(self.graph, row["interrupt_id"])
        self.answer(held, "approve")
        self.reader.chunks.append(BlockingIOError())
        self.assertTrue(self.relay.poll())
        self.assertEqual(len(self.replies()), 1)
        self.reader.chunks.append(b"")
        self.assertFalse(self.relay.poll())
        self.assertTrue(self.make_relay().closed)

    def test_disconnect_or_malformed_channel_never_settles_queued_approval(self):
        for index, ending in enumerate((b"", BrokenPipeError(), b"{}\n", b"x" * (64 * 1024 + 1))):
            authority = replace(self.authority, session_id=f"disconnect-{index}")
            reader = ByteReader()
            relay = self.make_relay(authority=authority, reader=reader)
            held = relay.receive(ClaudeRemoteEnvelope(authority).request(control_request(), now=self.moment))
            self.answer(held, "approve")
            reader.chunks.append(ending)
            if ending == b"":
                self.assertFalse(relay.poll())
            else:
                with self.assertRaises((ClaudeRemoteError, BrokenPipeError)):
                    while reader.chunks:
                        relay.poll()
            self.assertEqual(relay.settle(), [])
            self.assertTrue(self.make_relay(authority=authority).closed)
        self.assertEqual(self.writer.getvalue(), b"")

    def test_reply_claim_precedes_ambiguous_writes_and_is_never_replayed(self):
        for failure in ("short", "write", "flush"):
            authority = replace(self.authority, session_id=f"ambiguous-{failure}")
            writer = AmbiguousWriter()
            relay = self.make_relay(authority=authority, writer=writer)
            held = relay.receive(ClaudeRemoteEnvelope(authority).request(control_request(), now=self.moment))
            self.answer(held, "approve")
            writer.failure = failure
            write = writer.write

            def checked(data):
                for kind in (REPLY_EVENT, CONSUMED_EVENT):
                    self.assertEqual(len(select(self.graph, "Event", kinds=(kind,),
                                     payload={"session_id": authority.session_id})), 1)
                return write(data)

            with mock.patch.object(writer, "write", side_effect=checked):
                with self.assertRaisesRegex(ClaudePermissionError, "reply_in_doubt"):
                    relay.settle()
            before = writer.getvalue()
            self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "in_doubt")
            rebuilt = self.make_relay(authority=authority, writer=writer)
            self.assertEqual(rebuilt.settle(), [])
            self.assertEqual(writer.getvalue(), before)

    def test_ambiguous_durable_claim_does_not_forward_or_replay(self):
        held = self.receive()
        self.answer(held, "approve")
        transaction = self.graph.transaction

        @contextmanager
        def ambiguous_commit():
            consumed = False
            with transaction() as tx:
                put = tx.put_node

                def record(kind, payload, *args, **options):
                    nonlocal consumed
                    consumed |= payload.get("kind") == CONSUMED_EVENT
                    return put(kind, payload, *args, **options)

                with mock.patch.object(tx, "put_node", side_effect=record):
                    yield tx
            if consumed:
                raise OSError("commit succeeded but acknowledgement lost")

        with mock.patch.object(self.graph, "transaction", side_effect=ambiguous_commit):
            with self.assertRaises(ClaudePermissionError):
                self.relay.settle()
        self.assertEqual(self.writer.getvalue(), b"")
        self.assertEqual(self.make_relay().settle(), [])

    def consume(self, identity, digest):
        with self.graph.transaction() as tx:
            identity = f"remote-test-consumed:{identity}"
            if tx.get(identity) is not None:
                return False
            tx.put_node("Event", {"kind": "remote.test.consumed", "digest": digest},
                        {"creator": "test"}, node_id=identity)
        return True

    def consumer(self, writer):
        return ClaudeRemoteReplyConsumer(authority=self.authority, consume=self.consume,
                                         writer=writer, clock=lambda: self.moment)

    def test_provider_forwarding_authenticates_and_durably_consumes_once(self):
        held = self.receive()
        self.answer(held, "approve")
        self.relay.settle()
        [raw] = self.writer.getvalue().splitlines()
        provider = BytesIO()
        consumer = self.consumer(provider)
        self.assertTrue(consumer.forward(raw, request=control_request()))
        self.assertFalse(self.consumer(provider).forward(raw, request=control_request()))
        self.assertEqual(json.loads(provider.getvalue()), self.replies()[0])
        self.assertNotIn(b"mac", provider.getvalue())
        self.assertNotIn(self.authority.secret, provider.getvalue())
        with self.assertRaises(ClaudeRemoteError):
            self.consumer(provider).forward(raw, request=control_request(command="git push"))

    def test_provider_ambiguous_forward_never_replays_after_reconstruction(self):
        held = self.receive()
        self.answer(held, "approve")
        self.relay.settle()
        [raw] = self.writer.getvalue().splitlines()
        provider = AmbiguousWriter()
        provider.failure = "flush"
        with self.assertRaises(BrokenPipeError):
            self.consumer(provider).forward(raw, request=control_request())
        before = provider.getvalue()
        self.assertFalse(self.consumer(provider).forward(raw, request=control_request()))
        self.assertEqual(provider.getvalue(), before)


RELAY_SECRET = b"relay-secret-fixture-" + b"k" * 16
WORKER_CLAIM = "remote.worker.consumed"


class CoreChannel:
    """Socket-free core half of the relay byte channel.

    Worker writes feed the real core relay; each worker read first runs the
    owner hook (graph answers, cancel, disconnect), drives the relay, then
    returns the relay's reply bytes, optionally delivered twice.
    """

    def __init__(self, relay):
        self.relay, self.offset, self.pending = relay, 0, bytearray()
        self.owner, self.duplicate, self.eof, self.short = (lambda: None), False, False, False

    def write(self, data):
        self.relay.reader.chunks.append(bytes(data))
        return len(data) - 1 if self.short else len(data)

    def flush(self):
        pass

    def read(self, size):
        self.owner()
        if self.eof:
            return b""
        self.relay.poll()
        while self.relay.reader.chunks and not self.relay.closed:
            self.relay.poll()
        data = self.relay.writer.getvalue()[self.offset:]
        self.offset += len(data)
        self.pending.extend(data + data if self.duplicate else data)
        chunk = bytes(self.pending[:size])
        del self.pending[:size]
        return chunk or None


class RemoteClaudeProcessTest(ClaudeProcessFixture):
    """Real synthetic children through the shared remote launch boundary and core relay."""

    def setUp(self):
        super().setUp()
        self.engine_dir = self.context.run_dir
        self.authority = ClaudeRemoteAuthority(
            "host-r", self.launch.run_id, self.launch.session_id, RELAY_SECRET, time.time() + 600)
        self.channel = CoreChannel(self.core_relay())
        self.binding = ClaudeRemoteProcessBinding(
            self.launch, self.authority, self.channel, self.channel, self.consume)

    def core_relay(self, reader=None, writer=None):
        return ClaudeRemoteRelay(self.graph, authority=self.authority,
                                 reader=reader or ByteReader(), writer=writer or BytesIO())

    def consume(self, identity, digest):
        """The worker's durable claim store, retained across reconstruction."""
        with self.graph.transaction() as tx:
            node_id = f"remote-worker-consumed:{identity}"
            if tx.get(node_id) is not None:
                return False
            tx.put_node("Event", {"kind": WORKER_CLAIM, "digest": digest},
                        {"creator": "test"}, node_id=node_id)
        return True

    def relayed(self, mode="normal", owner=None, *, binding=None, request=(), environment=(),
                prepared=None):
        from agentos.runner import remote
        if owner is not None:
            self.channel.owner = owner
        request = {"run_id": self.launch.run_id, "engine": "claude", "prompt": "Inspect λ",
                   "timeout_seconds": 5, **dict(request)}
        environment = {**self.prepared.environment, "FIXTURE_MODE": mode,
                       "TMPDIR": str(self.root), **dict(environment)}
        if getattr(self, "mission_entry", False):
            return self.mission_outcome(request, environment)
        return remote._launch_prepared_engine(
            request, self.engine_dir, self.root, prepared or self.prepared, environment,
            claude_relay=binding or self.binding).outcome()

    def mission_outcome(self, request, environment):
        from agentos.runner import remote
        run_dir = self.root / "mission-run"
        run_dir.mkdir()
        self.engine_dir = run_dir / "engine"
        request = {**request, "run_dir": str(run_dir), "worktree_path": str(self.root),
                   "repository_path": str(self.root), "branch": "agentos/mission-fixture",
                   "base_branch": "main", "base_commit": "a" * 40, "origin": "fixture",
                   "writable_paths": [], "limits": {}, "network": False,
                   "claude_permission": {key: getattr(self.authority, key) for key in (
                       "host_id", "run_id", "session_id", "expires_at")}}
        path = run_dir / "launch.json"
        path.write_text(json.dumps(request))
        self.channel.consume = self.consume
        capability = sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")
        with mock.patch.object(remote, "_adapter_registry", return_value={"claude": mock.Mock(
                    return_value=self.adapter, credential_environment_keys=self.adapter.credential_environment_keys)}), \
                mock.patch.object(self.adapter, "environment", return_value=environment), \
                mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=capability), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.root / "synthetic-sandbox-exec")), \
                mock.patch("agentos.runner.engine_credentials.worker_home", return_value=None):
            self.assertEqual(remote.supervise(path, claude_authority=self.authority,
                                             claude_control=self.channel), 0)
        return json.loads((run_dir / "outcome").read_text())

    def cancel(self):
        directory = self.engine_dir.parent if getattr(self, "mission_entry", False) else self.root
        (directory / "control").write_text(json.dumps({"action": "cancel"}))

    def test_mission_entry_held_paused_and_approved_once(self):
        self.mission_entry = True
        self.test_held_and_paused_calls_wait_then_approval_executes_once()

    def test_mission_entry_rejection_executes_nothing(self):
        self.mission_entry = True
        self.test_rejected_call_executes_nothing()

    def test_mission_entry_edits_need_fresh_approval(self):
        self.mission_entry = True
        self.test_edit_denies_original_and_fresh_request_needs_new_approval()

    def test_mission_entry_cancellation_reaps_group(self):
        self.mission_entry = True
        self.test_cancel_while_held_reaps_group_and_descendant()

    def stdio(self, name):
        return (self.engine_dir / name).read_bytes()

    def assert_reaped_without_secret(self, outcome=None):
        identity = json.loads((self.root / "identity").read_text())
        if outcome is not None:
            self.assertEqual(outcome["provider_pid"], identity["pid"])
            self.assertIs(outcome["provider_group_dead"], True)
        self.assertEqual((identity["pgid"], identity["sid"]), (identity["pid"], identity["pid"]))
        with self.assertRaises(ProcessLookupError):
            os.killpg(identity["pgid"], 0)
        self.assertIn(b"ordinary \xce\xbb\r\n", self.stdio("stdout"))
        self.assertIn(b"stderr diagnostic\n", self.stdio("stderr"))
        exposed = b"".join([self.stdio("stdout"), self.stdio("stderr"),
                            *(path.read_bytes() for path in self.root.iterdir() if path.is_file()),
                            str([row.payload for row in select(self.graph, "Event")]).encode()])
        for form in (RELAY_SECRET, RELAY_SECRET.hex().encode()):
            self.assertNotIn(form, exposed)

    def test_mission_entry_deadline_reaps_term_ignoring_child(self):
        self.mission_entry = True
        self.test_deadline_while_paused_escalates_and_reaps_term_ignoring_child()

    def test_mission_entry_duplicate_and_disconnect_never_replay(self):
        self.mission_entry = True
        self.channel.duplicate = True
        outcome = self.relayed("duplicate", self.approve)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual(len(self.lines("responses")), 1)
        self.assert_reaped_without_secret(outcome)
        self.channel.eof = True
        self.channel.relay.close("eof")
        self.assertEqual(self.channel.relay.settle(), [])
        self.assertEqual(self.lines("executions"), [{"command": "original"}])

    def test_mission_entry_disconnect_reaps_without_execution(self):
        self.mission_entry = True
        def disconnect():
            if self.held():
                self.channel.eof = True
        outcome = self.relayed(owner=disconnect)
        self.assertEqual(outcome["status"], "engine_execution_failed")
        self.assertIn("relay_disconnected", outcome["failure"]["detail"])
        self.assertIs(outcome["provider_group_dead"], True)
        [held] = self.held()
        self.answer(held, "approve")
        self.assertEqual(self.lines("executions"), [])
        self.assert_reaped_without_secret()

    def test_held_and_paused_calls_wait_then_approval_executes_once(self):
        observations = []

        def owner():
            rows = self.held()
            if not rows:
                return
            held = rows[0]
            if len(observations) < 3:
                self.assertEqual((held["status"], self.lines("executions")), ("held", []))
            elif len(observations) == 3:
                self.answer(held, "approve")
                self.answer(held, "pause")
            elif len(observations) < 7:
                self.assertEqual((held["status"], self.lines("executions")), ("paused", []))
            elif len(observations) == 7:
                self.answer(held, "resume")
            observations.append(held["status"])

        outcome = self.relayed(owner=owner)
        self.assertEqual((outcome["status"], outcome["provider_exit_code"], outcome["reasons"]),
                         ("succeeded", 0, []))
        self.assertGreaterEqual(len(observations), 8)
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        [response] = self.lines("responses")
        self.assertEqual(set(response), {"type", "response"})
        self.assertEqual(self.held()[0]["status"], "executed")
        self.assertEqual(len(select(self.graph, "Event", kinds=(CONSUMED_EVENT,))), 1)
        # One launch claim and one reply claim on the worker.
        self.assertEqual(len(select(self.graph, "Event", kinds=(WORKER_CLAIM,))), 2)
        self.assertEqual(self.lines("prompt.json")[0]["message"]["content"], "Inspect λ")
        self.assertTrue(self.stdio("stdout").endswith(b"trailing diagnostic"))
        self.assert_reaped_without_secret(outcome)

    def test_rejected_call_executes_nothing(self):
        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")

        outcome = self.relayed(owner=reject)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual([row["response"]["response"]["behavior"] for row in self.lines("responses")],
                         ["deny"])
        self.assert_reaped_without_secret(outcome)

    def test_edit_denies_original_and_fresh_request_needs_new_approval(self):
        fresh_waits = []

        def owner():
            for held in self.held():
                if held["status"] != "held":
                    continue
                args = held["arguments"]
                if args["request_id"] == "req-1" and args["input"]["command"] == "original":
                    successor = self.answer(held, "edit", arguments={**args, "input": {"command": "edited"}})
                    self.answer(tool_interrupts.state(self.graph, successor["successor"]), "approve")
                elif args["request_id"] == "req-2":
                    self.assertEqual(self.lines("executions"), [])
                    fresh_waits.append(held["interrupt_id"])
                    if len(fresh_waits) == 4:
                        self.answer(held, "approve")

        outcome = self.relayed("edit", owner)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(len(fresh_waits), 4)
        self.assertEqual(self.lines("executions"), [{"command": "edited"}])
        self.assertEqual([row["response"]["response"]["behavior"] for row in self.lines("responses")],
                         ["deny", "allow"])
        self.assert_reaped_without_secret(outcome)

    def test_duplicate_delivery_and_reconstruction_never_replay_acceptance(self):
        rebuilt = []

        def owner():
            self.approve()
            if self.channel.relay.writer.getvalue() and not rebuilt:
                # The core restarts after its reply over the same byte channel.
                old = self.channel.relay
                self.channel.relay = self.core_relay(old.reader, old.writer)
                rebuilt.append(True)

        forwarded, forward = [], ClaudeRemoteReplyConsumer.forward

        def record(consumer, raw, *, request):
            forwarded.append(forward(consumer, raw, request=request))
            return forwarded[-1]

        self.channel.duplicate = True
        with mock.patch.object(ClaudeRemoteReplyConsumer, "forward", record):
            outcome = self.relayed("duplicate", owner)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(rebuilt, [True])
        # The duplicated delivery reached the worker and was refused durably.
        self.assertEqual(forwarded, [True, False])
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual(len(self.lines("responses")), 1)
        self.assertEqual(len(select(self.graph, "Event", kinds=(REPLY_EVENT,))), 1)
        self.assertEqual(len(select(self.graph, "Event", kinds=(CONSUMED_EVENT,))), 1)
        [raw] = self.channel.relay.writer.getvalue().splitlines()
        provider = BytesIO()
        reconstructed = ClaudeRemoteReplyConsumer(authority=self.authority, consume=self.consume,
                                                  writer=provider)
        request = {"type": "control_request", "request_id": "req-1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "original"},
            "tool_use_id": "tool-1"}}
        self.assertFalse(reconstructed.forward(raw, request=request))
        self.assertEqual(provider.getvalue(), b"")
        self.assert_reaped_without_secret(outcome)
        with mock.patch("agentos.runner.claude_remote_process._start_provider") as spawn:
            with self.assertRaisesRegex(ClaudeRemoteProcessError, "session_already_used"):
                self.relayed()
            spawn.assert_not_called()

    def test_core_disconnect_reaps_child_and_session_never_relaunches(self):
        def owner():
            if self.held():
                self.channel.eof = True

        with self.assertRaisesRegex(ClaudeRemoteProcessError, "relay_disconnected") as caught:
            self.relayed(owner=owner)
        self.assertNotIn(RELAY_SECRET.decode(), str(caught.exception))
        [held] = self.held()
        self.answer(held, "approve")
        self.assertEqual(self.lines("executions"), [])
        self.assert_reaped_without_secret()
        with mock.patch("agentos.runner.claude_remote_process._start_provider") as spawn:
            with self.assertRaisesRegex(ClaudeRemoteProcessError, "session_already_used"):
                self.relayed()
            spawn.assert_not_called()

    def test_ambiguous_child_write_is_consumed_first_and_never_replayed(self):
        with self.assertRaisesRegex(ClaudeRemoteProcessError, "transport_failed") as caught:
            self.relayed("broken_stdin", self.approve)
        self.assertNotIn(RELAY_SECRET.decode(), str(caught.exception))
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(len(select(self.graph, "Event", kinds=(WORKER_CLAIM,))), 2)
        [raw] = self.channel.relay.writer.getvalue().splitlines()
        request = {"type": "control_request", "request_id": "req-1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "original"},
            "tool_use_id": "tool-1"}}
        provider = BytesIO()
        self.assertFalse(ClaudeRemoteReplyConsumer(
            authority=self.authority, consume=self.consume, writer=provider).forward(raw, request=request))
        self.assertEqual(provider.getvalue(), b"")
        self.assert_reaped_without_secret()

    def test_ambiguous_core_write_reaps_without_release(self):
        self.channel.short = True
        with self.assertRaisesRegex(ClaudeRemoteProcessError, "transport_failed"):
            self.relayed(owner=self.approve)
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(select(self.graph, "Event", kinds=(REPLY_EVENT,)), [])
        self.assert_reaped_without_secret()

    def test_malformed_child_frame_reaps_without_releasing_call(self):
        with self.assertRaisesRegex(ClaudeRemoteProcessError, "invalid_frame"):
            self.relayed("malformed", self.approve)
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(select(self.graph, "Event", kinds=(CONSUMED_EVENT,)), [])
        self.assert_reaped_without_secret()

    def test_cancel_while_held_reaps_group_and_descendant(self):
        def owner():
            if self.held():
                self.cancel()

        outcome = self.relayed("descendant", owner)
        self.assertEqual((outcome["status"], outcome["reasons"]), ("cancelled", ["runtime.cancelled"]))
        self.assertEqual(self.lines("executions"), [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "descendant").read_text()), 0)
        self.assert_reaped_without_secret(outcome)

    def test_deadline_while_paused_escalates_and_reaps_term_ignoring_child(self):
        def pause():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "approve")
                    self.answer(held, "pause")

        started = time.monotonic()
        outcome = self.relayed("ignore_term", pause, request={"timeout_seconds": 1})
        self.assertEqual((outcome["status"], outcome["provider_exit_code"]),
                         ("timed_out", -signal.SIGKILL))
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(self.held()[0]["status"], "paused")
        self.assertEqual(self.lines("executions"), [])
        self.assert_reaped_without_secret(outcome)

    def test_prepared_sandbox_environment_and_credentials_reach_child(self):
        with mock.patch.dict(os.environ, {"AMBIENT_RUNNER_SETTING": "must-not-inherit"}):
            outcome = self.relayed(owner=self.approve)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual((self.root / "sandbox-ran").read_text(), str(self.context.run_dir / "sandbox.sbpl"))
        identity = json.loads((self.root / "identity").read_text())
        self.assertEqual(identity["cwd"], str(self.root.resolve()))
        self.assertEqual(identity["state_root"], str(self.context.run_dir / "state-root"))
        self.assertIsNone(identity["bytecode"])
        guard, _, path = identity["path"].partition(":")
        self.assertIn("agentos-git-guard-", guard)
        self.assertEqual(path, sandbox.LAUNCH_PATH)
        self.assertEqual(identity["credential"], "disposable-fixture-token")
        self.assertIsNone(identity["ambient"])
        self.assertIsNone(identity["graph_authority"])
        self.assertNotIn("disposable-fixture-token", str([node.payload for node in select(self.graph, "Event")]))
        self.assert_reaped_without_secret(outcome)

    def test_missing_expired_or_mismatched_authority_refuses_before_spawn(self):
        def bound(**changes):
            return replace(self.binding, **changes)

        authority = self.authority
        ordinary_context = replace(self.context, run_dir=self.root / "ordinary")
        ordinary_context.run_dir.mkdir()
        ordinary = self.prepare(ordinary_context, method="prepare_run")
        cases = [
            (dict(binding=bound(authority=None)), "authority_missing"),
            (dict(binding=bound(authority=True)), "authority_missing"),
            (dict(binding=bound(launch=None)), "launch_missing"),
            (dict(binding=bound(authority=replace(authority, expires_at=time.time() - 1))),
             "authority_expired"),
            (dict(binding=bound(authority=replace(authority, run_id="foreign-run"))), "authority_mismatched"),
            (dict(binding=bound(authority=replace(authority, session_id=str(uuid4())))),
             "authority_mismatched"),
            (dict(request={"run_id": "foreign-run"}), "authority_mismatched"),
            (dict(binding=bound(launch=replace(self.launch, argv=tuple(
                arg for arg in self.launch.argv if arg != "--permission-prompt-tool")))),
             "launch_not_permission"),
            (dict(prepared=ordinary), "launch_not_prepared"),
            (dict(binding=bound(consume=None)), "transport_invalid"),
            (dict(binding=bound(reader=object())), "transport_invalid"),
            (dict(environment={"RELAY": RELAY_SECRET.hex()}), "secret_in_provider_input"),
            (dict(request={"prompt": "use " + RELAY_SECRET.decode()}), "secret_in_provider_input"),
            (dict(request={"engine": "codex"}), "claude_relay_engine_mismatch"),
            (dict(environment={AUTHORITY_KEY: "graph-authority"}), "authority_reserved"),
        ]
        with mock.patch("agentos.runner.claude_remote_process._start_provider") as spawn, \
                mock.patch("agentos.runner.egress.start_cell") as cell:
            for index, (options, code) in enumerate(cases):
                with self.subTest(case=index), self.assertRaisesRegex(
                        (ClaudeProcessError, ValueError), code) as caught:
                    self.relayed(**options)
                self.assertNotIn(RELAY_SECRET.decode(), str(caught.exception))
                self.assertNotIn(RELAY_SECRET.hex(), str(caught.exception))
            spawn.assert_not_called()
            cell.assert_not_called()
        self.assertFalse((self.root / "identity").exists())
        self.assertEqual(select(self.graph, "Event", kinds=(WORKER_CLAIM,)), [])
        self.assertEqual(select(self.graph, "Event", kinds=(f"{tool_interrupts.KIND}.held",)), [])


if __name__ == "__main__": unittest.main()
