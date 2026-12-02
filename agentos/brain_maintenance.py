"""Explicit owner authority for bounded controller repairs and reviewed landing.

This grant changes who may request existing operations, never their proof or
runtime authority. Ordinary Goal delegations keep their original exclusions.
"""

from collections.abc import Mapping
from copy import deepcopy
from pathlib import PurePosixPath
import re

from . import brain_delegation as delegation, brain_trust
from .mission import mission_digest, default_authority_envelope
from .mission_contract import mission_contract
from .ids import content_digest
from .graph import GraphError
from .errors import ServiceError
from .storage.node_reads import select

KIND = 'operator_brain.maintenance_delegation'
REVOKED = 'operator_brain.maintenance_revoked'
SCHEMA = 'agentos.goal-maintenance.v1'
ACTION_CLASS = 'scoped_maintenance'
ACTIONS = ('approve', 'gate_spec', 'start_run', 'reply', 'retry_run', 'retry_pipeline', 'land')


def _refuse(code, detail=None):
    raise delegation.DelegationError('brain.maintenance.' + code, detail)


def _exact_paths(mission):
    paths = list(mission_contract(mission.payload).writable_paths)
    if not paths or any(not isinstance(path, str) or not path or '\\' in path
            or PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts
            or '.git' in PurePosixPath(path).parts or any(char in path for char in '*?[')
            for path in paths):
        _refuse('exact_paths_required')
    return sorted(set(paths))


def _scope(mission, *, validate_runtime=True):
    contract = mission_contract(mission.payload)
    if validate_runtime and (any(mission.payload.get(key) is not None for key in
            ('authority_exception', 'authority_envelope_exception', 'repository_constraint_overrides', 'structure_growth_budget'))
            or mission.payload.get('network') is True
            or mission.payload.get('authority_envelope') not in (None, default_authority_envelope(dict(mission.payload)))):
        _refuse('runtime_exception_forbidden')
    return {'mission_id': mission.id, 'mission_digest': mission_digest(dict(mission.payload)),
            'goal': contract.goal, 'writable_paths': _exact_paths(mission),
            'limits': deepcopy(mission.payload['limits'])}


def owner_command(brain, command, target):
    """Called only by the existing authenticated owner conversation control."""
    from .brain import BRAIN_EPOCH
    goal = brain._intent_node() if command == 'revoke-maintenance' else brain._active_intent_node()
    if goal is None:
        _refuse('active_goal_required')
    identifiers = sorted(set(str(target or '').split()))
    if not identifiers or len(identifiers) > 20 or any(
            not re.fullmatch(r'[0-9A-HJKMNP-TV-Z]{26}', value) for value in identifiers):
        _refuse('mission_ids_required')
    with brain.graph.transaction():
        if command == 'revoke-maintenance':
            if len(identifiers) != 1:
                _refuse('one_grant_required')
            decision = brain.graph.require(identifiers[0])
            if decision.payload.get('kind') != KIND or decision.payload.get('goal_id') != goal.id:
                _refuse('grant_out_of_scope')
            event = brain._event(REVOKED, {'decision_id': decision.id,
                'goal_id': goal.id, 'repo_root': brain.repo_root}, decision.id)
            return {'status': 'revoked', 'decision_id': decision.id, 'event_id': event.id}
        from .brain_tools import mission_in_scope
        missions = [brain.graph.require(identity) for identity in identifiers]
        if any(node.type != 'Mission' or not brain._node_in_repository(node)
               or not mission_in_scope(brain, node.id, goal) for node in missions):
            _refuse('mission_out_of_scope')
        payload = {'kind': KIND, 'schema': SCHEMA, 'brain_epoch': BRAIN_EPOCH,
            'agent_role': 'operator', 'goal_id': goal.id, 'standing_intent_id': goal.id,
            'goal_digest': goal.digest, 'repo_root': brain.repo_root,
            'repository_identity': brain._repository_identity(), 'actions': list(ACTIONS),
            'scopes': [_scope(node) for node in missions]}
        existing = select(brain.graph, 'Decision', payload={'kind': KIND, 'goal_id': goal.id},
                          provenance={'creator': brain.actor}, limit=100)
        for node in existing:
            if all(node.payload.get(key) == value for key, value in payload.items()) and not _revoked(brain.graph, node):
                return {'status': delegation.decision_status(brain.graph, node), 'decision_id': node.id}
        details = '\n'.join(f"{row['mission_id']}: {row['goal']}\nPaths: "
            + ', '.join(row['writable_paths']) + f"\nLimits: {row['limits']}" for row in payload['scopes'])
        decision = brain.graph.put_node('Decision', {**payload,
            'title': 'Delegate these Agent OS repairs and reviewed landing?',
            'question': ('Allow Operator to correct, approve, run, make diagnosis-bounded retries, and land '
                'these Mission families while this Goal is active? Successors must stay within each listed '
                'path set, resource limits, and runtime authority. Protected code may be repaired. '
                'Verification, independent review, host proof, release gates, and landing locks remain required. '
                'This does not authorize overrides, credentials, new access, destructive actions, grant changes, '
                'or personal acceptance. Deployment uses the existing release service.\n\n' + details),
            'options': ['authorize', 'reject'],
            'option_labels': {'authorize': 'Delegate these repairs and landing', 'reject': 'Keep current authority'}},
            {'creator': brain.actor})
        brain.graph.put_edge(decision.id, goal.id, 'decides')
    brain.service.notifier.notify(decision)
    return {'status': 'awaiting_human', 'decision_id': decision.id}


