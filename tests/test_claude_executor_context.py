"""Claude executor context and token-accounting contract.

Hermetic: no subprocess, no network. build_argv is probed with a fake
executable path; parse_stream is fed in-memory stream-json lines.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from agentos.runner.claude import ClaudeAdapter


class ClaudeBuildArgvContextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ClaudeAdapter(executable=Path("/tmp/fake/claude"))

    def test_disable_slash_commands_present_exactly_once(self):
        argv = self.adapter.build_argv(worktree=Path("/wt/r1"))
        self.assertEqual(argv.count("--disable-slash-commands"), 1)

    def test_disable_slash_commands_present_for_network_and_model_variants(self):
        for kwargs in ({"network": True}, {"model": "claude-sonnet-4-6"},
                       {"network": True, "model": "claude-sonnet-4-6"}):
            argv = self.adapter.build_argv(worktree=Path("/wt/r1"), **kwargs)
            self.assertEqual(argv.count("--disable-slash-commands"), 1)

    def test_isolation_flags_unchanged(self):
        argv = self.adapter.build_argv(worktree=Path("/wt/r1"))
        self.assertIn("--safe-mode", argv)
        setting_index = argv.index("--setting-sources")
        self.assertEqual(argv[setting_index + 1], "")
        self.assertIn("--strict-mcp-config", argv)

    def test_strict_mcp_without_server_config_for_network_and_model_variants(self):
        for network in (False, True):
            for model in (None, "claude-sonnet-4-6"):
                with self.subTest(network=network, model=model):
                    argv = self.adapter.build_argv(
                        worktree=Path("/wt/r1"), network=network, model=model)
                    self.assertEqual(argv.count("--strict-mcp-config"), 1)
                    self.assertNotIn("--mcp-config", argv)


class ClaudeParseStreamUsageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ClaudeAdapter(executable=Path("/tmp/fake/claude"))

    def _result_event(self, usage: dict | None) -> str:
        event = {
            "type": "result",
            "subtype": "success",
            "session_id": "sess-1",
            "result": "done",
            "total_cost_usd": 0.42,
        }
        if usage is not None:
            event["usage"] = usage
        return json.dumps(event)

    def test_result_usage_records_input_and_output_tokens(self):
        stream = self._result_event({
            "input_tokens": 1200,
            "output_tokens": 340,
            "cache_read_input_tokens": 8000,
            "cache_creation_input_tokens": 500,
        })
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.input_tokens, 1200)
        self.assertEqual(summary.output_tokens, 340)
        self.assertEqual(summary.cached_input_tokens, 8000)
        self.assertEqual(summary.cache_creation_input_tokens, 500)
        self.assertEqual(summary.tokens, 1200 + 340 + 8000 + 500)
        self.assertAlmostEqual(summary.cost_usd, 0.42)

    def test_result_without_usage_leaves_token_fields_none(self):
        summary = self.adapter.parse_stream(self._result_event(None))
        self.assertIsNone(summary.input_tokens)
        self.assertIsNone(summary.output_tokens)
        self.assertIsNone(summary.cached_input_tokens)
        self.assertIsNone(summary.cache_creation_input_tokens)
        self.assertIsNone(summary.tokens)
        self.assertAlmostEqual(summary.cost_usd, 0.42)

    def test_compact_boundary_events_are_counted(self):
        boundary = json.dumps({"type": "system", "subtype": "compact_boundary"})
        stream = "\n".join((boundary, self._result_event(None), boundary))
        summary = self.adapter.parse_stream(stream)
        self.assertEqual(summary.compactions, 2)
        self.assertEqual(summary.final_message, "done")
        self.assertEqual(summary.session_id, "sess-1")

    def test_stream_without_compact_boundary_leaves_compactions_none(self):
        stream = "\n".join((
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}),
            self._result_event(None),
        ))
        summary = self.adapter.parse_stream(stream)
        self.assertIsNone(summary.compactions)


if __name__ == "__main__":
    unittest.main()
