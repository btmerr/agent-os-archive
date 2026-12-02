"""Real bidirectional pipes and durable approvals on a disposable native graph."""

from dataclasses import FrozenInstanceError, replace
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest import mock

from agentos import codex_app_server, policy, tool_interrupts
from agentos.codex_app_server import CodexAppServerClient, CodexAppServerError
from agentos.runner import codex, codex_process, egress, process, sandbox, supervisor
from agentos.runner.adapter import AdapterError, PreparedRun, RunContext
from agentos.runner.codex_process import (
    AUTHORITY_KEY, CodexProcessAuthority, CodexProcessError, CodexProcessResult,
    detached_authority, run_codex_process,
)
from agentos.runner.executor import LocalExecutor
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import wait_until
from tests.test_codex_session_resume import local_codex_service


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


CHILD = r'''
import json, os, signal, subprocess, sys
from pathlib import Path

root = Path.cwd()
mode = os.environ.get("FIXTURE_MODE", "normal")
if mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
grandchild = None
if mode == "descendant":
    grandchild = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
    root.joinpath("descendant").write_text(str(grandchild.pid))
    def stop(signum, frame):
        grandchild.wait(timeout=2)
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
root.joinpath("identity").write_text(json.dumps({
    "pid": os.getpid(), "pgid": os.getpgid(0), "sid": os.getsid(0),
    "credential": os.environ.get("OPENAI_API_KEY"),
    "codex_home": os.environ.get("CODEX_HOME"), "argv": sys.argv[1:],
    "authority": os.environ.get("AGENTOS_CODEX_AUTHORITY_SECRET"),
    "ambient": os.environ.get("AMBIENT_RUNNER_SETTING")}))
os.write(2, b"stderr diagnostic\n")

def append(name, value):
    with root.joinpath(name).open("a") as stream:
        stream.write(json.dumps(value) + "\n")

def emit(value):
    # Split a UTF-8 frame across writes to exercise byte framing.
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode()
    os.write(1, data[:3])
    os.write(1, data[3:])

def request(number=1, command="original"):
    return {"id": "approval-" + str(number),
            "method": ("item/fileChange/requestApproval" if mode == "file_change"
                       else "item/commandExecution/requestApproval"),
            "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": str(number),
                       "command": [command], "reason": "review λ",
                       "run_id": "child-cannot-select-authority"}}

def finish():
    emit({"method": "turn/completed", "params": {
        "threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed"}}})
    # The runner must close stdin before waiting for this app-server to exit.
    for line in sys.stdin:
        append("responses", json.loads(line))
    os.write(1, b"trailing stdout")
    os.write(2, b"trailing stderr")
    sys.exit(0)

if mode == "handshake_hang":
    signal.pause()
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method:
        append("requests", message)
    if method == "initialize":
        emit({"id": message["id"], "result": {"userAgent": "fixture λ"}})
    elif method == "thread/start":
        emit({"id": message["id"], "result": {"thread": {"id": "thread-1"}}})
    elif method == "turn/start":
        emit({"id": message["id"], "result": {"turn": {"id": "turn-1"}}})
        if mode == "no_completion":
            sys.exit(0)
        if mode == "malformed":
            os.write(1, b"{bad json}\n")
            signal.pause()
        if mode == "oversized":
            os.write(1, b"x" * 8192)
            signal.pause()
        emit(request())
        if mode == "duplicate":
            emit(request())
        if mode == "disconnect":
            os.close(1)
            signal.pause()
        if mode == "broken_stdin":
            os.close(0)
            root.joinpath("stdin-closed").touch()
            signal.pause()
    elif "result" in message:
        append("responses", message)
        if message["result"]["decision"] == "accept":
            command = "edited" if message["id"] == "approval-2" else "original"
            subprocess.run([sys.executable, "-c",
                "import pathlib,sys; p=pathlib.Path('executions'); "
                "p.open('a').write(sys.argv[1]+'\\n')", command], check=True)
        if mode == "edit" and message["id"] == "approval-1":
            emit(request(2, "edited"))
        else:
            if mode == "duplicate":
                emit(request())
            finish()
'''


class CodexAppServerPreparationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run_dir = self.root / "run-bound"
        self.run_dir.mkdir()
        self.context = RunContext(
            worktree=self.root, run_dir=self.run_dir, prompt_path=self.run_dir / "prompt",
            model="bound-model", effort="high", execution_mode="fresh")
        self.adapter = codex.CodexAdapter(executable=self.root / "codex", model="default-model")

    def launch(self, context=None, **overrides):
        context = context or self.context
        options = dict(worktree=context.worktree, run_id=context.run_dir.name,
                       model=context.model, effort=context.effort, network=context.network,
                       host_contained=context.inherited_write_containment is True or
                       (context.egress is not None and context.egress.mode == "scoped"))
        return self.adapter.app_server_launch(**{**options, **overrides})

    def test_binding_is_frozen_and_building_creates_no_artifacts(self):
        launch = self.launch()
        with self.assertRaises(FrozenInstanceError):
            launch.run_id = "other"
        self.assertEqual(list(self.run_dir.iterdir()), [])
        self.assertEqual(launch.argv[-1], "app-server")
        self.assertNotIn("exec", launch.argv)
        self.assertNotIn("--ephemeral", launch.argv)
        self.assertIn('model="bound-model"', launch.argv)
        self.assertIn('model_reasoning_effort="high"', launch.argv)
        fallback = self.launch(model=None, effort="unknown")
        self.assertIn('model="default-model"', fallback.argv)
        self.assertFalse(any(arg.startswith("model_reasoning_effort=") for arg in fallback.argv))

    def test_preparation_preserves_exec_environment_isolation_and_sandbox(self):
        ambient = self.root / "ambient"
        (ambient / ".codex").mkdir(parents=True)
        auth = ambient / ".codex" / "auth.json"
        auth.write_text("disposable-auth")
        fake_sandbox = self.root / "sandbox-exec"
        fake_sandbox.touch()
        with mock.patch.object(Path, "home", return_value=ambient), \
             mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=
                               sandbox.HostWriteSandboxCapability("Seatbelt", True, "fixture")), \
             mock.patch.object(sandbox, "SANDBOX_EXEC", str(fake_sandbox)):
            for policy in (egress.OPEN, egress.EgressPolicy("scoped", ("api.github.com:443",))):
                for network in (False, True):
                    for approval in ("on-request", "untrusted"):
                        with self.subTest(egress=policy.mode, network=network, approval=approval):
                            context = replace(self.context, network=network, egress=policy,
                                              codex_session_home=self.root / "session-home")
                            ordinary = self.adapter.prepare_run(context)
                            config = context.codex_session_home / "config.toml"
                            config.write_text("untrusted ambient config")
                            prepared = self.adapter.prepare_app_server_run(
                                context, self.launch(context, approval_policy=approval))
                            self.assertFalse(config.exists())
                            self.assertEqual(prepared.environment, ordinary.environment)
                            self.assertEqual(prepared.setup_artifacts, ordinary.setup_artifacts)
                            self.assertEqual(prepared.effective_execution_effort, "high")
                            self.assertEqual(prepared.environment["CODEX_HOME"],
                                             str(context.codex_session_home))
                            self.assertEqual((context.codex_session_home / "auth.json").readlink(), auth)
                            self.assertEqual(context.codex_session_home.stat().st_mode & 0o777, 0o700)
                            self.assertTrue(prepared.environment["PATH"].endswith(codex.SAFE_TOOL_PATH))
                            self.assertIn("git-guard", prepared.environment["PATH"])
                            self.assertIn('approval_policy="' + approval + '"', prepared.argv)
                            self.assertNotIn('approval_policy="never"', prepared.argv)
                            # The same isolation settings reach both protocols.
                            for argument in ordinary.argv:
                                if "=" in argument and not argument.startswith("approval_policy="):
                                    self.assertIn(argument, prepared.argv)
                            self.assertIn("sandbox_workspace_write.writable_roots=" +
                                          json.dumps([str(context.run_dir)]), prepared.argv)
                            if policy.mode == "scoped":
                                self.assertEqual(prepared.argv[:3], ordinary.argv[:3])
                                self.assertEqual(prepared.argv[0], str(fake_sandbox))
                                self.assertIn('sandbox_mode="danger-full-access"', prepared.argv)
                                self.assertIn("(deny network*)", (self.run_dir / "sandbox.sbpl").read_text())
                                self.assertIn(str(context.codex_session_home),
                                              (self.run_dir / "sandbox.sbpl").read_text())
                            else:
                                self.assertIn('sandbox_mode="workspace-write"', prepared.argv)

    def test_inherited_containment_uses_the_same_shell_proxy_allowlist(self):
        context = replace(self.context, inherited_write_containment=True)
        prepared = self.adapter.prepare_app_server_run(context, self.launch(context))
        ordinary = self.adapter.prepare_run(context)
        self.assertEqual(prepared.environment, ordinary.environment)
        for arg in ordinary.argv:
            if arg.startswith("shell_environment_policy."):
                self.assertIn(arg, prepared.argv)
        self.assertIn('sandbox_mode="danger-full-access"', prepared.argv)

    def test_missing_edited_bypassed_and_mismatched_launches_refuse_before_setup(self):
        launch = self.launch()
        launches = [None, object(), replace(launch, run_id="other"),
                    replace(launch, approval_policy="never"),
                    replace(launch, approval_policy="off"),
                    replace(launch, argv=launch.argv[:-1])]
        for args in (("--full-auto",), ("--full-auto=true",),
                     ("--dangerously-bypass-approvals-and-sandbox",),
                     ("-c", 'approval_policy="never"'),
                     ("--config=approval_policy='never'",),
                     ("-c", "approval_policy=", '"never"'), ("-a", "never")):
            launches.append(replace(launch, argv=(*launch.argv, *args)))
        cases = [(self.context, candidate) for candidate in launches]
        for changes in (dict(worktree=self.root / "other"), dict(model="other"),
                        dict(effort="low"), dict(network=True),
                        dict(run_dir=self.root / "other-run"),
                        dict(egress=egress.EgressPolicy("scoped")),
                        dict(inherited_write_containment=True),
                        dict(execution_mode="resumed", session_id="session-12345678")):
            cases.append((replace(self.context, **changes), launch))
        with mock.patch("agentos.runner.codex.apply_write_sandbox") as wrap, \
             mock.patch.object(self.adapter, "environment_for_execution") as environment, \
             mock.patch.object(codex_process, "_start_provider") as spawn:
            for context, candidate in cases:
                with self.subTest(context=context, launch=candidate), self.assertRaises(AdapterError):
                    self.adapter.prepare_app_server_run(context, candidate)
                self.assertEqual(list(self.run_dir.iterdir()), [])
            wrap.assert_not_called()
            environment.assert_not_called()
            spawn.assert_not_called()

    def test_builder_rejects_unsupported_approval_and_run_identity(self):
        for value in ("never", "off", "auto", "", None, True):
            with self.subTest(approval=value), self.assertRaises(AdapterError):
                self.launch(approval_policy=value)
        for run_id in ("", ".", "..", "path/run", "white space", "line\nbreak", None):
            with self.subTest(run_id=run_id), self.assertRaises(AdapterError):
                self.launch(run_id=run_id)
        self.assertEqual(list(self.run_dir.iterdir()), [])


class CodexProcessFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.child = self.root / "app_server.py"
        self.child.write_text(CHILD)
        self.prepared = PreparedRun(
            (sys.executable, str(self.child), "app-server"),
            {"OPENAI_API_KEY": "disposable-fixture-key"})
        self.authority = CodexProcessAuthority("run-child", "codex-fixture")
        self.stdout, self.stderr = io.BytesIO(), io.BytesIO()

    def prepare_adapter(self, approval_policy="on-request"):
        # A real executable fixture consumes the exact adapter-prepared argv.
        self.child.write_text("#!" + sys.executable + "\n" + CHILD)
        self.child.chmod(0o700)
        run_dir = self.root / self.authority.run_id
        run_dir.mkdir()
        context = RunContext(worktree=self.root, run_dir=run_dir,
                             prompt_path=run_dir / "prompt", model="fixture-model",
                             effort="high", execution_mode="fresh")
        adapter = codex.CodexAdapter(executable=self.child)
        launch = adapter.app_server_launch(
            worktree=context.worktree, run_id=self.authority.run_id,
            model=context.model, effort=context.effort, approval_policy=approval_policy)
        self.app_launch = launch
        self.prepared = adapter.prepare_app_server_run(context, launch)

    def run_child(self, mode="normal", **changes):
        options = dict(
            prepared=replace(self.prepared, environment={
                **self.prepared.environment, "FIXTURE_MODE": mode}),
            authority=self.authority, run_id=self.authority.run_id,
            runtime_name=self.authority.runtime_name, cwd=self.root, prompt="Inspect λ",
            model="fixture-model", stdout=self.stdout, stderr=self.stderr,
            hard_deadline_seconds=10, poll_interval=0.005,
            credential_environment_keys=("OPENAI_API_KEY",))
        options.update(changes)
        return run_codex_process(self.graph, **options)

    def held(self):
        rows = select(self.graph, "Event", kinds=(codex_app_server.HELD,),
                      newest_first=False, insertion_order=True)
        return [tool_interrupts.state(self.graph, row.payload["interrupt_id"]) for row in rows]

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(
            self.graph, held["interrupt_id"], choice=choice, actor="person",
            answer_id=f"{held['interrupt_id']}:{choice}", digest=held["digest"], **extra)

    def approve(self):
        for held in self.held():
            if held["status"] == "held":
                self.answer(held, "approve")
        return False

    def records(self, name):
        path = self.root / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def executions(self):
        path = self.root / "executions"
        return path.read_text().splitlines() if path.exists() else []

    def assert_reaped(self, result=None):
        identity = json.loads((self.root / "identity").read_text())
        self.assertEqual(identity["pid"], identity["pgid"])
        self.assertEqual(identity["pid"], identity["sid"])
        if "CODEX_HOME" in self.prepared.environment:
            self.assertEqual(identity["codex_home"], self.prepared.environment["CODEX_HOME"])
            self.assertEqual(identity["argv"], list(self.prepared.argv[1:]))
        if result is not None:
            self.assertEqual(result.pid, identity["pid"])
            self.assertTrue(result.provider_group_dead)
        with self.assertRaises(ProcessLookupError):
            os.killpg(identity["pid"], 0)
        self.assertIn(b"stderr diagnostic\n", self.stderr.getvalue())
        self.assertFalse(self.stdout.closed)
        self.assertFalse(self.stderr.closed)


