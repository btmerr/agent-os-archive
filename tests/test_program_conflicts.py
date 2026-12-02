"""Hermetic, table-driven Program conflict classification proof."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from agentos.ids import canonical_json
from agentos.program_conflicts import classify_program_conflicts


CASES = json.loads((
    Path(__file__).parent / "fixtures" / "program_conflicts" / "cases.json"
).read_text())
FACT_CATEGORIES = (
    "symbols", "transitive_consumers", "generated_outputs", "migrations",
    "public_contracts", "runtime_state", "tests",
)


def _children(case):
    children = []
    for supplied in case["children"]:
        child = deepcopy(supplied)
        facts = {category: [] for category in FACT_CATEGORIES}
        facts.update(child.pop("facts", {}))
        omitted = child.pop("omit_fact", None)
        if omitted:
            facts.pop(omitted)
        binding = deepcopy(CASES["binding"])
        dossier_binding = deepcopy(binding)
        dossier_binding.update(child.pop("dossier_binding", {}))
        dossier = {"status": "current", "binding": dossier_binding, "facts": facts}
        dossier.update(child.pop("dossier_extra", {}))
        children.append({
            "identity": child.pop("identity"),
            "approved_writable_paths": child.pop("paths"),
            "repository_binding": binding,
            "impact_dossier": dossier,
            **child,
        })
    return children


class ProgramConflictFixtureTest(unittest.TestCase):
    def test_pairwise_cases_report_exact_classification_and_evidence(self):
        for case in CASES["cases"]:
            if len(case["children"]) != 2:
                continue
            with self.subTest(case=case["id"]):
                result = classify_program_conflicts(_children(case))
                self.assertEqual(result["pair_count"], 1)
                pair = result["results"][0]
                self.assertEqual(pair["classification"], case["classification"])
                self.assertEqual(
                    sorted({item["kind"] for item in pair["evidence"]["matches"]}),
                    case["match_kinds"])
                self.assertEqual(
                    sorted({item["kind"] for item in pair["evidence"]["gaps"]}),
                    case["gap_kinds"])
                self.assertEqual(
                    pair["overlap_lease_bypass_candidate"],
                    case["bypass_candidate"])

    def test_conflicts_retain_the_exact_fact_from_each_child(self):
        case = next(item for item in CASES["cases"]
                    if item["id"] == "shared_transitive_consumer")
        pair = classify_program_conflicts(_children(case))["results"][0]
        match = pair["evidence"]["matches"][0]
        supplied = case["children"]
        self.assertEqual(match["left"]["fact"],
                         supplied[0]["facts"]["transitive_consumers"][0])
        self.assertEqual(match["right"]["fact"],
                         supplied[1]["facts"]["transitive_consumers"][0])
        compared = pair["evidence"]["facts_compared"]["transitive_consumers"]
        self.assertEqual([entry["facts"][0] for entry in compared],
                         [item["facts"]["transitive_consumers"][0]
                          for item in supplied])

    def test_three_children_produce_each_unordered_pair_once(self):
        case = next(item for item in CASES["cases"]
                    if item["id"] == "three_child_interaction")
        supplied = _children(case)
        result = classify_program_conflicts(supplied)
        pairs = [tuple(canonical_json(identity) for identity in pair["children"])
                 for pair in result["results"]]
        self.assertEqual(result["pair_count"], case["pair_count"])
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertEqual(
            sorted(pair["classification"] for pair in result["results"]),
            sorted(case["classifications"]))
        expected_identities = sorted(
            (child["identity"] for child in supplied), key=canonical_json)
        self.assertEqual(result["child_identities"], expected_identities)
        self.assertEqual(
            sorted((identity for pair in result["results"]
                    for identity in pair["children"]), key=canonical_json),
            sorted(expected_identities * 2, key=canonical_json))

    def test_results_are_input_order_independent(self):
        case = next(item for item in CASES["cases"]
                    if item["id"] == "three_child_interaction")
        children = _children(case)
        self.assertEqual(
            classify_program_conflicts(children),
            classify_program_conflicts(list(reversed(children))))

    def test_every_result_requires_exact_head_composition_and_verification(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                result = classify_program_conflicts(_children(case))
                requirement = {
                    "exact_head_composition_required": True,
                    "verification_required": True,
                }
                self.assertEqual(result["combined_candidate_requirement"], requirement)
                for pair in result["results"]:
                    self.assertEqual(pair["combined_candidate_requirement"], requirement)
                    self.assertFalse(pair["authority"]["authorizes_launch"])
                    self.assertFalse(pair["authority"]["authorizes_integration"])
                    self.assertEqual(
                        pair["authority"]["capacity_change"],
                        {"repository": 0, "engine": 0, "host": 0})


if __name__ == "__main__":
    unittest.main()
