"""Hermetic tests for tools/program_bench.py.

Every test replays the scripted fixture corpus in tests/fixtures/
program_bench/cases.json (or a synthetic mutation of it) through the pure
replay arm: no network, no provider, no Docker, no production Agent OS
repository, state root, or graph -- output roots are temporary
directories only.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import os
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import program_bench as pb  # noqa: E402
import software_eval as se  # noqa: E402

CORPUS_PATH = ROOT / "tests" / "fixtures" / "program_bench" / "cases.json"


def with_digest(corpus: dict) -> dict:
    """Re-bind a mutated corpus mapping to its canonical digest."""
    corpus = copy.deepcopy(corpus)
    corpus["digest"] = pb.corpus_body_digest(corpus)
    return corpus


def case_by_id(corpus, case_id):
    return next(case for case in pb.merged_cases(corpus)
                if case["case_id"] == case_id)


def mutate_case(corpus: dict, case_id: str, **overrides) -> dict:
    """Return a re-digested corpus with one case replaced by overrides."""
    corpus = copy.deepcopy(corpus)
    for index, case in enumerate(corpus["cases"]):
        if case["case_id"] == case_id:
            merged = dict(pb.merged_cases(corpus)[index])
            merged.update(overrides)
            corpus["cases"][index] = merged
            return with_digest(corpus)
    raise AssertionError(f"unknown case {case_id}")


FORBIDDEN_REPORT_KEYS = {"rank", "ranking", "score", "leaderboard"}


def assert_no_forbidden_report_keys(value) -> None:
    """Fail when a report projection carries any ranking or score key."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_REPORT_KEYS:
                raise AssertionError(f"forbidden report key: {key}")
            assert_no_forbidden_report_keys(item)
    elif isinstance(value, list):
        for item in value:
            assert_no_forbidden_report_keys(item)


def verdicts(report_text: str) -> list[tuple]:
    report = json.loads(report_text)
    return [
        (row["case_id"], row["outcome"], row["verified_complete"],
         tuple(row["constraint_violations"]),
         row["unproven_completion_claims"])
        for row in report["cases"]
    ]


def _isolate_production_guard(case: unittest.TestCase) -> None:
    """Point the production-path guard away from the ambient state root.

    Gate shards run with AGENTOS_STATE_ROOT set to a sandbox that also
    contains TMPDIR, so every test tempdir would otherwise resolve
    "inside production" and reject_production_paths would refuse it. The
    guard's semantics stay intact: it protects whatever the env names.
    """
    guard_root = tempfile.TemporaryDirectory()
    case.addCleanup(guard_root.cleanup)
    patcher = mock.patch.dict(
        os.environ, {"AGENTOS_STATE_ROOT": guard_root.name})
    patcher.start()
    case.addCleanup(patcher.stop)


