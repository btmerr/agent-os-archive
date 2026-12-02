"""move_proof: fixture-tree proofs, one per violation class, plus determinism.

Hermetic: every fixture is a tempdir package tree built and torn down per
test. No repo mutation, no subprocess, no network.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import textwrap
import unittest

from agentos.move_proof import verify_move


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


class MoveProofTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "base"
        self.candidate = Path(self.tmp.name) / "candidate"
        self.base.mkdir()
        self.candidate.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _kinds(self, report):
        return {v["kind"] for v in report["violations"]}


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


class CleanMoveTest(MoveProofTestBase):
    def _move_map(self):
        return {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

    def test_clean_move_passes(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])

    def test_determinism(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)

        move_map = self._move_map()
        first = verify_move(move_map, self.base, self.candidate)
        second = verify_move(move_map, self.base, self.candidate)

        self.assertEqual(first, second)


class EditedDuringMoveTest(MoveProofTestBase):
    def test_edited_during_move_fails_naming_symbol(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            def add(a, b):
                return a * b
            """)
        move_map = {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

        report = verify_move(move_map, self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "symbol_changed_during_move" and v["symbol"] == "add"
        ]
        self.assertEqual(len(matches), 1, report["violations"])


class UndeclaredFileChangeTest(MoveProofTestBase):
    def test_undeclared_file_change_fails(self):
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
        move_map = {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

        report = verify_move(move_map, self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "undeclared_file_change"
            and v["module"] == "widgets/other.py"
        ]
        self.assertEqual(len(matches), 1, report["violations"])


class SmuggledContentTest(MoveProofTestBase):
    def _base_move_map(self):
        return {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

    def test_smuggled_logic_fails_structural_check(self):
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

        report = verify_move(self._base_move_map(), self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "smuggled_content" and v["symbol"] == "_sneaky_extra"
        ]
        self.assertEqual(len(matches), 1, report["violations"])

    def test_smuggled_logic_fails_novel_line_accounting(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        # Only imports/__all__ count toward the novel-line budget; pad past a
        # tight cap with legitimate-shaped, but excessive, import surface.
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            import os
            import sys
            import json

            __all__ = ["add"]

            def add(a, b):
                return a + b
            """)
        move_map = dict(self._base_move_map(), max_novel_lines=2)

        report = verify_move(move_map, self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "novel_line_budget_exceeded"
            and v["module"] == "widgets.mathops"
        ]
        self.assertEqual(len(matches), 1, report["violations"])


class MockPatchRewriteTest(MoveProofTestBase):
    def _move_map(self):
        return {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

    def _base_tree(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", """
            \"\"\"Calculator helpers.\"\"\"

            def helper_kept():
                return 1

            def add(a, b):
                from unittest import mock
                with mock.patch("widgets.calc.helper_kept"):
                    return a + b
            """)
        _write(self.candidate, "widgets.calc", """
            \"\"\"Calculator helpers.\"\"\"

            def helper_kept():
                return 1
            """)

    def test_declared_rewrite_passes(self):
        self._base_tree()
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            def add(a, b):
                from unittest import mock
                with mock.patch("widgets.mathops.helper_kept"):
                    return a + b
            """)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])

    def test_undeclared_rewrite_fails(self):
        self._base_tree()
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            def add(a, b):
                from unittest import mock
                with mock.patch("widgets.other.helper_kept"):
                    return a + b
            """)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "symbol_changed_during_move" and v["symbol"] == "add"
        ]
        self.assertEqual(len(matches), 1, report["violations"])


class ImportCycleTest(MoveProofTestBase):
    def test_import_cycle_fails(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            import widgets.trig

            def add(a, b):
                return a + b
            """)
        _write(self.candidate, "widgets.trig", """
            \"\"\"Unrelated module the move introduces a cycle through.\"\"\"

            import widgets.mathops

            def sin_ish(x):
                return x
            """)
        move_map = {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

        report = verify_move(move_map, self.base, self.candidate)

        self.assertFalse(report["ok"])
        self.assertIn("import_cycle", self._kinds(report))


CALC_AFTER_MOVE_WITH_IMPORT = """
    \"\"\"Calculator helpers.\"\"\"

    from widgets.mathops import add

    def helper_kept():
        return 1
    """

CALC_AFTER_MOVE_WITH_IMPORT_AND_EXTRA = """
    \"\"\"Calculator helpers.\"\"\"

    from widgets.mathops import add

    def helper_kept():
        return 1

    def sneaky():
        return 999
    """

CALC_AFTER_MOVE_WRONG_IMPORT = """
    \"\"\"Calculator helpers.\"\"\"

    from widgets.mathops import subtract

    def helper_kept():
        return 1
    """


class ReplacementImportTest(MoveProofTestBase):
    """Regression fixtures for the pilot's exact shape: a move that leaves a
    ``from new_module import Symbol`` behind in the old module."""

    def _move_map(self):
        return {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

    def test_replacement_import_passes(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE_WITH_IMPORT)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])

    def test_replacement_import_plus_extra_function_fails(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE_WITH_IMPORT_AND_EXTRA)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "old_module_changed_beyond_move"
            and v["module"] == "widgets.calc"
        ]
        self.assertEqual(len(matches), 1, report["violations"])

    def test_replacement_import_of_undeclared_symbol_fails(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE_WRONG_IMPORT)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertFalse(report["ok"])
        matches = [
            v for v in report["violations"]
            if v["kind"] == "old_module_changed_beyond_move"
            and v["module"] == "widgets.calc"
        ]
        self.assertEqual(len(matches), 1, report["violations"])


