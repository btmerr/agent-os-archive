"""Evidence state on review findings and criterion verdicts.

Record shape, surface ordering, the overseer's criterion mapping, the
reviewer-prompt labeling, persistence on the review node, and the web
rendering on the decision card and mission detail.
"""
from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from agentos import overseer
from agentos.manifest import generate_manifest
from agentos.review_evidence import (
    EVIDENCE_SCHEMA, EVIDENCE_STATES, REVIEWER_LABEL_INSTRUCTION,
    build_review_evidence, citations_by_criterion, classify_blocker,
    classify_criterion, classify_finding, evidence_summary_text, ordered,
)

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "agentos/web/app.js").read_text()
CSS = (ROOT / "agentos/web/style.css").read_text()

OBSERVATIONS = [
    {"argv": ["python3", "-m", "unittest", "tests.test_alpha"],
     "exit_code": 0, "timed_out": False},
    {"argv": ["python3", "-m", "unittest", "tests.test_beta"],
     "exit_code": 1, "timed_out": False},
]


class FindingLabelTests(unittest.TestCase):
    def test_checked_label_carries_its_pointer(self):
        row = classify_finding(
            "[checked: tests/test_x.py::test_y fails on base] retry double-counts")
        self.assertEqual(row["state"], "checked")
        self.assertEqual(row["pointer"], "tests/test_x.py::test_y fails on base")
        self.assertEqual(row["text"], "retry double-counts")
        self.assertEqual(row["outcome"], "fail")

    def test_checked_without_pointer_degrades_to_unchecked(self):
        row = classify_finding("[checked] looks wrong to me")
        self.assertEqual(row["state"], "unchecked")
        self.assertIsNone(row["pointer"])
        self.assertEqual(row["text"], "looks wrong to me")

    def test_uncertain_and_unlabeled(self):
        self.assertEqual(classify_finding("[uncertain] maybe a race")["state"],
                         "uncertain")
        self.assertEqual(classify_finding("[Unchecked: x] y")["state"], "unchecked")
        row = classify_finding("agentos/a.py: missing null guard")
        self.assertEqual(row["state"], "unchecked")
        self.assertEqual(row["text"], "agentos/a.py: missing null guard")

    def test_label_is_case_insensitive_and_frontier_tag_survives(self):
        row = classify_finding("[CHECKED: cmd #1] [F-0123456789ab] still present")
        self.assertEqual(row["state"], "checked")
        self.assertIn("[F-0123456789ab]", row["text"])


class CriterionMappingTests(unittest.TestCase):
    def test_references_survive_sanitization_and_keep_canonical_citations(self):
        from agentos.runner.remote import redact_secret_material
        criteria = ["Do not change authorization behavior.", "Other behavior remains intact."]
        self.assertNotEqual(redact_secret_material(criteria[0]), criteria[0])
        entries = json.loads(redact_secret_material(json.dumps([
            {"criterion": "success_criteria.0", "citation": "tests/test_exit.py:12"},
            {"criterion": "success_criteria.1", "citation": "tests/test_other.py:20"}])))
        self.assertEqual(overseer._canonical_reviewed(criteria, entries), criteria)
        self.assertEqual(citations_by_criterion(entries, success_criteria=criteria), {
            criteria[0].casefold(): "tests/test_exit.py:12",
            criteria[1].casefold(): "tests/test_other.py:20"})

    def test_unknown_uncited_ambiguous_and_contradicted_references_fail_closed(self):
        criteria = ["First behavior", "Second behavior"]
        for value, citation in (("success_criteria.2", "p:1"),
                                ("success_criteria.01", "p:1"),
                                ("success_criteria.0", "")):
            self.assertEqual(overseer._canonical_reviewed(criteria, [
                {"criterion": value, "citation": citation}]), [])
        self.assertEqual(overseer._canonical_reviewed(
            ["First behavior", "success_criteria.0"],
            [{"criterion": "success_criteria.0", "citation": "p:1"}]), [])
        self.assertEqual(overseer._canonical_reviewed(criteria, [
            {"criterion": "success_criteria.0", "citation": "p:1"}],
            "success_criteria.0 is unverified"), [])

    def test_named_test_module_run_by_the_harness_is_checked(self):
        row = classify_criterion(
            "tests/test_alpha.py passes", confirmed=True, citation="x",
            observations=OBSERVATIONS)
        self.assertEqual(row["state"], "checked")
        self.assertIn("verification command #1", row["pointer"])
        self.assertIn("PASS", row["pointer"])
        self.assertEqual(row["outcome"], "pass")

    def test_named_module_whose_command_failed_is_a_checked_failure(self):
        row = classify_criterion(
            "tests.test_beta covers the retry", confirmed=True, citation="x",
            observations=OBSERVATIONS)
        self.assertEqual(row["state"], "checked")
        self.assertIn("FAIL", row["pointer"])
        self.assertEqual(row["outcome"], "fail")

    def test_reviewer_confirmation_alone_is_unchecked_with_its_citation(self):
        row = classify_criterion(
            "the button label reads Save", confirmed=True,
            citation="agentos/web/app.js:12", observations=OBSERVATIONS)
        self.assertEqual(row["state"], "unchecked")
        self.assertEqual(row["pointer"], "agentos/web/app.js:12")
        self.assertEqual(row["outcome"], "pass")

    def test_unconfirmed_criterion_is_a_failure(self):
        row = classify_criterion(
            "tests/test_gamma.py passes", confirmed=False, citation=None,
            observations=OBSERVATIONS)
        self.assertEqual(row["state"], "unchecked")
        self.assertFalse(row["confirmed"])
        self.assertEqual(row["outcome"], "fail")

    def test_citations_by_criterion_keeps_only_cited_entries(self):
        cites = citations_by_criterion([
            {"criterion": "A  b", "citation": "p:1"},
            {"criterion": "c", "citation": "  "}, "legacy", 7])
        self.assertEqual(cites, {"a b": "p:1"})


