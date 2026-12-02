"""Enforce approved complexity ceilings. Reductions need no bookkeeping."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
BASELINES_PATH = TOOLS / "slopcheck_baselines.json"
DEBT_LEDGER_PATH = TOOLS / "slopcheck_debt_ledger.json"

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import slopcheck  # noqa: E402

# Declared hotspots — the three sinks named by the constitution review,
# plus the four next-largest modules pinned by the 2026-08-27 review so
# they cannot sprawl untolled the way service.py did.
HOTSPOTS = (
    "agentos/service.py",
    "agentos/server.py",
    "agentos/web/app.js",
    "agentos/brain.py",
    "agentos/runner/verify.py",
    "agentos/attention.py",
    "agentos/scoreboard.py",
)

# Measure keys ratcheted per hotspot (stable subset of slopcheck output).
HOTSPOT_MEASURES = ("loc", "high_cc_functions", "high_cc_mass")


GROWTH_LEGAL_MOVES = (
    "Legal moves: shrink the code so the live measure returns to or below "
    "the baseline, or raise the baseline ceiling only with a matching "
    "owner-decision authorization in tools/slopcheck_debt_ledger.json as "
    "a deliberate owner-reviewed diff. A file's loc may exceed its ceiling "
    f"by up to {slopcheck.LOC_GROWTH_ALLOWANCE} lines, and that loc ceiling "
    "may be raised by as much without authorization, while the file's "
    "complexity stays within its ceilings."
)



def load_baselines(path: Path = BASELINES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_test_gate_tool():
    # Load BY PATH under a private name, same as tests/test_gate.py's own
    # load_test_gate(): a bare `import test_gate` is ambiguous because
    # tests/test_gate.py owns the same module name, so in a whole-tree run
    # whichever imports first would win the sys.modules cache.
    spec = importlib.util.spec_from_file_location(
        "test_gate_tool_structure_ratchet", TOOLS / "test_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def measure_hotspot(path: str, root: Path = ROOT) -> dict:
    """Live slopcheck measures for one hotspot file."""
    return slopcheck.measure_hotspot(root, path)


def measure_near_clone_lines(root: Path = ROOT) -> int:
    """Repo-wide near-clone line count (python + clone-only languages)."""
    return slopcheck.measure_near_clone_lines(root)


def check_measure(
    subject: str,
    measure: str,
    live,
    baseline,
) -> str | None:
    """Only exceeding an approved ceiling is a regression."""
    if live > baseline:
        delta = live - baseline
        return (
            f"structure ratchet: {subject} {measure} grew by {delta} "
            f"(live {live} > baseline {baseline}). {GROWTH_LEGAL_MOVES}"
        )
    return None


def check_baselines(baselines: dict, live_hotspots: dict,
                    live_near_clones: int,
                    live_deletion_counters: dict | None = None) -> list[str]:
    """Compare recorded baselines to live measures; return failure messages."""
    failures: list[str] = []
    ceilings = slopcheck.ratchet_values(baselines, "ceilings")
    recorded_hotspots = ceilings.get("hotspots") or {}
    for path in HOTSPOTS:
        if path not in recorded_hotspots:
            failures.append(
                f"structure ratchet: hotspot {path!r} missing from baselines")
            continue
        recorded = recorded_hotspots[path]
        live = live_hotspots[path]
        for measure in HOTSPOT_MEASURES:
            if measure not in recorded:
                failures.append(
                    f"structure ratchet: {path} missing baseline measure "
                    f"{measure!r}")
                continue
            if measure == "loc" and slopcheck.loc_growth_allowed(
                    live[measure] - recorded[measure], live, recorded):
                continue
            failure = check_measure(
                path, measure, live[measure], recorded[measure])
            if failure is not None:
                failures.append(failure)
    if "near_clone_lines" not in ceilings:
        failures.append(
            "structure ratchet: near_clone_lines missing from baselines")
    else:
        failure = check_measure(
            "repo", "near_clone_lines", live_near_clones,
            ceilings["near_clone_lines"])
        if failure is not None:
            failures.append(failure)
    if live_deletion_counters is not None:
        for measure in slopcheck.RATCHET_DELETION_MEASURES:
            if measure not in ceilings:
                failures.append(
                    f"structure ratchet: {measure} missing from ceilings")
                continue
            failure = check_measure(
                "repo", measure, live_deletion_counters[measure],
                ceilings[measure])
            if failure is not None:
                failures.append(failure)
    return failures


class MechanismTest(unittest.TestCase):
    """Ratchet check logic, proven with injected measures (no repo mutation)."""

    def test_growth_fails_naming_measure_and_legal_moves(self):
        failure = check_measure(
            "agentos/service.py", "loc", live=11000, baseline=10398)
        self.assertIsNotNone(failure)
        self.assertIn("agentos/service.py", failure)
        self.assertIn("loc", failure)
        self.assertIn("grew", failure)
        self.assertIn("11000", failure)
        self.assertIn("10398", failure)
        self.assertIn("shrink the code", failure)
        self.assertIn("raise the baseline", failure)
        self.assertIn("owner-reviewed", failure)

    def test_high_cc_growth_names_the_measure(self):
        failure = check_measure(
            "agentos/server.py", "high_cc_functions", live=20, baseline=14)
        self.assertIsNotNone(failure)
        self.assertIn("high_cc_functions", failure)
        self.assertIn("grew by 6", failure)
        self.assertIn("Legal moves", failure)

    def test_reduction_passes_without_rerecording(self):
        self.assertIsNone(check_measure(
            "agentos/service.py", "loc", live=9000, baseline=10398))

    def test_exact_match_passes(self):
        self.assertIsNone(check_measure(
            "agentos/service.py", "loc", live=10398, baseline=10398))
        self.assertIsNone(check_measure(
            "agentos/server.py", "high_cc_mass",
            live=1891.4341, baseline=1891.4341))

    def test_near_clone_growth_fails(self):
        failure = check_measure(
            "repo", "near_clone_lines", live=4000, baseline=3648)
        self.assertIsNotNone(failure)
        self.assertIn("near_clone_lines", failure)
        self.assertIn("grew", failure)
        self.assertIn("Legal moves", failure)

    def test_only_production_clones_are_ratcheted(self):
        # Shared setup in a second test case once failed a landing (+12 clone
        # lines); test clones are advisory, production duplicates still count
        # (PR #1248, change 2).
        body = "".join(f"    value_{n} = compute_something_long(argument_{n})\n" for n in range(8))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def write(path, text):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
            write("agentos/one.py", "def one():\n" + body)
            write("tests/test_a.py", "def test_a():\n" + body.replace("value_", "seen_"))
            write("tests/test_b.py", "def test_b():\n" + body.replace("value_", "seen_"))
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            self.assertEqual(slopcheck.measure_near_clone_lines(root), 0)
            self.assertGreater(slopcheck.measure_test_near_clone_lines(root), 0)
            write("agentos/two.py", "def two():\n" + body)  # a duplicated production implementation
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            self.assertGreater(slopcheck.measure_near_clone_lines(root), 0)

    def test_fewer_clones_pass_without_rerecording(self):
        self.assertIsNone(check_measure(
            "repo", "near_clone_lines", live=3000, baseline=3648))

    def test_check_baselines_reports_injected_growth(self):
        baselines = {
            "hotspots": {
                path: {
                    "loc": 100,
                    "high_cc_functions": 1,
                    "high_cc_mass": 10.0,
                }
                for path in HOTSPOTS
            },
            "near_clone_lines": 50,
        }
        live_hotspots = {
            path: {
                "loc": 100 if path != HOTSPOTS[0] else 151,
                "high_cc_functions": 1,
                "high_cc_mass": 10.0,
            }
            for path in HOTSPOTS
        }
        failures = check_baselines(baselines, live_hotspots, live_near_clones=50)
        self.assertTrue(any("grew" in f and HOTSPOTS[0] in f for f in failures))
        self.assertTrue(any("loc" in f for f in failures))

    def _loc_case(self, loc, high_cc_mass=10.0):
        baselines = {"hotspots": {path: {"loc": 100, "high_cc_functions": 1,
                                         "high_cc_mass": 10.0} for path in HOTSPOTS},
                     "near_clone_lines": 50}
        live = {path: dict(baselines["hotspots"][path]) for path in HOTSPOTS}
        live[HOTSPOTS[0]].update(loc=loc, high_cc_mass=high_cc_mass)
        return check_baselines(baselines, live, live_near_clones=50)

    def test_small_loc_growth_passes_while_complexity_holds(self):
        self.assertEqual(self._loc_case(100 + slopcheck.LOC_GROWTH_ALLOWANCE), [])

    def test_loc_growth_beyond_allowance_fails(self):
        failures = self._loc_case(101 + slopcheck.LOC_GROWTH_ALLOWANCE)
        self.assertTrue(any("loc grew" in f for f in failures), failures)

    def test_loc_growth_with_complexity_growth_fails_both(self):
        failures = self._loc_case(110, high_cc_mass=11.0)
        self.assertTrue(any("loc grew" in f for f in failures), failures)
        self.assertTrue(any("high_cc_mass grew" in f for f in failures), failures)

    def test_small_loc_ceiling_raise_needs_no_authorization(self):
        ledger = {"records": []}
        def ceilings(loc, mass=10.0):
            return {"ceilings": {"hotspots": {"a.js": {
                "loc": loc, "high_cc_functions": 0, "high_cc_mass": mass}}}}
        allowance = slopcheck.LOC_GROWTH_ALLOWANCE
        self.assertEqual(slopcheck.ceiling_growth_failures(
            ceilings(100 + allowance), ceilings(100), ledger), [])
        self.assertTrue(slopcheck.ceiling_growth_failures(
            ceilings(101 + allowance), ceilings(100), ledger))
        # A complexity raise still needs authorization and voids the allowance.
        raised = slopcheck.ceiling_growth_failures(
            ceilings(110, mass=11.0), ceilings(100), ledger)
        self.assertTrue(any("loc ceiling" in f for f in raised), raised)
        self.assertTrue(any("high_cc_mass ceiling" in f for f in raised), raised)

    def test_check_baselines_accepts_reductions(self):
        baselines = {
            "hotspots": {
                path: {
                    "loc": 200,
                    "high_cc_functions": 1,
                    "high_cc_mass": 10.0,
                }
                for path in HOTSPOTS
            },
            "near_clone_lines": 100,
        }
        live_hotspots = {
            path: {
                "loc": 100,
                "high_cc_functions": 1,
                "high_cc_mass": 10.0,
            }
            for path in HOTSPOTS
        }
        failures = check_baselines(baselines, live_hotspots, live_near_clones=50)
        self.assertEqual(failures, [])


class LiveBaselinesTest(unittest.TestCase):
    """Current tree must stay within the approved ceilings."""


    def test_baselines_cover_declared_hotspots_and_near_clones(self):
        baselines = load_baselines()
        ceilings = baselines["ceilings"]
        for path in HOTSPOTS:
            self.assertIn(path, ceilings["hotspots"])
            entry = ceilings["hotspots"][path]
            for measure in HOTSPOT_MEASURES:
                self.assertIn(measure, entry)
        self.assertIn("near_clone_lines", ceilings)
        self.assertIsInstance(ceilings["near_clone_lines"], int)
        for measure in slopcheck.RATCHET_DELETION_MEASURES:
            self.assertIsInstance(ceilings[measure], int)

    def test_live_measures_stay_within_ceilings(self):
        baselines = load_baselines()
        live_hotspots = {path: measure_hotspot(path) for path in HOTSPOTS}
        live_near = measure_near_clone_lines()
        live_deletion = slopcheck.measure_deletion_counters(ROOT)
        failures = check_baselines(
            baselines, live_hotspots, live_near, live_deletion)
        previous = slopcheck.previous_ratchet_baselines(ROOT, baselines)
        if previous is not None:
            failures.extend(slopcheck.ceiling_growth_failures(
                baselines, previous,
                slopcheck.load_debt_ledger(DEBT_LEDGER_PATH)))
        if failures:
            self.fail("\n".join(failures))

    def test_debt_ledger_is_bounded_and_well_formed(self):
        ledger = slopcheck.load_debt_ledger(DEBT_LEDGER_PATH)
        self.assertLessEqual(len(ledger["records"]), 128)
        self.assertLessEqual(DEBT_LEDGER_PATH.stat().st_size, 128 * 1024)

    def test_lane_registered_exactly_once_in_test_gate(self):
        # Load tools/test_gate.py BY PATH. A bare `import test_gate` is
        # ambiguous: tests/test_gate.py owns the same module name, so in a
        # whole-tree run whichever imports first wins the sys.modules cache
        # and this test reads the wrong module (AttributeError on
        # CANONICAL_LANES). Path loading under a private name is immune to
        # import order.
        import json as _json
        manifest = _json.loads(
            (TOOLS.parent / "tests" / "gate_manifest.json").read_text())
        mapped = [
            module
            for lane in manifest["canonical_lanes"]
            for module in lane
        ]
        self.assertEqual(
            mapped.count("test_structure_ratchet"), 1,
            "test_structure_ratchet must appear exactly once in "
            "tests/gate_manifest.json canonical_lanes")

    def test_canonical_lane_count_matches_shard_count(self):
        # The committed manifest's top-level lane count must stay exactly
        # aligned with the gate's fixed SHARD_COUNT: tools/test_gate.py's
        # partition_modules already raises at gate runtime on a mismatch,
        # but only after a divergent manifest has landed. This ratchet
        # catches it earlier, in the always-run structure-ratchet lane.
        import json as _json
        manifest = _json.loads(
            (TOOLS.parent / "tests" / "gate_manifest.json").read_text())
        lane_count = len(manifest["canonical_lanes"])
        shard_count = _load_test_gate_tool().SHARD_COUNT
        self.assertEqual(
            lane_count, shard_count,
            f"tests/gate_manifest.json canonical_lanes has {lane_count} "
            f"top-level lane(s) but tools/test_gate.py SHARD_COUNT is "
            f"{shard_count}; keep the committed manifest's lane count "
            "exactly equal to SHARD_COUNT (rebalance lanes, never add or "
            "drop a top-level lane, to change SHARD_COUNT)")


class TrackedIndexListingTest(unittest.TestCase):
    """The git-free index reader must list exactly what git ls-files lists."""

    def test_index_listing_equals_git_ls_files(self):
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files"], capture_output=True,
            text=True, check=True).stdout.splitlines()
        self.assertEqual(slopcheck.tracked_paths(ROOT), listed)
        self.assertEqual(
            slopcheck.tracked_listing(ROOT, ["agentos/runner", "tools/slopcheck.py"]),
            [path for path in listed
             if path.startswith("agentos/runner/") or path == "tools/slopcheck.py"])


class WorktreeCorpusTest(unittest.TestCase):
    """load_worktree must source files from `git ls-files`, not the directory
    tree, so untracked content in an editing checkout can never move
    near_clone_lines or hotspot measures."""

    @staticmethod
    def _init_repo(repo: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "user.name", "Test"], cwd=repo, check=True)

    def test_untracked_junk_does_not_move_worktree_measures(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._init_repo(repo)
            pkg = repo / "pkg"
            pkg.mkdir()
            (pkg / "a.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            (pkg / "b.py").write_text(
                "def sub(a, b):\n    return a - b\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(
                ["git", "commit", "-q", "-m", "tracked corpus"],
                cwd=repo, check=True)

            before_corpus = slopcheck.load_worktree(repo, ["."], [])
            before_report = slopcheck.analyze(before_corpus)

            junk = repo / "untracked_junk"
            junk.mkdir()
            clone_block = (
                "def clone_target(a, b, c):\n"
                "    total = a + b + c\n"
                "    total *= 2\n"
                "    total -= 1\n"
                "    return total\n"
            )
            for i in range(5):
                (junk / f"dup_{i}.py").write_text(
                    clone_block * 10, encoding="utf-8")

            after_corpus = slopcheck.load_worktree(repo, ["."], [])
            after_report = slopcheck.analyze(after_corpus)

            self.assertEqual(before_corpus, after_corpus)
            self.assertEqual(before_report, after_report)


if __name__ == "__main__":
    unittest.main()
