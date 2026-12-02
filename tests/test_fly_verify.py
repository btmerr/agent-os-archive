"""Guarded verification on a disposable Fly check cell (agentos/runner/fly_verify.py)."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest import mock

from agentos.runner import check_cell_isolation as isolation, fly_verify, verify as verify_mod
from tests.support import wait_until
from agentos.runner.fly_exec import _READ_PROGRAM, repository_bundle
from agentos.errors import ServiceError
from agentos.ids import content_digest

RUN_USER = fly_verify.CELL_RUN_USER
CELL_OUTPUT = b"cell output\n"
CELL_IMAGE = "i@sha256:" + "a" * 64
OPERATION_ID = "sha256:" + "b" * 64
MOCK_NETWORK_RULES = "root-installed test nft policy\n"


def network_fact(parent):
    return {'mechanism': 'nftables-uid', 'scope': 'outbound-ip',
            'generation': [parent['pid'], parent['starttime']],
            'rules_sha256': hashlib.sha256(MOCK_NETWORK_RULES.encode()).hexdigest(), 'retired': True}


def passing_credential_probe():
    paths, variables = fly_verify._credential_probe_targets()
    return {"passed": True, "checked": dict.fromkeys((*paths, *variables), "unreadable")}


def read_credentials_as_current_user(paths):
    readable = []
    for index, path in enumerate(paths):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        os.close(descriptor)
        readable.append(index)
    return readable


def git(cwd, *args):
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(cwd),
           "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    if os.environ.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          check=True, capture_output=True, text=True).stdout.strip()


@contextmanager
def real_data_untouched():
    """Keep _setup's ownership step off the real /data; yield the calls it made.

    A check cell runs these tests as an unprivileged user from temp folders
    under /data, so _setup's real os.chown('/data', 0, 0) failed and Builds
    01M70V0XNY and 01M70Y72PT could not pass verification (2026-11-09).
    test_cell_setup_secures_only_its_ephemeral_data_ancestor proves the step.
    """
    calls, real_chown, real_chmod = [], os.chown, os.chmod

    def guard(real, name):
        def call(path, *args, **kwargs):
            if os.fspath(path) == '/data':
                calls.append((name, *args))
                return None
            return real(path, *args, **kwargs)
        return call
    with mock.patch('os.chown', guard(real_chown, 'chown')), mock.patch('os.chmod', guard(real_chmod, 'chmod')):
        yield calls


def committed_repository(case):
    """A temporary git repository with one commit: ``(tmp, repo, head)``."""
    directory = tempfile.TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    tmp = Path(directory.name).resolve()
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "base")
    return tmp, repo, git(repo, "rev-parse", "HEAD")


def fake_proc(root: Path, pid: int, starttime: int, boot_id: str = "boot-1") -> Path:
    """A /proc stand-in holding one process's stat line and the boot id."""
    (root / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
    (root / "sys/kernel/random/boot_id").write_text(boot_id + "\n")
    (root / str(pid)).mkdir(exist_ok=True)
    fields = ["S", "1", str(pid), str(pid), "0", "-1", "4194560"] + ["0"] * 12 + [str(starttime), "0"]
    (root / str(pid) / "stat").write_text(f"{pid} (python3 -I) " + " ".join(fields) + "\n")
    return root


class FakeOperation:
    """Shared durable records across runner instances; native tests prove the DB adapter."""

    def __init__(self, head, records=None):
        self.bound = {"head_commit": head, "scope": ["fixture-workspace", "fixture-project"], "run": "fixture-run"}
        self.operation_id = content_digest(self.bound)
        self.records = {} if records is None else records
        self.authority_checks = 0

    def command_id(self, key):
        return content_digest({"operation": self.operation_id, "command": key})

    def lookup(self, kind, *, command_key=None):
        return self.records.get((kind, command_key))

    def record(self, kind, data, *, command_key=None):
        existing = self.lookup(kind, command_key=command_key)
        if existing is not None:
            if existing.payload["data"] != data:
                raise ServiceError("verification.operation_record_conflict")
            return existing
        if kind == "verification.operation.cleanup":
            machine = self.lookup("verification.operation.machine")
            if (self.lookup("verification.operation.result") is None or machine is None
                    or data.get("machine_id") != machine.payload["data"]["machine_id"]
                    or data.get("confirmed_absent") is not True):
                raise ServiceError("verification.operation_cleanup_unconfirmed")
        if kind == "verification.command.result" and self.lookup("verification.command.dispatch", command_key=command_key) is None:
            raise ServiceError("verification.operation_intent_required")
        record = SimpleNamespace(id=str(len(self.records)), payload={"data": copy.deepcopy(data),
            "operation_id": self.operation_id, "binding": copy.deepcopy(self.bound), "command_key": command_key})
        self.records[kind, command_key] = record
        return record

    def require_execution_authority(self):
        self.authority_checks += 1
        if self.lookup("verification.operation.intent") is None:
            raise ServiceError("verification.operation_intent_required")

    def record_machine(self, payload):
        return self.record("verification.operation.machine", payload)

    def record_cleanup(self, payload):
        return self.record("verification.operation.cleanup", payload)

    def require_collection_authority(self):
        self.require_execution_authority()

    def claim_dispatch(self, *, command_key=None):
        kind = "verification.operation.dispatch" if command_key is None else "verification.command.dispatch"
        existing = self.lookup(kind, command_key=command_key)
        if existing is not None:
            return existing, False
        self.require_execution_authority()
        if command_key is not None:
            if self.lookup("verification.command.intent", command_key=command_key) is None:
                raise ServiceError("verification.operation_intent_required")
            if self.lookup("verification.operation.result") or self.lookup("verification.operation.cleanup"):
                raise ServiceError("verification.operation_terminal")
            if any(prior_kind == "verification.command.dispatch" and
                   self.lookup("verification.command.result", command_key=key) is None for prior_kind, key in self.records):
                raise ServiceError("verification.operation_prior_command_unknown")
        return self.record(kind, {}, command_key=command_key), True


class FakeTransport:
    """Records the Machines API calls a check cell makes; answers like a trusted cell parent.

    Each pushed request becomes a terminal record bound to its command id and
    bytes, exactly as ``fly_verify.main`` writes one; ``shape`` may edit it.
    """

    def __init__(self, shape=None, *, command_exit=0, output=CELL_OUTPUT):
        self.calls, self.pushed, self.execs, self.launched = [], [], [], []
        self.shape, self.command_exit, self.output = shape, command_exit, output
        self.machines, self.staged, self.commands = {}, {}, {}
        self.deadlines, self.reads, self.polls = [], [], []
        self.operation = None
        self.census = None
        self.lose_create_response = self.lose_start_response = self.fail_poll_once = False
        self.delete_unknown = self.delete_leaves_machine = False
        self.running_polls = 0
        self.lost_polls = 0
        self.lost_detail = 'Machines API 412: {"error":"exec request failed: No child process (os error 10)"}'
        # call kind -> [(when, detail[, code])]: Fly loses the answer before or after the call's effect.
        self.faults = {}
        self.raw_response = None

    def _fault(self, kind, when):
        queue = self.faults.get(kind)
        if queue and queue[0][0] == when:
            from agentos.runner.remote import RemoteError, TransportFailure
            _, detail, *code = queue.pop(0)
            raise RemoteError(TransportFailure.refused(
                code=code[0] if code else "fly_exec.api_failed", host="fly-check-cell",
                leg="transfer", detail=detail))

    def _api(self, host):
        return self

    def raw(self, method, path):
        self.calls.append((method, path, None))
        if self.raw_response is not None:
            return self.raw_response
        row = self.machines.get(path.rsplit("/", 1)[1])
        return (200, json.dumps(row).encode()) if row is not None else (404, b"not found")

    @contextmanager
    def deadline(self, host, seconds, code="t", leg="transfer"):
        self.deadlines.append((seconds, code, leg))
        yield

    def remaining(self, maximum=60):
        return maximum

    def _call(self, host, method, path, payload=None, **kwargs):
        self.calls.append((method, path, payload))
        if method == "POST":
            assert self.operation.lookup("verification.operation.intent") is not None
            assert self.operation.lookup("verification.operation.dispatch") is not None
            identity = f"cell{sum(call[0] == 'POST' for call in self.calls):04}"
            self.machines[identity] = {"id": identity, "config": copy.deepcopy(payload["config"])}
            if self.lose_create_response:
                self.lose_create_response = False
                raise RuntimeError("create response lost after provider accepted it")
            return copy.deepcopy(self.machines[identity])
        if method == "GET" and path == "/machines":
            return copy.deepcopy(list(self.machines.values()) if self.census is None else self.census)
        identity = path.split("/")[2].split("?")[0]
        if method == "GET":
            return copy.deepcopy(self.machines.get(identity, {}))  # allowed 404
        if method == "DELETE":
            assert self.operation.lookup("verification.operation.result") is not None
            if self.delete_unknown:
                raise RuntimeError("delete outcome unknown")
            if not self.delete_leaves_machine:
                self.machines.pop(identity, None)
            return {}
        raise AssertionError((method, path))

    def _wait_state(self, host, machine, wanted):
        self.calls.append(("WAIT", machine, wanted))

    def push_bytes(self, host, machine, data, *, path=None, timeout=600, leg="transfer"):
        self._fault("bundle" if path else "push", "before")
        self.pushed.append(data)
        target = path or f"/tmp/agentos-stage-{len(self.pushed)}"
        self.staged[target] = data
        self._fault("bundle" if path else "push", "after")
        return target

    def terminal(self, command_id):
        encoded = self.commands[command_id]
        request = json.loads(encoded)
        record = {"schema": fly_verify.CELL_TERMINAL_SCHEMA, "protocol": fly_verify.CELL_PROTOCOL,
                  "command_id": request["command_id"], "action": request["action"],
                  "operation_id": request["operation_id"], "image": request["image"], "descendants_collected": True,
                  "request_sha256": hashlib.sha256(encoded).hexdigest(),
                  "parent": {"pid": 77, "starttime": 1234, "boot_id": "boot-1"},
                  "started_at": 1.0, "ended_at": 2.0, "collector": {"exit_code": 0, "error": None},
                  "run_user": None, "command": None, "result": None, "output": None}
        if request["action"] == "setup":
            record["result"] = {"worktree": request["worktree"]}
        else:
            out = Path(request["output_root"])
            digest, size = hashlib.sha256(self.output).hexdigest(), len(self.output)
            paths = {stream: str(out / f"verify-{command_id}.{stream}") for stream in ("stdout", "stderr")}
            record["result"] = {
                "argv": request["argv"], "exit_code": self.command_exit, "duration_ms": 5, "timed_out": False,
                "stdout_path": paths["stdout"], "stderr_path": paths["stderr"], "stdout_tail": "ok",
                "stderr_tail": "", "base_commit": request["head_commit"], "head_commit": request["head_commit"],
                "manifest_digest": request["manifest_digest"], "manifest": request["manifest"],
                "containment": {"provider": "machine-cell", "run_user": dict(RUN_USER)},
                "receipt": {"schema": "x"}}
            record["run_user"] = dict(RUN_USER)
            record["credential_probe"] = passing_credential_probe()
            record['network_enforcement'] = network_fact(record['parent'])
            record["command"] = {"exit_code": self.command_exit, "timed_out": False, "duration_ms": 5,
                                 "expected_duration_seconds": request["timeout_seconds"],
                                 "duration_policy": "observed-never-killed", "lifecycle": {}}
            record["output"] = {stream: {"path": paths[stream], "sha256": digest, "size": size}
                                for stream in paths}
        return self.shape(record) if self.shape else record

    def _exec(self, host, machine, command, **kwargs):
        self.execs.append(list(command))
        if command[:4] == ["python3", "-I", "-B", "-c"] and command[4] == fly_verify._START_PROGRAM:
            command_id = command[7]
            self._fault("start", "before")
            if command_id in self.commands:
                return {"exit_code": 75, "stdout": "", "stderr": "already claimed"}
            self.commands[command_id] = self.staged[command[6]]
            self.launched.append(command_id)
            self._fault("start", "after")
            if command[5] == "run" and self.lose_start_response:
                self.lose_start_response = False
                raise RuntimeError("command submission response lost")
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if command[:6] == ["python3", "-I", "-B", "-m", "agentos.runner.fly_verify", "wait"]:
            self.polls.append((list(command), kwargs))
            request = json.loads(self.commands[command[6]])
            if request["action"] == "run":
                if self.lost_polls:
                    self.lost_polls -= 1
                    from agentos.runner.remote import RemoteError, TransportFailure
                    raise RemoteError(TransportFailure.refused(
                        code="fly_exec.api_failed", host="fly-check-cell", leg="transfer",
                        detail=self.lost_detail))
                if self.fail_poll_once:
                    self.fail_poll_once = False
                    raise RuntimeError("bounded observation unavailable")
                if self.running_polls:
                    self.running_polls -= 1
                    return {"exit_code": 0, "stdout": json.dumps({"running": True}), "stderr": ""}
            return {"exit_code": 0, "stdout": json.dumps(self.terminal(command[6])), "stderr": ""}
        raise AssertionError(command)

    def _checked(self, host, machine, command, **kwargs):
        assert command[:5] == ["python3", "-I", "-B", "-c", _READ_PROGRAM]
        self.reads.append(list(command))
        self._fault("read", "before")
        start, count = int(command[6]), int(command[7])
        return {"exit_code": 0, "stdout": base64.b64encode(self.output[start:start + count]).decode()}


def runner_for(case, transport, *, out=None, operation=None):
    operation = operation or FakeOperation(case.head)
    transport.operation = operation
    return fly_verify.FlyVerificationRunner(
        output_root=out or case.tmp / "out", worktree=str(case.repo), repository_root=str(case.repo),
        state_root=case.tmp, app="agentos-check-cell", transport=transport, image=CELL_IMAGE, operation=operation)


class CellReceiptTest(unittest.TestCase):
    """The core accepts a check cell's receipt by binding and tamper-evidence, not by re-deriving the cell."""

    def setUp(self):
        self.tmp, self.repo, self.head = committed_repository(self)
        self.argv = ["grep", "-q", "base", "README.md"]

    def receipt(self, **overrides):
        containment = {"provider": "machine-cell", "applied": True, "os_enforced": True, "boundary": "machine",
                       "candidate_unchanged": True, "git_metadata_unchanged": True, "network": "denied",
                       "run_user": dict(RUN_USER)}
        binding = {"cwd": self.repo.as_posix(), "argv": self.argv, "base_commit": self.head,
                   "head_commit": self.head, "clean_before": True, "clean_after": True,
                   "timeout_seconds": 600.0, "network": "denied",
                   "manifest_digest": verify_mod._generated_manifest_digest(self.repo, self.head, self.head),
                   "containment": containment}
        binding.update(overrides)
        return {"schema": verify_mod.VERIFICATION_RECEIPT_SCHEMA, "binding": binding,
                "binding_digest": verify_mod._receipt_digest(binding),
                "result": {"passed": True, "exit_code": 0, "timed_out": False, "duration_ms": 3, "output_digest": "x"},
                "output": {"stdout": "", "stderr": ""}}

    def validate(self, receipt):
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("unavailable", False)):
            return verify_mod.validate_verification_receipt(
                receipt, cwd=self.repo, argv=self.argv, base_commit=self.head, head_commit=self.head,
                evidence_root=self.repo)

    def test_a_bound_untampered_cell_receipt_is_accepted(self):
        self.assertTrue(self.validate(self.receipt()))

    def test_tampering_a_changed_candidate_or_a_weak_boundary_is_refused(self):
        tampered = self.receipt()
        tampered["binding"]["argv"] = ["true"]
        self.assertFalse(self.validate(tampered))
        self.assertFalse(self.validate(self.receipt(head_commit="0" * 40)))
        weak = self.receipt()
        weak["binding"]["containment"]["applied"] = False
        weak["binding_digest"] = verify_mod._receipt_digest(weak["binding"])
        self.assertFalse(self.validate(weak))
        (self.repo / "README.md").write_text("dirty\n")
        self.assertFalse(self.validate(self.receipt()))

    def test_a_success_not_launched_by_the_trusted_parent_as_the_run_user_is_refused(self):
        # A forged terminal success recomputes the public binding digest freely;
        # what it cannot supply is the trusted parent's applied run user.
        for run_user in (None, {**RUN_USER, "uid": 0}, {**RUN_USER, "groups": [0]},
                         {**RUN_USER, "no_new_privs": False}, {"uid": 10001}):
            with self.subTest(run_user=run_user):
                forged = self.receipt()
                forged["binding"]["containment"]["run_user"] = run_user
                forged["binding_digest"] = verify_mod._receipt_digest(forged["binding"])
                self.assertFalse(self.validate(forged))
        helper_era = self.receipt()
        del helper_era["binding"]["containment"]["run_user"]
        helper_era["binding_digest"] = verify_mod._receipt_digest(helper_era["binding"])
        self.assertFalse(self.validate(helper_era), "a receipt from the pre-protocol unprivileged helper")

    def test_a_host_with_its_own_cell_boundary_still_rederives(self):
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("machine-cell", True)), \
                mock.patch.object(verify_mod, "_validate_compact_verification_receipt", return_value=True) as compact:
            self.assertTrue(verify_mod.validate_verification_receipt(
                self.receipt(), cwd=self.repo, argv=self.argv, base_commit=self.head, head_commit=self.head,
                evidence_root=self.repo))
        compact.assert_called_once()


