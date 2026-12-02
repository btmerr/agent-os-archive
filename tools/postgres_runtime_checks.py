"""Actual CLI composition with private native configuration and offline adapters."""

from contextlib import ExitStack
import json
import os
import time
from unittest.mock import patch

from agentos import cli
from agentos.runner.adapter import AdapterError
from agentos.storage.database import StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import open_graph, http_authority
from agentos.storage.service_launch import close_bound_service
from tools.postgres_core_proof import rejected


def transaction_checks(graph):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    from agentos.storage.database import Scope
    database, scope = graph.database, graph.scope
    before = graph.mutation_token()
    discarded = []
    try:
        with graph.transaction():
            first = graph.put_node('Idea', {'text': 'atomic first'}, {'creator': 'fixture'})
            second = graph.put_node('Idea', {'text': 'atomic second'}, {'creator': 'fixture'})
            graph.put_edge(second.id, first.id, 'supersedes')
            assert [node.id for _, node in graph.neighbors(first.id, direction='in')] == [second.id]
            assert graph.head_of(first.id).id == second.id
            assert not graph.produced_events(first.id, kind='absent')
            discarded.extend((first.id, second.id))
            assert graph.get(first.id) is not None
            raise RuntimeError('fixture rollback')
    except RuntimeError as exc:
        assert str(exc) == 'fixture rollback'
    assert all(graph.get(identity) is None for identity in discarded)
    assert graph.mutation_token() == before
    with database.transaction(scope) as outer:
        with database.transaction(scope) as inner:
            assert inner is outer
        for options in ({'scope': Scope(scope.workspace, uuid4())}, {'scope': scope, 'snapshot': True}):
            try:
                with database.transaction(**options):
                    raise AssertionError('invalid nested transaction accepted')
            except StorageError:
                pass
        try:
            with database.transaction(scope):
                node = graph.put_node('Idea', {'text': 'savepoint'}, {'creator': 'fixture'})
                raise ValueError('fixture savepoint rollback')
        except ValueError:
            pass
        assert graph.get(node.id) is None
        kept = graph.put_node('Idea', {'text': 'outer survives'}, {'creator': 'fixture'})
    assert graph.get(kept.id) is not None
    with database.transaction(scope, snapshot=True) as outer:
        with database.transaction(scope, snapshot=True) as inner:
            assert outer is inner
    def append(index):
        with graph.transaction():
            node = graph.put_node('Idea', {'text': f'concurrent {index}'}, {'creator': 'fixture'})
            return node.id
    with ThreadPoolExecutor(max_workers=4) as workers:
        committed = list(workers.map(append, range(4)))
    assert len(set(committed)) == 4 and all(graph.get(identity) for identity in committed)


def work_checks(service, repository, jobs, port, token):
    from concurrent.futures import ThreadPoolExecutor
    from agentos.work_product import WorkProduct, WorkProductError
    product = WorkProduct(service)
    created = product.create(text='Native Work editing', repo_root=str(repository))
    identity = created['work_id']
    _, head, _ = service.idea_lifecycle(identity.removeprefix('idea-'))
    def update(title):
        try:
            return WorkProduct(service).revise(identity, base_revision_digest=head.digest, title=title)
        except WorkProductError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as workers:
        values = list(workers.map(update, ('First revision', 'Second revision')))
    assert len([value for value in values if isinstance(value, dict)]) == 1, values
    assert 'work.revision_conflict' in values, values
    _, current, lineage = service.idea_lifecycle(head.id)
    assert len(lineage) == 2 and service.graph.require(head.id).digest == head.digest
    assert product.get(identity)['work_id'] == identity
    assert current.provenance['creator'] == str(service.graph.scope.principal)
    from http.client import HTTPConnection
    from tests.support import wait_until
    def request(method, suffix, body=None):
        client = HTTPConnection('127.0.0.1', port, timeout=15)
        try:
            client.request(method, '/api/v1/work/' + identity + suffix,
                body=json.dumps(body) if body is not None else None,
                headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                         'Cookie': 'agentos_csrf=fixture', 'X-Agentos-Csrf': 'fixture'})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()
    status, detail = request('GET', '')
    assert status == 200 and detail['work_id'] == identity, (status, detail)
    status, body = request('POST', '/handle', {'engine': 'stub', 'revision_digest': head.digest})
    assert status == 409 and body['error'] == 'work.revision_conflict', (status, body)
    status, body = request('POST', '/handle', {'engine': 'stub', 'revision_digest': current.digest})
    assert status == 202 and body['job_id'], (status, body)
    wait_until(lambda: jobs.get(body['job_id'])['status'] in ('done', 'error'), timeout=30)
    view = jobs.get(body['job_id'])
    assert view['status'] == 'done' and view['result']['state'] == 'SPEC_READY', view


