"""Scout: the read-only repository-exploration mission class.

Covers the report contract in `agentos.scout` (schema, the
repository-reference allowlist, revalidation on recording, and
primary-facts completion), the structural containment checks that gate a
Scout mission's readiness in `agentos.mission.Scout`,
`agentos.spec_gate`, and `agentos.verification_preflight`, and that a
Scout specification's prose is never scanned.
"""
from __future__ import annotations

import sys
import unittest

from pathlib import Path

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase

from agentos import scout, spec_gate
from agentos.mission import Scout, validate_mission_payload
from agentos.verification_preflight import (
    check_scout_containment, preflight_verification,
)

try:
    from support import copy_repository_fixture, git
except ImportError:
    from tests.support import copy_repository_fixture, git


# -- agentos.scout: report contract -----------------------------------------


class _FakeNode:
    def __init__(self, node_id, payload):
        self.id = node_id
        self.payload = payload


class _FakeGraph:
    """put_node/nodes_of_type shaped like Graph, enough for record+resolve."""

    def __init__(self):
        self._nodes = []

    def put_node(self, node_type, payload, provenance):
        node = _FakeNode(f"{len(self._nodes):026d}", dict(payload))
        self._nodes.append((node_type, node))
        return node

    def nodes_of_type(self, node_type, limit=None):
        return [n for t, n in self._nodes if t == node_type]

    def iter_type(self, node_type, *, newest_first=True):
        rows = self.nodes_of_type(node_type)
        return iter(reversed(rows) if newest_first else rows)


class ReferenceAllowlistTest(unittest.TestCase):
    def test_plain_repository_relative_paths_are_accepted(self):
        for ref in ("README.md", "corpus/notes/plan.md", "agentos/scout.py",
                    "a/b/c.txt"):
            with self.subTest(ref=ref):
                self.assertIsNone(scout.reference_problem(ref))

    def test_url_schemes_are_refused(self):
        for ref in ("https://example.com/x", "http://example.com",
                    "file:///etc/passwd", "mailto:a@b.com"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))

    def test_absolute_paths_are_refused(self):
        for ref in ("/etc/passwd", "/README.md"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))

    def test_home_paths_are_refused(self):
        for ref in ("~/secrets", "~root/x"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))

    def test_traversal_outside_the_repository_is_refused(self):
        for ref in ("../secrets", "../../etc/passwd", "a/../../b",
                    "a/b/../../../etc/passwd"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))

    def test_drive_spellings_are_refused(self):
        for ref in ("C:\\Users\\x\\secrets.txt", "C:/temp/x", "d:temp"):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))


    def test_references_must_already_be_canonical(self):
        """Validated form IS the stored form: whitespace-padded or
        non-normalized spellings are refused rather than silently accepted
        against a normalized view (reviewer blocker)."""
        from agentos.scout import reference_problem
        for raw in (" README.md ", "a//b", "a/./b", "./x.py", "b/c/"):
            self.assertIsNotNone(reference_problem(raw), raw)
        for canonical in ("README.md", "a/b", "agentos/service.py"):
            self.assertIsNone(reference_problem(canonical), canonical)

    def test_empty_and_non_string_references_are_refused(self):
        for ref in ("", "   ", None, 42, ["README.md"]):
            with self.subTest(ref=ref):
                self.assertIsNotNone(scout.reference_problem(ref))

    def test_traversal_that_stays_inside_the_repository_is_still_refused(self):
        # `..` is refused as a segment outright, even when the normalized
        # result would land back inside the repository, so the allowlist
        # never depends on knowing the repository's directory depth.
        self.assertIsNotNone(scout.reference_problem("a/../a/b.py"))


