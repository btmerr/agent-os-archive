"""Exact-head planning controls; amendments never call a model or approve work.

An amendment is prepared outside the workspace write lock and published
inside a short transaction. Preparation builds the revised Conversation and
Mission payloads, runs validation and the readiness gate, and makes the
automatic-approval observations; those call git and the verification
preflight. Publication rechecks these preconditions, in this order, and
refuses with a typed error and no writes when any fails:

1. The conversation head is still ``expected_conversation_id``
   (``planning.amendment_stale``).
2. The source Mission row is still unapproved: its state is in
   ``PRE_APPROVAL_STATES`` (``planning.amendment_mission_active``). An
   approval answered during preparation therefore cannot be superseded.
3. The locally recorded ``origin/main`` is still the commit the readiness
   gate observed (``planning.amendment_stale`` with ``base_commit_moved``),
   so a verdict about a moved base is never published. The ref is read
   from the files git resolved before the lock; no process runs inside it,
   and an unreadable ref refuses with ``base_unobservable``.
4. The repository identity resolved before the lock still holds: the git
   configuration it read is unchanged (``planning.amendment_stale`` with
   ``repository_identity_moved``). Resolution may start git, so the lock
   never resolves; the job fence below hits the warmed cache.
5. The planning job claim is still live: the fenced graph rechecks the
   lease when the transaction opens, and ``brain_scope_narrowing.publication``
   rechecks the accepted job, its admission and the current grant.

A base move refusal makes ``reply`` prepare once more against the moved
base; a second move refuses as above. A replayed publication prepares its
approval observations the same way and marks the base observation failed
at adoption if the ref moved, so automatic approval cannot act on it.

The journal head is not a precondition: unrelated heartbeats advance it.
Routing history read while preparing may be older than the commit; that
is accepted, because the recorded source Mission and the head Conversation
are immutable and are what the payload is built from.
"""

from copy import deepcopy
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

from .errors import ServiceError
from .mission import AUTO, mission_digest
from .oracle.transport import OracleError

SCOPE_FIELDS = frozenset({'writable_paths', 'included_scope', 'excluded_scope', 'limits'})
PHASE_FIELDS = frozenset({'execution_engine', 'review_engine'})
CONTINUATION_KIND = 'planning.amendment_readiness_continuation'
PRE_APPROVAL_STATES = frozenset({'SPEC_READY', 'FAILED', 'RECOVERY_REQUIRED', 'RECOMPOSE_BLOCKED'})
ORIGIN_MAIN_REF = 'refs/remotes/origin/main'
_COMMIT = re.compile(r'^[0-9a-f]{40}$')
_REF_RESOLVE_TIMEOUT_SECONDS = 10


def adoption_predecessor(graph, view, prior):
    """A non-proposal reply must not erase the preceding Mission's lineage."""
    current = view.get('mission_id')
    if not current:
        return None
    previous = (prior or {}).get('mission_id')
    if not previous:
        parents = [node for _, node in graph.neighbors(view['conversation_id'], edge_type='supersedes')
                   if node.type == 'Conversation']
        if len(parents) == 1:
            try:
                previous = _source_mission(graph, parents[0]).id
            except ServiceError as error:
                if error.code != 'planning.amendment_requires_proposal':
                    raise
    return previous if previous != current else None


def schema(object_schema):
    return object_schema({
        'phase_controls': object_schema({name: {'type': ['string', 'null']} for name in sorted(PHASE_FIELDS)}),
        'scope': object_schema({
            **{name: {'type': ['array', 'null'], 'items': {'type': 'string'}}
               for name in sorted(SCOPE_FIELDS - {'limits'})},
            'limits': object_schema({name: {'type': ['integer', 'null']}
                for name in ('timeout_seconds', 'max_files', 'max_diff_lines')})})})