def checks(root, dsn, scope, project, host, blobs, admin):
    config = root / 'postgres.json'
    secret = root / 'runtime.dsn'
    secret.write_text(dsn)
    secret.chmod(0o600)
    document = {'version': 1, 'workspace': str(scope.workspace), 'principal': str(scope.principal),
        'project': str(project), 'host': str(host), 'dsn_file': str(secret), 'blobs_dir': str(blobs.root)}
    config.write_text(json.dumps(document))
    config.chmod(0o600)
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(config),
            'AGENTOS_STATE_ROOT': str(root / 'runtime-state')}, clear=True))
        stack.enter_context(patch('agentos.graph.Graph.__init__', side_effect=AssertionError('SQLite fallback')))
        for name in ('Codex', 'Claude', 'Grok', 'Hermes', 'OpenCode', 'Kimi', 'Muse'):
            stack.enter_context(patch.object(getattr(cli, name + 'Adapter'), 'resolve_executable', side_effect=AdapterError('fixture.offline')))
        service = cli.build_service()
        try:
            assert isinstance(service.graph, ProjectGraph) and service.graph.scope == scope
            assert service.graph.project == project and service.graph.runtime_config['host'] == host
            assert set(http_authority(service.graph)) == {'principal_store', 'request_replay'}
            assert not service.engines and not service.transports
            transaction_checks(service.graph)
            from agentos.server import readiness_projection
            from agentos.storage.runtime_health import state, descriptor
            assert state(service.graph)[0] == 'ready'
            assert descriptor(service)['backend'] == 'postgresql'
            from tools.postgres_rehearsal import ready_within_latency
            ready = ready_within_latency(lambda: readiness_projection(service, build={'exact': True}, policy={'status': 'ready'}, canaries={'status': 'not_configured', 'healthy_execution_engines': 0, 'engines': []}))
            assert ready['status'] == 'ready', ready
            with admin.transaction():
                admin.execute('SELECT 1 FROM agentos.principals WHERE workspace_id=%s AND id=%s FOR UPDATE',
                              (scope.workspace, scope.principal))
                started = time.monotonic()
                assert state(service.graph)[0] == 'busy'
                # state() gives up after 50 ms; a blocking read would wait for
                # this held lock indefinitely. 1 s tolerates a loaded gate host.
                assert time.monotonic() - started < 1.0
            with ExitStack() as occupied:
                for _ in range(10):
                    occupied.enter_context(service.graph.database.pool.connection())
                started = time.monotonic()
                assert state(service.graph)[0] == 'busy'
                assert time.monotonic() - started < 0.25
        finally:
            close_bound_service(service)
            service.graph.close()
        config.chmod(0o644)
        rejected(StorageError, lambda: open_graph(root))
        config.chmod(0o600)
        config.write_text('{broken')
        rejected(StorageError, lambda: cli.build_service())
        config.write_text(json.dumps(document))
        alias = root / 'dsn-link'
        alias.symlink_to(secret)
        config.write_text(json.dumps({**document, 'dsn_file': str(alias)}))
        rejected(StorageError, lambda: cli.build_service())
        config.write_text(json.dumps(document))