def _revoked(graph, decision, before_id=None):
    return bool(select(graph, 'Event', payload={'kind': REVOKED, 'decision_id': decision.id},
                       provenance={'creator': brain_trust.OPERATOR_ACTOR}, before=before_id, limit=1))


def _grant(graph, decision, repository_identity, *, before_id=None):
    from .brain import BRAIN_EPOCH
    if (decision.type != 'Decision' or decision.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or decision.payload.get('kind') != KIND or decision.payload.get('schema') != SCHEMA
            or decision.payload.get('actions') != list(ACTIONS)
            or decision.payload.get('repository_identity') != repository_identity
            or decision.payload.get('brain_epoch') != BRAIN_EPOCH or _revoked(graph, decision, before_id)):
        _refuse('grant_invalid')
    goal = graph.get(str(decision.payload.get('goal_id') or ''))
    active = (delegation._goal_identity(goal, brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)
        and (delegation._goal_active_before(graph, goal, before_id=before_id,
            brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR) if before_id else
            delegation._active_goal(graph, goal, brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)))
    if not active:
        _refuse('goal_inactive')
    if goal.digest != decision.payload.get('goal_digest') or not any(
            node.id == goal.id for _, node in graph.neighbors(decision.id, edge_type='decides')):
        _refuse('goal_binding_invalid')
    answer = delegation._owner_answer(graph, decision, actor=brain_trust.OPERATOR_ACTOR)
    if answer is None or (before_id and (decision.id >= before_id or answer.id >= before_id)):
        _refuse('owner_authorization_required')
    return goal, answer


def _ancestors(graph, mission):
    from .brain_maintenance_lineage import ancestors
    return ancestors(graph, mission)


def _authority(payload):
    authority = deepcopy(payload.get('authority_envelope'))
    if isinstance(authority, dict) and isinstance(authority.get('writable_data'), dict):
        authority['writable_data'].pop('granted', None)
    return {key: payload.get(key) for key in ('network', 'containment_profile', 'authority_exception',
            'authority_envelope_exception', 'repository_constraint_overrides',
            'structure_growth_budget', 'protected_acceptance')} | {'authority_envelope': authority}


