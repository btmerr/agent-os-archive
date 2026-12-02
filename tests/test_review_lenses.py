"""Deterministic fixture coverage for non-binding review lenses.

Hermetic: pure functions over plain data only. No provider transport, no
network, no production graph, no complete-gate run, no discovery, no
supervisor, no browser, no candidate mutation.
"""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from agentos.review_lenses import (
    FRONTIER_SCHEMA,
    LENSES,
    LENSES_BY_ID,
    ConflictingFindingError,
    FrontierHeadBindingError,
    LensContaminationError,
    LensFinding,
    MalformedFindingError,
    MissingDispositionError,
    ProviderIndependenceError,
    ReviewLensError,
    advance_frontier,
    build_finding,
    build_lens_request,
    build_frontier,
    current_blocker_statements,
    dedupe_findings,
    finding_identity,
    frontier_prompt_view,
    infer_changed_surfaces,
    lens_focus_for,
    observed_findings,
    select_current_blockers,
    select_fixture_result,
    select_lenses,
    vendor_of,
)
from agentos import overseer
from agentos.calibration import lens_calibration_report
from agentos.factory_analytics import binding_review_rounds
from agentos.ids import content_digest

ROOT = Path(__file__).resolve().parents[1]


def _mission(**overrides: object) -> dict:
    base = {
        "goal": "Fix the flaky retry timer.",
        "outcome": "Retries back off deterministically.",
        "included_scope": ["retry timer"],
        "excluded_scope": ["unrelated modules"],
        "writable_paths": ["agentos/retry.py"],
        "success_criteria": ["retries never busy-loop"],
        "mission_class": "bugfix",
        "risk_tier": "high",
    }
    base.update(overrides)
    return base


def _evidence(evidence_id: str = "ev-1", kind: str = "diff", content: str = "+ retry backoff") -> dict:
    return {"evidence_id": evidence_id, "kind": kind, "content": content}


def _binding_verdict(*, approve: bool = True, blockers=(), reviewer_engine: str = "codex") -> dict:
    return {"approve": approve, "blockers": list(blockers), "reviewer_engine": reviewer_engine}


def _impact_dossier(
    *, paths=("agentos/principals.py",), consumers=(), tests=("tests/test_auth.py",),
    unsupported=(), truncated=False, base="a" * 40,
) -> dict:
    binding = {"repository_identity": "acme/project", "base_commit": base,
               "tree_digest": "sha256:tree", "manifest_digest": "sha256:manifest"}
    binding["binding_digest"] = content_digest(binding)
    source = {
        "facts": {
            "changed_source_paths": list(paths),
            "affected_source_paths": list(paths) + [item["path"] for item in consumers],
            "consumers": list(consumers),
        },
        "confidence": 1.0, "unsupported_regions": list(unsupported),
        "truncated": truncated,
        "truncation": {"cap": 1 if truncated else 500,
                       "omitted_count": 1 if truncated else 0},
    }
    coverage = {
        "facts": {"affected_tests": list(tests), "covered_source_facts": [],
                  "uncovered_source_facts": []},
        "confidence": 1.0, "unsupported_regions": [], "truncated": False,
        "truncation": {"cap": None, "omitted_count": 0},
    }
    dossier = {
        "format": "agentos-impact-dossier", "format_version": 1,
        "binding": binding,
        "layers": {"source_consumers": source, "test_coverage": coverage,
                   "provenance_impact": {
                       "facts": {}, "confidence": 1.0,
                       "unsupported_regions": [], "truncated": False,
                       "truncation": {"cap": None, "omitted_count": 0}}},
    }
    dossier["dossier_digest"] = content_digest(dossier)
    return {"evidence_id": "evidence-impact-1", "dossier": dossier}


