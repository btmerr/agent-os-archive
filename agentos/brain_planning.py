"""Goal-bound phase choices and retries of settled native planning jobs."""

from collections.abc import Mapping
from pathlib import Path

from .ids import content_digest

PHASE_FIELDS = ('execution_engine', 'review_engine')
PLANNING_GOAL_PREFIX = '\n\nOwner Goal recorded when planning was requested:\n'
RETRY_CLASS = 'planning_retry'
RETRY_EVENT = 'operator_brain.planning_retry'
RETRY_LIMIT = 2


def phase_values(target):
    return {key: target[key] for key in PHASE_FIELDS if target.get(key) is not None}


def normalize_target(action, target):
    if action != 'plan_queued' or not isinstance(target, dict):
        return target
    return {key: value for key, value in target.items() if key not in PHASE_FIELDS or value is not None}


def is_amendment(proposal):
    """Only the existing typed, exact-head amendment is a conversation effect."""
    from .errors import ServiceError
    from .planning_amendments import validate_request
    target = proposal.get('target') or {}
    if proposal.get('action') != 'reply' or 'amendments' not in target:
        return False
    try:
        validate_request(target['amendments'], target.get('expected_conversation_id'))
    except ServiceError:
        return False
    return True


def requires_mission_claim(proposal, binding):
    """Amendments use the planning head CAS; retain Mission metadata for authority."""
    return bool(binding and proposal.get('action') != 'report_only' and not is_amendment(proposal))


def preserve_choice(proposal, mission):
    """Readiness constrains an approval request, not the model's choice to act."""
    return (not mission or mission.get('state') != 'SPEC_READY'
            or proposal.get('action') not in {'approve', 'gate_spec'})


def _blocked_readiness_correction(graph, conversation):
    """The newest correction on this head, only while it is still blocked."""
    from .storage.node_reads import iter_select
    newest = max(iter_select(graph, 'Event', payload={
        'kind': 'oracle.readiness_correction', 'conversation_id': conversation.id}),
        key=lambda node: node.id, default=None)
    if newest is None or newest.payload.get('accepted') is not False:
        return None
    reply = str(newest.payload.get('corrective_reply') or '')
    return {
        'event_id': newest.id, 'conversation_id': conversation.id,
        'outcome': newest.payload.get('outcome'),
        'blocking_check_ids': newest.payload.get('blocking_check_ids'),
        'corrective_reply': reply[:4000], 'corrective_reply_truncated': len(reply) > 4000,
        'next_action': 'The readiness correction is still blocked after its corrective reply. '
                       'Send the corrective_reply as a reply to this exact conversation_id, '
                       'or report_only if the blocking checks need the owner.',
    }


def conversation_projection(graph, row):
    """Expose a current planner response even when it is not an interview batch."""
    from .intent_trace import resolve_planning_conversation
    mission = graph.get(str(row.get('mission_id') or ''))
    conversation = resolve_planning_conversation(graph, mission) if mission is not None else None
    view = {'conversation_id': conversation.id if conversation else row.get('conversation_id')}
    correction = _blocked_readiness_correction(graph, conversation) if conversation is not None else None
    if correction:
        view['readiness_correction'] = correction
    if conversation is None or conversation.id == row.get('conversation_id'):
        return view
    latest = next((turn for turn in reversed(conversation.payload.get('turns') or [])
                   if turn.get('role') == 'oracle' and turn.get('kind') != 'sense'), {})
    from .planning_amendments import CONTINUATION_KIND
    recorded = graph.produced_events(conversation.id, kind=CONTINUATION_KIND)
    continuation = recorded[-1].payload if recorded else None
    if continuation:
        latest = {'kind': 'message', 'text': continuation['message']}
    if latest.get('kind') != 'message' or not latest.get('text'):
        return view
    message = str(latest['text'])
    view['planning_continuation'] = {
        'conversation_id': conversation.id, 'conversation_digest': conversation.digest,
        'source_mission_id': mission.id, 'message': message[:4000],
        'message_truncated': len(message) > 4000,
        **({'readiness': continuation['readiness']} if continuation else {}),
        'phase_controls': {field: (conversation.payload.get('engine_mix') or {}).get(phase)
                           for field, phase in (('execution_engine', 'execution'), ('review_engine', 'review'))},
        'next_action': 'Inspect the current planner response and choose a reply or a typed amendment. '
                       'An amendment must echo this exact conversation_id as expected_conversation_id. '
                       'Continue this conversation with a reply in actions; use report_only for the retained Mission. '
                       'The prior Mission action remains recorded; do not replay it.',
    }
    return view


