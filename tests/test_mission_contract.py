"""Frozen Mission boundary, historical adapters, and read-migration ratchet."""

from __future__ import annotations

import ast
import copy
from dataclasses import FrozenInstanceError
from pathlib import Path
import unittest
from unittest import mock

from agentos.mission import (
    MissionError, check_approval, compile_mission_obligations, mission_digest, validate_mission_payload,
)
from agentos.mission_contract import (
    AdaptedMissionPayload, AdapterRefusal, MissionRejection, ParsedMission,
    adapt_mission_payload, parse_mission_payload, serialize_mission_payload,
)
from agentos.roles import snapshot_role
from agentos.limit_inventory import mission_census


ROOT = Path(__file__).resolve().parents[1]
MISSION_GET_KEYS = frozenset({
    "goal", "repository", "writable_paths", "limits",
    "verification_commands", "criteria_coverage", "success_criteria",
})
MISSION_GET_CEILING = 315
BASE_COMMIT_MISSION_GET_COUNT = 333


def current_payload() -> dict[str, object]:
    payload: dict[str, object] = {
        "goal": "ship the contract", "outcome": "one typed Mission reader",
        "included_scope": ["add the contract"],
        "excluded_scope": ["leave admission unchanged"],
        "writable_paths": ["tests/test_mission_contract.py"],
        "repository": {
            "root": "/repo", "base_branch": "main", "base_commit": "abc",
        },
        "verification_commands": [
            ["python3", "-m", "unittest", "tests.test_mission_contract"]
        ],
        "network": False, "engine": "codex",
        "limits": {"timeout_seconds": 900, "max_files": 4,
                   "max_diff_lines": 500},
        "delivery": {"title": "Mission contract", "base_branch": "main"},
        "success_criteria": ["the contract round trips"],
        "routing": {
            "risk_tier": "low", "size": "small-code",
            "recommended": {"executor": "codex", "planning_effort": "medium",
                            "reviewer_tier": "standard"},
            "selected": {"executor": "codex", "planning_effort": "medium",
                         "reviewer_tier": "standard"},
            "overrides": {"executor": False, "planning_effort": False,
                          "reviewer_tier": False},
        },
        "engine_mix": {
            "planning": "codex", "execution": "codex",
            "execution_mode": "auto", "execution_fallback_reason": None,
            "review": None, "review_mode": "auto",
        },
        "execution_role": snapshot_role(phase="execution"),
        "routing_decision": None,
        "criteria_coverage": [[]],
    }
    compile_mission_obligations(payload)
    return payload


def historical_payload() -> dict[str, object]:
    payload = current_payload()
    for field in (
        "execution_role", "routing_decision", "criteria_coverage",
        "obligation_contract",
    ):
        payload.pop(field)
    return payload


def differential_corpus() -> list[dict[str, object]]:
    valid = current_payload()
    historical = historical_payload()
    missing_base = copy.deepcopy(valid)
    repository = missing_base["repository"]
    assert isinstance(repository, dict)
    repository.pop("base_commit")
    invalid_mix = copy.deepcopy(valid)
    engine_mix = invalid_mix["engine_mix"]
    assert isinstance(engine_mix, dict)
    engine_mix["execution_mode"] = "random"
    invalid_role = copy.deepcopy(valid)
    role = invalid_role["execution_role"]
    assert isinstance(role, dict)
    role["phase"] = "review"
    return [valid, historical, missing_base, invalid_mix, invalid_role]