def _covered(graph, decision, mission):
    family = _ancestors(graph, mission)
    for scope in decision.payload.get('scopes') or []:
        if scope.get('mission_id') not in family:
            continue
        source = graph.require(scope['mission_id'])
        if _scope(source, validate_runtime=False) != scope:
            _refuse('scope_binding_invalid')
        paths = _exact_paths(mission)
        if not set(paths) <= set(scope['writable_paths']):
            _refuse('paths_exceed_grant')
        limits = mission.payload['limits']
        if set(limits) != set(scope['limits']) or any(type(value) is not int
                or value < (1 if key in {'timeout_seconds', 'max_files', 'max_diff_lines'} else 0)
                or value > scope['limits'][key] for key, value in limits.items()):
            _refuse('limits_exceed_grant')
        if _authority(mission.payload) != _authority(source.payload):
            _refuse('runtime_authority_changed')
        return scope['mission_id']
    _refuse('mission_out_of_scope')


def _mission(service, proposal, context):
    target = proposal.get('target') or {}
    identity = proposal.get('mission_id') or target.get('mission_id') or context.get('mission_id')
    if not identity and proposal.get('action') == 'reply':
        from .planning_amendments import _source_mission
        return _source_mission(service.graph, service.graph.head_of(target['conversation_id']))
    node = service.graph.get(str(identity or ''))
    if node is None or node.type != 'Mission':
        _refuse('mission_required')
    return node


def _retry(service, mission, action, context):
    from .brain_recovery import attempts_consumed
    if service._mission_row(mission.id)['state'] not in delegation.RETRY_STATES:
        _refuse('retry_state_invalid')
    identity = context.get('diagnosis_id') or context.get('recovery_diagnosis_id')
    digest = context.get('diagnosis_digest') or context.get('recovery_diagnosis_digest')
    node = service.graph.get(str(identity or ''))
    proposed = node.payload.get('proposed_action') if node else None
    if (node is None or node.type != 'Event' or node.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or node.payload.get('kind') != delegation.RECOVERY_DIAGNOSIS_KIND
            or node.payload.get('mission_id') != mission.id or node.payload.get('disposition') != action
            or not isinstance(proposed, Mapping) or proposed.get('action') != action
            or not digest or node.payload.get('digest') != digest):
        _refuse('retry_diagnosis_invalid')
    used, limit = attempts_consumed(service.graph, mission.id, action), node.payload.get('budget_limit')
    if type(limit) is not int or limit <= used:
        _refuse('retry_budget_exhausted')
    return {'diagnosis_id': identity, 'diagnosis_digest': digest, 'attempts_consumed': used, 'budget_limit': limit}


def binding(service, decision, mission, action, context, *, world_digest, target=None):
    if action not in ACTIONS or not world_digest:
        _refuse('action_unsupported')
    repository = dict(mission_contract(mission.payload).repository.values)
    identity = service._canonical_repository_identity(repository)
    goal, answer = _grant(service.graph, decision, identity)
    source = _covered(service.graph, decision, mission)
    from . import workflow_profiles
    mode = delegation._mission_workflow_mode(mission)
    if not workflow_profiles.guarded(mode):
        _refuse('guarded_lane_required')
    if action == 'land' and not workflow_profiles.profile(mode).allows_automatic_merge:
        _refuse('owner_merge_required')
    action_class = (brain_trust.CLASS_MISSION_APPROVAL if action in {'approve', 'gate_spec'}
                    else brain_trust.CLASS_RETRY if action in delegation.RETRY_ACTIONS else ACTION_CLASS)
    return {'schema': SCHEMA, 'action_class': action_class,
            'action': action, 'decision_id': decision.id, 'answer_id': answer.id,
            'goal_id': goal.id, 'goal_digest': goal.digest, 'repository_identity': identity,
            'source_mission_id': source, 'mission_id': mission.id,
            'mission_digest': mission_digest(dict(mission.payload)),
            'base_commit': repository.get('base_commit'),
            'mission_version': service.operator_mission_version(mission.id), 'world_digest': world_digest,
            **({'conversation_id': (target or context).get('conversation_id')} if action == 'reply' else {}),
            **({'target_digest': content_digest(target)} if target is not None else
               {'target_digest': context['target_digest']} if context.get('target_digest') else {}),
            **(_retry(service, mission, action, context) if action in delegation.RETRY_ACTIONS else {})}


