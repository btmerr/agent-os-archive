"""A NEEDS-YOU card must explain itself: the mission's goal, what each verb
does, and — when auto-merge is blocked — the PR, the conflicting paths or the
gate that went red. Cards raised before the fields existed reconstruct them,
and a card whose PR has since merged withdraws even after its worktree is gone.
"""

import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentos.service import NO_CANONICAL_GATE_COMMAND, MissionService

import test_auto_merge
from test_auto_merge import InstantVerificationRunner, StubRemote
from support import copy_repository_fixture, use_fly_verification_boundary
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase


class CompositionGateRemote(StubRemote):
    """A delivery remote on the modern prospective-gate contract whose gate
    comes back red — the second auto-merge-blocked producer."""

    def resolve_merge_inputs(self, record):
        return {"base": "b" * 40, "candidate": "c" * 40}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None, verification_commands=None, **_options):
        return {"disposition": "red", "command": " ".join(canonical_argv or []),
                "output": "FAILED (failures=1) test_thing", "base": base,
                "candidate": candidate}


class DecisionCardDetailTest(NativeGraphCase):
    def setUp(self):
        NativeGraphCase.setUp(self)
        DecisionCardDetailTest._patch_seams(self)
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        root = self.root.resolve()
        self.repo = root / "repo"
        copy_repository_fixture(self.repo, green_test=True, origin=True)
        self.state_root = root / "state"

    def _patch_seams(self):
        use_fly_verification_boundary(self)
        verification = patch(
            "agentos.runner.verify.VerificationRunner", InstantVerificationRunner,
        )
        verification.start()
        self.addCleanup(verification.stop)
        # Decision-card tests stop at delivery outcomes.  Receipt generation
        # and fail-closed validation are independently covered by the exact-
        # head verification tests.
        receipt_validation = patch.object(
            MissionService, "_verification_receipts_valid", return_value=True,
        )
        receipt_validation.start()
        self.addCleanup(receipt_validation.stop)

    # The native service: checkout bound to the project, catalog repository
    # identity set, and the shared fake scorer on the real scored gate path.
    _service = test_auto_merge.AutoMergeTest._service

    def _to_draft_ready(self, service):
        view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(),
                                engine="stub")
        mission_id = view["mission_id"]
        service.approve(mission_id=mission_id, digest=view["mission_digest"],
                        base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=mission_id)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            view = service.poll(mission_id=mission_id)
            if view["state"] in ("DRAFT_READY", "FAILED", "WAITING",
                                 "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
                return view
            time.sleep(0.01)
        raise AssertionError(view["state"])

    def _blocked_run(self, remote):
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        with patch("agentos.runner.worktrees.WorktreeManager.mechanical_redelivery",
                   return_value={"disposition": "textual_conflicts",
                                 "conflicts": remote.conflicts}):
            view = self._to_draft_ready(service)
        return service, view

    def _blocked_card(self, service):
        cards = [d for d in service.open_decisions()
                 if d.get("kind") == "auto_merge_blocked"]
        self.assertEqual(len(cards), 1, cards)
        return cards[0]

    # --- structured fields at creation ------------------------------------

    def test_textual_conflict_producer_stamps_structured_fields(self):
        # The native merge runs the composition gate before any merge call,
        # so textual conflicts block there; it names no canonical command.
        remote = StubRemote(self.repo, conflicting=True,
                            conflicts=["z.txt", "a.txt"])
        service, _ = self._blocked_run(remote)
        node = [n for n in service.graph.nodes_of_type("Decision", limit=50)
                if n.payload.get("kind") == "auto_merge_blocked"][0]
        self.assertEqual(node.payload["pr_url"], "https://example.test/pr/7")
        self.assertEqual(node.payload["pr_number"], 7)
        self.assertEqual(node.payload["blocker"], "composition_gate")
        self.assertEqual(node.payload["conflicts"], ["z.txt", "a.txt"])
        self.assertEqual(node.payload["gate_command"], NO_CANONICAL_GATE_COMMAND)
        self.assertTrue(node.payload["repository"])
        self.assertIn("textual_conflicts", node.payload["why_now"])

    def test_protected_acceptance_card_reports_failed_host_proof(self):
        remote = CompositionGateRemote(self.repo)
        gate = {"disposition": "protected_acceptance_failed",
                "protected_acceptance": {"passed": False, "host_proofs": {
                    "results": [{"command": ["python3", "proof.py"],
                                 "passed": False, "output_tail": "host failure"}]}}}
        with patch.object(remote, "prospective_merge_gate", return_value=gate):
            service, _ = self._blocked_run(remote)
        self.assertEqual(self._blocked_card(service)["diagnostic"],
                         "protected_acceptance_failed host proof python3 proof.py:\nhost failure")

    def test_protected_acceptance_diagnostic_sources_order_and_limit(self):
        service = self._service(StubRemote(self.repo))
        pr = service.graph.put_node("PullRequest", {"number": 7}, {"creator": "test"})
        protected = {"passed": False, "host_proofs": {"results": [
            {"command": "first", "passed": False, "output_tail": "first tail"},
            {"command": "passing", "passed": True, "output_tail": "omit me"},
            {"command": ["second", "arg"], "passed": False, "output_tail": "second tail"},
        ]}}
        expected = ("protected_acceptance_failed host proof first:\nfirst tail\n\n"
                    "protected_acceptance_failed host proof second arg:\nsecond tail")
        for source in ("evidence", "receipt"):
            with self.subTest(source=source):
                evidence = {"protected_acceptance": protected}
                if source == "receipt":
                    receipt = service.graph.put_node(
                        "Receipt", {"effect": "prospective_merge_gate", **evidence},
                        {"creator": "test"})
                    service.graph.put_edge(receipt.id, pr.id, "receipt_of")
                    evidence = {}
                fields = service._blockage_fields(None, pr, "composition_gate", {"evidence": evidence})
                self.assertEqual(fields["diagnostic"], expected)
        fields = service._blockage_fields(None, pr, "composition_gate", {
            "evidence": {"output": "gate output", "protected_acceptance": protected}})
        self.assertEqual(fields["diagnostic"], "gate output")
        protected["host_proofs"]["results"][0]["output_tail"] = "y" * 3000
        protected["host_proofs"]["results"][-1]["output_tail"] = "x" * 3000
        fields = service._blockage_fields(None, pr, "composition_gate", {
            "evidence": {"protected_acceptance": protected}})
        self.assertEqual(len(fields["diagnostic"]), 2000)
        self.assertTrue(fields["diagnostic"].startswith(
            "protected_acceptance_failed host proof first:\nyyy"))

    # --- goal + option effects on every decision class -------------------

    def test_every_decision_class_reports_goal_and_option_effects(self):
        service = self._service(StubRemote(self.repo))
        mission = NativeCase.mission(self, "card-goal", goal="Make the queue explain itself")
        classes = [
            ["approve", "revise", "discard"],
            ["approve_amendment", "reject_amendment"],
            ["cancel_run", "let_finish"],
            ["deliver", "abandon"],
            ["acknowledge"],
        ]
        for options in classes:
            decision = service.graph.put_node(
                "Decision", {"title": "t", "why_now": "w", "options": options},
                {"creator": "test"},
            )
            service.graph.put_edge(decision.id, mission.id, "decides")
        cards = {tuple(d["options"]): d for d in service.open_decisions()}
        self.assertEqual(len(cards), len(classes))
        for options in classes:
            card = cards[tuple(options)]
            self.assertEqual(card["mission_goal"],
                             "Make the queue explain itself")
            self.assertEqual(sorted(card["option_effects"]), sorted(options))
            for option in options:
                effect = card["option_effects"][option]
                self.assertTrue(effect.strip(), option)
                self.assertNotEqual(effect.strip(), option)

    def test_auto_merge_card_reports_the_mission_goal(self):
        remote = StubRemote(self.repo, conflicting=True, conflicts=["x.txt"])
        service, view = self._blocked_run(remote)
        card = self._blocked_card(service)
        mission = service.graph.require(view["mission_id"])
        self.assertEqual(card["mission_goal"], mission.payload["goal"])
        self.assertIn("acknowledge", card["option_effects"])

    def test_real_mission_target_projects_typed_reference_and_detail(self):
        service = self._service(StubRemote(self.repo))
        mission = NativeCase.mission(self, "card-navigation", goal="Keep real navigation")
        decision = service.graph.put_node(
            "Decision",
            {"title": "Choose", "question": "Proceed?",
             "rationale": "The queue is waiting.", "options": ["approve"]},
            {"creator": "test"})
        service.graph.put_edge(decision.id, mission.id, "decides")

        card = next(d for d in service.open_decisions()
                    if d["decision_id"] == decision.id)
        self.assertEqual(card["mission_id"], mission.id)
        self.assertEqual(card["mission_ref"]["type"], "Mission")
        self.assertEqual(card["mission_ref"]["id"], mission.id)
        self.assertEqual(card["question"], "Proceed?")
        self.assertEqual(card["rationale"], "The queue is waiting.")

    def test_non_mission_target_projects_null_mission_reference(self):
        service = self._service(StubRemote(self.repo))
        event = service.graph.put_node("Event", {"kind": "brain"},
                                      {"creator": "test"})
        decision = service.graph.put_node(
            "Decision",
            {"title": "Operator Brain", "question": "Apply the proposal?",
             "rationale": "It reduces unattended failures.",
             "options": ["approve", "reject"]},
            {"creator": "test"})
        service.graph.put_edge(decision.id, event.id, "decides")

        card = next(d for d in service.open_decisions()
                    if d["decision_id"] == decision.id)
        self.assertIsNone(card["mission_id"])
        self.assertIsNone(card["mission_ref"])
        self.assertEqual(card["question"], "Apply the proposal?")
        self.assertEqual(card["rationale"],
                         "It reduces unattended failures.")
        self.assertEqual(card["options"], ["approve", "reject"])

    def test_decision_without_target_projects_explicit_null_reference(self):
        service = self._service(StubRemote(self.repo))
        decision = service.graph.put_node(
            "Decision", {"title": "Standalone", "options": ["acknowledge"]},
            {"creator": "test"})
        card = next(d for d in service.open_decisions()
                    if d["decision_id"] == decision.id)
        self.assertIsNone(card["mission_id"])
        self.assertIsNone(card["mission_ref"])
        self.assertIsNone(card["question"])
        self.assertIsNone(card["rationale"])

    def test_non_actionable_decision_records_do_not_enter_needs_you(self):
        service = self._service(StubRemote(self.repo))
        genesis = service.graph.put_node(
            "Decision",
            {"kind": "epoch_genesis", "title": "Epoch 2 genesis"},
            {"creator": "test"},
        )
        empty = service.graph.put_node(
            "Decision",
            {"title": "Recorded product direction", "options": []},
            {"creator": "test"},
        )
        actionable = service.graph.put_node(
            "Decision",
            {"title": "Choose", "question": "Continue?",
             "options": ["continue"]},
            {"creator": "test"},
        )

        open_ids = {card["decision_id"] for card in service.open_decisions()}
        self.assertNotIn(genesis.id, open_ids)
        self.assertNotIn(empty.id, open_ids)
        self.assertIn(actionable.id, open_ids)

    # --- legacy cards gain detail without being recreated ----------------

    def test_legacy_card_reconstructs_pr_and_conflicts(self):
        remote = StubRemote(self.repo, conflicting=True,
                            conflicts=["src/a.py", "src/b.py"])
        service, view = self._blocked_run(remote)
        # A card as it was stored before this change: title and prose only.
        legacy = service.graph.put_node(
            "Decision",
            {"title": "Auto-merge blocked: https://example.test/pr/7",
             "why_now": "textual conflicts: src/a.py, src/b.py",
             "options": ["acknowledge"],
             "default": "PR stays open and unmerged",
             "consequence_if_ignored": "the batch continues; this PR waits"},
            {"creator": "agentos", "mission": view["mission_id"]},
        )
        service.graph.put_edge(legacy.id, view["mission_id"], "decides")
        card = [d for d in service.open_decisions()
                if d["decision_id"] == legacy.id][0]
        self.assertEqual(card["kind"], "auto_merge_blocked")
        self.assertEqual(card["pr_url"], "https://example.test/pr/7")
        self.assertEqual(card["pr_number"], 7)
        self.assertEqual(card["conflicts"], ["src/a.py", "src/b.py"])
        self.assertEqual(card["mission_goal"],
                         service.graph.require(view["mission_id"]).payload["goal"])
        # The stored node is untouched — reconstruction is read-time only.
        self.assertNotIn("pr_url", service.graph.require(legacy.id).payload)

    # --- stale cards: merged PR, vanished worktree -----------------------

    def _worktree_path(self, service, mission_id):
        row = service._mission_row(mission_id)
        run = service.graph.require(row["run_id"])
        return Path(run.payload["allocation"]["worktree_path"])

    def test_merged_pr_withdraws_card_after_worktree_cleanup(self):
        remote = StubRemote(self.repo, conflicting=True, conflicts=["x.txt"])
        service, view = self._blocked_run(remote)
        self.assertEqual(len(service.open_decisions()), 1)
        worktree = self._worktree_path(service, view["mission_id"])
        shutil.rmtree(worktree, ignore_errors=True)
        self.assertFalse(worktree.exists())
        remote.live_state = "MERGED"
        self.assertEqual(service.open_decisions(), [])
        answers = service.graph.nodes_of_type("Answer", limit=50)
        self.assertTrue(any(a.payload.get("choice") == "withdrawn" and
                            "observed MERGED" in a.payload.get("reason", "")
                            for a in answers))

    def test_unobservable_pr_state_keeps_the_card(self):
        # The native merge observes the PR before it merges, so GitHub
        # becomes unobservable only once the card exists.
        remote = StubRemote(self.repo, conflicting=True, conflicts=["x.txt"])
        service, view = self._blocked_run(remote)
        shutil.rmtree(self._worktree_path(service, view["mission_id"]),
                      ignore_errors=True)
        with patch.object(remote, "observe_pull_request",
                          side_effect=RuntimeError("gh unavailable")) as observed:
            self.assertEqual(len(service.open_decisions()), 1)
        observed.assert_called()


if __name__ == "__main__":
    unittest.main()
