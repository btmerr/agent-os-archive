"""Durable review history and authority boundaries on a disposable native project and source root."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

from agentos.library_materials import MaterialError, MaterialsCatalog
from agentos.library_reviews import ReviewStore, sections
from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class LibraryReviewsTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'sources'
        self.source.mkdir()
        self.path = self.source / 'plan.md'
        self.path.write_text('# Plan\n\n## Recurring Work\nSchedules.\n\n## History\nKeep history.\n')
        self.catalog = MaterialsCatalog([dict(id='test', name='Test', root=str(self.source), mode='folder')])
        self.store = ReviewStore(self.graph)

    def document(self):
        return self.catalog.scan()[0][0]

    def body(self, scope='document', **kwargs):
        return dict(request_id=str(uuid4()), source_key=self.document()['source_key'], source_digest=self.document()['digest'], scope_id=scope,
                    base_review_id=None, disposition='worth_pursuing', note='Scheduling UI remains.', links=[], **kwargs)

    def save(self, body, owner=True):
        return self.store.save(self.document(), body, actor='owner', owner=owner)

    def test_save_replay_restart_and_snapshot(self):
        body = self.body()
        saved = self.save(body)['review']
        self.assertEqual(saved['reviewer'], 'owner')
        self.assertIn('Schedules.', saved['source_snapshot'])
        self.assertEqual(self.save(body)['review']['id'], saved['id'])
        # A fresh connection and graph stand in for a restart.
        restarted = Database(self.runtime_dsn)
        try:
            other = ProjectGraph(restarted, self.scope, self.project)
            self.assertEqual(ReviewStore(other).latest(self.document()['id'], 'document').id, saved['id'])
        finally:
            restarted.close()
        self.assertFalse(self.store.state(self.document())['needs_review'])
        self.path.write_text('# Changed source\n')
        self.assertTrue(self.store.state(self.document())['needs_review'])
        replay = self.save(body)
        self.assertTrue(replay['already_saved'])
        self.assertTrue(replay['review']['source_changed'])
        self.assertIn('Schedules.', replay['review']['source_snapshot'])

    def test_section_review_does_not_complete_document(self):
        scope = sections(self.document())[1]
        result = self.save(self.body(scope['id']))
        self.assertIn('Schedules.', result['review']['source_snapshot'])
        self.assertNotIn('Keep history.', result['review']['source_snapshot'])
        self.assertEqual(self.store.state(self.document())['status'], 'partly_reviewed')
        self.assertTrue(self.store.state(self.document())['needs_review'])

    def test_stale_source_concurrent_review_and_reused_nonce_refused(self):
        body = self.body()
        first = self.save(body)['review']
        for candidate, code in [({**self.body(), 'base_review_id': None}, 'library.review_changed'),
                                ({**body, 'note': 'Different request'}, 'library.request_conflict')]:
            with self.assertRaises(MaterialError) as caught:
                self.save(candidate)
            self.assertEqual(caught.exception.code, code)
        next_body = {**self.body(), 'base_review_id': first['id'], 'disposition': 'deferred'}
        second = self.save(next_body)['review']
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(len(list(self.store.records(self.document()['id']))), 2)
        stale = {**self.body(), 'base_review_id': second['id']}
        self.path.write_text('# Plan changed before saving\n')
        with self.assertRaises(MaterialError) as caught:
            self.save(stale)
        self.assertEqual(caught.exception.code, 'library.source_changed')

    def test_invalid_links_actor_and_atomic_rollback(self):
        body = self.body()
        before = self.graph.mutation_token()
        with self.assertRaises(MaterialError):
            self.save(body, owner=False)
        with self.assertRaises(MaterialError):
            self.save({**body, 'actor': 'spoof'})
        with self.assertRaises(MaterialError):
            self.save({**body, 'links': [{'id': 'missing', 'relation': 'overlap'}]})
        with self.assertRaises(MaterialError):
            self.save({**body, 'disposition': 'already_covered', 'note': ' '})
        self.assertEqual(self.graph.mutation_token(), before)
        idea = self.graph.put_node('Idea', {'text': 'Scheduling foundation', 'status': 'queued'}, {'creator': 'owner'})
        result = self.save({**body, 'links': [{'id': idea.id, 'relation': 'overlap'}]})
        self.assertEqual(self.graph.get(idea.id).payload['status'], 'queued')
        before = [(n.id, n.digest) for n in self.store.records()]
        with mock.patch.object(self.graph, 'put_edge', side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):
                self.save({**self.body(), 'base_review_id': result['review']['id']})
        self.assertEqual([(n.id, n.digest) for n in self.store.records()], before)
        self.assertEqual(len(self.graph.nodes_of_type('Mission')), 0)

    def test_fenced_headings_and_duplicate_sections(self):
        doc = self.document()
        doc['text'] = '# Title\n```\n## Not a section\n```\n## Same\nA\n## Same\nB\n'
        scopes = sections(doc)
        self.assertEqual(len(scopes), 3)
        self.assertNotEqual(scopes[1]['id'], scopes[2]['id'])

    def test_existing_work_links_remain_optional(self):
        saved = self.save({**self.body(), 'disposition':'already_covered',
                           'note':'Existing code covers this; implementation reference is recorded in the source.'})
        self.assertEqual(saved['review']['links'], [])
        self.assertEqual(saved['review']['disposition'], 'already_covered')
        self.assertFalse(self.graph.nodes_of_type('Idea'))

    def test_source_is_rechecked_at_commit_boundary(self):
        document = self.document()
        body = self.body()
        def refreshed():
            self.path.write_text('# Changed while waiting to save\n')
            return self.catalog.refresh(document)
        with self.assertRaises(MaterialError) as caught:
            self.store.save(document, body, actor='owner', owner=True, refresh_document=refreshed)
        self.assertEqual(caught.exception.code, 'library.source_changed')
        self.assertFalse(list(self.store.records()))
