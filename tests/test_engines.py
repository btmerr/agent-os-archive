"""Repo-config isolation contract for the real engine adapters.

Exercises agentos.runner.{claude,codex,grok,kimi,adapter} directly — never
agentos.runner.process — so isolation lands in build_argv for every call site.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from agentos.runner.adapter import (
    NO_FIRST_PARTY_ISOLATION,
    default_isolation_flags,
)
from agentos.runner.claude import CLAUDE_ISOLATION_ARGV, ClaudeAdapter
from agentos.runner.codex import CODEX_REPO_CONFIG_ISOLATION, CodexAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.kimi import KimiAdapter


def _tokens_present(argv: list[str], tokens: tuple[str, ...]) -> bool:
    """True when every token appears in argv (order preserved for multi-token runs)."""
    if not tokens:
        return True
    # Walk argv looking for the full token sequence as a contiguous subsequence.
    n = len(tokens)
    for i in range(len(argv) - n + 1):
        if tuple(argv[i:i + n]) == tokens:
            return True
    # Also accept each token individually when they need not be contiguous
    # (isolation constants may interleave with other argv).
    pos = 0
    for token in tokens:
        try:
            pos = argv.index(token, pos) + 1
        except ValueError:
            return False
    return True


class BaseIsolationContractTest(unittest.TestCase):
    def test_default_isolation_flags_are_empty_with_reason(self):
        flags, reason = default_isolation_flags()
        self.assertEqual(flags, ())
        self.assertEqual(reason, NO_FIRST_PARTY_ISOLATION)


class ClaudeIsolationTest(unittest.TestCase):
    def setUp(self):
        self.adapter = ClaudeAdapter(executable=Path("/tmp/fake/claude"))

    def test_isolation_flags_report_safe_mode(self):
        flags, reason = self.adapter.isolation_flags()
        self.assertEqual(flags, CLAUDE_ISOLATION_ARGV)
        self.assertIn("--safe-mode", flags)
        self.assertIsNone(reason)

    def test_build_argv_applies_isolation_unconditionally(self):
        for network in (False, True):
            argv = self.adapter.build_argv(worktree=Path("/wt"), network=network)
            flags, _ = self.adapter.isolation_flags()
            self.assertTrue(
                _tokens_present(argv, flags),
                f"isolation flags {flags!r} missing from argv {argv!r}",
            )
            self.assertIn("--safe-mode", argv)


class CodexIsolationTest(unittest.TestCase):
    def setUp(self):
        self.adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))

    def test_isolation_flags_report_repo_config_contract(self):
        flags, reason = self.adapter.isolation_flags()
        self.assertEqual(flags, CODEX_REPO_CONFIG_ISOLATION)
        self.assertIn("--ignore-user-config", flags)
        self.assertIn("--ignore-rules", flags)
        self.assertIn("--strict-config", flags)
        self.assertIn('approval_policy="never"', flags)
        self.assertIsNone(reason)

    def test_build_argv_applies_isolation_unconditionally(self):
        for network in (False, True):
            argv = self.adapter.build_argv(worktree=Path("/wt"), network=network)
            flags, _ = self.adapter.isolation_flags()
            self.assertTrue(
                _tokens_present(argv, flags),
                f"isolation flags {flags!r} missing from argv {argv!r}",
            )
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("--ignore-rules", argv)
            self.assertIn("--strict-config", argv)
            self.assertIn('approval_policy="never"', argv)


class GrokIsolationTest(unittest.TestCase):
    def setUp(self):
        # build_argv resolves the executable for real (1a79af5a), so the
        # fixture needs an executable file, not a path that exists on no host.
        import os
        import tempfile
        directory = tempfile.TemporaryDirectory(prefix="aos-fake-grok-")
        self.addCleanup(directory.cleanup)
        fake = Path(directory.name) / "grok"
        fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake, 0o755)
        self.adapter = GrokAdapter(executable=fake)

    def test_isolation_flags_empty_with_honest_reason(self):
        flags, reason = self.adapter.isolation_flags()
        self.assertEqual(flags, ())
        self.assertEqual(reason, NO_FIRST_PARTY_ISOLATION)

    def test_build_argv_does_not_fabricate_isolation(self):
        argv = self.adapter.build_argv(worktree=Path("/wt"))
        # No invented isolation tokens; existing tool/network posture only.
        self.assertNotIn("--safe-mode", argv)
        self.assertNotIn("--ignore-user-config", argv)
        self.assertNotIn("--ignore-rules", argv)
        self.assertNotIn("--strict-config", argv)


class KimiIsolationTest(unittest.TestCase):
    def setUp(self):
        self.adapter = KimiAdapter(executable=Path("/tmp/fake/kimi"))

    def test_isolation_flags_empty_with_honest_reason(self):
        flags, reason = self.adapter.isolation_flags()
        self.assertEqual(flags, ())
        self.assertEqual(reason, NO_FIRST_PARTY_ISOLATION)

    def test_build_argv_does_not_fabricate_isolation(self):
        with __import__("tempfile").TemporaryDirectory() as raw:
            prompt = Path(raw) / "prompt.txt"
            prompt.write_text("hi", encoding="utf-8")
            argv = self.adapter.build_argv(
                worktree=Path(raw), prompt_path=prompt)
        self.assertNotIn("--safe-mode", argv)
        self.assertNotIn("--ignore-user-config", argv)
        self.assertNotIn("--ignore-rules", argv)
        self.assertNotIn("--strict-config", argv)


if __name__ == "__main__":
    unittest.main()
