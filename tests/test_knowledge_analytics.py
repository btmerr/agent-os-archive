import json
import unittest

from agentos.knowledge_analytics import memory_selection_efficacy, ship_log


def conversation(epoch, node_id, selection=None):
    payload = {}
    if selection is not None:
        payload["planning_context_selection"] = selection
    return {"epoch": epoch, "node_id": node_id,
            "payload_json": json.dumps(payload)}


def selection(memory_ids=(), prior_ids=()):
    return {"schema": "planning-context-selection.v1",
            "memory": {"memory_ids": list(memory_ids)},
            "prior_art": {"mission_ids": list(prior_ids)}}


def proposes(epoch, conversation_id, mission_id, kind="asserted"):
    return {"epoch": epoch, "src": conversation_id, "dst": mission_id,
            "edge_type": "proposes", "edge_kind": kind}


def mission(epoch, mission_id, state, goal=None, idea=None):
    return {"epoch": epoch, "mission_id": mission_id, "final_state": state,
            "goal": goal, "origin_idea_id": idea, "payload_json": "{}"}


def memory(epoch, memory_id, kind="merge", mission_id=None,
           created_at="2026-08-01T00:00:00Z", statement=None):
    return {"epoch": epoch, "memory_id": memory_id, "memory_kind": kind,
            "mission_id": mission_id, "created_at": created_at,
            "statement": statement or memory_id, "payload_json": "{}"}


class KnowledgeAnalyticsTest(unittest.TestCase):
    def test_selection_coverage_cohorts_and_preinstrumentation(self):
        conversations = [
            conversation(1, "old"),
            conversation(1, "selected", selection(["mem"], ["prior"])),
            conversation(1, "none", selection()),
            conversation(1, "unsettled", selection(["mem"])),
        ]
        edges = [proposes(1, name, f"m-{name}") for name in
                 ("old", "selected", "none", "unsettled")]
        missions = [mission(1, "m-old", "MERGED"),
                    mission(1, "m-selected", "MERGED"),
                    mission(1, "m-none", "CANCELLED"),
                    mission(1, "m-unsettled", "FAILED")]
        result = memory_selection_efficacy(
            conversations, edges, [memory(1, "mem")], missions)
        self.assertEqual(result["coverage"], {
            "eligible": 4, "instrumented": 3, "unattributed": 1,
            "instrumented_rate": 0.75, "unsettled_excluded": 1})
        self.assertEqual(result["memory"]["selected_any"]["outcomes"],
                         {"MERGED": 1})
        self.assertEqual(result["memory"]["selected_none"]["outcomes"],
                         {"CANCELLED": 1})
        self.assertFalse(result["causal_claim"])
        self.assertEqual(result["prior_art"]["selected_any_n"], 1)
        self.assertEqual(result["prior_art"]["missing_referenced_ids"], [
            {"epoch": 1, "mission_id": "prior", "selection_count": 1},
        ])

    def test_epoch_collision_and_missing_memory_references(self):
        conversations = [
            conversation(1, "c", selection(["same", "missing"])),
            conversation(2, "c", selection(["same"])),
        ]
        edges = [proposes(1, "c", "m"), proposes(2, "c", "m")]
        missions = [mission(1, "m", "MERGED"), mission(2, "m", "CANCELLED")]
        result = memory_selection_efficacy(
            conversations, edges, [memory(1, "same")], missions)
        self.assertEqual(
            [(row["epoch"], row["memory_id"], row["sample_n"])
             for row in result["memory"]["per_memory"]], [(1, "same", 1)])
        self.assertEqual(result["memory"]["missing_referenced_ids"], [
            {"epoch": 1, "memory_id": "missing", "selection_count": 1},
            {"epoch": 2, "memory_id": "same", "selection_count": 1},
        ])

    def test_only_asserted_same_epoch_proposes_edges_bind(self):
        conversations = [conversation(1, "c", selection())]
        missions = [mission(1, "m", "MERGED"), mission(2, "m", "MERGED")]
        edges = [proposes(1, "c", "m", "derived"),
                 proposes(2, "c", "m")]
        result = memory_selection_efficacy(conversations, edges, [], missions)
        self.assertEqual(result["coverage"]["eligible"], 0)

    def test_ship_log_is_epoch_scoped_newest_first_and_bounded(self):
        memories = [
            memory(1, "old", mission_id="same",
                   created_at="2026-08-01T00:00:00Z"),
            memory(2, "new", mission_id="same",
                   created_at="2026-08-03T00:00:00Z"),
            memory(1, "middle", mission_id="middle",
                   created_at="2026-08-02T00:00:00Z"),
            memory(1, "ignored", kind="failure"),
        ]
        missions = [mission(1, "same", "MERGED", "old goal", "idea-old"),
                    mission(2, "same", "MERGED", "new goal", "idea-new"),
                    mission(1, "middle", "MERGED", "middle goal")]
        receipts = [
            {"epoch": 1, "receipt_id": "r-old", "mission_id": "same",
             "created_at": "2026-08-01T01:00:00Z", "effect": "merge",
             "payload_json": json.dumps({"sha": "old-sha", "url": "old-url"})},
            {"epoch": 2, "receipt_id": "r-new", "mission_id": "same",
             "created_at": "2026-08-03T01:00:00Z", "effect": "merge",
             "payload_json": json.dumps({"sha": "new-sha", "url": "new-url"})},
        ]
        result = ship_log(memories, missions, receipts, limit=2)
        self.assertEqual(result["merge_memory_count"], 3)
        self.assertEqual([row["memory_id"] for row in result["rows"]],
                         ["new", "middle"])
        self.assertEqual(result["rows"][0]["mission_goal"], "new goal")
        self.assertEqual(result["rows"][0]["sha"], "new-sha")
        self.assertEqual(result["rows"][1]["missing_links"], ["merge_receipt"])

    def test_ship_log_makes_missing_source_links_explicit(self):
        rows = ship_log(
            [memory(1, "orphan", mission_id=None)], [], [], limit=1)["rows"]
        self.assertEqual(rows[0]["missing_links"],
                         ["source_mission_id", "merge_receipt"])
        self.assertIsNone(rows[0]["mission_goal"])
        with self.assertRaisesRegex(ValueError, "positive integer"):
            ship_log([], [], [], limit=0)


if __name__ == "__main__":
    unittest.main()
