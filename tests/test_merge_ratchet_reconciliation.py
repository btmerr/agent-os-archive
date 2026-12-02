"""Merge-time structure-ratchet baseline reconciliation.

Two independently-approved missions can each legally move the SAME shared
tools/slopcheck_baselines.json ratchet measure against their own base. When
the second one composes onto a main tip that already carries the first
one's already-merged change, git's own textual merge conflicts on that
exact JSON line even though neither mission did anything wrong. This lane
proves agentos.runner.deliver.reconcile_ratchet_conflict auto-corrects that
conflict to the real measured composed-tree value with structured,
machine-authored provenance and no operator/manual JSON edit — and that it
still refuses (falls back to the existing manual textual_conflicts remedy)
when the composed drift is not fully explained by the two missions' own
recorded deltas.

Hermetic: real local git repositories only, no GitHub/gh, following the
WorktreeCorpusTest pattern in tests/test_structure_ratchet.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import slopcheck  # noqa: E402

from agentos.runner.deliver import (  # noqa: E402
    RATCHET_BASELINES_PATH, reconcile_ratchet_conflict,
)

BASE_BASELINES = {
    "hotspots": {},
    "near_clone_lines": 0,
    "update_rule": "shrink-and-record, never grow. Each measure may shrink; "
                   "never grow.",
}


def _clone_block(marker: str, width: int) -> str:
    """A >=6-significant-line function body, unique per ``marker``, that
    slopcheck's clone detector flags when repeated verbatim across files."""
    body = "\n".join(
        f"    total_{marker}_{i} = value * {i + width}" for i in range(6))
    return f"def compute_{marker}(value):\n{body}\n    return total_{marker}_5\n"


def git(root, *args):
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=False,
    )
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


