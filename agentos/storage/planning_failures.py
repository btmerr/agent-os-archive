"""Exact preflight failure evidence and one Brain retry of an unchanged request."""

from agentos.errors import ServiceError
from agentos.mission import MissionError
from agentos.roles import RolePresetError, resolve_role
from .database import StorageError
from .idea_planning_claims import eligible
from .ideas import lifecycle
from .node_reads import select

CODE = 'planning.preflight_rejected'
SCHEMA = 'agentos.planning-preflight-failure.v1'
# Definite planner outcomes: the handler ran, the Oracle answered, and the
# planner itself refused the result. Nothing external is left uncertain, so
# the worker records the planner's own code and a fresh plan (which reads the
# failed head's planning_failure) is the corrective replan. Mirrors
# agentos.oracle.planner._CORRECTABLE_PLANNING_FAILURES, plus the typed
# provider quota refusal: no planning engine accepted the turn, so nothing
# external is uncertain and the error names the reset time.
REFUSAL_CODES = frozenset({
    'planning.scope_narrowing_refused',
    # Structured amendments call no provider and publish inside one transaction.
    'planning.amendment_stale', 'planning.amendment_mission_active',
    'planning.amendment_requires_proposal', 'planning.amendment_head_required',
    'planning.amendment_invalid', 'planning.amendment_invalid_limits',
    'planning.amendment_invalid_scope', 'planning.amendment_invalid_phase',
    'planning.amendment_required',
    'planning.reconciled_without_proposal',
    'oracle.empty_proposal',
    'oracle.quota_exhausted',
    'oracle.product_gate_blocked',
    'oracle.proposal_incomplete',
    'oracle.spec_readiness_blocked',
    'oracle.reply_schema_invalid',
    # The provider replied with JSON lacking a valid kind; the planner raised
    # before publishing, so nothing was published.
    'oracle.turn_shape_invalid',
    # The provider answered with a message that is no numbered question
    # batch; the planner raised before publishing. Recorded as an unknown
    # outcome, no tool could retry, dismiss or settle it (2026-11-10).
    'oracle.interview_invalid',
})


class PreflightRejected(ServiceError):
    """Only the trusted preflight may classify a handler as never entered."""


class PlanningFailure(ServiceError):
    """A settled native failure for Brain to record before proposing a retry."""


def preflight(service, request):
    graph = service.graph
    with graph.transaction() as tx:
        head = eligible(tx, request.get('idea_id'), exempt_job_id=graph._planning_attempt.job_id)
    try:
        resolve_role(request.get('role'), phase='execution')
        service.check_engine_mix(engine=request.get('engine'),
            execution_engine=request.get('execution_engine'), review_engine=request.get('review_engine'))
    except (RolePresetError, MissionError) as error:
        raise PreflightRejected(CODE, {'idea_revision_id': head.id, 'idea_digest': head.digest,
            'cause': {'code': error.code, 'detail': str(error)}}) from error


def evidence(error, job, claimed, scope, project):
    if not isinstance(error, PreflightRejected) or job['kind'] != 'plan_queued_idea':
        return None
    return {'schema': SCHEMA, 'effect_status': 'confirmed_no_effect', 'boundary': 'planning_preflight',
        'workspace_id': str(scope.workspace), 'project_id': str(project), 'principal_id': str(scope.principal),
        'job_id': job['id'], 'attempt': claimed['attempt'], 'request_ref': job['request_ref'],
        'idea_id': claimed['request'].get('idea_id'), **error.detail}


def _row(conn, graph, job_id):
    return conn.execute('SELECT j.*,a.error_ref,a.error_code,a.finished_at FROM job_current j '
        'JOIN job_attempts a ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
        'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
        (graph.scope.workspace, graph.project, job_id)).fetchone()


def settled(graph, row):
    if (row is None or row['kind'] != 'plan_queued_idea' or row['status'] != 'error'
            or row['error_code'] != CODE or row['error_ref'] is None or row['finished_at'] is None
            or row['result_ref'] is not None or graph.blobs is None):
        return None
    detail = graph.blobs.read_json(row['error_ref'])
    request = graph.blobs.read_json(row['request_ref'])
    expected = {'schema': SCHEMA, 'effect_status': 'confirmed_no_effect', 'boundary': 'planning_preflight',
        'workspace_id': str(graph.scope.workspace), 'project_id': str(graph.project),
        'principal_id': str(graph.scope.principal), 'job_id': row['id'], 'attempt': row['current_attempt'],
        'request_ref': row['request_ref'], 'idea_id': row['association_id']}
    if (not isinstance(detail, dict) or not isinstance(request, dict)
            or any(detail.get(key) != value for key, value in expected.items())
            or row['association_type'] != 'idea' or request.get('idea_id') != row['association_id']
            or request.get('actor') != str(graph.scope.principal)
            or not isinstance(detail.get('cause'), dict) or not detail['cause'].get('code')):
        return None
    return detail


def confirmed(graph, idea_id, error):
    if not isinstance(error, PlanningFailure) or not isinstance(error.detail, dict):
        return None
    with graph.transaction() as tx:
        row = _row(tx.conn, graph, error.detail.get('job_id'))
        detail = settled(graph, row)
        if detail != error.detail or detail is None or detail['idea_id'] != idea_id:
            return None
        head = eligible(tx, idea_id)
        if head.id != detail['idea_revision_id'] or head.digest != detail['idea_digest']:
            return None
        return detail['cause']['code'], {'planning_failure': detail, **detail['cause']}


def retry_existing(jobs, tx, request, meta):
    if meta.get('source_kind') != 'operator_brain':
        return None
    graph = jobs.graph
    head, identities = lifecycle(tx, request.get('idea_id'))
    prior = tx.conn.execute("SELECT id FROM jobs WHERE workspace_id=%s AND project_id=%s "
        "AND kind='plan_queued_idea' AND association_type='idea' AND association_id=ANY(%s) "
        "ORDER BY accepted_at DESC,id DESC LIMIT 1", (tx.scope.workspace, tx.project, list(identities))).fetchone()
    if prior is None:
        return None
    row = _row(tx.conn, graph, prior['id'])
    if row['status'] == 'done' or row['error_code'] in REFUSAL_CODES:
        return None
    detail = settled(graph, row)
    if detail is None:
        raise StorageError('storage.job_reconciliation_required')
    if (jobs.blobs.read_json(row['request_ref']) != request or head.id != detail['idea_revision_id']
            or head.digest != detail['idea_digest']):
        raise StorageError('storage.planning_retry_request_changed')
    if row['current_attempt'] >= 2:
        raise StorageError('storage.planning_retry_budget_exhausted')
    observed = select(graph, 'Event', payload={'kind': 'operator_brain.action',
        'action': 'plan_queued', 'effect_status': 'confirmed_no_effect', 'planning_failure': detail},
        provenance={'creator': meta.get('actor')}, limit=1)
    if not observed:
        raise PlanningFailure(CODE, detail)
    jobs.store.retry(tx.scope, tx.project, row['id'], expected_version=row['version'],
        reason='Brain observed exact preflight failure', retry_kind='auto')
    return row['id']
