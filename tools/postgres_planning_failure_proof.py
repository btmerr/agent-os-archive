"""Native preflight evidence, Brain feedback and bounded retries without providers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.brain import OperatorBrain
from agentos.errors import ServiceError
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.planning_failures import CODE, PlanningFailure, PreflightRejected, confirmed, _row, settled
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_launch import close_bound_service
from tests.support import wait_until
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def checks(service, jobs, admin, root, reader):
    import psycopg
    graph = service.graph
    brain = OperatorBrain(service, root, transport='stub', jobs=jobs)
    idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Fixture',
        'repository_root': str(root)}, {'creator': 'fixture'})
    request = {'idea_id': idea.id, 'engine': 'missing'}
    meta = {'source_kind': 'operator_brain', 'actor': brain.actor}
    def submit():
        return jobs.submit(kind='plan_queued_idea', request=request, meta=meta, launch=False)
    job_id = submit()
    with patch('agentos.storage.job_service.prepare_managed', side_effect=AssertionError('preflight must precede Git')):
        rejected(PreflightRejected, lambda: jobs.worker.run(job_id, expected_version=0))
    job = jobs.get(job_id)
    assert job['status'] == 'error' and job['error']['code'] == CODE and not job['reconciliation_required'], job
    assert graph.head_of(idea.id).id == idea.id
    try:
        submit()
    except PlanningFailure as failure:
        error = failure
    else:
        raise AssertionError('Brain must observe the settled failure before retry')
    proposal = {'action': 'plan_queued', 'target': request}
    assert brain._confirmed_no_effect_failure(proposal, error)[1]['planning_failure']['attempt'] == 1
    assert confirmed(graph, 'wrong-idea', error) is None
    assert confirmed(graph, idea.id, PlanningFailure(CODE, {**error.detail, 'attempt': 2})) is None
    private = IdentityAdmin(admin).project(graph.scope.workspace, 'private retry fixture')
    IdentityAdmin(admin).membership(graph.scope.workspace, private, graph.scope.principal, 'owner')
    assert confirmed(ProjectGraph(graph.database, graph.scope, private, blobs=graph.blobs), idea.id, error) is None
    rejected(psycopg.errors.InsufficientPrivilege, lambda: confirmed(
        ProjectGraph(graph.database, Scope(graph.scope.workspace, reader), graph.project, blobs=graph.blobs), idea.id, error))
    result = brain._record_action_failure(proposal=proposal, error=error, source=idea.id,
        goal_id=None, authorization_id=None, trust_provenance={}, binding={})
    recorded = graph.require(result['event_id'])
    assert recorded.payload['effect_status'] == 'confirmed_no_effect'
    assert recorded.payload['planning_failure']['job_id'] == job_id
    rejected(StorageError, lambda: jobs.submit(kind='plan_queued_idea', request={**request, 'engine': 'changed'}, meta=meta, launch=False))
    def retry(_):
        try:
            return submit()
        except Exception as exc:
            return exc
    with ThreadPoolExecutor(max_workers=4) as pool:
        attempts = list(pool.map(retry, range(4)))
    assert attempts.count(job_id) == 1, attempts
    job = jobs.get(job_id)
    assert job['attempt'] == 2 and job['status'] == 'queued'
    assert job['attempts'][-1]['auto_retry'] is True
    assert confirmed(graph, idea.id, error) is None
    rejected(PreflightRejected, lambda: jobs.worker.run(job_id, expected_version=job['version']))
    rejected(StorageError, submit)
    assert jobs.get(job_id)['attempt'] == 2
    # A failure outside the trusted preflight keeps its outcome unknown.
    other = graph.put_node('Idea', {'status': 'queued', 'text': 'Unknown fixture'}, {'creator': 'fixture'})
    unknown = jobs.submit(kind='plan_queued_idea', request={'idea_id': other.id, 'engine': 'missing'}, meta=meta, launch=False)
    with patch.dict(jobs.worker.handlers, {'plan_queued_idea': lambda *args: (_ for _ in ()).throw(RuntimeError('provider response lost'))}):
        rejected(RuntimeError, lambda: jobs.worker.run(unknown, expected_version=0))
    assert jobs.get(unknown)['reconciliation_required'] is True
    rejected(StorageError, lambda: jobs.submit(kind='plan_queued_idea', request={'idea_id': other.id, 'engine': 'missing'}, meta=meta, launch=False))
    # A definite planner refusal (the Oracle answered, the planner refused the
    # result) is not an unknown outcome: it keeps the planner's own code, the
    # Idea family stays plannable, and the fresh plan is the corrective replan.
    refused_idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Refused fixture'}, {'creator': 'fixture'})
    refused_request = {'idea_id': refused_idea.id, 'engine': 'missing'}
    refused = jobs.submit(kind='plan_queued_idea', request=refused_request, meta=meta, launch=False)
    with patch.dict(jobs.worker.handlers, {'plan_queued_idea': lambda *args: (_ for _ in ()).throw(
            ServiceError('oracle.spec_readiness_blocked', [{'id': 'empirical_envelope', 'status': 'undersized'}]))}):
        rejected(ServiceError, lambda: jobs.worker.run(refused, expected_version=0))
    refused_view = jobs.get(refused)
    assert refused_view['status'] == 'error' and refused_view['error']['code'] == 'oracle.spec_readiness_blocked', refused_view
    assert refused_view['reconciliation_required'] is False
    replan = jobs.submit(kind='plan_queued_idea', request=refused_request, meta=meta, launch=False)
    assert replan != refused and jobs.get(replan)['status'] == 'queued', (replan, refused)
    assert jobs.get(refused)['attempt'] == 1
    quota_checks(service, jobs, meta)
    # Expiry cannot be turned into proof by replaying a formerly trusted exception.
    expired_idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Expired fixture'}, {'creator': 'fixture'})
    expired = jobs.submit(kind='plan_queued_idea', request={'idea_id': expired_idea.id, 'engine': 'missing'}, meta=meta, launch=False)
    jobs.store.claim(graph.scope, graph.project, expired, expected_version=0, lease_seconds=1)
    assert wait_until(lambda: jobs.store.expire(graph.scope, graph.project), timeout=5)
    assert jobs.get(expired)['reconciliation_required'] is True
    rejected(StorageError, lambda: jobs.submit(kind='plan_queued_idea', request={'idea_id': expired_idea.id, 'engine': 'missing'}, meta=meta, launch=False))
    with graph.database.transaction(graph.scope) as conn:
        assert settled(graph, _row(conn, graph, expired)) is None
    return job_id


def quota_checks(service, jobs, meta):
    """A provider quota refusal records native capacity and settles typed."""
    from agentos.engine_health import cached_quota_table
    from agentos.oracle.transport import OracleError
    graph = service.graph
    reset = OracleError('oracle.turn_failed', {'exit': 1, 'stderr': 'connection reset by peer'})
    assert service._planning_quota_fallback('stub', reset, ('stub',), may_substitute=True) is None
    limit = OracleError('oracle.turn_failed', {'exit': 1, 'stderr': '',
        'stream': "You've hit your usage limit. Try again in 2 hours."})
    try:
        service._planning_quota_fallback('stub', limit, ('stub',), may_substitute=True)
    except OracleError as exc:
        typed = exc
    else:
        raise AssertionError('a quota refusal without a substitute must fail typed')
    assert typed.code == 'oracle.quota_exhausted' and typed.detail['reset_at'], typed.detail
    assert cached_quota_table(graph)['stub']['state'] == 'exhausted'
    assert service.engine_capabilities()['stub']['reason_code'] == 'quota_exhausted'
    quota_idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Quota fixture'}, {'creator': 'fixture'})
    quota_request = {'idea_id': quota_idea.id, 'engine': 'missing'}
    quota = jobs.submit(kind='plan_queued_idea', request=quota_request, meta=meta, launch=False)
    with patch.dict(jobs.worker.handlers, {'plan_queued_idea': lambda *args: (_ for _ in ()).throw(typed)}):
        rejected(OracleError, lambda: jobs.worker.run(quota, expected_version=0))
    quota_view = jobs.get(quota)
    assert quota_view['status'] == 'error' and quota_view['error']['code'] == 'oracle.quota_exhausted', quota_view
    assert quota_view['reconciliation_required'] is False, quota_view
    assert jobs.submit(kind='plan_queued_idea', request=quota_request, meta=meta, launch=False) != quota


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    from agentos.storage import recovery
    with TemporaryDirectory(prefix='aos-preflight-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, 'planning preflight')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(root / 'blobs')
        graph = ProjectGraph(database, scope, project, blobs=blobs)
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture')
        IdentityAdmin(admin).bind_checkout(scope.workspace, host, str(root), project)
        native = PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs)
        service = MissionService(graph, state_root=root / 'state', engines={}, oracle_transports={'stub': object()}, persistence=native)
        jobs = Jobs(service)
        try:
            job_id = checks(service, jobs, admin, root, reader)
            assert recovery.verify(admin, scope.workspace, blobs)['healthy']
            references = [dict(sha256=path.name, bytes=path.stat().st_size) for path in blobs.root.iterdir() if path.is_file()]
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references) as (restored, restored_blobs):
                restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                try:
                    other = ProjectGraph(restored_db, scope, project, blobs=restored_blobs)
                    with restored_db.transaction(scope) as conn:
                        assert settled(other, _row(conn, other, job_id))['attempt'] == 2
                finally:
                    restored_db.close()
            return {'healthy': True, 'confirmed_preflight_only': True, 'automatic_retry_budget': 1,
                    'quota_refusal_typed': True,
                    'uncertain_and_expired_refused': True, 'cold_restore_verified': True}
        finally:
            jobs.close()
            close_bound_service(service)
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
