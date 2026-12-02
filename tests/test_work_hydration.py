"""Cold Work hydration reads bounded pages and resumes after a failed page."""

from contextlib import contextmanager
import unittest
from unittest import mock
from uuid import uuid4
from types import SimpleNamespace

from agentos.intent_trace import WORK_LIFECYCLE_EDGES
from agentos.storage import work_observation, work_reads
from agentos.storage.database import Scope
from agentos.storage.work_observation import WorkObservations, boundary_key


def boundary(nodes, edges):
    return {'snapshot_node_rowid': nodes, 'snapshot_edge_id': edges}


class Rows:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchmany(self, size):
        page, self.rows = self.rows[:size], self.rows[size:]
        return page

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Cursor(Rows):
    def __init__(self, store):
        super().__init__(())
        self.store = store

    def execute(self, query, parameters=()):
        self.rows = self.store.answer(query, parameters)


class Connection:
    """A scoped read that answers the Work statements from in-memory rows."""

    row_factory = None

    def __init__(self, store):
        self.store = store
        self._agentos_checked = {}

    def execute(self, query, parameters=()):
        return Rows(self.store.answer(query, parameters))

    def cursor(self, row_factory=None):
        return Cursor(self.store)


class Store:
    def __init__(self, workspace, project):
        self.workspace, self.project = workspace, project
        self.nodes, self.edges, self.statements = [], [], []
        self.fail_at = None

    def node(self, kind, payload):
        identity = f'{kind.lower()}-{len(self.nodes) + 1}'
        self.nodes.append({'id': identity, 'source_order': len(self.nodes) + 1, 'type': kind,
                           'payload': payload, 'created_at': f'2026-01-01T00:00:{len(self.nodes):02d}Z'})
        return identity

    def edge(self, src, dst, kind):
        self.edges.append({'id': len(self.edges) + 1, 'src': src, 'dst': dst, 'type': kind,
                           'kind': 'asserted', 'query_work': True})

    def head(self):
        return boundary(len(self.nodes), len(self.edges))

    def answer(self, query, parameters):
        if 'require_access' in query:
            return []
        self.statements.append((query, tuple(parameters)))
        if self.fail_at is not None and len(self.statements) == self.fail_at:
            raise RuntimeError('fixture page failure')
        parameters = list(parameters)
        limit = parameters.pop() if 'LIMIT %s' in query else None
        assert parameters[:2] == [self.workspace, self.project], parameters
        after, upto = parameters[2:4]
        if 'FROM graph_nodes WHERE' in query:
            rows = [dict(row) for row in self.nodes if after < row['source_order'] <= upto
                    and row['type'] in {'Idea', 'Conversation', 'Mission'}]
        elif 'type=ANY(%s)' in query:
            columns = ('id', 'src', 'dst', 'type') if query.startswith('SELECT id,') else ('src', 'dst', 'type')
            rows = [{key: row[key] for key in columns} for row in self.edges
                    if after < row['id'] <= upto and row['query_work'] and row['kind'] == 'asserted'
                    and row['type'] in set(parameters[4])]
        elif 'count(*) AS edges' in query:
            ids = [row['id'] for row in self.produced(after, upto)][:limit]
            return [{'edges': len(ids), 'last': max(ids) if ids else None}]
        elif 'GROUP BY e.src' in query:
            nodes = {row['id']: row for row in self.nodes if row['source_order'] <= parameters[4]}
            stamps = {}
            for row in self.produced(after, upto):
                event = nodes.get(row['dst'])
                if event and event['type'] == 'Event' and event['payload'].get('kind') == 'workflow.transition':
                    stamp = event['payload'].get('at') or event['created_at']
                    stamps[row['src']] = max(stamps.get(row['src'], ''), stamp)
            rows = [{'mission_id': mission, 'stamp': stamp} for mission, stamp in stamps.items()]
        else:
            raise AssertionError('unexpected statement: ' + query)
        return rows if limit is None else rows[:limit]

    def produced(self, after, upto):
        return [row for row in self.edges if after < row['id'] <= upto and row['query_work']
                and row['kind'] == 'asserted' and row['type'] == 'produced']


