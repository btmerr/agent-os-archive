"""Native Jobs facade and authenticated HTTP projections with scripted local planning."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.oracle.jobs import Jobs, PERMANENTLY_INVALID_ERRORS
from agentos.server import make_handler, AGENT_API_PREFIX
from agentos.service import MissionService
from agentos.storage import recovery
from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.replay import RequestReplay
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import ScriptedOracleTransport
from tests.support import git, wait_until
from tests.test_planning_interview import proposal
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, restored_native_fixture, proof_cli


def seed(root):
    repository = root / 'repository'
    repository.mkdir()
    (repository / 'app.py').write_text("def admin_help():\n    return 'Admin help'\n")
    (repository / 'tests').mkdir()
    (repository / 'tests/__init__.py').write_text('')
    (repository / 'tests/test_admin.py').write_text("import unittest\nfrom app import admin_help\nclass Test(unittest.TestCase):\n    def test_help(self):\n        self.assertEqual(admin_help(), 'Admin help')\n")
    for args in (('init', '-q', '-b', 'main'), ('add', '-A'),
                 ('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')):
        git(repository, *args)
    return repository


def finish(store, identity, code):
    graph = store.graph
    job = store.store.get(graph.scope, graph.project, identity)
    claim = store.store.claim(graph.scope, graph.project, identity, expected_version=job['version'])
    store.store.finish(graph.scope, graph.project, identity, claim['token'], error_code=code)


def managed_refresh(service, jobs, repository):
    from agentos.storage.job_service import prepare_managed
    from agentos.storage.planning_attempt import PlanningAttempt
    graph = service.graph
    idea = graph.put_node('Idea', dict(status='queued', text='fixture', repository_root=str(repository)), {'creator': 'fixture'})
    request = dict(idea_id=idea.id, engine='stub', managed_planning_source=True)
    identity = jobs.submit(kind='plan_queued_idea', request=request, launch=False)
    first = jobs.store.get(graph.scope, graph.project, identity)
    claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=first['version'])
    detail = dict(code='oracle.spec_readiness_blocked', detail=json.dumps([dict(id='base_freshness', severity='blocking')]))
    jobs.store.finish(graph.scope, graph.project, identity, claim['token'], error_code='fixture.safe_failure', error_detail=detail)
    jobs.retry(identity, launch=False)
    retry = jobs.store.get(graph.scope, graph.project, identity)
    claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=retry['version'])
    attempt = PlanningAttempt(graph.database, jobs.blobs, graph.scope, graph.project, identity, claim['token'])
    bound = SimpleNamespace(graph=attempt.graph(), state_root=service.state_root)
    with patch('agentos.oracle.jobs.refresh_canonical_checkout', return_value=SimpleNamespace(from_commit='a'*40, to_commit='b'*40)) as refresh:
        prepare_managed(bound, request, identity)
        refresh.assert_called_once_with(str(repository))
    assert request['refresh_planning_snapshot'] is True
    view = jobs.get(identity)
    assert view['canonical_refresh'] == dict(from_commit='a'*40, to_commit='b'*40)
    assert 'refresh_planning_snapshot' not in view['request']
    jobs.store.finish(graph.scope, graph.project, identity, claim['token'], result={'fixture': True})


def checks(service, jobs, repository):
    assert isinstance(jobs, ServiceJobs)
    second = Jobs().bind(service)
    second.close()
    request = dict(idea_text='Add offline admin help', repo_root=str(repository), engine='stub')
    identity = jobs.submit(kind='new_idea', request=request, meta={'engine': 'stub', 'secret': 'not a display field'}, launch=False)
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda _: jobs.launch(identity), range(4)))
    assert wait_until(lambda: jobs.get(identity)['status'] in ('done', 'error'), timeout=30)
    completed = jobs.get(identity)
    assert completed['status'] == 'done', completed
    assert completed['result']['state'] == 'SPEC_READY'
    assert completed['request']['actor'] == str(service.graph.scope.principal)
    assert 'secret' not in completed['meta'] and len(service.transports['stub'].calls) == 1
    assert jobs.snapshot()[0]['job_id'] == identity
    failed = jobs.submit(kind='new_idea', request=request, launch=False)
    finish(jobs, failed, 'worker_outcome_unknown')
    rejected(StorageError, lambda: jobs.retry(failed, launch=False))
    permanent = jobs.submit(kind='new_idea', request=request, launch=False)
    finish(jobs, permanent, sorted(PERMANENTLY_INVALID_ERRORS)[0])
    assert jobs.dismiss(permanent)[0] == 'dismissed'
    assert permanent not in {row['job_id'] for row in jobs.snapshot()}
    assert jobs.get(permanent)['dismissed_at'] is not None
    history = jobs.submit(kind='new_idea', request=request, launch=False)
    for _ in range(51):
        finish(jobs, history, 'fixture.safe_failure')
        jobs.retry(history, launch=False)
    page = jobs.get(history)
    assert page['attempt'] == 52 and page['status'] == 'queued' and page['error'] is None
    assert len(page['attempts']) == 50 and page['next_attempt'] == 50
    following = jobs.get(history, after_attempt=page['next_attempt'])
    assert [row['attempt'] for row in following['attempts']] == [51, 52] and following['next_attempt'] is None
    ordinary = jobs.submit(kind='new_idea', request=request, launch=False)
    finish(jobs, ordinary, 'fixture.safe_failure')
    assert jobs.retry(ordinary, launch=False)['attempt'] == 2
    # A retired Idea must be checked under the same writer lock as retry.
    idea = service.graph.put_node('Idea', dict(status='retired', text='fixture', repository_root=str(repository)), {'creator': 'fixture'})
    rejected(ServiceError, lambda: jobs.submit(kind='plan_queued_idea', request=dict(idea_id=idea.id, engine='stub'), launch=False))
    retired = 'retained-retired-fixture'
    jobs.store.accept(service.graph.scope, service.graph.project, job_id=retired,
        kind='plan_queued_idea', request=dict(idea_id=idea.id, engine='stub'))
    finish(jobs, retired, 'fixture.safe_failure')
    rejected(ServiceError, lambda: jobs.retry(retired, launch=False))
    from tools.postgres_planning_reconciliation_checks import checks as reconciliation_checks
    reconciliation_checks(service, jobs, repository)
    return identity


def http_checks(service, jobs, resolver, replay, token, other, admin, repository, other_principal):
    rejected(StorageError, lambda: make_handler(service, jobs, ts_identity=None))
    from tools.postgres_browser_checks import LOGIN, checks as browser_checks
    service.graph.runtime_config = {'browser_login': LOGIN}
    handler = make_handler(service, jobs, ts_identity=LOGIN, principal_store=resolver, request_replay=replay)
    with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def get(token_value, route='/jobs'):
            client = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                headers = {'Authorization': 'Bearer ' + token_value} if token_value else {}
                client.request('GET', AGENT_API_PREFIX + route, headers=headers)
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()
        try:
            # New authenticated contexts share the resident handler's exact
            # startup build identity; they must not rescan the checkout.
            with patch('agentos.server._served_build', side_effect=AssertionError('request rescanned Git')):
                status, body = get(token)
            assert status == 200 and isinstance(json.loads(body), list), (status, body)
            uncertain = [row for row in json.loads(body) if row['reconciliation_required']]
            assert uncertain and all(not row['retry_available'] for row in uncertain)
            from tools.postgres_planning_reconciliation_checks import http_checks as reconciliation_http
            reconciliation_http(jobs, server.server_port, token, other, admin, other_principal)
            submitted = []
            for _ in range(2):
                client = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
                try:
                    client.request('POST', AGENT_API_PREFIX + '/ideas',
                        body=json.dumps(dict(text='Second offline feature', repo_root=str(repository), engine='stub', actor='forged actor')),
                        headers={'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'native-http-planning', 'Content-Type': 'application/json'})
                    response = client.getresponse()
                    payload = json.loads(response.read())
                    assert response.status == 200, payload
                    submitted.append(payload['job_id'])
                finally:
                    client.close()
            assert submitted[0] == submitted[1]
            assert wait_until(lambda: jobs.get(submitted[0])['status'] in ('done', 'error'), timeout=30)
            assert jobs.get(submitted[0])['status'] == 'done', jobs.get(submitted[0])
            assert len(service.transports['stub'].calls) == 2
            from tools.postgres_queued_planning_proof import checks as queued_checks
            queued_checks(service, jobs, repository, server.server_port, token)
            assert len(service.transports['stub'].calls) == 4
            from tools.postgres_job_history_proof import checks as history_checks
            history_checks(service, jobs, server.server_port, token)
            from tools.postgres_scoreboard_checks import checks as scoreboard_checks
            scoreboard_checks(get, token, service)
            from agentos.work_product import WorkProduct
            works = WorkProduct(service).list(limit=2)
            assert len(works['work']) == 2 and works['pagination']['next_cursor'], works
            following = WorkProduct(service).list(limit=2, cursor=works['pagination']['next_cursor'])
            assert not ({row['work_id'] for row in works['work']} & {row['work_id'] for row in following['work']}), following
            from tools.postgres_runtime_checks import work_checks
            work_checks(service, repository, jobs, server.server_port, token)
            from tools.postgres_brain_checks import checks as brain_checks
            brain_checks(service, repository, jobs, admin)
            browser_checks(service, server.server_port, token, admin, resolver, replay)
            other_response, anonymous_response = get(other, '/roles'), get('')
            assert other_response[0] == 200 and anonymous_response[0] == 403, (other_response, anonymous_response)
            client = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                client.request('POST', '/api/v1/github/webhook', body=b'{}')
                response = client.getresponse()
                assert response.status == 503
                response.read()
            finally:
                client.close()
            IdentityAdmin(admin).remove_membership(service.graph.scope.workspace, service.graph.project, service.graph.scope.principal)
            assert get(token)[0] == 403 and get(token, '/scoreboard')[0] == 403
            IdentityAdmin(admin).membership(service.graph.scope.workspace, service.graph.project, service.graph.scope.principal, 'owner')
        finally:
            server.shutdown()
            server.server_close()
            handler.close_contexts()
            thread.join(timeout=5)
            assert not thread.is_alive()


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-service-jobs-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        repository = seed(root)
        blobs = BlobStore(root / 'bodies')
        catalog = IdentityAdmin(admin)
        workspace = catalog.workspace('native service jobs')
        person = catalog.person(workspace, 'fixture')
        owner = catalog.principal(workspace, person, provider='legacy-agent-api', subject='owner')
        other = catalog.principal(workspace, person, provider='legacy-agent-api', subject='other')
        project = catalog.project(workspace, 'first')
        for principal in (owner, other):
            catalog.membership(workspace, project, principal, 'owner' if principal == owner else 'writer')
        host = catalog.host(workspace, 'fixture')
        catalog.bind_checkout(workspace, host, str(repository), project)
        scope = Scope(workspace, owner)
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        from tools.postgres_runtime_checks import checks as runtime_checks
        runtime_checks(root, make_conninfo(dsn, user='aos_runtime'), scope, project, host, blobs, admin)
        parsed = proposal()
        parsed['mission']['writable_paths'] = ['app.py']
        parsed['mission']['verification_commands'] = [['python3', '-m', 'unittest', 'tests.test_admin', '-v']]
        graph = ProjectGraph(database, scope, project)
        native = PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs)
        service = MissionService(graph, state_root=root / 'state', engines={'stub': object()},
            oracle_transports={'stub': ScriptedOracleTransport([parsed] * 5)}, persistence=native)
        jobs = Jobs(service)
        try:
            identity = checks(service, jobs, repository)
            managed_refresh(service, jobs, repository)
            issuer = CredentialAdmin(admin, workspace)
            _, token = issuer.create('owner')
            _, other_token = issuer.create('other')
            resolver = PostgresPrincipalStore(database, workspace)
            replay = RequestReplay(database, lambda subject: database.resolve_verified_identity(workspace, provider='legacy-agent-api', subject=subject))
            http_checks(service, jobs, resolver, replay, token, other_token, admin, repository, other)
            jobs.close()
            assert recovery.verify(admin, workspace, blobs)['healthy']
            references = [dict(sha256=path.name, bytes=path.stat().st_size) for path in blobs.root.iterdir() if path.is_file()]
            with restored_native_fixture(binaries, admin, workspace, root, blobs, references) as (restored, restored_blobs):
                restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                try:
                    from agentos.storage.job_views import JobViews
                    view = JobViews(ProjectGraph(restored_db, scope, project), restored_blobs).read(identity)
                    assert view['status'] == 'done' and view['result']['state'] == 'SPEC_READY'
                    recovery.fence_project(restored_db, scope, project, reason='disposable queued-job restore')
                    from agentos.storage.jobs import JobStore
                    restored_jobs = JobStore(restored_db, restored_blobs)
                    with restored_db.transaction(scope) as conn:
                        assert conn.execute("SELECT count(*) AS n FROM job_current WHERE status='queued'").fetchone()['n'] == 0
                    with restored.transaction():
                        pending = restored.execute("SELECT j.id FROM agentos.job_current j JOIN agentos.job_attempts a ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt WHERE j.status='error' AND j.current_attempt=2 AND a.error_code='worker_outcome_unknown'").fetchone()[0]
                    held = restored_jobs.get(scope, project, pending)
                    rejected(StorageError, lambda: restored_jobs.retry(scope, project, pending, expected_version=held['version'], reason='unreconciled restored queue'))
                    assert recovery.verify(restored, workspace, restored_blobs)['healthy']
                finally:
                    restored_db.close()
        finally:
            jobs.close()
            if native.artifact_recorder is not None:
                native.artifact_recorder.close()
            native.notifier.close()
            database.close()
        from tools.postgres_transition_proof import prove as transition_checks
        transition = transition_checks(binaries)
        return dict(schema='agentos.service-jobs-proof.v1', transition_audit=transition, native_jobs_facade=True, scripted_planning_once=True,
            bounded_views=True, retired_retry_and_unknown_outcome_refused=True, dismissal_preserves_history=True,
            authenticated_http_jobs=True, wrong_principal_and_removed_membership_denied=True, cold_restore=True,
            native_cli_and_readiness=True, atomic_nested_graph_writes=True, work_edit_and_handle=True,
            brain_goal_history_and_trust=True, explicit_browser_owner_link=True,
            providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
