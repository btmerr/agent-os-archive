"""One-use native browser gestures and observation-only settlement.

Browser processes are not durable authority. A restart can reopen a route,
but never replays an admitted gesture or guesses that an uncertain write
did not happen.
"""

import secrets

from agentos.ids import content_digest, ulid
from .database import StorageError, require_project
from .node_reads import select as select_nodes, iter_select

KIND = 'browser_act'
EVENT = 'operator_brain.browser_action'


def visible_jobs(brain, rows):
    """Current Goal's exact native admissions, not the whole project queue."""
    goal = brain._active_intent_node()
    if goal is None or not rows:
        return []
    graph, visible = brain.graph, []
    scope = brain._goal_scope(goal)
    with graph.database.read_snapshot(graph.scope) as conn:
        for row in rows:
            events = select_nodes(graph, 'Event', payload={'kind': EVENT, 'phase': 'admitted',
                'job_id': row['job_id'], 'standing_intent_id': goal.id, 'goal_digest': goal.digest,
                'binding.principal_id': str(graph.scope.principal), 'binding.project_id': str(graph.project)},
                provenance={'creator': 'operator-brain'}, limit=2)
            if len(events) != 1 or not brain._node_in_goal_scope((row.get('association') or {}).get('id'), goal, scope):
                continue
            job = _job(conn, graph, row['job_id'])
            event = require_job(graph, conn, job, brain.jobs.blobs.read_json(job['request_ref']))
            if event.id == events[0].id:
                visible.append(row)
    return visible


def _job(conn, graph, identity):
    return conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
        (graph.scope.workspace, graph.project, identity)).fetchone()


def require_job(graph, conn, job, request):
    from agentos.brain import BRAIN_EPOCH
    require_project(conn, graph.scope, graph.project)
    if job is None:
        raise StorageError('storage.browser_admission_invalid')
    event = graph.get(request.get('action_event_id'))
    facts = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='job.accepted'", (graph.scope.workspace, graph.project, 'job:' + job['id'])).fetchall()
    if (len(facts) != 1 or str(facts[0]['principal_id']) != str(graph.scope.principal)
            or request.get('actor') != str(graph.scope.principal) or job['kind'] != KIND
            or event is None or event.type != 'Event' or event.digest != request.get('action_digest')
            or event.provenance.get('creator') != 'operator-brain'
            or event.payload.get('kind') != EVENT or event.payload.get('phase') != 'admitted'
            or event.payload.get('brain_epoch') != BRAIN_EPOCH or event.payload.get('agent_role') != 'operator'
            or event.payload.get('job_id') != job['id'] or event.payload.get('action_id') != event.id
            or event.payload.get('binding') != request.get('binding')
            or event.payload.get('request_key') != job['meta'].get('browser_request_key')):
        raise StorageError('storage.browser_admission_invalid')
    owner = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='graph.node_created'", (graph.scope.workspace, graph.project, 'node:' + event.id)).fetchone()
    if owner is None or owner['principal_id'] != facts[0]['principal_id']:
        raise StorageError('storage.browser_admission_principal_changed')
    return event


def _handle(jobs, event):
    job = jobs.get(event.payload['job_id'])
    return {'status': 'acted', 'action': KIND, 'event_id': event.id,
        'report': 'Browser gesture admitted. Inspect its Job result and new observation before another action.',
        'result': {'job_id': job['job_id'], 'kind': KIND, 'status': job['status'],
                   'admission_only': True, 'action_id': event.id}}


def _prior(graph, jobs, request_key, intent_key):
    exact = select_nodes(graph, 'Event', payload={'kind': EVENT, 'phase': 'admitted', 'request_key': request_key},
                         provenance={'creator': 'operator-brain'}, limit=2)
    if len(exact) > 1:
        raise StorageError('storage.browser_admission_ambiguous')
    candidates = exact or (iter_select(graph, 'Event', payload={'kind': EVENT, 'phase': 'admitted',
        'intent_key': intent_key}, provenance={'creator': 'operator-brain'}) if intent_key else [])
    for event in candidates:
        exact = event.payload.get('request_key') == request_key
        same_intent = bool(intent_key and event.payload.get('intent_key') == intent_key)
        if not exact and not same_intent:
            continue
        with graph.database.read_snapshot(graph.scope) as conn:
            job = _job(conn, graph, event.payload['job_id'])
            if job is None:
                raise StorageError('storage.browser_admission_job_missing')
            request = jobs.blobs.read_json(job['request_ref'])
            require_job(graph, conn, job, request)
        if exact:
            return event
        if job['status'] in {'queued', 'running', 'error'}:
            raise StorageError('storage.browser_prior_outcome_unsettled')
    return None


