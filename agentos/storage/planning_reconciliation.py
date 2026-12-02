"""Settle fenced planning publications without calling a provider or executing work.

The original attempt and its uncertainty remain in history. A new, terminal
attempt records what native state proves. Provider usage may remain unknown;
absence of a Mission is never evidence that a provider call did not happen.
"""

import json
import sys

from agentos.ids import utc_now
from agentos.mission import mission_digest
from .commands import execute
from .database import StorageError, require_project
from .job_history import record, renewed_since
from .node_reads import select

SETTLED_WITHOUT_PROPOSAL = 'planning.reconciled_without_proposal'
PARTIAL = 'storage.planning_partial_publication'
CLAIMED_ELSEWHERE = 'queued_idea.already_planned'
KINDS = frozenset({'new_idea', 'planning', 'plan_queued_idea', 'reply'})
ADOPTION_REFUSALS = frozenset({'storage.planning_view_stale', 'storage.planning_view_conflict'})
#: gate_reissue.ACTOR: a system-authored reply names this actor, not a
#: principal. Only the principal that accepted it may reconcile it
#: (2026-11-02: a corrective reply cut by a release stayed unreconcilable).
SYSTEM_ACTOR = 'agentos'
#: Startup recovery settles and retries, once per job, an attempt a restart
#: fenced after its claim's dispatch guard and before its worker's dispatch fact.
RESTART_RECOVERY = 'restart_fenced_before_dispatch'
#: The retry_reason of both attempts a restart recovery adds. Durable in the
#: job's attempts and history, it spends the job's one recovery allowance.
RECOVERY_PREFIX = 'restart recovery: '
SETTLED_REASON = RECOVERY_PREFIX + 'settled attempt {} fenced before dispatch'
INELIGIBLE = 'storage.planning_recovery_ineligible'
#: Facts read back from the fence; a longer history is an unknown outcome.
_HISTORY_LIMIT = 32


def _require_publishers(graph, conn, nodes, publishers_allowed):
    streams = {f'node:{node.id}' for node in nodes}
    publishers = conn.execute("SELECT stream,principal_id,position FROM journal WHERE workspace_id=%s "
        "AND project_id=%s AND kind='graph.node_created' AND stream=ANY(%s)",
        (graph.scope.workspace, graph.project, list(streams))).fetchall()
    if ({row['stream'] for row in publishers} != streams
            or any(row['principal_id'] not in publishers_allowed for row in publishers)):
        raise StorageError('storage.planning_publication_principal_mismatch')
    return {row['stream']:row for row in publishers}


def _continuation_sequence(graph, job, conn, head_fact, event_fact, edge):
    started = conn.execute("SELECT position,principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='job.started' AND version<=%s ORDER BY position DESC LIMIT 1",
        (graph.scope.workspace, graph.project, f"job:{job['id']}", job['version'])).fetchone()
    link = conn.execute("SELECT position,principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='graph.edge_created' AND version=0",
        (graph.scope.workspace, graph.project, f'edge:{edge.id}')).fetchone()
    if (not started or not link or started['principal_id'] != head_fact['principal_id']
            or link['principal_id'] != head_fact['principal_id']
            or not started['position'] < head_fact['position'] < event_fact['position']
            < link['position'] < job['source_position']):
        raise StorageError('storage.planning_partial_publication')


def _blocked_readiness(readiness):
    return isinstance(readiness, dict) and all(
        isinstance(readiness.get(key), list) and readiness[key] and all(
            isinstance(check, dict) and check.get('severity') == 'blocking' and check.get('id')
            for check in readiness[key])
        for key in ('first_blocking_checks', 'post_correction_blocking_checks'))