class TrustedParentRunnerTest(unittest.TestCase):
    """VerificationRunner under a privileged trusted parent: the drop is applied at the
    inner launch, recorded from what was applied, and re-derivable on the cell."""

    def setUp(self):
        # Match the trusted setup's 022 umask and root-owned traversable paths.
        previous = os.umask(0o022)
        try:
            self.tmp, self.repo, self.head = committed_repository(self)
            (self.tmp / "out").mkdir()
        finally:
            os.umask(previous)
        self.argv = ["/bin/sh", "-c", "printf cell-ok"]

    def observe(self, applied):
        """Run the real runner in machine-cell mode with the launch result's run user forced."""
        real = verify_mod._run_contained_process
        launches = []
        # Faking Linux counts none of this host's processes, so a Mac already
        # past the 1024-process allowance could not fork (2026-11-04).
        in_use = verify_mod._uid_process_count()

        def launch(command, **kwargs):
            launches.append((list(command), dict(kwargs)))
            kwargs.pop("run_user", None)
            return real(command, **kwargs)._replace(run_user=applied)
        with mock.patch.object(verify_mod.sys, "platform", "linux"), \
                mock.patch.object(verify_mod, "_uid_process_count", return_value=in_use), \
                mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell"}), \
                mock.patch.object(verify_mod, "_run_contained_process", side_effect=launch), \
                mock.patch.object(verify_mod, "_grant_scratch") as grant:
            runner = verify_mod.VerificationRunner(output_root=self.tmp / "out", run_user=RUN_USER)
            observation = runner.run(argv=self.argv, cwd=self.repo, base_commit=self.head,
                                     head_commit=self.head, manifest_digest="d", manifest={}, timeout_seconds=5)
        return observation, launches, grant

    def validate_on_core(self, receipt, argv=None, timeout_seconds=5):
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("unavailable", False)):
            return verify_mod.validate_verification_receipt(
                receipt, cwd=self.repo, argv=argv or self.argv, base_commit=self.head, head_commit=self.head,
                evidence_root=self.tmp / "out", timeout_seconds=timeout_seconds)

    def validate_on_cell(self, receipt):
        with mock.patch.object(verify_mod.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell"}):
            return verify_mod.validate_verification_receipt(
                receipt, cwd=self.repo, argv=self.argv, base_commit=self.head, head_commit=self.head,
                evidence_root=self.tmp / "out", timeout_seconds=5)

    def test_the_drop_is_requested_at_the_inner_launch_and_recorded_from_the_result(self):
        observation, launches, grant = self.observe(applied=dict(RUN_USER))
        self.assertTrue(observation.ok, observation.stderr_tail)
        self.assertEqual(observation.stdout_tail, "cell-ok")
        (command, options), = launches
        self.assertEqual(command, [str(Path(self.argv[0]).resolve()), *self.argv[1:]],
                         "no wrapper binary: the drop is preexec")
        self.assertEqual(options["run_user"], RUN_USER)
        self.assertEqual(options["env"]["GIT_CONFIG_KEY_0"], "safe.directory")
        grant.assert_called_once()
        self.assertEqual(grant.call_args.args[1], RUN_USER)
        self.assertEqual(observation.containment["run_user"], RUN_USER)
        self.assertEqual(observation.containment["launch_policy"]["run_user"], RUN_USER)
        compact = observation.receipt["binding"]["containment"]
        self.assertEqual(compact["run_user"], RUN_USER)
        self.assertTrue(self.validate_on_core(observation.receipt))
        self.assertTrue(self.validate_on_cell(observation.receipt))
        forged = copy.deepcopy(observation.receipt)
        forged["binding"]["containment"]["run_user"] = {**RUN_USER, "uid": 0}
        forged["binding_digest"] = verify_mod._receipt_digest(forged["binding"])
        self.assertFalse(self.validate_on_cell(forged))
        self.assertFalse(self.validate_on_core(forged))

    def test_a_drop_requested_but_not_applied_cannot_be_claimed(self):
        observation, _launches, _grant = self.observe(applied=None)
        self.assertTrue(observation.ok, "the command itself still ran")
        self.assertIsNone(observation.containment["run_user"])
        self.assertIsNone(observation.receipt["binding"]["containment"]["run_user"])
        self.assertFalse(self.validate_on_core(observation.receipt))

    def test_a_privileged_drop_only_targets_an_unprivileged_identity(self):
        for bad in ({**RUN_USER, "uid": 0}, {**RUN_USER, "gid": 0}, {**RUN_USER, "groups": [0]},
                    {**RUN_USER, "no_new_privs": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify_mod._run_user_preexec(bad, verify_mod._verification_lifecycle_policy())
        with mock.patch.object(verify_mod.subprocess, "Popen",
                               side_effect=subprocess.SubprocessError("Exception occurred in preexec_fn.")), \
                self.assertRaisesRegex(OSError, "launch refused"):
            verify_mod._run_contained_process(["/bin/true"], cwd=self.tmp, env={}, timeout=1, run_user=RUN_USER)

    def test_candidate_executables_never_enter_a_privileged_python_probe(self):
        executable = self.repo / 'python3'
        executable.write_text('#!/bin/sh\nexit 91\n')
        executable.chmod(0o755)
        with mock.patch.object(verify_mod, '_python_user_dependency') as probe:
            self.assertEqual(verify_mod._command_dependencies(str(executable), self.repo), (None, ()))
        probe.assert_not_called()

    def locked_project(self):
        """An offline npm lock and real postinstall, without a registry dependency."""
        secret = self.tmp / 'mode-000'
        secret.write_text('private')
        secret.chmod(0)
        self.addCleanup(secret.chmod, 0o600)
        (self.repo / 'package.json').write_text(json.dumps({'name': 'locked-fixture', 'version': '1.0.0',
            'scripts': {'postinstall': 'node prepare.cjs', 'verify': 'node check.cjs'}}))
        (self.repo / 'package-lock.json').write_text(json.dumps({'name': 'locked-fixture', 'version': '1.0.0',
            'lockfileVersion': 3, 'packages': {'': {'name': 'locked-fixture', 'version': '1.0.0', 'hasInstallScript': True}}}))
        (self.repo / '.gitignore').write_text('node_modules/\n')
        (self.repo / 'prepare.cjs').write_text(
            "const fs=require('fs'),path=require('path');let denied=false;"
            "try{fs.readFileSync(" + json.dumps(str(secret)) + ")}catch(e){denied=e.code==='EACCES'};"
            "if(process.getuid()===0||!denied)throw Error('privileged preparation');"
            "if(process.getuid()===10001){"
            "for(const p of [" + json.dumps(str(self.repo / 'README.md')) + ","
            + json.dumps(str(self.repo / '.git/config')) + "]){"
            "let blocked=false;try{fs.appendFileSync(p,'corrupt')}catch(e){blocked=e.code==='EACCES'};"
            "if(!blocked)throw Error('original candidate writable')};"
            "const scratch=path.resolve(process.env.HOME,'../../..'),out=path.dirname(scratch);"
            "const control=path.join(out,'dependency-control-'+path.basename(scratch));"
            "let blocked=false;try{fs.writeFileSync(path.join(control,'preparation.json'),'forged')}"
            "catch(e){blocked=e.code==='EACCES'};if(!blocked)throw Error('control writable')};"
            "fs.mkdirSync('node_modules',{recursive:true});"
            "const status=fs.existsSync('/proc/self/status')?fs.readFileSync('/proc/self/status','utf8'):null;"
            "const groups=status?status.split('\\n').find(x=>x.startsWith('Groups:')).slice(7).trim()"
            ".split(/\\s+/).filter(Boolean).map(Number):process.getgroups();"
            "fs.writeFileSync('node_modules/prepared.json',JSON.stringify({uid:process.getuid(),"
            "gid:process.getgid(),groups,denied,no_new_privs:status?status.includes('NoNewPrivs:\\t1'):null}));")
        (self.repo / 'check.cjs').write_text(
            "const fs=require('fs'),p=require('./node_modules/prepared.json');"
            "if(p.uid!==process.getuid()||!p.denied)throw Error('wrong preparation');"
            "if(p.uid===10001&&!fs.readFileSync('/proc/self/status','utf8').includes('NoNewPrivs:\\t1'))"
            "throw Error('privilege escalation allowed');console.log(JSON.stringify(p));")
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'locked project')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.argv = ['npm', 'run', 'verify', '--silent']

    def test_locked_preparation_uses_the_same_unprivileged_launch_seam(self):
        self.locked_project()
        # This unit proves the launch seam without depending on installed Node.
        # The separate Linux test runs the real npm lock and postinstall.
        tools = self.tmp / 'tools'
        tools.mkdir()
        npm = tools / 'npm'
        npm.write_text('#!/bin/sh\nset -eu\ncase "$*" in\n'
                       '"ci --offline") mkdir node_modules; printf prepared > node_modules/unit-marker;;\n'
                       '"run verify --silent") test "$(cat node_modules/unit-marker)" = prepared; '
                       'printf "unit-verified\\n";;\n*) exit 91;;\nesac\n')
        npm.chmod(0o755)
        tool_path = str(tools) + os.pathsep + verify_mod._child_path()
        with mock.patch.object(verify_mod, '_child_path', return_value=tool_path):
            observation, launches, grant = self.observe(applied=dict(RUN_USER))
        self.assertTrue(observation.ok, observation.stderr_tail)
        self.assertEqual(observation.stdout_tail, 'unit-verified\n')
        self.assertEqual(len(launches), 2, 'package preparation and verification are distinct launches')
        self.assertEqual([command[0] for command, _ in launches], [str(npm.resolve())] * 2)
        self.assertEqual(launches[0][0][1:], ['ci', '--offline'])
        self.assertEqual([options['run_user'] for _, options in launches], [RUN_USER, RUN_USER])
        self.assertEqual(launches[0][1]['timeout'], 5)
        grant.assert_called_once()  # never chown a tree after running package scripts
        self.assertTrue(observation.containment['dependency_preparation']['steps'][0]['source_unchanged'])
        self.assertEqual((self.repo / 'README.md').read_text(), 'base\n')
        self.assertFalse((self.repo / 'node_modules').exists())
        control, = (self.tmp / 'out').glob('dependency-control-*')
        self.assertEqual(control.stat().st_uid, os.geteuid())
        self.assertEqual(control.stat().st_mode & 0o777, 0o700)
        self.assertEqual((control / 'prepare-0.log').stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'real proof needs a privileged Linux cell')
    def test_linux_locked_project_preparation_cannot_write_original_or_control(self):
        self.locked_project()
        self.tmp.chmod(0o755)
        with mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: 'machine-cell'}):
            observation = verify_mod.VerificationRunner(output_root=self.tmp / 'out', run_user=RUN_USER).run(
                argv=self.argv, cwd=self.repo, base_commit=self.head, head_commit=self.head,
                manifest_digest='d', manifest={}, timeout_seconds=30)
        self.assertTrue(observation.ok, observation.stdout_tail + observation.stderr_tail)
        prepared = json.loads(observation.stdout_tail)
        self.assertEqual((prepared['uid'], prepared['gid'], prepared['groups']), (10001, 10001, []))
        self.assertTrue(prepared['denied'])
        self.assertTrue(prepared['no_new_privs'])
        control, = (self.tmp / 'out').glob('dependency-control-*')
        self.assertEqual(control.stat().st_uid, 0)
        self.assertEqual((control / 'preparation.json').stat().st_uid, 0)
        self.assertEqual((self.repo / 'README.md').stat().st_uid, 0)
        self.assertFalse((self.repo / 'node_modules').exists())

    def test_existing_preparation_control_is_not_adopted(self):
        from agentos.runner import sandbox
        self.locked_project()
        for symlink in (False, True):
            scratch = self.tmp / ('scratch-' + str(symlink))
            scratch.mkdir()
            control = scratch.parent / ('dependency-control-' + scratch.name)
            if symlink:
                target = self.tmp / 'untrusted'
                target.mkdir()
                control.symlink_to(target, target_is_directory=True)
            else:
                control.mkdir()
            with mock.patch.object(verify_mod, '_grant_scratch') as grant, \
                    mock.patch.object(verify_mod, '_run_contained_process') as launch, \
                    self.assertRaises(ValueError if symlink else FileExistsError):
                sandbox.prepare(self.argv, self.repo, scratch, self.tmp, network=False,
                    tool_path=verify_mod._child_path(), contained=True, run_user=RUN_USER)
            grant.assert_not_called()
            launch.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "real proof needs a privileged Linux cell")
    def test_on_a_privileged_linux_cell_the_command_really_runs_as_the_run_user(self):
        secret = self.tmp / "mode-000"
        secret.write_text("root only\n")
        secret.chmod(0)
        probe = ["/bin/sh", "-c", "id -u; id -g; id -G; grep NoNewPrivs /proc/self/status; cat " + str(secret)]
        self.tmp.chmod(0o755)
        result = verify_mod._run_contained_process(
            probe, cwd=self.tmp, env={"PATH": "/usr/bin:/bin"}, timeout=5, run_user=RUN_USER)
        self.assertEqual(result.stdout.decode().splitlines(), ["10001", "10001", "10001", "NoNewPrivs:\t1"])
        self.assertNotEqual(result.exit_code, 0, "the mode-000 file stayed unreadable for the run user")
        self.assertEqual(result.run_user, RUN_USER)

    @unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "real proof needs a privileged Linux cell")
    def test_on_a_privileged_linux_cell_the_trusted_runner_verifies_a_root_owned_candidate(self):
        # The production layout: root rebuilt the repository and worktree, runs
        # the runner itself, and only the command is the run user. The secret
        # lives in scratch, which the run user owns, so mode 000 still denies it.
        self.tmp.chmod(0o755)
        argv = ["/bin/sh", "-c", "id -u; umask 077; echo s > \"$HOME/secret\"; chmod 000 \"$HOME/secret\"; "
                "cat \"$HOME/secret\" 2>/dev/null && exit 9; git -C . rev-parse HEAD"]
        with mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell"}):
            runner = verify_mod.VerificationRunner(output_root=self.tmp / "out", run_user=RUN_USER)
            observation = runner.run(argv=argv, cwd=self.repo, base_commit=self.head, head_commit=self.head,
                                     manifest_digest="d", manifest={}, timeout_seconds=30)
        self.assertEqual(observation.exit_code, 0, observation.stderr_tail)
        self.assertEqual(observation.stdout_tail.split(), ["10001", self.head])
        self.assertEqual(observation.containment["run_user"], RUN_USER)
        scratch = Path(observation.containment["scratch_root"])
        self.assertEqual(scratch.stat().st_uid, fly_verify.CELL_RUN_UID)
        self.assertEqual(Path(observation.stdout_path).stat().st_uid, 0, "evidence stays root-owned")
        self.assertTrue(self.validate_on_core(observation.receipt, argv, timeout_seconds=30))


