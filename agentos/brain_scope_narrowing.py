"""Draft-only scope reductions under existing Goal planning authority.

No permission class is added. The old plan_queued grant must already cover
the exact unapproved source, and native publication retains every proof and
runtime obligation. The immutable admission record is the audit time even
when a fast Job finishes before its Brain action Event is appended.
"""

from collections.abc import Mapping
from copy import deepcopy
import json

from . import brain_delegation as delegation, brain_trust
from .errors import ServiceError
from .graph import GraphError
from .ids import content_digest
from .mission import mission_digest
from .mission_contract import mission_contract
from .planning_amendments import _source_mission, validate_request
from .planning_scope_narrowing import is_scope_narrowing, preserves_contract
from .storage.database import require_project
from .storage.node_reads import select

SCHEMA = 'agentos.planning-scope-narrowing.v1'
META_KEY = 'scope_narrowing_admission'
ADMISSION_KIND = 'operator_brain.scope_narrowing_admitted'
REFUSAL = 'planning.scope_narrowing_refused'
NO_PUBLICATION_CODES = frozenset({REFUSAL, 'planning.amendment_stale',
    'planning.amendment_mission_active', 'planning.amendment_requires_proposal'})


def _refuse(reason):
    raise delegation.DelegationError('brain.scope_narrowing.' + reason)


def is_binding(value):
    return isinstance(value, Mapping) and value.get('schema') == SCHEMA


def _principal(graph, *, owner=True):
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace, graph.project, graph.scope.principal)).fetchone()
        if owner and (member is None or member['role'] != 'owner'):
            _refuse('native_owner_required')


def _facts(graph, target):
    if (not isinstance(target, Mapping) or set(target) !=
            {'conversation_id', 'expected_conversation_id', 'message', 'amendments'}
            or not isinstance(target.get('message'), str) or not target['message'].strip()
            or target.get('conversation_id') != target.get('expected_conversation_id')):
        _refuse('exact_amendment_required')
    changes = validate_request(target['amendments'], target['expected_conversation_id'])
    conversation = graph.require(target['conversation_id'])
    if conversation.type != 'Conversation':
        _refuse('conversation_required')
    source = _source_mission(graph, conversation)
    if brain_trust.enforcement_path_matches(mission_contract(dict(source.payload)).writable_paths):
        _refuse('enforcement_path')
    if not is_scope_narrowing(source.payload, changes, conversation.id,
            scope_controls=conversation.payload.get('planning_scope_controls')):
        _refuse('not_a_scope_reduction')
    return conversation, source


def _grant_streams(graph, binding, *, actor):
    decision = graph.get(binding.get('decision_id'))
    answer = delegation._owner_answer(graph, decision, actor=actor) if decision is not None else None
    if answer is None or answer.id != binding.get('answer_id'):
        return None
    links = [edge for identity, kind, target in (
        (decision.id, 'decides', binding['goal_id']), (answer.id, 'answers', decision.id))
        for edge, node in graph.neighbors(identity, edge_type=kind, direction='out') if node.id == target]
    if len(links) != 2:
        return None
    return {f'node:{identity}' for identity in (decision.id, answer.id, binding['goal_id'])} | {
        f'edge:{edge.id}' for edge in links}


def _owner_credit_streams(graph, identity, event, cutoff):
    credit = graph.get(identity)
    if credit is None:
        return None
    if credit.type == 'Event':
        decision = graph.get(credit.payload.get('authorization_id'))
        if decision is None:
            return None
        answers = brain_trust._judgment_answers(graph, decision, credit.id)
        answers = [node for node in answers if node.payload.get('choice') == 'authorize'
                   and brain_trust.owner_authorization(node)]
        if not answers or not brain_trust.action_has_valid_authorization(
                graph, credit, owner_actors={node.provenance['creator'] for node in answers}):
            return None
        answer, action = answers[-1], credit
    elif credit.type == 'Answer' and brain_trust.owner_authorization(credit):
        linked = [(edge, node) for edge, node in graph.neighbors(credit.id, edge_type='answers', direction='out')
                  if node.type == 'Decision' and node.payload.get('kind') == brain_trust.RATIFICATION_KIND]
        if len(linked) != 1 or credit.payload.get('choice') not in {'ratify', 'grant'}:
            return None
        answer, decision = credit, linked[0][1]
        action = graph.get(decision.payload.get('action_event_id'))
    else:
        return None
    if (action is None or action.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or action.payload.get('status') != 'success'
            or not brain_trust._same_trust_key(event.payload, action.payload)
            or not brain_trust._same_trust_key(decision.payload, action.payload)):
        return None
    order = (decision.id, answer.id, action.id) if credit.type == 'Event' else (action.id, decision.id, answer.id)
    links = [edge for edge, node in graph.neighbors(answer.id, edge_type='answers', direction='out') if node.id == decision.id]
    if (len(links) != 1 or not brain_trust._published_in_order(graph, *order, cutoff.id)
            or not brain_trust.links_precede_node(graph, links, action if credit.type == 'Event' else cutoff)):
        return None
    return {f'node:{identity}' for identity in order} | {f'edge:{edge.id}' for edge in links}


