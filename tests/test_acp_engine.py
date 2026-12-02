"""The acp engine: registration, contained launch and the stdio driver.

Driver cases start the real driver module against the scripted ACP peer in
tests/fixtures; Mission cases run the same peer through the service's run
path behind a recording stand-in for sandbox-exec. Qualification cases record
the peer with agentos.acp_qualification and replay that recording. Nothing
here opens a socket.
"""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos import acp_qualification, cli
from agentos.agent_protocol import TOOL_OPERATION
from agentos.ids import content_digest
from agentos.overseer import GateVerdict
from agentos.runner import acp, egress, sandbox
from agentos.runner.acp import ACPAdapter
from agentos.runner.adapter import AdapterError, RunContext
from agentos.errors import ServiceError
from agentos.service import MissionService
from tests.native_case import NativeCase
from tests.support import wait_until
from tests.support_scorer import FakeGradeScorer
from tests.test_service_loop import (
    APPROVE_REVIEW, ServiceLoopFixture, StubOracle, _git, proposal,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "acp_scripted_runtime.py"
RUNTIME = [sys.executable, FIXTURE.as_posix()]
UNEXPECTED = acp.UNEXPECTED_STOP
OTHER_ADAPTERS = ("ClaudeAdapter", "CodexAdapter", "GrokAdapter", "HermesAdapter",
                  "KimiAdapter", "OpenCodeAdapter", "MuseAdapter")


def runtime_environment(argv=RUNTIME):
    return mock.patch.dict(os.environ, {acp.RUNTIME_ENV: json.dumps(argv)})


def entered(stack, *managers):
    return [stack.enter_context(manager) for manager in managers]


class _TemporaryRoot(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class ResolveExecutableTest(_TemporaryRoot):
    def test_missing_unless_the_runtime_names_an_existing_file(self):
        adapter = ACPAdapter()
        values = (None, "", "not json", json.dumps("/bin/sh"), json.dumps([]),
                  json.dumps([""]), json.dumps([1]),
                  json.dumps([(self.root / "absent").as_posix()]),
                  json.dumps([self.root.as_posix()]))
        for value in values:
            with self.subTest(value=value):
                environment = {} if value is None else {acp.RUNTIME_ENV: value}
                with mock.patch.dict(os.environ, environment):
                    if value is None:
                        os.environ.pop(acp.RUNTIME_ENV, None)
                    with self.assertRaises(AdapterError) as raised:
                        adapter.resolve_executable()
                self.assertEqual(raised.exception.code, "executable.missing")

    def test_existing_runtime_resolves_to_its_program(self):
        with runtime_environment():
            self.assertEqual(ACPAdapter().resolve_executable(), Path(sys.executable))
            self.assertEqual(ACPAdapter().runtime(), RUNTIME)


class BuildServiceRegistrationTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.graph.state_root = self.root

    def build(self, environment):
        patches = [mock.patch(f"agentos.cli.{name}.resolve_executable",
                              return_value=Path("/bin/true")) for name in OTHER_ADAPTERS]
        resolve = mock.patch.object(ACPAdapter, "resolve_executable", autospec=True,
                                    side_effect=ACPAdapter.resolve_executable)
        transports = mock.patch("agentos.cli.select_cli_transport",
                                side_effect=cli.select_cli_transport)
        with ExitStack() as stack:
            entered(stack, *patches)
            resolved, selected = entered(stack, resolve, transports)
            entered(
                stack, mock.patch.dict(os.environ, environment, clear=True),
                mock.patch("agentos.cli.state_root", return_value=self.root),
                mock.patch("agentos.storage.runtime.open_graph", return_value=self.graph),
                mock.patch("agentos.storage.runtime.service_persistence",
                           return_value=self.persistence()))
            service = cli.build_service()
        return service, resolved, selected

    def persistence(self):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence
        persistence = PostgresServicePersistence(
            self.graph, blobs=BlobStore(self.root / "blobs"),
            host=self.identities.host(self.scope.workspace, "acp registration host"),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return persistence

    def test_a_present_runtime_registers_acp_without_an_oracle_transport(self):
        service, resolved, selected = self.build({acp.RUNTIME_ENV: json.dumps(RUNTIME)})
        self.assertIsInstance(service.engines["acp"], ACPAdapter)
        self.assertEqual(resolved.call_count, 1)
        self.assertNotIn("acp", service.transports)
        self.assertNotIn("acp", [call.args[0] for call in selected.call_args_list])
        self.assertIn("codex", [call.args[0] for call in selected.call_args_list])

    def test_an_absent_runtime_leaves_acp_unregistered(self):
        service, resolved, _ = self.build({})
        self.assertEqual(resolved.call_count, 1)
        self.assertNotIn("acp", service.engines)
        self.assertNotIn("acp", service.engine_inventory)


class PrepareRunTest(_TemporaryRoot):
    def setUp(self):
        super().setUp()
        self.worktree = self.root / "worktree"
        self.run_dir = self.root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()
        self.fake_sandbox_exec = self.root / "fake-sandbox-exec"
        self.fake_sandbox_exec.write_text("", encoding="utf-8")
        spawn = mock.patch("subprocess.Popen", side_effect=AssertionError("process started"))
        spawn.start()
        self.addCleanup(spawn.stop)

    def context(self, **overrides):
        return RunContext(worktree=self.worktree, run_dir=self.run_dir,
                          prompt_path=self.run_dir / "prompt", **overrides)

    def host(self, name, enforced=True):
        return (mock.patch.object(sandbox, "host_write_sandbox_capability",
                                  return_value=sandbox.HostWriteSandboxCapability(
                                      name, enforced, "fail-closed")),
                mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.fake_sandbox_exec)))

    def test_wraps_driver_and_runtime_in_the_write_sandbox(self):
        capability, executable = self.host("Seatbelt")
        wrap = mock.patch("agentos.runner.acp.apply_write_sandbox",
                          side_effect=acp.apply_write_sandbox)
        adapter = ACPAdapter()
        with runtime_environment(), capability, executable, wrap as wrapped:
            prepared = adapter.prepare_run(self.context())
        driver = [sys.executable, "-I", "-B", "-c", acp.DRIVER_PROGRAM,
                  "--cwd", self.worktree.resolve().as_posix(), "--", *RUNTIME]
        self.assertEqual(wrapped.call_args.args[0], driver)
        self.assertIs(wrapped.call_args.kwargs["adapter"], adapter)
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))
        # The cleaner sits directly inside the wrapper, ahead of the driver.
        self.assertEqual(list(prepared.argv[3:]), [*sandbox.cleaner_argv(), *driver])
        self.assertIn(self.worktree.resolve().as_posix(),
                      (self.run_dir / "sandbox.sbpl").read_text(encoding="utf-8"))
        self.assertEqual(prepared.stdin_mode, "prompt")
        self.assertEqual([name for name in prepared.environment
                          if name.startswith("PYTHON")], [])
        self.assertEqual(prepared.environment["AGENTOS_STATE_ROOT"],
                         (self.run_dir / "state-root").as_posix())
        self.assertTrue(adapter.needs_write_sandbox)
        self.assertEqual(adapter.egress_hosts, ())
        self.assertEqual(adapter.claim_write, "write-contained")

    def assert_refused_before_setup(self, code, context, *patches):
        with ExitStack() as stack:
            entered(stack, runtime_environment(), *patches)
            with self.assertRaises(AdapterError) as raised:
                ACPAdapter().prepare_run(context)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(list(self.run_dir.iterdir()), [])

    def test_a_host_without_an_os_sandbox_refuses_the_launch(self):
        self.assert_refused_before_setup(
            "run.sandbox_unavailable", self.context(), *self.host("unavailable", False))

    def test_scoped_egress_refuses_an_engine_without_api_hosts(self):
        for name in ("Seatbelt", "bubblewrap"):
            with self.subTest(host=name):
                self.assert_refused_before_setup(
                    "run.egress_hosts_missing",
                    self.context(egress=egress.EgressPolicy("scoped")), *self.host(name))

    def test_a_missing_runtime_refuses_the_launch(self):
        with ExitStack() as stack:
            entered(stack, mock.patch.dict(os.environ, {acp.RUNTIME_ENV: "[]"}),
                    *self.host("Seatbelt"))
            with self.assertRaises(AdapterError) as raised:
                ACPAdapter().prepare_run(self.context())
        self.assertEqual(raised.exception.code, "executable.missing")
        self.assertEqual(list(self.run_dir.iterdir()), [])


