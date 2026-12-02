import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.paths import ensure_state_root
from agentos.runner.adapter import AdapterError, PreparedRun, RunContext
from agentos.runner import egress, linux_sandbox, remote, sandbox
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.grok import (
    GROK_DEFAULT_MODEL, GROK_USAGE_ABSENT, GROK_USAGE_UNPARSEABLE, GrokAdapter,
)
from agentos.runner.hermes import HermesAdapter
from agentos.runner.kimi import (
    KIMI_USAGE_ABSENT, KIMI_USAGE_UNPARSEABLE, KimiAdapter,
)
from agentos.runner.muse import (
    MUSE_DEFAULT_MODEL, MUSE_FALLBACK_MODEL, MUSE_USAGE_ABSENT,
    MUSE_USAGE_UNPARSEABLE, MuseAdapter,
)
from agentos.runner.opencode import OPENCODE_DEFAULT_MODEL, OpenCodeAdapter
from agentos.streamview import tail_events
from tests.test_linux_launch import HEAD, LAUNCHER_UID, _pairs, passing_drill


def setUpModule():
    # These tests read credentials from a temporary state root. A process run
    # as the Fly run user (the core's own user) reads that user's worker copy
    # instead, so the tests pin the state-root path.
    patcher = mock.patch(
        "agentos.runner.engine_credentials.worker_home", return_value=None)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class CodexAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))

    def test_argv_contains_isolation_contract(self):
        argv = self.adapter.build_argv(worktree=Path("/wt/r1"), model="gpt-5.6")
        self.assertTrue(argv[0].endswith("/fake/codex"))
        self.assertEqual(argv[1], "exec")
        self.assertIn("--ephemeral", argv)
        self.assertIn("--json", argv)
        self.assertIn("--model", argv)
        self.assertEqual(argv[-1], "-")
        joined = " ".join(argv)
        self.assertIn("sandbox_workspace_write.network_access=false", joined)
        self.assertIn(
            "shell_environment_policy.set="
            '{PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",'
            'PYTHONDONTWRITEBYTECODE="1"}',
            argv,
        )
        self.assertIn('trust_level=\\"untrusted\\"' if False else "untrusted", joined)
        self.assertIn('web_search="disabled"', joined)

    def test_network_posture_toggles(self):
        joined = " ".join(self.adapter.build_argv(worktree=Path("/wt"), network=True))
        self.assertIn("network_access=true", joined)
        self.assertIn('web_search="live"', joined)  # codex renamed enabled->live

    def test_host_containment_switches_codex_own_sandbox_off(self):
        joined = " ".join(self.adapter.build_argv(worktree=Path("/wt"), host_contained=True))
        self.assertIn("--sandbox danger-full-access", joined)
        self.assertIn('web_search="disabled"', joined)
        # Shell tools keep the proxy route the supervisor hands the process.
        self.assertIn('shell_environment_policy.inherit="all"', joined)
        self.assertRegex(joined, r'include_only=\["PATH","PYTHONDONTWRITEBYTECODE",.*"HTTPS_PROXY".*"NO_PROXY"')
        self.assertNotIn("inherit=none", joined)
        default = " ".join(self.adapter.build_argv(worktree=Path("/wt")))
        self.assertIn("--sandbox workspace-write", default)
        self.assertIn("shell_environment_policy.inherit=none", default)
        self.assertNotIn("include_only", default)

    def test_recorded_effort_reaches_the_engine(self):
        for effort in ("low", "medium", "high"):
            joined = " ".join(self.adapter.build_argv(
                worktree=Path("/wt"), effort=effort))
            self.assertIn(f'model_reasoning_effort="{effort}"', joined)

    def test_unknown_effort_is_dropped_not_passed(self):
        # --strict-config turns an unknown variant into a dead turn, so an
        # unrecognized value must never reach the process (web_search lesson).
        joined = " ".join(self.adapter.build_argv(
            worktree=Path("/wt"), effort="xhigh"))
        self.assertNotIn("model_reasoning_effort", joined)

    def test_adapter_declares_the_effort_capability(self):
        self.assertTrue(getattr(self.adapter, "accepts_effort", False))

    def test_parse_stream(self):
        lines = [
            json.dumps({"type": "session.created", "session_id": "s-1"}),
            "not json",
            json.dumps({"msg": {"type": "agent_message", "message": "did the thing"}}),
            json.dumps({"msg": {"type": "token_count",
                                "info": {"total_token_usage": {"total_tokens": 4321}}}}),
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.session_id, "s-1")
        self.assertEqual(summary.final_message, "did the thing")
        self.assertEqual(summary.tokens, 4321)
        self.assertEqual(summary.errors, [])

    def test_parse_realistic_usage_shapes_and_cost(self):
        lines = [
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 26549, "cached_input_tokens": 22272,
                "output_tokens": 1590, "reasoning_output_tokens": 700,
            }}),
            json.dumps({"msg": {"type": "token_count", "info": {
                "token_usage": {"input_tokens": 10, "output_tokens": 5},
                "total_token_usage": {
                    "input_tokens": 30000, "output_tokens": 2000,
                    "total_tokens": 34567,
                },
            }}, "total_cost_usd": 0.125}),
        ]
        turn_summary = self.adapter.parse_stream(lines[0])
        self.assertEqual(turn_summary.tokens, 28139)
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.tokens, 34567)
        self.assertEqual(summary.cost_usd, 0.125)
        self.assertEqual(summary.event_count, 2)

    def test_experimental_usage_derives_total_without_double_counting(self):
        summary = self.adapter.parse_stream(json.dumps({"msg": {
            "type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 100, "cached_input_tokens": 80,
                "output_tokens": 25, "reasoning_output_tokens": 12,
            }},
        }}))
        self.assertEqual(summary.tokens, 125)
        self.assertIsNone(summary.cost_usd)

    def test_malformed_optional_usage_does_not_erase_valid_usage(self):
        lines = [
            json.dumps({"type": "turn.completed", "usage": {
                "total_tokens": 90, "total_cost_usd": 0.03,
            }}),
            json.dumps({"type": "turn.completed", "usage": {
                "total_tokens": "unknown", "input_tokens": 5,
                "cached_input_tokens": 4, "total_cost_usd": "unknown",
            }}),
            "{malformed",
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.tokens, 90)
        self.assertEqual(summary.cost_usd, 0.03)
        self.assertEqual(summary.event_count, 2)


class ClaudeAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = ClaudeAdapter(executable=Path("/tmp/fake/claude"))

    def test_argv_shape(self):
        argv = self.adapter.build_argv(worktree=Path("/wt/r1"))
        self.assertTrue(argv[0].endswith("/fake/claude"))
        self.assertIn("-p", argv)
        self.assertIn("stream-json", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("acceptEdits", argv)
        self.assertIn("--disallowedTools", argv)

    def test_network_enabled_keeps_web_tools(self):
        argv = self.adapter.build_argv(worktree=Path("/wt/r1"), network=True)
        self.assertNotIn("--disallowedTools", argv)

    def test_declared_efforts_reach_the_cli_without_changing_model(self):
        self.assertTrue(self.adapter.accepts_effort)
        for effort in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                argv = self.adapter.build_argv(
                    worktree=Path("/wt"), model="claude-opus-5-5", effort=effort)
                self.assertEqual(argv[-4:], ["--model", "claude-opus-5-5", "--effort", effort])
                self.assertEqual(self.adapter.effective_effort(effort), effort)
        self.assertNotIn("--effort", self.adapter.build_argv(worktree=Path("/wt")))
        self.assertIsNone(self.adapter.effective_effort(None))

    def test_invalid_effort_refuses_before_executable_or_credentials(self):
        for effort in ("ultra", "", "HIGH", " high", False, 3, []):
            with self.subTest(effort=effort), mock.patch.object(
                    self.adapter, "resolve_executable") as executable, mock.patch.object(
                    self.adapter, "environment") as environment:
                with self.assertRaises(AdapterError) as caught:
                    self.adapter.prepare_run(RunContext(
                        worktree=Path("/wt"), run_dir=Path("/run"),
                        prompt_path=Path("/run/prompt"), effort=effort))
                self.assertEqual(caught.exception.code, "claude.effort_invalid")
                executable.assert_not_called()
                environment.assert_not_called()

    def test_secure_subscription_token_is_environment_only(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "arbitrary credential value"
            credential = root / "claude-oauth-token"
            credential.write_text(token, encoding="utf-8")
            credential.chmod(0o600)
            adapter = ClaudeAdapter(
                executable=Path("/tmp/fake/claude"), state_root_path=root)
            self.assertEqual(
                adapter.environment()["CLAUDE_CODE_OAUTH_TOKEN"], token)
            self.assertNotIn(token, " ".join(
                adapter.build_argv(worktree=Path("/wt/r1"))))

    def test_absent_and_blank_token_preserve_keychain_environment(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            adapter = ClaudeAdapter(state_root_path=root)
            baseline = adapter.environment()
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", baseline)
            self.assertEqual(baseline["PATH"], "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin")
            self.assertEqual(baseline["HOME"], Path.home().as_posix())
            self.assertEqual(baseline["USER"], os.environ.get("USER", ""))
            credential = root / "claude-oauth-token"
            credential.write_text(" \n", encoding="utf-8")
            credential.chmod(0o600)
            self.assertNotIn(
                "CLAUDE_CODE_OAUTH_TOKEN", adapter.environment())

    def test_insecure_token_is_rejected_without_disclosure(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "do-not-disclose-this"
            credential = root / "claude-oauth-token"
            credential.write_text(token, encoding="utf-8")
            credential.chmod(0o644)
            adapter = ClaudeAdapter(state_root_path=root)
            with self.assertRaisesRegex(RuntimeError, "mode 0600") as raised:
                adapter.environment()
            self.assertNotIn(token, str(raised.exception))

    def test_run_summary_redacts_exact_configured_token(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "not-a-recognized-token-shape"
            credential = root / "claude-oauth-token"
            credential.write_text(token, encoding="utf-8")
            credential.chmod(0o600)
            adapter = ClaudeAdapter(state_root_path=root)
            adapter.environment()
            summary = adapter.parse_stream(json.dumps({
                "type": "result", "result": f"accidental {token} echo",
            }))
            self.assertNotIn(token, summary.final_message)

    def test_parse_stream(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": []}}),
            json.dumps({
                "type": "result", "subtype": "success", "is_error": False,
                "result": "all done", "total_cost_usd": 0.42,
                "session_id": "abc",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            }),
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.session_id, "abc")
        self.assertEqual(summary.final_message, "all done")
        self.assertEqual(summary.cost_usd, 0.42)
        self.assertEqual(summary.tokens, 150)
        self.assertEqual(summary.errors, [])

    def test_error_result_recorded(self):
        summary = self.adapter.parse_stream(json.dumps({
            "type": "result", "subtype": "error_max_turns", "is_error": True,
        }))
        self.assertEqual(summary.errors, ["error_max_turns"])

    def test_trailing_task_notification_preserves_final_message(self):
        # run_in_background (e.g. a backgrounded unittest) can leave a
        # system/task_notification record as the actual last line, with no
        # closing result event ever emitted.
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {
                    "command": "python3 -m unittest ... &",
                }},
            ]}}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Ran the suite in the background.\n"
                                          "AGENTOS-COMPLETE: shipped the fix"},
            ]}}),
            json.dumps({"type": "system", "subtype": "task_notification",
                        "message": "background command finished"}),
        ]
        stream = "\n".join(lines)
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(
            summary.final_message,
            "Ran the suite in the background.\nAGENTOS-COMPLETE: shipped the fix",
        )
        self.assertFalse(summary.background_task_killed_after_final)

    def test_trailing_task_notification_without_kill_is_not_interruption(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Still working on it."},
            ]}}),
            json.dumps({"type": "system", "subtype": "task_notification",
                        "message": "background command finished"}),
        ]
        stream = "\n".join(lines)
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.final_message, "Still working on it.")
        self.assertFalse(summary.background_task_killed_after_final)

    # Regression fixture: the exact multi-frame reap burst captured in run
    # 01m0bme52gsdapve1gykw5hbh0's stdout tail -- a run_in_background task
    # still alive when the turn ended gets reported changing, killed, and
    # notified-stopped, then the background-task list goes empty, all after
    # the last content-bearing event and with no closing `result` record.
    _REAP_BURST = [
        json.dumps({"type": "system", "subtype": "background_tasks_changed",
                    "tasks": [{"id": "bg-1", "status": "running",
                               "description": "python3 -m unittest ... &"}]}),
        json.dumps({"type": "system", "subtype": "task_updated",
                    "task": {"id": "bg-1", "status": "killed"}}),
        json.dumps({"type": "system", "subtype": "task_notification",
                    "status": "stopped",
                    "message": "background command finished"}),
        json.dumps({"type": "system", "subtype": "background_tasks_changed",
                    "tasks": []}),
    ]

    def test_reap_burst_still_extracts_pre_burst_final_message(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Ran the suite in the background.\n"
                                          "AGENTOS-COMPLETE: shipped the fix"},
            ]}}),
            *self._REAP_BURST,
        ]
        stream = "\n".join(lines)
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(
            summary.final_message,
            "Ran the suite in the background.\nAGENTOS-COMPLETE: shipped the fix",
        )
        self.assertTrue(summary.background_task_killed_after_final)

    def test_reap_burst_records_background_task_interruption(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Kicked off the suite in the "
                                          "background and stopped there."},
            ]}}),
            *self._REAP_BURST,
        ]
        stream = "\n".join(lines)
        summary = self.adapter.parse_stream(stream)
        self.assertTrue(summary.background_task_killed_after_final)

    def test_no_killed_task_in_burst_is_not_interruption(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Still working on it."},
            ]}}),
            json.dumps({"type": "system", "subtype": "background_tasks_changed",
                        "tasks": [{"id": "bg-1", "status": "running"}]}),
            json.dumps({"type": "system", "subtype": "task_notification",
                        "status": "stopped",
                        "message": "background command finished"}),
        ]
        stream = "\n".join(lines)
        summary = self.adapter.parse_stream(stream)
        self.assertFalse(summary.background_task_killed_after_final)


