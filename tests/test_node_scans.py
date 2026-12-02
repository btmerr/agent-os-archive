"""Real PostgreSQL coverage for typed, finite graph scans."""

from unittest.mock import patch

from tests.native_case import NativeCase
from agentos.graph import GraphError
from agentos.storage.node_reads import iter_select


class NodeScanTests(NativeCase):
    def test_conversation_membership_reads_ids_and_preserves_project_scope(self):
        from agentos.ids import ulid
        from agentos.storage.brain_planning import conversation_mission, conversation_mission_ids
        from agentos.storage.project_graph import ProjectGraph
        first = self.graph.put_node('Conversation', {'turns': [{'text': 'large' * 10000}]}, {'creator': 'fixture'})
        second = self.graph.put_node('Conversation', {'turns': []}, {'creator': 'fixture'})
        self.graph.put_edge(second.id, first.id, 'supersedes')
        missions = [self.mission(ulid()), self.mission(ulid())]
        for source, mission in zip((first, second), missions):
            self.graph.put_edge(source.id, mission.id, 'proposes')
        private = ProjectGraph(self.database, self.scope, self.private)
        hidden = private.put_node('Conversation', {'turns': []}, {'creator': 'fixture'})
        expected = {mission.id for mission in missions}
        self.assertEqual(conversation_mission_ids(self.reader_graph(), [first.id, second.id, hidden.id]), expected)
        self.assertEqual(conversation_mission(self.reader_graph(), first.id), max(expected))
        self.assertEqual(conversation_mission_ids(self.reader_graph(), [hidden.id]), set())
        self.assertEqual(conversation_mission_ids(self.reader_graph(), []), set())

    def test_small_pages_preserve_complete_history_and_stop_fetching_early(self):
        from agentos.storage import node_scans
        wanted = self.seed(57)
        with patch.object(node_scans, '_select_query', wraps=node_scans._select_query) as query:
            stream = iter_select(self.reader_graph(), 'Event', page_size=20)
            first = next(stream)
            self.assertEqual(query.call_count, 1)
            self.assertEqual(query.call_args.args[7], 20)
            extra = self.graph.put_node('Event', {'kind': 'scan.keep'}, {'creator': 'test'})
            actual = [first, *stream]
        self.assertEqual([n.id for n in actual], [n.id for n in reversed(wanted)])
        self.assertNotIn(extra.id, {n.id for n in actual})
        self.assertEqual(query.call_count, 3)
        for invalid in (0, -1, True, 1001):
            with self.assertRaisesRegex(ValueError, 'storage.invalid_page_size'):
                list(iter_select(self.graph, 'Event', page_size=invalid))

    def seed(self, count, *, kind='scan.keep'):
        rows = []
        for start in range(0, count, 100):
            with self.graph.transaction() as tx:
                for index in range(start, min(start + 100, count)):
                    rows.append(tx.put_node('Event', {'kind': kind, 'index': index,
                        'tags': ['scan'], 'nested': {'ok': True}}, {'creator': 'scan-test'}))
        return rows

    def test_more_than_one_page_preserves_filters_order_and_project_scope(self):
        wanted = self.seed(1007)
        self.seed(3, kind='scan.other')
        from agentos.storage.project_graph import ProjectGraph
        private = ProjectGraph(self.database, self.scope, self.private)
        hidden = private.put_node('Event', {'kind': 'scan.keep', 'tags': ['scan'],
            'nested': {'ok': True}}, {'creator': 'scan-test'})
        selection = dict(kinds=['scan.keep'], tags=['scan'], payload={'nested.ok': True},
                         provenance={'creator': 'scan-test'})
        for newest in (True, False):
            actual = list(iter_select(self.reader_graph(), 'Event', newest_first=newest, **selection))
            self.assertEqual([n.id for n in actual], sorted((n.id for n in wanted), reverse=newest))
            self.assertNotIn(hidden.id, {n.id for n in actual})
        self.assertEqual(len(list(self.graph.iter_type('Event', kinds=['scan.keep']))), len(wanted))
        with self.assertRaisesRegex(ValueError, 'storage.invalid_page_size'):
            self.graph.nodes_of_type('Event', limit=1007)

    def test_new_publications_cannot_extend_a_scan_or_leak_a_connection(self):
        wanted = self.seed(7)
        with patch('agentos.storage.node_scans.PAGE_SIZE', 2):
            stream = iter_select(self.graph, 'Event', newest_first=False)
            first = next(stream)
            self.assertFalse(self.database.transaction_active)
            extra = self.graph.put_node('Event', {'kind': 'scan.keep'}, {'creator': 'test'})
            actual = [first, *stream]
        self.assertEqual([n.id for n in actual], [n.id for n in wanted])
        self.assertNotIn(extra.id, {n.id for n in actual})

    def test_an_id_ordered_page_keeps_the_horizon_out_of_index_choice(self):
        from agentos.storage import node_scans
        self.seed(5)
        statements = []
        execute = type(self.database).read_snapshot
        from contextlib import contextmanager

        @contextmanager
        def recording(database, scope, **options):
            with execute(database, scope, **options) as conn:
                run = conn.execute
                with patch.object(conn, 'execute', side_effect=lambda q, *a, **k: (statements.append(q), run(q, *a, **k))[1]):
                    yield conn
        with patch.object(type(self.database), 'read_snapshot', recording):
            by_id = list(iter_select(self.reader_graph(), 'Event', kind_prefix='scan.'))
            ordered = list(iter_select(self.reader_graph(), 'Event', insertion_order=True))
        self.assertEqual(len(by_id), 5)
        self.assertEqual(len(ordered), 5)
        pages = [q for q in statements if isinstance(q, str) and ' LIMIT ' in q and 'starts_with' in q]
        self.assertTrue(pages and all('source_order+0<=' in q and ' source_order<=' not in q for q in pages))
        self.assertTrue(any(' source_order<=%s' in q and 'ORDER BY source_order' in q for q in statements if isinstance(q, str)))
        self.assertEqual(node_scans._horizon_clause(False), ' AND source_order+0<=%s')

    def test_insertion_order_and_before_filter_continue_across_pages(self):
        wanted = self.seed(7)
        with patch('agentos.storage.node_scans.PAGE_SIZE', 2):
            actual = list(iter_select(self.graph, 'Event', newest_first=False, insertion_order=True))
            backwards = list(iter_select(self.graph, 'Event', insertion_order=True))
            bounded = list(iter_select(self.graph, 'Event', before=wanted[4].id, newest_first=False))
        self.assertEqual([n.id for n in actual], [n.id for n in wanted])
        self.assertEqual([n.id for n in backwards], [n.id for n in reversed(wanted)])
        self.assertEqual([n.id for n in bounded], [n.id for n in wanted[:4]])

    def test_several_kinds_merge_one_ordered_read_per_kind(self):
        # A rare kind must not walk the project: each kind reads its own index
        # range, and the merge keeps the order a single read had.
        written = [self.graph.put_node('Event', {'kind': kind, 'n': index}, {'creator': 'fixture'})
                   for index, kind in enumerate(['k.a', 'k.b', 'k.c', 'k.a', 'k.b', 'k.a', 'k.b'])]
        wanted = [node.id for node in written if node.payload['kind'] in ('k.a', 'k.b')]
        with patch('agentos.storage.node_scans.PAGE_SIZE', 2):
            for order in (True, False):
                newest = list(iter_select(self.graph, 'Event', kinds=iter(['k.b', 'k.a', 'k.b']),
                                          insertion_order=order))
                oldest = list(iter_select(self.graph, 'Event', kinds=['k.a', 'k.b'],
                                          newest_first=False, insertion_order=order))
                self.assertEqual([n.id for n in newest], wanted[::-1])
                self.assertEqual([n.id for n in oldest], wanted)
            single = list(iter_select(self.graph, 'Event', kinds=['k.c'], insertion_order=True))
        self.assertEqual([n.payload['n'] for n in single], [2])

    def test_command_transaction_is_inherited_and_invalid_filters_refuse(self):
        with self.graph.transaction() as tx:
            created = tx.put_node('Event', {'kind': 'scan.command'}, {'creator': 'test'})
            self.assertEqual([n.id for n in iter_select(self.graph, 'Event')], [created.id])
            tx.put_node('Event', {'kind': 'scan.after'}, {'creator': 'test'})
        with self.assertRaises(GraphError):
            list(iter_select(self.graph, 'not-a-node-type'))
        with self.assertRaises(GraphError):
            list(iter_select(self.graph, 'Event', payload={'unsafe;key': 'x'}))