def _graduated_plan_streams(graph, event, proposal):
    """Replay ordinary planning graduation, not future ratification-grant scope."""
    from . import policy
    payload = event.payload
    if (payload.get('authorization_mode') != 'do_and_report' or payload.get('ask_first') is not False
            or payload.get('trust_band') != brain_trust.BAND_GRADUATING
            or payload.get('trust_contract_version') != brain_trust.CONTRACT_VERSION):
        return None
    evidence = graph.get(payload.get('ratification_evidence_id'))
    if (evidence is None or evidence.type != 'Event' or evidence.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or evidence.payload != proposal.payload.get('ratification_candidate')):
        return None
    ep = evidence.payload
    refs = ep.get('refs') or {}
    if set(refs) - {'goal', 'candidate', 'goal_target'} or not {'goal', 'candidate'} <= set(refs):
        return None
    nodes = {name: graph.get(ref.get('id')) for name, ref in refs.items() if isinstance(ref, Mapping)}
    if nodes.keys() != refs.keys() or any(node is None or node.digest != refs[name].get('digest') for name, node in nodes.items()):
        return None
    goal, idea = nodes['goal'], nodes['candidate']
    from .brain import OperatorBrain
    if idea.id not in OperatorBrain._named_goal_target_ids(goal):
        added = nodes.get('goal_target')
        expected = {'kind': delegation.GOAL_TARGET_KIND, 'goal_id': goal.id, 'target_id': idea.id,
                    'target_type': 'Idea', 'repo_root': payload.get('repo_root'), 'brain_epoch': 2, 'agent_role': 'operator'}
        if (added is None or added.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
                or any(added.payload.get(key) != value for key, value in expected.items())):
            return None
    context = {'idea_id': idea.id, 'idea_status': idea.payload.get('status'),
               'idea_in_repository': delegation._idea_repo_root(idea) == payload.get('repo_root')}
    classified = brain_trust.classify_action(ep.get('proposal') or {})
    eligible = brain_trust.eligibility(classified, ep.get('proposal') or {}, context=context)
    if (ep.get('kind') != 'operator_brain.ratification_candidate' or ep.get('schema_version') != 1
            or ep.get('candidate_binding_version') != brain_trust.CANDIDATE_BINDING_VERSIONS[brain_trust.CLASS_PLAN_QUEUED]
            or any(ep.get(key) != payload.get(key) for key in ('repository_identity', 'repo_root', 'action_class', 'trust_contract_version'))
            or (ep.get('proposal') or {}).get('target') != payload.get('target')
            or (ep.get('proposal') or {}).get('action') != 'plan_queued'
            or classified.action_class != brain_trust.CLASS_PLAN_QUEUED or classified.band != brain_trust.BAND_GRADUATING
            or idea.type != 'Idea' or idea.id != payload['target']['idea_id']
            or goal.id != payload.get('standing_intent_id') or ep.get('goal_id') != goal.id
            or (goal.payload.get('scope') or {}).get('repo_root') != payload.get('repo_root')
            or eligible.get('eligible') is not True or eligible != payload.get('eligibility')
            or any((ep.get('context') or {}).get(key) != value for key, value in context.items())):
        return None
    key = 'brain.trust.required_ratifications'
    changes = list(brain_trust._history_nodes(graph, 'Event', before=proposal.id,
        payload={'kind': policy.EVENT_KIND, 'key': key}))
    if changes and (changes[0].provenance.get('creator') != changes[0].payload.get('actor')
            or not delegation._owner_creator(changes[0].provenance.get('creator'), actor=brain_trust.OPERATOR_ACTOR)):
        return None
    required = changes[0].payload.get('new') if changes else policy.REGISTRY[key].default
    if type(required) is not int or not 1 <= required <= 100 or ep.get('required_ratifications') != required:
        return None
    snapshot = brain_trust.trust_snapshot(graph, payload['repository_identity'], brain_trust.CLASS_PLAN_QUEUED,
                                         required_ratifications=required, before_id=proposal.id)
    claimed = payload.get('trust_snapshot') or {}
    if claimed.get('required_ratifications') != required or claimed.get('graduated') is not True or not snapshot['graduated']:
        return None
    credits = snapshot['ratification_ids'][-required:]
    proven = [_owner_credit_streams(graph, identity, event, proposal) for identity in credits]
    if len(proven) < required or any(streams is None for streams in proven):
        return None
    for answer in brain_trust._history_nodes(graph, 'Answer', after=credits[0], before=proposal.id):
        if answer.payload.get('choice') in {'reverse', 'reject'} and any(
                node.provenance.get('creator') == brain_trust.OPERATOR_ACTOR
                and node.payload.get('kind') in {brain_trust.RATIFICATION_KIND, brain_trust.AUTHORIZATION_KIND}
                and brain_trust._same_trust_key(node.payload, payload)
                for _, node in graph.neighbors(answer.id, edge_type='answers', direction='out')):
            return None  # An unaccounted intervening judgment cannot be skipped.
    edges = [edge for edge, node in graph.neighbors(evidence.id, edge_type='derived_from', direction='out')]
    if {edge.dst for edge in edges} != {node.id for node in nodes.values()}:
        return None
    return ({f'node:{node.id}' for node in (*nodes.values(), evidence, *changes[:1])}
            | {f'edge:{edge.id}' for edge in edges} | set().union(*proven))