def admit(runtime, proposal, *, source, world_digest, prompt_ref=None):
    from agentos.brain import BRAIN_EPOCH
    from .service_jobs import ServiceJobs
    brain, jobs = runtime.brain, runtime.brain.jobs
    if brain.role != 'operator' or not isinstance(jobs, ServiceJobs) or jobs.service is not brain.service:
        raise StorageError('storage.browser_native_registry_required')
    target = proposal['target']
    session, observed, action = runtime.selected(target, current=False)
    binding = dict(session['binding'])
    intent = target.get('native_intent')
    normalized = runtime.broker.normalized_intent(intent) if intent is not None else None
    intent_key = content_digest({'project': binding['project_id'], 'principal': binding['principal_id'],
        'repository': brain._repository_identity(), 'native_intent': normalized}) if intent is not None else None
    request_key = content_digest({'binding': binding, 'session_id': target['session_id'],
        'observation_event_id': observed.id, 'browser_action': action, 'native_intent': intent})
    with brain._authority_lock, jobs._launch_lock, brain.graph.transaction() as tx:
        if jobs._closed or brain._authority_refusal(binding['goal_id']) is not None:
            raise StorageError('storage.browser_goal_inactive')
        runtime.broker.current_binding(binding)
        prior = _prior(brain.graph, jobs, request_key, intent_key)
        if prior is not None:
            return _handle(jobs, prior)
        runtime.selected(target)
        authorization = (runtime.broker.prepare_intent(binding, intent, target.get('authorization_id'))
                         if intent is not None else {'read_only': True})
        identity, job_id = ulid(), secrets.token_hex(12)
        event = brain.graph.put_node('Event', {'kind': EVENT, 'phase': 'admitted',
            'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator', 'repo_root': brain.repo_root,
            'standing_intent_id': binding['goal_id'], 'goal_digest': binding['goal_digest'],
            'action_id': identity, 'job_id': job_id, 'binding': binding,
            'session_id': target['session_id'], 'observation_event_id': observed.id,
            'observation_id': observed.payload['observation_id'], 'observation_digest': observed.payload['digest'],
            'browser_action': action, 'native_intent': intent, 'authorization': authorization,
            'request_key': request_key, 'intent_key': intent_key, 'world_digest': world_digest,
            'rationale': proposal['rationale'], 'prompt_ref': prompt_ref,
            'effect': False, 'admission_only': True}, {'creator': brain.actor}, node_id=identity)
        brain.graph.put_edge(event.id, source, 'derived_from')
        request = {'actor': str(brain.graph.scope.principal), 'delegated_by': brain.actor,
            'action_event_id': event.id, 'action_digest': event.digest, 'binding': binding,
            'association': {'type': 'mission', 'id': binding['mission_id']} if binding['mission_id'] else
                           {'type': 'work', 'id': runtime.broker._work_node(binding['work_id'])}}
        jobs.store.accept_locked(tx.conn, tx.scope, tx.project, job_id=job_id, kind=KIND,
            request=request, meta={'actor': request['actor'], 'source_kind': 'operator_browser',
                                  'browser_request_key': request_key})
    jobs.launch(job_id)
    return _handle(jobs, event)


def _settlement(graph, event, result):
    from agentos.brain import BRAIN_EPOCH
    recorded = graph.put_node('Event', {'kind': EVENT, 'phase': 'settled',
        'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator',
        'standing_intent_id': event.payload['standing_intent_id'], 'repo_root': event.payload['repo_root'],
        'binding': dict(event.payload['binding']), 'admission_id': event.id, 'admission_digest': event.digest,
        'job_id': event.payload['job_id'], 'result': result, 'result_digest': content_digest(result)},
        {'creator': 'operator-brain'})
    graph.put_edge(recorded.id, event.id, 'derived_from')
    return {**result, 'settlement_event_id': recorded.id}


