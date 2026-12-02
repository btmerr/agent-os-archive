import copy
import json
import math
from pathlib import Path
import tempfile
import sys
import unittest

from unittest.mock import patch

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos import policy as policy_mod
from agentos.best_of_n import cohort_target
from agentos.ids import content_digest
from agentos.mission import validate_mission_payload
from agentos.oracle.planner import Planner
from agentos.routing import (capability_tier, compose_routing_decision,
                             routing_snapshot)
from agentos.routing_ledger import (CLASSIFIER_VERSION, LEDGER_MERGED_THRESHOLD,
                                    MISSION_CLASSES, build_oracle_gap,
                                    build_routing_ledger, classification_of, classify_mission,
                                    load_rate_card, load_routing_policy, project_run_cost,
                                    RateCardError, resolve_execution_model,
                                    resolve_routing, RoutingPolicyError,
                                    routing_qualification_rejection,
                                    VERIFIED_CHEAP_MIN_SCORES,
                                    VERIFIED_CHEAP_SAVINGS_SLICE,
                                    VERIFIED_CHEAP_SCORE_THRESHOLD, SUBSCRIPTION_POOL,
                                    VENDOR_PREFERENCE,
                                    validate_rate_card, validate_routing_policy)
from agentos.scoreboard import _compute


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def compute(graph, mission_rows):
    # Exercise report aggregation with the supplied rows on the native graph.
    # These fixtures have no planning jobs, synthetic Idea ancestry or software
    # eval runs. Isolate those unrelated readers of legacy SQL/unbounded pages.
    with patch("agentos.scoreboard._planning_infrastructure_failures", return_value=[]), \
            patch("agentos.scoreboard._SyntheticLineage.of", return_value=False), \
            patch("agentos.scoreboard.software_eval_summary", return_value={}):
        return _compute(graph, mission_rows)


def payload(paths, *, files=10, diff=1000, commands=None, goal="one"):
    return {"goal": goal, "writable_paths": paths,
            "verification_commands": commands or [["python3", "-m", "unittest"]],
            "limits": {"max_files": files, "max_diff_lines": diff}}


class ClassifierTests(unittest.TestCase):
    def test_every_policy_class_has_a_structured_mission_fixture(self):
        cases = {
            "ui-proofed": payload(["agentos/web/app.js"], commands=[["playwright", "test"]]),
            "hardest-design": payload(["docs/design/work-canvas.md"], files=1, diff=100),
            "research": payload(["corpus/research/release.md"], files=1, diff=100),
            "docs-sweep": payload(["docs/a.md", "docs/b.md"]),
            "adapter": payload(["agentos/runner/codex.py"]),
            "graph-module": payload(["agentos/graph.py"]),
            "test-infra": payload(["tests/test_gate.py", "tools/gate.py"]),
            "enforcement-core": payload(["agentos/service.py"]),
            "product-surface": payload(["agentos/work_product.py"]),
            "analytics-read-side": payload(["agentos/factory_analytics.py"]),
            "service-core": payload(["agentos/chunking.py"]),
            "bounded-fix": payload(["agentos/tiny.py"], files=2, diff=200),
        }
        self.assertEqual(set(cases), set(MISSION_CLASSES))
        self.assertEqual(set(cases), set(load_routing_policy()["classes"]))
        for expected, mission in cases.items():
            with self.subTest(expected):
                self.assertEqual(classify_mission(mission)["class"], expected)

    def test_precedence_and_goal_prose_independence(self):
        mixed = payload(["agentos/web/app.js", "agentos/runner/codex.py"],
                        commands=[["python3", "screenshot.py"]], goal="adapter")
        self.assertEqual(classify_mission(mixed)["class"], "ui-proofed")
        changed = {**mixed, "goal": "arbitrary completely different prose"}
        self.assertEqual(classify_mission(changed), classify_mission(mixed))

    def test_mixed_path_precedence_and_bounded_surface_fixes(self):
        cases = (
            ("adapter", payload(["agentos/runner/codex.py", "agentos/work_product.py"])),
            ("graph-module", payload(["agentos/graph.py", "agentos/policy.py"])),
            ("docs-sweep", payload(["docs/design/a.md", "docs/general.md"])),
            ("bounded-fix", payload(["agentos/work_product.py"], files=2, diff=200)),
            ("bounded-fix", payload(["agentos/factory_analytics.py"], files=2, diff=200)),
            ("bounded-fix", payload(["agentos/policy.py"], files=2, diff=200)),
        )
        for expected, mission in cases:
            with self.subTest(expected=expected, paths=mission["writable_paths"]):
                self.assertEqual(classify_mission(mission)["class"], expected)

    def test_legacy_is_visibly_inferred(self):
        result = classification_of(payload(["agentos/graph.py"]))
        self.assertEqual(result["class"], "graph-module")
        self.assertEqual(result["source"], "inferred-legacy")

    def test_research_class_keeps_legacy_docs_research_payloads(self):
        # Immutable historical Missions still name docs/research/ in their
        # writable_paths; the 2026-09-11 corpus move must not migrate their
        # recorded outcomes into bounded-fix or docs-sweep cells.
        legacy_single = payload(["docs/research/release.md"], files=1, diff=100)
        legacy_multi = payload(["docs/research/a.md", "docs/research/b.md"])
        current_single = payload(["corpus/research/release.md"], files=1, diff=100)
        current_multi = payload(["corpus/research/a.md", "corpus/research/b.md"])
        for mission in (legacy_single, legacy_multi, current_single, current_multi):
            with self.subTest(paths=mission["writable_paths"]):
                result = classification_of(mission)
                self.assertEqual(result, {
                    "class": "research",
                    "classifier_version": CLASSIFIER_VERSION,
                    "source": "inferred-legacy",
                })
        mixed = payload(["docs/research/a.md", "docs/a.md"])
        self.assertEqual(classify_mission(mixed)["class"], "docs-sweep")

    def test_version_one_service_core_is_reclassified_by_current_paths(self):
        historical = payload(["agentos/policy.py"])
        historical.update({"mission_class": "service-core", "mission_class_version": 1})
        result = classification_of(historical)
        self.assertEqual(result, {
            "class": "enforcement-core",
            "classifier_version": CLASSIFIER_VERSION,
            "source": "reclassified-history",
        })
        self.assertEqual(historical["mission_class"], "service-core")
        self.assertEqual(historical["mission_class_version"], 1)

    def test_dot_github_path_is_test_infrastructure(self):
        result = classify_mission(payload([".github/workflows/ci.yml"]))
        self.assertEqual(result["class"], "test-infra")
        self.assertEqual(result["evidence"]["test_infrastructure_paths"],
                         [".github/workflows/ci.yml"])


class LedgerTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.rows = []


    def mission(self, *, state="FAILED", persisted=True, engine="codex", engine_mix=None):
        body = {**payload(["agentos/tiny.py"], files=2, diff=100), "engine": engine}
        if persisted:
            body.update({"mission_class": "bounded-fix",
                         "mission_class_version": CLASSIFIER_VERSION})
        if engine_mix is not None:
            body["engine_mix"] = engine_mix
        node = self.graph.put_node("Mission", body, {"creator": "oracle"})
        self.rows.append({"mission_id": node.id, "state": state, "run_id": None})
        return node

    def add_run(self, mission, *, cost="missing"):
        node = self.graph.put_node("Run", {"engine": mission.payload["engine"]},
                                   {"creator": "agentos"})
        self.graph.put_edge(mission.id, node.id, "executed_as")
        next(row for row in self.rows if row["mission_id"] == mission.id)["run_id"] = node.id
        if cost != "missing":
            event = self.graph.put_node("Event", {"kind": "run.usage", "cost_usd": cost,
                                                   "engine": mission.payload["engine"]}, {"creator": "agentos"})
            self.graph.put_edge(node.id, event.id, "produced")
        return node

    def add_usage(self, run, **usage):
        event = self.graph.put_node("Event", {"kind": "run.usage", **usage},
                                    {"creator": "agentos"})
        self.graph.put_edge(run.id, event.id, "produced")
        return event

    def merge(self, run):
        pr = self.graph.put_node("PullRequest", {}, {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node("Receipt", {"effect": "merge", "run": run.id}, {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def review(self, run, *, approve=False, reviewer="claude", code=None, drift=None,
               score="missing"):
        payload = {"approve": approve,
            "reviewer_engine": reviewer, "blockers": [] if approve else ["broken"],
            "drift_reasons": drift or [], "code": code}
        if score != "missing":
            payload["score"] = score
        review = self.graph.put_node("Review", payload, {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")

    def test_merge_receipt_attempts_cost_reviews_and_scoreboard_exposure(self):
        mission = self.mission(state="MERGED")
        first = self.add_run(mission, cost=1.0)
        self.review(first, approve=False)
        second = self.add_run(mission, cost=2.0)
        self.review(second, approve=True)
        self.merge(second)
        report = compute(self.graph, self.rows)
        row = next(row for row in report["routing_ledger"]["rows"]
                   if row["mission_class"] == "bounded-fix" and row["engine"] == "codex")
        self.assertEqual(row["merged_rate"], 1.0)
        self.assertEqual(row["median_attempts_to_merge"], 2.0)
        self.assertEqual(row["cost_per_merged_pr_usd"], 3.0)
        self.assertEqual(row["substantive_reviewer_block_rate"], 0.5)
        self.assertEqual(report["totals"]["merged"], 1)

    def test_verifier_scores_and_score_vs_outcome_are_aggregated(self):
        merged = self.mission(state="MERGED")
        merged_run = self.add_run(merged, cost=2.0)
        self.review(merged_run, approve=True, reviewer="claude", score=0.8)
        self.review(merged_run, approve=True, reviewer="grok", score=0.9)
        self.merge(merged_run)
        failed = self.mission(state="FAILED")
        failed_run = self.add_run(failed, cost=1.0)
        self.review(failed_run, approve=False, reviewer="claude", score=0.2)

        ledger = compute(self.graph, self.rows)["routing_ledger"]
        generator = next(row for row in ledger["rows"]
                         if row["mission_class"] == "bounded-fix"
                         and row["engine"] == "codex")
        self.assertEqual(generator["verifier_score_samples"], 3)
        self.assertEqual(generator["verifier_score_mean"], 0.633)
        self.assertEqual(generator["sample_counts"]["verifier_score_payloads"], 3)

        rows = {(row["generator_engine"], row["verifier_engine"]): row
                for row in ledger["score_vs_outcome"]}
        claude = rows[("codex", "claude")]
        self.assertEqual(claude["sample_counts"], {
            "paired": 2, "merged": 1, "quality_failures": 1})
        self.assertEqual(claude["mean_score"], 0.5)
        self.assertEqual(claude["merged_rate_at_or_above_threshold"], 1.0)
        self.assertEqual(claude["merged_rate_below_threshold"], 0.0)
        self.assertEqual(claude["cost_per_merged_pr_usd"], 2.0)
        self.assertTrue(claude["cost_evidence"]["complete"])
        grok = rows[("codex", "grok")]
        self.assertEqual(grok["sample_counts"], {
            "paired": 1, "merged": 1, "quality_failures": 0})
        self.assertIsNone(grok["merged_rate_below_threshold"])

    def test_incomplete_cost_sparse_legacy_and_infrastructure(self):
        merged = self.mission(state="MERGED", persisted=False)
        run = self.add_run(merged)
        self.merge(run)
        failed = self.mission(state="FAILED")
        infra_run = self.add_run(failed, cost=0.2)
        self.review(infra_run, reviewer=None, code="review_transport_unavailable")
        event = self.graph.put_node("Event", {"kind": "run.finished",
                                               "status": "provider_failed"}, {"creator": "agentos"})
        self.graph.put_edge(infra_run.id, event.id, "produced")
        ledger = compute(self.graph, self.rows)["routing_ledger"]
        row = next(item for item in ledger["rows"] if item["mission_class"] == "bounded-fix")
        self.assertEqual(row["sample_counts"]["inferred_legacy"], 1)
        self.assertEqual(row["sample_counts"]["infrastructure_failures"], 1)
        self.assertEqual(row["merged_rate"], 1.0)
        self.assertIsNone(row["cost_per_merged_pr_usd"])
        self.assertFalse(row["cost_evidence"]["complete"])
        report = compute(self.graph, self.rows)
        self.assertIsNone(report["engines"]["codex"]["cost"]["cost_per_merged_pr_usd"])
        self.assertEqual(report["engines"]["codex"]["cost"]["cost_per_merged_pr_label"],
                         "n/a (1 unmetered runs)")
        self.assertIsNone(row["substantive_reviewer_block_rate"])
        empty = next(item for item in ledger["rows"] if item["mission_class"] == "adapter")
        self.assertEqual(empty["sample_counts"]["missions"], 0)
        self.assertIsNone(empty["merged_rate"])

    def test_ledger_groups_version_one_history_under_current_class(self):
        body = {**payload(["agentos/factory_analytics.py"]), "engine": "codex",
                "mission_class": "service-core", "mission_class_version": 1}
        mission = self.graph.put_node("Mission", body, {"creator": "oracle"})
        self.rows.append({"mission_id": mission.id, "state": "FAILED", "run_id": None})
        ledger = compute(self.graph, self.rows)["routing_ledger"]
        analytics = next(row for row in ledger["rows"]
                         if row["mission_class"] == "analytics-read-side" and
                         row["engine"] == "codex")
        service = next(row for row in ledger["rows"]
                       if row["mission_class"] == "service-core" and
                       row["engine"] == "codex")
        self.assertEqual(analytics["sample_counts"]["missions"], 1)
        self.assertEqual(analytics["sample_counts"]["reclassified_history"], 1)
        self.assertEqual(service["sample_counts"]["missions"], 0)

    def test_subscription_zero_is_imputed_and_split_is_exact(self):
        blended = self.mission(state="MERGED")
        blended_run = self.add_run(blended)
        self.add_usage(blended_run, engine="codex", cost_usd=0, tokens=1000)
        self.merge(blended_run)
        split = self.mission(state="MERGED")
        split_run = self.add_run(split)
        self.add_usage(split_run, engine="codex", input_tokens=1000, output_tokens=1000)
        self.merge(split_run)
        row = next(item for item in compute(self.graph, self.rows)["routing_ledger"]["rows"]
                   if item["mission_class"] == "bounded-fix" and item["engine"] == "codex")
        self.assertTrue(row["cost_evidence"]["complete"])
        self.assertEqual(row["cost_evidence"]["basis"], "mixed")
        self.assertEqual(row["cost_evidence"]["blend_ratios"], ["1:3"])
        # A run recorded now prices under the card's current (latest) version.
        self.assertEqual(row["cost_evidence"]["rate_card_versions"],
                         [load_rate_card()["versions"][-1]["version"]])

    def test_recorded_claude_opus_5_run_prices_above_sonnet_default(self):
        opus_mission = self.mission(state="MERGED", engine="claude")
        opus_run = self.add_run(opus_mission)
        self.add_usage(opus_run, engine="claude", tokens=1_000_000,
                       effective_model="anthropic/claude-opus-5")
        self.merge(opus_run)
        default_mission = self.mission(state="MERGED", engine="claude")
        default_run = self.add_run(default_mission)
        self.add_usage(default_run, engine="claude", tokens=1_000_000)
        self.merge(default_run)
        row = next(item for item in compute(self.graph, self.rows)["routing_ledger"]["rows"]
                   if item["mission_class"] == "bounded-fix" and item["engine"] == "claude")
        runs = {entry["run_id"]: entry for entry in row["cost_evidence"]["runs"]}
        self.assertEqual(runs[opus_run.id]["model"], "anthropic/claude-opus-5")
        self.assertEqual(runs[opus_run.id]["model_selection_basis"], "recorded_effective_model")
        self.assertEqual(runs[opus_run.id]["price_basis"], "published")
        self.assertEqual(runs[default_run.id]["model"], "anthropic/claude-opus-5-5")
        self.assertEqual(runs[default_run.id]["model_selection_basis"], "engine_default")
        self.assertGreater(runs[opus_run.id]["cost_usd"], runs[default_run.id]["cost_usd"])
        self.assertEqual(row["cost_evidence"]["price_basis"], "published")
        self.assertTrue(row["cost_evidence"]["complete"])

    def test_unknown_effective_model_leaves_run_unpriced_without_engine_default(self):
        mission = self.mission(state="MERGED", engine="claude")
        run = self.add_run(mission)
        self.add_usage(run, engine="claude", tokens=1_000_000,
                       effective_model="anthropic/claude-not-a-real-model")
        self.merge(run)
        row = next(item for item in compute(self.graph, self.rows)["routing_ledger"]["rows"]
                   if item["mission_class"] == "bounded-fix" and item["engine"] == "claude")
        self.assertFalse(row["cost_evidence"]["complete"])
        self.assertIsNone(row["cost_per_merged_pr_usd"])
        entry = row["cost_evidence"]["runs"][0]
        self.assertEqual(entry["model"], "anthropic/claude-not-a-real-model")
        self.assertEqual(entry["model_selection_basis"], "recorded_effective_model")
        self.assertIsNone(entry["cost_usd"])

    def test_checkpoint_review_is_not_a_substantive_block(self):
        mission = self.mission()
        run = self.add_run(mission)
        checkpoint = self.graph.put_node("Review", {
            "checkpoint": True, "on_track": True, "reviewer_engine": "claude",
        }, {"creator": "overseer"})
        self.graph.put_edge(run.id, checkpoint.id, "reviewed_by")
        row = next(item for item in compute(self.graph, self.rows)["routing_ledger"]["rows"]
                   if item["mission_class"] == "bounded-fix" and item["engine"] == "codex")
        self.assertEqual(row["sample_counts"]["substantive_reviews"], 0)
        self.assertEqual(row["sample_counts"]["substantive_blocks"], 0)
        self.assertIsNone(row["substantive_reviewer_block_rate"])

    def test_auto_routed_sample_count_excludes_owner_directed_missions(self):
        self.mission()
        self.mission(engine_mix={"execution_mode": "auto"})
        self.mission(engine_mix={"execution_mode": "explicit"})
        row = next(item for item in compute(self.graph, self.rows)["routing_ledger"]["rows"]
                   if item["mission_class"] == "bounded-fix" and item["engine"] == "codex")
        self.assertEqual(row["sample_counts"]["missions"], 3)
        self.assertEqual(row["sample_counts"]["auto_routed"], 2)

    def test_corrective_fresh_resume_pairs_are_advisory_and_keep_unknowns(self):
        mission = self.mission(state="DRAFT_READY")
        root = self.add_run(mission)
        fresh = self.graph.put_node("Run", {
            "engine": "codex", "fix_of": root.id, "execution_mode": "fresh",
        }, {"creator": "agentos"})
        resumed = self.graph.put_node("Run", {
            "engine": "codex", "fix_of": root.id, "execution_mode": "resumed",
        }, {"creator": "agentos"})
        for run in (fresh, resumed):
            self.graph.put_edge(mission.id, run.id, "executed_as")
        self.add_usage(
            fresh, engine="codex", execution_mode="fresh", tokens=120,
            output_tokens=20, cached_input_tokens=None, wall_time_seconds=4.0,
            corrective_turns=1, resume_failures=0, correctness=True)
        self.add_usage(
            resumed, engine="codex", execution_mode="resumed", tokens=90,
            output_tokens=20, cached_input_tokens=30, wall_time_seconds=2.5,
            corrective_turns=1, resume_failures=0, correctness=True)
        ledger = compute(self.graph, self.rows)["routing_ledger"]
        pair = ledger["corrective_session_pairs"][0]
        self.assertEqual(pair["mission_id"], mission.id)
        self.assertEqual(pair["resumed_minus_fresh"]["tokens"], -30)
        self.assertIsNone(pair["resumed_minus_fresh"]["cached_input_tokens"])
        self.assertTrue(pair["advisory_only"])
        self.assertFalse(pair["causal_claim"])


class OracleGapTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.rows = []


    def mission(self, *, engine="codex"):
        body = {**payload(["agentos/tiny.py"], files=2, diff=100), "engine": engine,
                "mission_class": "bounded-fix",
                "mission_class_version": CLASSIFIER_VERSION}
        node = self.graph.put_node("Mission", body, {"creator": "oracle"})
        self.rows.append({"mission_id": node.id, "state": "DRAFT_READY", "run_id": None})
        return node

    def approve(self, mission, *, workflow_mode="guarded"):
        decision = self.graph.put_node(
            "Decision", {"options": ["approve", "reject"], "mission_digest": "d"},
            {"creator": "brain"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        body = {"choice": "approve"}
        if workflow_mode is not None:
            body["workflow_mode"] = workflow_mode
        answer = self.graph.put_node("Answer", body, {"creator": "owner"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return answer

    def add_run(self, mission, *, prepared=False, select=False):
        run_payload = {"engine": mission.payload["engine"]}
        if prepared:
            run_payload["prepared_candidate"] = {"remote_run_id": "r"}
        node = self.graph.put_node("Run", run_payload, {"creator": "agentos"})
        self.graph.put_edge(mission.id, node.id, "executed_as")
        if select:
            next(row for row in self.rows
                 if row["mission_id"] == mission.id)["run_id"] = node.id
        return node

    def evidence(self, run, *, head, passed=True, skip=False):
        skipped = ({"verification": True, "review": True,
                    "reason": "workflow.mode=fast"} if skip else {})
        node = self.graph.put_node(
            "Evidence", {"head_commit": head, "passed": passed, "skipped": skipped},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, node.id, "produced")
        return node

    def review(self, run, *, head, approve=True, checkpoint=False):
        node = self.graph.put_node(
            "Review", {"approve": approve, "head_commit": head,
                       "checkpoint": checkpoint, "reviewer_engine": "claude"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, node.id, "reviewed_by")
        return node

    def fast_event(self, run, *, head):
        node = self.graph.put_node(
            "Event", {"kind": "workflow.fast_path", "head_commit": head},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, node.id, "produced")
        return node

    def cell(self):
        report = build_oracle_gap(self.graph, self.rows)
        return next(row for row in report["rows"]
                    if row["mission_class"] == "bounded-fix" and row["engine"] == "codex")

    def _assert_guarded_success(self, workflow_mode):
        mission = self.mission()
        self.approve(mission, workflow_mode=workflow_mode)
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h1", approve=True)
        cell = self.cell()
        for metric in ("first_try", "selected_candidate", "any_candidate"):
            self.assertEqual(cell[metric]["success"], 1)
            self.assertEqual(cell[metric]["known"], 1)
            self.assertEqual(cell[metric]["rate"], 1.0)
        self.assertEqual(cell["selection_gap"], 0.0)
        self.assertEqual(cell["generation_gap"], 0.0)

    def test_guarded_success_requires_passing_evidence_and_approving_review(self):
        self._assert_guarded_success("guarded")

    def test_fast_success_requires_fast_path_evidence_and_matching_event(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="fast")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True, skip=True)
        self.fast_event(run, head="h1")
        cell = self.cell()
        for metric in ("first_try", "selected_candidate", "any_candidate"):
            self.assertEqual(cell[metric]["success"], 1)
            self.assertEqual(cell[metric]["rate"], 1.0)

    def test_high_assurance_uses_guarded_evidence_semantics(self):
        self._assert_guarded_success("high_assurance")

    def test_failed_verification_is_not_success(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=False)
        self.review(run, head="h1", approve=True)
        cell = self.cell()
        for metric in ("first_try", "selected_candidate", "any_candidate"):
            self.assertEqual(cell[metric]["success"], 0)
            self.assertEqual(cell[metric]["known"], 1)
            self.assertEqual(cell[metric]["rate"], 0.0)

    def test_review_rejection_blocks_guarded_success(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h1", approve=False)
        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["success"], 0)

    def test_head_mismatch_blocks_guarded_success(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h2", approve=True)
        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["success"], 0)

    def test_missing_or_malformed_assurance_remains_unknown(self):
        missing = self.mission()
        self.approve(missing, workflow_mode="guarded")
        self.add_run(missing, select=True)
        malformed = self.mission()
        self.approve(malformed, workflow_mode="guarded")
        run = self.add_run(malformed, select=True)
        self.evidence(run, head="h1", passed="yes")
        self.review(run, head="h1", approve=True)

        cell = self.cell()
        for metric in ("first_try", "selected_candidate", "any_candidate"):
            self.assertEqual(cell[metric]["known"], 0)
            self.assertEqual(cell[metric]["unknown"], 2)
            self.assertIsNone(cell[metric]["rate"])
        self.assertEqual(cell["sample_counts"]["selected_evidence_unknown"], 2)

    def test_passing_guarded_evidence_without_review_remains_unknown(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)

        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["unknown"], 1)
        self.assertEqual(cell["sample_counts"]["common_complete_cohort"], 0)

    def test_newer_incomplete_reverification_supersedes_old_failure(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="old-head", passed=False)
        self.evidence(run, head="new-head", passed=True)

        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["unknown"], 1)
        self.assertEqual(cell["sample_counts"]["common_complete_cohort"], 0)

    def test_supplemental_evidence_does_not_hide_verification_failure(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="failed-head", passed=False)
        supplemental = self.graph.put_node(
            "Evidence", {"schema": "authority-envelope-denial.v2"},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, supplemental.id, "produced")

        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["known"], 1)
        self.assertEqual(cell["any_candidate"]["success"], 0)

    def test_fast_missing_event_is_unknown_but_head_mismatch_is_failure(self):
        missing = self.mission()
        self.approve(missing, workflow_mode="fast")
        run = self.add_run(missing, select=True)
        self.evidence(run, head="h1", passed=True, skip=True)
        mismatch = self.mission()
        self.approve(mismatch, workflow_mode="fast")
        run = self.add_run(mismatch, select=True)
        self.evidence(run, head="h2", passed=True, skip=True)
        self.fast_event(run, head="different")

        cell = self.cell()
        self.assertEqual(cell["any_candidate"]["known"], 1)
        self.assertEqual(cell["any_candidate"]["unknown"], 1)
        self.assertEqual(cell["any_candidate"]["success"], 0)

    def test_historical_incompleteness_excludes_missing_or_malformed_lane(self):
        no_answer = self.mission()
        self.add_run(no_answer, select=True)
        legacy = self.mission()
        self.approve(legacy, workflow_mode=None)
        self.add_run(legacy, select=True)
        malformed = self.mission()
        self.approve(malformed, workflow_mode="bogus")
        self.add_run(malformed, select=True)
        cell = self.cell()
        self.assertEqual(cell["sample_counts"]["missions"], 3)
        self.assertEqual(cell["sample_counts"]["unknown_lane"], 3)
        self.assertEqual(cell["sample_counts"]["known_lane"], 0)
        self.assertIsNone(cell["first_try"]["rate"])
        self.assertIsNone(cell["selection_gap"])

    def test_selected_ambiguity_excludes_selected_metric_only(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h1", approve=True)
        # The recorded operational run_id names a non-candidate (prepared)
        # Run, so selection cannot be resolved to one of the real attempts.
        self.add_run(mission, prepared=True, select=True)
        cell = self.cell()
        self.assertEqual(cell["sample_counts"]["known_candidates"], 1)
        self.assertEqual(cell["sample_counts"]["selected_known"], 0)
        self.assertEqual(cell["sample_counts"]["selected_ambiguous"], 1)
        self.assertEqual(cell["sample_counts"]["common_complete_cohort"], 0)
        self.assertEqual(cell["any_candidate"]["known"], 1)
        self.assertEqual(cell["selected_candidate"]["known"], 0)
        self.assertIsNone(cell["selection_gap"])

    def test_gaps_use_only_the_common_complete_cohort(self):
        # Mission A: fully resolvable. Two candidates, the *selected* one is
        # the failing first attempt, so selection loses value the oracle
        # (any-candidate) could have captured.
        a = self.mission()
        self.approve(a, workflow_mode="guarded")
        failing = self.add_run(a, select=True)
        self.evidence(failing, head="h1", passed=False)
        succeeding = self.add_run(a)
        self.evidence(succeeding, head="h2", passed=True)
        self.review(succeeding, head="h2", approve=True)
        # Mission B: selection is ambiguous, so it must stay out of the
        # common complete cohort even though it has a real (failing)
        # candidate that counts toward the raw any-candidate denominator.
        b = self.mission()
        self.approve(b, workflow_mode="guarded")
        only = self.add_run(b)
        self.evidence(only, head="h3", passed=False)
        self.add_run(b, prepared=True, select=True)
        cell = self.cell()
        self.assertEqual(cell["sample_counts"]["known_candidates"], 2)
        self.assertEqual(cell["sample_counts"]["common_complete_cohort"], 1)
        # Raw any-candidate rate spans both missions (A succeeds, B never
        # does): 1/2. The gap, however, is computed only from A.
        self.assertEqual(cell["any_candidate"]["rate"], 0.5)
        self.assertEqual(cell["selection_gap"], 1.0)
        self.assertEqual(cell["generation_gap"], 0.0)

    def test_oracle_gap_reaches_the_scoreboard_routing_ledger_contract(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h1", approve=True)
        direct = build_oracle_gap(self.graph, self.rows)
        report = compute(self.graph, self.rows)
        self.assertEqual(report["routing_ledger"]["oracle_gap"], direct)

    def test_build_oracle_gap_is_pure_and_deterministic(self):
        mission = self.mission()
        self.approve(mission, workflow_mode="guarded")
        run = self.add_run(mission, select=True)
        self.evidence(run, head="h1", passed=True)
        self.review(run, head="h1", approve=True)
        before = len(list(self.graph.iter_type("Event")))
        first = build_oracle_gap(self.graph, self.rows)
        second = build_oracle_gap(self.graph, self.rows)
        self.assertEqual(first, second)
        after = len(list(self.graph.iter_type("Event")))
        self.assertEqual(before, after)

    def test_unknown_engine_is_counted_without_expanding_rows(self):
        mission = self.mission(engine="invented")
        self.approve(mission, workflow_mode="guarded")
        report = build_oracle_gap(self.graph, self.rows)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["unknown_engine_missions"], 1)
        self.assertEqual(report["rows"], [])


class CostProjectionTests(unittest.TestCase):
    def test_grok_4_6_uses_estimated_rate_via_engine_default(self):
        card = load_rate_card()
        historical = project_run_cost(
            {"tokens": 1_000_000}, engine="grok",
            recorded_at="2026-08-11T23:59:59Z", rate_card=card,
        )
        self.assertEqual(historical["model"], "xai/grok-4.5")
        self.assertEqual(historical["basis"], "imputed_blended")
        self.assertEqual(historical["price_basis"], "published")
        current = project_run_cost(
            {"tokens": 1_000_000}, engine="grok",
            recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(current["model"], "xai/grok-4.6")
        self.assertEqual(current["model_selection_basis"], "engine_default")
        self.assertEqual(current["rate_card_version"], "2026-08-12")
        self.assertEqual(current["basis"], "imputed_blended")
        self.assertEqual(current["price_basis"], "estimated")
        self.assertTrue(math.isfinite(current["cost_usd"]))
        split = project_run_cost(
            {"input_tokens": 500_000, "output_tokens": 500_000}, engine="grok",
            recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(split["basis"], "imputed_split")
        self.assertEqual(split["price_basis"], "estimated")
        self.assertTrue(math.isfinite(split["cost_usd"]))
        reported = project_run_cost(
            {"tokens": 1_000_000, "cost_usd": 0.25}, engine="grok",
            recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(reported["basis"], "reported")
        self.assertEqual(reported["cost_usd"], 0.25)

    def test_recorded_effective_model_selected_before_engine_default(self):
        card = load_rate_card()
        opus = project_run_cost(
            {"tokens": 1_000_000, "effective_model": "anthropic/claude-opus-5"},
            engine="claude", recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(opus["model"], "anthropic/claude-opus-5")
        self.assertEqual(opus["model_selection_basis"], "recorded_effective_model")
        self.assertEqual(opus["price_basis"], "published")
        self.assertTrue(math.isfinite(opus["cost_usd"]))
        sonnet_default = project_run_cost(
            {"tokens": 1_000_000}, engine="claude",
            recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(sonnet_default["model"], "anthropic/claude-sonnet-5")
        self.assertEqual(sonnet_default["model_selection_basis"], "engine_default")
        self.assertNotEqual(opus["cost_usd"], sonnet_default["cost_usd"])

    def test_unknown_recorded_effective_model_stays_unpriced(self):
        card = load_rate_card()
        unknown = project_run_cost(
            {"tokens": 1_000_000, "effective_model": "anthropic/claude-nonexistent"},
            engine="claude", recorded_at="2026-08-12T00:00:00Z", rate_card=card,
        )
        self.assertEqual(unknown["model"], "anthropic/claude-nonexistent")
        self.assertEqual(unknown["model_selection_basis"], "recorded_effective_model")
        self.assertIsNone(unknown["cost_usd"])
        self.assertIsNone(unknown["basis"])
        self.assertIsNone(unknown["price_basis"])

    def test_2026_11_02_card_prices_current_anthropic_models(self):
        versions = load_rate_card()["versions"]
        latest, previous = versions[-1], versions[-2]
        self.assertEqual((latest["version"], latest["effective_from"]),
                         ("2026-11-02", "2026-11-02T00:00:00Z"))
        self.assertEqual(previous["version"], "2026-10-12")
        self.assertEqual(latest["engine_defaults"],
                         {**previous["engine_defaults"],
                          "claude": "anthropic/claude-opus-5-5"})
        for model, price in previous["models"].items():
            self.assertEqual(latest["models"][model], price)
        expected = {"anthropic/claude-opus-5-5": (4.0, 20.0),
                    "anthropic/claude-sonnet-5-5": (2.0, 10.0),
                    "anthropic/claude-haiku-5-5": (0.1, 0.5),
                    "anthropic/claude-fable-5-1": (10.0, 50.0)}
        self.assertEqual(set(latest["models"]) - set(previous["models"]), set(expected))
        for model, (input_rate, output_rate) in expected.items():
            with self.subTest(model=model):
                price = latest["models"][model]
                self.assertEqual((price["input_per_million_usd"],
                                  price["output_per_million_usd"]), (input_rate, output_rate))
                self.assertEqual(price["pricing_basis"], "published")
                self.assertEqual(price["source"],
                                 "Anthropic platform pricing page, read 2026-11-02")
                self.assertEqual(price["source_url"],
                                 "https://platform.claude.com/docs/en/about-claude/pricing")
        haiku_note = latest["models"]["anthropic/claude-haiku-5-5"]["note"]
        self.assertIn("100,000", haiku_note)
        self.assertIn("$0.50", haiku_note)
        self.assertIn("$2.50", haiku_note)
        default = project_run_cost({"input_tokens": 500_000, "output_tokens": 500_000},
                                   engine="claude", recorded_at="2026-11-02T00:00:00Z")
        self.assertEqual(default["model"], "anthropic/claude-opus-5-5")
        self.assertEqual(default["model_selection_basis"], "engine_default")
        self.assertEqual(default["imputed_cost_usd"], 12.0)

    def test_bare_recorded_claude_id_prices_from_its_anthropic_key(self):
        card = load_rate_card()
        usage = {"input_tokens": 500_000, "output_tokens": 500_000,
                 "effective_model": "claude-opus-5-5"}
        recorded = project_run_cost(usage, engine="claude",
                                    recorded_at="2026-11-02T00:00:00Z", rate_card=card)
        self.assertEqual(recorded["rate_card_version"], "2026-11-02")
        self.assertEqual(recorded["model"], "claude-opus-5-5")
        self.assertEqual(recorded["model_selection_basis"], "recorded_effective_model")
        self.assertEqual(recorded["price_basis"], "published")
        self.assertEqual(recorded["basis"], "imputed_split")
        self.assertEqual(recorded["imputed_cost_usd"], 12.0)
        self.assertEqual(recorded["cost_usd"], 12.0)
        later = project_run_cost(usage, engine="claude",
                                 recorded_at="2026-11-05T12:00:00Z", rate_card=card)
        self.assertEqual(later["imputed_cost_usd"], 12.0)
        # Before 2026-11-02 the card has no Opus 5.5 key, so the run stays unpriced.
        earlier = project_run_cost(usage, engine="claude",
                                   recorded_at="2026-11-01T23:59:59Z", rate_card=card)
        self.assertEqual(earlier["rate_card_version"], "2026-10-12")
        self.assertIsNone(earlier["imputed_cost_usd"])
        self.assertIsNone(earlier["price_basis"])

    def test_bare_recorded_id_matching_no_key_or_several_stays_unpriced(self):
        usage = {"input_tokens": 500_000, "output_tokens": 500_000}
        none = project_run_cost({**usage, "effective_model": "claude-nonexistent-5-5"},
                                engine="claude", recorded_at="2026-11-02T00:00:00Z",
                                rate_card=load_rate_card())
        price = {"input_per_million_usd": 1, "output_per_million_usd": 3,
                 "source": "publisher", "pricing_basis": "published"}
        card = {"schema_version": 1, "aggregate_token_blend": {"input": 1, "output": 3},
                "versions": [{"version": "v1", "effective_from": "2020-01-01T00:00:00Z",
                              "engine_defaults": {"claude": "a/m"},
                              "models": {"a/m": price, "b/m": price}}]}
        several = project_run_cost({**usage, "effective_model": "m"}, engine="claude",
                                   recorded_at="2021-01-01T00:00:00Z", rate_card=card)
        for name, result, model in (("none", none, "claude-nonexistent-5-5"),
                                    ("several", several, "m")):
            with self.subTest(case=name):
                self.assertEqual(result["model"], model)
                self.assertEqual(result["model_selection_basis"], "recorded_effective_model")
                self.assertIsNone(result["cost_usd"])
                self.assertIsNone(result["imputed_cost_usd"])
                self.assertIsNone(result["basis"])
                self.assertIsNone(result["price_basis"])

    def test_dated_card_reported_blended_and_split(self):
        card = {"schema_version": 1, "aggregate_token_blend": {"input": 1, "output": 3},
                "versions": [{"version": "v1", "effective_from": "2020-01-01T00:00:00Z",
                    "engine_defaults": {"codex": "m"}, "models": {"m": {
                        "input_per_million_usd": 1, "output_per_million_usd": 3,
                        "source": "publisher", "pricing_basis": "published"}}},
                    {"version": "v2", "effective_from": "2021-01-01T00:00:00Z",
                    "engine_defaults": {"codex": "m"}, "models": {"m": {
                        "input_per_million_usd": 2, "output_per_million_usd": 4,
                        "source": "publisher", "pricing_basis": "published"}}}]}
        reported = project_run_cost({"cost_usd": 2, "tokens": 100}, engine="codex",
                                    recorded_at="2021-02-01T00:00:00Z", rate_card=card)
        self.assertEqual((reported["basis"], reported["cost_usd"]), ("reported", 2.0))
        blended = project_run_cost({"cost_usd": 0, "tokens": 1000000}, engine="codex",
                                   recorded_at="2020-02-01T00:00:00Z", rate_card=card)
        self.assertEqual((blended["basis"], blended["cost_usd"], blended["rate_card_version"]),
                         ("imputed_blended", 2.5, "v1"))
        split = project_run_cost({"input_tokens": 1000000, "output_tokens": 1000000},
                                 engine="codex", recorded_at="2021-02-01T00:00:00Z",
                                 rate_card=card)
        self.assertEqual((split["basis"], split["cost_usd"]), ("imputed_split", 6.0))

    def test_rate_card_requires_pricing_basis_and_estimate_provenance(self):
        base_version = {"version": "v1", "effective_from": "2020-01-01T00:00:00Z",
                        "engine_defaults": {"codex": "m"}}

        def card_with(price):
            return {"schema_version": 1, "aggregate_token_blend": {"input": 1, "output": 3},
                    "versions": [{**base_version, "models": {"m": price}}]}

        with self.assertRaises(RateCardError):
            validate_rate_card(card_with({"input_per_million_usd": 1,
                                          "output_per_million_usd": 3, "source": "publisher"}))
        with self.assertRaises(RateCardError):
            validate_rate_card(card_with({"input_per_million_usd": 1,
                                          "output_per_million_usd": 3, "source": "publisher",
                                          "pricing_basis": "estimated"}))
        with self.assertRaises(RateCardError):
            validate_rate_card(card_with({"input_per_million_usd": 1,
                                          "output_per_million_usd": 3, "source": "publisher",
                                          "pricing_basis": "estimated",
                                          "source_url": "https://example.test",
                                          "estimate_basis": "comparable"}))
        validate_rate_card(card_with({"input_per_million_usd": 1,
                                      "output_per_million_usd": 3, "source": "publisher",
                                      "pricing_basis": "estimated",
                                      "source_url": "https://example.test",
                                      "estimate_basis": "comparable",
                                      "checked_at": "2026-08-25"}))
        validate_rate_card(card_with({"input_per_million_usd": 1,
                                      "output_per_million_usd": 3, "source": "publisher",
                                      "pricing_basis": "published"}))

    def test_policy_schema_and_zero_cost_routing(self):
        policy = load_routing_policy()
        self.assertIn("hermes", load_rate_card()["versions"][-1]["engine_defaults"])
        self.assertEqual(set(policy["review"]), {"retired_shadow_candidates"})
        for name, entry in policy["classes"].items():
            with self.subTest(name=name):
                self.assertEqual(
                    set(entry), {"engine", "model", "effort", "fallback"})
        extra = {**policy, "classes": {**policy["classes"],
                                        "reserved-future": policy["classes"]["service-core"]}}
        with self.assertRaisesRegex(RoutingPolicyError, "extra_classes:reserved-future"):
            validate_routing_policy(extra)
        row = {"mission_class": "bounded-fix", "engine": "hermes",
               "sample_counts": {"merged": 5}, "merged_rate": 1,
               "cost_per_merged_pr_usd": 0,
               "cost_evidence": {"complete": True, "basis": "reported", "usage_measured": True}}
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes"], planning_engine="hermes",
                                 ledger_rows=[row])
        self.assertNotEqual(result["winning_rule"], "qualified-ledger")
        row["cost_per_merged_pr_usd"] = 0.000001
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes"], planning_engine="claude",
                                 ledger_rows=[row])
        self.assertEqual(result["winning_rule"], "qualified-ledger")

    def test_cold_start_pool_routes_use_allocation(self):
        policy = load_routing_policy()
        eligible = ["claude", "codex", "grok", "hermes", "kimi", "opencode"]
        for mission_class in MISSION_CLASSES:
            result = resolve_routing(
                mission_class=mission_class, policy=policy,
                eligible_engines=eligible, planning_engine="codex",
                selection_key=f"cold-start-{mission_class}")
            self.assertEqual(result["winning_rule"],
                             "proportional-allocation")
            self.assertIn(result["engine"], ("claude", "codex", "grok", "kimi"))


def _ledger_row_fixture(engine, *, merged_rate=1.0, merged=5, cost=None,
                        cost_basis=None, complete=False, imputed_cost=None,
                        imputed_complete=False, tokens=None, usage_measured=True,
                        verifier_score_mean=None, verifier_score_samples=0,
                        missions=None, auto_routed=0):
    return {"mission_class": "bounded-fix", "engine": engine,
            "sample_counts": {"merged": merged,
                              "missions": merged if missions is None else missions,
                              "auto_routed": auto_routed},
            "merged_rate": merged_rate,
            "verifier_score_mean": verifier_score_mean,
            "verifier_score_samples": verifier_score_samples,
            "cost_per_merged_pr_usd": cost,
            "cost_per_merged_pr_usd_imputed": imputed_cost,
            "tokens_per_merged_pr": tokens,
            "cost_evidence": {"complete": complete, "basis": cost_basis,
                              "imputed_complete": imputed_complete,
                              "usage_measured": usage_measured}}


class RoutingRankingTests(unittest.TestCase):
    def test_ledger_merged_threshold_is_five(self):
        self.assertEqual(LEDGER_MERGED_THRESHOLD, 5)

    def test_reported_tier_ranks_by_reported_cost_when_all_candidates_are_reported(self):
        policy = load_routing_policy()
        cheap = _ledger_row_fixture("hermes", cost=2.0, cost_basis="reported", complete=True)
        pricey = _ledger_row_fixture("opencode", cost=4.0, cost_basis="reported", complete=True)
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes", "opencode"], planning_engine="hermes",
                                 ledger_rows=[cheap, pricey])
        self.assertEqual(result["winning_rule"], "qualified-ledger")
        self.assertEqual(result["engine"], "hermes")
        self.assertEqual(result["evidence"]["ranking_basis"], "reported")
        self.assertEqual(result["evidence"]["ledger_winner"]["cost_basis"], "reported")
        self.assertEqual(result["evidence"]["ledger_winner"]["cost_per_merged_pr_usd"], 2.0)

    def test_imputed_tier_ranks_by_imputed_cost_when_reported_evidence_is_mixed(self):
        policy = load_routing_policy()
        # This candidate has real reported cost, but the class is not all
        # reported, so it must rank on its imputed cost like everyone else.
        reported_candidate = _ledger_row_fixture(
            "hermes", cost=5.0, cost_basis="reported", complete=True,
            imputed_cost=6.0, imputed_complete=True)
        imputed_only_candidate = _ledger_row_fixture(
            "opencode", cost=None, cost_basis=None, complete=False,
            imputed_cost=3.0, imputed_complete=True)
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes", "opencode"], planning_engine="hermes",
                                 ledger_rows=[reported_candidate, imputed_only_candidate])
        self.assertEqual(result["winning_rule"], "qualified-ledger")
        self.assertEqual(result["evidence"]["ranking_basis"], "imputed")
        self.assertEqual(result["engine"], "opencode")
        self.assertEqual(result["evidence"]["ledger_winner"]["cost_per_merged_pr_usd"], 3.0)

    def test_tokens_tier_ranks_by_tokens_per_merged_pr_when_a_candidate_lacks_price_data(self):
        policy = load_routing_policy()
        priced = _ledger_row_fixture(
            "hermes", cost=5.0, cost_basis="reported", complete=True,
            imputed_cost=6.0, imputed_complete=True, tokens=900.0)
        unpriced = _ledger_row_fixture(
            "opencode", cost=None, complete=False, imputed_cost=None,
            imputed_complete=False, tokens=400.0, usage_measured=True)
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes", "opencode"], planning_engine="hermes",
                                 ledger_rows=[priced, unpriced])
        self.assertEqual(result["winning_rule"], "qualified-ledger")
        self.assertEqual(result["evidence"]["ranking_basis"], "tokens_per_merged_pr")
        self.assertEqual(result["engine"], "opencode")
        # No price data at all: the winner's dollar figure stays unknown.
        self.assertIsNone(result["evidence"]["ledger_winner"]["cost_per_merged_pr_usd"])
        rejections = {item["engine"]: item["reason"]
                      for item in result["evidence"]["rejections"]}
        self.assertNotIn("opencode", rejections)

    def test_no_token_evidence_is_rejected_usage_unmeasured_not_cost_incomplete(self):
        policy = load_routing_policy()
        unmeasured = _ledger_row_fixture("hermes", cost=None, complete=False,
                                         imputed_cost=None, imputed_complete=False,
                                         tokens=None, usage_measured=False)
        result = resolve_routing(mission_class="bounded-fix", policy=policy,
                                 eligible_engines=["hermes"], planning_engine="claude",
                                 ledger_rows=[unmeasured])
        self.assertNotEqual(result["winning_rule"], "qualified-ledger")
        reasons = {item["reason"] for item in result["evidence"]["rejections"]}
        self.assertIn("usage-unmeasured", reasons)
        self.assertNotIn("cost-incomplete", reasons)

    def test_common_qualification_rejections_match_resolver_evidence(self):
        policy = load_routing_policy()
        cases = (
            (_ledger_row_fixture("hermes", merged=4), "below-merged-threshold"),
            (_ledger_row_fixture("hermes", merged_rate=None), "merged-rate-unusable"),
            (_ledger_row_fixture("hermes", usage_measured=False), "usage-unmeasured"),
        )
        for row, expected in cases:
            with self.subTest(reason=expected):
                result = resolve_routing(
                    mission_class="bounded-fix", policy=policy,
                    eligible_engines=["hermes"], planning_engine="claude",
                    ledger_rows=[row])
                reasons = [item["reason"] for item in result["evidence"]["rejections"]
                           if item["engine"] == "hermes"]
                self.assertEqual(routing_qualification_rejection(row), expected)
                self.assertEqual(reasons, [expected])

    def test_engine_ineligible_precedes_common_qualification_rejection(self):
        policy = load_routing_policy()
        row = _ledger_row_fixture("hermes", merged=0, usage_measured=False)
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["opencode"], planning_engine="opencode",
            ledger_rows=[row])
        self.assertIn(
            {"engine": "hermes", "reason": "engine-ineligible"},
            result["evidence"]["rejections"])


def _score_row(engine, score, *, status="scored", pool_mean=0.6,
               macro_class="ordinary-code"):
    return {"macro_class": macro_class, "engine": engine, "status": status,
            "score": score, "pool_mean": pool_mean}


class ProportionalAllocationTests(unittest.TestCase):
    def resolve(self, *, key="key", eligible=("claude", "codex"),
                scores=(), slots=None, mission_class="bounded-fix", **kwargs):
        return resolve_routing(
            mission_class=mission_class, policy=load_routing_policy(),
            eligible_engines=eligible, planning_engine="codex",
            score_rows=scores, selection_key=key,
            engine_slots=slots or {engine: 1 for engine in eligible}, **kwargs)

    def test_weighted_key_sweep_tracks_two_to_one_share(self):
        scores = [_score_row("claude", 0.8), _score_row("codex", 0.4)]
        counts = {"claude": 0, "codex": 0}
        for index in range(6000):
            counts[self.resolve(key=f"mission-{index}", scores=scores)["engine"]] += 1
        self.assertGreater(counts["claude"], counts["codex"] * 1.8)
        self.assertLess(counts["claude"], counts["codex"] * 2.2)

    def test_identical_inputs_repeat_engine_shares_and_evidence(self):
        kwargs = {"key": "stable-mission", "scores": [
            _score_row("claude", 0.8), _score_row("codex", 0.4)]}
        self.assertEqual(self.resolve(**kwargs), self.resolve(**kwargs))

    def test_no_history_engine_uses_nonzero_pool_mean_prior(self):
        result = self.resolve(scores=[
            _score_row("claude", 0.8, pool_mean=0.6),
            _score_row("codex", None, status="no_evidence", pool_mean=0.6),
        ])
        candidates = {row["engine"]: row for row in
                      result["evidence"]["allocation"]["candidates"]}
        self.assertEqual(candidates["codex"]["macro_class_score"], 0.6)
        self.assertEqual(candidates["codex"]["prior_source"],
                         "macro-class-pool-mean")
        self.assertGreater(candidates["codex"]["normalized_share"], 0)

    def test_zero_slots_and_health_ineligible_engines_have_no_share(self):
        result = self.resolve(
            eligible=("claude", "codex", "kimi"),
            slots={"claude": 1, "codex": 0, "kimi": 1},
            scores=[_score_row("claude", 0.5), _score_row("codex", 1.0),
                    _score_row("grok", 1.0)])
        engines = {row["engine"] for row in
                   result["evidence"]["allocation"]["candidates"]}
        self.assertEqual(engines, {"claude", "kimi"})

    def test_every_pool_engine_codes_every_class(self):
        """Owner ruling 2026-10-15: no capability floor on execution. The best
        models plan and run the Brain; every pool engine, kimi included,
        takes coding missions of every class, guarded core included."""
        pool = ("claude", "codex", "grok", "muse", "kimi")
        slots = {engine: 1 for engine in pool}
        scores = [_score_row(engine, 1.0, macro_class=macro)
                  for engine in pool
                  for macro in ("guarded-core", "ordinary-code", "docs-tools")]
        for mission_class in ("service-core", "enforcement-core", "graph-module",
                              "hardest-design", "adapter", "product-surface",
                              "test-infra", "docs-sweep", "bounded-fix"):
            with self.subTest(mission_class=mission_class):
                seen = set()
                for index in range(64):
                    result = self.resolve(
                        key=f"{mission_class}-{index}", eligible=pool, slots=slots,
                        scores=scores, mission_class=mission_class)
                    self.assertEqual(result["winning_rule"], "proportional-allocation")
                    candidates = result["evidence"]["allocation"]["candidates"]
                    self.assertEqual([row["engine"] for row in candidates], list(pool))
                    seen.add(result["engine"])
                self.assertEqual(seen, set(pool))
        self.assertIn("muse", SUBSCRIPTION_POOL)
        muse_route = self.resolve(
            eligible=("muse",), slots={"muse": 1}, mission_class="bounded-fix")
        self.assertEqual((muse_route["engine"], muse_route["model"],
                          muse_route["winning_rule"]),
                         ("muse", None, "proportional-allocation"))

    def test_vendor_preference_orders_equal_weight_candidates(self):
        self.assertEqual(VENDOR_PREFERENCE, ("claude", "codex", "grok", "muse", "kimi"))
        pool = ("kimi", "grok", "codex", "claude")
        equal = self.resolve(eligible=pool, scores=[_score_row(e, 0.5) for e in pool])
        self.assertEqual(
            [row["engine"] for row in equal["evidence"]["allocation"]["candidates"]],
            ["claude", "codex", "grok", "kimi"])
        weighted = self.resolve(eligible=pool, scores=[
            _score_row("kimi", 0.9), _score_row("grok", 0.5),
            _score_row("codex", 0.5), _score_row("claude", 0.1)])
        self.assertEqual(
            [row["engine"] for row in weighted["evidence"]["allocation"]["candidates"]],
            ["kimi", "codex", "grok", "claude"])

    def test_pool_route_has_truthful_allocation_evidence_and_no_old_rules(self):
        result = self.resolve(scores=[
            _score_row("claude", 0.8), _score_row("codex", 0.4)])
        self.assertEqual(result["winning_rule"], "proportional-allocation")
        allocation = result["evidence"]["allocation"]
        self.assertEqual(allocation["selected_engine"], result["engine"])
        self.assertEqual(len(allocation["selection_key_digest"]), 64)
        for candidate in allocation["candidates"]:
            self.assertEqual(set(candidate), {
                "engine", "macro_class_score", "prior_source", "slot_weight",
                "normalized_share", "cumulative_interval"})
        self.assertNotIn("exploration", result["evidence"])
        self.assertNotIn("verified_cheap", result["evidence"])

    def test_owner_and_one_step_failure_escalation_outrank_allocation(self):
        owner = self.resolve(owner_engine="claude")
        self.assertEqual(owner["winning_rule"], "owner-directive")
        # kimi's default is agentic, so one failure steps up to opencode's
        # frontier model; claude's default is frontier and has no step above.
        escalated = self.resolve(
            eligible=("kimi", "opencode"),
            slots={"kimi": 1, "opencode": 1},
            predecessor_context={"mission_id": "prior", "failure": "mission"})
        self.assertEqual(escalated["winning_rule"], "escalation")

    def test_compose_accepts_proportional_allocator_reason(self):
        resolution = self.resolve(eligible=("claude",), slots={"claude": 1})
        snapshot = routing_snapshot(
            repository={"slug": "btmerr/agent-os-v1"},
            writable_paths=["tests/test_routing_ledger.py"], size="small-code",
            executor=None, planning_effort=None, reviewer_tier=None)
        decision = compose_routing_decision(
            snapshot=snapshot, resolution=resolution,
            mission_class="bounded-fix", policy=load_routing_policy())
        self.assertEqual(decision["winning_rule"], "proportional-allocation")
        self.assertEqual(decision["reasons"]["executor"],
                         "proportional-allocation")


class ClaudeModelSelectionTests(unittest.TestCase):
    def test_every_selection_path_pins_requested_opus_5_5(self):
        for mission_class, kwargs, rule in (
            ("bounded-fix", {"owner_engine": "claude"}, "owner-directive"),
            ("bounded-fix", {"selection_key": "only-claude"}, "proportional-allocation"),
            ("bounded-fix", {}, "mission-class-policy"),
            ("graph-module", {}, "deterministic-fallback"),
            ("service-core", {}, "deterministic-fallback"),
        ):
            with self.subTest(rule=rule, mission_class=mission_class):
                result = resolve_routing(mission_class=mission_class, policy=load_routing_policy(),
                                         eligible_engines=["claude"], planning_engine="claude", **kwargs)
                self.assertEqual((result["engine"], result["model"], result["winning_rule"]),
                                 ("claude", "claude-opus-5-5", rule))
                self.assertEqual(result["evidence"]["requested_model"], "claude-opus-5-5")
                self.assertNotIn("effective_model", result["evidence"])

    def test_disallowed_configured_models_fail_without_fallback(self):
        for model in ("claude-sonnet-5", "claude-haiku-5", "opus", "gpt-6-astra", "", True):
            policy = load_routing_policy()
            policy["classes"]["bounded-fix"].update(engine="claude", model=model)
            with self.subTest(model=model), self.assertRaises(RoutingPolicyError):
                resolve_routing(mission_class="bounded-fix", policy=policy,
                                eligible_engines=["claude", "codex"], planning_engine="claude")

    def test_owner_selection_remains_exact_and_does_not_bypass_eligibility(self):
        for model in ("claude-opus-5.5", "claude-fable-5.1", "claude-opus-999"):
            args = dict(mission_class="bounded-fix", policy=load_routing_policy(),
                        planning_engine="codex", owner_engine="claude", owner_model=model)
            result = resolve_routing(**args, eligible_engines=["claude", "codex"])
            self.assertEqual(result["model"], model)
            self.assertEqual(result["evidence"]["owner_model"], model)
            for restrictions in ({"eligible_engines": ["codex"]},
                                 {"eligible_engines": ["claude", "codex"], "explicit_reviewer": "claude"}):
                with self.assertRaisesRegex(RoutingPolicyError, "engine-ineligible"):
                    resolve_routing(**args, **restrictions)


class ModelRefreshRoutingTests(unittest.TestCase):
    """2026-10-01 direct-route refresh: synthetic inputs, no live providers."""

    def resolve(self, mission_class, eligible, *, policy=None, planning_engine="codex",
                **kwargs):
        return resolve_routing(mission_class=mission_class, policy=policy or load_routing_policy(),
                               eligible_engines=eligible, planning_engine=planning_engine,
                               **kwargs)

    def test_claude_default_is_opus_5_5_only_where_defaults_are_permitted(self):
        self.assertEqual(resolve_execution_model("claude", None), "claude-opus-5-5")
        for pinned in ("claude-opus-5", "claude-fable-5", "claude-fable-5-1"):
            self.assertEqual(resolve_execution_model("claude", pinned), pinned)
        with self.assertRaisesRegex(RoutingPolicyError, "claude_coding_model_required"):
            resolve_execution_model("claude", None, allow_default=False)
        for model in ("claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-4-5"):
            for allow_default in (True, False):
                with self.subTest(model=model, allow_default=allow_default), \
                        self.assertRaises(RoutingPolicyError):
                    resolve_execution_model("claude", model, allow_default=allow_default)

    def test_hardest_design_selects_direct_fable_5_1_when_eligible(self):
        result = self.resolve("hardest-design", ["claude", "codex", "opencode"])
        self.assertEqual((result["engine"], result["model"], result["winning_rule"]),
                         ("claude", "claude-fable-5-1", "mission-class-policy"))
        self.assertEqual(result["evidence"]["requested_model"], "claude-fable-5-1")
        allocated = self.resolve("hardest-design", ["claude"], selection_key="design-key",
                                 engine_slots={"claude": 1})
        self.assertEqual((allocated["engine"], allocated["model"], allocated["winning_rule"]),
                         ("claude", "claude-fable-5-1", "proportional-allocation"))

    def test_hardest_design_keeps_owner_precedence_and_health_rejection(self):
        owner = self.resolve("hardest-design", ["claude", "codex"], owner_engine="codex")
        self.assertEqual((owner["engine"], owner["model"], owner["winning_rule"]),
                         ("codex", load_routing_policy()["classes"]["service-core"]["model"], "owner-directive"))
        owner_model = self.resolve("hardest-design", ["claude", "codex"],
                                   owner_engine="claude", owner_model="claude-opus-5")
        self.assertEqual(owner_model["model"], "claude-opus-5")
        self.assertEqual(owner_model["evidence"]["owner_model"], "claude-opus-5")
        with self.assertRaisesRegex(RoutingPolicyError, "engine-ineligible"):
            self.resolve("hardest-design", ["codex"], owner_engine="claude")
        for kwargs in ({"eligible": ["codex", "grok", "opencode"]},
                       {"eligible": ["claude", "codex", "grok", "opencode"],
                        "explicit_reviewer": "claude"}):
            with self.subTest(**kwargs):
                result = self.resolve("hardest-design", kwargs.pop("eligible"), **kwargs)
                self.assertNotEqual(result["engine"], "claude")
                self.assertIn({"engine": "claude", "reason": "engine-ineligible"},
                              result["evidence"]["rejections"])
                self.assertEqual((result["engine"], result["model"], result["winning_rule"]),
                                 ("codex", "gpt-6.1-sol", "deterministic-fallback"))
        lexical = self.resolve("hardest-design", ["opencode"])
        self.assertEqual(lexical["evidence"]["fallback"]["kind"], "eligible-lexical")
        self.assertEqual((lexical["engine"], lexical["model"], lexical["winning_rule"]),
                         ("opencode", None, "deterministic-fallback"))

    def test_grok_default_is_4_7_while_explicit_pins_stay(self):
        self.assertEqual(resolve_execution_model("grok", None), "grok-4.7")
        self.assertIsNone(resolve_execution_model("grok", None, allow_default=False))
        for pinned in ("grok-4.6", "grok-4.5"):
            self.assertEqual(resolve_execution_model("grok", pinned), pinned)
            self.assertEqual(resolve_execution_model("grok", pinned, allow_default=False), pinned)
        for mission_class, kwargs, rule in (
            ("research", {}, "mission-class-policy"),
            ("research", {"selection_key": "grok-key", "engine_slots": {"grok": 1}},
             "proportional-allocation"),
            ("bounded-fix", {"owner_engine": "grok"}, "owner-directive"),
        ):
            with self.subTest(rule=rule):
                result = self.resolve(mission_class, ["grok"], **kwargs)
                self.assertEqual((result["engine"], result["model"], result["winning_rule"]),
                                 ("grok", "grok-4.7", rule))
        policy = load_routing_policy()
        policy["classes"]["research"]["model"] = "grok-4.5"
        pinned = resolve_routing(mission_class="research", policy=policy,
                                 eligible_engines=["grok"], planning_engine="codex")
        self.assertEqual(pinned["model"], "grok-4.5")

    def test_capability_tiers_add_refresh_models_and_keep_history(self):
        expected = {
            ("claude", "claude-opus-5-5"): "frontier",
            ("claude", "claude-fable-5-1"): "frontier",
            ("codex", "gpt-6-astra"): "frontier",
            ("codex", "gpt-6.1-sol"): "frontier",
            ("codex", "gpt-5.6-luna"): "agentic",
            ("grok", "grok-4.7"): "agentic",
            ("claude", "claude-opus-5"): "agentic",
            ("grok", "grok-4.6"): "agentic",
            ("grok", "grok-4.5"): "agentic",
            ("opencode", "opencode/claude-fable-5"): "frontier",
            ("opencode", "opencode/claude-opus-5"): "agentic",
            ("opencode", "opencode/claude-sonnet-5"): "mid",
        }
        for (engine, model), tier in expected.items():
            with self.subTest(engine=engine, model=model):
                self.assertEqual(capability_tier(engine, model), tier)
        claude_models = load_routing_policy()["capability_tiers"]["engines"]["claude"]["models"]
        self.assertFalse(any("sonnet" in model for model in claude_models))

    def test_new_routes_leave_approved_payloads_and_run_identities_alone(self):
        approved = {"engine": "claude", "model": "claude-opus-5",
                    "routing_decision": {"model": "claude-opus-5",
                                         "evidence": {"requested_model": "claude-opus-5"}}}
        grok_approved = {"engine": "grok", "model": "grok-4.6"}
        legacy_grok = {"engine": "grok", "model": None}
        before = copy.deepcopy([approved, grok_approved, legacy_grok])
        for payload in (approved, grok_approved, legacy_grok):
            self.assertEqual(resolve_execution_model(payload["engine"], payload["model"],
                                                     allow_default=False),
                             payload["model"])
        self.resolve("hardest-design", ["claude"])
        self.resolve("research", ["grok"])
        self.assertEqual([approved, grok_approved, legacy_grok], before)

        grok = self.resolve("research", ["grok"])
        for key in ("requested_model", "effective_model", "resolved_model",
                    "provider_model"):
            self.assertNotIn(key, grok["evidence"])
        claude = self.resolve("hardest-design", ["claude"])
        self.assertNotIn("effective_model", claude["evidence"])
        recorded = project_run_cost({"tokens": 1_000_000}, engine="grok",
                                    recorded_at="2026-10-01T00:00:00Z",
                                    rate_card=load_rate_card())
        self.assertNotIn("grok-4.7", recorded["model"])
        self.assertEqual(recorded["model_selection_basis"], "engine_default")

    def test_policy_notes_scope_direct_qualification(self):
        policy = load_routing_policy()
        note = next(text for text in policy["notes"] if text.startswith("2026-10-01"))
        for fragment in ("claude-opus55-qualification.json",
                         "claude-fable51-qualification.json",
                         "reported no resolved model identity",
                         "OpenCode gateway", "benchmark"):
            self.assertIn(fragment, note)
        self.assertIn("not benchmark results", policy["capability_tiers"]["note"])
        codex_note = next(text for text in policy["notes"] if text.startswith("2026-10-02"))
        for fragment in ("gpt-6-astra", "explicitly", "frontier",
                         "no benchmark claim", "stays unreported"):
            self.assertIn(fragment, codex_note)
        self.assertNotIn("best model", policy["note"])
        self.assertIn("named gpt-6-astra explicitly", policy["note"])
        self.assertIn("those five classes name gpt-6.1-sol", policy["note"])
        alignment = next(text for text in policy["notes"]
                         if text.startswith("2026-10-07 stale-pin alignment"))
        self.assertIn("grok-4.7", alignment)
        refresh = next(text for text in policy["notes"]
                       if text.startswith("2026-10-06 owner directive from Brian"))
        for fragment in ("Brian", "gpt-6.1-sol", "codex-cli 0.160.1",
                         "owner-reported", "frontier"):
            self.assertIn(fragment, refresh)


DIRECT_CODEX_CLASSES = (
    "service-core", "enforcement-core", "product-surface",
    "analytics-read-side", "adapter",
)


class VendorOrderFallbackTests(unittest.TestCase):
    """2026-10-07 owner vendor order: claude > codex > grok > muse > kimi."""

    def test_class_fallbacks_follow_the_vendor_order(self):
        policy = load_routing_policy()
        # The hang-proof opencode pin stays where the class already named it;
        # kimi is the last vendor, so its classes keep their existing fallbacks.
        exceptions = {"docs-sweep": "opencode", "graph-module": "claude",
                      "ui-proofed": "claude", "test-infra": "grok"}
        for name, entry in policy["classes"].items():
            fallback = entry["fallback"]
            with self.subTest(name=name):
                if entry["engine"] == "inherit":
                    self.assertIsNone(fallback)
                    continue
                if name in exceptions:
                    self.assertEqual(fallback["engine"], exceptions[name])
                    continue
                rank = VENDOR_PREFERENCE.index(entry["engine"])
                self.assertEqual(fallback["engine"], VENDOR_PREFERENCE[rank + 1])
        self.assertEqual(policy["classes"]["hardest-design"]["fallback"],
                         {"engine": "codex", "model": None})
        self.assertEqual(policy["classes"]["adapter"]["fallback"],
                         {"engine": "grok", "model": None})
        self.assertEqual(policy["classes"]["research"]["fallback"],
                         {"engine": "muse", "model": None})
        note = next(text for text in policy["notes"]
                    if text.startswith("2026-10-07 owner directive (vendor order)"))
        self.assertIn("VENDOR_PREFERENCE", note)

    def test_fallbacks_resolve_when_the_class_engine_is_unhealthy(self):
        policy = load_routing_policy()
        for mission_class, eligible, expected in (
                ("hardest-design", ["codex", "opencode"], ("codex", "gpt-6.1-sol")),
                ("adapter", ["grok", "opencode"], ("grok", "grok-4.7")),
                ("research", ["muse", "opencode"], ("muse", None))):
            with self.subTest(mission_class=mission_class):
                result = resolve_routing(
                    mission_class=mission_class, policy=policy,
                    eligible_engines=eligible, planning_engine="codex")
                self.assertEqual((result["engine"], result["model"]), expected)
                self.assertEqual(result["winning_rule"], "deterministic-fallback")
                self.assertEqual(result["evidence"]["fallback"]["kind"], "class-fallback")


class CodexExecutionDefaultTests(unittest.TestCase):
    """2026-10-06 Codex default refresh. No live provider calls."""

    resolve = ModelRefreshRoutingTests.resolve

    def test_class_policy_names_sol_and_keeps_effort_and_fallbacks(self):
        policy = load_routing_policy()
        self.assertEqual({name for name, entry in policy["classes"].items()
                          if entry["engine"] == "codex"}, set(DIRECT_CODEX_CLASSES))
        for name in DIRECT_CODEX_CLASSES:
            entry = policy["classes"][name]
            with self.subTest(name=name):
                self.assertEqual(entry["engine"], "codex")
                self.assertEqual(entry["model"], "gpt-6.1-sol")
                self.assertEqual(entry["effort"], "high")
        for name in DIRECT_CODEX_CLASSES:
            self.assertEqual(policy["classes"][name]["fallback"],
                             {"engine": "grok", "model": None})
        self.assertIsNone(policy["classes"]["bounded-fix"]["model"])
        self.assertIsNone(policy["classes"]["research"]["model"])
        self.assertEqual(policy["classes"]["hardest-design"]["model"], "claude-fable-5-1")
        self.assertEqual(policy["capability_tiers"]["engines"]["codex"]["default"], "agentic")
        self.assertEqual(
            policy["capability_tiers"]["engines"]["codex"]["models"]["gpt-6.1-sol"],
            "frontier")

    def test_default_fills_only_new_codex_selections(self):
        self.assertEqual(resolve_execution_model("codex", None), "gpt-6.1-sol")
        self.assertIsNone(resolve_execution_model("codex", None, allow_default=False))
        for pinned in ("gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-astra", "gpt-6.1-sol"):
            self.assertEqual(resolve_execution_model("codex", pinned), pinned)
            self.assertEqual(
                resolve_execution_model("codex", pinned, allow_default=False), pinned)
        self.assertEqual(resolve_execution_model("claude", None), "claude-opus-5-5")
        self.assertEqual(resolve_execution_model("grok", None), "grok-4.7")
        self.assertIsNone(resolve_execution_model("kimi", None))
        self.assertIsNone(resolve_execution_model("opencode", None))

    def test_existing_paths_request_sol_only_when_defaulting_selects_codex(self):
        cases = (
            ("service-core", ["codex"], {}, "mission-class-policy", "high"),
            ("bounded-fix", ["claude", "codex"],
             {"planning_engine": "codex"}, "mission-class-policy", "low"),
            ("bounded-fix", ["codex"],
             {"selection_key": "codex-slot", "engine_slots": {"codex": 1}},
             "proportional-allocation", "low"),
            ("service-core", ["codex", "claude"], {"owner_engine": "codex"},
             "owner-directive", "high"),
            ("docs-sweep", ["codex"], {}, "deterministic-fallback", "low"),
        )
        for mission_class, eligible, kwargs, rule, effort in cases:
            with self.subTest(rule=rule, mission_class=mission_class):
                result = self.resolve(mission_class, eligible, **kwargs)
                self.assertEqual(result["engine"], "codex")
                self.assertEqual(result["model"], "gpt-6.1-sol")
                self.assertEqual(result["winning_rule"], rule)
                self.assertEqual(result["execution_effort"], effort)
                for key in ("effective_model", "resolved_model", "provider_model"):
                    self.assertNotIn(key, result["evidence"])

        pinned = self.resolve(
            "service-core", ["codex", "claude"], owner_engine="codex",
            owner_model="gpt-5.6-luna")
        self.assertEqual(pinned["model"], "gpt-5.6-luna")
        self.assertEqual(pinned["evidence"]["owner_model"], "gpt-5.6-luna")
        self.assertEqual(pinned["winning_rule"], "owner-directive")

        omitted = load_routing_policy()
        omitted["classes"]["service-core"]["model"] = None
        filled = self.resolve("service-core", ["codex"], policy=omitted)
        self.assertEqual(filled["model"], "gpt-6.1-sol")
        self.assertEqual(filled["winning_rule"], "mission-class-policy")
        inherited = self.resolve(
            "bounded-fix", ["claude", "codex"], planning_engine="claude")
        self.assertEqual((inherited["engine"], inherited["model"]),
                         ("claude", "claude-opus-5-5"))

    def test_health_reviewer_ledger_and_other_defaults_stay_in_place(self):
        fallback = self.resolve("service-core", ["grok", "opencode"])
        self.assertEqual((fallback["engine"], fallback["model"], fallback["winning_rule"]),
                         ("grok", "grok-4.7", "deterministic-fallback"))
        lexical = self.resolve("service-core", ["opencode"])
        self.assertEqual(lexical["evidence"]["fallback"]["kind"], "eligible-lexical")
        self.assertEqual((lexical["engine"], lexical["model"], lexical["winning_rule"]),
                         ("opencode", None, "deterministic-fallback"))
        reviewed = self.resolve(
            "service-core", ["codex", "opencode"], explicit_reviewer="codex")
        self.assertEqual(reviewed["evidence"]["fallback"]["kind"], "eligible-lexical")
        self.assertEqual((reviewed["engine"], reviewed["model"]),
                         ("opencode", None))
        self.assertIn({"engine": "codex", "reason": "engine-ineligible"},
                      reviewed["evidence"]["rejections"])
        with self.assertRaisesRegex(RoutingPolicyError, "engine-ineligible"):
            self.resolve("service-core", ["opencode"], owner_engine="codex")

        def ledger_row(engine):
            return {**_ledger_row_fixture(engine, cost=0.1, cost_basis="reported",
                                          complete=True),
                    "mission_class": "service-core"}

        ledger = self.resolve(
            "service-core", ["codex", "opencode"],
            ledger_rows=[ledger_row("opencode"), ledger_row("codex")])
        self.assertEqual(ledger["engine"], "opencode")
        self.assertEqual(ledger["winning_rule"], "qualified-ledger")
        self.assertNotEqual(ledger["model"], "gpt-6.1-sol")
        self.assertIn({"engine": "codex", "reason": "engine-ineligible"},
                      ledger["evidence"]["rejections"])

        claude = self.resolve("hardest-design", ["claude"])
        self.assertEqual(claude["model"], "claude-fable-5-1")
        grok = self.resolve("research", ["grok"])
        self.assertEqual(grok["model"], "grok-4.7")
        kimi = self.resolve("adapter", ["kimi"])
        self.assertEqual((kimi["engine"], kimi["model"], kimi["execution_effort"]),
                         ("kimi", None, None))

    def test_frontier_codex_selection_does_not_escalate_another_step(self):
        policy = load_routing_policy()
        kwargs = {"mission_class": "service-core", "policy": policy,
                  "eligible_engines": ["codex", "opencode"],
                  "planning_engine": "codex"}
        normal = resolve_routing(**kwargs)
        self.assertEqual(normal["model"], "gpt-6.1-sol")
        self.assertEqual(capability_tier(normal["engine"], normal["model"]), "frontier")
        escalated = resolve_routing(
            **kwargs, predecessor_context={"mission_id": "prior", "failure": "mission"})
        self.assertEqual(escalated, normal)

    def test_agentic_escalation_does_not_fill_frontier_sol(self):
        policy = load_routing_policy()
        opencode = policy["capability_tiers"]["engines"]["opencode"]
        opencode["models"] = {
            model: tier for model, tier in opencode["models"].items()
            if tier != "agentic"}
        policy["classes"]["bounded-fix"]["engine"] = "opencode"
        policy["classes"]["bounded-fix"]["model"] = "opencode/gemini-3.5-flash"
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["opencode", "codex"], planning_engine="opencode",
            predecessor_context={"mission_id": "prior", "failure": "mission"})
        self.assertEqual(result["winning_rule"], "escalation")
        self.assertEqual(result["engine"], "codex")
        self.assertIsNone(result["model"])
        self.assertEqual(result["evidence"]["escalation"]["to"]["tier"], "agentic")
        self.assertNotEqual(result["model"], "gpt-6.1-sol")

    def test_reading_historical_null_codex_does_not_rewrite_it(self):
        historical = {"engine": "codex", "model": None,
                      "routing_decision": {"model": None, "evidence": {}}}
        before = copy.deepcopy(historical)
        self.assertIsNone(resolve_execution_model(
            historical["engine"], historical["model"], allow_default=False))
        self.resolve("service-core", ["codex"])
        self.assertEqual(historical, before)
        recorded = project_run_cost(
            {"tokens": 1_000_000}, engine="codex",
            recorded_at="2026-10-02T00:00:00Z", rate_card=load_rate_card())
        self.assertNotIn("gpt-6-astra", recorded["model"])
        self.assertNotIn("gpt-6.1-sol", recorded["model"])
        self.assertEqual(recorded["model_selection_basis"], "engine_default")


class ExplorationPolicyTests(unittest.TestCase):
    def test_default_five_minimum_zero_and_hot_reload_by_mtime(self):
        entry = policy_mod.registry()["routing.exploration_interval"]
        self.assertEqual(entry.default, 5)
        self.assertEqual(entry.bounds, (0, 1000))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            store = policy_mod.PolicyStore(path)
            self.assertEqual(store.get_int("routing.exploration_interval"), 5)
            path.write_text(
                json.dumps({"values": {"routing.exploration_interval": 3}}),
                encoding="utf-8")
            self.assertEqual(store.get_int("routing.exploration_interval"), 3)


class EscalationRoutingTests(unittest.TestCase):
    def context(self, *, failure="mission", escalated=False, mission_id="mission-1"):
        return {"mission_id": mission_id, "failure": failure,
                "escalation_in_chain": escalated}

    def test_first_mission_failure_moves_exactly_one_capability_step(self):
        policy = load_routing_policy()
        normal = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["hermes", "opencode"], planning_engine="hermes")
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["hermes", "opencode"], planning_engine="hermes",
            predecessor_context=self.context())
        tiers = policy["capability_tiers"]
        normal_rank = tiers["order"].index(
            capability_tier(normal["engine"], normal["model"]))
        result_rank = tiers["order"].index(
            capability_tier(result["engine"], result["model"]))
        self.assertEqual(result_rank, normal_rank + 1)
        self.assertEqual(result["winning_rule"], "escalation")
        self.assertEqual(result["evidence"]["escalation"]["steps"], 1)

    def test_exact_predecessor_and_normal_rule_are_recorded(self):
        policy = load_routing_policy()
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["kimi", "opencode"], planning_engine="kimi",
            selection_key="successor-key",
            predecessor_context=self.context(mission_id="01PREDECESSOR"))
        self.assertEqual(result["evidence"]["winning_rule"], "escalation")
        self.assertEqual(result["evidence"]["predecessor_mission_id"],
                         "01PREDECESSOR")
        self.assertEqual(result["evidence"]["escalation"]["predecessor_mission_id"],
                         "01PREDECESSOR")
        self.assertEqual(result["evidence"]["escalation"]["normal_winning_rule"],
                         "proportional-allocation")

    def test_infrastructure_failure_uses_identical_normal_route(self):
        policy = load_routing_policy()
        kwargs = {"mission_class": "bounded-fix", "policy": policy,
                  "eligible_engines": ["hermes", "opencode"],
                  "planning_engine": "hermes"}
        normal = resolve_routing(**kwargs)
        result = resolve_routing(
            **kwargs, predecessor_context=self.context(failure="infra"))
        self.assertEqual(result, normal)

    def test_prior_escalation_bounds_routing_without_adding_candidates(self):
        policy = load_routing_policy()
        kwargs = {"mission_class": "bounded-fix", "policy": policy,
                  "eligible_engines": ["hermes", "opencode"],
                  "planning_engine": "hermes"}
        normal = resolve_routing(**kwargs)
        result = resolve_routing(
            **kwargs, predecessor_context=self.context(escalated=True))
        self.assertEqual(result, normal)
        payload = {"execution_effort": result["execution_effort"]}
        self.assertEqual(cohort_target(payload), 1)
        self.assertEqual(cohort_target({**payload, "best_of_n": True}), 3)

    def test_frontier_route_does_not_escalate(self):
        policy = load_routing_policy()
        lexical = resolve_routing(
            mission_class="hardest-design", policy=policy,
            eligible_engines=["opencode"], planning_engine="opencode")
        self.assertEqual(lexical["evidence"]["fallback"]["kind"], "eligible-lexical")
        self.assertEqual((lexical["engine"], lexical["model"], lexical["winning_rule"]),
                         ("opencode", None, "deterministic-fallback"))
        kwargs = {"mission_class": "hardest-design", "policy": policy,
                  "eligible_engines": ["claude"],
                  "planning_engine": "opencode"}
        normal = resolve_routing(**kwargs)
        self.assertEqual((normal["engine"], normal["model"]),
                         ("claude", "claude-fable-5-1"))
        self.assertEqual(capability_tier(normal["engine"], normal["model"]),
                         "frontier")
        result = resolve_routing(
            **kwargs, predecessor_context=self.context())
        self.assertEqual(result, normal)

    def test_owner_directive_is_immune(self):
        policy = load_routing_policy()
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=["hermes", "opencode"], planning_engine="opencode",
            owner_engine="hermes", predecessor_context=self.context())
        self.assertEqual(result["winning_rule"], "owner-directive")
        self.assertEqual(result["engine"], "hermes")


class PlannerBindingTests(NativeGraphCase):
    def test_planner_derives_predecessor_context_from_proposal_lineage(self):
        graph = self.graph
        predecessor = graph.put_node(
            "Mission", {"routing_decision": {
                "winning_rule": "mission-class-policy"}},
            {"creator": "oracle"})
        older = graph.put_node("Conversation", {}, {"creator": "oracle"})
        current = graph.put_node("Conversation", {}, {"creator": "oracle"})
        graph.put_edge(older.id, predecessor.id, "proposes")
        graph.put_edge(current.id, older.id, "supersedes")
        context = Planner(
            graph, {}, execution_engines=[])._successor_routing_context(
                current, {"failure_accounting": [{
                    "mission_id": predecessor.id, "failure": "mission"}]})
        self.assertEqual(context, {
            "mission_id": predecessor.id,
            "failure": "mission",
            "escalation_in_chain": False,
            "failure_chain_mission_ids": [predecessor.id],
        })

    def test_planner_records_escalation_in_valid_successor_mission(self):
        graph = self.graph
        predecessor = graph.put_node("Mission", {}, {"creator": "oracle"})
        repository = {"root": "/r", "slug": "acme/app",
                      "base_branch": "main", "base_commit": "abc"}
        older = graph.put_node("Conversation", {}, {"creator": "oracle"})
        current = graph.put_node("Conversation", {
            "repository": repository, "engine": "claude",
            "engine_mix": {"planning": "claude", "execution": "auto",
                           "review": "auto"},
            "available_execution_engines": ["claude", "opencode"],
            "execution_role": None,
        }, {"creator": "oracle"})
        graph.put_edge(older.id, predecessor.id, "proposes")
        graph.put_edge(current.id, older.id, "supersedes")
        parsed = {"mission": {
            "goal": "fix", "outcome": "done", "why": "x",
            "included_scope": [], "excluded_scope": [],
            "writable_paths": ["agentos/tiny.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "fix"},
            "success_criteria": ["passes"], "risks": [],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None}}
        routing_ledger = {"rows": [], "failure_accounting": [{
            "mission_id": predecessor.id, "failure": "mission"}]}
        planner = Planner(graph, {}, execution_engines=["codex", "opencode"])
        with patch.object(
                graph.database.scoreboard_observations, "observe",
                return_value=({"routing_ledger": routing_ledger}, None)):
            mission = planner._canonical_mission(current, parsed)
        self.assertEqual(mission["routing_decision"]["winning_rule"],
                         "escalation")
        self.assertEqual(
            mission["routing_decision"]["evidence"]["predecessor_mission_id"],
            predecessor.id)
        self.assertEqual(validate_mission_payload(mission), [])

    def test_class_rationale_are_digest_bound_and_explicit_codex_controls(self):
        class Conversation:
            payload = {
                "repository": {"root": "/r", "base_branch": "main", "base_commit": "abc"},
                "engine": "claude", "engine_mix": {"planning": "claude",
                    "execution": "codex", "review": "auto"},
                "available_execution_engines": ["codex", "claude"],
                "execution_role": None,
            }
        proposed = {"mission": {"goal": "fix", "outcome": "done", "why": "x",
            "included_scope": [], "excluded_scope": [], "writable_paths": ["agentos/x.py"],
            "verification_commands": [["python3", "-m", "unittest"]], "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2, "max_diff_lines": 100},
            "delivery": {"title": "fix"}, "success_criteria": ["passes"], "risks": [],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None}}
        mission = Planner._canonical_mission(None, Conversation(), proposed)
        self.assertEqual(mission["engine"], "codex")
        self.assertEqual(mission["routing_rationale"]["executor_authority"]["controlling"],
                         "owner-directive")
        original = content_digest(mission)
        changed = {**mission, "mission_class": "adapter"}
        self.assertNotEqual(original, content_digest(changed))
        changed = {**mission, "routing_rationale": {}}
        self.assertNotEqual(original, content_digest(changed))


if __name__ == "__main__":
    unittest.main()
