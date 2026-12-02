"""Socket-free JSONL transport proof using a disposable PostgreSQL graph."""

from collections import deque
from dataclasses import FrozenInstanceError
from io import BytesIO
import json
from pathlib import Path
from unittest import mock
import unittest
from uuid import NAMESPACE_URL, UUID, uuid5

from agentos import tool_interrupts
from agentos.runner.adapter import AdapterError
from agentos.runner.claude import ClaudeAdapter, ClaudePermissionError, REPLY_EVENT
from agentos.runner.claude_transport import (
    CLOSED_EVENT, PROMPT_EVENT, ClaudeStreamController, ClaudeTransportError,
)
from agentos.storage.database import Database
from agentos.storage.node_reads import select
from agentos.storage.project_graph import ProjectGraph
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_claude_tool_interrupts import control_request


def frame(message):
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


class ByteReader:
    """Nonblocking chunks, idle callbacks, exceptions and explicit EOF."""

    def __init__(self, *chunks):
        self.chunks = deque(chunks)

    def read(self, size):
        chunk = self.chunks.popleft() if self.chunks else None
        if callable(chunk):
            return chunk()
        if isinstance(chunk, Exception):
            raise chunk
        if isinstance(chunk, bytes) and len(chunk) > size:
            self.chunks.appendleft(chunk[size:])
            return chunk[:size]
        return chunk


