import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.oracle.transport import GrokOracleTransport
from agentos.runner.adapter import AdapterError, RunContext
from agentos.routing_ledger import GROK_DEFAULT_MODEL as LEDGER_GROK_DEFAULT_MODEL
from agentos.runner.grok import GROK_DEFAULT_MODEL, GrokAdapter
from agentos.streamview import tail_events


class GrokAdapterTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.executable = root / "grok"
        self.executable.write_text("#!/bin/sh\nexit 0\n")
        self.executable.chmod(0o700)
        self.adapter = GrokAdapter(executable=self.executable)

    def test_argv_shape(self):
        argv = self.adapter.build_argv(
            worktree=Path("/wt/r1"), prompt_path=Path("/runs/r1/prompt"),
        )
        self.assertEqual(argv[0], str(self.executable))
        self.assertIn("streaming-json", argv)
        self.assertIn("auto", argv)
        self.assertIn("--prompt-file", argv)
        self.assertIn("/runs/r1/prompt", argv)
        self.assertNotIn("-p", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], "/wt/r1")
        self.assertEqual(argv[argv.index("--allow") + 1], "Bash")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "500")
        self.assertIn("--disable-web-search", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "grok-4.7")
        self.assertEqual(GROK_DEFAULT_MODEL, "grok-4.7")
        self.assertEqual(GROK_DEFAULT_MODEL, LEDGER_GROK_DEFAULT_MODEL)

    def test_explicit_grok_4_5_override_remains_selectable(self):
        argv = self.adapter.build_argv(
            worktree=Path("/wt/r1"), model="grok-4.5",
            prompt_path=Path("/runs/r1/prompt"),
        )
        self.assertEqual(argv[argv.index("--model") + 1], "grok-4.5")

    def test_oracle_uses_the_shared_grok_4_7_default(self):
        observed = {}

        def fake_run(argv, **_kwargs):
            observed["argv"] = argv
            return '\n'.join((
                '{"type":"text","data":"ok"}',
                '{"type":"end","sessionId":"session-46",'
                '"usage":{"total_tokens":1}}',
            )), 0, ""

        transport = GrokOracleTransport(executable=Path("/tmp/fake/grok"))
        with tempfile.TemporaryDirectory() as raw:
            with patch(
                "agentos.oracle.transport._run_streaming", side_effect=fake_run,
            ):
                turn = transport.run_turn(prompt="test", workdir=Path(raw))
        argv = observed["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "grok-4.7")
        self.assertEqual(turn.thread_id, "session-46")

    def test_network_enabled_keeps_web(self):
        argv = self.adapter.build_argv(worktree=Path("/wt"), network=True,
                                       prompt_path=Path("/p"))
        self.assertNotIn("--disable-web-search", argv)

    def test_constructor_model_and_per_run_override(self):
        adapter = GrokAdapter(executable=self.executable, model="owner-model")
        for requested, expected in ((None, "owner-model"), ("run-model", "run-model")):
            with self.subTest(requested=requested):
                argv = adapter.build_argv(worktree=Path("/wt"), model=requested,
                                          prompt_path=Path("/prompt"))
                self.assertEqual(argv[argv.index("--model") + 1], expected)
                self.assertEqual(adapter.effective_model(requested), expected)

    def test_prepare_preserves_prompt_and_write_containment(self):
        context = RunContext(worktree=Path("/wt"), run_dir=self.executable.parent,
                             prompt_path=Path("/prompt"), model="selected-model")
        with patch("agentos.runner.grok.apply_write_sandbox",
                   side_effect=lambda argv, **kwargs: ["sandbox-wrapper", *argv]) as wrap:
            prepared = self.adapter.prepare_run(context)
        self.assertEqual(prepared.argv[0], "sandbox-wrapper")
        self.assertEqual(wrap.call_args.kwargs, {"adapter": self.adapter, "context": context})
        self.assertTrue(self.adapter.needs_write_sandbox)
        self.assertEqual(prepared.stdin_mode, "devnull")
        self.assertEqual(prepared.argv[-2:], ("--prompt-file", "/prompt"))
        self.assertIn("--disable-web-search", prepared.argv)
        self.assertEqual(prepared.environment["AGENTOS_STATE_ROOT"],
                         str(context.run_dir / "state-root"))

    def test_prepare_fails_when_write_sandbox_is_unavailable(self):
        from agentos.runner.sandbox import HostWriteSandboxCapability
        context = RunContext(worktree=Path("/wt"), run_dir=self.executable.parent,
                             prompt_path=Path("/prompt"))
        with patch("agentos.runner.sandbox.host_write_sandbox_capability",
                   return_value=HostWriteSandboxCapability("unavailable", False, "fail-closed")):
            with self.assertRaisesRegex(AdapterError, "run.sandbox_unavailable"):
                self.adapter.prepare_run(context)

    def test_parse_stream_real_format(self):
        # exact shapes observed live from grok 0.2.103
        lines = [
            json.dumps({"type": "thought", "data": "The"}),
            json.dumps({"type": "thought", "data": " user"}),
            json.dumps({"type": "text", "data": "o"}),
            json.dumps({"type": "text", "data": "k"}),
            json.dumps({"type": "end", "stopReason": "EndTurn",
                        "sessionId": "019f72ad-b0bb", "usage": {
                            "input_tokens": 6876, "output_tokens": 29,
                            "total_tokens": 16761},
                        "total_cost_usd": 0.042,
                        "modelUsage": {"grok-4.5": {"costUSD": 0.042}}}),
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.final_message, "ok")
        self.assertEqual(summary.session_id, "019f72ad-b0bb")
        self.assertEqual(summary.tokens, 16761)
        self.assertEqual(summary.input_tokens, 6876)
        self.assertEqual(summary.output_tokens, 29)
        self.assertEqual(summary.cost_usd, 0.042)
        self.assertEqual(summary.event_count, 5)
        self.assertEqual(summary.errors, [])

    def test_model_usage_cost_fallback_sums_models(self):
        summary = self.adapter.parse_stream(json.dumps({
            "type": "end", "usage": {"total_tokens": 120},
            "modelUsage": {
                "grok-4.5": {"costUSD": 0.02},
                "grok-mini": {"costUSD": 0.003},
                "malformed": {"costUSD": "unknown"},
            },
        }))
        self.assertEqual(summary.tokens, 120)
        self.assertAlmostEqual(summary.cost_usd, 0.023)

    def test_malformed_terminal_fields_do_not_erase_valid_usage(self):
        lines = [
            json.dumps({"type": "end", "usage": {"total_tokens": 77},
                        "total_cost_usd": 0.01}),
            json.dumps({"type": "end", "usage": {"total_tokens": "bad"},
                        "total_cost_usd": "bad",
                        "modelUsage": {"grok-4.5": {"costUSD": 9.0}}}),
            json.dumps({"type": "end", "usage": "unavailable",
                        "modelUsage": None}),
            "{bad json",
        ]
        summary = self.adapter.parse_stream("\n".join(lines))
        self.assertEqual(summary.tokens, 77)
        self.assertEqual(summary.cost_usd, 0.01)
        self.assertEqual(summary.event_count, 3)

    def test_parse_error_event(self):
        summary = self.adapter.parse_stream(
            json.dumps({"type": "error", "message": "unknown model id"})
        )
        self.assertIn("unknown model id", summary.errors)

    def test_terminal_failure_never_loses_text_or_usage(self):
        for reason in ("Cancelled", "Error", "MaxTurns", "unknown", None, ""):
            with self.subTest(reason=reason):
                summary = self.adapter.parse_stream('\n'.join(map(json.dumps, (
                    {"type": "text", "data": "partial work"},
                    {"type": "end", "stopReason": reason, "sessionId": "failed-session",
                     "usage": {"total_tokens": 30, "cache_read_input_tokens": 10}},
                ))))
                self.assertTrue(summary.errors)
                self.assertEqual(summary.final_message, "partial work")
                self.assertEqual(summary.session_id, "failed-session")
                self.assertEqual((summary.tokens, summary.cached_input_tokens), (30, 10))

    def test_missing_terminal_is_failure_even_with_output(self):
        for stream in ("", 'banner\n{bad json', '{"type":"text","data":"done"}',
                       '{"type":"text","data":"done"}\n{"type":"end"'):
            with self.subTest(stream=stream):
                self.assertIn("grok.incomplete: missing terminal end event",
                              self.adapter.parse_stream(stream).errors)

    def test_successful_end_does_not_clear_previous_failures(self):
        for failure in ({"type": "error", "message": "request failed"},
                        {"type": "end", "stopReason": "Cancelled"}):
            with self.subTest(failure=failure):
                stream = '\n'.join(map(json.dumps, (
                    failure, {"type": "end", "stopReason": "EndTurn"})))
                self.assertTrue(self.adapter.parse_stream(stream).errors)

    def test_content_after_terminal_needs_another_end(self):
        stream = '{"type":"end","stopReason":"EndTurn"}\n{"type":"text","data":"more"}'
        self.assertTrue(self.adapter.parse_stream(stream).errors)

    def test_streamview_coalesces_tokens(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            for chunk in ("Reading", " the", " repo"):
                f.write(json.dumps({"type": "thought", "data": chunk}) + "\n")
            f.write(json.dumps({"type": "text", "data": "done"}) + "\n")
            path = Path(f.name)
        lines = tail_events(path, engine="grok", limit=10)
        path.unlink()
        self.assertIn("… Reading the repo", lines)
        self.assertIn("» done", lines)


class GrokExecutableTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))

    def executable(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
        return path

    def test_installed_candidate_order_excludes_rollback(self):
        from agentos.runner.grok import _CANDIDATES
        self.assertEqual(_CANDIDATES, (Path("~/.grok/bin/grok"),
                                      Path("~/.local/bin/grok"), Path("/opt/homebrew/bin/grok")))
        self.executable(".grok/downloads/grok-macos-aarch64")
        installed = [self.executable(".grok/bin/grok"), self.executable(".local/bin/grok")]
        # Keep the system candidate disposable, retaining its position.
        brew = self.executable("homebrew/bin/grok")
        with patch("agentos.runner.grok._CANDIDATES", (*_CANDIDATES[:2], brew)):
            for expected in (*installed, brew):
                self.assertEqual(GrokAdapter().resolve_executable(), expected)
                expected.unlink()
            with self.assertRaisesRegex(AdapterError, "executable.missing"):
                GrokAdapter().resolve_executable()

    def test_explicit_precedence_and_empty_owner_override(self):
        installed = self.executable(".grok/bin/grok")
        rollback = self.executable(".grok/downloads/grok-macos-aarch64")
        adapter_pin = self.executable("adapter/grok")
        for owner, explicit, expected in ((str(rollback), adapter_pin, adapter_pin),
                                          (str(rollback), None, rollback),
                                          ("", None, installed)):
            with self.subTest(owner=owner, explicit=explicit), patch.dict(
                    os.environ, {"AGENTOS_GROK_BIN": owner}):
                self.assertEqual(GrokAdapter(executable=explicit).resolve_executable(), expected)

    def test_invalid_pins_fail_without_fallback(self):
        installed = self.executable(".grok/bin/grok")
        nonexecutable = self.executable("nonexecutable")
        nonexecutable.chmod(0o600)
        for pin in (self.home / "missing", self.home, nonexecutable):
            for source in ("adapter", "environment"):
                with self.subTest(pin=pin, source=source), patch.dict(os.environ, {
                    "AGENTOS_GROK_BIN": str(installed if source == "adapter" else pin)
                }):
                    adapter = GrokAdapter(executable=pin if source == "adapter" else None)
                    with self.assertRaisesRegex(AdapterError, "executable\\.(missing|not_executable)") as raised:
                        adapter.resolve_executable()
                    self.assertIn(str(pin), str(raised.exception))

    def test_adapter_pin_ignores_invalid_environment_pin(self):
        explicit = self.executable("explicit")
        with patch.dict(os.environ, {"AGENTOS_GROK_BIN": "/missing/owner-pin"}):
            self.assertEqual(GrokAdapter(executable=explicit).resolve_executable(), explicit)

    def test_fly_worker_uses_the_pinned_binary_not_the_volume_copy(self):
        from agentos import engine_health
        from agentos.runner import adapter as adapter_mod
        volume_copy = self.executable(".grok/bin/grok")
        image_bin = self.home / "bin"
        image_bin.mkdir()
        pinned = self.executable("bin/grok")
        record = self.home / "agentos-engine-versions.txt"
        with patch.object(adapter_mod, "WORKER_BIN", image_bin), \
                patch.object(adapter_mod, "WORKER_PIN_RECORD", record):
            # Not a worker (no AGENTOS_GROK_BIN): the HOME copy, as before.
            self.assertEqual(GrokAdapter().resolve_executable(), volume_copy)
            record.write_text("engine-version grok: grok 1.0.46\n")
            self.assertEqual(GrokAdapter().resolve_executable(), pinned)
            self.assertEqual(engine_health._probe_command("grok")[0], pinned.as_posix())
            # An explicit owner pin still wins on a worker.
            with patch.dict(os.environ, {"AGENTOS_GROK_BIN": str(volume_copy)}):
                self.assertEqual(GrokAdapter().resolve_executable(), volume_copy)
            pinned.unlink()
            with self.assertRaisesRegex(AdapterError, "executable.missing"):
                GrokAdapter().resolve_executable()


if __name__ == "__main__":
    unittest.main()
