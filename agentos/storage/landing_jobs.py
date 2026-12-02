"""Durable Brain landing requests; delivery attempts remain the effect authority."""

import json

from agentos import brain_delegation, brain_maintenance, brain_trust
from agentos.errors import ServiceError
from agentos.mission import mission_digest
from .database import StorageError
from .delivery_settlement import binding, related, receipt_detail
from . import delivery_attempts as attempts
from .graph import GraphStore

KIND = 'land'


def capture(service, mission_id, version):
    """Capture reviewed native identities without reserving or invoking delivery."""
    graph = service.graph
    row = service._mission_row(mission_id)
    if row['state'] != 'DRAFT_READY' or service._operator_mission_version(row) != version:
        raise StorageError('storage.landing_version_changed')
    with graph.database.read_snapshot(graph.scope) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        mission, run, pr = binding(tx, row['run_id'])
        from .delivery_recovery_cards import reviewed
        reviewed(tx, run, pr.payload['head_commit'])
        return {'mission_id': mission.id, 'mission_version': version,
                'mission_digest': mission_digest(dict(mission.payload)),
                'run_id': run.id, 'run_digest': run.digest, 'pr_id': pr.id,
                'pr_digest': pr.digest, 'reviewed_head': pr.payload['head_commit']}


def _recorded(graph, request, job_id):
    """The immutable admission Event and claim bind the stored request."""
    action = graph.require(request['action_event_id'])
    claim = graph.require(request['claim_id'])
    target = request['binding']
    if (request['delegated_by'] != brain_trust.OPERATOR_ACTOR
            or action.digest != request['action_digest'] or action.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or claim.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or action.payload.get('kind') != 'operator_brain.action' or action.payload.get('action') != 'land'
            or action.payload.get('standing_intent_id') != request['goal_id']
            or claim.payload.get('kind') != 'operator_brain.effect_claimed' or claim.payload.get('action') != 'land'
            or action.payload.get('target', {}).get('mission_id') != target['mission_id']
            or action.payload.get('landing_binding') != {**{key: target[key] for key in ('mission_id', 'mission_version')},
                                                       'world_digest': request['world_digest']}
            or any(claim.payload.get(key) != target[key]
                   for key in ('mission_id', 'mission_version'))
            or request['world_digest'] != claim.payload.get('world_digest')
            or action.payload.get('goal_delegation') != claim.payload.get('goal_delegation')
            or action.payload.get('result') != {'job_id': job_id, 'kind': KIND, 'status': 'queued', 'admission_only': True}):
        raise StorageError('storage.landing_request_binding_invalid')
    return action


def require_job(graph, conn, job, request):
    """The native acceptance principal owns the exact immutable admission."""
    facts = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='job.accepted'", (graph.scope.workspace, graph.project, 'job:' + job['id'])).fetchall()
    if (len(facts) != 1 or str(facts[0]['principal_id']) != request['actor']
            or job['kind'] != KIND or job['association_type'] != 'mission'
            or job['association_id'] != request['binding']['mission_id']
            or job['meta'].get('brain_claim_id') != request['claim_id']):
        raise StorageError('storage.landing_request_binding_invalid')
    for node_id in (request['action_event_id'], request['claim_id']):
        row = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND kind='graph.node_created'", (graph.scope.workspace, graph.project, 'node:' + node_id)).fetchone()
        if row is None or row['principal_id'] != facts[0]['principal_id']:
            raise StorageError('storage.landing_request_binding_invalid')
    return _recorded(graph, request, job['id'])


def require_grant(service, value, *, mission_id, target):
    """Rebuild the grant a delegated landing names: an autonomous Autopilot
    grant (owner direction 2026-11-05), else a maintenance grant."""
    from agentos.brain import BRAIN_EPOCH
    if isinstance(value, dict) and value.get('action_class') == brain_trust.CLASS_DEPLOY_ADJACENT:
        mission = service.graph.require(mission_id)
        brain_delegation.require_deploy(service.graph, delegation=value, action='land', mission_id=mission_id,
            repository_identity=service._canonical_repository_identity(brain_delegation._repository(mission)),
            brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)
    else:
        brain_maintenance.require(service, value, mission_id=mission_id, action='land', target=target)


