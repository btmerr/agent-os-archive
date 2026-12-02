"""Native cache reconciliation never guesses or replays an external outcome."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import mock

from agentos.storage import cooccurrence_recovery as recovery_cache
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.effects import EffectStore
from agentos.storage.effect_queue import PostgresEffectQueue
from agentos.storage.project_graph import ProjectGraph
from agentos.workflow import WorkflowCommand, WorkflowError
from tests.native_case import NativeCase, postgres_binaries


class CooccurrenceRecoveryNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='native-cache-recovery-')))
        self.blobs = BlobStore(self.root / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=self.blobs)
        self.effects = EffectStore(self.database)
        self.graph.put_node('Mission', self.body('Related'), {'creator': 'fixture'}, node_id='related')
        self.calls = []

    @staticmethod
    def body(label):
        return {'goal': label + ' src/shared/widget.py', 'writable_paths': ['src/shared/widget.py'],
                'repository': {'root': '/fixture/repository'}}

    def intent(self, label='target', *, kinds=('cooccurrence_rebuild',), project=None):
        project = project or self.project
        self.workflow.create(self.scope, project, mission_id=label, goal=self.body(label)['goal'],
            mission_payload=self.body(label), key=label)
        with mock.patch('agentos.storage.workflow.effect_intents', return_value=kinds):
            event = self.workflow.apply(self.scope, project,
                WorkflowCommand(label, 'APPROVED', 'approve', expected_version=0), key=label + '-approve')
        return event

    def ambiguous(self, label='target', *, kinds=('cooccurrence_rebuild',), callback_committed=False, error='QueryCanceled'):
        event = self.intent(label, kinds=kinds)
        claim = self.effects.claim(self.scope, self.project, transition_event_id=event['event_id'])
        if callback_committed:
            from agentos.storage.cooccurrence import settle_mission
            settle_mission(self.graph, label)
        failure = self.effects.interrupted(self.scope, self.project, claim['id'], claim['claim_token'],
            label + '-unknown', {'error': error})
        return self.current(claim['id']), failure, claim

    def current(self, identity):
        with self.database.read_snapshot(self.scope) as conn:
            return conn.execute('SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s AND id=%s',
                (self.scope.workspace, self.project, identity)).fetchone()

    def queue(self):
        return PostgresEffectQueue(self.database, self.scope, self.project, owner='fixture-housekeeping',
            execute_effect=lambda effect, row, event: self.calls.append(effect) or {'fixture': 'executed'},
            on_effect_delivered=lambda *args: None, on_effect_failed=lambda *args: None, error_type=WorkflowError)

    def related(self, mission='target'):
        return [(edge, node) for edge, node in self.graph.neighbors(mission, kind='derived', direction='both')
                if edge.method == 'cooccurrence']

    def test_worker_reestablishes_cache_for_both_old_outcomes_without_replaying_callback(self):
        for committed in (False, True):
            with self.subTest(callback_committed=committed):
                label = 'target-' + str(committed)
                row, failure, claim = self.ambiguous(label, callback_committed=committed,
                    error='LockNotAvailable' if committed else 'QueryCanceled')
                before = self.current(row['id'])
                outcomes = self.queue().drive(limit=1)
                self.assertEqual(len(outcomes), 1)
                self.assertTrue(outcomes[0]['reconciled'])
                receipt = self.graph.require(outcomes[0]['receipt_id'])
                self.assertEqual(receipt.payload['original_attempt_outcome'], 'unknown')
                self.assertEqual(receipt.payload['prior_receipt_id'], failure.id)
                self.assertTrue(self.related(label))
                self.assertEqual(self.current(row['id']), before, 'Original ambiguity and claim history remain intact')
                self.assertNotIn(row['id'], {item['id'] for item in self.effects.unresolved(self.scope, self.project)})
                with self.assertRaisesRegex(StorageError, 'effect_lease_lost'):
                    self.effects.delivered(self.scope, self.project, row['id'], claim['claim_token'], 'late', {'late': True})
                count = self.graph.mutation_token()
                self.assertEqual(recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version']).id, receipt.id)
                self.assertEqual(self.graph.mutation_token(), count)
        self.assertEqual(self.calls, [])

    def test_automatic_preserves_order_event_scope_and_exact_receipt_binding(self):
        first, _, _ = self.ambiguous('first')
        second, _, _ = self.ambiguous('second')
        # Wrong kind, type, version and project must not hide a pending repair.
        binding = {'kind': recovery_cache.KIND, 'effect_id': str(first['id']),
                   'effect_version': first['version']}
        for kind, body in (('Receipt', {**binding, 'kind': 'unrelated'}),
                           ('Event', binding), ('Receipt', {**binding, 'effect_version': 99})):
            self.graph.put_node(kind, body, {'creator': 'fixture'})
        ProjectGraph(self.database, self.scope, self.private).put_node('Receipt', binding, {'creator': 'fixture'})
        from agentos.storage.effect_history import verify_current
        with self.database.read_snapshot(self.scope) as conn:
            event = verify_current(conn, self.scope, self.project, second)['event_id']
        self.assertEqual(recovery_cache.automatic(self.graph, transition_event_id='missing'), [])
        selected = recovery_cache.automatic(self.graph, transition_event_id=event)
        self.assertEqual(selected[0]['effect_id'], str(second['id']))
        self.assertEqual(recovery_cache.automatic(self.graph)[0]['effect_id'], str(first['id']))
        self.assertEqual(recovery_cache.automatic(self.graph), [])
        self.assertEqual(self.current(first['id']), first)
        self.assertEqual(self.current(second['id']), second)

    def test_automatic_reads_receipt_history_once_after_many_settlements(self):
        from contextlib import contextmanager
        for index in range(8):
            row, _, _ = self.ambiguous('settled-' + str(index))
            recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
        statements = []
        snapshot = recovery_cache.writer_snapshot
        @contextmanager
        def observed(*args):
            with snapshot(*args) as conn:
                class Capture:
                    def execute(self, sql, params):
                        statements.append((sql, params))
                        return conn.execute(sql, params)
                yield Capture()
        with mock.patch.object(recovery_cache, 'writer_snapshot', observed):
            self.assertEqual(recovery_cache.automatic(self.graph), [])
        with self.database.read_snapshot(self.scope) as conn:
            sql, params = next(item for item in statements if 'WITH reconciled' in item[0])
            plan = conn.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + sql, params).fetchone()['QUERY PLAN'][0]['Plan']
        pending, receipt_scans = [plan], []
        while pending:
            node = pending.pop()
            if node.get('Relation Name') == 'graph_nodes':
                receipt_scans.append(node['Actual Loops'])
            pending.extend(node.get('Plans', []))
        self.assertTrue(receipt_scans)
        self.assertEqual(receipt_scans, [1], 'Receipt history must not be rescanned for each settled effect')

    def statements(self):
        from contextlib import contextmanager
        @contextmanager
        def captured():
            seen, metrics = [], self.database.query_metrics
            original = metrics.label
            with mock.patch.object(metrics, 'label', side_effect=lambda query: seen.append(str(query)) or original(query)):
                yield seen
        return captured()

    def test_settled_ticks_skip_the_reconciliation_read_until_the_project_changes(self):
        row, _, _ = self.ambiguous('settled')
        recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
        def tick():
            with self.statements() as seen:
                result = recovery_cache.automatic(self.graph)
            return result, sum('WITH reconciled' in sql for sql in seen)
        self.assertEqual(tick(), ([], 1))
        self.assertEqual(tick(), ([], 0))
        # Another project's traffic does not reopen this project's settled read.
        ProjectGraph(self.database, self.scope, self.private).put_node('Event', {'kind': 'fixture.elsewhere'},
                                                                        {'creator': 'fixture'})
        self.assertEqual(tick(), ([], 0))
        # A reader is refused by the access check before any settled answer.
        import psycopg
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            recovery_cache.automatic(self.reader_graph())
        # Any project write reads again, and new work is found.
        fresh, _, _ = self.ambiguous('fresh')
        result, reads = tick()
        self.assertEqual((result[0]['effect_id'], reads), (str(fresh['id']), 1))
        self.assertEqual(tick(), ([], 1))
        self.assertEqual(tick(), ([], 0))

    def test_receipt_lookups_are_one_indexed_read_per_inspection(self):
        rows = []
        for index in range(3):
            row, _, _ = self.ambiguous('batch-' + str(index))
            if index:
                recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
            rows.append(row)
        board = {'missions': [{'mission_id': 'batch-' + str(index)} for index in range(3)], 'recent_history': []}
        for inspect in (lambda: self.effects.unresolved(self.scope, self.project),
                        lambda: recovery_cache.annotate_board(self.graph, board)):
            with self.statements() as seen:
                inspect()
            lookups = [sql for sql in seen if "->>'effect_version' AS effect_version FROM graph_nodes" in sql]
            self.assertEqual(len(lookups), 1, 'One receipt lookup per inspection, not one per effect')
            self.assertIn("query_kind=md5('cooccurrence.effect_reconciliation')", lookups[0])
        self.assertEqual([item['id'] for item in self.effects.unresolved(self.scope, self.project)], [rows[0]['id']])
        statuses = {view['mission_id']: view['cooccurrence_effects'][0]['current_status']
                    for view in recovery_cache.annotate_board(self.graph, board)['missions']}
        self.assertEqual(statuses, {'batch-0': 'ambiguous', 'batch-1': 'reconciled', 'batch-2': 'reconciled'})

    def test_only_reconciled_cache_can_unblock_the_next_pending_intent(self):
        row, _, _ = self.ambiguous(kinds=('cooccurrence_rebuild', 'fixture_external'))
        self.assertIsNone(self.effects.claim(self.scope, self.project))
        result = self.queue().drive(limit=1)
        self.assertTrue(result[0]['reconciled'])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.queue().drive(limit=1)[0]['delivered'])
        self.assertEqual(self.calls, ['fixture_external'])
        other, _, _ = self.ambiguous('external', kinds=('fixture_external', 'cooccurrence_rebuild'))
        self.assertEqual(self.queue().drive(), [])
        self.assertIn(other['id'], {item['id'] for item in self.effects.unresolved(self.scope, self.project)})
        with self.assertRaisesRegex(StorageError, 'reconciliation_ineligible'):
            recovery_cache.reconcile(self.graph, other['id'], expected_version=other['version'])
        self.assertEqual(self.calls, ['fixture_external'])

    def test_active_claim_wrong_version_private_project_and_reader_refuse(self):
        import psycopg
        event = self.intent()
        claim = self.effects.claim(self.scope, self.project, transition_event_id=event['event_id'])
        with self.assertRaisesRegex(StorageError, 'reconciliation_ineligible'):
            recovery_cache.reconcile(self.graph, claim['id'], expected_version=claim['version'])
        self.effects.interrupted(self.scope, self.project, claim['id'], claim['claim_token'], 'unknown', {'error': 'LockNotAvailable'})
        row = self.current(claim['id'])
        with self.assertRaisesRegex(StorageError, 'reconciliation_ineligible'):
            recovery_cache.reconcile(self.graph, row['id'], expected_version=claim['version'])
        with self.assertRaisesRegex(StorageError, 'reconciliation_ineligible'):
            recovery_cache.reconcile(ProjectGraph(self.database, self.scope, self.private), row['id'], expected_version=row['version'])
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            recovery_cache.reconcile(self.reader_graph(), row['id'], expected_version=row['version'])
        self.assertFalse(self.related())

    def test_receipt_failure_rolls_back_cache_and_original_history(self):
        from agentos.storage.graph import GraphStore
        row, _, _ = self.ambiguous()
        before = self.graph.mutation_token()
        original = GraphStore.put_node
        def fail(tx, kind, payload, *args, **kwargs):
            result = original(tx, kind, payload, *args, **kwargs)
            if payload.get('kind') == recovery_cache.KIND:
                raise RuntimeError('Fixture failure after reconciliation receipt insertion')
            return result
        with mock.patch.object(GraphStore, 'put_node', new=fail):
            with self.assertRaisesRegex(RuntimeError, 'Fixture failure'):
                recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
        self.assertFalse(self.related())
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self.current(row['id']), row)

    def test_concurrent_recovery_is_one_receipt_and_one_logical_cache(self):
        from threading import Barrier
        from agentos.storage import cooccurrence
        row, _, _ = self.ambiguous()
        barrier = Barrier(2, timeout=5)
        prepare = cooccurrence.prepare_settlement
        def simultaneous(*args):
            plan = prepare(*args)
            barrier.wait()
            return plan
        with mock.patch.object(cooccurrence, 'prepare_settlement', side_effect=simultaneous), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: recovery_cache.reconcile(self.graph, row['id'],
                expected_version=row['version']), range(2)))
        self.assertEqual(results[0].id, results[1].id)
        self.assertEqual(len(self.related()), 1)
        self.assertEqual(self.current(row['id']), row)

    def held_scoring(self, name, call):
        """Run ``call`` in a thread while scoring step ``name`` is held at its
        end; another writer must commit meanwhile. Returns the pending future."""
        from agentos.storage import cooccurrence
        entered, release = Event(), Event()
        original = getattr(cooccurrence.scoring, name)
        def held(*args):
            result = original(*args)
            entered.set()
            self.assertTrue(release.wait(10))
            return result
        with mock.patch.object(cooccurrence.scoring, name, side_effect=held), ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(call)
            try:
                self.assertTrue(entered.wait(5))
                changed = pool.submit(self.graph.put_node, 'Event', {'kind': 'fixture.changed'}, {'creator': 'fixture'}).result(timeout=3)
                self.assertIsNotNone(changed, 'another writer commits while scoring is held')
                self.assertFalse(pending.done())
            finally:
                release.set()
            pending.exception(timeout=10)
        return pending

    def test_preparation_does_not_hold_writer_and_changed_source_cannot_publish(self):
        row, _, _ = self.ambiguous()
        pending = self.held_scoring('_settle_locked', lambda: recovery_cache.reconcile(
            self.graph, row['id'], expected_version=row['version']))
        with self.assertRaisesRegex(StorageError, 'cooccurrence_source_changed'):
            pending.result()
        self.assertFalse(self.related())
        self.assertEqual(self.current(row['id']), row)

    def test_settlement_warms_its_candidate_window_outside_the_writer_lock(self):
        # Replays the 2026-10-12 core deliveries: the cooccurrence_rebuild
        # effect rewarmed the candidate window for 37s under the workspace
        # writer lock, the effect lease renewer timed out behind it, and the
        # effect was recorded failed after its cache had already committed.
        from agentos.storage import cooccurrence
        self.intent()
        pending = self.held_scoring('_warm_state', lambda: cooccurrence.settle_mission(self.graph, 'target'))
        self.assertEqual(pending.result().edges_added, 1)
        self.assertEqual([node.id for _, node in self.related()], ['related'])

    def settled_window(self):
        """Settle the newest Mission from an empty cache, then rebuild."""
        from agentos.storage import cooccurrence
        from agentos.storage.derived_cache import reset
        method = cooccurrence.scoring.METHOD
        with self.graph.transaction() as transaction:
            reset(transaction, method)
        with self.statements() as settle_seen:
            result = cooccurrence.settle_mission(self.graph, 'm2')
        settled = self.derived_pairs()
        with self.statements() as rebuild_seen:
            count = cooccurrence.rebuild(self.graph)
        rebuilt = count, self.derived_pairs()
        reads = sum(sql.lstrip().upper().startswith(('SELECT', 'WITH'))
                    for seen in (settle_seen, rebuild_seen) for sql in seen)
        explained = [cooccurrence.scoring.explain(self.graph, src, dst) for src, dst, _ in rebuilt[1]]
        return reads, (result, settled, rebuilt, explained)

    def derived_pairs(self):
        return [(edge.src, edge.dst, edge.weight) for mission in ('m0', 'm1', 'm2', 'related')
                for edge, _ in self.related(mission)]

    def test_settlement_reads_each_shared_linked_relation_once_per_snapshot(self):
        from agentos.storage import cooccurrence
        from agentos.storage.graph import GraphStore, project_neighbors
        idea = self.graph.put_node('Idea', {'text': 'touch lib/linked/gadget.py'}, {'creator': 'fixture'})
        previous = None
        for index in range(3):
            convo = self.graph.put_node('Conversation', {'turns': [{'role': 'brian',
                'text': f'also docs/turn_{index}.md'}]}, {'creator': 'fixture'})
            self.graph.put_edge(convo.id, idea.id, 'derived_from')
            if previous:
                self.graph.put_edge(convo.id, previous.id, 'supersedes')
            mission = self.graph.put_node('Mission', self.body(f'M{index}'), {'creator': 'fixture'},
                                          node_id=f'm{index}')
            self.graph.put_edge(convo.id, mission.id, 'proposes')
            previous = convo
        requested = []
        def unmemoized(graph, node_id, **options):
            requested.append((graph, node_id, tuple(sorted(options.items()))))
            return project_neighbors(graph.conn, graph.scope, graph.project, node_id, **options)
        with mock.patch.object(cooccurrence._SettlementGraph, 'neighbors', unmemoized), \
                mock.patch.object(cooccurrence._SettlementGraph, 'prime_lineage'), \
                mock.patch.object(cooccurrence._SettlementGraph, 'prime_derived'), \
                mock.patch.object(cooccurrence._SettlementGraph, 'require', GraphStore.require):
            plain_reads, plain = self.settled_window()
        memo_reads, memoized = self.settled_window()
        self.assertGreater(memo_reads, 0)
        self.assertLess(memo_reads, plain_reads)
        # Two warming snapshots (settle_mission, rebuild) each walk 3 Conversations x 2 directions.
        chain = [item for item in requested if ('edge_type', 'supersedes') in item[2]]
        self.assertEqual(len(chain), 2 * 3 * 6, 'Unmemoized warming re-walks the chain for every Mission')
        self.assertEqual(len(set(chain)), 2 * 6)
        self.assertEqual(memoized, plain)
        result, settled, (count, rebuilt), explained = memoized
        self.assertEqual(result.edges_added, 3)
        self.assertEqual(count, 6)
        self.assertTrue(settled and rebuilt)
        self.assertIn('lib/linked/gadget.py', explained[0])

    def test_batched_caps_include_neighbors_outside_the_warmed_window_and_respect_resets(self):
        from agentos.storage import cooccurrence
        from agentos.storage.derived_cache import reset
        for identity in ('a-capped', 'z-target'):
            self.graph.put_node('Mission', self.body(identity), {'creator': 'fixture'}, node_id=identity)
        for index in range(cooccurrence.scoring.TOP_K + 1):
            other = self.graph.put_node('Mission', self.body('outside'), {'creator': 'fixture'},
                                        node_id=f'z-outside-{index}')
            if index < cooccurrence.scoring.TOP_K:
                self.graph.put_edge('a-capped', other.id, 'derived_from', kind='derived',
                                    method=cooccurrence.scoring.METHOD, weight=1.0)
            self.graph.put_edge('a-capped', other.id, 'derived_from', kind='derived',
                                method='fixture-other', weight=1.0)
        with mock.patch.object(cooccurrence.scoring, '_MISSION_LIMIT', 1):
            self.assertEqual(cooccurrence.settle_mission(self.graph, 'z-target').edges_added, 0)
            self.assertEqual(self.related('z-target'), [])
            with self.graph.transaction() as transaction:
                reset(transaction, cooccurrence.scoring.METHOD)
            self.assertEqual(cooccurrence.settle_mission(self.graph, 'z-target').edges_added, 1)
        self.assertEqual([node.id for _, node in self.related('z-target')], ['a-capped'])
        self.assertEqual(sum(edge.method == 'fixture-other' for edge, _ in self.graph.neighbors(
            'a-capped', kind='derived', direction='both')), cooccurrence.scoring.TOP_K + 1)

    def test_edge_writes_keep_unrelated_candidates_batched_and_refresh_both_endpoints(self):
        from agentos.storage import cooccurrence
        for identity in ('a', 'b', 'target'):
            self.graph.put_node('Mission', self.body(identity), {'creator': 'fixture'}, node_id=identity)
        original = cooccurrence.project_neighbors
        def no_scalar_derived(*args, **options):
            self.assertNotEqual(options.get('kind'), 'derived', 'An edge append discarded unrelated batched caps')
            return original(*args, **options)
        with mock.patch.object(cooccurrence, 'project_neighbors', side_effect=no_scalar_derived):
            self.assertEqual(cooccurrence.settle_mission(self.graph, 'target').edges_added, 3)
        with self.graph.transaction() as tx:
            scoped = cooccurrence._SettlementGraph(tx.conn, tx.scope, tx.project, project_only=True)
            scoped.prime_derived(['a', 'b', 'target', 'related'])
            scoped.put_edge('a', 'b', 'derived_from', kind='derived',
                            method=cooccurrence.scoring.METHOD, weight=0.5)
            options = dict(edge_type='derived_from', kind='derived', direction='both')
            self.assertEqual({node.id for _, node in scoped.neighbors('a', **options)}, {'target', 'b'})
            self.assertEqual({node.id for _, node in scoped.neighbors('b', **options)}, {'target', 'a'})

    def test_native_expiry_is_fenced_before_cache_reconciliation(self):
        from tests.support import wait_until
        event = self.intent()
        claim = self.effects.claim(self.scope, self.project, lease_seconds=1, transition_event_id=event['event_id'])
        wait_until(lambda: bool(self.effects.unresolved(self.scope, self.project)), timeout=5)
        self.assertEqual(self.queue().drive(limit=1), [], 'Expiry first records ambiguity; no claim is resurrected')
        expired = self.current(claim['id'])
        self.assertEqual(expired['state'], 'ambiguous')
        self.assertIsNone(expired['receipt_id'])
        self.assertTrue(self.queue().drive(limit=1)[0]['reconciled'])
        self.assertEqual(self.current(claim['id']), expired)
        self.assertEqual(self.calls, [])

    def test_revoked_authority_after_preparation_cannot_publish_cache_or_receipt(self):
        import psycopg
        from agentos.storage import cooccurrence
        row, _, _ = self.ambiguous()
        prepare = cooccurrence.prepare_settlement
        def revoked(*args):
            plan = prepare(*args)
            self.identities.revoke(self.scope.workspace, self.scope.principal)
            return plan
        with mock.patch.object(cooccurrence, 'prepare_settlement', side_effect=revoked):
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
        reading = self.reader_graph()
        self.assertFalse(reading.neighbors('target', kind='derived'))
        self.assertFalse([node for node in reading.nodes_of_type('Receipt') if node.payload.get('kind') == recovery_cache.KIND])

    def test_forged_receipt_cannot_satisfy_ordering_inspection_or_board(self):
        first, _, _ = self.ambiguous('first')
        genuine = recovery_cache.reconcile(self.graph, first['id'], expected_version=first['version'])
        row, _, _ = self.ambiguous(kinds=('cooccurrence_rebuild', 'fixture_external'))
        self.graph.put_node('Receipt', {**dict(genuine.payload), 'effect_id': str(row['id'])},
                            {'creator': str(self.scope.principal)})
        for inspect in (lambda: self.effects.claim(self.scope, self.project),
                        lambda: self.effects.unresolved(self.scope, self.project),
                        lambda: recovery_cache.annotate_board(self.graph, {'missions': [{'mission_id': 'target'}], 'recent_history': []})):
            with self.assertRaisesRegex(StorageError, 'cooccurrence_reconciliation_invalid'):
                inspect()
        self.assertEqual(self.calls, [])

    def test_effect_history_and_scoped_resolution_survive_cold_restore(self):
        import subprocess
        from psycopg.conninfo import make_conninfo
        from agentos.storage import recovery
        from tools.postgres_rehearsal import restored_native_fixture
        row, failure, _ = self.ambiguous()
        before = recovery_cache.annotate_board(self.graph, {'missions': [{'mission_id': 'target'}], 'recent_history': []})
        self.assertEqual(before['missions'][0]['cooccurrence_effects'][0]['current_status'], 'ambiguous')
        receipt = recovery_cache.reconcile(self.graph, row['id'], expected_version=row['version'])
        board = recovery_cache.annotate_board(self.graph, {'missions': [{'mission_id': 'target'}], 'recent_history': []})
        current = board['missions'][0]['cooccurrence_effects'][0]
        self.assertEqual(current['original_state'], 'ambiguous')
        self.assertEqual(current['current_status'], 'reconciled')
        self.assertEqual(current['prior_receipt_id'], failure.id)
        self.assertEqual(current['reconciliation_receipt_id'], receipt.id)
        self.assertTrue(recovery.verify(self.admin, self.scope.workspace, self.blobs)['healthy'])
        # The previous deployed verifier can still replay this history. The
        # new receipt did not invent a transition in the old effect stream.
        previous = subprocess.check_output(['git', 'show', 'HEAD:agentos/storage/effect_history.py'], text=True)
        namespace = {'__name__': 'agentos.storage._previous_effect_history', '__package__': 'agentos.storage'}
        exec(compile(previous, 'previous-effect-history.py', 'exec'), namespace)
        with self.admin.transaction():
            self.assertTrue(namespace['comparison'](self.admin, self.scope.workspace)['equal'])
        with restored_native_fixture(postgres_binaries(), self.admin, self.scope.workspace,
                                     self.root, self.blobs, []) as (restored, blobs):
            database = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
            try:
                graph = ProjectGraph(database, self.scope, self.project, blobs=blobs)
                restored_board = recovery_cache.annotate_board(graph, {'missions': [{'mission_id': 'target'}], 'recent_history': []})
                self.assertEqual(restored_board, board)
                self.assertEqual(EffectStore(database).unresolved(self.scope, self.project), [])
                self.assertEqual(recovery_cache.reconcile(graph, row['id'], expected_version=row['version']).id, receipt.id)
                self.assertTrue(recovery.verify(restored, self.scope.workspace, blobs)['healthy'])
            finally:
                database.close()

    def test_recurring_housekeeping_alone_wakes_resident_brain_from_settled_wait(self):
        from agentos.brain import OperatorBrain
        from agentos.brain_driver import BrainDriver
        from agentos.server import Driver
        from agentos.service import MissionService
        from agentos.storage.service import PostgresServicePersistence
        from tests.support import wait_until
        from tests.support_brain import ScriptedTransport, proposal
        from tests.test_submit_spec import _git, _spec

        repo = self.root / 'repository'
        repo.mkdir()
        _git(repo, 'init', '-b', 'main')
        (repo / 'README.md').write_text('Disposable housekeeping proof\n')
        _git(repo, 'add', 'README.md')
        _git(repo, 'commit', '-m', 'Fixture')
        provider = ScriptedTransport(engine_id='fixture')
        service = MissionService(self.graph, state_root=self.root / 'state',
            oracle_transports={'fixture': provider, 'codex': provider, 'claude': provider},
            engines={'codex': object(), 'claude': object()},
            persistence=PostgresServicePersistence(self.graph,
                host=self.identities.host(self.scope.workspace, 'fixture'), blobs=self.blobs, notification_channels=[]))
        self.addCleanup(service.notifier.close)
        view = service.submit_spec(spec=_spec(), repo_root=str(repo), execution_engine='codex', review_engine='claude')
        mission = view['mission_id']
        with mock.patch('agentos.storage.workflow.effect_intents', return_value=('cooccurrence_rebuild',)):
            event = self.workflow.apply(self.scope, self.project,
                WorkflowCommand(mission, 'APPROVED', 'approve', expected_version=0), key='approve')
        claim = self.effects.claim(self.scope, self.project, transition_event_id=event['event_id'])
        self.effects.interrupted(self.scope, self.project, claim['id'], claim['claim_token'],
                                 'unknown', {'error': 'QueryCanceled'})
        with self.database.read_snapshot(self.scope) as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM effects WHERE workspace_id=%s "
                "AND project_id=%s AND state='pending'", (self.scope.workspace, self.project)).fetchone()['n'], 0)
        brain = OperatorBrain(service, repo, transport='fixture')
        brain.nudge(f'Inspect existing Mission {mission} and report its current cache recovery status.')
        provider.responses.append(proposal('report_only', {'message': 'The cache attempt is ambiguous.'}))
        initial = brain.run_progress_turn()
        self.assertEqual(initial['progress']['continuation'], 'settled', initial)
        before, _ = brain.sense()
        before_digest = brain.progress_digest(before)
        observed = Event()
        provider.responses.append(proposal('report_only', {'message': 'The cache is reconciled; original outcome stays unknown.'}))
        driver = BrainDriver(brain, interval=.05)
        driver.prime_progress(before_digest)
        record = driver._record
        def completed(value):
            record(value)
            if value.get('status') == 'reported':
                observed.set()
                driver._stop_event.set()
        housekeeping = Driver(service, interval=.05)
        service.startup_canaries_ready = False
        with mock.patch.object(service, 'maybe_schedule_canary_refresh'), \
                mock.patch.object(service, 'dispatch_queued') as dispatch, \
                mock.patch.object(driver, '_record', side_effect=completed):
            driver.start()
            housekeeping.start()
            try:
                wait_until(observed.is_set, describe='Housekeeping recovery did not wake the settled Brain', evidence=driver.last)
            finally:
                housekeeping.stop()
                driver.stop()
                housekeeping.join(timeout=5)
                driver.join(timeout=5)
        self.assertFalse(driver.is_alive())
        self.assertFalse(housekeeping.is_alive())
        dispatch.assert_not_called()
        self.assertEqual(len(provider.calls), 2)
        self.assertIn('reconciled', provider.calls[-1]['prompt'])
        self.assertIn('original attempt remains unknown', provider.calls[-1]['prompt'])
        self.assertNotEqual(driver.last()['progress']['before'], before_digest)
        self.assertEqual(self.current(claim['id'])['state'], 'ambiguous')
        self.assertEqual(self.effects.unresolved(self.scope, self.project), [])
