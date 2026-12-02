import unittest

from agentos.artifact_analytics import (
    LINEAGE_INCOMING_EDGE_TYPES,
    LINEAGE_OUTGOING_EDGE_TYPES,
    artifact_lineage_closure,
    rank_idea_lineage,
)
from agentos.impact import (
    LINEAGE_INCOMING_EDGE_TYPES as PRODUCT_INCOMING_EDGE_TYPES,
    LINEAGE_OUTGOING_EDGE_TYPES as PRODUCT_OUTGOING_EDGE_TYPES,
)


def node(epoch, node_id, node_type):
    return {"epoch": epoch, "node_id": node_id, "node_type": node_type}


def edge(epoch, edge_id, src, dst, edge_type, kind="asserted"):
    return {"epoch": epoch, "edge_id": edge_id, "src": src, "dst": dst,
            "edge_type": edge_type, "edge_kind": kind}


class ArtifactAnalyticsTest(unittest.TestCase):
    def test_direction_sets_and_direction_semantics_match_product_impact(self):
        self.assertIs(LINEAGE_OUTGOING_EDGE_TYPES, PRODUCT_OUTGOING_EDGE_TYPES)
        self.assertIs(LINEAGE_INCOMING_EDGE_TYPES, PRODUCT_INCOMING_EDGE_TYPES)
        nodes = [node(1, "mission", "Mission"), node(1, "run", "Run"),
                 node(1, "decision", "Decision"), node(1, "wrong", "Event")]
        edges = [
            edge(1, "e1", "mission", "run", "executed_as"),
            edge(1, "e2", "decision", "mission", "decides"),
            # The inverse of an outgoing edge must not be traversed.
            edge(1, "e3", "wrong", "mission", "produced"),
        ]
        result = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="mission")
        self.assertEqual(
            {item["node_id"] for item in result["descendants"]},
            {"run", "decision"})

    def test_cycles_dedupe_and_terminate(self):
        nodes = [node(1, "idea", "Idea"), node(1, "a", "Run"),
                 node(1, "b", "Event")]
        edges = [edge(1, "e1", "idea", "a", "executed_as"),
                 edge(1, "e2", "a", "b", "produced"),
                 edge(1, "e3", "b", "a", "produced"),
                 edge(1, "e4", "idea", "a", "executed_as")]
        result = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="idea")
        self.assertEqual([item["node_id"] for item in result["descendants"]],
                         ["a", "b"])
        self.assertTrue(result["exact"])
        self.assertEqual(result["max_depth"], 2)

    def test_same_node_id_in_different_epochs_stays_separate(self):
        nodes = [node(1, "idea", "Idea"), node(1, "shared", "Run"),
                 node(2, "idea", "Idea"), node(2, "shared", "Review")]
        edges = [edge(1, "e1", "idea", "shared", "executed_as"),
                 edge(2, "e1", "shared", "idea", "reviewed_by")]
        first = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="idea")
        second = artifact_lineage_closure(
            nodes, edges, root_epoch=2, root_id="idea")
        self.assertEqual(first["type_counts"], {"Run": 1})
        # reviewed_by is outgoing from Run, so the inverse row does not link.
        self.assertEqual(second["descendant_count"], 0)

    def test_node_and_depth_caps_report_lower_bounds(self):
        nodes = [node(1, "idea", "Idea"), node(1, "a", "Run"),
                 node(1, "b", "Run"), node(1, "c", "Event")]
        edges = [edge(1, "e1", "idea", "a", "executed_as"),
                 edge(1, "e2", "idea", "b", "executed_as"),
                 edge(1, "e3", "a", "c", "produced")]
        by_nodes = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="idea", node_cap=1)
        self.assertEqual(by_nodes["impact_display"], ">=1")
        self.assertEqual(by_nodes["truncation"]["reasons"], ["node_cap"])
        by_depth = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="idea", depth_cap=1)
        self.assertEqual(by_depth["impact_display"], ">=2")
        self.assertEqual(by_depth["truncation"]["reasons"], ["depth_cap"])

    def test_truncated_idea_never_competes_in_exact_ranking(self):
        nodes = [node(1, "exact", "Idea"), node(1, "e-run", "Run"),
                 node(1, "large", "Idea"), node(1, "l1", "Run"),
                 node(1, "l2", "Run")]
        edges = [edge(1, "e1", "exact", "e-run", "executed_as"),
                 edge(1, "e2", "large", "l1", "executed_as"),
                 edge(1, "e3", "large", "l2", "executed_as")]
        ranking = rank_idea_lineage(nodes, edges, node_cap=1)
        self.assertEqual(
            [(item["root"]["node_id"], item["rank"])
             for item in ranking["ranked_exact"]], [("exact", 1)])
        self.assertEqual(ranking["unranked_lower_bounds"][0]["rank"], None)
        self.assertEqual(
            ranking["unranked_lower_bounds"][0]["impact_display"], ">=1")

    def test_ranking_consumes_single_pass_inputs_once(self):
        class SinglePass:
            def __init__(self, rows):
                self.rows = rows
                self.iterations = 0

            def __iter__(self):
                self.iterations += 1
                if self.iterations > 1:
                    raise AssertionError("input was consumed more than once")
                return iter(self.rows)

        nodes = SinglePass([
            node(1, "first", "Idea"), node(1, "second", "Idea"),
            node(1, "run", "Run"),
        ])
        edges = SinglePass([
            edge(1, "e1", "first", "run", "executed_as"),
            edge(1, "e2", "second", "run", "executed_as"),
        ])
        ranking = rank_idea_lineage(nodes, edges)
        self.assertEqual(nodes.iterations, 1)
        self.assertEqual(edges.iterations, 1)
        self.assertEqual(len(ranking["ranked_exact"]), 2)

    def test_ranking_is_compact_and_bounded(self):
        nodes = []
        edges = []
        for index in range(6):
            idea_id = f"idea-{index}"
            run_id = f"run-{index}"
            nodes.extend([node(1, idea_id, "Idea"), node(1, run_id, "Run")])
            edges.append(edge(
                1, f"edge-{index}", idea_id, run_id, "executed_as"))
        ranking = rank_idea_lineage(nodes, edges, top=2)
        self.assertEqual(ranking["idea_root_count"], 6)
        self.assertEqual(ranking["exact_count"], 6)
        self.assertEqual(ranking["truncated_count"], 0)
        self.assertEqual(len(ranking["ranked_exact"]), 2)
        self.assertNotIn("descendants", ranking["ranked_exact"][0])
        lower_bounds = rank_idea_lineage(nodes, edges, node_cap=0, top=2)
        self.assertEqual(lower_bounds["idea_root_count"], 6)
        self.assertEqual(lower_bounds["exact_count"], 0)
        self.assertEqual(lower_bounds["truncated_count"], 6)
        self.assertEqual(len(lower_bounds["unranked_lower_bounds"]), 2)
        self.assertNotIn(
            "descendants", lower_bounds["unranked_lower_bounds"][0])
        with self.assertRaisesRegex(ValueError, "positive integer"):
            rank_idea_lineage(nodes, edges, top=0)

    def test_malformed_dangling_and_derived_edges_are_excluded(self):
        nodes = [node(1, "idea", "Idea"), node(1, "run", "Run"),
                 {"epoch": 1, "node_id": "bad"}]
        edges = [edge(1, "ok", "idea", "run", "executed_as"),
                 edge(1, "dangling", "idea", "missing", "executed_as"),
                 edge(1, "derived", "run", "idea", "produced", "derived"),
                 {"epoch": 1, "src": "idea", "dst": "run",
                  "edge_kind": "asserted"}]
        result = artifact_lineage_closure(
            nodes, edges, root_epoch=1, root_id="idea")
        self.assertEqual(result["descendant_count"], 1)
        self.assertEqual(result["data_quality"], {
            "malformed_nodes": 1,
            "duplicate_nodes": 0,
            "malformed_edges": 1,
            "missing_endpoint_edges": 1,
            "ignored_edges": 1,
        })


if __name__ == "__main__":
    unittest.main()