class LensSelectionTest(unittest.TestCase):
    def test_low_risk_selects_no_lens(self):
        self.assertEqual((), select_lenses("low", ["agentos/retry.py"]))

    def test_high_risk_selects_exactly_one_lens(self):
        selected = select_lenses("high", ["agentos/principals.py"])
        self.assertEqual(1, len(selected))

    def test_security_surface_selects_security_lens(self):
        selected = select_lenses("high", ["agentos/principals.py", "agentos/auth_token.py"])
        self.assertEqual(("security_authority_data_flow",), tuple(l.id for l in selected))
        self.assertIn("security", selected[0].risk_surfaces)

    def test_migration_surface_selects_migration_lens(self):
        selected = select_lenses("high", ["agentos/db/migrations/0007_add_column.py"])
        self.assertEqual("migration_reversibility", selected[0].id)

    def test_ui_surface_selects_ui_lens(self):
        selected = select_lenses("high", ["apps/ios/Sources/RetryView.swift"])
        self.assertEqual("ui_device_accessibility", selected[0].id)

    def test_architecture_surface_selects_architecture_lens(self):
        selected = select_lenses("high", ["agentos/graph.py"])
        self.assertEqual("architecture_maintainability", selected[0].id)

    def test_scope_surface_selects_scope_lens(self):
        selected = select_lenses("high", ["agentos/mission.py"])
        self.assertEqual("intent_scope_fidelity", selected[0].id)

    def test_generic_change_falls_back_to_behavioral_outcome(self):
        selected = select_lenses("high", ["agentos/retry.py"])
        self.assertEqual("behavioral_outcome", selected[0].id)

    def test_unrelated_lenses_absent(self):
        selected = select_lenses("high", ["agentos/principals.py"])
        ids = {l.id for l in selected}
        self.assertNotIn("ui_device_accessibility", ids)
        self.assertNotIn("migration_reversibility", ids)

    def test_selection_is_deterministic_across_repeated_calls(self):
        first = select_lenses("high", ["agentos/principals.py", "agentos/graph.py"])
        second = select_lenses("high", ["agentos/principals.py", "agentos/graph.py"])
        self.assertEqual(first, second)
        self.assertEqual([l.id for l in first], [l.id for l in second])

    def test_unknown_risk_tier_rejected(self):
        with self.assertRaises(ReviewLensError):
            select_lenses("medium", ["agentos/retry.py"])

    def test_empty_changed_paths_rejected(self):
        with self.assertRaises(ReviewLensError):
            infer_changed_surfaces([])

    def test_all_six_lenses_are_fixed_and_exhaustive(self):
        self.assertEqual(6, len(LENSES))
        self.assertEqual(
            {
                "intent_scope_fidelity", "behavioral_outcome",
                "architecture_maintainability", "security_authority_data_flow",
                "migration_reversibility", "ui_device_accessibility",
            },
            set(LENSES_BY_ID),
        )

    def test_current_dossier_and_equivalent_path_select_the_same_lens(self):
        repository = {"slug": "acme/project", "base_commit": "a" * 40}
        from_paths = select_lenses("high", ["agentos/principals.py"])
        from_dossier = select_lenses(
            "high", impact_dossier=_impact_dossier(), repository=repository)

        self.assertEqual(tuple(lens.id for lens in from_paths),
                         tuple(lens.id for lens in from_dossier))
        self.assertEqual(from_dossier.source, "impact_dossier")

    def test_selection_explains_inclusion_or_omission_for_every_fixed_lens(self):
        selected = select_lenses(
            "high", impact_dossier=_impact_dossier(),
            repository={"slug": "acme/project", "base_commit": "a" * 40})

        self.assertEqual([item["lens_id"] for item in selected.decisions],
                         [lens.id for lens in LENSES])
        self.assertEqual(sum(item["included"] for item in selected.decisions), 1)
        self.assertTrue(all(item["reason"] for item in selected.decisions))
        security = next(item for item in selected.decisions
                        if item["lens_id"] == "security_authority_data_flow")
        self.assertEqual(security["evidence_references"][0]["exact_ref"],
                         "agentos/principals.py")

    def test_each_dossier_group_maps_to_an_existing_lens_without_a_vote(self):
        cases = (
            (_impact_dossier(paths=("src/plain.py",), consumers=[{
                "path": "src/consumer.py", "relationship_evidence": [{
                    "evidence": "src/consumer.py:1"}]}]),
             "architecture_maintainability"),
            (_impact_dossier(paths=("db/migrations/01.py",)),
             "migration_reversibility"),
            (_impact_dossier(paths=("apps/ios/View.swift",)),
             "ui_device_accessibility"),
            (_impact_dossier(paths=("src/plain.py",), unsupported=[{
                "kind": "dynamic", "evidence": "src/plain.py:4"}]),
             "intent_scope_fidelity"),
            (_impact_dossier(paths=("src/plain.py",)), "behavioral_outcome"),
        )
        repository = {"slug": "acme/project", "base_commit": "a" * 40}
        for dossier, expected in cases:
            with self.subTest(expected=expected):
                selected = select_lenses(
                    "high", impact_dossier=dossier, repository=repository)
                self.assertEqual(selected[0].id, expected)


class LensRequestProjectionTest(unittest.TestCase):
    def test_request_carries_only_mission_evidence_and_lens_identity(self):
        lens = LENSES_BY_ID["behavioral_outcome"]
        request = build_lens_request(lens, _mission(), [_evidence()], [_evidence("ev-2", "test_output", "PASS")])
        self.assertEqual("behavioral_outcome", request["lens_id"])
        self.assertEqual(_mission(), request["mission"])
        self.assertEqual(1, len(request["candidate_evidence"]))
        self.assertEqual(1, len(request["verification_evidence"]))
        self.assertNotIn("executor_prompt", json.dumps(request))

    def test_request_digest_is_deterministic(self):
        lens = LENSES_BY_ID["behavioral_outcome"]
        first = build_lens_request(lens, _mission(), [_evidence()], [])
        second = build_lens_request(lens, _mission(), [_evidence()], [])
        self.assertEqual(first["request_digest"], second["request_digest"])

    def test_executor_prompt_in_mission_is_rejected(self):
        tainted = _mission()
        tainted["executor_prompt"] = "do whatever it takes"
        lens = LENSES_BY_ID["behavioral_outcome"]
        with self.assertRaises(LensContaminationError):
            build_lens_request(lens, tainted, [_evidence()], [])

    def test_executor_reasoning_nested_in_evidence_is_rejected(self):
        lens = LENSES_BY_ID["behavioral_outcome"]
        with self.assertRaises(ReviewLensError):
            build_lens_request(lens, _mission(), [{"evidence_id": "x", "kind": "diff", "content": "ok", "reasoning": "because I said so"}], [])

    def test_mission_missing_required_field_is_rejected(self):
        incomplete = _mission()
        del incomplete["success_criteria"]
        lens = LENSES_BY_ID["behavioral_outcome"]
        with self.assertRaises(ReviewLensError):
            build_lens_request(lens, incomplete, [_evidence()], [])