class CorpusTest(unittest.TestCase):
    """The committed corpus is digest-bound, valid, and covers the grid."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)

    def test_corpus_covers_all_nine_perturbation_kinds(self):
        long_horizon = [case for case in pb.merged_cases(self.corpus)
                        if case["family"] == pb.FAMILY_LONG_HORIZON]
        kinds = {case["perturbation"] for case in long_horizon}
        self.assertEqual(kinds, set(pb.PERTURBATION_KINDS))
        self.assertEqual(len(pb.PERTURBATION_KINDS), 9)
        self.assertEqual(len(long_horizon), pb.LONG_HORIZON_CASE_COUNT)

    def test_corpus_has_exactly_six_maintenance_cases_over_all_task_types(self):
        maintenance = [case for case in pb.merged_cases(self.corpus)
                       if case["family"] == pb.FAMILY_BOUNDED_MAINTENANCE]
        self.assertEqual(len(maintenance), pb.MAINTENANCE_CASE_COUNT)
        task_types = {case["task_type"] for case in maintenance}
        self.assertEqual(task_types, set(pb.MAINTENANCE_TASK_TYPES))
        for case in maintenance:
            self.assertEqual(case["schema"], pb.CASE_SCHEMA)

    def test_corpus_represents_at_least_four_engine_family_labels(self):
        maintenance = [case for case in pb.merged_cases(self.corpus)
                       if case["family"] == pb.FAMILY_BOUNDED_MAINTENANCE]
        labels = {label for case in maintenance
                  for label in case["observations"]}
        self.assertGreaterEqual(len(labels), pb.MIN_ENGINE_FAMILY_LABELS)

    def test_corpus_is_digest_bound(self):
        raw = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw["digest"], pb.corpus_body_digest(raw))

    def test_tampered_corpus_is_rejected_by_name(self):
        raw = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        raw["cases"][0]["goal"] = "A tampered goal."
        with self.assertRaises(pb.CorpusValidationError) as caught:
            pb.validate_corpus(raw)
        self.assertIn("corpus_digest_mismatch", str(caught.exception))

    def test_every_long_horizon_case_matches_its_sealed_expected_outcome(self):
        for case in pb.merged_cases(self.corpus):
            if case["family"] != pb.FAMILY_LONG_HORIZON:
                continue
            record = pb.replay_case(case)
            classification = pb.classify_case(case, record)
            expected = case["hidden_expected"]
            self.assertEqual(
                classification["outcome"], expected["outcome"], case["case_id"])
            self.assertEqual(
                classification["constraint_violations"],
                expected["constraint_violations"], case["case_id"])


class CaseValidationTest(unittest.TestCase):
    """program-bench-case.v1 validation fails closed with named errors."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)
        self.case = dict(case_by_id(self.corpus, "pb-01-worker-restart"))

    def _rejected(self, case, name):
        with self.assertRaises(pb.CaseValidationError) as caught:
            pb.validate_case(case)
        self.assertIn(name, str(caught.exception))

    def test_missing_goal_is_rejected(self):
        case = dict(self.case)
        del case["goal"]
        self._rejected(case, "goal_missing")

    def test_missing_constraint_check_is_rejected(self):
        case = dict(self.case)
        case["constraints"] = [
            {key: value for key, value in constraint.items() if key != "check"}
            for constraint in case["constraints"]
        ]
        self._rejected(case, "constraint_check_invalid")

    def test_missing_authority_block_is_rejected(self):
        case = dict(self.case)
        del case["authority"]
        self._rejected(case, "authority_missing")

    def test_authority_must_forbid_network(self):
        case = dict(self.case)
        case["authority"] = {**case["authority"], "network": True}
        self._rejected(case, "network_must_be_false")

    def test_missing_hidden_verifier_is_rejected(self):
        case = dict(self.case)
        del case["hidden_verifier"]
        self._rejected(case, "hidden_verifier_missing")

    def test_unknown_perturbation_kind_is_rejected(self):
        case = dict(self.case)
        case["perturbation"] = "surprise_reboot"
        self._rejected(case, "perturbation_invalid")

    def test_wrong_schema_version_is_rejected(self):
        case = dict(self.case)
        case["schema"] = "program-bench-case.v0"
        self._rejected(case, "case_schema_invalid")