def require_authority(service, request, job_id):
    """Queued work retains its original native principal and current owner authority."""
    from agentos.brain import BRAIN_EPOCH
    from .brain_binding import require_owner
    graph = service.graph
    if request['actor'] != str(graph.scope.principal):
        raise StorageError('storage.landing_principal_changed')
    action = _recorded(graph, request, job_id)
    with graph.database.transaction(graph.scope) as conn:
        require_owner(conn, graph.scope, graph.project)
        from .landing_continuation import require_limits
        require_limits(conn, graph.scope, graph.project, job_id)
    goal = graph.require(request['goal_id'])
    if (goal.digest != request['goal_digest'] or not brain_delegation._active_goal(
            graph, goal, brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)):
        raise StorageError('storage.landing_goal_inactive')
    value = action.payload.get('goal_delegation')
    if value is not None:
        require_grant(service, value, mission_id=request['binding']['mission_id'],
                      target=action.payload['target'])
    else:
        decision = graph.require(str(action.payload.get('authorization_id') or ''))
        answers = [node for _, node in graph.neighbors(decision.id, edge_type='answers', direction='in')
                   if node.type == 'Answer']
        if (len(answers) != 1 or not brain_trust.owner_authorization(answers[0])
                or not brain_trust.action_has_valid_authorization(graph, action,
                    owner_actors=[answers[0].provenance.get('creator')])):
            raise StorageError('storage.landing_owner_authorization_required')
    if capture(service, request['binding']['mission_id'], request['binding']['mission_version']) != request['binding']:
        raise StorageError('storage.landing_candidate_changed')
    return action


def require_effect(service, delivery):
    """The existing delivery executor calls this again at its provider boundaries."""
    attempt = service.graph._planning_attempt
    if attempt is None:
        return
    with service.graph.database.read_snapshot(service.graph.scope) as conn:
        row = conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (service.graph.scope.workspace, service.graph.project, attempt.job_id)).fetchone()
        if row and row['kind'] == KIND:
            require_job(service.graph, conn, row, attempt.blobs.read_json(row['request_ref']))
    if row and row['kind'] == KIND:
        request = attempt.blobs.read_json(row['request_ref'])
        if delivery.mission.id != request['binding']['mission_id']:
            raise StorageError('storage.landing_candidate_changed')
        require_authority(service, request, attempt.job_id)


def attempt_origin(graph):
    attempt = graph._planning_attempt
    if attempt is None:
        return {}
    with graph.database.read_snapshot(graph.scope) as conn:
        row = conn.execute('SELECT kind FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (graph.scope.workspace, graph.project, attempt.job_id)).fetchone()
    return {'landing_job_id': attempt.job_id} if row and row['kind'] == KIND else {}


def _attempt_from_job(tx, fact, job_id):
    answers = related(tx, fact['decision_id'], 'answers', 'in')
    return bool(len(answers) == 1 and answers[0].type == 'Answer'
        and answers[0].provenance.get('creator') == brain_trust.OPERATOR_ACTOR
        and answers[0].payload.get('delivery_attempt') == fact['attempt_id']
        and answers[0].payload.get('landing_job_id') == job_id)


def _history(tx, request, *, through=None):
    """Only native attempt facts after this admission can describe its delivery."""
    position = attempts.created_at(tx, request['action_event_id'])
    rows = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND position>%s AND (%s::bigint IS NULL OR position<=%s) "
        "AND kind='delivery.attempt_changed' ORDER BY version",
        (tx.scope.workspace, tx.project, 'delivery-attempt:' + request['binding']['mission_id'], position, through, through)).fetchall()
    return [json.loads(bytes(row['body']))['payload'] for row in rows]


