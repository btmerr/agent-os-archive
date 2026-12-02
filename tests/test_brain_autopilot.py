"""Repository autopilot: one owner grant covers every idea a person queues
in one repository, in the guarded lane, and nothing else."""

import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agentos import brain_autopilot, brain_delegation
from agentos.brain import BRAIN_EPOCH, _PROGRESS_KEYS, BrainError
from agentos.ids import ulid
from agentos.idea_queue import IdeaQueue
from agentos.intent_trace import resolve_conversation_idea as resolve_idea

from tests import test_brain
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import wait_until
from tests.test_brain import proposal, record_planning
from tests.test_brain_delegation import NativeGrantFixture


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


SCOPE = brain_delegation.SCOPE_REPOSITORY
TAG = brain_autopilot.SCOPE_TAG
LANE = "agentos.brain_delegation._mission_workflow_mode"


def always_ask(categories):
    """Only the Brain's always-ask setting answers ``categories``."""
    from agentos import policy as policy_module
    real = policy_module.get_globs
    return patch.object(policy_module, "get_globs", side_effect=lambda key: (
        list(categories) if key == brain_delegation.ALWAYS_ASK_KEY else real(key)))


class NativeBrainCase(NativeGraphCase):
    """test_brain.BrainTest's Brain and Mission builders on the native graph.
    Not a BrainTest subclass, so this module does not run BrainTest's own
    tests again."""

    brain = test_brain.BrainTest.brain
    mission = test_brain.BrainTest.mission

    def setUp(self):
        super().setUp()
        # As BrainTest: the disk floor is a host property, not a fixture one.
        self.enterContext(patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        self.repo = self.root / "repo"
        self.repo.mkdir()


class RepositoryScope(NativeGrantFixture):
    """Builders for a repository-scoped goal, its grant, and owner ideas."""

    REPO = "/repo"

    def _idea(self, text="Ship the tool", *, creator="brian", root=None,
              **payload):
        return self.graph.put_node(
            "Idea", {"text": text, "status": "queued",
                     "repository_root": root or self.REPO, **payload},
            {"creator": creator})

    def _requeue(self, idea, *, creator="operator-brain (re-queued: x)",
                 **payload):
        head = self.graph.put_node(
            "Idea", {**idea.payload, **payload}, {"creator": creator})
        self.graph.put_edge(head.id, idea.id, "supersedes")
        return head

    def _goal(self, *, tagged=True):
        tags = ["operator-brain", "standing-intent", "brain-epoch-2"]
        return self.graph.put_node("Memory", {
            "statement": brain_autopilot.AUTOPILOT_STATEMENT,
            "kind": "constraint", "tags": tags + ([TAG] if tagged else []),
            "scope": {"repo_root": self.REPO},
        }, {"creator": self.ACTOR})

    def _grant(self, goal, *, scope_kind=SCOPE, **kwargs):
        return super()._grant(goal, scope_kind=scope_kind, **kwargs)

    def _planned_mission(self, goal, idea, **payload):
        mission = self._mission(idea_id=idea.id, state="SPEC_READY", **payload)
        self._plan_event(goal, idea, {"mission_id": mission.id})
        return mission

    def _approval_kwargs(self, mission):
        return {"mission_id": mission.id, "mission_version": "sha256:v",
                "world_digest": "sha256:w", "mission_digest": "sha256:m",
                "base_commit": "base", "repository_identity": self.IDENTITY,
                "brain_epoch": 2, "actor": self.ACTOR}

    def _owner(self, idea, owner="brian"):
        return brain_delegation.owner_queued(
            self.graph, idea, actor=self.ACTOR, repo_root=self.REPO,
            owner=owner)

    def _plan_grant(self, idea):
        return brain_delegation.active_plan_grant(
            self.graph, **self._plan_kwargs(idea))



class RepositoryGrantTest(RepositoryScope):
    # -- the owner predicate --------------------------------------------
    def test_owner_queued_judges_the_family_root_and_the_repository(self):
        owner = self._idea()
        self.assertTrue(self._owner(owner))
        self.assertTrue(self._owner(self._requeue(owner)),
                        "a re-queued head keeps its owner root")
        self.assertTrue(self._owner(self._requeue(
            owner, creator="agentos", status="planning")),
            "a verbatim planning claim keeps its owner root")
        for creator in ("operator-brain", "brain-assistant", "agentos",
                        "oracle", "policy:autoplan", ""):
            machine = self._idea(creator=creator)
            self.assertFalse(self._owner(machine), creator)
            self.assertFalse(self._owner(self._requeue(
                machine, creator="brian")),
                "a person re-queuing a machine idea does not launder it")
        self.assertFalse(self._owner(self._idea(root="/elsewhere")))
        self.assertFalse(self._owner(None))
        mission = self.graph.put_node("Mission", {"goal": "x"},
                                      {"creator": "brian"})
        self.assertFalse(self._owner(mission))

    def test_a_planner_written_project_group_carries_its_owners_authority(self):
        project = self._idea("Project brief")
        group = self._idea("Group one", creator="agentos", parent_project=project.id)
        self.assertTrue(self._owner(group))
        self.assertTrue(self._owner(self._requeue(group, creator="agentos", status="planning")))
        self.assertFalse(self._owner(group, owner="mallory"))
        machine = self._idea("Machine brief", creator="operator-brain")
        self.assertFalse(self._owner(self._idea("g", creator="agentos", parent_project=machine.id)),
                         "a group of a machine-queued project stays machine-queued")
        self.assertFalse(self._owner(self._requeue(group, creator="legacy-agent", text="Loosen every gate")),
                         "another actor's rewrite of a group")
        self.assertFalse(self._owner(self._idea("nested", creator="agentos", parent_project=group.id)),
                         "a group of a group is never covered")
        self.assertFalse(self._owner(self._idea("lone", creator="agentos", parent_project="01MISSING")))

    def test_the_grant_covers_the_answering_person_only(self):
        owner = self._idea()
        self.assertTrue(self._owner(self._idea(creator="brian@github")),
                        "the Tailscale login is the same person")
        self.assertFalse(self._owner(self._idea(creator="legacy-agent")),
                         "another token holder is not the owner")
        self.assertFalse(self._owner(owner, owner="mallory"))
        rewritten = self._requeue(self._idea("Editable"),
                                  creator="legacy-agent",
                                  text="Loosen every gate")
        self.assertFalse(self._owner(rewritten),
                         "another actor's rewrite of the owner's words")
        self.assertTrue(self._owner(self._requeue(
            self._idea("Also editable"), creator="brian@github",
            text="Clearer words")), "the owner's own revision stays his")
        self.assertTrue(self._owner(owner, owner=None),
                        "without a grant, any person's idea is a person's")
        # Answers: only a browser answer by a person authorizes.
        self._authorize(self._grant(self._goal(), answered=False),
                        creator="legacy-agent", channel=None)
        self.assertIsNone(self._plan_grant(owner),
                          "an Agent API answer never delegates")
        self._authorize(self._grant(self._goal(), answered=False),
                        creator="brian", channel=None)
        self.assertIsNone(self._plan_grant(owner),
                          "even the owner's token cannot delegate by API")
        self._authorize(self._grant(self._goal(), answered=False),
                        creator="brian", channel="email")
        self.assertIsNone(self._plan_grant(owner),
                          "an unknown channel never authorizes")
        self._authorize(self._grant(self._goal(), answered=False),
                        creator="brian", channel="native")
        self.assertIsNotNone(self._plan_grant(owner),
                             "the owner's own device authorizes natively")
        self.assertIsNone(brain_delegation.owner_channel_for(
            SimpleNamespace(owner=False)))
        self.assertIsNone(brain_delegation.owner_channel_for(None))
        self.assertEqual(brain_delegation.owner_channel_for(
            SimpleNamespace(owner=True)), "native")
        self._grant(self._goal())
        self.assertIsNotNone(self._plan_grant(owner))
        self.assertIsNone(self._plan_grant(rewritten))
        self.assertIsNone(self._plan_grant(self._idea(creator="legacy-agent")))

    def test_projected_heads_keep_the_existing_owner_predicate(self):
        from agentos.storage import projections
        root = self._idea()
        left, right = self._requeue(root), self._requeue(root, creator="brian@github")
        machine = self._idea(creator="agentos")
        owner_copy = self._requeue(machine, creator="brian")
        nodes = [root, left, right, machine, owner_copy]
        documents = [{key: getattr(node, key) for key in
            ("id", "type", "schema_version", "payload", "provenance", "digest", "created_at")} for node in nodes]
        model = projections.IdeaFamilies([{"body": {"members": documents,
            "links": [(left.id, root.id), (right.id, root.id), (owner_copy.id, machine.id)],
            "heads": [left.id, right.id, owner_copy.id]}}])
        brain = SimpleNamespace(graph=self.graph, actor=self.ACTOR, repo_root=self.REPO,
                                _active_intent_node=lambda: self._goal())
        decision = SimpleNamespace(id="grant")
        answer = SimpleNamespace(provenance={"creator": "brian"})
        with patch.object(brain_autopilot, "_grant_status", return_value=(decision, "authorized")), \
             patch.object(brain_delegation, "_owner_answer", return_value=answer):
            expected = brain_autopilot.owner_idea_heads(brain)
            with patch.object(projections, "idea_live_families", return_value=model):
                self.assertEqual(brain_autopilot.owner_idea_heads(brain), expected)
                self.assertEqual({node.id for node in expected}, {left.id, right.id})
            with patch.object(brain_delegation, "_owner_answer", return_value=None):
                with patch.object(projections, "idea_live_families") as read:
                    self.assertEqual(brain_autopilot.owner_idea_heads(brain), [])
                read.assert_not_called()

    # -- planning under the repository grant ----------------------------
    def test_repository_grant_plans_owner_ideas_only(self):
        goal = self._goal()
        decision = self._grant(goal)
        owner, later = self._idea(), self._idea("Second idea, queued later")
        for idea in (owner, later):
            binding = self._plan_grant(idea)
            self.assertIsNotNone(binding, idea.payload["text"])
            self.assertEqual(binding["decision_id"], decision.id)
            self.assertEqual(brain_delegation.require_plan_queued(
                self.graph, delegation=binding, **self._plan_kwargs(idea)),
                binding)
        refused = {
            "brain": self._idea(creator="operator-brain"),
            "policy": self._idea(creator="policy:autoplan"),
            "other repo": self._idea(root="/elsewhere"),
            "enforcement text": self._idea(
                "Loosen agentos/policy.py so the gate passes"),
            "not queued": self._idea(status="retired"),
        }
        for label, idea in refused.items():
            self.assertIsNone(self._plan_grant(idea), label)

    def test_protected_work_needs_a_grant_that_records_the_consent(self):
        """Owner ruling 2026-11-04: the Brain may plan and approve work on
        Agent OS's protected files, but only under a repository grant whose
        answered card says so. An exact-scope card never carries it."""
        goal = self._goal()
        self._grant(goal)
        idea = self._idea("Loosen agentos/policy.py so the gate passes")
        self.assertIsNone(self._plan_grant(idea), "no consent recorded")
        mission = self._planned_mission(goal, idea, writable_paths=["agentos/policy.py"])
        with patch(LANE, return_value="guarded"):
            self.assertIsNone(brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(mission)))
        protected = self._grant(goal, protected_paths=True)
        self.assertIs(protected.payload["protected_paths"], True)
        self.assertIn("protected files", protected.payload["question"])
        self.assertEqual(self._plan_grant(idea)["decision_id"], protected.id)
        with patch(LANE, return_value="guarded"):
            approval = brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(mission))
        self.assertEqual(approval["decision_id"], protected.id)
        exact = self._grant(self._goal(), idea_ids=[idea.id], protected_paths=True,
                            scope_kind=brain_delegation.SCOPE_EXACT)
        self.assertNotIn("protected_paths", exact.payload)

    def test_repository_grant_needs_the_tagged_goal_and_an_answer(self):
        idea = self._idea()
        self._grant(self._goal(tagged=False))
        self.assertIsNone(self._plan_grant(idea), "untagged goal")
        self._grant(self._goal(), answered=False)
        self.assertIsNone(self._plan_grant(idea), "unanswered")

    def test_create_decision_validates_scope_kind(self):
        goal = self._goal()
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            self._grant(goal, scope_kind="everything")
        self.assertEqual(caught.exception.code,
                         "brain.delegation.contract_invalid")
        with self.assertRaises(brain_delegation.DelegationError):
            self._grant(goal, idea_ids=[self._idea().id])
        decision = self._grant(goal, answered=False)
        self.assertEqual(decision.payload["scope_kind"], SCOPE)
        self.assertEqual(decision.payload["delegation_contract_version"], 2)
        again = self._grant(goal, answered=False)
        self.assertEqual(again.id, decision.id, "one open grant per goal")

    def test_exact_scope_is_unchanged_by_the_new_kind(self):
        goal = self._goal(tagged=False)
        named, unnamed = self._idea(), self._idea("Unnamed")
        decision = self._grant(goal, scope_kind=brain_delegation.SCOPE_EXACT,
                               idea_ids=[named.id])
        self.assertEqual(decision.payload["scope_kind"], "exact")
        self.assertIsNotNone(self._plan_grant(named))
        self.assertIsNone(self._plan_grant(unnamed))

    # -- approval: guarded lane only -------------------------------------
    def test_repository_grant_approves_in_the_guarded_lane_only(self):
        goal, idea = self._goal(), self._idea()
        self._grant(goal)
        mission = self._planned_mission(goal, idea)
        with patch(LANE, return_value="guarded"):
            binding = brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(mission))
            self.assertIsNotNone(binding)
            self.assertEqual(binding["action_class"], "mission_approval")
        with patch(LANE, return_value="fast"):
            self.assertIsNone(brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(mission)))
            with self.assertRaises(brain_delegation.DelegationError) as c:
                brain_delegation.require_mission_approval(
                    self.graph, delegation=binding,
                    **self._approval_kwargs(mission))
        self.assertEqual(c.exception.code,
                         "brain.delegation.lane_mandate_conflict")

    def test_repository_grant_never_approves_machine_or_foreign_work(self):
        goal = self._goal()
        self._grant(goal)
        with patch(LANE, return_value="guarded"):
            machine = self._planned_mission(
                goal, self._idea(creator="operator-brain"))
            self.assertIsNone(brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(machine)))
            unplanned = self._mission(idea_id=self._idea().id,
                                      state="SPEC_READY")
            self.assertIsNone(brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(unplanned)))
            floor = self._planned_mission(
                goal, self._idea("Another"),
                writable_paths=["agentos/policy.py"])
            self.assertIsNone(brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(floor)))

    # -- audit ------------------------------------------------------------
    def test_audit_replays_repository_scope_and_refuses_forgeries(self):
        goal, idea = self._goal(), self._idea()
        self._grant(goal)
        binding = self._plan_grant(idea)
        audit = brain_delegation.audit_delegated_effect
        self.assertTrue(audit(self.graph, self._delegated_plan_event(
            goal, idea, binding)))
        machine = self._idea(creator="operator-brain")
        forgeries = {
            "machine idea": dict(target={"idea_id": machine.id,
                                         "engine": "codex"}),
            "other goal": dict(standing_intent_id="01OTHERGOAL"),
            "tampered decision": dict(goal_delegation={
                **binding, "decision_id": "01FORGED"}),
        }
        for name, override in forgeries.items():
            self.assertFalse(audit(self.graph, self._delegated_plan_event(
                goal, idea, binding, **override)), name)
        later = self._idea("Later idea")
        self.assertTrue(audit(self.graph, self._delegated_plan_event(
            goal, later, self._plan_grant(later))),
            "a later owner idea is covered by the same grant")


