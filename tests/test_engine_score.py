"""Focused proof of the quality-adjusted engine score table.

One inline case table drives the five component tests; the remaining
tests pin the shrinkage estimator, the recency half-life, macro-class
coverage of every declared routing class, replay determinism, the graph
joiner, and the module entry point.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos.engine_score import (
    COMPONENTS,
    COMPONENT_WEIGHTS,
    MACRO_CLASSES,
    MACRO_CLASS_OF_ROUTING_CLASS,
    RECENCY_HALF_LIFE_DAYS,
    SHRINKAGE_PRIOR_WEIGHT,
    EngineScoreError,
    build_score_table,
    canonical_json,
    macro_class_of,
    recency_weight,
    score_from_observations,
)
from agentos.routing_ledger import CLASSIFIER_VERSION, load_routing_policy

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 8, 29, 12, 0, tzinfo=timezone.utc)
ENGINE = "codex"
ROUTING_CLASS = "service-core"
MACRO_CLASS = "guarded-core"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


#: One readings table, inline: per component, the per-mission evidence and
#: the component value it must produce. Every reading is dated at NOW, so
#: each mission carries weight 1.0 and the expectation is exact.
CASES = {
    "first_pass_rate": {
        "readings": [
            {"first_pass": True}, {"first_pass": True},
            {"first_pass": False}, {"first_pass": False},
        ],
        "expected": 0.5,
        "note": "half the missions merged with no retry, replan, or recovery",
    },
    "review_finding_density": {
        "readings": [
            {"review_real_findings": 0}, {"review_real_findings": 2},
        ],
        "expected": 0.5,
        "note": "one REAL finding per mission inverts to one half",
    },
    "post_merge_attribution": {
        "readings": [
            {"post_merge_attributions": 1}, {"post_merge_attributions": 3},
        ],
        "expected": 1.0 / 3.0,
        "note": "two later reds cite each merged mission on average",
    },
    "structural_pressure": {
        "readings": [
            {"ratchet_refusals": 1, "near_clone_growth": 2, "candidates": 1},
            {"ratchet_refusals": 0, "near_clone_growth": 0, "candidates": 1},
        ],
        "expected": 0.4,
        "note": "one and a half refusals per candidate inverts to two fifths",
    },
    "operator_toil": {
        "readings": [
            {"operator_corrective_replies": 0},
            {"operator_corrective_replies": 0},
            {"operator_corrective_replies": 3},
        ],
        "expected": 0.5,
        "note": "one operator corrective reply per mission inverts to a half",
    },
}


def observation(reading, *, index=0, engine=ENGINE,
                routing_class=ROUTING_CLASS, at=NOW):
    """One scoring observation carrying exactly the given evidence."""
    return {"mission_id": f"m{index}", "engine": engine,
            "routing_class": routing_class, "observed_at": at, **reading}


def case_observations(name, **overrides):
    return [observation(reading, index=index, **overrides)
            for index, reading in enumerate(CASES[name]["readings"])]


def row_of(table, macro_class, engine):
    return next(row for row in table["rows"]
                if row["macro_class"] == macro_class
                and row["engine"] == engine)


def component_value(observations, name, **kwargs):
    table = score_from_observations(observations, now=NOW)
    row = row_of(table, kwargs.get("macro_class", MACRO_CLASS),
                 kwargs.get("engine", ENGINE))
    return row, row["components"][name]["value"]


class ComponentTest(unittest.TestCase):
    """One focused test per component, from the inline case table."""

    def test_first_pass_rate_is_the_weighted_merged_clean_share(self):
        name = "first_pass_rate"
        row, value = component_value(case_observations(name), name)
        self.assertAlmostEqual(value, CASES[name]["expected"], places=6)
        # Missions that carry only this evidence contribute only this
        # component; the other four are reported missing, not assumed clean.
        self.assertEqual(row["contributing_components"], [name])
        self.assertEqual(len(row["missing_components"]), len(COMPONENTS) - 1)
        self.assertAlmostEqual(row["raw_score"], CASES[name]["expected"], 6)

    def test_review_finding_density_inverts_and_skips_unreviewed(self):
        name = "review_finding_density"
        observations = case_observations(name)
        observations.append(observation({"first_pass": True}, index=9))
        row, value = component_value(observations, name)
        self.assertAlmostEqual(value, CASES[name]["expected"], places=6)
        # The unreviewed mission is not a clean review: it is no reading.
        self.assertEqual(row["components"][name]["mission_count"], 2)
        self.assertEqual(row["mission_count"], 3)

    def test_post_merge_attribution_falls_as_citations_rise(self):
        name = "post_merge_attribution"
        _row, value = component_value(case_observations(name), name)
        self.assertAlmostEqual(value, CASES[name]["expected"], places=6)
        worse = [observation({"post_merge_attributions": 9}, index=0)]
        _worse_row, worse_value = component_value(worse, name)
        self.assertLess(worse_value, value)
        clean = [observation({"post_merge_attributions": 0}, index=0)]
        _clean_row, clean_value = component_value(clean, name)
        self.assertEqual(clean_value, 1.0)

    def test_structural_pressure_is_measured_per_candidate(self):
        name = "structural_pressure"
        _row, value = component_value(case_observations(name), name)
        self.assertAlmostEqual(value, CASES[name]["expected"], places=6)
        spread = [observation(
            {"ratchet_refusals": 1, "near_clone_growth": 2, "candidates": 4},
            index=0)]
        _spread_row, spread_value = component_value(spread, name)
        concentrated = [observation(
            {"ratchet_refusals": 1, "near_clone_growth": 2, "candidates": 1},
            index=0)]
        _row_two, concentrated_value = component_value(concentrated, name)
        self.assertGreater(spread_value, concentrated_value)

    def test_operator_toil_alone_renormalizes_to_the_whole_composite(self):
        name = "operator_toil"
        row, value = component_value(case_observations(name), name)
        self.assertAlmostEqual(value, CASES[name]["expected"], places=6)
        # Its declared weight is the smallest of the five, yet as the only
        # evidenced component it carries the composite by itself.
        self.assertEqual(min(COMPONENT_WEIGHTS.values()),
                         COMPONENT_WEIGHTS[name])
        self.assertAlmostEqual(row["raw_score"], value, places=6)

    def test_a_malformed_reading_is_refused_rather_than_scored(self):
        for reading in ({"review_real_findings": -1},
                        {"first_pass": "yes"},
                        {"operator_corrective_replies": float("nan")}):
            with self.subTest(reading=reading):
                with self.assertRaises(EngineScoreError) as raised:
                    score_from_observations(
                        [observation(reading)], now=NOW)
                self.assertEqual(raised.exception.code,
                                 "engine_score.malformed_observation")


class RecencyTest(unittest.TestCase):
    def test_a_fortnight_old_mission_counts_exactly_half(self):
        self.assertEqual(RECENCY_HALF_LIFE_DAYS, 14.0)
        fresh = recency_weight(NOW, now=NOW)
        half = recency_weight(NOW - timedelta(days=14), now=NOW)
        quarter = recency_weight(NOW - timedelta(days=28), now=NOW)
        self.assertEqual(fresh, 1.0)
        self.assertAlmostEqual(half, 0.5, places=12)
        self.assertAlmostEqual(quarter, 0.25, places=12)
        self.assertAlmostEqual(half / fresh, 0.5, places=12)

    def test_the_half_weight_moves_the_component_and_the_sample(self):
        table = score_from_observations([
            observation({"first_pass": False}, index=0),
            observation({"first_pass": True}, index=1,
                        at=NOW - timedelta(days=14)),
        ], now=NOW)
        row = row_of(table, MACRO_CLASS, ENGINE)
        # 0.5 of a True over 1.5 of total weight, not one half.
        self.assertAlmostEqual(
            row["components"]["first_pass_rate"]["value"], 1.0 / 3.0, 6)
        self.assertAlmostEqual(row["effective_weight"], 1.5, places=6)

    def test_the_scorer_reads_no_clock_of_its_own(self):
        far_future = datetime(2030, 1, 1, tzinfo=timezone.utc)
        observations = [observation({"first_pass": True})]
        recent = score_from_observations(observations, now=NOW)
        stale = score_from_observations(observations, now=far_future)
        self.assertLess(row_of(stale, MACRO_CLASS, ENGINE)["effective_weight"],
                        row_of(recent, MACRO_CLASS, ENGINE)["effective_weight"])


class ShrinkageTest(unittest.TestCase):
    """A thin cell is pulled toward its macro-class pool; a thick one is not."""

    CLEAN = {"first_pass": True, "review_real_findings": 0}
    ROUGH = {"first_pass": False, "review_real_findings": 3}

    def table(self):
        observations = [observation(self.CLEAN, index=0, engine="solo")]
        observations.extend(
            observation(self.CLEAN, index=index, engine="bulk")
            for index in range(20))
        observations.extend(
            observation(self.ROUGH, index=index, engine="anchor")
            for index in range(12))
        return score_from_observations(observations, now=NOW)

    def test_the_one_mission_cell_sits_closer_to_the_pool_mean(self):
        table = self.table()
        solo = row_of(table, MACRO_CLASS, "solo")
        bulk = row_of(table, MACRO_CLASS, "bulk")
        self.assertEqual(solo["raw_score"], bulk["raw_score"])
        self.assertEqual(solo["pool_mean"], bulk["pool_mean"])
        pool = solo["pool_mean"]
        self.assertLess(abs(solo["score"] - pool), abs(bulk["score"] - pool))
        self.assertLess(solo["score"], bulk["score"])

    def test_every_row_records_the_whole_estimator(self):
        table = self.table()
        self.assertEqual(SHRINKAGE_PRIOR_WEIGHT, 4.0)
        for row in table["rows"]:
            with self.subTest(cell=(row["macro_class"], row["engine"])):
                for field in ("raw_score", "pool_mean", "effective_weight",
                              "shrunk_score"):
                    self.assertIn(field, row)
                if row["status"] != "scored":
                    continue
                expected = (
                    (row["effective_weight"] * row["raw_score"]
                     + SHRINKAGE_PRIOR_WEIGHT * row["pool_mean"])
                    / (row["effective_weight"] + SHRINKAGE_PRIOR_WEIGHT))
                self.assertAlmostEqual(row["shrunk_score"], expected, places=5)
                self.assertEqual(row["score"], row["shrunk_score"])

    def test_a_cell_with_no_evidence_says_so_and_carries_no_score(self):
        table = self.table()
        empty = row_of(table, "docs-tools", "solo")
        self.assertEqual(empty["status"], "no_evidence")
        self.assertIn("no mission recorded", empty["evidence"])
        self.assertIsNone(empty["score"])
        self.assertIsNone(empty["raw_score"])
        self.assertIsNone(empty["shrunk_score"])
        self.assertEqual(empty["mission_count"], 0)
        self.assertEqual(empty["missing_components"], list(COMPONENTS))


class MacroClassCoverageTest(unittest.TestCase):
    def test_all_twelve_declared_routing_classes_are_mapped(self):
        declared = set(load_routing_policy()["classes"])
        self.assertEqual(len(declared), 12)
        self.assertEqual(declared, set(MACRO_CLASS_OF_ROUTING_CLASS))
        self.assertEqual(set(MACRO_CLASS_OF_ROUTING_CLASS.values()),
                         set(MACRO_CLASSES))
        grouped = {macro: sorted(
            name for name, value in MACRO_CLASS_OF_ROUTING_CLASS.items()
            if value == macro) for macro in MACRO_CLASSES}
        self.assertEqual(grouped, {
            "guarded-core": ["enforcement-core", "graph-module",
                             "hardest-design", "service-core"],
            "ordinary-code": ["adapter", "analytics-read-side", "bounded-fix",
                              "product-surface", "ui-proofed"],
            "docs-tools": ["docs-sweep", "research", "test-infra"],
        })
        for name in declared:
            self.assertIn(macro_class_of(name), MACRO_CLASSES)

    def test_an_unmapped_class_name_is_refused(self):
        for name in ("service_core", "", None, "brand-new-class"):
            with self.subTest(name=name):
                with self.assertRaises(EngineScoreError) as raised:
                    macro_class_of(name)
                self.assertEqual(raised.exception.code,
                                 "engine_score.unmapped_routing_class")
        with self.assertRaises(EngineScoreError):
            score_from_observations(
                [observation({}, routing_class="brand-new-class")], now=NOW)


class ReplayTest(unittest.TestCase):
    def observations(self):
        return [
            observation({"first_pass": True, "review_real_findings": 1},
                        index=0),
            observation({"first_pass": False, "post_merge_attributions": 2},
                        index=1, engine="claude", at=NOW - timedelta(days=3)),
            observation({"operator_corrective_replies": 1}, index=2,
                        routing_class="docs-sweep",
                        at=NOW - timedelta(days=21)),
        ]

    def test_identical_observations_replay_byte_identically(self):
        first = score_from_observations(self.observations(), now=NOW)
        second = score_from_observations(self.observations(), now=NOW)
        self.assertEqual(canonical_json(first), canonical_json(second))
        self.assertEqual(first["digest"], second["digest"])
        self.assertTrue(first["digest"].startswith("sha256:"))

    def test_input_order_and_row_order_are_canonical(self):
        forward = score_from_observations(self.observations(), now=NOW)
        reversed_input = score_from_observations(
            list(reversed(self.observations())), now=NOW)
        self.assertEqual(canonical_json(forward),
                         canonical_json(reversed_input))
        self.assertEqual(
            [(row["macro_class"], row["engine"]) for row in forward["rows"]],
            [(macro, engine) for macro in MACRO_CLASSES
             for engine in forward["engines"]])

    def test_a_changed_observation_changes_the_digest(self):
        baseline = score_from_observations(self.observations(), now=NOW)
        changed = self.observations()
        changed[0]["review_real_findings"] = 4
        self.assertNotEqual(
            score_from_observations(changed, now=NOW)["digest"],
            baseline["digest"])


class GraphJoinerTest(NativeGraphCase):
    """The joiner reads recorded classification and recorded episodes."""

    def setUp(self):
        super().setUp()
        self.rows = []

    def _mission(self, *, engine, mission_class, state="MERGED"):
        mission = self.graph.put_node(
            "Mission",
            {"goal": f"goal {len(self.rows)}", "engine": engine,
             "mission_class": mission_class,
             "mission_class_version": CLASSIFIER_VERSION,
             "writable_paths": ["agentos/service.py"],
             "repository": {"slug": "btmerr/agent-os-v1"}},
            {"creator": "oracle"})
        self.rows.append({
            "mission_id": mission.id, "state": state, "run_id": None,
            "updated_at": (NOW - timedelta(days=1)).isoformat()})
        return mission

    def _run(self, mission, *, evidence_text=None):
        run = self.graph.put_node(
            "Run", {"engine": mission.payload["engine"]},
            {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        if evidence_text is not None:
            node = self.graph.put_node(
                "Evidence", {"passed": False, "output": evidence_text},
                {"creator": "agentos"})
            self.graph.put_edge(run.id, node.id, "produced")
        return run

    def _review(self, run, *, approve, blockers=()):
        review = self.graph.put_node(
            "Review", {"approve": approve, "blockers": list(blockers),
                       "reviewer_engine": "claude", "head_commit": "h"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")

    def _transition(self, mission, *, state, prior, trigger,
                    input_kind="event", blocked=""):
        event = self.graph.put_node(
            "Event", {"kind": "workflow.transition", "mission": mission.id,
                      "state": state, "prior_state": prior,
                      "trigger": trigger, "input_kind": input_kind,
                      "blocked": blocked,
                      "at": (NOW - timedelta(days=2)).isoformat()},
            {"creator": "agentos"})
        self.graph.put_edge(mission.id, event.id, "produced")

    def _table(self):
        return build_score_table(self.graph, self.rows, now=NOW)

    def test_the_joiner_scores_recorded_missions_by_macro_class(self):
        clean = self._mission(engine="codex", mission_class="service-core")
        clean_run = self._run(clean)
        self._review(clean_run, approve=True)
        self._transition(clean, state="MERGED", prior="DRAFT_READY",
                         trigger="merge")

        rough = self._mission(engine="claude", mission_class="docs-sweep")
        rough_run = self._run(
            rough,
            evidence_text=("structure ratchet: repo near_clone_lines grew "
                           "by 12"))
        self._review(rough_run, approve=False, blockers=["wrong output"])
        self._transition(rough, state="FAILED", prior="RUNNING",
                         trigger="verify", blocked="gate red")
        self._transition(rough, state="MERGED", prior="FAILED",
                         trigger="retry_run", input_kind="command")

        table = self._table()
        self.assertEqual(table["macro_classes"], list(MACRO_CLASSES))
        self.assertEqual(table["engines"], ["claude", "codex"])
        self.assertEqual(len(table["rows"]), len(MACRO_CLASSES) * 2)

        guarded = row_of(table, "guarded-core", "codex")
        self.assertEqual(guarded["status"], "scored")
        self.assertEqual(guarded["routing_classes"], ["service-core"])
        self.assertEqual(guarded["components"]["first_pass_rate"]["value"],
                         1.0)
        self.assertEqual(
            guarded["components"]["review_finding_density"]["value"], 1.0)

        docs = row_of(table, "docs-tools", "claude")
        self.assertEqual(docs["routing_classes"], ["docs-sweep"])
        self.assertEqual(docs["components"]["first_pass_rate"]["value"], 0.0)
        self.assertEqual(docs["components"]["operator_toil"]["value"], 0.5)
        self.assertEqual(
            docs["components"]["structural_pressure"]["value"], 0.5)
        self.assertLess(docs["score"], guarded["score"])
        # Every engine gets a row in every macro-class, evidence or not.
        self.assertEqual(
            row_of(table, "ordinary-code", "codex")["status"], "no_evidence")

    def test_the_joiner_reuses_the_recorded_classification(self):
        mission = self._mission(engine="codex", mission_class="graph-module")
        self._run(mission)
        self._transition(mission, state="MERGED", prior="DRAFT_READY",
                         trigger="merge")
        table = self._table()
        self.assertEqual(
            row_of(table, "guarded-core", "codex")["routing_classes"],
            ["graph-module"])
        self.assertEqual(
            row_of(table, "ordinary-code", "codex")["mission_count"], 0)

    def test_an_empty_graph_yields_three_macro_classes_and_no_rows(self):
        table = build_score_table(self.graph, [], now=NOW)
        self.assertEqual(table["engines"], [])
        self.assertEqual(table["rows"], [])
        self.assertEqual(table["observation_count"], 0)
        self.assertEqual(table["macro_classes"], list(MACRO_CLASSES))


class EntryPointTest(unittest.TestCase):
    def test_the_module_prints_the_canonical_table_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            environment = {
                key: value for key, value in os.environ.items()
                if not key.startswith("AGENTOS_")}
            environment["AGENTOS_STATE_ROOT"] = temp
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            completed = subprocess.run(
                [sys.executable, "-B", "-m", "agentos.engine_score"],
                cwd=ROOT, env=environment, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        table = json.loads(completed.stdout)
        self.assertEqual(table["macro_classes"], list(MACRO_CLASSES))
        self.assertEqual(table["rows"], [])
        self.assertEqual(completed.stdout.strip(), canonical_json(table))


if __name__ == "__main__":
    unittest.main()