class ReportValidationTest(unittest.TestCase):
    def _report(self, **overrides):
        report = {
            "schema": Scout.REPORT_SCHEMA, "mission_id": "M1",
            "kind": "decision-table", "summary": "Surveyed two options.",
            "table": [{"option": "A", "verdict": "chosen"}],
            "evidence_refs": ["agentos/scout.py", "README.md"],
        }
        report.update(overrides)
        return report

    def test_a_well_formed_decision_table_report_is_valid(self):
        self.assertEqual(scout.validate_report(self._report()), [])

    def test_a_well_formed_options_map_report_is_valid(self):
        report = self._report(kind="options-map", table=[{"option": "A"}])
        self.assertEqual(scout.validate_report(report), [])

    def test_a_non_dict_report_is_invalid(self):
        self.assertEqual(scout.validate_report(["not", "a", "dict"]),
                         ["invalid:report"])

    def test_missing_fields_are_named(self):
        report = self._report()
        del report["summary"]
        del report["table"]
        problems = scout.validate_report(report)
        self.assertIn("missing:summary", problems)
        self.assertIn("missing:table", problems)

    def test_wrong_schema_or_kind_is_invalid(self):
        self.assertIn("invalid:schema",
                      scout.validate_report(self._report(schema="scout-report.v0")))
        self.assertIn("invalid:kind",
                      scout.validate_report(self._report(kind="freeform")))

    def test_empty_table_or_evidence_refs_is_invalid(self):
        self.assertIn("invalid:table", scout.validate_report(self._report(table=[])))
        self.assertIn("invalid:evidence_refs",
                      scout.validate_report(self._report(evidence_refs=[])))

    def test_a_bad_evidence_reference_is_named_by_index(self):
        report = self._report(
            evidence_refs=["README.md", "https://example.com/x", "../secrets"])
        problems = scout.validate_report(report)
        self.assertIn("invalid:evidence_refs.1", problems)
        self.assertIn("invalid:evidence_refs.2", problems)
        self.assertNotIn("invalid:evidence_refs.0", problems)

    def test_build_report_returns_a_valid_report(self):
        report = scout.build_report(
            kind="decision-table", summary="ok",
            table=[{"a": 1}], evidence_refs=["README.md"], mission_id="M1")
        self.assertEqual(scout.validate_report(report), [])

    def test_build_report_rejects_an_invalid_shape(self):
        with self.assertRaises(scout.ScoutError) as ctx:
            scout.build_report(
                kind="decision-table", summary="ok", table=[{"a": 1}],
                evidence_refs=["/etc/passwd"], mission_id="M1")
        self.assertEqual(ctx.exception.code, "scout.report_invalid")


class RecordReportTest(NativeGraphCase):

    def _report(self, **overrides):
        report = {
            "schema": Scout.REPORT_SCHEMA, "mission_id": "wrong-mission",
            "kind": "options-map", "summary": "Two viable options.",
            "table": [{"option": "A"}, {"option": "B"}],
            "evidence_refs": ["agentos/scout.py"],
        }
        report.update(overrides)
        return report

    def test_recording_writes_one_evidence_node(self):
        node = scout.record_report(
            self._report(), mission_id="M-real", graph=self.graph)
        self.assertEqual(node.type, "Evidence")
        self.assertEqual(node.payload["mission_id"], "M-real")
        self.assertEqual(node.provenance["mission"], "M-real")

    def test_recording_overrides_a_model_supplied_mission_id(self):
        # `wrong-mission` above is the model's own account; it must never
        # survive recording regardless of what the report claims.
        node = scout.record_report(
            self._report(mission_id="an-impostor-mission"),
            mission_id="M-real", graph=self.graph)
        self.assertEqual(node.payload["mission_id"], "M-real")

    def test_recording_revalidates_and_refuses_an_invalid_stored_report(self):
        bad = self._report(evidence_refs=["https://example.com/leak"])
        before = len(list(self.graph.nodes_of_type("Evidence")))
        with self.assertRaises(scout.ScoutError):
            scout.record_report(bad, mission_id="M-real", graph=self.graph)
        after = len(list(self.graph.nodes_of_type("Evidence")))
        self.assertEqual(before, after)

    def test_recording_refuses_a_non_dict_report(self):
        with self.assertRaises(scout.ScoutError):
            scout.record_report(None, mission_id="M-real", graph=self.graph)