class CheckCellTest(unittest.TestCase):
    def setUp(self):
        self.tmp, self.repo, self.head = committed_repository(self)
        self.request = {"argv": ["true"], "cwd": self.repo, "base_commit": self.head,
                        "head_commit": self.head, "manifest_digest": "d", "manifest": {}}

    def test_output_recovery_creates_missing_parent_and_syncs_published_directory(self):
        transport = FakeTransport()
        def nested(record):
            if record['action'] == 'run':
                for stream in ('stdout', 'stderr'):
                    path = str(Path(record['output'][stream]['path']).parent / 'recovered' / stream)
                    record['output'][stream]['path'] = path
                    record['result'][stream + '_path'] = path
            return record
        transport.shape = nested
        real_fsync = os.fsync
        synced = []
        def fsync(descriptor):
            import stat
            synced.append(stat.S_ISDIR(os.fstat(descriptor).st_mode))
            real_fsync(descriptor)
        runner = runner_for(self, transport)
        with mock.patch.object(os, 'fsync', side_effect=fsync):
            result = runner.run(**self.request)
        self.assertTrue(result.ok)
        self.assertEqual(Path(result.stdout_path).read_bytes(), transport.output)
        self.assertEqual(synced, [False, True, False, True])

    def test_invalid_inventory_is_reported_without_aborting_other_startup_work(self):
        with mock.patch('agentos.storage.pipeline_choice_service.unresolved_verification_operations',
                        side_effect=ServiceError('verification.operation_record_conflict')):
            findings = fly_verify.reconcile_verifications(object())
        self.assertEqual(findings[0]['action'], 'verification_observation_blocked')
        self.assertIn('verification.operation_record_conflict', findings[0]['reason'])

    def test_lost_creation_response_reconnects_one_exact_machine_without_another_create(self):
        transport = FakeTransport()
        transport.lose_create_response = True
        first = runner_for(self, transport)
        with self.assertRaisesRegex(RuntimeError, "create response lost"):
            first.run(**self.request)
        first.close()
        self.assertIsNone(first.operation.lookup("verification.operation.machine"))
        operation = FakeOperation(self.head, records=first.operation.records)
        resumed = runner_for(self, transport, operation=operation)
        self.assertTrue(resumed.run(**self.request).ok)
        creates = [call for call in transport.calls if call[0] == "POST"]
        self.assertEqual(len(creates), 1)
        self.assertTrue(any(method == "GET" and path == "/machines" for method, path, _ in transport.calls))
        self.assertEqual(creates[0][2]["config"]["metadata"], resumed._metadata())
        self.assertFalse(any(call[0] == "DELETE" for call in transport.calls))

    def test_empty_multiple_or_wrong_binding_census_never_authorizes_another_create(self):
        for mode in ("empty", "multiple", "wrong-image", "wrong-binding"):
            with self.subTest(mode=mode):
                transport = FakeTransport()
                transport.lose_create_response = True
                first = runner_for(self, transport)
                with self.assertRaises(RuntimeError):
                    first.run(**self.request)
                row = copy.deepcopy(transport.machines["cell0001"])
                if mode == "empty":
                    transport.census = []
                elif mode == "multiple":
                    transport.census = [row, {**row, "id": "cell0002"}]
                else:
                    if mode == "wrong-image":
                        row["config"]["image"] = "other@sha256:" + "f" * 64
                    else:
                        row["config"]["metadata"]["agentos_verification_binding"] = "wrong"
                    transport.census = [row]
                resumed = runner_for(self, transport, operation=FakeOperation(self.head, records=first.operation.records))
                with self.assertRaisesRegex(fly_verify.CheckCellError, "create_outcome_unknown|machine_binding_mismatch"):
                    resumed.run(**self.request)
                self.assertEqual(sum(call[0] == "POST" for call in transport.calls), 1)
                self.assertFalse(transport.execs)
                self.assertIsNone(resumed.operation.lookup("verification.operation.machine"))

    def test_lost_command_response_reuses_stable_claim_and_never_starts_it_twice(self):
        transport = FakeTransport()
        transport.lose_start_response = True
        first = runner_for(self, transport)
        with self.assertRaisesRegex(RuntimeError, "submission response lost"):
            first.run(**self.request)
        first.close()
        starts = [call for call in transport.execs if call[4] == fly_verify._START_PROGRAM]
        resumed = runner_for(self, transport, operation=FakeOperation(self.head, records=first.operation.records))
        self.assertTrue(resumed.run(**self.request).ok)
        self.assertEqual([call for call in transport.execs if call[4] == fly_verify._START_PROGRAM], starts)
        self.assertEqual(sum(call[0] == "POST" for call in transport.calls), 1)
        self.assertFalse(any(call[0] == "DELETE" for call in transport.calls))

    def test_pending_command_preserves_cell_and_blocks_a_different_command(self):
        transport = FakeTransport()
        transport.fail_poll_once = True
        runner = runner_for(self, transport)
        with self.assertRaisesRegex(RuntimeError, "observation unavailable"):
            runner.run(**self.request)
        runner.close()
        self.assertIn("cell0001", transport.machines)
        self.assertIsNone(runner.operation.lookup("verification.operation.result"))
        before = len(transport.execs)
        with self.assertRaisesRegex(ServiceError, "prior_command_unknown"):
            runner.run(**{**self.request, "argv": ["false"]})
        self.assertEqual(len(transport.execs), before)
        self.assertFalse(any(call[0] == "DELETE" for call in transport.calls))

    def test_cached_result_survives_cell_cleanup_without_provider_calls(self):
        transport = FakeTransport()
        first = runner_for(self, transport)
        expected = first.run(**self.request)
        first.close(completed=True)
        self.assertFalse(transport.machines)
        transport.calls.clear()
        transport.execs.clear()
        transport.reads.clear()
        resumed = runner_for(self, transport, operation=FakeOperation(self.head, records=first.operation.records))
        with mock.patch.object(resumed.operation, "record", wraps=resumed.operation.record) as record:
            self.assertEqual(resumed.run(**self.request).exit_code, expected.exit_code)
        self.assertFalse(any(call.args[0] == "verification.command.result" for call in record.call_args_list),
                         "a retained collector result is consumed without republishing it")
        self.assertEqual((transport.calls, transport.execs, transport.reads), ([], [], []))
        self.assertEqual(resumed.operation.authority_checks, 0)
        Path(expected.stdout_path).write_bytes(b"tampered")
        with self.assertRaisesRegex(fly_verify.CheckCellError, "machine_lost"):
            resumed.run(**self.request)
        self.assertFalse(any(call[0] == "POST" for call in transport.calls))

    def test_completed_close_requires_confirmed_absence_and_retries_only_cleanup(self):
        for outcome in ("unknown-delete", "still-present", "already-absent", "malformed-200"):
            with self.subTest(outcome=outcome):
                transport = FakeTransport()
                runner = runner_for(self, transport, out=self.tmp / outcome)
                runner.run(**self.request)
                if outcome == "already-absent":
                    transport.machines.clear()
                    runner.close(completed=True)
                    self.assertFalse(any(call[0] == "DELETE" for call in transport.calls))
                else:
                    transport.delete_unknown = outcome == "unknown-delete"
                    transport.delete_leaves_machine = outcome == "still-present"
                    transport.raw_response = (200, b"{}") if outcome == "malformed-200" else None
                    with self.assertRaises((RuntimeError, fly_verify.CheckCellError)):
                        runner.close(completed=True)
                    self.assertIsNotNone(runner.operation.lookup("verification.operation.result"))
                    self.assertIsNone(runner.operation.lookup("verification.operation.cleanup"))
                    transport.delete_unknown = transport.delete_leaves_machine = False
                    transport.raw_response = None
                    runner.close(completed=True)
                self.assertEqual(runner.operation.lookup("verification.operation.cleanup").payload["data"],
                                 {"machine_id": "cell0001", "confirmed_absent": True})
                self.assertEqual(sum(call[0] == "POST" for call in transport.calls), 1)

    def test_new_command_after_completion_is_refused_without_new_submission(self):
        transport = FakeTransport()
        runner = runner_for(self, transport)
        runner.run(**self.request)
        runner.close(completed=True)
        before = len(transport.execs)
        with self.assertRaises((ServiceError, fly_verify.CheckCellError)):
            runner.run(**{**self.request, "argv": ["false"]})
        self.assertEqual(len(transport.execs), before)
        self.assertEqual(sum(call[0] == "POST" for call in transport.calls), 1)

    def test_each_poll_is_bounded_but_expected_duration_does_not_end_a_live_command(self):
        transport = FakeTransport()
        transport.running_polls = 4
        runner = runner_for(self, transport)
        self.assertTrue(runner.run(**self.request, timeout_seconds=0.001).ok)
        run_polls = [(command, options) for command, options in transport.polls
                     if json.loads(transport.commands[command[6]])["action"] == "run"]
        self.assertEqual(len(run_polls), 5)
        self.assertTrue(all(command[-1] == str(fly_verify.FETCH_WAIT_SECONDS) for command, _ in run_polls))
        self.assertTrue(all(options["timeout"] == fly_verify.FETCH_WAIT_SECONDS + 10 for _, options in run_polls))
        request = next(json.loads(value) for value in transport.commands.values() if json.loads(value)["action"] == "run")
        self.assertEqual(request["lifecycle"], verify_mod._verification_lifecycle_policy())

    def test_a_lost_exec_child_during_a_status_wait_asks_again_a_bounded_number_of_times(self):
        from agentos.runner.remote import RemoteError
        transport = FakeTransport()
        transport.lost_polls = fly_verify.POLL_EXEC_LOST_RETRIES
        self.assertTrue(runner_for(self, transport).run(**self.request).ok)
        self.assertEqual(sum(1 for command in transport.execs if fly_verify._START_PROGRAM in command), 2)

        transport = FakeTransport()
        transport.lost_polls = fly_verify.POLL_EXEC_LOST_RETRIES + 1
        with self.assertRaises(RemoteError):
            runner_for(self, transport).run(**self.request)

        transport = FakeTransport()
        transport.lost_polls = fly_verify.POLL_EXEC_LOST_RETRIES
        transport.lost_detail = 'Machines API 503: {"error":"unavailable: unexpected EOF"}'
        self.assertTrue(runner_for(self, transport).run(**self.request).ok)

        for detail in ('Machines API 412: {"error":"exec request failed: connection reset"}',
                       'Machines API 404: {"error":"machine not found"}'):
            with self.subTest(detail=detail):
                transport = FakeTransport()
                transport.lost_polls, transport.lost_detail = 1, detail
                with self.assertRaises(RemoteError):
                    runner_for(self, transport).run(**self.request)

    def test_a_lost_answer_on_a_repeatable_call_asks_again_and_a_start_never_runs_twice(self):
        from agentos.runner.remote import RemoteError
        lost = [fly_verify._POLL_RETRYABLE[0], 'Machines API 503: {"error":"unavailable: unexpected EOF"}']

        def run(transport):  # a fresh output root, so the outputs are read from the cell
            return runner_for(self, transport, out=Path(tempfile.mkdtemp(dir=self.tmp))).run(**self.request)
        for kind in ("push", "start", "read"):
            for when in ("before", "after") if kind != "read" else ("before",):
                with self.subTest(kind=kind, when=when):
                    transport = FakeTransport()
                    transport.faults[kind] = [(when, detail) for detail in lost]
                    self.assertTrue(run(transport).ok)
                    self.assertEqual(transport.faults[kind], [], "both lost answers were asked again")
                    self.assertEqual(len(transport.launched), 2, "setup and the command each launch once")
                    self.assertEqual(len(set(transport.launched)), 2)
            with self.subTest(kind=kind, persistent=True):
                transport = FakeTransport()
                transport.faults[kind] = [("before", lost[0])] * (fly_verify.POLL_EXEC_LOST_RETRIES + 1)
                with self.assertRaises(RemoteError):
                    run(transport)
                self.assertEqual(transport.faults[kind], [])
            with self.subTest(kind=kind, retryable=False):
                transport = FakeTransport()
                transport.faults[kind] = [("before", 'Machines API 412: {"error":"connection reset"}')] * 2
                with self.assertRaises(RemoteError):
                    run(transport)
                self.assertEqual(len(transport.faults[kind]), 1, "a non-retryable error is never asked again")

    def test_a_status_wait_fly_ends_late_on_a_busy_cell_is_asked_again(self):
        # Fly's exec timer covers the cell's Python start and import, then its
        # 45 s wait. On a busy cell the start ate the margin and Fly answered
        # 408, which stopped the Build (2026-11-17/18).
        from agentos.runner.fly_exec import FlyExecTransport
        from agentos.runner.remote import RemoteError
        clock, sent = [0.0], []

        def http(method, url, body, headers, *, timeout):
            request = json.loads(body)
            sent.append(request)
            self.assertTrue(url.endswith("/machines/cell0001/exec"))
            took = startups.pop(0) + fly_verify.FETCH_WAIT_SECONDS
            if took > request["timeout"]:  # Fly ends the command at its own timer
                clock[0] += request["timeout"]
                return 408, '{"error":"deadline_exceeded: context deadline exceeded"}'
            clock[0] += took
            return 200, json.dumps({"exit_code": 0, "stdout": json.dumps({"running": False, "done": 1}),
                                    "stderr": ""})
        runner = fly_verify.FlyVerificationRunner.__new__(fly_verify.FlyVerificationRunner)
        runner.host = SimpleNamespace(name="fly-check-cell", fly=SimpleNamespace(app="check"))
        runner.machine = "cell0001"
        runner.transport = FlyExecTransport(state_root=self.tmp, token="fly-test-token", http=http,
                                            monotonic=lambda: clock[0], private_address="")
        startups = [12.0, 2.0]
        self.assertEqual(runner._poll("a" * 32), {"running": False, "done": 1})
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(request["timeout"] == fly_verify.FETCH_WAIT_SECONDS + 10 for request in sent))

        startups = [12.0] * (fly_verify.POLL_EXEC_LOST_RETRIES + 1)
        with self.assertRaises(RemoteError) as raised:
            runner._poll("a" * 32)
        self.assertEqual(raised.exception.code, "fly_exec.exec_timeout")
        self.assertIn("status wait, try 4", raised.exception.detail)
        self.assertIn("Machines API 408: ", raised.exception.detail)
        self.assertEqual(startups, [], "a cell that never answers in time still fails")

    def test_a_late_read_is_asked_again_but_a_late_start_or_stage_fails(self):
        from agentos.runner.remote import RemoteError
        late = ("before", "", "fly_exec.exec_timeout")
        transport = FakeTransport()
        transport.faults["read"] = [late]
        self.assertTrue(runner_for(self, transport, out=Path(tempfile.mkdtemp(dir=self.tmp))).run(**self.request).ok)
        self.assertEqual(transport.faults["read"], [])
        for kind in ("push", "start"):
            with self.subTest(kind=kind):
                transport = FakeTransport()
                transport.faults[kind] = [("after", "", "fly_exec.exec_timeout")]
                with self.assertRaises(RemoteError) as raised:
                    runner_for(self, transport).run(**self.request)
                self.assertEqual(raised.exception.code, "fly_exec.exec_timeout")
                self.assertIn("try 1", raised.exception.detail)
                self.assertEqual(sum(fly_verify._START_PROGRAM in command for command in transport.execs),
                                 int(kind == "start"), "an effect whose answer came late is never sent again")

    def test_a_start_refused_without_a_lost_answer_and_a_lost_bundle_stay_strict(self):
        from agentos.runner.remote import RemoteError
        transport = FakeTransport()
        runner = runner_for(self, transport)
        runner._start(self.head)
        with self.assertRaisesRegex(fly_verify.CheckCellError, "launch_already_claimed"):
            runner._launch("run", "/tmp/agentos-stage-x", transport.launched[0])
        transport = FakeTransport()
        transport.faults["bundle"] = [("before", fly_verify._POLL_RETRYABLE[0])]
        with self.assertRaises(RemoteError):
            runner_for(self, transport).run(**self.request)
        self.assertEqual(transport.launched, [], "the setup never starts after a lost bundle answer")

    def test_the_core_uses_the_check_cell_and_contained_hosts_stay_local(self):
        out = self.tmp / "out"
        operation_factory = mock.Mock(return_value=FakeOperation(self.head))
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("unavailable", False)), \
                mock.patch.dict(os.environ, {fly_verify.APP_ENV: "agentos-check-cell"}), \
                mock.patch.object(fly_verify, "_worker_image", return_value="registry/worker@sha256:" + "a" * 64):
            runner = fly_verify.verification_runner(output_root=out, worktree=str(self.repo),
                                                    repository_root=str(self.repo), state_root=self.tmp,
                                                    operation_factory=operation_factory)
            with self.assertRaisesRegex(fly_verify.CheckCellError, "operation_required"):
                fly_verify.verification_runner(output_root=out, worktree=str(self.repo),
                    repository_root=str(self.repo), state_root=self.tmp)
        self.assertIsInstance(runner, fly_verify.FlyVerificationRunner)
        operation_factory.assert_called_once_with()
        operation_factory.reset_mock()
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("seatbelt", True)), \
                mock.patch.dict(os.environ, {fly_verify.APP_ENV: "agentos-check-cell"}):
            self.assertIsInstance(fly_verify.verification_runner(
                output_root=out, worktree=str(self.repo), repository_root=str(self.repo), operation_factory=operation_factory),
                verify_mod.VerificationRunner)
        with mock.patch.object(verify_mod, "_containment_provider", return_value=("unavailable", False)), \
                mock.patch.dict(os.environ, {fly_verify.APP_ENV: ""}):
            self.assertIsInstance(fly_verify.verification_runner(
                output_root=out, worktree=str(self.repo), repository_root=str(self.repo), operation_factory=operation_factory),
                verify_mod.VerificationRunner)
        operation_factory.assert_not_called()

    def test_machine_side_rebuilds_the_candidate_from_the_bundle(self):
        cell = self.tmp / "cell"
        bundle = cell / "bundle"
        cell.mkdir()
        bundle.write_bytes(repository_bundle(str(self.repo), self.head))
        worktree = cell / "worktrees" / "run"
        with real_data_untouched():
            result, facts = fly_verify._setup({"repository": str(cell / "repo"), "bundle": str(bundle),
                                               "head_commit": self.head, "worktree": str(worktree),
                                               "output_root": str(cell / "out")})
        self.assertEqual((result, facts), ({"worktree": str(worktree)}, {}))
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), self.head)
        self.assertEqual((worktree / "README.md").read_text(), "base\n")
        self.assertFalse(bundle.exists())

    def test_one_command_runs_on_a_credential_free_cell_and_returns_its_output(self):
        out = (self.tmp / "out").resolve()
        out.mkdir()
        transport = FakeTransport()
        runner = runner_for(self, transport, out=out)
        result = runner.run(argv=["python3", "-c", "print('ok')"], cwd=self.repo, base_commit=self.head,
                            head_commit=self.head, manifest_digest="sha256:" + "0" * 64, manifest={})
        self.assertTrue(result.ok)
        self.assertEqual(result.argv, ("python3", "-c", "print('ok')"))
        self.assertEqual(Path(result.stdout_path).read_bytes(), CELL_OUTPUT)
        created = next(payload for method, _path, payload in transport.calls if method == "POST")
        config = created["config"]
        self.assertEqual(config["env"], {"AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell"})
        self.assertTrue(config["auto_destroy"])
        self.assertNotIn("mounts", config)
        self.assertEqual(config["init"], {"exec": ["/bin/sleep", "infinity"]})
        self.assertTrue(transport.pushed[0])  # the repository bundle, sent first
        starts = [command for command in transport.execs if command[4] == fly_verify._START_PROGRAM]
        self.assertEqual([command[5] for command in starts], ["setup", "run"])
        for command in starts:
            self.assertEqual(command[:4], ["python3", "-I", "-B", "-c"], "the start program itself runs isolated")
            self.assertRegex(command[7], "^[0-9a-f]{32}$")
            self.assertEqual(command[8], fly_verify.CELL_PROTOCOL, "the core names the protocol it expects")
        # -I ignores PYTHONDONTWRITEBYTECODE: root bytecode on a cell was private (2026-11-06).
        self.assertTrue(all(command[:3] == ["python3", "-I", "-B"] for command in transport.execs + transport.reads
                            if command[0] == "python3"))
        requests = [json.loads(data) for data in transport.pushed[1:]]
        self.assertEqual([request["command_id"] for request in requests],
                         [command[7] for command in starts], "each request is bound to its command id")
        self.assertFalse(any("uid" in key for request in requests for key in request),
                         "the run user is the image's constant, never a request field")
        runner.close()
        self.assertFalse(any(call[0] == "DELETE" for call in transport.calls))
        runner.close(completed=True)
        runner.close(completed=True)
        self.assertEqual([call for call in transport.calls if call[0] == "DELETE"],
                         [("DELETE", "/machines/cell0001?force=true", None)])

    def test_a_nonzero_command_exit_is_a_trusted_result_not_a_cell_error(self):
        runner = runner_for(self, FakeTransport(command_exit=1))
        result = runner.run(argv=["false"], cwd=self.repo, base_commit=self.head, head_commit=self.head,
                            manifest_digest="d", manifest={})
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)

    def test_core_only_paths_and_another_worktree_are_refused(self):
        transport = FakeTransport()
        runner = runner_for(self, transport)
        facts = dict(argv=["true"], base_commit=self.head, head_commit=self.head,
                     manifest_digest="d", manifest={})
        with self.assertRaisesRegex(fly_verify.CheckCellError, "worktree_mismatch"):
            runner.run(cwd=self.tmp, **facts)
        with self.assertRaisesRegex(fly_verify.CheckCellError, "read_roots_unsupported"):
            runner.run(cwd=self.repo, extra_read_roots=(self.tmp,), **facts)
        self.assertEqual(transport.calls, [])

    def test_a_failed_cell_step_is_reported_not_swallowed(self):
        def failed(record):
            return {**record, "collector": {"exit_code": 1, "error": "CalledProcessError: fetch failed"}}
        runner = runner_for(self, FakeTransport(failed))
        with self.assertRaisesRegex(fly_verify.CheckCellError, "setup_failed: CalledProcessError"):
            runner.run(argv=["true"], cwd=self.repo, base_commit=self.head, head_commit=self.head,
                       manifest_digest="d", manifest={})

    def test_core_refuses_missing_failed_or_incomplete_credential_probes(self):
        for probe in (None, {}, {"passed": False, "checked": {}},
                      {"passed": True, "checked": {}},
                      {"passed": 1, "checked": passing_credential_probe()["checked"]}):
            with self.subTest(probe=probe):
                def shape(record):
                    if record["action"] == "run":
                        if probe is None:
                            record.pop("credential_probe")
                        else:
                            record["credential_probe"] = probe
                    return record
                runner = runner_for(self, FakeTransport(shape))
                with self.assertRaisesRegex(fly_verify.CheckCellError, "check_cell.credential_probe_missing"):
                    runner.run(**self.request)
        for name in passing_credential_probe()["checked"]:
            probe = passing_credential_probe()
            probe["checked"][name] = "readable"
            with self.subTest(name=name), self.assertRaisesRegex(
                    fly_verify.CheckCellError, "check_cell.credential_probe_missing"):
                fly_verify._trusted_observation({"credential_probe": probe}, output_root=self.tmp)

    def test_forged_lost_or_inconsistent_terminal_records_are_refused(self):
        def shaped(edit):
            def shape(record):
                if record["action"] == "run":
                    edit(record)
                return record
            return shape

        def other_command(record):
            record["command_id"] = "f" * 32

        def other_request(record):
            record["request_sha256"] = "0" * 64

        def other_operation(record):
            record["operation_id"] = "sha256:" + "f" * 64

        def other_image(record):
            record["image"] = "other@sha256:" + "f" * 64

        def uncollected_descendants(record):
            record["descendants_collected"] = False

        def lost(record):
            record.clear()
            record.update({"running": False, "lost": True, "reason": "collector_parent_gone"})

        def helper_claimed(record):
            record["run_user"] = None

        def not_launched(record):
            record["run_user"] = None
            record["result"]["containment"]["applied"] = False
            record["result"]["stderr_tail"] = "cannot resolve or attest sh: dependency.project_invalid"

        def missing_network(record):
            record.pop('network_enforcement')

        def wrong_network_generation(record):
            record['network_enforcement']['generation'][1] += 1

        def network_not_retired(record):
            record['network_enforcement']['retired'] = False

        def wrong_network_scope(record):
            record['network_enforcement']['scope'] = 'full-network'

        def malformed_rules_digest(record):
            record['network_enforcement']['rules_sha256'] = 'unproven'

        def success_over_failure(record):
            record["result"]["exit_code"] = 0
            record["command"]["exit_code"] = 1

        def output_elsewhere(record):
            record["result"]["stdout_path"] = "/etc/passwd"
            record["output"]["stdout"]["path"] = "/etc/passwd"

        def replaced_output(record):
            record["output"]["stdout"]["sha256"] = hashlib.sha256(b"forged").hexdigest()

        cases = [(other_command, "terminal_malformed"), (other_request, "terminal_malformed"),
                 (other_operation, "terminal_malformed"), (other_image, "terminal_malformed"),
                 (uncollected_descendants, "terminal_malformed"),
                 (lost, "collector_lost: collector_parent_gone"), (helper_claimed, "run_user_unenforced"),
                 (not_launched, "command_not_launched: cannot resolve or attest sh"),
                 (missing_network, 'network_unenforced'), (wrong_network_generation, 'network_unenforced'),
                 (network_not_retired, 'network_unenforced'), (wrong_network_scope, 'network_unenforced'),
                 (malformed_rules_digest, 'network_unenforced'),
                 (success_over_failure, "terminal_inconsistent"), (output_elsewhere, "output_path_invalid"),
                 (replaced_output, "output_digest_mismatch: stdout")]
        for edit, reason in cases:
            with self.subTest(reason=reason):
                runner = runner_for(self, FakeTransport(shaped(edit)))
                with self.assertRaisesRegex(fly_verify.CheckCellError, reason):
                    runner.run(argv=["true"], cwd=self.repo, base_commit=self.head, head_commit=self.head,
                               manifest_digest="d", manifest={})

    def test_the_start_program_launches_the_installed_verifier_isolated_as_the_trusted_parent(self):
        command_id = "c" * 32
        work = fly_verify.WORK_ROOT + command_id
        made = []
        argv = ["-c", "run", "/tmp/agentos-stage-9", command_id, fly_verify.CELL_PROTOCOL]
        with mock.patch("os.mkdir", side_effect=lambda path, mode=0o777: made.append((path, mode))), \
                mock.patch("os.umask") as umask, mock.patch("os.geteuid", return_value=0), \
                mock.patch("subprocess.Popen") as popen, mock.patch("builtins.open", mock.mock_open()), \
                mock.patch.object(fly_verify, '_read_record', return_value={'parent': {'pid': 4242}}), \
                mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell",
                                             "PYTHONPATH": "/candidate", "AGENTOS_SECRET": "no"}), \
                mock.patch("sys.argv", argv):
            popen.return_value.pid = 4242
            exec(compile(fly_verify._START_PROGRAM, "<start>", "exec"), {"__name__": "__main__"})
        self.assertEqual(made, [(work, 0o700)], "the work directory is the exclusive launch claim")
        umask.assert_called_once_with(0o077)
        launched, options = popen.call_args.args[0], popen.call_args.kwargs
        self.assertEqual(launched, [sys.executable, "-I", "-B", "-m", "agentos.runner.fly_verify", "run",
                                    "/tmp/agentos-stage-9", command_id])
        self.assertEqual(set(options["env"]), {"PATH", "HOME", "LC_ALL", "PYTHONDONTWRITEBYTECODE",
                                               "AGENTOS_VERIFICATION_CONTAINMENT"})
        self.assertEqual(options["env"]["HOME"], work)
        self.assertTrue(options["start_new_session"])

    def test_start_waits_for_delayed_trusted_launch_without_spawning_twice(self):
        with mock.patch('os.mkdir'), mock.patch('os.umask'), mock.patch('os.geteuid', return_value=0), \
                mock.patch('builtins.open', mock.mock_open()), mock.patch('subprocess.Popen') as popen, \
                mock.patch.object(fly_verify, '_read_record', side_effect=[None, None, {'parent': {'pid': 4242}}]), \
                mock.patch('time.sleep') as sleep, \
                mock.patch.dict(os.environ, {'AGENTOS_VERIFICATION_CONTAINMENT': 'machine-cell'}), \
                mock.patch('sys.argv', ['-c', 'run', '/stage', 'e' * 32, fly_verify.CELL_PROTOCOL]):
            popen.return_value.pid = 4242
            popen.return_value.poll.return_value = None
            exec(compile(fly_verify._START_PROGRAM, '<start>', 'exec'), {'__name__': '__main__'})
        popen.assert_called_once()
        self.assertEqual(sleep.call_count, 2)
        popen.return_value.kill.assert_not_called()
        popen.return_value.terminate.assert_not_called()

    def test_start_pending_or_actual_parent_exit_never_kills_or_relaunches(self):
        for outcome, code in ((None, 80), (1, 79)):
            with self.subTest(outcome=outcome), mock.patch('os.mkdir'), mock.patch('os.umask'), \
                    mock.patch('os.geteuid', return_value=0), mock.patch('builtins.open', mock.mock_open()), \
                    mock.patch('subprocess.Popen') as popen, mock.patch('time.monotonic', side_effect=[0, 16]), \
                    mock.patch.object(fly_verify, '_read_record', return_value=None), \
                    mock.patch.dict(os.environ, {'AGENTOS_VERIFICATION_CONTAINMENT': 'machine-cell'}), \
                    mock.patch('sys.argv', ['-c', 'run', '/stage', 'e' * 32, fly_verify.CELL_PROTOCOL]), \
                    self.assertRaises(SystemExit) as stop:
                popen.return_value.poll.return_value = outcome
                exec(compile(fly_verify._START_PROGRAM, '<start>', 'exec'), {'__name__': '__main__'})
            self.assertEqual(stop.exception.code, code)
            popen.assert_called_once()
            popen.return_value.kill.assert_not_called()
            popen.return_value.terminate.assert_not_called()
        self.assertEqual(fly_verify._START_FAILURES[80], 'check_cell.collector_start_pending')

    def test_the_start_program_refuses_an_old_image_a_second_launch_and_a_foreign_session(self):
        command_id = "d" * 32

        def start(protocol=fly_verify.CELL_PROTOCOL, *, euid=0, env="machine-cell", mkdir=None):
            with mock.patch("os.mkdir", side_effect=mkdir), mock.patch("os.umask"), \
                    mock.patch("os.geteuid", return_value=euid), mock.patch("subprocess.Popen") as popen, \
                    mock.patch("builtins.open", mock.mock_open()), \
                    mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINMENT": env}), \
                    mock.patch("sys.argv", ["-c", "run", "/tmp/stage", command_id, protocol]), \
                    self.assertRaises(SystemExit) as stop:
                exec(compile(fly_verify._START_PROGRAM, "<start>", "exec"), {"__name__": "__main__"})
            popen.assert_not_called()
            return stop.exception.code
        self.assertEqual(start("check-cell-helper.v0"), 70, "an installed verifier of another protocol never runs")
        self.assertEqual(start(mkdir=FileExistsError()), 75, "the same command is never launched twice")
        self.assertEqual(start(euid=10001), 77)
        self.assertEqual(start(env=""), 78)
        self.assertEqual(fly_verify._START_FAILURES[70], "check_cell.image_protocol_unsupported")
        self.assertEqual(fly_verify._START_FAILURES[75], "check_cell.launch_already_claimed")

    def test_the_run_action_names_the_run_user_without_rejecting_locked_projects(self):
        request = {"output_root": str(self.tmp / "out"), "argv": ["python3", "-m", "unittest"], "cwd": str(self.repo),
                   "base_commit": self.head, "head_commit": self.head, "manifest_digest": "d", "manifest": {},
                   "timeout_seconds": 5.0, "network": False, "destinations": None, "tracked_ref_names": [],
                   "lifecycle": verify_mod._verification_lifecycle_policy()}
        observation = mock.Mock(exit_code=0, timed_out=False, duration_ms=3,
                                stdout_path=str(self.tmp / "o.out"), stderr_path=str(self.tmp / "o.err"),
                                containment={"run_user": dict(RUN_USER), "lifecycle": {"k": 1}})
        observation.to_dict.return_value = {"exit_code": 0}
        Path(observation.stdout_path).write_bytes(b"out")
        Path(observation.stderr_path).write_bytes(b"")
        parent = {'pid': 77, 'starttime': 1234, 'boot_id': 'boot-1'}
        order = []

        @contextmanager
        def policy(*args, **kwargs):
            order.append('network-installed')
            try:
                yield MOCK_NETWORK_RULES
            finally:
                order.append('network-retired')

        def run(**kwargs):
            order.append('runner')
            return observation

        with mock.patch.object(verify_mod, "VerificationRunner") as runner_class, \
                mock.patch.object(fly_verify, '_process_identity', return_value=parent) as identity, \
                mock.patch('agentos.runner.linux_sandbox.verification_network', side_effect=policy) as network, \
                mock.patch.object(fly_verify, '_wait_cell_descendants', side_effect=lambda: order.append('descendants')) as wait:
            runner_class.return_value.run.side_effect = run
            result, facts = fly_verify._run(request)
        identity.assert_called_once_with(os.getpid())
        wait.assert_called_once_with()
        self.assertEqual(network.call_args.args[0].uid, 10001)
        self.assertEqual(network.call_args.kwargs, {'network': False, 'destinations': None, 'generation': (77, 1234)})
        self.assertEqual(order, ['network-installed', 'runner', 'descendants', 'network-retired'])
        self.assertEqual(facts['network_enforcement'], network_fact(parent))
        self.assertEqual(runner_class.call_args.kwargs["run_user"], RUN_USER)
        self.assertEqual(result, {"exit_code": 0})
        self.assertEqual(facts["run_user"], RUN_USER)
        self.assertEqual(facts["command"]["exit_code"], 0)
        self.assertEqual(facts["command"]["duration_policy"], "observed-never-killed")
        self.assertEqual(facts["output"]["stdout"],
                         {"path": observation.stdout_path, "sha256": hashlib.sha256(b"out").hexdigest(), "size": 3})
        (self.repo / "uv.lock").write_text("version = 1\n")
        git(self.repo, "add", "uv.lock")
        git(self.repo, "commit", "-q", "-m", "lock")
        order.clear()
        with mock.patch.object(verify_mod, "VerificationRunner") as runner_class, \
                mock.patch.object(fly_verify, '_process_identity', return_value=parent), \
                mock.patch('agentos.runner.linux_sandbox.verification_network', side_effect=policy) as network, \
                mock.patch.object(fly_verify, '_wait_cell_descendants', side_effect=lambda: order.append('descendants')):
            runner_class.return_value.run.side_effect = run
            _, facts = fly_verify._run(request)
        self.assertEqual(runner_class.call_args.kwargs['run_user'], RUN_USER)
        runner_class.return_value.run.assert_called_once()
        self.assertEqual(order, ['network-installed', 'runner', 'descendants', 'network-retired'])
        self.assertEqual(facts['network_enforcement'], network_fact(parent))
        order.clear()
        with mock.patch.object(verify_mod, 'VerificationRunner') as runner_class, \
                mock.patch.object(fly_verify, '_process_identity', return_value=parent), \
                mock.patch('agentos.runner.linux_sandbox.verification_network', side_effect=policy), \
                mock.patch.object(fly_verify, '_wait_cell_descendants', side_effect=lambda: order.append('descendants')), \
                self.assertRaisesRegex(RuntimeError, 'candidate failed'):
            def fail(**kwargs):
                order.append('runner-failed')
                raise RuntimeError('candidate failed')
            runner_class.return_value.run.side_effect = fail
            fly_verify._run(request)
        self.assertEqual(order, ['network-installed', 'runner-failed', 'descendants', 'network-retired'])
        with mock.patch.object(verify_mod, "VerificationRunner") as runner_class, \
                self.assertRaisesRegex(fly_verify.CheckCellError, "lifecycle_policy_unavailable"):
            fly_verify._run({**request, "lifecycle": {}})
        runner_class.assert_not_called()


class IsolatedCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp, self.repo, self.head = committed_repository(self)
        self.request = {"protocol": fly_verify.CELL_PROTOCOL, "action": "run-isolated",
                        "command_id": "a" * 32, "operation_id": OPERATION_ID, "image": CELL_IMAGE,
                        "cwd": str(self.repo), "output_root": str(self.tmp / "out"),
                        "argv": ["/bin/true"], "base_commit": self.head, "head_commit": self.head,
                        "manifest_digest": "d", "manifest": {}, "timeout_seconds": 30.0,
                        "network": False, "destinations": None, "tracked_ref_names": [],
                        "lifecycle": verify_mod._verification_lifecycle_policy()}

    def test_opt_in_uses_a_distinct_action_and_serial_remains_compatible(self):
        transport = FakeTransport()
        runner = runner_for(self, transport)
        # A synthetic terminal must attest the inner verifier's own network
        # generation, independently of the outer collector's identity.
        def attest(terminal):
            if terminal["action"] == "run-isolated":
                parent = {"pid": 2, "starttime": 42, "boot_id": "boot-1"}
                terminal["isolation"] = {"schema": isolation.ISOLATION_SCHEMA,
                    "namespaces": ["mnt", "pid", "ipc", "uts", "net"],
                    "candidate_unchanged": True, "parent": parent}
                terminal["network_enforcement"] = network_fact(parent)
            return terminal
        transport.shape = attest
        options = dict(argv=["true"], cwd=self.repo, base_commit=self.head,
                       head_commit=self.head, manifest_digest="d", manifest={})
        isolated = runner.run_isolated(**options)
        serial = runner.run(**options)
        self.assertEqual((isolated.exit_code, serial.exit_code), (0, 0))
        self.assertNotEqual(isolated.stdout_path, serial.stdout_path)
        actions = [json.loads(data)["action"] for data in transport.pushed[1:]]
        self.assertEqual(actions, ["setup", "run-isolated", "run"])
        self.assertEqual(len(runner._commands), 2)
        self.assertEqual(Path(isolated.stdout_path).read_bytes(), CELL_OUTPUT)
        runner.close(completed=True)

    def test_isolation_proof_and_candidate_binding_cannot_be_omitted(self):
        runner = runner_for(self, FakeTransport())
        with self.assertRaisesRegex(fly_verify.CheckCellError, "isolation_unproven"):
            runner.run_isolated(argv=["true"], cwd=self.repo, base_commit=self.head,
                                head_commit=self.head, manifest_digest="d", manifest={})
        with self.assertRaisesRegex(fly_verify.CheckCellError, "worktree_mismatch"):
            runner.run_isolated(argv=["true"], cwd=self.tmp, base_commit=self.head,
                                head_commit=self.head, manifest_digest="d", manifest={})
        with self.assertRaisesRegex(fly_verify.CheckCellError, "read_roots_unsupported"):
            runner.run_isolated(argv=["true"], cwd=self.repo, base_commit=self.head,
                                head_commit=self.head, manifest_digest="d", manifest={},
                                forbidden_read_roots=(self.tmp,))

    def test_candidate_copies_have_independent_git_objects_and_exact_identity(self):
        copies = []
        for name in ("one", "two"):
            work = self.tmp / name
            work.mkdir()
            candidate, identity, refs = isolation.snapshot_candidate(self.request, work)
            self.assertEqual(identity, verify_mod._tracked_worktree_identity(self.repo, self.head))
            self.assertEqual(refs, verify_mod._git_reference_state(self.repo))
            copies.append(candidate)
        for candidate in copies:
            self.assertTrue((candidate / ".git").is_dir())
            self.assertFalse((candidate / ".git/objects/info/alternates").exists())
            self.assertNotEqual((candidate / "README.md").stat().st_ino,
                                (self.repo / "README.md").stat().st_ino)
        (copies[0] / "README.md").write_text("one changed")
        git(copies[0], "update-ref", "-d", "refs/heads/main")
        self.assertEqual((copies[1] / "README.md").read_text(), "base\n")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        for changes in ({"head_commit": "f" * 40}, {}):
            if not changes:
                (self.repo / "README.md").write_text("dirty")
            work = self.tmp / ("bad-" + str(len(changes)))
            work.mkdir()
            with self.assertRaises(OSError):
                isolation.snapshot_candidate({**self.request, **changes}, work)

    def test_namespace_builder_exposes_only_own_writable_mounts(self):
        work, candidate, output = (self.tmp / name for name in ("control", "copy", "out"))
        argv = isolation.namespace_argv(work=work, candidate=candidate, output=output, cwd=self.repo)
        for flag in ("--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
                     "--die-with-parent", "--clearenv", "--new-session"):
            self.assertIn(flag, argv)
        binds = [(argv[i + 1], argv[i + 2]) for i, value in enumerate(argv) if value == "--bind"]
        self.assertEqual(binds, [(str(candidate), str(self.repo)), (str(output), str(output)),
                                 (str(work), "/control")])
        self.assertNotIn(["--ro-bind", "/", "/"], [argv[i:i + 3] for i in range(len(argv))])
        self.assertIn("--proc", argv)

    def test_unavailable_isolation_never_falls_back_or_launches_candidate(self):
        with mock.patch.object(isolation.sys, "platform", "linux"), \
                mock.patch("os.geteuid", return_value=0), \
                mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell"}), \
                mock.patch("os.access", return_value=True):
            isolation.require_available(self.request)
            for field in ({"network": True}, {"destinations": ["example.invalid:443"]},
                          {"cwd": "/usr/candidate"}, {"output_root": str(self.repo / "out")}):
                with self.subTest(field=field), self.assertRaises(fly_verify.CheckCellError):
                    isolation.require_available({**self.request, **field})
            with mock.patch("os.access", return_value=False), \
                    self.assertRaisesRegex(fly_verify.CheckCellError, "isolation_unavailable"):
                isolation.require_available(self.request)
        with mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: ""}), \
                self.assertRaisesRegex(fly_verify.CheckCellError, "isolation_unavailable"):
            isolation.require_available(self.request)
        # Exercise the trusted collector: a refused boundary produces a
        # terminal failure, without constructing a copy or starting a process.
        work = self.tmp / ("work-" + self.request["command_id"])
        work.mkdir(mode=0o700)
        staged = self.tmp / "request.json"
        staged.write_text(json.dumps(self.request))
        records = {}
        with mock.patch.object(fly_verify, "WORK_ROOT", str(self.tmp / "work-")), \
                mock.patch.object(fly_verify, "_write_record", side_effect=lambda p, v: records.update({p.name: v})), \
                mock.patch.object(fly_verify, "_probe_credentials"), \
                mock.patch.object(isolation, "require_available", side_effect=fly_verify.CheckCellError("isolation_unavailable")), \
                mock.patch.object(isolation, "snapshot_candidate") as snapshot, \
                mock.patch.object(isolation.subprocess, "run") as launch:
            self.assertEqual(fly_verify.run_isolated_cell(["run-isolated", str(staged), self.request["command_id"]]), 0)
        snapshot.assert_not_called()
        launch.assert_not_called()
        terminal = records[fly_verify.TERMINAL_RECORD]
        self.assertEqual(terminal["collector"]["exit_code"], 1)
        self.assertIn("isolation_unavailable", terminal["collector"]["error"])
        self.assertIsNone(terminal["result"])

    def test_inner_refuses_a_shared_namespace_before_running_candidate(self):
        with mock.patch.object(fly_verify, "_read_record", return_value={
                "outer_namespaces": dict.fromkeys(("mnt", "pid", "ipc", "uts", "net"), "same")}), \
                mock.patch("os.readlink", return_value="same"), \
                mock.patch.object(fly_verify, "_run") as run, \
                self.assertRaisesRegex(fly_verify.CheckCellError, "isolation_unavailable"):
            isolation.execute()
        run.assert_not_called()


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0 and
    os.environ.get(verify_mod.VERIFICATION_CONTAINMENT_ENV) == "machine-cell",
    "requires root in the disposable credential-free check cell")
