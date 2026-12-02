"""Fixture-driven contract for the owner-facing Program projection.

The normalized shape helpers deliberately mirror
``test_response_shape_parity``.  Later web, iOS, and TUI consumers can bind to
these shared cases and derived shapes without introducing another parity
harness or maintaining hand-copied response keys.
"""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import unittest

from agentos.ids import canonical_json
from agentos.product_core import PRODUCT_STATES
from agentos.program_product import (
    ProgramProduct, ProgramProductError, project_program,
)
from agentos.program_reducer import CHILD_STATES


FIXTURE = (Path(__file__).parent / "fixtures" / "program_product" /
           "cases.json")
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
VISIBLE_FAILURE_KINDS = {
    "missing_precondition_fact", "stale_precondition_fact", "run_failed",
    "missing_postcondition_fact", "stale_postcondition_fact",
    "missing_final_proof", "failed_final_proof", "stale_final_proof",
}
FORBIDDEN_WIRE_KEYS = {
    "mission_id", "raw_state", "displayed_state", "run_id", "operator",
    "engine", "chain_of_thought", "reasoning", "reasoning_trace",
    "model_narration", "narration", "transcript", "prompt",
    "percent_complete", "completion_percent", "children_percent_complete",
    "completed_children_percent", "child_completion",
}
REQUIRED_SECTIONS = {
    "parent_outcome", "verified_progress", "dependency_map", "children",
    "shared_constraints", "evidence_gaps", "current_hypothesis",
    "assumptions", "recovery_options", "cost_coverage",
    "changed_since_last_look", "needs_you", "actions", "operator_detail",
}
ACTION_KINDS = {
    "approve_revision", "inspect_child", "answer_decision",
    "stop_future_launches",
}
# Raw Mission/operator vocabulary is permitted only inside this one
# subtree; the forbidden-key scan below does not recurse into it.
OPERATOR_DETAIL_KEY = "operator_detail"


def json_round_trip(value):
    return json.loads(json.dumps(value, sort_keys=True))


