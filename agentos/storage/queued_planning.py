"""Plan a queued Idea using native claims and the existing planner."""

from agentos.errors import ServiceError
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleError
from agentos.roles import resolve_role
from .idea_planning_claims import claim, claim_submitted, release
from .database import StorageError


def planning_root(service, recorded: str) -> str:
    """The checkout planning observes for an Idea on this host.

    Ideas queued on another host record that host's checkout path
    (``/Users/.../agent-os-v1`` on the Mac); on the core that path does not
    exist and the planner refused with repository.not_git (2026-10-13, three
    jobs, and the Brain stopped planning). When the recorded path is absent
    here, the host's enrolled checkout of the Idea's project stands in; the
    recorded path is kept when it exists so a host with the checkout plans
    exactly where it did before.
    """
    import os
    if os.path.isdir(recorded):
        return recorded
    from .brain_binding import resident_repo_root
    return str(resident_repo_root(service, preferred=recorded))


def _planner(service, engine, role, planning_job_id, execution_engine, review_engine):
    attempt = service.graph._planning_attempt
    if attempt is None or attempt.job_id != planning_job_id:
        raise StorageError('storage.planning_attempt_required')
    resolve_role(role, phase='execution')
    service.check_engine_mix(engine=engine, execution_engine=execution_engine, review_engine=review_engine)
    return Planner(service.graph, service.transports,
        execution_engines=service._planning_execution_engines(execution_engine),
        quota_fallback=service._planning_quota_fallback)


def _planned(service, planner, planning_job_id, claim_idea, start):
    """Claim an Idea, plan it, and re-queue it when the turn leaves no proposal."""
    # A retained completion may be adopted after an explicitly reconciled retry.
    recovered = planner.completed_job(planning_job_id)
    if recovered is not None:
        service._absorb_planner_view(recovered)
        return recovered
    queued, planning = claim_idea()
    try:
        root, _, _ = service.idea_lifecycle(queued.id)
        view = start(queued, {'work_id': f'idea-{root.id}', 'revision_id': queued.id,
                              'revision_digest': queued.digest})
    except Exception as exc:
        recovered = planner.completed_job(planning_job_id)
        if not recovered or recovered.get('state') != 'SPEC_READY' or not recovered.get('decision_id'):
            release(service.graph, queued, planning, planning_job_id, exc)
        raise
    service._absorb_planner_view(view)
    settle_satisfied(service, view, planning_job_id)
    return view


#: Another path settles the Idea: it is retired, a live Build holds it, or
#: another planning job claims it.
SATISFIED_SKIPS = frozenset({'idea.already_retired', 'idea.mission_active', 'idea.planning_active',
                             'idea.requirements_open'})


def _retire_satisfied(graph, idea_id, message, **options):
    """Retire an Idea a planner found satisfied, when its words cover every open requirement.

    The planner is held to that rule against its conversation's ledger. The
    Idea head can record more open requirements than the conversation did, and
    retiring it then would drop them.
    """
    import re
    from agentos.idea_requirements import remaining
    from .ideas import read_lifecycle, retire
    head, _ = read_lifecycle(graph, idea_id)
    unnamed = [identity for identity in remaining(head.payload) if not re.search(rf'\b{identity}\b', message)]
    if unnamed:
        raise ServiceError('idea.requirements_open', unnamed)
    return retire(graph, idea_id, message.strip() or 'already satisfied', **options)


def settle_satisfied(service, view, planning_job_id):
    """Retire the Idea a planning turn found already delivered.

    The SQLite runner retires it in Jobs._finish. The native runner returned
    the view and left the Idea claimed in planning with nothing to move it:
    12 of 26 stranded Ideas on 2026-11-09.
    """
    if not isinstance(view, dict) or view.get('state') != 'ALREADY_SATISFIED' or not view.get('idea_id'):
        return
    try:
        _retire_satisfied(service.graph, str(view['idea_id']), str(view.get('message') or ''),
                          actor='oracle', planning_job_id=planning_job_id)
    except ServiceError as exc:
        if exc.code not in SATISFIED_SKIPS:
            raise


def reply(service, *, conversation_id, planning_job_id=None, **request):
    """Reply in a planning conversation and settle its Idea like a first plan.

    A reply the planner refused (oracle.proposal_incomplete and the other
    definite refusals) left the Idea claimed in planning: 6 of 26 stranded
    Ideas on 2026-11-09. It returns to the queue with the failure recorded,
    as a refused first plan does, unless a live Build still holds it.
    """
    try:
        view = service.reply(conversation_id=conversation_id, planning_job_id=planning_job_id, **request)
    except (OracleError, ServiceError) as exc:
        from .planning_failures import REFUSAL_CODES
        if request.get('amendments') is None and exc.code in REFUSAL_CODES:
            release_conversation(service.graph, conversation_id, planning_job_id, exc)
        raise
    settle_satisfied(service, view, planning_job_id)
    return view


