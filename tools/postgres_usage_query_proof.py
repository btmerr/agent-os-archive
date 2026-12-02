"""Incremental usage observations match the ledger without blocking reads."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.usage_observation import resource, BurnState
from agentos.usage import burn_report
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def observe(graph, now):
    manager = graph.database.usage_observations
    with manager.lock:
        for entry in manager.entries.values():
            entry['next_at'] = 0
            if 'published' in entry:
                entry['published'] -= 31
    with patch('agentos.storage.usage_observation.time.time', return_value=now.timestamp()):
        started = time.monotonic()
        resource(graph)
        assert time.monotonic()-started < 1
        manager.thread.join(5)
        assert not manager.thread.is_alive()
        result = resource(graph)
    assert result['available'] and not result['stale'], result
    with patch('agentos.usage.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        expected = burn_report(graph)
    value = result['value']
    assert value['engines'] == expected['engines'], (value, expected)
    for window in ('all_time', 'last_5_hours', 'last_7_days'):
        for key in ('record_count', 'observed_tokens'):
            engine_total = sum(bucket[window][key] for bucket in value['engines'].values())
            host_total = sum(bucket[window][key] for bucket in value['hosts'].values())
            assert host_total == engine_total, (window, key, host_total, engine_total)
            model_total = sum(bucket[window][key] for bucket in value['models'].values())
            assert model_total == engine_total, (window, key, model_total, engine_total)
    return result


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, _ = scoped_identity(admin, 'usage observation')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            now = datetime.now(timezone.utc)
            for offset, engine, tokens, cost in ((0, ' codex ', 100, 2.5), (5, 'claude', None, None),
                    (7*24, 'codex', 0, 0), (8*24, 'unknown', True, -1), (-2, None, 12, 1.25)):
                graph.put_node('Event', {'kind': 'run.usage', 'engine': engine, 'tokens': tokens, 'cost_usd': cost,
                    'at': (now-timedelta(hours=offset)).isoformat()}, {'creator': 'fixture'})
            observe(graph, now)
            fresh = graph.put_node('Event', {'kind': 'run.usage', 'engine': 'codex', 'tokens': 5, 'cost_usd': 1.25,
                'at': now.isoformat()}, {'creator': 'fixture'})
            included = []
            original = BurnState.include
            def include(state, row, stamp):
                included.append(row['id'])
                return original(state, row, stamp)
            with patch.object(BurnState, 'include', include):
                observe(graph, now)
            assert included == [fresh.id], included
            # Time passing alone expires rolling windows, including boundaries.
            observe(graph, now+timedelta(hours=6))
            reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
            observe(reading, now+timedelta(hours=6))
            IdentityAdmin(admin).remove_membership(scope.workspace, project, reader)
            try:
                resource(reading)
            except Exception as exc:
                assert getattr(exc, 'sqlstate', None) == '42501', type(exc)
            else:
                raise AssertionError('cached usage survived revocation')
            return {'matches_full_ledger': True, 'only_new_usage_decoded_on_refresh': True,
                    'inclusive_windows_expire_without_writes': True, 'cached_revocation_denied': True,
                    'production_connected': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
