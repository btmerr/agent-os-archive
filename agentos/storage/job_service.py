"""Run supported planning commands with attempt-bound native collaborators."""

from agentos.errors import ServiceError
from .database import StorageError
from .service_launch import bound_service, close_bound_service

KINDS = ('new_idea', 'planning', 'plan_queued_idea', 'reply', 'goal_acceptance', 'library_review', 'land', 'browser_act')


def submit_queued(service, jobs, request, meta):
    return jobs.submit(kind='plan_queued_idea', request=request, meta=meta, launch=False)


#: Retry refusals that describe the job's state, not a storage failure: the
#: API answers 409 with a planning code instead of 500 internal_error.
_RETRY_STATE_REFUSALS = {"storage.job_reconciliation_required": "planning.retry.reconciliation_required",
                         "storage.job_retry_refused": "planning.retry.refused",
                         "storage.job_retry_version_conflict": "planning.retry.version_conflict"}


def _retry_native(jobs, job_id):
    """Retry a native job, reconciling its fenced attempt first when that is
    all that stands in the way.

    An operator retrying a job killed by a core restart had to call reconcile
    and then retry, every time, with the exact version in between (a dozen
    such pairs on 2026-10-27). The retry now settles the fenced attempt
    itself, exactly as the automatic transient sweep does; a reconciliation
    that recovers a publication is the answer, not a reason to run again.
    """
    try:
        return jobs.retry(job_id, launch=False)
    except StorageError as exc:
        if str(exc) != "storage.job_reconciliation_required":
            raise
    view = jobs.get(job_id)
    if not (isinstance(view, dict) and view.get("reconciliation_required") is True
            and type(view.get("version")) is int):
        raise StorageError("storage.job_reconciliation_required")
    settled = jobs.reconcile_job(job_id, expected_version=view["version"])
    if isinstance(settled, dict) and settled.get("disposition") == "publication_recovered":
        return jobs.get(job_id)
    return jobs.retry(job_id, launch=False)


def retry_service_job(service, jobs, job_id):
    try:
        return _retry_native(jobs, job_id)
    except StorageError as exc:
        if str(exc) in _RETRY_STATE_REFUSALS:
            raise ServiceError(_RETRY_STATE_REFUSALS[str(exc)], job_id) from None
        raise


def invoke(service, kind, graph, request, job_id, stream):
    if kind == 'browser_act':
        from .browser_jobs import execute
        return execute(service, graph, request, job_id, stream)
    if kind == 'land':
        from .landing_jobs import execute
        return execute(service, graph, request, job_id, stream)
    if kind == 'library_review':
        from agentos.library_agent_review import run_review
        return run_review(service, graph, request, job_id, stream)
    native = service._native_reconcile.__self__
    bound = bound_service(service, native, graph, executor=service.executor)
    try:
        if kind == 'plan_queued_idea':
            from .planning_failures import preflight
            preflight(bound, request)
        method = 'new_idea' if kind == 'planning' else kind
        request.update(planning_job_id=job_id, stream_path=stream)
        if kind == 'goal_acceptance':
            from agentos.oracle.jobs import run_goal_acceptance
            return run_goal_acceptance(bound, **request)
        request['actor'] = str(graph.scope.principal)
        if kind == 'plan_queued_idea':
            request.pop('expected_revision_digest', None)
            prepare_managed(bound, request, job_id)
        if method == 'new_idea':
            # A direct submission is a queued Idea its own job claims.
            from .queued_planning import run_submitted
            return run_submitted(bound, **request)
        if method == 'reply':
            from .queued_planning import reply
            return reply(bound, **request)
        return getattr(bound, method)(**request)
    finally:
        close_bound_service(bound)


def managed_source(graph, state_root, idea_id):
    from agentos.repositories import RepositoryRegistry
    try:
        idea = graph.head_of(str(idea_id or ''))
        root = str(idea.payload.get('repository_root') or '')
        return bool(root and RepositoryRegistry(state_root).has_managed_planning_source(root))
    except Exception:
        return False


def prepare_managed(service, request, job_id):
    from agentos.oracle.jobs import refresh_canonical_checkout, _detail_blocks_base_freshness
    from .job_details import JobDetails
    graph = service.graph
    attempt = graph._planning_attempt
    with graph.database.transaction(graph.scope) as conn:
        prior = conn.execute('SELECT a.error_ref FROM jobs j JOIN job_attempts a ON a.workspace_id=j.workspace_id '
            'AND a.job_id=j.id AND a.attempt=j.current_attempt-1 WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
            (graph.scope.workspace, graph.project, job_id)).fetchone()
    error = attempt.blobs.read_json(prior['error_ref']) if prior and prior['error_ref'] else None
    if isinstance(error, dict) and error.get('code') == 'oracle.spec_readiness_blocked' and _detail_blocks_base_freshness(str(error.get('detail', ''))):
        request['refresh_planning_snapshot'] = True
    request.setdefault('managed_planning_source', managed_source(graph, service.state_root, request.get('idea_id')))
    if request['managed_planning_source'] is not True:
        return
    idea = graph.head_of(str(request.get('idea_id') or ''))
    root = str(idea.payload.get('repository_root') or '')
    refreshed = refresh_canonical_checkout(root) if root else None
    if refreshed is not None:
        JobDetails(attempt.database, attempt.blobs).refreshed(graph.scope, graph.project, job_id, attempt.token,
            from_commit=refreshed.from_commit, to_commit=refreshed.to_commit, key=f'refresh:{job_id}:{attempt.token}')


def retry_allowed(conn, graph, job_id):
    """Recheck retired associations in the same transaction as retry acceptance."""
    from .graph import GraphStore
    from .ideas import lifecycle
    from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
    row = conn.execute('SELECT j.kind,j.association_type,j.association_id,a.error_code FROM job_current j JOIN job_attempts a '
        'ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
        'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
        (graph.scope.workspace, graph.project, job_id)).fetchone()
    if row is None:
        raise StorageError('storage.job_unavailable')
    if row['kind'] == 'land':
        raise StorageError('storage.landing_requires_fresh_request')
    if row['kind'] == 'browser_act':
        raise StorageError('storage.browser_requires_fresh_observation')
    if row['error_code'] in PERMANENTLY_INVALID_ERRORS:
        raise ServiceError('planning.retry.unavailable', job_id)
    if row['association_type'] == 'idea':
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        head, _ = lifecycle(tx, row['association_id'])
        if head.payload.get('status') == 'retired':
            raise ServiceError('planning.retry.idea_retired', job_id)