def release_conversation(graph, conversation_id, job_id, error):
    """Return a conversation's Idea to the queue when no live Build holds it."""
    from agentos import idea_claims
    from agentos.idea_queue import IdeaQueue
    from agentos.intent_trace import resolve_conversation_idea
    from agentos.transitions import FINAL_STATES
    from .idea_planning_claims import IdeaGraph
    from .ideas import lifecycle
    idea = resolve_conversation_idea(graph, graph.head_of(conversation_id))
    if idea is None:
        return False
    with graph.transaction() as tx:
        head, ids = lifecycle(tx, idea.id)
        if head.payload.get('status') != 'planning':
            return False
        bounded = IdeaGraph(tx)
        # The open conversation is the stuck claim itself; only a live Build counts.
        if any(bounded.mission_state(node.id) not in FINAL_STATES
               for conversation in idea_claims.current_idea_conversations(bounded, ids)
               for _, node in bounded.neighbors(conversation.id, edge_type='proposes', direction='out')
               if node.type == 'Mission'):
            return False
        queued = [node for _, node in bounded.neighbors(head.id, edge_type='supersedes')
                  if node.type == 'Idea' and node.payload.get('status') == 'queued']
        if len(queued) != 1:
            return False
        # An earlier job wrote the open conversation, so release() would leave
        # it current and the Idea still claimed: fail every current one here.
        actor = str(graph.scope.principal)
        IdeaQueue(bounded, mission_row=lambda identity: None).record_failed_conversations(
            queued[0].id, planning_job_id=None, error=error, actor=actor)
        requeued = tx.put_node('Idea', {**dict(queued[0].payload), 'status': 'queued'},
            {'creator': actor, 'planning_job': job_id, 'recovered_planning_claim': head.id})
        tx.put_edge(requeued.id, head.id, 'supersedes')
    return True


def run(service, idea_id, engine, *, actor='agent', stream_path=None, role=None,
        planning_job_id=None, execution_engine=None, review_engine=None,
        managed_planning_source=False, refresh_planning_snapshot=False, planning_goal=''):
    planner = _planner(service, engine, role, planning_job_id, execution_engine, review_engine)

    def start(queued, binding):
        snapshot = None
        repo_root = planning_root(service, str(queued.payload['repository_root']))
        if managed_planning_source:
            if not planning_job_id:
                raise ServiceError('planning.job_id_required')
            from agentos.repositories import RepositoryRegistry
            snapshot = RepositoryRegistry(service.state_root).prepare_planning_snapshot(
                repo_root, planning_job_id)
        return planner.start(idea_text=str(queued.payload['text']) + planning_goal,
            repo_root=repo_root, engine=engine,
            actor=str(service.graph.scope.principal), stream_path=stream_path,
            source_idea=queued, work_binding=binding,
            planning_snapshot=snapshot, refresh_planning_snapshot=refresh_planning_snapshot,
            role=role, planning_job_id=planning_job_id,
            execution_engine=execution_engine, review_engine=review_engine)
    return _planned(service, planner, planning_job_id,
                    lambda: claim(service.graph, idea_id, planning_job_id), start)


def run_submitted(service, *, idea_text, repo_root, engine='codex', actor='agent', stream_path=None,
                  role=None, planning_job_id=None, execution_engine=None, review_engine=None):
    """Plan a directly submitted idea as an ordinary queued Idea.

    A direct submission (``new_idea``) used to write an Idea with no status
    and no ``repository_root``. When its planning turn failed, nothing put it
    in the queue, so it left every queue view (56 Ideas, 2026-10-10 to
    2026-10-13). It now writes a queued Idea with its planning claim, and a
    failed turn re-queues it like any queued Idea.
    """
    planner = _planner(service, engine, role, planning_job_id, execution_engine, review_engine)
    return _planned(service, planner, planning_job_id,
        lambda: claim_submitted(service.graph, idea_text, repo_root, planning_job_id),
        lambda queued, binding: planner.start(idea_text=idea_text, repo_root=repo_root, engine=engine,
            actor=str(service.graph.scope.principal), stream_path=stream_path,
            source_idea=queued, work_binding=binding, role=role, planning_job_id=planning_job_id,
            execution_engine=execution_engine, review_engine=review_engine))


PLANNING_KINDS = ('plan_queued_idea', 'new_idea', 'planning', 'reply')


def _planning_heads(graph):
    """Every current Idea head left in planning.

    Superseded revisions keep their planning status and outnumber the heads
    (1,460 to 42 on 2026-11-10), so one page of the newest planning revisions
    hid every older stranded head from the pass.
    """
    from .node_reads import iter_select
    from .projections import idea_live_families
    families = idea_live_families(graph)
    if families is not None:
        heads = [families.nodes[node_id] for node_id in families.heads if node_id in families.nodes]
        return sorted((node for node in heads if node.payload.get('status') == 'planning'), key=lambda node: node.id)
    return [node for node in iter_select(graph, 'Idea', payload={'status': 'planning'}, newest_first=False)
            if not graph.neighbors(node.id, edge_type='supersedes', direction='in')]


