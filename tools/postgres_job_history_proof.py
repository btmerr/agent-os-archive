"""HTTP history pagination and native transcript projections in the Jobs rehearsal."""

from http.client import HTTPConnection
import json
from urllib.parse import quote

from agentos.storage.job_details import JobDetails
from agentos.storage.job_recoveries import JobRecoveries


def read(port, token, identity, *, cursor=None, browser=False):
    client = HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        prefix = '/api/v1' if browser else '/api/agent/v1'
        query = '?cursor=' + quote(cursor, safe='') if cursor is not None else ''
        client.request('GET', f'{prefix}/jobs/{identity}{query}', headers={'Authorization': 'Bearer ' + token})
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def checks(service, jobs, port, token):
    graph = service.graph
    identity = jobs.submit(kind='new_idea', request={'fixture': 'history'}, meta={'engine': 'codex'}, launch=False)
    for _ in range(51):
        row = jobs.store.get(graph.scope, graph.project, identity)
        claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=row['version'])
        jobs.store.finish(graph.scope, graph.project, identity, claim['token'], error_code='fixture.history')
        jobs.retry(identity, launch=False)
    row = jobs.store.get(graph.scope, graph.project, identity)
    claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=row['version'])
    recoveries = JobRecoveries(graph.database, jobs.blobs)
    for index in range(53):
        assert recoveries.reserve(graph.scope, graph.project, identity, claim['token'], retry_class='fixture',
            trigger={'index': index}, key=f'fixture-{index}', limit=100)
    messages = [f'line {index}' for index in range(12)]
    body = b'partial history\n' * 10000 + b'\n'.join(json.dumps({'type': 'item.completed',
        'item': {'type': 'agent_message', 'text': message}}).encode() for message in messages)
    JobDetails(graph.database, jobs.blobs).stream(graph.scope, graph.project, identity, claim['token'], body, key='fixture-stream')
    status, first = read(port, token, identity)
    assert status == 200 and len(first['attempts']) == 50 and len(first['automatic_retries']) == 50, first
    assert first['attempt'] == 52 and first['status'] == 'running' and first['error'] is None
    assert first['events'] == ['» ' + message for message in messages[-8:]]
    assert 'stream_path' not in first and '_continuation' not in first
    status, second = read(port, token, identity, cursor=first['next_cursor'], browser=True)
    assert status == 200 and second['next_cursor'] is None, second
    assert [item['attempt'] for item in second['attempts']] == [51, 52]
    assert [item['trigger']['index'] for item in second['automatic_retries']] == [50, 51, 52]
    other = jobs.submit(kind='new_idea', request={'fixture': 'other'}, launch=False)
    assert read(port, token, other, cursor=first['next_cursor'])[0] == 400
    for cursor in ('', 'not base64', 'W10=', 'e30=', 'x' * 1025):
        assert read(port, token, identity, cursor=cursor)[0] == 400
    jobs.store.finish(graph.scope, graph.project, identity, claim['token'], result={'fixture': 'done'})
    status, settled = read(port, token, identity)
    assert status == 200 and settled['status'] == 'done' and 'events' not in settled