class MissionContractTest(unittest.TestCase):
    def test_retirement_round_trip_is_frozen_and_digest_bound(self):
        payload = current_payload()
        entry = {"mission_id": "old-mission", "criterion": "old feature",
                 "probe_digest": "sha256:" + "a" * 64, "reason": "obsolete"}
        payload["retires_live_probes"] = [entry]
        result = parse_mission_payload(payload)
        self.assertIsInstance(result, ParsedMission)
        retirement = result.contract.retires_live_probes[0]
        self.assertEqual(retirement.mission_id, entry["mission_id"])
        self.assertEqual(retirement.criterion, entry["criterion"])
        self.assertEqual(retirement.probe_digest, entry["probe_digest"])
        self.assertEqual(retirement.reason, entry["reason"])
        self.assertEqual(serialize_mission_payload(result), payload)
        with self.assertRaises(FrozenInstanceError):
            retirement.reason = "changed"
        for key in entry:
            changed = copy.deepcopy(payload)
            changed["retires_live_probes"][0][key] += "x"
            with self.subTest(field=key), self.assertRaises(MissionError):
                check_approval(changed, approved_digest=mission_digest(payload),
                               approved_base_commit="abc")

    def test_retirement_schema_rejects_malformed_and_duplicate_targets(self):
        entry = {"mission_id": "old", "criterion": "feature",
                 "probe_digest": "sha256:" + "f" * 64, "reason": "obsolete"}
        cases = [None, {}, "old", [None], [entry, {**entry, "reason": "different"}],
                 [{**entry, "repository": "/foreign"}]]
        for key in entry:
            cases.extend([[{**entry, key: value}] for value in (None, "", "  ", 42)])
            cases.append([{name: value for name, value in entry.items() if name != key}])
        cases.extend([[{**entry, "probe_digest": digest}]
                      for digest in ("a" * 64, "sha256:" + "A" * 64, "sha256:abc")])
        for value in cases:
            with self.subTest(value=value):
                payload = current_payload()
                payload["retires_live_probes"] = value
                self.assertIsInstance(parse_mission_payload(payload), MissionRejection)

    def test_optional_retirement_does_not_rewrite_legacy_payloads(self):
        for original in (current_payload(), historical_payload()):
            for empty in (False, True):
                payload = copy.deepcopy(original)
                if empty:
                    payload["retires_live_probes"] = []
                digest = mission_digest(payload)
                parsed = parse_mission_payload(payload)
                self.assertIsInstance(parsed, ParsedMission)
                self.assertEqual(parsed.contract.retires_live_probes, ())
                self.assertEqual(serialize_mission_payload(parsed), payload)
                self.assertEqual(parsed.contract.mission_digest, digest)

    def test_complete_payload_returns_frozen_typed_contract(self):
        result = parse_mission_payload(current_payload())
        self.assertIsInstance(result, ParsedMission)
        with self.assertRaises(FrozenInstanceError):
            result.contract.goal = "mutated"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            result.contract.repository.base_commit = "mutated"  # type: ignore[misc]

    def test_missing_nested_required_field_is_a_named_rejection(self):
        payload = current_payload()
        repository = payload["repository"]
        assert isinstance(repository, dict)
        repository.pop("base_commit")
        result = parse_mission_payload(payload)
        self.assertIsInstance(result, MissionRejection)
        self.assertIn("missing:repository.base_commit", result.problems)

    def test_historical_epoch_adapters_produce_current_contract(self):
        current = parse_mission_payload(current_payload())
        historical = parse_mission_payload(historical_payload())
        self.assertIsInstance(current, ParsedMission)
        self.assertIsInstance(historical, ParsedMission)
        self.assertEqual(historical.contract, current.contract)
        self.assertEqual(historical.contract.adapter_names, (
            "adapt_epoch_before_execution_role",
            "adapt_epoch_before_routing_decision",
            "adapt_epoch_before_criteria_coverage",
            "adapt_epoch_before_obligation_contract",
        ))

    def test_adapters_return_tagged_success_or_named_refusal(self):
        adapted = adapt_mission_payload(historical_payload())
        refused = adapt_mission_payload([])
        self.assertIsInstance(adapted, AdaptedMissionPayload)
        self.assertEqual(adapted.tag, "adapted")
        self.assertIsInstance(refused, AdapterRefusal)
        self.assertEqual(refused.problem, "unrecognized_shape:not_mapping")

    def test_closed_lifecycle_values_reject_unknown_strings(self):
        cases = []
        invalid_mode = current_payload()
        mix = invalid_mode["engine_mix"]
        assert isinstance(mix, dict)
        mix["execution_mode"] = "random"
        cases.append((invalid_mode, "invalid:engine_mix.execution_mode"))
        invalid_phase = current_payload()
        role = invalid_phase["execution_role"]
        assert isinstance(role, dict)
        role["phase"] = "review"
        cases.append((invalid_phase, "invalid:execution_role.phase"))
        invalid_state = current_payload()
        invalid_state["state"] = "SOMEDAY"
        cases.append((invalid_state, "invalid:state"))
        for payload, problem in cases:
            with self.subTest(problem=problem):
                result = parse_mission_payload(payload)
                self.assertIsInstance(result, MissionRejection)
                self.assertIn(problem, result.problems)

    def test_rejection_names_match_the_enforcement_surface(self):
        for payload in differential_corpus():
            with self.subTest(digest=mission_digest(payload)):
                expected = validate_mission_payload(copy.deepcopy(payload))
                result = parse_mission_payload(payload)
                actual = [] if isinstance(result, ParsedMission) else list(result.problems)
                self.assertEqual(actual, expected)

    def test_every_epoch_round_trips_the_original_digest(self):
        for payload in (current_payload(), historical_payload()):
            with self.subTest(digest=mission_digest(payload)):
                result = parse_mission_payload(payload)
                serialized = serialize_mission_payload(result.contract)
                self.assertEqual(mission_digest(serialized), mission_digest(payload))

    def test_mission_get_census_cannot_rise(self):
        count = mission_census(ROOT)
        self.assertLess(MISSION_GET_CEILING, BASE_COMMIT_MISSION_GET_COUNT)
        self.assertLessEqual(count, MISSION_GET_CEILING, (
            f"Mission field census rose to {count} (ceiling {MISSION_GET_CEILING}): "
            "read the field as mission_contract(payload).<field> instead of "
            "payload.get('<key>') in the agentos/ code this change adds."))

    def test_census_failure_names_the_typed_reader(self):
        with mock.patch(f"{__name__}.mission_census",
                        return_value=MISSION_GET_CEILING + 1):
            with self.assertRaises(AssertionError) as raised:
                self.test_mission_get_census_cannot_rise()
        self.assertIn("mission_contract(payload)", str(raised.exception))
        self.assertIn("payload.get('<key>')", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
