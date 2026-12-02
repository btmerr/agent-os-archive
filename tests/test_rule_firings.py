"""The rule firing counter attributes rows to rules by their recorded codes.

Pure counting over fixture rows; no database.
"""

from dataclasses import replace
import unittest

from agentos.rule_registry import RULES
from tools import rule_firings


def rule(rule_id, *codes):
    base = next(entry for entry in RULES if entry.id == "RULE-002")
    return replace(base, id=rule_id, codes=codes)


class CountTest(unittest.TestCase):
    def test_firings_and_overrides_are_attributed_by_code(self):
        rules = [rule("RULE-A", "glob_writable_path"), rule("RULE-B", "vacuous_negation")]
        rows = [("Evidence", '{"code": "glob_writable_path"}'),
                ("Decision", '{"findings": [{"code": "glob_writable_path"}]}'),
                ("Answer", '{"preflight_override": true, "findings": [{"code": "glob_writable_path"}]}'),
                ("Answer", '{"choice": "withdrawn", "reason": "vacuous_negation"}'),
                ("Event", '{"report": "the vacuous_negation check exists"}')]
        counted = {row["id"]: (row["firings"], row["overrides"]) for row in rule_firings.count(rows, rules)}
        self.assertEqual(counted, {"RULE-A": (2, 1), "RULE-B": (1, 0)},
                         "a withdrawal answer fires; a report that names a check does not")

    def test_a_check_that_passed_is_not_a_firing(self):
        rules = [rule("RULE-A", "cli_smoke_coverage")]
        rows = [("Evidence", '{"checks": [{"id": "cli_smoke_coverage", "status": "passed"}]}'),
                ("Evidence", '{"checks": [{"id": "cli_smoke_coverage", "status": "blocked"}]}'),
                ("Evidence", '{"repairs": [{"check": "cli_smoke_coverage", "added": 1}]}'),
                ("Event", '{"blocked_reason": "x: cli_smoke_coverage"}')]
        [row] = rule_firings.count(rows, rules)
        self.assertEqual(row["firings"], 3, "blocked, repaired, and named in a blocked reason")

    def test_rules_without_codes_are_not_listed_and_order_is_by_firings(self):
        rules = [rule("RULE-A", "x_code"), rule("RULE-B", "y_code"), rule("RULE-C")]
        rows = [("Event", '{"error": "y_code"}'), ("Event", '{"error": "y_code"}'), ("Event", '{"error": "x_code"}')]
        self.assertEqual([row["id"] for row in rule_firings.count(rows, rules)], ["RULE-B", "RULE-A"])

    def test_every_registry_code_becomes_a_query_pattern(self):
        class Cursor:
            def __init__(self):
                self.params = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def execute(self, query, params):
                self.params = params
            def fetchall(self):
                return [("Event", "row")]
        cursor = Cursor()
        connection = type("Connection", (), {"cursor": lambda self: cursor})()
        import datetime
        rows = rule_firings.fetch(connection, datetime.datetime(2026, 11, 1))
        since, types, patterns = cursor.params
        self.assertEqual(since, "2026-11-01T00:00:00")
        self.assertIn("Answer", types)
        self.assertEqual(set(patterns), {f"%{code}%" for entry in RULES for code in entry.codes})
        self.assertEqual(rows, [("Event", "row")])


if __name__ == "__main__":
    unittest.main()