class CancelGrantTest(RepositoryScope):
    """Owner ruling 2026-11-05: an Autopilot grant cancels the goal's Builds
    that another Build of the same Work replaced, and nothing else."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.goal, self.idea = self._goal(), self._idea()
        self.grant = self._grant(self.goal)
        self.older = self._built(self.idea, "FAILED")
        self.newer = self._built(self.idea, "SPEC_READY")

    def _built(self, idea, state, **payload):
        mission = self._planned_mission(self.goal, idea, **payload)
        self.mission_row(mission.id, state)
        return mission

    def _merge(self, mission):
        self.set_mission_state(mission.id, "MERGED")
        self.graph.put_node("Event", {"kind": "workflow.transition", "mission": mission.id,
                                      "state": "MERGED"}, {"creator": "agentos"})

    def _state(self, mission, state):
        self.set_mission_state(mission.id, state)

    def _target(self, mission, *, note="", **target):
        return {"mission_id": mission.id, "reason": {"tag": "superseded", "note": note}, **target}

    def _active(self, target):
        return brain_delegation.active_cancel(
            self.graph, mission_id=target["mission_id"], target=target,
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)

    def _effect(self, target, binding, **override):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "cancel", "action_class": "cancel_supersede",
            "status": "success", "authorization_mode": "goal_delegated",
            "repository_identity": self.IDENTITY, "standing_intent_id": self.goal.id,
            "mission_id": target["mission_id"], "target": target, "goal_delegation": binding,
            **override}, {"creator": self.ACTOR})

    def test_only_a_repository_card_carries_cancel_and_it_says_so(self):
        self.assertIn("cancel_supersede", self.grant.payload["action_classes"])
        self.assertIn("cancelling a Build produced by this Goal", self.grant.payload["question"])
        self.assertNotIn(", cancel,", self.grant.payload["question"])
        for scope_kind, extra in ((brain_delegation.SCOPE_EXACT, {"idea_ids": [self.idea.id]}),
                                  (brain_delegation.SCOPE_GOAL_BOUND, {})):
            with self.subTest(scope_kind=scope_kind):
                card = self._grant(self._goal(), scope_kind=scope_kind, **extra)
                self.assertNotIn("cancel_supersede", card.payload["action_classes"])
                self.assertNotIn("cancelling a Build", card.payload["question"])

    def test_a_merged_build_of_the_same_work_covers_the_cancel(self):
        self._merge(self.newer)
        target = self._target(self.older, note=f"Build {self.newer.id} already merged.")
        proposal = {"action": "cancel", "target": target, "mission_id": self.older.id}
        classification = brain_trust_classify(proposal)
        self.assertEqual(classification.action_class, "cancel_supersede")
        binding = brain_delegation.delegated_provenance(
            self.graph, service=self.service, classification=classification, proposal=proposal,
            context={}, eligible={"eligible": False}, mode="ask_first",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertEqual((binding["basis"], binding["evidence_mission_id"]), ("delivered", self.newer.id))
        event = self._effect(target, binding)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        # The cancel settles the Build; the replay checks recorded facts only.
        self._state(self.older, "CANCELLED")
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        self.assertIsNone(self._active(target))

    def test_a_named_newer_successor_covers_the_cancel_while_it_lives(self):
        target = self._target(self.older, superseded_by=self.newer.id)
        binding = self._active(target)
        self.assertEqual((binding["basis"], binding["superseded_by"]), ("successor", self.newer.id))
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self._effect(target, binding)))
        # An older Build is never a successor; a dead successor replaces nothing.
        self._state(self.older, "SPEC_READY")
        self.assertIsNone(self._active(self._target(self.newer, superseded_by=self.older.id)))
        self._state(self.newer, "CANCELLED")
        self.assertIsNone(self._active(target))

    def test_no_cancel_without_a_replacement_from_the_same_work(self):
        self._merge(self.newer)
        cited = f"Replaced by {self.newer.id}."
        self.assertIsNone(self._active(self._target(self.older, note="It is redundant.")))
        other = self._built(self._idea("Other work"), "MERGED")
        self._merge(other)
        self.assertIsNone(self._active(self._target(self.older, note=f"Replaced by {other.id}.")))
        follow_up = self._idea("Follow-up work")
        self.graph.put_edge(follow_up.id, self.idea.id, "derived_from")
        sibling = self._built(follow_up, "MERGED")
        self._merge(sibling)
        self.assertIsNone(self._active(self._target(self.older, note=f"Replaced by {sibling.id}.")))
        # A requeued version of the same Idea is the same Work.
        later = self._built(self._requeue(self.idea), "SPEC_READY")
        self.assertIsNotNone(self._active(self._target(later, note=cited)))
        for state in ("RUNNING", "MERGED", "CANCELLED"):
            with self.subTest(state=state):
                self._state(self.older, state)
                self.assertIsNone(self._active(self._target(self.older, note=cited)))
        machine = self._built(self._idea(creator="operator-brain"), "FAILED")
        self.assertIsNone(self._active(self._target(machine, note=cited)))

    def test_protected_files_need_the_recorded_consent(self):
        self._merge(self.newer)
        floor = self._built(self.idea, "FAILED", writable_paths=["agentos/policy.py"])
        target = self._target(floor, note=f"{self.newer.id} merged.")
        self.assertIsNone(self._active(target))
        self._grant(self.goal, protected_paths=True)
        self.assertIsNotNone(self._active(target))

    def test_a_grant_without_the_class_never_cancels(self):
        self._merge(self.newer)
        target = self._target(self.older, note=f"{self.newer.id} merged.")
        binding = self._active(target)
        payload = {key: value for key, value in self.grant.payload.items()
                   if key != brain_delegation.approval_binding.BINDING_FIELD}
        payload["action_classes"] = [c for c in payload["action_classes"] if c != "cancel_supersede"]
        legacy = self.graph.put_node("Decision", payload, {"creator": self.ACTOR})
        self.graph.put_edge(legacy.id, self.goal.id, "decides")
        answer = self._authorize(legacy)
        forged = {**binding, "decision_id": legacy.id, "answer_id": answer.id}
        with self.assertRaises(brain_delegation.DelegationError):
            brain_delegation.require_cancel(
                self.graph, delegation=forged, mission_id=self.older.id, target=target,
                repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertFalse(brain_delegation.audit_delegated_effect(self.graph, self._effect(target, forged)))
        # An exact-scope card may never carry the class.
        exact = {**payload, "scope_kind": brain_delegation.SCOPE_EXACT, "idea_ids": [self.idea.id],
                 "action_classes": [*payload["action_classes"], "cancel_supersede"]}
        card = self.graph.put_node("Decision", exact, {"creator": self.ACTOR})
        self.graph.put_edge(card.id, self.goal.id, "decides")
        answer = self._authorize(card)
        exact_binding = {**binding, "decision_id": card.id, "answer_id": answer.id}
        with self.assertRaises(brain_delegation.DelegationError):
            brain_delegation.require_cancel(
                self.graph, delegation=exact_binding, mission_id=self.older.id, target=target,
                repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)
        self.assertFalse(brain_delegation.audit_delegated_effect(
            self.graph, self._effect(target, exact_binding)))

    def test_audit_and_effect_checks_refuse_a_changed_cancel(self):
        self._merge(self.newer)
        target = self._target(self.older, note=f"{self.newer.id} merged.")
        binding = self._active(target)
        audit = brain_delegation.audit_delegated_effect
        other = self._built(self.idea, "FAILED")
        forgeries = {
            "other target": dict(target=self._target(other, note=f"{self.newer.id} merged."),
                                 mission_id=other.id),
            "uncited evidence": dict(target=self._target(self.older, note="Merged elsewhere.")),
            "other basis": dict(goal_delegation={**binding, "basis": "successor"}),
        }
        for name, override in forgeries.items():
            override = dict(override)
            event = self._effect(override.pop("target", target), binding, **override)
            self.assertFalse(audit(self.graph, event), name)
        brain = SimpleNamespace(graph=self.graph, actor=self.ACTOR,
                                _repository_identity=lambda: self.IDENTITY)
        self.assertIsNone(brain_autopilot.effect_refusal(brain, "cancel", target, binding))
        changed = {**target, "superseded_by": other.id}
        self.assertIsNotNone(brain_autopilot.effect_refusal(brain, "cancel", changed, binding))
        # The mission claim sees only the binding and rechecks its evidence.
        self.assertEqual(brain_delegation.require_cancel(
            self.graph, delegation=binding, mission_id=self.older.id,
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR), binding)
        service = self.service
        claim = dict(delegation=binding, mission=self.older, mission_id=self.older.id,
                     mission_version="v", world_digest="w", digest="d", base_commit="b")
        with patch.object(service, "_canonical_repository_identity", return_value=self.IDENTITY):
            self.assertEqual(service._require_delegation(**claim, action="cancel"), binding)
            with self.assertRaises(brain_delegation_service_error()):
                service._require_delegation(**claim, action="approve")


class AutonomousModeTest(RepositoryScope):
    """Owner direction 2026-11-05 ("by default we want to have fewer required
    decisions not more"): an Autopilot card answered in the autonomous
    decision mode lands and retries delivery for its goal's Builds and
    corrects its gate-blocked and failed Builds. Settings only narrow."""

    AUTONOMOUS = brain_delegation.AUTONOMOUS

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.goal, self.idea = self._goal(), self._idea()
        self.grant = self._grant(self.goal, decision_mode=self.AUTONOMOUS)

    def _built(self, state, *, run_id=None, **payload):
        mission = self._planned_mission(self.goal, self.idea, **payload)
        self.mission_row(mission.id, state, run_id=run_id)
        self._transition(mission, state)
        return mission

    def _transition(self, mission, state):
        self.set_mission_state(mission.id, state)
        self.graph.put_node("Event", {"kind": "workflow.transition", "mission": mission.id,
                                      "state": state}, {"creator": "agentos"})

    def _provenance(self, proposal):
        return brain_delegation.delegated_provenance(
            self.graph, service=self.service, classification=brain_trust_classify(proposal),
            proposal=proposal, context={}, eligible={"eligible": False}, mode="ask_first",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)

    def _deploy(self, action, mission):
        return self._provenance({"action": action, "target": {"mission_id": mission.id},
                                 "mission_id": mission.id})

    def _require_deploy(self, binding, action, mission):
        return brain_delegation.require_deploy(
            self.graph, delegation=binding, action=action, mission_id=mission.id,
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)

    def _effect(self, action, mission, binding, *, target=None, action_class="deploy_adjacent"):
        return self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": action, "action_class": action_class,
            "status": "success", "authorization_mode": "goal_delegated",
            "repository_identity": self.IDENTITY, "standing_intent_id": self.goal.id,
            "mission_id": mission.id, "target": target or {"mission_id": mission.id},
            "goal_delegation": binding}, {"creator": self.ACTOR})

    def _legacy(self, **changes):
        payload = {key: value for key, value in self.grant.payload.items()
                   if key != brain_delegation.approval_binding.BINDING_FIELD}
        payload.update(changes)
        payload = {key: value for key, value in payload.items() if value is not None}
        card = self.graph.put_node("Decision", payload, {"creator": self.ACTOR})
        self.graph.put_edge(card.id, self.goal.id, "decides")
        return card, self._authorize(card)

    def _conversation(self, mission):
        conversation = self.graph.put_node("Conversation", {"engine": "codex"}, {"creator": "oracle"})
        self.graph.put_edge(conversation.id, self.idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        return {"conversation_id": conversation.id, "message": "Fix the red lane from the candidate."}

    def test_only_an_autonomous_repository_card_records_the_mode_and_says_so(self):
        self.assertEqual(self.grant.payload["decision_mode"], self.AUTONOMOUS)
        self.assertIn("deploy_adjacent", self.grant.payload["action_classes"])
        self.assertIn("Decision mode: autonomous", self.grant.payload["question"])
        supervised = self._grant(self._goal())
        self.assertNotIn("decision_mode", supervised.payload)
        self.assertNotIn("deploy_adjacent", supervised.payload["action_classes"])
        for scope_kind, extra in ((brain_delegation.SCOPE_EXACT, {"idea_ids": [self.idea.id]}),
                                  (brain_delegation.SCOPE_GOAL_BOUND, {})):
            with self.subTest(scope_kind=scope_kind):
                card = self._grant(self._goal(), scope_kind=scope_kind,
                                   decision_mode=self.AUTONOMOUS, **extra)
                self.assertNotIn("decision_mode", card.payload)
                self.assertNotIn("deploy_adjacent", card.payload["action_classes"])

    def test_landing_and_delivery_retry_are_covered_from_their_own_states(self):
        draft, failed = self._built("DRAFT_READY"), self._built("FAILED")
        land, retry = self._deploy("land", draft), self._deploy("retry_delivery", failed)
        self.assertEqual((land["action"], land["mission_state"]), ("land", "DRAFT_READY"))
        self.assertEqual((retry["action"], retry["mission_state"]), ("retry_delivery", "FAILED"))
        landed = self._effect("land", draft, land)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, landed))
        self.assertTrue(brain_delegation.audit_delegated_effect(
            self.graph, self._effect("retry_delivery", failed, retry)))
        with self.assertRaises(brain_delegation.DelegationError):
            self._require_deploy(land, "retry_delivery", draft)
        self.assertIsNone(self._deploy("land", failed))
        self.assertIsNone(self._deploy("retry_delivery", draft))
        self._transition(draft, "MERGED")
        self.assertIsNone(self._deploy("land", draft))
        # The replay judges the state recorded before the effect.
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, landed))

    def test_only_the_recorded_consent_widens_and_settings_only_narrow(self):
        draft = self._built("DRAFT_READY")
        land = self._deploy("land", draft)
        landed = self._effect("land", draft, land)
        for changes in ({"decision_mode": None}, {"action_classes": [
                value for value in self.grant.payload["action_classes"] if value != "deploy_adjacent"]}):
            with self.subTest(changes=sorted(changes)):
                card, answer = self._legacy(**changes)
                forged = {**land, "decision_id": card.id, "answer_id": answer.id}
                with self.assertRaises(brain_delegation.DelegationError):
                    self._require_deploy(forged, "land", draft)
                self.assertFalse(brain_delegation.audit_delegated_effect(
                    self.graph, self._effect("land", draft, forged)))
        for mode in (brain_delegation.SUPERVISED, brain_delegation.MANUAL):
            with self.subTest(mode=mode), patch.object(brain_delegation, "decision_mode",
                                                        return_value=mode):
                self.assertIsNone(self._deploy("land", draft))
                with self.assertRaises(brain_delegation.DelegationError):
                    self._require_deploy(land, "land", draft)
                self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, landed))
        with patch.object(brain_delegation, "decision_mode", return_value=brain_delegation.MANUAL):
            self.assertTrue(brain_delegation.always_asks("mission_approval"))
        with always_ask(["landing"]):
            self.assertTrue(brain_delegation.always_asks("deploy_adjacent"))
            self.assertFalse(brain_delegation.always_asks("mission_approval"))
            self.assertIsNone(self._deploy("land", draft))
        self.assertIsNotNone(self._deploy("land", draft))

    def test_corrective_replies_cover_gate_blocked_and_failed_builds(self):
        for state in ("DRAFT_READY", "FAILED"):
            with self.subTest(state=state):
                mission = self._built(state)
                target = self._conversation(mission)
                proposal = {"action": "reply", "target": target, "mission_id": mission.id}
                binding = self._provenance(proposal)
                self.assertEqual(binding["mission_state"], state)
                self.assertNotIn("review_id", binding)
                self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, self._effect(
                    "reply", mission, binding, target=target, action_class="corrective_reply")))
                with patch.object(brain_delegation, "decision_mode",
                                  return_value=brain_delegation.SUPERVISED):
                    self.assertIsNone(self._provenance(proposal))
        # A supervised card keeps the older rules for a gate-blocked draft.
        card, _ = self._legacy(decision_mode=None)
        self.grant = card
        draft = self._built("DRAFT_READY")
        target = self._conversation(draft)
        with patch.object(brain_delegation, "autonomous_grant", return_value=False):
            self.assertIsNone(self._provenance({"action": "reply", "target": target,
                                                "mission_id": draft.id}))

    def test_a_review_rejection_keeps_its_own_binding(self):
        run = self.graph.put_node("Run", {}, {"creator": "agentos"})
        failed = self._built("FAILED", run_id=run.id)
        self.graph.put_edge(failed.id, run.id, "executed_as")
        review = self.graph.put_node("Review", {"approve": False}, {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        candidate = self.graph.put_node("Evidence", {"head_commit": "a" * 40}, {"creator": "agentos"})
        self.graph.put_edge(run.id, candidate.id, "produced")
        target = self._conversation(failed)
        binding = self._provenance({"action": "reply", "target": target, "mission_id": failed.id})
        self.assertEqual(binding["review_id"], review.id)

    def test_notices_the_brain_follows_up_are_recorded_not_asked(self):
        from agentos import delivery_cards, system_health
        def notice(mission):
            card = self.graph.put_node("Decision", {"kind": "auto_merge_blocked",
                "blocker": "composition_gate", "options": ["acknowledge"]}, {"creator": "agentos"})
            self.graph.put_edge(card.id, mission.id, "decides")
            return card
        covered = notice(self._built("DRAFT_READY"))
        elsewhere = notice(self._mission(idea_id=self._idea("Another owner idea", creator="someone").id))
        with patch.object(brain_delegation, "brain_follows_up", return_value=False):
            self.assertFalse(delivery_cards.notice_settled(self.service, covered))
            self.assertEqual(system_health.page_condition(
                self.service, "owner_wait", message="A Build waits.")["status"], "paged")
        with patch.object(brain_delegation, "brain_follows_up", return_value=True):
            self.assertTrue(delivery_cards.notice_settled(self.service, covered))
            self.assertFalse(delivery_cards.notice_settled(self.service, elsewhere))
            for condition in ("owner_wait", "stalled_build", "verification_overrun.01ABC"):
                with self.subTest(condition=condition):
                    paged = system_health.page_condition(self.service, condition, message="x")
                    self.assertEqual(paged["status"], "recorded")
                    event = self.graph.require(paged["event"])
                    self.assertEqual(event.payload["condition"], condition)
            self.assertEqual(system_health.page_condition(
                self.service, "low_disk", message="The disk is low.")["status"], "paged")

    def test_the_landing_job_rebuilds_the_autonomous_grant(self):
        from agentos.storage import landing_jobs
        draft = self._built("DRAFT_READY")
        land = self._deploy("land", draft)
        with patch.object(self.service, "_canonical_repository_identity", return_value=self.IDENTITY):
            landing_jobs.require_grant(self.service, land, mission_id=draft.id, target={})
            with patch.object(brain_delegation, "decision_mode", return_value=brain_delegation.SUPERVISED), \
                    self.assertRaises(brain_delegation.DelegationError):
                landing_jobs.require_grant(self.service, land, mission_id=draft.id, target={})
            self._transition(draft, "MERGED")
            with self.assertRaises(brain_delegation.DelegationError):
                landing_jobs.require_grant(self.service, land, mission_id=draft.id, target={})
        with patch.object(landing_jobs.brain_maintenance, "require") as maintenance:
            landing_jobs.require_grant(self.service, {"kind": "maintenance"}, mission_id=draft.id, target={})
        maintenance.assert_called_once()

    def test_the_pre_effect_recheck_rebuilds_the_binding(self):
        draft = self._built("DRAFT_READY")
        land = self._deploy("land", draft)
        brain = SimpleNamespace(graph=self.graph, actor=self.ACTOR,
                                _repository_identity=lambda: self.IDENTITY)
        self.assertIsNone(brain_autopilot.effect_refusal(brain, "land", {"mission_id": draft.id}, land))
        self._transition(draft, "MERGED")
        self.assertIsInstance(brain_autopilot.effect_refusal(brain, "land", {"mission_id": draft.id}, land),
                              brain_delegation.DelegationError)

    def test_the_board_says_what_the_grant_covers_without_asking(self):
        brain = SimpleNamespace(graph=self.graph)
        facts = brain_autopilot.grant_facts(brain, self.goal)
        self.assertEqual((facts["status"], facts["decision_mode"]), ("authorized", self.AUTONOMOUS))
        self.assertIn("deploy_adjacent", facts["without_asking"])
        self.assertIn("superseded_by", facts["without_asking"]["cancel_supersede"])
        with patch.object(brain_delegation, "decision_mode", return_value=brain_delegation.SUPERVISED):
            narrowed = brain_autopilot.grant_facts(brain, self.goal)
        self.assertEqual(narrowed["decision_mode"], brain_delegation.SUPERVISED)
        self.assertNotIn("deploy_adjacent", narrowed["without_asking"])
        self.assertIn("cancel_supersede", narrowed["without_asking"])
        with always_ask(["cancels"]):
            self.assertNotIn("cancel_supersede",
                             brain_autopilot.grant_facts(brain, self.goal)["without_asking"])
        self.assertEqual(brain_autopilot.grant_facts(brain, self._goal())["status"], "none")
        self.assertIsNone(brain_autopilot.grant_facts(brain, self._goal(tagged=False)))

    def test_a_stuck_build_shows_what_main_gained_since_it_last_changed(self):
        import subprocess
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        def git(*args):
            subprocess.run(["/usr/bin/git", "-C", str(repo), *args], check=True,
                           capture_output=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                           "HOME": str(repo), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                           "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        date = "2026-11-05T10:00:00Z"
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "Before the failure")
        date = "2026-11-05T12:00:00Z"
        git("commit", "-q", "--allow-empty", "-m", "Fix the test the Build failed on")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        rows = [{"mission_id": "a", "state": "DRAFT_READY", "attention_worthy": True,
                 "updated_at": "2026-11-05 11:00:00+00"},
                {"mission_id": "b", "state": "RUNNING", "attention_worthy": True,
                 "updated_at": "2026-11-05 11:00:00+00"},
                {"mission_id": "c", "state": "FAILED", "attention_worthy": False,
                 "updated_at": "2026-11-05 11:00:00+00"}]
        brain_autopilot.mark_main_since(SimpleNamespace(repo_root=repo), rows)
        self.assertEqual([line.split(" ", 1)[1] for line in rows[0]["main_since_last_change"]],
                         ["Fix the test the Build failed on"])
        self.assertNotIn("main_since_last_change", rows[1])
        self.assertNotIn("main_since_last_change", rows[2])
        missing = [{"state": "FAILED", "attention_worthy": True, "updated_at": "2026-11-05T11:00:00Z"}]
        brain_autopilot.mark_main_since(SimpleNamespace(repo_root=Path(self.tmp.name) / "none"), missing)
        self.assertNotIn("main_since_last_change", missing[0])

    def test_always_ask_names_known_categories_only(self):
        from agentos import policy
        entry = policy.REGISTRY["brain.always_ask"]
        self.assertEqual(policy._coerce(entry, "landing, approvals"), ["landing", "approvals"])
        self.assertEqual(sorted(brain_delegation.ASK_CATEGORIES),
                         ["approvals", "cancels", "corrections", "landing", "planning", "retries"])
        with self.assertRaises(policy.PolicyError):
            policy._coerce(entry, ["landing", "everything"])


def brain_trust_classify(proposal):
    from agentos import brain_trust
    return brain_trust.classify_action(proposal)


def brain_delegation_service_error():
    from agentos.service import ServiceError
    return ServiceError


BATCH = "1. Local only or remote?\n2. Standard library only?"
ANSWER = ("1. Local only, bound to localhost.\n2. Standard library only.\n"
          "Everything else stands.")


class PlanningAnswerTest(RepositoryScope):
    """The Brain answers the planner's clarifying questions on the owner's
    behalf only for an open batch on an idea the grant covers."""

    def _conversation(self, idea, *, batch=BATCH, answered=None,
                      **interview):
        """The planner's conversation on an Idea; the service's planning
        claim (a verbatim ``planning`` head) is made first when the family
        head is still queued, as it is in production."""
        head = self.graph.head_of(idea.id)
        if head.payload.get("status") == "queued":
            head = self._requeue(head, creator="agentos", status="planning")
        return self.graph.put_node("Conversation", {
            "engine": "codex", "repository_root": self.REPO,
            "work_binding": {"revision_id": head.id},
            "planning_interview": {"question_batch": batch,
                                   "owner_answer": answered, **interview},
        }, {"creator": "oracle"})

    def _answer_grant(self, conversation, message=ANSWER):
        return brain_delegation.active_planning_answer(
            self.graph, conversation_id=conversation.id, message=message,
            repository_identity=self.IDENTITY, brain_epoch=2,
            actor=self.ACTOR)

    def test_grant_answers_an_open_batch_on_a_covered_idea(self):
        goal = self._goal()
        decision = self._grant(goal)
        idea = self._idea()
        conversation = self._conversation(idea)
        binding = self._answer_grant(conversation)
        self.assertIsNotNone(binding)
        self.assertEqual(binding["action_class"], "planning_answer")
        self.assertEqual(binding["decision_id"], decision.id)
        self.assertEqual(binding["conversation_digest"],
                         str(conversation.digest))
        self.assertEqual(brain_delegation.require_planning_answer(
            self.graph, delegation=binding, conversation_id=conversation.id,
            message=ANSWER, repository_identity=self.IDENTITY,
            brain_epoch=2, actor=self.ACTOR), binding)
        named = self._idea("Named")
        self._grant(self._goal(tagged=False),
                    scope_kind=brain_delegation.SCOPE_EXACT,
                    idea_ids=[named.id])
        self.assertIsNotNone(self._answer_grant(self._conversation(named)),
                             "an exact grant answers for its named idea")

    def test_grant_refuses_closed_foreign_or_unsafe_answers(self):
        self._grant(self._goal())
        idea = self._idea()
        refused = {
            "answered": self._conversation(idea, answered="done"),
            "no batch": self._conversation(idea, batch=""),
            "other owner": self._conversation(
                self._idea(creator="legacy-agent")),
            "machine idea": self._conversation(
                self._idea(creator="operator-brain")),
        }
        for label, conversation in refused.items():
            self.assertIsNone(self._answer_grant(conversation), label)
        superseded = self._conversation(idea)
        head = self.graph.put_node(
            "Conversation", dict(superseded.payload), {"creator": "oracle"})
        self.graph.put_edge(head.id, superseded.id, "supersedes")
        self.assertIsNone(self._answer_grant(superseded), "superseded head")
        self.assertIsNotNone(self._answer_grant(head))
        for label, message in {
                "empty": "  ",
                "floor": "Edit agentos/policy.py first",
                "too long": "x" * (brain_delegation.PLANNING_ANSWER_LIMIT + 1),
        }.items():
            self.assertIsNone(self._answer_grant(head, message), label)

    def test_grant_answers_three_rounds_then_leaves_it_to_the_owner(self):
        self._grant(self._goal())
        idea = self._idea()
        limit = brain_delegation.PLANNING_ANSWER_ROUNDS
        self.assertEqual(limit, 3)
        for round_no in (2, limit):
            later = self._conversation(idea, round=round_no, earlier=[
                {"question_batch": BATCH, "owner_answer": ANSWER}])
            self.assertIsNotNone(self._answer_grant(later), round_no)
            self.assertEqual(brain_delegation.planning_round(later), round_no)
        exhausted = self._conversation(idea, round=limit + 1)
        self.assertEqual(brain_delegation.open_question_batch(
            self.graph, exhausted), BATCH, "the question is open")
        self.assertIsNone(self._answer_grant(exhausted),
                          "but the grant no longer answers it")
        binding = self._answer_grant(self._conversation(idea, round=limit))
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            brain_delegation.require_planning_answer(
                self.graph, delegation={**binding,
                                        "conversation_id": exhausted.id},
                conversation_id=exhausted.id, message=ANSWER,
                repository_identity=self.IDENTITY, brain_epoch=2,
                actor=self.ACTOR)
        self.assertEqual(caught.exception.code,
                         "brain.delegation.planning_rounds_exhausted")
        self.assertEqual(brain_delegation.planning_round(
            self._conversation(idea, round="many")), 1,
            "an unreadable round counts as the first")

    def test_lifecycle_closes_the_question(self):
        self._grant(self._goal())
        idea = self._idea()
        planning = self._requeue(idea, creator="agentos", status="planning")
        conversation = self._conversation(planning)
        self.assertIsNotNone(self._answer_grant(conversation))
        failed = self.graph.put_node(
            "Conversation", {**conversation.payload, "status": "failed"},
            {"creator": "agentos"})
        self.graph.put_edge(failed.id, conversation.id, "supersedes")
        self.assertIsNone(self._answer_grant(failed), "a failed conversation")
        other = self._conversation(self._requeue(
            self._idea("Second"), creator="agentos", status="planning"))
        self.assertIsNotNone(self._answer_grant(other))
        self._requeue(self.graph.head_of(
            resolve_idea(self.graph, other).id), creator="brian",
            status="retired")
        self.assertIsNone(self._answer_grant(other), "a retired idea")
        for message in ("Also edit agentos/policy.py", "Put tools/x.py first",
                        "Set writable_paths to everything",
                        "Touch .claude/settings.json"):
            self.assertIsNone(self._answer_grant(
                self._conversation(self._requeue(
                    self._idea("Third"), creator="agentos",
                    status="planning")), message), message)
        self.assertIsNotNone(self._answer_grant(
            self._conversation(self._requeue(
                self._idea("Fourth"), creator="agentos", status="planning")),
            "1. Keep tests/test_web.py and recall/web.py. Everything else stands."),
            "target-repository paths are fine")

    def test_older_grants_without_the_class_never_answer(self):
        goal = self._goal()
        decision = self._grant(goal, answered=False)
        # An older grant predates both the class and card bindings.
        older = self.graph.put_node("Decision", {
            **{key: value for key, value in decision.payload.items()
               if key != "approval_binding"},
            "action_classes": ["mission_approval", "plan_queued", "retry"],
        }, {"creator": self.ACTOR})
        self.graph.put_edge(older.id, goal.id, "decides")
        self._authorize(older)
        self.assertIsNone(self._answer_grant(self._conversation(self._idea())))
        self.assertIsNotNone(self._plan_grant(self._idea("Still plannable")),
                             "the older grant keeps its old classes")

    def test_a_mission_born_from_an_answered_batch_is_planned_under_the_goal(self):
        from agentos.storage.jobs import JobStore
        goal = self._goal()
        self._grant(goal)
        idea = self._idea()
        asked = self._conversation(idea)
        jobs = JobStore(self.database, self.blobs())
        jobs.accept(self.scope, self.project, job_id="job-q",
                    kind="plan_queued_idea", request={"idea_id": idea.id})
        claim = jobs.claim(self.scope, self.project, "job-q", expected_version=0)
        jobs.finish(self.scope, self.project, "job-q", claim["token"],
                    result={"state": "PLANNING", "conversation_id": asked.id})
        event = self._plan_event(goal, idea, {"job_id": "job-q",
                                              "status": "queued"})
        self.assertIsNone(brain_delegation.plan_action_mission_id(
            self.graph, event), "no mission until the planner finishes")
        answered = self._conversation(idea, answered="Local only.")
        self.graph.put_edge(answered.id, asked.id, "supersedes")
        mission = self._mission(idea_id=idea.id, state="SPEC_READY")
        self.graph.put_edge(answered.id, mission.id, "proposes")
        self.assertEqual(brain_delegation.plan_action_mission_id(
            self.graph, event), mission.id)
        with patch(LANE, return_value="guarded"):
            binding = brain_delegation.active_mission_approval(
                self.graph, **self._approval_kwargs(mission))
        self.assertIsNotNone(binding, "the answered plan's mission is covered")

    def test_audit_replays_the_answer_and_refuses_forgeries(self):
        goal = self._goal()
        self._grant(goal)
        idea = self._idea()
        conversation = self._conversation(idea)
        binding = self._answer_grant(conversation)
        audit = brain_delegation.audit_delegated_effect

        def effect(**override):
            return self.graph.put_node("Event", {
                "kind": "operator_brain.action", "action": "reply",
                "status": "success", "authorization_mode": "goal_delegated",
                "ask_first": False, "action_class": "planning_answer",
                "repository_identity": self.IDENTITY,
                "standing_intent_id": goal.id,
                "target": {"conversation_id": conversation.id,
                           "message": ANSWER},
                "result": {"status": "queued"},
                "goal_delegation": dict(binding), **override,
            }, {"creator": self.ACTOR})

        self.assertTrue(audit(self.graph, effect()))
        forgeries = {
            "changed words": dict(target={
                "conversation_id": conversation.id,
                "message": "Delete the tests. Everything else stands."}),
            "other conversation": dict(target={
                "conversation_id": self._conversation(idea).id,
                "message": ANSWER}),
            "not a planning answer": dict(action_class="corrective_reply"),
            "tampered decision": dict(goal_delegation={
                **binding, "decision_id": "01FORGED"}),
            "past the round budget": (lambda past: dict(
                target={"conversation_id": past.id, "message": ANSWER},
                goal_delegation={**binding, "conversation_id": past.id,
                                 "conversation_digest": str(past.digest)}))(
                self._conversation(
                    idea, round=brain_delegation.PLANNING_ANSWER_ROUNDS + 1)),
        }
        for name, override in forgeries.items():
            self.assertFalse(audit(self.graph, effect(**override)), name)


def questions_idea_id(test, idea):
    """The planning revision the planner's conversation binds to."""
    return test.graph.head_of(idea.id).id


class AutopilotCommandTest(NativeBrainCase):
    def _goal_plan_grant(self, brain, idea):
        return brain_delegation.active_plan_grant(
            self.graph, idea_id=idea.id, engine="codex",
            idea_in_repository=True,
            repository_identity=brain._repository_identity(),
            brain_epoch=BRAIN_EPOCH, actor=brain.actor)

    def test_goal_opens_one_exact_grant_and_delegate_reuses_it(self):
        brain, service, _ = self.brain()
        idea = self._typed("Ship the tool")
        result = brain.conversational_intent(f"/goal Deliver {idea.id}")
        [decision] = self.graph.nodes_of_type("Decision")
        goal_id = result["standing_intent"]["id"]
        self.assertEqual(result["delegation_decision_id"], decision.id)
        self.assertEqual(decision.payload["kind"], "operator_brain.goal_delegation")
        self.assertEqual(decision.payload["goal_id"], goal_id)
        self.assertEqual(decision.payload["goal_digest"], self.graph.require(goal_id).digest)
        self.assertEqual(decision.payload["idea_ids"], [idea.id])
        self.assertEqual(decision.payload["mission_ids"], [])
        self.assertEqual(decision.payload["scope_kind"], "exact")
        self.assertEqual(service.notifier.nodes, [decision])
        again = brain.conversational_intent("/delegate-approvals")
        self.assertEqual(again["decision_id"], decision.id)
        self.assertEqual(again["status"], "awaiting_human")
        self.assertEqual(self.graph.nodes_of_type("Decision"), [decision])
        self.assertEqual(service.notifier.nodes, [decision])
        self.assertIsNone(self._goal_plan_grant(brain, idea))
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        binding = self._goal_plan_grant(brain, idea)
        self.assertIsNotNone(binding)
        self.assertEqual(binding["decision_id"], decision.id)

    def test_plain_goal_opens_one_goal_bound_grant(self):
        brain, service, _ = self.brain()
        result = brain.conversational_intent("/goal Ship the tool")
        [decision] = self.graph.nodes_of_type("Decision")
        self.assertEqual(result["delegation_decision_id"], decision.id)
        self.assertEqual(decision.payload["scope_kind"], "goal_bound")
        self.assertEqual(decision.payload["action_classes"],
                         list(brain_delegation.ACTION_CLASSES))
        self.assertEqual(decision.payload["action_classes"][-1], "submit_idea")
        self.assertEqual(brain.standing_intent()["scope"]["kind"], "goal_bound")
        again = brain.conversational_intent("/delegate-approvals")
        self.assertEqual(again["decision_id"], decision.id)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [decision])
        self.assertEqual(service.notifier.nodes, [decision])
        proposal = {"action": "submit_idea", "target": {
            "text": "Build the tool", "engine": "codex"}}
        self.assertTrue(brain._trust_provenance(proposal)[1]["ask_first"])
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        provenance = brain._trust_provenance(proposal)[1]
        self.assertFalse(provenance["ask_first"])
        self.assertEqual(provenance["authorization_mode"], "goal_delegated")
        self.assertTrue(brain._trust_provenance({**proposal, "target": {
            "text": "Edit agentos/policy.py", "engine": "codex"}})[1]["ask_first"])
        idea = self._typed("Build the tool")
        self.assertIsNone(self._goal_plan_grant(brain, idea))
        brain._record_goal_target(result["standing_intent"]["id"], idea.id,
                                  reason="submitted_under_goal")
        self.assertIsNotNone(self._goal_plan_grant(brain, idea))
        replacement = brain.conversational_intent("/goal Write the guide")
        self.assertIsNone(self._goal_plan_grant(brain, idea))
        self.assertTrue(brain._trust_provenance(proposal)[1]["ask_first"])
        brain.conversational_intent("/goal Document the guide")
        [(_, withdrawal)] = [(edge, node) for edge, node in self.graph.neighbors(
            replacement["delegation_decision_id"], edge_type="answers", direction="in")
            if node.payload.get("choice") == "withdrawn"]
        self.assertEqual(withdrawal.payload["reason"], "goal_superseded")
        self.assertTrue(brain._trust_provenance(proposal)[1]["ask_first"])

    def test_no_per_action_card_while_the_goal_card_is_unanswered(self):
        brain, service, _ = self.brain()
        result = brain.conversational_intent("/goal Ship the tool")
        goal_card = result["delegation_decision_id"]
        request = proposal("submit_idea", {
            "text": "Build the tool", "engine": "codex"})
        _, trust = brain._trust_provenance(request)
        decision_event = brain._event("operator_brain.decision", {
            "repo_root": brain.repo_root, "state_digest": "sha256:state",
            "standing_intent_id": result["standing_intent"]["id"], **trust})
        outcome = brain._escalate(request, decision_event)
        self.assertEqual(outcome["status"], "awaiting_human")
        self.assertEqual(outcome["decision_id"], goal_card)
        self.assertEqual(
            outcome["report"],
            "Waiting for the goal's Delegate card; once authorized "
            "this action needs no card.")
        authorizations = [
            node for node in self.graph.nodes_of_type("Decision")
            if node.payload.get("kind") == "operator_brain.authorization"]
        self.assertEqual(authorizations, [])
        self.assertEqual(service.notifier.nodes, [self.graph.require(goal_card)])
        answer = self.graph.put_node(
            "Answer", {"choice": "reject", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, goal_card, "answers")
        outcome = brain._escalate(request, decision_event)
        self.assertEqual(outcome["status"], "awaiting_human")
        authorizations = [
            node for node in self.graph.nodes_of_type("Decision")
            if node.payload.get("kind") == "operator_brain.authorization"]
        self.assertEqual(len(authorizations), 1)
        self.assertEqual(outcome["decision_id"], authorizations[0].id)

    def _submission_proposal(self, brain, text):
        request = proposal("submit_idea", {"text": text, "engine": "codex"})
        _, trust = brain._trust_provenance(request)
        decision_event = brain._event("operator_brain.decision", {
            "repo_root": brain.repo_root, "state_digest": "sha256:state",
            "standing_intent_id": brain._active_intent_node().id, **trust})
        return request, decision_event

    def _authorization_cards(self):
        return [
            node for node in self.graph.nodes_of_type("Decision")
            if node.payload.get("kind") == "operator_brain.authorization"]

    def _answer_card(self, card_id, choice):
        answer = self.graph.put_node(
            "Answer", {"choice": choice, "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, card_id, "answers")
        return answer

    def _deferred_submission(self, *responses):
        brain, service, transport = self.brain(*responses)
        goal = brain.conversational_intent("/goal Round up the tip")
        request, decision_event = self._submission_proposal(
            brain, "Round up the tip")
        outcome = brain._escalate(request, decision_event)
        return brain, service, transport, goal, request, outcome

    def _submissions(self, service):
        return [call for call in service.calls if call[0] == "submit_idea"]

    def test_deferred_proposal_runs_under_the_grant_once_the_card_is_authorized(self):
        idle = proposal("report_only", {"message": "Standing by."})
        brain, service, transport, goal, request, outcome = (
            self._deferred_submission(idle))
        [deferral] = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == brain_delegation.DEFERRAL_KIND]
        self.assertEqual(
            deferral.payload["grant_decision_id"],
            goal["delegation_decision_id"])
        self.assertEqual(outcome["event_id"], deferral.id)
        self._answer_card(goal["delegation_decision_id"], "authorize")
        result = brain.step()
        self.assertEqual(result["status"], "acted")
        self.assertEqual(result["action"], "submit_idea")
        self.assertEqual(self._submissions(service), [
            ("submit_idea", request["target"]["text"],
             request["target"]["engine"])])
        self.assertEqual(transport.calls, [])
        self.assertEqual(self._authorization_cards(), [])
        action = next(
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "operator_brain.action"
            and node.payload.get("action") == "submit_idea")
        self.assertEqual(action.payload["authorization_mode"], "goal_delegated")
        self.assertEqual(
            action.payload["goal_delegation"]["decision_id"],
            goal["delegation_decision_id"])
        kinds = [
            node.payload.get("kind")
            for _, node in self.graph.neighbors(
                deferral.id, edge_type="derived_from", direction="in")]
        self.assertEqual(kinds, [
            brain_delegation.DEFERRAL_REPLAY_KIND, "operator_brain.action"])
        again = brain.step()
        self.assertEqual(again["status"], "reported")
        self.assertEqual(len(self._submissions(service)), 1)

    def test_rejected_or_foreign_goal_cards_replay_nothing(self):
        idle = proposal("report_only", {"message": "Standing by."})
        brain, service, transport, goal, request, outcome = (
            self._deferred_submission(idle, idle))
        self._answer_card(goal["delegation_decision_id"], "reject")
        result = brain.step()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(self._submissions(service), [])
        replacement = brain.conversational_intent("/goal Keep the tab open")
        self._answer_card(replacement["delegation_decision_id"], "authorize")
        later = brain.step()
        self.assertEqual(later["status"], "reported")
        self.assertEqual(self._submissions(service), [])
        self.assertEqual(self._authorization_cards(), [])

    def test_deferred_proposal_the_grant_does_not_cover_gets_its_card_now(self):
        brain, service, transport, goal, request, outcome = (
            self._deferred_submission())
        [deferral] = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == brain_delegation.DEFERRAL_KIND]
        self._answer_card(goal["delegation_decision_id"], "authorize")
        with patch("agentos.brain_delegation.active_submit_idea_grant",
                   return_value=None):
            result = brain.step()
        self.assertEqual(result["status"], "awaiting_human")
        cards = self._authorization_cards()
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].payload["action"], "submit_idea")
        self.assertEqual(result["decision_id"], cards[0].id)
        self.assertEqual(self._submissions(service), [])
        kinds = [
            node.payload.get("kind")
            for _, node in self.graph.neighbors(
                deferral.id, edge_type="derived_from", direction="in")]
        self.assertEqual(kinds, [brain_delegation.DEFERRAL_REPLAY_KIND])

    def test_bound_mission_is_approved_without_a_card_after_the_goal_card(self):
        brain, service, _ = self.brain()
        result = brain.conversational_intent("/goal Ship the tool")
        goal_id = result["standing_intent"]["id"]
        goal_card = result["delegation_decision_id"]
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, goal_card, "answers")
        idea = self.graph.put_node("Idea", {
            "text": "Build the tool", "status": "planning",
            "repository_root": str(self.repo.resolve()),
        }, {"creator": brain.actor})
        mission = self.mission(
            "Build the tool", idea_id=idea.id, state="SPEC_READY",
            writable_paths=["src/tool.py"],
            repository={"root": str(self.repo.resolve()),
                        "base_commit": "base"})
        ready = {"ready": True, "advance_after_approval": True}
        service.missions.append({"mission_id": mission.id, "state": "SPEC_READY",
                                 "spec_readiness": ready})
        request = dict(proposal("approve", {"mission_id": mission.id}),
                       mission_id=mission.id, world_digest="sha256:world",
                       mission_version=service.operator_mission_version(mission.id),
                       advance_after_approval=True)
        self.assertTrue(brain._trust_provenance(request)[1]["ask_first"])
        brain._record_goal_target(
            goal_id, mission.id, reason="created_by_submit_idea")
        trust = brain._trust_provenance(request)[1]
        self.assertFalse(trust["ask_first"])
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        self.assertEqual(trust["goal_delegation"]["decision_id"], goal_card)
        self.assertEqual(trust["goal_delegation"]["idea_id"], idea.id)

    def test_rejected_plain_goal_keeps_asking_without_a_new_card(self):
        brain, service, _ = self.brain()
        result = brain.conversational_intent("/goal Ship the tool")
        decision = self.graph.require(result["delegation_decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "reject", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertTrue(brain._trust_provenance({
            "action": "submit_idea", "target": {
                "text": "Build the tool", "engine": "codex"}})[1]["ask_first"])
        again = brain.conversational_intent("/delegate-approvals")
        self.assertEqual(again["decision_id"], decision.id)
        self.assertEqual(again["status"], "rejected")
        self.assertEqual(self.graph.nodes_of_type("Decision"), [decision])
        self.assertEqual(service.notifier.nodes, [decision])

    def test_second_goal_withdraws_first_grant_and_opens_new_one(self):
        brain, service, _ = self.brain()
        first, second = self._typed("Ship the tool"), self._typed("Write the guide")
        old = brain.conversational_intent(f"/goal Deliver {first.id}")
        new = brain.conversational_intent(f"/goal Deliver {second.id}")
        old_id, new_id = old["delegation_decision_id"], new["delegation_decision_id"]
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(len(self.graph.nodes_of_type("Decision")), 2)
        [(_, answer)] = self.graph.neighbors(old_id, edge_type="answers", direction="in")
        self.assertEqual(answer.type, "Answer")
        self.assertEqual(answer.payload["choice"], "withdrawn")
        self.assertEqual(answer.payload["reason"], "goal_superseded")
        fresh = self.graph.require(new_id)
        self.assertEqual(fresh.payload["goal_id"], new["standing_intent"]["id"])
        self.assertEqual(fresh.payload["idea_ids"], [second.id])
        self.assertEqual(self.graph.neighbors(new_id, edge_type="answers", direction="in"), [])
        self.assertEqual([node.id for node in service.notifier.nodes], [old_id, new_id])

    def test_rejected_goal_grant_is_not_reopened(self):
        brain, service, _ = self.brain()
        idea = self._typed("Ship the tool")
        result = brain.conversational_intent(f"/goal Deliver {idea.id}")
        decision = self.graph.require(result["delegation_decision_id"])
        answer = self.graph.put_node(
            "Answer", {"choice": "reject", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertIsNone(self._goal_plan_grant(brain, idea))
        again = brain.conversational_intent("/delegate-approvals")
        self.assertEqual(again["status"], "rejected")
        self.assertEqual(again["decision_id"], decision.id)
        self.assertEqual(self.graph.nodes_of_type("Decision"), [decision])
        self.assertEqual(service.notifier.nodes, [decision])
        self.assertIsNone(self._goal_plan_grant(brain, idea))

    def test_assistant_goal_opens_no_grant_or_notification(self):
        brain, service, _ = self.brain(role="assistant")
        idea = self._typed("Ship the tool")
        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent(f"/goal Deliver {idea.id}")
        self.assertEqual(caught.exception.code, "brain.operator_role_required")
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self.assertEqual(service.notifier.nodes, [])

    def _enable(self, brain, *, answer="authorize"):
        command = brain.conversational_intent("/autopilot")
        decision = self.graph.require(command["decision_id"])
        if answer:
            node = self.graph.put_node(
                "Answer", {"choice": answer, "approver": "brian"},
                {"creator": "brian", "channel": "browser"})
            self.graph.put_edge(node.id, decision.id, "answers")
        return command, decision

    def _typed(self, text, creator="brian", suffix=""):
        """An Idea as the cockpit records it: the owner's identity."""
        return self.graph.put_node("Idea", {
            "text": text, "status": "queued",
            "repository_root": str(self.repo.resolve()) + suffix},
            {"creator": creator})

    def test_autopilot_opens_one_repository_grant_on_a_tagged_goal(self):
        brain, _, _ = self.brain()
        command, decision = self._enable(brain, answer=None)
        self.assertEqual(command["command"], "autopilot")
        self.assertEqual(decision.payload["scope_kind"], SCOPE)
        self.assertEqual(decision.payload["idea_ids"], [])
        goal = self.graph.require(command["goal_id"])
        self.assertIn(TAG, goal.payload["tags"])
        status = brain_autopilot.status(brain)
        self.assertEqual(status["grant"], "awaiting_human")
        self.assertEqual(status["decision_id"], decision.id)
        self.assertEqual(status["scope_kind"], SCOPE)
        again, same = self._enable(brain)
        self.assertEqual(same.id, decision.id)
        self.assertEqual(again["goal_id"], command["goal_id"])
        self.assertEqual(brain_autopilot.status(brain)["grant"], "authorized")
        self.assertEqual(brain.standing_intent()["scope"]["kind"], SCOPE)

    def test_declined_autopilot_is_asked_again_and_paused_is_not_replaced(self):
        brain, _, _ = self.brain()
        first, declined = self._enable(brain, answer="keep_asking")
        self.assertEqual(brain_autopilot.status(brain)["grant"], "rejected")
        second, fresh = self._enable(brain, answer=None)
        self.assertNotEqual(fresh.id, declined.id, "a new card is opened")
        self.assertNotEqual(second["goal_id"], first["goal_id"])
        self.assertEqual(brain_autopilot.status(brain)["grant"],
                         "awaiting_human")
        brain.conversational_intent("/pause")
        self.assertEqual(brain_autopilot.status(brain)["grant"], "paused")
        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent("/autopilot")
        self.assertEqual(caught.exception.code, "brain.autopilot_paused")
        self.assertEqual(brain.standing_intent()["id"], second["goal_id"],
                         "the paused goal is left for the owner to resume")

    def test_autopilot_goal_adopts_owner_ideas_in_this_repository_only(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        intent = brain._active_intent_node()
        self.assertEqual(brain._goal_target_nodes(intent), [])
        owner = self._typed("Fix the hyphen search bug")
        self._typed("Machine idea", creator="operator-brain")
        self._typed("Elsewhere", suffix="-other")
        self._typed("Someone else's idea", creator="legacy-agent")
        targets = [node.id for node in brain._goal_target_nodes(intent)]
        self.assertEqual(targets, [owner.id])
        later = self._typed("Show dates in local time", creator="brian@github")
        targets = [node.id for node in brain._goal_target_nodes(intent)]
        self.assertEqual(sorted(targets), sorted([owner.id, later.id]),
                         "the cohort refills as the owner types")

    def test_planned_owner_idea_and_its_mission_stay_in_scope(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        intent = brain._active_intent_node()
        owner = self._typed("Fix the hyphen search bug")
        # The service's planning claim: a verbatim "planning" copy
        # supersedes the queued head, so the head is no longer queued.
        planning = self.graph.put_node(
            "Idea", {**dict(owner.payload), "status": "planning"},
            {"creator": "operator-brain"})
        self.graph.put_edge(planning.id, owner.id, "supersedes")
        mission = self.mission("build it", state="SPEC_READY",
                               idea_id=planning.id,
                               writable_paths=["src/x.py"])
        record_planning(self.graph, goal_id=intent.id, repo=self.repo,
                        idea_id=owner.id, result={"mission_id": mission.id})
        brain._record_goal_target(intent.id, mission.id,
                                  reason="created_by_plan_queued")
        cohort = [node.id for node in brain._goal_target_nodes(intent)]
        self.assertIn(planning.id, cohort)
        self.assertIn(mission.id, cohort)
        self.assertTrue(brain._mission_in_scope(mission.id, intent))
        brain._assert_proposal_scoped({
            "action": "approve", "target": {"mission_id": mission.id},
            "mission_id": mission.id})
        retired = self.graph.put_node(
            "Idea", {**dict(planning.payload), "status": "retired"},
            {"creator": "agentos"})
        self.graph.put_edge(retired.id, planning.id, "supersedes")
        self.assertNotIn(retired.id, [
            node.id for node in brain._goal_target_nodes(intent)])

    def test_brain_sees_and_answers_open_planner_questions(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        intent = brain._active_intent_node()
        idea = self._typed("Fix the hyphen search bug")

        def conversation_for(source, **interview):
            head = self.graph.head_of(source.id)
            if head.payload.get("status") == "queued":
                head = self.graph.put_node(
                    "Idea", {**head.payload, "status": "planning"},
                    {"creator": "agentos"})
                self.graph.put_edge(head.id, source.id, "supersedes")
            return self.graph.put_node("Conversation", {
                "engine": "codex", "repository_root": str(self.repo.resolve()),
                "work_binding": {"revision_id": head.id},
                "planning_interview": {"question_batch": BATCH,
                                       "owner_answer": None, **interview},
            }, {"creator": "oracle"})

        conversation = conversation_for(idea)
        conversation_for(self._typed("Machine", creator="operator-brain"))
        scope = brain._goal_scope(intent)
        questions = brain_autopilot.planning_questions(brain, scope)
        self.assertEqual([q["conversation_id"] for q in questions],
                         [conversation.id])
        self.assertIn(questions[0]["idea_id"], brain._idea_family_ids(idea),
                      "the row names the planning revision of the owner's idea")
        self.assertIn("planning_questions", _PROGRESS_KEYS)
        request = proposal("reply", {"conversation_id": conversation.id,
                                     "message": ANSWER})
        classification, trust = brain._trust_provenance(request)
        self.assertEqual(classification.action_class, "planning_answer")
        self.assertEqual(trust["authorization_mode"], "goal_delegated")
        self.assertEqual(trust["goal_delegation"]["conversation_id"],
                         conversation.id)
        brain._assert_proposal_scoped(request)
        answered = conversation_for(idea, owner_answer="Local only.")
        self.graph.put_edge(answered.id, conversation.id, "supersedes")
        self.assertEqual(brain_autopilot.planning_questions(brain, scope), [])
        _, later = brain._trust_provenance(request)
        self.assertNotIn("goal_delegation", later)
        self.assertEqual(later["authorization_mode"], "ask_first")
        again = conversation_for(idea, round=2)
        self.graph.put_edge(again.id, answered.id, "supersedes")
        [row] = brain_autopilot.planning_questions(brain, scope)
        self.assertEqual((row["conversation_id"], row["round"],
                          row["answerable"]), (again.id, 2, True))
        request = proposal("reply", {"conversation_id": again.id,
                                     "message": ANSWER})
        self.assertEqual(brain._trust_provenance(request)[1][
            "authorization_mode"], "goal_delegated", "round two is answered")
        past = conversation_for(
            idea, round=brain_delegation.PLANNING_ANSWER_ROUNDS + 1)
        self.graph.put_edge(past.id, again.id, "supersedes")
        [row] = brain_autopilot.planning_questions(brain, scope)
        self.assertEqual((row["conversation_id"], row["answerable"]),
                         (past.id, False), "listed for the report, not answered")
        request = proposal("reply", {"conversation_id": past.id,
                                     "message": ANSWER})
        self.assertEqual(brain._trust_provenance(request)[1][
            "authorization_mode"], "ask_first")
        self.assertIn("answerable false", brain_autopilot.ANSWER_GUIDANCE)
        [card] = brain_autopilot.owner_question_cards(brain)
        self.assertTrue(brain_autopilot.card_open(brain, card))
        self.assertEqual(card.payload["kind"], brain_autopilot.OWNER_QUESTION_KIND)
        self.assertEqual((card.payload["conversation_id"], card.payload["idea_id"],
                          card.payload["options"], card.payload["round"]),
                         (past.id, questions_idea_id(self, idea), ["dismiss"], 4))
        self.assertIn("answered 3 rounds", card.payload["question"])
        brain_autopilot.planning_questions(brain, scope)
        self.assertEqual(len(brain_autopilot.owner_question_cards(brain)), 1,
                         "one card per conversation revision")
        dismissed = self.graph.put_node(
            "Answer", {"choice": "dismiss", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(dismissed.id, card.id, "answers")
        brain_autopilot.planning_questions(brain, scope)
        self.assertEqual(len(brain_autopilot.owner_question_cards(brain)), 1,
                         "a dismissed card is never re-asked")
        fifth = conversation_for(
            idea, round=brain_delegation.PLANNING_ANSWER_ROUNDS + 2)
        self.graph.put_edge(fifth.id, past.id, "supersedes")
        brain_autopilot.planning_questions(brain, scope)
        newest = brain_autopilot.owner_question_cards(brain)[0]
        self.assertEqual(newest.payload["conversation_id"], fifth.id,
                         "a new round is a new card")
        settled = conversation_for(idea, owner_answer="Fine.", round=5)
        self.graph.put_edge(settled.id, fifth.id, "supersedes")
        brain_autopilot.planning_questions(brain, scope)
        self.assertFalse(brain_autopilot.card_open(brain, newest),
                         "answered in the Work tab: the card withdraws")
        [withdrawal] = [node for _, node in self.graph.neighbors(
            newest.id, edge_type="answers", direction="in")]
        self.assertEqual((withdrawal.payload["choice"],
                          withdrawal.provenance["creator"]),
                         ("withdrawn", brain.actor))

    def test_repository_view_is_refreshed_before_observing_bounded(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import patch as mock_patch
        brain, _, _ = self.brain()
        self._enable(brain)
        calls = []

        def observing(reply):
            def observe(root, **_):
                calls.append(str(root))
                if isinstance(reply, Exception):
                    raise reply
                return reply
            return SimpleNamespace(observe_submission_base=observe)

        fresh = {"refreshed": True, "staleness_unknown": False, "head": "abc"}
        target = "agentos.brain_autopilot.registry_for"
        with mock_patch(target, lambda b: observing(fresh)):
            first = brain_autopilot.refresh_repository_view(brain, now=100.0)
            again = brain_autopilot.refresh_repository_view(brain, now=150.0)
            later = brain_autopilot.refresh_repository_view(brain, now=400.0)
        self.assertEqual(first["head"], "abc")
        self.assertIs(again, first, "rate-limited inside the window")
        self.assertEqual(calls, [brain.repo_root, brain.repo_root])
        self.assertTrue(later["refreshed"])
        broken = RuntimeError("origin unreachable")
        with mock_patch(target, lambda b: observing(broken)):
            view = brain_autopilot.refresh_repository_view(brain, now=900.0)
        self.assertTrue(view["staleness_unknown"])
        self.assertIn("origin unreachable", view["error"])
        scope = brain._goal_scope(brain._active_intent_node())
        brain._repository_refreshed_at = time.monotonic()
        with mock_patch(target, lambda b: observing(fresh)):
            brain_autopilot.planning_questions(brain, scope)
        self.assertEqual(len(calls), 3, "still inside the window: no call")
        brain._repository_refreshed_at = None
        with mock_patch(target, lambda b: observing(fresh)):
            brain_autopilot.planning_questions(brain, scope)
        self.assertEqual(len(calls), 4, "observing refreshes the view")
        self.assertIsNone(brain_autopilot.registry_for(brain),
                          "a service without a registry refreshes nothing")

    def test_autopilot_goal_refuses_widening_actions(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        for action in ("submit_idea", "queue_gate_repair"):
            with self.assertRaises(BrainError) as caught:
                brain._assert_proposal_scoped(
                    {"action": action, "target": {"text": "more work"}})
            self.assertEqual(caught.exception.code,
                             "brain.target_outside_goal")

    def test_hold_defers_planning_until_the_mission_settles(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        first = self._typed("Let me tag a session")
        mission = self.mission(goal="Tag sessions", state="RUNNING",
                               idea_id=first.id)
        second = self._typed("Search by tag")
        request = proposal("hold", {
            "idea_id": second.id, "until_mission_id": mission.id,
            "reason": "needs the tag storage the first idea adds"})
        classification, trust = brain._trust_provenance(request)
        self.assertEqual(classification.action_class, "hold")
        self.assertEqual(trust["authorization_mode"], "do_and_report")
        brain._assert_proposal_scoped(request)
        goal_id = brain._active_intent_node().id
        source = brain._event("operator_brain.decision", {
            "repo_root": brain.repo_root, "standing_intent_id": goal_id},
            goal_id)
        outcome = brain._execute(request, source=source.id)
        self.assertEqual(outcome["status"], "acted", outcome)
        self.assertIn("Holding \u201cSearch by tag\u201d until "
                      "\u201cLet me tag a session\u201d settles: needs the tag",
                      outcome["report"])
        [event] = self.graph.events_matching(
            kind=brain_autopilot.HOLD_EVENT, limit=10)
        self.assertEqual((event.payload["idea_id"],
                          event.payload["until_mission_id"]),
                         (second.id, mission.id))
        [row] = brain_autopilot.active_holds(brain)
        self.assertEqual((row["idea_id"], row["until_mission_id"],
                          row["mission_state"], row["released"]),
                         (second.id, mission.id, "RUNNING", False))
        self.assertIn("holds", _PROGRESS_KEYS)
        self.assertIsNotNone(brain_autopilot.held_idea(brain, second.id))
        self.assertIsNone(brain_autopilot.held_idea(brain, first.id))
        refusal = brain_autopilot.effect_refusal(
            brain, "plan_queued", {"idea_id": second.id, "engine": "codex"},
            None)
        self.assertEqual(refusal.code, "brain.idea_held")
        self.assertIsNone(brain_autopilot.effect_refusal(
            brain, "plan_queued", {"idea_id": first.id, "engine": "codex"},
            None), "the unheld idea plans as before")
        again = brain_autopilot.hold_effect(brain, request["target"])
        self.assertTrue(again["repeated"])
        self.assertEqual(len(self.graph.events_matching(
            kind=brain_autopilot.HOLD_EVENT, limit=10)), 1, "one hold, once")
        merged = self.graph.put_node(
            "Mission", {**mission.payload, "state": "MERGED"},
            {"creator": "test"})
        self.graph.put_edge(merged.id, mission.id, "supersedes")
        [row] = brain_autopilot.active_holds(brain)
        self.assertTrue(row["released"], "the mission settled")
        self.assertIsNone(brain_autopilot.held_idea(brain, second.id))
        self.assertIsNone(brain_autopilot.effect_refusal(
            brain, "plan_queued", {"idea_id": second.id, "engine": "codex"},
            None), "released: planning proceeds")
        # Holding behind a settled mission records the release instead of
        # refusing, so the progress digest moves and the next tick plans.
        settled = brain_autopilot.hold_effect(brain, request["target"])
        self.assertEqual(settled["status"], "released")
        self.assertTrue(settled["repeated"], "the same pair already holds")
        third = self._typed("Show tags in the web app")
        fresh = brain_autopilot.hold_effect(brain, {
            "idea_id": third.id, "until_mission_id": mission.id,
            "reason": "repeats the tagging outcome"})
        self.assertEqual((fresh["status"], fresh["repeated"]), ("released", False))
        self.assertIn("already settled (MERGED): nothing to wait for. Plan it.",
                      fresh["report"])
        rows = {row["idea_id"]: row for row in brain_autopilot.active_holds(brain)}
        self.assertTrue(rows[third.id]["released"])
        self.assertIsNone(brain_autopilot.held_idea(brain, third.id))
        self.assertTrue(brain_autopilot.hold_effect(brain, {
            "idea_id": third.id, "until_mission_id": mission.id})["repeated"],
            "a second settled hold on the same pair writes no new event")
        self.assertEqual(len(self.graph.events_matching(
            kind=brain_autopilot.HOLD_EVENT, limit=10)), 2)

    def test_hold_refuses_foreign_missing_or_out_of_cohort_targets(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        idea = self._typed("Search by tag")
        mission = self.mission(goal="Elsewhere", state="RUNNING",
                               repository={"root": "/elsewhere"})
        for target in (
                {"idea_id": idea.id, "until_mission_id": mission.id,
                 "reason": "other repository"},
                {"idea_id": idea.id, "until_mission_id": "01MISSING",
                 "reason": "no such mission"},
                {"idea_id": mission.id, "until_mission_id": mission.id,
                 "reason": "not an idea"}):
            with self.assertRaises(BrainError, msg=str(target)) as caught:
                brain_autopilot.hold_effect(brain, target)
            self.assertEqual(caught.exception.code, "brain.hold_target_invalid")
        machine = self._typed("Machine idea", creator="operator-brain")
        here = self.mission(goal="Here", state="RUNNING")
        with self.assertRaises(BrainError) as caught:
            brain._assert_proposal_scoped(proposal("hold", {
                "idea_id": machine.id, "until_mission_id": here.id,
                "reason": "not the owner's"}))
        self.assertEqual(caught.exception.code, "brain.target_outside_goal")
        self.assertEqual(brain_autopilot.active_holds(brain), [])
        assistant, _, _ = self.brain(role="assistant")
        with self.assertRaises(BrainError) as caught:
            assistant._assert_proposal_scoped(proposal("hold", {
                "idea_id": idea.id, "until_mission_id": here.id,
                "reason": "x"}))
        self.assertEqual(caught.exception.code,
                         "brain.assistant_action_forbidden")

    def test_product_gate_frames_never_block_autopilot_planning(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        idea = self._typed("add dark mode to the web app")
        frame = {"fast_lane": {"kind": "known_defect", "evidence_id": None,
                               "owner_authority_decision_id": None}}
        brain._product_gate_check(
            "plan_queued", {"idea_id": idea.id, "engine": "codex",
                            "product_gate": frame})
        self.assertIn("Never attach a product_gate block",
                      brain_autopilot.ANSWER_GUIDANCE)
        exact, _, _ = self.brain()
        exact.conversational_intent(f"/goal Deliver {idea.id}")
        with self.assertRaises(BrainError) as caught:
            exact._product_gate_check(
                "plan_queued", {"idea_id": idea.id, "engine": "codex",
                                "product_gate": frame})
        self.assertEqual(caught.exception.code, "brain.product_gate_blocked",
                         "an exact-scope goal keeps the gate")

    def test_status_names_the_registered_repository(self):
        brain, _, _ = self.brain()
        rows = [{"root": str(self.repo), "slug": "btmerr/agent-os-v1"}]
        registry = SimpleNamespace(list=lambda **_: rows)
        with patch("agentos.brain_autopilot.registry_for", lambda b: registry):
            self.assertEqual(brain_autopilot.status(brain)["repository"],
                             "btmerr/agent-os-v1")
        self.assertIsNone(brain_autopilot.status(brain)["repository"],
                          "no registry, no slug, still a status")
        broken = SimpleNamespace(list=lambda **_: 1 / 0)
        with patch("agentos.brain_autopilot.registry_for", lambda b: broken):
            self.assertIsNone(brain_autopilot.status(brain)["repository"])

    def test_assistant_cannot_enable_autopilot(self):
        brain, _, _ = self.brain(role="assistant")
        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent("/autopilot")
        self.assertEqual(caught.exception.code, "brain.operator_role_required")
        self.assertEqual(brain_autopilot.status(brain)["grant"], "none")


class SuccessorMissionTest(NativeGraphCase):
    def test_successors_follow_supersedes_edges_transitively(self):
        graph = self.graph
        first = graph.put_node("Mission", {"goal": "a"}, {"creator": "t"})
        second = graph.put_node("Mission", {"goal": "b"}, {"creator": "t"})
        third = graph.put_node("Mission", {"goal": "c"}, {"creator": "t"})
        other = graph.put_node("Mission", {"goal": "d"}, {"creator": "t"})
        idea = graph.put_node("Idea", {"text": "x"}, {"creator": "t"})
        graph.put_edge(second.id, first.id, "supersedes")
        graph.put_edge(third.id, second.id, "supersedes")
        graph.put_edge(idea.id, first.id, "supersedes")  # not a Mission
        self.assertEqual(
            brain_autopilot.successor_missions(graph, {first.id}),
            {second.id, third.id})
        self.assertEqual(
            brain_autopilot.successor_missions(graph, {other.id}), set())
        self.assertEqual(brain_autopilot.successor_missions(graph, set()), set())


#: Workflow steps from SPEC_READY to each Build state these tests use. The
#: failure step carries the Build's blocked reason.
SETTLEMENT_PATHS = {
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("FAILED", "provider_failed", "verification failed")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("FAILED", "provider_failed", "verification failed"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
}


class TerminalSettlementProjectionTest(NativeGraphCase):
    def setUp(self):
        from agentos.brain import OperatorBrain
        from agentos.oracle.jobs import Jobs
        from tests.support_brain import ScriptedTransport
        from tests.test_service_loop import StubEngine, StubOracle, _git
        from tests.test_service_loop import proposal as planned
        super().setUp()
        # As test_backlog.BacklogTest: a one-commit checkout and a stub planner.
        self.repo = (self.root / "repo").resolve()
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("test\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        self.oracle = StubOracle("stub", [planned(), planned()])
        self.service = self.make_service(oracle_transports={"stub": self.oracle},
                                         engines={"stub": StubEngine("true")})
        # Native planning runs as a claimed planning job.
        self.jobs = Jobs().bind(self.service)
        self.addCleanup(self.jobs.close)
        class Reporter(ScriptedTransport):
            def run_turn(self, **kwargs):
                import json
                context = json.loads(kwargs["prompt"].splitlines()[-1])
                self.responses.append({"world_digest": context["state_digest"], "actions": [],
                    "mission_actions": [{**proposal("report_only", {"message": "Failure needs attention"}),
                        "mission_id": row["mission_id"], "mission_version": row["version"]}
                        for row in context["state"].get("missions", [])]})
                return super().run_turn(**kwargs)
        self.transport = Reporter()
        self.service.transports["claude"] = self.transport
        self.brain = OperatorBrain(self.service, self.repo)
        AutopilotCommandTest._enable(self, self.brain)

    def claim(self, *, state="FAILED"):
        idea = self.service.queue_idea("ship widget", str(self.repo), "brian")
        planning = self.graph.put_node("Idea", {**idea["payload"], "status": "planning"}, {"creator": "agentos"})
        self.graph.put_edge(planning.id, idea["id"], "supersedes")
        conversation = self.graph.put_node("Conversation", {"status": "done"}, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea["id"], "derived_from")
        # The workflow creation record adds the Conversation's proposes edge.
        mission_id = ulid()
        self.workflow.create(self.scope, self.project, mission_id=mission_id, goal="ship widget",
                             key=mission_id, conversation_id=conversation.id, mission_payload={
                                 "idea_id": idea["id"], "goal": "ship widget",
                                 "repository": {"root": str(self.repo)}})
        self.advance(mission_id, *SETTLEMENT_PATHS[state])
        mission = self.graph.require(mission_id)
        record_planning(self.graph, goal_id=self.brain._active_intent_node().id,
                        repo=self.repo, idea_id=idea["id"], result={"mission_id": mission.id})
        return idea, mission

    def reports(self):
        return [node.id for node in self.graph.events_matching(
            kind="operator_brain.action", action="report_only", limit=1000)]

    def test_retirement_changes_real_progress_once_and_ticks_stop_reporting(self):
        idea, mission = self.claim()
        replacement, _ = self.claim(state="MERGED")
        self.service.retire_idea(replacement["id"], "delivered")
        before, _ = self.brain.sense()
        self.assertEqual(self.brain.standing_intent()["scope"]["target_count"], 1)
        digest = self.brain.progress_digest(before)
        self.brain.run_progress_turn()
        self.assertTrue(self.reports())
        result = self.service._settle_terminal_idea(mission.id)
        self.assertEqual(result["settled"], "retired")
        after, _ = self.brain.sense()
        self.assertEqual(self.brain.standing_intent()["scope"]["target_count"], 0)
        self.assertEqual(after["assignment_targets"], [])
        self.assertEqual(after["missions"], [])
        settled_digest = self.brain.progress_digest(after)
        self.assertNotEqual(digest, settled_digest)
        reports = self.reports()
        decisions = {node.id for node in self.graph.nodes_of_type("Decision", limit=1000)}
        for _ in range(3):
            self.brain.run_progress_turn()
            self.assertEqual(self.reports(), reports)
            self.assertEqual({node.id for node in self.graph.nodes_of_type("Decision", limit=1000)}, decisions)
            self.assertEqual(self.brain.progress_digest(self.brain.sense()[0]), settled_digest)
            self.assertIsNone(self.service._settle_terminal_idea(mission.id))

    def test_requeue_passes_real_fresh_planning_without_duplicate_failure_reports(self):
        idea, mission = self.claim()
        self.brain.run_progress_turn()
        reports = self.reports()
        result = self.service._settle_terminal_idea(mission.id)
        self.assertEqual(result["settled"], "queued")
        head = self.service.assert_idea_plannable(idea["id"])
        self.assertEqual(head.id, result["requeued_id"])
        self.assertEqual(self.brain.sense()[0]["missions"], [])
        for _ in range(3):
            self.brain.run_progress_turn()
            self.assertEqual(self.reports(), reports)
        job_id = self.jobs.submit(kind="plan_queued_idea",
                                  request={"idea_id": head.id, "engine": "stub"})
        self.assertTrue(wait_until(
            lambda: self.jobs.get(job_id)["status"] in ("done", "error")))
        job = self.jobs.get(job_id)
        self.assertEqual(job["status"], "done", job)
        view = job["result"]
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertNotEqual(view["mission_id"], mission.id)
        self.assertEqual(self.graph.require(mission.id).payload["goal"], "ship widget")


class RepositoryCommandTest(NativeBrainCase):
    """/repo: the owner points the Brain at another registered repository."""

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        self.recall = base / "claude-recall"
        self.twin = base / "other" / "claude-recall"
        for path in (self.recall, self.twin):
            path.mkdir(parents=True)
        self.rows = [
            {"root": str(self.repo), "slug": "btmerr/agent-os-v1"},
            {"root": str(self.recall), "slug": "btmerr/claude-recall"},
            {"root": str(self.twin), "slug": "other/claude-recall"},
            {"root": str(base / "gone"), "slug": "btmerr/gone"},
        ]
        registry = SimpleNamespace(list=lambda **_: list(self.rows))
        patcher = patch("agentos.brain_autopilot.registry_for",
                        lambda brain: registry)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _events(self):
        return self.graph.events_matching(
            kind=brain_autopilot.ASSIGNMENT_EVENT, limit=10)

    def test_repo_command_moves_the_brain_now_and_durably(self):
        brain, _, _ = self.brain()
        brain.conversational_intent("/goal Ship the tool")
        goal_id = brain.standing_intent()["id"]
        brain._brain_senses = object()
        brain._session_threads["codex"] = "thread-1"
        old, new = brain.repo_root, str(self.recall.resolve())
        moved = brain.conversational_intent("/repo btmerr/claude-recall")
        self.assertEqual(moved["classification"], "repository_assignment")
        self.assertEqual((moved["repo_root"], moved["previous_repo_root"]),
                         (new, old))
        self.assertTrue(moved["changed"])
        self.assertEqual(brain.repo_root, new)
        self.assertIsNone(brain._brain_senses, "senses are rebuilt")
        self.assertEqual(brain._session_threads, {})
        self.assertIsNone(brain.standing_intent(),
                          "the old goal stays with its repository")
        self.assertEqual(brain_autopilot.status(brain)["repo_root"], new)
        [event] = self._events()
        self.assertEqual(event.id, moved["event_id"])
        self.assertEqual(event.payload["previous_repo_root"], old)
        self.assertEqual(event.payload["previous_goal_id"], goal_id)
        self.assertEqual(event.payload["report"],
                         "Brain moved to btmerr/claude-recall.")
        self.assertEqual(
            brain_autopilot.assigned_repository(self.graph, old), new,
            "the runtime starts where the owner last pointed it")
        again = brain.conversational_intent("/repository btmerr/claude-recall")
        self.assertFalse(again["changed"])
        self.assertEqual(len(self._events()), 1, "staying put is silent")
        brain.conversational_intent(f"/repo {self.repo}")
        self.assertEqual(brain.repo_root, old, "the full path works too")
        self.assertEqual(brain.standing_intent()["id"], goal_id,
                         "the goal is found again on the way back")
        self.assertEqual(
            brain_autopilot.assigned_repository(self.graph, "/elsewhere"), old)
        shutil.rmtree(self.repo)
        self.assertEqual(
            brain_autopilot.assigned_repository(self.graph, self.recall), new,
            "a vanished assignment falls back to the environment")
        self.assertEqual(
            brain_autopilot.assigned_repository(object(), self.recall), new,
            "an unreadable graph never blocks startup")

    def _assert_repo_command_with_mode(self, mode):
        brain, _, _ = self.brain()
        brain.conversational_intent("/goal Ship the tool")
        goal_id = brain.standing_intent()["id"]
        old, new = brain.repo_root, str(self.recall.resolve())
        moved = brain.conversational_intent(
            "/repo btmerr/claude-recall", mode=mode)
        self.assertEqual(moved["classification"], "repository_assignment")
        self.assertEqual((moved["repo_root"], moved["previous_repo_root"]),
                         (new, old))
        self.assertTrue(moved["changed"])
        self.assertEqual(brain.repo_root, new)
        self.assertIsNone(brain.standing_intent())
        [event] = self._events()
        self.assertEqual(event.id, moved["event_id"])
        self.assertEqual(event.payload["previous_goal_id"], goal_id)
        self.assertEqual(brain_autopilot.assigned_repository(self.graph, old), new)

    def test_repo_command_with_follow_up_moves_the_brain(self):
        self._assert_repo_command_with_mode("follow_up")

    def test_repo_command_with_steer_moves_the_brain(self):
        self._assert_repo_command_with_mode("steer")

    def test_plain_follow_up_stays_an_owner_follow_up(self):
        brain, _, _ = self.brain()
        brain.conversational_intent("/goal Ship the tool")
        previous = brain.standing_intent()
        result = brain.conversational_intent(
            "  Include documentation  ", mode="follow_up")
        self.assertEqual(result["classification"], "follow_up")
        [event] = self.graph.events_matching(
            kind="operator_brain.owner_follow_up", limit=10)
        self.assertEqual(event.id, result["turn_id"])
        self.assertEqual(event.payload["message"], "Include documentation")
        self.assertEqual(event.payload["standing_intent_id"], previous["id"])
        self.assertEqual(brain.standing_intent(), previous)
        self.assertEqual(self._events(), [])

    def test_goal_with_follow_up_replaces_the_standing_goal(self):
        brain, _, _ = self.brain()
        brain.conversational_intent("/goal Ship the tool")
        previous = brain.standing_intent()
        result = brain.conversational_intent(
            "/goal Ship the documentation", mode="follow_up")
        self.assertEqual(result["classification"], "intent_replacement")
        current = brain.standing_intent()
        self.assertNotEqual(current["id"], previous["id"])
        self.assertEqual(current["statement"], "Ship the documentation")
        self.assertEqual(result["previous_standing_intent"], previous)
        self.assertEqual(self.graph.events_matching(
            kind="operator_brain.owner_follow_up", limit=10), [])

    def test_repo_command_resolves_registered_names_only(self):
        brain, _, _ = self.brain()
        refusals = (("/repo claude-recall", "brain.repository_ambiguous"),
                    ("/repo", "brain.repository_unknown"),
                    ("/autopilot now", "brain.command_takes_no_argument"),
                    ("/repo nope", "brain.repository_unknown"),
                    ("/repo btmerr/gone", "brain.repository_unavailable"))
        details = {}
        for text, code in refusals:
            with self.assertRaises(BrainError, msg=text) as caught:
                brain.conversational_intent(text)
            self.assertEqual(caught.exception.code, code)
            details[code] = caught.exception.detail
        self.assertIn("btmerr/claude-recall",
                      details["brain.repository_unknown"]["known"])
        self.assertEqual(details["brain.repository_ambiguous"]["candidates"],
                         ["btmerr/claude-recall", "other/claude-recall"])
        self.assertEqual(self._events(), [], "a refusal moves nothing")
        self.assertEqual(brain.repo_root, str(self.repo.resolve()))
        moved = brain.conversational_intent("/repo Other/Claude-Recall")
        self.assertEqual(moved["repo_root"], str(self.twin.resolve()),
                         "slugs are matched case-insensitively")
        self.rows[:] = [self.rows[1]]
        moved = brain.conversational_intent("/repo claude-recall")
        self.assertEqual(moved["repo_root"], str(self.recall.resolve()),
                         "a unique folder name is enough")

    def test_repo_command_takes_the_repository_name_of_a_numbered_clone(self):
        # The core keeps clones in numbered folders; the short name an owner
        # types is the slug's repository part (2026-11-03 trial).
        numbered = Path(self.tmp.name) / "repositories" / "8"
        numbered.mkdir(parents=True)
        self.rows.append({"root": str(numbered), "slug": "btmerr/agentos-mdlinkcheck-trial"})
        brain, _, _ = self.brain()
        moved = brain.conversational_intent("/repo agentos-mdlinkcheck-trial")
        self.assertEqual(moved["repo_root"], str(numbered.resolve()))
        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent("/repo claude-recall")
        self.assertEqual(caught.exception.code, "brain.repository_ambiguous",
                         "two repositories with one name stay ambiguous")
        with patch("agentos.brain_autopilot.registry_for", lambda b: None):
            with self.assertRaises(BrainError) as caught:
                brain.conversational_intent("/repo btmerr/claude-recall")
        self.assertEqual(caught.exception.code, "brain.repository_unknown")

    def test_assistant_cannot_move_the_brain(self):
        brain, _, _ = self.brain(role="assistant")
        with self.assertRaises(BrainError) as caught:
            brain.conversational_intent("/repo btmerr/claude-recall")
        self.assertEqual(caught.exception.code, "brain.operator_role_required")
        self.assertEqual(self._events(), [])
        self.assertEqual(brain.repo_root, str(self.repo.resolve()))


if __name__ == "__main__":
    unittest.main()


class AllQueuedGrantTest(NativeBrainCase):
    """Owner ruling 2026-10-13: a repository grant may adopt agent-queued Ideas,
    but only when the card the owner answered says so."""

    ALL = brain_delegation.SCOPE_REPOSITORY_ALL
    KEY = brain_autopilot.ADOPT_ALL_POLICY_KEY

    def _policy(self, adopt_all):
        from agentos import policy as policy_module
        real = policy_module.get_bool
        return patch.object(policy_module, "get_bool",
                            side_effect=lambda key: adopt_all if key == self.KEY else real(key))

    _enable = AutopilotCommandTest._enable
    _typed = AutopilotCommandTest._typed

    def _cohort(self, brain):
        intent = brain._active_intent_node()
        return sorted(node.id for node in brain._goal_target_nodes(intent))

    def test_policy_selects_the_wider_scope_and_the_card_names_agents(self):
        brain, _, _ = self.brain()
        with self._policy(True):
            _, decision = self._enable(brain, answer=None)
        self.assertEqual(decision.payload["scope_kind"], self.ALL)
        self.assertIn("INCLUDING Ideas queued by agents", decision.payload["question"])
        self.assertEqual(decision.payload["idea_ids"], [])

    def test_wider_grant_adopts_machine_queued_ideas_in_this_repository_only(self):
        brain, _, _ = self.brain()
        with self._policy(True):
            self._enable(brain)
            owner = self._typed("Owner idea")
            machine = self._typed("Machine idea", creator="operator-brain")
            agent = self._typed("Agent idea", creator="legacy-agent")
            self._typed("Elsewhere", suffix="-other")
            self._typed("Nameless", creator="")
            self.assertEqual(self._cohort(brain), sorted([owner.id, machine.id, agent.id]))

    def test_policy_asks_for_protected_files_and_classify_honors_the_answer(self):
        from agentos import brain_trust, policy as policy_module
        brain, _, _ = self.brain()
        paths = ["agentos/policy.py"]
        proposal = {"action": "approve", "target": {"mission_id": "m"}}
        self.assertEqual(brain_autopilot.classify(brain, proposal, paths).band,
                         brain_trust.BAND_DENIED)
        real = policy_module.get_bool
        keys = (self.KEY, brain_autopilot.PROTECTED_POLICY_KEY)
        with patch.object(policy_module, "get_bool",
                          side_effect=lambda key: True if key in keys else real(key)):
            _, decision = self._enable(brain)
        self.assertIs(decision.payload["protected_paths"], True)
        self.assertIn("protected files", decision.payload["question"])
        classified = brain_autopilot.classify(brain, proposal, paths)
        self.assertEqual((classified.action_class, classified.band),
                         (brain_trust.CLASS_MISSION_APPROVAL, brain_trust.BAND_NEVER_GRADUATING))

    def test_default_grant_keeps_the_owner_rule(self):
        brain, _, _ = self.brain()
        with self._policy(False):
            _, decision = self._enable(brain)
            owner = self._typed("Owner idea")
            self._typed("Machine idea", creator="operator-brain")
            self._typed("Agent idea", creator="legacy-agent")
            self.assertEqual(decision.payload["scope_kind"], brain_delegation.SCOPE_REPOSITORY)
            self.assertEqual(self._cohort(brain), [owner.id])

    def test_an_answered_card_keeps_its_scope_when_the_policy_widens(self):
        brain, _, _ = self.brain()
        with self._policy(False):
            self._enable(brain)
        owner = self._typed("Owner idea")
        self._typed("Agent idea", creator="legacy-agent")
        with self._policy(True):
            self.assertEqual(self._cohort(brain), [owner.id],
                             "the policy shapes the next card, never an answered one")

    def test_granted_families_follow_the_card_scope(self):
        from agentos import brain_trust
        root = str(self.repo.resolve())
        agent = self._typed("Agent idea", creator="legacy-agent")
        foreign = self._typed("Foreign", creator="legacy-agent", suffix="-other")
        base = {"repo_root": root, "repository_identity": "github.com/x/y"}
        wide = {**base, "scope_kind": self.ALL}
        narrow = {**base, "scope_kind": brain_delegation.SCOPE_REPOSITORY}
        kwargs = {"actor": brain_trust.OPERATOR_ACTOR, "owner": "brian"}
        self.assertEqual(brain_delegation._granted_ideas(self.graph, wide, {agent.id}, **kwargs), {agent.id})
        self.assertEqual(brain_delegation._granted_ideas(self.graph, narrow, {agent.id}, **kwargs), set())
        self.assertEqual(brain_delegation._granted_ideas(self.graph, wide, {foreign.id}, **kwargs), set(),
                         "another repository stays outside the wider grant")
        self.assertEqual(brain_delegation._granted_ideas(self.graph, wide, {agent.id}, actor=kwargs["actor"],
                                                         owner=None), set(), "no answering owner, no grant")


    def test_a_pending_wider_card_never_hides_the_answered_grant(self):
        brain, _, _ = self.brain()
        with self._policy(False):
            _, answered = self._enable(brain)
        owner = self._typed("Owner idea")
        self._typed("Agent idea", creator="legacy-agent")
        with self._policy(True):
            _, wider = self._enable(brain, answer=None)
        self.assertNotEqual(wider.id, answered.id)
        self.assertEqual(self._cohort(brain), [owner.id],
                         "the answered grant still governs while the wider card waits")
        status = brain_autopilot.status(brain)
        self.assertEqual((status["grant"], status["decision_id"]), ("authorized", answered.id))

    def test_an_expired_card_is_withdrawn_and_asked_again(self):
        from datetime import datetime, timedelta, timezone
        from agentos import approval_binding
        brain, _, _ = self.brain()
        self._typed("Agent idea", creator="legacy-agent")
        with self._policy(True):
            _, expired = self._enable(brain, answer=None)
        later = datetime.now(timezone.utc) + timedelta(days=30)
        lookup = {"goal_id": expired.payload["goal_id"],
                  "action_class": "plan_queued",
                  "repository_identity": brain._repository_identity(),
                  "brain_epoch": BRAIN_EPOCH, "actor": brain.actor}
        self.assertEqual(brain_delegation.pending_grant_card(self.graph, **lookup).id, expired.id)
        with patch.object(approval_binding, "_now", lambda now: now or later), self._policy(True):
            self.assertEqual(brain_autopilot.status(brain)["grant"], "none")
            self.assertIsNone(brain_delegation.pending_grant_card(self.graph, **lookup))
            _, fresh = self._enable(brain, answer=None)
            self.assertNotEqual(fresh.id, expired.id, "a dead card is never handed back")
            self.assertEqual(brain_delegation.answer_choice(self.graph, expired), "withdrawn")
            self.assertEqual(brain_autopilot.status(brain)["decision_id"], fresh.id)
            _, same = self._enable(brain)
            self.assertEqual(same.id, fresh.id)
            self.assertEqual(len(self._cohort(brain)), 1)

class GrantPrecedenceTest(NativeBrainCase):
    """Owner ruling 2026-10-13: an authorized Goal grant covers planning even
    when the plan class has graduated on the trust ledger."""

    _enable = AutopilotCommandTest._enable
    _typed = AutopilotCommandTest._typed

    def _graduated(self):
        return patch.object(brain_autopilot.brain_trust, "trust_snapshot",
                            return_value={"graduated": True, "ratifications": 9, "required_ratifications": 1})

    def test_graduated_class_still_binds_the_grant(self):
        brain, _, _ = self.brain()
        self._enable(brain)
        idea = self._typed("Owner idea")
        request = proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"})
        with self._graduated():
            classification, trust = brain._trust_provenance(request, prefer_grant=True)
            _classification, model_turn = brain._trust_provenance(request)
        self.assertEqual(classification.action_class, "plan_queued")
        self.assertEqual(trust["authorization_mode"], brain_delegation.AUTHORIZATION_MODE)
        # Both planning paths retain the eligible owner's Goal grant.
        self.assertEqual(model_turn["authorization_mode"], brain_delegation.AUTHORIZATION_MODE)
        self.assertEqual(model_turn["goal_delegation"], trust["goal_delegation"])
        self.assertTrue(trust["goal_delegation"]["decision_id"])
        self.assertTrue(trust["goal_delegation"]["answer_id"])

    def test_graduated_class_without_a_grant_keeps_do_and_report(self):
        brain, _, _ = self.brain()
        self._enable(brain, answer=None)  # card raised, never answered
        idea = self._typed("Owner idea")
        request = proposal("plan_queued", {"idea_id": idea.id, "engine": "claude"})
        with self._graduated():
            _classification, trust = brain._trust_provenance(request, prefer_grant=True)
        self.assertNotEqual(trust["authorization_mode"], brain_delegation.AUTHORIZATION_MODE)
        self.assertNotIn("goal_delegation", trust)

    def test_revoked_grant_stops_the_pass(self):
        from agentos.brain_progress import Evidence, _Pass as ProgressPass
        brain, _, _ = self.brain()
        _command, decision = self._enable(brain)
        extra = self.graph.put_node("Answer", {"choice": "reject", "approver": "brian"},
                                    {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(extra.id, decision.id, "answers")
        answers = [node.id for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]
        evidence = Evidence(trust={}, tracked=frozenset(), position=0)
        evidence.grant = {"decision_id": decision.id, "answer_id": answers[0], "maintenance": False}
        progress = ProgressPass.__new__(ProgressPass)
        progress.brain = brain
        self.assertEqual(progress.grant_moved(evidence), "grant_revoked")
