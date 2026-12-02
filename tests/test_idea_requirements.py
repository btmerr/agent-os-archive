"""An Idea closes only when every requirement it recorded is delivered."""

import json
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import decision_packet, idea_requirements, spec_gate
from tests.factories import NativeGraphCase
from agentos.idea_settlement import queue_follow_up, requeue_open_requirements
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleError

REQUIREMENTS = [
    {"id": "R1", "text": "The command lists every open item"},
    {"id": "R2", "text": "The web page shows the same list"},
    {"id": "R3", "text": "The phone app shows the same list"},
]


class RequirementsShapeTest(unittest.TestCase):
    def test_a_plain_string_list_is_numbered(self):
        self.assertEqual(idea_requirements.coerce(["first", " second "]), [
            {"id": "R1", "text": "first"}, {"id": "R2", "text": "second"}])

    def test_malformed_lists_fail_closed(self):
        for value, code in (
                ([], "requirements.invalid"),
                ([{"id": "R1"}], "requirements.invalid"),
                ([{"id": "1", "text": "x"}], "requirements.id_invalid"),
                ([{"id": "R1", "text": "x"}, {"id": "R1", "text": "y"}], "requirements.id_invalid"),
                ([{"id": "R1", "text": "  "}], "requirements.text_invalid")):
            with self.subTest(value=value):
                with self.assertRaises(idea_requirements.RequirementsError) as caught:
                    idea_requirements.normalize(value)
                self.assertEqual(caught.exception.code, code)

    def test_absent_requirements_stay_absent(self):
        self.assertIsNone(idea_requirements.coerce(None))
        self.assertEqual(idea_requirements.ledger({"text": "legacy"}), ([], []))

    def test_the_planner_parses_requirements_and_rejects_bad_covers(self):
        turn = {"kind": "proposal", "text": "plan", "sense": None, "follow_ups": None,
                "requirements": ["lists items", "shows items"],
                "mission": {"goal": "list items", "covers": ["R1"]}}
        parsed = Planner._parse(None, json.dumps(turn))
        self.assertEqual([item["id"] for item in parsed["requirements"]], ["R1", "R2"])
        turn["mission"]["covers"] = "R1"
        with self.assertRaises(OracleError) as caught:
            Planner._parse(None, json.dumps(turn))
        self.assertEqual(caught.exception.code, "oracle.turn_shape_invalid")


PARTS = [{"id": "R4", "text": "Part of R2: the web page lists the open items"},
         {"id": "R5", "text": "Part of R2: the web page refreshes when an item closes"}]