def active(brain, proposal, context):
    if brain.role != 'operator' or proposal.get('action') not in ACTIONS:
        return None
    world_digest = context.get('observed_world_digest') or proposal.get('world_digest')
    if not isinstance(world_digest, str) or not world_digest:
        return None
    try:
        goal = brain._active_intent_node()
        if goal is None:
            return None
        decisions = select(brain.graph, 'Decision', payload={'kind': KIND, 'goal_id': goal.id},
                           provenance={'creator': brain.actor}, limit=100)
        if not decisions:
            return None
        mission = _mission(brain.service, proposal, context)
        for decision in decisions:
            try:
                value = binding(brain.service, decision, mission, proposal['action'], context,
                    world_digest=world_digest, target=proposal.get('target'))
                if proposal.get('mission_version') not in (None, value['mission_version']):
                    continue
                return value
            except delegation.DelegationError:
                continue
    except (delegation.DelegationError, ServiceError, GraphError, KeyError):
        pass
    return None


def is_binding(value):
    return isinstance(value, Mapping) and value.get('schema') == SCHEMA


def land_kwargs(value):
    return {'goal_delegation': value} if is_binding(value) else {}


def require_landing(service, mission_id, value, *, delegated_by, automatic, fresh_composition_check):
    if value is None:
        return
    if delegated_by != 'operator-brain' or automatic or fresh_composition_check:
        raise ServiceError('brain.maintenance.override_forbidden')
    require(service, value, mission_id=mission_id, action='land')


def observations(brain, goal):
    result = []
    for node in select(brain.graph, 'Decision', payload={'kind': KIND, 'goal_id': goal.id},
                       provenance={'creator': brain.actor}, limit=100):
        try:
            _grant(brain.graph, node, brain._repository_identity())
        except delegation.DelegationError:
            continue
        result.append({'decision_id': node.id, 'actions': list(ACTIONS),
                       'scopes': list(node.payload['scopes'])})
    return result


def require(service, value, *, mission_id, action=None, target=None, expected=None):
    """Rebuild authority at every effect boundary, never trust copied labels."""
    if not is_binding(value):
        _refuse('binding_required')
    if action is not None and value.get('action') != action:
        _refuse('action_mismatch')
    if target is not None and value.get('target_digest') != content_digest(target):
        _refuse('target_changed')
    if expected and any(value.get(key) != observed for key, observed in expected.items()):
        _refuse('binding_stale')
    mission = service.graph.require(mission_id)
    decision = service.graph.require(str(value.get('decision_id') or ''))
    current = binding(service, decision, mission, str(value.get('action') or ''), value,
                      world_digest=str(value.get('world_digest') or ''))
    if dict(value) != current:
        _refuse('binding_stale')
    return current


def classify(brain, proposal, context, classification, provenance):
    grant = active(brain, proposal, context)
    if grant is None:
        return classification, provenance
    classification = brain_trust.Classification(ACTION_CLASS, brain_trust.BAND_NEVER_GRADUATING,
                                               classification.affected_enforcement_paths)
    return classification, {**provenance, 'action_class': ACTION_CLASS,
        'trust_band': classification.band, 'authorization_mode': delegation.AUTHORIZATION_MODE,
        'ask_first': False, 'goal_delegation': grant}