class Database:
    transaction_active = False

    def __init__(self, store):
        self.store = store

    @contextmanager
    def read_snapshot(self, scope):
        yield Connection(self.store)


def grow(store, start):
    """Work nodes, lifecycle edges and transitions spanning several pages."""
    ideas = [store.node('Idea', {'status': 'queued', 'text': f'{start}-{index}'}) for index in range(3)]
    missions = [store.node('Mission', {'goal': f'{start}-{index}'}) for index in range(3)]
    conversation = store.node('Conversation', {'status': 'ready'})
    store.node('Event', {'kind': 'irrelevant'})
    store.edge(conversation, ideas[0], 'derived_from')
    store.edge(ideas[1], ideas[2], 'supersedes')
    store.edge(ideas[0], ideas[1], 'related_to')
    for index, mission in enumerate(missions):
        store.edge(conversation, mission, 'proposes')
        for step in range(2):
            event = store.node('Event', {'kind': 'workflow.transition', 'at': f'2026-0{start}-0{index + 1}T0{step}:00:00Z'})
            store.edge(mission, event, 'produced')
            store.edge(missions[0], event, 'produced')
    other = store.node('Event', {'kind': 'run.usage'})
    store.edge(missions[1], other, 'produced')


def statement_kind(query):
    for marker, kind in (('FROM graph_nodes WHERE', 'nodes'), ('type=ANY(%s)', 'edges'),
                         ('count(*) AS edges', 'produced'), ('GROUP BY e.src', 'activity')):
        if marker in query:
            return kind
    raise AssertionError(query)


