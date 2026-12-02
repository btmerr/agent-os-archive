"""Disposable cockpit batching, projection parity, and scope rejection."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.brain import BRAIN_EPOCH, thread_view
from agentos.graph import NODE_TYPES
from agentos.storage import brain_thread_reads, cockpit_reads
from agentos.storage.conversations import ConversationStore
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli


def individual(graph, nodes, edge_type, *, direction='out', source_refs=False):
    # Deliberately load full nodes: this is the reference for the compact read.
    return {node.id: [target for _, target in graph.neighbors(
        node.id, edge_type=edge_type, direction=direction)] for node in nodes}


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    from psycopg.errors import InsufficientPrivilege
    with native_fixture(binaries) as (dsn, admin), TemporaryDirectory() as directory:
        scope, reader, project, private = scoped_identity(admin, 'cockpit')
        catalog = IdentityAdmin(admin)
        host = catalog.host(scope.workspace, 'fixture')
        db = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(db, scope, project)
        repo = str(Path(directory).resolve())
        creator = {'creator': 'fixture'}
        try:
            with graph.transaction() as tx:
                owners = []
                for index in range(180):
                    epoch = BRAIN_EPOCH if index % 2 else BRAIN_EPOCH - 1
                    base = dict(repo_root=repo, brain_epoch=epoch, agent_role='operator')
                    owner = tx.put_node('Event', dict(base, kind='operator_brain.owner_chat', message=str(index)), creator)
                    reply = tx.put_node('Event', dict(base, kind='operator_brain.chat_reply', report='reply'), creator)
                    tx.put_edge(reply.id, owner.id, 'derived_from')
                    owners.append(owner)
                memory = tx.put_node('Memory', {'tags': ['standing-intent'], 'scope': {'repo_root': repo}, 'statement': 'old'}, creator)
                newer = tx.put_node('Memory', {'tags': ['standing-intent', f'brain-epoch-{BRAIN_EPOCH}'], 'scope': {'repo_root': repo}, 'statement': 'new'}, creator)
                tx.put_edge(newer.id, memory.id, 'supersedes')
                decision = tx.put_node('Decision', dict(base, kind='operator_brain.authorization', question='Approve?'), creator)
                answer = tx.put_node('Answer', {'choice': 'authorize'}, creator)
                tx.put_edge(answer.id, decision.id, 'answers')
                tx.put_node('Event', dict(base, kind='operator_brain.owner_chat', repo_root=repo+'/other'), creator)
            for kwargs in ({'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator'}, {'previous_only': True}, {}):
                before = db.query_metrics.snapshot()['totals']['calls']
                with patch.object(brain_thread_reads, 'related_nodes', individual):
                    expected = thread_view(graph, repo, limit=1000, **kwargs)
                slow_calls = db.query_metrics.snapshot()['totals']['calls'] - before
                before = db.query_metrics.snapshot()['totals']['calls']
                actual = thread_view(graph, repo, limit=1000, **kwargs)
                fast_calls = db.query_metrics.snapshot()['totals']['calls'] - before
                assert actual == expected
                assert fast_calls < slow_calls / 4, (fast_calls, slow_calls)
                assert thread_view(graph, repo, limit=1, **kwargs) == actual[-1:]
            expected = sorted([node for kind in NODE_TYPES - {'Memory'}
                for node in graph.nodes_of_type(kind, limit=5)], key=lambda node: node.id, reverse=True)[:5]
            with patch.object(cockpit_reads, '_node', wraps=cockpit_reads._node) as decode:
                assert cockpit_reads.activity_nodes(graph, 5) == expected
                assert decode.call_count == 5
            from agentos.brain import OperatorBrain
            brain = object.__new__(OperatorBrain)
            # _intent_node keys its per-snapshot memo on repo_root and service.
            brain.graph, brain.operator_actor, brain.repo_root, brain.service = graph, 'fixture', repo, None
            brain._same_repository = lambda value: value == repo
            previous = newer
            for index in range(40):
                current = graph.put_node('Memory', {'tags': ['standing-intent', f'brain-epoch-{BRAIN_EPOCH}'],
                    'scope': {'repo_root': repo}, 'statement': str(index)}, creator)
                graph.put_edge(current.id, previous.id, 'supersedes')
                previous = current
            before = db.query_metrics.snapshot()['totals']['calls']
            with patch.object(brain_thread_reads, 'related_nodes', individual):
                expected_intent = brain._intent_node()
            slow_calls = db.query_metrics.snapshot()['totals']['calls'] - before
            before = db.query_metrics.snapshot()['totals']['calls']
            assert brain._intent_node() == expected_intent == current
            assert db.query_metrics.snapshot()['totals']['calls'] - before < slow_calls / 4
            conversation = graph.put_node('Conversation', {'turns': [{'role': 'owner', 'text': 'original'}]}, creator)
            store = ConversationStore(db)
            store.bind(scope, project, conversation.id, expected_version=-1, key='open')
            revision = graph.put_node('Conversation', {'turns': [{'role': 'owner', 'text': 'original'}, {'role': 'oracle', 'text': 'latest'}]}, creator)
            graph.put_edge(revision.id, conversation.id, 'supersedes')
            with mission_services(db, scope, reader, project, host, Path(directory)) as (service, _):
                views = service.open_conversations()
                assert len(views) == 1 and views[0]['conversation_id'] == revision.id
                assert views[0]['last_oracle'] == 'latest'
                mission = graph.put_node('Mission', {'goal': 'bound'}, creator)
                graph.put_edge(revision.id, mission.id, 'proposes')
                store.bind(scope, project, revision.id, mission.id, expected_version=0, key='bound')
                assert service.open_conversations() == []
            hidden = ProjectGraph(db, Scope(scope.workspace, reader), private)
            denied = ProjectGraph(db, Scope(scope.workspace, reader), project)
            rejected(InsufficientPrivilege, lambda: cockpit_reads.activity_nodes(hidden, 5))
            rejected(InsufficientPrivilege, lambda: cockpit_reads.open_conversation_rows(hidden))
            rejected(InsufficientPrivilege, lambda: brain_thread_reads.related_nodes(hidden, owners, 'derived_from'))
            catalog.revoke(scope.workspace, reader)
            rejected(InsufficientPrivilege, lambda: cockpit_reads.activity_nodes(denied, 5))
            rejected(InsufficientPrivilege, lambda: thread_view(denied, repo))
            return {'thread_projection_equal': True, 'relationship_queries_reduced': True,
                'activity_decodes_page_only': True, 'conversation_head_and_binding_preserved': True,
                'project_and_revocation_checks_preserved': True, 'production_connected': False}
        finally:
            db.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
