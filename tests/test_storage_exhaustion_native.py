"""A server-side disk-full error leaves the journal and graph intact and writable.

An admin trigger raises SQLSTATE 53100 (disk_full) on journal inserts, then
on graph_nodes inserts. The write fails with storage.disk_full, verification
stays healthy at the same head, and once the trigger is dropped the same
write completes through the existing graph and through a new Database.

The exhaustion drill proves the same on a real full volume of at most 64 MiB
and survives a cluster restart, or skips with the drill's named reason. A
source check keeps the hermetic drill tests free of process and host path
literals.
"""

from contextlib import contextmanager
from pathlib import Path
import unittest

from agentos.ids import ulid
from agentos.storage import graph as stored_graph, journal
from agentos.storage.database import Database, StorageError
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase


class DiskFullNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        # A journal and graph with history, so an unchanged head is a real claim.
        self.graph.put_node('Event', {'kind': 'fixture.before_exhaustion'}, {'creator': 'fixture'})

    def verified(self):
        """(journal entries, journal head hash, node count), all verified healthy."""
        with self.admin.transaction():
            self.admin.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            entries = journal.verify(self.admin, self.scope.workspace)
            graph = stored_graph.verify(self.admin, self.scope.workspace)
            nodes = self.admin.execute('SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s',
                                       (self.scope.workspace,)).fetchone()[0]
        self.assertTrue(entries['healthy'], entries)
        self.assertTrue(graph['healthy'], graph)
        return entries['entries'], entries['hash'], nodes

    @contextmanager
    def disk_full_on(self, table):
        name = f'fixture_disk_full_{table}'
        self.admin.execute(
            f"CREATE FUNCTION public.{name}() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN "
            "RAISE EXCEPTION USING ERRCODE = 'disk_full', MESSAGE = 'fixture: no space left on device'; END$$;"
            f"CREATE TRIGGER {name} BEFORE INSERT ON agentos.{table} FOR EACH ROW EXECUTE FUNCTION public.{name}()")
        try:
            yield
        finally:
            self.admin.execute(f"DROP TRIGGER {name} ON agentos.{table}; DROP FUNCTION public.{name}()")

    def fresh_graph(self):
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        return ProjectGraph(database, self.scope, self.project)

    def write(self, graph, node_id, label):
        return graph.put_node('Event', {'kind': 'fixture.after_exhaustion', 'label': label},
                              {'creator': 'fixture'}, node_id=node_id)

    def assert_disk_full(self, graph, node_id, label):
        from psycopg.errors import DiskFull

        with self.assertRaises(StorageError) as raised:
            self.write(graph, node_id, label)
        self.assertEqual(str(raised.exception), 'storage.disk_full')
        self.assertIsInstance(raised.exception.__cause__, DiskFull)
        self.assertEqual(raised.exception.__cause__.sqlstate, '53100')

    def test_disk_full_inserts_leave_verified_history_unchanged_and_writable(self):
        for table in ('journal', 'graph_nodes'):
            with self.subTest(table=table):
                before = self.verified()
                existing_id, fresh_id = ulid(), ulid()
                with self.disk_full_on(table):
                    self.assert_disk_full(self.graph, existing_id, table)
                    self.assert_disk_full(self.fresh_graph(), fresh_id, table)
                    self.assertEqual(self.verified(), before)
                self.assertEqual(self.verified(), before)
                self.assertIsNone(self.graph.get(existing_id))

                written = self.write(self.graph, existing_id, table)
                fresh = self.fresh_graph()
                rewritten = self.write(fresh, fresh_id, table)
                entries, head, nodes = self.verified()
                self.assertGreater(entries, before[0])
                self.assertNotEqual(head, before[1])
                self.assertEqual(nodes, before[2] + 2)
                self.assertEqual(self.graph.get(existing_id).digest, written.digest)
                self.assertEqual(fresh.get(fresh_id).digest, rewritten.digest)
                self.assertTrue(self.graph.verify(existing_id))
                self.assertTrue(fresh.verify(fresh_id))


class ExhaustionDrillNativeTest(unittest.TestCase):
    """The drill on a real volume of at most 64 MiB, or its named skip reason."""

    def test_a_full_volume_keeps_verified_history_and_writes_resume_after_a_restart(self):
        from agentos.storage.exhaustion_drill import MAX_VOLUME_BYTES, run_drill
        from tests.native_case import postgres_binaries

        report = run_drill(postgres_binaries())
        if 'skipped' in report:
            self.skipTest(report['skipped'])
        self.assertIn(report['volume'], ('bwrap', 'hdiutil'))
        self.assertLessEqual(report['volume_bytes'], MAX_VOLUME_BYTES)
        self.assertGreater(report['ballast_bytes'], 0)
        self.assertGreater(report['writes_before_full'], 0)
        before, after = report['before_failure'], report['after_failure']
        self.assertEqual(after, before)
        resumed = report['after_resume']
        self.assertEqual(resumed['nodes'], before['nodes'] + 2)
        self.assertGreater(resumed['entries'], before['entries'])
        self.assertNotEqual(resumed['head'], before['head'])
        self.assertIn(report['failed_node'], report['resumed_nodes'])
        self.assertEqual(len(report['resumed_nodes']), 2)
        self.assertEqual(report['after_restart'], resumed)


class HermeticDrillSourceTest(unittest.TestCase):
    """The hermetic drill tests name no process module and no host directory."""

    def test_hermetic_exhaustion_module_avoids_process_and_host_path_literals(self):
        source = (Path(__file__).resolve().parent / 'test_storage_exhaustion.py').read_text()
        for literal in ('subprocess', '/tmp', '/bin/', '/usr/'):
            with self.subTest(literal=literal):
                self.assertNotIn(literal, source)


if __name__ == '__main__':
    unittest.main()