def _amendment_continuation(graph, job, request, head, conn, publishers_allowed, publisher):
    """Recognize only a completed, request-bound control/readiness publication."""
    from agentos.errors import ServiceError
    from agentos.planning_amendments import CONTINUATION_KIND, _source_mission, validate_request
    expected = request.get('expected_conversation_id')
    try:
        changes = validate_request(request.get('amendments'), expected)
    except ServiceError as error:
        raise StorageError('storage.planning_partial_publication') from error
    parents = [node for _, node in graph.neighbors(head.id, edge_type='supersedes')]
    last = list(head.payload.get('turns') or [{}])[-1]
    events = [(edge, node) for edge, node in graph.neighbors(head.id, edge_type='produced')
              if node.type == 'Event' and node.payload.get('kind') == CONTINUATION_KIND]
    actor = str(publisher['principal_id'])
    if (job['kind'] != 'reply' or len(parents) != 1 or parents[0].type != 'Conversation'
            or parents[0].id != expected or head.provenance.get('amendment_of') != expected
            or head.provenance.get('creator') != actor
            or last.get('kind') != 'planning_amendment' or last.get('role') != actor
            or last.get('amendments') != changes or last.get('text') != request.get('message')
            or graph.conversation_root(request.get('conversation_id')) != graph.conversation_root(expected)
            or len(events) != 1):
        raise StorageError('storage.planning_partial_publication')
    edge, event = events[0]
    published = _require_publishers(graph, conn, [event], publishers_allowed)
    event_fact = published[f'node:{event.id}']
    if event_fact['principal_id'] != publisher['principal_id']:
        raise StorageError('storage.planning_publication_principal_mismatch')
    _continuation_sequence(graph, job, conn, publisher, event_fact, edge)
    try:
        source = _source_mission(graph, parents[0])
    except ServiceError as error:
        raise StorageError('storage.planning_partial_publication') from error
    evidence = event.payload
    readiness = evidence.get('readiness')
    phases, scope = changes.get('phase_controls', {}), changes.get('scope', {})
    recorded = head.payload.get('planning_scope_controls') or {}
    if any((head.payload.get('engine_mix') or {}).get(phase) != phases[field]
           for field, phase in (('execution_engine', 'execution'), ('review_engine', 'review')) if field in phases):
        raise StorageError('storage.planning_partial_publication')
    if any(recorded.get(field) != ({**source.payload['limits'], **value} if field == 'limits' else value)
           for field, value in scope.items()):
        raise StorageError('storage.planning_partial_publication')
    if (evidence.get('conversation_id') != head.id or evidence.get('source_mission_id') != source.id
            or event.provenance.get('creator') != actor or not _blocked_readiness(readiness)
            or not isinstance(evidence.get('message'), str) or not evidence['message']):
        raise StorageError('storage.planning_partial_publication')
    return {'state':'PLANNING', 'conversation_id':head.id, 'message':evidence['message'],
            'planning_continuation':dict(evidence)}


def _job_authority(graph, conn, job, request):
    facts = conn.execute("SELECT kind,principal_id FROM journal WHERE workspace_id=%s "
        "AND project_id=%s AND stream=%s AND kind IN ('job.accepted','job.started') AND version<=%s",
        (graph.scope.workspace, graph.project, f"job:{job['id']}", job['version'])).fetchall()
    owners = [row['principal_id'] for row in facts if row['kind'] == 'job.accepted']
    publishers = {row['principal_id'] for row in facts if row['kind'] == 'job.started'}
    actor = request.get('actor')
    system = actor == SYSTEM_ACTOR and owners == [graph.scope.principal]
    if len(owners) != 1 or not publishers or (actor != str(owners[0]) and not system):
        raise StorageError('storage.planning_reconciliation_identity_unproven')
    if graph.scope.principal != owners[0]:
        member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
            'AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace, graph.project, graph.scope.principal)).fetchone()
        if member is None or member['role'] != 'owner':
            raise StorageError('storage.planning_reconciliation_principal_mismatch')
    return owners[0], publishers


def _claimed_idea(graph, job):
    """The Idea a job claims: its association, or the Idea a direct submission wrote."""
    if job.get('association_type') == 'idea':
        return job['association_id']
    if job.get('kind') in ('new_idea', 'planning'):
        return next((node.id for node in graph.planning_job_nodes('Idea', job['id'])), None)
    return None


def _release_owned_claim(graph, idea_id, job, actor):
    head = graph.head_of(idea_id)
    if (head.payload.get('status') == 'planning'
            and head.provenance.get('planning_job') == job['id']):
        node = graph.put_node('Idea', {**dict(head.payload), 'status': 'queued'},
            {'creator': actor, 'reconciled_planning_job': job['id']})
        graph.put_edge(node.id, head.id, 'supersedes')