class AmbiguousWriter(BytesIO):
    """May accept bytes and then fail; no caller may retry the remainder."""

    failure = None

    def write(self, data):
        if self.failure == "short":
            return super().write(data[:len(data) // 2])
        result = super().write(data)
        if self.failure == "write":
            raise BrokenPipeError("bytes already accepted")
        return result

    def flush(self):
        if self.failure == "flush":
            raise BrokenPipeError("flush outcome unknown")
        return super().flush()


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ClaudeTransportTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.reader, self.writer, self.output = ByteReader(), AmbiguousWriter(), BytesIO()
        self.stream = self.controller()
        self.stream.start("Inspect the worktree. λ")

    def controller(self, **changes):
        args = dict(run_id="run-stream", session_id="session-stream", reader=self.reader,
                    writer=self.writer, output=self.output)
        args.update(changes)
        return ClaudeStreamController(self.graph, **args)

    def receive(self, message=None):
        self.reader.chunks.append(frame(message or control_request()))
        self.assertTrue(self.stream.poll())
        [row] = self.stream.bridge.requests()
        return tool_interrupts.state(self.graph, row["interrupt_id"])

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(
            self.graph, held["interrupt_id"], choice=choice, actor="owner",
            answer_id=f"answer-{choice}", digest=extra.pop("digest", held["digest"]), **extra)

    def records(self, writer=None):
        return [json.loads(line) for line in (writer or self.writer).getvalue().splitlines()]

    def replies(self):
        return [row["response"] for row in self.records() if row["type"] == "control_response"]

    def test_initial_prompt_sent_once_including_reconstruction(self):
        self.stream.start("Inspect the worktree. λ")
        self.assertTrue(self.stream.poll())
        replacement = self.controller()
        replacement.start("Inspect the worktree. λ")
        self.assertTrue(replacement.poll())
        self.assertEqual(self.records(), [{"type": "user", "session_id": self.stream.session_id,
                                          "message": {"role": "user", "content": "Inspect the worktree. λ"},
                                          "parent_tool_use_id": None}])
        self.assertEqual(len(select(self.graph, "Event", kinds=(PROMPT_EVENT,))), 1)
        with self.assertRaisesRegex(ClaudeTransportError, "prompt_changed"):
            replacement.start("Another prompt")
        self.assertEqual(len(self.records()), 1)

    def test_fragmented_request_is_held_once_and_ordinary_bytes_survive(self):
        request = frame(control_request(command="printf 'λ'"))
        ordinary = b"CLI diagnostic\r\n" + frame({"type": "assistant", "message": {"text": "λ"}})
        # Fragment every byte, including a multi-byte UTF-8 codepoint.
        self.reader.chunks.extend(bytes([byte]) for byte in ordinary + request + request)
        while self.reader.chunks:
            self.assertTrue(self.stream.poll())
        [held] = self.stream.bridge.requests()
        self.assertEqual(held["status"], "held")
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["arguments"]["input"],
                         {"command": "printf 'λ'"})
        self.assertEqual(self.output.getvalue(), ordinary)
        self.assertEqual(self.replies(), [])

    def test_held_wrong_digest_and_paused_calls_wait_then_resume_allows_exactly_once(self):
        held = self.receive()
        self.assertTrue(self.stream.poll())
        self.assertIn("refused", self.answer(held, "approve", digest="sha256:wrong"))
        self.assertTrue(self.stream.poll())
        self.assertEqual(self.replies(), [])
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.reader.chunks.append(BlockingIOError())
        self.assertTrue(self.stream.poll())
        self.assertEqual(self.replies(), [])
        self.answer(held, "resume")
        self.assertTrue(self.stream.poll())
        self.assertTrue(self.stream.poll())
        self.assertEqual(self.replies(), [{"subtype": "success", "request_id": "req-1", "response": {
            "behavior": "allow", "updatedInput": {"command": "git status"}}}])
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "executed")

    def test_rejection_and_supersession_deny_original_even_if_successor_approved(self):
        for choice in ("reject", "edit"):
            with self.subTest(choice=choice):
                request = control_request(f"req-{choice}")
                self.reader.chunks.append(frame(request))
                self.stream.poll()
                row = next(row for row in self.stream.bridge.requests() if row["request_id"] == f"req-{choice}")
                held = tool_interrupts.state(self.graph, row["interrupt_id"])
                extra = {"arguments": {**held["arguments"], "input": {"command": "git push"}}} \
                    if choice == "edit" else {}
                result = self.answer(held, choice, **extra)
                if choice == "edit":
                    self.answer(tool_interrupts.state(self.graph, result["successor"]), "approve")
                self.stream.poll()
                self.assertEqual(self.replies()[-1]["request_id"], f"req-{choice}")
                self.assertEqual(self.replies()[-1]["response"]["behavior"], "deny")
        self.assertEqual(len(self.replies()), 2)

    def test_duplicate_delivery_after_graph_reopen_never_replays_allow(self):
        held = self.receive()
        self.answer(held, "approve")
        self.stream.poll()
        # Reopen the durable store, not just a new bridge over an in-memory state.
        self.database.close()
        self.database = Database(self.runtime_dsn)
        self.addCleanup(self.database.close)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.stream = self.controller()
        self.stream.start("Inspect the worktree. λ")
        duplicate = self.receive()
        self.assertEqual(duplicate["interrupt_id"], held["interrupt_id"])
        self.assertEqual(len(self.replies()), 1)
        self.assertEqual(len(self.records()), 2)

    def test_changed_arguments_under_request_id_deny_approved_original(self):
        held = self.receive()
        self.answer(held, "approve")
        self.receive(control_request(command="git push --force"))
        self.assertEqual(self.replies()[0]["response"]["behavior"], "deny")
        self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "cancelled")

    def test_eof_and_read_failure_do_not_send_queued_approval_or_reconnect(self):
        for ending in (b"", BrokenPipeError("disconnected")):
            with self.subTest(ending=ending):
                reader, writer = ByteReader(frame(control_request())), BytesIO()
                stream = self.controller(session_id=f"disconnect-{type(ending).__name__}",
                                         reader=reader, writer=writer)
                stream.start("prompt")
                stream.poll()
                [row] = stream.bridge.requests()
                held = tool_interrupts.state(self.graph, row["interrupt_id"])
                self.answer(held, "approve")
                reader.chunks.append(ending)
                if isinstance(ending, Exception):
                    with self.assertRaises(BrokenPipeError):
                        stream.poll()
                else:
                    self.assertFalse(stream.poll())
                self.assertFalse(stream.poll())
                rebuilt = self.controller(session_id=stream.session_id, writer=writer)
                with self.assertRaisesRegex(ClaudeTransportError, "closed"):
                    rebuilt.start("prompt")
                self.assertEqual([row["type"] for row in self.records(writer)], ["user"])

    def test_ambiguous_reply_writes_are_intended_before_send_and_never_replayed(self):
        for failure in ("write", "flush", "short"):
            with self.subTest(failure=failure):
                writer = AmbiguousWriter()
                reader = ByteReader(frame(control_request()))
                stream = self.controller(session_id=f"ambiguous-{failure}", reader=reader, writer=writer)
                stream.start("prompt")
                stream.poll()
                [row] = stream.bridge.requests()
                held = tool_interrupts.state(self.graph, row["interrupt_id"])
                self.answer(held, "approve")
                writer.failure = failure
                original_write = writer.write

                def checked_write(data):
                    intents = select(self.graph, "Event", kinds=(REPLY_EVENT,),
                                     payload={"interrupt_id": held["interrupt_id"]})
                    self.assertEqual(len(intents), 1)
                    return original_write(data)

                with mock.patch.object(writer, "write", side_effect=checked_write):
                    with self.assertRaisesRegex(ClaudePermissionError, "reply_in_doubt"):
                        stream.poll()
                self.assertEqual(tool_interrupts.state(self.graph, held["interrupt_id"])["status"], "in_doubt")
                before = writer.getvalue()
                self.assertFalse(stream.poll())
                rebuilt = self.controller(session_id=stream.session_id, writer=writer)
                self.assertEqual(rebuilt.bridge.settle(), [])
                self.assertEqual(writer.getvalue(), before)

    def test_prompt_write_failure_records_intent_and_is_not_retried(self):
        writer = AmbiguousWriter()
        writer.failure = "write"
        stream = self.controller(session_id="prompt-failure", writer=writer)
        with self.assertRaisesRegex(ClaudeTransportError, "prompt_in_doubt"):
            stream.start("prompt")
        self.assertEqual(len(self.records(writer)), 1)
        rebuilt = self.controller(session_id=stream.session_id, writer=writer)
        with self.assertRaisesRegex(ClaudeTransportError, "closed"):
            rebuilt.start("prompt")
        self.assertEqual(len(self.records(writer)), 1)

    def test_malformed_and_oversized_frames_fail_closed_before_settling(self):
        malformed = [b'{"type":"control_request",\n',
                     frame({"type": "control_request", "request": None}),
                     frame({**control_request(), "request_id": ""}),
                     frame({**control_request(), "request": {"subtype": "can_use_tool",
                                                              "tool_name": "Bash", "input": "ls"}}),
                     b'{"type":"control_request","type":"assistant"}\n',
                     b'{"type":"control_request","value":NaN}\n',
                     b'{"type":"control_request","value":"\xff"}\n',
                     b'[]\n', b'{' + b'x' * 512 + b'\n']
        for index, bad in enumerate(malformed):
            with self.subTest(bad=bad):
                reader, writer = ByteReader(frame(control_request())), BytesIO()
                stream = self.controller(session_id=f"malformed-{index}", reader=reader,
                                         writer=writer, max_frame_bytes=512)
                stream.start("prompt")
                stream.poll()
                [held] = stream.bridge.requests()
                self.answer(tool_interrupts.state(self.graph, held["interrupt_id"]), "approve")
                reader.chunks.append(bad)
                with self.assertRaises(ClaudeTransportError):
                    stream.poll()
                self.assertTrue(stream.closed)
                self.assertEqual(len(self.records(writer)), 1)
                self.assertEqual(len(stream._buffer), 0)
                rebuilt = self.controller(session_id=stream.session_id, writer=writer)
                self.assertFalse(rebuilt.poll())

    def test_unterminated_and_fragmented_oversized_permission_frames_fail_closed(self):
        for chunks, code in (((b'{"type":"control_request"}', b""), "truncated_frame"),
                             ((b'{"type":', b'x' * 200, b'x' * 200), "frame_too_large")):
            with self.subTest(code=code):
                writer = BytesIO()
                stream = self.controller(session_id=code, reader=ByteReader(*chunks),
                                         writer=writer, max_frame_bytes=256)
                stream.start("prompt")
                with self.assertRaisesRegex(ClaudeTransportError, code):
                    while stream.poll():
                        pass
                self.assertEqual(stream.bridge.requests(), [])
                self.assertEqual(len(self.records(writer)), 1)

    def test_run_settles_during_idle_reads_and_preserves_final_output(self):
        def approve_while_claude_waits():
            [row] = self.stream.bridge.requests()
            self.answer(tool_interrupts.state(self.graph, row["interrupt_id"]), "approve")

        self.reader.chunks.extend([frame(control_request()), approve_while_claude_waits,
                                   frame({"type": "result", "result": "done"}), b"last diagnostic", b""])
        with mock.patch("agentos.runner.claude_transport.time.sleep"):
            self.stream.run("Inspect the worktree. λ")
        self.assertEqual(self.replies()[0]["response"]["behavior"], "allow")
        self.assertEqual(self.output.getvalue(), frame({"type": "result", "result": "done"}) + b"last diagnostic")
        self.assertTrue(self.stream.closed)
        self.assertEqual(len(select(self.graph, "Event", kinds=(CLOSED_EVENT,))), 1)


