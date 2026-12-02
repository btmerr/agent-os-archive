"""Disposable, bounded board/settlement parity and lineage query measurements."""

from contextlib import contextmanager
import json
from pathlib import Path
import signal
import time
import unittest
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from agentos import intent_trace
from agentos.idea_queue import IdeaQueue
from tests.factories import NativeGraphCase, make_service


@contextmanager
def deadline(seconds=120):
    def expired(*_):
        raise TimeoutError('bounded board proof exceeded its deadline')
    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def fixture_repository(service) -> str:
    """Repository string the board queries for this service's state root.

    ``MissionService.state_root`` is stored as given. The board resolves it,
    then keeps ``bounded_resolve`` of that path. A symlink and its real
    directory must therefore record one canonical root.
    """
    from agentos.repo_identity import bounded_resolve
    return bounded_resolve(str(Path(service.state_root).resolve()))


def build_history(repo, revisions=64, missions=256):
    """Four Ideas, one shared Conversation family, and separate legacy chains."""
    creator = {'creator': 'fixture'}
    nodes = [('Memory', {'statement': 'Deliver four Ideas', 'tags': ['standing-intent'],
        'scope': {'repo_root': repo}}, creator, 'goal-four')]
    for number in range(4):
        nodes.append(('Idea', {'text': f'idea {number}', 'status': 'planning',
            'repository_root': repo}, creator, f'idea-{number}'))
    edges = [(f'idea-{number}', 'goal-four', 'derived_from') for number in range(4)]
    chains = {}
    failed = []
    for number in range(missions):
        key = 0 if number % 4 == 0 else number
        if key not in chains:
            previous = None
            for revision in range(revisions):
                identity = f'conversation-{key:04d}-{revision:04d}'
                nodes.append(('Conversation', {'status': 'planned', 'repository_root': repo},
                    creator, identity))
                edges.append((identity, previous, 'supersedes') if previous
                    else (identity, f'idea-{number % 4}', 'derived_from'))
                previous = identity
            chains[key] = previous
        mission_id = f'failed-{number:04d}'
        nodes.append(('Mission', {'goal': f'failed {number}', 'engine': 'codex',
            'repository': {'root': repo, 'base_commit': 'a' * 40}}, creator, mission_id))
        edges.append((chains[key], mission_id, 'proposes'))
        failed.append(mission_id)
    return nodes, edges, chains, failed


def record_mission(tx, mission, state='FAILED'):
    """Walk a new Mission's workflow to ``state`` (RUNNING, FAILED or CANCELLED)."""
    from agentos.storage.workflow import creation_body, record_creation
    from agentos.workflow import WorkflowCommand, ObservedEvent
    record_creation(tx.conn, tx.scope, tx.project,
        creation_body(tx.project, mission.id, mission.payload['goal'],
            {'conversation_id': None, 'decision_id': None}))
    if state == 'CANCELLED':
        tx.apply_workflow(WorkflowCommand(mission.id, 'CANCELLED', 'cancel', expected_version=0))
        return
    tx.apply_workflow(WorkflowCommand(mission.id, 'APPROVED', 'approve', expected_version=0))
    tx.apply_workflow(ObservedEvent(mission.id, 'RUNNING', 'launch', expected_version=1))
    if state == 'FAILED':
        tx.apply_workflow(ObservedEvent(mission.id, 'FAILED', 'provider_failed', expected_version=2))


def _insert_many(conn, sql, rows, size=200):
    """Batch through the cursor on the caller's open transaction.

    A psycopg Connection has execute() and no executemany(). The cursor
    does, and it writes on the connection that already holds this
    transaction. Batch size and parameters stay unchanged.
    """
    with conn.cursor() as cursor:
        for start in range(0, len(rows), size):
            cursor.executemany(sql, rows[start:start + size])