class FindingTest(unittest.TestCase):
    def test_valid_finding_constructs(self):
        finding = build_finding({
            "lens_id": "security_authority_data_flow", "file": "agentos/principals.py",
            "chunk": "chunk-1", "evidence": "token accepted without scope check",
            "uncertainty": "medium", "classification": "legal_blocker",
        })
        self.assertEqual("legal_blocker", finding.classification)

    def test_missing_anchor_rejected(self):
        with self.assertRaises(ReviewLensError):
            LensFinding(
                lens_id="behavioral_outcome", file="", chunk="chunk-1",
                evidence="e", uncertainty="low", classification="advisory",
            )

    def test_unknown_classification_rejected(self):
        with self.assertRaises(ReviewLensError):
            LensFinding(
                lens_id="behavioral_outcome", file="f", chunk="c",
                evidence="e", uncertainty="low", classification="fatal",
            )

    def test_unknown_uncertainty_rejected(self):
        with self.assertRaises(ReviewLensError):
            LensFinding(
                lens_id="behavioral_outcome", file="f", chunk="c",
                evidence="e", uncertainty="certain", classification="advisory",
            )


class DedupeFindingsTest(unittest.TestCase):
    def test_equivalent_findings_collapse(self):
        a = build_finding({
            "lens_id": "behavioral_outcome", "file": "agentos/retry.py", "chunk": "c1",
            "evidence": "busy loop on failure", "uncertainty": "medium", "classification": "legal_blocker",
        })
        b = build_finding(dict(a.as_dict()))
        deduped = dedupe_findings([a, b])
        self.assertEqual(1, len(deduped))

    def test_conflicting_conclusions_retain_separate_evidence(self):
        a = build_finding({
            "lens_id": "behavioral_outcome", "file": "agentos/retry.py", "chunk": "c1",
            "evidence": "busy loop on failure", "uncertainty": "medium", "classification": "legal_blocker",
        })
        b = build_finding({
            "lens_id": "behavioral_outcome", "file": "agentos/retry.py", "chunk": "c1",
            "evidence": "backoff is bounded correctly", "uncertainty": "low", "classification": "advisory",
        })
        deduped = dedupe_findings([a, b])
        self.assertEqual(2, len(deduped))
        evidences = {f.evidence for f in deduped}
        self.assertEqual({"busy loop on failure", "backoff is bounded correctly"}, evidences)

    def test_dedupe_output_order_independent_of_input_order(self):
        a = build_finding({
            "lens_id": "behavioral_outcome", "file": "agentos/a.py", "chunk": "c1",
            "evidence": "e1", "uncertainty": "low", "classification": "advisory",
        })
        b = build_finding({
            "lens_id": "behavioral_outcome", "file": "agentos/b.py", "chunk": "c1",
            "evidence": "e2", "uncertainty": "low", "classification": "advisory",
        })
        self.assertEqual(dedupe_findings([a, b]), dedupe_findings([b, a]))


class FixtureSelectorTest(unittest.TestCase):
    def test_binding_verdict_preserved_exactly(self):
        binding = _binding_verdict(approve=True, blockers=[], reviewer_engine="codex")
        legal_blocker = build_finding({
            "lens_id": "security_authority_data_flow", "file": "agentos/principals.py",
            "chunk": "c1", "evidence": "looks risky", "uncertainty": "high",
            "classification": "legal_blocker",
        })
        result = select_fixture_result(binding, executor_engine="claude", lens_findings=[legal_blocker])
        self.assertTrue(result.approve)
        self.assertEqual((), result.blockers)

    def test_lens_findings_never_change_approve_or_blockers(self):
        binding = _binding_verdict(approve=False, blockers=["missing test coverage"], reviewer_engine="codex")
        no_findings_result = select_fixture_result(binding, executor_engine="claude", lens_findings=[])
        blocker_finding = build_finding({
            "lens_id": "behavioral_outcome", "file": "f", "chunk": "c",
            "evidence": "e", "uncertainty": "low", "classification": "legal_blocker",
        })
        with_findings_result = select_fixture_result(binding, executor_engine="claude", lens_findings=[blocker_finding])
        self.assertEqual(no_findings_result.approve, with_findings_result.approve)
        self.assertEqual(no_findings_result.blockers, with_findings_result.blockers)
        self.assertEqual(("missing test coverage",), with_findings_result.blockers)

    def test_same_vendor_binding_reviewer_rejected(self):
        binding = _binding_verdict(reviewer_engine="claude-opus")
        with self.assertRaises(ProviderIndependenceError):
            select_fixture_result(binding, executor_engine="claude-sonnet", lens_findings=[])

    def test_non_binding_lens_never_establishes_independence(self):
        # The binding reviewer shares the executor's vendor. A lens finding
        # is present (as if a distinct-vendor lens had run), but the lens
        # is advisory-only and must never be consulted for independence.
        binding = _binding_verdict(reviewer_engine="claude-opus")
        finding = build_finding({
            "lens_id": "behavioral_outcome", "file": "f", "chunk": "c",
            "evidence": "e", "uncertainty": "low", "classification": "advisory",
        })
        with self.assertRaises(ProviderIndependenceError):
            select_fixture_result(binding, executor_engine="claude-sonnet", lens_findings=[finding])

    def test_independent_vendors_pass(self):
        binding = _binding_verdict(reviewer_engine="codex")
        result = select_fixture_result(binding, executor_engine="claude", lens_findings=[])
        self.assertEqual("openai", result.binding_reviewer_vendor)
        self.assertEqual("anthropic", result.executor_vendor)

    def test_vendor_of_unknown_engine_is_its_own_vendor(self):
        self.assertEqual("mystery-engine", vendor_of("mystery-engine"))

    def test_lens_ids_reported_but_not_votes(self):
        finding = build_finding({
            "lens_id": "migration_reversibility", "file": "f", "chunk": "c",
            "evidence": "e", "uncertainty": "low", "classification": "legal_blocker",
        })
        binding = _binding_verdict(approve=True, reviewer_engine="codex")
        result = select_fixture_result(binding, executor_engine="claude", lens_findings=[finding])
        self.assertEqual(("migration_reversibility",), result.lens_ids)
        self.assertTrue(result.approve)