def _plan_admission_order(graph, job, source, event, *, actor, epoch, before_id):
    target, goal_id = event.payload['target'], event.payload['standing_intent_id']
    proposals = [(edge, node) for edge, node in graph.neighbors(event.id, edge_type='derived_from', direction='out')
                 if node.type == 'Event' and node.payload.get('kind') == 'operator_brain.decision']
    if len(proposals) != 1:
        return False
    link, proposal = proposals[0]
    fields = ('action', 'target', 'goal_delegation', 'standing_intent_id', 'repository_identity',
              'repo_root', 'brain_epoch', 'agent_role', 'authorization_mode', 'action_class',
              'trust_band', 'trust_contract_version', 'trust_snapshot', 'eligibility', 'ask_first')
    if proposal.provenance.get('creator') != actor or any(
            proposal.payload.get(key) != event.payload.get(key) for key in fields):
        return False
    if event.payload.get('authorization_mode') == delegation.AUTHORIZATION_MODE:
        earlier = (_grant_streams(graph, event.payload['goal_delegation'], actor=actor)
                   if delegation.audit_delegated_effect(graph, event, brain_epoch=epoch, actor=actor) else None)
    else:
        earlier = _graduated_plan_streams(graph, event, proposal)
    if earlier is None:
        return False
    derivations = [item for item in delegation._audited_derivations(graph, goal_id,
        brain_epoch=epoch, actor=actor, before_id=proposal.id)
        if delegation._derived_idea_id(graph, item) == target['idea_id']]
    if len(derivations) != 1:
        return False
    derived = derivations[0]
    grant = _grant_streams(graph, derived.payload['goal_delegation'], actor=actor)
    if grant is None:
        return False
    earlier |= grant | {f'node:{identity}' for identity in (target['idea_id'], derived.id, proposal.id)}
    later = {f'node:{source.id}', f'node:{event.id}', f'edge:{link.id}'}
    streams = earlier | later | {f'job:{job["id"]}'}
    if before_id is not None:
        streams.add(f'node:{before_id}')
    with graph.database.read_snapshot(graph.scope) as conn:
        rows = conn.execute('SELECT stream,position,principal_id,kind FROM journal WHERE workspace_id=%s '
            'AND project_id=%s AND version=0 AND stream=ANY(%s)',
            (graph.scope.workspace, graph.project, list(streams))).fetchall()
        settled = conn.execute("SELECT position,body FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND kind IN ('job.finished','job.reconciled') ORDER BY version DESC LIMIT 1",
            (graph.scope.workspace, graph.project, 'job:' + job['id'])).fetchone()
    records = {row['stream']: row for row in rows}
    if records.keys() != streams or settled is None:
        return False
    accepted = records['job:' + job['id']]
    if event.payload.get('authorization_mode') == 'do_and_report' and _intervening_plan_change(
            graph, event.payload, records[f'node:{proposal.id}']['position'], accepted['position']):
        return False
    terminal = json.loads(bytes(settled['body']))['payload']['job']
    owner = str(accepted['principal_id'])
    return (accepted['kind'] == 'job.accepted'
        and terminal['status'] == 'done' and terminal['request_ref'] == job['request_ref']
        and terminal['result_ref'] == job['result_ref']
        and all(records[key]['position'] < accepted['position'] for key in earlier)
        and all(records[key]['position'] > accepted['position']
                and str(records[key]['principal_id']) == owner for key in later)
        and str(records[f'node:{proposal.id}']['principal_id']) == owner
        and graph.blobs.read_json(job['request_ref'])['actor'] == owner
        and (before_id is None or max(settled['position'], *(records[key]['position'] for key in later))
             < records[f'node:{before_id}']['position']))


