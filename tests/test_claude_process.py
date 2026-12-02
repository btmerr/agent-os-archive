"""Host proofs with disposable executable children, pipes and durable graphs.

No provider, service, credentials store or network is contacted. The runner is
driven synchronously; its cancellation callback also models owner graph writes.
Every child is launched from ClaudeAdapter.prepare_permission_run's command: a
synthetic sandbox-exec, the real environment cleaner, then the exact launch.
"""

from dataclasses import replace
from io import BytesIO
import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from unittest import mock
from uuid import uuid4

from agentos import tool_interrupts
from agentos.runner import sandbox
from agentos.runner.adapter import AdapterError, RunContext
from agentos.runner.claude import (
    CLAUDE_ISOLATION_ARGV, ClaudeAdapter, ClaudePermissionBridge, REPLY_EVENT,
)
from agentos.runner.claude_process import (
    ClaudeProcessAuthority, ClaudeProcessError, run_claude_process,
)
from agentos.runner.claude_transport import ClaudeTransportError, CLOSED_EVENT
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


CHILD = r'''
import json, os, select, signal, subprocess, sys, time
from pathlib import Path

root = Path.cwd()
mode = os.environ.get("FIXTURE_MODE", "normal")
root.joinpath("identity").write_text(json.dumps({
    "pid": os.getpid(), "pgid": os.getpgid(0), "sid": os.getsid(0),
    "cwd": str(root), "state_root": os.environ.get("AGENTOS_STATE_ROOT"),
    "path": os.environ.get("PATH"), "bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE"),
    "credential": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
    "ambient": os.environ.get("AMBIENT_RUNNER_SETTING"),
    "graph_authority": os.environ.get("AGENTOS_CLAUDE_AUTHORITY_SECRET"),
    "credential_fd": os.environ.get("AGENTOS_CREDENTIAL_FD"),
    "egress": os.environ.get("EGRESS_FIXTURE")}))
grandchild = None
if mode == "descendant":
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    root.joinpath("descendant").write_text(str(grandchild.pid))
    def stop(signum, frame):
        grandchild.wait(timeout=2)
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
if mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

os.write(1, b"ordinary \xce")
os.write(1, b"\xbb\r\n")
os.write(2, b"stderr diagnostic\n")
prompt = json.loads(sys.stdin.readline())
root.joinpath("prompt.json").write_text(json.dumps(prompt))

def emit(value):
    os.write(1, json.dumps(value).encode() + b"\n")

def request(number=1, command="original"):
    return {"type": "control_request", "request_id": "req-" + str(number),
            "run_id": "provider-selected-run", "session_id": "provider-selected-session",
            "storage": {"dsn": "provider-selected-storage"},
            "request": {"subtype": "can_use_tool", "tool_name": "Bash",
                        "input": {"command": command}, "tool_use_id": "tool-" + str(number)}}

def reply():
    value = json.loads(sys.stdin.readline())
    response = value["response"]["response"]
    with root.joinpath("responses").open("a") as out:
        out.write(json.dumps(value) + "\n")
    if response["behavior"] == "allow":
        with root.joinpath("executions").open("a") as out:
            out.write(json.dumps(response["updatedInput"]) + "\n")
    return response

if mode == "broken_stdin":
    os.close(0)
emit(request())
if mode == "duplicate":
    emit(request())
if mode == "malformed":
    os.write(1, b'{"type":"control_request",\n')
if mode == "disconnect":
    os.close(1)
if mode in ("malformed", "disconnect", "broken_stdin", "descendant", "ignore_term"):
    time.sleep(60)
else:
    reply()
    if mode == "edit":
        emit(request(2, "edited"))
        reply()
    if mode == "duplicate":
        emit(request())
        # Any replay becomes an observable second execution in this child.
        if select.select([sys.stdin], [], [], 0.2)[0]:
            reply()
    emit({"type": "result", "result": "done"})
    os.write(1, b"trailing diagnostic")
    os.write(2, b"trailing stderr")
'''

