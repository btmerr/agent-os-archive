"""Structure ratchet for contained mission verification.

tests/test_structure_ratchet.py spawns git for its history and worktree
cases, so the hermetic lane doctrine keeps it out of mission verification
and a mission could deliver a PR the deploy gate refuses (task C of the
2026-09-14 harness trials: +38 near-clone lines, approved in-lane). This
module holds live ceiling and read-only generation checks, over a corpus
read from the git index without spawning anything, plus generation fixtures.
"""

from __future__ import annotations

from pathlib import Path
import copy
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
import slopcheck  # noqa: E402

from tests.test_structure_ratchet import (  # noqa: E402
    HOTSPOTS, check_baselines, load_baselines,
)


class LaneRatchetTest(unittest.TestCase):
    """The candidate tree must stay within the approved ceilings."""

    def test_graph_page_calls_fit_their_api_contracts(self):
        from agentos.limit_inventory import inventory
        violations = inventory(ROOT)['violations']
        self.assertEqual(violations, [], '\n'.join(
            f"{item['path']}:{item['line']}: {item['api']} limit={item['limit']} exceeds {item['maximum']}; {item['remedy']}"
            for item in violations))

    def test_tracked_corpus_comes_from_the_index(self):
        paths = slopcheck.tracked_paths(ROOT)
        self.assertIn("tools/slopcheck.py", paths)
        self.assertIn("tests/test_structure_ratchet_lane.py", paths)
        self.assertEqual(paths, sorted(paths))

    def test_live_measures_stay_within_ceilings(self):
        baselines = load_baselines()
        live_hotspots = {path: slopcheck.measure_hotspot(ROOT, path) for path in HOTSPOTS}
        failures = check_baselines(
            baselines, live_hotspots, slopcheck.measure_near_clone_lines(ROOT),
            slopcheck.measure_deletion_counters(ROOT))
        if failures:
            self.fail("\n".join(failures))

    def test_candidate_baseline_only_drifts_in_legal_directions(self):
        path = ROOT / slopcheck.RATCHET_BASELINES
        before = path.read_bytes()
        # History validation belongs to the process-spawning lane. All live
        # measurements here use the candidate checkout without mocks.
        # Owner ruling 2026-10-13: generation refuses every unauthorized
        # ceiling raise itself, so a baseline that is merely stale (a measure
        # tightened, or loc grew within the allowance) is not a landing
        # blocker; it is re-recorded by the next `ratchet-baselines --write`.
        generated, changes = slopcheck.generate_ratchet_baselines(
            ROOT, validate_previous=False)
        self.assertEqual(path.read_bytes(), before, "generation never writes")
        for label, old, new in changes:
            self.assertIsInstance(label, str)
            self.assertTrue(new <= old or label.endswith(" loc"),
                            f"{label}: {old} -> {new} is not a tightening or an allowed loc growth")
        if changes:
            print("structure baseline drift (legal, re-record with ratchet-baselines --write): "
                  + "; ".join(f"{label} {old}->{new}" for label, old, new in changes))


class BaselineGenerationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.subject = "example.py"
        self.hotspot = {"loc": 100, "high_cc_functions": 3, "high_cc_mass": 20}
        self.ceilings = {
            "hotspots": {self.subject: self.hotspot},
            "near_clone_lines": 100,
            **{key: 10 for key in slopcheck.RATCHET_DELETION_MEASURES},
        }
        self.baseline = {"ceilings": self.ceilings}
        self.live = copy.deepcopy(self.ceilings)
        self.ledger = {"records": []}
        for name, value in (
            ("measure_hotspot", lambda *a, **k: self.live["hotspots"][self.subject]),
            ("measure_near_clone_lines", lambda *a, **k: self.live["near_clone_lines"]),
            ("measure_deletion_counters", lambda *a, **k: {
                key: self.live[key] for key in slopcheck.RATCHET_DELETION_MEASURES}),
        ):
            mock = patch.object(slopcheck, name, side_effect=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.path = self.root / slopcheck.RATCHET_BASELINES
        self.path.parent.mkdir(parents=True)

    def generate(self):
        self.path.write_text(json.dumps(self.baseline), encoding="utf-8")
        before = self.path.read_bytes()
        original = copy.deepcopy(self.baseline)
        try:
            return slopcheck.generate_ratchet_baselines(
                self.root, ledger=self.ledger, validate_previous=False)
        finally:
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.baseline, original)

    def authorize(self, subject, measure, value):
        self.ledger["records"].append({
            "kind": "ceiling_authorization", "subject": subject,
            "measure": measure, "ceiling": value,
        })

    def test_literal_loc_boundaries_and_regression(self):
        self.assertEqual(slopcheck.LOC_GROWTH_ALLOWANCE, 50)
        for old, growth in ((100, 1), (100, 50), (4413, 47)):
            for functions, mass in ((2, 19), (3, 20)):
                with self.subTest(old=old, growth=growth, functions=functions):
                    self.hotspot["loc"] = old
                    self.live["hotspots"][self.subject] = {
                        "loc": old + growth, "high_cc_functions": functions,
                        "high_cc_mass": mass,
                    }
                    result, changes = self.generate()
                    self.assertEqual(result["ceilings"], self.live)
                    self.assertIn([f"{self.subject} loc", old, old + growth], changes)
        self.hotspot["loc"] = 100
        self.live["hotspots"][self.subject]["loc"] = 100 + 51
        with self.assertRaisesRegex(ValueError, "loc grew by 51"):
            self.generate()

    def test_measured_complexity_controls_allowance(self):
        for measure in ("high_cc_functions", "high_cc_mass"):
            with self.subTest(measure=measure):
                self.live = copy.deepcopy(self.ceilings)
                self.live["hotspots"][self.subject]["loc"] += 1
                self.live["hotspots"][self.subject][measure] += 1
                self.baseline["observations"] = {"hotspots": {
                    self.subject: {"loc": 101, "high_cc_functions": 0, "high_cc_mass": 0}}}
                # Even separately authorized complexity growth must not make
                # the proposed ceilings eligible for the LOC allowance.
                self.ledger["records"] = []
                self.authorize(self.subject, measure, self.hotspot[measure] + 1)
                with self.assertRaisesRegex(ValueError, "loc grew by 1"):
                    self.generate()
                self.authorize(self.subject, "loc", 101)
                result, _ = self.generate()
                self.assertEqual(result["ceilings"], self.live)

        self.live = copy.deepcopy(self.ceilings)
        self.live["hotspots"][self.subject]["loc"] += 50
        self.ledger["records"] = []
        self.baseline["observations"]["hotspots"][self.subject].update(
            high_cc_functions=999, high_cc_mass=999)
        result, _ = self.generate()
        self.assertEqual(result["ceilings"], self.live)

    def test_other_growth_requires_exact_authorization(self):
        pairs = [(self.subject, measure) for measure in
                 ("loc", "high_cc_functions", "high_cc_mass")]
        pairs += [("repo", measure) for measure in slopcheck.RATCHET_REPO_MEASURES]
        for subject, measure in pairs:
            with self.subTest(subject=subject, measure=measure):
                self.live = copy.deepcopy(self.ceilings)
                entry = self.live if subject == "repo" else self.live["hotspots"][subject]
                entry[measure] += 51 if measure == "loc" else 1
                value = entry[measure]
                self.ledger["records"] = []
                with self.assertRaisesRegex(ValueError, f"{measure} grew by"):
                    self.generate()
                for wrong in (("other", measure, value),
                              (subject, "other", value), (subject, measure, value + 1)):
                    self.ledger["records"] = []
                    self.authorize(*wrong)
                    with self.assertRaisesRegex(ValueError, f"{measure} grew by"):
                        self.generate()
                self.ledger["records"] = []
                self.authorize(subject, measure, value)
                result, changes = self.generate()
                self.assertEqual(result["ceilings"], self.live)
                self.assertEqual(len(changes), 1)

    def test_unchanged_reductions_and_determinism(self):
        unchanged, changes = self.generate()
        self.assertEqual(unchanged["ceilings"], self.ceilings)
        self.assertEqual(changes, [])
        for subject, measure, value in slopcheck._ratchet_pairs(self.live):
            slopcheck.set_ratchet_value({"ceilings": self.live}, subject, measure, value - 1)
        first, changes = self.generate()
        second, repeated_changes = self.generate()
        self.assertEqual(first["ceilings"], self.live)
        self.assertEqual(len(changes), len(list(slopcheck._ratchet_pairs(self.live))))
        self.assertEqual(changes, repeated_changes)
        self.assertEqual(slopcheck.canonical_json(first), slopcheck.canonical_json(second))


if __name__ == "__main__":
    unittest.main()