class LowRiskFixtureTest(unittest.TestCase):
    def test_low_risk_fixture_has_no_additional_lens_and_binding_holds(self):
        selected = select_lenses("low", ["agentos/retry.py"])
        self.assertEqual((), selected)
        binding = _binding_verdict(approve=True, reviewer_engine="codex")
        result = select_fixture_result(binding, executor_engine="claude", lens_findings=[])
        self.assertEqual((), result.lens_ids)
        self.assertTrue(result.approve)


class LensCalibrationReportTest(unittest.TestCase):
    def _case(self, cid, *, hidden_verdict, severity="medium", risk_tier="high", split="held_out"):
        return {
            "id": cid, "category": "true_behavioral_defect", "severity": severity,
            "split": split, "risk_tier": risk_tier, "hidden_verdict": hidden_verdict,
            "adjudication_source": "human_owner", "needs_adjudication": False,
        }

    def test_quality_disagreement_latency_cost_and_attention_reported(self):
        cases = [
            self._case("m1:r1:rv1", hidden_verdict="block"),
            self._case("m2:r1:rv1", hidden_verdict="approve"),
            self._case("m3:r1:rv1", hidden_verdict="block"),
        ]
        lens_findings = {
            "m1:r1:rv1": [build_finding({
                "lens_id": "security_authority_data_flow", "file": "f", "chunk": "c",
                "evidence": "unscoped token use", "uncertainty": "high",
                "classification": "legal_blocker",
            })],
            "m2:r1:rv1": [build_finding({
                "lens_id": "security_authority_data_flow", "file": "f", "chunk": "c",
                "evidence": "looks fine", "uncertainty": "low",
                "classification": "advisory",
            })],
            # m3 intentionally uncovered by the lens
        }
        binding_predictions = {
            "m1:r1:rv1": {"approve": False, "blockers": ["unscoped token use"]},
            "m2:r1:rv1": {"approve": True, "blockers": []},
            "m3:r1:rv1": {"approve": False, "blockers": ["something else"]},
        }
        report = lens_calibration_report(
            cases, lens_findings, binding_predictions=binding_predictions,
            lens_id="security_authority_data_flow",
            latency_ms={"m1:r1:rv1": 800.0, "m2:r1:rv1": 400.0},
            cost_usd={"m1:r1:rv1": 0.02, "m2:r1:rv1": 0.01},
        )
        self.assertEqual("security_authority_data_flow", report["lens_id"])
        self.assertEqual(1.0, report["quality"]["precision"])
        # m3 stays uncovered by the lens but still counts toward the golden
        # denominator, so accuracy is 2/3 (m1, m2 correct; m3 unscored).
        self.assertEqual(round(2 / 3, 3), report["quality"]["accuracy"])
        self.assertEqual(0, report["disagreement"]["count_vs_golden"])
        self.assertEqual(2, report["latency"]["covered_cases"])
        self.assertEqual(600.0, report["latency"]["average_ms"])
        self.assertEqual(0.015, report["cost"]["average_usd"])
        self.assertEqual(["m3:r1:rv1"], report["coverage"]["missing_case_ids"])
        # m1's legal_blocker evidence matches a binding blocker verbatim: no
        # novel owner-attention burden from this lens on that case.
        self.assertEqual(0, report["owner_attention_impact"]["novel_legal_blocker_cases"])
        for key in ("rollout", "promotion", "promotion_ready", "ready"):
            self.assertNotIn(key, report)

    def test_novel_legal_blocker_counts_as_owner_attention(self):
        cases = [self._case("m1:r1:rv1", hidden_verdict="block")]
        lens_findings = {
            "m1:r1:rv1": [build_finding({
                "lens_id": "migration_reversibility", "file": "f", "chunk": "c",
                "evidence": "irreversible column drop", "uncertainty": "high",
                "classification": "legal_blocker",
            })],
        }
        binding_predictions = {"m1:r1:rv1": {"approve": False, "blockers": ["unrelated reason"]}}
        report = lens_calibration_report(
            cases, lens_findings, binding_predictions=binding_predictions,
            lens_id="migration_reversibility",
        )
        self.assertEqual(1, report["owner_attention_impact"]["novel_legal_blocker_cases"])
        self.assertEqual(["m1:r1:rv1"], report["owner_attention_impact"]["case_ids"])


# ---------------------------------------------------------------------------
# The cumulative candidate-lineage finding frontier
# ---------------------------------------------------------------------------

HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
HEAD_3 = "3" * 40
HEAD_4 = "4" * 40

SCOPE_BLOCKER = "agentos/principals.py: token accepted without a scope check"
PROOF_BLOCKER = "agentos/retry.py: the new branch has no failing-path proof"
ADVISORY_NOTE = "agentos/retry.py: the helper name reads oddly"


def _observation(**overrides: object) -> dict:
    """One binding legal blocker observed on a security-surface anchor."""
    base = {
        "category": "security",
        "source": "binding_review",
        "file": "agentos/principals.py",
        "chunk": "changed_file",
        "claim": SCOPE_BLOCKER,
        "severity": "high",
        "classification": "legal_blocker",
        "evidence": "line 12 accepts the token before the scope check",
    }
    base.update(overrides)
    return base


def _advisory(**overrides: object) -> dict:
    return _observation(**{
        "category": "behavior", "source": "advisory",
        "file": "agentos/retry.py", "claim": ADVISORY_NOTE,
        "severity": "low", "classification": "advisory",
        "evidence": "naming only", **overrides})


def _round_one(*observed: dict) -> object:
    return advance_frontier(
        candidate_head=HEAD_1, review="review-1",
        observed=list(observed) or [_observation()])


