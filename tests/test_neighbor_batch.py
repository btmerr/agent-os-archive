"""Mixed asserted neighbor requests through one keyed, paged statement.

The connection and cursor here are disposable synthetic fixtures: they hold
a few graph rows in memory and answer only the access check and the batch
statement, emulating its joins and ORDER BY. No psycopg or server is used.
"""

from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

from agentos.storage import graph
from agentos.storage.graph import NeighborRequest, project_neighbor_batch, project_neighbors_many

WORKSPACE, PROJECT, OTHER_PROJECT, OTHER_WORKSPACE = "ws-1", "proj-1", "proj-2", "ws-2"
SCOPE = SimpleNamespace(workspace=WORKSPACE)
ACCESS = "SELECT agentos.require_access(%s,%s)"


def node(identity, *, workspace=WORKSPACE, project=PROJECT):
    return {"workspace_id": workspace, "project_id": project, "id": identity, "source_order": 1,
            "type": "Mission", "schema_version": 1, "payload": json.dumps({"name": identity}).encode(),
            "provenance": b'{"creator":"test"}', "digest": "d-" + identity, "chain_hash": None,
            "envelope_commitment": None, "envelope_chain_hash": None, "created_at": "2026-11-24T00:00:00Z"}


def edge(identity, src, dst, type, *, kind="asserted", workspace=WORKSPACE, project=PROJECT):
    return {"workspace_id": workspace, "project_id": project, "id": identity, "src": src, "dst": dst,
            "type": type, "kind": kind, "weight": None, "method": None if kind == "asserted" else "m",
            "created_at": "2026-11-24T00:00:00Z", "commitment": None, "chain_hash": None}


NODES = [node("A"), node("B"), node("C"), node("E"), node("L"),
         node("F", project=OTHER_PROJECT), node("G", workspace=OTHER_WORKSPACE)]
# Stored out of id order: the statement's ORDER BY, not the table, orders pairs.
EDGES = [edge(9, "A", "L", "links"), edge(3, "C", "A", "links"), edge(1, "A", "B", "links"),
         edge(7, "L", "A", "links"), edge(2, "A", "C", "produced"), edge(4, "L", "L", "links"),
         edge(6, "A", "B", "produced"), edge(5, "B", "A", "produced"),
         edge(8, "A", "C", "links", kind="derived"),
         edge(10, "A", "F", "links", project=OTHER_PROJECT), edge(11, "F", "A", "links", project=OTHER_PROJECT),
         edge(12, "G", "A", "links", workspace=OTHER_WORKSPACE)]


class Cursor:
    """A client cursor over the emulated batch result, read in fetchmany pages."""

    def __init__(self, conn):
        self.conn, self.rows, self.pages = conn, [], []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params):
        self.conn.statements.append((query, params))
        if query != graph.NEIGHBOR_BATCH:
            raise AssertionError(f"unexpected statement {query!r}")
        self.rows = self.conn.emulate(*params)

    def fetchmany(self, size):
        page, self.rows = self.rows[:size], self.rows[size:]
        self.pages.append(len(page))
        return page


class Connection:
    """Graph rows in memory behind the access check and the neighbor batch."""

    row_factory = "dict_row"

    def __init__(self, nodes=NODES, edges=EDGES, *, allowed=(PROJECT,)):
        self.nodes, self.edges, self.allowed = list(nodes), list(edges), set(allowed)
        self.statements, self.cursors = [], []

    def execute(self, query, params=()):
        self.statements.append((query, params))
        if query != ACCESS:
            raise AssertionError(f"unexpected statement {query!r}")
        if params[0] not in self.allowed:
            raise PermissionError("agentos.access_denied")
        return SimpleNamespace(fetchone=lambda: {"require_access": None})

    def cursor(self, *, row_factory):
        assert row_factory == self.row_factory
        self.cursors.append(Cursor(self))
        return self.cursors[-1]

    def _node(self, workspace, project, identity):
        return next((row for row in self.nodes if (row["workspace_id"], row["project_id"], row["id"])
                     == (workspace, project, identity)), None)

    def emulate(self, anchors, edge_types, directions, workspace, project):
        rows = []
        for ordinal, (anchor_id, edge_type, direction) in enumerate(zip(anchors, edge_types, directions), 1):
            anchor = self._node(workspace, project, anchor_id)
            if anchor is None:
                continue
            pairs = []
            for side, near, far, skipped in ((0, "src", "dst", "in"), (1, "dst", "src", "out")):
                for row in self.edges:
                    target = self._node(row["workspace_id"], row["project_id"], row[far])
                    if (direction != skipped and target is not None
                            and (row["workspace_id"], row["project_id"]) == (anchor["workspace_id"], anchor["project_id"])
                            and row[near] == anchor["id"] and row["kind"] == "asserted"
                            and (edge_type is None or row["type"] == edge_type)):
                        pairs.append({"ordinal": ordinal, "side": side, "edge_id": row["id"],
                                      "edge": dict(row), **target})
            rows.extend(sorted(pairs, key=lambda pair: (pair["side"], pair["edge_id"]))
                        or [{"ordinal": ordinal, "side": None, "edge_id": None, "edge": None}])
        return rows

    def batch_statements(self):
        return [statement for statement in self.statements if statement[0] == graph.NEIGHBOR_BATCH]


