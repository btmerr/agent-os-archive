"""Brain projection reads: the startup drift marker, the table read and its
fallbacks, and the verified Idea-family model.

The workflow projection drill and repair are native CLI commands, proven by
tools/postgres_cli_proof.py; tests/test_projection_rebuild.py pins the drill
receipt clock.
"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.factories import NativeGraphCase


class IdeaFamilyReadModelTest(unittest.TestCase):
    """Exercise repository filtering against the original graph traversal."""

    def test_startup_marker_affects_only_named_projects_and_rejects_unknown_errors(self):
        from uuid import uuid4
        from agentos.storage import projections
        first, second, other = (uuid4() for _ in range(3))
        error = f'brain_projection_mismatch:{first}:{second}'
        for project in (first, second):
            self.assertTrue(projections._brain_unavailable(error, project))
        self.assertFalse(projections._brain_unavailable(error, other))
        self.assertFalse(projections._brain_unavailable(None, other))
        for error in ('brain_projection_mismatch', 'projection_batch_failed',
                      'brain_projection_mismatch:invalid', f'brain_projection_mismatch:{first}:'):
            self.assertTrue(projections._brain_unavailable(error, other))

    def test_reader_uses_unaffected_project_after_startup_drift(self):
        from contextlib import nullcontext
        from uuid import uuid4
        from agentos.storage import projections, query_documents
        from types import SimpleNamespace
        affected, project = uuid4(), uuid4()
        conn = mock.MagicMock()
        conn.transaction.side_effect = lambda: nullcontext()
        conn.execute.return_value.fetchone.side_effect = [
            {'instance': 'db', 'id': projections.LIVE, 'error': f'brain_projection_mismatch:{affected}'},
            {'unavailable': False, 'events': 0}]
        conn.execute.return_value.fetchall.return_value = [{'body': []}]
        graph = SimpleNamespace(scope=SimpleNamespace(workspace='workspace'), project=project)
        verified = {('db', 'workspace', str(project), projections.LIVE): 'equal'}
        with mock.patch.object(query_documents, 'read_scope', return_value=nullcontext(conn)), \
             mock.patch.dict(projections._VERIFIED, verified):
            self.assertEqual(projections._brain_rows(graph, 'goal_targets', 'goal'), [{'body': []}])
        self.assertEqual(conn.execute.call_count, 3)

    def test_projection_read_uses_table_without_history_comparison(self):
        from contextlib import nullcontext
        from agentos.storage import projections, query_documents
        from types import SimpleNamespace
        conn = mock.MagicMock()
        conn.transaction.side_effect = lambda: nullcontext()
        conn.execute.return_value.fetchone.side_effect = [{'instance': 'db', 'id': None, 'error': None},
                                                          {'unavailable': False, 'events': 0}]
        conn.execute.return_value.fetchall.return_value = [{'body': []}]
        graph = SimpleNamespace(scope=SimpleNamespace(workspace='workspace'), project='project')
        with mock.patch.object(query_documents, 'read_scope', return_value=nullcontext(conn)), \
             mock.patch.dict(projections._VERIFIED, {('db', 'workspace', 'project', projections.LIVE): 'equal'}), \
             mock.patch.object(projections, 'compare_brain', side_effect=AssertionError('history rebuild')):
            self.assertEqual(projections._brain_rows(graph, 'goal_targets', 'goal'), [{'body': []}])
        self.assertEqual(conn.execute.call_count, 3)

    def test_failed_table_read_rolls_back_before_history_fallback(self):
        from contextlib import nullcontext
        import psycopg
        from agentos.storage import projections, query_documents
        from types import SimpleNamespace
        conn = mock.MagicMock()
        conn.transaction.side_effect = lambda: nullcontext()
        conn.execute.side_effect = psycopg.InternalError('fixture table failure')
        graph = SimpleNamespace(scope=SimpleNamespace(workspace='workspace'), project='project')
        with mock.patch.object(query_documents, 'read_scope', return_value=nullcontext(conn)), \
             self.assertLogs('agentos.storage.projections', level='WARNING') as logs:
            self.assertIsNone(projections._brain_rows(graph, 'idea_heads', None))
        self.assertIn('reason=table_read_failed', logs.output[0])
        conn.transaction.assert_called_once()

    def test_projection_fallback_does_not_hide_authorization_errors(self):
        from agentos.storage import projections, query_documents
        from agentos.storage.database import StorageError
        with mock.patch.object(query_documents, 'read_scope', side_effect=StorageError('denied')):
            with self.assertRaisesRegex(StorageError, 'denied'):
                projections._brain_rows(object(), 'idea_heads', None)


class IdeaFamilyNativeTest(NativeGraphCase):
    def test_verified_family_preserves_forks_and_repository_boundaries(self):
        from agentos.storage import projections
        from agentos.brain import OperatorBrain
        from types import SimpleNamespace
        graph = self.graph
        nodes = [graph.put_node('Idea', {'repository_root': root, 'status': 'queued'},
                               {'creator': 'brian'}) for root in ('/repo', '/repo', '/elsewhere', '/repo')]
        links = [(nodes[1].id, nodes[0].id), (nodes[2].id, nodes[0].id), (nodes[3].id, nodes[0].id)]
        for src, dst in links:
            graph.put_edge(src, dst, 'supersedes')
        brain = OperatorBrain(SimpleNamespace(graph=graph, transports={'claude': None}), '/repo')
        with mock.patch.object(projections, 'idea_families', return_value=projections.IdeaFamilies([])):
            expected = brain._idea_family_ids(nodes[0])
        # The live native projection agrees with the graph walk.
        self.assertEqual(brain._idea_family_ids(nodes[0]), expected)
        documents = [{key: getattr(node, key) for key in
            ('id', 'type', 'schema_version', 'payload', 'provenance', 'digest', 'created_at')} for node in nodes]
        model = projections.IdeaFamilies([{'body': {'members': documents, 'links': links,
                                                   'heads': [n.id for n in nodes[1:]]}}])
        with mock.patch.object(projections, 'idea_families', return_value=model):
            self.assertEqual(brain._idea_family_ids(nodes[0]), expected)
            self.assertEqual(brain._repository_head(nodes[0]), nodes[3])
            self.assertEqual(brain._idea_family_ids(nodes[2]), set())
        self.assertEqual(expected, {nodes[0].id, nodes[1].id, nodes[3].id})


if __name__ == "__main__":
    unittest.main()
