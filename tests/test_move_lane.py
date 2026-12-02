"""Move-only lane: deliverable_class: move-only specs verified by
agentos.move_proof at preflight, and checkpoint size thresholds that measure
novel lines instead of the raw diff delta for admitted move-only missions.

Hermetic: every fixture is a tempdir package tree built and torn down per
test, exactly like tests/test_move_proof.py. No repo mutation, no
subprocess, and no dependency on the detached runner supervisor.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import textwrap
import unittest

from agentos.service import MissionService
from agentos.verification_preflight import (
    check_move_only_lane, count_novel_lines, preflight_verification,
)


def _write(root: Path, dotted: str, source: str) -> None:
    path = root / Path(*dotted.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


def _write_inits(root: Path, package: str) -> None:
    parts = package.split(".")
    for depth in range(1, len(parts) + 1):
        init = root / Path(*parts[:depth]) / "__init__.py"
        init.parent.mkdir(parents=True, exist_ok=True)
        if not init.exists():
            init.write_text("", encoding="utf-8")


CALC_BASE = """
    \"\"\"Calculator helpers.\"\"\"

    def helper_kept():
        return 1

    def add(a, b):
        return a + b
    """

CALC_AFTER_MOVE = """
    \"\"\"Calculator helpers.\"\"\"

    def helper_kept():
        return 1
    """

MATHOPS_CLEAN = """
    \"\"\"Moved arithmetic.\"\"\"

    def add(a, b):
        return a + b
    """


def _move_map():
    return {
        "moves": [{
            "old_module": "widgets.calc",
            "new_module": "widgets.mathops",
            "symbols": ["add"],
        }],
        "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
    }


def _payload(move_map=None, *, deliverable_class="move-only"):
    payload = {"goal": "relocate widgets.calc.add", "deliverable_class": deliverable_class}
    if move_map is not None:
        payload["move_map"] = move_map
    return payload


class MoveOnlyLaneTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "base"
        self.candidate = Path(self.tmp.name) / "candidate"
        self.base.mkdir()
        self.candidate.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _codes(self, findings):
        return [f["code"] for f in findings]


class CleanMoveIsApprovableTest(MoveOnlyLaneTestBase):
    """At approval time only the base tree exists; a clean, not-yet-executed
    move-only declaration must not be blocked by the (nonexistent) new
    module — only base-tree grounding violations apply."""

    def test_valid_move_only_spec_passes_preflight(self):
        _write_inits(self.base, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        payload = _payload(_move_map())

        findings = check_move_only_lane(payload, repo_root=str(self.base))

        self.assertEqual(findings, [])

    def test_preflight_verification_admits_it(self):
        _write_inits(self.base, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        payload = _payload(_move_map())

        findings = preflight_verification(
            [["python3", "--version"]], repo_root=str(self.base), payload=payload)

        blocking = [f for f in findings if f["severity"] == "blocking"]
        self.assertEqual(blocking, [])


class MissingMapBlocksTest(MoveOnlyLaneTestBase):
    def test_move_only_declaration_without_map_blocks(self):
        payload = _payload(move_map=None)

        findings = check_move_only_lane(payload, repo_root=str(self.base))

        self.assertEqual(len(findings), 1, findings)
        self.assertEqual(findings[0]["code"], "move_only_map_missing")
        self.assertEqual(findings[0]["severity"], "blocking")

    def test_empty_moves_list_blocks(self):
        payload = _payload(move_map={"moves": []})

        findings = check_move_only_lane(payload, repo_root=str(self.base))

        self.assertEqual(self._codes(findings), ["move_only_map_missing"])


class NonMoveSpecUntouchedTest(MoveOnlyLaneTestBase):
    def test_non_move_spec_is_untouched(self):
        payload = {"goal": "ordinary feature work"}

        findings = check_move_only_lane(
            payload, repo_root="/definitely/does/not/exist")

        self.assertEqual(findings, [])

    def test_missing_deliverable_class_key_is_untouched(self):
        findings = check_move_only_lane({}, repo_root=str(self.base))
        self.assertEqual(findings, [])


class SmuggledLogicBlocksAtShipMirrorTest(MoveOnlyLaneTestBase):
    def test_smuggled_logic_blocks_naming_the_checker_violation(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            def add(a, b):
                return a + b

            def _sneaky_extra():
                return 42
            """)
        payload = _payload(_move_map())

        findings = check_move_only_lane(
            payload, repo_root=str(self.base), candidate_root=str(self.candidate))

        matches = [
            f for f in findings
            if f["code"] == "move_proof.smuggled_content"
            and "_sneaky_extra" in f["message"]
        ]
        self.assertEqual(len(matches), 1, findings)
        self.assertEqual(matches[0]["severity"], "blocking")

    def test_undeclared_file_change_blocks_at_ship_mirror_time(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)
        _write(self.base, "widgets.other", """
            def untouched():
                return 0
            """)
        _write(self.candidate, "widgets.other", """
            def untouched():
                return 999
            """)
        payload = _payload(_move_map())

        findings = check_move_only_lane(
            payload, repo_root=str(self.base), candidate_root=str(self.candidate))

        self.assertIn("move_proof.undeclared_file_change", self._codes(findings))

    def test_clean_completed_move_passes_at_ship_mirror_time(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)
        payload = _payload(_move_map())

        findings = check_move_only_lane(
            payload, repo_root=str(self.base), candidate_root=str(self.candidate))

        self.assertEqual(findings, [])


