"""Report snapshots copy only what changed since the last export.

The infra watchdog exported the whole graph every two minutes (about
550,000 rows a tick in production). These tests count the rows each export
reads from PostgreSQL and prove the cached result equals a full export.
"""

from contextlib import closing
import json
import os
import time
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from psycopg.errors import InsufficientPrivilege

from agentos.storage import report_snapshot
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.report_snapshot import export_snapshot
from tests.native_case import NativeCase


def contents(path):
    with closing(sqlite3.connect(path)) as conn:
        tables = {table: conn.execute(f'SELECT rowid,* FROM {table} ORDER BY rowid').fetchall()
                  for table in ('nodes', 'edges', 'missions', 'mission_workflow', 'planning_jobs',
                                'sqlite_sequence')}
        meta = dict(conn.execute('SELECT key,value FROM meta ORDER BY rowid'))
    source = json.loads(meta.pop('report_source'))
    source.pop('observed_at')
    return tables, meta, source


class ReportSnapshotCacheTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(prefix='aos-report-cache-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.copies = []
        copy = report_snapshot._copy

        def counted(conn, output, scope, projects, table, *rest, **named):
            rows = copy(conn, output, scope, projects, table, *rest, **named)
            self.copies.append((table, rest[-1] is not None, rows))
            return rows
        patcher = mock.patch.object(report_snapshot, '_copy', counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mission('m-one')
        node = self.graph.put_node('Event', {'kind': 'fixture'}, {'creator': 'fixture'})
        self.graph.put_edge('m-one', node.id, 'produced')

    def native_marker(self):
        """A private native-backend marker for this fixture's database, as the core writes it."""
        credentials = self.root / 'dsn'
        credentials.write_text(self.runtime_dsn)
        credentials.chmod(0o600)
        host = self.identities.host(self.scope.workspace, 'fixture')
        marker = self.root / 'postgres.json'
        marker.write_text(json.dumps(dict(
            version=1, workspace=str(self.scope.workspace), principal=str(self.scope.principal),
            project=str(self.project), host=str(host), dsn_file=str(credentials),
            blobs_dir=str(self.root / 'blobs'))))
        marker.chmod(0o600)
        return marker

    def export(self, name, *, graph=None, cache=True):
        self.copies.clear()
        export_snapshot(self.root if cache else None, self.root / name, graph=graph or self.graph)
        return self.root / name

    def test_same_journal_head_reads_no_rows(self):
        first = self.export('first.sqlite3')
        self.assertEqual({table for table, _, _ in self.copies},
                         {'nodes', 'edges', 'missions', 'mission_workflow', 'planning_jobs'})
        self.assertFalse(any(incremental for _, incremental, _ in self.copies))
        # A consumer may write to its own file; the cached export stays intact.
        with closing(sqlite3.connect(first)) as conn, conn:
            conn.execute("DELETE FROM nodes")
        second = self.export('second.sqlite3')
        self.assertEqual(self.copies, [])
        self.assertEqual(contents(second), contents(self.export('full.sqlite3', cache=False)))
        self.assertEqual(second.stat().st_mode & 0o777, 0o600)

    def test_appended_rows_are_copied_and_equal_a_full_export(self):
        self.export('first.sqlite3')
        node = self.graph.put_node('Event', {'kind': 'later'}, {'creator': 'fixture'})
        self.graph.put_edge('m-one', node.id, 'produced')
        self.advance('m-one', ('APPROVED', 'approve'))
        hidden = ProjectGraph(self.database, self.scope, self.private)
        hidden.put_node('Event', {'kind': 'other project'}, {'creator': 'fixture'})
        second = self.export('second.sqlite3')
        appended = {table: rows for table, incremental, rows in self.copies if incremental}
        # The transition adds its own Event node and produced edge.
        self.assertEqual(appended, {'nodes': 2, 'edges': 2})
        full = contents(self.export('full.sqlite3', cache=False))
        self.assertEqual(contents(second), full)
        # The cache itself was extended, so the next tick reads nothing.
        third = self.export('third.sqlite3')
        self.assertEqual(self.copies, [])
        self.assertEqual(contents(third), full)

    def test_changed_history_or_age_falls_back_to_a_full_export(self):
        changes = (lambda stored: stored['tails']['node'].__setitem__(2, 'replaced'),
                   lambda stored: stored['tails']['edge'].__setitem__(3, 'replaced'),
                   lambda stored: stored.__setitem__('full_at', stored['full_at'] - report_snapshot.FULL_EXPORT_SECONDS))
        for number, change in enumerate(changes):
            self.export(f'first-{number}.sqlite3')
            index = next((self.root / report_snapshot.CACHE_DIRECTORY).glob('*.json'))
            stored = json.loads(index.read_text())
            change(stored)
            index.write_text(json.dumps(stored))
            second = self.export(f'second-{number}.sqlite3')
            self.assertEqual([(table, incremental) for table, incremental, _ in self.copies],
                             [('nodes', False), ('edges', False), ('missions', False), ('mission_workflow', False),
                              ('planning_jobs', False)])
            self.assertEqual(contents(second), contents(self.export(f'full-{number}.sqlite3', cache=False)))

    def test_grown_export_reads_no_journal_for_a_known_mission_decision(self):
        def decided(mission_id):
            decision = self.graph.put_node('Decision', {'kind': 'review_question', 'options': ['yes']},
                                           {'creator': 'fixture'})
            self.workflow.create(self.scope, self.project, mission_id=mission_id, goal='useful work',
                                 key=mission_id, decision_id=decision.id)
            return decision.id

        def decisions(path):
            with closing(sqlite3.connect(path)) as conn:
                return dict(conn.execute('SELECT mission_id,decision_id FROM missions'))

        first = decided('m-first')
        self.export('first.sqlite3')
        later = decided('m-later')
        full = contents(self.export('full.sqlite3', cache=False))
        self.assertEqual(decisions(self.root / 'full.sqlite3'), {'m-one': None, 'm-first': first, 'm-later': later})
        # The cached value is used as is: the journal is read only for a
        # Mission the cache does not hold, or holds without a decision.
        cached = next((self.root / report_snapshot.CACHE_DIRECTORY).glob('*.sqlite3'))
        with closing(sqlite3.connect(cached)) as conn, conn:
            conn.execute("UPDATE missions SET decision_id='from-cache' WHERE mission_id='m-first'")
        second = self.export('second.sqlite3')
        self.assertEqual(decisions(second), {'m-one': None, 'm-first': 'from-cache', 'm-later': later})
        with closing(sqlite3.connect(second)) as conn, conn:
            conn.execute("UPDATE missions SET decision_id=? WHERE mission_id='m-first'", (first,))
        self.assertEqual(contents(second), full)

    def test_settled_queued_idea_plans_name_their_mission(self):
        from agentos import brain_delegation
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        blobs = BlobStore(self.root / 'blobs')
        graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        # Its own store instance, so only the export's blob reads are counted.
        jobs = JobStore(self.database, BlobStore(self.root / 'blobs'))

        def job(job_id, *, kind='plan_queued_idea', settle=True, idea='idea-1', mission='m-one'):
            jobs.accept(self.scope, self.project, job_id=job_id, kind=kind, request={'idea_id': idea})
            claim = jobs.claim(self.scope, self.project, job_id, expected_version=0)
            if settle:
                jobs.finish(self.scope, self.project, job_id, claim['token'], result={'mission_id': mission})

        def resolved(path, job_id, idea_id='idea-1'):
            with closing(sqlite3.connect(path)) as conn:
                conn.row_factory = sqlite3.Row
                return brain_delegation.settled_job_mission_id(conn, job_id, idea_id=idea_id)

        reads = []
        read = blobs.read
        blobs.read = lambda reference: reads.append(reference['sha256']) or read(reference)
        job('settled')
        first = self.export('first.sqlite3', graph=graph)
        self.assertEqual(resolved(first, 'settled'), 'm-one')
        self.assertIsNone(resolved(first, 'settled', 'another-idea'))
        self.assertEqual(len(reads), 2, "the first export reads the settled request and result")
        job('running', settle=False)
        job('other-kind', kind='new_idea')
        job('later', idea='idea-2', mission='m-two')
        # The grown cache refreshes the job table like the mission rows, but
        # reads blobs only for the newly settled job.
        reads.clear()
        second = self.export('second.sqlite3', graph=graph)
        self.assertEqual([resolved(second, name) for name in ('settled', 'running', 'other-kind')],
                         ['m-one', None, None])
        self.assertEqual(resolved(second, 'later', 'idea-2'), 'm-two')
        self.assertEqual(len(reads), 2, "a cached export re-reads no blob it already holds")
        reads.clear()
        self.assertEqual(contents(second), contents(self.export('full.sqlite3', graph=graph, cache=False)))
        self.assertEqual(len(reads), 4, "a full export reads every settled job's blobs")
        # Without the blob store the job stays unresolved, as before it was exported.
        self.assertIsNone(resolved(self.export('no-blobs.sqlite3', cache=False), 'settled'))
        # The native backend marker names the blob directory itself.
        from agentos.report_graph import current_graph_snapshot
        with mock.patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(self.native_marker())}):
            with current_graph_snapshot(self.root) as snapshot:
                self.assertEqual(resolved(snapshot, 'later', 'idea-2'), 'm-two')

    def test_cached_export_repeats_access_checks(self):
        owner = ProjectGraph(self.database, self.scope, self.private)
        self.export('owner.sqlite3', graph=owner)
        with self.assertRaises(InsufficientPrivilege):
            self.export('reader.sqlite3', graph=self.reader_graph(self.private))
        self.assertFalse((self.root / 'reader.sqlite3').exists())

    def test_report_root_holds_the_cache_and_the_report_copies(self):
        from agentos.report_graph import current_graph_snapshot
        memory = self.root / 'memory'
        memory.mkdir()
        marker = self.native_marker()
        with mock.patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(marker),
                                          report_snapshot.REPORT_ROOT_ENV: str(memory)}):
            with current_graph_snapshot(self.root) as snapshot:
                self.assertEqual(snapshot.parent.parent, memory)
                self.assertTrue(contents(snapshot)[0]['nodes'])
        self.assertTrue(list((memory / report_snapshot.CACHE_DIRECTORY).glob('*.sqlite3')))
        self.assertFalse((self.root / report_snapshot.CACHE_DIRECTORY).exists())

    def test_unchanged_report_is_a_hard_link_to_the_cache_not_a_copy(self):
        first = self.export('first.sqlite3')
        second = self.export('second.sqlite3')
        cached = next((self.root / report_snapshot.CACHE_DIRECTORY).glob('*.sqlite3'))
        self.assertEqual(os.stat(second).st_ino, os.stat(cached).st_ino)
        self.assertNotEqual(os.stat(first).st_ino, os.stat(cached).st_ino)
        self.assertEqual(contents(first), contents(second))

    def test_changed_export_grows_the_cache_in_place_and_shares_it(self):
        self.export('first.sqlite3')
        cached = next((self.root / report_snapshot.CACHE_DIRECTORY).glob('*.sqlite3'))
        before = cached.stat().st_size
        node = self.graph.put_node('Event', {'kind': 'later'}, {'creator': 'fixture'})
        self.graph.put_edge('m-one', node.id, 'produced')
        clones = []
        clone = report_snapshot._clone
        with mock.patch.object(report_snapshot, '_clone',
                               lambda *a, **k: clones.append(k.get('share')) or clone(*a, **k)):
            second = self.export('second.sqlite3')
        self.assertEqual(clones, [True], "no byte copy of the cached file, only a link")
        self.assertEqual(os.stat(second).st_ino, os.stat(cached).st_ino)
        self.assertEqual({table: rows for table, incremental, rows in self.copies if incremental},
                         {'nodes': 1, 'edges': 1})
        self.assertLess(cached.stat().st_size - before, 1024 * 1024, "the cache grew by the delta only")
        self.assertEqual(contents(second), contents(self.export('full.sqlite3', cache=False)))
        self.assertEqual(self.export('third.sqlite3') and self.copies, [], "the index recorded the growth")

    def test_a_cache_a_reader_holds_falls_back_to_the_copy_path(self):
        self.export('first.sqlite3')
        node = self.graph.put_node('Event', {'kind': 'later'}, {'creator': 'fixture'})
        self.graph.put_edge('m-one', node.id, 'produced')
        with mock.patch.object(report_snapshot, '_grow_in_place', return_value=None):
            second = self.export('second.sqlite3')
        cached = next((self.root / report_snapshot.CACHE_DIRECTORY).glob('*.sqlite3'))
        self.assertNotEqual(os.stat(second).st_ino, os.stat(cached).st_ino)
        self.assertEqual(contents(second), contents(self.export('full.sqlite3', cache=False)))

    def test_old_exports_no_index_names_are_swept(self):
        self.export('first.sqlite3')
        directory = self.root / report_snapshot.CACHE_DIRECTORY
        orphan, fresh = directory / 'abandoned.0.sqlite3', directory / 'starting.0.sqlite3'
        for path in (orphan, fresh):
            path.write_bytes(b'x')
        old = time.time() - report_snapshot.UNREFERENCED_EXPORT_SECONDS - 60
        os.utime(orphan, (old, old))
        self.assertEqual(report_snapshot.sweep_unreferenced(directory), ['abandoned.0.sqlite3'])
        self.assertTrue(fresh.exists(), "a young file may be another scope's export in progress")
        self.assertTrue(list(directory.glob('*.json')) and len(list(directory.glob('*.sqlite3'))) == 2)

    def test_a_workspace_export_merges_projects_in_global_order(self):
        # Each project is read in its own index order and the streams are
        # merged, so rows across projects keep the one global order a single
        # sorted query gave (2026-11-28: that sort timed the watchdog out).
        from agentos.report_graph import current_graph_snapshot
        other = ProjectGraph(self.database, self.scope, self.private)
        created = [graph.put_node('Event', {'kind': f'interleaved {index}'}, {'creator': 'fixture'}).id
                   for index, graph in enumerate([self.graph, other] * 3)]
        with mock.patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(self.native_marker())}):
            with current_graph_snapshot(self.root) as snapshot:
                with closing(sqlite3.connect(snapshot)) as conn:
                    ids = [row[0] for row in conn.execute('SELECT id FROM nodes ORDER BY rowid')]
        self.assertEqual([node for node in ids if node in created], created)
        self.assertEqual(self.copies[0][0], 'nodes')

    def test_watchdog_snapshot_reuses_the_cache_between_ticks(self):
        from agentos.report_graph import current_graph_snapshot
        marker = self.native_marker()
        ticks = []
        with mock.patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(marker)}):
            for _ in range(2):
                self.copies.clear()
                with current_graph_snapshot(self.root) as snapshot:
                    ticks.append((list(self.copies), contents(snapshot)))
                self.assertFalse(snapshot.exists())
        self.assertEqual(len(ticks[0][0]), 5)
        self.assertEqual(ticks[1][0], [])
        self.assertEqual(ticks[0][1], ticks[1][1])
        self.assertEqual(len(ticks[1][1][2]['projects']), 2)


