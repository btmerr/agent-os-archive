"""Prove durable reviews on a fresh native cluster; never production or providers."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.library_materials import MaterialError, MaterialsCatalog
from agentos.library_reviews import ReviewStore, linked_work
from agentos.storage.database import Database, Scope
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin), TemporaryDirectory() as temp:
        scope, reader, project, private = scoped_identity(admin, 'Library review proof')
        db = Database(make_conninfo(dsn, user='aos_runtime'), max_connections=4)
        try:
            graph = ProjectGraph(db, scope, project)
            folder = Path(temp)
            path = folder / 'plan.md'
            path.write_text('# Native source\n\n## Schedule\nOwner-controlled scheduling.\n')
            catalog = MaterialsCatalog([dict(id='proof', name='Proof', root=str(folder), mode='folder')])
            document = catalog.scan()[0][0]
            idea = graph.put_node('Idea', {'text': 'Existing scheduling work', 'status': 'queued'}, {'creator': 'proof'})
            foreign = ProjectGraph(db, scope, private).put_node('Idea', {'text': 'Private'}, {'creator': 'proof'})
            matches = linked_work(graph, 'scheduling')
            assert [item['id'] for item in matches['items']] == [idea.id]
            assert matches['items'][0]['status'] == 'Queued'
            body = dict(request_id=str(uuid4()), source_key=document['source_key'], source_digest=document['digest'], scope_id='document',
                        base_review_id=None, disposition='worth_pursuing', note='Add the scheduling UI.',
                        links=[dict(id=idea.id, relation='overlap')])
            def save(payload):
                return ReviewStore(ProjectGraph(db, scope, project)).save(document, payload, actor=str(scope.principal), owner=True)
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = list(pool.map(save, [body, body]))
            assert first['review']['id'] == second['review']['id']
            first_id = first['review']['id']
            assert len(list(ReviewStore(graph).records())) == 1
            # Two separate operations against one base: exactly one can win.
            def race(note):
                try:
                    return save({**body, 'request_id':str(uuid4()), 'base_review_id':first_id, 'note':note})['review']['id']
                except MaterialError as error:
                    assert error.code == 'library.review_changed'
                    return None
            with ThreadPoolExecutor(max_workers=2) as pool:
                raced = list(pool.map(race, ['First edit', 'Second edit']))
            assert sum(value is not None for value in raced) == 1
            assert len(list(ReviewStore(graph).records())) == 2
            latest = ReviewStore(graph).latest(document['id'], 'document')
            try:
                save({**body, 'request_id':str(uuid4()), 'base_review_id':latest.id,
                      'links':[dict(id=foreign.id, relation='reference')]})
                raise AssertionError('cross-project link accepted')
            except MaterialError as error:
                assert error.code == 'library.link_unavailable'
            reading = ProjectGraph(db, Scope(scope.workspace, reader), project)
            try:
                ReviewStore(reading).save(document, {**body,'request_id':str(uuid4())}, actor='reader',owner=True)
                raise AssertionError('reader wrote review')
            except psycopg.errors.InsufficientPrivilege:
                pass
            from agentos.storage.identity import IdentityAdmin
            IdentityAdmin(admin).membership(scope.workspace, project, reader, 'writer')
            try:
                ReviewStore(reading).save(document, {**body,'request_id':str(uuid4())},actor='writer',owner=True)
                raise AssertionError('writer masqueraded as owner')
            except MaterialError as error:
                assert error.code == 'library.review_owner_required'
            assert not list(ReviewStore(ProjectGraph(db, scope, private)).records())
            path.write_text('# New source\n')
            changed = catalog.scan()[0][0]
            assert ReviewStore(graph).state(changed)['status'] == 'source_changed'
            try:
                ReviewStore(graph).save(changed, {**body,'request_id':str(uuid4()),'base_review_id':latest.id},actor='owner',owner=True)
                raise AssertionError('stale source accepted')
            except MaterialError as error:
                assert error.code == 'library.source_changed'
            assert graph.get(idea.id).payload['status'] == 'queued'
            assert not graph.nodes_of_type('Mission')
            expected = latest.id
        finally:
            db.close()
        # Cold client proves persistence, not just a warm object cache.
        cold = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            reopened = ReviewStore(ProjectGraph(cold, scope, project))
            assert reopened.latest(document['id'], 'document').id == expected
            replay = reopened.save(changed, body, actor=str(scope.principal), owner=True)
            assert replay['already_saved'] and replay['review']['id'] == first_id
        finally:
            cold.close()
    return dict(native=True, concurrent_idempotency=True, compare_and_swap=True,
                cross_project_rejected=True, reader_write_rejected=True, writer_owner_check=True, cold_reopen=True,
                stale_source_rejected=True, queue_unchanged=True, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