class ClaudeOracleTransportDriftTest(unittest.TestCase):
    """Bootstrap constraint: ClaudeOracleTransport carries its own copy of
    the durable-credential read and redaction because writing
    agentos/runner/claude.py would drag the fix onto the guarded lane whose
    reviewers it restores. This test imports BOTH modules (writes neither)
    and pins the two copies together until the dedupe mission lands."""

    def test_same_state_root_filename_and_identical_redaction(self):
        from agentos.oracle import transport as oracle_transport

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "synthetic-shared-token"
            credential = root / "claude-oauth-token"
            credential.write_text(token, encoding="utf-8")
            credential.chmod(0o600)
            adapter = ClaudeAdapter(
                executable=Path("/tmp/fake/claude"), state_root_path=root)
            # Both resolve the same state-root filename: the token written
            # under that one name is what each reader returns.
            self.assertEqual(adapter.oauth_token(), token)
            self.assertEqual(
                oracle_transport._claude_oauth_token(root), token)
            adapter._active_oauth_token = token
            for sample in (
                f"prefix {token} suffix {token}",
                "no secret here",
                token,
                "",
            ):
                self.assertEqual(
                    adapter.redact_oauth_token(sample),
                    oracle_transport._redact_claude_oauth_token(sample, token))


class PreparedRunValidationTest(unittest.TestCase):
    """setup_artifacts and stdin_mode are validated at prepare time, not
    deferred to process.launch()'s late run_dir.already_used failure."""

    def test_reserved_supervisor_artifact_name_rejected(self):
        for reserved in ("stdout", "stderr", "exit", "outcome", "control",
                         "request.json", "supervisor.log"):
            with self.subTest(reserved=reserved):
                with self.assertRaises(AdapterError) as raised:
                    PreparedRun(argv=("a",), environment={},
                               setup_artifacts=(reserved,))
                self.assertEqual(
                    raised.exception.code, "prepared_run.setup_artifact_reserved")

    def test_non_reserved_setup_artifact_accepted(self):
        prepared = PreparedRun(argv=("a",), environment={},
                               setup_artifacts=("codex-home",))
        self.assertEqual(prepared.setup_artifacts, ("codex-home",))

    def test_stdin_mode_restricted_to_declared_set(self):
        for mode in ("prompt", "devnull"):
            PreparedRun(argv=("a",), environment={}, stdin_mode=mode)
        with self.assertRaises(AdapterError) as raised:
            PreparedRun(argv=("a",), environment={}, stdin_mode="pty")
        self.assertEqual(raised.exception.code, "prepared_run.stdin_mode_invalid")


