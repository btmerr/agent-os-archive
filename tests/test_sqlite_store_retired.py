"""The writable SQLite graph store is retired; only the snapshot reader stays.

Production writes go to the native PostgreSQL graph. Report tools export it
to a SQLite snapshot and read that file with ``Graph.open_readonly``. These
checks keep the writable store from coming back: the constructor refuses,
the write surface is gone, and no production module constructs a ``Graph``.
"""

import ast
from pathlib import Path
import tempfile
import unittest

import agentos.graph as graph_module
from agentos.graph import Graph, GraphError
from agentos.storage.report_snapshot import export_snapshot
from tests.native_case import NativeCase

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("agentos", "tools")
GRAPH_MODULES = {"agentos.graph"}


def _graph_module_name(node: ast.ImportFrom, package: str) -> str | None:
    """The absolute module an ``ImportFrom`` names, resolving relative dots."""
    if node.level == 0:
        return node.module
    parts = package.split(".")
    base = parts[:len(parts) - (node.level - 1)] if node.level > 1 else parts
    return ".".join(base + ([node.module] if node.module else []))


def writable_graph_calls(source: str, *, package: str = "agentos") -> list[int]:
    """Line numbers where ``source`` constructs ``agentos.graph.Graph``.

    Catches ``Graph(...)`` under any import alias and ``<module>.Graph(...)``
    for any receiver. ``Graph.open_readonly(...)`` is a different call and
    is allowed.
    """
    tree = ast.parse(source)
    class_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _graph_module_name(node, package)
            for alias in node.names:
                if module in GRAPH_MODULES and alias.name == "Graph":
                    class_names.add(alias.asname or "Graph")
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in class_names:
            found.append(node.lineno)
        elif isinstance(func, ast.Attribute) and func.attr == "Graph":
            found.append(node.lineno)
    return sorted(found)


def _package(path: Path) -> str:
    return ".".join(path.relative_to(REPO_ROOT).parent.parts)


class GraphConstructorRefusalTest(unittest.TestCase):
    def test_direct_constructor_refuses_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "graph.sqlite3"
            with self.assertRaises(GraphError) as raised:
                Graph(path)
            self.assertEqual(raised.exception.code, "graph.sqlite_store_retired")
            self.assertFalse(path.exists())

    def test_write_surface_is_gone(self):
        for name in ("put_node", "put_edge", "transaction", "clear_derived",
                     "enter_queue", "leave_queue", "_append_node", "_append_edge"):
            self.assertFalse(hasattr(Graph, name), name)
        self.assertFalse(hasattr(graph_module, "GraphTransaction"))


class SnapshotReaderTest(NativeCase):
    def test_open_readonly_reads_an_exported_snapshot(self):
        node = self.graph.put_node("Idea", {"text": "kept"}, {"creator": "test"})
        other = self.graph.put_node("Mission", {"goal": "read"}, {"creator": "test"})
        self.graph.put_edge(node.id, other.id, "proposes")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.sqlite3"
            export_snapshot(None, path, graph=self.graph)
            snapshot = Graph.open_readonly(path)
            try:
                self.assertEqual(snapshot.require(node.id).payload, {"text": "kept"})
                self.assertEqual([found.id for _edge, found in snapshot.neighbors(node.id)],
                                 [other.id])
                self.assertTrue(snapshot.verify_integrity()["healthy"])
            finally:
                snapshot.close()


class NoWritableConstructorTest(unittest.TestCase):
    def test_scan_catches_a_seeded_violation(self):
        violating = (
            "from agentos.graph import Graph as Store\n"
            "import agentos.graph\n"
            "from .graph import Graph\n"
            "def open_it(path):\n"
            "    first = Store(path)\n"
            "    second = agentos.graph.Graph(path)\n"
            "    return Graph(path)\n"
        )
        self.assertEqual(writable_graph_calls(violating), [5, 6, 7])
        allowed = (
            "from agentos.graph import Graph\n"
            "from agentos.storage.project_graph import ProjectGraph\n"
            "from agentos.memory_graph import MemoryGraph\n"
            "def open_it(path, database, scope, project):\n"
            "    Graph.open_readonly(path)\n"
            "    ProjectGraph(database, scope, project)\n"
            "    return MemoryGraph()\n"
        )
        self.assertEqual(writable_graph_calls(allowed), [])
        nested = "from ..graph import Graph\nGraph('x')\n"
        self.assertEqual(writable_graph_calls(nested, package="agentos.runner"), [2])
        self.assertEqual(writable_graph_calls(nested, package="agentos.storage.x"), [])

    def test_no_production_module_constructs_a_writable_graph(self):
        violations = []
        for top in SCANNED:
            for path in sorted((REPO_ROOT / top).rglob("*.py")):
                lines = writable_graph_calls(path.read_text(encoding="utf-8"),
                                             package=_package(path))
                violations.extend(f"{path.relative_to(REPO_ROOT)}:{line}" for line in lines)
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
