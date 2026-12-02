"""The merge gate reuses a passed verification instead of re-running it."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import verdict_reuse
from agentos.deploy import DEPLOY_CHECKOUT_NAME, DeployConfig, Deployer


TREE = "t" * 40
VERIFIED = {"head_commit": "c" * 40, "base_commit": "0" * 40, "evidence_id": "evidence",
            "covered": ["test_alpha", "test_beta", "test_gamma"]}


def decide(**overrides):
    values = dict(candidate="c" * 40, candidate_tree=TREE, verified=VERIFIED, verified_tree=TREE,
                  current_base="1" * 40, change_checks=["test_alpha", "test_beta"], base_checks=["test_other"])
    values.update(overrides)
    return verdict_reuse.decide(**values)


class DecisionTest(unittest.TestCase):
    def test_identical_tree_and_a_base_move_outside_the_change_reuses_the_verdict(self):
        decision = decide()
        self.assertEqual(decision["decision"], "reuse")
        self.assertEqual(decision["run"], [])
        self.assertEqual(decision["intersection"], [])
        self.assertEqual(decision["schema"], verdict_reuse.SCHEMA)
        self.assertEqual((decision["candidate_tree"], decision["verified_base"], decision["current_base"]),
                         (TREE, "0" * 40, "1" * 40))

    def test_an_unmoved_base_reuses_the_verdict(self):
        decision = decide(base_checks=[])
        self.assertEqual((decision["decision"], decision["reason"]), ("reuse", "base_unchanged"))

    def test_a_base_move_selecting_a_change_check_reruns_only_that_check(self):
        decision = decide(base_checks=["test_beta", "test_other"])
        self.assertEqual(decision["decision"], "rerun_affected")
        self.assertEqual(decision["intersection"], ["test_beta"])
        self.assertEqual(decision["run"], ["test_beta"])

    def test_intersection_matches_by_module(self):
        decision = decide(change_checks=["test_alpha.Case.test_one", "test_beta"],
                          base_checks=["test_alpha"])
        self.assertEqual(decision["run"], ["test_alpha.Case.test_one"])
        decision = decide(change_checks=["test_alpha", "test_beta"], base_checks=["test_alpha.Case.test_one"])
        self.assertEqual(decision["run"], ["test_alpha"])

    def test_a_changed_candidate_tree_runs_everything(self):
        decision = decide(candidate_tree="u" * 40)
        self.assertEqual((decision["decision"], decision["reason"]), ("full_run", "candidate_tree_changed"))
        self.assertEqual(decision["run"], ["test_alpha", "test_beta"])

    def test_no_passed_verification_runs_everything(self):
        decision = decide(verified=None, verified_tree=None)
        self.assertEqual((decision["decision"], decision["reason"]), ("full_run", "no_passed_verification"))
        self.assertEqual(decision["run"], ["test_alpha", "test_beta"])

    def test_an_unknown_base_move_runs_everything(self):
        decision = decide(base_checks=None)
        self.assertEqual(decision["reason"], "base_move_selection_unavailable")
        self.assertEqual(decision["run"], ["test_alpha", "test_beta"])

    def test_checks_verification_did_not_run_still_run(self):
        decision = decide(change_checks=["test_alpha", "test_deferred", "tools/postgres_x_proof.py"])
        self.assertEqual(decision["decision"], "rerun_affected")
        self.assertEqual(decision["unproved"], ["test_deferred", "tools/postgres_x_proof.py"])
        self.assertEqual(decision["run"], ["test_deferred", "tools/postgres_x_proof.py"])

    def test_required_host_proof_modules_always_run(self):
        decision = decide(required=["test_alpha"])
        self.assertEqual(decision["run"], ["test_alpha"])

    def test_a_narrowed_receipt_is_not_release_authority(self):
        self.assertFalse(verdict_reuse.releasable({"verdict_reuse": decide()}))
        self.assertFalse(verdict_reuse.releasable({"verdict_reuse": decide(base_checks=["test_beta"])}))
        self.assertTrue(verdict_reuse.releasable({"verdict_reuse": decide(candidate_tree="u" * 40)}))
        self.assertTrue(verdict_reuse.releasable({}))


def node(identity, kind, payload, created, creator="agentos"):
    return SimpleNamespace(id=identity, type=kind, payload=payload, provenance={"creator": creator},
                           created_at=created)


class FakeGraph:
    def __init__(self, nodes):
        self.nodes = nodes

    def neighbors(self, run_id, *, edge_type=None, direction="out"):
        return [(None, item) for item in self.nodes]

    def produced_events(self, run_id, *, kind):
        return [item for item in self.nodes if item.type == "Event" and item.payload.get("kind") == kind]


class VerifiedFactsTest(unittest.TestCase):
    head, base = "c" * 40, "0" * 40

    def event(self, identity, created, **payload):
        return node(identity, "Event", {"kind": verdict_reuse.SELECTED_EVENT, "head_commit": self.head,
                                        "base_commit": self.base, "covered_modules": ["test_alpha"],
                                        "added_modules": ["test_beta"], **payload}, created)

    def evidence(self, identity, created, **payload):
        return node(identity, "Evidence", {"passed": True, "head_commit": self.head, "base_commit": self.base,
                                           **payload}, created)

    def test_the_newest_passed_verification_of_the_head_is_reused(self):
        graph = FakeGraph([self.evidence("e1", "1"), self.event("v1", "1"),
                           self.evidence("e2", "2"), self.event("v2", "2", added_modules=["test_gamma"])])
        facts = verdict_reuse.verified_facts(graph, "run", self.head)
        self.assertEqual((facts["evidence_id"], facts["event_id"]), ("e2", "v2"))
        self.assertEqual(facts["covered"], ["test_alpha", "test_gamma"])

    def test_a_failed_or_foreign_verification_is_not_reused(self):
        self.assertIsNone(verdict_reuse.verified_facts(
            FakeGraph([self.evidence("e1", "1", passed=False), self.event("v1", "1")]), "run", self.head))
        self.assertIsNone(verdict_reuse.verified_facts(
            FakeGraph([self.evidence("e1", "1"), self.event("v1", "1")]), "run", "d" * 40))
        self.assertIsNone(verdict_reuse.verified_facts(
            FakeGraph([node("e1", "Evidence", {"passed": True, "head_commit": self.head, "base_commit": self.base},
                            "1", creator="worker"), self.event("v1", "1")]), "run", self.head))

    def test_a_selection_event_without_its_head_vouches_for_nothing(self):
        legacy = node("v1", "Event", {"kind": verdict_reuse.SELECTED_EVENT, "covered_modules": ["test_alpha"]}, "1")
        self.assertIsNone(verdict_reuse.verified_facts(FakeGraph([self.evidence("e1", "1"), legacy]), "run",
                                                       self.head))

    def test_a_passed_gate_fallback_covers_only_its_passed_groups(self):
        event = {"covered_modules": [], "added_modules": [], "gate_fallback": {
            "passed": True,
            "shards": [{"label": "linux:1", "checks": ["test_alpha", "test_beta"]},
                       {"label": "macos:2", "checks": ["test_sandbox"]}],
            "results": [{"label": "linux:1", "status": "passed"}, {"label": "macos:2", "status": "advisory"}]}}
        self.assertEqual(verdict_reuse.covered_checks(event), {"test_alpha", "test_beta"})

    def test_a_module_left_out_of_its_shard_counts_only_when_its_authored_command_passed(self):
        cover = [{"label": "declared:test_gamma", "checks": ["test_gamma"], "shard": "linux:1"},
                 {"label": "declared:test_delta", "checks": ["test_delta"], "shard": "linux:1"}]
        event = {"gate_fallback": {
            "passed": True, "shards": [{"label": "linux:1", "checks": ["test_alpha"]}], "declared_cover": cover,
            "results": [{"label": "linux:1", "status": "passed"},
                        {"label": "declared:test_gamma", "status": "passed"},
                        {"label": "declared:test_delta", "status": "not_run"}]}}
        self.assertEqual(verdict_reuse.covered_checks(event), {"test_alpha", "test_gamma"})
        event["gate_fallback"]["passed"] = False
        self.assertEqual(verdict_reuse.covered_checks(event), set())


class MergeGateTest(unittest.TestCase):
    """Deployer.evaluate_candidate_gate runs only what the reuse decision names."""

    prospective, main, verified_base = "f" * 40, "e" * 40, "0" * 40

    def setUp(self):
        self.enterContext(mock.patch("agentos.release_checks.environment_identity",
                                     return_value="test-environment"))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.state = root / "state"
        self.state.mkdir()
        repo = self.state / DEPLOY_CHECKOUT_NAME
        repo.mkdir()
        (root / "source").mkdir()
        self.config = DeployConfig(repo, Path("/usr/bin/python3"), self.state)
        self.config.deployment_file.write_text(json.dumps({
            "schema": 1, "deployed_commit": "a" * 40, "checkout": str(repo),
            "source_repository": str(root / "source"), "git_common_dir": str(root / "common"),
            "remote": {"name": "origin", "url": "repo-url"}}))

    def deployer(self, *, change, base_move, trees, paths=("agentos/service.py",)):
        deployer = Deployer(self.config)
        self.plans, self.runs, self.argvs = [], [], []

        def git(*args, **_kwargs):
            if args[:3] == ("worktree", "add", "--quiet"):
                Path(args[-2]).mkdir(parents=True)
            elif args[:3] == ("worktree", "remove", "--force"):
                Path(args[-1]).rmdir()
            return subprocess.CompletedProcess([], 0, "", "")

        def output(*args, **_kwargs):
            if args[0] == "status" or args[0] == "merge-base":
                return ""
            if args[0] == "show":
                return "prospective-tree"
            if args[0] == "rev-parse" and args[1].endswith("^{tree}"):
                return trees[args[1].removesuffix("^{tree}")]
            return self.prospective

        def plan(worktree, base, candidate, head=None):
            self.plans.append((base, candidate, head))
            return {"kind": "focused", "reason": "fixture", "base_commit": base, "paths": list(paths),
                    "modules": list(base_move if head else change)}

        def run(argv, **_kwargs):
            self.argvs.append(list(argv))
            self.runs.append([argv[index + 1] for index, arg in enumerate(argv) if arg == "--gate-module"])
            path = Path(argv[argv.index("--verdict-path") + 1])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"schema": "agentos.gate-verdict.v1", "passed": True, "complete": True,
                                        "failed_modules": [], "wedged_modules": [], "shard_status": []}))
            return subprocess.CompletedProcess(argv, 0, "", "")

        deployer.git = mock.Mock(side_effect=git)
        deployer._output = mock.Mock(side_effect=output)
        deployer._candidate_gate_scope = mock.Mock(side_effect=plan)
        deployer._run = mock.Mock(side_effect=run)
        deployer._prepare_fly_gate = mock.Mock(side_effect=AssertionError("no Fly for a focused merge gate"))
        return deployer

    def gate(self, deployer, *, facts=True, candidate="c" * 40):
        verified = {"candidate": candidate,
                    "facts": {**VERIFIED, "base_commit": self.verified_base} if facts else None}
        return deployer.evaluate_candidate_gate(self.prospective, scope_base=self.main, verified=verified)

    def test_reuse_runs_no_checks_and_records_the_decision(self):
        deployer = self.deployer(change=["test_alpha", "test_beta"], base_move=["test_other"],
                                 trees={"c" * 40: TREE})
        receipt = self.gate(deployer)
        self.assertEqual(self.runs, [])
        self.assertTrue(receipt["result"]["passed"])
        decision = receipt["verdict_reuse"]
        self.assertEqual((decision["decision"], decision["candidate_tree"], decision["verified_base"],
                          decision["current_base"], decision["intersection"]),
                         ("reuse", TREE, self.verified_base, self.main, []))
        self.assertEqual(self.plans, [(self.main, self.prospective, None),
                                      (self.verified_base, self.prospective, self.main)])
        recorded = json.loads((self.state / "verification-evidence/deploy" / f"{self.prospective}.json")
                              .read_text())
        self.assertEqual(recorded["verdict_reuse"]["decision"], "reuse")
        self.assertEqual(list((self.state / "verification-evidence/deploy").glob("tree-*.json")), [])
        deployer._output = mock.Mock(side_effect=lambda *args, **_: "prospective-tree" if args[0] == "show"
                                     else self.main)
        self.assertIsNone(deployer._cached_gate_receipt(self.prospective), "a release runs its own gate")

    def test_an_intersecting_base_move_reruns_only_the_affected_checks(self):
        deployer = self.deployer(change=["test_alpha", "test_beta"], base_move=["test_beta", "test_other"],
                                 trees={"c" * 40: TREE})
        receipt = self.gate(deployer)
        self.assertEqual(self.runs, [["test_beta"]])
        self.assertEqual(receipt["verdict_reuse"]["intersection"], ["test_beta"])

    def test_a_changed_tree_runs_the_whole_selection(self):
        deployer = self.deployer(change=["test_alpha", "test_beta"], base_move=["test_other"],
                                 trees={"c" * 40: TREE, "d" * 40: "u" * 40})
        receipt = self.gate(deployer, candidate="d" * 40)
        self.assertEqual(self.runs, [["test_alpha", "test_beta"]])
        self.assertEqual(receipt["verdict_reuse"]["decision"], "full_run")
        self.assertEqual(len(self.plans), 1, "no base-move plan without an identical tree")

    def test_no_verification_runs_the_whole_selection(self):
        deployer = self.deployer(change=["test_alpha", "test_beta"], base_move=[], trees={"c" * 40: TREE})
        receipt = self.gate(deployer, facts=False)
        self.assertEqual(self.runs, [["test_alpha", "test_beta"]])
        self.assertEqual(receipt["verdict_reuse"]["reason"], "no_passed_verification")

    def test_a_merge_gate_skips_mac_groups_unless_the_change_is_apple_native(self):
        for paths, extra, blocking in ((["agentos/service.py"], (), False),
                                       (["apps/ios/AgentOS/Theme/Tokens.swift"], (), True),
                                       (["agentos/runner/sandbox.py"], (), True),
                                       (["agentos/service.py"], ("test_sandbox",), True)):
            with self.subTest(paths=paths, extra=extra):
                deployer = self.deployer(change=["test_alpha", "test_deferred", *extra], base_move=[],
                                         trees={"c" * 40: TREE}, paths=paths)
                receipt = deployer.evaluate_candidate_gate(
                    self.prospective, scope_base=self.main, extra_modules=list(extra),
                    verified={"candidate": "c" * 40, "facts": {**VERIFIED, "base_commit": self.main}})
                self.assertEqual("--skip-macos" in self.argvs[0], not blocking)
                self.assertEqual(receipt["mac_gate"]["blocking"], blocking)
                if not blocking:
                    self.assertFalse(verdict_reuse.releasable(receipt), "a release still runs the Mac groups")

    def test_a_release_gate_keeps_its_mac_groups(self):
        deployer = self.deployer(change=["test_alpha"], base_move=[], trees={})
        receipt = deployer.evaluate_candidate_gate(self.prospective)
        self.assertNotIn("--skip-macos", self.argvs[0])
        self.assertNotIn("mac_gate", receipt)

    def test_a_release_gate_records_no_reuse(self):
        deployer = self.deployer(change=["test_alpha"], base_move=[], trees={})
        receipt = deployer.evaluate_candidate_gate(self.prospective)
        self.assertEqual(self.runs, [["test_alpha"]])
        self.assertNotIn("verdict_reuse", receipt)


if __name__ == "__main__":
    unittest.main()