def value_kind(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    return "object"


def normalized_wire_shape(value):
    """Return sorted JSON key paths and observed kinds, including arrays."""
    found: dict[str, set[str]] = {}

    def visit(item, path="$"):
        found.setdefault(path, set()).add(value_kind(item))
        if isinstance(item, dict):
            for key, child in item.items():
                visit(child, f"{path}.{key}")
        elif isinstance(item, list):
            for child in item:
                visit(child, f"{path}[]")

    visit(json_round_trip(value))
    return {path: sorted(kinds) for path, kinds in sorted(found.items())}


def fixture_wire_shapes():
    """Derive client contract shapes directly from the shared case inputs."""
    return {
        case["id"]: normalized_wire_shape(project_program(
            deepcopy(case["program"]),
            last_seen_rank=case.get("last_seen_rank")))
        for case in CASES["cases"]
    }


def projection(case):
    return project_program(
        deepcopy(case["program"]), last_seen_rank=case.get("last_seen_rank"))


def walk_keys(value, *, skip_subtree=frozenset()):
    """Yield every key, but never descend into a subtree named to skip.

    ``operator_detail`` is the one place raw Mission/operator vocabulary is
    allowed; the key itself is still yielded (it names nothing forbidden),
    only its contents are exempt from the owner-facing scan below.
    """
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            if key in skip_subtree:
                continue
            yield from walk_keys(child, skip_subtree=skip_subtree)
    elif isinstance(value, list):
        for child in value:
            yield from walk_keys(child, skip_subtree=skip_subtree)


class ProgramProductFixtureTest(unittest.TestCase):
    def _projection(self, case):
        return project_program(
            deepcopy(case["program"]),
            last_seen_rank=case.get("last_seen_rank"))

    def test_every_shared_fixture_projects_its_declared_owner_states(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                view = self._projection(case)
                expected = case["expect"]
                projected_states = [row["state"]
                                    for row in view["dependency_map"]]
                self.assertEqual(sorted(projected_states),
                                 sorted(expected["child_states"]))
                self.assertEqual(view["verified_progress"]["key"],
                                 expected["evidence_state"])
                self.assertEqual(
                    sorted(gap["kind"] for gap in view["evidence_gaps"]),
                    sorted(expected["failure_kinds"]))
                self.assertEqual(view["cost_coverage"]["state"],
                                 expected["cost_state"])
                self.assertEqual(view["changed_since_last_look"]["state"],
                                 expected["changed_state"])
                self.assertEqual(REQUIRED_SECTIONS,
                                 REQUIRED_SECTIONS.intersection(view))

    def test_every_fixture_is_byte_identical_across_repeated_runs(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                first = self._projection(case)
                second = self._projection(case)
                self.assertEqual(canonical_json(first), canonical_json(second))

    def test_projection_does_not_mutate_the_append_only_input(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                supplied = deepcopy(case["program"])
                before = canonical_json(supplied)
                self._projection({**case, "program": supplied})
                self.assertEqual(canonical_json(supplied), before)

    def test_fixture_covers_every_child_and_visible_failure_state(self):
        child_states = {state for case in CASES["cases"]
                        for state in case["expect"]["child_states"]}
        failure_kinds = {kind for case in CASES["cases"]
                         for kind in case["expect"]["failure_kinds"]}
        self.assertEqual(child_states, set(CHILD_STATES))
        self.assertEqual(failure_kinds, VISIBLE_FAILURE_KINDS)

    def test_named_uncertainty_and_partial_states_remain_visible(self):
        encoded = canonical_json([
            self._projection(case) for case in CASES["cases"]])
        for named_state in ("unknown", "stale", "invalidated",
                            "partially_verified"):
            with self.subTest(state=named_state):
                self.assertIn(f'"{named_state}"', encoded)

    def test_cost_coverage_present_and_absent_and_away_delta_are_fixture_bound(self):
        expected = [case["expect"] for case in CASES["cases"]]
        self.assertIn("present", {item["cost_state"] for item in expected})
        self.assertIn("absent", {item["cost_state"] for item in expected})
        self.assertIn("changed", {item["changed_state"] for item in expected})


class ProgramProductWireContractTest(unittest.TestCase):
    def test_normalized_wire_shapes_are_derived_from_every_shared_fixture(self):
        shapes = fixture_wire_shapes()
        self.assertEqual(sorted(shapes),
                         sorted(case["id"] for case in CASES["cases"]))
        for case_id, shape in shapes.items():
            with self.subTest(case=case_id):
                self.assertEqual(shape["$"] , ["object"])
                for section in REQUIRED_SECTIONS:
                    self.assertIn(f"$.{section}", shape)

    def test_no_child_count_completion_or_internal_execution_keys_are_emitted(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                view = project_program(
                    deepcopy(case["program"]),
                    last_seen_rank=case.get("last_seen_rank"))
                all_keys = set(walk_keys(view))
                owner_facing_keys = set(
                    walk_keys(view, skip_subtree={OPERATOR_DETAIL_KEY}))
                self.assertTrue(
                    FORBIDDEN_WIRE_KEYS.isdisjoint(owner_facing_keys),
                    sorted(FORBIDDEN_WIRE_KEYS.intersection(owner_facing_keys)))
                self.assertFalse(
                    any("percent" in key.casefold() for key in owner_facing_keys))
                self.assertFalse(
                    any("mission" in key.casefold() for key in owner_facing_keys))
                # Chain-of-thought is banned everywhere, including inside
                # operator_detail: it is never owner- or operator-facing.
                self.assertFalse(any("chain" in key.casefold()
                                     and "thought" in key.casefold()
                                     for key in all_keys))

    def test_raw_mission_vocabulary_is_confined_to_operator_detail(self):
        case = next(case for case in CASES["cases"]
                    if case["id"] == "all_child_states_partial_proof_and_cost")
        view = project_program(deepcopy(case["program"]))
        detail = view["operator_detail"]
        self.assertTrue(detail["runs"])
        self.assertTrue(all(row["run_id"] and row["raw_state"]
                            for row in detail["runs"]))
        self.assertIn("engine", detail["authority"]["capacity_change"])
        owner_facing_keys = set(
            walk_keys(view, skip_subtree={OPERATOR_DETAIL_KEY}))
        self.assertTrue(FORBIDDEN_WIRE_KEYS.isdisjoint(owner_facing_keys))

    def test_program_offers_the_four_action_contracts(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                view = projection(case)
                self.assertEqual(set(view["actions"]), ACTION_KINDS)
                for kind, action in view["actions"].items():
                    self.assertEqual(action["kind"], kind)
                    self.assertIsInstance(action["targets"], list)

    def test_destructive_and_authority_changing_actions_require_consequences(self):
        view = projection(CASES["cases"][0])
        for kind, action in view["actions"].items():
            if action["destructive"] or action["authority_changing"]:
                self.assertTrue(action["requires_confirmation"], kind)
                self.assertTrue(
                    isinstance(action["consequence"], str)
                    and action["consequence"].strip(), kind)
            else:
                self.assertFalse(action["requires_confirmation"], kind)

    def test_stopping_future_launches_preserves_completed_evidence(self):
        case = next(case for case in CASES["cases"]
                    if case["id"] == "recovery_options_and_stop_future_launches")
        view = projection(case)
        stop_action = view["actions"]["stop_future_launches"]
        self.assertTrue(stop_action["targets"])
        not_yet_launched = {
            canonical_json(row["id"])
            for row in (view["children"]["by_state"]["pending"]
                       + view["children"]["by_state"]["ready"])}
        self.assertEqual(
            {canonical_json(target["child"]) for target in stop_action["targets"]},
            not_yet_launched)
        finished_ids = {canonical_json(row["id"])
                        for row in view["children"]["finished"]}
        self.assertTrue(finished_ids)
        self.assertTrue(finished_ids.isdisjoint(not_yet_launched))

    def test_needs_you_orders_by_priority_then_staleness_with_one_next_action(self):
        case = next(case for case in CASES["cases"]
                    if case["id"] == "attention_order_priority_beats_staleness")
        view = projection(case)
        items = view["needs_you"]["items"]
        priorities = [item["priority"] for item in items]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(view["needs_you"]["next_action"], items[0])

    def test_parked_p1_blocker_outranks_fresh_p3_and_p4_items(self):
        case = next(case for case in CASES["cases"]
                    if case["id"] == "attention_order_priority_beats_staleness")
        view = projection(case)
        items = view["needs_you"]["items"]
        self.assertGreaterEqual(len(items), 3)
        self.assertEqual(items[0]["priority"], "P1")
        self.assertIn("P3", {item["priority"] for item in items[1:]})
        self.assertIn("P4", {item["priority"] for item in items[1:]})
        self.assertEqual(view["needs_you"]["next_action"]["priority"], "P1")

    def test_child_owner_states_use_only_the_shared_product_ladder(self):
        for case in CASES["cases"]:
            view = project_program(deepcopy(case["program"]))
            rows = [row for group in view["children"]["by_state"].values()
                    for row in group]
            self.assertTrue(all(row["product_state"]["key"] in PRODUCT_STATES
                                for row in rows))

    def test_narration_payload_fields_cannot_reach_the_wire(self):
        program = deepcopy(CASES["cases"][0]["program"])
        program["facts"][0].update({
            "chain_of_thought": "private reasoning",
            "reasoning_trace": ["private"],
            "model_narration": "I think I am done",
        })
        encoded = canonical_json(project_program(program))
        self.assertNotIn("private reasoning", encoded)
        self.assertNotIn("reasoning_trace", encoded)
        self.assertNotIn("I think I am done", encoded)

    def test_facade_and_invalid_input_use_the_shared_product_error_shape(self):
        case = CASES["cases"][0]
        self.assertEqual(
            ProgramProduct.project(deepcopy(case["program"])),
            project_program(deepcopy(case["program"])))
        with self.assertRaises(ProgramProductError) as raised:
            project_program({"identity": "bad", "children": [], "facts": []})
        self.assertEqual(raised.exception.code, "program.final_proof_undeclared")


if __name__ == "__main__":
    unittest.main()