# Stands in for sandbox-exec: insists on a written profile, records it, execs.
SANDBOX = '''#!/bin/sh
[ "$1" = -f ] && [ -f "$2" ] || exit 97
printf %s "$2" > sandbox-ran
shift 2
exec "$@"
'''
AUTO_APPROVAL = {"acceptEdits", "bypassPermissions", "dontAsk", "--allowedTools",
                 "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}


class ClaudeProcessFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        for name, source, mode in (("claude-fixture", f"#!{sys.executable}\n" + CHILD, 0o700),
                                   ("synthetic-sandbox-exec", SANDBOX, 0o700),
                                   ("claude-oauth-token", "disposable-fixture-token\n", 0o600)):
            (self.root / name).write_text(source)
            (self.root / name).chmod(mode)
        self.adapter = ClaudeAdapter(executable=self.root / "claude-fixture", state_root_path=self.root)
        self.context = RunContext(worktree=self.root, run_dir=self.root / "run",
                                  prompt_path=self.root / "run" / "prompt")
        self.context.run_dir.mkdir()
        self.launch = self.adapter.permission_launch(
            worktree=self.root, run_id="run-child", session_id=str(uuid4()))
        self.authority = ClaudeProcessAuthority(self.launch.run_id, self.launch.session_id)
        self.prepared = self.prepare(self.context, self.launch)
        self.stdout, self.stderr = BytesIO(), BytesIO()

    def prepare(self, context, *launch, method="prepare_permission_run"):
        capability = sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")
        with mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=capability), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.root / "synthetic-sandbox-exec")), \
                mock.patch("agentos.runner.engine_credentials.worker_home", return_value=None):
            return getattr(self.adapter, method)(context, *launch)

    def run_child(self, mode="normal", **changes):
        prepared = replace(self.prepared, environment={
            **self.prepared.environment, "FIXTURE_MODE": mode, "TMPDIR": str(self.root)})
        options = dict(launch=self.launch, prepared=prepared, authority=self.authority,
                       cwd=self.root, prompt="Inspect λ", stdout=self.stdout, stderr=self.stderr,
                       hard_deadline_seconds=5, poll_interval=0.005,
                       credential_environment_keys=self.adapter.credential_environment_keys)
        options.update(changes)
        return run_claude_process(self.graph, **options)

    def held(self):
        events = select(self.graph, "Event", kinds=(f"{tool_interrupts.KIND}.held",))
        return [tool_interrupts.state(self.graph, row.payload["interrupt_id"]) for row in events]

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(
            self.graph, held["interrupt_id"], choice=choice, actor="owner",
            answer_id=f"{held['interrupt_id']}:{choice}",
            digest=held["digest"], **extra)

    def approve(self):
        for held in self.held():
            if held["status"] == "held":
                self.answer(held, "approve")
        return False

    def lines(self, name):
        path = self.root / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_reaped(self, result=None):
        identity = json.loads((self.root / "identity").read_text())
        if result is not None:
            self.assertEqual(result.pid, identity["pid"])
            self.assertTrue(result.provider_group_dead)
        self.assertEqual(identity["pgid"], identity["pid"])
        self.assertEqual(identity["sid"], identity["pid"])
        with self.assertRaises(ProcessLookupError):
            os.killpg(identity["pgid"], 0)
        self.assertIn(b"ordinary \xce\xbb\r\n", self.stdout.getvalue())
        self.assertIn(b"stderr diagnostic\n", self.stderr.getvalue())