def _claim_state(service, job):
    """(Idea, held by this job, held elsewhere) for the Idea this job claims."""
    idea_id = _claimed_idea(service.graph, job)
    if idea_id is None:
        return None, False, False
    head, lifecycle_ids = service.idea_queue.resolve_lifecycle(idea_id)
    planning = head.payload.get('status') == 'planning'
    owned = planning and head.provenance.get('planning_job') == job['id']
    return idea_id, owned, (planning and not owned) or service.idea_queue.has_live_mission_claim(lifecycle_ids)


def _release_claim(service, job, actor):
    """Re-queue only this job's own claim; another live claim is never touched."""
    idea_id, owned, elsewhere = _claim_state(service, job)
    if idea_id is None:
        return False, SETTLED_WITHOUT_PROPOSAL
    if elsewhere:
        return False, CLAIMED_ELSEWHERE
    if owned:
        _release_owned_claim(service.graph, idea_id, job, actor)
    return owned, SETTLED_WITHOUT_PROPOSAL


def _fenced_history(conn, graph, row):
    """The current attempt's steps from its claim to the current version, oldest first.

    A lease renewal advances a running attempt's version without a fact;
    each such version reads as a 'job.renewed' step, like a legacy renewal
    fact. None when the claim is not within _HISTORY_LIMIT versions or a
    version is missing for any other reason."""
    facts = conn.execute('SELECT version,kind,principal_id,body FROM journal WHERE workspace_id=%s '
        'AND project_id=%s AND stream=%s AND version<=%s AND version>%s ORDER BY version DESC LIMIT %s',
        (graph.scope.workspace, graph.project, f"job:{row['id']}", row['version'],
         row['version'] - _HISTORY_LIMIT, _HISTORY_LIMIT)).fetchall()
    history, expected, newer = [], row['version'], None
    for fact in facts:
        payload = json.loads(bytes(fact['body']))['payload']
        if payload.get('attempt') != row['current_attempt'] or fact['version'] > expected or fact['version'] < expected and (
                newer is None or not renewed_since(payload, newer)):
            return None
        history[0:0] = [(fact['kind'], payload.get('detail') or {}, fact['principal_id'])] + [
            ('job.renewed', {}, None)] * (expected - fact['version'])
        if fact['kind'] == 'job.started':
            return history
        expected, newer = fact['version'] - 1, payload
    return None


def restart_fenced(conn, graph, row, claimant):
    """Prove from history that a restart fenced this attempt before its handler ran.

    Only a complete history holding the claim by ``claimant``, its dispatch
    guard, lease renewals and the lease-expiry fence proves it. A dispatch
    fact, any other fact, a gap, a restore fence or an unguarded claim is an
    unknown outcome: None. A missing Conversation or Mission proves nothing.
    """
    from .planning_worker import DISPATCH_BOUNDARY, DISPATCH_GUARDED
    attempt = conn.execute('SELECT status,error_code,error_ref,result_ref,stream_ref FROM job_attempts '
        'WHERE workspace_id=%s AND job_id=%s AND attempt=%s',
        (graph.scope.workspace, row['id'], row['current_attempt'])).fetchone()
    history = _fenced_history(conn, graph, row)
    if (dict(attempt or {}) != {'status': 'error', 'error_code': 'worker_outcome_unknown', 'error_ref': None,
                                'result_ref': None, 'stream_ref': None} or history is None or len(history) < 3):
        return None
    (started, _, claimed_by), (guard, boundary, guarded_by), *renewals, (fence, detail, _) = history
    if (started != 'job.started' or guard != DISPATCH_GUARDED or claimed_by != claimant or guarded_by != claimant
            or boundary != {'boundary': DISPATCH_BOUNDARY, 'attempt': row['current_attempt']}
            or fence != 'job.expired' or detail or any(kind != 'job.renewed' for kind, _, _ in renewals)):
        return None
    return {'boundary': DISPATCH_BOUNDARY, 'claimed_version': row['version'] - len(history) + 1,
            'fenced_version': row['version'], 'lease_renewals': len(renewals)}