class ConcurrentIsolatedCommandTest(unittest.TestCase):
    """Real kernel boundary fixtures; the harness supplies the privileged cell."""

    setUp = IsolatedCommandTest.setUp

    def start_cell(self, command_id, code, *args):
        request = {**self.request, "command_id": command_id,
                   "argv": [sys.executable, "-c", code, *map(str, args)]}
        work = self.tmp / ("work-" + command_id)
        work.mkdir(mode=0o700)
        staged = self.tmp / (command_id + ".request")
        staged.write_text(json.dumps(request))
        root = str(Path(__file__).resolve().parents[1])
        bootstrap = (f"import sys; sys.path.insert(0,{root!r}); "
                     "from agentos.runner import fly_verify as cell; "
                     f"cell.WORK_ROOT={str(self.tmp / 'work-')!r}; "
                     f"raise SystemExit(cell.run_isolated_cell(['run-isolated',{str(staged)!r},{command_id!r}]))")
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", bootstrap],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(work),
                                        verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell"})
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate()
        self.addCleanup(cleanup)
        return process, work, Path(request["output_root"]) / ("isolated-" + command_id)

    def finish_cell(self, process, work):
        stdout, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, (stdout, stderr))
        terminal = fly_verify._read_record(work / fly_verify.TERMINAL_RECORD)
        self.assertEqual(terminal["collector"]["exit_code"], 0, terminal)
        self.assertTrue(terminal["descendants_collected"])
        self.assertEqual((work / fly_verify.TERMINAL_RECORD).stat().st_uid, 0)
        self.assertEqual((work / fly_verify.TERMINAL_RECORD).stat().st_mode & 0o777, 0o600)
        return fly_verify._trusted_observation(terminal, output_root=self.tmp / "out")

    def ready(self, process, output):
        def signal():
            found = list(output.glob("scratch-*/ready"))
            self.assertIsNone(process.poll(), "collector exited before sibling readiness")
            return found[0].parent if found else None
        return wait_until(signal, describe="isolated sibling writes its ready signal")

    def test_concurrent_commands_have_disjoint_writable_state_and_attributed_outputs(self):
        script = """import json,os,pathlib,sys,time
home=pathlib.Path(os.environ['HOME'])
state=pathlib.Path(os.environ['AGENTOS_STATE_ROOT'])
for path in (home/'same',state/'same',pathlib.Path('/tmp/same'),pathlib.Path('same')):
    path.write_text(sys.argv[1])
(home/'ready').write_text('ready')
while not (home/'go').exists(): time.sleep(.01)
for path in (home/'same',state/'same',pathlib.Path('/tmp/same'),pathlib.Path('same')):
    assert path.read_text()==sys.argv[1]
for path in sys.argv[2:]:
    try: pathlib.Path(path).read_text()
    except (FileNotFoundError,PermissionError,NotADirectoryError): pass
    else: raise AssertionError('sibling or control readable: '+path)
    try: pathlib.Path(path).write_text('overwrite')
    except OSError: pass
    else: raise AssertionError('sibling or control writable: '+path)
print(json.dumps(dict(label=sys.argv[1],home=str(home),state=str(state),cwd=os.getcwd())),flush=True)
print(sys.argv[1]+'-stderr',file=sys.stderr,flush=True)
"""
        first, first_work, first_out = self.start_cell("a" * 32, script, "first", "/control/launch.json")
        first_scratch = self.ready(first, first_out)
        second, second_work, second_out = self.start_cell("b" * 32, script, "second",
            first_scratch / "same", first_work / fly_verify.LAUNCH_RECORD, "/control/launch.json")
        second_scratch = self.ready(second, second_out)
        self.assertNotEqual(first_scratch, second_scratch)
        (second_scratch / "go").touch()
        second_result = self.finish_cell(second, second_work)
        self.assertIsNone(first.poll())
        (first_scratch / "go").touch()
        first_result = self.finish_cell(first, first_work)
        for label, result in (("first", first_result), ("second", second_result)):
            fact = json.loads(Path(result["stdout_path"]).read_text())
            self.assertEqual(fact["label"], label)
            self.assertEqual(Path(result["stderr_path"]).read_text(), label + "-stderr\n")
            self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual((self.repo / "README.md").read_text(), "base\n")
        self.assertFalse((self.repo / "same").exists())

    def test_finishing_or_failing_with_detached_descendants_cannot_disturb_a_live_sibling(self):
        sibling = """import os,pathlib,time
home=pathlib.Path(os.environ['HOME'])
(home/'ready').write_text('alive')
while not (home/'go').exists(): time.sleep(.01)
print('sibling-finished',flush=True)
"""
        process, work, output = self.start_cell("c" * 32, sibling)
        scratch = self.ready(process, output)
        detached = """import os,pathlib,sys,time
home=pathlib.Path(os.environ['HOME'])
pid=os.fork()
if pid==0:
    os.setsid()
    if os.fork()==0:
        (home/'daemon').write_text(str(os.getpid()))
        while True: time.sleep(1)
    os._exit(0)
os.waitpid(pid,0)
while not (home/'daemon').exists(): time.sleep(.01)
print('primary-finished',flush=True)
sys.exit(int(sys.argv[1]))
"""
        for command_id, status in (("d" * 32, 0), ("e" * 32, 7)):
            primary, primary_work, _ = self.start_cell(command_id, detached, status)
            result = self.finish_cell(primary, primary_work)
            self.assertEqual(result["exit_code"], status)
            self.assertIsNone(process.poll(), "another command's cleanup killed the live sibling")
            self.assertEqual((scratch / "ready").read_text(), "alive")
        (scratch / "go").touch()
        result = self.finish_cell(process, work)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(Path(result["stdout_path"]).read_text(), "sibling-finished\n")


