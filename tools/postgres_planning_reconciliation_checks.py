"""Native reconciliation proofs, called by postgres_service_jobs_proof."""

from copy import deepcopy
from unittest.mock import patch

from agentos.storage.database import StorageError
from agentos.storage.job_service import invoke
from agentos.storage.planning_attempt import PlanningAttempt
from agentos.storage.planning_reconciliation import SETTLED_WITHOUT_PROPOSAL
from tools.postgres_core_proof import rejected


def checks(service, jobs, repository):
    from tests.factories import ScriptedOracleTransport
    from tests.test_planning_interview import proposal
    graph = service.graph
    parsed = proposal()
    parsed['mission']['writable_paths'] = ['app.py']
    parsed['mission']['verification_commands'] = [['python3', '-m', 'unittest', 'tests.test_admin', '-v']]
    provider = ScriptedOracleTransport([parsed, parsed])
    request = dict(idea_text='Recover recorded planning result', repo_root=str(repository), engine='stub')

    def claimed(kind='new_idea', request_value=None):
        identity = jobs.submit(kind=kind, request=request_value or request, launch=False)
        row = jobs.store.get(graph.scope, graph.project, identity)
        claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=row['version'])
        return identity, claim

    def uncertain(identity, claim):
        jobs.store.finish(graph.scope, graph.project, identity, claim['token'],
            error_code='worker_outcome_unknown', error_detail={'code': 'fixture.response_lost'},
            stream=b'retained planning evidence')
        return jobs.get(identity)

    # Real planner publishes the exact spec, but its worker response is lost.
    identity, claim = claimed()
    attempt = PlanningAttempt(graph.database, jobs.blobs, graph.scope, graph.project, identity, claim['token'])
    with patch.dict(service.transports, {'stub': provider}):
        result = invoke(service, 'new_idea', attempt.graph(), dict(claim['request']), identity,
                        service.state_root / 'reconciliation-fixture.jsonl')
    assert len(provider.calls) == 1 and result['state'] == 'SPEC_READY', result
    original = uncertain(identity, claim)
    with patch.dict(service.transports, {'stub': object()}):
        recovered = jobs.reconcile_job(identity, expected_version=original['version'])
    assert recovered['result']['mission_id'] == result['mission_id'], recovered
    assert recovered['work_launched'] is False and recovered['provider_called'] is False
    current = jobs.get(identity)
    assert current['status'] == 'done' and current['attempt'] == 2, current
    assert current['attempts'][0] == original['attempts'][0], (current, original)
    assert graph.mission_rows(mission_id=result['mission_id'])[0]['state'] == 'SPEC_READY'
    assert jobs.reconcile_job(identity, expected_version=original['version']) == recovered
    rejected(StorageError, lambda: attempt.graph().put_node('Event', {'kind': 'stale-worker'}, {'creator': 'fixture'}))
    # A completed reconciliation cannot spend another attempt using its new version.
    rejected(StorageError, lambda: jobs.reconcile_job(identity, expected_version=current['version']))

    # Mission bytes committed before workflow adoption failed. Recover the same
    # immutable Mission through the normal adoption path, with no second Oracle.
    orphan, orphan_claim = claimed()
    orphan_attempt = PlanningAttempt(graph.database, jobs.blobs, graph.scope, graph.project, orphan, orphan_claim['token'])
    with patch.dict(service.transports, {'stub': provider}), patch(
            'agentos.storage.planning.PlanningStore.absorb', side_effect=StorageError('fixture.admission_response_lost')):
        rejected(StorageError, lambda: invoke(service, 'new_idea', orphan_attempt.graph(),
            dict(orphan_claim['request']), orphan, service.state_root / 'orphan-fixture.jsonl'))
    retained = service.planner.completed_job(orphan)
    assert retained and not graph.mission_rows(mission_id=retained['mission_id'], tolerate_missing=True)
    orphan_view = uncertain(orphan, orphan_claim)
    recovered_orphan = jobs.reconcile_job(orphan, expected_version=orphan_view['version'])
    assert recovered_orphan['result']['mission_id'] == retained['mission_id']
    assert graph.mission_rows(mission_id=retained['mission_id'])[0]['state'] == 'SPEC_READY'

    # Unknown provider usage is preserved; no absence-based execution replay.
    empty, empty_claim = claimed()
    failed = uncertain(empty, empty_claim)
    rejected(StorageError, lambda: jobs.reconcile_job(empty, expected_version=failed['version'] - 1))
    settlement = jobs.reconcile_job(empty, expected_version=failed['version'])
    assert settlement['disposition'] == 'fenced_without_proposal', settlement
    settled = jobs.get(empty)
    assert settled['error']['code'] == SETTLED_WITHOUT_PROPOSAL
    assert settled['attempts'][0] == failed['attempts'][0]
    assert settled['status'] == 'error', 'Reconciliation did not retry inference'

    # Never fence or mutate a currently running worker to make recovery fit.
    active, active_claim = claimed()
    active_view = jobs.get(active)
    rejected(StorageError, lambda: jobs.reconcile_job(active, expected_version=active_view['version']))
    assert jobs.get(active)['status'] == 'running'
    jobs.store.finish(graph.scope, graph.project, active, active_claim['token'], result={'fixture': True})

    # A partial immutable publication is rolled back, never replanned or adopted.
    partial, partial_claim = claimed()
    original_mission = graph.require(result['mission_id'])
    orphan_mission = graph.put_node('Mission', deepcopy(dict(original_mission.payload)),
        {'creator': str(graph.scope.principal), 'planning_job': partial})
    partial_view = uncertain(partial, partial_claim)
    rolled_back = jobs.reconcile_job(partial, expected_version=partial_view['version'])
    assert rolled_back['disposition'] == 'partial_publication_rolled_back', rolled_back
    assert rolled_back['rolled_back_mission_ids'] == [orphan_mission.id], rolled_back
    assert rolled_back['result'] is None and rolled_back['provider_outcome'] == 'not_inferred'
    partial_job = jobs.get(partial)
    assert not partial_job['reconciliation_required'] and partial_job['status'] == 'error', partial_job
    assert partial_job['error']['code'] == SETTLED_WITHOUT_PROPOSAL, partial_job
    assert partial_job['error']['detail']['rolled_back_mission_ids'] == [orphan_mission.id], partial_job
    assert not graph.mission_rows(mission_id=orphan_mission.id, tolerate_missing=True)

    # Existing native claim release is append-only and touches only this job's head.
    idea = graph.put_node('Idea', {'status': 'queued', 'text': 'Scoped native recovery',
        'repository_root': str(repository)}, {'creator': str(graph.scope.principal)})
    queued, queued_claim = claimed('plan_queued_idea', {'idea_id': idea.id, 'engine': 'stub'})
    from agentos.storage.idea_planning_claims import claim as claim_idea
    bound = PlanningAttempt(graph.database, jobs.blobs, graph.scope, graph.project, queued, queued_claim['token'])
    _, planning = claim_idea(bound.graph(), idea.id, queued)
    queued_view = uncertain(queued, queued_claim)
    jobs.reconcile_job(queued, expected_version=queued_view['version'])
    assert graph.head_of(idea.id).payload['status'] == 'queued'
    assert graph.require(planning.id).payload['status'] == 'planning'
    assert len(provider.calls) == 2

    # Startup recovery settles and retries once only an attempt its history
    # proves a restart fenced before dispatch. Every uncertain job above keeps
    # manual recovery, and recovery calls no provider and launches no work.
    import time
    from agentos.storage.planning_reconciliation import RESTART_RECOVERY, recover_restart_fenced
    from agentos.storage.planning_worker import guard_dispatch
    fenced, unguarded = (jobs.submit(kind='new_idea', request=request, launch=False) for _ in range(2))
    with graph.database.transaction(graph.scope) as conn:
        guard_dispatch(conn, graph.scope, graph.project, fenced, jobs.store.claim_locked(conn, graph.scope,
            graph.project, job_id=fenced, expected_version=0, lease_seconds=1))
        # An older worker's claim records no dispatch guard: its outcome is unknown.
        jobs.store.claim_locked(conn, graph.scope, graph.project, job_id=unguarded, expected_version=0,
            lease_seconds=1)
    time.sleep(1.1)
    jobs.store.expire(graph.scope, graph.project)
    assert recover_restart_fenced(jobs) == [{'job_id': fenced, 'original_attempt': 1, 'reason': RESTART_RECOVERY}]
    assert recover_restart_fenced(jobs) == []
    restarted = jobs.get(fenced)
    assert restarted['status'] == 'queued' and restarted['attempt'] == 3, restarted
    assert restarted['attempts'][1]['error']['detail']['provider_outcome'] == 'not_called', restarted
    left = jobs.get(unguarded)
    assert left['reconciliation_required'] and left['attempt'] == 1, left
    assert len(provider.calls) == 2
    # The HTTP stage expects no queued work: the recovered retry ends as a safe failure.
    retry_claim = jobs.store.claim(graph.scope, graph.project, fenced, expected_version=restarted['version'])
    jobs.store.finish(graph.scope, graph.project, fenced, retry_claim['token'], error_code='fixture.safe_failure')
    # One uncertain job remains for the authenticated reconcile route checks.
    retained_job, retained_claim = claimed()
    uncertain(retained_job, retained_claim)