def _restart_recovery(service, conn, row, owner):
    """The automatic recovery this fenced attempt is owed; otherwise refuse with INELIGIBLE."""
    from agentos.errors import ServiceError
    from .job_service import retry_allowed
    graph = service.graph
    proof = restart_fenced(conn, graph, row, owner) if owner == graph.scope.principal else None
    spent = conn.execute("SELECT 1 FROM job_attempts WHERE workspace_id=%s AND job_id=%s "
        "AND retry_kind='auto' AND retry_reason LIKE %s LIMIT 1",
        (graph.scope.workspace, row['id'], RECOVERY_PREFIX + '%')).fetchone()
    if (proof is None or spent is not None or graph.planning_job_nodes('Conversation', row['id'])
            or select(graph, 'Mission', provenance={'planning_job': row['id']}, limit=1)
            or _claim_state(service, row)[2]):
        raise StorageError(INELIGIBLE)
    try:
        retry_allowed(conn, graph, row['id'])
    except (StorageError, ServiceError) as error:
        raise StorageError(INELIGIBLE) from error
    return {'reason': RESTART_RECOVERY, 'original_attempt': row['current_attempt'], **proof}


def _retained_question(result, heads):
    """A recovered PLANNING view is kept only while its head asks a question."""
    if result is None:
        return None
    node = heads[0]
    last = list(node.payload.get('turns') or [{}])[-1].get('text', '')
    try:
        question = json.loads(last).get('kind') == 'question'
    except (ValueError, AttributeError):
        question = False
    return result if question or (node.payload.get('planning_interview') or {}).get('question_batch') else None


def _rebuilt(graph, mission, row):
    """An adopted Mission is authoritative; its result is read, never replanned."""
    payload = dict(mission.payload)
    conversation = row.get('conversation_id')
    turns = graph.require(conversation).payload.get('turns') if conversation else None
    return {'state': 'SPEC_READY', 'conversation_id': conversation, 'mission_id': mission.id,
            'decision_id': row.get('decision_id'), 'message': list(turns or [{}])[-1].get('text', ''),
            'mission': payload, 'mission_digest': mission_digest(payload)}


def _continued(graph, continuation, head):
    """A continuation never produced is rolled back; any other mismatch refuses."""
    from agentos.planning_amendments import CONTINUATION_KIND
    try:
        return continuation(head)
    except StorageError as error:
        if str(error) != PARTIAL or any(
                node.type == 'Event' and node.payload.get('kind') == CONTINUATION_KIND
                for _, node in graph.neighbors(head.id, edge_type='produced')):
            raise
        return None


def _proposers(graph, missions, heads):
    """Current Conversations proposing only this job's unadopted Missions.

    Such a proposal is the job's own partial publication: left current, it
    would hold the Idea's claim for a Mission no row ever adopted.
    """
    own, found = {node.id for node in missions}, {node.id: node for node in heads}
    for mission in missions:
        for _, node in graph.neighbors(mission.id, edge_type='proposes', direction='in'):
            if _proposes_only(graph, node, own):
                found.setdefault(node.id, node)
    return list(found.values())


def _proposes_only(graph, node, own):
    proposed = {m.id for _, m in graph.neighbors(node.id, edge_type='proposes') if m.type == 'Mission'}
    return (node.type == 'Conversation' and node.payload.get('status') != 'failed' and proposed <= own
            and not graph.neighbors(node.id, edge_type='supersedes', direction='in'))


def _roll_back(graph, job, heads, actor, code=SETTLED_WITHOUT_PROPOSAL):
    for head in heads:
        failed = graph.put_node('Conversation', {**dict(head.payload), 'status': 'failed',
            'planning_failure': {'code': code, 'detail': head.id}},
            {'creator': actor, 'planning_job': job['id'], 'reconciled_planning_job': job['id']})
        graph.put_edge(failed.id, head.id, 'supersedes')
    return [head.id for head in heads]


def _adopted(graph, head):
    """Whether ``head`` is its conversation's bound revision. A refused re-absorb
    of an adopted head must leave it alone (2026-11-02: the service proof's
    stale re-absorb retired the adopted revision). Unknown reads as adopted:
    an orphan left in place is recoverable, a retired good revision is not."""
    from .conversations import ConversationStore
    try:
        binding = ConversationStore(graph.database).get(
            graph.scope, graph.project, graph.conversation_root(head.id))
    except StorageError:
        return True
    return bool(binding) and binding.get('revision_id') == head.id