class CollectorRecordTest(unittest.TestCase):
    """The trusted parent's launch and terminal records, and what the core's wait sees."""

    def setUp(self):
        self.tmp, self.repo, self.head = committed_repository(self)
        self.command_id = "a" * 32
        self.work_root = str(self.tmp / "work-")
        self.enterContext(mock.patch.object(fly_verify, "WORK_ROOT", self.work_root))
        self.work = Path(self.work_root + self.command_id)
        self.work.mkdir(mode=0o700)
        self.proc = fake_proc(self.tmp / "proc", os.getpid(), 500)
        self.enterContext(mock.patch.object(fly_verify, "PROC_ROOT", self.proc))
        # The collector runs inside the test process here. Its real reaping
        # would wait for every child of the suite, and one that never exits
        # (the multiprocessing resource tracker) wedges the whole shard.
        self.enterContext(mock.patch.object(fly_verify, "_enable_cell_descendant_reaping"))
        self.enterContext(mock.patch.object(fly_verify, "_wait_cell_descendants", return_value=0))
        self.default_credential_reader = fly_verify._read_as_cell_run_user
        self.enterContext(mock.patch.object(fly_verify, "_read_as_cell_run_user",
                                           side_effect=read_credentials_as_current_user))
        self.real_fstat = os.fstat
        if os.geteuid() != 0:
            def root_metadata(descriptor):
                metadata = self.real_fstat(descriptor)
                # Preserve nanosecond timestamps used by executable attestation.
                fields = {name: getattr(metadata, name) for name in dir(metadata) if name.startswith("st_")}
                return SimpleNamespace(**{**fields, "st_uid": 0})
            self.enterContext(mock.patch.object(fly_verify.os, 'fstat', side_effect=root_metadata))

    def request(self, **payload):
        path = self.tmp / "request.json"
        path.write_bytes(json.dumps(payload, sort_keys=True).encode())
        return path

    def setup_request(self, **overrides):
        bundle = self.tmp / "bundle"
        bundle.write_bytes(repository_bundle(str(self.repo), self.head))
        cell = self.tmp / "cell"
        payload = {"protocol": fly_verify.CELL_PROTOCOL, "command_id": self.command_id, "action": "setup",
                   "operation_id": OPERATION_ID, "image": CELL_IMAGE,
                   "repository": str(cell / "repo"), "bundle": str(bundle), "head_commit": self.head,
                   "worktree": str(cell / "wt"), "output_root": str(cell / "out"), **overrides}
        return self.request(**payload), payload

    def run_request(self):
        return self.request(protocol=fly_verify.CELL_PROTOCOL, command_id=self.command_id, action="run",
            operation_id=OPERATION_ID, image=CELL_IMAGE, output_root=str(self.tmp / "out"),
            argv=["/bin/sh", "-c", "printf credential-clean"], cwd=str(self.repo),
            base_commit=self.head, head_commit=self.head, manifest_digest="d", manifest={},
            timeout_seconds=5, network=False, destinations=None, tracked_ref_names=[],
            lifecycle=verify_mod._verification_lifecycle_policy())

    def credential_targets(self):
        return fly_verify._credential_probe_targets(state_root=self.tmp / "credentials",
                                                    proc_environ=self.tmp / "init-environ")

    def test_clean_cell_probes_before_running_and_attaches_names_to_terminal(self):
        from agentos.runner import linux_sandbox
        path = self.run_request()
        targets = self.credential_targets()
        real_launch = verify_mod._run_contained_process

        def launch(argv, **kwargs):
            self.assertEqual(fly_verify._read_record(self.work / fly_verify.CREDENTIAL_PROBE_RECORD),
                             passing_credential_probe())
            kwargs.pop("run_user")
            return real_launch(argv, **kwargs)._replace(run_user=dict(RUN_USER))

        with mock.patch.object(fly_verify, "_credential_probe_targets", return_value=targets), \
                mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: "machine-cell",
                    "AGENTOS_STATE_ROOT": os.environ.get("AGENTOS_STATE_ROOT", str(self.tmp / "state"))}, clear=True), \
                mock.patch.object(verify_mod, "_run_contained_process", side_effect=launch) as launched, \
                mock.patch.object(verify_mod, "_grant_scratch"), \
                mock.patch.object(linux_sandbox, "verification_network") as network:
            network.return_value.__enter__.return_value = MOCK_NETWORK_RULES
            self.assertEqual(fly_verify.main(["run", str(path), self.command_id]), 0)
        terminal = fly_verify.collector_state(self.command_id, 0)
        self.assertEqual(terminal["collector"], {"exit_code": 0, "error": None})
        self.assertEqual(terminal["credential_probe"], passing_credential_probe())
        self.assertEqual(terminal["result"]["exit_code"], 0, terminal["result"]["stderr_tail"])
        self.assertEqual(terminal["result"]["stdout_tail"], "credential-clean")
        launched.assert_called_once()
        self.assertEqual(fly_verify._trusted_observation(terminal, output_root=self.tmp / "out"),
                         terminal["result"])

    def test_readable_token_refuses_launch_without_disclosing_its_value(self):
        from agentos.runner.fly_exec import TOKEN_FILENAME
        targets = self.credential_targets()
        token = targets[0][TOKEN_FILENAME]
        token.parent.mkdir()
        secret = "seeded-token-must-never-escape"
        token.write_text(secret)
        path = self.run_request()
        with mock.patch.object(fly_verify, "_credential_probe_targets", return_value=targets), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(fly_verify, "_run") as run, \
                mock.patch.object(verify_mod, "_run_contained_process") as launch, \
                mock.patch("sys.stdout") as stdout, mock.patch("sys.stderr") as stderr:
            self.assertEqual(fly_verify.main(["run", str(path), self.command_id]), 0)
        run.assert_not_called()
        launch.assert_not_called()
        terminal = fly_verify.collector_state(self.command_id, 0)
        with self.assertRaisesRegex(fly_verify.CheckCellError,
                                   "check_cell.credential_readable:" + TOKEN_FILENAME) as error:
            fly_verify._trusted_terminal(terminal, action="run", command_id=self.command_id,
                request_sha256=terminal["request_sha256"], operation_id=OPERATION_ID, image=CELL_IMAGE)
        self.assertNotIn(secret, str(error.exception) + str(stdout.mock_calls) + str(stderr.mock_calls))
        for record in self.work.iterdir():
            self.assertNotIn(secret, record.read_text())
        self.assertFalse((self.work / fly_verify.CREDENTIAL_PROBE_RECORD).exists())

    def test_probe_checks_every_secret_environment_name_even_when_empty(self):
        for name in self.credential_targets()[1]:
            with self.subTest(name=name), self.assertRaisesRegex(
                    fly_verify.CheckCellError, "check_cell.credential_readable:" + name):
                fly_verify._probe_credentials(work=self.work, paths={}, environ={name: ""},
                                               reader=read_credentials_as_current_user)

    @unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "requires privilege drop")
    def test_default_probe_reader_drops_identity_in_one_child_and_returns_only_indexes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o755)
            token, denied = root / "token", root / "denied"
            token.write_text("private token content")
            token.chmod(0o644)
            denied.write_text("root only")
            denied.chmod(0o600)
            drop = verify_mod._run_user_preexec
            with mock.patch.object(verify_mod, "_run_user_preexec", wraps=drop) as dropping, \
                    mock.patch("subprocess.run", wraps=subprocess.run) as child:
                self.assertEqual(self.default_credential_reader([denied, token, root / "absent"]), [1])
            child.assert_called_once()
            self.assertEqual(dropping.call_args.args[0], RUN_USER)

    def test_main_records_launch_identity_then_an_immutable_terminal_record(self):
        path, payload = self.setup_request()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with real_data_untouched():
            self.assertEqual(fly_verify.main(["setup", str(path), self.command_id]), 0)
        self.assertFalse(path.exists(), "the request is consumed by the trusted parent")
        launch = json.loads((self.work / "launch.json").read_text())
        terminal = json.loads((self.work / "terminal.json").read_text())
        self.assertEqual(launch["schema"], fly_verify.CELL_LAUNCH_SCHEMA)
        self.assertEqual(launch["parent"], {"pid": os.getpid(), "starttime": 500, "boot_id": "boot-1"})
        self.assertEqual(terminal["parent"], launch["parent"])
        self.assertEqual((terminal["schema"], terminal["protocol"], terminal["command_id"], terminal["action"]),
                         (fly_verify.CELL_TERMINAL_SCHEMA, fly_verify.CELL_PROTOCOL, self.command_id, "setup"))
        self.assertEqual(terminal["request_sha256"], digest)
        self.assertEqual(terminal["collector"], {"exit_code": 0, "error": None})
        self.assertEqual(terminal["result"], {"worktree": payload["worktree"]})
        self.assertEqual(git(Path(payload["worktree"]), "rev-parse", "HEAD"), self.head)
        self.assertEqual(oct(os.stat(self.work / "terminal.json").st_mode & 0o777), "0o600")
        with self.assertRaises(FileExistsError):
            fly_verify._write_record(self.work / "terminal.json", {"forged": True})
        self.assertEqual(json.loads((self.work / "terminal.json").read_text()), terminal)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=self.proc), terminal)
        self.assertEqual(fly_verify._trusted_terminal(
            terminal, action="setup", command_id=self.command_id, request_sha256=digest,
            operation_id=OPERATION_ID, image=CELL_IMAGE), terminal)

    @unittest.skipUnless(sys.platform == "linux", "real child-subreaper proof requires Linux")
    def test_isolated_subreaper_waits_for_a_finite_double_fork_before_returning(self):
        # Enable prctl only in this separate collector helper, never in the
        # process running PostgreSQL or the surrounding test suite. Neither
        # descendant is terminated by a timer; both exit on their own.
        root = str(Path(__file__).resolve().parents[1])
        code = f"""import json,os,sys,time
sys.path.insert(0, {root!r})
from agentos.runner.fly_verify import _enable_cell_descendant_reaping,_wait_cell_descendants
_enable_cell_descendant_reaping()
reader,writer=os.pipe()
pid=os.fork()
if pid==0:
    os.close(reader)
    os.setsid()
    if os.fork()==0:
        time.sleep(0.05)
        os.write(writer,b'finished')
        os.close(writer)
        os._exit(0)
    os.close(writer)
    os._exit(0)
os.close(writer)
reaped=_wait_cell_descendants()
finished=os.read(reader,32)
os.close(reader)
print(json.dumps({{'reaped':reaped,'finished':finished.decode()}}))
"""
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"reaped": 2, "finished": "finished"})

    def test_post_primary_cleanup_is_not_used_for_an_ordinary_host_command(self):
        process = mock.Mock()
        with mock.patch.object(fly_verify, '_stop_cell_run_user') as stop, \
                mock.patch.object(fly_verify, '_wait_cell_descendants') as wait, \
                mock.patch.object(Path, 'iterdir') as scan:
            self.assertEqual(fly_verify._wait_contained_process(process, None), (0, False))
        process.communicate.assert_called_once_with()
        stop.assert_not_called()
        wait.assert_not_called()
        scan.assert_not_called()

    def test_uid_wide_cleanup_refuses_an_unmarked_host_or_a_different_identity(self):
        with mock.patch.object(fly_verify.sys, 'platform', 'linux'), \
                mock.patch('os.geteuid', return_value=0), mock.patch('os.fork') as fork:
            for user, marker in ((RUN_USER, ''), ({**RUN_USER, 'uid': 10002}, 'machine-cell')):
                with self.subTest(user=user, marker=marker), \
                        mock.patch.dict(os.environ, {verify_mod.VERIFICATION_CONTAINMENT_ENV: marker}), \
                        self.assertRaisesRegex(fly_verify.CheckCellError, 'descendant_cleanup_unavailable'):
                    fly_verify._stop_cell_run_user(user)
        fork.assert_not_called()

    def test_post_primary_cleanup_repeats_until_no_cell_uid_survives(self):
        order = []
        process = mock.Mock()
        process.communicate.side_effect = lambda: order.append('primary-returned')
        survivor = mock.Mock(name='10001')
        survivor.name = '10001'
        survivor.stat.return_value.st_uid = fly_verify.CELL_RUN_UID
        with mock.patch.object(Path, 'iterdir', side_effect=[[survivor], [survivor], []]), \
                mock.patch('os.waitpid', side_effect=[(0, 0), (50, 0), (0, 0), (51, 0), ChildProcessError]), \
                mock.patch.object(fly_verify, '_stop_cell_run_user',
                                  side_effect=lambda user: order.append('stopped')) as stop, \
                mock.patch.object(fly_verify, '_wait_cell_descendants', return_value=0) as wait, \
                mock.patch.object(fly_verify.time, 'sleep'):
            self.assertEqual(fly_verify._wait_contained_process(process, RUN_USER), (2, True))
        self.assertEqual(order, ['primary-returned', 'stopped', 'stopped'])
        self.assertEqual(stop.call_args_list, [mock.call(RUN_USER), mock.call(RUN_USER)])
        wait.assert_called_once_with()
        process.communicate.side_effect = RuntimeError('primary state unknown')
        with mock.patch.object(fly_verify, '_stop_cell_run_user') as stop, \
                mock.patch.object(Path, 'iterdir') as scan, self.assertRaisesRegex(RuntimeError, 'unknown'):
            fly_verify._wait_contained_process(process, RUN_USER)
        stop.assert_not_called()
        scan.assert_not_called()

    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0 and
        os.environ.get(verify_mod.VERIFICATION_CONTAINMENT_ENV) == 'machine-cell',
        'requires root in the disposable credential-free check cell')
    def test_primary_overrun_finishes_then_persistent_double_fork_is_killed_and_reaped(self):
        # This separate collector owns every child it reaps. The surrounding
        # test process and a root-owned sentinel are outside its child tree.
        sentinel = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])
        self.addCleanup(sentinel.wait)
        self.addCleanup(sentinel.terminate)
        control = self.tmp / 'trusted-control'
        control.write_text('root control')
        control.chmod(0o600)
        root = str(Path(__file__).resolve().parents[1])
        candidate = """import os,sys,time
pid=os.fork()
if pid==0:
    os.setsid()
    if os.fork()==0:
        with open(sys.argv[1],'w') as record:
            record.write(str(os.getpid()))
        while True:
            time.sleep(1)
    os._exit(0)
os.waitpid(pid,0)
while not os.path.exists(sys.argv[1]):
    time.sleep(.001)
time.sleep(.08)
print('primary-finished',flush=True)
"""
        code = f"""import json,os,sys,tempfile,time
from pathlib import Path
sys.path.insert(0,{root!r})
from agentos.runner import fly_verify,verify
fly_verify._enable_cell_descendant_reaping()
with tempfile.TemporaryDirectory() as directory:
    scratch=Path(directory)
    scratch.chmod(0o755)
    private=scratch/'private'
    private.mkdir()
    os.chown(private,10001,10001)
    pidfile=private/'daemon.pid'
    start=time.monotonic()
    result=verify._run_contained_process([sys.executable,'-I','-c',{candidate!r},str(pidfile)],
        cwd=scratch,env={{'PATH':'/usr/local/bin:/usr/bin:/bin'}},timeout=.001,
        run_user=dict(fly_verify.CELL_RUN_USER))
    elapsed=time.monotonic()-start
    daemon=int(pidfile.read_text())
    assert not Path('/proc',str(daemon)).exists(), 'orphan survived collection'
    assert fly_verify._wait_cell_descendants()==0, 'unreaped descendant'
    assert os.geteuid()==0, 'collector lost its trusted identity'
    print(json.dumps({{'exit_code':result.exit_code,'timed_out':result.timed_out,
        'stdout':result.stdout.decode(),'reaped':result.descendant_survivors_reaped,
        'forced':result.reap_forced,'elapsed':elapsed}}))
"""
        result = subprocess.run([sys.executable, '-I', '-c', code], capture_output=True,
                                text=True, check=True, timeout=15)
        facts = json.loads(result.stdout)
        self.assertEqual((facts['exit_code'], facts['timed_out'], facts['stdout']),
                         (0, False, 'primary-finished\n'))
        self.assertEqual(facts['reaped'], 1)
        self.assertTrue(facts['forced'])
        self.assertGreaterEqual(facts['elapsed'], .08)
        self.assertIsNone(sentinel.poll(), 'cleanup must not signal a root process')
        self.assertEqual(control.read_text(), 'root control')
        self.assertEqual(control.stat().st_uid, 0)

    def test_tests_never_change_the_real_data_directory(self):
        with tempfile.TemporaryDirectory() as directory, real_data_untouched() as calls:
            os.chmod(directory, 0o700)
            os.chown('/data', 0, 0)
            os.chmod('/data', 0o755)
            self.assertEqual(Path(directory).stat().st_mode & 0o777, 0o700)
        self.assertEqual(calls, [('chown', 0, 0), ('chmod', 0o755)])
        with mock.patch.object(fly_verify.sys, 'platform', 'linux'), \
                mock.patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=0o40755)), \
                mock.patch('subprocess.run'), mock.patch('os.makedirs'), mock.patch('os.unlink'), \
                real_data_untouched() as calls:
            fly_verify._setup({'repository': '/data/agentos/repo', 'worktree': '/data/agentos/wt',
                               'output_root': '/data/agentos/out', 'bundle': '/tmp/stage', 'head_commit': self.head})
        self.assertEqual(calls, [('chown', 0, 0), ('chmod', 0o755)])

    def test_cell_setup_secures_only_its_ephemeral_data_ancestor(self):
        from types import SimpleNamespace
        request = {'repository': '/data/agentos/repo', 'worktree': '/data/agentos/wt',
                   'output_root': '/data/agentos/out', 'bundle': '/tmp/stage', 'head_commit': self.head}
        with mock.patch.object(fly_verify.sys, 'platform', 'linux'), mock.patch('os.chown') as chown, \
                mock.patch('os.chmod') as chmod, mock.patch('os.makedirs'), mock.patch('os.unlink'), \
                mock.patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=0o40755)), \
                mock.patch('subprocess.run'):
            fly_verify._setup(request)
        chown.assert_called_once_with('/data', 0, 0)
        chmod.assert_called_once_with('/data', 0o755)

    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0 and
        os.environ.get(verify_mod.VERIFICATION_CONTAINMENT_ENV) == 'machine-cell',
        'requires root in the disposable credential-free check cell')
    def test_linux_run_user_cannot_rename_data_candidate_or_replace_evidence(self):
        layout = Path('/data') / ('agentos-proof-' + uuid.uuid4().hex)
        self.addCleanup(shutil.rmtree, layout, True)
        self.addCleanup(shutil.rmtree, layout.with_name(layout.name + '-moved'), True)
        bundle = self.tmp / 'source.bundle'
        bundle.write_bytes(repository_bundle(str(self.repo), self.head))
        os.chown('/data', 10001, 10001)  # the worker image's original directory owner
        fly_verify._setup({'repository': str(layout / 'repo'), 'worktree': str(layout / 'wt'),
            'output_root': str(layout / 'out'), 'bundle': str(bundle), 'head_commit': self.head})
        self.tmp.chmod(0o755)
        attempts = [(str(layout), str(layout.with_name(layout.name + '-moved'))),
                    (str(layout / 'out'), str(layout / 'replaced'))]
        code = ('import os,json; denied=[]\nfor old,new in ' + repr(attempts) + ':\n'
                ' try: os.rename(old,new)\n except PermissionError: denied.append(old)\n'
                'print(json.dumps(denied)); assert len(denied)==2')
        result = verify_mod._run_contained_process([sys.executable, '-I', '-c', code],
            cwd=self.tmp, env={'PATH': '/usr/local/bin:/usr/bin:/bin'}, timeout=5, run_user=RUN_USER)
        self.assertEqual(result.exit_code, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout), [row[0] for row in attempts])
        self.assertEqual(Path('/data').stat().st_uid, 0)
        self.assertEqual(Path('/data').stat().st_mode & 0o777, 0o755)
        self.assertEqual((layout / 'out').stat().st_uid, 0)

    def test_a_malformed_or_rebound_request_fails_closed_in_the_terminal_record(self):
        for name, overrides in (("extra", {"uid": 0}), ("protocol", {"protocol": "check-cell-helper.v0"}),
                                ("command", {"command_id": "b" * 32}), ("path", {"worktree": "relative/wt"}),
                                ("commit", {"head_commit": "HEAD"})):
            with self.subTest(name=name):
                work = Path(self.work_root + self.command_id)
                work.mkdir(mode=0o700, exist_ok=True)
                for record in ("launch.json", "terminal.json"):
                    (work / record).unlink(missing_ok=True)
                path, _payload = self.setup_request(**overrides)
                self.assertEqual(fly_verify.main(["setup", str(path), self.command_id]), 0)
                terminal = json.loads((work / "terminal.json").read_text())
                self.assertEqual(terminal["collector"]["exit_code"], 1)
                self.assertIn("check_cell.request_invalid", terminal["collector"]["error"])
                with self.assertRaisesRegex(fly_verify.CheckCellError, "setup_failed: ValueError"):
                    fly_verify._trusted_terminal(terminal, action="setup", command_id=self.command_id,
                                                 request_sha256=terminal["request_sha256"], operation_id=OPERATION_ID,
                                                 image=CELL_IMAGE)
        self.assertEqual(fly_verify.main(["run", "/nonexistent", "zz"]), 64)

    def test_a_vanished_or_reused_parent_is_lost_and_never_running(self):
        parent = {"pid": 4242, "starttime": 100, "boot_id": "boot-1"}
        fly_verify._write_record(self.work / "launch.json", {"schema": fly_verify.CELL_LAUNCH_SCHEMA,
                                                              "parent": parent, "started_at": 123.0})
        proc = fake_proc(self.tmp / "proc2", 4242, 100)
        state = fly_verify.collector_state(self.command_id, 0, proc_root=proc)
        self.assertEqual(state, {"running": True, "parent": parent, "started_at": 123.0},
                         "a live recorded parent retains its launch time")
        for state in ('Z', 'X', 'x'):
            path = proc / '4242/stat'
            path.write_text(path.read_text().replace(') S ', ') ' + state + ' '))
            self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=proc)['reason'],
                             'collector_parent_gone')
            fake_proc(proc, 4242, 100)
        fake_proc(proc, 4242, 999)
        state = fly_verify.collector_state(self.command_id, 0, proc_root=proc)
        self.assertEqual((state["lost"], state["reason"]), (True, "collector_parent_gone"), "PID reuse is not liveness")
        fake_proc(proc, 4242, 100, boot_id="boot-2")
        self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=proc)["reason"],
                         "collector_parent_gone", "a reboot replaced every process")
        (proc / "4242" / "stat").unlink()
        self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=proc)["reason"],
                         "collector_parent_gone")
        (self.work / "launch.json").unlink()
        self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=proc)["reason"],
                         "launch_record_missing", "no record is not running")
        self.assertEqual(fly_verify.collector_state("not-a-command-id", 0, proc_root=proc)["reason"],
                         "command_id_invalid")
        fly_verify._write_record(self.work / "terminal.json", {"schema": fly_verify.CELL_TERMINAL_SCHEMA, "done": 1})
        self.assertEqual(fly_verify.collector_state(self.command_id, 0, proc_root=proc)["done"], 1,
                         "a terminal record outlives its parent")
        with self.assertRaisesRegex(fly_verify.CheckCellError, "collector_lost"):
            fly_verify._trusted_terminal({"running": False, "lost": True, "reason": "collector_parent_gone"},
                                         action="run", command_id=self.command_id, request_sha256="x",
                                         operation_id=OPERATION_ID, image=CELL_IMAGE)

    def test_unprivileged_control_directories_and_records_are_never_trusted(self):
        fly_verify._write_record(self.work / 'terminal.json', {'forged': True})
        if os.geteuid() == 0:
            for target in (self.work, self.work / 'terminal.json'):
                os.chown(target, 10001, 10001)
                try:
                    self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')
                finally:
                    os.chown(target, 0, 0)
            return
        for owners in ((10001,), (0, 10001)):
            identities = iter(owners)
            def metadata(descriptor):
                fields = list(self.real_fstat(descriptor))
                fields[4] = next(identities)
                return os.stat_result(fields)
            with self.subTest(owners=owners), mock.patch.object(fly_verify.os, 'fstat', side_effect=metadata):
                self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')

    def test_symlink_and_nonprivate_control_records_are_refused(self):
        terminal = self.work / 'terminal.json'
        fly_verify._write_record(terminal, {'forged': True})
        terminal.chmod(0o644)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')
        terminal.chmod(0o600)
        self.work.chmod(0o755)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')
        self.work.chmod(0o700)
        moved = self.tmp / 'other.json'
        terminal.rename(moved)
        terminal.symlink_to(moved)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')
        terminal.unlink()
        os.mkfifo(terminal, 0o600)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')
        terminal.unlink()
        directory = self.work.with_name('other-directory')
        self.work.rename(directory)
        self.work.symlink_to(directory, target_is_directory=True)
        self.assertEqual(fly_verify.collector_state(self.command_id, 0)['reason'], 'record_untrusted')