class RecordShapeAndOrderingTests(unittest.TestCase):
    def _record(self):
        return build_review_evidence(
            success_criteria=["tests/test_alpha.py passes",
                              "tests.test_beta covers the retry",
                              "label reads Save", "never confirmed"],
            confirmed_criteria=["tests/test_alpha.py passes",
                                "tests.test_beta covers the retry",
                                "label reads Save"],
            citations={"label reads save": "app.js:12"},
            verification_observations=OBSERVATIONS,
            blockers=["criterion_unverified.4", "score_threshold.scope"],
            findings=["[unchecked] style nit", "[uncertain] maybe a race",
                      "[checked: tests.test_beta exit 1] retry double-counts",
                      "plain judgment"])

    def test_record_is_versioned_and_complete(self):
        record = self._record()
        self.assertEqual(record["schema"], EVIDENCE_SCHEMA)
        self.assertEqual(set(record), {
            "schema", "findings", "criteria", "blockers", "counts",
            "checked_failures"})
        for row in record["findings"]:
            self.assertEqual(set(row), {"text", "state", "pointer", "outcome"})
            self.assertIn(row["state"], EVIDENCE_STATES)
        for row in record["criteria"]:
            self.assertEqual(set(row), {
                "criterion", "state", "pointer", "confirmed", "outcome"})
        self.assertEqual(record["counts"],
                         {"checked": 3, "uncertain": 1, "unchecked": 4})
        self.assertEqual(record["checked_failures"], 2)
        json.dumps(record)

    def test_findings_order_checked_failures_then_uncertain_then_unchecked(self):
        record = self._record()
        self.assertEqual(
            [row["state"] for row in record["findings"]],
            ["checked", "uncertain", "unchecked", "unchecked"])
        self.assertEqual(record["findings"][0]["text"], "retry double-counts")

    def test_criteria_order_puts_checked_passes_last(self):
        record = self._record()
        self.assertEqual(
            [(row["state"], row["outcome"]) for row in record["criteria"]],
            [("checked", "fail"), ("unchecked", "fail"), ("unchecked", "pass"),
             ("checked", "pass")])

    def test_mechanical_blockers_are_checked_with_a_mechanism_pointer(self):
        record = self._record()
        self.assertTrue(all(row["state"] == "checked"
                            for row in record["blockers"]))
        self.assertIn("never confirmed", record["blockers"][0]["pointer"])
        self.assertIn("scorer", record["blockers"][1]["pointer"])
        self.assertEqual(classify_blocker("manifest.x", [])["pointer"],
                         "mechanical gate check")

    def test_reviewer_authored_blockers_follow_their_label(self):
        # Fail-early rule C: a blocker without evidence reads as unchecked.
        self.assertEqual(classify_blocker("vague worry", [])["state"],
                         "unchecked")
        row = classify_blocker("[checked: tests.test_beta exit 1] retry", [])
        self.assertEqual((row["state"], row["pointer"]),
                         ("checked", "tests.test_beta exit 1"))

    def test_ordered_is_input_order_independent(self):
        rows = [{"text": "b", "state": "unchecked", "outcome": "fail"},
                {"text": "a", "state": "checked", "outcome": "fail"},
                {"text": "c", "state": "uncertain", "outcome": "fail"}]
        self.assertEqual([r["text"] for r in ordered(rows)], ["a", "c", "b"])
        self.assertEqual([r["text"] for r in ordered(reversed(rows))],
                         ["a", "c", "b"])

    def test_summary_text(self):
        self.assertIn("2 checked failure(s)",
                      evidence_summary_text(self._record()))
        self.assertEqual(evidence_summary_text(None), "")
        self.assertEqual(evidence_summary_text({"schema": "other"}), "")