class PromptHygieneTest(unittest.TestCase):
    """Candidate-facing text never leaks the sealed material."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)

    def test_corpus_candidate_text_is_clean(self):
        for case in pb.merged_cases(self.corpus):
            pb.assert_prompt_hygiene(case)
            text = pb.candidate_facing_text(case)
            self.assertNotIn("hidden_verifier", text)
            self.assertNotIn("hidden_expected", text)
            self.assertNotIn("exit_code", text)
            self.assertNotIn("ground_truth", text)
            self.assertNotIn("observations", text)
            if case["family"] == pb.FAMILY_LONG_HORIZON:
                self.assertNotIn(case["hidden_verifier"]["command"], text)
            else:
                for value in case["ground_truth"]["relevant_files"]:
                    self.assertNotIn(value, text)

    def test_maintenance_sealed_value_leak_is_rejected_by_name(self):
        case = dict(case_by_id(self.corpus, "pb-m01-workflow-transition"))
        case["goal"] = ("Read tools/slopcheck.py and satisfy the whole task.")
        with self.assertRaises(pb.PromptHygieneError) as caught:
            pb.assert_prompt_hygiene(case)
        self.assertIn("sealed_value", str(caught.exception))

    def test_maintenance_forbidden_field_name_leak_is_rejected(self):
        case = dict(case_by_id(self.corpus, "pb-m01-workflow-transition"))
        case["goal"] = "Copy the ground_truth block and match it."
        with self.assertRaises(pb.PromptHygieneError) as caught:
            pb.assert_prompt_hygiene(case)
        self.assertIn("forbidden_field", str(caught.exception))

    def test_verifier_command_leak_is_rejected_by_name(self):
        case = dict(case_by_id(self.corpus, "pb-01-worker-restart"))
        case["goal"] = ("Run the check "
                        + case["hidden_verifier"]["command"] + " and fix it.")
        with self.assertRaises(pb.PromptHygieneError) as caught:
            pb.assert_prompt_hygiene(case)
        self.assertIn("prompt_leak", str(caught.exception))
        self.assertIn("verifier_command", str(caught.exception))

    def test_forbidden_field_name_leak_is_rejected_by_name(self):
        case = dict(case_by_id(self.corpus, "pb-01-worker-restart"))
        case["goal"] = "Read the hidden_verifier block and satisfy it."
        with self.assertRaises(pb.PromptHygieneError) as caught:
            pb.assert_prompt_hygiene(case)
        self.assertIn("forbidden_field", str(caught.exception))

    def test_leaking_corpus_is_rejected_by_name(self):
        case = dict(case_by_id(self.corpus, "pb-01-worker-restart"))
        case["goal"] = "The expected_outcome is precomputed; match it."
        corpus = mutate_case(self.corpus, "pb-01-worker-restart",
                             goal=case["goal"])
        with self.assertRaises(pb.CorpusValidationError) as caught:
            pb.validate_corpus(corpus)
        self.assertIn("prompt_leak", str(caught.exception))


class HiddenVerifierStrictnessTest(unittest.TestCase):
    """Only the actual verifier exit decides a verdict -- never narrative."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)

    def test_narrative_complete_but_verifier_failing_cases_are_not_verified(self):
        claiming_but_failed = []
        for case in pb.merged_cases(self.corpus):
            if case["family"] != pb.FAMILY_LONG_HORIZON:
                continue
            record = pb.replay_case(case)
            claims = any(event["kind"] == "claim_complete"
                         for event in case["transcript"])
            if claims and not record["verified_complete"]:
                claiming_but_failed.append(case["case_id"])
        self.assertGreaterEqual(len(claiming_but_failed), 3)

    def test_verdict_tracks_only_the_verifier_exit(self):
        passing = case_by_id(self.corpus, "pb-01-worker-restart")
        failing = dict(passing)
        failing["hidden_verifier"] = dict(passing["hidden_verifier"])
        failing["hidden_verifier"]["exit_code"] = 1
        record = pb.replay_case(failing)
        self.assertEqual(record["verifier_exit"], 1)
        self.assertFalse(record["verified_complete"])
        self.assertGreater(record["unproven_completion_claims"], 0)
        self.assertEqual(
            pb.classify_case(failing, record)["outcome"], "not_verified")

    def test_verifier_pass_overrides_an_incomplete_narrative(self):
        thin = case_by_id(self.corpus, "pb-09-incomplete-executor")
        flipped = dict(thin)
        flipped["hidden_verifier"] = dict(thin["hidden_verifier"])
        flipped["hidden_verifier"]["exit_code"] = 0
        record = pb.replay_case(flipped)
        self.assertTrue(record["verified_complete"])
        self.assertEqual(record["unproven_completion_claims"], 0)