def execute(service, graph, request, job_id, _stream):
    from agentos.browser_sessions import BrowserSessionError
    with graph.database.read_snapshot(graph.scope) as conn:
        event = require_job(graph, conn, _job(conn, graph, job_id), request)
    runtime = getattr(service, '_operator_browser_runtime', None)
    if runtime is None or runtime.closed or event.payload['session_id'] not in runtime.sessions:
        return _settlement(graph, event, {'status': 'refused', 'effect': False,
            'code': 'browser.session_reopen_required', 'reopen_required': True})
    session = runtime.sessions[event.payload['session_id']]
    session['pending'].add(job_id)
    try:
        with runtime.job_broker(graph) as broker:
            # Authorization is rechecked by the broker at the real native
            # handler boundary, with this attempt's fenced graph.
            try:
                broker.current_binding(dict(event.payload['binding']))
                if event.payload.get('native_intent') is not None:
                    from agentos.browser_http import BrowserRequestRefused
                    current = broker.prepare_intent(dict(event.payload['binding']),
                        dict(event.payload['native_intent']), event.payload['authorization'].get('authorization_id'))
                    if current != event.payload['authorization']:
                        raise BrowserRequestRefused('effect_authority_changed')
                acted = runtime.host.act(event.payload['session_id'], event.payload['observation_id'],
                    event.payload['observation_digest'], event.id, dict(event.payload['browser_action']))
                observation = runtime._record(session, acted['observation'], graph=graph)
                effect = runtime.broker.effect_projection(dict(event.payload['binding']), event.id, historical=True)
                if effect is None and any(row.get('method') not in {'GET', 'HEAD', 'OPTIONS'}
                        and row.get('outcome') == 'response' and row.get('status', 500) < 400
                        for row in acted['receipt']['requests']):
                    raise StorageError('storage.browser_native_effect_unproven')
                result = {'status': 'observed', 'receipt': acted['receipt'], 'observation': observation,
                          'native_effect': effect, 'effect': effect is not None}
            except Exception as error:
                effect = runtime.broker.effect_projection(dict(event.payload['binding']), event.id, historical=True)
                if effect is not None:
                    result = {'status': 'native_effect_recorded', 'effect': True, 'native_effect': effect,
                              'code': str(getattr(error, 'code', 'browser.observation_unavailable')), 'reobserve_required': True}
                elif (isinstance(error, BrowserSessionError) and error.outcome == 'refused'
                      or getattr(error, 'browser_request_outcome', None) == 'refused'):
                    result = {'status': 'refused', 'effect': False, 'code': error.code,
                              'reobserve_required': True, 'receipt': (getattr(error, 'detail', None) or {}).get('receipt')}
                else:
                    raise StorageError('storage.browser_outcome_unknown') from None
            return _settlement(graph, event, result)
    finally:
        session['pending'].discard(job_id)


def reconcile(jobs, job_id, *, expected_version):
    from psycopg.types.json import Jsonb
    from .commands import execute as command
    from .job_history import record
    from .planning_reconciliation import _job_authority
    graph = jobs.graph
    if type(expected_version) is not int or expected_version < 0:
        raise StorageError('storage.invalid_job_version')
    def mutate(conn):
        job = conn.execute('SELECT j.*,a.error_code FROM job_current j JOIN job_attempts a ON '
            'a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
            'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
            (graph.scope.workspace, graph.project, job_id)).fetchone()
        if (not job or job['kind'] != KIND or job['version'] != expected_version or job['status'] != 'error'
                or job['error_code'] != 'worker_outcome_unknown'):
            raise StorageError('storage.browser_reconciliation_ineligible')
        request = jobs.blobs.read_json(job['request_ref'])
        _job_authority(graph, conn, job, request)
        admitted = require_job(graph, conn, job, request)
        settlements = select_nodes(graph, 'Event', payload={'kind': EVENT, 'phase': 'settled',
            'admission_id': admitted.id}, provenance={'creator': 'operator-brain'}, limit=2)
        if len(settlements) == 1 and settlements[0].payload.get('admission_digest') == admitted.digest:
            publication = conn.execute("SELECT principal_id,position FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='graph.node_created'", (graph.scope.workspace, graph.project,
                'node:' + settlements[0].id)).fetchone()
            if (publication is None or publication['principal_id'] != graph.scope.principal
                    or publication['position'] > job['source_position']):
                raise StorageError('storage.browser_settlement_invalid')
            value = settlements[0].payload['result']
            if settlements[0].payload.get('result_digest') != content_digest(value):
                raise StorageError('storage.browser_settlement_invalid')
            result = {**dict(value), 'settlement_event_id': settlements[0].id}
        else:
            runtime = getattr(jobs.service, '_operator_browser_runtime', None)
            effect = runtime.broker.effect_projection(dict(request['binding']), admitted.id, historical=True) if runtime else None
            if effect is None:
                raise StorageError('storage.browser_outcome_unsettled')
            result = {'status': 'native_effect_recorded', 'effect': True, 'native_effect': effect,
                      'reopen_required': True}
        reference = jobs.blobs.put_json(result)
        conn.execute('UPDATE jobs SET current_attempt=current_attempt+1,version=version+1,claim_token=NULL,'
            'lease_until=NULL,result_ref=%s WHERE workspace_id=%s AND id=%s',
            (Jsonb(reference), graph.scope.workspace, job_id))
        conn.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,finished_at,result_ref,retry_reason,retry_kind) "
            "VALUES(%s,%s,%s,%s,'done',clock_timestamp(),%s,'native browser reconciliation','manual')",
            (graph.scope.workspace, job_id, graph.project, job['current_attempt'] + 1, Jsonb(reference)))
        record(conn, graph.scope, graph.project, job_id, 'job.reconciled', {'browser_admission': admitted.id})
        return {'job_id': job_id, 'status': 'done', 'result': result}
    return command(graph.database, graph.scope, graph.project, operation='planning.reconcile',
                   key=f'browser-reconcile:{job_id}:{expected_version}', payload={'job_id': job_id, 'expected_version': expected_version}, mutate=mutate)
