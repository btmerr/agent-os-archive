"""Offline contracts for operator tools; no eval cells or browsers are launched."""
from pathlib import Path
import unittest
from unittest.mock import Mock

from tools import verify_mobile_layout as mobile


class MobileLayoutValidatorTest(unittest.TestCase):
    def test_accepts_contained_measurements_and_rejects_each_layout_defect(self):
        # Geometry is fixture input. These checks protect the validator;
        # rendered CSS proof remains tools/verify_mobile_layout.py's job.
        good = {"width": 320, "scroll": 320, "boxes": [{"left": 0, "right": 320, "height": 44}]}
        for label, geometry, error in (
            ("contained", good, None),
            ("overflow", {**good, "scroll": 400}, "overflow"),
            ("clipped", {**good, "boxes": [{"left": -4, "right": 316, "height": 44}]}, "outside"),
            ("small target", {**good, "boxes": [{"left": 0, "right": 320, "height": 30}]}, "touch target"),
        ):
            with self.subTest(label=label):
                page = Mock()
                page.evaluate.return_value = geometry
                if error:
                    with self.assertRaisesRegex(AssertionError, error):
                        mobile.assert_contained(page, ".fixture { display: block; }")
                else:
                    mobile.assert_contained(page, ".fixture { display: block; }")
                    self.assertIn(mobile.CONTENT, page.set_content.call_args.args[0])


class FixedSpecGeneratorTest(unittest.TestCase):
    """tools/gen_sweqb_fixed_specs.py builds complete submit_spec bodies."""

    def _generator(self):
        import importlib.util
        path = Path(__file__).resolve().parents[1] / "tools" / "gen_sweqb_fixed_specs.py"
        spec = importlib.util.spec_from_file_location("gen_sweqb_fixed_specs_contract", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_each_task_becomes_a_complete_spec_with_language_verification(self):
        generator = self._generator()
        manifest = {"tasks": [
            {"task_id": 7, "public_metadata": {
                "repo": "example/blocky", "language": "Go",
                "issue": "Panic on empty config\nSteps: run with no file"}},
            {"task_id": "ts-1", "public_metadata": {"repo": "example/web", "language": "TypeScript"}},
        ]}
        specs = generator.build_fixed_specs(manifest)
        self.assertEqual(set(specs), {"7", "ts-1"})
        go = specs["7"]
        self.assertEqual(go["goal"], "Fix the reported defect in example/blocky: Panic on empty config")
        self.assertEqual(go["verification_commands"], [["go", "build", "./..."], ["git", "diff", "--check"]])
        self.assertEqual(go["writable_paths"], ["."])
        self.assertEqual(go["limits"], generator._LIMITS)
        self.assertIsNot(go["limits"], generator._LIMITS)
        for key in ("goal", "outcome", "why", "included_scope", "excluded_scope",
                    "success_criteria", "delivery", "instructions"):
            self.assertTrue(go[key], key)
        ts = specs["ts-1"]
        self.assertEqual(ts["goal"], "Fix the reported defect in example/web: ts-1")
        self.assertEqual(ts["verification_commands"], [["git", "diff", "--check"]])

    def test_unknown_language_falls_back_to_diff_check_only(self):
        generator = self._generator()
        specs = generator.build_fixed_specs({"tasks": [
            {"task_id": "x", "public_metadata": {"repo": "r", "language": "Zig", "issue": "Bug"}}]})
        self.assertEqual(specs["x"]["verification_commands"], [["git", "diff", "--check"]])
