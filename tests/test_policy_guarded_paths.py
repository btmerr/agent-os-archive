"""agentos/storage/writer_fence.py takes the guarded lane by default.

Hermetic coverage for the workflow.guarded_paths registry default gaining
the writer-lease enforcement component's path: no process spawning, no
repository fixture copies, only the pure writable-path matching logic.
"""

from __future__ import annotations

from pathlib import Path
import re
import unittest
from unittest import mock

from agentos import invariants as invariants_mod
from agentos import policy as policy_mod
from agentos.service import MissionService

REPO_ROOT = Path(__file__).resolve().parents[1]


class WriterFenceGuardedPathTest(unittest.TestCase):
    def setUp(self):
        self.patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default

    def default_fast_for(self, path):
        with mock.patch.multiple(
            policy_mod,
            get_enum=mock.Mock(return_value="fast"),
            get_globs=mock.Mock(return_value=list(self.patterns)),
        ):
            return MissionService._fast_path_for({"writable_paths": [path]})

    def test_writer_fence_is_not_fast_lane_eligible_under_the_defaults(self):
        self.assertIn("agentos/storage/writer_fence.py", self.patterns)
        self.assertFalse(
            self.default_fast_for("agentos/storage/writer_fence.py"),
            "agentos/storage/writer_fence.py is not guarded by the "
            "workflow.guarded_paths registry default",
        )

    def test_sibling_near_miss_stays_fast_lane_eligible(self):
        """agentos/storage/commands.py sits next to writer_fence.py but is
        not an enforcement component, so the new pattern must not swallow
        it: the guard matches the writer-fence path only, not the whole
        directory."""
        self.assertTrue(
            self.default_fast_for("agentos/storage/commands.py"),
            "agentos/storage/commands.py lost the fast lane under the "
            "registry defaults",
        )

    def test_documented_guarded_paths_row_matches_the_runtime_default(self):
        defaults = [
            line.split("|")[3]
            for line in (REPO_ROOT / "docs" / "OPERATIONS.md").read_text(
                encoding="utf-8").splitlines()
            if line.startswith("| `workflow.guarded_paths` |")
        ]
        self.assertEqual(len(defaults), 1, "expected exactly one registry row")
        documented = re.findall(r"`([^`]+)`", defaults[0])
        self.assertEqual(documented, list(self.patterns))
        self.assertIn("agentos/storage/writer_fence.py", documented)

    def test_writer_fence_is_an_invariant_enforcement_component(self):
        """Confirms the module this mission guards is actually named as an
        AOSV1-004 enforcement component, so the new pattern closes a real
        gap rather than an unused one."""
        modules = {
            component.split(":", 1)[0]
            for entry in invariants_mod.INVARIANTS
            for component in entry.components
        }
        self.assertIn("agentos/storage/writer_fence.py", modules)


if __name__ == "__main__":
    unittest.main()