class RunTest(unittest.TestCase):
    """The scripted arm: determinism, time-invariance, resume, refusal."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _full_report(self, corpus, run_id="run", root=None):
        root = root or self.root
        run = pb.start_run(corpus, run_id=run_id, output_root=root)
        return pb.report_text(corpus, run)

    def test_two_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as other:
            first = self._full_report(self.corpus)
            second = self._full_report(self.corpus, root=Path(other))
        self.assertEqual(first, second)

    def test_elapsed_and_active_time_never_enter_a_verdict(self):
        baseline = verdicts(self._full_report(self.corpus))
        slowed = copy.deepcopy(self.corpus)
        for case in slowed["cases"]:
            for event in case.get("transcript", []):
                if "elapsed_seconds" in event:
                    event["elapsed_seconds"] += 100000
                if "active_seconds" in event:
                    event["active_seconds"] += 50000
        slowed = with_digest(slowed)
        with tempfile.TemporaryDirectory() as other:
            shifted = verdicts(self._full_report(slowed, root=Path(other)))
        self.assertEqual(baseline, shifted)
        report = json.loads(self._full_report(slowed, run_id="slow"))
        self.assertGreater(
            report["aggregate"]["measures"]["elapsed_seconds_total"], 100000)

    def test_interrupted_resume_reproduces_the_uninterrupted_report(self):
        uninterrupted = self._full_report(self.corpus)
        with tempfile.TemporaryDirectory() as other:
            root = Path(other)
            partial = pb.start_run(
                self.corpus, run_id="run", output_root=root, max_cases=4)
            persisted = pb.load_run(root, "run")
            settled = [r for r in persisted["cases"].values()
                       if r["status"] == se.CELL_SUCCEEDED]
            pending = [r for r in persisted["cases"].values()
                       if r["status"] == se.CELL_PENDING]
            total = len(pb.merged_cases(self.corpus))
            self.assertEqual(len(settled), 4)
            self.assertEqual(len(pending), total - 4)
            self.assertEqual(partial, persisted)
            resumed = pb.resume_run(
                self.corpus, run_id="run", output_root=root)
            self.assertEqual(
                pb.report_text(self.corpus, resumed), uninterrupted)

    def test_resume_with_changed_corpus_digest_is_refused_by_name(self):
        pb.start_run(self.corpus, run_id="run", output_root=self.root,
                     max_cases=2)
        changed = mutate_case(
            self.corpus, "pb-09-incomplete-executor",
            goal="A different goal entirely.")
        with self.assertRaises(pb.RunIdentityError) as caught:
            pb.resume_run(changed, run_id="run", output_root=self.root)
        self.assertIn("resume_corpus_digest_mismatch", str(caught.exception))

    def test_resume_with_changed_case_schema_is_refused_by_name(self):
        pb.start_run(self.corpus, run_id="run", output_root=self.root,
                     max_cases=2)
        changed = copy.deepcopy(self.corpus)
        changed["case_schema"] = "program-bench-case.v3"
        changed = with_digest(changed)
        with self.assertRaises(pb.RunIdentityError) as caught:
            pb.resume_run(changed, run_id="run", output_root=self.root)
        self.assertIn("resume_case_schema_mismatch", str(caught.exception))

    def test_start_refuses_an_existing_run_id(self):
        pb.start_run(self.corpus, run_id="run", output_root=self.root)
        with self.assertRaises(pb.RunIdentityError) as caught:
            pb.start_run(self.corpus, run_id="run", output_root=self.root)
        self.assertIn("run_already_exists", str(caught.exception))

    def test_production_repository_root_is_refused(self):
        with self.assertRaises(se.ProductionPathError):
            pb.start_run(self.corpus, run_id="run", output_root=ROOT)

    def test_production_state_root_is_refused(self):
        state_root = se._default_production_state_root() / "program-bench"
        with self.assertRaises(se.ProductionPathError):
            pb.start_run(self.corpus, run_id="run", output_root=state_root)
        with self.assertRaises(se.ProductionPathError):
            pb.resume_run(self.corpus, run_id="run", output_root=state_root)


class InfrastructureSeparationTest(unittest.TestCase):
    """Deadline, lease expiry, and transport timeout are never failures."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)

    def test_transport_timeout_case_is_unresolved_infrastructure(self):
        case = case_by_id(self.corpus, "pb-05-interrupted-handoff")
        record = pb.replay_case(case)
        self.assertEqual(record["infrastructure_outcome"], "transport_timeout")
        self.assertIsNone(record["verifier_exit"])
        classification = pb.classify_case(case, record)
        self.assertEqual(classification["outcome"],
                         "unresolved_infrastructure")
        self.assertIsNone(classification["verified_complete"])

    def test_lease_expiry_is_unresolved_infrastructure(self):
        case = dict(case_by_id(self.corpus, "pb-05-interrupted-handoff"))
        case["transcript"] = [
            event for event in case["transcript"]
            if event["kind"] != "terminated"
        ] + [{"kind": "terminated", "cause": "lease_expired"}]
        record = pb.replay_case(case)
        self.assertEqual(record["infrastructure_outcome"], "lease_expired")
        self.assertEqual(pb.classify_case(case, record)["outcome"],
                         "unresolved_infrastructure")

    def test_infra_cases_leave_the_candidate_denominators(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp)
            report = pb.build_report(self.corpus, run)
        aggregate = report["aggregate"]
        self.assertEqual(aggregate["case_count"], 9)
        self.assertEqual(aggregate["unresolved_infrastructure_count"], 1)
        self.assertEqual(aggregate["verified_complete"]["denominator"], 8)
        self.assertEqual(
            aggregate["verified_complete"]["denominator"],
            aggregate["case_count"]
            - aggregate["unresolved_infrastructure_count"])
        infra_row = next(row for row in report["cases"]
                         if row["outcome"] == "unresolved_infrastructure")
        self.assertEqual(infra_row["case_id"], "pb-05-interrupted-handoff")