def _store_native(graph, nodes, edges, failed_ids=None):
    """Append the same hash chain as ``put_node`` in chunked statements.

    Each statement stays inside the existing interactive timeout. Journal
    heads are left to ``record_creation`` so the mission stream stays the
    real writer. Setup is not an operation measurement.
    """
    from agentos.graph import (
        Node, _chain_hash, _edge_chain_hash, _edge_commitment, _envelope_chain_hash,
        _envelope_commitment, _freeze,
    )
    from agentos.ids import canonical_json, content_digest, utc_now
    from agentos.storage.workflow import creation_body, record_creation

    with graph.transaction() as store:
        conn = store.conn
        head = conn.execute(
            "SELECT node_position,node_hash,envelope_hash,edge_position,edge_hash "
            "FROM graph_heads WHERE workspace_id=%s FOR UPDATE",
            (store.scope.workspace,)).fetchone()
        node_hash, envelope_hash = head['node_hash'], head['envelope_hash']
        order = head['node_position']
        created = {}
        node_rows = []
        for node_type, payload, provenance, identity in nodes:
            node = Node(identity, node_type, 1, _freeze(payload), _freeze(provenance),
                content_digest(payload), utc_now())
            node_hash = _chain_hash(node_hash, node.digest)
            commitment = _envelope_commitment(node.id, node.type, node.schema_version,
                node.digest, node.provenance, node.created_at)
            envelope_hash = _envelope_chain_hash(envelope_hash, commitment)
            order += 1
            node_rows.append((store.scope.workspace, store.project, node.id, order, node.type,
                node.schema_version, canonical_json(node.payload).encode(),
                canonical_json(node.provenance).encode(), node.digest, node_hash, commitment,
                envelope_hash, node.created_at))
            created[node.id] = node
        edge_hash = head['edge_hash']
        edge_id = head['edge_position']
        edge_rows = []
        for src, dst, edge_type in edges:
            edge_id += 1
            created_at = utc_now()
            commitment = _edge_commitment(src, dst, edge_type, 'asserted', None, None, created_at)
            edge_hash = _edge_chain_hash(edge_hash, commitment)
            edge_rows.append((store.scope.workspace, store.project, edge_id, src, dst, edge_type,
                'asserted', None, None, created_at, commitment, edge_hash))
        _insert_many(conn,
            "INSERT INTO graph_nodes(workspace_id,project_id,id,source_order,type,schema_version,"
            "payload,provenance,digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", node_rows)
        _insert_many(conn,
            "INSERT INTO graph_edges(workspace_id,project_id,id,src,dst,type,kind,weight,method,"
            "created_at,commitment,chain_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            edge_rows)
        conn.execute(
            "UPDATE graph_heads SET node_position=%s,node_hash=%s,envelope_hash=%s,"
            "edge_position=%s,edge_hash=%s WHERE workspace_id=%s",
            (order, node_hash, envelope_hash, edge_id, edge_hash, store.scope.workspace))
        for identity in failed_ids or ():
            mission = created[identity]
            record_creation(conn, store.scope, store.project, creation_body(
                store.project, mission.id, mission.payload['goal'],
                {'conversation_id': None, 'decision_id': None}))
        if failed_ids:
            conn.execute(
                "UPDATE missions SET state='FAILED' WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)",
                (store.scope.workspace, store.project, list(failed_ids)))
    return created


def _store_graph(graph, nodes, edges, failed_ids=None):
    return _store_native(graph, nodes, edges, failed_ids)


def populate(graph, repo, revisions=64, missions=256):
    nodes, edges, chains, failed = build_history(repo, revisions, missions)
    created = _store_graph(graph, nodes, edges, failed)
    return ([created[f'idea-{number}'] for number in range(4)],
        {key: created[identity] for key, identity in chains.items()},
        [created[identity] for identity in failed])


def extend_history(graph, chains, missions, start, end):
    nodes, edges, heads = [], [], {}
    for key, previous in list(chains.items()):
        payload = dict(previous.payload)
        for revision in range(start, end):
            identity = f'conversation-{key:04d}-{revision:04d}'
            nodes.append(('Conversation', payload, {'creator': 'fixture'}, identity))
            edges.append((identity, previous.id, 'supersedes'))
            previous = SimpleNamespace(id=identity, payload=payload)
        heads[key] = previous.id
    for number, mission in enumerate(missions):
        edges.append((heads[0 if number % 4 == 0 else number], mission.id, 'proposes'))
    created = _store_graph(graph, nodes, edges)
    for key, identity in heads.items():
        chains[key] = created[identity]


def legacy_settled(queue, rows):
    """The board's pre-change per-row settlement operation, without batching."""
    return {row['mission_id'] for row in rows if queue.failure_settled(row)}


def measure(service, label, *, reference=False):
    """Same public board boundary for reference and repaired reads."""
    traversal = {'calls': 0, 'revisions': 0, 'seconds': 0.0}
    resolution = {}
    original = intent_trace._conversation_revisions

    def revisions(*args):
        start = time.perf_counter()
        result = original(*args)
        traversal['calls'] += 1
        traversal['revisions'] += len(result)
        traversal['seconds'] += time.perf_counter() - start
        return result

    def counters():
        totals = service.graph.database.query_metrics.snapshot()['totals']
        return totals['calls'], totals['fetched_rows']

    operation = legacy_settled if reference else IdeaQueue.settled_failures

    def settlement(queue, rows):
        before = counters()
        start = time.perf_counter()
        result = operation(queue, rows)
        after = counters()
        resolution.update(statements=after[0] - before[0], returned_rows=after[1] - before[1],
            seconds=time.perf_counter() - start, settled=len(result))
        return result

    before = counters()
    start = time.perf_counter()
    # The measurement counts statements, not seconds. The report budget keeps
    # a loaded gate host's per-statement timeout from failing a correct read
    # (the merge gate on the core timed out here on 2026-11-13, 11-14, 11-22).
    from agentos.storage.database import budgeted
    with (patch.object(intent_trace, '_conversation_revisions', revisions),
          patch.object(IdeaQueue, 'settled_failures', settlement), budgeted('report')):
        board = service.operator_board(repo_root=str(service.state_root))
    after = counters()
    counts = {'label': label, 'statements': after[0] - before[0],
        'returned_rows': after[1] - before[1], 'failed_resolution': resolution,
        'returned_missions': len(board['missions']), 'seconds': time.perf_counter() - start,
        'legacy_traversal': traversal, 'comparison': 'executed',
        'reused_measurement': None, 'postgresql_cache_cold_claimed': False}
    print(json.dumps(counts, sort_keys=True), flush=True)
    return board, counts


def row_snapshot(row):
    return (row.get('state'), row.get('run_id'), int(row.get('workflow_version') or 0))


def graph_fingerprint(graph):
    """Inputs that make a stored board comparable. Not a timing."""
    with graph.database.read_snapshot(graph.scope) as conn:
        nodes = conn.execute(
            "SELECT type, count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s GROUP BY type",
            (graph.scope.workspace, graph.project)).fetchall()
        edges = conn.execute(
            "SELECT type, count(*) AS n FROM graph_edges WHERE workspace_id=%s AND project_id=%s "
            "AND kind='asserted' GROUP BY type",
            (graph.scope.workspace, graph.project)).fetchall()
        missions = conn.execute(
            "SELECT state, version, count(*) AS n FROM missions WHERE workspace_id=%s AND project_id=%s "
            "GROUP BY state, version",
            (graph.scope.workspace, graph.project)).fetchall()
    return (
        tuple(sorted((row['type'], row['n']) for row in nodes)),
        tuple(sorted((row['type'], row['n']) for row in edges)),
        tuple(sorted((row['state'], row['version'], row['n']) for row in missions)),
    )


def newest_proposers(graph, mission_ids):
    """Newest Conversation proposer. Zero-padded ids sort in revision order."""
    if not mission_ids:
        return {}
    with graph.database.read_snapshot(graph.scope) as conn:
        rows = conn.execute(
            "SELECT e.dst AS mission_id, max(e.src) AS proposer FROM graph_edges e "
            "JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.id=e.src "
            "AND n.type='Conversation' WHERE e.workspace_id=%s AND e.project_id=%s "
            "AND e.kind='asserted' AND e.type='proposes' AND e.dst=ANY(%s) GROUP BY e.dst",
            (graph.scope.workspace, graph.project, list(mission_ids))).fetchall()
    return {row['mission_id']: row['proposer'] for row in rows}


def affected_mission_ids(graph, mission_ids, anchor_id):
    proposers = newest_proposers(graph, mission_ids)
    anchor = proposers.get(anchor_id)
    if not anchor:
        return ({anchor_id} if anchor_id in proposers or anchor_id in mission_ids else set()), proposers
    return {mission_id for mission_id, proposer in proposers.items() if proposer == anchor}, proposers


def reference_settled(queue, rows, *, affected, snapshots, prior_settled, proposers,
                      reused_from, measurement=None):
    """Real legacy settlement for changed inputs. Unchanged rows keep their label.

    The origin walk runs once per distinct proposer. Later missions on that
    proposer reuse that executed walk and say so. A changed row snapshot is
    never reused, even when the caller left it out of ``affected``.
    """
    from agentos import idea_queue as idea_queue_module
    real_origin = idea_queue_module.resolve_origin_idea
    executed = {}
    report = {
        'measurement': measurement or reused_from,
        'comparison': 'executed-affected-legacy',
        'reused_measurement': reused_from,
        'executed_origin_walks': [],
        'reused_origin_walks': [],
        'executed_settlement': [],
        'reused_unchanged_rows': [],
        'snapshot_changed': [],
    }

    def origin(graph, mission):
        proposer = proposers.get(mission.id)
        if proposer and proposer in executed:
            report['reused_origin_walks'].append(
                {'mission_id': mission.id, 'proposer': proposer,
                 'reused_measurement': executed[proposer]})
            return executed[proposer + ':idea']
        idea = real_origin(graph, mission)
        label = f'{reused_from}:origin:{proposer or mission.id}'
        if proposer:
            executed[proposer] = label
            executed[proposer + ':idea'] = idea
        report['executed_origin_walks'].append(
            {'mission_id': mission.id, 'proposer': proposer, 'measurement': label})
        return idea

    settled = set()
    with patch.object(idea_queue_module, 'resolve_origin_idea', origin):
        for row in rows:
            if row.get('state') != 'FAILED':
                continue
            identity = row['mission_id']
            changed = snapshots.get(identity) != row_snapshot(row)
            if identity in affected or changed or identity not in snapshots:
                if changed and identity not in affected:
                    report['snapshot_changed'].append(identity)
                report['executed_settlement'].append(identity)
                if queue.failure_settled(row):
                    settled.add(identity)
            else:
                report['reused_unchanged_rows'].append(identity)
                if identity in prior_settled:
                    settled.add(identity)
    report['executed_origin_walk_count'] = len(report['executed_origin_walks'])
    report['reused_origin_walk_count'] = len(report['reused_origin_walks'])
    report['reused_unchanged_count'] = len(report['reused_unchanged_rows'])
    return settled, report


class OperatorBoardLatencyTest(NativeGraphCase):
    """Board parity, lineage and authority on the native project graph.

    The large-history statement-count measurement runs natively in the
    release proof tools/postgres_operator_rows_proof.py (latency_proof),
    which also covers lineage read failures and denied FailureOrigins."""

    def setUp(self):
        super().setUp()
        self.state = self.root / 'state'
        self.service = self.open_service(self.state)
        self.repo = fixture_repository(self.service)

    def open_service(self, state_root):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence

        persistence = PostgresServicePersistence(
            self.graph, blobs=BlobStore(self.root / 'blobs'),
            host=self.identities.host(self.scope.workspace, 'board latency fixture'),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(self.graph, state_root, persistence=persistence)

    def test_fixture_shape_and_canonical_repository(self):
        nodes, edges, chains, failed = build_history(self.repo)
        self.assertEqual(sum(node[0] == 'Idea' for node in nodes), 4)
        self.assertEqual(len(failed), 256)
        self.assertEqual(len(chains), 193)
        self.assertEqual(chains[0], 'conversation-0000-0063')
        shared = [dst for src, dst, edge_type in edges
            if edge_type == 'proposes' and src == 'conversation-0000-0063']
        self.assertEqual(len(shared), 64)
        self.assertEqual(self.repo, fixture_repository(self.service))
        self.assertEqual(Path(self.repo).resolve(), Path(self.state).resolve())

    def test_assignment_filter_precedes_failure_history_resolution(self):
        _, _, failed = populate(self.graph, self.repo, revisions=2, missions=4)
        selected = failed[0].id
        full = self.service.operator_board(repo_root=str(self.state))
        with patch.object(self.service.idea_queue, 'unsettled_rows',
                          wraps=self.service.idea_queue.unsettled_rows) as resolve:
            scoped = self.service.operator_board(repo_root=str(self.state),
                mission_filter=lambda row: row['mission_id'] == selected)
        self.assertEqual([row['mission_id'] for row in resolve.call_args.args[0]], [selected])
        self.assertEqual(scoped['missions'], [row for row in full['missions'] if row['mission_id'] == selected])

    def test_failure_origins_never_load_the_history_hanging_off_a_build(self):
        """2026-11-06: the full walk loaded every Event and Memory derived from a
        Mission, and the Brain's board read grew to 7.5 GB on the core."""
        from agentos.storage.idea_queue_reads import FailureOrigins
        _, _, failed = populate(self.graph, self.repo, revisions=2, missions=4)
        previous = failed[0]
        for index in range(60):
            event = self.graph.put_node("Event", {"kind": "history", "index": index}, {"creator": "test"})
            self.graph.put_edge(event.id, previous.id, "derived_from")
            previous = event
        origins = FailureOrigins(self.graph, failed)
        self.assertEqual({node.type for node in origins.nodes.values()} - {"Idea", "Conversation", "Mission"}, set())
        for mission in failed:
            self.assertEqual(intent_trace.resolve_origin_idea(origins, mission).id,
                             intent_trace.resolve_origin_idea(self.graph, mission).id)

    def parity(self):
        with patch.object(IdeaQueue, 'settled_failures', legacy_settled):
            expected = self.service.operator_board(repo_root=str(self.state))
        actual = self.service.operator_board(repo_root=str(self.state))
        self.assertEqual(actual, expected)
        return actual

    def mission(self, identity, *, state='FAILED', repo=None, **payload):
        with self.graph.transaction() as tx:
            mission = tx.put_node('Mission', {'goal': identity, 'engine': 'codex',
                'repository': {'root': repo or self.repo, 'base_commit': 'a' * 40}, **payload},
                {'creator': 'fixture'}, node_id=identity)
            record_mission(tx, mission, state)
        return mission

    def test_modern_bindings_revisions_workflow_and_settlement_evidence(self):
        ideas, chains, missions = populate(self.graph, self.repo, revisions=4, missions=4)
        modern = self.mission('modern', work_binding={'work_id': ideas[1].id})
        orphan = self.mission('orphan', idea_id=ideas[1].id)
        self.mission('other-repo', repo=str(self.root / 'unrelated'), idea_id=ideas[1].id)
        first = self.parity()
        self.assertEqual({row['mission_id'] for row in first['missions']},
            {m.id for m in missions} | {modern.id, orphan.id})
        queue = self.service.idea_queue
        row = self.service._mission_row(modern.id)
        evidence = queue._settle_requeue(modern.id, ideas[1], 'fixture failure')
        settled = self.parity()
        self.assertNotIn(modern.id, {row['mission_id'] for row in settled['missions']})
        self.assertIn(missions[1].id, {row['mission_id'] for row in settled['missions']})
        head = self.graph.require(evidence['requeued_id'])
        newer = self.graph.put_node('Conversation', {'status': 'planned',
            'work_binding': {'revision_id': head.id}}, {'creator': 'fixture'}, node_id='newer-conversation')
        self.graph.put_edge(newer.id, chains[0].id, 'supersedes')
        self.graph.put_edge(newer.id, missions[0].id, 'proposes')
        from agentos.storage.idea_queue_reads import FailureOrigins
        origins = FailureOrigins(self.graph, missions)
        self.assertEqual(intent_trace.resolve_origin_idea(origins, missions[0]).id, head.id)
        self.assertEqual(intent_trace.resolve_origin_idea(self.graph, missions[0]).id, head.id)
        self.parity()
        for field, bad in (('creator', 'impostor'), ('source_mission', 'other'), ('settled_from', 'absent')):
            with self.subTest(field=field):
                forged = self.graph.put_node('Idea', {**dict(head.payload),
                    'settlement_source_mission': orphan.id},
                    {**dict(head.provenance), 'source_mission': orphan.id, field: bad})
                self.graph.put_edge(forged.id, head.id, 'supersedes')
                head = forged
                self.assertFalse(queue.failure_settled(self.service._mission_row(orphan.id)))
                self.parity()
        self.assertFalse(queue.failure_settled({**row, 'run_id': 'new-run'}))

    def test_real_settlement_successor_and_closure_remain_current(self):
        ideas, _, missions = populate(self.graph, self.repo, revisions=3, missions=4)
        queue = IdeaQueue(self.graph, mission_row=self.service._maybe_mission_row,
            recovery_check=lambda identity: True)
        self.assertEqual(len(self.parity()['missions']), 4)
        successor = self.mission('successor', state='RUNNING', idea_id=ideas[0].id)
        self.graph.put_edge(successor.id, missions[0].id, 'supersedes')
        self.assertIn(successor.id, {row['mission_id'] for row in self.parity()['missions']})
        self.assertIsNone(queue.settle_terminal_mission(missions[0].id,
            expected_state='FAILED', blocked_reason='fixture'))
        result = queue.settle_terminal_mission(missions[1].id,
            expected_state='FAILED', blocked_reason='fixture')
        self.assertEqual(result['settled'], 'queued')
        self.assertNotIn(missions[1].id, {row['mission_id'] for row in self.parity()['missions']})
        cancelled = self.mission('cancelled', state='CANCELLED')
        self.assertEqual(self.parity()['recent_history'][0]['displayed_state'], 'CANCELLED')
        event = self.graph.put_node('Event', {'kind': 'workflow.transition',
            'prior_state': 'SPEC_READY', 'state': 'CANCELLED', 'trigger': 'cancel',
            'detail': {'superseded_by': successor.id}}, {'creator': 'fixture'})
        self.graph.put_edge(cancelled.id, event.id, 'produced')
        history = self.parity()['recent_history'][0]
        self.assertEqual((history['displayed_state'], history['superseded_by']),
            ('SUPERSEDED', successor.id))

    def test_provenance_only_and_legacy_ordering(self):
        ideas, chains, _ = populate(self.graph, self.repo, revisions=5, missions=4)
        mission = self.graph.put_node('Mission', {'goal': 'provenance',
            'repository': {'root': self.repo}},
            {'creator': 'fixture', 'conversation': chains[2].id})
        with self.graph.transaction() as tx:
            record_mission(tx, mission)
        self.graph.put_edge(chains[2].id, ideas[3].id, 'derived_from')
        from agentos.storage.idea_queue_reads import FailureOrigins
        facts = FailureOrigins(self.graph, [mission])
        self.assertEqual(intent_trace.resolve_origin_idea(facts, mission).id, ideas[2].id)
        self.parity()

    def test_reference_reuse_follows_changed_inputs(self):
        ideas, _, failed = populate(self.graph, self.repo, revisions=3, missions=8)
        before = graph_fingerprint(self.graph)
        rows = self.service._operator_board_rows(
            self.service._operator_repository_roots(str(Path(self.state).resolve())),
            ('FAILED', 'SPEC_READY', 'APPROVED', 'RUNNING'))
        snapshots = {row['mission_id']: row_snapshot(row) for row in rows}
        affected, proposers = affected_mission_ids(
            self.graph, [node.id for node in failed], failed[0].id)
        self.assertEqual(affected, {'failed-0000', 'failed-0004'})
        self.service.idea_queue._settle_requeue(failed[0].id, ideas[0], 'fixture failure')
        self.assertNotEqual(graph_fingerprint(self.graph), before)
        observed = {}

        def reference(queue, active):
            settled, report = reference_settled(queue, active, affected=affected,
                snapshots=snapshots, prior_settled=set(), proposers=proposers,
                reused_from='hermetic-baseline')
            observed.update(report)
            return settled

        with patch.object(IdeaQueue, 'settled_failures', reference):
            expected = self.service.operator_board(repo_root=str(self.state))
        actual = self.service.operator_board(repo_root=str(self.state))
        self.assertEqual(actual, expected)
        self.assertNotIn(failed[0].id, {row['mission_id'] for row in actual['missions']})
        self.assertIn('failed-0004', {row['mission_id'] for row in actual['missions']})
        self.assertEqual(observed['reused_measurement'], 'hermetic-baseline')
        self.assertIn('failed-0000', observed['executed_settlement'])
        self.assertIn('failed-0004', observed['executed_settlement'])
        self.assertIn('failed-0001', observed['reused_unchanged_rows'])
        self.assertEqual(observed['executed_origin_walk_count'], 1)
        self.assertEqual(observed['reused_origin_walk_count'], 1)
        self.assertTrue(self.service.idea_queue.failure_settled(self.service._mission_row(failed[0].id)))
        self.assertFalse(self.service.idea_queue.failure_settled(self.service._mission_row('failed-0004')))
        mismatched = dict(snapshots)
        mismatched['failed-0001'] = ('FAILED', 'other-run', 0)
        _, changed = reference_settled(self.service.idea_queue, rows, affected=set(),
            snapshots=mismatched, prior_settled=set(), proposers=proposers,
            reused_from='hermetic-baseline')
        self.assertIn('failed-0001', changed['snapshot_changed'])
        self.assertNotIn('failed-0001', changed['reused_unchanged_rows'])

    def assert_native_authority_rejected(self, graph=None):
        from agentos.storage import idea_queue_reads
        from agentos.storage.database import Scope, StorageError
        from agentos.storage.project_graph import ProjectGraph
        scope, project = Scope(uuid4(), uuid4()), uuid4()
        mission = (graph or self.graph).require('failed-0000')
        calls = []

        class AuthorityConnection:
            def execute(self, sql, params=()):
                calls.append((sql, params))
                if 'require_access' in sql:
                    if params != (project, False):
                        raise PermissionError('inaccessible project')
                    return None
                if 'workspace_visibility_complete' in sql:
                    return SimpleNamespace(fetchone=lambda: {'complete': False})
                raise AssertionError('partial authority must stop before reading lineage')

        @contextmanager
        def snapshot(observed_scope):
            if observed_scope != scope:
                raise PermissionError('inaccessible workspace')
            yield AuthorityConnection()

        database = SimpleNamespace(read_snapshot=snapshot)
        for observed_scope, observed_project, error in (
                (scope, project, StorageError), (scope, uuid4(), PermissionError),
                (Scope(uuid4(), scope.principal), project, PermissionError)):
            native = ProjectGraph(database, observed_scope, observed_project)
            with self.assertRaises(error):
                idea_queue_reads.FailureOrigins(native, [mission])
        self.assertTrue(any('workspace_visibility_complete' in sql for sql, _ in calls))

    def test_owned_symlink_board_and_storage_rejection(self):
        real = self.root / 'real-state'
        real.mkdir()
        link = self.root / 'linked-state'
        link.symlink_to(real, target_is_directory=True)
        self.assertTrue(link.is_symlink())
        service = self.open_service(link)
        real_service = self.open_service(real)
        graph = self.graph
        self.assertEqual(fixture_repository(service), fixture_repository(real_service))
        _, _, failed = populate(graph, fixture_repository(service), revisions=2, missions=4)
        boards = []
        for observed in (service, real_service):
            board = observed.operator_board(repo_root=str(observed.state_root))
            self.assertEqual(board['repository_root'], str(Path(real).resolve()))
            self.assertEqual(board['repository_identity'], board['repository_root'])
            self.assertEqual(board['repository_roots'], [fixture_repository(service)])
            self.assertEqual({row['mission_id'] for row in board['missions']},
                {node.id for node in failed})
            self.assertTrue(all(row['state'] == 'FAILED' for row in board['missions']))
            boards.append(board)
        self.assertEqual(boards[0]['repository_root'], boards[1]['repository_root'])
        self.assertEqual(boards[0]['repository_identity'], boards[1]['repository_identity'])
        self.assertEqual(
            {row['mission_id'] for row in boards[0]['missions']},
            {row['mission_id'] for row in boards[1]['missions']})
        self.assert_native_authority_rejected(graph)

    def test_partial_or_failed_storage_never_returns_a_clean_board(self):
        _, _, failed = populate(self.graph, self.repo, revisions=2, missions=4)
        board = self.service.operator_board(repo_root=str(self.state))
        self.assertEqual({row['mission_id'] for row in board['missions']}, {node.id for node in failed})
        self.assertTrue(all(row['state'] == 'FAILED' for row in board['missions']))
        self.assert_native_authority_rejected()


class InsertManyCursorContractTest(unittest.TestCase):
    # Candidate 6be6a92ab615813d2de6783741bd4e54353896d8 failed fixture setup.
    # Proof result latency-grok-native-proof-result.json: exit 1, qualified
    # false, canonical budget 300 seconds, elapsed 2.942 seconds. Log
    # latency-grok-native-proof.log stops in _insert_many at
    # conn.executemany with AttributeError: 'Connection' object has no
    # attribute 'executemany'. Checkout latency-retained-proof-20261002.
    # Correction: cursor.executemany on that same native transaction.
    # Affected rerun is tools/postgres_operator_rows_proof.py latency_proof
    # under the unchanged 300-second gate. This test does not claim that
    # supervisor rerun has passed.

    def test_batches_use_the_cursor_on_the_open_transaction(self):
        observed = {'batches': [], 'commits': 0, 'cursor': None}

        class OpenTransaction:
            def cursor(self):
                observed['cursor'] = BatchCursor(self)
                return observed['cursor']

            def commit(self):
                observed['commits'] += 1

        class BatchCursor:
            def __init__(self, connection):
                self.connection = connection
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                self.closed = True
                return False

            def executemany(self, statement, batch):
                observed['batches'].append((statement, list(batch)))

        connection = OpenTransaction()
        rows = [(index,) for index in range(450)]
        statement = 'INSERT INTO graph_nodes VALUES (%s)'
        _insert_many(connection, statement, rows)
        self.assertFalse(hasattr(connection, 'executemany'))
        self.assertEqual(observed['commits'], 0)
        self.assertIs(observed['cursor'].connection, connection)
        self.assertTrue(observed['cursor'].closed)
        self.assertEqual([len(batch) for _, batch in observed['batches']], [200, 200, 50])
        self.assertEqual([row for _, batch in observed['batches'] for row in batch], rows)
        self.assertTrue(all(text == statement for text, _ in observed['batches']))

        class RaisingCursor(BatchCursor):
            def executemany(self, statement, batch):
                super().executemany(statement, batch)
                raise RuntimeError('batch failed')

        class RaisingTransaction(OpenTransaction):
            def cursor(self):
                observed['cursor'] = RaisingCursor(self)
                return observed['cursor']

        raising = RaisingTransaction()
        with self.assertRaises(RuntimeError):
            _insert_many(raising, statement, rows[:1])
        self.assertTrue(observed['cursor'].closed)
        self.assertFalse(hasattr(raising, 'executemany'))
        self.assertEqual(observed['commits'], 0)


if __name__ == '__main__':
    unittest.main()
