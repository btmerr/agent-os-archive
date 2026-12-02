"""Shared conformance matrix for the six Oracle transports' response-shape
validation.

Codex, Grok, Claude, OpenCode, Kimi, and Muse all funnel their final-message
JSON extraction and schema check through the single
``agentos.oracle.transport._project_schema_checked_reply`` reducer. This
module proves the same six cases (valid, non-JSON, missing-key, wrong-type,
extra-key, anyOf-branch-mismatch) reject or accept identically across every
transport, and pins the regression this reducer fixed: Claude's inline block
used to check only "is this valid JSON", never "does it match schema", so a
wrong-shape-but-valid-JSON reply used to sail through.

Fully hermetic: every transport's process/CLI boundary is mocked via
``agentos.oracle.transport._run_streaming`` (the same seam the existing
per-transport tests already patch). The only filesystem state used is a
tempfile.TemporaryDirectory this test creates and tears down itself; no git,
repo-identity, repository, or planner observation ever runs against the
candidate or canonical worktree.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.oracle.planner import Planner, TURN_SCHEMA
from agentos.oracle.transport import (
    _planning_reply_envelope,
    _project_schema_checked_reply,
    ClaudeOracleTransport,
    CodexOracleTransport,
    GrokOracleTransport,
    KimiOracleTransport,
    MuseOracleTransport,
    OpenCodeOracleTransport,
    OracleError,
)

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"kind": {"type": "string", "enum": ["message"]}},
    "required": ["kind"],
}

ANY_OF_SCHEMA = {
    "anyOf": [
        {"type": "object", "additionalProperties": False,
         "properties": {"a": {"type": "string"}}, "required": ["a"]},
        {"type": "object", "additionalProperties": False,
         "properties": {"b": {"type": "string"}}, "required": ["b"]},
    ],
}


def _codex_stream(message: str) -> str:
    return "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": message}}),
        json.dumps({"type": "turn.completed", "usage": {"total_tokens": 1}}),
    ])


def _grok_stream(message: str) -> str:
    return "\n".join([
        json.dumps({"type": "text", "data": message}),
        json.dumps({"type": "end", "sessionId": "session-1",
                    "usage": {"total_tokens": 1}}),
    ])


def _claude_stream(message: str) -> str:
    return "\n".join([
        json.dumps({"type": "system", "subtype": "init",
                    "session_id": "sess-1"}),
        json.dumps({"type": "result", "subtype": "success",
                    "is_error": False, "result": message,
                    "session_id": "sess-1"}),
    ])


def _opencode_stream(message: str) -> str:
    return "\n".join([
        json.dumps({"type": "text", "sessionID": "ses_new", "part": {
            "type": "text", "text": message}}),
        json.dumps({"type": "step_finish", "sessionID": "ses_new", "part": {
            "type": "step-finish", "tokens": {"input": 1, "output": 1}}}),
    ])


def _kimi_stream(message: str) -> str:
    return "\n".join([
        json.dumps({"type": "assistant", "session_id": "sess-1",
                    "message": message}),
        json.dumps({"type": "result", "session_id": "sess-1",
                    "usage": {"total_tokens": 1}}),
    ])


def _muse_stream(message: str) -> str:
    return json.dumps({
        "stream": {"kind": "session", "id": "muse-sess-1"},
        "payload_type": "run.terminal.completed",
        "payload": {"text": message, "usage": {"total_tokens": 1}},
    }) + "\n"


def _make_codex(state: Path) -> CodexOracleTransport:
    del state
    return CodexOracleTransport(executable=Path("/tmp/fake-codex"))


def _make_grok(state: Path) -> GrokOracleTransport:
    del state
    return GrokOracleTransport(executable=Path("/tmp/fake-grok"))


def _make_claude(state: Path) -> ClaudeOracleTransport:
    return ClaudeOracleTransport(
        executable=Path("/tmp/fake-claude"), state_root_path=state)


def _make_opencode(state: Path) -> OpenCodeOracleTransport:
    del state
    return OpenCodeOracleTransport(executable=Path("/usr/bin/true"))


def _make_kimi(state: Path) -> KimiOracleTransport:
    del state
    return KimiOracleTransport(executable=Path("/tmp/fake-kimi"))


def _make_muse(state: Path) -> MuseOracleTransport:
    return MuseOracleTransport(
        executable=Path("/tmp/fake-muse"), state_root_path=state)


# One entry per Oracle transport: a constructor and the provider-shaped
# stream its own _run_streaming call would emit for a given final message.
TRANSPORTS = {
    "codex": (_make_codex, _codex_stream),
    "grok": (_make_grok, _grok_stream),
    "claude": (_make_claude, _claude_stream),
    "opencode": (_make_opencode, _opencode_stream),
    "kimi": (_make_kimi, _kimi_stream),
    "muse": (_make_muse, _muse_stream),
}

BARE_MISSION = {
    "goal": "Accept bare planning bodies", "outcome": "Planning replies are readable",
    "why": "Preserve valid decisions", "included_scope": ["Normalize planning replies"],
    "excluded_scope": ["Other schemas"], "writable_paths": ["agentos/oracle/transport.py"],
    "verification_commands": [["python3", "-m", "unittest",
                               "tests.test_oracle_transport_schema_conformance"]],
    "criteria_coverage": [["Valid bare bodies pass"]], "criterion_obligations": None,
    "network": False, "limits": {"timeout_seconds": 60, "max_files": 1, "max_diff_lines": 50},
    "delivery": {"title": "Normalize planning replies", "endpoint": "pull_request",
                 "integrate_upstream": None},
    "success_criteria": ["Valid bare bodies pass"], "risks": [], "size_judgment": "small-code",
    "executor": None, "planning_effort": None, "reviewer_tier": None,
    "execution_model": None, "execution_effort": None, "structure_growth_budget": None,
    "covers": None,
}
BARE_PROJECT_PLAN = {
    "text": "Build the whole project", "requirements": [{"id": "R1", "text": "Accept replies"}],
    "groups": [{"title": "Normalize replies", "requirements": ["R1"],
                "depends_on": [], "text": "Implement normalization and tests"}],
}


class CodexToolAvailabilityTest(unittest.TestCase):
    def test_fresh_and_resumed_turns_enable_tools_with_read_only_isolation(self):
        transport = _make_codex(Path("/unused"))
        for thread_id in (None, "thread-1"):
            with self.subTest(thread_id=thread_id), mock.patch(
                    "agentos.oracle.transport._run_streaming",
                    return_value=(_codex_stream('{"kind":"message"}'), 0, "")) as run:
                transport.run_turn(prompt="read a file", workdir=Path("/tmp"),
                                   thread_id=thread_id, schema=SCHEMA)
                argv = run.call_args.args[0]
                self.assertIn("features.code_mode_host=true", argv)
                self.assertNotIn("code_mode_host", argv)
                for option in ('sandbox_mode="read-only"', 'approval_policy="never"',
                               "shell_environment_policy.inherit=none",
                               "--ignore-user-config", "--ignore-rules", "--strict-config"):
                    self.assertIn(option, argv)

    def test_tool_initialization_error_rejects_even_a_valid_final_reply(self):
        transport = _make_codex(Path("/unused"))
        error = json.dumps({"type": "item.completed", "item": {
            "type": "error", "message": "Code Mode is unavailable because code-mode host is disabled."}})
        good = _codex_stream('{"kind":"message"}')
        for stream in (error + "\n" + good, good + "\n" + error):
            with self.subTest(stream=stream), mock.patch(
                    "agentos.oracle.transport._run_streaming",
                    return_value=(stream, 0, "")):
                with self.assertRaisesRegex(OracleError, "oracle.turn_reported_failure"):
                    transport.run_turn(prompt="p", workdir=Path("/tmp"), schema=SCHEMA)


class ClaudeDefaultModelContractTest(unittest.TestCase):
    def test_default_and_pinned_turns_keep_plan_mode_schema_and_resume(self):
        cases = (
            (dict(), dict(), "claude-opus-5-5"),
            (dict(model="claude-fable-5"), dict(), "claude-fable-5"),
            (dict(), dict(model="claude-opus-5"), "claude-opus-5"),
        )
        for made, turn_kwargs, expected in cases:
            for thread_id in (None, "sess-0"):
                transport = ClaudeOracleTransport(
                    executable=Path("/tmp/fake-claude"), **made)
                with self.subTest(expected=expected, thread_id=thread_id), \
                        mock.patch(
                            "agentos.oracle.transport._run_streaming",
                            return_value=(_claude_stream('{"kind":"message"}'),
                                          0, "")) as run:
                    turn = transport.run_turn(
                        prompt="p", workdir=Path("/tmp"), schema=SCHEMA,
                        thread_id=thread_id, **turn_kwargs)
                    argv = run.call_args.args[0]
                    self.assertEqual(argv[argv.index("--model") + 1], expected)
                    self.assertEqual(
                        argv[argv.index("--permission-mode") + 1], "plan")
                    self.assertEqual(argv[argv.index("--disallowedTools") + 1], "Agent,Task",
                                     "no subagent transcripts in an Oracle stream")
                    self.assertEqual(argv.count("--resume"), int(bool(thread_id)))
                    if thread_id:
                        self.assertEqual(
                            argv[argv.index("--resume") + 1], thread_id)
                    self.assertIn(json.dumps(SCHEMA),
                                  run.call_args.kwargs["prompt"])
                    self.assertEqual(turn.thread_id, "sess-1")
                    self.assertEqual(turn.message, '{"kind":"message"}')

    def test_input_only_default_turn_keeps_no_tools_and_refuses_resume(self):
        transport = ClaudeOracleTransport(
            executable=Path("/tmp/fake-claude"), input_only=True)
        with mock.patch("agentos.oracle.transport._run_streaming",
                        return_value=(_claude_stream('{"kind":"message"}'),
                                      0, "")) as run:
            transport.run_turn(prompt="p", workdir=Path("/tmp"), schema=SCHEMA)
            with self.assertRaisesRegex(
                    OracleError, "oracle.input_only_resume_refused"):
                transport.run_turn(prompt="p", workdir=Path("/tmp"),
                                   thread_id="sess-0")
        argv = run.call_args.args[0]
        self.assertEqual(run.call_count, 1)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", argv)


class OracleTransportSchemaConformanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workdir = self.root / "repo"
        self.workdir.mkdir()
        self.state = self.root / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, name: str, message: str, schema: dict):
        make, stream = TRANSPORTS[name]
        transport = make(self.state)
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                return_value=(stream(message), 0, "")):
            return transport.run_turn(
                prompt="p", workdir=self.workdir, schema=schema)

    def test_mismatch_names_the_provider_thread_that_can_repair_it(self):
        # The planner asks the same thread for a valid envelope; without a
        # known thread the detail stays as it was.
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply("{}", SCHEMA, thread_id="sess-9")
        self.assertEqual(caught.exception.detail["thread_id"], "sess-9")
        self.assertEqual(caught.exception.detail["field"], "$.kind")
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply("not json", SCHEMA, thread_id="sess-9")
        self.assertEqual(caught.exception.detail["thread_id"], "sess-9")
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply("{}", SCHEMA)
        self.assertNotIn("thread_id", caught.exception.detail)

    def test_valid_reply_passes_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                turn = self._run(name, '{"kind":"message"}', SCHEMA)
                self.assertEqual(turn.message, '{"kind":"message"}')

    def test_bare_planning_bodies_pass_transport_checks_and_parse(self):
        planner = Planner(None, {})
        for body, kind in ((BARE_MISSION, "proposal"), (BARE_PROJECT_PLAN, "project_plan")):
            message = json.dumps(body)
            checked = _project_schema_checked_reply(message, TURN_SCHEMA)
            self.assertEqual(checked["kind"], kind)
            for name in TRANSPORTS:
                with self.subTest(transport=name, kind=kind):
                    turn = self._run(name, message, TURN_SCHEMA)
                    parsed = planner._parse(turn.message)
                    self.assertEqual(parsed["kind"], kind)
                    if kind == "proposal":
                        self.assertEqual(checked["mission"], body)
                        self.assertEqual(parsed["mission"], body)
                    else:
                        for key, value in body.items():
                            self.assertEqual(checked[key], value)
                            self.assertEqual(parsed[key], value)

    def test_incomplete_or_invalid_bodies_keep_missing_kind_error(self):
        invalid = [{"text": "missing kind"}, {"mission": BARE_MISSION},
                   {**BARE_MISSION, "network": "false"},
                   {**BARE_MISSION, "limits": {"timeout_seconds": 60}},
                   {**BARE_PROJECT_PLAN, "groups": "wrong type"},
                   {**BARE_PROJECT_PLAN, "requirements": None},
                   {**BARE_PROJECT_PLAN, "groups": [{"title": "incomplete"}]},
                   {**BARE_PROJECT_PLAN, "extra": True}]
        invalid += [{key: value for key, value in body.items() if key != missing}
                    for body, fields in ((BARE_MISSION, ("goal", "network")),
                                         (BARE_PROJECT_PLAN, ("text", "requirements", "groups")))
                    for missing in fields]
        for body in invalid:
            message = json.dumps(body)
            with self.subTest(body=body):
                with self.assertRaisesRegex(OracleError, "oracle.turn_shape_invalid"):
                    Planner(None, {})._parse(message)
            for name in TRANSPORTS:
                with self.subTest(transport=name, body=body):
                    with self.assertRaisesRegex(OracleError, "oracle.reply_schema_invalid") as caught:
                        self._run(name, message, TURN_SCHEMA)
                    self.assertEqual(caught.exception.detail["field"], "$.kind")
                    self.assertEqual(caught.exception.detail["observed"], "missing")

    def test_inference_respects_offered_kinds_and_preserves_explicit_kind(self):
        from agentos.brain import BATCH_SCHEMA
        from agentos.overseer import _REVIEW_SCHEMA
        for body, kind in ((BARE_MISSION, "proposal"), (BARE_PROJECT_PLAN, "project_plan")):
            restricted = copy.deepcopy(TURN_SCHEMA)
            restricted["properties"]["kind"]["enum"].remove(kind)
            for schema in (SCHEMA, ANY_OF_SCHEMA, restricted, BATCH_SCHEMA, _REVIEW_SCHEMA):
                with self.subTest(kind=kind, schema=schema):
                    self.assertIs(_planning_reply_envelope(body, schema), body)
                    with self.assertRaisesRegex(OracleError, "oracle.reply_schema_invalid"):
                        _project_schema_checked_reply(json.dumps(body), schema)
            for explicit in (None, "unknown"):
                reply = {**body, "kind": explicit}
                with self.subTest(kind=kind, explicit=explicit):
                    self.assertIs(_planning_reply_envelope(reply, TURN_SCHEMA), reply)
                    with self.assertRaisesRegex(OracleError, "oracle.reply_schema_invalid"):
                        _project_schema_checked_reply(json.dumps(reply), TURN_SCHEMA)
                    with self.assertRaisesRegex(OracleError, "oracle.turn_shape_invalid"):
                        Planner(None, {})._parse(json.dumps(reply))

    def test_large_rejected_reply_keeps_redacted_utf8_prefix(self):
        secrets = ("ghp_" + "a" * 36, "bearer-value", "api-private-value")
        opening = "  Planner reply:\n"
        message = opening + json.dumps({
            "text": f"{secrets[0]} Bearer {secrets[1]}; api_key={secrets[2]}; "
                    + "界" * 7000,
        }, ensure_ascii=False)
        self.assertGreater(len(message.encode("utf-8")), 20 * 1024)
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply(message, SCHEMA, thread_id="sess-9")
        self.assertEqual(caught.exception.code, "oracle.reply_schema_invalid")
        detail = caught.exception.detail
        self.assertEqual({key: detail[key] for key in (
            "field", "expected", "observed", "thread_id")}, {
                "field": "$.kind", "expected": "one of ['message']", "observed": "missing",
                "thread_id": "sess-9"})
        excerpt = detail["reply_excerpt"]
        self.assertTrue(excerpt.startswith(opening))
        self.assertLessEqual(len(excerpt.encode("utf-8")), 8192)
        self.assertGreater(len(excerpt.encode("utf-8")), 8189)
        self.assertTrue(excerpt.endswith("界"))
        self.assertNotIn("\ufffd", excerpt)
        for secret in secrets:
            self.assertNotIn(secret, json.dumps(detail))
        self.assertIn("[REDACTED]", excerpt)
        self.assertIn("Bearer <redacted>", excerpt)
        self.assertIn("api_key=<redacted>", excerpt)

    def test_non_json_reply_rejected_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                with self.assertRaisesRegex(
                        OracleError, "oracle.reply_schema_invalid") as caught:
                    self._run(name, "not json at all", SCHEMA)
                self.assertEqual(caught.exception.detail["reply_excerpt"], "not json at all")

    def test_missing_key_rejected_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                with self.assertRaisesRegex(
                        OracleError, "oracle.reply_schema_invalid"):
                    self._run(name, "{}", SCHEMA)

    def test_wrong_type_rejected_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                with self.assertRaisesRegex(
                        OracleError, "oracle.reply_schema_invalid"):
                    self._run(name, '{"kind": 5}', SCHEMA)

    def test_extra_key_rejected_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                with self.assertRaisesRegex(
                        OracleError, "oracle.reply_schema_invalid"):
                    self._run(
                        name, '{"kind":"message","extra":true}', SCHEMA)

    def test_anyof_branch_mismatch_rejected_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                with self.assertRaisesRegex(
                        OracleError, "oracle.reply_schema_invalid"):
                    self._run(name, '{"c":"neither branch"}', ANY_OF_SCHEMA)

    def test_anyof_branch_match_passes_for_every_transport(self):
        for name in TRANSPORTS:
            with self.subTest(transport=name):
                turn = self._run(name, '{"b":"second branch"}', ANY_OF_SCHEMA)
                self.assertEqual(turn.message, '{"b":"second branch"}')

    def test_claude_wrong_shape_reply_regression(self):
        """Before the shared reducer, ClaudeOracleTransport's inline check
        only confirmed the reply parsed as JSON -- it never checked the
        reply against ``schema``. A wrong-shape-but-valid-JSON reply like
        this one used to be silently accepted; it must now be rejected the
        same as every other transport."""
        with self.assertRaisesRegex(
                OracleError, "oracle.reply_schema_invalid"):
            self._run("claude", '{"totally": "wrong shape"}', SCHEMA)


class SessionIdArgvTest(unittest.TestCase):
    """A resume id reaches an engine's argv only as one plain session id."""

    RESUME_FLAG = {"codex": "resume", "grok": "--resume", "claude": "--resume",
                   "opencode": "--session", "kimi": "-S"}

    def _turn(self, name: str, root: Path, thread_id: str):
        """Run one resumed turn; return the process seam and any refusal."""
        make, stream = TRANSPORTS[name]
        with mock.patch("agentos.oracle.transport._run_streaming",
                        return_value=(stream('{"kind":"message"}'), 0, "")) as run, \
                mock.patch("agentos.oracle.transport._claude_oauth_token",
                           return_value=None):
            try:
                make(root).run_turn(prompt="p", workdir=root,
                                    thread_id=thread_id, schema=SCHEMA)
            except OracleError as error:
                return run, error
        return run, None

    def test_option_like_or_malformed_ids_never_start_a_process(self):
        refused = ("--mcp-config=/tmp/x", "sess\x00ion", "sess ion",
                   "sess\nion", "a" * 201)
        with tempfile.TemporaryDirectory() as directory:
            for name in self.RESUME_FLAG:
                for thread_id in refused:
                    with self.subTest(transport=name, thread_id=thread_id):
                        run, error = self._turn(name, Path(directory), thread_id)
                        self.assertIsNotNone(error)
                        self.assertEqual(error.code, "oracle.session_id_invalid")
                        run.assert_not_called()

    def test_uuid_and_opencode_ids_reach_the_resume_position_unchanged(self):
        accepted = ("0199a3f2-7c1e-7b40-9d8e-5f2a6c4b1e03",
                    "ses_3b2f9c1d7e8aFfQ2kLmN0pRsTu", "a" * 200)
        with tempfile.TemporaryDirectory() as directory:
            for name, flag in self.RESUME_FLAG.items():
                for thread_id in accepted:
                    with self.subTest(transport=name, thread_id=thread_id):
                        run, error = self._turn(name, Path(directory), thread_id)
                        self.assertIsNone(error)
                        argv = run.call_args.args[0]
                        self.assertEqual(argv[argv.index(flag) + 1], thread_id)