class ClaudeAdapterLaunchTest(ClaudeTransportTest):
    """Run the durable transport proofs again through the public adapter seam."""

    def controller(self, **changes):
        args = dict(run_id="run-stream", session_id="session-stream", reader=self.reader,
                    writer=self.writer, output=self.output)
        args.update(changes)
        session = args.pop("session_id")
        try:
            UUID(session)
        except ValueError:
            session = str(uuid5(NAMESPACE_URL, session))
        self.adapter = ClaudeAdapter(executable=Path("/fixture/claude"), model="default-model")
        self.launch = self.adapter.permission_launch(
            worktree=self.root, run_id=args.pop("run_id"), session_id=session)
        return self.launch.stream_controller(self.graph, **args)

    def test_launch_arguments_preserve_isolation_and_execution_settings(self):
        for network in (False, True):
            for model in (None, "chosen-model"):
                with self.subTest(network=network, model=model):
                    launch = self.adapter.permission_launch(
                        worktree=self.root, run_id="run-argv", session_id=self.stream.session_id,
                        network=network, model=model, effort="high")
                    argv = launch.argv
                    self.assertEqual(argv[0], "/fixture/claude")
                    for flag in ("-p", "--safe-mode", "--include-partial-messages", "--verbose",
                                 "--strict-mcp-config", "--disable-slash-commands"):
                        self.assertIn(flag, argv)
                    for flag, value in (("--input-format", "stream-json"), ("--output-format", "stream-json"),
                                        ("--permission-prompt-tool", "stdio"), ("--permission-mode", "manual"),
                                        ("--setting-sources", ""), ("--session-id", self.stream.session_id),
                                        ("--model", model or "default-model"), ("--effort", "high")):
                        self.assertEqual(argv[argv.index(flag) + 1], value)
                    for forbidden in ("--allowedTools", "--allowed-tools", "Bash", "acceptEdits", "auto",
                                      "bypassPermissions", "dontAsk", "--dangerously-skip-permissions",
                                      "--allow-dangerously-skip-permissions"):
                        self.assertNotIn(forbidden, argv)
                    self.assertEqual("--disallowedTools" in argv, not network)
                    if not network:
                        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "WebFetch,WebSearch")
        legacy = self.adapter.build_argv(worktree=self.root)
        self.assertEqual(legacy[legacy.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(legacy[legacy.index("--allowedTools") + 1], "Bash")
        self.assertNotIn("--input-format", legacy)
        with self.assertRaisesRegex(AdapterError, "effort_invalid"):
            self.adapter.permission_launch(worktree=self.root, run_id="run-effort",
                                           session_id=self.stream.session_id, effort="invalid")

    def test_launch_binding_and_caller_streams_match_without_construction_writes(self):
        writer, output, reader = BytesIO(), BytesIO(), ByteReader()
        stream = self.launch.stream_controller(self.graph, reader=reader, writer=writer, output=output)
        self.assertIsInstance(stream, ClaudeStreamController)
        self.assertIs(stream.graph, self.graph)
        self.assertEqual((stream.run_id, stream.session_id), (self.launch.run_id, self.launch.session_id))
        self.assertEqual((stream.bridge.run_id, stream.bridge.session_id), (stream.run_id, stream.session_id))
        for actual, supplied in ((stream.reader, reader), (stream.writer, writer), (stream.output, output)):
            self.assertIs(actual, supplied)
        self.assertEqual((writer.getvalue(), output.getvalue()), (b"", b""))
        with self.assertRaises(FrozenInstanceError):
            self.launch.session_id = str(uuid5(NAMESPACE_URL, "another-session"))
        with self.assertRaises(TypeError):
            self.launch.stream_controller(self.graph, reader=reader, writer=writer, output=output,
                                          session_id=str(uuid5(NAMESPACE_URL, "another-session")))

    def test_missing_and_malformed_bindings_fail_before_any_stream_output(self):
        valid = dict(worktree=self.root, run_id="run-valid", session_id=self.stream.session_id)
        invalid = [None, "", " ", 1, True, [], {}, "id\n", "id\x00", "two words"]
        cases = [{**valid, field: value} for field in ("run_id", "session_id") for value in invalid]
        cases += [{**valid, "session_id": value} for value in
                  ("session-arbitrary", self.stream.session_id.replace("-", ""),
                   "{" + self.stream.session_id + "}", self.stream.session_id.upper())]
        cases += [{key: value for key, value in valid.items() if key != missing}
                  for missing in ("run_id", "session_id")]
        before = select(self.graph, "Event")
        for args in cases:
            with self.subTest(args=args):
                reader, writer, output = ByteReader(frame(control_request())), BytesIO(), BytesIO()
                with self.assertRaises((AdapterError, TypeError)):
                    launch = self.adapter.permission_launch(**args)
                    launch.stream_controller(self.graph, reader=reader, writer=writer, output=output).start("prompt")
                self.assertEqual((writer.getvalue(), output.getvalue()), (b"", b""))
                self.assertEqual(len(reader.chunks), 1)
        self.assertEqual(select(self.graph, "Event"), before)

    def test_approval_for_another_binding_cannot_release_this_request(self):
        mine = self.receive()
        for binding in ({"run_id": "run-other"}, {"session_id": "session-other"}):
            with self.subTest(binding=binding):
                reader, writer = ByteReader(frame(control_request())), BytesIO()
                other = self.controller(**binding, reader=reader, writer=writer)
                other.start("prompt")
                other.poll()
                [row] = other.bridge.requests()
                held = tool_interrupts.state(self.graph, row["interrupt_id"])
                self.assertNotEqual(held["interrupt_id"], mine["interrupt_id"])
                self.answer(held, "approve")
                self.stream.poll()
                self.assertEqual(self.replies(), [])
                other.poll()
                self.assertEqual(self.records(writer)[-1]["response"]["response"]["behavior"], "allow")
        self.assertEqual(tool_interrupts.state(self.graph, mine["interrupt_id"])["status"], "held")


if __name__ == "__main__":
    unittest.main()
