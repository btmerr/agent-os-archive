"""Lifecycle decisions must include the tail of large real PostgreSQL families."""

from pathlib import Path
from tempfile import TemporaryDirectory

from tests.native_case import NativeCase
from agentos.errors import ServiceError
from agentos.storage.blobs import BlobStore
from agentos.storage.ideas import lifecycle, retire_current
from agentos.storage.jobs import JobStore


class LargeLifecycleTests(NativeCase):
    def test_complete_rows_accepts_cursor_and_preserves_its_row_factory(self):
        from psycopg.rows import dict_row
        from agentos.storage.query_pages import complete_rows
        with self.admin.transaction(), self.admin.cursor(row_factory=dict_row) as caller:
            rows = list(complete_rows(caller, 'SELECT generate_series(1,1005) AS value'))
            self.assertEqual(rows, [{'value': n} for n in range(1, 1006)])
            self.assertEqual(caller.execute('SELECT 7 AS value').fetchone(), {'value': 7})

    def family(self, count=1005):
        nodes = []
        for start in range(0, count, 100):
            with self.graph.transaction() as tx:
                for index in range(start, min(start + 100, count)):
                    node = tx.put_node('Idea', {'text': 'large family', 'index': index,
                        'status': 'queued', 'repository_root': '/fixture'}, {'creator': 'test'})
                    if nodes:
                        tx.put_edge(node.id, nodes[-1].id, 'supersedes')
                    nodes.append(node)
        return nodes

    def test_large_family_resolves_latest_head_and_retires_once(self):
        nodes = self.family()
        with self.graph.transaction() as tx:
            head, ids = lifecycle(tx, nodes[0].id)
            self.assertEqual(head.id, nodes[-1].id)
            self.assertEqual(ids, {node.id for node in nodes})
            retired = retire_current(tx, nodes[0].id, 'completed', actor='test')
            self.assertEqual(retired['payload']['status'], 'retired')

    def test_conflicting_tail_head_cannot_retire_a_partial_family(self):
        nodes = self.family()
        with self.graph.transaction() as tx:
            conflict = tx.put_node('Idea', {'text': 'conflicting head', 'status': 'queued'}, {'creator': 'test'})
            tx.put_edge(conflict.id, nodes[-2].id, 'supersedes')
        before = self.graph.mutation_token()
        with self.assertRaisesRegex(ServiceError, 'idea.lifecycle_conflict'):
            with self.graph.transaction() as tx:
                retire_current(tx, nodes[0].id, 'must refuse', actor='test')
        self.assertEqual(self.graph.mutation_token(), before)

    def test_live_job_on_oldest_revision_still_blocks_latest_head_retirement(self):
        nodes = self.family()
        with TemporaryDirectory() as directory:
            jobs = JobStore(self.database, BlobStore(Path(directory) / 'bodies'))
            jobs.accept(self.scope, self.project, job_id='large-family-job', kind='plan_queued_idea',
                        request={'idea_id': nodes[0].id})
            before = self.graph.mutation_token()
            with self.assertRaisesRegex(ServiceError, 'idea.planning_active'):
                with self.graph.transaction() as tx:
                    retire_current(tx, nodes[-1].id, 'must refuse', actor='test')
            self.assertEqual(self.graph.mutation_token(), before)