class FindingFrontierTest(unittest.TestCase):
    def test_round_one_records_complete_structured_findings(self):
        frontier = _round_one(_observation(), _advisory())

        self.assertEqual(1, frontier.round)
        self.assertEqual(HEAD_1, frontier.candidate_head)
        payload = frontier.as_dict()
        self.assertEqual(FRONTIER_SCHEMA, payload["schema"])
        self.assertEqual(2, len(payload["findings"]))
        for record in payload["findings"]:
            self.assertEqual(
                sorted(record),
                sorted((
                    "identity", "category", "severity", "classification",
                    "source", "claim", "file", "chunk", "evidence",
                    "first_seen_review", "first_seen_round", "disposition",
                    "superseded_by", "candidate_head")))
            self.assertEqual("newly_discovered", record["disposition"])
            self.assertEqual("review-1", record["first_seen_review"])
            self.assertEqual(1, record["first_seen_round"])
            self.assertEqual(HEAD_1, record["candidate_head"])
            self.assertTrue(record["identity"].startswith("F-"))

    def test_identity_derives_only_from_lineage_stable_material(self):
        first = finding_identity(
            category="security", source="binding_review",
            file="agentos/principals.py", chunk="changed_file",
            claim=SCOPE_BLOCKER)
        reformatted = finding_identity(
            category="security", source="binding_review",
            file="agentos/principals.py", chunk="changed_file",
            claim="  AGENTOS/principals.py:  Token accepted   without a "
                  "scope check ")
        self.assertEqual(first, reformatted)
        self.assertNotEqual(first, finding_identity(
            category="security", source="advisory",
            file="agentos/principals.py", chunk="changed_file",
            claim=SCOPE_BLOCKER))

    def test_unchanged_finding_keeps_its_identity_across_rounds(self):
        first = _round_one()
        identity = first.findings[0].identity

        second = advance_frontier(
            candidate_head=HEAD_2, review="review-2",
            observed=[_observation(evidence="still accepted at line 20")],
            prior=first.as_dict())

        self.assertEqual(2, second.round)
        self.assertEqual((identity,), tuple(f.identity for f in second.findings))
        carried = second.findings[0]
        self.assertEqual("unresolved", carried.disposition)
        self.assertEqual("review-1", carried.first_seen_review)
        self.assertEqual(1, carried.first_seen_round)
        self.assertEqual(HEAD_2, carried.candidate_head)
        self.assertEqual((identity,), tuple(
            f.identity for f in select_current_blockers(second)))

    def test_echoed_identity_tag_keeps_lineage_through_a_reworded_claim(self):
        first = _round_one()
        identity = first.findings[0].identity

        second = advance_frontier(
            candidate_head=HEAD_2, review="review-2",
            observed=observed_findings(
                blockers=[f"[{identity}] completely reworded, same defect"],
                changed_paths=["agentos/principals.py"],
                prior=first.as_dict()),
            prior=first.as_dict())

        self.assertEqual((identity,), tuple(f.identity for f in second.findings))
        self.assertEqual("unresolved", second.findings[0].disposition)
        self.assertEqual(SCOPE_BLOCKER, second.findings[0].claim)

    def test_repeated_observations_collapse_and_input_order_never_matters(self):
        forward = advance_frontier(
            candidate_head=HEAD_1, review="review-1",
            observed=[_observation(), _advisory(), _observation()])
        reversed_input = advance_frontier(
            candidate_head=HEAD_1, review="review-1",
            observed=[_advisory(), _observation(), _observation()])

        self.assertEqual(2, len(forward.findings))
        self.assertEqual(forward.as_dict(), reversed_input.as_dict())

    def test_cleared_finding_leaves_the_blocker_set_and_stays_as_history(self):
        first = _round_one()
        identity = first.findings[0].identity

        second = advance_frontier(
            candidate_head=HEAD_2, review="review-2", observed=[],
            prior=first.as_dict())

        self.assertEqual("cleared", second.by_identity[identity].disposition)
        self.assertEqual((), select_current_blockers(second))
        self.assertEqual((), current_blocker_statements(second))
        self.assertEqual([identity], [f.identity for f in second.findings])

    def test_later_recurrence_keeps_the_identity_and_reads_as_regressed(self):
        first = _round_one()
        identity = first.findings[0].identity
        cleared = advance_frontier(
            candidate_head=HEAD_2, review="review-2", observed=[],
            prior=first.as_dict())

        third = advance_frontier(
            candidate_head=HEAD_3, review="review-3",
            observed=[_observation(evidence="the check came back out")],
            prior=cleared.as_dict())

        regressed = third.by_identity[identity]
        self.assertEqual("regressed", regressed.disposition)
        self.assertEqual(1, regressed.first_seen_round)
        self.assertEqual("review-1", regressed.first_seen_review)
        self.assertEqual((identity,), tuple(
            f.identity for f in select_current_blockers(third)))

    def test_superseded_finding_names_its_replacement_and_never_blocks(self):
        first = _round_one()
        identity = first.findings[0].identity
        replacement = _observation(
            file="agentos/policy.py", category="scope",
            claim="agentos/policy.py: the scope check moved out of authority")
        replacement_identity = finding_identity(
            category="scope", source="binding_review",
            file="agentos/policy.py", chunk="changed_file",
            claim=replacement["claim"])

        second = advance_frontier(
            candidate_head=HEAD_2, review="review-2",
            observed=[
                replacement,
                _observation(disposition="superseded",
                             superseded_by=replacement_identity),
            ],
            prior=first.as_dict())

        self.assertEqual(
            "superseded", second.by_identity[identity].disposition)
        self.assertEqual(
            replacement_identity,
            second.by_identity[identity].superseded_by)
        self.assertEqual((replacement_identity,), tuple(
            f.identity for f in select_current_blockers(second)))

        third = advance_frontier(
            candidate_head=HEAD_3, review="review-3",
            observed=[replacement], prior=second.as_dict())
        self.assertEqual(
            "superseded", third.by_identity[identity].disposition)

    def test_a_newly_discovered_defect_can_still_join_a_later_round(self):
        first = _round_one()
        identity = first.findings[0].identity

        second = advance_frontier(
            candidate_head=HEAD_2, review="review-2",
            observed=observed_findings(
                blockers=[f"[{identity}] unchanged", PROOF_BLOCKER],
                changed_paths=["agentos/principals.py", "agentos/retry.py"],
                prior=first.as_dict()),
            prior=first.as_dict())

        fresh = [f for f in second.findings
                 if f.disposition == "newly_discovered"]
        self.assertEqual(1, len(fresh))
        self.assertEqual(2, fresh[0].first_seen_round)
        self.assertEqual("review-2", fresh[0].first_seen_review)
        self.assertEqual(2, len(select_current_blockers(second)))

    def test_frontier_bound_to_another_candidate_head_fails_closed(self):
        first = _round_one()
        stale = dict(first.findings[0].as_dict())
        stale["candidate_head"] = HEAD_3

        with self.assertRaises(FrontierHeadBindingError):
            build_frontier(round_number=1, candidate_head=HEAD_1,
                           review="review-1", findings=[stale])

        tampered_prior = first.as_dict()
        tampered_prior["candidate_head"] = HEAD_4
        with self.assertRaises(FrontierHeadBindingError):
            advance_frontier(candidate_head=HEAD_2, review="review-2",
                             observed=[], prior=tampered_prior)

    def test_malformed_finding_records_fail_closed(self):
        legal = _round_one().findings[0].as_dict()
        cases = {
            "missing_field": {k: v for k, v in legal.items() if k != "severity"},
            "empty_anchor": dict(legal, file=""),
            "unknown_category": dict(legal, category="vibes"),
            "unknown_severity": dict(legal, severity="catastrophic"),
            "unknown_disposition": dict(legal, disposition="probably_fine"),
            "unknown_source": dict(legal, source="the_executor"),
            "unexpected_field": dict(legal, confidence=0.9),
            "identity_not_derived_from_lineage": dict(
                legal, identity="F-000000000000"),
            "supersede_without_replacement": dict(
                legal, disposition="superseded"),
        }
        for name, record in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(MalformedFindingError):
                    build_frontier(round_number=1, candidate_head=HEAD_1,
                                   review="review-1", findings=[record])

    def test_an_incomplete_set_of_prior_dispositions_fails_closed(self):
        first = _round_one(_observation(), _advisory())
        partial = [dict(first.findings[0].as_dict(),
                        candidate_head=HEAD_2, disposition="unresolved")]

        with self.assertRaises(MissingDispositionError) as caught:
            build_frontier(round_number=2, candidate_head=HEAD_2,
                           review="review-2", findings=partial,
                           prior=first.as_dict())
        self.assertIn("frontier.missing_disposition", str(caught.exception))

    def test_conflicting_duplicate_identities_fail_closed(self):
        legal = _round_one().findings[0].as_dict()

        with self.assertRaises(ConflictingFindingError):
            build_frontier(
                round_number=1, candidate_head=HEAD_1, review="review-1",
                findings=[legal, dict(legal, severity="low")])

        first = _round_one()
        with self.assertRaises(ConflictingFindingError):
            build_frontier(
                round_number=2, candidate_head=HEAD_2, review="review-2",
                findings=[dict(first.findings[0].as_dict(),
                               candidate_head=HEAD_2,
                               disposition="unresolved",
                               first_seen_review="review-2")],
                prior=first.as_dict())

    def test_dispositions_must_agree_with_the_prior_frontier(self):
        first = _round_one()
        carried = dict(first.findings[0].as_dict(), candidate_head=HEAD_2)
        cases = {
            "already_known_cannot_be_new": dict(
                carried, disposition="newly_discovered"),
            "cannot_regress_from_unresolved": dict(
                carried, disposition="regressed"),
        }
        for name, record in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(MalformedFindingError):
                    build_frontier(
                        round_number=2, candidate_head=HEAD_2,
                        review="review-2", findings=[record],
                        prior=first.as_dict())

    def test_round_numbers_are_sequential_and_derived_from_the_prior(self):
        first = _round_one()
        self.assertEqual(1, first.round)
        self.assertEqual(2, advance_frontier(
            candidate_head=HEAD_2, review="review-2", observed=[],
            prior=first.as_dict()).round)
        with self.assertRaises(ReviewLensError):
            build_frontier(round_number=4, candidate_head=HEAD_2,
                           review="review-2",
                           findings=[dict(first.findings[0].as_dict(),
                                          candidate_head=HEAD_2,
                                          disposition="cleared")],
                           prior=first.as_dict())

    def test_only_current_legal_binding_findings_are_selected(self):
        frontier = advance_frontier(
            candidate_head=HEAD_1, review="review-1",
            observed=[
                _observation(),
                _advisory(),
                # An advisory item on the very same anchor as a blocker.
                _observation(source="advisory", classification="advisory",
                             severity="low", claim=SCOPE_BLOCKER + " (advisory)"),
                # A binding-review finding the reviewer did not treat as legal.
                _observation(file="agentos/retry.py", category="behavior",
                             classification="advisory", severity="medium",
                             claim=PROOF_BLOCKER),
            ])

        selected = select_current_blockers(frontier)
        self.assertEqual(1, len(selected))
        self.assertEqual("legal_blocker", selected[0].classification)
        self.assertEqual("binding_review", selected[0].source)
        self.assertEqual(
            (f"[{selected[0].identity}] agentos/principals.py: "
             f"{SCOPE_BLOCKER}",),
            current_blocker_statements(frontier))
        self.assertEqual(
            selected, select_current_blockers(frontier.as_dict()))

    def test_prompt_view_carries_prior_findings_and_the_lens_focus(self):
        first = _round_one(_observation(), _advisory())
        focus = lens_focus_for({"risk_tier": "high"},
                               ["agentos/principals.py"])

        view = frontier_prompt_view(first.as_dict(), lens_focus=focus)

        self.assertIsNone(frontier_prompt_view(None))
        self.assertEqual(1, view["prior_round"])
        self.assertEqual(2, view["next_round"])
        self.assertEqual(HEAD_1, view["prior_candidate_head"])
        self.assertEqual(0, view["omitted_finding_count"])
        self.assertEqual(
            {f.identity for f in first.findings},
            {item["identity"] for item in view["prior_findings"]})
        for item in view["prior_findings"]:
            self.assertEqual("newly_discovered", item["prior_disposition"])
            self.assertEqual("agentos", item["anchor"]["file"].split("/")[0])
        self.assertEqual(
            [f.identity for f in first.current_blockers],
            view["prior_current_blocker_identities"])
        self.assertEqual(["security_authority_data_flow"],
                         [item["lens_id"] for item in view["lens_focus"]])


