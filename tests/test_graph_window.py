"""Graph explorer: windowed slice endpoint, vendor asset, UI contracts."""

import ast
import unittest
from pathlib import Path

from agentos.ids import ulid_time_prefix
from agentos.mission_queries import (
    GRAPH_WINDOW_MAX_LIMIT,
    MissionQueries,
    _ulid_bound,
)
from tests import factories

REPO_ROOT = Path(__file__).parents[1]


class NativeReadSourceTest(unittest.TestCase):
    def test_read_modules_have_no_sqlite_graph_branches(self):
        for module in ("mission_queries", "bundles", "routing_ledger"):
            path = REPO_ROOT / "agentos" / f"{module}.py"
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            type_only_imports = {
                node
                for guard in ast.walk(tree)
                if isinstance(guard, ast.If)
                and (
                    isinstance(guard.test, ast.Name)
                    and guard.test.id == "TYPE_CHECKING"
                    or isinstance(guard.test, ast.Attribute)
                    and guard.test.attr == "TYPE_CHECKING"
                )
                for statement in guard.body
                for node in ast.walk(statement)
                if isinstance(node, ast.ImportFrom)
            }
            for node in ast.walk(tree):
                with self.subTest(module=module, line=getattr(node, "lineno", 0)):
                    if isinstance(node, ast.ImportFrom):
                        if node.module in {"agentos.graph", "graph"}:
                            self.assertFalse(
                                node not in type_only_imports
                                and any(alias.name == "Graph" for alias in node.names),
                                "runtime SQLite Graph import",
                            )
                    if not isinstance(node, ast.Call):
                        continue
                    name = (node.func.id if isinstance(node.func, ast.Name)
                            else node.func.attr if isinstance(node.func, ast.Attribute)
                            else "")
                    if isinstance(node.func, ast.Attribute):
                        self.assertNotEqual(name, "operational", "SQLite operational read")
                    if name == "hasattr" and len(node.args) >= 2:
                        self.assertFalse(
                            isinstance(node.args[1], ast.Constant)
                            and node.args[1].value == "database",
                            "database capability fallback",
                        )
                    if name == "isinstance" and len(node.args) >= 2:
                        for kind in ast.walk(node.args[1]):
                            identifier = (kind.id if isinstance(kind, ast.Name)
                                          else kind.attr if isinstance(kind, ast.Attribute)
                                          else "")
                            self.assertNotIn(identifier, {"ProjectGraph", "Graph"},
                                             "graph backend branch")


