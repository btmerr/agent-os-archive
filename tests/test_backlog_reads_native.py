"""Native backlog reads: bounded eligibility facts and one snapshot per call.

The live backlog took 8-21 s (2026-10-08) because eligibility loaded the
whole supersedes/derived_from/proposes component of every queued Idea, which
reaches the brain's Event history, and then re-read each Idea in its own
transaction. These tests pin the output to the pre-change read and pin the
work per call by counting statements and loaded nodes, not by timing.
"""

import hashlib
import json
from pathlib import Path
import tempfile
from unittest import mock

from agentos.idea_queue import IdeaQueue
from agentos.mission_queries import raw_node
from agentos.storage import idea_claim_facts
from agentos.storage.blobs import BlobStore
from agentos.storage.idea_queue_reads import actionable
from agentos.storage.jobs import JobStore
from tests.native_case import NativeCase

REPO = '/fixture/repo'
CREATOR = {'creator': 'fixture'}


class CompleteFacts(idea_claim_facts.ClaimFacts):
    """The pre-change read: the complete connected component."""

    def __init__(self, tx, identities, *, eligibility=False):
        super().__init__(tx, identities)


def reference(graph):
    """Pre-change queued() and raw_queued() output, read the old way."""
    with mock.patch.object(idea_claim_facts, 'ClaimFacts', CompleteFacts):
        queued = actionable(graph, ())[:100]
    ids = {item['idea_id'] for item in queued}
    return queued, [raw_node(graph.require(identity)) for identity in sorted(ids, reverse=True)]


class BacklogReadsNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.queue = IdeaQueue(self.graph, mission_row=lambda identity: None)
        self.expected, self.events, self.anchors = set(), [], []
        self.goal = self.graph.put_node('Memory', {'statement': 'Drain the backlog',
            'tags': ['standing-intent'], 'scope': {'repo_root': REPO}}, CREATOR)
        for number in range(6):
            self.expected.add(self.idea(f'plain {number}').id)
        older = self.idea('revised', text='first draft')
        self.expected.add(self.supersede(older, 'revised').id)
        retired = self.idea('retired')
        self.supersede(retired, 'retired', status='retired')
        # Settled: its planning claim proposed a Mission that was cancelled.
        planning = self.idea('settled', status='planning')
        self.conversation(planning, self.mission_in('settled', 'CANCELLED'))
        self.expected.add(self.supersede(planning, 'settled').id)
        # A failed planning Conversation is not a claim.
        failed = self.idea('failed planning')
        self.conversation(failed, failed_after=True)
        self.expected.add(failed.id)
        # Live claims: an open Mission, a Conversation with no Mission yet, and
        # a newer Conversation revision that proposes an open Mission.
        self.conversation(self.idea('live mission'), self.mission_in('live', None))
        self.conversation(self.idea('no mission yet'))
        revised = self.idea('revised conversation')
        first = self.conversation(revised, self.mission_in('first', 'CANCELLED'))
        newer = self.graph.put_node('Conversation', {'status': 'planned', 'repository_root': REPO}, CREATOR)
        self.graph.put_edge(newer.id, first.id, 'supersedes')
        self.graph.put_edge(newer.id, self.mission_in('second', None), 'proposes')
        planned = self.idea('active job')
        JobStore(self.database, BlobStore(Path(self.enterContext(tempfile.TemporaryDirectory())))).accept(
            self.scope, self.project, job_id='fixture-job', kind='fixture', request={'idea_id': planned.id})
        self.history(60)

    def idea(self, label, *, status='queued', text=None):
        node = self.graph.put_node('Idea', {'text': text or f'{label} ' + 'x' * 200,
            'repository_root': REPO, 'tags': ['fixture'], 'status': status}, CREATOR)
        self.anchors.append(node.id)
        return node

    def supersede(self, older, label, *, status='queued'):
        node = self.graph.put_node('Idea', {'text': f'{label} ' + 'y' * 200, 'repository_root': REPO,
            'tags': ['fixture'], 'status': status}, {'creator': 'fixture', 'work_operation': 'save'})
        self.graph.put_edge(node.id, older.id, 'supersedes')
        return node

    def mission_in(self, label, state):
        mission = self.mission(f'mission-{label}-{len(self.anchors)}', payload={
            'repository': {'root': REPO, 'base_commit': 'a' * 40}})
        if state == 'CANCELLED':
            self.advance(mission.id, ('CANCELLED', 'cancel'))
        self.anchors.append(mission.id)
        return mission.id

    def conversation(self, idea, mission=None, *, failed_after=False):
        node = self.graph.put_node('Conversation', {'status': 'planned', 'repository_root': REPO,
            'turns': [{'role': 'planner', 'text': 'plan ' * 100}]}, CREATOR)
        self.graph.put_edge(node.id, idea.id, 'derived_from')
        if mission is not None:
            self.graph.put_edge(node.id, mission, 'proposes')
        if failed_after:
            failed = self.graph.put_node('Conversation', {'status': 'failed', 'repository_root': REPO}, CREATOR)
            self.graph.put_edge(failed.id, node.id, 'supersedes')
        return node

    def history(self, count):
        """Brain bookkeeping: Events that derive from each other, Ideas and Missions."""
        with self.graph.transaction() as tx:
            previous = self.events[-1] if self.events else self.goal.id
            for number in range(count):
                event = tx.put_node('Event', {'kind': 'operator_brain.turn_feedback',
                    'report': 'e' * 500, 'number': len(self.events)}, CREATOR)
                tx.put_edge(event.id, previous, 'derived_from')
                tx.put_edge(event.id, self.anchors[number % len(self.anchors)], 'derived_from')
                self.events.append(event.id)
                previous = event.id

    def statements(self, call):
        metrics = self.database.query_metrics
        before = metrics.snapshot()['totals']['calls']
        result = call()
        return result, metrics.snapshot()['totals']['calls'] - before

    def test_output_is_byte_identical_to_the_complete_traversal(self):
        old_queued, old_raw = reference(self.graph)
        self.assertEqual({item['idea_id'] for item in old_queued}, self.expected)
        self.assertEqual(json.dumps(self.queue.queued()), json.dumps(old_queued))
        self.assertEqual(json.dumps(self.queue.raw_queued()), json.dumps(old_raw))

    def test_statements_per_call_do_not_grow_with_ideas_or_history(self):
        raw, first = self.statements(self.queue.raw_queued)
        self.assertEqual(len(raw), len(self.expected))
        for number in range(20):
            self.idea(f'later {number}')
        self.history(60)
        raw, second = self.statements(self.queue.raw_queued)
        self.assertEqual(len(raw), len(self.expected) + 20)
        self.assertEqual(second, first)
        # One snapshot: no per-Idea transaction (that was 5 statements each).
        self.assertLess(first, 25)

    def test_eligibility_facts_load_only_conversation_status(self):
        # Each Conversation carries its planning transcript. On 2026-11-15 one
        # board read decoded 404 MB of them and the Brain hit its 3 GB ceiling
        # within a minute of every start.
        loaded = []

        class Recording(idea_claim_facts.ClaimFacts):
            def __init__(self, *args, **options):
                super().__init__(*args, **options)
                loaded.append(self.nodes)

        with mock.patch.object(idea_claim_facts, 'ClaimFacts', Recording):
            self.queue.raw_queued()
        conversations = [node for node in loaded[0].values() if node.type == 'Conversation']
        self.assertGreaterEqual(len(conversations), 5)
        self.assertEqual({tuple(node.payload) for node in conversations}, {('status',)})
        self.assertIn('failed', {node.payload['status'] for node in conversations})
        for node in conversations:
            self.assertEqual(node.payload['status'], self.graph.require(node.id).payload['status'])
        # Ideas keep their whole payload: the queue returns them.
        self.assertTrue(all('text' in node.payload for node in loaded[0].values() if node.type == 'Idea'))

    def test_conversation_status_comes_from_its_digest(self):
        # Reading the status from query_payload decompressed every transcript:
        # about 900 ms per backlog read on the live core (2026-11-25). The
        # stored digest answers the statuses eligibility compares.
        project = f"SELECT {idea_claim_facts.SLIM_CONVERSATION} FROM (VALUES ('Conversation', %s::jsonb, %s::text, ''::bytea)) " \
            "candidate(type, query_payload, query_status, payload)"
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            def projected(document, status):
                return json.loads(bytes(conn.execute(project, (json.dumps(document), status)).fetchone()['payload']))
            # The digest wins over the document, so the document was never read.
            self.assertEqual(projected({'status': 'other'}, hashlib.md5(b'failed').hexdigest()), {'status': 'failed'})
            self.assertEqual(projected({'status': 'other'}, hashlib.md5(b'delivered').hexdigest()), {'status': 'delivered'})
            self.assertEqual(projected({'status': 'other'}, None), {})
            # Any other status still reads the document.
            self.assertEqual(projected({'status': 'planned', 'turns': []}, hashlib.md5(b'planned').hexdigest()),
                             {'status': 'planned'})
        # On stored rows the projection matches the full payload's status.
        stored = [self.graph.put_node('Conversation', payload, CREATOR) for payload in (
            {'status': 'delivered', 'turns': ['t']}, {'status': 'failed'}, {'turns': ['t']}, {'status': 'planned'})]
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            rows = conn.execute(f"SELECT id,{idea_claim_facts.SLIM_CONVERSATION} FROM graph_nodes "
                "WHERE workspace_id=%s AND id=ANY(%s)", (self.graph.scope.workspace, [node.id for node in stored])).fetchall()
        expected = {node.id: ({'status': node.payload['status']} if 'status' in node.payload else {}) for node in stored}
        self.assertEqual({row['id']: json.loads(bytes(row['payload'])) for row in rows}, expected)

    def test_eligibility_facts_never_load_brain_history(self):
        loaded = []

        class Recording(idea_claim_facts.ClaimFacts):
            def __init__(self, *args, **options):
                super().__init__(*args, **options)
                loaded.append(set(self.nodes))

        with mock.patch.object(idea_claim_facts, 'ClaimFacts', Recording):
            self.queue.raw_queued()
            self.history(120)
            self.queue.raw_queued()
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0], loaded[1])
        self.assertFalse(loaded[1] & set(self.events))
        self.assertNotIn(self.goal.id, loaded[1])
        # Since 2026-11-06 the complete walk the board read uses stays off the
        # history too: following it grew the Brain driver to 7.5 GB.
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            from agentos.storage.graph import GraphStore
            complete = CompleteFacts(GraphStore(conn, self.graph.scope, self.graph.project,
                                                project_only=True), sorted(self.expected))
        self.assertFalse(set(complete.nodes) & set(self.events))
