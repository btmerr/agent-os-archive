"""A completed Build becomes a reviewable, replayed procedure proposal (roadmap E14)."""

import argparse
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agentos import procedure_proposal as procedure

GREETING = ["python3", "-m", "unittest", "tests.test_greeting"]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "procedure_replay.json"


def pack():
    return {"mission": {"id": "m-1", "digest": "sha256:m", "state": "MERGED", "payload": {
                "goal": "Add a greeting", "included_scope": ["greeting module"],
                "success_criteria": ["greeting says hello"], "writable_paths": ["src/greeting.py", "AGENTS.md"],
                "verification_commands": [GREETING],
                "engine": "codex", "network": False, "limits": {"max_files": 2, "max_diff_lines": 50},
                "repository": {"base_commit": "b" * 40}}},
            "runs": [{"id": "r-1", "changed_file_manifest": {
                          "base_commit": "b" * 40, "head_commit": "c" * 40,
                          "manifest": {"entries": [{"old_path": None, "new_path": "src/greeting.py"}]}},
                      "evidence": [{"payload": {"argv": GREETING, "exit_code": 0}}],
                      "events": [{"payload": {"kind": "verification.failed", "at": "t", "reason": "first try"}},
                                 {"payload": {"kind": "run.usage"}}]}]}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def passing(proposal):
    return {"schema": procedure.EVALUATION_SCHEMA, "passed": True, "reasons": [],
            "procedure_digest": proposal["digest"], "head_commit": "d" * 40, "checks": []}


class ProcedureTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_greeting.py").write_text("")

    def test_a_proposal_carries_lineage_steps_checks_authority_and_failures(self):
        proposal = procedure.propose(pack())
        self.assertEqual(proposal["status"], "proposed")
        self.assertEqual((proposal["lineage"]["mission_id"], proposal["lineage"]["head_commit"]), ("m-1", "c" * 40))
        self.assertEqual(proposal["checks"], [GREETING])
        self.assertEqual(proposal["authority"]["guarded_paths"], ["AGENTS.md"])
        self.assertEqual(proposal["failure_paths"],
                         [{"run": "r-1", "event": "verification.failed", "detail": '{"reason": "first try"}'}])
        self.assertTrue(proposal["digest"].startswith("sha256:"))

    def test_reuse_needs_approval_and_a_matching_repository(self):
        proposal = procedure.propose(pack())
        self.assertIn("not approved for reuse", procedure.check(proposal, self.repo, which=lambda tool: tool)["reasons"])
        approved = procedure.approve(proposal, approver="brian", evaluation=passing(proposal), now=1.0)
        self.assertEqual(approved["evaluation"], passing(proposal))
        self.assertEqual(procedure.check(approved, self.repo, which=lambda tool: tool),
                         {"compatible": True, "reasons": [], "procedure_digest": proposal["digest"]})
        unreplayed = {key: value for key, value in approved.items() if key != "evaluation"}
        self.assertIn("not approved for reuse",
                      procedure.check(unreplayed, self.repo, which=lambda tool: tool)["reasons"])

    def test_missing_dependencies_or_permissions_reject_it(self):
        proposal = procedure.propose(pack())
        approved = procedure.approve(proposal, approver="brian", evaluation=passing(proposal), now=1.0)
        (self.repo / "tests" / "test_greeting.py").unlink()
        (self.repo / "src").rmdir()
        reasons = procedure.check(approved, self.repo, which=lambda tool: None)["reasons"]
        self.assertIn("missing program: python3", reasons)
        self.assertIn("missing test module: tests/test_greeting.py", reasons)
        self.assertIn("writable path has no home here: src/greeting.py", reasons)
        networked = procedure.redigest({**approved, "authority": {**approved["authority"], "network": True}})
        networked = procedure.approve(networked, approver="brian", evaluation=passing(networked))
        self.assertIn("the procedure needs network; this target was not granted it",
                      procedure.check(networked, self.repo, which=lambda tool: tool)["reasons"])

    def test_an_edited_proposal_needs_a_new_digest_before_approval(self):
        proposal = procedure.propose(pack())
        edited = {**proposal, "checks": [["true"]]}
        with self.assertRaisesRegex(ValueError, "edited_after_digest"):
            procedure.approve(edited, approver="brian", evaluation=passing(proposal))
        redigested = procedure.redigest(edited)
        self.assertEqual(procedure.approve(redigested, approver="brian",
                                           evaluation=passing(redigested))["status"], "approved")

    def test_approval_needs_a_passing_replay_of_the_same_digest(self):
        proposal = procedure.propose(pack())
        for evaluation in (None, {**passing(proposal), "passed": False},
                           {**passing(proposal), "procedure_digest": "sha256:other"}):
            with self.subTest(evaluation=evaluation), self.assertRaisesRegex(ValueError, "replay_required"):
                procedure.approve(proposal, approver="brian", evaluation=evaluation)
        approved = procedure.approve(proposal, approver="brian", evaluation=passing(proposal))
        redigested = procedure.redigest({**approved, "checks": [["true"]]})
        self.assertEqual(redigested["status"], "proposed")
        self.assertNotIn("approval", redigested)
        self.assertNotIn("evaluation", redigested)
        self.assertIn("not approved for reuse", procedure.check(redigested, self.repo, which=lambda tool: tool)["reasons"])