class RepairRoundReviewPacketTest(unittest.TestCase):
    """The gate's own pure assembly of a repair round, with no transport."""

    MANIFEST = {"entries": [
        {"old_path": None, "new_path": "agentos/principals.py"},
        {"old_path": "agentos/retry.py", "new_path": "agentos/retry.py"},
    ]}

    def _context(self, prior=None, review_id="review-2"):
        return {
            "manifest": self.MANIFEST, "review_id": review_id,
            "prior_frontier": prior,
            "lens_focus": lens_focus_for(
                {"risk_tier": "high"}, ["agentos/principals.py"]),
        }

    def _first_round(self):
        return overseer._round_frontier(
            blockers=[SCOPE_BLOCKER], findings=[ADVISORY_NOTE],
            head_commit=HEAD_1,
            **self._context(prior=None, review_id="review-1"))

    def test_first_round_leaves_the_review_packet_unchanged(self):
        self.assertEqual("", overseer._format_finding_frontier(None))
        self.assertEqual("", overseer._format_finding_frontier({}))
        self.assertEqual({}, overseer._frontier_ref(""))

    def test_a_repair_round_receives_the_prior_frontier_and_lens_focus(self):
        prior = self._first_round()
        focus = lens_focus_for({"risk_tier": "high"}, ["agentos/principals.py"])

        addendum = overseer._format_finding_frontier(
            frontier_prompt_view(prior, lens_focus=focus))

        identities = [record["identity"] for record in prior["findings"]]
        for identity in identities:
            self.assertIn(identity, addendum)
        self.assertIn("round 2", addendum)
        self.assertIn("newly observable defect", addendum)
        self.assertIn("Security / Authority / Data Flow", addendum)
        self.assertIn(
            "review.finding_frontier",
            json.dumps(overseer._frontier_ref(addendum)))

    def test_the_round_frontier_disposes_of_every_prior_finding(self):
        prior = self._first_round()
        self.assertEqual(1, prior["round"])
        self.assertEqual(2, len(prior["findings"]))
        blocker_identity, = prior["current_blocker_identities"]

        second = overseer._round_frontier(
            blockers=[f"[{blocker_identity}] still unscoped", PROOF_BLOCKER],
            findings=[], head_commit=HEAD_2, **self._context(prior=prior))

        self.assertEqual(2, second["round"])
        self.assertEqual(HEAD_2, second["candidate_head"])
        self.assertEqual(HEAD_1, second["prior_candidate_head"])
        dispositions = {record["identity"]: record["disposition"]
                        for record in second["findings"]}
        self.assertEqual(len(prior["findings"]) + 1, len(dispositions))
        self.assertEqual("unresolved", dispositions.pop(blocker_identity))
        self.assertIn("cleared", dispositions.values())
        self.assertIn("newly_discovered", dispositions.values())
        for record in second["findings"]:
            self.assertEqual(HEAD_2, record["candidate_head"])
        self.assertEqual(2, len(second["current_blocker_identities"]))

    def test_a_scorer_threshold_block_is_recorded_as_a_proof_finding(self):
        frontier = overseer._round_frontier(
            blockers=["score_threshold.error_handling"], findings=[],
            head_commit=HEAD_1,
            **self._context(prior=None, review_id="review-1"))
        record, = frontier["findings"]
        self.assertEqual("proof", record["category"])
        self.assertEqual("unanchored", record["file"])
        self.assertEqual("legal_blocker", record["classification"])

    def test_no_named_review_records_no_frontier(self):
        self.assertIsNone(overseer._round_frontier(
            blockers=[SCOPE_BLOCKER], findings=[], head_commit=HEAD_1,
            **self._context(prior=None, review_id=None)))

    def test_the_frontier_never_moves_the_binding_verdict(self):
        prior = self._first_round()
        frontier = overseer._round_frontier(
            blockers=[SCOPE_BLOCKER], findings=[], head_commit=HEAD_2,
            **self._context(prior=prior))

        blocked = overseer.GateVerdict.reviewer_blocked(
            blockers=[SCOPE_BLOCKER], notes="no", reviewer_engine="codex",
            fallback_from=[], finding_frontier=frontier)
        plain = overseer.GateVerdict.reviewer_blocked(
            blockers=[SCOPE_BLOCKER], notes="no", reviewer_engine="codex",
            fallback_from=[])
        self.assertEqual((plain.approve, plain.blockers, plain.outcome),
                         (blocked.approve, blocked.blockers, blocked.outcome))

        approved = overseer.GateVerdict.approved(
            notes="ok", reviewer_engine="codex", fallback_from=[],
            finding_frontier=frontier)
        self.assertTrue(approved.approve)
        self.assertEqual([], approved.blockers)

        # Independence is still decided only between the binding reviewer's
        # vendor and the executor's; a recorded frontier cannot establish it.
        with self.assertRaises(ProviderIndependenceError):
            select_fixture_result(
                {"approve": False, "blockers": list(blocked.blockers),
                 "reviewer_engine": "claude-opus"},
                executor_engine="claude-sonnet")

    def test_only_a_reviewed_verdict_may_carry_a_frontier(self):
        frontier = self._first_round()
        with self.assertRaises(overseer.VerdictInvariantError):
            overseer.GateVerdict(
                approve=False, blockers=[], notes="m", drift_reasons=["x"],
                reviewer_engine=None, fallback_from=[],
                finding_frontier=frontier,
                outcome=overseer.GateOutcome.MECHANICAL_BLOCKED)