def run_driver(cwd, *flags, prompt="write the file", runtime=None):
    argv = [sys.executable, "-m", "agentos.runner.acp", "--cwd", str(cwd), "--",
            *(runtime or RUNTIME), *flags]
    completed = subprocess.run(argv, cwd=ROOT, input=prompt, capture_output=True,
                               text=True, timeout=60)
    events = [json.loads(line) for line in completed.stdout.splitlines()]
    return completed, events


def received(cwd):
    path = Path(cwd) / "acp-received.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class DriverTest(_TemporaryRoot):
    def test_prepared_turn_through_cleaner_without_python_environment(self):
        worktree, run_dir = self.root / "worktree", self.root / "run"
        worktree.mkdir()
        run_dir.mkdir()
        wrapper = self.root / "sandbox-exec"
        wrapper.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        context = RunContext(worktree=worktree, run_dir=run_dir,
                             prompt_path=run_dir / "prompt")
        adapter = ACPAdapter()
        with runtime_environment(), \
                mock.patch.object(sandbox.sys, "platform", "darwin"), \
                mock.patch.object(sandbox, "host_write_sandbox_capability",
                                  return_value=sandbox.HostWriteSandboxCapability(
                                      "Seatbelt", True, "fail-closed")), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", str(wrapper)):
            prepared = adapter.prepare_run(context)
        self.assertEqual([name for name in prepared.environment
                          if name.startswith("PYTHON")], [])
        self.assertEqual(prepared.argv[:3],
                         (str(wrapper), "-f", str(run_dir / "sandbox.sbpl")))
        self.assertEqual(list(prepared.argv[3:]),
                         [*sandbox.cleaner_argv(), sys.executable, "-I", "-B", "-c",
                          acp.DRIVER_PROGRAM, "--cwd", str(worktree.resolve()), "--", *RUNTIME])
        completed = subprocess.run(prepared.argv, cwd=run_dir,
                                   env=dict(prepared.environment), input="cleaner turn",
                                   capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        events = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(events[-1]["stop_reason"], "end_turn")
        self.assertEqual(adapter.parse_stream(completed.stdout).errors, [])
        self.assertEqual((worktree / "acp-scripted.txt").read_text(encoding="utf-8"),
                         "cleaner turn\n")
        self.assertEqual([message.get("method") for message in received(worktree)],
                         ["initialize", "session/new", "session/prompt"])

    def test_end_turn_writes_in_the_worktree_and_streams_updates_in_order(self):
        completed, events = run_driver(self.root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((self.root / "acp-scripted.txt").read_text(encoding="utf-8"),
                         "write the file\n")
        self.assertEqual([event["sequence"] for event in events],
                         list(range(1, len(events) + 1)))
        self.assertEqual([event["kind"] for event in events],
                         ["acp.session.update"] * 3 + ["acp.prompt.stopped"])
        self.assertEqual([event["update"]["sessionUpdate"] for event in events[:3]],
                         ["agent_message_chunk", "tool_call", "agent_message_chunk"])
        self.assertEqual(events[-1]["stop_reason"], "end_turn")
        self.assertEqual({event["session_id"] for event in events}, {"scripted-session"})
        messages = received(self.root)
        self.assertEqual([message.get("method") for message in messages],
                         ["initialize", "session/new", "session/prompt"])
        self.assertEqual(messages[0]["params"]["clientCapabilities"],
                         {"fs": {"readTextFile": False, "writeTextFile": False},
                          "terminal": False})
        self.assertEqual(messages[1]["params"]["cwd"], self.root.resolve().as_posix())
        self.assertEqual(messages[2]["params"]["prompt"],
                         [{"type": "text", "text": "write the file"}])

    def assert_failed(self, code, *flags, runtime=None):
        completed, events = run_driver(self.root, *flags, runtime=runtime)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr.strip().splitlines()[-1], code)
        self.assertEqual(events[-1]["kind"], "acp.error")
        self.assertEqual(events[-1]["code"], code)
        return events

    def test_a_disconnect_exits_nonzero_with_its_code(self):
        events = self.assert_failed("acp.disconnected", "--disconnect")
        self.assertEqual(events[-1]["session_id"], "scripted-session")

    def test_a_version_mismatch_exits_before_any_session(self):
        events = self.assert_failed("acp.protocol_version_unsupported", "--version", "2")
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["session_id"])
        self.assertFalse((self.root / "acp-scripted.txt").exists())
        self.assertEqual([message["method"] for message in received(self.root)],
                         ["initialize"])

    def test_another_stop_reason_exits_nonzero(self):
        for reason in ("cancelled", "max_tokens", "refusal"):
            with self.subTest(reason=reason):
                events = self.assert_failed(UNEXPECTED, "--stop-reason", reason)
                self.assertEqual(events[-2]["stop_reason"], reason)
                self.assertEqual(events[-1]["detail"], reason)

    def test_a_runtime_that_cannot_start_exits_nonzero(self):
        self.assert_failed("acp.runtime_unavailable",
                           runtime=[(self.root / "absent").as_posix()])

    def test_a_missing_runtime_argv_is_a_usage_error(self):
        completed = subprocess.run(
            [sys.executable, "-m", "agentos.runner.acp", "--cwd", str(self.root), "--"],
            cwd=ROOT, input="", capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 64)

    def permission_replies(self):
        return [message for message in received(self.root)
                if message.get("id") == "permission-1"]

    def test_a_permission_request_gets_one_reject_once_reply(self):
        completed, events = run_driver(self.root, "--permission")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        replies = self.permission_replies()
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["result"],
                         {"outcome": {"outcome": "selected", "optionId": "reject-once"}})
        refused = [event for event in events if event["kind"] == "acp.permission.refused"]
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["request_id"], "permission-1")
        self.assertEqual(refused[0]["tool_call"]["toolCallId"], "tool-1")
        self.assertEqual(refused[0]["outcome"], replies[0]["result"]["outcome"])
        statuses = [event["update"].get("status") for event in events
                    if event["kind"] == "acp.session.update"]
        self.assertIn("failed", statuses)

    def test_without_reject_once_the_request_is_cancelled_not_allowed(self):
        completed, events = run_driver(self.root, "--permission", "--no-reject")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        replies = self.permission_replies()
        self.assertEqual([reply["result"] for reply in replies],
                         [{"outcome": {"outcome": "cancelled"}}])
        self.assertEqual([event["outcome"] for event in events
                          if event["kind"] == "acp.permission.refused"],
                         [{"outcome": "cancelled"}])

    def test_a_filesystem_request_gets_method_not_found(self):
        completed, events = run_driver(self.root, "--fs")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        answers = [message for message in received(self.root) if message.get("id") == "fs-1"]
        self.assertEqual(answers, [{"jsonrpc": "2.0", "id": "fs-1",
                                    "error": {"code": -32601, "message": "Method not found"}}])
        recorded = [event for event in events if event["kind"] == "acp.method_not_found"]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["method"], "fs/read_text_file")
        self.assertEqual(recorded[0]["request_id"], "fs-1")
        self.assertEqual(recorded[0]["session_id"], "scripted-session")



