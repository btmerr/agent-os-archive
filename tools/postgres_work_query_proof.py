"""Work cache equivalence, incremental inputs, exact cursors and isolation."""

from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.read_budget import request_read
from agentos.storage import work_observation
from agentos.storage.work_reads import snapshot
from agentos.work_product import WorkProduct
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def baseline(product, boundary, limit=2, cursor=None):
    return product._list_candidates(limit, snapshot=boundary, cursor_key=cursor,
        prepared=product._work_graph(boundary), load_rows=False)[:2]


def selected(product, boundary, limit=2, cursor=None):
    return work_observation.select(product, boundary, limit, cursor)[:2]


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin), warnings.catch_warnings():
        warnings.simplefilter('ignore')
        scope, reader, project, _ = scoped_identity(admin, 'Work references')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            product = WorkProduct(SimpleNamespace(graph=graph))
            roots = [graph.put_node('Idea', {'status': 'queued', 'text': str(index)}, {'creator': 'fixture'})
                     for index in range(4)]
            conversation = graph.put_node('Conversation', {'work_binding': {'work_id': 'idea-'+roots[1].id}, 'status': 'ready'},
                {'creator': 'fixture'})
            graph.put_edge(conversation.id, roots[0].id, 'derived_from')
            mission = graph.put_node('Mission', {'goal': 'Bound'}, {'creator': 'fixture'})
            graph.put_edge(conversation.id, mission.id, 'proposes')
            graph.put_node('Mission', {'goal': 'Standalone'}, {'creator': 'fixture'})
            # The membership read projects heavy payload keys away (2026-10-13):
            # a 3 MB planning projection and transcript turns with extra keys
            # never reach the observation; role and text do, and Ideas stay whole.
            heavy = graph.put_node('Conversation', {
                'status': 'ready', 'planning_impact': {'architecture_projection': {'m': ['x' * 1000] * 3000}},
                'turns': [{'role': 'user', 'text': 'First ask', 'mission': {'spec': 'y' * 50000}},
                          {'role': 'oracle', 'text': 'Reply', 'draft': 'z' * 50000}]}, {'creator': 'fixture'})
            graph.put_edge(heavy.id, roots[2].id, 'derived_from')
            heavy_mission = graph.put_node('Mission', {'goal': 'Heavy', 'planning_impact': {'m': ['x' * 1000] * 3000},
                                                       'obligation_contract': {'rows': ['o' * 1000] * 100},
                                                       'manifest_digest': 'd'}, {'creator': 'fixture'})
            graph.put_edge(heavy.id, heavy_mission.id, 'proposes')
            from agentos.intent_trace import WORK_LIFECYCLE_EDGES
            from agentos.storage.graph import _node
            from agentos.storage.work_reads import facts
            projected = {row['id']: _node(row).payload for row in facts(graph, snapshot(graph), WORK_LIFECYCLE_EDGES)[0]}
            assert projected[heavy.id] == {'status': 'ready', 'turns': [{'role': 'user', 'text': 'First ask'},
                                                                        {'role': 'oracle', 'text': 'Reply'}]}, projected[heavy.id]
            assert projected[heavy_mission.id] == {'goal': 'Heavy', 'manifest_digest': 'd'}, projected[heavy_mission.id]
            assert projected[roots[0].id] == {'status': 'queued', 'text': '0'}
            assert sum(len(str(payload)) for payload in projected.values()) < 10_000
            solo = graph.put_node('Conversation', {'status': 'ready', 'planning_impact': {'m': 'x' * 100000},
                'turns': [{'role': 'user', 'text': 'Solo ask', 'mission': {'spec': 'y' * 50000}}]}, {'creator': 'fixture'})
            assert any(row['id'] == solo.id for row in selected(product, snapshot(graph), limit=100)[0])
            old = snapshot(graph)
            initial = selected(product, old)
            assert initial == baseline(product, old)
            cursor = (initial[0][1]['updated_at'], initial[0][1]['work_id'])
            following = selected(product, old, cursor=cursor)
            # A hundred unrelated records cannot trigger a Work reconstruction.
            with graph.transaction() as tx:
                for index in range(100):
                    tx.put_node('Event', {'kind': 'irrelevant', 'i': index}, {'creator': 'fixture'})
            with patch.object(work_observation, 'facts', side_effect=AssertionError('irrelevant history invalidated Work')):
                with request_read():
                    assert selected(product, snapshot(graph)) == initial
            revised = graph.put_node('Idea', {'status': 'queued', 'text': 'revision'}, {'creator': 'fixture'})
            graph.put_edge(revised.id, roots[2].id, 'supersedes')
            event = graph.put_node('Event', {'kind': 'workflow.transition', 'at': '2099-01-01T00:00:00Z'}, {'creator': 'fixture'})
            graph.put_edge(mission.id, event.id, 'produced')
            current = snapshot(graph)
            with patch.object(work_observation, 'facts', wraps=work_observation.facts) as reads:
                changed = selected(product, current)
            assert reads.call_args.kwargs['after'] == old
            assert changed == baseline(product, current)
            assert selected(product, old, cursor=cursor) == following
            # A cold/evicted cursor is rebuilt off the request thread.
            manager = database.work_observations
            with manager.lock:
                manager.entries[(scope, project)]['versions'].clear()
            entered, release = Event(), Event()
            original = work_observation.hydrate
            def held(*args, **kwargs):
                entered.set()
                assert release.wait(5)
                return original(*args, **kwargs)
            try:
                with patch.object(work_observation, 'hydrate', held), request_read():
                    try:
                        selected(product, old, cursor=cursor)
                    except StorageError as exc:
                        assert str(exc) == 'storage.work_projection_pending'
                    else:
                        raise AssertionError('cold HTTP rebuilt synchronously')
                    assert entered.wait(2)
            finally:
                release.set()
                manager.thread.join(5)
            assert not manager.thread.is_alive()
            with request_read():
                assert selected(product, old, cursor=cursor) == following
            try:
                with graph.transaction() as tx:
                    rolled = tx.put_node('Idea', {'status': 'queued', 'text': 'rolled back'}, {'creator': 'fixture'})
                    provisional = selected(product, snapshot(graph), limit=100)[0]
                    assert any(row['id'] == rolled.id for row in provisional)
                    raise RuntimeError('fixture rollback')
            except RuntimeError:
                pass
            graph.put_node('Idea', {'status': 'queued', 'text': 'committed'}, {'creator': 'fixture'})
            after = snapshot(graph)
            assert selected(product, after, limit=100) == baseline(product, after, limit=100)
            assert all(row['id'] != rolled.id for row in selected(product, after, limit=100)[0])
            reading = WorkProduct(SimpleNamespace(graph=ProjectGraph(database, Scope(scope.workspace, reader), project)))
            selected(reading, after)
            IdentityAdmin(admin).remove_membership(scope.workspace, project, reader)
            try:
                selected(reading, after)
            except Exception as exc:
                assert getattr(exc, 'sqlstate', None) == '42501'
            else:
                raise AssertionError('cached Work survived revocation')
            return {'same_binding_and_membership_results': True, 'irrelevant_history_does_not_rebuild': True,
                    'only_delta_inputs_fetched': True, 'old_cursor_replays_after_changes_and_eviction': True,
                    'cold_http_does_not_build': True, 'rollback_never_publishes': True,
                    'cached_revocation_denied': True, 'production_connected': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