class ClaudeProcessTest(ClaudeProcessFixture):
    def test_held_and_paused_wait_then_approval_executes_once(self):
        observations = []

        def owner():
            rows = self.held()
            if not rows:
                return False
            held = rows[0]
            if len(observations) < 3:
                self.assertEqual(self.lines("executions"), [])
                self.assertEqual(held["status"], "held")
            elif len(observations) == 3:
                self.assertIn("refused", self.answer(held, "resume"))
                self.answer(held, "approve")
                self.answer(held, "pause")
            elif len(observations) < 7:
                self.assertEqual(held["status"], "paused")
                self.assertEqual(self.lines("executions"), [])
            elif len(observations) == 7:
                self.answer(held, "resume")
            observations.append(held["status"])
            return False

        result = self.run_child(cancelled=owner)
        self.assertEqual((result.status, result.exit_code), ("succeeded", 0))
        self.assertGreaterEqual(len(observations), 8)
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual(len(self.lines("responses")), 1)
        self.assertEqual(self.held()[0]["status"], "executed")
        self.assertTrue(self.stdout.getvalue().endswith(b"trailing diagnostic"))
        self.assertTrue(self.stderr.getvalue().endswith(b"trailing stderr"))
        self.assertEqual(self.lines("prompt.json")[0]["message"]["content"], "Inspect λ")
        self.assert_reaped(result)

    def test_rejected_call_never_executes(self):
        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")
            return False

        result = self.run_child(cancelled=reject)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(self.lines("responses")[0]["response"]["response"]["behavior"], "deny")
        self.assert_reaped(result)

    def test_edit_denies_original_and_new_request_needs_fresh_approval(self):
        fresh_waits = []

        def edit_then_approve():
            for held in self.held():
                if held["status"] != "held":
                    continue
                args = held["arguments"]
                if args["request_id"] == "req-1" and args["input"]["command"] == "original":
                    successor = self.answer(held, "edit", arguments={**args, "input": {"command": "edited"}})
                    # Approving an edited successor cannot authorize either
                    # the old request or Claude's later fresh request.
                    self.answer(tool_interrupts.state(self.graph, successor["successor"]), "approve")
                elif args["request_id"] == "req-2":
                    self.assertEqual(self.lines("executions"), [])
                    fresh_waits.append(held["interrupt_id"])
                    if len(fresh_waits) == 4:
                        self.answer(held, "approve")
            return False

        result = self.run_child("edit", cancelled=edit_then_approve)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(len(fresh_waits), 4)
        self.assertEqual(self.lines("executions"), [{"command": "edited"}])
        self.assertEqual([row["response"]["response"]["behavior"] for row in self.lines("responses")],
                         ["deny", "allow"])
        self.assert_reaped(result)

    def test_duplicates_and_reconstruction_never_replay_permission(self):
        result = self.run_child("duplicate", cancelled=self.approve)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual(len(self.lines("responses")), 1)
        self.assertEqual(len(select(self.graph, "Event", kinds=(REPLY_EVENT,))), 1)
        with mock.patch("agentos.runner.claude_process._start_provider") as spawn:
            with self.assertRaisesRegex(ClaudeProcessError, "session_already_used"):
                self.run_child()
            spawn.assert_not_called()
        self.assert_reaped(result)

    def test_permission_preparation_reuses_sandbox_credentials_and_tool_environment(self):
        legacy = self.prepare(self.context, method="prepare_run")
        suffix = len(self.launch.argv)
        self.assertEqual(self.prepared.argv[-suffix:], self.launch.argv)
        prefix = (str(self.root / "synthetic-sandbox-exec"), "-f",
                  str(self.context.run_dir / "sandbox.sbpl"), *sandbox.cleaner_argv())
        self.assertEqual(self.prepared.argv[:-suffix], prefix)
        self.assertEqual(legacy.argv[:len(prefix)], prefix)
        self.assertEqual(dict(self.prepared.environment), dict(legacy.environment))
        self.assertEqual(self.prepared.environment["CLAUDE_CODE_OAUTH_TOKEN"], "disposable-fixture-token")
        self.assertEqual(self.prepared.environment["AGENTOS_STATE_ROOT"],
                         str(self.context.run_dir / "state-root"))
        self.assertIn("AGENTOS_DEPENDENCY_PREPARATION", self.prepared.environment)
        for flag in (*CLAUDE_ISOLATION_ARGV, "--strict-mcp-config", "--disable-slash-commands"):
            self.assertEqual(self.prepared.argv.count(flag), 1)
        self.assertEqual(self.prepared.argv[self.prepared.argv.index("--setting-sources") + 1], "")
        self.assertEqual(self.prepared.argv[self.prepared.argv.index("--permission-mode") + 1], "manual")
        self.assertFalse(AUTO_APPROVAL & set(self.prepared.argv))
        self.assertIn("acceptEdits", legacy.argv)
        self.assertEqual((self.prepared.stdin_mode, self.prepared.setup_artifacts), ("prompt", ("state-root",)))
        posture = dict(model="claude-fixture-model", effort="high", network=True)
        launch = self.adapter.permission_launch(
            worktree=self.root, run_id="run-posture", session_id=str(uuid4()), **posture)
        prepared = self.prepare(replace(self.context, session_id=launch.session_id, **posture), launch)
        self.assertEqual(prepared.argv[-len(launch.argv):], launch.argv)
        self.assertEqual(prepared.effective_execution_effort, "high")
        self.assertNotIn("--disallowedTools", prepared.argv)
        self.assertFalse(AUTO_APPROVAL & set(prepared.argv))

    def test_permission_preparation_rejects_bindings_and_posture_before_spawn(self):
        session = self.launch.session_id

        def launch(adapter=self.adapter, **posture):
            return adapter.permission_launch(worktree=self.root, run_id="run-child",
                                             session_id=session, **posture)

        context = replace(self.context, run_dir=self.root / "refused")
        context.run_dir.mkdir()
        argv = self.launch.argv
        cases = [(None, self.launch), (context, None), (context, replace(self.launch, run_id="")),
                 (context, replace(self.launch, run_id="run child")),
                 (context, replace(self.launch, session_id="not-a-uuid")),
                 (replace(context, session_id=str(uuid4())), self.launch),
                 (context, launch(model="claude-other")), (replace(context, model="claude-other"), self.launch),
                 (context, launch(effort="high")), (replace(context, effort="max"), launch(effort="high")),
                 (replace(context, effort="extreme"), self.launch),
                 (context, launch(network=True)), (replace(context, network=True), self.launch),
                 (context, launch(ClaudeAdapter(executable=self.root / "other-claude"))),
                 (context, replace(self.launch, argv=list(argv))),
                 (context, replace(self.launch, argv=(*argv, "--permission-mode", "bypassPermissions"))),
                 (context, replace(self.launch, argv=(*argv, "--dangerously-skip-permissions")))]
        with mock.patch("agentos.runner.claude_process._start_provider") as spawn:
            for index, (run_context, run_launch) in enumerate(cases):
                with self.subTest(case=index), self.assertRaises(AdapterError):
                    self.run_child(prepared=self.prepare(run_context, run_launch))
            spawn.assert_not_called()
        self.assertEqual(list(context.run_dir.iterdir()), [])
        self.assertEqual(select(self.graph, "Event"), [])

    def test_adapter_prepared_sandbox_environment_and_credentials_reach_child(self):
        with mock.patch.dict(os.environ, {"AMBIENT_RUNNER_SETTING": "must-not-inherit"}):
            result = self.run_child(cancelled=self.approve)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.lines("executions"), [{"command": "original"}])
        self.assertEqual((self.root / "sandbox-ran").read_text(), str(self.context.run_dir / "sandbox.sbpl"))
        identity = json.loads((self.root / "identity").read_text())
        # The child reads its cwd from the kernel, which resolves symlinks:
        # macOS /tmp and /var are links into /private.
        self.assertEqual(identity["cwd"], str(self.root.resolve()))
        self.assertEqual(identity["state_root"], str(self.context.run_dir / "state-root"))
        # The environment cleaner ran: PYTHON* dropped, git guard ahead of LAUNCH_PATH.
        self.assertIsNone(identity["bytecode"])
        guard, _, path = identity["path"].partition(":")
        self.assertIn("agentos-git-guard-", guard)
        self.assertEqual(path, sandbox.LAUNCH_PATH)
        self.assertEqual(identity["credential"], "disposable-fixture-token")
        self.assertIsNone(identity["ambient"])
        self.assertNotIn("disposable-fixture-token", str([node.payload for node in select(self.graph, "Event")]))
        self.assert_reaped(result)

    def test_invalid_authority_settings_and_credentials_fail_before_spawn(self):
        cases = [dict(authority=None), dict(authority=True),
                 dict(authority=replace(self.authority, run_id="foreign")),
                 dict(authority=replace(self.authority, session_id=str(uuid4()))),
                 dict(prepared=replace(self.prepared, argv=("/bin/false",))),
                 dict(hard_deadline_seconds=float("nan")), dict(poll_interval=0),
                 dict(poll_interval=2), dict(credential_environment_keys=()),
                 dict(cancelled=lambda: True)]
        with mock.patch("agentos.runner.claude_process._start_provider") as spawn:
            for options in cases:
                with self.subTest(options=options), self.assertRaises((RuntimeError, ValueError)):
                    self.run_child(**options)
            spawn.assert_not_called()
        self.assertEqual(select(self.graph, "Event"), [])

    def test_cancel_while_held_reaps_group_and_descendant(self):
        result = self.run_child("descendant", cancelled=lambda: bool(self.held()))
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(self.lines("executions"), [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "descendant").read_text()), 0)
        self.assert_reaped(result)

    def test_deadline_while_paused_escalates_and_reaps_term_ignoring_child(self):
        def pause():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "approve")
                    self.answer(held, "pause")
            return False

        started = time.monotonic()
        result = self.run_child("ignore_term", cancelled=pause, hard_deadline_seconds=1)
        self.assertEqual((result.status, result.exit_code), ("timed_out", -signal.SIGKILL))
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(self.held()[0]["status"], "paused")
        self.assertEqual(self.lines("executions"), [])
        self.assert_reaped(result)

    def test_malformed_transport_reaps_child_without_releasing_call(self):
        with self.assertRaises(ClaudeTransportError):
            self.run_child("malformed")
        self.assertEqual(self.lines("executions"), [])
        self.assertEqual(select(self.graph, "Event", kinds=(REPLY_EVENT,)), [])
        self.assert_reaped()

    def test_disconnect_closes_session_and_reaps_child_without_replay(self):
        with self.assertRaisesRegex(ClaudeProcessError, "disconnected"):
            self.run_child("disconnect")
        [held] = self.held()
        self.answer(held, "approve")
        self.assertEqual(select(self.graph, "Event", kinds=(REPLY_EVENT,)), [])
        self.assertEqual(len(select(self.graph, "Event", kinds=(CLOSED_EVENT,))), 1)
        self.assert_reaped()
        with self.assertRaisesRegex(ClaudeProcessError, "session_already_used"):
            self.run_child()

    def test_broken_reply_stays_in_doubt_and_is_not_replayed(self):
        with self.assertRaisesRegex(ValueError, "reply_in_doubt"):
            self.run_child("broken_stdin", cancelled=self.approve)
        self.assertEqual(self.held()[0]["status"], "in_doubt")
        self.assertEqual(len(select(self.graph, "Event", kinds=(REPLY_EVENT,))), 1)
        transport = mock.Mock()
        bridge = ClaudePermissionBridge(self.graph, transport, run_id=self.launch.run_id,
                                        session_id=self.launch.session_id)
        self.assertEqual(bridge.settle(), [])
        transport.send.assert_not_called()
        self.assert_reaped()

    def test_detached_authority_requires_private_storage_and_keeps_its_snapshot_off_disk(self):
        from agentos.runner.claude_process import detached_authority
        from agentos.storage.database import StorageError
        root = self.root / "trusted-storage"
        root.mkdir(mode=0o700)
        dsn = root / "runtime.dsn"
        dsn.write_text("postgresql://fixture:private-graph-credential@localhost/fixture")
        dsn.chmod(0o600)
        config = {"version": 1, **{key: str(uuid4()) for key in ("workspace", "principal", "project", "host")},
                  "dsn_file": str(dsn), "blobs_dir": str(root / "blobs")}
        marker = root / "postgres.json"
        marker.write_text(json.dumps(config))
        marker.chmod(0o600)

        def snapshot(authority):
            return detached_authority(self.launch, authority, run_node_id=self.launch.run_id,
                                      command=list(self.prepared.argv), cwd=self.root, stdin_mode="prompt")

        # The provider's state-root environment is intentionally unrelated.
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            with self.assertRaisesRegex(ClaudeProcessError, "authority_unavailable"):
                snapshot(self.authority)
            authority = replace(self.authority, state_root=root)
            bound = json.loads(snapshot(authority))
            self.assertEqual(bound["storage"]["dsn"], dsn.read_text())
            self.assertEqual(bound["storage"]["principal"], config["principal"])
            self.assertNotIn("private-graph-credential", str([row.payload for row in select(self.graph, "Event")]))
            dsn.chmod(0o644)
            with self.assertRaises(StorageError):
                snapshot(authority)
            dsn.chmod(0o600)
            (root / "writer-handover.json").write_text("{}")
            with self.assertRaisesRegex(ClaudeProcessError, "authority_unavailable"):
                snapshot(authority)

    def test_all_child_pipes_are_nonblocking_and_closed(self):
        from agentos.runner import claude_process

        observed = []
        original = claude_process._PipeReader.read

        def check(reader, size):
            observed.append(reader.stream)
            self.assertFalse(os.get_blocking(reader.stream.fileno()))
            return original(reader, size)

        with mock.patch.object(claude_process._PipeReader, "read", check), \
                mock.patch.object(claude_process.os, "set_blocking", wraps=os.set_blocking) as blocking:
            result = self.run_child(cancelled=lambda: bool(self.held()))
        self.assertEqual(result.status, "cancelled")
        self.assertTrue(observed)
        self.assertTrue(all(pipe.closed for pipe in observed))
        self.assertEqual(len(blocking.call_args_list), 3)
        self.assertTrue(all(call.args[1] is False for call in blocking.call_args_list))
        self.assertFalse(self.stdout.closed)
        self.assertFalse(self.stderr.closed)
        self.assert_reaped(result)


if __name__ == "__main__":
    unittest.main()