class GraphWindowTest(factories.NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.queries = MissionQueries(self.graph)

    def _node_count(self):
        return self.admin.execute(
            "SELECT count(*) FROM agentos.graph_nodes"
            " WHERE workspace_id=%s AND project_id=%s",
            (self.scope.workspace, self.project)).fetchone()[0]

    def _seed(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "explore the graph"},
                          {"creator": "brian"})
        m1 = g.put_node("Mission", {"goal": "first goal"},
                        {"creator": "oracle"})
        m2 = g.put_node("Mission", {"goal": "second goal"},
                        {"creator": "oracle"})
        run = g.put_node("Run", {"engine": "stub"}, {"creator": "agentos"})
        g.put_edge(m1.id, run.id, "executed_as")
        events = []
        for index in range(3):
            event = g.put_node(
                "Event", {"kind": f"run.e{index}"}, {"creator": "agentos"})
            g.put_edge(run.id, event.id, "produced")
            events.append(event)
        g.put_edge(*sorted((m1.id, m2.id)), "derived_from",
                   kind="derived", method="cooccurrence", weight=0.5)
        return {"idea": idea, "m1": m1, "m2": m2, "run": run,
                "events": events}

    def test_shape_and_defaults(self):
        seeded = self._seed()
        view = self.queries.graph_window()
        ids = [node["id"] for node in view["nodes"]]
        self.assertEqual(ids, sorted(ids, reverse=True))  # newest first
        self.assertEqual(len(ids), 7)
        node = view["nodes"][-1]
        for field in ("id", "type", "summary", "created_at", "creator"):
            self.assertIn(field, node)
        event_view = next(n for n in view["nodes"] if n["type"] == "Event")
        self.assertTrue(event_view["event_kind"].startswith("run.e"))
        # derived co-occurrence edge excluded by default
        kinds = {edge["kind"] for edge in view["edges"]}
        self.assertEqual(kinds, {"asserted"})
        pairs = {(e["src"], e["dst"], e["type"]) for e in view["edges"]}
        self.assertIn((seeded["m1"].id, seeded["run"].id, "executed_as"),
                      pairs)
        self.assertFalse(view["truncated"])
        self.assertEqual(view["total_nodes"], 7)
        self.assertEqual(view["type_counts"]["Event"], 3)
        self.assertEqual(view["latest_id"], ids[0])

    def test_types_filter_drops_unknowns(self):
        self._seed()
        only = self.queries.graph_window(types=["Mission", "Bogus"])
        self.assertEqual({n["type"] for n in only["nodes"]}, {"Mission"})
        empty = self.queries.graph_window(types=["Bogus"])
        self.assertEqual(empty["nodes"], [])
        self.assertEqual(empty["total_nodes"], 0)

    def test_kinds_filter(self):
        self._seed()
        both = self.queries.graph_window(kinds="all")
        kinds = {edge["kind"] for edge in both["edges"]}
        self.assertEqual(kinds, {"asserted", "derived"})
        derived = next(e for e in both["edges"] if e["kind"] == "derived")
        self.assertEqual(derived["weight"], 0.5)
        only_derived = self.queries.graph_window(kinds="derived")
        self.assertEqual({e["kind"] for e in only_derived["edges"]},
                         {"derived"})
        coerced = self.queries.graph_window(kinds="bogus")
        self.assertEqual({e["kind"] for e in coerced["edges"]}, {"asserted"})

    def test_limit_truncation_and_clamp(self):
        self._seed()
        view = self.queries.graph_window(limit=3)
        self.assertTrue(view["truncated"])
        self.assertEqual(len(view["nodes"]), 3)
        self.assertEqual(view["total_nodes"], 7)
        clamped = self.queries.graph_window(limit=10**9)
        self.assertFalse(clamped["truncated"])
        self.assertEqual(GRAPH_WINDOW_MAX_LIMIT, 4000)
        floor = self.queries.graph_window(limit=0)
        self.assertEqual(len(floor["nodes"]), 1)
        self.assertTrue(floor["truncated"])

    def test_since_cursor_incremental_and_touching_edges(self):
        seeded = self._seed()
        cursor = self.queries.graph_window()["latest_id"]
        empty = self.queries.graph_window(since=cursor)
        self.assertEqual(empty["nodes"], [])
        late = self.graph.put_node(
            "Event", {"kind": "run.late"}, {"creator": "agentos"})
        self.graph.put_edge(seeded["run"].id, late.id, "produced")
        within = self.queries.graph_window(since=cursor)
        self.assertEqual([n["id"] for n in within["nodes"]], [late.id])
        self.assertEqual(within["edges"], [])  # other endpoint outside slice
        touching = self.queries.graph_window(since=cursor, edges="touching")
        pairs = {(e["src"], e["dst"]) for e in touching["edges"]}
        self.assertIn((seeded["run"].id, late.id), pairs)

    def test_iso_window_bounds(self):
        seeded = self._seed()
        view = self.queries.graph_window(since="2000-01-01T00:00:00Z")
        self.assertEqual(len(view["nodes"]), 7)
        none = self.queries.graph_window(until="2000-01-01T00:00:00Z")
        self.assertEqual(none["nodes"], [])
        del seeded

    def test_q_filter_case_insensitive(self):
        self._seed()
        view = self.queries.graph_window(q="SECOND goal")
        self.assertEqual(len(view["nodes"]), 1)
        self.assertEqual(view["nodes"][0]["type"], "Mission")

    def test_read_only_and_deterministic(self):
        self._seed()
        before = self._node_count()
        one = self.queries.graph_window()
        two = self.queries.graph_window()
        self.assertEqual(one, two)
        after = self._node_count()
        self.assertEqual(before, after)

    def test_ulid_bound_normalization(self):
        self.assertEqual(_ulid_bound("", end=False), "")
        start = _ulid_bound("01ABC", end=False)
        stop = _ulid_bound("01abc", end=True)
        self.assertEqual(len(start), 26)
        self.assertTrue(start.startswith("01ABC") and start.endswith("0"))
        self.assertTrue(stop.startswith("01ABC") and stop.endswith("Z"))
        iso = _ulid_bound("2026-07-18T00:00:00Z", end=False)
        self.assertEqual(len(iso), 26)
        self.assertEqual(iso[:10], ulid_time_prefix(1784332800000))
        self.assertEqual(_ulid_bound("not a time-", end=False), "")

    def test_graph_route_and_vendor_are_read_only_gets(self):
        # D1/D2 moved every route out of the do_GET/do_POST ladders into the
        # declarative _GET_ROUTES/_POST_ROUTES tables (#311); read-only-ness
        # is now a property of which table a path appears in, not of prose
        # inside do_GET.
        source = (REPO_ROOT / "agentos" / "server.py").read_text()
        get_routes = source.split("_GET_ROUTES = (", 1)[1].split(
            "\n)\n", 1)[0]
        post_routes = source.split("_POST_ROUTES = (", 1)[1].split(
            "\n)\n", 1)[0]
        self.assertIn(
            '("GET", "/api/v1/graph", _get_graph_window, _AUTH_BROWSER)',
            get_routes)
        self.assertIn("service.queries.graph_window(", source.split(
            "def _get_graph_window", 1)[1].split("\ndef ", 1)[0])
        self.assertIn(
            '("GET", "/vendor/force-graph.min.js", _get_force_graph, '
            "_AUTH_BROWSER)", get_routes)
        self.assertIn("immutable", source.split(
            "def _get_force_graph", 1)[1].split("\ndef ", 1)[0])
        # Neither route has a POST counterpart: both stay GET-only.
        self.assertNotIn('"/api/v1/graph"', post_routes)
        self.assertNotIn('"/vendor/force-graph.min.js"', post_routes)

    def test_required_explorer_markup_and_assets(self):
        web = REPO_ROOT / "agentos" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        timeline = (web / "graph-time-lapse.js").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        for contract in ("view-graph", "graph-canvas", "graph-list",
                         "graph-mode-list", "graph-type-chips",
                         "graph-detail", "graph-status", "graph-play",
                         "graph-scrubber", "graph-timeline-label"):
            self.assertIn(contract, html)
        self.assertEqual(html.count('data-view="graph"'), 1)  # desktop nav
        self.assertIn('id="graph-panel"', html)
        for contract in ("/api/v1/graph", "/vendor/force-graph.min.js",
                         "renderGraphLive", "pauseAnimation",
                         "getComputedStyle", "renderGraphList",
                         "aria-current", "agentos-graph-mode",
                         "enterGraphView();", "prefers-reduced-motion",
                         "graphTimeline.visibleData", "graphTimeline.inspecting"):
            self.assertIn(contract, js)
        for contract in ("window.GraphTimeLapse", "visibleData",
                         "function start", "get inspecting"):
            self.assertIn(contract, timeline)
        for contract in (".graph-chip", "#graph-canvas", "#graph-list",
                         ".graph-list-row", "#graph-detail",
                         ".graph-timeline"):
            self.assertIn(contract, css)
        self.assertIn("keyboard-accessible equivalent", html)

    def test_vendor_file_present_and_documented(self):
        vendor = REPO_ROOT / "agentos" / "web" / "vendor"
        asset = vendor / "force-graph.min.js"
        self.assertTrue(asset.is_file())
        self.assertGreater(asset.stat().st_size, 50_000)
        manifest = (vendor / "VENDOR.md").read_text(encoding="utf-8")
        self.assertIn("force-graph", manifest)
        self.assertIn("1.51.4", manifest)
        self.assertIn("MIT", manifest)
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("web/vendor/*", pyproject)
        self.assertIn("web/fonts/*", pyproject)


if __name__ == "__main__":
    unittest.main()
