"""Native maintenance resumes across objects, without skipping an unfinished page."""

from tests.native_case import NativeCase
from agentos.storage.sweep_pages import read_page


class SweepPagesTests(NativeCase):
    def test_page_cannot_withdraw_the_newest_card_outside_its_page(self):
        from agentos.storage.groom_reconcile import reconcile
        idea = self.graph.put_node('Idea', {'text': 'one family', 'status': 'queued',
            'repository_root': '/fixture'}, {'creator': 'test'})
        cards = []
        for start in range(0, 1005, 100):
            with self.graph.transaction() as tx:
                for _ in range(start, min(start + 100, 1005)):
                    card = tx.put_node('Decision', {'kind': 'queue_groom_retirement',
                        'idea_id': idea.id, 'options': ['retire', 'keep']}, {'creator': 'test'})
                    tx.put_edge(card.id, idea.id, 'decides')
                    cards.append(card)
        first = reconcile(self.graph, same_repository=lambda left, right: left == right)
        self.assertEqual(len(first), 1000)
        self.assertFalse(self.graph.neighbors(cards[-1].id, edge_type='answers', direction='in'))
        second = reconcile(self.graph, same_repository=lambda left, right: left == right)
        self.assertEqual(len(second), 4)
        self.assertEqual(reconcile(self.graph, same_repository=lambda left, right: left == right), [])
        self.assertFalse(self.graph.neighbors(cards[-1].id, edge_type='answers', direction='in'))

    def test_completed_pages_resume_and_failed_pages_repeat(self):
        expected = []
        for start in range(0, 1007, 100):
            with self.graph.transaction() as tx:
                for index in range(start, min(start + 100, 1007)):
                    expected.append(tx.put_node('Event', {'kind': 'sweep-test', 'index': index},
                                                {'creator': 'test'}).id)
        query = 'SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s'
        parameters = (self.scope.workspace, self.project, 'Event')
        first = read_page(self.graph, 'fixture', query, parameters)
        self.assertEqual(len(first.items), 1000)
        self.assertTrue(first.remaining)
        retry = read_page(self.graph, 'fixture', query, parameters)
        self.assertEqual(retry.items, first.items)
        late = self.graph.put_node('Event', {'kind': 'later-publication'}, {'creator': 'test'})
        self.assertTrue(first.finish())
        token = self.graph.mutation_token()
        self.assertFalse(retry.finish())
        self.assertEqual(self.graph.mutation_token(), token)
        from agentos.storage.project_graph import ProjectGraph
        reopened = ProjectGraph(self.database, self.scope, self.project)
        second = read_page(reopened, 'fixture', query, parameters)
        self.assertFalse(second.remaining)
        self.assertEqual(len(second.items), 7)
        self.assertEqual([row['id'] for row in first.items + second.items], expected)
        self.assertTrue(second.finish())
        new_cycle = read_page(reopened, 'fixture', query, parameters)
        self.assertEqual(new_cycle.horizon, late.id)

    def test_idle_finish_takes_no_commit_order_lock_and_still_refuses_a_reader(self):
        from tests.test_database_budgets import count, recorded_statements
        for index in range(3):
            self.graph.put_node('Event', {'kind': 'sweep-idle', 'index': index}, {'creator': 'test'})
        query = 'SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s'
        parameters = (self.scope.workspace, self.project, 'Event')
        self.assertTrue(read_page(self.graph, 'idle', query, parameters).finish())
        token = self.graph.mutation_token()
        # Every driver tick finishes its unchanged watchdog pages like this.
        for _ in range(3):
            page = read_page(self.graph, 'idle', query, parameters)
            with recorded_statements() as seen:
                self.assertTrue(page.finish())
            self.assertEqual(count(seen, 'FROM journal_heads'), 0, seen)
        self.assertEqual(self.graph.mutation_token(), token)
        stale = read_page(self.graph, 'idle', query, parameters)
        self.graph.put_node('Event', {'kind': 'sweep-idle', 'index': 3}, {'creator': 'test'})
        moved = read_page(self.graph, 'idle', query, parameters)
        with recorded_statements() as seen:
            self.assertTrue(moved.finish())
        self.assertEqual(count(seen, 'SELECT position FROM journal_heads'), 1, seen)
        self.assertNotEqual(self.graph.mutation_token(), token)
        self.assertFalse(stale.finish())
        page = read_page(self.reader_graph(), 'idle', query, parameters)
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            page.finish()

    def test_finish_inside_a_writer_keeps_that_transaction(self):
        query = 'SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s'
        parameters = (self.scope.workspace, self.project, 'Event')
        self.graph.put_node('Event', {'kind': 'sweep-nested'}, {'creator': 'test'})
        with self.graph.transaction():
            page = read_page(self.graph, 'nested', query, parameters)
            self.assertTrue(page.finish())
        self.assertIsNotNone(read_page(self.graph, 'nested', query, parameters).checkpoint)