def audit(graph, event, *, owner_actors=None):
    """Audit immutable effect authority at its original time, not today's Goal."""
    payload, actor = event.payload, brain_trust.OPERATOR_ACTOR
    value = payload.get('goal_delegation')
    if (not is_binding(value) or payload.get('authorization_mode') != delegation.AUTHORIZATION_MODE
            or event.provenance.get('creator') != actor or payload.get('action') not in ACTIONS
            or payload.get('action') != value.get('action')
            or value.get('target_digest') != content_digest(payload.get('target'))):
        return False
    try:
        decision = graph.require(value['decision_id'])
        goal, answer = _grant(graph, decision, value['repository_identity'], before_id=event.id)
        mission = graph.require(value['mission_id'])
        source = _covered(graph, decision, mission)
        if (answer.id != value.get('answer_id')
                or owner_actors is not None and answer.provenance.get('creator') not in owner_actors
                or goal.id != payload.get('standing_intent_id') or goal.id != value.get('goal_id')
                or goal.digest != value.get('goal_digest')
                or payload.get('repository_identity') != value['repository_identity']
                or payload.get('mission_id') not in ((None, mission.id) if value['action'] == 'reply' else (mission.id,))
                or source != value.get('source_mission_id')
                or mission_digest(dict(mission.payload)) != value.get('mission_digest')
                or mission_contract(mission.payload).repository.base_commit != value.get('base_commit')):
            return False
        if value['action'] == 'reply':
            conversation_id = (payload.get('target') or {}).get('conversation_id')
            if conversation_id != value.get('conversation_id'):
                return False
            from .intent_trace import resolve_planning_conversation
            planned = resolve_planning_conversation(graph, mission)
            return bool(planned and graph.conversation_root(conversation_id) == graph.conversation_root(planned.id))
        claims = select(graph, 'Event', payload={'kind':'operator_brain.effect_claimed',
            'mission_id':mission.id, 'mission_version':value['mission_version'], 'action':value['action']},
            provenance={'creator':actor}, before=event.id, limit=100)
        return any(node.payload.get('goal_delegation') == value for node in claims)
    except (delegation.DelegationError, GraphError, KeyError, TypeError, ValueError):
        return False


def historical_grants(graph, goal):
    return select(graph, 'Decision', payload={'kind':KIND, 'schema':SCHEMA,
        'goal_id':goal.id, 'goal_digest':goal.digest},
        provenance={'creator':brain_trust.OPERATOR_ACTOR}, limit=100)


def _published_reply_mission_id(graph, event):
    """Match the recorded completed publication; this grants no coverage."""
    value = event.payload.get('goal_delegation') or {}
    result = event.payload.get('result') or {}
    target = event.payload.get('target') or {}
    if (not is_binding(value) or event.payload.get('action') != 'reply'
            or not isinstance(result, Mapping) or not isinstance(target, Mapping)):
        return None
    if result.get('job_id'):
        from .storage.job_views import JobViews
        job = JobViews(graph, graph.blobs).read(result['job_id'])
        if job is None or job.get('kind') != 'reply' or job.get('status') != 'done':
            return None
        request = job.get('request') or {}
        if not isinstance(request, Mapping):
            return None
        if any(request.get(key) != target.get(key) for key in ('message', 'amendments', 'expected_conversation_id')):
            return None
        try:
            same_root = graph.conversation_root(request.get('conversation_id')) == graph.conversation_root(value['conversation_id'])
        except (GraphError, KeyError, TypeError, ValueError):
            return None
        if not same_root:
            return None
        result = job.get('result') or {}
        if not isinstance(result, Mapping):
            return None
    identity, revision = result.get('mission_id'), result.get('conversation_id')
    if not isinstance(identity, str) or identity == value.get('mission_id') or not isinstance(revision, str):
        return None
    mission = graph.get(identity)
    if mission is None or mission.type != 'Mission' or not any(
            node.id == identity for _, node in graph.neighbors(revision, edge_type='proposes')):
        return None
    return identity


def reply_result_mission_id(graph, event):
    """Queued or clarifying replies cannot inherit their predecessor's result."""
    identity = _published_reply_mission_id(graph, event)
    if identity is None:
        return None
    try:
        _covered(graph, graph.require(event.payload['goal_delegation']['decision_id']), graph.require(identity))
    except (delegation.DelegationError, GraphError, KeyError):
        return None
    return identity