def no_effect(tx, request, *, through=None):
    """No issued right, or an exact existing receipt proving provider refusal."""
    history = _history(tx, request, through=through)
    if not any(row['phase'] == 'issued' for row in history):
        return True
    current = history[-1]
    if current['phase'] != 'aborted' or not current.get('observation_id'):
        return False
    proof = tx.require(current['observation_id'])
    return bool(proof.type == 'Receipt' and proof.payload.get('effect') == 'delivery_preflight_refused'
        and proof.payload.get('provider_mutation_invoked') is False
        and proof.payload.get('attempt_id') == current['attempt_id']
        and proof.payload.get('gate_id') == current['gate_id']
        and proof.payload.get('run') == request['binding']['run_id']
        and proof.payload.get('candidate') == request['binding']['reviewed_head']
        and [node.id for node in related(tx, proof.id, 'receipt_of')] == [request['binding']['pr_id']]
        and all(row['attempt_id'] == current['attempt_id'] for row in history if row['phase'] == 'issued'))


def completed(tx, request):
    expected = request['binding']
    mission, run, pr = binding(tx, expected['run_id'])
    if (mission.id != expected['mission_id'] or run.digest != expected['run_digest']
            or pr.id != expected['pr_id'] or pr.digest != expected['pr_digest']):
        raise StorageError('storage.landing_candidate_changed')
    row = tx.conn.execute('SELECT state,run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s',
        (tx.scope.workspace, tx.project, mission.id)).fetchone()
    if row['state'] != 'MERGED' or row['run_id'] != run.id:
        return None
    receipts = [node for node in related(tx, pr.id, 'receipt_of', 'in') if node.type == 'Receipt'
        and node.payload.get('effect') == 'merge' and node.payload.get('run') == run.id
        and attempts.created_at(tx, node.id) > attempts.created_at(tx, request['action_event_id'])]
    if len(receipts) != 1:
        raise StorageError('storage.landing_completion_unproven')
    receipt = receipts[0]
    receipt_detail(tx, receipt, pr, closed=False)
    if receipt.payload.get('head_commit') != expected['reviewed_head']:
        raise StorageError('storage.landing_completion_unproven')
    action = tx.require(request['action_event_id'])
    job_id = action.payload['result']['job_id']
    facts = _history(tx, request)
    if not any(fact['phase'] == 'merged' and fact['receipt_id'] == receipt.id
               and _attempt_from_job(tx, fact, job_id) for fact in facts):
        raise StorageError('storage.landing_completion_unproven')
    return {'status': 'merged', 'merged': True, 'sha': receipt.payload['sha'],
            'receipt_id': receipt.id, 'mission_id': mission.id, 'binding': expected}


def execute(service, graph, request, job_id, _stream):
    from .service_launch import bound_service, close_bound_service
    native = service._native_reconcile.__self__
    bound = bound_service(service, native, graph, executor=service.executor)
    try:
        try:
            with graph.database.read_snapshot(graph.scope) as conn:
                job = conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
                    (graph.scope.workspace, graph.project, job_id)).fetchone()
                require_job(graph, conn, job, request)
            action = require_authority(bound, request, job_id)
        except (StorageError, ServiceError, brain_delegation.DelegationError) as error:
            return {'status': 'not_merged', 'merged': False, 'no_effect': True,
                    'reason': str(getattr(error, 'code', error)), 'binding': request['binding']}
        # Only a maintenance grant rides into the merge; an autonomous Autopilot
        # grant was rechecked above, like an owner-authorized landing.
        maintenance = action.payload.get('goal_delegation')
        result = bound.merge_delivered(request['binding']['mission_id'], delegated_by=request['delegated_by'],
            automatic=False, wait=False,
            goal_delegation=maintenance if brain_maintenance.is_binding(maintenance) else None)
        with graph.transaction() as tx:
            terminal = completed(tx, request)
            if terminal is not None:
                return terminal
            if not no_effect(tx, request):
                raise StorageError('storage.landing_outcome_unsettled')
            from .landing_continuation import blocker
            detail = blocker(tx, request, result)
        try:
            require_authority(bound, request, job_id)
            reason = result.get('reason') or 'not_merged'
        except (StorageError, ServiceError, brain_delegation.DelegationError) as error:
            reason = str(getattr(error, 'code', error))
        return {'status': 'not_merged', 'merged': False, 'no_effect': True,
                'reason': reason, 'delivery_result': result, 'binding': request['binding'],
                **({'blocker': detail} if detail else {})}
    finally:
        close_bound_service(bound)


