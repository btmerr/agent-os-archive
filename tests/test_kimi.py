import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.doctor import _probe_kimi, diagnose
from agentos.mission import MissionError, check_engine_mix_request
from agentos.oracle.transport import KimiOracleTransport, OracleError
from agentos.runner.kimi import KimiAdapter
from agentos.runner.process import launch
from agentos.service import MissionService
from agentos.streamview import tail_events
from tests.factories import NativeGraphCase


class KimiAdapterTest(NativeGraphCase):
    fixtures = Path(__file__).parent / "fixtures"

    def setUp(self):
        super().setUp()
        self.adapter = KimiAdapter(executable=Path("/tmp/kimi"))

    def test_argv_default_and_explicit_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "prompt"
            prompt.write_text("do it")
            argv = self.adapter.build_argv(worktree=Path(tmp), prompt_path=prompt)
            self.assertEqual(argv[:3], [Path("/tmp/kimi").resolve().as_posix(), "-p", "do it"])
            self.assertNotIn("-y", argv)
            self.assertNotIn("--auto", argv)
            self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
            self.assertEqual(argv[argv.index("--add-dir") + 1], Path(tmp).resolve().as_posix())
            self.assertEqual(argv[argv.index("-m") + 1], "kimi-code/k3")
            argv = self.adapter.build_argv(worktree=Path(tmp), prompt_path=prompt,
                                           model="kimi-code/kimi-for-coding")
            self.assertEqual(argv[argv.index("-m") + 1], "kimi-code/kimi-for-coding")

    def test_sandbox_declaration(self):
        self.assertTrue(self.adapter.needs_write_sandbox)
        self.assertEqual([p.name for p in self.adapter.sandbox_extra_writable], [".kimi-code"])
        self.assertEqual(self.adapter.stdin_mode, "devnull")
        self.assertEqual(set(self.adapter.environment()), {"PATH", "HOME", "USER"})

    def test_fly_worker_uses_the_pinned_binary_not_the_volume_copy(self):
        from agentos import engine_health
        from agentos.runner import adapter as adapter_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home, image_bin = root / "home", root / "bin"
            (home / ".kimi-code" / "bin").mkdir(parents=True)
            image_bin.mkdir()
            for path in (home / ".kimi-code" / "bin" / "kimi", image_bin / "kimi"):
                path.write_text("#!/bin/sh\n")
            record = root / "agentos-engine-versions.txt"
            with patch.dict("os.environ", {"HOME": str(home)}), \
                    patch.object(adapter_mod, "WORKER_BIN", image_bin), \
                    patch.object(adapter_mod, "WORKER_PIN_RECORD", record):
                # Not a worker: the volume copy comes first, as before.
                self.assertEqual(KimiAdapter().resolve_executable(),
                                 home / ".kimi-code" / "bin" / "kimi")
                record.write_text("engine-version kimi: 0.27.0\n")
                self.assertEqual(KimiAdapter().resolve_executable(), image_bin / "kimi")
                self.assertEqual(engine_health._probe_command("kimi")[0],
                                 (image_bin / "kimi").as_posix())
                (image_bin / "kimi").unlink()
                with self.assertRaisesRegex(Exception, "executable.missing"):
                    KimiAdapter().resolve_executable()

    def test_realistic_and_malformed_stream(self):
        stream = "\n".join([
            '{"type":"system","session_id":"sess-1"}', "noise", "{bad",
            '{"type":"assistant","message":{"content":[{"type":"text","text":"done"}]}}',
            '{"type":"result","sessionId":"sess-1","usage":{"input_tokens":7,"output_tokens":3}}',
        ])
        result = self.adapter.parse_stream(stream)
        self.assertEqual(result.session_id, "sess-1")
        self.assertEqual(result.final_message, "done")
        self.assertEqual(result.tokens, 10)
        self.assertIsNone(result.cost_usd)
        self.assertEqual(result.event_count, 3)

    def test_current_role_content_stream(self):
        stream = "\n".join([
            '{"role":"assistant","content":"AGENTOS_CANARY_OK"}',
            '{"role":"meta","type":"session.resume_hint","session_id":"sess-current",'
            '"content":"To resume this session"}',
        ])
        result = self.adapter.parse_stream(stream)
        self.assertEqual(result.final_message, "AGENTOS_CANARY_OK")
        self.assertEqual(result.session_id, "sess-current")
        self.assertEqual(result.event_count, 2)

    def test_error_projection(self):
        result = self.adapter.parse_stream('{"type":"error","error":{"message":"denied"}}')
        self.assertEqual(result.errors, ["denied"])

    def test_recorded_stream_cases_and_run_event_rendering(self):
        manifest = json.loads((self.fixtures / "kimi_run_cases.json").read_text())
        self.assertEqual(manifest["recorded_with"], "Kimi Code 0.27.0")
        for case in manifest["cases"]:
            with self.subTest(case=case["name"]):
                path = self.fixtures / case["stream"]
                summary = self.adapter.parse_stream(path.read_text())
                expected = case["expected"]
                self.assertEqual(summary.session_id, expected["session_id"])
                self.assertEqual(summary.final_message, expected["final_message"])
                self.assertEqual(summary.event_count, expected["event_count"])
                self.assertEqual(summary.tokens, expected["tokens"])
                self.assertEqual(summary.cost_usd, expected["cost_usd"])
                self.assertEqual(summary.errors, expected["errors"])
        rendered = tail_events(self.fixtures / "kimi_stream_success.jsonl", engine="kimi")
        self.assertIn("· session started", rendered)
        self.assertIn("» Completed the bounded change and verification.", rendered)
        self.assertIn("✓ turn complete (154 tokens)", rendered)

    def test_recorded_provider_exit_is_authoritative_through_supervisor(self):
        manifest = json.loads((self.fixtures / "kimi_run_cases.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for case in manifest["cases"]:
                with self.subTest(case=case["name"]):
                    source = self.fixtures / case["stream"]
                    command = f'/bin/cp "$1" "$2"; exit "$3"'
                    handle = launch(
                        run_node_id=case["name"], run_dir=root / case["name"],
                        argv=["/bin/sh", "-c", command, "recorded", source.as_posix(),
                              (root / (case["name"] + ".copy")).as_posix(),
                              str(case["provider_exit"])],
                        cwd=root, prompt="", timeout_seconds=10,
                        poll_interval_seconds=0.01, stdin_mode="devnull")
                    deadline = time.monotonic() + 10
                    outcome = None
                    while time.monotonic() < deadline and outcome is None:
                        outcome = handle.outcome()
                        time.sleep(0.01)
                    self.assertIsNotNone(outcome)
                    self.assertEqual(outcome["provider_exit_code"], case["provider_exit"])
                    expected_status = "succeeded" if case["provider_exit"] == 0 else "provider_failed"
                    self.assertEqual(outcome["status"], expected_status)

    def test_usage_event_preserves_session_and_unknown_cost(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        (run_dir / "stdout").write_text(
            (self.fixtures / "kimi_stream_success.jsonl").read_text())
        run = self.graph.put_node("Run", {"engine": "kimi", "run_dir": str(run_dir)},
                                  {"creator": "test"})
        service = MissionService.__new__(MissionService)
        service.graph = self.graph
        service.engines = {"kimi": self.adapter}
        event = service._record_run_usage(run)
        self.assertEqual(event.payload["tokens"], 154)
        self.assertIsNone(event.payload["cost_usd"])
        self.assertEqual(event.payload["session_id"], "redacted-session-k3-001")
        self.assertEqual(event.payload["stream_event_count"], 5)


class KimiOracleTest(unittest.TestCase):
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"kind": {"type": "string", "enum": ["message"]}},
              "required": ["kind"]}

    def test_plan_resume_model_schema_and_usage(self):
        output = ('{"type":"assistant","session_id":"new","message":"{\\"kind\\":\\"message\\"}"}\n'
                  '{"type":"result","session_id":"new","usage":{"total_tokens":8}}')
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming", return_value=(output, 0, "")
        ) as run:
            turn = KimiOracleTransport(executable=Path("/tmp/kimi")).run_turn(
                prompt="plan", workdir=Path(tmp), thread_id="old", schema=self.schema)
        argv = run.call_args.args[0]
        # kimi >=0.27 forbids -p with --plan; the oracle turn is plain prompt mode.
        self.assertNotIn("--plan", argv)
        self.assertEqual(argv[argv.index("-S") + 1], "old")
        self.assertEqual(argv[argv.index("-m") + 1], "kimi-code/k3")
        self.assertEqual(turn.thread_id, "new")
        self.assertEqual(turn.tokens, 8)

    def test_invalid_schema_fails_once_without_corrective_retry(self):
        bad = '{"type":"assistant","session_id":"s","message":"bad"}'
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming",
            return_value=(bad, 0, ""),
        ) as run:
            with self.assertRaisesRegex(OracleError, "oracle.reply_schema_invalid"):
                KimiOracleTransport(executable=Path("/tmp/kimi")).run_turn(
                    prompt="plan", workdir=Path(tmp), schema=self.schema)
        self.assertEqual(run.call_count, 1)