SWEEP_NOW = 1_800_000_000.0


def stamp(seconds_ago):
    from datetime import datetime, timezone
    moment = datetime.fromtimestamp(SWEEP_NOW - seconds_ago, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class SweepGraph:
    """Verification Events produced by Runs, as ``service.graph`` serves them."""

    def __init__(self):
        self.produced, self.fail = {}, None

    def add(self, run, kind, operation, seconds_ago, mission="mission-1"):
        node = SimpleNamespace(created_at=stamp(seconds_ago), payload={
            "kind": kind, "operation_id": operation, "binding": {"run": run, "mission": mission}})
        self.produced.setdefault(run, []).append(node)

    def operation(self, run, operation, *, intent_ago, newest_ago, mission="mission-1"):
        self.add(run, "verification.operation.intent", operation, intent_ago, mission)
        self.add(run, "verification.command.result", operation, newest_ago, mission)

    def command(self, run, operation, seconds_ago):
        """The command intent ``operation`` (a SweptOperation) recorded for its only command."""
        key = "test:0"
        request = {"action": "run", "operation_id": operation.operation_id, "image": CELL_IMAGE}
        self.produced.setdefault(run, []).append(SimpleNamespace(created_at=stamp(seconds_ago), payload={
            "kind": "verification.command.intent", "operation_id": operation.operation_id,
            "binding": operation.bound, "command_key": key, "data": {
                "cell_command_id": hashlib.sha256(operation.command_id(key).encode()).hexdigest()[:32],
                "request_sha256": hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest(),
                "request": request, "expected_duration_seconds": 600}}))

    def iter_events(self, *, kind, batch_size=500):
        if self.fail:
            raise self.fail
        return [node for nodes in self.produced.values() for node in nodes if node.payload["kind"] == kind]

    def produced_events(self, node_id, *, kind):
        return [node for node in self.produced.get(node_id, []) if node.payload["kind"] == kind]


class SweepService:
    def __init__(self, graph, missions=None):
        self.graph, self.missions, self.events = graph, missions or {}, []
        self.state_root = Path(tempfile.gettempdir())
        # The registry's answer for a Run's supervisor: alive, gone, or unreadable.
        self.supervisor = False
        self.registry = SimpleNamespace(get=self._registered)

    def _registered(self, run_id):
        if isinstance(self.supervisor, Exception):
            raise self.supervisor
        return SimpleNamespace(supervisor_alive=lambda: True) if self.supervisor else None

    def _maybe_mission_row(self, mission_id):
        return self.missions.get(mission_id)

    def _mission_row(self, mission_id):
        return self.missions[mission_id]

    def _event(self, run_id, kind, detail):
        self.events.append((run_id, kind, detail))


class SweepApi:
    """The check app's Machines API: a census and the stop calls it receives."""

    def __init__(self, rows, machines=None, stop=None):
        self.rows, self.calls = rows, []
        # One Machine's own answer, (status, body), by id; any other is 404.
        self.machines, self.stop = machines or {}, stop

    def _call(self, host, method, path, payload=None, **kwargs):
        self.calls.append((host.fly.app, method, path))
        if method == "GET" and path == "/machines":
            if isinstance(self.rows, Exception):
                raise self.rows
            return copy.deepcopy(self.rows)
        if method == "POST" and path.endswith("/stop"):
            if self.stop is not None:
                raise self.stop
            return {}
        raise AssertionError((method, path))

    @contextmanager
    def deadline(self, host, seconds, code="t", leg="transfer"):
        yield

    def _api(self, host):
        return self

    def raw(self, method, path):
        self.calls.append(("agentos-check-cell", method, path))
        return self.machines.get(path.rsplit("/", 1)[1], (404, b"not found"))

    def stops(self):
        return [path for _, method, path in self.calls if method == "POST"]


def cell(machine, operation, *, state="started", role="check-cell"):
    return {"id": machine, "state": state,
            "config": {"metadata": {"agentos_role": role, "agentos_verification": operation}}}


class SweptOperation(FakeOperation):
    """An interrupted operation as VerificationObservation exposes it: its
    cell and one dispatched command whose result was never recorded."""

    def __init__(self, output_root, machine):
        super().__init__("c" * 40)
        self.bound = {**self.bound, "run": "run-1", "mission": "mission-1", "manifest_id": machine}
        self.operation_id = content_digest(self.bound)
        self.record("verification.operation.intent", {
            "protocol": fly_verify.CELL_PROTOCOL, "app": "agentos-check-cell", "image": CELL_IMAGE,
            "repository_root": str(output_root.parent), "worktree": str(output_root.parent),
            "output_root": str(output_root), "guest": {}, "environment": {}})
        self.record("verification.operation.dispatch", {})
        self.record("verification.operation.machine", {"machine_id": machine})
        self.record("verification.command.intent", {}, command_key="test:0")
        self.record("verification.command.dispatch", {}, command_key="test:0")

    @property
    def intent(self):
        return self.lookup("verification.operation.intent")

    def record_result(self, payload, *, command_key=None):
        kind = "verification.operation.result" if command_key is None else "verification.command.result"
        return self.record(kind, payload, command_key=command_key)

    def settled(self):
        return [kind for kind in ("verification.operation.result", "verification.operation.cleanup")
                if self.lookup(kind) is not None]


class OrphanCellSweepTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {fly_verify.APP_ENV: "agentos-check-cell"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.graph = SweepGraph()
        self.service = SweepService(self.graph)
        self.card, self.operations = None, {}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        recovery = "agentos.storage.pipeline_choice_service."
        for target, replacement in (
                ("agentos.storage.startup_reconcile.pending", lambda service, pipelines_only=False: [
                    {**row, "mission_id": mission} for mission, row in service.missions.items()]),
                (recovery + "open_recovery_card", lambda service, row: (
                    self.card if self.card == row["run_id"] else None)),
                (recovery + "unresolved_verification_operations", lambda service, run_id=None: [
                    {"run_id": "run-1", "operation_id": identity, "intent_event": "intent",
                     "cleanup_only": operation.lookup("verification.operation.result") is not None}
                    for identity, operation in self.operations.items()
                    if operation.lookup("verification.operation.cleanup") is None]),
                (recovery + "VerificationObservation", lambda service, run_id, identity: self.operations[identity])):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sweep(self, rows, **answers):
        api = SweepApi(rows, **answers)
        return fly_verify.sweep_orphan_cells(self.service, transport=api, now=SWEEP_NOW), api

    def verifying(self, *, card=False, supervisor=False):
        """Build mission-1 verifying run-1; ``card`` leaves its recovery card open."""
        self.service.missions = {"mission-1": {"state": "VERIFYING", "run_id": "run-1", "workflow_version": 7}}
        self.card, self.service.supervisor = ("run-1" if card else None), supervisor

    def interrupted(self, machine="m-old", *, newest_ago=fly_verify.ORPHAN_CELL_AGE_SECONDS + 600):
        operation = SweptOperation(self.tmp / machine, machine)
        self.operations[operation.operation_id] = operation
        self.graph.operation("run-1", operation.operation_id, intent_ago=newest_ago + 60, newest_ago=newest_ago)
        self.graph.command("run-1", operation, newest_ago + 30)
        return operation

    def test_an_old_orphan_is_stopped_once_with_one_event(self):
        old = fly_verify.ORPHAN_CELL_AGE_SECONDS + 600
        self.graph.operation("run-1", "op-old", intent_ago=old + 3600, newest_ago=old)
        report, api = self.sweep([cell("m-old", "op-old"), cell("m-gone", "op-old", state="stopped"),
                                  cell("w-host", "op-old", role="worker")])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(api.stops(), ["/machines/m-old/stop"])
        self.assertEqual(api.calls[0], ("agentos-check-cell", "GET", "/machines"))
        self.assertEqual(self.service.events, [("run-1", "check_cell.orphan_stopped",
                                                {"machine_id": "m-old", "operation_id": "op-old",
                                                 "age_seconds": old})])
        self.assertEqual([item["machine_id"] for item in report["stopped"]], ["m-old"])
        self.assertFalse(any(method == "DELETE" for _, method, _ in api.calls))

    def test_a_recent_verification_event_keeps_the_cell(self):
        self.graph.operation("run-1", "op-live", intent_ago=3 * 86400,
                             newest_ago=fly_verify.ORPHAN_CELL_AGE_SECONDS - 60)
        report, api = self.sweep([cell("m-live", "op-live")])
        self.assertEqual(api.stops(), [])
        self.assertEqual(self.service.events, [])
        self.assertEqual(report["kept"][0]["reason"], "recent_event")

    def test_the_current_run_of_a_verifying_build_keeps_its_cell(self):
        self.graph.operation("run-1", "op-verifying", intent_ago=4 * 86400, newest_ago=3 * 86400)
        self.service.missions = {"mission-1": {"state": "VERIFYING", "run_id": "run-1"}}
        self.service.supervisor = True  # Without an open recovery card, a live supervisor is a live owner.
        report, api = self.sweep([cell("m-verifying", "op-verifying")])
        self.assertEqual(api.stops(), [])
        self.assertEqual(self.service.events, [])
        self.assertEqual(report["kept"][0]["reason"], "verifying")
        # The same Build verifying a newer Run does not protect the old cell.
        self.service.missions = {"mission-1": {"state": "VERIFYING", "run_id": "run-2"}}
        _, api = self.sweep([cell("m-verifying", "op-verifying")])
        self.assertEqual(api.stops(), ["/machines/m-verifying/stop"])

    def test_an_interrupted_verifying_run_loses_its_old_cell(self):
        """An open recovery card for the Run, or no live supervisor at all, shows its advance stopped."""
        for card, supervisor, evidence in ((True, True, "recovery_card"), (True, False, "recovery_card"),
                                           (False, False, "no_live_advance")):
            with self.subTest(card=card, supervisor=supervisor):
                self.setUp()
                operation = self.interrupted()
                self.verifying(card=card, supervisor=supervisor)
                report, api = self.sweep([cell("m-old", operation.operation_id)])
                self.assertEqual(api.stops(), ["/machines/m-old/stop"])
                self.assertEqual([item["interrupted"] for item in report["stopped"]], [evidence])
                self.assertEqual([detail["interrupted"] for _, _, detail in self.service.events], [evidence])
                # A stopping cell is still listed: nothing settles until it is gone.
                self.assertEqual((report["settled"], operation.settled()), ([], []))

    def test_a_live_advance_keeps_its_old_cell_beside_a_stale_recovery_card(self):
        from agentos.storage.pipeline_restart import advancing
        operation, gone = self.interrupted(), self.interrupted("m-gone")
        self.verifying(card=True)
        with advancing("run-1"):
            report, api = self.sweep([cell("m-old", operation.operation_id)])
        self.assertEqual((api.stops(), self.service.events), ([], []))
        self.assertEqual(report["kept"][0]["reason"], "advance_live")
        # An old operation whose cell is already gone is not settled under it either.
        self.assertEqual((report["settled"], gone.settled()), ([], []))
        self.assertEqual([path for _, _, path in api.calls], ["/machines"])

    def test_an_unreadable_owner_keeps_the_cell_even_beside_a_recovery_card(self):
        operation, gone = self.interrupted(), self.interrupted("m-gone")
        self.verifying(card=True, supervisor=RuntimeError("registry fenced"))
        report, api = self.sweep([cell("m-old", operation.operation_id)])
        self.assertEqual((api.stops(), self.service.events), ([], []))
        self.assertEqual(report["kept"][0]["reason"], "ownership_unknown")
        self.assertEqual((report["settled"], gone.settled()), ([], []))

    def test_recent_operations_of_an_interrupted_run_are_untouched(self):
        recent = fly_verify.ORPHAN_CELL_AGE_SECONDS - 60
        listed, gone = self.interrupted(newest_ago=recent), self.interrupted("m-gone", newest_ago=recent)
        self.verifying(card=True)
        report, api = self.sweep([cell("m-old", listed.operation_id)])
        self.assertEqual(report["kept"][0]["reason"], "recent_event")
        self.assertEqual((report["settled"], listed.settled(), gone.settled()), ([], [], []))
        self.assertEqual([path for _, _, path in api.calls], ["/machines"])

    def test_a_cell_confirmed_gone_settles_its_operation_once(self):
        from agentos.storage.pipeline_choice_service import LOST_COMMANDS
        for card, supervisor in ((True, True), (False, False)):
            with self.subTest(card=card):
                self.setUp()
                operation = self.interrupted()
                self.verifying(card=card, supervisor=supervisor)
                self.sweep([cell("m-old", operation.operation_id)])
                report, _ = self.sweep([cell("m-old", operation.operation_id, state="stopped")])
                self.assertEqual((report["settled"], operation.settled()), ([], []))
                report, api = self.sweep([])
                self.assertEqual([item["action"] for item in report["settled"]], ["verification_cell_lost"])
                self.assertEqual(operation.lookup("verification.operation.result").payload["data"],
                                 {"command_keys": [], "machine_id": "m-old", LOST_COMMANDS: ["test:0"]})
                self.assertEqual(operation.lookup("verification.operation.cleanup").payload["data"],
                                 {"machine_id": "m-old", "confirmed_absent": True})
                self.assertEqual({method for _, method, _ in api.calls}, {"GET"})
                records = dict(operation.records)
                report, api = self.sweep([])
                self.assertEqual((report["settled"], operation.records), ([], records))
                self.assertEqual([path for _, _, path in api.calls], ["/machines"])

    def test_failed_or_inconclusive_observations_settle_nothing_and_dispatch_nothing(self):
        stopped = json.dumps({"id": "m-old", "state": "stopped", "config": {}}).encode()
        cases = (
            ("stop failed", [cell("m-old", None)], {"stop": RuntimeError("Machines API 500")}),
            ("still listed", [cell("m-old", None, state="stopping")], {}),
            ("observation failed", [], {"machines": {"m-old": (500, b"")}}),
            ("observation malformed", [], {"machines": {"m-old": (200, b"{}")}}),
            ("cell not ours", [], {"machines": {"m-old": (200, stopped)}}),
        )
        for name, rows, answers in cases:
            with self.subTest(name):
                self.setUp()
                operation = self.interrupted()
                self.verifying(card=True)
                for row in rows:
                    row["config"]["metadata"]["agentos_verification"] = operation.operation_id
                report, api = self.sweep(rows, **answers)
                self.assertEqual(operation.settled(), [])
                self.assertFalse(any(method == "DELETE" for _, method, _ in api.calls))
                if not rows:
                    self.assertEqual([item["action"] for item in report["settled"]],
                                     ["verification_observation_blocked"])
                # The unknown command still refuses another one on the same operation.
                operation.record("verification.command.intent", {}, command_key="test:1")
                with self.assertRaisesRegex(ServiceError, "prior_command_unknown"):
                    operation.claim_dispatch(command_key="test:1")

    def test_a_failed_graph_read_stops_nothing(self):
        old = fly_verify.ORPHAN_CELL_AGE_SECONDS * 2
        self.graph.operation("run-1", "op-old", intent_ago=old, newest_ago=old)
        self.graph.fail = ServiceError("verification.operation_record_conflict")
        report, api = self.sweep([cell("m-old", "op-old")])
        self.assertEqual(report["status"], "blocked")
        self.assertIn("verification.operation_record_conflict", report["reason"])
        self.assertEqual(api.stops(), [])
        self.assertEqual(self.service.events, [])

    def test_a_malformed_or_failed_machine_listing_stops_nothing(self):
        old = fly_verify.ORPHAN_CELL_AGE_SECONDS * 2
        self.graph.operation("run-1", "op-old", intent_ago=old, newest_ago=old)
        for rows in ({"machines": [cell("m-old", "op-old")]}, RuntimeError("Machines API 500")):
            report, api = self.sweep(rows)
            self.assertEqual(report["status"], "blocked")
            self.assertEqual(api.stops(), [])
        self.assertEqual(self.service.events, [])

    def test_an_unknown_operation_keeps_its_cell(self):
        old = fly_verify.ORPHAN_CELL_AGE_SECONDS * 2
        self.graph.operation("run-1", "op-known", intent_ago=old, newest_ago=old)
        report, api = self.sweep([cell("m-stray", "op-unknown"), cell("m-bare", None)])
        self.assertEqual(api.stops(), [])
        self.assertEqual(self.service.events, [])
        self.assertEqual([item["reason"] for item in report["kept"]], ["operation_unknown"] * 2)

    def test_no_check_app_lists_nothing(self):
        with mock.patch.dict(os.environ, {fly_verify.APP_ENV: ""}):
            report, api = self.sweep([cell("m-old", "op-old")])
        self.assertEqual(report["status"], "disabled")
        self.assertEqual(api.calls, [])


if __name__ == "__main__":
    unittest.main()
