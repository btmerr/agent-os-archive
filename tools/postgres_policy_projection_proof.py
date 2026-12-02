"""Scoped latest policy changes remain visible beyond a full graph read page."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import policy
from agentos.server import policy_projection
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.node_reads import latest_policy_changes
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-policy-projection-') as temporary, native_fixture(binaries) as (dsn, admin):
        scope, reader, project, other = scoped_identity(admin, 'policy projection')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        identities = IdentityAdmin(admin)
        empty_project = identities.project(scope.workspace, 'empty policy baseline')
        identities.membership(scope.workspace, empty_project, scope.principal, 'owner')
        empty = ProjectGraph(database, scope, empty_project)
        store = policy.PolicyStore(Path(temporary) / 'policy.json')
        first, second, unchanged = list(policy.REGISTRY)[:3]
        facts = [
            {'kind': policy.EVENT_KIND, 'key': first, 'actor': 'older', 'old': 3},
            {'kind': policy.EVENT_KIND, 'key': first, 'actor': 'owner', 'old': {'exact': [False, None, 7]}},
            {'kind': policy.EVENT_KIND, 'key': second, 'actor': None, 'old': False},
            {'kind': policy.EVENT_KIND, 'key': 'unregistered.fixture', 'actor': 'ignored', 'old': 8},
            {'kind': 'unrelated', 'key': first, 'actor': 'wrong-kind', 'old': 9},
        ]
        expected = {}
        try:
            for payload in facts:
                node = graph.put_node('Event', payload, {'creator': 'fixture'})
                if payload['kind'] == policy.EVENT_KIND and payload['key'] in policy.REGISTRY:
                    expected[payload['key']] = {'actor': payload['actor'], 'at': node.created_at, 'old': payload['old']}
            # The current graph read page cannot reach these older policy facts.
            with graph.transaction() as tx:
                for number in range(1005):
                    tx.put_node('Event', {'kind': 'fixture.noise', 'n': number}, {'creator': 'fixture'})
            private = ProjectGraph(database, scope, other)
            private.put_node('Event', {'kind': policy.EVENT_KIND, 'key': first,
                'actor': 'private-owner', 'old': 'private'}, {'creator': 'fixture'})
            with patch.object(policy, '_store', return_value=store):
                baseline = policy_projection(SimpleNamespace(graph=empty))
                with patch.object(graph, 'nodes_of_type', side_effect=AssertionError('broad read')):
                    actual = policy_projection(SimpleNamespace(graph=graph))
                assert set(actual) == set(policy.REGISTRY)
                for key, row in actual.items():
                    assert row['last_changed'] == expected.get(key), (key, row)
                    assert {k: v for k, v in row.items() if k != 'last_changed'} == {
                        k: v for k, v in baseline[key].items() if k != 'last_changed'}
                assert actual[unchanged]['last_changed'] is None
                readonly = ProjectGraph(database, Scope(scope.workspace, reader), project)
                assert policy_projection(SimpleNamespace(graph=readonly)) == actual
                denied = ProjectGraph(database, Scope(scope.workspace, reader), other)
                rejected(psycopg.errors.InsufficientPrivilege,
                    lambda: policy_projection(SimpleNamespace(graph=denied)))
                # Legal within a write transaction: no nested snapshot escalation.
                with graph.transaction():
                    assert len(latest_policy_changes(graph)) == 2
                IdentityAdmin(admin).remove_membership(scope.workspace, project, reader)
                rejected(psycopg.errors.InsufficientPrivilege,
                    lambda: policy_projection(SimpleNamespace(graph=readonly)))
        finally:
            database.close()
    return dict(latest_per_registered_key=True, beyond_first_1000_events=True,
        exact_actor_timestamp_old=True, existing_typed_response_preserved=True,
        private_project_and_revocation_denied=True, write_transaction_compatible=True,
        providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
