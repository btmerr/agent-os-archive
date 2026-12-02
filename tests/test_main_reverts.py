"""A candidate that reverts lines main added after its source base is blocked.

Every case builds a real temporary git repository: an old base, a source
commit cut from it, later main commits, and a candidate applied on the new
base. The gate case proves the block lands before any reviewer prompt.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from agentos import main_reverts
from agentos.git_inspection import GitInspectionError
from agentos.manifest import generate_manifest
from agentos.overseer import GateOutcome, gate

OLD = (
    "def route(kind):\n"
    "    if kind == 'a':\n"
    "        return 1\n"
    "    return 0\n"
)
# Main's later commit adds a branch the source commit never saw.
MAIN = (
    "def route(kind):\n"
    "    if kind == 'a':\n"
    "        return 1\n"
    "    if kind == 'b':\n"
    "        return 2\n"
    "    return 0\n"
)
# The source Build rewrote the file from the old base.
SOURCE = (
    "def route(kind):\n"
    "    if kind == 'a':\n"
    "        return 10\n"
    "    return 0\n"
)
# The same Build re-applied faithfully on main keeps main's branch.
KEPT = (
    "def route(kind):\n"
    "    if kind == 'a':\n"
    "        return 10\n"
    "    if kind == 'b':\n"
    "        return 2\n"
    "    return 0\n"
)


def _mission(*texts: str) -> dict:
    return {
        "goal": "Re-apply the routing Build",
        "outcome": " ".join(texts),
        "included_scope": [],
        "writable_paths": ["agentos/route.py"],
        "success_criteria": ["agentos/route.py returns 10 for kind a"],
    }


class MainRevertsRepository(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@t")
        self.old_base = self.commit("old base", {"agentos/route.py": OLD,
                                                 "README": "readme\n"})
        self.git("checkout", "-q", "-b", "build", self.old_base)
        self.source = self.commit("source build", {"agentos/route.py": SOURCE})
        self.git("checkout", "-q", "main")
        self.main_commit = self.commit("main adds branch b", {"agentos/route.py": MAIN})
        self.base = self.commit("main touches readme", {"README": "readme 2\n"})

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True)

    def commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def candidate(self, text: str) -> str:
        self.git("checkout", "-q", "-b", "candidate", self.base)
        return self.commit("candidate", {"agentos/route.py": text})

    def findings(self, mission: dict, head: str) -> list[str]:
        return main_reverts.findings(str(self.repo), mission, self.base, head)

    def gate(self, mission: dict, head: str, prompts: list):
        manifest = generate_manifest(str(self.repo), self.base, head)
        return gate(
            mission=mission, worktree_path=str(self.repo),
            base_commit=self.base, head_commit=head, stats={},
            verification_observations=[], manifest=manifest.to_dict(),
            manifest_digest=manifest.digest, review_transports=[],
            prompt_capture=lambda *args: prompts.append(args[2]))

    def test_findings_name_the_reverted_main_lines(self):
        head = self.candidate(SOURCE)
        rows = self.findings(_mission(f"Re-apply {self.source} onto main."), head)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row.startswith("reverts_main:"))
        self.assertIn("agentos/route.py line 4 ", row)
        self.assertIn(self.main_commit, row)
        self.assertIn(self.old_base, row)

    def test_finding_quotes_context_and_says_how_to_repair(self):
        head = self.candidate(SOURCE)
        row = self.findings(_mission(f"Source {self.source}"), head)[0]
        self.assertIn('"    if kind == \'b\':" | "        return 2"', row)
        self.assertIn("Re-apply only this Build's own change onto the current base "
                      f"{self.base} and keep main's lines.", row)

    def test_context_is_bounded_to_three_lines(self):
        long_main = MAIN.replace("        return 2\n",
                                 "        x = 1\n        y = 2\n        z = 3\n        w = 4\n"
                                 "        return 2\n")
        self.git("checkout", "-q", "main")
        grown_commit = self.commit("main grows branch b", {"agentos/route.py": long_main})
        self.base = grown_commit
        head = self.candidate(SOURCE)
        rows = self.findings(_mission(self.source), head)
        # One finding per contiguous run of lines from one adding commit.
        self.assertEqual([self.main_commit in row for row in rows], [True, False, True])
        grown = rows[1]
        self.assertIn(grown_commit, grown)
        self.assertIn("agentos/route.py line 5 ", grown)
        self.assertIn('"        x = 1" | "        y = 2" | "        z = 3"', grown)
        self.assertNotIn("w = 4", grown)
        self.assertNotIn("return 2", grown)
        self.assertIn("(+1 more removed line(s))", grown)

    def test_gate_blocks_before_any_reviewer_prompt(self):
        head = self.candidate(SOURCE)
        prompts: list = []
        verdict = self.gate(_mission(f"Re-apply {self.source} onto main."), head, prompts)
        self.assertEqual(prompts, [])
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)
        self.assertIsNone(verdict.reviewer_engine)
        self.assertEqual(verdict.notes,
                         "candidate reverts changes main made after its source base")
        self.assertEqual(len(verdict.drift_reasons), 1)
        reason = verdict.drift_reasons[0]
        self.assertTrue(reason.startswith("reverts_main:"))
        self.assertIn("agentos/route.py", reason)
        self.assertIn(self.main_commit, reason)

    def test_a_rerecorded_baseline_number_is_not_a_revert(self):
        """2026-11-11: Build 01M753GP6V recorded a new service.py loc over the
        value main had recorded after the Build's source base."""
        def baselines(loc, mass="    \"high_cc_mass\": 5.5,\n"):
            return ('{\n "ceilings": {\n  "hotspots": {\n   "agentos/service.py": {\n'
                    f'{mass}    "loc": {loc}\n   }}\n  }}\n }}\n}}\n')
        other = "tools/other_numbers.json"
        self.git("checkout", "-q", "main")
        self.base = self.commit("main records loc", {
            main_reverts.BASELINES: baselines(120), other: baselines(120)})
        mission = _mission(f"Re-apply {self.source} onto main.")
        cases = {
            "a new number for the same measure": ({main_reverts.BASELINES: baselines(131)}, 0),
            "the measure dropped": ({main_reverts.BASELINES: baselines(120).replace(
                ',\n    "loc": 120', "").replace('5.5,\n    "loc": 120', "5.5")}, 1),
            "a number replaced by text": ({main_reverts.BASELINES: baselines('"unknown"')}, 1),
            "the same edit in another file": ({other: baselines(131)}, 1),
        }
        for name, (files, expected) in cases.items():
            with self.subTest(case=name):
                self.git("checkout", "-q", "-B", "candidate", self.base)
                head = self.commit("candidate", {"agentos/route.py": KEPT, **files})
                rows = self.findings(mission, head)
                self.assertEqual(len(rows), expected, rows)
        self.git("checkout", "-q", "-B", "candidate", self.base)
        both = self.commit("candidate", {"agentos/route.py": SOURCE,
                                         main_reverts.BASELINES: baselines(131)})
        rows = self.findings(mission, both)
        self.assertEqual([("agentos/route.py" in row) for row in rows], [True],
                         "a real revert beside a recorded number is still reported")

    def test_an_advanced_proof_digest_is_not_a_revert(self):
        """2026-11-11: the iPad Canvas Build had to advance a source digest
        that main refreshed after the Build's source commit was cut."""
        def manifest(digest_line):
            return '{\n "physical_device": false,\n' + digest_line + ' "source_files": []\n}\n'
        line = ' "source_digest": "{}",\n'.format
        self.git("checkout", "-q", "main")
        self.base = self.commit("main refreshes the digest", {
            main_reverts.PROOF_MANIFEST: manifest(line("a" * 64))})
        mission = _mission(f"Re-apply {self.source} onto main.")
        cases = {
            "a new digest": (manifest(line("b" * 64)), 0),
            "the digest line dropped": (manifest(""), 1),
            "a digest replaced by other text": (manifest(line("pending")), 1),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(case=name):
                self.git("checkout", "-q", "-B", "candidate", self.base)
                head = self.commit("candidate", {"agentos/route.py": KEPT,
                                                 main_reverts.PROOF_MANIFEST: text})
                self.assertEqual(len(self.findings(mission, head)), expected)

    def test_candidate_that_keeps_main_lines_has_no_finding(self):
        head = self.candidate(KEPT)
        mission = _mission(f"Re-apply {self.source} onto main.")
        self.assertEqual(self.findings(mission, head), [])
        prompts: list = []
        verdict = self.gate(mission, head, prompts)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("reverts_main", " ".join(verdict.drift_reasons))

    def test_mission_without_a_source_commit_is_skipped(self):
        head = self.candidate(SOURCE)
        self.assertEqual(self.findings(_mission("Re-apply the routing Build."), head), [])
        # A sha256 digest is not a commit name, even though it holds 40 hex digits.
        digest = "sha256:" + "ab" * 32
        self.assertEqual(self.findings(_mission(digest), head), [])
        prompts: list = []
        verdict = self.gate(_mission("Re-apply the routing Build."), head, prompts)
        self.assertEqual(len(prompts), 1)
        self.assertNotEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)

    def test_source_built_on_the_current_base_is_skipped(self):
        self.git("checkout", "-q", "-b", "fresh", self.base)
        fresh = self.commit("fresh build", {"agentos/route.py": SOURCE})
        head = self.candidate(SOURCE)
        self.assertEqual(self.findings(_mission(f"Re-apply {fresh}"), head), [])

    def test_absent_or_merged_source_commit_is_skipped(self):
        head = self.candidate(SOURCE)
        absent = "0123456789abcdef0123456789abcdef01234567"
        self.assertEqual(self.findings(_mission(f"Re-apply {absent}"), head), [])
        self.assertEqual(self.findings(_mission(f"Re-apply {self.main_commit}"), head), [])
        # The named commit can be uppercase and sit among the other fields.
        mission = _mission("no hash here")
        mission["included_scope"] = [f"Source: {self.source.upper()}"]
        self.assertEqual(len(self.findings(mission, head)), 1)

    def test_findings_are_bounded_and_stable(self):
        lines = [f"line_{index} = {index}\n" for index in range(30)]
        self.git("checkout", "-q", "main")
        files = {f"agentos/many_{index:02d}.py": "".join(lines) for index in range(12)}
        main_many = self.commit("main adds many files", files)
        self.base = main_many
        self.git("checkout", "-q", "-b", "candidate", self.base)
        for name in files:
            (self.repo / name).unlink()
        head = self.commit("candidate deletes them", {})
        rows = self.findings(_mission(self.source), head)
        self.assertEqual(len(rows), main_reverts.MAX_FINDINGS)
        self.assertEqual(rows, self.findings(_mission(self.source), head))
        self.assertEqual([row.split()[1] for row in rows],
                         [f"agentos/many_{index:02d}.py" for index in range(10)])

    def test_unreadable_candidate_is_an_inspection_failure(self):
        mission = _mission(self.source)
        with self.assertRaises(GitInspectionError):
            main_reverts.findings(str(self.repo), mission, self.base, "f" * 40)
        prompts: list = []
        head = self.candidate(SOURCE)
        manifest = generate_manifest(str(self.repo), self.base, head)
        (self.repo / ".git" / "objects").rename(self.repo / "objects-gone")
        verdict = gate(
            mission=mission, worktree_path=str(self.repo),
            base_commit=self.base, head_commit=head, stats={},
            verification_observations=[], manifest=manifest.to_dict(),
            manifest_digest=manifest.digest, review_transports=[],
            prompt_capture=lambda *args: prompts.append(args[2]))
        self.assertEqual(prompts, [])
        self.assertEqual(verdict.outcome, GateOutcome.INSPECTION_FAILED)


if __name__ == "__main__":
    unittest.main()