def validate_request(amendments, expected_conversation_id):
    if not isinstance(expected_conversation_id, str) or not expected_conversation_id:
        raise ServiceError('planning.amendment_head_required')
    if not isinstance(amendments, dict) or not amendments or set(amendments) - {'scope', 'phase_controls'}:
        raise ServiceError('planning.amendment_invalid')
    scope, phases = amendments.get('scope', {}), amendments.get('phase_controls', {})
    if isinstance(scope, dict):
        scope = {key: value for key, value in scope.items() if value is not None}
        if 'limits' in scope and isinstance(scope['limits'], dict):
            limits = {key: value for key, value in scope['limits'].items() if value is not None}
            scope = {key: value for key, value in scope.items() if key != 'limits'}
            if limits:
                scope['limits'] = limits
    if isinstance(phases, dict):
        phases = {key: value for key, value in phases.items() if value is not None}
    if (not isinstance(scope, dict) or set(scope) - SCOPE_FIELDS
            or not isinstance(phases, dict) or set(phases) - PHASE_FIELDS
            or not (scope or phases)):
        raise ServiceError('planning.amendment_invalid')
    for field, value in scope.items():
        if field == 'limits':
            if (not isinstance(value, dict) or not value
                    or set(value) - {'timeout_seconds', 'max_files', 'max_diff_lines'}
                    or any(type(n) is not int or n < 1 for n in value.values())):
                raise ServiceError('planning.amendment_invalid_limits')
        elif (not isinstance(value, list) or any(not isinstance(s, str) or not s.strip() for s in value)
                or (field != 'excluded_scope' and not value)):
            raise ServiceError('planning.amendment_invalid_scope', field)
    if any(not isinstance(value, str) or not value.strip() for value in phases.values()):
        raise ServiceError('planning.amendment_invalid_phase')
    phases = {key: value.strip() for key, value in phases.items()}
    return deepcopy({**({'scope': scope} if scope else {}),
                     **({'phase_controls': phases} if phases else {})})


def apply_scope(proposed, conversation):
    """Only the service-created Conversation controls override model prose."""
    fields = conversation.payload.get('planning_scope_controls') or {}
    for field in SCOPE_FIELDS:
        if field in fields:
            proposed[field] = deepcopy(fields[field])
    return proposed


def normalize_operator_proposal(proposal):
    target = proposal['target']
    if proposal['action'] == 'reply' and 'amendments' in target:
        from .brain import BrainError
        try:
            controls = validate_request(target['amendments'], target.get('expected_conversation_id'))
        except ServiceError as error:
            raise BrainError('brain.target_invalid', error.code) from error
        proposal['target'] = {**target, 'amendments': controls}
    return proposal


def reply(service, *, conversation_id, message, actor, amendments, expected_conversation_id, planning_job_id):
    if amendments is None:
        raise ServiceError('planning.amendment_required')
    changes = validate_request(amendments, expected_conversation_id)
    conversation = service.graph.head_of(conversation_id)
    selected = (changes.get('phase_controls') or {}).get('execution_engine')
    requested = selected or (conversation.payload.get('engine_mix') or {}).get('execution')
    from .oracle.planner import Planner
    planner = Planner(service.graph, service.transports, execution_engines=
        service._planning_execution_engines(requested if requested != AUTO else None))
    prepared = prepare(service, planner, conversation_id=conversation_id, message=message, actor=actor,
        amendments=changes, expected_conversation_id=expected_conversation_id, planning_job_id=planning_job_id)
    # Native graph publication and workflow adoption share one commit. A
    # concurrent approval cannot slip between the source check and supersession.
    transaction = service.graph.transaction()
    from . import brain_delegation
    for attempt in range(2):
        try:
            with transaction:
                view = publish(service, planner, prepared)
                # Adoption evaluates and may apply automatic approval; its
                # git and preflight observations were made by prepare,
                # before this lock, and are checked against the ref here.
                with brain_delegation.prepared_approval_observations(_adoption_observations(prepared)):
                    service._absorb_planner_view(view, supersession_cause='owner_pivot')
                return view
        except ServiceError as error:
            if attempt or not _prepare_again(error):
                raise
            # One origin/main move or input change during preparation:
            # prepare once more instead of asking for a fresh reply.
            prepared = prepare(service, planner, conversation_id=conversation_id, message=message, actor=actor,
                amendments=changes, expected_conversation_id=expected_conversation_id, planning_job_id=planning_job_id)
            transaction = service.graph.transaction()


