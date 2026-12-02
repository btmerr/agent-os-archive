"""Retirement reports retain runtime uncertainty and rare operational consumers."""

from copy import deepcopy
import unittest

from agentos.maintenance_retirement import retirement_report


def dossier():
    return {"candidate_id": "old-experiment", "paths": ["agentos/old.py"], "owner": "fixture",
        "source_commit": "a" * 40, "purpose": "ordinary", "evidence_refs": ["review:fixture"],
        "reference_scan": {"complete": True, "indirect_names_checked": True,
            "remaining_references": [], "evidence_ref": "scan:fixture"},
        "historical_dependencies": [],
        "retirement_condition": {"satisfied": True, "evidence_ref": "epoch:fixture"},
        "runtime": {"coverage_complete": True, "observed_calls": 0,
            "window_start": "2026-10-01T00:00:00Z", "window_end": "2026-10-15T00:00:00Z",
            "environments": ["production"], "deployed_commits": ["a" * 40],
            "evidence_refs": ["profile:fixture"]}}


class RetirementTest(unittest.TestCase):
    def report(self, candidate):
        return retirement_report([candidate], as_of="2026-10-16T00:00:00Z")["candidates"][0]

    def test_complete_dossier_is_only_a_review_candidate_and_inputs_are_unchanged(self):
        candidate = dossier()
        before = deepcopy(candidate)
        result = self.report(candidate)
        self.assertEqual(result["status"], "candidate_for_review")
        self.assertFalse(result["authorizes_deletion"])
        self.assertEqual(result["evidence_status"], "source_referenced_not_independently_verified")
        self.assertEqual(candidate, before)

    def test_zero_calls_without_coverage_does_not_establish_nonuse(self):
        candidate = dossier()
        candidate["runtime"]["coverage_complete"] = False
        result = self.report(candidate)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("runtime_coverage_incomplete", result["reasons"])

    def test_recovery_and_kill_switches_remain_protected_in_a_quiet_window(self):
        for purpose in ["recovery", "kill_switch", "rollback", "authorization"]:
            with self.subTest(purpose=purpose):
                candidate = dossier()
                candidate["purpose"] = purpose
                self.assertIn("protected_operational_purpose", self.report(candidate)["reasons"])

    def test_historical_readers_and_dynamic_names_require_evidence(self):
        candidate = dossier()
        candidate["historical_dependencies"] = ["epoch-2:row"]
        candidate["reference_scan"]["indirect_names_checked"] = False
        reasons = self.report(candidate)["reasons"]
        self.assertIn("historical_consumers_remain", reasons)
        self.assertIn("reference_scan_incomplete", reasons)

    def test_references_calls_missing_window_and_owner_are_explicit(self):
        candidate = dossier()
        candidate["reference_scan"]["remaining_references"] = ["alias:legacy"]
        candidate["runtime"]["observed_calls"] = 3
        candidate["runtime"].pop("window_start")
        candidate.pop("owner")
        reasons = self.report(candidate)["reasons"]
        self.assertTrue({"references_remain", "runtime_calls_present_or_unknown",
                         "runtime_window_missing", "owner_missing"}.issubset(reasons))

    def test_inadequate_observation_window_is_not_a_pass(self):
        candidate = dossier()
        candidate["runtime"]["window_start"] = "2026-10-14T00:00:00Z"
        self.assertIn("runtime_window_too_short", self.report(candidate)["reasons"])

    def test_stale_observations_from_another_commit_cannot_justify_retirement(self):
        candidate = dossier()
        candidate["source_commit"] = "b" * 40
        candidate["runtime"]["window_start"] = "2025-01-01T00:00:00Z"
        candidate["runtime"]["window_end"] = "2025-02-01T00:00:00Z"
        reasons = self.report(candidate)["reasons"]
        self.assertIn("runtime_evidence_stale", reasons)
        self.assertIn("runtime_source_binding_missing", reasons)

    def test_structured_objects_cannot_impersonate_references(self):
        for field in ["reference_scan", "retirement_condition"]:
            candidate = dossier()
            candidate[field]["evidence_ref"] = {"not": "a reference"}
            with self.assertRaises(ValueError):
                self.report(candidate)

    def test_dossier_retains_scan_runtime_and_epoch_evidence(self):
        self.assertEqual(self.report(dossier())["evidence_refs"],
                         ["epoch:fixture", "profile:fixture", "review:fixture", "scan:fixture"])

    def test_future_or_naive_timestamps_and_boolean_calls_are_rejected(self):
        for key, value in [("window_end", "2026-10-17T00:00:00Z"),
                           ("window_end", "2026-10-15T00:00:00"), ("observed_calls", False)]:
            with self.subTest(key=key, value=value):
                candidate = dossier()
                candidate["runtime"][key] = value
                with self.assertRaises(ValueError):
                    self.report(candidate)

    def test_duplicate_candidates_and_escaping_paths_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate_candidate"):
            retirement_report([dossier(), dossier()], as_of="2026-10-16T00:00:00Z")
        for path in ["../secret", "/private/file", ".git/config"]:
            candidate = dossier()
            candidate["paths"] = [path]
            with self.assertRaisesRegex(ValueError, "invalid_paths"):
                self.report(candidate)