class CodexProcessTest(CodexProcessFixture):
    def test_held_and_paused_wait_then_matching_approval_executes_once(self):
        self.prepare_adapter()
        observed = []

        def person():
            rows = self.held()
            if rows:
                held = rows[0]
                if len(observed) < 3:
                    self.assertEqual(self.executions(), [])
                    self.assertEqual(held["status"], "held")
                elif len(observed) == 3:
                    refused = tool_interrupts.answer(
                        self.graph, held["interrupt_id"], choice="approve", actor="person",
                        answer_id="wrong-digest", digest="sha256:wrong")
                    self.assertIn("refused", refused)
                    self.answer(held, "approve")
                    self.answer(held, "pause")
                elif len(observed) < 7:
                    self.assertEqual(held["status"], "paused")
                    self.assertEqual(self.executions(), [])
                elif len(observed) == 7:
                    self.answer(held, "resume")
                observed.append(held["status"])
            return False

        result = self.run_child(cancelled=person)
        self.assertEqual((result.status, result.exit_code), ("succeeded", 0))
        self.assertEqual(self.executions(), ["original"])
        self.assertEqual(self.held()[0]["status"], "executed")
        self.assertEqual(len(self.records("responses")), 1)
        requests = self.records("requests")
        self.assertEqual([row["method"] for row in requests],
                         ["initialize", "initialized", "thread/start", "turn/start"])
        self.assertEqual(requests[2]["params"]["sandbox"], "workspace-write")
        self.assertEqual(requests[2]["params"]["approvalPolicy"], "on-request")
        self.assertEqual(requests[3]["params"]["input"][0]["text"], "Inspect λ")
        self.assertTrue(self.stdout.getvalue().endswith(b"trailing stdout"))
        self.assertTrue(self.stderr.getvalue().endswith(b"trailing stderr"))
        self.assert_reaped(result)

    def test_rejected_file_change_never_executes(self):
        self.prepare_adapter("untrusted")
        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")
            return False

        result = self.run_child("file_change", cancelled=reject, approval_policy="untrusted")
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.executions(), [])
        self.assertEqual(self.records("responses")[0]["result"]["decision"], "decline")
        self.assertEqual(self.held()[0]["arguments"]["method"],
                         "item/fileChange/requestApproval")
        self.assert_reaped(result)

    def test_edit_declines_original_and_fresh_request_needs_own_approval(self):
        waits = []

        def edit():
            for held in self.held():
                if held["status"] != "held":
                    continue
                args = held["arguments"]
                if args["params"]["command"] == ["original"]:
                    successor = self.answer(held, "edit", arguments={
                        **args, "params": {**args["params"], "command": ["edited"]}})["successor"]
                    self.answer(tool_interrupts.state(self.graph, successor), "approve")
                else:
                    self.assertEqual(self.executions(), [])
                    waits.append(held["interrupt_id"])
                    if len(waits) == 4:
                        self.answer(held, "approve")
            return False

        result = self.run_child("edit", cancelled=edit)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(len(waits), 4)
        self.assertEqual(self.executions(), ["edited"])
        self.assertEqual([row["result"]["decision"] for row in self.records("responses")],
                         ["decline", "accept"])
        self.assert_reaped(result)

    def test_duplicate_requests_and_reconstruction_never_replay_accept(self):
        result = self.run_child("duplicate", cancelled=self.approve)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.executions(), ["original"])
        self.assertEqual(len(self.records("responses")), 1)
        self.assertEqual(len(self.held()), 1)
        transport = mock.Mock()
        client = CodexAppServerClient(self.graph, transport, run_id=self.authority.run_id,
                                      runtime_name=self.authority.runtime_name)
        self.assertEqual(client.settle(), [])
        transport.send.assert_not_called()
        with mock.patch.object(codex_process, "_start_provider") as spawn:
            with self.assertRaisesRegex(CodexProcessError, "run_already_started"):
                self.run_child()
            spawn.assert_not_called()
        self.assert_reaped(result)

    def test_disconnect_leaves_held_call_and_refuses_relaunch(self):
        with self.assertRaisesRegex(CodexProcessError, "disconnected"):
            self.run_child("disconnect")
        self.assertEqual(self.held()[0]["status"], "held")
        self.assertEqual(self.executions(), [])
        self.assertEqual(self.records("responses"), [])
        self.assert_reaped()
        self.answer(self.held()[0], "approve")
        with mock.patch.object(codex_process, "_start_provider") as spawn:
            with self.assertRaisesRegex(CodexProcessError, "run_already_started"):
                self.run_child()
            spawn.assert_not_called()

    def test_partial_reply_is_in_doubt_and_never_retried(self):
        attempts = []
        original = codex_process._PipeTransport.send

        def partial(transport, message):
            if "result" in message:
                attempts.append(message)
                real_write = os.write
                with mock.patch.object(codex_process.os, "write",
                                       side_effect=lambda fd, data: real_write(fd, data[:5])):
                    return original(transport, message)
            return original(transport, message)

        with mock.patch.object(codex_process._PipeTransport, "send", partial):
            with self.assertRaisesRegex(CodexAppServerError, "reply_in_doubt"):
                self.run_child(cancelled=self.approve)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.held()[0]["status"], "in_doubt")
        self.assertEqual(self.executions(), [])
        client = CodexAppServerClient(self.graph, mock.Mock(), run_id=self.authority.run_id,
                                      runtime_name=self.authority.runtime_name)
        self.assertEqual(client.settle(), [])
        client.transport.send.assert_not_called()
        self.assert_reaped()

    def test_broken_reply_is_in_doubt(self):
        def approve_after_close():
            if (self.root / "stdin-closed").exists():
                self.approve()
            return False

        with self.assertRaisesRegex(CodexAppServerError, "reply_in_doubt"):
            self.run_child("broken_stdin", cancelled=approve_after_close)
        self.assertEqual(self.held()[0]["status"], "in_doubt")
        self.assertEqual(self.executions(), [])
        self.assert_reaped()

    def test_authority_argv_and_credentials_are_refused_before_spawn(self):
        bad_argv = [(), (sys.executable,), (*self.prepared.argv, "--full-auto"),
                    (*self.prepared.argv, "--dangerously-bypass-approvals-and-sandbox"),
                    (*self.prepared.argv, "-c", 'approval_policy="never"'),
                    (*self.prepared.argv, "--config=approval_policy='never'"),
                    (*self.prepared.argv, "-c", "approval_policy=", '"never"'),
                    (*self.prepared.argv, "--ask-for-approval", "never"),
                    (*self.prepared.argv, "disposable-fixture-key")]
        cases = [dict(authority=None), dict(authority=True),
                 dict(authority=replace(self.authority, run_id="other")),
                 dict(authority=replace(self.authority, runtime_name="other")),
                 dict(approval_policy="never"), dict(credential_environment_keys=()),
                 dict(hard_deadline_seconds=float("nan")), dict(poll_interval=0),
                 dict(cancelled=lambda: True)]
        cases += [dict(prepared=replace(self.prepared, argv=argv)) for argv in bad_argv]
        with mock.patch.object(codex_process, "_start_provider") as spawn:
            for case in cases:
                with self.subTest(case=case), self.assertRaises((RuntimeError, ValueError)):
                    self.run_child(**case)
            spawn.assert_not_called()
        self.assertEqual(select(self.graph, "Event"), [])

    def test_failed_spawn_consumes_run_durably(self):
        def fail(*args, **kwargs):
            self.assertEqual(len(select(self.graph, "Event", kinds=(codex_process.STARTED,))), 1)
            raise OSError("spawn failed")

        with mock.patch.object(codex_process, "_start_provider", side_effect=fail):
            with self.assertRaisesRegex(OSError, "spawn failed"):
                self.run_child()
        with mock.patch.object(codex_process, "_start_provider") as spawn:
            with self.assertRaisesRegex(CodexProcessError, "run_already_started"):
                self.run_child(runtime_name="other", authority=replace(self.authority, runtime_name="other"))
            spawn.assert_not_called()

    def test_outer_transaction_cannot_roll_back_launch_ownership(self):
        with mock.patch.object(codex_process, "_start_provider") as spawn:
            with self.graph.transaction():
                with self.assertRaisesRegex(CodexProcessError, "requires_commit_boundary"):
                    self.run_child()
            spawn.assert_not_called()
        self.assertEqual(select(self.graph, "Event"), [])

    def test_credentials_reach_only_exact_child_environment_and_pipes_close(self):
        providers = []

        def started(provider, observation):
            providers.append(provider)
            for pipe in (provider.stdin, provider.stdout, provider.stderr):
                self.assertFalse(os.get_blocking(pipe.fileno()))

        with mock.patch.dict(os.environ, {"AMBIENT_RUNNER_SETTING": "must-not-inherit"}):
            result = self.run_child(cancelled=self.approve, provider_started=started)
        identity = json.loads((self.root / "identity").read_text())
        self.assertEqual(identity["credential"], "disposable-fixture-key")
        self.assertIsNone(identity["ambient"])
        self.assertNotIn("disposable-fixture-key", self.stdout.getvalue().decode())
        self.assertNotIn("disposable-fixture-key", self.stderr.getvalue().decode())
        self.assertNotIn("disposable-fixture-key", str([row.payload for row in select(self.graph, "Event")]))
        self.assertTrue(all(pipe.closed for provider in providers
                            for pipe in (provider.stdin, provider.stdout, provider.stderr)))
        self.assert_reaped(result)

    def test_cancellation_while_held_reaps_descendant_group(self):
        self.prepare_adapter()
        result = self.run_child("descendant", cancelled=lambda: bool(self.held()))
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(self.executions(), [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "descendant").read_text()), 0)
        self.assert_reaped(result)

    def test_deadline_while_paused_kills_term_ignoring_child(self):
        self.prepare_adapter()
        def pause():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "approve")
                    self.answer(held, "pause")
            return False

        result = self.run_child("ignore_term", cancelled=pause, hard_deadline_seconds=1)
        self.assertEqual((result.status, result.exit_code), ("timed_out", -signal.SIGKILL))
        self.assertEqual(self.held()[0]["status"], "paused")
        self.assertEqual(self.executions(), [])
        self.assert_reaped(result)

    def test_handshake_wait_obeys_deadline(self):
        result = self.run_child("handshake_hang", hard_deadline_seconds=0.3)
        self.assertEqual(result.status, "timed_out")
        self.assert_reaped(result)

    def test_exit_without_completed_notification_fails(self):
        with self.assertRaisesRegex(CodexProcessError, "disconnected"):
            self.run_child("no_completion")
        self.assert_reaped()

    def test_malformed_frame_reaps_without_accepting(self):
        with self.assertRaises(json.JSONDecodeError):
            self.run_child("malformed")
        self.assertEqual(self.executions(), [])
        self.assert_reaped()

    def test_oversized_frame_reaps_without_accepting(self):
        with self.assertRaisesRegex(CodexProcessError, "frame_too_large"):
            self.run_child("oversized", max_frame_bytes=4096)
        self.assertEqual(self.executions(), [])
        self.assert_reaped()

    def test_provider_callback_failure_reaps_and_drains_before_propagating(self):
        providers = []

        def fail(provider, observation):
            providers.append(provider)
            wait_until(lambda: codex_process.select.select([provider.stderr], [], [], 0)[0],
                       describe="synthetic app-server startup diagnostic ready to drain")
            raise RuntimeError("callback failed")

        # Observe pipe readiness without consuming the bytes teardown must drain.
        with self.assertRaisesRegex(RuntimeError, "callback failed"):
            self.run_child(provider_started=fail)
        provider = providers[0]
        self.assertIsNotNone(provider.returncode)
        self.assertTrue(all(pipe.closed for pipe in (provider.stdin, provider.stdout, provider.stderr)))
        self.assert_reaped()