class _PrepareRunFixture(unittest.TestCase):
    """Shared tmp worktree/run_dir/RunContext scaffold for the prepare_run
    table-driven tests below (Codex, Claude, grok/kimi/opencode/muse/hermes,
    and compatibility parity)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.worktree = self.root / "wt"
        self.worktree.mkdir()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        # Preparation fixtures must not depend on a real host sandbox, including
        # scratch cleanup callers now that Hermes also requires containment.
        for patch in _PrepareRunFixture.available_sandbox(self):
            self.enterContext(patch)

    def tearDown(self):
        self.tmp.cleanup()

    def context(self, **overrides):
        kwargs = dict(worktree=self.worktree, run_dir=self.run_dir,
                      prompt_path=self.run_dir / "prompt")
        kwargs.update(overrides)
        return RunContext(**kwargs)

    def available_sandbox(self):
        exec_path = getattr(self, "fake_sandbox_exec", None)
        if exec_path is None:
            exec_path = self.root / "fake-sandbox-exec"
            exec_path.write_text("", encoding="utf-8")
            self.fake_sandbox_exec = exec_path
        return mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "Seatbelt", True, "fail-closed"),
        ), mock.patch.object(sandbox, "SANDBOX_EXEC", str(exec_path))

class ScratchStateRootPrepareRunTest(_PrepareRunFixture):
    def test_every_executor_gets_private_disposable_state_and_can_launch(self):
        from agentos.runner import process
        from tests.test_executor_scratch_state import _make_executable

        adapters = (
            CodexAdapter(executable=Path("/tmp/fake/codex")),
            ClaudeAdapter(executable=Path("/tmp/fake/claude"), state_root_path=self.root),
            KimiAdapter(executable=Path("/tmp/fake/kimi")),
            GrokAdapter(executable=_make_executable(self.root / "grok")),
            MuseAdapter(executable=Path("/tmp/fake/muse"), state_root_path=self.root),
            HermesAdapter(executable=Path("/tmp/fake/hermes")),
            OpenCodeAdapter(executable=Path("/usr/bin/true")),
        )
        for adapter in adapters:
            with self.subTest(engine=adapter.engine_id):
                run_dir = self.run_dir / adapter.engine_id
                run_dir.mkdir()
                context = self.context(run_dir=run_dir, prompt_path=run_dir / "prompt")
                capability_patch, exec_patch = self.available_sandbox()
                with capability_patch, exec_patch, mock.patch.dict(
                    os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "live-state")},
                ):
                    prepared = adapter.prepare_run(context)
                    scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
                    self.assertEqual(scratch, run_dir / "state-root")
                    self.assertTrue(scratch.is_dir())
                    self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)
                    self.assertFalse(scratch.is_relative_to(self.worktree))
                    self.assertIn("state-root", prepared.setup_artifacts)
                    (scratch / "test-state").write_text("scratch only")
                    with mock.patch.dict(os.environ, {
                        "AGENTOS_STATE_ROOT": prepared.environment["AGENTOS_STATE_ROOT"],
                    }):
                        created = ensure_state_root()
                        (created / "from-ensure").write_text("ensured")
                    self.assertEqual(created.resolve(), scratch.resolve())
                    self.assertTrue((scratch / "from-ensure").is_file())
                    self.assertFalse((self.worktree / "from-ensure").exists())
                    scratch.chmod(0o755)
                    adapter.prepare_run(context)
                    self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)
                    self.assertEqual((scratch / "test-state").read_text(), "scratch only")

                    next_run = run_dir.parent / f"{adapter.engine_id}-next"
                    next_run.mkdir()
                    next_prepared = adapter.prepare_run(self.context(
                        run_dir=next_run, prompt_path=next_run / "prompt"))
                    next_scratch = Path(next_prepared.environment["AGENTOS_STATE_ROOT"])
                    self.assertNotEqual(scratch, next_scratch)
                    self.assertFalse((next_scratch / 'test-state').exists())

                # Exercise the supervisor's actual setup admission and request
                # payload without spawning a detached process in the test.
                with mock.patch.object(process.subprocess, "Popen") as spawn, \
                        mock.patch.object(process.threading, "Thread"):
                    spawn.return_value.pid = 12345
                    process.launch(
                        run_node_id=f"test-{adapter.engine_id}",
                        run_dir=run_dir, argv=list(prepared.argv), cwd=self.worktree,
                        prompt="test", environment=dict(prepared.environment),
                        timeout_seconds=1, stdin_mode=prepared.stdin_mode,
                        setup_artifacts=prepared.setup_artifacts,
                    )
                request = json.loads((run_dir / "request.json").read_text())
                self.assertEqual(request["environment"]["AGENTOS_STATE_ROOT"], str(scratch))
                self.assertEqual(list(self.worktree.iterdir()), [])
                shutil.rmtree(run_dir)
                self.assertFalse(scratch.exists())

    def test_executor_prompt_directs_tests_to_the_scratch_root(self):
        from agentos.service import MissionService

        service = object.__new__(MissionService)
        prompt = service._executor_prompt({"engine": "codex"}, "agentos/test")
        self.assertIn(
            "`AGENTOS_STATE_ROOT` points at a per-run scratch state root outside the "
            "worktree, and state-root-using tests must use it rather than writing under "
            "the checkout.", prompt,
        )


class CodexPrepareRunTest(_PrepareRunFixture):
    """Table-driven: fresh/resumed positive paths, invalid resume combos
    rejected deterministically at prepare time (never a late CLI parse)."""

    def setUp(self):
        super().setUp()
        self.adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))

    def test_open_egress_keeps_codex_own_sandbox(self):
        prepared = self.adapter.prepare_run(self.context(
            execution_mode="fresh", egress=egress.OPEN))
        self.assertTrue(prepared.argv[0].endswith("/fake/codex"), prepared.argv[0])
        self.assertIn("workspace-write", prepared.argv)
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())
        self.assertFalse((self.run_dir / egress.MANIFEST_NAME).exists())
        self.assertNotIn("HTTPS_PROXY", prepared.environment)

    def test_scratch_state_reaches_shell_tools_in_every_execution_mode(self):
        for mode in (None, "fresh", "resumed"):
            for policy in (egress.OPEN, egress.EgressPolicy("scoped")):
                with self.subTest(mode=mode, egress=policy.mode):
                    capability_patch, exec_patch = self.available_sandbox()
                    with capability_patch, exec_patch:
                        prepared = self.adapter.prepare_run(self.context(
                            execution_mode=mode, egress=policy,
                            session_id="session-00001111",
                            codex_session_home=self.root / "prior" / "codex-home"))
                    argv = prepared.argv
                    grant = argv.index("--add-dir")
                    self.assertEqual(argv[grant + 1], str(self.run_dir))
                    setting = "shell_environment_policy.set.AGENTOS_STATE_ROOT="
                    override = next(arg for arg in argv if arg.startswith(setting))
                    self.assertEqual(json.loads(override[len(setting):]),
                                     prepared.environment["AGENTOS_STATE_ROOT"])
                    self.assertGreater(argv.index(override), next(
                        i for i, arg in enumerate(argv)
                        if arg.startswith("shell_environment_policy.set=")))
                    if mode == "resumed":
                        self.assertLess(grant, argv.index("resume"))
                        self.assertLess(argv.index(override), argv.index("resume"))
                    self.assertEqual(argv[-1], "-")

    def test_scoped_egress_wraps_codex_in_the_host_profile(self):
        capability_patch, exec_patch = self.available_sandbox()
        policy = egress.EgressPolicy("scoped", ("api.github.com:443",))
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context(
                execution_mode="fresh", egress=policy))
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))
        joined = " ".join(prepared.argv)
        self.assertIn("--sandbox danger-full-access", joined)
        self.assertNotIn("workspace-write", joined)
        profile = (self.run_dir / "sandbox.sbpl").read_text()
        self.assertIn("(deny network*)", profile)
        self.assertIn(Path("~/.codex").expanduser().resolve().as_posix(), profile)
        manifest = json.loads((self.run_dir / egress.MANIFEST_NAME).read_text())
        self.assertEqual(manifest["engine"], "codex")
        self.assertEqual(manifest["mission_destinations"], ["api.github.com:443"])
        self.assertIn("chatgpt.com:443", manifest["allowlist"])
        self.assertIn("api.github.com:443", manifest["allowlist"])
        # The proxy address is the supervisor's to hand over, never the adapter's.
        self.assertNotIn("HTTPS_PROXY", prepared.environment)

    def test_scoped_resumed_run_keeps_its_session_home_writable(self):
        previous = self.root / "previous-run" / "codex-home"
        previous.mkdir(parents=True)
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context(
                execution_mode="resumed", session_id="sess-abcdef12",
                codex_session_home=previous, egress=egress.EgressPolicy("scoped")))
        self.assertEqual(prepared.environment["CODEX_HOME"], previous.as_posix())
        profile = (self.run_dir / "sandbox.sbpl").read_text()
        self.assertIn(f'(subpath "{previous.resolve().as_posix()}")', profile)

    def test_scoped_egress_fails_closed_without_sandbox_exec(self):
        with mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "unavailable", False, "fail-closed"),
        ):
            with self.assertRaises(AdapterError) as raised:
                self.adapter.prepare_run(self.context(
                    execution_mode="fresh", egress=egress.EgressPolicy("scoped")))
        self.assertEqual(raised.exception.code, "run.sandbox_unavailable")
        self.assertFalse((self.run_dir / egress.MANIFEST_NAME).exists())

    def context(self, **overrides):
        overrides.setdefault("execution_mode", "fresh")
        return super().context(**overrides)

    def test_fresh_run_uses_a_persistent_home_under_the_run_directory(self):
        # execution_mode="fresh" is a decided mode (service.py always supplies
        # one), not the direct-caller-only stateless default: build_argv only
        # emits --ephemeral when execution_mode is None.
        prepared = self.adapter.prepare_run(self.context())
        self.assertNotIn("--ephemeral", prepared.argv)
        self.assertNotIn("resume", prepared.argv)
        self.assertEqual(
            prepared.environment["CODEX_HOME"],
            (self.run_dir / "codex-home").as_posix())
        self.assertEqual(prepared.setup_artifacts, ("codex-home", "state-root", "git-guard"))
        self.assertEqual(prepared.stdin_mode, "prompt")

    def test_resumed_run_uses_the_declared_session_home_and_id(self):
        session_home = self.root / "prior" / "codex-home"
        prepared = self.adapter.prepare_run(self.context(
            execution_mode="resumed", session_id="session-00001111",
            codex_session_home=session_home))
        self.assertNotIn("--ephemeral", prepared.argv)
        at = prepared.argv.index("resume")
        self.assertEqual(prepared.argv[at + 1], "session-00001111")
        self.assertEqual(prepared.argv[-1], "-")
        self.assertEqual(
            prepared.environment["CODEX_HOME"], session_home.as_posix())

    def test_resumed_with_missing_session_id_rejected_at_prepare_time(self):
        with self.assertRaises(AdapterError) as raised:
            self.adapter.prepare_run(self.context(execution_mode="resumed"))
        self.assertEqual(raised.exception.code, "codex.session_id_invalid")

    def test_resumed_with_malformed_session_id_rejected_at_prepare_time(self):
        with self.assertRaises(AdapterError) as raised:
            self.adapter.prepare_run(self.context(
                execution_mode="resumed", session_id="short",
                codex_session_home=self.root / "home"))
        self.assertEqual(raised.exception.code, "codex.session_id_invalid")

    def test_resumed_with_missing_session_home_rejected_at_prepare_time(self):
        with self.assertRaises(AdapterError) as raised:
            self.adapter.prepare_run(self.context(
                execution_mode="resumed", session_id="session-00001111"))
        self.assertEqual(raised.exception.code, "codex.session_home_invalid")


class ClaudePrepareRunTest(_PrepareRunFixture):
    """Table-driven: with/without network, sandbox-exec present/absent."""

    def setUp(self):
        super().setUp()
        self.adapter = ClaudeAdapter(
            executable=Path("/tmp/fake/claude"), state_root_path=self.root)
        self.fake_sandbox_exec = self.root / "fake-sandbox-exec"
        self.fake_sandbox_exec.write_text("", encoding="utf-8")

    def available_sandbox(self):
        return mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "Seatbelt", True, "fail-closed"),
        ), mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.fake_sandbox_exec))

    def test_prepare_run_wraps_the_write_sandbox_when_available(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context(effort="high"))
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))
        self.assertIn("-f", prepared.argv)
        profile = self.run_dir / "sandbox.sbpl"
        self.assertTrue(profile.is_file())
        self.assertIn(self.worktree.resolve().as_posix(), profile.read_text())
        self.assertEqual(prepared.environment["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(prepared.stdin_mode, "prompt")
        self.assertEqual(prepared.effective_execution_effort, "high")
        self.assertEqual(prepared.argv[-2:], ("--effort", "high"))

    def test_prepare_run_network_posture_reaches_argv_inside_the_wrap(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            with_network = self.adapter.prepare_run(self.context(network=True))
            without_network = self.adapter.prepare_run(self.context(network=False))
        self.assertNotIn("--disallowedTools", with_network.argv)
        self.assertIn("--disallowedTools", without_network.argv)

    def test_prepare_run_injects_oauth_token_into_environment(self):
        token = "arbitrary claude subscription token"
        credential = self.root / "claude-oauth-token"
        credential.write_text(token, encoding="utf-8")
        credential.chmod(0o600)
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context())
        self.assertEqual(prepared.environment["CLAUDE_CODE_OAUTH_TOKEN"], token)

    def test_prepare_run_fails_closed_when_sandbox_exec_is_unavailable(self):
        with mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "unavailable", False, "fail-closed"),
        ):
            with self.assertRaises(AdapterError) as raised:
                self.adapter.prepare_run(self.context())
        self.assertEqual(raised.exception.code, "run.sandbox_unavailable")
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())


class _SandboxedPrepareRunMixin:
    """Shared wrap / fail-closed / compatibility-parity cases for adapters
    that declare needs_write_sandbox."""

    expected_stdin_mode = "devnull"
    expected_setup_artifacts = ("state-root",)

    def setUp(self):
        super().setUp()
        self.fake_sandbox_exec = self.root / "fake-sandbox-exec"
        self.fake_sandbox_exec.write_text("", encoding="utf-8")
        self.adapter = self.make_adapter()

    def test_prepare_run_wraps_the_write_sandbox_when_available(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context())
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))
        self.assertIn("-f", prepared.argv)
        profile = self.run_dir / "sandbox.sbpl"
        self.assertTrue(profile.is_file())
        self.assertIn(self.worktree.resolve().as_posix(), profile.read_text())
        self.assertEqual(prepared.environment["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(prepared.stdin_mode, self.expected_stdin_mode)
        self.assertEqual(prepared.setup_artifacts, self.expected_setup_artifacts)

    def test_prepare_run_fails_closed_when_sandbox_exec_is_unavailable(self):
        with mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "unavailable", False, "fail-closed"),
        ):
            with self.assertRaises(AdapterError) as raised:
                self.adapter.prepare_run(self.context())
        self.assertEqual(raised.exception.code, "run.sandbox_unavailable")
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())

    def test_open_egress_leaves_sockets_and_manifest_alone(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            self.adapter.prepare_run(self.context())
        self.assertNotIn("(deny network*)", (self.run_dir / "sandbox.sbpl").read_text())
        self.assertFalse((self.run_dir / egress.MANIFEST_NAME).exists())

    def test_scoped_egress_denies_sockets_and_writes_the_manifest(self):
        capability_patch, exec_patch = self.available_sandbox()
        policy = egress.EgressPolicy("scoped", ("198.51.100.7:8443",))
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context(egress=policy))
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))
        self.assertIn("(deny network*)", (self.run_dir / "sandbox.sbpl").read_text())
        manifest = json.loads((self.run_dir / egress.MANIFEST_NAME).read_text())
        self.assertEqual(manifest["engine"], self.adapter.engine_id)
        self.assertEqual(manifest["engine_hosts"], list(self.adapter.egress_hosts))
        self.assertIn("198.51.100.7:8443", manifest["allowlist"])
        self.assertNotIn("HTTPS_PROXY", prepared.environment)

class GrokPrepareRunTest(_SandboxedPrepareRunMixin, _PrepareRunFixture):
    def make_adapter(self):
        from tests.test_executor_scratch_state import _make_executable

        return GrokAdapter(executable=_make_executable(self.root / "grok"))


class KimiPrepareRunTest(_SandboxedPrepareRunMixin, _PrepareRunFixture):
    def make_adapter(self):
        return KimiAdapter(executable=Path("/tmp/fake/kimi"))


class OpenCodePrepareRunTest(_SandboxedPrepareRunMixin, _PrepareRunFixture):
    expected_stdin_mode = "prompt"
    expected_setup_artifacts = ("opencode-config", "state-root")

    def make_adapter(self):
        return OpenCodeAdapter(executable=Path("/usr/bin/true"))

    def test_prepare_run_emits_the_default_model_pin(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context())
        argv = list(prepared.argv)
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)

    def test_missing_executable_raises_before_sandbox_wrap(self):
        adapter = OpenCodeAdapter(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with self.assertRaises(AdapterError) as caught:
            adapter.prepare_run(self.context())
        self.assertEqual(caught.exception.code, "executable.missing")
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())

    def test_non_file_executable_raises_before_sandbox_wrap(self):
        adapter = OpenCodeAdapter(executable=self.root)
        with self.assertRaises(AdapterError) as caught:
            adapter.prepare_run(self.context())
        self.assertEqual(caught.exception.code, "executable.missing")
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())

    def test_prepare_run_preserves_environment_for_run_side_effects(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context(network=True))
        config_dir = self.run_dir / "opencode-config"
        self.assertTrue(config_dir.is_dir())
        self.assertEqual(
            prepared.environment["OPENCODE_CONFIG_DIR"], config_dir.as_posix())
        self.assertIn("OPENCODE_CONFIG_CONTENT", prepared.environment)
        self.assertEqual(
            prepared.setup_artifacts, ("opencode-config", "state-root"))

    def test_prepare_run_exports_scratch_state_over_ambient(self):
        extra_before = OpenCodeAdapter.sandbox_extra_writable
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch, mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "ambient")},
        ):
            prepared = self.adapter.prepare_run(self.context())
        scratch = Path(prepared.environment["AGENTOS_STATE_ROOT"])
        self.assertEqual(scratch, self.run_dir / "state-root")
        self.assertNotEqual(scratch, self.root / "ambient")
        self.assertTrue(scratch.is_dir())
        self.assertFalse(scratch.is_relative_to(self.worktree))
        self.assertEqual(OpenCodeAdapter.sandbox_extra_writable, extra_before)
        self.assertTrue(OpenCodeAdapter.needs_write_sandbox)
        self.assertEqual(prepared.argv[0], str(self.fake_sandbox_exec))


class MusePrepareRunTest(_SandboxedPrepareRunMixin, _PrepareRunFixture):
    def make_adapter(self):
        return MuseAdapter(
            executable=Path("/tmp/fake/muse"), state_root_path=self.root)

    def test_prepare_run_bootstraps_muse_home(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context())
        muse_home = self.root / "muse-home"
        self.assertEqual(
            prepared.environment["XDG_CONFIG_HOME"], muse_home.as_posix())
        self.assertTrue((muse_home / "muse" / "settings.json").is_file())


class HermesPrepareRunTest(_PrepareRunFixture):
    def setUp(self):
        super().setUp()
        self.adapter = HermesAdapter(executable=Path("/tmp/fake/hermes"))

    def test_prepare_run_launches_wrapped_through_the_cleaner(self):
        capability_patch, exec_patch = self.available_sandbox()
        with capability_patch, exec_patch:
            prepared = self.adapter.prepare_run(self.context())
        self.assertEqual(prepared.argv[:3], (
            str(self.fake_sandbox_exec), "-f", str(self.run_dir / "sandbox.sbpl")))
        self.assertEqual(prepared.argv[3:], (
            *sandbox.cleaner_argv(), str(self.adapter.resolve_executable()), "--oneshot", ""))
        self.assertEqual(prepared.environment["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(
            prepared.environment.get("NO_COLOR"),
            os.environ.get("NO_COLOR", "1"))
        # Hermes runs from a run-local home whose config names no MCP servers,
        # so its home and configuration selectors never pass through.
        pinned = {"HOME", "HERMES_HOME", "HERMES_CONFIG", "XDG_CONFIG_HOME", "PWD"}
        for key, value in os.environ.items():
            if key in {"PYTHONDONTWRITEBYTECODE", "AGENTOS_STATE_ROOT"} | pinned:
                continue
            if re.match(r"HERMES_\w*(?:HOME|PROFILE|CONFIG)", key):
                self.assertNotIn(key, prepared.environment)
                continue
            self.assertEqual(prepared.environment.get(key), value)
        home = prepared.environment["HERMES_HOME"]
        self.assertEqual(prepared.environment["HOME"], home)
        self.assertTrue(home.endswith("/hermes-home"), home)
        self.assertNotEqual(home, os.environ.get("HOME"))
        self.assertEqual(prepared.environment["HERMES_CONFIG"], home + "/config.yaml")
        self.assertEqual(prepared.stdin_mode, "prompt")
        self.assertEqual(prepared.setup_artifacts, ("state-root",))
        self.assertTrue((self.run_dir / "sandbox.sbpl").exists())

    def test_prepare_run_refuses_an_unavailable_sandbox(self):
        with mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability(
                "unavailable", False, "fail-closed"),
        ), self.assertRaises(AdapterError) as raised:
            self.adapter.prepare_run(self.context())
        self.assertEqual(raised.exception.code, "run.sandbox_unavailable")

class LocalBubblewrapQualificationTest(_PrepareRunFixture):
    """The real Hermes adapter on a Linux bubblewrap host: each launch is
    qualified as its own non-root user before any payload argv exists.
    Only process boundaries are mocked (``passing_drill``), so neither root
    nor an installed bubblewrap is needed."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability("bubblewrap", True, "fail-closed")))
        self.marker, self.record = self.root / "payload-uid", self.run_dir / "placement-drill.json"
        engine = self.root / "hermes"
        engine.write_text(f"#!{sys.executable} -I\nimport os, pathlib\n"
                          f"pathlib.Path({str(self.marker)!r}).write_text(str(os.getuid()))\n")
        engine.chmod(0o755)
        (self.run_dir / "prompt").write_text("fixture prompt")
        self.adapter = HermesAdapter(executable=engine)
        self.payloads, build = [], linux_sandbox.contained_argv
        # The payload's argv is built only after qualification; record when.
        self.enterContext(mock.patch.object(
            linux_sandbox, "contained_argv", side_effect=lambda argv, **roots: (
                self.payloads.append(argv), build(argv, **roots))[1]))

    def refused(self, probe, **settings):
        with self.assertRaises(AdapterError) as caught:
            self.adapter.prepare_run(self.context())
        self.assertEqual(caught.exception.code, "write.linux_placement_drill_failed")
        self.assertTrue(caught.exception.detail.startswith(f"placement_drill_failed:{probe}:"),
                        caught.exception.detail)
        self.assertEqual(self.payloads, [])
        self.assertFalse(self.record.exists())
        return caught.exception.detail

    def test_an_ordinary_launch_qualifies_as_its_own_user_then_starts(self):
        self.record.write_text(json.dumps({"run_id": "earlier", "results": {}}))
        commands = []
        with passing_drill(self.root, self.worktree, commands=commands):
            prepared = self.adapter.prepare_run(self.context())
        self.assertEqual([kind for kind, _ in commands], ["cell", "egress"])
        self.assertEqual(len(self.payloads), 1)
        kept = json.loads(self.record.read_text())
        self.assertEqual(kept["results"], dict(linux_sandbox.QUALIFICATION_PROBES))
        request = {"run_id": "run", "run_dir": str(self.run_dir),
                   "worktree_path": str(self.worktree), "base_commit": HEAD,
                   "argv": self.payloads[0]}
        self.assertEqual({key: kept[key] for key in ("schema", "run_id", "request_digest",
                                                     "head", "run_uid")}, {
            "schema": linux_sandbox.QUALIFICATION_SCHEMA, "run_id": "run",
            "request_digest": remote.request_digest(request), "head": HEAD,
            "run_uid": LAUNCHER_UID})
        # macOS /tmp is a link to /private/tmp; the launcher binds resolved paths.
        self.assertIn((str(self.record.resolve()),) * 2, _pairs(prepared.argv, "--ro-bind-try"))
        for _, command in commands:
            # The launcher's own uid: no identity drop, like the payload's.
            self.assertEqual(command[0], linux_sandbox.BWRAP)
            self.assertNotIn(linux_sandbox.SETPRIV, command)
            self.assertEqual(command[command.index("--tmpfs") + 1], "/tmp")
            self.assertEqual(_pairs(command, "--bind-try"), _pairs(prepared.argv, "--bind-try"))
        self.assertFalse(self.marker.exists())
        # With bubblewrap swapped for a pass-through, the payload starts as
        # the process that launched it.
        bwrap = self.root / "bwrap"
        bwrap.write_text(f"#!{sys.executable} -I\nimport os, sys\n"
                         "rest = sys.argv[sys.argv.index('--') + 1:]\nos.execv(rest[0], rest)\n")
        bwrap.chmod(0o755)
        result = subprocess.run([str(bwrap), *prepared.argv[1:]], env=dict(prepared.environment),
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text(), str(os.getuid()))

    def test_every_unproven_probe_refuses_by_name_before_the_payload(self):
        for probe, _ in linux_sandbox.QUALIFICATION_PROBES:
            for case in ("failed", "missing", "malformed", "timed out"):
                kernel, patches = _unproven(probe, case)
                with self.subTest(probe=probe, case=case), contextlib.ExitStack() as stack:
                    stack.enter_context(passing_drill(self.root, self.worktree, **kernel))
                    for patch in patches:
                        stack.enter_context(patch)
                    detail = self.refused(probe)
                    if case == "timed out":
                        self.assertIn("timed out", detail)
        self.assertFalse(self.marker.exists())

    def test_a_root_or_unknown_launcher_refuses_as_identity_before_any_probe(self):
        for settings in ({"uid": 0}, {"passwd": KeyError("uid")}):
            commands = []
            with self.subTest(**settings), passing_drill(
                    self.root, self.worktree, commands=commands, **settings):
                self.refused("identity")
            self.assertEqual(commands, [])


