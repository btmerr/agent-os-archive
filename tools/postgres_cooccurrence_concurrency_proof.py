"""Disposable PostgreSQL rebuild contention, source fencing and publish proof."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage import cooccurrence as native
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.derived_cache import reset
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def paused(graph, target, name, action, *, error=None):
    entered, resume = Event(), Event()
    original = getattr(target, name)

    def wait_once(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert resume.wait(15), 'fixture pause timed out'
        return original(*args, **kwargs)

    with patch.object(target, name, wait_once), ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(native.rebuild, graph)
        try:
            assert entered.wait(10), 'rebuild did not reach fixture pause'
            result = action()
        finally:
            resume.set()
        if error:
            rejected(error, lambda: pending.result(timeout=30))
        else:
            assert pending.result(timeout=30) > 0
    return result


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, _ = scoped_identity(admin, 'rebuild contention')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            with graph.transaction() as tx:
                missions = [tx.put_node('Mission', {'goal': f'item {index}',
                    'writable_paths': [f'package{index // 9}/feature{index // 9}/item{index}.ext{index // 9}']},
                    {'creator': 'fixture'}) for index in range(500)]
            jobs = JobStore(database, None)

            # Idle expiry must finish while another writer still owns the lock.
            entered, resume = Event(), Event()
            def held_writer():
                with graph.transaction():
                    entered.set()
                    assert resume.wait(10)
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(held_writer)
                try:
                    assert entered.wait(5)
                    assert not pending.done()
                    assert jobs.expire(scope, project) == 0
                    assert not pending.done()
                finally:
                    resume.set()
                pending.result(timeout=10)

            def expire():
                started = monotonic()
                assert jobs.expire(scope, project) == 0
                elapsed = monotonic() - started
                assert elapsed < 2, elapsed
                return elapsed
            during_read = paused(graph, native.scoring, 'matchable_tokens', expire)
            during_score = paused(graph, native._Replacement, 'score', expire)

            # A new asserted link between snapshot and publish forces a fresh
            # pass. An empty cache reset must fence even without new graph edges.
            for change in (
                lambda: graph.put_edge(missions[0].id, missions[1].id, 'derived_from'),
                lambda: graph.put_edge(missions[0].id, missions[1].id, 'derived_from',
                    kind='derived', method='cooccurrence', weight=0.1),
                lambda: clear_cache(graph),
            ):
                with patch.object(native, '_prepare', wraps=native._prepare) as preparation:
                    paused(graph, native._Replacement, 'score', change)
                    assert preparation.call_count == 2

            before = graph.mutation_token()
            with patch.object(native._Replacement, 'score', side_effect=RuntimeError('scoring failed')):
                rejected(RuntimeError, lambda: native.rebuild(graph))
            assert graph.mutation_token() == before

            # Revocation during computation must prevent publication.
            catalog = IdentityAdmin(admin)
            catalog.membership(scope.workspace, project, reader, 'writer')
            delegated = ProjectGraph(database, Scope(scope.workspace, reader), project)
            before = graph.mutation_token()
            paused(delegated, native._Replacement, 'score',
                   lambda: catalog.membership(scope.workspace, project, reader, 'reader'),
                   error=psycopg.errors.InsufficientPrivilege)
            # Revocation itself appends authority history, but no graph/cache
            # replacement may be committed under the revoked writer role.
            assert graph.mutation_token()[1:] == before[1:]

            # Repeated source changes never publish stale staged edges. Keep
            # the prior reset epoch even when the one allowed retry also loses.
            score = native._Replacement.score
            def changed(replacement):
                score(replacement)
                graph.put_node('Event', {}, {'creator': 'fixture'})
            before = graph.mutation_token()[2]
            with patch.object(native._Replacement, 'score', changed):
                rejected(StorageError, lambda: native.rebuild(graph))
            assert graph.mutation_token()[2] == before

            publish = native._publish
            duration = []
            def timed(*args):
                started = monotonic()
                publish(*args)
                duration.append(monotonic() - started)
            with patch.object(native, '_publish', timed):
                edges = native.rebuild(graph)
            assert edges >= 1980 and duration[0] < 2, (edges, duration)
            assert graph.verify_integrity()['healthy']
            return dict(schema='agentos.cooccurrence-concurrency-proof.v1', missions=500, edges=edges,
                idle_expiry_does_not_wait_for_writer=True, reads_and_scoring_allow_job_expiry=True,
                read_expiry_seconds=round(during_read, 4), score_expiry_seconds=round(during_score, 4),
                publish_seconds=round(duration[0], 4), concurrent_sources_fenced=True,
                revocation_denied=True, scoring_failure_keeps_prior=True,
                providers_invoked=False, production_connected=False)
        finally:
            database.close()


def clear_cache(graph):
    with graph.transaction() as tx:
        reset(tx, native.scoring.METHOD)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
