"""Bounded read-only Muse Brain transport contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import cli
from agentos.oracle.transport import MuseOracleTransport, OracleError
from agentos.policy import REGISTRY
from tools.brain_continuity_drill import parser as continuity_parser


class MuseOracleTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workdir = self.root / "repo"
        self.workdir.mkdir()
        self.state = self.root / "state"

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _stream(message: str) -> str:
        return json.dumps({
            "stream": {"kind": "session", "id": "muse-observed-session"},
            "payload_type": "run.terminal.completed",
            "payload": {"text": message, "usage": {"total_tokens": 7}},
        }) + "\n"

    def test_read_only_fresh_turn_flags_and_schema_projection(self):
        captured = {}

        def run(argv, **kwargs):
            captured["argv"] = argv
            captured["env"] = kwargs["extra_env"]
            prompt_path = Path(argv[argv.index("--prompt-file") + 1])
            captured["prompt"] = prompt_path.read_text(encoding="utf-8")
            return self._stream('{"answer":"preserved"}'), 0, ""

        schema = {
            "type": "object", "additionalProperties": False,
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        }
        transport = MuseOracleTransport(
            executable=Path("/tmp/fake-muse"), state_root_path=self.state)
        with mock.patch(
                "agentos.oracle.transport._run_streaming", side_effect=run):
            turn = transport.run_turn(
                prompt="graph context", workdir=self.workdir,
                thread_id="disposable-old-session", schema=schema,
                model="muse-spark-1.2", reasoning_effort="medium")

        argv = captured["argv"]
        for flag in (
            "--json", "--no-session-log", "--disable-write",
            "--disable-shell", "--disable-web-tools",
            "--no-foreign-personal-context", "--user-input-auto-resolve",
            "--max-model-steps", "--max-tool-output-bytes",
        ):
            self.assertIn(flag, argv)
        self.assertNotIn("--disable-sandbox", argv)
        self.assertNotIn("--disable-approval", argv)
        self.assertNotIn("--session-id", argv)
        self.assertIn("graph context", captured["prompt"])
        self.assertIn("Respond with ONLY a JSON object", captured["prompt"])
        self.assertEqual(
            captured["env"]["XDG_CONFIG_HOME"],
            str(self.state / "muse-home"))
        self.assertEqual(turn.engine_id, "muse")
        self.assertEqual(turn.thread_id, "muse-observed-session")
        self.assertEqual(turn.tokens, 7)

    def test_schema_mismatch_fails_closed(self):
        schema = {
            "type": "object", "additionalProperties": False,
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        }
        transport = MuseOracleTransport(
            executable=Path("/tmp/fake-muse"), state_root_path=self.state)
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                return_value=(self._stream('{"wrong":true}'), 0, "")):
            with self.assertRaisesRegex(
                    OracleError, "oracle.reply_schema_invalid"):
                transport.run_turn(
                    prompt="p", workdir=self.workdir, schema=schema)

    def test_policy_and_cli_register_muse_brain_transport(self):
        self.assertIn("muse", REGISTRY["brain.transport"].bounds)
        adapters = (
            "ClaudeAdapter", "CodexAdapter", "GrokAdapter", "HermesAdapter",
            "KimiAdapter", "MuseAdapter", "OpenCodeAdapter",
        )
        patches = [
            mock.patch(
                f"agentos.cli.{adapter}.resolve_executable",
                return_value=Path("/bin/true"))
            for adapter in adapters
        ]
        for patch in patches:
            patch.start()
        try:
            with mock.patch.dict(
                    os.environ, {"AGENTOS_STATE_ROOT": str(self.state)},
                    clear=False), \
                    mock.patch("agentos.storage.runtime.open_graph"), \
                    mock.patch("agentos.storage.runtime.service_persistence"), \
                    mock.patch.object(cli, "MissionService") as constructor:
                cli.build_service()
            transports = constructor.call_args.kwargs["oracle_transports"]
            self.assertIsInstance(transports["muse"], MuseOracleTransport)
        finally:
            for patch in reversed(patches):
                patch.stop()

    def test_continuity_drill_accepts_muse_probe_stage(self):
        parsed = continuity_parser().parse_args([
            "verify", "--manifest", "/tmp/proof.json",
            "--transport", "muse", "--model", "muse-spark-1.2",
            "--probe", "--stage", "muse-after-restart",
        ])
        self.assertEqual(parsed.transport, "muse")
        self.assertEqual(parsed.model, "muse-spark-1.2")
        self.assertTrue(parsed.probe)


if __name__ == "__main__":
    unittest.main()