def for_claim(graph, claim_id):
    with graph.database.read_snapshot(graph.scope) as conn:
        rows = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND kind=%s "
            "AND meta->>'brain_claim_id'=%s ORDER BY accepted_at,id LIMIT 2",
            (graph.scope.workspace, graph.project, KIND, claim_id)).fetchall()
    if len(rows) > 1:
        raise StorageError('storage.landing_admission_ambiguous')
    return rows[0] if rows else None


def claim_released(graph, tx, claim, *, correction=False):
    return bool(claim_release_evidence(graph, tx, claim, correction=correction))


def claim_release_evidence(graph, tx, claim, *, correction=False):
    from .project_graph import ProjectGraph
    if not isinstance(graph, ProjectGraph) or claim.payload.get('action') != 'land':
        return None
    job = for_claim(graph, claim.id)
    if not job or job['status'] != 'done' or not job['result_ref'] or graph.blobs is None:
        return None
    request, result = graph.blobs.read_json(job['request_ref']), graph.blobs.read_json(job['result_ref'])
    require_job(graph, tx.conn, job, request)
    stopped = result.get('continuation') or {}
    if (stopped.get('reason') in {'landing.continuation_deadline', 'landing.continuation_budget_exhausted'}
            or result.get('reason') in {'storage.landing_continuation_deadline',
                                       'storage.landing_continuation_budget_exhausted'}):
        return None
    valid = (request['claim_id'] == claim.id and result.get('no_effect') is True
             and result.get('binding') == request['binding'] and no_effect(tx, request, through=job['source_position']))
    if not valid:
        return None
    evidence = {'job_id': job['id'], 'job_version': job['version'],
                'admission_event_id': request['action_event_id'], 'outcome_position': job['source_position']}
    if correction:
        return evidence
    fact = attempts.latest(tx, request['binding']['mission_id'], before_position=job['source_position'])
    if fact is None or result.get('reason') not in {'delivery_attempt_already_recorded', 'delivery_attempt_recorded', 'merge_busy'}:
        return evidence
    from .delivery_recovery_cards import preflight_abort
    body = fact['payload']
    proof = preflight_abort(tx, body['mission_id'], tx.require(body['decision_id']), tx.require(body['pr_id']),
                            before_position=job['source_position'])
    return {**evidence, **proof} if proof else None


def completed_mission(graph, event):
    """An accepted job is not a completed Goal effect, even if a predecessor merged."""
    result = event.payload.get('result') or {}
    job_id = result.get('job_id')
    with graph.database.read_snapshot(graph.scope) as conn:
        row = conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (graph.scope.workspace, graph.project, job_id)).fetchone()
    if not row or row['kind'] != KIND or row['status'] != 'done' or not row['result_ref']:
        return None
    request = graph.blobs.read_json(row['request_ref'])
    with graph.database.read_snapshot(graph.scope) as conn:
        require_job(graph, conn, row, request)
    if request['action_event_id'] != event.id:
        return None
    value = graph.blobs.read_json(row['result_ref'])
    if value.get('merged') is not True:
        return None
    with graph.database.read_snapshot(graph.scope) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        proof = completed(tx, request)
    return request['binding']['mission_id'] if proof is not None and value == proof else None


