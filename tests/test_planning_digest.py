"""The pre-observed digest replaces model-time repository exploration.

Measured 2026-08-01: planning a two-sentence idea on a four-file repo took
63-160s, and one agent-os-v1 planning job spent 31 serialized shell
round-trips and 916k input tokens rediscovering the repository. Agent OS
had already observed all of it. These tests pin the properties that make
handing it over safe: bounded, read from the committed base commit, and
never written into the digest-bound repository payload.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from agentos.oracle.planner import _PREAMBLE
from agentos.repository import (
    DIGEST_TREE_LIMIT, repository_digest,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "HOME": str(cwd)},
    ).stdout.strip()


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.name", "t")
        _git(self.root, "config", "user.email", "t@t")
        (self.root / "README.md").write_text(
            "# demo\n\nVerification command: `python3 -m unittest`\n")
        (self.root / "pyproject.toml").write_text("[project]\nname='demo'\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_demo.py").write_text("# test\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "seed")
        self.head = _git(self.root, "rev-parse", "HEAD")

    def digest(self) -> dict:
        return repository_digest(self.root, self.head, None)

    def test_reports_tree_manifests_tests_and_readme(self):
        digest = self.digest()
        self.assertIn("README.md", digest["tree"])
        self.assertIn("pyproject.toml", digest["manifests"])
        self.assertEqual(digest["tests"]["count"], 1)
        self.assertIn("tests", digest["tests"]["directories"])
        self.assertIn("Verification command", digest["readme"]["head"])
        self.assertEqual(digest["recent_commit_subjects"], ["seed"])

    def test_reads_the_committed_commit_not_the_working_tree(self):
        """A dirty tree must not change what planning was told."""
        (self.root / "SNEAKY.md").write_text("uncommitted\n")
        (self.root / "README.md").write_text("# replaced\n")
        digest = self.digest()
        self.assertNotIn("SNEAKY.md", digest["tree"])
        self.assertIn("# demo", digest["readme"]["head"])

    def test_tree_is_bounded_and_says_when_truncated(self):
        for index in range(DIGEST_TREE_LIMIT + 25):
            (self.root / f"file_{index:04d}.txt").write_text("x")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "many")
        head = _git(self.root, "rev-parse", "HEAD")
        digest = repository_digest(self.root, head, None)
        self.assertEqual(len(digest["tree"]), DIGEST_TREE_LIMIT)
        self.assertTrue(digest["tree_truncated"])
        self.assertGreater(digest["file_count"], DIGEST_TREE_LIMIT)

    def test_unreadable_commit_yields_an_empty_digest_not_an_error(self):
        digest = repository_digest(self.root, "0" * 40, None)
        self.assertEqual(digest["tree"], [])
        self.assertEqual(digest["file_count"], 0)


class PreambleTest(unittest.TestCase):
    def test_exploration_is_the_exception_not_the_mandated_first_step(self):
        self.assertNotIn("FIRST inspect the repository yourself", _PREAMBLE)
        self.assertIn("pre-observed repository digest", _PREAMBLE)
        self.assertIn("genuinely cannot", _PREAMBLE)
        self.assertIn("up to 4 looks per turn", _PREAMBLE)

    def test_the_escape_hatch_survives(self):
        """A repo the digest summarizes badly must still be explorable:
        bounded senses replaced the old shell access."""
        self.assertIn('kind="sense"', _PREAMBLE)
        self.assertIn("look before you decide", _PREAMBLE)
        self.assertNotIn("read-only access to the working directory", _PREAMBLE)


if __name__ == "__main__":
    unittest.main()