class WorkHydrationTests(unittest.TestCase):
    def setUp(self):
        self.scope, self.project = Scope(uuid4(), uuid4()), uuid4()
        self.store = Store(self.scope.workspace, self.project)
        self.graph = SimpleNamespace(scope=self.scope, project=self.project, database=Database(self.store))
        self.product = SimpleNamespace(graph=self.graph)
        for patcher in (mock.patch.object(work_reads, 'HYDRATION_PAGE_ROWS', 2),
                        mock.patch.object(work_observation, 'dependency_key', lambda graph, at: boundary_key(at)),
                        mock.patch.object(work_observation, 'build_result',
                                          lambda product, at, inputs: (boundary_key(at), inputs))):
            patcher.start()
            self.addCleanup(patcher.stop)
        grow(self.store, 1)

    def facts(self, at, after=None):
        mark = len(self.store.statements)
        result = work_reads.facts(self.graph, at, WORK_LIFECYCLE_EDGES, after=after)
        del self.store.statements[mark:]
        return result

    def reads(self, mark=0):
        return [(statement_kind(query), parameters) for query, parameters in self.store.statements[mark:]]

    def assertPaged(self, mark=0):
        statements = self.store.statements[mark:]
        self.assertTrue(statements)
        for query, parameters in statements:
            self.assertTrue('LIMIT %s' in query, query)
            self.assertEqual(parameters[-1], 2)

    def test_cold_pages_match_one_facts_read(self):
        at = self.store.head()
        grow(self.store, 2)
        expected = self.facts(at)
        self.assertEqual(work_reads.hydrate(self.graph, work_reads.hydration(at), WORK_LIFECYCLE_EDGES), expected)
        self.assertPaged()
        kinds = [kind for kind, _ in self.reads()]
        for kind in ('nodes', 'edges', 'produced', 'activity'):
            self.assertGreater(kinds.count(kind), 1, kind)
        self.assertEqual(len(expected[0]), 7)
        self.assertEqual(len(expected[2]), 3)
        self.assertTrue(all(parameters[3] == at['snapshot_node_rowid'] for kind, parameters in self.reads() if kind == 'nodes'))

    def test_cold_build_publishes_paged_inputs(self):
        at = self.store.head()
        manager = WorkObservations()
        self.assertEqual(manager._build(self.product, at), (boundary_key(at), self.facts(at)))
        self.assertPaged()
        self.assertEqual(manager.partials, {})
        self.assertEqual(manager.entries[(self.scope, self.project)]['boundary'], boundary_key(at))

    def test_failed_page_publishes_nothing_and_resume_skips_completed_pages(self):
        at = self.store.head()
        manager = WorkObservations()
        self.store.fail_at = 6
        with self.assertRaisesRegex(RuntimeError, 'fixture page failure'):
            manager._build(self.product, at)
        self.assertEqual(manager.entries, {})
        self.assertIsNone(manager._cached(self.product, boundary_key(at)))
        completed, failed = self.reads()[:-1], self.reads()[-1]
        self.assertTrue({'nodes', 'edges'} <= {kind for kind, _ in completed})
        self.store.fail_at = None
        mark = len(self.store.statements)
        self.assertEqual(manager._build(self.product, at), (boundary_key(at), self.facts(at)))
        self.assertPaged()
        resumed = self.reads(mark)
        self.assertEqual(resumed[0], failed)
        self.assertFalse([read for read in resumed if read in completed])
        self.assertEqual(manager.partials, {})
        self.assertEqual(manager._cached(self.product, boundary_key(at)), (boundary_key(at), self.facts(at)))

    def test_later_boundary_finishes_partial_then_reads_once_incrementally(self):
        old = self.store.head()
        manager = WorkObservations()
        self.store.fail_at = 4
        with self.assertRaises(RuntimeError):
            manager._build(self.product, old)
        self.assertEqual(manager.entries, {})
        self.store.fail_at = None
        grow(self.store, 2)
        new = self.store.head()
        mark = len(self.store.statements)
        with mock.patch.object(work_observation, 'facts', wraps=work_observation.facts) as reads:
            result = manager._build(self.product, new)
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(reads.call_args.args[1], new)
        self.assertEqual(reads.call_args.kwargs['after'], old)
        paged = [(statement_kind(query), parameters) for query, parameters in self.store.statements[mark:]
                 if 'LIMIT %s' in query]
        self.assertEqual({kind for kind, _ in paged}, {'nodes', 'edges', 'produced', 'activity'})
        for kind, parameters in paged:
            if kind == 'nodes':
                self.assertEqual(parameters[3], old['snapshot_node_rowid'])
            elif kind == 'activity':
                self.assertLessEqual(parameters[3], old['snapshot_edge_id'])
                self.assertEqual(parameters[4], old['snapshot_node_rowid'])
            else:
                self.assertEqual(parameters[3], old['snapshot_edge_id'])
        self.assertEqual(len(self.reads(mark)) - len(paged), 3)
        self.assertEqual(manager.partials, {})
        fresh = WorkObservations()._build(self.product, new)
        nodes, edges, activity = result[1]
        self.assertEqual((nodes, edges, activity), fresh[1])
        self.assertEqual((nodes, edges, activity), self.facts(new))
        self.assertEqual(manager.entries[(self.scope, self.project)]['boundary'], boundary_key(new))

    def test_prior_boundary_issues_one_incremental_read(self):
        old = self.store.head()
        manager = WorkObservations()
        manager._build(self.product, old)
        grow(self.store, 2)
        new = self.store.head()
        mark = len(self.store.statements)
        with mock.patch.object(work_observation, 'facts', wraps=work_observation.facts) as reads, \
                mock.patch.object(work_observation, 'hydrate', side_effect=AssertionError('cold read repeated')):
            result = manager._build(self.product, new)
        reads.assert_called_once()
        self.assertEqual(reads.call_args.kwargs['after'], old)
        self.assertEqual(len(self.reads(mark)), 3)
        self.assertTrue(all(parameters[2] == old['snapshot_node_rowid' if kind == 'nodes' else 'snapshot_edge_id']
                            for kind, parameters in self.reads(mark)))
        self.assertEqual(result[1], self.facts(new))


if __name__ == '__main__':
    unittest.main()