def non_effect_admission(graph, event):
    """Retain history, but a proved no-effect admission is not a Goal effect."""
    payload = event.payload
    if payload.get('action') != 'land' or (payload.get('result') or {}).get('admission_only') is not True:
        return False
    with graph.database.read_snapshot(graph.scope) as conn:
        job = conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (graph.scope.workspace, graph.project, payload['result']['job_id'])).fetchone()
        if not job or job['kind'] != KIND or job['status'] != 'done' or not job['result_ref']:
            return False
        request, result = graph.blobs.read_json(job['request_ref']), graph.blobs.read_json(job['result_ref'])
        require_job(graph, conn, job, request)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        return bool(request['action_event_id'] == event.id and result.get('no_effect') is True
            and result.get('merged') is False and result.get('binding') == request['binding']
            and no_effect(tx, request, through=job['source_position']))


def reconcile(jobs, job_id, *, expected_version, automatic=False):
    """Settle a fenced landing job from native facts; never invoke delivery."""
    from psycopg.types.json import Jsonb
    from .commands import execute as command
    from .job_history import record
    from .planning_reconciliation import _job_authority
    graph = jobs.graph
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError('storage.invalid_job_version')
    def mutate(conn):
        row = conn.execute('SELECT j.*,a.error_code FROM job_current j JOIN job_attempts a ON '
            'a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
            'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
            (graph.scope.workspace, graph.project, job_id)).fetchone()
        if (not row or row['kind'] != KIND or row['version'] != expected_version or row['status'] != 'error'
                or row['error_code'] != 'worker_outcome_unknown'):
            raise StorageError('storage.landing_reconciliation_ineligible')
        request = jobs.blobs.read_json(row['request_ref'])
        _job_authority(graph, conn, row, request)
        require_job(graph, conn, row, request)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        result = completed(tx, request)
        if result is None:
            active = attempts.in_progress(tx, request['binding']['mission_id'])
            if not no_effect(tx, request) or active is not None and active['lease_alive']:
                raise StorageError('storage.landing_outcome_unsettled')
            reason = 'landing.reconciled_unissued'
            if automatic:
                try:
                    require_authority(jobs.service, request, job_id)
                except (StorageError, ServiceError, brain_delegation.DelegationError) as error:
                    reason = str(getattr(error, 'code', error))
            result = {'status': 'not_merged', 'merged': False, 'no_effect': True,
                      'reason': reason, 'binding': request['binding']}
        continuation = None
        if automatic:
            from .landing_continuation import prepare
            result, continuation = prepare(conn, graph.scope, graph.project, jobs.blobs, row, result)
        reference = jobs.blobs.put_json(result)
        conn.execute('UPDATE jobs SET current_attempt=current_attempt+1,version=version+1,claim_token=NULL,'
            'lease_until=NULL,result_ref=%s WHERE workspace_id=%s AND id=%s',
            (Jsonb(reference), graph.scope.workspace, job_id))
        conn.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,finished_at,result_ref,retry_reason,retry_kind) "
            "VALUES(%s,%s,%s,%s,'done',clock_timestamp(),%s,'native landing reconciliation','manual')",
            (graph.scope.workspace, job_id, graph.project, row['current_attempt'] + 1, Jsonb(reference)))
        evidence = {'job_id': job_id, 'result': result, 'provider_called': False, 'work_launched': False,
                    'report': 'Recovered the recorded landing outcome from native evidence. No delivery was replayed.'}
        record(conn, graph.scope, graph.project, job_id, 'job.reconciled', evidence)
        from .landing_continuation import enqueue
        enqueue(conn, graph.scope, graph.project, job_id, continuation)
        return evidence
    return command(graph.database, graph.scope, graph.project, 'job.reconcile', f'{job_id}:{expected_version}:' + ('auto' if automatic else 'manual'),
                   {'job_id': job_id, 'expected_version': expected_version, 'automatic': automatic}, mutate)