def shape(pairs):
    return [(edge.id, edge.src, edge.dst, neighbor.id) for edge, neighbor in pairs]


class NeighborBatchTest(unittest.TestCase):
    def setUp(self):
        pages = patch("agentos.storage.query_pages.PAGE_SIZE", 2)
        pages.start()
        self.addCleanup(pages.stop)
        self.conn = Connection()

    def batch(self, requests):
        return project_neighbor_batch(self.conn, SCOPE, PROJECT, requests)

    def test_mixed_requests_read_complete_ordered_pairs_across_pages(self):
        requests = [("A", None, "out"), ("A", None, "in"), ("A", None, "both"), ("A", "produced", "out"),
                    ("A", "links", "both"), ("L", None, "both"), ("L", "links", "out"), ("B", "produced", "in")]
        found = self.batch(requests)
        self.assertEqual(list(found), requests)
        self.assertEqual({request: shape(pairs) for request, pairs in found.items()}, {
            ("A", None, "out"): [(1, "A", "B", "B"), (2, "A", "C", "C"), (6, "A", "B", "B"), (9, "A", "L", "L")],
            ("A", None, "in"): [(3, "C", "A", "C"), (5, "B", "A", "B"), (7, "L", "A", "L")],
            ("A", None, "both"): [(1, "A", "B", "B"), (2, "A", "C", "C"), (6, "A", "B", "B"), (9, "A", "L", "L"),
                                  (3, "C", "A", "C"), (5, "B", "A", "B"), (7, "L", "A", "L")],
            ("A", "produced", "out"): [(2, "A", "C", "C"), (6, "A", "B", "B")],
            ("A", "links", "both"): [(1, "A", "B", "B"), (9, "A", "L", "L"), (3, "C", "A", "C"), (7, "L", "A", "L")],
            # A both-direction self-loop is listed once on each side.
            ("L", None, "both"): [(4, "L", "L", "L"), (7, "L", "A", "A"), (4, "L", "L", "L"), (9, "A", "L", "A")],
            ("L", "links", "out"): [(4, "L", "L", "L"), (7, "L", "A", "A")],
            ("B", "produced", "in"): [(6, "A", "B", "A")],
        })
        edge, neighbor = found[("A", "produced", "out")][0]
        self.assertEqual((edge.type, edge.kind, neighbor.type, neighbor.payload["name"]),
                         ("produced", "asserted", "Mission", "C"))
        [cursor] = self.conn.cursors
        self.assertGreater(len([size for size in cursor.pages if size]), 5, "rows arrive in several pages")
        self.assertTrue(all(size <= 2 for size in cursor.pages))

    def test_one_keyed_statement_without_per_anchor_or_document_filters(self):
        self.batch([("A", None, "out"), ("B", "links", "in"), ("C", None, "both")])
        self.assertEqual([query for query, _ in self.conn.statements], [ACCESS, graph.NEIGHBOR_BATCH])
        statement = graph.NEIGHBOR_BATCH
        for key in ("unnest(%s::text[],%s::text[],%s::text[]) WITH ORDINALITY",
                    "a.workspace_id=%s AND a.project_id=%s AND a.id=r.anchor_id",
                    "e.workspace_id=a.workspace_id AND e.project_id=a.project_id AND e.src=a.id",
                    "e.workspace_id=a.workspace_id AND e.project_id=a.project_id AND e.dst=a.id",
                    "n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.dst",
                    "n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.src",
                    "e.kind='asserted'", "ORDER BY r.ordinal,pair.side,pair.edge_id"):
            self.assertIn(key, statement)
        for document in ("->", "#>", "convert_from", "query_payload", "query_provenance", "ANY("):
            self.assertNotIn(document, statement)
        self.assertEqual(statement.count("FROM graph_edges"), 2, "one edge read per side, not per anchor")

    def test_request_values_and_scope_are_bound_parameters(self):
        hostile = ("A' OR 'x'='x", "links'; DROP TABLE graph_edges; --", "out")
        found = self.batch([hostile, ("A", "produced", "in")])
        self.assertEqual({request: shape(pairs) for request, pairs in found.items()},
                         {("A", "produced", "in"): [(5, "B", "A", "B")]})
        [(query, params)] = self.conn.batch_statements()
        self.assertEqual(params, ([hostile[0], "A"], [hostile[1], "produced"], ["out", "in"], WORKSPACE, PROJECT))
        for value in (*hostile[:2], WORKSPACE, PROJECT):
            self.assertNotIn(value, query)
        self.assertEqual(self.conn.statements[0], (ACCESS, (PROJECT, False)))

    def test_missing_anchor_differs_from_an_anchor_without_matches(self):
        found = self.batch([("E", None, "both"), ("A", "answers", "out"), ("nope", None, "out")])
        self.assertEqual(found, {("E", None, "both"): [], ("A", "answers", "out"): []})
        self.assertNotIn(("nope", None, "out"), found)

    def test_workspace_and_project_predicates_scope_anchors_and_edges(self):
        found = self.batch([("F", None, "both"), ("G", None, "both"), ("A", "links", "both")])
        # F lives in another project and G in another workspace: both are missing here.
        self.assertEqual(list(found), [("A", "links", "both")])
        self.assertEqual([edge.id for edge, _ in found[("A", "links", "both")]], [1, 9, 3, 7])
        other = project_neighbor_batch(Connection(allowed=(OTHER_PROJECT,)), SCOPE, OTHER_PROJECT,
                                       [("F", None, "both"), ("A", None, "out")])
        self.assertEqual({request: shape(pairs) for request, pairs in other.items()},
                         {("F", None, "both"): []})

    def test_access_rejection_reads_no_neighbors(self):
        conn = Connection(allowed=())
        with self.assertRaises(PermissionError):
            project_neighbor_batch(conn, SCOPE, PROJECT, [("A", None, "out")])
        self.assertEqual(conn.statements, [(ACCESS, (PROJECT, False))])
        self.assertEqual(conn.cursors, [])

    def test_duplicate_requests_are_read_once(self):
        found = self.batch([("A", "produced", "out"), NeighborRequest("A", "produced"), ("A", "produced", "out"),
                            NeighborRequest("B", direction="in")])
        self.assertEqual(list(found), [("A", "produced", "out"), ("B", None, "in")])
        [(_, params)] = self.conn.batch_statements()
        self.assertEqual(params[:3], (["A", "B"], ["produced", None], ["out", "in"]))
        self.assertEqual(shape(found[("B", None, "in")]), [(1, "A", "B", "A"), (6, "A", "B", "A")])

    def test_empty_request_performs_no_query(self):
        self.assertEqual(self.batch([]), {})
        self.assertEqual(self.batch(iter(())), {})
        self.assertEqual(self.conn.statements, [])
        self.assertEqual(project_neighbors_many(self.conn, SCOPE, PROJECT, [], edge_type="links", direction="out"), {})
        self.assertEqual(self.conn.statements, [])

    def test_invalid_requests_are_refused_before_any_query(self):
        for request in (("A", None, "sideways"), ("A", 7, "out"), (None, None, "out")):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, "storage.invalid_traversal"):
                self.batch([("B", None, "out"), request])
        self.assertEqual(self.conn.statements, [])