def _unproven(probe, case):
    """How one probe goes unproven: at its process boundary (the drill
    kernel), at the replay check's adoption seam, or as the result its
    drill stage returns. ``(drill kernel settings, patches)``."""
    stage = {"egress": "local_egress_drill", "replay": "_replay_result"}.get(
        probe, "local_placement_drill")
    if case == "failed" and probe == "replay":
        return {}, [mock.patch.object(remote, "replayed_outcome", return_value=None)]
    if case == "failed":
        return ({"refuses": ()} if probe == "egress" else {"fail": probe}), []
    if case == "timed out" and probe == "replay":
        return {}, [mock.patch.object(linux_sandbox, stage, side_effect=TimeoutError("replay"))]
    if case == "timed out":
        return ({"timeout": ("egress",)} if probe == "egress" else {"stall": probe}), []
    held = {"egress": {"egress": "refused"}, "replay": {"replay": "refused"}}.get(probe, {
        name: state for name, state in linux_sandbox.DRILL_PROBES if name != "egress"})
    result = {name: state for name, state in held.items() if name != probe}
    if case == "malformed":
        result[probe] = [held[probe]]
    return {}, [mock.patch.object(linux_sandbox, stage, return_value=result)]


class EngineAdapterProtocolTest(unittest.TestCase):
    """arch-fix T2: prompt_note is a declared, optional protocol member —
    not a getattr convention adapters silently opt into."""

    def test_prompt_note_is_declared_with_an_empty_default(self):
        from agentos.runner.adapter import EngineAdapter

        self.assertEqual(EngineAdapter.prompt_note, "")

    def test_every_builtin_adapter_owns_native_prepare_run(self):
        for adapter_type in (
            CodexAdapter, ClaudeAdapter, GrokAdapter, KimiAdapter,
            OpenCodeAdapter, MuseAdapter, HermesAdapter,
        ):
            with self.subTest(adapter=adapter_type.__name__):
                self.assertIn("prepare_run", adapter_type.__dict__)

    def test_real_adapters_leave_prompt_note_at_the_protocol_default(self):
        codex = CodexAdapter(executable=Path("/tmp/fake/codex"))
        claude = ClaudeAdapter(executable=Path("/tmp/fake/claude"))
        self.assertEqual(getattr(codex, "prompt_note", ""), "")
        self.assertEqual(getattr(claude, "prompt_note", ""), "")


class KimiAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = KimiAdapter(executable=Path("/tmp/fake/kimi"))

    def test_effective_model_override_and_default(self):
        self.assertEqual(self.adapter.effective_model(None), "kimi-code/k3")
        self.assertEqual(
            self.adapter.effective_model("kimi-code/kimi-for-coding"),
            "kimi-code/kimi-for-coding")

    def test_parse_stream_input_and_output_tokens_when_exposed(self):
        # inline fixture: Kimi Code 0.27.0's result event usage shape
        stream = json.dumps({
            "type": "result", "session_id": "sess-split",
            "usage": {"input_tokens": 120, "output_tokens": 34, "total_tokens": 154},
        })
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.tokens, 154)
        self.assertEqual(summary.input_tokens, 120)
        self.assertEqual(summary.output_tokens, 34)
        self.assertIsNone(getattr(summary, "usage_unparsed", None))

    def test_parse_stream_documented_aggregate_total_when_split_absent(self):
        stream = json.dumps({
            "type": "result", "usage": {"prompt_tokens": 9, "completion_tokens": 3},
        })
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.tokens, 12)
        self.assertIsNone(summary.input_tokens)
        self.assertIsNone(summary.output_tokens)

    def test_parse_stream_valid_zero_tokens_stay_valid(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "result", "usage": {"total_tokens": 0}}))
        self.assertEqual(summary.tokens, 0)
        self.assertIsNone(getattr(summary, "usage_unparsed", None))

    def test_parse_stream_usage_absent_reason(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "result", "session_id": "sess-none"}))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, KIMI_USAGE_ABSENT)

    def test_parse_stream_usage_unparseable_reason(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "result", "usage": {"note": "no numeric fields"}}))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, KIMI_USAGE_UNPARSEABLE)


class GrokAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = GrokAdapter(executable=Path("/tmp/fake/grok"))

    def test_effective_model_override_and_default(self):
        self.assertEqual(self.adapter.effective_model(None), GROK_DEFAULT_MODEL)
        self.assertEqual(self.adapter.effective_model("grok-4.5"), "grok-4.5")

    def test_parse_stream_input_and_output_tokens_when_exposed(self):
        # inline fixture: grok 0.2.103's terminal "end" event usage shape
        stream = json.dumps({
            "type": "end", "sessionId": "sess-grok",
            "usage": {"input_tokens": 6876, "output_tokens": 29, "total_tokens": 16761},
        })
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.tokens, 16761)
        self.assertEqual(summary.input_tokens, 6876)
        self.assertEqual(summary.output_tokens, 29)
        self.assertIsNone(getattr(summary, "usage_unparsed", None))

    def test_parse_stream_usage_absent_reason(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "text", "data": "no terminal event ever arrives"}))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, GROK_USAGE_ABSENT)

    def test_parse_stream_usage_unparseable_reason(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "end", "usage": {"total_tokens": "bad"}}))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, GROK_USAGE_UNPARSEABLE)


class MuseAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = MuseAdapter(executable=Path("/tmp/fake/muse"))

    def test_argv_shape_flags_exact(self):
        prompt = Path("/run/prompt")
        argv = self.adapter.build_argv(
            worktree=Path("/wt/r1"),
            model="muse-spark-1.2",
            prompt_path=prompt,
        )
        self.assertTrue(argv[0].endswith("/fake/muse"))
        self.assertEqual(argv[1:], [
            "exec",
            "--json",
            "--no-session-log",
            "--disable-approval",
            "--disable-sandbox",
            "--model", "muse-spark-1.2",
            "--prompt-file", prompt.as_posix(),
        ])

    def test_default_model_launches_contributor_and_override_passes_through(self):
        self.assertEqual(MUSE_DEFAULT_MODEL, "muse-wonder-contributor")
        argv = self.adapter.build_argv(
            worktree=Path("/wt"), prompt_path=Path("/run/prompt"),
        )
        model = argv[argv.index("--model") + 1]
        self.assertEqual(model, "muse-wonder-contributor")
        overridden = MuseAdapter(
            executable=Path("/tmp/fake/muse"), model="muse-spark-1.2-custom",
        )
        oargv = overridden.build_argv(
            worktree=Path("/wt"), prompt_path=Path("/run/prompt"),
        )
        self.assertEqual(oargv[oargv.index("--model") + 1], "muse-spark-1.2-custom")

    def test_spark_fallback_is_an_explicit_override_never_the_default(self):
        self.assertEqual(MUSE_FALLBACK_MODEL, "muse-spark-1.3-contributor")
        self.assertNotEqual(MUSE_FALLBACK_MODEL, MUSE_DEFAULT_MODEL)
        fallback = MuseAdapter(
            executable=Path("/tmp/fake/muse"), model=MUSE_FALLBACK_MODEL)
        argv = fallback.build_argv(
            worktree=Path("/wt"), prompt_path=Path("/run/prompt"))
        self.assertEqual(argv[argv.index("--model") + 1], MUSE_FALLBACK_MODEL)
        self.assertEqual(
            self.adapter.effective_model(MUSE_FALLBACK_MODEL), MUSE_FALLBACK_MODEL)

    def test_effective_model_override_and_default(self):
        self.assertEqual(self.adapter.effective_model(None), MUSE_DEFAULT_MODEL)
        self.assertEqual(
            self.adapter.effective_model("muse-spark-1.2-custom"),
            "muse-spark-1.2-custom")

    def test_parse_stream_input_and_output_tokens_when_exposed(self):
        stream = json.dumps({
            "payload_type": "run.terminal.completed",
            "stream": {"kind": "session", "id": "sess-usage"},
            "payload": {
                "kind": "run_terminal", "terminal": "completed",
                "text": "done", "reason": None,
                "usage": {"input_tokens": 40, "output_tokens": 12, "total_tokens": 52},
            },
        })
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.tokens, 52)
        self.assertEqual(summary.input_tokens, 40)
        self.assertEqual(summary.output_tokens, 12)
        self.assertIsNone(getattr(summary, "usage_unparsed", None))

    def test_parse_stream_usage_absent_reason(self):
        summary = self.adapter.parse_stream(json.dumps({
            "payload_type": "run.terminal.completed",
            "stream": {"kind": "session", "id": "sess-none"},
            "payload": {"kind": "run_terminal", "terminal": "completed", "text": "ok"},
        }))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, MUSE_USAGE_ABSENT)

    def test_parse_stream_usage_unparseable_reason(self):
        summary = self.adapter.parse_stream(json.dumps({
            "payload_type": "run.terminal.completed",
            "stream": {"kind": "session", "id": "sess-bad"},
            "payload": {
                "kind": "run_terminal", "terminal": "completed", "text": "ok",
                "usage": {"note": "no numeric fields"},
            },
        }))
        self.assertIsNone(summary.tokens)
        self.assertEqual(summary.usage_unparsed, MUSE_USAGE_UNPARSEABLE)

    def test_parse_stream_final_message_from_run_terminal_completed(self):
        lines = [
            "muse: workspace root: /tmp (cwd default)",
            json.dumps({
                "payload_type": "runtime.command.accepted",
                "stream": {"kind": "session", "id": "sess-abc"},
                "payload": {"kind": "command_accepted"},
            }),
            json.dumps({
                "payload_type": "run.output.delta",
                "stream": {"kind": "session", "id": "sess-abc"},
                "payload": {"kind": "run_output_delta", "text": "partial"},
            }),
            json.dumps({
                "payload_type": "run.terminal.completed",
                "stream": {"kind": "session", "id": "sess-abc"},
                "payload": {
                    "kind": "run_terminal",
                    "terminal": "completed",
                    "text": "echo: hello world\n",
                    "reason": None,
                },
            }),
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.session_id, "sess-abc")
        self.assertEqual(summary.final_message, "echo: hello world")
        self.assertEqual(summary.errors, [])
        self.assertIsNone(summary.tokens)

    def test_parse_stream_error_from_task_lifecycle_failed(self):
        lines = [
            json.dumps({
                "payload_type": "task.lifecycle.failed",
                "stream": {"kind": "session", "id": "sess-err"},
                "payload": {
                    "kind": "task_lifecycle",
                    "event": {
                        "kind": "failed",
                        "task_id": "t-1",
                        "reason": "invalid run configuration: provider does not support base instructions",
                    },
                },
            }),
            json.dumps({
                "payload_type": "run.terminal.failed",
                "stream": {"kind": "session", "id": "sess-err"},
                "payload": {
                    "kind": "run_terminal",
                    "terminal": "failed",
                    "text": "",
                    "reason": "run aborted after task failure",
                },
            }),
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.session_id, "sess-err")
        self.assertIn(
            "invalid run configuration: provider does not support base instructions",
            summary.errors,
        )
        self.assertIn("run aborted after task failure", summary.errors)

    def test_environment_for_run_sets_xdg_config_home(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            adapter = MuseAdapter(
                executable=Path("/tmp/fake/muse"), state_root_path=root,
            )
            env = adapter.environment_for_run(run_dir=root / "run", network=False)
            expected = (root / "muse-home").as_posix()
            self.assertEqual(env["XDG_CONFIG_HOME"], expected)
            self.assertIn("PATH", env)
            self.assertIn("HOME", env)
            self.assertIn("USER", env)
            settings = root / "muse-home" / "muse" / "settings.json"
            self.assertTrue(settings.is_file())
            body = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(body["model"], "muse-wonder-contributor")
            self.assertEqual(body["provider"], "meta")
            self.assertEqual(body["schema_version"], 1)

    def test_stream_rendering(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stdout"
            path.write_text("\n".join(json.dumps(item) for item in [
                {
                    "payload_type": "runtime.command.accepted",
                    "stream": {"kind": "session", "id": "sess-abc"},
                    "payload": {"kind": "command_accepted"},
                },
                {
                    "payload_type": "run.reasoning.delta",
                    "stream": {"kind": "session", "id": "sess-abc"},
                    "payload": {"text": "thinking about approach"},
                },
                {
                    "payload_type": "tool.call.started",
                    "stream": {"kind": "session", "id": "sess-abc"},
                    "payload": {"name": "Bash", "input": {"command": "ls"}},
                },
                {
                    "payload_type": "task.lifecycle.failed",
                    "stream": {"kind": "session", "id": "sess-abc"},
                    "payload": {"event": {"kind": "failed", "reason": "boom"}},
                },
                {
                    "payload_type": "run.terminal.completed",
                    "stream": {"kind": "session", "id": "sess-abc"},
                    "payload": {"terminal": "completed", "text": "done thing"},
                },
            ]))
            rendered = tail_events(path, engine="muse")
            self.assertEqual(rendered, [
                "· session started",
                "… thinking about approach",
                "$ ls",
                "✗ boom",
                "» done thing",
            ])

    def test_unknown_engine_falls_through_to_claude_renderer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stdout"
            path.write_text(json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "hi"}]},
            }))
            self.assertEqual(tail_events(path, engine="some-future-engine"), ["» hi"])




