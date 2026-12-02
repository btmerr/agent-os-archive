import unittest

from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph

from agentos.ids import ulid
from agentos.intent_trace import (
    WorkMembershipDataHealthWarning, project_intent_trace, resolve_origin_idea,
    resolve_work_origin_idea,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class IntentTraceTest(NativeCase):

    def mission(self, *, goal="Ship it", criteria=()):
        return self.graph.put_node("Mission", {
            "goal": goal,
            "success_criteria": list(criteria),
            "writable_paths": ["agentos/web/work.js"],
            "repository": {"base_commit": "abc123"},
        }, {"creator": "test"})

    def test_unlinked_artifacts_do_not_satisfy_the_completion_certificate(self):
        criterion = "The requested result is visible"
        idea = self.graph.put_node(
            "Idea", {"text": "Ship it", "status": "queued"},
            {"creator": "owner"})
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.mission(criteria=[criterion])
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        verification = self.graph.put_node(
            "Evidence", {"passed": True, "success_criteria": [criterion]},
            {"creator": "harness"})
        review = self.graph.put_node(
            "Review", {"approve": True, "reviewed_criteria": [criterion]},
            {"creator": "reviewer"})
        acceptance = self.graph.put_node(
            "Event", {"kind": "owner.accepted", "criterion": criterion},
            {"creator": "owner"})
        detail = {
            "mission_digest": "sha256:mission",
            "events": [{"kind": "manifest.observed",
                        "changed_files": ["agentos/web/work.js"]}],
            "outcome_receipt": {"claims": {
                "verified": {"status": "confirmed",
                             "evidence_refs": [verification.id]},
                "independently_reviewed": {"status": "confirmed",
                                           "evidence_refs": [review.id]},
                "owner_accepted": {"status": "confirmed",
                                   "evidence_refs": [acceptance.id]},
            }},
            "superseded_by": None,
        }

        trace = project_intent_trace(self.graph, mission.id, detail)

        self.assertEqual(trace["status"], "incomplete")
        self.assertEqual(trace["interpretation_delta"]["status"], "unchanged")
        row = trace["criteria"][0]
        self.assertEqual(row["status"], "missing_evidence")
        self.assertEqual(row["coverage_scope"], "none")
        self.assertTrue(row["missing_links"])
        self.assertEqual(row["affected"]["observed_files"], [])
        self.assertEqual(row["criterion_evidence_refs"], [])

    def test_missing_trace_never_promotes_mission_level_absence(self):
        mission = self.mission(criteria=[])

        trace = project_intent_trace(self.graph, mission.id, {
            "mission_digest": "sha256:mission", "outcome_receipt": {},
            "events": [], "superseded_by": None,
        })

        self.assertEqual(trace["status"], "incomplete")
        self.assertEqual(trace["criteria"], [])
        self.assertIn("recorded intent source", trace["missing_links"])
        self.assertIn("accepted success criteria", trace["missing_links"])
        self.assertEqual(trace["interpretation_delta"]["status"],
                         "not_recorded")

    def test_review_wording_cannot_promote_non_specific_verification(self):
        criterion = "The exact result is visible"
        idea = self.graph.put_node(
            "Idea", {"text": "Ship it", "status": "queued"},
            {"creator": "owner"})
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.mission(criteria=[criterion])
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        verification = self.graph.put_node(
            "Evidence", {"passed": True}, {"creator": "harness"})
        review = self.graph.put_node(
            "Review", {"approve": True, "reviewed_criteria": [criterion]},
            {"creator": "reviewer"})

        trace = project_intent_trace(self.graph, mission.id, {
            "mission_digest": "sha256:mission",
            "events": [{"changed_files": ["agentos/web/work.js"]}],
            "outcome_receipt": {"claims": {
                "verified": {"status": "confirmed",
                             "evidence_refs": [verification.id]},
                "independently_reviewed": {"status": "confirmed",
                                           "evidence_refs": [review.id]},
                "owner_accepted": {"status": "not_recorded",
                                   "evidence_refs": []},
            }},
            "superseded_by": None,
        })

        self.assertEqual(trace["status"], "incomplete")
        self.assertEqual(trace["criteria"][0]["status"],
                     "missing_evidence")
        self.assertIn("No current evidence", trace["criteria"][0]["missing_links"][0])
        self.assertTrue(trace["missing_links"])

    def test_changed_and_superseded_source_are_disclosed_without_narration(self):
        original = self.graph.put_node(
            "Idea", {"text": "Use the original approach", "status": "queued"},
            {"creator": "owner"})
        current = self.graph.put_node(
            "Idea", {"text": "Use the current approach", "status": "queued"},
            {"creator": "owner"})
        self.graph.put_edge(current.id, original.id, "supersedes")
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.mission(
            goal="A materially changed interpretation", criteria=["It works"])
        self.graph.put_edge(conversation.id, original.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")

        trace = project_intent_trace(self.graph, mission.id, {
            "mission_digest": "sha256:mission", "outcome_receipt": {},
            "events": [], "superseded_by": "M-SUCCESSOR",
        })

        self.assertEqual(trace["status"], "superseded")
        delta = trace["interpretation_delta"]
        self.assertEqual(delta["status"], "changed")
        self.assertEqual(delta["source_text"], "Use the original approach")
        self.assertEqual(delta["accepted_goal"],
                         "A materially changed interpretation")
        self.assertEqual(delta["source_revision"], {
            "status": "superseded", "recorded_id": original.id,
            "current_id": current.id,
        })

    def test_brain_authorization_chain_links_the_standing_goal(self):
        goal = self.graph.put_node("Memory", {
            "statement": "Ship it", "tags": ["standing-intent"],
            "scope": {"repo_root": "/repo"},
        }, {"creator": "owner"})
        idea = self.graph.put_node(
            "Idea", {"text": "Ship it", "status": "queued"},
            {"creator": "brain"})
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.mission(goal="Ship it", criteria=["It works"])
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        decision_event = self.graph.put_node("Event", {
            "kind": "operator_brain.decision",
            "standing_intent_id": goal.id,
        }, {"creator": "brain"})
        authorization = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "decision_event_id": decision_event.id,
        }, {"creator": "brain"})
        action = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "submit_idea",
            "status": "success", "result": {"id": idea.id},
        }, {"creator": "brain"})
        self.graph.put_edge(action.id, authorization.id, "derived_from")

        trace = project_intent_trace(self.graph, mission.id, {
            "mission_digest": "sha256:mission", "outcome_receipt": {},
            "events": [], "superseded_by": None,
        })

        self.assertEqual(trace["source_refs"][0]["role"], "standing_goal")
        self.assertEqual(trace["source_refs"][0]["id"], goal.id)
        self.assertEqual(trace["interpretation_delta"]["status"], "unchanged")

    def test_resolve_origin_idea_prefers_the_mission_work_binding(self):
        idea = self.graph.put_node(
            "Idea", {"text": "Ship it", "status": "queued"},
            {"creator": "owner"})
        other_idea = self.graph.put_node(
            "Idea", {"text": "A different idea", "status": "queued"},
            {"creator": "owner"})
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.graph.put_node("Mission", {
            "goal": "Ship it",
            "work_binding": {"work_id": idea.id},
        }, {"creator": "test"})
        self.graph.put_edge(conversation.id, other_idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")

        resolved = resolve_work_origin_idea(self.graph, mission)

        self.assertEqual(resolved.id, idea.id)

    def test_binding_wins_over_conflicting_lineage_and_warns(self):
        bound_idea = self.graph.put_node(
            "Idea", {"text": "Bound work", "status": "queued"},
            {"creator": "owner"})
        other_idea = self.graph.put_node(
            "Idea", {"text": "Other work", "status": "queued"},
            {"creator": "owner"})
        conversation = self.graph.put_node("Conversation", {
            "work_binding": {"work_id": f"idea-{bound_idea.id}"}},
            {"creator": "oracle"})
        mission = self.graph.put_node("Mission", {
            "goal": "Ship it", "success_criteria": [],
            "writable_paths": [], "repository": {},
        }, {"creator": "test"})
        self.graph.put_edge(conversation.id, other_idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")

        with self.assertWarns(WorkMembershipDataHealthWarning) as warning:
            trace = project_intent_trace(self.graph, mission.id, {
                "mission_digest": "sha256:mission", "outcome_receipt": {},
                "events": [], "superseded_by": None,
            })
        self.assertIn(f"Conversation {conversation.id}", str(warning.warning))

        self.assertEqual([ref["id"] for ref in trace["source_refs"]
                          if ref["role"] == "work"], [bound_idea.id])

    def test_resolve_origin_idea_falls_back_to_the_derived_from_edge(self):
        idea = self.graph.put_node(
            "Idea", {"text": "Ship it", "status": "queued"},
            {"creator": "owner"})
        conversation = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "oracle"})
        mission = self.graph.put_node(
            "Mission", {"goal": "Ship it"}, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")

        resolved = resolve_origin_idea(self.graph, mission)

        self.assertEqual(resolved.id, idea.id)


class AlreadySatisfiedRetirementTest(NativeGraphCase):
    """An ALREADY_SATISFIED settlement retires the origin idea it proves
    already delivered, best-effort exactly like the failure-memory writer:
    a planning-active, already-retired, or unresolvable origin records a
    durable note and never strands the transition."""

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()

    def _idea(self, *, status: str = "queued") -> str:
        idea = self.graph.put_node(
            "Idea", {"text": "add the widget", "status": status},
            {"creator": "test"})
        return idea.id

    def _mission(self, idea_id: str | None, *, state: str = "VERIFYING") -> str:
        payload = {"goal": "widget delivered", "engine": "stub",
                   "repository": {}}
        if idea_id is not None:
            payload["work_binding"] = {"work_id": idea_id}
        mission_id = ulid()
        self.mission(mission_id, goal=payload["goal"], payload=payload)
        steps = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"))
        self.advance(mission_id, *steps[:[step[0] for step in steps].index(state) + 1])
        return mission_id

    def _settle_already_satisfied(self, mission_id, blocked):
        """Observe ALREADY_SATISFIED and prove it was exactly one transition."""
        _, version = self.service.reducer.current(mission_id)
        result = self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked=blocked)
        self.assertEqual(result.state, "ALREADY_SATISFIED")
        self.assertEqual(
            self.service.reducer.current(mission_id),
            ("ALREADY_SATISFIED", version + 1))
        return result

    def _skipped_events(self) -> list:
        return [
            node for node in self.graph.nodes_of_type("Event", limit=1000)
            if node.payload.get("kind")
            == "workflow.retire_origin_idea_skipped"
        ]

    def test_already_satisfied_settlement_retires_origin_idea_with_outcome_reason(
        self,
    ) -> None:
        idea_id = self._idea()
        mission_id = self._mission(idea_id)

        self._settle_already_satisfied(
            mission_id, "AGENTOS-NO-CHANGES: already delivered in #42")

        head = self.graph.head_of(idea_id)
        self.assertEqual(head.payload["status"], "retired")
        self.assertIn(mission_id, head.payload["retirement_reason"])
        self.assertIn(
            "already delivered in #42", head.payload["retirement_reason"])

    def test_already_retired_origin_leaves_the_transition_green(self) -> None:
        idea_id = self._idea(status="retired")
        mission_id = self._mission(idea_id)

        self._settle_already_satisfied(mission_id, "AGENTOS-NO-CHANGES: no-op")

        head = self.graph.head_of(idea_id)
        self.assertEqual(head.id, idea_id)
        skipped = self._skipped_events()
        self.assertEqual(skipped[-1].payload["reason"], "idea.already_retired")

    def test_planning_active_origin_leaves_the_transition_green(self) -> None:
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore

        idea_id = self._idea(status="planning")
        mission_id = self._mission(idea_id)
        # A running planning job associated with the Idea.
        jobs = JobStore(self.database, BlobStore(self.root / "blobs"))
        jobs.accept(self.graph.scope, self.graph.project, job_id="job-1",
                    kind="plan", request={"idea_id": idea_id})
        jobs.claim(self.graph.scope, self.graph.project, "job-1", expected_version=0)

        self._settle_already_satisfied(mission_id, "AGENTOS-NO-CHANGES: no-op")

        head = self.graph.head_of(idea_id)
        self.assertEqual(head.payload["status"], "planning")
        skipped = self._skipped_events()
        self.assertEqual(skipped[-1].payload["reason"], "idea.planning_active")

    def test_mission_with_no_resolvable_origin_settles_normally(self) -> None:
        mission_id = self._mission(None)

        self._settle_already_satisfied(mission_id, "AGENTOS-NO-CHANGES: no-op")

        skipped = self._skipped_events()
        self.assertEqual(skipped[-1].payload["reason"], "unresolvable_origin")


if __name__ == "__main__":
    unittest.main()