def prepare_plan(brain, target):
    """Read structured owner pins; never turn free text into authority."""
    from .brain import BrainError
    idea = brain.graph.require(target['idea_id'])
    pins = dict(idea.payload.get('planning_controls') or {})
    mix = idea.payload.get('engine_mix') or {}
    for key, phase in (('execution_engine', 'execution'), ('review_engine', 'review')):
        if mix.get(phase + '_mode') == 'explicit':
            pins[key] = mix.get(phase)
        pinned = pins.get(key)
        if pinned and pinned != 'auto':
            if target.get(key, pinned) != pinned:
                raise BrainError('brain.planning_owner_control_conflict', key)
            target[key] = pinned
    controls = phase_values(target)
    if controls:
        brain.service.check_engine_mix(engine=target['engine'], **controls)
    return controls


def plan(brain, target):
    from . import brain_delegation
    controls = prepare_plan(brain, target)
    goal = brain._active_intent_node()
    planning = {'planning_goal': PLANNING_GOAL_PREFIX + str(goal.payload['statement'])} if goal is not None else {}
    brain_delegation.clear_dependency_unmet_streak(brain.graph, target['idea_id'])
    if brain.jobs is None:
        return brain.service.plan_queued_idea(target['idea_id'], target['engine'], actor=brain.actor, **controls, **planning)
    root = getattr(brain.service, 'state_root', None)
    request = {'idea_id': target['idea_id'], 'engine': target['engine'],
               'execution_engine': None, 'review_engine': None, 'role': None,
               'actor': brain.actor, **controls, **planning}
    identity = brain.jobs.submit(kind='plan_queued_idea', request=request,
        meta={'idea_id': target['idea_id'], 'engine': target['engine'],
              'actor': brain.actor, 'source_kind': 'operator_brain'},
        stream_dir=Path(root) / 'oracle-streams' if root else None)
    return {'job_id': identity, 'status': 'queued'}


def _retry_count(graph, goal_id, job_id, actor, before=None):
    from .storage.node_reads import iter_select
    return sum(1 for _ in iter_select(graph, 'Event', payload={
        'kind': RETRY_EVENT, 'standing_intent_id': goal_id, 'job_id': job_id},
        provenance={'creator': actor}, before=before))


def retry_context(brain, proposal):
    if proposal.get('action') != 'retry_planning':
        return {}
    from .brain import BrainError
    from .brain_tools import planning_target
    from .oracle.jobs import PERMANENTLY_INVALID_ERRORS
    from .storage.planning_failures import REFUSAL_CODES, CODE
    from .storage.service_jobs import ServiceJobs
    if not isinstance(brain.jobs, ServiceJobs):
        raise BrainError('brain.planning_retry_native_required')
    target = proposal['target']
    job = planning_target(brain, target)
    code = (job.get('error') or {}).get('code')
    if (job.get('status') != 'error' or not job.get('finished_at')
            or job.get('reconciliation_required') or code in PERMANENTLY_INVALID_ERRORS
            or code not in {*REFUSAL_CODES, CODE}
            or job.get('kind') not in {'reply', 'plan_queued_idea', 'new_idea', 'planning'}):
        raise BrainError('brain.planning_retry_unsettled_or_ineligible', code)
    goal = brain._active_intent_node()
    consumed = _retry_count(brain.graph, goal.id, target['job_id'], brain.actor)
    if consumed >= RETRY_LIMIT:
        raise BrainError('brain.planning_retry_budget_exhausted', RETRY_LIMIT)
    association = job['association']
    node = brain.graph.require(association['id'])
    from .intent_trace import resolve_conversation_idea
    idea = node if node.type == 'Idea' else resolve_conversation_idea(brain.graph, node)
    if idea is None or not brain._node_in_repository(idea):
        raise BrainError('brain.target_outside_goal', target['job_id'])
    from .storage.brain_planning import conversation_mission_ids
    missions = conversation_mission_ids(brain.graph, {node.id}) if node.type == 'Conversation' else set()
    return {'planning_retry': {'job_id': target['job_id'], 'job_version': job['version'],
        'attempt': job['attempt'], 'request_digest': content_digest(job['request']),
        'error_code': code, 'association': association, 'idea_id': idea.id,
        'associated_missions': sorted(missions),
        'idea_digest': idea.digest, 'goal_id': goal.id,
        'attempts_consumed': consumed, 'budget_limit': RETRY_LIMIT}}