def _intervening_plan_change(graph, payload, start, end):
    """Owner judgments between classification and admission cannot be skipped."""
    with graph.database.read_snapshot(graph.scope) as conn:
        rows = conn.execute("SELECT n.id FROM journal j JOIN graph_nodes n ON n.workspace_id=j.workspace_id "
            "AND n.project_id=j.project_id AND j.stream='node:'||n.id WHERE j.workspace_id=%s AND j.project_id=%s "
            "AND j.version=0 AND j.position>%s AND j.position<%s AND n.type IN ('Answer','Event') "
            "UNION SELECT e.src AS id FROM journal j JOIN graph_edges e ON e.workspace_id=j.workspace_id "
            "AND e.project_id=j.project_id AND j.stream='edge:'||e.id WHERE j.workspace_id=%s AND j.project_id=%s "
            "AND j.version=0 AND j.position>%s AND j.position<%s AND e.type='answers'",
            (graph.scope.workspace, graph.project, start, end) * 2).fetchall()
    for row in rows:
        node = graph.require(row['id'])
        if (node.payload.get('kind') == 'policy.changed' and node.payload.get('key') == 'brain.trust.required_ratifications'
                and node.payload.get('new') != payload['trust_snapshot']['required_ratifications']):
            return True
        if node.payload.get('choice') in {'reverse', 'reject'} and any(
                other.provenance.get('creator') == brain_trust.OPERATOR_ACTOR
                and brain_trust._same_trust_key(other.payload, payload)
                for _, other in graph.neighbors(node.id, edge_type='answers', direction='out')):
            return True
    return False


def _derived_plan(graph, source, *, goal_id, allowed_ideas, actor, epoch, before_id):
    identity = source.provenance.get('planning_job')
    job = _job(graph, identity)
    if (source.provenance.get('creator') != 'oracle' or job is None
            or job['kind'] != 'plan_queued_idea' or job['status'] != 'done'
            or job['meta'].get('source_kind') != 'operator_brain'):
        return False
    events = select(graph, 'Event', payload={'kind': brain_trust.ACTION_EVENT_KIND,
        'action': 'plan_queued', 'status': 'success', 'standing_intent_id': goal_id,
        'brain_epoch': epoch, 'agent_role': 'operator', 'result.job_id': identity},
        provenance={'creator': actor}, before=before_id, limit=2)
    if len(events) != 1:
        return False
    event, request, result = events[0], graph.blobs.read_json(job['request_ref']), graph.blobs.read_json(job['result_ref'])
    if not isinstance(request, dict) or not isinstance(result, dict):
        return False
    target = event.payload['target']
    from .brain_planning import PLANNING_GOAL_PREFIX, phase_values
    expected = {'idea_id': target['idea_id'], 'engine': target['engine'], 'execution_engine': None,
                'review_engine': None, 'role': None, 'actor': request.get('actor'), **phase_values(target)}
    if 'planning_goal' in request:
        expected['planning_goal'] = PLANNING_GOAL_PREFIX + str(graph.require(goal_id).payload['statement'])
    if (target['idea_id'] not in allowed_ideas or request != expected
            or job['association_type'] != 'idea' or job['association_id'] != target['idea_id']
            or result.get('mission_id') != source.id
            or mission_digest(result.get('mission') or {}) != mission_digest(dict(source.payload))):
        return False
    return _plan_admission_order(graph, job, source, event, actor=actor, epoch=epoch, before_id=before_id)


