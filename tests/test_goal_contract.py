"""Goal parsing never runs acceptance commands or grants work authority."""

import unittest
from pathlib import Path
from unittest import mock

from agentos.goal_contract import current_use_findings, parse_goal_contract


class GoalContractTest(unittest.TestCase):
    def test_optional_sections_and_plain_goals(self):
        self.assertEqual(parse_goal_contract("Ship the fix").as_dict(), {
            "acceptance": [], "derived_idea_budget": 0,
            "derivation_paths": [], "repair_monitors": [], "findings": []})
        result = parse_goal_contract(
            'Ship it\n## Acceptance\n["python3", "-m", "unittest", "tests.test_goal_contract"]\n'
            '## Budget\nderived_ideas 2\n## Derivation paths\nsrc/widget.py, corpus/notes/\n'
            '## Other\nOrdinary prose')
        self.assertEqual(result.findings, ())
        self.assertEqual(result.derived_idea_budget, 2)
        self.assertEqual(result.derivation_paths, ("src/widget.py", "corpus/notes/"))
        self.assertEqual(result.acceptance[0][0], "python3")

    def test_invalid_values_have_line_bound_findings(self):
        cases = [
            ("Budget", "derived_ideas 21", "budget_invalid"),
            ("Budget", "derived_ideas -1", "budget_invalid"),
            ("Budget", "derived_ideas nope", "budget_invalid"),
            ("Acceptance", "null", "acceptance_invalid"),
            ("Acceptance", "[]", "acceptance_invalid"),
            ("Acceptance", '["python3", 1]', "acceptance_invalid"),
            ("Acceptance", '["true"]', "acceptance_invalid"),
            ("Acceptance", '["open", "https://example.com"]', "acceptance_invalid"),
            ("Acceptance", '["sh", "-c", "! false"]', "acceptance_invalid"),
            ("Derivation paths", "src/*.py", "path_invalid"),
            ("Derivation paths", "src/[ab].py", "path_invalid"),
            ("Derivation paths", "../outside", "path_invalid"),
            ("Derivation paths", "/tmp/outside", "path_invalid"),
            ("Derivation paths", "agentos/mission.py", "enforcement_path"),
            ("Derivation paths", "agentos/", "enforcement_path"),
            ("Repair monitors", "worker_heartbeat_stale", "repair_monitor_invalid"),
            ("Repair monitors", "front_door, other", "repair_monitor_invalid"),
            ("Repair monitors", "*", "repair_monitor_invalid"),
        ]
        for section, line, code in cases:
            with self.subTest(line=line):
                result = parse_goal_contract(f"Goal\n## {section}\n{line}")
                self.assertEqual(len(result.findings), 1)
                self.assertEqual(result.findings[0]["code"], f"goal_contract.{code}")
                self.assertEqual(result.findings[0]["line_number"], 3)
                self.assertEqual(result.findings[0]["line"], line)

    def test_empty_and_duplicate_sections_are_not_silent(self):
        self.assertTrue(parse_goal_contract("## Acceptance").findings)
        result = parse_goal_contract("## Budget\nderived_ideas 0\n## Budget\nderived_ideas 1")
        self.assertIn("goal_contract.duplicate_section", [f["code"] for f in result.findings])

    def test_repair_monitor_requires_an_explicit_exact_selector(self):
        self.assertEqual(parse_goal_contract("Repair front_door failures").repair_monitors, ())
        contract = parse_goal_contract("Repair the front door\n## Repair monitors\nfront_door")
        self.assertEqual(contract.repair_monitors, ("front_door",))
        self.assertEqual(contract.as_dict()["repair_monitors"], ["front_door"])
        self.assertFalse(contract.findings)
        for statement in ("## Repair monitors", "## Repair monitors\nfront_door\nfront_door",
                          "## Repair monitors\nfront_door\n## Repair monitors\nfront_door"):
            self.assertTrue(current_use_findings(parse_goal_contract(statement)))

    def test_current_use_excludes_protected_prefixes_but_keeps_other_errors_and_raw_findings(self):
        for invalid in ('../escape', 'src/*.py'):
            contract = parse_goal_contract('## Derivation paths\nagentos\ndocs\n' + invalid)
            self.assertEqual(contract.derivation_paths, ('docs',))
            self.assertEqual([item['code'] for item in contract.findings],
                             ['goal_contract.enforcement_path', 'goal_contract.path_invalid'])
            self.assertEqual(current_use_findings(contract), (contract.findings[1],))
            self.assertEqual(len(contract.as_dict()['findings']), 2)

    def test_existing_preflight_receives_repository_and_blocks_hazards(self):
        with mock.patch("agentos.goal_contract.preflight_verification", return_value=[{
                "severity": "blocking", "code": "supervisor_spawning_module"}]) as check:
            result = parse_goal_contract('## Acceptance\n["python3", "check.py"]', repo_root="/fixture")
        check.assert_called_once_with([["python3", "check.py"]], repo_root="/fixture")
        self.assertEqual(result.acceptance, ())
        self.assertEqual(result.findings[0]["code"], "goal_contract.acceptance_invalid")

    def test_real_containment_hazard_is_rejected_without_running_it(self):
        result = parse_goal_contract(
            '## Acceptance\n["python3", "-m", "unittest", "tests.test_service_loop"]',
            repo_root=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(result.acceptance, ())
        self.assertEqual(result.findings[0]["detail"][0]["code"], "supervisor_spawning_module")