def roll_back_refused_adoption(graph, view, code, *, actor):
    """Retire a refused publication with append-only, idempotent graph writes."""
    mission = view.get('mission_id')
    with graph.transaction():
        head = graph.require(view['conversation_id'])
        adopted = _adopted(graph, head)
        if not adopted and not graph.neighbors(head.id, edge_type='supersedes', direction='in'):
            _roll_back(graph, {'id': head.provenance.get('planning_job')}, [head], actor, code)
        if mission and not graph.mission_rows(mission_id=mission, tolerate_missing=True):
            for _, decision in graph.neighbors(mission, edge_type='decides', direction='in'):
                if decision.type == 'Decision' and not graph.neighbors(
                        decision.id, edge_type='answers', direction='in'):
                    answer = graph.put_node('Answer', {'choice': 'withdrawn',
                        'reason': f'planning adoption refused: {code}', 'approver': actor}, {'creator': actor})
                    graph.put_edge(answer.id, decision.id, 'answers')
    return {'disposition': 'refused_adoption_rolled_back', 'rolled_back_conversation_ids': [] if adopted else [head.id],
            'rolled_back_mission_ids': [mission] if mission else [], 'idea_requeued': False}


def _adopt_recovered(graph, result, missions, actor, absorb):
    if absorb:
        try:
            graph.absorb_planner_view(graph.conversation_root(result['conversation_id']), result, utc_now())
        except StorageError as error:
            if str(error) not in ADOPTION_REFUSALS:
                raise
            return None, str(error), roll_back_refused_adoption(graph, result, str(error), actor=actor)
    evidence = {'disposition': 'publication_recovered', 'rolled_back_conversation_ids': [],
                'rolled_back_mission_ids': [node.id for node in missions if node.id != result.get('mission_id')],
                'idea_requeued': False}
    return result, None, evidence


def settle(service, job, *, actor, verify=None, continuation=None):
    """Classify what a fenced planning job published and apply the settlement.

    Graph-only: ``actor`` authors every settlement write, ``verify`` receives
    every node the job published before any write, and ``continuation``
    (amendment replies) maps the Conversation head to its recorded result.
    Returns ``(result, error_code, evidence)``; nothing is replanned.
    """
    graph = service.graph
    conversations = [node for node in graph.planning_job_nodes('Conversation', job['id'])
                     if node.provenance.get('reconciled_planning_job') != job['id']]
    missions = select(graph, 'Mission', provenance={'planning_job': job['id']}, limit=100)
    if verify is not None:
        verify([*conversations, *missions])
    heads = [n for n in conversations if n.payload.get('status') != 'failed'
             and not graph.neighbors(n.id, edge_type='supersedes', direction='in')]
    if len(heads) > 1:
        raise StorageError('storage.planning_publication_ambiguous')
    result = service.planner.completed_job(job['id']) if heads else None
    rows = {node.id: graph.mission_rows(mission_id=node.id, tolerate_missing=True) for node in missions}
    adopted = [node for node in missions if rows[node.id]]
    absorb = True
    if result is not None and result.get('mission_id'):
        if (result['mission_id'] not in rows
                or any(node.id != result['mission_id'] for node in adopted)):
            raise StorageError('storage.planning_publication_ambiguous')
        mission = next(node for node in missions if node.id == result['mission_id'])
        if result.get('mission_digest') != mission_digest(dict(mission.payload)):
            raise StorageError('storage.planning_publication_digest_mismatch')
    elif adopted:
        if len(adopted) > 1:
            raise StorageError('storage.planning_publication_ambiguous')
        result, absorb = _rebuilt(graph, adopted[0], rows[adopted[0].id][0]), False
    elif result is not None and not missions and continuation is not None:
        result = _continued(graph, continuation, heads[0])
    elif result is not None and result.get("state") == "PROJECT_PLANNED":
        pass  # the project and its children were written with the settled Conversation
    else:
        result = _retained_question(result, heads)
    if result is None:
        # A Conversation or Mission without a usable proposal is rolled back.
        rolled = _roll_back(graph, job, _proposers(graph, missions, heads), actor)
        requeued, error = _release_claim(service, job, actor)
        evidence = {'disposition': 'partial_publication_rolled_back' if heads or missions
                    else 'fenced_without_proposal', 'rolled_back_conversation_ids': rolled,
                    'rolled_back_mission_ids': [node.id for node in missions], 'idea_requeued': requeued}
        return None, error, evidence
    return _adopt_recovered(graph, result, missions, actor, absorb)