class ParseStreamTest(_TemporaryRoot):
    def test_a_clean_turn_reports_message_session_and_count(self):
        completed, events = run_driver(self.root)
        summary = ACPAdapter().parse_stream(completed.stdout)
        self.assertEqual(summary.final_message, "Wrote acp-scripted.txt. Done.")
        self.assertEqual(summary.session_id, "scripted-session")
        self.assertEqual(summary.event_count, len(events))
        self.assertEqual(summary.errors, [])

    def test_each_refusal_and_failed_stop_is_one_error(self):
        completed, events = run_driver(self.root, "--permission", "--fs",
                                       "--stop-reason", "cancelled")
        self.assertEqual(completed.returncode, 1)
        summary = ACPAdapter().parse_stream("not json\n" + completed.stdout + "{}\n")
        self.assertEqual(summary.event_count, len(events))
        self.assertEqual(summary.session_id, "scripted-session")
        self.assertEqual(summary.final_message, "Wrote acp-scripted.txt. Done.")
        self.assertEqual(summary.errors, [
            "acp.permission.refused: Delete the worktree",
            f'{UNEXPECTED}: "cancelled"',
        ])

    def test_a_disconnect_is_one_error(self):
        completed, _ = run_driver(self.root, "--disconnect")
        summary = ACPAdapter().parse_stream(completed.stdout)
        self.assertEqual(summary.errors, ["acp.disconnected"])
        self.assertEqual(summary.final_message, "Wrote acp-scripted.txt.")


