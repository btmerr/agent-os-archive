"""Pure cost evidence cases; no live usage collection or routing changes."""

import copy
import unittest

from agentos.maintenance_models import PHASES, compare_model_effort


def task(name, accepted=True, cost=1, kind="observed", complete=True):
    return {"task_id": name, "task_class": "bounded-fix", "model": "model-a", "effort": "high",
            "accepted": accepted, "outcome_ref": "receipt/" + name, "source_ref": "run/" + name,
            "intervention_count": 1, "costs_complete": complete,
            "components": [{"component_id": name + "/" + phase, "phase": phase,
                            "cost_kind": kind, "cost_usd": cost} for phase in sorted(PHASES)]}


class MaintenanceModelTests(unittest.TestCase):
    def test_failed_and_all_phase_costs_count_per_accepted_task(self):
        row = compare_model_effort([task("accepted"), task("failed", False, 2)])["groups"][0]
        self.assertEqual(row["observed_cost_usd"], 24)
        self.assertEqual(row["observed_cost_per_accepted_usd"], 24)
        self.assertEqual(row["acceptance_rate"], .5)
        self.assertEqual(row["intervention_count"], 2)
        self.assertEqual(row["phase_costs"]["repair"]["observed_cost_usd"], 3)
        self.assertTrue(row["thin_sample"])
        self.assertIsNone(row["routing_recommendation"])

    def test_unknown_estimated_and_observed_costs_remain_separate(self):
        records = [task("a"), task("b", kind="estimated"), task("c", kind="unknown", cost=None)]
        row = compare_model_effort(records)["groups"][0]
        self.assertEqual(row["observed_cost_usd"], 8)
        self.assertEqual(row["estimated_cost_usd"], 8)
        self.assertEqual(row["unknown_cost_components"], 8)
        self.assertEqual(row["observed_cost_coverage"], 1 / 3)
        self.assertIsNone(row["observed_cost_per_accepted_usd"])
        self.assertIsNone(row["known_cost_per_accepted_usd"])
        estimated = compare_model_effort(records[:2])["groups"][0]
        self.assertEqual(estimated["known_cost_per_accepted_usd"], 8)
        self.assertTrue(estimated["known_cost_includes_estimates"])

    def test_incomplete_or_zero_acceptance_never_reports_full_unit_cost(self):
        for record in (task("a", complete=False), task("b", accepted=False)):
            row = compare_model_effort([record])["groups"][0]
            self.assertIsNone(row["observed_cost_per_accepted_usd"])
            self.assertIsNone(row["known_cost_per_accepted_usd"])

    def test_model_effort_and_task_class_are_separate(self):
        records = [task("a"), dict(task("b"), effort="low"), dict(task("c"), task_class="guarded"),
                   dict(task("d"), model="model-b")]
        report = compare_model_effort(records, minimum_tasks=1)
        self.assertEqual(len(report["groups"]), 4)
        self.assertFalse(report["automatic_routing"])
        self.assertTrue(all(not row["thin_sample"] for row in report["groups"]))

    def test_deterministic_without_mutation(self):
        records = [task("b"), task("a")]
        before = copy.deepcopy(records)
        self.assertEqual(compare_model_effort(records), compare_model_effort(list(reversed(records))))
        self.assertEqual(records, before)

    def test_ambiguous_or_invalid_cost_evidence_rejected(self):
        for cost in (True, -1, "2", float("nan"), float("inf"), None):
            with self.subTest(cost=cost), self.assertRaises(ValueError):
                compare_model_effort([task("a", cost=cost)])
        for field, value in (("accepted", "yes"), ("intervention_count", True),
                             ("intervention_count", -1), ("costs_complete", None),
                             ("source_ref", "")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                compare_model_effort([dict(task("a"), **{field: value})])
        with self.assertRaises(ValueError):
            compare_model_effort([task("a", cost=1, kind="unknown")])
        with self.assertRaises(ValueError):
            compare_model_effort([dict(task("a"), components=[])])
        incomplete = task("a")
        incomplete["components"].pop()
        with self.assertRaises(ValueError):
            compare_model_effort([incomplete])

    def test_duplicate_tasks_and_cost_components_rejected(self):
        with self.assertRaises(ValueError):
            compare_model_effort([task("a"), task("a")])
        duplicated = task("a")
        duplicated["components"].append(duplicated["components"][0])
        with self.assertRaises(ValueError):
            compare_model_effort([duplicated])
        shared = task("b")
        shared["components"][0]["component_id"] = task("a")["components"][0]["component_id"]
        with self.assertRaises(ValueError):
            compare_model_effort([task("a"), shared])

    def test_usage_coverage_and_overflow_are_explicit(self):
        record = task("a")
        record["components"][0]["tokens"] = 100
        record["components"][0]["duration_seconds"] = 20
        usage = compare_model_effort([record])["groups"][0]["usage"]
        self.assertEqual(usage["tokens"], {"known_total": 100, "observed_components": 1, "coverage": 1 / 8})
        self.assertEqual(usage["duration_seconds"]["known_total"], 20)
        with self.assertRaises(ValueError):
            compare_model_effort([task("a", cost=1e308)])


if __name__ == "__main__":
    unittest.main()