class CompletionTest(unittest.TestCase):
    def _report(self, **overrides):
        report = {
            "schema": Scout.REPORT_SCHEMA, "mission_id": "M1",
            "kind": "decision-table", "summary": "ok",
            "table": [{"a": 1}], "evidence_refs": ["README.md"],
        }
        report.update(overrides)
        return report

    def test_unchanged_requires_matching_commit_and_a_clean_tree(self):
        self.assertTrue(scout.observed_unchanged(
            base_commit="abc", observed_commit="abc", tree_clean=True))
        self.assertFalse(scout.observed_unchanged(
            base_commit="abc", observed_commit="def", tree_clean=True))
        self.assertFalse(scout.observed_unchanged(
            base_commit="abc", observed_commit="abc", tree_clean=False))
        self.assertFalse(scout.observed_unchanged(
            base_commit="", observed_commit="", tree_clean=True))

    def test_complete_requires_a_valid_mission_bound_report_and_unchanged(self):
        graph = _FakeGraph()
        scout.record_report(self._report(), mission_id="M1", graph=graph)
        verdict = scout.completion(
            graph, mission_id="M1", base_commit="abc",
            observed_commit="abc", tree_clean=True)
        self.assertTrue(verdict["report_valid"])
        self.assertTrue(verdict["unchanged"])
        self.assertTrue(verdict["complete"])

    def test_an_invalid_report_is_never_complete_even_if_unchanged(self):
        graph = _FakeGraph()
        # record_report refuses an invalid report, so plant the payload the
        # way a tampered writer would and let completion revalidate it.
        graph.put_node("Evidence",
                       self._report(evidence_refs=["/etc/passwd"]),
                       {"creator": "test"})
        verdict = scout.completion(
            graph, mission_id="M1",
            base_commit="abc", observed_commit="abc", tree_clean=True)
        self.assertFalse(verdict["report_valid"])
        self.assertTrue(verdict["unchanged"])
        self.assertFalse(verdict["complete"])

    def test_a_report_bound_to_a_different_mission_is_not_valid_here(self):
        graph = _FakeGraph()
        scout.record_report(
            self._report(mission_id="M-other"), mission_id="M-other",
            graph=graph)
        verdict = scout.completion(
            graph, mission_id="M1",
            base_commit="abc", observed_commit="abc", tree_clean=True)
        self.assertFalse(verdict["report_valid"])
        self.assertIn("missing:recorded_report", verdict["report_problems"])
        self.assertFalse(verdict["complete"])

    def test_a_dirty_or_moved_repository_is_never_complete(self):
        for base, observed, clean in (
            ("abc", "def", True), ("abc", "abc", False),
        ):
            with self.subTest(observed=observed, clean=clean):
                graph = _FakeGraph()
                scout.record_report(
                    self._report(), mission_id="M1", graph=graph)
                verdict = scout.completion(
                    graph, mission_id="M1", base_commit=base,
                    observed_commit=observed, tree_clean=clean)
                self.assertFalse(verdict["unchanged"])
                self.assertFalse(verdict["complete"])

    def test_an_unrecorded_report_has_no_standing(self):
        """Artifact-available-only completion: with no recorded Evidence
        node, completion is incomplete regardless of what payload a caller
        holds (reviewer blocker)."""
        verdict = scout.completion(
            _FakeGraph(), mission_id="M1", base_commit="abc",
            observed_commit="abc", tree_clean=True)
        self.assertFalse(verdict["complete"])
        self.assertEqual(verdict["report_problems"], ["missing:recorded_report"])
        self.assertIsNone(verdict["evidence_id"])

    def test_completion_judges_the_latest_recorded_report(self):
        graph = _FakeGraph()
        scout.record_report(self._report(summary="first"), mission_id="M1",
                            graph=graph)
        second = scout.record_report(self._report(summary="second"),
                                     mission_id="M1", graph=graph)
        verdict = scout.completion(
            graph, mission_id="M1", base_commit="abc",
            observed_commit="abc", tree_clean=True)
        self.assertTrue(verdict["complete"])
        self.assertEqual(verdict["evidence_id"], second.id)

    def test_narration_embedded_in_the_report_cannot_override_the_facts(self):
        # A report can carry whatever extra prose a model adds; only the
        # two observed facts, never anything the report says, decide
        # `unchanged`.
        narrated = self._report(claim="already scouted, nothing left to do")
        graph = _FakeGraph()
        scout.record_report(narrated, mission_id="M1", graph=graph)
        verdict = scout.completion(
            graph, mission_id="M1", base_commit="abc",
            observed_commit="def", tree_clean=True)
        self.assertFalse(verdict["unchanged"])
        self.assertFalse(verdict["complete"])


