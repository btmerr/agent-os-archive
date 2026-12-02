"""Queued planning checks composed into the disposable native Jobs rehearsal."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.oracle.planner import Planner
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.idea_planning_claims import claim
from agentos.storage.planning_attempt import PlanningAttempt
from tests.support import wait_until
from tools.postgres_core_proof import rejected


def idea(service, repository):
    return service.graph.put_node('Idea', {'status': 'queued', 'text': 'Add offline admin help',
        'repository_root': str(repository)}, {'creator': 'fixture'})


def post(port, token, identity, key, *, browser=False):
    client = HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        prefix = '/api/v1' if browser else '/api/agent/v1'
        client.request('POST', f'{prefix}/backlog/{identity}/plan', body=json.dumps({'engine': 'stub'}),
            headers={'Authorization': 'Bearer ' + token, 'Idempotency-Key': key, 'Content-Type': 'application/json',
                     'Cookie': 'agentos_csrf=fixture', 'X-Agentos-Csrf': 'fixture'})
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def checks(service, jobs, repository, port, token):
    graph = service.graph
    queued = idea(service, repository)
    rejected(StorageError, lambda: service.plan_queued_idea(queued.id, 'stub'))
    rejected(ServiceError, lambda: jobs.submit(kind='plan_queued_idea',
        request={'idea_id': queued.id, 'engine': 'stub', 'expected_revision_digest': 'wrong'}, launch=False))
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda index: post(port, token, queued.id, f'queue-race-{index}'), range(2)))
    success = [body for status, body in results if status == 200]
    assert len(success) == 1 and sorted(status for status, _ in results) == [200, 409], results
    identity = success[0]['job_id']
    wait_until(lambda: jobs.get(identity)['status'] in ('done', 'error'), timeout=30)
    view = jobs.get(identity)
    assert view['status'] == 'done' and view['result']['state'] == 'SPEC_READY', view
    _, head, lineage = service.idea_lifecycle(queued.id)
    assert head.payload['status'] == 'planning' and queued.id in lineage and len(lineage) == 2
    assert head.provenance['planning_job'] == identity
    rejected(ServiceError, lambda: jobs.submit(kind='plan_queued_idea', request={'idea_id': queued.id, 'engine': 'stub'}, launch=False))
    browser_idea = idea(service, repository)
    assert browser_idea.id in {row['idea_id'] for row in service.queued_ideas()}
    assert browser_idea.id in {row['id'] for row in service.raw_queued_ideas()}
    status, result = post(port, token, browser_idea.id, 'native-browser-queue', browser=True)
    assert status == 202, (status, result)
    wait_until(lambda: jobs.get(result['job_id'])['status'] in ('done', 'error'), timeout=30)
    assert jobs.get(result['job_id'])['status'] == 'done', jobs.get(result['job_id'])

    rollback = idea(service, repository)
    request = {'idea_id': rollback.id, 'engine': 'stub'}
    identity = jobs.submit(kind='plan_queued_idea', request=request, launch=False)
    row = jobs.store.get(graph.scope, graph.project, identity)
    reserved = jobs.store.claim(graph.scope, graph.project, identity, expected_version=row['version'])
    attempt = PlanningAttempt(graph.database, jobs.blobs, graph.scope, graph.project, identity, reserved['token'])
    with patch.object(GraphStore, 'put_edge', side_effect=RuntimeError('rollback claim')):
        rejected(RuntimeError, lambda: claim(attempt.graph(), rollback.id, identity))
    assert service.idea_lifecycle(rollback.id)[1].id == rollback.id
    jobs.store.finish(graph.scope, graph.project, identity, reserved['token'], error_code='fixture.safe_failure')
    rejected(StorageError, lambda: claim(attempt.graph(), rollback.id, identity))
    assert service.idea_lifecycle(rollback.id)[1].id == rollback.id

    failed = idea(service, repository)
    def partial(planner, **kwargs):
        conversation = planner.graph.put_node('Conversation', {'status': 'draft', 'turns': [{'text': 'partial answer'}]}, {'creator': 'fixture', 'planning_job': kwargs['planning_job_id']})
        planner.graph.put_edge(conversation.id, kwargs['source_idea'].id, 'derived_from')
        raise RuntimeError('lost planning response')
    identity = jobs.submit(kind='plan_queued_idea', request={'idea_id': failed.id, 'engine': 'stub'}, launch=False)
    with patch.object(Planner, 'start', partial):
        jobs.launch(identity)
        wait_until(lambda: jobs.get(identity)['status'] == 'error', timeout=30)
    _, head, lineage = service.idea_lifecycle(failed.id)
    assert head.payload['status'] == 'queued' and len(lineage) == 3, (dict(head.payload), jobs.get(identity))
    assert not service.idea_queue.current_conversations(lineage)
    rejected(StorageError, lambda: jobs.submit(kind='plan_queued_idea', request={'idea_id': failed.id, 'engine': 'stub'}, launch=False))
    rejected(StorageError, lambda: jobs.retry(identity, launch=False))
    assert failed.id not in {row['idea_id'] for row in service.queued_ideas()}