class UsageHeadNativeTests(NativeCase):
    def setUp(self):
        super().setUp()
        self.run = self.graph.put_node('Run', {'prepared_candidate': True}, {'creator': 'fixture'})

    def usage(self, identity, *, graph=None, run=None, kind='asserted', value=1):
        graph = graph or self.graph
        event = graph.put_node('Event', {'kind': 'run.usage', 'wall_time_seconds': value},
                               {'creator': 'fixture'}, node_id=identity)
        graph.put_edge((run or self.run).id, event.id, 'produced', kind=kind,
                       **({'method': 'fixture'} if kind == 'derived' else {}))
        return event

    def test_planner_history_does_not_materialize_unrelated_run_artifacts(self):
        from agentos.storage import graph as stored, project_graph
        from agentos.oracle.planner import _spec_shape_history_rows
        mission = self.mission('usage-history')
        self.graph.put_edge(mission.id, self.run.id, 'executed_as')
        usage = self.usage('usage-selected', value=12.5)
        unrelated = []
        with self.graph.transaction() as tx:
            for index in range(24):
                node = tx.put_node(('Evidence', 'Receipt', 'Event')[index % 3],
                    {'kind': 'other.artifact', 'body': 'x' * 131072}, {'creator': 'fixture'})
                tx.put_edge(self.run.id, node.id, 'produced')
                unrelated.append(node.id)
        hydrated = []
        decode = stored._node
        def observed(row):
            node = decode(row)
            hydrated.append(node.id)
            return node
        with patch.object(stored, '_node', side_effect=observed), patch.object(project_graph, '_node', side_effect=observed):
            missions, runs = _spec_shape_history_rows(self.graph)
        self.assertEqual(runs, [{'mission_id': mission.id, 'run_id': self.run.id,
                                'prepared_candidate': True, 'wall_time_seconds': 12.5}])
        self.assertEqual([row['mission_id'] for row in missions], [mission.id])
        self.assertIn(usage.id, hydrated)
        self.assertFalse(set(unrelated).intersection(hydrated), 'Unrelated produced payloads crossed the read boundary')

    def test_roots_are_complete_across_pages_and_only_asserted_usage_events_count(self):
        from agentos.usage import run_usage_head
        values = [self.usage(f'root-{index:03}', value=index) for index in reversed(range(9))]
        self.usage('zz-derived', kind='derived', value=999)
        with patch('agentos.storage.query_pages.PAGE_SIZE', 2):
            selected = run_usage_head(self.reader_graph(), self.run)
        self.assertEqual(selected.id, max(value.id for value in values))
        self.assertEqual(selected.payload['wall_time_seconds'], 8)

    def test_latest_successor_and_concurrent_root_order_preserve_existing_semantics(self):
        from agentos.usage import run_usage_head
        first = self.usage('root-a')
        concurrent = self.usage('root-z')
        newer = self.graph.put_node('Event', {'kind': 'other.kind', 'wall_time_seconds': 17},
                                    {'creator': 'fixture'}, node_id='zz-successor')
        older = self.graph.put_node('Event', {'kind': 'run.usage', 'wall_time_seconds': 3},
                                    {'creator': 'fixture'}, node_id='zy-other-branch')
        self.graph.put_edge(newer.id, first.id, 'supersedes')
        self.graph.put_edge(older.id, first.id, 'supersedes')
        # Neither successor is directly produced by the Run. The chosen head
        # may also have another kind, just as in Graph.head_of today.
        self.assertEqual(run_usage_head(self.graph, self.run).id, newer.id)
        self.assertGreater(newer.id, concurrent.id)

    def test_cycle_and_absent_or_foreign_run_still_refuse(self):
        from agentos.usage import run_usage_head
        from agentos.storage.project_graph import ProjectGraph
        from types import SimpleNamespace
        root = self.usage('cycle-root')
        child = self.graph.put_node('Event', {'kind': 'run.usage'}, {'creator': 'fixture'}, node_id='cycle-child')
        self.graph.put_edge(child.id, root.id, 'supersedes')
        self.graph.put_edge(root.id, child.id, 'supersedes')
        with self.assertRaisesRegex(GraphError, 'graph.supersedes_cycle'):
            run_usage_head(self.graph, self.run)
        private = ProjectGraph(self.database, self.scope, self.private)
        foreign = private.put_node('Run', {}, {'creator': 'fixture'})
        self.usage('private-usage', graph=private, run=foreign)
        for run in (foreign, SimpleNamespace(id='missing-run')):
            with self.subTest(identity=run.id), self.assertRaisesRegex(GraphError, 'graph.node_missing'):
                run_usage_head(self.reader_graph(), run)

    def test_run_without_usage_returns_none_and_reads_its_own_uncommitted_usage(self):
        from agentos.usage import run_usage_head
        self.assertIsNone(run_usage_head(self.graph, self.run))
        with self.graph.transaction() as tx:
            usage = tx.put_node('Event', {'kind': 'run.usage', 'wall_time_seconds': 4}, {'creator': 'fixture'})
            tx.put_edge(self.run.id, usage.id, 'produced')
            self.assertEqual(run_usage_head(self.graph, self.run).id, usage.id)
