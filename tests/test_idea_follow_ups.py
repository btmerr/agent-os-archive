"""Merged proposals queue their remaining pieces one Idea at a time."""

from types import SimpleNamespace
import unittest
from unittest import mock

from tests.factories import NativeGraphCase
from agentos.idea_queue import IdeaQueue
from agentos.idea_settlement import queue_follow_up
from agentos.service import MissionService


class IdeaFollowUpsTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission_rows = {}
        self.queue = IdeaQueue(self.graph, mission_row=self.mission_rows.get)
        self.service = SimpleNamespace(
            graph=self.graph, idea_queue=self.queue,
            _mission_row=self.mission_rows.get)
        self.origin = self.queue.queue("original work", "/repo", "owner")
        self.pieces = [{"text": "First piece"}, {"text": "Second piece"}]

    def _mission(self, idea_id, *, pieces=None, state="MERGED"):
        conversation = self.graph.put_node("Conversation", {
            "follow_ups": self.pieces if pieces is None else pieces,
        }, {"creator": "test"})
        mission = self.graph.put_node("Mission", {}, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea_id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.mission_rows[mission.id] = {"state": state}
        return mission, conversation

    def _events(self):
        return list(self.graph.iter_events(kind="idea.follow_up_queued"))

    def _queued(self):
        return [node for node in self.graph.iter_type("Idea")
                if "follow-up" in node.payload.get("tags", [])]

    def test_first_piece_is_an_ordinary_queued_idea_with_origin_and_schedule(self):
        mission, _ = self._mission(self.origin["id"])
        queued = queue_follow_up(self.service, mission.id)
        self.assertEqual(queued["payload"], {
            "text": "First piece\n\nAlready scheduled follow-ups:\n- Second piece",
            "repository_root": "/repo", "tags": ["follow-up", self.origin["id"]],
            "status": "queued",
        })
        self.assertEqual([node.id for node in self._queued()], [queued["id"]])
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            queued["id"], edge_type="derived_from", direction="out")], [self.origin["id"]])
        self.assertEqual(dict(self._events()[0].payload), {
            "kind": "idea.follow_up_queued", "origin_idea": self.origin["id"],
            "index": 0, "queued_idea": queued["id"], "merged_mission": mission.id,
            "follow_ups": self.pieces,
        })

    def test_repeated_merge_and_another_origin_mission_do_not_repeat_a_piece(self):
        mission, _ = self._mission(self.origin["id"])
        queue_follow_up(self.service, mission.id)
        before = self.graph.mutation_token()
        self.assertIsNone(queue_follow_up(self.service, mission.id))
        self.assertEqual(self.graph.mutation_token(), before)
        other, _ = self._mission(self.origin["id"])
        self.assertIsNone(queue_follow_up(self.service, other.id))
        self.assertEqual(len(self._queued()), 1)
        self.assertEqual(len(self._events()), 1)

    def test_second_piece_uses_recorded_chain_after_follow_up_revision(self):
        mission, _ = self._mission(self.origin["id"])
        first = queue_follow_up(self.service, mission.id)
        revision = self.graph.put_node("Idea", {
            **first["payload"], "status": "planning",
        }, {"creator": "test"})
        self.graph.put_edge(revision.id, first["id"], "supersedes")
        next_mission, _ = self._mission(revision.id, pieces=[{"text": "Unrelated plan"}])
        second = queue_follow_up(self.service, next_mission.id)
        self.assertEqual(second["payload"]["text"], "Second piece")
        self.assertEqual(second["payload"]["tags"], ["follow-up", self.origin["id"]])
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            second["id"], edge_type="derived_from", direction="out")], [self.origin["id"]])
        self.assertEqual([event.payload["index"] for event in self._events()], [0, 1])
        final_mission, _ = self._mission(second["id"])
        self.assertIsNone(queue_follow_up(self.service, final_mission.id))
        self.assertIsNone(queue_follow_up(self.service, next_mission.id))
        self.assertEqual(len(self._events()), 2)

    def test_origin_lifecycle_root_and_exact_proposing_revision_are_used(self):
        revision = self.graph.put_node("Idea", {
            **self.origin["payload"], "status": "planning",
        }, {"creator": "test"})
        self.graph.put_edge(revision.id, self.origin["id"], "supersedes")
        mission, proposer = self._mission(revision.id)
        edited = self.graph.put_node("Conversation", {
            "follow_ups": [{"text": "Later edit"}],
        }, {"creator": "test"})
        self.graph.put_edge(edited.id, proposer.id, "supersedes")
        queued = queue_follow_up(self.service, mission.id)
        self.assertTrue(queued["payload"]["text"].startswith("First piece\n"))
        self.assertEqual(self._events()[0].payload["origin_idea"], self.origin["id"])

    def test_cancelled_failed_and_running_missions_queue_nothing(self):
        for state in ("CANCELLED", "FAILED", "RUNNING"):
            with self.subTest(state=state):
                mission, _ = self._mission(self.origin["id"], state=state)
                before = self.graph.mutation_token()
                self.assertIsNone(queue_follow_up(self.service, mission.id))
                self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self._queued(), [])
        self.assertEqual(self._events(), [])

    def test_chain_is_capped_at_five_even_when_later_plans_offer_more(self):
        pieces = [{"text": f"Piece {index}"} for index in range(8)]
        idea_id = self.origin["id"]
        for index in range(6):
            mission, _ = self._mission(idea_id, pieces=pieces)
            queued = queue_follow_up(self.service, mission.id)
            if index == 5:
                self.assertIsNone(queued)
                break
            self.assertTrue(queued["payload"]["text"].startswith(f"Piece {index}"))
            self.assertNotIn("Piece 5", queued["payload"]["text"])
            idea_id = queued["id"]
        self.assertEqual(len(self._queued()), 5)
        self.assertEqual(len(self._events()), 5)
        self.assertTrue(all(event.payload["follow_ups"] == pieces[:5]
                            for event in self._events()))

    def test_no_follow_ups_or_no_origin_makes_no_change(self):
        for pieces in ([], None):
            mission, _ = self._mission(self.origin["id"], pieces=[])
            if pieces is None:
                mission = self.graph.put_node("Mission", {}, {"creator": "test"})
                self.mission_rows[mission.id] = {"state": "MERGED"}
            before = self.graph.mutation_token()
            self.assertIsNone(queue_follow_up(self.service, mission.id))
            self.assertEqual(self.graph.mutation_token(), before)

    def test_event_failure_rolls_back_idea_and_edge_without_raising(self):
        mission, _ = self._mission(self.origin["id"])
        before = self.graph.neighbors(self.origin["id"], direction="in")
        put_node = self.graph.put_node

        def fail_event(node_type, *args, **kwargs):
            if node_type == "Event":
                raise RuntimeError("event append failed")
            return put_node(node_type, *args, **kwargs)

        with mock.patch.object(self.graph, "put_node", side_effect=fail_event):
            self.assertIsNone(queue_follow_up(self.service, mission.id))
        self.assertEqual(self.graph.neighbors(self.origin["id"], direction="in"), before)
        self.assertEqual([node.id for node in self.graph.iter_type("Idea")], [self.origin["id"]])
        self.assertEqual(self._queued(), [])
        self.assertEqual(self._events(), [])
        self.assertTrue(self.graph.verify_integrity()["healthy"])

    def _transition_service(self, mission_id):
        result = SimpleNamespace(state="MERGED", mission_id=mission_id)
        self.service.reducer = SimpleNamespace(apply=mock.Mock(return_value=result))
        for name in ("_run_effects", "_withdraw_advanced_pipeline_recovery_decisions",
                     "_cleanup_cancelled_worktree", "_cleanup_merged_worktree",
                     "_settle_terminal_idea"):
            setattr(self.service, name, mock.Mock())
        return result

    def test_set_state_queues_after_merge_and_queue_failure_preserves_result(self):
        for failing in (False, True):
            with self.subTest(failing=failing):
                origin = self.queue.queue("another origin", "/repo", "owner")
                mission, _ = self._mission(origin["id"])
                result = self._transition_service(mission.id)
                with mock.patch.object(self.queue, "queue", wraps=self.queue.queue,
                                       side_effect=RuntimeError("queue failed") if failing else None) as queue:
                    actual = MissionService._set_state(self.service, mock.Mock(), mock.Mock())
                self.assertIs(actual, result)
                queue.assert_called_once()
                self.assertEqual(self.mission_rows[mission.id]["state"], "MERGED")
                self.service._settle_terminal_idea.assert_not_called()

    def test_native_merge_queues_but_closed_settlement_does_not(self):
        for closed, failing in ((False, False), (False, True), (True, False)):
            with self.subTest(closed=closed, failing=failing):
                origin = self.queue.queue("native origin", "/repo", "owner")
                mission, _ = self._mission(origin["id"], state="CANCELLED" if closed else "MERGED")
                result = self._transition_service(mission.id)
                with mock.patch("agentos.storage.delivery_settlement.finalize",
                                return_value=(result, "run-id")), \
                        mock.patch.object(self.queue, "queue", wraps=self.queue.queue,
                                          side_effect=RuntimeError("queue failed") if failing else None) as queue:
                    self.assertTrue(MissionService._finalize_native_delivery(
                        self.service, mission.id, receipt=None, closed=closed))
                self.assertEqual(queue.call_count, 0 if closed else 1)
                cleanup = (self.service._cleanup_cancelled_worktree if closed
                           else self.service._cleanup_merged_worktree)
                cleanup.assert_called_once_with(mission.id if closed else "run-id")


if __name__ == "__main__":
    unittest.main()