SCRIPTED_TOOL_CALL = {"toolCallId": "tool-1", "title": "Delete the worktree", "kind": "delete",
                      "rawInput": {"path": "."}}
SCRIPTED_DIGEST = content_digest({"operation": TOOL_OPERATION, "arguments": SCRIPTED_TOOL_CALL})
QUALIFYING = ("--permission", "--load-session")


def run_qualification(*arguments, stdin=""):
    return subprocess.run([sys.executable, "-m", "agentos.acp_qualification", *arguments],
                          cwd=ROOT, input=stdin, capture_output=True, text=True, timeout=60)


def json_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class QualificationTest(_TemporaryRoot):
    """record drives the scripted peer through a turn, an answer and a reload."""

    def record(self, *flags, answer=SCRIPTED_DIGEST, name="recording"):
        out, cwd = self.root / name, self.root / f"{name}-cwd"
        cwd.mkdir()
        completed = run_qualification(
            "record", "--runtime-name", "scripted", "--out", str(out), "--cwd", str(cwd),
            "--prompt", "qualify the peer", "--", *RUNTIME, *flags, stdin=f"{answer}\n")
        record = json.loads((out / acp_qualification.QUALIFICATION).read_text(encoding="utf-8"))
        return completed, record, out, cwd

    def permission_outcomes(self, cwd):
        return [message["result"]["outcome"] for message in received(cwd)
                if message.get("id") == "permission-1"]

    def test_a_qualifying_runtime_streams_is_allowed_once_and_reloads(self):
        completed, record, out, cwd = self.record(*QUALIFYING)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(f"digest {SCRIPTED_DIGEST}", completed.stdout)
        self.assertEqual(SCRIPTED_DIGEST, "sha256:c0612d7c46c7d7a91f300fe242507ed7b88f94b7b289f5aeebec91eaa99448c8")
        self.assertTrue(record["passed"])
        self.assertIsNone(record["failure"])
        self.assertEqual(record["completed_steps"], ["initialize", "session/new", "session/prompt",
                                                     "permission", "end_turn", "session/load"])
        self.assertEqual(record["stop_reason"], "end_turn")
        [permission] = record["permissions"]
        self.assertEqual(permission["tool_call"], SCRIPTED_TOOL_CALL)
        self.assertEqual(permission["digest"], SCRIPTED_DIGEST)
        self.assertEqual(permission["decision"], "approved")
        self.assertEqual(permission["interrupt_status"], "executed")
        self.assertEqual(permission["outcome"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual([event.get("update") for event in record["events"]["turn"]
                          if event["kind"] == "acp.session.update"],
                         ["agent_message_chunk", "tool_call", "tool_call_update",
                          "agent_message_chunk"])
        self.assertEqual(record["events"]["load"],
                         [{"kind": "acp.session.update", "update": "agent_message_chunk"}])

        # The peer saw one allow_once reply, then a fresh initialize and session/load.
        self.assertEqual(self.permission_outcomes(cwd),
                         [{"outcome": "selected", "optionId": "allow-once"}])
        messages = received(cwd)
        self.assertEqual([message["method"] for message in messages if "method" in message],
                         ["initialize", "session/new", "session/prompt",
                          "initialize", "session/load"])
        self.assertEqual(messages[-1]["params"]["sessionId"], "scripted-session")
        self.assertEqual((cwd / "acp-scripted.txt").read_text(encoding="utf-8"),
                         "qualify the peer\n")
        rows = json_lines(out / acp_qualification.TRANSCRIPT)
        self.assertEqual(rows[0]["kind"], "header")
        self.assertEqual([row["connection"] for row in rows if row["kind"] == "start"], [1, 2])
        self.assertEqual([row["line"] for row in rows if row["kind"] == "operator"],
                         [SCRIPTED_DIGEST])
        self.assertEqual(Path(json.loads(completed.stdout.splitlines()[-1])["out"]).resolve(),
                         out.resolve())

    def test_each_refusal_names_its_failure_and_never_allows(self):
        cases = (
            (acp_qualification.LOAD_UNSUPPORTED, ("--permission",), SCRIPTED_DIGEST, []),
            (acp_qualification.NOT_REQUESTED, ("--load-session",), SCRIPTED_DIGEST, []),
            (acp_qualification.NOT_APPROVED, QUALIFYING, "sha256:" + "0" * 64,
             [{"outcome": "selected", "optionId": "reject-once"}]),
            (acp_qualification.NOT_APPROVED, (*QUALIFYING, "--no-reject"), "",
             [{"outcome": "cancelled"}]),
        )
        for index, (code, flags, answer, outcomes) in enumerate(cases):
            with self.subTest(flags=flags, answer=answer):
                completed, record, out, cwd = self.record(*flags, answer=answer,
                                                          name=f"refusal-{index}")
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stderr.strip().splitlines()[-1], code)
                self.assertFalse(record["passed"])
                self.assertEqual(record["failure"]["code"], code)
                self.assertEqual(self.permission_outcomes(cwd), outcomes)
                methods = [message.get("method") for message in received(cwd)]
                self.assertNotIn("session/load", methods)
                self.assertTrue((out / acp_qualification.TRANSCRIPT).is_file())
        # Without loadSession nothing is prompted, so no tool call can run.
        self.assertEqual([message["method"] for message in received(self.root / "refusal-0-cwd")],
                         ["initialize"])

    def test_replay_matches_a_faithful_recording(self):
        _, recorded, out, _ = self.record(*QUALIFYING)
        completed = run_qualification("replay", str(out))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["code"], "acp.qualification.replay_matched")
        # The scripted peer was not started again.
        self.assertEqual(len(received(self.root / "recording-cwd")), 6)

        _, refused, refused_out, _ = self.record(*QUALIFYING, answer="no", name="refused")
        # The interrupt history stays in memory: neither replay opens SQLite.
        with mock.patch("sqlite3.connect", side_effect=AssertionError("SQLite opened")):
            self.assertEqual(acp_qualification.replay(out)[0], 0)
            status, verdict = acp_qualification.replay(refused_out)
        self.assertEqual(status, 1)
        self.assertEqual(verdict["code"], "acp.qualification.replay_matched")
        self.assertEqual(verdict["failure"], refused["failure"])

    def test_a_padded_digest_is_refused_and_never_allows(self):
        padded = f" {SCRIPTED_DIGEST} \t"
        for index, extra in enumerate(((), ("--no-reject",))):
            with self.subTest(extra=extra):
                completed, record, out, cwd = self.record(
                    *QUALIFYING, *extra, answer=padded, name=f"padded-{index}")
                self.assertEqual(completed.returncode, 1, completed.stderr)
                self.assertEqual(record["failure"]["code"], acp_qualification.NOT_APPROVED)
                self.assertFalse(record["passed"])
                expected = {"outcome": "cancelled"} if extra else {
                    "outcome": "selected", "optionId": "reject-once"}
                self.assertEqual(self.permission_outcomes(cwd), [expected])
                rows = json_lines(out / acp_qualification.TRANSCRIPT)
                self.assertEqual([row["line"] for row in rows if row["kind"] == "operator"],
                                 [padded])

    def test_a_digest_with_a_crlf_terminator_is_approved(self):
        completed, record, _, _ = self.record(*QUALIFYING, answer=SCRIPTED_DIGEST + "\r")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(record["passed"])

    def test_replay_refuses_non_object_or_invalid_json_files(self):
        completed, _, out, _ = self.record(*QUALIFYING)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        for filename, line_index in ((acp_qualification.QUALIFICATION, None),
                                     (acp_qualification.TRANSCRIPT, 0),
                                     (acp_qualification.TRANSCRIPT, 1)):
            path = out / filename
            original = path.read_text(encoding="utf-8")
            for invalid in ("null", "[]", '"scalar"', "17", "{"):
                with self.subTest(filename=filename, line=line_index, invalid=invalid):
                    contents = invalid
                    if line_index is not None:
                        lines = original.splitlines(keepends=True)
                        lines[line_index] = invalid + "\n"
                        contents = "".join(lines)
                    path.write_text(contents, encoding="utf-8")
                    replayed = run_qualification("replay", str(out))
                    self.assertEqual(replayed.returncode, 1, replayed.stderr)
                    self.assertEqual(json.loads(replayed.stdout)["code"],
                                     acp_qualification.DIVERGED)
                    self.assertEqual(replayed.stderr.strip(), acp_qualification.DIVERGED)
            path.write_text(original, encoding="utf-8")

    def test_replay_refuses_a_tampered_recording(self):
        _, _, out, _ = self.record(*QUALIFYING)

        def runtime_stop(rows, record):
            [row] = [row for row in rows if (row.get("message", {}).get("result") or {})
                     .get("stopReason") == "end_turn"]
            row["message"]["result"]["stopReason"] = "cancelled"

        def operator_line(rows, record):
            [row] = [row for row in rows if row["kind"] == "operator"]
            row["line"] = "sha256:" + "0" * 64

        def client_prompt(rows, record):
            [row] = [row for row in rows if row["kind"] == "send"
                     and row["message"].get("method") == "session/prompt"]
            row["message"]["params"]["prompt"][0]["text"] = "something else"

        def header_prompt(rows, record):
            rows[0]["prompt"] = "something else"

        def dropped_entry(rows, record):
            rows.pop()

        def extra_entry(rows, record):
            rows.append({"kind": "receive", "connection": 2, "eof": True})

        def outcome(rows, record):
            record["permissions"][0]["outcome"] = {"outcome": "selected",
                                                   "optionId": "allow-always"}

        for tamper in (runtime_stop, operator_line, client_prompt, header_prompt,
                       dropped_entry, extra_entry, outcome):
            with self.subTest(tamper=tamper.__name__):
                copy = self.root / f"tampered-{tamper.__name__}"
                shutil.copytree(out, copy)
                rows = json_lines(copy / acp_qualification.TRANSCRIPT)
                path = copy / acp_qualification.QUALIFICATION
                record = json.loads(path.read_text(encoding="utf-8"))
                tamper(rows, record)
                (copy / acp_qualification.TRANSCRIPT).write_text(
                    "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                path.write_text(json.dumps(record), encoding="utf-8")
                status, verdict = acp_qualification.replay(copy)
                self.assertEqual(status, 1)
                self.assertEqual(verdict["code"], acp_qualification.DIVERGED, verdict)
        completed = run_qualification("replay", str(self.root / "tampered-operator_line"))
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stderr.strip().splitlines()[-1], acp_qualification.DIVERGED)