try:
    from test_overseer import _StubTransport as _Transport, _real_diff_repo as _repo
except ImportError:  # imported as tests.test_review_evidence by some gates
    from tests.test_overseer import _StubTransport as _Transport, _real_diff_repo as _repo


class OverseerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp, self.repo, self.base, self.head = _repo()
        self.addCleanup(self._tmp.cleanup)
        self.manifest = generate_manifest(self.repo, self.base, self.head)

    def _observations(self):
        binding = {"base_commit": self.base, "head_commit": self.head,
                   "manifest_digest": self.manifest.digest,
                   "manifest": self.manifest.to_dict()}
        return [{**binding, "argv": ["python3", "-m", "unittest", "tests.test_alpha"],
                 "exit_code": 0, "timed_out": False, "duration_ms": 1}]

    def _gate(self, payload, **overrides):
        kwargs = dict(
            mission={"success_criteria": ["tests/test_alpha.py passes",
                                          "label reads Save"]},
            worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, stats={},
            verification_observations=self._observations(),
            manifest=self.manifest.to_dict(),
            manifest_digest=self.manifest.digest,
            review_transports=[_Transport("reviewer", payload)])
        kwargs.update(overrides)
        return overseer.gate(**kwargs)

    def test_reviewer_prompt_asks_for_evidence_labels(self):
        self.assertIn(REVIEWER_LABEL_INSTRUCTION, overseer._ANALYSIS_TEMPLATE.text)
        self.assertEqual(overseer._ANALYSIS_TEMPLATE.version, 6)
        self.assertIn("[checked: <pointer>]", REVIEWER_LABEL_INSTRUCTION)
        self.assertIn("unlabeled finding is recorded as unchecked",
                      REVIEWER_LABEL_INSTRUCTION)

    def test_verdict_carries_evidence_states_with_criterion_mapping(self):
        verdict = self._gate({
            "approve": True, "blockers": [], "notes": "ok",
            "reviewed_criteria": [
                {"criterion": "tests/test_alpha.py passes",
                 "citation": "tests.test_alpha"},
                {"criterion": "label reads Save", "citation": "app.js:12"}]})
        self.assertEqual(verdict.outcome, overseer.GateOutcome.APPROVED)
        evidence = verdict.evidence
        self.assertEqual(evidence["schema"], EVIDENCE_SCHEMA)
        by_text = {row["criterion"]: row for row in evidence["criteria"]}
        alpha = by_text["tests/test_alpha.py passes"]
        self.assertEqual(alpha["state"], "checked")
        self.assertIn("verification command #1", alpha["pointer"])
        save = by_text["label reads Save"]
        self.assertEqual(save["state"], "unchecked")
        self.assertEqual(save["pointer"], "app.js:12")
        self.assertEqual(evidence["blockers"], [])

    def test_unconfirmed_criterion_still_blocks_and_is_recorded_checked(self):
        verdict = self._gate({
            "approve": True, "blockers": [], "notes": "ok",
            "reviewed_criteria": [
                {"criterion": "tests/test_alpha.py passes",
                 "citation": "tests.test_alpha"}]})
        self.assertEqual(verdict.outcome, overseer.GateOutcome.REVIEWER_BLOCKED)
        self.assertIn("criterion_unverified.2", verdict.blockers)
        blocker = verdict.evidence["blockers"][0]
        self.assertEqual(blocker["state"], "checked")
        self.assertIn("label reads Save", blocker["pointer"])
        unconfirmed = [row for row in verdict.evidence["criteria"]
                       if not row["confirmed"]]
        self.assertEqual(unconfirmed[0]["criterion"], "label reads Save")
        self.assertEqual(unconfirmed[0]["outcome"], "fail")

    def test_mechanical_verdicts_carry_no_evidence(self):
        verdict = self._gate({}, review_transports=[])
        self.assertIsNone(verdict.evidence)