class DetachedCodexRefusalTest(unittest.TestCase):
    """Launch refusals need no provider or database connection."""

    setUp = CodexAppServerPreparationTest.setUp
    launch = CodexAppServerPreparationTest.launch

    def test_invalid_bindings_and_bypasses_never_spawn_supervisor(self):
        launch = self.launch()
        authority = CodexProcessAuthority(launch.run_id, "codex-fixture", self.root)
        base = dict(run_node_id=launch.run_id, argv=list(launch.argv), cwd=self.root,
                    prompt="", timeout_seconds=1, codex_launch=launch,
                    codex_authority=authority)
        cases = [dict(codex_authority=None), dict(codex_launch=None),
                 dict(codex_authority=replace(authority, run_id="foreign")),
                 dict(codex_authority=replace(authority, runtime_name="")),
                 dict(codex_launch=None, codex_authority=None), dict(run_node_id="foreign"),
                 dict(cwd=self.run_dir), dict(argv=["/bin/false", "app-server"])]
        for extra in (("--full-auto",), ("--yolo",), ("--dangerously-bypass-approvals-and-sandbox",),
                      ("-c", 'approval_policy="never"'), ("--ask-for-approval", "never"),
                      ("-a=never",), ("-c", "approval_policy=", '"never"')):
            cases.append(dict(argv=[*launch.argv[:-1], *extra, "app-server"]))
        with mock.patch.object(process, "_spawn_supervisor") as spawn:
            for index, changes in enumerate(cases):
                with self.subTest(changes=changes), self.assertRaises(CodexProcessError):
                    LocalExecutor().launch(run_dir=self.root / f"refused-{index}",
                                           **{**base, **changes})
            spawn.assert_not_called()

    def test_storage_is_explicit_private_native_and_never_ambient(self):
        from uuid import uuid4
        from agentos.storage.database import StorageError
        launch = self.launch()
        dsn = self.root / "runtime.dsn"
        dsn.write_text("postgresql://fixture:private-storage-secret@localhost/fixture")
        dsn.chmod(0o600)
        config = {"version": 1, **{key: str(uuid4()) for key in
                  ("workspace", "principal", "project", "host")},
                  "dsn_file": str(dsn), "blobs_dir": str(self.root / "blobs")}
        marker = self.root / "postgres.json"
        marker.write_text(json.dumps(config))
        marker.chmod(0o600)
        authority = CodexProcessAuthority(launch.run_id, "codex-fixture", self.root)
        options = dict(run_node_id=launch.run_id, command=list(launch.argv),
                       cwd=self.root, stdin_mode="devnull")
        # An ambient config cannot override this root or rescue a missing root.
        with mock.patch.dict(os.environ, {"AGENTOS_POSTGRES_CONFIG": str(self.root / "absent")}):
            bound = json.loads(detached_authority(launch, authority, **options))
            self.assertEqual(bound["storage"]["dsn"], dsn.read_text())
            self.assertEqual(bound["command"], list(launch.argv))
            with self.assertRaises(CodexProcessError):
                detached_authority(launch, replace(authority, state_root=None), **options)
            for index, root in enumerate((self.root / "missing", self.root)):
                if root == self.root:
                    dsn.chmod(0o644)
                with mock.patch.object(process, "_spawn_supervisor") as spawn:
                    with self.assertRaises(StorageError):
                        LocalExecutor().launch(
                            run_node_id=launch.run_id, run_dir=self.root / f"storage-refused-{index}",
                            argv=list(launch.argv), cwd=self.root, prompt="", timeout_seconds=1,
                            codex_launch=launch, codex_authority=replace(authority, state_root=root))
                    spawn.assert_not_called()
            dsn.chmod(0o600)
            (self.root / "writer-handover.json").write_text("{}")
            with self.assertRaisesRegex(CodexProcessError, "authority_unavailable"):
                detached_authority(launch, authority, **options)

    def test_reserved_authority_cannot_enter_provider_environment(self):
        for index, changes in enumerate((dict(environment={"PATH": "/bin", AUTHORITY_KEY: "forged"}),
                                         dict(credential_environment_keys=(AUTHORITY_KEY,)))):
            with mock.patch.object(process, "_spawn_supervisor") as spawn:
                with self.assertRaisesRegex(process.ProcessError, "codex.process.authority_reserved"):
                    LocalExecutor().launch(run_node_id="ordinary", run_dir=self.root / f"reserved-{index}",
                                           argv=["/bin/true"], cwd=self.root, prompt="", timeout_seconds=1,
                                           **changes)
                spawn.assert_not_called()

    def test_supervisor_refuses_app_server_without_private_matching_authority(self):
        for index, marked in enumerate((False, True)):
            run = self.root / f"forged-{index}"
            run.mkdir()
            paths = process.RunPaths(run)
            paths.prompt.write_text("Inspect")
            request = dict(argv=[sys.executable, "app-server"], cwd=str(self.root),
                           environment={"PATH": "/bin"}, timeout_seconds=1,
                           poll_interval_seconds=0.01, codex_app_server=marked)
            paths.request.write_text(json.dumps(request))
            with mock.patch.object(supervisor, "_start_provider") as spawn:
                self.assertEqual(supervisor.main([str(paths.request)]), 0)
                spawn.assert_not_called()
            outcome = json.loads(paths.outcome.read_text())
            self.assertEqual(outcome["status"], "supervisor_failed")
            self.assertEqual(outcome["reasons"], ["codex.process.authority_missing_or_mismatched"])
            self.assertEqual(paths.exit.read_text().strip(), "125")