class CacheReadRecordingTest(unittest.TestCase):
    """Cache reads are recorded per adapter without touching totals."""

    def test_claude_records_cache_read_separately(self):
        from agentos.runner.claude import ClaudeAdapter
        events = [
            {"type": "result", "result": "done", "usage": {
                "input_tokens": 10, "output_tokens": 5,
                "cache_read_input_tokens": 700,
                "cache_creation_input_tokens": 40}},
        ]
        stream = "\n".join(json.dumps(event) for event in events)
        summary = ClaudeAdapter().parse_stream(stream)
        self.assertEqual(summary.cached_input_tokens, 700)
        self.assertEqual(summary.cache_creation_input_tokens, 40)
        self.assertEqual(summary.tokens, 10 + 5 + 700 + 40)

    def test_shared_helper_reads_provider_variants_and_stays_none(self):
        from agentos.runner.usage import cache_read_tokens
        self.assertEqual(cache_read_tokens({"cached_tokens": 9}), 9)
        self.assertEqual(cache_read_tokens(
            {"prompt_tokens_details": {"cached_tokens": 4}}), 4)
        self.assertEqual(cache_read_tokens(
            {"cache_read_input_tokens": 12}), 12)
        self.assertIsNone(cache_read_tokens({"input_tokens": 3}))
        self.assertIsNone(cache_read_tokens({"cached_tokens": True}))


if __name__ == "__main__":
    unittest.main()
