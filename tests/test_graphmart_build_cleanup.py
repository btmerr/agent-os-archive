"""A graphmart build leaves only its published mart, never its temporary files.

Every build here uses disposable files: the PostgreSQL export is stubbed with
a copied SQLite fixture, so no database server or network is needed.
"""

from __future__ import annotations

from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from agentos import graphmart_incremental

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_NAME = "graphmart.sqlite3"
#: Files beside the mart that belong to someone else, including names shaped
#: like another build's temporary database and journal.
UNRELATED = ("notes.txt", f".{OUTPUT_NAME}.someone-else.tmp",
             f".{OUTPUT_NAME}.someone-else.tmp-journal", f"{OUTPUT_NAME}.bak")


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "graphmart_cleanup_tool", ROOT / "tools/graphmart.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Injected(Exception):
    """The original failure a build must propagate unchanged."""


def persist_journal():
    """Keep the temporary mart's rollback journal on disk after commit and close."""
    seed = graphmart_incremental.seed

    def persisting(output, mart, root, sources):
        mart.execute("PRAGMA journal_mode=PERSIST")
        return seed(output, mart, root, sources)

    return mock.patch.object(graphmart_incremental, "seed", persisting)


class GraphMartBuildCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.root = base / "state"
        self.root.mkdir()
        # The state root selects PostgreSQL; its export is the fixture below.
        (self.root / "postgres.json").write_text("{}", encoding="utf-8")
        (self.root / "epoch.json").write_text(
            json.dumps({"epoch": 1}), encoding="utf-8")
        self.live = base / "native-export.sqlite3"
        self._source(self.live)
        self.reports = base / "reports"
        self.reports.mkdir()
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        os.environ["AGENTOS_REPORT_ROOT"] = str(self.reports)
        self.enterContext(mock.patch.object(
            self.tool, "snapshot_graph",
            lambda source, target: shutil.copyfile(self.live, target)))
        self.marts = base / "marts"
        self.marts.mkdir()
        self.output = self.marts / OUTPUT_NAME
        for name in UNRELATED:
            (self.marts / name).write_text(f"unrelated {name}", encoding="utf-8")

    @staticmethod
    def _source(path: Path) -> None:
        connection = sqlite3.connect(path)
        connection.executescript("""
        CREATE TABLE nodes (
          id TEXT PRIMARY KEY, type TEXT NOT NULL, payload TEXT NOT NULL,
          provenance TEXT NOT NULL, digest TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE edges (
          id INTEGER PRIMARY KEY AUTOINCREMENT, src TEXT NOT NULL,
          dst TEXT NOT NULL, type TEXT NOT NULL, kind TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE missions (mission_id TEXT PRIMARY KEY, state TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('report_source', 'postgresql-fixture');
        INSERT INTO nodes VALUES ('mission-1', 'Mission', '{"goal": "ship"}',
          '{"creator": "test"}', 'digest-1', '2026-11-01T00:00:00Z');
        INSERT INTO nodes VALUES ('run-1', 'Run', '{"engine": "claude"}',
          '{"creator": "test"}', 'digest-2', '2026-11-01T00:05:00Z');
        INSERT INTO edges(src,dst,type,kind,created_at) VALUES
          ('mission-1', 'run-1', 'executed_as', 'asserted', '2026-11-01T00:05:00Z');
        INSERT INTO missions VALUES ('mission-1', 'MERGED');
        """)
        connection.commit()
        connection.close()

    def _build(self, *patches):
        """Build with every SQLite connection tracked and cleanup observed.

        ``self.opened`` holds every connection the build acquired and
        ``self.cleanups`` the open connections seen at each cleanup call.
        """
        connect = sqlite3.connect
        discard = self.tool._discard_build_files
        self.opened: list[sqlite3.Connection] = []
        self.cleanups: list[list[sqlite3.Connection]] = []

        def tracked(*args, **kwargs):
            connection = connect(*args, **kwargs)
            self.opened.append(connection)
            return connection

        def observed(temporary, **kwargs):
            self.cleanups.append(
                [item for item in self.opened if not self._closed(item)])
            return discard(temporary, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                self.tool.sqlite3, "connect", side_effect=tracked))
            stack.enter_context(mock.patch.object(
                self.tool, "_discard_build_files", side_effect=observed))
            for patch in patches:
                stack.enter_context(patch)
            return self.tool.build_mart(self.root, self.output)

    @staticmethod
    def _closed(connection: sqlite3.Connection) -> bool:
        try:
            connection.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            return True
        return False

    def _build_files(self) -> list[str]:
        return sorted(path.name for path in self.marts.iterdir()
                      if path.name not in UNRELATED and path.name != OUTPUT_NAME)

    def assertResourcesReleased(self) -> None:
        # One cleanup ran, after every acquired connection was closed.
        self.assertEqual(self.cleanups, [[]])
        self.assertTrue(all(self._closed(item) for item in self.opened))

    def assertOnlyPublishedAndUnrelatedFiles(self) -> None:
        self.assertEqual(self._build_files(), [])
        self.assertTrue(self.output.is_file())
        for name in UNRELATED:
            self.assertEqual((self.marts / name).read_text(encoding="utf-8"),
                             f"unrelated {name}")
        self.assertEqual(list(self.reports.iterdir()), [])

    def assertReadableMart(self) -> None:
        mart = sqlite3.connect(self.output.as_uri() + "?mode=ro", uri=True)
        try:
            metadata = dict(mart.execute("SELECT key,value FROM mart_metadata"))
            nodes = mart.execute("SELECT count(*) FROM nodes").fetchone()[0]
            integrity = mart.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            mart.close()
        self.assertEqual(metadata["schema"], self.tool.MART_SCHEMA)
        self.assertEqual(nodes, 2)
        self.assertEqual(integrity, "ok")

    def test_successful_build_publishes_readable_mart_and_leaves_no_build_files(self):
        for attempt in ("full", "incremental"):
            with self.subTest(attempt=attempt):
                result = self._build(persist_journal())
                self.assertEqual(result["refresh_mode"], attempt)
                self.assertEqual(result["counts"]["nodes"], 2)
                self.assertResourcesReleased()
                self.assertReadableMart()
                self.assertOnlyPublishedAndUnrelatedFiles()

    def test_injected_failures_remove_build_files_and_keep_published_mart(self):
        self._build()
        published = self.output.read_bytes()
        load_rows = self.tool._load_rows
        observed: dict[str, list[str]] = {}
        failure = Injected()

        def fail(stage):
            observed[stage] = self._build_files()
            raise failure

        def seeded_then_fail(output, mart, root, sources):
            # The temporary database exists and holds an uncommitted write.
            mart.execute("PRAGMA journal_mode=PERSIST")
            mart.execute("CREATE TABLE partial (value TEXT)")
            mart.execute("INSERT INTO partial VALUES ('half-built')")
            fail("after_temporary_creation")

        def load_then_fail(*args):
            load_rows(*args)
            fail("during_load")

        stages = {
            "after_temporary_creation": lambda: [mock.patch.object(
                graphmart_incremental, "seed", seeded_then_fail)],
            "during_load": lambda: [persist_journal(), mock.patch.object(
                self.tool, "_load_rows", load_then_fail)],
            "before_publication": lambda: [persist_journal(), mock.patch.object(
                self.tool.os, "replace",
                side_effect=lambda *args: fail("before_publication"))],
        }
        for stage, patches in stages.items():
            with self.subTest(stage=stage):
                failure = Injected(stage)
                with self.assertRaises(Injected) as caught:
                    self._build(*patches())
                self.assertIs(caught.exception, failure)
                self.assertResourcesReleased()
                self.assertEqual(self.output.read_bytes(), published)
                self.assertReadableMart()
                self.assertOnlyPublishedAndUnrelatedFiles()
                # The failure really left this build's database and journal.
                database, journal = observed[stage]
                self.assertTrue(database.startswith(f".{OUTPUT_NAME}.")
                                and database.endswith(".tmp"), database)
                self.assertEqual(journal, database + "-journal")

    def test_cleanup_error_never_replaces_the_original_failure(self):
        failure = Injected("original")
        failed = False
        unlink = Path.unlink

        def load_fails(*args):
            nonlocal failed
            failed = True
            raise failure

        def refusing(path, *args, **kwargs):
            if failed and path.parent == self.marts:
                raise PermissionError(f"cleanup refused for {path.name}")
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refusing), \
                self.assertRaises(Injected) as caught:
            self._build(mock.patch.object(self.tool, "_load_rows", load_fails))
        self.assertIs(caught.exception, failure)
        self.assertResourcesReleased()
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
