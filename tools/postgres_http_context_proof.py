"""Real HTTP with private fixture principals, projects, revocation and no providers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unittest.mock import Mock
from urllib.parse import quote
import json
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.server import make_handler, AGENT_API_PREFIX
from agentos.service import MissionService
from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.replay import RequestReplay
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tools.postgres_rehearsal import native_fixture, proof_cli, ready_within_latency


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-http-context-') as directory, native_fixture(binaries) as (dsn, admin):
        root, catalog = Path(directory).resolve(), IdentityAdmin(admin)
        from tools.postgres_service_jobs_proof import seed
        repository = seed(root)
        (root / 'second').mkdir()
        second_repository = seed(root / 'second')
        workspace = catalog.workspace('HTTP scope fixture')
        person = catalog.person(workspace, 'fixture owner')
        principals = {name: catalog.principal(workspace, person, provider='legacy-agent-api', subject=name)
            for name in ('brian', 'brian-ipad', 'legacy-agent', 'reader')}
        projects = [catalog.project(workspace, name) for name in ('default', 'second', 'private')]
        host = catalog.host(workspace, 'fixture host')
        for repository_path, project in zip((repository, second_repository), projects):
            catalog.bind_checkout(workspace, host, str(repository_path), project)
        for name, identity in principals.items():
            catalog.membership(workspace, projects[0], identity,
                'owner' if name in ('brian', 'brian-ipad') else 'reader' if name == 'reader' else 'writer')
        for name in ('brian', 'brian-ipad'):
            catalog.membership(workspace, projects[1], principals[name], 'owner' if name == 'brian' else 'writer')
        for name in ('brian', 'brian-ipad', 'legacy-agent'):
            catalog.membership(workspace, projects[2], principals[name], 'writer' if name == 'legacy-agent' else 'owner')
        catalog.membership(workspace, projects[1], principals['legacy-agent'], 'writer')
        issuer = CredentialAdmin(admin, workspace)
        tokens = {name: 'private-fixture-token-' + name for name in principals}
        for name, token in tokens.items():
            issuer.enroll(name, token)
            if name in ('brian', 'brian-ipad'):
                issuer.set_owner(name, True)
        database = Database(make_conninfo(dsn, user='aos_runtime'), max_connections=3)
        scope = Scope(workspace, principals['brian'])
        graph = ProjectGraph(database, scope, projects[0])
        graph.runtime_config = {'browser_login': 'fixture-owner@example.invalid'}
        blobs = BlobStore(root / 'blobs')
        state = root / 'state'
        state.mkdir()
        (state / 'repositories.json').write_text(json.dumps({'version': 1, 'repositories': {
            'fixture/default': {'slug': 'fixture/default', 'source': 'github', 'status': 'linked',
                'root': str(repository)},
            'fixture/second': {'slug': 'fixture/second', 'source': 'github', 'status': 'linked',
                'root': str(second_repository)}}}))
        service = MissionService(graph, state_root=state, oracle_transports={'codex': Mock()}, engines={'codex': Mock()},
            persistence=PostgresServicePersistence(graph, host=host, blobs=blobs, notification_channels=[]))
        jobs = ServiceJobs(service)
        from agentos.storage.jobs import JobStore
        job_store = JobStore(database, blobs)
        for index, project in enumerate((projects[0], projects[0], projects[0], projects[1])):
            job_store.accept(scope, project, job_id='context-job-' + str(index), kind='new_idea', request={'fixture': True})
        resolver = PostgresPrincipalStore(database, workspace)
        replay = RequestReplay(database, lambda subject: database.resolve_verified_identity(workspace,
            provider='legacy-agent-api', subject=subject))
        brain = inert_brain(service, jobs, repository)
        with patch('agentos.server._served_build', return_value={}):
            handler = make_handler(service, jobs, ts_identity='fixture-owner@example.invalid',
                principal_store=resolver, request_replay=replay, brain_runtime=brain)
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(name, route='/jobs', *, project=None, body=None, key=None, connection=None, browser=False):
            client = connection or HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            headers = {'Authorization': 'Bearer ' + tokens[name]}
            if browser:
                headers.update({'Cookie': 'agentos_csrf=fixture', 'X-Agentos-Csrf': 'fixture'})
            if key:
                headers['Idempotency-Key'] = key
            if project:
                route += ('&' if '?' in route else '?') + 'project_id=' + str(project)
            try:
                client.request('POST' if body is not None else 'GET', ('/api/v1' if browser else AGENT_API_PREFIX) + route,
                    body=json.dumps(body) if body is not None else None, headers=headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                if connection is None:
                    client.close()
        try:
            readiness_checks(server, handler)
            mission_detail_checks(graph, repository, request)
            for name in ('brian', 'reader'):
                for browser in (False, True):
                    status, report = request(name, '/portfolio?workspace_id=' + str(workspace), browser=browser)
                    assert status == 200 and report['available'], (status, report)
                    expected = 3 if name == 'brian' else 1
                    assert report['value']['coverage']['projects'] == expected
                    assert report['value']['source']['backend'] == 'postgresql'
                    assert report['value']['source']['lag'] == 0
            assert request('reader', '/portfolio', project=projects[1])[0] == 403
            body = {'text': 'scoped fixture idea', 'repo_root': str(repository), 'actor': 'forged-owner'}
            for name in ('brian', 'brian-ipad', 'legacy-agent'):
                status, result = request(name, '/backlog', body=body, key='same-key-each-principal')
                assert status == 200, (name, status, result)
                stored = graph.require(result['id'])
                assert stored.provenance['creator'] == name, stored.provenance
                assert admin.execute('SELECT principal_id FROM agentos.journal WHERE workspace_id=%s AND stream=%s',
                    (workspace, 'node:' + stored.id)).fetchone()[0] == principals[name]
            assert request('brian', '/jobs/missing/retry', body={}, key='cross-project-key')[0] == 404
            status, result = request('brian', '/jobs/missing/retry', project=projects[1], body={}, key='cross-project-key')
            assert status == 409 and result['error'] == 'idempotency_key_conflict', (status, result)
            second_body = {**body, 'repo_root': str(second_repository)}
            status, second = request('brian', '/backlog', body=second_body, key='second-project-key')
            assert status == 200, (status, second)
            assert ProjectGraph(database, scope, projects[1]).get(second['id']) and graph.get(second['id']) is None
            opened=request('brian','/work/idea-'+second['id'],browser=True)
            deadline=time.monotonic()+5
            while opened[0]==503 and time.monotonic()<deadline:
                time.sleep(0.05)
                opened=request('brian','/work/idea-'+second['id'],browser=True)
            assert opened[0]==200,opened
            assert request('reader','/work/idea-'+second['id'],browser=True)[0] in (403,404)
            assert len(request('brian', '/backlog?repo_root=' + quote(str(second_repository)))[1]) == 1
            assert request('reader', '/backlog', body=second_body)[0] == 403
            assert request('brian', '/backlog', project=projects[0], body=second_body)[0] == 400
            assert request('reader', '/backlog', body=body)[0] == 403
            reader_result = request('reader')
            assert reader_result[0] == 200, reader_result
            assert request('reader', project=projects[1])[0] == 403
            assert request('brian-ipad', project=uuid4())[0] == 403
            assert request('brian', project=uuid4())[0] == 403
            assert request('brian', '/backlog?workspace_id=' + str(uuid4()))[0] in (401, 403)
            assert request('brian', '/backlog?project_id=bad')[0] == 400
            assert request('brian', '/backlog?project_id=' + str(projects[0]), project=projects[1])[0] == 400
            owner_checks(request, database, scope, projects, principals)
            brain_checks(request, brain, issuer, admin, workspace, principals, projects)
            assert request('brian-ipad', '/jobs/context-job-3')[0] == 200
            assert request('reader', '/jobs/context-job-3')[0] == 404
            assert request('brian', '/jobs/context-job-3', project=projects[0])[0] == 400
            # Reuse one HTTP connection while switching identities/projects:
            # both handler closures and their returned collections must switch.
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=10)) as client:
                assert len(request('brian-ipad', connection=client)[1]) == 3
                assert len(request('brian', project=projects[1], connection=client)[1]) == 1
                assert request('reader', project=projects[1], connection=client)[0] == 403
                assert len(request('legacy-agent', connection=client)[1]) == 3
            with ThreadPoolExecutor(max_workers=6) as workers:
                results = list(workers.map(lambda i: request('brian', project=projects[i % 2]), range(12)))
            assert [len(value) for status, value in results] == [3, 1] * 6
            catalog.remove_membership(workspace, projects[0], principals['brian-ipad'])
            assert request('brian-ipad')[0] == 403
            catalog.membership(workspace, projects[0], principals['brian-ipad'], 'owner')
            assert request('brian-ipad')[0] == 200
            issuer.revoke('legacy-agent')
            assert request('legacy-agent', '/backlog', body=body, key='same-key-each-principal')[0] == 403
            catalog.revoke(workspace, principals['reader'])
            assert request('reader')[0] == 403
            from tools.postgres_dispatch_api_checks import checks as dispatch_checks
            dispatch_checks(service, request, repository)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            handler.close_contexts()
            from agentos.storage.brain_binding import close
            close(brain)
            jobs.close()
            service.notifier.close()
            # Context shutdown must not close the owner's shared DB pool.
            with database.transaction(scope) as conn:
                conn.execute('SELECT 1').fetchone()
            database.close()
        assert not any(root.glob('*.db')) and not any(root.glob('*.sqlite3'))
        return {'real_http_principal_project_composition': True, 'owner_ipad_writer_reader_roles': True,
            'concurrent_and_keepalive_scope_isolation': True, 'revocation_precedes_cached_reads_and_replay': True,
            'cross_project_replay_refused': True, 'foreign_project_workspace_denied': True,
            'bare_local_readiness_only': True, 'readiness_credentials_and_remote_peers_checked': True,
            'cold_mission_detail_does_not_wait_for_integrity_and_cached_claim_refreshes': True,
            'context_shutdown_preserves_shared_pool': True, 'providers_invoked': False, 'production_connected': False}


def mission_detail_checks(graph, repository, request):
    from agentos.storage import integrity
    from agentos.storage.integrity_background import check_held_cursor_read, check_observation_worker
    from agentos.storage.workflow import WorkflowStore
    from agentos.workflow import WorkflowCommand

    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id='historical-detail', goal='Historical detail', key='historical-detail',
        mission_payload={'goal': 'Historical detail', 'engine': 'codex', 'repository': {'root': str(repository)}})
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id='historical-detail', to_state='CANCELLED',
        trigger='cancel', expected_version=0), key='historical-detail-cancel')
    observer = graph.database.integrity_observations
    if observer.thread is not None:
        observer.thread.join(10)
        assert not observer.thread.is_alive()
    observer.reports.clear()
    observer.next_at.clear()
    observer._resume.clear()
    entered, release, held = threading.Event(), threading.Event(), threading.Event()
    outcome = {'value': None}
    original = integrity.verify
    def slow_audit(*args, **kwargs):
        held.set()
        entered.set()
        try:
            if not release.wait(20):
                raise AssertionError('audit was not released')
            result = original(*args, **kwargs)
            outcome['value'] = True
            return result
        except BaseException as exc:
            outcome['value'] = exc
            raise
        finally:
            held.clear()
    with patch.object(integrity, 'verify', side_effect=slow_audit):
        try:
            graph.schedule_integrity_observation()
            assert entered.wait(5)
            status, detail = request('brian', '/missions/historical-detail?view=full')
            assert status == 200 and detail['mission_id'] == 'historical-detail', (status, detail)
            assert detail['evidence_claim']['chain_healthy'] is None
            check_held_cursor_read(held.is_set(), outcome['value'])
        finally:
            release.set()
            observer.thread.join(10)
    check_observation_worker(outcome['value'], observer.thread.is_alive())
    status, detail = request('brian', '/missions/historical-detail?view=full')
    assert status == 200 and detail['evidence_claim']['chain_healthy'] is True, (status, detail)
    status, partial = request('reader', '/missions/historical-detail?view=full')
    assert status == 200 and partial['evidence_claim']['chain_healthy'] is None, (status, partial)


def readiness_checks(server, handler):
    from agentos.server import TS_LOGIN_HEADER
    def request(route='/api/v1/readiness', *, headers=None, method='GET'):
        with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=10)) as client:
            client.request(method, route, headers=headers or {})
            response = client.getresponse()
            return response.status, json.loads(response.read())

    # Exercise the real readiness projection and native storage health. Only
    # build/policy/canary observations are fixture inputs; no provider executes.
    with patch.dict(handler.route_deps.served_build, {'exact': True}), \
            patch('agentos.server.policy_identity', return_value={'status': 'ready'}), \
            patch('agentos.server._canary_dependency', return_value={
                'status': 'not_configured', 'healthy_execution_engines': 0, 'engines': []}):
        status, result = ready_within_latency(request)
        assert status == 200 and result['status'] == 'ready', (status, result)
        with patch('agentos.server.policy_identity', return_value={'status': 'unavailable'}):
            status, result = request()
            assert status == 503 and result['status'] == 'not_ready', (status, result)
        for route in ('/api/v1/jobs', '/api/agent/v1/jobs', '/api/v1/readiness?project_id=bad',
                      '/api/v1/readiness/', '/api/v1/brain/status'):
            assert request(route)[0] == 403, route
        assert request(method='POST')[0] == 403
        for headers in ({'Authorization': 'Bearer invalid'}, {'Authorization': ''},
                        {TS_LOGIN_HEADER: 'wrong@example.invalid'}, {TS_LOGIN_HEADER: ''}):
            assert request(headers=headers)[0] == 403, headers.keys()
        setup = handler.setup
        def remote_peer(incoming):
            setup(incoming)
            incoming.client_address = ('192.0.2.1', incoming.client_address[1])
        with patch.object(handler, 'setup', remote_peer):
            assert request()[0] == 403
        def ipv6_peer(incoming):
            setup(incoming)
            incoming.client_address = ('::1', incoming.client_address[1])
        with patch.object(handler, 'setup', ipv6_peer):
            assert request()[0] == 200


def inert_brain(service, jobs, repository):
    from agentos.brain import OperatorBrain
    from agentos.server import BrainRuntime
    runtime = object.__new__(BrainRuntime)
    runtime.service, runtime.jobs, runtime.repo_root = service, jobs, str(repository)
    runtime.served_build = {}  # This inert runtime makes no process-build claim.
    runtime._browser_install = None
    runtime._lock, runtime.error = threading.RLock(), None
    runtime.reconfigure = Mock()
    service.transports['fixture'] = Mock()
    for role in ('assistant', 'operator'):
        setattr(runtime, role, OperatorBrain(service, repository, jobs=jobs, transport='fixture', role=role,
                                            runtime_build=runtime.served_build))
        setattr(runtime, role + '_driver', Mock(last=Mock(return_value={'status': 'idle'})))
    return runtime


def brain_checks(request, brain, issuer, admin, workspace, principals, projects):
    brain.assistant_driver.reset_mock()
    brain.operator_driver.reset_mock()
    brain.reconfigure.reset_mock()
    for browser in (False, True):
        status, result = request('brian-ipad', '/brain/status', browser=browser)
        assert status == 200 and result['enabled'], (status, result)
        assert all(not role['error'] for role in result['roles'].values()), result
        status, result = request('brian-ipad', '/brain/message', browser=browser,
            body={'message': 'Explain this fixture', 'agent_role': 'assistant'}, key='brain-' + str(browser))
        assert status in (200, 202) and result['status'] == 'accepted', (status, result)
        turn = brain.service.graph.require(result['turn_id'])
        assert admin.execute('SELECT principal_id FROM agentos.journal WHERE workspace_id=%s AND stream=%s',
            (workspace, 'node:' + turn.id)).fetchone()[0] == principals['brian-ipad']
    status, thread = request('brian-ipad', '/brain/thread')
    assert status == 200 and len(thread['roles']['assistant']['entries']) == 2, (status, thread)
    assert brain.assistant_driver.wake_up.call_count == 2
    brain.operator_driver.wake_up.assert_not_called()
    brain.reconfigure.assert_not_called()
    # A caller with no Brain of its own changes a Brain setting: the resident follows.
    status, result = request('legacy-agent', '/policy/brain.effort', body={'value': 'medium'})
    assert status == 200 and result['value'] == 'medium', (status, result)
    # The reload follows the response on the server thread.
    deadline = time.monotonic() + 10
    while not brain.reconfigure.called and time.monotonic() < deadline:
        time.sleep(0.01)
    brain.reconfigure.assert_called_once_with()
    brain.reconfigure.reset_mock()
    assert brain.assistant.graph is brain.service.graph
    brain.operator._session_threads['fixture'] = 'original-session'
    status, result = request('brian-ipad', '/brain/message',
        body={'message': '/repo fixture/second', 'agent_role': 'operator'})
    assert status == 409 and result['service_code'] == 'brain.owner_required', (status, result)
    assert not brain.service.graph.events_matching(kind='operator_brain.repository_assignment')
    assert brain.operator._session_threads == {'fixture': 'original-session'}
    brain.reconfigure.assert_not_called()
    for name, project in (('legacy-agent', projects[0]), ('brian-ipad', projects[1]), ('brian-ipad', projects[2])):
        assert request(name, '/brain/status', project=project)[0] == 403
        status, result = request(name, '/brain/message', project=project,
            body={'message': 'must reject', 'agent_role': 'assistant'})
        assert status == 403 and result['error'] in ('brain.owner_required', 'brain.repository_project_mismatch'), (status, result)
    issuer.set_owner('brian-ipad', False)
    assert request('brian-ipad', '/brain/status')[0] == 403
    issuer.set_owner('brian-ipad', True)
    assert request('brian-ipad', '/brain/status')[1]['enabled'] is True
    assert brain.assistant_driver.wake_up.call_count == 2
    project_switch_checks(request, brain, issuer, projects)


def project_switch_checks(request, brain, issuer, projects):
    from agentos.brain_autopilot import assigned_repository
    from agentos.server import BrainRuntime
    from types import MethodType
    original_service, original_root = brain.service, brain.repo_root
    # Exercise real runtime rebuild and composition; only scheduling is inert.
    brain._signature, brain._retiring_drivers = None, []
    brain._configuration = lambda: (True, 'monitor', 'fixture', '', '', '', 'high', 30)
    brain.reconfigure = MethodType(BrainRuntime.reconfigure, brain)
    for role in ('assistant', 'operator'):
        driver = getattr(brain, role + '_driver')
        driver.ident = None
        driver.is_alive.return_value = False
    def driver(*_args, **_kwargs):
        return Mock(ident=None, is_alive=Mock(return_value=False), last=Mock(return_value={'status': 'idle'}))
    with patch('agentos.server.BrainDriver', side_effect=driver):
        project_switch_roundtrip(request, brain, issuer, projects, original_service, original_root)


def project_switch_roundtrip(request, brain, issuer, projects, original_service, original_root):
    from agentos.brain_autopilot import assigned_repository
    status, goal = request('brian', '/brain/message', body={
        'message': '/goal Preserve original fixture goal', 'agent_role': 'operator'})
    assert status in (200, 202), (status, goal)
    assert brain.operator._session_threads == {}
    old_goal = brain.operator.standing_intent()
    status, switched = request('brian', '/brain/message', body={
        'message': '/repo fixture/second', 'agent_role': 'operator'})
    assert status in (200, 202) and switched['changed'], (status, switched)
    assert brain.service.graph.project == projects[1]
    assert brain.operator is not None, brain.error
    assert brain.operator.graph.project == projects[1]
    assert brain.error is None and all(getattr(brain, role).runtime_identity['exact'] is False
                                      for role in ('assistant', 'operator')), brain.error
    assert brain.operator.standing_intent() is None
    assert request('brian', '/brain/status')[1]['repo_root'] == switched['repo_root']
    status, snapshot = request('brian', '/cockpit/snapshot', browser=True)
    assert status == 200, (status, snapshot)
    assert snapshot['resources']['director']['value']['status']['repo_root'] == switched['repo_root']
    status, previous = request('brian', '/cockpit/snapshot', project=projects[0], browser=True)
    assert status == 200 and not previous['resources']['director']['value']['status']['enabled'], (status, previous)
    def decision_ids(name, project=None, browser=True):
        status, rows = request(name, '/decisions', project=project, browser=browser)
        assert status == 200, (status, rows)
        return sorted(row['decision_id'] for row in rows)
    # The Brain owner's decisions list follows the active project; others keep the default.
    assert decision_ids('brian') == decision_ids('brian', projects[1])
    assert decision_ids('brian') != decision_ids('brian', projects[0])
    assert decision_ids('reader') == decision_ids('reader', projects[0])
    assert decision_ids('brian', browser=False) == decision_ids('brian', projects[1], browser=False)
    assert decision_ids('legacy-agent', browser=False) == decision_ids('legacy-agent', projects[0], browser=False)
    assert request('brian-ipad', '/brain/status')[0] == 403
    assert request('brian', '/brain/status', project=projects[0])[0] == 403
    status, turn = request('brian', '/brain/message', body={
        'message': 'Only in second project', 'agent_role': 'assistant'})
    assert status in (200, 202), (status, turn)
    assert brain.service.graph.get(turn['turn_id']) is not None
    assert original_service.graph.get(turn['turn_id']) is None
    assert assigned_repository(original_service.graph, original_root) == switched['repo_root']
    from agentos.server import BrainRuntime
    with patch.object(BrainRuntime, '_configuration', lambda _self: brain._configuration()):
        restored_runtime = BrainRuntime(original_service, brain._native_origin[1], original_root)
    try:
        assert restored_runtime.service.graph.project == projects[1]
        assert restored_runtime.repo_root == switched['repo_root']
        assert restored_runtime.operator.standing_intent() is None
    finally:
        restored_runtime.close()
    issuer.set_owner('brian', False)
    assert request('brian', '/brain/status')[0] == 403
    issuer.set_owner('brian', True)
    status, restored = request('brian', '/brain/message', body={
        'message': '/repo fixture/default', 'agent_role': 'operator'})
    assert status in (200, 202) and restored['changed'], (status, restored)
    assert brain.service is original_service
    assert brain.operator.standing_intent()['id'] == old_goal['id']
    assert assigned_repository(original_service.graph, original_root) == original_root


def owner_checks(request, database, scope, projects, principals):
    cases = [('legacy-agent', projects[0], 409, False), ('brian-ipad', projects[1], 409, False),
        ('brian-ipad', projects[0], 200, False), ('brian', projects[0], 200, False),
        ('legacy-agent', projects[0], 409, True), ('brian-ipad', projects[0], 200, True)]
    for name, project, expected, browser in cases:
        graph = ProjectGraph(database, scope, project)
        decision = graph.put_node('Decision', {'kind': 'operator_brain.authorization',
            'options': ['authorize', 'reject'], 'brain_epoch': 2, 'agent_role': 'operator'}, {'creator': 'operator-brain'})
        status, result = request(name, '/decisions/' + decision.id + '/answer',
            project=project, body={'choice': 'authorize'}, browser=browser)
        assert status == expected, (name, status, result)
        answers = graph.neighbors(decision.id, edge_type='answers', direction='in')
        if expected == 409:
            assert (result.get('service_code') or result['error']) == 'decision.owner_channel_required' and not answers
        else:
            assert answers[0][1].provenance['creator'] == name
            assert answers[0][1].provenance['channel'] == ('browser' if browser else 'native')


if __name__ == '__main__':
    proof_cli(prove, __doc__)
