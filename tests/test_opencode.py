import json
import tempfile
import time
import unittest

from pathlib import Path
from unittest.mock import patch

from agentos.oracle.transport import OpenCodeOracleTransport, OracleError
from agentos.runner.adapter import AdapterError
from agentos.runner.opencode import (
    OPENCODE_DEFAULT_MODEL, OpenCodeAdapter, opencode_config, opencode_environment,
)
from agentos.runner import sandbox
from agentos.runner.process import ProcessHandle, RunPaths, launch
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService
from agentos.streamview import tail_events
from tests.factories import NativeGraphCase


class OpenCodeAdapterTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.adapter = OpenCodeAdapter(executable=Path("/usr/bin/true"))

    def test_argv_is_pure_json_stdin_run_in_worktree(self):
        argv = self.adapter.build_argv(
            worktree=Path("/repo/worktree"), model="anthropic/claude-x",
            network=False, prompt_path=Path("/run/prompt"),
        )
        self.assertEqual(argv[:4], [Path("/usr/bin/true").resolve().as_posix(),
                                    "--pure", "run", "--format"])
        self.assertIn("json", argv)
        self.assertIn("--auto", argv)
        self.assertEqual(argv[argv.index("--dir") + 1], "/repo/worktree")
        self.assertEqual(argv[argv.index("--model") + 1], "anthropic/claude-x")
        self.assertNotIn("/run/prompt", argv)

    def test_unrouted_argv_emits_the_default_model_pin(self):
        argv = self.adapter.build_argv(worktree=Path("/repo/worktree"))
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)

    def test_missing_executable_raises_before_spawn(self):
        adapter = OpenCodeAdapter(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with self.assertRaises(AdapterError) as caught:
            adapter.resolve_executable()
        self.assertEqual(caught.exception.code, "executable.missing")

    def test_fly_worker_uses_the_pinned_binary_not_the_volume_copy(self):
        from agentos.runner import adapter as adapter_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home, image_bin = root / "home", root / "bin"
            (home / ".opencode" / "bin").mkdir(parents=True)
            image_bin.mkdir()
            for path in (home / ".opencode" / "bin" / "opencode", image_bin / "opencode"):
                path.write_text("#!/bin/sh\n")
            record = root / "agentos-engine-versions.txt"
            with patch.dict("os.environ", {"HOME": str(home)}), \
                    patch.object(adapter_mod, "WORKER_BIN", image_bin), \
                    patch.object(adapter_mod, "WORKER_PIN_RECORD", record):
                # Not a worker: the HOME copy comes first, as before.
                self.assertEqual(OpenCodeAdapter().resolve_executable(),
                                 home / ".opencode" / "bin" / "opencode")
                record.write_text("engine-version opencode: 1.18.3\n")
                self.assertEqual(OpenCodeAdapter().resolve_executable(), image_bin / "opencode")
                (image_bin / "opencode").unlink()
                with self.assertRaises(AdapterError) as caught:
                    OpenCodeAdapter().resolve_executable()
                self.assertEqual(caught.exception.code, "executable.missing")

    def test_config_execution_permissions_follow_network(self):
        off = opencode_config(network=False)
        self.assertFalse(off["autoupdate"])
        self.assertFalse(off["snapshot"])
        self.assertEqual(off["share"], "disabled")
        self.assertEqual(off["plugin"], [])
        self.assertEqual(off["permission"]["edit"], "allow")
        self.assertEqual(off["permission"]["bash"], "allow")
        self.assertEqual(off["permission"]["task"], "deny")
        self.assertEqual(off["permission"]["external_directory"], "deny")
        self.assertEqual(off["permission"]["webfetch"], "deny")
        self.assertEqual(opencode_config(network=True)["permission"]["websearch"], "allow")

    def test_per_run_environment_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.adapter.environment_for_run(run_dir=Path(tmp), network=True)
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(env["OPENCODE_CONFIG_DIR"], f"{tmp}/opencode-config")
            self.assertEqual(config["permission"]["webfetch"], "allow")
            self.assertEqual(env["OPENCODE_DISABLE_DEFAULT_PLUGINS"], "true")

    def test_inline_environment_config_has_no_mcp_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            for planning in (False, True):
                for network in (False, True):
                    with self.subTest(planning=planning, network=network):
                        env = opencode_environment(
                            run_dir=Path(tmp), network=network, planning=planning)
                        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                        self.assertEqual(config["mcp"], {})

    def test_per_run_setup_then_supervisor_launch_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            self.adapter.environment_for_run(run_dir=run_dir, network=False)
            self.assertTrue((run_dir / "opencode-config").is_dir())
            handle = launch(
                run_node_id="opencode", run_dir=run_dir,
                argv=["/bin/sh", "-c", "true"], cwd=root, prompt="",
                timeout_seconds=30, poll_interval_seconds=0.01,
                setup_artifacts=self.adapter.setup_artifacts,
            )
            deadline = time.monotonic() + 10
            while handle.outcome() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(handle.outcome()["status"], "succeeded")

    def test_service_propagates_adapter_setup_artifacts(self):
        root = self.root
        adapter = OpenCodeAdapter(executable=Path("/usr/bin/true"))
        adapter.needs_write_sandbox = False
        # prepare_run still wraps the launch, and Linux reports bubblewrap
        # only after a real probe, which the gate image cannot pass. The
        # launch is faked below, so a Seatbelt report with a stand-in
        # wrapper lets prepare_run build it on every host.
        fake_sandbox_exec = root / "fake-sandbox-exec"
        fake_sandbox_exec.write_text("", encoding="utf-8")
        self.enterContext(patch.object(
            sandbox, "host_write_sandbox_capability",
            return_value=sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")))
        self.enterContext(patch.object(sandbox, "SANDBOX_EXEC", str(fake_sandbox_exec)))
        service = self.make_service(engines={"opencode": adapter})
        mission = self.mission("mission-opencode", goal="test")
        self.advance(mission.id, ("APPROVED", "approve"))
        allocation = WorktreeAllocation(
            run_id="alloc", repository_root=root.as_posix(),
            base_commit="0" * 40, branch_name="agentos/test",
            worktree_path=root.as_posix(), created_at="now",
        )
        def fake_launch(**kwargs):
            self.assertEqual(kwargs["setup_artifacts"], ("opencode-config", "state-root"))
            self.assertTrue((kwargs["run_dir"] / "opencode-config").is_dir())
            self.assertTrue((kwargs["run_dir"] / "state-root").is_dir())
            return ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))
        with patch.object(service.executor, "launch", side_effect=fake_launch), \
             patch.object(service, "_set_state"):
            service._launch_engine(
                mission_id=mission.id, payload={"engine": "opencode"},
                allocation=allocation, prompt="hello",
            )

    def test_realistic_stream_aggregates_steps_and_ignores_malformed(self):
        stream = "\n".join([
            '{"type":"step_start","sessionID":"ses_1","part":{"type":"step-start"}}',
            "not json",
            '{"type":"reasoning","sessionID":"ses_1","part":{"type":"reasoning","text":"thinking"}}',
            '{"type":"text","sessionID":"ses_1","part":{"type":"text","text":"done"}}',
            '{"type":"step_finish","sessionID":"ses_1","part":{"type":"step-finish","cost":0.12,"tokens":{"input":10,"output":4,"reasoning":2,"cache":{"read":3,"write":1}}}}',
            '{bad',
            '{"type":"step_finish","sessionID":"ses_1","part":{"type":"step-finish","cost":0.03,"tokens":{"input":2,"output":1}}}',
        ])
        result = self.adapter.parse_stream(stream)
        self.assertEqual(result.session_id, "ses_1")
        self.assertEqual(result.final_message, "done")
        self.assertEqual(result.tokens, 23)
        self.assertAlmostEqual(result.cost_usd, 0.15)
        self.assertEqual(result.event_count, 5)

    def test_stream_errors_are_retained(self):
        result = self.adapter.parse_stream(
            '{"type":"error","error":{"name":"ProviderError","data":{"message":"denied"}}}\n'
            '{"type":"text","part":{"type":"text","text":"partial"}}'
        )
        self.assertEqual(result.errors, ["denied"])
        self.assertEqual(result.final_message, "partial")


class OpenCodeOracleTest(unittest.TestCase):
    schema = {
        "type": "object", "additionalProperties": False,
        "properties": {"kind": {"type": "string", "enum": ["message"]}},
        "required": ["kind"],
    }

    def test_resume_read_only_config_and_projection(self):
        calls = []
        def fake(argv, **kwargs):
            calls.append((argv, kwargs))
            return ('{"type":"text","sessionID":"ses_new","part":{"type":"text","text":"{\\"kind\\":\\"message\\"}"}}\n'
                    '{"type":"step_finish","sessionID":"ses_new","part":{"type":"step-finish","tokens":{"input":5,"output":2}}}', 0, "")
        transport = OpenCodeOracleTransport(executable=Path("/usr/bin/true"))
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming", side_effect=fake
        ):
            turn = transport.run_turn(prompt="continue", workdir=Path(tmp),
                                      thread_id="ses_old", schema=self.schema)
        argv, kwargs = calls[0]
        self.assertEqual(argv[argv.index("--agent") + 1], "plan")
        self.assertEqual(argv[argv.index("--session") + 1], "ses_old")
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)
        config = json.loads(kwargs["extra_env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["permission"]["edit"], "deny")
        self.assertEqual(config["permission"]["bash"], "deny")
        self.assertEqual(config["permission"]["task"], "deny")
        self.assertEqual(turn.thread_id, "ses_new")
        self.assertEqual(turn.tokens, 7)

    def test_invalid_schema_fails_once_without_corrective_retry(self):
        bad = '{"type":"text","sessionID":"ses_1","part":{"type":"text","text":"nope"}}'
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming",
            return_value=(bad, 0, ""),
        ) as run:
            with self.assertRaisesRegex(OracleError, "oracle.reply_schema_invalid"):
                OpenCodeOracleTransport(executable=Path("/usr/bin/true")).run_turn(
                    prompt="plan", workdir=Path(tmp), schema=self.schema,
                )
        self.assertEqual(run.call_count, 1)


class OpenCodeStreamViewTest(unittest.TestCase):
    def test_renders_reasoning_tool_text_usage_and_error(self):
        events = [
            {"type": "reasoning", "part": {"type": "reasoning", "text": "inspect"}},
            {"type": "tool", "part": {"type": "tool", "tool": "Bash", "state": {"input": {"command": "git status"}}}},
            {"type": "text", "part": {"type": "text", "text": "finished"}},
            {"type": "step_finish", "part": {"type": "step-finish", "tokens": {"input": 3, "output": 2}}},
            {"type": "error", "error": {"data": {"message": "failed"}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stream.jsonl"
            path.write_text("\n".join(json.dumps(item) for item in events))
            lines = tail_events(path, engine="opencode")
        self.assertTrue(any(line.startswith("… inspect") for line in lines))
        self.assertIn("$ git status", lines)
        self.assertIn("» finished", lines)
        self.assertIn("✓ step complete (5 tokens)", lines)
        self.assertIn("✗ failed", lines)


class ReviewerIndependenceTest(unittest.TestCase):
    def test_opencode_is_excluded_for_every_executor(self):
        opencode = OpenCodeOracleTransport(executable=Path("/tmp/opencode"))
        other = type("Transport", (), {
            "engine_id": "claude", "independent_review_eligible": True,
        })()
        service = MissionService.__new__(MissionService)
        service.transports = {"opencode": opencode, "claude": other}
        self.assertEqual(service._review_transports("codex"), [other])
        self.assertEqual(service._review_transports("opencode"), [other])
        # same-vendor last resort (recorded policy) still applies to
        # observable engines; opencode alone can never appear.
        self.assertEqual(service._review_transports("claude"), [other])


if __name__ == "__main__":
    unittest.main()