class RemoteConformanceTest(unittest.TestCase):
    def test_local_and_fly_transcripts_provider_options_and_streams_match(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        import base64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for engine, (make, frame) in TRANSPORTS.items():
                for resumed in (None, "previous-session"):
                    with self.subTest(engine=engine, resumed=resumed):
                        stdout = frame('{"kind":"message"}')
                        local = make(root)
                        parameters = dict(prompt="inspect safely", workdir=root, thread_id=resumed,
                            schema=SCHEMA, model="owner-model", reasoning_effort="high", timeout_seconds=5)
                        with mock.patch("agentos.oracle.transport._run_streaming", return_value=(stdout, 0, "")) as run, \
                                mock.patch("agentos.oracle.transport._claude_oauth_token", return_value=None):
                            expected = local.run_turn(**parameters)
                            local_prompt = run.call_args.kwargs["prompt"]
                            local_argv = run.call_args.args[0]
                        app = TurnMachines(stdout)
                        host = RemoteHost.from_dict(fly_entry(root, engines=[engine], engine_slots={engine: 1}))
                        remote = select_cli_transport(engine, state_root_path=root, hosts=[host], fly=app.transport(root))
                        stream = root / "stream.jsonl"; stream.write_text("prior\n")
                        launched = mock.Mock()
                        with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"), \
                                mock.patch("agentos.oracle.transport._run_streaming") as local_run, \
                                mock.patch("agentos.oracle.transport._claude_oauth_token") as credential:
                            actual = remote.run_turn(**parameters, stream_path=stream, on_launch=launched)
                        self.assertEqual(actual, expected)
                        local_run.assert_not_called(); credential.assert_not_called()
                        launched.assert_called_once_with()
                        self.assertEqual(stream.read_text(), "prior\n" + stdout)
                        self.assertEqual(app.request["prompt"], local_prompt)
                        argv = app.request["argv"]
                        model_flag = "-m" if engine == "kimi" else "--model"
                        self.assertEqual(argv[argv.index(model_flag) + 1], "owner-model")
                        for flag in ("--effort", "--reasoning-effort", "--resume", "--session", "-S"):
                            if flag in local_argv:
                                self.assertEqual(argv[argv.index(flag) + 1], local_argv[local_argv.index(flag) + 1])
                        if "--output-schema" in argv:
                            file = Path(argv[argv.index("--output-schema") + 1]).name
                            self.assertEqual(json.loads(base64.b64decode(app.request["files"][file])), SCHEMA)
                        if "--prompt-file" in argv:
                            file = Path(argv[argv.index("--prompt-file") + 1]).name
                            self.assertIn("inspect safely", base64.b64decode(app.request["files"][file]).decode())
                        self.assertNotIn("extra_env", app.request)
                        from agentos.oracle.remote_turn import session_key
                        self.assertEqual(app.request["session_key"],
                            session_key(engine, resumed) if resumed else None)

    def test_selector_prefers_available_local_and_refuses_unregistered_or_wrong_engine(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host = RemoteHost.from_dict(fly_entry(root))
            app = TurnMachines()
            local = select_cli_transport("codex", executable=Path("/local/codex"), hosts=[host], fly=app.transport(root))
            self.assertIsInstance(local, CodexOracleTransport)
            self.assertEqual(local.executable, Path("/local/codex"))
            self.assertEqual(app.calls, [])
            for hosts in ([], [host], [RemoteHost("ssh", "worker", "/repo", ("codex",))]):
                with self.assertRaises(OracleError) as error:
                    select_cli_transport("codex", state_root_path=root, hosts=hosts)
                self.assertEqual(error.exception.code, "oracle.transport_unavailable")

    def test_unreachable_and_unusable_workers_refuse_without_local_launch(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); host = RemoteHost.from_dict(fly_entry(root))
            for failure in ((503, '{"error":"unreachable"}'), (200, '[]')):
                app = TurnMachines(); fly = app.transport(root)
                with mock.patch.object(app, "http", return_value=failure), \
                        mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"), \
                        mock.patch("agentos.oracle.transport._run_streaming") as launch:
                    remote = select_cli_transport("claude", hosts=[host], fly=fly, state_root_path=root)
                    # The transport retains the injected bound method, so replace its seam explicitly.
                    fly._http = app.http
                    with self.assertRaises(OracleError) as error:
                        remote.run_turn(prompt="p", workdir=root, timeout_seconds=5)
                self.assertEqual(error.exception.code, "oracle.transport_unavailable")
                launch.assert_not_called()
                self.assertFalse(any(method == "POST" and url.endswith("/machines")
                    for method, url, body, timeout in app.calls))

    def test_supported_images_and_input_only_cancellation_contract(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.oracle.images import OracleImageInput
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        import base64, hashlib
        import random, struct, zlib
        # A valid supported PNG larger than one Fly exec stdin envelope.
        pixels = random.Random(47).randbytes(512 * 512 * 4)
        rows = b"".join(b"\0" + pixels[index:index + 2048] for index in range(0, len(pixels), 2048))
        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
        image = OracleImageInput(data, "image/png", hashlib.sha256(data).hexdigest(), "test-image")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for engine in ("codex", "claude"):
                app = TurnMachines(TRANSPORTS[engine][1]('{"kind":"message"}'))
                host = RemoteHost.from_dict(fly_entry(root, engines=[engine], engine_slots={engine: 1}))
                remote = select_cli_transport(engine, hosts=[host], fly=app.transport(root), state_root_path=root)
                with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
                    remote.run_turn(prompt="describe", workdir=root, input_images=(image,))
                from agentos.runner.fly_exec import EXEC_STDIN_MAX_BYTES
                self.assertGreater(len(app.staged_request), EXEC_STDIN_MAX_BYTES)
                self.assertTrue(all(len((body.get("stdin") or "").encode()) <= EXEC_STDIN_MAX_BYTES
                    for method, url, body, timeout in app.calls if body and "command" in body))
                if engine == "codex":
                    self.assertIn(base64.b64encode(data).decode(), app.request["files"].values())
                else:
                    self.assertIn(base64.b64encode(data).decode(), app.request["prompt"])
            app = TurnMachines(complete=False)
            remote = select_cli_transport("claude", hosts=[host],
                fly=app.transport(root), state_root_path=root, input_only=True, cancelled=lambda: True)
            with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
                with self.assertRaises(OracleError) as error:
                    remote.run_turn(prompt="p", workdir=root)
                self.assertEqual(error.exception.code, "oracle.cancelled")
                with self.assertRaises(OracleError) as error:
                    remote.run_turn(prompt="p", workdir=root, thread_id="previous")
                self.assertEqual(error.exception.code, "oracle.input_only_resume_refused")


if __name__ == "__main__":
    unittest.main()
