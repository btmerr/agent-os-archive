"""Hermetic pin, fail-fast, and mixer-eligibility proofs for OpenCode.

No agentos.runner.process import. No nested-gate helpers. Uses a real
on-disk executable only for argv assembly; missing-binary cases never spawn.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.mission import (
    PLANNING_INELIGIBLE_ENGINES, REVIEW_INELIGIBLE_ENGINES,
    check_engine_mix_request, engine_mix_request, MissionError,
)
from agentos.oracle.transport import OpenCodeOracleTransport, OracleError
from agentos.runner.adapter import AdapterError, RunContext
from agentos.runner.opencode import OPENCODE_DEFAULT_MODEL, OpenCodeAdapter


EXISTING = Path("/usr/bin/true")


class OpenCodeDefaultModelPinTest(unittest.TestCase):
    def test_constant_is_the_v4_pro_pin(self):
        self.assertEqual(OPENCODE_DEFAULT_MODEL, "opencode/deepseek-v4-pro")

    def test_constructor_defaults_to_the_pin(self):
        adapter = OpenCodeAdapter(executable=EXISTING)
        self.assertEqual(adapter._default_model, OPENCODE_DEFAULT_MODEL)

    def test_build_argv_without_model_emits_the_pin(self):
        argv = OpenCodeAdapter(executable=EXISTING).build_argv(
            worktree=Path("/repo/wt"))
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)

    def test_explicit_model_wins(self):
        argv = OpenCodeAdapter(executable=EXISTING).build_argv(
            worktree=Path("/repo/wt"), model="opencode/deepseek-v4-flash")
        self.assertEqual(argv[argv.index("--model") + 1],
                         "opencode/deepseek-v4-flash")

    def test_constructor_model_wins_when_build_omits_model(self):
        argv = OpenCodeAdapter(
            executable=EXISTING, model="opencode/glm-5.2",
        ).build_argv(worktree=Path("/repo/wt"))
        self.assertEqual(argv[argv.index("--model") + 1], "opencode/glm-5.2")

    def test_no_argv_path_omits_model(self):
        cases = (
            OpenCodeAdapter(executable=EXISTING).build_argv(
                worktree=Path("/repo/wt")),
            OpenCodeAdapter(executable=EXISTING).build_argv(
                worktree=Path("/repo/wt"), model="opencode/claude-sonnet-5"),
            OpenCodeAdapter(
                executable=EXISTING, model="opencode/glm-5.2",
            ).build_argv(worktree=Path("/repo/wt"), model=None),
        )
        for argv in cases:
            self.assertIn("--model", argv)
            self.assertTrue(argv[argv.index("--model") + 1])


class OpenCodeMissingBinaryFailFastTest(unittest.TestCase):
    def test_explicit_missing_path_raises_before_spawn(self):
        adapter = OpenCodeAdapter(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with self.assertRaises(AdapterError) as caught:
            adapter.resolve_executable()
        self.assertEqual(caught.exception.code, "executable.missing")

    def test_explicit_non_file_directory_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = OpenCodeAdapter(executable=Path(tmp))
            with self.assertRaises(AdapterError) as caught:
                adapter.resolve_executable()
            self.assertEqual(caught.exception.code, "executable.missing")

    def test_build_argv_raises_on_missing_executable(self):
        adapter = OpenCodeAdapter(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with self.assertRaises(AdapterError) as caught:
            adapter.build_argv(worktree=Path("/repo/wt"))
        self.assertEqual(caught.exception.code, "executable.missing")

    def test_prepare_run_raises_before_sandbox_wrap(self):
        adapter = OpenCodeAdapter(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context = RunContext(
                worktree=root / "wt", run_dir=root / "run",
                prompt_path=root / "run" / "prompt")
            (root / "wt").mkdir()
            (root / "run").mkdir()
            with self.assertRaises(AdapterError) as caught:
                adapter.prepare_run(context)
            self.assertEqual(caught.exception.code, "executable.missing")
            self.assertFalse((root / "run" / "sandbox.sbpl").exists())


class OpenCodeOracleTransportPinTest(unittest.TestCase):
    schema = {
        "type": "object", "additionalProperties": False,
        "properties": {"kind": {"type": "string", "enum": ["message"]}},
        "required": ["kind"],
    }

    def test_transport_defaults_to_the_pin_and_always_passes_model(self):
        transport = OpenCodeOracleTransport(executable=EXISTING)
        self.assertEqual(transport.model, OPENCODE_DEFAULT_MODEL)
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            return (
                '{"type":"text","sessionID":"ses_1",'
                '"part":{"type":"text","text":"{\\"kind\\":\\"message\\"}"}}',
                0, "")

        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming", side_effect=fake,
        ):
            transport.run_turn(
                prompt="plan", workdir=Path(tmp), schema=self.schema)
        argv = calls[0]
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)

    def test_missing_executable_fails_the_turn_immediately(self):
        transport = OpenCodeOracleTransport(
            executable=Path("/tmp/agentos-opencode-missing-binary"))
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming",
        ) as run:
            with self.assertRaises(OracleError) as caught:
                transport.run_turn(prompt="plan", workdir=Path(tmp))
        self.assertEqual(caught.exception.code, "oracle.executable_missing")
        run.assert_not_called()

    def test_stream_io_error_is_not_reclassified_as_missing_executable(self):
        transport = OpenCodeOracleTransport(executable=EXISTING)
        with tempfile.TemporaryDirectory() as tmp, patch(
            "agentos.oracle.transport._run_streaming",
            side_effect=OSError("stream failed"),
        ):
            with self.assertRaisesRegex(OSError, "stream failed"):
                transport.run_turn(prompt="plan", workdir=Path(tmp))

    def test_independent_review_stays_false(self):
        self.assertFalse(
            OpenCodeOracleTransport(executable=EXISTING)
            .independent_review_eligible)


class OpenCodePlanningIneligibleTest(unittest.TestCase):
    def test_declared_planning_ineligible(self):
        self.assertIn("opencode", PLANNING_INELIGIBLE_ENGINES)

    def test_review_ineligible_unchanged(self):
        self.assertIn("opencode", REVIEW_INELIGIBLE_ENGINES)

    def test_mixer_refuses_planning_opencode(self):
        with self.assertRaises(MissionError) as caught:
            check_engine_mix_request(
                engine_mix_request(planning="opencode"),
                oracle_engines={"opencode", "codex"},
                execution_engines={"opencode", "codex"})
        self.assertEqual(caught.exception.code, "engine_mix.planning_ineligible")

    def test_mixer_still_allows_opencode_execution(self):
        check_engine_mix_request(
            engine_mix_request(planning="codex", execution="opencode"),
            oracle_engines={"opencode", "codex"},
            execution_engines={"opencode", "codex"})


if __name__ == "__main__":
    unittest.main()