def _retry_covered(graph, payload, evidence, idea, *, actor, owner, before=None):
    from . import brain_delegation as grants
    if grants._granted_ideas(graph, payload, grants._idea_family_ids(graph, idea),
            actor=actor, owner=owner, before_id=before):
        return True
    from .storage.brain_planning import conversation_mission_ids
    association = evidence['association']
    if association.get('type') != 'conversation':
        return False
    related = conversation_mission_ids(graph, {association['id']})
    return bool(related & set(evidence.get('associated_missions') or []) & grants._stored_ids(payload, 'mission_ids'))


def require_retry_grant(graph, binding, evidence, *, identity, epoch, actor):
    from . import brain_delegation as grants
    from .brain_trust import named_enforcement_paths
    decision, payload, goal_id, answer = grants._require_grant(graph, binding,
        action_class=RETRY_CLASS, repository_identity=identity, brain_epoch=epoch, actor=actor)
    idea = graph.get(evidence['idea_id'])
    if (goal_id != evidence['goal_id'] or idea is None or idea.digest != evidence['idea_digest']
            or payload.get('planning_retry_limit') != RETRY_LIMIT
            or not _retry_covered(graph, payload, evidence, idea, actor=actor, owner=grants._answer_owner(answer))
            or named_enforcement_paths(idea.payload)):
        raise grants.DelegationError('brain.delegation.planning_retry_outside_scope')
    expected = {**grants._grant_head(decision, answer, identity), **evidence, 'action_class': RETRY_CLASS}
    if dict(binding) != expected:
        raise grants.DelegationError('brain.delegation.binding_stale')
    return expected


def active_retry_grant(graph, context, *, identity, epoch, actor):
    from . import brain_delegation as grants
    evidence = context.get('planning_retry')
    if not isinstance(evidence, Mapping):
        return None
    for decision in grants._grant_decisions(graph, actor=actor, repository_identity=identity):
        answer = grants._owner_answer(graph, decision, actor=actor)
        candidate = {**grants._grant_head(decision, answer, identity), **evidence, 'action_class': RETRY_CLASS}
        try:
            return require_retry_grant(graph, candidate, evidence, identity=identity, epoch=epoch, actor=actor)
        except grants.DelegationError:
            continue
    return None