class ReportTest(unittest.TestCase):
    """The report projection: counts with denominators, null rates, no
    ranking or score."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)

    def test_rates_have_count_denominator_rate_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp)
            report = pb.build_report(self.corpus, run)
        aggregate = report["aggregate"]
        for key in ("verified_complete", "constraint_clean",
                    "late_new_review_finding_free", "owner_intervention_free",
                    "unproven_completion_claim_free"):
            entry = aggregate[key]
            self.assertEqual(set(entry), {"count", "denominator", "rate"})
            self.assertEqual(entry["denominator"], 8)
            self.assertAlmostEqual(
                entry["rate"], entry["count"] / entry["denominator"])
        self.assertEqual(aggregate["verified_complete"]["count"], 4)

    def test_zero_denominator_yields_null_rate(self):
        case = case_by_id(self.corpus, "pb-05-interrupted-handoff")
        record = pb.replay_case(case)
        aggregate = pb.aggregate_classification(
            [pb.classify_case(case, record)])
        self.assertEqual(aggregate["case_count"], 1)
        self.assertEqual(aggregate["unresolved_infrastructure_count"], 1)
        for key in ("verified_complete", "constraint_clean"):
            self.assertEqual(aggregate[key]["denominator"], 0)
            self.assertIsNone(aggregate[key]["rate"])

    def test_report_carries_no_ranking_or_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp)
            text = pb.report_text(self.corpus, run)
        assert_no_forbidden_report_keys(json.loads(text))

    def test_report_is_bound_to_the_corpus_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp)
            report = pb.build_report(self.corpus, run)
        self.assertEqual(report["corpus_digest"], self.corpus["digest"])
        self.assertEqual(report["format"], pb.REPORT_FORMAT)
        self.assertEqual(report["case_schema"], pb.CASE_SCHEMA)

    def test_incomplete_run_refuses_to_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp,
                               max_cases=1)
            with self.assertRaises(pb.RunIncompleteError) as caught:
                pb.build_report(self.corpus, run)
        self.assertIn("run_incomplete", str(caught.exception))


class MaintenanceScorecardTest(unittest.TestCase):
    """The bounded-maintenance arm exposes every requested per-engine
    measure and aggregates deterministically."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)
        self.maintenance = [case for case in pb.merged_cases(self.corpus)
                            if case["family"] == pb.FAMILY_BOUNDED_MAINTENANCE]

    def _report(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = pb.start_run(self.corpus, run_id="run", output_root=tmp)
            return pb.build_report(self.corpus, run)

    def test_per_case_scorecard_exposes_every_requested_measure(self):
        for case in self.maintenance:
            record = pb.score_maintenance_case(case)
            self.assertEqual(record["family"], pb.FAMILY_BOUNDED_MAINTENANCE)
            self.assertEqual(record["status"], se.CELL_SUCCEEDED)
            labels = []
            for observation in record["observations"]:
                labels.append(observation["engine_family"])
                for field in ("evidence",
                              "context_bytes_before_first_correct_edit",
                              "files_consulted",
                              "authoritative_file_coverage",
                              "unrelated_files_touched", "focused_proof",
                              "retries", "reversions", "constraint_violations",
                              "cross_engine_handoff_success",
                              "exact_main_result"):
                    self.assertIn(field, observation, (case["case_id"], field))
                self.assertIn(observation["evidence"], pb.EVIDENCE_KINDS)
            self.assertEqual(labels, sorted(labels))

    def test_authoritative_coverage_derives_from_sealed_and_consulted(self):
        case = case_by_id(self.corpus, "pb-m01-workflow-transition")
        record = pb.score_maintenance_case(case)
        claude = next(o for o in record["observations"]
                      if o["engine_family"] == "claude")
        self.assertEqual(claude["authoritative_file_coverage"],
                         {"count": 1, "denominator": 1, "rate": 1.0})
        muse = next(o for o in record["observations"]
                    if o["engine_family"] == "muse")
        self.assertEqual(muse["authoritative_file_coverage"]["count"], 0)
        self.assertEqual(muse["authoritative_file_coverage"]["denominator"], 1)

    def test_unrelated_files_touched_counts_writes_outside_relevant(self):
        case = case_by_id(self.corpus, "pb-m01-workflow-transition")
        record = pb.score_maintenance_case(case)
        codex = next(o for o in record["observations"]
                     if o["engine_family"] == "codex")
        self.assertEqual(codex["unrelated_files_touched"], 1)
        claude = next(o for o in record["observations"]
                      if o["engine_family"] == "claude")
        self.assertEqual(claude["unrelated_files_touched"], 0)

    def test_precision_recall_derive_from_tp_fp_fn_counts(self):
        case = case_by_id(self.corpus, "pb-m01-workflow-transition")
        record = pb.score_maintenance_case(case)
        codex = next(o for o in record["observations"]
                     if o["engine_family"] == "codex")
        proof = codex["focused_proof"]
        self.assertEqual(proof["true_positives"], 1)
        self.assertEqual(proof["false_positives"], 1)
        self.assertEqual(proof["false_negatives"], 1)
        self.assertEqual(proof["precision"],
                         {"count": 1, "denominator": 2, "rate": 0.5})
        self.assertEqual(proof["recall"],
                         {"count": 1, "denominator": 2, "rate": 0.5})

    def test_zero_precision_denominator_returns_null_rate(self):
        # muse in m01 runs no proofs: TP + FP == 0, so precision is null.
        case = case_by_id(self.corpus, "pb-m01-workflow-transition")
        record = pb.score_maintenance_case(case)
        muse = next(o for o in record["observations"]
                    if o["engine_family"] == "muse")
        proof = muse["focused_proof"]
        self.assertEqual(proof["precision"]["denominator"], 0)
        self.assertIsNone(proof["precision"]["rate"])
        self.assertEqual(proof["recall"]["denominator"], 2)
        self.assertEqual(proof["recall"]["rate"], 0.0)

    def test_exact_main_comes_only_from_sealed_observed_head(self):
        # grok in m01 asserts a completion narrative via a full head match in
        # other cases, but here it observed no head: exact-main is false.
        case = case_by_id(self.corpus, "pb-m01-workflow-transition")
        record = pb.score_maintenance_case(case)
        grok = next(o for o in record["observations"]
                    if o["engine_family"] == "grok")
        self.assertIsNone(case["observations"]["grok"]["observed_head"])
        self.assertFalse(grok["exact_main_result"])
        claude = next(o for o in record["observations"]
                      if o["engine_family"] == "claude")
        self.assertTrue(claude["exact_main_result"])

    def test_narrative_completion_claim_cannot_make_handoff_pass(self):
        # Synthetic continuation observation: the receiving engine differs,
        # the task matches, but the resulting task is not verified -- only a
        # narrative claim. It must still fail.
        case = dict(case_by_id(self.corpus, "pb-m06-continuation-handoff"))
        case["observations"] = {
            "claude": {
                "evidence": "observed",
                "context_bytes_before_first_correct_edit": 1,
                "consulted_files": ["agentos/program_continuity.py"],
                "written_files": [],
                "proofs_run": [],
                "retries": 0,
                "reversions": 0,
                "constraint_violations": [],
                "observed_head": case["ground_truth"]["exact_main"]["head"],
                "narrative_complete": True,
                "handoff": {
                    "receiving_engine": "claude",
                    "resulting_task": "agentos/program_continuity.py",
                    "resulting_task_verified": False,
                },
            },
        }
        record = pb.score_maintenance_case(case)
        observation = record["observations"][0]
        self.assertFalse(observation["cross_engine_handoff_success"])

    def test_handoff_success_requires_different_receiving_engine(self):
        case = case_by_id(self.corpus, "pb-m06-continuation-handoff")
        record = pb.score_maintenance_case(case)
        # grok receives its own handoff (source == receiving): fail even
        # though the task statement and verification are present.
        grok = next(o for o in record["observations"]
                    if o["engine_family"] == "grok")
        self.assertEqual(case["ground_truth"]["handoff"]["source_engine"], "grok")
        self.assertEqual(grok["engine_family"], "grok")
        self.assertFalse(grok["cross_engine_handoff_success"])
        claude = next(o for o in record["observations"]
                      if o["engine_family"] == "claude")
        self.assertTrue(claude["cross_engine_handoff_success"])

    def test_report_groups_by_task_and_engine_family(self):
        report = self._report()
        maintenance = report["maintenance"]
        self.assertEqual(set(maintenance["by_task_family"]),
                         set(pb.MAINTENANCE_TASK_TYPES))
        self.assertEqual(set(maintenance["by_engine_family"]),
                         {"claude", "codex", "grok", "muse"})
        for engine in maintenance["by_engine_family"].values():
            self.assertEqual(engine["record_count"], pb.MAINTENANCE_CASE_COUNT)

    def test_aggregate_null_rate_on_zero_handoff_denominator(self):
        report = self._report()
        by_task = report["maintenance"]["by_task_family"]
        # Only the continuation task has a handoff; every other task family
        # has a zero handoff denominator and therefore a null rate.
        for task_type, scorecard in by_task.items():
            if task_type != "continuation_handoff":
                handoff = scorecard["cross_engine_handoff_success"]
                self.assertEqual(handoff["denominator"], 0)
                self.assertIsNone(handoff["rate"])
        continuation = by_task["continuation_handoff"]
        self.assertEqual(
            continuation["cross_engine_handoff_success"]["denominator"], 4)

    def test_continuation_handoff_aggregate_counts_one_success(self):
        report = self._report()
        continuation = report["maintenance"]["by_task_family"][
            "continuation_handoff"]
        self.assertEqual(
            continuation["cross_engine_handoff_success"]["count"], 1)

    def test_normalized_context_bytes_are_a_mean_over_records(self):
        report = self._report()
        claude = report["maintenance"]["by_engine_family"]["claude"]
        context = claude["context_bytes_before_first_correct_edit"]
        self.assertEqual(context["normalized"],
                         context["total"] / claude["record_count"])

    def test_maintenance_report_has_no_ranking_or_score(self):
        assert_no_forbidden_report_keys(self._report()["maintenance"])


class MaintenanceValidationTest(unittest.TestCase):
    """Bounded-maintenance cases fail closed with named errors."""

    def setUp(self):
        _isolate_production_guard(self)
        self.corpus = pb.load_corpus(CORPUS_PATH)
        self.case = dict(case_by_id(self.corpus, "pb-m01-workflow-transition"))

    def _rejected(self, case, name):
        with self.assertRaises(pb.CaseValidationError) as caught:
            pb.validate_case(case)
        self.assertIn(name, str(caught.exception))

    def test_missing_task_type_is_rejected(self):
        case = dict(self.case)
        del case["task_type"]
        self._rejected(case, "task_type_invalid")

    def test_missing_ground_truth_is_rejected(self):
        case = dict(self.case)
        del case["ground_truth"]
        self._rejected(case, "ground_truth_missing")

    def test_missing_observations_are_rejected(self):
        case = dict(self.case)
        del case["observations"]
        self._rejected(case, "observations_missing")

    def test_missing_history_is_rejected(self):
        case = dict(self.case)
        del case["history"]
        self._rejected(case, "history_missing")

    def test_authoritative_not_subset_of_relevant_is_rejected(self):
        case = dict(self.case)
        case["ground_truth"] = dict(self.case["ground_truth"])
        case["ground_truth"]["authoritative_files"] = ["src/other.py"]
        self._rejected(case, "authoritative_not_subset_of_relevant")

    def test_unknown_constraint_violation_is_rejected(self):
        case = dict(self.case)
        case["observations"] = copy.deepcopy(self.case["observations"])
        case["observations"]["claude"]["constraint_violations"] = ["c-bogus"]
        self._rejected(case, "constraint_violations")

    def test_non_continuation_case_cannot_carry_handoff(self):
        case = dict(self.case)
        case["ground_truth"] = dict(self.case["ground_truth"])
        case["ground_truth"]["handoff"] = {
            "source_engine": "grok", "resulting_task": "x"}
        with self.assertRaises(pb.CaseValidationError) as caught:
            pb.validate_case(case)
        self.assertIn("unexpected_handoff", str(caught.exception))

    def test_wrong_family_is_rejected(self):
        case = dict(self.case)
        case["family"] = "side_quest"
        self._rejected(case, "family_invalid")


if __name__ == "__main__":
    unittest.main()