def reconcile(jobs, job_id, *, expected_version, restart_recovery=False):
    """Idempotent, exact-version native settlement. Never launch or retry.

    ``restart_recovery`` settles only an attempt that restart_fenced proves
    never entered its handler, only into fenced_without_proposal, and only
    once per job; recover_restart_fenced queues its retry. Any other outcome
    refuses with INELIGIBLE and writes nothing.
    """
    from psycopg.types.json import Jsonb
    graph = jobs.graph
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError('storage.invalid_job_version')

    def mutate(conn):
        row = conn.execute('SELECT j.*,a.error_code FROM job_current j JOIN job_attempts a '
            'ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
            'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
            (graph.scope.workspace, graph.project, job_id)).fetchone()
        if (row is None or row['version'] != expected_version or row['status'] != 'error'
                or row['kind'] not in KINDS or row['error_code'] != 'worker_outcome_unknown'):
            raise StorageError('storage.planning_reconciliation_ineligible')
        from .effect_guard import check
        check('job.reconcile', {'job_id': job_id, 'expected_version': expected_version}, job_id)
        request = jobs.blobs.read_json(row['request_ref'])
        owner, publishers = _job_authority(graph, conn, row, request)
        recovery = _restart_recovery(jobs.service, conn, row, owner) if restart_recovery else None
        published = {}

        def continuation(head):
            return _amendment_continuation(graph, row, request, head, conn, publishers,
                                           published[f'node:{head.id}'])
        # All planning writes use require_running before commit. This terminal
        # attempt is fenced already; the workspace writer lock serializes any
        # competing adoption/retry with the observations and settlement below.
        result, error, settled = settle(jobs.service, row, actor=str(graph.scope.principal),
            verify=lambda nodes: published.update(_require_publishers(graph, conn, nodes, publishers)),
            continuation=continuation if 'amendments' in request else None)
        if recovery is not None and (result is not None or error != SETTLED_WITHOUT_PROPOSAL
                                     or settled['disposition'] != 'fenced_without_proposal'):
            raise StorageError(INELIGIBLE)
        evidence = {'job_id': job_id, 'previous_attempt': row['current_attempt'],
            'request_ref': row['request_ref'], 'previous_version': expected_version, **settled,
            'provider_outcome': 'not_inferred' if recovery is None else 'not_called', 'provider_called': False,
            'job_owner': str(owner), 'reconciled_by': str(graph.scope.principal),
            'work_launched': False, **({} if recovery is None else {'automatic_recovery': recovery})}
        retry_kind, reason = (('manual', f"native reconciliation: {settled['disposition']}") if recovery is None
            else ('auto', SETTLED_REASON.format(row['current_attempt'])))
        reference = jobs.blobs.put_json(result) if result else None
        # Every settled attempt keeps its evidence, so its disposition stays
        # readable whether the publication was recovered or rolled back.
        error_ref = jobs.blobs.put_json(evidence)
        conn.execute('UPDATE jobs SET current_attempt=current_attempt+1,version=version+1,'
            'claim_token=NULL,lease_until=NULL,result_ref=%s WHERE workspace_id=%s AND id=%s',
            (Jsonb(reference) if reference else None, graph.scope.workspace, job_id))
        conn.execute('INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,'
            'finished_at,result_ref,error_code,error_ref,retry_reason,retry_kind) '
            "VALUES(%s,%s,%s,%s,%s,clock_timestamp(),%s,%s,%s,%s,%s)",
            (graph.scope.workspace, job_id, graph.project, row['current_attempt'] + 1,
             'done' if result else 'error', Jsonb(reference) if reference else None,
             error, Jsonb(error_ref), reason, retry_kind))
        record(conn, graph.scope, graph.project, job_id, 'job.reconciled', evidence)
        return {**evidence, 'result': result}

    body = {'job_id': job_id, 'expected_version': expected_version}
    if restart_recovery:
        # Its own key: a manual settlement replays, never collides with, this one.
        body['restart_recovery'] = True
    return execute(graph.database, graph.scope, graph.project, 'job.reconcile',
        f"{'restart:' if restart_recovery else ''}{job_id}:{expected_version}", body, mutate)