class KimiIntegrationPolicyTest(NativeGraphCase):
    def test_generic_engine_slot_configuration_accepts_kimi(self):
        service = self.make_service(
            engines={"kimi": KimiAdapter(executable=Path("/tmp/kimi"))},
            engine_slots={"kimi": 3})
        self.assertEqual(service.engine_slots["kimi"], 3)

    def test_review_ineligible(self):
        with self.assertRaisesRegex(MissionError, "engine_mix.review_ineligible"):
            check_engine_mix_request(
                {"planning": "kimi", "execution": "codex", "review": "kimi"},
                oracle_engines={"kimi", "codex"}, execution_engines={"kimi", "codex"})
        self.assertFalse(KimiOracleTransport(executable=Path("/tmp/kimi")).independent_review_eligible)

    def test_stream_rendering(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stdout"
            path.write_text("\n".join(json.dumps(item) for item in [
                {"type": "assistant", "message": "working"},
                {"type": "result", "usage": {"total_tokens": 4}},
            ]))
            self.assertEqual(tail_events(path, engine="kimi"),
                             ["» working", "✓ turn complete (4 tokens)"])

    def test_doctor_probe_is_secret_safe(self):
        completed = type("R", (), {"returncode": 0,
                                    "stdout": "managed:kimi-code type=kimi models=3 source=oauth\n",
                                    "stderr": "token=secret"})()
        with patch("agentos.doctor.subprocess.run", return_value=completed):
            report = _probe_kimi("/tmp/kimi")
        self.assertEqual(report["configuration"], "managed_oauth")
        self.assertTrue(report["configured"])
        self.assertNotIn("secret", json.dumps(report))
        self.assertEqual(_probe_kimi(None)["status"], "executable_missing")

    def test_doctor_provider_probe_is_explicit(self):
        with patch("agentos.doctor._probe_kimi") as probe:
            self.assertEqual(diagnose()["engine_auth"]["kimi"]["status"],
                             "not_probed")
            probe.assert_not_called()
            diagnose(probe_engine_auth=True)
            probe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
