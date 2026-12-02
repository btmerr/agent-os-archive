"""Prose-slop detection stays a bounded, quotable, advisory capability.

Authority: docs/PROSE_STYLE.md (adopted 2026-08-24, distilled from the
stop-slop and no-ai-slop skills plus the owner's write-plainly rules).
Hermetic: pure-function detector plus one spec_gate advisory-shape proof.
"""

import unittest

from agentos.prose_slop import (
    BANNED_PHRASES, BANNED_WORDS, prose_slop_findings, prose_slop_summary,
)
from agentos.spec_gate import _prose_slop


class DetectorTest(unittest.TestCase):
    def test_clean_engineering_prose_has_no_findings(self):
        text = ("Make tools/agent-tmux.sh converge the session: ensure it "
                "exists, reconcile named windows, attach only on a TTY. "
                "Verification: python3 -m unittest tests.test_agent_tmux.")
        self.assertEqual(prose_slop_findings(text), [])

    def test_each_banned_word_is_caught_whole_word_only(self):
        for word in BANNED_WORDS:
            findings = prose_slop_findings(f"We should {word} the system.")
            self.assertTrue(findings, word)
            self.assertEqual(findings[0]["pattern"], "banned word")
        # Substrings never match: 'delve' must not fire inside 'delvetool'.
        self.assertEqual(prose_slop_findings("run the delvetool binary"), [])

    def test_each_banned_phrase_is_caught(self):
        for phrase in BANNED_PHRASES:
            self.assertTrue(
                prose_slop_findings(f"Well, {phrase}, the gate is red."),
                phrase)

    def test_structural_tells_are_named_with_excerpts(self):
        text = ("This is not just a fix, it's a rethink — bold, brave — "
                "and it dramatically improves everything.\n"
                "Here's what you need to know.")
        patterns = {f["pattern"] for f in prose_slop_findings(text)}
        self.assertIn("not-x-but-y contrast", patterns)
        self.assertIn("em-dash chain", patterns)
        self.assertIn("vague magnitude claim", patterns)
        self.assertIn("throat-clearing opener", patterns)
        for finding in prose_slop_findings(text):
            self.assertTrue(finding["excerpt"])

    def test_findings_are_bounded(self):
        text = "delve " * 100
        self.assertEqual(len(prose_slop_findings(text, limit=5)), 5)

    def test_summary_names_the_field(self):
        lines = prose_slop_summary({"delivery.title": "Leverage the tapestry"})
        self.assertTrue(lines)
        self.assertTrue(lines[0].startswith("delivery.title: "))


class SpecGateAdvisoryTest(unittest.TestCase):
    def test_clean_spec_passes_with_no_severity(self):
        check = _prose_slop({
            "goal": "Converge the tmux session windows.",
            "outcome": "The launcher reconciles windows and attaches on TTY.",
            "delivery": {"title": "Converge the tmux launcher"},
            "success_criteria": ["python3 -m unittest tests.test_agent_tmux passes"],
        })
        self.assertEqual(check["severity"], "none")

    def test_sloppy_spec_yields_warning_never_blocking(self):
        check = _prose_slop({
            "goal": "Leverage a seamless, transformative game-changer",
            "delivery": {"title": "It's not just a fix, it's a paradigm"},
        })
        self.assertEqual(check["severity"], "warning")
        self.assertEqual(check["id"], "prose_style")
        self.assertTrue(check["evidence"]["findings"])
        self.assertIn("PROSE_STYLE.md", check["remedy"])


if __name__ == "__main__":
    unittest.main()