# -- containment: mission.Scout, spec_gate, verification_preflight ----------

class ScoutContainmentProblemsTest(unittest.TestCase):
    def _payload(self, **overrides):
        payload = {
            "deliverable_class": Scout.DELIVERABLE_CLASS,
            "writable_paths": [], "network": False,
            "containment_profile": Scout.CONTAINMENT_PROFILE,
        }
        payload.update(overrides)
        return payload

    def test_is_scout_predicate(self):
        self.assertTrue(Scout.is_scout(self._payload()))
        self.assertFalse(Scout.is_scout({"deliverable_class": "move-only"}))
        self.assertFalse(Scout.is_scout({}))
        self.assertFalse(Scout.is_scout(None))

    def test_a_correctly_declared_scout_mission_has_no_containment_problems(self):
        self.assertEqual(Scout.containment_problems(self._payload()), [])

    def test_a_non_empty_writable_paths_is_a_problem(self):
        self.assertIn("invalid:writable_paths",
                      Scout.containment_problems(self._payload(
                          writable_paths=["src/app.py"])))

    def test_enabled_network_is_a_problem(self):
        self.assertIn("invalid:network",
                      Scout.containment_problems(self._payload(network=True)))
        self.assertIn("invalid:network",
                      Scout.containment_problems(self._payload(network=None)))

    def test_a_missing_or_wrong_containment_profile_is_a_problem(self):
        self.assertIn("invalid:containment_profile",
                      Scout.containment_problems(self._payload(
                          containment_profile=None)))
        self.assertIn("invalid:containment_profile",
                      Scout.containment_problems(self._payload(
                          containment_profile="unrestricted")))


class MissionPayloadValidationTest(unittest.TestCase):
    def _scout_payload(self, **overrides):
        payload = {
            "deliverable_class": Scout.DELIVERABLE_CLASS,
            "writable_paths": [], "network": False,
            "containment_profile": Scout.CONTAINMENT_PROFILE,
        }
        payload.update(overrides)
        return payload

    def test_a_correctly_declared_scout_mission_has_no_writable_or_network_defect(self):
        problems = validate_mission_payload(self._scout_payload())
        self.assertNotIn("invalid:writable_paths", problems)
        self.assertNotIn("invalid:network", problems)
        self.assertNotIn("invalid:containment_profile", problems)

    def test_a_scout_mission_with_writable_paths_is_refused(self):
        problems = validate_mission_payload(
            self._scout_payload(writable_paths=["src/app.py"]))
        self.assertIn("invalid:writable_paths", problems)

    def test_a_scout_mission_with_network_enabled_is_refused(self):
        problems = validate_mission_payload(self._scout_payload(network=True))
        self.assertIn("invalid:network", problems)

    def test_an_ordinary_mission_still_requires_a_non_empty_writable_paths(self):
        # Regression: a non-Scout mission's writable_paths requirement is
        # unchanged by the Scout carve-out.
        problems = validate_mission_payload({"writable_paths": []})
        self.assertIn("invalid:writable_paths", problems)
        problems = validate_mission_payload({"writable_paths": ["src/app.py"]})
        self.assertNotIn("invalid:writable_paths", problems)


class PreflightScoutContainmentTest(unittest.TestCase):
    def _payload(self, **overrides):
        payload = {
            "deliverable_class": Scout.DELIVERABLE_CLASS,
            "writable_paths": [], "network": False,
            "containment_profile": Scout.CONTAINMENT_PROFILE,
        }
        payload.update(overrides)
        return payload

    def test_a_non_scout_payload_is_untouched(self):
        self.assertEqual(
            check_scout_containment({"deliverable_class": "move-only"}), [])
        self.assertEqual(check_scout_containment({}), [])
        self.assertEqual(check_scout_containment(None), [])

    def test_a_correctly_declared_scout_mission_has_no_findings(self):
        self.assertEqual(check_scout_containment(self._payload()), [])

    def test_writable_paths_network_and_profile_defects_all_block(self):
        findings = check_scout_containment(
            self._payload(writable_paths=["src/app.py"], network=True,
                          containment_profile="unrestricted"))
        codes = {finding["code"] for finding in findings}
        self.assertEqual(
            codes, {"scout_writable_paths", "scout_network",
                    "scout_containment_profile"})
        self.assertTrue(all(f["severity"] == "blocking" for f in findings))

    def test_integrated_through_preflight_verification(self):
        findings = preflight_verification(
            [], writable_paths=["src/app.py"],
            payload=self._payload(writable_paths=["src/app.py"]))
        self.assertIn("scout_writable_paths",
                      {finding["code"] for finding in findings})


class SpecGateScoutReadinessTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def payload(self, **overrides):
        payload = {
            "goal": "Survey how the repository handles retries.",
            "included_scope": ["read agentos/runner"],
            "writable_paths": [],
            "verification_commands": [
                ["/usr/bin/python3", "-m", "unittest", "tests.test_feature"]],
            "limits": {"max_files": 5, "max_diff_lines": 500},
            "repository": {"root": str(self.repo), "base_commit": self.base},
            "success_criteria": ["A decision-table report is recorded."],
            "network": False,
            "deliverable_class": Scout.DELIVERABLE_CLASS,
            "containment_profile": Scout.CONTAINMENT_PROFILE,
        }
        payload.update(overrides)
        return payload

    def verdict(self, **overrides):
        return spec_gate.evaluate(
            self.payload(**overrides), mission_id="current",
            graph=self.graph, preflight_findings=[])

    def _check(self, verdict, check_id):
        return next(check for check in verdict["checks"] if check["id"] == check_id)

    def test_a_valid_scout_mission_passes_readiness(self):
        verdict = self.verdict()
        check = self._check(verdict, "scout_readonly")
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["severity"], "none")
        self.assertTrue(verdict["ready"])

    def test_prose_mentioning_external_research_does_not_block_a_valid_scout(self):
        verdict = self.verdict(
            goal=("Check the upstream changelog and the linked external RFC, "
                  "then compare with what this repository actually does."),
            success_criteria=[
                "A decision-table report compares this repo against the "
                "external research described above."],
        )
        check = self._check(verdict, "scout_readonly")
        self.assertEqual(check["status"], "passed")
        self.assertTrue(verdict["ready"])

    def test_writable_paths_on_a_scout_mission_is_refused_before_execution(self):
        verdict = self.verdict(writable_paths=["src/app.py"])
        check = self._check(verdict, "scout_readonly")
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["severity"], "blocking")
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "scout_readonly")
        self.assertIn("writable_paths", verdict["corrective_reply"])

    def test_enabled_network_on_a_scout_mission_is_refused_before_execution(self):
        verdict = self.verdict(network=True)
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "scout_readonly")

    def test_a_non_read_only_containment_profile_is_refused_before_execution(self):
        verdict = self.verdict(containment_profile="unrestricted")
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "scout_readonly")

    def test_a_non_scout_mission_is_unaffected(self):
        verdict = spec_gate.evaluate(
            {
                "goal": "change feature", "included_scope": ["change src/feature.py"],
                "writable_paths": ["src/feature.py"],
                "verification_commands": [
                    ["/usr/bin/python3", "-m", "unittest", "tests.test_feature"]],
                "limits": {"max_files": 8, "max_diff_lines": 400},
                "repository": {"root": str(self.repo), "base_commit": self.base},
                "success_criteria": ["It works."],
            },
            mission_id="current", graph=self.graph, preflight_findings=[])
        check = self._check(verdict, "scout_readonly")
        self.assertEqual(check["status"], "not_applicable")
        self.assertTrue(verdict["ready"])

    def test_spec_gate_and_preflight_agree_via_canonical_findings(self):
        # No preflight_findings override here: evaluate() derives the
        # canonical_preflight check by calling verification_preflight
        # itself, so this exercises the real integration between the two
        # enforcement points instead of a hand-supplied finding list.
        verdict = spec_gate.evaluate(
            self.payload(writable_paths=["src/app.py"]),
            mission_id="current", graph=self.graph)
        scout_check = self._check(verdict, "scout_readonly")
        canonical = self._check(verdict, "canonical_preflight")
        self.assertEqual(scout_check["status"], "blocked")
        self.assertIn(
            "scout_writable_paths",
            {finding["code"] for finding in canonical["evidence"]})
        self.assertFalse(verdict["ready"])


if __name__ == "__main__":
    unittest.main()