#: Planning jobs of this principal a restart recovery may act on: an attempt
#: fenced at its current version after a guarded claim, or a recovery
#: settlement whose retry a restart kept from being queued.
RECOVERY_QUERY = """WITH candidates AS MATERIALIZED (
 SELECT j.workspace_id,j.project_id,j.id,j.kind,j.association_type,j.association_id,j.version,
 j.current_attempt,a.error_code FROM job_current j
 JOIN job_attempts a ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt
 WHERE j.workspace_id=%s AND j.project_id=%s AND j.status='error' AND j.kind=ANY(%s) AND j.dismissed_at IS NULL
 AND (a.error_code='worker_outcome_unknown' AND a.error_ref IS NULL AND NOT EXISTS (SELECT 1 FROM job_attempts p
  WHERE p.workspace_id=j.workspace_id AND p.job_id=j.id AND p.retry_kind='auto' AND p.retry_reason LIKE %s)
  OR a.error_code=%s AND a.retry_kind='auto' AND a.retry_reason LIKE %s)
)
SELECT c.id,c.kind,c.association_type,c.association_id,c.version,c.current_attempt,c.error_code
FROM candidates c WHERE EXISTS (
 SELECT 1 FROM journal e WHERE e.workspace_id=c.workspace_id AND e.project_id=c.project_id
 AND e.stream='job:'||c.id AND e.kind='job.accepted' AND e.principal_id=%s OFFSET 0
) AND EXISTS (
 SELECT 1 FROM journal e WHERE e.workspace_id=c.workspace_id AND e.project_id=c.project_id
 AND e.stream='job:'||c.id AND e.kind='job.dispatch_guarded' AND e.version>=c.version-%s OFFSET 0
) ORDER BY c.id LIMIT 100"""


def _owed(service, conn, row):
    """Read-only precheck, so an ineligible attempt costs no write on each pass."""
    try:
        return bool(_restart_recovery(service, conn, row, service.graph.scope.principal))
    except Exception as error:  # unknown is ineligible; one job never stops the pass
        _left(row, error)
        return False


def _left(row, error):
    """Name a job a pass left for manual recovery, unless it was ineligible or another pass moved it."""
    if str(error) not in {INELIGIBLE, 'storage.job_retry_refused', 'storage.job_retry_version_conflict'}:
        print(f'planning restart recovery left {row["id"]}: {type(error).__name__}: {error}',
              file=sys.stderr, flush=True)


def recover_restart_fenced(jobs):
    """Settle each attempt a restart fenced before dispatch and queue its one retry.

    One bounded page per pass. The settlement proves eligibility again under
    the writer lock, so a repeated or concurrent pass settles at most once
    and the retry's exact version queues at most one attempt. A settlement
    whose retry a restart interrupted is retried by the next pass. A refusal
    leaves the attempt for manual recovery. Returns what was queued.
    """
    graph = jobs.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute(RECOVERY_QUERY, (graph.scope.workspace, graph.project, sorted(KINDS),
            RECOVERY_PREFIX + '%', SETTLED_WITHOUT_PROPOSAL, SETTLED_REASON.format('%'),
            graph.scope.principal, _HISTORY_LIMIT)).fetchall()
        fenced = {row['id'] for row in rows if row['error_code'] == 'worker_outcome_unknown'
                  and _owed(jobs.service, conn, row)}
    queued = []
    for row in rows:
        version, original = row['version'], row['current_attempt'] - 1
        try:
            if row['error_code'] == 'worker_outcome_unknown':
                if row['id'] not in fenced:
                    continue
                reconcile(jobs, row['id'], expected_version=version, restart_recovery=True)
                version, original = version + 1, row['current_attempt']
            jobs.retry(row['id'], launch=False, expected_version=version, retry_kind='auto',
                       reason=f'{RECOVERY_PREFIX}retry of attempt {original}')
        except Exception as exc:  # one job's refusal never stops the pass
            _left(row, exc)
            continue
        queued.append({'job_id': row['id'], 'original_attempt': original, 'reason': RESTART_RECOVERY})
    return queued
