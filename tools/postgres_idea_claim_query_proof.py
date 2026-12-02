"""Batched eligibility retains exact queued-Idea claim and isolation rules."""

from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.idea_claim_facts import ClaimFacts
from agentos.storage.idea_planning_claims import eligible
from agentos.storage.idea_queue_reads import actionable
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def verdict(tx, identity, facts=None):
    try:
        return eligible(tx, identity, facts=facts).id
    except Exception as exc:
        return type(exc), getattr(exc, 'code', str(exc))


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, _ = scoped_identity(admin, 'batched claims')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            identities, expected = [], set()
            for label in ('free', 'planning', 'failed-conversation', 'closed-build', 'open-build', 'revised'):
                node = graph.put_node('Idea', {'status': 'queued', 'text': label}, {'creator': 'fixture'})
                identities.append(node.id)
                if label in ('free', 'failed-conversation', 'closed-build', 'revised'):
                    expected.add(node.id)
                if label == 'revised':
                    head = graph.put_node('Idea', dict(node.payload), {'creator': 'fixture'})
                    graph.put_edge(head.id, node.id, 'supersedes')
                    expected.remove(node.id)
                    expected.add(head.id)
                    identities.append(head.id)
                elif label != 'free':
                    conversation = graph.put_node('Conversation', {'status': 'failed' if label == 'failed-conversation' else 'ready'},
                        {'creator': 'fixture'})
                    graph.put_edge(conversation.id, node.id, 'derived_from')
                    if label in ('closed-build', 'open-build'):
                        workflow = WorkflowStore(database)
                        workflow.create(scope, project, mission_id=label, goal=label, key=label)
                        graph.put_edge(conversation.id, label, 'proposes')
                        if label == 'closed-build':
                            workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state='CANCELLED',
                                trigger='cancel', expected_version=0), key='close-fixture')
            before = graph.mutation_token()
            with database.transaction(scope, snapshot=True) as conn:
                tx = GraphStore(conn, scope, project, project_only=True)
                facts = ClaimFacts(tx, identities)
                baseline = [verdict(tx, identity) for identity in identities]
                # Once fetched, eligibility must issue no per-Idea SQL.
                with patch('agentos.storage.metrics_cursor.ClientCursor.execute', side_effect=AssertionError('N+1 SQL')):
                    batched = [verdict(tx, identity, facts) for identity in identities]
                assert batched == baseline, (batched, baseline)
            assert {row['idea_id'] for row in actionable(graph, [])} == expected
            assert graph.mutation_token() == before
            reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
            try:
                actionable(reading, [])
            except StorageError as exc:
                assert str(exc) == 'storage.idea_visibility_incomplete'
            else:
                raise AssertionError('partial visibility accepted')
            return {'batched_matches_original_eligibility': True, 'no_per_idea_sql': True,
                    'failed_closed_open_and_revised_claims': True, 'partial_visibility_denied': True,
                    'read_only': True, 'production_connected': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
