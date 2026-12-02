"""Admit resident Brain land requests without waiting for the release gate."""

import secrets

from .storage import landing_jobs
from .storage.database import StorageError
from .storage.service_jobs import ServiceJobs


def available(brain, action):
    return action == 'land' and isinstance(brain.jobs, ServiceJobs)


def action_report(action, target, proposal, result):
    from .brain_autopilot import effect_report
    if action == 'land' and isinstance(result, dict) and not result.get('merged'):
        return f"Land did not merge: {result.get('reason') or 'unmerged'}."
    return (target['message'] if action == 'report_only' else proposal.get('message')
            or effect_report(result) or f"{action.replace('_', ' ').capitalize()} completed successfully.")


def _handle(jobs, job_id, event_id, mission_id):
    job = jobs.get(job_id)
    status = job['status'] if job else 'queued'
    report = (f'Landing request {job_id} is {status}. Inspect its recorded result; acceptance is not a merge.'
              if status in {'done', 'error'} else
              f'Landing request {job_id} is {status}; the merge outcome is pending. Continue safe disjoint work.')
    return {'status': 'acted', 'action': 'land', 'event_id': event_id, 'mission_id': mission_id,
            'report': report, 'result': {'job_id': job_id, 'kind': landing_jobs.KIND,
                                       'status': status, 'admission_only': True}}


def _admit(brain, jobs, tx, proposal, source, authorization_id, trust, binding, goal_id):
    event_binding = binding
    binding = admission_binding(brain, proposal, source, trust, binding)
    goal = brain.graph.require(goal_id)
    claim = brain.service.claim_operator_brain_action(mission_id=proposal['target']['mission_id'],
        mission_version=binding['mission_version'], world_digest=binding['world_digest'],
        action='land', actor=brain.actor, goal_delegation=trust.get('goal_delegation'))
    if claim.get('effect') is not True:
        prior = landing_jobs.for_claim(brain.graph, claim.get('claim_id', ''))
        if prior is not None:
            request = jobs.blobs.read_json(prior['request_ref'])
            landing_jobs.require_job(brain.graph, tx.conn, prior, request)
            return prior['id'], request['action_event_id'], None
        event = brain._event('operator_brain.action', {'action': 'land', 'target': proposal['target'],
            'status': 'non_effect', 'outcome': claim['status'], 'result': claim,
            'standing_intent_id': goal_id, **trust, **binding,
            # The refusal settles the authorization; without it every Brain
            # step re-ran the same stale land (41 times on 2026-10-31).
            **({'authorization_id': authorization_id} if authorization_id else {}),
            'report': 'Landing admission was refused by the existing Mission claim.'}, source)
        return None, None, {'status': claim['status'], 'action': 'land', 'event_id': event.id,
                'result': claim, 'report': event.payload['report']}
    captured = landing_jobs.capture(brain.service, binding['mission_id'], binding['mission_version'])
    active = landing_jobs.attempts.in_progress(tx, binding['mission_id'])
    if active is not None and (active['phase'] == 'issued' or active['lease_alive']):
        raise StorageError('storage.delivery_outcome_unsettled')
    job_id = secrets.token_hex(12)
    accepted = {'job_id': job_id, 'kind': landing_jobs.KIND, 'status': 'queued', 'admission_only': True}
    event = brain._event('operator_brain.action', {'repo_root': brain.repo_root, 'action': 'land',
        'target': proposal['target'], 'status': 'success', 'outcome': 'admitted', 'result': accepted,
        'standing_intent_id': goal_id, **trust, **event_binding, 'landing_binding': binding,
        **({'authorization_id': authorization_id} if authorization_id else {}),
        'report': f'Landing request {job_id} accepted; merge outcome pending.'}, source)
    tx.put_edge(event.id, captured['mission_id'], 'derived_from')
    request = {'actor': str(brain.graph.scope.principal), 'delegated_by': brain.actor,
        'binding': captured, 'goal_id': goal.id, 'goal_digest': goal.digest,
        'claim_id': claim['claim_id'], 'action_event_id': event.id, 'action_digest': event.digest,
        'world_digest': binding['world_digest']}
    landing_jobs.require_authority(brain.service, request, job_id)
    jobs.store.accept_locked(tx.conn, tx.scope, tx.project, job_id=job_id, kind=landing_jobs.KIND,
        request=request, meta={'actor': request['actor'], 'source_kind': 'operator_brain',
                              'brain_claim_id': claim['claim_id']})
    return job_id, event.id, None


def admission_binding(brain, proposal, source, trust, binding):
    """Conversation actions keep their exact approval fields and observed grant."""
    mission_id = proposal['target']['mission_id']
    granted = trust.get('goal_delegation') or {}
    source_node = brain.graph.require(source)
    version = binding.get('mission_version') or granted.get('mission_version') or brain.service.operator_mission_version(mission_id)
    digest = (binding.get('world_digest') or granted.get('world_digest')
              or source_node.payload.get('state_digest') or source_node.payload.get('world_digest'))
    if not isinstance(digest, str) or not digest or binding.get('mission_id', mission_id) != mission_id:
        raise StorageError('storage.landing_observation_required')
    return {'mission_id': mission_id, 'mission_version': version, 'world_digest': digest}