def _binding(graph, grant, target, *, repository_identity, epoch, actor, before_id=None):
    _principal(graph, owner=before_id is None)
    decision, payload, goal_id, answer = delegation._require_grant(graph, grant,
        action_class=brain_trust.CLASS_PLAN_QUEUED, repository_identity=repository_identity,
        brain_epoch=epoch, actor=actor, before_id=before_id)
    conversation, source = _facts(graph, target)
    from .intent_trace import resolve_origin_idea
    idea = resolve_origin_idea(graph, source)
    named, unchanged = delegation._planning_ideas(graph, payload, idea, actor=actor,
        owner=delegation._answer_owner(answer), before_id=before_id)
    if (idea is None or not named or unchanged and not delegation._unchanged_idea(graph, idea, named)
            or brain_trust.named_enforcement_paths(idea.payload)):
        _refuse('planning_source_out_of_scope')
    covered = delegation._mission_covered(graph, payload, source, goal_id=goal_id, actor=actor,
        brain_epoch=epoch, owner=delegation._answer_owner(answer), before_id=before_id)
    planned = covered or _derived_plan(graph, source, goal_id=goal_id,
        allowed_ideas=named, actor=actor, epoch=epoch, before_id=before_id)
    if (not planned
            or mission_contract(dict(source.payload)).repository.root != payload.get('repo_root')):
        _refuse('source_outside_goal')
    return {**delegation._grant_head(decision, answer, repository_identity),
        'schema': SCHEMA, 'action_class': brain_trust.CLASS_PLAN_QUEUED,
        'conversation_id': conversation.id, 'conversation_digest': conversation.digest,
        'source_mission_id': source.id, 'source_mission_digest': mission_digest(dict(source.payload)),
        'source_idea_id': idea.id, 'source_idea_digest': idea.digest,
        'target_digest': content_digest(target),
        'principal_id': grant['principal_id'] if before_id is not None else str(graph.scope.principal),
        'project_id': str(graph.project)}


def require(service, value, target):
    from .brain import BRAIN_EPOCH
    if not is_binding(value):
        _refuse('binding_required')
    graph = service.graph
    expected = _binding(graph, value, target, repository_identity=value.get('repository_identity'),
        epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)
    if dict(value) != expected:
        _refuse('binding_changed')
    conversation, source = _facts(graph, target)
    repository = dict(mission_contract(dict(source.payload)).repository.values)
    if service._canonical_repository_identity(repository) != value['repository_identity']:
        _refuse('repository_changed')
    row = service._mission_row(source.id)
    if (graph.head_of(conversation.id).id != conversation.id or graph.head_of(source.id).id != source.id
            or row['state'] != 'SPEC_READY' or row.get('run_id') is not None or row.get('workflow_version') != 0):
        _refuse('draft_changed')
    return expected


def active(graph, service, proposal, *, repository_identity, brain_epoch, actor):
    if (actor != brain_trust.OPERATOR_ACTOR
            or proposal.get('action') != 'reply' or 'amendments' not in (proposal.get('target') or {})):
        return None
    target = proposal['target']
    for decision in delegation._grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = delegation._owner_answer(graph, decision, actor=actor)
        if answer is None:
            continue
        try:
            initial = delegation._grant_head(decision, answer, repository_identity)
            value = _binding(graph, initial, target, repository_identity=repository_identity,
                             epoch=brain_epoch, actor=actor)
            return require(service, value, target)
        except (delegation.DelegationError, GraphError, ServiceError, KeyError, TypeError, ValueError):
            continue
    return None


def submit(brain, target, trust):
    binding = trust['goal_delegation']
    with brain.graph.transaction():
        metadata = admission_metadata(brain, target, binding)
        request = {**target, 'actor': brain.actor}
        job_id = brain.jobs.submit(kind='reply', request=request,
            meta={**metadata, 'source_kind': 'operator_brain',
                'conversation_id': target['conversation_id'], 'submitted_text': target['message']}, launch=False)
    brain.jobs.launch(job_id)
    return {'job_id': job_id, 'status': 'queued'}