A_TOP_LEVEL_IMPORTS_B = """
    \"\"\"A.\"\"\"

    import widgets.b

    def use_b():
        return widgets.b.VALUE
    """

B_TOP_LEVEL_IMPORTS_A = """
    \"\"\"B.\"\"\"

    import widgets.a

    def use_a():
        return widgets.a.VALUE
    """

A_FUNCTION_LOCAL_IMPORTS_B = """
    \"\"\"A.\"\"\"

    def use_b():
        import widgets.b
        return widgets.b.VALUE
    """

B_FUNCTION_LOCAL_IMPORTS_A = """
    \"\"\"B.\"\"\"

    def use_a():
        import widgets.a
        return widgets.a.VALUE
    """


class ImportCycleRegressionTest(MoveProofTestBase):
    """Regression fixtures for the pilot's exact shape: cycles must be
    compared against base, and only module-level imports count."""

    def _move_map(self):
        return {
            "moves": [{
                "old_module": "widgets.calc",
                "new_module": "widgets.mathops",
                "symbols": ["add"],
            }],
            "allowed_path_rewrites": [["widgets.calc", "widgets.mathops"]],
        }

    def test_preexisting_cycle_unchanged_by_move_passes(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)
        for root in (self.base, self.candidate):
            _write(root, "widgets.a", A_TOP_LEVEL_IMPORTS_B)
            _write(root, "widgets.b", B_TOP_LEVEL_IMPORTS_A)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])

    def test_candidate_only_new_cycle_fails(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", """
            \"\"\"Moved arithmetic.\"\"\"

            import widgets.trig

            def add(a, b):
                return a + b
            """)
        _write(self.candidate, "widgets.trig", """
            \"\"\"Unrelated module the move introduces a cycle through.\"\"\"

            import widgets.mathops

            def sin_ish(x):
                return x
            """)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertFalse(report["ok"])
        self.assertIn("import_cycle", self._kinds(report))

    def test_function_local_mutual_imports_only_passes(self):
        _write_inits(self.base, "widgets")
        _write_inits(self.candidate, "widgets")
        _write(self.base, "widgets.calc", CALC_BASE)
        _write(self.candidate, "widgets.calc", CALC_AFTER_MOVE)
        _write(self.candidate, "widgets.mathops", MATHOPS_CLEAN)
        for root in (self.base, self.candidate):
            _write(root, "widgets.a", A_FUNCTION_LOCAL_IMPORTS_B)
            _write(root, "widgets.b", B_FUNCTION_LOCAL_IMPORTS_A)

        report = verify_move(self._move_map(), self.base, self.candidate)

        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