def _prepare_again(error):
    return (error.code == 'planning.amendment_stale' and isinstance(error.detail, dict)
            and error.detail.get('reason') in {'base_commit_moved', 'verification_inputs_changed',
                                               'repository_identity_moved'})


def _adoption_observations(prepared):
    """The prepared approval observations, with a moved base marked as not current.

    Publication already refused a moved base for a new proposal. A replayed
    publication adopts an existing Mission, so its base observation is
    rechecked here through the ref files; a move makes the observation fail
    instead of running git inside the lock.
    """
    observations = prepared.get('approval_observations')
    if observations is None or not prepared.get('observed_base'):
        return observations
    current = recorded_origin_main(prepared['ref_paths'])
    if current == prepared['observed_base']:
        return observations
    return {**observations, 'base-freshness': {'passed': False, 'observed': {
        'status': 'moved-after-observation', 'observed_commit': prepared['observed_base'],
        'current_commit': current}}}


def _source_mission(graph, conversation):
    seen = set()
    while conversation.id not in seen and len(seen) < 64:
        seen.add(conversation.id)
        proposals = [node for _, node in graph.neighbors(conversation.id, edge_type='proposes')
                     if node.type == 'Mission']
        if len(proposals) == 1:
            return proposals[0]
        parents = [node for _, node in graph.neighbors(conversation.id, edge_type='supersedes')
                   if node.type == 'Conversation']
        if proposals or len(parents) != 1:
            break
        conversation = parents[0]
    raise ServiceError('planning.amendment_requires_proposal')


def _retained_execution(payload, prior, source_id):
    """An unchanged executor retains its recorded model and effort."""
    if payload['engine'] != prior['engine']:
        if prior['execution_effort'] is not None and payload['execution_effort'] != prior['execution_effort']:
            raise ServiceError('planning.execution_effort_not_honored')
        return
    from .routing_ledger import valid_unsupported_effort_default
    model, effort = prior['model'], prior['execution_effort']
    payload.update(model=model, execution_effort=effort)
    decision = payload['routing_decision']
    decision['model'] = model
    decision['selected']['execution_effort'] = effort
    decision['reasons']['execution_effort'] = (
        'mission-class-policy' if valid_unsupported_effort_default(prior) else
        'unchanged' if effort == decision['recommended']['execution_effort'] else 'owner-directive')
    decision['evidence']['retained_execution_from'] = source_id
    payload['routing_rationale'].update(model=model, execution_effort=effort,
                                        evidence=deepcopy(decision['evidence']))


def _payload(planner, conversation, source, changes):
    prior = deepcopy(source.payload)
    scope, phases = changes.get('scope', {}), changes.get('phase_controls', {})
    revised = deepcopy(prior)
    for field, value in scope.items():
        revised[field] = ({**prior[field], **value} if field == 'limits' else deepcopy(value))
    if 'writable_paths' in scope and isinstance(revised.get('authority_envelope'), dict):
        revised['authority_envelope']['writable_data']['granted'] = deepcopy(scope['writable_paths'])
    if scope or 'execution_engine' in phases:
        # Regenerate routing when scope/risk or executor changes. All authored
        # fields come from the recorded Mission, never another provider turn.
        proposed = deepcopy(revised)
        proposed.pop('model', None)
        proposed.pop('execution_effort', None)  # Restored from the exact prior Mission below.
        proposed.pop('obligation_contract', None)
        proposed['size_judgment'] = prior['routing']['size']
        proposed['planning_effort'] = prior['routing']['selected']['planning_effort']
        proposed['reviewer_tier'] = prior['routing']['selected']['reviewer_tier']
        proposed['executor'] = (prior['engine'] if prior['engine_mix']['execution_mode'] == 'explicit'
                                and 'execution_engine' not in phases else None)
        revised = planner._canonical_mission(conversation, {'kind': 'proposal', 'mission': proposed})
        _retained_execution(revised, prior, source.id)
    review = conversation.payload['engine_mix'].get('review', AUTO)
    revised['engine_mix']['review'] = None if review == AUTO else review
    revised['engine_mix']['review_mode'] = AUTO if review == AUTO else 'explicit'
    revised['routing_rationale']['reviewer_independence']['explicit_reviewer'] = (
        None if review == AUTO else review)
    revised.pop('obligation_contract', None)
    revised['planning_amendment'] = {'source_mission_id': source.id,
        'source_mission_digest': mission_digest(prior), 'changes': deepcopy(changes)}
    return revised


