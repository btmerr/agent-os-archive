"""Linux desktop contract decode proven against the shared iOS fixtures.

apps/linux/agentos_linux/contract.py decodes the same captured /missions and
/decisions payloads the iOS ContractDecodeTests decode. The fixtures are read
in place from apps/ios/AgentOSContractTests/Fixtures so both clients answer
to one capture; nothing is copied under apps/linux.
"""

import ast
import dataclasses
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINUX_ROOT = ROOT / "apps" / "linux"
FIXTURES = ROOT / "apps" / "ios" / "AgentOSContractTests" / "Fixtures"
if str(LINUX_ROOT) not in sys.path:
    sys.path.insert(0, str(LINUX_ROOT))
from agentos_linux import contract  # noqa: E402
from agentos_linux.contract import (  # noqa: E402
    ContractError, Decision, MissionPage, MissionSummary, decode_decisions,
    decode_missions,
)


def fixture_bytes(name):
    return (FIXTURES / f"{name}.json").read_bytes()


def fixture_json(name):
    return json.loads(fixture_bytes(name))


def encode(value):
    return json.dumps(value).encode()


class ValidFixtureDecodeTest(unittest.TestCase):
    def test_missions_fixture_decodes_into_typed_records(self):
        raw = fixture_json("missions_valid")
        page = decode_missions(fixture_bytes("missions_valid"))

        self.assertIsInstance(page, MissionPage)
        self.assertTrue(page.missions)
        self.assertTrue(all(isinstance(row, MissionSummary) for row in page.missions))
        self.assertEqual([row.mission_id for row in page.missions],
                         [row["mission_id"] for row in raw["missions"]])
        first, raw_first = page.missions[0], raw["missions"][0]
        self.assertEqual(first.state, raw_first["state"])
        self.assertEqual(first.goal, raw_first["goal"])
        self.assertEqual(first.event_count, raw_first["event_count"])
        self.assertEqual(first.merged, raw_first["merged"])

        pagination = raw["pagination"]
        self.assertEqual(page.pagination.limit, pagination["limit"])
        self.assertEqual(page.pagination.returned, pagination["returned"])
        self.assertEqual(page.pagination.total, pagination["total"])
        self.assertEqual(page.pagination.has_more, pagination["has_more"])
        self.assertEqual(page.pagination.next_cursor, pagination["next_cursor"])
        self.assertEqual(page.pagination.truncated, pagination["truncated"])
        self.assertEqual(page.integrity.chain_healthy,
                         raw["integrity"]["chain_healthy"])

    def test_decisions_fixture_decodes_into_typed_records(self):
        raw = fixture_json("decisions_valid")
        decisions = decode_decisions(fixture_bytes("decisions_valid"))

        self.assertTrue(decisions)
        self.assertTrue(all(isinstance(row, Decision) for row in decisions))
        self.assertEqual([row.decision_id for row in decisions],
                         [row["decision_id"] for row in raw])
        first, raw_first = decisions[0], raw[0]
        self.assertEqual(first.mission_id, raw_first["mission_id"])
        self.assertEqual(first.title, raw_first["title"])
        self.assertEqual(first.options, tuple(raw_first["options"]))
        self.assertEqual(first.default_option, raw_first["default"])
        self.assertEqual(first.option_effects, raw_first["option_effects"])

    def test_records_are_frozen(self):
        page = decode_missions(fixture_bytes("missions_valid"))
        decision = decode_decisions(fixture_bytes("decisions_valid"))[0]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            page.missions[0].mission_id = "other"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            decision.decision_id = "other"

    def test_unknown_extra_keys_decode_without_error(self):
        missions = fixture_json("missions_valid")
        missions["future_envelope_field"] = {"nested": True}
        missions["missions"][0]["future_row_field"] = [1, 2, 3]
        missions["pagination"]["future_cursor_hint"] = "x"
        self.assertEqual(decode_missions(encode(missions)),
                         decode_missions(fixture_bytes("missions_valid")))

        decisions = fixture_json("decisions_valid")
        decisions[0]["future_row_field"] = {"nested": None}
        self.assertEqual(decode_decisions(encode(decisions)),
                         decode_decisions(fixture_bytes("decisions_valid")))