class NeighborsManyCompatibilityTest(unittest.TestCase):
    """project_neighbors_many keeps its keys, order and caller-owned access check."""

    def setUp(self):
        pages = patch("agentos.storage.query_pages.PAGE_SIZE", 2)
        pages.start()
        self.addCleanup(pages.stop)
        self.conn = Connection()

    def test_results_match_the_single_type_contract(self):
        found = project_neighbors_many(self.conn, SCOPE, PROJECT, ["C", "A", "A", "E", "nope", "F"],
                                       edge_type="produced", direction="out")
        self.assertEqual(list(found), ["A", "C", "E"])
        self.assertEqual({anchor: shape(pairs) for anchor, pairs in found.items()},
                         {"A": [(2, "A", "C", "C"), (6, "A", "B", "B")], "C": [], "E": []})
        inbound = project_neighbors_many(self.conn, SCOPE, PROJECT, ["A", "L"], edge_type="links", direction="in")
        self.assertEqual({anchor: shape(pairs) for anchor, pairs in inbound.items()},
                         {"A": [(3, "C", "A", "C"), (7, "L", "A", "L")], "L": [(4, "L", "L", "L"), (9, "A", "L", "A")]})

    def test_one_statement_shared_with_the_batch_and_no_access_statement(self):
        project_neighbors_many(self.conn, SCOPE, PROJECT, ["C", "A", "C"], edge_type="links", direction="in")
        [(query, params)] = self.conn.statements
        self.assertIs(query, graph.NEIGHBOR_BATCH)
        self.assertEqual(params, (["A", "C"], ["links", "links"], ["in", "in"], WORKSPACE, PROJECT))

    def test_both_direction_and_untyped_requests_stay_refused(self):
        for options in ({"edge_type": "links", "direction": "both"}, {"edge_type": None, "direction": "out"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "storage.invalid_traversal"):
                project_neighbors_many(self.conn, SCOPE, PROJECT, ["A"], **options)
        self.assertEqual(self.conn.statements, [])


if __name__ == "__main__":
    unittest.main()