def execute(brain, proposal, *, source, authorization_id, trust, binding, goal_id):
    """Claim, admission Event and immutable Job request commit together."""
    jobs = brain.jobs
    try:
        if jobs.service is not brain.service or jobs.graph is not brain.graph:
            raise StorageError('storage.landing_registry_binding_mismatch')
        with jobs._launch_lock:
            if jobs._closed:
                raise StorageError('storage.landing_registry_closed')
            with brain.graph.transaction() as tx:
                job_id, event_id, refused = _admit(brain, jobs, tx, proposal, source,
                    authorization_id, trust, binding, goal_id)
        if refused is not None:
            return refused
        # Admission is durable before a worker starts. Failed launch leaves the
        # same accepted handle available to startup reconciliation or a caller.
        try:
            jobs.launch(job_id)
        except Exception:
            pass
        return _handle(jobs, job_id, event_id, proposal['target']['mission_id'])
    except Exception as error:
        return brain._record_action_failure(proposal=proposal, error=error, source=source, goal_id=goal_id,
            authorization_id=authorization_id, trust_provenance=trust, binding=binding)


def projection(brain, jobs):
    """Expose semantic landing state separately from volatile planning leases."""
    ordinary, landings = [], []
    intent = brain._active_intent_node() if brain.role == 'operator' else brain._intent_node()
    for job in jobs:
        if job.get('kind') != landing_jobs.KIND:
            ordinary.append(job)
        elif intent is not None and brain._node_in_goal_scope((job.get('association') or {}).get('id'), intent):
            landings.append({key: job.get(key) for key in ('job_id', 'kind', 'status', 'association',
                                                         'error', 'reconciliation_required',
                                                         'follow_through', 'outcome')})
            landings[-1]['inspection'] = {'sense': 'planning_job', 'args': {'job_id': job['job_id']}}
    return ordinary, landings


def _inspection(identity, *, sense='node_detail'):
    return {'sense': sense, 'args': {'job_id' if sense == 'planning_job' else 'node_id': identity}}


def _claim_observation(graph, tx, claim, conversation_id):
    from .brain_delegation import refused_without_effect, reply_claim_consumed, settled_land_evidence
    if refused_without_effect(graph, claim):
        # As at dispatch: the service refused it and the Build never moved
        # (2026-11-05: the board still showed such claims blocking).
        return {'claim_id': claim.id, 'action': claim.payload.get('action'), 'blocks': [],
                'released': 'refused_without_effect', 'inspection': _inspection(claim.id)}
    reply = settled_land_evidence(graph, tx, claim, 'reply', conversation_id=conversation_id)
    land = settled_land_evidence(graph, tx, claim, 'land')
    evidence = reply or land
    # As at dispatch: a reply that reached its planner, who answered on a
    # newer head, no longer fences the next reply (2026-11-06).
    answered = reply_claim_consumed(claim, 'reply', graph.get(conversation_id) if conversation_id else None)
    result = {'claim_id': claim.id, 'action': claim.payload.get('action'),
              'blocks': [name for name, proof in (('reply', reply or answered), ('land', land)) if not proof],
              'inspection': _inspection(claim.id)}
    if answered:
        result['released_for_reply'] = 'planner_answered'
    if evidence:
        result['settlement'] = {**evidence, 'inspection': [
            *[_inspection(evidence[key]) for key in ('outcome_event_id', 'admission_event_id', 'gate_id') if evidence.get(key)],
            *([_inspection(evidence['job_id'], sense='planning_job')] if evidence.get('job_id') else [])]}
    return result


def _assessment(brain, tx, row):
    from itertools import islice
    from .intent_trace import resolve_planning_conversation
    from .storage.node_reads import iter_select
    graph = brain.graph
    version = brain.service.operator_mission_version(row['mission_id'])
    conversation = resolve_planning_conversation(graph, graph.require(row['mission_id']))
    identity = conversation.id if conversation is not None else None
    result = {'mission_version': version, 'conversation_id': identity,
        'meaning': 'Observed operational claims only, not authorization or an instruction. '
                   'Goal, grant, current Conversation, scope and action checks still run at dispatch.'}
    active = landing_jobs.attempts.in_progress(tx, row['mission_id'])
    if active is not None and (active['phase'] == 'issued' or active['lease_alive']):
        result.update(delivery_in_flight=True,
                      delivery_in_flight_meaning='Land is refused until the delivery attempt settles.')
    if version != row['version'] or identity != row.get('conversation_id'):
        return {**result, 'status': 'board_changed', 'claims': []}
    claims = list(islice((claim for claim in iter_select(graph, 'Event', payload={
        'kind': 'operator_brain.effect_claimed', 'mission_id': row['mission_id'], 'mission_version': version},
        newest_first=False) if claim.payload.get('action') != 'report_only'), 33))
    if len(claims) > 32:
        return {**result, 'status': 'incomplete', 'reason': 'More than 32 operational claims; no clearance inferred.'}
    entries = [_claim_observation(graph, tx, claim, identity) for claim in claims]
    return {**result, 'status': 'observed', 'claims': entries,
        **{action: {'status': ('conversation_unavailable' if action == 'reply' and identity is None else
                   'blocked_by_claims' if any(action in item['blocks'] for item in entries) else
                   'not_blocked_by_claims'),
                   'blocking_claim_ids': [item['claim_id'] for item in entries if action in item['blocks']]}
           for action in ('reply', 'land')}}


def assess_claims(brain, board):
    """Read current scoped Mission claims through the actual dispatch predicates."""
    from .graph import GraphError
    from .storage.graph import GraphStore
    if brain.role != 'operator':
        return
    graph = brain.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        for row in board.get('missions', []):
            try:
                row['observed_claim_assessment'] = _assessment(brain, tx, row)
            except (StorageError, GraphError) as error:
                row['observed_claim_assessment'] = {'status': 'unavailable',
                    'reason': str(getattr(error, 'code', error)), 'meaning': 'No claim clearance inferred.'}


def observed_world(brain, board):
    """Bind the final scoped claim observation into the normal world digest."""
    from .brain import _digest
    assess_claims(brain, board)
    return board, _digest(board)