class MergeRatchetReconciliationTest(unittest.TestCase):
    """Real hermetic two-branch git fixture; no repo mutation."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")

        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "base.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "tools").mkdir()
        self._write_baselines(BASE_BASELINES)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base_tip = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(slopcheck.measure_near_clone_lines(self.repo), 0)

    def _write_baselines(self, payload: dict) -> None:
        (self.repo / RATCHET_BASELINES_PATH).write_text(
            json.dumps(payload, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")

    def _grow_branch(self, name: str, marker: str, width: int, repeats: int) -> str:
        """New branch off base_tip that adds ``repeats`` clone-duplicated
        files and correctly re-records near_clone_lines against ITS OWN
        base — an ordinary single-mission ratchet update."""
        git(self.repo, "checkout", "-q", "-b", name, self.base_tip)
        block = _clone_block(marker, width)
        for i in range(repeats):
            (self.repo / "pkg" / f"{marker}_{i}.py").write_text(
                block, encoding="utf-8")
        # load_worktree sources from `git ls-files` (tracked content only,
        # matching production's stat-cache tolerance) — stage the new files
        # before measuring, exactly like a real mission's own re-record.
        git(self.repo, "add", "-A")
        live = slopcheck.measure_near_clone_lines(self.repo)
        self.assertGreater(live, 0)
        self._write_baselines({**BASE_BASELINES, "near_clone_lines": live})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", f"grow {marker}")
        return git(self.repo, "rev-parse", "HEAD")

    def _conflicted_scratch(self, *, candidate: str, base: str) -> Path:
        scratch = Path(self.temp.name) / "scratch"
        git(self.repo, "worktree", "add", "-q", "--detach",
            str(scratch), candidate)
        merge = subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "merge", "--no-edit", base],
            cwd=scratch, text=True, capture_output=True,
        )
        self.assertNotEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        conflicts = sorted(filter(None, subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=scratch, text=True, capture_output=True, check=True,
        ).stdout.splitlines()))
        self.assertEqual(conflicts, [RATCHET_BASELINES_PATH])
        return scratch

    def test_auto_corrects_when_composed_drift_is_fully_explained(self):
        a_tip = self._grow_branch("mission_a", "alpha", 0, 3)
        b_tip = self._grow_branch("mission_b", "beta", 100, 2)
        live_a = slopcheck.measure_near_clone_lines(self.repo, revision=a_tip)
        live_b = slopcheck.measure_near_clone_lines(self.repo, revision=b_tip)
        self.assertNotEqual(live_a, live_b)
        scratch = self._conflicted_scratch(candidate=b_tip, base=a_tip)

        resolution = reconcile_ratchet_conflict(
            self.repo, scratch, candidate=b_tip, base=a_tip)

        self.assertIsNotNone(resolution)
        self.assertEqual(len(resolution["reconciled"]), 1)
        entry = resolution["reconciled"][0]
        self.assertEqual(entry["subject"], "repo")
        self.assertEqual(entry["measure"], "near_clone_lines")
        self.assertEqual(entry["measured_composed"], live_a + live_b)
        self.assertEqual(entry["expected_composed"], live_a + live_b)
        self.assertEqual(entry["mission_delta"], live_b)

        merged = json.loads(resolution["content"])
        self.assertEqual(merged["near_clone_lines"], live_a + live_b)
        self.assertIn("_merge_reconciliations", merged)
        provenance = merged["_merge_reconciliations"][-1]
        self.assertEqual(
            provenance["kind"], "structure_ratchet_merge_reconciliation")
        self.assertEqual(provenance["candidate"], b_tip)
        self.assertEqual(provenance["main_tip"], a_tip)
        self.assertEqual(provenance["measures"], resolution["reconciled"])

        # No operator/manual JSON edit: stage and finish the merge exactly
        # as GitHubDraftRemote.prospective_merge_gate does, then prove the
        # finalized composed tree needs no follow-up correction — its
        # baseline sits exactly on the real measurement.
        (scratch / RATCHET_BASELINES_PATH).write_text(
            resolution["content"], encoding="utf-8")
        git(scratch, "add", RATCHET_BASELINES_PATH)
        git(scratch, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "-q", "--no-edit")
        composed_live = slopcheck.measure_near_clone_lines(scratch)
        recorded = json.loads(
            (scratch / RATCHET_BASELINES_PATH).read_text(encoding="utf-8"))
        self.assertEqual(composed_live, recorded["near_clone_lines"])

    def test_fails_closed_when_composed_drift_is_unexplained(self):
        a_tip = self._grow_branch("mission_a2", "gamma", 0, 3)
        b_tip = self._grow_branch("mission_b2", "delta", 100, 2)
        scratch = self._conflicted_scratch(candidate=b_tip, base=a_tip)
        before = (scratch / RATCHET_BASELINES_PATH).read_bytes()

        # Growth the two missions' own recorded deltas do not explain: a
        # third clone pair added straight onto the composed tree, standing
        # in for any unaccounted-for drift (a mis-recorded delta, a third
        # concurrent change, and so on).
        mystery = _clone_block("mystery", 500)
        (scratch / "pkg" / "mystery_0.py").write_text(mystery, encoding="utf-8")
        (scratch / "pkg" / "mystery_1.py").write_text(mystery, encoding="utf-8")
        subprocess.run(
            ["git", "add", "pkg/mystery_0.py", "pkg/mystery_1.py"],
            cwd=scratch, check=True, capture_output=True,
        )

        resolution = reconcile_ratchet_conflict(
            self.repo, scratch, candidate=b_tip, base=a_tip)

        self.assertIsNone(resolution)
        self.assertEqual(
            (scratch / RATCHET_BASELINES_PATH).read_bytes(), before,
            "a refused reconciliation must never touch the conflicted file")

    def test_unrelated_same_key_collision_is_never_auto_resolved(self):
        """A conflict on the ratchet baselines file caused by two sides
        editing the SAME non-ratchet key differently (not a ratchet-measure
        move at all) must never be silently resolved by picking one side —
        only an arithmetically explained ratchet-measure move is eligible."""
        git(self.repo, "checkout", "-q", "-b", "mission_c", self.base_tip)
        self._write_baselines({**BASE_BASELINES, "update_rule": "rule c"})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "edit update_rule c")
        c_tip = git(self.repo, "rev-parse", "HEAD")

        git(self.repo, "checkout", "-q", "-b", "mission_d", self.base_tip)
        self._write_baselines({**BASE_BASELINES, "update_rule": "rule d"})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "edit update_rule d")
        d_tip = git(self.repo, "rev-parse", "HEAD")

        scratch = Path(self.temp.name) / "scratch-unrelated"
        git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), d_tip)
        merge = subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "merge", "--no-edit", c_tip],
            cwd=scratch, text=True, capture_output=True,
        )
        self.assertNotEqual(merge.returncode, 0)
        conflicts = sorted(filter(None, subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=scratch, text=True, capture_output=True, check=True,
        ).stdout.splitlines()))
        self.assertEqual(conflicts, [RATCHET_BASELINES_PATH])

        resolution = reconcile_ratchet_conflict(
            self.repo, scratch, candidate=d_tip, base=c_tip)

        self.assertIsNone(resolution)


if __name__ == "__main__":
    unittest.main()