class BindingReviewRoundAnalyticsTest(unittest.TestCase):
    def _review_row(self, mission, round_number, *, approve, blockers=(),
                    findings=1):
        frontier = {
            "round": round_number,
            "current_blocker_identities": list(blockers),
            "findings": [{"identity": f"F-{index:012d}"}
                         for index in range(findings)],
        }
        return {"id": f"{mission}-r{round_number}", "mission_id": mission,
                "payload_json": json.dumps({
                    "approve": approve,
                    "outcome": "approved" if approve else "reviewer_blocked",
                    "review_round": round_number,
                    "finding_frontier": frontier})}

    def test_rounds_are_reported_per_mission_and_in_summary(self):
        rows = [
            self._review_row("m1", 1, approve=False, blockers=["F-a"]),
            self._review_row("m1", 2, approve=False, blockers=["F-a", "F-b"],
                             findings=3),
            self._review_row("m1", 3, approve=True, findings=3),
            self._review_row("m2", 1, approve=True),
            {"id": "cp", "mission_id": "m3",
             "payload_json": json.dumps({"checkpoint": True,
                                         "review_round": 9})},
            {"id": "shadow", "mission_id": "m4",
             "payload_json": json.dumps({"shadow": True, "review_round": 9})},
            {"id": "legacy", "mission_id": "m5",
             "payload_json": json.dumps({"approve": True})},
        ]

        report = binding_review_rounds(rows)

        self.assertEqual("binding_review_rounds", report["measure"])
        self.assertEqual(2, report["mission_count"])
        self.assertEqual(["m1", "m2"],
                         [item["mission_id"] for item in report["by_mission"]])
        first = report["by_mission"][0]
        self.assertEqual(3, first["recorded_round_count"])
        self.assertEqual(3, first["max_round"])
        self.assertEqual(2, first["blocked_round_count"])
        self.assertEqual(0, first["current_blocker_count"])
        self.assertEqual(3, first["cumulative_finding_count"])
        summary = report["summary"]
        self.assertEqual(4, summary["recorded_review_count"])
        self.assertEqual(1, summary["unknown_round_review_count"])
        self.assertEqual(1, summary["single_round_mission_count"])
        self.assertEqual(1, summary["repair_round_mission_count"])
        self.assertEqual(3, summary["max_observed_round"])
        self.assertEqual(2.0, summary["mean_observed_rounds"])
        self.assertEqual(2.0, summary["median_observed_rounds"])
        self.assertEqual(binding_review_rounds(rows), report)

    def test_reversing_the_rows_reports_the_same_numbers(self):
        rows = [
            self._review_row("m1", 1, approve=False, blockers=["F-a"]),
            self._review_row("m1", 2, approve=True),
        ]
        self.assertEqual(binding_review_rounds(rows),
                         binding_review_rounds(list(reversed(rows))))

    def test_empty_input_reports_no_rounds(self):
        report = binding_review_rounds([])
        self.assertEqual(0, report["mission_count"])
        self.assertIsNone(report["summary"]["max_observed_round"])
        self.assertIsNone(report["summary"]["median_observed_rounds"])


