"""Externally settled mission truth stays inspectable and append-only."""

import unittest
from unittest import mock
from types import SimpleNamespace

from agentos.brain import OperatorBrain
from agentos.ids import ulid
from agentos.service import ServiceError
from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


#: The workflow steps that bring a new Build to each state.
STEPS = {
    "SPEC_READY": (),
    "APPROVED": (("APPROVED", "approve"),),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
    "RECOVERY_REQUIRED": (("APPROVED", "approve"), ("RECOVERY_REQUIRED", "launch_failed")),
    "DRAFT_READY": (("APPROVED", "approve"), ("RUNNING", "launch"),
                    ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                    ("DRAFT_READY", "delivered")),
    "RECOMPOSE_BLOCKED": (("APPROVED", "approve"), ("RUNNING", "launch"),
                          ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                          ("DRAFT_READY", "delivered"),
                          ("RECOMPOSE_BLOCKED", "verification_failed")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
    "CANCELLED": (("CANCELLED", "cancel"),),
}


class LedgerTruthTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def mission(self, state, *, run=False, payload=None):
        """A Build driven to ``state`` by real transitions, bound to a Run
        when ``run`` is set."""
        body = payload or {"goal": f"{state} mission", "repository": {}}
        run_id = None
        if run:
            run_id = self.graph.put_node("Run", {"engine": "test"},
                                         {"creator": "test"}).id
        mission_id = ulid()
        self.workflow.create(self.scope, self.project, mission_id=mission_id,
                             goal=body["goal"], key=mission_id, mission_payload=body)
        if run:
            self.graph.put_edge(mission_id, run_id, "executed_as")
        for version, (target, trigger) in enumerate(STEPS[state]):
            request = (WorkflowCommand if trigger_kind(trigger) == COMMAND
                       else ObservedEvent)
            self.workflow.apply(self.scope, self.project, request(
                mission_id=mission_id, to_state=target, trigger=trigger,
                expected_version=version, run_id=run_id),
                key=f"{mission_id}:{version}")
        return self.graph.require(mission_id), run_id

    def test_referenced_draft_ready_close_out_and_lineage(self):
        old, _ = self.mission("DRAFT_READY", run=True)
        successor, _ = self.mission("SPEC_READY")
        view = self.service.cancel(
            old.id, superseded_by=f"  {successor.id}  ",
            reason={"tag": "spec_defect", "note": "acceptance gap"})
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["displayed_state"], "SUPERSEDED")
        self.assertEqual(view["superseded_by"], successor.id)
        old_edges = self.graph.neighbors(
            successor.id, edge_type="supersedes", direction="out")
        self.assertEqual([node.id for _, node in old_edges], [old.id])
        self.assertEqual(old_edges[0][0].method, "spec_defect")
        events = [node for _, node in self.graph.neighbors(
            old.id, edge_type="produced", direction="out")
            if node.payload.get("kind") == "workflow.transition"]
        self.assertEqual(events[-1].payload["detail"], {
            "superseded_by": successor.id,
            "close_out": "referenced_supersession",
            "respin_cause": "spec_defect",
            "respin_note": "acceptance gap"})
        summary = next(row for row in self.service.list_missions()
                       if row["mission_id"] == old.id)
        history = next(row for row in self.service.history()["results"]
                       if row["mission_id"] == old.id)
        for projection in (summary, history):
            self.assertEqual(projection["displayed_state"], "SUPERSEDED")
            self.assertEqual(projection["superseded_by"], successor.id)

        canonical_merged, _ = self.mission("MERGED")
        edges_before = self.graph.neighbors(
            successor.id, edge_type="supersedes", direction="out")
        with self.assertRaises(ServiceError) as caught:
            self.service.cancel(
                canonical_merged.id, superseded_by=successor.id,
                reason={"tag": "owner_pivot"})
        self.assertEqual(caught.exception.code, "cancel.state_invalid")
        self.assertEqual(
            self.graph.neighbors(
                successor.id, edge_type="supersedes", direction="out"),
            edges_before,
        )
        self.assertEqual(self.service.show(canonical_merged.id)["state"],
                         "MERGED")

    def test_github_url_is_normalized(self):
        old, _ = self.mission("DRAFT_READY", run=True)
        view = self.service.cancel(
            old.id, superseded_by=" https://github.com/acme/widget/pull/42/ ",
            reason={"tag": "base_moved"})
        self.assertEqual(view["superseded_by"],
                         "https://github.com/acme/widget/pull/42")
        self.assertEqual(self.graph.neighbors(
            old.id, edge_type="supersedes", direction="in"), [])
        event = max(
            (node for _, node in self.graph.neighbors(
                old.id, edge_type="produced", direction="out")
             if node.payload.get("kind") == "workflow.transition"),
            key=lambda node: node.id,
        )
        self.assertEqual(event.payload["detail"]["respin_cause"], "base_moved")

    def respin_chain(self, goal="Ship the widget"):
        """Three same-work Builds, each respun into the next for a spec defect."""
        chain = [self.mission("FAILED", payload={"goal": goal, "repository": {}})[0]]
        for _ in range(2):
            successor, _ = self.mission("SPEC_READY", payload={"goal": goal, "repository": {}})
            self.service.cancel(chain[-1].id, superseded_by=successor.id,
                                reason={"tag": "spec_defect"})
            chain.append(successor)
        return chain

    def test_the_third_same_work_respin_is_refused(self):
        # Churn governor (idea 01KZM4JWJ7): one chain respun 8 times in 17
        # minutes with nothing delivered.
        chain = self.respin_chain()
        latest = chain[-1]
        fourth, _ = self.mission("SPEC_READY", payload={"goal": "ship the widget.", "repository": {}})
        with self.assertRaises(ServiceError) as caught:
            self.service.cancel(latest.id, superseded_by=fourth.id, reason={"tag": "spec_defect"})
        self.assertEqual(caught.exception.code, "respin.chain_limit")
        self.assertEqual(caught.exception.detail["chain"], [node.id for node in reversed(chain)])
        self.assertEqual(self.service.show(latest.id)["state"], "SPEC_READY")
        # The owner can still decide to respin it, and infrastructure respins never count.
        for tag in ("owner_pivot", "environment_defect", "base_moved"):
            with self.subTest(tag=tag):
                self.assertTrue(self.service._respin_successor(fourth.id, latest.id, tag)[1])
        other, _ = self.mission("SPEC_READY", payload={"goal": "Ship the gadget", "repository": {}})
        self.service.cancel(latest.id, superseded_by=other.id, reason={"tag": "spec_defect"})
        self.assertEqual(self.service.show(latest.id)["state"], "CANCELLED")

    def test_a_successor_that_already_supersedes_skips_the_chain_limit(self):
        latest = self.respin_chain()[-1]
        fourth, _ = self.mission("SPEC_READY", payload={"goal": "Ship the widget", "repository": {}})
        self.graph.put_edge(fourth.id, latest.id, "supersedes")
        view = self.service.cancel(latest.id, superseded_by=fourth.id, reason={"tag": "spec_defect"})
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["superseded_by"], fourth.id)
        edges = self.graph.neighbors(fourth.id, edge_type="supersedes", direction="out")
        self.assertEqual([node.id for _, node in edges].count(latest.id), 1)

    def test_a_successor_without_the_edge_still_hits_the_chain_limit(self):
        latest = self.respin_chain()[-1]
        fourth, _ = self.mission("SPEC_READY", payload={"goal": "Ship the widget", "repository": {}})
        with self.assertRaises(ServiceError) as caught:
            self.service.cancel(latest.id, superseded_by=fourth.id, reason={"tag": "spec_defect"})
        self.assertEqual(caught.exception.code, "respin.chain_limit")
        self.assertEqual(self.service.show(latest.id)["state"], "SPEC_READY")

    def test_a_replacement_that_already_descends_is_refused_with_the_direct_successor(self):
        # 2026-11-03: a draft cancelled as superseded by its own descendant
        # made a diamond, and the repair-lineage walk refused the Build.
        old, _ = self.mission("DRAFT_READY", run=True)
        middle, _ = self.mission("SPEC_READY")
        newest, _ = self.mission("SPEC_READY")
        self.graph.put_edge(middle.id, old.id, "supersedes")
        self.graph.put_edge(newest.id, middle.id, "supersedes")
        edges = self.graph.neighbors(newest.id, edge_type="supersedes", direction="out")
        with self.assertRaises(ServiceError) as caught:
            self.service.cancel(old.id, superseded_by=newest.id, reason={"tag": "spec_defect"})
        self.assertEqual(caught.exception.code, "supersession.successor_descends")
        self.assertEqual(caught.exception.detail["through"], [middle.id])
        self.assertEqual(self.graph.neighbors(newest.id, edge_type="supersedes", direction="out"), edges)
        self.assertEqual(self.service.show(old.id)["state"], "DRAFT_READY")
        view = self.service.cancel(old.id, superseded_by=middle.id, reason={"tag": "spec_defect"})
        self.assertEqual(view["state"], "CANCELLED", "the direct successor is accepted")

    def merged_predecessor(self, url="https://github.com/acme/widget/pull/7"):
        merged, run_id = self.mission("MERGED", run=True)
        if url is not None:
            pr = self.graph.put_node("PullRequest", {"url": url}, {"creator": "test"})
            self.graph.put_edge(run_id, pr.id, "delivered_as")
        return merged

    def assert_cycle_refusal(self, call, mission_id, merged, state, detail):
        events = len(self.graph.nodes_of_type("Event", limit=1000))
        edges = self.graph.neighbors(mission_id, edge_type="supersedes", direction="out")
        with self.assertRaises(ServiceError) as caught:
            call(mission_id, superseded_by=merged.id, reason={"tag": "owner_pivot"})
        self.assertEqual(caught.exception.code, "supersession.reference_invalid")
        self.assertEqual(caught.exception.detail, detail)
        self.assertEqual(self.service.show(mission_id)["state"], state)
        self.assertEqual(len(self.graph.nodes_of_type("Event", limit=1000)), events)
        self.assertEqual(self.graph.neighbors(
            mission_id, edge_type="supersedes", direction="out"), edges)
        self.assertEqual(self.graph.neighbors(
            merged.id, edge_type="supersedes", direction="out"), [])

    def test_a_looping_merged_predecessor_refusal_names_its_pull_request(self):
        url = "https://github.com/acme/widget/pull/7"
        expected = lambda merged: {
            "reference": merged.id, "pull_request_url": url,
            "remedy": "retry with the pull request URL as superseded_by"}
        for state, call in (("DRAFT_READY", self.service.cancel),
                            ("FAILED", self.service.close_out_stuck_mission)):
            with self.subTest(state=state):
                build, _ = self.mission(state, run=True)
                merged = self.merged_predecessor(url + "/")
                self.graph.put_edge(build.id, merged.id, "supersedes")
                self.assert_cycle_refusal(call, build.id, merged, state, expected(merged))

        build, _ = self.mission("DRAFT_READY", run=True)
        merged = self.merged_predecessor()
        self.graph.put_edge(build.id, merged.id, "supersedes")
        with self.assertRaises(ServiceError):
            self.service.cancel(build.id, superseded_by=merged.id, reason={"tag": "owner_pivot"})
        view = self.service.cancel(build.id, superseded_by=url, reason={"tag": "owner_pivot"})
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["superseded_by"], url)
        self.assertEqual(self.graph.neighbors(
            build.id, edge_type="supersedes", direction="in"), [])
        self.assertEqual(self.graph.neighbors(
            merged.id, edge_type="supersedes", direction="out"), [])

    def test_other_cycle_refusals_keep_the_normalized_reference(self):
        for label in ("not merged", "merged without pull request", "invalid url"):
            with self.subTest(label=label):
                build, _ = self.mission("DRAFT_READY", run=True)
                if label == "not merged":
                    predecessor, _ = self.mission("FAILED", run=True)
                else:
                    predecessor = self.merged_predecessor(
                        None if label == "merged without pull request"
                        else "https://example.com/acme/widget/pull/7")
                self.graph.put_edge(build.id, predecessor.id, "supersedes")
                self.assert_cycle_refusal(
                    self.service.cancel, build.id, predecessor, "DRAFT_READY", predecessor.id)

    def test_missing_or_invalid_reference_changes_nothing(self):
        for reference, code in (
            (None, "supersession.reference_required"),
            (" ", "supersession.reference_required"),
            ("https://example.com/acme/r/pull/1",
             "supersession.reference_invalid"),
            ("unknown-mission", "supersession.reference_invalid"),
        ):
            with self.subTest(reference=reference):
                mission, _ = self.mission("DRAFT_READY", run=True)
                before = len(self.graph.nodes_of_type("Event", limit=1000))
                with self.assertRaises(ServiceError) as caught:
                    self.service.cancel(
                        mission.id, superseded_by=reference,
                        reason={"tag": "owner_pivot"})
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.service.show(mission.id)["state"],
                                 "DRAFT_READY")
                self.assertEqual(len(self.graph.nodes_of_type(
                    "Event", limit=1000)), before)

    def test_respin_cause_is_closed_and_validated_before_writes(self):
        successor, _ = self.mission("SPEC_READY")
        invalid = [None, "legacy text", {}, {"tag": "unknown"}]
        for reason in invalid:
            with self.subTest(reason=reason):
                mission, _ = self.mission("DRAFT_READY", run=True)
                events_before = len(self.graph.nodes_of_type(
                    "Event", limit=1000))
                edges_before = len(self.graph.neighbors(
                    successor.id, edge_type="supersedes", direction="out"))
                with self.assertRaises(ServiceError) as caught:
                    self.service.cancel(
                        mission.id, superseded_by=successor.id, reason=reason)
                self.assertIn("allowed tags", str(caught.exception))
                self.assertIn("spec_defect", str(caught.exception))
                self.assertEqual(len(self.graph.nodes_of_type(
                    "Event", limit=1000)), events_before)
                self.assertEqual(len(self.graph.neighbors(
                    successor.id, edge_type="supersedes", direction="out")),
                    edges_before)

    def test_every_respin_tag_is_accepted_and_other_requires_note(self):
        tags = (
            "spec_defect", "environment_defect", "base_moved",
            "owner_pivot", "policy_block", "other",
        )
        for tag in tags:
            with self.subTest(tag=tag):
                mission, _ = self.mission("DRAFT_READY", run=True)
                successor, _ = self.mission("SPEC_READY")
                reason = {"tag": tag}
                if tag == "other":
                    reason["note"] = "novel recorded condition"
                self.service.cancel(
                    mission.id, superseded_by=successor.id, reason=reason)
                edge = self.graph.neighbors(
                    successor.id, edge_type="supersedes", direction="out")[-1]
                self.assertEqual(edge[0].method, tag)

        for note in (None, "", "   "):
            with self.subTest(other_note=note):
                mission, _ = self.mission("DRAFT_READY", run=True)
                successor, _ = self.mission("SPEC_READY")
                reason = {"tag": "other"}
                if note is not None:
                    reason["note"] = note
                with self.assertRaises(ServiceError) as caught:
                    self.service.cancel(
                        mission.id, superseded_by=successor.id, reason=reason)
                self.assertEqual(caught.exception.code,
                                 "cancel.respin_note_required")

    def test_respin_contract_covers_each_eligible_lifecycle_lane(self):
        for state in (
                "SPEC_READY", "APPROVED", "DRAFT_READY", "RUNNING",
                "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
            with self.subTest(state=state):
                mission, _ = self.mission(state)
                successor, _ = self.mission("SPEC_READY")
                view = self.service.cancel(
                    mission.id, superseded_by=successor.id,
                    reason={"tag": "policy_block"})
                self.assertEqual(view["state"], "CANCELLED")
                transition = max(
                    (node for _, node in self.graph.neighbors(
                        mission.id, edge_type="produced", direction="out")
                     if node.payload.get("kind") == "workflow.transition"),
                    key=lambda node: node.id,
                )
                self.assertEqual(
                    transition.payload["detail"]["respin_cause"],
                    "policy_block")
                lineage = self.graph.neighbors(
                    successor.id, edge_type="supersedes", direction="out")
                self.assertEqual(lineage[-1][0].method, "policy_block")

    def test_ordinary_cancel_is_compatible(self):
        mission, _ = self.mission("SPEC_READY")
        view = self.service.cancel(mission.id, reason="no longer needed")
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["displayed_state"], "CANCELLED")
        self.assertIsNone(view["superseded_by"])

    def test_invalid_transition_event_does_not_project_superseded(self):
        mission, _ = self.mission("CANCELLED")
        event = self.graph.put_node(
            "Event",
            {
                "kind": "workflow.transition",
                "prior_state": "SPEC_READY",
                "state": "CANCELLED",
                "trigger": "merge_finalized",
                "detail": {"superseded_by": "fabricated-successor"},
            },
            {"creator": "test"},
        )
        self.graph.put_edge(mission.id, event.id, "produced")

        view = self.service.show(mission.id)
        self.assertEqual(view["displayed_state"], "CANCELLED")
        self.assertIsNone(view["superseded_by"])

    def test_canonical_merged_and_referenced_superseded_share_finished_projections(self):
        canonical, _ = self.mission("MERGED")
        transition = self.graph.put_node(
            "Event",
            {
                "kind": "workflow.transition",
                "prior_state": "DRAFT_READY",
                "state": "MERGED",
                "trigger": "merge_finalized",
            },
            {"creator": "test"},
        )
        self.graph.put_edge(canonical.id, transition.id, "produced")
        decision = self.graph.put_node(
            "Decision",
            {"title": "Approve merged mission", "options": ["approve"]},
            {"creator": "test"},
        )
        self.graph.put_edge(decision.id, canonical.id, "decides")
        # Post-epoch, "merged" is canonical MERGED state alone (#418 retired
        # the legacy merge-Receipt scan); a referenced supersession is the
        # current shape for a finished-but-not-merged mission.
        predecessor, _ = self.mission("DRAFT_READY", run=True)
        self.service.cancel(
            predecessor.id, superseded_by=canonical.id,
            reason={"tag": "owner_pivot"})

        summaries = {
            row["mission_id"]: row for row in self.service.list_missions()
        }
        history = {
            row["mission_id"]: row
            for row in self.service.history(limit=200)["results"]
        }
        for mission_id in (canonical.id, predecessor.id):
            self.assertEqual(summaries[mission_id]["admission"]["status"],
                             "inactive")
            self.assertEqual(summaries[mission_id]["admission"]["kind"],
                             "terminal")

        detail = self.service.show(canonical.id)
        self.assertEqual(detail["displayed_state"], "MERGED")
        self.assertTrue(detail["merged"])
        self.assertEqual(history[canonical.id]["displayed_state"], "MERGED")

        detail = self.service.show(predecessor.id)
        self.assertEqual(detail["displayed_state"], "SUPERSEDED")
        self.assertFalse(detail["merged"])
        self.assertEqual(detail["superseded_by"], canonical.id)
        self.assertEqual(
            history[predecessor.id]["displayed_state"], "SUPERSEDED")

        totals = self.service.scoreboard()["totals"]
        self.assertEqual(totals["missions"], 2)
        self.assertEqual(totals["merged"], 1)
        self.assertEqual(totals["active"], 0)
        self.assertEqual(totals["cancelled"], 1)
        self.assertIsNone(
            self.service.recovery_hint(canonical.id)["recommended_action"])
        self.assertIn(
            "Mission ended merged; the reason is unknown.",
            [item["text"] for item in self.service.show(canonical.id)["story"]],
        )
        page = self.service.mission_summary_page(
            limit=10, include_closed_without_merge=True)
        canonical_summary = next(
            row for row in page["missions"]
            if row["mission_id"] == canonical.id)
        self.assertFalse(canonical_summary["closed_without_merge"])
        self.assertNotIn(
            decision.id,
            {item["decision_id"] for item in self.service.open_decisions()},
        )
        self.assertEqual(
            self.graph.neighbors(
                decision.id, edge_type="answers", direction="in"),
            [],
        )
        self.service.reconcile_supersession_cleanup()
        self.assertEqual(
            len(self.graph.neighbors(
                decision.id, edge_type="answers", direction="in")),
            1,
        )

    def test_brain_runner_goes_idle_after_observing_canonical_merged(self):
        # Post board-wide widening (#567), a runner whose only mission is
        # settled goes IDLE awaiting new work; the single-intent "terminal"
        # stop was the Phase-1a contract.
        brain = object.__new__(OperatorBrain)
        brain.service = SimpleNamespace(
            list_missions=lambda: [{"state": "MERGED"}])
        brain.sense = mock.Mock(return_value=({}, "stable"))
        brain.step = mock.Mock(return_value={"status": "acted"})
        brain.role = "operator"
        brain.progress_digest = mock.Mock(return_value="stable")
        brain._record_continuation = mock.Mock()
        brain._active_intent_node = mock.Mock(return_value=None)

        result = brain.run_progress_turn(observed_progress="stable")

        self.assertEqual(result["status"], "acted")
        self.assertEqual(result["progress"]["continuation"], "settled")
        self.assertNotIn("_continue", result)
        self.assertEqual(brain.step.call_count, 1)

    def test_every_surface_shares_exact_append_aware_settlement(self):
        # Post-epoch, canonical MERGED state is the sole source of "merged"
        # truth (#418 retired the legacy merge-Receipt scan; no cache to pad
        # against here). "buried" and "revised" cover the two referenced-
        # supersession routes (public API vs internal _command); "pending"
        # demonstrates that a late-arriving merge Receipt on an already-
        # CANCELLED mission does NOT resurrect its display to MERGED.
        buried, _ = self.mission("DRAFT_READY", run=True)
        self.service.cancel(
            buried.id, superseded_by="https://github.com/acme/r/pull/9",
            reason={"tag": "base_moved"})

        revised, _ = self.mission("SPEC_READY")
        successor, _ = self.mission("SPEC_READY")
        self.service._command(
            revised.id, "CANCELLED", trigger="cancel",
            cursor=self.service._cursor_for(
                revised.id, self.service._mission_row(revised.id)),
            detail={"superseded_by": successor.id,
                    "close_out": "referenced_supersession"},
        )

        pending, pending_run = self.mission("CANCELLED", run=True)
        before = self.service.show(pending.id)
        self.assertFalse(before["merged"])
        self.assertEqual(before["displayed_state"], "CANCELLED")
        self.graph.put_node(
            "Receipt", {"effect": "merge", "run": pending_run,
                        "sha": "b" * 40}, {"creator": "test"})

        summaries = {
            row["mission_id"]: row for row in self.service.list_missions()}
        history = {
            row["mission_id"]: row
            for row in self.service.history(limit=200)["results"]}
        scoreboard = self.service.scoreboard()

        for mission_id, expected_ref in (
            (buried.id, "https://github.com/acme/r/pull/9"),
            (revised.id, successor.id),
        ):
            detail = self.service.show(mission_id)
            for projection in (summaries[mission_id], detail,
                               history[mission_id]):
                self.assertEqual(projection["displayed_state"], "SUPERSEDED")
                self.assertEqual(projection["superseded_by"], expected_ref)
                self.assertFalse(projection["merged"])

        for projection in (
            summaries[pending.id], self.service.show(pending.id),
            history[pending.id],
        ):
            self.assertEqual(projection["displayed_state"], "CANCELLED")
            self.assertFalse(projection["merged"])

        self.assertEqual(scoreboard["totals"]["merged"], 0)
        self.assertEqual(scoreboard["totals"]["cancelled"], 3)


if __name__ == "__main__":
    unittest.main()
