"""Native public API regression checks with disposable repositories and no providers."""

from unittest.mock import Mock, patch

from agentos.attention import Notifier
from agentos.errors import ServiceError
from agentos.storage.notification_warnings import binding
from agentos.storage.runtime_health import dispatchability
from tests.test_planning_interview import proposal


def checks(service, request, repository):
    graph = service.graph
    idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Add offline admin help',
        'repository_root': str(repository)}, {'creator': 'fixture'})
    spec = proposal()['mission']
    # The fixture is a schema-following Oracle turn that writes null settings;
    # an owner spec omits a setting it does not make (null is refused).
    for key in ('execution_model', 'execution_effort'):
        spec.pop(key, None)
    spec['delivery'].pop('integrate_upstream', None)
    spec['writable_paths'] = ['app.py']
    spec['verification_commands'] = [['python3', '-m', 'unittest', 'tests.test_admin']]
    body = {'spec': spec, 'repo_root': str(repository), 'origin_idea': idea.id, 'execution_engine': 'codex'}
    status, result = request('brian', '/specs', body=body, key='native-origin-spec')
    assert status == 200 and result['state'] == 'SPEC_READY', (status, result)
    mission = result['mission_id']
    conversation = result['conversation_id']
    for route in (f'/missions/{mission}', f'/missions/{mission}?view=full', f'/missions/{mission}/evidence-pack'):
        status, value = request('brian', route)
        assert status == 200, (route, status, value)
    service.reconcile_supersession_cleanup()
    status, value = request('brian', f'/missions/{mission}/approve', body={
        'digest': result['mission_digest'], 'base_commit': graph.require(mission).payload['repository']['base_commit']},
        key='native-origin-approve')
    assert status == 200, (status, value)
    original = service.notifier
    service.notifier = Notifier(graph, channels=[Mock(channel_id='fixture-queued', background_delivery=False)])
    try:
        # The admission blocker is deliberate. No executor may start.
        service._enter_queue(mission, dict(graph.require(mission).payload))
        receipts = [n for _, n in graph.neighbors(mission, edge_type='receipt_of', direction='in')
                    if n.payload.get('state') == 'QUEUED']
        assert len(receipts) == 1
        service._enter_queue(mission, dict(graph.require(mission).payload))
        with graph.transaction() as tx:
            assert binding(tx, graph.require(mission), {'event_class': 'mission_queued',
                'state': 'QUEUED', 'transition': -1}) is None
        assert dispatchability(graph)['missions_dispatchable']
        status, result = request('brian', f'/missions/{mission}/run', body={}, key='native-start-queued')
        assert status == 200 and result['state'] == 'APPROVED', (status, result)
    finally:
        service.notifier.close()
        service.notifier = original
    from agentos.oracle.planner import Planner
    from tests.factories import ScriptedOracleTransport
    from tests.support import wait_until
    parsed = proposal()
    parsed['mission'].update(spec)
    scripted = ScriptedOracleTransport([parsed])
    def transport(planner, engine):
        assert engine == 'codex', engine
        return scripted
    with patch.object(Planner, '_transport', transport):
        status, job = request('brian', f'/conversations/{conversation}/reply',
            body={'message': 'Correct the implementation while preserving the scope.'}, key='native-owner-spec-reply')
        assert status == 200, (status, job)
        observed = {}
        def finished():
            observed.update(request('brian', '/jobs/' + job['job_id'])[1])
            return observed.get('status') in ('done', 'error')
        wait_until(finished, timeout=30)
        assert observed['status'] == 'done' and observed['result']['state'] == 'SPEC_READY', observed
