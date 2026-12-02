"""Native evidence for the workspace writer lease on a disposable cluster."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock

from agentos.storage import writer_fence
from tests.native_case import NativeCase


class WriterFenceNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        # Table creation is an administrator step (the runtime role owns no
        # DDL); the lease itself is exercised through the runtime scope.
        writer_fence.install(self.admin)
        self.admin.execute(
            "GRANT SELECT, INSERT, UPDATE ON agentos.workspace_writer_leases TO aos_runtime")
        self.admin.commit()

    def _conn(self):
        return self.database.transaction(self.scope)

    def test_concurrent_first_acquisition_has_one_holder_and_one_refusal(self):
        rendezvous = Barrier(2, timeout=5)

        class ConcurrentInsert:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, query, arguments):
                if query.startswith("INSERT INTO agentos.workspace_writer_leases"):
                    rendezvous.wait()
                return self.conn.execute(query, arguments)

        def attempt(holder):
            with self._conn() as conn:
                try:
                    return writer_fence.acquire(
                        ConcurrentInsert(conn), self.scope.workspace,
                        holder_id=holder, host=holder, now=1000.0)
                except writer_fence.LeaseHeldError as error:
                    return error

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, ("a", "b")))
        grants = [result for result in outcomes if isinstance(result, dict)]
        refusals = [result for result in outcomes
                    if isinstance(result, writer_fence.LeaseHeldError)]
        self.assertEqual(len(grants), 1, outcomes)
        self.assertEqual(len(refusals), 1, outcomes)
        self.assertEqual(grants[0]["epoch"], 0)
        self.assertEqual(refusals[0].holder_id, grants[0]["holder_id"])
        with self._conn() as conn:
            row = conn.execute(
                "SELECT holder_id, epoch FROM agentos.workspace_writer_leases "
                "WHERE workspace_id=%s", (self.scope.workspace,)).fetchone()
        self.assertEqual(row, {"holder_id": grants[0]["holder_id"], "epoch": 0})

    def test_lease_round_trip_refusal_and_fence(self):
        workspace = self.scope.workspace
        with self._conn() as conn:
            first = writer_fence.acquire(conn, workspace, holder_id="a", host="jammy", now=1000.0)
        self.assertEqual(first["epoch"], 0)
        with self._conn() as conn:
            with self.assertRaises(writer_fence.LeaseHeldError) as held:
                writer_fence.acquire(conn, workspace, holder_id="b", host="fly", now=1010.0)
        self.assertEqual((held.exception.holder_id, held.exception.host), ("a", "jammy"))
        with self._conn() as conn:
            renewed = writer_fence.heartbeat(conn, workspace, epoch=0, now=1020.0)
        self.assertEqual(renewed["heartbeat_at"], 1020.0)
        stale_at = 1020.0 + writer_fence.LEASE_TIMEOUT_SECONDS + 1
        with self._conn() as conn:
            second = writer_fence.acquire(conn, workspace, holder_id="b", host="fly", now=stale_at)
        self.assertEqual((second["epoch"], second["holder_id"]), (1, "b"))
        for epoch in (0, 2):
            with self.subTest(rejected_epoch=epoch), self._conn() as conn:
                with self.assertRaises(writer_fence.StaleEpochError):
                    writer_fence.heartbeat(conn, workspace, epoch=epoch, now=stale_at + 1)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT holder_id, epoch, heartbeat_at FROM agentos.workspace_writer_leases "
                "WHERE workspace_id=%s", (workspace,)).fetchone()
        self.assertEqual((row["holder_id"], row["epoch"], row["heartbeat_at"]), ("b", 1, stale_at))


class PlanningReadFenceNativeTest(NativeCase):
    """Real planning leases and journal writes in the disposable native store."""

    OPERATIONS = ('get', 'neighbors', 'nodes_of_type', 'usage',
                  'work_snapshot', 'work_dependency', 'work_facts', 'work_cache')

    def setUp(self):
        super().setUp()
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        temporary = TemporaryDirectory(prefix='planning-read-fence-')
        self.addCleanup(temporary.cleanup)
        self.blobs = BlobStore(Path(temporary.name))
        self.jobs = JobStore(self.database, self.blobs)
        self.node = self.graph.put_node('Mission', {'goal':'held-read fixture'}, {'creator':'fixture'})
        self.child = self.graph.put_node('Evidence', {'detail':'retained fixture'}, {'creator':'fixture'})
        self.graph.put_edge(self.node.id, self.child.id, 'derived_from')
        self.usage_run = self.graph.put_node('Run', {}, {'creator': 'fixture'})
        usage = self.graph.put_node('Event', {'kind': 'run.usage', 'wall_time_seconds': 3}, {'creator': 'fixture'})
        self.graph.put_edge(self.usage_run.id, usage.id, 'produced')
        from agentos.storage.work_reads import snapshot
        self.work_boundary = snapshot(self.graph)

    def attempt(self, name):
        from agentos.storage.planning_attempt import PlanningAttempt
        self.jobs.accept(self.scope, self.project, job_id=name, kind='fixture', request={})
        claim = self.jobs.claim(self.scope, self.project, name, expected_version=0)
        return PlanningAttempt(self.database, self.blobs, self.scope, self.project, name, claim['token'])

    def operation(self, bound, name):
        if name.startswith('work_'):
            from types import SimpleNamespace
            from agentos.storage import work_reads
            from agentos.work_product import WorkProduct
            from agentos.intent_trace import WORK_LIFECYCLE_EDGES
            return {'work_snapshot': lambda: work_reads.snapshot(bound),
                'work_dependency': lambda: work_reads.dependency_key(bound, self.work_boundary),
                'work_facts': lambda: work_reads.facts(bound, self.work_boundary, WORK_LIFECYCLE_EDGES),
                'work_cache': lambda: bound.database.work_observations.context(
                    WorkProduct(SimpleNamespace(graph=bound)), self.work_boundary)}[name]
        if name == 'usage':
            from agentos.usage import run_usage_head
            return lambda: run_usage_head(bound, self.usage_run)
        if name == 'get':
            return lambda: bound.get(self.node.id)
        if name == 'neighbors':
            return lambda: bound.neighbors(self.node.id, edge_type='derived_from')
        return lambda: bound.nodes_of_type('Mission', limit=100)

    def held_read(self, name, callback):
        """Hold the actual read transaction until the concurrent callback completes."""
        from agentos.storage import graph, project_graph, work_reads, work_observation
        attempt = self.attempt(name)
        bound = attempt.graph()
        module = project_graph if name in {'nodes_of_type', 'usage'} else graph
        if name.startswith('work_'):
            module = work_observation if name == 'work_cache' else work_reads
        attribute = 'require_project' if name.startswith('work_') else '_node'
        decode = getattr(module, attribute)
        entered, release = threading.Event(), threading.Event()
        reader_thread = []
        def retained(*args, **kwargs):
            value = decode(*args, **kwargs)
            if reader_thread and threading.get_ident() == reader_thread[0] and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise AssertionError('held reader was not released')
            return value
        def read():
            reader_thread.append(threading.get_ident())
            return self.operation(bound, name)()
        with ThreadPoolExecutor(max_workers=2) as pool, mock.patch.object(module, attribute, side_effect=retained):
            reader = pool.submit(read)
            try:
                self.assertTrue(entered.wait(5), 'Read did not reach materialization')
                callback(pool, reader, attempt)
            finally:
                release.set()
            return reader

    def test_each_legacy_read_releases_the_workspace_journal_writer_lock(self):
        for name in self.OPERATIONS:
            with self.subTest(name=name):
                def writer(pool, reader, attempt):
                    future = pool.submit(self.graph.put_node, 'Event',
                        {'kind':'concurrent-writer', 'read':name}, {'creator':'fixture'})
                    written = future.result(timeout=3)
                    self.assertIsNotNone(written)
                    self.assertFalse(reader.done(), 'Writer completed only after the read was released')
                self.assertIsNotNone(self.held_read(name, writer).result(timeout=1))

    def test_lease_loss_during_each_read_refuses_the_materialized_result(self):
        from agentos.storage.database import StorageError
        for name in self.OPERATIONS:
            with self.subTest(name=name):
                def finish(pool, reader, attempt):
                    pool.submit(self.jobs.finish, self.scope, self.project, name,
                                attempt.token, result={'fixture':'done'}).result(timeout=3)
                future = self.held_read(name, finish)
                with self.assertRaisesRegex(StorageError, 'job_lease_lost'):
                    future.result(timeout=1)

    def test_expired_claim_refuses_reads_and_writes(self):
        from agentos.storage.database import StorageError
        attempt = self.attempt('expiry')
        bound = attempt.graph()
        attempt.renew(lease_seconds=1)
        time.sleep(1.1)
        for name in self.OPERATIONS:
            with self.subTest(name=name), self.assertRaisesRegex(StorageError, 'job_lease_lost'):
                self.operation(bound, name)()
        with self.assertRaisesRegex(StorageError, 'job_lease_lost'):
            bound.put_node('Event', {'kind':'late-write'}, {'creator':'fixture'})
        self.assertFalse(self.graph.events_matching(kind='late-write'))

    def test_revoked_principal_cannot_enter_any_legacy_read(self):
        import psycopg
        bound = self.attempt('revoked').graph()
        self.identities.revoke(self.scope.workspace, self.scope.principal)
        for name in self.OPERATIONS:
            with self.subTest(name=name), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.operation(bound, name)()

    def test_reads_keep_read_your_own_writes_and_write_context_permissions(self):
        bound = self.attempt('write-context').graph()
        with bound.transaction() as tx:
            node = tx.put_node('Event', {'kind':'uncommitted'}, {'creator':'fixture'})
            tx.put_edge(self.node.id, node.id, 'derived_from')
            self.assertEqual(bound.get(node.id).id, node.id)
            self.assertIn(node.id, {item.id for item in bound.nodes_of_type('Event')})
            self.assertIn(node.id, {item.id for _, item in bound.neighbors(self.node.id)})
            from agentos.storage import work_reads
            from agentos.intent_trace import WORK_LIFECYCLE_EDGES
            idea = tx.put_node('Idea', {'text': 'uncommitted Work'}, {'creator': 'fixture'})
            boundary = work_reads.snapshot(bound)
            facts = work_reads.facts(bound, boundary, WORK_LIFECYCLE_EDGES)
            self.assertIn(idea.id, {row['id'] for row in facts[0]})
            final = bound.put_node('Event', {'kind':'write-after-read'}, {'creator':'fixture'})
        self.assertIsNotNone(self.graph.get(final.id))

    def test_read_scope_remains_read_only_and_project_scope_does_not_expand(self):
        from agentos.storage.database import Scope, StorageError
        from agentos.storage.project_graph import ProjectGraph
        from agentos.graph import GraphError
        bound = self.attempt('scope').graph()
        other = ProjectGraph(self.database, self.scope, self.private)
        foreign = other.put_node('Mission', {'goal':'private project'}, {'creator':'fixture'})
        self.assertIsNone(bound.get(foreign.id))
        self.assertNotIn(foreign.id, {node.id for node in bound.nodes_of_type('Mission')})
        from agentos.storage import work_reads
        from agentos.intent_trace import WORK_LIFECYCLE_EDGES
        facts = work_reads.facts(bound, work_reads.snapshot(bound), WORK_LIFECYCLE_EDGES)
        self.assertNotIn(foreign.id, {row['id'] for row in facts[0]})
        with self.assertRaisesRegex(GraphError, 'node_missing'):
            bound.neighbors(foreign.id)
        with self.assertRaisesRegex(StorageError, 'planning_attempt_mismatch'):
            with bound.database.read_snapshot(Scope(self.scope.workspace, self.reader)):
                self.fail('Another principal entered the planning read')
        with bound.database.read_snapshot(self.scope):
            self.assertIsNotNone(bound.get(self.node.id))
            with self.assertRaisesRegex(StorageError, 'read_snapshot_write_forbidden'):
                bound.put_node('Event', {'kind':'read-scope-write'}, {'creator':'fixture'})
        self.assertFalse(self.graph.events_matching(kind='read-scope-write'))


if __name__ == "__main__":
    unittest.main()