class ShapeBrokenDecodeTest(unittest.TestCase):
    def assert_contract_error(self, decode, payload, endpoint, key=None):
        with self.assertRaises(ContractError) as caught:
            decode(payload)
        error = caught.exception
        self.assertEqual(error.endpoint, endpoint)
        self.assertEqual(error.key, key)
        self.assertIn(endpoint, str(error))
        if key is not None:
            self.assertIn(key, str(error))
        return error

    def test_shape_broken_missions_fixture_names_endpoint_and_missing_key(self):
        self.assert_contract_error(
            decode_missions, fixture_bytes("missions_shape_broken"),
            "/missions", "mission_id")

    def test_shape_broken_decisions_fixture_names_endpoint_and_missing_key(self):
        self.assert_contract_error(
            decode_decisions, fixture_bytes("decisions_shape_broken"),
            "/decisions", "decision_id")

    def test_a_later_broken_row_refuses_the_whole_page(self):
        missions = fixture_json("missions_valid")
        broken = dict(missions["missions"][0])
        del broken["mission_id"]
        missions["missions"].append(broken)
        error = self.assert_contract_error(
            decode_missions, encode(missions), "/missions", "mission_id")
        self.assertIn("missions[1]", str(error))

    def test_non_json_bytes_are_refused(self):
        for payload in (b"<html>502 Bad Gateway</html>", b"", b"\xff\xfe\x00"):
            with self.subTest(payload=payload):
                self.assert_contract_error(decode_missions, payload, "/missions")
                self.assert_contract_error(decode_decisions, payload, "/decisions")

    def test_missions_response_that_is_not_an_object_is_refused(self):
        for value in ([], [fixture_json("missions_valid")], "missions", None, 3):
            with self.subTest(value=value):
                self.assert_contract_error(decode_missions, encode(value), "/missions")

    def test_missions_value_that_is_not_a_list_is_refused(self):
        for value in ({}, None, "rows", 1):
            with self.subTest(value=value):
                missions = fixture_json("missions_valid")
                missions["missions"] = value
                self.assert_contract_error(
                    decode_missions, encode(missions), "/missions", "missions")
        missions = fixture_json("missions_valid")
        del missions["missions"]
        self.assert_contract_error(
            decode_missions, encode(missions), "/missions", "missions")

    def test_decisions_response_that_is_not_a_list_is_refused(self):
        for value in ({}, fixture_json("decisions_valid")[0], "decisions", None):
            with self.subTest(value=value):
                self.assert_contract_error(decode_decisions, encode(value), "/decisions")

    def test_rows_that_are_not_objects_are_refused(self):
        missions = fixture_json("missions_valid")
        missions["missions"].append("M-2")
        self.assert_contract_error(decode_missions, encode(missions), "/missions")
        self.assert_contract_error(decode_decisions, encode([7]), "/decisions")

    def test_wrongly_typed_fields_name_their_key(self):
        missions = fixture_json("missions_valid")
        missions["missions"][0]["mission_id"] = 42
        self.assert_contract_error(
            decode_missions, encode(missions), "/missions", "mission_id")
        missions = fixture_json("missions_valid")
        missions["pagination"]["total"] = True
        self.assert_contract_error(
            decode_missions, encode(missions), "/missions", "total")
        decisions = fixture_json("decisions_valid")
        decisions[0]["options"] = ["approve", 2]
        self.assert_contract_error(
            decode_decisions, encode(decisions), "/decisions", "options")


class LinuxPackageBoundaryTest(unittest.TestCase):
    def test_contract_imports_only_the_standard_library(self):
        tree = ast.parse(Path(contract.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative imports leave the stdlib boundary")
                imported.add(node.module.split(".")[0])
        self.assertTrue(imported)
        self.assertEqual(imported - set(sys.stdlib_module_names) - {"__future__"}, set())
        self.assertNotIn("gi", imported)

    def test_no_fixture_json_is_copied_under_apps_linux(self):
        self.assertEqual(sorted(LINUX_ROOT.rglob("*.json")), [])