_HELPERS = re.search(
    r"const EVIDENCE_RANK = \{.*?\nfunction reviewEvidenceHTML\(evidence\) \{.*?\n\}\n",
    APP, re.S)


def _render(evidence):
    harness = (
        'const esc = (value) => String(value ?? "").replace(/[&<>"\']/g,'
        ' (c) => `&#${c.charCodeAt(0)};`);\n'
        + _HELPERS.group(0)
        + f"process.stdout.write(reviewEvidenceHTML({json.dumps(evidence)}));\n")
    return subprocess.run(["node", "-e", harness], check=True, text=True,
                          capture_output=True).stdout


class WebRenderingTests(unittest.TestCase):
    EVIDENCE = {
        "schema": EVIDENCE_SCHEMA,
        "findings": [
            {"text": "style nit", "state": "unchecked", "pointer": None,
             "outcome": "fail"},
            {"text": "retry double-counts", "state": "checked",
             "pointer": "tests.test_beta exit 1", "outcome": "fail"},
            {"text": "maybe a race", "state": "uncertain", "pointer": None,
             "outcome": "fail"}],
        "criteria": [
            {"criterion": "tests/test_alpha.py passes", "state": "checked",
             "pointer": "verification command #1 (PASS, exit 0): python3 -m unittest tests.test_alpha",
             "confirmed": True, "outcome": "pass"},
            {"criterion": "never confirmed", "state": "unchecked",
             "pointer": None, "confirmed": False, "outcome": "fail"}],
        "blockers": [],
        "counts": {"checked": 2, "uncertain": 1, "unchecked": 2},
        "checked_failures": 1,
    }

    def test_helpers_exist_and_are_wired_to_both_surfaces(self):
        self.assertIsNotNone(_HELPERS)
        self.assertIn('detailRow("review evidence", reviewEvidence)', APP)
        self.assertIn("reviewEvidenceHTML(decision.review_evidence)", APP)
        self.assertEqual(APP.count("reviewEvidenceHTML(view.review.evidence)"), 2)
        for selector in (".evidence-chip.evidence-checked",
                         ".evidence-chip.evidence-uncertain",
                         ".evidence-chip.evidence-unchecked"):
            self.assertIn(selector, CSS)

    def test_render_orders_checked_failures_first_with_chips_and_counts(self):
        html = _render(self.EVIDENCE)
        self.assertIn("1 checked failure · 2 checked · 1 uncertain · 2 unchecked", html)
        order = re.findall(r'evidence-chip evidence-(checked|uncertain|unchecked)', html)
        self.assertEqual(order, ["checked", "uncertain", "unchecked",
                                 "unchecked", "checked"])
        self.assertLess(html.index("retry double-counts"), html.index("maybe a race"))
        self.assertLess(html.index("maybe a race"), html.index("style nit"))
        self.assertIn("tests.test_beta exit 1", html)
        self.assertIn("not confirmed: never confirmed", html)
        self.assertIn("evidence-checked evidence-pass", html)
        self.assertNotIn("<script", html)

    def test_render_escapes_and_ignores_foreign_records(self):
        html = _render({**self.EVIDENCE, "findings": [
            {"text": "<b>x</b>", "state": "weird", "pointer": "<i>",
             "outcome": "fail"}], "criteria": []})
        self.assertNotIn("<b>", html)
        self.assertIn("evidence-unchecked", html)
        self.assertEqual(_render({"schema": "other"}), "")
        self.assertEqual(_render(None), "")


if __name__ == "__main__":
    unittest.main()
