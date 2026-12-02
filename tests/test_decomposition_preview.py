"""Fixture-driven proof for the advisory decomposition preview."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from agentos.ids import canonical_json
from agentos.decomposition_preview import (
    APPROVAL_STATEMENT,
    DecompositionPreviewRefused,
    canonical_preview,
    preview_decomposition,
)


FIXTURES = json.loads((
    Path(__file__).parent / "fixtures" / "decomposition_preview" / "cases.json"
).read_text())
FACT_CATEGORIES = (
    "symbols", "transitive_consumers", "generated_outputs", "migrations",
    "public_contracts", "runtime_state", "tests",
)


def _case(case_id):
    return next(case for case in FIXTURES["cases"] if case["id"] == case_id)


def _planning(case_id):
    case = deepcopy(_case(case_id))
    case.pop("id")
    case.pop("expect")
    for child in case["children"]:
        child["approved_writable_paths"] = list(child["writable_paths"])
        child["repository_binding"] = deepcopy(FIXTURES["binding"])
        facts = {category: [] for category in FACT_CATEGORIES}
        facts.update(child.pop("facts", {}))
        if child.pop("with_dossier"):
            child["impact_dossier"] = {
                "status": "current",
                "binding": deepcopy(FIXTURES["binding"]),
                "facts": facts,
                "historical_breadth": {
                    "max_diff_lines": child.pop("max_diff_lines")
                },
            }
    return case


def _pair(result, identities):
    wanted = sorted(identities)
    return next(pair for pair in result["pairwise_parallel_safety"]
                if sorted(pair["children"]) == wanted)


class DecompositionAcceptanceFixtureTest(unittest.TestCase):
    def test_each_fixture_has_its_declared_recommendation_and_order(self):
        self.assertEqual(len(FIXTURES["cases"]), 5)
        for case in FIXTURES["cases"]:
            with self.subTest(case=case["id"]):
                result = preview_decomposition(_planning(case["id"]))
                self.assertEqual(result["recommendation"],
                                 case["expect"]["recommendation"])
                self.assertEqual(result["dependencies"]["topological_order"],
                                 case["expect"]["order"])

    def test_atomic_change_stays_one_mission(self):
        result = preview_decomposition(_planning("naturally_atomic"))
        self.assertEqual(result["recommendation"], "keep_one_mission")
        self.assertEqual(len(result["children"]), 1)
        self.assertEqual(result["children"][0]["boundary_decision"], "accepted")

    def test_separable_backend_and_ui_are_parallel_eligible(self):
        result = preview_decomposition(_planning("backend_ui_separable"))
        pair = _pair(result, _case("backend_ui_separable")["expect"]["parallel_pair"])
        self.assertEqual(pair["classification"], "proven_disjoint")
        self.assertEqual(pair["parallel_safety"], "parallel_eligible")
        self.assertTrue(pair["parallel_eligible"])

    def test_shared_schema_orders_schema_first(self):
        result = preview_decomposition(_planning("shared_schema_dependency"))
        self.assertEqual(result["dependencies"]["topological_order"],
                         ["schema", "backend"])
        pair = _pair(result, ["schema", "backend"])
        self.assertTrue(pair["serialized_by_declared_dependency"])
        self.assertEqual(pair["dependency_path"], ["schema", "backend"])
        self.assertEqual(result["shared_obligations"][0]["kind"], "shared_schema")

    def test_move_only_case_sequences_prep_before_move(self):
        result = preview_decomposition(_planning("move_prep_then_move"))
        self.assertEqual(result["dependencies"]["topological_order"],
                         ["prep", "move"])
        pair = _pair(result, ["prep", "move"])
        self.assertEqual(pair["parallel_safety"], "serialized")
        self.assertEqual(pair["dependency_path"], ["prep", "move"])

    def test_unsafe_overlap_names_blockers_and_is_serialized(self):
        case = _case("unsafe_overlap_serialized")
        result = preview_decomposition(_planning(case["id"]))
        pair = _pair(result, case["expect"]["serialized_pair"])
        self.assertEqual(pair["parallel_safety"], "unsafe_overlap_serialized")
        self.assertTrue(pair["serialized_by_declared_dependency"])
        self.assertEqual(pair["blockers"], case["expect"]["blockers"])
        self.assertTrue(pair["conflict_evidence"]["matches"])


class DecompositionContractTest(unittest.TestCase):
    def test_same_input_produces_byte_identical_canonical_payload(self):
        for case in FIXTURES["cases"]:
            with self.subTest(case=case["id"]):
                supplied = _planning(case["id"])
                before = deepcopy(supplied)
                first = canonical_preview(supplied)
                second = canonical_preview(supplied)
                self.assertEqual(first.encode(), second.encode())
                self.assertEqual(supplied, before)

    def test_child_iteration_order_does_not_change_the_payload(self):
        supplied = _planning("backend_ui_separable")
        reordered = deepcopy(supplied)
        reordered["children"].reverse()
        self.assertEqual(canonical_preview(supplied), canonical_preview(reordered))

    def test_every_payload_and_child_refuses_all_execution_authority(self):
        for case in FIXTURES["cases"]:
            with self.subTest(case=case["id"]):
                result = preview_decomposition(_planning(case["id"]))
                authority = result["authority"]
                self.assertFalse(authority["authorizes_launch"])
                self.assertFalse(authority["authorizes_admission"])
                self.assertFalse(authority["authorizes_child_preapproval"])
                self.assertEqual(authority["approval_statement"], APPROVAL_STATEMENT)
                for child in result["children"]:
                    envelope = child["authority_envelope"]
                    self.assertFalse(envelope["authorizes_launch"])
                    self.assertFalse(envelope["authorizes_admission"])
                    self.assertFalse(envelope["preapproved"])
                    self.assertEqual(envelope["approval_requirement"],
                                     APPROVAL_STATEMENT)

    def test_missing_dossier_is_an_explicit_non_boundary_confidence_gap(self):
        supplied = _planning("naturally_atomic")
        without = preview_decomposition(supplied)
        confidence = without["children"][0]["diagnostic_confidence"]
        self.assertEqual(confidence["status"], "confidence_gap")
        self.assertEqual(confidence["gaps"][0]["kind"], "missing_impact_dossier")
        self.assertFalse(confidence["affects_boundary_decision"])

        supplied["children"][0]["impact_dossier"] = {
            "historical_breadth": {"max_diff_lines": 500}
        }
        with_dossier = preview_decomposition(supplied)
        self.assertEqual(without["children"][0]["boundary_decision"],
                         with_dossier["children"][0]["boundary_decision"])
        self.assertEqual(without["recommendation"], with_dossier["recommendation"])
        self.assertEqual(with_dossier["children"][0]["diagnostic_confidence"]
                         ["plan_lift_diff_line_band"], "301-1200")

    def test_historical_bands_do_not_trigger_split_or_merge(self):
        supplied = _planning("backend_ui_separable")
        baseline = preview_decomposition(supplied)
        supplied["children"][0]["impact_dossier"]["historical_breadth"][
            "max_diff_lines"] = 5000
        changed = preview_decomposition(supplied)
        self.assertEqual(
            [child["boundary_decision"] for child in baseline["children"]],
            [child["boundary_decision"] for child in changed["children"]])
        self.assertEqual(baseline["recommendation"], changed["recommendation"])
        self.assertEqual(changed["children"][0]["diagnostic_confidence"]
                         ["plan_lift_diff_line_band"], ">1200")

    def test_conflict_classification_reuses_program_conflicts(self):
        supplied = _planning("backend_ui_separable")
        from agentos import decomposition_preview as module
        with patch.object(module, "classify_program_conflicts",
                          wraps=module.classify_program_conflicts) as classify:
            preview_decomposition(supplied)
        classify.assert_called_once()


class DecompositionBoundaryAndDependencyTest(unittest.TestCase):
    def test_no_value_duplicate_verification_and_hidden_invariant_are_named(self):
        supplied = _planning("backend_ui_separable")
        left, right = supplied["children"]
        left["partial_delivery_value"]["valuable"] = False
        right["verification_scopes"] = deepcopy(left["verification_scopes"])
        invariant = {"kind": "protected", "surface": "authority-policy"}
        left["cross_cutting_invariants"] = [deepcopy(invariant)]
        right["cross_cutting_invariants"] = [deepcopy(invariant)]
        result = preview_decomposition(supplied)
        kinds = {finding["kind"] for finding in result["findings"]}
        self.assertIn("partial_delivery_has_no_demonstrated_value", kinds)
        self.assertIn("duplicated_verification_scope", kinds)
        self.assertIn("hidden_cross_cutting_invariant", kinds)
        self.assertEqual(result["recommendation"], "revise_proposed_program")

    def test_unsafe_pair_without_declared_dependency_is_never_parallelized(self):
        supplied = _planning("unsafe_overlap_serialized")
        supplied["children"][1]["depends_on"] = []
        result = preview_decomposition(supplied)
        pair = result["pairwise_parallel_safety"][0]
        self.assertEqual(pair["parallel_safety"], "not_parallel_safe")
        self.assertFalse(pair["parallel_eligible"])
        self.assertIn("missing_serializing_dependency", pair["blockers"])
        self.assertFalse(result["valid"])

    def test_unknown_dependencies_and_cycles_refuse_with_stable_codes(self):
        unknown = _planning("backend_ui_separable")
        unknown["children"][0]["depends_on"] = ["absent"]
        with self.assertRaises(DecompositionPreviewRefused) as caught:
            preview_decomposition(unknown)
        self.assertEqual(caught.exception.code, "unknown_dependency")

        cyclic = _planning("backend_ui_separable")
        cyclic["children"][0]["depends_on"] = ["ui"]
        cyclic["children"][1]["depends_on"] = ["backend"]
        with self.assertRaises(DecompositionPreviewRefused) as caught:
            preview_decomposition(cyclic)
        self.assertEqual(caught.exception.code, "dependency_cycle")


if __name__ == "__main__":
    unittest.main()
