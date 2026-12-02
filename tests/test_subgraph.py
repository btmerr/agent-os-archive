"""Subgraph projection: cross-edge restoration, determinism, UI contracts."""

import inspect
import unittest
from pathlib import Path

from agentos import server as srv
from agentos.mission_queries import MissionQueries
from tests import factories


class SubgraphTest(factories.NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.queries = MissionQueries(self.graph)

    def _node_count(self):
        return self.admin.execute(
            "SELECT count(*) FROM agentos.graph_nodes"
            " WHERE workspace_id=%s AND project_id=%s",
            (self.scope.workspace, self.project)).fetchone()[0]

    def _diamond(self):
        """The shape lineage flattens: Idea ← Conversation → Mission ←
        Decision ← Answer, where every node is reachable but the walk's
        seen-set drops at least one cross edge."""
        g = self.graph
        idea = g.put_node("Idea", {"text": "i"}, {"creator": "t"})
        conversation = g.put_node(
            "Conversation", {"turns": []}, {"creator": "t"})
        g.put_edge(conversation.id, idea.id, "derived_from")
        mission = g.put_node("Mission", {"goal": "root"}, {"creator": "t"})
        g.put_edge(conversation.id, mission.id, "proposes")
        decision = g.put_node("Decision", {"title": "d"}, {"creator": "t"})
        g.put_edge(decision.id, mission.id, "decides")
        answer = g.put_node("Answer", {"choice": "approve"}, {"creator": "t"})
        g.put_edge(answer.id, decision.id, "answers")
        # cross edge landing on an already-visited node: the answer also
        # derives from the conversation that proposed the mission
        g.put_edge(answer.id, conversation.id, "derived_from")
        return idea, conversation, mission, decision, answer

    def test_restores_cross_edges_lineage_drops(self):
        idea, conversation, mission, decision, answer = self._diamond()
        lineage_edges = len(self.graph.lineage(mission.id))
        view = self.queries.subgraph(mission.id)
        self.assertEqual(
            {node["id"] for node in view["nodes"]},
            {idea.id, conversation.id, mission.id, decision.id, answer.id})
        self.assertGreater(len(view["edges"]), lineage_edges)
        pairs = {(e["src"], e["dst"], e["type"]) for e in view["edges"]}
        self.assertIn((answer.id, conversation.id, "derived_from"), pairs)

    def test_deterministic_and_read_only(self):
        _, _, mission, _, _ = self._diamond()
        before = self._node_count()
        one = self.queries.subgraph(mission.id)
        two = self.queries.subgraph(mission.id)
        self.assertEqual(one, two)
        after = self._node_count()
        self.assertEqual(before, after)

    def test_field_contracts(self):
        g = self.graph
        mission = g.put_node("Mission", {"goal": "m"}, {"creator": "t"})
        run = g.put_node("Run", {"engine": "stub"}, {"creator": "t"})
        g.put_edge(mission.id, run.id, "executed_as")
        event = g.put_node(
            "Event", {"kind": "run.finished"}, {"creator": "t"})
        g.put_edge(run.id, event.id, "produced")
        old = g.put_node("Mission", {"goal": "old"}, {"creator": "t"})
        g.put_edge(mission.id, old.id, "supersedes")
        view = self.queries.subgraph(mission.id)
        by_id = {node["id"]: node for node in view["nodes"]}
        self.assertEqual(view["root"]["id"], mission.id)
        self.assertEqual(by_id[mission.id]["depth"], 0)
        self.assertEqual(by_id[event.id]["event_kind"], "run.finished")
        self.assertTrue(by_id[old.id]["superseded"])
        self.assertFalse(by_id[mission.id]["superseded"])
        self.assertFalse(view["truncated"])

    def test_truncation_cap(self):
        g = self.graph
        mission = g.put_node("Mission", {"goal": "m"}, {"creator": "t"})
        run = g.put_node("Run", {"engine": "stub"}, {"creator": "t"})
        g.put_edge(mission.id, run.id, "executed_as")
        for index in range(6):
            event = g.put_node(
                "Event", {"kind": f"e{index}"}, {"creator": "t"})
            g.put_edge(run.id, event.id, "produced")
        view = self.queries.subgraph(mission.id, max_nodes=3)
        self.assertTrue(view["truncated"])
        self.assertLessEqual(len(view["nodes"]), 3)

    def test_subgraph_route_is_read_only_get(self):
        # The route registry, not do_GET's source text, is the contract:
        # do_GET is a thin dispatcher over _GET_ROUTES now.
        matches = [entry for entry in srv._GET_ROUTES
                   if entry[2] is srv._get_subgraph]
        self.assertEqual(len(matches), 1, "subgraph must have exactly one route")
        method, pattern, _handler, auth = matches[0]
        self.assertEqual(method, "GET")
        self.assertEqual(auth, srv._AUTH_BROWSER)
        matched, _ = srv._match_route_pattern(
            pattern, "/api/v1/subgraph/abc123")
        self.assertTrue(matched, "pattern must match a subgraph node path")

        # No POST route reaches the same path: it cannot be mutated.
        for _method, post_pattern, _handler, _auth in srv._POST_ROUTES:
            post_matched, _ = srv._match_route_pattern(
                post_pattern, "/api/v1/subgraph/abc123")
            self.assertFalse(post_matched, "subgraph must have no POST route")

        # The handler itself only reads through MissionQueries and
        # responds, never a graph mutation.
        handler_source = inspect.getsource(srv._get_subgraph)
        self.assertIn("service.queries.subgraph(node_id)", handler_source)
        self.assertNotIn("put_node", handler_source)
        self.assertNotIn("put_edge", handler_source)

        # Scoreboard and evidence-pack GET routes remain registered.
        def _pattern_text(pattern):
            return getattr(pattern, "pattern", pattern)

        self.assertTrue(any(
            _pattern_text(entry[1]) == "/api/v1/scoreboard"
            for entry in srv._GET_ROUTES))
        self.assertTrue(any(
            "evidence-pack" in _pattern_text(entry[1])
            for entry in srv._GET_ROUTES))

    def test_required_graph_view_markup_and_assets(self):
        web = Path(__file__).parents[1] / "agentos" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        for contract in ("lineage-svg", "lineage-mode-graph",
                         "lineage-mode-list", "lineage-scroll"):
            self.assertIn(contract, html)
        self.assertIn("/api/v1/subgraph/", js)
        self.assertIn("createElementNS", js)
        self.assertIn(".gnode", css)


if __name__ == "__main__":
    unittest.main()
