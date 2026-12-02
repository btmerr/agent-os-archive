"""Structured planning amendments on disposable native storage and real jobs."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.oracle.jobs import Jobs
from agentos.oracle.planner import Planner
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.support import wait_until
from tests.test_submit_spec import _git, _spec
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def exercise(database, scope, reader, project, host, root):
    import psycopg

    blobs = BlobStore(root / 'blobs')
    services = []
    for identity in (scope, Scope(scope.workspace, reader)):
        graph = ProjectGraph(database, identity, project, blobs=blobs)
        service = MissionService(graph, state_root=root / 'state', oracle_transports={}, engines={},
            persistence=PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs))
        services.append(service)
    service, reading = services
    jobs = Jobs().bind(service)
    try:
        repo = root / 'repository'
        repo.mkdir()
        _git(repo, 'init', '-b', 'main')
        (repo / 'README.md').write_text('Fixture only\n')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-m', 'Fixture')
        initial = service.submit_spec(spec=_spec(model='claude-opus-5-5',
            writable_paths=['docs/design/widget.md'], included_scope=['Document the widget design'],
            success_criteria=['The widget design is documented']), repo_root=str(repo),
                                      execution_engine='claude', review_engine='auto')
        request = dict(conversation_id=initial['conversation_id'], message='Retain scope and use Codex review.',
            expected_conversation_id=initial['conversation_id'],
            amendments={'phase_controls': {'review_engine': 'codex'}})
        before = service.graph.mutation_token()
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.reply(**request))
        assert service.graph.mutation_token() == before
        with patch.object(MissionService, '_absorb_planner_view', side_effect=RuntimeError('Fixture adoption failure')):
            rejected(RuntimeError, lambda: service.reply(**request))
        assert service.graph.mutation_token() == before
        assert service.graph.head_of(initial['conversation_id']).id == initial['conversation_id']
        first = jobs.submit(kind='reply', request=request, launch=False)
        second = jobs.submit(kind='reply', request=request, launch=False)
        with patch.object(Planner, '_turn', side_effect=AssertionError('No provider call authorized')):
            with ThreadPoolExecutor(max_workers=2) as workers:
                list(workers.map(jobs.launch, (first, second)))
            assert wait_until(lambda: all(jobs.get(identity)['status'] in ('done', 'error')
                                        for identity in (first, second)), timeout=30)
        views = [jobs.get(identity) for identity in (first, second)]
        done = [view for view in views if view['status'] == 'done']
        refused = [view for view in views if view['status'] == 'error']
        assert len(done) == len(refused) == 1, views
        assert refused[0]['error']['code'] == 'planning.amendment_stale', refused
        assert refused[0]['reconciliation_required'] is False
        rejected(ServiceError, lambda: jobs.retry(refused[0]['job_id'], launch=False))
        revised = done[0]['result']
        mission = service.graph.require(revised['mission_id'])
        assert mission.payload['engine_mix']['review'] == 'codex'
        assert mission.payload['engine_mix']['review_mode'] == 'explicit'
        assert mission.payload['model'] == 'claude-opus-5-5'
        assert mission.payload['execution_effort'] == initial['mission']['execution_effort']
        assert mission.payload['execution_effort'] == 'high'
        assert mission.payload['writable_paths'] == initial['mission']['writable_paths']
        with database.transaction(scope) as conn:
            publishers = conn.execute('SELECT principal_id FROM journal WHERE workspace_id=%s '
                'AND project_id=%s AND stream=%s AND kind=%s',
                (scope.workspace, project, 'node:' + mission.id, 'graph.node_created')).fetchall()
        assert [row['principal_id'] for row in publishers] == [scope.principal]
        assert service._mission_row(mission.id)['state'] == 'SPEC_READY'
        assert service._mission_row(initial['mission_id'])['state'] == 'CANCELLED'
        assert service._conversation_root(revised['conversation_id']) == initial['conversation_id']
        # The publication remains discoverable through the accepted job journal.
        recovered = Planner(service.graph, {}, {'codex', 'claude'}).completed_job(done[0]['job_id'])
        assert recovered['mission_id'] == mission.id
        counts = len(service.graph.mission_rows(limit=100))
        jobs.launch(done[0]['job_id'])
        assert len(service.graph.mission_rows(limit=100)) == counts
        try:
            service.approve(mission_id=mission.id, digest=initial['mission_digest'],
                            base_commit=initial['mission']['repository']['base_commit'])
        except Exception as error:
            assert getattr(error, 'code', None) == 'approval.digest_mismatch', str(error)
        else:
            raise AssertionError('Old digest approved the amended Mission')
        assert service._mission_row(mission.id)['state'] == 'SPEC_READY'
        return {'reader_refused': True, 'adoption_failure_atomic': True,
                'concurrent_stale_refused': True, 'no_provider_calls': True,
                'canonical_reviewer_changed': True, 'scope_model_effort_retained': True,
                'native_principal_and_job_bound': True, 'lineage_preserved': True,
                'old_approval_refused': True, 'duplicate_launch_no_replay': True}
    finally:
        jobs.close()
        for service in services:
            service.notifier.close()


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-planning-amendments-') as directory, native_fixture(binaries) as (dsn, admin):
        scope, reader, project, _private = scoped_identity(admin, 'planning amendments')
        host = IdentityAdmin(admin).host(scope.workspace, 'disposable host')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            # Only external provider availability is replaced. Native identity,
            # job fences, journal publication, approval and mutation paths run.
            with patch.object(MissionService, 'check_engine_mix', return_value={}), \
                 patch.object(MissionService, '_planning_execution_engines', return_value={'claude', 'codex'}):
                return exercise(database, scope, reader, project, host, Path(directory))
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