class RequirementSplitTest(unittest.TestCase):
    """2026-11-09: a 15-module requirement could not fit a 6-file mission."""

    def setUp(self):
        self.fixed = idea_requirements.idea_fields(
            {"requirements": REQUIREMENTS, "delivered_requirements": ["R1"]})

    def problems(self, requirements, covers=("R4",)):
        parsed = {"requirements": requirements, "mission": {"covers": list(covers)}}
        mission = {**idea_requirements.mission_fields(self.fixed, parsed), "covers": list(covers)}
        return idea_requirements.structural_problems(self.fixed, parsed, mission)

    def test_a_planner_splits_one_open_requirement_into_parts(self):
        fields = idea_requirements.conversation_fields(self.fixed, {"requirements": REQUIREMENTS + PARTS})
        self.assertEqual(fields["requirements"], REQUIREMENTS + PARTS)
        self.assertEqual(fields["deferred_requirements"],
                         [{"id": "R2", "reason": "split into R4, R5", "by": "planner"}])
        self.assertTrue(fields["requirements_fixed"])
        self.assertEqual(idea_requirements.remaining(fields), ["R3", "R4", "R5"])
        self.assertEqual(self.problems(REQUIREMENTS + PARTS), [])
        self.assertTrue(self.problems(REQUIREMENTS + PARTS, covers=("R2",)), "the split one is no longer open")

    def test_a_split_that_breaks_the_rule_is_named_and_changes_nothing(self):
        changed = [dict(REQUIREMENTS[0], text="something smaller"), *REQUIREMENTS[1:]]
        cases = {
            "requirements.split_changes_recorded": changed + PARTS,
            "requirements.split_not_open": REQUIREMENTS + [dict(item, text=item["text"].replace("R2", "R1"))
                                                           for item in PARTS],
            "requirements.split_part_count": REQUIREMENTS + PARTS[:1],
            "requirements.split_parts_unlabelled": REQUIREMENTS + [PARTS[0], dict(PARTS[1], text="refresh it")],
            "requirements.split_ids": REQUIREMENTS + [dict(item, id=f"R{int(item['id'][1:]) + 1}")
                                                      for item in PARTS],
        }
        for code, requirements in cases.items():
            with self.subTest(code):
                problems = self.problems(requirements)
                self.assertEqual(len(problems), 1)
                self.assertIn(code, problems[0])
                kept = idea_requirements.conversation_fields(self.fixed, {"requirements": requirements})
                self.assertEqual(kept["requirements"], REQUIREMENTS)
                self.assertNotIn("deferred_requirements", kept)
        two_targets = [PARTS[0], {"id": "R5", "text": "Part of R3: the phone app lists them"}]
        self.assertIn("requirements.split_parts_unlabelled", self.problems(REQUIREMENTS + two_targets)[0])

    def test_a_list_no_longer_than_the_recorded_one_is_not_a_split(self):
        self.assertIsNone(idea_requirements.split(self.fixed, REQUIREMENTS))
        self.assertIsNone(idea_requirements.split(self.fixed, None))
        self.assertEqual(self.problems(REQUIREMENTS, covers=("R2",)), [])

    def test_the_prompt_offers_the_split_instead_of_a_question(self):
        block = idea_requirements.prompt_block(REQUIREMENTS, ["R1"])
        self.assertIn('"Part of Rk:"', block)
        self.assertIn("split it instead of asking", block)


class AlreadySatisfiedTest(unittest.TestCase):
    def _advance(self, text, payload):
        conversation = SimpleNamespace(id="conversation", payload=payload)
        idea = SimpleNamespace(id="idea")
        return Planner._advance(SimpleNamespace(), conversation,
                                {"kind": "already_satisfied", "text": text}, idea=idea)

    def test_open_requirements_need_named_evidence(self):
        payload = {"requirements": REQUIREMENTS, "delivered_requirements": ["R1"],
                   "requirements_fixed": True}
        with self.assertRaises(OracleError) as caught:
            self._advance("R2 is done in src/items_page.py", payload)
        self.assertEqual(caught.exception.code, "oracle.proposal_incomplete")
        self.assertIn("not named: R3", str(caught.exception.detail))
        result = self._advance("R2: src/items_page.py; R3: apps/ios/Items.swift", payload)
        self.assertEqual(result["state"], "ALREADY_SATISFIED")

    def test_an_idea_without_requirements_keeps_the_old_claim(self):
        self.assertEqual(self._advance("done on main", {})["state"], "ALREADY_SATISFIED")


class StructuralProblemsTest(unittest.TestCase):
    def test_a_queued_ideas_first_proposal_must_record_its_scope(self):
        bound = {"work_binding": {"work_id": "idea-x"}}
        problems = idea_requirements.structural_problems(
            bound, {"proposal_source": "model"}, {"goal": "x"})
        self.assertIn("record the idea's complete scope in requirements", problems[0])
        self.assertEqual(idea_requirements.structural_problems(
            {}, {"proposal_source": "model"}, {"goal": "x"}), [])
        self.assertEqual(idea_requirements.structural_problems(
            bound, {}, {"goal": "owner spec"}), [])

    def test_coverage_is_checked_in_every_repository(self):
        problems = idea_requirements.structural_problems(
            {}, {}, {"requirements": REQUIREMENTS, "covers": ["R9"]})
        self.assertEqual(problems, ["mission.covers names unknown requirements R9"])
        self.assertIsNone(idea_requirements.coerce([]))