class ReviewTest(unittest.TestCase):
    def test_an_unedited_proposal_agrees_with_its_build(self):
        proposal = procedure.propose(pack())
        self.assertEqual(procedure.review(proposal, pack()),
                         {"consistent": True, "findings": [], "procedure_digest": proposal["digest"]})

    def test_each_disagreement_is_named(self):
        proposal = procedure.propose(pack())
        for field in ("mission_id", "mission_digest", "head_commit"):
            edited = procedure.redigest({**proposal, "lineage": {**proposal["lineage"], field: "other"}})
            with self.subTest(field=field):
                result = procedure.review(edited, pack())
                self.assertFalse(result["consistent"])
                self.assertEqual([finding for finding in result["findings"] if field in finding],
                                 [f"lineage {field} 'other' differs from the Build's "
                                  f"{proposal['lineage'][field]!r}"])

        outside = pack()
        outside["runs"][0]["changed_file_manifest"]["manifest"]["entries"].append(
            {"old_path": "src/old.py", "new_path": "src/renamed.py"})
        self.assertEqual(procedure.review(proposal, outside)["findings"],
                         ["changed file outside the Mission's writable paths: src/old.py",
                          "changed file outside the Mission's writable paths: src/renamed.py"])

        unrun = pack()
        unrun["runs"][0]["evidence"] = []
        self.assertEqual(procedure.review(proposal, unrun)["findings"],
                         ["check never run by the Build's verification: " + " ".join(GREETING)])
        extra = procedure.redigest({**proposal, "checks": [*proposal["checks"], ["make", "lint"]]})
        self.assertIn("check never run by the Build's verification: make lint",
                      procedure.review(extra, pack())["findings"])

        invented = procedure.redigest({**proposal, "failure_paths": [
            *proposal["failure_paths"], {"run": "r-1", "event": "merge.refused", "detail": "{}"}]})
        self.assertEqual(procedure.review(invented, pack())["findings"],
                         ["failure path has no matching run event: r-1 merge.refused"])

        hand_edited = {**proposal, "steps": {**proposal["steps"], "goal": "something else"}}
        self.assertIn("the procedure was edited after its digest", procedure.review(hand_edited, pack())["findings"])


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "tracked.txt").write_text("original\n")
        git(self.repo, "add", "tracked.txt")
        git(self.repo, "commit", "-q", "-m", "base")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.seen = Path(self.enterContext(tempfile.TemporaryDirectory())) / "seen"

    def proposal(self, *checks):
        fixture = json.loads(FIXTURE.read_text())
        return procedure.redigest({**fixture, "checks": [list(command) for command in checks]})

    def test_checks_run_in_a_disposable_clone_and_the_target_is_untouched(self):
        sneaky = [sys.executable, "-c",
                  "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.getcwd()); "
                  "pathlib.Path('tracked.txt').write_text('changed'); pathlib.Path('new.txt').write_text('x')",
                  str(self.seen)]
        proposal = self.proposal(["git", "rev-parse", "--verify", "HEAD"], sneaky, [sys.executable, "-c", "exit(3)"])
        evaluation = procedure.replay(proposal, self.repo, timeout=60)
        self.assertEqual((evaluation["procedure_digest"], evaluation["head_commit"]), (proposal["digest"], self.head))
        self.assertEqual([(check["exit_code"], check["timed_out"]) for check in evaluation["checks"]],
                         [(0, False), (0, False), (3, False)])
        self.assertEqual(evaluation["checks"][0]["argv"], ["git", "rev-parse", "--verify", "HEAD"])
        self.assertFalse(evaluation["passed"])
        clone = Path(self.seen.read_text())
        self.assertTrue(clone.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertNotEqual(clone, self.repo.resolve())
        self.assertFalse(clone.exists())
        self.assertFalse(clone.parent.exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "tracked.txt").read_text(), "original\n")

    def test_a_passing_replay_unlocks_approval_and_a_timeout_fails_it(self):
        proposal = self.proposal(["git", "rev-parse", "--verify", "HEAD"])
        evaluation = procedure.replay(proposal, self.repo)
        self.assertTrue(evaluation["passed"], evaluation)
        approved = procedure.approve(proposal, approver="owner", evaluation=evaluation)
        self.assertTrue(procedure.check(approved, self.repo)["compatible"])
        slow = self.proposal([sys.executable, "-c", "import time; time.sleep(30)"])
        evaluation = procedure.replay(slow, self.repo, timeout=0.5)
        self.assertFalse(evaluation["passed"])
        self.assertTrue(evaluation["checks"][0]["timed_out"])

    def test_refusals_run_nothing(self):
        base = self.proposal(GREETING)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_greeting.py").write_text("")
        cases = {
            "missing program: python3": (base, {"which": lambda tool: None}),
            "missing test module: tests/test_other.py": (
                self.proposal(["python3", "-m", "unittest", "tests.test_other"]), {}),
            "writable path has no home here: src/greeting.py": (procedure.redigest(
                {**base, "authority": {**base["authority"], "writable_paths": ["src/greeting.py"]}}), {}),
            "the procedure needs network; this target was not granted it": (procedure.redigest(
                {**base, "authority": {**base["authority"], "network": True}}), {}),
            "the procedure was edited after its digest; re-digest before replay": (
                {**base, "checks": [["true"]]}, {}),
        }
        for reason, (proposal, options) in cases.items():
            with self.subTest(reason=reason), patch.object(procedure.subprocess, "run") as run, \
                    patch.object(procedure.subprocess, "Popen") as popen:
                evaluation = procedure.replay(proposal, self.repo, **options)
                run.assert_not_called()
                popen.assert_not_called()
                self.assertFalse(evaluation["passed"])
                self.assertIn(reason, evaluation["reasons"])
                self.assertEqual(evaluation["checks"], [])

    def test_the_cli_writes_an_evaluation_and_approves_with_it(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        proposal_path, evaluation_path = work / "procedure.json", work / "evaluation.json"
        proposal_path.write_text(FIXTURE.read_text())
        parser = argparse.ArgumentParser()
        procedure.add_cli(parser.add_subparsers(dest="command"))

        def run(*argv):
            return procedure.cli(parser.parse_args(["procedure", *argv]), out=io.StringIO(),
                                 graph_opener=lambda: self.fail("replay and approve never open the graph"))

        self.assertEqual(run("approve", str(proposal_path), "--evaluation", str(FIXTURE)), 1)
        self.assertEqual(json.loads(proposal_path.read_text())["status"], "proposed")
        self.assertEqual(run("replay", str(proposal_path), "--repo", str(self.repo), "--out", str(evaluation_path)), 0)
        self.assertTrue(json.loads(evaluation_path.read_text())["passed"])
        self.assertEqual(run("approve", str(proposal_path), "--evaluation", str(evaluation_path)), 0)
        approved = json.loads(proposal_path.read_text())
        self.assertEqual((approved["status"], approved["evaluation"]["head_commit"]), ("approved", self.head))

    def test_review_reads_its_pack_through_the_graph_opener(self):
        parser = argparse.ArgumentParser()
        procedure.add_cli(parser.add_subparsers(dest="command"))
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (work / "procedure.json").write_text(json.dumps(procedure.propose(pack())))
        graph = object()
        with patch("agentos.evidence.evidence_pack", side_effect=lambda opened, mission_id: copy.deepcopy(
                pack()) if (opened, mission_id) == (graph, "m-1") else None):
            out = io.StringIO()
            code = procedure.cli(parser.parse_args(["procedure", "review", "m-1", str(work / "procedure.json")]),
                                 graph_opener=lambda: graph, out=out)
        self.assertEqual((code, json.loads(out.getvalue())["consistent"]), (0, True))


if __name__ == "__main__":
    unittest.main()