def admission_metadata(brain, target, binding):
    """Shared by actual native admission paths, inside their Job transaction."""
    if not brain.graph.database.transaction_active:
        _refuse('atomic_native_admission_required')
    require(brain.service, binding, target)
    admission = brain._event(ADMISSION_KIND, {'binding': deepcopy(binding), 'target': deepcopy(target),
        'standing_intent_id': binding['goal_id'], 'repo_root': brain.repo_root}, binding['source_mission_id'])
    return {META_KEY: admission.id}


def _job(graph, identity):
    if not isinstance(identity, str) or not identity:
        return None
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (graph.scope.workspace, graph.project, identity)).fetchone()


def _admission(graph, job, *, historical=False):
    identity = job['meta'].get(META_KEY)
    if identity is None:
        return None
    if not isinstance(identity, str):
        _refuse('job_binding_invalid')
    node = graph.require(identity)
    binding, target = node.payload.get('binding'), node.payload.get('target')
    if (node.type != 'Event' or node.payload.get('kind') != ADMISSION_KIND
            or node.provenance.get('creator') != brain_trust.OPERATOR_ACTOR or not is_binding(binding)
            or node.payload.get('standing_intent_id') != binding.get('goal_id')
            or binding.get('project_id') != str(graph.project)
            or not historical and binding.get('principal_id') != str(graph.scope.principal)
            or job['kind'] != 'reply' or job['association_id'] != binding.get('conversation_id')
            or job['association_type'] != 'conversation' or content_digest(target) != binding.get('target_digest')):
        _refuse('job_binding_invalid')
    request = graph.blobs.read_json(job['request_ref'])
    if request != {**target, 'actor': binding['principal_id']}:
        _refuse('job_request_changed')
    with graph.database.read_snapshot(graph.scope) as conn:
        facts = conn.execute("SELECT stream,position,principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND (stream=%s AND kind='graph.node_created' OR stream=%s AND kind='job.accepted') ORDER BY position",
            (graph.scope.workspace, graph.project, 'node:' + node.id, 'job:' + job['id'])).fetchall()
        uses = conn.execute('SELECT count(*) AS n FROM jobs WHERE workspace_id=%s AND project_id=%s '
            'AND meta->>%s=%s', (graph.scope.workspace, graph.project, META_KEY, node.id)).fetchone()['n']
    if (uses != 1 or len(facts) != 2 or facts[0]['stream'] != 'node:' + node.id
            or any(str(row['principal_id']) != binding['principal_id'] for row in facts)):
        _refuse('job_principal_or_order_invalid')
    with graph.database.read_snapshot(graph.scope) as conn:
        state = conn.execute('SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s '
            'AND stream=%s AND position<%s ORDER BY version DESC LIMIT 1',
            (graph.scope.workspace, graph.project, 'mission:' + binding['source_mission_id'], facts[0]['position'])).fetchone()
    prior = json.loads(bytes(state['body']))['payload'] if state else {}
    if prior.get('state') != 'SPEC_READY' or prior.get('version') != 0 or prior.get('run_id') is not None:
        _refuse('source_was_not_unapproved')
    return node


def publication(service, planning_job_id, target):
    """The accepted native Job, live lease and current grant are all required."""
    graph = service.graph
    if not planning_job_id:
        return None
    job = _job(graph, planning_job_id)
    if job is None or META_KEY not in job['meta']:
        return None
    try:
        attempt = graph._planning_attempt
        if attempt is None or attempt.job_id != planning_job_id or job['status'] != 'running':
            _refuse('live_attempt_required')
        admission = _admission(graph, job)
        if admission.payload['target'] != target:
            _refuse('publication_target_changed')
        return require(service, admission.payload['binding'], target)
    except (delegation.DelegationError, GraphError, KeyError, TypeError, ValueError) as error:
        raise ServiceError(REFUSAL, {'reason': str(getattr(error, 'code', type(error).__name__))}) from error


def governed(service, planning_job_id):
    """True when a scope-narrowing admission governs this planning job.

    A read before the publish lock: the job and its narrowing metadata are
    enough to know that the composed contract must be preserved, so a
    narrowed payload is refused ahead of the readiness gate, whose own
    verdict (proposal_incomplete) would otherwise mask the refusal.
    """
    graph = service.graph
    if not planning_job_id:
        return False
    job = _job(graph, planning_job_id)
    return job is not None and META_KEY in job['meta']


