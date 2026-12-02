"""Merge-train proof against disposable bare origins, without GitHub or sockets."""

from dataclasses import replace
from pathlib import Path
import copy
import math
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos.runner.deliver import (
    DeliveryError, DeliveryPreflightRefused, GitHubDraftRemote, PullRequestRecord,
)
from agentos.runner.merge_train import (
    bisect_and_gate, changed_paths, compose_and_gate, push, select,
)


def git(root, *args):
    result = subprocess.run(["git", *map(str, args)], cwd=root,
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise AssertionError(f"git {args}: {result.stderr}")
    return result.stdout.strip()


class MergeTrainGateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.origin, self.repo = root / "origin.git", root / "repo"
        git(root, "init", "--bare", self.origin)
        git(root, "clone", self.origin, self.repo)
        git(self.repo, "config", "user.name", "Train Test")
        git(self.repo, "config", "user.email", "train@example.test")
        git(self.repo, "switch", "-c", "main")
        (self.repo / "shared.txt").write_text("base\n")
        (self.repo / "tools").mkdir()
        self.baselines = '{"untouched": true}\n'
        (self.repo / "tools/slopcheck_baselines.json").write_text(self.baselines)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        git(self.repo, "push", "origin", "main")
        self.base = self.origin_main()
        self.records = [self.candidate(n) for n in (1, 2, 3)]
        self.remote = GitHubDraftRemote(self.repo)
        self.worktrees = self.worktree_paths()
        self.gated = []
        self.scratch_parents = []
        original_cleanup = self.remote._finish_merge_cleanup

        def cleanup(evidence, parent, scratch, registered):
            self.scratch_parents.append(parent)
            original_cleanup(evidence, parent, scratch, registered)

        patcher = mock.patch.object(self.remote, "_finish_merge_cleanup", side_effect=cleanup)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.assertEqual(self.worktree_paths(), self.worktrees)
        self.assertTrue(all(not path.exists() for path in self.scratch_parents))

    def worktree_paths(self):
        return [line for line in git(self.repo, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]

    def origin_main(self):
        return git(self.origin, "rev-parse", "refs/heads/main")

    def candidate(self, number, changes=None):
        branch = f"pr-{number}"
        git(self.repo, "switch", "-c", branch, self.base)
        for name, content in (changes or {f"pr-{number}.txt": f"PR {number}\n"}).items():
            (self.repo / name).write_text(content)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", f"PR {number}")
        git(self.repo, "push", "origin", branch)
        return PullRequestRecord(number, f"https://github.com/owner/repo/pull/{number}",
                                 "owner/repo", "main", branch,
                                 git(self.repo, "rev-parse", "HEAD"), False)

    def advance(self, branch):
        old = git(self.origin, "rev-parse", f"refs/heads/{branch}")
        tree = git(self.repo, "show", "-s", "--format=%T", old)
        commit = git(self.repo, "commit-tree", tree, "-p", old, "-m", f"advance {branch}")
        git(self.repo, "push", "origin", f"{commit}:refs/heads/{branch}")
        return old, commit

    def receipt(self, commit, *, passed=True, **result):
        self.gated.append(commit)
        return {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": commit,
                        "tree": git(self.repo, "show", "-s", "--format=%T", commit),
                        "command": ["python3", "tools/test_gate.py"]},
            "result": dict(passed=passed, exit_code=0 if passed else 1,
                           duration_seconds=0.25, failed_modules=[], wedged_modules=[],
                           shard_counts={"fly": 1, "mac_local": 1, "fallback": 0},
                           shard_execution_sources=[{"shard": 1, "source": "fly"}],
                           **result),
        }

    def compose(self, records=None, gate=None, **kwargs):
        return compose_and_gate(self.remote, self.records if records is None else records,
                                gate_candidate=gate or self.receipt, **kwargs)

    def assert_chain(self, evidence, records, base):
        self.assertEqual(evidence["disposition"], "green", evidence)
        self.assertEqual(evidence["base"], base)
        self.assertEqual(len(evidence["pull_requests"]), len(records))
        previous = base
        for entry, record in zip(evidence["pull_requests"], records):
            self.assertEqual(entry["number"], record.number)
            self.assertEqual(entry["candidate"], record.head_commit)
            self.assertEqual(git(self.repo, "show", "-s", "--format=%P", entry["merge_commit"]).split(),
                             [previous, record.head_commit])
            previous = entry["merge_commit"]
        self.assertEqual(previous, evidence["prospective"])
        self.assertEqual(git(self.repo, "rev-list", "--count", "--first-parent",
                             f"{base}..{previous}"), str(len(records)))

    def test_three_merges_in_order_gate_once_and_preserve_checkout_and_baselines(self):
        (self.repo / "shared.txt").write_text("local uncommitted work\n")
        (self.repo / "untracked.txt").write_text("keep me\n")
        status = git(self.repo, "status", "--porcelain")
        head = git(self.repo, "rev-parse", "HEAD")
        evidence = self.compose()
        self.assert_chain(evidence, self.records, self.base)
        self.assertEqual(self.gated, [evidence["prospective"]])
        self.assertEqual(evidence["parents"],
                         [evidence["pull_requests"][-2]["merge_commit"], self.records[-1].head_commit])
        self.assertEqual(evidence["tree"], evidence["gate_receipt"]["binding"]["tree"])
        self.assertEqual(evidence["command"], "python3 tools/test_gate.py")
        self.assertEqual(evidence["shard_counts"], {"fly": 1, "mac_local": 1, "fallback": 0})
        self.assertEqual(evidence["release_proof"], "full_deploy_gate")
        self.assertEqual(self.origin_main(), self.base)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        self.assertEqual(git(self.repo, "show", f"{evidence['prospective']}:tools/slopcheck_baselines.json"),
                         self.baselines.strip())

    def test_uses_current_main_and_the_supplied_order(self):
        _, current = self.advance("main")
        records = list(reversed(self.records))
        evidence = self.compose(records)
        self.assert_chain(evidence, records, current)
        self.assertEqual(self.gated, [evidence["prospective"]])
        self.assertEqual(self.origin_main(), current)

    def test_two_and_five_pr_boundaries_are_supported(self):
        records = [*self.records, self.candidate(4), self.candidate(5)]
        for size in (2, 5):
            with self.subTest(size=size):
                evidence = self.compose(records[:size])
                self.assert_chain(evidence, records[:size], self.base)
        self.assertEqual(len(self.gated), 2)

    def test_invalid_counts_are_refused_before_any_git_or_scratch_work(self):
        remote = mock.Mock(spec=GitHubDraftRemote)
        with mock.patch("agentos.runner.merge_train.tempfile.mkdtemp") as scratch:
            for size in (0, 1, 6):
                with self.subTest(size=size), self.assertRaises(DeliveryError) as raised:
                    compose_and_gate(remote, [self.records[0]] * size, gate_candidate=mock.Mock())
                self.assertEqual(raised.exception.code, "merge.train_size_invalid")
                with self.assertRaises(DeliveryError):
                    push(remote, [self.records[0]] * size, {})
            remote.assert_not_called()
            self.assertEqual(remote.mock_calls, [])
            scratch.assert_not_called()

    def test_invalid_targets_and_duplicate_prs_are_refused_before_git(self):
        cases = ([self.records[0], self.records[0]],
                 [self.records[0], replace(self.records[1], base_branch="release")],
                 [self.records[0], replace(self.records[1], repository="other/repo")],
                 [self.records[0], replace(self.records[1], head_branch="main")])
        remote = mock.Mock(spec=GitHubDraftRemote)
        for records in cases:
            with self.subTest(records=records), self.assertRaises(DeliveryError):
                compose_and_gate(remote, records, gate_candidate=mock.Mock())
        self.assertEqual(remote.mock_calls, [])

    def test_red_wedged_and_environment_gates_never_push(self):
        cases = (
            ({"failed_modules": ["test_failure"]}, "canonical_gate_failed"),
            ({"wedged_modules": ["test_wedge"]}, "canonical_gate_wedged"),
            ({"infrastructure_blockers": [{"reason": "fly_shard_unavailable", "retryable": True}]},
             "infrastructure_blocked"),
        )
        for result, disposition in cases:
            with self.subTest(disposition=disposition):
                def gate(commit):
                    receipt = self.receipt(commit, passed=False)
                    receipt["result"].update(result)
                    return receipt
                evidence = self.compose(gate=gate)
                self.assertEqual(evidence["disposition"], disposition)
                self.assertEqual(evidence["exit_code"], 1)
                with self.assertRaises(DeliveryError):
                    push(self.remote, self.records, evidence)
                self.assertEqual(self.origin_main(), self.base)
        self.assertEqual(len(self.gated), 3)

    def test_conflict_at_each_step_names_the_pr_and_never_calls_gate(self):
        conflict = self.candidate(6, {"shared.txt": "PR edit\n"})
        git(self.repo, "switch", "main")
        (self.repo / "shared.txt").write_text("main edit\n")
        git(self.repo, "commit", "-am", "main edit")
        git(self.repo, "push", "origin", "main")
        current = self.origin_main()
        for position in range(3):
            records = self.records[:2]
            records.insert(position, conflict)
            with self.subTest(position=position):
                evidence = self.compose(records)
                self.assertEqual(evidence["disposition"], "textual_conflicts")
                self.assertEqual(evidence["conflicting_pr"], 6)
                self.assertEqual(evidence["conflicts"], ["shared.txt"])
                self.assertEqual(sum(bool(e["merge_commit"]) for e in evidence["pull_requests"]), position)
                self.assertEqual(self.origin_main(), current)
        self.assertEqual(self.gated, [])

    def test_conflict_between_train_members_names_the_later_pr(self):
        records = [self.candidate(6, {"shared.txt": "first edit\n"}),
                   self.candidate(7, {"shared.txt": "second edit\n"})]
        evidence = self.compose(records)
        self.assertEqual(evidence["disposition"], "textual_conflicts")
        self.assertEqual(evidence["conflicting_pr"], 7)
        self.assertEqual(self.origin_main(), self.base)
        self.assertEqual(self.gated, [])

    def test_main_move_during_green_or_red_gate_is_stale(self):
        for passed in (True, False):
            with self.subTest(passed=passed):
                moves = []
                def gate(commit):
                    moves.append(self.advance("main"))
                    return self.receipt(commit, passed=passed)
                evidence = self.compose(gate=gate)
                self.assertEqual(evidence["disposition"], "stale_inputs")
                self.assertEqual(self.origin_main(), moves[0][1])

    def test_input_moves_before_conflict_or_gate_exception_verdict_are_stale(self):
        records = [self.candidate(6, {"shared.txt": "first edit\n"}),
                   self.candidate(7, {"shared.txt": "second edit\n"})]
        original = self.remote._run_git_at
        def moving_conflict(*args, **kwargs):
            result = original(*args, **kwargs)
            if "merge" in args and result.returncode:
                self.advance(records[0].head_branch)
            return result
        with mock.patch.object(self.remote, "_run_git_at", side_effect=moving_conflict):
            evidence = self.compose(records)
        self.assertEqual(evidence["disposition"], "stale_inputs")
        self.assertEqual(evidence["conflicting_pr"], 7)
        def moving_exception(commit):
            self.advance("main")
            raise RuntimeError("gate interrupted")
        self.assertEqual(self.compose(gate=moving_exception)["disposition"], "stale_inputs")

    def test_every_pr_head_move_is_stale_and_all_inputs_are_rechecked(self):
        for record in self.records:
            with self.subTest(number=record.number):
                def gate(commit):
                    self.advance(record.head_branch)
                    return self.receipt(commit)
                with mock.patch.object(self.remote, "resolve_merge_inputs",
                                       wraps=self.remote.resolve_merge_inputs) as resolve:
                    evidence = self.compose(gate=gate)
                self.assertEqual(evidence["disposition"], "stale_inputs")
                self.assertEqual([call.args[0].number for call in resolve.call_args_list],
                                 [1, 2, 3, 1, 2, 3])
                self.assertEqual(self.origin_main(), self.base)
                git(self.repo, "push", "--force", "origin",
                    f"{record.head_commit}:refs/heads/{record.head_branch}")

    def test_missing_or_already_moved_pr_head_is_stale(self):
        record = self.records[1]
        self.advance(record.head_branch)
        self.assertEqual(self.compose()["disposition"], "stale_inputs")
        self.assertEqual(self.gated, [])
        def gate(commit):
            git(self.repo, "push", "origin", f":refs/heads/{self.records[-1].head_branch}")
            return self.receipt(commit)
        git(self.repo, "push", "--force", "origin", f"{record.head_commit}:refs/heads/{record.head_branch}")
        self.assertEqual(self.compose(gate=gate)["disposition"], "stale_inputs")
        self.assertEqual(self.origin_main(), self.base)

    def test_protected_verifier_uses_top_receipt_and_can_refuse(self):
        roots = []
        def protected(root, head, *, gate_receipt):
            roots.append(root)
            self.assertTrue(root.is_dir())
            self.assertEqual(head, self.gated[-1])
            self.assertEqual(gate_receipt["binding"]["head_commit"], head)
            return {"passed": False, "reason": "protected failure"}
        evidence = self.compose(protected_verifier=protected)
        self.assertEqual(evidence["disposition"], "protected_acceptance_failed")
        self.assertFalse(evidence["protected_acceptance"]["passed"])
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].exists())
        self.assertEqual(self.origin_main(), self.base)

    def test_input_move_by_protected_verifier_is_stale(self):
        def protected(root, head, *, gate_receipt):
            self.advance(self.records[0].head_branch)
            return {"passed": True}
        self.assertEqual(self.compose(protected_verifier=protected)["disposition"], "stale_inputs")

    def test_receipt_must_bind_top_sha_and_tree(self):
        for field in ("head_commit", "tree"):
            with self.subTest(field=field):
                def gate(commit):
                    receipt = self.receipt(commit)
                    receipt["binding"][field] = self.base
                    return receipt
                evidence = self.compose(gate=gate)
                self.assertEqual(evidence["disposition"], "operational_failure")
                self.assertEqual(evidence["error_code"], "merge.gate_binding_invalid")
                self.assertEqual(self.origin_main(), self.base)

    def test_gate_exception_and_fetch_failure_are_non_green_and_clean_up(self):
        def broken_gate(commit):
            raise RuntimeError("gate unavailable")
        evidence = self.compose(gate=broken_gate)
        self.assertEqual(evidence["disposition"], "operational_failure")
        self.assertEqual(evidence["error_code"], "RuntimeError")
        original = self.remote._git
        def broken_fetch(*args):
            if args[0] == "fetch":
                raise DeliveryError("git.command_failed", "fetch refused")
            return original(*args)
        with mock.patch.object(self.remote, "_git", side_effect=broken_fetch):
            evidence = self.compose()
        self.assertEqual(evidence["disposition"], "operational_failure")
        self.assertEqual(self.origin_main(), self.base)

    def test_already_merged_head_cannot_claim_a_merge_commit(self):
        git(self.repo, "push", "origin", f"{self.records[0].head_commit}:refs/heads/main")
        evidence = self.compose()
        self.assertEqual(evidence["disposition"], "operational_failure")
        self.assertEqual(evidence["error_code"], "merge.train_parents_invalid")
        self.assertEqual(evidence["failed_pr"], 1)
        self.assertEqual(self.gated, [])

    def test_push_lease_updates_main_to_the_exact_gated_top_without_scratch(self):
        evidence = self.compose()
        with mock.patch.object(self.remote, "_git", wraps=self.remote._git) as run:
            result = push(self.remote, self.records, evidence)
        self.assertTrue(result["merged"])
        self.assertEqual(result["sha"], evidence["prospective"])
        self.assertEqual(self.origin_main(), evidence["prospective"])
        self.assertIn(mock.call("push", "origin", f"--force-with-lease=refs/heads/main:{self.base}",
                                f"{evidence['prospective']}:refs/heads/main"), run.call_args_list)
        self.assertEqual(len(self.scratch_parents), 1)
        self.assertEqual(self.gated, [evidence["prospective"]])

    def test_push_refuses_main_and_each_pr_head_move(self):
        evidence = self.compose()
        for branch in ["main", *(r.head_branch for r in self.records)]:
            with self.subTest(branch=branch):
                old, moved = self.advance(branch)
                before = self.origin_main()
                with self.assertRaises(DeliveryError) as raised:
                    push(self.remote, self.records, evidence)
                self.assertEqual(raised.exception.code, "merge.inputs_changed")
                self.assertEqual(self.origin_main(), before)
                git(self.repo, "push", f"--force-with-lease=refs/heads/{branch}:{moved}",
                    "origin", f"{old}:refs/heads/{branch}")

    def test_push_refuses_deleted_head(self):
        evidence = self.compose()
        git(self.repo, "push", "origin", f":refs/heads/{self.records[-1].head_branch}")
        with self.assertRaises(DeliveryError) as raised:
            push(self.remote, self.records, evidence)
        self.assertEqual(raised.exception.code, "merge.inputs_changed")
        self.assertEqual(self.origin_main(), self.base)

    def test_main_lease_closes_move_after_preflight(self):
        evidence = self.compose()
        original = self.remote._git
        moved = []
        def race(*args):
            if args[0] == "push":
                moved.append(self.advance("main")[1])
            return original(*args)
        with mock.patch.object(self.remote, "_git", side_effect=race):
            with self.assertRaises(DeliveryError):
                push(self.remote, self.records, evidence)
        self.assertEqual(self.origin_main(), moved[0])
        self.assertNotEqual(self.origin_main(), evidence["prospective"])

    def test_push_refuses_different_train_and_tampered_commit_evidence(self):
        evidence = self.compose()
        with self.assertRaises(DeliveryError):
            push(self.remote, list(reversed(self.records)), evidence)
        for field in ("prospective", "tree"):
            altered = copy.deepcopy(evidence)
            altered[field] = self.base
            with self.subTest(field=field), self.assertRaises(DeliveryError):
                push(self.remote, self.records, altered)
        altered = copy.deepcopy(evidence)
        altered["pull_requests"][0]["merge_commit"] = self.records[0].head_commit
        with self.assertRaises(DeliveryError):
            push(self.remote, self.records, altered)
        self.assertEqual(self.origin_main(), self.base)

    def failing_gate(self, **result):
        def gate(commit):
            receipt = self.receipt(commit, passed=False)
            receipt["result"].update(result)
            return receipt
        return gate

    def red_when(self, *numbers):
        """Fake gate that is red exactly when a chosen PR's file is in the tree."""
        def gate(commit):
            red = [f"test_pr_{n}" for n in numbers
                   if git(self.repo, "ls-tree", "--name-only", commit, f"pr-{n}.txt")]
            return self.failing_gate(failed_modules=red)(commit) if red else self.receipt(commit)
        return gate

    def bisect(self, records, gate):
        red = self.compose(records, gate)
        self.assertEqual(red["disposition"], "canonical_gate_failed")
        before = len(self.gated)
        result = bisect_and_gate(self.remote, records, red, gate_candidate=gate)
        self.assertEqual(result["gate_runs"], len(self.gated) - before)
        return result

    def test_bisection_names_pr_3_and_pushes_the_green_survivors_in_order(self):
        records = [*self.records, self.candidate(4)]
        result = self.bisect(records, self.red_when(3))
        survivors = [records[0], records[1], records[3]]
        self.assertEqual(result["culprit"], 3)
        self.assertEqual(result["culprit_evidence"]["disposition"], "canonical_gate_failed")
        self.assertEqual([e["number"] for e in result["culprit_evidence"]["pull_requests"]], [1, 2, 3])
        self.assertEqual(result["survivors"], survivors)
        self.assertIs(result["train"], result["evidence"])
        self.assert_chain(result["train"], survivors, self.base)
        self.assertEqual(result["gate_runs"], 3)
        push(self.remote, survivors, result["train"])
        top = self.origin_main()
        self.assertEqual(top, result["train"]["prospective"])
        merges = git(self.origin, "rev-list", "--first-parent", "--reverse", f"{self.base}..{top}").split()
        self.assertEqual([git(self.origin, "rev-parse", f"{merge}^2") for merge in merges],
                         [record.head_commit for record in survivors])

    def test_every_culprit_position_fits_the_gate_budget(self):
        records = [*self.records, self.candidate(4), self.candidate(5)]
        for size in range(2, 6):
            for culprit in range(1, size + 1):
                with self.subTest(size=size, culprit=culprit):
                    train = records[:size]
                    result = self.bisect(train, self.red_when(culprit))
                    survivors = [record for record in train if record.number != culprit]
                    self.assertEqual(result["culprit"], culprit)
                    self.assertLessEqual(result["gate_runs"], math.ceil(math.log2(size)) + 1)
                    self.assertEqual(result["survivors"], survivors)
                    self.assert_chain(result["train"], survivors, self.base)
        self.assertEqual(self.origin_main(), self.base)

    def test_only_matching_canonical_red_evidence_is_bisected(self):
        conflicting = [self.candidate(6, {"shared.txt": "first edit\n"}),
                       self.candidate(7, {"shared.txt": "second edit\n"})]
        def broken(commit):
            raise RuntimeError("gate unavailable")
        def moving(commit):
            self.advance("main")
            return self.red_when(3)(commit)
        red = self.compose(gate=self.red_when(3))
        tampered = copy.deepcopy(red)
        tampered["pull_requests"][0]["candidate"] = self.base
        cases = (
            (self.records, self.compose(gate=self.failing_gate(wedged_modules=["test_wedge"])),
             "canonical_gate_wedged"),
            (self.records, self.compose(gate=self.failing_gate(infrastructure_blockers=[
                {"reason": "fly_shard_unavailable", "retryable": True}])), "infrastructure_blocked"),
            (self.records, self.compose(gate=self.failing_gate(wedged_modules=["test_mac"], infrastructure_blockers=[
                {"reason": "mac_gate_unavailable", "modules": ["test_mac"], "retryable": True}])),
             "infrastructure_blocked"),
            (conflicting, self.compose(conflicting), "textual_conflicts"),
            (self.records, self.compose(gate=broken), "operational_failure"),
            (list(reversed(self.records)), red, "canonical_gate_failed"),
            (self.records, tampered, "canonical_gate_failed"),
            (self.records, self.compose(gate=moving), "stale_inputs"),
        )
        for records, evidence, disposition in cases:
            with self.subTest(disposition=disposition, records=[r.number for r in records]):
                self.assertEqual(evidence["disposition"], disposition)
                gate = mock.Mock(side_effect=AssertionError("gate called"))
                result = bisect_and_gate(self.remote, records, evidence, gate_candidate=gate)
                gate.assert_not_called()
                self.assertEqual((result["culprit"], result["train"], result["gate_runs"]), (None, None, 0))
                self.assertIs(result["evidence"], evidence)

    def test_sub_run_neither_green_nor_red_stops_bisection(self):
        records = [*self.records, self.candidate(4)]
        red = self.compose(records, self.red_when(3))
        wedged = self.failing_gate(wedged_modules=["test_wedge"])
        result = bisect_and_gate(self.remote, records, red, gate_candidate=wedged)
        self.assertEqual((result["culprit"], result["train"], result["gate_runs"]), (None, None, 1))
        self.assertEqual(result["evidence"]["disposition"], "canonical_gate_wedged")
        self.advance("main")
        result = bisect_and_gate(self.remote, records, red, gate_candidate=self.red_when(3))
        self.assertEqual((result["culprit"], result["train"], result["gate_runs"]), (None, None, 0))
        self.assertEqual(result["evidence"]["disposition"], "stale_inputs")

    def test_red_survivor_train_names_the_culprit_and_cannot_push(self):
        records = [*self.records, self.candidate(4)]
        result = self.bisect(records, self.red_when(3, 4))
        survivors = [records[0], records[1], records[3]]
        self.assertEqual(result["culprit"], 3)
        self.assertIsNone(result["train"])
        self.assertEqual(result["survivors"], survivors)
        self.assertEqual(result["evidence"]["disposition"], "canonical_gate_failed")
        self.assertEqual([e["number"] for e in result["evidence"]["pull_requests"]], [1, 2, 4])
        with self.assertRaises(DeliveryError) as raised:
            push(self.remote, survivors, result["evidence"])
        self.assertEqual(raised.exception.code, "merge.train_not_green")
        self.assertEqual(self.origin_main(), self.base)

    def test_pinned_base_must_still_be_main_before_any_gate(self):
        evidence = self.compose(base=self.base)
        self.assert_chain(evidence, self.records, self.base)
        _, moved = self.advance("main")
        evidence = self.compose(base=self.base)
        self.assertEqual(evidence["disposition"], "stale_inputs")
        self.assertEqual(len(self.gated), 1)
        self.assertEqual(self.origin_main(), moved)

    def test_preflight_refusals_and_before_push_refusals_never_push(self):
        evidence = self.compose()
        self.advance(self.records[1].head_branch)
        with self.assertRaises(DeliveryPreflightRefused) as raised:
            push(self.remote, self.records, evidence)
        self.assertEqual(raised.exception.code, "merge.inputs_changed")
        self.assertEqual((raised.exception.record, raised.exception.prospective, raised.exception.expected_base),
                         (self.records[0], evidence["prospective"], self.base))
        git(self.repo, "push", "--force", "origin",
            f"{self.records[1].head_commit}:refs/heads/{self.records[1].head_branch}")
        calls = []

        def refuse():
            calls.append(self.origin_main())
            raise DeliveryError("merge.train_authority_changed", 2)
        with self.assertRaises(DeliveryPreflightRefused) as raised:
            push(self.remote, self.records, evidence, before_push=refuse)
        self.assertEqual(raised.exception.code, "merge.train_authority_changed")
        self.assertEqual((calls, self.origin_main()), ([self.base], self.base))
        result = push(self.remote, self.records, evidence, before_push=lambda: calls.append("ok"))
        self.assertEqual((result["sha"], calls[-1]), (evidence["prospective"], "ok"))

    def test_changed_paths_count_both_sides_of_a_rename_and_unknown_is_none(self):
        git(self.repo, "switch", "-c", "rename", self.base)
        git(self.repo, "mv", "shared.txt", "moved.txt")
        git(self.repo, "commit", "-m", "rename")
        renamed = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(changed_paths(self.remote, self.base, renamed), {"shared.txt", "moved.txt"})
        self.assertEqual(changed_paths(self.remote, self.base, self.records[0].head_commit), {"pr-1.txt"})
        _, current = self.advance("main")
        # Measured from the merge base, so main's own later changes never count.
        self.assertEqual(changed_paths(self.remote, current, self.records[0].head_commit), {"pr-1.txt"})
        self.assertIsNone(changed_paths(self.remote, self.base, self.base))
        self.assertIsNone(changed_paths(self.remote, self.base, "0" * 40))

    def test_select_orders_by_delivery_and_keeps_only_disjoint_known_same_repository_members(self):
        def candidate(key, order, paths, *, repository="r", ready=True):
            return {"key": key, "order": order, "repository": repository, "ready": ready,
                    "paths": None if paths is None else frozenset(paths)}
        pool = [candidate("c", 3, {"c"}), candidate("a", 1, {"a", "old"}), candidate("b", 2, {"b"}),
                candidate("rename", 4, {"old", "new"}), candidate("other", 5, {"o"}, repository="s"),
                candidate("unready", 6, {"u"}, ready=False), candidate("unknown", 7, None),
                candidate("empty", 8, set())]
        self.assertEqual([c["key"] for c in select(pool, include="b")], ["a", "b", "c"])
        for excluded in ("rename", "other", "unready", "unknown", "empty", "absent"):
            with self.subTest(excluded=excluded):
                self.assertEqual(select(pool, include=excluded), [])
        self.assertEqual(select([candidate("a", 1, {"a"})], include="a"), [])
        many = [candidate(str(n), n, {str(n)}) for n in range(7)]
        self.assertEqual([c["key"] for c in select(many, include="4")], ["0", "1", "2", "3", "4"])
        self.assertEqual(select(many, include="5"), [])

    def test_single_pr_survivor_train_pushes_with_its_checks(self):
        result = self.bisect(self.records[:2], self.red_when(1))
        self.assertEqual((result["culprit"], result["gate_runs"]), (1, 2))
        survivor = [self.records[1]]
        with self.assertRaises(DeliveryError):
            push(self.remote, [self.records[0]], result["train"])
        push(self.remote, survivor, result["train"])
        self.assertEqual(self.origin_main(), result["train"]["prospective"])
        self.assertEqual(git(self.origin, "show", "-s", "--format=%P", self.origin_main()).split(),
                         [self.base, self.records[1].head_commit])


if __name__ == "__main__":
    unittest.main()