class GateRegistrationTest(unittest.TestCase):
    def test_registered_exactly_once_in_an_existing_canonical_lane(self):
        manifest = json.loads((ROOT / "tests" / "gate_manifest.json").read_text(encoding="utf-8"))
        lanes = manifest["canonical_lanes"]
        occurrences = [lane for lane in lanes if "test_review_lenses" in lane]
        self.assertEqual(1, len(occurrences), "test_review_lenses must be registered in exactly one lane")
        lane = occurrences[0]
        self.assertGreater(len(lane), 1, "must be appended to an EXISTING lane, not a lane of its own")


class HermeticityTest(unittest.TestCase):
    """Static proof the pure lens module never reaches for a live surface."""

    _BANNED_MARKERS = (
        "import subprocess", "import socket", "import requests",
        "import urllib", "from .git_inspection", "from .oracle",
        "from .supervisor", "from .graph import", "playwright",
        "from .service import", "from .discovery",
    )

    def test_review_lenses_module_has_no_live_surface_imports(self):
        source = (ROOT / "agentos" / "review_lenses.py").read_text(encoding="utf-8")
        for marker in self._BANNED_MARKERS:
            self.assertNotIn(marker, source, f"agentos/review_lenses.py must not reference {marker!r}")


if __name__ == "__main__":
    unittest.main()