def _source_state(service, source_id):
    rows = service.graph.mission_rows(mission_id=source_id)
    if rows and rows[0]['state'] not in PRE_APPROVAL_STATES:
        raise ServiceError('planning.amendment_mission_active', rows[0]['state'])


def _readiness_check(readiness, check_id):
    for check in (readiness or {}).get('checks') or []:
        if check.get('id') == check_id:
            return check
    return None


def _unobservable(reason, **detail):
    return ServiceError('planning.amendment_stale', {'reason': reason, **detail})


def git_paths(root):
    """The loose origin/main ref file, packed-refs and the index, as git resolves them.

    One bounded git call, made before the write lock. Any start, exit or
    timeout failure is the typed stale refusal, never a raw exception.
    """
    try:
        resolved = subprocess.run(['git', 'rev-parse', '--git-path', ORIGIN_MAIN_REF, '--git-path', 'packed-refs',
            '--git-path', 'index'], cwd=root, text=True, capture_output=True, stdin=subprocess.DEVNULL,
            check=False, timeout=_REF_RESOLVE_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise _unobservable('base_unobservable', error=str(error)[:400]) from error
    lines = resolved.stdout.splitlines()
    if resolved.returncode or len(lines) != 3:
        raise _unobservable('base_unobservable', error=resolved.stderr.strip()[:400])
    return tuple(str(Path(root, line)) for line in lines)


def origin_main_ref_paths(root):
    """The loose ref file and packed-refs file git uses for origin/main."""
    return git_paths(root)[:2]


def recorded_origin_main(ref_paths):
    """Read origin/main from git's ref files: a loose ref wins over packed-refs.

    This is the only base observation inside the write lock, so it runs no
    process. It returns '' when the ref cannot be read.
    """
    loose, packed = ref_paths
    try:
        commit = _ref_text(loose).strip()
    except FileNotFoundError:
        # Only an absent loose ref defers to packed-refs. Any other failure
        # could hide a newer loose value, so it is unobservable.
        try:
            commit = ''
            for line in _ref_text(packed).splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ORIGIN_MAIN_REF:
                    commit = parts[0]
        except (OSError, UnicodeDecodeError):
            return ''
    except (OSError, UnicodeDecodeError):
        return ''
    return commit if _COMMIT.fullmatch(commit) else ''


def _ref_text(path):
    with open(path, 'rb') as stream:
        return stream.read(1 << 20).decode('utf-8')


def prepare(service, planner, *, conversation_id, message, actor, amendments,
            expected_conversation_id, planning_job_id=None):
    """Build and judge the amendment without holding any write transaction."""
    changes = validate_request(amendments, expected_conversation_id)
    request = {'conversation_id': conversation_id, 'expected_conversation_id': expected_conversation_id,
               'message': message, 'amendments': changes}
    prepared = {'request': request, 'actor': actor, 'planning_job_id': planning_job_id,
                'recovered': planner.completed_job(planning_job_id)}
    if prepared['recovered'] is not None:
        # A replayed publication is adopted again; its approval observations
        # are prepared fresh here, before the lock, like a new proposal's.
        mission = prepared['recovered'].get('mission')
        return {**prepared, **_approval_binding(service, mission)} if mission else prepared
    conversation = service.graph.head_of(conversation_id)
    if conversation.type != 'Conversation' or conversation.id != expected_conversation_id:
        raise ServiceError('planning.amendment_stale', expected_conversation_id)
    source = _source_mission(service.graph, conversation)
    _source_state(service, source.id)
    payload = deepcopy(conversation.payload)
    phases = changes.get('phase_controls', {})
    mix = dict(payload.get('engine_mix') or {})
    for field, phase in (('execution_engine', 'execution'), ('review_engine', 'review')):
        if field in phases:
            mix[phase] = phases[field]
    service.check_engine_mix(engine=('codex' if payload['engine'] == 'owner_spec' else payload['engine']),
        execution_engine=mix.get('execution'), review_engine=mix.get('review'))
    payload['engine_mix'] = mix
    if ('execution_engine' in phases and phases['execution_engine']
            != (conversation.payload.get('engine_mix') or {}).get('execution')):
        # A model pin belongs to its provider; changing provider explicitly
        # selects that provider's validated default for the new proposal.
        payload.pop('owner_execution_model', None)
    payload['planning_scope_controls'] = {
        **payload.get('planning_scope_controls', {}), **changes.get('scope', {})}
    if 'limits' in changes.get('scope', {}):
        payload['planning_scope_controls']['limits'] = {
            **source.payload['limits'], **changes['scope']['limits']}
    from .ids import utc_now
    payload['turns'] = [*payload.get('turns', []), {'role': actor, 'text': message,
        'kind': 'planning_amendment', 'amendments': changes, 'at': utc_now()}]
    revised = _payload(planner, SimpleNamespace(id=conversation.id, payload=payload), source, changes)
    from . import brain_scope_narrowing
    if brain_scope_narrowing.governed(service, planning_job_id):
        # The composed contract is checked again under the publish lock;
        # here it keeps a narrowed payload from reading as merely incomplete.
        brain_scope_narrowing.preserve(planning_job_id, conversation, source, revised)
    parsed = {'kind': 'proposal', 'text': message}
    # The job fence compares the repository identity inside the lock. It is
    # resolved fresh here, and the lock only confirms that the git
    # configuration chain it read is unchanged before remembering it.
    from . import brain_delegation
    try:
        identity = brain_delegation.captured_repository_identity(revised['repository']['root'],
            alias_map_path=getattr(service, '_repository_alias_map_path', None))
    except brain_delegation.DelegationError as error:
        raise ServiceError('planning.amendment_repository_unobservable', error.detail) from error
    # The repository inputs are captured before the readiness gate and the
    # approval checks read them, so a change during either is caught too.
    inputs, ref_paths = _captured_inputs(revised)
    readiness = planner.amendment_readiness(revised, parsed, planning_job_id)
    binding = _approval_binding(service, revised, _readiness_check(readiness, 'base_freshness'), inputs, ref_paths)
    return {**prepared, 'conversation': conversation, 'source': source, 'payload': payload,
            'revised': revised, 'parsed': parsed, 'readiness': readiness, 'repository_identity': identity, **binding}


def _captured_inputs(payload):
    """The identities of every repository input the checks read, plus the ref files.

    The git index is an input too: the checks list tracked files through it.
    """
    from . import brain_delegation
    loose, packed, index = git_paths(payload['repository']['root'])
    paths = [*brain_delegation.approval_input_paths(payload), index]
    return brain_delegation.input_identities(payload['repository']['root'], paths), (loose, packed)


def _approval_binding(service, payload, base_freshness=None, inputs=None, ref_paths=None):
    """Approval observations plus the origin/main commit they rest on and its ref files.

    The observations share the readiness gate's base observation when there
    is one, so a single origin/main commit is what publication rechecks.
    """
    if inputs is None:
        inputs, ref_paths = _captured_inputs(payload)
    approval = service.approval_observations(payload, base_freshness=base_freshness, inputs=inputs)
    freshness = approval['base-freshness'].get('observed') or {}
    observed_base = (freshness.get('evidence') or {}).get('observed_commit')
    return {'approval_observations': approval, 'observed_base': observed_base,
            'ref_paths': ref_paths if observed_base else None}


def publish(service, planner, prepared):
    """Recheck the module's preconditions, then publish in one short transaction."""
    request, actor, planning_job_id = prepared['request'], prepared['actor'], prepared['planning_job_id']
    # Both native and fixture graphs serialize the comparison and graph
    # publication. Native calls also recheck principal access and worker fence.
    with service.graph.transaction():
        if prepared['recovered'] is not None:
            return prepared['recovered']
        conversation, source = prepared['conversation'], prepared['source']
        if service.graph.head_of(request['conversation_id']).id != conversation.id:
            raise ServiceError('planning.amendment_stale', request['expected_conversation_id'])
        _source_state(service, source.id)
        if prepared['observed_base']:
            current = recorded_origin_main(prepared['ref_paths'])
            if not current:
                raise _unobservable('base_unobservable', observed_commit=prepared['observed_base'])
            if current != prepared['observed_base']:
                raise _unobservable('base_commit_moved', observed_commit=prepared['observed_base'],
                                    current_commit=current)
        from . import brain_delegation, brain_scope_narrowing
        observations = prepared['approval_observations']
        findings = (observations['preflight'].get('observed') or {}).get('findings')
        if not isinstance(findings, list):
            # The preflight failed while preparing. A prepared amendment never
            # computes it here, under the lock; the owner sees the error.
            raise ServiceError('planning.amendment_preflight_failed', observations['preflight'].get('observed'))
        changed = brain_delegation.changed_inputs(observations)
        if changed:
            raise _unobservable('verification_inputs_changed', changed=changed[:20])
        moved = brain_delegation.repository_identity_moved(prepared['repository_identity'])
        if moved:
            raise _unobservable('repository_identity_moved', changed=moved[:20])
        brain_delegation.remember_repository_identity(service, prepared['repository_identity'])
        scope_binding = brain_scope_narrowing.publication(service, planning_job_id, request)
        brain_scope_narrowing.preserve(scope_binding, conversation, source, prepared['revised'])
        revision = service.graph.put_node('Conversation', prepared['payload'], {
            'creator': actor, 'amendment_of': conversation.id,
            **({'planning_job': planning_job_id} if planning_job_id else {})})
        service.graph.put_edge(revision.id, conversation.id, 'supersedes')
        try:
            return planner._advance(revision, prepared['parsed'], idea=None, planning_job_id=planning_job_id,
                prepared_mission=prepared['revised'], readiness=prepared['readiness'], preflight_findings=findings)
        except OracleError as error:
            if error.code != 'oracle.spec_readiness_blocked':
                raise
            # Controls are valid but the retained spec is not ready. Persist
            # the choices and the exact blocker; publish no Mission or approval.
            continuation = {'kind': CONTINUATION_KIND, 'source_mission_id': source.id,
                'conversation_id': revision.id, 'readiness': error.detail,
                'message': 'Planning controls were recorded. Inspect the readiness findings and replan '
                           'this conversation before requesting approval. No ready Mission was published.'}
            event = service.graph.put_node('Event', continuation, {'creator': actor})
            service.graph.put_edge(revision.id, event.id, 'produced')
            return {'state': 'PLANNING', 'conversation_id': revision.id,
                    'message': continuation['message'], 'planning_continuation': continuation}


def amend(service, planner, *, conversation_id, message, actor, amendments,
          expected_conversation_id, planning_job_id=None):
    return publish(service, planner, prepare(service, planner, conversation_id=conversation_id,
        message=message, actor=actor, amendments=amendments,
        expected_conversation_id=expected_conversation_id, planning_job_id=planning_job_id))