def settle_stranded(graph, blobs):
    """Apply both settlement rules to Ideas already left claimed in planning.

    The newest planning job of each such Idea decides: an ALREADY_SATISFIED
    result retires it, a refused reply returns it to the queue, and so does a
    retried reply that only handed back the refused proposal. A running job,
    a live Build or any other outcome leaves it for its own path. Returns the
    settled Idea ids.
    """
    from .planning_failures import REFUSAL_CODES
    settled = []
    for head in _planning_heads(graph):
        job = _newest_planning_job(graph, head)
        if job is None or job['status'] not in ('done', 'error'):
            continue
        if job['status'] == 'done':
            view = blobs.read_json(job['result_ref']) if job['result_ref'] else None
            if not isinstance(view, dict):
                continue
            if view.get('state') != 'ALREADY_SATISFIED':
                if _refused_proposal(graph, job, view, REFUSAL_CODES) and release_conversation(
                        graph, job['association_id'], job['id'], ServiceError(
                            job['prior_error_code'], 'settled after the retry returned the refused proposal')):
                    settled.append(head.id)
                continue
            try:
                _retire_satisfied(graph, head.id, str(view.get('message') or ''), actor='oracle')
            except ServiceError as exc:
                if exc.code not in SATISFIED_SKIPS:
                    raise
                continue
            settled.append(head.id)
        elif (job['kind'] == 'reply' and _refusal_code(blobs, job) in REFUSAL_CODES
              and job['association_type'] == 'conversation'
              and release_conversation(graph, job['association_id'], job['id'], ServiceError(
                  _refusal_code(blobs, job), 'settled after the reply was refused'))):
            settled.append(head.id)
    return settled


def _refusal_code(blobs, job):
    """The planner's own code for a failed job.

    A refusal that failed before its code joined REFUSAL_CODES is stored as
    worker_outcome_unknown; its stored detail still names the planner's code.
    """
    if job['error_code'] != 'worker_outcome_unknown' or not job['error_ref']:
        return job['error_code']
    detail = blobs.read_json(job['error_ref'])
    return detail.get('code') if isinstance(detail, dict) else None


def _refused_proposal(graph, job, view, refusal_codes):
    """Whether a done reply only handed back the proposal its first attempt refused.

    The refused attempt had already written its proposal turn, so the automatic
    retry adopted that conversation as its result and spent no new turn: the job
    reads done, no Build exists, and nothing else would move the Idea.
    """
    if (job['kind'] != 'reply' or job['association_type'] != 'conversation'
            or job['prior_error_code'] not in refusal_codes or view.get('state') != 'PLANNING'):
        return False
    conversation = graph.head_of(str(view.get('conversation_id') or '')) if view.get('conversation_id') else None
    turns = conversation.payload.get('turns') if conversation is not None else None
    return bool(turns) and dict(turns[-1]).get('kind') == 'proposal' and not any(
        node.type == 'Mission' for _, node in graph.neighbors(conversation.id, edge_type='proposes', direction='out'))


def _newest_planning_job(graph, head):
    """The newest planning job of an Idea lifecycle or its conversations."""
    from .ideas import lifecycle
    with graph.transaction() as tx:
        _, ids = lifecycle(tx, head.id)
    family, frontier = set(ids), [node_id for node_id in ids]
    while frontier:
        found = []
        for node_id in frontier:
            for _, node in (graph.neighbors(node_id, edge_type='derived_from', direction='in')
                            + graph.neighbors(node_id, edge_type='supersedes', direction='in')):
                if node.type == 'Conversation' and node.id not in family:
                    family.add(node.id)
                    found.append(node.id)
        frontier = found
    claims = {str(node.provenance.get('planning_job')) for node in map(graph.get, ids)
              if node is not None and node.provenance.get('planning_job')}
    with graph.database.read_snapshot(graph.scope) as conn:
        return conn.execute(
            "SELECT j.id,j.kind,j.association_type,j.association_id,j.result_ref,a.status,a.error_code,a.error_ref,"
            "(SELECT p.error_code FROM job_attempts p WHERE p.workspace_id=j.workspace_id AND p.job_id=j.id "
            "AND p.attempt=j.current_attempt-1) AS prior_error_code "
            "FROM jobs j JOIN job_attempts a ON a.workspace_id=j.workspace_id AND a.job_id=j.id "
            "AND a.attempt=j.current_attempt WHERE j.workspace_id=%s AND j.project_id=%s AND j.kind=ANY(%s) "
            "AND (j.association_id=ANY(%s) OR j.id=ANY(%s)) ORDER BY j.accepted_at DESC,j.id DESC LIMIT 1",
            (graph.scope.workspace, graph.project, list(PLANNING_KINDS), sorted(family), sorted(claims))).fetchone()
