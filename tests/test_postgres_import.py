"""Transfer-format tests for the snapshot helpers storage importers share.

Source files are SQLite report snapshots exported from a native graph."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agentos import postgres_import
from agentos.graph import Graph
from agentos.postgres_import import _private_snapshot, _row_digest, _source_rows
from tests.native_case import NativeCase

ROOT = Path(__file__).resolve().parents[1]


class PostgresImportFormatTest(unittest.TestCase):
    def digest(self, rows):
        digest = hashlib.sha256()
        for row in rows:
            _row_digest(digest, row)
        return digest.hexdigest()

    def test_canonical_text_is_not_normalized(self):
        self.assertNotEqual(self.digest([('{"a":1}',)]),
                            self.digest([('{ "a": 1 }',)]))
        self.assertNotEqual(self.digest([("ab", "c")]),
                            self.digest([("a", "bc")]))
        self.assertNotEqual(self.digest([("a",), ("b",)]),
                            self.digest([("b",), ("a",)]))

    def test_unicode_and_null_are_distinct(self):
        self.assertEqual(self.digest([("é 😃", None)]),
                         self.digest([("é 😃", None)]))
        self.assertNotEqual(self.digest([(None,)]), self.digest([("null",)]))

    def test_standalone_graph_importer_is_gone(self):
        for name in ("import_graph", "main", "_copy_table"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(postgres_import, name))

    def test_rehearsal_keeps_only_shared_fixture_helpers(self):
        text = (ROOT / "tools" / "postgres_rehearsal.py").read_text(encoding="utf-8")
        for name in ("rehearse", "main"):
            with self.subTest(removed=name):
                self.assertNotRegex(text, rf"(?m)^def {name}\(")
        self.assertNotIn("postgres_import", text)
        self.assertNotIn("__main__", text)
        for name in ("proof_cli", "native_fixture", "scoped_identity", "bound_approval",
                     "mission_services", "restored_native_fixture"):
            with self.subTest(kept=name):
                self.assertRegex(text, rf"(?m)^def {name}\(")


class SnapshotSourceReadTest(NativeCase):
    """The helpers read SQLite report snapshots exported from a native graph,
    never a writable SQLite graph."""

    def export(self):
        from agentos.storage.report_snapshot import export_snapshot
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name) / "graph.sqlite3"
        export_snapshot(None, path, graph=self.graph)
        return path

    def open(self, path):
        graph = Graph.open_readonly(path)
        self.addCleanup(graph.close)
        return graph

    def test_node_insertion_order_and_exact_payload_survive_source_read(self):
        first = self.graph.put_node("Evidence", {"unicode": "é 😃"},
                                    {"creator": "fixture"})
        second = self.graph.put_node("Evidence", {"order": 2}, {"creator": "fixture"})
        snapshot = self.open(self.export())
        rows = [row for row in _source_rows(snapshot.operational(), "nodes")
                if row["id"] in (first.id, second.id)]
        self.assertEqual([row["id"] for row in rows], [first.id, second.id])
        self.assertLess(rows[0]["source_order"], rows[1]["source_order"])
        self.assertEqual(rows[0]["payload"], snapshot.operational().execute(
            "SELECT payload FROM nodes WHERE id=?", (first.id,)).fetchone()[0])

    def test_unknown_source_columns_are_not_silently_discarded(self):
        self.graph.put_node("Evidence", {"original": True}, {"creator": "fixture"})
        path = self.export()
        # A foreign file: a later schema added a column this reader does not know.
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("ALTER TABLE nodes ADD COLUMN future TEXT")
            conn.commit()
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        with self.assertRaisesRegex(ValueError, "unsupported_source_columns"):
            _source_rows(conn, "nodes")

    def test_private_copy_does_not_follow_later_source_writes(self):
        self.graph.put_node("Evidence", {"original": True}, {"creator": "fixture"})
        path = self.export()
        with _private_snapshot(path) as snapshot:
            # Another process appends to the source archive after the copy.
            with closing(sqlite3.connect(path)) as conn:
                columns = [row[1] for row in conn.execute("PRAGMA table_info(nodes)")]
                copied = ",".join("'later'" if name == "id" else name for name in columns)
                conn.execute(f"INSERT INTO nodes ({','.join(columns)}) SELECT {copied} "
                             "FROM nodes WHERE type='Evidence'")
                conn.commit()
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM nodes WHERE type='Evidence'").fetchone()[0], 2)
            self.assertEqual(len(snapshot.nodes_of_type("Evidence")), 1)
            self.assertTrue(snapshot.verify_integrity()["healthy"])

if __name__ == "__main__":
    unittest.main()