def http_checks(jobs, port, token, other_token, admin, other_principal):
    """The real authenticated route settles, never launches, and rejects stale input."""
    import json
    from http.client import HTTPConnection
    identity = next(row['job_id'] for row in jobs.snapshot() if row.get('reconciliation_required'))
    version = jobs.get(identity)['version']
    for credential in (None, token, other_token):
        client = HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            client.request('POST', '/api/agent/v1/jobs/' + identity + '/reconcile',
                body=json.dumps({'expected_version': version - 1}),
                headers={'Content-Type': 'application/json',
                    **({'Authorization': 'Bearer ' + credential} if credential else {})})
            response = client.getresponse()
            body = response.read()
            assert response.status >= 400, (response.status, body)
        finally:
            client.close()
    assert jobs.get(identity)['reconciliation_required']
    graph = jobs.graph
    identity = jobs.submit(kind='new_idea', request={'idea_text': 'HTTP recovery fixture'}, launch=False)
    raw = jobs.store.get(graph.scope, graph.project, identity)
    claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=raw['version'])
    jobs.store.finish(graph.scope, graph.project, identity, claim['token'], error_code='worker_outcome_unknown')
    version = jobs.get(identity)['version']
    results = []
    for credential, expected in ((other_token, 503), (token, 200), (token, 200)):
        client = HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            client.request('POST', '/api/agent/v1/jobs/' + identity + '/reconcile',
                body=json.dumps({'expected_version': version}),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + credential})
            response = client.getresponse()
            body = json.loads(response.read())
            if credential == other_token:
                assert response.status >= 400 and jobs.get(identity)['reconciliation_required'], (response.status, body)
            else:
                assert response.status == expected, (response.status, body)
                results.append(body)
        finally:
            client.close()
    assert results[0] == results[1] and results[0]['work_launched'] is False
    # The same identity may administer another agent's stopped job only after
    # it has the existing project owner role. No provider or execution runs.
    from agentos.storage.identity import IdentityAdmin
    IdentityAdmin(admin).membership(graph.scope.workspace, graph.project, other_principal, 'owner')
    identity = jobs.submit(kind='new_idea', request={'idea_text': 'Owner recovery fixture'}, launch=False)
    raw = jobs.store.get(graph.scope, graph.project, identity)
    claim = jobs.store.claim(graph.scope, graph.project, identity, expected_version=raw['version'])
    jobs.store.finish(graph.scope, graph.project, identity, claim['token'], error_code='worker_outcome_unknown')
    version = jobs.get(identity)['version']
    client = HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        client.request('POST', '/api/agent/v1/jobs/' + identity + '/reconcile',
            body=json.dumps({'expected_version': version}),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + other_token})
        response = client.getresponse()
        body = json.loads(response.read())
        assert response.status == 200, (response.status, body)
        assert body['job_owner'] == str(graph.scope.principal)
        assert body['reconciled_by'] == str(other_principal)
        assert body['work_launched'] is False and body['provider_called'] is False
    finally:
        client.close()