class DetachedCodexTest(CodexProcessFixture):
    """Real local executor, private credential pipe, native graph and supervisor."""

    def setUp(self):
        super().setUp()
        self.authority = replace(self.authority,
                                 state_root=self.configure_native_state(self.root / "trusted-storage"))

    def launch_child(self, mode="normal", *, timeout=10, run_dir=None, request_edit=None):
        if not hasattr(self, "app_launch"):
            self.prepare_adapter()
        prepared = replace(self.prepared, environment={**self.prepared.environment,
            "FIXTURE_MODE": mode, "OPENAI_API_KEY": "disposable-fixture-key"})
        original = process._spawn_supervisor

        def spawn(paths, *args, **kwargs):
            if request_edit:
                request = json.loads(paths.request.read_text())
                request_edit(request)
                paths.request.write_text(json.dumps(request))
            return original(paths, *args, **kwargs)

        with mock.patch.object(process, "_spawn_supervisor", side_effect=spawn):
            handle = LocalExecutor().launch(
                run_node_id=self.authority.run_id,
                run_dir=run_dir or self.root / self.authority.run_id,
                argv=list(prepared.argv), environment=dict(prepared.environment), cwd=self.root,
                prompt="Inspect λ", timeout_seconds=timeout, poll_interval_seconds=0.005,
                stdin_mode=prepared.stdin_mode, setup_artifacts=prepared.setup_artifacts,
                credential_environment_keys=("OPENAI_API_KEY",),
                codex_launch=self.app_launch, codex_authority=self.authority)
        self.addCleanup(handle.wait)
        self.addCleanup(handle.cancel)
        return handle

    def finish(self, handle, owner=lambda: False):
        def tick():
            if handle.outcome() is not None:
                return handle.outcome()
            # Pause together with approval so the detached owner cannot race
            # between the two durable answers in these polling fixtures.
            with self.graph.transaction():
                cancel = owner()
            if cancel:
                handle.paths.control.write_text(json.dumps({"action": "cancel"}))
            return handle.outcome()

        outcome = wait_until(tick, timeout=15, describe="detached Codex outcome",
                             evidence=lambda: handle.paths.supervisor_log.read_text())
        self.assertEqual(handle.wait(), outcome)
        self.stdout.write(handle.paths.stdout.read_bytes())
        self.stderr.write(handle.paths.stderr.read_bytes())
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(handle.exit_code(), {"cancelled": 130, "timed_out": 124,
            "supervisor_failed": 125}.get(outcome["status"], outcome["provider_exit_code"]))
        return outcome

    def run_child(self, mode="normal", **changes):
        owner = changes.pop("cancelled", lambda: False)
        timeout = changes.pop("hard_deadline_seconds", 10)
        changes.pop("approval_policy", None)  # selected by the launch binding
        self.assertEqual(changes, {})
        outcome = self.finish(self.launch_child(mode, timeout=timeout), owner)
        return CodexProcessResult(outcome["provider_pid"], outcome["provider_exit_code"],
                                  outcome["status"], outcome["provider_group_dead"])

    # Exercise the same approval assertions on both real process boundaries.
    test_held_and_paused_wait_then_matching_approval_executes_once = (
        CodexProcessTest.test_held_and_paused_wait_then_matching_approval_executes_once)
    test_rejected_file_change_never_executes = CodexProcessTest.test_rejected_file_change_never_executes
    test_edit_declines_original_and_fresh_request_needs_own_approval = (
        CodexProcessTest.test_edit_declines_original_and_fresh_request_needs_own_approval)
    test_cancellation_while_held_reaps_descendant_group = (
        CodexProcessTest.test_cancellation_while_held_reaps_descendant_group)
    test_deadline_while_paused_kills_term_ignoring_child = (
        CodexProcessTest.test_deadline_while_paused_kills_term_ignoring_child)

    def test_duplicate_and_disconnect_cannot_replay_acceptance(self):
        handle = self.launch_child("duplicate")
        self.assertEqual(self.finish(handle, self.approve)["status"], "succeeded")
        self.assertEqual(self.executions(), ["original"])
        self.assertEqual(len(self.records("responses")), 1)
        self.assertEqual(len(self.held()), 1)
        self.assert_reaped()
        again = self.launch_child(run_dir=self.root / "relaunch")
        outcome = self.finish(again)
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["codex.process.run_already_started"])
        self.assertIsNone(outcome["provider_pid"])
        self.assertEqual(len(self.records("responses")), 1)

    def test_disconnect_then_approval_and_relaunch_never_accept(self):
        handle = self.launch_child("disconnect")
        self.assertEqual(self.finish(handle)["reasons"], ["codex.process.disconnected"])
        self.assert_reaped()
        self.answer(self.held()[0], "approve")
        again = self.launch_child(run_dir=self.root / "relaunch")
        self.assertEqual(self.finish(again)["reasons"], ["codex.process.run_already_started"])
        self.assertEqual(self.executions(), [])
        self.assertEqual(self.records("responses"), [])

    def test_rejected_command_never_executes(self):
        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")
            return False

        result = self.run_child(cancelled=reject)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(self.executions(), [])
        self.assertEqual(self.records("responses")[0]["result"]["decision"], "decline")
        self.assert_reaped(result)

    def test_credentials_and_storage_are_private_and_prompt_reaches_child(self):
        handle = self.launch_child()
        wait_until(self.held, timeout=10, describe="detached approval held")
        request = handle.paths.request.read_text()
        for secret in (self.runtime_dsn, str(self.scope.principal), "disposable-fixture-key",
                       self.authority.runtime_name):
            self.assertNotIn(secret, request)
        self.assertNotIn("run_id", json.loads(request))
        self.assertEqual(self.finish(handle, self.approve)["status"], "succeeded")
        identity = json.loads((self.root / "identity").read_text())
        self.assertEqual(identity["credential"], "disposable-fixture-key")
        self.assertIsNone(identity["authority"])
        self.assertNotIn(self.runtime_dsn, str(identity["argv"]))
        self.assertNotIn("disposable-fixture-key", str(identity["argv"]))
        self.assertEqual(self.records("requests")[-1]["params"]["input"][0]["text"], "Inspect λ")
        for path in (handle.paths.stdout, handle.paths.stderr, handle.paths.supervisor_log):
            self.assertNotIn(self.runtime_dsn, path.read_text())
        self.assert_reaped()

    def test_supervisor_rejects_changed_request_command_or_marker(self):
        handle = self.launch_child(request_edit=lambda request: request.update(argv=["/bin/false"]))
        outcome = self.finish(handle)
        self.assertEqual(outcome["reasons"], ["codex.process.authority_unavailable_or_mismatched"])
        self.assertIsNone(outcome["provider_pid"])
        self.assertFalse((self.root / "identity").exists())
        handle = self.launch_child(run_dir=self.root / "changed-cwd",
                                  request_edit=lambda request: request.update(cwd=str(self.authority.state_root)))
        self.assertEqual(self.finish(handle)["reasons"], ["codex.process.authority_unavailable_or_mismatched"])
        self.assertFalse((self.root / "identity").exists())
        handle = self.launch_child(run_dir=self.root / "unmarked",
                                  request_edit=lambda request: request.pop("codex_app_server"))
        self.assertEqual(self.finish(handle)["reasons"], ["codex.process.authority_missing_or_mismatched"])
        self.assertFalse((self.root / "identity").exists())