class ConversationLedgerTest(unittest.TestCase):
    def test_a_first_plan_records_and_may_refine_its_requirements(self):
        first = idea_requirements.conversation_fields({}, {"requirements": REQUIREMENTS[:2]})
        self.assertEqual(first, {"requirements": REQUIREMENTS[:2]})
        revised = idea_requirements.conversation_fields(first, {"requirements": REQUIREMENTS})
        self.assertEqual(revised, {"requirements": REQUIREMENTS})
        kept = idea_requirements.conversation_fields(revised, {"requirements": None})
        self.assertEqual(kept, {"requirements": REQUIREMENTS})

    def test_a_partly_delivered_idea_keeps_its_fixed_list(self):
        fixed = idea_requirements.idea_fields(
            {"requirements": REQUIREMENTS, "delivered_requirements": ["R1"]})
        self.assertEqual(fixed, {"requirements": REQUIREMENTS,
                                 "delivered_requirements": ["R1"], "requirements_fixed": True})
        rewritten = idea_requirements.conversation_fields(
            fixed, {"requirements": [{"id": "R1", "text": "something smaller"}]})
        self.assertEqual(rewritten["requirements"], REQUIREMENTS)
        self.assertEqual(idea_requirements.mission_fields(fixed, {}), {
            "requirements": REQUIREMENTS, "delivered_requirements": ["R1"]})

    def test_the_prompt_marks_delivered_and_open_requirements(self):
        block = idea_requirements.prompt_block(REQUIREMENTS, ["R1"])
        self.assertIn("R1 [delivered]: The command lists every open item", block)
        self.assertIn("R3 [open]: The phone app shows the same list", block)
        self.assertIn("mission.covers lists only open ids", block)


class CoverageReadinessTest(unittest.TestCase):
    def _payload(self, **extra):
        return {
            "goal": "list items", "writable_paths": ["src/items.py"],
            "verification_commands": [], "success_criteria": ["the command lists items"],
            "limits": {"max_files": 4, "max_diff_lines": 200},
            "repository": {"root": "", "base_commit": ""}, **extra,
        }

    def _check(self, payload):
        verdict = spec_gate.evaluate(payload, mission_id="current", graph=None,
                                     preflight_findings=[])
        found = [check for check in verdict["checks"] if check["id"] == "requirements_coverage"]
        return verdict, found

    def test_a_mission_without_requirements_is_not_judged(self):
        _, found = self._check(self._payload())
        self.assertEqual(found, [])

    def test_a_mission_must_name_open_requirements_it_delivers(self):
        for covers, fragment in ((None, "set mission.covers"),
                                 (["R9"], "unknown requirements R9"),
                                 (["R1"], "already delivered or deferred: R1")):
            with self.subTest(covers=covers):
                payload = self._payload(requirements=REQUIREMENTS,
                                        delivered_requirements=["R1"],
                                        **({"covers": covers} if covers else {}))
                verdict, [check] = self._check(payload)
                self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
                self.assertIn(fragment, check["remedy"])
                self.assertFalse(verdict["ready"])
                self.assertIn(check, [item for item in verdict["checks"]
                                      if item["severity"] == "blocking"])

    def test_covering_open_requirements_passes(self):
        verdict, found = self._check(self._payload(
            requirements=REQUIREMENTS, delivered_requirements=["R1"], covers=["R2"]))
        self.assertEqual(found, [])
        self.assertNotEqual(verdict["selected_correction"], "requirements_coverage")


class ApprovalPacketTest(unittest.TestCase):
    def test_the_card_shows_the_whole_scope_and_this_builds_share(self):
        section = decision_packet.requirements_section({
            "requirements": REQUIREMENTS, "delivered_requirements": ["R1"], "covers": ["R2"]})
        self.assertEqual([(row["id"], row["status"]) for row in section["rows"]],
                         [("R1", "delivered"), ("R2", "this_build"), ("R3", "open")])
        self.assertEqual(section["remaining_after"], ["R3"])
        self.assertIsNone(decision_packet.requirements_section({"goal": "legacy"}))


class CloseOutTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.rows = {}
        self.queue = self.make_idea_queue(mission_row=self.rows.get)
        self.events = []
        self.service = SimpleNamespace(
            graph=self.graph, idea_queue=self.queue, _mission_row=self.rows.get,
            _event=lambda mission, kind, detail: self.events.append((mission, kind, detail)),
            _close_project=lambda idea_id: None)
        self.origin = self.queue.queue("Build the item list everywhere", "/repo", "owner")

    def _merged(self, idea_id, payload):
        conversation = self.graph.put_node("Conversation", {}, {"creator": "test"})
        mission = self.graph.put_node("Mission", payload, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea_id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.rows[mission.id] = {"state": "MERGED"}
        return mission

    def _head(self):
        return self.queue.lifecycle(self.origin["id"])[1]

    def test_a_caller_can_fix_the_scope_when_queueing(self):
        queued = self.queue.queue("Ship the list", "/repo", "owner",
                                  requirements=["lists items", "shows items"])
        self.assertEqual(queued["payload"]["requirements"], [
            {"id": "R1", "text": "lists items"}, {"id": "R2", "text": "shows items"}])
        self.assertEqual(idea_requirements.idea_fields(queued["payload"])["requirements_fixed"], True)
        with self.assertRaises(Exception) as caught:
            self.queue.queue("Ship the list", "/repo", "owner", requirements=[{"id": "X"}])
        self.assertEqual(getattr(caught.exception, "code", None), "idea.requirements_invalid")

    def test_deferring_is_visible_and_the_last_open_one_retires_the_idea(self):
        queued = self.queue.queue("Ship the list", "/repo", "owner",
                                  requirements=["lists items", "shows items"])
        first = self.queue.defer_requirements(queued["id"], ["R2"], "needs a phone", "brain")
        self.assertEqual((first["retired"], first["open"]), (False, ["R1"]))
        head = self.queue.lifecycle(queued["id"])[1]
        self.assertEqual(head.payload["deferred_requirements"],
                         [{"id": "R2", "reason": "needs a phone", "by": "brain"}])
        self.assertIn("R2 [deferred]", idea_requirements.prompt_block(
            head.payload["requirements"], [], ["R2"]))
        with self.assertRaises(Exception) as caught:
            self.queue.defer_requirements(head.id, ["R2"], "again", "brain")
        self.assertEqual(getattr(caught.exception, "code", None), "idea.requirements_invalid")
        last = self.queue.defer_requirements(head.id, ["R1"], "out of scope", "brain")
        self.assertTrue(last["retired"])
        retired = self.queue.lifecycle(queued["id"])[1]
        self.assertEqual(retired.payload["status"], "retired")
        # Nothing was delivered, so the reason never reads as a delivery.
        self.assertTrue(retired.payload["retirement_reason"].startswith(
            "Closed: every requirement deferred: R1 (out of scope), R2 (needs a phone)"))

    def test_a_deferred_requirement_cannot_be_covered_or_hold_the_idea_open(self):
        payload = {"requirements": REQUIREMENTS, "delivered_requirements": ["R1"],
                   "deferred_requirements": [{"id": "R3", "reason": "later", "by": "brain"}]}
        self.assertEqual(idea_requirements.remaining(payload), ["R2"])
        verdict = idea_requirements.readiness({**payload, "covers": ["R3"]})
        self.assertIn("already delivered or deferred: R3", verdict["remedy"])
        state = idea_requirements.close_out_state({**payload, "covers": ["R2"]}, {})
        self.assertEqual((state["open"], [item["id"] for item in state["deferred"]]), ([], ["R3"]))

    def test_close_out_is_idempotent_and_releases_the_old_conversation(self):
        mission = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        origin = self.graph.require(self.origin["id"])
        first = requeue_open_requirements(self.service, mission, origin)
        again = requeue_open_requirements(self.service, mission, origin)
        self.assertEqual(again["requeued_id"], first["requeued_id"])
        requeued = [node for node in self.graph.iter_type("Idea")
                    if node.payload.get("delivery_source_mission") == mission.id]
        self.assertEqual(len(requeued), 1)
        _, _, ids = self.queue.lifecycle(self.origin["id"])
        self.assertEqual(self.queue.current_conversations(ids), [])
        head = self._head()
        revised, _ = self.queue.append_revision(
            head.id, expected_digest=head.digest, payload={**head.payload, "text": "Edited"})
        self.assertIsNotNone(revised)

    def test_a_skipped_close_out_is_recovered_by_the_next_merge(self):
        # R1 merged but its close-out never ran; the next merge still counts it.
        self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        second = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R2"]})
        result = requeue_open_requirements(self.service, second, self.graph.require(self.origin["id"]))
        self.assertEqual(result["open"], ["R3"])
        self.assertEqual(self._head().payload["delivered_requirements"], ["R1", "R2"])

    def test_a_merge_skipped_while_a_sibling_was_active_is_closed_out_when_it_ends(self):
        # 2026-11-07: a merge's close-out was skipped (idea.mission_active) while a
        # re-issue was active; the re-issue was cancelled and R1 stayed open.
        from agentos.idea_settlement import _recover_merged_close_out
        merged = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        cancelled = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        self.rows[cancelled.id] = {"state": "CANCELLED"}
        closed = []
        origin = self.graph.require(self.origin["id"])

        def close_out(mission_id, evidence, terminal_state):
            closed.append((mission_id, terminal_state))
            return requeue_open_requirements(self.service, self.graph.require(mission_id), origin)

        self.service._retire_origin_idea = close_out
        _recover_merged_close_out(self.service, cancelled.id)
        self.assertEqual(closed, [(merged.id, "MERGED")])
        self.assertEqual(self._head().payload["delivered_requirements"], ["R1"])
        # Once recorded, a later ending sibling closes nothing out again.
        _recover_merged_close_out(self.service, cancelled.id)
        self.assertEqual(len(closed), 1)

    def test_a_merge_is_recorded_when_a_sibling_ends_without_settling_the_idea(self):
        # E20 R2, 2026-11-08: R1 merged while a re-plan was active, and the
        # re-plan was cancelled with a planning reply still open, so the cancel
        # settled nothing. R1 stayed open and the Idea stayed "planning".
        from agentos.idea_settlement import settle_terminal_idea
        self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        head = self._head()
        planning = self.graph.put_node("Idea", {**dict(head.payload), "status": "planning"},
                                       {"creator": "test"})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        cancelled = self._merged(planning.id, {"requirements": REQUIREMENTS, "covers": ["R1"]})
        self.rows[cancelled.id] = {"state": "CANCELLED", "blocked_reason": None}
        reply = self.graph.put_node("Conversation", {}, {"creator": "test"})
        self.graph.put_edge(reply.id, planning.id, "derived_from")
        origin = self.graph.require(self.origin["id"])
        self.service._retire_origin_idea = lambda mission_id, evidence, terminal_state: (
            requeue_open_requirements(self.service, self.graph.require(mission_id), origin))
        self.assertIsNone(settle_terminal_idea(self.service, cancelled.id))
        head = self._head()
        self.assertEqual((head.payload["status"], head.payload["delivered_requirements"],
                          head.payload["open_requirements"]), ("queued", ["R1"], ["R2", "R3"]))

    def _claimed(self):
        head = self._head()
        planning = self.graph.put_node("Idea", {**dict(head.payload), "status": "planning"},
                                       {"creator": "test"})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        return planning

    def test_a_skipped_close_out_is_recovered_from_the_idea_left_in_planning(self):
        # 2026-11-10: six merged Builds left their Ideas in planning. The sibling
        # that held each merge's close-out ended without the recovery running.
        from agentos.idea_settlement import recover_stranded_close_outs
        self.origin = self.queue.queue("Ship the list", "/repo", "owner",
                                       requirements=["lists items", "shows items", "sorts items"])
        merged = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        sibling = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        self.rows[sibling.id] = {"state": "VERIFYING"}
        planning = self._claimed()
        origin = self.graph.require(self.origin["id"])
        self.service._retire_origin_idea = lambda mission_id, evidence, terminal_state: (
            requeue_open_requirements(self.service, self.graph.require(mission_id), origin))
        # A live Build still holds the Idea.
        self.assertEqual(recover_stranded_close_outs(self.service, [planning]), [])
        self.assertEqual(self._head().id, planning.id)
        self.rows[sibling.id] = {"state": "CANCELLED"}
        [found] = recover_stranded_close_outs(self.service, [planning])
        self.assertEqual((found["mission"], found["open"]), (merged.id, ["R2", "R3"]))
        head = self._head()
        self.assertEqual((head.payload["status"], head.payload["delivered_requirements"]), ("queued", ["R1"]))
        self.assertEqual(recover_stranded_close_outs(self.service, [planning]), [])

    def test_a_merged_idea_without_requirements_is_closed_from_planning(self):
        from agentos.idea_settlement import recover_stranded_close_outs
        merged = self._merged(self.origin["id"], {"goal": "ship it"})
        planning = self._claimed()
        closed = []

        def close_out(mission_id, evidence, terminal_state):
            closed.append(mission_id)
            retired = self.queue.retire(self.origin["id"], "merged", actor="agentos")
            return {"retired": True, "idea_id": self.origin["id"], "retired_id": retired["id"]}

        self.service._retire_origin_idea = close_out
        [found] = recover_stranded_close_outs(self.service, [planning])
        self.assertEqual((closed, found["idea"]), ([merged.id], planning.id))
        self.assertEqual(self._head().payload["status"], "retired")
        # An Idea in planning with no merged Build is left alone.
        other = self.queue.queue("Something else", "/repo", "owner")
        waiting = self.graph.put_node("Idea", {**dict(self.graph.require(other["id"]).payload),
                                               "status": "planning"}, {"creator": "test"})
        self.graph.put_edge(waiting.id, other["id"], "supersedes")
        self.assertEqual(recover_stranded_close_outs(self.service, [waiting]), [])
        self.assertEqual(closed, [merged.id])

    def test_an_idea_whose_builds_all_ended_unmerged_returns_to_the_queue(self):
        from agentos.idea_settlement import recover_stranded_close_outs
        older = self._merged(self.origin["id"], {"goal": "first try"})
        newer = self._merged(self.origin["id"], {"goal": "second try"})
        self.rows[older.id] = {"state": "CANCELLED", "blocked_reason": "closed"}
        self.rows[newer.id] = {"state": "VERIFYING"}
        planning = self._claimed()
        self.queue._recovery_check = lambda mission_id: True
        self.assertEqual(recover_stranded_close_outs(self.service, [planning]), [], "a live Build holds it")
        self.rows[newer.id] = {"state": "FAILED", "blocked_reason": "verification failed"}
        [found] = recover_stranded_close_outs(self.service, [planning])
        self.assertEqual((found["idea"], found["mission"]), (planning.id, max(older.id, newer.id)))
        self.assertEqual(self._head().payload["status"], "queued")
        self.assertEqual(recover_stranded_close_outs(self.service, [planning]), [])

    def test_the_last_piece_writes_the_final_ledger_before_retirement(self):
        mission = self._merged(self.origin["id"], {"requirements": REQUIREMENTS,
                                                    "covers": ["R1", "R2", "R3"]})
        result = requeue_open_requirements(
            self.service, mission, self.graph.require(self.origin["id"]))
        head = self._head()
        self.assertEqual((result["retired"], result["retired_id"]), (True, head.id))
        self.assertEqual(head.payload["status"], "retired")
        self.assertEqual((head.payload["delivered_requirements"], head.payload["open_requirements"]),
                         (["R1", "R2", "R3"], []))
        self.assertIn("All 3 requirements delivered", head.payload["delivery_note"])
        self.assertEqual(head.payload["retirement_reason"],
                         f"mission {mission.id} reached MERGED: all 3 requirements delivered")

    def test_grooming_never_retires_an_idea_with_open_requirements(self):
        from agentos.service import MissionService
        queued = self.queue.queue("Ship the list", "/repo", "owner", requirements=["lists"])
        # Keep this service-double test on its queue guard, with a real native transaction.
        fake = SimpleNamespace(graph=SimpleNamespace(transaction=self.graph.transaction),
                               idea_queue=self.queue,
                               retire_idea=lambda *args, **kwargs: self.fail("retired"))
        self.assertFalse(MissionService._groom_retire_if_actionable(fake, queued["id"], "matched"))

    def test_a_legacy_mission_retires_as_before(self):
        mission = self._merged(self.origin["id"], {"goal": "everything"})
        self.assertIsNone(requeue_open_requirements(
            self.service, mission, self.graph.require(self.origin["id"])))

    def test_a_first_piece_returns_the_idea_to_the_queue_with_open_requirements(self):
        mission = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        result = requeue_open_requirements(
            self.service, mission, self.graph.require(self.origin["id"]))
        self.assertEqual((result["requeued"], result["open"]), (True, ["R2", "R3"]))
        head = self._head()
        self.assertEqual(head.id, result["requeued_id"])
        self.assertEqual(head.payload["status"], "queued")
        self.assertEqual(head.payload["requirements"], REQUIREMENTS)
        self.assertEqual(head.payload["delivered_requirements"], ["R1"])
        self.assertEqual(head.payload["open_requirements"], ["R2", "R3"])
        self.assertIn("1 of 3 requirements delivered", head.payload["delivery_note"])
        self.assertEqual([item["idea_id"] for item in self.queue.queued()], [head.id])
        self.assertEqual(self.events[-1][1], "workflow.origin_idea_requeued")
        self.assertIsNone(queue_follow_up(self.service, mission.id))

    def test_split_parts_hold_the_idea_open_until_each_one_is_delivered(self):
        split_ledger = idea_requirements.mission_fields(
            idea_requirements.idea_fields({"requirements": REQUIREMENTS}), {"requirements": REQUIREMENTS + PARTS})
        first = self._merged(self.origin["id"], {**split_ledger, "covers": ["R1", "R4"]})
        result = requeue_open_requirements(self.service, first, self.graph.require(self.origin["id"]))
        self.assertEqual(result["open"], ["R3", "R5"])
        head = self._head()
        self.assertEqual(head.payload["requirements"], REQUIREMENTS + PARTS)
        self.assertEqual([item["id"] for item in head.payload["deferred_requirements"]], ["R2"])
        refixed = idea_requirements.idea_fields(head.payload)
        self.assertEqual(idea_requirements.remaining(refixed), ["R3", "R5"])
        second = self._merged(head.id, {**idea_requirements.mission_fields(refixed, {}), "covers": ["R3", "R5"]})
        self.assertTrue(requeue_open_requirements(self.service, second, head)["retired"])

    def test_the_last_open_requirements_let_the_idea_retire(self):
        first = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        requeue_open_requirements(self.service, first, self.graph.require(self.origin["id"]))
        head = self._head()
        second = self._merged(head.id, {
            "requirements": REQUIREMENTS, "delivered_requirements": ["R1"],
            "covers": ["R2", "R3"]})
        result = requeue_open_requirements(self.service, second, head)
        self.assertTrue(result["retired"])
        self.assertEqual(self._head().payload["status"], "retired")
        again = requeue_open_requirements(self.service, second, head)
        self.assertTrue(again["duplicate"])

    def test_a_failed_piece_never_retires_an_idea_with_open_requirements(self):
        first = self._merged(self.origin["id"], {"requirements": REQUIREMENTS, "covers": ["R1"]})
        requeue_open_requirements(self.service, first, self.graph.require(self.origin["id"]))
        head = self._head()
        planning = self.graph.put_node("Idea", {**dict(head.payload), "status": "planning"},
                                       {"creator": "test"})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        failed = self._merged(planning.id, {"requirements": REQUIREMENTS, "covers": ["R2"]})
        self.rows[failed.id] = {"state": "FAILED", "run_id": None, "version": 3,
                                "blocked_reason": "command_failed"}
        lifecycle = self.queue.lifecycle(planning.id)
        with mock.patch.object(self.queue, "_settlement_ready", return_value=lifecycle), \
                mock.patch.object(self.queue, "_supersession",
                                  return_value=("merged", first.id)) as supersession:
            result = self.queue._settle_current(
                failed.id, planning.id, expected_state="FAILED", expected_head=planning.id,
                expected_digest=planning.digest, blocked_reason="command_failed")
        supersession.assert_not_called()
        self.assertEqual(result["settled"], "queued")
        requeued = self._head()
        self.assertEqual(requeued.payload["status"], "queued")
        self.assertEqual(requeued.payload["open_requirements"], ["R2", "R3"])


if __name__ == "__main__":
    unittest.main()
