"""The hygiene audit must read authority, not whatever tree is nearby.

The mistake this module pins: on 2026-07-31 the audit was hand-run
against a stale local checkout twice, once reporting posture drift that
did not exist and once reporting CLI-doc drift that did not exist. Both
would have sent someone to "fix" current, correct files.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_audit():
    path = ROOT / "tools" / "hygiene_audit.py"
    spec = importlib.util.spec_from_file_location("hygiene_audit", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PostureReadsOriginTest(unittest.TestCase):
    def setUp(self):
        self.audit = load_audit()

    def test_posture_is_read_from_origin_main_not_the_working_tree(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            ok = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})
            if argv[:2] == ["git", "show"]:
                ok.stdout = (
                    "requested observable outcome is the unit of completion\n"
                    "Surface a policy contradiction or deployment blocker before changing code\n"
                    "Do not use subagents\n"
                    "Do not bypass a red or wedged gate\n"
                )
            return ok

        with mock.patch.object(self.audit, "_run", fake_run):
            self.assertEqual(self.audit.posture_findings(), [])
        self.assertIn(["git", "fetch", "origin", "--quiet"], calls)
        self.assertTrue(
            any(call[:3] == ["git", "show", "origin/main:AGENTS.md"]
                for call in calls),
            "posture must read origin/main, never the local file")

    def test_missing_contract_rule_is_a_finding_naming_the_token(self):
        def fake_run(argv, **kwargs):
            result = type("R", (), {"returncode": 0, "stdout": "",
                                    "stderr": ""})
            if argv[:2] == ["git", "show"]:
                result.stdout = "requested observable outcome is the unit of completion"
            return result

        with mock.patch.object(self.audit, "_run", fake_run):
            findings = self.audit.posture_findings()
        self.assertTrue(any("Do not use subagents" in item for item in findings))
        self.assertTrue(any("red or wedged gate" in item for item in findings))

    def test_current_agents_passes_but_oversized_contract_fails(self):
        agents = (ROOT / "AGENTS.md").read_text()

        def findings_for(text):
            def fake_run(argv, **kwargs):
                result = type("R", (), {"returncode": 0, "stdout": "",
                                        "stderr": ""})
                if argv[:2] == ["git", "show"]:
                    result.stdout = text
                return result

            with mock.patch.object(self.audit, "_run", fake_run):
                return self.audit.posture_findings()

        self.assertEqual(findings_for(agents), [])
        findings = findings_for(agents + ("x" * 8192))
        self.assertTrue(any("exceeds 8192 bytes" in item for item in findings))

    def test_unfetchable_origin_is_a_finding_not_a_silent_pass(self):
        def fake_run(argv, **kwargs):
            return type("R", (), {"returncode": 1, "stdout": "",
                                  "stderr": "no network"})

        with mock.patch.object(self.audit, "_run", fake_run):
            findings = self.audit.posture_findings()
        self.assertEqual(len(findings), 1)
        self.assertIn("blind", findings[0])


class MemoryIndexTest(unittest.TestCase):
    def setUp(self):
        self.audit = load_audit()

    def test_dead_pointer_and_unindexed_file_are_both_findings(self):
        import tempfile

        with tempfile.TemporaryDirectory() as scratch:
            memory = Path(scratch)
            (memory / "MEMORY.md").write_text(
                "- [Live](live.md) — ok\n- [Gone](gone.md) — dead\n")
            (memory / "live.md").write_text("x")
            (memory / "orphan.md").write_text("x")
            with mock.patch.object(self.audit, "MEMORY", memory):
                findings = self.audit.memory_findings()
        self.assertTrue(any("gone.md" in item for item in findings))
        self.assertTrue(any("orphan.md" in item for item in findings))


if __name__ == "__main__":
    unittest.main()