class ServiceCodexProcessTest(CodexProcessFixture):
    """Service-produced authority reaches the real local executor and process owner."""

    def setUp(self):
        super().setUp()
        self.child.write_text("#!" + sys.executable + "\n" + CHILD)
        self.child.chmod(0o700)
        self.adapter = codex.CodexAdapter(executable=self.child)
        self.adapter.credential_environment_keys = ("OPENAI_API_KEY",)
        self.service, self.mission_node, self.allocation = local_codex_service(self, self.adapter)
        self.service.executor = LocalExecutor()
        original = policy.get_enum
        self.enterContext(mock.patch.object(policy, "get_enum", side_effect=lambda key:
            "enforce" if key == "codex.tool_interrupt_mode" else original(key)))

    def prepare_adapter(self, approval_policy="on-request"):
        # Shared approval assertions call this; the mission service owns preparation here.
        pass

    def launch_child(self, mode="normal", *, timeout=10, run_dir=None):
        if run_dir is not None:
            # A reconnect tries the exact captured service authority; acceptance stays consumed.
            handle = self.service.executor.launch(**{**self.launch_options, "run_dir": run_dir})
        else:
            environment = self.adapter.environment_for_execution
            def fixture_environment(**options):
                return {**environment(**options), "FIXTURE_MODE": mode,
                        "OPENAI_API_KEY": "disposable-fixture-key"}
            payload = {**self.mission_node.payload, "limits": {"timeout_seconds": timeout}}
            with mock.patch.object(self.adapter, "environment_for_execution", fixture_environment), \
                 mock.patch.object(self.service.executor, "launch", wraps=self.service.executor.launch) as launch:
                handle, run_payload, plan = self.service._spawn_local_candidate(
                    mission_id=self.mission_node.id, payload=payload, allocation=self.allocation,
                    prompt="Inspect λ", run_id="service-child")
            self.launch_options = launch.call_args.kwargs
            self.authority = self.launch_options["codex_authority"]
            self.app_launch = self.launch_options["codex_launch"]
            self.prepared = PreparedRun(tuple(self.launch_options["argv"]),
                                        self.launch_options["environment"])
            self.assertEqual(plan["execution_mode"], "fresh")
            self.assertEqual(run_payload["codex_permission_run_id"], self.authority.run_id)
            self.assertEqual(len(select(self.graph, "Event", kinds=("codex.run.bound",))), 1)
        self.addCleanup(handle.wait)
        self.addCleanup(handle.cancel)
        return handle

    finish = DetachedCodexTest.finish
    run_child = DetachedCodexTest.run_child
    test_held_and_paused_wait_then_matching_approval_executes_once = (
        CodexProcessTest.test_held_and_paused_wait_then_matching_approval_executes_once)
    test_rejected_command_never_executes = DetachedCodexTest.test_rejected_command_never_executes
    test_edit_declines_original_and_fresh_request_needs_own_approval = (
        CodexProcessTest.test_edit_declines_original_and_fresh_request_needs_own_approval)
    test_duplicate_and_disconnect_cannot_replay_acceptance = (
        DetachedCodexTest.test_duplicate_and_disconnect_cannot_replay_acceptance)
    test_disconnect_then_approval_and_relaunch_never_accept = (
        DetachedCodexTest.test_disconnect_then_approval_and_relaunch_never_accept)
    test_cancellation_while_held_reaps_descendant_group = (
        CodexProcessTest.test_cancellation_while_held_reaps_descendant_group)
    test_deadline_while_paused_kills_term_ignoring_child = (
        CodexProcessTest.test_deadline_while_paused_kills_term_ignoring_child)


if __name__ == "__main__":
    unittest.main()