class OrphanedReportDirectoryTest(__import__("unittest").TestCase):
    """A report killed mid-run leaves its 1.2 GB snapshot behind; the next report sweeps it (2026-10-14)."""

    def test_sweep_removes_only_dead_or_overage_report_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def report_dir(name, owner=None, age=0.0):
                path = root / name
                path.mkdir()
                if owner is not None:
                    (path / report_snapshot.REPORT_OWNER_FILE).write_text(str(owner))
                stamp = 1_000_000.0 - age
                os.utime(path, (stamp, stamp))
                return path
            dead = report_dir("agentos-observation-dead", owner=2**22 + 12345)
            live = report_dir("agentos-observation-live", owner=os.getpid())
            legacy_recent = report_dir("aos-scoreboard-recent", age=60)
            legacy_old = report_dir("agentos-report-old", age=report_snapshot.ORPHANED_REPORT_SECONDS + 1)
            stale_live = report_dir("agentos-report-graph-stale", owner=os.getpid(),
                                    age=report_snapshot.ORPHANED_REPORT_SECONDS + 1)
            unrelated = report_dir("report-snapshots", age=report_snapshot.ORPHANED_REPORT_SECONDS + 1)
            with mock.patch("os.kill", side_effect=lambda pid, signal: (_ for _ in ()).throw(
                    ProcessLookupError()) if pid != os.getpid() else None):
                removed = report_snapshot.sweep_orphaned_report_directories(root, now=1_000_000.0)
            self.assertEqual(sorted(removed), sorted([dead.name, legacy_old.name, stale_live.name]))
            self.assertTrue(live.exists() and legacy_recent.exists() and unrelated.exists())

    def test_report_directory_records_its_owner_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            with report_snapshot.report_directory("agentos-observation-", directory) as made:
                owner = Path(made) / report_snapshot.REPORT_OWNER_FILE
                self.assertEqual(owner.read_text(), str(os.getpid()))
            self.assertFalse(Path(made).exists())


class KnownBodyBudgetTest(unittest.TestCase):
    def test_bodies_past_the_budget_are_read_from_the_store(self):
        import hashlib
        import sqlite3
        from unittest import mock
        from agentos.storage import report_snapshot
        output = sqlite3.connect(':memory:')
        output.execute('CREATE TABLE jobs (id TEXT, request_ref TEXT, result_ref TEXT)')
        small, large = 'a' * 10, 'b' * 100
        output.execute('INSERT INTO jobs VALUES (?,?,?)', ('1', small, large))

        class Store:
            reads = []

            def read(self, reference):
                self.reads.append(reference['sha256'])
                return b'from-store'

        store = Store()
        with mock.patch.object(report_snapshot, 'KNOWN_BODY_BUDGET', 50):
            reader = report_snapshot._known_bodies(output, 'jobs', 'id,request_ref,result_ref', store)
        small_ref = {'sha256': hashlib.sha256(small.encode()).hexdigest()}
        large_ref = {'sha256': hashlib.sha256(large.encode()).hexdigest()}
        self.assertEqual(reader.read(small_ref), small.encode())
        self.assertEqual(reader.read(large_ref), b'from-store')
        self.assertEqual(store.reads, [large_ref['sha256']])