def preserve(binding, conversation, source, revised):
    if binding is not None and not preserves_contract(source.payload, revised,
            scope_controls=conversation.payload.get('planning_scope_controls')):
        from .planning_scope_narrowing import _preserved
        before, after = _preserved(source.payload), _preserved(revised)
        changed = [key for key in before.keys() | after.keys()
                   if content_digest(before.get(key)) != content_digest(after.get(key))]
        raise ServiceError(REFUSAL, {'reason': 'composed_contract_changed', 'fields': sorted(changed)})


def audit(graph, event, *, owner_actors=None):
    from .brain import BRAIN_EPOCH
    value = event.payload.get('goal_delegation')
    if (not is_binding(value)
            or event.type != 'Event' or event.payload.get('kind') != brain_trust.ACTION_EVENT_KIND
            or event.payload.get('brain_epoch') != BRAIN_EPOCH or event.payload.get('agent_role') != 'operator'
            or event.payload.get('status') != 'success'
            or event.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or event.payload.get('action') != 'reply' or event.payload.get('authorization_mode') != delegation.AUTHORIZATION_MODE):
        return False
    try:
        job = _job(graph, (event.payload.get('result') or {}).get('job_id'))
        if job is None:
            return False
        admission = _admission(graph, job, historical=True)
        if (admission is None or admission.id >= event.id or admission.payload['binding'] != value
                or admission.payload['target'] != event.payload.get('target')
                or event.payload.get('standing_intent_id') != value.get('goal_id')
                or event.payload.get('repository_identity') != value.get('repository_identity')
                or event.payload.get('mission_id') not in (None, value.get('source_mission_id'))):
            return False
        with graph.database.read_snapshot(graph.scope) as conn:
            created = conn.execute("SELECT position,principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='graph.node_created'", (graph.scope.workspace, graph.project,
                'node:' + event.id)).fetchone()
            accepted = conn.execute("SELECT position FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='job.accepted'", (graph.scope.workspace, graph.project, 'job:' + job['id'])).fetchone()
        if (created is None or accepted is None or created['position'] <= accepted['position']
                or str(created['principal_id']) != value['principal_id']):
            return False
        expected = _binding(graph, value, event.payload['target'], repository_identity=value['repository_identity'],
            epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR, before_id=admission.id)
        answer = graph.require(value['answer_id'])
        return dict(value) == expected and (owner_actors is None or answer.provenance['creator'] in owner_actors)
    except (delegation.DelegationError, ServiceError, GraphError, KeyError, TypeError, ValueError):
        return False


def result_mission_id(graph, event):
    if not audit(graph, event):
        return None
    from .storage.job_views import JobViews
    job = JobViews(graph, graph.blobs).read(event.payload['result']['job_id'])
    result = job.get('result') if job else None
    if job is None or job['status'] != 'done' or not isinstance(result, Mapping):
        return None
    mission, revision = graph.get(str(result.get('mission_id') or '')), graph.get(str(result.get('conversation_id') or ''))
    binding = event.payload['goal_delegation']
    source = graph.require(binding['source_mission_id'])
    if (mission is None or revision is None or mission.type != 'Mission' or revision.type != 'Conversation'
            or mission.provenance.get('planning_job') != job['job_id']
            or not any(node.id == mission.id for _, node in graph.neighbors(revision.id, edge_type='proposes'))
            or not any(node.id == binding['conversation_id'] for _, node in graph.neighbors(revision.id, edge_type='supersedes'))
            or not preserves_contract(source.payload, mission.payload,
                scope_controls=graph.require(binding['conversation_id']).payload.get('planning_scope_controls'))):
        return None
    return mission.id


def non_effect_admission(graph, event):
    if not is_binding(event.payload.get('goal_delegation')) or not audit(graph, event):
        return False
    job = _job(graph, event.payload['result']['job_id'])
    from .storage.job_views import JobViews
    from .storage.node_reads import select
    view = JobViews(graph, graph.blobs).read(job['id'])
    return bool(view and view['status'] == 'error' and (view.get('error') or {}).get('code') in NO_PUBLICATION_CODES
        and not graph.planning_job_nodes('Conversation', job['id'])
        and not select(graph, 'Mission', provenance={'planning_job': job['id']}, limit=1))
