"""tools/brain_zero_touch_report.py: the graph alone decides PASS or FAIL."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agentos import brain_delegation
from agentos.goal_contract import parse_goal_contract

try:
    from factories import NativeGraphCase
except ImportError:
    from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "brain_zero_touch_report", ROOT / "tools/brain_zero_touch_report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def add_derived_fixture(graph, goal, seed_ids, repo_root, *, settle, missing=None,
                        state="MERGED", via_job=False):
    """Append valid or deliberately incomplete records to a disposable graph."""
    identity = "github.com/btmerr/example"
    grant, _ = brain_delegation.create_decision(
        graph, goal=goal, idea_ids=seed_ids, repo_root=repo_root,
        repository_identity=identity, brain_epoch=2, actor="operator-brain")
    owner = graph.put_node("Answer", {"choice": "authorize", "approver": "brian"},
                           {"creator": "brian", "channel": "browser"})
    graph.put_edge(owner.id, grant.id, "answers")
    evidence = graph.put_node("Event", {
        "kind": "operator_brain.goal_acceptance", "signal": "failed",
        "standing_intent_id": goal.id, "merge_commit": "AbCd0123-exact-commit",
    }, {"creator": "operator-brain"})
    text = f"Repair failure\n## Evidence\n{evidence.id}\n## Writable paths\nsrc/tool.py"
    binding = brain_delegation.active_derived_idea_grant(
        graph, evidence_id=evidence.id, text=text,
        contract=parse_goal_contract(goal.payload["statement"]),
        repository_identity=identity, brain_epoch=2, actor="operator-brain")
    assert binding is not None
    if missing == "answer":
        unanswered = graph.put_node("Decision", dict(grant.payload),
                                     {"creator": "operator-brain"})
        graph.put_edge(unanswered.id, goal.id, "decides")
        binding = {**binding, "decision_id": unanswered.id, "answer_id": "missing-answer"}
    elif missing == "grant":
        binding = {**binding, "decision_id": "missing-grant"}
    idea = graph.put_node("Idea", {"text": text, "status": "queued",
                                  "repository_root": repo_root},
                          {"creator": "operator-brain"})
    effect = graph.put_node("Event", {
        "kind": "operator_brain.action", "action": "submit_idea",
        "action_class": "derived_idea", "status": "success",
        "authorization_mode": "goal_delegated", "repository_identity": identity,
        "standing_intent_id": goal.id, "goal_delegation": binding,
        "target": {"evidence_id": evidence.id, "text": text},
        "result": {"idea_id": idea.id},
    }, {"creator": "operator-brain"})
    mission = None
    if state is not None:
        mission = graph.put_node("Mission", {
            "goal": "Repair failure", "state": "SPEC_READY",
            "work_binding": {"work_id": idea.id}, "repository": {"root": repo_root},
        }, {"creator": "agentos"})
        result = {"mission_id": mission.id}
        if via_job:
            result = {"job_id": "job-" + idea.id, "status": "queued"}
            settle(graph, result["job_id"], mission.id, idea_id=idea.id)
        graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "standing_intent_id": goal.id, "status": "success",
            "authorization_mode": "do_and_report",
            "action_class": "plan_queued", "eligibility": {"eligible": True},
            "target": {"idea_id": idea.id}, "result": result,
        }, {"creator": "operator-brain"})
        graph.put_node("Event", {"kind": "workflow.transition", "mission": mission.id,
                                 "state": state, "actor": "agentos"},
                       {"creator": "agentos"})
    return {"goal": goal, "idea": idea, "grant": grant, "effect": effect,
            "evidence": evidence, "binding": binding, "mission": mission}


class ZeroTouchReportTest(NativeGraphCase):
    def setUp(self):
        from agentos.storage.blobs import BlobStore
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.tool = load_tool()
        # Settled planning jobs keep their results in this blob store; the
        # tool opens the same one through the state root's configuration.
        self.graph.blobs = BlobStore(self.root / "blobs")
        self.state = self.configure_native_state()

    def write_position(self):
        """The workspace's graph and journal heads; any write moves them."""
        return [tuple(row) for table in ("graph_heads", "journal_heads")
                for row in self.admin.execute(
                    f"SELECT * FROM agentos.{table} WHERE workspace_id=%s",
                    (self.scope.workspace,)).fetchall()]

    def _delegated_goal(self, *, repository=False, repo_root="/repo", contract=2,
                        channel="browser"):
        tags = ["operator-brain", "standing-intent", "brain-epoch-2"]
        goal = self.graph.put_node("Memory", {
            "statement": "Complete the named work",
            "scope": {"repo_root": repo_root},
            "tags": tags + (["brain-scope:repository_owner_queued"]
                            if repository else []),
        }, {"creator": "operator-brain"})
        idea = self.graph.put_node(
            "Idea", {"text": "Ship the tool", "status": "queued",
                     "repository_root": repo_root},
            {"creator": "brian"})
        scope = ({"scope_kind": "repository_owner_queued", "idea_ids": [],
                  "repo_root": repo_root} if repository
                 else {"idea_ids": [idea.id]})
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.goal_delegation",
            "delegation_contract_version": contract, "goal_id": goal.id,
            "mission_ids": [], **scope,
            "action_classes": ["mission_approval", "plan_queued", "retry"],
        }, {"creator": "operator-brain"})
        self.graph.put_edge(decision.id, goal.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", **({"channel": channel} if channel else {})})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return goal, idea, decision, answer

    def _planned_mission(self, goal, idea, *, via_job=True, **payload):
        mission = self.graph.put_node(
            "Mission", {"goal": "Ship the tool", "idea_id": idea.id,
                        "state": "SPEC_READY", **payload},
            {"creator": "agentos"})
        result = ({"job_id": "job-1", "status": "queued"} if via_job
                  else {"mission_id": mission.id})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "plan_queued",
            "status": "success", "standing_intent_id": goal.id,
            "authorization_mode": "goal_delegated",
            "goal_delegation": {"action_class": "plan_queued"},
            "target": {"idea_id": idea.id, "engine": "codex"},
            "result": result,
        }, {"creator": "operator-brain"})
        if via_job:
            self.settle_planning_job("job-1", mission.id, idea_id=idea.id)
        return mission

    def _transition(self, mission, prior, state, *, actor="agentos"):
        self.graph.put_node("Event", {
            "kind": "workflow.transition", "mission": mission.id,
            "prior_state": prior, "state": state, "trigger": state.lower(),
            "actor": actor, "at": "2026-09-03T20:00:00Z",
        }, {"creator": actor})

    def _merge(self, mission, *, sha="m" * 40):
        run = self.graph.put_node(
            "Run", {"allocation": {"run_id": "r1"}}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        pr = self.graph.put_node("PullRequest", {
            "number": 7, "url": "https://github.com/btmerr/x/pull/7",
            "head_commit": "h" * 40}, {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node("Receipt", {
            "effect": "merge", "sha": sha, "run": run.id},
            {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def _report(self, goal_id=None):
        return self.tool.report(self.graph, goal_id)

    def _derived(self, **kwargs):
        goal = self.graph.put_node("Memory", {
            "statement": "Repair failures\n## Budget\nderived_ideas 5\n"
                         "## Derivation paths\nsrc",
            "scope": {"repo_root": "/repo"},
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
        }, {"creator": "operator-brain"})
        seed = self.graph.put_node("Idea", {"text": "Seed", "status": "queued"},
                                   {"creator": "brian"})
        fixture = add_derived_fixture(self.graph, goal, [seed.id], "/repo",
                                      settle=lambda _graph, *args, **options:
                                      self.settle_planning_job(*args, **options), **kwargs)
        seed_mission = self._planned_mission(goal, seed, via_job=False)
        self._transition(seed_mission, "DRAFT_READY", "MERGED")
        return fixture

    def _cli(self, goal_id, *, json_output=False):
        output = io.StringIO()
        args = ["--state-root", str(self.state), "--goal", goal_id]
        with redirect_stdout(output):
            code = self.tool.main(args + (["--json"] if json_output else []))
        return code, json.loads(output.getvalue()) if json_output else output.getvalue()

    def test_derived_audit_and_failed_acceptance_agree_in_text_and_json_readonly(self):
        fixture = self._derived(via_job=True)
        before = self.write_position()
        files_before = sorted(self.state.rglob("*"))
        code, text = self._cli(fixture["goal"].id)
        json_code, result = self._cli(fixture["goal"].id, json_output=True)
        self.assertEqual((code, json_code), (0, 0))
        self.assertEqual(self.write_position(), before)
        self.assertEqual(sorted(self.state.rglob("*")), files_before)
        # The live state root gives the same answer from the same native graph.
        with redirect_stdout(io.StringIO()) as live:
            self.assertEqual(self.tool.main(["--state-root", str(self.state), "--goal",
                                             fixture["goal"].id, "--json"]), 0)
        self.assertEqual(json.loads(live.getvalue()), result)
        self.assertEqual(result["related_touch_count"], 0)
        row, = result["derived_ideas"]
        expected = {"idea_id": fixture["idea"].id,
                    "evidence_id": fixture["evidence"].id,
                    "evidence_kind": "operator_brain.goal_acceptance",
                    "grant_decision_id": fixture["grant"].id, "audit": "ok"}
        for key, value in expected.items():
            self.assertEqual(row[key], value)
            self.assertIn(value, text)
        self.assertEqual(row["at"], fixture["effect"].created_at)
        self.assertEqual(row["missions"], [{"mission_id": fixture["mission"].id,
                                           "final_state": "MERGED"}])
        acceptance, = result["acceptance"]
        self.assertEqual(acceptance["merge_commit"], "AbCd0123-exact-commit")
        self.assertEqual(acceptance["signal"], "failed")
        for value in ("derived ideas:", "acceptance:", "audit=ok", "MERGED",
                      acceptance["merge_commit"], "signal=failed"):
            self.assertIn(value, text)

    def test_derived_missing_answer_retains_failed_row_and_exits_one(self):
        fixture = self._derived(missing="answer")
        before = self.write_position()
        code, text = self._cli(fixture["goal"].id)
        json_code, result = self._cli(fixture["goal"].id, json_output=True)
        self.assertEqual((code, json_code), (1, 1))
        self.assertEqual(result["derived_ideas"][0]["audit"], "FAIL")
        self.assertEqual(result["derived_ideas"][0]["grant_decision_id"],
                         fixture["binding"]["decision_id"])
        self.assertIn(fixture["idea"].id, text)
        self.assertIn("audit=FAIL", text)
        self.assertEqual(self.write_position(), before)

    def test_missing_related_records_and_authority_still_get_audited(self):
        goal, _, _ = self._merged_run()
        effect = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "action_class": "derived_idea", "standing_intent_id": goal.id,
            "target": {"evidence_id": "absent-evidence"},
            "result": {"idea_id": "absent-idea"},
        }, {"creator": "operator-brain"})
        with patch.object(brain_delegation, "audit_delegated_effect",
                          wraps=brain_delegation.audit_delegated_effect) as audit:
            code, result = self._cli(goal.id, json_output=True)
        self.assertEqual(code, 1)
        self.assertEqual(audit.call_args.args[1].id, effect.id)
        row, = result["derived_ideas"]
        self.assertEqual((row["idea_id"], row["evidence_id"], row["audit"]),
                         ("absent-idea", "absent-evidence", "FAIL"))
        self.assertIsNone(row["evidence_kind"])
        self.assertIsNone(row["grant_decision_id"])
        self.assertEqual(row["missions"], [])

    def test_derived_missing_and_nonterminal_missions_and_goal_isolation(self):
        missing = self._derived(state=None)
        active = self._derived(state="RUNNING")
        result = self._report(missing["goal"].id)
        self.assertEqual(len(result["derived_ideas"]), 1)
        self.assertEqual(result["derived_ideas"][0]["missions"], [])
        self.assertIn("missions=not recorded", self.tool.render(result))
        self.assertNotIn(active["idea"].id, self.tool.render(result))
        self.assertEqual([row["event_id"] for row in result["acceptance"]],
                         [missing["evidence"].id])
        active_result = self._report(active["goal"].id)
        self.assertEqual(active_result["derived_ideas"][0]["missions"][0]["final_state"],
                         "RUNNING")

    def test_new_arrays_are_empty_without_matching_records(self):
        self._derived()
        goal, _, _ = self._merged_run()
        code, result = self._cli(goal.id, json_output=True)
        self.assertEqual(code, 0)
        self.assertEqual(result["derived_ideas"], [])
        self.assertEqual(result["acceptance"], [])
        code, result = self._cli("absent-goal", json_output=True)
        self.assertEqual(code, 2)
        self.assertEqual(result["derived_ideas"], [])
        self.assertEqual(result["acceptance"], [])

    def test_no_authorized_delegation_is_its_own_status(self):
        self.assertEqual(self._report()["status"], "NO_DELEGATION")
        goal, idea, decision, answer = self._delegated_goal()
        # A second, non-owner answer disqualifies the Decision.
        other = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "operator-brain"})
        self.graph.put_edge(other.id, decision.id, "answers")
        self.assertEqual(self._report(goal.id)["status"], "NO_DELEGATION")

    def test_pass_requires_merged_missions_and_zero_related_touches(self):
        goal, idea, _, answer = self._delegated_goal()
        mission = self._planned_mission(goal, idea)
        for prior, state in (("SPEC_READY", "APPROVED"), ("APPROVED", "RUNNING"),
                             ("RUNNING", "VERIFYING"), ("VERIFYING", "REVIEWING"),
                             ("REVIEWING", "DRAFT_READY"), ("DRAFT_READY", "MERGED")):
            self._transition(mission, prior, state)
        self._merge(mission)
        # An owner answer on something unrelated is listed but not counted.
        unrelated = self.graph.put_node(
            "Decision", {"kind": "queue_groom_retirement", "options": ["keep"]},
            {"creator": "agentos"})
        stray = self.graph.put_node(
            "Answer", {"choice": "keep"}, {"creator": "brian"})
        self.graph.put_edge(stray.id, unrelated.id, "answers")

        result = self._report(goal.id)

        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["mission_ids"], [mission.id])
        self.assertEqual(result["related_touch_count"], 0)
        self.assertEqual(len(result["owner_touches"]), 1)
        self.assertFalse(result["owner_touches"][0]["related"])
        outcome = result["outcomes"][mission.id]
        self.assertEqual(outcome["final_state"], "MERGED")
        self.assertEqual(outcome["pull_request"]["number"], 7)
        self.assertEqual(outcome["merge_sha"], "m" * 40)
        self.assertEqual(
            [action["action"] for action in result["brain_actions"]],
            ["plan_queued"])
        text = self.tool.render(result)
        self.assertIn("status: PASS", text)
        self.assertIn("pull/7", text)

    def _rescued(self, goal, mission, *, by):
        """An authorization card on the mission answered by ``by``."""
        card = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization", "action": "retry_pipeline",
            "target": {"mission_id": mission.id}, "standing_intent_id": goal.id,
        }, {"creator": "operator-brain"})
        rescue = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": by})
        self.graph.put_edge(rescue.id, card.id, "answers")

    def test_owner_touch_after_authorize_fails_even_when_merged(self):
        goal, idea, _, _ = self._delegated_goal()
        mission = self._planned_mission(goal, idea, via_job=False)
        self._transition(mission, "DRAFT_READY", "MERGED")
        self._merge(mission)
        self._rescued(goal, mission, by="brian")

        result = self._report(goal.id)

        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["related_touch_count"], 1)
        self.assertEqual(result["owner_touches"][0]["category"], "rescues")
        [scored] = result["per_idea"]
        self.assertEqual((scored["verdict"], scored["related_touches"],
                          scored["final_states"]),
                         ("FAIL", 1, {mission.id: "MERGED"}))

    def test_unmerged_mission_fails_and_internal_answers_never_count(self):
        goal, idea, _, _ = self._delegated_goal()
        mission = self._planned_mission(goal, idea)
        self._transition(mission, "SPEC_READY", "APPROVED")
        card = self.graph.put_node("Decision", {
            "kind": "operator_brain.trust_ratification",
            "target": {"idea_id": idea.id}}, {"creator": "operator-brain"})
        policy = self.graph.put_node(
            "Answer", {"choice": "ratify"},
            {"creator": "policy:brain.trust.auto_ratify"})
        self.graph.put_edge(policy.id, card.id, "answers")

        result = self._report(goal.id)

        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["owner_touches"], [])
        self.assertEqual(result["outcomes"][mission.id]["final_state"],
                         "APPROVED")

    def test_touches_by_other_principals_are_listed_but_not_the_owners(self):
        goal, idea, _, _ = self._delegated_goal()
        mission = self._planned_mission(goal, idea, via_job=False)
        self._transition(mission, "DRAFT_READY", "MERGED")
        self._merge(mission)
        self._rescued(goal, mission, by="legacy-agent")
        self._transition(mission, "MERGED", "MERGED", actor="legacy-agent")

        result = self._report(goal.id)

        self.assertEqual(result["status"], "PASS",
                         "another principal's token is not the owner")
        self.assertEqual(result["related_touch_count"], 0)
        self.assertEqual({touch["category"] for touch in result["owner_touches"]},
                         {"foreign"})
        self.assertTrue(all(touch["actor_is_owner"] is False
                            for touch in result["owner_touches"]))
        self.assertIn("not the owner", self.tool.render(result))
        self._rescued(goal, mission, by="brian@github")
        result = self._report(goal.id)
        self.assertEqual(result["status"], "FAIL",
                         "the same person from the phone is the owner")
        self.assertEqual(result["related_touch_count"], 1)

    def _merged_run(self):
        goal, idea, decision, answer = self._delegated_goal()
        mission = self._planned_mission(goal, idea)
        self._transition(mission, "DRAFT_READY", "MERGED")
        self._merge(mission)
        return goal, idea, mission

    def test_direct_owner_approval_card_is_a_related_touch(self):
        goal, _, mission = self._merged_run()
        card = self.graph.put_node(
            "Decision", {"options": ["approve", "discard"]},
            {"creator": "agentos"})
        self.graph.put_edge(card.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve", "approver": "brian"},
            {"creator": "brian"})
        self.graph.put_edge(answer.id, card.id, "answers")

        result = self._report(goal.id)

        self.assertEqual(result["status"], "FAIL")
        touch = result["owner_touches"][0]
        self.assertEqual((touch["category"], touch["related"],
                          touch["mission_id"]), ("approvals", True, mission.id))

    def test_owner_driven_transition_reply_and_goal_command_are_touches(self):
        goal, idea, mission = self._merged_run()
        self._transition(mission, "FAILED", "RUNNING", actor="brian")
        conversation = self.graph.put_node(
            "Conversation", {"state": "PLANNING"}, {"creator": "agentos"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        planner_turn = self.graph.put_node(
            "Conversation", {"state": "PLANNING"}, {"creator": "oracle"})
        self.graph.put_edge(planner_turn.id, conversation.id, "supersedes")
        reply = self.graph.put_node(
            "Conversation", {"state": "PLANNING"}, {"creator": "brian"})
        self.graph.put_edge(reply.id, planner_turn.id, "supersedes")
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_lifecycle", "goal_id": goal.id,
            "action": "pause"}, {"creator": "operator-brain"})

        result = self._report(goal.id)

        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(
            sorted(t["category"] for t in result["owner_touches"]),
            ["goal_commands", "replies", "transitions"])
        self.assertTrue(all(t["related"] for t in result["owner_touches"]))

    def test_contract_one_and_forged_answers_never_select_a_delegation(self):
        # Graph nodes are append-only, so the contract-1 grant is recorded as such.
        goal, idea, decision, answer = self._delegated_goal(contract=1)
        self.assertEqual(self._report(goal.id)["status"], "NO_DELEGATION")

    def test_coverage_is_named_or_planned_missions_only(self):
        goal, idea, mission = self._merged_run()
        stray = self.graph.put_node(
            "Mission", {"goal": "old arm", "idea_id": idea.id,
                        "state": "CANCELLED"}, {"creator": "agentos"})

        result = self._report(goal.id)

        self.assertEqual(result["status"], "PASS")
        self.assertNotIn(stray.id, result["mission_ids"])

    def test_repository_scope_covers_owner_ideas_and_expects_a_count(self):
        goal, typed, _, _ = self._delegated_goal(repository=True)
        mission = self._planned_mission(goal, typed, via_job=False)
        self._transition(mission, "DRAFT_READY", "MERGED")
        self._merge(mission)
        # A second typed idea the Brain never picked up: covered, no mission.
        untouched = self.graph.put_node(
            "Idea", {"text": "Show local dates", "status": "queued",
                     "repository_root": "/repo"}, {"creator": "brian"})
        machine = self.graph.put_node(
            "Idea", {"text": "Machine idea", "status": "queued",
                     "repository_root": "/repo"}, {"creator": "operator-brain"})
        stray = self.graph.put_node(
            "Mission", {"goal": "stray", "idea_id": machine.id,
                        "state": "SPEC_READY"}, {"creator": "agentos"})

        result = self.tool.report(self.graph, goal.id)
        short = self.tool.report(self.graph, goal.id, expect_ideas=2)

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["scope_kind"], "repository_owner_queued")
        self.assertEqual(result["mission_ids"], [mission.id])
        self.assertNotIn(stray.id, result["mission_ids"])
        self.assertEqual([(row["idea_id"], row["verdict"], row["missions"])
                          for row in result["per_idea"]],
                         [(typed.id, "PASS", [mission.id]),
                          (untouched.id, "NO_MISSION", [])])
        self.assertIn("per idea (1 of 2 merged zero-touch)",
                      self.tool.render(result))
        self.assertEqual(short["status"], "FAIL")
        self.assertEqual(short["expected_ideas"], 2)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self.tool.main(["--state-root", str(self.state), "--goal",
                                   goal.id, "--expect-ideas", "1"])
        self.assertEqual(code, 0)
        self.assertIn("scope: repository_owner_queued", buffer.getvalue())

    def test_chain_requires_each_base_to_contain_the_earlier_merge(self):
        from tests.support import git
        repo = self.root / "chain-repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        shas = []
        for name in ("seed", "first-merge", "second-base"):
            (repo / name).write_text(name)
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", name)
            shas.append(git(repo, "rev-parse", "HEAD").strip())
        git(repo, "checkout", "-q", "--orphan", "elsewhere")
        (repo / "stray").write_text("stray")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "stray")
        stray = git(repo, "rev-parse", "HEAD").strip()
        root = str(repo)
        goal, first_idea, _, _ = self._delegated_goal(
            repository=True, repo_root=root)
        first = self._planned_mission(goal, first_idea, via_job=False)
        self._transition(first, "DRAFT_READY", "MERGED")
        self._merge(first, sha=shas[1])
        second_idea = self.graph.put_node(
            "Idea", {"text": "Search by tag", "status": "queued",
                     "repository_root": root}, {"creator": "brian"})
        second = self._planned_mission(
            goal, second_idea, via_job=False,
            repository={"root": root, "base_commit": shas[2]})
        self._transition(second, "DRAFT_READY", "MERGED")
        self._merge(second, sha="n" * 40)

        plain = self.tool.report(self.graph, goal.id)
        chained = self.tool.report(self.graph, goal.id, chain=True)
        self.assertEqual((plain["status"], plain["chain"]), ("PASS", []))
        self.assertEqual(chained["status"], "PASS")
        [link] = chained["chain"]
        self.assertEqual((link["earlier"], link["later"], link["verdict"]),
                         (first.id, second.id, "chained"))
        self.assertIn(f"-> {second.id} base={shas[2][:12]}: chained",
                      self.tool.render(chained))

        for base, verdict in ((stray, "unchained"), ("f" * 40, "unknown")):
            rewritten = self.graph.put_node("Mission", {
                **second.payload, "repository": {
                    "root": root, "base_commit": base}}, {"creator": "agentos"})
            links = self.tool.chain_links(self.graph, root, {
                first.id: {"merge_sha": shas[1]},
                rewritten.id: {"merge_sha": "n" * 40}})
            self.assertEqual([link["verdict"] for link in links], [verdict])
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self.tool.main(["--state-root", str(self.state), "--goal",
                                   goal.id, "--chain", "--expect-ideas", "2"])
        self.assertEqual(code, 0, buffer.getvalue())
        self.assertIn("chain (each base must contain", buffer.getvalue())
        single = self._delegated_goal(repository=True, repo_root=root + "-x")
        lone = self.tool.report(self.graph, single[0].id, chain=True)
        self.assertEqual(lone["status"], "FAIL",
                         "a chain needs two merged missions")

    def test_only_an_owner_channel_answer_selects_a_delegation(self):
        # Graph nodes are append-only: each channel answers its own grant.
        goal, *_ = self._delegated_goal(channel="native")
        self.assertNotEqual(self._report(goal.id)["status"], "NO_DELEGATION",
                            "the owner's own device counts")
        goal, *_ = self._delegated_goal(channel=None)
        self.assertEqual(self._report(goal.id)["status"], "NO_DELEGATION")

    def test_main_exit_codes(self):
        goal, idea, _, _ = self._delegated_goal()
        mission = self._planned_mission(goal, idea, via_job=False)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self.tool.main(["--state-root", str(self.state), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(buffer.getvalue())["status"], "FAIL")
        self._transition(mission, "DRAFT_READY", "MERGED")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                self.tool.main(["--state-root", str(self.state), "--goal", goal.id]), 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                self.tool.main(["--state-root", str(self.state), "--goal", "nope"]), 2)

    def test_main_refuses_a_state_root_without_a_native_graph(self):
        retired = self.root / "retired"
        retired.mkdir()
        error = io.StringIO()
        with patch.dict(os.environ), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(error):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            code = self.tool.main(["--state-root", str(retired), "--json"])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("brain_zero_touch_report.native_graph_required", error.getvalue())
        self.assertEqual(list(retired.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