ACP_GOAL = "write the acp scripted greeting"
ACP_VERIFY = ["/usr/bin/grep", "-q", ACP_GOAL, "acp-scripted.txt"]
SEATBELT = sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")
NO_SANDBOX = sandbox.HostWriteSandboxCapability("unavailable", False, "fail-closed")


class MissionRunTest(ServiceLoopFixture):
    """An approved acp Mission through propose, approve and start_run."""

    # The launch failure names the adapter's error code.
    LAUNCH_REFUSAL = "launch failed: run.sandbox_unavailable"

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.launches = root / "sandbox-launches.jsonl"
        self.peer_log = root / "acp-received.jsonl"
        self.wrapper = root / "sandbox-exec"
        # Records its argv, then runs the wrapped command as sandbox-exec would.
        self.wrapper.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({self.launches.as_posix()!r}, 'a', encoding='utf-8') as log:\n"
            "    log.write(json.dumps(sys.argv) + '\\n')\n"
            "os.execv(sys.argv[3], sys.argv[3:])\n", encoding="utf-8")
        self.wrapper.chmod(0o755)
        # The peer's message log stays outside the worktree and the candidate.
        self.runtime = [*RUNTIME, "--log", self.peer_log.as_posix()]

    def service(self):
        planned = proposal(goal=ACP_GOAL, writable=("acp-scripted.txt",),
                           verify=[ACP_VERIFY])
        planned["mission"].update(
            engine="acp", outcome="acp-scripted.txt holds the prompt",
            included_scope=["create acp-scripted.txt"],
            success_criteria=["grep finds the goal in acp-scripted.txt"])
        planned["mission"]["limits"]["max_diff_lines"] = 2000
        service = MissionService(
            self.graph, state_root=self.state_root, persistence=self.persistence(),
            oracle_transports={"stub": StubOracle("stub", [planned]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"acp": ACPAdapter()})
        service.review_scorer = FakeGradeScorer()
        return service

    def run_mission(self, host):
        """Propose, approve and start the Mission under ``host``; return the
        settled view and the error start_run raised, if any."""
        verdict = GateVerdict.approved(notes="matches mission", reviewer_engine="reviewer",
                                       fallback_from=[])
        with ExitStack() as stack:
            # Disposable gate shards run with the disk floor off; it is not under test.
            entered(stack, runtime_environment(self.runtime),
                    mock.patch.dict(os.environ, {"AGENTOS_DISK_FLOOR_BYTES": "0"}),
                    mock.patch.object(sandbox, "host_write_sandbox_capability",
                                      return_value=host),
                    mock.patch.object(sandbox, "SANDBOX_EXEC", self.wrapper.as_posix()),
                    mock.patch("agentos.service.overseer_mod.gate", return_value=verdict))
            service = self.service()
            view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(),
                                    engine="stub", execution_engine="acp")
            self.assertEqual(view["mission"]["engine"], "acp")
            service.approve(mission_id=view["mission_id"], digest=view["mission_digest"],
                            base_commit=view["mission"]["repository"]["base_commit"])
            error = None
            try:
                service.start_run(mission_id=view["mission_id"])
            except ServiceError as exc:
                error = exc
            last = {}

            def settled():
                last["view"] = service.poll(mission_id=view["mission_id"])
                return last["view"] if last["view"]["state"] in {
                    "WAITING", "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED"} else None

            final = wait_until(settled, interval=0.05, describe=lambda: (
                f"never settled; last: {last['view']['state']} "
                f"({last['view']['blocked_reason']})"))
        return final, error

    def launches_recorded(self):
        if not self.launches.exists():
            return []
        return [json.loads(line)
                for line in self.launches.read_text(encoding="utf-8").splitlines()]

    def produced(self, run_id):
        return [node for _, node in self.graph.neighbors(
            run_id, edge_type="produced", direction="out")]

    def test_the_run_is_contained_committed_and_verified(self):
        final, error = self.run_mission(SEATBELT)
        self.assertIsNone(error)
        self.assertEqual(final["state"], "WAITING", final["blocked_reason"])
        run = self.graph.require(final["run_id"]).payload
        self.assertEqual(run["engine"], "acp")
        worktree = Path(run["allocation"]["worktree_path"]).resolve().as_posix()
        run_dir = Path(run["run_dir"])

        # One launch, through the sandbox wrapper: the cleaner, the driver,
        # then the runtime.
        [launch] = self.launches_recorded()
        self.assertEqual(launch[:3], [self.wrapper.as_posix(), "-f",
                                      (run_dir / "sandbox.sbpl").as_posix()])
        self.assertEqual(launch[3:], [*sandbox.cleaner_argv(),
                                      sys.executable, "-I", "-B", "-c", acp.DRIVER_PROGRAM,
                                      "--cwd", worktree, "--", *self.runtime])
        self.assertIn(worktree, (run_dir / "sandbox.sbpl").read_text(encoding="utf-8"))
        messages = [json.loads(line) for line in
                    self.peer_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([message.get("method") for message in messages],
                         ["initialize", "session/new", "session/prompt"])
        self.assertEqual(messages[1]["params"]["cwd"], worktree)
        self.assertIn(ACP_GOAL, messages[2]["params"]["prompt"][0]["text"])

        # The harness committed the runtime's file as the candidate head.
        events = {node.payload.get("kind"): node.payload
                  for node in self.produced(final["run_id"]) if node.type == "Event"}
        self.assertEqual(events["run.finished"]["exit_code"], 0)
        self.assertEqual(events["run.usage"]["session_id"], "scripted-session")
        head = events["harness.committed"]["head"]
        base = final["mission"]["repository"]["base_commit"]
        self.assertNotEqual(head, base)
        self.assertEqual(_git(self.repo, "rev-parse", run["allocation"]["branch_name"]), head)
        self.assertEqual(_git(self.repo, "diff", "--name-only", base, head),
                         "acp-scripted.txt")
        self.assertIn(ACP_GOAL, _git(self.repo, "show", f"{head}:acp-scripted.txt"))

        # The run evidence binds that head and the final message parsed from
        # the ACP stream.
        final_message = ACPAdapter().parse_stream(
            (run_dir / "stdout").read_text(encoding="utf-8")).final_message
        self.assertEqual(final_message, "Wrote acp-scripted.txt. Done.")
        evidence = [node.payload for node in self.produced(final["run_id"])
                    if node.type == "Evidence"]
        [ledger] = [item for item in evidence if "source_final_message_digest" in item]
        self.assertEqual(ledger["source_final_message_digest"],
                         "sha256:" + hashlib.sha256(final_message.encode()).hexdigest())
        self.assertEqual(ledger["completion_kind"], "changed")
        self.assertEqual(ledger["framing_source"], "harness")
        self.assertEqual(events["manifest.observed"]["head_commit"], head)

        # The Mission's grep ran on that head and passed.
        [verified] = [item for item in evidence if item.get("observations")]
        self.assertEqual(verified["head_commit"], head)
        self.assertTrue(verified["passed"])
        [observation] = verified["observations"]
        self.assertEqual(observation["argv"], ACP_VERIFY)
        self.assertEqual(observation["exit_code"], 0)
        self.assertEqual(observation["head_commit"], head)
        self.assertEqual(final["evidence"]["head_commit"], head)
        self.assertTrue(final["evidence"]["passed"])
        self.assertEqual(final["evidence"]["commands"], 1)

    def test_a_host_without_an_os_sandbox_refuses_the_run(self):
        final, error = self.run_mission(NO_SANDBOX)
        self.assertEqual(error.code, "run.sandbox_unavailable")
        self.assertEqual(final["state"], "RECOVERY_REQUIRED")
        self.assertEqual(final["blocked_reason"], self.LAUNCH_REFUSAL)
        self.assertIsNone(final["run_id"])
        self.assertEqual(self.graph.nodes_of_type("Run", limit=10), [])
        self.assertIsNone(final["evidence"])
        certificate = final["outcome_receipt"]["completion_certificate"]
        self.assertIsNone(certificate["candidate_binding"]["candidate_head"])
        self.assertEqual(self.launches_recorded(), [])
        self.assertFalse(self.peer_log.exists())


if __name__ == "__main__":
    unittest.main()