class NovelLineCountTest(MoveOnlyLaneTestBase):
    def test_counts_only_import_and_dunder_all_lines(self):
        _write_inits(self.candidate, "widgets")
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            import os
            import sys

            __all__ = ["add"]

            def add(a, b):
                return a + b
            """)

        total = count_novel_lines(_move_map(), str(self.candidate))

        self.assertEqual(total, 3)

    def test_missing_new_module_counts_as_zero(self):
        total = count_novel_lines(_move_map(), str(self.candidate))
        self.assertEqual(total, 0)

    def test_non_move_map_counts_as_zero(self):
        self.assertEqual(count_novel_lines(None, str(self.candidate)), 0)


class CheckpointMeasurementTest(MoveOnlyLaneTestBase):
    """The mid-run/completed-run checkpoint size measurement consults
    deliverable_class: a large mechanical delta from relocating files must
    not trip a move-only mission's diff-budget threshold, while a normal
    mission still measures the real, untruncated delta."""

    def _mathops_with_one_novel_line(self):
        _write_inits(self.candidate, "widgets")
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            import os

            def add(a, b):
                return a + b
            """)

    def test_move_only_mission_uses_novel_lines_not_the_mechanical_delta(self):
        self._mathops_with_one_novel_line()
        payload = _payload(_move_map())
        raw_delta = 5000  # a large mechanical delta from moving big files

        threshold_delta = MissionService._checkpoint_threshold_delta(
            payload, str(self.candidate), raw_delta)

        self.assertEqual(threshold_delta, 1)
        self.assertLess(threshold_delta, raw_delta)

    def test_normal_mission_still_measures_the_raw_delta(self):
        self._mathops_with_one_novel_line()
        payload = {"goal": "ordinary feature work"}
        raw_delta = 5000

        threshold_delta = MissionService._checkpoint_threshold_delta(
            payload, str(self.candidate), raw_delta)

        self.assertEqual(threshold_delta, raw_delta)

    def test_stats_dict_swap_preserves_files_and_only_the_added_count(self):
        self._mathops_with_one_novel_line()
        payload = _payload(_move_map())
        stats = {"files": ["widgets/calc.py", "widgets/mathops.py"],
                 "lines_added": 5000, "lines_removed": 4990}

        threshold_stats = MissionService._checkpoint_threshold_stats(
            payload, str(self.candidate), stats)

        self.assertEqual(threshold_stats["files"], stats["files"])
        self.assertEqual(threshold_stats["lines_added"], 1)
        self.assertEqual(threshold_stats["lines_removed"], 0)
        # The original stats dict is untouched — the raw delta still lands
        # in evidence for the record.
        self.assertEqual(stats["lines_added"], 5000)
        self.assertEqual(stats["lines_removed"], 4990)

    def test_normal_mission_stats_dict_is_returned_unchanged(self):
        payload = {"goal": "ordinary feature work"}
        stats = {"files": ["a.py"], "lines_added": 5000, "lines_removed": 4990}

        threshold_stats = MissionService._checkpoint_threshold_stats(
            payload, str(self.candidate), stats)

        self.assertIs(threshold_stats, stats)


if __name__ == "__main__":
    unittest.main()