def retry(brain, target, grant):
    """Prepare the retry in a read snapshot; recheck and write in a short transaction.

    Preconditions rechecked inside the write transaction, in order:
    1. The goal's authority is unchanged (``brain._authority_refusal``).
    2. The repository identity resolved before the lock still holds: the
       git configuration it read is unchanged (``repository_identity_moved``).
       Resolution may start git on its probe thread, so it never runs here.
    3. The grant still covers this retry: its Decision, single owner
       answer, goal digest and scope (``require_retry_grant``). An answer
       that invalidates the grant during preparation refuses here.
    4. The job still has the version and attempt the snapshot read; the
       job store's own compare-and-swap then refuses a concurrent retry.
    The journal head is not a precondition: unrelated heartbeats advance it.
    """
    from . import brain_delegation as grants
    from .brain import BRAIN_EPOCH, BrainError
    with brain.graph.database.transaction(brain.graph.scope, snapshot=True):
        evidence = retry_context(brain, {'action': 'retry_planning', 'target': target})['planning_retry']
    captured = (grants.captured_repository_identity(brain.repo_root,
        alias_map_path=getattr(brain.service, '_repository_alias_map_path', None))
        if isinstance(grant, Mapping) else None)
    # The job store reads inside a repeatable snapshot, so the short write
    # transaction opens one too; the snapshot and the lock now start together.
    with brain.graph.database.transaction(brain.graph.scope, snapshot=True), brain.graph.transaction():
        refusal = brain._authority_refusal(evidence['goal_id'])
        if refusal is not None:
            raise BrainError('brain.planning_retry_goal_inactive')
        if captured is not None:
            moved = grants.repository_identity_moved(captured)
            if moved:
                raise grants.DelegationError('brain.delegation.repository_identity_moved', moved[:20])
            require_retry_grant(brain.graph, grant, evidence,
                identity=captured['identity'], epoch=BRAIN_EPOCH, actor=brain.actor)
        current = brain.jobs.get(target['job_id'])
        if current is None or (current['version'], current['attempt']) != (evidence['job_version'], evidence['attempt']):
            raise BrainError('brain.planning_job_stale', target['job_id'])
        job = brain.jobs.retry(target['job_id'], expected_version=target['expected_version'], launch=False)
        if job is None or job['status'] != 'queued' or job['attempt'] != evidence['attempt'] + 1:
            raise BrainError('brain.planning_retry_not_queued')
        recorded = brain._event(RETRY_EVENT, {**evidence, 'standing_intent_id': evidence['goal_id'],
            'next_attempt': job['attempt'], 'next_version': job['version']}, evidence['association']['id'])
    brain.jobs.launch(target['job_id'])
    return {'job_id': target['job_id'], 'status': 'queued', 'attempt': job['attempt'],
            'retry_record_id': recorded.id, 'attempts_consumed': evidence['attempts_consumed'] + 1}


def audit_retry(graph, action, binding, target, grant_payload, *, actor, owner):
    from . import brain_delegation as grants
    result = action.payload.get('result') or {}
    record = graph.get(str(result.get('retry_record_id') or ''))
    idea = graph.get(str(binding.get('idea_id') or ''))
    if (record is None or record.provenance.get('creator') != actor or record.id >= action.id
            or record.payload.get('kind') != RETRY_EVENT or idea is None
            or idea.digest != binding.get('idea_digest')):
        return False
    evidence = record.payload
    return bool(target.get('job_id') == binding.get('job_id') == evidence.get('job_id')
        and target.get('expected_version') == binding.get('job_version') == evidence.get('job_version')
        and evidence.get('request_digest') == binding.get('request_digest')
        and evidence.get('standing_intent_id') == binding.get('goal_id')
        and evidence.get('next_attempt') == evidence.get('attempt', -1) + 1 == result.get('attempt')
        and evidence.get('attempts_consumed') == _retry_count(graph, binding['goal_id'], binding['job_id'], actor, before=record.id)
        and evidence.get('attempts_consumed', RETRY_LIMIT) < RETRY_LIMIT
        and _retry_covered(graph, grant_payload, evidence, idea, actor=actor, owner=owner, before=action.id))


def result_mission_id(graph, event):
    """Resolve the native job's settled result without treating a retry as delivery."""
    from .storage.job_views import JobViews
    result = event.payload.get('result') or {}
    binding = event.payload.get('goal_delegation') or {}
    identity = result.get('job_id')
    if not identity or identity != binding.get('job_id'):
        return None
    job = JobViews(graph, graph.blobs).read(identity)
    if (job is None or job.get('status') != 'done'
            or job.get('kind') not in {'reply', 'plan_queued_idea', 'new_idea', 'planning'}
            or content_digest(job.get('request')) != binding.get('request_digest')):
        return None
    settled = job.get('result') or {}
    # A clarifying reply is progress, not its ancestor's completed proposal.
    identity = settled.get('mission_id')
    return identity if isinstance(identity, str) and identity else None
